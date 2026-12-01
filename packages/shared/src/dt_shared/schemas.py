"""Shared Pydantic schemas between dt-cli and dt-backend."""

import uuid
from typing import Literal

from pydantic import BaseModel, Field


class MaskingReport(BaseModel):
    original_file_count: int = 0
    kept_file_count: int = 0
    excluded_files: list[str] = Field(default_factory=list)
    dropped_by_file_limit: list[str] = Field(default_factory=list)
    original_line_count: int = 0
    final_line_count: int = 0
    truncated_lines: bool = False
    masked_secret_count: int = 0


class FileContextSnippet(BaseModel):
    file_path: str
    language: str
    symbol_name: str | None = None
    start_line: int
    end_line: int
    content: str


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
    repo_name: str | None = None
    commit_sha: str | None = None
    commit_message: str | None = None
    user_note: str | None = None
    diff_text: str
    file_contexts: list[FileContextSnippet] = Field(default_factory=list)
    client_masking_report: MaskingReport | None = None


class CodeIngestRequest(BaseModel):
    repo_name: str | None = None
    target_spec: str | None = None
    user_note: str | None = None
    diff_or_code_text: str
    file_contexts: list[FileContextSnippet] = Field(default_factory=list)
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
