"""Curated web-input sample diffs and isolated demo workspace provisioning."""

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from dt_backend.core.security import generate_api_token
from dt_backend.models import (
    ApiToken,
    Concept,
    DocChunk,
    IngestedItem,
    StudySession,
    StudyTurn,
    User,
    UserConceptMastery,
)


class CuratedSampleDiff(BaseModel):
    sample_id: str
    title: str
    domain: str
    description: str
    user_note: str
    repo_name: str
    diff_text: str


CURATED_SAMPLES: tuple[CuratedSampleDiff, ...] = (
    CuratedSampleDiff(
        sample_id="cors-csrf-fastapi",
        title="FastAPI CORS 설정과 쿠키 기반 CSRF 방어 경계",
        domain="http-security",
        description=(
            "CORSMiddleware 허용 출처 설정만으로 단순 HTML form POST CSRF가 막히는지 검증합니다."
        ),
        user_note="CORSMiddleware로 출처를 제한했는데 단순 form POST CSRF도 막히는지 확인",
        repo_name="demo/fastapi-auth-sample",
        diff_text=(
            "diff --git a/app/security.py b/app/security.py\n"
            "--- a/app/security.py\n"
            "+++ b/app/security.py\n"
            "@@ -1,4 +1,16 @@\n"
            "+from fastapi import FastAPI, Response\n"
            "+from fastapi.middleware.cors import CORSMiddleware\n"
            "+\n"
            "+def setup_security(app: FastAPI) -> None:\n"
            "+    app.add_middleware(\n"
            "+        CORSMiddleware,\n"
            '+        allow_origins=["https://app.example.com"],\n'
            "+        allow_credentials=True,\n"
            '+        allow_methods=["GET", "POST"],\n'
            '+        allow_headers=["Content-Type"],\n'
            "+    )\n"
            "+\n"
            "+def issue_cookie(response: Response, sid: str) -> None:\n"
            '+    response.set_cookie("sid", sid, httponly=True, samesite="none", secure=True)\n'
        ),
    ),
    CuratedSampleDiff(
        sample_id="async-blocking-fastapi",
        title="FastAPI async def 내부 동기 HTTP 호출 블로킹",
        domain="python-async",
        description=(
            "비동기 이벤트 루프 안에서 동기 requests.get 호출 시 "
            "워커 전체가 멈추는 위험 패턴을 검증합니다."
        ),
        user_note="async def 라우트 안에서 requests.get을 호출할 때 이벤트 루프 동작 확인",
        repo_name="demo/async-worker-sample",
        diff_text=(
            "diff --git a/app/external.py b/app/external.py\n"
            "--- a/app/external.py\n"
            "+++ b/app/external.py\n"
            "@@ -1,3 +1,12 @@\n"
            "+import requests\n"
            "+from fastapi import APIRouter\n"
            "+\n"
            "+router = APIRouter()\n"
            "+\n"
            '+@router.get("/quote")\n'
            "+async def fetch_quote(symbol: str) -> dict[str, object]:\n"
            '+    resp = requests.get(f"https://api.example.com/quotes/{symbol}", timeout=10)\n'
            "+    resp.raise_for_status()\n"
            "+    return resp.json()\n"
        ),
    ),
    CuratedSampleDiff(
        sample_id="composite-index-sql",
        title="PostgreSQL 복합 인덱스 컬럼 배치 순서와 정렬 최적화",
        domain="db-sql",
        description=(
            "WHERE user_id = ? ORDER BY created_at DESC 쿼리에 대한 "
            "복합 인덱스 선행 컬럼 선택 원리를 검증합니다."
        ),
        user_note="created_at과 user_id 중 어느 컬럼을 복합 인덱스 앞에 둬야 하는지 검증",
        repo_name="demo/orders-sql-sample",
        diff_text=(
            "diff --git a/migrations/004_orders_index.sql b/migrations/004_orders_index.sql\n"
            "--- a/migrations/004_orders_index.sql\n"
            "+++ b/migrations/004_orders_index.sql\n"
            "@@ -0,0 +1,9 @@\n"
            "+-- 사용자별 최신 주문 목록 조회\n"
            "+-- SELECT id, total_amount, created_at FROM orders\n"
            "+-- WHERE user_id = $1 ORDER BY created_at DESC LIMIT 20;\n"
            "+CREATE INDEX ix_orders_created_user\n"
            "+ON orders (created_at DESC, user_id);\n"
        ),
    ),
)

