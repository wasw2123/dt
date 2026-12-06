"""FastAPI authentication dependency boundary (Bearer API Token + HttpOnly cookie + CSRF check)."""

from datetime import UTC, datetime
from typing import Annotated
from urllib.parse import urlparse

from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from dt_backend.core.config import Settings
from dt_backend.core.database import get_db_session
from dt_backend.core.security import hash_api_token
from dt_backend.models.user import ApiToken, User

SESSION_COOKIE_NAME = "dt_session"
_MUTATING_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
_bearer_scheme = HTTPBearer(auto_error=False)


def _extract_origin(header_value: str | None) -> str | None:
    if not header_value:
        return None
    parsed = urlparse(header_value.strip())
    if parsed.scheme in ("http", "https") and parsed.netloc:
        return f"{parsed.scheme}://{parsed.netloc}".lower()
    return None


def _verify_cookie_csrf_origin(request: Request) -> None:
    """Enforce fail-closed Origin/Referer allowlist on cookie-authenticated mutating requests."""
    if request.method.upper() not in _MUTATING_METHODS:
        return
    settings: Settings = request.app.state.settings
    allowed = {o.lower() for o in settings.parsed_cors_origins()}

    raw_origin = request.headers.get("origin")
    if raw_origin is not None:
        # Reject explicit Origin: null (sandboxed iframe / data: URI CSRF) or untrusted origin
        parsed_origin = _extract_origin(raw_origin)
        if parsed_origin is None or parsed_origin not in allowed:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="허용되지 않은 출처(Origin)에서의 쿠키 기반 변경 요청입니다.",
            )
        return

    # Fail-closed: if Origin is absent, a valid allowlisted Referer origin is strictly required
    referer_origin = _extract_origin(request.headers.get("referer"))
    if referer_origin is None or referer_origin not in allowed:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=(
                "허용되지 않은 출처(Origin/Referer 누락 또는 불일치)의 쿠키 기반 변경 요청입니다."
            ),
        )


async def _resolve_api_token(raw_token: str, db: AsyncSession) -> User | None:
    token_hash = hash_api_token(raw_token)
    stmt = (
        select(ApiToken)
        .options(selectinload(ApiToken.user))
        .where(ApiToken.token_hash == token_hash, ApiToken.revoked_at.is_(None))
    )
    api_token = await db.scalar(stmt)
    if api_token is None:
        return None
    now = datetime.now(UTC)
    if api_token.expires_at is not None and api_token.expires_at <= now:
        return None
    if api_token.user.expires_at is not None and api_token.user.expires_at <= now:
        return None
    api_token.last_used_at = now
    await db.commit()
    return api_token.user


def extract_raw_session_token(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None,
) -> tuple[str | None, bool]:
    """Return `(raw_token, from_cookie)` prioritizing explicit Authorization Bearer header."""
    if credentials is not None and credentials.scheme.lower() == "bearer":
        return credentials.credentials, False
    cookie_token = request.cookies.get(SESSION_COOKIE_NAME)
    if cookie_token and cookie_token.strip():
        return cookie_token.strip(), True
    return None, False


async def get_current_user(
    request: Request,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer_scheme)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> User:
    """Resolve the active User from Bearer header or HttpOnly session cookie.

    Extension seam:
    - Phase 1: Personal API Token (`dt_live_*`) via `Authorization: Bearer`.
    - Phase 2: Owner web login & isolated demo session via `HttpOnly` + `SameSite=Lax` cookie.
    - Future Portfolio SSO: Verify external JWKS JWT and map `(auth_provider, external_sub)`.
    """
    raw_token, from_cookie = extract_raw_session_token(request, credentials)
    if raw_token is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="인증 토큰이 필요합니다.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    if from_cookie:
        _verify_cookie_csrf_origin(request)

    user = await _resolve_api_token(raw_token, db)
    if user is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="유효하지 않거나 만료된 인증 토큰입니다.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return user
