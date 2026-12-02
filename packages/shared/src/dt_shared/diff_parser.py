"""Unified diff parser (with truncated-hunk fallback) and Python AST function context extractor."""

import ast
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import PurePosixPath

from unidiff import PatchSet, UnidiffParseError

from dt_shared.sanitizer import TRUNCATION_MARKER_PREFIX, is_excluded_path, mask_secrets_in_text
from dt_shared.schemas import DiffParseSummary, FileContextSnippet, HunkRange, ParsedFileDiff

DOCS_OR_TRIVIAL_NAMES = frozenset(
    {
        "LICENSE",
        ".gitignore",
        ".gitattributes",
        ".editorconfig",
        ".prettierrc",
        ".prettierignore",
        ".eslintignore",
    }
)
DOCS_OR_TRIVIAL_SUFFIXES = frozenset({".md", ".rst", ".txt"})

_LANGUAGE_BY_SUFFIX = {
    ".py": "python",
    ".sql": "sql",
    ".ts": "typescript",
    ".tsx": "tsx",
    ".js": "javascript",
    ".jsx": "jsx",
    ".go": "go",
    ".java": "java",
    ".rs": "rust",
    ".kt": "kotlin",
    ".yaml": "yaml",
    ".yml": "yaml",
    ".toml": "toml",
    ".json": "json",
    ".md": "markdown",
}

_DIFF_GIT_RE = re.compile(r"^diff --git a/(.+?) b/(.+)$")
_HUNK_HEADER_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")


@dataclass(frozen=True)
class _AstSpan:
    start_line: int
    end_line: int
    symbol_name: str
    is_function: bool

    @property
    def length(self) -> int:
        return self.end_line - self.start_line + 1


def detect_language(file_path: str) -> str:
    p = PurePosixPath(file_path)
    if p.name == "Dockerfile":
        return "dockerfile"
    return _LANGUAGE_BY_SUFFIX.get(p.suffix.lower(), "other")


def _is_docs_or_trivial_file(file_path: str) -> bool:
    if is_excluded_path(file_path):
        return True
    p = PurePosixPath(file_path)
    if p.name in DOCS_OR_TRIVIAL_NAMES or p.name.startswith((".prettierrc.", ".eslintrc.")):
        return True
    return p.suffix.lower() in DOCS_OR_TRIVIAL_SUFFIXES


def _summarize_files(files: list[ParsedFileDiff]) -> DiffParseSummary:
    total_added = sum(f.added_line_count for f in files)
    total_removed = sum(f.removed_line_count for f in files)
    docs_only = bool(files) and all(_is_docs_or_trivial_file(f.file_path) for f in files)
    return DiffParseSummary(
        files=files,
        total_added_lines=total_added,
        total_removed_lines=total_removed,
        substantive_changed_lines=total_added + total_removed,
        is_docs_or_config_only=docs_only,
    )


def _parse_with_unidiff(diff_text: str) -> list[ParsedFileDiff]:
    patch_set = PatchSet.from_string(diff_text)
    parsed_files: list[ParsedFileDiff] = []

    for pf in patch_set:
        if pf.is_added_file:
            change_type = "added"
        elif pf.is_removed_file:
            change_type = "deleted"
        elif pf.is_rename:
            change_type = "renamed"
        else:
            change_type = "modified"

        added_line_numbers: list[int] = []
        hunks: list[HunkRange] = []
        added_count = 0
        removed_count = 0

        for hunk in pf:
            hunks.append(
                HunkRange(
                    target_start=hunk.target_start,
                    target_length=hunk.target_length,
                )
            )
            for line in hunk:
                if line.is_added:
                    added_count += 1
                    if line.target_line_no is not None:
                        added_line_numbers.append(line.target_line_no)
                elif line.is_removed:
                    removed_count += 1

        parsed_files.append(
            ParsedFileDiff(
                file_path=pf.path,
                change_type=change_type,
                added_line_numbers=added_line_numbers,
                hunks=hunks,
                added_line_count=added_count,
                removed_line_count=removed_count,
                is_binary=pf.is_binary_file,
            )
        )
    return parsed_files


