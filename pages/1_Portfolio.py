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
    BUCKET_MOMENTUM,
    BUCKET_UNASSIGNED,
    DEDICATED_MANAGER_SYMBOLS,
    DEFAULT_REVIEW_SNOOZE_DAYS,
    PRIORITY_ON_TRACK,
    PRIORITY_OPPORTUNITY,
    PRIORITY_SORT_ORDER,
    PRIORITY_URGENT,
    AckEvaluation,
    CoreEvaluation,
    MomentumEvaluation,
    PortfolioStrategyService,
    StockTechnicals,
    classify_quant_rating,
    compute_stock_technicals,
    evaluate_acknowledgement_state,
    evaluate_core_position,
    evaluate_momentum_position,
)
from quant_ratings_service import (
    QUANT_RATING_MAX_AGE_DAYS,
    QuantRatingResult,
    QuantRatingsService,
)
from ui_components import (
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
    """Aggregate multi-account equity holdings per symbol for clean per-symbol Action Cards."""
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
                "earnings_date": None,
                "div_ex_date": None,
            },
        )
        if not entry["description"] and r.description:
            entry["description"] = r.description
        if r.total_quantity is not None:
            entry["total_quantity"] += float(r.total_quantity)
        if r.basis is not None:
            entry["total_basis"] += float(r.basis)
            entry["has_basis"] = True
        if r.account_number and r.account_number not in entry["accounts"]:
            entry["accounts"].append(r.account_number)
        if not entry["earnings_date"] and getattr(r, "earnings_date", None):
            entry["earnings_date"] = r.earnings_date
        if not entry["div_ex_date"] and getattr(r, "div_ex_date", None):
            entry["div_ex_date"] = r.div_ex_date

    for entry in agg.values():
        qty = entry["total_quantity"]
        entry["avg_cost"] = (entry["total_basis"] / qty) if (entry["has_basis"] and qty > 0) else None
    return agg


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


