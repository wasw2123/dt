"""Layer 1 unit tests for golden eval dataset integrity and metric calculation math."""

from pathlib import Path

from dt_backend.seeds.chunker import load_and_validate_seed_files
from dt_backend.services.eval_harness import (
    RagCaseResult,
    RubricCaseResult,
    compute_rag_metrics,
    compute_rubric_metrics,
    find_expected_rank,
    load_golden_dataset,
    render_eval_report_markdown,
)

SEEDS_DIR = Path(__file__).resolve().parents[2] / "seeds"
GOLDEN_DATASET_PATH = Path(__file__).resolve().parent / "golden_dataset.jsonl"


def test_golden_dataset_integrity_balance_and_no_spoon_fed_queries() -> None:
    cases = load_golden_dataset(GOLDEN_DATASET_PATH)
    assert 20 <= len(cases) <= 30
    assert len(cases) == 25

    concepts, _, chunks = load_and_validate_seed_files(SEEDS_DIR)
    concept_by_slug = {c.slug: c for c in concepts}
    chunk_pairs = {(ch.source_name, ch.section_title) for ch in chunks}

    domain_counts: dict[str, int] = {}
    grade_counts: dict[str, int] = {}
    misconception_fail_count = 0

    for case in cases:
        # 1. Exact referential integrity against real seed concepts & doc chunks
        assert case.concept_slug in concept_by_slug, f"Unknown concept slug: {case.concept_slug}"
        assert concept_by_slug[case.concept_slug].domain == case.domain
        assert (case.expected_doc_source, case.expected_doc_section) in chunk_pairs, (
            f"Missing doc chunk pair for {case.case_id}: "
            f"({case.expected_doc_source!r}, {case.expected_doc_section!r})"
        )

        # 2. Anti-easy-pass guard: rag_query must NOT verbatim copy the section title
        assert case.expected_doc_section.lower() not in case.rag_query.lower(), (
            f"Spoon-fed rag_query detected in {case.case_id}"
        )

        domain_counts[case.domain] = domain_counts.get(case.domain, 0) + 1
        grade_counts[case.expected_grade] = grade_counts.get(case.expected_grade, 0) + 1
        if case.expected_grade == "fail" and case.misconception_trap:
            misconception_fail_count += 1

    # Balanced coverage across all 5 domains and all 3 grades
    assert domain_counts == {
        "python-async": 5,
        "db-sql": 5,
        "http-security": 5,
        "cache-queue": 5,
        "llm-rag": 5,
    }
    assert grade_counts["pass"] >= 8
    assert grade_counts["partial"] >= 7
    assert grade_counts["fail"] >= 7
    assert misconception_fail_count == grade_counts["fail"]


def test_eval_metric_calculators_handle_false_positives_hallucinations_and_rank_ties() -> None:
    hits = [
        ("Doc A", "Section 1"),
        ("Doc B", "Section 2"),
        ("Doc C", "Section 3"),
    ]
    assert find_expected_rank(hits, "Doc B", "Section 2") == 2
    assert find_expected_rank(hits, "Doc B", "Wrong Section") is None

    rag_results = [
        RagCaseResult(
            case_id="c1",
            domain="db-sql",
            expected_source="S",
            expected_section="T",
            hybrid_rank=1,
            vector_rank=3,
        ),
        RagCaseResult(
            case_id="c2",
            domain="http-security",
            expected_source="S",
            expected_section="T",
            hybrid_rank=2,
            vector_rank=2,
        ),
        RagCaseResult(
            case_id="c3",
            domain="llm-rag",
            expected_source="S",
            expected_section="T",
            hybrid_rank=4,
            vector_rank=None,
        ),
        RagCaseResult(
            case_id="c4",
            domain="cache-queue",
            expected_source="S",
            expected_section="T",
            hybrid_rank=3,
            vector_rank=1,
        ),
    ]
    rag_summary = compute_rag_metrics(rag_results)
    assert rag_summary.hybrid_recall_at_1 == 0.25
    assert rag_summary.hybrid_recall_at_3 == 0.75
    assert rag_summary.hybrid_recall_at_5 == 1.0
    assert rag_summary.vector_recall_at_5 == 0.75
    assert rag_summary.hybrid_rank_wins == 2
    assert rag_summary.vector_rank_wins == 1
    assert rag_summary.ties == 1

    rubric_results = [
        RubricCaseResult(
            case_id="r1",
            domain="db-sql",
            expected_grade="pass",
            predicted_grade="pass",
            agreed=True,
            is_false_positive=False,
            valid_citation_count=2,
            hallucinated_citation_count=0,
            citations_unverified=False,
            latency_ms=1200,
            prompt_tokens=900,
            completion_tokens=200,
            feedback_summary="ok",
        ),
        RubricCaseResult(
            case_id="r2",
            domain="http-security",
            expected_grade="fail",
            predicted_grade="pass",  # false positive!
            agreed=False,
            is_false_positive=True,
            valid_citation_count=1,
            hallucinated_citation_count=1,
            citations_unverified=False,
            latency_ms=3500,
            prompt_tokens=1100,
            completion_tokens=300,
            feedback_summary="wrongly passed",
        ),
        RubricCaseResult(
            case_id="r3",
            domain="python-async",
            expected_grade="fail",
            predicted_grade="fail",
            agreed=True,
            is_false_positive=False,
            valid_citation_count=0,
            hallucinated_citation_count=1,
            citations_unverified=True,
            latency_ms=2200,
            prompt_tokens=1000,
            completion_tokens=250,
            feedback_summary="caught misconception",
        ),
    ]
    rubric_summary = compute_rubric_metrics(rubric_results)
    assert rubric_summary.agreed_count == 2
    assert rubric_summary.false_positive_count == 1
    assert rubric_summary.fail_case_count == 2
    assert rubric_summary.false_positive_rate == 0.5
    assert rubric_summary.valid_cited_claims == 3
    assert rubric_summary.hallucinated_cited_claims == 2
    assert rubric_summary.citation_grounding_rate == 0.6
    assert rubric_summary.citation_hallucination_rate == 0.4
    assert rubric_summary.unverified_case_count == 1
    assert rubric_summary.p50_latency_ms == 2200
    assert rubric_summary.p95_latency_ms == 3500

    md = render_eval_report_markdown(
        generated_at_iso="2026-12-02T00:00:00Z",
        embedding_model="bge-m3",
        strong_model="gpt-5.5",
        rag_summary=rag_summary,
        rag_results=rag_results,
        rubric_summary=rubric_summary,
        rubric_results=rubric_results,
    )
    assert "## 1. 하이브리드 RAG" in md
    assert "## 2. LLM 루브릭 채점" in md
    assert "| `r2` |" in md
