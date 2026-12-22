"""
Tactical Portfolio Engine - Options Hub (Phase 5A)
3-Area Architecture:
1. Current Holdings (Live): Open Fidelity option contracts enriched with Tastytrade
   REST quotes (Bid/Ask/Mid/Mark/Close), DXLink Greeks, underlying IVR & Liquidity,
   zero-dependency Black-Scholes-Merton theoretical checks, Smart Mid vs. Natural
   Liquidation toggle, live P/L, and Eligible Uncovered 100-Share Lots.
2. Active Strategies (Phase 5B Roadmap): Multi-Wheel Campaigns, Legged-In Diagonals,
   Trade Ledger, Running Return vs. Capital Risked, and Payoff Charts.
3. Income Opportunities (Phase 5C Roadmap): 3-Stage Tastytrade Funnel Scanner for
   Covered Calls, PMCC Leg-Ins, Cash-Secured Puts, and High-IVR Spreads.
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
from market_data_service import MarketDataService, format_et_timestamp
from models import BrokerageAccounts, PortfolioSnapshots, UserTickerSettings
from options_data_service import (
    OPTION_QUOTE_TTL_MINUTES,
    OPTION_WATCH_DTE_THRESHOLD,
    CachedOptionSnapshot,
    CachedUnderlyingMetrics,
    OptionPositionAnalytics,
    OptionsDataService,
    compute_option_position_metrics,
    compute_uncovered_share_lots,
    is_options_market_open,
    parse_option_symbol,
)
from options_pricing import (
    ANOMALY_BELOW_PARITY,
    ANOMALY_CHEAP,
    ANOMALY_QUOTE,
    ANOMALY_RICH,
    DEFAULT_RISK_FREE_RATE,
    SPREAD_TIER_NORMAL,
    SPREAD_TIER_TIGHT,
    SPREAD_TIER_WIDE,
    VALUATION_NATURAL,
    VALUATION_SMART_MID,
)
from tastytrade_client import get_tastytrade_credential_status
from ui_components import escape_md_dollars, render_sidebar, render_wiki_link_button

st.set_page_config(
    page_title="Tactical Portfolio Engine - Options Hub",
    page_icon="⚡",
    layout="wide",
)


def load_css() -> None:
    css_path = os.path.join(os.path.dirname(os.path.dirname(__file__)), "assets", "style.css")
    if os.path.exists(css_path):
        with open(css_path, encoding="utf-8") as f:
            st.markdown(f"<style>{f.read()}</style>", unsafe_allow_html=True)


def _fmt_currency(val: Optional[float], *, signed: bool = False) -> str:
    if val is None or pd.isna(val):
        return "—"
    if signed:
        return f"+${val:,.2f}" if val >= 0 else f"-${abs(val):,.2f}"
    return f"${val:,.2f}" if val >= 0 else f"-${abs(val):,.2f}"


def _fmt_pct(val: Optional[float], *, signed: bool = False, decimals: int = 1) -> str:
    if val is None or pd.isna(val):
        return "—"
    fmt = f"{{:{'+' if signed else ''}.{decimals}f}}%"
    return fmt.format(val)


def _fmt_qty(val: Optional[float]) -> str:
    if val is None or pd.isna(val):
        return "—"
    if abs(val - round(val)) < 1e-6:
        return f"{int(round(val)):,}"
    return f"{val:,.2f}"


def _fmt_anomaly_badges(anomalies: tuple[str, ...]) -> str:
    labels = {
        ANOMALY_BELOW_PARITY: "🚨 Below Parity",
        ANOMALY_QUOTE: "⚠️ Quote Anomaly",
        ANOMALY_RICH: "💎 Rich vs Theo",
        ANOMALY_CHEAP: "🏷️ Cheap vs Theo",
    }
    return " · ".join(labels.get(a, a) for a in anomalies) if anomalies else "—"


def _extract_div_yield_decimal(
    fundamentals_dict: Optional[Dict[str, Any]],
    spot_price: Optional[float] = None,
) -> float:
    """Safely derive annual dividend yield as a decimal (e.g., 0.04) from cached Yahoo fundamentals."""
    if not fundamentals_dict or not isinstance(fundamentals_dict, dict):
        return 0.0
    # Primary: annual dividendRate ($/share) divided by live spot price
    raw_rate = fundamentals_dict.get("dividendRate")
    if raw_rate is not None and spot_price is not None and spot_price > 0:
        try:
            rate = float(raw_rate)
            if rate > 0.0:
                return max(0.0, min(rate / float(spot_price), 0.25))
        except (TypeError, ValueError):
            pass
    # Secondary: explicit dividend_yield / dividendYield if present
    raw_yield = fundamentals_dict.get("dividend_yield") or fundamentals_dict.get("dividendYield")
    if raw_yield is None:
        return 0.0
    try:
        val = float(raw_yield)
    except (TypeError, ValueError):
        return 0.0
    if val <= 0.0:
        return 0.0
    if val > 0.5:
        val = val / 100.0
    return max(0.0, min(val, 0.25))


def _get_session_risk_free_rate(market_service: MarketDataService) -> float:
    """Fetch 13-week T-Bill (^IRX) yield once per session for Black-Scholes, falling back cleanly."""
    cached = st.session_state.get("_options_risk_free_rate")
    if isinstance(cached, float) and 0.0 <= cached <= 0.20:
        return cached
    rate = DEFAULT_RISK_FREE_RATE
    try:
        q = market_service.get_quote("^IRX", force_refresh=False, auto_fetch_missing=True)
        if q is not None and q.is_available and q.price is not None and 0.1 <= q.price <= 20.0:
            rate = float(q.price) / 100.0
    except Exception:
        rate = DEFAULT_RISK_FREE_RATE
    st.session_state["_options_risk_free_rate"] = rate
    return rate


def _build_contract_display_row(pos: OptionPositionAnalytics) -> Dict[str, Any]:
    """Convert an OptionPositionAnalytics DTO into a clean scannable table row."""
    val = pos.valuation
    spread = val.spread

    if pos.bid is not None and pos.ask is not None:
        bid_ask_str = f"${pos.bid:,.2f} × ${pos.ask:,.2f}"
    else:
        bid_ask_str = "—"

    if spread.spread_dollars is not None:
        sp_pct = f" ({spread.spread_pct:.0f}%)" if spread.spread_pct is not None else ""
        spread_str = f"{spread.label} ${spread.spread_dollars:.2f}{sp_pct}"
    else:
        spread_str = "—"

    price_str = (
        f"${val.price:,.2f} [{val.source}]"
        if val.is_available and val.price is not None
        else "Unavailable"
    )

    if val.bs_theo_price is not None:
        diff_txt = f" ({val.theo_diff_pct:+.0f}%)" if val.theo_diff_pct is not None else ""
        bs_str = f"${val.bs_theo_price:,.2f}{diff_txt}"
    else:
        bs_str = "—"

    if pos.intrinsic_per_share is not None and pos.extrinsic_per_share is not None:
        int_ext_str = f"${pos.intrinsic_per_share:.2f} / ${pos.extrinsic_per_share:.2f}"
    elif pos.intrinsic_per_share is not None:
        int_ext_str = f"${pos.intrinsic_per_share:.2f} / —"
    else:
        int_ext_str = "—"

    dte_badge = (
        f"🔴 EXP ({pos.dte}d)"
        if pos.dte_status == "EXPIRED"
        else (f"🟡 {pos.dte}d" if pos.dte_status == "WATCH_21D" else f"{pos.dte}d")
    )

    opt_label = "Call" if pos.option_type == "C" else "Put"
    adj_flag = f" ⚠️ Adj ({pos.shares_per_contract}sh)" if pos.is_adjusted else ""
    contract_str = f"{pos.expiration:%Y-%m-%d} ${pos.strike:g} {opt_label}{adj_flag}"

    greeks_tag = (
        ""
        if pos.greeks_source == "DXLink"
        else (" [Theo]" if pos.greeks_source == "Theoretical" else "")
    )
    delta_str = f"{pos.delta:+.2f}{greeks_tag}" if pos.delta is not None else "—"
    theta_str = f"{pos.theta:+.3f}" if pos.theta is not None else "—"
    iv_str = f"{pos.implied_volatility * 100.0:.1f}%" if pos.implied_volatility is not None else "—"

    if pos.unrealized_pl_dollars is not None:
        pl_pct_part = (
            f" ({pos.unrealized_pl_pct:+.1f}%)" if pos.unrealized_pl_pct is not None else ""
        )
        pl_str = f"{_fmt_currency(pos.unrealized_pl_dollars, signed=True)}{pl_pct_part}"
    else:
        pl_str = "—"

    credit_cap_str = (
        f"{pos.pct_credit_captured:.0f}%"
        if pos.pct_credit_captured is not None
        else "—"
    )

    moneyness_str = (
        f"{pos.moneyness} ({pos.pct_to_strike:+.1f}%)"
        if pos.pct_to_strike is not None
        else pos.moneyness
    )

    return {
        "Account": pos.account_number,
        "Dir": "🔴 SHORT" if pos.direction == "SHORT" else "🟢 LONG",
        "Qty": _fmt_qty(pos.quantity),
        "Contract": contract_str,
        "DTE": dte_badge,
        "Moneyness": moneyness_str,
        "Bid × Ask": bid_ask_str,
        "Spread": spread_str,
        "Price [Source]": price_str,
        "Theoretical (vs Mkt)": bs_str,
        "Anomaly": _fmt_anomaly_badges(val.anomalies),
        "Int / Ext": int_ext_str,
        "Delta": delta_str,
        "Theta": theta_str,
        "IV": iv_str,
        "Avg Cost": _fmt_currency(pos.avg_cost),
        "Live Value": _fmt_currency(pos.live_market_value),
        "Live P/L": pl_str,
        "Credit Cap": credit_cap_str,
    }


load_css()
current_user = get_current_user()
render_sidebar(current_user)

# Top Header Bar
hdr_c1, hdr_c2, hdr_c3 = st.columns([3.6, 1.35, 0.85])
with hdr_c1:
    st.title("⚡ Options Hub")
    session_mode_label = "Regular Options Hours (15m TTL)" if is_options_market_open() else "After Hours / Weekend (Last Close Preserved)"
    st.caption(
        f"Live Tastytrade Bid/Ask, DXLink Greeks, IVR & Black-Scholes-Merton analytics for your Fidelity options · "
        f"**{session_mode_label}** · All times in Eastern Time (ET)."
    )
with hdr_c2:
    st.write("")
    force_refresh_options = st.button(
        "🔄 Refresh Options Data",
        type="primary",
        use_container_width=True,
        key="options_hub_refresh_btn",
    )
with hdr_c3:
    st.write("")
    render_wiki_link_button("overview", key="options_hub_wiki_btn")

if not current_user or not isinstance(current_user, dict) or not current_user.get("email"):
    st.error("Unable to identify the current user. Set DEV_USER_EMAIL in .streamlit/secrets.toml for local testing.")
    st.stop()

opt_flash = st.session_state.pop("options_hub_flash", None)
if opt_flash:
    st.success(escape_md_dollars(opt_flash))
opt_warnings = st.session_state.pop("options_hub_warnings", None)
if opt_warnings:
    st.warning(escape_md_dollars(opt_warnings))

tt_cred_status = get_tastytrade_credential_status()
if not tt_cred_status["configured"]:
    st.warning(
        "⚠️ **Tastytrade API not configured yet.** Add `TASTYTRADE_CLIENT_SECRET` and `TASTYTRADE_REFRESH_TOKEN` "
        "to `.streamlit/secrets.toml` (local) or Cloud Run Secret Manager (production). "
        "Uploaded Fidelity contracts still display below with Black-Scholes fallback where underlying data is available."
    )

session = SessionLocal()
try:
    current_user_id = current_user.get("id")
    if current_user_id is None:
        current_user_id = get_or_create_user_record(session, current_user["email"]).id

    # Load user's accounts, option rows, equity rows, and strategy buckets
    stmt = (
        select(PortfolioSnapshots, BrokerageAccounts.account_number)
        .join(BrokerageAccounts, PortfolioSnapshots.account_id == BrokerageAccounts.id)
        .where(BrokerageAccounts.user_id == current_user_id)
        .order_by(BrokerageAccounts.account_number, PortfolioSnapshots.symbol)
    )
    all_rows = session.execute(stmt).all()

    option_db_rows: List[Dict[str, Any]] = []
    equity_db_rows: List[Dict[str, Any]] = []
    account_names_set: set[str] = set()

    for snap, acct_num in all_rows:
        account_names_set.add(acct_num)
        if snap.asset_type == ASSET_OPTION:
            option_db_rows.append(
                {
                    "account_number": acct_num,
                    "symbol": snap.symbol,
                    "description": snap.description or "",
                    "quantity": float(snap.total_quantity),
                    "avg_cost": float(snap.avg_cost) if snap.avg_cost is not None else None,
                    "basis": float(snap.basis) if snap.basis is not None else None,
                    "upload_last": float(snap.last_price) if snap.last_price is not None else None,
                    "upload_value": float(snap.value) if snap.value is not None else None,
                    "snapshot_at": snap.snapshot_at,
                }
            )
        elif snap.asset_type == ASSET_EQUITY:
            equity_db_rows.append(
                {
                    "account_number": acct_num,
                    "symbol": snap.symbol.strip().upper(),
                    "quantity": float(snap.total_quantity),
                }
            )

    # User strategy buckets for Uncovered Share Lots table
    bucket_rows = (
        session.execute(
            select(UserTickerSettings).where(UserTickerSettings.user_id == current_user_id)
        )
        .scalars()
        .all()
    )
    bucket_by_symbol = {r.symbol.strip().upper(): r.category for r in bucket_rows}

    # Parse all option contracts & collect all relevant underlying symbols
    raw_option_symbols = [r["symbol"] for r in option_db_rows]
    parsed_underlyings = {
        p.underlying_symbol
        for raw in raw_option_symbols
        for p in [parse_option_symbol(raw)]
        if p is not None
    }
    cc_candidate_underlyings = {
        eq["symbol"] for eq in equity_db_rows if eq["quantity"] >= 100.0
    }
    all_underlyings = sorted(parsed_underlyings | cc_candidate_underlyings)

    options_service = OptionsDataService(session)
    market_service = MarketDataService(session)
    fundamentals_service = FundamentalsService(session)

    # Check if Postgres cache is completely empty on first visit while Tastytrade is configured -> auto-seed once!
    initial_cached_map = options_service.get_cached_option_snapshots(raw_option_symbols)
    has_any_cached_quote = any(
        snap.quote_fetched_at is not None for snap in initial_cached_map.values()
    )
    auto_seed_needed = (
        bool(raw_option_symbols)
        and tt_cred_status["configured"]
        and (not has_any_cached_quote)
        and (not st.session_state.get("_options_auto_seeded_once", False))
    )

    # Explicit Refresh (or first-ever auto-seed when Postgres cache is empty)
    if force_refresh_options or auto_seed_needed:
        if auto_seed_needed:
            st.session_state["_options_auto_seeded_once"] = True
        with st.spinner("Refreshing Tastytrade option quotes, Greeks, underlying IVR, and live stock prices..."):
            refresh_res = options_service.refresh_options_for_positions(
                raw_option_symbols,
                extra_underlyings=all_underlyings,
                force_refresh=force_refresh_options,
            )
            if all_underlyings:
                market_service.get_quotes(
                    all_underlyings,
                    force_refresh=force_refresh_options,
                    auto_fetch_missing=True,
                )
        if refresh_res.success:
            msg = (
                f"Refreshed Tastytrade data: **{refresh_res.quotes_updated}** quote(s), "
                f"**{refresh_res.greeks_updated}** Greek(s), **{refresh_res.metrics_updated}** underlying IVR metric(s)."
            )
            if refresh_res.warnings:
                st.session_state["options_hub_warnings"] = " · ".join(refresh_res.warnings)
            if force_refresh_options:
                st.session_state["options_hub_flash"] = msg
                st.rerun()
        else:
            st.error(f"Tastytrade refresh failed: {refresh_res.error}")

    # Instant 0-API-call Postgres reads for cached option snapshots, underlying metrics, stock prices & dividends
    cached_opt_map: Dict[str, CachedOptionSnapshot] = options_service.get_cached_option_snapshots(
        raw_option_symbols
    )
    cached_metrics_map: Dict[str, CachedUnderlyingMetrics] = options_service.get_cached_underlying_metrics(
        all_underlyings
    )
    stock_quotes_map = (
        market_service.get_quotes(all_underlyings, force_refresh=False, auto_fetch_missing=True)
        if all_underlyings
        else {}
    )
    spot_by_symbol: Dict[str, Optional[float]] = {
        sym: (q.price if q is not None and q.is_available else None)
        for sym, q in stock_quotes_map.items()
    }
    cached_fund_map = (
        fundamentals_service.get_fundamentals_batch(all_underlyings, auto_fetch_missing=False)
        if all_underlyings
        else {}
    )
    div_yield_by_symbol: Dict[str, float] = {
        sym: _extract_div_yield_decimal(
            f.fundamentals if f else None,
            spot_price=spot_by_symbol.get(sym),
        )
        for sym, f in cached_fund_map.items()
    }
    risk_free_rate = _get_session_risk_free_rate(market_service)

    # Controls Bar: Active Tab + Valuation Mode Toggle
    if "options_active_tab" not in st.session_state:
        st.session_state["options_active_tab"] = "HOLDINGS"

    tab_c1, tab_c2, tab_c3, mode_col = st.columns([1.3, 1.4, 1.4, 1.7])
    with tab_c1:
        if st.button(
            f"📜 Current Holdings ({len(option_db_rows)})",
            type="primary" if st.session_state["options_active_tab"] == "HOLDINGS" else "secondary",
            use_container_width=True,
            key="opt_tab_holdings",
        ):
            st.session_state["options_active_tab"] = "HOLDINGS"
            st.rerun()
    with tab_c2:
        if st.button(
            "🎯 Active Strategies (5B)",
            type="primary" if st.session_state["options_active_tab"] == "STRATEGIES" else "secondary",
            use_container_width=True,
            key="opt_tab_strategies",
        ):
            st.session_state["options_active_tab"] = "STRATEGIES"
            st.rerun()
    with tab_c3:
        if st.button(
            "💸 Income Opportunities (5C)",
            type="primary" if st.session_state["options_active_tab"] == "INCOME" else "secondary",
            use_container_width=True,
            key="opt_tab_income",
        ):
            st.session_state["options_active_tab"] = "INCOME"
            st.rerun()
    with mode_col:
        val_choice = st.radio(
            "Valuation Mode",
            options=[VALUATION_SMART_MID, VALUATION_NATURAL],
            format_func=lambda m: (
                "Smart Mid (Fair Value)"
                if m == VALUATION_SMART_MID
                else "Market Exit (Bid for long/Ask for short)"
            ),
            horizontal=True,
            label_visibility="collapsed",
            key="options_valuation_mode",
        )

    # Compute analytics for every held option position
    analytics_list: List[OptionPositionAnalytics] = []
    unparsed_rows: List[Dict[str, Any]] = []
    for row in option_db_rows:
        parsed = parse_option_symbol(row["symbol"])
        if parsed is None:
            unparsed_rows.append(row)
            continue
        snap = cached_opt_map.get(parsed.occ_21_symbol)
        u_sym = snap.underlying_symbol if (snap and snap.underlying_symbol) else parsed.underlying_symbol
        item = compute_option_position_metrics(
            account_number=row["account_number"],
            raw_symbol=row["symbol"],
            description=row["description"],
            quantity=row["quantity"],
            avg_cost=row["avg_cost"],
            basis=row["basis"],
            snapshot=snap,
            underlying_spot=spot_by_symbol.get(u_sym),
            underlying_metrics=cached_metrics_map.get(u_sym),
            valuation_mode=val_choice,
            risk_free_rate=risk_free_rate,
            div_yield=div_yield_by_symbol.get(u_sym, 0.0),
        )
        if item is not None:
            analytics_list.append(item)

    active_tab = st.session_state["options_active_tab"]

    # ==========================================================
    # TAB 1: AREA 1 — CURRENT HOLDINGS (LIVE)
    # ==========================================================
    if active_tab == "HOLDINGS":
        # Compute portfolio-wide KPIs
        long_contracts = sum(int(abs(round(p.quantity))) for p in analytics_list if p.quantity > 0)
        short_contracts = sum(int(abs(round(p.quantity))) for p in analytics_list if p.quantity < 0)
        watch_21d_count = sum(1 for p in analytics_list if p.dte_status in ("WATCH_21D", "EXPIRED"))
        nearest_dte = min((p.dte for p in analytics_list), default=None)

        priced_items = [p for p in analytics_list if p.live_market_value is not None]
        total_live_val = sum(p.live_market_value for p in priced_items if p.live_market_value is not None)
        pl_items = [p for p in analytics_list if p.unrealized_pl_dollars is not None]
        total_pl = sum(p.unrealized_pl_dollars for p in pl_items if p.unrealized_pl_dollars is not None)

        delta_items = [p.pos_delta for p in analytics_list if p.pos_delta is not None]
        theta_items = [p.pos_theta for p in analytics_list if p.pos_theta is not None]
        net_delta = sum(delta_items) if delta_items else None
        net_theta = sum(theta_items) if theta_items else None

        latest_quote_ts = max(
            (p.quote_fetched_at for p in analytics_list if p.quote_fetched_at is not None),
            default=None,
        )
        fresh_quotes_count = sum(1 for p in analytics_list if p.quote_status in ("Live", "Last Close"))
        any_stale_or_unfetched = len(analytics_list) > 0 and fresh_quotes_count < len(analytics_list)

        val_kpi_str = (
            _fmt_currency(total_live_val)
            if (analytics_list and len(priced_items) == len(analytics_list))
            else (f"{_fmt_currency(total_live_val)}*" if priced_items else "Unavailable")
        )
        pl_kpi_str = (
            f"P/L: {_fmt_currency(total_pl, signed=True)}"
            if pl_items
            else "Click Refresh for live P/L"
        )
        delta_kpi_str = f"{net_delta:+,.1f} sh" if net_delta is not None else "Unavailable"
        theta_kpi_str = (
            f"Theta: {_fmt_currency(net_theta, signed=True)}/day"
            if net_theta is not None
            else "Theta: —"
        )
        freshness_status = (
            f"{fresh_quotes_count}/{len(analytics_list)} Fresh"
            if analytics_list
            else "No Contracts"
        )
        freshness_ts_str = format_et_timestamp(latest_quote_ts) if latest_quote_ts else "Never fetched"

        kpi_html = "".join(
            [
                '<div class="options-kpi-strip">',
                '<div class="options-kpi-card">',
                '<div class="options-kpi-label">Open Contracts</div>',
                f'<div class="options-kpi-value">{len(analytics_list)} leg(s)</div>',
                f'<div class="options-kpi-sub">🟢 {long_contracts} Long · 🔴 {short_contracts} Short</div>',
                "</div>",
                '<div class="options-kpi-card">',
                '<div class="options-kpi-label">Net Options Value</div>',
                f'<div class="options-kpi-value">{html.escape(val_kpi_str)}</div>',
                f'<div class="options-kpi-sub">{html.escape(pl_kpi_str)}</div>',
                "</div>",
                '<div class="options-kpi-card">',
                '<div class="options-kpi-label">Net Greeks (Share-Eq)</div>',
                f'<div class="options-kpi-value">Δ {html.escape(delta_kpi_str)}</div>',
                f'<div class="options-kpi-sub">{html.escape(theta_kpi_str)}</div>',
                "</div>",
                '<div class="options-kpi-card">',
                f'<div class="options-kpi-label">≤ {OPTION_WATCH_DTE_THRESHOLD} DTE Watch</div>',
                f'<div class="options-kpi-value">{watch_21d_count} leg(s)</div>',
                f'<div class="options-kpi-sub">Nearest Expiry: {f"{nearest_dte}d" if nearest_dte is not None else "—"}</div>',
                "</div>",
                '<div class="options-kpi-card">',
                '<div class="options-kpi-label">Options Feed Status</div>',
                f'<div class="options-kpi-value">{html.escape(freshness_status)}</div>',
                f'<div class="options-kpi-sub">{html.escape(freshness_ts_str)}</div>',
                "</div>",
                "</div>",
            ]
        )
        st.markdown(kpi_html, unsafe_allow_html=True)

        if any_stale_or_unfetched and tt_cred_status["configured"]:
            st.info(
                "ℹ️ Some contracts have unfetched or stale quotes/Greeks (showing Cached Prior or Black-Scholes "
                "Theoretical estimates where possible). Click **🔄 Refresh Options Data** above to pull live Tastytrade quotes & DXLink Greeks."
            )

        # Filters Row
        flt_c1, flt_c2, flt_c3 = st.columns([1.8, 1.5, 1.5])
        with flt_c1:
            acct_options = ["All Accounts"] + sorted(account_names_set)
            selected_acct = st.selectbox("Filter by Account", options=acct_options, key="opt_acct_filter")
        with flt_c2:
            view_mode = st.radio(
                "Layout",
                options=["Grouped by Underlying", "Flat Table"],
                horizontal=True,
                key="opt_layout_mode",
            )
        with flt_c3:
            hide_expired = st.checkbox("Hide Expired Contracts", value=False, key="opt_hide_expired")

        filtered_positions = [
            p
            for p in analytics_list
            if (selected_acct == "All Accounts" or p.account_number == selected_acct)
            and (not hide_expired or p.dte >= 0)
        ]

        # Shares held per underlying (for group header context)
        shares_by_underlying: Dict[str, float] = {}
        for eq in equity_db_rows:
            if selected_acct != "All Accounts" and eq["account_number"] != selected_acct:
                continue
            shares_by_underlying[eq["symbol"]] = shares_by_underlying.get(eq["symbol"], 0.0) + eq["quantity"]

        if not filtered_positions:
            st.info(
                "No open option contracts match the current filter. Upload a Fidelity Trader Plus CSV on "
                "**📤 Uploads** to import open option positions."
            )
        elif view_mode == "Flat Table":
            flat_rows = [
                {"Underlying": p.underlying_symbol, **_build_contract_display_row(p)}
                for p in sorted(filtered_positions, key=lambda x: (x.underlying_symbol, x.expiration, x.strike))
            ]
            st.dataframe(pd.DataFrame(flat_rows), use_container_width=True, hide_index=True)
        else:
            # Grouped by Underlying
            grouped: Dict[str, List[OptionPositionAnalytics]] = {}
            for p in filtered_positions:
                grouped.setdefault(p.underlying_symbol, []).append(p)

            for u_sym in sorted(grouped.keys()):
                legs = sorted(grouped[u_sym], key=lambda x: (x.expiration, x.strike, x.option_type))
                u_spot = spot_by_symbol.get(u_sym)
                u_metric = cached_metrics_map.get(u_sym)
                u_shares = shares_by_underlying.get(u_sym, 0.0)

                spot_txt = f"${u_spot:,.2f}" if u_spot is not None else "Spot Unavailable"

                # IVR badge
                if u_metric and u_metric.iv_rank is not None:
                    ivr_val = u_metric.iv_rank
                    ivr_cls = (
                        "options-ivr-high"
                        if ivr_val >= 50.0
                        else ("options-ivr-mid" if ivr_val >= 25.0 else "options-ivr-low")
                    )
                    ivr_html = f'<span class="options-pill {ivr_cls}">IVR {ivr_val:.1f}%</span>'
                else:
                    ivr_html = '<span class="options-pill options-ivr-low">IVR —</span>'

                ivp_txt = (
                    f"IVP {u_metric.iv_percentile:.0f}%"
                    if (u_metric and u_metric.iv_percentile is not None)
                    else ""
                )
                ivx_txt = (
                    f"IVx {u_metric.iv_index * 100.0:.1f}%"
                    if (u_metric and u_metric.iv_index is not None)
                    else ""
                )
                liq_txt = (
                    f"Liq {'★' * max(0, min(5, u_metric.liquidity_rating))}{'☆' * max(0, 5 - u_metric.liquidity_rating)}"
                    if (u_metric and u_metric.liquidity_rating is not None)
                    else ""
                )
                earn_txt = (
                    f"📅 Earn: {u_metric.earnings_date:%Y-%m-%d}"
                    if (u_metric and u_metric.earnings_date is not None)
                    else ""
                )
                shares_txt = f"Shares Held: {_fmt_qty(u_shares)}" if u_shares > 0 else "No Equity Shares"

                u_deltas = [l.pos_delta for l in legs if l.pos_delta is not None]
                u_thetas = [l.pos_theta for l in legs if l.pos_theta is not None]
                u_net_delta = (sum(u_deltas) + u_shares) if u_deltas else None
                u_net_theta = sum(u_thetas) if u_thetas else None
                u_greeks_txt = " · ".join(
                    part
                    for part in [
                        f"Net Δ: {u_net_delta:+,.1f} sh" if u_net_delta is not None else "",
                        f"Θ: {_fmt_currency(u_net_theta, signed=True)}/day" if u_net_theta is not None else "",
                    ]
                    if part
                )

                meta_bits = [x for x in [ivp_txt, ivx_txt, liq_txt, earn_txt, shares_txt, u_greeks_txt] if x]
                meta_html = " · ".join(html.escape(b) for b in meta_bits)

                with st.container(border=True):
                    st.markdown(
                        '<div class="options-underlying-header">'
                        '<div class="options-underlying-title">'
                        f'<span class="options-underlying-sym">{html.escape(u_sym)}</span>'
                        f'<span class="options-underlying-spot">{html.escape(spot_txt)}</span>'
                        f"{ivr_html}"
                        "</div>"
                        f'<div class="options-underlying-meta">{meta_html}</div>'
                        "</div>",
                        unsafe_allow_html=True,
                    )
                    df_legs = pd.DataFrame([_build_contract_display_row(l) for l in legs])
                    st.dataframe(df_legs, use_container_width=True, hide_index=True)

        if unparsed_rows:
            with st.expander(f"⚠️ {len(unparsed_rows)} Unrecognized Option Symbol(s)", expanded=False):
                st.dataframe(pd.DataFrame(unparsed_rows), use_container_width=True, hide_index=True)

        # Uncovered 100-Share Lots Eligible for Covered Calls
        st.markdown("---")
        st.subheader("📦 Eligible Uncovered 100-Share Lots (Covered Call Capacity)")
        filtered_equities = [
            eq
            for eq in equity_db_rows
            if selected_acct == "All Accounts" or eq["account_number"] == selected_acct
        ]
        uncovered_lots = compute_uncovered_share_lots(
            filtered_equities,
            filtered_positions,
            bucket_by_symbol=bucket_by_symbol,
            spot_by_symbol=spot_by_symbol,
            metrics_by_symbol=cached_metrics_map,
        )
        if uncovered_lots:
            st.caption(
                "Equity lots with **≥ 100 uncovered shares** (after subtracting open short calls in the same account). "
                "These feed directly into the Phase 5B Wheel/CC workspace and Phase 5C Income Opportunities Scanner."
            )
            lot_rows = [
                {
                    "Account": lot.account_number,
                    "Symbol": lot.symbol,
                    "Bucket": lot.strategy_bucket,
                    "Spot Price": _fmt_currency(lot.spot_price),
                    "Total Shares": _fmt_qty(lot.total_shares),
                    "Open Short Calls": lot.short_call_contracts,
                    "Uncovered Shares": _fmt_qty(lot.uncovered_shares),
                    "Eligible CC Contracts": lot.eligible_cc_contracts,
                    "IVR": _fmt_pct(lot.iv_rank),
                    "Liquidity": (
                        f"{'★' * max(0, min(5, lot.liquidity_rating))}{'☆' * max(0, 5 - lot.liquidity_rating)}"
                        if lot.liquidity_rating is not None
                        else "—"
                    ),
                }
                for lot in uncovered_lots
            ]
            st.dataframe(pd.DataFrame(lot_rows), use_container_width=True, hide_index=True)
        else:
            st.info("No uncovered ≥100-share equity lots found in the selected account(s).")

    # ==========================================================
    # TAB 2: AREA 2 — ACTIVE STRATEGIES (PHASE 5B ROADMAP)
    # ==========================================================
    elif active_tab == "STRATEGIES":
        st.subheader("🎯 Active Strategies & Multi-Wheel Campaigns (Phase 5B)")
        st.info(
            "Coming next in **Phase 5B**: Group open legs and share lots into named strategy campaigns "
            "(including running multiple separate Wheels on the same ticker like `F`, legged-in Diagonals/PMCCs, "
            "Covered Calls, Vertical Spreads, Iron Condors, and Butterflies) with:"
        )
        st.markdown(
            "- **Persistent Trade Ledger + 1-Click Closed-Leg Reconciliation:** Automatically detects expired/closed legs "
            "between Fidelity CSV uploads so you can log Expired Worthless, Buy-to-Close, or Assignment in 1 click.\n"
            "- **True Wheel & Campaign Math:** Cumulative Realized Credits, **Adjusted Cost Basis**, and **Running Return vs. Capital Risked** (total & annualized).\n"
            "- **Management Alerts & Payoff Charts:** 50% profit-take triggers, 21-DTE roll alerts, Earnings collision warnings, and interactive Altair Expiration + T+0 Payoff Curves."
        )

    # ==========================================================
    # TAB 3: AREA 3 — INCOME OPPORTUNITIES (PHASE 5C ROADMAP)
    # ==========================================================
    elif active_tab == "INCOME":
        st.subheader("💸 Options Income Opportunities Scanner (Phase 5C)")
        st.info(
            "Coming in **Phase 5C**: An API-polite 3-stage Tastytrade scanner ranking **right-now** income setups "
            "across your existing shares, LEAPS, and available cash (`SPAXX`):"
        )
        st.markdown(
            "- **Covered Calls** on eligible ≥100-share lots & active Wheel CC stages (respecting Core vs. Do Not Trade buckets and avoiding oversold dips).\n"
            "- **Diagonal / PMCC Short-Call Leg-Ins** against your long LEAPS (guarding LEAPS cost basis against upside lock-in loss).\n"
            "- **Cash-Secured Puts** anchored to high-quality Portfolio & Watchlist Buy Zones sized to actual `SPAXX` cash.\n"
            "- **High-IVR Credit Spreads & Gatekeeper (`IVR > 60`) Pivots**, scored on Annualized Return on Capital, IVR edge, calibrated bid-ask spread quality, Delta/POP, and Earnings safety."
        )

finally:
    session.close()
