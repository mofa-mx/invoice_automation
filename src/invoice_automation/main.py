"""Main asynchronous service orchestrating 4 worker coroutines, inbox watching, and scheduler."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import signal
import time
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from invoice_automation.bot import TelegramReviewBot
from invoice_automation.config import Settings, get_settings
from invoice_automation.db import InvoiceRepository, InvoiceRepositoryProtocol
from invoice_automation.extract import ExtractionError, InvoiceExtractor
from invoice_automation.ingest import IngestedPDF, compute_sha256, ingest_pdf_file
from invoice_automation.notify import TelegramNotifier
from invoice_automation.pdf import (
    PDFCorruptedError,
    PDFEncryptedError,
    PDFError,
    extract_pdf_content,
)
from invoice_automation.scheduler import DailySummaryScheduler
from invoice_automation.schemas import DocumentScenario, InvoiceStatus
from invoice_automation.validate import validate_invoice

logger = logging.getLogger(__name__)

DEFAULT_WORKER_COUNT = 4
DEFAULT_MAX_INVOICES_PER_HOUR = 100
DEFAULT_POLL_INTERVAL_SECONDS = 2.0

_B2B_SUBDIRS: frozenset[str] = frozenset({"b2b", "b2b_invoice", "faktur", "vendor"})
_RETAIL_SUBDIRS: frozenset[str] = frozenset(
    {"reimbursement", "retail", "retail_reimbursement", "marketplace", "struk"}
)


def resolve_scenario_from_path(
    path: Path,
    *,
    inbox_dir: Path | None = None,
) -> DocumentScenario | None:
    """Infer DocumentScenario from inbox subfolder (inbox/b2b/ or inbox/reimbursement/)."""
    parent_names: list[str] = []
    if inbox_dir is not None:
        try:
            rel_parts = path.resolve().relative_to(inbox_dir.resolve()).parts
            parent_names = [part.lower() for part in rel_parts[:-1]]
        except ValueError:
            parent_names = [path.parent.name.lower()]
    else:
        parent_names = [path.parent.name.lower()]

    for name in parent_names:
        if name in _B2B_SUBDIRS:
            return DocumentScenario.B2B_INVOICE
        if name in _RETAIL_SUBDIRS:
            return DocumentScenario.RETAIL_REIMBURSEMENT
    return None


class JsonLogFormatter(logging.Formatter):
    """Structured JSON formatter that emits safe operational metadata without invoice payloads."""

    _SAFE_EXTRA_KEYS: tuple[str, ...] = (
        "invoice_id",
        "file_hash",
        "status",
        "latency_ms",
        "tokens_used",
        "model_name",
        "worker_id",
        "is_duplicate",
        "attempt",
        "chat_id",
        "report_date",
    )

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        for key in self._SAFE_EXTRA_KEYS:
            value = getattr(record, key, None)
            if value is not None:
                payload[key] = value
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        return json.dumps(payload, ensure_ascii=False)


def configure_json_logging(level: int = logging.INFO) -> None:
    """Configure root logging to emit structured JSON lines."""
    handler = logging.StreamHandler()
    handler.setFormatter(JsonLogFormatter())
    root_logger = logging.getLogger()
    root_logger.handlers.clear()
    root_logger.addHandler(handler)
    root_logger.setLevel(level)


@dataclass(frozen=True)
class ProcessingOutcome:
    """Summary of processing a single invoice PDF through the full pipeline."""

    source_filename: str
    file_hash: str
    status: InvoiceStatus | None
    invoice_id: int | None
    is_duplicate: bool
    reasons: tuple[str, ...]
    tokens_used: int
    latency_ms: int


class InvoicePipeline:
    """End-to-end linear PDF extraction, validation, persistence, and notification pipeline."""

    def __init__(
        self,
        *,
        settings: Settings,
        repository: InvoiceRepositoryProtocol,
        extractor: InvoiceExtractor,
        notifier: TelegramNotifier,
    ) -> None:
        self._settings = settings
        self._repository = repository
        self._extractor = extractor
        self._notifier = notifier

    async def process_file(
        self,
        path: Path,
        *,
        scenario: DocumentScenario | None = None,
    ) -> ProcessingOutcome:
        """Validate, hash, and process a PDF file from disk."""
        started = time.monotonic()
        resolved_scenario = (
            scenario
            if scenario is not None
            else resolve_scenario_from_path(path, inbox_dir=self._settings.inbox_dir)
        )
        try:
            ingested = await ingest_pdf_file(path, max_pdf_bytes=self._settings.max_pdf_bytes)
        except PDFError as exc:
            # Compute deterministic identifier without loading huge invalid files into memory.
            fallback_hash = compute_sha256(str(path.name).encode("utf-8"))
            latency_ms = int((time.monotonic() - started) * 1000)
            await self._notifier.notify_error(
                source_filename=path.name,
                file_hash=fallback_hash,
                error_reason=str(exc),
            )
            logger.warning(
                "Rejected invalid PDF during ingestion",
                extra={
                    "file_hash": fallback_hash,
                    "status": InvoiceStatus.FAILED.value,
                    "latency_ms": latency_ms,
                },
            )
            return ProcessingOutcome(
                source_filename=path.name,
                file_hash=fallback_hash,
                status=InvoiceStatus.FAILED,
                invoice_id=None,
                is_duplicate=False,
                reasons=(str(exc),),
                tokens_used=0,
                latency_ms=latency_ms,
            )

        return await self.process_ingested(
            ingested,
            started_at=started,
            scenario=resolved_scenario,
        )

    async def process_ingested(
        self,
        ingested: IngestedPDF,
        *,
        started_at: float | None = None,
        scenario: DocumentScenario | None = None,
    ) -> ProcessingOutcome:
        """Process an already validated and hashed PDF payload."""
        started = started_at if started_at is not None else time.monotonic()
        fallback_doc_type = scenario or DocumentScenario.B2B_INVOICE

        # Step 1: Idempotency check by file SHA-256 before incurring any LLM cost.
        existing_id = await self._repository.find_by_file_hash(ingested.file_hash)
        if existing_id is not None:
            reason = "File PDF dengan hash SHA-256 yang sama sudah pernah diproses"
            await self._notifier.notify_duplicate(
                source_filename=ingested.source_filename,
                file_hash=ingested.file_hash,
                duplicate_reason=reason,
                existing_invoice_id=existing_id,
            )
            latency_ms = int((time.monotonic() - started) * 1000)
            logger.info(
                "Skipped duplicate file_hash",
                extra={
                    "invoice_id": existing_id,
                    "file_hash": ingested.file_hash,
                    "is_duplicate": True,
                    "latency_ms": latency_ms,
                },
            )
            return ProcessingOutcome(
                source_filename=ingested.source_filename,
                file_hash=ingested.file_hash,
                status=None,
                invoice_id=existing_id,
                is_duplicate=True,
                reasons=(reason,),
                tokens_used=0,
                latency_ms=latency_ms,
            )

        # Step 2: PDF text extraction or scan-to-PNG vision fallback.
        try:
            pdf_content = await extract_pdf_content(
                ingested.content_bytes,
                max_pages=self._settings.max_pages,
                max_pdf_bytes=self._settings.max_pdf_bytes,
            )
        except (PDFCorruptedError, PDFEncryptedError, PDFError) as exc:
            # No LLM retries for corrupted/encrypted PDFs -> failed immediately.
            save_failed = await self._repository.save_unparsed_invoice(
                file_hash=ingested.file_hash,
                source_filename=ingested.source_filename,
                status=InvoiceStatus.FAILED,
                raw_llm_json="",
                model_name=self._settings.llm_model,
                error_reason=str(exc),
                document_type=fallback_doc_type,
            )
            await self._notifier.notify_error(
                source_filename=ingested.source_filename,
                file_hash=ingested.file_hash,
                error_reason=str(exc),
            )
            latency_ms = int((time.monotonic() - started) * 1000)
            logger.warning(
                "PDF unreadable or encrypted; marked failed",
                extra={
                    "invoice_id": save_failed.invoice_id,
                    "file_hash": ingested.file_hash,
                    "status": InvoiceStatus.FAILED.value,
                    "latency_ms": latency_ms,
                },
            )
            return ProcessingOutcome(
                source_filename=ingested.source_filename,
                file_hash=ingested.file_hash,
                status=InvoiceStatus.FAILED,
                invoice_id=save_failed.invoice_id,
                is_duplicate=save_failed.is_duplicate,
                reasons=(str(exc),),
                tokens_used=0,
                latency_ms=latency_ms,
            )

        # Step 3: LLM structured extraction with retries and optional escalation.
        try:
            extraction_result = await self._extractor.extract(
                pdf_content,
                file_hash=ingested.file_hash,
                scenario=scenario,
            )
        except ExtractionError as exc:
            save_failed = await self._repository.save_unparsed_invoice(
                file_hash=ingested.file_hash,
                source_filename=ingested.source_filename,
                status=InvoiceStatus.FAILED,
                raw_llm_json="",
                model_name=self._settings.llm_model,
                error_reason=str(exc),
                document_type=fallback_doc_type,
            )
            await self._notifier.notify_error(
                source_filename=ingested.source_filename,
                file_hash=ingested.file_hash,
                error_reason=str(exc),
            )
            latency_ms = int((time.monotonic() - started) * 1000)
            logger.error(
                "LLM extraction failed; marked failed",
                extra={
                    "invoice_id": save_failed.invoice_id,
                    "file_hash": ingested.file_hash,
                    "status": InvoiceStatus.FAILED.value,
                    "latency_ms": latency_ms,
                },
            )
            return ProcessingOutcome(
                source_filename=ingested.source_filename,
                file_hash=ingested.file_hash,
                status=InvoiceStatus.FAILED,
                invoice_id=save_failed.invoice_id,
                is_duplicate=save_failed.is_duplicate,
                reasons=(str(exc),),
                tokens_used=0,
                latency_ms=latency_ms,
            )

        tokens_used = extraction_result.token_usage.total_tokens

        # Step 4: Schema validation exhausted 1x retry -> needs_review.
        if extraction_result.extraction is None:
            detail = extraction_result.schema_error or "tidak valid"
            schema_reason = f"Output LLM gagal validasi skema: {detail}"
            save_review = await self._repository.save_unparsed_invoice(
                file_hash=ingested.file_hash,
                source_filename=ingested.source_filename,
                status=InvoiceStatus.NEEDS_REVIEW,
                raw_llm_json=extraction_result.raw_llm_json,
                model_name=extraction_result.model_name,
                error_reason=schema_reason,
                document_type=fallback_doc_type,
            )
            if save_review.is_duplicate:
                await self._notifier.notify_duplicate(
                    source_filename=ingested.source_filename,
                    file_hash=ingested.file_hash,
                    duplicate_reason=save_review.duplicate_reason or "Invoice duplikat",
                    existing_invoice_id=save_review.existing_invoice_id,
                )
            else:
                await self._notifier.notify_needs_review(
                    save_review.invoice_id,
                    extraction=None,
                    source_filename=ingested.source_filename,
                    reasons=[schema_reason],
                )
            latency_ms = int((time.monotonic() - started) * 1000)
            return ProcessingOutcome(
                source_filename=ingested.source_filename,
                file_hash=ingested.file_hash,
                status=InvoiceStatus.NEEDS_REVIEW,
                invoice_id=save_review.invoice_id,
                is_duplicate=save_review.is_duplicate,
                reasons=(schema_reason,),
                tokens_used=tokens_used,
                latency_ms=latency_ms,
            )

        # Step 5: Deterministic financial, date, and confidence validation.
        extraction = extraction_result.extraction
        validation = validate_invoice(
            extraction,
            confidence_threshold=self._settings.confidence_threshold,
            scenario=scenario,
        )

        # Step 6: Atomic DB persistence (invoices + invoice_items in one transaction).
        save_result = await self._repository.save_invoice(
            file_hash=ingested.file_hash,
            source_filename=ingested.source_filename,
            extraction=extraction,
            status=validation.status,
            raw_llm_json=extraction_result.raw_llm_json,
            model_name=extraction_result.model_name,
        )

        if save_result.is_duplicate:
            dup_reason = save_result.duplicate_reason or "Invoice duplikat"
            await self._notifier.notify_duplicate(
                source_filename=ingested.source_filename,
                file_hash=ingested.file_hash,
                duplicate_reason=dup_reason,
                existing_invoice_id=save_result.existing_invoice_id,
            )
            latency_ms = int((time.monotonic() - started) * 1000)
            return ProcessingOutcome(
                source_filename=ingested.source_filename,
                file_hash=ingested.file_hash,
                status=None,
                invoice_id=save_result.existing_invoice_id,
                is_duplicate=True,
                reasons=(dup_reason,),
                tokens_used=tokens_used,
                latency_ms=latency_ms,
            )

        # Step 7: Enqueue Telegram notification (delivery failure never rolls back DB).
        if validation.status is InvoiceStatus.PROCESSED:
            await self._notifier.notify_processed(extraction)
        else:
            await self._notifier.notify_needs_review(
                save_result.invoice_id,
                extraction=extraction,
                source_filename=ingested.source_filename,
                reasons=validation.reasons,
            )

        latency_ms = int((time.monotonic() - started) * 1000)
        logger.info(
            "Invoice pipeline finished",
            extra={
                "invoice_id": save_result.invoice_id,
                "file_hash": ingested.file_hash,
                "status": validation.status.value,
                "latency_ms": latency_ms,
                "tokens_used": tokens_used,
                "model_name": extraction_result.model_name,
            },
        )
        return ProcessingOutcome(
            source_filename=ingested.source_filename,
            file_hash=ingested.file_hash,
            status=validation.status,
            invoice_id=save_result.invoice_id,
            is_duplicate=False,
            reasons=tuple(validation.reasons),
            tokens_used=tokens_used,
            latency_ms=latency_ms,
        )


class WorkerPool:
    """Fixed-concurrency asyncio.Queue worker pool (default 4 workers, 100 invoices/hour cap)."""

    def __init__(
        self,
        pipeline: InvoicePipeline,
        *,
        worker_count: int = DEFAULT_WORKER_COUNT,
        max_invoices_per_hour: int = DEFAULT_MAX_INVOICES_PER_HOUR,
        on_outcome: Callable[[ProcessingOutcome], Awaitable[None] | None] | None = None,
        clock_fn: Callable[[], float] = time.monotonic,
        sleep_fn: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        if worker_count <= 0:
            raise ValueError("worker_count harus lebih besar dari 0")
        if max_invoices_per_hour <= 0:
            raise ValueError("max_invoices_per_hour harus lebih besar dari 0")

        self._pipeline = pipeline
        self._worker_count = worker_count
        self._max_invoices_per_hour = max_invoices_per_hour
        self._on_outcome = on_outcome
        self._clock_fn = clock_fn
        self._sleep_fn = sleep_fn

        self._queue: asyncio.Queue[Path] = asyncio.Queue()
        self._workers: list[asyncio.Task[None]] = []
        self._recent_timestamps: deque[float] = deque()
        self._rate_lock = asyncio.Lock()
        self._outcomes: list[ProcessingOutcome] = []

    @property
    def worker_count(self) -> int:
        """Number of configured concurrent worker tasks."""
        return self._worker_count

    @property
    def active_workers(self) -> int:
        """Number of currently running worker tasks."""
        return sum(1 for task in self._workers if not task.done())

    @property
    def outcomes(self) -> list[ProcessingOutcome]:
        """Snapshot of all processing outcomes collected by this pool."""
        return list(self._outcomes)

    async def start(self) -> None:
        """Spawn the configured number of concurrent asyncio worker tasks."""
        if self._workers:
            return
        for worker_id in range(1, self._worker_count + 1):
            task = asyncio.create_task(
                self._worker_loop(worker_id),
                name=f"invoice-worker-{worker_id}",
            )
            self._workers.append(task)
        logger.info("Started %d invoice worker tasks", self._worker_count)

    async def enqueue(self, path: Path) -> None:
        """Submit a PDF path to the worker queue."""
        await self._queue.put(path)

    async def join(self) -> None:
        """Wait until all enqueued tasks have been processed."""
        await self._queue.join()

    async def stop(self, *, drain: bool = True) -> None:
        """Optionally drain queued work, then cancel and await all worker tasks."""
        if drain:
            await self._queue.join()
        for task in self._workers:
            task.cancel()
        if self._workers:
            await asyncio.gather(*self._workers, return_exceptions=True)
        self._workers.clear()

    async def _acquire_hourly_slot(self) -> None:
        window_seconds = 3600.0
        while True:
            wait_seconds = 0.0
            async with self._rate_lock:
                now = self._clock_fn()
                while (
                    self._recent_timestamps and (now - self._recent_timestamps[0]) >= window_seconds
                ):
                    self._recent_timestamps.popleft()
                if len(self._recent_timestamps) < self._max_invoices_per_hour:
                    self._recent_timestamps.append(now)
                    return
                wait_seconds = window_seconds - (now - self._recent_timestamps[0])
            await self._sleep_fn(max(0.01, wait_seconds))

    async def _worker_loop(self, worker_id: int) -> None:
        while True:
            pdf_path = await self._queue.get()
            try:
                await self._acquire_hourly_slot()
                outcome = await self._pipeline.process_file(pdf_path)
                self._outcomes.append(outcome)
                if self._on_outcome is not None:
                    maybe_awaitable = self._on_outcome(outcome)
                    if maybe_awaitable is not None:
                        await maybe_awaitable
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception(
                    "Unhandled exception in invoice worker",
                    extra={"worker_id": worker_id},
                )
            finally:
                self._queue.task_done()


class InboxWatcher:
    """Asynchronous folder poller that enqueues newly arrived files from INBOX_DIR."""

    def __init__(
        self,
        inbox_dir: Path,
        worker_pool: WorkerPool,
        *,
        poll_interval_seconds: float = DEFAULT_POLL_INTERVAL_SECONDS,
    ) -> None:
        self._inbox_dir = inbox_dir
        self._worker_pool = worker_pool
        self._poll_interval_seconds = poll_interval_seconds
        self._seen_files: set[tuple[str, int, int]] = set()

    def _scan_dir_sync(self) -> list[tuple[Path, tuple[str, int, int]]]:
        if not self._inbox_dir.exists():
            return []
        discovered: list[tuple[Path, tuple[str, int, int]]] = []
        scan_dirs: list[Path] = [self._inbox_dir]
        for child in sorted(self._inbox_dir.iterdir()):
            if child.is_dir() and not child.name.startswith("."):
                scan_dirs.append(child)

        for directory in scan_dirs:
            for entry in sorted(directory.iterdir()):
                if not entry.is_file() or entry.name.startswith("."):
                    continue
                stat = entry.stat()
                rel_key = str(entry.relative_to(self._inbox_dir))
                fingerprint = (rel_key, stat.st_mtime_ns, stat.st_size)
                discovered.append((entry, fingerprint))
        return discovered

    def mark_seen(self, path: Path) -> None:
        """Record a path fingerprint so InboxWatcher skips already-dispatched files."""
        if not path.exists() or not path.is_file():
            return
        stat = path.stat()
        try:
            rel_key = str(path.resolve().relative_to(self._inbox_dir.resolve()))
        except ValueError:
            rel_key = path.name
        self._seen_files.add((rel_key, stat.st_mtime_ns, stat.st_size))

    async def scan_once(self) -> int:
        """Scan inbox_dir once and enqueue any unseen files. Returns count enqueued."""
        entries = await asyncio.to_thread(self._scan_dir_sync)
        enqueued = 0
        for path, fingerprint in entries:
            if fingerprint in self._seen_files:
                continue
            self._seen_files.add(fingerprint)
            await self._worker_pool.enqueue(path)
            enqueued += 1
        return enqueued

    async def run(self, stop_event: asyncio.Event) -> None:
        """Continuously poll inbox_dir until stop_event is set."""
        while not stop_event.is_set():
            await self.scan_once()
            try:
                await asyncio.wait_for(
                    stop_event.wait(),
                    timeout=self._poll_interval_seconds,
                )
            except asyncio.TimeoutError:
                continue


class InvoiceAutomationService:
    """Top-level service coordinating DB pool, notifier, 4 workers, inbox watcher, and scheduler."""

    def __init__(
        self,
        settings: Settings,
        *,
        worker_count: int = DEFAULT_WORKER_COUNT,
        poll_interval_seconds: float = DEFAULT_POLL_INTERVAL_SECONDS,
    ) -> None:
        self._settings = settings
        self._worker_count = worker_count
        self._poll_interval_seconds = poll_interval_seconds

    async def run(self, stop_event: asyncio.Event | None = None) -> None:
        """Start all components and run until stop_event is triggered."""
        shutdown_event = stop_event or asyncio.Event()
        self._settings.inbox_dir.mkdir(parents=True, exist_ok=True)
        (self._settings.inbox_dir / "b2b").mkdir(parents=True, exist_ok=True)
        (self._settings.inbox_dir / "reimbursement").mkdir(parents=True, exist_ok=True)

        repository = InvoiceRepository(self._settings.database_url.get_secret_value())
        notifier = TelegramNotifier(
            bot_token=self._settings.telegram_bot_token.get_secret_value(),
            allowed_chat_ids=self._settings.telegram_allowed_chat_ids,
        )
        extractor = InvoiceExtractor(self._settings)
        pipeline = InvoicePipeline(
            settings=self._settings,
            repository=repository,
            extractor=extractor,
            notifier=notifier,
        )
        worker_pool = WorkerPool(pipeline, worker_count=self._worker_count)
        watcher = InboxWatcher(
            self._settings.inbox_dir,
            worker_pool,
            poll_interval_seconds=self._poll_interval_seconds,
        )

        async def _dispatch_telegram_pdf(pdf_path: Path) -> None:
            watcher.mark_seen(pdf_path)
            await worker_pool.enqueue(pdf_path)

        review_bot = TelegramReviewBot(
            bot_token=self._settings.telegram_bot_token.get_secret_value(),
            allowed_chat_ids=self._settings.telegram_allowed_chat_ids,
            repository=repository,
            inbox_dir=self._settings.inbox_dir,
            max_file_bytes=self._settings.max_pdf_bytes,
            on_pdf_saved=_dispatch_telegram_pdf,
        )
        scheduler = DailySummaryScheduler(
            repository,
            notifier,
            tz_name=self._settings.timezone,
        )

        await repository.open()
        await notifier.start()
        await review_bot.start()
        await worker_pool.start()
        scheduler.start()

        try:
            await watcher.run(shutdown_event)
        finally:
            scheduler.shutdown(wait=False)
            await worker_pool.stop(drain=True)
            await review_bot.close()
            await notifier.close()
            await repository.close()


async def _run_with_signal_handlers(settings: Settings) -> None:
    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()

    for sig in (signal.SIGINT, signal.SIGTERM):
        with contextlib.suppress(NotImplementedError):
            loop.add_signal_handler(sig, stop_event.set)

    service = InvoiceAutomationService(settings, worker_count=DEFAULT_WORKER_COUNT)
    await service.run(stop_event=stop_event)


def cli() -> None:
    """CLI entrypoint for launching the invoice_automation service."""
    configure_json_logging()
    settings = get_settings()
    asyncio.run(_run_with_signal_handlers(settings))


if __name__ == "__main__":
    cli()
