"""Integration tests for M1.4: 2nd-layer masking, concept normalization, idempotency, queue."""

import json
import os
import subprocess
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select, text

from dt_backend.core.config import Settings
from dt_backend.core.database import build_engine, build_session_factory
from dt_backend.core.security import generate_api_token
from dt_backend.main import create_app
from dt_backend.models import ApiToken, Concept, IngestedItem, User, UserConceptMastery
from dt_backend.seeds.loader import load_all_seeds
from dt_backend.services.embedding_client import (
    DeterministicHashEmbeddingClient,
    OllamaEmbeddingClient,
)
from dt_backend.services.llm_client import MockLLMClient

ROOT_DIR = Path(__file__).resolve().parents[3]
BACKEND_DIR = ROOT_DIR / "backend"
SEEDS_DIR = ROOT_DIR / "seeds"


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


@pytest.mark.integration
async def test_ingest_dual_masking_normalization_idempotency_regression_and_queue() -> None:
    settings = Settings()
    db_url = settings.test_database_url
    _ensure_migrated(db_url)

    engine = build_engine(db_url)
    session_factory = build_session_factory(engine)
    embedder = OllamaEmbeddingClient(
        base_url=settings.embedding_base_url,
        model=settings.embedding_model,
        dimension=settings.embedding_dimension,
    )

    def llm_responder(_sys: str, user_prompt: str, tier: str) -> str:
        # Borderline normalization disambiguation prompt
        if "[기존 표준 개념 후보 3건]" in user_prompt:
            if "db-composite-index-column-order" in user_prompt:
                return json.dumps(
                    {
                        "matched_slug": "db-composite-index-column-order",
                        "reason": "동등 조건 선행과 정렬 컬럼 후행의 동일 개념",
                    }
                )
            return json.dumps({"matched_slug": None, "reason": "신규 개념"})

        # Commit 1: genuinely paraphrased concept (NOT copy-pasted from concepts.yaml) + new concept
        if "CREATE INDEX idx_orders" in user_prompt:
            return json.dumps(
                {
                    "concepts": [
                        {
                            "suggested_slug": "sql-multi-column-sort-order",
                            "domain": "db-sql",
                            "name": "다중 컬럼 인덱스 선행 컬럼 선택",
                            "summary": (
                                "WHERE 절의 등호 필터 열을 먼저 배치하고 ORDER BY 정렬 열을 "
                                "뒤에 두어야 정렬 연산 없이 범위 스캔이 가능하다."
                            ),
                            "code_evidence": "db/orders.sql L2",
                            "regression_risk": False,
                            "risk_reason": None,
                        },
                        {
                            "suggested_slug": "websocket-backpressure-queue-control",
                            "domain": "general",
                            "name": "WebSocket 백프레셔 송신 버퍼 제어",
                            "summary": (
                                "느린 클라이언트로 인해 소켓 송신 버퍼가 폭증할 때 "
                                "고수위 임계값으로 전송을 일시 중단한다."
                            ),
                            "code_evidence": "app/ws.py L10",
                            "regression_risk": False,
                            "risk_reason": None,
                        },
                    ]
                }
            )

        # Commit 2: regression risk on a concept that is currently 'pass' in PKB seed
        if "time.sleep(3)" in user_prompt:
            return json.dumps(
                {
                    "concepts": [
                        {
                            "suggested_slug": "fastapi-async-def-sync-blocking",
                            "domain": "python-async",
                            "name": "FastAPI async def 내부 동기 블로킹",
                            "summary": "async def 핸들러에서 time.sleep 호출 시 이벤트 루프 중단",
                            "code_evidence": "app/api.py:slow_endpoint",
                            "regression_risk": True,
                            "risk_reason": "async def 내부에 동기 time.sleep(3) 호출 감지",
                        }
                    ]
                }
            )

        return json.dumps({"concepts": []})

    mock_llm = MockLLMClient(responder=llm_responder)
    app = create_app(
        settings=Settings(database_url=db_url),
        engine=engine,
        llm_client=mock_llm,
        embedding_client=embedder,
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
                owner_email="owner@deep-teaching.local",
                issue_cli_token=True,
            )
            assert seed_summary.issued_api_token is not None
            assert seed_summary.owner_user_id is not None
            token = seed_summary.issued_api_token
            owner_id = seed_summary.owner_user_id
            initial_concept_count = await db.scalar(select(func.count()).select_from(Concept))
            assert initial_concept_count == 42

        auth_headers = {"Authorization": f"Bearer {token}"}

        async with app.router.lifespan_context(app):
            transport = ASGITransport(app=app)
            async with AsyncClient(transport=transport, base_url="http://test") as client:
                # 1) Excluded-only diff (.env) must be rejected with 400 and 0 LLM calls
                env_only = (
                    "diff --git a/.env b/.env\n"
                    "--- /dev/null\n"
                    "+++ b/.env\n"
                    "@@ -0,0 +1 @@\n"
                    "+AI_API_KEY=sk-live-secret1234567890abcdef\n"
                )
                bad_res = await client.post(
                    "/api/v1/ingest/commit",
                    headers=auth_headers,
                    json={"diff_text": env_only},
                )
                assert bad_res.status_code == 400
                assert len(mock_llm.calls) == 0

                # 2) Unmasked client diff -> backend MUST mask secrets before DB & LLM
                raw_commit_1 = (
                    "diff --git a/db/orders.sql b/db/orders.sql\n"
                    "--- a/db/orders.sql\n"
                    "+++ b/db/orders.sql\n"
                    "@@ -1,1 +1,3 @@\n"
                    "+-- conn: postgresql://admin:LeakPass99!@prod.db:5432/orders\n"
                    "+CREATE INDEX idx_orders ON orders (user_id, created_at DESC);\n"
                )
                r1 = await client.post(
                    "/api/v1/ingest/commit",
                    headers=auth_headers,
                    json={
                        "repo_name": "wasw2123/03-deep_teaching",
                        "commit_sha": "sha-commit-001",
                        "commit_message": "add composite index",
                        "user_note": "복합 인덱스 순서 맞는지 확인",
                        "diff_text": raw_commit_1,
                    },
                )
                assert r1.status_code == 200
                b1 = r1.json()
                assert b1["already_ingested"] is False
                assert b1["queue_status"] == "pending"
                assert b1["priority_score"] == 100
                assert b1["masking_report"]["masked_secret_count"] == 1

                # Verify LLM prompt NEVER saw raw DB password and uses untrusted_data fence
                assert all("LeakPass99!" not in call.user_prompt for call in mock_llm.calls)
                assert any("<untrusted_data_" in call.user_prompt for call in mock_llm.calls)
                assert any("Prompt Injection" in call.system_prompt for call in mock_llm.calls)

                # Verify pgvector normalization: existing seed matched + 1 brand-new concept added
                slugs_1 = {c["slug"] for c in b1["extracted_concepts"]}
                assert "db-composite-index-column-order" in slugs_1
                assert "websocket-backpressure-queue-control" in slugs_1
                calls_after_r1 = len(mock_llm.calls)

                # 3) Duplicate commit_sha -> idempotent response, 0 additional LLM calls
                r1_dup = await client.post(
                    "/api/v1/ingest/commit",
                    headers=auth_headers,
                    json={
                        "repo_name": "wasw2123/03-deep_teaching",
                        "commit_sha": "sha-commit-001",
                        "diff_text": raw_commit_1,
                    },
                )
                assert r1_dup.status_code == 200
                assert r1_dup.json()["already_ingested"] is True
                assert r1_dup.json()["ingested_item_id"] == b1["ingested_item_id"]
                assert len(mock_llm.calls) == calls_after_r1

                # 4) Ingest code with anti-pattern on a 'pass' concept -> triggers DB demotion
                r2 = await client.post(
                    "/api/v1/ingest/code",
                    headers=auth_headers,
                    json={
                        "target_spec": "app/api.py:1-5",
                        "diff_or_code_text": (
                            "import time\n"
                            "async def slow_endpoint():\n"
                            "    time.sleep(3)\n"
                            "    return {'ok': True}\n"
                        ),
                    },
                )
                assert r2.status_code == 200
                b2 = r2.json()
                assert b2["priority_score"] == 85
                assert b2["extracted_concepts"][0]["regression_detected"] is True
                calls_after_r2 = len(mock_llm.calls)

                # 5) Identical code snippet again -> analysis_cache_key hits (0 LLM calls!)
                r2_cached = await client.post(
                    "/api/v1/ingest/code",
                    headers=auth_headers,
                    json={
                        "target_spec": "app/api.py:1-5",
                        "diff_or_code_text": (
                            "import time\n"
                            "async def slow_endpoint():\n"
                            "    time.sleep(3)\n"
                            "    return {'ok': True}\n"
                        ),
                    },
                )
                assert r2_cached.status_code == 200
                assert len(mock_llm.calls) == calls_after_r2

                # 6) GET /api/v1/queue returns items strictly ordered by priority_score DESC
                q_res = await client.get("/api/v1/queue", headers=auth_headers)
                assert q_res.status_code == 200
                q_body = q_res.json()
                assert q_body["pending_count"] == 3
                scores = [item["priority_score"] for item in q_body["items"]]
                assert scores == [100, 85, 85]

                # 6b) Cross-tenant isolation: User B must NOT see User A's queue OR share cache
                other_raw, other_prefix, other_hash = generate_api_token()
                async with session_factory() as db_other:
                    other_user = User(email="other@example.com", auth_provider="local")
                    db_other.add(other_user)
                    await db_other.flush()
                    db_other.add(
                        ApiToken(
                            user_id=other_user.id,
                            name="other-cli",
                            token_prefix=other_prefix,
                            token_hash=other_hash,
                        )
                    )
                    await db_other.commit()

                other_headers = {"Authorization": f"Bearer {other_raw}"}
                other_queue = await client.get("/api/v1/queue", headers=other_headers)
                assert other_queue.status_code == 200
                assert other_queue.json()["pending_count"] == 0
                assert other_queue.json()["items"] == []

                calls_before_other = len(mock_llm.calls)
                other_ingest = await client.post(
                    "/api/v1/ingest/code",
                    headers=other_headers,
                    json={
                        "target_spec": "app/api.py:1-5",
                        "diff_or_code_text": (
                            "import time\n"
                            "async def slow_endpoint():\n"
                            "    time.sleep(3)\n"
                            "    return {'ok': True}\n"
                        ),
                    },
                )
                assert other_ingest.status_code == 200
                # Must NOT reuse User A's cached analysis across tenant boundary
                assert len(mock_llm.calls) > calls_before_other

        # 7) Verify DB side effects directly (no plain secrets, +1 concept, regression demoted)
        async with session_factory() as db:
            # Exactly 1 brand-new concept created (42 + 1 = 43); index concept reused seed
            assert (await db.scalar(select(func.count()).select_from(Concept))) == 43

            stored_item = await db.scalar(
                select(IngestedItem).where(IngestedItem.commit_sha == "sha-commit-001")
            )
            assert stored_item is not None
            assert "LeakPass99!" not in stored_item.sanitized_diff
            assert "admin:[REDACTED]@prod.db:5432/orders" in stored_item.sanitized_diff

            blocking_concept = await db.scalar(
                select(Concept).where(Concept.slug == "fastapi-async-def-sync-blocking")
            )
            assert blocking_concept is not None
            blocking_mastery = await db.scalar(
                select(UserConceptMastery).where(
                    UserConceptMastery.user_id == owner_id,
                    UserConceptMastery.concept_id == blocking_concept.id,
                )
            )
            assert blocking_mastery is not None
            assert blocking_mastery.status == "partial"
            assert blocking_mastery.pass_streak == 0
            assert blocking_mastery.regression_flagged is True
            assert "[재발 감지]" in (blocking_mastery.last_note or "")
    finally:
        await engine.dispose()


