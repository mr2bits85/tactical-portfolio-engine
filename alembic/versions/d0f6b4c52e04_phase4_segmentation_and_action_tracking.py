"""Phase 4: Per-user ticker bucket uniqueness and recommendation action tracking columns

Revision ID: d0f6b4c52e04
Revises: c9e5a3b41d03
Create Date: 2026-12-11 14:38:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "d0f6b4c52e04"
down_revision: Union[str, Sequence[str], None] = "c9e5a3b41d03"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Add composite unique constraint on user_ticker_settings and tracking fields on recommendation_actions."""
    op.create_unique_constraint(
        "uq_user_ticker_settings_user_symbol",
        "user_ticker_settings",
        ["user_id", "symbol"],
    )

    op.add_column(
        "recommendation_actions",
        sa.Column("bucket", sa.String(length=20), nullable=True),
    )
    op.add_column(
        "recommendation_actions",
        sa.Column("rule_name", sa.String(length=120), nullable=True),
    )
    op.add_column(
        "recommendation_actions",
        sa.Column("acknowledged_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "recommendation_actions",
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "recommendation_actions",
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.text("true")),
    )


def downgrade() -> None:
    """Revert Phase 4 segmentation and action tracking schema additions."""
    op.drop_column("recommendation_actions", "is_active")
    op.drop_column("recommendation_actions", "expires_at")
    op.drop_column("recommendation_actions", "acknowledged_at")
    op.drop_column("recommendation_actions", "rule_name")
    op.drop_column("recommendation_actions", "bucket")
    op.drop_constraint(
        "uq_user_ticker_settings_user_symbol",
        "user_ticker_settings",
        type_="unique",
    )
