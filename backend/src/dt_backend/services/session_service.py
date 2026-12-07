"""StudySessionService orchestrating LangGraph sessions, row locks, turns, and mastery updates."""

import uuid
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Literal

from langgraph.graph.state import CompiledStateGraph
from langgraph.types import Command
from pydantic import BaseModel
from sqlalchemy import func, or_, select
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from dt_backend.core.prompt_guard import ANTI_INJECTION_SYSTEM_CLAUSE, build_fenced_user_prompt
from dt_backend.graph.nodes import (
    _STYLE_RULES,
    InlineChunkUUIDStreamFilter,
    _docs_to_citation_dicts,
    _format_docs_for_prompt,
    strip_inline_chunk_uuids,
)
from dt_backend.graph.state import (
    CitationDocDict,
    CitationRef,
    ConceptOutcomeDict,
    ConceptTargetDict,
    MasteryStatusLiteral,
    StudyState,
    TokenUsageDict,
    TurnEventDict,
    TurnTypeLiteral,
)
from dt_backend.graph.streaming import emit_stream_event, is_stream_active
from dt_backend.models import (
    Concept,
    IngestedItem,
    StudySession,
    StudyTurn,
    User,
    UserConceptMastery,
)
from dt_backend.services.context_scoper import (
    MAX_DIFF_CONTEXT_CHARS,
    build_concept_scoped_context,
    build_fair_diff_context,
)
from dt_backend.services.embedding_client import EmbeddingClient
from dt_backend.services.llm_client import LLMClient, LLMResponse
from dt_backend.services.mastery_service import apply_mastery_outcome
from dt_backend.services.rag_retriever import HybridRagRetriever
from dt_shared.sanitizer import mask_secrets_in_text

StudyCompiledGraph = CompiledStateGraph[StudyState, None, StudyState, StudyState]

MAX_SESSION_CONCEPTS = 3

_FOLLOWUP_ASK_SYSTEM = (
    "당신은 백엔드·AI 엔지니어의 코드 학습을 돕는 기술 튜터입니다.\n"
    "사용자가 학습 세션 도중 던진 자유 후속 질문(`/ask`)에 대해, 현재 코드 맥락과 "
    "제공된 공식 문서 근거를 바탕으로 정확하고 간결하게(4~8문장) 답변하세요.\n"
    "중요: 현재 진행 중인 진단/확인 질문(`pending_question`)의 정답을 통째로 대신 스포일러하지 "
    "말고, 사용자가 질문한 원리·비교·예외 조건에 직접 답하세요.\n"
    + _STYLE_RULES
    + "\n"
    + ANTI_INJECTION_SYSTEM_CLAUSE
)

_TRADEOFF_EXTRA_SYSTEM = (
    "당신은 시니어 백엔드·AI 아키텍트 튜터입니다 (실무 트레이드오프 보충 — tradeoff_extra).\n"
    "사용자가 해당 개념을 이해했으므로, 한 단계 깊은 실무 관점의 트레이드오프·운영 한계·"
    "대안 선택 기준·흔한 프로덕션 장애 패턴을 현재 코드 맥락 및 공식 문서 근거와 연결해 "
    "4~7문장으로 밀도 있게 정리하세요.\n"
    + _STYLE_RULES
    + "\n"
    + ANTI_INJECTION_SYSTEM_CLAUSE
)


class SessionNotFoundError(ValueError):
    """Raised when a session or ingested item does not exist or belongs to another user."""


class SessionConflictError(ValueError):
    """Raised on lock contention, completed sessions, or items with no study concepts."""


class SessionConceptSummary(BaseModel):
    concept_id: uuid.UUID
    slug: str
    domain: str
    name: str
    current_status: MasteryStatusLiteral
    code_evidence: str = ""


class StudyTurnResponse(BaseModel):
    id: uuid.UUID
    concept_id: uuid.UUID
    turn_index: int
    turn_type: TurnTypeLiteral
    drilldown_level: int
    content: str
    rubric_result: dict[str, object] | None
    citations: list[CitationRef]
    token_usage: dict[str, object] | None
    created_at: datetime


class SessionStateResponse(BaseModel):
    session_id: uuid.UUID
    ingested_item_id: uuid.UUID
    status: Literal["active", "completed", "abandoned"]
    resumed: bool
    current_concept_index: int
    total_concepts: int
    target_concepts: list[SessionConceptSummary]
    current_question: str | None
    new_turns: list[StudyTurnResponse]
    turns: list[StudyTurnResponse]
    started_at: datetime
    completed_at: datetime | None


