"""Layer 4 RAG quantitative evaluation: Hybrid RRF vs Vector-only across all 25 golden cases."""

import os
import subprocess
from pathlib import Path

import pytest
from sqlalchemy import text

from dt_backend.core.config import Settings
from dt_backend.core.database import build_engine, build_session_factory
from dt_backend.seeds.loader import load_all_seeds
from dt_backend.services.embedding_client import build_embedding_client
from dt_backend.services.eval_harness import (
    RagCaseResult,
    compute_rag_metrics,
    find_expected_rank,
    load_golden_dataset,
)
from dt_backend.services.rag_retriever import HybridRagRetriever

ROOT_DIR = Path(__file__).resolve().parents[2]
BACKEND_DIR = ROOT_DIR / "backend"
GOLDEN_DATASET_PATH = Path(__file__).resolve().parent / "golden_dataset.jsonl"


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
async def test_rag_eval_25_golden_cases_hybrid_vs_vector_only() -> None:
    """Evaluate Hybrid RRF vs Vector-only globally (domain=None, expanded corpus) on 25 cases."""
    settings = Settings()
    db_url = settings.test_database_url
    _upgrade_test_db(db_url)

    engine = build_engine(db_url)
    session_factory = build_session_factory(engine)
    embedder = build_embedding_client(settings)
    retriever = HybridRagRetriever()
    cases = load_golden_dataset(GOLDEN_DATASET_PATH)

    try:
        async with session_factory() as db:
            await db.execute(
                text("TRUNCATE TABLE doc_chunks, concepts, users RESTART IDENTITY CASCADE")
            )
            await db.commit()
            seed_summary = await load_all_seeds(db, embedder, owner_email=None)
            total_chunks = seed_summary.doc_chunks_upserted

        results: list[RagCaseResult] = []
        async with session_factory() as db:
            for case in cases:
                # Search across ALL chunks globally (domain=None) for a rigorous benchmark
                hybrid_hits = await retriever.retrieve(
                    db, embedder, case.rag_query, domain=None, top_k=5
                )
                vector_hits = await retriever.retrieve_vector_only(
                    db, embedder, case.rag_query, domain=None, top_k=5
                )

                h_rank = find_expected_rank(
                    [(h.source_name, h.section_title) for h in hybrid_hits],
                    case.expected_doc_source,
                    case.expected_doc_section,
                )
                v_rank = find_expected_rank(
                    [(h.source_name, h.section_title) for h in vector_hits],
                    case.expected_doc_source,
                    case.expected_doc_section,
                )
                results.append(
                    RagCaseResult(
                        case_id=case.case_id,
                        domain=case.domain,
                        expected_source=case.expected_doc_source,
                        expected_section=case.expected_doc_section,
                        hybrid_rank=h_rank,
                        vector_rank=v_rank,
                    )
                )

        summary = compute_rag_metrics(results)
        print(
            f"\n[RAG EVAL 25 CASES | GLOBAL {total_chunks} CHUNKS | "
            f"BM25 CACHE hits={retriever.bm25_cache_hits} misses={retriever.bm25_cache_misses}]\n"
            f"  Hybrid RRF : R@1={summary.hybrid_recall_at_1:.1%} "
            f"R@3={summary.hybrid_recall_at_3:.1%} "
            f"R@5={summary.hybrid_recall_at_5:.1%} MRR={summary.hybrid_mrr:.4f}\n"
            f"  Vector Only: R@1={summary.vector_recall_at_1:.1%} "
            f"R@3={summary.vector_recall_at_3:.1%} "
            f"R@5={summary.vector_recall_at_5:.1%} MRR={summary.vector_mrr:.4f}\n"
            f"  Wins       : hybrid={summary.hybrid_rank_wins}, "
            f"vector={summary.vector_rank_wins}, ties={summary.ties}"
        )

        # Strict quality floor on global 23-chunk symptom-based search
        assert summary.hybrid_recall_at_5 >= 0.90, f"Hybrid Recall@5 too low: {summary}"
        assert summary.hybrid_recall_at_3 >= 0.80, f"Hybrid Recall@3 too low: {summary}"
        assert summary.hybrid_mrr >= summary.vector_mrr - 0.05, (
            f"Hybrid MRR regressed significantly vs vector-only: {summary}"
        )
        # Verify BM25 in-memory cache reused the index across all 25 queries (1 miss, 24 hits)
        assert retriever.bm25_cache_misses == 1
        assert retriever.bm25_cache_hits == len(cases) - 1
    finally:
        await engine.dispose()
