"""
Phase 4: Portfolio Segmentation, Technical Indicator & Price-Zone Engine,
and Persistent Action/Review Tracking Service.

Architecture ("Leash Length + Price Zones + Present-Tense Action Plans"):
- Buckets (per user, per symbol in `user_ticker_settings`):
  - Core (Long Leash): Dip-buying Buy Zones, Thesis Review Floors (no blind stops),
    and optional overextended partial trims.
  - Momentum (Shorter Leash): Active protection, ATR-floored profit scaling, and
    present-tense downside plans (Phase 4B UI).
  - Unassigned: Newly uploaded symbols awaiting classification.
- Strictly fail-closed on missing/stale live prices and missing/stale Quant Ratings.
- Persistent Review / Broker Order tracking in `recommendation_actions` with
  automatic resurface when the active rule changes, trigger price shifts >= 2%,
  or the snooze/review window expires.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import math
from typing import Dict, Iterable, List, Optional, Tuple

import numpy as np
import pandas as pd
from sqlalchemy import delete, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from market_data_service import ensure_utc, format_et_timestamp
from models import RecommendationActions, UserTickerSettings
from quant_ratings_service import QuantRatingResult

# ---------------------------------------------------------------------------
# Tunable Strategy Constants (centralized for easy refinement)
# ---------------------------------------------------------------------------

BUCKET_CORE: str = "Core"
BUCKET_MOMENTUM: str = "Momentum"
BUCKET_UNASSIGNED: str = "Unassigned"
ASSIGNABLE_BUCKETS: Tuple[str, ...] = (BUCKET_UNASSIGNED, BUCKET_CORE, BUCKET_MOMENTUM)

# Symbols managed by a dedicated strategy page rather than Core/Momentum
DEDICATED_MANAGER_SYMBOLS = frozenset({"TQQQ"})

# Core strategy thresholds
CORE_REVIEW_DRAWDOWN_PCT: float = 20.0      # Flag Thesis Review at -20%+ off 52W High
CORE_MIN_QUANT_RATING: float = 2.5          # Flag Thesis Review if fresh Quant Rating < 2.5
CORE_TRIM_STRETCH_PCT: float = 25.0         # Optional trim notice if > +25% above 50 SMA...
CORE_TRIM_RSI_THRESHOLD: float = 75.0       # ...AND RSI(14) > 75
CORE_DIP_UPPER_MULT: float = 0.90           # Fallback Buy Zone upper (-10% off 52W High)
CORE_DIP_LOWER_MULT: float = 0.85           # Fallback Buy Zone lower (-15% off 52W High)

# Quant Rating pastel badge thresholds (official Seeking Alpha defaults; tunable)
QUANT_BUY_THRESHOLD: float = 3.5            # > 3.5 -> Buy (pastel green)
QUANT_SELL_THRESHOLD: float = 2.0           # < 2.0 -> Sell (pastel red); 2.0–3.5 -> Hold (pastel yellow)

# Momentum strategy thresholds (adapted from logic_rules.py for scaled stops & present-tense plans)
MOMENTUM_BASE_HARD_STOP_PCT: float = 8.0
MOMENTUM_LEVERAGED_HARD_STOP_PCT: float = 12.0
MOMENTUM_ATR_MULTIPLIER: float = 1.5
MOMENTUM_MIN_ADX_ENTRY: float = 20.0
MOMENTUM_TIER1_GAIN_PCT: float = 15.0       # Profit Ratchet: max(10%, 1.5x ATR) or MACD cross max(5%, 1.5x ATR)
MOMENTUM_TIER2_GAIN_PCT: float = 30.0       # Strong Runner:  max(8%, 1.5x ATR)
MOMENTUM_TIER3_GAIN_PCT: float = 50.0       # Rocket Ride:    max(6%, 1.5x ATR)

# Falling knife filter (shared across Core, Momentum, and future Watchlists)
FALLING_KNIFE_SLOPE_PCT: float = -5.0       # 10-day 50 SMA slope < -5%
FALLING_KNIFE_RSI: float = 30.0             # OR slope < 0 AND RSI < 30

# Action / Review tracking thresholds
DEFAULT_REVIEW_SNOOZE_DAYS: int = 7
TRIGGER_CHANGE_THRESHOLD_PCT: float = 2.0

# Action card priorities (for sorting)
PRIORITY_URGENT: str = "URGENT"
PRIORITY_OPPORTUNITY: str = "OPPORTUNITY"
PRIORITY_ON_TRACK: str = "ON_TRACK"

PRIORITY_SORT_ORDER: Dict[str, int] = {
    PRIORITY_URGENT: 0,
    PRIORITY_OPPORTUNITY: 1,
    PRIORITY_ON_TRACK: 2,
}

# Acknowledgement evaluation states
ACK_UNREVIEWED: str = "UNREVIEWED"
ACK_ACTIVE: str = "ACKNOWLEDGED"
ACK_NEEDS_UPDATE: str = "NEEDS_UPDATE"


# ---------------------------------------------------------------------------
# Immutable Data Transfer Objects
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class StockTechnicals:
    """Computed daily technical indicators for a single equity/ETF."""

    symbol: str
    bar_count: int
    latest_bar_date: Optional[str]
    ema_20: Optional[float]
    sma_50: Optional[float]
    sma_50_slope_pct: Optional[float]
    sma_100: Optional[float]
    sma_200: Optional[float]
    high_52: Optional[float]
    rsi_14: Optional[float]
    macd_line: Optional[float]
    macd_signal: Optional[float]
    atr_14: Optional[float]
    adx_14: Optional[float]
    plus_di: Optional[float]
    minus_di: Optional[float]
    is_falling_knife: bool
    trend_label: str
    fetched_at: Optional[datetime]
    is_available: bool
    error: Optional[str] = None
    low_10: Optional[float] = None


@dataclass(frozen=True)
class PriceZones:
    """Actionable price zones for a Core holding (Review Floor, Buy Zone, Trim Zone)."""

    review_floor: Optional[float]
    review_floor_label: str
    buy_zone_low: Optional[float]
    buy_zone_high: Optional[float]
    buy_zone_label: str
    trim_zone_start: Optional[float]
    trim_zone_label: str


@dataclass(frozen=True)
class MomentumZones:
    """Actionable price zones for a Momentum holding (Active Stop/Floor, Pullback Buy Zone, Next Profit Tier)."""

    stop_price: Optional[float]
    stop_pct: Optional[float]
    stop_label: str
    buy_zone_low: Optional[float]
    buy_zone_high: Optional[float]
    buy_zone_label: str
    next_tier_price: Optional[float]
    next_tier_label: str


@dataclass(frozen=True)
class CoreEvaluation:
    """Present-tense Core position plan + forward-looking add guidance."""

    symbol: str
    priority: str
    status_badge: str
    rule_name: str
    trigger_price: Optional[float]
    position_plan: str
    forward_add_note: str
    zones: PriceZones
    review_reasons: Tuple[str, ...] = ()


@dataclass(frozen=True)
class MomentumEvaluation:
    """Present-tense Momentum broker order/stop plan + forward-looking add guidance."""

    symbol: str
    priority: str
    status_badge: str
    rule_name: str
    order_type: str
    trigger_price: Optional[float]
    trailing_stop_pct: Optional[float]
    trailing_stop_dollars: Optional[float]
    recommended_order_summary: str
    position_plan: str
    forward_add_note: str
    zones: MomentumZones


@dataclass(frozen=True)
class AckEvaluation:
    """Resolved status of a user's Review / Broker Order acknowledgement."""

    status: str  # ACK_UNREVIEWED, ACK_ACTIVE, ACK_NEEDS_UPDATE
    reason: Optional[str] = None
    acknowledged_at: Optional[datetime] = None
    expires_at: Optional[datetime] = None
    action_type: Optional[str] = None
    acknowledged_rule: Optional[str] = None
    acknowledged_price: Optional[float] = None

    @property
    def acknowledged_at_et_str(self) -> str:
        return format_et_timestamp(self.acknowledged_at) if self.acknowledged_at else "—"


