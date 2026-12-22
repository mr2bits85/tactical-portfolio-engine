"""
Reusable fail-closed Streamlit UI components for displaying market prices,
Seeking Alpha Quant Ratings, shared sidebar navigation, and Eastern Time (ET)
timestamps across Tactical Portfolio Engine.

Enforces Core Mandate #1 (Price & Data Integrity):
- Every displayed price or rating is paired with an explicit Eastern Time timestamp.
- Stale, missing, or failed quotes/ratings never display stale numbers.
"""
import html
import math
import re
from typing import Any, Optional

import pandas as pd

from market_breadth_service import (
    OSCILLATOR_OVERBOUGHT,
    OSCILLATOR_OVERSOLD,
    SMA50_OVERHEATED_PCT,
    SMA50_WASHOUT_PCT,
    MarketBreadthService,
    MarketBreadthSnapshot,
    classify_sma50_breadth,
)
from market_data_service import PriceQuote, format_et_timestamp
from quant_ratings_service import QuantRatingResult

try:
    import altair as alt
except ImportError:
    alt = None  # type: ignore

try:
    import streamlit as st
except ImportError:
    st = None  # type: ignore


def render_sidebar(current_user: Any) -> None:
    """Render the consistent sidebar navigation across all TPE pages."""
    if st is None:
        raise RuntimeError("Streamlit is required to call render_sidebar.")

    with st.sidebar:
        st.title("Navigation")
        st.page_link("app.py", label="Dashboard", icon="🏠")
        st.page_link("pages/0_Action_Center.py", label="Action Center", icon="🎯")
        st.page_link("pages/1_Portfolio.py", label="Portfolio", icon="📈")
        st.page_link("pages/9_Options.py", label="Options", icon="⚡")
        st.page_link("pages/7_Deploy_Capital.py", label="Deploy Capital", icon="💰")
        st.page_link("pages/2_Uploads.py", label="Uploads", icon="📤")
        st.page_link("pages/3_TQQQ_Manager.py", label="TQQQ Manager", icon="📊")
        st.page_link("pages/4_Discovery.py", label="Discovery", icon="🔍")
        st.page_link("pages/6_Stock_Detail.py", label="Stock Detail", icon="📋")
        st.page_link("pages/5_Settings.py", label="Settings", icon="⚙️")
        st.page_link("pages/8_Guide_Wiki.py", label="Guide & Wiki", icon="📖")

        st.markdown("---")
        if current_user:
            email = (
                current_user.get("email", "Unknown")
                if isinstance(current_user, dict)
                else str(current_user)
            )
            st.success(f"Logged in as: {email}")
            if isinstance(current_user, dict) and current_user.get("role") == "admin":
                st.success("🔑 Admin")
        else:
            st.warning("Running in development mode")


def render_wiki_link_button(
    topic: str,
    label: str = "📖 Guide",
    key: Optional[str] = None,
    help_text: Optional[str] = None,
    use_container_width: bool = True,
) -> None:
    """
    Render a compact contextual button that jumps directly to a specific topic
    in the in-app Guide & Wiki (`pages/8_Guide_Wiki.py`).
    """
    if st is None:
        raise RuntimeError("Streamlit is required to call render_wiki_link_button.")

    btn_key = key or f"wiki_jump_{topic}"
    tooltip = help_text or "Open the Guide & Wiki directly to this page's formulas, terms, and worked examples."
    if st.button(
        label,
        key=btn_key,
        help=tooltip,
        use_container_width=use_container_width,
    ):
        st.session_state["wiki_selected_topic"] = topic
        st.session_state["_wiki_last_qp"] = topic
        st.session_state["_wiki_clear_search_pending"] = True
        st.query_params["topic"] = topic
        st.switch_page("pages/8_Guide_Wiki.py")


def escape_md_dollars(text: Optional[str]) -> str:
    """Escape literal '$' signs so Streamlit Markdown never triggers KaTeX math mode."""
    if not text:
        return ""
    return re.sub(r"(?<!\\)\$", r"\\$", str(text))


def format_price_cell(quote: Optional[PriceQuote]) -> str:
    """Format a live price for tables, failing closed to 'Unavailable'."""
    if quote is None or not quote.is_available or quote.price is None:
        return "Unavailable"
    return f"${quote.price:,.2f}"


def format_market_value_cell(
    quantity: Optional[float],
    quote: Optional[PriceQuote],
) -> str:
    """Compute and format live market value (`quantity * live_price`), failing closed."""
    if (
        quantity is None
        or quote is None
        or not quote.is_available
        or quote.price is None
    ):
        return "Unavailable"
    try:
        qty = float(quantity)
    except (TypeError, ValueError):
        return "Unavailable"
    return f"${qty * quote.price:,.2f}"


