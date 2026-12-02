"""Concept-scoped diff context builder and fair-share character budgeting for study sessions."""

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import PurePosixPath

from dt_shared.sanitizer import TRUNCATION_MARKER_PREFIX

MAX_DIFF_CONTEXT_CHARS = 28_000
MAX_SCOPED_CONTEXT_CHARS = 20_000
_MIN_CHAR_BUDGET_PER_FILE = 180
_MIN_CHAR_BUDGET_PER_CONTEXT = 120
_DIFF_HEADER_RE = re.compile(r"^diff --git a/(.+?) b/(.+)$")
_GENERIC_STEMS = frozenset(
    {
        "main",
        "init",
        "__init__",
        "index",
        "base",
        "utils",
        "util",
        "types",
        "schemas",
        "schema",
        "models",
        "model",
        "config",
        "helpers",
        "common",
        "core",
        "app",
    }
)


@dataclass(frozen=True)
class DiffFileSection:
    file_path: str
    text: str
    added_lines: int
    removed_lines: int


def _normalize_path(raw: str) -> str:
    cleaned = raw.strip().strip('"').replace("\\", "/")
    if cleaned.startswith(("a/", "b/")):
        cleaned = cleaned[2:]
    while cleaned.startswith("./"):
        cleaned = cleaned.removeprefix("./")
    return cleaned


def split_sanitized_diff_sections(sanitized_diff: str) -> list[DiffFileSection]:
    """Split a sanitized unified diff into per-file sections with added/removed counts."""
    if not sanitized_diff or not sanitized_diff.strip():
        return []

    raw_blocks: list[tuple[str, list[str]]] = []
    current_path: str | None = None
    current_lines: list[str] = []

    for line in sanitized_diff.splitlines():
        match = _DIFF_HEADER_RE.match(line)
        if match:
            if current_path is not None:
                raw_blocks.append((current_path, current_lines))
            a_path, b_path = match.group(1), match.group(2)
            chosen = a_path if b_path == "/dev/null" else b_path
            current_path = _normalize_path(chosen)
            current_lines = [line]
        elif current_path is not None:
            current_lines.append(line)

    if current_path is not None:
        raw_blocks.append((current_path, current_lines))

    sections: list[DiffFileSection] = []
    for path, lines in raw_blocks:
        added = 0
        removed = 0
        for ln in lines:
            if ln.startswith(TRUNCATION_MARKER_PREFIX):
                continue
            if ln.startswith("+") and not ln.startswith("+++"):
                added += 1
            elif ln.startswith("-") and not ln.startswith("---"):
                removed += 1
        sections.append(
            DiffFileSection(
                file_path=path,
                text="\n".join(lines),
                added_lines=added,
                removed_lines=removed,
            )
        )
    return sections


def _allocate_char_budgets(lengths: Sequence[int], total_budget: int) -> list[int]:
    """Water-filling character budget allocator across blocks."""
    n = len(lengths)
    if n == 0 or total_budget <= 0:
        return [0] * n
    if sum(lengths) <= total_budget:
        return list(lengths)

    grants = [0] * n
    remaining = total_budget
    pending = list(range(n))

    while pending:
        quota = remaining // len(pending)
        if quota <= 0:
            break
        satisfied = [idx for idx in pending if lengths[idx] <= quota]
        if not satisfied:
            break
        for idx in satisfied:
            grants[idx] = lengths[idx]
            remaining -= lengths[idx]
        satisfied_set = set(satisfied)
        pending = [idx for idx in pending if idx not in satisfied_set]

    if pending and remaining > 0:
        base = remaining // len(pending)
        extra = remaining % len(pending)
        for pos, idx in enumerate(pending):
            grants[idx] = min(lengths[idx], base + (1 if pos < extra else 0))

    return grants


def _truncate_block_chars(text: str, budget: int, label: str) -> str:
    if budget <= 0:
        return ""
    if len(text) <= budget:
        return text
    marker = f"\n# ... [truncated in {label}]"
    if budget <= len(marker) + 16:
        return text[:budget]
    keep = budget - len(marker)
    # Trim cleanly on a newline boundary when possible
    cut = text[:keep]
    last_nl = cut.rfind("\n")
    if last_nl > keep // 2:
        cut = cut[:last_nl]
    return cut + marker


