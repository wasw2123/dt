"""Concept extraction, pgvector/LLM canonical normalization, and queue priority scoring."""

import re
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field
from sqlalchemy import or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from dt_backend.core.prompt_guard import ANTI_INJECTION_SYSTEM_CLAUSE, build_fenced_user_prompt
from dt_backend.models import Concept, UserConceptMastery
from dt_backend.services.embedding_client import EmbeddingClient
from dt_backend.services.llm_client import LLMClient
from dt_shared.diff_parser import select_file_contexts_round_robin
from dt_shared.schemas import DiffParseSummary, FileContextSnippet

# Empirically calibrated on BAAI/bge-m3 (1024d) Korean/English technical concepts:
# same-concept paraphrases cluster in [0.60, 0.80], unrelated new concepts stay < 0.60.
AUTO_MATCH_SIMILARITY_THRESHOLD = 0.80
BORDERLINE_SIMILARITY_THRESHOLD = 0.60
MAX_CONCEPTS_PER_SESSION = 3
MIN_WEBHOOK_SUBSTANTIVE_LINES = 5

ALLOWED_DOMAINS = frozenset(
    {"python-async", "db-sql", "http-security", "cache-queue", "llm-rag", "general"}
)

_SLUG_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")


class ExtractedConceptCandidate(BaseModel):
    suggested_slug: str = Field(min_length=2, max_length=120)
    domain: str = "general"
    name: str = Field(min_length=2, max_length=200)
    summary: str = Field(min_length=5, max_length=600)
    code_evidence: str = Field(default="", max_length=400)
    regression_risk: bool = False
    risk_reason: str | None = None


class ConceptExtractionOutput(BaseModel):
    concepts: list[ExtractedConceptCandidate] = Field(default_factory=list, max_length=6)


class NormalizationMatchOutput(BaseModel):
    matched_slug: str | None = None
    reason: str = ""


@dataclass(frozen=True)
class NormalizedConcept:
    concept_id: uuid.UUID
    slug: str
    domain: str
    name: str
    code_evidence: str
    regression_risk: bool
    risk_reason: str | None
    created_new: bool


@dataclass(frozen=True)
class RankedConceptSelection:
    concept: NormalizedConcept
    mastery_status: Literal["unknown", "fail", "partial", "pass"]
    regression_detected: bool
    concept_score: int


@dataclass(frozen=True)
class QueueDecision:
    queue_status: Literal["pending", "skipped"]
    priority_score: int
    skip_reason: str | None
    selected_concepts: list[RankedConceptSelection]


def sanitize_slug(raw: str) -> str:
    cleaned = _SLUG_NON_ALNUM_RE.sub("-", raw.lower()).strip("-")
    if not cleaned:
        return f"concept-{uuid.uuid4().hex[:8]}"
    return cleaned[:100]


def normalize_domain(raw_domain: str) -> str:
    lowered = raw_domain.strip().lower()
    return lowered if lowered in ALLOWED_DOMAINS else "general"


