"""Phase 5A: Extend option_instruments for live Tastytrade quotes/Greeks & add underlying_option_metrics

Revision ID: d6f2b0c18e10
Revises: c5e1a9b07d09
Create Date: 2026-12-22 08:25:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "d6f2b0c18e10"
down_revision: Union[str, Sequence[str], None] = "c5e1a9b07d09"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Extend option_instruments and create underlying_option_metrics."""
    # 1. Extend option_instruments with metadata, live quotes, last-good fallback & Greeks timestamps
    op.add_column("option_instruments", sa.Column("underlying_symbol", sa.String(length=20), nullable=True))
    op.add_column("option_instruments", sa.Column("streamer_symbol", sa.String(length=40), nullable=True))
    op.add_column(
        "option_instruments",
        sa.Column("is_adjusted", sa.Boolean(), nullable=False, server_default=sa.text("false")),
    )
    op.add_column("option_instruments", sa.Column("deliverables_json", sa.JSON(), nullable=True))
    op.add_column(
        "option_instruments",
        sa.Column("metadata_fetched_at", sa.DateTime(timezone=True), nullable=True),
    )

    op.add_column("option_instruments", sa.Column("bid", sa.Float(), nullable=True))
    op.add_column("option_instruments", sa.Column("ask", sa.Float(), nullable=True))
    op.add_column("option_instruments", sa.Column("mid", sa.Float(), nullable=True))
    op.add_column("option_instruments", sa.Column("mark", sa.Float(), nullable=True))
    op.add_column("option_instruments", sa.Column("close_price", sa.Float(), nullable=True))
    op.add_column("option_instruments", sa.Column("last_price", sa.Float(), nullable=True))
    op.add_column("option_instruments", sa.Column("prev_close", sa.Float(), nullable=True))
    op.add_column("option_instruments", sa.Column("volume", sa.Integer(), nullable=True))
    op.add_column("option_instruments", sa.Column("open_interest", sa.Integer(), nullable=True))
    op.add_column(
        "option_instruments",
        sa.Column("quote_updated_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "option_instruments",
        sa.Column("quote_fetched_at", sa.DateTime(timezone=True), nullable=True),
    )

    op.add_column("option_instruments", sa.Column("last_good_mark", sa.Float(), nullable=True))
    op.add_column("option_instruments", sa.Column("last_good_source", sa.String(length=20), nullable=True))
    op.add_column(
        "option_instruments",
        sa.Column("last_good_at", sa.DateTime(timezone=True), nullable=True),
    )

    op.add_column("option_instruments", sa.Column("implied_volatility", sa.Float(), nullable=True))
    op.add_column(
        "option_instruments",
        sa.Column("greeks_fetched_at", sa.DateTime(timezone=True), nullable=True),
    )

    op.create_index(
        "ix_option_instruments_underlying_symbol",
        "option_instruments",
        ["underlying_symbol"],
        unique=False,
    )
    op.create_index(
        "ix_option_instruments_streamer_symbol",
        "option_instruments",
        ["streamer_symbol"],
        unique=False,
    )

    # 2. Create underlying_option_metrics table
    op.create_table(
        "underlying_option_metrics",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("symbol", sa.String(length=20), nullable=False),
        sa.Column("iv_rank", sa.Float(), nullable=True),
        sa.Column("iv_percentile", sa.Float(), nullable=True),
        sa.Column("iv_index", sa.Float(), nullable=True),
        sa.Column("iv_5d_change", sa.Float(), nullable=True),
        sa.Column("liquidity_rating", sa.Integer(), nullable=True),
        sa.Column("liquidity_value", sa.Float(), nullable=True),
        sa.Column("beta", sa.Float(), nullable=True),
        sa.Column("earnings_date", sa.Date(), nullable=True),
        sa.Column("fetched_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("symbol", name="uq_underlying_option_metrics_symbol"),
    )
    op.create_index(
        "ix_underlying_option_metrics_symbol",
        "underlying_option_metrics",
        ["symbol"],
        unique=True,
    )


def downgrade() -> None:
    """Revert Phase 5A options schema additions."""
    op.drop_index("ix_underlying_option_metrics_symbol", table_name="underlying_option_metrics")
    op.drop_table("underlying_option_metrics")

    op.drop_index("ix_option_instruments_streamer_symbol", table_name="option_instruments")
    op.drop_index("ix_option_instruments_underlying_symbol", table_name="option_instruments")

    for col in [
        "greeks_fetched_at",
        "implied_volatility",
        "last_good_at",
        "last_good_source",
        "last_good_mark",
        "quote_fetched_at",
        "quote_updated_at",
        "open_interest",
        "volume",
        "prev_close",
        "last_price",
        "close_price",
        "mark",
        "mid",
        "ask",
        "bid",
        "metadata_fetched_at",
        "deliverables_json",
        "is_adjusted",
        "streamer_symbol",
        "underlying_symbol",
    ]:
        op.drop_column("option_instruments", col)
