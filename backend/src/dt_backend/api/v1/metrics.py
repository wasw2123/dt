"""Observability & LLM token/latency usage endpoints (`/api/v1/metrics/*`)."""

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.ext.asyncio import AsyncSession

from dt_backend.core.auth import get_current_user
from dt_backend.core.database import get_db_session
from dt_backend.models import User
from dt_backend.services.metrics_service import (
    MetricsNotFoundError,
    SessionMetricsResponse,
    UserUsageMetricsResponse,
    get_session_metrics,
    get_user_usage_metrics,
)

router = APIRouter(prefix="/metrics", tags=["metrics"])


@router.get("/sessions/{session_id}", response_model=SessionMetricsResponse)
async def read_session_metrics(
    session_id: uuid.UUID,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> SessionMetricsResponse:
    """Return stage-by-stage latency, token usage, and estimated cost for a single study session."""
    try:
        return await get_session_metrics(db, current_user, session_id)
    except MetricsNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(exc),
        ) from exc


@router.get("/usage", response_model=UserUsageMetricsResponse)
async def read_user_usage_metrics(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
    days: Annotated[int, Query(ge=1, le=365)] = 30,
) -> UserUsageMetricsResponse:
    """Return tenant-isolated LLM token, latency, and estimated cost usage over the last N days."""
    return await get_user_usage_metrics(db, current_user, window_days=days)