def to_psycopg_dsn(sqlalchemy_url: str) -> str:
    """Convert SQLAlchemy asyncpg/psycopg URL to a standard libpq DSN for psycopg3."""
    if sqlalchemy_url.startswith("postgresql+asyncpg://"):
        return "postgresql://" + sqlalchemy_url.removeprefix("postgresql+asyncpg://")
    if sqlalchemy_url.startswith("postgresql+psycopg://"):
        return "postgresql://" + sqlalchemy_url.removeprefix("postgresql+psycopg://")
    return sqlalchemy_url


def _is_lock_not_available(exc: DBAPIError) -> bool:
    orig = exc.orig
    if orig is None:
        return False
    sqlstate = getattr(orig, "sqlstate", None) or getattr(orig, "pgcode", None)
    if sqlstate == "55P03":
        return True
    orig_name = type(orig).__name__
    return "LockNotAvailable" in orig_name or "could not obtain lock" in str(orig).lower()


def _concept_visible_clause(user_id: uuid.UUID) -> ColumnElement[bool]:
    return or_(Concept.owner_user_id.is_(None), Concept.owner_user_id == user_id)


def _normalize_mastery_status(raw: str | None) -> MasteryStatusLiteral:
    if raw in ("unknown", "fail", "partial", "pass"):
        return raw  # type: ignore[return-value]
    return "unknown"


def _build_diff_context(item: IngestedItem) -> str:
    return build_fair_diff_context(
        item.sanitized_diff or "",
        item.file_contexts or [],
        max_chars=MAX_DIFF_CONTEXT_CHARS,
    )


def _turn_to_response(turn: StudyTurn) -> StudyTurnResponse:
    citations = [CitationRef.model_validate(c) for c in (turn.citations or [])]
    return StudyTurnResponse(
        id=turn.id,
        concept_id=turn.concept_id,
        turn_index=turn.turn_index,
        turn_type=turn.turn_type,  # type: ignore[arg-type]
        drilldown_level=turn.drilldown_level,
        content=turn.content,
        rubric_result=turn.rubric_result,
        citations=citations,
        token_usage=turn.token_usage,
        created_at=turn.created_at,
    )


def _latest_question_from_turns(
    turns: list[StudyTurn],
    session_status: str,
) -> str | None:
    if session_status != "active":
        return None
    for turn in reversed(turns):
        if turn.turn_type == "question":
            return turn.content
    return None


