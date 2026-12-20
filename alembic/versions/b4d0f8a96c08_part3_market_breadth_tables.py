"""Part 3: Market Breadth Oscillator snapshots & daily time-series tables

Revision ID: b4d0f8a96c08
Revises: a3c9e7f85b07
Create Date: 2026-12-20 17:05:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "b4d0f8a96c08"
down_revision: Union[str, Sequence[str], None] = "a3c9e7f85b07"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Create market_breadth_snapshots and market_breadth_daily tables."""
    op.create_table(
        "market_breadth_snapshots",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("scanned_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("latest_bar_date", sa.Date(), nullable=False),
        sa.Column("constituents_scanned", sa.Integer(), nullable=False),
        sa.Column("constituents_requested", sa.Integer(), nullable=False),
        sa.Column("cramer_proxy_pct", sa.Float(), nullable=False),
        sa.Column("oscillator_state", sa.String(length=20), nullable=False),
        sa.Column("mcclellan_osc", sa.Float(), nullable=False),
        sa.Column("rana", sa.Float(), nullable=False),
        sa.Column("advances", sa.Integer(), nullable=False),
        sa.Column("declines", sa.Integer(), nullable=False),
        sa.Column("pct_above_50sma", sa.Float(), nullable=True),
        sa.Column("pct_above_200sma", sa.Float(), nullable=True),
        sa.Column("spy_rvol", sa.Float(), nullable=True),
        sa.Column(
            "spy_rvol_is_intraday",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
        sa.Column("spy_rvol_cutoff_label", sa.String(length=40), nullable=True),
        sa.Column("spy_close_range_pos", sa.Float(), nullable=True),
        sa.Column("spy_ret_1d_pct", sa.Float(), nullable=True),
        sa.Column("iwm_ret_1d_pct", sa.Float(), nullable=True),
        sa.Column("vix_level", sa.Float(), nullable=True),
        sa.Column("osc_10d_min", sa.Float(), nullable=True),
        sa.Column(
            "recovery_active",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
        sa.Column(
            "recovery_score",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
        ),
        sa.Column("recovery_verdict", sa.String(length=120), nullable=True),
        sa.Column("recovery_activation_reasons", sa.JSON(), nullable=True),
        sa.Column("recovery_checks", sa.JSON(), nullable=True),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_market_breadth_snapshots_scanned_at",
        "market_breadth_snapshots",
        ["scanned_at"],
        unique=False,
    )

    op.create_table(
        "market_breadth_daily",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("bar_date", sa.Date(), nullable=False),
        sa.Column("cramer_proxy_pct", sa.Float(), nullable=True),
        sa.Column("mcclellan_osc", sa.Float(), nullable=True),
        sa.Column("rana", sa.Float(), nullable=True),
        sa.Column("advances", sa.Integer(), nullable=True),
        sa.Column("declines", sa.Integer(), nullable=True),
        sa.Column("pct_above_50sma", sa.Float(), nullable=True),
        sa.Column("pct_above_200sma", sa.Float(), nullable=True),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("bar_date"),
    )
    op.create_index(
        "ix_market_breadth_daily_bar_date",
        "market_breadth_daily",
        ["bar_date"],
        unique=True,
    )


def downgrade() -> None:
    """Drop Part 3 market breadth tables."""
    op.drop_index("ix_market_breadth_daily_bar_date", table_name="market_breadth_daily")
    op.drop_table("market_breadth_daily")
    op.drop_index("ix_market_breadth_snapshots_scanned_at", table_name="market_breadth_snapshots")
    op.drop_table("market_breadth_snapshots")