def format_fetched_cell(quote: Optional[PriceQuote]) -> str:
    """Format the Eastern Time timestamp or explicit stale/error status for tables."""
    if quote is None:
        return "Unavailable"
    if quote.is_available:
        return quote.fetched_at_et_str
    if quote.is_stale:
        if quote.fetched_at is not None:
            return f"Stale (last: {quote.fetched_at_et_str})"
        return "Stale / Unavailable"
    return "Fetch failed"


def format_quant_rating_cell(rating: Optional[QuantRatingResult]) -> str:
    """Format a Quant Rating for tables, strictly failing closed to '—' when stale/missing."""
    if rating is None or not rating.is_available or rating.quant_rating is None:
        return "—"
    return f"{rating.quant_rating:.2f}"


def format_optional_rating_score(score: Optional[float]) -> str:
    """Format an optional Seeking Alpha numeric rating (SA Analysts / Wall Street)."""
    if score is None:
        return "—"
    return f"{score:.2f}"


def render_price_metric(
    label: str,
    quote: Optional[PriceQuote],
    show_mapping: bool = True,
) -> None:
    """
    Render a Streamlit metric card enforcing fail-closed Price Integrity.
    Always displays an explicit Eastern Time 'Last Fetched' timestamp when available,
    and 'Unavailable' (never a stale price) when stale or failed.
    """
    if st is None:
        raise RuntimeError("Streamlit is required to call render_price_metric.")

    if quote is not None and quote.is_available and quote.price is not None:
        delta = (
            f"{quote.daily_change_pct:+.2f}%"
            if quote.daily_change_pct is not None
            else None
        )
        st.metric(label=label, value=f"${quote.price:,.2f}", delta=delta)
        mapping_note = ""
        if show_mapping and quote.provider_symbol and quote.provider_symbol != quote.raw_symbol:
            mapping_note = f" | Mapped: {quote.raw_symbol} → {quote.provider_symbol}"
        st.caption(f"Last Fetched: {quote.fetched_at_et_str}{mapping_note}")
        return

    # Fail-closed display: never render a stale or failed price
    st.metric(label=label, value="Unavailable")
    if quote is None:
        st.caption("⚠️ Live price unavailable")
    elif quote.is_stale and quote.fetched_at is not None:
        st.caption(f"⚠️ Stale (last fetched {quote.fetched_at_et_str}) — click Refresh")
    else:
        reason = quote.error or "Live price unavailable"
        st.caption(f"⚠️ {reason}")


def render_quant_rating_breakdown(rating: Optional[QuantRatingResult]) -> None:
    """
    Render the full fail-closed Seeking Alpha ratings breakdown for a single symbol
    (Quant Rating, SA Analyst Rating, Wall Street Rating, Quant Ranking, Updated ET).
    """
    if st is None:
        raise RuntimeError("Streamlit is required to call render_quant_rating_breakdown.")

    if rating is None:
        st.info("Seeking Alpha Quant Rating: Unavailable")
        return

    if rating.is_available and rating.quant_rating is not None:
        c1, c2, c3, c4 = st.columns(4)
        c1.metric("Quant Rating", f"{rating.quant_rating:.2f}")
        c2.metric("SA Analysts", format_optional_rating_score(rating.sa_analyst_rating))
        c3.metric("Wall Street", format_optional_rating_score(rating.wall_street_rating))
        c4.metric(
            "Quant Ranking",
            f"#{rating.quant_ranking:,}" if rating.quant_ranking is not None else "—",
        )

        meta_parts = [f"Ratings Updated: {rating.uploaded_at_et_str}"]
        if rating.asset_class:
            meta_parts.append(f"Type: {rating.asset_class}")
        if rating.name:
            meta_parts.append(rating.name)
        if rating.matched_symbol and rating.matched_symbol != rating.raw_symbol:
            meta_parts.append(f"Matched: {rating.raw_symbol} → {rating.matched_symbol}")
        st.caption(" | ".join(meta_parts))
        return

    # Fail-closed display: never render expired numeric ratings
    if rating.is_stale and rating.uploaded_at is not None:
        st.warning(
            f"⚠️ Seeking Alpha ratings for **{rating.raw_symbol}** expired "
            f"(older than {rating.max_age_days} days; last uploaded {rating.uploaded_at_et_str}). "
            "Upload fresh Seeking Alpha `.xlsx` exports on the **Uploads** page."
        )
    else:
        st.info(
            f"ℹ️ No fresh Seeking Alpha Quant Rating on file for **{rating.raw_symbol}**."
        )