# ---------------------------------------------------------------------------
# Pure Technical Indicator Calculations
# ---------------------------------------------------------------------------

def _safe_float(val: object) -> Optional[float]:
    if val is None:
        return None
    try:
        num = float(val)
        return num if math.isfinite(num) else None
    except (TypeError, ValueError):
        return None


def _normalize_ohlc_df(ohlcv_df: pd.DataFrame) -> pd.DataFrame:
    df = ohlcv_df.copy()
    if isinstance(df.columns, pd.MultiIndex):
        level0 = [str(c[0]) for c in df.columns]
        if {"High", "Low", "Close"}.issubset(set(level0)):
            df.columns = [str(c[0]) for c in df.columns]
        else:
            df.columns = [str(c[-1]) for c in df.columns]

    missing = [c for c in ("High", "Low", "Close") if c not in df.columns]
    if missing:
        raise ValueError(f"Missing OHLC column(s): {', '.join(missing)}")

    clean = df[["High", "Low", "Close"]].apply(pd.to_numeric, errors="coerce").dropna()
    return clean.sort_index()


def compute_stock_technicals(
    symbol: str,
    ohlcv_df: Optional[pd.DataFrame],
    fetched_at: Optional[datetime] = None,
    live_price: Optional[float] = None,
) -> StockTechnicals:
    """
    Compute moving averages, RSI(14), MACD, ATR(14), ADX(14), 52W High, and
    Falling Knife status from daily OHLCV bars.

    Gracefully supports shorter histories (< 200 bars) by leaving unavailable
    long MAs as None instead of crashing.
    """
    sym = (symbol or "").strip().upper()
    if ohlcv_df is None or ohlcv_df.empty:
        return StockTechnicals(
            symbol=sym,
            bar_count=0,
            latest_bar_date=None,
            ema_20=None,
            sma_50=None,
            sma_50_slope_pct=None,
            sma_100=None,
            sma_200=None,
            high_52=None,
            rsi_14=None,
            macd_line=None,
            macd_signal=None,
            atr_14=None,
            adx_14=None,
            plus_di=None,
            minus_di=None,
            is_falling_knife=False,
            trend_label="Data Unavailable",
            fetched_at=fetched_at,
            is_available=False,
            error="No historical daily bars available",
        )

    try:
        df = _normalize_ohlc_df(ohlcv_df)
    except Exception as exc:
        return StockTechnicals(
            symbol=sym,
            bar_count=0,
            latest_bar_date=None,
            ema_20=None,
            sma_50=None,
            sma_50_slope_pct=None,
            sma_100=None,
            sma_200=None,
            high_52=None,
            rsi_14=None,
            macd_line=None,
            macd_signal=None,
            atr_14=None,
            adx_14=None,
            plus_di=None,
            minus_di=None,
            is_falling_knife=False,
            trend_label="Data Unavailable",
            fetched_at=fetched_at,
            is_available=False,
            error=str(exc),
        )

    n_bars = len(df)
    if n_bars < 20:
        return StockTechnicals(
            symbol=sym,
            bar_count=n_bars,
            latest_bar_date=None,
            ema_20=None,
            sma_50=None,
            sma_50_slope_pct=None,
            sma_100=None,
            sma_200=None,
            high_52=None,
            rsi_14=None,
            macd_line=None,
            macd_signal=None,
            atr_14=None,
            adx_14=None,
            plus_di=None,
            minus_di=None,
            is_falling_knife=False,
            trend_label="Insufficient History",
            fetched_at=fetched_at,
            is_available=False,
            error=f"Only {n_bars} daily bars available (minimum 20 required)",
        )

    high = df["High"]
    low = df["Low"]
    close = df["Close"]

    latest_idx = df.index[-1]
    latest_bar_date = (
        latest_idx.strftime("%Y-%m-%d")
        if hasattr(latest_idx, "strftime")
        else str(latest_idx)
    )

    ema_20 = _safe_float(close.ewm(span=20, adjust=False).mean().iloc[-1])

    sma_50_series = close.rolling(50).mean() if n_bars >= 50 else None
    sma_50 = _safe_float(sma_50_series.iloc[-1]) if sma_50_series is not None else None
    sma_50_slope_pct: Optional[float] = None
    if sma_50_series is not None and n_bars >= 60:
        prev_50 = _safe_float(sma_50_series.iloc[-11])
        if prev_50 and prev_50 > 0 and sma_50 is not None:
            sma_50_slope_pct = ((sma_50 - prev_50) / prev_50) * 100.0

    sma_100 = _safe_float(close.rolling(100).mean().iloc[-1]) if n_bars >= 100 else None
    sma_200 = _safe_float(close.rolling(200).mean().iloc[-1]) if n_bars >= 200 else None
    high_52 = _safe_float(high.tail(252).max())
    low_10 = _safe_float(low.tail(10).min())

    # Wilder 14-day RSI
    delta = close.diff()
    gains = delta.clip(lower=0.0)
    losses = (-delta).clip(lower=0.0)
    avg_gain = gains.ewm(alpha=1.0 / 14.0, min_periods=14, adjust=False).mean()
    avg_loss = losses.ewm(alpha=1.0 / 14.0, min_periods=14, adjust=False).mean()
    last_gain = _safe_float(avg_gain.iloc[-1])
    last_loss = _safe_float(avg_loss.iloc[-1])
    rsi_14: Optional[float] = None
    if last_gain is not None and last_loss is not None:
        if last_loss == 0.0 and last_gain == 0.0:
            rsi_14 = 50.0
        elif last_loss == 0.0:
            rsi_14 = 100.0
        else:
            rs = last_gain / last_loss
            rsi_14 = 100.0 - (100.0 / (1.0 + rs))

    # MACD (12, 26, 9)
    macd_line: Optional[float] = None
    macd_signal: Optional[float] = None
    if n_bars >= 26:
        ema_12 = close.ewm(span=12, adjust=False).mean()
        ema_26 = close.ewm(span=26, adjust=False).mean()
        macd_series = ema_12 - ema_26
        signal_series = macd_series.ewm(span=9, adjust=False).mean()
        macd_line = _safe_float(macd_series.iloc[-1])
        macd_signal = _safe_float(signal_series.iloc[-1])

    # Wilder ATR(14) & ADX(14)
    prev_close = close.shift(1)
    tr = pd.concat(
        [high - low, (high - prev_close).abs(), (low - prev_close).abs()],
        axis=1,
    ).max(axis=1)
    alpha = 1.0 / 14.0
    atr_series = tr.ewm(alpha=alpha, min_periods=14, adjust=False).mean()
    atr_14 = _safe_float(atr_series.iloc[-1])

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
    plus_dm_w = plus_dm.ewm(alpha=alpha, min_periods=14, adjust=False).mean()
    minus_dm_w = minus_dm.ewm(alpha=alpha, min_periods=14, adjust=False).mean()

    safe_atr = atr_series.replace(0.0, np.nan)
    plus_di_s = (100.0 * (plus_dm_w / safe_atr)).fillna(0.0)
    minus_di_s = (100.0 * (minus_dm_w / safe_atr)).fillna(0.0)
    di_sum = plus_di_s + minus_di_s
    dx = pd.Series(
        np.where(di_sum > 0.0, 100.0 * (plus_di_s - minus_di_s).abs() / di_sum.replace(0.0, np.nan), 0.0),
        index=df.index,
        dtype="float64",
    )
    dx.iloc[:13] = np.nan
    adx_series = dx.ewm(alpha=alpha, min_periods=14, adjust=False).mean()

    adx_14 = _safe_float(adx_series.iloc[-1]) if n_bars >= 28 else None
    plus_di = _safe_float(plus_di_s.iloc[-1]) if n_bars >= 14 else None
    minus_di = _safe_float(minus_di_s.iloc[-1]) if n_bars >= 14 else None

    # Falling Knife pre-filter
    falling_knife = False
    if sma_50_slope_pct is not None:
        if sma_50_slope_pct < FALLING_KNIFE_SLOPE_PCT:
            falling_knife = True
        elif sma_50_slope_pct < 0.0 and rsi_14 is not None and rsi_14 < FALLING_KNIFE_RSI:
            falling_knife = True

    ref_price = live_price if (live_price is not None and live_price > 0) else _safe_float(close.iloc[-1])
    trend_label = _classify_trend_label(ref_price, sma_50, sma_50_slope_pct, falling_knife)

    return StockTechnicals(
        symbol=sym,
        bar_count=n_bars,
        latest_bar_date=latest_bar_date,
        ema_20=ema_20,
        sma_50=sma_50,
        sma_50_slope_pct=sma_50_slope_pct,
        sma_100=sma_100,
        sma_200=sma_200,
        high_52=high_52,
        rsi_14=rsi_14,
        macd_line=macd_line,
        macd_signal=macd_signal,
        atr_14=atr_14,
        adx_14=adx_14,
        plus_di=plus_di,
        minus_di=minus_di,
        is_falling_knife=falling_knife,
        trend_label=trend_label,
        fetched_at=fetched_at,
        is_available=True,
        error=None,
        low_10=low_10,
    )


