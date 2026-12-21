"""Application configuration loaded from environment variables."""

from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path
from typing import Annotated, Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import AliasChoices, Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict


class Settings(BaseSettings):
    """Runtime settings for invoice_automation loaded from environment variables."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        populate_by_name=True,
    )

    # LLM configuration
    llm_api_key: SecretStr = Field(
        default=SecretStr(""),
        validation_alias=AliasChoices("LLM_API_KEY", "GEMINI_API_KEY"),
    )
    llm_model: str = Field(default="gemini-2.5-flash-lite")
    llm_escalation_model: str | None = Field(default=None)
    llm_timeout_seconds: float = Field(default=60.0, gt=0)
    llm_max_retries: int = Field(default=3, ge=0)
    llm_retry_base_delay_seconds: float = Field(default=2.0, gt=0)
    confidence_threshold: float = Field(default=0.85, ge=0.0, le=1.0)
    daily_token_budget: int = Field(default=1_000_000, gt=0)

    # Database configuration
    database_url: SecretStr = Field(default=SecretStr(""))

    # Telegram configuration
    telegram_bot_token: SecretStr = Field(default=SecretStr(""))
    telegram_allowed_chat_ids: Annotated[list[int], NoDecode] = Field(default_factory=list)

    # Ingestion & PDF limits
    inbox_dir: Path = Field(default=Path("inbox"))
    max_pdf_mb: int = Field(default=20, gt=0)
    max_pages: int = Field(default=10, gt=0)

    # Scheduling timezone
    timezone: str = Field(default="Asia/Jakarta")

    @field_validator("llm_escalation_model", mode="before")
    @classmethod
    def _normalize_optional_model(cls, value: Any) -> Any:
        if isinstance(value, str):
            stripped = value.strip()
            return stripped or None
        return value

    @field_validator("telegram_allowed_chat_ids", mode="before")
    @classmethod
    def _parse_allowed_chat_ids(cls, value: Any) -> list[int]:
        if value is None or value == "":
            return []
        if isinstance(value, int) and not isinstance(value, bool):
            return [value]
        if isinstance(value, str):
            stripped = value.strip()
            if not stripped:
                return []
            if stripped.startswith("["):
                parsed = json.loads(stripped)
                if not isinstance(parsed, list):
                    raise ValueError("TELEGRAM_ALLOWED_CHAT_IDS JSON must be a list of integers")
                return [int(item) for item in parsed]
            return [int(part.strip()) for part in stripped.split(",") if part.strip()]
        if isinstance(value, (list, tuple, set)):
            return [int(item) for item in value]
        raise ValueError("Invalid TELEGRAM_ALLOWED_CHAT_IDS format")

    @field_validator("timezone")
    @classmethod
    def _validate_timezone(cls, value: str) -> str:
        # Fail fast if timezone identifier is invalid.
        try:
            ZoneInfo(value)
        except ZoneInfoNotFoundError as exc:
            raise ValueError(f"Timezone tidak valid: {value}") from exc
        return value

    @property
    def gemini_api_key(self) -> str:
        """Return raw API key string for SDK initialization without exposing it in repr/logs."""
        return self.llm_api_key.get_secret_value()

    @property
    def max_pdf_bytes(self) -> int:
        """Maximum allowed PDF file size in bytes."""
        return self.max_pdf_mb * 1024 * 1024

    @property
    def zone_info(self) -> ZoneInfo:
        """Resolved ZoneInfo object for scheduler and date formatting."""
        return ZoneInfo(self.timezone)


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return a cached Settings instance."""
    return Settings()
