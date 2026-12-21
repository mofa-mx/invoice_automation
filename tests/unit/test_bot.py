"""Unit tests for interactive Telegram review bot callbacks, manual edits, and commands."""

from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import pymupdf
import pytest

from invoice_automation.bot import (
    ManualEditParseError,
    TelegramReviewBot,
    parse_manual_edit_input,
    parse_review_callback,
    parse_scenario_from_caption,
)
from invoice_automation.db import (
    DailySummaryData,
    DuplicateInvoiceError,
    ReviewAction,
    SaveInvoiceResult,
    StoredInvoice,
)
from invoice_automation.schemas import DocumentScenario, InvoiceStatus, LineItem


class _FakeReviewRepo:
    def __init__(self, initial: list[StoredInvoice]) -> None:
        self.records: dict[int, StoredInvoice] = {inv.id: inv for inv in initial}

    async def find_by_file_hash(self, file_hash: str) -> int | None:
        return None

    async def save_invoice(self, **kwargs: Any) -> SaveInvoiceResult:
        raise NotImplementedError

    async def save_unparsed_invoice(self, **kwargs: Any) -> SaveInvoiceResult:
        raise NotImplementedError

    async def update_status(self, invoice_id: int, status: InvoiceStatus) -> bool:
        inv = self.records.get(invoice_id)
        if inv is None:
            return False
        self.records[invoice_id] = StoredInvoice(**{**inv.__dict__, "status": status})
        return True

    async def update_review_status(
        self,
        invoice_id: int,
        action: ReviewAction,
    ) -> InvoiceStatus | None:
        inv = self.records.get(invoice_id)
        if inv is None or inv.status is not InvoiceStatus.NEEDS_REVIEW:
            return None
        target = InvoiceStatus.PROCESSED if action is ReviewAction.APPROVE else InvoiceStatus.FAILED
        self.records[invoice_id] = StoredInvoice(**{**inv.__dict__, "status": target})
        return target

    async def approve_invoice(self, invoice_id: int) -> bool:
        return (await self.update_review_status(invoice_id, ReviewAction.APPROVE)) is not None

    async def reject_invoice(self, invoice_id: int) -> bool:
        return (await self.update_review_status(invoice_id, ReviewAction.REJECT)) is not None

    async def get_invoice(self, invoice_id: int) -> StoredInvoice | None:
        return self.records.get(invoice_id)

    async def update_invoice_fields(
        self,
        invoice_id: int,
        fields: Mapping[str, Any],
        *,
        new_status: InvoiceStatus | None = None,
    ) -> StoredInvoice | None:
        inv = self.records.get(invoice_id)
        if inv is None:
            return None
        updated = dict(inv.__dict__)
        updated.update(fields)
        if new_status is not None:
            updated["status"] = new_status
        for other_id, other in self.records.items():
            if (
                other_id != invoice_id
                and other.vendor_name == updated["vendor_name"]
                and other.invoice_number == updated["invoice_number"]
            ):
                raise DuplicateInvoiceError("Duplicate vendor/invoice_number")
        hydrated = StoredInvoice(**updated)
        self.records[invoice_id] = hydrated
        return hydrated

    async def list_needs_review(self, *, limit: int = 10) -> list[StoredInvoice]:
        return [inv for inv in self.records.values() if inv.status is InvoiceStatus.NEEDS_REVIEW][
            :limit
        ]

    async def get_status_counts(self) -> dict[InvoiceStatus, int]:
        counts = {
            InvoiceStatus.PROCESSED: 0,
            InvoiceStatus.NEEDS_REVIEW: 0,
            InvoiceStatus.FAILED: 0,
        }
        for inv in self.records.values():
            counts[inv.status] += 1
        return counts

    async def get_daily_summary(self, **kwargs: Any) -> DailySummaryData:
        raise NotImplementedError


