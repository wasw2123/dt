"""FastAPI application factory, CORS, X-Request-ID logging, security headers, and Phase 1-3 APIs."""

import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Annotated

import structlog
from fastapi import Depends, FastAPI, HTTPException, Request, Response, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool
from pydantic import BaseModel
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from dt_backend.api.v1 import auth as auth_router
from dt_backend.api.v1 import ingest as ingest_router
from dt_backend.api.v1 import mastery as mastery_router
from dt_backend.api.v1 import metrics as metrics_router
from dt_backend.api.v1 import queue as queue_router
from dt_backend.api.v1 import sessions as sessions_router
from dt_backend.api.v1 import webhooks as webhooks_router
from dt_backend.core.auth import get_current_user
from dt_backend.core.config import Settings, get_settings
from dt_backend.core.database import build_engine, build_session_factory, get_db_session
from dt_backend.core.logging import REQUEST_ID_HEADER, configure_logging, sanitize_request_id
from dt_backend.graph.state import CitationDocDict, ConceptTargetDict
from dt_backend.graph.workflow import compile_study_graph
from dt_backend.models.user import User
from dt_backend.services.embedding_client import EmbeddingClient, build_embedding_client
from dt_backend.services.github_webhook import GitHubCommitFetcher, HttpxGitHubCommitFetcher
from dt_backend.services.llm_client import LLMClient, build_llm_client
from dt_backend.services.rag_retriever import HybridRagRetriever
from dt_backend.services.rate_limiter import (
    DemoRateLimiter,
    QuotaPeekableRateLimiter,
    RedisSlidingWindowRateLimiter,
    extract_client_ip,
)
from dt_backend.services.session_service import to_psycopg_dsn
from dt_backend.worker.tasks import CeleryWebhookDispatcher, WebhookTaskDispatcher

logger = structlog.get_logger(__name__)


class HealthResponse(BaseModel):
    status: str
    database: str
    redis: str = "ok"
    pgvector: bool
    embedding_model: str


class DemoQuotaInfo(BaseModel):
    hourly_limit: int
    hourly_remaining: int
    daily_limit: int
    daily_remaining: int


class CurrentUserResponse(BaseModel):
    id: str
    email: str | None
    auth_provider: str
    external_sub: str | None
    is_demo: bool
    expires_at: datetime | None = None
    demo_quota: DemoQuotaInfo | None = None


