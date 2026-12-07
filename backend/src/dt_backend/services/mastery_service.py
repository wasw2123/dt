"""Mastery state transition rules (PRD 4.2) and user mastery overview queries."""

import uuid
from datetime import UTC, datetime, timedelta

from pydantic import BaseModel
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from dt_backend.graph.state import CitationRef, GradeLiteral, MasteryStatusLiteral
from dt_backend.models import Concept, IngestedItem, StudySession, StudyTurn, UserConceptMastery

REVIEW_INTERVAL_PASS_STREAK_1_DAYS = 14
REVIEW_INTERVAL_PASS_STREAK_2_DAYS = 30
REVIEW_INTERVAL_PASS_STREAK_3_PLUS_DAYS = 60
REVIEW_INTERVAL_PARTIAL_DAYS = 3
REVIEW_INTERVAL_FAIL_DAYS = 1

_STATUS_SORT_ORDER: dict[str, int] = {
    "fail": 0,
    "partial": 1,
    "unknown": 2,
    "pass": 3,
}


class DomainMasterySummary(BaseModel):
    domain: str
    total: int
    pass_count: int
    partial_count: int
    fail_count: int
    unknown_count: int
    regression_count: int
    review_due_count: int


class ConceptMasteryItem(BaseModel):
    concept_id: uuid.UUID
    slug: str
    domain: str
    name: str
    summary: str
    status: MasteryStatusLiteral
    pass_streak: int
    last_verified_at: datetime | None
    next_review_at: datetime | None
    regression_flagged: bool
    review_due: bool
    last_note: str | None
    recent_feedback_count: int


class ConceptCommitHistoryItem(BaseModel):
    ingested_item_id: uuid.UUID
    source_type: str
    repo_name: str | None
    commit_sha: str | None
    commit_message: str | None
    user_note: str | None
    queue_status: str
    priority_score: int
    created_at: datetime


class ConceptTurnHistoryItem(BaseModel):
    turn_id: uuid.UUID
    session_id: uuid.UUID
    turn_type: str
    drilldown_level: int
    content: str
    rubric_result: dict[str, object] | None
    citations: list[CitationRef]
    created_at: datetime


class ConceptHistoryResponse(BaseModel):
    concept: ConceptMasteryItem
    prerequisites: list[str]
    related_commits: list[ConceptCommitHistoryItem]
    recent_turns: list[ConceptTurnHistoryItem]


class MasteryOverviewResponse(BaseModel):
    total_concepts: int
    pass_count: int
    partial_count: int
    fail_count: int
    unknown_count: int
    regression_alert_count: int
    review_due_count: int
    domains: list[DomainMasterySummary]
    weak_concepts: list[ConceptMasteryItem]
    alerts: list[ConceptMasteryItem]
    concepts: list[ConceptMasteryItem]


def apply_mastery_outcome(
    mastery: UserConceptMastery,
    *,
    final_grade: GradeLiteral,
    last_note: str,
    now: datetime,
) -> None:
    """Apply PRD 4.2 mastery state transition and spaced-repetition schedule in place."""
    if final_grade == "pass":
        prev_status = mastery.status
        new_streak = (mastery.pass_streak + 1) if prev_status == "pass" else 1
        mastery.status = "pass"
        mastery.pass_streak = new_streak
        if new_streak == 1:
            interval_days = REVIEW_INTERVAL_PASS_STREAK_1_DAYS
        elif new_streak == 2:
            interval_days = REVIEW_INTERVAL_PASS_STREAK_2_DAYS
        else:
            interval_days = REVIEW_INTERVAL_PASS_STREAK_3_PLUS_DAYS
        mastery.next_review_at = now + timedelta(days=interval_days)
        mastery.regression_flagged = False
    elif final_grade == "partial":
        mastery.status = "partial"
        mastery.pass_streak = 0
        mastery.next_review_at = now + timedelta(days=REVIEW_INTERVAL_PARTIAL_DAYS)
    else:
        mastery.status = "fail"
        mastery.pass_streak = 0
        mastery.next_review_at = now + timedelta(days=REVIEW_INTERVAL_FAIL_DAYS)

    mastery.last_verified_at = now
    mastery.last_note = last_note.strip()[:1000] if last_note.strip() else mastery.last_note
    mastery.updated_at = now


