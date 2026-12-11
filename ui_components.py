"""
Reusable fail-closed Streamlit UI components for displaying market prices
and Eastern Time (ET) "Last Fetched" timestamps across Tactical Portfolio Engine.

Enforces Core Mandate #1 (Price Integrity):
- Every displayed price is paired with a visible Eastern Time timestamp.
- Stale, missing, or failed quotes never display a price ("Unavailable").
"""
from typing import Optional

from market_data_service import PriceQuote, format_et_timestamp

try:
    import streamlit as st
except ImportError:
    st = None  # type: ignore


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


__all__ = [
    "format_et_timestamp",
    "format_price_cell",
    "format_market_value_cell",
    "format_fetched_cell",
    "render_price_metric",
]
