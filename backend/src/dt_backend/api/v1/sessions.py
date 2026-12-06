"""FastAPI routers for LangGraph study sessions and SSE streaming (`/api/v1/sessions/*`)."""

import asyncio
import contextlib
import json
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Annotated

import structlog
from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from dt_backend.core.auth import get_current_user
from dt_backend.core.database import get_db_session
from dt_backend.graph.streaming import bind_stream_callback
from dt_backend.models import StudySession, User
from dt_backend.services.embedding_client import EmbeddingClient, EmbeddingClientError
from dt_backend.services.llm_client import LLMClient, LLMClientError
from dt_backend.services.rag_retriever import HybridRagRetriever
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


class FollowupAskRequest(BaseModel):
    question: str = Field(min_length=1, max_length=2000)
    concept_id: uuid.UUID | None = None

    @field_validator("question")
    @classmethod
    def _question_must_not_be_blank(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("질문 내용은 비어 있을 수 없습니다.")
        return stripped


class TradeoffRequest(BaseModel):
    concept_id: uuid.UUID | None = None


def _get_study_graph(request: Request) -> StudyCompiledGraph:
    return request.app.state.study_graph


def _get_llm_client(request: Request) -> LLMClient:
    return request.app.state.llm_client


def _get_embedding_client(request: Request) -> EmbeddingClient:
    return request.app.state.embedding_client


def _get_rag_retriever(request: Request) -> HybridRagRetriever:
    retriever: HybridRagRetriever | None = getattr(request.app.state, "rag_retriever", None)
    if retriever is None:
        retriever = HybridRagRetriever()
        request.app.state.rag_retriever = retriever
    return retriever


def _format_sse(event: str, payload: dict[str, object]) -> str:
    data_str = json.dumps(payload, ensure_ascii=False, default=str)
    return f"event: {event}\ndata: {data_str}\n\n"


async def _ensure_session_for_stream(
    db: AsyncSession,
    *,
    session_id: uuid.UUID,
    user_id: uuid.UUID,
    allow_completed: bool = False,
    concept_id: uuid.UUID | None = None,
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
    if session.status == "abandoned" or (not allow_completed and session.status != "active"):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                "중단된 학습 세션에서는 요청할 수 없습니다."
                if session.status == "abandoned"
                else "이미 종료된 학습 세션입니다."
            ),
        )
    if concept_id is not None and str(concept_id) not in (session.target_concept_ids or []):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="해당 세션에 속하지 않는 개념입니다.",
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


@router.post("/{session_id}/abandon", response_model=SessionStateResponse)
async def abandon_session(
    session_id: uuid.UUID,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> SessionStateResponse:
    """Abandon an active study session and revert its parent queue item to pending."""
    try:
        return await _session_service.abandon_session(db, current_user, session_id)
    except SessionNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except SessionConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc


@router.post("/{session_id}/ask", response_model=SessionStateResponse)
async def ask_session_followup(
    session_id: uuid.UUID,
    payload: FollowupAskRequest,
    current_user: Annotated[User, Depends(enforce_demo_llm_rate_limit)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
    llm: Annotated[LLMClient, Depends(_get_llm_client)],
    embedder: Annotated[EmbeddingClient, Depends(_get_embedding_client)],
    retriever: Annotated[HybridRagRetriever, Depends(_get_rag_retriever)],
) -> SessionStateResponse:
    """Answer a free-form /ask question without grading or mutating mastery/drilldown."""
    try:
        return await _session_service.ask_followup(
            db,
            llm=llm,
            retriever=retriever,
            embedder=embedder,
            user=current_user,
            session_id=session_id,
            question_text=payload.question,
            concept_id=payload.concept_id,
        )
    except SessionNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except SessionConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except EmbeddingClientError as exc:
        masked_err, _ = mask_secrets_in_text(str(exc))
        logger.error("session_ask_embedding_error", error=masked_err)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="임베딩 서비스를 일시적으로 사용할 수 없습니다.",
        ) from exc
    except LLMClientError as exc:
        masked_err, _ = mask_secrets_in_text(str(exc))
        logger.error("session_ask_llm_error", error=masked_err, truncated=exc.truncated)
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="자유 질문 답변 생성 중 오류가 발생했습니다.",
        ) from exc


