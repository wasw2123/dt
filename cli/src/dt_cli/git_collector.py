"""Local Git diff / file code collector with mandatory 1st-layer pre-masking and AST context."""

import hashlib
import re
import shutil
import subprocess
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from urllib.parse import urlparse

from dt_shared.diff_parser import (
    detect_language,
    extract_file_contexts,
    parse_unified_diff,
    select_file_contexts_round_robin,
)
from dt_shared.sanitizer import (
    SanitizePolicy,
    is_excluded_path,
    mask_secrets_in_text,
    sanitize_code_text,
    sanitize_diff,
)
from dt_shared.schemas import (
    DEFAULT_MAX_DIFF_LINES,
    MAX_CONTEXT_SNIPPETS,
    MAX_DIFF_CHARS,
    MAX_SNIPPET_CHARS,
    MIN_DIFF_LINES_LIMIT,
    SERVER_MAX_DIFF_LINES,
    CodeIngestRequest,
    CommitIngestRequest,
    FileContextSnippet,
    MaskingReport,
)

_SAFE_GIT_REF_RE = re.compile(r"^[A-Za-z0-9._/~^@+-]+$")
_LINE_RANGE_RE = re.compile(r"^(?P<path>.+?):(?P<start>\d+)-(?P<end>\d+)$")
_SSH_REMOTE_RE = re.compile(r"^[^@]+@[^:]+:(?P<path>.+)$")
_BINARY_SNIFF_BYTES = 8192
_MAX_LOCAL_FILE_BYTES = 5 * 1024 * 1024
_MAX_PATH_FILTERS = 20
_MAX_PATH_FILTER_LEN = 256


class CollectorError(RuntimeError):
    """Base error for local Git or file collection failures."""


class NotAGitRepoError(CollectorError):
    """Raised when a Git-requiring command runs outside any Git work tree."""


class EmptyDiffInfo(CollectorError):
    """Raised when there are no local changes to ingest (PRD 5.1 exit code 0)."""


class ExcludedOnlyError(CollectorError):
    """Raised when all changed or targeted files are excluded (.env, keys, locks)."""

    def __init__(self, message: str, excluded_files: list[str]) -> None:
        super().__init__(message)
        self.excluded_files = excluded_files


@dataclass(frozen=True)
class PreparedCommitIngest:
    request: CommitIngestRequest
    masking_report: MaskingReport


@dataclass(frozen=True)
class PreparedCodeIngest:
    request: CodeIngestRequest
    masking_report: MaskingReport


def validate_git_ref(ref: str) -> str:
    cleaned = ref.strip()
    if not cleaned or cleaned.startswith("-") or not _SAFE_GIT_REF_RE.fullmatch(cleaned):
        raise CollectorError(f"유효하지 않은 Git 커밋/참조 형식입니다: {ref!r}")
    return cleaned


def validate_max_lines(max_lines: int) -> int:
    if max_lines < MIN_DIFF_LINES_LIMIT or max_lines > SERVER_MAX_DIFF_LINES:
        raise CollectorError(
            f"--max-lines 값은 {MIN_DIFF_LINES_LIMIT}~{SERVER_MAX_DIFF_LINES} 범위여야 합니다: "
            f"{max_lines}"
        )
    return max_lines


def _cap_payload_chars(text: str, report: MaskingReport) -> tuple[str, MaskingReport]:
    """Ensure sanitized text fits within API MAX_DIFF_CHARS cleanly without ValidationError."""
    if len(text) <= MAX_DIFF_CHARS:
        return text, report
    cut = text[:MAX_DIFF_CHARS]
    last_nl = cut.rfind("\n")
    if last_nl > MAX_DIFF_CHARS // 2:
        cut = cut[:last_nl]
    updated_report = report.model_copy(
        update={
            "truncated_lines": True,
            "final_line_count": len(cut.splitlines()),
        }
    )
    return cut, updated_report


