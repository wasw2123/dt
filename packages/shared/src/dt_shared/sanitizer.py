"""Dual-layer secret masking, sensitive/lock file exclusion, and source-first diff truncation."""

import re
from dataclasses import dataclass
from pathlib import PurePosixPath

from dt_shared.schemas import (
    DEFAULT_MAX_DIFF_FILES,
    DEFAULT_MAX_DIFF_LINES,
    MaskingReport,
)

TRUNCATION_MARKER_PREFIX = "# ... [dt: truncated "
_TRUNCATION_MARKER_RE = re.compile(
    r"^# \.\.\. \[dt: truncated (\d+) lines in (.+)\]$"
)
MIN_LINES_PER_INCLUDED_FILE = 6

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
    # 1. Database / broker connection URL credentials (supports empty username e.g. redis://:pass@)
    (
        re.compile(
            r"\b((?:postgres(?:ql)?|mysql|mariadb|redis|rediss|mongodb(?:\+srv)?|amqp|amqps)"
            r"(?:\+[A-Za-z0-9_]+)?)://([^:\s/'\"@]*):(?!\[REDACTED\])([^@\s'\"]+)@"
        ),
        r"\1://\2:[REDACTED]@",
    ),
    # 2. Vendor API keys (OpenAI / Anthropic / Codyssey sk-* keys)
    (
        re.compile(r"\bsk-[A-Za-z0-9_-]{16,}\b"),
        "[REDACTED_API_KEY]",
    ),
    # 3. 03-deep_teaching Personal API Tokens (`dt_live_*`)
    (
        re.compile(r"\bdt_live_[A-Za-z0-9_-]{16,}\b"),
        "[REDACTED_DT_TOKEN]",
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
    max_files: int = DEFAULT_MAX_DIFF_FILES
    max_lines: int = DEFAULT_MAX_DIFF_LINES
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


def detect_truncated_files_in_diff(diff_text: str) -> list[str]:
    """Return file paths that carry a dt per-file truncation marker line."""
    found: list[str] = []
    seen: set[str] = set()
    for line in diff_text.splitlines():
        match = _TRUNCATION_MARKER_RE.match(line)
        if match:
            path = match.group(2).strip()
            if path and path not in seen:
                seen.add(path)
                found.append(path)
    return found


def _allocate_tier_fair_share(
    tier_blocks: list[_DiffFileBlock],
    budget: int,
    *,
    allow_under_minimum: bool,
) -> dict[int, int]:
    """Allocate line budget fairly across blocks in the same tier (water-filling)."""
    if budget <= 0 or not tier_blocks:
        return {}

    total_demand = sum(len(b.lines) for b in tier_blocks)
    if total_demand <= budget:
        return {b.index: len(b.lines) for b in tier_blocks}

    if budget < MIN_LINES_PER_INCLUDED_FILE:
        if not allow_under_minimum:
            return {}
        first = tier_blocks[0]
        return {first.index: min(len(first.lines), budget)}

    max_includable = max(1, budget // MIN_LINES_PER_INCLUDED_FILE)
    eligible = tier_blocks[:max_includable]

    allocations: dict[int, int] = {}
    remaining = budget
    pending = list(eligible)

    while pending:
        quota = remaining // len(pending)
        if quota <= 0:
            break
        satisfied = [b for b in pending if len(b.lines) <= quota]
        if not satisfied:
            break
        for b in satisfied:
            allocations[b.index] = len(b.lines)
            remaining -= len(b.lines)
        satisfied_ids = {b.index for b in satisfied}
        pending = [b for b in pending if b.index not in satisfied_ids]

    if pending and remaining > 0:
        base = remaining // len(pending)
        extra = remaining % len(pending)
        for pos, b in enumerate(pending):
            grant = base + (1 if pos < extra else 0)
            if grant > 0:
                allocations[b.index] = min(len(b.lines), grant)

    return allocations


def sanitize_diff(
    diff_text: str,
    policy: SanitizePolicy | None = None,
) -> tuple[str, MaskingReport]:
    """Filter excluded files, allocate tiered fair-share line budgets, and mask secrets."""
    active_policy = policy or SanitizePolicy()
    if not diff_text.strip():
        return "", MaskingReport(max_lines_limit=active_policy.max_lines)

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
            max_lines_limit=active_policy.max_lines,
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

    kept_preamble: list[str] = []
    if preamble and selected_blocks:
        max_preamble = max(0, min(len(preamble), active_policy.max_lines // 10))
        kept_preamble = preamble[:max_preamble]

    total_selected_lines = len(kept_preamble) + sum(len(b.lines) for b in selected_blocks)
    truncated_lines = total_selected_lines > active_policy.max_lines

    allocations: dict[int, int] = {}
    if not truncated_lines:
        allocations = {b.index: len(b.lines) for b in selected_blocks}
    else:
        remaining = max(0, active_policy.max_lines - len(kept_preamble))
        for tier in (1, 2, 3):
            tier_blocks = [b for b in selected_blocks if file_priority_tier(b.file_path) == tier]
            if not tier_blocks:
                continue
            tier_alloc = _allocate_tier_fair_share(
                tier_blocks,
                remaining,
                allow_under_minimum=(not allocations),
            )
            allocations.update(tier_alloc)
            remaining -= sum(tier_alloc.values())
            if remaining <= 0:
                break

    combined_lines: list[str] = list(kept_preamble)
    truncated_files: list[str] = []
    dropped_by_line_limit: list[str] = []
    kept_file_count = 0

    for block in selected_blocks:
        granted = allocations.get(block.index, 0)
        if granted <= 0:
            dropped_by_line_limit.append(block.file_path)
            continue
        kept_file_count += 1
        if granted >= len(block.lines):
            combined_lines.extend(block.lines)
        elif granted >= 2:
            omitted = len(block.lines) - (granted - 1)
            combined_lines.extend(block.lines[: granted - 1])
            combined_lines.append(
                f"{TRUNCATION_MARKER_PREFIX}{omitted} lines in {block.file_path}]"
            )
            truncated_files.append(block.file_path)
        else:
            combined_lines.extend(block.lines[:granted])
            truncated_files.append(block.file_path)

    sanitized_text = "\n".join(combined_lines)
    masked_count = 0
    if active_policy.mask_secrets and sanitized_text:
        sanitized_text, masked_count = mask_secrets_in_text(sanitized_text)

    report = MaskingReport(
        original_file_count=len(blocks),
        kept_file_count=kept_file_count,
        excluded_files=excluded_files,
        dropped_by_file_limit=dropped_by_limit,
        dropped_by_line_limit=dropped_by_line_limit,
        truncated_files=truncated_files,
        original_line_count=len(all_lines),
        final_line_count=len(combined_lines),
        max_lines_limit=active_policy.max_lines,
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
            max_lines_limit=active_policy.max_lines,
        )

    if not code_text.strip():
        return "", MaskingReport(max_lines_limit=active_policy.max_lines)

    truncated = len(lines) > active_policy.max_lines
    kept = lines[: active_policy.max_lines]
    joined = "\n".join(kept)
    masked_count = 0
    if active_policy.mask_secrets:
        joined, masked_count = mask_secrets_in_text(joined)

    truncated_files = [_normalize_rel_path(file_path)] if (truncated and file_path) else []
    return joined, MaskingReport(
        original_file_count=1,
        kept_file_count=1,
        truncated_files=truncated_files,
        original_line_count=len(lines),
        final_line_count=len(kept),
        max_lines_limit=active_policy.max_lines,
        truncated_lines=truncated,
        masked_secret_count=masked_count,
    )
