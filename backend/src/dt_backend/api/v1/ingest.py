"""FastAPI routers for commit and code ingestion (`POST /api/v1/ingest/*`)."""

from typing import Annotated

import structlog
from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from dt_backend.core.auth import get_current_user
from dt_backend.core.database import get_db_session
from dt_backend.models import User
from dt_backend.services.embedding_client import EmbeddingClient, EmbeddingClientError
from dt_backend.services.ingest_service import IngestService, IngestValidationError
from dt_backend.services.llm_client import LLMClient, LLMClientError
from dt_shared.sanitizer import mask_secrets_in_text
from dt_shared.schemas import CodeIngestRequest, CommitIngestRequest, IngestResponse

logger = structlog.get_logger(__name__)
router = APIRouter(prefix="/ingest", tags=["ingest"])
_ingest_service = IngestService()


def _get_llm_client(request: Request) -> LLMClient:
    return request.app.state.llm_client


def _get_embedding_client(request: Request) -> EmbeddingClient:
    return request.app.state.embedding_client


@router.post("/commit", response_model=IngestResponse, status_code=status.HTTP_200_OK)
async def ingest_commit(
    payload: CommitIngestRequest,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
    llm: Annotated[LLMClient, Depends(_get_llm_client)],
    embedder: Annotated[EmbeddingClient, Depends(_get_embedding_client)],
) -> IngestResponse:
    try:
        return await _ingest_service.ingest_commit(db, llm, embedder, current_user, payload)
    except IngestValidationError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except EmbeddingClientError as exc:
        masked_err, _ = mask_secrets_in_text(str(exc))
        logger.error("ingest_commit_embedding_error", error=masked_err)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="임베딩 서비스를 일시적으로 사용할 수 없습니다.",
        ) from exc
    except LLMClientError as exc:
        masked_err, _ = mask_secrets_in_text(str(exc))
        logger.error("ingest_commit_llm_error", error=masked_err, truncated=exc.truncated)
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="LLM 분석 서비스 호출 중 오류가 발생했습니다.",
        ) from exc


@router.post("/code", response_model=IngestResponse, status_code=status.HTTP_200_OK)
async def ingest_code(
    payload: CodeIngestRequest,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
    llm: Annotated[LLMClient, Depends(_get_llm_client)],
    embedder: Annotated[EmbeddingClient, Depends(_get_embedding_client)],
) -> IngestResponse:
    try:
        return await _ingest_service.ingest_code(db, llm, embedder, current_user, payload)
    except IngestValidationError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except EmbeddingClientError as exc:
        masked_err, _ = mask_secrets_in_text(str(exc))
        logger.error("ingest_code_embedding_error", error=masked_err)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="임베딩 서비스를 일시적으로 사용할 수 없습니다.",
        ) from exc
    except LLMClientError as exc:
        masked_err, _ = mask_secrets_in_text(str(exc))
        logger.error("ingest_code_llm_error", error=masked_err, truncated=exc.truncated)
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="LLM 분석 서비스 호출 중 오류가 발생했습니다.",
        ) from exc
