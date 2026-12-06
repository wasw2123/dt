"""Unit tests for dt_shared.sanitizer (exclusion, source-priority truncation, secret masking)."""

from dt_shared.sanitizer import (
    SanitizePolicy,
    detect_truncated_files_in_diff,
    file_priority_tier,
    is_excluded_path,
    mask_secrets_in_text,
    sanitize_code_text,
    sanitize_diff,
)
from dt_shared.schemas import DEFAULT_MAX_DIFF_LINES


def test_excluded_paths_cover_env_keys_locks_and_build_dirs() -> None:
    assert is_excluded_path(".env") is True
    assert is_excluded_path(".env.production") is True
    assert is_excluded_path("certs/server.pem") is True
    assert is_excluded_path("secrets/private.key") is True
    assert is_excluded_path("ssh/id_rsa_deploy") is True
    assert is_excluded_path("uv.lock") is True
    assert is_excluded_path("web/package-lock.json") is True
    assert is_excluded_path("web/node_modules/pkg/index.js") is True
    assert is_excluded_path("web/dist/app.js") is True
    assert is_excluded_path("static/vendor.min.js") is True

    assert is_excluded_path("backend/src/dt_backend/main.py") is False
    assert is_excluded_path("docker-compose.yml") is False


def test_mask_secrets_redacts_all_supported_credential_types_without_breaking_code() -> None:
    sample = "\n".join(
        [
            'DATABASE_URL = "postgresql+asyncpg://admin:Sup3rS3cret!@db.internal:5432/app"',
            'OPENAI_KEY = "sk-cody-live-abcdefghijklmnopqrstuvwxyz1234"',
            'GH_TOKEN = "ghp_1234567890abcdefghijklmnopqrstuvwx"',
            'AWS_ID = "AKIAIOSFODNN7EXAMPLE"',
            'headers = {"Authorization": "Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9"}',
            'jwt_secret = "my-ultra-secret-signing-key"',
            "+DB_PASSWORD=plain_env_secret_99",
            'contact = "yimiro.dev@example.com / 010-1234-5678"',
            "password_hash = hash_password(plain_password)",
            "token_usage = None",
        ]
    )

    masked, count = mask_secrets_in_text(sample)

    assert count >= 9
    assert "Sup3rS3cret!" not in masked
    assert "postgresql+asyncpg://admin:[REDACTED]@db.internal:5432/app" in masked
    assert "sk-cody-live-" not in masked
    assert "ghp_1234567890" not in masked
    assert "AKIAIOSFODNN7EXAMPLE" not in masked
    assert "Bearer [REDACTED_TOKEN]" in masked
    assert 'jwt_secret="[REDACTED]"' in masked.replace(" ", "")
    assert "+DB_PASSWORD=[REDACTED]" in masked
    assert "[REDACTED_EMAIL]" in masked
    assert "[REDACTED_PHONE]" in masked

    # Normal Python code expressions must remain intact for learning
    assert "password_hash = hash_password(plain_password)" in masked
    assert "token_usage = None" in masked