def _classify_trend_label(
    price: Optional[float],
    sma_50: Optional[float],
    slope_pct: Optional[float],
    falling_knife: bool,
) -> str:
    if falling_knife:
        return "🔪 Falling Knife"
    if price is None or sma_50 is None or slope_pct is None:
        return "➡️ Developing"
    if price > sma_50 and slope_pct > 0.0:
        return "📈 Uptrend"
    if price <= sma_50 and slope_pct > 0.0:
        return "🔄 Pullback in Uptrend"
    if price < sma_50 and slope_pct < 0.0:
        return "📉 Downtrend"
    return "➡️ Consolidating"


# ---------------------------------------------------------------------------
# Pure Core Zone & Action Plan Evaluator
# ---------------------------------------------------------------------------

def _compute_core_zones(tech: StockTechnicals) -> PriceZones:
    """Compute Review Floor, 2-Tranche Buy Zone, and optional Trim Zone for a Core stock."""
    # 1. Review Floor: nearer (higher) of 200 SMA or -20% off 52W High
    floor_200 = tech.sma_200
    floor_drawdown = (
        tech.high_52 * (1.0 - CORE_REVIEW_DRAWDOWN_PCT / 100.0)
        if tech.high_52 is not None
        else None
    )

    if floor_200 is not None and floor_drawdown is not None:
        if floor_200 >= floor_drawdown:
            review_floor = floor_200
            review_floor_label = "200-Day SMA"
        else:
            review_floor = floor_drawdown
            review_floor_label = "-20% off 52W High"
    elif floor_200 is not None:
        review_floor = floor_200
        review_floor_label = "200-Day SMA"
    elif floor_drawdown is not None:
        review_floor = floor_drawdown
        review_floor_label = "-20% off 52W High"
    else:
        review_floor = None
        review_floor_label = "Unavailable"

    # 2. Buy Zone (2-Tranche Scale-In Range):
    # Primary: 100 SMA to 50 SMA when 100 SMA < 50 SMA (classic uptrend dip zone)
    buy_low: Optional[float] = None
    buy_high: Optional[float] = None
    buy_label = "Unavailable"

    if tech.sma_50 is not None and tech.sma_100 is not None and tech.sma_100 < tech.sma_50:
        buy_low = tech.sma_100
        buy_high = tech.sma_50
        buy_label = "100 SMA – 50 SMA"
    elif tech.high_52 is not None:
        buy_low = tech.high_52 * CORE_DIP_LOWER_MULT
        buy_high = tech.high_52 * CORE_DIP_UPPER_MULT
        buy_label = "-15% to -10% off 52W High"
    elif tech.sma_50 is not None:
        buy_low = tech.sma_50 * 0.95
        buy_high = tech.sma_50
        buy_label = "-5% to 50 SMA"

    # 3. Optional Overextended Trim Zone (+25% above 50 SMA)
    trim_start: Optional[float] = None
    trim_label = "Unavailable"
    if tech.sma_50 is not None:
        trim_start = tech.sma_50 * (1.0 + CORE_TRIM_STRETCH_PCT / 100.0)
        trim_label = f"+{CORE_TRIM_STRETCH_PCT:.0f}% above 50 SMA"

    return PriceZones(
        review_floor=review_floor,
        review_floor_label=review_floor_label,
        buy_zone_low=buy_low,
        buy_zone_high=buy_high,
        buy_zone_label=buy_label,
        trim_zone_start=trim_start,
        trim_zone_label=trim_label,
    )


