"""
Phase 3: TQQQ Manager (MVP) — QQQ-Driven Indicator & Signal Engine.

Strategy Architecture:
- All indicators (45-Day EMA, 235-Day EMA, 14-Day Wilder ADX) are computed on QQQ
  as the unleveraged signal proxy for trading TQQQ.
- Two cleanly separated signal dimensions:
  1. Exposure Tier (QQQ live price vs. 45 EMA & 235 EMA):
     - 2 / 2 active (above both EMAs) -> Bullish (100% Target Exposure)
     - 1 / 2 active (between EMAs)    -> Cautiously Optimistic (50% Target Exposure)
     - 0 / 2 active (below both EMAs) -> Bearish (0% Target Exposure / Cash)
  2. Independent ADX > 25 Buy Gate (never blocks Bearish protective exits):
     - Bearish (0/2)                  -> EXIT_NO_GATE (Sell / Stay in Cash; no ADX gate)
     - Bullish or Cautious + ADX > 25 -> BUY_ALLOWED (Trend confirmed)
     - Bullish or Cautious + ADX <=25 -> WAIT (Choppy / weak trend — no new buys)
- Broker Trigger Reference:
  - Exact QQQ EMA levels + 5% downside buffer (EMA * 0.95) for Fidelity.com
    Contingent Orders / Alerts.
  - Same-day ~3x leveraged TQQQ equivalent + 5% downside buffer (TQQQ_est * 0.95).
- Strict Fail-Closed Price Integrity:
  - Suppresses all signals if live QQQ price or historical daily OHLCV indicators fail.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import math
from typing import Optional, Tuple

import numpy as np
import pandas as pd
from sqlalchemy.orm import Session

from market_data_service import (
    MarketDataService,
    PriceQuote,
    YAHOO_FINANCE_BROKER,
    format_et_timestamp,
)

# Tunable strategy constants (centralized in one place)
SIGNAL_SYMBOL: str = "QQQ"
TRADE_SYMBOL: str = "TQQQ"
INDEX_SYMBOL: str = "^NDX"
INDEX_DISPLAY_SYMBOL: str = ".NDX"
FAST_EMA_PERIOD: int = 45
SLOW_EMA_PERIOD: int = 235
ADX_PERIOD: int = 14
ADX_THRESHOLD: float = 25.0
DOWNSIDE_BUFFER_PCT: float = 0.05
LEVERAGE_MULTIPLIER: float = 3.0
HISTORY_PERIOD: str = "2y"

# Tier constants
TIER_BULLISH: str = "Bullish"
TIER_CAUTIOUS: str = "Cautiously Optimistic"
TIER_BEARISH: str = "Bearish"

# Independent Buy Gate constants
GATE_BUY_ALLOWED: str = "BUY_ALLOWED"
GATE_WAIT: str = "WAIT"
GATE_EXIT_NO_GATE: str = "EXIT_NO_GATE"


@dataclass(frozen=True)
class TriggerLevelReference:
    """Copy-ready .NDX/QQQ Contingent & Alert triggers and same-day ~3x TQQQ equivalent + 5% buffers."""

    label: str
    period: int
    qqq_exact: float
    qqq_buffer: float
    qqq_distance_dollars: float
    qqq_distance_pct: float
    is_qqq_above: bool
    tqqq_same_day_equiv: Optional[float]
    tqqq_buffer: Optional[float]
    ndx_exact: Optional[float] = None
    ndx_buffer: Optional[float] = None
    buffer_pct: float = DOWNSIDE_BUFFER_PCT


@dataclass(frozen=True)
class TqqqSignalDecision:
    """Two-dimensional TQQQ strategy output (Exposure Tier + independent ADX Buy Gate)."""

    active_signals: int
    above_fast_ema: bool
    above_slow_ema: bool
    tier_name: str
    target_exposure_pct: int
    adx_confirmed: bool
    buy_gate_status: str
    buy_gate_label: str
    action_summary: str


@dataclass(frozen=True)
class TqqqAnalysisResult:
    """Complete immutable, fail-closed output of TqqqManagerService.analyze()."""

    signal_symbol: str
    trade_symbol: str
    qqq_quote: Optional[PriceQuote]
    tqqq_quote: Optional[PriceQuote]
    ndx_quote: Optional[PriceQuote]
    history_df: Optional[pd.DataFrame]
    latest_bar_date: Optional[str]
    history_fetched_at: Optional[datetime]
    ema_45: Optional[float]
    ema_235: Optional[float]
    adx_14: Optional[float]
    plus_di: Optional[float]
    minus_di: Optional[float]
    fast_trigger: Optional[TriggerLevelReference]
    slow_trigger: Optional[TriggerLevelReference]
    signal: Optional[TqqqSignalDecision]
    is_available: bool
    error: Optional[str] = None

    @property
    def history_fetched_at_et_str(self) -> str:
        return format_et_timestamp(self.history_fetched_at)


# ---------------------------------------------------------------------------
# Pure Mathematical Indicator & Signal Functions
# ---------------------------------------------------------------------------

def _extract_ohlc_dataframe(ohlcv_df: pd.DataFrame) -> pd.DataFrame:
    """Normalize OHLC columns (handling single or MultiIndex yfinance frames)."""
    if ohlcv_df is None or ohlcv_df.empty:
        raise ValueError("Historical OHLCV DataFrame is empty.")

    df = ohlcv_df.copy()
    if isinstance(df.columns, pd.MultiIndex):
        # Flatten first matching level containing OHLC names
        level0 = [str(c[0]) for c in df.columns]
        if {"High", "Low", "Close"}.issubset(set(level0)):
            df.columns = [str(c[0]) for c in df.columns]
        else:
            df.columns = [str(c[-1]) for c in df.columns]

    required = ["High", "Low", "Close"]
    missing = [col for col in required if col not in df.columns]
    if missing:
        raise ValueError(f"Historical data missing required OHLC column(s): {', '.join(missing)}.")

    clean = df[["High", "Low", "Close"]].apply(pd.to_numeric, errors="coerce").dropna()
    clean = clean.sort_index()
    return clean


def compute_qqq_indicators(
    ohlcv_df: pd.DataFrame,
    fast_ema_period: int = FAST_EMA_PERIOD,
    slow_ema_period: int = SLOW_EMA_PERIOD,
    adx_period: int = ADX_PERIOD,
) -> pd.DataFrame:
    """
    Compute 45-Day EMA, 235-Day EMA, and 14-Day Wilder ADX (+DI / -DI) on daily OHLC data.

    Raises ValueError if fewer than `slow_ema_period` valid rows exist or if the
    final indicator values are non-finite (strict fail-closed guarantee).
    """
    df = _extract_ohlc_dataframe(ohlcv_df)
    if len(df) < slow_ema_period:
        raise ValueError(
            f"Insufficient historical bars ({len(df)}) to compute {slow_ema_period}-day EMA "
            f"(minimum {slow_ema_period} required)."
        )

    high = df["High"]
    low = df["Low"]
    close = df["Close"]

    # Exponential Moving Averages
    df["EMA_45"] = close.ewm(span=fast_ema_period, adjust=False).mean()
    df["EMA_235"] = close.ewm(span=slow_ema_period, adjust=False).mean()

    # Wilder's 14-Day ADX (+DI / -DI)
    prev_close = close.shift(1)
    tr = pd.concat(
        [
            high - low,
            (high - prev_close).abs(),
            (low - prev_close).abs(),
        ],
        axis=1,
    ).max(axis=1)

    up_move = high - high.shift(1)
    down_move = low.shift(1) - low

    plus_dm = pd.Series(
        np.where((up_move > down_move) & (up_move > 0.0), up_move, 0.0),
        index=df.index,
        dtype="float64",
    )
    minus_dm = pd.Series(
        np.where((down_move > up_move) & (down_move > 0.0), down_move, 0.0),
        index=df.index,
        dtype="float64",
    )

    alpha = 1.0 / float(adx_period)
    atr_w = tr.ewm(alpha=alpha, min_periods=adx_period, adjust=False).mean()
    plus_dm_w = plus_dm.ewm(alpha=alpha, min_periods=adx_period, adjust=False).mean()
    minus_dm_w = minus_dm.ewm(alpha=alpha, min_periods=adx_period, adjust=False).mean()

    safe_atr = atr_w.replace(0.0, np.nan)
    plus_di = (100.0 * (plus_dm_w / safe_atr)).fillna(0.0)
    minus_di = (100.0 * (minus_dm_w / safe_atr)).fillna(0.0)

    di_sum = plus_di + minus_di
    dx = pd.Series(
        np.where(di_sum > 0.0, 100.0 * (plus_di - minus_di).abs() / di_sum.replace(0.0, np.nan), 0.0),
        index=df.index,
        dtype="float64",
    )
    # Keep warmup rows before min_periods as NaN so ADX warmup is honest
    dx.iloc[: adx_period - 1] = np.nan
    adx = dx.ewm(alpha=alpha, min_periods=adx_period, adjust=False).mean()

    df["PLUS_DI"] = plus_di
    df["MINUS_DI"] = minus_di
    df["ADX_14"] = adx

    latest = df.iloc[-1]
    for col in ("Close", "EMA_45", "EMA_235", "ADX_14"):
        val = float(latest[col])
        if not math.isfinite(val):
            raise ValueError(f"Latest computed indicator '{col}' is not finite.")

    return df


def compute_trigger_reference(
    label: str,
    period: int,
    ema_value: float,
    qqq_live_price: float,
    tqqq_live_price: Optional[float],
    ndx_ema_value: Optional[float] = None,
    buffer_pct: float = DOWNSIDE_BUFFER_PCT,
    leverage: float = LEVERAGE_MULTIPLIER,
) -> TriggerLevelReference:
    """
    Compute exact .NDX & QQQ EMA triggers, 5% downside buffers, and same-day ~3x TQQQ
    equivalent + 5% downside buffer.
    """
    qqq_exact = float(ema_value)
    qqq_buffer = qqq_exact * (1.0 - buffer_pct)
    dist_dollars = qqq_live_price - qqq_exact
    dist_pct = ((qqq_live_price - qqq_exact) / qqq_exact) * 100.0 if qqq_exact > 0 else 0.0
    is_above = qqq_live_price > qqq_exact

    ndx_exact: Optional[float] = None
    ndx_buffer: Optional[float] = None
    if ndx_ema_value is not None and math.isfinite(ndx_ema_value) and ndx_ema_value > 0.0:
        ndx_exact = float(ndx_ema_value)
        ndx_buffer = ndx_exact * (1.0 - buffer_pct)

    tqqq_equiv: Optional[float] = None
    tqqq_buffer: Optional[float] = None
    if (
        tqqq_live_price is not None
        and math.isfinite(tqqq_live_price)
        and tqqq_live_price > 0.0
        and qqq_live_price > 0.0
    ):
        qqq_move_pct = (qqq_exact - qqq_live_price) / qqq_live_price
        projected = tqqq_live_price * (1.0 + leverage * qqq_move_pct)
        if math.isfinite(projected) and projected > 0.0:
            tqqq_equiv = projected
            tqqq_buffer = projected * (1.0 - buffer_pct)

    return TriggerLevelReference(
        label=label,
        period=period,
        qqq_exact=qqq_exact,
        qqq_buffer=qqq_buffer,
        qqq_distance_dollars=dist_dollars,
        qqq_distance_pct=dist_pct,
        is_qqq_above=is_above,
        tqqq_same_day_equiv=tqqq_equiv,
        tqqq_buffer=tqqq_buffer,
        ndx_exact=ndx_exact,
        ndx_buffer=ndx_buffer,
        buffer_pct=buffer_pct,
    )


def evaluate_tqqq_signal(
    qqq_price: float,
    ema_45: float,
    ema_235: float,
    adx_14: float,
    adx_threshold: float = ADX_THRESHOLD,
) -> TqqqSignalDecision:
    """
    Evaluate the 3-Tier Exposure State and independent ADX > 25 Buy Gate.

    - Tier is driven solely by QQQ live price vs. 45-Day EMA and 235-Day EMA.
    - Buy Gate (ADX > 25) governs whether new entries/scaling up are allowed in
      Bullish or Cautiously Optimistic tiers, and is bypassed for Bearish exits.
    """
    above_fast = qqq_price > ema_45
    above_slow = qqq_price > ema_235
    active_signals = int(above_fast) + int(above_slow)
    adx_confirmed = adx_14 > adx_threshold

    if active_signals == 2:
        tier_name = TIER_BULLISH
        target_exposure_pct = 100
    elif active_signals == 1:
        tier_name = TIER_CAUTIOUS
        target_exposure_pct = 50
    else:
        tier_name = TIER_BEARISH
        target_exposure_pct = 0

    if active_signals == 0:
        buy_gate_status = GATE_EXIT_NO_GATE
        buy_gate_label = "SELL / STAY IN CASH (No ADX Gate)"
        action_summary = (
            "QQQ is below both the 45-day and 235-day EMAs (0% target exposure). "
            "Protective exits do not wait for ADX confirmation."
        )
    elif adx_confirmed:
        buy_gate_status = GATE_BUY_ALLOWED
        buy_gate_label = f"BUY ALLOWED (ADX {adx_14:.1f} > {adx_threshold:.0f})"
        action_summary = (
            f"Trend strength is confirmed (ADX > {adx_threshold:.0f}). "
            f"Entries or scaling up toward {target_exposure_pct}% TQQQ exposure are permitted."
        )
    else:
        buy_gate_status = GATE_WAIT
        buy_gate_label = f"WAIT — NO NEW BUYS (ADX {adx_14:.1f} ≤ {adx_threshold:.0f})"
        action_summary = (
            f"Trend is weak/choppy (ADX ≤ {adx_threshold:.0f}). "
            f"Hold existing positions per the {tier_name} ({target_exposure_pct}%) tier, "
            "but wait for ADX > 25 before entering or scaling up."
        )

    return TqqqSignalDecision(
        active_signals=active_signals,
        above_fast_ema=above_fast,
        above_slow_ema=above_slow,
        tier_name=tier_name,
        target_exposure_pct=target_exposure_pct,
        adx_confirmed=adx_confirmed,
        buy_gate_status=buy_gate_status,
        buy_gate_label=buy_gate_label,
        action_summary=action_summary,
    )


# ---------------------------------------------------------------------------
# Database + Live Market Data Orchestrator
# ---------------------------------------------------------------------------

class TqqqManagerService:
    """Orchestrates fail-closed live quotes, historical indicators, and TQQQ signals."""

    def __init__(
        self,
        session: Session,
        fast_ema_period: int = FAST_EMA_PERIOD,
        slow_ema_period: int = SLOW_EMA_PERIOD,
        adx_period: int = ADX_PERIOD,
        adx_threshold: float = ADX_THRESHOLD,
        buffer_pct: float = DOWNSIDE_BUFFER_PCT,
    ) -> None:
        self.session = session
        self.market_data = MarketDataService(session)
        self.fast_ema_period = fast_ema_period
        self.slow_ema_period = slow_ema_period
        self.adx_period = adx_period
        self.adx_threshold = adx_threshold
        self.buffer_pct = buffer_pct

    def analyze(self, force_refresh: bool = False) -> TqqqAnalysisResult:
        """
        Fetch live QQQ, TQQQ, and ^NDX quotes plus 2-year daily QQQ (and ^NDX) history,
        compute indicators, and return an immutable fail-closed TqqqAnalysisResult.
        """
        quotes = self.market_data.get_quotes(
            [SIGNAL_SYMBOL, TRADE_SYMBOL, INDEX_SYMBOL],
            broker_name=YAHOO_FINANCE_BROKER,
            force_refresh=force_refresh,
            auto_fetch_missing=True,
        )
        qqq_quote = quotes.get(SIGNAL_SYMBOL)
        tqqq_quote = quotes.get(TRADE_SYMBOL)
        ndx_quote = quotes.get(INDEX_SYMBOL)

        hist_result = self.market_data.get_historical_data(
            SIGNAL_SYMBOL,
            period=HISTORY_PERIOD,
            interval="1d",
            broker_name=YAHOO_FINANCE_BROKER,
        )

        # Fail closed if live QQQ quote is unavailable
        if qqq_quote is None or not qqq_quote.is_available or qqq_quote.price is None:
            reason = qqq_quote.error if qqq_quote and qqq_quote.error else "Live QQQ price unavailable."
            return TqqqAnalysisResult(
                signal_symbol=SIGNAL_SYMBOL,
                trade_symbol=TRADE_SYMBOL,
                qqq_quote=qqq_quote,
                tqqq_quote=tqqq_quote,
                ndx_quote=ndx_quote,
                history_df=None,
                latest_bar_date=None,
                history_fetched_at=hist_result.fetched_at if hist_result else None,
                ema_45=None,
                ema_235=None,
                adx_14=None,
                plus_di=None,
                minus_di=None,
                fast_trigger=None,
                slow_trigger=None,
                signal=None,
                is_available=False,
                error=f"Signal suppressed (fail-closed): {reason}",
            )

        # Fail closed if historical QQQ OHLCV fetch failed
        if not hist_result.is_available or hist_result.data is None:
            reason = hist_result.error or "Historical QQQ data unavailable."
            return TqqqAnalysisResult(
                signal_symbol=SIGNAL_SYMBOL,
                trade_symbol=TRADE_SYMBOL,
                qqq_quote=qqq_quote,
                tqqq_quote=tqqq_quote,
                ndx_quote=ndx_quote,
                history_df=None,
                latest_bar_date=None,
                history_fetched_at=hist_result.fetched_at,
                ema_45=None,
                ema_235=None,
                adx_14=None,
                plus_di=None,
                minus_di=None,
                fast_trigger=None,
                slow_trigger=None,
                signal=None,
                is_available=False,
                error=f"Signal suppressed (fail-closed): {reason}",
            )

        try:
            ind_df = compute_qqq_indicators(
                hist_result.data,
                fast_ema_period=self.fast_ema_period,
                slow_ema_period=self.slow_ema_period,
                adx_period=self.adx_period,
            )
        except Exception as exc:
            return TqqqAnalysisResult(
                signal_symbol=SIGNAL_SYMBOL,
                trade_symbol=TRADE_SYMBOL,
                qqq_quote=qqq_quote,
                tqqq_quote=tqqq_quote,
                ndx_quote=ndx_quote,
                history_df=None,
                latest_bar_date=None,
                history_fetched_at=hist_result.fetched_at,
                ema_45=None,
                ema_235=None,
                adx_14=None,
                plus_di=None,
                minus_di=None,
                fast_trigger=None,
                slow_trigger=None,
                signal=None,
                is_available=False,
                error=f"Signal suppressed (fail-closed): Indicator calculation error — {exc}",
            )

        # Fetch ^NDX (.NDX) 2y history for exact Fidelity.com Contingent Order index triggers.
        # Isolated so an index fetch hiccup fails closed on .NDX cells without blocking QQQ signals.
        ndx_ema_45: Optional[float] = None
        ndx_ema_235: Optional[float] = None
        try:
            ndx_hist = self.market_data.get_historical_data(
                INDEX_SYMBOL,
                period=HISTORY_PERIOD,
                interval="1d",
                broker_name=YAHOO_FINANCE_BROKER,
            )
            if ndx_hist.is_available and ndx_hist.data is not None:
                ndx_ind_df = compute_qqq_indicators(
                    ndx_hist.data,
                    fast_ema_period=self.fast_ema_period,
                    slow_ema_period=self.slow_ema_period,
                    adx_period=self.adx_period,
                )
                ndx_latest = ndx_ind_df.iloc[-1]
                ndx_ema_45 = float(ndx_latest["EMA_45"])
                ndx_ema_235 = float(ndx_latest["EMA_235"])
        except Exception:
            ndx_ema_45 = None
            ndx_ema_235 = None

        latest = ind_df.iloc[-1]
        latest_idx = ind_df.index[-1]
        latest_bar_date = (
            latest_idx.strftime("%Y-%m-%d")
            if hasattr(latest_idx, "strftime")
            else str(latest_idx)
        )

        ema_45 = float(latest["EMA_45"])
        ema_235 = float(latest["EMA_235"])
        adx_14 = float(latest["ADX_14"])
        plus_di = float(latest["PLUS_DI"])
        minus_di = float(latest["MINUS_DI"])

        tqqq_live_price = (
            tqqq_quote.price
            if (tqqq_quote is not None and tqqq_quote.is_available and tqqq_quote.price is not None)
            else None
        )

        fast_trigger = compute_trigger_reference(
            label=f"{self.fast_ema_period}-Day EMA",
            period=self.fast_ema_period,
            ema_value=ema_45,
            qqq_live_price=qqq_quote.price,
            tqqq_live_price=tqqq_live_price,
            ndx_ema_value=ndx_ema_45,
            buffer_pct=self.buffer_pct,
        )
        slow_trigger = compute_trigger_reference(
            label=f"{self.slow_ema_period}-Day EMA",
            period=self.slow_ema_period,
            ema_value=ema_235,
            qqq_live_price=qqq_quote.price,
            tqqq_live_price=tqqq_live_price,
            ndx_ema_value=ndx_ema_235,
            buffer_pct=self.buffer_pct,
        )

        signal = evaluate_tqqq_signal(
            qqq_price=qqq_quote.price,
            ema_45=ema_45,
            ema_235=ema_235,
            adx_14=adx_14,
            adx_threshold=self.adx_threshold,
        )

        return TqqqAnalysisResult(
            signal_symbol=SIGNAL_SYMBOL,
            trade_symbol=TRADE_SYMBOL,
            qqq_quote=qqq_quote,
            tqqq_quote=tqqq_quote,
            ndx_quote=ndx_quote,
            history_df=ind_df,
            latest_bar_date=latest_bar_date,
            history_fetched_at=hist_result.fetched_at,
            ema_45=ema_45,
            ema_235=ema_235,
            adx_14=adx_14,
            plus_di=plus_di,
            minus_di=minus_di,
            fast_trigger=fast_trigger,
            slow_trigger=slow_trigger,
            signal=signal,
            is_available=True,
            error=None,
        )
