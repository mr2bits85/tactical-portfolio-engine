"""
Data processing engine for safely committing verified portfolio uploads to the database.

Handles user-scoped Authoritative State Override for portfolio snapshots:
- Strictly isolates brokerage accounts and snapshots per `user_id`.
- Wipes and replaces holdings for all accounts present in the uploaded CSV.
- Detects existing non-empty accounts missing from the CSV so the UI can require
  explicit user confirmation before wiping them.
"""
from datetime import datetime, timezone
import logging
from typing import Any, Dict, Iterable, List, Optional, Union

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from csv_parser import ASSET_EQUITY, EASTERN_TZ, ParsedPortfolioUpload
from models import BrokerageAccounts, PortfolioSnapshots

logger = logging.getLogger(__name__)


def find_missing_user_accounts(
    session: Session,
    user_id: int,
    incoming_account_numbers: Iterable[str],
    broker_name: str = "Fidelity",
) -> List[Dict[str, Any]]:
    """
    Find existing brokerage accounts for `user_id` + `broker_name` that currently
    have holdings in `portfolio_snapshots` but are absent from `incoming_account_numbers`.
    """
    incoming_set = {acct.strip() for acct in incoming_account_numbers if acct and acct.strip()}

    stmt = (
        select(
            BrokerageAccounts.id,
            BrokerageAccounts.account_number,
            func.count(PortfolioSnapshots.id).label("position_count"),
        )
        .join(PortfolioSnapshots, BrokerageAccounts.id == PortfolioSnapshots.account_id)
        .where(
            BrokerageAccounts.user_id == user_id,
            BrokerageAccounts.broker_name == broker_name,
        )
        .group_by(BrokerageAccounts.id, BrokerageAccounts.account_number)
        .having(func.count(PortfolioSnapshots.id) > 0)
        .order_by(BrokerageAccounts.account_number)
    )

    rows = session.execute(stmt).fetchall()
    missing: List[Dict[str, Any]] = []
    for row in rows:
        if row.account_number not in incoming_set:
            missing.append(
                {
                    "account_id": row.id,
                    "account_number": row.account_number,
                    "position_count": int(row.position_count),
                }
            )
    return missing


def execute_state_override(
    parsed_upload: Union[ParsedPortfolioUpload, Dict[str, List[Dict[str, Any]]]],
    session: Session,
    user_id: int,
    accounts_to_wipe: Optional[Iterable[str]] = None,
    broker_name: str = "Fidelity",
) -> Dict[str, int]:
    """
    Authoritative, user-scoped State Override:
    1. For each account present in `parsed_upload`: wipes existing snapshots and
       inserts the fresh parsed holdings atomically.
    2. For each missing account explicitly listed in `accounts_to_wipe`: wipes its
       existing snapshots (confirming 0 holdings). Unlisted missing accounts are
       preserved untouched.

    Executes as a single atomic transaction.
    """
    if isinstance(parsed_upload, ParsedPortfolioUpload):
        parsed_accounts = parsed_upload.accounts
        snapshot_at = parsed_upload.exported_at or datetime.now(timezone.utc)
    else:
        parsed_accounts = parsed_upload
        snapshot_at = datetime.now(timezone.utc)

    capture_date = snapshot_at.astimezone(EASTERN_TZ).date()
    wipe_set = {acct.strip() for acct in (accounts_to_wipe or []) if acct and acct.strip()}

    accounts_updated = 0
    positions_saved = 0
    accounts_wiped = 0
    positions_wiped = 0

    try:
        # 1. Wipe & replace all accounts present in the CSV
        for account_str, holdings in parsed_accounts.items():
            clean_acct = account_str.strip()
            stmt = select(BrokerageAccounts).where(
                BrokerageAccounts.user_id == user_id,
                BrokerageAccounts.broker_name == broker_name,
                BrokerageAccounts.account_number == clean_acct,
            )
            account = session.execute(stmt).scalar_one_or_none()

            if account is None:
                account = BrokerageAccounts(
                    user_id=user_id,
                    broker_name=broker_name,
                    account_number=clean_acct,
                )
                session.add(account)
                session.flush()

            session.execute(
                delete(PortfolioSnapshots).where(PortfolioSnapshots.account_id == account.id)
            )

            for item in holdings:
                snapshot = PortfolioSnapshots(
                    account_id=account.id,
                    symbol=item["symbol"],
                    asset_type=item.get("asset_type", ASSET_EQUITY),
                    description=item.get("description"),
                    total_quantity=item["quantity"],
                    last_price=item.get("last_price"),
                    avg_cost=item.get("avg_cost"),
                    basis=item.get("basis"),
                    value=item.get("value"),
                    earnings_date=item.get("earnings_date"),
                    div_ex_date=item.get("div_ex_date"),
                    capture_date=capture_date,
                    snapshot_at=snapshot_at,
                    is_approved=True,
                )
                session.add(snapshot)
                positions_saved += 1

            accounts_updated += 1
            wipe_set.discard(clean_acct)

        # 2. Wipe any missing accounts explicitly confirmed as empty by the user
        for missing_acct in sorted(wipe_set):
            stmt = select(BrokerageAccounts).where(
                BrokerageAccounts.user_id == user_id,
                BrokerageAccounts.broker_name == broker_name,
                BrokerageAccounts.account_number == missing_acct,
            )
            account = session.execute(stmt).scalar_one_or_none()
            if account is not None:
                del_res = session.execute(
                    delete(PortfolioSnapshots).where(PortfolioSnapshots.account_id == account.id)
                )
                deleted_count = int(del_res.rowcount or 0)
                if deleted_count > 0:
                    accounts_wiped += 1
                    positions_wiped += deleted_count

        session.commit()
        summary = {
            "accounts_updated": accounts_updated,
            "positions_saved": positions_saved,
            "accounts_wiped": accounts_wiped,
            "positions_wiped": positions_wiped,
        }
        logger.info(f"State override committed for user_id={user_id}: {summary}")
        return summary

    except Exception as exc:
        session.rollback()
        logger.error(f"Error during state override for user_id={user_id}: {exc}", exc_info=True)
        raise
