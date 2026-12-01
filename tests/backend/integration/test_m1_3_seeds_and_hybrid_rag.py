"""Integration tests for M1.3: seed invariants, non-spoon-fed RAG Recall@3, and EXPLAIN checks."""

import os
import subprocess
from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlalchemy import func, select, text

from dt_backend.core.config import Settings
from dt_backend.core.database import build_engine, build_session_factory
from dt_backend.models import Concept, IngestedItem, UserConceptMastery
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
async def test_seed_invariants_explain_plan_and_symptom_based_hybrid_rag_recall() -> None:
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

            first = await load_all_seeds(
                db,
                embedder,
                seeds_dir=SEEDS_DIR,
                owner_email="owner@deep-teaching.local",
                issue_cli_token=True,
            )
            assert first.concepts_upserted == 42
            assert first.doc_chunks_upserted >= 20
            assert first.mastery_seeded == 22
            assert first.owner_user_id is not None

            # Simulate user completing a live study session: promote a 'fail' seed to 'pass'
            cors_concept = await db.scalar(
                select(Concept).where(Concept.slug == "http-cors-vs-csrf-preflight")
            )
            assert cors_concept is not None
            mastery_row = await db.scalar(
                select(UserConceptMastery).where(
                    UserConceptMastery.user_id == first.owner_user_id,
                    UserConceptMastery.concept_id == cors_concept.id,
                )
            )
            assert mastery_row is not None and mastery_row.status == "fail"
            mastery_row.status = "pass"
            mastery_row.pass_streak = 1
            mastery_row.last_verified_at = datetime.now(UTC)
            mastery_row.last_note = "실제 세션 통과 기록"
            await db.commit()

            # 2nd seed load MUST NOT overwrite live-verified mastery back to 'fail'
            second = await load_all_seeds(
                db,
                embedder,
                seeds_dir=SEEDS_DIR,
                owner_email="owner@deep-teaching.local",
            )
            assert second.mastery_seeded == 0
            assert (await db.scalar(select(func.count()).select_from(Concept))) == 42

            await db.refresh(mastery_row)
            assert mastery_row.status == "pass"
            assert mastery_row.last_note == "실제 세션 통과 기록"

            # Verify PostgreSQL planner uses composite index `ix_ingested_user_queue_priority`
            db.add(
                IngestedItem(
                    user_id=first.owner_user_id,
                    source_type="cli_commit",
                    repo_name="wasw2123/03-deep_teaching",
                    commit_sha="deadbeef01",
                    sanitized_diff="+x = 1",
                    queue_status="pending",
                    priority_score=100,
                )
            )
            await db.flush()
            await db.execute(text("SET LOCAL enable_seqscan = off"))
            plan_rows = (
                await db.scalars(
                    text(
                        "EXPLAIN SELECT id FROM ingested_items "
                        "WHERE user_id = :uid AND queue_status = 'pending' "
                        "ORDER BY priority_score DESC, created_at DESC LIMIT 10"
                    ),
                    {"uid": first.owner_user_id},
                )
            ).all()
            plan_text = "\n".join(plan_rows)
            assert "ix_ingested_user_queue_priority" in plan_text
            await db.rollback()

            # Symptom-driven & exact-identifier queries (avoiding spoon-fed section titles)
            eval_cases = [
                (
                    "웹 워커 프로세스를 4개로 늘렸더니 정각마다 예약 알림이 4번씩 중복 발송됨",
                    (
                        "Python asyncio & FastAPI Official Docs",
                        "멀티 워커 인프로세스 스케줄러 중복 실행과 구조적 해결",
                    ),
                ),
                (
                    "쿠폰 잔여 수량을 SELECT로 읽고 파이썬에서 1을 빼서 저장했더니 초과 발급 발생",
                    (
                        "PostgreSQL 16 & SQLAlchemy 2.0 Official Docs",
                        "갱신 손실(Lost Update) 방지 — 원자적 UPDATE · 비관적 잠금 · 낙관적 잠금",
                    ),
                ),
                (
                    "외부 도메인을 막아뒀는데도 숨겨진 HTML 폼 제출로 "
                    "상태 변경 요청이 서버에서 실행됨",
                    (
                        "MDN Web Docs & OWASP Cheat Sheet Series",
                        "CSRF(교차 사이트 요청 위조) 원리와 방어 수단",
                    ),
                ),
                (
                    "범용 고속 해시 함수는 GPU로 초당 수십억 번 대입이 가능해 DB 유출 시 위험함",
                    (
                        "MDN Web Docs & OWASP Cheat Sheet Series",
                        "비밀번호 저장(Salt + Argon2id/bcrypt) · API 토큰 해시 · Webhook HMAC",
                    ),
                ),
                (
                    "동시 수정 시 캐시 값을 새 값으로 덮어쓰면 순서가 역전되어 옛날 값이 계속 남음",
                    (
                        "Redis & Celery Official Documentation",
                        "Cache-Aside 읽기 패턴과 수정 시 키 삭제(Invalidate) + TTL 전략",
                    ),
                ),
                (
                    "WHERE user_id = 100 AND created_at >= '2026-11-01' ORDER BY created_at DESC",
                    (
                        "PostgreSQL 16 & SQLAlchemy 2.0 Official Docs",
                        "B-tree 인덱스와 복합 인덱스(Multicolumn Index) 컬럼 순서 규칙",
                    ),
                ),
                (
                    "hmac.compare_digest X-Hub-Signature-256",
                    (
                        "MDN Web Docs & OWASP Cheat Sheet Series",
                        "비밀번호 저장(Salt + Argon2id/bcrypt) · API 토큰 해시 · Webhook HMAC",
                    ),
                ),
                (
                    "AsyncPostgresSaver thread_id 상태 직렬화 복원",
                    (
                        "pgvector, Pydantic & LangGraph Official Docs",
                        "LangGraph StateGraph · 조건부 분기 · interrupt() 체크포인터 영속화",
                    ),
                ),
            ]

            hybrid_hits_at_3 = 0
            vector_hits_at_3 = 0
            for query, expected_pair in eval_cases:
                hybrid_res = await retriever.retrieve(db, embedder, query, top_k=3)
                vec_res = await retriever.retrieve_vector_only(db, embedder, query, top_k=3)

                if any((r.source_name, r.section_title) == expected_pair for r in hybrid_res):
                    hybrid_hits_at_3 += 1
                if any((r.source_name, r.section_title) == expected_pair for r in vec_res):
                    vector_hits_at_3 += 1

            hybrid_recall = hybrid_hits_at_3 / len(eval_cases)
            vector_recall = vector_hits_at_3 / len(eval_cases)
            assert hybrid_recall >= 0.875, (
                f"Hybrid Recall@3 dropped below threshold: {hybrid_recall} "
                f"(vector_only={vector_recall})"
            )
            assert hybrid_recall >= vector_recall
    finally:
        await engine.dispose()
