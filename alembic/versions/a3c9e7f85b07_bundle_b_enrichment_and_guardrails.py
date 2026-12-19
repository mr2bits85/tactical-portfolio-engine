"""Bundle B: Expanded Seeking Alpha columns, yfinance fundamentals cache, and security guardrail overrides

Revision ID: a3c9e7f85b07
Revises: f2b8d6e74a06
Create Date: 2026-12-19 15:27:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "a3c9e7f85b07"
down_revision: Union[str, Sequence[str], None] = "f2b8d6e74a06"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Add filterable SA columns to ticker_quant_ratings and create ticker_fundamentals_cache + security_flag_overrides."""
    op.add_column("ticker_quant_ratings", sa.Column("market_cap", sa.Float(), nullable=True))
    op.add_column("ticker_quant_ratings", sa.Column("sector_industry", sa.String(length=120), nullable=True))
    op.add_column("ticker_quant_ratings", sa.Column("sa_target_price", sa.Float(), nullable=True))
    op.add_column("ticker_quant_ratings", sa.Column("risk_tier", sa.Integer(), nullable=True))
    op.add_column("ticker_quant_ratings", sa.Column("risk_flags", sa.JSON(), nullable=True))
    op.create_index(
        "ix_ticker_quant_ratings_risk_tier",
        "ticker_quant_ratings",
        ["risk_tier"],
        unique=False,
    )

    op.create_table(
        "ticker_fundamentals_cache",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("symbol", sa.String(length=20), nullable=False),
        sa.Column("fetched_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("target_mean_price", sa.Float(), nullable=True),
        sa.Column("target_median_price", sa.Float(), nullable=True),
        sa.Column("target_high_price", sa.Float(), nullable=True),
        sa.Column("target_low_price", sa.Float(), nullable=True),
        sa.Column("analyst_count", sa.Integer(), nullable=True),
        sa.Column("recommendation_key", sa.String(length=30), nullable=True),
        sa.Column("recommendation_mean", sa.Float(), nullable=True),
        sa.Column("sector", sa.String(length=100), nullable=True),
        sa.Column("industry", sa.String(length=120), nullable=True),
        sa.Column("quote_type", sa.String(length=40), nullable=True),
        sa.Column("latest_analyst_action_date", sa.Date(), nullable=True),
        sa.Column("fundamentals", sa.JSON(), nullable=True),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("symbol"),
    )
    op.create_index(
        "ix_ticker_fundamentals_cache_symbol",
        "ticker_fundamentals_cache",
        ["symbol"],
        unique=True,
    )

    op.create_table(
        "security_flag_overrides",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("symbol", sa.String(length=20), nullable=False),
        sa.Column("override_tier", sa.Integer(), nullable=False),
        sa.Column("flag_code", sa.String(length=40), nullable=True),
        sa.Column("note", sa.String(length=255), nullable=True),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("symbol"),
    )
    op.create_index(
        "ix_security_flag_overrides_symbol",
        "security_flag_overrides",
        ["symbol"],
        unique=True,
    )


def downgrade() -> None:
    """Revert Bundle B schema additions."""
    op.drop_index("ix_security_flag_overrides_symbol", table_name="security_flag_overrides")
    op.drop_table("security_flag_overrides")
    op.drop_index("ix_ticker_fundamentals_cache_symbol", table_name="ticker_fundamentals_cache")
    op.drop_table("ticker_fundamentals_cache")
    op.drop_index("ix_ticker_quant_ratings_risk_tier", table_name="ticker_quant_ratings")
    op.drop_column("ticker_quant_ratings", "risk_flags")
    op.drop_column("ticker_quant_ratings", "risk_tier")
    op.drop_column("ticker_quant_ratings", "sa_target_price")
    op.drop_column("ticker_quant_ratings", "sector_industry")
    op.drop_column("ticker_quant_ratings", "market_cap")
