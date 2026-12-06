"""Strictly typed quantitative evaluation harness for Hybrid RAG and Rubric/Citation quality."""

import json
import math
from collections.abc import Sequence
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field

from dt_backend.graph.state import GradeLiteral

DomainLiteral = Literal["python-async", "db-sql", "http-security", "cache-queue", "llm-rag"]


class GoldenEvalCase(BaseModel):
    case_id: str = Field(min_length=3, max_length=64)
    domain: DomainLiteral
    concept_slug: str = Field(min_length=3, max_length=120)
    diff_context: str = Field(min_length=10)
    question: str = Field(min_length=10)
    rag_query: str = Field(min_length=10)
    user_answer: str = Field(min_length=10)
    expected_grade: GradeLiteral
    expected_doc_source: str = Field(min_length=3)
    expected_doc_section: str = Field(min_length=3)
    misconception_trap: bool = False
    rationale: str = Field(min_length=5)


class RagCaseResult(BaseModel):
    case_id: str
    domain: DomainLiteral
    expected_source: str
    expected_section: str
    hybrid_rank: int | None
    vector_rank: int | None


class RagMetricsSummary(BaseModel):
    total_cases: int
    hybrid_recall_at_1: float
    hybrid_recall_at_3: float
    hybrid_recall_at_5: float
    hybrid_mrr: float
    vector_recall_at_1: float
    vector_recall_at_3: float
    vector_recall_at_5: float
    vector_mrr: float
    hybrid_rank_wins: int
    vector_rank_wins: int
    ties: int


class RubricCaseResult(BaseModel):
    case_id: str
    domain: DomainLiteral
    expected_grade: GradeLiteral
    predicted_grade: GradeLiteral
    agreed: bool
    is_false_positive: bool
    valid_citation_count: int
    hallucinated_citation_count: int
    citations_unverified: bool
    latency_ms: int
    prompt_tokens: int
    completion_tokens: int
    feedback_summary: str


class RubricMetricsSummary(BaseModel):
    total_cases: int
    agreed_count: int
    grade_agreement_rate: float
    fail_case_count: int
    false_positive_count: int
    false_positive_rate: float
    total_cited_claims: int
    valid_cited_claims: int
    hallucinated_cited_claims: int
    citation_grounding_rate: float
    citation_hallucination_rate: float
    unverified_case_count: int
    p50_latency_ms: int
    p95_latency_ms: int
    total_prompt_tokens: int
    total_completion_tokens: int
    confusion_matrix: dict[str, dict[str, int]]


def load_golden_dataset(path: Path) -> list[GoldenEvalCase]:
    """Load and validate all golden evaluation cases from JSONL."""
    cases: list[GoldenEvalCase] = []
    seen_ids: set[str] = set()
    for line_no, raw_line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        stripped = raw_line.strip()
        if not stripped:
            continue
        payload = json.loads(stripped)
        case = GoldenEvalCase.model_validate(payload)
        if case.case_id in seen_ids:
            raise ValueError(f"Duplicate case_id {case.case_id!r} at line {line_no}")
        seen_ids.add(case.case_id)
        cases.append(case)
    return cases


def find_expected_rank(
    hits: Sequence[tuple[str, str]],
    expected_source: str,
    expected_section: str,
) -> int | None:
    """Return 1-indexed rank of the exact (source_name, section_title) pair, or None."""
    for idx, (source_name, section_title) in enumerate(hits, start=1):
        if source_name == expected_source and section_title == expected_section:
            return idx
    return None


def _percentile(values: Sequence[int], pct: float) -> int:
    if not values:
        return 0
    ordered = sorted(values)
    idx = max(0, min(len(ordered) - 1, math.ceil(pct * len(ordered)) - 1))
    return ordered[idx]


