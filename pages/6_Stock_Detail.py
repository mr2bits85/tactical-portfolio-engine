"""
Tactical Portfolio Engine - Stock Detail Page
Full single-symbol research & inspection view:
- Live fail-closed price (ET) & per-account position breakdown (if held)
- All Seeking Alpha ratings (Quant w/ pastel badge, SA Analysts, Wall Street, Quant Ranking)
- Interactive 1-year Price & Moving Averages chart (Altair, toggleable 20 EMA / 50 / 100 / 200 SMA)
- Complete calculated technicals used by the engine (MACD, RSI, ATR, ADX, SMAs, 52W High, Falling Knife)
- Per-user personal Notes persisted in user_ticker_settings.notes
"""
from datetime import datetime, timezone
import html
import os
import sys
from typing import List, Optional

import altair as alt
import pandas as pd
import streamlit as st
from sqlalchemy import select

sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from auth import get_current_user, get_or_create_user_record
from csv_parser import ASSET_EQUITY
from database import SessionLocal
from fundamentals_service import (
    DEFAULT_FUNDAMENTALS_TTL_HOURS,
    FundamentalsService,
    resolve_target_price,
)
from market_data_service import DEFAULT_MAX_AGE_MINUTES, EASTERN_TZ, MarketDataService
from models import BrokerageAccounts, PortfolioSnapshots
from portfolio_strategy_service import (
    ASSIGNABLE_BUCKETS,
    BUCKET_CORE,
    BUCKET_DO_NOT_TRADE,
    BUCKET_MOMENTUM,
    BUCKET_UNASSIGNED,
    CONVICTION_LABELS,
    CONVICTION_MAX_AGE_DAYS,
    QUALITY_STRONG,
    QUALITY_WEAK,
    THESIS_EXIT_PLAN,
    THESIS_HOLD_ONLY,
    THESIS_INTACT,
    MarketRegimeSnapshot,
    PortfolioStrategyService,
    classify_quant_rating,
    compute_market_regime,
    compute_stock_technicals,
    evaluate_core_position,
    evaluate_pass1_quality,
    evaluate_pass2_technicals,
    resolve_sector_etf,
)
from quant_ratings_service import QUANT_RATING_MAX_AGE_DAYS, QuantRatingsService
from security_guardrails import (
    SecurityGuardrailService,
    classify_security,
)
from ui_components import (
    escape_md_dollars,
    format_et_timestamp,
    format_market_value_cell,
    format_price_cell,
    render_price_metric,
    render_quant_rating_breakdown,
    render_sidebar,
)

st.set_page_config(
    page_title="Tactical Portfolio Engine - Stock Detail",
    page_icon="🔎",
    layout="wide",
)

MA_OPTIONS = ["20-Day EMA", "50-Day SMA", "100-Day SMA", "200-Day SMA"]


def load_css():
    css_path = os.path.join(os.path.dirname(os.path.dirname(__file__)), "assets", "style.css")
    if os.path.exists(css_path):
        with open(css_path) as f:
            st.markdown(f"<style>{f.read()}</style>", unsafe_allow_html=True)


def _fmt_currency(value: Optional[float]) -> str:
    if value is None or pd.isna(value):
        return "—"
    return f"${float(value):,.2f}"


def _fmt_num(value: Optional[float], decimals: int = 2, suffix: str = "") -> str:
    if value is None or pd.isna(value):
        return "—"
    return f"{float(value):,.{decimals}f}{suffix}"


def _fmt_qty(value: Optional[float]) -> str:
    if value is None or pd.isna(value):
        return "—"
    num = float(value)
    if num.is_integer():
        return f"{int(num):,}"
    return f"{num:,.4f}".rstrip("0").rstrip(".")


def _fmt_large_usd(value: Optional[float]) -> str:
    if value is None or pd.isna(value):
        return "—"
    num = float(value)
    sign = "-" if num < 0 else ""
    a = abs(num)
    if a >= 1e12:
        return f"{sign}${a / 1e12:.2f}T"
    if a >= 1e9:
        return f"{sign}${a / 1e9:.2f}B"
    if a >= 1e6:
        return f"{sign}${a / 1e6:.1f}M"
    return f"{sign}${a:,.0f}"


def _grade_pill_html(label: str, grade: Optional[str]) -> str:
    if not grade:
        return ""
    letter = grade[0].upper()
    cls = {
        "A": "grade-a",
        "B": "grade-b",
        "C": "grade-c",
        "D": "grade-d",
        "F": "grade-f",
    }.get(letter, "grade-c")
    return f'<span class="grade-pill {cls}">{html.escape(label)}: <strong>{html.escape(grade)}</strong></span>'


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


def _build_stock_price_ma_chart(
    symbol: str,
    ohlcv_df: pd.DataFrame,
    selected_mas: List[str],
) -> alt.LayerChart:
    """Build an interactive 1-year Price + toggleable Moving Averages Altair chart."""
    df = ohlcv_df.copy()
    if isinstance(df.columns, pd.MultiIndex):
        level0 = [str(c[0]) for c in df.columns]
        if "Close" in level0:
            df.columns = [str(c[0]) for c in df.columns]
        else:
            df.columns = [str(c[-1]) for c in df.columns]

    close = pd.to_numeric(df["Close"], errors="coerce").dropna().sort_index()
    chart_df = pd.DataFrame({"Close": close})
    chart_df["20-Day EMA"] = close.ewm(span=20, adjust=False).mean()
    if len(close) >= 50:
        chart_df["50-Day SMA"] = close.rolling(50).mean()
    if len(close) >= 100:
        chart_df["100-Day SMA"] = close.rolling(100).mean()
    if len(close) >= 200:
        chart_df["200-Day SMA"] = close.rolling(200).mean()

    one_year = chart_df.tail(252).copy()
    one_year["Date"] = pd.to_datetime(one_year.index)
    one_year = one_year.reset_index(drop=True)

    active_cols = ["Close"] + [m for m in selected_mas if m in one_year.columns]
    melted = one_year[["Date"] + active_cols].melt(
        id_vars="Date",
        var_name="Series",
        value_name="Price",
    ).dropna(subset=["Price"])

    rename_map = {"Close": f"{symbol} Close"}
    melted["Series"] = melted["Series"].replace(rename_map)

    palette = {
        f"{symbol} Close": "#1f77b4",
        "20-Day EMA": "#10b981",
        "50-Day SMA": "#ff7f0e",
        "100-Day SMA": "#8b5cf6",
        "200-Day SMA": "#dc2626",
    }
    domain = [rename_map.get(c, c) for c in active_cols]
    color_scale = alt.Scale(domain=domain, range=[palette[d] for d in domain])

    x_zoom = alt.selection_interval(name="detail_x_zoom", bind="scales", encodings=["x"])
    nearest = alt.selection_point(
        name="detail_hover",
        nearest=True,
        on="pointerover",
        fields=["Date"],
        empty=False,
    )

    tooltips = [
        alt.Tooltip("Date:T", title="Date", format="%Y-%m-%d"),
        alt.Tooltip("Close:Q", title=f"{symbol} Close", format="$,.2f"),
    ]
    for m in selected_mas:
        if m in one_year.columns:
            tooltips.append(alt.Tooltip(f"{m}:Q", title=m, format="$,.2f"))

    lines = (
        alt.Chart(melted)
        .mark_line(strokeWidth=2)
        .encode(
            x=alt.X("Date:T", title="Date"),
            y=alt.Y("Price:Q", title="Price ($)", scale=alt.Scale(zero=False)),
            color=alt.Color("Series:N", scale=color_scale, legend=alt.Legend(orient="top", title=None)),
        )
    )
    selector = (
        alt.Chart(one_year)
        .mark_rule(opacity=0)
        .encode(x="Date:T", tooltip=tooltips)
        .add_params(nearest, x_zoom)
    )
    hover_rule = (
        alt.Chart(one_year)
        .mark_rule(color="#888888", strokeDash=[3, 3], strokeWidth=1)
        .encode(x="Date:T")
        .transform_filter(nearest)
    )
    hover_points = (
        alt.Chart(melted)
        .mark_point(filled=True, size=55)
        .encode(
            x="Date:T",
            y=alt.Y("Price:Q", scale=alt.Scale(zero=False)),
            color=alt.Color("Series:N", scale=color_scale, legend=None),
        )
        .transform_filter(nearest)
    )

    return (lines + selector + hover_rule + hover_points).properties(height=360)


