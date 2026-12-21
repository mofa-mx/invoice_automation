"""Add additional_fees column to invoices table.

Revision ID: 0004_add_additional_fees
Revises: 0003_nullable_invoice_date
Create Date: 2026-12-17 12:06:00
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0004_add_additional_fees"
down_revision: str | None = "0003_nullable_invoice_date"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        """
        ALTER TABLE invoices
            ADD COLUMN additional_fees NUMERIC(18,2) NOT NULL DEFAULT 0
        """
    )


def downgrade() -> None:
    op.execute(
        """
        ALTER TABLE invoices
            DROP COLUMN IF EXISTS additional_fees
        """
    )
