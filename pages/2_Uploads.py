"""
Tactical Portfolio Engine - Unified Data Uploads Hub
Accessible to all authenticated users:
- Tab 1: Portfolio Holdings (Fidelity Trader Plus CSV, user-scoped)
- Tab 2: Seeking Alpha Quant Ratings (.xlsx, global upsert with 7-day freshness)
"""
import os
import sys
from typing import List, Optional

import pandas as pd
import streamlit as st

sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from auth import get_current_user, get_or_create_user_record, is_local_dev_user
from csv_parser import (
    ASSET_CASH,
    ASSET_EQUITY,
    ASSET_OPTION,
    FidelityPortfolioParser,
    ParsedPortfolioUpload,
)
from data_processor import (
    clear_user_portfolio_data,
    execute_state_override,
    find_missing_user_accounts,
)
from database import SessionLocal
from quant_ratings_service import (
    QUANT_RATING_MAX_AGE_DAYS,
    ParsedQuantUpload,
    QuantRatingsService,
    parse_seeking_alpha_xlsx,
)
from ui_components import format_et_timestamp, render_sidebar

st.set_page_config(
    page_title="Tactical Portfolio Engine - Uploads",
    page_icon="📤",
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


def _reset_portfolio_upload_state():
    st.session_state.upload_step = 1
    st.session_state.parsed_upload = None


def _reset_quant_upload_state():
    st.session_state.parsed_quant_uploads = None


load_css()
current_user = get_current_user()
render_sidebar(current_user)

st.title("📤 Data Uploads")
st.caption(
    "Upload your personal Fidelity Trader Plus CSV holdings or refresh global Seeking Alpha Quant Ratings."
)

if not current_user or not isinstance(current_user, dict) or not current_user.get("email"):
    st.error("Unable to identify the current user. Set DEV_USER_EMAIL in .streamlit/secrets.toml for local testing.")
    st.stop()

# One-shot flash messages
portfolio_flash = st.session_state.pop("upload_success_msg", None)
if portfolio_flash:
    st.success(portfolio_flash)
    st.page_link("pages/1_Portfolio.py", label="View Updated Portfolio Holdings →", icon="📈")

quant_flash = st.session_state.pop("quant_upload_success_msg", None)
if quant_flash:
    st.success(quant_flash)

# Initialize session state
if "upload_step" not in st.session_state:
    st.session_state.upload_step = 1
if "parsed_upload" not in st.session_state:
    st.session_state.parsed_upload = None
if "parsed_quant_uploads" not in st.session_state:
    st.session_state.parsed_quant_uploads = None

session = SessionLocal()

try:
    current_user_id = current_user.get("id")
    if current_user_id is None:
        user_record = get_or_create_user_record(session, current_user["email"])
        current_user_id = user_record.id

    tab_portfolio, tab_quant = st.tabs(
        ["📈 Portfolio Holdings (Fidelity CSV)", "⭐ Seeking Alpha Quant Ratings (.xlsx)"]
    )

    # ==========================================================
    # Tab 1: Fidelity Trader Plus CSV Upload (User-Scoped)
    # ==========================================================
    with tab_portfolio:
        st.subheader("Upload Fidelity Trader Plus CSV")
        st.caption(
            "Scoped to your account only. Required columns: **Account, Symbol, Quantity, Basis** (in any order). "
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
                _reset_portfolio_upload_state()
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
                if st.button(
                    "Accept Preview & Continue to Confirmation",
                    type="primary",
                    key="accept_preview_btn",
                ):
                    st.session_state.upload_step = 3
                    st.rerun()
            with col2:
                if st.button("Reject & Start Over", key="reject_preview_btn"):
                    _reset_portfolio_upload_state()
                    st.rerun()

        # Step 3: Confirm & Smart Missing-Account Safety Guard
        elif st.session_state.upload_step == 3:
            parsed_upload = st.session_state.parsed_upload
            if parsed_upload is None:
                _reset_portfolio_upload_state()
                st.rerun()

            st.markdown("### Step 3: Confirm & Save Portfolio State")

            # Check existing Fidelity accounts for this user so we only warn when appropriate
            from sqlalchemy import select as _sa_select
            from models import BrokerageAccounts as _BrokerageAccounts

            existing_acct_nums = set(
                session.execute(
                    _sa_select(_BrokerageAccounts.account_number).where(
                        _BrokerageAccounts.user_id == current_user_id,
                        _BrokerageAccounts.broker_name == "Fidelity",
                    )
                ).scalars().all()
            )
            is_first_upload = len(existing_acct_nums) == 0

            missing_accounts = find_missing_user_accounts(
                session,
                user_id=current_user_id,
                incoming_account_numbers=parsed_upload.account_names,
                broker_name="Fidelity",
            )

            summary_rows = []
            for acct_name, holdings in parsed_upload.accounts.items():
                eq_cnt = sum(1 for h in holdings if h["asset_type"] == ASSET_EQUITY)
                cash_cnt = sum(1 for h in holdings if h["asset_type"] == ASSET_CASH)
                opt_cnt = sum(1 for h in holdings if h["asset_type"] == ASSET_OPTION)
                action_label = (
                    "New Account"
                    if acct_name not in existing_acct_nums
                    else "Update Holdings"
                )
                summary_rows.append(
                    {
                        "Account": acct_name,
                        "Total Positions": len(holdings),
                        "Equities": eq_cnt,
                        "Cash": cash_cnt,
                        "Options": opt_cnt,
                        "Action": action_label,
                    }
                )
            st.dataframe(pd.DataFrame(summary_rows), use_container_width=True, hide_index=True)

            accounts_to_wipe: List[str] = []
            if missing_accounts:
                st.markdown("---")
                st.warning(
                    "⚠️ **Warning:** The accounts listed below had 0 holdings in the CSV uploaded. "
                    "Verify that these accounts are no longer active before proceeding. "
                    "These accounts will be wiped and removed if you continue."
                )
                missing_table = [
                    {
                        "Empty Account (0 Holdings in CSV)": m["account_number"],
                        "Currently Stored Positions": m["position_count"],
                        "Action If You Continue": "Wipe & Remove Holdings",
                    }
                    for m in missing_accounts
                ]
                st.dataframe(pd.DataFrame(missing_table), use_container_width=True, hide_index=True)
                accounts_to_wipe = [m["account_number"] for m in missing_accounts]

            confirm_btn_label = (
                "Confirm & Save Portfolio"
                if is_first_upload
                else (
                    "Confirm & Continue (Wipe Empty Accounts)"
                    if missing_accounts
                    else "Confirm & Update Portfolio"
                )
            )

            col1, col2 = st.columns(2)
            with col1:
                if st.button(confirm_btn_label, type="primary", key="confirm_override_btn"):
                    try:
                        result = execute_state_override(
                            parsed_upload,
                            session,
                            user_id=current_user_id,
                            accounts_to_wipe=accounts_to_wipe,
                            broker_name="Fidelity",
                        )
                        msg = (
                            f"✅ Portfolio updated! Saved **{result['positions_saved']}** position(s) "
                            f"across **{result['accounts_updated']}** account(s)."
                        )
                        if result["accounts_wiped"] > 0:
                            msg += (
                                f" Also cleared **{result['positions_wiped']}** position(s) from "
                                f"**{result['accounts_wiped']}** empty account(s)."
                            )
                        st.session_state.upload_success_msg = msg
                        _reset_portfolio_upload_state()
                        st.rerun()
                    except Exception as exc:
                        session.rollback()
                        st.error(f"Error saving portfolio state: {exc}")
            with col2:
                if st.button("Back / Cancel", key="cancel_override_btn"):
                    _reset_portfolio_upload_state()
                    st.rerun()

        # Local-Dev-Only Testing Utility: Wipe Local Test Account Portfolio
        if is_local_dev_user(current_user):
            st.markdown("---")
            with st.expander("🧪 Local Dev Tools: Clear Test Portfolio", expanded=False):
                dev_email_label = current_user.get("email", "local_tester@development.local")
                st.caption(
                    f"Visible **only** in local development for `{dev_email_label}` "
                    "(automatically disabled on Cloud Run / IAP). "
                    "Deletes brokerage accounts, holdings snapshots, and logged action acknowledgements "
                    "for this local test user only."
                )
                wipe_buckets = st.checkbox(
                    "Also clear Core / Momentum bucket assignments",
                    value=False,
                    key="dev_wipe_buckets_cb",
                )
                wipe_convictions = st.checkbox(
                    "Also clear personal conviction ratings (1–5)",
                    value=False,
                    key="dev_wipe_convictions_cb",
                )
                confirm_wipe = st.checkbox(
                    f"I confirm I want to wipe all portfolio accounts & holdings for {dev_email_label}",
                    value=False,
                    key="dev_wipe_confirm_cb",
                )
                if st.button(
                    "🗑️ Clear Local Test Portfolio",
                    type="primary",
                    disabled=not confirm_wipe,
                    key="dev_wipe_execute_btn",
                ):
                    try:
                        wipe_res = clear_user_portfolio_data(
                            session,
                            user_id=current_user_id,
                            clear_buckets=wipe_buckets,
                            clear_convictions=wipe_convictions,
                        )
                        parts = [
                            f"**{wipe_res['positions_deleted']}** holding(s)",
                            f"**{wipe_res['accounts_deleted']}** account(s)",
                            f"**{wipe_res['actions_deleted']}** logged action(s)",
                        ]
                        if wipe_buckets:
                            parts.append(f"**{wipe_res['buckets_cleared']}** bucket assignment(s)")
                        if wipe_convictions:
                            parts.append(f"**{wipe_res['convictions_cleared']}** conviction(s)")
                        st.session_state.upload_success_msg = (
                            f"🧹 Cleared local test portfolio (`{dev_email_label}`): removed "
                            + ", ".join(parts)
                            + "."
                        )
                        _reset_portfolio_upload_state()
                        st.rerun()
                    except Exception as exc:
                        st.error(f"Error clearing local test portfolio: {exc}")

    # ==========================================================
    # Tab 2: Seeking Alpha Quant Ratings Upload (Global Upsert)
    # ==========================================================
    with tab_quant:
        st.subheader("Upload Seeking Alpha Quant Ratings (.xlsx)")
        st.caption(
            f"Shared globally across all users. Upsert-only: rows with a valid numeric **Quant Rating** "
            f"(or **Quant Score**) update ratings and timestamps; omitted symbols retain prior ratings until "
            f"they expire after **{QUANT_RATING_MAX_AGE_DAYS} days** (fail-closed). Seeking Alpha prices are ignored."
        )

        quant_service = QuantRatingsService(session)
        status = quant_service.get_ratings_status()

        # Current Database Freshness Summary
        s1, s2, s3 = st.columns(3)
        with s1:
            st.metric("Fresh Stocks Ratings", f"{status.stock_fresh:,} / {status.stock_total:,}")
            if status.stock_latest_uploaded_at:
                st.caption(f"Latest Upload: {format_et_timestamp(status.stock_latest_uploaded_at)}")
            else:
                st.caption("No Stocks export uploaded yet")
        with s2:
            st.metric("Fresh ETFs Ratings", f"{status.etf_fresh:,} / {status.etf_total:,}")
            if status.etf_latest_uploaded_at:
                st.caption(f"Latest Upload: {format_et_timestamp(status.etf_latest_uploaded_at)}")
            else:
                st.caption("No ETFs export uploaded yet")
        with s3:
            st.metric("Freshness Window", f"{status.max_age_days} Days")
            if status.stale_count > 0:
                st.caption(f"⚠️ {status.stale_count:,} stored symbol(s) expired & hidden")
            elif status.total_count > 0:
                st.caption(f"✅ All {status.fresh_count:,} stored symbol(s) fresh")
            else:
                st.caption("Upload Stocks and/or ETFs `.xlsx` exports below")

        st.markdown("---")

        parsed_quant_list: Optional[List[ParsedQuantUpload]] = st.session_state.parsed_quant_uploads

        if not parsed_quant_list:
            uploaded_xlsx_files = st.file_uploader(
                "Drop one or more Seeking Alpha `.xlsx` exports (Stocks, ETFs, or Watchlist)",
                type=["xlsx"],
                accept_multiple_files=True,
                help="You can select both All_Quant_Rated_Stocks.xlsx and All_Quant_Rated_ETFs.xlsx at the same time.",
                key="seeking_alpha_xlsx_uploader",
            )

            if uploaded_xlsx_files:
                for f in uploaded_xlsx_files:
                    st.write(f"- `{f.name}` ({f.size:,} bytes)")

                if st.button("Parse & Preview Quant Ratings", type="primary", key="parse_quant_btn"):
                    parsed_results: List[ParsedQuantUpload] = []
                    parse_errors: List[str] = []
                    with st.spinner(f"Parsing {len(uploaded_xlsx_files)} Seeking Alpha workbook(s)..."):
                        for f in uploaded_xlsx_files:
                            try:
                                parsed = parse_seeking_alpha_xlsx(f.getvalue(), filename=f.name)
                                parsed_results.append(parsed)
                            except Exception as exc:
                                parse_errors.append(f"**{f.name}**: {exc}")

                    for err in parse_errors:
                        st.error(err)

                    if parsed_results and not parse_errors:
                        st.session_state.parsed_quant_uploads = parsed_results
                        st.rerun()
        else:
            st.markdown("### Preview Parsed Seeking Alpha Files")

            summary_table = []
            total_ready = 0
            for p in parsed_quant_list:
                total_ready += p.row_count
                opt_cols = sorted(c for c in p.present_columns if c != "asset_class")
                summary_table.append(
                    {
                        "Filename": p.filename,
                        "Sheet": p.sheet_name,
                        "Detected Type": p.asset_class_label,
                        "Valid Rows to Upsert": p.row_count,
                        "Skipped (No Quant)": p.skipped_no_quant,
                        "Skipped (Invalid/Footer)": p.skipped_invalid,
                        "Optional Fields": ", ".join(opt_cols) if opt_cols else "None",
                    }
                )

            st.dataframe(pd.DataFrame(summary_table), use_container_width=True, hide_index=True)

            for p in parsed_quant_list:
                if p.warnings:
                    for w in p.warnings:
                        st.warning(f"`{p.filename}`: {w}")
                if p.rows:
                    with st.expander(f"Sample rows from `{p.filename}` (first 5 of {p.row_count:,})"):
                        sample_rows = [
                            {
                                "Symbol": r.symbol,
                                "Type": r.asset_class or "—",
                                "Name": r.name or "—",
                                "Quant Rating": f"{r.quant_rating:.2f}",
                                "SA Analysts": f"{r.sa_analyst_rating:.2f}" if r.sa_analyst_rating is not None else "—",
                                "Wall Street": f"{r.wall_street_rating:.2f}" if r.wall_street_rating is not None else "—",
                                "Quant Ranking": r.quant_ranking if r.quant_ranking is not None else "—",
                            }
                            for r in p.rows[:5]
                        ]
                        st.dataframe(pd.DataFrame(sample_rows), use_container_width=True, hide_index=True)

            c_confirm, c_cancel = st.columns(2)
            with c_confirm:
                if st.button(
                    f"Confirm & Upsert {total_ready:,} Quant Rating(s)",
                    type="primary",
                    disabled=(total_ready == 0),
                    key="confirm_quant_upsert_btn",
                ):
                    try:
                        total_upserted = 0
                        total_skipped_nq = 0
                        last_ts = None
                        with st.spinner(f"Upserting {total_ready:,} Quant Rating(s) to database..."):
                            for p in parsed_quant_list:
                                res = quant_service.upsert_parsed_upload(p)
                                total_upserted += int(res["upserted"])
                                total_skipped_nq += int(res["skipped_no_quant"])
                                last_ts = res["uploaded_at"]

                        ts_str = format_et_timestamp(last_ts) if last_ts else "Just now"
                        msg = (
                            f"✅ Seeking Alpha Quant Ratings updated! Upserted **{total_upserted:,}** symbol(s) "
                            f"from **{len(parsed_quant_list)}** file(s) at **{ts_str}**."
                        )
                        if total_skipped_nq > 0:
                            msg += f" Skipped **{total_skipped_nq:,}** row(s) without a numeric Quant Rating."
                        st.session_state.quant_upload_success_msg = msg
                        _reset_quant_upload_state()
                        st.rerun()
                    except Exception as exc:
                        session.rollback()
                        st.error(f"Error saving Quant Ratings: {exc}")
            with c_cancel:
                if st.button("Cancel & Choose Different Files", key="cancel_quant_upsert_btn"):
                    _reset_quant_upload_state()
                    st.rerun()

except Exception as exc:
    st.error(f"An error occurred: {exc}")
finally:
    session.close()

st.markdown("---")
st.caption("Tactical Portfolio Engine v1.0.0")
