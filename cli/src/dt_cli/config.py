"""CLI configuration loader (env vars + ~/.config/dt/config.toml) with URL validation."""

import json
import os
import secrets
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


def resolve_config_path(config_path: Path | None = None) -> tuple[Path, bool]:
    """Return `(path, is_explicit)` for `--config-path` > `DT_CONFIG_PATH` > default."""
    if config_path is not None:
        return config_path.expanduser(), True
    env_config_path = (os.environ.get("DT_CONFIG_PATH") or "").strip()
    if env_config_path:
        return Path(env_config_path).expanduser(), True
    return DEFAULT_CONFIG_PATH, False


def _load_toml_config(config_path: Path, *, required: bool = False) -> dict[str, object]:
    if config_path.is_dir():
        raise CLIConfigError(f"CLI 설정 경로가 파일이 아니라 디렉터리입니다: {config_path}")
    if not config_path.exists():
        if required:
            raise CLIConfigError(f"지정한 CLI 설정 파일을 찾을 수 없습니다: {config_path}")
        return {}
    if not config_path.is_file():
        raise CLIConfigError(f"유효한 CLI 설정 파일이 아닙니다: {config_path}")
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
    resolved_config_path, is_explicit = resolve_config_path(config_path)
    file_data = _load_toml_config(resolved_config_path, required=is_explicit)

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


def save_cli_config(config: CLIConfig, *, config_path: Path | None = None) -> Path:
    """Persist CLI configuration atomically to TOML with strict owner-only 0600 permissions."""
    target = config_path or DEFAULT_CONFIG_PATH
    parent_existed = target.parent.exists()
    target.parent.mkdir(parents=True, exist_ok=True)
    if not parent_existed or target.parent.resolve() == DEFAULT_CONFIG_PATH.parent.resolve():
        try:
            os.chmod(target.parent, 0o700)
        except OSError:
            pass

    lines = [
        f"api_url = {json.dumps(config.api_url)}",
        f"timeout_seconds = {config.timeout_seconds}",
    ]
    if config.api_token and config.api_token.strip():
        lines.insert(1, f"api_token = {json.dumps(config.api_token.strip())}")

    content = "\n".join(lines) + "\n"
    tmp_path = target.parent / f".{target.name}.{secrets.token_hex(6)}.tmp"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = os.open(tmp_path, flags, 0o600)
    try:
        if hasattr(os, "fchmod"):
            os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, target)
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return target