def _stored_invoice(
    inv_id: int,
    *,
    invoice_date: date | None = date(2026, 12, 16),
    subtotal: Decimal = Decimal("58108"),
    tax_amount: Decimal = Decimal("6391"),
    total_amount: Decimal = Decimal("64500"),
    status: InvoiceStatus = InvoiceStatus.NEEDS_REVIEW,
) -> StoredInvoice:
    return StoredInvoice(
        id=inv_id,
        file_hash=str(inv_id) * 64,
        source_filename=f"inv_{inv_id}.pdf",
        document_type=DocumentScenario.RETAIL_REIMBURSEMENT,
        vendor_name="PT. SHANKARA SALASA BUANA",
        vendor_tax_id="128506009647000",
        invoice_number=f"INV-{inv_id}",
        invoice_date=invoice_date,
        due_date=None,
        currency="IDR",
        subtotal=subtotal,
        tax_amount=tax_amount,
        additional_fees=Decimal("0"),
        discount_amount=Decimal("0"),
        rounding_amount=Decimal("0"),
        total_amount=total_amount,
        confidence=0.95,
        status=status,
        raw_llm_json={},
        model_name="gemini-2.5-flash",
        created_at=datetime(2026, 12, 17, 10, 0, tzinfo=ZoneInfo("Asia/Jakarta")),
        line_items=(
            LineItem(
                description="ROMANO ZENITH50",
                quantity=Decimal("1"),
                unit_price=Decimal("64500"),
                amount=Decimal("64500"),
            ),
        ),
    )


def test_parse_review_callback_and_manual_edit_input() -> None:
    assert parse_review_callback("review:approve:12") == ("approve", 12)
    assert parse_review_callback("review:reject:7") == ("reject", 7)
    assert parse_review_callback("review:edit:3") == ("edit", 3)
    assert parse_review_callback("review:delete:3") is None
    assert parse_review_callback("invalid") is None

    parsed = parse_manual_edit_input(
        "vendor=PT Maju Jaya\n"
        "invoice_date=2026-12-16\n"
        "due_date=-\n"
        "subtotal: 61712\n"
        "ppn=6788\n"
        "fees=1324\n"
        "total=69824"
    )
    assert parsed == {
        "vendor_name": "PT Maju Jaya",
        "invoice_date": date(2026, 12, 16),
        "due_date": None,
        "subtotal": Decimal("61712"),
        "tax_amount": Decimal("6788"),
        "additional_fees": Decimal("1324"),
        "total_amount": Decimal("69824"),
    }

    with pytest.raises(ManualEditParseError):
        parse_manual_edit_input("unknown_field=123")
    with pytest.raises(ManualEditParseError):
        parse_manual_edit_input("invoice_date=16-12-2026")
    with pytest.raises(ManualEditParseError):
        parse_manual_edit_input("total=abc")


