"""Refactor ticker_prices_live for UTC fetched_at, previous_close, and unique symbol

Revision ID: a7c9e2f14b01
Revises: e3814d6945e1
Create Date: 2026-12-10 22:30:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "a7c9e2f14b01"
down_revision: Union[str, Sequence[str], None] = "e3814d6945e1"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade ticker_prices_live to canonical per-symbol UTC snapshot schema."""
    # Clear ephemeral legacy price rows so unique(symbol) cannot fail on duplicates
    op.execute("DELETE FROM ticker_prices_live")

    op.add_column(
        "ticker_prices_live",
        sa.Column("previous_close", sa.Float(), nullable=True),
    )

    op.alter_column(
        "ticker_prices_live",
        "updated_at",
        new_column_name="fetched_at",
        existing_type=sa.DateTime(),
        type_=sa.DateTime(timezone=True),
        nullable=False,
        server_default=None,
        postgresql_using="updated_at AT TIME ZONE 'UTC'",
    )

    op.create_unique_constraint(
        "uq_ticker_prices_live_symbol",
        "ticker_prices_live",
        ["symbol"],
    )


def downgrade() -> None:
    """Revert ticker_prices_live to legacy schema."""
    op.drop_constraint(
        "uq_ticker_prices_live_symbol",
        "ticker_prices_live",
        type_="unique",
    )

    op.alter_column(
        "ticker_prices_live",
        "fetched_at",
        new_column_name="updated_at",
        existing_type=sa.DateTime(timezone=True),
        type_=sa.DateTime(),
        nullable=True,
        server_default=sa.text("now()"),
    )

    op.drop_column("ticker_prices_live", "previous_close")
