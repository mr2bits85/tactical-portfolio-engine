"""
Tactical Portfolio Engine - Settings
Admin controls, unmapped symbol diagnostics, and Global Symbol Mapping CRUD.
"""
import os
import sys
from typing import Dict, List, Tuple

import pandas as pd
import streamlit as st
from sqlalchemy import delete, select

sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from auth import get_current_user
from csv_parser import ASSET_EQUITY
from database import SessionLocal
from market_data_service import MarketDataService
from models import BrokerageAccounts, PortfolioSnapshots, TickerMappings
from security_guardrails import FLAG_METADATA, SecurityGuardrailService
from tastytrade_client import (
    TastytradeClient,
    get_tastytrade_credential_status,
    load_tastytrade_credentials,
)
from ui_components import render_sidebar, render_wiki_link_button

st.set_page_config(
    page_title="Tactical Portfolio Engine - Settings",
    page_icon="⚙️",
    layout="wide",
)

BROKER_OPTIONS = ["Fidelity", "E-Trade", "Yahoo Finance", "Tastytrade"]


def load_css():
    css_path = os.path.join(os.path.dirname(os.path.dirname(__file__)), "assets", "style.css")
    if os.path.exists(css_path):
        with open(css_path) as f:
            st.markdown(f"<style>{f.read()}</style>", unsafe_allow_html=True)


def _suggest_yahoo_symbol(raw_symbol: str) -> str:
    """Suggest a Yahoo Finance ticker when common broker formatting quirks appear (e.g., BRK/B -> BRK-B)."""
    if "/" in raw_symbol:
        return raw_symbol.replace("/", "-")
    if "." in raw_symbol:
        return raw_symbol.replace(".", "-")
    return ""


load_css()

current_user = get_current_user()
render_sidebar(current_user)

hdr_col, guide_col = st.columns([4.6, 0.85])
with hdr_col:
    st.title("⚙️ Settings")
    st.caption("Admin Controls, Unmapped Ticker Diagnostics & Global Symbol Mappings")
with guide_col:
    st.write("")
    render_wiki_link_button("data_freshness", key="settings_wiki_btn")

is_admin = current_user and isinstance(current_user, dict) and current_user.get("role") == "admin"

if not is_admin:
    st.warning("🔒 Administrator access required for this page.")
    st.info("Contact your administrator to request access.")
