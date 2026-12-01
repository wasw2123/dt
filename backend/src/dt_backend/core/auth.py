"""FastAPI authentication dependency boundary (Personal API Token -> future JWT/SSO)."""

from datetime import UTC, datetime
from typing import Annotated

from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from dt_backend.core.database import get_db_session
from dt_backend.core.security import hash_api_token
from dt_backend.models.user import ApiToken, User

_bearer_scheme = HTTPBearer(auto_error=False)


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
    if api_token.user.expires_at is not None and api_token.user.expires_at <= now:
        return None
    api_token.last_used_at = now
    await db.commit()
    return api_token.user


async def get_current_user(
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer_scheme)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> User:
    """Resolve the active User from credentials.

    Extension seam:
    - Phase 1: Personal API Token (`dt_live_*`) lookup via `api_tokens`.
    - Phase 2: Web session JWT / isolated demo session resolution.
    - Future Portfolio SSO: Verify external JWKS JWT and map `(auth_provider, external_sub)`.
    """
    if credentials is None or credentials.scheme.lower() != "bearer":
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="인증 토큰이 필요합니다.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    user = await _resolve_api_token(credentials.credentials, db)
    if user is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="유효하지 않거나 폐기된 인증 토큰입니다.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return user