def _normalize_status(raw: str | None) -> MasteryStatusLiteral:
    if raw in ("unknown", "fail", "partial", "pass"):
        return raw  # type: ignore[return-value]
    return "unknown"


async def get_mastery_overview(
    db: AsyncSession,
    user_id: uuid.UUID,
    *,
    domain: str | None = None,
    status_filter: MasteryStatusLiteral | None = None,
    now: datetime | None = None,
) -> MasteryOverviewResponse:
    """Build per-domain and per-concept mastery status strictly scoped to `user_id`."""
    current_time = now or datetime.now(UTC)

    concept_stmt = (
        select(Concept)
        .where(
            or_(
                Concept.owner_user_id.is_(None),
                Concept.owner_user_id == user_id,
            )
        )
        .order_by(Concept.domain.asc(), Concept.slug.asc())
    )
    if domain:
        concept_stmt = concept_stmt.where(Concept.domain == domain)
    concepts = list((await db.scalars(concept_stmt)).all())

    concept_ids = [c.id for c in concepts]
    mastery_by_cid: dict[uuid.UUID, UserConceptMastery] = {}
    feedback_counts: dict[uuid.UUID, int] = {}

    if concept_ids:
        mastery_rows = (
            await db.scalars(
                select(UserConceptMastery).where(
                    UserConceptMastery.user_id == user_id,
                    UserConceptMastery.concept_id.in_(concept_ids),
                )
            )
        ).all()
        mastery_by_cid = {m.concept_id: m for m in mastery_rows}

        turn_rows = (
            await db.execute(
                select(StudyTurn.concept_id, func.count(StudyTurn.id))
                .join(StudySession, StudyTurn.session_id == StudySession.id)
                .where(
                    StudySession.user_id == user_id,
                    StudyTurn.turn_type == "grade_feedback",
                    StudyTurn.concept_id.in_(concept_ids),
                )
                .group_by(StudyTurn.concept_id)
            )
        ).all()
        feedback_counts = {cid: int(cnt) for cid, cnt in turn_rows}

    all_items: list[ConceptMasteryItem] = []
    domain_buckets: dict[str, list[ConceptMasteryItem]] = {}

    for c in concepts:
        m = mastery_by_cid.get(c.id)
        status_val = _normalize_status(m.status if m else None)
        next_review = m.next_review_at if m else None
        is_review_due = next_review is not None and next_review <= current_time
        is_regression = bool(m.regression_flagged) if m else False

        item = ConceptMasteryItem(
            concept_id=c.id,
            slug=c.slug,
            domain=c.domain,
            name=c.name,
            summary=c.summary,
            status=status_val,
            pass_streak=m.pass_streak if m else 0,
            last_verified_at=m.last_verified_at if m else None,
            next_review_at=next_review,
            regression_flagged=is_regression,
            review_due=is_review_due,
            last_note=m.last_note if m else None,
            recent_feedback_count=feedback_counts.get(c.id, 0),
        )
        all_items.append(item)
        domain_buckets.setdefault(c.domain, []).append(item)

    domain_summaries: list[DomainMasterySummary] = []
    for dom_name in sorted(domain_buckets):
        bucket = domain_buckets[dom_name]
        domain_summaries.append(
            DomainMasterySummary(
                domain=dom_name,
                total=len(bucket),
                pass_count=sum(1 for i in bucket if i.status == "pass"),
                partial_count=sum(1 for i in bucket if i.status == "partial"),
                fail_count=sum(1 for i in bucket if i.status == "fail"),
                unknown_count=sum(1 for i in bucket if i.status == "unknown"),
                regression_count=sum(1 for i in bucket if i.regression_flagged),
                review_due_count=sum(1 for i in bucket if i.review_due),
            )
        )

    weak_concepts = sorted(
        [i for i in all_items if i.status in ("fail", "partial")],
        key=lambda i: (_STATUS_SORT_ORDER[i.status], not i.regression_flagged, i.slug),
    )
    alerts = sorted(
        [i for i in all_items if i.regression_flagged or i.review_due],
        key=lambda i: (not i.regression_flagged, not i.review_due, i.slug),
    )
    filtered_concepts = (
        [i for i in all_items if i.status == status_filter] if status_filter else all_items
    )

    return MasteryOverviewResponse(
        total_concepts=len(all_items),
        pass_count=sum(1 for i in all_items if i.status == "pass"),
        partial_count=sum(1 for i in all_items if i.status == "partial"),
        fail_count=sum(1 for i in all_items if i.status == "fail"),
        unknown_count=sum(1 for i in all_items if i.status == "unknown"),
        regression_alert_count=sum(1 for i in all_items if i.regression_flagged),
        review_due_count=sum(1 for i in all_items if i.review_due),
        domains=domain_summaries,
        weak_concepts=weak_concepts,
        alerts=alerts,
        concepts=filtered_concepts,
    )


