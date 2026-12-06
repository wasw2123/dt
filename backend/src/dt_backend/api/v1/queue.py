"""FastAPI router for prioritized study queue listing and item diff detail (`/api/v1/queue`)."""

import uuid
from datetime import UTC, datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from dt_backend.core.auth import get_current_user
from dt_backend.core.database import get_db_session
from dt_backend.models import IngestedItem, StudySession, User
from dt_backend.services.session_service import _is_lock_not_available
from dt_shared.schemas import ExtractedConceptBrief, FileContextSnippet, MaskingReport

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
    latest_session_id: uuid.UUID | None = None
    created_at: datetime


class QueueItemDetail(QueueItemSummary):
    sanitized_diff: str
    file_contexts: list[FileContextSnippet] = Field(default_factory=list)


class QueueListResponse(BaseModel):
    items: list[QueueItemSummary]
    pending_count: int
    skipped_count: int
    skipped_by_reason: dict[str, int] = Field(default_factory=dict)


def _parse_extracted_briefs(row: IngestedItem) -> list[ExtractedConceptBrief]:
    return [
        ExtractedConceptBrief(
            concept_id=uuid.UUID(str(c["concept_id"])),
            slug=str(c["slug"]),
            name=str(c["name"]),
            domain=str(c["domain"]),
            mastery_status=c.get("mastery_status", "unknown"),  # type: ignore[arg-type]
            regression_detected=bool(c.get("regression_detected", False)),
        )
        for c in (row.extracted_concepts or [])
    ]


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

    rows = list((await db.scalars(stmt)).all())

    latest_session_by_item: dict[uuid.UUID, uuid.UUID] = {}
    if rows:
        item_ids = [r.id for r in rows]
        sess_rows = (
            await db.execute(
                select(StudySession.ingested_item_id, StudySession.id)
                .where(
                    StudySession.user_id == current_user.id,
                    StudySession.ingested_item_id.in_(item_ids),
                )
                .order_by(StudySession.started_at.desc())
            )
        ).all()
        for item_id, sess_id in sess_rows:
            latest_session_by_item.setdefault(item_id, sess_id)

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
            extracted_concepts=_parse_extracted_briefs(row),
            masking_report=MaskingReport.model_validate(row.masking_report or {}),
            latest_session_id=latest_session_by_item.get(row.id),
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


@router.get("/{item_id}", response_model=QueueItemDetail)
async def get_queue_item_detail(
    item_id: uuid.UUID,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> QueueItemDetail:
    """Fetch sanitized diff and file contexts for a single item (strictly scoped to user)."""
    row = await db.scalar(
        select(IngestedItem).where(
            IngestedItem.id == item_id,
            IngestedItem.user_id == current_user.id,
        )
    )
    if row is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="해당 학습 항목을 찾을 수 없습니다.",
        )

    latest_session = await db.scalar(
        select(StudySession.id)
        .where(
            StudySession.user_id == current_user.id,
            StudySession.ingested_item_id == row.id,
        )
        .order_by(StudySession.started_at.desc())
        .limit(1)
    )
    contexts = [FileContextSnippet.model_validate(c) for c in (row.file_contexts or [])]
    return QueueItemDetail(
        id=row.id,
        source_type=row.source_type,
        repo_name=row.repo_name,
        commit_sha=row.commit_sha,
        commit_message=row.commit_message,
        user_note=row.user_note,
        queue_status=row.queue_status,
        priority_score=row.priority_score,
        skip_reason=row.skip_reason,
        extracted_concepts=_parse_extracted_briefs(row),
        masking_report=MaskingReport.model_validate(row.masking_report or {}),
        latest_session_id=latest_session,
        created_at=row.created_at,
        sanitized_diff=row.sanitized_diff,
        file_contexts=contexts,
    )


