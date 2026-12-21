"""Integration tests for Alembic migration, init-db roles, and psycopg 3 async db.py."""

from __future__ import annotations

import io
import os
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import psycopg
import pytest
from alembic import command
from alembic.config import Config
from psycopg import errors as pg_errors

from invoice_automation.db import InvoiceRepository, ReviewAction
from invoice_automation.schemas import (
    DocumentScenario,
    InvoiceExtraction,
    InvoiceStatus,
    LineItem,
)

PROJECT_ROOT = Path(__file__).resolve().parents[2]
ALEMBIC_INI = PROJECT_ROOT / "alembic.ini"
INIT_DB_SQL = PROJECT_ROOT / "scripts" / "init-db.sql"
DOCKER_COMPOSE_YML = PROJECT_ROOT / "docker-compose.yml"


def _sample_extraction(
    *,
    vendor_name: str = "PT Maju Jaya",
    invoice_number: str = "INV-2026-0142",
    invoice_date: date = date(2026, 12, 10),
    due_date: date | None = date(2026, 12, 18),
    currency: str = "IDR",
    subtotal: Decimal = Decimal("11216216.00"),
    tax_amount: Decimal = Decimal("1233784.00"),
    discount_amount: Decimal = Decimal("0.00"),
    total_amount: Decimal = Decimal("12450000.00"),
    confidence: float = 0.97,
    line_items: list[LineItem] | None = None,
) -> InvoiceExtraction:
    items = (
        line_items
        if line_items is not None
        else [
            LineItem(
                description="Jasa Konsultasi",
                quantity=Decimal("1.5000"),
                unit_price=Decimal("7477477.33"),
                amount=Decimal("11216216.00"),
            )
        ]
    )
    return InvoiceExtraction(
        vendor_name=vendor_name,
        vendor_tax_id="01.234.567.8-901.000",
        invoice_number=invoice_number,
        invoice_date=invoice_date,
        due_date=due_date,
        currency=currency,
        subtotal=subtotal,
        tax_amount=tax_amount,
        discount_amount=discount_amount,
        total_amount=total_amount,
        line_items=items,
        confidence=confidence,
    )


def test_alembic_initial_migration_generates_expected_ddl_sql() -> None:
    """Offline Alembic SQL check verifying exact DDL alignment with schema-and-ddl.md."""
    sql_buffer = io.StringIO()
    alembic_cfg = Config(str(ALEMBIC_INI))
    alembic_cfg.set_main_option("script_location", str(PROJECT_ROOT / "migrations"))
    alembic_cfg.output_buffer = sql_buffer

    command.upgrade(alembic_cfg, "head", sql=True)
    generated_sql = sql_buffer.getvalue()

    assert "CREATE TABLE invoices" in generated_sql
    assert "file_hash       CHAR(64) NOT NULL UNIQUE" in generated_sql
    assert "NUMERIC(18,2)" in generated_sql
    assert "NUMERIC(18,4)" in generated_sql
    assert "UNIQUE (vendor_name, invoice_number)" in generated_sql
    assert "CREATE TABLE invoice_items" in generated_sql
    assert "REFERENCES invoices(id) ON DELETE CASCADE" in generated_sql
    assert "CREATE INDEX idx_invoices_due_date" in generated_sql
    assert "WHERE status = 'processed'" in generated_sql
    assert "ADD COLUMN rounding_amount NUMERIC(18,2)" in generated_sql
    assert "ADD COLUMN discount_percent NUMERIC(7,4)" in generated_sql
    assert "ADD COLUMN discount_amount  NUMERIC(18,2)" in generated_sql
    assert "ALTER COLUMN invoice_date DROP NOT NULL" in generated_sql
    assert "ADD COLUMN additional_fees NUMERIC(18,2)" in generated_sql
    assert "ADD COLUMN document_type TEXT NOT NULL DEFAULT 'b2b_invoice'" in generated_sql
    assert "CREATE INDEX idx_invoices_document_type" in generated_sql


