"""Real PostgreSQL 16 + Redis 7 + Ollama bge-m3 integration tests for M2.1 Webhook & Celery."""

import hashlib
import hmac
import json
import os
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import redis
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, text

from dt_backend.core.config import Settings
from dt_backend.core.database import build_engine, build_session_factory
from dt_backend.core.security import generate_api_token
from dt_backend.main import create_app
from dt_backend.models import ApiToken, Concept, IngestedItem, User, UserConceptMastery
from dt_backend.seeds.loader import load_all_seeds
from dt_backend.services.embedding_client import OllamaEmbeddingClient
from dt_backend.services.llm_client import MockLLMClient
from dt_backend.worker.celery_app import build_celery_app
from dt_backend.worker.tasks import (
    cleanup_expired_demo_users_async,
    ingest_webhook_commit_async,
)

ROOT_DIR = Path(__file__).resolve().parents[3]
BACKEND_DIR = ROOT_DIR / "backend"
SEEDS_DIR = ROOT_DIR / "seeds"

WEBHOOK_SECRET = "whsec_integration_secret_987654"
REDIS_TEST_DB_URL = "redis://localhost:6380/15"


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


def _sign_body(raw_body: bytes, secret: str = WEBHOOK_SECRET) -> str:
    return "sha256=" + hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()


class _MapCommitFetcher:
    def __init__(self, diffs_by_sha: dict[str, str]) -> None:
        self._diffs = diffs_by_sha
        self.fetch_calls: list[tuple[str, str]] = []

    async def fetch_commit_diff(self, repo_name: str, commit_sha: str) -> str:
        self.fetch_calls.append((repo_name, commit_sha))
        return self._diffs[commit_sha]


class _RealRedisCeleryDispatcher:
    """Dispatches tasks to a real Redis 7 broker DB 15 via Celery JSON serializer."""

    def __init__(self, redis_url: str) -> None:
        self._celery = build_celery_app(redis_url)

    def enqueue_github_commit(
        self,
        *,
        owner_email: str,
        repo_name: str,
        commit_sha: str,
        commit_message: str,
    ) -> str:
        async_result = self._celery.send_task(
            "dt_backend.worker.tasks.process_github_commit",
            args=[owner_email, repo_name, commit_sha, commit_message],
        )
        return str(async_result.id)


