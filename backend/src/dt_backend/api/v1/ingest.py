"""FastAPI routers for commit, code, and web direct ingestion (`/api/v1/ingest/*`)."""

from typing import Annotated

import structlog
from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from dt_backend.core.database import get_db_session
from dt_backend.models import User
from dt_backend.services.demo_samples import (
    CURATED_SAMPLES,
    CURATED_SAMPLES_BY_ID,
    CuratedSampleDiff,
)
from dt_backend.services.embedding_client import EmbeddingClient, EmbeddingClientError
from dt_backend.services.github_webhook import (
    GitHubCommitFetcher,
    GitHubFetchError,
    GitHubWebhookValidationError,
    parse_public_github_commit_url,
)
from dt_backend.services.ingest_service import IngestService, IngestValidationError
from dt_backend.services.llm_client import LLMClient, LLMClientError
from dt_backend.services.rate_limiter import enforce_demo_llm_rate_limit
from dt_shared.sanitizer import SanitizePolicy, mask_secrets_in_text, sanitize_diff
from dt_shared.schemas import (
    DEFAULT_MAX_DIFF_LINES,
    MAX_DIFF_CHARS,
    MAX_NOTE_CHARS,
    CodeIngestRequest,
    CommitIngestRequest,
    IngestResponse,
)

logger = structlog.get_logger(__name__)
router = APIRouter(prefix="/ingest", tags=["ingest"])
_ingest_service = IngestService()


class WebIngestRequest(BaseModel):
    sample_id: str | None = Field(default=None, max_length=64)
    github_commit_url: str | None = Field(default=None, max_length=512)
    raw_text: str | None = Field(default=None, max_length=MAX_DIFF_CHARS)
    file_name: str | None = Field(default=None, max_length=256)
    user_note: str | None = Field(default=None, max_length=MAX_NOTE_CHARS)


def _get_llm_client(request: Request) -> LLMClient:
    return request.app.state.llm_client


def _get_embedding_client(request: Request) -> EmbeddingClient:
    return request.app.state.embedding_client


def _get_github_fetcher(request: Request) -> GitHubCommitFetcher:
    return request.app.state.github_fetcher


@router.get("/samples", response_model=list[CuratedSampleDiff])
async def list_curated_samples() -> list[CuratedSampleDiff]:
    """Return curated sample diffs for 1-click web demo ingestion."""
    return list(CURATED_SAMPLES)


@router.post("/commit", response_model=IngestResponse, status_code=status.HTTP_200_OK)
async def ingest_commit(
    payload: CommitIngestRequest,
    current_user: Annotated[User, Depends(enforce_demo_llm_rate_limit)],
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
    current_user: Annotated[User, Depends(enforce_demo_llm_rate_limit)],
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


@router.post("/web", response_model=IngestResponse, status_code=status.HTTP_200_OK)
async def ingest_web_input(
    payload: WebIngestRequest,
    current_user: Annotated[User, Depends(enforce_demo_llm_rate_limit)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
    llm: Annotated[LLMClient, Depends(_get_llm_client)],
    embedder: Annotated[EmbeddingClient, Depends(_get_embedding_client)],
    github_fetcher: Annotated[GitHubCommitFetcher, Depends(_get_github_fetcher)],
) -> IngestResponse:
    """Ingest a curated sample diff, a public GitHub commit URL (SSRF-safe), or pasted code."""
    modes = [
        bool(payload.sample_id and payload.sample_id.strip()),
        bool(payload.github_commit_url and payload.github_commit_url.strip()),
        bool(payload.raw_text and payload.raw_text.strip()),
    ]
    if sum(modes) != 1:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="sample_id, github_commit_url, raw_text 중 정확히 한 가지 입력만 지정하세요.",
        )

    try:
        if payload.sample_id and payload.sample_id.strip():
            sample = CURATED_SAMPLES_BY_ID.get(payload.sample_id.strip())
            if sample is None:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail="요청한 샘플 diff를 찾을 수 없습니다.",
                )
            req = CommitIngestRequest(
                repo_name=sample.repo_name,
                commit_sha=None,
                commit_message=sample.title,
                user_note=(payload.user_note or sample.user_note).strip(),
                diff_text=sample.diff_text,
            )
            return await _ingest_service.ingest_commit(
                db, llm, embedder, current_user, req, source_type="web_input"
            )

        if payload.github_commit_url and payload.github_commit_url.strip():
            try:
                repo_name, sha = parse_public_github_commit_url(payload.github_commit_url)
            except GitHubWebhookValidationError as exc:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=str(exc),
                ) from exc
            try:
                diff_text = await github_fetcher.fetch_commit_diff(repo_name, sha)
            except GitHubFetchError as exc:
                logger.warning("ingest_web_github_fetch_failed", repo=repo_name, sha=sha)
                raise HTTPException(
                    status_code=status.HTTP_502_BAD_GATEWAY,
                    detail=(
                        "공개 GitHub 커밋 diff를 불러오지 못했습니다. "
                        "URL과 저장소 공개 여부를 확인하세요."
                    ),
                ) from exc

            # Pre-sanitize BEFORE CommitIngestRequest so 200-512 KiB commits with lockfiles
            # drop excluded files cleanly instead of failing max_length=200_000 validation.
            pre_sanitized, _ = sanitize_diff(
                diff_text,
                policy=SanitizePolicy(max_lines=DEFAULT_MAX_DIFF_LINES),
            )
            req = CommitIngestRequest(
                repo_name=repo_name,
                commit_sha=sha,
                commit_message=f"GitHub commit {sha[:8]}",
                user_note=payload.user_note.strip() if payload.user_note else None,
                diff_text=pre_sanitized[:MAX_DIFF_CHARS],
            )
            return await _ingest_service.ingest_commit(
                db, llm, embedder, current_user, req, source_type="web_input"
            )

        # Pasted raw diff or source snippet
        code_req = CodeIngestRequest(
            repo_name="web-paste",
            target_spec=(payload.file_name or "snippet.py").strip(),
            user_note=payload.user_note.strip() if payload.user_note else None,
            diff_or_code_text=(payload.raw_text or "").strip(),
        )
        return await _ingest_service.ingest_code(
            db, llm, embedder, current_user, code_req, source_type="web_input"
        )
    except IngestValidationError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except EmbeddingClientError as exc:
        masked_err, _ = mask_secrets_in_text(str(exc))
        logger.error("ingest_web_embedding_error", error=masked_err)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="임베딩 서비스를 일시적으로 사용할 수 없습니다.",
        ) from exc
    except LLMClientError as exc:
        masked_err, _ = mask_secrets_in_text(str(exc))
        logger.error("ingest_web_llm_error", error=masked_err, truncated=exc.truncated)
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="LLM 분석 서비스 호출 중 오류가 발생했습니다.",
        ) from exc
