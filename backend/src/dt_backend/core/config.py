"""Application configuration loaded from environment variables."""

from functools import lru_cache
from typing import Literal

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    database_url: str = (
        "postgresql+asyncpg://deep_teaching:deep_teaching_dev@localhost:5433/deep_teaching"
    )
    test_database_url: str = (
        "postgresql+asyncpg://deep_teaching:deep_teaching_dev@localhost:5433/deep_teaching_test"
    )
    redis_url: str = "redis://localhost:6380/0"

    ai_api_base_url: str = "https://copa.codyssey.kr/v1"
    ai_api_key: str = ""
    ai_light_model: str = "gpt-5.4-mini"
    ai_strong_model: str = "gpt-5.5"
    ai_timeout_seconds: float = 45.0

    embedding_backend: str = "ollama"
    embedding_base_url: str = "http://localhost:11434"
    embedding_model: str = "bge-m3"
    embedding_dimension: int = 1024

    github_webhook_secret: str = ""
    github_api_token: str = ""
    github_webhook_owner_email: str = "owner@deep-teaching.local"

    cors_allowed_origins: str = "http://localhost:3000,http://127.0.0.1:3000"
    cookie_secure: bool = False
    demo_session_ttl_hours: int = 24
    demo_rate_limit_per_hour: int = 10
    demo_rate_limit_per_day: int = 30
    auth_rate_limit_per_15m: int = 15

    log_format: Literal["json", "console"] = "json"
    log_level: str = "INFO"

    def parsed_cors_origins(self) -> list[str]:
        return [o.strip().rstrip("/") for o in self.cors_allowed_origins.split(",") if o.strip()]


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
