"""Telegram HTML notification formatter, whitelist guard, and rate-limited queue (FR-8, FR-10)."""

from __future__ import annotations

import asyncio
import contextlib
import html
import logging
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import Any
from zoneinfo import ZoneInfo

import httpx

from invoice_automation.db import DailySummaryData
from invoice_automation.schemas import DocumentScenario, InvoiceExtraction
from invoice_automation.validate import ZERO_DECIMAL_CURRENCIES

logger = logging.getLogger(__name__)

TELEGRAM_API_BASE = "https://api.telegram.org"
DEFAULT_RATE_LIMIT_SECONDS = 1.0
DEFAULT_RETRY_DELAYS: tuple[float, ...] = (2.0, 4.0, 8.0)
FAILURE_RATE_ALERT_THRESHOLD = 0.10

_ID_MONTHS: tuple[str, ...] = (
    "Jan",
    "Feb",
    "Mar",
    "Apr",
    "Mei",
    "Jun",
    "Jul",
    "Agu",
    "Sep",
    "Okt",
    "Nov",
    "Des",
)


class TelegramError(Exception):
    """Base exception for Telegram notification failures."""


class TelegramAuthorizationError(TelegramError):
    """Raised when attempting to send a message to a non-whitelisted chat ID."""


@dataclass(frozen=True)
class TelegramMessage:
    """Queued Telegram message payload."""

    chat_id: int
    text: str
    reply_markup: dict[str, Any] | None = None


@dataclass(frozen=True)
class FailedNotification:
    """Dead-letter record for notifications that exhausted all retry attempts."""

    message: TelegramMessage
    reason: str
    attempts: int


def escape_html(value: object) -> str:
    """Escape dynamic text safely for Telegram parse_mode=HTML."""
    return html.escape(str(value), quote=True)


def format_date_id(value: date) -> str:
    """Format a date into Indonesian short format, e.g. '10 Des 2026'."""
    month_name = _ID_MONTHS[value.month - 1]
    return f"{value.day} {month_name} {value.year}"


def format_due_date_id(due_date: date | None, *, today: date | None = None) -> str:
    """Format a due date with relative days indicator in Indonesian."""
    if due_date is None:
        return "-"
    ref_day = today or datetime.now(ZoneInfo("Asia/Jakarta")).date()
    formatted = format_date_id(due_date)
    delta_days = (due_date - ref_day).days
    if delta_days > 0:
        return f"{formatted} ({delta_days} hari lagi)"
    if delta_days == 0:
        return f"{formatted} (hari ini)"
    return f"{formatted} (terlambat {abs(delta_days)} hari)"


def format_currency_amount(amount: Decimal, currency: str) -> str:
    """Format a Decimal monetary amount without ever converting through float."""
    code = currency.strip().upper()
    sign = "-" if amount < Decimal("0") else ""
    abs_amount = abs(amount)

    if code in ZERO_DECIMAL_CURRENCIES:
        rounded = abs_amount.quantize(Decimal("1"), rounding=ROUND_HALF_UP)
        integer_part = f"{int(rounded):,}".replace(",", ".")
        return f"{sign}{integer_part}"

    rounded = abs_amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    whole, frac = f"{rounded:.2f}".split(".")
    whole_formatted = f"{int(whole):,}"
    return f"{sign}{whole_formatted}.{frac}"


def build_review_keyboard(invoice_id: int) -> dict[str, Any]:
    """Build InlineKeyboardMarkup for needs_review invoice actions."""
    return {
        "inline_keyboard": [
            [
                {"text": "✅ Setujui", "callback_data": f"review:approve:{invoice_id}"},
                {"text": "❌ Tolak", "callback_data": f"review:reject:{invoice_id}"},
                {"text": "✏️ Edit manual", "callback_data": f"review:edit:{invoice_id}"},
            ]
        ]
    }


def format_scenario_label(scenario: DocumentScenario) -> str:
    """Return a concise Indonesian display badge for a document scenario."""
    if scenario is DocumentScenario.RETAIL_REIMBURSEMENT:
        return "🧾 Reimbursement / Retail"
    return "🏢 B2B / Faktur"


