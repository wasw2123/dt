"""Unit tests for GitHub Webhook HMAC verification, SSRF guards, and Celery security config."""

import hashlib
import hmac

import httpx
import pytest

from dt_backend.services.github_webhook import (
    GitHubFetchError,
    GitHubPushPayload,
    GitHubWebhookValidationError,
    HttpxGitHubCommitFetcher,
    extract_push_commits,
    parse_public_github_commit_url,
    validate_github_commit_sha,
    validate_github_repo_name,
    verify_github_signature,
)
from dt_backend.worker.celery_app import build_celery_app


def _sign(body: bytes, secret: str) -> str:
    return "sha256=" + hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()


def test_verify_github_signature_constant_time_and_fail_closed() -> None:
    body = b'{"ref":"refs/heads/main"}'
    secret = "whsec_test_secret_123"
    valid_sig = _sign(body, secret)

    assert verify_github_signature(body, valid_sig, secret) is True
    assert verify_github_signature(body, valid_sig.upper().replace("SHA256=", "sha256="), secret)
    # Tampered body / wrong secret / missing / empty secret (fail-closed)
    assert verify_github_signature(body + b" ", valid_sig, secret) is False
    assert verify_github_signature(body, valid_sig, "wrong_secret") is False
    assert verify_github_signature(body, valid_sig, "") is False
    assert verify_github_signature(body, None, secret) is False
    assert verify_github_signature(body, "sha1=" + "a" * 40, secret) is False
    assert verify_github_signature(body, "sha256=short", secret) is False


@pytest.mark.parametrize(
    "bad_repo",
    [
        "../etc/passwd",
        "owner/repo..evil",
        "http://169.254.169.254/latest",
        "no_slash_repo",
        "-badowner/repo",
        "owner/repo with space",
    ],
)
def test_validate_github_repo_name_blocks_ssrf_and_traversal(bad_repo: str) -> None:
    with pytest.raises(GitHubWebhookValidationError):
        validate_github_repo_name(bad_repo)


@pytest.mark.parametrize("bad_sha", ["abc123", "zzzzzzz", "a1b2c3d/../x", "a" * 41])
def test_validate_github_commit_sha_rejects_invalid_values(bad_sha: str) -> None:
    with pytest.raises(GitHubWebhookValidationError):
        validate_github_commit_sha(bad_sha)


def test_parse_public_github_commit_url_accepts_valid_and_blocks_ssrf() -> None:
    repo, sha = parse_public_github_commit_url(
        "https://github.com/wasw2123/03-deep_teaching/commit/A1B2C3D4E5"
    )
    assert repo == "wasw2123/03-deep_teaching"
    assert sha == "a1b2c3d4e5"

    bad_urls = [
        "http://github.com/wasw2123/03-deep_teaching/commit/a1b2c3d4",
        "https://evil.example/wasw2123/03-deep_teaching/commit/a1b2c3d4",
        "https://github.com:8443/wasw2123/03-deep_teaching/commit/a1b2c3d4",
        "https://user:pass@github.com/wasw2123/03-deep_teaching/commit/a1b2c3d4",
        "https://169.254.169.254/latest/meta-data/iam",
        "https://github.com/wasw2123/03-deep_teaching/pull/12",
    ]
    for url in bad_urls:
        with pytest.raises(GitHubWebhookValidationError):
            parse_public_github_commit_url(url)


def test_extract_push_commits_deduplicates_skips_non_distinct_and_caps_push_bomb() -> None:
    commits = [
        {"id": "1111111", "message": "non distinct", "distinct": False},
        {"id": "2222222", "message": "first", "distinct": True},
        {"id": "2222222", "message": "duplicate", "distinct": True},
        *[
            {"id": f"{i:07x}", "message": f"commit {i}", "distinct": True}
            for i in range(0x3000000, 0x3000018)
        ],
    ]
    payload = GitHubPushPayload.model_validate(
        {
            "ref": "refs/heads/main",
            "repository": {"full_name": "wasw2123/03-deep_teaching"},
            "commits": commits,
        }
    )
    extracted = extract_push_commits(payload)
    assert len(extracted) == 10  # Hard DoS cap MAX_COMMITS_PER_PUSH
    assert extracted[0].commit_sha == "2222222"
    assert all(c.commit_sha != "1111111" for c in extracted)


async def test_github_fetcher_pins_host_caps_bytes_and_blocks_redirects() -> None:
    seen_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_urls.append(str(request.url))
        assert request.headers["Accept"] == "application/vnd.github.v3.diff"
        if request.url.path.endswith("/deadbeef"):
            return httpx.Response(302, headers={"Location": "http://169.254.169.254/meta"})
        return httpx.Response(200, content=b"+" + b"x" * 10_000)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler),
        follow_redirects=False,
    ) as client:
        fetcher = HttpxGitHubCommitFetcher(max_bytes=512, http_client=client)
        diff = await fetcher.fetch_commit_diff("wasw2123/demo", "a1b2c3d")
        assert len(diff) == 512
        assert seen_urls[0] == "https://api.github.com/repos/wasw2123/demo/commits/a1b2c3d"

        # Redirect (302) must NOT be followed (blocks redirect-based SSRF)
        with pytest.raises(GitHubFetchError, match="HTTP 302"):
            await fetcher.fetch_commit_diff("wasw2123/demo", "deadbeef")


def test_celery_app_enforces_json_only_serialization() -> None:
    app = build_celery_app("redis://localhost:6380/15")
    assert app.conf.task_serializer == "json"
    assert app.conf.result_serializer == "json"
    assert app.conf.accept_content == ["json"]
    assert "cleanup-expired-demo-users-hourly" in app.conf.beat_schedule
