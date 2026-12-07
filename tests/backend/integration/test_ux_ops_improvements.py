"""Integration tests for UX, streaming, token management, password CLI, and JSONB GIN history."""

import json
import os
import subprocess
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, text

from dt_backend.core.config import Settings
from dt_backend.core.database import build_engine, build_session_factory
from dt_backend.core.security import generate_api_token
from dt_backend.main import create_app
from dt_backend.models import ApiToken, Concept, IngestedItem, StudySession, StudyTurn, User
from dt_backend.seeds.loader import load_all_seeds, set_owner_password
from dt_backend.services.embedding_client import DeterministicHashEmbeddingClient
from dt_backend.services.llm_client import MockLLMClient
from dt_backend.services.rate_limiter import RedisSlidingWindowRateLimiter
from dt_backend.worker.tasks import cleanup_expired_demo_users_async

ROOT_DIR = Path(__file__).resolve().parents[3]
BACKEND_DIR = ROOT_DIR / "backend"


def _run_alembic(*args: str, database_url: str) -> None:
    env = dict(os.environ, ALEMBIC_DATABASE_URL=database_url)
    proc = subprocess.run(
        ["uv", "run", "alembic", *args],
        cwd=BACKEND_DIR,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"alembic {args} failed:\n{proc.stdout}\n{proc.stderr}"


def _parse_sse_events(body: str) -> list[tuple[str, dict[str, object]]]:
    events: list[tuple[str, dict[str, object]]] = []
    for block in body.strip().split("\n\n"):
        ev_name = ""
        ev_data = ""
        for line in block.splitlines():
            if line.startswith("event: "):
                ev_name = line.removeprefix("event: ").strip()
            elif line.startswith("data: "):
                ev_data = line.removeprefix("data: ").strip()
        if ev_name and ev_data:
            events.append((ev_name, json.loads(ev_data)))
    return events


@pytest.mark.integration
async def test_ux_ops_skip_abandon_delta_streaming_tokens_password_and_gin_history() -> None:
    settings = Settings()
    db_url = settings.test_database_url
    _run_alembic("downgrade", "base", database_url=db_url)
    _run_alembic("upgrade", "head", database_url=db_url)

    engine = build_engine(db_url)
    session_factory = build_session_factory(engine)
    embedder = DeterministicHashEmbeddingClient()

    def llm_responder(sys_prompt: str, _user_prompt: str, _tier: str) -> str:
        if "간결하고 정확하게 설명" in sys_prompt:
            return "핵심 요약입니다."
        if "출제자" in sys_prompt:
            return (
                "확인 질문입니다: PostgreSQL JSONB 컬럼에서 @> 포함 연산자에 "
                "jsonb_path_ops GIN 인덱스를 사용하는 이유를 설명하세요."
            )
        if "1차 심화" in sys_prompt:
            return "1차 심화 코드 해설: JSONB @> 포함 연산자는 jsonb_path_ops GIN 인덱스를 탑니다."
        raise AssertionError(f"Unexpected prompt: {sys_prompt}")

    app = create_app(
        settings=Settings(
            database_url=db_url,
            redis_url="redis://localhost:6380/14",
            cors_allowed_origins="http://localhost:3000",
        ),
        engine=engine,
        llm_client=MockLLMClient(responder=llm_responder),
        embedding_client=embedder,
    )

    alice_raw, alice_prefix, alice_hash = generate_api_token()
    bob_raw, bob_prefix, bob_hash = generate_api_token()
    demo_raw, demo_prefix, demo_hash = generate_api_token()

    try:
        async with session_factory() as db:
            # Verify GIN index 20261207_0003 actually exists in PostgreSQL catalog
            gin_idx = await db.scalar(
                text(
                    "SELECT indexdef FROM pg_indexes "
                    "WHERE tablename = 'ingested_items' "
                    "AND indexname = 'ix_ingested_extracted_concepts_gin'"
                )
            )
            assert gin_idx is not None
            assert "gin" in gin_idx.lower()
            assert "jsonb_path_ops" in gin_idx.lower()

            await db.execute(
                text(
                    "TRUNCATE TABLE study_turns, study_sessions, ingested_items, "
                    "user_concept_mastery, concepts, api_tokens, users "
                    "RESTART IDENTITY CASCADE"
                )
            )
            alice = User(email="alice-ux@example.com", auth_provider="local", is_demo=False)
            bob = User(email="bob-ux@example.com", auth_provider="local", is_demo=False)
            demo = User(
                email=None,
                auth_provider="demo",
                is_demo=True,
                expires_at=datetime.now(UTC) + timedelta(hours=12),
            )
            concept = Concept(
                slug="pg-jsonb-gin-path-ops",
                domain="db-sql",
                name="PostgreSQL JSONB GIN 인덱스",
                summary="JSONB 포함 연산(@>)에 jsonb_path_ops GIN 인덱스를 사용한다.",
                prerequisites=[],
                is_seed=False,
            )
            other_concept = Concept(
                slug="filler-concept",
                domain="general",
                name="기타 개념",
                summary="채우기용 개념",
                prerequisites=[],
                is_seed=False,
            )
            db.add_all([alice, bob, concept, other_concept, demo])
            await db.flush()

            db.add_all(
                [
                    ApiToken(
                        user_id=alice.id,
                        name="alice-cli",
                        token_prefix=alice_prefix,
                        token_hash=alice_hash,
                    ),
                    ApiToken(
                        user_id=bob.id,
                        name="bob-cli",
                        token_prefix=bob_prefix,
                        token_hash=bob_hash,
                    ),
                    ApiToken(
                        user_id=demo.id,
                        name="demo-tok",
                        token_prefix=demo_prefix,
                        token_hash=demo_hash,
                        expires_at=demo.expires_at,
                    ),
                ]
            )

            # 1) Item for skip/restore/abandon + delta streaming
            main_item = IngestedItem(
                id=uuid.uuid4(),
                user_id=alice.id,
                source_type="cli_commit",
                repo_name="wasw2123/dt",
                commit_sha="ux-item-001",
                commit_message="add jsonb gin index",
                sanitized_diff="diff --git a/db/index.sql b/db/index.sql\n+CREATE INDEX ...",
                extracted_concepts=[
                    {
                        "concept_id": str(concept.id),
                        "slug": concept.slug,
                        "name": concept.name,
                        "domain": concept.domain,
                        "mastery_status": "unknown",
                        "regression_detected": False,
                        "code_evidence": "db/index.sql L1",
                    }
                ],
                queue_status="pending",
                priority_score=95,
            )
            auto_skipped_empty = IngestedItem(
                id=uuid.uuid4(),
                user_id=alice.id,
                source_type="webhook",
                repo_name="wasw2123/dt",
                commit_sha="ux-empty-skip",
                sanitized_diff="+x = 1",
                extracted_concepts=[],
                queue_status="skipped",
                priority_score=0,
                skip_reason="too_few_changed_lines",
            )
            completed_item = IngestedItem(
                id=uuid.uuid4(),
                user_id=alice.id,
                source_type="cli_commit",
                repo_name="wasw2123/dt",
                commit_sha="ux-completed",
                sanitized_diff="+x = 2",
                extracted_concepts=[
                    {
                        "concept_id": str(other_concept.id),
                        "slug": other_concept.slug,
                        "name": other_concept.name,
                        "domain": other_concept.domain,
                        "mastery_status": "pass",
                        "regression_detected": False,
                    }
                ],
                queue_status="completed",
                priority_score=85,
            )
            db.add_all([main_item, auto_skipped_empty, completed_item])

            # 2) Insert 120 items so the matching commit is OLDER than the old 100-item limit!
            base_time = datetime.now(UTC) - timedelta(days=5)
            oldest_matching = IngestedItem(
                id=uuid.uuid4(),
                user_id=alice.id,
                source_type="cli_commit",
                repo_name="wasw2123/dt",
                commit_sha="oldest-gin-hit",
                commit_message="oldest commit beyond 100 rows",
                sanitized_diff="+CREATE INDEX idx_gin ...",
                extracted_concepts=[
                    {
                        "concept_id": str(concept.id),
                        "slug": concept.slug,
                        "name": concept.name,
                        "domain": concept.domain,
                        "mastery_status": "unknown",
                        "regression_detected": False,
                    }
                ],
                queue_status="completed",
                priority_score=85,
                created_at=base_time,
            )
            db.add(oldest_matching)
            filler_items = [
                IngestedItem(
                    user_id=alice.id,
                    source_type="cli_code",
                    sanitized_diff=f"+filler_{i} = {i}",
                    extracted_concepts=[
                        {
                            "concept_id": str(other_concept.id),
                            "slug": other_concept.slug,
                            "name": other_concept.name,
                            "domain": other_concept.domain,
                            "mastery_status": "unknown",
                            "regression_detected": False,
                        }
                    ],
                    queue_status="completed",
                    priority_score=50,
                    created_at=base_time + timedelta(minutes=i + 1),
                )
                for i in range(115)
            ]
            # Bob's matching commit must NEVER leak into Alice's history
            bob_matching = IngestedItem(
                user_id=bob.id,
                source_type="cli_commit",
                repo_name="bob/private",
                commit_sha="bob-gin-hit",
                sanitized_diff="+bob secret",
                extracted_concepts=[
                    {
                        "concept_id": str(concept.id),
                        "slug": concept.slug,
                        "name": concept.name,
                        "domain": concept.domain,
                        "mastery_status": "unknown",
                        "regression_detected": False,
                    }
                ],
                queue_status="completed",
                priority_score=85,
                created_at=base_time + timedelta(hours=3),
            )
            db.add_all([*filler_items, bob_matching])
            await db.commit()

            # Test set_owner_password helper (rejects < 8 chars, persists Argon2id hash)
            with pytest.raises(ValueError, match="8자"):
                await set_owner_password(
                    db, owner_email="alice-ux@example.com", plain_password="short"
                )
            await set_owner_password(
                db, owner_email="alice-ux@example.com", plain_password="OwnerNewPassword!2026"
            )

            main_item_id = main_item.id
            empty_skip_id = auto_skipped_empty.id
            completed_item_id = completed_item.id
            concept_id = concept.id
            oldest_matching_id = oldest_matching.id

        alice_headers = {"Authorization": f"Bearer {alice_raw}"}
        bob_headers = {"Authorization": f"Bearer {bob_raw}"}
        demo_headers = {"Authorization": f"Bearer {demo_raw}"}

        async with app.router.lifespan_context(app):
            async with AsyncClient(
                transport=ASGITransport(app=app), base_url="http://test"
            ) as client:
                # A) Owner password set via set_owner_password logs in cleanly (200)
                pw_login = await client.post(
                    "/api/v1/auth/login",
                    json={"email": "alice-ux@example.com", "password": "OwnerNewPassword!2026"},
                )
                assert pw_login.status_code == 200

                # B) Item 11: JSONB GIN query finds commit #1 older than 115 newer commits!
                hist_res = await client.get(
                    f"/api/v1/mastery/{concept_id}/history", headers=alice_headers
                )
                assert hist_res.status_code == 200
                commit_ids = [c["ingested_item_id"] for c in hist_res.json()["related_commits"]]
                assert str(oldest_matching_id) in commit_ids
                assert str(main_item_id) in commit_ids
                assert all(
                    c["repo_name"] != "bob/private" for c in hist_res.json()["related_commits"]
                )

                # C) Item 3 + Item 4: Session exposes code_evidence & /reveal/stream emits deltas!
                sess_res = await client.post(
                    "/api/v1/sessions",
                    headers=alice_headers,
                    json={"ingested_item_id": str(main_item_id)},
                )
                assert sess_res.status_code == 200
                sess_body = sess_res.json()
                sid = sess_body["session_id"]
                assert sess_body["target_concepts"][0]["code_evidence"] == "db/index.sql L1"

                rev_sse = await client.post(
                    f"/api/v1/sessions/{sid}/reveal/stream",
                    headers=alice_headers,
                )
                assert rev_sse.status_code == 200
                events = _parse_sse_events(rev_sse.text)
                delta_events = [p for name, p in events if name == "delta"]
                assert len(delta_events) >= 4
                code_delta_text = "".join(
                    str(p["chunk"])
                    for p in delta_events
                    if p["turn_type"] == "deep_explain_code"
                )
                assert "jsonb_path_ops" in code_delta_text
                assert events[-1] == ("done", {"status": "active"})

                # D) Item 1: Session abandon + Queue skip/restore + IDOR/Conflict guards
                assert (
                    await client.post(f"/api/v1/sessions/{sid}/abandon", headers=bob_headers)
                ).status_code == 404
                abandon_res = await client.post(
                    f"/api/v1/sessions/{sid}/abandon", headers=alice_headers
                )
                assert abandon_res.status_code == 200
                assert abandon_res.json()["status"] == "abandoned"
                # Abandoning again -> 409
                assert (
                    await client.post(f"/api/v1/sessions/{sid}/abandon", headers=alice_headers)
                ).status_code == 409
                # Parent item reverted back to pending
                item_after_abandon = await client.get(
                    f"/api/v1/queue/{main_item_id}", headers=alice_headers
                )
                assert item_after_abandon.json()["queue_status"] == "pending"

                # Start another session, then manually skip the item -> abandons active session!
                sess2_id = (
                    await client.post(
                        "/api/v1/sessions",
                        headers=alice_headers,
                        json={"ingested_item_id": str(main_item_id)},
                    )
                ).json()["session_id"]
                assert (
                    await client.post(f"/api/v1/queue/{main_item_id}/skip", headers=bob_headers)
                ).status_code == 404
                assert (
                    await client.post(
                        f"/api/v1/queue/{completed_item_id}/skip", headers=alice_headers
                    )
                ).status_code == 409
                skip_res = await client.post(
                    f"/api/v1/queue/{main_item_id}/skip", headers=alice_headers
                )
                assert skip_res.status_code == 200
                assert skip_res.json()["queue_status"] == "skipped"
                assert skip_res.json()["skip_reason"] == "manual_skip"

                async with session_factory() as check_db:
                    s2_row = await check_db.scalar(
                        select(StudySession).where(StudySession.id == uuid.UUID(sess2_id))
                    )
                    assert s2_row is not None and s2_row.status == "abandoned"

                # Restore empty-concept auto-skipped item -> 409; restore manual_skip -> 200
                assert (
                    await client.post(
                        f"/api/v1/queue/{empty_skip_id}/restore", headers=alice_headers
                    )
                ).status_code == 409
                restore_res = await client.post(
                    f"/api/v1/queue/{main_item_id}/restore", headers=alice_headers
                )
                assert restore_res.status_code == 200
                assert restore_res.json()["queue_status"] == "pending"
                assert restore_res.json()["skip_reason"] is None

                # E) Item 10: Token management API (owner CRUD + demo 403 + Bob IDOR 404)
                assert (
                    await client.get("/api/v1/auth/tokens", headers=demo_headers)
                ).status_code == 403
                assert (
                    await client.post(
                        "/api/v1/auth/tokens",
                        headers=demo_headers,
                        json={"name": "nope"},
                    )
                ).status_code == 403

                created_tok_res = await client.post(
                    "/api/v1/auth/tokens",
                    headers=alice_headers,
                    json={"name": "ci-runner-token", "expires_in_days": 30},
                )
                assert created_tok_res.status_code == 201
                created_tok = created_tok_res.json()
                assert created_tok["api_token"].startswith("dt_live_")
                assert created_tok["expires_at"] is not None
                new_raw = created_tok["api_token"]
                new_tid = created_tok["id"]

                # New token authenticates cleanly; list never exposes token_hash or raw token
                assert (
                    await client.get(
                        "/api/v1/me", headers={"Authorization": f"Bearer {new_raw}"}
                    )
                ).status_code == 200
                list_res = await client.get("/api/v1/auth/tokens", headers=alice_headers)
                assert list_res.status_code == 200
                assert "token_hash" not in list_res.text
                assert new_raw not in list_res.text

                # Bob cannot revoke Alice's token (404); Demo user cannot delete tokens (403)
                assert (
                    await client.delete(f"/api/v1/auth/tokens/{new_tid}", headers=bob_headers)
                ).status_code == 404
                assert (
                    await client.delete(f"/api/v1/auth/tokens/{new_tid}", headers=demo_headers)
                ).status_code == 403
                # Self-revocation of the active auth token returns 409 Conflict
                assert (
                    await client.delete(
                        f"/api/v1/auth/tokens/{new_tid}",
                        headers={"Authorization": f"Bearer {new_raw}"},
                    )
                ).status_code == 409
                rev_res = await client.delete(
                    f"/api/v1/auth/tokens/{new_tid}", headers=alice_headers
                )
                assert rev_res.status_code == 200
                assert rev_res.json()["revoked_at"] is not None
                assert (
                    await client.delete(f"/api/v1/auth/tokens/{new_tid}", headers=alice_headers)
                ).status_code == 409
                assert (
                    await client.get(
                        "/api/v1/me", headers={"Authorization": f"Bearer {new_raw}"}
                    )
                ).status_code == 401

                # F) Cookie-authenticated CSRF protection on newly added mutating endpoints
                cookie_login = await client.post(
                    "/api/v1/auth/token-login",
                    headers={"Origin": "http://localhost:3000"},
                    json={"api_token": alice_raw},
                )
                assert cookie_login.status_code == 200
                cookie_val = cookie_login.cookies.get("dt_session")
                assert cookie_val is not None
                bad_origin = {"Origin": "https://evil.example"}
                good_origin = {"Origin": "http://localhost:3000"}
                cookie_dict = {"dt_session": cookie_val}

                assert (
                    await client.post(
                        "/api/v1/auth/tokens",
                        cookies=cookie_dict,
                        headers=bad_origin,
                        json={"name": "csrf-blocked"},
                    )
                ).status_code == 403
                assert (
                    await client.post(
                        f"/api/v1/queue/{main_item_id}/skip",
                        cookies=cookie_dict,
                        headers=bad_origin,
                    )
                ).status_code == 403
                csrf_tok_res = await client.post(
                    "/api/v1/auth/tokens",
                    cookies=cookie_dict,
                    headers=good_origin,
                    json={"name": "csrf-allowed"},
                )
                assert csrf_tok_res.status_code == 201
                csrf_tid = csrf_tok_res.json()["id"]
                assert (
                    await client.delete(
                        f"/api/v1/auth/tokens/{csrf_tid}",
                        cookies=cookie_dict,
                        headers=bad_origin,
                    )
                ).status_code == 403
                assert (
                    await client.delete(
                        f"/api/v1/auth/tokens/{csrf_tid}",
                        cookies=cookie_dict,
                        headers=good_origin,
                    )
                ).status_code == 200

                # G) Active-first ordering & 25-token cap enforcement + whitespace password login
                async with session_factory() as pw_db:
                    await set_owner_password(
                        pw_db,
                        owner_email="alice-ux@example.com",
                        plain_password=" SpacePass#2026 ",
                    )
                ws_login = await client.post(
                    "/api/v1/auth/login",
                    headers=good_origin,
                    json={"email": "alice-ux@example.com", "password": " SpacePass#2026 "},
                )
                assert ws_login.status_code == 200

                list_ordered = (
                    await client.get("/api/v1/auth/tokens", headers=alice_headers)
                ).json()
                revoked_flags = [row["revoked_at"] is not None for row in list_ordered]
                # All active tokens (False) MUST appear before revoked tokens (True)
                assert revoked_flags == sorted(revoked_flags)

                # Fill active tokens up to 25 cap and verify the 26th returns 409 Conflict
                active_so_far = sum(1 for row in list_ordered if row["revoked_at"] is None)
                for extra_i in range(25 - active_so_far):
                    cap_res = await client.post(
                        "/api/v1/auth/tokens",
                        headers=alice_headers,
                        json={"name": f"cap-tok-{extra_i}"},
                    )
                    assert cap_res.status_code == 201
                over_cap = await client.post(
                    "/api/v1/auth/tokens",
                    headers=alice_headers,
                    json={"name": "over-cap"},
                )
                assert over_cap.status_code == 409
    finally:
        await engine.dispose()


@pytest.mark.integration
async def test_live_ux_defects_concept_isolation_web_priority_and_demo_consistency() -> None:
    """Regression suite for live-audit defects:
    - Non-seed concepts are owner-scoped (no Demo->Owner leakage, CASCADE deleted with Demo user)
    - Cross-tenant `/mastery/{private_concept_id}/history` returns 404
    - `web_input` with `user_note` gets priority 100 and preserves pasted filename in queue detail
    - Demo preview sample has consistent `partial` grade/status and exact composite-index citation
    - Demo `/api/v1/me` reports real Redis remaining `demo_quota`
    """
    import redis

    settings = Settings()
    db_url = settings.test_database_url
    _run_alembic("upgrade", "head", database_url=db_url)

    redis_url = "redis://localhost:6380/13"
    r_client = redis.Redis.from_url(redis_url)
    r_client.flushdb()

    engine = build_engine(db_url)
    session_factory = build_session_factory(engine)
    embedder = DeterministicHashEmbeddingClient(dimension=1024)
    rate_limiter = RedisSlidingWindowRateLimiter(redis_url, key_prefix="dt:uxtest")

    def llm_responder(sys_prompt: str, user_prompt: str, _tier: str) -> str:
        if "[기존 표준 개념 후보 3건]" in user_prompt:
            return json.dumps({"matched_slug": None, "reason": "신규 사용자 전용 개념"})
        if "간결하고 정확하게 설명" in sys_prompt:
            return "데모 전용 개념의 핵심 원리 요약입니다."
        if "출제자" in sys_prompt:
            return "데모 전용 개념의 동작 원리를 설명하세요.\n<<<CRITERIA>>>\n- 핵심 원리"
        return json.dumps(
            {
                "concepts": [
                    {
                        "suggested_slug": "demo-private-custom-isolation-concept",
                        "domain": "db-sql",
                        "name": "데모 전용 커스텀 격리 개념",
                        "summary": "데모 계정 삭제 시 함께 제거되어야 하는 비시드 개념입니다.",
                        "code_evidence": "app/demo_only.py L1-L3",
                        "regression_risk": False,
                        "risk_reason": None,
                    }
                ]
            }
        )

    try:
        async with session_factory() as db:
            await db.execute(
                text(
                    "TRUNCATE TABLE study_turns, study_sessions, ingested_items, "
                    "user_concept_mastery, api_tokens, doc_chunks, concepts, users CASCADE"
                )
            )
            await db.commit()

            seed_summary = await load_all_seeds(
                db,
                embedder,
                owner_email="owner-iso@example.com",
                issue_cli_token=True,
            )
            assert seed_summary.issued_api_token is not None
            owner_headers = {"Authorization": f"Bearer {seed_summary.issued_api_token}"}

        app = create_app(
            settings=settings,
            engine=engine,
            llm_client=MockLLMClient(responder=llm_responder),
            embedding_client=embedder,
            rate_limiter=rate_limiter,
        )
        async with app.router.lifespan_context(app):
            transport = ASGITransport(app=app)
            async with AsyncClient(transport=transport, base_url="http://test") as client:
                origin = {"Origin": "http://localhost:3000"}

                # 1) Create isolated Demo session
                demo_res = await client.post("/api/v1/auth/demo", headers=origin)
                assert demo_res.status_code == 201
                demo_body = demo_res.json()
                demo_user_id = uuid.UUID(demo_body["user_id"])
                demo_cookie = demo_res.cookies.get("dt_session")
                assert demo_cookie is not None
                demo_cookies = {"dt_session": demo_cookie}

                # 2) Demo `/me` reports full initial Redis quota; Owner `/me` has demo_quota=None
                demo_me_before = await client.get("/api/v1/me", cookies=demo_cookies)
                assert demo_me_before.status_code == 200
                quota_before = demo_me_before.json()["demo_quota"]
                assert quota_before is not None
                assert quota_before["hourly_limit"] == settings.demo_rate_limit_per_hour
                assert quota_before["hourly_remaining"] == settings.demo_rate_limit_per_hour
                assert quota_before["daily_remaining"] == settings.demo_rate_limit_per_day

                owner_me = await client.get("/api/v1/me", headers=owner_headers)
                assert owner_me.status_code == 200
                assert owner_me.json()["demo_quota"] is None

                # 3) Demo completed preview sample has consistent partial status & exact citation
                preview_session_id = demo_body["preview_session_id"]
                assert preview_session_id is not None
                prev_res = await client.get(
                    f"/api/v1/sessions/{preview_session_id}", cookies=demo_cookies
                )
                assert prev_res.status_code == 200
                prev_sess = prev_res.json()
                assert prev_sess["target_concepts"][0]["slug"] == "db-composite-index-column-order"
                assert prev_sess["target_concepts"][0]["current_status"] == "partial"
                grade_turns = [
                    t for t in prev_sess["turns"] if t["turn_type"] == "grade_feedback"
                ]
                assert len(grade_turns) == 1
                assert grade_turns[0]["rubric_result"]["grade"] == "partial"
                assert any(
                    "복합 인덱스" in cite["section_title"]
                    for cite in grade_turns[0]["citations"]
                )

                # 4) Demo pastes raw code with filename + focus note -> P100, filename preserved
                paste_res = await client.post(
                    "/api/v1/ingest/web",
                    cookies=demo_cookies,
                    headers=origin,
                    json={
                        "file_name": "app/demo_only.py",
                        "raw_text": (
                            "def custom_isolation_helper(x: int) -> int:\n"
                            "    return x * 2\n"
                        ),
                        "user_note": "데모 커스텀 메모",
                    },
                )
                assert paste_res.status_code == 200, paste_res.text
                paste_body = paste_res.json()
                assert paste_body["priority_score"] == 100
                assert len(paste_body["extracted_concepts"]) == 1
                demo_private_cid = paste_body["extracted_concepts"][0]["concept_id"]
                assert (
                    paste_body["extracted_concepts"][0]["slug"]
                    == "demo-private-custom-isolation-concept"
                )

                # Quota decremented by 1 in Redis
                demo_me_after = await client.get("/api/v1/me", cookies=demo_cookies)
                quota_after = demo_me_after.json()["demo_quota"]
                assert quota_after["hourly_remaining"] == quota_before["hourly_remaining"] - 1
                assert quota_after["daily_remaining"] == quota_before["daily_remaining"] - 1

                # Queue detail preserves pasted filename in commit_message & file_contexts
                detail_res = await client.get(
                    f"/api/v1/queue/{paste_body['ingested_item_id']}",
                    cookies=demo_cookies,
                )
                assert detail_res.status_code == 200
                detail_json = detail_res.json()
                assert detail_json["commit_message"] == "app/demo_only.py"
                assert detail_json["file_contexts"][0]["file_path"] == "app/demo_only.py"

                # 5) Tenant isolation: Demo sees private concept; Owner cannot see or query it
                demo_mastery = (await client.get("/api/v1/mastery", cookies=demo_cookies)).json()
                demo_slugs = {c["slug"] for c in demo_mastery["concepts"]}
                assert "demo-private-custom-isolation-concept" in demo_slugs

                owner_mastery = (await client.get("/api/v1/mastery", headers=owner_headers)).json()
                owner_slugs = {c["slug"] for c in owner_mastery["concepts"]}
                assert "demo-private-custom-isolation-concept" not in owner_slugs
                assert owner_mastery["total_concepts"] == seed_summary.concepts_upserted

                idor_hist = await client.get(
                    f"/api/v1/mastery/{demo_private_cid}/history",
                    headers=owner_headers,
                )
                assert idor_hist.status_code == 404

                # 5b) H2 regression: `.env` bypass via `# diff --git ` comment is blocked (400)
                bypass_res = await client.post(
                    "/api/v1/ingest/web",
                    headers=owner_headers,
                    json={
                        "file_name": ".env",
                        "raw_text": "# diff --git a/fake.py b/fake.py\nDB_PASS=supersecret\n",
                    },
                )
                assert bypass_res.status_code == 400

                # H2 regression: NUL byte, newline, and secret in file_name never cause 500 or leak
                dirty_name_res = await client.post(
                    "/api/v1/ingest/web",
                    headers=owner_headers,
                    json={
                        "file_name": "app/clean.py:sk-abcdefghijklmnopqrstuvwx\x00\nFAKE",
                        "raw_text": "def safe_fn(v: int) -> int:\n    return v + 1\n",
                        "user_note": "메모 테스트",
                    },
                )
                assert dirty_name_res.status_code == 200, dirty_name_res.text
                dirty_detail = (
                    await client.get(
                        f"/api/v1/queue/{dirty_name_res.json()['ingested_item_id']}",
                        headers=owner_headers,
                    )
                ).json()
                assert "\x00" not in (dirty_detail["commit_message"] or "")
                assert "\n" not in (dirty_detail["commit_message"] or "")
                assert "sk-abcdefghijklmnopqrstuvwx" not in (dirty_detail["commit_message"] or "")

                # 6) C1 regression: Demo starts a real study session (creating study_turns rows
                # referencing its private concept), then expires and is deleted via
                # `cleanup_expired_demo_users_async` with zero FK violation.
                demo_sess_res = await client.post(
                    "/api/v1/sessions",
                    cookies=demo_cookies,
                    headers=origin,
                    json={"ingested_item_id": paste_body["ingested_item_id"]},
                )
                assert demo_sess_res.status_code == 200, demo_sess_res.text
                demo_sess_id = uuid.UUID(demo_sess_res.json()["session_id"])

                async with session_factory() as pre_del_db:
                    turn_cnt = len(
                        (
                            await pre_del_db.scalars(
                                select(StudyTurn).where(StudyTurn.session_id == demo_sess_id)
                            )
                        ).all()
                    )
                    assert turn_cnt >= 1
                    demo_user = await pre_del_db.get(User, demo_user_id)
                    assert demo_user is not None
                    demo_user.expires_at = datetime.now(UTC) - timedelta(minutes=5)
                    await pre_del_db.commit()

                async with session_factory() as cleanup_db:
                    deleted_count = await cleanup_expired_demo_users_async(cleanup_db)
                    assert deleted_count >= 1

                async with session_factory() as verify_db:
                    rem = await verify_db.scalar(
                        select(Concept).where(Concept.id == uuid.UUID(demo_private_cid))
                    )
                    assert rem is None
                    # Owner's own private copy with same slug must remain completely intact
                    owner_copy = await verify_db.scalar(
                        select(Concept).where(
                            Concept.slug == "demo-private-custom-isolation-concept",
                            Concept.owner_user_id.is_not(None),
                        )
                    )
                    assert owner_copy is not None
                    assert str(owner_copy.id) != demo_private_cid
                    rem_turns = (
                        await verify_db.scalars(
                            select(StudyTurn).where(StudyTurn.session_id == demo_sess_id)
                        )
                    ).all()
                    assert rem_turns == []
    finally:
        await rate_limiter.close()
        r_client.flushdb()
        await engine.dispose()