def format_processed_message(
    extraction: InvoiceExtraction,
    *,
    today: date | None = None,
) -> str:
    """Format Telegram HTML message for a successfully processed invoice."""
    scenario_label = escape_html(format_scenario_label(extraction.document_type))
    vendor = escape_html(extraction.vendor_name)
    invoice_no = escape_html(extraction.invoice_number)
    inv_date_fmt = escape_html(
        format_date_id(extraction.invoice_date) if extraction.invoice_date is not None else "-"
    )
    due_date_fmt = escape_html(format_due_date_id(extraction.due_date, today=today))
    currency = escape_html(extraction.currency.upper())
    total_fmt = escape_html(format_currency_amount(extraction.total_amount, extraction.currency))
    item_count = len(extraction.line_items)
    confidence_pct = round(extraction.confidence * 100)

    return (
        "✅ <b>Invoice baru tersimpan</b>\n"
        f"<pre>Kategori   : {scenario_label}\n"
        f"Vendor     : {vendor}\n"
        f"No. Invoice: {invoice_no}\n"
        f"Tanggal    : {inv_date_fmt}\n"
        f"Jatuh tempo: {due_date_fmt}\n"
        f"Total      : {currency} {total_fmt}\n"
        f"Item       : {item_count}  |  Keyakinan: {confidence_pct}%</pre>"
    )


def format_needs_review_message(
    invoice_id: int | None,
    *,
    extraction: InvoiceExtraction | None,
    source_filename: str,
    reasons: Sequence[str],
    today: date | None = None,
) -> tuple[str, dict[str, Any] | None]:
    """Format Telegram HTML review alert with explicit reasons and inline buttons."""
    lines: list[str] = ["⚠️ <b>Invoice perlu review</b>"]

    if extraction is not None:
        scenario_label = escape_html(format_scenario_label(extraction.document_type))
        vendor = escape_html(extraction.vendor_name or "-")
        invoice_no = escape_html(extraction.invoice_number or "-")
        inv_date_fmt = escape_html(
            format_date_id(extraction.invoice_date) if extraction.invoice_date is not None else "-"
        )
        due_date_fmt = escape_html(format_due_date_id(extraction.due_date, today=today))
        currency = escape_html(extraction.currency.upper())
        total_fmt = escape_html(
            format_currency_amount(extraction.total_amount, extraction.currency)
        )
        confidence_pct = round(extraction.confidence * 100)
        lines.append(
            f"<pre>ID         : {invoice_id if invoice_id is not None else '-'}\n"
            f"Kategori   : {scenario_label}\n"
            f"File       : {escape_html(source_filename)}\n"
            f"Vendor     : {vendor}\n"
            f"No. Invoice: {invoice_no}\n"
            f"Tanggal    : {inv_date_fmt}\n"
            f"Jatuh tempo: {due_date_fmt}\n"
            f"Total      : {currency} {total_fmt}\n"
            f"Keyakinan  : {confidence_pct}%</pre>"
        )
    else:
        lines.append(
            f"<pre>ID  : {invoice_id if invoice_id is not None else '-'}\n"
            f"File: {escape_html(source_filename)}</pre>"
        )

    lines.append("<b>Alasan review:</b>")
    for reason in reasons:
        lines.append(f"• {escape_html(reason)}")

    reply_markup = build_review_keyboard(invoice_id) if invoice_id is not None else None
    return "\n".join(lines), reply_markup


def format_duplicate_message(
    *,
    source_filename: str,
    file_hash: str,
    duplicate_reason: str,
    existing_invoice_id: int | None = None,
) -> str:
    """Format Telegram HTML notice when a duplicate invoice is skipped."""
    existing_label = str(existing_invoice_id) if existing_invoice_id is not None else "-"
    return (
        "ℹ️ <b>Invoice duplikat dilewati</b>\n"
        f"<pre>File       : {escape_html(source_filename)}\n"
        f"Hash       : {escape_html(file_hash[:12])}...\n"
        f"ID Tercatat: {escape_html(existing_label)}</pre>\n"
        f"Alasan: {escape_html(duplicate_reason)}"
    )


