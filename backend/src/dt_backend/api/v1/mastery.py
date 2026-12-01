"""FastAPI router for per-domain and per-concept mastery status (`GET /api/v1/mastery`)."""

from typing import Annotated

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from dt_backend.core.auth import get_current_user
from dt_backend.core.database import get_db_session
from dt_backend.graph.state import MasteryStatusLiteral
from dt_backend.models import User
from dt_backend.services.mastery_service import MasteryOverviewResponse, get_mastery_overview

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