def render_breadth_scan_button(
    session: Any,
    key: str,
    label: str = "🔄 Run Breadth Scan",
    button_type: str = "secondary",
    flash_session_key: str = "breadth_scan_flash",
) -> None:
    """
    Render an explicit S&P 500 Market Breadth scan button that enforces the
    shared 15-minute cooldown in Postgres and shows live chunked progress.
    """
    if st is None:
        raise RuntimeError("Streamlit is required to call render_breadth_scan_button.")

    breadth_svc = MarketBreadthService(session)
    cooldown_rem = breadth_svc.get_cooldown_remaining_minutes()
    btn_help = (
        f"On cooldown ({cooldown_rem:.0f} min remaining) to protect Yahoo Finance rate limits."
        if cooldown_rem > 0
        else "Runs a 1-year S&P 500 breadth scan (~15–30s in polite chunks) and saves shared results to Postgres."
    )
    btn_label = f"⏳ Scan Ready in {int(round(cooldown_rem))}m" if cooldown_rem > 0 else label

    if st.button(
        btn_label,
        type=button_type,
        disabled=cooldown_rem > 0,
        use_container_width=True,
        help=btn_help,
        key=key,
    ):
        with st.status("Running S&P 500 Market Breadth Scan...", expanded=True) as status_box:
            result = breadth_svc.run_breadth_scan(
                force=False,
                progress_callback=lambda msg: status_box.write(msg),
            )
            if result.success:
                status_box.update(label="Market Breadth scan complete!", state="complete", expanded=False)
                st.session_state[flash_session_key] = ("success", result.message)
                st.rerun()
            elif result.skipped_cooldown:
                status_box.update(label="Breadth scan on cooldown", state="complete", expanded=False)
                st.session_state[flash_session_key] = ("info", result.message)
                st.rerun()
            else:
                status_box.update(label="Breadth scan failed", state="error", expanded=True)
                st.error(escape_md_dollars(result.message))


