"""Integration tests for M1.3: real Ollama bge-m3 seed loading + Hybrid RAG Recall@3."""

import os
import subprocess
from pathlib import Path

import pytest
from sqlalchemy import func, select, text

from dt_backend.core.config import Settings
from dt_backend.core.database import build_engine, build_session_factory
from dt_backend.models import Concept, DocChunk, UserConceptMastery
from dt_backend.seeds.loader import load_all_seeds
from dt_backend.services.embedding_client import OllamaEmbeddingClient
from dt_backend.services.rag_retriever import HybridRagRetriever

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
async def test_seed_loader_idempotency_and_hybrid_rag_recall_at_3() -> None:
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
    retriever = HybridRagRetriever()

    try:
        async with session_factory() as db:
            await db.execute(
                text("TRUNCATE TABLE doc_chunks, concepts, users RESTART IDENTITY CASCADE")
            )
            await db.commit()

            # 1st seed load: embeds and inserts all 5-domain seeds + PKB initial mastery
            first = await load_all_seeds(
                db,
                embedder,
                seeds_dir=SEEDS_DIR,
                owner_email="owner@deep-teaching.local",
                issue_cli_token=True,
            )
            assert first.concepts_upserted >= 40
            assert first.doc_chunks_upserted >= 20
            assert first.mastery_seeded >= 20
            assert first.issued_api_token is not None

            concept_count_1 = await db.scalar(select(func.count()).select_from(Concept))
            chunk_count_1 = await db.scalar(select(func.count()).select_from(DocChunk))
            mastery_count_1 = await db.scalar(select(func.count()).select_from(UserConceptMastery))

            # 2nd seed load: must be 100% idempotent (0 duplicates, 0 re-seeded masteries)
            second = await load_all_seeds(
                db,
                embedder,
                seeds_dir=SEEDS_DIR,
                owner_email="owner@deep-teaching.local",
            )
            assert second.mastery_seeded == 0
            assert (await db.scalar(select(func.count()).select_from(Concept))) == concept_count_1
            assert (await db.scalar(select(func.count()).select_from(DocChunk))) == chunk_count_1
            assert (
                await db.scalar(select(func.count()).select_from(UserConceptMastery))
            ) == mastery_count_1

            # Benchmark Recall@3 across 6 representative developer queries spanning all 5 domains
            eval_cases = [
                ("SameSite=None 숨긴 form POST 제출과 CORS 정책", "CSRF"),
                ("WHERE user_id 동등 조건과 ORDER BY created_at 복합 인덱스 순서", "복합 인덱스"),
                ("FastAPI async def 내부 time.sleep 동기 블로킹 현상", "FastAPI async def"),
                ("SHA-256 대신 고유 Salt와 Argon2id 비밀번호 저장 이유", "Argon2id"),
                ("DB 수정 후 Redis 캐시 덮어쓰기 대신 키 삭제 DEL과 TTL", "Cache-Aside"),
                ("LangGraph interrupt 중단과 PostgresSaver 체크포인터 복원", "LangGraph"),
            ]

            hits_at_3 = 0
            for query, expected_title_keyword in eval_cases:
                results = await retriever.retrieve(db, embedder, query, top_k=3)
                assert len(results) == 3
                if any(expected_title_keyword in r.section_title for r in results):
                    hits_at_3 += 1

            recall_at_3 = hits_at_3 / len(eval_cases)
            assert recall_at_3 == 1.0, f"Expected Recall@3 == 1.0, got {recall_at_3}"
    finally:
        await engine.dispose()