def _format_context_snippet(ctx: Mapping[str, object]) -> tuple[str, str, str]:
    file_path = _normalize_path(str(ctx.get("file_path") or ""))
    symbol = str(ctx.get("symbol_name") or "").strip()
    content = str(ctx.get("content") or "")
    if not content:
        return file_path, symbol, ""
    header = f"# File: {file_path}" + (f" ({symbol})" if symbol else "")
    return file_path, symbol, f"{header}\n{content}"


def _join_sections_with_fair_budget(
    diff_sections: Sequence[DiffFileSection],
    formatted_contexts: Sequence[tuple[str, str]],
    *,
    max_chars: int,
) -> str:
    """Combine diff sections and context blocks within max_chars using fair-share budgets."""
    if not diff_sections and not formatted_contexts:
        return ""

    # Reserve at least 65% of budget for diffs when both diffs and contexts exist
    if diff_sections and formatted_contexts:
        diff_total = sum(len(s.text) for s in diff_sections)
        ctx_total = sum(len(text) for _, text in formatted_contexts)
        separator_overhead = 2 * (len(diff_sections) + len(formatted_contexts))
        usable = max(200, max_chars - separator_overhead)

        if diff_total + ctx_total <= usable:
            diff_budget = diff_total
            ctx_budget = ctx_total
        else:
            diff_budget = min(diff_total, max(int(usable * 0.65), usable - ctx_total))
            ctx_budget = max(0, usable - diff_budget)
    else:
        separator_overhead = 2 * max(len(diff_sections), len(formatted_contexts))
        usable = max(200, max_chars - separator_overhead)
        diff_budget = usable if diff_sections else 0
        ctx_budget = usable if formatted_contexts else 0

    parts: list[str] = []

    if diff_sections and diff_budget > 0:
        max_files = max(1, diff_budget // _MIN_CHAR_BUDGET_PER_FILE)
        chosen_diffs = diff_sections[:max_files]
        budgets = _allocate_char_budgets([len(s.text) for s in chosen_diffs], diff_budget)
        for sec, b in zip(chosen_diffs, budgets, strict=True):
            if b > 0:
                parts.append(_truncate_block_chars(sec.text, b, sec.file_path))

    if formatted_contexts and ctx_budget > 0:
        max_ctxs = max(1, ctx_budget // _MIN_CHAR_BUDGET_PER_CONTEXT)
        chosen_ctxs = formatted_contexts[:max_ctxs]
        budgets = _allocate_char_budgets([len(t) for _, t in chosen_ctxs], ctx_budget)
        for (path, text), b in zip(chosen_ctxs, budgets, strict=True):
            if b > 0:
                parts.append(_truncate_block_chars(text, b, path or "context"))

    return "\n\n".join(parts)


def build_fair_diff_context(
    sanitized_diff: str,
    file_contexts: Sequence[Mapping[str, object]],
    *,
    max_chars: int = MAX_DIFF_CONTEXT_CHARS,
) -> str:
    """Build session fallback diff context with fair-share per-file char budgeting."""
    sections = split_sanitized_diff_sections(sanitized_diff)
    formatted_ctxs: list[tuple[str, str]] = []
    for ctx in file_contexts:
        path, _, formatted = _format_context_snippet(ctx)
        if formatted:
            formatted_ctxs.append((path, formatted))

    if not sections:
        parts: list[str] = []
        if sanitized_diff:
            parts.append(sanitized_diff)
        parts.extend(text for _, text in formatted_ctxs)
        combined = "\n\n".join(parts)
        if len(combined) > max_chars:
            return _truncate_block_chars(combined, max_chars, "diff")
        return combined

    return _join_sections_with_fair_budget(sections, formatted_ctxs, max_chars=max_chars)


def _contains_token(haystack_lower: str, token_lower: str) -> bool:
    if not token_lower:
        return False
    pattern = rf"(?<![a-z0-9_]){re.escape(token_lower)}(?![a-z0-9_])"
    return re.search(pattern, haystack_lower) is not None


def _score_section_relevance(
    section: DiffFileSection,
    symbols_for_file: Sequence[str],
    *,
    evidence_lower: str,
    concept_meta_lower: str,
) -> int:
    score = 0
    path_lower = section.file_path.lower()
    posix = PurePosixPath(path_lower)
    basename = posix.name
    stem = posix.stem
    tail_two = "/".join(posix.parts[-2:]) if len(posix.parts) >= 2 else basename

    if evidence_lower:
        if path_lower in evidence_lower:
            score += 100
        elif len(posix.parts) >= 2 and tail_two in evidence_lower:
            score += 70
        elif basename and basename in evidence_lower:
            score += 50
        elif (
            len(stem) >= 4
            and stem not in _GENERIC_STEMS
            and _contains_token(evidence_lower, stem)
        ):
            score += 35

        for sym in symbols_for_file:
            leaf = sym.split(".")[-1].lower()
            if len(leaf) >= 4 and _contains_token(evidence_lower, leaf):
                score += 40
                break

    if score == 0 and concept_meta_lower:
        if basename and basename in concept_meta_lower:
            score += 25
        else:
            for sym in symbols_for_file:
                leaf = sym.split(".")[-1].lower()
                if len(leaf) >= 4 and _contains_token(concept_meta_lower, leaf):
                    score += 25
                    break
        if (
            score == 0
            and len(stem) >= 4
            and stem not in _GENERIC_STEMS
            and _contains_token(concept_meta_lower, stem)
        ):
            score += 15

    return score


def build_concept_scoped_context(
    sanitized_diff: str,
    file_contexts: Sequence[Mapping[str, object]],
    *,
    concept_name: str,
    concept_slug: str,
    concept_summary: str,
    code_evidence: str,
    max_chars: int = MAX_SCOPED_CONTEXT_CHARS,
) -> str | None:
    """Build a concept-scoped context prioritizing files referenced by code_evidence.

    Returns None for single-file commits or when no file uniquely matches, signaling the caller
    to reuse the session-level fair-share diff_context without duplicating checkpoint payload.
    """
    sections = split_sanitized_diff_sections(sanitized_diff)
    if len(sections) < 2:
        return None

    symbols_by_file: dict[str, list[str]] = {}
    contexts_by_file: dict[str, list[tuple[str, str]]] = {}
    for ctx in file_contexts:
        path, symbol, formatted = _format_context_snippet(ctx)
        if not formatted:
            continue
        contexts_by_file.setdefault(path, []).append((path, formatted))
        if symbol:
            symbols_by_file.setdefault(path, []).append(symbol)

    evidence_lower = code_evidence.lower().replace("\\", "/")
    concept_meta_lower = f"{concept_name} {concept_slug} {concept_summary}".lower()

    scored: list[tuple[int, int, DiffFileSection]] = []
    for idx, sec in enumerate(sections):
        rel_score = _score_section_relevance(
            sec,
            symbols_by_file.get(sec.file_path, []),
            evidence_lower=evidence_lower,
            concept_meta_lower=concept_meta_lower,
        )
        scored.append((rel_score, idx, sec))

    matched = [item for item in scored if item[0] > 0]
    unmatched = [item for item in scored if item[0] == 0]

    # No match or all files matched equally -> let caller use fair-share full diff_context
    if not matched or not unmatched:
        return None

    matched.sort(key=lambda item: (-item[0], item[1]))
    matched_sections = [sec for _, _, sec in matched]
    matched_ctxs: list[tuple[str, str]] = []
    for sec in matched_sections:
        matched_ctxs.extend(contexts_by_file.get(sec.file_path, []))

    summary_lines = [
        "[같은 커밋의 기타 변경 파일 요약]",
        *[
            f"- {sec.file_path} (+{sec.added_lines}/-{sec.removed_lines} lines)"
            for _, _, sec in unmatched
        ],
    ]
    summary_block = "\n".join(summary_lines)
    body_budget = max(500, max_chars - len(summary_block) - 4)

    scoped_body = _join_sections_with_fair_budget(
        matched_sections,
        matched_ctxs,
        max_chars=body_budget,
    )
    return f"{scoped_body}\n\n{summary_block}"