CURATED_SAMPLES_BY_ID: dict[str, CuratedSampleDiff] = {
    s.sample_id: s for s in CURATED_SAMPLES
}


@dataclass(frozen=True)
class DemoProvisionResult:
    user: User
    raw_token: str
    preview_session_id: uuid.UUID | None
    ready_item_ids: list[uuid.UUID]


async def provision_demo_workspace(
    db: AsyncSession,
    *,
    ttl_hours: int = 24,
) -> DemoProvisionResult:
    """Create an isolated temporary demo user with pre-seeded mastery, queue items, and preview."""
    now = datetime.now(UTC)
    demo_user = User(
        id=uuid.uuid4(),
        email=None,
        password_hash=None,
        auth_provider="demo",
        external_sub=None,
        is_demo=True,
        expires_at=now + timedelta(hours=ttl_hours),
    )
    db.add(demo_user)
    await db.flush()

    raw_token, token_prefix, token_hash = generate_api_token()
    db.add(
        ApiToken(
            user_id=demo_user.id,
            name="demo-web-session",
            token_prefix=token_prefix,
            token_hash=token_hash,
            expires_at=demo_user.expires_at,
        )
    )

    # Seed representative mastery states strictly scoped to this isolated demo user
    demo_mastery_presets: dict[str, tuple[str, int, bool, int, str]] = {
        "python-process-memory-isolation": (
            "pass",
            2,
            False,
            30,
            "멀티 워커 간 프로세스 메모리 격리 검증 통과.",
        ),
        "python-asyncio-event-loop": (
            "pass",
            1,
            False,
            14,
            "단일 스레드 이벤트 루프 협력적 멀티태스킹 검증 통과.",
        ),
        "fastapi-async-def-sync-blocking": (
            "partial",
            0,
            True,
            0,
            "[재발 감지] async def 내부 동기 requests.get 블로킹 패턴 감지.",
        ),
        "jwt-refresh-rotation-reuse-detection": (
            "partial",
            0,
            False,
            -2,
            "재사용 감지 시 토큰 계열 전체 폐기 조건 복습 도래.",
        ),
        "db-orm-n-plus-one": (
            "partial",
            0,
            False,
            2,
            "selectinload와 joinedload 실행 쿼리 비교 보완 필요.",
        ),
        "http-cors-vs-csrf-preflight": (
            "fail",
            0,
            False,
            0,
            "CORS가 단순 form POST 요청 도착 자체를 막는다고 오해함.",
        ),
        "db-composite-index-column-order": (
            "partial",
            0,
            False,
            3,
            "등호(=) 필터 열을 선행하고 ORDER BY 열을 후행하는 B-tree 정렬 원리 보완 필요.",
        ),
        "rag-grounding-architecture": (
            "fail",
            0,
            False,
            1,
            "하이브리드 검색(FTS/BM25 + pgvector) RRF 병합과 출처 검증 구조 학습 필요.",
        ),
    }

    concepts = {
        c.slug: c
        for c in (
            await db.scalars(
                select(Concept).where(
                    Concept.owner_user_id.is_(None),
                    Concept.slug.in_(list(demo_mastery_presets.keys())),
                )
            )
        ).all()
    }

    for slug, preset in demo_mastery_presets.items():
        m_status, streak, reg_flag, review_offset_days, note = preset
        c = concepts.get(slug)
        if c is None:
            continue
        verified_ts = (
            now - timedelta(days=5)
            if m_status == "pass"
            else (
                now - timedelta(minutes=10)
                if slug == "db-composite-index-column-order"
                else None
            )
        )
        db.add(
            UserConceptMastery(
                user_id=demo_user.id,
                concept_id=c.id,
                status=m_status,
                pass_streak=streak,
                last_verified_at=verified_ts,
                next_review_at=now + timedelta(days=review_offset_days),
                regression_flagged=reg_flag,
                last_note=note,
            )
        )

    ready_item_ids: list[uuid.UUID] = []

    # Queue Item 1 (pending, priority 100): CORS vs CSRF sample
    cors_concept = concepts.get("http-cors-vs-csrf-preflight")
    if cors_concept is not None:
        s_cors = CURATED_SAMPLES_BY_ID["cors-csrf-fastapi"]
        item1 = IngestedItem(
            id=uuid.uuid4(),
            user_id=demo_user.id,
            source_type="web_input",
            repo_name=s_cors.repo_name,
            commit_message="feat: configure CORS middleware and session cookie",
            user_note=s_cors.user_note,
            sanitized_diff=s_cors.diff_text,
            file_contexts=[],
            masking_report={
                "original_file_count": 1,
                "kept_file_count": 1,
                "masked_secret_count": 0,
            },
            extracted_concepts=[
                {
                    "concept_id": str(cors_concept.id),
                    "slug": cors_concept.slug,
                    "name": cors_concept.name,
                    "domain": cors_concept.domain,
                    "mastery_status": "fail",
                    "regression_detected": False,
                    "code_evidence": "app/security.py L4-L14",
                }
            ],
            queue_status="pending",
            priority_score=100,
        )
        db.add(item1)
        ready_item_ids.append(item1.id)

    # Queue Item 2 (pending, priority 80): Regression anti-pattern sample
    async_concept = concepts.get("fastapi-async-def-sync-blocking")
    if async_concept is not None:
        s_async = CURATED_SAMPLES_BY_ID["async-blocking-fastapi"]
        item2 = IngestedItem(
            id=uuid.uuid4(),
            user_id=demo_user.id,
            source_type="webhook",
            repo_name=s_async.repo_name,
            commit_sha=f"demo{uuid.uuid4().hex[:8]}",
            commit_message="feat: add external quote endpoint",
            user_note=None,
            sanitized_diff=s_async.diff_text,
            file_contexts=[],
            masking_report={
                "original_file_count": 1,
                "kept_file_count": 1,
                "masked_secret_count": 0,
            },
            extracted_concepts=[
                {
                    "concept_id": str(async_concept.id),
                    "slug": async_concept.slug,
                    "name": async_concept.name,
                    "domain": async_concept.domain,
                    "mastery_status": "partial",
                    "regression_detected": True,
                    "code_evidence": "app/external.py L7-L8",
                }
            ],
            queue_status="pending",
            priority_score=80,
        )
        db.add(item2)
        ready_item_ids.append(item2.id)

    # Queue Item 3 (auto-skipped webhook example for Dashboard Block 1 skip counter)
    db.add(
        IngestedItem(
            id=uuid.uuid4(),
            user_id=demo_user.id,
            source_type="webhook",
            repo_name="demo/fastapi-auth-sample",
            commit_sha=f"skip{uuid.uuid4().hex[:8]}",
            commit_message="docs: update README badges",
            sanitized_diff="diff --git a/README.md b/README.md\n+Updated docs",
            queue_status="skipped",
            priority_score=0,
            skip_reason="docs_or_config_only",
        )
    )

    # Pre-generated completed sample session (available even when Rate Limit 429 is reached!)
    preview_session_id: uuid.UUID | None = None
    idx_concept = concepts.get("db-composite-index-column-order")
    if idx_concept is not None:
        s_idx = CURATED_SAMPLES_BY_ID["composite-index-sql"]
        preview_item = IngestedItem(
            id=uuid.uuid4(),
            user_id=demo_user.id,
            source_type="web_input",
            repo_name=s_idx.repo_name,
            commit_message="migration: add orders composite index",
            user_note=s_idx.user_note,
            sanitized_diff=s_idx.diff_text,
            file_contexts=[],
            masking_report={
                "original_file_count": 1,
                "kept_file_count": 1,
                "masked_secret_count": 0,
            },
            extracted_concepts=[
                {
                    "concept_id": str(idx_concept.id),
                    "slug": idx_concept.slug,
                    "name": idx_concept.name,
                    "domain": idx_concept.domain,
                    "mastery_status": "partial",
                    "regression_detected": False,
                    "code_evidence": "migrations/004_orders_index.sql L4-L5",
                }
            ],
            queue_status="completed",
            priority_score=100,
        )
        db.add(preview_item)
        await db.flush()

        sample_doc = await db.scalar(
            select(DocChunk)
            .where(
                DocChunk.domain == "db-sql",
                DocChunk.section_title.ilike("%복합 인덱스%"),
            )
            .order_by(DocChunk.chunk_index.asc())
            .limit(1)
        )
        if sample_doc is None:
            sample_doc = await db.scalar(
                select(DocChunk)
                .where(DocChunk.domain == "db-sql")
                .order_by(DocChunk.section_title.asc(), DocChunk.chunk_index.asc())
                .limit(1)
            )
        citations_json: list[dict[str, object]] = (
            [
                {
                    "chunk_id": str(sample_doc.id),
                    "source_name": sample_doc.source_name,
                    "section_title": sample_doc.section_title,
                    "source_url": sample_doc.source_url,
                }
            ]
            if sample_doc is not None
            else []
        )

        preview_session = StudySession(
            id=uuid.uuid4(),
            user_id=demo_user.id,
            ingested_item_id=preview_item.id,
            langgraph_thread_id=f"demo-preview-{uuid.uuid4().hex}",
            target_concept_ids=[str(idx_concept.id)],
            current_concept_index=1,
            status="completed",
            completed_at=now - timedelta(minutes=10),
        )
        db.add(preview_session)
        await db.flush()
        preview_session_id = preview_session.id

        sample_turns = [
            StudyTurn(
                session_id=preview_session.id,
                concept_id=idx_concept.id,
                turn_index=0,
                turn_type="brief_explain",
                drilldown_level=0,
                content=(
                    "B-tree 복합 인덱스 (A, B)는 먼저 A 값으로 정렬되고, "
                    "동일한 A 값 내부에서만 B 값으로 정렬됩니다. "
                    "WHERE user_id = $1 ORDER BY created_at DESC 쿼리는 "
                    "등호(=) 조건인 user_id를 선행 컬럼으로 두어야 해당 사용자의 "
                    "인덱스 리프 구간만 역순 스캔하며 별도 Sort 연산을 제거할 수 있습니다."
                ),
                citations=citations_json,
            ),
            StudyTurn(
                session_id=preview_session.id,
                concept_id=idx_concept.id,
                turn_index=1,
                turn_type="question",
                drilldown_level=0,
                content=(
                    "현재 마이그레이션의 (created_at DESC, user_id) 인덱스로 "
                    "WHERE user_id = $1 ORDER BY created_at DESC LIMIT 20을 실행할 때 "
                    "발생하는 탐색 비효율을 B-tree 정렬 구조 관점에서 설명하세요."
                ),
            ),
            StudyTurn(
                session_id=preview_session.id,
                concept_id=idx_concept.id,
                turn_index=2,
                turn_type="user_answer",
                drilldown_level=0,
                content=(
                    "created_at이 앞에 있으면 전체 최신 행을 스캔하며 "
                    "user_id를 필터링해야 합니다."
                ),
            ),
            StudyTurn(
                session_id=preview_session.id,
                concept_id=idx_concept.id,
                turn_index=3,
                turn_type="grade_feedback",
                drilldown_level=0,
                content=(
                    "핵심 병목(다른 사용자의 최신 행까지 스캔 후 필터링)은 정확히 짚었으나, "
                    "(user_id, created_at DESC)로 바꿨을 때 단일 사용자 구간 내 "
                    "정렬된 리프 노드를 LIMIT 20만큼만 읽어 Sort를 생략하는 설명이 빠졌습니다."
                ),
                rubric_result={
                    "grade": "partial",
                    "matched_points": ["선행 컬럼 created_at 기준 전체 최신 행 필터링 비효율"],
                    "missing_points": ["(user_id, created_at DESC) 구간 역순 스캔 및 Sort 생략"],
                    "misconceptions": [],
                    "citations_unverified": False,
                },
                citations=citations_json,
            ),
        ]
        db.add_all(sample_turns)

    await db.commit()
    return DemoProvisionResult(
        user=demo_user,
        raw_token=raw_token,
        preview_session_id=preview_session_id,
        ready_item_ids=ready_item_ids,
    )
