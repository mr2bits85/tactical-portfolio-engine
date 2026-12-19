"""Part 2: Multi-account order tracking, account tax_treatment, and expiring user conviction

Revision ID: e1a7c5d63f05
Revises: d0f6b4c52e04
Create Date: 2026-12-13 09:35:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "e1a7c5d63f05"
down_revision: Union[str, Sequence[str], None] = "d0f6b4c52e04"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Add account_id on recommendation_actions, tax_treatment on brokerage_accounts, and conviction on user_ticker_settings."""
    op.add_column(
        "recommendation_actions",
        sa.Column("account_id", sa.Integer(), nullable=True),
    )
    op.add_column(
        "brokerage_accounts",
        sa.Column("tax_treatment", sa.String(length=30), nullable=True),
    )
    op.add_column(
        "user_ticker_settings",
        sa.Column("conviction_score", sa.Integer(), nullable=True),
    )
    op.add_column(
        "user_ticker_settings",
        sa.Column("conviction_updated_at", sa.DateTime(timezone=True), nullable=True),
    )

    # Backfill tax_treatment defaults from existing Fidelity account labels
    op.execute(
        """
        UPDATE brokerage_accounts
        SET tax_treatment = CASE
            WHEN UPPER(account_number) LIKE '%ROTH%' THEN 'ROTH'
            WHEN UPPER(account_number) LIKE '%IRA%'
              OR UPPER(account_number) LIKE '%401%'
              OR UPPER(account_number) LIKE '%HSA%'
              OR UPPER(account_number) LIKE '%403B%' THEN 'TAX_DEFERRED'
            ELSE 'TAXABLE'
        END
        WHERE tax_treatment IS NULL
        """
    )


def downgrade() -> None:
    """Revert Part 2 schema additions."""
    op.drop_column("user_ticker_settings", "conviction_updated_at")
    op.drop_column("user_ticker_settings", "conviction_score")
    op.drop_column("brokerage_accounts", "tax_treatment")
    op.drop_column("recommendation_actions", "account_id")
