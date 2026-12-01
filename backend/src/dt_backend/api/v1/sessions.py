"""FastAPI routers for LangGraph study sessions (`/api/v1/sessions/*`)."""

import uuid
from typing import Annotated

import structlog
from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, Field, field_validator
from sqlalchemy.ext.asyncio import AsyncSession

from dt_backend.core.auth import get_current_user
from dt_backend.core.database import get_db_session
from dt_backend.models import User
from dt_backend.services.embedding_client import EmbeddingClientError
from dt_backend.services.llm_client import LLMClientError
from dt_backend.services.session_service import (
    SessionConflictError,
    SessionNotFoundError,
    SessionStateResponse,
    StudyCompiledGraph,
    StudySessionService,
)
from dt_shared.sanitizer import mask_secrets_in_text

logger = structlog.get_logger(__name__)
router = APIRouter(prefix="/sessions", tags=["sessions"])
_session_service = StudySessionService()


class CreateSessionRequest(BaseModel):
    ingested_item_id: uuid.UUID


class AnswerRequest(BaseModel):
    answer: str = Field(min_length=1, max_length=4000)

    @field_validator("answer")
    @classmethod
    def _must_not_be_blank(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("답변 내용은 비어 있을 수 없습니다.")
        return stripped


def _get_study_graph(request: Request) -> StudyCompiledGraph:
    return request.app.state.study_graph


@router.post("", response_model=SessionStateResponse, status_code=status.HTTP_200_OK)
async def create_or_resume_session(
    payload: CreateSessionRequest,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
    graph: Annotated[StudyCompiledGraph, Depends(_get_study_graph)],
) -> SessionStateResponse:
    try:
        return await _session_service.start_or_resume_session(
            db, graph, current_user, payload.ingested_item_id
        )
    except SessionNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except SessionConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except EmbeddingClientError as exc:
        masked_err, _ = mask_secrets_in_text(str(exc))
        logger.error("session_start_embedding_error", error=masked_err)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="임베딩 서비스를 일시적으로 사용할 수 없습니다.",
        ) from exc
    except LLMClientError as exc:
        masked_err, _ = mask_secrets_in_text(str(exc))
        logger.error("session_start_llm_error", error=masked_err, truncated=exc.truncated)
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="LLM 학습 세션 시작 중 오류가 발생했습니다.",
        ) from exc


@router.get("/{session_id}", response_model=SessionStateResponse)
async def read_session(
    session_id: uuid.UUID,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> SessionStateResponse:
    try:
        return await _session_service.get_session(db, current_user, session_id)
    except SessionNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.post("/{session_id}/answer", response_model=SessionStateResponse)
async def submit_session_answer(
    session_id: uuid.UUID,
    payload: AnswerRequest,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
    graph: Annotated[StudyCompiledGraph, Depends(_get_study_graph)],
) -> SessionStateResponse:
    try:
        return await _session_service.submit_answer(
            db, graph, current_user, session_id, payload.answer
        )
    except SessionNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except SessionConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except EmbeddingClientError as exc:
        masked_err, _ = mask_secrets_in_text(str(exc))
        logger.error("session_answer_embedding_error", error=masked_err)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="임베딩 서비스를 일시적으로 사용할 수 없습니다.",
        ) from exc
    except LLMClientError as exc:
        masked_err, _ = mask_secrets_in_text(str(exc))
        logger.error("session_answer_llm_error", error=masked_err, truncated=exc.truncated)
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="LLM 채점 처리 중 오류가 발생했습니다.",
        ) from exc


@router.post("/{session_id}/reveal", response_model=SessionStateResponse)
async def reveal_session_explanation(
    session_id: uuid.UUID,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
    graph: Annotated[StudyCompiledGraph, Depends(_get_study_graph)],
) -> SessionStateResponse:
    try:
        return await _session_service.request_reveal(db, graph, current_user, session_id)
    except SessionNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except SessionConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except EmbeddingClientError as exc:
        masked_err, _ = mask_secrets_in_text(str(exc))
        logger.error("session_reveal_embedding_error", error=masked_err)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="임베딩 서비스를 일시적으로 사용할 수 없습니다.",
        ) from exc
    except LLMClientError as exc:
        masked_err, _ = mask_secrets_in_text(str(exc))
        logger.error("session_reveal_llm_error", error=masked_err, truncated=exc.truncated)
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="LLM 심화 해설 생성 중 오류가 발생했습니다.",
        ) from exc
