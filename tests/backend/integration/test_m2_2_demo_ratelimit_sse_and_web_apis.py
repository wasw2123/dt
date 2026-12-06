"""Real PostgreSQL 16 + Redis 7 + Ollama bge-m3 integration tests for M2.2 Web/Demo/SSE APIs."""

import json
import os
import re
import subprocess
from pathlib import Path

import pytest
import redis
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, text

from dt_backend.core.config import Settings
from dt_backend.core.database import build_engine, build_session_factory
from dt_backend.core.security import hash_api_token, hash_password
from dt_backend.main import create_app
from dt_backend.models import ApiToken, Concept, IngestedItem, User
from dt_backend.seeds.loader import load_all_seeds
from dt_backend.services.embedding_client import OllamaEmbeddingClient
from dt_backend.services.llm_client import MockLLMClient

ROOT_DIR = Path(__file__).resolve().parents[3]
BACKEND_DIR = ROOT_DIR / "backend"
SEEDS_DIR = ROOT_DIR / "seeds"

REDIS_M22_TEST_URL = "redis://localhost:6380/14"
_CHUNK_ID_RE = re.compile(r"\[chunk_id:\s*([0-9a-fA-F-]{36})\]")


def _ensure_migrated(database_url: str) -> None:
    env = dict(os.environ, ALEMBIC_DATABASE_URL=database_url)
    proc = subprocess.run(
        ["uv", "run", "alembic", "upgrade", "head"],
        cwd=BACKEND_DIR,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"alembic upgrade failed:\n{proc.stdout}\n{proc.stderr}"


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


class _StubGitHubFetcher:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    async def fetch_commit_diff(self, repo_name: str, commit_sha: str) -> str:
        self.calls.append((repo_name, commit_sha))
        if commit_sha == "000010c0":
            return (
                "diff --git a/uv.lock b/uv.lock\n"
                "--- a/uv.lock\n"
                "+++ b/uv.lock\n"
                "@@ -1,1 +1,2 @@\n"
                '+package = "lock-only-change"\n'
            )
        if commit_sha == "deadbeef99":
            # ~260 KiB diff (> MAX_DIFF_CHARS=200_000): lockfile must be stripped pre-validation!
            lock_lines = "\n".join(
                f'+package-entry-{i} = "sha256:{"a" * 64}"' for i in range(2800)
            )
            return (
                "diff --git a/uv.lock b/uv.lock\n"
                "--- a/uv.lock\n"
                "+++ b/uv.lock\n"
                "@@ -1,1 +1,2800 @@\n"
                f"{lock_lines}\n"
                "diff --git a/app/cors_large.py b/app/cors_large.py\n"
                "--- a/app/cors_large.py\n"
                "+++ b/app/cors_large.py\n"
                "@@ -1,1 +1,4 @@\n"
                '+SECRET = "sk-largecommitsecret1234567890ab"\n'
                "+app.add_middleware(CORSMiddleware, allow_origins=['https://large.test'])\n"
            )
        return (
            "diff --git a/app/cors.py b/app/cors.py\n"
            "--- a/app/cors.py\n"
            "+++ b/app/cors.py\n"
            "@@ -1,1 +1,4 @@\n"
            '+SECRET = "sk-publicurlsecret1234567890abcd"\n'
            "+app.add_middleware(CORSMiddleware, allow_origins=['https://app.test'])\n"
        )


@pytest.mark.integration
async def test_m2_2_demo_isolation_csrf_ratelimit_web_ingest_history_and_sse() -> None:
    settings = Settings()
    db_url = settings.test_database_url
    _ensure_migrated(db_url)

    r_client = redis.Redis.from_url(REDIS_M22_TEST_URL)
    r_client.flushdb()

    engine = build_engine(db_url)
    session_factory = build_session_factory(engine)
    embedder = OllamaEmbeddingClient(
        base_url=settings.embedding_base_url,
        model=settings.embedding_model,
        dimension=settings.embedding_dimension,
    )
    gh_fetcher = _StubGitHubFetcher()

    def llm_responder(sys_prompt: str, user_prompt: str, _tier: str) -> str:
        chunk_ids = _CHUNK_ID_RE.findall(user_prompt)
        if "[기존 표준 개념 후보 3건]" in user_prompt:
            if "http-cors-vs-csrf-preflight" in user_prompt:
                return json.dumps(
                    {"matched_slug": "http-cors-vs-csrf-preflight", "reason": "동일 개념"}
                )
            return json.dumps({"matched_slug": None, "reason": "신규"})
        if "간결하고 정확하게 설명" in sys_prompt:
            return "CORS는 교차 출처 JS 응답 읽기를 차단합니다."
        if "출제자" in sys_prompt:
            return "단순 form POST가 CORS 설정만으로 차단되는지 설명하세요."
        if "1차 심화" in sys_prompt:
            return "1차 코드 맥락 상세 해설입니다."
        if "채점관" in sys_prompt:
            return json.dumps(
                {
                    "grade": "pass",
                    "matched_points": ["CORS는 응답 읽기 차단이며 단순 form POST는 도달"],
                    "missing_points": [],
                    "misconceptions": [],
                    "feedback_summary": "정확히 이해했습니다.",
                    "cited_chunk_ids": [chunk_ids[0]] if chunk_ids else [],
                }
            )
        # Concept extraction default
        return json.dumps(
            {
                "concepts": [
                    {
                        "suggested_slug": "cors-csrf-boundary",
                        "domain": "http-security",
                        "name": "CORS 응답 읽기 차단 정책과 Preflight 없는 단순 요청 CSRF",
                        "summary": (
                            "CORS는 브라우저 교차 출처 JS 응답 읽기를 제한하며 "
                            "단순 form POST 요청 도달은 막지 못한다."
                        ),
                        "code_evidence": "app/security.py L4",
                        "regression_risk": False,
                        "risk_reason": None,
                    }
                ]
            }
        )

    mock_llm = MockLLMClient(responder=llm_responder)
    owner_email = "owner-m22@deep-teaching.local"
    owner_password = "OwnerStrongPassword!2026"

    # Set hourly demo LLM quota to 6 and auth IP limit to 5 for exact 429 enforcement tests
    app = create_app(
        settings=Settings(
            database_url=db_url,
            redis_url=REDIS_M22_TEST_URL,
            demo_rate_limit_per_hour=6,
            demo_rate_limit_per_day=30,
            auth_rate_limit_per_15m=5,
            cors_allowed_origins="http://localhost:3000,http://127.0.0.1:3000",
        ),
        engine=engine,
        llm_client=mock_llm,
        embedding_client=embedder,
        github_fetcher=gh_fetcher,
    )

    try:
        async with session_factory() as db:
            await db.execute(
                text("TRUNCATE TABLE doc_chunks, concepts, users RESTART IDENTITY CASCADE")
            )
            await db.commit()
            seed_summary = await load_all_seeds(
                db,
                embedder,
                seeds_dir=SEEDS_DIR,
                owner_email=owner_email,
                issue_cli_token=True,
            )
            assert seed_summary.issued_api_token is not None
            assert seed_summary.owner_user_id is not None
            owner_cli_token = seed_summary.issued_api_token
            owner_id = seed_summary.owner_user_id

            owner_user = await db.scalar(select(User).where(User.id == owner_id))
            assert owner_user is not None
            owner_user.password_hash = hash_password(owner_password)

            owner_private_item = IngestedItem(
                user_id=owner_id,
                source_type="cli_commit",
                repo_name="owner/private-repo",
                sanitized_diff="+secret_owner_only_logic = True",
                queue_status="pending",
                priority_score=100,
            )
            db.add(owner_private_item)
            await db.commit()
            owner_item_id = owner_private_item.id

            idx_concept = await db.scalar(
                select(Concept).where(Concept.slug == "db-composite-index-column-order")
            )
            assert idx_concept is not None
            idx_concept_id = idx_concept.id

        async with app.router.lifespan_context(app):
            # Separate clients so demo cookies and owner cookies never mix
            async with (
                AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as demo_cli,
                AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as owner_cli,
            ):
                # 1) Public curated samples catalog
                samples_res = await demo_cli.get("/api/v1/ingest/samples")
                assert samples_res.status_code == 200
                assert len(samples_res.json()) == 3

                # 2) Isolated demo provisioning sets HttpOnly SameSite=lax cookie
                demo_res = await demo_cli.post("/api/v1/auth/demo")
                assert demo_res.status_code == 201
                set_cookie = demo_res.headers.get("set-cookie", "").lower()
                assert "dt_session=" in set_cookie
                assert "httponly" in set_cookie
                assert "samesite=lax" in set_cookie
                demo_body = demo_res.json()
                assert demo_body["is_demo"] is True
                preview_session_id = demo_body["preview_session_id"]
                assert preview_session_id is not None
                assert len(demo_body["ready_item_ids"]) == 2
                demo_item_id = demo_body["ready_item_ids"][0]

                # Demo cookie works on /me, /queue, /queue/{id}, /mastery/{id}/history
                me_demo = await demo_cli.get("/api/v1/me")
                assert me_demo.status_code == 200
                assert me_demo.json()["is_demo"] is True

                q_demo = await demo_cli.get("/api/v1/queue")
                assert q_demo.status_code == 200
                assert q_demo.json()["pending_count"] == 2
                assert q_demo.json()["skipped_count"] == 1

                item_detail = await demo_cli.get(f"/api/v1/queue/{demo_item_id}")
                assert item_detail.status_code == 200
                assert "CORSMiddleware" in item_detail.json()["sanitized_diff"]

                hist_demo = await demo_cli.get(f"/api/v1/mastery/{idx_concept_id}/history")
                assert hist_demo.status_code == 200
                assert len(hist_demo.json()["related_commits"]) == 1
                assert len(hist_demo.json()["recent_turns"]) >= 1

                # 3) Strict tenant isolation (IDOR -> 404 both directions!)
                assert (
                    await demo_cli.get(f"/api/v1/queue/{owner_item_id}")
                ).status_code == 404
                assert (
                    await owner_cli.get(
                        f"/api/v1/sessions/{preview_session_id}",
                        headers={"Authorization": f"Bearer {owner_cli_token}"},
                    )
                ).status_code == 404

                # 4) Fail-Closed CSRF defense on cookie-authenticated POSTs
                # (evil/null Origin, omitted Origin+Referer, untrusted Referer -> 403)
                assert (
                    await demo_cli.post(
                        "/api/v1/ingest/web",
                        headers={"Origin": "https://evil.example"},
                        json={"sample_id": "cors-csrf-fastapi"},
                    )
                ).status_code == 403
                assert (
                    await demo_cli.post(
                        "/api/v1/ingest/web",
                        headers={"Origin": "null"},
                        json={"sample_id": "cors-csrf-fastapi"},
                    )
                ).status_code == 403
                assert (
                    await demo_cli.post(
                        "/api/v1/ingest/web",
                        json={"sample_id": "cors-csrf-fastapi"},
                    )
                ).status_code == 403
                assert (
                    await demo_cli.post(
                        "/api/v1/ingest/web",
                        headers={"Referer": "https://evil.example/attack"},
                        json={"sample_id": "cors-csrf-fastapi"},
                    )
                ).status_code == 403

                allowed_origin = {"Origin": "http://localhost:3000"}

                # 5) Web direct input (3 modes + SSRF guard): consumes 3 LLM quota slots
                # Mode A: SSRF URL rejected (400) with 0 fetcher calls (quota slot #1)
                bad_url_res = await demo_cli.post(
                    "/api/v1/ingest/web",
                    headers=allowed_origin,
                    json={"github_commit_url": "https://169.254.169.254/latest/meta-data"},
                )
                assert bad_url_res.status_code == 400
                assert len(gh_fetcher.calls) == 0

                # Mode B: Valid public GitHub commit URL -> secret masked (quota slot #2)
                gh_res = await demo_cli.post(
                    "/api/v1/ingest/web",
                    headers=allowed_origin,
                    json={"github_commit_url": "https://github.com/wasw2123/demo/commit/abcdef12"},
                )
                assert gh_res.status_code == 200
                gh_detail = await demo_cli.get(f"/api/v1/queue/{gh_res.json()['ingested_item_id']}")
                assert "sk-publicurlsecret1234567890abcd" not in gh_detail.json()["sanitized_diff"]

                # Mode C: Raw pasted code -> secret masked (quota slot #3)
                paste_res = await demo_cli.post(
                    "/api/v1/ingest/web",
                    headers=allowed_origin,
                    json={
                        "raw_text": (
                            'DB = "postgresql://u:PasteSecret99@db/app"\n'
                            "def check_cors(): return True\n"
                        ),
                        "file_name": "paste.py",
                        "user_note": "붙여넣기 테스트",
                    },
                )
                assert paste_res.status_code == 200
                paste_detail = await demo_cli.get(
                    f"/api/v1/queue/{paste_res.json()['ingested_item_id']}"
                )
                assert "PasteSecret99" not in paste_detail.json()["sanitized_diff"]

                # 6) SSE Streaming Study Session (quota slots #4, #5, #6)
                sess_res = await demo_cli.post(
                    "/api/v1/sessions",
                    headers=allowed_origin,
                    json={"ingested_item_id": demo_item_id},
                )
                assert sess_res.status_code == 200
                sid = sess_res.json()["session_id"]

                # SSE /reveal/stream (slot #5)
                rev_stream = await demo_cli.post(
                    f"/api/v1/sessions/{sid}/reveal/stream",
                    headers=allowed_origin,
                )
                assert rev_stream.status_code == 200
                assert "text/event-stream" in rev_stream.headers["content-type"]
                rev_events = _parse_sse_events(rev_stream.text)
                assert rev_events[0][0] == "stage"
                turn_types = [p["turn_type"] for name, p in rev_events if name == "turn"]
                assert turn_types == ["deep_explain_code", "question"]
                assert rev_events[-1] == ("done", {"status": "active"})

                # SSE /answer/stream (slot #6) -> completes session with verified citations
                ans_stream = await demo_cli.post(
                    f"/api/v1/sessions/{sid}/answer/stream",
                    headers=allowed_origin,
                    json={"answer": "CORS는 응답 읽기만 차단하고 단순 form POST는 도달합니다."},
                )
                assert ans_stream.status_code == 200
                ans_events = _parse_sse_events(ans_stream.text)
                assert ans_events[0][0] == "stage"
                assert ans_events[-1] == ("done", {"status": "completed"})

                # 7) 7th LLM call hits exact Redis sliding-window 429 + Retry-After!
                rate_limited = await demo_cli.post(
                    "/api/v1/ingest/web",
                    headers=allowed_origin,
                    json={"sample_id": "cors-csrf-fastapi"},
                )
                assert rate_limited.status_code == 429
                assert int(rate_limited.headers["retry-after"]) >= 1

                # Pre-generated preview session remains readable (200) even after 429!
                preview_res = await demo_cli.get(f"/api/v1/sessions/{preview_session_id}")
                assert preview_res.status_code == 200
                assert preview_res.json()["status"] == "completed"
                assert len(preview_res.json()["turns"]) == 4

                # 8) Owner password login, token-login, logout revocation, and CLI token survival
                assert (
                    await owner_cli.post(
                        "/api/v1/auth/login",
                        json={"email": owner_email, "password": "wrong-password"},
                    )
                ).status_code == 401

                login_ok = await owner_cli.post(
                    "/api/v1/auth/login",
                    json={"email": owner_email, "password": owner_password},
                )
                assert login_ok.status_code == 200
                assert login_ok.json()["is_demo"] is False
                assert (await owner_cli.get("/api/v1/me")).status_code == 200

                # Owner is NOT blocked by demo IP rate limit!
                owner_web = await owner_cli.post(
                    "/api/v1/ingest/web",
                    headers=allowed_origin,
                    json={"sample_id": "cors-csrf-fastapi"},
                )
                assert owner_web.status_code == 200

                # Valid allowlisted Referer (without Origin) passes CSRF + 260 KiB lockfile commit
                # strips uv.lock BEFORE CommitIngestRequest validation and masks secrets!
                large_gh_res = await owner_cli.post(
                    "/api/v1/ingest/web",
                    headers={"Referer": "http://localhost:3000/study"},
                    json={"github_commit_url": "https://github.com/wasw2123/demo/commit/deadbeef99"},
                )
                assert large_gh_res.status_code == 200, large_gh_res.text
                large_detail = await owner_cli.get(
                    f"/api/v1/queue/{large_gh_res.json()['ingested_item_id']}"
                )
                assert large_detail.status_code == 200
                large_diff_db = large_detail.json()["sanitized_diff"]
                assert "package-entry-0" not in large_diff_db
                assert "sk-largecommitsecret1234567890ab" not in large_diff_db
                assert "app/cors_large.py" in large_diff_db
                large_report = large_detail.json()["masking_report"]
                assert large_report["excluded_files"] == ["uv.lock"]
                assert large_report["masked_secret_count"] >= 1

                # Excluded-only GitHub commit URL (uv.lock only) -> clean 400 (NOT 500!)
                lock_only_res = await owner_cli.post(
                    "/api/v1/ingest/web",
                    headers=allowed_origin,
                    json={"github_commit_url": "https://github.com/wasw2123/demo/commit/000010c0"},
                )
                assert lock_only_res.status_code == 400

                # Logout revokes the web session cookie in DB; verify server-side expires_at was set
                saved_web_cookie = owner_cli.cookies.get("dt_session")
                assert saved_web_cookie is not None
                async with session_factory() as tok_db:
                    web_tok_row = await tok_db.scalar(
                        select(ApiToken).where(
                            ApiToken.token_hash == hash_api_token(saved_web_cookie)
                        )
                    )
                    assert web_tok_row is not None
                    assert web_tok_row.expires_at is not None
                    assert web_tok_row.expires_at > web_tok_row.created_at
                logout_res = await owner_cli.post(
                    "/api/v1/auth/logout",
                    headers=allowed_origin,
                )
                assert logout_res.status_code == 200
                assert (
                    await owner_cli.get(
                        "/api/v1/me",
                        headers={"Cookie": f"dt_session={saved_web_cookie}"},
                    )
                ).status_code == 401

                # Token-login creates a separate web cookie; logout leaves CLI token valid!
                tok_login = await owner_cli.post(
                    "/api/v1/auth/token-login",
                    json={"api_token": owner_cli_token},
                )
                assert tok_login.status_code == 200
                await owner_cli.post("/api/v1/auth/logout", headers=allowed_origin)
                cli_still_valid = await owner_cli.get(
                    "/api/v1/me",
                    headers={"Authorization": f"Bearer {owner_cli_token}"},
                )
                assert cli_still_valid.status_code == 200

                # 9) Auth brute-force IP rate limit (limit=5; 3 used above -> #4, #5 401, #6+ 429!)
                for _ in range(2):
                    fail_res = await owner_cli.post(
                        "/api/v1/auth/login",
                        json={"email": "nonexistent@deep-teaching.local", "password": "bad"},
                    )
                    assert fail_res.status_code == 401

                login_429 = await owner_cli.post(
                    "/api/v1/auth/login",
                    json={"email": owner_email, "password": owner_password},
                )
                assert login_429.status_code == 429
                assert int(login_429.headers["retry-after"]) >= 1

                token_login_429 = await owner_cli.post(
                    "/api/v1/auth/token-login",
                    json={"api_token": owner_cli_token},
                )
                assert token_login_429.status_code == 429
                assert int(token_login_429.headers["retry-after"]) >= 1
    finally:
        r_client.flushdb()
        r_client.close()
        await engine.dispose()