def evaluate_core_position(
    symbol: str,
    live_price: Optional[float],
    technicals: Optional[StockTechnicals],
    quant_rating_result: Optional[QuantRatingResult] = None,
) -> CoreEvaluation:
    """
    Evaluate a Core holding (long leash) into a present-tense Position Plan
    and Forward-Looking Add Note. Strictly fail-closed if live price is missing.
    """
    sym = (symbol or "").strip().upper()
    empty_zones = PriceZones(None, "Unavailable", None, None, "Unavailable", None, "Unavailable")

    if live_price is None or live_price <= 0:
        return CoreEvaluation(
            symbol=sym,
            priority=PRIORITY_URGENT,
            status_badge="⚠️ Price Unavailable",
            rule_name="PRICE_UNAVAILABLE",
            trigger_price=None,
            position_plan="Live price unavailable (fail-closed). Click Refresh Live Prices or verify Symbol Mappings.",
            forward_add_note="Add guidance paused until a verified live price is available.",
            zones=empty_zones,
        )

    if technicals is None or not technicals.is_available:
        return CoreEvaluation(
            symbol=sym,
            priority=PRIORITY_ON_TRACK,
            status_badge="ℹ️ Limited History",
            rule_name="LIMITED_HISTORY",
            trigger_price=None,
            position_plan="Insufficient daily price history to compute Core moving averages and zones.",
            forward_add_note="Verify fundamentals manually until sufficient trading history is available.",
            zones=empty_zones,
        )

    zones = _compute_core_zones(technicals)

    # Check long-leash Thesis Review triggers
    review_reasons: List[str] = []
    if technicals.high_52 is not None and technicals.high_52 > 0:
        drawdown_pct = ((technicals.high_52 - live_price) / technicals.high_52) * 100.0
        if drawdown_pct >= CORE_REVIEW_DRAWDOWN_PCT:
            review_reasons.append(f"-{drawdown_pct:.1f}% off 52W High (${technicals.high_52:,.2f})")

    if technicals.sma_200 is not None and live_price < technicals.sma_200:
        review_reasons.append(f"below 200-Day SMA (${technicals.sma_200:,.2f})")

    if (
        quant_rating_result is not None
        and quant_rating_result.is_available
        and quant_rating_result.quant_rating is not None
        and quant_rating_result.quant_rating < CORE_MIN_QUANT_RATING
    ):
        review_reasons.append(
            f"fresh Quant Rating dropped to {quant_rating_result.quant_rating:.2f} (< {CORE_MIN_QUANT_RATING:.1f})"
        )

    buy_range_str = (
        f"${zones.buy_zone_low:,.2f}–${zones.buy_zone_high:,.2f}"
        if zones.buy_zone_low is not None and zones.buy_zone_high is not None
        else "N/A"
    )
    floor_str = f"${zones.review_floor:,.2f}" if zones.review_floor is not None else "N/A"

    # 1. URGENT: Structural / Fundamental Thesis Review
    if review_reasons:
        reasons_text = "; ".join(review_reasons)
        pos_plan = (
            f"Thesis Review triggered ({reasons_text}). Core holdings carry no blind sell stop — "
            "verify fundamentals and decide whether to hold, trim 25–50% on strength, or move to Momentum."
        )
        if technicals.is_falling_knife:
            add_note = (
                "🔪 Falling Knife active — pause adding new shares until RSI > 30 and the 50-Day SMA flattens."
            )
        else:
            add_note = (
                f"Pause adding until you confirm the long-term thesis is intact (Buy Zone ref: {buy_range_str})."
            )
        return CoreEvaluation(
            symbol=sym,
            priority=PRIORITY_URGENT,
            status_badge="🔍 Thesis Review",
            rule_name="CORE_THESIS_REVIEW",
            trigger_price=zones.review_floor,
            position_plan=pos_plan,
            forward_add_note=add_note,
            zones=zones,
            review_reasons=tuple(review_reasons),
        )

    # 2. URGENT: Falling Knife (steep active decline, even above 200 SMA)
    if technicals.is_falling_knife:
        slope_str = f"{technicals.sma_50_slope_pct:+.1f}%" if technicals.sma_50_slope_pct is not None else "negative"
        rsi_str = f"{technicals.rsi_14:.0f}" if technicals.rsi_14 is not None else "low"
        return CoreEvaluation(
            symbol=sym,
            priority=PRIORITY_URGENT,
            status_badge="🔪 Falling Knife",
            rule_name="CORE_FALLING_KNIFE",
            trigger_price=zones.review_floor,
            position_plan=(
                f"Steep short-term decline (50 SMA slope {slope_str}, RSI {rsi_str}). "
                f"Hold Core leash and set a Thesis Review alert at {floor_str} ({zones.review_floor_label})."
            ),
            forward_add_note="Do not catch a falling knife — wait for RSI > 30 and the 50-Day SMA to stabilize before adding.",
            zones=zones,
        )

    # 3. OPPORTUNITY: Overextended Optional Partial Trim
    if (
        zones.trim_zone_start is not None
        and live_price > zones.trim_zone_start
        and technicals.rsi_14 is not None
        and technicals.rsi_14 > CORE_TRIM_RSI_THRESHOLD
        and technicals.sma_50 is not None
    ):
        stretch_pct = ((live_price - technicals.sma_50) / technicals.sma_50) * 100.0
        return CoreEvaluation(
            symbol=sym,
            priority=PRIORITY_OPPORTUNITY,
            status_badge="🟡 Overextended (Optional Trim)",
            rule_name="CORE_OVEREXTENDED_TRIM",
            trigger_price=zones.trim_zone_start,
            position_plan=(
                f"Trading +{stretch_pct:.1f}% above 50-Day SMA with RSI {technicals.rsi_14:.0f}. "
                "Consider trimming 20–25% into strength while keeping your long-term core shares."
            ),
            forward_add_note=f"Extended — do not chase here. Wait for a pullback into the Buy Zone ({buy_range_str}).",
            zones=zones,
        )

    # 4. OPPORTUNITY: Inside Buy Zone (2-Tranche Scale-In Window)
    if (
        zones.buy_zone_low is not None
        and zones.buy_zone_high is not None
        and zones.buy_zone_low <= live_price <= zones.buy_zone_high
    ):
        return CoreEvaluation(
            symbol=sym,
            priority=PRIORITY_OPPORTUNITY,
            status_badge="🟢 In Buy Zone",
            rule_name="CORE_IN_BUY_ZONE",
            trigger_price=zones.buy_zone_high,
            position_plan=(
                f"Core thesis intact inside accumulation support ({zones.buy_zone_label}). "
                f"Keep Review Floor alert set at {floor_str} ({zones.review_floor_label})."
            ),
            forward_add_note=(
                f"Inside Buy Zone ({buy_range_str}). If adding capital, split into 2 tranches: "
                f"50% near current level and 50% near ${zones.buy_zone_low:,.2f}."
            ),
            zones=zones,
        )

    # 5. ON TRACK: Healthy Core Hold (Above or slightly below Buy Zone without review flags)
    if zones.buy_zone_high is not None and live_price > zones.buy_zone_high:
        pct_above = ((live_price - zones.buy_zone_high) / zones.buy_zone_high) * 100.0
        add_note = (
            f"Trading +{pct_above:.1f}% above Buy Zone ({buy_range_str}). "
            f"Wait for a pullback — set a Fidelity Price Alert at ${zones.buy_zone_high:,.2f} for Tranche 1."
        )
        trigger_ref = zones.buy_zone_high
    elif zones.buy_zone_low is not None and live_price < zones.buy_zone_low:
        add_note = (
            f"Below Buy Zone ({buy_range_str}) with structural support still intact above {floor_str}. "
            "Watch for a green reversal day / rising momentum before scaling in."
        )
        trigger_ref = zones.review_floor
    else:
        add_note = "Monitor moving averages for next pullback entry."
        trigger_ref = zones.review_floor

    return CoreEvaluation(
        symbol=sym,
        priority=PRIORITY_ON_TRACK,
        status_badge="✅ Healthy Core Hold",
        rule_name="CORE_HEALTHY_HOLD",
        trigger_price=trigger_ref,
        position_plan=(
            f"Core thesis & structure intact. Hold shares; keep a Review Floor alert at "
            f"{floor_str} ({zones.review_floor_label})."
        ),
        forward_add_note=add_note,
        zones=zones,
    )


# ---------------------------------------------------------------------------
# Quant Rating Pastel Badge Classifier
# ---------------------------------------------------------------------------

def classify_quant_rating(
    quant_res: Optional[QuantRatingResult],
    buy_threshold: float = QUANT_BUY_THRESHOLD,
    sell_threshold: float = QUANT_SELL_THRESHOLD,
) -> Tuple[str, str]:
    """
    Classify a fail-closed QuantRatingResult into (css_modifier_class, display_text).
    - > 3.5: Buy (pastel green)
    - 2.0 to 3.5: Hold (pastel yellow)
    - < 2.0: Sell (pastel red)
    - Unavailable / Stale: neutral slate ("Quant: —")
    """
    if quant_res is None or not quant_res.is_available or quant_res.quant_rating is None:
        return ("quant", "Quant: —")

    score = float(quant_res.quant_rating)
    if score > buy_threshold:
        return ("quant-buy", f"Quant: {score:.2f} · Buy")
    if score < sell_threshold:
        return ("quant-sell", f"Quant: {score:.2f} · Sell")
    return ("quant-hold", f"Quant: {score:.2f} · Hold")


# ---------------------------------------------------------------------------
# Pure Momentum Zone, Trailing-Stop & Present-Tense Action Evaluator
# ---------------------------------------------------------------------------

def _momentum_atr_floor_pct(
    price: float,
    atr_14: Optional[float],
    base_pct: float,
    atr_multiplier: float = MOMENTUM_ATR_MULTIPLIER,
) -> float:
    """Return effective trailing stop %, applying an ATR floor so volatility doesn't cause whipsaws."""
    if price > 0 and atr_14 is not None and atr_14 > 0:
        atr_pct = (atr_multiplier * atr_14 / price) * 100.0
        return max(base_pct, atr_pct)
    return base_pct