def validate_git_pathspec(raw_path: str, *, cwd: Path, repo_root: Path) -> str:
    """Validate and normalize a relative Git pathspec, blocking option/magic/traversal injection."""
    cleaned = raw_path.strip().replace("\\", "/")
    if not cleaned or len(cleaned) > _MAX_PATH_FILTER_LEN or "\x00" in cleaned:
        raise CollectorError(f"유효하지 않은 --path 경로입니다: {raw_path!r}")
    if cleaned.startswith(("-", ":", "/")):
        raise CollectorError(
            f"보안상 허용되지 않는 --path 형식입니다(옵션·매직·절대경로 금지): {raw_path!r}"
        )
    while cleaned.startswith("./"):
        cleaned = cleaned.removeprefix("./")
    if not cleaned:
        raise CollectorError(f"유효하지 않은 --path 경로입니다: {raw_path!r}")

    posix = PurePosixPath(cleaned)
    if ".." in posix.parts:
        raise CollectorError(f"상위 디렉터리 탐색(..)은 --path에 사용할 수 없습니다: {raw_path!r}")

    normalized = posix.as_posix()
    # If invoked inside a subdirectory and the path resolves relative to cwd, rebase to repo_root
    resolved_root = repo_root.resolve()
    resolved_cwd = cwd.resolve()
    if resolved_cwd != resolved_root and not (resolved_root / normalized).exists():
        candidate = (resolved_cwd / normalized).resolve()
        try:
            rel_to_root = candidate.relative_to(resolved_root).as_posix()
            if candidate.exists() and rel_to_root != ".":
                normalized = rel_to_root
        except ValueError:
            pass
    return normalized


def _resolve_git_binary() -> str:
    git_bin = shutil.which("git")
    if not git_bin:
        raise CollectorError("git 실행 파일을 PATH에서 찾을 수 없습니다.")
    return git_bin