def test_sanitize_diff_strips_excluded_blocks_and_prioritizes_core_sources() -> None:
    blocks = [
        "diff --git a/.env b/.env\n"
        "new file mode 100644\n"
        "--- /dev/null\n"
        "+++ b/.env\n"
        "@@ -0,0 +1 @@\n"
        "+AI_API_KEY=sk-live-1234567890abcdefghij\n",
        "diff --git a/uv.lock b/uv.lock\n"
        "--- a/uv.lock\n"
        "+++ b/uv.lock\n"
        "@@ -1 +1,2 @@\n"
        "+revision = 2\n",
        "diff --git a/docs/README.md b/docs/README.md\n"
        "--- a/docs/README.md\n"
        "+++ b/docs/README.md\n"
        "@@ -1 +1,2 @@\n"
        "+Doc note\n",
        "diff --git a/tests/test_app.py b/tests/test_app.py\n"
        "--- a/tests/test_app.py\n"
        "+++ b/tests/test_app.py\n"
        "@@ -1 +1,2 @@\n"
        "+assert True\n",
        "diff --git a/docker-compose.yml b/docker-compose.yml\n"
        "--- a/docker-compose.yml\n"
        "+++ b/docker-compose.yml\n"
        "@@ -1 +1,2 @@\n"
        "+  redis: {}\n",
        "diff --git a/app/service.py b/app/service.py\n"
        "--- a/app/service.py\n"
        "+++ b/app/service.py\n"
        "@@ -1 +1,3 @@\n"
        "+async def run_query():\n"
        '+    api_secret = "top-secret-value"\n',
        "diff --git a/db/query.sql b/db/query.sql\n"
        "--- a/db/query.sql\n"
        "+++ b/db/query.sql\n"
        "@@ -1 +1,2 @@\n"
        "+SELECT * FROM users FOR UPDATE;\n",
    ]
    raw_diff = "".join(blocks)

    assert file_priority_tier("app/service.py") == 1
    assert file_priority_tier("db/query.sql") == 1
    assert file_priority_tier("docker-compose.yml") == 2
    assert file_priority_tier("tests/test_app.py") == 3
    assert file_priority_tier("docs/README.md") == 3

    sanitized, report = sanitize_diff(
        raw_diff,
        policy=SanitizePolicy(max_files=3, max_lines=300),
    )

    assert report.original_file_count == 7
    assert report.excluded_files == [".env", "uv.lock"]
    assert report.kept_file_count == 3
    # Tier 1 (.py, .sql) + Tier 2 (docker-compose.yml) kept; Tier 3 (README, tests) dropped
    assert set(report.dropped_by_file_limit) == {"docs/README.md", "tests/test_app.py"}
    assert "diff --git a/.env" not in sanitized
    assert "sk-live-1234567890abcdefghij" not in sanitized
    assert "diff --git a/app/service.py b/app/service.py" in sanitized
    assert "diff --git a/db/query.sql b/db/query.sql" in sanitized
    assert "diff --git a/docker-compose.yml b/docker-compose.yml" in sanitized
    assert "top-secret-value" not in sanitized
    assert report.masked_secret_count == 1


def test_sanitize_diff_places_tier1_before_tier3_when_line_limit_truncates() -> None:
    long_readme = "\n".join([f"+doc line {i}" for i in range(40)])
    raw_diff = (
        "diff --git a/README.md b/README.md\n"
        "--- a/README.md\n"
        "+++ b/README.md\n"
        "@@ -1,1 +1,40 @@\n"
        f"{long_readme}\n"
        "diff --git a/src/core.py b/src/core.py\n"
        "--- a/src/core.py\n"
        "+++ b/src/core.py\n"
        "@@ -1,1 +1,2 @@\n"
        "+def critical_logic(): return 42\n"
    )

    sanitized, report = sanitize_diff(
        raw_diff,
        policy=SanitizePolicy(max_files=10, max_lines=20),
    )

    assert report.truncated_lines is True
    assert report.final_line_count == 20
    # Tier 1 src/core.py appears first and survives line truncation!
    assert "def critical_logic(): return 42" in sanitized


def test_sanitize_code_text_blocks_excluded_file_and_masks_inline_secrets() -> None:
    blocked_text, blocked_report = sanitize_code_text(
        "SECRET_KEY=abcdef123456",
        file_path=".env.local",
    )
    assert blocked_text == ""
    assert blocked_report.kept_file_count == 0
    assert blocked_report.excluded_files == [".env.local"]

    code_text, code_report = sanitize_code_text(
        'def connect():\n    url = "redis://default:my_redis_pass@localhost:6379/0"\n',
        file_path="src/cache.py",
    )
    assert "my_redis_pass" not in code_text
    assert "redis://default:[REDACTED]@localhost:6379/0" in code_text
    assert code_report.masked_secret_count == 1


def test_dual_layer_sanitize_diff_is_strictly_idempotent_on_second_pass() -> None:
    """CLI sanitizes locally, then backend sanitizes again: pass 2 must change nothing."""
    raw_diff = (
        "diff --git a/src/auth.py b/src/auth.py\n"
        "--- a/src/auth.py\n"
        "+++ b/src/auth.py\n"
        "@@ -1,1 +1,5 @@\n"
        '+db_secret_url = "postgresql://admin:Sup3rS3cret!@db.local:5432/app"\n'
        '+bearer_token_header = "Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9"\n'
        '+api_key_note = "owner yimiro@example.com / sk-cody-live-1234567890abcdefghij"\n'
        '+plain_secret = "raw-secret-string"\n'
    )

    first_text, first_report = sanitize_diff(raw_diff)
    assert first_report.masked_secret_count >= 5
    # URL structure must be preserved even when assigned to a `*_secret_*` variable name
    assert "postgresql://admin:[REDACTED]@db.local:5432/app" in first_text
    assert "Bearer [REDACTED_TOKEN]" in first_text

    second_text, second_report = sanitize_diff(first_text)
    assert second_text == first_text
    assert second_report.masked_secret_count == 0


