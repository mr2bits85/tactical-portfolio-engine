"""
Tactical Portfolio Engine - TQQQ Manager (Phase 3 MVP)
QQQ-driven 3-tier exposure dashboard (45-Day EMA, 235-Day EMA) with an
independent 14-Day ADX > 25 buy gate, Triggers & Alerts cards (.NDX, QQQ,
and same-day TQQQ + 5% downside buffers), synchronized 1-year Altair charts,
and user TQQQ holdings.
"""
import html
import os
import sys
from typing import Optional

import altair as alt
import pandas as pd
import streamlit as st
from sqlalchemy import select

sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from auth import get_current_user, get_or_create_user_record
from csv_parser import ASSET_EQUITY, ASSET_OPTION
from database import SessionLocal
from market_data_service import DEFAULT_MAX_AGE_MINUTES
from models import BrokerageAccounts, PortfolioSnapshots
from tqqq_service import (
    ADX_PERIOD,
    ADX_THRESHOLD,
    DOWNSIDE_BUFFER_PCT,
    FAST_EMA_PERIOD,
    GATE_BUY_ALLOWED,
    GATE_EXIT_NO_GATE,
    GATE_WAIT,
    INDEX_DISPLAY_SYMBOL,
    SIGNAL_SYMBOL,
    SLOW_EMA_PERIOD,
    TIER_BEARISH,
    TIER_BULLISH,
    TIER_CAUTIOUS,
    TRADE_SYMBOL,
    TqqqManagerService,
)
from ui_components import (
    format_et_timestamp,
    format_market_value_cell,
    format_price_cell,
    render_price_metric,
    render_sidebar,
    render_wiki_link_button,
)

st.set_page_config(
    page_title="Tactical Portfolio Engine - TQQQ Manager",
    page_icon="📊",
    layout="wide",
)


def load_css():
    css_path = os.path.join(os.path.dirname(os.path.dirname(__file__)), "assets", "style.css")
    if os.path.exists(css_path):
        with open(css_path) as f:
            st.markdown(f"<style>{f.read()}</style>", unsafe_allow_html=True)


def _fmt_price(value: Optional[float]) -> str:
    if value is None or pd.isna(value):
        return "Unavailable"
    return f"${float(value):,.2f}"


def _fmt_index_pts(value: Optional[float]) -> str:
    if value is None or pd.isna(value):
        return "Unavailable"
    return f"{float(value):,.2f}"


def _fmt_currency_dash(value: Optional[float]) -> str:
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


def _render_trigger_card(
    title: str,
    badge: str,
    current_val: str,
    ema_fast_label: str,
    ema_fast_val: str,
    ema_fast_buf_label: str,
    ema_fast_buf_val: str,
    ema_slow_label: str,
    ema_slow_val: str,
    ema_slow_buf_label: str,
    ema_slow_buf_val: str,
    footer_text: str,
    ema_fast_note_html: str = "",
    ema_slow_note_html: str = "",
) -> None:
    """Render a compact, non-truncating trigger card styled via assets/style.css."""
    fast_note_block = (
        f'<div class="trigger-status-note">{ema_fast_note_html}</div>'
        if ema_fast_note_html
        else ""
    )
    slow_note_block = (
        f'<div class="trigger-status-note">{ema_slow_note_html}</div>'
        if ema_slow_note_html
        else ""
    )
    card_html = "".join(
        [
            '<div class="trigger-card">',
            '<div class="trigger-card-header">',
            f'<span class="trigger-card-title">{html.escape(title)}</span>',
            f'<span class="trigger-card-badge">{html.escape(badge)}</span>',
            "</div>",
            '<div class="trigger-rows">',
            '<div class="trigger-row current-row">',
            '<span class="trigger-label">Current</span>',
            f'<span class="trigger-value">{html.escape(current_val)}</span>',
            "</div>",
            '<div class="trigger-divider"></div>',
            '<div class="trigger-row">',
            f'<span class="trigger-label">{html.escape(ema_fast_label)}</span>',
            f'<span class="trigger-value">{html.escape(ema_fast_val)}</span>',
            "</div>",
            '<div class="trigger-row buffer-row">',
            f'<span class="trigger-label">{html.escape(ema_fast_buf_label)}</span>',
            f'<span class="trigger-value">{html.escape(ema_fast_buf_val)}</span>',
            "</div>",
            fast_note_block,
            '<div class="trigger-divider"></div>',
            '<div class="trigger-row">',
            f'<span class="trigger-label">{html.escape(ema_slow_label)}</span>',
            f'<span class="trigger-value">{html.escape(ema_slow_val)}</span>',
            "</div>",
            '<div class="trigger-row buffer-row">',
            f'<span class="trigger-label">{html.escape(ema_slow_buf_label)}</span>',
            f'<span class="trigger-value">{html.escape(ema_slow_buf_val)}</span>',
            "</div>",
            slow_note_block,
            "</div>",
            f'<div class="trigger-card-footer">{html.escape(footer_text)}</div>',
            "</div>",
        ]
    )
    st.markdown(card_html, unsafe_allow_html=True)