@router.post("/{session_id}/tradeoff", response_model=SessionStateResponse)
async def request_session_tradeoff(
    session_id: uuid.UUID,
    current_user: Annotated[User, Depends(enforce_demo_llm_rate_limit)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
    llm: Annotated[LLMClient, Depends(_get_llm_client)],
    embedder: Annotated[EmbeddingClient, Depends(_get_embedding_client)],
    retriever: Annotated[HybridRagRetriever, Depends(_get_rag_retriever)],
    payload: TradeoffRequest | None = None,
) -> SessionStateResponse:
    """Generate an on-demand tradeoff_extra turn for a concept in the session."""
    try:
        return await _session_service.generate_tradeoff_extra(
            db,
            llm=llm,
            retriever=retriever,
            embedder=embedder,
            user=current_user,
            session_id=session_id,
            concept_id=payload.concept_id if payload is not None else None,
        )
    except SessionNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except SessionConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except EmbeddingClientError as exc:
        masked_err, _ = mask_secrets_in_text(str(exc))
        logger.error("session_tradeoff_embedding_error", error=masked_err)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="임베딩 서비스를 일시적으로 사용할 수 없습니다.",
        ) from exc
    except LLMClientError as exc:
        masked_err, _ = mask_secrets_in_text(str(exc))
        logger.error("session_tradeoff_llm_error", error=masked_err, truncated=exc.truncated)
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="실무 트레이드오프 보충 생성 중 오류가 발생했습니다.",
        ) from exc


