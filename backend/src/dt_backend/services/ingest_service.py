"""Ingestion service: 2nd-layer masking, idempotency, caching, concept normalization, and queue."""

import hashlib
import re
import uuid
from datetime import UTC, datetime
from pathlib import PurePosixPath
from typing import Literal

from sqlalchemy import or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from dt_backend.models import Concept, IngestedItem, User, UserConceptMastery
from dt_backend.services.concept_extractor import (
    ConceptExtractorService,
    NormalizedConcept,
    RankedConceptSelection,
    compute_priority_and_queue_decision,
)
from dt_backend.services.embedding_client import EmbeddingClient
from dt_backend.services.llm_client import LLMClient
from dt_shared.diff_parser import parse_unified_diff
from dt_shared.sanitizer import (
    SanitizePolicy,
    detect_truncated_files_in_diff,
    is_excluded_path,
    mask_secrets_in_text,
    sanitize_code_text,
    sanitize_diff,
)
from dt_shared.schemas import (
    DEFAULT_MAX_DIFF_LINES,
    MAX_DIFF_CHARS,
    SERVER_MAX_DIFF_LINES,
    CodeIngestRequest,
    CommitIngestRequest,
    ExtractedConceptBrief,
    FileContextSnippet,
    IngestResponse,
    MaskingReport,
)


class IngestValidationError(ValueError):
    """Raised when an ingest request contains no analyzable code after masking/filtering."""


_SUFFIX_LANGUAGE_MAP: dict[str, str] = {
    ".py": "python",
    ".ts": "typescript",
    ".tsx": "typescript",
    ".js": "javascript",
    ".jsx": "javascript",
    ".sql": "sql",
    ".go": "go",
    ".rs": "rust",
    ".java": "java",
    ".kt": "kotlin",
    ".sh": "bash",
    ".yml": "yaml",
    ".yaml": "yaml",
    ".json": "json",
    ".toml": "toml",
}


_UNIFIED_DIFF_HEADER_RE = re.compile(r"^diff --git a/.+ b/.+$", re.MULTILINE)
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")


def _sanitize_label_text(raw: str | None, *, max_len: int = 200) -> str | None:
    if not raw:
        return None
    cleaned = _CONTROL_CHARS_RE.sub("", raw)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if not cleaned:
        return None
    masked, _ = mask_secrets_in_text(cleaned)
    return masked[:max_len]


def _infer_snippet_language(file_path: str) -> str:
    p = PurePosixPath(file_path.replace("\\", "/"))
    if p.name.lower() == "dockerfile":
        return "dockerfile"
    return _SUFFIX_LANGUAGE_MAP.get(p.suffix.lower(), "text")


def _compute_analysis_cache_key(sanitized_text: str, user_note: str | None) -> str:
    payload = f"{sanitized_text}\n--note--\n{(user_note or '').strip()}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _sanitize_file_contexts(
    contexts: list[FileContextSnippet],
) -> tuple[list[FileContextSnippet], int]:
    cleaned: list[FileContextSnippet] = []
    extra_masked = 0
    for ctx in contexts:
        if is_excluded_path(ctx.file_path):
            continue
        masked_content, count = mask_secrets_in_text(ctx.content)
        extra_masked += count
        cleaned.append(ctx.model_copy(update={"content": masked_content}))
    return cleaned, extra_masked


def _serialize_selected_concepts(
    selections: list[RankedConceptSelection],
) -> list[dict[str, object]]:
    return [
        {
            "concept_id": str(sel.concept.concept_id),
            "slug": sel.concept.slug,
            "name": sel.concept.name,
            "domain": sel.concept.domain,
            "mastery_status": sel.mastery_status,
            "regression_detected": sel.regression_detected,
            "regression_risk": sel.concept.regression_risk,
            "risk_reason": sel.concept.risk_reason,
            "code_evidence": sel.concept.code_evidence,
            "concept_score": sel.concept_score,
        }
        for sel in selections
    ]


def _to_ingest_response(item: IngestedItem, *, already_ingested: bool) -> IngestResponse:
    briefs = [
        ExtractedConceptBrief(
            concept_id=uuid.UUID(entry["concept_id"]),
            slug=entry["slug"],
            name=entry["name"],
            domain=entry["domain"],
            mastery_status=entry.get("mastery_status", "unknown"),
            regression_detected=bool(entry.get("regression_detected", False)),
        )
        for entry in (item.extracted_concepts or [])
    ]
    report = MaskingReport.model_validate(item.masking_report or {})
    return IngestResponse(
        ingested_item_id=item.id,
        already_ingested=already_ingested,
        queue_status=item.queue_status,  # type: ignore[arg-type]
        priority_score=item.priority_score,
        skip_reason=item.skip_reason,
        extracted_concepts=briefs,
        masking_report=report,
    )