def _parse_truncated_fallback(diff_text: str) -> list[ParsedFileDiff]:
    """Tolerant parser used when sanitize_diff line-truncates a hunk mid-block."""
    files: list[ParsedFileDiff] = []
    cur_path: str | None = None
    cur_type: str = "modified"
    cur_binary = False
    cur_added_nos: list[int] = []
    cur_hunks: list[HunkRange] = []
    cur_added = 0
    cur_removed = 0
    target_line_cursor: int | None = None

    def flush_current() -> None:
        if cur_path is None:
            return
        files.append(
            ParsedFileDiff(
                file_path=cur_path,
                change_type=cur_type,  # type: ignore[arg-type]
                added_line_numbers=list(cur_added_nos),
                hunks=list(cur_hunks),
                added_line_count=cur_added,
                removed_line_count=cur_removed,
                is_binary=cur_binary,
            )
        )

    for line in diff_text.splitlines():
        git_match = _DIFF_GIT_RE.match(line)
        if git_match:
            flush_current()
            a_path, b_path = git_match.group(1), git_match.group(2)
            cur_path = a_path if b_path == "/dev/null" else b_path
            cur_type = "renamed" if a_path != b_path else "modified"
            cur_binary = False
            cur_added_nos = []
            cur_hunks = []
            cur_added = 0
            cur_removed = 0
            target_line_cursor = None
            continue

        if cur_path is None:
            continue

        if line.startswith("new file mode"):
            cur_type = "added"
        elif line.startswith("deleted file mode"):
            cur_type = "deleted"
        elif line.startswith("Binary files "):
            cur_binary = True
        elif line.startswith("@@ "):
            hunk_match = _HUNK_HEADER_RE.match(line)
            if hunk_match:
                t_start = int(hunk_match.group(1))
                t_len = int(hunk_match.group(2)) if hunk_match.group(2) is not None else 1
                cur_hunks.append(HunkRange(target_start=t_start, target_length=t_len))
                target_line_cursor = t_start
        elif target_line_cursor is not None:
            if line.startswith(TRUNCATION_MARKER_PREFIX):
                continue
            if line.startswith("+") and not line.startswith("+++"):
                cur_added += 1
                cur_added_nos.append(target_line_cursor)
                target_line_cursor += 1
            elif line.startswith("-") and not line.startswith("---"):
                cur_removed += 1
            elif not line.startswith("\\"):
                target_line_cursor += 1

    flush_current()
    return files


def parse_unified_diff(diff_text: str) -> DiffParseSummary:
    """Parse unified diff into structured file/hunk metadata."""
    if not diff_text.strip():
        return DiffParseSummary()

    if TRUNCATION_MARKER_PREFIX in diff_text:
        files = _parse_truncated_fallback(diff_text)
    else:
        try:
            files = _parse_with_unidiff(diff_text)
        except UnidiffParseError:
            files = _parse_truncated_fallback(diff_text)

    return _summarize_files(files)


def _collect_python_ast_spans(tree: ast.AST) -> list[_AstSpan]:
    spans: list[_AstSpan] = []

    def visit(node: ast.AST, qual_prefix: tuple[str, ...]) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            decorators = getattr(node, "decorator_list", [])
            start_line = min([node.lineno, *(d.lineno for d in decorators)])
            end_line = node.end_lineno or node.lineno
            qual_name = ".".join((*qual_prefix, node.name))
            is_func = isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            spans.append(
                _AstSpan(
                    start_line=start_line,
                    end_line=end_line,
                    symbol_name=qual_name,
                    is_function=is_func,
                )
            )
            next_prefix = (*qual_prefix, node.name)
            for child in ast.iter_child_nodes(node):
                visit(child, next_prefix)
        else:
            for child in ast.iter_child_nodes(node):
                visit(child, qual_prefix)

    visit(tree, ())
    return spans


def _merge_line_windows(
    anchor_lines: list[int],
    *,
    total_lines: int,
    window: int,
) -> list[tuple[int, int]]:
    if not anchor_lines or total_lines <= 0:
        return []
    raw_ranges = sorted(
        (max(1, ln - window), min(total_lines, ln + window))
        for ln in anchor_lines
        if 1 <= ln <= total_lines
    )
    if not raw_ranges:
        return []

    merged: list[tuple[int, int]] = [raw_ranges[0]]
    for start, end in raw_ranges[1:]:
        prev_start, prev_end = merged[-1]
        if start <= prev_end + 1:
            merged[-1] = (prev_start, max(prev_end, end))
        else:
            merged.append((start, end))
    return merged


def _build_snippet(
    *,
    file_path: str,
    language: str,
    symbol_name: str | None,
    source_lines: list[str],
    start_line: int,
    end_line: int,
    max_snippet_lines: int,
) -> FileContextSnippet:
    capped_end = min(end_line, start_line + max_snippet_lines - 1, len(source_lines))
    raw_slice = "\n".join(source_lines[start_line - 1 : capped_end])
    masked_slice, _ = mask_secrets_in_text(raw_slice)
    return FileContextSnippet(
        file_path=file_path,
        language=language,
        symbol_name=symbol_name,
        start_line=start_line,
        end_line=capped_end,
        content=masked_slice,
    )