def test_docker_compose_and_init_db_role_separation() -> None:
    """Verify docker-compose.yml uses postgres:16-alpine and init-db.sql separates roles."""
    compose_text = DOCKER_COMPOSE_YML.read_text(encoding="utf-8")
    assert "postgres:16-alpine" in compose_text
    assert "./scripts/init-db.sql:/docker-entrypoint-initdb.d/01-init-db.sql:ro" in compose_text

    init_sql = INIT_DB_SQL.read_text(encoding="utf-8")
    assert "CREATE ROLE invoice_migrator" in init_sql
    assert "CREATE ROLE invoice_app" in init_sql
    assert "GRANT USAGE, CREATE ON SCHEMA public TO invoice_migrator" in init_sql
    assert "GRANT SELECT, INSERT, UPDATE ON TABLES TO invoice_app" in init_sql
    assert "GRANT USAGE, SELECT ON SEQUENCES TO invoice_app" in init_sql
    assert "REVOKE DELETE, TRUNCATE" in init_sql


# ---------------------------------------------------------------------------
# In-process psycopg-pool contract tests (always run even without live DB)
# ---------------------------------------------------------------------------


class _FakeTransactionError(RuntimeError):
    """Simulated database failure while inserting invoice_items."""


class _FakePsycopgCursor:
    def __init__(self, state: dict[str, Any], *, fail_on_items: bool = False) -> None:
        self._state = state
        self._fail_on_items = fail_on_items
        self._last_rows: list[dict[str, Any]] = []
        self.rowcount: int = 0

    async def __aenter__(self) -> _FakePsycopgCursor:
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        return None

    async def execute(self, query: str, params: tuple[Any, ...] = ()) -> None:
        normalized = " ".join(query.split()).upper()
        self._last_rows = []
        self.rowcount = 0

        if normalized.startswith("INSERT INTO INVOICES"):
            file_hash = str(params[0])
            vendor_name = str(params[3])
            invoice_number = str(params[5]) if "NULL" not in normalized else str(params[4])

            for inv in self._state["invoices"].values():
                if inv["file_hash"] == file_hash:
                    raise pg_errors.UniqueViolation("duplicate file_hash")
                if inv["vendor_name"] == vendor_name and inv["invoice_number"] == invoice_number:
                    raise pg_errors.UniqueViolation("duplicate vendor_name invoice_number")

            new_id = self._state["next_id"]
            self._state["next_id"] += 1
            self._state["staged_invoices"][new_id] = {
                "id": new_id,
                "file_hash": file_hash,
                "source_filename": str(params[1]),
                "vendor_name": vendor_name,
                "invoice_number": invoice_number,
                "status": str(params[-3]),
            }
            self._last_rows = [{"id": new_id}]
            self.rowcount = 1
        elif normalized.startswith("SELECT ID FROM INVOICES WHERE FILE_HASH"):
            file_hash = str(params[0])
            for inv in self._state["invoices"].values():
                if inv["file_hash"] == file_hash:
                    self._last_rows = [{"id": inv["id"]}]
                    break
        elif normalized.startswith("SELECT ID FROM INVOICES WHERE VENDOR_NAME"):
            vendor_name, invoice_number = str(params[0]), str(params[1])
            for inv in self._state["invoices"].values():
                if inv["vendor_name"] == vendor_name and inv["invoice_number"] == invoice_number:
                    self._last_rows = [{"id": inv["id"]}]
                    break
        elif normalized.startswith("UPDATE INVOICES SET STATUS = %S WHERE ID = %S AND STATUS"):
            target_status, inv_id, expected_status = str(params[0]), int(params[1]), str(params[2])
            inv = self._state["invoices"].get(inv_id)
            if inv is not None and inv["status"] == expected_status:
                self._state["staged_status"][inv_id] = target_status
                self._last_rows = [{"status": target_status}]
                self.rowcount = 1

    async def executemany(self, query: str, params_seq: list[tuple[Any, ...]]) -> None:
        if self._fail_on_items:
            raise _FakeTransactionError("Simulated invoice_items insert failure")
        self._state["staged_items"].extend(params_seq)

    async def fetchone(self) -> dict[str, Any] | None:
        return self._last_rows[0] if self._last_rows else None

    async def fetchall(self) -> list[dict[str, Any]]:
        return list(self._last_rows)


