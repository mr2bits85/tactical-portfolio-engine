"""
Tactical Portfolio Engine - Deploy Capital & Watchlist
2-Tab Stateful Architecture:
1. 💰 Deploy Capital:
   - Ranks Portfolio Holdings (auto targets), Watchlist-only stocks (manual override or auto),
     and stocks in BOTH Portfolio & Watchlist with non-overlapping manual target(s)
     (evaluated strictly on the manual target(s) so there is zero overlap).
   - Tracks BOTH ⬇️ Pullback / Support Entries AND ⬆️ Confirmation / Breakout Entries
     (with a tight +5% / 1xATR breakout chase cap).
   - Integrates per-account Cash (SPAXX) balances and 2-tranche share sizing with
     one-click staging to After-Hours Gameplan.
2. ⭐ Watchlist:
   - Individual Portfolio-style cards for every watched ticker (Alphabetical A→Z default
     with toggle to Most Actionable / Score).
   - Shows 💼 In Portfolio badge for held tickers, live price/Quant/Pass 1/Pass 2 metrics,
     both Pullback & Breakout targets, 2.0% manual-vs-auto proximity warning banner,
     inline target editor (Edit & Reset to Auto), and inline Remove button.
"""
import html
import math
import os
import sys
from typing import Any, Dict, List, Optional, Tuple

import pandas as pd
import streamlit as st
from sqlalchemy import select

sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from auth import get_current_user, get_or_create_user_record
from csv_parser import ASSET_CASH, ASSET_EQUITY
from database import SessionLocal
from fundamentals_service import (
    DEFAULT_FUNDAMENTALS_TTL_HOURS,
    MAX_UNCACHED_BATCH,
    FundamentalsService,
    resolve_target_price,
)
from market_breadth_service import MarketBreadthService
from market_data_service import DEFAULT_MAX_AGE_MINUTES, MarketDataService, PriceQuote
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
    ENTRY_TYPE_BREAKOUT,
    NEAR_BUY_ZONE_DEFAULT_PCT,
    OPP_GROUP_EXCLUDED,
    OPP_GROUP_EXTENDED,
    OPP_GROUP_IN_ZONE,
    OPP_GROUP_NEAR_ZONE,
    QUALITY_STRONG,
    QUALITY_WEAK,
    BuyOpportunityEvaluation,
    ManualTargetProximityResult,
    Pass1QualityResult,
    Pass2TechnicalResult,
    PortfolioStrategyService,
    check_manual_target_proximity,
    classify_quant_rating,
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
from session_cache import get_cached_market_regime, get_cached_technicals
from ui_components import (
    escape_md_dollars,
    format_fetched_cell,
    format_price_cell,
    render_deploy_breadth_banner,
    render_sidebar,
    render_wiki_link_button,
)

SOURCE_WATCHLIST_CUSTOM = "Watchlist (Custom)"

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


def _build_tranche_text(opp: BuyOpportunityEvaluation, cash_amount: float) -> str:
    """Build crisp 2-tranche sizing guidance for Pullback or Breakout entries."""
    if cash_amount <= 0 or opp.live_price is None or opp.live_price <= 0:
        return opp.summary_note

    half_cash = cash_amount / 2.0
    if opp.group == OPP_GROUP_IN_ZONE:
        entry_1 = opp.live_price
        sh_1 = max(0, int(math.floor(half_cash / entry_1)))
        if opp.entry_type == ENTRY_TYPE_BREAKOUT:
            brk_p = opp.confirm_entry_price or entry_1
            sh_2 = max(0, int(math.floor(half_cash / brk_p))) if brk_p > 0 else sh_1
            if sh_1 >= 1:
                return (
                    f"⬆️ Breakout Confirmed (+{opp.distance_to_zone_pct or 0.0:.1f}% above ${brk_p:,.2f})  ·  "
                    f"Tranche 1 (50% = ${half_cash:,.0f}): ~{sh_1:,} sh @ ~${entry_1:,.2f}  ·  "
                    f"Tranche 2 (50%): reserve ~{sh_2:,} sh on retest near ${brk_p:,.2f}"
                )
            return f"⬆️ Breakout Confirmed (+{opp.distance_to_zone_pct or 0.0:.1f}% above ${brk_p:,.2f}) — scale in 2 tranches"

        entry_2 = (
            opp.buy_zone_low
            if (opp.buy_zone_low is not None and opp.buy_zone_low > 0)
            else (opp.custom_buy_target or entry_1)
        )
        sh_2 = max(0, int(math.floor(half_cash / entry_2))) if entry_2 > 0 else sh_1
        if sh_1 >= 1:
            return (
                f"Tranche 1 (50% = ${half_cash:,.0f}): ~{sh_1:,} sh @ ~${entry_1:,.2f} now  ·  "
                f"Tranche 2 (50% = ${half_cash:,.0f}): reserve ~{sh_2:,} sh near ${entry_2:,.2f}"
            )
        tot_sh = cash_amount / entry_1
        return f"${cash_amount:,.0f} buys ~{tot_sh:.2f} sh @ ~${entry_1:,.2f} (split into 2 tranches near ${entry_2:,.2f})"

    # Near Entry (Pullback or Breakout)
    alert_p = opp.alert_price or opp.buy_zone_high or opp.confirm_entry_price or opp.live_price
    sh_1 = max(0, int(math.floor(half_cash / alert_p))) if alert_p > 0 else 0
    win_lbl = f"{opp.effective_near_window_pct:.1f}%{' (1.5×ATR)' if opp.atr_expanded else ''}"

    if opp.entry_type == ENTRY_TYPE_BREAKOUT:
        dist_txt = f"{abs(opp.distance_to_zone_pct or 0.0):.1f}% below Breakout"
        if sh_1 >= 1:
            return (
                f"🔔 Set Fidelity Breakout Alert at ${alert_p:,.2f} ({dist_txt}; {win_lbl} window)  ·  "
                f"On breakout: Tranche 1 ~{sh_1:,} sh (${half_cash:,.0f}), reserve Tranche 2 on retest"
            )
        return f"🔔 Set Fidelity Breakout Alert at ${alert_p:,.2f} ({dist_txt}; {win_lbl} window)"

    low_p = opp.buy_zone_low if (opp.buy_zone_low is not None and opp.buy_zone_low > 0) else alert_p
    sh_2 = max(0, int(math.floor(half_cash / low_p))) if low_p > 0 else 0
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
        if opp.entry_type == ENTRY_TYPE_BREAKOUT:
            brk_str = _fmt_currency(opp.confirm_entry_price)
            if sh_1 >= 1:
                return (
                    f"{acct_prefix}Breakout above {brk_str}: Buy Tranche 1 (~{sh_1:,} sh / ${half_cash:,.0f}) "
                    "after 10:00 AM; hold Tranche 2 on retest"
                )
            return f"{acct_prefix}Breakout confirmed above {brk_str} — scale in 2 tranches"

        low_str = _fmt_currency(opp.buy_zone_low or opp.custom_buy_target)
        if sh_1 >= 1:
            return (
                f"{acct_prefix}Buy Tranche 1 (~{sh_1:,} sh / ${half_cash:,.0f}) in Buy Zone "
                f"after 10:00 AM; hold Tranche 2 near {low_str}"
            )
        return f"{acct_prefix}Scale into Buy Zone ({_fmt_currency(opp.buy_zone_low)}–{_fmt_currency(opp.buy_zone_high)}) in 2 tranches"

    alert_p = opp.alert_price or opp.buy_zone_high or opp.confirm_entry_price
    if opp.entry_type == ENTRY_TYPE_BREAKOUT:
        return f"{acct_prefix}Set Fidelity Breakout Alert at {_fmt_currency(alert_p)} ({opp.confirm_entry_label})"
    return f"{acct_prefix}Set Fidelity Price Alert at {_fmt_currency(alert_p)} (approaching Buy Zone)"


