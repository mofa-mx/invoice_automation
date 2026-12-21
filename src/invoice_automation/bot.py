"""Interactive Telegram Bot poller for review buttons and commands (FR-7, FR-11)."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import re
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

import httpx

from invoice_automation.db import (
    DuplicateInvoiceError,
    InvoiceRepositoryProtocol,
    StoredInvoice,
)
from invoice_automation.notify import (
    TELEGRAM_API_BASE,
    build_review_keyboard,
    escape_html,
    format_currency_amount,
    format_date_id,
    format_scenario_label,
)
from invoice_automation.pdf import (
    PDF_MAGIC_BYTES,
    SUPPORTED_IMAGE_EXTENSIONS,
    SUPPORTED_IMAGE_MIME_TYPES,
    PDFError,
    convert_image_bytes_to_pdf,
)
from invoice_automation.schemas import DocumentScenario, InvoiceStatus
from invoice_automation.validate import parse_iso_date, validate_invoice_data

logger = logging.getLogger(__name__)

DEFAULT_POLL_TIMEOUT_SECONDS = 25
DEFAULT_ERROR_BACKOFF_SECONDS = 2.0
DEFAULT_MAX_FILE_BYTES = 20 * 1024 * 1024

_SAFE_FILENAME_RE = re.compile(r"[^A-Za-z0-9._-]+")
_B2B_CAPTION_TOKENS: frozenset[str] = frozenset({"b2b", "#b2b", "faktur", "#faktur", "b2b_invoice"})
_RETAIL_CAPTION_TOKENS: frozenset[str] = frozenset(
    {
        "reimbursement",
        "#reimbursement",
        "retail",
        "#retail",
        "struk",
        "#struk",
        "marketplace",
        "#marketplace",
        "retail_reimbursement",
    }
)

_FIELD_ALIASES: dict[str, str] = {
    "document_type": "document_type",
    "kategori": "document_type",
    "skenario": "document_type",
    "type": "document_type",
    "vendor": "vendor_name",
    "vendor_name": "vendor_name",
    "npwp": "vendor_tax_id",
    "tax_id": "vendor_tax_id",
    "vendor_tax_id": "vendor_tax_id",
    "no": "invoice_number",
    "nomor": "invoice_number",
    "invoice_number": "invoice_number",
    "tanggal": "invoice_date",
    "date": "invoice_date",
    "invoice_date": "invoice_date",
    "jatuh_tempo": "due_date",
    "due_date": "due_date",
    "currency": "currency",
    "mata_uang": "currency",
    "subtotal": "subtotal",
    "tax": "tax_amount",
    "pajak": "tax_amount",
    "ppn": "tax_amount",
    "tax_amount": "tax_amount",
    "fees": "additional_fees",
    "biaya": "additional_fees",
    "additional_fees": "additional_fees",
    "discount": "discount_amount",
    "diskon": "discount_amount",
    "discount_amount": "discount_amount",
    "rounding": "rounding_amount",
    "pembulatan": "rounding_amount",
    "rounding_amount": "rounding_amount",
    "total": "total_amount",
    "total_amount": "total_amount",
}

_DECIMAL_COLUMNS: frozenset[str] = frozenset(
    {
        "subtotal",
        "tax_amount",
        "additional_fees",
        "discount_amount",
        "rounding_amount",
        "total_amount",
    }
)
_DATE_COLUMNS: frozenset[str] = frozenset({"invoice_date", "due_date"})
_NULL_TOKENS: frozenset[str] = frozenset({"", "-", "null", "none", "kosong"})


class ManualEditParseError(ValueError):
    """Raised when a reviewer sends invalid key=value edit input."""


@dataclass(frozen=True)
class PendingEditSession:
    """Tracks an active manual-edit conversation for a whitelisted chat."""

    invoice_id: int
    original_message_id: int | None = None


def parse_scenario_from_caption(caption: str | None) -> DocumentScenario | None:
    """Detect optional B2B or retail scenario override from a Telegram photo/document caption."""
    if not caption:
        return None
    tokens = {tok.strip().lower() for tok in re.split(r"[\s,;]+", caption) if tok.strip()}
    if tokens & _B2B_CAPTION_TOKENS:
        return DocumentScenario.B2B_INVOICE
    if tokens & _RETAIL_CAPTION_TOKENS:
        return DocumentScenario.RETAIL_REIMBURSEMENT
    return None


def _sanitize_filename_stem(raw_name: str, *, fallback: str = "telegram_invoice") -> str:
    base_stem = Path(raw_name).stem.strip()
    cleaned = _SAFE_FILENAME_RE.sub("_", base_stem).strip("._-")
    if not cleaned:
        return fallback
    return cleaned[:80]


def _write_bytes_atomically_sync(target_path: Path, payload: bytes) -> Path:
    target_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target_path.parent / f".{target_path.name}.tmp"
    try:
        tmp_path.write_bytes(payload)
        os.replace(tmp_path, target_path)
    except Exception:
        with contextlib.suppress(OSError):
            tmp_path.unlink(missing_ok=True)
        raise
    return target_path


def parse_review_callback(callback_data: str) -> tuple[str, int] | None:
    """Parse callback data 'review:<action>:<invoice_id>' into (action, invoice_id)."""
    parts = callback_data.strip().split(":")
    if len(parts) != 3 or parts[0] != "review":
        return None
    action, raw_id = parts[1], parts[2]
    if action not in {"approve", "reject", "edit"}:
        return None
    try:
        invoice_id = int(raw_id)
    except ValueError:
        return None
    if invoice_id <= 0:
        return None
    return action, invoice_id


def _parse_decimal_input(raw_value: str, field_name: str) -> Decimal:
    cleaned = raw_value.strip().replace(",", "")
    if not cleaned:
        raise ManualEditParseError(f"Nilai '{field_name}' tidak boleh kosong.")
    try:
        dec = Decimal(cleaned)
    except InvalidOperation as exc:
        raise ManualEditParseError(
            f"Format angka untuk '{field_name}' tidak valid: '{raw_value}'. "
            "Gunakan angka biasa tanpa pemisah ribuan (mis. 68500 atau 125.50)."
        ) from exc
    if not dec.is_finite():
        raise ManualEditParseError(f"Nilai '{field_name}' harus angka berhingga.")
    if field_name == "additional_fees" and dec < Decimal("0"):
        raise ManualEditParseError("Nilai 'additional_fees' tidak boleh negatif.")
    return dec


def parse_manual_edit_input(text: str) -> dict[str, Any]:
    """Parse one or more 'field=value' lines submitted by a reviewer into DB column updates."""
    updates: dict[str, Any] = {}
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not lines:
        raise ManualEditParseError(
            "Input kosong. Gunakan format <code>field=nilai</code> (mis. <code>total=68500</code>)."
        )

    for line in lines:
        if "=" in line:
            raw_key, raw_value = line.split("=", 1)
        elif ":" in line:
            raw_key, raw_value = line.split(":", 1)
        else:
            raise ManualEditParseError(
                f"Baris tidak valid: '{line}'. Gunakan format <code>field=nilai</code>."
            )

        key_norm = raw_key.strip().lower().replace(" ", "_")
        column = _FIELD_ALIASES.get(key_norm)
        if column is None:
            supported = (
                "vendor, npwp, invoice_number, invoice_date, due_date, "
                "currency, subtotal, tax, fees, discount, rounding, total"
            )
            raise ManualEditParseError(
                f"Field '{raw_key.strip()}' tidak dikenal. Field tersedia: {supported}."
            )

        value_str = raw_value.strip()
        if column in _DECIMAL_COLUMNS:
            updates[column] = _parse_decimal_input(value_str, column)
        elif column in _DATE_COLUMNS:
            if value_str.lower() in _NULL_TOKENS:
                updates[column] = None
            else:
                try:
                    updates[column] = parse_iso_date(value_str)
                except ValueError as exc:
                    raise ManualEditParseError(
                        f"Format tanggal '{column}' tidak valid: '{value_str}'. "
                        "Gunakan format YYYY-MM-DD (mis. 2026-12-16)."
                    ) from exc
        elif column == "document_type":
            val_lower = value_str.lower()
            if val_lower in {"b2b", "b2b_invoice", "faktur"}:
                updates[column] = DocumentScenario.B2B_INVOICE.value
            elif val_lower in {"retail", "reimbursement", "retail_reimbursement", "marketplace"}:
                updates[column] = DocumentScenario.RETAIL_REIMBURSEMENT.value
            else:
                raise ManualEditParseError(
                    f"Kategori '{value_str}' tidak valid. "
                    "Gunakan 'b2b_invoice' atau 'retail_reimbursement'."
                )
        elif column == "currency":
            code = value_str.upper()
            if len(code) != 3 or not code.isascii() or not code.isalpha():
                raise ManualEditParseError(
                    f"Kode mata uang tidak valid: '{value_str}'. Gunakan 3 huruf ISO (mis. IDR)."
                )
            updates[column] = code
        elif column == "vendor_tax_id":
            updates[column] = None if value_str.lower() in _NULL_TOKENS else value_str
        else:
            if not value_str:
                raise ManualEditParseError(f"Nilai '{column}' tidak boleh kosong.")
            updates[column] = value_str

    return updates


def format_edit_prompt(invoice: StoredInvoice) -> str:
    """Format Indonesian HTML instructions showing current editable fields for an invoice."""
    inv_date = invoice.invoice_date.isoformat() if invoice.invoice_date is not None else "-"
    due_date = invoice.due_date.isoformat() if invoice.due_date is not None else "-"
    return (
        f"✏️ <b>Edit manual Invoice #{invoice.id}</b>\n"
        f"File: <code>{escape_html(invoice.source_filename)}</code>\n\n"
        "Kirim perubahan dengan format <code>field=nilai</code> (boleh beberapa baris):\n"
        f"<pre>kategori={escape_html(invoice.document_type.value)}\n"
        f"vendor={escape_html(invoice.vendor_name)}\n"
        f"npwp={escape_html(invoice.vendor_tax_id or '-')}\n"
        f"invoice_number={escape_html(invoice.invoice_number)}\n"
        f"invoice_date={escape_html(inv_date)}\n"
        f"due_date={escape_html(due_date)}\n"
        f"currency={escape_html(invoice.currency)}\n"
        f"subtotal={escape_html(invoice.subtotal)}\n"
        f"tax={escape_html(invoice.tax_amount)}\n"
        f"fees={escape_html(invoice.additional_fees)}\n"
        f"discount={escape_html(invoice.discount_amount)}\n"
        f"rounding={escape_html(invoice.rounding_amount)}\n"
        f"total={escape_html(invoice.total_amount)}</pre>\n"
        "Contoh: <code>invoice_date=2026-12-16</code> atau <code>total=68500</code>\n"
        "Kirim <code>/batal</code> untuk membatalkan."
    )


def _format_reviewer_name(user: dict[str, Any] | None) -> str:
    if not user:
        return "reviewer"
    username = user.get("username")
    if isinstance(username, str) and username.strip():
        return f"@{username.strip()}"
    first = str(user.get("first_name") or "").strip()
    last = str(user.get("last_name") or "").strip()
    full = f"{first} {last}".strip()
    return full or "reviewer"


def _stored_invoice_to_validation_dict(invoice: StoredInvoice) -> dict[str, Any]:
    return {
        "document_type": invoice.document_type,
        "vendor_name": invoice.vendor_name,
        "vendor_tax_id": invoice.vendor_tax_id,
        "invoice_number": invoice.invoice_number,
        "invoice_date": invoice.invoice_date,
        "due_date": invoice.due_date,
        "currency": invoice.currency,
        "subtotal": invoice.subtotal,
        "tax_amount": invoice.tax_amount,
        "additional_fees": invoice.additional_fees,
        "discount_amount": invoice.discount_amount,
        "rounding_amount": invoice.rounding_amount,
        "total_amount": invoice.total_amount,
        "line_items": list(invoice.line_items),
        "confidence": invoice.confidence,
    }


def _format_invoice_brief_html(invoice: StoredInvoice) -> str:
    inv_date_fmt = (
        format_date_id(invoice.invoice_date) if isinstance(invoice.invoice_date, date) else "-"
    )
    total_fmt = format_currency_amount(invoice.total_amount, invoice.currency)
    return (
        f"<pre>ID         : {invoice.id}\n"
        f"Kategori   : {escape_html(format_scenario_label(invoice.document_type))}\n"
        f"Vendor     : {escape_html(invoice.vendor_name)}\n"
        f"No. Invoice: {escape_html(invoice.invoice_number)}\n"
        f"Tanggal    : {escape_html(inv_date_fmt)}\n"
        f"Total      : {escape_html(invoice.currency)} {escape_html(total_fmt)}\n"
        f"Status     : {escape_html(invoice.status.value)}</pre>"
    )


class TelegramReviewBot:
    """Async Telegram Bot long-polling loop handling review inline buttons and commands."""

    def __init__(
        self,
        *,
        bot_token: str,
        allowed_chat_ids: Sequence[int],
        repository: InvoiceRepositoryProtocol,
        inbox_dir: Path | None = None,
        max_file_bytes: int = DEFAULT_MAX_FILE_BYTES,
        on_pdf_saved: Callable[[Path], Awaitable[None]] | None = None,
        http_client: httpx.AsyncClient | None = None,
        poll_timeout_seconds: int = DEFAULT_POLL_TIMEOUT_SECONDS,
        error_backoff_seconds: float = DEFAULT_ERROR_BACKOFF_SECONDS,
        sleep_fn: Callable[[float], Awaitable[None]] = asyncio.sleep,
        api_base_url: str = TELEGRAM_API_BASE,
    ) -> None:
        self._bot_token = bot_token
        self._allowed_chat_set: frozenset[int] = frozenset(allowed_chat_ids)
        self._repository = repository
        self._inbox_dir = inbox_dir
        self._max_file_bytes = max_file_bytes
        self._on_pdf_saved = on_pdf_saved
        self._http_client = http_client
        self._owns_client = http_client is None
        self._poll_timeout_seconds = poll_timeout_seconds
        self._error_backoff_seconds = error_backoff_seconds
        self._sleep_fn = sleep_fn
        self._api_base_url = api_base_url.rstrip("/")

        self._offset: int | None = None
        self._pending_edits: dict[int, PendingEditSession] = {}
        self._poll_task: asyncio.Task[None] | None = None

    def _get_client(self) -> httpx.AsyncClient:
        if self._http_client is None:
            self._http_client = httpx.AsyncClient(timeout=float(self._poll_timeout_seconds) + 10.0)
            self._owns_client = True
        return self._http_client

    def _api_url(self, method: str) -> str:
        return f"{self._api_base_url}/bot{self._bot_token}/{method}"

    async def start(self) -> None:
        """Start the background Telegram getUpdates long-polling task."""
        if not self._bot_token or not self._allowed_chat_set:
            logger.warning(
                "TelegramReviewBot not started: missing TELEGRAM_BOT_TOKEN or "
                "TELEGRAM_ALLOWED_CHAT_IDS"
            )
            return
        if self._poll_task is None or self._poll_task.done():
            self._poll_task = asyncio.create_task(self._poll_loop(), name="telegram-review-bot")
            logger.info("Telegram review bot polling started")

    async def close(self) -> None:
        """Stop polling cleanly and close any owned HTTP client."""
        if self._poll_task is not None and not self._poll_task.done():
            self._poll_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._poll_task
        self._poll_task = None

        if self._http_client is not None and self._owns_client:
            await self._http_client.aclose()
            self._http_client = None

    async def _post_telegram(self, method: str, payload: dict[str, Any]) -> dict[str, Any] | None:
        client = self._get_client()
        try:
            response = await client.post(self._api_url(method), json=payload)
        except httpx.HTTPError as exc:
            logger.warning(
                "Telegram Bot API request failed for method=%s: %s",
                method,
                type(exc).__name__,
            )
            return None

        if response.status_code != 200:
            logger.warning(
                "Telegram Bot API method=%s returned HTTP %s",
                method,
                response.status_code,
            )
            return None

        try:
            body: Any = response.json()
        except ValueError:
            return None
        return body if isinstance(body, dict) else None

    async def _send_reply(
        self,
        chat_id: int,
        text: str,
        *,
        reply_markup: dict[str, Any] | None = None,
    ) -> None:
        if chat_id not in self._allowed_chat_set:
            return
        payload: dict[str, Any] = {
            "chat_id": chat_id,
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup
        await self._post_telegram("sendMessage", payload)

    async def _answer_callback(
        self,
        callback_query_id: str,
        *,
        text: str,
        show_alert: bool = False,
    ) -> None:
        await self._post_telegram(
            "answerCallbackQuery",
            {
                "callback_query_id": callback_query_id,
                "text": text,
                "show_alert": show_alert,
            },
        )

    async def _finalize_review_message(
        self,
        *,
        chat_id: int,
        message_id: int | None,
        original_text: str,
        status_footer_html: str,
    ) -> None:
        if message_id is None:
            return
        updated_text = f"{escape_html(original_text)}\n\n{status_footer_html}"
        await self._post_telegram(
            "editMessageText",
            {
                "chat_id": chat_id,
                "message_id": message_id,
                "text": updated_text,
                "parse_mode": "HTML",
                "reply_markup": {"inline_keyboard": []},
            },
        )

    async def poll_once(self) -> int:
        """Fetch one batch of Telegram updates and process them. Returns processed count."""
        payload: dict[str, Any] = {
            "timeout": self._poll_timeout_seconds,
            "allowed_updates": ["callback_query", "message"],
        }
        if self._offset is not None:
            payload["offset"] = self._offset

        body = await self._post_telegram("getUpdates", payload)
        if body is None or not body.get("ok"):
            return 0

        raw_updates = body.get("result")
        if not isinstance(raw_updates, list):
            return 0

        processed = 0
        for update in raw_updates:
            if not isinstance(update, dict):
                continue
            update_id = update.get("update_id")
            if isinstance(update_id, int):
                self._offset = update_id + 1
            await self.handle_update(update)
            processed += 1
        return processed

    async def handle_update(self, update: dict[str, Any]) -> None:
        """Process a single Telegram update object (callback_query or message)."""
        callback_query = update.get("callback_query")
        if isinstance(callback_query, dict):
            await self._handle_callback_query(callback_query)
            return

        message = update.get("message")
        if isinstance(message, dict):
            await self._handle_message(message)

    async def _handle_callback_query(self, callback: dict[str, Any]) -> None:
        callback_id = str(callback.get("id") or "")
        raw_message = callback.get("message")
        message: dict[str, Any] = raw_message if isinstance(raw_message, dict) else {}
        raw_chat = message.get("chat")
        chat: dict[str, Any] = raw_chat if isinstance(raw_chat, dict) else {}
        raw_chat_id = chat.get("id")
        if not isinstance(raw_chat_id, int):
            return

        if raw_chat_id not in self._allowed_chat_set:
            logger.warning("Ignored callback from non-whitelisted chat_id=%s", raw_chat_id)
            if callback_id:
                await self._answer_callback(callback_id, text="Akses ditolak.", show_alert=True)
            return

        data = str(callback.get("data") or "")
        parsed = parse_review_callback(data)
        if parsed is None:
            if callback_id:
                await self._answer_callback(callback_id, text="Aksi tidak dikenali.")
            return

        action, invoice_id = parsed
        raw_msg_id = message.get("message_id")
        message_id = raw_msg_id if isinstance(raw_msg_id, int) else None
        original_text = str(message.get("text") or f"Invoice #{invoice_id}")
        raw_from = callback.get("from")
        reviewer = escape_html(
            _format_reviewer_name(raw_from if isinstance(raw_from, dict) else None)
        )

        if action == "approve":
            approved = await self._repository.approve_invoice(invoice_id)
            if approved:
                self._pending_edits.pop(raw_chat_id, None)
                if callback_id:
                    await self._answer_callback(
                        callback_id, text=f"✅ Invoice #{invoice_id} disetujui"
                    )
                await self._finalize_review_message(
                    chat_id=raw_chat_id,
                    message_id=message_id,
                    original_text=original_text,
                    status_footer_html=(
                        f"✅ <b>Disetujui</b> oleh {reviewer} → status <code>processed</code>"
                    ),
                )
            else:
                if callback_id:
                    await self._answer_callback(
                        callback_id,
                        text=f"ℹ️ Invoice #{invoice_id} sudah tidak berstatus needs_review.",
                    )
                await self._finalize_review_message(
                    chat_id=raw_chat_id,
                    message_id=message_id,
                    original_text=original_text,
                    status_footer_html="ℹ️ <i>Invoice sudah diproses sebelumnya.</i>",
                )
            return

        if action == "reject":
            rejected = await self._repository.reject_invoice(invoice_id)
            if rejected:
                self._pending_edits.pop(raw_chat_id, None)
                if callback_id:
                    await self._answer_callback(
                        callback_id, text=f"❌ Invoice #{invoice_id} ditolak"
                    )
                await self._finalize_review_message(
                    chat_id=raw_chat_id,
                    message_id=message_id,
                    original_text=original_text,
                    status_footer_html=(
                        f"❌ <b>Ditolak</b> oleh {reviewer} → status <code>failed</code>"
                    ),
                )
            else:
                if callback_id:
                    await self._answer_callback(
                        callback_id,
                        text=f"ℹ️ Invoice #{invoice_id} sudah tidak berstatus needs_review.",
                    )
                await self._finalize_review_message(
                    chat_id=raw_chat_id,
                    message_id=message_id,
                    original_text=original_text,
                    status_footer_html="ℹ️ <i>Invoice sudah diproses sebelumnya.</i>",
                )
            return

        # action == "edit"
        invoice = await self._repository.get_invoice(invoice_id)
        if invoice is None:
            if callback_id:
                await self._answer_callback(
                    callback_id,
                    text=f"Invoice #{invoice_id} tidak ditemukan.",
                    show_alert=True,
                )
            return

        self._pending_edits[raw_chat_id] = PendingEditSession(
            invoice_id=invoice_id,
            original_message_id=message_id,
        )
        if callback_id:
            await self._answer_callback(
                callback_id,
                text=f"✏️ Kirim koreksi untuk Invoice #{invoice_id}",
            )
        await self._send_reply(raw_chat_id, format_edit_prompt(invoice))

    def _file_url(self, file_path: str) -> str:
        clean_path = file_path.lstrip("/")
        return f"{self._api_base_url}/file/bot{self._bot_token}/{clean_path}"

    async def _download_telegram_file(self, file_id: str) -> bytes | None:
        info = await self._post_telegram("getFile", {"file_id": file_id})
        if info is None or not info.get("ok"):
            return None
        result = info.get("result")
        if not isinstance(result, dict):
            return None
        file_path = result.get("file_path")
        if not isinstance(file_path, str) or not file_path.strip():
            return None

        client = self._get_client()
        try:
            response = await client.get(self._file_url(file_path))
        except httpx.HTTPError as exc:
            logger.warning("Failed downloading Telegram file: %s", type(exc).__name__)
            return None

        if response.status_code != 200:
            logger.warning("Telegram file download returned HTTP %s", response.status_code)
            return None
        return response.content

    async def _handle_attachment_message(self, chat_id: int, message: dict[str, Any]) -> None:
        if self._inbox_dir is None:
            await self._send_reply(
                chat_id,
                "⚠️ Penerimaan file langsung via Telegram belum dikonfigurasi.",
            )
            return

        max_mb = max(1, self._max_file_bytes // (1024 * 1024))
        raw_caption = message.get("caption")
        caption = raw_caption if isinstance(raw_caption, str) else None
        scenario = parse_scenario_from_caption(caption)

        file_id: str | None = None
        unique_id: str = "file"
        original_name: str = "telegram_invoice"
        image_filetype: str | None = None
        is_pdf = False
        reported_size: int | None = None

        raw_doc = message.get("document")
        raw_photos = message.get("photo")

        if isinstance(raw_doc, dict):
            file_id = str(raw_doc.get("file_id") or "").strip() or None
            unique_id = str(raw_doc.get("file_unique_id") or "doc").strip() or "doc"
            original_name = str(raw_doc.get("file_name") or f"doc_{unique_id}")
            mime_type = str(raw_doc.get("mime_type") or "").strip().lower()
            suffix = Path(original_name).suffix.lower()
            if isinstance(raw_doc.get("file_size"), int):
                reported_size = int(raw_doc["file_size"])

            if mime_type == "application/pdf" or suffix == ".pdf":
                is_pdf = True
            elif mime_type in SUPPORTED_IMAGE_MIME_TYPES:
                image_filetype = SUPPORTED_IMAGE_MIME_TYPES[mime_type]
            elif suffix in SUPPORTED_IMAGE_EXTENSIONS:
                image_filetype = "jpeg" if suffix in {".jpg", ".jpeg"} else suffix.lstrip(".")
            else:
                await self._send_reply(
                    chat_id,
                    "❌ <b>Format file tidak didukung.</b>\n"
                    f"Kirim file <b>PDF</b> atau <b>gambar invoice</b> (JPG, PNG, WEBP) "
                    f"maksimal {max_mb} MB.",
                )
                return
        elif isinstance(raw_photos, list) and raw_photos:
            # Telegram returns photo sizes ordered smallest -> largest; pick highest resolution.
            largest = raw_photos[-1]
            if isinstance(largest, dict):
                file_id = str(largest.get("file_id") or "").strip() or None
                unique_id = str(largest.get("file_unique_id") or "photo").strip() or "photo"
                original_name = f"photo_{unique_id}.jpg"
                image_filetype = "jpeg"
                if isinstance(largest.get("file_size"), int):
                    reported_size = int(largest["file_size"])

        if not file_id:
            return

        if reported_size is not None and reported_size > self._max_file_bytes:
            await self._send_reply(
                chat_id,
                f"❌ <b>File terlalu besar.</b> Batas maksimum adalah <b>{max_mb} MB</b>.",
            )
            return

        downloaded = await self._download_telegram_file(file_id)
        if downloaded is None:
            await self._send_reply(
                chat_id,
                "❌ Gagal mengunduh file dari Telegram. Silakan coba kirim ulang.",
            )
            return

        if len(downloaded) > self._max_file_bytes:
            await self._send_reply(
                chat_id,
                f"❌ <b>File terlalu besar.</b> Batas maksimum adalah <b>{max_mb} MB</b>.",
            )
            return

        pdf_bytes: bytes
        if is_pdf:
            if not downloaded.startswith(PDF_MAGIC_BYTES):
                await self._send_reply(
                    chat_id,
                    "❌ File yang dikirim bukan PDF yang valid (header bukan <code>%PDF-</code>).",
                )
                return
            pdf_bytes = downloaded
        else:
            try:
                pdf_bytes = await convert_image_bytes_to_pdf(
                    downloaded,
                    filetype=image_filetype or "jpeg",
                    max_bytes=self._max_file_bytes,
                )
            except PDFError as exc:
                await self._send_reply(
                    chat_id,
                    f"❌ <b>Gagal memproses gambar invoice:</b> {escape_html(exc)}",
                )
                return

        if len(pdf_bytes) > self._max_file_bytes:
            await self._send_reply(
                chat_id,
                f"❌ <b>Ukuran hasil PDF melebihi batas maksimum {max_mb} MB.</b>",
            )
            return

        target_dir = self._inbox_dir
        if scenario is DocumentScenario.B2B_INVOICE:
            target_dir = self._inbox_dir / "b2b"
        elif scenario is DocumentScenario.RETAIL_REIMBURSEMENT:
            target_dir = self._inbox_dir / "reimbursement"

        safe_stem = _sanitize_filename_stem(original_name)
        safe_uid = _sanitize_filename_stem(unique_id, fallback="tg")[:16]
        final_filename = f"tg_{safe_uid}_{safe_stem}.pdf"
        final_path = target_dir / final_filename

        await asyncio.to_thread(_write_bytes_atomically_sync, final_path, pdf_bytes)

        if self._on_pdf_saved is not None:
            await self._on_pdf_saved(final_path)

        scenario_text = (
            format_scenario_label(scenario) if scenario is not None else "Otomatis (auto-detect)"
        )
        source_kind = "PDF" if is_pdf else "Foto/Gambar → PDF"
        await self._send_reply(
            chat_id,
            "📥 <b>Invoice diterima dari Telegram</b>\n"
            f"<pre>File    : {escape_html(final_filename)}\n"
            f"Sumber  : {escape_html(source_kind)}\n"
            f"Kategori: {escape_html(scenario_text)}</pre>\n"
            "Sedang masuk antrean pemrosesan...",
        )

    async def _handle_message(self, message: dict[str, Any]) -> None:
        raw_chat = message.get("chat")
        chat: dict[str, Any] = raw_chat if isinstance(raw_chat, dict) else {}
        raw_chat_id = chat.get("id")
        if not isinstance(raw_chat_id, int) or raw_chat_id not in self._allowed_chat_set:
            return

        if "document" in message or "photo" in message:
            await self._handle_attachment_message(raw_chat_id, message)
            return

        raw_text = message.get("text")
        if not isinstance(raw_text, str):
            return
        text = raw_text.strip()
        if not text:
            return

        lower_cmd = text.split()[0].lower().split("@")[0]

        if lower_cmd in {"/start", "/help"}:
            await self._send_reply(
                raw_chat_id,
                "🤖 <b>Bot Otomasi Invoice</b>\n"
                "• Kirim langsung <b>file PDF</b> atau <b>foto/gambar</b> invoice (JPG/PNG/WEBP) "
                "ke chat ini untuk diproses otomatis.\n"
                "• Tambahkan caption opsional <code>#b2b</code> (invoice vendor/e-Faktur) atau "
                "<code>#reimbursement</code> (struk retail/marketplace).\n"
                "• Perintah: <code>/review</code>, <code>/status</code>, <code>/batal</code>.",
            )
            return

        if lower_cmd in {"/batal", "/cancel"}:
            if raw_chat_id in self._pending_edits:
                self._pending_edits.pop(raw_chat_id, None)
                await self._send_reply(raw_chat_id, "❎ Edit manual dibatalkan.")
            else:
                await self._send_reply(raw_chat_id, "Tidak ada sesi edit manual yang aktif.")
            return

        if lower_cmd == "/status":
            counts = await self._repository.get_status_counts()
            reply = (
                "📌 <b>Status Invoice</b>\n"
                f"<pre>processed    : {counts.get(InvoiceStatus.PROCESSED, 0)}\n"
                f"needs_review : {counts.get(InvoiceStatus.NEEDS_REVIEW, 0)}\n"
                f"failed       : {counts.get(InvoiceStatus.FAILED, 0)}</pre>"
            )
            await self._send_reply(raw_chat_id, reply)
            return

        if lower_cmd == "/review":
            pending = await self._repository.list_needs_review(limit=10)
            if not pending:
                await self._send_reply(raw_chat_id, "✅ Tidak ada invoice dalam antrean review.")
                return
            for inv in pending:
                await self._send_reply(
                    raw_chat_id,
                    f"⚠️ <b>Menunggu Review</b>\n{_format_invoice_brief_html(inv)}",
                    reply_markup=build_review_keyboard(inv.id),
                )
            return

        session = self._pending_edits.get(raw_chat_id)
        if session is None:
            return

        await self._apply_manual_edit(raw_chat_id, session, text)

    async def _apply_manual_edit(
        self,
        chat_id: int,
        session: PendingEditSession,
        text: str,
    ) -> None:
        try:
            updates = parse_manual_edit_input(text)
        except ManualEditParseError as exc:
            await self._send_reply(
                chat_id,
                f"⚠️ <b>Format edit belum valid:</b>\n{exc}\n\n"
                "Silakan kirim ulang atau ketik <code>/batal</code>.",
            )
            return

        try:
            updated = await self._repository.update_invoice_fields(session.invoice_id, updates)
        except DuplicateInvoiceError as exc:
            await self._send_reply(
                chat_id,
                f"❌ <b>Gagal menyimpan perubahan:</b> {escape_html(exc)}\n"
                "Silakan perbaiki atau ketik <code>/batal</code>.",
            )
            return

        if updated is None:
            self._pending_edits.pop(chat_id, None)
            await self._send_reply(
                chat_id,
                f"❌ Invoice #{session.invoice_id} tidak ditemukan.",
            )
            return

        # Re-run deterministic checks (skip LLM confidence threshold after human edit).
        validation = validate_invoice_data(
            _stored_invoice_to_validation_dict(updated),
            confidence_threshold=0.0,
        )
        self._pending_edits.pop(chat_id, None)

        if validation.is_valid:
            final_inv = (
                await self._repository.update_invoice_fields(
                    session.invoice_id,
                    {},
                    new_status=InvoiceStatus.PROCESSED,
                )
                or updated
            )
            await self._send_reply(
                chat_id,
                f"✅ <b>Invoice #{final_inv.id} diperbarui &amp; lolos validasi</b>\n"
                f"{_format_invoice_brief_html(final_inv)}",
            )
            return

        reasons_html = "\n".join(f"• {escape_html(reason)}" for reason in validation.reasons)
        await self._send_reply(
            chat_id,
            f"✏️ <b>Invoice #{updated.id} diperbarui, namun masih perlu review</b>\n"
            f"{_format_invoice_brief_html(updated)}\n"
            f"<b>Catatan validasi:</b>\n{reasons_html}\n\n"
            "Klik <b>Edit manual</b> untuk koreksi lanjutan atau <b>Setujui</b> "
            "bila data sudah benar.",
            reply_markup=build_review_keyboard(updated.id),
        )

    async def _poll_loop(self) -> None:
        while True:
            try:
                await self.poll_once()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Unexpected error in Telegram review bot polling loop")
                await self._sleep_fn(self._error_backoff_seconds)