class StudySessionService:
    """Manages StudySession lifecycle, row-level concurrency, turns, and mastery updates."""

    async def start_or_resume_session(
        self,
        db: AsyncSession,
        graph: StudyCompiledGraph,
        user: User,
        ingested_item_id: uuid.UUID,
    ) -> SessionStateResponse:
        # 1. Lock the parent IngestedItem (waiting FOR UPDATE so concurrent session-start
        #    requests cleanly serialize and the 2nd call idempotently resumes the active session)
        item = await db.scalar(
            select(IngestedItem)
            .where(
                IngestedItem.id == ingested_item_id,
                IngestedItem.user_id == user.id,
            )
            .with_for_update()
        )

        if item is None:
            raise SessionNotFoundError("해당 학습 항목을 찾을 수 없습니다.")

        # 2. Resume active session if one already exists
        existing_active = await db.scalar(
            select(StudySession)
            .where(
                StudySession.user_id == user.id,
                StudySession.ingested_item_id == item.id,
                StudySession.status == "active",
            )
            .order_by(StudySession.started_at.desc())
            .limit(1)
        )
        if existing_active is not None:
            return await self._build_response(
                db,
                existing_active,
                user.id,
                resumed=True,
                new_turn_ids=set(),
            )

        if item.queue_status == "completed":
            raise SessionConflictError("이미 완료된 학습 항목입니다.")
        if item.queue_status == "skipped" or not item.extracted_concepts:
            raise SessionConflictError("학습 대상 개념이 없는 항목입니다.")

        # 3. Resolve target concepts (max 3), their prerequisites, and user's current mastery
        targets = await self._load_concept_targets(db, user.id, item)
        if not targets:
            raise SessionConflictError("유효한 학습 대상 개념을 찾을 수 없습니다.")

        # 4. Create StudySession row and invoke LangGraph up to the first interrupt()
        session = StudySession(
            id=uuid.uuid4(),
            user_id=user.id,
            ingested_item_id=item.id,
            langgraph_thread_id=f"dt-session-{uuid.uuid4().hex}",
            target_concept_ids=[t["concept_id"] for t in targets],
            current_concept_index=0,
            status="active",
        )
        db.add(session)
        item.queue_status = "in_progress"
        await db.flush()

        initial_state: StudyState = {
            "session_id": str(session.id),
            "user_id": str(user.id),
            "ingested_item_id": str(item.id),
            "user_note": item.user_note,
            "diff_context": _build_diff_context(item),
            "target_concepts": targets,
            "concept_idx": 0,
            "drilldown_level": 0,
            "retrieved_docs": [],
            "current_question": None,
            "last_user_answer": None,
            "reveal_requested": False,
            "last_rubric": None,
            "pending_turns": [],
            "completed_concept_outcomes": [],
            "completed": False,
        }

        result = await graph.ainvoke(
            initial_state,
            config={"configurable": {"thread_id": session.langgraph_thread_id}},
        )

        new_turns = await self._persist_pending_turns(
            db,
            session.id,
            start_index=0,
            events=result.get("pending_turns") or [],
        )
        new_turn_ids = {t.id for t in new_turns}
        await db.commit()
        await db.refresh(session)

        return await self._build_response(
            db,
            session,
            user.id,
            resumed=False,
            new_turn_ids=new_turn_ids,
        )

    async def get_session(
        self,
        db: AsyncSession,
        user: User,
        session_id: uuid.UUID,
    ) -> SessionStateResponse:
        session = await db.scalar(
            select(StudySession).where(
                StudySession.id == session_id,
                StudySession.user_id == user.id,
            )
        )
        if session is None:
            raise SessionNotFoundError("해당 학습 세션을 찾을 수 없습니다.")
        return await self._build_response(
            db,
            session,
            user.id,
            resumed=True,
            new_turn_ids=set(),
        )

    async def submit_answer(
        self,
        db: AsyncSession,
        graph: StudyCompiledGraph,
        user: User,
        session_id: uuid.UUID,
        answer_text: str,
    ) -> SessionStateResponse:
        sanitized_answer, _ = mask_secrets_in_text(answer_text)
        return await self._resume_session(
            db=db,
            graph=graph,
            user=user,
            session_id=session_id,
            action="answer",
            answer_text=sanitized_answer,
        )

    async def request_reveal(
        self,
        db: AsyncSession,
        graph: StudyCompiledGraph,
        user: User,
        session_id: uuid.UUID,
    ) -> SessionStateResponse:
        return await self._resume_session(
            db=db,
            graph=graph,
            user=user,
            session_id=session_id,
            action="reveal",
            answer_text=None,
        )

    async def abandon_session(
        self,
        db: AsyncSession,
        user: User,
        session_id: uuid.UUID,
    ) -> SessionStateResponse:
        """Abandon an active session and revert its parent queue item back to pending."""
        try:
            session = await db.scalar(
                select(StudySession)
                .where(
                    StudySession.id == session_id,
                    StudySession.user_id == user.id,
                )
                .with_for_update(nowait=True)
            )
        except DBAPIError as exc:
            if _is_lock_not_available(exc):
                raise SessionConflictError(
                    "이미 처리 중인 요청이 있습니다. 잠시 후 다시 시도하세요."
                ) from exc
            raise

        if session is None:
            raise SessionNotFoundError("해당 학습 세션을 찾을 수 없습니다.")
        if session.status != "active":
            raise SessionConflictError("진행 중인 학습 세션만 중단할 수 있습니다.")

        now = datetime.now(UTC)
        session.status = "abandoned"
        session.completed_at = now

        parent_item = await db.scalar(
            select(IngestedItem).where(
                IngestedItem.id == session.ingested_item_id,
                IngestedItem.user_id == user.id,
            )
        )
        if parent_item is not None and parent_item.queue_status == "in_progress":
            parent_item.queue_status = "pending"

        await db.commit()
        await db.refresh(session)
        return await self._build_response(
            db,
            session,
            user.id,
            resumed=False,
            new_turn_ids=set(),
        )

    async def ask_followup(
        self,
        db: AsyncSession,
        *,
        llm: LLMClient,
        retriever: HybridRagRetriever,
        embedder: EmbeddingClient,
        user: User,
        session_id: uuid.UUID,
        question_text: str,
        concept_id: uuid.UUID | None = None,
    ) -> SessionStateResponse:
        """Answer a free-form /ask question without grading or mutating mastery/drilldown."""
        session = await self._lock_session_for_side_turn(db, user.id, session_id)
        target_concept, code_evidence, diff_context, existing_turns = (
            await self._resolve_side_turn_context(
                db,
                session=session,
                user_id=user.id,
                requested_concept_id=concept_id,
                prefer_passed_concept=False,
            )
        )

        sanitized_question, _ = mask_secrets_in_text(question_text.strip())
        await emit_stream_event(
            "stage",
            {"stage": "followup_qa", "message": "공식 문서 검색 및 자유 질문 답변 생성 중..."},
        )
        rag_query = (
            f"{target_concept.name} {sanitized_question} {code_evidence}"
        ).strip()[:600]
        docs = await self._retrieve_side_docs(
            db,
            retriever=retriever,
            embedder=embedder,
            query=rag_query,
            domain=target_concept.domain,
        )
        pending_question = _latest_question_from_turns(existing_turns, session.status) or ""
        prompt = build_fenced_user_prompt(
            f"[현재 학습 개념]\n{target_concept.name} ({target_concept.slug}): "
            f"{target_concept.summary}\n\n"
            f"[공식 문서 근거]\n{_format_docs_for_prompt(docs)}\n\n"
            "아래 `user_followup_question`에 정확한 기술 용어와 코드 맥락으로 답변하세요.",
            {
                "user_followup_question": sanitized_question,
                "pending_question": pending_question,
                "code_evidence": code_evidence,
                "diff_context": diff_context,
            },
        )
        resp = await self._stream_or_complete_side_turn(
            llm=llm,
            turn_type="followup_qa",
            concept_id=str(target_concept.id),
            system_prompt=_FOLLOWUP_ASK_SYSTEM,
            user_prompt=prompt,
            tier="light",
            temperature=0.2,
            max_tokens=1200,
            docs=docs,
        )

        next_turn_index = (existing_turns[-1].turn_index + 1) if existing_turns else 0
        drilldown_level = existing_turns[-1].drilldown_level if existing_turns else 0
        event: TurnEventDict = {
            "concept_id": str(target_concept.id),
            "turn_type": "followup_qa",
            "drilldown_level": drilldown_level,
            "content": strip_inline_chunk_uuids(resp.content, docs),
            "rubric_result": {"question": sanitized_question},
            "citations": _docs_to_citation_dicts(docs),
            "token_usage": TokenUsageDict(
                model=resp.model,
                prompt_tokens=resp.prompt_tokens,
                completion_tokens=resp.completion_tokens,
                call_count=resp.call_count,
                latency_ms=resp.latency_ms,
            ),
        }
        created = await self._persist_pending_turns(
            db,
            session.id,
            start_index=next_turn_index,
            events=[event],
        )
        await db.commit()
        await db.refresh(session)
        return await self._build_response(
            db,
            session,
            user.id,
            resumed=False,
            new_turn_ids={t.id for t in created},
        )

    async def generate_tradeoff_extra(
        self,
        db: AsyncSession,
        *,
        llm: LLMClient,
        retriever: HybridRagRetriever,
        embedder: EmbeddingClient,
        user: User,
        session_id: uuid.UUID,
        concept_id: uuid.UUID | None = None,
    ) -> SessionStateResponse:
        """Generate an on-demand tradeoff_extra turn (idempotent per session + concept)."""
        session = await self._lock_session_for_side_turn(db, user.id, session_id)
        target_concept, code_evidence, diff_context, existing_turns = (
            await self._resolve_side_turn_context(
                db,
                session=session,
                user_id=user.id,
                requested_concept_id=concept_id,
                prefer_passed_concept=True,
            )
        )

        # Idempotent: avoid redundant LLM calls if tradeoff_extra already exists for this concept
        for turn in existing_turns:
            if turn.turn_type == "tradeoff_extra" and turn.concept_id == target_concept.id:
                return await self._build_response(
                    db,
                    session,
                    user.id,
                    resumed=True,
                    new_turn_ids=set(),
                )

        await emit_stream_event(
            "stage",
            {"stage": "tradeoff_extra", "message": "실무 트레이드오프·운영 한계 보충 생성 중..."},
        )
        rag_query = (
            f"{target_concept.name} 트레이드오프 한계 운영 대안 {code_evidence}"
        ).strip()[:600]
        docs = await self._retrieve_side_docs(
            db,
            retriever=retriever,
            embedder=embedder,
            query=rag_query,
            domain=target_concept.domain,
        )
        prompt = build_fenced_user_prompt(
            f"[목표 개념]\n{target_concept.name} ({target_concept.slug}): "
            f"{target_concept.summary}\n\n"
            f"[공식 문서 근거]\n{_format_docs_for_prompt(docs)}\n\n"
            "현재 코드 맥락을 기준으로 프로덕션 환경의 트레이드오프, 운영 한계, "
            "대안 선택 기준을 정리하세요.",
            {
                "code_evidence": code_evidence,
                "diff_context": diff_context,
            },
        )
        resp = await self._stream_or_complete_side_turn(
            llm=llm,
            turn_type="tradeoff_extra",
            concept_id=str(target_concept.id),
            system_prompt=_TRADEOFF_EXTRA_SYSTEM,
            user_prompt=prompt,
            tier="strong",
            temperature=0.2,
            max_tokens=1600,
            docs=docs,
        )

        next_turn_index = (existing_turns[-1].turn_index + 1) if existing_turns else 0
        event: TurnEventDict = {
            "concept_id": str(target_concept.id),
            "turn_type": "tradeoff_extra",
            "drilldown_level": 0,
            "content": strip_inline_chunk_uuids(resp.content, docs),
            "rubric_result": None,
            "citations": _docs_to_citation_dicts(docs),
            "token_usage": TokenUsageDict(
                model=resp.model,
                prompt_tokens=resp.prompt_tokens,
                completion_tokens=resp.completion_tokens,
                call_count=resp.call_count,
                latency_ms=resp.latency_ms,
            ),
        }
        created = await self._persist_pending_turns(
            db,
            session.id,
            start_index=next_turn_index,
            events=[event],
        )
        await db.commit()
        await db.refresh(session)
        return await self._build_response(
            db,
            session,
            user.id,
            resumed=False,
            new_turn_ids={t.id for t in created},
        )

    async def _lock_session_for_side_turn(
        self,
        db: AsyncSession,
        user_id: uuid.UUID,
        session_id: uuid.UUID,
    ) -> StudySession:
        try:
            session = await db.scalar(
                select(StudySession)
                .where(
                    StudySession.id == session_id,
                    StudySession.user_id == user_id,
                )
                .with_for_update(nowait=True)
            )
        except DBAPIError as exc:
            if _is_lock_not_available(exc):
                raise SessionConflictError(
                    "이미 처리 중인 요청이 있습니다. 잠시 후 다시 시도하세요."
                ) from exc
            raise

        if session is None:
            raise SessionNotFoundError("해당 학습 세션을 찾을 수 없습니다.")
        if session.status == "abandoned":
            raise SessionConflictError("중단된 학습 세션에서는 요청할 수 없습니다.")
        return session

    async def _resolve_side_turn_context(
        self,
        db: AsyncSession,
        *,
        session: StudySession,
        user_id: uuid.UUID,
        requested_concept_id: uuid.UUID | None,
        prefer_passed_concept: bool,
    ) -> tuple[Concept, str, str, list[StudyTurn]]:
        existing_turns = list(
            (
                await db.scalars(
                    select(StudyTurn)
                    .where(StudyTurn.session_id == session.id)
                    .order_by(StudyTurn.turn_index.asc())
                )
            ).all()
        )
        target_ids = [uuid.UUID(raw_id) for raw_id in (session.target_concept_ids or [])]
        if not target_ids:
            raise SessionConflictError("세션에 연결된 학습 개념이 없습니다.")

        chosen_cid: uuid.UUID
        if requested_concept_id is not None:
            if requested_concept_id not in target_ids:
                raise SessionNotFoundError("해당 세션에 속하지 않는 개념입니다.")
            chosen_cid = requested_concept_id
        elif prefer_passed_concept:
            passed_cid: uuid.UUID | None = None
            for turn in reversed(existing_turns):
                if (
                    turn.turn_type == "grade_feedback"
                    and isinstance(turn.rubric_result, dict)
                    and turn.rubric_result.get("grade") == "pass"
                    and turn.concept_id in target_ids
                ):
                    passed_cid = turn.concept_id
                    break
            fallback_idx = min(session.current_concept_index, len(target_ids) - 1)
            chosen_cid = passed_cid or target_ids[fallback_idx]
        else:
            idx = min(session.current_concept_index, len(target_ids) - 1)
            chosen_cid = target_ids[idx]

        concept = await db.scalar(
            select(Concept).where(
                Concept.id == chosen_cid,
                _concept_visible_clause(user_id),
            )
        )
        if concept is None:
            raise SessionNotFoundError("해당 학습 개념을 찾을 수 없습니다.")

        parent_item = await db.scalar(
            select(IngestedItem).where(
                IngestedItem.id == session.ingested_item_id,
                IngestedItem.user_id == user_id,
            )
        )
        code_evidence = ""
        diff_context = ""
        if parent_item is not None:
            for entry in parent_item.extracted_concepts or []:
                if entry.get("concept_id") == str(concept.id):
                    code_evidence = str(entry.get("code_evidence") or "")
                    break
            diff_context = build_concept_scoped_context(
                parent_item.sanitized_diff or "",
                parent_item.file_contexts or [],
                concept_name=concept.name,
                concept_slug=concept.slug,
                concept_summary=concept.summary,
                code_evidence=code_evidence,
            ) or _build_diff_context(parent_item)

        return concept, code_evidence, diff_context, existing_turns

    async def _retrieve_side_docs(
        self,
        db: AsyncSession,
        *,
        retriever: HybridRagRetriever,
        embedder: EmbeddingClient,
        query: str,
        domain: str,
    ) -> list[CitationDocDict]:
        hits = await retriever.retrieve(db, embedder, query, domain=domain, top_k=4)
        if not hits:
            hits = await retriever.retrieve(db, embedder, query, domain=None, top_k=4)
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

    async def _stream_or_complete_side_turn(
        self,
        *,
        llm: LLMClient,
        turn_type: str,
        concept_id: str,
        system_prompt: str,
        user_prompt: str,
        tier: Literal["light", "strong"],
        temperature: float,
        max_tokens: int,
        docs: Sequence[CitationDocDict] = (),
    ) -> LLMResponse:
        if not is_stream_active():
            return await llm.complete(
                system_prompt,
                user_prompt,
                tier=tier,
                temperature=temperature,
                max_tokens=max_tokens,
            )

        uuid_filter = InlineChunkUUIDStreamFilter(docs)

        async def _on_delta(chunk: str) -> None:
            visible = uuid_filter.feed(chunk)
            if visible:
                await emit_stream_event(
                    "delta",
                    {
                        "turn_type": turn_type,
                        "concept_id": concept_id,
                        "chunk": visible,
                    },
                )

        resp = await llm.stream_complete(
            system_prompt,
            user_prompt,
            tier=tier,
            temperature=temperature,
            max_tokens=max_tokens,
            on_delta=_on_delta,
        )
        trailing = uuid_filter.flush()
        if trailing:
            await emit_stream_event(
                "delta",
                {
                    "turn_type": turn_type,
                    "concept_id": concept_id,
                    "chunk": trailing,
                },
            )
        return resp

    async def _resume_session(
        self,
        *,
        db: AsyncSession,
        graph: StudyCompiledGraph,
        user: User,
        session_id: uuid.UUID,
        action: Literal["answer", "reveal"],
        answer_text: str | None,
    ) -> SessionStateResponse:
        # Lock session row with NOWAIT to block concurrent double-submissions (PRD 5.3)
        try:
            session = await db.scalar(
                select(StudySession)
                .where(
                    StudySession.id == session_id,
                    StudySession.user_id == user.id,
                )
                .with_for_update(nowait=True)
            )
        except DBAPIError as exc:
            if _is_lock_not_available(exc):
                raise SessionConflictError(
                    "이미 처리 중인 답변 요청이 있습니다. 잠시 후 다시 시도하세요."
                ) from exc
            raise

        if session is None:
            raise SessionNotFoundError("해당 학습 세션을 찾을 수 없습니다.")
        if session.status != "active":
            raise SessionConflictError("이미 종료된 학습 세션입니다.")

        max_idx = await db.scalar(
            select(func.coalesce(func.max(StudyTurn.turn_index), -1)).where(
                StudyTurn.session_id == session.id
            )
        )
        next_turn_index = int(max_idx) + 1
        prev_completed_count = session.current_concept_index

        thread_config = {"configurable": {"thread_id": session.langgraph_thread_id}}
        snapshot = await graph.aget_state(thread_config)

        if snapshot.interrupts:
            result = await graph.ainvoke(
                Command(resume={"action": action, "answer": answer_text}),
                config=thread_config,
            )
        else:
            # Recover cleanly if a previous attempt failed mid-turn (e.g. LLM 502 in grade_answer)
            interrupted_snap = None
            async for hist in graph.aget_state_history(thread_config):
                if hist.interrupts:
                    interrupted_snap = hist
                    break
            if interrupted_snap is None:
                raise SessionConflictError("복구 가능한 중단 체크포인트를 찾을 수 없습니다.")

            restored: dict[str, object] = dict(interrupted_snap.values)
            concepts = interrupted_snap.values["target_concepts"]
            concept = concepts[interrupted_snap.values["concept_idx"]]
            if action == "reveal":
                restored.update(
                    {
                        "reveal_requested": True,
                        "last_user_answer": None,
                        "pending_turns": [],
                    }
                )
            else:
                cleaned_ans = (answer_text or "").strip()
                user_event: TurnEventDict = {
                    "concept_id": concept["concept_id"],
                    "turn_type": "user_answer",
                    "drilldown_level": interrupted_snap.values["drilldown_level"],
                    "content": cleaned_ans,
                    "rubric_result": None,
                    "citations": [],
                    "token_usage": None,
                }
                restored.update(
                    {
                        "reveal_requested": False,
                        "last_user_answer": cleaned_ans,
                        "pending_turns": [user_event],
                    }
                )
            await graph.aupdate_state(thread_config, restored, as_node="wait_user_input")
            result = await graph.ainvoke(None, config=thread_config)

        new_turns = await self._persist_pending_turns(
            db,
            session.id,
            start_index=next_turn_index,
            events=result.get("pending_turns") or [],
        )

        now = datetime.now(UTC)
        outcomes: list[ConceptOutcomeDict] = result.get("completed_concept_outcomes") or []
        new_outcomes = outcomes[prev_completed_count:]
        for outcome in new_outcomes:
            await self._upsert_mastery_outcome(db, user.id, outcome, now=now)

        session.current_concept_index = len(outcomes)
        if result.get("completed"):
            session.status = "completed"
            session.completed_at = now
            parent_item = await db.scalar(
                select(IngestedItem).where(
                    IngestedItem.id == session.ingested_item_id,
                    IngestedItem.user_id == user.id,
                )
            )
            if parent_item is not None:
                parent_item.queue_status = "completed"

        new_turn_ids = {t.id for t in new_turns}
        await db.commit()
        await db.refresh(session)

        return await self._build_response(
            db,
            session,
            user.id,
            resumed=False,
            new_turn_ids=new_turn_ids,
        )

    async def _load_concept_targets(
        self,
        db: AsyncSession,
        user_id: uuid.UUID,
        item: IngestedItem,
    ) -> list[ConceptTargetDict]:
        ordered_entries = (item.extracted_concepts or [])[:MAX_SESSION_CONCEPTS]
        concept_ids: list[uuid.UUID] = []
        evidence_by_cid: dict[uuid.UUID, str] = {}
        for entry in ordered_entries:
            raw_cid = entry.get("concept_id")
            if not isinstance(raw_cid, str):
                continue
            try:
                cid = uuid.UUID(raw_cid)
            except ValueError:
                continue
            if cid not in evidence_by_cid:
                concept_ids.append(cid)
                evidence_by_cid[cid] = str(entry.get("code_evidence") or "")

        if not concept_ids:
            return []

        concept_rows = {
            c.id: c
            for c in (
                await db.scalars(
                    select(Concept).where(
                        Concept.id.in_(concept_ids),
                        _concept_visible_clause(user_id),
                    )
                )
            ).all()
        }
        mastery_rows = {
            m.concept_id: m
            for m in (
                await db.scalars(
                    select(UserConceptMastery).where(
                        UserConceptMastery.user_id == user_id,
                        UserConceptMastery.concept_id.in_(concept_ids),
                    )
                )
            ).all()
        }

        prereq_slugs: set[str] = set()
        for c in concept_rows.values():
            prereq_slugs.update(c.prerequisites or [])
        prereq_by_slug: dict[str, Concept] = {}
        if prereq_slugs:
            prereq_rows = (
                await db.scalars(
                    select(Concept)
                    .where(
                        Concept.slug.in_(prereq_slugs),
                        _concept_visible_clause(user_id),
                    )
                    .order_by(Concept.owner_user_id.is_not(None).asc())
                )
            ).all()
            for p in prereq_rows:
                prereq_by_slug.setdefault(p.slug, p)

        targets: list[ConceptTargetDict] = []
        for cid in concept_ids:
            c = concept_rows.get(cid)
            if c is None:
                continue
            m = mastery_rows.get(cid)
            prereq_summaries = [
                f"{prereq_by_slug[slug].name}: {prereq_by_slug[slug].summary}"
                for slug in (c.prerequisites or [])
                if slug in prereq_by_slug
            ]
            evidence = evidence_by_cid.get(cid, "")
            target_entry: ConceptTargetDict = {
                "concept_id": str(c.id),
                "slug": c.slug,
                "domain": c.domain,
                "name": c.name,
                "summary": c.summary,
                "prerequisites": list(c.prerequisites or []),
                "prerequisite_summaries": prereq_summaries,
                "initial_status": _normalize_mastery_status(m.status if m else None),
                "code_evidence": evidence,
            }
            scoped_ctx = build_concept_scoped_context(
                item.sanitized_diff or "",
                item.file_contexts or [],
                concept_name=c.name,
                concept_slug=c.slug,
                concept_summary=c.summary,
                code_evidence=evidence,
            )
            if scoped_ctx:
                target_entry["scoped_diff_context"] = scoped_ctx
            targets.append(target_entry)
        return targets

    async def _persist_pending_turns(
        self,
        db: AsyncSession,
        session_id: uuid.UUID,
        *,
        start_index: int,
        events: list[TurnEventDict],
    ) -> list[StudyTurn]:
        created: list[StudyTurn] = []
        for offset, ev in enumerate(events):
            turn = StudyTurn(
                id=uuid.uuid4(),
                session_id=session_id,
                concept_id=uuid.UUID(ev["concept_id"]),
                turn_index=start_index + offset,
                turn_type=ev["turn_type"],
                drilldown_level=int(ev["drilldown_level"]),
                content=ev["content"],
                rubric_result=ev["rubric_result"],
                citations=ev["citations"],
                token_usage=dict(ev["token_usage"]) if ev["token_usage"] is not None else None,
            )
            db.add(turn)
            created.append(turn)
        if created:
            await db.flush()
            for turn in created:
                await db.refresh(turn)
        return created

    async def _upsert_mastery_outcome(
        self,
        db: AsyncSession,
        user_id: uuid.UUID,
        outcome: ConceptOutcomeDict,
        *,
        now: datetime,
    ) -> None:
        cid = uuid.UUID(outcome["concept_id"])
        mastery = await db.scalar(
            select(UserConceptMastery).where(
                UserConceptMastery.user_id == user_id,
                UserConceptMastery.concept_id == cid,
            )
        )
        if mastery is None:
            mastery = UserConceptMastery(
                id=uuid.uuid4(),
                user_id=user_id,
                concept_id=cid,
                status="unknown",
                pass_streak=0,
                regression_flagged=False,
            )
            db.add(mastery)
        apply_mastery_outcome(
            mastery,
            final_grade=outcome["final_grade"],
            last_note=outcome["last_note"],
            now=now,
        )

    async def _build_response(
        self,
        db: AsyncSession,
        session: StudySession,
        user_id: uuid.UUID,
        *,
        resumed: bool,
        new_turn_ids: set[uuid.UUID],
    ) -> SessionStateResponse:
        all_turns = list(
            (
                await db.scalars(
                    select(StudyTurn)
                    .where(StudyTurn.session_id == session.id)
                    .order_by(StudyTurn.turn_index.asc())
                )
            ).all()
        )
        target_uuids = [uuid.UUID(raw_id) for raw_id in (session.target_concept_ids or [])]
        concepts_by_id: dict[uuid.UUID, Concept] = {}
        masteries_by_id: dict[uuid.UUID, UserConceptMastery] = {}
        if target_uuids:
            concepts_by_id = {
                c.id: c
                for c in (
                    await db.scalars(
                        select(Concept).where(
                            Concept.id.in_(target_uuids),
                            _concept_visible_clause(user_id),
                        )
                    )
                ).all()
            }
            masteries_by_id = {
                m.concept_id: m
                for m in (
                    await db.scalars(
                        select(UserConceptMastery).where(
                            UserConceptMastery.user_id == user_id,
                            UserConceptMastery.concept_id.in_(target_uuids),
                        )
                    )
                ).all()
            }

        parent_item = await db.scalar(
            select(IngestedItem).where(
                IngestedItem.id == session.ingested_item_id,
                IngestedItem.user_id == user_id,
            )
        )
        evidence_by_cid: dict[uuid.UUID, str] = {}
        if parent_item is not None:
            for entry in parent_item.extracted_concepts or []:
                raw_cid = entry.get("concept_id")
                if isinstance(raw_cid, str):
                    try:
                        evidence_by_cid[uuid.UUID(raw_cid)] = str(entry.get("code_evidence") or "")
                    except ValueError:
                        continue

        target_summaries = [
            SessionConceptSummary(
                concept_id=cid,
                slug=concepts_by_id[cid].slug,
                domain=concepts_by_id[cid].domain,
                name=concepts_by_id[cid].name,
                current_status=_normalize_mastery_status(
                    masteries_by_id[cid].status if cid in masteries_by_id else None
                ),
                code_evidence=evidence_by_cid.get(cid, ""),
            )
            for cid in target_uuids
            if cid in concepts_by_id
        ]

        return SessionStateResponse(
            session_id=session.id,
            ingested_item_id=session.ingested_item_id,
            status=session.status,  # type: ignore[arg-type]
            resumed=resumed,
            current_concept_index=session.current_concept_index,
            total_concepts=len(target_summaries),
            target_concepts=target_summaries,
            current_question=_latest_question_from_turns(all_turns, session.status),
            new_turns=[_turn_to_response(t) for t in all_turns if t.id in new_turn_ids],
            turns=[_turn_to_response(t) for t in all_turns],
            started_at=session.started_at,
            completed_at=session.completed_at,
        )
