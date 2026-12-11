"""Phase 2 Steps 4 & 5: Seeking Alpha Quant Ratings schema and UTC upload timestamps

Revision ID: c9e5a3b41d03
Revises: b8d4f1a29c02
Create Date: 2026-12-11 09:54:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "c9e5a3b41d03"
down_revision: Union[str, Sequence[str], None] = "b8d4f1a29c02"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade ticker_quant_ratings to typed Seeking Alpha rating columns + unique symbol."""
    # Clear any legacy untyped JSON rows that lack mandatory quant_rating/uploaded_at
    op.execute("DELETE FROM ticker_quant_ratings")

    op.add_column(
        "ticker_quant_ratings",
        sa.Column("asset_class", sa.String(length=20), nullable=True),
    )
    op.add_column(
        "ticker_quant_ratings",
        sa.Column("name", sa.String(length=255), nullable=True),
    )
    op.add_column(
        "ticker_quant_ratings",
        sa.Column("quant_rating", sa.Float(), nullable=False),
    )
    op.add_column(
        "ticker_quant_ratings",
        sa.Column("sa_analyst_rating", sa.Float(), nullable=True),
    )
    op.add_column(
        "ticker_quant_ratings",
        sa.Column("wall_street_rating", sa.Float(), nullable=True),
    )
    op.add_column(
        "ticker_quant_ratings",
        sa.Column("quant_ranking", sa.Integer(), nullable=True),
    )
    op.add_column(
        "ticker_quant_ratings",
        sa.Column("uploaded_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_unique_constraint(
        "uq_ticker_quant_ratings_symbol",
        "ticker_quant_ratings",
        ["symbol"],
    )


def downgrade() -> None:
    """Revert Phase 2 Steps 4 & 5 ticker_quant_ratings schema changes."""
    op.drop_constraint(
        "uq_ticker_quant_ratings_symbol",
        "ticker_quant_ratings",
        type_="unique",
    )
    op.drop_column("ticker_quant_ratings", "uploaded_at")
    op.drop_column("ticker_quant_ratings", "quant_ranking")
    op.drop_column("ticker_quant_ratings", "wall_street_rating")
    op.drop_column("ticker_quant_ratings", "sa_analyst_rating")
    op.drop_column("ticker_quant_ratings", "quant_rating")
    op.drop_column("ticker_quant_ratings", "name")
    op.drop_column("ticker_quant_ratings", "asset_class")
