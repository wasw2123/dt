"""FastAPI routers for LangGraph study sessions and SSE streaming (`/api/v1/sessions/*`)."""

import json
import uuid
from collections.abc import AsyncIterator
from typing import Annotated

import structlog
from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from dt_backend.core.auth import get_current_user
from dt_backend.core.database import get_db_session
from dt_backend.models import StudySession, User
from dt_backend.services.embedding_client import EmbeddingClientError
from dt_backend.services.llm_client import LLMClientError
from dt_backend.services.rate_limiter import enforce_demo_llm_rate_limit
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


def _format_sse(event: str, payload: dict[str, object]) -> str:
    data_str = json.dumps(payload, ensure_ascii=False, default=str)
    return f"event: {event}\ndata: {data_str}\n\n"


async def _ensure_active_session_for_stream(
    db: AsyncSession,
    *,
    session_id: uuid.UUID,
    user_id: uuid.UUID,
) -> None:
    session = await db.scalar(
        select(StudySession).where(
            StudySession.id == session_id,
            StudySession.user_id == user_id,
        )
    )
    if session is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="해당 학습 세션을 찾을 수 없습니다.",
        )
    if session.status != "active":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="이미 종료된 학습 세션입니다.",
        )


@router.post("", response_model=SessionStateResponse, status_code=status.HTTP_200_OK)
async def create_or_resume_session(
    payload: CreateSessionRequest,
    current_user: Annotated[User, Depends(enforce_demo_llm_rate_limit)],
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
    current_user: Annotated[User, Depends(enforce_demo_llm_rate_limit)],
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
    current_user: Annotated[User, Depends(enforce_demo_llm_rate_limit)],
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


@router.post("/{session_id}/answer/stream")
async def submit_session_answer_stream(
    session_id: uuid.UUID,
    payload: AnswerRequest,
    request: Request,
    current_user: Annotated[User, Depends(enforce_demo_llm_rate_limit)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
    graph: Annotated[StudyCompiledGraph, Depends(_get_study_graph)],
) -> StreamingResponse:
    """Stream study-turn progress and results as Server-Sent Events (SSE)."""
    await _ensure_active_session_for_stream(db, session_id=session_id, user_id=current_user.id)
    session_factory: async_sessionmaker[AsyncSession] = request.app.state.session_factory
    raw_request_id: object = getattr(request.state, "request_id", None)
    request_id = raw_request_id if isinstance(raw_request_id, str) and raw_request_id else None

    async def event_stream() -> AsyncIterator[str]:
        if request_id is not None:
            structlog.contextvars.bind_contextvars(request_id=request_id)
        try:
            yield _format_sse(
                "stage",
                {"stage": "grading", "message": "답변 채점 및 공식 문서 출처 검증 중..."},
            )
            async with session_factory() as stream_db:
                state = await _session_service.submit_answer(
                    stream_db, graph, current_user, session_id, payload.answer
                )
            for turn in state.new_turns:
                yield _format_sse("turn", turn.model_dump(mode="json"))
            yield _format_sse("session", state.model_dump(mode="json"))
            yield _format_sse("done", {"status": state.status})
        except SessionNotFoundError as exc:
            yield _format_sse("error", {"status_code": 404, "detail": str(exc)})
        except SessionConflictError as exc:
            yield _format_sse("error", {"status_code": 409, "detail": str(exc)})
        except EmbeddingClientError as exc:
            masked_err, _ = mask_secrets_in_text(str(exc))
            logger.error("session_answer_stream_embedding_error", error=masked_err)
            yield _format_sse(
                "error",
                {
                    "status_code": 503,
                    "detail": "임베딩 서비스를 일시적으로 사용할 수 없습니다.",
                    "request_id": request_id,
                },
            )
        except LLMClientError as exc:
            masked_err, _ = mask_secrets_in_text(str(exc))
            logger.error("session_answer_stream_llm_error", error=masked_err)
            yield _format_sse(
                "error",
                {
                    "status_code": 502,
                    "detail": "LLM 채점 처리 중 오류가 발생했습니다.",
                    "request_id": request_id,
                },
            )
        except Exception as exc:
            logger.error(
                "session_answer_stream_unhandled_error",
                error_type=type(exc).__name__,
                session_id=str(session_id),
            )
            yield _format_sse(
                "error",
                {
                    "status_code": 500,
                    "detail": "스트리밍 처리 중 내부 서버 오류가 발생했습니다.",
                    "request_id": request_id,
                },
            )
        finally:
            if request_id is not None:
                structlog.contextvars.clear_contextvars()

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.post("/{session_id}/reveal/stream")
async def reveal_session_explanation_stream(
    session_id: uuid.UUID,
    request: Request,
    current_user: Annotated[User, Depends(enforce_demo_llm_rate_limit)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
    graph: Annotated[StudyCompiledGraph, Depends(_get_study_graph)],
) -> StreamingResponse:
    """Stream `/reveal` drilldown explanation and follow-up question as SSE."""
    await _ensure_active_session_for_stream(db, session_id=session_id, user_id=current_user.id)
    session_factory: async_sessionmaker[AsyncSession] = request.app.state.session_factory
    raw_request_id: object = getattr(request.state, "request_id", None)
    request_id = raw_request_id if isinstance(raw_request_id, str) and raw_request_id else None

    async def event_stream() -> AsyncIterator[str]:
        if request_id is not None:
            structlog.contextvars.bind_contextvars(request_id=request_id)
        try:
            yield _format_sse(
                "stage",
                {"stage": "explaining", "message": "코드 맥락·선행 원리 심화 해설 생성 중..."},
            )
            async with session_factory() as stream_db:
                state = await _session_service.request_reveal(
                    stream_db, graph, current_user, session_id
                )
            for turn in state.new_turns:
                yield _format_sse("turn", turn.model_dump(mode="json"))
            yield _format_sse("session", state.model_dump(mode="json"))
            yield _format_sse("done", {"status": state.status})
        except SessionNotFoundError as exc:
            yield _format_sse("error", {"status_code": 404, "detail": str(exc)})
        except SessionConflictError as exc:
            yield _format_sse("error", {"status_code": 409, "detail": str(exc)})
        except EmbeddingClientError as exc:
            masked_err, _ = mask_secrets_in_text(str(exc))
            logger.error("session_reveal_stream_embedding_error", error=masked_err)
            yield _format_sse(
                "error",
                {
                    "status_code": 503,
                    "detail": "임베딩 서비스를 일시적으로 사용할 수 없습니다.",
                    "request_id": request_id,
                },
            )
        except LLMClientError as exc:
            masked_err, _ = mask_secrets_in_text(str(exc))
            logger.error("session_reveal_stream_llm_error", error=masked_err)
            yield _format_sse(
                "error",
                {
                    "status_code": 502,
                    "detail": "LLM 심화 해설 생성 중 오류가 발생했습니다.",
                    "request_id": request_id,
                },
            )
        except Exception as exc:
            logger.error(
                "session_reveal_stream_unhandled_error",
                error_type=type(exc).__name__,
                session_id=str(session_id),
            )
            yield _format_sse(
                "error",
                {
                    "status_code": 500,
                    "detail": "스트리밍 처리 중 내부 서버 오류가 발생했습니다.",
                    "request_id": request_id,
                },
            )
        finally:
            if request_id is not None:
                structlog.contextvars.clear_contextvars()

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
