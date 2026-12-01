"""FastAPI application factory and Phase 1 base endpoints."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Annotated

from fastapi import Depends, FastAPI, HTTPException, status
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from dt_backend.core.auth import get_current_user
from dt_backend.core.config import Settings, get_settings
from dt_backend.core.database import build_engine, build_session_factory, get_db_session
from dt_backend.models.user import User


def create_app(
    settings: Settings | None = None,
    *,
    engine: AsyncEngine | None = None,
) -> FastAPI:
    resolved_settings = settings or get_settings()
    owns_engine = engine is None

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        app_engine = engine or build_engine(resolved_settings.database_url)
        app.state.settings = resolved_settings
        app.state.engine = app_engine
        app.state.session_factory = build_session_factory(app_engine)
        try:
            yield
        finally:
            if owns_engine:
                await app_engine.dispose()

    app = FastAPI(
        title="03-deep_teaching API",
        version="0.1.0",
        lifespan=lifespan,
    )

    @app.get("/health")
    async def health(db: Annotated[AsyncSession, Depends(get_db_session)]) -> dict:
        try:
            await db.execute(text("SELECT 1"))
            ext = await db.scalar(
                text("SELECT extname FROM pg_extension WHERE extname = 'vector'")
            )
        except SQLAlchemyError as exc:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=f"데이터베이스 연결 실패: {exc.__class__.__name__}",
            ) from exc

        return {
            "status": "ok",
            "database": "ok",
            "pgvector": ext == "vector",
            "embedding_model": resolved_settings.embedding_model,
        }

    @app.get("/api/v1/me")
    async def read_current_user(
        current_user: Annotated[User, Depends(get_current_user)],
    ) -> dict:
        return {
            "id": str(current_user.id),
            "email": current_user.email,
            "auth_provider": current_user.auth_provider,
            "external_sub": current_user.external_sub,
            "is_demo": current_user.is_demo,
        }

    return app


app = create_app()
