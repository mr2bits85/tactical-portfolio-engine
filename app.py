"""
Tactical Portfolio Engine - Morning Command Center (Home Dashboard)
Main entry point for the application.

Summarizes at a glance:
1. Top "Needs Attention" Action Strip (Action Center queue, TQQQ Tier/Gate, Cash & Top Buys, Data Health)
2. Market Regime & Live Anchors (SPY, QQQ, TQQQ + VIX + IWM Breadth)
3. Portfolio Health & Allocation Snapshot (Strategy Bucket Altair Chart + Account Summary + Health Tally)
4. Top 3 Deploy Capital Opportunities Preview (>= 70 score, Quality >= 35/60)
5. Sleek 1-Line Quick Jump to Stock Detail

Smart Caching:
- Shares `market_regime_cache_v1` and `portfolio_ohlcv_cache_v1` in `st.session_state` with
  Action Center, Portfolio, and Deploy Capital so warming once on Home makes navigation fast.
- Uses strictly cache-only `FundamentalsService` reads (0 extra Yahoo Finance `.info` calls).
- Strictly fail-closed on missing/stale live prices and expired Quant Ratings.
"""
from datetime import datetime, timezone
import html
import os
import sys
from typing import Any, Dict, List, Optional

import altair as alt
import pandas as pd
import streamlit as st
from sqlalchemy import select

# Add the project root to the path so we can import our modules
sys.path.append(os.path.dirname(os.path.abspath(__file__)))

from auth import get_current_user, get_or_create_user_record
from csv_parser import ASSET_CASH, ASSET_EQUITY, ASSET_OPTION
from database import SessionLocal
from fundamentals_service import FundamentalsService, resolve_target_price
from market_data_service import DEFAULT_MAX_AGE_MINUTES, EASTERN_TZ, MarketDataService, PriceQuote
from models import BrokerageAccounts, PortfolioSnapshots
from portfolio_strategy_service import (
    ACK_ACTIVE,
    BUCKET_CORE,
    BUCKET_DO_NOT_TRADE,
    BUCKET_MOMENTUM,
    BUCKET_UNASSIGNED,
    DEDICATED_MANAGER_SYMBOLS,
    DEPLOY_DEFAULT_MIN_QUALITY,
    DEPLOY_DEFAULT_MIN_SCORE,
    OPP_GROUP_IN_ZONE,
    OPP_GROUP_NEAR_ZONE,
    PRIORITY_ON_TRACK,
    PRIORITY_OPPORTUNITY,
    PRIORITY_SORT_ORDER,
    PRIORITY_URGENT,
    AccountPositionInput,
    MarketRegimeSnapshot,
    PortfolioStrategyService,
    StockTechnicals,
    compute_market_regime,
    compute_stock_technicals,
    evaluate_acknowledgement_state,
    evaluate_buy_opportunity,
    evaluate_core_position,
    evaluate_pass1_quality,
    evaluate_pass2_technicals,
    evaluate_pass3_account_execution,
    passes_deploy_quality_gate,
    resolve_sector_etf,
)
from data_processor import infer_tax_treatment
from quant_ratings_service import QUANT_RATING_MAX_AGE_DAYS, QuantRatingsService
from security_guardrails import (
    FLAG_LEVERAGED_ETF,
    SecurityGuardrailService,
    classify_security,
)
from tqqq_service import (
    GATE_BUY_ALLOWED,
    GATE_EXIT_NO_GATE,
    TIER_BEARISH,
    TIER_BULLISH,
    TqqqAnalysisResult,
    TqqqManagerService,
)
from ui_components import (
    format_et_timestamp,
    render_price_metric,
    render_sidebar,
)

# Page configuration
st.set_page_config(
    page_title="Tactical Portfolio Engine",
    page_icon="📊",
    layout="wide",
    initial_sidebar_state="expanded",
)

ANCHOR_SYMBOLS = ["SPY", "QQQ", "TQQQ"]


def load_css():
    css_path = os.path.join(os.path.dirname(__file__), "assets", "style.css")
    if os.path.exists(css_path):
        with open(css_path) as f:
            st.markdown(f"<style>{f.read()}</style>", unsafe_allow_html=True)


def _fmt_currency(value: Optional[float]) -> str:
    if value is None or pd.isna(value):
        return "—"
    return f"${float(value):,.2f}"


def _fmt_short_usd(value: Optional[float]) -> str:
    if value is None or pd.isna(value):
        return "—"
    v = float(value)
    if abs(v) >= 1_000_000:
        return f"${v / 1_000_000:,.2f}M"
    return f"${v:,.0f}"


def _fmt_tax_label(tax_treatment: Optional[str]) -> str:
    return {
        "ROTH": "ROTH (Tax-Free)",
        "TAX_DEFERRED": "IRA (Tax-Deferred)",
        "TAXABLE": "Taxable",
    }.get((tax_treatment or "").upper(), "Taxable")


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
    """Compute & share daily 2-year OHLCV technicals across Dashboard, Portfolio, Action Center & Deploy Capital."""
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


