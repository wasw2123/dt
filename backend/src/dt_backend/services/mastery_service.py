"""Mastery state transition rules (PRD 4.2) and user mastery overview queries."""

import uuid
from datetime import UTC, datetime, timedelta

from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from dt_backend.graph.state import GradeLiteral, MasteryStatusLiteral
from dt_backend.models import Concept, StudySession, StudyTurn, UserConceptMastery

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

    concept_stmt = select(Concept).order_by(Concept.domain.asc(), Concept.slug.asc())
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
