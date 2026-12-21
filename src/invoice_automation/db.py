"""Asynchronous PostgreSQL repository using psycopg 3 and atomic transactions (FR-2, FR-6, FR-9)."""

from __future__ import annotations

import json
import logging
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from enum import Enum
from typing import Any, Protocol
from zoneinfo import ZoneInfo

from psycopg import AsyncConnection, errors
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool

from invoice_automation.schemas import (
    DocumentScenario,
    InvoiceExtraction,
    InvoiceStatus,
    LineItem,
)

logger = logging.getLogger(__name__)


class DatabaseError(Exception):
    """Base exception for PostgreSQL repository errors."""


class DuplicateInvoiceError(DatabaseError):
    """Raised when updating an invoice violates a unique constraint."""


class ReviewAction(str, Enum):
    """Reviewer decision actions for invoices currently in needs_review."""

    APPROVE = "approve"
    REJECT = "reject"


@dataclass(frozen=True)
class SaveInvoiceResult:
    """Result returned when persisting an invoice atomically."""

    invoice_id: int | None
    is_duplicate: bool
    duplicate_reason: str | None = None
    existing_invoice_id: int | None = None


@dataclass(frozen=True)
class CurrencyTotal:
    """Aggregated invoice total for a single ISO 4217 currency."""

    currency: str
    total_amount: Decimal
    invoice_count: int


@dataclass(frozen=True)
class DueInvoiceItem:
    """Upcoming due invoice entry included in the daily summary."""

    id: int
    vendor_name: str
    invoice_number: str
    due_date: date
    currency: str
    total_amount: Decimal


@dataclass(frozen=True)
class DailySummaryData:
    """Metrics aggregated for the daily 08:00 WIB summary and failure-rate alert."""

    report_date: date
    processed_count: int
    totals_by_currency: list[CurrencyTotal]
    upcoming_due: list[DueInvoiceItem]
    needs_review_count: int
    failed_last_hour: int = 0
    total_last_hour: int = 0

    @property
    def failure_rate_last_hour(self) -> float:
        """Return ratio of failed invoices over total invoices in the past hour."""
        if self.total_last_hour <= 0:
            return 0.0
        return self.failed_last_hour / self.total_last_hour


@dataclass(frozen=True)
class StoredInvoice:
    """Invoice row hydrated from PostgreSQL along with its line items."""

    id: int
    file_hash: str
    source_filename: str
    document_type: DocumentScenario
    vendor_name: str
    vendor_tax_id: str | None
    invoice_number: str
    invoice_date: date | None
    due_date: date | None
    currency: str
    subtotal: Decimal
    tax_amount: Decimal
    additional_fees: Decimal
    discount_amount: Decimal
    rounding_amount: Decimal
    total_amount: Decimal
    confidence: float
    status: InvoiceStatus
    raw_llm_json: dict[str, Any]
    model_name: str
    created_at: datetime
    line_items: tuple[LineItem, ...]


class InvoiceRepositoryProtocol(Protocol):
    """Structural interface for invoice persistence and reporting."""

    async def find_by_file_hash(self, file_hash: str) -> int | None: ...

    async def save_invoice(
        self,
        *,
        file_hash: str,
        source_filename: str,
        extraction: InvoiceExtraction,
        status: InvoiceStatus,
        raw_llm_json: str,
        model_name: str,
    ) -> SaveInvoiceResult: ...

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
    ) -> SaveInvoiceResult: ...

    async def update_status(self, invoice_id: int, status: InvoiceStatus) -> bool: ...

    async def update_review_status(
        self,
        invoice_id: int,
        action: ReviewAction,
    ) -> InvoiceStatus | None: ...

    async def approve_invoice(self, invoice_id: int) -> bool: ...

    async def reject_invoice(self, invoice_id: int) -> bool: ...

    async def get_invoice(self, invoice_id: int) -> StoredInvoice | None: ...

    async def update_invoice_fields(
        self,
        invoice_id: int,
        fields: Mapping[str, Any],
        *,
        new_status: InvoiceStatus | None = None,
    ) -> StoredInvoice | None: ...

    async def list_needs_review(self, *, limit: int = 10) -> list[StoredInvoice]: ...

    async def get_status_counts(self) -> dict[InvoiceStatus, int]: ...

    async def get_daily_summary(
        self,
        *,
        report_date: date,
        tz_name: str = "Asia/Jakarta",
        due_within_days: int = 7,
        max_due_rows: int = 10,
        reference_now: datetime | None = None,
    ) -> DailySummaryData: ...