async def test_bot_handles_approve_reject_and_blocks_unauthorized_chat() -> None:
    repo = _FakeReviewRepo([_stored_invoice(1), _stored_invoice(2)])
    api_calls: list[tuple[str, dict[str, Any]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        method = request.url.path.rsplit("/", 1)[-1]
        body = json.loads(request.content.decode("utf-8"))
        api_calls.append((method, body))
        return httpx.Response(200, json={"ok": True, "result": True})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        bot = TelegramReviewBot(
            bot_token="secret-token",
            allowed_chat_ids=[1001],
            repository=repo,
            http_client=client,
        )

        # Unauthorized chat is rejected and never mutates DB.
        await bot.handle_update(
            {
                "update_id": 1,
                "callback_query": {
                    "id": "cb-unauth",
                    "from": {"username": "intruder"},
                    "message": {"message_id": 50, "chat": {"id": 9999}, "text": "Review"},
                    "data": "review:approve:1",
                },
            }
        )
        assert repo.records[1].status is InvoiceStatus.NEEDS_REVIEW

        # Whitelisted approve -> processed + clears buttons.
        await bot.handle_update(
            {
                "update_id": 2,
                "callback_query": {
                    "id": "cb-1",
                    "from": {"username": "finance_lead"},
                    "message": {"message_id": 51, "chat": {"id": 1001}, "text": "Invoice #1"},
                    "data": "review:approve:1",
                },
            }
        )
        assert repo.records[1].status is InvoiceStatus.PROCESSED

        # Whitelisted reject -> failed + clears buttons.
        await bot.handle_update(
            {
                "update_id": 3,
                "callback_query": {
                    "id": "cb-2",
                    "from": {"first_name": "Budi"},
                    "message": {"message_id": 52, "chat": {"id": 1001}, "text": "Invoice #2"},
                    "data": "review:reject:2",
                },
            }
        )
        assert repo.records[2].status is InvoiceStatus.FAILED

    edit_calls = [body for method, body in api_calls if method == "editMessageText"]
    assert len(edit_calls) == 2
    assert "Disetujui" in edit_calls[0]["text"]
    assert edit_calls[0]["reply_markup"] == {"inline_keyboard": []}
    assert "Ditolak" in edit_calls[1]["text"]


async def test_bot_manual_edit_revalidates_and_commands() -> None:
    # Invoice #10 is missing invoice_date -> after manual edit, becomes processed.
    repo = _FakeReviewRepo([_stored_invoice(10, invoice_date=None)])
    sent_messages: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        method = request.url.path.rsplit("/", 1)[-1]
        body = json.loads(request.content.decode("utf-8"))
        if method == "sendMessage":
            sent_messages.append(body)
        return httpx.Response(200, json={"ok": True, "result": True})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        bot = TelegramReviewBot(
            bot_token="secret-token",
            allowed_chat_ids=[1001],
            repository=repo,
            http_client=client,
        )

        # /review sends card with inline buttons.
        await bot.handle_update(
            {
                "update_id": 10,
                "message": {"chat": {"id": 1001}, "text": "/review"},
            }
        )
        assert "Menunggu Review" in sent_messages[-1]["text"]
        assert "reply_markup" in sent_messages[-1]

        # Click Edit manual -> receives edit prompt.
        await bot.handle_update(
            {
                "update_id": 11,
                "callback_query": {
                    "id": "cb-edit",
                    "from": {"username": "reviewer"},
                    "message": {"message_id": 60, "chat": {"id": 1001}, "text": "Review #10"},
                    "data": "review:edit:10",
                },
            }
        )
        assert "Edit manual Invoice #10" in sent_messages[-1]["text"]

        # Send valid correction -> DB updated and auto-promoted to processed!
        await bot.handle_update(
            {
                "update_id": 12,
                "message": {"chat": {"id": 1001}, "text": "invoice_date=2026-12-16"},
            }
        )
        assert repo.records[10].invoice_date == date(2026, 12, 16)
        assert repo.records[10].status is InvoiceStatus.PROCESSED
        assert "lolos validasi" in sent_messages[-1]["text"]

        # /status reports updated counts.
        await bot.handle_update(
            {
                "update_id": 13,
                "message": {"chat": {"id": 1001}, "text": "/status"},
            }
        )
        assert "processed    : 1" in sent_messages[-1]["text"]
        assert "needs_review : 0" in sent_messages[-1]["text"]


def _make_sample_image_bytes(fmt: str = "jpeg") -> bytes:
    doc = pymupdf.open()
    try:
        page = doc.new_page(width=200, height=200)
        page.insert_text((20, 100), "INVOICE PHOTO")
        return bytes(page.get_pixmap(dpi=72).tobytes(fmt))
    finally:
        doc.close()


def _make_sample_pdf_bytes() -> bytes:
    doc = pymupdf.open()
    try:
        page = doc.new_page()
        page.insert_text((72, 72), "TAX INVOICE B2B")
        return bytes(doc.tobytes())
    finally:
        doc.close()


def test_parse_scenario_from_caption() -> None:
    assert parse_scenario_from_caption("#b2b invoice PT Maju") is DocumentScenario.B2B_INVOICE
    assert parse_scenario_from_caption("Faktur pajak Des") is DocumentScenario.B2B_INVOICE
    assert (
        parse_scenario_from_caption("struk alfamart #reimbursement")
        is DocumentScenario.RETAIL_REIMBURSEMENT
    )
    assert parse_scenario_from_caption("nota shopee") is None
    assert parse_scenario_from_caption(None) is None


async def test_bot_receives_pdf_and_photo_uploads_with_validation(tmp_path: Path) -> None:
    inbox_dir = tmp_path / "inbox"
    repo = _FakeReviewRepo([])
    saved_paths: list[Path] = []
    sent_messages: list[dict[str, Any]] = []

    sample_pdf = _make_sample_pdf_bytes()
    sample_jpg = _make_sample_image_bytes("jpeg")
    sample_png = _make_sample_image_bytes("png")
    file_store: dict[str, bytes] = {
        "docs/faktur.pdf": sample_pdf,
        "photos/struk_hd.jpg": sample_jpg,
        "docs/receipt.png": sample_png,
        "docs/fake.pdf": b"NOT A REAL PDF",
    }
    id_to_path: dict[str, str] = {
        "fid-pdf": "docs/faktur.pdf",
        "fid-jpg-hd": "photos/struk_hd.jpg",
        "fid-png": "docs/receipt.png",
        "fid-fake": "docs/fake.pdf",
    }

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if "/file/bot" in path:
            rel = path.split("/file/botsecret-token/", 1)[-1]
            return httpx.Response(200, content=file_store[rel])
        method = path.rsplit("/", 1)[-1]
        body = json.loads(request.content.decode("utf-8"))
        if method == "getFile":
            fid = str(body["file_id"])
            return httpx.Response(200, json={"ok": True, "result": {"file_path": id_to_path[fid]}})
        if method == "sendMessage":
            sent_messages.append(body)
        return httpx.Response(200, json={"ok": True, "result": True})

    async def on_saved(path: Path) -> None:
        saved_paths.append(path)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        bot = TelegramReviewBot(
            bot_token="secret-token",
            allowed_chat_ids=[1001],
            repository=repo,
            inbox_dir=inbox_dir,
            max_file_bytes=5 * 1024 * 1024,
            on_pdf_saved=on_saved,
            http_client=client,
        )

        # 1. PDF upload with #b2b caption -> inbox/b2b/
        await bot.handle_update(
            {
                "update_id": 100,
                "message": {
                    "chat": {"id": 1001},
                    "caption": "#b2b",
                    "document": {
                        "file_id": "fid-pdf",
                        "file_unique_id": "uid1",
                        "file_name": "faktur_01.pdf",
                        "mime_type": "application/pdf",
                        "file_size": len(sample_pdf),
                    },
                },
            }
        )
        assert len(saved_paths) == 1
        assert saved_paths[0].parent == inbox_dir / "b2b"
        assert saved_paths[0].read_bytes().startswith(b"%PDF-")

        # 2. Photo upload (picks largest size) with #reimbursement -> inbox/reimbursement/
        await bot.handle_update(
            {
                "update_id": 101,
                "message": {
                    "chat": {"id": 1001},
                    "caption": "struk #reimbursement",
                    "photo": [
                        {"file_id": "fid-jpg-low", "file_unique_id": "u_low", "file_size": 100},
                        {
                            "file_id": "fid-jpg-hd",
                            "file_unique_id": "uid2",
                            "file_size": len(sample_jpg),
                        },
                    ],
                },
            }
        )
        assert len(saved_paths) == 2
        assert saved_paths[1].parent == inbox_dir / "reimbursement"
        assert saved_paths[1].read_bytes().startswith(b"%PDF-")

        # 3. PNG image document without caption -> inbox root (auto-detect)
        await bot.handle_update(
            {
                "update_id": 102,
                "message": {
                    "chat": {"id": 1001},
                    "document": {
                        "file_id": "fid-png",
                        "file_unique_id": "uid3",
                        "file_name": "receipt.png",
                        "mime_type": "image/png",
                        "file_size": len(sample_png),
                    },
                },
            }
        )
        assert len(saved_paths) == 3
        assert saved_paths[2].parent == inbox_dir

        # 4. Unsupported extension (.docx) rejected cleanly.
        await bot.handle_update(
            {
                "update_id": 103,
                "message": {
                    "chat": {"id": 1001},
                    "document": {
                        "file_id": "fid-docx",
                        "file_unique_id": "uid4",
                        "file_name": "notes.docx",
                        "mime_type": (
                            "application/vnd.openxmlformats-officedocument"
                            ".wordprocessingml.document"
                        ),
                        "file_size": 500,
                    },
                },
            }
        )
        assert "Format file tidak didukung" in sent_messages[-1]["text"]

        # 5. Oversized file rejected before download.
        await bot.handle_update(
            {
                "update_id": 104,
                "message": {
                    "chat": {"id": 1001},
                    "document": {
                        "file_id": "fid-big",
                        "file_unique_id": "uid5",
                        "file_name": "huge.pdf",
                        "mime_type": "application/pdf",
                        "file_size": 10 * 1024 * 1024,
                    },
                },
            }
        )
        assert "File terlalu besar" in sent_messages[-1]["text"]

        # 6. Spoofed PDF (invalid magic bytes) rejected.
        await bot.handle_update(
            {
                "update_id": 105,
                "message": {
                    "chat": {"id": 1001},
                    "document": {
                        "file_id": "fid-fake",
                        "file_unique_id": "uid6",
                        "file_name": "spoof.pdf",
                        "mime_type": "application/pdf",
                        "file_size": 14,
                    },
                },
            }
        )
        assert "bukan PDF yang valid" in sent_messages[-1]["text"]

        # 7. Unauthorized chat upload ignored completely.
        await bot.handle_update(
            {
                "update_id": 106,
                "message": {
                    "chat": {"id": 9999},
                    "document": {
                        "file_id": "fid-pdf",
                        "file_unique_id": "uid7",
                        "file_name": "evil.pdf",
                        "mime_type": "application/pdf",
                        "file_size": len(sample_pdf),
                    },
                },
            }
        )
        assert len(saved_paths) == 3
