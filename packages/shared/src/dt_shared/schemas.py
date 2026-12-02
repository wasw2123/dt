"""Shared Pydantic schemas between dt-cli and dt-backend (with strict payload bounds)."""

import uuid
from typing import Literal

from pydantic import BaseModel, Field

MAX_DIFF_CHARS = 200_000
MAX_CONTEXT_SNIPPETS = 20
MAX_SNIPPET_CHARS = 30_000
MAX_NOTE_CHARS = 1_000
MAX_COMMIT_MSG_CHARS = 2_000
DEFAULT_MAX_DIFF_FILES = 10
DEFAULT_MAX_DIFF_LINES = 1_000
SERVER_MAX_DIFF_LINES = 2_000
MIN_DIFF_LINES_LIMIT = 50


class MaskingReport(BaseModel):
    original_file_count: int = 0
    kept_file_count: int = 0
    excluded_files: list[str] = Field(default_factory=list)
    dropped_by_file_limit: list[str] = Field(default_factory=list)
    dropped_by_line_limit: list[str] = Field(default_factory=list)
    truncated_files: list[str] = Field(default_factory=list)
    original_line_count: int = 0
    final_line_count: int = 0
    max_lines_limit: int = DEFAULT_MAX_DIFF_LINES
    truncated_lines: bool = False
    masked_secret_count: int = 0


class FileContextSnippet(BaseModel):
    file_path: str = Field(min_length=1, max_length=512)
    language: str = Field(min_length=1, max_length=32)
    symbol_name: str | None = Field(default=None, max_length=256)
    start_line: int = Field(ge=1)
    end_line: int = Field(ge=1)
    content: str = Field(max_length=MAX_SNIPPET_CHARS)


class HunkRange(BaseModel):
    target_start: int
    target_length: int


class ParsedFileDiff(BaseModel):
    file_path: str
    change_type: Literal["added", "modified", "deleted", "renamed"]
    added_line_numbers: list[int] = Field(default_factory=list)
    hunks: list[HunkRange] = Field(default_factory=list)
    added_line_count: int = 0
    removed_line_count: int = 0
    is_binary: bool = False


class DiffParseSummary(BaseModel):
    files: list[ParsedFileDiff] = Field(default_factory=list)
    total_added_lines: int = 0
    total_removed_lines: int = 0
    substantive_changed_lines: int = 0
    is_docs_or_config_only: bool = False


class CommitIngestRequest(BaseModel):
    repo_name: str | None = Field(default=None, max_length=255)
    commit_sha: str | None = Field(
        default=None,
        max_length=64,
        pattern=r"^[A-Za-z0-9._-]+$",
    )
    commit_message: str | None = Field(default=None, max_length=MAX_COMMIT_MSG_CHARS)
    user_note: str | None = Field(default=None, max_length=MAX_NOTE_CHARS)
    diff_text: str = Field(max_length=MAX_DIFF_CHARS)
    file_contexts: list[FileContextSnippet] = Field(
        default_factory=list,
        max_length=MAX_CONTEXT_SNIPPETS,
    )
    client_masking_report: MaskingReport | None = None


class CodeIngestRequest(BaseModel):
    repo_name: str | None = Field(default=None, max_length=255)
    target_spec: str | None = Field(default=None, max_length=512)
    user_note: str | None = Field(default=None, max_length=MAX_NOTE_CHARS)
    diff_or_code_text: str = Field(max_length=MAX_DIFF_CHARS)
    file_contexts: list[FileContextSnippet] = Field(
        default_factory=list,
        max_length=MAX_CONTEXT_SNIPPETS,
    )
    client_masking_report: MaskingReport | None = None


class ExtractedConceptBrief(BaseModel):
    concept_id: uuid.UUID
    slug: str
    name: str
    domain: str
    mastery_status: Literal["unknown", "fail", "partial", "pass"]
    regression_detected: bool = False


class IngestResponse(BaseModel):
    ingested_item_id: uuid.UUID
    already_ingested: bool = False
    queue_status: Literal["pending", "in_progress", "completed", "skipped"]
    priority_score: int
    skip_reason: str | None = None
    extracted_concepts: list[ExtractedConceptBrief] = Field(default_factory=list)
    masking_report: MaskingReport
