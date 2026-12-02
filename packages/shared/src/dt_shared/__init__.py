"""Shared sanitization, diff parsing, and API contract schemas for deep-teaching."""

from dt_shared.diff_parser import (
    detect_language,
    extract_file_contexts,
    parse_unified_diff,
    select_file_contexts_round_robin,
)
from dt_shared.sanitizer import (
    SanitizePolicy,
    detect_truncated_files_in_diff,
    file_priority_tier,
    is_excluded_path,
    mask_secrets_in_text,
    sanitize_code_text,
    sanitize_diff,
)
from dt_shared.schemas import (
    DEFAULT_MAX_DIFF_FILES,
    DEFAULT_MAX_DIFF_LINES,
    MIN_DIFF_LINES_LIMIT,
    SERVER_MAX_DIFF_LINES,
    CodeIngestRequest,
    CommitIngestRequest,
    DiffParseSummary,
    ExtractedConceptBrief,
    FileContextSnippet,
    HunkRange,
    IngestResponse,
    MaskingReport,
    ParsedFileDiff,
)

__all__ = [
    "DEFAULT_MAX_DIFF_FILES",
    "DEFAULT_MAX_DIFF_LINES",
    "MIN_DIFF_LINES_LIMIT",
    "SERVER_MAX_DIFF_LINES",
    "CodeIngestRequest",
    "CommitIngestRequest",
    "DiffParseSummary",
    "ExtractedConceptBrief",
    "FileContextSnippet",
    "HunkRange",
    "IngestResponse",
    "MaskingReport",
    "ParsedFileDiff",
    "SanitizePolicy",
    "detect_language",
    "detect_truncated_files_in_diff",
    "extract_file_contexts",
    "file_priority_tier",
    "is_excluded_path",
    "mask_secrets_in_text",
    "parse_unified_diff",
    "sanitize_code_text",
    "sanitize_diff",
    "select_file_contexts_round_robin",
]