def _run_git(args: list[str], *, cwd: Path, check: bool = True) -> subprocess.CompletedProcess[str]:
    git_bin = _resolve_git_binary()
    proc = subprocess.run(  # noqa: S603 (resolved git binary, validated args, shell=False)
        [git_bin, *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if check and proc.returncode != 0:
        err = proc.stderr.strip() or proc.stdout.strip() or f"exit code {proc.returncode}"
        raise CollectorError(f"git {' '.join(args[:2])} 실행 실패: {err}")
    return proc


def _ensure_git_repo(cwd: Path) -> Path:
    probe = _run_git(["rev-parse", "--is-inside-work-tree"], cwd=cwd, check=False)
    if probe.returncode != 0 or probe.stdout.strip().lower() != "true":
        raise NotAGitRepoError("[ERROR] Git 저장소가 아닙니다.")
    top = _run_git(["rev-parse", "--show-toplevel"], cwd=cwd)
    return Path(top.stdout.strip())


def _detect_repo_name(repo_root: Path) -> str:
    remote = _run_git(["remote", "get-url", "origin"], cwd=repo_root, check=False)
    if remote.returncode == 0:
        url = remote.stdout.strip()
        if url:
            ssh_match = _SSH_REMOTE_RE.match(url)
            if ssh_match:
                path_part = ssh_match.group("path").strip("/").removesuffix(".git")
                if path_part:
                    return path_part
            parsed = urlparse(url)
            if parsed.path:
                # Never retain userinfo/credentials from remote URL
                path_part = parsed.path.strip("/").removesuffix(".git")
                if path_part:
                    return path_part
    return repo_root.name


def _read_git_blob(repo_root: Path, spec: str) -> str | None:
    if not spec or spec.startswith("-"):
        return None
    git_bin = _resolve_git_binary()
    proc = subprocess.run(  # noqa: S603 (resolved git binary, non-option blob spec, shell=False)
        [git_bin, "show", spec],
        cwd=repo_root,
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        return None
    raw = proc.stdout
    if b"\x00" in raw[:_BINARY_SNIFF_BYTES]:
        return None
    return raw.decode("utf-8", errors="replace")


def _read_working_file(repo_root: Path, rel_path: str) -> str | None:
    if is_excluded_path(rel_path):
        return None
    candidate = (repo_root / rel_path).resolve()
    try:
        candidate.relative_to(repo_root.resolve())
    except ValueError:
        return None
    if not candidate.is_file():
        return None
    raw = candidate.read_bytes()
    if b"\x00" in raw[:_BINARY_SNIFF_BYTES]:
        return None
    return raw.decode("utf-8", errors="replace")


def prepare_commit_ingest(
    *,
    cwd: Path,
    commit_ref: str | None = None,
    staged: bool = False,
    user_note: str | None = None,
    paths: Sequence[str] | None = None,
    max_lines: int = DEFAULT_MAX_DIFF_LINES,
) -> PreparedCommitIngest:
    """Collect commit/staged diff and enforce 1st-layer local secret masking before HTTP."""
    validated_max_lines = validate_max_lines(max_lines)
    repo_root = _ensure_git_repo(cwd)
    repo_name = _detect_repo_name(repo_root)

    validated_paths: list[str] = []
    excluded_requested: list[str] = []
    if paths:
        if len(paths) > _MAX_PATH_FILTERS:
            raise CollectorError(
                f"--path 옵션은 최대 {_MAX_PATH_FILTERS}개까지 지정할 수 있습니다."
            )
        seen_paths: set[str] = set()
        for raw_p in paths:
            norm = validate_git_pathspec(raw_p, cwd=cwd, repo_root=repo_root)
            if is_excluded_path(norm):
                excluded_requested.append(norm)
                continue
            if norm not in seen_paths:
                seen_paths.add(norm)
                validated_paths.append(norm)
        if excluded_requested and not validated_paths:
            raise ExcludedOnlyError(
                "제외 대상 경로만 지정되어 전송을 중단했습니다.",
                excluded_files=excluded_requested,
            )

    pathspec_args = ["--", *validated_paths] if validated_paths else []

    commit_sha: str | None = None
    commit_message: str | None = None

    if staged:
        diff_proc = _run_git(
            ["diff", "--cached", "--unified=3", "--no-color", "--no-ext-diff", *pathspec_args],
            cwd=repo_root,
        )
        raw_diff = diff_proc.stdout
    else:
        target = validate_git_ref(commit_ref) if commit_ref else "HEAD"
        sha_proc = _run_git(["rev-parse", "--verify", f"{target}^{{commit}}"], cwd=repo_root)
        raw_commit_sha = sha_proc.stdout.strip()
        msg_proc = _run_git(["log", "-1", "--pretty=%B", raw_commit_sha], cwd=repo_root)
        raw_message = msg_proc.stdout.strip()
        if raw_message:
            masked_msg, _ = mask_secrets_in_text(raw_message)
            commit_message = masked_msg[:2000]
        diff_proc = _run_git(
            [
                "show",
                "--format=",
                "--patch",
                "--unified=3",
                "--no-color",
                "--no-ext-diff",
                raw_commit_sha,
                *pathspec_args,
            ],
            cwd=repo_root,
        )
        raw_diff = diff_proc.stdout

        if validated_paths:
            # Scope commit_sha per path set so path-filtered slices never collide with full commit
            digest = hashlib.sha256("\n".join(sorted(validated_paths)).encode("utf-8")).hexdigest()[
                :12
            ]
            commit_sha = f"{raw_commit_sha[:40]}-p-{digest}"
            path_tag = ", ".join(validated_paths[:3]) + (
                ", ..." if len(validated_paths) > 3 else ""
            )
            base_msg = commit_message or f"commit {raw_commit_sha[:8]}"
            commit_message = f"{base_msg} [paths: {path_tag}]"[:2000]
        else:
            commit_sha = raw_commit_sha

    if not raw_diff.strip():
        if validated_paths:
            raise EmptyDiffInfo(
                f"[INFO] 지정한 경로({', '.join(validated_paths)})에 변경 사항이 없습니다."
            )
        raise EmptyDiffInfo("[INFO] 변경 사항이 없습니다.")

    sanitized_diff, report = sanitize_diff(
        raw_diff,
        policy=SanitizePolicy(max_lines=validated_max_lines),
    )
    sanitized_diff, report = _cap_payload_chars(sanitized_diff, report)
    if not sanitized_diff.strip():
        if report.excluded_files:
            raise ExcludedOnlyError(
                "제외 파일만 포함되어 전송을 중단했습니다.",
                excluded_files=list(report.excluded_files),
            )
        raise EmptyDiffInfo("[INFO] 변경 사항이 없습니다.")

    parsed = parse_unified_diff(sanitized_diff)
    if parsed.files and all(f.is_binary or f.change_type == "deleted" for f in parsed.files):
        raise CollectorError(
            "바이너리 파일 또는 삭제된 파일만 포함되어 분석할 텍스트 diff가 없습니다."
        )

    git_blob_ref = "" if staged else (commit_sha.split("-p-", 1)[0] if commit_sha else "HEAD")
    source_lookup: dict[str, str] = {}
    for pf in parsed.files:
        if pf.is_binary or pf.change_type == "deleted" or is_excluded_path(pf.file_path):
            continue
        blob_spec = f":{pf.file_path}" if staged else f"{git_blob_ref}:{pf.file_path}"
        source_text = _read_git_blob(repo_root, blob_spec)
        if source_text is not None:
            source_lookup[pf.file_path] = source_text

    contexts = select_file_contexts_round_robin(
        extract_file_contexts(parsed, source_lookup),
        MAX_CONTEXT_SNIPPETS,
    )

    masked_note: str | None = None
    if user_note and user_note.strip():
        masked_note, _ = mask_secrets_in_text(user_note.strip())

    req = CommitIngestRequest(
        repo_name=repo_name,
        commit_sha=commit_sha,
        commit_message=commit_message,
        user_note=masked_note,
        diff_text=sanitized_diff,
        file_contexts=contexts,
        client_masking_report=report,
    )
    return PreparedCommitIngest(request=req, masking_report=report)


def _parse_target_spec(target_spec: str) -> tuple[str, int | None, int | None]:
    match = _LINE_RANGE_RE.match(target_spec.strip())
    if not match:
        return target_spec.strip(), None, None
    start = int(match.group("start"))
    end = int(match.group("end"))
    if start < 1 or end < start:
        raise CollectorError(f"유효하지 않은 줄 범위입니다: {target_spec}")
    return match.group("path"), start, end


def prepare_code_ingest(
    *,
    cwd: Path,
    target_spec: str | None = None,
    user_note: str | None = None,
    max_lines: int = DEFAULT_MAX_DIFF_LINES,
) -> PreparedCodeIngest:
    """Collect either a file[:start-end] snippet (works outside Git) or working-tree diff."""
    validated_max_lines = validate_max_lines(max_lines)
    masked_note: str | None = None
    if user_note and user_note.strip():
        masked_note, _ = mask_secrets_in_text(user_note.strip())

    if target_spec is None:
        repo_root = _ensure_git_repo(cwd)
        repo_name = _detect_repo_name(repo_root)

        has_head = _run_git(["rev-parse", "--verify", "HEAD"], cwd=repo_root, check=False)
        if has_head.returncode == 0:
            raw_diff = _run_git(
                ["diff", "HEAD", "--unified=3", "--no-color", "--no-ext-diff"],
                cwd=repo_root,
            ).stdout
        else:
            raw_diff = _run_git(
                ["diff", "--unified=3", "--no-color", "--no-ext-diff"],
                cwd=repo_root,
            ).stdout

        if not raw_diff.strip():
            raise EmptyDiffInfo("[INFO] 변경 사항이 없습니다.")

        sanitized_diff, report = sanitize_diff(
            raw_diff,
            policy=SanitizePolicy(max_lines=validated_max_lines),
        )
        sanitized_diff, report = _cap_payload_chars(sanitized_diff, report)
        if not sanitized_diff.strip():
            if report.excluded_files:
                raise ExcludedOnlyError(
                    "제외 파일만 포함되어 전송을 중단했습니다.",
                    excluded_files=list(report.excluded_files),
                )
            raise EmptyDiffInfo("[INFO] 변경 사항이 없습니다.")

        parsed = parse_unified_diff(sanitized_diff)
        source_lookup: dict[str, str] = {}
        for pf in parsed.files:
            if pf.is_binary or pf.change_type == "deleted" or is_excluded_path(pf.file_path):
                continue
            source_text = _read_working_file(repo_root, pf.file_path)
            if source_text is not None:
                source_lookup[pf.file_path] = source_text

        contexts = select_file_contexts_round_robin(
            extract_file_contexts(parsed, source_lookup),
            MAX_CONTEXT_SNIPPETS,
        )
        req = CodeIngestRequest(
            repo_name=repo_name,
            target_spec=None,
            user_note=masked_note,
            diff_or_code_text=sanitized_diff,
            file_contexts=contexts,
            client_masking_report=report,
        )
        return PreparedCodeIngest(request=req, masking_report=report)

    # Explicit file[:start-end] mode — allowed outside Git repositories (PRD 5.1)
    path_str, start_line, end_line = _parse_target_spec(target_spec)
    file_path = Path(path_str)
    resolved = file_path.resolve() if file_path.is_absolute() else (cwd / file_path).resolve()

    # Check exclusion against both the user-supplied relative string AND the basename
    if is_excluded_path(path_str) or is_excluded_path(resolved.name):
        raise ExcludedOnlyError(
            f"민감/제외 대상 파일({path_str})은 전송할 수 없습니다.",
            excluded_files=[path_str],
        )

    if not resolved.is_file():
        raise CollectorError(f"파일을 찾을 수 없습니다: {path_str}")

    if resolved.stat().st_size > _MAX_LOCAL_FILE_BYTES:
        raise CollectorError(
            f"파일 크기가 허용 상한(5MB)을 초과합니다: {path_str}"
        )

    raw_bytes = resolved.read_bytes()
    if b"\x00" in raw_bytes[:_BINARY_SNIFF_BYTES]:
        raise CollectorError(f"바이너리 파일은 분석할 수 없습니다: {path_str}")

    full_text = raw_bytes.decode("utf-8", errors="replace")
    all_lines = full_text.splitlines()
    if not all_lines:
        raise EmptyDiffInfo("[INFO] 변경 사항이 없습니다.")

    if start_line is not None and end_line is not None:
        if start_line > len(all_lines):
            raise CollectorError(
                f"시작 줄({start_line})이 파일 총 줄 수({len(all_lines)})를 초과합니다."
            )
        actual_end = min(end_line, len(all_lines))
        selected_text = "\n".join(all_lines[start_line - 1 : actual_end])
        snippet_start = start_line
        snippet_end = actual_end
    else:
        selected_text = full_text
        snippet_start = 1
        snippet_end = len(all_lines)

    # Display path: relative to cwd if inside cwd, otherwise basename
    try:
        display_path = resolved.relative_to(cwd.resolve()).as_posix()
    except ValueError:
        display_path = resolved.name

    sanitized_code, report = sanitize_code_text(
        selected_text,
        file_path=display_path,
        policy=SanitizePolicy(max_lines=validated_max_lines),
    )
    sanitized_code, report = _cap_payload_chars(sanitized_code, report)
    if not sanitized_code.strip():
        raise ExcludedOnlyError(
            f"민감/제외 대상 파일({display_path})은 전송할 수 없습니다.",
            excluded_files=list(report.excluded_files) or [display_path],
        )

    snippet_content = sanitized_code[:MAX_SNIPPET_CHARS]
    snippet = FileContextSnippet(
        file_path=display_path,
        language=detect_language(display_path),
        symbol_name=None,
        start_line=snippet_start,
        end_line=max(snippet_start, min(snippet_end, snippet_start + report.final_line_count - 1)),
        content=snippet_content,
    )

    repo_name_opt: str | None = None
    probe = _run_git(["rev-parse", "--show-toplevel"], cwd=cwd, check=False)
    if probe.returncode == 0 and probe.stdout.strip():
        repo_name_opt = _detect_repo_name(Path(probe.stdout.strip()))

    normalized_spec = (
        f"{display_path}:{snippet_start}-{snippet_end}"
        if start_line is not None
        else display_path
    )
    req = CodeIngestRequest(
        repo_name=repo_name_opt,
        target_spec=normalized_spec,
        user_note=masked_note,
        diff_or_code_text=sanitized_code,
        file_contexts=[snippet],
        client_masking_report=report,
    )
    return PreparedCodeIngest(request=req, masking_report=report)
