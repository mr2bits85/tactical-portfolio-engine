"""Bundle A: Core Thesis Review decisions and After-Hours Gameplan checklist

Revision ID: f2b8d6e74a06
Revises: e1a7c5d63f05
Create Date: 2026-12-19 14:32:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "f2b8d6e74a06"
down_revision: Union[str, Sequence[str], None] = "e1a7c5d63f05"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Add thesis decision columns on user_ticker_settings and create user_gameplan_items."""
    op.add_column(
        "user_ticker_settings",
        sa.Column("thesis_status", sa.String(length=30), nullable=True),
    )
    op.add_column(
        "user_ticker_settings",
        sa.Column("thesis_guardrail_price", sa.Float(), nullable=True),
    )
    op.add_column(
        "user_ticker_settings",
        sa.Column("thesis_decided_at", sa.DateTime(timezone=True), nullable=True),
    )

    op.create_table(
        "user_gameplan_items",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("text", sa.Text(), nullable=False),
        sa.Column("symbol", sa.String(length=20), nullable=True),
        sa.Column("sort_order", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("is_completed", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_user_gameplan_items_user_id",
        "user_gameplan_items",
        ["user_id"],
        unique=False,
    )


def downgrade() -> None:
    """Revert Bundle A schema additions."""
    op.drop_index("ix_user_gameplan_items_user_id", table_name="user_gameplan_items")
    op.drop_table("user_gameplan_items")
    op.drop_column("user_ticker_settings", "thesis_decided_at")
    op.drop_column("user_ticker_settings", "thesis_guardrail_price")
    op.drop_column("user_ticker_settings", "thesis_status")
