"""
Tactical Portfolio Engine - Action Center & After-Hours Gameplan
Daily command center combining:
1. Top: Persistent After-Hours Gameplan Checklist (plan tomorrow's post-open trades; check off to clear).
2. Bottom: Unified Outstanding Actions Queue across Core, Momentum (per-account orders), and TQQQ Manager.
"""
from datetime import datetime, timezone
import html
import os
import sys
from typing import Any, Dict, List, Optional

import pandas as pd
import streamlit as st
from sqlalchemy import select

sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from auth import get_current_user, get_or_create_user_record
from csv_parser import ASSET_EQUITY, ASSET_OPTION
from database import SessionLocal
from fundamentals_service import FundamentalsService
from market_data_service import EASTERN_TZ, MarketDataService, PriceQuote
from models import BrokerageAccounts, PortfolioSnapshots
from portfolio_strategy_service import (
    ACK_ACTIVE,
    ACK_NEEDS_UPDATE,
    BUCKET_CORE,
    BUCKET_DO_NOT_TRADE,
    BUCKET_MOMENTUM,
    BUCKET_UNASSIGNED,
    DEDICATED_MANAGER_SYMBOLS,
    DEFAULT_REVIEW_SNOOZE_DAYS,
    PRIORITY_ON_TRACK,
    PRIORITY_OPPORTUNITY,
    PRIORITY_SORT_ORDER,
    PRIORITY_URGENT,
    THESIS_RECHECK_DAYS,
    AccountPositionInput,
    MarketRegimeSnapshot,
    PortfolioStrategyService,
    StockTechnicals,
    compute_market_regime,
    compute_stock_technicals,
    evaluate_acknowledgement_state,
    evaluate_core_position,
    evaluate_pass1_quality,
    evaluate_pass2_technicals,
    evaluate_pass3_account_execution,
    resolve_sector_etf,
)
from quant_ratings_service import QuantRatingsService
from security_guardrails import (
    FLAG_LEVERAGED_ETF,
    SecurityGuardrailService,
    classify_security,
)
from tqqq_service import (
    TIER_BEARISH,
    TIER_BULLISH,
    TqqqManagerService,
)
from ui_components import escape_md_dollars, format_et_timestamp, render_sidebar

