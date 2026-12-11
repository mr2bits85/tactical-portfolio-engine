"""
Tactical Portfolio Engine - Portfolio Holdings Page
Displays user-scoped holdings (Equities/Cash with live fail-closed prices,
plus a dedicated Options section) and handles Fidelity Trader Plus CSV ingestion.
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
from csv_parser import (
    ASSET_CASH,
    ASSET_EQUITY,
    ASSET_OPTION,
    FidelityPortfolioParser,
    ParsedPortfolioUpload,
)
from data_processor import execute_state_override, find_missing_user_accounts
from database import SessionLocal
from market_data_service import DEFAULT_MAX_AGE_MINUTES, MarketDataService
from models import BrokerageAccounts, PortfolioSnapshots
from ui_components import (
    format_et_timestamp,
    format_fetched_cell,
    format_market_value_cell,
    format_price_cell,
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


def _reset_upload_state():
    st.session_state.upload_step = 1
    st.session_state.parsed_upload = None


load_css()
current_user = get_current_user()

# Sidebar navigation (consistent across all pages)
with st.sidebar:
    st.title("Navigation")
    if current_user:
        email = current_user.get("email", "Unknown") if isinstance(current_user, dict) else str(current_user)
        st.success(f"Logged in as: {email}")
        if isinstance(current_user, dict) and current_user.get("role") == "admin":
            st.success("🔑 Admin")
    else:
        st.warning("Running in development mode")

    st.markdown("---")
    st.page_link("app.py", label="📊 Dashboard", icon="🏠")
    st.page_link("pages/1_Portfolio.py", label="📈 Portfolio", icon="📁")
    st.page_link("pages/3_TQQQ_Manager.py", label="📊 TQQQ Manager", icon="📈")
    st.page_link("pages/4_Discovery.py", label="🔍 Discovery", icon="🔎")
    st.page_link("pages/5_Settings.py", label="⚙️ Settings", icon="⚙️")
    st.page_link("pages/_2_Resolution_Center.py", label="🔧 Resolution Center", icon="🔧")

# Header
st.title("📊 Portfolio Holdings")
st.caption("View current holdings with live prices and upload Fidelity Trader Plus CSV exports.")

if not current_user or not isinstance(current_user, dict) or not current_user.get("email"):
    st.error("Unable to identify the current user. Set DEV_USER_EMAIL in .streamlit/secrets.toml for local testing.")
    st.stop()

# Show one-shot flash message after a completed upload
upload_flash = st.session_state.pop("upload_success_msg", None)
if upload_flash:
    st.success(upload_flash)

# Initialize upload workflow state
if "upload_step" not in st.session_state:
    st.session_state.upload_step = 1
if "parsed_upload" not in st.session_state:
    st.session_state.parsed_upload = None

session = SessionLocal()

try:
    current_user_id = current_user.get("id")
    if current_user_id is None:
        user_record = get_or_create_user_record(session, current_user["email"])
        current_user_id = user_record.id

    tab1, tab2 = st.tabs(["🎯 Holdings", "📤 Upload Holdings"])

    # ------------------------------------------
    # Tab 1: Current Holdings (User-Scoped)
    # ------------------------------------------
    with tab1:
        hdr_col, btn_col = st.columns([4, 1])
        with hdr_col:
            st.subheader("Current Holdings")
            st.caption(
                f"Holdings & cost basis come from your Fidelity CSV upload. "
                f"Live equity prices expire after {DEFAULT_MAX_AGE_MINUTES} minutes and fail closed if unavailable. "
                "All timestamps shown in Eastern Time (ET)."
            )
        with btn_col:
            st.write("")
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

            # Fetch live prices ONLY for EQUITY symbols (never Cash or Options)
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

            # Build Equities & Cash table
            rows_for_ui = []
            failed_symbols = []
            verified_equities = 0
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
                            "Last Fetched (ET)": "Cash ($1.00 Par)",
                        }
                    )
                else:
                    total_equities += 1
                    sym_key = (row.symbol or "").strip().upper()
                    quote = live_quotes.get(sym_key)
                    if quote is not None and quote.is_available:
                        verified_equities += 1
                    elif sym_key and sym_key not in failed_symbols:
                        failed_symbols.append(sym_key)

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
                            "Last Fetched (ET)": format_fetched_cell(quote),
                        }
                    )

            st.info(
                f"Live Equity Prices Verified: **{verified_equities} / {total_equities}** | "
                f"Holdings Snapshot As Of: **{snapshot_label}**"
            )

            if failed_symbols:
                st.warning(
                    f"⚠️ Live prices unavailable for: **{', '.join(failed_symbols)}**. "
                    "Prices and market values are hidden (fail-closed). "
                    "Check **Settings → Symbol Mappings** if a broker symbol needs translation, then click Refresh."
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
            st.warning("No active holdings found for your account. Use the 'Upload Holdings' tab to import a Fidelity Trader Plus CSV.")

    # ------------------------------------------
    # Tab 2: Fidelity Trader Plus Ingestion Pipeline
    # ------------------------------------------
    with tab2:
        st.subheader("Upload Fidelity Trader Plus CSV")
        st.caption(
            "Required columns: **Account, Symbol, Quantity, Basis** (in any order). "
            "Optional columns ($ Avg Cost, Description, Earnings Date, Div Ex-Date, Last, Value) are used if present; extra columns are ignored."
        )

        # Step 1: Select & Parse CSV
        if st.session_state.upload_step == 1:
            uploaded_file = st.file_uploader(
                "Choose a Fidelity Trader Plus CSV export",
                type=["csv"],
                help="Export Positions (All Accounts) from Fidelity Trader Plus as CSV.",
                key="fidelity_csv_uploader",
            )

            if uploaded_file is not None:
                st.write(f"**Filename:** `{uploaded_file.name}` ({uploaded_file.size:,} bytes)")

                if st.button("Parse CSV & Preview", type="primary", key="parse_csv_btn"):
                    with st.spinner("Parsing Fidelity Trader Plus CSV..."):
                        try:
                            raw_bytes = uploaded_file.getvalue()
                            try:
                                file_contents = raw_bytes.decode("utf-8-sig")
                            except UnicodeDecodeError:
                                file_contents = raw_bytes.decode("latin-1")

                            parsed_upload = FidelityPortfolioParser.parse_csv(file_contents)
                            if parsed_upload.total_positions == 0:
                                st.error("No valid holdings rows were found in the uploaded CSV.")
                            else:
                                st.session_state.parsed_upload = parsed_upload
                                st.session_state.upload_step = 2
                                st.rerun()
                        except Exception as exc:
                            st.error(f"Error parsing CSV: {exc}")
                            st.session_state.parsed_upload = None

        # Step 2: Review Preview
        elif st.session_state.upload_step == 2:
            parsed_upload: Optional[ParsedPortfolioUpload] = st.session_state.parsed_upload
            if parsed_upload is None:
                _reset_upload_state()
                st.rerun()

            st.markdown("### Step 2: Preview Incoming Holdings")

            export_ts_label = (
                format_et_timestamp(parsed_upload.exported_at)
                if parsed_upload.exported_at is not None
                else "Not detected in file (will use upload time)"
            )
            counts = parsed_upload.counts_by_asset_type

            m1, m2, m3, m4 = st.columns(4)
            m1.metric("Accounts", len(parsed_upload.accounts))
            m2.metric("Equities", counts.get(ASSET_EQUITY, 0))
            m3.metric("Cash", counts.get(ASSET_CASH, 0))
            m4.metric("Options", counts.get(ASSET_OPTION, 0))
            st.caption(f"Detected Export Timestamp (ET): **{export_ts_label}**")

            if parsed_upload.warnings:
                with st.expander(f"Parser Notices ({len(parsed_upload.warnings)})"):
                    for w in parsed_upload.warnings:
                        st.write(f"- {w}")

            for acct_name, holdings in parsed_upload.accounts.items():
                st.markdown(f"#### Account: `{acct_name}` ({len(holdings)} position(s))")
                preview_rows = [
                    {
                        "Symbol": h["symbol"],
                        "Type": h["asset_type"],
                        "Quantity": _fmt_qty(h["quantity"]),
                        "Avg Cost": _fmt_currency(h["avg_cost"]),
                        "Basis": _fmt_currency(h["basis"]),
                        "Description": h["description"] or "",
                    }
                    for h in holdings
                ]
                st.dataframe(pd.DataFrame(preview_rows), use_container_width=True, hide_index=True)

            col1, col2 = st.columns(2)
            with col1:
                if st.button("Accept Preview & Continue to Confirmation", type="primary", key="accept_preview_btn"):
                    st.session_state.upload_step = 3
                    st.rerun()
            with col2:
                if st.button("Reject & Start Over", key="reject_preview_btn"):
                    _reset_upload_state()
                    st.rerun()

        # Step 3: Confirm & Missing-Account Safety Guard
        elif st.session_state.upload_step == 3:
            parsed_upload = st.session_state.parsed_upload
            if parsed_upload is None:
                _reset_upload_state()
                st.rerun()

            st.markdown("### Step 3: Confirm & Save Portfolio State")
            st.warning(
                "⚠️ **Authoritative Replace:** Confirming will **wipe and replace** existing holdings "
                "for every account included in this CSV."
            )

            summary_rows = []
            for acct_name, holdings in parsed_upload.accounts.items():
                eq_cnt = sum(1 for h in holdings if h["asset_type"] == ASSET_EQUITY)
                cash_cnt = sum(1 for h in holdings if h["asset_type"] == ASSET_CASH)
                opt_cnt = sum(1 for h in holdings if h["asset_type"] == ASSET_OPTION)
                summary_rows.append(
                    {
                        "Account": acct_name,
                        "Total Positions": len(holdings),
                        "Equities": eq_cnt,
                        "Cash": cash_cnt,
                        "Options": opt_cnt,
                        "Action": "Wipe & Replace",
                    }
                )
            st.dataframe(pd.DataFrame(summary_rows), use_container_width=True, hide_index=True)

            # Check for existing non-empty Fidelity accounts NOT present in this CSV
            missing_accounts = find_missing_user_accounts(
                session,
                user_id=current_user_id,
                incoming_account_numbers=parsed_upload.account_names,
                broker_name="Fidelity",
            )

            confirmed_wipes = []
            if missing_accounts:
                st.markdown("---")
                st.warning(
                    "⚠️ **Expected Account(s) Missing From This CSV:** "
                    "The following account(s) currently have holdings in your portfolio but were not in this file. "
                    "By default, their existing holdings will be **kept**. Check an account ONLY to confirm it now has **0 holdings** and should be wiped."
                )
                for missing in missing_accounts:
                    acct_num = missing["account_number"]
                    pos_cnt = missing["position_count"]
                    checked = st.checkbox(
                        f"Confirm `{acct_num}` now has 0 holdings (wipe {pos_cnt} existing position(s))",
                        value=False,
                        key=f"confirm_wipe_missing_{missing['account_id']}",
                    )
                    if checked:
                        confirmed_wipes.append(acct_num)

            col1, col2 = st.columns(2)
            with col1:
                if st.button("Confirm & Overwrite Portfolio State", type="primary", key="confirm_override_btn"):
                    try:
                        result = execute_state_override(
                            parsed_upload,
                            session,
                            user_id=current_user_id,
                            accounts_to_wipe=confirmed_wipes,
                            broker_name="Fidelity",
                        )
                        msg = (
                            f"✅ Portfolio updated! Saved **{result['positions_saved']}** position(s) "
                            f"across **{result['accounts_updated']}** account(s)."
                        )
                        if result["accounts_wiped"] > 0:
                            msg += (
                                f" Also cleared **{result['positions_wiped']}** position(s) from "
                                f"**{result['accounts_wiped']}** confirmed-empty account(s)."
                            )
                        st.session_state.upload_success_msg = msg
                        _reset_upload_state()
                        st.rerun()
                    except Exception as exc:
                        session.rollback()
                        st.error(f"Error saving portfolio state: {exc}")
            with col2:
                if st.button("Back / Cancel", key="cancel_override_btn"):
                    _reset_upload_state()
                    st.rerun()

except Exception as exc:
    st.error(f"An error occurred: {exc}")
finally:
    session.close()

# Footer
st.markdown("---")
st.caption("Tactical Portfolio Engine v1.0.0")