@pytest.mark.integration
async def test_m2_1_webhook_hmac_redis_queue_two_stage_filter_and_demo_cleanup() -> None:
    settings = Settings()
    db_url = settings.test_database_url
    _ensure_migrated(db_url)

    # Clear Redis test DB 15 before starting
    r_client = redis.Redis.from_url(REDIS_TEST_DB_URL)
    r_client.flushdb()

    engine = build_engine(db_url)
    session_factory = build_session_factory(engine)
    embedder = OllamaEmbeddingClient(
        base_url=settings.embedding_base_url,
        model=settings.embedding_model,
        dimension=settings.embedding_dimension,
    )

    def llm_responder(_sys: str, user_prompt: str, _tier: str) -> str:
        if "[기존 표준 개념 후보 3건]" in user_prompt:
            if "python-process-memory-isolation" in user_prompt:
                return json.dumps(
                    {
                        "matched_slug": "python-process-memory-isolation",
                        "reason": "동일 개념",
                    }
                )
            if "fastapi-async-def-sync-blocking" in user_prompt:
                return json.dumps(
                    {
                        "matched_slug": "fastapi-async-def-sync-blocking",
                        "reason": "동일 개념",
                    }
                )
            return json.dumps({"matched_slug": None, "reason": "신규"})

        if "WORKER_CACHE" in user_prompt:
            return json.dumps(
                {
                    "concepts": [
                        {
                            "suggested_slug": "worker-process-memory-separation",
                            "domain": "python-async",
                            "name": "운영체제 프로세스와 멀티 워커 메모리 격리",
                            "summary": (
                                "OS 프로세스는 독립 가상 메모리 공간을 가지므로 "
                                "멀티 워커 간 파이썬 전역 변수는 공유되지 않는다."
                            ),
                            "code_evidence": "app/worker.py L2",
                            "regression_risk": False,
                            "risk_reason": None,
                        }
                    ]
                }
            )

        if "requests.get" in user_prompt:
            return json.dumps(
                {
                    "concepts": [
                        {
                            "suggested_slug": "fastapi-blocking-in-async",
                            "domain": "python-async",
                            "name": "FastAPI async def 내부 동기 블로킹과 스레드 풀 위임",
                            "summary": (
                                "async def 핸들러 내부에서 동기 I/O 라이브러리 호출 시 "
                                "단일 스레드 이벤트 루프 전체가 블로킹된다."
                            ),
                            "code_evidence": "app/routes.py L4",
                            "regression_risk": True,
                            "risk_reason": "async def 내부 동기 requests.get 호출로 루프 블로킹",
                        }
                    ]
                }
            )
        return json.dumps({"concepts": []})

    mock_llm = MockLLMClient(responder=llm_responder)
    owner_email = "owner-m21@deep-teaching.local"
    dispatcher = _RealRedisCeleryDispatcher(REDIS_TEST_DB_URL)

    app = create_app(
        settings=Settings(
            database_url=db_url,
            redis_url=REDIS_TEST_DB_URL,
            github_webhook_secret=WEBHOOK_SECRET,
            github_webhook_owner_email=owner_email,
        ),
        engine=engine,
        llm_client=mock_llm,
        embedding_client=embedder,
        webhook_dispatcher=dispatcher,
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
            owner_token = seed_summary.issued_api_token
            owner_id = seed_summary.owner_user_id

        # ----------------------------------------------------------------------
        # 1. HTTP Webhook Security & Real Redis 7 Celery Enqueue
        # ----------------------------------------------------------------------
        async with app.router.lifespan_context(app):
            async with AsyncClient(
                transport=ASGITransport(app=app), base_url="http://test"
            ) as client:
                # Missing signature -> 401
                assert (
                    await client.post(
                        "/webhooks/github",
                        content=b"{}",
                        headers={"X-GitHub-Event": "push"},
                    )
                ).status_code == 401

                # Forged signature on invalid JSON -> 401 BEFORE JSON parsing (not 400!)
                assert (
                    await client.post(
                        "/webhooks/github",
                        content=b"not-even-json",
                        headers={
                            "X-GitHub-Event": "push",
                            "X-Hub-Signature-256": "sha256=" + "0" * 64,
                        },
                    )
                ).status_code == 401

                # Oversized body (> 1 MiB) -> 413
                big_body = b"x" * (1_048_576 + 64)
                assert (
                    await client.post(
                        "/webhooks/github",
                        content=big_body,
                        headers={
                            "X-GitHub-Event": "push",
                            "X-Hub-Signature-256": _sign_body(big_body),
                        },
                    )
                ).status_code == 413

                # Valid ping -> 200 pong
                ping_body = b'{"zen":"Keep it logically awesome."}'
                ping_res = await client.post(
                    "/webhooks/github",
                    content=ping_body,
                    headers={
                        "X-GitHub-Event": "ping",
                        "X-GitHub-Delivery": "deliv-ping-1",
                        "X-Hub-Signature-256": _sign_body(ping_body),
                    },
                )
                assert ping_res.status_code == 200
                assert ping_res.json()["status"] == "pong"

                # SSRF traversal repo_name with valid HMAC -> 400
                ssrf_body = json.dumps(
                    {
                        "ref": "refs/heads/main",
                        "repository": {"full_name": "evil/../169.254.169.254"},
                        "commits": [{"id": "aaaaaaa", "message": "ssrf", "distinct": True}],
                    }
                ).encode("utf-8")
                assert (
                    await client.post(
                        "/webhooks/github",
                        content=ssrf_body,
                        headers={
                            "X-GitHub-Event": "push",
                            "X-Hub-Signature-256": _sign_body(ssrf_body),
                        },
                    )
                ).status_code == 400

                # Valid push with 2 commits -> 202 Accepted & real JSON messages in Redis 7!
                push_body = json.dumps(
                    {
                        "ref": "refs/heads/main",
                        "repository": {"full_name": "wasw2123/03-deep_teaching"},
                        "commits": [
                            {"id": "1111111a", "message": "tiny change", "distinct": True},
                            {"id": "4444444d", "message": "blocking call", "distinct": True},
                        ],
                    }
                ).encode("utf-8")
                push_res = await client.post(
                    "/webhooks/github",
                    content=push_body,
                    headers={
                        "X-GitHub-Event": "push",
                        "X-GitHub-Delivery": "deliv-push-1",
                        "X-Hub-Signature-256": _sign_body(push_body),
                    },
                )
                assert push_res.status_code == 202
                push_json = push_res.json()
                assert push_json["status"] == "accepted"
                assert push_json["queued_commit_shas"] == ["1111111a", "4444444d"]
                assert len(push_json["queued_task_ids"]) == 2

                # Verify real Redis 7 queue contains 2 JSON-serialized Celery messages
                queued_raw = r_client.lrange("celery", 0, -1)
                assert len(queued_raw) == 2
                first_msg = json.loads(queued_raw[0].decode("utf-8"))
                assert first_msg["content-type"] == "application/json"
                expected_task = "dt_backend.worker.tasks.process_github_commit"
                assert first_msg["headers"]["task"] == expected_task

                # ------------------------------------------------------------------
                # 2. Async Worker Pipeline: 2-Stage Noise Filter + Regression + Idempotency
                # ------------------------------------------------------------------
                diffs = {
                    # Commit A: <5 lines -> Stage 1 skip (0 LLM calls)
                    "1111111a": (
                        "diff --git a/app/util.py b/app/util.py\n"
                        "--- a/app/util.py\n"
                        "+++ b/app/util.py\n"
                        "@@ -1,1 +1,2 @@\n"
                        "+x = 1\n"
                    ),
                    # Commit B: docs-only -> Stage 1 skip (0 LLM calls)
                    "2222222b": (
                        "diff --git a/README.md b/README.md\n"
                        "--- a/README.md\n"
                        "+++ b/README.md\n"
                        "@@ -1,1 +1,7 @@\n"
                        "+line 1\n+line 2\n+line 3\n+line 4\n+line 5\n+line 6\n"
                    ),
                    # Commit C: recently mastered pass concept only -> Stage 2 skip
                    "3333333c": (
                        "diff --git a/app/worker.py b/app/worker.py\n"
                        "--- a/app/worker.py\n"
                        "+++ b/app/worker.py\n"
                        "@@ -1,1 +1,7 @@\n"
                        "+WORKER_CACHE = {}\n"
                        "+def set_val(k, v):\n"
                        "+    WORKER_CACHE[k] = v\n"
                        "+    return len(WORKER_CACHE)\n"
                        "+def get_val(k):\n"
                        "+    return WORKER_CACHE.get(k)\n"
                    ),
                    # Commit D: pass concept WITH regression anti-pattern + raw secret
                    "4444444d": (
                        "diff --git a/app/routes.py b/app/routes.py\n"
                        "--- a/app/routes.py\n"
                        "+++ b/app/routes.py\n"
                        "@@ -1,1 +1,7 @@\n"
                        "+import requests\n"
                        '+API_KEY = "sk-webhooksecret1234567890abcdef"\n'
                        "+async def fetch_ext():\n"
                        "+    r = requests.get('https://api.example.com')\n"
                        "+    data = r.json()\n"
                        "+    return data\n"
                    ),
                    # Commit E: ~260 KiB diff (> MAX_DIFF_CHARS=200_000) with uv.lock + source
                    "5555555e": (
                        "diff --git a/uv.lock b/uv.lock\n"
                        "--- a/uv.lock\n"
                        "+++ b/uv.lock\n"
                        "@@ -1,1 +1,2800 @@\n"
                        + "\n".join(
                            f'+lock-pkg-{i} = "sha256:{"b" * 64}"' for i in range(2800)
                        )
                        + "\ndiff --git a/app/routes_large.py b/app/routes_large.py\n"
                        "--- a/app/routes_large.py\n"
                        "+++ b/app/routes_large.py\n"
                        "@@ -1,1 +1,7 @@\n"
                        "+import requests\n"
                        '+TOKEN = "sk-largelocksecret1234567890abcd"\n'
                        "+async def fetch_large():\n"
                        "+    r = requests.get('https://api.example.com/large')\n"
                        "+    data = r.json()\n"
                        "+    return data\n"
                    ),
                    # Commit F: excluded-only commit (uv.lock only) -> clean skip, zero LLM calls
                    "6666666f": (
                        "diff --git a/uv.lock b/uv.lock\n"
                        "--- a/uv.lock\n"
                        "+++ b/uv.lock\n"
                        "@@ -1,1 +1,3 @@\n"
                        '+package = "dependabot-bump"\n'
                    ),
                }
                fetcher = _MapCommitFetcher(diffs)

                async with session_factory() as db:
                    res_a = await ingest_webhook_commit_async(
                        db=db,
                        llm=mock_llm,
                        embedder=embedder,
                        fetcher=fetcher,
                        owner_email=owner_email,
                        repo_name="wasw2123/03-deep_teaching",
                        commit_sha="1111111a",
                        commit_message="tiny",
                    )
                    assert res_a.status == "skipped"
                    assert res_a.skip_reason == "too_few_changed_lines"
                    assert len(mock_llm.calls) == 0

                    res_b = await ingest_webhook_commit_async(
                        db=db,
                        llm=mock_llm,
                        embedder=embedder,
                        fetcher=fetcher,
                        owner_email=owner_email,
                        repo_name="wasw2123/03-deep_teaching",
                        commit_sha="2222222b",
                        commit_message="docs",
                    )
                    assert res_b.status == "skipped"
                    assert res_b.skip_reason == "docs_or_config_only"
                    assert len(mock_llm.calls) == 0

                    res_c = await ingest_webhook_commit_async(
                        db=db,
                        llm=mock_llm,
                        embedder=embedder,
                        fetcher=fetcher,
                        owner_email=owner_email,
                        repo_name="wasw2123/03-deep_teaching",
                        commit_sha="3333333c",
                        commit_message="mastered only",
                    )
                    assert res_c.status == "skipped"
                    assert res_c.skip_reason == "all_concepts_mastered"

                    res_d = await ingest_webhook_commit_async(
                        db=db,
                        llm=mock_llm,
                        embedder=embedder,
                        fetcher=fetcher,
                        owner_email=owner_email,
                        repo_name="wasw2123/03-deep_teaching",
                        commit_sha="4444444d",
                        commit_message="blocking call",
                    )
                    assert res_d.status == "ingested"
                    assert res_d.queue_status == "pending"
                    assert res_d.priority_score == 80

                    # Idempotent duplicate worker execution -> 0 extra GitHub fetches / 0 LLM calls
                    calls_before = (len(fetcher.fetch_calls), len(mock_llm.calls))
                    res_d_dup = await ingest_webhook_commit_async(
                        db=db,
                        llm=mock_llm,
                        embedder=embedder,
                        fetcher=fetcher,
                        owner_email=owner_email,
                        repo_name="wasw2123/03-deep_teaching",
                        commit_sha="4444444d",
                        commit_message="blocking call",
                    )
                    assert res_d_dup.status == "already_ingested"
                    assert res_d_dup.ingested_item_id == res_d.ingested_item_id
                    assert (len(fetcher.fetch_calls), len(mock_llm.calls)) == calls_before

                    # Verify DB state: secret masked + pass concept demoted & regression_flagged
                    stored_d = await db.scalar(
                        select(IngestedItem).where(IngestedItem.commit_sha == "4444444d")
                    )
                    assert stored_d is not None
                    assert "sk-webhooksecret1234567890abcdef" not in stored_d.sanitized_diff
                    assert "[REDACTED_API_KEY]" in stored_d.sanitized_diff

                    async_concept = await db.scalar(
                        select(Concept).where(Concept.slug == "fastapi-async-def-sync-blocking")
                    )
                    assert async_concept is not None
                    m_async = await db.scalar(
                        select(UserConceptMastery).where(
                            UserConceptMastery.user_id == owner_id,
                            UserConceptMastery.concept_id == async_concept.id,
                        )
                    )
                    assert m_async is not None
                    assert m_async.status == "partial"
                    assert m_async.regression_flagged is True

                # Re-sending same push webhook now detects duplicates BEFORE Redis enqueue!
                r_client.flushdb()
                dup_push_res = await client.post(
                    "/webhooks/github",
                    content=push_body,
                    headers={
                        "X-GitHub-Event": "push",
                        "X-Hub-Signature-256": _sign_body(push_body),
                    },
                )
                assert dup_push_res.status_code == 202
                assert dup_push_res.json()["queued_commit_shas"] == []
                assert dup_push_res.json()["duplicate_commit_shas"] == ["1111111a", "4444444d"]
                assert r_client.llen("celery") == 0

                # Queue API accurately surfaces Commit D + all 3 auto-skipped reason buckets
                q_res = await client.get(
                    "/api/v1/queue",
                    headers={"Authorization": f"Bearer {owner_token}"},
                )
                assert q_res.status_code == 200
                q_body = q_res.json()
                assert q_body["pending_count"] == 1
                assert q_body["skipped_count"] == 3
                assert q_body["skipped_by_reason"] == {
                    "too_few_changed_lines": 1,
                    "docs_or_config_only": 1,
                    "all_concepts_mastered": 1,
                }

                # Commit E (~260 KiB with uv.lock): pre-masked BEFORE CommitIngestRequest validation
                assert len(diffs["5555555e"]) > 200_000
                async with session_factory() as db:
                    res_e = await ingest_webhook_commit_async(
                        db=db,
                        llm=mock_llm,
                        embedder=embedder,
                        fetcher=fetcher,
                        owner_email=owner_email,
                        repo_name="wasw2123/03-deep_teaching",
                        commit_sha="5555555e",
                        commit_message="large lockfile + blocking call",
                    )
                    assert res_e.status == "ingested"
                    stored_e = await db.scalar(
                        select(IngestedItem).where(IngestedItem.commit_sha == "5555555e")
                    )
                    assert stored_e is not None
                    assert "lock-pkg-0" not in stored_e.sanitized_diff
                    assert "sk-largelocksecret1234567890abcd" not in stored_e.sanitized_diff
                    assert "fetch_large" in stored_e.sanitized_diff
                    # Verify pre-sanitization did NOT erase masking_report audit fidelity
                    assert stored_e.masking_report.get("excluded_files") == ["uv.lock"]
                    assert int(stored_e.masking_report.get("masked_secret_count") or 0) >= 1

                    # Commit F (excluded-only uv.lock): cleanly skipped without ValidationError
                    llm_calls_before_f = len(mock_llm.calls)
                    res_f = await ingest_webhook_commit_async(
                        db=db,
                        llm=mock_llm,
                        embedder=embedder,
                        fetcher=fetcher,
                        owner_email=owner_email,
                        repo_name="wasw2123/03-deep_teaching",
                        commit_sha="6666666f",
                        commit_message="chore(deps): bump uv.lock only",
                    )
                    assert res_f.status == "skipped"
                    assert res_f.skip_reason == "empty_or_excluded_only"
                    assert len(mock_llm.calls) == llm_calls_before_f
                    stored_f = await db.scalar(
                        select(IngestedItem).where(IngestedItem.commit_sha == "6666666f")
                    )
                    assert stored_f is not None
                    assert stored_f.masking_report.get("excluded_files") == ["uv.lock"]

        # ----------------------------------------------------------------------
        # 3. Expired Demo User Cleanup Task (`ON DELETE CASCADE` verified)
        # ----------------------------------------------------------------------
        async with session_factory() as db:
            now = datetime.now(UTC)
            expired_demo = User(
                email=None,
                auth_provider="demo",
                is_demo=True,
                expires_at=now - timedelta(hours=1),
            )
            active_demo = User(
                email=None,
                auth_provider="demo",
                is_demo=True,
                expires_at=now + timedelta(hours=12),
            )
            db.add_all([expired_demo, active_demo])
            await db.flush()
            _, pfx, thash = generate_api_token()
            db.add(
                ApiToken(
                    user_id=expired_demo.id,
                    name="expired-demo-tok",
                    token_prefix=pfx,
                    token_hash=thash,
                )
            )
            db.add(
                IngestedItem(
                    user_id=expired_demo.id,
                    source_type="web_input",
                    sanitized_diff="+x = 1",
                )
            )
            await db.commit()
            expired_id = expired_demo.id
            active_id = active_demo.id

            deleted = await cleanup_expired_demo_users_async(db, now=now)
            assert deleted == 1
            assert await db.scalar(select(User).where(User.id == expired_id)) is None
            assert await db.scalar(select(User).where(User.id == active_id)) is not None
            assert await db.scalar(select(User).where(User.id == owner_id)) is not None
            assert await db.scalar(select(ApiToken).where(ApiToken.user_id == expired_id)) is None
            assert (
                await db.scalar(select(IngestedItem).where(IngestedItem.user_id == expired_id))
                is None
            )
    finally:
        r_client.flushdb()
        r_client.close()
        await engine.dispose()