def compute_priority_and_queue_decision(
    *,
    source_type: Literal["cli_commit", "cli_code", "webhook", "web_input"],
    user_note: str | None,
    diff_summary: DiffParseSummary,
    normalized_concepts: Sequence[NormalizedConcept],
    mastery_by_concept_id: Mapping[uuid.UUID, UserConceptMastery],
    now: datetime,
) -> QueueDecision:
    """Apply PRD Section 4.1 two-stage noise filtering and priority_score ranking."""
    is_manual = source_type in ("cli_commit", "cli_code", "web_input")
    has_note = bool((user_note or "").strip())

    # Stage 1: Rule-based noise filter (only for automated webhook ingestion)
    if source_type == "webhook":
        if diff_summary.substantive_changed_lines < MIN_WEBHOOK_SUBSTANTIVE_LINES:
            return QueueDecision(
                queue_status="skipped",
                priority_score=0,
                skip_reason="too_few_changed_lines",
                selected_concepts=[],
            )
        if diff_summary.is_docs_or_config_only:
            return QueueDecision(
                queue_status="skipped",
                priority_score=0,
                skip_reason="docs_or_config_only",
                selected_concepts=[],
            )

    # Stage 2: Score each concept against user's mastery state
    ranked: list[RankedConceptSelection] = []
    for item in normalized_concepts:
        mastery = mastery_by_concept_id.get(item.concept_id)
        status: Literal["unknown", "fail", "partial", "pass"] = (
            mastery.status if mastery is not None else "unknown"  # type: ignore[assignment]
        )
        review_due = bool(
            status == "pass"
            and mastery is not None
            and mastery.next_review_at is not None
            and mastery.next_review_at <= now
        )
        regression_detected = bool(item.regression_risk and status == "pass")

        if regression_detected:
            score = 80
        elif status in ("fail", "unknown"):
            score = 60
        elif status == "partial":
            score = 40
        elif review_due:
            score = 20
        else:
            score = 0

        ranked.append(
            RankedConceptSelection(
                concept=item,
                mastery_status=status,
                regression_detected=regression_detected,
                concept_score=score,
            )
        )

    # Preserve deterministic order: higher concept score first, then extraction order
    ranked_sorted = sorted(
        enumerate(ranked),
        key=lambda pair: (-pair[1].concept_score, pair[0]),
    )
    ordered_concepts = [item for _, item in ranked_sorted]

    actionable = [c for c in ordered_concepts if c.concept_score > 0]
    max_concept_score = ordered_concepts[0].concept_score if ordered_concepts else 0

    if not is_manual:
        if not ordered_concepts:
            return QueueDecision(
                queue_status="skipped",
                priority_score=0,
                skip_reason="no_learning_concept",
                selected_concepts=[],
            )
        if max_concept_score == 0:
            return QueueDecision(
                queue_status="skipped",
                priority_score=0,
                skip_reason="all_concepts_mastered",
                selected_concepts=[],
            )
        return QueueDecision(
            queue_status="pending",
            priority_score=max_concept_score,
            skip_reason=None,
            selected_concepts=actionable[:MAX_CONCEPTS_PER_SESSION],
        )

    # Manual inputs (`dt commit`, `dt code`, `web_input`) always stay pending;
    # any manual input with a learning focus note gets top priority 100.
    if has_note:
        item_priority = 100
    else:
        item_priority = 85

    # Prefer actionable (non-mastered / regression / due) concepts; fall back to all if user asked
    chosen = (actionable or ordered_concepts)[:MAX_CONCEPTS_PER_SESSION]
    return QueueDecision(
        queue_status="pending",
        priority_score=item_priority,
        skip_reason=None,
        selected_concepts=chosen,
    )


_EXTRACTION_SYSTEM_PROMPT = (
    """백엔드·AI 코드에서 핵심 기술 개념과 잠재적 위험 패턴을 추출합니다.
반드시 유효한 JSON 객체만 출력하세요. 비유를 쓰지 말고 정확한 기술 용어만 사용하세요.

출력 스키마:
{
  "concepts": [
    {
      "suggested_slug": "영문-케밥-슬러그 (예: db-composite-index-column-order)",
      "domain": "python-async | db-sql | http-security | cache-queue | llm-rag | general",
      "name": "개념 이름 (한국어/정확한 기술 용어)",
      "summary": "이 개념의 핵심 원리 1~2문장 요약",
      "code_evidence": "정확한 파일 경로(예: backend/src/app.py), 함수/클래스 심볼, 코드 근거",
      "regression_risk": false,
      "risk_reason": null
    }
  ]
}

규칙:
- 최대 5개의 핵심 개념만 추출합니다. 사소한 변수명 변경이나 단순 포맷팅은 제외합니다.
- async def 내부 동기 블로킹, SELECT 후 파이썬 차감 갱신 손실, SHA-256 비밀번호 저장,
  SameSite=None CSRF 취약 패턴 등 안티패턴이 보이면 regression_risk=true와 risk_reason을 적습니다.
"""
    + "\n"
    + ANTI_INJECTION_SYSTEM_CLAUSE
)

