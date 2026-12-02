"""Live E2E smoke test (`@pytest.mark.live_llm`): real dt CLI -> uvicorn -> Postgres -> LLM."""

import asyncio
import os
import shutil
import socket
import subprocess
import threading
import time
from pathlib import Path

import httpx
import pytest
import uvicorn
from sqlalchemy import select, text
from typer.testing import CliRunner

from dt_backend.core.config import Settings
from dt_backend.core.database import build_engine, build_session_factory
from dt_backend.main import create_app
from dt_backend.models import DocChunk, IngestedItem, StudySession, StudyTurn
from dt_backend.seeds.loader import load_all_seeds
from dt_backend.services.embedding_client import OllamaEmbeddingClient
from dt_cli import main as cli_main

ROOT_DIR = Path(__file__).resolve().parents[2]
BACKEND_DIR = ROOT_DIR / "backend"
SEEDS_DIR = ROOT_DIR / "seeds"

runner = CliRunner()


def _pick_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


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


def _git(repo: Path, *args: str) -> str:
    git_bin = shutil.which("git")
    assert git_bin is not None
    proc = subprocess.run(
        [git_bin, *args],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


async def _prepare_seeded_test_db(settings: Settings) -> str:
    db_url = settings.test_database_url
    _ensure_migrated(db_url)
    engine = build_engine(db_url)
    session_factory = build_session_factory(engine)
    embedder = OllamaEmbeddingClient(
        base_url=settings.embedding_base_url,
        model=settings.embedding_model,
        dimension=settings.embedding_dimension,
    )
    try:
        async with session_factory() as db:
            await db.execute(
                text("TRUNCATE TABLE doc_chunks, concepts, users RESTART IDENTITY CASCADE")
            )
            await db.commit()
            summary = await load_all_seeds(
                db,
                embedder,
                seeds_dir=SEEDS_DIR,
                owner_email="live-e2e@deep-teaching.local",
                issue_cli_token=True,
            )
            assert summary.issued_api_token is not None
            return summary.issued_api_token
    finally:
        await engine.dispose()


async def _inspect_db_after_e2e(
    db_url: str,
) -> tuple[IngestedItem, StudySession, list[StudyTurn], set[str]]:
    engine = build_engine(db_url)
    session_factory = build_session_factory(engine)
    try:
        async with session_factory() as db:
            item = await db.scalar(
                select(IngestedItem).order_by(IngestedItem.created_at.desc()).limit(1)
            )
            session = await db.scalar(
                select(StudySession).order_by(StudySession.started_at.desc()).limit(1)
            )
            assert item is not None
            assert session is not None
            turns = list(
                (
                    await db.scalars(
                        select(StudyTurn)
                        .where(StudyTurn.session_id == session.id)
                        .order_by(StudyTurn.turn_index.asc())
                    )
                ).all()
            )
            doc_ids = {str(cid) for cid in (await db.scalars(select(DocChunk.id))).all()}
            return item, session, turns, doc_ids
    finally:
        await engine.dispose()


@pytest.mark.live_llm
def test_live_gateway_e2e_dt_commit_now_with_real_models_and_postgres(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Full end-to-end smoke test: real dt CLI -> uvicorn -> PostgreSQL + bge-m3 + live LLM."""
    settings = Settings()
    if not settings.ai_api_key.strip():
        pytest.skip("AI_API_KEY가 설정되지 않아 live_llm E2E 테스트를 건너뜁니다.")

    api_token = asyncio.run(_prepare_seeded_test_db(settings))
    port = _pick_free_port()
    base_url = f"http://127.0.0.1:{port}"

    live_settings = Settings(
        database_url=settings.test_database_url,
        ai_api_base_url=settings.ai_api_base_url,
        ai_api_key=settings.ai_api_key,
        ai_light_model=settings.ai_light_model,
        ai_strong_model=settings.ai_strong_model,
        ai_timeout_seconds=90.0,
        embedding_base_url=settings.embedding_base_url,
        embedding_model=settings.embedding_model,
        embedding_dimension=settings.embedding_dimension,
    )
    app = create_app(settings=live_settings)
    uv_config = uvicorn.Config(app=app, host="127.0.0.1", port=port, log_level="warning")
    server = uvicorn.Server(uv_config)
    server_thread = threading.Thread(target=server.run, daemon=True)
    server_thread.start()

    try:
        # Wait for live FastAPI + AsyncPostgresSaver lifespan startup
        deadline = time.monotonic() + 20.0
        healthy = False
        while time.monotonic() < deadline:
            try:
                r = httpx.get(f"{base_url}/health", timeout=2.0)
                if r.status_code == 200 and r.json().get("pgvector") is True:
                    healthy = True
                    break
            except httpx.HTTPError:
                time.sleep(0.2)
        assert healthy, "Live uvicorn server failed to become healthy within 20s"

        # Create a real temporary Git commit with CORS/CSRF code + fake secret for leak check
        repo = tmp_path / "live_repo"
        repo.mkdir()
        _git(repo, "init")
        _git(repo, "config", "user.email", "dev@example.com")
        _git(repo, "config", "user.name", "Live Test")
        (repo / "security_mw.py").write_text(
            "from fastapi import FastAPI\n"
            "from fastapi.middleware.cors import CORSMiddleware\n"
            "\n"
            'DB_URI = "postgresql://admin:LiveE2ESecret88!@prod.db:5432/app"\n'
            "\n"
            "def configure_cors(app: FastAPI) -> None:\n"
            "    app.add_middleware(\n"
            "        CORSMiddleware,\n"
            '        allow_origins=["https://app.example.com"],\n'
            "        allow_credentials=True,\n"
            '        allow_methods=["POST", "GET"],\n'
            '        allow_headers=["*"],\n'
            "    )\n",
            encoding="utf-8",
        )
        _git(repo, "add", "security_mw.py")
        _git(repo, "commit", "-m", "feat: configure FastAPI CORSMiddleware with credentials")

        # Answer 1st concept accurately, then /quit cleanly if multi-concept session continues
        answer_iter = iter(
            [
                (
                    "CORS는 브라우저가 교차 출처 JavaScript의 응답 본문 읽기를 제한하는 정책이며 "
                    "요청 전송 자체를 서버에서 차단하지 않습니다. 따라서 단순 HTML form POST처럼 "
                    "Preflight 없이 쿠키와 함께 전송되는 CSRF 요청은 CORS만으로 막을 수 없고 "
                    "SameSite 쿠키 속성이나 CSRF 토큰 검증이 별도로 필요합니다."
                ),
                "/quit",
            ]
        )
        monkeypatch.setattr(cli_main, "_prompt_fn", lambda _msg: next(answer_iter, "/quit"))
        monkeypatch.chdir(repo)

        res_commit = runner.invoke(
            cli_main.app,
            [
                "commit",
                "--msg",
                "CORS 설정만으로 CSRF form POST를 막을 수 있는지 확인",
                "--now",
                "--api-url",
                base_url,
                "--token",
                api_token,
            ],
            env={"COLUMNS": "120", "DT_TIMEOUT_SECONDS": "120"},
        )
        assert res_commit.exit_code == 0, f"dt commit --now failed:\n{res_commit.output}"
        assert "수집 등록 완료" in res_commit.output
        assert "채점 피드백 (grade_feedback)" in res_commit.output

        # Verify dt list and dt status against live server
        res_list = runner.invoke(
            cli_main.app,
            ["list", "--status", "all", "--api-url", base_url, "--token", api_token],
            env={"COLUMNS": "120"},
        )
        assert res_list.exit_code == 0, res_list.output

        res_status = runner.invoke(
            cli_main.app,
            ["status", "--api-url", base_url, "--token", api_token],
            env={"COLUMNS": "120"},
        )
        assert res_status.exit_code == 0, res_status.output
        assert "이해도 현황 요약" in res_status.output

        # Inspect real PostgreSQL side effects & strict invariants
        item, session, turns, real_doc_ids = asyncio.run(
            _inspect_db_after_e2e(settings.test_database_url)
        )
        assert "LiveE2ESecret88!" not in item.sanitized_diff
        assert "[REDACTED]" in item.sanitized_diff
        assert len(item.extracted_concepts) >= 1

        feedback_turns = [t for t in turns if t.turn_type == "grade_feedback"]
        assert len(feedback_turns) >= 1
        fb = feedback_turns[0]
        assert fb.rubric_result is not None
        assert fb.rubric_result.get("grade") in ("pass", "partial", "fail")
        assert fb.token_usage is not None
        assert int(fb.token_usage.get("prompt_tokens", 0)) > 0
        assert int(fb.token_usage.get("completion_tokens", 0)) > 0
        # Every stored citation MUST belong to real PostgreSQL doc_chunks (zero hallucination!)
        for cite in fb.citations:
            assert str(cite["chunk_id"]) in real_doc_ids
        # No turn content leaked the fake secret
        assert all("LiveE2ESecret88!" not in t.content for t in turns)
    finally:
        server.should_exit = True
        server_thread.join(timeout=10.0)