class _FakePsycopgConnection:
    def __init__(self, state: dict[str, Any], *, fail_on_items: bool = False) -> None:
        self._state = state
        self._fail_on_items = fail_on_items

    def cursor(self) -> _FakePsycopgCursor:
        return _FakePsycopgCursor(self._state, fail_on_items=self._fail_on_items)

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[None]:
        self._state["staged_invoices"] = {}
        self._state["staged_items"] = []
        self._state["staged_status"] = {}
        try:
            yield
        except Exception:
            self._state["rollbacks"] += 1
            self._state["staged_invoices"].clear()
            self._state["staged_items"].clear()
            self._state["staged_status"].clear()
            raise
        else:
            self._state["commits"] += 1
            self._state["invoices"].update(self._state["staged_invoices"])
            self._state["items"].extend(self._state["staged_items"])
            for inv_id, new_status in self._state["staged_status"].items():
                self._state["invoices"][inv_id]["status"] = new_status


class _FakePsycopgPool:
    def __init__(self, *, fail_on_items: bool = False) -> None:
        self.fail_on_items = fail_on_items
        self.state: dict[str, Any] = {
            "next_id": 1,
            "invoices": {},
            "items": [],
            "staged_invoices": {},
            "staged_items": [],
            "staged_status": {},
            "commits": 0,
            "rollbacks": 0,
        }

    async def open(self, *, wait: bool = True) -> None:
        return None

    async def close(self) -> None:
        return None

    @asynccontextmanager
    async def connection(self) -> AsyncIterator[_FakePsycopgConnection]:
        yield _FakePsycopgConnection(self.state, fail_on_items=self.fail_on_items)


async def test_repository_atomic_rollback_duplicates_and_review_transitions() -> None:
    """Verify atomic rollback, UniqueViolation handling, and approve/reject via pool contract."""
    pool = _FakePsycopgPool(fail_on_items=True)
    repo = InvoiceRepository("postgresql://unused", pool=pool)  # type: ignore[arg-type]
    extraction = _sample_extraction()

    # 1. If inserting line_items fails, the invoices header insert must roll back atomically.
    with pytest.raises(_FakeTransactionError):
        await repo.save_invoice(
            file_hash="a" * 64,
            source_filename="atomic.pdf",
            extraction=extraction,
            status=InvoiceStatus.PROCESSED,
            raw_llm_json=extraction.model_dump_json(),
            model_name="gemini-2.5-flash-lite",
        )
    assert pool.state["rollbacks"] == 1
    assert pool.state["invoices"] == {}
    assert pool.state["items"] == []

    # 2. Normal atomic commit saves both invoice and line items.
    pool.fail_on_items = False
    saved = await repo.save_invoice(
        file_hash="a" * 64,
        source_filename="atomic.pdf",
        extraction=extraction,
        status=InvoiceStatus.NEEDS_REVIEW,
        raw_llm_json=extraction.model_dump_json(),
        model_name="gemini-2.5-flash-lite",
    )
    assert saved.is_duplicate is False
    assert saved.invoice_id is not None
    saved_id = saved.invoice_id
    assert len(pool.state["items"]) == 1

    # 3. Duplicate file_hash handled gracefully.
    dup_hash = await repo.save_invoice(
        file_hash="a" * 64,
        source_filename="copy.pdf",
        extraction=extraction,
        status=InvoiceStatus.PROCESSED,
        raw_llm_json=extraction.model_dump_json(),
        model_name="gemini-2.5-flash-lite",
    )
    assert dup_hash.is_duplicate is True
    assert dup_hash.existing_invoice_id == saved_id

    # 4. Duplicate (vendor_name, invoice_number) with different hash handled gracefully.
    dup_vendor = await repo.save_invoice(
        file_hash="b" * 64,
        source_filename="rescan.pdf",
        extraction=extraction,
        status=InvoiceStatus.PROCESSED,
        raw_llm_json=extraction.model_dump_json(),
        model_name="gemini-2.5-flash-lite",
    )
    assert dup_vendor.is_duplicate is True
    assert dup_vendor.existing_invoice_id == saved_id

    # 5. Review approval transitions needs_review -> processed; second transition returns False.
    assert await repo.approve_invoice(saved_id) is True
    assert pool.state["invoices"][saved_id]["status"] == InvoiceStatus.PROCESSED.value
    assert await repo.reject_invoice(saved_id) is False