def _get_cached_tqqq_analysis(
    session: Any,
    force_refresh: bool,
) -> TqqqAnalysisResult:
    """Reuse TQQQ Manager analysis across dashboard reruns for the current trading day."""
    today_et = datetime.now(timezone.utc).astimezone(EASTERN_TZ).strftime("%Y-%m-%d")
    cache_key = "tqqq_dashboard_cache_v1"
    cached = st.session_state.get(cache_key)
    if cached is not None and not force_refresh and cached.get("date") == today_et:
        return cached["analysis"]
    analysis = TqqqManagerService(session).analyze(force_refresh=force_refresh)
    st.session_state[cache_key] = {"date": today_et, "analysis": analysis}
    return analysis


def _render_dash_card(label: str, value: str, sub: str, tone: str = "info") -> None:
    card_html = "".join(
        [
            f'<div class="dash-card tone-{html.escape(tone)}">',
            f'<div class="dash-card-label">{html.escape(label)}</div>',
            f'<div class="dash-card-value">{html.escape(value)}</div>',
            f'<div class="dash-card-sub">{html.escape(sub)}</div>',
            "</div>",
        ]
    )
    st.markdown(card_html, unsafe_allow_html=True)


def _aggregate_equities(equity_rows: List[Any]) -> Dict[str, Dict[str, Any]]:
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
                "account_positions": [],
            },
        )
        qty = float(r.total_quantity or 0.0)
        entry["total_quantity"] += qty
        if r.basis is not None:
            entry["total_basis"] += float(r.basis)
            entry["has_basis"] = True
        if not entry["description"] and r.description:
            entry["description"] = r.description
        tax_t = getattr(r, "tax_treatment", None) or infer_tax_treatment(r.account_number)
        entry["account_positions"].append(
            AccountPositionInput(
                account_id=int(r.account_id),
                account_number=str(r.account_number),
                tax_treatment=tax_t,
                quantity=qty,
                avg_cost=float(r.avg_cost) if r.avg_cost is not None else None,
                basis=float(r.basis) if r.basis is not None else None,
            )
        )
    return agg


load_css()
current_user = get_current_user()
render_sidebar(current_user)

# Top Title & Refresh Bar
hdr_c1, hdr_c2 = st.columns([4.2, 1.1])
with hdr_c1:
    st.title("🎯 Tactical Portfolio Engine")
    st.caption(
        "Morning Command Center — Portfolio Health, Market Regime, Cash Available, and Urgent Actions at a glance. "
        f"Live prices refresh every {DEFAULT_MAX_AGE_MINUTES} min; daily technicals are cached per session."
    )
with hdr_c2:
    st.write("")
    force_refresh_all = st.button(
        "🔄 Refresh Data",
        type="primary",
        use_container_width=True,
        key="dashboard_refresh_prices",
    )

