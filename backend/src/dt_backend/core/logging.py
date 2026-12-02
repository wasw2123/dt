"""Structured JSON logging (structlog), X-Request-ID sanitization, and secret scrubbing."""

import logging
import re
import uuid
from collections.abc import MutableMapping
from typing import Literal

import structlog

from dt_shared.sanitizer import mask_secrets_in_text

REQUEST_ID_HEADER = "X-Request-ID"
_SAFE_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")

# Safe numeric/metric field names that legitimately contain the word "token"
_SAFE_TOKEN_METRIC_KEYS = frozenset(
    {
        "prompt_tokens",
        "completion_tokens",
        "total_tokens",
        "max_tokens",
        "max_completion_tokens",
        "previous_max_tokens",
        "bumped_max_tokens",
        "token_usage",
        "token_prefix",
    }
)
_SENSITIVE_KEY_FRAGMENTS = (
    "authorization",
    "cookie",
    "password",
    "passwd",
    "secret",
    "api_key",
    "token",
)


def sanitize_request_id(raw: str | None) -> str:
    """Validate inbound X-Request-ID against strict charset to prevent CRLF/log injection."""
    if raw is not None:
        cleaned = raw.strip()
        if _SAFE_REQUEST_ID_RE.fullmatch(cleaned):
            return cleaned
    return uuid.uuid4().hex


def _is_sensitive_key(key: str) -> bool:
    lowered = key.lower()
    if lowered in _SAFE_TOKEN_METRIC_KEYS:
        return False
    return any(fragment in lowered for fragment in _SENSITIVE_KEY_FRAGMENTS)


def scrub_sensitive_event_dict(
    _logger: object,
    _method_name: str,
    event_dict: MutableMapping[str, object],
) -> MutableMapping[str, object]:
    """Redact credential keys and mask leaked secret patterns in string log values."""
    for key in list(event_dict.keys()):
        if _is_sensitive_key(key):
            event_dict[key] = "[REDACTED]"
            continue
        val = event_dict[key]
        if isinstance(val, str) and val:
            masked, _ = mask_secrets_in_text(val)
            event_dict[key] = masked
    return event_dict


def configure_logging(
    *,
    log_format: Literal["json", "console"] = "json",
    log_level: str = "INFO",
) -> None:
    """Configure structlog with contextvars request_id binding, secret scrubbing, and renderer."""
    numeric_level = getattr(logging, log_level.upper(), logging.INFO)
    renderer: structlog.types.Processor = (
        structlog.processors.JSONRenderer(ensure_ascii=False)
        if log_format == "json"
        else structlog.dev.ConsoleRenderer()
    )
    structlog.configure(
        processors=[
            structlog.contextvars.merge_contextvars,
            structlog.stdlib.add_log_level,
            structlog.processors.TimeStamper(fmt="iso", utc=True),
            scrub_sensitive_event_dict,
            structlog.processors.format_exc_info,
            renderer,
        ],
        wrapper_class=structlog.make_filtering_bound_logger(numeric_level),
        context_class=dict,
        logger_factory=structlog.PrintLoggerFactory(),
        cache_logger_on_first_use=False,
    )