else:
    st.success("✅ Admin Settings Unlocked")

    st.subheader("🔄 Global Symbol Translation Overrides")
    st.markdown(
        "**How Symbol Mappings Work:** Some brokers export symbols in a format Yahoo Finance does not recognize "
        "(for example, Fidelity exports **`BRK/B`** while Yahoo Finance expects **`BRK-B`**).\n"
        "- **Raw Symbol (Broker Format):** Enter the exact symbol from your brokerage CSV that is failing to return a live price.\n"
        "- **Provider Symbol (Yahoo Finance):** Enter the valid ticker symbol found on `finance.yahoo.com` that returns live prices."
    )

    if "editing_mapping_id" not in st.session_state:
        st.session_state.editing_mapping_id = None
    if "show_add_form" not in st.session_state:
        st.session_state.show_add_form = False
    if "prefill_broker" not in st.session_state:
        st.session_state.prefill_broker = "Fidelity"
    if "prefill_raw_symbol" not in st.session_state:
        st.session_state.prefill_raw_symbol = ""
    if "prefill_provider_symbol" not in st.session_state:
        st.session_state.prefill_provider_symbol = ""

    session = SessionLocal()
    try:
        # ==========================================================
        # Section 1: Symbols Needing Mapping (Live Diagnostic Check)
        # ==========================================================
        diag_hdr, diag_btn_col = st.columns([4, 1])
        with diag_hdr:
            st.markdown("### ⚠️ Portfolio Symbols Needing Mapping")
            st.caption(
                "Checks all equity symbols currently held across user portfolios against Yahoo Finance "
                "using your active mappings below."
            )
        with diag_btn_col:
            force_recheck = st.button(
                "🔄 Re-check Symbols",
                use_container_width=True,
                key="settings_recheck_symbols",
            )

        holdings_stmt = (
            select(BrokerageAccounts.broker_name, PortfolioSnapshots.symbol)
            .join(PortfolioSnapshots, BrokerageAccounts.id == PortfolioSnapshots.account_id)
            .where(PortfolioSnapshots.asset_type == ASSET_EQUITY)
            .distinct()
        )
        raw_holding_pairs = session.execute(holdings_stmt).fetchall()

        # Group unique symbols by broker
        symbols_by_broker: Dict[str, List[str]] = {}
        for broker_name, sym in raw_holding_pairs:
            b_clean = (broker_name or "Fidelity").strip()
            s_clean = (sym or "").strip().upper()
            if s_clean:
                symbols_by_broker.setdefault(b_clean, [])
                if s_clean not in symbols_by_broker[b_clean]:
                    symbols_by_broker[b_clean].append(s_clean)

        failing_symbols: List[Tuple[str, str, str, str]] = []
        if symbols_by_broker:
            market_service = MarketDataService(session)
            with st.spinner("Checking portfolio symbols for missing live prices..."):
                for broker_name, sym_list in symbols_by_broker.items():
                    quotes = market_service.get_quotes(
                        sym_list,
                        broker_name=broker_name,
                        force_refresh=force_recheck,
                        auto_fetch_missing=True,
                    )
                    for sym in sorted(sym_list):
                        q = quotes.get(sym)
                        if q is None or not q.is_available:
                            attempted = q.provider_symbol if q and q.provider_symbol else sym
                            err_msg = q.error if q and q.error else "No valid price returned from Yahoo Finance"
                            failing_symbols.append((broker_name, sym, attempted, err_msg))

        if failing_symbols:
            st.warning(
                f"⚠️ **{len(failing_symbols)} symbol(s) currently failed to return a live Yahoo Finance price.** "
                "Click **Map** on any row below to pre-fill the form — keep the **Portfolio Symbol** in "
                "**Raw Symbol (Broker Format)** and enter the valid Yahoo Finance ticker in **Provider Symbol (Yahoo Finance)**."
            )

            h1, h2, h3, h4, h5 = st.columns([1.4, 1.8, 2.2, 2.8, 1.4])
            h1.markdown("**Broker**")
            h2.markdown("**Portfolio Symbol (Raw)**")
            h3.markdown("**Currently Failing Lookup**")
            h4.markdown("**Reason**")
            h5.markdown("**Action**")

            for broker_name, raw_sym, attempted_sym, err_msg in failing_symbols:
                c1, c2, c3, c4, c5 = st.columns([1.4, 1.8, 2.2, 2.8, 1.4])
                c1.write(broker_name)
                c2.code(raw_sym, language=None)
                if attempted_sym != raw_sym:
                    c3.markdown(f"`{raw_sym}` → `{attempted_sym}` *(invalid)*")
                else:
                    c3.markdown(f"`{attempted_sym}` *(unmapped / invalid)*")
                c4.caption(err_msg)
                with c5:
                    if st.button(
                        f"➕ Map {raw_sym}",
                        type="primary",
                        use_container_width=True,
                        key=f"quick_map_{broker_name}_{raw_sym}",
                    ):
                        st.session_state.editing_mapping_id = None
                        st.session_state.show_add_form = True
                        st.session_state.prefill_broker = (
                            broker_name if broker_name in BROKER_OPTIONS else "Fidelity"
                        )
                        st.session_state.prefill_raw_symbol = raw_sym
                        st.session_state.prefill_provider_symbol = _suggest_yahoo_symbol(raw_sym)
                        st.rerun()
        elif symbols_by_broker:
            st.success("✅ All current portfolio equity symbols are resolving cleanly to live Yahoo Finance prices.")
        else:
            st.info("No equity holdings uploaded yet. Upload a portfolio CSV to run symbol mapping diagnostics.")

        st.markdown("---")

        # ==========================================================
        # Section 2: Current Mappings CRUD Table
        # ==========================================================
        stmt = select(TickerMappings).order_by(TickerMappings.broker_name, TickerMappings.raw_symbol)
        mappings = session.execute(stmt).scalars().all()

        if mappings:
            st.markdown("### Current Mappings")
            ch1, ch2, ch3, ch4, ch5, ch6 = st.columns([2, 2, 2, 1.5, 1, 1])
            ch1.markdown("**Broker**")
            ch2.markdown("**Raw Symbol (Broker)**")
            ch3.markdown("**Provider Symbol (Yahoo)**")
            ch4.markdown("**Status**")
            ch5.markdown("**Edit**")
            ch6.markdown("**Delete**")

            for m in mappings:
                col1, col2, col3, col4, col5, col6 = st.columns([2, 2, 2, 1.5, 1, 1])
                col1.text(m.broker_name)
                col2.text(m.raw_symbol)
                col3.text(m.provider_symbol)
                col4.text("Active")
                with col5:
                    if st.button("✏️", key=f"edit_{m.id}", help="Edit mapping"):
                        st.session_state.editing_mapping_id = m.id
                        st.session_state.show_add_form = True
                        st.rerun()
                with col6:
                    if st.button("🗑️", key=f"delete_{m.id}", help="Delete mapping"):
                        try:
                            session.execute(delete(TickerMappings).where(TickerMappings.id == m.id))
                            session.commit()
                            st.success(f"Deleted mapping: {m.raw_symbol} → {m.provider_symbol}")
                            st.rerun()
                        except Exception as e:
                            session.rollback()
                            st.error(f"Error deleting mapping: {str(e)}")

            st.markdown("---")
        else:
            st.info("No symbol mappings configured yet. Click **➕ Add New Mapping** below or **Map** on a failing symbol above.")

        if not st.session_state.show_add_form and st.session_state.editing_mapping_id is None:
            if st.button("➕ Add New Mapping", type="secondary", key="show_add_form_btn"):
                st.session_state.show_add_form = True
                st.session_state.editing_mapping_id = None
                st.session_state.prefill_broker = "Fidelity"
                st.session_state.prefill_raw_symbol = ""
                st.session_state.prefill_provider_symbol = ""
                st.rerun()

        edit_mapping = None
        if st.session_state.editing_mapping_id is not None:
            st.session_state.show_add_form = True
            edit_mapping = session.get(TickerMappings, st.session_state.editing_mapping_id)
            if edit_mapping:
                st.markdown(f"### ✏️ Edit Mapping (ID: {edit_mapping.id})")
            else:
                st.error("Mapping not found")
                st.session_state.editing_mapping_id = None
                st.rerun()
        elif st.session_state.show_add_form:
            st.markdown("### ➕ Add New Mapping")

        if st.session_state.show_add_form:
            default_broker = (
                edit_mapping.broker_name
                if edit_mapping is not None
                else st.session_state.prefill_broker
            )
            broker_idx = BROKER_OPTIONS.index(default_broker) if default_broker in BROKER_OPTIONS else 0
            default_raw = (
                edit_mapping.raw_symbol
                if edit_mapping is not None
                else st.session_state.prefill_raw_symbol
            )
            default_provider = (
                edit_mapping.provider_symbol
                if edit_mapping is not None
                else st.session_state.prefill_provider_symbol
            )

            st.info(
                "Enter the **failing symbol from your broker CSV** under **Raw Symbol (Broker Format)**, "
                "and enter the **valid Yahoo Finance ticker** (from `finance.yahoo.com`) under **Provider Symbol (Yahoo Finance)**."
            )

            with st.form("mapping_form", clear_on_submit=False):
                col1, col2 = st.columns(2)
                with col1:
                    broker = st.selectbox(
                        "Broker",
                        BROKER_OPTIONS,
                        index=broker_idx,
                        key="form_broker",
                    )
                    raw_symbol = st.text_input(
                        "Raw Symbol (Broker Format — Failing Portfolio Symbol)",
                        placeholder="e.g., BRK/B",
                        value=default_raw,
                        key="form_raw_symbol",
                    )
                with col2:
                    provider_symbol = st.text_input(
                        "Provider Symbol (Yahoo Finance — Valid Lookup Ticker)",
                        placeholder="e.g., BRK-B",
                        value=default_provider,
                        key="form_provider_symbol",
                    )

                col_save, col_cancel = st.columns(2)
                with col_save:
                    submitted = st.form_submit_button(
                        "Update Mapping" if edit_mapping is not None else "Save Mapping",
                        type="primary",
                    )
                with col_cancel:
                    cancelled = st.form_submit_button("Cancel", type="secondary")

                if submitted:
                    clean_raw = (raw_symbol or "").strip().upper()
                    clean_prov = (provider_symbol or "").strip().upper()
                    if not broker or not clean_raw or not clean_prov:
                        st.error("Broker, Raw Symbol, and Provider Symbol are all required.")
                    else:
                        try:
                            if edit_mapping is not None:
                                edit_mapping.broker_name = broker
                                edit_mapping.raw_symbol = clean_raw
                                edit_mapping.provider_symbol = clean_prov
                                session.commit()
                                st.success(f"Updated mapping: {clean_raw} → {clean_prov}")
                            else:
                                new_mapping = TickerMappings(
                                    broker_name=broker,
                                    raw_symbol=clean_raw,
                                    provider_symbol=clean_prov,
                                )
                                session.add(new_mapping)
                                session.commit()
                                st.success(f"Added mapping: {clean_raw} → {clean_prov}")

                            st.session_state.show_add_form = False
                            st.session_state.editing_mapping_id = None
                            st.session_state.prefill_raw_symbol = ""
                            st.session_state.prefill_provider_symbol = ""
                            st.rerun()
                        except Exception as e:
                            session.rollback()
                            st.error(f"Error saving mapping: {str(e)}")

                if cancelled:
                    st.session_state.show_add_form = False
                    st.session_state.editing_mapping_id = None
                    st.session_state.prefill_raw_symbol = ""
                    st.session_state.prefill_provider_symbol = ""
                    st.rerun()

        # ==========================================================
        # Section 3: Admin Security Guardrail Overrides (Bundle B)
        # ==========================================================
        st.markdown("---")
        with st.expander("🛡️ Security Guardrail Overrides (Admin)", expanded=False):
            st.caption(
                "Manually override the 3-tier Tax-Trap / Security Warning classifier for edge cases "
                "(e.g., force-flag a newly formed MLP as Tier 1, or mark a converted C-Corp as Exempt/Safe)."
            )
            guardrail_svc = SecurityGuardrailService(session)
            overrides = guardrail_svc.get_all_overrides()

            if overrides:
                tier_names = {
                    0: "✅ Exempt / Safe",
                    1: "🚨 Tier 1 (Tax Trap)",
                    2: "⚠️ Tier 2 (Caution)",
                    3: "ℹ️ Tier 3 (Badged)",
                }
                ov_h1, ov_h2, ov_h3, ov_h4, ov_h5 = st.columns([1.2, 1.8, 1.8, 2.5, 0.8])
                ov_h1.markdown("**Symbol**")
                ov_h2.markdown("**Override Tier**")
                ov_h3.markdown("**Flag Code**")
                ov_h4.markdown("**Note**")
                ov_h5.markdown("**Del**")
                for ov in overrides:
                    oc1, oc2, oc3, oc4, oc5 = st.columns([1.2, 1.8, 1.8, 2.5, 0.8])
                    oc1.code(ov.symbol, language=None)
                    oc2.write(tier_names.get(ov.override_tier, str(ov.override_tier)))
                    oc3.write(ov.flag_code or "—")
                    oc4.caption(ov.note or "—")
                    with oc5:
                        if st.button("🗑️", key=f"del_ov_{ov.symbol}", help="Delete override"):
                            guardrail_svc.delete_override(ov.symbol)
                            st.success(f"Removed guardrail override for {ov.symbol}.")
                            st.rerun()
            else:
                st.info("No manual guardrail overrides configured.")

            with st.form("add_guardrail_override_form", clear_on_submit=True):
                of1, of2, of3 = st.columns([1.2, 1.8, 2.0])
                with of1:
                    ov_sym = st.text_input("Symbol", placeholder="e.g., ET or KMI")
                with of2:
                    ov_tier_choice = st.selectbox(
                        "Override Tier",
                        options=[0, 1, 2, 3],
                        format_func=lambda t: {
                            0: "0 — Exempt / Safe (Clear Flags)",
                            1: "1 — Tier 1 (Hard Tax Trap)",
                            2: "2 — Tier 2 (Structural / Fee Caution)",
                            3: "3 — Tier 3 (Informational Badge)",
                        }[t],
                    )
                with of3:
                    flag_choices = [None] + sorted(FLAG_METADATA.keys())
                    ov_flag_choice = st.selectbox(
                        "Flag Code (optional for Tier 1–3)",
                        options=flag_choices,
                        format_func=lambda c: "Auto / Default for Tier" if c is None else f"{c} ({FLAG_METADATA[c]['short_label']})",
                    )
                ov_note = st.text_input("Note (optional)", placeholder="e.g., Converted to C-Corp in 2024")
                if st.form_submit_button("💾 Save Guardrail Override", type="primary"):
                    if not ov_sym or not ov_sym.strip():
                        st.error("Symbol is required.")
                    else:
                        guardrail_svc.upsert_override(
                            symbol=ov_sym.strip().upper(),
                            override_tier=int(ov_tier_choice),
                            flag_code=ov_flag_choice,
                            note=ov_note,
                        )
                        st.success(f"Saved guardrail override for **{ov_sym.strip().upper()}**.")
                        st.rerun()

        st.markdown("---")
        st.subheader("⚡ Tastytrade API Connection Diagnostics")
        tt_status = get_tastytrade_credential_status()
        ts_c1, ts_c2, ts_c3, ts_c4 = st.columns([1.4, 1.4, 1.6, 1.4])
        ts_c1.metric(
            "Client Secret",
            "Configured" if tt_status["has_client_secret"] else "Missing",
        )
        ts_c2.metric(
            "Refresh Token",
            "Configured" if tt_status["has_refresh_token"] else "Missing",
        )
        ts_c3.metric("Source", tt_status["source"])
        ts_c4.metric("User-Agent", tt_status["user_agent"])

        if not tt_status["configured"]:
            st.info(
                "Add `TASTYTRADE_CLIENT_SECRET` and `TASTYTRADE_REFRESH_TOKEN` to `.streamlit/secrets.toml` "
                "(local dev) or mount them via Cloud Run Secret Manager (production) to enable live option quotes, "
                "DXLink Greeks, and IVR."
            )
        else:
            if st.button(
                "🔌 Test Tastytrade Connection",
                type="primary",
                key="settings_test_tastytrade_btn",
            ):
                creds = load_tastytrade_credentials()
                if creds is None:
                    st.error("Unable to load Tastytrade credentials.")
                else:
                    with st.spinner("Testing OAuth2 token exchange, SPY Market Metrics (IVR), and DXLink quote token..."):
                        res = TastytradeClient(creds).test_connection()
                    if res.ok:
                        ivr_str = f"{res.spy_ivr:.1f}%" if res.spy_ivr is not None else "—"
                        iv_str = f"{res.spy_iv_index * 100.0:.1f}%" if res.spy_iv_index is not None else "—"
                        st.success(
                            f"✅ Tastytrade Production API Connected! "
                            f"OAuth2 OK · SPY IVR: **{ivr_str}** (IV Index: **{iv_str}**) · DXLink Token OK."
                        )
                    else:
                        st.error(
                            f"❌ Tastytrade connection test failed "
                            f"(OAuth: {'OK' if res.oauth_ok else 'FAIL'}, "
                            f"Metrics: {'OK' if res.metrics_ok else 'FAIL'}, "
                            f"DXLink Token: {'OK' if res.dxlink_token_ok else 'FAIL'}): {res.error}"
                        )

    finally:
        session.close()

st.markdown("---")
st.caption("Tactical Portfolio Engine v1.0.0")
