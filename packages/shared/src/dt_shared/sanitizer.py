"""Dual-layer secret masking, sensitive/lock file exclusion, and source-first diff truncation."""

import re
from dataclasses import dataclass
from pathlib import PurePosixPath

from dt_shared.schemas import MaskingReport

EXCLUDED_EXACT_NAMES = frozenset(
    {
        ".env",
        "uv.lock",
        "package-lock.json",
        "pnpm-lock.yaml",
        "yarn.lock",
        "poetry.lock",
    }
)
EXCLUDED_SUFFIXES = (
    ".pem",
    ".key",
    ".p12",
    ".crt",
    ".min.js",
    ".min.css",
)
EXCLUDED_DIR_SEGMENTS = frozenset(
    {
        "node_modules",
        "dist",
        "build",
        ".next",
        "__pycache__",
        ".venv",
        "venv",
    }
)

TIER1_SOURCE_SUFFIXES = frozenset(
    {
        ".py",
        ".sql",
        ".ts",
        ".tsx",
        ".js",
        ".jsx",
        ".go",
        ".java",
        ".rs",
        ".kt",
        ".c",
        ".cpp",
    }
)
TIER2_CONFIG_SUFFIXES = frozenset(
    {
        ".yaml",
        ".yml",
        ".toml",
        ".ini",
        ".sh",
    }
)

_DIFF_HEADER_RE = re.compile(r"^diff --git a/(.+?) b/(.+)$")

_SECRET_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    # 1. Database / broker connection URL credentials
    (
        re.compile(
            r"\b((?:postgres(?:ql)?|mysql|mariadb|redis|rediss|mongodb(?:\+srv)?|amqp|amqps)"
            r"(?:\+[A-Za-z0-9_]+)?)://([^:\s/'\"@]+):(?!\[REDACTED\])([^@\s'\"]+)@"
        ),
        r"\1://\2:[REDACTED]@",
    ),
    # 2. Vendor API keys (OpenAI / Anthropic / Codyssey sk-* keys)
    (
        re.compile(r"\bsk-[A-Za-z0-9_-]{16,}\b"),
        "[REDACTED_API_KEY]",
    ),
    # 3. GitHub personal / app / fine-grained tokens
    (
        re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})\b"),
        "[REDACTED_GITHUB_TOKEN]",
    ),
    # 4. AWS access key IDs
    (
        re.compile(r"\bA[KS]IA[0-9A-Z]{16}\b"),
        "[REDACTED_AWS_KEY]",
    ),
    # 5. HTTP Bearer tokens
    (
        re.compile(r"(?i)\b(Bearer\s+)(?!\[REDACTED)[A-Za-z0-9._~+/=-]{10,}"),
        r"\1[REDACTED_TOKEN]",
    ),
    # 6. Quoted secret assignments (bounded identifier length to prevent ReDoS)
    (
        re.compile(
            r"""(?i)\b([A-Za-z0-9_]{0,40}(?:api[_-]?key|secret|token|password|passwd|private[_-]?key)"""
            r"""[A-Za-z0-9_]{0,40})\s*([:=])\s*(["'])(?![^"'\n]*\[REDACTED)([^"'\n]{4,512})\3"""
        ),
        r"\1\2\3[REDACTED]\3",
    ),
    # 7. Unquoted uppercase ENV-style secret assignments (bounded to prevent ReDoS)
    (
        re.compile(
            r"(?m)^([+-]?\s*[A-Z][A-Z0-9_]{0,40}(?:API_KEY|SECRET|TOKEN|PASSWORD|PASSWD)"
            r"[A-Z0-9_]{0,40}\s*=\s*)(?![^\n]*\[REDACTED|\"|'|None\b|null\b|false\b|true\b|\$)"
            r"([^\s#'\"\n]{4,512})"
        ),
        r"\1[REDACTED]",
    ),
    # 8. Email addresses
    (
        re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b"),
        "[REDACTED_EMAIL]",
    ),
    # 9. Korean mobile phone numbers
    (
        re.compile(r"\b01[016789]-\d{3,4}-\d{4}\b"),
        "[REDACTED_PHONE]",
    ),
]