def evaluate_momentum_position(
    symbol: str,
    live_price: Optional[float],
    avg_cost: Optional[float],
    technicals: Optional[StockTechnicals],
    quant_rating_result: Optional[QuantRatingResult] = None,
    is_leveraged: bool = False,
) -> MomentumEvaluation:
    """
    Evaluate a Momentum holding (shorter leash) into an exact Broker Order / Position Plan
    and Forward-Looking Add Note.

    Core Guarantees:
    - Strictly fail-closed if live price is unavailable.
    - ATR-floored trailing-stop ratchet tiers (+15% / +30% / +50% / MACD Bearish Cross)
      framed around scaling in pieces.
    - Present-tense downside plan whenever price is already below initial stop / 50 SMA
      (recommended protective floor is ALWAYS strictly below current live price).
    """
    sym = (symbol or "").strip().upper()
    empty_zones = MomentumZones(None, None, "Unavailable", None, None, "Unavailable", None, "Unavailable")

    if live_price is None or live_price <= 0:
        return MomentumEvaluation(
            symbol=sym,
            priority=PRIORITY_URGENT,
            status_badge="⚠️ Price Unavailable",
            rule_name="PRICE_UNAVAILABLE",
            order_type="UNAVAILABLE",
            trigger_price=None,
            trailing_stop_pct=None,
            trailing_stop_dollars=None,
            recommended_order_summary="Live price unavailable (fail-closed) — no order calculated.",
            position_plan="Live price unavailable (fail-closed). Click Refresh Data or check Symbol Mappings.",
            forward_add_note="Add guidance paused until a verified live price is available.",
            zones=empty_zones,
        )

    tech_ok = technicals is not None and technicals.is_available
    atr_14 = technicals.atr_14 if tech_ok and technicals else None
    sma_50 = technicals.sma_50 if tech_ok and technicals else None
    sma_50_slope = technicals.sma_50_slope_pct if tech_ok and technicals else None
    sma_100 = technicals.sma_100 if tech_ok and technicals else None
    ema_20 = technicals.ema_20 if tech_ok and technicals else None
    adx_14 = technicals.adx_14 if tech_ok and technicals else None
    macd_line = technicals.macd_line if tech_ok and technicals else None
    macd_signal = technicals.macd_signal if tech_ok and technicals else None
    low_10 = technicals.low_10 if tech_ok and technicals else None
    falling_knife = bool(technicals.is_falling_knife) if tech_ok and technicals else False

    gain_pct: Optional[float] = None
    if avg_cost is not None and avg_cost > 0:
        gain_pct = ((live_price - avg_cost) / avg_cost) * 100.0

    # 1. Momentum Pullback Buy Zone (50 SMA – 20 EMA in uptrend)
    buy_low: Optional[float] = None
    buy_high: Optional[float] = None
    buy_label = "Unavailable"
    if sma_50 is not None and ema_20 is not None and sma_50 < ema_20:
        buy_low = sma_50
        buy_high = ema_20
        buy_label = "50 SMA – 20 EMA"
    elif sma_50 is not None:
        buy_low = sma_50 * 0.96
        buy_high = sma_50
        buy_label = "Near 50-Day SMA"
    elif ema_20 is not None:
        buy_low = ema_20 * 0.96
        buy_high = ema_20
        buy_label = "Near 20-Day EMA"

    buy_range_str = (
        f"${buy_low:,.2f}–${buy_high:,.2f}"
        if buy_low is not None and buy_high is not None
        else "N/A"
    )

    # 2. Next Profit-Scaling Milestone
    next_tier_price: Optional[float] = None
    next_tier_label = "Unavailable"
    if avg_cost is not None and avg_cost > 0 and gain_pct is not None:
        if gain_pct < MOMENTUM_TIER1_GAIN_PCT:
            next_tier_price = avg_cost * (1.0 + MOMENTUM_TIER1_GAIN_PCT / 100.0)
            next_tier_label = f"+{MOMENTUM_TIER1_GAIN_PCT:.0f}% Profit Ratchet"
        elif gain_pct < MOMENTUM_TIER2_GAIN_PCT:
            next_tier_price = avg_cost * (1.0 + MOMENTUM_TIER2_GAIN_PCT / 100.0)
            next_tier_label = f"+{MOMENTUM_TIER2_GAIN_PCT:.0f}% Strong Runner"
        elif gain_pct < MOMENTUM_TIER3_GAIN_PCT:
            next_tier_price = avg_cost * (1.0 + MOMENTUM_TIER3_GAIN_PCT / 100.0)
            next_tier_label = f"+{MOMENTUM_TIER3_GAIN_PCT:.0f}% Rocket Ride"
        else:
            next_tier_price = live_price
            next_tier_label = "Top Tier (≥50% Gain)"
    elif sma_50 is not None:
        next_tier_price = sma_50 * 1.15
        next_tier_label = "+15% above 50 SMA"

    # 3. Forward-Looking Add Note (never chases extended highs or downtrends)
    if falling_knife:
        forward_add_note = (
            "🔪 Falling Knife active — do not add to Momentum until RSI > 30 and the 50-Day SMA stabilizes."
        )
    elif sma_50 is not None and live_price < sma_50:
        forward_add_note = (
            f"Trading below 50-Day SMA (${sma_50:,.2f}) — do not add to a weak Momentum position until price reclaims 50 SMA with ADX ≥ {MOMENTUM_MIN_ADX_ENTRY:.0f}."
        )
    elif sma_50_slope is not None and sma_50_slope <= 0:
        forward_add_note = (
            "50-Day SMA slope is flat/declining — wait for a confirmed rising trend before adding shares."
        )
    elif adx_14 is not None and adx_14 < MOMENTUM_MIN_ADX_ENTRY:
        forward_add_note = (
            f"Trend strength is choppy (ADX {adx_14:.1f} < {MOMENTUM_MIN_ADX_ENTRY:.0f}) — wait for ADX ≥ {MOMENTUM_MIN_ADX_ENTRY:.0f} before adding."
        )
    elif buy_low is not None and buy_high is not None and buy_low <= live_price <= buy_high:
        forward_add_note = (
            f"Inside Pullback Buy Zone ({buy_range_str}) in a confirmed uptrend — "
            f"Tranche 1 add valid (split 50% here, 50% near ${buy_low:,.2f})."
        )
    elif buy_high is not None and live_price > buy_high:
        pct_above = ((live_price - buy_high) / buy_high) * 100.0
        forward_add_note = (
            f"Extended +{pct_above:.1f}% above Pullback Buy Zone ({buy_range_str}) — "
            f"do not chase. Set a Fidelity Alert at ${buy_high:,.2f} for a pullback entry."
        )
    else:
        forward_add_note = "Wait for a confirmed uptrend pullback into moving-average support before adding."

    # Optional fresh low Quant Rating warning note appended to plans
    quant_warn = ""
    if (
        quant_rating_result is not None
        and quant_rating_result.is_available
        and quant_rating_result.quant_rating is not None
        and quant_rating_result.quant_rating < QUANT_SELL_THRESHOLD
    ):
        quant_warn = f" Note: Quant Rating is Sell ({quant_rating_result.quant_rating:.2f})."

    # 4. Profit-Scaling & ATR-Floored Trailing Stop Tiers (gain >= 15%)
    macd_bearish = (
        macd_line is not None and macd_signal is not None and macd_line < macd_signal
    )

    if gain_pct is not None and gain_pct >= MOMENTUM_TIER1_GAIN_PCT:
        if macd_bearish:
            trail_pct = _momentum_atr_floor_pct(live_price, atr_14, 5.0)
            trail_dlr = live_price * (trail_pct / 100.0)
            stop_price = live_price - trail_dlr
            summary = f"Trailing Stop {trail_pct:.1f}% (${trail_dlr:,.2f} / ~${stop_price:,.2f}) on 50–100%"
            return MomentumEvaluation(
                symbol=sym,
                priority=PRIORITY_URGENT,
                status_badge="⚠️ Momentum Exhaustion",
                rule_name="MOMENTUM_MACD_EXHAUSTION",
                order_type="TRAILING STOP %",
                trigger_price=stop_price,
                trailing_stop_pct=trail_pct,
                trailing_stop_dollars=trail_dlr,
                recommended_order_summary=summary,
                position_plan=(
                    f"Up +{gain_pct:.1f}% with MACD bearish cross. {summary} — "
                    f"or trim 50% into strength now and trail the rest.{quant_warn}"
                ),
                forward_add_note=forward_add_note,
                zones=MomentumZones(
                    stop_price=stop_price,
                    stop_pct=trail_pct,
                    stop_label=f"MACD Exhaustion Trail ({trail_pct:.1f}%)",
                    buy_zone_low=buy_low,
                    buy_zone_high=buy_high,
                    buy_zone_label=buy_label,
                    next_tier_price=next_tier_price,
                    next_tier_label=next_tier_label,
                ),
            )

        if gain_pct >= MOMENTUM_TIER3_GAIN_PCT:
            trail_pct = _momentum_atr_floor_pct(live_price, atr_14, 6.0)
            trail_dlr = live_price * (trail_pct / 100.0)
            stop_price = live_price - trail_dlr
            summary = f"Trailing Stop {trail_pct:.1f}% (${trail_dlr:,.2f} / ~${stop_price:,.2f})"
            return MomentumEvaluation(
                symbol=sym,
                priority=PRIORITY_OPPORTUNITY,
                status_badge="🚀 Rocket Ride (≥50%)",
                rule_name="MOMENTUM_ROCKET_RIDE",
                order_type="TRAILING STOP %",
                trigger_price=stop_price,
                trailing_stop_pct=trail_pct,
                trailing_stop_dollars=trail_dlr,
                recommended_order_summary=summary,
                position_plan=(
                    f"Up +{gain_pct:.1f}%. Consider trimming 1/3 into strength and setting a GTC "
                    f"{summary} (ATR-floored) on remaining shares.{quant_warn}"
                ),
                forward_add_note=forward_add_note,
                zones=MomentumZones(
                    stop_price=stop_price,
                    stop_pct=trail_pct,
                    stop_label=f"Rocket Ride Trail ({trail_pct:.1f}%)",
                    buy_zone_low=buy_low,
                    buy_zone_high=buy_high,
                    buy_zone_label=buy_label,
                    next_tier_price=next_tier_price,
                    next_tier_label=next_tier_label,
                ),
            )

        if gain_pct >= MOMENTUM_TIER2_GAIN_PCT:
            trail_pct = _momentum_atr_floor_pct(live_price, atr_14, 8.0)
            trail_dlr = live_price * (trail_pct / 100.0)
            stop_price = live_price - trail_dlr
            summary = f"Trailing Stop {trail_pct:.1f}% (${trail_dlr:,.2f} / ~${stop_price:,.2f})"
            return MomentumEvaluation(
                symbol=sym,
                priority=PRIORITY_OPPORTUNITY,
                status_badge="🚀 Strong Runner (≥30%)",
                rule_name="MOMENTUM_STRONG_RUNNER",
                order_type="TRAILING STOP %",
                trigger_price=stop_price,
                trailing_stop_pct=trail_pct,
                trailing_stop_dollars=trail_dlr,
                recommended_order_summary=summary,
                position_plan=(
                    f"Up +{gain_pct:.1f}%. Tighten GTC {summary} (ATR-floored) on 50–100% of shares "
                    f"(or trim 1/3 now and let the remainder run).{quant_warn}"
                ),
                forward_add_note=forward_add_note,
                zones=MomentumZones(
                    stop_price=stop_price,
                    stop_pct=trail_pct,
                    stop_label=f"Strong Runner Trail ({trail_pct:.1f}%)",
                    buy_zone_low=buy_low,
                    buy_zone_high=buy_high,
                    buy_zone_label=buy_label,
                    next_tier_price=next_tier_price,
                    next_tier_label=next_tier_label,
                ),
            )

        # Tier 1: +15% to +30% Profit Ratchet
        trail_pct = _momentum_atr_floor_pct(live_price, atr_14, 10.0)
        trail_dlr = live_price * (trail_pct / 100.0)
        stop_price = live_price - trail_dlr
        summary = f"Trailing Stop {trail_pct:.1f}% (${trail_dlr:,.2f} / ~${stop_price:,.2f})"
        return MomentumEvaluation(
            symbol=sym,
            priority=PRIORITY_OPPORTUNITY,
            status_badge="🚀 Profit Ratchet (≥15%)",
            rule_name="MOMENTUM_PROFIT_RATCHET",
            order_type="TRAILING STOP %",
            trigger_price=stop_price,
            trailing_stop_pct=trail_pct,
            trailing_stop_dollars=trail_dlr,
            recommended_order_summary=summary,
            position_plan=(
                f"Up +{gain_pct:.1f}%. Set GTC {summary} (ATR-floored) to protect gains while letting the winner run.{quant_warn}"
            ),
            forward_add_note=forward_add_note,
            zones=MomentumZones(
                stop_price=stop_price,
                stop_pct=trail_pct,
                stop_label=f"Profit Ratchet Trail ({trail_pct:.1f}%)",
                buy_zone_low=buy_low,
                buy_zone_high=buy_high,
                buy_zone_label=buy_label,
                next_tier_price=next_tier_price,
                next_tier_label=next_tier_label,
            ),
        )

    # 5. Gain < 15% (or unknown avg cost): check if ALREADY below risk floor / downtrending
    hard_stop_pct = MOMENTUM_LEVERAGED_HARD_STOP_PCT if is_leveraged else MOMENTUM_BASE_HARD_STOP_PCT
    cost_stop = (
        avg_cost * (1.0 - hard_stop_pct / 100.0)
        if avg_cost is not None and avg_cost > 0
        else None
    )

    below_cost_stop = cost_stop is not None and live_price < cost_stop
    below_50_downtrend = (
        sma_50 is not None
        and live_price < sma_50
        and (falling_knife or (sma_50_slope is not None and sma_50_slope < 0.0))
    )

    if below_cost_stop or below_50_downtrend:
        # Present-tense downside plan: compute a fresh floor strictly BELOW live_price
        floor_candidates: List[Tuple[float, str]] = []
        if low_10 is not None and atr_14 is not None and atr_14 > 0:
            swing_floor = low_10 - atr_14
            if 0 < swing_floor < live_price:
                floor_candidates.append((swing_floor, "10-Day Low − 1×ATR"))
        if sma_100 is not None and (live_price * 0.85) <= sma_100 < live_price:
            floor_candidates.append((sma_100, "100-Day SMA Floor"))

        if floor_candidates:
            # Prefer the tighter (higher) valid floor still below live price
            floor_price, floor_label = max(floor_candidates, key=lambda x: x[0])
        else:
            fallback_pct = _momentum_atr_floor_pct(live_price, atr_14, 6.0)
            floor_price = live_price * (1.0 - fallback_pct / 100.0)
            floor_label = f"-{fallback_pct:.1f}% Present-Tense Floor"

        floor_dist_pct = ((live_price - floor_price) / live_price) * 100.0
        reason_bits = []
        if below_cost_stop and gain_pct is not None:
            reason_bits.append(f"down {gain_pct:.1f}% vs avg cost")
        if below_50_downtrend and sma_50 is not None:
            reason_bits.append(f"below declining 50 SMA (${sma_50:,.2f})")
        reason_str = " & ".join(reason_bits) or "below short-leash support"

        summary = f"Trim 50% on bounce; GTC Stop Floor at ${floor_price:,.2f} (-{floor_dist_pct:.1f}%)"
        return MomentumEvaluation(
            symbol=sym,
            priority=PRIORITY_URGENT,
            status_badge="🛡️ Downside Action Plan",
            rule_name="MOMENTUM_DOWNSIDE_PLAN",
            order_type="DOWNSIDE PLAN",
            trigger_price=floor_price,
            trailing_stop_pct=None,
            trailing_stop_dollars=None,
            recommended_order_summary=summary,
            position_plan=(
                f"Currently {reason_str}. Avoid panic-selling at lows: consider trimming 50% on a bounce, "
                f"set a firm GTC Stop at ${floor_price:,.2f} ({floor_label}, -{floor_dist_pct:.1f}% from here), "
                f"and re-evaluate in 5 days.{quant_warn}"
            ),
            forward_add_note=forward_add_note,
            zones=MomentumZones(
                stop_price=floor_price,
                stop_pct=floor_dist_pct,
                stop_label=floor_label,
                buy_zone_low=buy_low,
                buy_zone_high=buy_high,
                buy_zone_label=buy_label,
                next_tier_price=next_tier_price,
                next_tier_label=next_tier_label,
            ),
        )

    # 6. Active Protection (above initial risk floor, gain < 15%)
    atr_noise_buffer = (atr_14 * MOMENTUM_ATR_MULTIPLIER) if (atr_14 is not None and atr_14 > 0) else (live_price * 0.05)
    max_safe_stop = max(0.01, live_price - atr_noise_buffer)

    stop_price: float
    stop_label: str
    if cost_stop is not None and cost_stop < live_price:
        stop_price = cost_stop
        stop_label = f"-{hard_stop_pct:.0f}% Cost Stop"
        # Tighten to 50 SMA - 1xATR if higher than cost stop and safely outside 1.5xATR noise
        if sma_50 is not None and atr_14 is not None:
            struct_stop = sma_50 - atr_14
            if stop_price < struct_stop <= max_safe_stop:
                stop_price = struct_stop
                stop_label = "50 SMA − 1×ATR"
    elif sma_50 is not None and atr_14 is not None and (sma_50 - atr_14) < live_price:
        stop_price = min(sma_50 - atr_14, max_safe_stop)
        stop_label = "50 SMA − 1×ATR"
    else:
        fallback_pct = _momentum_atr_floor_pct(live_price, atr_14, hard_stop_pct)
        stop_price = live_price * (1.0 - fallback_pct / 100.0)
        stop_label = f"-{fallback_pct:.1f}% ATR Risk Stop"

    stop_dist_pct = ((live_price - stop_price) / live_price) * 100.0
    summary = f"GTC Stop on Quote at ${stop_price:,.2f} (-{stop_dist_pct:.1f}% from live)"
    return MomentumEvaluation(
        symbol=sym,
        priority=PRIORITY_ON_TRACK,
        status_badge="🛡️ Active Protection",
        rule_name="MOMENTUM_ACTIVE_PROTECTION",
        order_type="STOP ON QUOTE",
        trigger_price=stop_price,
        trailing_stop_pct=None,
        trailing_stop_dollars=None,
        recommended_order_summary=summary,
        position_plan=(
            f"Position within Momentum leash. Set {summary} ({stop_label}) to cap downside risk "
            f"while allowing room to reach the +{MOMENTUM_TIER1_GAIN_PCT:.0f}% Profit Ratchet.{quant_warn}"
        ),
        forward_add_note=forward_add_note,
        zones=MomentumZones(
            stop_price=stop_price,
            stop_pct=stop_dist_pct,
            stop_label=stop_label,
            buy_zone_low=buy_low,
            buy_zone_high=buy_high,
            buy_zone_label=buy_label,
            next_tier_price=next_tier_price,
            next_tier_label=next_tier_label,
        ),
    )


