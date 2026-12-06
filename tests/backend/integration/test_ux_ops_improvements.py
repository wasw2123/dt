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
from dt_backend.models import ApiToken, Concept, IngestedItem, StudySession, User
from dt_backend.seeds.loader import set_owner_password
from dt_backend.services.embedding_client import DeterministicHashEmbeddingClient
from dt_backend.services.llm_client import MockLLMClient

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
