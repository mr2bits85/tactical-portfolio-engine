"""
Tactical Portfolio Engine - Deploy Capital & Watchlist
Answers: "I have $X to invest — what is in its Buy Zone right now, what is approaching
its Buy Zone, and which opportunities rank highest on Stock Quality + Price/Entry?"

Layer 1 Scope:
- Evaluates both Current Holdings (Core & Momentum) and your Personal Watchlist
  (`user_target_watchlists`).
- Pure Quality (60 pts) + Price/Entry (40 pts) ranking — Portfolio Fit / diversification
  stays cleanly decoupled for Layer 2.
- Separates actionable candidates into TWO distinct ranked lists:
    1. In Buy Zone Now
    2. Near Buy Zone (within max(base_pct, 1.5x ATR) — adaptive for volatile stocks!)
- Integrates per-account Cash (SPAXX) balances from your latest Fidelity CSV and
  generates 2-tranche share sizing with one-click staging to After-Hours Gameplan.
"""
from datetime import datetime, timezone
import html
import math
import os
import sys
from typing import Any, Dict, List, Optional

import pandas as pd
import streamlit as st
from sqlalchemy import select

sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from auth import get_current_user, get_or_create_user_record
from csv_parser import ASSET_CASH, ASSET_EQUITY
from database import SessionLocal
from fundamentals_service import (
    MAX_UNCACHED_BATCH,
    FundamentalsService,
    resolve_target_price,
)
from market_breadth_service import MarketBreadthService
from market_data_service import DEFAULT_MAX_AGE_MINUTES, EASTERN_TZ, MarketDataService, PriceQuote
from models import BrokerageAccounts, PortfolioSnapshots
from portfolio_strategy_service import (
    BUCKET_CORE,
    BUCKET_DO_NOT_TRADE,
    BUCKET_MOMENTUM,
    BUCKET_UNASSIGNED,
    DEDICATED_MANAGER_SYMBOLS,
    DEPLOY_DEFAULT_MIN_QUALITY,
    DEPLOY_DEFAULT_MIN_SCORE,
    DEPLOY_PATIENCE_GAP_PTS,
    NEAR_BUY_ZONE_DEFAULT_PCT,
    OPP_GROUP_EXCLUDED,
    OPP_GROUP_EXTENDED,
    OPP_GROUP_IN_ZONE,
    OPP_GROUP_NEAR_ZONE,
    QUALITY_STRONG,
    QUALITY_WEAK,
    BuyOpportunityEvaluation,
    MarketRegimeSnapshot,
    Pass1QualityResult,
    Pass2TechnicalResult,
    PortfolioStrategyService,
    StockTechnicals,
    classify_quant_rating,
    compute_market_regime,
    compute_stock_technicals,
    evaluate_buy_opportunity,
    evaluate_core_position,
    evaluate_pass1_quality,
    evaluate_pass2_technicals,
    passes_deploy_quality_gate,
    resolve_sector_etf,
)
from quant_ratings_service import (
    QUANT_RATING_MAX_AGE_DAYS,
    QuantRatingResult,
    QuantRatingsService,
)
from security_guardrails import (
    SecurityGuardrailResult,
    SecurityGuardrailService,
    classify_security,
)
from ui_components import (
    escape_md_dollars,
    format_fetched_cell,
    format_price_cell,
    render_deploy_breadth_banner,
    render_sidebar,
)