def format_error_message(
    *,
    source_filename: str,
    file_hash: str,
    error_reason: str,
) -> str:
    """Format Telegram HTML error alert for corrupted/encrypted PDFs or failed processing."""
    return (
        "❌ <b>Pemrosesan invoice gagal</b>\n"
        f"<pre>File: {escape_html(source_filename)}\n"
        f"Hash: {escape_html(file_hash[:12])}...</pre>\n"
        f"Detail: {escape_html(error_reason)}"
    )


def format_daily_summary_message(
    summary: DailySummaryData,
    *,
    today: date | None = None,
) -> str:
    """Format the 08:00 WIB daily summary message in Indonesian HTML."""
    lines: list[str] = [
        f"📊 <b>Ringkasan Harian Invoice ({escape_html(format_date_id(summary.report_date))})</b>",
        f"Diproses kemarin : <b>{summary.processed_count}</b> invoice",
        f"Antrean review   : <b>{summary.needs_review_count}</b> invoice",
    ]

    if summary.totals_by_currency:
        lines.append("\n<b>Total per mata uang:</b>")
        for entry in summary.totals_by_currency:
            formatted_amt = format_currency_amount(entry.total_amount, entry.currency)
            lines.append(
                f"• {escape_html(entry.currency)} {escape_html(formatted_amt)} "
                f"({entry.invoice_count} invoice)"
            )
    else:
        lines.append("\n<b>Total per mata uang:</b> tidak ada invoice diproses")

    if summary.upcoming_due:
        lines.append("\n<b>Jatuh tempo ≤ 7 hari (maks. 10):</b>")
        for item in summary.upcoming_due[:10]:
            amt_fmt = format_currency_amount(item.total_amount, item.currency)
            due_fmt = format_due_date_id(item.due_date, today=today)
            lines.append(
                f"• {escape_html(item.vendor_name)} — {escape_html(item.invoice_number)} "
                f"({escape_html(item.currency)} {escape_html(amt_fmt)}, {escape_html(due_fmt)})"
            )
    else:
        lines.append("\n<b>Jatuh tempo ≤ 7 hari:</b> tidak ada")

    if (
        summary.total_last_hour > 0
        and summary.failure_rate_last_hour > FAILURE_RATE_ALERT_THRESHOLD
    ):
        pct = summary.failure_rate_last_hour * 100.0
        lines.append(
            "\n🚨 <b>ALERT ADMIN:</b> Tingkat kegagalan 1 jam terakhir "
            f"<b>{pct:.1f}%</b> ({summary.failed_last_hour}/{summary.total_last_hour} invoice)."
        )

    return "\n".join(lines)