def _render_core_action_card(
    pos: Dict[str, Any],
    quote: Optional[PriceQuote],
    quant_res: Optional[QuantRatingResult],
    tech: Optional[StockTechnicals],
    evaluation: CoreEvaluation,
    ack_eval: AckEvaluation,
) -> None:
    """Render a flat-HTML, non-truncating Core Stock Action Card styled via assets/style.css."""
    sym = pos["symbol"]
    desc = pos.get("description") or ""
    qty = pos["total_quantity"]
    avg_cost = pos.get("avg_cost")
    total_basis = pos["total_basis"] if pos.get("has_basis") else None
    accounts_str = ", ".join(pos.get("accounts") or [])
    earnings_str = pos.get("earnings_date") or "Placeholder (CSV/API)"

    if evaluation.priority == PRIORITY_URGENT:
        card_cls, badge_cls = "priority-urgent", "urgent"
    elif evaluation.priority == PRIORITY_OPPORTUNITY:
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

    changed_badge_html = ""
    change_banner_html = ""
    if ack_eval.status == ACK_NEEDS_UPDATE:
        changed_badge_html = '<span class="action-badge changed">🔔 Review Due / Changed</span>'
        if ack_eval.reason:
            change_banner_html = (
                f'<div class="action-change-banner">🔔 <strong>Resurfaced:</strong> '
                f'{html.escape(ack_eval.reason)}</div>'
            )

    trend_str = tech.trend_label if (tech and tech.is_available) else "Indicators Unavailable"
    sma50_str = _fmt_currency(tech.sma_50) if (tech and tech.is_available) else "—"
    sma200_str = _fmt_currency(tech.sma_200) if (tech and tech.is_available) else "—"
    rsi_str = f"{tech.rsi_14:.1f}" if (tech and tech.is_available and tech.rsi_14 is not None) else "—"
    adx_str = f"{tech.adx_14:.1f}" if (tech and tech.is_available and tech.adx_14 is not None) else "—"

    zones = evaluation.zones
    floor_val = _fmt_currency(zones.review_floor) if zones.review_floor is not None else "—"
    if zones.buy_zone_low is not None and zones.buy_zone_high is not None:
        buy_val = f"${zones.buy_zone_low:,.2f} – ${zones.buy_zone_high:,.2f}"
    else:
        buy_val = "—"
    trim_val = _fmt_currency(zones.trim_zone_start) if zones.trim_zone_start is not None else "—"

    card_html = "".join(
        [
            f'<div class="action-card {card_cls}">',
            '<div class="action-card-top">',
            '<div class="action-card-ident">',
            '<div class="action-card-title-row">',
            f'<span class="action-card-symbol">{html.escape(sym)}</span>',
            f'<span class="action-badge {badge_cls}">{html.escape(evaluation.status_badge)}</span>',
            f'<span class="action-badge {quant_cls}">{html.escape(quant_badge_text)}</span>',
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
            '<div class="action-meta-strip">',
            f'<span class="action-meta-item">Shares: <strong>{html.escape(_fmt_qty(qty))}</strong></span>',
            f'<span class="action-meta-item">Avg Cost: <strong>{html.escape(_fmt_currency(avg_cost))}</strong></span>',
            f'<span class="action-meta-item">Mkt Value: <strong>{html.escape(mv_str)}</strong></span>',
            f'<span class="action-meta-item">P/L: <strong>{html.escape(pl_str)}</strong></span>',
            f'<span class="action-meta-item action-meta-muted">Accts: {html.escape(accounts_str)}</span>',
            "</div>",
            '<div class="action-meta-strip">',
            f'<span class="action-meta-item">Trend: <strong>{html.escape(trend_str)}</strong></span>',
            f'<span class="action-meta-item">50 SMA: <strong>{html.escape(sma50_str)}</strong></span>',
            f'<span class="action-meta-item">200 SMA: <strong>{html.escape(sma200_str)}</strong></span>',
            f'<span class="action-meta-item">RSI(14): <strong>{html.escape(rsi_str)}</strong></span>',
            f'<span class="action-meta-item">ADX(14): <strong>{html.escape(adx_str)}</strong></span>',
            f'<span class="action-meta-item">Earnings: <strong>{html.escape(str(earnings_str))}</strong></span>',
            '<span class="action-meta-item action-meta-muted">Health Score: <em>Coming Soon</em></span>',
            "</div>",
            '<div class="zone-strip">',
            '<div class="zone-box zone-floor">',
            '<span class="zone-box-label">Review Floor</span>',
            f'<span class="zone-box-value">{html.escape(floor_val)}</span>',
            f'<span class="zone-box-sub">{html.escape(zones.review_floor_label)}</span>',
            "</div>",
            '<div class="zone-box zone-buy">',
            '<span class="zone-box-label">Buy Zone (2 Tranches)</span>',
            f'<span class="zone-box-value">{html.escape(buy_val)}</span>',
            f'<span class="zone-box-sub">{html.escape(zones.buy_zone_label)}</span>',
            "</div>",
            '<div class="zone-box zone-current">',
            '<span class="zone-box-label">Current Live Price</span>',
            f'<span class="zone-box-value">{html.escape(price_str)}</span>',
            f'<span class="zone-box-sub">{html.escape(trend_str)}</span>',
            "</div>",
            '<div class="zone-box">',
            '<span class="zone-box-label">Optional Trim Zone</span>',
            f'<span class="zone-box-value">{html.escape(trim_val)}</span>',
            f'<span class="zone-box-sub">{html.escape(zones.trim_zone_label)}</span>',
            "</div>",
            "</div>",
            '<div class="action-plan-grid">',
            '<div class="action-plan-box">',
            '<div class="action-plan-title">📌 Current Position Plan</div>',
            f"<div>{html.escape(evaluation.position_plan)}</div>",
            "</div>",
            '<div class="action-plan-box">',
            '<div class="action-plan-title">🔭 Forward-Looking Add Note</div>',
            f"<div>{html.escape(evaluation.forward_add_note)}</div>",
            "</div>",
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
    ack_eval: AckEvaluation,
) -> None:
    """Render a flat-HTML, non-truncating Momentum Action Card styled via assets/style.css."""
    sym = pos["symbol"]
    desc = pos.get("description") or ""
    qty = pos["total_quantity"]
    avg_cost = pos.get("avg_cost")
    total_basis = pos["total_basis"] if pos.get("has_basis") else None
    accounts_str = ", ".join(pos.get("accounts") or [])
    earnings_str = pos.get("earnings_date") or "—"

    if evaluation.priority == PRIORITY_URGENT:
        card_cls, badge_cls = "priority-urgent", "urgent"
    elif evaluation.priority == PRIORITY_OPPORTUNITY:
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

    changed_badge_html = ""
    change_banner_html = ""
    if ack_eval.status == ACK_NEEDS_UPDATE:
        changed_badge_html = '<span class="action-badge changed">🔔 Order Needs Update</span>'
        if ack_eval.reason:
            change_banner_html = (
                f'<div class="action-change-banner">🔔 <strong>Order Needs Update:</strong> '
                f'{html.escape(ack_eval.reason)}</div>'
            )

    order_banner_cls = "urgent-order" if evaluation.priority == PRIORITY_URGENT else ""
    order_banner_html = (
        f'<div class="order-callout-banner {order_banner_cls}">'
        f'<strong>📋 Recommended Broker Order ({html.escape(evaluation.order_type)}):</strong> '
        f'{html.escape(evaluation.recommended_order_summary)}</div>'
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
    stop_val = _fmt_currency(zones.stop_price) if zones.stop_price is not None else "—"
    if zones.buy_zone_low is not None and zones.buy_zone_high is not None:
        buy_val = f"${zones.buy_zone_low:,.2f} – ${zones.buy_zone_high:,.2f}"
    else:
        buy_val = "—"
    next_tier_val = _fmt_currency(zones.next_tier_price) if zones.next_tier_price is not None else "—"

    card_html = "".join(
        [
            f'<div class="action-card {card_cls}">',
            '<div class="action-card-top">',
            '<div class="action-card-ident">',
            '<div class="action-card-title-row">',
            f'<span class="action-card-symbol">{html.escape(sym)}</span>',
            f'<span class="action-badge {badge_cls}">{html.escape(evaluation.status_badge)}</span>',
            f'<span class="action-badge {quant_cls}">{html.escape(quant_badge_text)}</span>',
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
            order_banner_html,
            '<div class="action-meta-strip">',
            f'<span class="action-meta-item">Shares: <strong>{html.escape(_fmt_qty(qty))}</strong></span>',
            f'<span class="action-meta-item">Avg Cost: <strong>{html.escape(_fmt_currency(avg_cost))}</strong></span>',
            f'<span class="action-meta-item">Mkt Value: <strong>{html.escape(mv_str)}</strong></span>',
            f'<span class="action-meta-item">P/L: <strong>{html.escape(pl_str)}</strong></span>',
            f'<span class="action-meta-item action-meta-muted">Accts: {html.escape(accounts_str)}</span>',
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
            '<div class="zone-box zone-current">',
            '<span class="zone-box-label">Current Live Price</span>',
            f'<span class="zone-box-value">{html.escape(price_str)}</span>',
            f'<span class="zone-box-sub">{html.escape(trend_str)}</span>',
            "</div>",
            '<div class="zone-box">',
            '<span class="zone-box-label">Next Profit Tier</span>',
            f'<span class="zone-box-value">{html.escape(next_tier_val)}</span>',
            f'<span class="zone-box-sub">{html.escape(zones.next_tier_label)}</span>',
            "</div>",
            "</div>",
            '<div class="action-plan-grid">',
            '<div class="action-plan-box">',
            '<div class="action-plan-title">📌 Broker Order &amp; Risk Plan</div>',
            f"<div>{html.escape(evaluation.position_plan)}</div>",
            "</div>",
            '<div class="action-plan-box">',
            '<div class="action-plan-title">🔭 Forward-Looking Add Note</div>',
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
        f"Segment holdings into **Core** (long leash) vs. **Momentum** (shorter leash). "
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
    st.success(flash_msg)

session = SessionLocal()

try:
    current_user_id = current_user.get("id")
    if current_user_id is None:
        user_record = get_or_create_user_record(session, current_user["email"])
        current_user_id = user_record.id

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

    # Partition symbols into Core, Momentum, Unassigned, and Dedicated (TQQQ)
    core_symbols: List[str] = []
    momentum_symbols: List[str] = []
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
        else:
            unassigned_symbols.append(sym)

    # Batch-fetch daily indicators once across all assigned Core + Momentum symbols
    assigned_symbols = core_symbols + momentum_symbols
    all_technicals = _get_cached_technicals(
        market_service=market_service,
        symbols=assigned_symbols,
        live_quotes=live_quotes,
        force_refresh=force_refresh_all,
    )

    all_tab_label = (
        f"📋 All Holdings ({len(unassigned_symbols)} unassigned)"
        if unassigned_symbols
        else "📋 All Holdings"
    )
    tab_all, tab_core, tab_momentum, tab_options = st.tabs(
        [
            all_tab_label,
            f"🏛️ Core ({len(core_symbols)})",
            f"🚀 Momentum ({len(momentum_symbols)})",
            f"📜 Options ({len(option_rows)})",
        ]
    )

    # ==========================================================
    # Tab 1: All Holdings & Auto-Hiding Unassigned Card Inbox
    # ==========================================================
    with tab_all:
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

        st.info(
            f"Live Equity Prices Verified: **{verified_equities} / {len(equity_symbols)}** | "
            f"Fresh Quant Ratings: **{fresh_quant_equities} / {len(equity_symbols)}** "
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
                f"**{', '.join(stale_quant_symbols)}**. Upload fresh `.xlsx` exports on the **Uploads** page."
            )

        # Auto-Hiding Unassigned Inbox: ONLY rendered when unassigned_symbols is non-empty!
        if unassigned_symbols:
            st.markdown(f"### 📥 Assign New Holdings ({len(unassigned_symbols)} Unassigned)")
            st.caption(
                "Pick **Core** (long leash) or **Momentum** (shorter leash) for any tickers below, then click **Save Selected Assignments**. "
                "Assigned tickers move straight to their tab and disappear from here."
            )

            label_to_bucket = {
                "🏛️ Core": BUCKET_CORE,
                "🚀 Momentum": BUCKET_MOMENTUM,
            }
            pending_selections: Dict[str, str] = {}

            cols_per_row = 3
            for row_start in range(0, len(unassigned_symbols), cols_per_row):
                row_syms = unassigned_symbols[row_start : row_start + cols_per_row]
                row_cols = st.columns(cols_per_row)
                for col, sym in zip(row_cols, row_syms):
                    pos = agg_equities[sym]
                    company_name = pos.get("description") or "Equity"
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
                                options=["🏛️ Core", "🚀 Momentum"],
                                selection_mode="single",
                                default=None,
                                label_visibility="collapsed",
                                key=f"inbox_pick_{sym}",
                            )
                            if picked in label_to_bucket:
                                pending_selections[sym] = label_to_bucket[picked]

            if st.button(
                f"💾 Save Selected Assignments ({len(pending_selections)} selected)",
                type="primary",
                disabled=(len(pending_selections) == 0),
                key="save_inbox_assignments_btn",
            ):
                cnt = strategy_service.bulk_set_user_categories(current_user_id, pending_selections)
                for sym_saved in pending_selections:
                    st.session_state.pop(f"inbox_pick_{sym_saved}", None)
                st.session_state["portfolio_flash_msg"] = (
                    f"✅ Assigned **{cnt}** symbol(s) to Core / Momentum."
                )
                st.rerun()

            st.markdown("---")

        if dedicated_symbols:
            st.caption(
                f"ℹ️ **{', '.join(dedicated_symbols)}** is managed on the dedicated **📊 TQQQ Manager** page."
            )

        # Full Account-Level Equities & Cash Table + Quick Stock Detail Jump
        tbl_hdr_col, jump_sym_col, jump_btn_col = st.columns([3, 1.5, 1])
        with tbl_hdr_col:
            st.markdown("### All Equities & Cash (By Account)")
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
                sym_key = (row.symbol or "").strip().upper()
                quote = live_quotes.get(sym_key)
                q_res = quant_ratings.get(sym_key)
                bucket_label = (
                    "TQQQ Manager"
                    if sym_key in DEDICATED_MANAGER_SYMBOLS
                    else user_categories.get(sym_key, BUCKET_UNASSIGNED)
                )
                rows_for_ui.append(
                    {
                        "Account": row.account_number,
                        "Symbol": sym_key,
                        "Bucket": bucket_label,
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
        st.dataframe(pd.DataFrame(rows_for_ui), use_container_width=True, hide_index=True)

        # Optional collapsed bulk-reassign expander for already-categorized holdings
        if assigned_symbols:
            with st.expander("⚙️ Bulk Reassign Existing Buckets"):
                reassign_rows = [
                    {
                        "Symbol": sym,
                        "Description": (agg_equities[sym]["description"] or "")[:60],
                        "Bucket": user_categories.get(sym, BUCKET_UNASSIGNED),
                    }
                    for sym in sorted(assigned_symbols)
                ]
                edited_existing = st.data_editor(
                    pd.DataFrame(reassign_rows),
                    use_container_width=True,
                    hide_index=True,
                    disabled=["Symbol", "Description"],
                    column_config={
                        "Bucket": st.column_config.SelectboxColumn(
                            "Bucket",
                            options=list(ASSIGNABLE_BUCKETS),
                            required=True,
                        )
                    },
                    key="portfolio_bulk_reassign_editor",
                )
                if st.button("💾 Save Reassignments", key="save_bulk_reassign_btn"):
                    changes: Dict[str, str] = {}
                    for _, r in edited_existing.iterrows():
                        sk = str(r["Symbol"]).strip().upper()
                        nb = str(r["Bucket"])
                        if nb != user_categories.get(sk, BUCKET_UNASSIGNED):
                            changes[sk] = nb
                    if changes:
                        cnt = strategy_service.bulk_set_user_categories(current_user_id, changes)
                        st.session_state["portfolio_flash_msg"] = f"✅ Updated **{cnt}** bucket assignment(s)."
                        st.rerun()
                    else:
                        st.info("No changes to save.")

    # ==========================================================
    # Tab 2: Core Dashboard (Card-Based Action View)
    # ==========================================================
    with tab_core:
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
                tech = all_technicals.get(sym)

                evaluation = evaluate_core_position(
                    symbol=sym,
                    live_price=live_p,
                    technicals=tech,
                    quant_rating_result=q_res,
                )
                ack_eval = evaluate_acknowledgement_state(
                    ack_row=active_core_acks.get(sym),
                    current_rule_name=evaluation.rule_name,
                    current_trigger_price=evaluation.trigger_price,
                )
                core_cards.append(
                    {
                        "symbol": sym,
                        "pos": pos,
                        "quote": quote,
                        "quant": q_res,
                        "tech": tech,
                        "eval": evaluation,
                        "ack": ack_eval,
                    }
                )

            core_cards.sort(
                key=lambda item: (
                    PRIORITY_SORT_ORDER.get(item["eval"].priority, 9),
                    0 if item["ack"].status == ACK_NEEDS_UPDATE else 1,
                    item["symbol"],
                )
            )

            active_core_cards = [c for c in core_cards if c["ack"].status != ACK_ACTIVE]
            reviewed_core_cards = [c for c in core_cards if c["ack"].status == ACK_ACTIVE]

            urgent_cnt = sum(1 for c in active_core_cards if c["eval"].priority == PRIORITY_URGENT)
            opp_cnt = sum(1 for c in active_core_cards if c["eval"].priority == PRIORITY_OPPORTUNITY)
            ok_cnt = sum(1 for c in active_core_cards if c["eval"].priority == PRIORITY_ON_TRACK)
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
                    st.rerun()
            with p1:
                if st.button(
                    f"🔍 Needs Review ({urgent_cnt})",
                    type="primary" if active_core_view == PRIORITY_URGENT else "secondary",
                    use_container_width=True,
                    key="core_filter_urgent",
                ):
                    st.session_state["core_active_view"] = PRIORITY_URGENT
                    st.rerun()
            with p2:
                if st.button(
                    f"🟢 Buy / Trim ({opp_cnt})",
                    type="primary" if active_core_view == PRIORITY_OPPORTUNITY else "secondary",
                    use_container_width=True,
                    key="core_filter_opp",
                ):
                    st.session_state["core_active_view"] = PRIORITY_OPPORTUNITY
                    st.rerun()
            with p3:
                if st.button(
                    f"✅ On Track ({ok_cnt})",
                    type="primary" if active_core_view == PRIORITY_ON_TRACK else "secondary",
                    use_container_width=True,
                    key="core_filter_ok",
                ):
                    st.session_state["core_active_view"] = PRIORITY_ON_TRACK
                    st.rerun()
            with p4:
                if st.button(
                    f"👁️ Reviewed ({reviewed_cnt})",
                    type="primary" if active_core_view == "REVIEWED" else "secondary",
                    use_container_width=True,
                    key="core_filter_reviewed",
                ):
                    st.session_state["core_active_view"] = "REVIEWED"
                    st.rerun()

            if reviewed_cnt > 0:
                _rc1, rc2 = st.columns([4.5, 1])
                with rc2:
                    if st.button("↩️ Reset Reviewed", use_container_width=True, key="core_reset_all_acks"):
                        strategy_service.clear_all_bucket_acknowledgements(current_user_id, BUCKET_CORE)
                        st.session_state["core_active_view"] = "ALL_ACTIVE"
                        st.rerun()

            if active_core_view == "REVIEWED":
                visible_core = reviewed_core_cards
            elif active_core_view == "ALL_ACTIVE":
                visible_core = active_core_cards
            else:
                visible_core = [c for c in active_core_cards if c["eval"].priority == active_core_view]

            if not visible_core:
                if active_core_view == "ALL_ACTIVE" and reviewed_cnt > 0:
                    st.success(
                        f"🎉 All **{len(core_symbols)}** Core holding(s) have been reviewed! "
                        "Click **👁️ Reviewed** above to inspect them, or they will resurface automatically if a signal changes."
                    )
                else:
                    st.info("No Core holdings in this status group right now.")
            else:
                core_sections = [
                    (PRIORITY_URGENT, "🔍 Needs Review"),
                    (PRIORITY_OPPORTUNITY, "🟢 Buy Zone & Optional Trim Opportunities"),
                    (PRIORITY_ON_TRACK, "✅ Healthy Core Hold"),
                ]
                for prio_key, section_title in core_sections:
                    group_items = [it for it in visible_core if it["eval"].priority == prio_key]
                    if not group_items:
                        continue
                    st.markdown(f"#### {section_title} ({len(group_items)})")
                    for item in group_items:
                        sym = item["symbol"]
                        ev: CoreEvaluation = item["eval"]
                        ack: AckEvaluation = item["ack"]

                        _render_core_action_card(
                            pos=item["pos"],
                            quote=item["quote"],
                            quant_res=item["quant"],
                            tech=item["tech"],
                            evaluation=ev,
                            ack_eval=ack,
                        )

                        c_btn1, c_btn2, c_btn3, _c_sp = st.columns([1.8, 1.3, 1.5, 1.4])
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
                                        rule_name=ev.rule_name,
                                        recommended_price=ev.trigger_price,
                                        details=ev.status_badge,
                                        snooze_days=DEFAULT_REVIEW_SNOOZE_DAYS,
                                    )
                                    st.rerun()
                        with c_btn2:
                            if st.button(
                                f"🔎 Details",
                                key=f"core_detail_{sym}",
                                use_container_width=True,
                            ):
                                st.session_state["selected_detail_symbol"] = sym
                                st.query_params["symbol"] = sym
                                st.switch_page("pages/6_Stock_Detail.py")
                        with c_btn3:
                            if st.button(
                                "🚀 Move to Momentum",
                                key=f"core_to_mom_{sym}",
                                use_container_width=True,
                            ):
                                strategy_service.set_user_category(current_user_id, sym, BUCKET_MOMENTUM)
                                st.session_state["portfolio_flash_msg"] = (
                                    f"Moved **{sym}** from Core → Momentum."
                                )
                                st.rerun()
                        st.markdown("")

    # ==========================================================
    # Tab 3: Momentum Dashboard (Action Cards + Broker Order Tracking)
    # ==========================================================
    with tab_momentum:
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
            active_mom_acks = strategy_service.get_active_acknowledgements(
                user_id=current_user_id,
                bucket=BUCKET_MOMENTUM,
            )

            mom_cards: List[Dict[str, Any]] = []
            for sym in momentum_symbols:
                pos = agg_equities[sym]
                quote = live_quotes.get(sym)
                live_p = quote.price if (quote is not None and quote.is_available) else None
                q_res = quant_ratings.get(sym)
                tech = all_technicals.get(sym)

                evaluation = evaluate_momentum_position(
                    symbol=sym,
                    live_price=live_p,
                    avg_cost=pos.get("avg_cost"),
                    technicals=tech,
                    quant_rating_result=q_res,
                )
                ack_eval = evaluate_acknowledgement_state(
                    ack_row=active_mom_acks.get(sym),
                    current_rule_name=evaluation.rule_name,
                    current_trigger_price=evaluation.trigger_price,
                )
                mom_cards.append(
                    {
                        "symbol": sym,
                        "pos": pos,
                        "quote": quote,
                        "quant": q_res,
                        "tech": tech,
                        "eval": evaluation,
                        "ack": ack_eval,
                    }
                )

            mom_cards.sort(
                key=lambda item: (
                    PRIORITY_SORT_ORDER.get(item["eval"].priority, 9),
                    0 if item["ack"].status == ACK_NEEDS_UPDATE else 1,
                    item["symbol"],
                )
            )

            active_mom_cards = [c for c in mom_cards if c["ack"].status != ACK_ACTIVE]
            placed_mom_cards = [c for c in mom_cards if c["ack"].status == ACK_ACTIVE]

            m_urgent = sum(1 for c in active_mom_cards if c["eval"].priority == PRIORITY_URGENT)
            m_ratchet = sum(1 for c in active_mom_cards if c["eval"].priority == PRIORITY_OPPORTUNITY)
            m_active = sum(1 for c in active_mom_cards if c["eval"].priority == PRIORITY_ON_TRACK)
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
                visible_mom = [c for c in active_mom_cards if c["eval"].priority == active_mom_view]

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
                    group_items = [it for it in visible_mom if it["eval"].priority == prio_key]
                    if not group_items:
                        continue
                    st.markdown(f"#### {section_title} ({len(group_items)})")
                    for item in group_items:
                        sym = item["symbol"]
                        ev: MomentumEvaluation = item["eval"]
                        ack: AckEvaluation = item["ack"]

                        _render_momentum_action_card(
                            pos=item["pos"],
                            quote=item["quote"],
                            quant_res=item["quant"],
                            tech=item["tech"],
                            evaluation=ev,
                            ack_eval=ack,
                        )

                        # Footer: Primary "Confirm Order Placed at Broker" + Details + Move to Core
                        was_placed = ack.status == ACK_ACTIVE
                        m_btn1, m_btn2, m_btn3, m_meta = st.columns([2.2, 1.1, 1.4, 1.3])
                        with m_btn1:
                            if was_placed:
                                if st.button(
                                    f"↩️ Undo Order Placed ({ack.acknowledged_at_et_str[:10]})",
                                    key=f"mom_order_undo_{sym}",
                                    use_container_width=True,
                                ):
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
                                        rule_name=ev.rule_name,
                                        recommended_price=ev.trigger_price,
                                        details=ev.recommended_order_summary,
                                        snooze_days=DEFAULT_REVIEW_SNOOZE_DAYS,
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
                                "🏛️ Move to Core",
                                key=f"mom_to_core_{sym}",
                                use_container_width=True,
                            ):
                                strategy_service.set_user_category(current_user_id, sym, BUCKET_CORE)
                                st.session_state["portfolio_flash_msg"] = (
                                    f"Moved **{sym}** from Momentum → Core."
                                )
                                st.rerun()
                        with m_meta:
                            if was_placed:
                                st.caption(f"✅ Placed: {ack.acknowledged_at_et_str}")
                        st.markdown("")

    # ==========================================================
    # Tab 4: Dedicated Options Holdings
    # ==========================================================
    with tab_options:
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