@dataclass(frozen=True)
class SanitizePolicy:
    max_files: int = 10
    max_lines: int = 300
    mask_secrets: bool = True


@dataclass(frozen=True)
class _DiffFileBlock:
    index: int
    file_path: str
    lines: list[str]


def _normalize_rel_path(raw_path: str) -> str:
    cleaned = raw_path.strip().strip('"').replace("\\", "/")
    if cleaned.startswith(("a/", "b/")):
        cleaned = cleaned[2:]
    while cleaned.startswith("./"):
        cleaned = cleaned.removeprefix("./")
    return cleaned


def is_excluded_path(file_path: str) -> bool:
    """Return True if the path is sensitive, excluded, absolute, or attempts traversal."""
    norm = _normalize_rel_path(file_path)
    if not norm:
        return False
    # Block null bytes, absolute host paths, and parent-directory traversal (`..`)
    if "\x00" in norm or norm.startswith("/"):
        return True
    p = PurePosixPath(norm)
    lower_parts = [part.lower() for part in p.parts]
    if ".." in lower_parts:
        return True

    lower_name = p.name.lower()
    if lower_name in EXCLUDED_EXACT_NAMES or lower_name.startswith(".env."):
        return True
    if lower_name.startswith("id_rsa") or lower_name.endswith(EXCLUDED_SUFFIXES):
        return True
    return any(part in EXCLUDED_DIR_SEGMENTS for part in lower_parts[:-1])


def is_test_path(file_path: str) -> bool:
    norm = _normalize_rel_path(file_path)
    p = PurePosixPath(norm)
    name = p.name.lower()
    if any(part in {"tests", "test", "__tests__"} for part in p.parts[:-1]):
        return True
    return (
        name.startswith("test_")
        or name.endswith(("_test.py", ".test.ts", ".spec.ts", ".test.tsx", ".spec.tsx"))
    )


def file_priority_tier(file_path: str) -> int:
    """Classify file priority: 1 (core source) < 2 (infra/config) < 3 (tests/docs/other)."""
    norm = _normalize_rel_path(file_path)
    p = PurePosixPath(norm)
    name = p.name
    lower_name = name.lower()
    suffix = p.suffix.lower()

    if is_test_path(norm):
        return 3
    if suffix in TIER1_SOURCE_SUFFIXES:
        return 1
    if (
        name == "Dockerfile"
        or lower_name.startswith("docker-compose")
        or suffix in TIER2_CONFIG_SUFFIXES
    ):
        return 2
    return 3


def mask_secrets_in_text(text: str) -> tuple[str, int]:
    """Replace sensitive patterns in text and return (masked_text, replacement_count)."""
    total_masked = 0
    masked = text
    for pattern, replacement in _SECRET_PATTERNS:
        masked, count = pattern.subn(replacement, masked)
        total_masked += count
    return masked, total_masked


def _split_diff_blocks(diff_text: str) -> tuple[list[str], list[_DiffFileBlock]]:
    lines = diff_text.splitlines()
    preamble: list[str] = []
    blocks: list[_DiffFileBlock] = []
    current_lines: list[str] | None = None
    current_path = ""

    for line in lines:
        match = _DIFF_HEADER_RE.match(line)
        if match:
            if current_lines is not None:
                blocks.append(
                    _DiffFileBlock(
                        index=len(blocks),
                        file_path=current_path,
                        lines=current_lines,
                    )
                )
            a_path, b_path = match.group(1), match.group(2)
            chosen = a_path if b_path == "/dev/null" else b_path
            current_path = _normalize_rel_path(chosen)
            current_lines = [line]
        elif current_lines is None:
            preamble.append(line)
        else:
            current_lines.append(line)

    if current_lines is not None:
        blocks.append(
            _DiffFileBlock(
                index=len(blocks),
                file_path=current_path,
                lines=current_lines,
            )
        )
    return preamble, blocks


