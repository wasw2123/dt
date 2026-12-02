"""Unit tests for M3.2 observability: X-Request-ID sanitization, log scrubbing, cost estimation."""

import json
import uuid

import pytest
import structlog

from dt_backend.core.logging import (
    configure_logging,
    sanitize_request_id,
    scrub_sensitive_event_dict,
)
from dt_backend.services.metrics_service import estimate_cost_usd


def test_sanitize_request_id_accepts_safe_ids_and_blocks_crlf_and_oversized_injection() -> None:
    assert sanitize_request_id("req-2026.12_02-abc") == "req-2026.12_02-abc"

    # Malicious CRLF header/log injection, spaces, script tags, empty, or >64 chars must be replaced
    for bad in (
        None,
        "",
        "   ",
        "req-1\r\nX-Injected: evil",
        "req-1\n{\"level\":\"info\",\"admin\":true}",
        "req with spaces",
        "<script>alert(1)</script>",
        "a" * 65,
    ):
        cleaned = sanitize_request_id(bad)
        assert cleaned != bad
        # Replacement is a fresh 32-char UUID4 hex
        assert len(cleaned) == 32
        uuid.UUID(hex=cleaned)


def test_scrub_sensitive_event_dict_redacts_credentials_while_preserving_token_metrics() -> None:
    event: dict[str, object] = {
        "event": "llm_call_completed",
        "authorization": "Bearer dt_live_supersecret1234567890",
        "api_key": "sk-cody-live-1234567890abcdef",
        "user_password": "plain-password-123",
        "cookie": "dt_session=raw_cookie_value",
        "error": (
            "Failed connecting to postgresql://admin:SuperPass99@db:5432/app "
            "with sk-cody-live-1234567890abcdef"
        ),
        # Safe numeric metric keys must NOT be redacted
        "prompt_tokens": 1200,
        "completion_tokens": 350,
        "total_tokens": 1550,
        "latency_ms": 842,
    }

    scrubbed = scrub_sensitive_event_dict(None, "info", event)
    assert scrubbed["authorization"] == "[REDACTED]"
    assert scrubbed["api_key"] == "[REDACTED]"
    assert scrubbed["user_password"] == "[REDACTED]"
    assert scrubbed["cookie"] == "[REDACTED]"
    assert "SuperPass99" not in str(scrubbed["error"])
    assert "sk-cody-live-" not in str(scrubbed["error"])
    assert "[REDACTED]" in str(scrubbed["error"])
    assert "[REDACTED_API_KEY]" in str(scrubbed["error"])
    assert scrubbed["prompt_tokens"] == 1200
    assert scrubbed["completion_tokens"] == 350
    assert scrubbed["total_tokens"] == 1550
    assert scrubbed["latency_ms"] == 842


def test_configure_logging_json_emits_valid_json_with_bound_request_id(
    capsys: pytest.CaptureFixture[str],
) -> None:
    configure_logging(log_format="json", log_level="INFO")
    structlog.contextvars.clear_contextvars()
    structlog.contextvars.bind_contextvars(request_id="req-trace-99")
    try:
        log = structlog.get_logger("test.obs")
        log.info(
            "http_request_completed",
            path="/api/v1/me",
            status_code=200,
            duration_ms=14,
            secret_token="never-leak-this",
            prompt_tokens=42,
        )
    finally:
        structlog.contextvars.clear_contextvars()

    out = capsys.readouterr().out.strip()
    parsed = json.loads(out)
    assert parsed["event"] == "http_request_completed"
    assert parsed["request_id"] == "req-trace-99"
    assert parsed["level"] == "info"
    assert parsed["duration_ms"] == 14
    assert parsed["secret_token"] == "[REDACTED]"
    assert "never-leak-this" not in out
    assert parsed["prompt_tokens"] == 42


def test_estimate_cost_usd_distinguishes_light_and_strong_tiers() -> None:
    mini_cost = estimate_cost_usd(
        "gpt-5.4-mini",
        prompt_tokens=1_000_000,
        completion_tokens=500_000,
    )
    strong_cost = estimate_cost_usd("gpt-5.5", prompt_tokens=1_000_000, completion_tokens=500_000)
    assert mini_cost == pytest.approx(0.40 + 0.80, abs=1e-6)
    assert strong_cost == pytest.approx(2.50 + 5.00, abs=1e-6)
    assert strong_cost > mini_cost
    assert estimate_cost_usd("gpt-5.5", prompt_tokens=0, completion_tokens=0) == 0.0