load_css()
current_user = get_current_user()
render_sidebar(current_user)

if not current_user or not isinstance(current_user, dict) or not current_user.get("email"):
    st.error("Unable to identify the current user. Set DEV_USER_EMAIL in .streamlit/secrets.toml for local testing.")
    st.stop()

# One-shot flash messages
detail_flash = st.session_state.pop("stock_detail_flash", None)
if detail_flash:
    st.success(escape_md_dollars(detail_flash))

session = SessionLocal()
try:
    current_user_id = current_user.get("id")
    if current_user_id is None:
        user_record = get_or_create_user_record(session, current_user["email"])
        current_user_id = user_record.id

    # Fetch user's held equity symbols for quick switching
    held_stmt = (
        select(PortfolioSnapshots.symbol)
        .join(BrokerageAccounts, BrokerageAccounts.id == PortfolioSnapshots.account_id)
        .where(
            BrokerageAccounts.user_id == current_user_id,
            PortfolioSnapshots.asset_type == ASSET_EQUITY,
        )
        .distinct()
        .order_by(PortfolioSnapshots.symbol)
    )
    held_symbols = [
        (s or "").strip().upper()
        for s in session.execute(held_stmt).scalars().all()
        if s and str(s).strip()
    ]

    # Resolve target symbol from URL query param, session state, or default
    qp_sym = st.query_params.get("symbol")
    if isinstance(qp_sym, list):
        qp_sym = qp_sym[0] if qp_sym else None
    initial_sym = (
        (qp_sym or "").strip().upper()
        or (st.session_state.get("selected_detail_symbol") or "").strip().upper()
        or (held_symbols[0] if held_symbols else "AMD")
    )

    # Top Navigation, Symbol Search & External Seeking Alpha Link
    sa_url_sym = initial_sym.replace("/", ".").replace("-", ".")
    top_c1, top_c2, top_c3, top_c4, top_c5, top_c6 = st.columns([2.2, 1.15, 0.75, 0.85, 1.15, 1.05])
    with top_c1:
        st.title(f"🔎 Stock Detail: {initial_sym}")
        st.caption(
            f"Live prices expire after {DEFAULT_MAX_AGE_MINUTES} min; Quant Ratings expire after {QUANT_RATING_MAX_AGE_DAYS} days (both fail closed)."
        )
    with top_c2:
        st.write("")
        typed_sym = st.text_input(
            "Jump to Symbol",
            value=initial_sym,
            placeholder="e.g., AMD, AVGO, SPY",
            label_visibility="collapsed",
            key=f"stock_detail_symbol_input_{initial_sym}",
        )
    with top_c3:
        st.write("")
        if st.button("🔍 Load", type="primary", use_container_width=True, key="stock_detail_load_btn"):
            cleaned = (typed_sym or "").strip().upper()
            if cleaned:
                st.session_state["selected_detail_symbol"] = cleaned
                st.query_params["symbol"] = cleaned
                st.rerun()
    with top_c4:
        st.write("")
        force_refresh = st.button(
            "🔄 Refresh",
            use_container_width=True,
            key="stock_detail_refresh_btn",
        )
    with top_c5:
        st.write("")
        st.link_button(
            "🔗 Seeking Alpha",
            f"https://seekingalpha.com/symbol/{sa_url_sym}",
            use_container_width=True,
            help=f"Open {sa_url_sym} on Seeking Alpha in a new tab.",
        )
    with top_c6:
        st.write("")
        st.page_link("pages/1_Portfolio.py", label="← Portfolio", use_container_width=True)

    symbol = initial_sym
    st.session_state["selected_detail_symbol"] = symbol

    market_service = MarketDataService(session)
    quant_service = QuantRatingsService(session)
    strategy_service = PortfolioStrategyService(session)
    fundamentals_service = FundamentalsService(session)
    guardrail_service = SecurityGuardrailService(session)

    force_fund_refresh = bool(st.session_state.pop(f"force_fund_refresh_{symbol}", False))

    with st.spinner(f"Loading live quote, Seeking Alpha ratings, fundamentals, and 2-year history for {symbol}..."):
        quote = market_service.get_quote(
            symbol,
            broker_name=None,
            force_refresh=force_refresh,
            auto_fetch_missing=True,
        )
        hist_res = market_service.get_historical_data(
            symbol,
            period="2y",
            interval="1d",
            broker_name=None,
        )
        quant_res = quant_service.get_rating(symbol, broker_name=None)
        fund_snap = fundamentals_service.get_fundamentals(
            symbol,
            broker_name=None,
            auto_fetch=True,
            force_refresh=force_fund_refresh,
            include_recency=True,
        )

    if fund_snap.cooldown_remaining_seconds > 0:
        mins = max(1, (fund_snap.cooldown_remaining_seconds + 59) // 60)
        st.info(
            f"⏳ Analyst/fundamentals refresh cooldown active (~{mins} min remaining) to protect Yahoo Finance rate limits."
        )

    # 3-Tier Tax-Trap & Security Warning Classifier (combines SA + yfinance summary + Admin Override)
    ov_map = guardrail_service.get_override_map()
    f_meta = fund_snap.fundamentals if (fund_snap.is_available and fund_snap.fundamentals) else {}
    eff_name = (
        (quant_res.name if quant_res else None)
        or f_meta.get("longName")
        or f_meta.get("shortName")
    )
    eff_ac = (
        (quant_res.asset_class if quant_res else None)
        or ("ETF" if (fund_snap.quote_type or "").upper() == "ETF" else None)
    )
    eff_ind = (quant_res.sector_industry if quant_res else None) or fund_snap.industry or f_meta.get("category")
    eff_mcap = (quant_res.market_cap if quant_res else None) or f_meta.get("marketCap")

    guardrail = classify_security(
        symbol=symbol,
        name=eff_name,
        asset_class=eff_ac,
        sector_industry=eff_ind,
        market_cap=eff_mcap,
        summary_flags=fund_snap.summary_risk_flags,
        override=ov_map.get(symbol),
    )

    # Unmistakable Top-of-Page Guardrail Warning Banners
    if guardrail.is_flagged:
        details_list = guardrail.flag_details()
        if guardrail.risk_tier == 1:
            items_html = "".join(
                f"<div><strong>{html.escape(str(d['badge']))} — {html.escape(str(d['title']))}:</strong> "
                f"{html.escape(str(d['detail']))}</div>"
                for d in details_list
            )
            st.markdown(
                f'<div class="guardrail-banner-t1">'
                f'<div style="font-size:1.05rem;font-weight:800;margin-bottom:0.35rem;">'
                f'🚨 HIGH-RISK TAX TRAP WARNING — DO NOT BUY WITHOUT TAX REVIEW</div>'
                f'{items_html}</div>',
                unsafe_allow_html=True,
            )
        elif guardrail.risk_tier == 2:
            items_html = "".join(
                f"<div><strong>{html.escape(str(d['badge']))} — {html.escape(str(d['title']))}:</strong> "
                f"{html.escape(str(d['detail']))}</div>"
                for d in details_list
            )
            st.markdown(
                f'<div class="guardrail-banner-t2">'
                f'<div style="font-size:0.98rem;font-weight:700;margin-bottom:0.25rem;">'
                f'⚠️ Structural / Fee / Liquidity Caution</div>'
                f'{items_html}</div>',
                unsafe_allow_html=True,
            )
        else:
            items_html = "".join(
                f"<div><strong>{html.escape(str(d['badge']))}:</strong> {html.escape(str(d['detail']))}</div>"
                for d in details_list
            )
            st.markdown(
                f'<div class="guardrail-banner-t3">{items_html}</div>',
                unsafe_allow_html=True,
            )

    live_price = quote.price if (quote is not None and quote.is_available) else None
    tech = compute_stock_technicals(
        symbol=symbol,
        ohlcv_df=hist_res.data if (hist_res and hist_res.is_available) else None,
        fetched_at=hist_res.fetched_at if hist_res else None,
        live_price=live_price,
    )

    user_categories = strategy_service.get_user_categories(current_user_id)
    current_bucket = user_categories.get(symbol, BUCKET_UNASSIGNED)
    user_conviction = strategy_service.get_user_conviction(current_user_id, symbol)

    stock_sector_etf = resolve_sector_etf(
        sector=fund_snap.sector if (fund_snap and fund_snap.is_available) else None,
        sector_industry=eff_ind,
    )
    market_regime = _get_cached_market_regime(
        market_service,
        force_refresh=force_refresh,
        sector_etfs=[stock_sector_etf] if stock_sector_etf else None,
    )

    eval_bucket = BUCKET_MOMENTUM if current_bucket == BUCKET_MOMENTUM else BUCKET_CORE
    pass1 = evaluate_pass1_quality(
        symbol=symbol,
        live_price=live_price,
        technicals=tech,
        quant_rating_result=quant_res,
        market_regime=market_regime,
        conviction=user_conviction,
        fundamentals=fund_snap,
    )
    pass2 = evaluate_pass2_technicals(
        symbol=symbol,
        live_price=live_price,
        technicals=tech,
        bucket=eval_bucket,
    )

    core_eval = None
    if current_bucket == BUCKET_CORE:
        user_thesis_decisions = strategy_service.get_all_user_thesis_decisions(current_user_id)
        t_status, t_guardrail, t_decided_at = user_thesis_decisions.get(symbol, (None, None, None))
        core_eval = evaluate_core_position(
            symbol=symbol,
            live_price=live_price,
            technicals=tech,
            quant_rating_result=quant_res,
            thesis_status=t_status,
            thesis_guardrail_price=t_guardrail,
            thesis_decided_at=t_decided_at,
            pass1=pass1,
            fundamentals=fund_snap,
        )

        # Prominent Top-of-Page Core Thesis Review Banner (or Active Decision Summary)
        if core_eval.rule_name == "CORE_THESIS_REVIEW":
            reasons_txt = "; ".join(core_eval.review_reasons) if core_eval.review_reasons else "structural/fundamental trigger"
            retrig_txt = (
                f" **Re-triggered:** {core_eval.thesis_decision.retrigger_reason} "
                if (core_eval.thesis_decision and core_eval.thesis_decision.is_retriggered and core_eval.thesis_decision.retrigger_reason)
                else ""
            )
            st.error(
                escape_md_dollars(
                    f"🔍 **Thesis Review Needed ({reasons_txt}):**{retrig_txt} "
                    "Review the ratings, Wall Street targets, chart, technicals, and your personal notes below, "
                    "then select one of the three options at the **bottom of this page** to complete your Thesis Review."
                )
            )
        elif core_eval.rule_name in ("CORE_THESIS_CONFIRMED", "CORE_THESIS_HOLD_ONLY", "CORE_THESIS_EXIT_PLAN"):
            tr_c1, tr_c2 = st.columns([4.4, 1.2])
            with tr_c1:
                if core_eval.rule_name == "CORE_THESIS_CONFIRMED":
                    st.success(escape_md_dollars(f"**{core_eval.status_badge}** — {core_eval.position_plan}"))
                elif core_eval.rule_name == "CORE_THESIS_HOLD_ONLY":
                    st.info(escape_md_dollars(f"**{core_eval.status_badge}** — {core_eval.position_plan}"))
                else:
                    st.warning(escape_md_dollars(f"**{core_eval.status_badge}** — {core_eval.position_plan}"))
            with tr_c2:
                if st.button("← Back to Core", key=f"detail_top_back_core_{symbol}", use_container_width=True):
                    st.session_state["portfolio_active_tab"] = "CORE"
                    st.switch_page("pages/1_Portfolio.py")

    # ==========================================================
    # Section 1: Live Quote, Bucket Selector & Seeking Alpha Ratings
    # ==========================================================
    st.markdown("---")
    hdr_left, hdr_right = st.columns([1.4, 2.6])

    with hdr_left:
        render_price_metric(f"{symbol} Live Price", quote)
        if quote is None or not quote.is_available:
            st.warning(
                f"⚠️ Live quote failed for **`{symbol}`** (looked up as **`{quote.provider_symbol if quote else symbol}`**). "
                "Check **Settings → Symbol Mappings** if this ticker needs a Yahoo Finance translation."
            )
            st.page_link("pages/5_Settings.py", label="Fix in Settings → Symbol Mappings", icon="⚙️")

        b_idx = list(ASSIGNABLE_BUCKETS).index(current_bucket) if current_bucket in ASSIGNABLE_BUCKETS else 0
        new_bucket = st.selectbox(
            "Portfolio Bucket",
            options=list(ASSIGNABLE_BUCKETS),
            index=b_idx,
            key=f"detail_bucket_select_{symbol}",
        )
        if new_bucket != current_bucket:
            strategy_service.set_user_category(current_user_id, symbol, new_bucket)
            st.session_state["stock_detail_flash"] = f"Updated **{symbol}** bucket → **{new_bucket}**."
            st.rerun()
        if current_bucket == BUCKET_DO_NOT_TRADE:
            st.caption(
                "🔒 **Do Not Trade** — excluded from Core/Momentum triggers and the Action Center queue."
            )

        is_watched = strategy_service.is_in_watchlist(current_user_id, symbol)
        if is_watched:
            if st.button(
                "★ On Watchlist (Remove)",
                key=f"detail_wl_remove_{symbol}",
                use_container_width=True,
                help="Remove this ticker from your Deploy Capital Watchlist.",
            ):
                strategy_service.remove_from_watchlist(current_user_id, symbol)
                st.session_state["stock_detail_flash"] = f"Removed **{symbol}** from your Watchlist."
                st.rerun()
        else:
            if st.button(
                "⭐ Add to Watchlist",
                key=f"detail_wl_add_{symbol}",
                use_container_width=True,
                help="Track this ticker in Deploy Capital for Buy-Zone & Quality + Price rankings.",
            ):
                strategy_service.add_to_watchlist(current_user_id, symbol)
                st.session_state["stock_detail_flash"] = (
                    f"⭐ Added **{symbol}** to your Watchlist — view its Buy-Zone rank on **💰 Deploy Capital**."
                )
                st.rerun()

    with hdr_right:
        q_cls, q_text = classify_quant_rating(quant_res)
        st.markdown(
            f'<h4>⭐ Seeking Alpha Ratings &nbsp;'
            f'<span class="action-badge {q_cls}">{html.escape(q_text)}</span></h4>',
            unsafe_allow_html=True,
        )
        render_quant_rating_breakdown(quant_res)

        # Bundle B: Seeking Alpha Factor Grades, Dividends & Optional Ownership Flow
        q_metrics = quant_res.metrics if (quant_res and quant_res.is_available and isinstance(quant_res.metrics, dict)) else {}
        if q_metrics:
            fg = q_metrics.get("factor_grades") or {}
            efg = q_metrics.get("etf_grades") or {}
            pills: List[str] = []
            if fg:
                for k, lbl in (
                    ("valuation", "Valuation"),
                    ("growth", "Growth"),
                    ("profitability", "Profitability"),
                    ("momentum", "Momentum"),
                    ("eps_revisions", "EPS Rev."),
                ):
                    pills.append(_grade_pill_html(lbl, fg.get(k)))
            elif efg:
                for k, lbl in (
                    ("etf_momentum", "Momentum"),
                    ("etf_expenses", "Expenses"),
                    ("etf_dividends", "Dividends"),
                    ("etf_risk", "Risk"),
                    ("etf_liquidity", "Liquidity"),
                ):
                    pills.append(_grade_pill_html(lbl, efg.get(k)))
            pills = [p for p in pills if p]
            if pills:
                st.markdown(f'<div class="grade-strip">{"".join(pills)}</div>', unsafe_allow_html=True)

            meta_bits: List[str] = []
            if eff_ind:
                meta_bits.append(f"**Industry / Sub-Class:** {eff_ind}")
            if eff_mcap:
                cap_lbl = "AUM" if eff_ac == "ETF" else "Market Cap"
                meta_bits.append(f"**{cap_lbl}:** {_fmt_large_usd(eff_mcap)}")
            if q_metrics.get("days_at_quant_rating") is not None:
                meta_bits.append(f"**Days at Rating:** {q_metrics['days_at_quant_rating']}")
            if q_metrics.get("short_interest_pct") is not None:
                meta_bits.append(f"**Short Int:** {q_metrics['short_interest_pct']:.2f}%")
            if meta_bits:
                st.caption(escape_md_dollars(" · ".join(meta_bits)))

    # ==========================================================
    # Section 1A: Wall Street Consensus, Fundamentals & Dividends (Bundle B)
    # ==========================================================
    st.markdown("---")
    ws_hdr, ws_btn_col = st.columns([4.0, 1.4])
    with ws_hdr:
        st.subheader("🏦 Wall Street Consensus, Fundamentals & Dividends")
        cache_ts_txt = fund_snap.fetched_at_et_str if fund_snap.is_available else "Unavailable"
        st.caption(
            f"Shared {DEFAULT_FUNDAMENTALS_TTL_HOURS}h Postgres cache (never re-pulled on Price Refresh) · "
            f"Fundamentals Fetched: **{cache_ts_txt}**"
        )
    with ws_btn_col:
        st.write("")
        if st.button(
            "🔄 Refresh Fundamentals",
            use_container_width=True,
            key=f"detail_refresh_fund_{symbol}",
            help="Manual single-ticker refresh (5-min cooldown).",
        ):
            st.session_state[f"force_fund_refresh_{symbol}"] = True
            st.rerun()

    resolved_tgt = resolve_target_price(live_price, fund_snap, quant_res)
    f_col1, f_col2, f_col3 = st.columns(3)

    with f_col1:
        with st.container(border=True):
            st.markdown("#### 🎯 Wall Street Price Targets")
            if resolved_tgt.target_price is not None:
                up_str = (
                    f" ({resolved_tgt.live_upside_pct:+.1f}% vs live)"
                    if resolved_tgt.live_upside_pct is not None
                    else ""
                )
                st.write(escape_md_dollars(f"**Consensus Target:** {_fmt_currency(resolved_tgt.target_price)}{up_str}"))
                if resolved_tgt.target_low is not None and resolved_tgt.target_high is not None:
                    st.write(
                        escape_md_dollars(
                            f"**Range (Low – High):** {_fmt_currency(resolved_tgt.target_low)} – "
                            f"{_fmt_currency(resolved_tgt.target_high)}"
                        )
                    )
                if fund_snap.is_available and fund_snap.target_median_price is not None:
                    st.write(escape_md_dollars(f"**Median Target:** {_fmt_currency(fund_snap.target_median_price)}"))
                if fund_snap.is_available and fund_snap.recommendation_key:
                    rec_mean = f" ({fund_snap.recommendation_mean:.2f}/5)" if fund_snap.recommendation_mean else ""
                    st.write(f"**Consensus Rating:** {fund_snap.recommendation_key.upper()}{rec_mean}")
                if resolved_tgt.latest_action_date is not None:
                    st.write(f"**Latest Analyst Revision:** {resolved_tgt.latest_action_date.isoformat()}")
                st.caption(f"Source: {resolved_tgt.source_label}")
                if resolved_tgt.low_coverage_warning:
                    st.caption("⚠️ Low or unknown analyst coverage — treat target as directional only.")
            else:
                st.caption("No Wall Street price target available for this security.")

    with f_col2:
        with st.container(border=True):
            st.markdown("#### 📊 Key Fundamentals (Cached)")
            if fund_snap.is_available and f_meta:
                if eff_ac == "ETF":
                    exp_ratio = f_meta.get("netExpenseRatio")
                    st.write(f"**Net Expense Ratio:** {f'{exp_ratio:.2f}%' if exp_ratio is not None else '—'}")
                    st.write(f"**Category:** {f_meta.get('category') or eff_ind or '—'}")
                    st.write(f"**Trailing P/E:** {_fmt_num(f_meta.get('trailingPE'), 1)}")
                    st.write(f"**Beta:** {_fmt_num(f_meta.get('beta'), 2)}")
                else:
                    st.write(
                        f"**Fwd / Trail P/E:** {_fmt_num(f_meta.get('forwardPE'), 1)} / "
                        f"{_fmt_num(f_meta.get('trailingPE'), 1)}"
                    )
                    st.write(
                        f"**PEG Ratio / Beta:** {_fmt_num(f_meta.get('pegRatio'), 2)} / "
                        f"{_fmt_num(f_meta.get('beta'), 2)}"
                    )
                    rev_g = f_meta.get("revenueGrowth")
                    earn_g = f_meta.get("earningsGrowth")
                    st.write(
                        f"**Rev / Earn Growth:** "
                        f"{f'{rev_g * 100:+.1f}%' if rev_g is not None else '—'} / "
                        f"{f'{earn_g * 100:+.1f}%' if earn_g is not None else '—'}"
                    )
                    roe = f_meta.get("returnOnEquity")
                    inst = f_meta.get("heldPercentInstitutions")
                    st.write(
                        f"**ROE / Inst. Owned:** "
                        f"{f'{roe * 100:.1f}%' if roe is not None else '—'} / "
                        f"{f'{inst * 100:.1f}%' if inst is not None else '—'}"
                    )
                    st.write(
                        escape_md_dollars(
                            f"**Free Cash Flow / Cash:** {_fmt_large_usd(f_meta.get('freeCashflow'))} / "
                            f"{_fmt_large_usd(f_meta.get('totalCash'))}"
                        )
                    )
                    if f_meta.get("earningsDate"):
                        st.write(f"**Next Earnings Est.:** {f_meta['earningsDate']}")
            else:
                st.caption(f"Fundamentals unavailable ({fund_snap.error or 'not cached'}).")

    with f_col3:
        with st.container(border=True):
            st.markdown("#### 💵 Dividends & Ownership")
            sa_div = q_metrics.get("dividends") if isinstance(q_metrics.get("dividends"), dict) else {}
            div_rate = sa_div.get("rate_fwd") or sa_div.get("rate_ttm") or f_meta.get("dividendRate")
            live_yield_pct = (
                (float(div_rate) / live_price) * 100.0
                if (div_rate is not None and float(div_rate) > 0 and live_price is not None and live_price > 0)
                else None
            )
            payout_pct = sa_div.get("payout_ratio_pct")
            if payout_pct is None and f_meta.get("payoutRatio") is not None:
                payout_pct = round(float(f_meta["payoutRatio"]) * 100.0, 1)

            if div_rate is not None and float(div_rate) > 0:
                y_str = f"{live_yield_pct:.2f}% (live)" if live_yield_pct is not None else "—"
                st.write(escape_md_dollars(f"**Annual Div Rate / Yield:** {_fmt_currency(div_rate)} · **{y_str}**"))
                if payout_pct is not None:
                    p_flag = " ⚠️ High payout (income-focused)" if payout_pct > 65.0 else ""
                    st.write(f"**Payout Ratio:** {payout_pct:.1f}%{p_flag}")
                if sa_div.get("frequency"):
                    st.write(f"**Frequency:** {sa_div['frequency']}")
                if sa_div.get("ex_div_date") or f_meta.get("exDividendDate"):
                    st.write(f"**Ex-Div Date:** {sa_div.get('ex_div_date') or f_meta.get('exDividendDate')}")
                if sa_div.get("consecutive_years"):
                    st.write(f"**Consecutive Growth:** {sa_div['consecutive_years']}")
                d_pills = [
                    _grade_pill_html("Safety", sa_div.get("div_safety")),
                    _grade_pill_html("Growth", sa_div.get("div_growth")),
                ]
                d_pills = [p for p in d_pills if p]
                if d_pills:
                    st.markdown(f'<div class="grade-strip">{"".join(d_pills)}</div>', unsafe_allow_html=True)
            else:
                st.caption("No regular cash dividend reported (growth / reinvestment focused).")

            sa_own = q_metrics.get("ownership") if isinstance(q_metrics.get("ownership"), dict) else {}
            if sa_own:
                own_bits = []
                if sa_own.get("inst_total_last_qtr_pct") is not None:
                    own_bits.append(f"Inst Qtr: {sa_own['inst_total_last_qtr_pct']:+.2f}%")
                if sa_own.get("insiders_bought_last_qtr_pct") is not None:
                    own_bits.append(f"Insiders Bought Qtr: {sa_own['insiders_bought_last_qtr_pct']:.2f}%")
                if own_bits:
                    st.caption(" · ".join(own_bits))

    # ==========================================================
    # Section 1B: 3-Pass Assessment (Pass 1 Quality & RS + Pass 2 Zones)
    # ==========================================================
    st.markdown("---")
    st.subheader("🧭 Pass 1 (Quality & Relative Strength) & Pass 2 (Technical Posture & Zones)")
    st.caption(
        "Cost-basis-free evaluation — identical across all accounts and works on unowned watchlist stocks."
    )

    if pass1.divergence_warning:
        st.markdown(
            f'<div class="divergence-banner">{html.escape(pass1.divergence_warning)}</div>',
            unsafe_allow_html=True,
        )
        st.write("")
    if pass1.conviction_review_note:
        dismissed_set = st.session_state.setdefault("dismissed_conv_review_notes", set())
        note_sig = (symbol, pass1.conviction.score)
        if note_sig not in dismissed_set:
            cr_c1, cr_c2 = st.columns([5.2, 0.9])
            with cr_c1:
                st.info(pass1.conviction_review_note)
            with cr_c2:
                st.write("")
                if st.button("✕ Dismiss", key=f"detail_dismiss_conv_note_{symbol}", use_container_width=True):
                    dismissed_set.add(note_sig)
                    st.rerun()

    p1_col, p2_col = st.columns(2)
    with p1_col:
        with st.container(border=True):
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
            st.markdown(
                "".join(
                    [
                        '<h4>Pass 1 · Company Quality &amp; RS &nbsp;',
                        f'<span class="action-badge {q_mod}">{html.escape(pass1.quality_badge)}</span> ',
                        f'<span class="action-badge {rs_mod}">RS: {html.escape(pass1.rs_label)}</span></h4>',
                    ]
                ),
                unsafe_allow_html=True,
            )
            comp_txt = f"{pass1.composite_score:.2f} / 5.0" if pass1.composite_score is not None else "—"
            an_txt = f"{pass1.analyst_consensus_score:.2f} / 5.0" if pass1.analyst_consensus_score is not None else "—"
            fac_txt = f"{pass1.factor_health_score:.2f} / 5.0" if pass1.factor_health_score is not None else "—"
            st.write(
                f"**Composite Quality Score:** `{comp_txt}` · "
                f"**Analyst Consensus:** `{an_txt}` · "
                f"**Factor Health:** `{fac_txt}`"
            )
            rs20_txt = f"{pass1.rs_20d_pct:+.2f}%" if pass1.rs_20d_pct is not None else "—"
            rs60_txt = f"{pass1.rs_60d_pct:+.2f}%" if pass1.rs_60d_pct is not None else "—"
            if pass1.sector_etf and pass1.rs_sector_20d_pct is not None:
                st.write(
                    f"**Relative Strength (20d / 60d vs SPY):** `{rs20_txt}` / `{rs60_txt}` · "
                    f"**vs {pass1.sector_etf}:** `{pass1.rs_sector_20d_pct:+.2f}%` ({pass1.rs_sector_label})"
                )
            else:
                st.write(f"**Relative Strength vs. SPY (20d / 60d):** `{rs20_txt}` / `{rs60_txt}`")
            st.write(f"**My Conviction ({CONVICTION_MAX_AGE_DAYS}d expiry):** {pass1.conviction.label}")
            if pass1.reasons:
                st.write(escape_md_dollars(f"**Key Signals:** {'; '.join(pass1.reasons)}"))
            else:
                st.write("**Key Signals:** Neutral / Developing")

    with p2_col:
        with st.container(border=True):
            st.markdown(
                "".join(
                    [
                        '<h4>Pass 2 · Technical Posture &amp; Zones &nbsp;',
                        f'<span class="action-badge posture">{html.escape(pass2.posture_badge)}</span></h4>',
                    ]
                ),
                unsafe_allow_html=True,
            )
            buy_z_txt = (
                f"${pass2.buy_zone_low:,.2f} – ${pass2.buy_zone_high:,.2f} ({pass2.buy_zone_label})"
                if pass2.buy_zone_low is not None and pass2.buy_zone_high is not None
                else "Unavailable"
            )
            bounce_txt = (
                f"${pass2.bounce_target_price:,.2f} ({pass2.bounce_target_label})"
                if pass2.bounce_target_price is not None
                else "Unavailable"
            )
            floor_txt = (
                f"${pass2.structural_floor:,.2f} ({pass2.structural_floor_label})"
                if pass2.structural_floor is not None
                else "Unavailable"
            )
            st.write(escape_md_dollars(f"**Pullback Buy Zone:** {buy_z_txt}"))
            st.write(escape_md_dollars(f"**Bounce / Trim Target:** {bounce_txt}"))
            st.write(escape_md_dollars(f"**Structural Floor ({eval_bucket}):** {floor_txt}"))
            st.caption(escape_md_dollars(f"🔭 {pass2.forward_add_note}"))

    # ==========================================================
    # Section 2: Your Position Summary (Per-Account Breakdown if Owned)
    # ==========================================================
    pos_stmt = (
        select(
            BrokerageAccounts.account_number,
            PortfolioSnapshots.description,
            PortfolioSnapshots.total_quantity,
            PortfolioSnapshots.avg_cost,
            PortfolioSnapshots.basis,
            PortfolioSnapshots.earnings_date,
            PortfolioSnapshots.div_ex_date,
            PortfolioSnapshots.snapshot_at,
        )
        .join(PortfolioSnapshots, BrokerageAccounts.id == PortfolioSnapshots.account_id)
        .where(
            BrokerageAccounts.user_id == current_user_id,
            PortfolioSnapshots.symbol == symbol,
            PortfolioSnapshots.asset_type == ASSET_EQUITY,
        )
        .order_by(BrokerageAccounts.account_number)
    )
    pos_rows = session.execute(pos_stmt).fetchall()

    if pos_rows:
        st.markdown("---")
        st.subheader("💼 Your Position Across Accounts")
        total_shares = sum(float(r.total_quantity or 0.0) for r in pos_rows)
        basis_vals = [float(r.basis) for r in pos_rows if r.basis is not None]
        total_basis = sum(basis_vals) if basis_vals else None
        w_avg_cost = (total_basis / total_shares) if (total_basis is not None and total_shares > 0) else None

        p1, p2, p3, p4 = st.columns(4)
        p1.metric("Total Shares", _fmt_qty(total_shares))
        p2.metric("Weighted Avg Cost", _fmt_currency(w_avg_cost))
        p3.metric("Live Market Value", format_market_value_cell(total_shares, quote))
        if live_price is not None and total_basis is not None:
            pl_amt = (total_shares * live_price) - total_basis
            pl_pct = (pl_amt / total_basis) * 100.0 if total_basis != 0 else 0.0
            p4.metric("Total Unrealized P/L", f"${pl_amt:+,.2f}", delta=f"{pl_pct:+.2f}%")
        else:
            p4.metric("Total Unrealized P/L", "Unavailable")

        acct_table = []
        for r in pos_rows:
            qty = float(r.total_quantity or 0.0)
            mv_str = format_market_value_cell(qty, quote)
            pl_str = "Unavailable"
            if live_price is not None and r.basis is not None:
                pl = (qty * live_price) - float(r.basis)
                pl_p = (pl / float(r.basis)) * 100.0 if float(r.basis) != 0 else 0.0
                pl_str = f"${pl:+,.2f} ({pl_p:+.2f}%)"
            acct_table.append(
                {
                    "Account": r.account_number,
                    "Shares": _fmt_qty(qty),
                    "Avg Cost": _fmt_currency(r.avg_cost),
                    "Basis": _fmt_currency(r.basis),
                    "Live Market Value": mv_str,
                    "Unrealized P/L": pl_str,
                    "Earnings Date": r.earnings_date or "—",
                    "Div Ex-Date": r.div_ex_date or "—",
                }
            )
        st.dataframe(pd.DataFrame(acct_table), use_container_width=True, hide_index=True)

    # ==========================================================
    # Section 3: Interactive 1-Year Price & Moving Averages Chart
    # ==========================================================
    st.markdown("---")
    st.subheader(f"📉 {symbol} 1-Year Price & Moving Averages")
    if hist_res and hist_res.is_available and hist_res.data is not None and not hist_res.data.empty:
        default_mas = (
            ["20-Day EMA", "50-Day SMA"]
            if current_bucket == BUCKET_MOMENTUM
            else ["50-Day SMA", "200-Day SMA"]
        )
        selected_mas = st.multiselect(
            "Moving Averages Overlay",
            options=MA_OPTIONS,
            default=default_mas,
            key=f"detail_ma_select_{symbol}",
        )
        st.altair_chart(
            _build_stock_price_ma_chart(symbol, hist_res.data, selected_mas),
            use_container_width=True,
        )
        st.caption(
            f"Scroll to zoom, drag to pan, hover any date for values. "
            f"Daily bars as of **{tech.latest_bar_date or 'N/A'}** "
            f"(fetched {format_et_timestamp(hist_res.fetched_at)})."
        )
    else:
        st.warning(
            f"⚠️ Historical price chart unavailable for **{symbol}** "
            f"({hist_res.error if hist_res else 'No data returned'})."
        )

    # ==========================================================
    # Section 4: Full Calculated Technical Indicators
    # ==========================================================
    st.markdown("---")
    st.subheader("🧮 Calculated Technical Indicators")
    if tech.is_available:
        t_col1, t_col2, t_col3 = st.columns(3)

        with t_col1:
            with st.container(border=True):
                st.markdown("#### Trend & Moving Averages")
                st.write(f"**Trend Classification:** {tech.trend_label}")
                st.write(f"**Falling Knife Filter:** {'🔪 Active (Buy Suppressed)' if tech.is_falling_knife else '✅ Clear'}")
                st.write(f"**20-Day EMA:** {_fmt_currency(tech.ema_20)}")
                slope_txt = (
                    f" ({tech.sma_50_slope_pct:+.2f}% / 10d)"
                    if tech.sma_50_slope_pct is not None
                    else ""
                )
                st.write(f"**50-Day SMA:** {_fmt_currency(tech.sma_50)}{slope_txt}")
                st.write(f"**100-Day SMA:** {_fmt_currency(tech.sma_100)}")
                st.write(f"**200-Day SMA:** {_fmt_currency(tech.sma_200)}")

        with t_col2:
            with st.container(border=True):
                st.markdown("#### Momentum & Oscillators")
                st.write(f"**RSI (14-Day Wilder):** {_fmt_num(tech.rsi_14, 1)}")
                macd_state = "—"
                if tech.macd_line is not None and tech.macd_signal is not None:
                    macd_state = "🟢 Bullish" if tech.macd_line >= tech.macd_signal else "🔴 Bearish"
                st.write(f"**MACD Status:** {macd_state}")
                st.write(f"**MACD Line (12/26):** {_fmt_num(tech.macd_line, 3)}")
                st.write(f"**MACD Signal (9):** {_fmt_num(tech.macd_signal, 3)}")
                st.write(f"**ADX (14-Day Wilder):** {_fmt_num(tech.adx_14, 1)}")
                st.write(f"**+DI / -DI:** {_fmt_num(tech.plus_di, 1)} / {_fmt_num(tech.minus_di, 1)}")

        with t_col3:
            with st.container(border=True):
                st.markdown("#### Volatility & Range Levels")
                atr_pct = (
                    (tech.atr_14 / live_price) * 100.0
                    if (tech.atr_14 is not None and live_price is not None and live_price > 0)
                    else None
                )
                atr_pct_str = f" ({atr_pct:.2f}% of price)" if atr_pct is not None else ""
                st.write(f"**ATR (14-Day Wilder):** {_fmt_currency(tech.atr_14)}{atr_pct_str}")
                dd_str = ""
                if tech.high_52 is not None and live_price is not None and tech.high_52 > 0:
                    dd = ((live_price - tech.high_52) / tech.high_52) * 100.0
                    dd_str = f" ({dd:+.2f}%)"
                st.write(f"**52-Week High:** {_fmt_currency(tech.high_52)}{dd_str}")
                st.write(f"**10-Day Swing Low:** {_fmt_currency(tech.low_10)}")
                st.write(f"**Daily Bars Analyzed:** {tech.bar_count:,}")
                st.write(f"**Latest Daily Bar:** {tech.latest_bar_date or '—'}")
    else:
        st.info(f"Calculated technical indicators unavailable: {tech.error or 'Insufficient history'}")

    # ==========================================================
    # Section 5: Expiring Personal Conviction (1–5, 30-day TTL)
    # ==========================================================
    st.markdown("---")
    st.subheader(f"🎯 My Conviction for {symbol}")
    st.caption(
        f"Optional personal conviction (1–5) automatically expires after **{CONVICTION_MAX_AGE_DAYS} days** (fail-closed) "
        "so stale views never linger. High conviction never hides objective warnings — it triggers a Divergence alert instead."
    )

    conv_left, conv_right = st.columns([2.5, 1.5])
    with conv_left:
        if user_conviction.is_available and user_conviction.expires_at is not None:
            st.info(
                f"Active Conviction: **{user_conviction.label}** · "
                f"Updated {format_et_timestamp(user_conviction.updated_at)} · "
                f"Expires **{format_et_timestamp(user_conviction.expires_at)}**"
            )
        elif user_conviction.is_expired:
            st.warning(
                f"⏰ Previous Conviction (**{user_conviction.raw_score}/5**) expired on "
                f"**{format_et_timestamp(user_conviction.expires_at)}** — currently ignored until you reconfirm."
            )
        else:
            st.caption("Current Conviction: **— Not Rated** (`NULL` in database — not factored into calculations).")

        conv_options: List[int] = [1, 2, 3, 4, 5]
        default_choice: Optional[int] = (
            int(user_conviction.score)
            if user_conviction.is_available and user_conviction.score in CONVICTION_LABELS
            else None
        )
        picked_raw = st.segmented_control(
            f"Select Conviction Level for {symbol} (1–5)",
            options=conv_options,
            selection_mode="single",
            default=default_choice,
            key=f"detail_conv_pill_{symbol}",
        )
        picked_score: Optional[int] = int(picked_raw) if picked_raw is not None else None
        st.caption(
            f"Selected: **{CONVICTION_LABELS[picked_score]}**"
            if picked_score in CONVICTION_LABELS
            else "Selected: **— Not Rated** (`NULL` — tap any number 1–5 to rate)"
        )
    with conv_right:
        st.write("")
        st.write("")
        save_lbl = "💾 Save Conviction (30d)" if picked_score is not None else "💾 Save as Not Rated"
        if st.button(
            save_lbl,
            type="primary",
            use_container_width=True,
            key=f"detail_save_conviction_{symbol}",
        ):
            strategy_service.set_user_conviction(current_user_id, symbol, picked_score)
            if picked_score is not None:
                st.session_state["stock_detail_flash"] = (
                    f"✅ Saved conviction **{CONVICTION_LABELS[picked_score]}** for **{symbol}** "
                    f"(valid for {CONVICTION_MAX_AGE_DAYS} days)."
                )
            else:
                st.session_state["stock_detail_flash"] = (
                    f"Removed personal conviction for **{symbol}** (now **— Not Rated**)."
                )
            st.rerun()
        if st.button(
            "🗑️ Remove Conviction",
            use_container_width=True,
            disabled=not (user_conviction.is_available or user_conviction.is_expired),
            key=f"detail_clear_conviction_{symbol}",
            help="Clears personal conviction back to Not Rated (NULL).",
        ):
            strategy_service.set_user_conviction(current_user_id, symbol, None)
            st.session_state.pop(f"detail_conv_pill_{symbol}", None)
            st.session_state["stock_detail_flash"] = f"Removed personal conviction for **{symbol}** (now **— Not Rated**)."
            st.rerun()

    # ==========================================================
    # Section 6: Personal Notes (Per-User, Persisted in Cloud SQL)
    # ==========================================================
    st.markdown("---")
    st.subheader(f"📝 Personal Notes for {symbol}")
    st.caption("Private to your user account — saved in Cloud SQL (`user_ticker_settings.notes`).")

    existing_notes = strategy_service.get_user_ticker_notes(current_user_id, symbol)
    with st.form(f"stock_notes_form_{symbol}", clear_on_submit=False):
        notes_input = st.text_area(
            f"Notes for {symbol}",
            value=existing_notes,
            height=150,
            placeholder="Record your investment thesis, earnings catalysts, entry targets, or reasons for holding...",
            label_visibility="collapsed",
        )
        if st.form_submit_button("💾 Save Notes", type="primary"):
            strategy_service.set_user_ticker_notes(current_user_id, symbol, notes_input)
            st.session_state["stock_detail_flash"] = f"✅ Saved personal notes for **{symbol}**."
            st.rerun()

    # ==========================================================
    # Section 7: Core Thesis Review Decision Panel (Bottom of Page)
    # ==========================================================
    if core_eval is not None and (
        core_eval.rule_name == "CORE_THESIS_REVIEW"
        or core_eval.has_review_trigger
        or (core_eval.thesis_decision is not None and core_eval.thesis_decision.is_active)
    ):
        st.markdown("---")
        st.subheader(f"🧭 Core Thesis Review for {symbol}")

        if core_eval.rule_name == "CORE_THESIS_REVIEW" or not (
            core_eval.thesis_decision is not None and core_eval.thesis_decision.is_active
        ):
            reasons_txt = "; ".join(core_eval.review_reasons) if core_eval.review_reasons else "structural/fundamental trigger"
            guardrail_val = core_eval.zones.review_floor
            guardrail_lbl = (
                f" (${_fmt_currency(guardrail_val).lstrip('$')})"
                if guardrail_val is not None
                else ""
            )
            st.warning(
                escape_md_dollars(
                    f"**Review Triggered:** {reasons_txt}. "
                    f"Select your decision below — **Intact** and **Hold & Watch** both lock an automatic guardrail floor at "
                    f"**{_fmt_currency(guardrail_val)}** ({core_eval.zones.review_floor_label}) and auto-recheck after 45 days."
                )
            )
            td1, td2, td3 = st.columns([1.8, 1.8, 1.4])
            with td1:
                if st.button(
                    f"🛡️ Intact — Open to Adding{guardrail_lbl}",
                    type="primary",
                    key=f"detail_thesis_intact_{symbol}",
                    use_container_width=True,
                ):
                    strategy_service.set_user_thesis_decision(
                        user_id=current_user_id,
                        symbol=symbol,
                        thesis_status=THESIS_INTACT,
                        guardrail_price=guardrail_val,
                    )
                    st.session_state["core_just_decided_symbol"] = symbol
                    st.session_state["portfolio_active_tab"] = "CORE"
                    st.session_state["stock_detail_flash"] = (
                        f"🛡️ Completed Thesis Review for **{symbol}** → **Intact — Open to Adding**"
                        + (f" (guardrail **{_fmt_currency(guardrail_val)}**)." if guardrail_val else ".")
                    )
                    st.rerun()
            with td2:
                if st.button(
                    f"⏸️ Hold & Watch — No New Capital{guardrail_lbl}",
                    key=f"detail_thesis_hold_{symbol}",
                    use_container_width=True,
                ):
                    strategy_service.set_user_thesis_decision(
                        user_id=current_user_id,
                        symbol=symbol,
                        thesis_status=THESIS_HOLD_ONLY,
                        guardrail_price=guardrail_val,
                    )
                    st.session_state["core_just_decided_symbol"] = symbol
                    st.session_state["portfolio_active_tab"] = "CORE"
                    st.session_state["stock_detail_flash"] = (
                        f"⏸️ Completed Thesis Review for **{symbol}** → **Hold & Watch (No New Capital)**"
                        + (f" (guardrail **{_fmt_currency(guardrail_val)}**)." if guardrail_val else ".")
                    )
                    st.rerun()
            with td3:
                if st.button(
                    "✂️ Weakened (Exit Plan)",
                    key=f"detail_thesis_exit_{symbol}",
                    use_container_width=True,
                ):
                    strategy_service.set_user_thesis_decision(
                        user_id=current_user_id,
                        symbol=symbol,
                        thesis_status=THESIS_EXIT_PLAN,
                    )
                    st.session_state["core_just_decided_symbol"] = symbol
                    st.session_state["portfolio_active_tab"] = "CORE"
                    st.session_state["stock_detail_flash"] = (
                        f"✂️ Completed Thesis Review for **{symbol}** → **Exit / Trim Plan**."
                    )
                    st.rerun()
        else:
            with st.container(border=True):
                st.markdown(f"#### Active Decision: {core_eval.status_badge}")
                st.write(escape_md_dollars(f"**🛡️ Existing Shares Plan:** {core_eval.position_plan}"))
                if core_eval.rule_name != "CORE_THESIS_EXIT_PLAN":
                    st.write(escape_md_dollars(f"**➕ Adding Capital Plan:** {core_eval.forward_add_note}"))
                ab1, ab2, _ab_sp = st.columns([1.4, 1.4, 2.8])
                with ab1:
                    if st.button(
                        "← Back to Portfolio (Core)",
                        type="primary",
                        key=f"detail_btm_back_core_{symbol}",
                        use_container_width=True,
                    ):
                        st.session_state["portfolio_active_tab"] = "CORE"
                        st.switch_page("pages/1_Portfolio.py")
                with ab2:
                    if st.button(
                        "↩️ Change Thesis Decision",
                        key=f"detail_btm_reset_decision_{symbol}",
                        use_container_width=True,
                    ):
                        strategy_service.clear_user_thesis_decision(current_user_id, symbol)
                        st.session_state["stock_detail_flash"] = (
                            f"Cleared Thesis Decision for **{symbol}** — choose a new option below."
                        )
                        st.rerun()

except Exception as exc:
    st.error(f"An error occurred loading Stock Detail: {exc}")
finally:
    session.close()

st.markdown("---")
st.caption("Tactical Portfolio Engine v1.0.0")
