"""Strictly typed LangGraph StudyState, Pydantic RubricGrade, and Citation verifier (zero Any)."""

from collections.abc import Sequence
from typing import Literal, NotRequired, TypedDict

from pydantic import BaseModel, Field

GradeLiteral = Literal["pass", "partial", "fail"]
MasteryStatusLiteral = Literal["unknown", "fail", "partial", "pass"]
TurnTypeLiteral = Literal[
    "brief_explain",
    "question",
    "user_answer",
    "grade_feedback",
    "deep_explain_code",
    "deep_explain_fundamental",
    "tradeoff_extra",
    "followup_qa",
]

MAX_DRILLDOWN_LEVEL = 2


class ConceptTargetDict(TypedDict):
    concept_id: str
    slug: str
    domain: str
    name: str
    summary: str
    prerequisites: list[str]
    prerequisite_summaries: list[str]
    initial_status: MasteryStatusLiteral
    code_evidence: str
    scoped_diff_context: NotRequired[str]


class CitationDocDict(TypedDict):
    chunk_id: str
    source_name: str
    section_title: str
    source_url: str
    content: str


class CitationRef(BaseModel):
    chunk_id: str
    source_name: str
    section_title: str
    source_url: str


class RubricGrade(BaseModel):
    grade: GradeLiteral
    matched_points: list[str] = Field(default_factory=list)
    missing_points: list[str] = Field(default_factory=list)
    misconceptions: list[str] = Field(default_factory=list)
    feedback_summary: str = Field(min_length=1, max_length=2000)
    cited_chunk_ids: list[str] = Field(default_factory=list)


class VerifiedRubricResult(BaseModel):
    grade: GradeLiteral
    matched_points: list[str]
    missing_points: list[str]
    misconceptions: list[str]
    feedback_summary: str
    valid_citations: list[CitationRef]
    stripped_hallucinated_ids: list[str]
    citations_unverified: bool


class TokenUsageDict(TypedDict):
    model: str
    prompt_tokens: int
    completion_tokens: int
    call_count: int
    latency_ms: NotRequired[int]


class TurnEventDict(TypedDict):
    concept_id: str
    turn_type: TurnTypeLiteral
    drilldown_level: int
    content: str
    rubric_result: dict[str, object] | None
    citations: list[dict[str, object]]
    token_usage: TokenUsageDict | None


class ConceptOutcomeDict(TypedDict):
    concept_id: str
    slug: str
    final_grade: GradeLiteral
    last_note: str


class UserResumeInput(TypedDict):
    action: Literal["answer", "reveal"]
    answer: str | None


class StudyState(TypedDict):
    session_id: str
    user_id: str
    ingested_item_id: str
    user_note: str | None
    diff_context: str
    target_concepts: list[ConceptTargetDict]
    concept_idx: int
    drilldown_level: int
    retrieved_docs: list[CitationDocDict]
    current_question: str | None
    current_expected_criteria: NotRequired[list[str]]
    last_user_answer: str | None
    reveal_requested: bool
    last_rubric: dict[str, object] | None
    pending_turns: list[TurnEventDict]
    completed_concept_outcomes: list[ConceptOutcomeDict]
    completed: bool


def verify_rubric_citations(
    rubric: RubricGrade,
    retrieved_docs: Sequence[CitationDocDict],
) -> VerifiedRubricResult:
    """Reject any LLM-cited chunk_id that does not exist in retrieved_docs."""
    docs_by_id = {doc["chunk_id"]: doc for doc in retrieved_docs}
    valid_citations: list[CitationRef] = []
    seen_valid: set[str] = set()
    stripped_hallucinated: list[str] = []

    for raw_id in rubric.cited_chunk_ids:
        cid = raw_id.strip()
        if not cid:
            continue
        doc = docs_by_id.get(cid)
        if doc is None:
            stripped_hallucinated.append(cid)
        elif cid not in seen_valid:
            seen_valid.add(cid)
            valid_citations.append(
                CitationRef(
                    chunk_id=doc["chunk_id"],
                    source_name=doc["source_name"],
                    section_title=doc["section_title"],
                    source_url=doc["source_url"],
                )
            )

    citations_unverified = bool(retrieved_docs) and len(valid_citations) == 0
    return VerifiedRubricResult(
        grade=rubric.grade,
        matched_points=list(rubric.matched_points),
        missing_points=list(rubric.missing_points),
        misconceptions=list(rubric.misconceptions),
        feedback_summary=rubric.feedback_summary,
        valid_citations=valid_citations,
        stripped_hallucinated_ids=stripped_hallucinated,
        citations_unverified=citations_unverified,
    )
