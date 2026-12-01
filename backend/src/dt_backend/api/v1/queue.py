"""FastAPI router for prioritized study queue listing (`GET /api/v1/queue`)."""

import uuid
from datetime import datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from dt_backend.core.auth import get_current_user
from dt_backend.core.database import get_db_session
from dt_backend.models import IngestedItem, User
from dt_shared.schemas import ExtractedConceptBrief, MaskingReport

router = APIRouter(prefix="/queue", tags=["queue"])


class QueueItemSummary(BaseModel):
    id: uuid.UUID
    source_type: str
    repo_name: str | None = None
    commit_sha: str | None = None
    commit_message: str | None = None
    user_note: str | None = None
    queue_status: str
    priority_score: int
    skip_reason: str | None = None
    extracted_concepts: list[ExtractedConceptBrief] = Field(default_factory=list)
    masking_report: MaskingReport
    created_at: datetime


class QueueListResponse(BaseModel):
    items: list[QueueItemSummary]
    pending_count: int
    skipped_count: int
    skipped_by_reason: dict[str, int] = Field(default_factory=dict)


@router.get("", response_model=QueueListResponse)
async def list_queue(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
    status_filter: Annotated[
        Literal["pending", "in_progress", "completed", "skipped", "all"],
        Query(alias="status"),
    ] = "pending",
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
) -> QueueListResponse:
    stmt = select(IngestedItem).where(IngestedItem.user_id == current_user.id)
    if status_filter != "all":
        stmt = stmt.where(IngestedItem.queue_status == status_filter)
    stmt = stmt.order_by(
        IngestedItem.priority_score.desc(),
        IngestedItem.created_at.desc(),
    ).limit(limit)

    rows = (await db.scalars(stmt)).all()

    pending_count = (
        await db.scalar(
            select(func.count())
            .select_from(IngestedItem)
            .where(
                IngestedItem.user_id == current_user.id,
                IngestedItem.queue_status == "pending",
            )
        )
        or 0
    )

    skip_groups = (
        await db.execute(
            select(IngestedItem.skip_reason, func.count())
            .where(
                IngestedItem.user_id == current_user.id,
                IngestedItem.queue_status == "skipped",
            )
            .group_by(IngestedItem.skip_reason)
        )
    ).all()
    skipped_by_reason = {
        str(reason or "unknown"): int(cnt) for reason, cnt in skip_groups
    }
    skipped_count = sum(skipped_by_reason.values())

    items = [
        QueueItemSummary(
            id=row.id,
            source_type=row.source_type,
            repo_name=row.repo_name,
            commit_sha=row.commit_sha,
            commit_message=row.commit_message,
            user_note=row.user_note,
            queue_status=row.queue_status,
            priority_score=row.priority_score,
            skip_reason=row.skip_reason,
            extracted_concepts=[
                ExtractedConceptBrief(
                    concept_id=uuid.UUID(c["concept_id"]),
                    slug=c["slug"],
                    name=c["name"],
                    domain=c["domain"],
                    mastery_status=c.get("mastery_status", "unknown"),
                    regression_detected=bool(c.get("regression_detected", False)),
                )
                for c in (row.extracted_concepts or [])
            ],
            masking_report=MaskingReport.model_validate(row.masking_report or {}),
            created_at=row.created_at,
        )
        for row in rows
    ]
    return QueueListResponse(
        items=items,
        pending_count=int(pending_count),
        skipped_count=skipped_count,
        skipped_by_reason=skipped_by_reason,
    )
