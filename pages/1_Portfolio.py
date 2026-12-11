"""
Tactical Portfolio Engine - Portfolio Holdings Page
Displays user-scoped holdings (Equities/Cash with live fail-closed prices and
fail-closed Seeking Alpha Quant Ratings, plus a dedicated Options section).
Uploads live in the unified Uploads hub (pages/2_Uploads.py).
"""
import os
import sys
from typing import Optional

import pandas as pd
import streamlit as st
from sqlalchemy import select

# Add project root to system path
sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from auth import get_current_user, get_or_create_user_record
from csv_parser import ASSET_CASH, ASSET_EQUITY, ASSET_OPTION
from database import SessionLocal
from market_data_service import DEFAULT_MAX_AGE_MINUTES, MarketDataService
from models import BrokerageAccounts, PortfolioSnapshots
from quant_ratings_service import QUANT_RATING_MAX_AGE_DAYS, QuantRatingsService
from ui_components import (
    format_et_timestamp,
    format_fetched_cell,
    format_market_value_cell,
    format_price_cell,
    format_quant_rating_cell,
    render_sidebar,
)

# ==========================================
# Page Configuration & Styling
# ==========================================

st.set_page_config(
    page_title="Tactical Portfolio Engine - Portfolio",
    page_icon="📈",
    layout="wide",
)


def load_css():
    css_path = os.path.join(os.path.dirname(os.path.dirname(__file__)), "assets", "style.css")
    if os.path.exists(css_path):
        with open(css_path) as f:
            st.markdown(f"<style>{f.read()}</style>", unsafe_allow_html=True)


def _fmt_currency(value: Optional[float]) -> str:
    if value is None or pd.isna(value):
        return "—"
    return f"${float(value):,.2f}"


def _fmt_qty(value: Optional[float]) -> str:
    if value is None or pd.isna(value):
        return "—"
    num = float(value)
    if num.is_integer():
        return f"{int(num):,}"
    return f"{num:,.4f}".rstrip("0").rstrip(".")


load_css()
current_user = get_current_user()
render_sidebar(current_user)

# Header
title_col, upload_link_col = st.columns([4, 1])
with title_col:
    st.title("📊 Portfolio Holdings")
    st.caption(
        f"Holdings & cost basis come from your Fidelity CSV upload. "
        f"Live equity prices expire after {DEFAULT_MAX_AGE_MINUTES} minutes; "
        f"Quant Ratings expire after {QUANT_RATING_MAX_AGE_DAYS} days (both fail closed). "
        "All timestamps shown in Eastern Time (ET)."
    )
with upload_link_col:
    st.write("")
    st.page_link("pages/2_Uploads.py", label="📤 Upload CSV / Ratings", use_container_width=True)

if not current_user or not isinstance(current_user, dict) or not current_user.get("email"):
    st.error("Unable to identify the current user. Set DEV_USER_EMAIL in .streamlit/secrets.toml for local testing.")
    st.stop()

session = SessionLocal()