async def _stream_session_action(
    *,
    session_factory: async_sessionmaker[AsyncSession],
    session_id: uuid.UUID,
    request_id: str | None,
    initial_stage: str,
    initial_message: str,
    log_prefix: str,
    llm_error_detail: str,
    action_fn: Callable[[AsyncSession], Awaitable[SessionStateResponse]],
) -> AsyncIterator[str]:
    """Run a session action concurrently while streaming live stage/delta SSE events."""
    if request_id is not None:
        structlog.contextvars.bind_contextvars(request_id=request_id)

    event_queue: asyncio.Queue[tuple[str, dict[str, object]] | None] = asyncio.Queue()

    async def _push_event(ev_name: str, payload: dict[str, object]) -> None:
        await event_queue.put((ev_name, payload))

    async def _worker() -> SessionStateResponse:
        if request_id is not None:
            structlog.contextvars.bind_contextvars(request_id=request_id)
        try:
            with bind_stream_callback(_push_event):
                async with session_factory() as stream_db:
                    return await action_fn(stream_db)
        finally:
            await event_queue.put(None)

    worker_task = asyncio.create_task(_worker())
    try:
        yield _format_sse("stage", {"stage": initial_stage, "message": initial_message})

        while True:
            queued = await event_queue.get()
            if queued is None:
                break
            ev_name, ev_payload = queued
            yield _format_sse(ev_name, ev_payload)

        state = await worker_task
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
        logger.error(f"{log_prefix}_embedding_error", error=masked_err)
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
        logger.error(f"{log_prefix}_llm_error", error=masked_err)
        yield _format_sse(
            "error",
            {
                "status_code": 502,
                "detail": llm_error_detail,
                "request_id": request_id,
            },
        )
    except Exception as exc:
        logger.error(
            f"{log_prefix}_unhandled_error",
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
        if not worker_task.done():
            worker_task.cancel()
            with contextlib.suppress(BaseException):
                await worker_task
        elif not worker_task.cancelled():
            with contextlib.suppress(BaseException):
                _ = worker_task.exception()
        if request_id is not None:
            structlog.contextvars.clear_contextvars()


@router.post("/{session_id}/answer/stream")
async def submit_session_answer_stream(
    session_id: uuid.UUID,
    payload: AnswerRequest,
    request: Request,
    current_user: Annotated[User, Depends(enforce_demo_llm_rate_limit)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
    graph: Annotated[StudyCompiledGraph, Depends(_get_study_graph)],
) -> StreamingResponse:
    """Stream study-turn progress, live LLM token deltas, and persisted results as SSE."""
    await _ensure_session_for_stream(db, session_id=session_id, user_id=current_user.id)
    session_factory: async_sessionmaker[AsyncSession] = request.app.state.session_factory
    raw_request_id: object = getattr(request.state, "request_id", None)
    request_id = raw_request_id if isinstance(raw_request_id, str) and raw_request_id else None

    async def _run_answer(stream_db: AsyncSession) -> SessionStateResponse:
        return await _session_service.submit_answer(
            stream_db, graph, current_user, session_id, payload.answer
        )

    return StreamingResponse(
        _stream_session_action(
            session_factory=session_factory,
            session_id=session_id,
            request_id=request_id,
            initial_stage="grading",
            initial_message="답변 채점 및 공식 문서 출처 검증 중...",
            log_prefix="session_answer_stream",
            llm_error_detail="LLM 채점 처리 중 오류가 발생했습니다.",
            action_fn=_run_answer,
        ),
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
    """Stream `/reveal` drilldown explanation deltas and follow-up question as SSE."""
    await _ensure_session_for_stream(db, session_id=session_id, user_id=current_user.id)
    session_factory: async_sessionmaker[AsyncSession] = request.app.state.session_factory
    raw_request_id: object = getattr(request.state, "request_id", None)
    request_id = raw_request_id if isinstance(raw_request_id, str) and raw_request_id else None

    async def _run_reveal(stream_db: AsyncSession) -> SessionStateResponse:
        return await _session_service.request_reveal(stream_db, graph, current_user, session_id)

    return StreamingResponse(
        _stream_session_action(
            session_factory=session_factory,
            session_id=session_id,
            request_id=request_id,
            initial_stage="explaining",
            initial_message="코드 맥락·선행 원리 심화 해설 생성 중...",
            log_prefix="session_reveal_stream",
            llm_error_detail="LLM 심화 해설 생성 중 오류가 발생했습니다.",
            action_fn=_run_reveal,
        ),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.post("/{session_id}/ask/stream")
async def ask_session_followup_stream(
    session_id: uuid.UUID,
    payload: FollowupAskRequest,
    request: Request,
    current_user: Annotated[User, Depends(enforce_demo_llm_rate_limit)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
    llm: Annotated[LLMClient, Depends(_get_llm_client)],
    embedder: Annotated[EmbeddingClient, Depends(_get_embedding_client)],
    retriever: Annotated[HybridRagRetriever, Depends(_get_rag_retriever)],
) -> StreamingResponse:
    """Stream free-form `/ask` answer deltas without grading or mutating mastery."""
    await _ensure_session_for_stream(
        db,
        session_id=session_id,
        user_id=current_user.id,
        allow_completed=True,
        concept_id=payload.concept_id,
    )
    session_factory: async_sessionmaker[AsyncSession] = request.app.state.session_factory
    raw_request_id: object = getattr(request.state, "request_id", None)
    request_id = raw_request_id if isinstance(raw_request_id, str) and raw_request_id else None

    async def _run_ask(stream_db: AsyncSession) -> SessionStateResponse:
        return await _session_service.ask_followup(
            stream_db,
            llm=llm,
            retriever=retriever,
            embedder=embedder,
            user=current_user,
            session_id=session_id,
            question_text=payload.question,
            concept_id=payload.concept_id,
        )

    return StreamingResponse(
        _stream_session_action(
            session_factory=session_factory,
            session_id=session_id,
            request_id=request_id,
            initial_stage="followup_qa",
            initial_message="공식 문서 검색 및 자유 질문 답변 생성 중...",
            log_prefix="session_ask_stream",
            llm_error_detail="자유 질문 답변 생성 중 오류가 발생했습니다.",
            action_fn=_run_ask,
        ),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.post("/{session_id}/tradeoff/stream")
async def request_session_tradeoff_stream(
    session_id: uuid.UUID,
    request: Request,
    current_user: Annotated[User, Depends(enforce_demo_llm_rate_limit)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
    llm: Annotated[LLMClient, Depends(_get_llm_client)],
    embedder: Annotated[EmbeddingClient, Depends(_get_embedding_client)],
    retriever: Annotated[HybridRagRetriever, Depends(_get_rag_retriever)],
    payload: TradeoffRequest | None = None,
) -> StreamingResponse:
    """Stream on-demand `tradeoff_extra` note deltas as SSE."""
    concept_id = payload.concept_id if payload is not None else None
    await _ensure_session_for_stream(
        db,
        session_id=session_id,
        user_id=current_user.id,
        allow_completed=True,
        concept_id=concept_id,
    )
    session_factory: async_sessionmaker[AsyncSession] = request.app.state.session_factory
    raw_request_id: object = getattr(request.state, "request_id", None)
    request_id = raw_request_id if isinstance(raw_request_id, str) and raw_request_id else None

    async def _run_tradeoff(stream_db: AsyncSession) -> SessionStateResponse:
        return await _session_service.generate_tradeoff_extra(
            stream_db,
            llm=llm,
            retriever=retriever,
            embedder=embedder,
            user=current_user,
            session_id=session_id,
            concept_id=concept_id,
        )

    return StreamingResponse(
        _stream_session_action(
            session_factory=session_factory,
            session_id=session_id,
            request_id=request_id,
            initial_stage="tradeoff_extra",
            initial_message="실무 트레이드오프·운영 한계 보충 생성 중...",
            log_prefix="session_tradeoff_stream",
            llm_error_detail="실무 트레이드오프 보충 생성 중 오류가 발생했습니다.",
            action_fn=_run_tradeoff,
        ),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