_NORMALIZATION_SYSTEM_PROMPT = (
    """추출된 개념 후보가 기존 표준 개념과 동일한지 판정합니다.
반드시 유효한 JSON 객체만 출력하세요:
{"matched_slug": "기존-슬러그 또는 null", "reason": "판정 이유"}
후보 목록에 없는 슬러그를 지어내지 마세요.
본질적으로 같은 개념이면 해당 슬러그를, 다른 개념이면 null을 반환하세요.
"""
    + "\n"
    + ANTI_INJECTION_SYSTEM_CLAUSE
)


class ConceptExtractorService:
    """Extracts technical concepts via light LLM and normalizes them against pgvector taxonomy."""

    async def extract_candidates(
        self,
        llm: LLMClient,
        *,
        diff_text: str,
        file_contexts: Sequence[FileContextSnippet],
        user_note: str | None = None,
        commit_message: str | None = None,
    ) -> list[ExtractedConceptCandidate]:
        sections: dict[str, str] = {}
        if commit_message:
            sections["commit_message"] = commit_message
        if user_note:
            sections["user_note"] = user_note
        sections["sanitized_diff"] = diff_text
        if file_contexts:
            chosen_contexts = select_file_contexts_round_robin(file_contexts, 12)
            ctx_blocks = [
                f"--- {c.file_path} ({c.symbol_name or f'L{c.start_line}-L{c.end_line}'}) ---\n"
                f"{c.content}"
                for c in chosen_contexts
            ]
            sections["file_contexts"] = "\n\n".join(ctx_blocks)

        user_prompt = build_fenced_user_prompt(
            "아래 코드 변경분과 맥락에서 핵심 기술 개념과 위험 패턴을 JSON으로 추출하세요.",
            sections,
        )
        parsed, _ = await llm.complete_structured(
            _EXTRACTION_SYSTEM_PROMPT,
            user_prompt,
            ConceptExtractionOutput,
            tier="light",
            temperature=0.1,
            max_tokens=1000,
        )
        return parsed.concepts

    @staticmethod
    def _visibility_clause(owner_user_id: uuid.UUID | None) -> ColumnElement[bool]:
        if owner_user_id is None:
            return Concept.owner_user_id.is_(None)
        return or_(
            Concept.owner_user_id.is_(None),
            Concept.owner_user_id == owner_user_id,
        )

    async def normalize_candidates(
        self,
        db: AsyncSession,
        llm: LLMClient,
        embedder: EmbeddingClient,
        candidates: Sequence[ExtractedConceptCandidate],
        *,
        owner_user_id: uuid.UUID | None = None,
    ) -> list[NormalizedConcept]:
        if not candidates:
            return []

        embed_inputs = [f"{c.name}\n{c.summary}" for c in candidates]
        vectors = await embedder.embed_texts(embed_inputs)
        visible_clause = self._visibility_clause(owner_user_id)

        merged_by_id: dict[uuid.UUID, NormalizedConcept] = {}

        for cand, cand_vec in zip(candidates, vectors, strict=True):
            canonical_slug = sanitize_slug(cand.suggested_slug)
            matched_concept = await db.scalar(
                select(Concept)
                .where(Concept.slug == canonical_slug, visible_clause)
                .order_by(Concept.owner_user_id.is_not(None).asc())
            )
            created_new = False

            if matched_concept is None:
                matched_concept = await self._match_by_embedding_and_llm(
                    db, llm, cand, cand_vec, owner_user_id=owner_user_id
                )

            if matched_concept is None:
                unique_slug = await self._allocate_unique_slug(
                    db, canonical_slug, owner_user_id=owner_user_id
                )
                new_concept = Concept(
                    owner_user_id=owner_user_id,
                    slug=unique_slug,
                    domain=normalize_domain(cand.domain),
                    name=cand.name.strip(),
                    summary=cand.summary.strip(),
                    prerequisites=[],
                    is_seed=False,
                    embedding=cand_vec,
                )
                try:
                    async with db.begin_nested():
                        db.add(new_concept)
                        await db.flush()
                    matched_concept = new_concept
                    created_new = True
                except IntegrityError:
                    # Concurrent request inserted the same slug; reuse the persisted row
                    owner_match = (
                        Concept.owner_user_id.is_(None)
                        if owner_user_id is None
                        else Concept.owner_user_id == owner_user_id
                    )
                    matched_concept = await db.scalar(
                        select(Concept).where(Concept.slug == unique_slug, owner_match)
                    )
                    if matched_concept is None:
                        raise

            existing = merged_by_id.get(matched_concept.id)
            if existing is None:
                merged_by_id[matched_concept.id] = NormalizedConcept(
                    concept_id=matched_concept.id,
                    slug=matched_concept.slug,
                    domain=matched_concept.domain,
                    name=matched_concept.name,
                    code_evidence=cand.code_evidence,
                    regression_risk=cand.regression_risk,
                    risk_reason=cand.risk_reason,
                    created_new=created_new,
                )
            elif cand.regression_risk and not existing.regression_risk:
                merged_by_id[matched_concept.id] = NormalizedConcept(
                    concept_id=existing.concept_id,
                    slug=existing.slug,
                    domain=existing.domain,
                    name=existing.name,
                    code_evidence=cand.code_evidence or existing.code_evidence,
                    regression_risk=True,
                    risk_reason=cand.risk_reason,
                    created_new=existing.created_new,
                )

        return list(merged_by_id.values())

    async def _match_by_embedding_and_llm(
        self,
        db: AsyncSession,
        llm: LLMClient,
        cand: ExtractedConceptCandidate,
        cand_vec: list[float],
        *,
        owner_user_id: uuid.UUID | None = None,
    ) -> Concept | None:
        dist_expr = Concept.embedding.cosine_distance(cand_vec)
        visible_clause = self._visibility_clause(owner_user_id)
        rows = (
            await db.execute(
                select(Concept, dist_expr.label("distance"))
                .where(Concept.embedding.is_not(None), visible_clause)
                .order_by(dist_expr)
                .limit(3)
            )
        ).all()
        if not rows:
            return None

        top_concept, top_distance = rows[0]
        top_similarity = 1.0 - float(top_distance)

        if top_similarity >= AUTO_MATCH_SIMILARITY_THRESHOLD:
            return top_concept

        if top_similarity < BORDERLINE_SIMILARITY_THRESHOLD:
            return None

        # Borderline band [0.60, 0.80): ask light LLM to disambiguate among top-3 candidates
        # Preserve highest-similarity concept when a global seed and private slug collide
        candidates_by_slug: dict[str, Concept] = {}
        for c, _ in rows:
            candidates_by_slug.setdefault(c.slug, c)
        options_text = "\n".join(
            f"- {c.slug} ({c.domain}): {c.name} — {c.summary} (유사도 {1.0 - float(d):.3f})"
            for c, d in rows
        )
        prompt = build_fenced_user_prompt(
            f"[기존 표준 개념 후보 3건]\n{options_text}\n\n"
            "아래 신규 추출 후보가 위 후보 3건 중 하나와 본질적으로 같은 개념인지 판정하세요.",
            {"candidate_name": cand.name, "candidate_summary": cand.summary},
        )
        decision, _ = await llm.complete_structured(
            _NORMALIZATION_SYSTEM_PROMPT,
            prompt,
            NormalizationMatchOutput,
            tier="light",
            temperature=0.0,
            max_tokens=200,
        )
        # Reject hallucinated slugs outside the provided top-3 candidates
        if decision.matched_slug and decision.matched_slug in candidates_by_slug:
            return candidates_by_slug[decision.matched_slug]
        return None

    async def _allocate_unique_slug(
        self,
        db: AsyncSession,
        base_slug: str,
        *,
        owner_user_id: uuid.UUID | None = None,
    ) -> str:
        visible_clause = self._visibility_clause(owner_user_id)
        candidate = base_slug
        suffix = 2
        while (
            await db.scalar(
                select(Concept.id).where(Concept.slug == candidate, visible_clause)
            )
            is not None
        ):
            candidate = f"{base_slug[:92]}-{suffix}"
            suffix += 1
        return candidate