@pytest.mark.integration
async def test_b_plan_cli_2000_line_budget_and_truncation_marker_persistence() -> None:
    settings = Settings()
    db_url = settings.test_database_url
    _ensure_migrated(db_url)

    engine = build_engine(db_url)
    session_factory = build_session_factory(engine)
    embedder = DeterministicHashEmbeddingClient()

    def llm_responder(_sys: str, _user_prompt: str, _tier: str) -> str:
        return json.dumps(
            {
                "concepts": [
                    {
                        "suggested_slug": "rate-limit-lua-atomicity",
                        "domain": "cache-queue",
                        "name": "Redis Lua 원자적 슬라이딩 윈도우",
                        "summary": "ZREMRANGEBYSCORE/ZCARD/ZADD를 Lua로 단일 실행한다.",
                        "code_evidence": "src/core.py L10",
                        "regression_risk": False,
                        "risk_reason": None,
                    }
                ]
            }
        )

    app = create_app(
        settings=Settings(database_url=db_url),
        engine=engine,
        llm_client=MockLLMClient(responder=llm_responder),
        embedding_client=embedder,
    )

    raw_token, token_prefix, token_hash = generate_api_token()
    try:
        async with session_factory() as db:
            await db.execute(
                text("TRUNCATE TABLE doc_chunks, concepts, users RESTART IDENTITY CASCADE")
            )
            user = User(email="bplan-cli@deep-teaching.local", auth_provider="local")
            db.add(user)
            await db.flush()
            db.add(
                ApiToken(
                    user_id=user.id,
                    name="bplan-cli-tok",
                    token_prefix=token_prefix,
                    token_hash=token_hash,
                )
            )
            await db.commit()

        # 1,350-line CLI diff (> 1,000 default, < 2,000 server CLI cap) with CLI truncation marker
        core_lines = "\n".join(f"+core_val_{i} = {i}" for i in range(700))
        big_lines = "\n".join(f"+big_val_{i} = {i}" for i in range(640))
        cli_diff = (
            "diff --git a/src/core.py b/src/core.py\n"
            "--- a/src/core.py\n"
            "+++ b/src/core.py\n"
            "@@ -1,1 +1,700 @@\n"
            f"{core_lines}\n"
            "diff --git a/src/big.py b/src/big.py\n"
            "--- a/src/big.py\n"
            "+++ b/src/big.py\n"
            "@@ -1,1 +1,680 @@\n"
            f"{big_lines}\n"
            "# ... [dt: truncated 40 lines in src/big.py]\n"
        )
        assert len(cli_diff.splitlines()) >= 1345

        async with app.router.lifespan_context(app):
            async with AsyncClient(
                transport=ASGITransport(app=app), base_url="http://test"
            ) as client:
                res = await client.post(
                    "/api/v1/ingest/commit",
                    headers={"Authorization": f"Bearer {raw_token}"},
                    json={
                        "repo_name": "wasw2123/03-deep_teaching",
                        "commit_sha": "bplan-2000line-sha-001",
                        "commit_message": "large cli diff with fair-share marker",
                        "diff_text": cli_diff,
                    },
                )
                assert res.status_code == 200, res.text
                body = res.json()
                assert body["masking_report"]["truncated_lines"] is True
                assert body["masking_report"]["truncated_files"] == ["src/big.py"]

        async with session_factory() as db:
            stored = await db.scalar(
                select(IngestedItem).where(IngestedItem.commit_sha == "bplan-2000line-sha-001")
            )
            assert stored is not None
            # Must preserve > 1,300 lines (NOT re-chopped down to 1,000!)
            assert len(stored.sanitized_diff.splitlines()) >= 1340
            assert "# ... [dt: truncated 40 lines in src/big.py]" in stored.sanitized_diff
            assert stored.masking_report.get("truncated_lines") is True
            assert stored.masking_report.get("truncated_files") == ["src/big.py"]
    finally:
        await engine.dispose()
