"""Web authentication & isolated demo entry endpoints (`/api/v1/auth/*`)."""

import uuid
from datetime import UTC, datetime, timedelta
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from dt_backend.core.auth import (
    SESSION_COOKIE_NAME,
    extract_raw_session_token,
    get_current_user,
)
from dt_backend.core.config import Settings
from dt_backend.core.database import get_db_session
from dt_backend.core.security import (
    generate_api_token,
    hash_api_token,
    verify_password_constant_time,
)
from dt_backend.models import ApiToken, User
from dt_backend.services.demo_samples import provision_demo_workspace
from dt_backend.services.rate_limiter import DemoRateLimiter, extract_client_ip

router = APIRouter(prefix="/auth", tags=["auth"])
_bearer_scheme = HTTPBearer(auto_error=False)
_WEB_SESSION_TTL_SECONDS = 7 * 24 * 3600


class OwnerLoginRequest(BaseModel):
    email: str = Field(min_length=3, max_length=320)
    password: str = Field(min_length=1, max_length=256)


class TokenLoginRequest(BaseModel):
    api_token: str = Field(min_length=10, max_length=256)


class AuthSessionResponse(BaseModel):
    user_id: uuid.UUID
    email: str | None
    auth_provider: str
    is_demo: bool
    expires_at: datetime | None
    preview_session_id: uuid.UUID | None = None
    ready_item_ids: list[uuid.UUID] = Field(default_factory=list)


class LogoutResponse(BaseModel):
    status: str


def _set_session_cookie(
    response: Response,
    *,
    raw_token: str,
    settings: Settings,
    max_age_seconds: int,
) -> None:
    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=raw_token,
        httponly=True,
        samesite="lax",
        secure=settings.cookie_secure,
        path="/",
        max_age=max_age_seconds,
    )


@router.post("/demo", response_model=AuthSessionResponse, status_code=status.HTTP_201_CREATED)
async def create_demo_session(
    request: Request,
    response: Response,
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> AuthSessionResponse:
    """Create a temporary isolated demo user, seed sample state, and issue HttpOnly cookie."""
    settings: Settings = request.app.state.settings
    limiter: DemoRateLimiter = request.app.state.rate_limiter
    client_ip = extract_client_ip(request)

    decision = await limiter.check_and_consume_demo_create(client_ip=client_ip, hourly_limit=10)
    if not decision.allowed:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="단시간 내 데모 세션 생성 한도를 초과했습니다. 잠시 후 다시 시도하세요.",
            headers={"Retry-After": str(max(1, decision.retry_after_seconds))},
        )

    provisioned = await provision_demo_workspace(db, ttl_hours=settings.demo_session_ttl_hours)
    _set_session_cookie(
        response,
        raw_token=provisioned.raw_token,
        settings=settings,
        max_age_seconds=settings.demo_session_ttl_hours * 3600,
    )
    return AuthSessionResponse(
        user_id=provisioned.user.id,
        email=provisioned.user.email,
        auth_provider=provisioned.user.auth_provider,
        is_demo=True,
        expires_at=provisioned.user.expires_at,
        preview_session_id=provisioned.preview_session_id,
        ready_item_ids=provisioned.ready_item_ids,
    )