def render_market_regime_strip(
    regime: Any,
    breadth_snapshot: Optional[MarketBreadthSnapshot] = None,
) -> None:
    """
    Render the unified 6-card Market Regime Strip across Home Dashboard and Portfolio:
      Row 1 (Live Macro):    SPY Trend | Volatility ^VIX | Rotation IWM vs SPY
      Row 2 (Cached Breadth): S&P Short-Range Oscillator | % S&P 500 > 50 SMA | SPY RVOL
    Strictly fail-closed on missing or stale breadth scans (0 API calls on render).
    """
    if st is None:
        raise RuntimeError("Streamlit is required to call render_market_regime_strip.")

    cards_html = []

    # --- Row 1: Live Macro Anchors (SPY, ^VIX, IWM vs SPY) ---
    if regime is not None and getattr(regime, "is_available", False):
        spy_val = f"${regime.spy_price:,.2f}" if regime.spy_price is not None else "—"
        spy_1d = f"{regime.spy_ret_1d_pct:+.2f}% 1d" if regime.spy_ret_1d_pct is not None else "—"
        spy_20d = f"{regime.spy_ret_20d_pct:+.1f}% 20d" if regime.spy_ret_20d_pct is not None else "—"
        spy_sub = f"SPY {spy_val} ({spy_1d} · {spy_20d})"
        spy_title_val = str(regime.spy_trend_label)

        vix_val = f"{regime.vix_level:.2f}" if regime.vix_level is not None else "—"
        vix_5d = (
            f"5d change: {regime.vix_5d_change_pct:+.1f}%"
            if regime.vix_5d_change_pct is not None
            else "CBOE Volatility Index"
        )
        vix_tag = ""
        if regime.vix_level is not None:
            if regime.vix_level >= 25.0:
                vix_tag = " · 🔴 Elevated"
            elif regime.vix_level >= 18.0:
                vix_tag = " · 🟡 Watchful"
            else:
                vix_tag = " · 🟢 Calm"
        vix_title_val = f"{vix_val}{vix_tag}"

        iwm_20d = (
            f"IWM vs SPY 20d: {regime.iwm_vs_spy_20d_pct:+.1f}%"
            if regime.iwm_vs_spy_20d_pct is not None
            else "IWM vs SPY: —"
        )
        ts_txt = format_et_timestamp(regime.fetched_at) if regime.fetched_at else "—"
        iwm_title_val = str(regime.breadth_label)
        iwm_sub = f"{iwm_20d} · {ts_txt}"
    else:
        spy_title_val, spy_sub = "Unavailable", "SPY history unavailable"
        vix_title_val, vix_sub = "Unavailable", "^VIX history unavailable"
        vix_5d = vix_sub
        iwm_title_val, iwm_sub = "Unavailable", "IWM vs SPY unavailable"

    cards_html.extend(
        [
            '<div class="regime-item">'
            '<span class="regime-label">Market Regime · SPY</span>'
            f'<span class="regime-value">{html.escape(spy_title_val)}</span>'
            f'<span class="regime-sub">{html.escape(spy_sub)}</span>'
            "</div>",
            '<div class="regime-item">'
            '<span class="regime-label">Volatility · ^VIX</span>'
            f'<span class="regime-value">{html.escape(vix_title_val)}</span>'
            f'<span class="regime-sub">{html.escape(vix_5d)}</span>'
            "</div>",
            '<div class="regime-item">'
            '<span class="regime-label">Rotation · IWM vs. SPY</span>'
            f'<span class="regime-value">{html.escape(iwm_title_val)}</span>'
            f'<span class="regime-sub">{html.escape(iwm_sub)}</span>'
            "</div>",
        ]
    )

    # --- Row 2: Cached S&P 500 Breadth Internals (0 API calls, fail-closed) ---
    if breadth_snapshot is not None and breadth_snapshot.is_available:
        osc_pct = (
            f"{breadth_snapshot.cramer_proxy_pct:+.2f}%"
            if breadth_snapshot.cramer_proxy_pct is not None
            else "—"
        )
        osc_val = f"{breadth_snapshot.oscillator_label} ({osc_pct})"
        ad_txt = (
            f"{breadth_snapshot.advances} Adv / {breadth_snapshot.declines} Dec"
            if (breadth_snapshot.advances is not None and breadth_snapshot.declines is not None)
            else "Adv/Dec —"
        )
        mcc_txt = (
            f"McClellan {breadth_snapshot.mcclellan_osc:+.1f}"
            if breadth_snapshot.mcclellan_osc is not None
            else "McClellan —"
        )
        osc_tone_cls = f"tone-{breadth_snapshot.oscillator_tone}"

        sma50_pct = (
            f"{breadth_snapshot.pct_above_50sma:.1f}%"
            if breadth_snapshot.pct_above_50sma is not None
            else "—"
        )
        sma50_lbl = classify_sma50_breadth(breadth_snapshot.pct_above_50sma)
        sma50_val = f"{sma50_pct} · {sma50_lbl}" if breadth_snapshot.pct_above_50sma is not None else "Unavailable"
        sma200_txt = (
            f"> 200 SMA: {breadth_snapshot.pct_above_200sma:.1f}%"
            if breadth_snapshot.pct_above_200sma is not None
            else "> 200 SMA: —"
        )
        rana_txt = f"RANA {breadth_snapshot.rana:+.0f}" if breadth_snapshot.rana is not None else ""
        sma50_sub = f"{sma200_txt}" + (f" · {rana_txt}" if rana_txt else "")

        if breadth_snapshot.spy_rvol is not None:
            rvol_val = f"{breadth_snapshot.spy_rvol:.2f}x · {breadth_snapshot.spy_rvol_label}"
        else:
            rvol_val = "Unavailable"
        close_rng = (
            f"Close: {breadth_snapshot.spy_close_range_label}"
            if breadth_snapshot.spy_close_range_pos is not None
            else "Close: —"
        )
        scanned_txt = f"Scanned {breadth_snapshot.scanned_at_et_str}"

        cards_html.extend(
            [
                f'<div class="regime-item {html.escape(osc_tone_cls)}">'
                '<span class="regime-label">S&amp;P Short-Range Oscillator</span>'
                f'<span class="regime-value">{html.escape(osc_val)}</span>'
                f'<span class="regime-sub">{html.escape(ad_txt)} · {html.escape(mcc_txt)}</span>'
                "</div>",
                '<div class="regime-item">'
                '<span class="regime-label">S&amp;P 500 &gt; 50-Day SMA</span>'
                f'<span class="regime-value">{html.escape(sma50_val)}</span>'
                f'<span class="regime-sub">{html.escape(sma50_sub)}</span>'
                "</div>",
                '<div class="regime-item">'
                '<span class="regime-label">SPY Intraday RVOL</span>'
                f'<span class="regime-value">{html.escape(rvol_val)}</span>'
                f'<span class="regime-sub">{html.escape(close_rng)} · {html.escape(scanned_txt)}</span>'
                "</div>",
            ]
        )
    else:
        is_stale = bool(breadth_snapshot is not None and breadth_snapshot.is_stale)
        status_val = "Stale" if is_stale else "Not Scanned"
        sub_txt = (
            f"Last scanned {breadth_snapshot.scanned_at_et_str} — click Run Breadth Scan"
            if (is_stale and breadth_snapshot is not None and breadth_snapshot.scanned_at is not None)
            else "Click Run Breadth Scan to populate S&P 500 breadth"
        )
        cards_html.extend(
            [
                '<div class="regime-item tone-stale">'
                '<span class="regime-label">S&amp;P Short-Range Oscillator</span>'
                f'<span class="regime-value">{html.escape(status_val)}</span>'
                f'<span class="regime-sub">{html.escape(sub_txt)}</span>'
                "</div>",
                '<div class="regime-item tone-stale">'
                '<span class="regime-label">S&amp;P 500 &gt; 50-Day SMA</span>'
                f'<span class="regime-value">{html.escape(status_val)}</span>'
                '<span class="regime-sub">50d &amp; 200d breadth available after scan</span>'
                "</div>",
                '<div class="regime-item tone-stale">'
                '<span class="regime-label">SPY Intraday RVOL</span>'
                f'<span class="regime-value">{html.escape(status_val)}</span>'
                '<span class="regime-sub">Intraday RVOL &amp; close range available after scan</span>'
                "</div>",
            ]
        )

    st.markdown(f'<div class="regime-strip">{"".join(cards_html)}</div>', unsafe_allow_html=True)


