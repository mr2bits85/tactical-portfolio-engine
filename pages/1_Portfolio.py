"""
Tactical Portfolio Engine - Portfolio Holdings & Strategy Center (Phase 4 Complete)
4-Tab Architecture:
1. All Holdings: Auto-hiding card-based Unassigned Bucket Inbox (Symbol + Name + Core/Momentum selector)
   and full account-level holdings table.
2. Core (Action Cards): Long-leash compounders with pastel Quant badges, Buy/Trim/Review Zones,
   CSV Earnings Date, Health Score placeholder, and persistent Reviewed/Hide tracking.
3. Momentum (Action Cards): Shorter-leash active holdings with ATR-floored scaled trailing stops,
   present-tense downside plans, pastel Quant badges, and persistent "Order placed at broker" checkboxes
   that automatically resurface when rules/triggers shift.
4. Options: Dedicated Options holdings with upload-time valuation disclaimer.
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
from csv_parser import ASSET_CASH, ASSET_EQUITY, ASSET_OPTION
from database import SessionLocal
from fundamentals_service import FundamentalsService
from market_data_service import (
    DEFAULT_MAX_AGE_MINUTES,
    EASTERN_TZ,
    MarketDataService,
    PriceQuote,
)
from models import BrokerageAccounts, PortfolioSnapshots
from portfolio_strategy_service import (
    ACK_ACTIVE,
    ACK_NEEDS_UPDATE,
    ASSIGNABLE_BUCKETS,
    BUCKET_CORE,
    BUCKET_DO_NOT_TRADE,
    BUCKET_MOMENTUM,
    BUCKET_UNASSIGNED,
    CONVICTION_LABELS,
    DEDICATED_MANAGER_SYMBOLS,
    DEFAULT_REVIEW_SNOOZE_DAYS,
    POSTURE_RECOVERY,
    PRIORITY_ON_TRACK,
    PRIORITY_OPPORTUNITY,
    PRIORITY_SORT_ORDER,
    PRIORITY_URGENT,
    QUALITY_STRONG,
    QUALITY_WEAK,
    THESIS_EXIT_PLAN,
    THESIS_HOLD_ONLY,
    THESIS_INTACT,
    AccountExecutionPlan,
    AccountPositionInput,
    AckEvaluation,
    CoreEvaluation,
    MarketRegimeSnapshot,
    MomentumEvaluation,
    Pass1QualityResult,
    Pass2TechnicalResult,
    PortfolioStrategyService,
    StockTechnicals,
    UserConvictionResult,
    classify_quant_rating,
    compute_market_regime,
    compute_stock_technicals,
    evaluate_acknowledgement_state,
    evaluate_core_position,
    evaluate_momentum_position,
    evaluate_pass1_quality,
    evaluate_pass2_technicals,
    evaluate_pass3_account_execution,
    resolve_sector_etf,
)
from quant_ratings_service import (
    QUANT_RATING_MAX_AGE_DAYS,
    QuantRatingResult,
    QuantRatingsService,
)
from security_guardrails import (
    FLAG_BDC,
    FLAG_LEVERAGED_ETF,
    FLAG_REIT,
    SecurityGuardrailResult,
    SecurityGuardrailService,
    classify_security,
)
from ui_components import (
    escape_md_dollars,
    format_et_timestamp,
    format_fetched_cell,
    format_market_value_cell,
    format_price_cell,
    format_quant_rating_cell,
    render_sidebar,
)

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


def _aggregate_equity_positions(equity_rows: List[Any]) -> Dict[str, Dict[str, Any]]:
    """
    Aggregate multi-account equity holdings per symbol while preserving individual
    account slices (`AccountPositionInput`) for Pass 3 per-account execution.
    """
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
                "earnings_date": None,
                "div_ex_date": None,
            },
        )
        if not entry["description"] and r.description:
            entry["description"] = r.description
        qty_val = float(r.total_quantity) if r.total_quantity is not None else 0.0
        basis_val = float(r.basis) if r.basis is not None else None
        entry["total_quantity"] += qty_val
        if basis_val is not None:
            entry["total_basis"] += basis_val
            entry["has_basis"] = True
        if r.account_number and r.account_number not in entry["accounts"]:
            entry["accounts"].append(r.account_number)
        if not entry["earnings_date"] and getattr(r, "earnings_date", None):
            entry["earnings_date"] = r.earnings_date
        if not entry["div_ex_date"] and getattr(r, "div_ex_date", None):
            entry["div_ex_date"] = r.div_ex_date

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
    """
    Fetch lightweight macro benchmarks (SPY, IWM, ^VIX) plus needed SPDR Sector ETFs
    once per Eastern day in session state for the Market Regime strip and Relative Strength.
    """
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

    benchmarks = ["SPY", "IWM", "^VIX"] + [e for e in requested_etfs if e not in ("SPY", "IWM", "^VIX")]
    batch_res = market_service.get_historical_data_batch(
        benchmarks,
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


def _render_market_regime_strip(regime: MarketRegimeSnapshot) -> None:
    """Render the compact Market Regime Context Strip (SPY, ^VIX, IWM vs. SPY)."""
    if not regime.is_available:
        st.caption("ℹ️ Market Regime Context (`SPY`, `IWM`, `^VIX`) temporarily unavailable.")
        return

    spy_val = _fmt_currency(regime.spy_price)
    spy_1d = f"{regime.spy_ret_1d_pct:+.2f}% 1d" if regime.spy_ret_1d_pct is not None else "—"
    spy_20d = f"{regime.spy_ret_20d_pct:+.1f}% 20d" if regime.spy_ret_20d_pct is not None else "—"

    vix_val = f"{regime.vix_level:.2f}" if regime.vix_level is not None else "—"
    vix_5d = (
        f"5d change: {regime.vix_5d_change_pct:+.1f}%"
        if regime.vix_5d_change_pct is not None
        else "5d change: —"
    )
    vix_tag = ""
    if regime.vix_level is not None:
        if regime.vix_level >= 25.0:
            vix_tag = " · 🔴 Elevated"
        elif regime.vix_level >= 18.0:
            vix_tag = " · 🟡 Watchful"
        else:
            vix_tag = " · 🟢 Calm"

    iwm_20d = (
        f"IWM vs SPY 20d: {regime.iwm_vs_spy_20d_pct:+.1f}%"
        if regime.iwm_vs_spy_20d_pct is not None
        else "IWM vs SPY: —"
    )
    ts_txt = format_et_timestamp(regime.fetched_at) if regime.fetched_at else "—"

    strip_html = "".join(
        [
            '<div class="regime-strip">',
            '<div class="regime-item">',
            '<span class="regime-label">Market Regime · SPY</span>',
            f'<span class="regime-value">{html.escape(regime.spy_trend_label)}</span>',
            f'<span class="regime-sub">SPY {html.escape(spy_val)} ({html.escape(spy_1d)} · {html.escape(spy_20d)})</span>',
            "</div>",
            '<div class="regime-item">',
            '<span class="regime-label">Volatility · ^VIX</span>',
            f'<span class="regime-value">{html.escape(vix_val)}{html.escape(vix_tag)}</span>',
            f'<span class="regime-sub">{html.escape(vix_5d)}</span>',
            "</div>",
            '<div class="regime-item">',
            '<span class="regime-label">Breadth · IWM vs. SPY</span>',
            f'<span class="regime-value">{html.escape(regime.breadth_label)}</span>',
            f'<span class="regime-sub">{html.escape(iwm_20d)} · Updated {html.escape(ts_txt)}</span>',
            "</div>",
            "</div>",
        ]
    )
    st.markdown(strip_html, unsafe_allow_html=True)


def _format_tax_label(tax_treatment: Optional[str]) -> str:
    mapping = {
        "ROTH": "Roth",
        "TAX_DEFERRED": "Tax-Deferred",
        "TAXABLE": "Taxable",
    }
    return mapping.get((tax_treatment or "").upper(), "Account")


def _build_pass_badges_html(pass1: Pass1QualityResult, pass2: Pass2TechnicalResult) -> str:
    """Build flat HTML badges for Pass 1 Quality (w/ Composite Score), RS vs SPY & Sector ETF, Pass 2 Posture, and Conviction."""
    if pass1.quality_grade == QUALITY_STRONG:
        q_cls = "pass-strong"
    elif pass1.quality_grade == QUALITY_WEAK:
        q_cls = "pass-weak"
    else:
        q_cls = "pass-neutral"

    score_suffix = f" ({pass1.composite_score:.1f}/5)" if pass1.composite_score is not None else ""
    badges: List[str] = [
        f'<span class="action-badge {q_cls}">P1: {html.escape(pass1.quality_badge)}{html.escape(score_suffix)}</span>'
    ]

    if pass1.rs_label == "Outperforming":
        rs_cls = "rs-out"
    elif pass1.rs_label == "Lagging":
        rs_cls = "rs-lag"
    else:
        rs_cls = "rs-in"

    if pass1.rs_20d_pct is not None:
        rs_txt = f"RS vs SPY: {pass1.rs_20d_pct:+.1f}% ({pass1.rs_label})"
        badges.append(f'<span class="action-badge {rs_cls}">{html.escape(rs_txt)}</span>')

    if pass1.sector_etf and pass1.rs_sector_20d_pct is not None:
        sec_cls = (
            "rs-out"
            if pass1.rs_sector_label == "Outperforming"
            else ("rs-lag" if pass1.rs_sector_label == "Lagging" else "rs-in")
        )
        sec_txt = f"vs {pass1.sector_etf}: {pass1.rs_sector_20d_pct:+.1f}%"
        badges.append(f'<span class="action-badge {sec_cls}">{html.escape(sec_txt)}</span>')

    posture_cls = "posture-recovery" if pass2.posture == POSTURE_RECOVERY else "posture"
    badges.append(f'<span class="action-badge {posture_cls}">P2: {html.escape(pass2.posture_badge)}</span>')

    if pass1.conviction.is_available and pass1.conviction.score is not None:
        badges.append(
            f'<span class="action-badge quant">Conviction: {pass1.conviction.score}/5</span>'
        )
    elif pass1.conviction.is_expired:
        badges.append('<span class="action-badge changed">Conviction Expired</span>')

    return "".join(badges)


def _get_cached_technicals(
    market_service: MarketDataService,
    symbols: List[str],
    live_quotes: Dict[str, PriceQuote],
    force_refresh: bool,
) -> Dict[str, StockTechnicals]:
    """
    Fetch 2-year daily OHLCV in one batch for any uncached symbols in this session
    (keyed by Eastern date), computing StockTechnicals. Re-fetches all on Refresh.
    """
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
        with st.spinner(f"Loading 2-year daily indicators for {len(missing)} symbol(s)..."):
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


def _compute_pl_display(
    qty: float,
    total_basis: Optional[float],
    quote: Optional[PriceQuote],
) -> str:
    if (
        quote is not None
        and quote.is_available
        and quote.price is not None
        and total_basis is not None
    ):
        mv_num = qty * quote.price
        pl_num = mv_num - total_basis
        pl_pct = (pl_num / total_basis) * 100.0 if total_basis != 0 else 0.0
        return f"${pl_num:+,.2f} ({pl_pct:+.1f}%)"
    return "Unavailable"


def _build_guardrail_badges_html(
    guardrail: Optional[SecurityGuardrailResult],
    acct_plans: Optional[List[AccountExecutionPlan]] = None,
) -> str:
    """Render compact Tier 1 / 2 / 3 guardrail pills (+ Taxable-account note for REIT/BDC)."""
    if guardrail is None or not guardrail.is_flagged:
        return ""
    cls_map = {1: "guardrail-t1", 2: "guardrail-t2", 3: "guardrail-t3"}
    g_cls = cls_map.get(guardrail.risk_tier or 3, "guardrail-t3")
    has_taxable = any(
        (ap.tax_treatment or "").upper() == "TAXABLE"
        for ap in (acct_plans or [])
    )
    parts: List[str] = []
    for d in guardrail.flag_details()[:2]:
        badge_txt = str(d["badge"])
        if d["code"] in (FLAG_REIT, FLAG_BDC) and has_taxable:
            badge_txt = f"{badge_txt} · In Taxable!"
        parts.append(f'<span class="action-badge {g_cls}">{html.escape(badge_txt)}</span>')
    return "".join(parts)


def _build_missing_data_badge_html(
    quant_res: Optional[QuantRatingResult],
    fund_snap: Optional[Any],
) -> str:
    """Return an explicit amber warning pill whenever a holding is missing fresh Quant or WS/Sector cache."""
    missing: List[str] = []
    if fund_snap is None or not getattr(fund_snap, "is_available", False) or getattr(fund_snap, "is_stale", False):
        missing.append("WS/Sector Cache")
    if quant_res is None or not quant_res.is_available:
        missing.append("Quant")
    if not missing:
        return ""
    return f'<span class="action-badge changed">⚠️ Partial Data: No {html.escape(" / ".join(missing))}</span>'


def _render_dismissible_conviction_review(
    symbol: str,
    pass1: Pass1QualityResult,
    key_prefix: str = "card",
) -> None:
    """Render the soft, dismissible Conviction Review Suggested banner (conv 1–2 + High Quality)."""
    note = getattr(pass1, "conviction_review_note", None)
    if not note:
        return
    dismissed_set = st.session_state.setdefault("dismissed_conv_review_notes", set())
    note_sig = (symbol, pass1.conviction.score)
    if note_sig in dismissed_set:
        return
    cr_c1, cr_c2 = st.columns([5.3, 0.85])
    with cr_c1:
        st.info(note)
    with cr_c2:
        if st.button("✕ Dismiss", key=f"{key_prefix}_dismiss_conv_{symbol}", use_container_width=True):
            dismissed_set.add(note_sig)
            st.rerun()


def _render_core_action_card(
    pos: Dict[str, Any],
    quote: Optional[PriceQuote],
    quant_res: Optional[QuantRatingResult],
    tech: Optional[StockTechnicals],
    evaluation: CoreEvaluation,
    ack_eval: AckEvaluation,
    pass1: Pass1QualityResult,
    pass2: Pass2TechnicalResult,
    acct_plans: List[AccountExecutionPlan],
    guardrail: Optional[SecurityGuardrailResult] = None,
    fund_snap: Optional[Any] = None,
) -> None:
    """Render a flat-HTML, non-truncating 3-Pass Core Stock Action Card styled via assets/style.css."""
    sym = pos["symbol"]
    desc = pos.get("description") or ""
    qty = pos["total_quantity"]
    avg_cost = pos.get("avg_cost")
    total_basis = pos["total_basis"] if pos.get("has_basis") else None
    accounts_list = pos.get("accounts") or []
    accounts_str = (
        f"Account: {accounts_list[0]}"
        if len(accounts_list) == 1
        else f"Accounts ({len(accounts_list)}): {', '.join(accounts_list)}"
    )
    earnings_str = pos.get("earnings_date") or "—"

    top_plan = acct_plans[0] if acct_plans else None
    eff_priority = top_plan.priority if top_plan else evaluation.priority
    eff_badge = top_plan.status_badge if top_plan else evaluation.status_badge
    eff_plan_text = top_plan.position_plan if top_plan else evaluation.position_plan

    if evaluation.rule_name == "CORE_THESIS_CONFIRMED":
        card_cls = "priority-opportunity" if eff_priority == PRIORITY_OPPORTUNITY else "priority-on-track"
        badge_cls = "thesis-confirmed"
    elif evaluation.rule_name == "CORE_THESIS_HOLD_ONLY":
        card_cls, badge_cls = "priority-on-track", "thesis-hold"
    elif evaluation.rule_name == "CORE_THESIS_EXIT_PLAN":
        card_cls, badge_cls = "priority-urgent", "thesis-exit"
    elif eff_priority == PRIORITY_URGENT:
        card_cls, badge_cls = "priority-urgent", "urgent"
    elif eff_priority == PRIORITY_OPPORTUNITY:
        card_cls, badge_cls = "priority-opportunity", "opportunity"
    else:
        card_cls, badge_cls = "priority-on-track", "on-track"

    price_str = format_price_cell(quote)
    ts_str = format_fetched_cell(quote)
    daily_html = ""
    if quote is not None and quote.is_available and quote.daily_change_pct is not None:
        d_cls = "action-card-delta-pos" if quote.daily_change_pct >= 0 else "action-card-delta-neg"
        daily_html = f'<span class="{d_cls}">{quote.daily_change_pct:+.2f}% today</span>'

    mv_str = format_market_value_cell(qty, quote)
    pl_str = _compute_pl_display(qty, total_basis, quote)

    quant_cls, quant_badge_text = classify_quant_rating(quant_res)
    leash_badge_html = (
        f'<span class="action-badge leash">📏 {html.escape(evaluation.leash_label)}</span>'
        if getattr(evaluation, "leash_label", None)
        else ""
    )
    pass_badges_html = (
        _build_pass_badges_html(pass1, pass2)
        + leash_badge_html
        + _build_guardrail_badges_html(guardrail, acct_plans)
        + _build_missing_data_badge_html(quant_res, fund_snap)
    )

    changed_badge_html = ""
    change_banner_html = ""
    if ack_eval.status == ACK_NEEDS_UPDATE:
        changed_badge_html = '<span class="action-badge changed">🔔 Review Due / Changed</span>'
        if ack_eval.reason:
            change_banner_html = (
                f'<div class="action-change-banner">🔔 <strong>Resurfaced:</strong> '
                f'{html.escape(ack_eval.reason)}</div>'
            )
    elif (
        evaluation.thesis_decision is not None
        and evaluation.thesis_decision.is_retriggered
        and evaluation.thesis_decision.retrigger_reason
    ):
        changed_badge_html = '<span class="action-badge changed">🔔 Guardrail / Re-Check Triggered</span>'
        change_banner_html = (
            f'<div class="action-change-banner">🔔 <strong>Thesis Re-Check:</strong> '
            f'{html.escape(evaluation.thesis_decision.retrigger_reason)}</div>'
        )

    divergence_html = ""
    if pass1.divergence_warning:
        divergence_html = f'<div class="divergence-banner">{html.escape(pass1.divergence_warning)}</div>'

    trend_str = tech.trend_label if (tech and tech.is_available) else "Indicators Unavailable"
    sma50_str = _fmt_currency(tech.sma_50) if (tech and tech.is_available) else "—"
    sma200_str = _fmt_currency(tech.sma_200) if (tech and tech.is_available) else "—"
    rsi_str = f"{tech.rsi_14:.1f}" if (tech and tech.is_available and tech.rsi_14 is not None) else "—"
    adx_str = f"{tech.adx_14:.1f}" if (tech and tech.is_available and tech.adx_14 is not None) else "—"

    zones = evaluation.zones
    prox = getattr(evaluation, "alert_proximity", None)
    active_guardrail = (
        evaluation.trigger_price
        if evaluation.rule_name in ("CORE_THESIS_CONFIRMED", "CORE_THESIS_HOLD_ONLY", "CORE_THESIS_EXIT_PLAN")
        and evaluation.trigger_price is not None
        else zones.review_floor
    )
    floor_val = _fmt_currency(active_guardrail) if active_guardrail is not None else "—"
    floor_box_cls = "zone-box zone-floor"
    if evaluation.rule_name == "CORE_THESIS_CONFIRMED":
        floor_box_label = "🔔 Set Fidelity Alert (Guardrail)"
        c_txt = f"{prox.cushion_pct:.1f}% below live · " if (prox and prox.cushion_pct is not None) else ""
        floor_sub = f"{c_txt}Confirmed ({zones.review_floor_label})"
    elif evaluation.rule_name == "CORE_THESIS_HOLD_ONLY":
        floor_box_label = "🔔 Set Fidelity Alert (Hold Floor)"
        c_txt = f"{prox.cushion_pct:.1f}% below live · " if (prox and prox.cushion_pct is not None) else ""
        floor_sub = f"{c_txt}Hold & Watch ({zones.review_floor_label})"
    elif evaluation.rule_name == "CORE_THESIS_EXIT_PLAN":
        floor_box_label = "Exit Protective Stop"
        floor_sub = "Tighter Exit Guardrail"
    elif prox is not None and prox.alert_needed and prox.cushion_pct is not None:
        floor_box_label = "🔔 Set Fidelity Alert (Near Floor)"
        floor_sub = f"{prox.cushion_pct:.1f}% below live · {zones.review_floor_label}"
    elif prox is not None and not prox.alert_needed and prox.cushion_pct is not None:
        floor_box_cls = "zone-box zone-floor-awareness"
        floor_box_label = "Reference Floor (Awareness)"
        floor_sub = f"{prox.cushion_pct:.1f}% cushion · no alert needed"
    else:
        floor_box_label = "Guardrail Floor"
        floor_sub = zones.review_floor_label

    if zones.buy_zone_low is not None and zones.buy_zone_high is not None:
        buy_val = f"${zones.buy_zone_low:,.2f} – ${zones.buy_zone_high:,.2f}"
    else:
        buy_val = "—"

    if evaluation.rule_name == "CORE_IN_BUY_ZONE":
        buy_box_label = "🟢 Buy Zone (Active Entry)"
    elif zones.confirm_add_price is not None:
        buy_box_label = "⬇️ Pullback Add (Ref.)"
    else:
        buy_box_label = "Buy Zone (Ref. · 2 Tranches)"

    fourth_box_cls = "zone-box"
    if evaluation.rule_name == "CORE_THESIS_EXIT_PLAN" and pass2.bounce_target_price is not None:
        fourth_label = "✂️ Bounce Trim Target"
        fourth_val = _fmt_currency(pass2.bounce_target_price)
        fourth_sub = pass2.bounce_target_label
    elif evaluation.rule_name == "CORE_THESIS_HOLD_ONLY":
        reclaim_p = None
        reclaim_sub = "Awaiting trend heal"
        live_p_ref = quote.price if (quote is not None and quote.is_available) else None
        if tech and tech.is_available and live_p_ref is not None:
            if tech.sma_200 is not None and tech.sma_200 > live_p_ref:
                reclaim_p, reclaim_sub = tech.sma_200, "Reclaim 200-Day SMA"
            elif tech.sma_50 is not None and tech.sma_50 > live_p_ref:
                reclaim_p, reclaim_sub = tech.sma_50, "Reclaim 50-Day SMA"
            elif zones.trim_zone_start is not None:
                reclaim_p, reclaim_sub = zones.trim_zone_start, zones.trim_zone_label
        fourth_label = "⏸️ Trend Reclaim Watch"
        fourth_val = _fmt_currency(reclaim_p) if reclaim_p is not None else "—"
        fourth_sub = reclaim_sub
    elif zones.confirm_add_price is not None and evaluation.rule_name != "CORE_OVEREXTENDED_TRIM":
        fourth_box_cls = "zone-box zone-confirm"
        fourth_label = "⬆️ Confirmation Add"
        fourth_val = _fmt_currency(zones.confirm_add_price)
        fourth_sub = zones.confirm_add_label
    elif eff_priority == PRIORITY_URGENT and pass2.bounce_target_price is not None:
        fourth_label = "Bounce Trim Target"
        fourth_val = _fmt_currency(pass2.bounce_target_price)
        fourth_sub = pass2.bounce_target_label
    else:
        fourth_label = "Optional Trim Zone"
        fourth_val = _fmt_currency(zones.trim_zone_start) if zones.trim_zone_start is not None else "—"
        fourth_sub = zones.trim_zone_label

    # Multi-account summary strip inside Core card when held in 2+ accounts
    multi_acct_html = ""
    if len(acct_plans) > 1:
        acct_rows_html: List[str] = []
        for ap in acct_plans:
            ap_gain = f"{ap.gain_pct:+.1f}%" if ap.gain_pct is not None else "—"
            tax_lbl = _format_tax_label(ap.tax_treatment)
            acct_rows_html.append(
                "".join(
                    [
                        '<div class="acct-exec-row">',
                        '<div class="acct-exec-top">',
                        f'<strong>{html.escape(ap.account_number)}</strong>',
                        f'<span class="acct-tax-pill">{html.escape(tax_lbl)}</span>',
                        f'<span>Shares: <strong>{html.escape(_fmt_qty(ap.quantity))}</strong></span>',
                        f'<span>Avg Cost: <strong>{html.escape(_fmt_currency(ap.avg_cost))}</strong></span>',
                        f'<span>P/L: <strong>{html.escape(ap_gain)}</strong></span>',
                        "</div>",
                        "</div>",
                    ]
                )
            )
        multi_acct_html = "".join(acct_rows_html)

    is_exit_plan = evaluation.rule_name == "CORE_THESIS_EXIT_PLAN"
    is_hold_only = evaluation.rule_name == "CORE_THESIS_HOLD_ONLY"
    hide_buy_zone_box = is_exit_plan or is_hold_only
    zone_strip_cls = "zone-strip zone-strip-3" if hide_buy_zone_box else "zone-strip"
    pullback_zone_html = (
        ""
        if hide_buy_zone_box
        else "".join(
            [
                '<div class="zone-box zone-buy">',
                f'<span class="zone-box-label">{html.escape(buy_box_label)}</span>',
                f'<span class="zone-box-value">{html.escape(buy_val)}</span>',
                f'<span class="zone-box-sub">{html.escape(zones.buy_zone_label)}</span>',
                "</div>",
            ]
        )
    )
    plan_grid_cls = "action-plan-grid plan-single" if is_exit_plan else "action-plan-grid"
    plan_title = "✂️ Exit / Trim Plan" if is_exit_plan else "🛡️ Existing Shares Plan"
    add_note_html = (
        ""
        if is_exit_plan
        else "".join(
            [
                '<div class="action-plan-box">',
                '<div class="action-plan-title">➕ Adding Capital Plan</div>',
                f"<div>{html.escape(evaluation.forward_add_note)}</div>",
                "</div>",
            ]
        )
    )

    card_html = "".join(
        [
            f'<div class="action-card {card_cls}">',
            '<div class="action-card-top">',
            '<div class="action-card-ident">',
            '<div class="action-card-title-row">',
            f'<span class="action-card-symbol">{html.escape(sym)}</span>',
            f'<span class="action-badge {badge_cls}">{html.escape(eff_badge)}</span>',
            f'<span class="action-badge {quant_cls}">{html.escape(quant_badge_text)}</span>',
            pass_badges_html,
            changed_badge_html,
            "</div>",
            f'<div class="action-card-desc">{html.escape(desc)}</div>' if desc else "",
            "</div>",
            '<div class="action-card-price-box">',
            f'<span class="action-card-price">{html.escape(price_str)}</span>',
            daily_html,
            f'<div class="action-card-ts">Fetched: {html.escape(ts_str)}</div>',
            "</div>",
            "</div>",
            change_banner_html,
            divergence_html,
            '<div class="action-meta-strip">',
            f'<span class="action-meta-item">Total Shares: <strong>{html.escape(_fmt_qty(qty))}</strong></span>',
            f'<span class="action-meta-item">Wtd Avg Cost: <strong>{html.escape(_fmt_currency(avg_cost))}</strong></span>',
            f'<span class="action-meta-item">Mkt Value: <strong>{html.escape(mv_str)}</strong></span>',
            f'<span class="action-meta-item">Total P/L: <strong>{html.escape(pl_str)}</strong></span>',
            f'<span class="action-meta-item action-meta-muted">{html.escape(accounts_str)}</span>',
            "</div>",
            multi_acct_html,
            '<div class="action-meta-strip">',
            f'<span class="action-meta-item">Trend: <strong>{html.escape(trend_str)}</strong></span>',
            f'<span class="action-meta-item">50 SMA: <strong>{html.escape(sma50_str)}</strong></span>',
            f'<span class="action-meta-item">200 SMA: <strong>{html.escape(sma200_str)}</strong></span>',
            f'<span class="action-meta-item">RSI(14): <strong>{html.escape(rsi_str)}</strong></span>',
            f'<span class="action-meta-item">ADX(14): <strong>{html.escape(adx_str)}</strong></span>',
            f'<span class="action-meta-item">Earnings: <strong>{html.escape(str(earnings_str))}</strong></span>',
            "</div>",
            f'<div class="{zone_strip_cls}">',
            '<div class="zone-box zone-current">',
            '<span class="zone-box-label">Current Live Price</span>',
            f'<span class="zone-box-value">{html.escape(price_str)}</span>',
            f'<span class="zone-box-sub">{html.escape(trend_str)}</span>',
            "</div>",
            f'<div class="{floor_box_cls}">',
            f'<span class="zone-box-label">{html.escape(floor_box_label)}</span>',
            f'<span class="zone-box-value">{html.escape(floor_val)}</span>',
            f'<span class="zone-box-sub">{html.escape(floor_sub)}</span>',
            "</div>",
            pullback_zone_html,
            f'<div class="{fourth_box_cls}">',
            f'<span class="zone-box-label">{html.escape(fourth_label)}</span>',
            f'<span class="zone-box-value">{html.escape(fourth_val)}</span>',
            f'<span class="zone-box-sub">{html.escape(fourth_sub)}</span>',
            "</div>",
            "</div>",
            f'<div class="{plan_grid_cls}">',
            '<div class="action-plan-box">',
            f'<div class="action-plan-title">{html.escape(plan_title)}</div>',
            f"<div>{html.escape(eff_plan_text)}</div>",
            "</div>",
            add_note_html,
            "</div>",
            "</div>",
        ]
    )
    st.markdown(card_html, unsafe_allow_html=True)


def _render_momentum_action_card(
    pos: Dict[str, Any],
    quote: Optional[PriceQuote],
    quant_res: Optional[QuantRatingResult],
    tech: Optional[StockTechnicals],
    evaluation: MomentumEvaluation,
    pass1: Pass1QualityResult,
    pass2: Pass2TechnicalResult,
    acct_plans: List[AccountExecutionPlan],
    acct_acks: Dict[int, AckEvaluation],
    card_priority: str,
    guardrail: Optional[SecurityGuardrailResult] = None,
    fund_snap: Optional[Any] = None,
) -> None:
    """Render a flat-HTML, non-truncating 3-Pass Momentum Action Card styled via assets/style.css."""
    sym = pos["symbol"]
    desc = pos.get("description") or ""
    qty = pos["total_quantity"]
    avg_cost = pos.get("avg_cost")
    total_basis = pos["total_basis"] if pos.get("has_basis") else None
    accounts_list = pos.get("accounts") or []
    is_multi_acct = len(acct_plans) > 1
    accounts_str = (
        f"Account: {accounts_list[0]}"
        if len(accounts_list) == 1
        else f"Accounts ({len(accounts_list)}): {', '.join(accounts_list)}"
    )
    earnings_str = pos.get("earnings_date") or "—"

    primary_plan = min(
        acct_plans,
        key=lambda ap: PRIORITY_SORT_ORDER.get(ap.priority, 9),
    ) if acct_plans else None
    eff_badge = primary_plan.status_badge if primary_plan else evaluation.status_badge
    eff_plan_text = primary_plan.position_plan if primary_plan else evaluation.position_plan

    if card_priority == PRIORITY_URGENT:
        card_cls, badge_cls = "priority-urgent", "urgent"
    elif card_priority == PRIORITY_OPPORTUNITY:
        card_cls, badge_cls = "priority-opportunity", "opportunity"
    else:
        card_cls, badge_cls = "priority-on-track", "on-track"

    price_str = format_price_cell(quote)
    ts_str = format_fetched_cell(quote)
    daily_html = ""
    if quote is not None and quote.is_available and quote.daily_change_pct is not None:
        d_cls = "action-card-delta-pos" if quote.daily_change_pct >= 0 else "action-card-delta-neg"
        daily_html = f'<span class="{d_cls}">{quote.daily_change_pct:+.2f}% today</span>'

    mv_str = format_market_value_cell(qty, quote)
    pl_str = _compute_pl_display(qty, total_basis, quote)

    quant_cls, quant_badge_text = classify_quant_rating(quant_res)
    leash_badge_html = (
        f'<span class="action-badge leash">📏 {html.escape(evaluation.leash_label)}</span>'
        if getattr(evaluation, "leash_label", None)
        else ""
    )
    pass_badges_html = (
        _build_pass_badges_html(pass1, pass2)
        + leash_badge_html
        + _build_guardrail_badges_html(guardrail, acct_plans)
        + _build_missing_data_badge_html(quant_res, fund_snap)
    )

    needs_update_reasons = [
        f"{ap.account_number}: {acct_acks[ap.account_id].reason}"
        for ap in acct_plans
        if ap.account_id in acct_acks
        and acct_acks[ap.account_id].status == ACK_NEEDS_UPDATE
        and acct_acks[ap.account_id].reason
    ]
    any_needs_update = any(a.status == ACK_NEEDS_UPDATE for a in acct_acks.values())
    changed_badge_html = ""
    change_banner_html = ""
    if any_needs_update:
        changed_badge_html = '<span class="action-badge changed">🔔 Order Needs Update</span>'
        if needs_update_reasons:
            change_banner_html = (
                f'<div class="action-change-banner">🔔 <strong>Order Needs Update:</strong> '
                f'{html.escape(" | ".join(needs_update_reasons))}</div>'
            )

    divergence_html = ""
    if pass1.divergence_warning:
        divergence_html = f'<div class="divergence-banner">{html.escape(pass1.divergence_warning)}</div>'

    order_banner_cls = "urgent-order" if card_priority == PRIORITY_URGENT else ""
    if is_multi_acct:
        confirmed_cnt = sum(1 for a in acct_acks.values() if a.status == ACK_ACTIVE)
        order_banner_html = (
            f'<div class="order-callout-banner {order_banner_cls}">'
            f'<strong>📋 Multi-Account Execution ({confirmed_cnt}/{len(acct_plans)} accounts confirmed):</strong> '
            "Review each account's tailored broker order and confirm individually below.</div>"
        )
    else:
        ord_type = primary_plan.order_type if primary_plan else evaluation.order_type
        ord_summary = primary_plan.recommended_order_summary if primary_plan else evaluation.recommended_order_summary
        order_banner_html = (
            f'<div class="order-callout-banner {order_banner_cls}">'
            f'<strong>📋 Recommended Broker Order ({html.escape(ord_type)}):</strong> '
            f'{html.escape(ord_summary)}</div>'
        )

    trend_str = tech.trend_label if (tech and tech.is_available) else "Indicators Unavailable"
    ema20_str = _fmt_currency(tech.ema_20) if (tech and tech.is_available) else "—"
    sma50_str = _fmt_currency(tech.sma_50) if (tech and tech.is_available) else "—"
    rsi_str = f"{tech.rsi_14:.1f}" if (tech and tech.is_available and tech.rsi_14 is not None) else "—"
    adx_str = f"{tech.adx_14:.1f}" if (tech and tech.is_available and tech.adx_14 is not None) else "—"
    atr_str = _fmt_currency(tech.atr_14) if (tech and tech.is_available and tech.atr_14 is not None) else "—"

    macd_str = "—"
    if tech and tech.is_available and tech.macd_line is not None and tech.macd_signal is not None:
        macd_str = "Bullish" if tech.macd_line >= tech.macd_signal else "Bearish"

    zones = evaluation.zones
    eff_stop = (primary_plan.trigger_price if primary_plan and primary_plan.trigger_price is not None else zones.stop_price)
    stop_val = _fmt_currency(eff_stop) if eff_stop is not None else "—"
    if zones.buy_zone_low is not None and zones.buy_zone_high is not None:
        buy_val = f"${zones.buy_zone_low:,.2f} – ${zones.buy_zone_high:,.2f}"
    else:
        buy_val = "—"

    if (
        primary_plan is not None
        and primary_plan.rule_name in ("MOMENTUM_DOWNSIDE_PLAN", "MOMENTUM_QUALITY_BREAKDOWN")
        and pass2.bounce_target_price is not None
    ):
        fourth_label = "Bounce Trim Target"
        fourth_val = _fmt_currency(pass2.bounce_target_price)
        fourth_sub = pass2.bounce_target_label
    else:
        fourth_label = "Next Profit Tier"
        fourth_val = _fmt_currency(zones.next_tier_price) if zones.next_tier_price is not None else "—"
        fourth_sub = zones.next_tier_label

    card_html = "".join(
        [
            f'<div class="action-card {card_cls}">',
            '<div class="action-card-top">',
            '<div class="action-card-ident">',
            '<div class="action-card-title-row">',
            f'<span class="action-card-symbol">{html.escape(sym)}</span>',
            f'<span class="action-badge {badge_cls}">{html.escape(eff_badge)}</span>',
            f'<span class="action-badge {quant_cls}">{html.escape(quant_badge_text)}</span>',
            pass_badges_html,
            changed_badge_html,
            "</div>",
            f'<div class="action-card-desc">{html.escape(desc)}</div>' if desc else "",
            "</div>",
            '<div class="action-card-price-box">',
            f'<span class="action-card-price">{html.escape(price_str)}</span>',
            daily_html,
            f'<div class="action-card-ts">Fetched: {html.escape(ts_str)}</div>',
            "</div>",
            "</div>",
            change_banner_html,
            divergence_html,
            order_banner_html,
            '<div class="action-meta-strip">',
            f'<span class="action-meta-item">Total Shares: <strong>{html.escape(_fmt_qty(qty))}</strong></span>',
            f'<span class="action-meta-item">Wtd Avg Cost: <strong>{html.escape(_fmt_currency(avg_cost))}</strong></span>',
            f'<span class="action-meta-item">Mkt Value: <strong>{html.escape(mv_str)}</strong></span>',
            f'<span class="action-meta-item">Total P/L: <strong>{html.escape(pl_str)}</strong></span>',
            f'<span class="action-meta-item action-meta-muted">{html.escape(accounts_str)}</span>',
            "</div>",
            '<div class="action-meta-strip">',
            f'<span class="action-meta-item">Trend: <strong>{html.escape(trend_str)}</strong></span>',
            f'<span class="action-meta-item">20 EMA: <strong>{html.escape(ema20_str)}</strong></span>',
            f'<span class="action-meta-item">50 SMA: <strong>{html.escape(sma50_str)}</strong></span>',
            f'<span class="action-meta-item">RSI(14): <strong>{html.escape(rsi_str)}</strong></span>',
            f'<span class="action-meta-item">ADX(14): <strong>{html.escape(adx_str)}</strong></span>',
            f'<span class="action-meta-item">ATR(14): <strong>{html.escape(atr_str)}</strong></span>',
            f'<span class="action-meta-item">MACD: <strong>{html.escape(macd_str)}</strong></span>',
            f'<span class="action-meta-item">Earnings: <strong>{html.escape(str(earnings_str))}</strong></span>',
            "</div>",
            '<div class="zone-strip">',
            '<div class="zone-box zone-current">',
            '<span class="zone-box-label">Current Live Price</span>',
            f'<span class="zone-box-value">{html.escape(price_str)}</span>',
            f'<span class="zone-box-sub">{html.escape(trend_str)}</span>',
            "</div>",
            '<div class="zone-box zone-floor">',
            '<span class="zone-box-label">Active Stop / Floor</span>',
            f'<span class="zone-box-value">{html.escape(stop_val)}</span>',
            f'<span class="zone-box-sub">{html.escape(zones.stop_label)}</span>',
            "</div>",
            '<div class="zone-box zone-buy">',
            '<span class="zone-box-label">Pullback Buy Zone</span>',
            f'<span class="zone-box-value">{html.escape(buy_val)}</span>',
            f'<span class="zone-box-sub">{html.escape(zones.buy_zone_label)}</span>',
            "</div>",
            '<div class="zone-box">',
            f'<span class="zone-box-label">{html.escape(fourth_label)}</span>',
            f'<span class="zone-box-value">{html.escape(fourth_val)}</span>',
            f'<span class="zone-box-sub">{html.escape(fourth_sub)}</span>',
            "</div>",
            "</div>",
            '<div class="action-plan-grid">',
            '<div class="action-plan-box">',
            '<div class="action-plan-title">🛡️ Existing Shares Plan</div>',
            f"<div>{html.escape(eff_plan_text)}</div>",
            "</div>",
            '<div class="action-plan-box">',
            '<div class="action-plan-title">➕ Adding Capital Plan</div>',
            f"<div>{html.escape(evaluation.forward_add_note)}</div>",
            "</div>",
            "</div>",
            "</div>",
        ]
    )
    st.markdown(card_html, unsafe_allow_html=True)


load_css()
current_user = get_current_user()
render_sidebar(current_user)

# Header
title_col, btn_col1, btn_col2 = st.columns([3.2, 1, 1])
with title_col:
    st.title("📊 Portfolio Holdings")
    st.caption(
        f"Segment holdings into **Core** (long leash), **Momentum** (conviction-scaled leash), or **Do Not Trade** (wheel / untouchable holds). "
        f"Live prices expire after {DEFAULT_MAX_AGE_MINUTES} min; Quant Ratings expire after {QUANT_RATING_MAX_AGE_DAYS} days (both fail closed). "
        "All times in Eastern Time (ET)."
    )
with btn_col1:
    st.write("")
    force_refresh_all = st.button(
        "🔄 Refresh Data",
        type="primary",
        use_container_width=True,
        key="portfolio_refresh_prices",
    )
with btn_col2:
    st.write("")
    st.page_link("pages/2_Uploads.py", label="📤 Uploads", use_container_width=True)

if not current_user or not isinstance(current_user, dict) or not current_user.get("email"):
    st.error("Unable to identify the current user. Set DEV_USER_EMAIL in .streamlit/secrets.toml for local testing.")
    st.stop()

# One-shot flash notification
flash_msg = st.session_state.pop("portfolio_flash_msg", None)
if flash_msg:
    st.success(escape_md_dollars(flash_msg))

session = SessionLocal()

try:
    current_user_id = current_user.get("id")
    if current_user_id is None:
        user_record = get_or_create_user_record(session, current_user["email"])
        current_user_id = user_record.id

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
            PortfolioSnapshots.last_price,
            PortfolioSnapshots.value,
            PortfolioSnapshots.earnings_date,
            PortfolioSnapshots.div_ex_date,
            PortfolioSnapshots.capture_date,
            PortfolioSnapshots.snapshot_at,
        )
        .join(PortfolioSnapshots, BrokerageAccounts.id == PortfolioSnapshots.account_id)
        .where(BrokerageAccounts.user_id == current_user_id)
        .order_by(BrokerageAccounts.account_number, PortfolioSnapshots.symbol)
    )
    holdings_records = session.execute(stmt).fetchall()

    if not holdings_records:
        st.warning(
            "No active holdings found for your account. Head to the **Uploads** page to import a Fidelity Trader Plus CSV."
        )
        st.page_link("pages/2_Uploads.py", label="Go to Uploads →", icon="📤")
        st.stop()

    equity_cash_rows = [
        r for r in holdings_records if (r.asset_type or ASSET_EQUITY) != ASSET_OPTION
    ]
    equity_only_rows = [
        r for r in equity_cash_rows if (r.asset_type or ASSET_EQUITY) == ASSET_EQUITY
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

    equity_symbols = list(
        dict.fromkeys(
            (r.symbol or "").strip().upper()
            for r in equity_only_rows
            if r.symbol and r.symbol.strip()
        )
    )

    market_service = MarketDataService(session)
    quant_service = QuantRatingsService(session)
    strategy_service = PortfolioStrategyService(session)

    quant_status = quant_service.get_ratings_status()
    user_categories = strategy_service.get_user_categories(current_user_id)
    user_convictions = strategy_service.get_all_user_convictions(current_user_id)
    user_thesis_decisions = strategy_service.get_all_user_thesis_decisions(current_user_id)
    user_notes_map = strategy_service.get_all_user_notes(current_user_id)
    guardrail_overrides = SecurityGuardrailService(session).get_override_map()

    live_quotes: Dict[str, PriceQuote] = {}
    quant_ratings: Dict[str, QuantRatingResult] = {}

    if equity_symbols:
        spinner_msg = (
            f"Pulling fresh live prices for {len(equity_symbols)} equity symbol(s)..."
            if force_refresh_all
            else f"Loading fresh live prices for {len(equity_symbols)} equity symbol(s)..."
        )
        with st.spinner(spinner_msg):
            live_quotes = market_service.get_quotes(
                equity_symbols,
                broker_name="Fidelity",
                force_refresh=force_refresh_all,
                auto_fetch_missing=True,
            )
        quant_ratings = quant_service.get_ratings(equity_symbols, broker_name="Fidelity")

    agg_equities = _aggregate_equity_positions(equity_only_rows)

    # Partition symbols into Core, Momentum, Do Not Trade, Unassigned, and Dedicated (TQQQ)
    core_symbols: List[str] = []
    momentum_symbols: List[str] = []
    do_not_trade_symbols: List[str] = []
    unassigned_symbols: List[str] = []
    dedicated_symbols: List[str] = []

    for sym in equity_symbols:
        if sym in DEDICATED_MANAGER_SYMBOLS:
            dedicated_symbols.append(sym)
            continue
        cat = user_categories.get(sym, BUCKET_UNASSIGNED)
        if cat == BUCKET_CORE:
            core_symbols.append(sym)
        elif cat == BUCKET_MOMENTUM:
            momentum_symbols.append(sym)
        elif cat == BUCKET_DO_NOT_TRADE:
            do_not_trade_symbols.append(sym)
        else:
            unassigned_symbols.append(sym)

    # Batch-read cached fundamentals across ALL equity holdings (0 API calls — Postgres only!)
    assigned_symbols = core_symbols + momentum_symbols
    cached_fundamentals = (
        FundamentalsService(session).get_fundamentals_batch(
            equity_symbols,
            broker_name="Fidelity",
            auto_fetch_missing=False,
        )
        if equity_symbols
        else {}
    )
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

    market_regime = _get_cached_market_regime(
        market_service,
        force_refresh=force_refresh_all,
        sector_etfs=needed_sector_etfs,
    )
    _render_market_regime_strip(market_regime)

    # Dismissible Portfolio-Wide Tier 1 / Tier 2 / Tier 3 Guardrail Warning Summary
    flagged_by_tier: Dict[int, List[str]] = {1: [], 2: [], 3: []}
    for sym in sorted(equity_symbols):
        pos = agg_equities.get(sym, {})
        q_s = quant_ratings.get(sym)
        f_s = cached_fundamentals.get(sym)
        g_s = classify_security(
            symbol=sym,
            name=(q_s.name if q_s and q_s.name else pos.get("description")),
            asset_class=(q_s.asset_class if q_s else None),
            sector_industry=(q_s.sector_industry if q_s else None),
            market_cap=(q_s.market_cap if q_s else None),
            summary_flags=(f_s.summary_risk_flags if f_s and f_s.is_available else None),
            override=guardrail_overrides.get(sym),
        )
        if g_s.is_flagged and g_s.risk_tier in flagged_by_tier:
            has_taxable = any(
                (ap.tax_treatment or "").upper() == "TAXABLE"
                for ap in pos.get("account_positions", [])
            )
            badge_bits = []
            for d in g_s.flag_details()[:2]:
                b_txt = str(d["badge"])
                if d["code"] in (FLAG_REIT, FLAG_BDC) and has_taxable:
                    b_txt = f"{b_txt} · In Taxable!"
                badge_bits.append(b_txt)
            flagged_by_tier[g_s.risk_tier].append(f"**{sym}** ({', '.join(badge_bits)})")

    guardrail_sig = tuple(
        (t, tuple(flagged_by_tier[t])) for t in (1, 2, 3) if flagged_by_tier[t]
    )
    if guardrail_sig and st.session_state.get("dismissed_portfolio_guardrail_sig") != guardrail_sig:
        lines: List[str] = []
        if flagged_by_tier[1]:
            lines.append(f"🚨 **Tier 1 Tax Traps:** {'; '.join(flagged_by_tier[1])}")
        if flagged_by_tier[2]:
            lines.append(f"⚠️ **Tier 2 Caution:** {'; '.join(flagged_by_tier[2])}")
        if flagged_by_tier[3]:
            lines.append(f"ℹ️ **Tier 3 Badged:** {'; '.join(flagged_by_tier[3])}")
        banner_body = "  \n".join(lines)
        gw_c1, gw_c2 = st.columns([5.3, 0.85])
        with gw_c1:
            if flagged_by_tier[1]:
                st.error(banner_body)
            elif flagged_by_tier[2]:
                st.warning(banner_body)
            else:
                st.info(banner_body)
        with gw_c2:
            if st.button("✕ Dismiss", key="portfolio_dismiss_guardrails_btn", use_container_width=True):
                st.session_state["dismissed_portfolio_guardrail_sig"] = guardrail_sig
                st.rerun()

    # Explicit Data Completeness & Safe Rate-Limited Enrichment Bar for Core + Momentum Holdings
    missing_fund_symbols = [
        sym
        for sym in assigned_symbols
        if not (
            cached_fundamentals.get(sym)
            and cached_fundamentals[sym].is_available
            and not cached_fundamentals[sym].is_stale
        )
    ]
    if missing_fund_symbols:
        n_miss = len(missing_fund_symbols)
        batch_cap = 15
        preview_syms = ", ".join(missing_fund_symbols[:10])
        if n_miss > 10:
            preview_syms += f" (+{n_miss - 10} more)"
        enr_c1, enr_c2 = st.columns([3.7, 1.3])
        with enr_c1:
            st.warning(
                f"⚠️ **Partial Data ({n_miss} / {len(assigned_symbols)} active holdings missing fresh Wall Street & Sector cache):** "
                f"**{preview_syms}**. Pass 1 quality scores and sector-aware Core triggers are running without Wall Street consensus / Sector ETF context for these tickers."
            )
        with enr_c2:
            st.write("")
            enr_lbl = (
                f"✨ Enrich All {n_miss} Holdings"
                if n_miss <= batch_cap
                else f"✨ Enrich Next {batch_cap} of {n_miss}"
            )
            if st.button(
                enr_lbl,
                type="primary",
                use_container_width=True,
                key="portfolio_enrich_missing_funds_btn",
                help="Safely pulls Wall Street analyst ratings, targets & GICS sectors into the shared 48-hour Postgres cache (0.25s pacing, up to 15 per click).",
            ):
                to_pull = missing_fund_symbols[:batch_cap]
                with st.spinner(
                    f"Pulling Wall Street consensus & Sector data for {len(to_pull)} holding(s) (rate-limit paced)..."
                ):
                    refreshed_map = FundamentalsService(session).get_fundamentals_batch(
                        to_pull,
                        broker_name="Fidelity",
                        auto_fetch_missing=True,
                        max_uncached=batch_cap,
                    )
                ok_cnt = sum(
                    1
                    for s in to_pull
                    if refreshed_map.get(s)
                    and refreshed_map[s].is_available
                    and not refreshed_map[s].is_stale
                )
                rem_cnt = max(0, n_miss - ok_cnt)
                if rem_cnt > 0:
                    st.session_state["portfolio_flash_msg"] = (
                        f"✅ Enriched **{ok_cnt}** holding(s) with Wall Street consensus & Sector data "
                        f"(**{rem_cnt}** remaining — click **Enrich** again to finish)."
                    )
                else:
                    st.session_state["portfolio_flash_msg"] = (
                        f"✅ Enriched **{ok_cnt}** holding(s) — all active Core & Momentum holdings now have fresh Wall Street & Sector data!"
                    )
                st.rerun()

    all_technicals = _get_cached_technicals(
        market_service=market_service,
        symbols=assigned_symbols,
        live_quotes=live_quotes,
        force_refresh=force_refresh_all,
    )

    # Stateful Tab Navigation (preserves active tab across reruns & button clicks!)
    if "portfolio_active_tab" not in st.session_state:
        st.session_state["portfolio_active_tab"] = "ALL"
    active_tab = st.session_state["portfolio_active_tab"]
    if active_tab not in ("ALL", "CORE", "MOMENTUM", "DO_NOT_TRADE", "OPTIONS"):
        active_tab = "ALL"
        st.session_state["portfolio_active_tab"] = "ALL"

    all_tab_label = (
        f"📋 All Holdings ({len(unassigned_symbols)} unassigned)"
        if unassigned_symbols
        else "📋 All Holdings"
    )
    nt1, nt2, nt3, nt4, nt5 = st.columns([1.35, 1.0, 1.15, 1.25, 1.0])
    with nt1:
        if st.button(
            all_tab_label,
            type="primary" if active_tab == "ALL" else "secondary",
            use_container_width=True,
            key="port_nav_all",
        ):
            st.session_state["portfolio_active_tab"] = "ALL"
            st.rerun()
    with nt2:
        if st.button(
            f"🏛️ Core ({len(core_symbols)})",
            type="primary" if active_tab == "CORE" else "secondary",
            use_container_width=True,
            key="port_nav_core",
        ):
            st.session_state["portfolio_active_tab"] = "CORE"
            st.rerun()
    with nt3:
        if st.button(
            f"🚀 Momentum ({len(momentum_symbols)})",
            type="primary" if active_tab == "MOMENTUM" else "secondary",
            use_container_width=True,
            key="port_nav_momentum",
        ):
            st.session_state["portfolio_active_tab"] = "MOMENTUM"
            st.rerun()
    with nt4:
        if st.button(
            f"🔒 Do Not Trade ({len(do_not_trade_symbols)})",
            type="primary" if active_tab == "DO_NOT_TRADE" else "secondary",
            use_container_width=True,
            key="port_nav_dnt",
        ):
            st.session_state["portfolio_active_tab"] = "DO_NOT_TRADE"
            st.rerun()
    with nt5:
        if st.button(
            f"📜 Options ({len(option_rows)})",
            type="primary" if active_tab == "OPTIONS" else "secondary",
            use_container_width=True,
            key="port_nav_options",
        ):
            st.session_state["portfolio_active_tab"] = "OPTIONS"
            st.rerun()
    st.markdown("---")

    # ==========================================================
    # Tab 1: All Holdings & Auto-Hiding Unassigned Card Inbox
    # ==========================================================
    if active_tab == "ALL":
        verified_equities = sum(
            1 for s in equity_symbols if live_quotes.get(s) and live_quotes[s].is_available
        )
        fresh_quant_equities = sum(
            1 for s in equity_symbols if quant_ratings.get(s) and quant_ratings[s].is_available
        )
        failed_price_symbols = [
            s for s in equity_symbols if not (live_quotes.get(s) and live_quotes[s].is_available)
        ]
        stale_quant_symbols = [
            s for s in equity_symbols if quant_ratings.get(s) and quant_ratings[s].is_stale
        ]
        ratings_ts_label = (
            format_et_timestamp(quant_status.latest_uploaded_at)
            if quant_status.latest_uploaded_at is not None
            else "Not uploaded"
        )

        fresh_fund_cnt = len(assigned_symbols) - len(missing_fund_symbols)
        st.info(
            f"Live Equity Prices Verified: **{verified_equities} / {len(equity_symbols)}** | "
            f"Fresh Quant Ratings: **{fresh_quant_equities} / {len(equity_symbols)}** "
            f"(Latest Ratings Upload: **{ratings_ts_label}**) | "
            f"Fresh WS/Sector Cache: **{fresh_fund_cnt} / {len(assigned_symbols)}** | "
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
                f"**{', '.join(stale_quant_symbols)}**. Upload fresh `.xlsx` exports on the **Uploads** page."
            )

        # Auto-Hiding Unassigned Inbox: ONLY rendered when unassigned_symbols is non-empty!
        if unassigned_symbols:
            st.markdown(f"### 📥 Assign New Holdings ({len(unassigned_symbols)} Unassigned)")
            st.caption(
                "Pick **Core** (long leash), **Momentum** (conviction-scaled leash), or **Do Not Trade** "
                "(wheel strategy / untouchable holds) — and optionally set an initial conviction "
                "(defaults to **— Not Rated**) — then click **Save Selected Assignments**."
            )

            label_to_bucket = {
                "🏛️ Core": BUCKET_CORE,
                "🚀 Momentum": BUCKET_MOMENTUM,
                "🔒 Do Not Trade": BUCKET_DO_NOT_TRADE,
            }
            conv_options_inbox: List[int] = [1, 2, 3, 4, 5]
            pending_selections: Dict[str, str] = {}
            pending_convictions: Dict[str, Optional[int]] = {}

            cols_per_row = 3
            for row_start in range(0, len(unassigned_symbols), cols_per_row):
                row_syms = unassigned_symbols[row_start : row_start + cols_per_row]
                row_cols = st.columns(cols_per_row)
                for col, sym in zip(row_cols, row_syms):
                    pos = agg_equities[sym]
                    company_name = pos.get("description") or "Equity"
                    existing_conv = user_convictions.get(sym)
                    init_conv: Optional[int] = (
                        int(existing_conv.score)
                        if (existing_conv and existing_conv.is_available and existing_conv.score in CONVICTION_LABELS)
                        else None
                    )
                    with col:
                        with st.container(border=True):
                            st.markdown(
                                "".join(
                                    [
                                        '<div class="inbox-card-header">',
                                        f'<span class="inbox-card-symbol">{html.escape(sym)}</span>',
                                        f'<span class="inbox-card-name" title="{html.escape(company_name)}">{html.escape(company_name)}</span>',
                                        "</div>",
                                    ]
                                ),
                                unsafe_allow_html=True,
                            )
                            picked = st.segmented_control(
                                f"Bucket for {sym}",
                                options=["🏛️ Core", "🚀 Momentum", "🔒 Do Not Trade"],
                                selection_mode="single",
                                default=None,
                                label_visibility="collapsed",
                                key=f"inbox_pick_{sym}",
                            )
                            picked_conv_raw = st.segmented_control(
                                f"Conviction ({sym})",
                                options=conv_options_inbox,
                                selection_mode="single",
                                default=init_conv,
                                label_visibility="collapsed",
                                key=f"inbox_conv_pill_{sym}",
                            )
                            picked_conv: Optional[int] = int(picked_conv_raw) if picked_conv_raw is not None else None
                            conv_txt = CONVICTION_LABELS[picked_conv] if picked_conv in CONVICTION_LABELS else "— Not Rated"
                            st.caption(f"Conviction: **{conv_txt}**")
                            if picked in label_to_bucket:
                                pending_selections[sym] = label_to_bucket[picked]
                                if picked_conv is not None or init_conv is not None:
                                    pending_convictions[sym] = picked_conv

            if st.button(
                f"💾 Save Selected Assignments ({len(pending_selections)} selected)",
                type="primary",
                disabled=(len(pending_selections) == 0),
                key="save_inbox_assignments_btn",
            ):
                cnt = strategy_service.bulk_set_user_categories(current_user_id, pending_selections)
                if pending_convictions:
                    strategy_service.bulk_set_user_convictions(current_user_id, pending_convictions)
                for sym_saved in pending_selections:
                    st.session_state.pop(f"inbox_pick_{sym_saved}", None)
                    st.session_state.pop(f"inbox_conv_pill_{sym_saved}", None)
                conv_note = f" and saved **{len(pending_convictions)}** conviction(s)" if pending_convictions else ""
                st.session_state["portfolio_flash_msg"] = (
                    f"✅ Assigned **{cnt}** symbol(s) to Core / Momentum / Do Not Trade{conv_note}."
                )
                st.rerun()

            st.markdown("---")

        if dedicated_symbols:
            st.caption(
                f"ℹ️ **{', '.join(dedicated_symbols)}** is managed on the dedicated **📊 TQQQ Manager** page."
            )

        # Full Account-Level Equities & Cash Table + Enrich Missing + Quick Stock Detail Jump
        missing_all_fund_symbols = [
            sym
            for sym in equity_symbols
            if not (
                cached_fundamentals.get(sym)
                and cached_fundamentals[sym].is_available
                and not cached_fundamentals[sym].is_stale
            )
        ]
        tbl_hdr_col, enr_tbl_col, jump_sym_col, jump_btn_col = st.columns([2.4, 1.5, 1.2, 0.9])
        with tbl_hdr_col:
            st.markdown("### All Equities & Cash (By Account)")
        with enr_tbl_col:
            n_miss_all = len(missing_all_fund_symbols)
            if n_miss_all > 0:
                enr_tbl_lbl = (
                    f"✨ Enrich Missing ({n_miss_all})"
                    if n_miss_all <= 15
                    else f"✨ Enrich Next 15 of {n_miss_all}"
                )
                if st.button(
                    enr_tbl_lbl,
                    use_container_width=True,
                    key="all_holdings_enrich_missing_btn",
                    help="Pulls Wall Street consensus targets, industry & sector into the 48h Postgres cache (up to 15 per click).",
                ):
                    to_pull = missing_all_fund_symbols[:15]
                    with st.spinner(f"Enriching {len(to_pull)} holding(s) with targets & industry data..."):
                        ref_map = FundamentalsService(session).get_fundamentals_batch(
                            to_pull,
                            broker_name="Fidelity",
                            auto_fetch_missing=True,
                            max_uncached=15,
                        )
                    ok_cnt = sum(
                        1
                        for s in to_pull
                        if ref_map.get(s) and ref_map[s].is_available and not ref_map[s].is_stale
                    )
                    rem_cnt = max(0, n_miss_all - ok_cnt)
                    st.session_state["portfolio_flash_msg"] = (
                        f"✅ Enriched **{ok_cnt}** holding(s) with Targets & Industry/Sector data"
                        + (f" (**{rem_cnt}** remaining — click again to finish)." if rem_cnt > 0 else "!")
                    )
                    st.rerun()
        with jump_sym_col:
            inspect_sym_choice = st.selectbox(
                "Inspect Stock Detail",
                options=sorted(equity_symbols),
                label_visibility="collapsed",
                key="all_holdings_inspect_sym",
            )
        with jump_btn_col:
            if st.button("🔎 Details", use_container_width=True, key="all_holdings_open_detail"):
                st.session_state["selected_detail_symbol"] = inspect_sym_choice
                st.query_params["symbol"] = inspect_sym_choice
                st.switch_page("pages/6_Stock_Detail.py")

        rows_for_ui = []
        for row in equity_cash_rows:
            asset_type = row.asset_type or ASSET_EQUITY
            if asset_type == ASSET_CASH:
                qty_val = float(row.total_quantity) if row.total_quantity is not None else 0.0
                rows_for_ui.append(
                    {
                        "Account": row.account_number,
                        "Symbol": row.symbol,
                        "Bucket": "Cash",
                        "Industry / Sub-Class": "Cash / Money Market",
                        "Quantity": qty_val,
                        "Avg Cost": None,
                        "Live Price": 1.0,
                        "Market Value": qty_val,
                        "Target % Upside": None,
                        "Quant Rating": None,
                        "Last Fetched (ET)": "Cash ($1.00 Par)",
                    }
                )
            else:
                sym_key = (row.symbol or "").strip().upper()
                quote = live_quotes.get(sym_key)
                q_res = quant_ratings.get(sym_key)
                f_snap = cached_fundamentals.get(sym_key)
                bucket_label = (
                    "TQQQ Manager"
                    if sym_key in DEDICATED_MANAGER_SYMBOLS
                    else user_categories.get(sym_key, BUCKET_UNASSIGNED)
                )
                ind_str = (
                    (q_res.sector_industry if (q_res and q_res.sector_industry) else None)
                    or (f_snap.industry if (f_snap and f_snap.is_available and f_snap.industry) else None)
                    or (f_snap.sector if (f_snap and f_snap.is_available and f_snap.sector) else None)
                    or "—"
                )
                qty_val = float(row.total_quantity) if row.total_quantity is not None else None
                avg_c_val = float(row.avg_cost) if row.avg_cost is not None else None
                live_p_val = float(quote.price) if (quote is not None and quote.is_available and quote.price is not None) else None
                mv_val = (qty_val * live_p_val) if (qty_val is not None and live_p_val is not None) else None

                # Target % Upside: Yahoo consensus target primary, SA derived target fallback (strictly numeric!)
                yf_tgt = (
                    float(f_snap.target_mean_price)
                    if (f_snap is not None and f_snap.is_available and f_snap.target_mean_price and f_snap.target_mean_price > 0)
                    else None
                )
                sa_tgt = (
                    float(q_res.sa_target_price)
                    if (q_res is not None and q_res.is_available and getattr(q_res, "sa_target_price", None))
                    else None
                )
                eff_tgt = yf_tgt if yf_tgt is not None else sa_tgt
                upside_val = (
                    round(((eff_tgt - live_p_val) / live_p_val) * 100.0, 1)
                    if (eff_tgt is not None and eff_tgt > 0 and live_p_val is not None and live_p_val > 0)
                    else None
                )
                q_score_val = (
                    round(float(q_res.quant_rating), 2)
                    if (q_res is not None and q_res.is_available and q_res.quant_rating is not None)
                    else None
                )

                rows_for_ui.append(
                    {
                        "Account": row.account_number,
                        "Symbol": sym_key,
                        "Bucket": bucket_label,
                        "Industry / Sub-Class": ind_str[:32],
                        "Quantity": qty_val,
                        "Avg Cost": avg_c_val,
                        "Live Price": live_p_val,
                        "Market Value": mv_val,
                        "Target % Upside": upside_val,
                        "Quant Rating": q_score_val,
                        "Last Fetched (ET)": format_fetched_cell(quote),
                    }
                )

        st.dataframe(
            pd.DataFrame(rows_for_ui),
            use_container_width=True,
            hide_index=True,
            column_config={
                "Quantity": st.column_config.NumberColumn("Quantity", format="%.2f"),
                "Avg Cost": st.column_config.NumberColumn("Avg Cost", format="$%.2f"),
                "Live Price": st.column_config.NumberColumn("Live Price", format="$%.2f"),
                "Market Value": st.column_config.NumberColumn("Market Value", format="$%.2f"),
                "Target % Upside": st.column_config.NumberColumn("Target % Upside", format="%.1f%%"),
                "Quant Rating": st.column_config.NumberColumn("Quant Rating", format="%.2f"),
            },
        )

        # Bulk Bucket & Conviction Manager (Card-Based with Option A 1–5 Pill Bar inside st.form!)
        manageable_symbols = sorted(s for s in equity_symbols if s not in DEDICATED_MANAGER_SYMBOLS)
        if manageable_symbols:
            conv_pill_options: List[int] = [1, 2, 3, 4, 5]
            bucket_pill_to_val = {
                "🏛️ Core": BUCKET_CORE,
                "🚀 Momentum": BUCKET_MOMENTUM,
                "🔒 Do Not Trade": BUCKET_DO_NOT_TRADE,
            }
            bucket_val_to_pill = {
                BUCKET_CORE: "🏛️ Core",
                BUCKET_MOMENTUM: "🚀 Momentum",
                BUCKET_DO_NOT_TRADE: "🔒 Do Not Trade",
            }

            with st.expander("⚙️ Bulk Manage Buckets & Convictions (Cards)"):
                st.caption(
                    "Pick **Core / Momentum / Do Not Trade** and tap **Conviction (`1` = Uncertain … `5` = Max; "
                    "tap the active number again to clear to Not Rated)** across as many cards as you like — "
                    "nothing reloads until you click **💾 Save Buckets & Convictions** below."
                )
                short_conv_labels = {
                    1: "1 · Uncertain",
                    2: "2 · Cautious",
                    3: "3 · Standard",
                    4: "4 · High",
                    5: "5 · Max",
                }
                with st.form("bulk_manage_buckets_convictions_form", clear_on_submit=False):
                    form_bucket_choices: Dict[str, str] = {}
                    form_conv_choices: Dict[str, Optional[int]] = {}
                    orig_buckets: Dict[str, str] = {}
                    orig_convs: Dict[str, Optional[int]] = {}

                    cols_per_row = 3
                    for row_start in range(0, len(manageable_symbols), cols_per_row):
                        row_syms = manageable_symbols[row_start : row_start + cols_per_row]
                        row_cols = st.columns(cols_per_row)
                        for col, sym in zip(row_cols, row_syms):
                            pos = agg_equities[sym]
                            company_name = pos.get("description") or "Equity"
                            cur_bucket = user_categories.get(sym, BUCKET_UNASSIGNED)
                            c_obj = user_convictions.get(sym)
                            cur_conv: Optional[int] = (
                                int(c_obj.score)
                                if (c_obj and c_obj.is_available and c_obj.score in CONVICTION_LABELS)
                                else None
                            )
                            orig_buckets[sym] = cur_bucket
                            orig_convs[sym] = cur_conv
                            with col:
                                with st.container(border=True):
                                    cur_badge = (
                                        f'<span class="action-badge on-track">{html.escape(short_conv_labels[cur_conv])}</span>'
                                        if cur_conv in short_conv_labels
                                        else '<span class="action-badge quant">— Not Rated</span>'
                                    )
                                    st.markdown(
                                        "".join(
                                            [
                                                '<div class="inbox-card-header">',
                                                f'<div style="display:flex;justify-content:space-between;align-items:center;gap:0.4rem;">'
                                                f'<span class="inbox-card-symbol">{html.escape(sym)}</span>{cur_badge}</div>',
                                                f'<span class="inbox-card-name" title="{html.escape(company_name)}">{html.escape(company_name)}</span>',
                                                "</div>",
                                            ]
                                        ),
                                        unsafe_allow_html=True,
                                    )
                                    picked_pill = st.segmented_control(
                                        f"Bucket for {sym}",
                                        options=["🏛️ Core", "🚀 Momentum", "🔒 Do Not Trade"],
                                        selection_mode="single",
                                        default=bucket_val_to_pill.get(cur_bucket),
                                        label_visibility="collapsed",
                                        key=f"bulk_form_bucket_{sym}",
                                    )
                                    form_bucket_choices[sym] = bucket_pill_to_val.get(picked_pill, BUCKET_UNASSIGNED)

                                    picked_c_val = st.segmented_control(
                                        f"Conviction ({sym})",
                                        options=conv_pill_options,
                                        selection_mode="single",
                                        default=cur_conv,
                                        label_visibility="collapsed",
                                        key=f"bulk_form_conv_pill_{sym}",
                                    )
                                    form_conv_choices[sym] = int(picked_c_val) if picked_c_val is not None else None

                    submitted_bulk = st.form_submit_button(
                        "💾 Save Buckets & Convictions",
                        type="primary",
                    )

                if submitted_bulk:
                    pending_bucket_edits = {
                        sym: val
                        for sym, val in form_bucket_choices.items()
                        if val != orig_buckets[sym]
                    }
                    pending_conv_edits = {
                        sym: val
                        for sym, val in form_conv_choices.items()
                        if val != orig_convs[sym]
                    }
                    if not pending_bucket_edits and not pending_conv_edits:
                        st.info("No bucket or conviction changes detected.")
                    else:
                        msg_parts: List[str] = []
                        if pending_bucket_edits:
                            b_cnt = strategy_service.bulk_set_user_categories(current_user_id, pending_bucket_edits)
                            msg_parts.append(f"**{b_cnt}** bucket(s)")
                        if pending_conv_edits:
                            c_cnt = strategy_service.bulk_set_user_convictions(current_user_id, pending_conv_edits)
                            msg_parts.append(f"**{c_cnt}** conviction(s)")
                        for sym_done in set(pending_bucket_edits.keys()) | set(pending_conv_edits.keys()):
                            st.session_state.pop(f"bulk_form_bucket_{sym_done}", None)
                            st.session_state.pop(f"bulk_form_conv_pill_{sym_done}", None)
                        st.session_state["portfolio_flash_msg"] = f"✅ Updated {' and '.join(msg_parts)}."
                        st.rerun()

    # ==========================================================
    # Tab 2: Core Dashboard (Card-Based Action View)
    # ==========================================================
    elif active_tab == "CORE":
        st.subheader("🏛️ Core Holdings — Long-Leash Action Center")
        st.caption(
            "High-conviction compounders: Buy Zones on pullbacks, Thesis Review Floors (no blind stops), "
            "and optional trims only on extreme stretch."
        )

        if not core_symbols:
            st.info(
                "No holdings are assigned to **Core** yet. Assign tickers in the **📋 All Holdings** tab."
            )
        else:
            active_core_acks = strategy_service.get_active_acknowledgements(
                user_id=current_user_id,
                bucket=BUCKET_CORE,
            )

            core_cards: List[Dict[str, Any]] = []
            for sym in core_symbols:
                pos = agg_equities[sym]
                quote = live_quotes.get(sym)
                live_p = quote.price if (quote is not None and quote.is_available) else None
                q_res = quant_ratings.get(sym)
                f_snap = cached_fundamentals.get(sym)
                tech = all_technicals.get(sym)
                conv = user_convictions.get(sym)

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
                t_status, t_guardrail, t_decided_at = user_thesis_decisions.get(sym, (None, None, None))
                evaluation = evaluate_core_position(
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
                primary_plan = (
                    min(acct_plans, key=lambda ap: PRIORITY_SORT_ORDER.get(ap.priority, 9))
                    if acct_plans
                    else None
                )
                card_priority = primary_plan.priority if primary_plan else evaluation.priority
                card_rule = primary_plan.rule_name if primary_plan else evaluation.rule_name
                card_trigger = primary_plan.trigger_price if primary_plan else evaluation.trigger_price

                ack_eval = evaluate_acknowledgement_state(
                    ack_row=active_core_acks.get(sym),
                    current_rule_name=card_rule,
                    current_trigger_price=card_trigger,
                )
                core_cards.append(
                    {
                        "symbol": sym,
                        "pos": pos,
                        "quote": quote,
                        "quant": q_res,
                        "fund": f_snap,
                        "tech": tech,
                        "eval": evaluation,
                        "pass1": pass1,
                        "pass2": pass2,
                        "acct_plans": acct_plans,
                        "priority": card_priority,
                        "rule_name": card_rule,
                        "trigger_price": card_trigger,
                        "ack": ack_eval,
                    }
                )

            core_cards.sort(
                key=lambda item: (
                    PRIORITY_SORT_ORDER.get(item["priority"], 9),
                    0 if item["ack"].status == ACK_NEEDS_UPDATE else 1,
                    item["symbol"],
                )
            )

            active_core_cards = [c for c in core_cards if c["ack"].status != ACK_ACTIVE]
            reviewed_core_cards = [c for c in core_cards if c["ack"].status == ACK_ACTIVE]

            urgent_cnt = sum(1 for c in active_core_cards if c["priority"] == PRIORITY_URGENT)
            opp_cnt = sum(1 for c in active_core_cards if c["priority"] == PRIORITY_OPPORTUNITY)
            ok_cnt = sum(1 for c in active_core_cards if c["priority"] == PRIORITY_ON_TRACK)
            reviewed_cnt = len(reviewed_core_cards)

            if "core_active_view" not in st.session_state:
                st.session_state["core_active_view"] = "ALL_ACTIVE"
            active_core_view = st.session_state["core_active_view"]

            # Clickable Top Summary Filter Cards
            p0, p1, p2, p3, p4 = st.columns(5)
            with p0:
                if st.button(
                    f"📋 All Active ({len(active_core_cards)})",
                    type="primary" if active_core_view == "ALL_ACTIVE" else "secondary",
                    use_container_width=True,
                    key="core_filter_all_active",
                ):
                    st.session_state["core_active_view"] = "ALL_ACTIVE"
                    st.session_state.pop("core_just_decided_symbol", None)
                    st.rerun()
            with p1:
                if st.button(
                    f"🔍 Needs Review ({urgent_cnt})",
                    type="primary" if active_core_view == PRIORITY_URGENT else "secondary",
                    use_container_width=True,
                    key="core_filter_urgent",
                ):
                    st.session_state["core_active_view"] = PRIORITY_URGENT
                    st.session_state.pop("core_just_decided_symbol", None)
                    st.rerun()
            with p2:
                if st.button(
                    f"🟢 Buy / Trim ({opp_cnt})",
                    type="primary" if active_core_view == PRIORITY_OPPORTUNITY else "secondary",
                    use_container_width=True,
                    key="core_filter_opp",
                ):
                    st.session_state["core_active_view"] = PRIORITY_OPPORTUNITY
                    st.session_state.pop("core_just_decided_symbol", None)
                    st.rerun()
            with p3:
                if st.button(
                    f"✅ On Track ({ok_cnt})",
                    type="primary" if active_core_view == PRIORITY_ON_TRACK else "secondary",
                    use_container_width=True,
                    key="core_filter_ok",
                ):
                    st.session_state["core_active_view"] = PRIORITY_ON_TRACK
                    st.session_state.pop("core_just_decided_symbol", None)
                    st.rerun()
            with p4:
                if st.button(
                    f"👁️ Reviewed ({reviewed_cnt})",
                    type="primary" if active_core_view == "REVIEWED" else "secondary",
                    use_container_width=True,
                    key="core_filter_reviewed",
                ):
                    st.session_state["core_active_view"] = "REVIEWED"
                    st.session_state.pop("core_just_decided_symbol", None)
                    st.rerun()

            if reviewed_cnt > 0:
                _rc1, rc2 = st.columns([4.5, 1])
                with rc2:
                    if st.button("↩️ Reset Reviewed", use_container_width=True, key="core_reset_all_acks"):
                        strategy_service.clear_all_bucket_acknowledgements(current_user_id, BUCKET_CORE)
                        st.session_state["core_active_view"] = "ALL_ACTIVE"
                        st.session_state.pop("core_just_decided_symbol", None)
                        st.rerun()

            # Spotlight card for a stock whose Thesis Decision was just updated so it NEVER vanishes!
            just_decided_sym = st.session_state.get("core_just_decided_symbol")
            spotlight_item = (
                next((c for c in core_cards if c["symbol"] == just_decided_sym), None)
                if just_decided_sym
                else None
            )
            if spotlight_item is not None:
                sp_sym = spotlight_item["symbol"]
                sp_ev: CoreEvaluation = spotlight_item["eval"]
                sp_ack: AckEvaluation = spotlight_item["ack"]
                sp_q = spotlight_item["quant"]
                sp_f = spotlight_item.get("fund")
                sp_g = classify_security(
                    symbol=sp_sym,
                    name=(sp_q.name if sp_q and sp_q.name else spotlight_item["pos"].get("description")),
                    asset_class=(sp_q.asset_class if sp_q else None),
                    sector_industry=(sp_q.sector_industry if sp_q else None),
                    market_cap=(sp_q.market_cap if sp_q else None),
                    summary_flags=(sp_f.summary_risk_flags if sp_f and sp_f.is_available else None),
                    override=guardrail_overrides.get(sp_sym),
                )
                with st.container(border=True):
                    sp_h1, sp_h2 = st.columns([4.2, 1.0])
                    with sp_h1:
                        st.markdown(
                            f"#### ✨ Updated Strategy for **{sp_sym}** — Pinned here so you can review your new plan"
                        )
                    with sp_h2:
                        if st.button("✓ Done Viewing", key=f"core_spotlight_dismiss_{sp_sym}", use_container_width=True):
                            st.session_state.pop("core_just_decided_symbol", None)
                            st.rerun()

                    _render_core_action_card(
                        pos=spotlight_item["pos"],
                        quote=spotlight_item["quote"],
                        quant_res=sp_q,
                        tech=spotlight_item["tech"],
                        evaluation=sp_ev,
                        ack_eval=sp_ack,
                        pass1=spotlight_item["pass1"],
                        pass2=spotlight_item["pass2"],
                        acct_plans=spotlight_item["acct_plans"],
                        guardrail=sp_g,
                        fund_snap=sp_f,
                    )
                    _render_dismissible_conviction_review(sp_sym, spotlight_item["pass1"], key_prefix="sp")
                    sb1, sb2, sb3, sb4, sb5 = st.columns([1.8, 1.3, 0.95, 1.25, 1.2])
                    with sb1:
                        if st.button(
                            f"✅ Mark Reviewed (Hide {DEFAULT_REVIEW_SNOOZE_DAYS}d)",
                            type="primary",
                            key=f"core_sp_review_{sp_sym}",
                            use_container_width=True,
                        ):
                            strategy_service.mark_action_acknowledged(
                                user_id=current_user_id,
                                symbol=sp_sym,
                                bucket=BUCKET_CORE,
                                action_type="REVIEWED",
                                rule_name=spotlight_item["rule_name"],
                                recommended_price=spotlight_item["trigger_price"],
                                details=sp_ev.status_badge,
                                snooze_days=DEFAULT_REVIEW_SNOOZE_DAYS,
                            )
                            st.session_state.pop("core_just_decided_symbol", None)
                            st.rerun()
                    with sb2:
                        if st.button(
                            "↩️ Change Decision",
                            key=f"core_sp_reset_{sp_sym}",
                            use_container_width=True,
                        ):
                            strategy_service.clear_user_thesis_decision(current_user_id, sp_sym)
                            st.session_state.pop("core_just_decided_symbol", None)
                            st.session_state["portfolio_flash_msg"] = f"Cleared Thesis Decision for **{sp_sym}**."
                            st.rerun()
                    with sb3:
                        if st.button("🔎 Details", key=f"core_sp_detail_{sp_sym}", use_container_width=True):
                            st.session_state["selected_detail_symbol"] = sp_sym
                            st.query_params["symbol"] = sp_sym
                            st.switch_page("pages/6_Stock_Detail.py")
                    with sb4:
                        if st.button("🚀 Momentum", key=f"core_sp_to_mom_{sp_sym}", use_container_width=True):
                            strategy_service.set_user_category(current_user_id, sp_sym, BUCKET_MOMENTUM)
                            st.session_state.pop("core_just_decided_symbol", None)
                            st.session_state["portfolio_flash_msg"] = f"Moved **{sp_sym}** from Core → Momentum."
                            st.rerun()
                    with sb5:
                        if st.button("🔒 Do Not Trade", key=f"core_sp_to_dnt_{sp_sym}", use_container_width=True):
                            strategy_service.set_user_category(current_user_id, sp_sym, BUCKET_DO_NOT_TRADE)
                            st.session_state.pop("core_just_decided_symbol", None)
                            st.session_state["portfolio_flash_msg"] = f"Moved **{sp_sym}** from Core → Do Not Trade."
                            st.rerun()

            if active_core_view == "REVIEWED":
                visible_core = reviewed_core_cards
            elif active_core_view == "ALL_ACTIVE":
                visible_core = active_core_cards
            else:
                visible_core = [c for c in active_core_cards if c["priority"] == active_core_view]

            # Avoid rendering the spotlighted card twice while it's pinned at the top
            if spotlight_item is not None:
                visible_core = [c for c in visible_core if c["symbol"] != spotlight_item["symbol"]]

            if not visible_core and spotlight_item is None:
                if active_core_view == "ALL_ACTIVE" and reviewed_cnt > 0:
                    st.success(
                        f"🎉 All **{len(core_symbols)}** Core holding(s) have been reviewed! "
                        "Click **👁️ Reviewed** above to inspect them, or they will resurface automatically if a signal changes."
                    )
                else:
                    st.info("No Core holdings in this status group right now.")
            elif visible_core:
                core_sections = [
                    (PRIORITY_URGENT, "🔍 Needs Review"),
                    (PRIORITY_OPPORTUNITY, "🟢 Buy Zone & Optional Trim Opportunities"),
                    (PRIORITY_ON_TRACK, "✅ Healthy Core Hold"),
                ]
                for prio_key, section_title in core_sections:
                    group_items = [it for it in visible_core if it["priority"] == prio_key]
                    if not group_items:
                        continue
                    st.markdown(f"#### {section_title} ({len(group_items)})")
                    for item in group_items:
                        sym = item["symbol"]
                        ev: CoreEvaluation = item["eval"]
                        ack: AckEvaluation = item["ack"]

                        q_r = item["quant"]
                        f_s = item.get("fund")
                        g_res = classify_security(
                            symbol=sym,
                            name=(q_r.name if q_r and q_r.name else item["pos"].get("description")),
                            asset_class=(q_r.asset_class if q_r else None),
                            sector_industry=(q_r.sector_industry if q_r else None),
                            market_cap=(q_r.market_cap if q_r else None),
                            summary_flags=(f_s.summary_risk_flags if f_s and f_s.is_available else None),
                            override=guardrail_overrides.get(sym),
                        )
                        _render_core_action_card(
                            pos=item["pos"],
                            quote=item["quote"],
                            quant_res=q_r,
                            tech=item["tech"],
                            evaluation=ev,
                            ack_eval=ack,
                            pass1=item["pass1"],
                            pass2=item["pass2"],
                            acct_plans=item["acct_plans"],
                            guardrail=g_res,
                            fund_snap=f_s,
                        )
                        _render_dismissible_conviction_review(sym, item["pass1"], key_prefix="core")

                        # Clean Core card footer: Thesis Review jumps to Stock Detail (Research -> Decide!)
                        needs_thesis_review = (
                            item["rule_name"] == "CORE_THESIS_REVIEW"
                            or ev.rule_name == "CORE_THESIS_REVIEW"
                            or (
                                ev.has_review_trigger
                                and not (ev.thesis_decision and ev.thesis_decision.is_active)
                            )
                        )
                        if needs_thesis_review:
                            tr1, tr2, tr3, _tr_sp = st.columns([1.6, 1.2, 1.3, 2.3])
                            with tr1:
                                if st.button(
                                    "🔍 Thesis Review",
                                    type="primary",
                                    key=f"core_review_thesis_{sym}",
                                    use_container_width=True,
                                ):
                                    st.session_state["selected_detail_symbol"] = sym
                                    st.query_params["symbol"] = sym
                                    st.switch_page("pages/6_Stock_Detail.py")
                            with tr2:
                                if st.button(
                                    "🚀 Momentum",
                                    key=f"core_to_mom_{sym}",
                                    use_container_width=True,
                                ):
                                    strategy_service.set_user_category(current_user_id, sym, BUCKET_MOMENTUM)
                                    st.session_state["portfolio_flash_msg"] = (
                                        f"Moved **{sym}** from Core → Momentum."
                                    )
                                    st.rerun()
                            with tr3:
                                if st.button(
                                    "🔒 Do Not Trade",
                                    key=f"core_to_dnt_{sym}",
                                    use_container_width=True,
                                ):
                                    strategy_service.set_user_category(current_user_id, sym, BUCKET_DO_NOT_TRADE)
                                    st.session_state["portfolio_flash_msg"] = (
                                        f"Moved **{sym}** from Core → Do Not Trade."
                                    )
                                    st.rerun()
                        else:
                            has_active_decision = bool(
                                ev.thesis_decision and ev.thesis_decision.is_active
                            )
                            c_btn1, c_btn2, c_btn3, c_btn4, c_btn5 = st.columns([1.7, 1.25, 0.9, 1.15, 1.15])
                            with c_btn1:
                                if ack.status == ACK_ACTIVE:
                                    if st.button(
                                        f"↩️ Unmark Reviewed ({ack.acknowledged_at_et_str[:10]})",
                                        key=f"core_unmark_{sym}",
                                        use_container_width=True,
                                    ):
                                        strategy_service.clear_acknowledged_action(
                                            current_user_id, sym, BUCKET_CORE
                                        )
                                        st.rerun()
                                else:
                                    if st.button(
                                        f"✅ Mark Reviewed (Hide {DEFAULT_REVIEW_SNOOZE_DAYS}d)",
                                        key=f"core_review_{sym}",
                                        use_container_width=True,
                                    ):
                                        strategy_service.mark_action_acknowledged(
                                            user_id=current_user_id,
                                            symbol=sym,
                                            bucket=BUCKET_CORE,
                                            action_type="REVIEWED",
                                            rule_name=item["rule_name"],
                                            recommended_price=item["trigger_price"],
                                            details=ev.status_badge,
                                            snooze_days=DEFAULT_REVIEW_SNOOZE_DAYS,
                                        )
                                        st.rerun()
                            with c_btn2:
                                if has_active_decision:
                                    if st.button(
                                        "↩️ Change Decision",
                                        key=f"core_reset_decision_{sym}",
                                        use_container_width=True,
                                    ):
                                        strategy_service.clear_user_thesis_decision(current_user_id, sym)
                                        st.session_state["portfolio_flash_msg"] = (
                                            f"Cleared Thesis Decision for **{sym}**."
                                        )
                                        st.rerun()
                            with c_btn3:
                                if st.button(
                                    "🔎 Details",
                                    key=f"core_detail_{sym}",
                                    use_container_width=True,
                                ):
                                    st.session_state["selected_detail_symbol"] = sym
                                    st.query_params["symbol"] = sym
                                    st.switch_page("pages/6_Stock_Detail.py")
                            with c_btn4:
                                if st.button(
                                    "🚀 Momentum",
                                    key=f"core_to_mom_{sym}",
                                    use_container_width=True,
                                ):
                                    strategy_service.set_user_category(current_user_id, sym, BUCKET_MOMENTUM)
                                    st.session_state["portfolio_flash_msg"] = (
                                        f"Moved **{sym}** from Core → Momentum."
                                    )
                                    st.rerun()
                            with c_btn5:
                                if st.button(
                                    "🔒 Do Not Trade",
                                    key=f"core_to_dnt_{sym}",
                                    use_container_width=True,
                                ):
                                    strategy_service.set_user_category(current_user_id, sym, BUCKET_DO_NOT_TRADE)
                                    st.session_state["portfolio_flash_msg"] = (
                                        f"Moved **{sym}** from Core → Do Not Trade."
                                    )
                                    st.rerun()
                        st.markdown("")

    # ==========================================================
    # Tab 3: Momentum Dashboard (Action Cards + Broker Order Tracking)
    # ==========================================================
    elif active_tab == "MOMENTUM":
        st.subheader("🚀 Momentum Holdings — Shorter-Leash Protection & Scaling")
        st.caption(
            "Active positions with ATR-floored trailing-stop ratchet tiers, present-tense downside floors, "
            "and persistent **Order placed at broker** tracking (auto-resurfaces if rule changes, stop shifts ≥ 2%, or 7 days pass)."
        )

        if not momentum_symbols:
            st.info(
                "No holdings are assigned to **Momentum** yet. Assign active positions in the **📋 All Holdings** tab."
            )
        else:
            active_mom_acct_acks = strategy_service.get_active_account_acknowledgements(
                user_id=current_user_id,
                bucket=BUCKET_MOMENTUM,
            )

            mom_cards: List[Dict[str, Any]] = []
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
                evaluation = evaluate_momentum_position(
                    symbol=sym,
                    live_price=live_p,
                    avg_cost=pos.get("avg_cost"),
                    technicals=tech,
                    quant_rating_result=q_res,
                    is_leveraged=is_lev,
                    conviction=conv,
                    pass1=pass1,
                )
                acct_plans = [
                    evaluate_pass3_account_execution(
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
                    for ap_in in pos.get("account_positions", [])
                ]

                acct_acks: Dict[int, AckEvaluation] = {}
                for ap in acct_plans:
                    ack_row = active_mom_acct_acks.get((sym, ap.account_id))
                    if ack_row is None and len(acct_plans) == 1:
                        # Gracefully recognize pre-Part-2 symbol-level acknowledgement for single-account holdings
                        ack_row = active_mom_acct_acks.get((sym, None))
                    acct_acks[ap.account_id] = evaluate_acknowledgement_state(
                        ack_row=ack_row,
                        current_rule_name=ap.rule_name,
                        current_trigger_price=ap.trigger_price,
                    )

                card_priority = (
                    min(
                        (ap.priority for ap in acct_plans),
                        key=lambda p: PRIORITY_SORT_ORDER.get(p, 9),
                    )
                    if acct_plans
                    else evaluation.priority
                )
                all_placed = bool(acct_acks) and all(a.status == ACK_ACTIVE for a in acct_acks.values())
                any_needs_update = any(a.status == ACK_NEEDS_UPDATE for a in acct_acks.values())

                mom_cards.append(
                    {
                        "symbol": sym,
                        "pos": pos,
                        "quote": quote,
                        "quant": q_res,
                        "fund": f_snap,
                        "tech": tech,
                        "eval": evaluation,
                        "pass1": pass1,
                        "pass2": pass2,
                        "acct_plans": acct_plans,
                        "acct_acks": acct_acks,
                        "priority": card_priority,
                        "all_placed": all_placed,
                        "any_needs_update": any_needs_update,
                    }
                )

            mom_cards.sort(
                key=lambda item: (
                    PRIORITY_SORT_ORDER.get(item["priority"], 9),
                    0 if item["any_needs_update"] else 1,
                    item["symbol"],
                )
            )

            active_mom_cards = [c for c in mom_cards if not c["all_placed"]]
            placed_mom_cards = [c for c in mom_cards if c["all_placed"]]

            m_urgent = sum(1 for c in active_mom_cards if c["priority"] == PRIORITY_URGENT)
            m_ratchet = sum(1 for c in active_mom_cards if c["priority"] == PRIORITY_OPPORTUNITY)
            m_active = sum(1 for c in active_mom_cards if c["priority"] == PRIORITY_ON_TRACK)
            m_placed = len(placed_mom_cards)

            if "mom_active_view" not in st.session_state:
                st.session_state["mom_active_view"] = "ALL_ACTIVE"
            active_mom_view = st.session_state["mom_active_view"]

            # Clickable Top Summary Filter Cards
            mp0, mp1, mp2, mp3, mp4 = st.columns(5)
            with mp0:
                if st.button(
                    f"📋 All Active ({len(active_mom_cards)})",
                    type="primary" if active_mom_view == "ALL_ACTIVE" else "secondary",
                    use_container_width=True,
                    key="mom_filter_all_active",
                ):
                    st.session_state["mom_active_view"] = "ALL_ACTIVE"
                    st.rerun()
            with mp1:
                if st.button(
                    f"🛡️ Urgent / Downside ({m_urgent})",
                    type="primary" if active_mom_view == PRIORITY_URGENT else "secondary",
                    use_container_width=True,
                    key="mom_filter_urgent",
                ):
                    st.session_state["mom_active_view"] = PRIORITY_URGENT
                    st.rerun()
            with mp2:
                if st.button(
                    f"🚀 Profit Ratchet ({m_ratchet})",
                    type="primary" if active_mom_view == PRIORITY_OPPORTUNITY else "secondary",
                    use_container_width=True,
                    key="mom_filter_ratchet",
                ):
                    st.session_state["mom_active_view"] = PRIORITY_OPPORTUNITY
                    st.rerun()
            with mp3:
                if st.button(
                    f"🛡️ Active Protection ({m_active})",
                    type="primary" if active_mom_view == PRIORITY_ON_TRACK else "secondary",
                    use_container_width=True,
                    key="mom_filter_active",
                ):
                    st.session_state["mom_active_view"] = PRIORITY_ON_TRACK
                    st.rerun()
            with mp4:
                if st.button(
                    f"✅ Orders Placed ({m_placed})",
                    type="primary" if active_mom_view == "PLACED" else "secondary",
                    use_container_width=True,
                    key="mom_filter_placed",
                ):
                    st.session_state["mom_active_view"] = "PLACED"
                    st.rerun()

            if m_placed > 0:
                _mr1, mr2 = st.columns([4.5, 1])
                with mr2:
                    if st.button("↩️ Reset Orders", use_container_width=True, key="mom_reset_all_acks"):
                        strategy_service.clear_all_bucket_acknowledgements(
                            current_user_id, BUCKET_MOMENTUM
                        )
                        st.session_state["mom_active_view"] = "ALL_ACTIVE"
                        st.rerun()

            if active_mom_view == "PLACED":
                visible_mom = placed_mom_cards
            elif active_mom_view == "ALL_ACTIVE":
                visible_mom = active_mom_cards
            else:
                visible_mom = [c for c in active_mom_cards if c["priority"] == active_mom_view]

            if not visible_mom:
                if active_mom_view == "ALL_ACTIVE" and m_placed > 0:
                    st.success(
                        f"🎉 Orders are placed at your broker for all **{len(momentum_symbols)}** Momentum holding(s)! "
                        "Click **✅ Orders Placed** above to inspect them, or they will automatically reappear if a stop/rule updates."
                    )
                else:
                    st.info("No Momentum holdings in this status group right now.")
            else:
                mom_sections = [
                    (PRIORITY_URGENT, "🛡️ Urgent / Downside Action Plan"),
                    (PRIORITY_OPPORTUNITY, "🚀 Profit Ratchet & Trailing Stops"),
                    (PRIORITY_ON_TRACK, "🛡️ Active Protection"),
                ]
                for prio_key, section_title in mom_sections:
                    group_items = [it for it in visible_mom if it["priority"] == prio_key]
                    if not group_items:
                        continue
                    st.markdown(f"#### {section_title} ({len(group_items)})")
                    for item in group_items:
                        sym = item["symbol"]
                        ev: MomentumEvaluation = item["eval"]
                        acct_plans: List[AccountExecutionPlan] = item["acct_plans"]
                        acct_acks: Dict[int, AckEvaluation] = item["acct_acks"]

                        q_r = item["quant"]
                        f_s = item.get("fund")
                        g_res = classify_security(
                            symbol=sym,
                            name=(q_r.name if q_r and q_r.name else item["pos"].get("description")),
                            asset_class=(q_r.asset_class if q_r else None),
                            sector_industry=(q_r.sector_industry if q_r else None),
                            market_cap=(q_r.market_cap if q_r else None),
                            summary_flags=(f_s.summary_risk_flags if f_s and f_s.is_available else None),
                            override=guardrail_overrides.get(sym),
                        )
                        _render_momentum_action_card(
                            pos=item["pos"],
                            quote=item["quote"],
                            quant_res=q_r,
                            tech=item["tech"],
                            evaluation=ev,
                            pass1=item["pass1"],
                            pass2=item["pass2"],
                            acct_plans=acct_plans,
                            acct_acks=acct_acks,
                            card_priority=item["priority"],
                            guardrail=g_res,
                            fund_snap=f_s,
                        )
                        _render_dismissible_conviction_review(sym, item["pass1"], key_prefix="mom")

                        # Per-Account Execution Rows when held in 2+ accounts
                        if len(acct_plans) > 1:
                            for ap in acct_plans:
                                ap_ack = acct_acks[ap.account_id]
                                ap_placed = ap_ack.status == ACK_ACTIVE
                                row_cls = "acct-done" if ap_placed else ("acct-urgent" if ap.priority == PRIORITY_URGENT else "")
                                ap_gain_txt = f"{ap.gain_pct:+.1f}%" if ap.gain_pct is not None else "—"
                                tax_lbl = _format_tax_label(ap.tax_treatment)
                                ap_upd_txt = (
                                    f' · <span class="action-badge changed">🔔 {html.escape(ap_ack.reason or "Update")}</span>'
                                    if ap_ack.status == ACK_NEEDS_UPDATE
                                    else ""
                                )
                                ac_left, ac_right = st.columns([3.4, 1.6])
                                with ac_left:
                                    st.markdown(
                                        "".join(
                                            [
                                                f'<div class="acct-exec-row {row_cls}">',
                                                '<div class="acct-exec-top">',
                                                f'<strong>{html.escape(ap.account_number)}</strong>',
                                                f'<span class="acct-tax-pill">{html.escape(tax_lbl)}</span>',
                                                f'<span>Shares: <strong>{html.escape(_fmt_qty(ap.quantity))}</strong></span>',
                                                f'<span>Avg Cost: <strong>{html.escape(_fmt_currency(ap.avg_cost))}</strong></span>',
                                                f'<span>P/L: <strong>{html.escape(ap_gain_txt)}</strong></span>',
                                                ap_upd_txt,
                                                "</div>",
                                                f'<div class="acct-exec-order"><strong>{html.escape(ap.order_type)}:</strong> {html.escape(ap.recommended_order_summary)}</div>',
                                                "</div>",
                                            ]
                                        ),
                                        unsafe_allow_html=True,
                                    )
                                with ac_right:
                                    if ap_placed:
                                        if st.button(
                                            f"↩️ Undo ({ap.account_number})",
                                            key=f"mom_acct_undo_{sym}_{ap.account_id}",
                                            use_container_width=True,
                                        ):
                                            strategy_service.clear_acknowledged_action(
                                                current_user_id,
                                                sym,
                                                BUCKET_MOMENTUM,
                                                account_id=ap.account_id,
                                            )
                                            st.rerun()
                                    else:
                                        if st.button(
                                            f"✅ Confirm ({ap.account_number})",
                                            type="primary",
                                            key=f"mom_acct_confirm_{sym}_{ap.account_id}",
                                            use_container_width=True,
                                        ):
                                            strategy_service.mark_action_acknowledged(
                                                user_id=current_user_id,
                                                symbol=sym,
                                                bucket=BUCKET_MOMENTUM,
                                                action_type="ORDER_PLACED",
                                                rule_name=ap.rule_name,
                                                recommended_price=ap.trigger_price,
                                                details=f"[{ap.account_number}] {ap.recommended_order_summary}",
                                                snooze_days=DEFAULT_REVIEW_SNOOZE_DAYS,
                                                account_id=ap.account_id,
                                            )
                                            st.rerun()

                            m_btn2, m_btn3, m_btn4, _m_sp = st.columns([1.0, 1.25, 1.3, 2.45])
                            with m_btn2:
                                if st.button(
                                    "🔎 Details",
                                    key=f"mom_detail_{sym}",
                                    use_container_width=True,
                                ):
                                    st.session_state["selected_detail_symbol"] = sym
                                    st.query_params["symbol"] = sym
                                    st.switch_page("pages/6_Stock_Detail.py")
                            with m_btn3:
                                if st.button(
                                    "🏛️ Core",
                                    key=f"mom_to_core_{sym}",
                                    use_container_width=True,
                                ):
                                    strategy_service.set_user_category(current_user_id, sym, BUCKET_CORE)
                                    st.session_state["portfolio_flash_msg"] = (
                                        f"Moved **{sym}** from Momentum → Core."
                                    )
                                    st.rerun()
                            with m_btn4:
                                if st.button(
                                    "🔒 Do Not Trade",
                                    key=f"mom_to_dnt_{sym}",
                                    use_container_width=True,
                                ):
                                    strategy_service.set_user_category(current_user_id, sym, BUCKET_DO_NOT_TRADE)
                                    st.session_state["portfolio_flash_msg"] = (
                                        f"Moved **{sym}** from Momentum → Do Not Trade."
                                    )
                                    st.rerun()
                        else:
                            # Single-account clean footer tied to its account_id
                            single_ap = acct_plans[0] if acct_plans else None
                            single_acct_id = single_ap.account_id if single_ap else None
                            single_ack = (
                                acct_acks.get(single_acct_id, AckEvaluation(status="UNREVIEWED"))
                                if single_acct_id is not None
                                else AckEvaluation(status="UNREVIEWED")
                            )
                            was_placed = single_ack.status == ACK_ACTIVE
                            m_btn1, m_btn2, m_btn3, m_btn4, m_meta = st.columns([2.0, 0.9, 1.1, 1.25, 1.15])
                            with m_btn1:
                                if was_placed:
                                    if st.button(
                                        f"↩️ Undo Order Placed ({single_ack.acknowledged_at_et_str[:10]})",
                                        key=f"mom_order_undo_{sym}",
                                        use_container_width=True,
                                    ):
                                        strategy_service.clear_acknowledged_action(
                                            current_user_id,
                                            sym,
                                            BUCKET_MOMENTUM,
                                            account_id=single_acct_id,
                                        )
                                        # Also clear any legacy symbol-level row if present
                                        strategy_service.clear_acknowledged_action(
                                            current_user_id, sym, BUCKET_MOMENTUM
                                        )
                                        st.rerun()
                                else:
                                    if st.button(
                                        "✅ Confirm Order Placed at Broker",
                                        type="primary",
                                        key=f"mom_order_confirm_{sym}",
                                        use_container_width=True,
                                    ):
                                        strategy_service.mark_action_acknowledged(
                                            user_id=current_user_id,
                                            symbol=sym,
                                            bucket=BUCKET_MOMENTUM,
                                            action_type="ORDER_PLACED",
                                            rule_name=single_ap.rule_name if single_ap else ev.rule_name,
                                            recommended_price=single_ap.trigger_price if single_ap else ev.trigger_price,
                                            details=single_ap.recommended_order_summary if single_ap else ev.recommended_order_summary,
                                            snooze_days=DEFAULT_REVIEW_SNOOZE_DAYS,
                                            account_id=single_acct_id,
                                        )
                                        st.rerun()
                            with m_btn2:
                                if st.button(
                                    "🔎 Details",
                                    key=f"mom_detail_{sym}",
                                    use_container_width=True,
                                ):
                                    st.session_state["selected_detail_symbol"] = sym
                                    st.query_params["symbol"] = sym
                                    st.switch_page("pages/6_Stock_Detail.py")
                            with m_btn3:
                                if st.button(
                                    "🏛️ Core",
                                    key=f"mom_to_core_{sym}",
                                    use_container_width=True,
                                ):
                                    strategy_service.set_user_category(current_user_id, sym, BUCKET_CORE)
                                    st.session_state["portfolio_flash_msg"] = (
                                        f"Moved **{sym}** from Momentum → Core."
                                    )
                                    st.rerun()
                            with m_btn4:
                                if st.button(
                                    "🔒 Do Not Trade",
                                    key=f"mom_to_dnt_{sym}",
                                    use_container_width=True,
                                ):
                                    strategy_service.set_user_category(current_user_id, sym, BUCKET_DO_NOT_TRADE)
                                    st.session_state["portfolio_flash_msg"] = (
                                        f"Moved **{sym}** from Momentum → Do Not Trade."
                                    )
                                    st.rerun()
                            with m_meta:
                                if was_placed:
                                    st.caption(f"✅ Placed: {single_ack.acknowledged_at_et_str}")
                        st.markdown("")

    # ==========================================================
    # Tab 4: Do Not Trade (Quiet Wheel / Untouchable Holdings)
    # ==========================================================
    elif active_tab == "DO_NOT_TRADE":
        st.subheader("🔒 Do Not Trade — Wheel Strategy & Long-Term Untouchable Holds")
        st.caption(
            "Positions held intentionally outside active trading rules (e.g., Wheel Strategy / covered calls, "
            "or 5–10 year high-risk/high-reward holds). Zero stops, zero trade triggers, and excluded from the Action Center."
        )
        if not do_not_trade_symbols:
            st.info(
                "No holdings are assigned to **🔒 Do Not Trade** yet. Assign tickers from the **📋 All Holdings** tab "
                "(Inbox or **⚙️ Bulk Manage Buckets & Convictions**) or from any **🔎 Stock Detail** page."
            )
        else:
            for sym in sorted(do_not_trade_symbols):
                pos = agg_equities[sym]
                quote = live_quotes.get(sym)
                q_res = quant_ratings.get(sym)
                qty = pos["total_quantity"]
                avg_cost = pos.get("avg_cost")
                total_basis = pos["total_basis"] if pos.get("has_basis") else None
                accounts_list = pos.get("accounts") or []
                accounts_str = (
                    f"Account: {accounts_list[0]}"
                    if len(accounts_list) == 1
                    else f"Accounts ({len(accounts_list)}): {', '.join(accounts_list)}"
                )
                price_str = format_price_cell(quote)
                ts_str = format_fetched_cell(quote)
                mv_str = format_market_value_cell(qty, quote)
                pl_str = _compute_pl_display(qty, total_basis, quote)
                quant_cls, quant_badge_text = classify_quant_rating(q_res)
                g_res = classify_security(
                    symbol=sym,
                    name=(q_res.name if q_res and q_res.name else pos.get("description")),
                    asset_class=(q_res.asset_class if q_res else None),
                    sector_industry=(q_res.sector_industry if q_res else None),
                    market_cap=(q_res.market_cap if q_res else None),
                    override=guardrail_overrides.get(sym),
                )
                g_html = _build_guardrail_badges_html(g_res)
                note_txt = user_notes_map.get(sym, "")
                note_html = (
                    f'<div class="action-plan-box"><div class="action-plan-title">📝 Personal Note</div>'
                    f"<div>{html.escape(note_txt)}</div></div>"
                    if note_txt
                    else ""
                )
                daily_html = ""
                if quote is not None and quote.is_available and quote.daily_change_pct is not None:
                    d_cls = "action-card-delta-pos" if quote.daily_change_pct >= 0 else "action-card-delta-neg"
                    daily_html = f'<span class="{d_cls}">{quote.daily_change_pct:+.2f}% today</span>'

                dnt_html = "".join(
                    [
                        '<div class="action-card">',
                        '<div class="action-card-top">',
                        '<div class="action-card-ident">',
                        '<div class="action-card-title-row">',
                        f'<span class="action-card-symbol">{html.escape(sym)}</span>',
                        '<span class="action-badge dnt">🔒 Do Not Trade · No Triggers</span>',
                        f'<span class="action-badge {quant_cls}">{html.escape(quant_badge_text)}</span>',
                        g_html,
                        "</div>",
                        f'<div class="action-card-desc">{html.escape(pos.get("description") or "")}</div>',
                        "</div>",
                        '<div class="action-card-price-box">',
                        f'<span class="action-card-price">{html.escape(price_str)}</span>',
                        daily_html,
                        f'<div class="action-card-ts">Fetched: {html.escape(ts_str)}</div>',
                        "</div>",
                        "</div>",
                        '<div class="action-meta-strip">',
                        f'<span class="action-meta-item">Total Shares: <strong>{html.escape(_fmt_qty(qty))}</strong></span>',
                        f'<span class="action-meta-item">Wtd Avg Cost: <strong>{html.escape(_fmt_currency(avg_cost))}</strong></span>',
                        f'<span class="action-meta-item">Mkt Value: <strong>{html.escape(mv_str)}</strong></span>',
                        f'<span class="action-meta-item">Total P/L: <strong>{html.escape(pl_str)}</strong></span>',
                        f'<span class="action-meta-item action-meta-muted">{html.escape(accounts_str)}</span>',
                        "</div>",
                        note_html,
                        "</div>",
                    ]
                )
                st.markdown(dnt_html, unsafe_allow_html=True)
                d_b1, d_b2, d_b3, _d_sp = st.columns([1.2, 1.4, 1.5, 2.5])
                with d_b1:
                    if st.button("🔎 Details & Notes", key=f"dnt_detail_{sym}", use_container_width=True):
                        st.session_state["selected_detail_symbol"] = sym
                        st.query_params["symbol"] = sym
                        st.switch_page("pages/6_Stock_Detail.py")
                with d_b2:
                    if st.button("🏛️ Move to Core", key=f"dnt_to_core_{sym}", use_container_width=True):
                        strategy_service.set_user_category(current_user_id, sym, BUCKET_CORE)
                        st.session_state["portfolio_flash_msg"] = f"Moved **{sym}** from Do Not Trade → Core."
                        st.rerun()
                with d_b3:
                    if st.button("🚀 Move to Momentum", key=f"dnt_to_mom_{sym}", use_container_width=True):
                        strategy_service.set_user_category(current_user_id, sym, BUCKET_MOMENTUM)
                        st.session_state["portfolio_flash_msg"] = f"Moved **{sym}** from Do Not Trade → Momentum."
                        st.rerun()
                st.markdown("")

    # ==========================================================
    # Tab 5: Dedicated Options Holdings
    # ==========================================================
    elif active_tab == "OPTIONS":
        st.subheader("📜 Options Holdings")
        if option_rows:
            st.info(
                f"ℹ️ Prices are based on value at time of upload ({snapshot_label}). "
                "Live pricing coming in the future."
            )
            option_table_rows = [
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
                for row in option_rows
            ]
            st.dataframe(pd.DataFrame(option_table_rows), use_container_width=True, hide_index=True)
        else:
            st.info("No open option positions in your uploaded portfolio.")

except Exception as exc:
    st.error(f"An error occurred: {exc}")
finally:
    session.close()

st.markdown("---")
st.caption("Tactical Portfolio Engine v1.0.0")
