"""
Shared Streamlit session-state caching helpers for daily Market Regime
(`SPY`, `IWM`, `^VIX` + SPDR Sector ETFs) and 2-year daily OHLCV technicals.

Centralizing these caches prevents duplicate Yahoo Finance batch downloads when
navigating between Home Dashboard, Action Center, Portfolio, Stock Detail, and
Deploy Capital within the same Eastern trading day.
"""
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

import streamlit as st

from market_data_service import EASTERN_TZ, MarketDataService, PriceQuote
from portfolio_strategy_service import (
    MarketRegimeSnapshot,
    StockTechnicals,
    compute_market_regime,
    compute_stock_technicals,
)

MARKET_REGIME_CACHE_KEY = "market_regime_cache_v1"
OHLCV_CACHE_KEY = "portfolio_ohlcv_cache_v1"


def get_cached_market_regime(
    market_service: MarketDataService,
    force_refresh: bool = False,
    sector_etfs: Optional[List[str]] = None,
) -> MarketRegimeSnapshot:
    """
    Fetch and cache daily SPY/IWM/^VIX + requested SPDR Sector ETFs once per
    Eastern trading day in `st.session_state`, incrementally pulling any newly
    requested sector ETFs without re-downloading existing benchmarks.
    """
    today_et = datetime.now(timezone.utc).astimezone(EASTERN_TZ).strftime("%Y-%m-%d")
    requested_etfs = sorted(
        {(e or "").strip().upper() for e in (sector_etfs or []) if e and str(e).strip()}
    )
    cached = st.session_state.get(MARKET_REGIME_CACHE_KEY)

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
            st.session_state[MARKET_REGIME_CACHE_KEY] = {
                "date": today_et,
                "regime": regime,
                "sector_etfs": all_etfs,
                "raw_dfs": raw_dfs,
                "fetched_at": cached.get("fetched_at"),
            }
            return regime

    symbols_to_fetch = ["SPY", "IWM", "^VIX"] + [
        e for e in requested_etfs if e not in ("SPY", "IWM", "^VIX")
    ]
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
    st.session_state[MARKET_REGIME_CACHE_KEY] = {
        "date": today_et,
        "regime": regime,
        "sector_etfs": set(requested_etfs),
        "raw_dfs": raw_dfs,
        "fetched_at": fetched_at,
    }
    return regime


def get_cached_technicals(
    market_service: MarketDataService,
    symbols: List[str],
    live_quotes: Dict[str, PriceQuote],
    force_refresh: bool = False,
    show_spinner: bool = False,
) -> Dict[str, StockTechnicals]:
    """
    Fetch and share 2-year daily OHLCV history (`period='2y', interval='1d',
    broker_name='Fidelity'`) once per Eastern trading day across Dashboard,
    Action Center, Portfolio, and Deploy Capital, computing StockTechnicals
    fresh against current live quotes.
    """
    if not symbols:
        return {}

    today_et = datetime.now(timezone.utc).astimezone(EASTERN_TZ).strftime("%Y-%m-%d")
    cache = st.session_state.get(OHLCV_CACHE_KEY)
    if cache is None or cache.get("date") != today_et or force_refresh:
        cache = {"date": today_et, "results": {}}
        st.session_state[OHLCV_CACHE_KEY] = cache

    cached_results: Dict[str, Any] = cache["results"]
    missing = [s for s in symbols if s not in cached_results]
    if missing:
        if show_spinner:
            with st.spinner(f"Loading 2-year daily indicators for {len(missing)} symbol(s)..."):
                batch_res = market_service.get_historical_data_batch(
                    missing,
                    period="2y",
                    interval="1d",
                    broker_name="Fidelity",
                )
        else:
            batch_res = market_service.get_historical_data_batch(
                missing,
                period="2y",
                interval="1d",
                broker_name="Fidelity",
            )
        for sym in missing:
            cached_results[sym] = batch_res.get(sym)

    tech_map: Dict[str, StockTechnicals] = {}
    for sym in symbols:
        hist = cached_results.get(sym)
        quote = live_quotes.get(sym)
        live_p = quote.price if (quote is not None and quote.is_available) else None
        tech_map[sym] = compute_stock_technicals(
            symbol=sym,
            ohlcv_df=hist.data if (hist is not None and hist.is_available) else None,
            fetched_at=hist.fetched_at if hist is not None else None,
            live_price=live_p,
        )
    return tech_map