def _fmt_source_badge(source: str) -> str:
    """Return a clear badge label distinguishing Core, Momentum, Watchlist, and Watchlist (Custom)."""
    if source == BUCKET_CORE:
        return "🏛️ Core Holding"
    if source == BUCKET_MOMENTUM:
        return "🚀 Momentum Holding"
    if source == SOURCE_WATCHLIST_CUSTOM:
        return "⭐ Watchlist · Custom Target"
    return "⭐ Watchlist"


def _render_add_watchlist_form(
    strategy_service: PortfolioStrategyService,
    current_user_id: int,
    form_key: str,
) -> None:
    """Symbol-only Add-to-Watchlist form shared across Deploy Capital and Watchlist tabs."""
    with st.form(form_key, clear_on_submit=True):
        w_c1, w_c2 = st.columns([4.4, 1.2])
        with w_c1:
            wl_input = st.text_input(
                "Add Ticker(s) to Watchlist",
                placeholder="Add ticker(s) to Watchlist (e.g., MSFT, AVGO, PLTR)...",
                label_visibility="collapsed",
            )
        with w_c2:
            if st.form_submit_button("⭐ Add to Watchlist", type="primary", use_container_width=True):
                raw_syms = [
                    s.strip().upper()
                    for s in (wl_input or "").replace(" ", ",").split(",")
                    if s.strip()
                ]
                if raw_syms:
                    for s_add in raw_syms:
                        strategy_service.add_to_watchlist(current_user_id, s_add)
                    st.session_state["deploy_capital_flash"] = (
                        f"⭐ Added **{', '.join(raw_syms)}** to your Watchlist."
                    )
                    st.rerun()
                else:
                    st.warning("Enter at least one ticker symbol.")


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
    """Render a flat-HTML Deploy Capital opportunity card supporting Pullback & Breakout entries."""
    sym = opp.symbol
    score = opp.total_score
    score_cls = "opp-score-high" if score >= 75 else ("opp-score-mid" if score >= 55 else "opp-score-low")
    src_cls = (
        "src-core"
        if opp.source == BUCKET_CORE
        else (
            "src-momentum"
            if opp.source == BUCKET_MOMENTUM
            else ("src-custom" if opp.source == SOURCE_WATCHLIST_CUSTOM else "")
        )
    )
    src_badge_txt = _fmt_source_badge(opp.source)
    card_prio_cls = "priority-opportunity" if opp.group == OPP_GROUP_IN_ZONE else "priority-on-track"

    if opp.entry_type == ENTRY_TYPE_BREAKOUT:
        entry_badge_txt = "⬆️ Breakout Confirmed" if opp.group == OPP_GROUP_IN_ZONE else "⬆️ Near Breakout"
        entry_badge_cls = "entry-breakout"
    else:
        entry_badge_txt = "⬇️ Support Pullback" if opp.group == OPP_GROUP_IN_ZONE else "⬇️ Near Pullback"
        entry_badge_cls = "entry-pullback"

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
        b_cls = f"guardrail-t{guardrail.risk_tier}" if guardrail.risk_tier in (1, 2, 3) else "guardrail-t3"
        guard_html = " ".join(
            f'<span class="action-badge {b_cls}">{html.escape(b)}</span>'
            for b in guardrail.badges[:2]
        )

    # Box 2: Pullback / Support Entry
    if opp.custom_buy_target is not None:
        buy_val = _fmt_currency(opp.custom_buy_target)
        buy_sub = "✏️ Custom Pullback Target"
    elif opp.buy_zone_low is not None and opp.buy_zone_high is not None:
        buy_val = f"${opp.buy_zone_low:,.2f} – ${opp.buy_zone_high:,.2f}"
        buy_sub = opp.buy_zone_label
    else:
        buy_val = "—"
        buy_sub = "No pullback target"

    # Box 3: Confirmation / Breakout Entry (when present) OR Structural Floor
    if opp.confirm_entry_price is not None:
        box3_cls = "zone-box zone-confirm"
        box3_label = (
            "⬆️ Breakout Entry (Active)"
            if (opp.entry_type == ENTRY_TYPE_BREAKOUT and opp.group == OPP_GROUP_IN_ZONE)
            else "⬆️ Confirmation / Breakout"
        )
        box3_val = _fmt_currency(opp.confirm_entry_price)
        box3_sub = (
            f"✏️ Custom · Chase cap +{opp.breakout_chase_window_pct:.0f}%"
            if opp.custom_breakout_target is not None
            else f"{opp.confirm_entry_label} (Floor: {_fmt_currency(opp.structural_floor)})"
        )
    else:
        box3_cls = "zone-box zone-floor-awareness"
        box3_label = "Structural Floor"
        box3_val = _fmt_currency(opp.structural_floor)
        box3_sub = opp.structural_floor_label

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
            f'<span class="action-badge {entry_badge_cls}">{html.escape(entry_badge_txt)}</span>',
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
            f'<span class="zone-box-label">{"🟢 Pullback / Support (Active)" if (opp.entry_type != ENTRY_TYPE_BREAKOUT and opp.group == OPP_GROUP_IN_ZONE) else "⬇️ Pullback / Support"}</span>',
            f'<span class="zone-box-value">{html.escape(buy_val)}</span>',
            f'<span class="zone-box-sub">{html.escape(buy_sub)}</span>',
            "</div>",
            f'<div class="{box3_cls}">',
            f'<span class="zone-box-label">{html.escape(box3_label)}</span>',
            f'<span class="zone-box-value">{html.escape(box3_val)}</span>',
            f'<span class="zone-box-sub">{html.escape(box3_sub)}</span>',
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