def _extract_python_snippets(
    *,
    file_path: str,
    source_text: str,
    anchor_lines: list[int],
    context_window: int,
    max_snippet_lines: int,
) -> list[FileContextSnippet] | None:
    try:
        tree = ast.parse(source_text)
    except SyntaxError:
        return None

    source_lines = source_text.splitlines()
    if not source_lines:
        return []

    spans = _collect_python_ast_spans(tree)
    chosen_spans: dict[tuple[int, int], _AstSpan] = {}
    uncovered_lines: list[int] = []

    for ln in anchor_lines:
        containing_funcs = [
            s for s in spans if s.is_function and s.start_line <= ln <= s.end_line
        ]
        if containing_funcs:
            innermost = min(containing_funcs, key=lambda s: s.length)
            chosen_spans[(innermost.start_line, innermost.end_line)] = innermost
            continue

        containing_classes = [
            s for s in spans if not s.is_function and s.start_line <= ln <= s.end_line
        ]
        if containing_classes:
            innermost_cls = min(containing_classes, key=lambda s: s.length)
            chosen_spans[(innermost_cls.start_line, innermost_cls.end_line)] = innermost_cls
            continue

        uncovered_lines.append(ln)

    snippets: list[FileContextSnippet] = []
    for _, span in sorted(chosen_spans.items(), key=lambda item: item[0][0]):
        snippets.append(
            _build_snippet(
                file_path=file_path,
                language="python",
                symbol_name=span.symbol_name,
                source_lines=source_lines,
                start_line=span.start_line,
                end_line=span.end_line,
                max_snippet_lines=max_snippet_lines,
            )
        )

    for start_ln, end_ln in _merge_line_windows(
        uncovered_lines,
        total_lines=len(source_lines),
        window=context_window,
    ):
        snippets.append(
            _build_snippet(
                file_path=file_path,
                language="python",
                symbol_name=None,
                source_lines=source_lines,
                start_line=start_ln,
                end_line=end_ln,
                max_snippet_lines=max_snippet_lines,
            )
        )

    snippets.sort(key=lambda s: s.start_line)
    return snippets


def extract_file_contexts(
    parsed_diff: DiffParseSummary,
    source_lookup: Mapping[str, str],
    *,
    context_window: int = 20,
    max_snippet_lines: int = 120,
) -> list[FileContextSnippet]:
    """Extract enclosing Python functions/classes or line-window contexts for changed files."""
    contexts: list[FileContextSnippet] = []

    for f in parsed_diff.files:
        if f.change_type == "deleted" or f.is_binary or is_excluded_path(f.file_path):
            continue
        source_text = source_lookup.get(f.file_path)
        if not source_text:
            continue

        anchors = list(f.added_line_numbers)
        if not anchors:
            anchors = [h.target_start for h in f.hunks if h.target_start > 0]
        if not anchors:
            continue

        language = detect_language(f.file_path)
        if language == "python":
            py_snippets = _extract_python_snippets(
                file_path=f.file_path,
                source_text=source_text,
                anchor_lines=anchors,
                context_window=context_window,
                max_snippet_lines=max_snippet_lines,
            )
            if py_snippets is not None:
                contexts.extend(py_snippets)
                continue

        source_lines = source_text.splitlines()
        for start_ln, end_ln in _merge_line_windows(
            anchors,
            total_lines=len(source_lines),
            window=context_window,
        ):
            contexts.append(
                _build_snippet(
                    file_path=f.file_path,
                    language=language,
                    symbol_name=None,
                    source_lines=source_lines,
                    start_line=start_ln,
                    end_line=end_ln,
                    max_snippet_lines=max_snippet_lines,
                )
            )

    return contexts


def select_file_contexts_round_robin(
    contexts: Sequence[FileContextSnippet],
    max_snippets: int,
) -> list[FileContextSnippet]:
    """Select up to max_snippets round-robin across files to prevent early-file starvation."""
    if max_snippets <= 0 or not contexts:
        return []
    if len(contexts) <= max_snippets:
        return list(contexts)

    buckets: dict[str, list[FileContextSnippet]] = {}
    order: list[str] = []
    for ctx in contexts:
        if ctx.file_path not in buckets:
            buckets[ctx.file_path] = []
            order.append(ctx.file_path)
        buckets[ctx.file_path].append(ctx)

    selected: list[FileContextSnippet] = []
    layer = 0
    while len(selected) < max_snippets:
        progressed = False
        for path in order:
            items = buckets[path]
            if layer < len(items):
                selected.append(items[layer])
                progressed = True
                if len(selected) >= max_snippets:
                    break
        if not progressed:
            break
        layer += 1
    return selected