def sanitize_diff(
    diff_text: str,
    policy: SanitizePolicy | None = None,
) -> tuple[str, MaskingReport]:
    """Filter excluded files, prioritize core source files, cap size, and mask secrets."""
    active_policy = policy or SanitizePolicy()
    if not diff_text.strip():
        return "", MaskingReport()

    all_lines = diff_text.splitlines()
    preamble, blocks = _split_diff_blocks(diff_text)

    # Plain code or single-hunk snippet without `diff --git` headers
    if not blocks:
        truncated = len(all_lines) > active_policy.max_lines
        kept_lines = all_lines[: active_policy.max_lines]
        joined = "\n".join(kept_lines)
        masked_count = 0
        if active_policy.mask_secrets:
            joined, masked_count = mask_secrets_in_text(joined)
        return joined, MaskingReport(
            original_file_count=1,
            kept_file_count=1,
            original_line_count=len(all_lines),
            final_line_count=len(kept_lines),
            truncated_lines=truncated,
            masked_secret_count=masked_count,
        )

    excluded_files: list[str] = []
    eligible_blocks: list[_DiffFileBlock] = []
    for block in blocks:
        if is_excluded_path(block.file_path):
            excluded_files.append(block.file_path)
        else:
            eligible_blocks.append(block)

    # Sort by priority tier first, preserving original appearance order within each tier
    prioritized = sorted(
        eligible_blocks,
        key=lambda b: (file_priority_tier(b.file_path), b.index),
    )
    selected_blocks = prioritized[: active_policy.max_files]
    dropped_blocks = prioritized[active_policy.max_files :]
    dropped_by_limit = [b.file_path for b in sorted(dropped_blocks, key=lambda b: b.index)]

    combined_lines: list[str] = []
    if preamble and selected_blocks:
        combined_lines.extend(preamble)
    for block in selected_blocks:
        combined_lines.extend(block.lines)

    truncated_lines = len(combined_lines) > active_policy.max_lines
    if truncated_lines:
        combined_lines = combined_lines[: active_policy.max_lines]

    sanitized_text = "\n".join(combined_lines)
    masked_count = 0
    if active_policy.mask_secrets and sanitized_text:
        sanitized_text, masked_count = mask_secrets_in_text(sanitized_text)

    report = MaskingReport(
        original_file_count=len(blocks),
        kept_file_count=len(selected_blocks),
        excluded_files=excluded_files,
        dropped_by_file_limit=dropped_by_limit,
        original_line_count=len(all_lines),
        final_line_count=len(combined_lines),
        truncated_lines=truncated_lines,
        masked_secret_count=masked_count,
    )
    return sanitized_text, report


def sanitize_code_text(
    code_text: str,
    *,
    file_path: str | None = None,
    policy: SanitizePolicy | None = None,
) -> tuple[str, MaskingReport]:
    """Sanitize raw file/snippet content (used by `dt code <file>` and file_contexts)."""
    active_policy = policy or SanitizePolicy()
    lines = code_text.splitlines()

    if file_path and is_excluded_path(file_path):
        norm = _normalize_rel_path(file_path)
        return "", MaskingReport(
            original_file_count=1,
            kept_file_count=0,
            excluded_files=[norm],
            original_line_count=len(lines),
            final_line_count=0,
        )

    if not code_text.strip():
        return "", MaskingReport()

    truncated = len(lines) > active_policy.max_lines
    kept = lines[: active_policy.max_lines]
    joined = "\n".join(kept)
    masked_count = 0
    if active_policy.mask_secrets:
        joined, masked_count = mask_secrets_in_text(joined)

    return joined, MaskingReport(
        original_file_count=1,
        kept_file_count=1,
        original_line_count=len(lines),
        final_line_count=len(kept),
        truncated_lines=truncated,
        masked_secret_count=masked_count,
    )