def _render_watchlist_card(
    rec: Dict[str, Any],
    is_in_portfolio: bool,
    custom_buy: Optional[float],
    custom_breakout: Optional[float],
    proximity: ManualTargetProximityResult,
) -> None:
    """Render an individual Portfolio-style Watchlist card with both Pullback & Breakout targets."""
    sym = rec["symbol"]
    opp: BuyOpportunityEvaluation = rec["opp"]
    quote: Optional[PriceQuote] = rec["quote"]
    quant_res: Optional[QuantRatingResult] = rec["quant"]
    pass1: Pass1QualityResult = rec["pass1"]
    pass2: Pass2TechnicalResult = rec["pass2"]
    guardrail: SecurityGuardrailResult = rec["guardrail"]
    target_price: Optional[float] = rec["target_price"]
    target_source_lbl: str = rec["target_source_lbl"]
    description: str = rec["description"]

    score = opp.total_score
    score_cls = "opp-score-high" if score >= 75 else ("opp-score-mid" if score >= 55 else "opp-score-low")

    if opp.group == OPP_GROUP_IN_ZONE:
        card_prio_cls = "priority-opportunity"
        status_cls = "opportunity"
        status_txt = "🟢 Breakout Confirmed" if opp.entry_type == ENTRY_TYPE_BREAKOUT else "🟢 In Buy Zone"
    elif opp.group == OPP_GROUP_NEAR_ZONE:
        card_prio_cls = "priority-on-track"
        status_cls = "on-track"
        status_txt = "🟡 Near Breakout" if opp.entry_type == ENTRY_TYPE_BREAKOUT else "🟡 Near Buy Zone"
    elif opp.group == OPP_GROUP_EXCLUDED:
        card_prio_cls = "priority-urgent"
        status_cls = "urgent"
        status_txt = "🚫 Excluded"
    else:
        card_prio_cls = "priority-on-track"
        status_cls = "dnt"
        status_txt = "⚪ Waiting / Extended"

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

    in_port_html = (
        '<span class="opp-source-pill src-in-portfolio">💼 In Portfolio</span>'
        if is_in_portfolio
        else ""
    )
    guard_html = ""
    if guardrail.is_flagged:
        b_cls = f"guardrail-t{guardrail.risk_tier}" if guardrail.risk_tier in (1, 2, 3) else "guardrail-t3"
        guard_html = " ".join(
            f'<span class="action-badge {b_cls}">{html.escape(b)}</span>'
            for b in guardrail.badges[:2]
        )

    prox_html = ""
    if proximity.has_notice:
        prox_lines = "<br/>".join(f"ℹ️ {html.escape(n)}" for n in proximity.notices)
        prox_html = f'<div class="watchlist-proximity-banner">{prox_lines}</div>'

    # Pullback / Support Box
    auto_buy_ref = (
        f"${pass2.buy_zone_low:,.2f}–${pass2.buy_zone_high:,.2f}"
        if (pass2.buy_zone_low is not None and pass2.buy_zone_high is not None)
        else "—"
    )
    if custom_buy is not None:
        pb_val = _fmt_currency(custom_buy)
        pb_sub = f"✏️ Custom · Auto ref: {auto_buy_ref}"
    elif pass2.buy_zone_low is not None and pass2.buy_zone_high is not None:
        pb_val = auto_buy_ref
        pb_sub = f"🤖 Auto · {pass2.buy_zone_label}"
    else:
        pb_val = "—"
        pb_sub = "Unavailable"

    # Confirmation / Breakout Box
    auto_brk_ref = (
        f"{_fmt_currency(pass2.confirm_add_price)} ({pass2.confirm_add_label})"
        if pass2.confirm_add_price is not None
        else "None (uptrend)"
    )
    if custom_breakout is not None:
        brk_val = _fmt_currency(custom_breakout)
        brk_sub = f"✏️ Custom · Auto ref: {auto_brk_ref}"
    elif pass2.confirm_add_price is not None:
        brk_val = _fmt_currency(pass2.confirm_add_price)
        brk_sub = f"🤖 Auto · {pass2.confirm_add_label}"
    else:
        brk_val = "—"
        brk_sub = "Not needed (healthy uptrend)"

    tgt_val = _fmt_currency(target_price) if target_price is not None else "—"
    tgt_sub = (
        f"{opp.capped_upside_pct:+.1f}% vs live ({target_source_lbl})"
        if opp.capped_upside_pct is not None
        else "No Wall Street target"
    )

    score_pill_html = (
        f'<span class="opp-score-pill {score_cls}">Score {score:.0f}/100 · Q {opp.quality_score:.0f}/60 · P {opp.price_score:.0f}/40</span>'
        if opp.group != OPP_GROUP_EXCLUDED
        else ""
    )

    card_html = "".join(
        [
            f'<div class="action-card {card_prio_cls}">',
            '<div class="action-card-top">',
            '<div class="action-card-ident">',
            '<div class="action-card-title-row">',
            f'<span class="action-card-symbol">{html.escape(sym)}</span>',
            f'<span class="action-badge {status_cls}">{html.escape(status_txt)}</span>',
            in_port_html,
            score_pill_html,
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
            prox_html,
            '<div class="zone-strip">',
            '<div class="zone-box zone-current">',
            '<span class="zone-box-label">Current Status</span>',
            f'<span class="zone-box-value">{html.escape(price_str)}</span>',
            f'<span class="zone-box-sub">{html.escape(opp.summary_note)}</span>',
            "</div>",
            '<div class="zone-box zone-buy">',
            '<span class="zone-box-label">⬇️ Pullback / Support Entry</span>',
            f'<span class="zone-box-value">{html.escape(pb_val)}</span>',
            f'<span class="zone-box-sub">{html.escape(pb_sub)}</span>',
            "</div>",
            '<div class="zone-box zone-confirm">',
            '<span class="zone-box-label">⬆️ Confirmation / Breakout</span>',
            f'<span class="zone-box-value">{html.escape(brk_val)}</span>',
            f'<span class="zone-box-sub">{html.escape(brk_sub)}</span>',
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

hdr_col, ref_col, disc_col, guide_col = st.columns([3.2, 1.0, 0.95, 0.85])
with hdr_col:
    st.title("💰 Deploy Capital & Watchlist")
    st.caption(
        "Ranks **Current Holdings + Personal Watchlist** on **Stock Quality (60 pts) + Price/Entry (40 pts)** "
        "across both **⬇️ Pullback / Support** and **⬆️ Confirmation / Breakout** setups. "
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
with guide_col:
    st.write("")
    render_wiki_link_button("deploy_capital", key="deploy_capital_wiki_btn")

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

    # 2. Load Watchlist Targets (Pullback + Breakout overrides), Buckets, Convictions & Thesis Decisions
    watchlist_targets: Dict[str, Tuple[Optional[float], Optional[float]]] = (
        strategy_service.get_user_watchlist_targets(current_user_id)
    )
    user_categories = strategy_service.get_user_categories(current_user_id)
    user_convictions = strategy_service.get_all_user_convictions(current_user_id)
    user_thesis_decisions = strategy_service.get_all_user_thesis_decisions(current_user_id)

    # Stateful 2-Tab Navigation (never snaps back to Tab 1 on target edits or add/remove!)
    if "deploy_active_tab" not in st.session_state:
        st.session_state["deploy_active_tab"] = "DEPLOY"
    active_tab = st.session_state["deploy_active_tab"]
    if active_tab not in ("DEPLOY", "WATCHLIST"):
        active_tab = "DEPLOY"
        st.session_state["deploy_active_tab"] = "DEPLOY"

    tab_c1, tab_c2 = st.columns(2)
    with tab_c1:
        if st.button(
            "💰 Deploy Capital",
            type="primary" if active_tab == "DEPLOY" else "secondary",
            use_container_width=True,
            key="dc_nav_deploy",
        ):
            st.session_state["deploy_active_tab"] = "DEPLOY"
            st.rerun()
    with tab_c2:
        if st.button(
            f"⭐ Watchlist ({len(watchlist_targets)})",
            type="primary" if active_tab == "WATCHLIST" else "secondary",
            use_container_width=True,
            key="dc_nav_watchlist",
        ):
            st.session_state["deploy_active_tab"] = "WATCHLIST"
            st.rerun()
    st.markdown("---")

    # Determine full symbol universe needed across active tab (excluding TQQQ)
    portfolio_eval_syms = sorted(s for s in held_symbols_set if s not in DEDICATED_MANAGER_SYMBOLS)
    watchlist_syms = sorted(s for s in watchlist_targets.keys() if s not in DEDICATED_MANAGER_SYMBOLS)
    all_universe_syms = sorted(set(portfolio_eval_syms) | set(watchlist_syms))

    # Shared cached data load (only fetches symbols actually needed)
    if all_universe_syms:
        quant_ratings = quant_service.get_ratings(all_universe_syms, broker_name="Fidelity")
        cached_fundamentals = fundamentals_service.get_fundamentals_batch(
            all_universe_syms,
            broker_name="Fidelity",
            auto_fetch_missing=False,
        )
        missing_fund_syms = [
            s for s in all_universe_syms
            if not (cached_fundamentals.get(s) and cached_fundamentals[s].is_available)
        ]
        needed_sector_etfs: List[str] = []
        for sym in all_universe_syms:
            f_s = cached_fundamentals.get(sym)
            q_s = quant_ratings.get(sym)
            etf = resolve_sector_etf(
                sector=f_s.sector if (f_s and f_s.is_available) else None,
                sector_industry=q_s.sector_industry if q_s else None,
            )
            if etf and etf not in needed_sector_etfs:
                needed_sector_etfs.append(etf)

        with st.spinner(f"⏳ Loading live quotes & indicators for {len(all_universe_syms)} security(ies)..."):
            market_regime = get_cached_market_regime(
                market_service,
                force_refresh=force_refresh_all,
                sector_etfs=needed_sector_etfs,
            )
            live_quotes = market_service.get_quotes(
                all_universe_syms,
                broker_name="Fidelity",
                force_refresh=force_refresh_all,
                auto_fetch_missing=True,
            )
            all_technicals = get_cached_technicals(
                market_service,
                all_universe_syms,
                live_quotes,
                force_refresh=force_refresh_all,
            )
    else:
        quant_ratings = {}
        cached_fundamentals = {}
        missing_fund_syms = []
        market_regime = None
        live_quotes = {}
        all_technicals = {}

    # Shared helper to compute per-symbol Pass 1, Pass 2, Guardrail, Target & Core thesis rule once
    def _build_symbol_context(sym: str, bucket_for_eval: str) -> Dict[str, Any]:
        quote = live_quotes.get(sym)
        live_p = quote.price if (quote is not None and quote.is_available) else None
        q_res = quant_ratings.get(sym)
        f_snap = cached_fundamentals.get(sym)
        tech = all_technicals.get(sym)
        conv = user_convictions.get(sym)
        bkt = user_categories.get(sym, BUCKET_UNASSIGNED)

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
            bucket=bucket_for_eval,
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
        return {
            "symbol": sym,
            "quote": quote,
            "live_price": live_p,
            "quant": q_res,
            "fundamentals": f_snap,
            "technicals": tech,
            "guardrail": g_res,
            "pass1": pass1,
            "pass2": pass2,
            "bucket": bkt,
            "thesis_rule_name": thesis_rule_name,
            "resolved_tgt": resolved_tgt,
            "description": desc,
        }

    # ==========================================================
    # TAB 1: 💰 DEPLOY CAPITAL
    # ==========================================================
    if active_tab == "DEPLOY":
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
                    "Near Entry Base % (min 1.5×ATR)",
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
                    help="Opportunities below this score move to the collapsed 'Below Score Threshold' table at the bottom.",
                )
            with g_c2:
                st.write("")
                enforce_quality_floor = st.checkbox(
                    f"Require Quality ≥ {int(DEPLOY_DEFAULT_MIN_QUALITY)}/60 (avoid value traps)",
                    value=True,
                    key="deploy_quality_floor_chk",
                    help="Prevents weak/lagging companies from slipping past the score cutoff purely because price dipped.",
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

        # Symbol-Only Quick Add to Watchlist
        _render_add_watchlist_form(strategy_service, current_user_id, form_key="deploy_add_watchlist_form")

        if not all_universe_syms:
            st.info(
                "No holdings or Watchlist tickers found yet. Add tickers above, star ideas from **🔍 Discovery**, "
                "or upload your Fidelity portfolio on **📤 Uploads**."
            )
            st.stop()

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
                    help=f"Rate-limited Yahoo Finance fundamentals pull (up to {MAX_UNCACHED_BATCH} tickers per click; cached {DEFAULT_FUNDAMENTALS_TTL_HOURS}h).",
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

        # Build zero-overlap evaluation candidate list:
        # 1. Portfolio holdings (evaluated on TPE auto targets)
        # 2. Watchlist-only tickers (evaluated on Watchlist targets: manual override else auto)
        # 3. In BOTH Portfolio & Watchlist with >= 1 NON-OVERLAPPING manual target -> extra "Watchlist (Custom)"
        #    entry evaluated strictly on the manual target(s) only!
        in_zone_items: List[Dict[str, Any]] = []
        near_zone_items: List[Dict[str, Any]] = []
        extended_items: List[Dict[str, Any]] = []
        excluded_items: List[Dict[str, Any]] = []

        def _append_evaluated(rec_key: str, ctx: Dict[str, Any], opp: BuyOpportunityEvaluation) -> None:
            record = {
                "record_key": rec_key,
                "symbol": ctx["symbol"],
                "opp": opp,
                "quote": ctx["quote"],
                "quant": ctx["quant"],
                "pass1": ctx["pass1"],
                "pass2": ctx["pass2"],
                "guardrail": ctx["guardrail"],
                "target_price": ctx["resolved_tgt"].target_price,
                "target_source_lbl": ctx["resolved_tgt"].source_label,
                "description": ctx["description"],
            }
            if opp.group == OPP_GROUP_IN_ZONE:
                in_zone_items.append(record)
            elif opp.group == OPP_GROUP_NEAR_ZONE:
                near_zone_items.append(record)
            elif opp.group == OPP_GROUP_EXTENDED:
                extended_items.append(record)
            else:
                excluded_items.append(
                    {"symbol": ctx["symbol"], "source": _fmt_source_badge(opp.source), "reason": opp.exclude_reason or "Excluded"}
                )

        for sym in all_universe_syms:
            is_held = sym in held_symbols_set
            is_wl = sym in watchlist_targets
            c_buy, c_brk = watchlist_targets.get(sym, (None, None))
            bkt = user_categories.get(sym, BUCKET_UNASSIGNED)
            port_source = (
                BUCKET_MOMENTUM
                if bkt == BUCKET_MOMENTUM
                else (BUCKET_DO_NOT_TRADE if bkt == BUCKET_DO_NOT_TRADE else BUCKET_CORE)
            )
            eval_bkt = BUCKET_MOMENTUM if (is_held and bkt == BUCKET_MOMENTUM) else BUCKET_CORE
            ctx = _build_symbol_context(sym, eval_bkt)
            g_res: SecurityGuardrailResult = ctx["guardrail"]

            # Apply Tier 2 / Tier 3 visibility filters
            if g_res.risk_tier == 2 and not include_tier2:
                excluded_items.append({"symbol": sym, "source": _fmt_source_badge(port_source if is_held else "Watchlist"), "reason": "Tier 2 Caution hidden by filter"})
                continue
            if g_res.risk_tier == 3 and not include_tier3:
                excluded_items.append({"symbol": sym, "source": _fmt_source_badge(port_source if is_held else "Watchlist"), "reason": "Tier 3 Info hidden by filter"})
                continue

            # --- Path A: Portfolio Holding (TPE auto targets) ---
            include_port = is_held and source_filter in (
                "All (Holdings + Watchlist)",
                "Current Holdings Only",
                "🏛️ Core Holdings",
                "🚀 Momentum Holdings",
            )
            if source_filter == "🏛️ Core Holdings" and port_source != BUCKET_CORE:
                include_port = False
            if source_filter == "🚀 Momentum Holdings" and port_source != BUCKET_MOMENTUM:
                include_port = False

            if include_port:
                opp_port = evaluate_buy_opportunity(
                    symbol=sym,
                    source=port_source,
                    live_price=ctx["live_price"],
                    technicals=ctx["technicals"],
                    pass1=ctx["pass1"],
                    pass2=ctx["pass2"],
                    quant_rating_result=ctx["quant"],
                    capped_upside_pct=ctx["resolved_tgt"].live_upside_pct,
                    custom_buy_target=None,
                    custom_breakout_target=None,
                    near_zone_pct=float(near_base_pct),
                    thesis_rule_name=ctx["thesis_rule_name"],
                    bucket=bkt,
                    risk_tier=g_res.risk_tier,
                    exclude_tier1=not include_tier1,
                )
                _append_evaluated(f"{sym}_port", ctx, opp_port)

            # --- Path B: Watchlist-Only (manual override if set, else TPE auto) ---
            if is_wl and not is_held and source_filter in ("All (Holdings + Watchlist)", "⭐ Watchlist Only"):
                opp_wl = evaluate_buy_opportunity(
                    symbol=sym,
                    source="Watchlist",
                    live_price=ctx["live_price"],
                    technicals=ctx["technicals"],
                    pass1=ctx["pass1"],
                    pass2=ctx["pass2"],
                    quant_rating_result=ctx["quant"],
                    capped_upside_pct=ctx["resolved_tgt"].live_upside_pct,
                    custom_buy_target=c_buy,
                    custom_breakout_target=c_brk,
                    near_zone_pct=float(near_base_pct),
                    risk_tier=g_res.risk_tier,
                    exclude_tier1=not include_tier1,
                )
                _append_evaluated(f"{sym}_wl", ctx, opp_wl)

            # --- Path C: In BOTH Portfolio & Watchlist ---
            if is_wl and is_held:
                if source_filter == "⭐ Watchlist Only":
                    # User explicitly filtered to Watchlist Only -> show their Watchlist view (manual override else auto)
                    opp_wl_only = evaluate_buy_opportunity(
                        symbol=sym,
                        source=SOURCE_WATCHLIST_CUSTOM if (c_buy is not None or c_brk is not None) else "Watchlist",
                        live_price=ctx["live_price"],
                        technicals=ctx["technicals"],
                        pass1=ctx["pass1"],
                        pass2=ctx["pass2"],
                        quant_rating_result=ctx["quant"],
                        capped_upside_pct=ctx["resolved_tgt"].live_upside_pct,
                        custom_buy_target=c_buy,
                        custom_breakout_target=c_brk,
                        near_zone_pct=float(near_base_pct),
                        risk_tier=g_res.risk_tier,
                        exclude_tier1=not include_tier1,
                    )
                    _append_evaluated(f"{sym}_wl_only", ctx, opp_wl_only)
                elif source_filter == "All (Holdings + Watchlist)" and (c_buy is not None or c_brk is not None):
                    # Evaluate ONLY non-overlapping manual target(s) so there is zero overlap with Portfolio auto entry
                    prox = check_manual_target_proximity(c_buy, c_brk, ctx["pass2"])
                    non_ov_buy = c_buy if (c_buy is not None and not prox.buy_overlaps_auto) else None
                    non_ov_brk = c_brk if (c_brk is not None and not prox.breakout_overlaps_auto) else None
                    if non_ov_buy is not None or non_ov_brk is not None:
                        opp_wl_custom = evaluate_buy_opportunity(
                            symbol=sym,
                            source=SOURCE_WATCHLIST_CUSTOM,
                            live_price=ctx["live_price"],
                            technicals=ctx["technicals"],
                            pass1=ctx["pass1"],
                            pass2=ctx["pass2"],
                            quant_rating_result=ctx["quant"],
                            capped_upside_pct=ctx["resolved_tgt"].live_upside_pct,
                            custom_buy_target=non_ov_buy,
                            custom_breakout_target=non_ov_brk,
                            near_zone_pct=float(near_base_pct),
                            risk_tier=g_res.risk_tier,
                            exclude_tier1=not include_tier1,
                            manual_targets_only=True,
                        )
                        _append_evaluated(f"{sym}_wl_custom", ctx, opp_wl_custom)

        # Rank & prune weak setups
        in_zone_items.sort(key=lambda x: (-x["opp"].total_score, x["symbol"], x["record_key"]))
        near_zone_items.sort(
            key=lambda x: (-x["opp"].total_score, abs(x["opp"].distance_to_zone_pct or 99.0), x["symbol"], x["record_key"])
        )
        extended_items.sort(key=lambda x: (-x["opp"].total_score, x["symbol"], x["record_key"]))

        eff_min_quality: Optional[float] = float(DEPLOY_DEFAULT_MIN_QUALITY) if enforce_quality_floor else None
        qual_in_zone: List[Dict[str, Any]] = []
        qual_near_zone: List[Dict[str, Any]] = []
        below_threshold_items: List[Dict[str, Any]] = []

        for rec in in_zone_items:
            ok, why = passes_deploy_quality_gate(rec["opp"], min_score=float(min_opp_score), min_quality=eff_min_quality)
            if ok:
                qual_in_zone.append(rec)
            else:
                grp_tag = "🟢 Breakout Confirmed" if rec["opp"].entry_type == ENTRY_TYPE_BREAKOUT else "🟢 In Buy Zone"
                below_threshold_items.append({**rec, "group_label": grp_tag, "filter_reason": why or "Below threshold"})

        for rec in near_zone_items:
            ok, why = passes_deploy_quality_gate(rec["opp"], min_score=float(min_opp_score), min_quality=eff_min_quality)
            if ok:
                qual_near_zone.append(rec)
            else:
                grp_tag = "🟡 Near Breakout" if rec["opp"].entry_type == ENTRY_TYPE_BREAKOUT else "🟡 Near Buy Zone"
                below_threshold_items.append({**rec, "group_label": grp_tag, "filter_reason": why or "Below threshold"})

        below_threshold_items.sort(key=lambda x: (-x["opp"].total_score, x["symbol"], x["record_key"]))

        # Summary Metrics Bar
        k1, k2, k3, k4 = st.columns(4)
        k1.metric("Cash to Deploy", f"${cash_amount:,.0f}")
        k2.metric(f"🟢 Actionable Now (≥ {min_opp_score})", len(qual_in_zone))
        k3.metric(f"🟡 Near Entry (≥ {min_opp_score})", len(qual_near_zone))
        k4.metric("📉 Below Score Threshold", len(below_threshold_items))

        # Group 1: Actionable Entry Now (In Buy Zone or Breakout Confirmed)
        st.markdown("---")
        st.subheader(f"🟢 Group 1 — Actionable Entry Now ({len(qual_in_zone)})")
        st.caption(
            f"Eligible holdings and watchlist stocks currently inside their **⬇️ Pullback Buy Zone** or freshly confirming "
            f"an **⬆️ Breakout** (within chase cap), scoring **≥ {min_opp_score}/100**"
            + (f" (with **Quality ≥ {int(DEPLOY_DEFAULT_MIN_QUALITY)}/60**)" if enforce_quality_floor else "")
            + "."
        )

        if qual_near_zone:
            top_near_slice = qual_near_zone[:3]
            top_near_avg = sum(r["opp"].total_score for r in top_near_slice) / len(top_near_slice)
            top_near_syms = ", ".join(r["symbol"] for r in top_near_slice)
            best_raw_in = in_zone_items[0] if in_zone_items else None
            if not qual_in_zone:
                best_raw_txt = (
                    f" (highest currently actionable is **{best_raw_in['symbol']}** at **{best_raw_in['opp'].total_score:.0f}/100**, below your **{min_opp_score}** cutoff)"
                    if best_raw_in is not None
                    else ""
                )
                st.info(
                    escape_md_dollars(
                        f"💡 **Patience Pays Here:** No setups scoring **≥ {min_opp_score}** are actionable right now{best_raw_txt}, "
                        f"while your top Near-Entry leaders (**{top_near_syms}**) average **{top_near_avg:.0f}/100**. "
                        "Consider setting Fidelity alerts on your top 2–3 leaders instead of forcing capital into lower-ranked entries today."
                    )
                )
            elif (top_near_avg - qual_in_zone[0]["opp"].total_score) >= DEPLOY_PATIENCE_GAP_PTS:
                best_in = qual_in_zone[0]
                st.info(
                    escape_md_dollars(
                        f"💡 **Higher-Ranked Setups Just Ahead:** Your top Near-Entry leaders (**{top_near_syms}**) average "
                        f"**{top_near_avg:.0f}/100** vs. **{best_in['symbol']}** (**{best_in['opp'].total_score:.0f}/100**) currently actionable. "
                        "Consider keeping part of your cash dry and setting Fidelity alerts on those top leaders."
                    )
                )

        if not qual_in_zone:
            if not qual_near_zone:
                st.info(
                    f"No eligible holdings or Watchlist stocks meet your **≥ {min_opp_score}** cutoff right now. "
                    "Check **📉 Below Score Threshold** at the bottom or adjust the score slider above."
                )
        else:
            for idx, rec in enumerate(qual_in_zone, start=1):
                sym = rec["symbol"]
                rkey = rec["record_key"]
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
                b1, b2, _bsp = st.columns([1.6, 1.1, 3.3])
                with b1:
                    if st.button("➕ Add to Gameplan", type="primary", key=f"dc_in_gp_{rkey}", use_container_width=True):
                        gp_line = _build_gameplan_line(opp, cash_amount, selected_acct_name)
                        strategy_service.add_gameplan_item(current_user_id, gp_line, symbol=sym)
                        st.session_state["deploy_capital_flash"] = f"✅ Staged **{sym}** entry plan to your After-Hours Gameplan."
                        st.rerun()
                with b2:
                    if st.button("🔎 Details", key=f"dc_in_det_{rkey}", use_container_width=True):
                        st.session_state["selected_detail_symbol"] = sym
                        st.query_params["symbol"] = sym
                        st.switch_page("pages/6_Stock_Detail.py")
                st.write("")

        # Group 2: Near Entry (Set Alert / Stage Next)
        st.markdown("---")
        g2_hdr, g2_tog = st.columns([3.8, 1.4])
        with g2_hdr:
            st.subheader(f"🟡 Group 2 — Near Entry ({len(qual_near_zone)})")
            st.caption(
                f"Stocks within **max({near_base_pct:.1f}%, 1.5×ATR)** of their Pullback Buy Zone or Breakout trigger "
                f"scoring **≥ {min_opp_score}/100**. Tip: Focus Fidelity alerts on your **top 3–5 leaders**."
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
                f"No candidates scoring **≥ {min_opp_score}** are currently near an entry trigger. "
                "Lower the **Min Opportunity Score** slider, check **📉 Below Score Threshold** below, or add ideas to your **⭐ Watchlist**."
            )
        else:
            for idx, rec in enumerate(visible_near_zone, start=1):
                sym = rec["symbol"]
                rkey = rec["record_key"]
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
                b1, b2, _bsp = st.columns([1.6, 1.1, 3.3])
                with b1:
                    if st.button("➕ Add Alert to Gameplan", key=f"dc_near_gp_{rkey}", use_container_width=True):
                        gp_line = _build_gameplan_line(opp, cash_amount, selected_acct_name)
                        strategy_service.add_gameplan_item(current_user_id, gp_line, symbol=sym)
                        st.session_state["deploy_capital_flash"] = f"✅ Staged **{sym}** entry alert to your After-Hours Gameplan."
                        st.rerun()
                with b2:
                    if st.button("🔎 Details", key=f"dc_near_det_{rkey}", use_container_width=True):
                        st.session_state["selected_detail_symbol"] = sym
                        st.query_params["symbol"] = sym
                        st.switch_page("pages/6_Stock_Detail.py")
                st.write("")

        # Drawer 1: Below Score / Quality Threshold
        st.markdown("---")
        with st.expander(
            f"📉 Below Score / Quality Threshold ({len(below_threshold_items)}) — Visibility Only (No Alerts Recommended)",
            expanded=False,
        ):
            if not below_threshold_items:
                st.caption("No actionable or near-entry opportunities were filtered out by your current threshold.")
            else:
                st.caption(
                    "These stocks are in or near an entry zone, but scored below your threshold "
                    f"(**Score < {min_opp_score}**"
                    + (f" or **Quality < {int(DEPLOY_DEFAULT_MIN_QUALITY)}/60**" if enforce_quality_floor else "")
                    + "). Kept visible for awareness — **do not set broker buy alerts on these.**"
                )
                bt_rows = []
                for rec in below_threshold_items:
                    o = rec["opp"]
                    if o.custom_buy_target is not None:
                        bz_str = f"Custom ${_fmt_currency(o.custom_buy_target).lstrip('$')}"
                    elif o.buy_zone_low is not None and o.buy_zone_high is not None:
                        bz_str = f"${o.buy_zone_low:,.2f} – ${o.buy_zone_high:,.2f}"
                    else:
                        bz_str = "—"
                    brk_str = _fmt_currency(o.confirm_entry_price) if o.confirm_entry_price is not None else "—"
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
                            "Confirm Entry": brk_str,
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
                        options=list(dict.fromkeys(r["symbol"] for r in below_threshold_items)),
                        key="deploy_bt_inspect_select",
                        label_visibility="collapsed",
                    )
                with bt_c2:
                    if st.button("🔎 Open Stock Detail", key="deploy_bt_inspect_btn", use_container_width=True):
                        st.session_state["selected_detail_symbol"] = bt_pick
                        st.query_params["symbol"] = bt_pick
                        st.switch_page("pages/6_Stock_Detail.py")

        # Drawer 2: Extended & Excluded (Watchlist delete controls cleanly moved to Watchlist tab!)
        st.markdown("---")
        with st.expander(
            f"📋 Extended / Waiting Candidates ({len(extended_items)}) & Excluded ({len(excluded_items)})",
            expanded=False,
        ):
            if extended_items:
                st.markdown("##### ⚪ Extended / Waiting for Pullback or Breakout")
                ext_rows = []
                for rec in extended_items:
                    o = rec["opp"]
                    ext_rows.append(
                        {
                            "Symbol": rec["symbol"],
                            "Source": _fmt_source_badge(o.source),
                            "Score": round(o.total_score, 1),
                            "Live Price": o.live_price,
                            "Next Trigger": o.alert_price,
                            "Distance %": o.distance_to_zone_pct,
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
                        "Next Trigger": st.column_config.NumberColumn("Next Trigger", format="$%.2f"),
                        "Distance %": st.column_config.NumberColumn("Distance %", format="%.1f%%"),
                        "Window %": st.column_config.NumberColumn("ATR Window", format="%.1f%%"),
                    },
                )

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

            if not extended_items and not excluded_items:
                st.caption("No extended or excluded candidates right now.")

    # ==========================================================
    # TAB 2: ⭐ WATCHLIST (Card-Based Hub with Inline Target Editing)
    # ==========================================================
    else:
        wl_hdr_c1, wl_hdr_c2 = st.columns([3.4, 1.8])
        with wl_hdr_c1:
            st.subheader(f"⭐ My Watchlist ({len(watchlist_syms)})")
            st.caption(
                "View every watched symbol together with TPE's automatic **⬇️ Pullback / Support** and **⬆️ Confirmation / Breakout** "
                "targets. Click **✏️ Edit Targets** on any card to set custom overrides or reset back to Auto."
            )
        with wl_hdr_c2:
            wl_sort_mode = st.selectbox(
                "Order Watchlist By",
                options=["Alphabetical (A → Z)", "Most Actionable (Status & Score)"],
                index=0,
                key="watchlist_sort_mode",
            )

        # Symbol-only Add-to-Watchlist form on Watchlist tab
        _render_add_watchlist_form(strategy_service, current_user_id, form_key="watchlist_tab_add_form")

        if not watchlist_syms:
            st.info(
                "Your Watchlist is currently empty. Add ticker(s) above, or star stocks from **🔍 Discovery** or **📋 Stock Detail**."
            )
        else:
            wl_cards: List[Dict[str, Any]] = []
            for sym in watchlist_syms:
                c_buy, c_brk = watchlist_targets.get(sym, (None, None))
                is_in_port = sym in held_symbols_set
                ctx = _build_symbol_context(sym, BUCKET_CORE)
                prox = check_manual_target_proximity(c_buy, c_brk, ctx["pass2"])
                opp = evaluate_buy_opportunity(
                    symbol=sym,
                    source="Watchlist",
                    live_price=ctx["live_price"],
                    technicals=ctx["technicals"],
                    pass1=ctx["pass1"],
                    pass2=ctx["pass2"],
                    quant_rating_result=ctx["quant"],
                    capped_upside_pct=ctx["resolved_tgt"].live_upside_pct,
                    custom_buy_target=c_buy,
                    custom_breakout_target=c_brk,
                    risk_tier=ctx["guardrail"].risk_tier,
                    exclude_tier1=False,  # Always show watched tickers with full visibility & warning badges
                )
                wl_cards.append(
                    {
                        "symbol": sym,
                        "opp": opp,
                        "quote": ctx["quote"],
                        "quant": ctx["quant"],
                        "pass1": ctx["pass1"],
                        "pass2": ctx["pass2"],
                        "guardrail": ctx["guardrail"],
                        "target_price": ctx["resolved_tgt"].target_price,
                        "target_source_lbl": ctx["resolved_tgt"].source_label,
                        "description": ctx["description"],
                        "is_in_portfolio": is_in_port,
                        "custom_buy": c_buy,
                        "custom_breakout": c_brk,
                        "proximity": prox,
                    }
                )

            if wl_sort_mode == "Most Actionable (Status & Score)":
                group_rank = {
                    OPP_GROUP_IN_ZONE: 0,
                    OPP_GROUP_NEAR_ZONE: 1,
                    OPP_GROUP_EXTENDED: 2,
                    OPP_GROUP_EXCLUDED: 3,
                }
                wl_cards.sort(
                    key=lambda x: (
                        group_rank.get(x["opp"].group, 9),
                        -x["opp"].total_score,
                        x["symbol"],
                    )
                )
            else:
                wl_cards.sort(key=lambda x: x["symbol"])

            for card in wl_cards:
                sym = card["symbol"]
                c_buy = card["custom_buy"]
                c_brk = card["custom_breakout"]
                opp = card["opp"]
                pass2 = card["pass2"]

                _render_watchlist_card(
                    rec=card,
                    is_in_portfolio=card["is_in_portfolio"],
                    custom_buy=c_buy,
                    custom_breakout=c_brk,
                    proximity=card["proximity"],
                )

                act1, act2, act3, act4, _asp = st.columns([1.45, 1.1, 1.35, 1.05, 1.55])
                with act1:
                    has_custom = c_buy is not None or c_brk is not None
                    pop_lbl = "✏️ Edit Targets (Custom)" if has_custom else "✏️ Edit Targets"
                    with st.popover(pop_lbl, use_container_width=True):
                        st.markdown(f"**Edit Entry Targets for {sym}**")
                        auto_pb_hint = (
                            f"${pass2.buy_zone_low:,.2f}–${pass2.buy_zone_high:,.2f}"
                            if (pass2.buy_zone_low is not None and pass2.buy_zone_high is not None)
                            else "Unavailable"
                        )
                        auto_brk_hint = (
                            f"${pass2.confirm_add_price:,.2f} ({pass2.confirm_add_label})"
                            if pass2.confirm_add_price is not None
                            else "None (uptrend)"
                        )
                        st.caption(
                            escape_md_dollars(
                                f"TPE Auto Pullback: **{auto_pb_hint}** · Auto Breakout: **{auto_brk_hint}**. "
                                "Leave either field blank to use TPE's automatic level."
                            )
                        )
                        with st.form(f"wl_edit_targets_form_{sym}", clear_on_submit=False):
                            new_pb = st.number_input(
                                "⬇️ Pullback / Support Target ($)",
                                min_value=0.01,
                                value=float(c_buy) if c_buy is not None else None,
                                step=1.0,
                                format="%.2f",
                                placeholder="Auto (leave blank)",
                                key=f"wl_in_pb_{sym}",
                            )
                            new_brk = st.number_input(
                                "⬆️ Confirmation / Breakout Target ($)",
                                min_value=0.01,
                                value=float(c_brk) if c_brk is not None else None,
                                step=1.0,
                                format="%.2f",
                                placeholder="Auto (leave blank)",
                                key=f"wl_in_brk_{sym}",
                            )
                            sv_c1, sv_c2 = st.columns(2)
                            with sv_c1:
                                save_tgts = st.form_submit_button("💾 Save", type="primary", use_container_width=True)
                            with sv_c2:
                                reset_tgts = st.form_submit_button("↩️ Reset Auto", use_container_width=True)

                            if save_tgts:
                                strategy_service.update_watchlist_targets(
                                    user_id=current_user_id,
                                    symbol=sym,
                                    custom_buy_target=float(new_pb) if new_pb is not None else None,
                                    custom_breakout_target=float(new_brk) if new_brk is not None else None,
                                )
                                st.session_state["deploy_capital_flash"] = f"💾 Saved Watchlist entry targets for **{sym}**."
                                st.rerun()
                            if reset_tgts:
                                strategy_service.update_watchlist_targets(
                                    user_id=current_user_id,
                                    symbol=sym,
                                    custom_buy_target=None,
                                    custom_breakout_target=None,
                                )
                                st.session_state["deploy_capital_flash"] = (
                                    f"↩️ Reset **{sym}** entry targets back to TPE Auto."
                                )
                                st.rerun()
                with act2:
                    if st.button("🔎 Details", key=f"wl_det_{sym}", use_container_width=True):
                        st.session_state["selected_detail_symbol"] = sym
                        st.query_params["symbol"] = sym
                        st.switch_page("pages/6_Stock_Detail.py")
                with act3:
                    if st.button("➕ Gameplan", key=f"wl_gp_{sym}", use_container_width=True):
                        gp_line = _build_gameplan_line(opp, 0.0, None)
                        strategy_service.add_gameplan_item(current_user_id, gp_line, symbol=sym)
                        st.session_state["deploy_capital_flash"] = f"✅ Staged **{sym}** to your After-Hours Gameplan."
                        st.rerun()
                with act4:
                    if st.button("🗑️ Remove", key=f"wl_rm_{sym}", use_container_width=True):
                        strategy_service.remove_from_watchlist(current_user_id, sym)
                        st.session_state["deploy_capital_flash"] = f"Removed **{sym}** from your Watchlist."
                        st.rerun()
                st.write("")

except Exception as exc:
    st.error(f"An error occurred loading Deploy Capital: {exc}")
finally:
    session.close()

st.markdown("---")
st.caption("Tactical Portfolio Engine v1.0.0")