st.set_page_config(
    page_title="Tactical Portfolio Engine - Deploy Capital",
    page_icon="💰",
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


def _get_cached_market_regime(
    market_service: MarketDataService,
    force_refresh: bool,
    sector_etfs: Optional[List[str]] = None,
) -> MarketRegimeSnapshot:
    """Reuse daily SPY/IWM/^VIX + SPDR Sector ETF Market Regime snapshot shared across pages."""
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
    """Compute and cache daily 2-year OHLCV technicals across candidate symbols (1 batch call)."""
    today_et = datetime.now(timezone.utc).astimezone(EASTERN_TZ).strftime("%Y-%m-%d")
    cache_key = "portfolio_ohlcv_cache_v1"
    cache = st.session_state.get(cache_key)
    if cache is None or cache.get("date") != today_et or force_refresh:
        cache = {"date": today_et, "results": {}}
        st.session_state[cache_key] = cache

    cached_results = cache["results"]
    missing = [s for s in symbols if s not in cached_results]
    if missing:
        batch_res = market_service.get_historical_data_batch(
            missing,
            period="2y",
            interval="1d",
            broker_name="Fidelity",
        )
        for sym in missing:
            cached_results[sym] = batch_res.get(sym)

    tech_map: Dict[str, StockTechnicals] = {}
    for sym in symbols:
        hist = cached_results.get(sym)
        quote = live_quotes.get(sym)
        live_p = quote.price if (quote is not None and quote.is_available) else None
        tech_map[sym] = compute_stock_technicals(
            symbol=sym,
            ohlcv_df=hist.data if (hist is not None and hist.is_available) else None,
            fetched_at=hist.fetched_at if hist is not None else None,
            live_price=live_p,
        )
    return tech_map


def _build_tranche_text(opp: BuyOpportunityEvaluation, cash_amount: float) -> str:
    """Build crisp 2-tranche sizing guidance for the user's selected cash amount."""
    if cash_amount <= 0 or opp.live_price is None or opp.live_price <= 0:
        return opp.summary_note

    half_cash = cash_amount / 2.0
    if opp.group == OPP_GROUP_IN_ZONE:
        entry_1 = opp.live_price
        sh_1 = max(0, int(math.floor(half_cash / entry_1)))
        entry_2 = opp.buy_zone_low if (opp.buy_zone_low is not None and opp.buy_zone_low > 0) else entry_1
        sh_2 = max(0, int(math.floor(half_cash / entry_2)))
        if sh_1 >= 1:
            return (
                f"Tranche 1 (50% = ${half_cash:,.0f}): ~{sh_1:,} sh @ ~${entry_1:,.2f} now  ·  "
                f"Tranche 2 (50% = ${half_cash:,.0f}): reserve ~{sh_2:,} sh near ${entry_2:,.2f}"
            )
        tot_sh = cash_amount / entry_1
        return f"${cash_amount:,.0f} buys ~{tot_sh:.2f} sh @ ~${entry_1:,.2f} (split into 2 tranches near ${entry_2:,.2f})"

    # Near Buy Zone
    alert_p = opp.alert_price or opp.buy_zone_high or opp.live_price
    sh_1 = max(0, int(math.floor(half_cash / alert_p))) if alert_p > 0 else 0
    low_p = opp.buy_zone_low if (opp.buy_zone_low is not None and opp.buy_zone_low > 0) else alert_p
    sh_2 = max(0, int(math.floor(half_cash / low_p))) if low_p > 0 else 0
    win_lbl = f"{opp.effective_near_window_pct:.1f}%{' (1.5×ATR)' if opp.atr_expanded else ''}"
    dist_txt = (
        f"+{opp.distance_to_zone_pct:.1f}% above Buy Zone"
        if (opp.distance_to_zone_pct is not None and opp.distance_to_zone_pct >= 0)
        else f"{abs(opp.distance_to_zone_pct):.1f}% below Buy Zone"
        if opp.distance_to_zone_pct is not None
        else "Near Buy Zone"
    )
    if sh_1 >= 1:
        return (
            f"🔔 Set Fidelity Price Alert at ${alert_p:,.2f} ({dist_txt}; {win_lbl} window)  ·  "
            f"On entry: Tranche 1 ~{sh_1:,} sh (${half_cash:,.0f}), Tranche 2 ~{sh_2:,} sh near ${low_p:,.2f}"
        )
    return f"🔔 Set Fidelity Price Alert at ${alert_p:,.2f} ({dist_txt}; {win_lbl} window)"


def _build_gameplan_line(
    opp: BuyOpportunityEvaluation,
    cash_amount: float,
    account_label: Optional[str],
) -> str:
    """Create a concise, copy-ready After-Hours Gameplan checklist entry."""
    acct_prefix = f"({account_label}) " if account_label else ""
    half_cash = cash_amount / 2.0 if cash_amount > 0 else 0.0
    if opp.group == OPP_GROUP_IN_ZONE:
        entry_1 = opp.live_price or 0.0
        sh_1 = int(math.floor(half_cash / entry_1)) if (half_cash > 0 and entry_1 > 0) else 0
        low_str = _fmt_currency(opp.buy_zone_low) if opp.buy_zone_low else "support"
        if sh_1 >= 1:
            return (
                f"{acct_prefix}Buy Tranche 1 (~{sh_1:,} sh / ${half_cash:,.0f}) in Buy Zone "
                f"after 10:00 AM; hold Tranche 2 near {low_str}"
            )
        return f"{acct_prefix}Scale into Buy Zone ({_fmt_currency(opp.buy_zone_low)}–{_fmt_currency(opp.buy_zone_high)}) in 2 tranches"

    alert_p = opp.alert_price or opp.buy_zone_high
    return f"{acct_prefix}Set Fidelity Price Alert at {_fmt_currency(alert_p)} (approaching Buy Zone)"


def _fmt_source_badge(source: str) -> str:
    """Return a clear, unmistakable badge label distinguishing Core, Momentum, and Watchlist."""
    if source == BUCKET_CORE:
        return "🏛️ Core Holding"
    if source == BUCKET_MOMENTUM:
        return "🚀 Momentum Holding"
    return "⭐ Watchlist"


def _render_opportunity_card(
    rank_idx: int,
    opp: BuyOpportunityEvaluation,
    quote: Optional[PriceQuote],
    quant_res: Optional[QuantRatingResult],
    pass1: Pass1QualityResult,
    pass2: Pass2TechnicalResult,
    guardrail: SecurityGuardrailResult,
    target_price: Optional[float],
    target_source_lbl: str,
    description: str,
    cash_amount: float,
) -> None:
    """Render a clean flat-HTML Deploy Capital opportunity card."""
    sym = opp.symbol
    score = opp.total_score
    score_cls = "opp-score-high" if score >= 75 else ("opp-score-mid" if score >= 55 else "opp-score-low")
    src_cls = "src-core" if opp.source == BUCKET_CORE else ("src-momentum" if opp.source == BUCKET_MOMENTUM else "")
    src_badge_txt = _fmt_source_badge(opp.source)
    card_prio_cls = "priority-opportunity" if opp.group == OPP_GROUP_IN_ZONE else "priority-on-track"

    price_str = format_price_cell(quote)
    ts_str = format_fetched_cell(quote)
    daily_html = ""
    if quote is not None and quote.is_available and quote.daily_change_pct is not None:
        d_cls = "action-card-delta-pos" if quote.daily_change_pct >= 0 else "action-card-delta-neg"
        daily_html = f'<span class="{d_cls}">{quote.daily_change_pct:+.2f}% today</span>'

    quant_cls, quant_txt = classify_quant_rating(quant_res)
    q_mod = (
        "pass-strong"
        if pass1.quality_grade == QUALITY_STRONG
        else ("pass-weak" if pass1.quality_grade == QUALITY_WEAK else "pass-neutral")
    )
    rs_mod = (
        "rs-out"
        if pass1.rs_label == "Outperforming"
        else ("rs-lag" if pass1.rs_label == "Lagging" else "rs-in")
    )
    rs_suffix = f" ({pass1.rs_20d_pct:+.1f}%)" if pass1.rs_20d_pct is not None else ""

    guard_html = ""
    if guardrail.is_flagged:
        b_cls = f"guard-t{guardrail.risk_tier}" if guardrail.risk_tier in (1, 2, 3) else "guard-t3"
        guard_html = " ".join(
            f'<span class="action-badge {b_cls}">{html.escape(b)}</span>'
            for b in guardrail.badges[:2]
        )

    buy_val = (
        f"${opp.buy_zone_low:,.2f} – ${opp.buy_zone_high:,.2f}"
        if (opp.buy_zone_low is not None and opp.buy_zone_high is not None)
        else (_fmt_currency(opp.custom_buy_target) if opp.custom_buy_target else "—")
    )
    buy_sub = (
        f"Custom Target: {_fmt_currency(opp.custom_buy_target)}"
        if opp.custom_buy_target
        else opp.buy_zone_label
    )
    floor_val = _fmt_currency(opp.structural_floor)
    tgt_val = _fmt_currency(target_price) if target_price is not None else "—"
    tgt_sub = (
        f"{opp.capped_upside_pct:+.1f}% vs live ({target_source_lbl})"
        if opp.capped_upside_pct is not None
        else "No Wall Street target"
    )

    tranche_banner_cls = "opp-tranche-banner" if opp.group == OPP_GROUP_IN_ZONE else "opp-tranche-banner near-zone"
    tranche_text = _build_tranche_text(opp, cash_amount)
    reasons_line = " · ".join(opp.score_reasons) if opp.score_reasons else opp.summary_note

    card_html = "".join(
        [
            f'<div class="action-card {card_prio_cls}">',
            '<div class="action-card-top">',
            '<div class="action-card-ident">',
            '<div class="action-card-title-row">',
            f'<span class="action-card-symbol">#{rank_idx} {html.escape(sym)}</span>',
            f'<span class="opp-score-pill {score_cls}">Score {score:.0f}/100 · Q {opp.quality_score:.0f}/60 · P {opp.price_score:.0f}/40</span>',
            f'<span class="opp-source-pill {src_cls}">{html.escape(src_badge_txt)}</span>',
            f'<span class="action-badge {quant_cls}">{html.escape(quant_txt)}</span>',
            f'<span class="action-badge {q_mod}">P1: {html.escape(pass1.quality_grade)}</span>',
            f'<span class="action-badge {rs_mod}">RS: {html.escape(pass1.rs_label)}{html.escape(rs_suffix)}</span>',
            f'<span class="action-badge posture">{html.escape(pass2.posture_badge)}</span>',
            guard_html,
            "</div>",
            f'<div class="action-card-desc">{html.escape(description)}</div>' if description else "",
            "</div>",
            '<div class="action-card-price-box">',
            f'<span class="action-card-price">{html.escape(price_str)}</span>',
            daily_html,
            f'<div class="action-card-ts">Fetched: {html.escape(ts_str)}</div>',
            "</div>",
            "</div>",
            f'<div class="{tranche_banner_cls}">{html.escape(tranche_text)}</div>',
            '<div class="zone-strip">',
            '<div class="zone-box zone-current">',
            '<span class="zone-box-label">Current Live Price</span>',
            f'<span class="zone-box-value">{html.escape(price_str)}</span>',
            f'<span class="zone-box-sub">{html.escape(reasons_line)}</span>',
            "</div>",
            '<div class="zone-box zone-buy">',
            f'<span class="zone-box-label">{"🟢 Buy Zone (Active)" if opp.group == OPP_GROUP_IN_ZONE else "🟡 Target Buy Zone"}</span>',
            f'<span class="zone-box-value">{html.escape(buy_val)}</span>',
            f'<span class="zone-box-sub">{html.escape(buy_sub)}</span>',
            "</div>",
            '<div class="zone-box zone-floor-awareness">',
            '<span class="zone-box-label">Structural Floor</span>',
            f'<span class="zone-box-value">{html.escape(floor_val)}</span>',
            f'<span class="zone-box-sub">{html.escape(opp.structural_floor_label)}</span>',
            "</div>",
            '<div class="zone-box">',
            '<span class="zone-box-label">Wall Street Target</span>',
            f'<span class="zone-box-value">{html.escape(tgt_val)}</span>',
            f'<span class="zone-box-sub">{html.escape(tgt_sub)}</span>',
            "</div>",
            "</div>",
            "</div>",
        ]
    )
    st.markdown(card_html, unsafe_allow_html=True)


load_css()
current_user = get_current_user()
render_sidebar(current_user)

hdr_col, ref_col, disc_col = st.columns([3.5, 1.0, 1.0])
with hdr_col:
    st.title("💰 Deploy Capital & Watchlist")
    st.caption(
        "Ranks **Current Holdings + Personal Watchlist** purely on **Stock Quality (60 pts) + Price/Entry (40 pts)** "
        "into two actionable groups: **In Buy Zone Now** and **Near Buy Zone** (greater of fixed % or 1.5×ATR). "
        f"Live prices expire after {DEFAULT_MAX_AGE_MINUTES} min; Quant Ratings expire after {QUANT_RATING_MAX_AGE_DAYS} days."
    )
with ref_col:
    st.write("")
    force_refresh_all = st.button(
        "🔄 Refresh Data",
        type="primary",
        use_container_width=True,
        key="deploy_refresh_btn",
    )
with disc_col:
    st.write("")
    st.page_link("pages/4_Discovery.py", label="🔍 Discovery", use_container_width=True)

if not current_user or not isinstance(current_user, dict) or not current_user.get("email"):
    st.error("Unable to identify the current user. Set DEV_USER_EMAIL in .streamlit/secrets.toml for local testing.")
    st.stop()

dc_flash = st.session_state.pop("deploy_capital_flash", None)
if dc_flash:
    st.success(escape_md_dollars(dc_flash))

session = SessionLocal()
try:
    current_user_id = current_user.get("id")
    if current_user_id is None:
        user_record = get_or_create_user_record(session, current_user["email"])
        current_user_id = user_record.id

    strategy_service = PortfolioStrategyService(session)
    market_service = MarketDataService(session)
    breadth_service = MarketBreadthService(session)
    quant_service = QuantRatingsService(session)
    fundamentals_service = FundamentalsService(session)
    guardrail_overrides = SecurityGuardrailService(session).get_override_map()

    # Subtle contextual Oscillator extreme banner (0 API calls; does not alter opportunity scores)
    breadth_snapshot = breadth_service.get_latest_snapshot()
    render_deploy_breadth_banner(breadth_snapshot)

    # 1. Load user's accounts + Cash (SPAXX) balances + held equity symbols
    acct_rows = session.execute(
        select(BrokerageAccounts)
        .where(BrokerageAccounts.user_id == current_user_id)
        .order_by(BrokerageAccounts.account_number)
    ).scalars().all()

    snap_rows = session.execute(
        select(
            BrokerageAccounts.id.label("account_id"),
            BrokerageAccounts.account_number,
            PortfolioSnapshots.symbol,
            PortfolioSnapshots.asset_type,
            PortfolioSnapshots.description,
            PortfolioSnapshots.total_quantity,
            PortfolioSnapshots.value,
        )
        .join(PortfolioSnapshots, BrokerageAccounts.id == PortfolioSnapshots.account_id)
        .where(
            BrokerageAccounts.user_id == current_user_id,
            PortfolioSnapshots.asset_type.in_([ASSET_EQUITY, ASSET_CASH]),
        )
    ).fetchall()

    cash_by_account: Dict[str, float] = {}
    held_descriptions: Dict[str, str] = {}
    held_symbols_set: set = set()
    for r in snap_rows:
        atype = (r.asset_type or ASSET_EQUITY).upper()
        if atype == ASSET_CASH:
            c_val = float(r.value) if r.value is not None else float(r.total_quantity or 0.0)
            cash_by_account[r.account_number] = cash_by_account.get(r.account_number, 0.0) + max(0.0, c_val)
        elif atype == ASSET_EQUITY:
            s_clean = (r.symbol or "").strip().upper()
            if s_clean:
                held_symbols_set.add(s_clean)
                if r.description and s_clean not in held_descriptions:
                    held_descriptions[s_clean] = str(r.description)

    # 2. Load Watchlist + Buckets + Convictions + Thesis Decisions
    watchlist_map = strategy_service.get_user_watchlist_map(current_user_id)
    user_categories = strategy_service.get_user_categories(current_user_id)
    user_convictions = strategy_service.get_all_user_convictions(current_user_id)
    user_thesis_decisions = strategy_service.get_all_user_thesis_decisions(current_user_id)

    # 3. Cash, Account, Filters & Quick Watchlist Add Controls
    with st.container(border=True):
        c_acct, c_cash, c_src, c_near = st.columns([1.8, 1.2, 1.5, 1.5])
        acct_options = ["Custom Amount"] + [
            f"{a.account_number} (${cash_by_account.get(a.account_number, 0.0):,.0f} cash)"
            for a in acct_rows
        ]
        acct_lookup = {
            f"{a.account_number} (${cash_by_account.get(a.account_number, 0.0):,.0f} cash)": (
                a.account_number,
                cash_by_account.get(a.account_number, 0.0),
            )
            for a in acct_rows
        }
        with c_acct:
            selected_acct_opt = st.selectbox(
                "Account / Cash Source",
                options=acct_options,
                index=0,
                key="deploy_account_select",
                help="Select a brokerage account to auto-fill your latest CSV Cash (SPAXX) balance, or choose Custom Amount.",
            )
        selected_acct_name: Optional[str] = None
        if selected_acct_opt in acct_lookup:
            selected_acct_name, acct_cash = acct_lookup[selected_acct_opt]
            default_cash = round(acct_cash, 2) if acct_cash > 0 else 5000.0
        else:
            default_cash = 5000.0

        with c_cash:
            cash_amount = st.number_input(
                "Cash to Deploy ($)",
                min_value=0.0,
                value=float(default_cash),
                step=500.0,
                format="%.0f",
                key=f"deploy_cash_input_{selected_acct_name or 'custom'}",
            )
        with c_src:
            source_filter = st.selectbox(
                "Candidates Scope",
                options=[
                    "All (Holdings + Watchlist)",
                    "🏛️ Core Holdings",
                    "🚀 Momentum Holdings",
                    "Current Holdings Only",
                    "⭐ Watchlist Only",
                ],
                index=0,
                key="deploy_source_filter",
            )
        with c_near:
            near_base_pct = st.slider(
                "Near Buy Zone Base % (min 1.5×ATR)",
                min_value=3.0,
                max_value=10.0,
                value=float(NEAR_BUY_ZONE_DEFAULT_PCT),
                step=0.5,
                format="%.1f%%",
                key="deploy_near_pct_slider",
                help="Volatile stocks automatically expand to 1.5×ATR (up to 15%) when ATR exceeds this percentage.",
            )

        g_c1, g_c2, g_c3 = st.columns([1.8, 1.8, 2.4])
        with g_c1:
            min_opp_score = st.slider(
                "Min Opportunity Score (Prune Weak Setups)",
                min_value=50,
                max_value=85,
                value=int(DEPLOY_DEFAULT_MIN_SCORE),
                step=5,
                key="deploy_min_score_slider",
                help="Opportunities below this score move to the collapsed 'Below Score Threshold' table at the bottom (no alert prompts).",
            )
        with g_c2:
            st.write("")
            enforce_quality_floor = st.checkbox(
                f"Require Quality ≥ {int(DEPLOY_DEFAULT_MIN_QUALITY)}/60 (avoid value traps)",
                value=True,
                key="deploy_quality_floor_chk",
                help="Prevents weak/lagging companies from slipping past the score cutoff purely because price dipped deep into support.",
            )
        with g_c3:
            st.write("")
            t_col1, t_col2, t_col3 = st.columns(3)
            with t_col1:
                include_tier3 = st.checkbox("Tier 3 (⚡/REIT)", value=True, key="deploy_inc_t3")
            with t_col2:
                include_tier2 = st.checkbox("Tier 2 (Caution)", value=False, key="deploy_inc_t2")
            with t_col3:
                include_tier1 = st.checkbox("Tier 1 (MLPs)", value=False, key="deploy_inc_t1")

    # Quick Add Ticker(s) to Watchlist Form
    with st.form("deploy_add_watchlist_form", clear_on_submit=True):
        w_c1, w_c2, w_c3 = st.columns([3.0, 1.5, 1.1])
        with w_c1:
            wl_input = st.text_input(
                "Add Ticker(s) to Watchlist",
                placeholder="Add ticker(s) to Watchlist (e.g., MSFT, AVGO, PLTR)...",
                label_visibility="collapsed",
            )
        with w_c2:
            wl_target = st.number_input(
                "Optional Custom Target ($)",
                min_value=0.0,
                value=0.0,
                step=5.0,
                format="%.2f",
                label_visibility="collapsed",
                help="Optional custom buy price (leave 0.00 to use automatic Pass 2 technical Buy Zones).",
            )
        with w_c3:
            if st.form_submit_button("⭐ Add to Watchlist", type="primary", use_container_width=True):
                raw_syms = [
                    s.strip().upper()
                    for s in (wl_input or "").replace(" ", ",").split(",")
                    if s.strip()
                ]
                if raw_syms:
                    tgt_val = float(wl_target) if wl_target and wl_target > 0 else None
                    for s_add in raw_syms:
                        strategy_service.add_to_watchlist(
                            current_user_id,
                            s_add,
                            custom_buy_target=tgt_val if len(raw_syms) == 1 else None,
                        )
                    st.session_state["deploy_capital_flash"] = (
                        f"⭐ Added **{', '.join(raw_syms)}** to your Watchlist."
                    )
                    st.rerun()
                else:
                    st.warning("Enter at least one ticker symbol.")

    # 4. Assemble candidate universe (Holdings + Watchlist, excluding dedicated TQQQ)
    candidate_sources: Dict[str, str] = {}
    for sym in sorted(held_symbols_set):
        if sym in DEDICATED_MANAGER_SYMBOLS:
            continue
        bkt = user_categories.get(sym, BUCKET_UNASSIGNED)
        if bkt == BUCKET_CORE:
            candidate_sources[sym] = BUCKET_CORE
        elif bkt == BUCKET_MOMENTUM:
            candidate_sources[sym] = BUCKET_MOMENTUM
        elif bkt == BUCKET_DO_NOT_TRADE:
            candidate_sources[sym] = BUCKET_DO_NOT_TRADE
        else:
            candidate_sources[sym] = BUCKET_CORE  # Unassigned holding defaults to Core Buy Zone view

    for sym in sorted(watchlist_map.keys()):
        if sym in DEDICATED_MANAGER_SYMBOLS:
            continue
        if sym not in candidate_sources:
            candidate_sources[sym] = "Watchlist"

    # Apply scope filter
    filtered_symbols: List[str] = []
    for sym, src in candidate_sources.items():
        is_held = sym in held_symbols_set
        is_wl = sym in watchlist_map
        if source_filter == "Current Holdings Only" and not is_held:
            continue
        if source_filter == "🏛️ Core Holdings" and not (is_held and src == BUCKET_CORE):
            continue
        if source_filter == "🚀 Momentum Holdings" and not (is_held and src == BUCKET_MOMENTUM):
            continue
        if source_filter == "⭐ Watchlist Only" and not is_wl:
            continue
        filtered_symbols.append(sym)

    if not filtered_symbols:
        st.info(
            "No holdings or Watchlist tickers found yet. Add tickers above, star ideas from **🔍 Discovery**, "
            "or upload your Fidelity portfolio on **📤 Uploads**."
        )
        st.stop()

    # 5. Batch-fetch live prices, Quant Ratings, cached fundamentals, market regime & 2y technicals
    quant_ratings = quant_service.get_ratings(filtered_symbols, broker_name="Fidelity")
    cached_fundamentals = fundamentals_service.get_fundamentals_batch(
        filtered_symbols,
        broker_name="Fidelity",
        auto_fetch_missing=False,
    )

    missing_fund_syms = [
        s for s in filtered_symbols
        if not (cached_fundamentals.get(s) and cached_fundamentals[s].is_available)
    ]

    needed_sector_etfs: List[str] = []
    for sym in filtered_symbols:
        f_s = cached_fundamentals.get(sym)
        q_s = quant_ratings.get(sym)
        etf = resolve_sector_etf(
            sector=f_s.sector if (f_s and f_s.is_available) else None,
            sector_industry=q_s.sector_industry if q_s else None,
        )
        if etf and etf not in needed_sector_etfs:
            needed_sector_etfs.append(etf)

    with st.spinner(f"⏳ Scoring {len(filtered_symbols)} holding & watchlist candidates..."):
        market_regime = _get_cached_market_regime(
            market_service,
            force_refresh=force_refresh_all,
            sector_etfs=needed_sector_etfs,
        )
        live_quotes = market_service.get_quotes(
            filtered_symbols,
            broker_name="Fidelity",
            force_refresh=force_refresh_all,
            auto_fetch_missing=True,
        )
        all_technicals = _get_cached_technicals(
            market_service,
            filtered_symbols,
            live_quotes,
            force_refresh=force_refresh_all,
        )

    # Optional enrichment trigger for missing Wall Street targets/sectors (rate-limited cap!)
    if missing_fund_syms:
        en_c1, en_c2 = st.columns([4.2, 1.5])
        with en_c1:
            st.caption(
                f"ℹ️ **{len(missing_fund_syms)}** candidate(s) don't have cached Wall Street targets/sectors yet "
                "(Scoring still runs using Quant Ratings, technicals, and RS)."
            )
        with en_c2:
            if st.button(
                f"✨ Enrich Missing ({min(len(missing_fund_syms), MAX_UNCACHED_BATCH)})",
                key="deploy_enrich_missing_btn",
                use_container_width=True,
                help=f"Rate-limited Yahoo Finance fundamentals pull (up to {MAX_UNCACHED_BATCH} tickers per click; cached 24h).",
            ):
                with st.spinner("Fetching Wall Street targets & sector data (rate-limited)..."):
                    fundamentals_service.get_fundamentals_batch(
                        missing_fund_syms[:MAX_UNCACHED_BATCH],
                        broker_name="Fidelity",
                        auto_fetch_missing=True,
                        max_uncached=MAX_UNCACHED_BATCH,
                    )
                st.session_state["deploy_capital_flash"] = (
                    f"✨ Enriched cached fundamentals for up to {min(len(missing_fund_syms), MAX_UNCACHED_BATCH)} symbol(s)."
                )
                st.rerun()

    # 6. Evaluate every candidate purely on Quality + Price/Entry
    in_zone_items: List[Dict[str, Any]] = []
    near_zone_items: List[Dict[str, Any]] = []
    extended_items: List[Dict[str, Any]] = []
    excluded_items: List[Dict[str, Any]] = []

    for sym in filtered_symbols:
        src = candidate_sources[sym]
        quote = live_quotes.get(sym)
        live_p = quote.price if (quote is not None and quote.is_available) else None
        q_res = quant_ratings.get(sym)
        f_snap = cached_fundamentals.get(sym)
        tech = all_technicals.get(sym)
        conv = user_convictions.get(sym)
        bkt = user_categories.get(sym, BUCKET_UNASSIGNED)
        eval_bkt = BUCKET_MOMENTUM if src == BUCKET_MOMENTUM else BUCKET_CORE

        desc = (
            (q_res.name if q_res and q_res.name else None)
            or held_descriptions.get(sym)
            or (f_snap.fundamentals.get("shortName") if (f_snap and f_snap.is_available and f_snap.fundamentals) else None)
            or ""
        )
        g_res = classify_security(
            symbol=sym,
            name=desc or None,
            asset_class=(q_res.asset_class if q_res else None),
            sector_industry=(q_res.sector_industry if q_res else None) or (f_snap.industry if f_snap else None),
            market_cap=(q_res.market_cap if q_res else None),
            summary_flags=(f_snap.summary_risk_flags if f_snap and f_snap.is_available else None),
            override=guardrail_overrides.get(sym),
        )

        # Apply user Tier 2 / Tier 3 visibility filters
        if g_res.risk_tier == 2 and not include_tier2:
            excluded_items.append({"symbol": sym, "source": src, "reason": "Tier 2 Caution hidden by filter"})
            continue
        if g_res.risk_tier == 3 and not include_tier3:
            excluded_items.append({"symbol": sym, "source": src, "reason": "Tier 3 Info hidden by filter"})
            continue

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
            bucket=eval_bkt,
        )

        thesis_rule_name: Optional[str] = None
        if bkt == BUCKET_CORE and sym in held_symbols_set:
            t_status, t_guardrail, t_decided_at = user_thesis_decisions.get(sym, (None, None, None))
            core_ev = evaluate_core_position(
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
            thesis_rule_name = core_ev.rule_name

        resolved_tgt = resolve_target_price(live_p, f_snap, q_res)
        opp = evaluate_buy_opportunity(
            symbol=sym,
            source="Watchlist" if (source_filter == "⭐ Watchlist Only" or src == "Watchlist") else src,
            live_price=live_p,
            technicals=tech,
            pass1=pass1,
            pass2=pass2,
            quant_rating_result=q_res,
            capped_upside_pct=resolved_tgt.live_upside_pct,
            custom_buy_target=watchlist_map.get(sym),
            near_zone_pct=float(near_base_pct),
            thesis_rule_name=thesis_rule_name,
            bucket=bkt if sym in held_symbols_set else None,
            risk_tier=g_res.risk_tier,
            exclude_tier1=not include_tier1,
        )

        record = {
            "symbol": sym,
            "opp": opp,
            "quote": quote,
            "quant": q_res,
            "pass1": pass1,
            "pass2": pass2,
            "guardrail": g_res,
            "target_price": resolved_tgt.target_price,
            "target_source_lbl": resolved_tgt.source_label,
            "description": desc,
            "is_watchlist": sym in watchlist_map,
        }
        if opp.group == OPP_GROUP_IN_ZONE:
            in_zone_items.append(record)
        elif opp.group == OPP_GROUP_NEAR_ZONE:
            near_zone_items.append(record)
        elif opp.group == OPP_GROUP_EXTENDED:
            extended_items.append(record)
        else:
            excluded_items.append({"symbol": sym, "source": opp.source, "reason": opp.exclude_reason or "Excluded"})

    # Rank raw Buy-Zone & Near-Buy-Zone lists, then prune weak setups below the score/quality gate
    in_zone_items.sort(key=lambda x: (-x["opp"].total_score, x["symbol"]))
    near_zone_items.sort(key=lambda x: (-x["opp"].total_score, x["opp"].distance_to_zone_pct or 99.0, x["symbol"]))
    extended_items.sort(key=lambda x: (-x["opp"].total_score, x["symbol"]))

    eff_min_quality: Optional[float] = float(DEPLOY_DEFAULT_MIN_QUALITY) if enforce_quality_floor else None
    qual_in_zone: List[Dict[str, Any]] = []
    qual_near_zone: List[Dict[str, Any]] = []
    below_threshold_items: List[Dict[str, Any]] = []

    for rec in in_zone_items:
        ok, why = passes_deploy_quality_gate(rec["opp"], min_score=float(min_opp_score), min_quality=eff_min_quality)
        if ok:
            qual_in_zone.append(rec)
        else:
            below_threshold_items.append({**rec, "group_label": "🟢 In Buy Zone", "filter_reason": why or "Below threshold"})

    for rec in near_zone_items:
        ok, why = passes_deploy_quality_gate(rec["opp"], min_score=float(min_opp_score), min_quality=eff_min_quality)
        if ok:
            qual_near_zone.append(rec)
        else:
            below_threshold_items.append({**rec, "group_label": "🟡 Near Buy Zone", "filter_reason": why or "Below threshold"})

    below_threshold_items.sort(key=lambda x: (-x["opp"].total_score, x["symbol"]))

    # 7. Summary Metrics Bar
    k1, k2, k3, k4 = st.columns(4)
    k1.metric("Cash to Deploy", f"${cash_amount:,.0f}")
    k2.metric(f"🟢 In Buy Zone (≥ {min_opp_score})", len(qual_in_zone))
    k3.metric(f"🟡 Near Buy Zone (≥ {min_opp_score})", len(qual_near_zone))
    k4.metric("📉 Below Score Threshold", len(below_threshold_items))

    # ==========================================================
    # Group 1: In Buy Zone Now (Actionable Today)
    # ==========================================================
    st.markdown("---")
    st.subheader(f"🟢 Group 1 — In Buy Zone Now ({len(qual_in_zone)})")
    st.caption(
        f"Eligible holdings and watchlist stocks currently inside their Pullback Buy Zone scoring **≥ {min_opp_score}/100**"
        + (f" (with **Quality ≥ {int(DEPLOY_DEFAULT_MIN_QUALITY)}/60**)" if enforce_quality_floor else "")
        + ", ranked by **Quality (60) + Price/Entry (40)**."
    )

    # Automatic "Patience Callout" when top Near-Buy-Zone leaders meaningfully outscore current In-Buy-Zone options
    if qual_near_zone:
        top_near_slice = qual_near_zone[:3]
        top_near_avg = sum(r["opp"].total_score for r in top_near_slice) / len(top_near_slice)
        top_near_syms = ", ".join(r["symbol"] for r in top_near_slice)
        best_raw_in = in_zone_items[0] if in_zone_items else None
        if not qual_in_zone:
            best_raw_txt = (
                f" (highest currently in Buy Zone is **{best_raw_in['symbol']}** at **{best_raw_in['opp'].total_score:.0f}/100**, below your **{min_opp_score}** cutoff)"
                if best_raw_in is not None
                else ""
            )
            st.info(
                escape_md_dollars(
                    f"💡 **Patience Pays Here:** No setups scoring **≥ {min_opp_score}** are inside their Buy Zone right now{best_raw_txt}, "
                    f"while your top Near-Buy-Zone leaders (**{top_near_syms}**) average **{top_near_avg:.0f}/100**. "
                    "Consider waiting for a pullback and setting Fidelity alerts on your top 2–3 Near-Buy-Zone leaders instead of forcing capital into lower-ranked entries today."
                )
            )
        elif (top_near_avg - qual_in_zone[0]["opp"].total_score) >= DEPLOY_PATIENCE_GAP_PTS:
            best_in = qual_in_zone[0]
            st.info(
                escape_md_dollars(
                    f"💡 **Higher-Ranked Setups Just Ahead:** Your top Near-Buy-Zone leaders (**{top_near_syms}**) average "
                    f"**{top_near_avg:.0f}/100** vs. **{best_in['symbol']}** (**{best_in['opp'].total_score:.0f}/100**) currently in the Buy Zone. "
                    "Consider keeping part of your cash dry and setting Fidelity alerts on those top Near-Buy-Zone pullbacks."
                )
            )

    if not qual_in_zone:
        if not qual_near_zone:
            st.info(
                f"No eligible holdings or Watchlist stocks meet your **≥ {min_opp_score}** cutoff inside the Buy Zone right now. "
                "Check **📉 Below Score Threshold** at the bottom or adjust the score slider above."
            )
    else:
        for idx, rec in enumerate(qual_in_zone, start=1):
            sym = rec["symbol"]
            opp = rec["opp"]
            _render_opportunity_card(
                rank_idx=idx,
                opp=opp,
                quote=rec["quote"],
                quant_res=rec["quant"],
                pass1=rec["pass1"],
                pass2=rec["pass2"],
                guardrail=rec["guardrail"],
                target_price=rec["target_price"],
                target_source_lbl=rec["target_source_lbl"],
                description=rec["description"],
                cash_amount=cash_amount,
            )
            b1, b2, b3, _bsp = st.columns([1.5, 1.0, 1.25, 2.25])
            with b1:
                if st.button("➕ Add to Gameplan", type="primary", key=f"dc_in_gp_{sym}", use_container_width=True):
                    gp_line = _build_gameplan_line(opp, cash_amount, selected_acct_name)
                    strategy_service.add_gameplan_item(current_user_id, gp_line, symbol=sym)
                    st.session_state["deploy_capital_flash"] = f"✅ Staged **{sym}** buy plan to your After-Hours Gameplan."
                    st.rerun()
            with b2:
                if st.button("🔎 Details", key=f"dc_in_det_{sym}", use_container_width=True):
                    st.session_state["selected_detail_symbol"] = sym
                    st.query_params["symbol"] = sym
                    st.switch_page("pages/6_Stock_Detail.py")
            with b3:
                if rec["is_watchlist"]:
                    if st.button("✕ Unwatch", key=f"dc_in_rm_{sym}", use_container_width=True):
                        strategy_service.remove_from_watchlist(current_user_id, sym)
                        st.session_state["deploy_capital_flash"] = f"Removed **{sym}** from Watchlist."
                        st.rerun()
            st.write("")

    # ==========================================================
    # Group 2: Near Buy Zone (Set Alert / Stage Next)
    # ==========================================================
    st.markdown("---")
    g2_hdr, g2_tog = st.columns([3.8, 1.4])
    with g2_hdr:
        st.subheader(f"🟡 Group 2 — Near Buy Zone ({len(qual_near_zone)})")
        st.caption(
            f"Stocks within **max({near_base_pct:.1f}%, 1.5×ATR)** of their Buy Zone scoring **≥ {min_opp_score}/100**. "
            "Tip: Focus Fidelity alerts on your **top 3–5 leaders** when you have cash ready to deploy."
        )
    show_all_near = True
    with g2_tog:
        if len(qual_near_zone) > 10:
            st.write("")
            show_all_near = st.checkbox(
                f"Show all {len(qual_near_zone)} (default: Top 10)",
                value=False,
                key="deploy_show_all_near",
            )

    visible_near_zone = qual_near_zone if show_all_near else qual_near_zone[:10]

    if not visible_near_zone:
        st.info(
            f"No candidates scoring **≥ {min_opp_score}** are currently near their Buy Zone. "
            "Lower the **Min Opportunity Score** slider, check **📉 Below Score Threshold** below, or add more Watchlist tickers."
        )
    else:
        for idx, rec in enumerate(visible_near_zone, start=1):
            sym = rec["symbol"]
            opp = rec["opp"]
            _render_opportunity_card(
                rank_idx=idx,
                opp=opp,
                quote=rec["quote"],
                quant_res=rec["quant"],
                pass1=rec["pass1"],
                pass2=rec["pass2"],
                guardrail=rec["guardrail"],
                target_price=rec["target_price"],
                target_source_lbl=rec["target_source_lbl"],
                description=rec["description"],
                cash_amount=cash_amount,
            )
            b1, b2, b3, _bsp = st.columns([1.5, 1.0, 1.25, 2.25])
            with b1:
                if st.button("➕ Add Alert to Gameplan", key=f"dc_near_gp_{sym}", use_container_width=True):
                    gp_line = _build_gameplan_line(opp, cash_amount, selected_acct_name)
                    strategy_service.add_gameplan_item(current_user_id, gp_line, symbol=sym)
                    st.session_state["deploy_capital_flash"] = f"✅ Staged **{sym}** Buy-Zone alert to your After-Hours Gameplan."
                    st.rerun()
            with b2:
                if st.button("🔎 Details", key=f"dc_near_det_{sym}", use_container_width=True):
                    st.session_state["selected_detail_symbol"] = sym
                    st.query_params["symbol"] = sym
                    st.switch_page("pages/6_Stock_Detail.py")
            with b3:
                if rec["is_watchlist"]:
                    if st.button("✕ Unwatch", key=f"dc_near_rm_{sym}", use_container_width=True):
                        strategy_service.remove_from_watchlist(current_user_id, sym)
                        st.session_state["deploy_capital_flash"] = f"Removed **{sym}** from Watchlist."
                        st.rerun()
            st.write("")

    # ==========================================================
    # Drawer 1: Filtered Buying Opportunities (Below Score / Quality Cutoff)
    # ==========================================================
    st.markdown("---")
    with st.expander(
        f"📉 Below Score / Quality Threshold ({len(below_threshold_items)}) — Visibility Only (No Alerts Recommended)",
        expanded=False,
    ):
        if not below_threshold_items:
            st.caption("No Buy-Zone or Near-Buy-Zone opportunities were filtered out by your current threshold.")
        else:
            st.caption(
                "These stocks are in or near their Buy Zone, but scored below your threshold "
                f"(**Score < {min_opp_score}**"
                + (f" or **Quality < {int(DEPLOY_DEFAULT_MIN_QUALITY)}/60**" if enforce_quality_floor else "")
                + "). Kept visible for awareness — **do not set broker buy alerts on these.**"
            )
            bt_rows = []
            for rec in below_threshold_items:
                o = rec["opp"]
                bz_str = (
                    f"${o.buy_zone_low:,.2f} – ${o.buy_zone_high:,.2f}"
                    if (o.buy_zone_low is not None and o.buy_zone_high is not None)
                    else "—"
                )
                bt_rows.append(
                    {
                        "Symbol": rec["symbol"],
                        "Group": rec["group_label"],
                        "Source": _fmt_source_badge(o.source),
                        "Score": round(o.total_score, 1),
                        "Quality (/60)": round(o.quality_score, 1),
                        "Price (/40)": round(o.price_score, 1),
                        "Live Price": o.live_price,
                        "Buy Zone": bz_str,
                        "Why Filtered": rec["filter_reason"],
                    }
                )
            st.dataframe(
                pd.DataFrame(bt_rows),
                use_container_width=True,
                hide_index=True,
                column_config={
                    "Score": st.column_config.NumberColumn("Score", format="%.1f"),
                    "Quality (/60)": st.column_config.NumberColumn("Quality (/60)", format="%.1f"),
                    "Price (/40)": st.column_config.NumberColumn("Price (/40)", format="%.1f"),
                    "Live Price": st.column_config.NumberColumn("Live Price", format="$%.2f"),
                },
            )
            bt_c1, bt_c2 = st.columns([2.2, 1.2])
            with bt_c1:
                bt_pick = st.selectbox(
                    "Inspect a filtered ticker",
                    options=[r["symbol"] for r in below_threshold_items],
                    key="deploy_bt_inspect_select",
                    label_visibility="collapsed",
                )
            with bt_c2:
                if st.button("🔎 Open Stock Detail", key="deploy_bt_inspect_btn", use_container_width=True):
                    st.session_state["selected_detail_symbol"] = bt_pick
                    st.query_params["symbol"] = bt_pick
                    st.switch_page("pages/6_Stock_Detail.py")

    # ==========================================================
    # Drawer 2: Extended & Watchlist Management + Excluded Reasons
    # ==========================================================
    st.markdown("---")
    with st.expander(
        f"📋 Extended / Waiting Candidates ({len(extended_items)}) & Excluded ({len(excluded_items)})",
        expanded=False,
    ):
        if extended_items:
            st.markdown("##### ⚪ Extended Above Buy Zone (Wait for Pullback)")
            ext_rows = []
            for rec in extended_items:
                o = rec["opp"]
                ext_rows.append(
                    {
                        "Symbol": rec["symbol"],
                        "Source": _fmt_source_badge(o.source),
                        "Score": round(o.total_score, 1),
                        "Live Price": o.live_price,
                        "Buy Zone High": o.buy_zone_high,
                        "% Above Zone": o.distance_to_zone_pct,
                        "Window %": o.effective_near_window_pct,
                        "Summary": o.summary_note,
                    }
                )
            st.dataframe(
                pd.DataFrame(ext_rows),
                use_container_width=True,
                hide_index=True,
                column_config={
                    "Score": st.column_config.NumberColumn("Score", format="%.1f"),
                    "Live Price": st.column_config.NumberColumn("Live Price", format="$%.2f"),
                    "Buy Zone High": st.column_config.NumberColumn("Buy Zone High", format="$%.2f"),
                    "% Above Zone": st.column_config.NumberColumn("% Above Zone", format="%.1f%%"),
                    "Window %": st.column_config.NumberColumn("ATR Window", format="%.1f%%"),
                },
            )

        if watchlist_map:
            st.markdown("##### ⭐ Manage Watchlist")
            wl_cols = st.columns(4)
            for i, (wsym, wtgt) in enumerate(sorted(watchlist_map.items())):
                with wl_cols[i % 4]:
                    tgt_tag = f" (tgt ${wtgt:,.2f})" if wtgt else ""
                    if st.button(
                        f"✕ {wsym}{tgt_tag}",
                        key=f"dc_manage_wl_rm_{wsym}",
                        use_container_width=True,
                        help=f"Remove {wsym} from your Watchlist",
                    ):
                        strategy_service.remove_from_watchlist(current_user_id, wsym)
                        st.session_state["deploy_capital_flash"] = f"Removed **{wsym}** from Watchlist."
                        st.rerun()

        if excluded_items:
            st.markdown("##### 🚫 Excluded Candidates (Guardrails / Thesis / Falling Knife)")
            st.dataframe(
                pd.DataFrame(
                    [
                        {"Symbol": e["symbol"], "Source": e["source"], "Reason": e["reason"]}
                        for e in excluded_items
                    ]
                ),
                use_container_width=True,
                hide_index=True,
            )

except Exception as exc:
    st.error(f"An error occurred loading Deploy Capital: {exc}")
finally:
    session.close()

st.markdown("---")
st.caption("Tactical Portfolio Engine v1.0.0")