# ---------------------------------------------------------------------------
# Review / Order Acknowledgement Evaluation (Pure)
# ---------------------------------------------------------------------------

def evaluate_acknowledgement_state(
    ack_row: Optional[RecommendationActions],
    current_rule_name: str,
    current_trigger_price: Optional[float],
    now_utc: Optional[datetime] = None,
    price_change_threshold_pct: float = TRIGGER_CHANGE_THRESHOLD_PCT,
) -> AckEvaluation:
    """
    Determine whether an existing acknowledgement still hides the card or should
    automatically resurface with a `NEEDS_UPDATE` flag:
    - Resurfaces if rule changed, trigger price shifted >= 2%, or snooze expired.
    """
    if ack_row is None or not ack_row.is_active:
        return AckEvaluation(status=ACK_UNREVIEWED)

    now = ensure_utc(now_utc or datetime.now(timezone.utc))
    ack_ts = ensure_utc(ack_row.acknowledged_at) if ack_row.acknowledged_at is not None else None
    exp_ts = ensure_utc(ack_row.expires_at) if ack_row.expires_at is not None else None

    if exp_ts is not None and now > exp_ts:
        return AckEvaluation(
            status=ACK_NEEDS_UPDATE,
            reason="Review window expired — time for a fresh check",
            acknowledged_at=ack_ts,
            expires_at=exp_ts,
            action_type=ack_row.action_type,
            acknowledged_rule=ack_row.rule_name,
            acknowledged_price=ack_row.recommended_price,
        )

    if ack_row.rule_name and ack_row.rule_name != current_rule_name:
        return AckEvaluation(
            status=ACK_NEEDS_UPDATE,
            reason=f"Signal changed since last review ({ack_row.rule_name} → {current_rule_name})",
            acknowledged_at=ack_ts,
            expires_at=exp_ts,
            action_type=ack_row.action_type,
            acknowledged_rule=ack_row.rule_name,
            acknowledged_price=ack_row.recommended_price,
        )

    if (
        ack_row.recommended_price is not None
        and ack_row.recommended_price > 0
        and current_trigger_price is not None
        and current_trigger_price > 0
    ):
        pct_shift = abs(current_trigger_price - ack_row.recommended_price) / ack_row.recommended_price * 100.0
        if pct_shift >= price_change_threshold_pct:
            return AckEvaluation(
                status=ACK_NEEDS_UPDATE,
                reason=(
                    f"Trigger shifted {pct_shift:.1f}% "
                    f"(${ack_row.recommended_price:,.2f} → ${current_trigger_price:,.2f})"
                ),
                acknowledged_at=ack_ts,
                expires_at=exp_ts,
                action_type=ack_row.action_type,
                acknowledged_rule=ack_row.rule_name,
                acknowledged_price=ack_row.recommended_price,
            )

    return AckEvaluation(
        status=ACK_ACTIVE,
        reason=None,
        acknowledged_at=ack_ts,
        expires_at=exp_ts,
        action_type=ack_row.action_type,
        acknowledged_rule=ack_row.rule_name,
        acknowledged_price=ack_row.recommended_price,
    )


