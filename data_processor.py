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
from models import (
    BrokerageAccounts,
    PortfolioSnapshots,
    RecommendationActions,
    UserTickerSettings,
)

logger = logging.getLogger(__name__)

TAX_ROTH = "ROTH"
TAX_DEFERRED = "TAX_DEFERRED"
TAX_TAXABLE = "TAXABLE"


def infer_tax_treatment(account_number: str) -> str:
    """Infer default tax treatment from a brokerage account label (e.g., Fidelity CSV names)."""
    upper = (account_number or "").strip().upper()
    if "ROTH" in upper:
        return TAX_ROTH
    if any(tok in upper for tok in ("IRA", "401", "403B", "HSA", "SEP", "SIMPLE")):
        return TAX_DEFERRED
    return TAX_TAXABLE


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
                    tax_treatment=infer_tax_treatment(clean_acct),
                )
                session.add(account)
                session.flush()
            elif not account.tax_treatment:
                account.tax_treatment = infer_tax_treatment(clean_acct)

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


def clear_user_portfolio_data(
    session: Session,
    user_id: int,
    clear_buckets: bool = False,
    clear_convictions: bool = False,
) -> Dict[str, int]:
    """
    Atomically wipe all brokerage accounts, portfolio snapshots, and active/logged
    recommendation actions for `user_id` ONLY.

    Optionally clears bucket assignments (`category` -> 'Unassigned') and/or
    personal convictions (`conviction_score`/`conviction_updated_at` -> None)
    in `user_ticker_settings` for `user_id`, removing empty rows while preserving
    personal notes if present.
    """
    try:
        acct_ids = list(
            session.execute(
                select(BrokerageAccounts.id).where(BrokerageAccounts.user_id == user_id)
            ).scalars().all()
        )

        positions_deleted = 0
        if acct_ids:
            pos_res = session.execute(
                delete(PortfolioSnapshots).where(PortfolioSnapshots.account_id.in_(acct_ids))
            )
            positions_deleted = int(pos_res.rowcount or 0)

        actions_res = session.execute(
            delete(RecommendationActions).where(RecommendationActions.user_id == user_id)
        )
        actions_deleted = int(actions_res.rowcount or 0)

        acct_res = session.execute(
            delete(BrokerageAccounts).where(BrokerageAccounts.user_id == user_id)
        )
        accounts_deleted = int(acct_res.rowcount or 0)

        buckets_cleared = 0
        convictions_cleared = 0
        if clear_buckets or clear_convictions:
            settings_rows = session.execute(
                select(UserTickerSettings).where(UserTickerSettings.user_id == user_id)
            ).scalars().all()
            for row in settings_rows:
                if clear_buckets and row.category and row.category != "Unassigned":
                    row.category = "Unassigned"
                    row.thesis_status = None
                    row.thesis_guardrail_price = None
                    row.thesis_decided_at = None
                    buckets_cleared += 1
                if clear_convictions and (
                    row.conviction_score is not None or row.conviction_updated_at is not None
                ):
                    row.conviction_score = None
                    row.conviction_updated_at = None
                    convictions_cleared += 1

                # Prune completely empty settings rows (preserve rows that still hold notes or custom stop)
                if (
                    row.category == "Unassigned"
                    and row.conviction_score is None
                    and not (row.notes and row.notes.strip())
                    and row.custom_stop_loss is None
                ):
                    session.delete(row)

        session.commit()
        summary = {
            "accounts_deleted": accounts_deleted,
            "positions_deleted": positions_deleted,
            "actions_deleted": actions_deleted,
            "buckets_cleared": buckets_cleared,
            "convictions_cleared": convictions_cleared,
        }
        logger.info(f"Cleared local test portfolio for user_id={user_id}: {summary}")
        return summary
    except Exception as exc:
        session.rollback()
        logger.error(f"Error clearing portfolio for user_id={user_id}: {exc}", exc_info=True)
        raise