@router.post("/{item_id}/skip", response_model=QueueItemSummary)
async def skip_queue_item(
    item_id: uuid.UUID,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> QueueItemSummary:
    """Manually skip a pending or in-progress queue item (abandoning any active session)."""
    # Canonical lock order (StudySession -> IngestedItem) with NOWAIT prevents AB-BA deadlocks
    # against _resume_session / abandon_session (which also lock StudySession first).
    try:
        active_sessions = (
            await db.scalars(
                select(StudySession)
                .where(
                    StudySession.user_id == current_user.id,
                    StudySession.ingested_item_id == item_id,
                    StudySession.status == "active",
                )
                .with_for_update(nowait=True)
            )
        ).all()
        row = await db.scalar(
            select(IngestedItem)
            .where(
                IngestedItem.id == item_id,
                IngestedItem.user_id == current_user.id,
            )
            .with_for_update(nowait=True)
        )
    except DBAPIError as exc:
        if _is_lock_not_available(exc):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="진행 중인 학습 요청이 처리 중입니다. 잠시 후 다시 시도하세요.",
            ) from exc
        raise

    if row is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="해당 학습 항목을 찾을 수 없습니다.",
        )
    if row.queue_status == "completed":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="이미 완료된 학습 항목은 스킵할 수 없습니다.",
        )

    now = datetime.now(UTC)
    for active_sess in active_sessions:
        if active_sess.status == "active":
            active_sess.status = "abandoned"
            active_sess.completed_at = now

    row.queue_status = "skipped"
    row.skip_reason = "manual_skip"
    await db.commit()
    await db.refresh(row)

    latest_session = await db.scalar(
        select(StudySession.id)
        .where(
            StudySession.user_id == current_user.id,
            StudySession.ingested_item_id == row.id,
        )
        .order_by(StudySession.started_at.desc())
        .limit(1)
    )
    return QueueItemSummary(
        id=row.id,
        source_type=row.source_type,
        repo_name=row.repo_name,
        commit_sha=row.commit_sha,
        commit_message=row.commit_message,
        user_note=row.user_note,
        queue_status=row.queue_status,
        priority_score=row.priority_score,
        skip_reason=row.skip_reason,
        extracted_concepts=_parse_extracted_briefs(row),
        masking_report=MaskingReport.model_validate(row.masking_report or {}),
        latest_session_id=latest_session,
        created_at=row.created_at,
    )


@router.post("/{item_id}/restore", response_model=QueueItemSummary)
async def restore_queue_item(
    item_id: uuid.UUID,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> QueueItemSummary:
    """Restore a skipped queue item back to pending if it has analyzable extracted concepts."""
    row = await db.scalar(
        select(IngestedItem)
        .where(
            IngestedItem.id == item_id,
            IngestedItem.user_id == current_user.id,
        )
        .with_for_update()
    )
    if row is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="해당 학습 항목을 찾을 수 없습니다.",
        )
    if row.queue_status != "skipped":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="스킵 상태인 항목만 대기열로 복원할 수 있습니다.",
        )
    if not row.extracted_concepts:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="추출된 학습 개념이 없는 자동 스킵 항목은 복원할 수 없습니다.",
        )

    row.queue_status = "pending"
    row.skip_reason = None
    await db.commit()
    await db.refresh(row)

    latest_session = await db.scalar(
        select(StudySession.id)
        .where(
            StudySession.user_id == current_user.id,
            StudySession.ingested_item_id == row.id,
        )
        .order_by(StudySession.started_at.desc())
        .limit(1)
    )
    return QueueItemSummary(
        id=row.id,
        source_type=row.source_type,
        repo_name=row.repo_name,
        commit_sha=row.commit_sha,
        commit_message=row.commit_message,
        user_note=row.user_note,
        queue_status=row.queue_status,
        priority_score=row.priority_score,
        skip_reason=row.skip_reason,
        extracted_concepts=_parse_extracted_briefs(row),
        masking_report=MaskingReport.model_validate(row.masking_report or {}),
        latest_session_id=latest_session,
        created_at=row.created_at,
    )
