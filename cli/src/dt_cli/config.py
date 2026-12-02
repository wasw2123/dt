"""CLI configuration loader (env vars + ~/.config/dt/config.toml) with URL validation."""

import os
import tomllib
from pathlib import Path
from urllib.parse import urlparse

from pydantic import BaseModel, Field, field_validator

DEFAULT_API_URL = "http://localhost:8000"
DEFAULT_CONFIG_PATH = Path.home() / ".config" / "dt" / "config.toml"


class CLIConfigError(ValueError):
    """Raised when CLI configuration or authentication token is missing or invalid."""


class CLIConfig(BaseModel):
    api_url: str = Field(default=DEFAULT_API_URL, min_length=1, max_length=512)
    api_token: str | None = Field(default=None, max_length=512)
    timeout_seconds: float = Field(default=60.0, gt=0.0, le=300.0)

    @field_validator("api_url")
    @classmethod
    def _validate_api_url(cls, value: str) -> str:
        cleaned = value.strip().rstrip("/")
        parsed = urlparse(cleaned)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise ValueError(
                "DT_API_URL은 http:// 또는 https://로 시작하는 유효한 URL이어야 합니다."
            )
        return cleaned

    def require_token(self) -> str:
        token = (self.api_token or "").strip()
        if not token:
            raise CLIConfigError(
                "API 토큰이 설정되지 않았습니다. "
                "환경 변수 DT_API_TOKEN을 설정하거나 "
                "~/.config/dt/config.toml에 api_token을 기록하세요."
            )
        return token


def _load_toml_config(config_path: Path) -> dict[str, object]:
    if not config_path.is_file():
        return {}
    try:
        raw = config_path.read_bytes()
        parsed = tomllib.loads(raw.decode("utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise CLIConfigError(f"CLI 설정 파일({config_path})을 읽을 수 없습니다: {exc}") from exc
    return parsed if isinstance(parsed, dict) else {}


def load_cli_config(
    *,
    api_url_override: str | None = None,
    api_token_override: str | None = None,
    config_path: Path | None = None,
) -> CLIConfig:
    """Resolve CLI config with priority: CLI flags > env vars > config file > defaults."""
    file_data = _load_toml_config(config_path or DEFAULT_CONFIG_PATH)

    file_url = file_data.get("api_url")
    file_token = file_data.get("api_token")
    file_timeout = file_data.get("timeout_seconds")

    resolved_url = (
        api_url_override
        or os.environ.get("DT_API_URL")
        or (str(file_url) if isinstance(file_url, str) and file_url.strip() else DEFAULT_API_URL)
    )
    resolved_token = (
        api_token_override
        or os.environ.get("DT_API_TOKEN")
        or (str(file_token) if isinstance(file_token, str) and file_token.strip() else None)
    )

    env_timeout = os.environ.get("DT_TIMEOUT_SECONDS")
    resolved_timeout = 60.0
    if env_timeout:
        try:
            resolved_timeout = float(env_timeout)
        except ValueError as exc:
            raise CLIConfigError("DT_TIMEOUT_SECONDS는 숫자여야 합니다.") from exc
    elif isinstance(file_timeout, (int, float)):
        resolved_timeout = float(file_timeout)

    try:
        return CLIConfig(
            api_url=resolved_url,
            api_token=resolved_token,
            timeout_seconds=resolved_timeout,
        )
    except ValueError as exc:
        raise CLIConfigError(str(exc)) from exc