def _build_linked_price_adx_chart(history_df: pd.DataFrame) -> alt.VConcatChart:
    """
    Build synchronized vertically stacked 1-year QQQ Price/EMA + 14-Day ADX panels.
    - Shared X-axis zoom & pan (scrolling/dragging either panel moves both in lockstep).
    - Linked vertical crosshair + unified Date/Close/EMA/ADX tooltip across both panels.
    """
    one_year = history_df.tail(252).copy()
    one_year["Date"] = pd.to_datetime(one_year.index)
    one_year = one_year.reset_index(drop=True)

    melted = one_year[["Date", "Close", "EMA_45", "EMA_235"]].melt(
        id_vars="Date",
        var_name="Series",
        value_name="Price",
    )
    melted["Series"] = melted["Series"].map(
        {
            "Close": f"{SIGNAL_SYMBOL} Close",
            "EMA_45": f"{FAST_EMA_PERIOD}-Day EMA",
            "EMA_235": f"{SLOW_EMA_PERIOD}-Day EMA",
        }
    )

    color_scale = alt.Scale(
        domain=[f"{SIGNAL_SYMBOL} Close", f"{FAST_EMA_PERIOD}-Day EMA", f"{SLOW_EMA_PERIOD}-Day EMA"],
        range=["#1f77b4", "#ff7f0e", "#d62728"],
    )

    tooltips = [
        alt.Tooltip("Date:T", title="Date", format="%Y-%m-%d"),
        alt.Tooltip("Close:Q", title=f"{SIGNAL_SYMBOL} Close", format="$,.2f"),
        alt.Tooltip("EMA_45:Q", title=f"{FAST_EMA_PERIOD}-Day EMA", format="$,.2f"),
        alt.Tooltip("EMA_235:Q", title=f"{SLOW_EMA_PERIOD}-Day EMA", format="$,.2f"),
        alt.Tooltip("ADX_14:Q", title=f"{ADX_PERIOD}-Day ADX", format=".1f"),
    ]

    x_zoom = alt.selection_interval(name="tqqq_x_zoom", bind="scales", encodings=["x"])
    nearest = alt.selection_point(
        name="tqqq_hover",
        nearest=True,
        on="pointerover",
        fields=["Date"],
        empty=False,
    )

    # Top panel: Price + EMAs
    price_lines = (
        alt.Chart(melted)
        .mark_line(strokeWidth=2)
        .encode(
            x=alt.X("Date:T", title=None),
            y=alt.Y("Price:Q", title=f"{SIGNAL_SYMBOL} Price ($)", scale=alt.Scale(zero=False)),
            color=alt.Color(
                "Series:N",
                scale=color_scale,
                legend=alt.Legend(orient="top", title=None),
            ),
        )
    )
    price_selector = (
        alt.Chart(one_year)
        .mark_rule(opacity=0)
        .encode(x="Date:T", tooltip=tooltips)
        .add_params(nearest, x_zoom)
    )
    price_rule = (
        alt.Chart(one_year)
        .mark_rule(color="#888888", strokeDash=[3, 3], strokeWidth=1)
        .encode(x="Date:T")
        .transform_filter(nearest)
    )
    price_points = (
        alt.Chart(melted)
        .mark_point(filled=True, size=50)
        .encode(
            x="Date:T",
            y=alt.Y("Price:Q", scale=alt.Scale(zero=False)),
            color=alt.Color("Series:N", scale=color_scale, legend=None),
        )
        .transform_filter(nearest)
    )
    top_panel = (price_lines + price_selector + price_rule + price_points).properties(
        width=950, height=320
    )

    # Bottom panel: 14-Day ADX + threshold 25
    adx_line = (
        alt.Chart(one_year)
        .mark_line(color="#6a3d9a", strokeWidth=2)
        .encode(
            x=alt.X("Date:T", title="Date"),
            y=alt.Y("ADX_14:Q", title=f"{ADX_PERIOD}-Day ADX"),
        )
    )
    adx_threshold_rule = (
        alt.Chart(pd.DataFrame({"threshold": [ADX_THRESHOLD]}))
        .mark_rule(color="#d62728", strokeDash=[6, 4], strokeWidth=1.5)
        .encode(y="threshold:Q")
    )
    adx_selector = (
        alt.Chart(one_year)
        .mark_rule(opacity=0)
        .encode(x="Date:T", tooltip=tooltips)
    )
    adx_hover_rule = (
        alt.Chart(one_year)
        .mark_rule(color="#888888", strokeDash=[3, 3], strokeWidth=1)
        .encode(x="Date:T")
        .transform_filter(nearest)
    )
    adx_hover_dot = (
        alt.Chart(one_year)
        .mark_point(filled=True, size=55, color="#6a3d9a")
        .encode(x="Date:T", y="ADX_14:Q")
        .transform_filter(nearest)
    )
    bottom_panel = (
        adx_line + adx_threshold_rule + adx_selector + adx_hover_rule + adx_hover_dot
    ).properties(width=950, height=170)

    return alt.vconcat(top_panel, bottom_panel, spacing=8).resolve_scale(x="shared")