try:
    current_user_id = current_user.get("id")
    if current_user_id is None:
        user_record = get_or_create_user_record(session, current_user["email"])
        current_user_id = user_record.id

    hdr_col, btn_col = st.columns([4, 1])
    with hdr_col:
        st.subheader("Current Holdings")
    with btn_col:
        force_refresh_holdings = st.button(
            "🔄 Refresh Live Prices",
            type="primary",
            use_container_width=True,
            key="portfolio_refresh_prices",
        )

    stmt = (
        select(
            BrokerageAccounts.account_number,
            PortfolioSnapshots.symbol,
            PortfolioSnapshots.asset_type,
            PortfolioSnapshots.description,
            PortfolioSnapshots.total_quantity,
            PortfolioSnapshots.avg_cost,
            PortfolioSnapshots.basis,
            PortfolioSnapshots.last_price,
            PortfolioSnapshots.value,
            PortfolioSnapshots.capture_date,
            PortfolioSnapshots.snapshot_at,
        )
        .join(PortfolioSnapshots, BrokerageAccounts.id == PortfolioSnapshots.account_id)
        .where(BrokerageAccounts.user_id == current_user_id)
        .order_by(BrokerageAccounts.account_number, PortfolioSnapshots.symbol)
    )

    holdings_records = session.execute(stmt).fetchall()

    if holdings_records:
        equity_cash_rows = [
            r for r in holdings_records if (r.asset_type or ASSET_EQUITY) != ASSET_OPTION
        ]
        option_rows = [
            r for r in holdings_records if (r.asset_type or ASSET_EQUITY) == ASSET_OPTION
        ]

        latest_snapshot_at = max(
            (r.snapshot_at for r in holdings_records if r.snapshot_at is not None),
            default=None,
        )
        latest_capture_date = max(
            (r.capture_date for r in holdings_records if r.capture_date is not None),
            default=None,
        )
        snapshot_label = (
            format_et_timestamp(latest_snapshot_at)
            if latest_snapshot_at is not None
            else (str(latest_capture_date) if latest_capture_date else "Unknown")
        )

        # Fetch live prices & fail-closed Quant Ratings ONLY for EQUITY symbols (never Cash or Options)
        equity_symbols = list(
            dict.fromkeys(
                (r.symbol or "").strip().upper()
                for r in equity_cash_rows
                if (r.asset_type or ASSET_EQUITY) == ASSET_EQUITY
                and r.symbol
                and r.symbol.strip()
            )
        )

        live_quotes = {}
        quant_ratings = {}
        quant_service = QuantRatingsService(session)
        quant_status = quant_service.get_ratings_status()

        if equity_symbols:
            market_service = MarketDataService(session)
            spinner_msg = (
                f"Pulling fresh live prices for {len(equity_symbols)} equity symbol(s)..."
                if force_refresh_holdings
                else f"Loading fresh live prices for {len(equity_symbols)} equity symbol(s)..."
            )
            with st.spinner(spinner_msg):
                live_quotes = market_service.get_quotes(
                    equity_symbols,
                    broker_name="Fidelity",
                    force_refresh=force_refresh_holdings,
                    auto_fetch_missing=True,
                )
            quant_ratings = quant_service.get_ratings(
                equity_symbols,
                broker_name="Fidelity",
            )

        # Build Equities & Cash table
        rows_for_ui = []
        failed_price_symbols = []
        stale_quant_symbols = []
        verified_equities = 0
        fresh_quant_equities = 0
        total_equities = 0

        for row in equity_cash_rows:
            asset_type = row.asset_type or ASSET_EQUITY
            if asset_type == ASSET_CASH:
                qty_val = float(row.total_quantity) if row.total_quantity is not None else 0.0
                rows_for_ui.append(
                    {
                        "Account": row.account_number,
                        "Symbol": row.symbol,
                        "Type": "Cash",
                        "Description": row.description or "",
                        "Quantity": _fmt_qty(row.total_quantity),
                        "Avg Cost": "—",
                        "Basis": "—",
                        "Live Price": "$1.00",
                        "Market Value": f"${qty_val:,.2f}",
                        "Quant Rating": "—",
                        "Last Fetched (ET)": "Cash ($1.00 Par)",
                    }
                )
            else:
                total_equities += 1
                sym_key = (row.symbol or "").strip().upper()
                quote = live_quotes.get(sym_key)
                q_res = quant_ratings.get(sym_key)

                if quote is not None and quote.is_available:
                    verified_equities += 1
                elif sym_key and sym_key not in failed_price_symbols:
                    failed_price_symbols.append(sym_key)

                if q_res is not None and q_res.is_available:
                    fresh_quant_equities += 1
                elif q_res is not None and q_res.is_stale and sym_key not in stale_quant_symbols:
                    stale_quant_symbols.append(sym_key)

                rows_for_ui.append(
                    {
                        "Account": row.account_number,
                        "Symbol": sym_key,
                        "Type": "Equity",
                        "Description": row.description or "",
                        "Quantity": _fmt_qty(row.total_quantity),
                        "Avg Cost": _fmt_currency(row.avg_cost),
                        "Basis": _fmt_currency(row.basis),
                        "Live Price": format_price_cell(quote),
                        "Market Value": format_market_value_cell(row.total_quantity, quote),
                        "Quant Rating": format_quant_rating_cell(q_res),
                        "Last Fetched (ET)": format_fetched_cell(quote),
                    }
                )

        ratings_ts_label = (
            format_et_timestamp(quant_status.latest_uploaded_at)
            if quant_status.latest_uploaded_at is not None
            else "Not uploaded"
        )
        st.info(
            f"Live Equity Prices Verified: **{verified_equities} / {total_equities}** | "
            f"Fresh Quant Ratings: **{fresh_quant_equities} / {total_equities}** "
            f"(Latest Ratings Upload: **{ratings_ts_label}**) | "
            f"Holdings Snapshot As Of: **{snapshot_label}**"
        )

        if failed_price_symbols:
            st.warning(
                f"⚠️ Live prices unavailable for: **{', '.join(failed_price_symbols)}**. "
                "Prices and market values are hidden (fail-closed). "
                "Check **Settings → Symbol Mappings** if a broker symbol needs translation, then click Refresh."
            )

        if stale_quant_symbols:
            st.warning(
                f"⚠️ Seeking Alpha Quant Ratings expired (> {QUANT_RATING_MAX_AGE_DAYS} days old) for: "
                f"**{', '.join(stale_quant_symbols)}**. Expired ratings are hidden (fail-closed). "
                "Upload fresh `.xlsx` exports on the **Uploads** page."
            )

        if rows_for_ui:
            st.markdown("### Equities & Cash")
            st.dataframe(pd.DataFrame(rows_for_ui), use_container_width=True, hide_index=True)

        # Dedicated Options Section (pre-Phase 5)
        if option_rows:
            st.markdown("---")
            st.markdown("### Options Holdings")
            st.info(
                f"ℹ️ Prices are based on value at time of upload ({snapshot_label}). "
                "Live pricing coming in the future."
            )

            option_table_rows = []
            for row in option_rows:
                option_table_rows.append(
                    {
                        "Account": row.account_number,
                        "Contract": row.symbol,
                        "Description": row.description or "",
                        "Contracts": _fmt_qty(row.total_quantity),
                        "Avg Cost": _fmt_currency(row.avg_cost),
                        "Basis": _fmt_currency(row.basis),
                        "Upload Price": _fmt_currency(row.last_price),
                        "Upload Value": _fmt_currency(row.value),
                    }
                )
            st.dataframe(pd.DataFrame(option_table_rows), use_container_width=True, hide_index=True)
    else:
        st.warning(
            "No active holdings found for your account. Head to the **Uploads** page to import a Fidelity Trader Plus CSV."
        )
        st.page_link("pages/2_Uploads.py", label="Go to Uploads →", icon="📤")

except Exception as exc:
    st.error(f"An error occurred: {exc}")
finally:
    session.close()

# Footer
st.markdown("---")
st.caption("Tactical Portfolio Engine v1.0.0")
