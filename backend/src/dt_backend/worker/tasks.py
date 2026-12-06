"""Celery async tasks for GitHub Webhook commit ingestion and expired demo cleanup."""

import asyncio
from datetime import UTC, datetime
from typing import Literal, Protocol

import structlog
from pydantic import BaseModel
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from dt_backend.core.config import get_settings
from dt_backend.core.database import build_engine, build_session_factory
from dt_backend.models import IngestedItem, User
from dt_backend.services.embedding_client import (
    EmbeddingClient,
    EmbeddingClientError,
    build_embedding_client,
)
from dt_backend.services.github_webhook import (
    GitHubCommitFetcher,
    GitHubFetchError,
    HttpxGitHubCommitFetcher,
    validate_github_commit_sha,
    validate_github_repo_name,
)
from dt_backend.services.ingest_service import IngestService
from dt_backend.services.llm_client import LLMClient, LLMClientError, build_llm_client
from dt_backend.worker.celery_app import celery_app
from dt_shared.sanitizer import SanitizePolicy, sanitize_diff
from dt_shared.schemas import DEFAULT_MAX_DIFF_LINES, MAX_DIFF_CHARS, CommitIngestRequest

logger = structlog.get_logger(__name__)


class WebhookIngestResult(BaseModel):
    status: Literal["ingested", "already_ingested", "skipped", "owner_not_found"]
    ingested_item_id: str | None = None
    queue_status: str | None = None
    priority_score: int = 0
    skip_reason: str | None = None


class WebhookTaskDispatcher(Protocol):
    def enqueue_github_commit(
        self,
        *,
        owner_email: str,
        repo_name: str,
        commit_sha: str,
        commit_message: str,
    ) -> str: ...


async def ingest_webhook_commit_async(
    *,
    db: AsyncSession,
    llm: LLMClient,
    embedder: EmbeddingClient,
    fetcher: GitHubCommitFetcher,
    owner_email: str,
    repo_name: str,
    commit_sha: str,
    commit_message: str,
) -> WebhookIngestResult:
    """Fetch commit diff from GitHub and run full 2-stage webhook noise filter + ingestion."""
    safe_repo = validate_github_repo_name(repo_name)
    safe_sha = validate_github_commit_sha(commit_sha)

    owner = await db.scalar(
        select(User).where(User.email == owner_email, User.is_demo.is_(False))
    )
    if owner is None:
        logger.warning("webhook_owner_not_found", owner_email=owner_email, repo=safe_repo)
        return WebhookIngestResult(status="owner_not_found")

    # Fast-path idempotency check BEFORE hitting GitHub API or LLM
    existing = await db.scalar(
        select(IngestedItem).where(
            IngestedItem.user_id == owner.id,
            IngestedItem.repo_name == safe_repo,
            IngestedItem.commit_sha == safe_sha,
        )
    )
    if existing is not None:
        return WebhookIngestResult(
            status="already_ingested",
            ingested_item_id=str(existing.id),
            queue_status=existing.queue_status,
            priority_score=existing.priority_score,
            skip_reason=existing.skip_reason,
        )

    diff_text = await fetcher.fetch_commit_diff(safe_repo, safe_sha)
    # Strip excluded lockfiles & cap lines BEFORE CommitIngestRequest(max_length=200_000)
    pre_sanitized, _ = sanitize_diff(
        diff_text,
        policy=SanitizePolicy(max_lines=DEFAULT_MAX_DIFF_LINES),
    )
    req = CommitIngestRequest(
        repo_name=safe_repo,
        commit_sha=safe_sha,
        commit_message=commit_message[:2000] if commit_message else None,
        user_note=None,
        diff_text=pre_sanitized[:MAX_DIFF_CHARS],
        file_contexts=[],
    )
    ingest_res = await IngestService().ingest_commit(
        db,
        llm,
        embedder,
        owner,
        req,
        source_type="webhook",
    )

    result_status: Literal["ingested", "already_ingested", "skipped"]
    if ingest_res.already_ingested:
        result_status = "already_ingested"
    elif ingest_res.queue_status == "skipped":
        result_status = "skipped"
    else:
        result_status = "ingested"

    return WebhookIngestResult(
        status=result_status,
        ingested_item_id=str(ingest_res.ingested_item_id),
        queue_status=ingest_res.queue_status,
        priority_score=ingest_res.priority_score,
        skip_reason=ingest_res.skip_reason,
    )


async def cleanup_expired_demo_users_async(
    db: AsyncSession,
    *,
    now: datetime | None = None,
) -> int:
    """Delete expired demo users (`ON DELETE CASCADE` removes all demo child records)."""
    cutoff = now or datetime.now(UTC)
    stmt = (
        delete(User)
        .where(User.is_demo.is_(True), User.expires_at.is_not(None), User.expires_at <= cutoff)
        .returning(User.id)
    )
    deleted_ids = list((await db.scalars(stmt)).all())
    await db.commit()
    return len(deleted_ids)


async def _run_commit_task_runtime(
    owner_email: str,
    repo_name: str,
    commit_sha: str,
    commit_message: str,
) -> dict[str, object]:
    settings = get_settings()
    engine = build_engine(settings.database_url)
    session_factory = build_session_factory(engine)
    llm = build_llm_client(settings)
    embedder = build_embedding_client(settings)
    fetcher = HttpxGitHubCommitFetcher(api_token=settings.github_api_token)
    try:
        async with session_factory() as db:
            res = await ingest_webhook_commit_async(
                db=db,
                llm=llm,
                embedder=embedder,
                fetcher=fetcher,
                owner_email=owner_email,
                repo_name=repo_name,
                commit_sha=commit_sha,
                commit_message=commit_message,
            )
            return res.model_dump()
    finally:
        await engine.dispose()


async def _run_cleanup_demo_runtime() -> dict[str, int]:
    settings = get_settings()
    engine = build_engine(settings.database_url)
    session_factory = build_session_factory(engine)
    try:
        async with session_factory() as db:
            deleted_count = await cleanup_expired_demo_users_async(db)
            return {"deleted_demo_users": deleted_count}
    finally:
        await engine.dispose()


@celery_app.task(
    name="dt_backend.worker.tasks.process_github_commit",
    autoretry_for=(GitHubFetchError, LLMClientError, EmbeddingClientError),
    retry_backoff=True,
    retry_kwargs={"max_retries": 2},
)
def process_github_commit_task(
    owner_email: str,
    repo_name: str,
    commit_sha: str,
    commit_message: str,
) -> dict[str, object]:
    return asyncio.run(
        _run_commit_task_runtime(
            owner_email=owner_email,
            repo_name=repo_name,
            commit_sha=commit_sha,
            commit_message=commit_message,
        )
    )


@celery_app.task(name="dt_backend.worker.tasks.cleanup_expired_demo_users")
def cleanup_expired_demo_users_task() -> dict[str, int]:
    return asyncio.run(_run_cleanup_demo_runtime())


class CeleryWebhookDispatcher:
    """Production dispatcher pushing validated GitHub commit jobs onto Redis via Celery."""

    def enqueue_github_commit(
        self,
        *,
        owner_email: str,
        repo_name: str,
        commit_sha: str,
        commit_message: str,
    ) -> str:
        async_result = process_github_commit_task.delay(
            owner_email,
            repo_name,
            commit_sha,
            commit_message,
        )
        return str(async_result.id)
