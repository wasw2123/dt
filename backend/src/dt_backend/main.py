"""FastAPI application factory, security headers middleware, and Phase 1 endpoints."""

from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Annotated

from fastapi import Depends, FastAPI, HTTPException, Request, Response, status
from pydantic import BaseModel
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from dt_backend.api.v1 import ingest as ingest_router
from dt_backend.api.v1 import queue as queue_router
from dt_backend.core.auth import get_current_user
from dt_backend.core.config import Settings, get_settings
from dt_backend.core.database import build_engine, build_session_factory, get_db_session
from dt_backend.models.user import User
from dt_backend.services.embedding_client import EmbeddingClient, build_embedding_client
from dt_backend.services.llm_client import LLMClient, build_llm_client


class HealthResponse(BaseModel):
    status: str
    database: str
    pgvector: bool
    embedding_model: str


class CurrentUserResponse(BaseModel):
    id: str
    email: str | None
    auth_provider: str
    external_sub: str | None
    is_demo: bool


def create_app(
    settings: Settings | None = None,
    *,
    engine: AsyncEngine | None = None,
    llm_client: LLMClient | None = None,
    embedding_client: EmbeddingClient | None = None,
) -> FastAPI:
    resolved_settings = settings or get_settings()
    owns_engine = engine is None

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        app_engine = engine or build_engine(resolved_settings.database_url)
        app.state.settings = resolved_settings
        app.state.engine = app_engine
        app.state.session_factory = build_session_factory(app_engine)
        app.state.llm_client = llm_client or build_llm_client(resolved_settings)
        app.state.embedding_client = embedding_client or build_embedding_client(resolved_settings)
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

    @app.middleware("http")
    async def add_security_headers(
        request: Request,
        call_next: Callable[[Request], Awaitable[Response]],
    ) -> Response:
        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        return response

    @app.get("/health", response_model=HealthResponse)
    async def health(db: Annotated[AsyncSession, Depends(get_db_session)]) -> HealthResponse:
        try:
            await db.execute(text("SELECT 1"))
            ext = await db.scalar(
                text("SELECT extname FROM pg_extension WHERE extname = 'vector'")
            )
        except SQLAlchemyError as exc:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="데이터베이스 연결을 확인할 수 없습니다.",
            ) from exc

        return HealthResponse(
            status="ok",
            database="ok",
            pgvector=ext == "vector",
            embedding_model=resolved_settings.embedding_model,
        )

    @app.get("/api/v1/me", response_model=CurrentUserResponse)
    async def read_current_user(
        current_user: Annotated[User, Depends(get_current_user)],
    ) -> CurrentUserResponse:
        return CurrentUserResponse(
            id=str(current_user.id),
            email=current_user.email,
            auth_provider=current_user.auth_provider,
            external_sub=current_user.external_sub,
            is_demo=current_user.is_demo,
        )

    app.include_router(ingest_router.router, prefix="/api/v1")
    app.include_router(queue_router.router, prefix="/api/v1")

    return app


app = create_app()