session = SessionLocal()
try:
    market_service = MarketDataService(session)
    quant_service = QuantRatingsService(session)
    strategy_service = PortfolioStrategyService(session)
    fundamentals_service = FundamentalsService(session)
    guardrail_overrides = SecurityGuardrailService(session).get_override_map()

    current_user_id: Optional[int] = None
    if current_user and isinstance(current_user, dict) and current_user.get("email"):
        current_user_id = current_user.get("id")
        if current_user_id is None:
            current_user_id = get_or_create_user_record(session, current_user["email"]).id

    # 1. Load Accounts, Holdings (Equities, Options, Cash), Watchlist, Gameplan & Quant Freshness
    acct_rows = []
    snap_rows = []
    watchlist_map: Dict[str, Optional[float]] = {}
    active_gameplan_count = 0
    user_categories: Dict[str, str] = {}
    user_convictions: Dict[str, Any] = {}
    user_thesis_decisions: Dict[str, Any] = {}

    if current_user_id is not None:
        acct_rows = session.execute(
            select(BrokerageAccounts)
            .where(BrokerageAccounts.user_id == current_user_id)
            .order_by(BrokerageAccounts.account_number)
        ).scalars().all()
        snap_rows = session.execute(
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
                PortfolioSnapshots.value,
                PortfolioSnapshots.snapshot_at,
                PortfolioSnapshots.capture_date,
            )
            .join(PortfolioSnapshots, BrokerageAccounts.id == PortfolioSnapshots.account_id)
            .where(BrokerageAccounts.user_id == current_user_id)
            .order_by(BrokerageAccounts.account_number, PortfolioSnapshots.symbol)
        ).fetchall()
        watchlist_map = strategy_service.get_user_watchlist_map(current_user_id)
        active_gameplan_count = len(strategy_service.get_active_gameplan_items(current_user_id))
        user_categories = strategy_service.get_user_categories(current_user_id)
        user_convictions = strategy_service.get_all_user_convictions(current_user_id)
        user_thesis_decisions = strategy_service.get_all_user_thesis_decisions(current_user_id)

    quant_status = quant_service.get_ratings_status()

    equity_rows = [r for r in snap_rows if (r.asset_type or ASSET_EQUITY).upper() == ASSET_EQUITY]
    option_rows = [r for r in snap_rows if (r.asset_type or "").upper() == ASSET_OPTION]
    cash_rows = [r for r in snap_rows if (r.asset_type or "").upper() == ASSET_CASH]

    agg_equities = _aggregate_equities(equity_rows)
    held_equity_syms = sorted(agg_equities.keys())
    watchlist_only_syms = [s for s in sorted(watchlist_map.keys()) if s not in agg_equities and s not in DEDICATED_MANAGER_SYMBOLS]

    core_symbols: List[str] = []
    momentum_symbols: List[str] = []
    do_not_trade_symbols: List[str] = []
    unassigned_symbols: List[str] = []
    dedicated_symbols: List[str] = []

    for sym in held_equity_syms:
        if sym in DEDICATED_MANAGER_SYMBOLS:
            dedicated_symbols.append(sym)
            continue
        bkt = user_categories.get(sym, BUCKET_UNASSIGNED)
        if bkt == BUCKET_CORE:
            core_symbols.append(sym)
        elif bkt == BUCKET_MOMENTUM:
            momentum_symbols.append(sym)
        elif bkt == BUCKET_DO_NOT_TRADE:
            do_not_trade_symbols.append(sym)
        else:
            unassigned_symbols.append(sym)

    # Active analysis universe (anchors + holdings + watchlist, excluding Do Not Trade from OHLCV)
    ohclv_symbols = list(dict.fromkeys(core_symbols + momentum_symbols + unassigned_symbols + watchlist_only_syms))
    quote_symbols = list(dict.fromkeys(ANCHOR_SYMBOLS + held_equity_syms + watchlist_only_syms))

    # Cache-only reads from Postgres (0 extra Yahoo .info calls)
    quant_ratings = quant_service.get_ratings(ohclv_symbols, broker_name="Fidelity") if ohclv_symbols else {}
    cached_fundamentals = (
        fundamentals_service.get_fundamentals_batch(
            ohclv_symbols,
            broker_name="Fidelity",
            auto_fetch_missing=False,
        )
        if ohclv_symbols
        else {}
    )

    needed_sector_etfs: List[str] = []
    for sym in ohclv_symbols:
        f_s = cached_fundamentals.get(sym)
        q_s = quant_ratings.get(sym)
        etf = resolve_sector_etf(
            sector=f_s.sector if (f_s and f_s.is_available) else None,
            sector_industry=q_s.sector_industry if q_s else None,
        )
        if etf and etf not in needed_sector_etfs:
            needed_sector_etfs.append(etf)

    # Warm shared live quotes, daily Market Regime, TQQQ analysis & 2y OHLCV caches in one clean spinner
    with st.spinner("⏳ Loading portfolio health, market regime, TQQQ signal, and urgent actions..."):
        all_quotes = market_service.get_quotes(
            quote_symbols,
            broker_name="Fidelity",
            force_refresh=force_refresh_all,
            auto_fetch_missing=True,
        )
        market_regime = _get_cached_market_regime(
            market_service,
            force_refresh=force_refresh_all,
            sector_etfs=needed_sector_etfs,
        )
        tqqq_analysis = _get_cached_tqqq_analysis(session, force_refresh=force_refresh_all)
        all_technicals = (
            _get_cached_technicals(market_service, ohclv_symbols, all_quotes, force_refresh=force_refresh_all)
            if ohclv_symbols
            else {}
        )

    # 2. Compute Urgent Action Counts, Portfolio Health Tally & Top Deploy Capital Opportunities
    core_pending_count = 0
    core_thesis_rev_count = 0
    core_near_alert_count = 0
    mom_pending_count = 0
    health_counts = {"Urgent": 0, "Opportunity": 0, "On Track": 0, "Do Not Trade": len(do_not_trade_symbols)}
    top_deploy_opps: List[Dict[str, Any]] = []
    in_zone_qual_count = 0
    near_zone_qual_count = 0

    active_core_acks = (
        strategy_service.get_active_acknowledgements(current_user_id, BUCKET_CORE)
        if current_user_id is not None
        else {}
    )
    active_mom_acks = (
        strategy_service.get_active_account_acknowledgements(current_user_id, BUCKET_MOMENTUM)
        if current_user_id is not None
        else {}
    )

    # Evaluate Core holdings
    for sym in core_symbols:
        pos = agg_equities[sym]
        quote = all_quotes.get(sym)
        live_p = quote.price if (quote is not None and quote.is_available) else None
        q_res = quant_ratings.get(sym)
        f_snap = cached_fundamentals.get(sym)
        tech = all_technicals.get(sym)
        conv = user_convictions.get(sym)
        t_status, t_guardrail, t_decided_at = user_thesis_decisions.get(sym, (None, None, None))

        pass1 = evaluate_pass1_quality(sym, live_p, tech, q_res, market_regime, conv, fundamentals=f_snap)
        pass2 = evaluate_pass2_technicals(sym, live_p, tech, bucket=BUCKET_CORE)
        ev = evaluate_core_position(
            sym, live_p, tech, q_res,
            thesis_status=t_status, thesis_guardrail_price=t_guardrail, thesis_decided_at=t_decided_at,
            pass1=pass1, fundamentals=f_snap,
        )
        if ev.priority == PRIORITY_URGENT:
            health_counts["Urgent"] += 1
        elif ev.priority == PRIORITY_OPPORTUNITY:
            health_counts["Opportunity"] += 1
        else:
            health_counts["On Track"] += 1

        prox = getattr(ev, "alert_proximity", None)
        is_locked = ev.rule_name in ("CORE_THESIS_CONFIRMED", "CORE_THESIS_HOLD_ONLY")
        is_near_alert = bool(
            prox is not None
            and prox.alert_needed
            and ev.rule_name in ("CORE_HEALTHY_HOLD", "CORE_THESIS_CONFIRMED", "CORE_THESIS_HOLD_ONLY")
            and ((is_locked and ev.trigger_price is not None) or ev.zones.review_floor is not None)
        )
        can_mark_alert = bool(is_near_alert and (ev.priority == PRIORITY_ON_TRACK or is_locked))
        ack_trigger = (
            ev.trigger_price
            if (is_locked and ev.trigger_price is not None)
            else (ev.zones.review_floor if can_mark_alert else ev.trigger_price)
        )
        ack_rule = f"{ev.rule_name}_ALERT" if can_mark_alert else ev.rule_name
        ack_eval = evaluate_acknowledgement_state(active_core_acks.get(sym), ack_rule, ack_trigger)

        if ack_eval.status != ACK_ACTIVE and (
            ev.priority in (PRIORITY_URGENT, PRIORITY_OPPORTUNITY) or is_near_alert
        ):
            core_pending_count += 1
            if ev.rule_name == "CORE_THESIS_REVIEW":
                core_thesis_rev_count += 1
            elif can_mark_alert:
                core_near_alert_count += 1

        # Score for Deploy Capital preview
        g_res = classify_security(
            symbol=sym,
            name=(q_res.name if q_res and q_res.name else pos.get("description")),
            asset_class=(q_res.asset_class if q_res else None),
            sector_industry=(q_res.sector_industry if q_res else None) or (f_snap.industry if f_snap else None),
            market_cap=(q_res.market_cap if q_res else None),
            summary_flags=(f_snap.summary_risk_flags if f_snap and f_snap.is_available else None),
            override=guardrail_overrides.get(sym),
        )
        if g_res.risk_tier != 2:
            res_tgt = resolve_target_price(live_p, f_snap, q_res)
            opp = evaluate_buy_opportunity(
                symbol=sym, source=BUCKET_CORE, live_price=live_p, technicals=tech,
                pass1=pass1, pass2=pass2, quant_rating_result=q_res,
                capped_upside_pct=res_tgt.live_upside_pct,
                custom_buy_target=watchlist_map.get(sym),
                thesis_rule_name=ev.rule_name, bucket=BUCKET_CORE,
                risk_tier=g_res.risk_tier, exclude_tier1=True,
            )
            ok_gate, _ = passes_deploy_quality_gate(
                opp, min_score=DEPLOY_DEFAULT_MIN_SCORE, min_quality=DEPLOY_DEFAULT_MIN_QUALITY
            )
            if ok_gate and opp.group in (OPP_GROUP_IN_ZONE, OPP_GROUP_NEAR_ZONE):
                if opp.group == OPP_GROUP_IN_ZONE:
                    in_zone_qual_count += 1
                else:
                    near_zone_qual_count += 1
                top_deploy_opps.append({"symbol": sym, "opp": opp})

    # Evaluate Momentum holdings
    for sym in momentum_symbols:
        pos = agg_equities[sym]
        quote = all_quotes.get(sym)
        live_p = quote.price if (quote is not None and quote.is_available) else None
        q_res = quant_ratings.get(sym)
        f_snap = cached_fundamentals.get(sym)
        tech = all_technicals.get(sym)
        conv = user_convictions.get(sym)
        g_res = classify_security(
            symbol=sym,
            name=(q_res.name if q_res and q_res.name else pos.get("description")),
            asset_class=(q_res.asset_class if q_res else None),
            sector_industry=(q_res.sector_industry if q_res else None) or (f_snap.industry if f_snap else None),
            market_cap=(q_res.market_cap if q_res else None),
            summary_flags=(f_snap.summary_risk_flags if f_snap and f_snap.is_available else None),
            override=guardrail_overrides.get(sym),
        )
        is_lev = FLAG_LEVERAGED_ETF in g_res.flags
        pass1 = evaluate_pass1_quality(sym, live_p, tech, q_res, market_regime, conv, fundamentals=f_snap)
        pass2 = evaluate_pass2_technicals(sym, live_p, tech, bucket=BUCKET_MOMENTUM)

        worst_prio = PRIORITY_ON_TRACK
        for ap_in in pos["account_positions"]:
            ap = evaluate_pass3_account_execution(
                sym, BUCKET_MOMENTUM, live_p, ap_in, tech, pass1, pass2,
                quant_rating_result=q_res, market_regime=market_regime,
                is_leveraged=is_lev, fundamentals=f_snap,
            )
            if PRIORITY_SORT_ORDER.get(ap.priority, 9) < PRIORITY_SORT_ORDER.get(worst_prio, 9):
                worst_prio = ap.priority
            ack_row = active_mom_acks.get((sym, ap.account_id)) or active_mom_acks.get((sym, None))
            ack_eval = evaluate_acknowledgement_state(ack_row, ap.rule_name, ap.trigger_price)
            if ack_eval.status != ACK_ACTIVE:
                mom_pending_count += 1

        if worst_prio == PRIORITY_URGENT:
            health_counts["Urgent"] += 1
        elif worst_prio == PRIORITY_OPPORTUNITY:
            health_counts["Opportunity"] += 1
        else:
            health_counts["On Track"] += 1

        if g_res.risk_tier != 2:
            res_tgt = resolve_target_price(live_p, f_snap, q_res)
            opp = evaluate_buy_opportunity(
                symbol=sym, source=BUCKET_MOMENTUM, live_price=live_p, technicals=tech,
                pass1=pass1, pass2=pass2, quant_rating_result=q_res,
                capped_upside_pct=res_tgt.live_upside_pct,
                custom_buy_target=watchlist_map.get(sym),
                bucket=BUCKET_MOMENTUM, risk_tier=g_res.risk_tier, exclude_tier1=True,
            )
            ok_gate, _ = passes_deploy_quality_gate(
                opp, min_score=DEPLOY_DEFAULT_MIN_SCORE, min_quality=DEPLOY_DEFAULT_MIN_QUALITY
            )
            if ok_gate and opp.group in (OPP_GROUP_IN_ZONE, OPP_GROUP_NEAR_ZONE):
                if opp.group == OPP_GROUP_IN_ZONE:
                    in_zone_qual_count += 1
                else:
                    near_zone_qual_count += 1
                top_deploy_opps.append({"symbol": sym, "opp": opp})

    # Evaluate Watchlist-only tickers for Deploy Capital preview
    for sym in watchlist_only_syms:
        quote = all_quotes.get(sym)
        live_p = quote.price if (quote is not None and quote.is_available) else None
        q_res = quant_ratings.get(sym)
        f_snap = cached_fundamentals.get(sym)
        tech = all_technicals.get(sym)
        conv = user_convictions.get(sym)
        g_res = classify_security(
            symbol=sym,
            name=(q_res.name if q_res and q_res.name else None),
            asset_class=(q_res.asset_class if q_res else None),
            sector_industry=(q_res.sector_industry if q_res else None) or (f_snap.industry if f_snap else None),
            market_cap=(q_res.market_cap if q_res else None),
            summary_flags=(f_snap.summary_risk_flags if f_snap and f_snap.is_available else None),
            override=guardrail_overrides.get(sym),
        )
        if g_res.risk_tier == 2:
            continue
        pass1 = evaluate_pass1_quality(sym, live_p, tech, q_res, market_regime, conv, fundamentals=f_snap)
        pass2 = evaluate_pass2_technicals(sym, live_p, tech, bucket=BUCKET_CORE)
        res_tgt = resolve_target_price(live_p, f_snap, q_res)
        opp = evaluate_buy_opportunity(
            symbol=sym, source="Watchlist", live_price=live_p, technicals=tech,
            pass1=pass1, pass2=pass2, quant_rating_result=q_res,
            capped_upside_pct=res_tgt.live_upside_pct,
            custom_buy_target=watchlist_map.get(sym),
            risk_tier=g_res.risk_tier, exclude_tier1=True,
        )
        ok_gate, _ = passes_deploy_quality_gate(
            opp, min_score=DEPLOY_DEFAULT_MIN_SCORE, min_quality=DEPLOY_DEFAULT_MIN_QUALITY
        )
        if ok_gate and opp.group in (OPP_GROUP_IN_ZONE, OPP_GROUP_NEAR_ZONE):
            if opp.group == OPP_GROUP_IN_ZONE:
                in_zone_qual_count += 1
            else:
                near_zone_qual_count += 1
            top_deploy_opps.append({"symbol": sym, "opp": opp})

    top_deploy_opps.sort(
        key=lambda x: (
            0 if x["opp"].group == OPP_GROUP_IN_ZONE else 1,
            -x["opp"].total_score,
            x["symbol"],
        )
    )

    # 3. Compute Portfolio Valuation, Cash, Options & Per-Account Totals
    total_equities_mv = 0.0
    total_equities_basis = 0.0
    equities_with_basis_mv = 0.0
    missing_quote_equities = 0
    bucket_values: Dict[str, float] = {
        "Core": 0.0,
        "Momentum": 0.0,
        "TQQQ": 0.0,
        "Do Not Trade": 0.0,
        "Unassigned": 0.0,
        "Options": 0.0,
        "Cash": 0.0,
    }
    acct_stats: Dict[int, Dict[str, Any]] = {
        a.id: {
            "Account": a.account_number,
            "Tax Type": _fmt_tax_label(a.tax_treatment or infer_tax_treatment(a.account_number)),
            "Equities": 0.0,
            "Options": 0.0,
            "Cash": 0.0,
        }
        for a in acct_rows
    }

    for r in equity_rows:
        sym = (r.symbol or "").strip().upper()
        q = all_quotes.get(sym)
        if q is None or not q.is_available or q.price is None:
            missing_quote_equities += 1
            continue
        mv = float(r.total_quantity or 0.0) * float(q.price)
        total_equities_mv += mv
        if r.basis is not None:
            total_equities_basis += float(r.basis)
            equities_with_basis_mv += mv
        if r.account_id in acct_stats:
            acct_stats[r.account_id]["Equities"] += mv

        if sym in DEDICATED_MANAGER_SYMBOLS:
            bucket_values["TQQQ"] += mv
        else:
            bkt = user_categories.get(sym, BUCKET_UNASSIGNED)
            bucket_values[bkt if bkt in bucket_values else "Unassigned"] += mv

    total_options_val = 0.0
    for r in option_rows:
        v = float(r.value) if r.value is not None else 0.0
        total_options_val += v
        if r.account_id in acct_stats:
            acct_stats[r.account_id]["Options"] += v
    bucket_values["Options"] = max(0.0, total_options_val)

    total_cash_val = 0.0
    for r in cash_rows:
        v = float(r.value) if r.value is not None else float(r.total_quantity or 0.0)
        v = max(0.0, v)
        total_cash_val += v
        if r.account_id in acct_stats:
            acct_stats[r.account_id]["Cash"] += v
    bucket_values["Cash"] = total_cash_val

    total_portfolio_val = total_equities_mv + total_options_val + total_cash_val
    cash_pct = (total_cash_val / total_portfolio_val * 100.0) if total_portfolio_val > 0 else 0.0

    # Latest CSV snapshot timestamp
    snap_timestamps = [r.snapshot_at for r in snap_rows if r.snapshot_at is not None]
    latest_csv_ts = max(snap_timestamps) if snap_timestamps else None

    # ==========================================================
    # Section 1: Top "Needs Attention" Action Strip (4 Clickable Cards)
    # ==========================================================
    total_pending_actions = core_pending_count + mom_pending_count
    ac_tone = "urgent" if (core_thesis_rev_count > 0 or mom_pending_count > 0) else ("warn" if total_pending_actions > 0 else "good")
    ac_sub = (
        f"Core: {core_pending_count} ({core_thesis_rev_count} review, {core_near_alert_count} alert) · "
        f"Momentum: {mom_pending_count} · Gameplan: {active_gameplan_count}"
    )

    if tqqq_analysis.is_available and tqqq_analysis.signal is not None:
        sig = tqqq_analysis.signal
        tqqq_tone = "good" if sig.tier_name == TIER_BULLISH else ("urgent" if sig.tier_name == TIER_BEARISH else "warn")
        tqqq_val = f"{sig.target_exposure_pct}% Exposure"
        gate_short = (
            "✅ Buy Gate Open"
            if sig.buy_gate_status == GATE_BUY_ALLOWED
            else ("🔴 Exit / Cash" if sig.buy_gate_status == GATE_EXIT_NO_GATE else "⏸️ ADX Wait")
        )
        adx_txt = f"ADX {tqqq_analysis.adx_14:.1f}" if tqqq_analysis.adx_14 is not None else "ADX —"
        tqqq_sub = f"{sig.tier_name} ({sig.active_signals}/2 EMAs) · {gate_short} ({adx_txt})"
    else:
        tqqq_tone = "warn"
        tqqq_val = "Unavailable"
        tqqq_sub = "QQQ live price or history unavailable (fail-closed)."

    dc_total_qual = in_zone_qual_count + near_zone_qual_count
    dc_tone = "good" if in_zone_qual_count > 0 else ("info" if near_zone_qual_count > 0 else "info")
    dc_val = _fmt_short_usd(total_cash_val)
    dc_sub = (
        f"{in_zone_qual_count} In Buy Zone · {near_zone_qual_count} Near Buy Zone (≥ {int(DEPLOY_DEFAULT_MIN_SCORE)}) · "
        f"{len(watchlist_map)} Watchlist"
    )

    # Data Health card
    now_utc = datetime.now(timezone.utc)
    if quant_status.fresh_count > 0 and quant_status.latest_uploaded_at is not None:
        q_age_days = max(0.0, (now_utc - quant_status.latest_uploaded_at).total_seconds() / 86400.0)
        q_days_left = max(0.0, QUANT_RATING_MAX_AGE_DAYS - q_age_days)
        quant_health_txt = f"Quant: {q_days_left:.0f}d left"
        quant_ok = q_days_left >= 2.0
    else:
        quant_health_txt = "Quant: Expired/Missing"
        quant_ok = False

    csv_txt = (
        f"CSV: {format_et_timestamp(latest_csv_ts)[:12]}"
        if latest_csv_ts is not None
        else ("CSV: Loaded" if snap_rows else "CSV: Not uploaded")
    )
    unass_txt = f" · {len(unassigned_symbols)} unassigned" if unassigned_symbols else ""
    if not snap_rows or not quant_ok:
        dh_tone, dh_val = "warn", "Needs Refresh"
    elif unassigned_symbols:
        dh_tone, dh_val = "warn", f"{len(unassigned_symbols)} Unassigned"
    else:
        dh_tone, dh_val = "good", "All Healthy"
    dh_sub = f"{csv_txt} · {quant_health_txt}{unass_txt}"

    c1, c2, c3, c4 = st.columns(4)
    with c1:
        _render_dash_card("🎯 Action Center Queue", f"{total_pending_actions} Pending", ac_sub, tone=ac_tone)
        st.page_link("pages/0_Action_Center.py", label="Open Action Center →", use_container_width=True)
    with c2:
        _render_dash_card("📊 TQQQ Manager", tqqq_val, tqqq_sub, tone=tqqq_tone)
        st.page_link("pages/3_TQQQ_Manager.py", label="Open TQQQ Manager →", use_container_width=True)
    with c3:
        _render_dash_card("💰 Cash & Deploy Capital", dc_val, dc_sub, tone=dc_tone)
        st.page_link("pages/7_Deploy_Capital.py", label="Open Deploy Capital →", use_container_width=True)
    with c4:
        _render_dash_card("🩺 Data Freshness", dh_val, dh_sub, tone=dh_tone)
        if unassigned_symbols:
            st.page_link("pages/1_Portfolio.py", label="Assign Buckets →", use_container_width=True)
        else:
            st.page_link("pages/2_Uploads.py", label="Open Uploads →", use_container_width=True)

    # ==========================================================
    # Section 2: Market Regime & Live Anchors
    # ==========================================================
    st.markdown("---")
    st.subheader("🌐 Market Regime & Live Anchors")

    if market_regime.is_available:
        spy_20d = f"{market_regime.spy_ret_20d_pct:+.1f}% (20d)" if market_regime.spy_ret_20d_pct is not None else "—"
        vix_txt = f"{market_regime.vix_level:.1f}" if market_regime.vix_level is not None else "—"
        vix_5d = f" ({market_regime.vix_5d_change_pct:+.1f}% 5d)" if market_regime.vix_5d_change_pct is not None else ""
        iwm_20d = f"{market_regime.iwm_vs_spy_20d_pct:+.1f}% vs SPY (20d)" if market_regime.iwm_vs_spy_20d_pct is not None else "—"
        regime_html = "".join(
            [
                '<div class="regime-strip">',
                '<div class="regime-box">',
                '<span class="regime-label">SPY Trend</span>',
                f'<span class="regime-val">{html.escape(market_regime.spy_trend_label)}</span>',
                f'<span class="regime-sub">{html.escape(spy_20d)}</span>',
                "</div>",
                '<div class="regime-box">',
                '<span class="regime-label">VIX Volatility</span>',
                f'<span class="regime-val">{html.escape(vix_txt)}</span>',
                f'<span class="regime-sub">{html.escape(vix_5d.strip() or "CBOE Volatility Index")}</span>',
                "</div>",
                '<div class="regime-box">',
                '<span class="regime-label">Market Breadth (IWM vs SPY)</span>',
                f'<span class="regime-val">{html.escape(market_regime.breadth_label)}</span>',
                f'<span class="regime-sub">{html.escape(iwm_20d)}</span>',
                "</div>",
                "</div>",
            ]
        )
        st.markdown(regime_html, unsafe_allow_html=True)

    anchor_cols = st.columns(len(ANCHOR_SYMBOLS))
    for col, sym in zip(anchor_cols, ANCHOR_SYMBOLS):
        with col:
            render_price_metric(sym, all_quotes.get(sym))

    # ==========================================================
    # Section 3: Portfolio Health & Allocation Snapshot
    # ==========================================================
    st.markdown("---")
    st.subheader("📈 Portfolio Health & Allocation Snapshot")

    if not snap_rows:
        st.info(
            "No portfolio holdings uploaded yet. Upload your Fidelity CSV on **📤 Uploads** to see live "
            "portfolio valuation, strategy bucket allocation, and account health here."
        )
        st.page_link("pages/2_Uploads.py", label="Go to Uploads →", icon="📤")
    else:
        pl_amt = equities_with_basis_mv - total_equities_basis
        pl_pct = (pl_amt / total_equities_basis * 100.0) if total_equities_basis > 0 else None

        k1, k2, k3, k4 = st.columns(4)
        k1.metric("Total Portfolio Value*", _fmt_currency(total_portfolio_val))
        k2.metric(
            "Live Equities Value",
            _fmt_currency(total_equities_mv),
            delta=f"{pl_amt:+,.0f} ({pl_pct:+.1f}%)" if pl_pct is not None else None,
        )
        k3.metric("Cash Available (SPAXX)", _fmt_currency(total_cash_val), delta=f"{cash_pct:.1f}% of portfolio", delta_color="off")
        k4.metric("Options Value (at upload)", _fmt_currency(total_options_val) if option_rows else "$0.00")

        notes_bits = []
        if option_rows:
            notes_bits.append("*Total Portfolio Value includes Options priced at time of CSV upload (live options pricing coming later).")
        if missing_quote_equities > 0:
            notes_bits.append(f"⚠️ {missing_quote_equities} equity row(s) excluded from live totals due to missing Yahoo quote (fail-closed).")
        if notes_bits:
            st.caption(" ".join(notes_bits))

        alloc_col, acct_col = st.columns([1.25, 1.75])
        with alloc_col:
            st.markdown("##### Strategy Bucket Allocation")
            alloc_rows = [
                {
                    "Bucket": k,
                    "Value": round(v, 2),
                    "Pct": round((v / total_portfolio_val) * 100.0, 1) if total_portfolio_val > 0 else 0.0,
                }
                for k, v in bucket_values.items()
                if v > 0
            ]
            if alloc_rows:
                alloc_df = pd.DataFrame(alloc_rows).sort_values("Value", ascending=False)
                color_domain = ["Core", "Momentum", "TQQQ", "Do Not Trade", "Options", "Cash", "Unassigned"]
                color_range = ["#2563eb", "#f97316", "#7c3aed", "#64748b", "#ec4899", "#10b981", "#94a3b8"]
                bar_chart = (
                    alt.Chart(alloc_df)
                    .mark_bar(cornerRadiusEnd=4)
                    .encode(
                        x=alt.X("Pct:Q", title="% of Portfolio"),
                        y=alt.Y("Bucket:N", sort="-x", title=None),
                        color=alt.Color("Bucket:N", scale=alt.Scale(domain=color_domain, range=color_range), legend=None),
                        tooltip=[
                            alt.Tooltip("Bucket:N", title="Bucket"),
                            alt.Tooltip("Value:Q", title="Value", format="$,.2f"),
                            alt.Tooltip("Pct:Q", title="Allocation %", format=".1f"),
                        ],
                    )
                    .properties(height=210)
                )
                st.altair_chart(bar_chart, use_container_width=True)
            else:
                st.caption("No live valuation available to chart.")

        with acct_col:
            st.markdown("##### Accounts & Holding Health")
            acct_table = []
            for st_row in acct_stats.values():
                tot = st_row["Equities"] + st_row["Options"] + st_row["Cash"]
                acct_table.append(
                    {
                        "Account": st_row["Account"],
                        "Tax Type": st_row["Tax Type"],
                        "Equities": round(st_row["Equities"], 2),
                        "Cash (SPAXX)": round(st_row["Cash"], 2),
                        "Total Value": round(tot, 2),
                    }
                )
            if acct_table:
                st.dataframe(
                    pd.DataFrame(acct_table),
                    use_container_width=True,
                    hide_index=True,
                    column_config={
                        "Equities": st.column_config.NumberColumn("Equities", format="$%.2f"),
                        "Cash (SPAXX)": st.column_config.NumberColumn("Cash (SPAXX)", format="$%.2f"),
                        "Total Value": st.column_config.NumberColumn("Total Value", format="$%.2f"),
                    },
                )

            h1, h2, h3, h4 = st.columns(4)
            h1.metric("🔴 Urgent", health_counts["Urgent"])
            h2.metric("🟢 Opportunity", health_counts["Opportunity"])
            h3.metric("✅ On Track", health_counts["On Track"])
            h4.metric("🔒 Do Not Trade", health_counts["Do Not Trade"])

    # ==========================================================
    # Section 4: Top 3 Deploy Capital Opportunities Preview
    # ==========================================================
    st.markdown("---")
    op_hdr, op_link = st.columns([3.8, 1.4])
    with op_hdr:
        st.subheader("💰 Top Deploy Capital Opportunities")
        st.caption(
            f"Highest-scoring (≥ {int(DEPLOY_DEFAULT_MIN_SCORE)}/100, Quality ≥ {int(DEPLOY_DEFAULT_MIN_QUALITY)}/60) "
            "Buy-Zone and Near-Buy-Zone setups across your Holdings + Watchlist."
        )
    with op_link:
        st.write("")
        st.page_link("pages/7_Deploy_Capital.py", label="View Full Deploy Capital →", use_container_width=True)

    if not top_deploy_opps:
        st.info(
            f"No Holdings or Watchlist tickers currently score ≥ {int(DEPLOY_DEFAULT_MIN_SCORE)}/100 inside or near their Buy Zone. "
            "Open **💰 Deploy Capital** to adjust filters or add new Watchlist ideas from **🔍 Discovery**."
        )
    else:
        for rec in top_deploy_opps[:3]:
            o = rec["opp"]
            sym = rec["symbol"]
            is_in = o.group == OPP_GROUP_IN_ZONE
            row_cls = "" if is_in else "near"
            grp_lbl = "🟢 In Buy Zone Now" if is_in else "🟡 Near Buy Zone"
            src_cls = "src-core" if o.source == BUCKET_CORE else ("src-momentum" if o.source == BUCKET_MOMENTUM else "")
            src_lbl = (
                "🏛️ Core Holding"
                if o.source == BUCKET_CORE
                else ("🚀 Momentum Holding" if o.source == BUCKET_MOMENTUM else "⭐ Watchlist")
            )
            score_cls = "opp-score-high" if o.total_score >= 75 else "opp-score-mid"
            price_txt = _fmt_currency(o.live_price)

            row_html = "".join(
                [
                    f'<div class="dash-top-opp-row {row_cls}">',
                    '<div style="display:flex;align-items:center;gap:0.45rem;flex-wrap:wrap;">',
                    f'<strong>{html.escape(sym)}</strong>',
                    f'<span class="opp-score-pill {score_cls}">Score {o.total_score:.0f}/100</span>',
                    f'<span class="opp-source-pill {src_cls}">{html.escape(src_lbl)}</span>',
                    f'<span class="acct-tax-pill">{html.escape(grp_lbl)}</span>',
                    f'<span style="font-size:0.84rem;color:#334155;">{html.escape(o.summary_note)}</span>',
                    "</div>",
                    f'<div style="font-weight:700;color:#0f172a;font-variant-numeric:tabular-nums;">{html.escape(price_txt)}</div>',
                    "</div>",
                ]
            )
            st.markdown(row_html, unsafe_allow_html=True)

    # ==========================================================
    # Section 5: Sleek 1-Line Quick Jump to Stock Detail
    # ==========================================================
    st.markdown("---")
    with st.form("dashboard_quick_jump_form", clear_on_submit=False):
        j1, j2 = st.columns([4.2, 1.3])
        with j1:
            jump_sym = st.text_input(
                "🔎 Quick Jump to Stock Detail",
                placeholder="Quick Jump to Stock Detail (e.g., AMD, MU, AVGO, BRK/B)...",
                label_visibility="collapsed",
            )
        with j2:
            if st.form_submit_button("🔎 Open Stock Detail →", use_container_width=True):
                cleaned = (jump_sym or "").strip().upper()
                if cleaned:
                    st.session_state["selected_detail_symbol"] = cleaned
                    st.query_params["symbol"] = cleaned
                    st.switch_page("pages/6_Stock_Detail.py")
                else:
                    st.warning("Enter a ticker symbol first.")

except Exception as exc:
    st.error(f"Error loading dashboard: {exc}")
finally:
    session.close()

st.markdown("---")
st.caption("Tactical Portfolio Engine v1.0.0")
