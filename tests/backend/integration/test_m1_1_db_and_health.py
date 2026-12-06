"""Integration tests for M1.1: Alembic round-trip, /health, auth seam, constraints, pgvector/FTS."""

import os
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError

from dt_backend.core.config import Settings
from dt_backend.core.database import build_engine, build_session_factory
from dt_backend.core.security import generate_api_token
from dt_backend.main import create_app
from dt_backend.models import ApiToken, Concept, DocChunk, IngestedItem, User, UserConceptMastery

ROOT_DIR = Path(__file__).resolve().parents[3]
BACKEND_DIR = ROOT_DIR / "backend"


def _run_alembic(*args: str, database_url: str) -> None:
    env = dict(os.environ, ALEMBIC_DATABASE_URL=database_url)
    proc = subprocess.run(
        ["uv", "run", "alembic", *args],
        cwd=BACKEND_DIR,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"alembic {args} failed:\n{proc.stdout}\n{proc.stderr}"


@pytest.fixture(scope="module")
def migrated_test_db_url() -> str:
    settings = Settings()
    db_url = settings.test_database_url
    _run_alembic("downgrade", "base", database_url=db_url)
    _run_alembic("upgrade", "head", database_url=db_url)
    return db_url


@pytest.mark.integration
async def test_health_and_api_token_auth_boundary(migrated_test_db_url: str) -> None:
    settings = Settings(database_url=migrated_test_db_url)
    engine = build_engine(migrated_test_db_url)
    session_factory = build_session_factory(engine)
    app = create_app(settings=settings, engine=engine)

    raw_token, prefix, token_hash = generate_api_token()
    revoked_raw, revoked_prefix, revoked_hash = generate_api_token()
    expired_raw, expired_prefix, expired_hash = generate_api_token()
    expired_tok_raw, expired_tok_prefix, expired_tok_hash = generate_api_token()

    async with session_factory() as db:
        await db.execute(text("TRUNCATE TABLE users RESTART IDENTITY CASCADE"))
        user = User(email="owner@example.com", auth_provider="local", external_sub="sso-sub-1")
        expired_user = User(
            email=None,
            auth_provider="demo",
            is_demo=True,
            expires_at=datetime.now(UTC) - timedelta(minutes=1),
        )
        db.add_all([user, expired_user])
        await db.flush()
        db.add(
            ApiToken(
                user_id=user.id,
                name="mac-cli",
                token_prefix=prefix,
                token_hash=token_hash,
            )
        )
        db.add(
            ApiToken(
                user_id=user.id,
                name="revoked-cli",
                token_prefix=revoked_prefix,
                token_hash=revoked_hash,
                revoked_at=datetime.now(UTC),
            )
        )
        db.add(
            ApiToken(
                user_id=user.id,
                name="expired-web-session",
                token_prefix=expired_tok_prefix,
                token_hash=expired_tok_hash,
                expires_at=datetime.now(UTC) - timedelta(minutes=1),
            )
        )
        db.add(
            ApiToken(
                user_id=expired_user.id,
                name="expired-demo",
                token_prefix=expired_prefix,
                token_hash=expired_hash,
            )
        )
        await db.commit()

    try:
        async with app.router.lifespan_context(app):
            transport = ASGITransport(app=app)
            async with AsyncClient(transport=transport, base_url="http://test") as client:
                health_res = await client.get("/health")
                assert health_res.status_code == 200
                assert health_res.headers["X-Content-Type-Options"] == "nosniff"
                assert health_res.headers["X-Frame-Options"] == "DENY"
                assert health_res.headers["Referrer-Policy"] == "strict-origin-when-cross-origin"
                assert len(health_res.headers["X-Request-ID"]) == 32
                assert health_res.json() == {
                    "status": "ok",
                    "database": "ok",
                    "redis": "ok",
                    "pgvector": True,
                    "embedding_model": settings.embedding_model,
                }

                assert (await client.get("/api/v1/me")).status_code == 401
                assert (
                    await client.get(
                        "/api/v1/me", headers={"Authorization": f"Bearer {revoked_raw}"}
                    )
                ).status_code == 401
                assert (
                    await client.get(
                        "/api/v1/me", headers={"Authorization": f"Bearer {expired_raw}"}
                    )
                ).status_code == 401
                assert (
                    await client.get(
                        "/api/v1/me", headers={"Authorization": f"Bearer {expired_tok_raw}"}
                    )
                ).status_code == 401

                me_res = await client.get(
                    "/api/v1/me", headers={"Authorization": f"Bearer {raw_token}"}
                )
                assert me_res.status_code == 200
                body = me_res.json()
                assert body["email"] == "owner@example.com"
                assert body["auth_provider"] == "local"
                assert body["external_sub"] == "sso-sub-1"

        # Verify side effect in DB: valid token's last_used_at was persisted, revoked stayed None
        async with session_factory() as db:
            active_tok = await db.scalar(select(ApiToken).where(ApiToken.token_hash == token_hash))
            revoked_tok = await db.scalar(
                select(ApiToken).where(ApiToken.token_hash == revoked_hash)
            )
            expired_tok = await db.scalar(
                select(ApiToken).where(ApiToken.token_hash == expired_tok_hash)
            )
            assert active_tok is not None and active_tok.last_used_at is not None
            assert revoked_tok is not None and revoked_tok.last_used_at is None
            assert expired_tok is not None and expired_tok.last_used_at is None
    finally:
        await engine.dispose()


@pytest.mark.integration
async def test_schema_constraints_fts_and_pgvector_roundtrip(migrated_test_db_url: str) -> None:
    engine = build_engine(migrated_test_db_url)
    session_factory = build_session_factory(engine)

    try:
        async with session_factory() as db:
            await db.execute(
                text("TRUNCATE TABLE doc_chunks, concepts, users RESTART IDENTITY CASCADE")
            )
            user = User(email="schema-check@example.com")
            db.add(user)
            await db.flush()

            # 1) Partial unique constraint on commit_sha: duplicates rejected, NULLs allowed twice.
            db.add(
                IngestedItem(
                    user_id=user.id,
                    source_type="cli_commit",
                    repo_name="wasw2123/03-deep_teaching",
                    commit_sha="abc1234",
                    sanitized_diff="+print('a')",
                )
            )
            await db.flush()

            with pytest.raises(IntegrityError):
                async with db.begin_nested():
                    db.add(
                        IngestedItem(
                            user_id=user.id,
                            source_type="webhook",
                            repo_name="wasw2123/03-deep_teaching",
                            commit_sha="abc1234",
                            sanitized_diff="+print('a')",
                        )
                    )
                    await db.flush()

            db.add(
                IngestedItem(
                    user_id=user.id,
                    source_type="cli_code",
                    sanitized_diff="+def f(): pass",
                )
            )
            db.add(
                IngestedItem(
                    user_id=user.id,
                    source_type="cli_code",
                    sanitized_diff="+def g(): pass",
                )
            )
            await db.flush()

            # 2) Concept + UserConceptMastery unique constraint & status check.
            concept = Concept(
                slug="db-composite-index-order",
                domain="db-sql",
                name="복합 인덱스 컬럼 순서",
                summary="동등 조건 컬럼을 앞에, 범위·정렬 컬럼을 뒤에 둔다.",
                is_seed=True,
                embedding=[0.01] * 1024,
            )
            db.add(concept)
            await db.flush()

            db.add(UserConceptMastery(user_id=user.id, concept_id=concept.id, status="fail"))
            await db.flush()

            # Invalid mastery status must be rejected by DB CHECK constraint
            other_concept = Concept(
                slug="db-explain-plan-check",
                domain="db-sql",
                name="실행 계획 검증",
                summary="EXPLAIN ANALYZE 검증",
                is_seed=False,
            )
            db.add(other_concept)
            await db.flush()
            with pytest.raises(IntegrityError):
                async with db.begin_nested():
                    db.add(
                        UserConceptMastery(
                            user_id=user.id,
                            concept_id=other_concept.id,
                            status="mastered",
                        )
                    )
                    await db.flush()

            # 3) DocChunk generated search_tsv + pgvector cosine distance query.
            v_target = [1.0] + [0.0] * 1023
            v_other = [0.0, 1.0] + [0.0] * 1022
            db.add_all(
                [
                    DocChunk(
                        source_name="PostgreSQL 16 Docs",
                        domain="db-sql",
                        section_title="Multicolumn Indexes",
                        source_url="https://www.postgresql.org/docs/16/indexes-multicolumn.html",
                        chunk_index=0,
                        content="EXPLAIN ANALYZE confirms Index Scan on composite B-tree.",
                        embedding=v_target,
                    ),
                    DocChunk(
                        source_name="MDN Web Docs",
                        domain="http-security",
                        section_title="CORS Preflight",
                        source_url="https://developer.mozilla.org/en-US/docs/Glossary/Preflight_request",
                        chunk_index=0,
                        content="Simple POST form requests bypass OPTIONS preflight.",
                        embedding=v_other,
                    ),
                ]
            )
            await db.commit()

            # Verify FTS generated tsvector matches exact SQL keyword.
            fts_match = await db.scalar(
                select(DocChunk.section_title).where(
                    text("search_tsv @@ plainto_tsquery('simple', 'EXPLAIN ANALYZE')")
                )
            )
            assert fts_match == "Multicolumn Indexes"

            # Verify pgvector cosine distance ranks matching vector first.
            vec_top = await db.scalar(
                select(DocChunk.section_title)
                .order_by(DocChunk.embedding.cosine_distance(v_target))
                .limit(1)
            )
            assert vec_top == "Multicolumn Indexes"
    finally:
        await engine.dispose()