def render_deploy_breadth_banner(breadth_snapshot: Optional[MarketBreadthSnapshot]) -> None:
    """
    Render a subtle contextual Market Breadth banner on Deploy Capital ONLY when
    the S&P Short-Range Oscillator is fresh and at an extreme (>= +4% or <= -4%).
    """
    if st is None:
        raise RuntimeError("Streamlit is required to call render_deploy_breadth_banner.")
    if (
        breadth_snapshot is None
        or not breadth_snapshot.is_available
        or breadth_snapshot.cramer_proxy_pct is None
    ):
        return

    osc = breadth_snapshot.cramer_proxy_pct
    ts_str = breadth_snapshot.scanned_at_et_str
    sma50_bit = (
        f" · {breadth_snapshot.pct_above_50sma:.1f}% of S&P 500 > 50 SMA"
        if breadth_snapshot.pct_above_50sma is not None
        else ""
    )

    if osc >= OSCILLATOR_OVERBOUGHT:
        banner_html = (
            '<div class="breadth-banner-overbought">'
            f'<strong>🔴 Market Stretched (S&amp;P Oscillator {osc:+.2f}% · Overbought)</strong> — '
            "Be selective with new entries and consider keeping Tranche 2 dry for pullbacks."
            f'<span class="breadth-banner-meta">Last Scanned: {html.escape(ts_str)}{html.escape(sma50_bit)}</span>'
            "</div>"
        )
        st.markdown(banner_html, unsafe_allow_html=True)
    elif osc <= OSCILLATOR_OVERSOLD:
        banner_html = (
            '<div class="breadth-banner-oversold">'
            f'<strong>🟢 Market Oversold (S&amp;P Oscillator {osc:+.2f}% · Oversold)</strong> — '
            "Historically favorable contrarian risk/reward for top-ranked Buy Zones."
            f'<span class="breadth-banner-meta">Last Scanned: {html.escape(ts_str)}{html.escape(sma50_bit)}</span>'
            "</div>"
        )
        st.markdown(banner_html, unsafe_allow_html=True)