def _make_diff_block(path: str, body_lines: int) -> str:
    body = "\n".join(f"+line_{i} = '{path}:{i}'" for i in range(body_lines))
    return (
        f"diff --git a/{path} b/{path}\n"
        f"--- a/{path}\n"
        f"+++ b/{path}\n"
        f"@@ -1,0 +1,{body_lines} @@\n"
        f"{body}\n"
    )


def test_fair_share_truncation_preserves_all_tier1_files_and_is_idempotent() -> None:
    """Reproduce 4-file commit shape (233 / 73 / 468 / 195 lines): no late core file may vanish."""
    assert SanitizePolicy().max_lines == DEFAULT_MAX_DIFF_LINES == 1000

    raw_diff = "".join(
        [
            _make_diff_block("backend/api/auth.py", 233),
            _make_diff_block("backend/core/auth.py", 73),
            _make_diff_block("backend/services/demo_samples.py", 468),
            _make_diff_block("backend/services/rate_limiter.py", 195),
        ]
    )

    # Under default 1000-line cap, all 4 files fit completely (985 lines total)
    full_text, full_report = sanitize_diff(raw_diff)
    assert full_report.truncated_lines is False
    assert full_report.kept_file_count == 4
    assert full_report.truncated_files == []
    assert "diff --git a/backend/services/rate_limiter.py" in full_text

    # Under tighter 500-line cap, water-filling keeps small core/auth.py 100% intact
    # and guarantees late rate_limiter.py survives with fair-share budget instead of 0 lines
    capped_text, capped_report = sanitize_diff(
        raw_diff,
        policy=SanitizePolicy(max_files=10, max_lines=500),
    )
    assert capped_report.truncated_lines is True
    assert capped_report.final_line_count == 500
    assert capped_report.kept_file_count == 4
    assert capped_report.dropped_by_line_limit == []
    assert "backend/core/auth.py" not in capped_report.truncated_files
    assert set(capped_report.truncated_files) == {
        "backend/api/auth.py",
        "backend/services/demo_samples.py",
        "backend/services/rate_limiter.py",
    }
    assert "diff --git a/backend/services/rate_limiter.py" in capped_text
    assert "line_72 = 'backend/core/auth.py:72'" in capped_text
    assert set(detect_truncated_files_in_diff(capped_text)) == set(capped_report.truncated_files)

    # 2nd pass on already fair-share truncated diff must be strictly idempotent
    second_text, second_report = sanitize_diff(
        capped_text,
        policy=SanitizePolicy(max_files=10, max_lines=500),
    )
    assert second_text == capped_text
    assert second_report.truncated_lines is False
    assert second_report.masked_secret_count == 0


def test_tight_budget_drops_lower_tier_cleanly_and_reports_exact_kept_file_count() -> None:
    raw_diff = "".join(
        [
            _make_diff_block("src/core.py", 14),  # 18 lines total (Tier 1)
            _make_diff_block("README.md", 30),  # 34 lines total (Tier 3)
        ]
    )

    sanitized, report = sanitize_diff(
        raw_diff,
        policy=SanitizePolicy(max_files=10, max_lines=20),
    )

    # Tier 1 takes 18 lines; remaining 2 lines < MIN_LINES_PER_INCLUDED_FILE so README.md is dropped
    assert report.truncated_lines is True
    assert report.kept_file_count == 1
    assert report.dropped_by_line_limit == ["README.md"]
    assert "diff --git a/src/core.py" in sanitized
    assert "diff --git a/README.md" not in sanitized


def test_mask_secrets_redacts_empty_username_redis_url_and_dt_live_tokens_idempotently() -> None:
    sample = "\n".join(
        [
            'REDIS_URL = "redis://:ProdRedisPass99!@redis:6379/0"',
            'CACHE_URL = "rediss://:TlsCachePass88@cache.internal:6380/1"',
            "# accidental bare token: dt_live_AbCdEf1234567890_XyZ987654321",
        ]
    )
    masked, count = mask_secrets_in_text(sample)

    assert count >= 3
    assert "ProdRedisPass99!" not in masked
    assert "TlsCachePass88" not in masked
    assert "dt_live_AbCdEf1234567890_XyZ987654321" not in masked
    assert "redis://:[REDACTED]@redis:6379/0" in masked
    assert "rediss://:[REDACTED]@cache.internal:6380/1" in masked
    assert "[REDACTED_DT_TOKEN]" in masked

    # 2nd pass must be strictly idempotent with 0 further replacements
    masked_again, count_again = mask_secrets_in_text(masked)
    assert masked_again == masked
    assert count_again == 0