@router.post("/login", response_model=AuthSessionResponse)
async def owner_password_login(
    payload: OwnerLoginRequest,
    request: Request,
    response: Response,
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> AuthSessionResponse:
    """Authenticate local owner via Argon2id password with brute-force IP rate limit."""
    settings: Settings = request.app.state.settings
    limiter: DemoRateLimiter = request.app.state.rate_limiter
    decision = await limiter.check_and_consume_auth_attempt(
        client_ip=extract_client_ip(request),
        limit=settings.auth_rate_limit_per_15m,
    )
    if not decision.allowed:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="단시간 내 로그인 시도 한도를 초과했습니다. 잠시 후 다시 시도하세요.",
            headers={"Retry-After": str(max(1, decision.retry_after_seconds))},
        )

    user = await db.scalar(
        select(User).where(User.email == payload.email.strip(), User.is_demo.is_(False))
    )
    password_ok = verify_password_constant_time(
        payload.password,
        user.password_hash if user is not None else None,
    )
    if user is None or not password_ok:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="이메일 또는 비밀번호가 올바르지 않습니다.",
        )

    now = datetime.now(UTC)
    raw_token, token_prefix, token_hash = generate_api_token()
    db.add(
        ApiToken(
            user_id=user.id,
            name="owner-web-session",
            token_prefix=token_prefix,
            token_hash=token_hash,
            expires_at=now + timedelta(seconds=_WEB_SESSION_TTL_SECONDS),
        )
    )
    await db.commit()

    _set_session_cookie(
        response,
        raw_token=raw_token,
        settings=settings,
        max_age_seconds=_WEB_SESSION_TTL_SECONDS,
    )
    return AuthSessionResponse(
        user_id=user.id,
        email=user.email,
        auth_provider=user.auth_provider,
        is_demo=False,
        expires_at=user.expires_at,
    )


@router.post("/token-login", response_model=AuthSessionResponse)
async def owner_token_login(
    payload: TokenLoginRequest,
    request: Request,
    response: Response,
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> AuthSessionResponse:
    """Exchange a valid Personal API Token (`dt_live_*`) for an HttpOnly web session cookie."""
    settings: Settings = request.app.state.settings
    limiter: DemoRateLimiter = request.app.state.rate_limiter
    decision = await limiter.check_and_consume_auth_attempt(
        client_ip=extract_client_ip(request),
        limit=settings.auth_rate_limit_per_15m,
    )
    if not decision.allowed:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="단시간 내 로그인 시도 한도를 초과했습니다. 잠시 후 다시 시도하세요.",
            headers={"Retry-After": str(max(1, decision.retry_after_seconds))},
        )

    token_hash = hash_api_token(payload.api_token.strip())
    api_token = await db.scalar(
        select(ApiToken)
        .options(selectinload(ApiToken.user))
        .where(ApiToken.token_hash == token_hash, ApiToken.revoked_at.is_(None))
    )
    now = datetime.now(UTC)
    if (
        api_token is None
        or api_token.user.is_demo
        or (api_token.expires_at is not None and api_token.expires_at <= now)
        or (api_token.user.expires_at is not None and api_token.user.expires_at <= now)
    ):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="유효하지 않거나 폐기된 Personal API Token입니다.",
        )

    # Issue a separate web session token so web logout never revokes the user's CLI token
    web_raw_token, web_prefix, web_hash = generate_api_token()
    db.add(
        ApiToken(
            user_id=api_token.user.id,
            name="owner-web-from-token",
            token_prefix=web_prefix,
            token_hash=web_hash,
            expires_at=now + timedelta(seconds=_WEB_SESSION_TTL_SECONDS),
        )
    )
    api_token.last_used_at = now
    await db.commit()

    _set_session_cookie(
        response,
        raw_token=web_raw_token,
        settings=settings,
        max_age_seconds=_WEB_SESSION_TTL_SECONDS,
    )
    return AuthSessionResponse(
        user_id=api_token.user.id,
        email=api_token.user.email,
        auth_provider=api_token.user.auth_provider,
        is_demo=False,
        expires_at=api_token.user.expires_at,
    )


@router.post("/logout", response_model=LogoutResponse)
async def logout_session(
    request: Request,
    response: Response,
    current_user: Annotated[User, Depends(get_current_user)],
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer_scheme)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> LogoutResponse:
    """Revoke the active web session token in DB and clear the HttpOnly session cookie."""
    raw_token, _ = extract_raw_session_token(request, credentials)
    if raw_token:
        tok = await db.scalar(
            select(ApiToken).where(
                ApiToken.user_id == current_user.id,
                ApiToken.token_hash == hash_api_token(raw_token),
                ApiToken.revoked_at.is_(None),
            )
        )
        if tok is not None:
            tok.revoked_at = datetime.now(UTC)
            await db.commit()

    response.delete_cookie(key=SESSION_COOKIE_NAME, path="/")
    return LogoutResponse(status="logged_out")
