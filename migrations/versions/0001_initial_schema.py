"""Create invoices and invoice_items tables.

Revision ID: 0001_initial_schema
Revises:
Create Date: 2026-12-15 22:30:00
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0001_initial_schema"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE invoices (
            id              BIGSERIAL PRIMARY KEY,
            file_hash       CHAR(64) NOT NULL UNIQUE,
            source_filename TEXT NOT NULL,
            vendor_name     TEXT NOT NULL,
            vendor_tax_id   TEXT,
            invoice_number  TEXT NOT NULL,
            invoice_date    DATE NOT NULL,
            due_date        DATE,
            currency        CHAR(3) NOT NULL,
            subtotal        NUMERIC(18,2) NOT NULL,
            tax_amount      NUMERIC(18,2) NOT NULL DEFAULT 0,
            discount_amount NUMERIC(18,2) NOT NULL DEFAULT 0,
            total_amount    NUMERIC(18,2) NOT NULL,
            confidence      REAL NOT NULL,
            status          TEXT NOT NULL CHECK (status IN ('processed', 'needs_review', 'failed')),
            raw_llm_json    JSONB NOT NULL,
            model_name      TEXT NOT NULL,
            created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
            UNIQUE (vendor_name, invoice_number)
        )
        """
    )

    op.execute(
        """
        CREATE TABLE invoice_items (
            id          BIGSERIAL PRIMARY KEY,
            invoice_id  BIGINT NOT NULL REFERENCES invoices(id) ON DELETE CASCADE,
            description TEXT NOT NULL,
            quantity    NUMERIC(18,4) NOT NULL,
            unit_price  NUMERIC(18,2) NOT NULL,
            amount      NUMERIC(18,2) NOT NULL
        )
        """
    )

    op.execute(
        """
        CREATE INDEX idx_invoices_due_date
            ON invoices(due_date)
            WHERE status = 'processed'
        """
    )


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS idx_invoices_due_date")
    op.execute("DROP TABLE IF EXISTS invoice_items")
    op.execute("DROP TABLE IF EXISTS invoices")
