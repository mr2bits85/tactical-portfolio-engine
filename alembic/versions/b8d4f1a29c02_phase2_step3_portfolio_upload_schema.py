"""Phase 2 Step 3: Multi-user brokerage account uniqueness and portfolio snapshot metadata

Revision ID: b8d4f1a29c02
Revises: a7c9e2f14b01
Create Date: 2026-12-10 23:52:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "b8d4f1a29c02"
down_revision: Union[str, Sequence[str], None] = "a7c9e2f14b01"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade brokerage_accounts and portfolio_snapshots for multi-user Fidelity uploads."""
    # Replace global account_number uniqueness with per-(user, broker, account_number) uniqueness
    op.drop_constraint(
        "brokerage_accounts_account_number_key",
        "brokerage_accounts",
        type_="unique",
    )
    op.create_unique_constraint(
        "uq_brokerage_account_user_broker_num",
        "brokerage_accounts",
        ["user_id", "broker_name", "account_number"],
    )

    # Widen symbol for OCC options / Cash (SPAXX) and add asset_type + UTC snapshot_at
    op.alter_column(
        "portfolio_snapshots",
        "symbol",
        existing_type=sa.String(length=20),
        type_=sa.String(length=30),
        existing_nullable=False,
    )
    op.add_column(
        "portfolio_snapshots",
        sa.Column(
            "asset_type",
            sa.String(length=20),
            nullable=False,
            server_default="EQUITY",
        ),
    )
    op.add_column(
        "portfolio_snapshots",
        sa.Column(
            "snapshot_at",
            sa.DateTime(timezone=True),
            nullable=True,
        ),
    )


def downgrade() -> None:
    """Revert Phase 2 Step 3 schema additions."""
    op.drop_column("portfolio_snapshots", "snapshot_at")
    op.drop_column("portfolio_snapshots", "asset_type")
    op.alter_column(
        "portfolio_snapshots",
        "symbol",
        existing_type=sa.String(length=30),
        type_=sa.String(length=20),
        existing_nullable=False,
    )

    op.drop_constraint(
        "uq_brokerage_account_user_broker_num",
        "brokerage_accounts",
        type_="unique",
    )
    op.create_unique_constraint(
        "brokerage_accounts_account_number_key",
        "brokerage_accounts",
        ["account_number"],
    )
