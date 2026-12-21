"""Part 3A: Add custom_breakout_target override column to user_target_watchlists

Revision ID: c5e1a9b07d09
Revises: b4d0f8a96c08
Create Date: 2026-12-21 13:10:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "c5e1a9b07d09"
down_revision: Union[str, Sequence[str], None] = "b4d0f8a96c08"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Add nullable custom_breakout_target column to user_target_watchlists."""
    op.add_column(
        "user_target_watchlists",
        sa.Column("custom_breakout_target", sa.Float(), nullable=True),
    )


def downgrade() -> None:
    """Remove custom_breakout_target column from user_target_watchlists."""
    op.drop_column("user_target_watchlists", "custom_breakout_target")