# ---------------------------------------------------------------------------
# Database Persistence Service (Per-User Buckets & Acknowledgements)
# ---------------------------------------------------------------------------

class PortfolioStrategyService:
    """Manages per-user bucket assignments and recommendation review/order tracking."""

    def __init__(self, session: Session) -> None:
        self.session = session

    def get_user_categories(self, user_id: int) -> Dict[str, str]:
        """Return `{UPPER_SYMBOL: category}` for assigned (`Core`/`Momentum`) buckets of `user_id`."""
        stmt = select(UserTickerSettings).where(UserTickerSettings.user_id == user_id)
        rows = self.session.execute(stmt).scalars().all()
        return {
            (r.symbol or "").strip().upper(): r.category
            for r in rows
            if r.symbol and r.category and r.category != BUCKET_UNASSIGNED
        }

    def set_user_category(self, user_id: int, symbol: str, category: str) -> None:
        """
        Upsert a symbol's bucket (`Core` or `Momentum`). If set to `Unassigned`,
        preserves the row when personal notes exist so notes are never lost.
        """
        sym = (symbol or "").strip().upper()
        if not sym:
            raise ValueError("Symbol cannot be empty.")
        if category not in ASSIGNABLE_BUCKETS:
            raise ValueError(f"Unsupported category '{category}'. Expected one of {ASSIGNABLE_BUCKETS}.")

        try:
            if category == BUCKET_UNASSIGNED:
                existing = self.session.execute(
                    select(UserTickerSettings).where(
                        UserTickerSettings.user_id == user_id,
                        UserTickerSettings.symbol == sym,
                    )
                ).scalar_one_or_none()
                if existing is not None:
                    if existing.notes and existing.notes.strip():
                        existing.category = BUCKET_UNASSIGNED
                    else:
                        self.session.delete(existing)
            else:
                bind = self.session.get_bind()
                dialect_name = bind.dialect.name if bind is not None else "postgresql"
                insert_fn = sqlite_insert if dialect_name == "sqlite" else pg_insert
                stmt = insert_fn(UserTickerSettings).values(
                    user_id=user_id,
                    symbol=sym,
                    category=category,
                )
                upsert_stmt = stmt.on_conflict_do_update(
                    index_elements=["user_id", "symbol"],
                    set_={"category": stmt.excluded.category},
                )
                self.session.execute(upsert_stmt)
            self.session.commit()
        except Exception:
            self.session.rollback()
            raise

    def bulk_set_user_categories(self, user_id: int, assignments: Dict[str, str]) -> int:
        """Persist a batch of `{symbol: category}` updates atomically for `user_id`."""
        updated = 0
        try:
            bind = self.session.get_bind()
            dialect_name = bind.dialect.name if bind is not None else "postgresql"
            insert_fn = sqlite_insert if dialect_name == "sqlite" else pg_insert

            for raw_sym, category in assignments.items():
                sym = (raw_sym or "").strip().upper()
                if not sym or category not in ASSIGNABLE_BUCKETS:
                    continue
                if category == BUCKET_UNASSIGNED:
                    existing = self.session.execute(
                        select(UserTickerSettings).where(
                            UserTickerSettings.user_id == user_id,
                            UserTickerSettings.symbol == sym,
                        )
                    ).scalar_one_or_none()
                    if existing is not None:
                        if existing.notes and existing.notes.strip():
                            existing.category = BUCKET_UNASSIGNED
                        else:
                            self.session.delete(existing)
                else:
                    stmt = insert_fn(UserTickerSettings).values(
                        user_id=user_id,
                        symbol=sym,
                        category=category,
                    )
                    self.session.execute(
                        stmt.on_conflict_do_update(
                            index_elements=["user_id", "symbol"],
                            set_={"category": stmt.excluded.category},
                        )
                    )
                updated += 1
            self.session.commit()
            return updated
        except Exception:
            self.session.rollback()
            raise

    def get_user_ticker_notes(self, user_id: int, symbol: str) -> str:
        """Return saved personal notes for `(user_id, symbol)`, or empty string if none."""
        sym = (symbol or "").strip().upper()
        if not sym:
            return ""
        stmt = select(UserTickerSettings.notes).where(
            UserTickerSettings.user_id == user_id,
            UserTickerSettings.symbol == sym,
        )
        val = self.session.execute(stmt).scalar_one_or_none()
        return val or ""

    def set_user_ticker_notes(self, user_id: int, symbol: str, notes: str) -> None:
        """Upsert personal notes for `(user_id, symbol)` without altering an existing bucket."""
        sym = (symbol or "").strip().upper()
        if not sym:
            raise ValueError("Symbol cannot be empty.")
        cleaned_notes = (notes or "").strip() or None

        try:
            existing = self.session.execute(
                select(UserTickerSettings).where(
                    UserTickerSettings.user_id == user_id,
                    UserTickerSettings.symbol == sym,
                )
            ).scalar_one_or_none()

            if existing is not None:
                if cleaned_notes is None and existing.category == BUCKET_UNASSIGNED:
                    self.session.delete(existing)
                else:
                    existing.notes = cleaned_notes
            elif cleaned_notes is not None:
                self.session.add(
                    UserTickerSettings(
                        user_id=user_id,
                        symbol=sym,
                        category=BUCKET_UNASSIGNED,
                        notes=cleaned_notes,
                    )
                )
            self.session.commit()
        except Exception:
            self.session.rollback()
            raise

    def get_active_acknowledgements(
        self,
        user_id: int,
        bucket: str,
    ) -> Dict[str, RecommendationActions]:
        """Return the most recent active RecommendationActions row per symbol for `(user_id, bucket)`."""
        stmt = (
            select(RecommendationActions)
            .where(
                RecommendationActions.user_id == user_id,
                RecommendationActions.bucket == bucket,
                RecommendationActions.is_active.is_(True),
            )
            .order_by(RecommendationActions.id.desc())
        )
        rows = self.session.execute(stmt).scalars().all()
        latest_by_sym: Dict[str, RecommendationActions] = {}
        for row in rows:
            sym = (row.symbol or "").strip().upper()
            if sym and sym not in latest_by_sym:
                latest_by_sym[sym] = row
        return latest_by_sym

    def mark_action_acknowledged(
        self,
        user_id: int,
        symbol: str,
        bucket: str,
        action_type: str,
        rule_name: str,
        recommended_price: Optional[float] = None,
        details: Optional[str] = None,
        snooze_days: Optional[int] = DEFAULT_REVIEW_SNOOZE_DAYS,
        now_utc: Optional[datetime] = None,
    ) -> RecommendationActions:
        """Persist a Review / Order Placed acknowledgement and supersede any prior active row."""
        sym = (symbol or "").strip().upper()
        ts = ensure_utc(now_utc or datetime.now(timezone.utc))
        expires_at = ts + timedelta(days=snooze_days) if snooze_days is not None else None

        try:
            self.session.execute(
                update(RecommendationActions)
                .where(
                    RecommendationActions.user_id == user_id,
                    RecommendationActions.symbol == sym,
                    RecommendationActions.bucket == bucket,
                    RecommendationActions.is_active.is_(True),
                )
                .values(is_active=False)
            )
            rec = RecommendationActions(
                user_id=user_id,
                symbol=sym,
                bucket=bucket,
                action_type=action_type,
                rule_name=rule_name,
                recommended_price=recommended_price,
                custom_action_details=details,
                acknowledged_at=ts,
                expires_at=expires_at,
                is_active=True,
            )
            self.session.add(rec)
            self.session.commit()
            self.session.refresh(rec)
            return rec
        except Exception:
            self.session.rollback()
            raise

    def clear_acknowledged_action(self, user_id: int, symbol: str, bucket: str) -> None:
        """Unmark/clear active review/order acknowledgements for `(user_id, symbol, bucket)`."""
        sym = (symbol or "").strip().upper()
        try:
            self.session.execute(
                update(RecommendationActions)
                .where(
                    RecommendationActions.user_id == user_id,
                    RecommendationActions.symbol == sym,
                    RecommendationActions.bucket == bucket,
                    RecommendationActions.is_active.is_(True),
                )
                .values(is_active=False)
            )
            self.session.commit()
        except Exception:
            self.session.rollback()
            raise

    def clear_all_bucket_acknowledgements(self, user_id: int, bucket: str) -> None:
        """Reset all active review/order acknowledgements for `(user_id, bucket)`."""
        try:
            self.session.execute(
                update(RecommendationActions)
                .where(
                    RecommendationActions.user_id == user_id,
                    RecommendationActions.bucket == bucket,
                    RecommendationActions.is_active.is_(True),
                )
                .values(is_active=False)
            )
            self.session.commit()
        except Exception:
            self.session.rollback()
            raise