load_css()
current_user = get_current_user()
render_sidebar(current_user)

# Header & Refresh Controls
hdr_col, btn_col, guide_col = st.columns([3.8, 1.05, 0.85])
with hdr_col:
    st.title("📊 TQQQ Manager")
    st.caption(
        f"Signals are calculated on **{SIGNAL_SYMBOL}** ({FAST_EMA_PERIOD}-Day EMA, {SLOW_EMA_PERIOD}-Day EMA, "
        f"{ADX_PERIOD}-Day ADX > {ADX_THRESHOLD:.0f}) to manage **{TRADE_SYMBOL}** exposure. "
        f"Live quotes expire after {DEFAULT_MAX_AGE_MINUTES} minutes and fail closed. All times in Eastern Time (ET)."
    )
with btn_col:
    st.write("")
    force_refresh = st.button(
        "🔄 Refresh Data",
        type="primary",
        use_container_width=True,
        key="tqqq_refresh_data",
    )
with guide_col:
    st.write("")
    render_wiki_link_button("tqqq", key="tqqq_wiki_btn")

session = SessionLocal()
try:
    service = TqqqManagerService(session)
    spinner_msg = (
        f"Pulling fresh live {SIGNAL_SYMBOL}/{TRADE_SYMBOL} prices and 2-year history..."
        if force_refresh
        else f"Loading {SIGNAL_SYMBOL} indicators and {TRADE_SYMBOL} signals..."
    )
    with st.spinner(spinner_msg):
        analysis = service.analyze(force_refresh=force_refresh)

    # ==========================================================
    # Section 1: Fail-Closed Signal Banners (Exposure Tier + ADX Buy Gate)
    # ==========================================================
    if not analysis.is_available or analysis.signal is None:
        st.error(
            f"⚠️ **{analysis.error or 'TQQQ signal unavailable (fail-closed).'}** "
            "No Buy/Sell recommendation is displayed until live QQQ data and historical indicators are verified."
        )
        p_col1, p_col2 = st.columns(2)
        with p_col1:
            render_price_metric(f"{SIGNAL_SYMBOL} Live Price", analysis.qqq_quote, show_mapping=False)
        with p_col2:
            render_price_metric(f"{TRADE_SYMBOL} Live Price", analysis.tqqq_quote, show_mapping=False)
    else:
        sig = analysis.signal

        tier_col, gate_col = st.columns(2)

        with tier_col:
            st.markdown("#### 1. Exposure Tier (QQQ vs. EMAs)")
            ema45_icon = "✅" if sig.above_fast_ema else "❌"
            ema235_icon = "✅" if sig.above_slow_ema else "❌"
            tier_detail = (
                f"**{sig.tier_name} — {sig.target_exposure_pct}% Target Exposure** "
                f"({sig.active_signals}/2 Active EMA Signals)\n\n"
                f"{ema45_icon} QQQ vs {FAST_EMA_PERIOD}-Day EMA &nbsp;|&nbsp; "
                f"{ema235_icon} QQQ vs {SLOW_EMA_PERIOD}-Day EMA"
            )
            if sig.tier_name == TIER_BULLISH:
                st.success(f"🟢 {tier_detail}")
            elif sig.tier_name == TIER_CAUTIOUS:
                st.warning(f"🟡 {tier_detail}")
            else:
                st.error(f"🔴 {tier_detail}")

        with gate_col:
            st.markdown("#### 2. Entry / Buy Gate (Independent ADX > 25)")
            if sig.buy_gate_status == GATE_BUY_ALLOWED:
                st.success(f"✅ **{sig.buy_gate_label}**\n\n{sig.action_summary}")
            elif sig.buy_gate_status == GATE_WAIT:
                st.warning(f"⏸️ **{sig.buy_gate_label}**\n\n{sig.action_summary}")
            else:
                st.error(f"🛑 **{sig.buy_gate_label}**\n\n{sig.action_summary}")

        # ==========================================================
        # Section 2: 4 Core Indicator Metric Cards (QQQ)
        # ==========================================================
        st.markdown("---")
        st.subheader(f"📈 {SIGNAL_SYMBOL} Core Indicators")

        m1, m2, m3, m4 = st.columns(4)

        with m1:
            render_price_metric(f"{SIGNAL_SYMBOL} Live Price", analysis.qqq_quote, show_mapping=False)

        with m2:
            ft = analysis.fast_trigger
            st.metric(
                label=f"{FAST_EMA_PERIOD}-Day EMA ({SIGNAL_SYMBOL})",
                value=_fmt_price(analysis.ema_45),
                delta=f"{ft.qqq_distance_pct:+.2f}% vs EMA" if ft else None,
            )
            if ft:
                side = "above" if ft.is_qqq_above else "below"
                st.caption(f"{SIGNAL_SYMBOL} is ${abs(ft.qqq_distance_dollars):,.2f} {side} {FAST_EMA_PERIOD} EMA")

        with m3:
            slt = analysis.slow_trigger
            st.metric(
                label=f"{SLOW_EMA_PERIOD}-Day EMA ({SIGNAL_SYMBOL})",
                value=_fmt_price(analysis.ema_235),
                delta=f"{slt.qqq_distance_pct:+.2f}% vs EMA" if slt else None,
            )
            if slt:
                side = "above" if slt.is_qqq_above else "below"
                st.caption(f"{SIGNAL_SYMBOL} is ${abs(slt.qqq_distance_dollars):,.2f} {side} {SLOW_EMA_PERIOD} EMA")

        with m4:
            adx_status = f"> {ADX_THRESHOLD:.0f} (Trending)" if sig.adx_confirmed else f"≤ {ADX_THRESHOLD:.0f} (Choppy)"
            st.metric(
                label=f"{ADX_PERIOD}-Day ADX ({SIGNAL_SYMBOL})",
                value=f"{analysis.adx_14:.1f}" if analysis.adx_14 is not None else "Unavailable",
                delta=adx_status,
                delta_color="normal" if sig.adx_confirmed else "off",
            )
            if analysis.plus_di is not None and analysis.minus_di is not None:
                st.caption(f"+DI: {analysis.plus_di:.1f} | -DI: {analysis.minus_di:.1f}")

        st.caption(
            f"Historical Daily Bars As Of: **{analysis.latest_bar_date}** "
            f"(2y daily warmup; fetched {analysis.history_fetched_at_et_str})"
        )

        # ==========================================================
        # Section 3: Triggers & Alerts (3 Clean Non-Truncating Cards)
        # ==========================================================
        st.markdown("---")
        st.subheader("🎯 Triggers & Alerts")

        buf_pct_label = int(round(DOWNSIDE_BUFFER_PCT * 100))
        ft = analysis.fast_trigger
        slt = analysis.slow_trigger

        card_ndx, card_qqq, card_tqqq = st.columns(3)

        # Card 1: .NDX (Fidelity.com Contingent Orders)
        with card_ndx:
            ndx_current_str = (
                _fmt_index_pts(analysis.ndx_quote.price)
                if (analysis.ndx_quote is not None and analysis.ndx_quote.is_available)
                else "Unavailable"
            )
            _render_trigger_card(
                title=INDEX_DISPLAY_SYMBOL,
                badge="Contingent (GTC)",
                current_val=ndx_current_str,
                ema_fast_label=f"{FAST_EMA_PERIOD}-Day EMA",
                ema_fast_val=_fmt_index_pts(ft.ndx_exact if ft else None),
                ema_fast_buf_label=f"{FAST_EMA_PERIOD}-Day EMA (-{buf_pct_label}%)",
                ema_fast_buf_val=_fmt_index_pts(ft.ndx_buffer if ft else None),
                ema_slow_label=f"{SLOW_EMA_PERIOD}-Day EMA",
                ema_slow_val=_fmt_index_pts(slt.ndx_exact if slt else None),
                ema_slow_buf_label=f"{SLOW_EMA_PERIOD}-Day EMA (-{buf_pct_label}%)",
                ema_slow_buf_val=_fmt_index_pts(slt.ndx_buffer if slt else None),
                footer_text="Fidelity.com → Trade → Conditional → Contingent",
            )

        # Card 2: QQQ (Fidelity Price Alerts)
        with card_qqq:
            qqq_current_str = format_price_cell(analysis.qqq_quote)
            fast_note_html = ""
            slow_note_html = ""
            if ft:
                cls45 = "status-pill-above" if ft.is_qqq_above else "status-pill-below"
                icon45 = "🟢" if ft.is_qqq_above else "🔴"
                lbl45 = "above" if ft.is_qqq_above else "below"
                fast_note_html = (
                    f"{icon45} Currently <span class='{cls45}'>{lbl45} {FAST_EMA_PERIOD}-Day EMA "
                    f"({ft.qqq_distance_pct:+.2f}%)</span>"
                )
            if slt:
                cls235 = "status-pill-above" if slt.is_qqq_above else "status-pill-below"
                icon235 = "🟢" if slt.is_qqq_above else "🔴"
                lbl235 = "above" if slt.is_qqq_above else "below"
                slow_note_html = (
                    f"{icon235} Currently <span class='{cls235}'>{lbl235} {SLOW_EMA_PERIOD}-Day EMA "
                    f"({slt.qqq_distance_pct:+.2f}%)</span>"
                )

            _render_trigger_card(
                title=SIGNAL_SYMBOL,
                badge="Price Alerts",
                current_val=qqq_current_str,
                ema_fast_label=f"{FAST_EMA_PERIOD}-Day EMA",
                ema_fast_val=_fmt_price(ft.qqq_exact if ft else None),
                ema_fast_buf_label=f"{FAST_EMA_PERIOD}-Day EMA (-{buf_pct_label}%)",
                ema_fast_buf_val=_fmt_price(ft.qqq_buffer if ft else None),
                ema_slow_label=f"{SLOW_EMA_PERIOD}-Day EMA",
                ema_slow_val=_fmt_price(slt.qqq_exact if slt else None),
                ema_slow_buf_label=f"{SLOW_EMA_PERIOD}-Day EMA (-{buf_pct_label}%)",
                ema_slow_buf_val=_fmt_price(slt.qqq_buffer if slt else None),
                footer_text="Exact QQQ signal levels for Fidelity Alerts",
                ema_fast_note_html=fast_note_html,
                ema_slow_note_html=slow_note_html,
            )

        # Card 3: TQQQ Same-Day (~3x Leverage Projection)
        with card_tqqq:
            tqqq_current_str = format_price_cell(analysis.tqqq_quote)
            _render_trigger_card(
                title=TRADE_SYMBOL,
                badge="Same-Day (~3×)",
                current_val=tqqq_current_str,
                ema_fast_label=f"{FAST_EMA_PERIOD}-Day EMA Est.",
                ema_fast_val=_fmt_price(ft.tqqq_same_day_equiv if ft else None),
                ema_fast_buf_label=f"{FAST_EMA_PERIOD}-Day Est. (-{buf_pct_label}%)",
                ema_fast_buf_val=_fmt_price(ft.tqqq_buffer if ft else None),
                ema_slow_label=f"{SLOW_EMA_PERIOD}-Day EMA Est.",
                ema_slow_val=_fmt_price(slt.tqqq_same_day_equiv if slt else None),
                ema_slow_buf_label=f"{SLOW_EMA_PERIOD}-Day Est. (-{buf_pct_label}%)",
                ema_slow_buf_val=_fmt_price(slt.tqqq_buffer if slt else None),
                footer_text="Intraday ~3× estimate — valid today only (resets daily)",
            )

        # ==========================================================
        # Section 4: Interactive 1-Year Synchronized Chart (Option A)
        # ==========================================================
        if analysis.history_df is not None and not analysis.history_df.empty:
            st.markdown("---")
            st.subheader(f"📉 {SIGNAL_SYMBOL} 1-Year Trend & ADX Chart")
            st.caption(
                "Scroll to zoom and drag to pan both panels in lockstep. "
                "Hover any date for a synchronized crosshair with Close, 45 EMA, 235 EMA, and 14-Day ADX."
            )
            st.altair_chart(_build_linked_price_adx_chart(analysis.history_df), use_container_width=True)

    # ==========================================================
    # Section 5: Your Current TQQQ Position (User-Scoped)
    # ==========================================================
    st.markdown("---")
    st.subheader(f"💼 Your Current {TRADE_SYMBOL} Position")

    pos_col1, pos_col2 = st.columns([1, 3])
    with pos_col1:
        render_price_metric(f"{TRADE_SYMBOL} Live Price", analysis.tqqq_quote, show_mapping=False)

    with pos_col2:
        if not current_user or not isinstance(current_user, dict) or not current_user.get("email"):
            st.info("Sign in to view your personal TQQQ holdings.")
        else:
            current_user_id = current_user.get("id")
            if current_user_id is None:
                user_rec = get_or_create_user_record(session, current_user["email"])
                current_user_id = user_rec.id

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
                    PortfolioSnapshots.snapshot_at,
                )
                .join(PortfolioSnapshots, BrokerageAccounts.id == PortfolioSnapshots.account_id)
                .where(
                    BrokerageAccounts.user_id == current_user_id,
                    PortfolioSnapshots.symbol.ilike(f"{TRADE_SYMBOL}%"),
                )
                .order_by(BrokerageAccounts.account_number, PortfolioSnapshots.symbol)
            )
            tqqq_rows = session.execute(stmt).fetchall()

            equity_rows = [
                r
                for r in tqqq_rows
                if (r.asset_type or ASSET_EQUITY) == ASSET_EQUITY
                and (r.symbol or "").strip().upper() == TRADE_SYMBOL
            ]
            option_rows = [
                r for r in tqqq_rows if (r.asset_type or ASSET_EQUITY) == ASSET_OPTION
            ]

            if not equity_rows and not option_rows:
                st.info(
                    f"No {TRADE_SYMBOL} shares or option contracts found in your uploaded portfolio."
                )
                st.page_link("pages/2_Uploads.py", label="Upload Fidelity CSV →", icon="📤")
            else:
                if equity_rows:
                    st.markdown(f"**{TRADE_SYMBOL} Shares**")
                    eq_table = []
                    for r in equity_rows:
                        live_mv_str = format_market_value_cell(r.total_quantity, analysis.tqqq_quote)
                        pl_str = "Unavailable"
                        if (
                            analysis.tqqq_quote is not None
                            and analysis.tqqq_quote.is_available
                            and analysis.tqqq_quote.price is not None
                            and r.basis is not None
                            and r.total_quantity is not None
                        ):
                            mv = float(r.total_quantity) * analysis.tqqq_quote.price
                            pl = mv - float(r.basis)
                            pl_pct = (pl / float(r.basis)) * 100.0 if float(r.basis) != 0 else 0.0
                            pl_str = f"${pl:+,.2f} ({pl_pct:+.2f}%)"

                        eq_table.append(
                            {
                                "Account": r.account_number,
                                "Shares": _fmt_qty(r.total_quantity),
                                "Avg Cost": _fmt_currency_dash(r.avg_cost),
                                "Basis": _fmt_currency_dash(r.basis),
                                "Live Price": format_price_cell(analysis.tqqq_quote),
                                "Live Market Value": live_mv_str,
                                "Unrealized P/L": pl_str,
                            }
                        )
                    st.dataframe(pd.DataFrame(eq_table), use_container_width=True, hide_index=True)

                if option_rows:
                    latest_snap = max(
                        (r.snapshot_at for r in option_rows if r.snapshot_at is not None),
                        default=None,
                    )
                    snap_str = format_et_timestamp(latest_snap) if latest_snap else "time of upload"
                    st.markdown(f"**{TRADE_SYMBOL} Options Contracts**")
                    st.caption(
                        f"ℹ️ Prices are based on value at time of upload ({snap_str}). Live pricing coming in the future."
                    )
                    opt_table = [
                        {
                            "Account": r.account_number,
                            "Contract": r.symbol,
                            "Description": r.description or "",
                            "Contracts": _fmt_qty(r.total_quantity),
                            "Avg Cost": _fmt_currency_dash(r.avg_cost),
                            "Basis": _fmt_currency_dash(r.basis),
                            "Upload Value": _fmt_currency_dash(r.value),
                        }
                        for r in option_rows
                    ]
                    st.dataframe(pd.DataFrame(opt_table), use_container_width=True, hide_index=True)

except Exception as exc:
    st.error(f"An error occurred loading TQQQ Manager: {exc}")
finally:
    session.close()

st.markdown("---")
st.caption("Tactical Portfolio Engine v1.0.0")
