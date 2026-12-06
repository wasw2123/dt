"""Integration tests for M3.2: X-Request-ID middleware, latency/token metrics, tenant isolation."""

import json
import os
import subprocess
import uuid
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text

from dt_backend.core.config import Settings
from dt_backend.core.database import build_engine, build_session_factory
from dt_backend.core.security import generate_api_token
from dt_backend.main import create_app
from dt_backend.models import ApiToken, Concept, IngestedItem, StudySession, StudyTurn, User
from dt_backend.services.embedding_client import DeterministicHashEmbeddingClient
from dt_backend.services.llm_client import MockLLMClient

ROOT_DIR = Path(__file__).resolve().parents[3]
BACKEND_DIR = ROOT_DIR / "backend"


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


class _CrashingStudyGraph:
    async def ainvoke(
        self,
        _state_or_command: object,
        *,
        config: dict[str, dict[str, str]],
    ) -> dict[str, object]:
        del config
        raise RuntimeError("redis://:StreamSecret88@redis:6379/0 unexpected driver crash")


def _upgrade_test_db(db_url: str) -> None:
    env = dict(os.environ, ALEMBIC_DATABASE_URL=db_url)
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
async def test_m3_2_request_id_headers_and_tenant_isolated_metrics() -> None:
    settings = Settings(log_format="json")
    db_url = settings.test_database_url
    _upgrade_test_db(db_url)

    engine = build_engine(db_url)
    session_factory = build_session_factory(engine)
    app_settings = Settings(
        database_url=db_url,
        redis_url="redis://localhost:6380/14",
        log_format="json",
    )
    app = create_app(
        settings=app_settings,
        engine=engine,
        llm_client=MockLLMClient([]),
        embedding_client=DeterministicHashEmbeddingClient(),
    )

    @app.get("/_test/crash")
    async def _test_crash_route() -> dict[str, str]:
        raise RuntimeError("postgresql://admin:RawCrashPass99@db/prod")

    alice_raw, alice_prefix, alice_hash = generate_api_token()
    bob_raw, bob_prefix, bob_hash = generate_api_token()

    try:
        async with session_factory() as db:
            await db.execute(
                text(
                    "TRUNCATE TABLE study_turns, study_sessions, ingested_items, "
                    "user_concept_mastery, concepts, api_tokens, users "
                    "RESTART IDENTITY CASCADE"
                )
            )
            alice = User(email="alice-obs@example.com", auth_provider="local", is_demo=False)
            bob = User(email="bob-obs@example.com", auth_provider="local", is_demo=False)
            concept = Concept(
                slug="obs-test-concept",
                domain="python-async",
                name="관측성 테스트 개념",
                summary="요약",
                prerequisites=[],
                is_seed=False,
            )
            db.add_all([alice, bob, concept])
            await db.flush()

            db.add_all(
                [
                    ApiToken(
                        user_id=alice.id,
                        name="alice-tok",
                        token_prefix=alice_prefix,
                        token_hash=alice_hash,
                    ),
                    ApiToken(
                        user_id=bob.id,
                        name="bob-tok",
                        token_prefix=bob_prefix,
                        token_hash=bob_hash,
                    ),
                ]
            )

            alice_item = IngestedItem(
                user_id=alice.id,
                source_type="cli_commit",
                sanitized_diff="+print('a')",
                queue_status="completed",
                priority_score=85,
            )
            bob_item = IngestedItem(
                user_id=bob.id,
                source_type="cli_commit",
                sanitized_diff="+print('b')",
                queue_status="completed",
                priority_score=85,
            )
            db.add_all([alice_item, bob_item])
            await db.flush()

            alice_session = StudySession(
                id=uuid.uuid4(),
                user_id=alice.id,
                ingested_item_id=alice_item.id,
                langgraph_thread_id=f"obs-alice-{uuid.uuid4().hex}",
                target_concept_ids=[str(concept.id)],
                current_concept_index=1,
                status="completed",
            )
            bob_session = StudySession(
                id=uuid.uuid4(),
                user_id=bob.id,
                ingested_item_id=bob_item.id,
                langgraph_thread_id=f"obs-bob-{uuid.uuid4().hex}",
                target_concept_ids=[str(concept.id)],
                current_concept_index=0,
                status="active",
            )
            db.add_all([alice_session, bob_session])
            await db.flush()

            db.add_all(
                [
                    StudyTurn(
                        session_id=alice_session.id,
                        concept_id=concept.id,
                        turn_index=0,
                        turn_type="brief_explain",
                        drilldown_level=0,
                        content="설명",
                        token_usage={
                            "model": "gpt-5.4-mini",
                            "prompt_tokens": 1000,
                            "completion_tokens": 250,
                            "call_count": 1,
                            "latency_ms": 850,
                        },
                    ),
                    StudyTurn(
                        session_id=alice_session.id,
                        concept_id=concept.id,
                        turn_index=1,
                        turn_type="user_answer",
                        drilldown_level=0,
                        content="사용자 답변",
                        token_usage=None,
                    ),
                    StudyTurn(
                        session_id=alice_session.id,
                        concept_id=concept.id,
                        turn_index=2,
                        turn_type="grade_feedback",
                        drilldown_level=0,
                        content="채점 완료",
                        token_usage={
                            "model": "gpt-5.5",
                            "prompt_tokens": 2000,
                            "completion_tokens": 500,
                            "call_count": 2,
                            "latency_ms": 3100,
                        },
                    ),
                    StudyTurn(
                        session_id=bob_session.id,
                        concept_id=concept.id,
                        turn_index=0,
                        turn_type="question",
                        drilldown_level=0,
                        content="밥 질문",
                        token_usage={
                            "model": "gpt-5.4-mini",
                            "prompt_tokens": 9999,
                            "completion_tokens": 9999,
                            "call_count": 5,
                            "latency_ms": 9999,
                        },
                    ),
                ]
            )
            await db.commit()
            alice_session_id = alice_session.id
            bob_session_id = bob_session.id

        async with app.router.lifespan_context(app):
            transport = ASGITransport(app=app)
            async with AsyncClient(transport=transport, base_url="http://test") as client:
                # 1) /health echoes valid X-Request-ID and checks Redis
                health_res = await client.get(
                    "/health",
                    headers={"X-Request-ID": "trace-health-001"},
                )
                assert health_res.status_code == 200
                assert health_res.headers["X-Request-ID"] == "trace-health-001"
                health_body = health_res.json()
                assert health_body["database"] == "ok"
                assert health_body["redis"] == "ok"
                assert health_body["pgvector"] is True

                # 2) Malicious X-Request-ID (CRLF/spaces) is replaced with safe UUID hex
                bad_req_res = await client.get(
                    "/api/v1/me",
                    headers={"X-Request-ID": "bad header with spaces"},
                )
                assert bad_req_res.status_code == 401
                replaced_id = bad_req_res.headers["X-Request-ID"]
                assert replaced_id != "bad header with spaces"
                assert len(replaced_id) == 32

                # 3) Alice reads her own session metrics -> exact stage & model aggregation
                alice_headers = {"Authorization": f"Bearer {alice_raw}"}
                bob_headers = {"Authorization": f"Bearer {bob_raw}"}
                s_res = await client.get(
                    f"/api/v1/metrics/sessions/{alice_session_id}",
                    headers=alice_headers,
                )
                assert s_res.status_code == 200, s_res.text
                s_data = s_res.json()
                assert s_data["turn_count"] == 3
                assert s_data["llm_calls"] == 3
                assert s_data["prompt_tokens"] == 3000
                assert s_data["completion_tokens"] == 750
                assert s_data["total_tokens"] == 3750
                assert s_data["total_latency_ms"] == 3950
                assert s_data["estimated_usd"] > 0
                stages = {row["turn_type"]: row for row in s_data["by_stage"]}
                assert stages["brief_explain"]["avg_latency_ms"] == 850
                assert stages["grade_feedback"]["llm_calls"] == 2
                models = {row["model"]: row for row in s_data["by_model"]}
                assert models["gpt-5.4-mini"]["prompt_tokens"] == 1000
                assert models["gpt-5.5"]["prompt_tokens"] == 2000

                # 4) IDOR check: Alice CANNOT read Bob's session metrics (404)
                idor_res = await client.get(
                    f"/api/v1/metrics/sessions/{bob_session_id}",
                    headers=alice_headers,
                )
                assert idor_res.status_code == 404

                # 5) Tenant isolation: Alice's usage excludes Bob's 9999 tokens completely
                u_res = await client.get("/api/v1/metrics/usage?days=30", headers=alice_headers)
                assert u_res.status_code == 200
                u_data = u_res.json()
                assert u_data["session_count"] == 1
                assert u_data["completed_session_count"] == 1
                assert u_data["prompt_tokens"] == 3000
                assert u_data["completion_tokens"] == 750
                assert u_data["total_latency_ms"] == 3950

                # Bob sees only his own usage
                bob_u_res = await client.get("/api/v1/metrics/usage?days=30", headers=bob_headers)
                assert bob_u_res.status_code == 200
                assert bob_u_res.json()["prompt_tokens"] == 9999

                # 6) Unhandled 500 middleware returns safe JSON + matching request_id, zero secrets
                crash_res = await client.get(
                    "/_test/crash",
                    headers={"X-Request-ID": "req-crash-500"},
                )
                assert crash_res.status_code == 500
                assert crash_res.headers["X-Request-ID"] == "req-crash-500"
                crash_body = crash_res.json()
                assert crash_body["request_id"] == "req-crash-500"
                assert "RawCrashPass99" not in crash_res.text
                assert "postgresql://" not in crash_res.text
                assert "Traceback" not in crash_res.text

                # 7) Mid-stream SSE unexpected RuntimeError returns safe 500 error event + req ID
                original_graph = app.state.study_graph
                app.state.study_graph = _CrashingStudyGraph()
                try:
                    ans_sse = await client.post(
                        f"/api/v1/sessions/{bob_session_id}/answer/stream",
                        headers={**bob_headers, "X-Request-ID": "req-sse-crash-1"},
                        json={"answer": "스트리밍 중 예외 테스트"},
                    )
                    assert ans_sse.status_code == 200
                    assert "StreamSecret88" not in ans_sse.text
                    assert "redis://" not in ans_sse.text
                    assert "Traceback" not in ans_sse.text
                    ans_events = _parse_sse_events(ans_sse.text)
                    assert ans_events[0][0] == "stage"
                    assert ans_events[-1][0] == "error"
                    assert ans_events[-1][1]["status_code"] == 500
                    assert ans_events[-1][1]["request_id"] == "req-sse-crash-1"

                    rev_sse = await client.post(
                        f"/api/v1/sessions/{bob_session_id}/reveal/stream",
                        headers={**bob_headers, "X-Request-ID": "req-sse-crash-2"},
                    )
                    assert rev_sse.status_code == 200
                    assert "StreamSecret88" not in rev_sse.text
                    assert "redis://" not in rev_sse.text
                    assert "Traceback" not in rev_sse.text
                    rev_events = _parse_sse_events(rev_sse.text)
                    assert rev_events[0][0] == "stage"
                    assert rev_events[-1][0] == "error"
                    assert rev_events[-1][1]["status_code"] == 500
                    assert rev_events[-1][1]["request_id"] == "req-sse-crash-2"
                finally:
                    app.state.study_graph = original_graph
    finally:
        await engine.dispose()
