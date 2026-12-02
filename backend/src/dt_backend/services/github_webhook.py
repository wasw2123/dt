"""GitHub Webhook HMAC-SHA256 verification, push payload parsing, and SSRF-safe commit fetcher."""

import hashlib
import hmac
import re
from dataclasses import dataclass
from typing import Protocol
from urllib.parse import urlparse

import httpx
from pydantic import BaseModel, ConfigDict, Field

_SIGNATURE_RE = re.compile(r"^sha256=[0-9a-fA-F]{64}$")
_GITHUB_REPO_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9._-]{0,99})/[A-Za-z0-9._-]{1,100}$")
_GITHUB_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")
_GITHUB_COMMIT_PATH_RE = re.compile(
    r"^/(?P<owner>[A-Za-z0-9][A-Za-z0-9._-]{0,99})/"
    r"(?P<repo>[A-Za-z0-9._-]{1,100})/commit/(?P<sha>[0-9a-fA-F]{7,40})/?$"
)

MAX_COMMITS_PER_PUSH = 10
MAX_WEBHOOK_BODY_BYTES = 1_048_576  # 1 MiB
MAX_COMMIT_DIFF_BYTES = 524_288  # 512 KiB streamed cap


class GitHubWebhookValidationError(ValueError):
    """Raised when a GitHub webhook payload, repo name, SHA, or commit URL is invalid."""


class GitHubFetchError(RuntimeError):
    """Raised when fetching commit diff from GitHub API fails or is blocked."""


class _GitHubRepositoryPayload(BaseModel):
    model_config = ConfigDict(extra="ignore")
    full_name: str = Field(min_length=3, max_length=205)


class _GitHubCommitPayload(BaseModel):
    model_config = ConfigDict(extra="ignore")
    id: str = Field(min_length=7, max_length=40)
    message: str = ""
    distinct: bool = True


class GitHubPushPayload(BaseModel):
    model_config = ConfigDict(extra="ignore")
    ref: str = ""
    repository: _GitHubRepositoryPayload
    commits: list[_GitHubCommitPayload] = Field(default_factory=list)


@dataclass(frozen=True)
class PushCommitTaskInput:
    repo_name: str
    commit_sha: str
    commit_message: str


class GitHubCommitFetcher(Protocol):
    async def fetch_commit_diff(self, repo_name: str, commit_sha: str) -> str: ...


def verify_github_signature(
    raw_body: bytes,
    signature_header: str | None,
    secret: str,
) -> bool:
    """Verify GitHub `X-Hub-Signature-256` using constant-time HMAC-SHA256 (fail-closed)."""
    if not secret or not signature_header:
        return False
    cleaned_sig = signature_header.strip()
    if not _SIGNATURE_RE.fullmatch(cleaned_sig):
        return False
    digest = hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    expected = f"sha256={digest}"
    return hmac.compare_digest(expected, cleaned_sig.lower())


def validate_github_repo_name(repo_name: str) -> str:
    cleaned = repo_name.strip()
    if ".." in cleaned or not _GITHUB_REPO_RE.fullmatch(cleaned):
        raise GitHubWebhookValidationError(f"유효하지 않은 GitHub 저장소 이름입니다: {repo_name!r}")
    return cleaned


def validate_github_commit_sha(commit_sha: str) -> str:
    cleaned = commit_sha.strip()
    if not _GITHUB_SHA_RE.fullmatch(cleaned):
        raise GitHubWebhookValidationError(f"유효하지 않은 커밋 SHA 형식입니다: {commit_sha!r}")
    return cleaned.lower()


def parse_public_github_commit_url(raw_url: str) -> tuple[str, str]:
    """Strictly parse `https://github.com/{owner}/{repo}/commit/{sha}` without SSRF."""
    cleaned = raw_url.strip()
    parsed = urlparse(cleaned)
    if parsed.scheme != "https":
        raise GitHubWebhookValidationError("공개 GitHub 커밋 URL은 https://만 허용됩니다.")
    if parsed.hostname != "github.com" or parsed.port is not None:
        raise GitHubWebhookValidationError("github.com 호스트의 공개 커밋 URL만 허용됩니다.")
    if parsed.username is not None or parsed.password is not None:
        raise GitHubWebhookValidationError("URL에 자격증명을 포함할 수 없습니다.")

    match = _GITHUB_COMMIT_PATH_RE.fullmatch(parsed.path)
    if not match:
        raise GitHubWebhookValidationError(
            "올바른 GitHub 커밋 URL 형식이 아닙니다 (예: https://github.com/owner/repo/commit/<sha>)."
        )
    owner = match.group("owner")
    repo = match.group("repo").removesuffix(".git")
    repo_name = validate_github_repo_name(f"{owner}/{repo}")
    sha = validate_github_commit_sha(match.group("sha"))
    return repo_name, sha


def extract_push_commits(payload: GitHubPushPayload) -> list[PushCommitTaskInput]:
    """Validate and deduplicate distinct commits from a push webhook (bounded to prevent DoS)."""
    repo_name = validate_github_repo_name(payload.repository.full_name)
    seen_shas: set[str] = set()
    extracted: list[PushCommitTaskInput] = []

    for commit in payload.commits:
        if not commit.distinct:
            continue
        sha = validate_github_commit_sha(commit.id)
        if sha in seen_shas:
            continue
        seen_shas.add(sha)
        extracted.append(
            PushCommitTaskInput(
                repo_name=repo_name,
                commit_sha=sha,
                commit_message=commit.message.strip()[:2000],
            )
        )
        if len(extracted) >= MAX_COMMITS_PER_PUSH:
            break

    return extracted


class HttpxGitHubCommitFetcher:
    """SSRF-hardened GitHub API commit diff fetcher pinned strictly to api.github.com."""

    def __init__(
        self,
        *,
        api_token: str = "",
        timeout_seconds: float = 20.0,
        max_bytes: int = MAX_COMMIT_DIFF_BYTES,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self._api_token = api_token.strip()
        self._timeout = timeout_seconds
        self._max_bytes = max_bytes
        self._http_client = http_client

    async def fetch_commit_diff(self, repo_name: str, commit_sha: str) -> str:
        safe_repo = validate_github_repo_name(repo_name)
        safe_sha = validate_github_commit_sha(commit_sha)
        url = f"https://api.github.com/repos/{safe_repo}/commits/{safe_sha}"

        headers = {
            "Accept": "application/vnd.github.v3.diff",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "deep-teaching/0.1.0",
        }
        if self._api_token:
            headers["Authorization"] = f"Bearer {self._api_token}"

        owns_client = self._http_client is None
        client = self._http_client or httpx.AsyncClient(
            timeout=self._timeout,
            follow_redirects=False,
        )
        try:
            async with client.stream("GET", url, headers=headers) as response:
                if response.status_code != 200:
                    raise GitHubFetchError(
                        f"GitHub 커밋 diff 조회에 실패했습니다 (HTTP {response.status_code})."
                    )
                chunks: list[bytes] = []
                total = 0
                async for chunk in response.aiter_bytes():
                    if not chunk:
                        continue
                    remaining = self._max_bytes - total
                    if remaining <= 0:
                        break
                    chunks.append(chunk[:remaining])
                    total += min(len(chunk), remaining)
                    if total >= self._max_bytes:
                        break
                return b"".join(chunks).decode("utf-8", errors="replace")
        except httpx.HTTPError as exc:
            raise GitHubFetchError(
                f"GitHub API 통신 오류가 발생했습니다: {exc.__class__.__name__}"
            ) from exc
        finally:
            if owns_client:
                await client.aclose()
