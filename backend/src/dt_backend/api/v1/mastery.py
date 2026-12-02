"""FastAPI router for mastery overview and per-concept commit/turn history (`/api/v1/mastery`)."""

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.ext.asyncio import AsyncSession

from dt_backend.core.auth import get_current_user
from dt_backend.core.database import get_db_session
from dt_backend.graph.state import MasteryStatusLiteral
from dt_backend.models import User
from dt_backend.services.mastery_service import (
    ConceptHistoryResponse,
    MasteryOverviewResponse,
    get_concept_history,
    get_mastery_overview,
)

router = APIRouter(prefix="/mastery", tags=["mastery"])


@router.get("", response_model=MasteryOverviewResponse)
async def read_mastery(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
    domain: Annotated[str | None, Query(max_length=64)] = None,
    status_filter: Annotated[MasteryStatusLiteral | None, Query(alias="status")] = None,
) -> MasteryOverviewResponse:
    return await get_mastery_overview(
        db,
        current_user.id,
        domain=domain,
        status_filter=status_filter,
    )


@router.get("/{concept_id}/history", response_model=ConceptHistoryResponse)
async def read_concept_history(
    concept_id: uuid.UUID,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> ConceptHistoryResponse:
    history = await get_concept_history(db, current_user.id, concept_id)
    if history is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="해당 개념을 찾을 수 없습니다.",
        )
    return history
