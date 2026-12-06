"""Layer 4 live LLM quantitative evaluation across 25 golden cases (writes EVAL_REPORT.md)."""

import asyncio
import os
import subprocess
import time
from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlalchemy import select, text

from dt_backend.core.config import Settings
from dt_backend.core.database import build_engine, build_session_factory
from dt_backend.graph.nodes import (
    _GRADE_SYSTEM,
    build_grade_user_prompt,
    extract_question_criteria,
)
from dt_backend.graph.state import CitationDocDict, RubricGrade, verify_rubric_citations
from dt_backend.models import Concept
from dt_backend.seeds.loader import load_all_seeds
from dt_backend.services.embedding_client import build_embedding_client
from dt_backend.services.eval_harness import (
    GoldenEvalCase,
    RagCaseResult,
    RubricCaseResult,
    compute_rag_metrics,
    compute_rubric_metrics,
    find_expected_rank,
    load_golden_dataset,
    render_eval_report_markdown,
)
from dt_backend.services.llm_client import build_llm_client
from dt_backend.services.rag_retriever import HybridRagRetriever

ROOT_DIR = Path(__file__).resolve().parents[2]
BACKEND_DIR = ROOT_DIR / "backend"
GOLDEN_DATASET_PATH = Path(__file__).resolve().parent / "golden_dataset.jsonl"
EVAL_REPORT_PATH = ROOT_DIR / "docs" / "EVAL_REPORT.md"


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


@pytest.mark.live_llm
async def test_live_25_case_rag_and_rubric_quantitative_evaluation() -> None:
    """Run all 25 golden cases against real Postgres+bge-m3 and live LLM gateway, writing report."""
    settings = Settings()
    if not settings.ai_api_key.strip():
        pytest.skip("AI_API_KEY가 설정되지 않아 라이브 정량 평가를 건너뜁니다.")

    db_url = settings.test_database_url
    _upgrade_test_db(db_url)

    engine = build_engine(db_url)
    session_factory = build_session_factory(engine)
    embedder = build_embedding_client(settings)
    llm = build_llm_client(settings)
    retriever = HybridRagRetriever()
    cases = load_golden_dataset(GOLDEN_DATASET_PATH)

    try:
        async with session_factory() as db:
            await db.execute(
                text("TRUNCATE TABLE doc_chunks, concepts, users RESTART IDENTITY CASCADE")
            )
            await db.commit()
            seed_summary = await load_all_seeds(db, embedder, owner_email=None)
            total_doc_chunks = seed_summary.doc_chunks_upserted
            concepts_by_slug = {
                c.slug: c for c in (await db.scalars(select(Concept))).all()
            }

        # Stage 1: Global RAG evaluation (domain=None) + capture grounded docs for grading
        rag_results: list[RagCaseResult] = []
        docs_by_case: dict[str, list[CitationDocDict]] = {}

        async with session_factory() as db:
            for case in cases:
                hybrid_hits = await retriever.retrieve(
                    db, embedder, case.rag_query, domain=None, top_k=5
                )
                vector_hits = await retriever.retrieve_vector_only(
                    db, embedder, case.rag_query, domain=None, top_k=5
                )
                rag_results.append(
                    RagCaseResult(
                        case_id=case.case_id,
                        domain=case.domain,
                        expected_source=case.expected_doc_source,
                        expected_section=case.expected_doc_section,
                        hybrid_rank=find_expected_rank(
                            [(h.source_name, h.section_title) for h in hybrid_hits],
                            case.expected_doc_source,
                            case.expected_doc_section,
                        ),
                        vector_rank=find_expected_rank(
                            [(h.source_name, h.section_title) for h in vector_hits],
                            case.expected_doc_source,
                            case.expected_doc_section,
                        ),
                    )
                )
                docs_by_case[case.case_id] = [
                    CitationDocDict(
                        chunk_id=str(h.chunk_id),
                        source_name=h.source_name,
                        section_title=h.section_title,
                        source_url=h.source_url,
                        content=h.content,
                    )
                    for h in hybrid_hits[:4]
                ]

        rag_summary = compute_rag_metrics(rag_results)

        # Stage 2: Live Rubric + Citation evaluation via exact production prompt & verifier
        sem = asyncio.Semaphore(4)

        async def _grade_one(case: GoldenEvalCase) -> RubricCaseResult:
            concept = concepts_by_slug[case.concept_slug]
            docs = docs_by_case[case.case_id]
            async with sem:
                # Derive hidden checklist blindly from (concept, question, docs) ONLY
                criteria = await extract_question_criteria(
                    llm,
                    concept_name=concept.name,
                    concept_slug=concept.slug,
                    concept_summary=concept.summary,
                    question=case.question,
                    docs=docs,
                )
                prompt = build_grade_user_prompt(
                    concept_name=concept.name,
                    concept_slug=concept.slug,
                    concept_summary=concept.summary,
                    question=case.question,
                    expected_criteria=criteria,
                    docs=docs,
                    user_answer=case.user_answer,
                    diff_context=case.diff_context,
                )
                started = time.perf_counter()
                rubric, resp = await llm.complete_structured(
                    _GRADE_SYSTEM,
                    prompt,
                    RubricGrade,
                    tier="strong",
                    temperature=0.1,
                    max_tokens=2400,
                )
                elapsed_ms = int((time.perf_counter() - started) * 1000)

            verified = verify_rubric_citations(rubric, docs)
            return RubricCaseResult(
                case_id=case.case_id,
                domain=case.domain,
                expected_grade=case.expected_grade,
                predicted_grade=verified.grade,
                agreed=(verified.grade == case.expected_grade),
                is_false_positive=(case.expected_grade == "fail" and verified.grade == "pass"),
                valid_citation_count=len(verified.valid_citations),
                hallucinated_citation_count=len(verified.stripped_hallucinated_ids),
                citations_unverified=verified.citations_unverified,
                latency_ms=elapsed_ms,
                prompt_tokens=resp.prompt_tokens,
                completion_tokens=resp.completion_tokens,
                feedback_summary=verified.feedback_summary,
            )

        rubric_results = list(await asyncio.gather(*(_grade_one(c) for c in cases)))
        rubric_summary = compute_rubric_metrics(rubric_results)

        report_md = render_eval_report_markdown(
            generated_at_iso=datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            embedding_model=settings.embedding_model,
            strong_model=settings.ai_strong_model,
            rag_summary=rag_summary,
            rag_results=rag_results,
            rubric_summary=rubric_summary,
            rubric_results=rubric_results,
            total_doc_chunks=total_doc_chunks,
        )
        EVAL_REPORT_PATH.write_text(report_md, encoding="utf-8")
        print("\n" + report_md)

        # Enforce PRD / VERIFICATION quantitative acceptance thresholds
        assert rubric_summary.grade_agreement_rate >= 0.85, (
            f"Grade agreement {rubric_summary.grade_agreement_rate:.1%} < 85%"
        )
        assert rubric_summary.false_positive_rate < 0.05, (
            f"False positive rate {rubric_summary.false_positive_rate:.1%} >= 5%"
        )
        assert rubric_summary.citation_grounding_rate >= 0.95, (
            f"Citation grounding rate {rubric_summary.citation_grounding_rate:.1%} < 95%"
        )
    finally:
        await engine.dispose()