class TelegramNotifier:
    """Async Telegram Bot API client with whitelist guard, per-chat rate limit, and retry queue."""

    def __init__(
        self,
        *,
        bot_token: str,
        allowed_chat_ids: Sequence[int],
        rate_limit_seconds: float = DEFAULT_RATE_LIMIT_SECONDS,
        retry_delays: Sequence[float] = DEFAULT_RETRY_DELAYS,
        timeout_seconds: float = 15.0,
        http_client: httpx.AsyncClient | None = None,
        sleep_fn: Callable[[float], Awaitable[None]] = asyncio.sleep,
        clock_fn: Callable[[], float] = time.monotonic,
        api_base_url: str = TELEGRAM_API_BASE,
    ) -> None:
        self._bot_token = bot_token
        self._allowed_chat_ids: tuple[int, ...] = tuple(dict.fromkeys(allowed_chat_ids))
        self._allowed_chat_set: frozenset[int] = frozenset(self._allowed_chat_ids)
        self._rate_limit_seconds = max(0.0, rate_limit_seconds)
        self._retry_delays = tuple(retry_delays)
        self._timeout_seconds = timeout_seconds
        self._api_base_url = api_base_url.rstrip("/")
        self._http_client = http_client
        self._owns_client = http_client is None
        self._sleep_fn = sleep_fn
        self._clock_fn = clock_fn

        self._queue: asyncio.Queue[TelegramMessage] = asyncio.Queue()
        self._last_sent_at: dict[int, float] = {}
        self._worker_task: asyncio.Task[None] | None = None
        self._dead_letters: list[FailedNotification] = []

    @property
    def allowed_chat_ids(self) -> tuple[int, ...]:
        """Return whitelisted Telegram chat IDs."""
        return self._allowed_chat_ids

    @property
    def dead_letters(self) -> list[FailedNotification]:
        """Return notifications that failed permanently after exhausting retries."""
        return list(self._dead_letters)

    def _get_client(self) -> httpx.AsyncClient:
        if self._http_client is None:
            self._http_client = httpx.AsyncClient(timeout=self._timeout_seconds)
            self._owns_client = True
        return self._http_client

    async def start(self) -> None:
        """Start the background delivery queue worker."""
        if self._worker_task is None or self._worker_task.done():
            self._worker_task = asyncio.create_task(self._worker_loop(), name="telegram-notifier")

    async def drain(self) -> None:
        """Wait until all currently queued notifications have been processed."""
        await self._queue.join()

    async def close(self) -> None:
        """Drain remaining notifications, stop background worker, and close owned HTTP client."""
        if self._worker_task is not None and not self._worker_task.done():
            await self._queue.join()
            self._worker_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._worker_task
        self._worker_task = None

        if self._http_client is not None and self._owns_client:
            await self._http_client.aclose()
            self._http_client = None

    async def __aenter__(self) -> TelegramNotifier:
        await self.start()
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        await self.close()

    def _ensure_chat_allowed(self, chat_id: int) -> None:
        if chat_id not in self._allowed_chat_set:
            raise TelegramAuthorizationError(
                f"Chat ID {chat_id} tidak terdaftar pada TELEGRAM_ALLOWED_CHAT_IDS"
            )

    async def enqueue(
        self,
        chat_id: int,
        text: str,
        *,
        reply_markup: dict[str, Any] | None = None,
    ) -> None:
        """Validate whitelist and enqueue a message for rate-limited async delivery."""
        self._ensure_chat_allowed(chat_id)
        await self._queue.put(
            TelegramMessage(chat_id=chat_id, text=text, reply_markup=reply_markup)
        )

    async def enqueue_to_allowed(
        self,
        text: str,
        *,
        reply_markup: dict[str, Any] | None = None,
    ) -> int:
        """Enqueue a notification for every whitelisted chat ID. Returns count enqueued."""
        for chat_id in self._allowed_chat_ids:
            await self._queue.put(
                TelegramMessage(chat_id=chat_id, text=text, reply_markup=reply_markup)
            )
        return len(self._allowed_chat_ids)

    async def notify_processed(
        self,
        extraction: InvoiceExtraction,
        *,
        today: date | None = None,
    ) -> int:
        """Enqueue processed invoice notification to all whitelisted chats."""
        text = format_processed_message(extraction, today=today)
        return await self.enqueue_to_allowed(text)

    async def notify_needs_review(
        self,
        invoice_id: int | None,
        *,
        extraction: InvoiceExtraction | None,
        source_filename: str,
        reasons: Sequence[str],
        today: date | None = None,
    ) -> int:
        """Enqueue needs_review notification with inline keyboard to all whitelisted chats."""
        text, markup = format_needs_review_message(
            invoice_id,
            extraction=extraction,
            source_filename=source_filename,
            reasons=reasons,
            today=today,
        )
        return await self.enqueue_to_allowed(text, reply_markup=markup)

    async def notify_duplicate(
        self,
        *,
        source_filename: str,
        file_hash: str,
        duplicate_reason: str,
        existing_invoice_id: int | None = None,
    ) -> int:
        """Enqueue duplicate notice to all whitelisted chats."""
        text = format_duplicate_message(
            source_filename=source_filename,
            file_hash=file_hash,
            duplicate_reason=duplicate_reason,
            existing_invoice_id=existing_invoice_id,
        )
        return await self.enqueue_to_allowed(text)

    async def notify_error(
        self,
        *,
        source_filename: str,
        file_hash: str,
        error_reason: str,
    ) -> int:
        """Enqueue processing failure alert to all whitelisted chats."""
        text = format_error_message(
            source_filename=source_filename,
            file_hash=file_hash,
            error_reason=error_reason,
        )
        return await self.enqueue_to_allowed(text)

    async def notify_daily_summary(
        self,
        summary: DailySummaryData,
        *,
        today: date | None = None,
    ) -> int:
        """Enqueue daily 08:00 WIB summary report to all whitelisted chats."""
        text = format_daily_summary_message(summary, today=today)
        return await self.enqueue_to_allowed(text)

    async def _enforce_rate_limit(self, chat_id: int) -> None:
        if self._rate_limit_seconds <= 0:
            return
        last_sent = self._last_sent_at.get(chat_id)
        if last_sent is None:
            return
        elapsed = self._clock_fn() - last_sent
        wait_seconds = self._rate_limit_seconds - elapsed
        if wait_seconds > 0:
            await self._sleep_fn(wait_seconds)

    async def send_message(self, message: TelegramMessage) -> bool:
        """Deliver a single Telegram message with rate limiting and exponential backoff retries.

        Returns True on delivery success, False when dead-lettered (never raises to caller).
        """
        try:
            self._ensure_chat_allowed(message.chat_id)
        except TelegramAuthorizationError as exc:
            logger.warning("Blocked notification to non-whitelisted chat_id=%s", message.chat_id)
            self._dead_letters.append(
                FailedNotification(message=message, reason=str(exc), attempts=0)
            )
            return False

        if not self._bot_token:
            reason = "TELEGRAM_BOT_TOKEN belum dikonfigurasi"
            logger.error("Cannot send Telegram notification: missing bot token")
            self._dead_letters.append(
                FailedNotification(message=message, reason=reason, attempts=0)
            )
            return False

        url = f"{self._api_base_url}/bot{self._bot_token}/sendMessage"
        payload: dict[str, Any] = {
            "chat_id": message.chat_id,
            "text": message.text,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        if message.reply_markup is not None:
            payload["reply_markup"] = message.reply_markup

        client = self._get_client()
        max_attempts = len(self._retry_delays) + 1
        last_reason = "Unknown Telegram error"

        for attempt in range(max_attempts):
            await self._enforce_rate_limit(message.chat_id)
            try:
                response = await client.post(url, json=payload)
                self._last_sent_at[message.chat_id] = self._clock_fn()
            except httpx.HTTPError as exc:
                last_reason = f"Network error: {type(exc).__name__}"
                if attempt < len(self._retry_delays):
                    delay = self._retry_delays[attempt]
                    logger.warning(
                        "Telegram network error; retrying",
                        extra={
                            "chat_id": message.chat_id,
                            "attempt": attempt + 1,
                            "backoff_seconds": delay,
                        },
                    )
                    await self._sleep_fn(delay)
                    continue
                break

            if response.status_code == 200:
                return True

            retryable = response.status_code == 429 or response.status_code >= 500
            last_reason = f"Telegram HTTP {response.status_code}"

            if retryable and attempt < len(self._retry_delays):
                delay = self._retry_delays[attempt]
                if response.status_code == 429:
                    try:
                        body = response.json()
                        retry_after = body.get("parameters", {}).get("retry_after")
                        if isinstance(retry_after, (int, float)) and retry_after > 0:
                            delay = max(delay, float(retry_after))
                    except ValueError:
                        pass
                logger.warning(
                    "Telegram API transient error; retrying",
                    extra={
                        "chat_id": message.chat_id,
                        "status_code": response.status_code,
                        "attempt": attempt + 1,
                        "backoff_seconds": delay,
                    },
                )
                await self._sleep_fn(delay)
                continue

            # Non-retryable 4xx error or retries exhausted.
            break

        logger.error(
            "Telegram notification failed permanently; moved to dead-letter",
            extra={
                "chat_id": message.chat_id,
                "attempts": min(attempt + 1, max_attempts),
                "reason": last_reason,
            },
        )
        self._dead_letters.append(
            FailedNotification(
                message=message,
                reason=last_reason,
                attempts=min(attempt + 1, max_attempts),
            )
        )
        return False

    async def _worker_loop(self) -> None:
        while True:
            message = await self._queue.get()
            try:
                await self.send_message(message)
            except Exception:
                logger.exception(
                    "Unexpected error while delivering Telegram notification",
                    extra={"chat_id": message.chat_id},
                )
            finally:
                self._queue.task_done()
