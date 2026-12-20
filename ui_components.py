"""
Reusable fail-closed Streamlit UI components for displaying market prices,
Seeking Alpha Quant Ratings, shared sidebar navigation, and Eastern Time (ET)
timestamps across Tactical Portfolio Engine.

Enforces Core Mandate #1 (Price & Data Integrity):
- Every displayed price or rating is paired with an explicit Eastern Time timestamp.
- Stale, missing, or failed quotes/ratings never display stale numbers.
"""
import re
from typing import Any, Optional

from market_data_service import PriceQuote, format_et_timestamp
from quant_ratings_service import QuantRatingResult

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
        st.page_link("pages/7_Deploy_Capital.py", label="Deploy Capital", icon="💰")
        st.page_link("pages/2_Uploads.py", label="Uploads", icon="📤")
        st.page_link("pages/3_TQQQ_Manager.py", label="TQQQ Manager", icon="📊")
        st.page_link("pages/4_Discovery.py", label="Discovery", icon="🔍")
        st.page_link("pages/6_Stock_Detail.py", label="Stock Detail", icon="📋")
        st.page_link("pages/5_Settings.py", label="Settings", icon="⚙️")
        st.page_link("pages/_2_Resolution_Center.py", label="Resolution Center", icon="🔧")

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


__all__ = [
    "render_sidebar",
    "escape_md_dollars",
    "format_et_timestamp",
    "format_price_cell",
    "format_market_value_cell",
    "format_fetched_cell",
    "format_quant_rating_cell",
    "format_optional_rating_score",
    "render_price_metric",
    "render_quant_rating_breakdown",
]