st.set_page_config(
    page_title="Tactical Portfolio Engine - Action Center",
    page_icon="🎯",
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


def _format_tax_label(tax_treatment: Optional[str]) -> str:
    mapping = {
        "ROTH": "Roth",
        "TAX_DEFERRED": "Tax-Deferred",
        "TAXABLE": "Taxable",
    }
    return mapping.get((tax_treatment or "").upper(), "Account")


def _aggregate_equity_positions(equity_rows: List[Any]) -> Dict[str, Dict[str, Any]]:
    """Aggregate equity holdings per symbol while preserving per-account slices."""
    agg: Dict[str, Dict[str, Any]] = {}
    for r in equity_rows:
        sym = (r.symbol or "").strip().upper()
        if not sym:
            continue
        entry = agg.setdefault(
            sym,
            {
                "symbol": sym,
                "description": r.description or "",
                "total_quantity": 0.0,
                "total_basis": 0.0,
                "has_basis": False,
                "accounts": [],
                "account_map": {},
            },
        )
        qty_val = float(r.total_quantity) if r.total_quantity is not None else 0.0
        basis_val = float(r.basis) if r.basis is not None else None
        entry["total_quantity"] += qty_val
        if basis_val is not None:
            entry["total_basis"] += basis_val
            entry["has_basis"] = True
        if r.account_number and r.account_number not in entry["accounts"]:
            entry["accounts"].append(r.account_number)

        acct_id = int(getattr(r, "account_id", 0) or 0)
        acct_entry = entry["account_map"].setdefault(
            acct_id,
            {
                "account_id": acct_id,
                "account_number": r.account_number or "Account",
                "tax_treatment": getattr(r, "tax_treatment", None),
                "quantity": 0.0,
                "basis": 0.0,
                "has_basis": False,
                "avg_cost_fallback": float(r.avg_cost) if r.avg_cost is not None else None,
            },
        )
        acct_entry["quantity"] += qty_val
        if basis_val is not None:
            acct_entry["basis"] += basis_val
            acct_entry["has_basis"] = True

    for entry in agg.values():
        qty = entry["total_quantity"]
        entry["avg_cost"] = (entry["total_basis"] / qty) if (entry["has_basis"] and qty > 0) else None
        acct_positions: List[AccountPositionInput] = []
        for ae in entry["account_map"].values():
            aq = ae["quantity"]
            ab = ae["basis"] if ae["has_basis"] else None
            a_avg = (ab / aq) if (ab is not None and aq > 0) else ae["avg_cost_fallback"]
            acct_positions.append(
                AccountPositionInput(
                    account_id=ae["account_id"],
                    account_number=ae["account_number"],
                    tax_treatment=ae["tax_treatment"],
                    quantity=aq,
                    avg_cost=a_avg,
                    basis=ab,
                )
            )
        acct_positions.sort(key=lambda x: x.account_number)
        entry["account_positions"] = acct_positions
    return agg


def _get_cached_market_regime(
    market_service: MarketDataService,
    force_refresh: bool,
    sector_etfs: Optional[List[str]] = None,
) -> MarketRegimeSnapshot:
    """Reuse daily SPY/IWM/^VIX + SPDR Sector ETF Market Regime snapshot shared with Portfolio."""
    today_et = datetime.now(timezone.utc).astimezone(EASTERN_TZ).strftime("%Y-%m-%d")
    requested_etfs = sorted({(e or "").strip().upper() for e in (sector_etfs or []) if e and str(e).strip()})
    cache_key = "market_regime_cache_v1"
    cached = st.session_state.get(cache_key)

    if cached is not None and not force_refresh and cached.get("date") == today_et:
        cached_etfs = set(cached.get("sector_etfs") or set())
        missing_etfs = [e for e in requested_etfs if e not in cached_etfs]
        if not missing_etfs:
            return cached["regime"]
        raw_dfs = dict(cached.get("raw_dfs") or {})
        if raw_dfs:
            extra_res = market_service.get_historical_data_batch(
                missing_etfs,
                period="3mo",
                interval="1d",
                broker_name=None,
            )
            for etf in missing_etfs:
                r = extra_res.get(etf)
                if r and r.is_available:
                    raw_dfs[etf] = r.data
            all_etfs = cached_etfs | set(missing_etfs)
            sector_dfs = {e: raw_dfs[e] for e in all_etfs if e in raw_dfs}
            regime = compute_market_regime(
                spy_df=raw_dfs.get("SPY"),
                iwm_df=raw_dfs.get("IWM"),
                vix_df=raw_dfs.get("^VIX"),
                fetched_at=cached.get("fetched_at"),
                sector_dfs=sector_dfs,
            )
            st.session_state[cache_key] = {
                "date": today_et,
                "regime": regime,
                "sector_etfs": all_etfs,
                "raw_dfs": raw_dfs,
                "fetched_at": cached.get("fetched_at"),
            }
            return regime

    symbols_to_fetch = ["SPY", "IWM", "^VIX"] + [e for e in requested_etfs if e not in ("SPY", "IWM", "^VIX")]
    batch_res = market_service.get_historical_data_batch(
        symbols_to_fetch,
        period="2y",
        interval="1d",
        broker_name=None,
    )
    raw_dfs = {
        sym: res.data
        for sym, res in batch_res.items()
        if res is not None and res.is_available and res.data is not None
    }
    spy_res = batch_res.get("SPY")
    fetched_at = spy_res.fetched_at if spy_res else None
    sector_dfs = {e: raw_dfs[e] for e in requested_etfs if e in raw_dfs}
    regime = compute_market_regime(
        spy_df=raw_dfs.get("SPY"),
        iwm_df=raw_dfs.get("IWM"),
        vix_df=raw_dfs.get("^VIX"),
        fetched_at=fetched_at,
        sector_dfs=sector_dfs,
    )
    st.session_state[cache_key] = {
        "date": today_et,
        "regime": regime,
        "sector_etfs": set(requested_etfs),
        "raw_dfs": raw_dfs,
        "fetched_at": fetched_at,
    }
    return regime


def _get_cached_technicals(
    market_service: MarketDataService,
    symbols: List[str],
    live_quotes: Dict[str, PriceQuote],
    force_refresh: bool,
) -> Dict[str, StockTechnicals]:
    """Reuse daily 2-year OHLCV cache shared with Portfolio (zero duplicate yfinance calls)."""
    if not symbols:
        return {}
    today_et = datetime.now(timezone.utc).astimezone(EASTERN_TZ).strftime("%Y-%m-%d")
    cache_key = "portfolio_hist_cache_v1"
    if cache_key not in st.session_state or force_refresh:
        st.session_state[cache_key] = {"date": today_et, "hist": {}}
    elif st.session_state[cache_key].get("date") != today_et:
        st.session_state[cache_key] = {"date": today_et, "hist": {}}

    hist_cache: Dict[str, Any] = st.session_state[cache_key]["hist"]
    missing = [s for s in symbols if s not in hist_cache]
    if missing:
        with st.spinner(f"Loading daily indicators for {len(missing)} symbol(s)..."):
            batch_res = market_service.get_historical_data_batch(
                missing,
                period="2y",
                interval="1d",
                broker_name="Fidelity",
            )
            for sym, res in batch_res.items():
                hist_cache[sym] = res

    technicals: Dict[str, StockTechnicals] = {}
    for sym in symbols:
        h_res = hist_cache.get(sym)
        quote = live_quotes.get(sym)
        live_p = quote.price if (quote is not None and quote.is_available) else None
        technicals[sym] = compute_stock_technicals(
            symbol=sym,
            ohlcv_df=h_res.data if (h_res is not None and h_res.is_available) else None,
            fetched_at=h_res.fetched_at if h_res is not None else None,
            live_price=live_p,
        )
    return technicals


load_css()
current_user = get_current_user()
render_sidebar(current_user)

hdr_col, refresh_col, port_col = st.columns([3.2, 1.1, 1.1])
with hdr_col:
    st.title("🎯 Action Center")
    st.caption(
        "Plan tomorrow's post-open trades in your After-Hours Gameplan and clear outstanding broker alerts & orders."
    )
with refresh_col:
    st.write("")
    force_refresh_all = st.button(
        "🔄 Refresh Data",
        type="primary",
        use_container_width=True,
        key="action_center_refresh",
    )
with port_col:
    st.write("")
    st.page_link("pages/1_Portfolio.py", label="📈 Portfolio", use_container_width=True)

if not current_user or not isinstance(current_user, dict) or not current_user.get("email"):
    st.error("Unable to identify the current user. Set DEV_USER_EMAIL in .streamlit/secrets.toml for local testing.")
    st.stop()

ac_flash = st.session_state.pop("action_center_flash", None)
if ac_flash:
    st.success(escape_md_dollars(ac_flash))

session = SessionLocal()

try:
    current_user_id = current_user.get("id")
    if current_user_id is None:
        user_record = get_or_create_user_record(session, current_user["email"])
        current_user_id = user_record.id

    strategy_service = PortfolioStrategyService(session)

    # ==========================================================
    # Section 1: After-Hours Gameplan Checklist (Top of Page)
    # ==========================================================
    st.subheader("📝 After-Hours Gameplan (Tomorrow's Checklist)")
    st.caption(
        "Stage trades and reminders after market close so you avoid volatile market-open auto-executions. "
        "Check an item off once completed to clear it from your active list."
    )

    with st.form("gameplan_add_form", clear_on_submit=True):
        gp_c1, gp_c2, gp_c3 = st.columns([4.2, 1.1, 0.9])
        with gp_c1:
            new_gp_text = st.text_input(
                "Add gameplan item",
                placeholder="e.g., Buy 25 shares AMD after 10:00 AM if holding above $515...",
                label_visibility="collapsed",
            )
        with gp_c2:
            new_gp_sym = st.text_input(
                "Ticker (optional)",
                placeholder="Ticker (opt.)",
                label_visibility="collapsed",
            )
        with gp_c3:
            submitted_gp = st.form_submit_button("➕ Add", type="primary", use_container_width=True)

        if submitted_gp:
            if new_gp_text and new_gp_text.strip():
                strategy_service.add_gameplan_item(
                    user_id=current_user_id,
                    text=new_gp_text.strip(),
                    symbol=new_gp_sym.strip() if new_gp_sym else None,
                )
                st.session_state["action_center_flash"] = "✅ Added item to your After-Hours Gameplan."
                st.rerun()
            else:
                st.warning("Enter an action item before clicking Add.")

    active_gp_items = strategy_service.get_active_gameplan_items(current_user_id)

    if not active_gp_items:
        st.info(
            "Your gameplan checklist is clear. Add tomorrow's planned moves above, or click **➕ Add to Gameplan** "
            "on any outstanding portfolio action below."
        )
    else:
        for item in active_gp_items:
            row_c1, row_c2, row_c3, row_c4 = st.columns([0.35, 5.1, 0.95, 0.45])
            with row_c1:
                checked = st.checkbox(
                    f"Complete item {item.id}",
                    value=False,
                    label_visibility="collapsed",
                    key=f"gp_done_{item.id}",
                )
                if checked:
                    strategy_service.complete_gameplan_item(current_user_id, item.id)
                    sym_tag = f"[{item.symbol}] " if item.symbol else ""
                    st.session_state["action_center_flash"] = f"✅ Completed: {sym_tag}{item.text}"
                    st.rerun()
            with row_c2:
                sym_pill_html = (
                    f'<span class="gameplan-sym-pill">{html.escape(item.symbol)}</span>'
                    if item.symbol
                    else ""
                )
                st.markdown(
                    f'<div class="gameplan-row-text">{sym_pill_html}{html.escape(item.text)}</div>',
                    unsafe_allow_html=True,
                )
            with row_c3:
                if item.symbol:
                    if st.button(
                        f"🔎 {item.symbol}",
                        key=f"gp_open_{item.id}",
                        use_container_width=True,
                    ):
                        st.session_state["selected_detail_symbol"] = item.symbol
                        st.query_params["symbol"] = item.symbol
                        st.switch_page("pages/6_Stock_Detail.py")
            with row_c4:
                if st.button("🗑️", key=f"gp_del_{item.id}", help="Remove item"):
                    strategy_service.delete_gameplan_item(current_user_id, item.id)
                    st.rerun()

    st.markdown("---")

    # ==========================================================
    # Section 2: Unified Outstanding Actions Queue
    # ==========================================================
    st.subheader("🔔 Outstanding Portfolio & Broker Actions")

    stmt = (
        select(
            BrokerageAccounts.id.label("account_id"),
            BrokerageAccounts.account_number,
            BrokerageAccounts.tax_treatment,
            PortfolioSnapshots.symbol,
            PortfolioSnapshots.asset_type,
            PortfolioSnapshots.description,
            PortfolioSnapshots.total_quantity,
            PortfolioSnapshots.avg_cost,
            PortfolioSnapshots.basis,
        )
        .join(PortfolioSnapshots, BrokerageAccounts.id == PortfolioSnapshots.account_id)
        .where(
            BrokerageAccounts.user_id == current_user_id,
            PortfolioSnapshots.asset_type.in_([ASSET_EQUITY, ASSET_OPTION]),
        )
        .order_by(BrokerageAccounts.account_number, PortfolioSnapshots.symbol)
    )
    holdings_records = session.execute(stmt).fetchall()

    equity_only_rows = [r for r in holdings_records if (r.asset_type or ASSET_EQUITY) == ASSET_EQUITY]
    has_tqqq_position = any(
        (r.symbol or "").strip().upper().startswith("TQQQ") for r in holdings_records
    )

    if not equity_only_rows and not has_tqqq_position:
        st.info("No active equity holdings found yet. Upload your Fidelity CSV on the **Uploads** page.")
        st.page_link("pages/2_Uploads.py", label="Go to Uploads →", icon="📤")
    else:
        market_service = MarketDataService(session)
        quant_service = QuantRatingsService(session)

        equity_symbols = list(
            dict.fromkeys(
                (r.symbol or "").strip().upper()
                for r in equity_only_rows
                if r.symbol and r.symbol.strip()
            )
        )
        user_categories = strategy_service.get_user_categories(current_user_id)
        user_convictions = strategy_service.get_all_user_convictions(current_user_id)
        user_thesis_decisions = strategy_service.get_all_user_thesis_decisions(current_user_id)

        core_symbols: List[str] = []
        momentum_symbols: List[str] = []
        unassigned_symbols: List[str] = []
        for sym in equity_symbols:
            if sym in DEDICATED_MANAGER_SYMBOLS:
                continue
            cat = user_categories.get(sym, BUCKET_UNASSIGNED)
            if cat == BUCKET_CORE:
                core_symbols.append(sym)
            elif cat == BUCKET_MOMENTUM:
                momentum_symbols.append(sym)
            elif cat == BUCKET_DO_NOT_TRADE:
                # Quietly excluded from Action Center & daily OHLCV fetches
                continue
            else:
                unassigned_symbols.append(sym)

        assigned_symbols = core_symbols + momentum_symbols
        quant_ratings = (
            quant_service.get_ratings(assigned_symbols, broker_name="Fidelity")
            if assigned_symbols
            else {}
        )
        # Cache-only batch read (0 Yahoo Finance API calls!)
        cached_fundamentals = (
            FundamentalsService(session).get_fundamentals_batch(
                assigned_symbols,
                broker_name="Fidelity",
                auto_fetch_missing=False,
            )
            if assigned_symbols
            else {}
        )
        guardrail_overrides = SecurityGuardrailService(session).get_override_map()

        needed_sector_etfs: List[str] = []
        for sym in assigned_symbols:
            f_s = cached_fundamentals.get(sym)
            q_s = quant_ratings.get(sym)
            etf = resolve_sector_etf(
                sector=f_s.sector if (f_s and f_s.is_available) else None,
                sector_industry=q_s.sector_industry if q_s else None,
            )
            if etf and etf not in needed_sector_etfs:
                needed_sector_etfs.append(etf)

        with st.spinner(
            "⏳ Loading live prices, market regime, indicators, and outstanding actions — please wait a few seconds..."
        ):
            market_regime = _get_cached_market_regime(
                market_service,
                force_refresh=force_refresh_all,
                sector_etfs=needed_sector_etfs,
            )

            live_quotes = (
                market_service.get_quotes(
                    assigned_symbols,
                    broker_name="Fidelity",
                    force_refresh=force_refresh_all,
                    auto_fetch_missing=True,
                )
                if assigned_symbols
                else {}
            )
            all_technicals = _get_cached_technicals(
                market_service=market_service,
                symbols=assigned_symbols,
                live_quotes=live_quotes,
                force_refresh=force_refresh_all,
            )
            tqqq_analysis = (
                TqqqManagerService(session).analyze(force_refresh=force_refresh_all)
                if has_tqqq_position
                else None
            )
        agg_equities = _aggregate_equity_positions(equity_only_rows)

        # ---- 2A. Unassigned Holdings Alert ----
        if unassigned_symbols:
            st.warning(
                f"📥 **{len(unassigned_symbols)} unassigned equity holding(s)** awaiting Core / Momentum bucket assignment: "
                f"**{', '.join(sorted(unassigned_symbols))}**."
            )
            st.page_link("pages/1_Portfolio.py", label="Assign Buckets on Portfolio Page →", icon="📈")

        # ---- 2B. TQQQ Engine Status Strip (when TQQQ is held) ----
        if has_tqqq_position:
            st.markdown("#### 📊 TQQQ Manager Signal")
            if tqqq_analysis is not None and tqqq_analysis.is_available and tqqq_analysis.signal is not None:
                sig = tqqq_analysis.signal
                tq_c1, tq_c2, tq_c3 = st.columns([4.0, 1.2, 1.2])
                with tq_c1:
                    banner_txt = (
                        f"**{sig.tier_name} ({sig.target_exposure_pct}% Target Exposure)** · "
                        f"**{sig.buy_gate_label}** — {sig.action_summary}"
                    )
                    if sig.tier_name == TIER_BULLISH:
                        st.success(f"🟢 {banner_txt}")
                    elif sig.tier_name == TIER_BEARISH:
                        st.error(f"🔴 {banner_txt}")
                    else:
                        st.warning(f"🟡 {banner_txt}")
                with tq_c2:
                    if st.button("➕ Gameplan", key="ac_add_gp_tqqq", use_container_width=True):
                        strategy_service.add_gameplan_item(
                            current_user_id,
                            f"TQQQ ({sig.tier_name} {sig.target_exposure_pct}%): {sig.action_summary}",
                            symbol="TQQQ",
                        )
                        st.session_state["action_center_flash"] = "✅ Added TQQQ check to Gameplan."
                        st.rerun()
                with tq_c3:
                    st.page_link("pages/3_TQQQ_Manager.py", label="Open TQQQ →", use_container_width=True)
            else:
                st.caption("⚠️ TQQQ live signal temporarily unavailable — open TQQQ Manager to refresh.")

        # ---- 2C. Core Outstanding Queue (Unacknowledged Urgent / Opportunity) ----
        active_core_acks = strategy_service.get_active_acknowledgements(
            user_id=current_user_id,
            bucket=BUCKET_CORE,
        )
        core_queue: List[Dict[str, Any]] = []
        for sym in core_symbols:
            pos = agg_equities[sym]
            quote = live_quotes.get(sym)
            live_p = quote.price if (quote is not None and quote.is_available) else None
            q_res = quant_ratings.get(sym)
            f_snap = cached_fundamentals.get(sym)
            tech = all_technicals.get(sym)
            conv = user_convictions.get(sym)
            t_status, t_guardrail, t_decided_at = user_thesis_decisions.get(sym, (None, None, None))

            pass1 = evaluate_pass1_quality(
                symbol=sym,
                live_price=live_p,
                technicals=tech,
                quant_rating_result=q_res,
                market_regime=market_regime,
                conviction=conv,
                fundamentals=f_snap,
            )
            pass2 = evaluate_pass2_technicals(
                symbol=sym,
                live_price=live_p,
                technicals=tech,
                bucket=BUCKET_CORE,
            )
            ev = evaluate_core_position(
                symbol=sym,
                live_price=live_p,
                technicals=tech,
                quant_rating_result=q_res,
                thesis_status=t_status,
                thesis_guardrail_price=t_guardrail,
                thesis_decided_at=t_decided_at,
                pass1=pass1,
                fundamentals=f_snap,
            )
            acct_plans = [
                evaluate_pass3_account_execution(
                    symbol=sym,
                    bucket=BUCKET_CORE,
                    live_price=live_p,
                    account_pos=ap_in,
                    technicals=tech,
                    pass1=pass1,
                    pass2=pass2,
                    quant_rating_result=q_res,
                    market_regime=market_regime,
                    thesis_status=t_status,
                    thesis_guardrail_price=t_guardrail,
                    thesis_decided_at=t_decided_at,
                    fundamentals=f_snap,
                )
                for ap_in in pos.get("account_positions", [])
            ]
            primary = (
                min(acct_plans, key=lambda ap: PRIORITY_SORT_ORDER.get(ap.priority, 9))
                if acct_plans
                else None
            )
            eff_prio = primary.priority if primary else ev.priority
            eff_rule = primary.rule_name if primary else ev.rule_name
            eff_trigger = primary.trigger_price if primary else ev.trigger_price
            eff_badge = primary.status_badge if primary else ev.status_badge
            eff_summary = primary.recommended_order_summary if primary else ev.status_badge
            eff_plan = primary.position_plan if primary else ev.position_plan

            prox = getattr(ev, "alert_proximity", None)
            is_locked_thesis = eff_rule in ("CORE_THESIS_CONFIRMED", "CORE_THESIS_HOLD_ONLY")
            is_near_floor_alert = bool(
                prox is not None
                and prox.alert_needed
                and eff_rule in ("CORE_HEALTHY_HOLD", "CORE_THESIS_CONFIRMED", "CORE_THESIS_HOLD_ONLY")
                and (
                    (is_locked_thesis and ev.trigger_price is not None)
                    or ev.zones.review_floor is not None
                )
            )
            eff_alert_price = (
                ev.trigger_price
                if (is_locked_thesis and ev.trigger_price is not None)
                else ev.zones.review_floor
            )
            can_mark_alert_set = bool(
                is_near_floor_alert and (eff_prio == PRIORITY_ON_TRACK or is_locked_thesis)
            )
            ack_trigger = eff_alert_price if can_mark_alert_set else eff_trigger
            ack_rule = f"{eff_rule}_ALERT" if can_mark_alert_set else eff_rule

            ack_eval = evaluate_acknowledgement_state(
                ack_row=active_core_acks.get(sym),
                current_rule_name=ack_rule,
                current_trigger_price=ack_trigger,
            )

            # Surface Urgent, Opportunity, AND proximity-triggered Near-Floor / Locked Guardrail Alert items
            # (Far-away healthy Core awareness levels stay quietly out of the Action Center!)
            if ack_eval.status != ACK_ACTIVE and (
                eff_prio in (PRIORITY_URGENT, PRIORITY_OPPORTUNITY) or is_near_floor_alert
            ):
                is_alert_only = is_near_floor_alert and eff_prio == PRIORITY_ON_TRACK
                disp_badge = "🔔 Set Fidelity Alert" if is_alert_only else eff_badge
                if can_mark_alert_set and prox is not None:
                    disp_summary = (
                        f"Set Fidelity Price Alert at {_fmt_currency(eff_alert_price)} ({prox.reason})"
                        if is_alert_only
                        else f"{eff_summary} · Set Fidelity Alert at {_fmt_currency(eff_alert_price)}"
                    )
                else:
                    disp_summary = eff_summary

                if can_mark_alert_set and is_alert_only:
                    gp_text = (
                        f"Set Fidelity Price Alert at {_fmt_currency(eff_alert_price)} "
                        f"({ev.zones.review_floor_label})"
                    )
                elif eff_rule == "CORE_THESIS_CONFIRMED" and eff_prio == PRIORITY_OPPORTUNITY:
                    gp_text = (
                        f"Set Fidelity Alert at {_fmt_currency(eff_alert_price)}; "
                        f"in Buy Zone ({_fmt_currency(pass2.buy_zone_low)}–{_fmt_currency(pass2.buy_zone_high)})"
                    )
                elif eff_rule == "CORE_THESIS_EXIT_PLAN":
                    trim_str = (
                        f"Trim 50% at {_fmt_currency(pass2.bounce_target_price)} ({pass2.bounce_target_label})"
                        if pass2.bounce_target_price is not None
                        else "Trim 50% into strength"
                    )
                    stop_str = (
                        f"sell all below {_fmt_currency(eff_trigger)}"
                        if eff_trigger is not None
                        else "protect with GTC stop"
                    )
                    gp_text = f"{trim_str}; {stop_str}"
                elif eff_rule == "CORE_THESIS_REVIEW":
                    fl_str = _fmt_currency(eff_trigger) if eff_trigger is not None else "support"
                    gp_text = f"Review thesis — guardrail floor {fl_str}"
                elif eff_rule == "CORE_IN_BUY_ZONE" and pass2.buy_zone_low and pass2.buy_zone_high:
                    gp_text = (
                        f"Buy Zone {_fmt_currency(pass2.buy_zone_low)}–{_fmt_currency(pass2.buy_zone_high)} "
                        "(scale in 2 tranches)"
                    )
                elif eff_rule == "CORE_OVEREXTENDED_TRIM" and pass2.trim_zone_start:
                    gp_text = f"Consider trimming 20–25% into strength (above {_fmt_currency(pass2.trim_zone_start)})"
                else:
                    gp_text = eff_summary

                core_queue.append(
                    {
                        "symbol": sym,
                        "priority": eff_prio,
                        "rule_name": eff_rule,
                        "ack_rule": ack_rule,
                        "ack_trigger": ack_trigger,
                        "is_alert_only": is_alert_only,
                        "can_mark_alert_set": can_mark_alert_set,
                        "alert_snooze_days": THESIS_RECHECK_DAYS if is_locked_thesis else DEFAULT_REVIEW_SNOOZE_DAYS,
                        "badge": disp_badge,
                        "summary": disp_summary,
                        "plan": eff_plan,
                        "gameplan_text": gp_text,
                        "live_price": live_p,
                        "resurfaced": ack_eval.status == ACK_NEEDS_UPDATE,
                        "reason": ack_eval.reason,
                    }
                )

        core_queue.sort(key=lambda x: (PRIORITY_SORT_ORDER.get(x["priority"], 9), x["symbol"]))

        # ---- 2D. Momentum Pending Broker Orders (Per Account) ----
        active_mom_acct_acks = strategy_service.get_active_account_acknowledgements(
            user_id=current_user_id,
            bucket=BUCKET_MOMENTUM,
        )
        mom_queue: List[Dict[str, Any]] = []
        for sym in momentum_symbols:
            pos = agg_equities[sym]
            quote = live_quotes.get(sym)
            live_p = quote.price if (quote is not None and quote.is_available) else None
            q_res = quant_ratings.get(sym)
            f_snap = cached_fundamentals.get(sym)
            tech = all_technicals.get(sym)
            conv = user_convictions.get(sym)
            g_res = classify_security(
                symbol=sym,
                name=(q_res.name if q_res and q_res.name else pos.get("description")),
                asset_class=(q_res.asset_class if q_res else None),
                sector_industry=(q_res.sector_industry if q_res else None),
                market_cap=(q_res.market_cap if q_res else None),
                summary_flags=(f_snap.summary_risk_flags if f_snap and f_snap.is_available else None),
                override=guardrail_overrides.get(sym),
            )
            is_lev = FLAG_LEVERAGED_ETF in g_res.flags

            pass1 = evaluate_pass1_quality(
                symbol=sym,
                live_price=live_p,
                technicals=tech,
                quant_rating_result=q_res,
                market_regime=market_regime,
                conviction=conv,
                fundamentals=f_snap,
            )
            pass2 = evaluate_pass2_technicals(
                symbol=sym,
                live_price=live_p,
                technicals=tech,
                bucket=BUCKET_MOMENTUM,
            )
            for ap_in in pos.get("account_positions", []):
                ap = evaluate_pass3_account_execution(
                    symbol=sym,
                    bucket=BUCKET_MOMENTUM,
                    live_price=live_p,
                    account_pos=ap_in,
                    technicals=tech,
                    pass1=pass1,
                    pass2=pass2,
                    quant_rating_result=q_res,
                    market_regime=market_regime,
                    is_leveraged=is_lev,
                    fundamentals=f_snap,
                )
                ack_row = active_mom_acct_acks.get((sym, ap.account_id)) or active_mom_acct_acks.get((sym, None))
                ack_eval = evaluate_acknowledgement_state(
                    ack_row=ack_row,
                    current_rule_name=ap.rule_name,
                    current_trigger_price=ap.trigger_price,
                )
                if ack_eval.status != ACK_ACTIVE:
                    mom_queue.append(
                        {
                            "symbol": sym,
                            "plan": ap,
                            "live_price": live_p,
                            "resurfaced": ack_eval.status == ACK_NEEDS_UPDATE,
                            "reason": ack_eval.reason,
                        }
                    )

        mom_queue.sort(
            key=lambda x: (
                PRIORITY_SORT_ORDER.get(x["plan"].priority, 9),
                0 if x["resurfaced"] else 1,
                x["symbol"],
                x["plan"].account_number,
            )
        )

        # Summary Counters
        m1, m2, m3 = st.columns(3)
        m1.metric("Active Gameplan Items", len(active_gp_items))
        m2.metric("Core Actions / Decisions Needed", len(core_queue))
        m3.metric("Momentum Pending Broker Orders", len(mom_queue))

        # Render Core Queue
        st.markdown(f"#### 🏛️ Core — Needs Decision or Opportunity ({len(core_queue)})")
        if not core_queue:
            st.success("✅ No pending Core Thesis Reviews or unreviewed Buy/Trim alerts.")
        else:
            for item in core_queue:
                sym = item["symbol"]
                q_cls = (
                    "queue-urgent"
                    if item["priority"] == PRIORITY_URGENT
                    else ("queue-on-track" if item.get("is_alert_only") else "queue-opportunity")
                )
                price_txt = _fmt_currency(item["live_price"])
                resurf_html = (
                    f'<div style="font-size:0.8rem;color:#9a3412;">🔔 {html.escape(item["reason"])}</div>'
                    if item["resurfaced"] and item["reason"]
                    else ""
                )
                row_html = "".join(
                    [
                        f'<div class="action-queue-row {q_cls}">',
                        '<div class="acct-exec-top">',
                        f'<strong>{html.escape(sym)}</strong>',
                        f'<span>Live: <strong>{html.escape(price_txt)}</strong></span>',
                        f'<span class="acct-tax-pill">{html.escape(item["badge"])}</span>',
                        f'<span>{html.escape(item["summary"])}</span>',
                        "</div>",
                        resurf_html,
                        f'<div class="acct-exec-order">{html.escape(item["plan"])}</div>',
                        "</div>",
                    ]
                )
                st.markdown(row_html, unsafe_allow_html=True)
                is_thesis_rev = item.get("rule_name") == "CORE_THESIS_REVIEW"
                can_mark_alert = bool(item.get("can_mark_alert_set"))
                bc1, bc2, bc3, _bsp = st.columns([1.4, 1.45, 1.15, 2.0])
                with bc1:
                    if st.button("➕ Add to Gameplan", key=f"ac_core_gp_{sym}", use_container_width=True):
                        strategy_service.add_gameplan_item(
                            current_user_id,
                            item["gameplan_text"],
                            symbol=sym,
                        )
                        st.session_state["action_center_flash"] = f"✅ Added **{sym}** action to Gameplan."
                        st.rerun()
                with bc2:
                    if is_thesis_rev:
                        if st.button(
                            "🔍 Thesis Review",
                            type="primary",
                            key=f"ac_core_review_{sym}",
                            use_container_width=True,
                        ):
                            st.session_state["selected_detail_symbol"] = sym
                            st.query_params["symbol"] = sym
                            st.switch_page("pages/6_Stock_Detail.py")
                    elif can_mark_alert:
                        if st.button(
                            "✅ Mark Alert Set",
                            type="primary",
                            key=f"ac_core_alert_set_{sym}",
                            use_container_width=True,
                        ):
                            strategy_service.mark_action_acknowledged(
                                user_id=current_user_id,
                                symbol=sym,
                                bucket=BUCKET_CORE,
                                action_type="ALERT_SET",
                                rule_name=item.get("ack_rule") or item["rule_name"],
                                recommended_price=item.get("ack_trigger"),
                                details=item["summary"],
                                snooze_days=int(item.get("alert_snooze_days") or DEFAULT_REVIEW_SNOOZE_DAYS),
                            )
                            st.session_state["action_center_flash"] = (
                                f"✅ Marked Fidelity alert set for **{sym}** ({_fmt_currency(item.get('ack_trigger'))})."
                            )
                            st.rerun()
                    else:
                        if st.button("🏛️ Open in Core", key=f"ac_core_port_{sym}", use_container_width=True):
                            st.session_state["portfolio_active_tab"] = "CORE"
                            st.switch_page("pages/1_Portfolio.py")
                with bc3:
                    if is_thesis_rev:
                        if st.button("🏛️ Open Core", key=f"ac_core_port_{sym}", use_container_width=True):
                            st.session_state["portfolio_active_tab"] = "CORE"
                            st.switch_page("pages/1_Portfolio.py")
                    else:
                        if st.button("🔎 Details", key=f"ac_core_det_{sym}", use_container_width=True):
                            st.session_state["selected_detail_symbol"] = sym
                            st.query_params["symbol"] = sym
                            st.switch_page("pages/6_Stock_Detail.py")

        # Render Momentum Pending Broker Orders Queue
        st.markdown(f"#### 🚀 Momentum — Pending Broker Orders & Alerts ({len(mom_queue)})")
        if not mom_queue:
            st.success("✅ All Momentum broker orders are placed and up to date.")
        else:
            for item in mom_queue:
                sym = item["symbol"]
                ap = item["plan"]
                q_cls = (
                    "queue-urgent"
                    if ap.priority == PRIORITY_URGENT
                    else ("queue-opportunity" if ap.priority == PRIORITY_OPPORTUNITY else "queue-on-track")
                )
                price_txt = _fmt_currency(item["live_price"])
                tax_lbl = _format_tax_label(ap.tax_treatment)
                resurf_html = (
                    f'<div style="font-size:0.8rem;color:#9a3412;">🔔 Resurfaced: {html.escape(item["reason"])}</div>'
                    if item["resurfaced"] and item["reason"]
                    else ""
                )
                row_html = "".join(
                    [
                        f'<div class="action-queue-row {q_cls}">',
                        '<div class="acct-exec-top">',
                        f'<strong>{html.escape(sym)}</strong>',
                        f'<span>{html.escape(ap.account_number)}</span>',
                        f'<span class="acct-tax-pill">{html.escape(tax_lbl)}</span>',
                        f'<span>Live: <strong>{html.escape(price_txt)}</strong></span>',
                        f'<span class="acct-tax-pill">{html.escape(ap.status_badge)}</span>',
                        "</div>",
                        resurf_html,
                        f'<div class="acct-exec-order"><strong>Order:</strong> {html.escape(ap.recommended_order_summary)}</div>',
                        "</div>",
                    ]
                )
                st.markdown(row_html, unsafe_allow_html=True)
                mc1, mc2, mc3, _msp = st.columns([1.4, 1.5, 1.1, 2.0])
                with mc1:
                    if st.button(
                        "➕ Add to Gameplan",
                        key=f"ac_mom_gp_{sym}_{ap.account_id}",
                        use_container_width=True,
                    ):
                        strategy_service.add_gameplan_item(
                            current_user_id,
                            f"({ap.account_number}) {ap.recommended_order_summary}",
                            symbol=sym,
                        )
                        st.session_state["action_center_flash"] = (
                            f"✅ Added **{sym} ({ap.account_number})** order to Gameplan."
                        )
                        st.rerun()
                with mc2:
                    if st.button(
                        "✅ Mark Order Placed",
                        type="primary",
                        key=f"ac_mom_placed_{sym}_{ap.account_id}",
                        use_container_width=True,
                    ):
                        strategy_service.mark_action_acknowledged(
                            user_id=current_user_id,
                            symbol=sym,
                            bucket=BUCKET_MOMENTUM,
                            action_type="ORDER_PLACED",
                            rule_name=ap.rule_name,
                            recommended_price=ap.trigger_price,
                            details=ap.recommended_order_summary,
                            snooze_days=DEFAULT_REVIEW_SNOOZE_DAYS,
                            account_id=ap.account_id,
                        )
                        st.session_state["action_center_flash"] = (
                            f"✅ Marked **{sym} ({ap.account_number})** order placed at broker."
                        )
                        st.rerun()
                with mc3:
                    if st.button(
                        "🔎 Details",
                        key=f"ac_mom_det_{sym}_{ap.account_id}",
                        use_container_width=True,
                    ):
                        st.session_state["selected_detail_symbol"] = sym
                        st.query_params["symbol"] = sym
                        st.switch_page("pages/6_Stock_Detail.py")

except Exception as exc:
    st.error(f"An error occurred loading Action Center: {exc}")
finally:
    session.close()

st.markdown("---")
st.caption("Tactical Portfolio Engine v1.0.0")