class IngestService:
    def __init__(self, extractor: ConceptExtractorService | None = None) -> None:
        self._extractor = extractor or ConceptExtractorService()

    async def ingest_commit(
        self,
        db: AsyncSession,
        llm: LLMClient,
        embedder: EmbeddingClient,
        user: User,
        req: CommitIngestRequest,
        *,
        source_type: Literal["cli_commit", "webhook", "web_input"] = "cli_commit",
    ) -> IngestResponse:
        return await self._ingest(
            db=db,
            llm=llm,
            embedder=embedder,
            user=user,
            source_type=source_type,
            raw_text=req.diff_text,
            is_raw_code_only=False,
            target_file_path=None,
            repo_name=req.repo_name,
            commit_sha=req.commit_sha,
            commit_message=req.commit_message,
            user_note=req.user_note,
            file_contexts=req.file_contexts,
        )

    async def ingest_external_commit(
        self,
        db: AsyncSession,
        llm: LLMClient,
        embedder: EmbeddingClient,
        user: User,
        *,
        repo_name: str,
        commit_sha: str,
        commit_message: str | None,
        user_note: str | None,
        raw_diff_text: str,
        source_type: Literal["webhook", "web_input"],
    ) -> IngestResponse:
        """Ingest a server-fetched commit diff (up to 512 KiB) without pre-strip report loss.

        Sanitizes excluded files (lockfiles/.env) and bounds lines/chars in a single pass so
        excluded-only commits cleanly skip (webhook) or raise IngestValidationError (web_input)
        instead of crashing with CommitIngestRequest pydantic.ValidationError.
        """
        return await self._ingest(
            db=db,
            llm=llm,
            embedder=embedder,
            user=user,
            source_type=source_type,
            raw_text=raw_diff_text,
            is_raw_code_only=False,
            target_file_path=None,
            repo_name=repo_name,
            commit_sha=commit_sha,
            commit_message=commit_message[:2000] if commit_message else None,
            user_note=user_note[:1000] if user_note else None,
            file_contexts=[],
        )

    async def ingest_code(
        self,
        db: AsyncSession,
        llm: LLMClient,
        embedder: EmbeddingClient,
        user: User,
        req: CodeIngestRequest,
        *,
        source_type: Literal["cli_code", "web_input"] = "cli_code",
    ) -> IngestResponse:
        is_unified_diff = bool(_UNIFIED_DIFF_HEADER_RE.search(req.diff_or_code_text))
        target_path = None
        commit_label: str | None = None
        if req.target_spec:
            cleaned_spec = _CONTROL_CHARS_RE.sub("", req.target_spec).strip()
            target_path = cleaned_spec.split(":", 1)[0].strip()
            if target_path and is_excluded_path(target_path):
                raise IngestValidationError(
                    "제외 파일(.env·키·락파일) 또는 허용되지 않은 경로는 수집할 수 없습니다."
                )
            commit_label = _sanitize_label_text(cleaned_spec, max_len=200)
        return await self._ingest(
            db=db,
            llm=llm,
            embedder=embedder,
            user=user,
            source_type=source_type,
            raw_text=req.diff_or_code_text,
            is_raw_code_only=not is_unified_diff,
            target_file_path=target_path,
            repo_name=req.repo_name,
            commit_sha=None,
            commit_message=commit_label,
            user_note=req.user_note,
            file_contexts=req.file_contexts,
        )

    async def _ingest(
        self,
        *,
        db: AsyncSession,
        llm: LLMClient,
        embedder: EmbeddingClient,
        user: User,
        source_type: Literal["cli_commit", "cli_code", "webhook", "web_input"],
        raw_text: str,
        is_raw_code_only: bool,
        target_file_path: str | None,
        repo_name: str | None,
        commit_sha: str | None,
        commit_message: str | None,
        user_note: str | None,
        file_contexts: list[FileContextSnippet],
    ) -> IngestResponse:
        # 1. Commit-SHA idempotency shortcut (0 LLM calls if already ingested)
        if commit_sha:
            existing = await self._find_by_commit(db, user.id, repo_name, commit_sha)
            if existing is not None:
                return _to_ingest_response(existing, already_ingested=True)

        # 2. Mandatory 2nd-layer backend sanitization
        # Allow CLI --max-lines up to SERVER_MAX_DIFF_LINES (2000) while enforcing default
        # DEFAULT_MAX_DIFF_LINES (1000) on webhook/web_input to bound server workload.
        effective_max_lines = (
            SERVER_MAX_DIFF_LINES
            if source_type in ("cli_commit", "cli_code")
            else DEFAULT_MAX_DIFF_LINES
        )
        server_policy = SanitizePolicy(max_lines=effective_max_lines)
        if is_raw_code_only:
            sanitized_text, masking_report = sanitize_code_text(
                raw_text,
                file_path=target_file_path,
                policy=server_policy,
            )
        else:
            sanitized_text, masking_report = sanitize_diff(raw_text, policy=server_policy)

        if len(sanitized_text) > MAX_DIFF_CHARS:
            sanitized_text = sanitized_text[:MAX_DIFF_CHARS]
            masking_report = masking_report.model_copy(update={"truncated_lines": True})

        # Preserve factual per-file truncation markers already embedded during CLI 1st-layer pass
        marker_truncated_files = detect_truncated_files_in_diff(sanitized_text)
        if marker_truncated_files:
            merged_truncated = list(
                dict.fromkeys([*masking_report.truncated_files, *marker_truncated_files])
            )
            masking_report = masking_report.model_copy(
                update={
                    "truncated_lines": True,
                    "truncated_files": merged_truncated,
                }
            )

        sanitized_contexts, extra_ctx_masked = _sanitize_file_contexts(file_contexts)
        if extra_ctx_masked > 0:
            total_masked = masking_report.masked_secret_count + extra_ctx_masked
            masking_report = masking_report.model_copy(
                update={"masked_secret_count": total_masked}
            )

        if (
            is_raw_code_only
            and target_file_path
            and sanitized_text.strip()
            and not sanitized_contexts
        ):
            norm_path = target_file_path.strip().replace("\\", "/")
            while norm_path.startswith("./"):
                norm_path = norm_path.removeprefix("./")
            norm_path = norm_path.strip("/")
            if norm_path and norm_path != "." and not is_excluded_path(norm_path):
                snippet_content = sanitized_text[:4000]
                line_total = max(1, len(snippet_content.splitlines()))
                sanitized_contexts = [
                    FileContextSnippet(
                        file_path=norm_path,
                        start_line=1,
                        end_line=line_total,
                        symbol_name=None,
                        language=_infer_snippet_language(norm_path),
                        content=snippet_content,
                    )
                ]

        if not sanitized_text.strip():
            if source_type == "webhook":
                skipped_item = IngestedItem(
                    user_id=user.id,
                    source_type=source_type,
                    repo_name=repo_name,
                    commit_sha=commit_sha,
                    commit_message=commit_message,
                    user_note=user_note,
                    sanitized_diff="",
                    file_contexts=[],
                    masking_report=masking_report.model_dump(),
                    extracted_concepts=[],
                    queue_status="skipped",
                    priority_score=0,
                    skip_reason="empty_or_excluded_only",
                )
                return await self._persist_with_idempotency(db, skipped_item)
            raise IngestValidationError(
                "제외 파일(.env·키·락파일) 또는 빈 변경분만 포함되어 분석할 코드가 없습니다."
            )

        # 3. Parse diff metadata and apply Stage 1 webhook noise gate BEFORE calling LLM
        diff_summary = parse_unified_diff(sanitized_text)
        now = datetime.now(UTC)
        if source_type == "webhook":
            stage1 = compute_priority_and_queue_decision(
                source_type="webhook",
                user_note=user_note,
                diff_summary=diff_summary,
                normalized_concepts=[],
                mastery_by_concept_id={},
                now=now,
            )
            if stage1.skip_reason in ("too_few_changed_lines", "docs_or_config_only"):
                skipped_item = IngestedItem(
                    user_id=user.id,
                    source_type=source_type,
                    repo_name=repo_name,
                    commit_sha=commit_sha,
                    commit_message=commit_message,
                    user_note=user_note,
                    sanitized_diff=sanitized_text,
                    file_contexts=[c.model_dump() for c in sanitized_contexts],
                    masking_report=masking_report.model_dump(),
                    extracted_concepts=[],
                    queue_status="skipped",
                    priority_score=0,
                    skip_reason=stage1.skip_reason,
                )
                return await self._persist_with_idempotency(db, skipped_item)

        # 4. Per-user analysis cache lookup (strictly tenant-scoped) or LLM extraction
        cache_key = _compute_analysis_cache_key(sanitized_text, user_note)
        normalized = await self._load_cached_concepts(db, user.id, cache_key)
        if normalized is None:
            candidates = await self._extractor.extract_candidates(
                llm,
                diff_text=sanitized_text,
                file_contexts=sanitized_contexts,
                user_note=user_note,
                commit_message=commit_message,
            )
            normalized = await self._extractor.normalize_candidates(
                db, llm, embedder, candidates, owner_user_id=user.id
            )

        # 5. Match against user's mastery DB and apply PRD 4.1/4.2 priority & regression rules
        concept_ids = [c.concept_id for c in normalized]
        mastery_map: dict[uuid.UUID, UserConceptMastery] = {}
        if concept_ids:
            rows = (
                await db.scalars(
                    select(UserConceptMastery).where(
                        UserConceptMastery.user_id == user.id,
                        UserConceptMastery.concept_id.in_(concept_ids),
                    )
                )
            ).all()
            mastery_map = {m.concept_id: m for m in rows}

        decision = compute_priority_and_queue_decision(
            source_type=source_type,
            user_note=user_note,
            diff_summary=diff_summary,
            normalized_concepts=normalized,
            mastery_by_concept_id=mastery_map,
            now=now,
        )

        # Apply PRD 4.2 regression demotion: pass + detected anti-pattern -> partial + flagged
        for sel in decision.selected_concepts:
            if sel.regression_detected:
                m_row = mastery_map.get(sel.concept.concept_id)
                if m_row is not None:
                    m_row.status = "partial"
                    m_row.pass_streak = 0
                    m_row.regression_flagged = True
                    m_row.next_review_at = now
                    if sel.concept.risk_reason:
                        m_row.last_note = f"[재발 감지] {sel.concept.risk_reason}"

        item = IngestedItem(
            user_id=user.id,
            source_type=source_type,
            repo_name=repo_name,
            commit_sha=commit_sha,
            commit_message=commit_message,
            user_note=user_note,
            sanitized_diff=sanitized_text,
            file_contexts=[c.model_dump() for c in sanitized_contexts],
            masking_report=masking_report.model_dump(),
            extracted_concepts=_serialize_selected_concepts(decision.selected_concepts),
            queue_status=decision.queue_status,
            priority_score=decision.priority_score,
            skip_reason=decision.skip_reason,
            analysis_cache_key=cache_key,
        )
        return await self._persist_with_idempotency(db, item)

    async def _find_by_commit(
        self,
        db: AsyncSession,
        user_id: uuid.UUID,
        repo_name: str | None,
        commit_sha: str,
    ) -> IngestedItem | None:
        stmt = select(IngestedItem).where(
            IngestedItem.user_id == user_id,
            IngestedItem.commit_sha == commit_sha,
        )
        if repo_name is None:
            stmt = stmt.where(IngestedItem.repo_name.is_(None))
        else:
            stmt = stmt.where(IngestedItem.repo_name == repo_name)
        return await db.scalar(stmt)

    async def _load_cached_concepts(
        self,
        db: AsyncSession,
        user_id: uuid.UUID,
        cache_key: str,
    ) -> list[NormalizedConcept] | None:
        cached_item = await db.scalar(
            select(IngestedItem)
            .where(
                IngestedItem.user_id == user_id,
                IngestedItem.analysis_cache_key == cache_key,
            )
            .order_by(IngestedItem.created_at.desc())
            .limit(1)
        )
        if cached_item is None or not cached_item.extracted_concepts:
            return None

        concept_ids = [uuid.UUID(e["concept_id"]) for e in cached_item.extracted_concepts]
        concepts_by_id = {
            c.id: c
            for c in (
                await db.scalars(
                    select(Concept).where(
                        Concept.id.in_(concept_ids),
                        or_(
                            Concept.owner_user_id.is_(None),
                            Concept.owner_user_id == user_id,
                        ),
                    )
                )
            ).all()
        }
        reconstructed: list[NormalizedConcept] = []
        for entry in cached_item.extracted_concepts:
            cid = uuid.UUID(entry["concept_id"])
            c_row = concepts_by_id.get(cid)
            if c_row is None:
                # Invalidate partial cache hit if any cached concept was deleted or is inaccessible
                return None
            reconstructed.append(
                NormalizedConcept(
                    concept_id=c_row.id,
                    slug=c_row.slug,
                    domain=c_row.domain,
                    name=c_row.name,
                    code_evidence=str(entry.get("code_evidence") or ""),
                    regression_risk=bool(entry.get("regression_risk", False)),
                    risk_reason=entry.get("risk_reason"),
                    created_new=False,
                )
            )
        return reconstructed or None

    async def _persist_with_idempotency(
        self,
        db: AsyncSession,
        item: IngestedItem,
    ) -> IngestResponse:
        db.add(item)
        try:
            await db.commit()
            await db.refresh(item)
            return _to_ingest_response(item, already_ingested=False)
        except IntegrityError:
            await db.rollback()
            if item.commit_sha:
                existing = await self._find_by_commit(
                    db, item.user_id, item.repo_name, item.commit_sha
                )
                if existing is not None:
                    return _to_ingest_response(existing, already_ingested=True)
            raise
