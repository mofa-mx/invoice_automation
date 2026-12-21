"""Integration tests for the 4-worker async pipeline, notifier, and 08:00 WIB scheduler."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import pymupdf

from invoice_automation.bot import TelegramReviewBot
from invoice_automation.config import Settings
from invoice_automation.db import (
    CurrencyTotal,
    DailySummaryData,
    DueInvoiceItem,
    DuplicateInvoiceError,
    ReviewAction,
    SaveInvoiceResult,
    StoredInvoice,
)
from invoice_automation.extract import InvoiceExtractor
from invoice_automation.main import (
    InboxWatcher,
    InvoicePipeline,
    WorkerPool,
    resolve_scenario_from_path,
)
from invoice_automation.notify import TelegramNotifier
from invoice_automation.scheduler import DailySummaryScheduler
from invoice_automation.schemas import DocumentScenario, InvoiceExtraction, InvoiceStatus


def _build_pdf(pages: list[str], *, password: str | None = None) -> bytes:
    doc = pymupdf.open()
    try:
        for text in pages:
            page = doc.new_page()
            if text:
                page.insert_text((72, 72), text)
        if password is not None:
            return bytes(
                doc.tobytes(
                    encryption=pymupdf.PDF_ENCRYPT_AES_256,
                    user_pw=password,
                    owner_pw=f"{password}_owner",
                )
            )
        return bytes(doc.tobytes())
    finally:
        doc.close()


class _InMemoryTransactionalRepository:
    """In-memory repository faithfully enforcing DB unique constraints and daily summary queries."""

    def __init__(self, *, now_fn: Any = None) -> None:
        self._lock = asyncio.Lock()
        self._next_id = 1
        self._by_id: dict[int, StoredInvoice] = {}
        self._by_hash: dict[str, int] = {}
        self._by_vendor_number: dict[tuple[str, str], int] = {}
        self._now_fn = now_fn or (lambda: datetime.now(ZoneInfo("Asia/Jakarta")))

    @property
    def records(self) -> list[StoredInvoice]:
        return list(self._by_id.values())

    async def find_by_file_hash(self, file_hash: str) -> int | None:
        async with self._lock:
            return self._by_hash.get(file_hash)

    async def save_invoice(
        self,
        *,
        file_hash: str,
        source_filename: str,
        extraction: InvoiceExtraction,
        status: InvoiceStatus,
        raw_llm_json: str,
        model_name: str,
    ) -> SaveInvoiceResult:
        async with self._lock:
            if file_hash in self._by_hash:
                return SaveInvoiceResult(
                    invoice_id=None,
                    is_duplicate=True,
                    duplicate_reason="File PDF dengan hash SHA-256 yang sama sudah pernah diproses",
                    existing_invoice_id=self._by_hash[file_hash],
                )
            vendor_key = (extraction.vendor_name, extraction.invoice_number)
            if vendor_key in self._by_vendor_number:
                return SaveInvoiceResult(
                    invoice_id=None,
                    is_duplicate=True,
                    duplicate_reason=(
                        f"Invoice duplikat untuk vendor '{extraction.vendor_name}' "
                        f"dan nomor '{extraction.invoice_number}'"
                    ),
                    existing_invoice_id=self._by_vendor_number[vendor_key],
                )

            inv_id = self._next_id
            self._next_id += 1
            record = StoredInvoice(
                id=inv_id,
                file_hash=file_hash,
                source_filename=source_filename,
                document_type=extraction.document_type,
                vendor_name=extraction.vendor_name,
                vendor_tax_id=extraction.vendor_tax_id,
                invoice_number=extraction.invoice_number,
                invoice_date=extraction.invoice_date,
                due_date=extraction.due_date,
                currency=extraction.currency.upper(),
                subtotal=extraction.subtotal,
                tax_amount=extraction.tax_amount,
                additional_fees=extraction.additional_fees,
                discount_amount=extraction.discount_amount,
                rounding_amount=extraction.rounding_amount,
                total_amount=extraction.total_amount,
                confidence=extraction.confidence,
                status=status,
                raw_llm_json=json.loads(raw_llm_json) if raw_llm_json.strip() else {},
                model_name=model_name,
                created_at=self._now_fn(),
                line_items=tuple(extraction.line_items),
            )
            self._by_id[inv_id] = record
            self._by_hash[file_hash] = inv_id
            self._by_vendor_number[vendor_key] = inv_id
            return SaveInvoiceResult(invoice_id=inv_id, is_duplicate=False)

    async def save_unparsed_invoice(
        self,
        *,
        file_hash: str,
        source_filename: str,
        status: InvoiceStatus,
        raw_llm_json: str,
        model_name: str,
        error_reason: str,
        document_type: DocumentScenario = DocumentScenario.B2B_INVOICE,
    ) -> SaveInvoiceResult:
        async with self._lock:
            if file_hash in self._by_hash:
                return SaveInvoiceResult(
                    invoice_id=None,
                    is_duplicate=True,
                    duplicate_reason="File PDF dengan hash SHA-256 yang sama sudah pernah dicatat",
                    existing_invoice_id=self._by_hash[file_hash],
                )
            inv_id = self._next_id
            self._next_id += 1
            now_dt = self._now_fn()
            record = StoredInvoice(
                id=inv_id,
                file_hash=file_hash,
                source_filename=source_filename,
                document_type=document_type,
                vendor_name="UNKNOWN",
                vendor_tax_id=None,
                invoice_number=f"UNPARSED-{file_hash[:16]}",
                invoice_date=now_dt.date(),
                due_date=None,
                currency="UNK",
                subtotal=Decimal("0"),
                tax_amount=Decimal("0"),
                additional_fees=Decimal("0"),
                discount_amount=Decimal("0"),
                rounding_amount=Decimal("0"),
                total_amount=Decimal("0"),
                confidence=0.0,
                status=status,
                raw_llm_json={"raw_text": raw_llm_json, "_error_reason": error_reason},
                model_name=model_name,
                created_at=now_dt,
                line_items=(),
            )
            self._by_id[inv_id] = record
            self._by_hash[file_hash] = inv_id
            return SaveInvoiceResult(invoice_id=inv_id, is_duplicate=False)

    async def update_status(self, invoice_id: int, status: InvoiceStatus) -> bool:
        async with self._lock:
            existing = self._by_id.get(invoice_id)
            if existing is None:
                return False
            self._by_id[invoice_id] = StoredInvoice(**{**existing.__dict__, "status": status})
            return True

    async def update_review_status(
        self,
        invoice_id: int,
        action: ReviewAction,
    ) -> InvoiceStatus | None:
        async with self._lock:
            existing = self._by_id.get(invoice_id)
            if existing is None or existing.status is not InvoiceStatus.NEEDS_REVIEW:
                return None
            target = (
                InvoiceStatus.PROCESSED if action is ReviewAction.APPROVE else InvoiceStatus.FAILED
            )
            self._by_id[invoice_id] = StoredInvoice(**{**existing.__dict__, "status": target})
            return target

    async def approve_invoice(self, invoice_id: int) -> bool:
        return (await self.update_review_status(invoice_id, ReviewAction.APPROVE)) is not None

    async def reject_invoice(self, invoice_id: int) -> bool:
        return (await self.update_review_status(invoice_id, ReviewAction.REJECT)) is not None

    async def get_invoice(self, invoice_id: int) -> StoredInvoice | None:
        async with self._lock:
            return self._by_id.get(invoice_id)

    async def update_invoice_fields(
        self,
        invoice_id: int,
        fields: Mapping[str, Any],
        *,
        new_status: InvoiceStatus | None = None,
    ) -> StoredInvoice | None:
        async with self._lock:
            existing = self._by_id.get(invoice_id)
            if existing is None:
                return None
            updated_data = dict(existing.__dict__)
            updated_data.update(fields)
            if new_status is not None:
                updated_data["status"] = new_status
            new_key = (updated_data["vendor_name"], updated_data["invoice_number"])
            owner = self._by_vendor_number.get(new_key)
            if owner is not None and owner != invoice_id:
                raise DuplicateInvoiceError("Duplicate vendor + invoice_number")
            old_key = (existing.vendor_name, existing.invoice_number)
            if old_key in self._by_vendor_number:
                del self._by_vendor_number[old_key]
            updated_record = StoredInvoice(**updated_data)
            self._by_id[invoice_id] = updated_record
            self._by_vendor_number[new_key] = invoice_id
            return updated_record

    async def list_needs_review(self, *, limit: int = 10) -> list[StoredInvoice]:
        async with self._lock:
            pending = [
                rec for rec in self._by_id.values() if rec.status is InvoiceStatus.NEEDS_REVIEW
            ]
            return pending[:limit]

    async def get_status_counts(self) -> dict[InvoiceStatus, int]:
        async with self._lock:
            counts = {
                InvoiceStatus.PROCESSED: 0,
                InvoiceStatus.NEEDS_REVIEW: 0,
                InvoiceStatus.FAILED: 0,
            }
            for rec in self._by_id.values():
                counts[rec.status] += 1
            return counts

    async def get_daily_summary(
        self,
        *,
        report_date: date,
        tz_name: str = "Asia/Jakarta",
        due_within_days: int = 7,
        max_due_rows: int = 10,
        reference_now: datetime | None = None,
    ) -> DailySummaryData:
        tz = ZoneInfo(tz_name)
        now_local = (reference_now or self._now_fn()).astimezone(tz)
        due_cutoff = now_local.date() + timedelta(days=due_within_days)
        one_hour_ago = now_local - timedelta(hours=1)

        totals: dict[str, tuple[Decimal, int]] = {}
        upcoming: list[DueInvoiceItem] = []
        needs_review_count = 0
        failed_last_hour = 0
        total_last_hour = 0

        for rec in self._by_id.values():
            created_local = rec.created_at.astimezone(tz)
            if created_local >= one_hour_ago:
                total_last_hour += 1
                if rec.status is InvoiceStatus.FAILED:
                    failed_last_hour += 1

            if rec.status is InvoiceStatus.NEEDS_REVIEW:
                needs_review_count += 1

            if rec.status is InvoiceStatus.PROCESSED:
                if created_local.date() == report_date:
                    prev_amt, prev_cnt = totals.get(rec.currency, (Decimal("0"), 0))
                    totals[rec.currency] = (prev_amt + rec.total_amount, prev_cnt + 1)
                if rec.due_date is not None and rec.due_date <= due_cutoff:
                    upcoming.append(
                        DueInvoiceItem(
                            id=rec.id,
                            vendor_name=rec.vendor_name,
                            invoice_number=rec.invoice_number,
                            due_date=rec.due_date,
                            currency=rec.currency,
                            total_amount=rec.total_amount,
                        )
                    )

        upcoming.sort(key=lambda item: (item.due_date, item.id))
        currency_totals = [
            CurrencyTotal(currency=cur, total_amount=amt, invoice_count=cnt)
            for cur, (amt, cnt) in sorted(totals.items())
        ]
        return DailySummaryData(
            report_date=report_date,
            processed_count=sum(item.invoice_count for item in currency_totals),
            totals_by_currency=currency_totals,
            upcoming_due=upcoming[:max_due_rows],
            needs_review_count=needs_review_count,
            failed_last_hour=failed_last_hour,
            total_last_hour=total_last_hour,
        )


@dataclass
class _FakeUsage:
    prompt_token_count: int = 120
    candidates_token_count: int = 60
    total_token_count: int = 180


@dataclass
class _FakeResponse:
    text: str
    usage_metadata: _FakeUsage


class _DynamicFakeGeminiClient:
    """Mock google-genai client returning structured invoice JSON based on PDF text/images."""

    def __init__(self, handler: Any) -> None:
        self.calls: list[dict[str, Any]] = []
        self._handler = handler
        self.aio = type("_Aio", (), {"models": self})()

    async def generate_content(self, *, model: str, contents: Any, config: Any) -> _FakeResponse:
        # Yield control so concurrent 4-worker execution genuinely interleaves.
        await asyncio.sleep(0.01)
        self.calls.append({"model": model, "contents": contents, "config": config})
        payload = self._handler(contents)
        return _FakeResponse(text=json.dumps(payload), usage_metadata=_FakeUsage())


def _make_settings(inbox_dir: Path) -> Settings:
    return Settings(
        _env_file=None,  # type: ignore[call-arg]
        llm_api_key="test-key",  # type: ignore[arg-type]
        llm_model="gemini-2.5-flash-lite",
        database_url="postgresql://unused",  # type: ignore[arg-type]
        telegram_bot_token="fake-bot-token",  # type: ignore[arg-type]
        telegram_allowed_chat_ids=[1001],
        inbox_dir=inbox_dir,
        timezone="Asia/Jakarta",
    )


async def test_four_worker_pipeline_concurrent_batch_and_routing(tmp_path: Path) -> None:
    inbox_dir = tmp_path / "inbox"
    inbox_dir.mkdir()
    settings = _make_settings(inbox_dir)

    # Create 6 valid text PDFs, 1 scanned PDF, 1 arithmetic-mismatch PDF,
    # 1 duplicate-hash copy, 1 corrupted PDF, and 1 encrypted PDF.
    first_pdf_bytes = _build_pdf(["INVOICE INV-001 Vendor PT Satu Total 1000000"])
    (inbox_dir / "01_valid_1.pdf").write_bytes(first_pdf_bytes)
    (inbox_dir / "02_valid_2.pdf").write_bytes(_build_pdf(["INVOICE INV-002 Vendor PT Dua"]))
    (inbox_dir / "03_valid_3.pdf").write_bytes(_build_pdf(["INVOICE INV-003 Vendor PT Tiga"]))
    (inbox_dir / "04_valid_4.pdf").write_bytes(_build_pdf(["INVOICE INV-004 Vendor PT Empat"]))
    (inbox_dir / "05_scanned.pdf").write_bytes(_build_pdf([""]))
    (inbox_dir / "06_mismatch.pdf").write_bytes(
        _build_pdf(["INVOICE INV-MISMATCH Vendor PT Salah"])
    )
    (inbox_dir / "07_corrupted.pdf").write_bytes(b"%PDF-1.7\ncorrupted-stream")
    (inbox_dir / "08_encrypted.pdf").write_bytes(_build_pdf(["Secret"], password="pw"))

    def llm_handler(contents: list[Any]) -> dict[str, Any]:
        first_part = str(contents[0])
        if "INV-MISMATCH" in first_part:
            return {
                "vendor_name": "PT Salah & <Hitung>",
                "invoice_number": "INV-MISMATCH",
                "invoice_date": "2026-12-10",
                "due_date": "2026-12-20",
                "currency": "IDR",
                "subtotal": "1000000",
                "tax_amount": "110000",
                "discount_amount": "0",
                "total_amount": "1200000",  # Off by 90,000 -> needs_review
                "line_items": [
                    {
                        "description": "Item A",
                        "quantity": "1",
                        "unit_price": "1000000",
                        "amount": "1000000",
                    }
                ],
                "confidence": 0.96,
            }

        if len(contents) > 1:
            # Scanned image fallback
            return {
                "vendor_name": "PT Scan Vision",
                "invoice_number": "INV-SCAN-01",
                "invoice_date": "2026-12-12",
                "due_date": "2026-12-18",
                "currency": "USD",
                "subtotal": "250.00",
                "tax_amount": "25.00",
                "discount_amount": "0.00",
                "total_amount": "275.00",
                "line_items": [
                    {
                        "description": "Cloud License",
                        "quantity": "1",
                        "unit_price": "250.00",
                        "amount": "250.00",
                    }
                ],
                "confidence": 0.91,
            }

        for num in ("001", "002", "003", "004"):
            if f"INV-{num}" in first_part:
                return {
                    "vendor_name": f"PT Vendor {num}",
                    "invoice_number": f"INV-{num}",
                    "invoice_date": "2026-12-14",
                    "due_date": "2026-12-19",
                    "currency": "IDR",
                    "subtotal": "1000000",
                    "tax_amount": "110000",
                    "discount_amount": "0",
                    "total_amount": "1110000",
                    "line_items": [
                        {
                            "description": "Layanan",
                            "quantity": "1",
                            "unit_price": "1000000",
                            "amount": "1000000",
                        }
                    ],
                    "confidence": 0.97,
                }
        raise AssertionError(f"Unexpected LLM prompt: {first_part}")

    sent_telegram: list[dict[str, Any]] = []

    def telegram_transport(request: httpx.Request) -> httpx.Response:
        sent_telegram.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(200, json={"ok": True, "result": {"message_id": len(sent_telegram)}})

    async def no_sleep(_seconds: float) -> None:
        return None

    fake_llm = _DynamicFakeGeminiClient(llm_handler)
    repo = _InMemoryTransactionalRepository()

    async with httpx.AsyncClient(transport=httpx.MockTransport(telegram_transport)) as http_client:
        notifier = TelegramNotifier(
            bot_token="fake-bot-token",
            allowed_chat_ids=[1001],
            rate_limit_seconds=0.0,
            http_client=http_client,
            sleep_fn=no_sleep,
        )
        extractor = InvoiceExtractor(settings, client=fake_llm, sleep_fn=no_sleep)  # type: ignore[arg-type]
        pipeline = InvoicePipeline(
            settings=settings,
            repository=repo,
            extractor=extractor,
            notifier=notifier,
        )
        pool = WorkerPool(pipeline, worker_count=4)
        watcher = InboxWatcher(inbox_dir, pool)

        async with notifier:
            await pool.start()
            assert pool.worker_count == 4
            assert pool.active_workers == 4

            enqueued = await watcher.scan_once()
            assert enqueued == 8
            await pool.join()

            # Drop an exact duplicate of 01_valid_1.pdf -> must skip LLM completely.
            llm_calls_before_dup = len(fake_llm.calls)
            (inbox_dir / "09_duplicate.pdf").write_bytes(first_pdf_bytes)
            assert await watcher.scan_once() == 1
            await pool.join()

            await pool.stop(drain=True)
            await notifier.drain()

    # Corrupted & encrypted PDFs never invoked LLM (only 6 valid/mismatch PDFs did).
    assert llm_calls_before_dup == 6
    assert len(fake_llm.calls) == 6

    statuses = [rec.status for rec in repo.records]
    assert statuses.count(InvoiceStatus.PROCESSED) == 5  # 4 text + 1 scanned
    assert statuses.count(InvoiceStatus.NEEDS_REVIEW) == 1
    assert statuses.count(InvoiceStatus.FAILED) == 2  # corrupted + encrypted

    # Verify Telegram notifications: 5 processed + 1 needs_review (with buttons) + 2 error + 1 dup.
    assert len(sent_telegram) == 9
    review_msgs = [m for m in sent_telegram if "Invoice perlu review" in m["text"]]
    assert len(review_msgs) == 1
    assert "PT Salah &amp; &lt;Hitung&gt;" in review_msgs[0]["text"]
    assert "reply_markup" in review_msgs[0]
    dup_msgs = [m for m in sent_telegram if "Invoice duplikat dilewati" in m["text"]]
    assert len(dup_msgs) == 1


async def test_telegram_failure_does_not_rollback_saved_invoice(tmp_path: Path) -> None:
    inbox_dir = tmp_path / "inbox"
    inbox_dir.mkdir()
    settings = _make_settings(inbox_dir)
    pdf_path = inbox_dir / "valid.pdf"
    pdf_path.write_bytes(_build_pdf(["INVOICE INV-SAFE Vendor PT Aman"]))

    fake_llm = _DynamicFakeGeminiClient(
        lambda _contents: {
            "vendor_name": "PT Aman",
            "invoice_number": "INV-SAFE",
            "invoice_date": "2026-12-14",
            "due_date": "2026-12-21",
            "currency": "IDR",
            "subtotal": "500000",
            "tax_amount": "0",
            "discount_amount": "0",
            "total_amount": "500000",
            "line_items": [
                {
                    "description": "Audit",
                    "quantity": "1",
                    "unit_price": "500000",
                    "amount": "500000",
                }
            ],
            "confidence": 0.98,
        }
    )
    repo = _InMemoryTransactionalRepository()
    sleeps: list[float] = []

    async def capture_sleep(sec: float) -> None:
        sleeps.append(sec)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _req: httpx.Response(503, json={"ok": False}))
    ) as http_client:
        notifier = TelegramNotifier(
            bot_token="fake-bot-token",
            allowed_chat_ids=[1001],
            rate_limit_seconds=0.0,
            retry_delays=(2.0, 4.0, 8.0),
            http_client=http_client,
            sleep_fn=capture_sleep,
        )
        extractor = InvoiceExtractor(settings, client=fake_llm, sleep_fn=capture_sleep)  # type: ignore[arg-type]
        pipeline = InvoicePipeline(
            settings=settings,
            repository=repo,
            extractor=extractor,
            notifier=notifier,
        )
        async with notifier:
            outcome = await pipeline.process_file(pdf_path)
            await notifier.drain()

    assert outcome.status is InvoiceStatus.PROCESSED
    assert len(repo.records) == 1
    assert repo.records[0].status is InvoiceStatus.PROCESSED
    assert sleeps == [2.0, 4.0, 8.0]
    assert len(notifier.dead_letters) == 1


async def test_daily_summary_scheduler_08_00_wib_and_execution() -> None:
    wib = ZoneInfo("Asia/Jakarta")
    yesterday_dt = datetime(2026, 12, 14, 15, 30, tzinfo=wib)
    today_0800_dt = datetime(2026, 12, 15, 8, 0, tzinfo=wib)

    repo = _InMemoryTransactionalRepository(now_fn=lambda: yesterday_dt)
    await repo.save_invoice(
        file_hash="1" * 64,
        source_filename="inv_idr.pdf",
        extraction=InvoiceExtraction(
            vendor_name="PT Nusantara",
            invoice_number="INV-100",
            invoice_date=date(2026, 12, 14),
            due_date=date(2026, 12, 19),
            currency="IDR",
            subtotal=Decimal("10000000"),
            tax_amount=Decimal("1100000"),
            discount_amount=Decimal("0"),
            total_amount=Decimal("11100000"),
            line_items=[],
            confidence=0.95,
        ),
        status=InvoiceStatus.PROCESSED,
        raw_llm_json="{}",
        model_name="gemini-2.5-flash-lite",
    )
    await repo.save_unparsed_invoice(
        file_hash="2" * 64,
        source_filename="bad.pdf",
        status=InvoiceStatus.NEEDS_REVIEW,
        raw_llm_json="",
        model_name="gemini-2.5-flash-lite",
        error_reason="Schema invalid",
    )

    sent_telegram: list[dict[str, Any]] = []

    async def no_sleep(_s: float) -> None:
        return None

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda req: (
                sent_telegram.append(json.loads(req.content.decode("utf-8")))
                or httpx.Response(200, json={"ok": True})
            )
        )
    ) as http_client:
        notifier = TelegramNotifier(
            bot_token="fake-bot-token",
            allowed_chat_ids=[1001, 2002],
            rate_limit_seconds=0.0,
            http_client=http_client,
            sleep_fn=no_sleep,
        )
        scheduler = DailySummaryScheduler(
            repo,
            notifier,
            tz_name="Asia/Jakarta",
            now_fn=lambda: today_0800_dt,
        )

        # Verify cron schedule is exactly 08:00 Asia/Jakarta.
        trigger = scheduler.get_job_trigger()
        assert trigger is not None
        assert str(trigger.timezone) == "Asia/Jakarta"
        next_fire = trigger.get_next_fire_time(None, datetime(2026, 12, 15, 7, 30, tzinfo=wib))
        assert next_fire == datetime(2026, 12, 15, 8, 0, tzinfo=wib)

        async with notifier:
            summary = await scheduler.trigger_now()
            await notifier.drain()

    assert summary.report_date == date(2026, 12, 14)
    assert summary.processed_count == 1
    assert summary.needs_review_count == 1
    assert len(summary.upcoming_due) == 1
    # Sent to both whitelisted chats.
    assert [m["chat_id"] for m in sent_telegram] == [1001, 2002]
    assert "IDR 11.100.000" in sent_telegram[0]["text"]
    assert "PT Nusantara" in sent_telegram[0]["text"]


def test_resolve_scenario_from_inbox_subfolders(tmp_path: Path) -> None:
    inbox = tmp_path / "inbox"
    assert (
        resolve_scenario_from_path(inbox / "b2b" / "faktur.pdf", inbox_dir=inbox)
        is DocumentScenario.B2B_INVOICE
    )
    assert (
        resolve_scenario_from_path(inbox / "reimbursement" / "struk.pdf", inbox_dir=inbox)
        is DocumentScenario.RETAIL_REIMBURSEMENT
    )
    assert resolve_scenario_from_path(inbox / "auto.pdf", inbox_dir=inbox) is None


async def test_telegram_photo_upload_flows_through_workers_once(tmp_path: Path) -> None:
    """Photo sent via Telegram converts to PDF, routes via caption, and never double-enqueues."""
    inbox_dir = tmp_path / "inbox"
    inbox_dir.mkdir()
    settings = _make_settings(inbox_dir)
    repo = _InMemoryTransactionalRepository()

    doc = pymupdf.open()
    try:
        page = doc.new_page(width=200, height=200)
        page.insert_text((20, 80), "STRUK RETAIL")
        photo_bytes = bytes(page.get_pixmap(dpi=72).tobytes("jpeg"))
    finally:
        doc.close()

    sent_telegram: list[dict[str, Any]] = []

    def telegram_transport(request: httpx.Request) -> httpx.Response:
        if "/file/bot" in request.url.path:
            return httpx.Response(200, content=photo_bytes)
        method = request.url.path.rsplit("/", 1)[-1]
        body = json.loads(request.content.decode("utf-8"))
        if method == "getFile":
            return httpx.Response(200, json={"ok": True, "result": {"file_path": "photos/p1.jpg"}})
        if method == "sendMessage":
            sent_telegram.append(body)
        return httpx.Response(200, json={"ok": True, "result": {"message_id": len(sent_telegram)}})

    fake_llm = _DynamicFakeGeminiClient(
        lambda _contents: {
            "document_type": "retail_reimbursement",
            "vendor_name": "PT INDOMARCO PRISMATAMA",
            "invoice_number": "TG-PHOTO-001",
            "invoice_date": "2026-12-18",
            "due_date": None,
            "currency": "IDR",
            "subtotal": "61712",
            "tax_amount": "6788",
            "additional_fees": "0",
            "discount_amount": "0",
            "rounding_amount": "0",
            "total_amount": "68500",
            "line_items": [
                {
                    "description": "Snack",
                    "quantity": "1",
                    "unit_price": "68500",
                    "amount": "68500",
                }
            ],
            "confidence": 0.95,
        }
    )

    async def no_sleep(_s: float) -> None:
        return None

    async with httpx.AsyncClient(transport=httpx.MockTransport(telegram_transport)) as client:
        notifier = TelegramNotifier(
            bot_token="fake-bot-token",
            allowed_chat_ids=[1001],
            rate_limit_seconds=0.0,
            http_client=client,
            sleep_fn=no_sleep,
        )
        extractor = InvoiceExtractor(settings, client=fake_llm, sleep_fn=no_sleep)  # type: ignore[arg-type]
        pipeline = InvoicePipeline(
            settings=settings,
            repository=repo,
            extractor=extractor,
            notifier=notifier,
        )
        pool = WorkerPool(pipeline, worker_count=4)
        watcher = InboxWatcher(inbox_dir, pool)

        async def dispatch(pdf_path: Path) -> None:
            watcher.mark_seen(pdf_path)
            await pool.enqueue(pdf_path)

        bot = TelegramReviewBot(
            bot_token="fake-bot-token",
            allowed_chat_ids=[1001],
            repository=repo,
            inbox_dir=inbox_dir,
            max_file_bytes=settings.max_pdf_bytes,
            on_pdf_saved=dispatch,
            http_client=client,
        )

        async with notifier:
            await pool.start()
            await bot.handle_update(
                {
                    "update_id": 1,
                    "message": {
                        "chat": {"id": 1001},
                        "caption": "#reimbursement",
                        "photo": [
                            {
                                "file_id": "fid-1",
                                "file_unique_id": "uid_photo_1",
                                "file_size": len(photo_bytes),
                            }
                        ],
                    },
                }
            )
            await pool.join()
            # InboxWatcher must not re-enqueue the already-dispatched Telegram upload.
            assert await watcher.scan_once() == 0
            await pool.stop(drain=True)
            await notifier.drain()

    assert len(repo.records) == 1
    assert repo.records[0].status is InvoiceStatus.PROCESSED
    assert repo.records[0].document_type is DocumentScenario.RETAIL_REIMBURSEMENT
    assert repo.records[0].total_amount == Decimal("68500")
    assert any("Invoice diterima dari Telegram" in m["text"] for m in sent_telegram)
    assert any("Invoice baru tersimpan" in m["text"] for m in sent_telegram)
