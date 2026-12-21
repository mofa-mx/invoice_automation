"""Allow NULL invoice_date for needs_review/failed invoices with unreadable dates.

Revision ID: 0003_nullable_invoice_date
Revises: 0002_rounding_line_discounts
Create Date: 2026-12-17 10:55:00
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0003_nullable_invoice_date"
down_revision: str | None = "0002_rounding_line_discounts"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        """
        ALTER TABLE invoices
            ALTER COLUMN invoice_date DROP NOT NULL
        """
    )


def downgrade() -> None:
    op.execute(
        """
        ALTER TABLE invoices
            ALTER COLUMN invoice_date SET NOT NULL
        """
    )
