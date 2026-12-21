"""Unit tests for Telegram HTML notification formatting, whitelist, rate-limit, and retries."""

from __future__ import annotations

import json
from datetime import date
from decimal import Decimal

import httpx
import pytest

from invoice_automation.db import CurrencyTotal, DailySummaryData, DueInvoiceItem
from invoice_automation.notify import (
    TelegramAuthorizationError,
    TelegramNotifier,
    format_currency_amount,
    format_daily_summary_message,
    format_due_date_id,
    format_needs_review_message,
    format_processed_message,
)
from invoice_automation.schemas import InvoiceExtraction, LineItem


def _sample_extraction(**overrides: object) -> InvoiceExtraction:
    base: dict[str, object] = {
        "vendor_name": "PT Maju <Jaya> & Co",
        "invoice_number": "INV/2026/<0142>",
        "invoice_date": date(2026, 12, 10),
        "due_date": date(2026, 12, 24),
        "currency": "IDR",
        "subtotal": Decimal("11216216"),
        "tax_amount": Decimal("1233784"),
        "discount_amount": Decimal("0"),
        "total_amount": Decimal("12450000"),
        "line_items": [
            LineItem(
                description="Jasa Konsultasi",
                quantity=Decimal("1"),
                unit_price=Decimal("11216216"),
                amount=Decimal("11216216"),
            )
        ],
        "confidence": 0.97,
    }
    base.update(overrides)
    return InvoiceExtraction.model_validate(base)


def test_currency_and_date_formatting() -> None:
    assert format_currency_amount(Decimal("12450000"), "IDR") == "12.450.000"
    assert format_currency_amount(Decimal("1234.5"), "USD") == "1,234.50"
    assert format_due_date_id(date(2026, 12, 24), today=date(2026, 12, 15)) == (
        "24 Des 2026 (9 hari lagi)"
    )
    assert format_due_date_id(date(2026, 12, 15), today=date(2026, 12, 15)) == (
        "15 Des 2026 (hari ini)"
    )
    assert format_due_date_id(date(2026, 12, 12), today=date(2026, 12, 15)) == (
        "12 Des 2026 (terlambat 3 hari)"
    )
    assert format_due_date_id(None) == "-"


def test_html_escaping_in_processed_and_review_messages() -> None:
    extraction = _sample_extraction()
    processed_html = format_processed_message(extraction, today=date(2026, 12, 15))
    assert "PT Maju &lt;Jaya&gt; &amp; Co" in processed_html
    assert "INV/2026/&lt;0142&gt;" in processed_html
    assert "IDR 12.450.000" in processed_html
    assert "Keyakinan: 97%" in processed_html

    review_html, markup = format_needs_review_message(
        42,
        extraction=extraction,
        source_filename="inv_<bad>&1.pdf",
        reasons=["Total tidak cocok: <selisih> IDR 5.000"],
        today=date(2026, 12, 15),
    )
    assert "inv_&lt;bad&gt;&amp;1.pdf" in review_html
    assert "Total tidak cocok: &lt;selisih&gt; IDR 5.000" in review_html
    assert markup is not None
    buttons = markup["inline_keyboard"][0]
    assert [b["callback_data"] for b in buttons] == [
        "review:approve:42",
        "review:reject:42",
        "review:edit:42",
    ]


def test_daily_summary_message_includes_alert_over_10_percent() -> None:
    summary = DailySummaryData(
        report_date=date(2026, 12, 14),
        processed_count=5,
        totals_by_currency=[
            CurrencyTotal(currency="IDR", total_amount=Decimal("25000000"), invoice_count=4),
            CurrencyTotal(currency="USD", total_amount=Decimal("1250.50"), invoice_count=1),
        ],
        upcoming_due=[
            DueInvoiceItem(
                id=1,
                vendor_name="Vendor <A> & B",
                invoice_number="INV-1",
                due_date=date(2026, 12, 18),
                currency="IDR",
                total_amount=Decimal("5000000"),
            )
        ],
        needs_review_count=2,
        failed_last_hour=2,
        total_last_hour=10,
    )
    msg = format_daily_summary_message(summary, today=date(2026, 12, 15))
    assert "14 Des 2026" in msg
    assert "IDR 25.000.000" in msg
    assert "USD 1,250.50" in msg
    assert "Vendor &lt;A&gt; &amp; B" in msg
    assert "ALERT ADMIN" in msg
    assert "20.0%" in msg


async def test_notifier_whitelist_rate_limit_and_retry_backoff() -> None:
    sent_payloads: list[dict[str, object]] = []
    sleeps: list[float] = []
    current_clock = 100.0
    attempts_by_text: dict[str, int] = {}

    def fake_clock() -> float:
        return current_clock

    async def fake_sleep(seconds: float) -> None:
        nonlocal current_clock
        sleeps.append(seconds)
        current_clock += seconds

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        text = str(body["text"])
        attempts_by_text[text] = attempts_by_text.get(text, 0) + 1
        if text == "flaky" and attempts_by_text[text] <= 2:
            return httpx.Response(502, json={"ok": False})
        if text == "always-fail":
            return httpx.Response(500, json={"ok": False})
        sent_payloads.append(body)
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 1}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        notifier = TelegramNotifier(
            bot_token="secret-bot-token",
            allowed_chat_ids=[1001],
            rate_limit_seconds=1.0,
            retry_delays=(2.0, 4.0, 8.0),
            http_client=client,
            sleep_fn=fake_sleep,
            clock_fn=fake_clock,
        )
        async with notifier:
            with pytest.raises(TelegramAuthorizationError):
                await notifier.enqueue(9999, "unauthorized")

            await notifier.enqueue(1001, "msg-1")
            await notifier.enqueue(1001, "msg-2")
            await notifier.enqueue(1001, "flaky")
            await notifier.enqueue(1001, "always-fail")
            await notifier.drain()

    assert [p["text"] for p in sent_payloads] == ["msg-1", "msg-2", "flaky"]
    assert all(p["parse_mode"] == "HTML" for p in sent_payloads)
    # 1.0s rate limit before msg-2, 1.0s before flaky, then 2.0s & 4.0s retry backoff,
    # then 1.0s before always-fail, then 2.0s, 4.0s, 8.0s retry backoff.
    assert 2.0 in sleeps
    assert 4.0 in sleeps
    assert 8.0 in sleeps
    assert len(notifier.dead_letters) == 1
    assert notifier.dead_letters[0].message.text == "always-fail"
    assert notifier.dead_letters[0].attempts == 4
