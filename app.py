"""
Tactical Portfolio Engine - Action Center Dashboard
Main entry point for the application.
"""
import os
import sys
import streamlit as st

# Add the project root to the path so we can import our modules
sys.path.append(os.path.dirname(os.path.abspath(__file__)))

from auth import get_current_user
from database import SessionLocal
from market_data_service import DEFAULT_MAX_AGE_MINUTES, MarketDataService
from quant_ratings_service import QUANT_RATING_MAX_AGE_DAYS, QuantRatingsService
from ui_components import (
    render_price_metric,
    render_quant_rating_breakdown,
    render_sidebar,
)

# Page configuration
st.set_page_config(
    page_title="Tactical Portfolio Engine",
    page_icon="📊",
    layout="wide",
    initial_sidebar_state="expanded",
)


# Load custom CSS
def load_css():
    css_path = os.path.join(os.path.dirname(__file__), "assets", "style.css")
    if os.path.exists(css_path):
        with open(css_path) as f:
            st.markdown(f"<style>{f.read()}</style>", unsafe_allow_html=True)


load_css()

# Get current user & render shared sidebar navigation
current_user = get_current_user()
render_sidebar(current_user)

# Header
st.title("🎯 Tactical Portfolio Engine")
st.subheader("Signal vs Noise Dashboard")

# ==========================================
# On-Demand Market Data Check (Phase 2, Step 1)
# ==========================================
ANCHOR_SYMBOLS = ["SPY", "QQQ", "TQQQ"]

hdr_col, btn_col = st.columns([4, 1])
with hdr_col:
    st.header("📈 Live Market Anchors")
    st.caption(
        f"Shared snapshots expire after {DEFAULT_MAX_AGE_MINUTES} minutes. "
        "Clicking Refresh Prices always pulls live from Yahoo Finance. All times in Eastern Time (ET)."
    )
with btn_col:
    st.write("")
    force_refresh_anchors = st.button(
        "🔄 Refresh Prices",
        type="primary",
        use_container_width=True,
        key="dashboard_refresh_prices",
    )

session = SessionLocal()
try:
    market_service = MarketDataService(session)
    quant_service = QuantRatingsService(session)

    spinner_msg = (
        "Pulling fresh live anchor prices from Yahoo Finance..."
        if force_refresh_anchors
        else "Loading fresh anchor prices..."
    )
    with st.spinner(spinner_msg):
        anchor_quotes = market_service.get_quotes(
            ANCHOR_SYMBOLS,
            broker_name="Yahoo Finance",
            force_refresh=force_refresh_anchors,
            auto_fetch_missing=True,
        )

    cols = st.columns(len(ANCHOR_SYMBOLS))
    for col, sym in zip(cols, ANCHOR_SYMBOLS):
        with col:
            render_price_metric(sym, anchor_quotes.get(sym))

    # Quick On-Demand Symbol Lookup (uses global TickerMappings automatically)
    st.markdown("---")
    st.subheader("🔎 On-Demand Symbol Price & Ratings Check")
    st.caption(
        f"Enter any ticker symbol (automatically checks global Symbol Mappings). "
        f"Displays live price + Seeking Alpha ratings (fail-closed after {QUANT_RATING_MAX_AGE_DAYS} days)."
    )

    lookup_col1, lookup_col2 = st.columns([3.5, 1])
    with lookup_col1:
        lookup_symbol = st.text_input(
            "Symbol",
            placeholder="e.g., AMD, SPY, BRK/B",
            key="dashboard_lookup_symbol",
        )
    with lookup_col2:
        st.write("")
        st.write("")
        lookup_clicked = st.button(
            "🔄 Fetch Live",
            use_container_width=True,
            key="dashboard_lookup_btn",
        )

    if lookup_clicked:
        cleaned = lookup_symbol.strip().upper()
        if not cleaned:
            st.warning("Enter a ticker symbol to fetch.")
        else:
            with st.spinner(f"Fetching live quote and Seeking Alpha ratings for {cleaned}..."):
                st.session_state["dashboard_last_lookup"] = market_service.get_quote(
                    cleaned,
                    broker_name=None,
                    force_refresh=True,
                )

    last_lookup = st.session_state.get("dashboard_last_lookup")
    if last_lookup is not None:
        render_price_metric(f"Live Quote: {last_lookup.raw_symbol}", last_lookup)
        if not last_lookup.is_available:
            st.warning(
                f"⚠️ Could not fetch a live Yahoo Finance price for **`{last_lookup.raw_symbol}`** "
                f"(looked up as **`{last_lookup.provider_symbol}`**). "
                "If this symbol uses a broker-specific format, add or update its translation in **Settings → Symbol Mappings**."
            )
            st.page_link("pages/5_Settings.py", label="Fix in Settings → Symbol Mappings", icon="⚙️")
        st.markdown("#### ⭐ Seeking Alpha Ratings Breakdown")
        rating_res = quant_service.get_rating(
            last_lookup.raw_symbol,
            broker_name=None,
        )
        render_quant_rating_breakdown(rating_res)
        if st.button(
            f"🔎 Open Full Stock Detail for {last_lookup.raw_symbol} →",
            key="dashboard_open_stock_detail",
        ):
            st.session_state["selected_detail_symbol"] = last_lookup.raw_symbol
            st.query_params["symbol"] = last_lookup.raw_symbol
            st.switch_page("pages/6_Stock_Detail.py")
except Exception as exc:
    st.error(f"Error loading live market data: {exc}")
finally:
    session.close()

st.markdown("---")
st.caption("Tactical Portfolio Engine v1.0.0")