# ---------------------------------------------------------------------------
# Live PostgreSQL integration tests (requires TEST_DATABASE_URL)
# ---------------------------------------------------------------------------


@asynccontextmanager
async def _isolated_migrated_repo(
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[tuple[InvoiceRepository, str]]:
    test_dsn = os.getenv("TEST_DATABASE_URL")
    if not test_dsn:
        pytest.skip("Set TEST_DATABASE_URL to run live PostgreSQL integration tests")

    schema_name = f"test_inv_{uuid.uuid4().hex[:12]}"
    separator = "&" if "?" in test_dsn else "?"
    scoped_dsn = f"{test_dsn}{separator}options=-csearch_path%3D{schema_name}"

    async with await psycopg.AsyncConnection.connect(test_dsn, autocommit=True) as admin_conn:
        await admin_conn.execute(f'CREATE SCHEMA "{schema_name}"')

    try:
        monkeypatch.setenv("MIGRATOR_DATABASE_URL", scoped_dsn)
        monkeypatch.setenv("DATABASE_URL", scoped_dsn)
        alembic_cfg = Config(str(ALEMBIC_INI))
        alembic_cfg.set_main_option("script_location", str(PROJECT_ROOT / "migrations"))
        command.upgrade(alembic_cfg, "head")

        async with InvoiceRepository(scoped_dsn) as repo:
            yield repo, scoped_dsn
    finally:
        async with await psycopg.AsyncConnection.connect(test_dsn, autocommit=True) as admin_conn:
            await admin_conn.execute(f'DROP SCHEMA IF EXISTS "{schema_name}" CASCADE')


async def test_postgres_atomic_save_and_rollback(monkeypatch: pytest.MonkeyPatch) -> None:
    """Live PostgreSQL test: atomic insert of invoices + invoice_items and rollback on error."""
    async with _isolated_migrated_repo(monkeypatch) as (repo, scoped_dsn):
        extraction = _sample_extraction(
            line_items=[
                LineItem(
                    description="Jasa Konsultasi",
                    quantity=Decimal("1.5000"),
                    unit_price=Decimal("7477477.33"),
                    discount_percent=Decimal("8.5000"),
                    discount_amount=Decimal("0.00"),
                    amount=Decimal("11216216.00"),
                )
            ]
        ).model_copy(
            update={
                "document_type": DocumentScenario.RETAIL_REIMBURSEMENT,
                "additional_fees": Decimal("1324.00"),
                "rounding_amount": Decimal("-0.49"),
            }
        )
        saved = await repo.save_invoice(
            file_hash="1" * 64,
            source_filename="inv_atomic.pdf",
            extraction=extraction,
            status=InvoiceStatus.PROCESSED,
            raw_llm_json=extraction.model_dump_json(),
            model_name="gemini-2.5-flash-lite",
        )
        assert saved.is_duplicate is False
        assert saved.invoice_id is not None

        hydrated = await repo.get_invoice(saved.invoice_id)
        assert hydrated is not None
        assert hydrated.document_type is DocumentScenario.RETAIL_REIMBURSEMENT
        assert hydrated.total_amount == Decimal("12450000.00")
        assert hydrated.additional_fees == Decimal("1324.00")
        assert hydrated.rounding_amount == Decimal("-0.49")
        assert len(hydrated.line_items) == 1
        assert hydrated.line_items[0].quantity == Decimal("1.5000")
        assert hydrated.line_items[0].discount_percent == Decimal("8.5000")
        assert hydrated.line_items[0].discount_amount == Decimal("0.00")

        # Verify rollback: overflow NUMERIC(18,2) in line item fails and rolls back invoice row.
        bad_extraction = _sample_extraction(
            invoice_number="INV-ROLLBACK",
            line_items=[
                LineItem(
                    description="Overflow item",
                    quantity=Decimal("1"),
                    unit_price=Decimal("100"),
                    amount=Decimal("9" * 20),  # Exceeds NUMERIC(18,2) -> triggers DB error
                )
            ],
        )
        with pytest.raises(psycopg.Error):
            await repo.save_invoice(
                file_hash="2" * 64,
                source_filename="inv_rollback.pdf",
                extraction=bad_extraction,
                status=InvoiceStatus.PROCESSED,
                raw_llm_json=bad_extraction.model_dump_json(),
                model_name="gemini-2.5-flash-lite",
            )

        assert await repo.find_by_file_hash("2" * 64) is None
        async with await psycopg.AsyncConnection.connect(scoped_dsn) as conn:
            row = await (await conn.execute("SELECT COUNT(*) FROM invoices")).fetchone()
            assert row is not None and int(row[0]) == 1


async def test_postgres_duplicate_hash_and_vendor_invoice_number(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Live PostgreSQL test: idempotency on file_hash and (vendor_name, invoice_number)."""
    async with _isolated_migrated_repo(monkeypatch) as (repo, _scoped_dsn):
        extraction = _sample_extraction()
        first = await repo.save_invoice(
            file_hash="a" * 64,
            source_filename="inv_0142.pdf",
            extraction=extraction,
            status=InvoiceStatus.PROCESSED,
            raw_llm_json=extraction.model_dump_json(),
            model_name="gemini-2.5-flash-lite",
        )
        assert first.invoice_id is not None
        assert await repo.find_by_file_hash("a" * 64) == first.invoice_id

        # Duplicate by file_hash.
        dup_hash = await repo.save_invoice(
            file_hash="a" * 64,
            source_filename="inv_0142_copy.pdf",
            extraction=extraction,
            status=InvoiceStatus.PROCESSED,
            raw_llm_json=extraction.model_dump_json(),
            model_name="gemini-2.5-flash-lite",
        )
        assert dup_hash.is_duplicate is True
        assert dup_hash.existing_invoice_id == first.invoice_id

        # Duplicate by (vendor_name, invoice_number) with different file_hash.
        dup_vendor = await repo.save_invoice(
            file_hash="b" * 64,
            source_filename="inv_0142_rescan.pdf",
            extraction=extraction,
            status=InvoiceStatus.PROCESSED,
            raw_llm_json=extraction.model_dump_json(),
            model_name="gemini-2.5-flash-lite",
        )
        assert dup_vendor.is_duplicate is True
        assert dup_vendor.existing_invoice_id == first.invoice_id


async def test_postgres_review_approve_reject_and_daily_summary(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Live PostgreSQL test: approve/reject status transitions & daily summary query."""
    async with _isolated_migrated_repo(monkeypatch) as (repo, _scoped_dsn):
        now_wib = datetime.now(ZoneInfo("Asia/Jakarta"))
        today_wib = now_wib.date()

        # 1. Insert IDR processed invoice due in 3 days.
        idr_ext = _sample_extraction(
            vendor_name="PT Satu",
            invoice_number="INV-IDR-1",
            invoice_date=today_wib,
            due_date=today_wib + timedelta(days=3),
            currency="IDR",
            subtotal=Decimal("10000000.00"),
            tax_amount=Decimal("1100000.00"),
            total_amount=Decimal("11100000.00"),
            line_items=[],
        )
        await repo.save_invoice(
            file_hash="1" * 64,
            source_filename="idr1.pdf",
            extraction=idr_ext,
            status=InvoiceStatus.PROCESSED,
            raw_llm_json=idr_ext.model_dump_json(),
            model_name="gemini-2.5-flash-lite",
        )

        # 2. Insert USD processed invoice due in 20 days (outside <= 7 days window).
        usd_ext = _sample_extraction(
            vendor_name="Global Cloud LLC",
            invoice_number="INV-USD-1",
            invoice_date=today_wib,
            due_date=today_wib + timedelta(days=20),
            currency="USD",
            subtotal=Decimal("500.00"),
            tax_amount=Decimal("50.00"),
            total_amount=Decimal("550.00"),
            line_items=[],
        )
        await repo.save_invoice(
            file_hash="2" * 64,
            source_filename="usd1.pdf",
            extraction=usd_ext,
            status=InvoiceStatus.PROCESSED,
            raw_llm_json=usd_ext.model_dump_json(),
            model_name="gemini-2.5-flash-lite",
        )

        # 3. Insert three needs_review invoices -> approve one, reject one, leave one pending.
        rev_approve = await repo.save_invoice(
            file_hash="3" * 64,
            source_filename="rev_approve.pdf",
            extraction=_sample_extraction(
                vendor_name="PT Review Approve",
                invoice_number="INV-REV-1",
                invoice_date=today_wib,
                due_date=today_wib + timedelta(days=5),
                currency="IDR",
                subtotal=Decimal("1000000.00"),
                tax_amount=Decimal("0.00"),
                total_amount=Decimal("1000000.00"),
                line_items=[],
            ),
            status=InvoiceStatus.NEEDS_REVIEW,
            raw_llm_json="{}",
            model_name="gemini-2.5-flash-lite",
        )
        rev_reject = await repo.save_unparsed_invoice(
            file_hash="4" * 64,
            source_filename="rev_reject.pdf",
            status=InvoiceStatus.NEEDS_REVIEW,
            raw_llm_json="",
            model_name="gemini-2.5-flash-lite",
            error_reason="Schema invalid",
        )
        await repo.save_unparsed_invoice(
            file_hash="5" * 64,
            source_filename="rev_pending.pdf",
            status=InvoiceStatus.NEEDS_REVIEW,
            raw_llm_json="",
            model_name="gemini-2.5-flash-lite",
            error_reason="Low confidence",
        )

        assert rev_approve.invoice_id is not None
        assert rev_reject.invoice_id is not None

        assert (
            await repo.update_review_status(rev_approve.invoice_id, ReviewAction.APPROVE)
            is InvoiceStatus.PROCESSED
        )
        assert await repo.reject_invoice(rev_reject.invoice_id) is True
        # Already transitioned -> returns False/None.
        assert await repo.approve_invoice(rev_approve.invoice_id) is False

        summary = await repo.get_daily_summary(
            report_date=today_wib,
            tz_name="Asia/Jakarta",
            due_within_days=7,
            max_due_rows=10,
            reference_now=now_wib,
        )

        assert summary.processed_count == 3  # IDR1 + USD1 + approved REV1
        totals_map = {
            t.currency: (t.total_amount, t.invoice_count) for t in summary.totals_by_currency
        }
        assert totals_map["IDR"] == (Decimal("12100000.00"), 2)
        assert totals_map["USD"] == (Decimal("550.00"), 1)

        # Only IDR1 (+3d) and approved REV1 (+5d) fall within <= 7 days (USD1 is +20d).
        assert [item.invoice_number for item in summary.upcoming_due] == [
            "INV-IDR-1",
            "INV-REV-1",
        ]
        assert summary.needs_review_count == 1
        assert summary.failed_last_hour == 1
        assert summary.total_last_hour == 5

        # Verify manual edit update_invoice_fields, list_needs_review, and get_status_counts.
        pending = await repo.list_needs_review(limit=10)
        assert len(pending) == 1
        edited = await repo.update_invoice_fields(
            pending[0].id,
            {"vendor_name": "PT Edited Manual", "invoice_date": today_wib},
            new_status=InvoiceStatus.PROCESSED,
        )
        assert edited is not None
        assert edited.vendor_name == "PT Edited Manual"
        assert edited.status is InvoiceStatus.PROCESSED
        counts = await repo.get_status_counts()
        assert counts[InvoiceStatus.PROCESSED] == 4
        assert counts[InvoiceStatus.NEEDS_REVIEW] == 0
        assert counts[InvoiceStatus.FAILED] == 1