def _to_jsonb_payload(raw_llm_json: str, *, error_reason: str | None = None) -> Jsonb:
    """Parse raw JSON string into a PostgreSQL JSONB object without losing audit data."""
    payload: Any
    stripped = raw_llm_json.strip()
    if stripped:
        try:
            payload = json.loads(stripped)
        except json.JSONDecodeError:
            payload = {"raw_text": raw_llm_json}
    else:
        payload = {}

    if error_reason is not None:
        if isinstance(payload, dict):
            payload = {**payload, "_error_reason": error_reason}
        else:
            payload = {"raw_payload": payload, "_error_reason": error_reason}

    return Jsonb(payload)


def _normalize_psycopg_dsn(database_url: str) -> str:
    """Convert SQLAlchemy-style postgresql+psycopg:// DSNs to native libpq postgresql://."""
    if database_url.startswith("postgresql+psycopg://"):
        return "postgresql://" + database_url[len("postgresql+psycopg://") :]
    return database_url


class InvoiceRepository:
    """Async PostgreSQL repository using psycopg 3 connection pooling and atomic transactions.

    Only uses SELECT, INSERT, and UPDATE statements to respect least-privilege DB roles.
    """

    def __init__(
        self,
        database_url: str,
        *,
        min_size: int = 1,
        max_size: int = 10,
        pool: AsyncConnectionPool[AsyncConnection[dict[str, Any]]] | None = None,
    ) -> None:
        self._dsn = _normalize_psycopg_dsn(database_url)
        self._min_size = min_size
        self._max_size = max_size
        self._pool: AsyncConnectionPool[AsyncConnection[dict[str, Any]]] | None = pool
        self._owns_pool = pool is None

    async def open(self) -> None:
        """Open the async connection pool if not already initialized."""
        if self._pool is None:
            if not self._dsn:
                raise DatabaseError("DATABASE_URL belum dikonfigurasi")
            self._pool = AsyncConnectionPool(
                conninfo=self._dsn,
                min_size=self._min_size,
                max_size=self._max_size,
                open=False,
                connection_class=AsyncConnection[dict[str, Any]],
                kwargs={"row_factory": dict_row},
            )
            self._owns_pool = True
        await self._pool.open(wait=True)

    async def close(self) -> None:
        """Close the owned connection pool cleanly."""
        if self._pool is not None and self._owns_pool:
            await self._pool.close()
            self._pool = None

    async def __aenter__(self) -> InvoiceRepository:
        await self.open()
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        await self.close()

    def _require_pool(self) -> AsyncConnectionPool[AsyncConnection[dict[str, Any]]]:
        if self._pool is None:
            raise DatabaseError("Connection pool belum dibuka; panggil open() terlebih dahulu")
        return self._pool

    async def find_by_file_hash(self, file_hash: str) -> int | None:
        """Return existing invoice id if file_hash is already recorded, otherwise None."""
        pool = self._require_pool()
        async with pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                "SELECT id FROM invoices WHERE file_hash = %s",
                (file_hash,),
            )
            row = await cur.fetchone()
            return int(row["id"]) if row is not None else None

    async def find_by_vendor_and_number(
        self,
        vendor_name: str,
        invoice_number: str,
    ) -> int | None:
        """Return existing invoice id for a (vendor_name, invoice_number) pair if present."""
        pool = self._require_pool()
        async with pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                "SELECT id FROM invoices WHERE vendor_name = %s AND invoice_number = %s",
                (vendor_name, invoice_number),
            )
            row = await cur.fetchone()
            return int(row["id"]) if row is not None else None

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
        """Persist invoice header and all line items in a single atomic transaction."""
        pool = self._require_pool()
        jsonb_payload = _to_jsonb_payload(raw_llm_json)

        async with pool.connection() as conn:
            try:
                async with conn.transaction(), conn.cursor() as cur:
                    await cur.execute(
                        """
                        INSERT INTO invoices (
                            file_hash,
                            source_filename,
                            document_type,
                            vendor_name,
                            vendor_tax_id,
                            invoice_number,
                            invoice_date,
                            due_date,
                            currency,
                            subtotal,
                            tax_amount,
                            additional_fees,
                            discount_amount,
                            rounding_amount,
                            total_amount,
                            confidence,
                            status,
                            raw_llm_json,
                            model_name
                        )
                        VALUES (
                            %s, %s, %s, %s, %s, %s, %s, %s, %s,
                            %s, %s, %s, %s, %s, %s, %s, %s, %s, %s
                        )
                        RETURNING id
                        """,
                        (
                            file_hash,
                            source_filename,
                            extraction.document_type.value,
                            extraction.vendor_name,
                            extraction.vendor_tax_id,
                            extraction.invoice_number,
                            extraction.invoice_date,
                            extraction.due_date,
                            extraction.currency.upper(),
                            extraction.subtotal,
                            extraction.tax_amount,
                            extraction.additional_fees,
                            extraction.discount_amount,
                            extraction.rounding_amount,
                            extraction.total_amount,
                            extraction.confidence,
                            status.value,
                            jsonb_payload,
                            model_name,
                        ),
                    )
                    inserted = await cur.fetchone()
                    if inserted is None:
                        raise DatabaseError("INSERT invoices tidak mengembalikan id")
                    invoice_id = int(inserted["id"])

                    if extraction.line_items:
                        item_rows = [
                            (
                                invoice_id,
                                item.description,
                                item.quantity,
                                item.unit_price,
                                item.discount_percent,
                                item.discount_amount,
                                item.amount,
                            )
                            for item in extraction.line_items
                        ]
                        await cur.executemany(
                            """
                            INSERT INTO invoice_items (
                                invoice_id,
                                description,
                                quantity,
                                unit_price,
                                discount_percent,
                                discount_amount,
                                amount
                            )
                            VALUES (%s, %s, %s, %s, %s, %s, %s)
                            """,
                            item_rows,
                        )

                logger.info(
                    "Invoice saved atomically",
                    extra={
                        "invoice_id": invoice_id,
                        "file_hash": file_hash,
                        "status": status.value,
                        "item_count": len(extraction.line_items),
                    },
                )
                return SaveInvoiceResult(invoice_id=invoice_id, is_duplicate=False)
            except errors.UniqueViolation as exc:
                constraint = getattr(getattr(exc, "diag", None), "constraint_name", "") or ""
                existing_id = await self.find_by_file_hash(file_hash)
                if existing_id is not None or "file_hash" in constraint:
                    reason = "File PDF dengan hash SHA-256 yang sama sudah pernah diproses"
                else:
                    existing_id = await self.find_by_vendor_and_number(
                        extraction.vendor_name,
                        extraction.invoice_number,
                    )
                    reason = (
                        f"Invoice duplikat untuk vendor '{extraction.vendor_name}' "
                        f"dan nomor '{extraction.invoice_number}'"
                    )

                logger.info(
                    "Duplicate invoice skipped",
                    extra={
                        "file_hash": file_hash,
                        "existing_invoice_id": existing_id,
                        "constraint": constraint,
                    },
                )
                return SaveInvoiceResult(
                    invoice_id=None,
                    is_duplicate=True,
                    duplicate_reason=reason,
                    existing_invoice_id=existing_id,
                )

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
        """Persist an audit record for a failed or schema-invalid invoice without guessing data."""
        pool = self._require_pool()
        jsonb_payload = _to_jsonb_payload(raw_llm_json, error_reason=error_reason)
        placeholder_number = f"UNPARSED-{file_hash[:16]}"

        async with pool.connection() as conn:
            try:
                async with conn.transaction(), conn.cursor() as cur:
                    await cur.execute(
                        """
                        INSERT INTO invoices (
                            file_hash,
                            source_filename,
                            document_type,
                            vendor_name,
                            vendor_tax_id,
                            invoice_number,
                            invoice_date,
                            due_date,
                            currency,
                            subtotal,
                            tax_amount,
                            discount_amount,
                            total_amount,
                            confidence,
                            status,
                            raw_llm_json,
                            model_name
                        )
                        VALUES (
                            %s, %s, %s, %s, NULL, %s, NULL, NULL, %s,
                            %s, %s, %s, %s, %s, %s, %s, %s
                        )
                        RETURNING id
                        """,
                        (
                            file_hash,
                            source_filename,
                            document_type.value,
                            "UNKNOWN",
                            placeholder_number,
                            "UNK",
                            Decimal("0.00"),
                            Decimal("0.00"),
                            Decimal("0.00"),
                            Decimal("0.00"),
                            0.0,
                            status.value,
                            jsonb_payload,
                            model_name,
                        ),
                    )
                    inserted = await cur.fetchone()
                    if inserted is None:
                        raise DatabaseError("INSERT unparsed invoice tidak mengembalikan id")
                    return SaveInvoiceResult(
                        invoice_id=int(inserted["id"]),
                        is_duplicate=False,
                    )
            except errors.UniqueViolation:
                existing_id = await self.find_by_file_hash(file_hash)
                return SaveInvoiceResult(
                    invoice_id=None,
                    is_duplicate=True,
                    duplicate_reason="File PDF dengan hash SHA-256 yang sama sudah pernah dicatat",
                    existing_invoice_id=existing_id,
                )

    async def get_invoice(self, invoice_id: int) -> StoredInvoice | None:
        """Fetch an invoice and its line items by primary key."""
        pool = self._require_pool()
        async with pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                """
                SELECT
                    id, file_hash, source_filename, document_type, vendor_name, vendor_tax_id,
                    invoice_number, invoice_date, due_date, currency,
                    subtotal, tax_amount, additional_fees, discount_amount, rounding_amount,
                    total_amount, confidence, status, raw_llm_json, model_name, created_at
                FROM invoices
                WHERE id = %s
                """,
                (invoice_id,),
            )
            row = await cur.fetchone()
            if row is None:
                return None

            await cur.execute(
                """
                SELECT description, quantity, unit_price, discount_percent, discount_amount, amount
                FROM invoice_items
                WHERE invoice_id = %s
                ORDER BY id ASC
                """,
                (invoice_id,),
            )
            item_rows = await cur.fetchall()
            items = tuple(
                LineItem(
                    description=str(item["description"]),
                    quantity=Decimal(item["quantity"]),
                    unit_price=Decimal(item["unit_price"]),
                    discount_percent=Decimal(item["discount_percent"])
                    if item["discount_percent"] is not None
                    else None,
                    discount_amount=Decimal(item["discount_amount"]),
                    amount=Decimal(item["amount"]),
                )
                for item in item_rows
            )

            raw_json = row["raw_llm_json"]
            if not isinstance(raw_json, dict):
                raw_json = {"value": raw_json}

            return StoredInvoice(
                id=int(row["id"]),
                file_hash=str(row["file_hash"]).strip(),
                source_filename=str(row["source_filename"]),
                document_type=DocumentScenario(str(row["document_type"])),
                vendor_name=str(row["vendor_name"]),
                vendor_tax_id=str(row["vendor_tax_id"])
                if row["vendor_tax_id"] is not None
                else None,
                invoice_number=str(row["invoice_number"]),
                invoice_date=row["invoice_date"],
                due_date=row["due_date"],
                currency=str(row["currency"]).strip(),
                subtotal=Decimal(row["subtotal"]),
                tax_amount=Decimal(row["tax_amount"]),
                additional_fees=Decimal(row["additional_fees"]),
                discount_amount=Decimal(row["discount_amount"]),
                rounding_amount=Decimal(row["rounding_amount"]),
                total_amount=Decimal(row["total_amount"]),
                confidence=float(row["confidence"]),
                status=InvoiceStatus(str(row["status"])),
                raw_llm_json=raw_json,
                model_name=str(row["model_name"]),
                created_at=row["created_at"],
                line_items=items,
            )

    async def update_status(self, invoice_id: int, status: InvoiceStatus) -> bool:
        """Update invoice status (e.g., reviewer approval/rejection). Returns True if updated."""
        pool = self._require_pool()
        async with pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
            await cur.execute(
                "UPDATE invoices SET status = %s WHERE id = %s",
                (status.value, invoice_id),
            )
            return cur.rowcount > 0

    async def update_review_status(
        self,
        invoice_id: int,
        action: ReviewAction,
    ) -> InvoiceStatus | None:
        """Transition a needs_review invoice to processed (approve) or failed (reject).

        Returns the resulting InvoiceStatus when the row was in needs_review, or None if
        the invoice does not exist or is no longer awaiting review.
        """
        target_status = (
            InvoiceStatus.PROCESSED if action is ReviewAction.APPROVE else InvoiceStatus.FAILED
        )
        pool = self._require_pool()
        async with pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
            await cur.execute(
                """
                UPDATE invoices
                SET status = %s
                WHERE id = %s AND status = %s
                RETURNING status
                """,
                (target_status.value, invoice_id, InvoiceStatus.NEEDS_REVIEW.value),
            )
            row = await cur.fetchone()
            if row is None:
                return None

        logger.info(
            "Updated invoice review status",
            extra={
                "invoice_id": invoice_id,
                "status": target_status.value,
            },
        )
        return target_status

    async def approve_invoice(self, invoice_id: int) -> bool:
        """Approve a needs_review invoice (transitions status to processed)."""
        return (await self.update_review_status(invoice_id, ReviewAction.APPROVE)) is not None

    async def reject_invoice(self, invoice_id: int) -> bool:
        """Reject a needs_review invoice (transitions status to failed)."""
        return (await self.update_review_status(invoice_id, ReviewAction.REJECT)) is not None

    _EDITABLE_COLUMNS: frozenset[str] = frozenset(
        {
            "document_type",
            "vendor_name",
            "vendor_tax_id",
            "invoice_number",
            "invoice_date",
            "due_date",
            "currency",
            "subtotal",
            "tax_amount",
            "additional_fees",
            "discount_amount",
            "rounding_amount",
            "total_amount",
        }
    )

    async def update_invoice_fields(
        self,
        invoice_id: int,
        fields: Mapping[str, Any],
        *,
        new_status: InvoiceStatus | None = None,
    ) -> StoredInvoice | None:
        """Update whitelisted editable fields on an invoice atomically and return refreshed row."""
        assignments: list[str] = []
        values: list[Any] = []

        for column, val in fields.items():
            if column not in self._EDITABLE_COLUMNS:
                raise ValueError(f"Kolom tidak diizinkan untuk diedit: {column}")
            assignments.append(f"{column} = %s")
            values.append(val)

        if new_status is not None:
            assignments.append("status = %s")
            values.append(new_status.value)

        if not assignments:
            return await self.get_invoice(invoice_id)

        values.append(invoice_id)
        query = f"UPDATE invoices SET {', '.join(assignments)} WHERE id = %s"

        pool = self._require_pool()
        async with pool.connection() as conn:
            try:
                async with conn.transaction(), conn.cursor() as cur:
                    await cur.execute(query, tuple(values))
                    if cur.rowcount == 0:
                        return None
            except errors.UniqueViolation as exc:
                raise DuplicateInvoiceError(
                    "Kombinasi vendor dan nomor invoice tersebut sudah digunakan invoice lain"
                ) from exc

        return await self.get_invoice(invoice_id)

    async def list_needs_review(self, *, limit: int = 10) -> list[StoredInvoice]:
        """Return up to `limit` invoices currently waiting in needs_review."""
        pool = self._require_pool()
        async with pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                """
                SELECT id
                FROM invoices
                WHERE status = %s
                ORDER BY created_at DESC, id DESC
                LIMIT %s
                """,
                (InvoiceStatus.NEEDS_REVIEW.value, limit),
            )
            rows = await cur.fetchall()

        results: list[StoredInvoice] = []
        for row in rows:
            hydrated = await self.get_invoice(int(row["id"]))
            if hydrated is not None:
                results.append(hydrated)
        return results

    async def get_status_counts(self) -> dict[InvoiceStatus, int]:
        """Return total invoice counts grouped by lifecycle status."""
        pool = self._require_pool()
        counts: dict[InvoiceStatus, int] = {
            InvoiceStatus.PROCESSED: 0,
            InvoiceStatus.NEEDS_REVIEW: 0,
            InvoiceStatus.FAILED: 0,
        }
        async with pool.connection() as conn, conn.cursor() as cur:
            await cur.execute("SELECT status, COUNT(*) AS cnt FROM invoices GROUP BY status")
            rows = await cur.fetchall()
        for row in rows:
            raw_status = str(row["status"])
            if raw_status in {s.value for s in InvoiceStatus}:
                counts[InvoiceStatus(raw_status)] = int(row["cnt"])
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
        """Aggregate yesterday's processed totals, upcoming due invoices, and review queue."""
        pool = self._require_pool()
        tz = ZoneInfo(tz_name)
        now_local = (
            reference_now.astimezone(tz)
            if reference_now is not None and reference_now.tzinfo is not None
            else (
                reference_now.replace(tzinfo=tz) if reference_now is not None else datetime.now(tz)
            )
        )

        day_start = datetime.combine(report_date, time.min, tzinfo=tz)
        day_end = day_start + timedelta(days=1)
        due_cutoff = now_local.date() + timedelta(days=due_within_days)
        one_hour_ago = now_local - timedelta(hours=1)

        async with pool.connection() as conn, conn.cursor() as cur:
            # 1. Processed count & totals per currency on report_date (in configured timezone).
            await cur.execute(
                """
                SELECT
                    TRIM(currency) AS currency,
                    COUNT(*) AS invoice_count,
                    COALESCE(SUM(total_amount), 0) AS total_amount
                FROM invoices
                WHERE status = 'processed'
                  AND created_at >= %s
                  AND created_at < %s
                GROUP BY TRIM(currency)
                ORDER BY TRIM(currency) ASC
                """,
                (day_start, day_end),
            )
            currency_rows = await cur.fetchall()
            totals_by_currency = [
                CurrencyTotal(
                    currency=str(r["currency"]),
                    total_amount=Decimal(r["total_amount"]),
                    invoice_count=int(r["invoice_count"]),
                )
                for r in currency_rows
            ]
            processed_count = sum(item.invoice_count for item in totals_by_currency)

            # 2. Upcoming due invoices (due_date <= today + 7 days), max 10 rows.
            await cur.execute(
                """
                SELECT id, vendor_name, invoice_number, due_date, TRIM(currency) AS currency,
                       total_amount
                FROM invoices
                WHERE status = 'processed'
                  AND due_date IS NOT NULL
                  AND due_date <= %s
                ORDER BY due_date ASC, id ASC
                LIMIT %s
                """,
                (due_cutoff, max_due_rows),
            )
            due_rows = await cur.fetchall()
            upcoming_due = [
                DueInvoiceItem(
                    id=int(r["id"]),
                    vendor_name=str(r["vendor_name"]),
                    invoice_number=str(r["invoice_number"]),
                    due_date=r["due_date"],
                    currency=str(r["currency"]),
                    total_amount=Decimal(r["total_amount"]),
                )
                for r in due_rows
            ]

            # 3. Current needs_review queue size.
            await cur.execute("SELECT COUNT(*) AS cnt FROM invoices WHERE status = 'needs_review'")
            review_row = await cur.fetchone()
            needs_review_count = int(review_row["cnt"]) if review_row is not None else 0

            # 4. Failure rate in the last hour for >10% admin alert.
            await cur.execute(
                """
                SELECT
                    COUNT(*) FILTER (WHERE status = 'failed') AS failed_cnt,
                    COUNT(*) AS total_cnt
                FROM invoices
                WHERE created_at >= %s
                """,
                (one_hour_ago,),
            )
            rate_row = await cur.fetchone()
            failed_last_hour = int(rate_row["failed_cnt"]) if rate_row is not None else 0
            total_last_hour = int(rate_row["total_cnt"]) if rate_row is not None else 0

        return DailySummaryData(
            report_date=report_date,
            processed_count=processed_count,
            totals_by_currency=totals_by_currency,
            upcoming_due=upcoming_due,
            needs_review_count=needs_review_count,
            failed_last_hour=failed_last_hour,
            total_last_hour=total_last_hour,
        )
