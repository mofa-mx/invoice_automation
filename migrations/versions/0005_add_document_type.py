"""Add document_type scenario column and index to invoices table.

Revision ID: 0005_add_document_type
Revises: 0004_add_additional_fees
Create Date: 2026-12-17 19:05:00
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0005_add_document_type"
down_revision: str | None = "0004_add_additional_fees"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        """
        ALTER TABLE invoices
            ADD COLUMN document_type TEXT NOT NULL DEFAULT 'b2b_invoice'
            CHECK (document_type IN ('b2b_invoice', 'retail_reimbursement'))
        """
    )

    op.execute(
        """
        CREATE INDEX idx_invoices_document_type
            ON invoices(document_type, status)
        """
    )


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS idx_invoices_document_type")
    op.execute(
        """
        ALTER TABLE invoices
            DROP COLUMN IF EXISTS document_type
        """
    )
