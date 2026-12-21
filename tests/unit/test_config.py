"""Unit tests for application configuration (config.py)."""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from invoice_automation.config import Settings


def test_settings_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    for var in (
        "LLM_API_KEY",
        "GEMINI_API_KEY",
        "LLM_MODEL",
        "LLM_ESCALATION_MODEL",
        "DATABASE_URL",
        "TELEGRAM_BOT_TOKEN",
        "TELEGRAM_ALLOWED_CHAT_IDS",
        "INBOX_DIR",
        "MAX_PDF_MB",
        "MAX_PAGES",
        "DAILY_TOKEN_BUDGET",
    ):
        monkeypatch.delenv(var, raising=False)

    settings = Settings(_env_file=None)  # type: ignore[call-arg]
    assert settings.llm_model == "gemini-2.5-flash-lite"
    assert settings.llm_escalation_model is None
    assert settings.max_pdf_mb == 20
    assert settings.max_pdf_bytes == 20 * 1024 * 1024
    assert settings.max_pages == 10
    assert settings.confidence_threshold == 0.85
    assert settings.timezone == "Asia/Jakarta"
    assert settings.telegram_allowed_chat_ids == []


def test_settings_api_key_aliases_and_secret_masking(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("LLM_API_KEY", raising=False)
    monkeypatch.setenv("GEMINI_API_KEY", "super-secret-key-123")

    settings = Settings(_env_file=None)  # type: ignore[call-arg]
    assert settings.gemini_api_key == "super-secret-key-123"
    assert "super-secret-key-123" not in repr(settings)
    assert "super-secret-key-123" not in str(settings)

    monkeypatch.setenv("LLM_API_KEY", "primary-llm-key-456")
    settings_primary = Settings(_env_file=None)  # type: ignore[call-arg]
    assert settings_primary.gemini_api_key == "primary-llm-key-456"


@pytest.mark.parametrize(
    ("raw_value", "expected"),
    [
        ("", []),
        ("1001", [1001]),
        ("1001, -2002, 3003", [1001, -2002, 3003]),
        ("[1001, -2002]", [1001, -2002]),
    ],
)
def test_settings_parse_telegram_chat_ids(
    monkeypatch: pytest.MonkeyPatch,
    raw_value: str,
    expected: list[int],
) -> None:
    monkeypatch.setenv("TELEGRAM_ALLOWED_CHAT_IDS", raw_value)
    settings = Settings(_env_file=None)  # type: ignore[call-arg]
    assert settings.telegram_allowed_chat_ids == expected


def test_settings_blank_escalation_model_normalized_to_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("LLM_ESCALATION_MODEL", "   ")
    monkeypatch.setenv("INBOX_DIR", "/tmp/invoices")
    settings = Settings(_env_file=None)  # type: ignore[call-arg]
    assert settings.llm_escalation_model is None
    assert settings.inbox_dir == Path("/tmp/invoices")


def test_settings_invalid_timezone_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TIMEZONE", "Invalid/Nowhere")
    with pytest.raises(ValidationError):
        Settings(_env_file=None)  # type: ignore[call-arg]
