"""GitHub Webhook endpoint (`POST /webhooks/github`) with HMAC-SHA256 & Celery queuing."""

import json
from typing import Annotated, Literal

import structlog
from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response, status
from pydantic import BaseModel, Field, ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from dt_backend.core.config import Settings
from dt_backend.core.database import get_db_session
from dt_backend.models import IngestedItem, User
from dt_backend.services.github_webhook import (
    MAX_WEBHOOK_BODY_BYTES,
    GitHubPushPayload,
    GitHubWebhookValidationError,
    extract_push_commits,
    verify_github_signature,
)
from dt_backend.worker.tasks import WebhookTaskDispatcher

logger = structlog.get_logger(__name__)
router = APIRouter(prefix="/webhooks", tags=["webhooks"])


class GitHubWebhookResponse(BaseModel):
    status: Literal["pong", "accepted", "ignored"]
    event: str
    delivery_id: str | None = None
    queued_task_ids: list[str] = Field(default_factory=list)
    queued_commit_shas: list[str] = Field(default_factory=list)
    duplicate_commit_shas: list[str] = Field(default_factory=list)


async def _read_bounded_body(request: Request, *, max_bytes: int) -> bytes:
    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > max_bytes:
            raise HTTPException(
                status_code=status.HTTP_413_CONTENT_TOO_LARGE,
                detail="Webhook 요청 본문 크기가 허용 상한(1MB)을 초과했습니다.",
            )
        chunks.append(chunk)
    return b"".join(chunks)


@router.post("/github", response_model=GitHubWebhookResponse)
async def receive_github_webhook(
    request: Request,
    response: Response,
    db: Annotated[AsyncSession, Depends(get_db_session)],
    x_hub_signature_256: Annotated[str | None, Header(alias="X-Hub-Signature-256")] = None,
    x_github_event: Annotated[str | None, Header(alias="X-GitHub-Event")] = None,
    x_github_delivery: Annotated[str | None, Header(alias="X-GitHub-Delivery")] = None,
) -> GitHubWebhookResponse:
    settings: Settings = request.app.state.settings
    dispatcher: WebhookTaskDispatcher = request.app.state.webhook_dispatcher

    # 1. Bound raw payload size BEFORE hashing or parsing (DoS defense)
    raw_body = await _read_bounded_body(request, max_bytes=MAX_WEBHOOK_BODY_BYTES)

    # 2. Fail-closed secret & constant-time HMAC-SHA256 verification BEFORE JSON parsing (PRD 5.4)
    if not settings.github_webhook_secret.strip():
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="GitHub Webhook 시크릿이 설정되지 않았습니다.",
        )

    if not verify_github_signature(
        raw_body,
        x_hub_signature_256,
        settings.github_webhook_secret,
    ):
        logger.warning(
            "github_webhook_invalid_signature",
            delivery_id=x_github_delivery,
            github_event=x_github_event,
        )
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Webhook 서명 검증에 실패했습니다.",
        )

    event_name = (x_github_event or "").strip().lower()
    if event_name == "ping":
        response.status_code = status.HTTP_200_OK
        return GitHubWebhookResponse(
            status="pong",
            event="ping",
            delivery_id=x_github_delivery,
        )

    if event_name != "push":
        response.status_code = status.HTTP_200_OK
        return GitHubWebhookResponse(
            status="ignored",
            event=event_name or "unknown",
            delivery_id=x_github_delivery,
        )

    # 3. Parse and strictly validate GitHub push payload (blocks SSRF repo/SHA injection)
    try:
        raw_json = json.loads(raw_body.decode("utf-8"))
        push_payload = GitHubPushPayload.model_validate(raw_json)
        commits = extract_push_commits(push_payload)
    except (
        UnicodeDecodeError,
        json.JSONDecodeError,
        ValidationError,
        GitHubWebhookValidationError,
    ) as exc:
        logger.warning(
            "github_webhook_invalid_payload",
            delivery_id=x_github_delivery,
            error_type=exc.__class__.__name__,
        )
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="유효하지 않은 GitHub push 페이로드입니다.",
        ) from exc

    owner_email = settings.github_webhook_owner_email
    existing_shas: set[str] = set()
    if commits:
        owner = await db.scalar(
            select(User).where(User.email == owner_email, User.is_demo.is_(False))
        )
        if owner is not None:
            candidate_shas = [c.commit_sha for c in commits]
            existing_rows = (
                await db.scalars(
                    select(IngestedItem.commit_sha).where(
                        IngestedItem.user_id == owner.id,
                        IngestedItem.repo_name == commits[0].repo_name,
                        IngestedItem.commit_sha.in_(candidate_shas),
                    )
                )
            ).all()
            existing_shas = {sha for sha in existing_rows if sha is not None}

    queued_task_ids: list[str] = []
    queued_commit_shas: list[str] = []
    duplicate_commit_shas: list[str] = []

    for commit in commits:
        if commit.commit_sha in existing_shas:
            duplicate_commit_shas.append(commit.commit_sha)
            continue
        try:
            task_id = dispatcher.enqueue_github_commit(
                owner_email=owner_email,
                repo_name=commit.repo_name,
                commit_sha=commit.commit_sha,
                commit_message=commit.commit_message,
            )
        except Exception as exc:
            logger.error(
                "github_webhook_enqueue_failed",
                error=exc.__class__.__name__,
                repo=commit.repo_name,
                sha=commit.commit_sha,
            )
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="비동기 분석 큐(Redis/Celery)에 작업을 등록할 수 없습니다.",
            ) from exc
        queued_task_ids.append(task_id)
        queued_commit_shas.append(commit.commit_sha)

    response.status_code = status.HTTP_202_ACCEPTED
    return GitHubWebhookResponse(
        status="accepted",
        event="push",
        delivery_id=x_github_delivery,
        queued_task_ids=queued_task_ids,
        queued_commit_shas=queued_commit_shas,
        duplicate_commit_shas=duplicate_commit_shas,
    )