def compute_rag_metrics(results: Sequence[RagCaseResult]) -> RagMetricsSummary:
    total = len(results)
    if total == 0:
        return RagMetricsSummary(
            total_cases=0,
            hybrid_recall_at_1=0.0,
            hybrid_recall_at_3=0.0,
            hybrid_recall_at_5=0.0,
            hybrid_mrr=0.0,
            vector_recall_at_1=0.0,
            vector_recall_at_3=0.0,
            vector_recall_at_5=0.0,
            vector_mrr=0.0,
            hybrid_rank_wins=0,
            vector_rank_wins=0,
            ties=0,
        )

    def _recall(ranks: list[int | None], k: int) -> float:
        return sum(1 for r in ranks if r is not None and r <= k) / total

    def _mrr(ranks: list[int | None]) -> float:
        return sum((1.0 / r) for r in ranks if r is not None) / total

    h_ranks = [r.hybrid_rank for r in results]
    v_ranks = [r.vector_rank for r in results]

    h_wins = 0
    v_wins = 0
    ties = 0
    for h_r, v_r in zip(h_ranks, v_ranks, strict=True):
        h_eff = h_r if h_r is not None else 10**9
        v_eff = v_r if v_r is not None else 10**9
        if h_eff < v_eff:
            h_wins += 1
        elif v_eff < h_eff:
            v_wins += 1
        else:
            ties += 1

    return RagMetricsSummary(
        total_cases=total,
        hybrid_recall_at_1=round(_recall(h_ranks, 1), 4),
        hybrid_recall_at_3=round(_recall(h_ranks, 3), 4),
        hybrid_recall_at_5=round(_recall(h_ranks, 5), 4),
        hybrid_mrr=round(_mrr(h_ranks), 4),
        vector_recall_at_1=round(_recall(v_ranks, 1), 4),
        vector_recall_at_3=round(_recall(v_ranks, 3), 4),
        vector_recall_at_5=round(_recall(v_ranks, 5), 4),
        vector_mrr=round(_mrr(v_ranks), 4),
        hybrid_rank_wins=h_wins,
        vector_rank_wins=v_wins,
        ties=ties,
    )


def compute_rubric_metrics(results: Sequence[RubricCaseResult]) -> RubricMetricsSummary:
    total = len(results)
    grades: tuple[GradeLiteral, ...] = ("pass", "partial", "fail")
    matrix: dict[str, dict[str, int]] = {g: {p: 0 for p in grades} for g in grades}
    for r in results:
        matrix[r.expected_grade][r.predicted_grade] += 1

    agreed = sum(1 for r in results if r.agreed)
    fail_cases = [r for r in results if r.expected_grade == "fail"]
    fp_count = sum(1 for r in fail_cases if r.predicted_grade == "pass")

    valid_cites = sum(r.valid_citation_count for r in results)
    hallucinated_cites = sum(r.hallucinated_citation_count for r in results)
    total_cites = valid_cites + hallucinated_cites
    unverified_cases = sum(1 for r in results if r.citations_unverified)

    grounding_rate = (valid_cites / total_cites) if total_cites > 0 else 0.0
    hallucination_rate = (hallucinated_cites / total_cites) if total_cites > 0 else 0.0
    latencies = [r.latency_ms for r in results]

    return RubricMetricsSummary(
        total_cases=total,
        agreed_count=agreed,
        grade_agreement_rate=round(agreed / total, 4) if total else 0.0,
        fail_case_count=len(fail_cases),
        false_positive_count=fp_count,
        false_positive_rate=round(fp_count / len(fail_cases), 4) if fail_cases else 0.0,
        total_cited_claims=total_cites,
        valid_cited_claims=valid_cites,
        hallucinated_cited_claims=hallucinated_cites,
        citation_grounding_rate=round(grounding_rate, 4),
        citation_hallucination_rate=round(hallucination_rate, 4),
        unverified_case_count=unverified_cases,
        p50_latency_ms=_percentile(latencies, 0.50),
        p95_latency_ms=_percentile(latencies, 0.95),
        total_prompt_tokens=sum(r.prompt_tokens for r in results),
        total_completion_tokens=sum(r.completion_tokens for r in results),
        confusion_matrix=matrix,
    )