async def get_concept_history(
    db: AsyncSession,
    user_id: uuid.UUID,
    concept_id: uuid.UUID,
    *,
    now: datetime | None = None,
) -> ConceptHistoryResponse | None:
    """Fetch per-concept commit and grading/drilldown history strictly scoped to `user_id`."""
    current_time = now or datetime.now(UTC)
    concept = await db.scalar(
        select(Concept).where(
            Concept.id == concept_id,
            or_(
                Concept.owner_user_id.is_(None),
                Concept.owner_user_id == user_id,
            ),
        )
    )
    if concept is None:
        return None

    mastery = await db.scalar(
        select(UserConceptMastery).where(
            UserConceptMastery.user_id == user_id,
            UserConceptMastery.concept_id == concept_id,
        )
    )

    turn_rows = list(
        (
            await db.scalars(
                select(StudyTurn)
                .join(StudySession, StudyTurn.session_id == StudySession.id)
                .where(
                    StudySession.user_id == user_id,
                    StudyTurn.concept_id == concept_id,
                    StudyTurn.turn_type.in_(
                        ["grade_feedback", "deep_explain_code", "deep_explain_fundamental"]
                    ),
                )
                .order_by(StudyTurn.created_at.desc())
                .limit(20)
            )
        ).all()
    )
    feedback_count = sum(1 for t in turn_rows if t.turn_type == "grade_feedback")

    # Query matching commits directly in PostgreSQL via JSONB `@>` + GIN jsonb_path_ops index
    matching_items = list(
        (
            await db.scalars(
                select(IngestedItem)
                .where(
                    IngestedItem.user_id == user_id,
                    IngestedItem.extracted_concepts.contains([{"concept_id": str(concept_id)}]),
                )
                .order_by(IngestedItem.created_at.desc())
                .limit(15)
            )
        ).all()
    )
    related_commits = [
        ConceptCommitHistoryItem(
            ingested_item_id=item.id,
            source_type=item.source_type,
            repo_name=item.repo_name,
            commit_sha=item.commit_sha,
            commit_message=item.commit_message,
            user_note=item.user_note,
            queue_status=item.queue_status,
            priority_score=item.priority_score,
            created_at=item.created_at,
        )
        for item in matching_items
    ]

    next_review = mastery.next_review_at if mastery else None
    concept_item = ConceptMasteryItem(
        concept_id=concept.id,
        slug=concept.slug,
        domain=concept.domain,
        name=concept.name,
        summary=concept.summary,
        status=_normalize_status(mastery.status if mastery else None),
        pass_streak=mastery.pass_streak if mastery else 0,
        last_verified_at=mastery.last_verified_at if mastery else None,
        next_review_at=next_review,
        regression_flagged=bool(mastery.regression_flagged) if mastery else False,
        review_due=next_review is not None and next_review <= current_time,
        last_note=mastery.last_note if mastery else None,
        recent_feedback_count=feedback_count,
    )

    history_turns = [
        ConceptTurnHistoryItem(
            turn_id=t.id,
            session_id=t.session_id,
            turn_type=t.turn_type,
            drilldown_level=t.drilldown_level,
            content=t.content,
            rubric_result=t.rubric_result,
            citations=[CitationRef.model_validate(c) for c in (t.citations or [])],
            created_at=t.created_at,
        )
        for t in turn_rows
    ]

    return ConceptHistoryResponse(
        concept=concept_item,
        prerequisites=list(concept.prerequisites or []),
        related_commits=related_commits,
        recent_turns=history_turns,
    )