def create_app(
    settings: Settings | None = None,
    *,
    engine: AsyncEngine | None = None,
    llm_client: LLMClient | None = None,
    embedding_client: EmbeddingClient | None = None,
    checkpointer: BaseCheckpointSaver[str] | None = None,
    webhook_dispatcher: WebhookTaskDispatcher | None = None,
    rate_limiter: DemoRateLimiter | None = None,
    github_fetcher: GitHubCommitFetcher | None = None,
) -> FastAPI:
    resolved_settings = settings or get_settings()
    owns_engine = engine is None
    owns_rate_limiter = rate_limiter is None

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        app_engine = engine or build_engine(resolved_settings.database_url)
        session_factory = build_session_factory(app_engine)
        resolved_llm = llm_client or build_llm_client(resolved_settings)
        resolved_embedder = embedding_client or build_embedding_client(resolved_settings)
        resolved_limiter: DemoRateLimiter = rate_limiter or RedisSlidingWindowRateLimiter(
            resolved_settings.redis_url
        )
        # Security: web public commit URL ingestion MUST NEVER attach owner GITHUB_API_TOKEN
        resolved_gh_fetcher: GitHubCommitFetcher = github_fetcher or HttpxGitHubCommitFetcher(
            api_token=""
        )
        rag_retriever = HybridRagRetriever()

        checkpoint_pool: AsyncConnectionPool | None = None
        resolved_checkpointer: BaseCheckpointSaver[str]
        if checkpointer is not None:
            resolved_checkpointer = checkpointer
        else:
            checkpoint_pool = AsyncConnectionPool(
                conninfo=to_psycopg_dsn(resolved_settings.database_url),
                min_size=1,
                max_size=10,
                open=False,
                kwargs={
                    "autocommit": True,
                    "prepare_threshold": 0,
                    "row_factory": dict_row,
                },
            )
            await checkpoint_pool.open()
            pg_saver = AsyncPostgresSaver(checkpoint_pool)
            await pg_saver.setup()
            resolved_checkpointer = pg_saver

        async def doc_fetcher(
            concept: ConceptTargetDict,
            _diff_context: str,
            user_note: str | None,
        ) -> list[CitationDocDict]:
            query = (
                f"{concept['name']} {concept['summary']} "
                f"{concept['code_evidence']} {user_note or ''}"
            ).strip()[:600]
            async with session_factory() as rag_db:
                hits = await rag_retriever.retrieve(
                    rag_db,
                    resolved_embedder,
                    query,
                    domain=concept["domain"],
                    top_k=4,
                )
            return [
                CitationDocDict(
                    chunk_id=str(h.chunk_id),
                    source_name=h.source_name,
                    section_title=h.section_title,
                    source_url=h.source_url,
                    content=h.content,
                )
                for h in hits
            ]

        app.state.settings = resolved_settings
        app.state.engine = app_engine
        app.state.session_factory = session_factory
        app.state.llm_client = resolved_llm
        app.state.embedding_client = resolved_embedder
        app.state.rag_retriever = rag_retriever
        app.state.webhook_dispatcher = webhook_dispatcher or CeleryWebhookDispatcher()
        app.state.rate_limiter = resolved_limiter
        app.state.github_fetcher = resolved_gh_fetcher
        app.state.study_graph = compile_study_graph(
            llm=resolved_llm,
            doc_fetcher=doc_fetcher,
            checkpointer=resolved_checkpointer,
        )
        try:
            yield
        finally:
            if owns_rate_limiter:
                await resolved_limiter.close()
            if checkpoint_pool is not None:
                await checkpoint_pool.close()
            if owns_engine:
                await app_engine.dispose()

    app = FastAPI(
        title="03-deep_teaching API",
        version="0.3.0",
        lifespan=lifespan,
    )
    configure_logging(
        log_format=resolved_settings.log_format,
        log_level=resolved_settings.log_level,
    )

    app.add_middleware(
        CORSMiddleware,
        allow_origins=resolved_settings.parsed_cors_origins(),
        allow_credentials=True,
        allow_methods=["GET", "POST", "DELETE", "OPTIONS"],
        allow_headers=["Authorization", "Content-Type", REQUEST_ID_HEADER],
        expose_headers=[REQUEST_ID_HEADER, "Retry-After"],
    )

    @app.middleware("http")
    async def request_id_logging_and_security_headers(
        request: Request,
        call_next: Callable[[Request], Awaitable[Response]],
    ) -> Response:
        request_id = sanitize_request_id(request.headers.get(REQUEST_ID_HEADER))
        request.state.request_id = request_id
        structlog.contextvars.clear_contextvars()
        structlog.contextvars.bind_contextvars(request_id=request_id)
        started = time.perf_counter()

        try:
            response = await call_next(request)
        except Exception as exc:
            duration_ms = int((time.perf_counter() - started) * 1000)
            logger.error(
                "http_request_unhandled_error",
                method=request.method,
                path=request.url.path,
                duration_ms=duration_ms,
                error_type=type(exc).__name__,
            )
            response = JSONResponse(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                content={
                    "detail": "내부 서버 오류가 발생했습니다.",
                    "request_id": request_id,
                },
            )
        else:
            duration_ms = int((time.perf_counter() - started) * 1000)
            logger.info(
                "http_request_completed",
                method=request.method,
                path=request.url.path,
                status_code=response.status_code,
                duration_ms=duration_ms,
            )
        finally:
            structlog.contextvars.clear_contextvars()

        response.headers[REQUEST_ID_HEADER] = request_id
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
        return response

    @app.get("/health", response_model=HealthResponse)
    async def health(
        request: Request,
        db: Annotated[AsyncSession, Depends(get_db_session)],
    ) -> HealthResponse:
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

        redis_status = "ok"
        limiter = getattr(request.app.state, "rate_limiter", None)
        if isinstance(limiter, RedisSlidingWindowRateLimiter):
            redis_ok = await limiter.ping()
            redis_status = "ok" if redis_ok else "degraded"

        return HealthResponse(
            status="ok",
            database="ok",
            redis=redis_status,
            pgvector=ext == "vector",
            embedding_model=resolved_settings.embedding_model,
        )

    @app.get("/api/v1/me", response_model=CurrentUserResponse)
    async def read_current_user(
        request: Request,
        current_user: Annotated[User, Depends(get_current_user)],
    ) -> CurrentUserResponse:
        demo_quota: DemoQuotaInfo | None = None
        if current_user.is_demo:
            hourly_limit = resolved_settings.demo_rate_limit_per_hour
            daily_limit = resolved_settings.demo_rate_limit_per_day
            limiter = getattr(request.app.state, "rate_limiter", None)
            if isinstance(limiter, QuotaPeekableRateLimiter):
                try:
                    peek = await limiter.peek_llm_quota(
                        user_id=current_user.id,
                        client_ip=extract_client_ip(request),
                        hourly_limit=hourly_limit,
                        daily_limit=daily_limit,
                    )
                    demo_quota = DemoQuotaInfo(
                        hourly_limit=hourly_limit,
                        hourly_remaining=peek.hourly_remaining,
                        daily_limit=daily_limit,
                        daily_remaining=peek.daily_remaining,
                    )
                except Exception:
                    logger.warning("demo_quota_peek_failed")
                    demo_quota = None
            else:
                demo_quota = DemoQuotaInfo(
                    hourly_limit=hourly_limit,
                    hourly_remaining=hourly_limit,
                    daily_limit=daily_limit,
                    daily_remaining=daily_limit,
                )

        return CurrentUserResponse(
            id=str(current_user.id),
            email=current_user.email,
            auth_provider=current_user.auth_provider,
            external_sub=current_user.external_sub,
            is_demo=current_user.is_demo,
            expires_at=current_user.expires_at,
            demo_quota=demo_quota,
        )

    app.include_router(auth_router.router, prefix="/api/v1")
    app.include_router(ingest_router.router, prefix="/api/v1")
    app.include_router(queue_router.router, prefix="/api/v1")
    app.include_router(sessions_router.router, prefix="/api/v1")
    app.include_router(mastery_router.router, prefix="/api/v1")
    app.include_router(metrics_router.router, prefix="/api/v1")
    app.include_router(webhooks_router.router)

    return app


app = create_app()