def render_eval_report_markdown(
    *,
    generated_at_iso: str,
    embedding_model: str,
    strong_model: str,
    rag_summary: RagMetricsSummary,
    rag_results: Sequence[RagCaseResult],
    rubric_summary: RubricMetricsSummary | None = None,
    rubric_results: Sequence[RubricCaseResult] | None = None,
    total_doc_chunks: int = 23,
) -> str:
    """Render a reproducible Markdown evaluation report for docs/EVAL_REPORT.md."""
    lines: list[str] = [
        "# 정량 평가 리포트 (EVAL_REPORT) — 03-deep_teaching",
        "",
        f"- **생성 시각 (UTC)**: `{generated_at_iso}`",
        f"- **데이터셋**: `tests/eval/golden_dataset.jsonl` ({rag_summary.total_cases}건, "
        "5개 도메인 균등 분포, 증상·현상 중심 비유도 질의)",
        f"- **임베딩 모델**: `{embedding_model}` "
        f"(전역 {total_doc_chunks}개 공식 문서 청크 대상, 도메인 필터 미적용)",
        f"- **채점 모델**: `{strong_model}` (프로덕션 `expected_criteria` 체크리스트 + "
        "`_GRADE_SYSTEM` + `RubricGrade` + `verify_rubric_citations` 동일 경로)",
        "",
        "---",
        "",
        "## 1. 하이브리드 RAG (`FTS/BM25 + pgvector` RRF) vs 벡터 단독 비교",
        "",
        "| 지표 | 하이브리드 RRF | 벡터 단독 (`pgvector`) | 차이 (Hybrid - Vector) |",
        "|---|---:|---:|---:|",
        f"| **Recall@1** | {rag_summary.hybrid_recall_at_1 * 100:.1f}% | "
        f"{rag_summary.vector_recall_at_1 * 100:.1f}% | "
        f"{(rag_summary.hybrid_recall_at_1 - rag_summary.vector_recall_at_1) * 100:+.1f}%p |",
        f"| **Recall@3** | {rag_summary.hybrid_recall_at_3 * 100:.1f}% | "
        f"{rag_summary.vector_recall_at_3 * 100:.1f}% | "
        f"{(rag_summary.hybrid_recall_at_3 - rag_summary.vector_recall_at_3) * 100:+.1f}%p |",
        f"| **Recall@5** | {rag_summary.hybrid_recall_at_5 * 100:.1f}% | "
        f"{rag_summary.vector_recall_at_5 * 100:.1f}% | "
        f"{(rag_summary.hybrid_recall_at_5 - rag_summary.vector_recall_at_5) * 100:+.1f}%p |",
        f"| **MRR** | {rag_summary.hybrid_mrr:.4f} | "
        f"{rag_summary.vector_mrr:.4f} | "
        f"{rag_summary.hybrid_mrr - rag_summary.vector_mrr:+.4f} |",
        "",
        f"- 순위 우위 비교: 하이브리드 우세 **{rag_summary.hybrid_rank_wins}건**, "
        f"벡터 단독 우세 **{rag_summary.vector_rank_wins}건**, 동률 **{rag_summary.ties}건**",
        "",
    ]

    if rubric_summary is not None:
        agree_pass = "PASS" if rubric_summary.grade_agreement_rate >= 0.85 else "FAIL"
        fp_pass = "PASS" if rubric_summary.false_positive_rate < 0.05 else "FAIL"
        cite_pass = "PASS" if rubric_summary.citation_grounding_rate >= 0.95 else "FAIL"

        lines.extend(
            [
                "---",
                "",
                "## 2. LLM 루브릭 채점 · Citation 근거 검증 결과",
                "",
                "| 지표 | 목표치 (PRD / VERIFICATION) | 실측치 | 판정 |",
                "|---|---:|---:|:---:|",
                f"| **루브릭 채점 일치율** | ≥ 85.0% | "
                f"{rubric_summary.grade_agreement_rate * 100:.1f}% "
                f"({rubric_summary.agreed_count}/{rubric_summary.total_cases}) "
                f"| **{agree_pass}** |",
                f"| **오답→정답 오탐률 (FPR)** | < 5.0% | "
                f"{rubric_summary.false_positive_rate * 100:.1f}% "
                f"({rubric_summary.false_positive_count}/{rubric_summary.fail_case_count}) "
                f"| **{fp_pass}** |",
                f"| **Citation 근거율** | ≥ 95.0% | "
                f"{rubric_summary.citation_grounding_rate * 100:.1f}% "
                f"({rubric_summary.valid_cited_claims}/{rubric_summary.total_cited_claims}) "
                f"| **{cite_pass}** |",
                f"| **Citation 환각률 (차단된 가짜 ID)** | 낮을수록 우수 | "
                f"{rubric_summary.citation_hallucination_rate * 100:.1f}% "
                f"({rubric_summary.hallucinated_cited_claims}건) | 기록 |",
                f"| **출처 미검증 케이스 수** | 0건 목표 | "
                f"{rubric_summary.unverified_case_count}건 | 기록 |",
                f"| **채점 지연 시간 (p50 / p95)** | ≤ 10,000 ms 목표 | "
                f"{rubric_summary.p50_latency_ms} ms / {rubric_summary.p95_latency_ms} ms | 기록 |",
                f"| **총 토큰 사용량 (in / out)** | 계측 | "
                f"{rubric_summary.total_prompt_tokens:,} / "
                f"{rubric_summary.total_completion_tokens:,} | 기록 |",
                "",
                "### 혼동 행렬 (Confusion Matrix: 행=기대 등급, 열=모델 채점)",
                "",
                "| 기대 \\ 예측 | `pass` | `partial` | `fail` |",
                "|---|---:|---:|---:|",
            ]
        )
        for exp in ("pass", "partial", "fail"):
            row = rubric_summary.confusion_matrix[exp]
            lines.append(f"| **`{exp}`** | {row['pass']} | {row['partial']} | {row['fail']} |")

        if rubric_results:
            mismatches = [r for r in rubric_results if not r.agreed]
            lines.extend(["", f"### 불일치 케이스 상세 ({len(mismatches)}건)", ""])
            if not mismatches:
                lines.append("전 25건 기대 등급과 100% 일치.")
            else:
                lines.extend(
                    [
                        "| case_id | 도메인 | 기대 | 예측 | 지연(ms) | 피드백 요약 |",
                        "|---|---|---|---|---:|---|",
                    ]
                )
                for m in mismatches:
                    summary_one_line = m.feedback_summary.replace("\n", " ").replace("|", "/")[:120]
                    lines.append(
                        f"| `{m.case_id}` | `{m.domain}` | `{m.expected_grade}` | "
                        f"`{m.predicted_grade}` | {m.latency_ms} | {summary_one_line} |"
                    )

    lines.extend(
        [
            "",
            "---",
            "",
            f"## 3. 케이스별 검색 순위 상세 (전역 {total_doc_chunks}청크 기준)",
            "",
            "| case_id | 도메인 | 하이브리드 순위 | 벡터 단독 순위 | 정답 섹션 |",
            "|---|---|---:|---:|---|",
        ]
    )
    for item in rag_results:
        h_str = str(item.hybrid_rank) if item.hybrid_rank is not None else "Miss"
        v_str = str(item.vector_rank) if item.vector_rank is not None else "Miss"
        lines.append(
            f"| `{item.case_id}` | `{item.domain}` | {h_str} | {v_str} | {item.expected_section} |"
        )

    lines.append("")
    return "\n".join(lines)
