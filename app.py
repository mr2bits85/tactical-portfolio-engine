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
from ui_components import render_price_metric

# Page configuration
st.set_page_config(
    page_title="Tactical Portfolio Engine",
    page_icon="📊",
    layout="wide",
    initial_sidebar_state="expanded"
)


# Load custom CSS
def load_css():
    css_path = os.path.join(os.path.dirname(__file__), "assets", "style.css")
    if os.path.exists(css_path):
        with open(css_path) as f:
            st.markdown(f"<style>{f.read()}</style>", unsafe_allow_html=True)


load_css()

# Get current user
current_user = get_current_user()

# Header
st.title("🎯 Tactical Portfolio Engine")
st.subheader("Signal vs Noise Dashboard")

# Sidebar navigation
with st.sidebar:
    st.title("Navigation")
    if current_user:
        email = current_user.get("email", "Unknown") if isinstance(current_user, dict) else str(current_user)
        st.success(f"Logged in as: {email}")
        if isinstance(current_user, dict) and current_user.get("role") == "admin":
            st.success("🔑 Admin")
    else:
        st.warning("Running in development mode")

    st.markdown("---")
    st.page_link("app.py", label="📊 Dashboard", icon="🏠")
    st.page_link("pages/1_Portfolio.py", label="📈 Portfolio", icon="📁")
    st.page_link("pages/3_TQQQ_Manager.py", label="📊 TQQQ Manager", icon="📈")
    st.page_link("pages/4_Discovery.py", label="🔍 Discovery", icon="🔎")
    st.page_link("pages/5_Settings.py", label="⚙️ Settings", icon="⚙️")
    st.page_link("pages/_2_Resolution_Center.py", label="🔧 Resolution Center", icon="🔧")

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

    # Quick On-Demand Symbol Lookup (verifies TickerMappings & fail-closed behavior)
    st.markdown("---")
    st.subheader("🔎 On-Demand Symbol Price Check")
    st.caption("Test any ticker or broker symbol mapping (e.g., Fidelity `BRK/B` → `BRK-B`).")

    lookup_col1, lookup_col2, lookup_col3 = st.columns([2, 2, 1])
    with lookup_col1:
        lookup_symbol = st.text_input(
            "Symbol",
            placeholder="e.g., AAPL, BRK/B, ^VIX",
            key="dashboard_lookup_symbol",
        )
    with lookup_col2:
        lookup_broker = st.selectbox(
            "Broker Mapping Context",
            ["Yahoo Finance", "Fidelity", "E-Trade", "Tastytrade"],
            index=0,
            key="dashboard_lookup_broker",
        )
    with lookup_col3:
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
            with st.spinner(f"Fetching live quote for {cleaned}..."):
                st.session_state["dashboard_last_lookup"] = market_service.get_quote(
                    cleaned,
                    broker_name=lookup_broker,
                    force_refresh=True,
                )

    last_lookup = st.session_state.get("dashboard_last_lookup")
    if last_lookup is not None:
        render_price_metric(f"Live Quote: {last_lookup.raw_symbol}", last_lookup)
except Exception as exc:
    st.error(f"Error loading live market data: {exc}")
finally:
    session.close()

st.markdown("---")
st.caption("Tactical Portfolio Engine v1.0.0")