def render_breadth_deep_dive(breadth_snapshot: Optional[MarketBreadthSnapshot]) -> None:
    """
    Render the collapsible Market Breadth Deep Dive panel:
    - KPI summary row
    - Stacked 2-panel Altair chart (S&P Short-Range Oscillator + McClellan Oscillator, shared crosshair)
    - Toggle for % S&P 500 > 50-Day SMA (+ 200-Day SMA) trend chart
    - Contextual Recovery Confidence Scorecard (active only during stressed/oversold regimes)
    """
    if st is None:
        raise RuntimeError("Streamlit is required to call render_breadth_deep_dive.")

    if breadth_snapshot is None or not breadth_snapshot.is_available:
        reason = (
            breadth_snapshot.stale_reason
            if (breadth_snapshot is not None and breadth_snapshot.stale_reason)
            else "No fresh S&P 500 Market Breadth scan on file yet."
        )
        st.info(f"ℹ️ {escape_md_dollars(reason)}")
        return

    bar_str = breadth_snapshot.latest_bar_date.isoformat() if breadth_snapshot.latest_bar_date else "—"
    st.caption(
        f"Last Scanned: **{breadth_snapshot.scanned_at_et_str}** · "
        f"Latest Trading Day: **{bar_str}** · "
        f"Universe: **{breadth_snapshot.constituents_scanned}/{breadth_snapshot.constituents_requested}** S&P 500 constituents"
    )

    # 1. KPI Summary Row
    m1, m2, m3, m4, m5 = st.columns(5)
    osc_val = f"{breadth_snapshot.cramer_proxy_pct:+.2f}%" if breadth_snapshot.cramer_proxy_pct is not None else "—"
    m1.metric("S&P Oscillator", osc_val, delta=breadth_snapshot.oscillator_label, delta_color="off")

    ad_val = (
        f"{breadth_snapshot.advances} / {breadth_snapshot.declines}"
        if (breadth_snapshot.advances is not None and breadth_snapshot.declines is not None)
        else "—"
    )
    rana_delta = f"RANA {breadth_snapshot.rana:+.0f}" if breadth_snapshot.rana is not None else None
    m2.metric("Advances / Declines", ad_val, delta=rana_delta, delta_color="off")

    mcc_val = f"{breadth_snapshot.mcclellan_osc:+.1f}" if breadth_snapshot.mcclellan_osc is not None else "—"
    mcc_delta = (
        "Positive Breadth"
        if (breadth_snapshot.mcclellan_osc is not None and breadth_snapshot.mcclellan_osc > 0)
        else ("Negative Breadth" if breadth_snapshot.mcclellan_osc is not None else None)
    )
    m3.metric("McClellan Oscillator", mcc_val, delta=mcc_delta, delta_color="off")

    sma50_val = f"{breadth_snapshot.pct_above_50sma:.1f}%" if breadth_snapshot.pct_above_50sma is not None else "—"
    sma200_delta = (
        f"200 SMA: {breadth_snapshot.pct_above_200sma:.1f}%"
        if breadth_snapshot.pct_above_200sma is not None
        else None
    )
    m4.metric("S&P 500 > 50 SMA", sma50_val, delta=sma200_delta, delta_color="off")

    rvol_val = f"{breadth_snapshot.spy_rvol:.2f}x" if breadth_snapshot.spy_rvol is not None else "—"
    rvol_sub = (
        f"{breadth_snapshot.spy_rvol_label} · {breadth_snapshot.spy_close_range_label}"
        if breadth_snapshot.spy_rvol is not None
        else "Unavailable"
    )
    m5.metric("SPY RVOL & Close", rvol_val, delta=rvol_sub, delta_color="off")

    # 2. Stacked 2-Panel Interactive Altair Chart (Oscillator + McClellan)
    if alt is not None and breadth_snapshot.history:
        hist_df = pd.DataFrame(
            [
                {
                    "Date": pd.Timestamp(p.bar_date),
                    "Oscillator": p.cramer_proxy_pct,
                    "McClellan": p.mcclellan_osc,
                    "RANA": p.rana,
                    "Advances": p.advances,
                    "Declines": p.declines,
                    "Pct50SMA": p.pct_above_50sma,
                    "Pct200SMA": p.pct_above_200sma,
                    "MccSign": "Positive" if (p.mcclellan_osc is not None and p.mcclellan_osc >= 0) else "Negative",
                }
                for p in breadth_snapshot.history
            ]
        )
        if not hist_df.empty:
            nearest = alt.selection_point(
                nearest=True,
                on="pointerover",
                fields=["Date"],
                empty=False,
            )
            tooltips = [
                alt.Tooltip("Date:T", title="Date", format="%Y-%m-%d"),
                alt.Tooltip("Oscillator:Q", title="S&P Oscillator (%)", format="+.2f"),
                alt.Tooltip("McClellan:Q", title="McClellan Osc", format="+.1f"),
                alt.Tooltip("Advances:Q", title="Advances", format=".0f"),
                alt.Tooltip("Declines:Q", title="Declines", format=".0f"),
                alt.Tooltip("RANA:Q", title="RANA", format="+.0f"),
                alt.Tooltip("Pct50SMA:Q", title="% > 50 SMA", format=".1f"),
            ]

            # Top Panel: MarketEdge-style S&P Short-Range Oscillator (-4% / +4% bands)
            osc_min = float(hist_df["Oscillator"].min()) if hist_df["Oscillator"].notna().any() else -6.0
            osc_max = float(hist_df["Oscillator"].max()) if hist_df["Oscillator"].notna().any() else 6.0
            y_lo = min(-6.5, math.floor(osc_min - 1.0))
            y_hi = max(6.5, math.ceil(osc_max + 1.0))

            osc_line = (
                alt.Chart(hist_df)
                .mark_line(color="#2563eb", strokeWidth=2.2)
                .encode(
                    x=alt.X("Date:T", title=None),
                    y=alt.Y(
                        "Oscillator:Q",
                        title="S&P Short-Range Oscillator (%)",
                        scale=alt.Scale(domain=[y_lo, y_hi]),
                    ),
                )
            )
            ob_rule = (
                alt.Chart(pd.DataFrame({"y": [OSCILLATOR_OVERBOUGHT]}))
                .mark_rule(color="#dc2626", strokeDash=[6, 4], strokeWidth=1.4)
                .encode(y="y:Q")
            )
            os_rule = (
                alt.Chart(pd.DataFrame({"y": [OSCILLATOR_OVERSOLD]}))
                .mark_rule(color="#16a34a", strokeDash=[6, 4], strokeWidth=1.4)
                .encode(y="y:Q")
            )
            zero_rule_top = (
                alt.Chart(pd.DataFrame({"y": [0.0]}))
                .mark_rule(color="#94a3b8", strokeWidth=1.0)
                .encode(y="y:Q")
            )
            osc_selector = (
                alt.Chart(hist_df)
                .mark_rule(opacity=0)
                .encode(x="Date:T", tooltip=tooltips)
                .add_params(nearest)
            )
            osc_hover_rule = (
                alt.Chart(hist_df)
                .mark_rule(color="#64748b", strokeDash=[3, 3], strokeWidth=1)
                .encode(x="Date:T")
                .transform_filter(nearest)
            )
            osc_hover_dot = (
                alt.Chart(hist_df)
                .mark_point(filled=True, size=60, color="#2563eb")
                .encode(x="Date:T", y="Oscillator:Q")
                .transform_filter(nearest)
            )
            top_panel = (
                osc_line + ob_rule + os_rule + zero_rule_top + osc_selector + osc_hover_rule + osc_hover_dot
            ).properties(height=230, title="S&P Short-Range Oscillator (🔴 +4% Overbought · 🟢 -4% Oversold)")

            # Bottom Panel: S&P 500 McClellan Oscillator
            mcc_bars = (
                alt.Chart(hist_df)
                .mark_bar(opacity=0.82)
                .encode(
                    x=alt.X("Date:T", title="Trading Date"),
                    y=alt.Y("McClellan:Q", title="McClellan Osc"),
                    color=alt.Color(
                        "MccSign:N",
                        scale=alt.Scale(domain=["Positive", "Negative"], range=["#16a34a", "#dc2626"]),
                        legend=None,
                    ),
                )
            )
            zero_rule_bot = (
                alt.Chart(pd.DataFrame({"y": [0.0]}))
                .mark_rule(color="#475569", strokeWidth=1.0)
                .encode(y="y:Q")
            )
            mcc_selector = (
                alt.Chart(hist_df)
                .mark_rule(opacity=0)
                .encode(x="Date:T", tooltip=tooltips)
            )
            mcc_hover_rule = (
                alt.Chart(hist_df)
                .mark_rule(color="#64748b", strokeDash=[3, 3], strokeWidth=1)
                .encode(x="Date:T")
                .transform_filter(nearest)
            )
            bottom_panel = (
                mcc_bars + zero_rule_bot + mcc_selector + mcc_hover_rule
            ).properties(height=155, title="S&P 500 McClellan Oscillator (Internal Breadth Momentum)")

            stacked = alt.vconcat(top_panel, bottom_panel, spacing=10).resolve_scale(x="shared")
            st.altair_chart(stacked, use_container_width=True)

            # 3. Optional % S&P 500 > 50-Day SMA Trend Toggle
            if hist_df["Pct50SMA"].notna().any():
                show_sma50 = st.checkbox(
                    "Show % S&P 500 > 50-Day SMA Trend (with 20% Washout / 80% Overheated bands)",
                    value=False,
                    key="breadth_deep_dive_show_sma50",
                )
                if show_sma50:
                    sma_cols = ["Pct50SMA"]
                    if hist_df["Pct200SMA"].notna().any():
                        sma_cols.append("Pct200SMA")
                    sma_melt = hist_df.melt(
                        id_vars=["Date"],
                        value_vars=sma_cols,
                        var_name="Metric",
                        value_name="Pct",
                    ).dropna(subset=["Pct"])
                    sma_melt["Metric"] = sma_melt["Metric"].replace(
                        {"Pct50SMA": "% > 50-Day SMA", "Pct200SMA": "% > 200-Day SMA"}
                    )
                    sma_nearest = alt.selection_point(
                        nearest=True, on="pointerover", fields=["Date"], empty=False
                    )
                    sma_lines = (
                        alt.Chart(sma_melt)
                        .mark_line(strokeWidth=2.0)
                        .encode(
                            x=alt.X("Date:T", title="Trading Date"),
                            y=alt.Y("Pct:Q", title="% of S&P 500", scale=alt.Scale(domain=[0, 100])),
                            color=alt.Color(
                                "Metric:N",
                                scale=alt.Scale(
                                    domain=["% > 50-Day SMA", "% > 200-Day SMA"],
                                    range=["#2563eb", "#7c3aed"],
                                ),
                                legend=alt.Legend(orient="top", title=None),
                            ),
                        )
                    )
                    wash_rule = (
                        alt.Chart(pd.DataFrame({"y": [SMA50_WASHOUT_PCT]}))
                        .mark_rule(color="#16a34a", strokeDash=[6, 4], strokeWidth=1.3)
                        .encode(y="y:Q")
                    )
                    hot_rule = (
                        alt.Chart(pd.DataFrame({"y": [SMA50_OVERHEATED_PCT]}))
                        .mark_rule(color="#dc2626", strokeDash=[6, 4], strokeWidth=1.3)
                        .encode(y="y:Q")
                    )
                    mid_rule = (
                        alt.Chart(pd.DataFrame({"y": [50.0]}))
                        .mark_rule(color="#94a3b8", strokeDash=[2, 3], strokeWidth=1.0)
                        .encode(y="y:Q")
                    )
                    sma_sel = (
                        alt.Chart(hist_df)
                        .mark_rule(opacity=0)
                        .encode(
                            x="Date:T",
                            tooltip=[
                                alt.Tooltip("Date:T", title="Date", format="%Y-%m-%d"),
                                alt.Tooltip("Pct50SMA:Q", title="% > 50-Day SMA", format=".1f"),
                                alt.Tooltip("Pct200SMA:Q", title="% > 200-Day SMA", format=".1f"),
                            ],
                        )
                        .add_params(sma_nearest)
                    )
                    sma_hr = (
                        alt.Chart(hist_df)
                        .mark_rule(color="#64748b", strokeDash=[3, 3], strokeWidth=1)
                        .encode(x="Date:T")
                        .transform_filter(sma_nearest)
                    )
                    st.altair_chart(
                        (sma_lines + wash_rule + hot_rule + mid_rule + sma_sel + sma_hr).properties(height=210),
                        use_container_width=True,
                    )

    # 4. Contextual Recovery Confidence Scorecard
    st.markdown("---")
    rec = breadth_snapshot.recovery
    if rec.is_active:
        tone_cls = f"recovery-banner-{rec.tone}"
        reasons_html = " ".join(
            f'<span class="action-badge changed">{html.escape(r)}</span>'
            for r in rec.activation_reasons
        )
        st.markdown(
            f'<div class="{html.escape(tone_cls)}">'
            f'<div style="display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:0.5rem;">'
            f'<strong>🩺 Recovery Confidence Score: {rec.total_score} / 100</strong>'
            f'<span>{html.escape(rec.verdict)}</span>'
            "</div>"
            f'<div style="margin-top:0.4rem;display:flex;gap:0.35rem;flex-wrap:wrap;align-items:center;">'
            f'<span style="font-size:0.78rem;font-weight:600;">Active Trigger(s):</span> {reasons_html}'
            "</div>"
            "</div>",
            unsafe_allow_html=True,
        )
        if rec.checks:
            chk_rows = []
            for chk in rec.checks:
                st_cls = (
                    "chk-met"
                    if chk.status == "MET"
                    else ("chk-partial" if chk.status == "PARTIAL" else "chk-not-met")
                )
                chk_rows.append(
                    f'<div class="recovery-check-row">'
                    f'<span class="recovery-status-pill {st_cls}">{html.escape(chk.status)}</span>'
                    f'<span class="recovery-check-name">{html.escape(chk.name)}</span>'
                    f'<span class="recovery-check-pts">{chk.points}/{chk.max_points} pts</span>'
                    f'<span class="recovery-check-detail">{html.escape(chk.detail)}</span>'
                    "</div>"
                )
            st.markdown("".join(chk_rows), unsafe_allow_html=True)
    else:
        st.markdown(
            '<div class="recovery-banner-standby">'
            "<strong>🟢 Healthy / Normal Market Regime — Recovery Confidence Scorecard on Standby</strong><br/>"
            "<span style=\"font-size:0.84rem;\">Bottom-detection checks activate automatically when market stress appears "
            "(SPY &lt; 50-Day SMA, VIX ≥ 20, or S&amp;P Oscillator ≤ -4.0% within the past 10 trading days).</span>"
            "</div>",
            unsafe_allow_html=True,
        )

    wiki_spacer, wiki_btn_col = st.columns([4.2, 1.3])
    with wiki_btn_col:
        render_wiki_link_button(
            "market_breadth",
            label="📖 Breadth Formulas & Examples",
            key="breadth_deep_dive_wiki_btn",
            help_text="Open the Guide & Wiki to Oscillator, McClellan, RVOL, and Recovery Confidence formulas & worked examples.",
        )


__all__ = [
    "render_sidebar",
    "render_wiki_link_button",
    "escape_md_dollars",
    "format_et_timestamp",
    "format_price_cell",
    "format_market_value_cell",
    "format_fetched_cell",
    "format_quant_rating_cell",
    "format_optional_rating_score",
    "render_price_metric",
    "render_quant_rating_breakdown",
    "render_breadth_scan_button",
    "render_market_regime_strip",
    "render_deploy_breadth_banner",
    "render_breadth_deep_dive",
]
