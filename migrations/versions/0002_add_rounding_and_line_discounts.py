"""Add rounding_amount to invoices and per-line discount columns to invoice_items.

Revision ID: 0002_rounding_line_discounts
Revises: 0001_initial_schema
Create Date: 2026-12-16 20:38:00
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0002_rounding_line_discounts"
down_revision: str | None = "0001_initial_schema"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        """
        ALTER TABLE invoices
            ADD COLUMN rounding_amount NUMERIC(18,2) NOT NULL DEFAULT 0
        """
    )

    op.execute(
        """
        ALTER TABLE invoice_items
            ADD COLUMN discount_percent NUMERIC(7,4),
            ADD COLUMN discount_amount  NUMERIC(18,2) NOT NULL DEFAULT 0
        """
    )


def downgrade() -> None:
    op.execute(
        """
        ALTER TABLE invoice_items
            DROP COLUMN IF EXISTS discount_amount,
            DROP COLUMN IF EXISTS discount_percent
        """
    )

    op.execute(
        """
        ALTER TABLE invoices
            DROP COLUMN IF EXISTS rounding_amount
        """
    )
