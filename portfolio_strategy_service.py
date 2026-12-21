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
from models import (
    RecommendationActions,
    UserGameplanItems,
    UserTargetWatchlists,
    UserTickerSettings,
)
from quant_ratings_service import QuantRatingResult

# ---------------------------------------------------------------------------
# Tunable Strategy Constants (centralized for easy refinement)
# ---------------------------------------------------------------------------

BUCKET_CORE: str = "Core"
BUCKET_MOMENTUM: str = "Momentum"
BUCKET_DO_NOT_TRADE: str = "Do Not Trade"
BUCKET_UNASSIGNED: str = "Unassigned"
ASSIGNABLE_BUCKETS: Tuple[str, ...] = (
    BUCKET_UNASSIGNED,
    BUCKET_CORE,
    BUCKET_MOMENTUM,
    BUCKET_DO_NOT_TRADE,
)

# Symbols managed by a dedicated strategy page rather than Core/Momentum
DEDICATED_MANAGER_SYMBOLS = frozenset({"TQQQ"})

# Core strategy thresholds (Bundle C: Market- & Sector-Aware)
CORE_REVIEW_DRAWDOWN_PCT: float = 25.0          # Relative-strength-gated drawdown review (-25% when lagging SPY/Sector)
CORE_CATASTROPHIC_DRAWDOWN_PCT: float = 35.0    # Always triggers Thesis Review regardless of SPY/Sector
CORE_MIN_QUANT_RATING: float = 2.5              # Flag Thesis Review if fresh Quant Rating < 2.5
CORE_MIN_WALL_STREET_RATING: float = 2.8        # Flag Thesis Review if Wall Street consensus < 2.8 (with >= 5 analysts)
CORE_RS_LAG_TRIGGER_PCT: float = -5.0           # Company-specific RS lag threshold vs SPY
CORE_TRIM_STRETCH_PCT: float = 25.0             # Optional trim notice if > +25% above 50 SMA...
CORE_TRIM_RSI_THRESHOLD: float = 75.0           # ...AND RSI(14) > 75
CORE_DIP_UPPER_MULT: float = 0.90               # Fallback Buy Zone upper (-10% off 52W High)
CORE_DIP_LOWER_MULT: float = 0.85               # Fallback Buy Zone lower (-15% off 52W High)

# Quant Rating pastel badge thresholds (official Seeking Alpha defaults; tunable)
QUANT_BUY_THRESHOLD: float = 3.5                # > 3.5 -> Buy (pastel green)
QUANT_SELL_THRESHOLD: float = 2.0               # < 2.0 -> Sell (pastel red); 2.0–3.5 -> Hold (pastel yellow)

# Momentum strategy default thresholds (Standard / Not Rated leash; scaled by Conviction 1–5 in Bundle C)
MOMENTUM_BASE_HARD_STOP_PCT: float = 10.0
MOMENTUM_LEVERAGED_HARD_STOP_PCT: float = 13.0
MOMENTUM_ATR_MULTIPLIER: float = 2.0
MOMENTUM_MIN_ADX_ENTRY: float = 20.0
MOMENTUM_TIER1_GAIN_PCT: float = 20.0           # Profit Ratchet (Standard): +20% -> 12% trail (min 2.0x ATR)
MOMENTUM_TIER2_GAIN_PCT: float = 40.0           # Strong Runner (Standard):  +40% -> 10% trail (min 2.0x ATR)
MOMENTUM_TIER3_GAIN_PCT: float = 70.0           # Rocket Ride (Standard):    +70% -> 8% trail (min 2.0x ATR)

# GICS Sector -> SPDR Sector ETF benchmark map (Bundle C)
SECTOR_TO_ETF: Dict[str, str] = {
    "technology": "XLK",
    "information technology": "XLK",
    "financial services": "XLF",
    "financials": "XLF",
    "healthcare": "XLV",
    "health care": "XLV",
    "energy": "XLE",
    "industrials": "XLI",
    "consumer cyclical": "XLY",
    "consumer discretionary": "XLY",
    "consumer defensive": "XLP",
    "consumer staples": "XLP",
    "utilities": "XLU",
    "basic materials": "XLB",
    "materials": "XLB",
    "real estate": "XLRE",
    "communication services": "XLC",
}

_INDUSTRY_SECTOR_KEYWORDS: Tuple[Tuple[Tuple[str, ...], str], ...] = (
    (("semiconductor", "software", "hardware", "it services", "electronic", "cyber", "tech"), "XLK"),
    (("bank", "insurance", "asset management", "capital market", "fintech", "financial"), "XLF"),
    (("biotech", "pharma", "health", "medical", "life sciences", "hospital"), "XLV"),
    (("oil", "gas", "energy", "coal", "midstream", "refining"), "XLE"),
    (("aerospace", "defense", "machinery", "airline", "railroad", "construction", "industrial", "logistics"), "XLI"),
    (("retail", "auto", "hotel", "restaurant", "apparel", "homebuilding", "leisure", "cruise"), "XLY"),
    (("beverage", "food", "household", "tobacco", "grocery", "personal products"), "XLP"),
    (("utilit", "electric", "water"), "XLU"),
    (("chemical", "metal", "mining", "gold", "steel", "copper", "paper", "material"), "XLB"),
    (("reit", "real estate"), "XLRE"),
    (("telecom", "media", "entertainment", "interactive", "broadcast", "wireless"), "XLC"),
)

_GRADE_TO_SCORE: Dict[str, float] = {
    "A+": 5.0, "A": 4.7, "A-": 4.3,
    "B+": 4.0, "B": 3.7, "B-": 3.3,
    "C+": 3.0, "C": 2.7, "C-": 2.3,
    "D+": 2.0, "D": 1.7, "D-": 1.3,
    "F": 1.0,
}

# Falling knife filter (shared across Core, Momentum, and future Watchlists)
FALLING_KNIFE_SLOPE_PCT: float = -5.0       # 10-day 50 SMA slope < -5%
FALLING_KNIFE_RSI: float = 30.0             # OR slope < 0 AND RSI < 30

# Action / Review tracking thresholds
DEFAULT_REVIEW_SNOOZE_DAYS: int = 7
TRIGGER_CHANGE_THRESHOLD_PCT: float = 2.0

# Expiring User Conviction & Relative Strength vs. SPY thresholds (Part 2)
CONVICTION_MAX_AGE_DAYS: int = 30
CONVICTION_LABELS: Dict[int, str] = {
    1: "1 — Uncertain (Tight Leash)",
    2: "2 — Cautious (Tight Leash)",
    3: "3 — Standard / Balanced",
    4: "4 — High Conviction (Wide Leash)",
    5: "5 — Max Conviction (Widest Leash)",
}
RS_OUTPERFORM_THRESHOLD_PCT: float = 2.0
RS_LAG_THRESHOLD_PCT: float = -2.0

# Core Thesis Review Decisions (Bundle A + Hold & Watch)
THESIS_INTACT: str = "INTACT"
THESIS_HOLD_ONLY: str = "HOLD_ONLY"
THESIS_EXIT_PLAN: str = "EXIT_PLAN"
THESIS_RECHECK_DAYS: int = 45

# Proximity-Aware Guardrail Alerts & Deploy Capital Buy-Zone Windows (max of fixed % or 1.5x ATR)
CORE_ALERT_PROXIMITY_PCT: float = 10.0
CORE_ALERT_PROXIMITY_MAX_PCT: float = 20.0
NEAR_BUY_ZONE_DEFAULT_PCT: float = 5.0
NEAR_BUY_ZONE_MAX_PCT: float = 15.0
PROXIMITY_ATR_MULTIPLIER: float = 1.5

# Core Buy Zone width caps & Breakout / Manual Target proximity rules (Part 3A)
CORE_BUY_ZONE_MAX_WIDTH_PCT: float = 10.0       # Cap classic 100–50 SMA & Early Recovery buy zones at 10% width
CORE_SUPPORT_ZONE_BAND_PCT: float = 6.0         # Below-50-SMA support buy zone hugs floor up to +6%
BREAKOUT_CHASE_BASE_PCT: float = 5.0            # Breakout Confirmed stays actionable up to +5% (or 1x ATR, max 10%)
BREAKOUT_CHASE_MAX_PCT: float = 10.0
MANUAL_TARGET_PROXIMITY_PCT: float = 2.0        # Flag/dedupe manual targets within 2.0% of TPE auto targets

ENTRY_TYPE_PULLBACK: str = "PULLBACK"
ENTRY_TYPE_BREAKOUT: str = "BREAKOUT"

# Deploy Capital Opportunity Groups & Quality Pruning Gates
OPP_GROUP_IN_ZONE: str = "IN_BUY_ZONE"
OPP_GROUP_NEAR_ZONE: str = "NEAR_BUY_ZONE"
OPP_GROUP_EXTENDED: str = "EXTENDED"
OPP_GROUP_EXCLUDED: str = "EXCLUDED"
DEPLOY_DEFAULT_MIN_SCORE: float = 70.0
DEPLOY_DEFAULT_MIN_QUALITY: float = 35.0
DEPLOY_PATIENCE_GAP_PTS: float = 10.0

# Pass 1 Quality Grades
QUALITY_STRONG: str = "Strong"
QUALITY_NEUTRAL: str = "Neutral / Watch"
QUALITY_WEAK: str = "Weak / Review"

# Pass 2 Technical Postures
POSTURE_BUY_ZONE: str = "PULLBACK_BUY_ZONE"
POSTURE_UPTREND: str = "UPTREND_HOLD"
POSTURE_RECOVERY: str = "EARLY_RECOVERY"
POSTURE_EXTENDED: str = "EXTENDED_TRIM_ZONE"
POSTURE_WEAK: str = "WEAK_BELOW_50SMA"
POSTURE_FALLING_KNIFE: str = "FALLING_KNIFE"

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
    high_20: Optional[float] = None
    ret_20d_pct: Optional[float] = None
    ret_60d_pct: Optional[float] = None


@dataclass(frozen=True)
class MarketRegimeSnapshot:
    """Lightweight macro context (SPY, IWM, ^VIX) for Relative Strength & market awareness."""

    spy_price: Optional[float]
    spy_sma_50: Optional[float]
    spy_sma_200: Optional[float]
    spy_ret_1d_pct: Optional[float]
    spy_ret_20d_pct: Optional[float]
    spy_ret_60d_pct: Optional[float]
    spy_trend_label: str
    vix_level: Optional[float]
    vix_5d_change_pct: Optional[float]
    iwm_vs_spy_1d_pct: Optional[float]
    iwm_vs_spy_20d_pct: Optional[float]
    breadth_label: str
    fetched_at: Optional[datetime]
    is_available: bool
    sector_ret_20d: Optional[Dict[str, float]] = None


@dataclass(frozen=True)
class MomentumLeashProfile:
    """Conviction-scaled stop & profit-ratchet leash profile for Momentum holdings."""

    tier_name: str               # 'Wide', 'Standard', 'Tight'
    badge_label: str             # e.g., 'Wide Leash (2.5×ATR)'
    base_hard_stop_pct: float
    atr_multiplier: float
    tier1_gain_pct: float
    tier1_trail_pct: float
    tier2_gain_pct: float
    tier2_trail_pct: float
    tier3_gain_pct: float
    tier3_trail_pct: float
    macd_hair_trigger: bool
    macd_trail_pct: float


def resolve_sector_etf(
    sector: Optional[str] = None,
    sector_industry: Optional[str] = None,
) -> Optional[str]:
    """Map a Yahoo GICS sector or Seeking Alpha industry string to its SPDR Sector ETF."""
    if sector:
        clean_s = sector.strip().lower()
        if clean_s in SECTOR_TO_ETF:
            return SECTOR_TO_ETF[clean_s]
    if sector_industry:
        low = sector_industry.strip().lower()
        if low in SECTOR_TO_ETF:
            return SECTOR_TO_ETF[low]
        for keywords, etf in _INDUSTRY_SECTOR_KEYWORDS:
            if any(kw in low for kw in keywords):
                return etf
    return None


def get_momentum_leash_profile(
    conviction_score: Optional[int] = None,
    is_leveraged: bool = False,
) -> MomentumLeashProfile:
    """Return volatility-adjusted, conviction-scaled Momentum stop & ratchet rules."""
    lev_pad = 3.0 if is_leveraged else 0.0
    if conviction_score is not None and conviction_score >= 4:
        return MomentumLeashProfile(
            tier_name="Wide",
            badge_label=f"Wide Leash (Conv {conviction_score}/5 · 2.5×ATR)",
            base_hard_stop_pct=12.0 + lev_pad,
            atr_multiplier=2.5,
            tier1_gain_pct=25.0,
            tier1_trail_pct=14.0,
            tier2_gain_pct=50.0,
            tier2_trail_pct=11.0,
            tier3_gain_pct=80.0,
            tier3_trail_pct=9.0,
            macd_hair_trigger=False,
            macd_trail_pct=11.0,
        )
    if conviction_score is not None and conviction_score <= 2:
        return MomentumLeashProfile(
            tier_name="Tight",
            badge_label=f"Tight Leash (Conv {conviction_score}/5 · 1.5×ATR)",
            base_hard_stop_pct=7.0 + lev_pad,
            atr_multiplier=1.5,
            tier1_gain_pct=15.0,
            tier1_trail_pct=9.0,
            tier2_gain_pct=30.0,
            tier2_trail_pct=7.0,
            tier3_gain_pct=50.0,
            tier3_trail_pct=6.0,
            macd_hair_trigger=True,
            macd_trail_pct=6.0,
        )
    return MomentumLeashProfile(
        tier_name="Standard",
        badge_label="Standard Leash (2.0×ATR)",
        base_hard_stop_pct=10.0 + lev_pad,
        atr_multiplier=2.0,
        tier1_gain_pct=20.0,
        tier1_trail_pct=12.0,
        tier2_gain_pct=40.0,
        tier2_trail_pct=10.0,
        tier3_gain_pct=70.0,
        tier3_trail_pct=8.0,
        macd_hair_trigger=True,
        macd_trail_pct=8.0,
    )


@dataclass(frozen=True)
class UserConvictionResult:
    """Expiring per-user conviction score (1–5), failing closed after CONVICTION_MAX_AGE_DAYS."""

    score: Optional[int]
    raw_score: Optional[int]
    updated_at: Optional[datetime]
    expires_at: Optional[datetime]
    is_expired: bool
    is_available: bool
    max_age_days: int = CONVICTION_MAX_AGE_DAYS

    @property
    def label(self) -> str:
        if self.is_available and self.score in CONVICTION_LABELS:
            return CONVICTION_LABELS[self.score]
        if self.is_expired:
            return "Expired — Reconfirm"
        return "Not Rated"


@dataclass(frozen=True)
class UserThesisDecision:
    """Resolved Core Thesis Review decision with 45-day live re-evaluation & guardrail protection."""

    status: Optional[str]              # 'INTACT', 'EXIT_PLAN', or None
    guardrail_price: Optional[float]   # Locked support floor (< live_price at decision time)
    decided_at: Optional[datetime]
    expires_at: Optional[datetime]
    is_active: bool                    # True only when active and NOT retriggered/expired/healed
    is_retriggered: bool               # True when guardrail broke, Quant < 2.5, or 45d expired while impaired
    retrigger_reason: Optional[str] = None
    recheck_days: int = THESIS_RECHECK_DAYS


@dataclass(frozen=True)
class Pass1QualityResult:
    """Pass 1: Cost-basis-free Multi-Signal Company Quality, RS vs. SPY/Sector, & Conviction Divergence."""

    symbol: str
    quality_grade: str
    quality_badge: str
    rs_20d_pct: Optional[float]
    rs_60d_pct: Optional[float]
    rs_label: str
    conviction: UserConvictionResult
    divergence_warning: Optional[str]
    reasons: Tuple[str, ...] = ()
    composite_score: Optional[float] = None
    analyst_consensus_score: Optional[float] = None
    factor_health_score: Optional[float] = None
    sector_etf: Optional[str] = None
    rs_sector_20d_pct: Optional[float] = None
    rs_sector_label: str = "Unavailable"
    conviction_review_note: Optional[str] = None


@dataclass(frozen=True)
class Pass2TechnicalResult:
    """Pass 2: Cost-basis-free Price Action Posture & Explicit Structural Price Zones."""

    symbol: str
    posture: str
    posture_badge: str
    buy_zone_low: Optional[float]
    buy_zone_high: Optional[float]
    buy_zone_label: str
    bounce_target_price: Optional[float]
    bounce_target_label: str
    structural_floor: Optional[float]
    structural_floor_label: str
    trim_zone_start: Optional[float]
    trim_zone_label: str
    forward_add_note: str
    confirm_add_price: Optional[float] = None
    confirm_add_label: str = "—"


@dataclass(frozen=True)
class AccountPositionInput:
    """Single brokerage account holding slice for Pass 3 per-account execution."""

    account_id: int
    account_number: str
    tax_treatment: Optional[str]
    quantity: float
    avg_cost: Optional[float]
    basis: Optional[float]


@dataclass(frozen=True)
class AccountExecutionPlan:
    """Pass 3: Per-account execution plan combining Pass 1 + Pass 2 + account cost basis."""

    account_id: int
    account_number: str
    tax_treatment: Optional[str]
    quantity: float
    avg_cost: Optional[float]
    basis: Optional[float]
    gain_pct: Optional[float]
    priority: str
    status_badge: str
    rule_name: str
    order_type: str
    trigger_price: Optional[float]
    bounce_target_price: Optional[float]
    trailing_stop_pct: Optional[float]
    trailing_stop_dollars: Optional[float]
    recommended_order_summary: str
    position_plan: str
    leash_label: str = "Standard Leash (2.0×ATR)"


@dataclass(frozen=True)
class PriceZones:
    """Actionable price zones for a Core holding (Present-Tense Floor, Pullback/Confirm Add, Trim Zone)."""

    review_floor: Optional[float]
    review_floor_label: str
    buy_zone_low: Optional[float]
    buy_zone_high: Optional[float]
    buy_zone_label: str
    trim_zone_start: Optional[float]
    trim_zone_label: str
    confirm_add_price: Optional[float] = None
    confirm_add_label: str = "—"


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
class GuardrailAlertProximity:
    """Distinguishes whether a Core Guardrail Floor warrants an active Fidelity alert vs. passive awareness."""

    alert_needed: bool
    cushion_pct: Optional[float]
    effective_threshold_pct: float
    atr_expanded: bool
    is_locked_thesis: bool
    reason: str


@dataclass(frozen=True)
class ManualTargetProximityResult:
    """Checks whether user-entered Watchlist targets overlap TPE's dynamically calculated levels."""

    has_notice: bool
    buy_overlaps_auto: bool
    breakout_overlaps_auto: bool
    notices: Tuple[str, ...] = ()


@dataclass(frozen=True)
class BuyOpportunityEvaluation:
    """Quality + Price/Entry buy opportunity ranking for Deploy Capital (Holdings + Watchlist)."""

    symbol: str
    source: str  # "Core", "Momentum", "Watchlist", or "Watchlist (Custom)"
    group: str  # OPP_GROUP_IN_ZONE, OPP_GROUP_NEAR_ZONE, OPP_GROUP_EXTENDED, OPP_GROUP_EXCLUDED
    exclude_reason: Optional[str]
    total_score: float  # 0–100 (Quality 60 + Price 40)
    quality_score: float  # 0–60
    price_score: float  # 0–40
    live_price: Optional[float]
    buy_zone_low: Optional[float]
    buy_zone_high: Optional[float]
    buy_zone_label: str
    custom_buy_target: Optional[float]
    structural_floor: Optional[float]
    structural_floor_label: str
    distance_to_zone_pct: Optional[float]  # 0 inside; >0 above buy_zone_high/breakout; <0 below
    effective_near_window_pct: float
    atr_expanded: bool
    alert_price: Optional[float]
    capped_upside_pct: Optional[float]
    summary_note: str
    score_reasons: Tuple[str, ...] = ()
    entry_type: str = ENTRY_TYPE_PULLBACK
    confirm_entry_price: Optional[float] = None
    confirm_entry_label: str = "—"
    custom_breakout_target: Optional[float] = None
    is_custom_target: bool = False
    breakout_chase_window_pct: float = BREAKOUT_CHASE_BASE_PCT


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
    thesis_decision: Optional[UserThesisDecision] = None
    has_review_trigger: bool = False
    alert_proximity: Optional[GuardrailAlertProximity] = None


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
    leash_label: str = "Standard Leash (2.0×ATR)"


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
    high_20 = _safe_float(high.tail(20).max())

    # Trailing 20-day and 60-day returns (for Relative Strength vs. SPY)
    ref_close = live_price if (live_price is not None and live_price > 0) else _safe_float(close.iloc[-1])
    ret_20d_pct: Optional[float] = None
    if ref_close is not None and n_bars >= 21:
        base_20 = _safe_float(close.iloc[-21])
        if base_20 and base_20 > 0:
            ret_20d_pct = ((ref_close - base_20) / base_20) * 100.0
    ret_60d_pct: Optional[float] = None
    if ref_close is not None and n_bars >= 61:
        base_60 = _safe_float(close.iloc[-61])
        if base_60 and base_60 > 0:
            ret_60d_pct = ((ref_close - base_60) / base_60) * 100.0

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

    ref_price = live_price if (live_price is not None and live_price > 0) else _safe_float(close.iloc[-1])

    # Present-tense Falling Knife pre-filter:
    # A stock trading ABOVE its 20 EMA or 50 SMA is NOT a falling knife, even if the
    # lagging 50-day SMA slope is still negative from an earlier selloff (e.g., V-recovery).
    below_short_term_mas = False
    if ref_price is not None:
        if ema_20 is not None and sma_50 is not None:
            below_short_term_mas = ref_price < ema_20 and ref_price < sma_50
        elif ema_20 is not None:
            below_short_term_mas = ref_price < ema_20
        elif sma_50 is not None:
            below_short_term_mas = ref_price < sma_50

    momentum_bearish = bool(
        (rsi_14 is not None and rsi_14 < 45.0)
        or (macd_line is not None and macd_signal is not None and macd_line < macd_signal)
        or (minus_di is not None and plus_di is not None and minus_di > plus_di)
    )
    has_momentum_inputs = (rsi_14 is not None) or (macd_line is not None and macd_signal is not None)

    falling_knife = False
    if below_short_term_mas and sma_50_slope_pct is not None:
        if sma_50_slope_pct < FALLING_KNIFE_SLOPE_PCT and (momentum_bearish or not has_momentum_inputs):
            falling_knife = True
        elif sma_50_slope_pct < 0.0 and rsi_14 is not None and rsi_14 < FALLING_KNIFE_RSI:
            falling_knife = True

    trend_label = _classify_trend_label(
        ref_price,
        sma_50,
        sma_50_slope_pct,
        falling_knife,
        ema_20=ema_20,
    )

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
        high_20=high_20,
        ret_20d_pct=ret_20d_pct,
        ret_60d_pct=ret_60d_pct,
    )


def _classify_trend_label(
    price: Optional[float],
    sma_50: Optional[float],
    slope_pct: Optional[float],
    falling_knife: bool,
    ema_20: Optional[float] = None,
) -> str:
    if falling_knife:
        return "🔪 Falling Knife"
    if price is None or sma_50 is None or slope_pct is None:
        return "➡️ Developing"
    if price > sma_50 and slope_pct > 0.0:
        return "📈 Uptrend"
    if price >= sma_50 and slope_pct <= 0.0:
        return "🔄 Early Recovery"
    if ema_20 is not None and price > ema_20 and price < sma_50 and slope_pct <= 0.0:
        return "🔄 Early Recovery"
    if price <= sma_50 and slope_pct > 0.0:
        return "🔄 Pullback in Uptrend"
    if price < sma_50 and slope_pct < 0.0:
        return "📉 Downtrend"
    return "➡️ Consolidating"


# ---------------------------------------------------------------------------
# Part 2: Lightweight Market Regime Context, Bounce Targets & 3-Pass Engine
# ---------------------------------------------------------------------------

def _calc_trailing_return_pct(close_series: pd.Series, lookback_bars: int) -> Optional[float]:
    if len(close_series) <= lookback_bars:
        return None
    latest = _safe_float(close_series.iloc[-1])
    base = _safe_float(close_series.iloc[-(lookback_bars + 1)])
    if latest is None or base is None or base <= 0:
        return None
    return ((latest - base) / base) * 100.0


def compute_market_regime(
    spy_df: Optional[pd.DataFrame],
    iwm_df: Optional[pd.DataFrame] = None,
    vix_df: Optional[pd.DataFrame] = None,
    fetched_at: Optional[datetime] = None,
    sector_dfs: Optional[Dict[str, pd.DataFrame]] = None,
) -> MarketRegimeSnapshot:
    """
    Compute lightweight macro context from SPY, IWM, and ^VIX daily bars.
    Fails closed (is_available=False) if SPY data is missing or unusable.
    """
    if spy_df is None or spy_df.empty:
        return MarketRegimeSnapshot(
            spy_price=None,
            spy_sma_50=None,
            spy_sma_200=None,
            spy_ret_1d_pct=None,
            spy_ret_20d_pct=None,
            spy_ret_60d_pct=None,
            spy_trend_label="Unavailable",
            vix_level=None,
            vix_5d_change_pct=None,
            iwm_vs_spy_1d_pct=None,
            iwm_vs_spy_20d_pct=None,
            breadth_label="Unavailable",
            fetched_at=fetched_at,
            is_available=False,
        )

    try:
        spy_clean = _normalize_ohlc_df(spy_df)
    except Exception:
        return MarketRegimeSnapshot(
            spy_price=None,
            spy_sma_50=None,
            spy_sma_200=None,
            spy_ret_1d_pct=None,
            spy_ret_20d_pct=None,
            spy_ret_60d_pct=None,
            spy_trend_label="Unavailable",
            vix_level=None,
            vix_5d_change_pct=None,
            iwm_vs_spy_1d_pct=None,
            iwm_vs_spy_20d_pct=None,
            breadth_label="Unavailable",
            fetched_at=fetched_at,
            is_available=False,
        )

    if len(spy_clean) < 2:
        return MarketRegimeSnapshot(
            spy_price=None,
            spy_sma_50=None,
            spy_sma_200=None,
            spy_ret_1d_pct=None,
            spy_ret_20d_pct=None,
            spy_ret_60d_pct=None,
            spy_trend_label="Unavailable",
            vix_level=None,
            vix_5d_change_pct=None,
            iwm_vs_spy_1d_pct=None,
            iwm_vs_spy_20d_pct=None,
            breadth_label="Unavailable",
            fetched_at=fetched_at,
            is_available=False,
        )

    spy_close = spy_clean["Close"]
    spy_price = _safe_float(spy_close.iloc[-1])
    spy_sma_50 = _safe_float(spy_close.rolling(50).mean().iloc[-1]) if len(spy_close) >= 50 else None
    spy_sma_200 = _safe_float(spy_close.rolling(200).mean().iloc[-1]) if len(spy_close) >= 200 else None
    spy_ret_1d = _calc_trailing_return_pct(spy_close, 1)
    spy_ret_20d = _calc_trailing_return_pct(spy_close, 20)
    spy_ret_60d = _calc_trailing_return_pct(spy_close, 60)

    if spy_price is not None and spy_sma_50 is not None and spy_sma_200 is not None:
        if spy_price > spy_sma_50 and spy_price > spy_sma_200:
            spy_trend_label = "🟢 Bullish (Above 50 & 200 SMA)"
        elif spy_price <= spy_sma_50 and spy_price > spy_sma_200:
            spy_trend_label = "🟡 Pullback (Below 50, Above 200 SMA)"
        elif spy_price > spy_sma_50 and spy_price <= spy_sma_200:
            spy_trend_label = "🟡 Recovering (Above 50, Below 200 SMA)"
        else:
            spy_trend_label = "🔴 Bearish (Below 50 & 200 SMA)"
    elif spy_price is not None and spy_sma_50 is not None:
        spy_trend_label = "🟢 Above 50 SMA" if spy_price > spy_sma_50 else "🔴 Below 50 SMA"
    else:
        spy_trend_label = "➡️ Developing"

    vix_level: Optional[float] = None
    vix_5d_change_pct: Optional[float] = None
    if vix_df is not None and not vix_df.empty:
        try:
            vix_clean = _normalize_ohlc_df(vix_df)
            if not vix_clean.empty:
                vix_close = vix_clean["Close"]
                vix_level = _safe_float(vix_close.iloc[-1])
                vix_5d_change_pct = _calc_trailing_return_pct(vix_close, 5)
        except Exception:
            pass

    iwm_vs_spy_1d: Optional[float] = None
    iwm_vs_spy_20d: Optional[float] = None
    breadth_label = "Unavailable"
    if iwm_df is not None and not iwm_df.empty:
        try:
            iwm_clean = _normalize_ohlc_df(iwm_df)
            if len(iwm_clean) >= 2:
                iwm_close = iwm_clean["Close"]
                iwm_ret_1d = _calc_trailing_return_pct(iwm_close, 1)
                iwm_ret_20d = _calc_trailing_return_pct(iwm_close, 20)
                if iwm_ret_1d is not None and spy_ret_1d is not None:
                    iwm_vs_spy_1d = iwm_ret_1d - spy_ret_1d
                if iwm_ret_20d is not None and spy_ret_20d is not None:
                    iwm_vs_spy_20d = iwm_ret_20d - spy_ret_20d
                    if iwm_vs_spy_20d >= RS_OUTPERFORM_THRESHOLD_PCT:
                        breadth_label = "🟢 Broad (IWM Leading)"
                    elif iwm_vs_spy_20d <= RS_LAG_THRESHOLD_PCT:
                        breadth_label = "🟡 Narrow (Mega-Cap Led)"
                    else:
                        breadth_label = "⚪ Balanced Breadth"
        except Exception:
            pass

    sector_ret_20d: Dict[str, float] = {}
    if sector_dfs:
        for etf_sym, s_df in sector_dfs.items():
            if s_df is None or s_df.empty:
                continue
            try:
                s_clean = _normalize_ohlc_df(s_df)
                if len(s_clean) >= 21:
                    r20 = _calc_trailing_return_pct(s_clean["Close"], 20)
                    if r20 is not None:
                        sector_ret_20d[etf_sym.strip().upper()] = r20
            except Exception:
                continue

    return MarketRegimeSnapshot(
        spy_price=spy_price,
        spy_sma_50=spy_sma_50,
        spy_sma_200=spy_sma_200,
        spy_ret_1d_pct=spy_ret_1d,
        spy_ret_20d_pct=spy_ret_20d,
        spy_ret_60d_pct=spy_ret_60d,
        spy_trend_label=spy_trend_label,
        vix_level=vix_level,
        vix_5d_change_pct=vix_5d_change_pct,
        iwm_vs_spy_1d_pct=iwm_vs_spy_1d,
        iwm_vs_spy_20d_pct=iwm_vs_spy_20d,
        breadth_label=breadth_label,
        fetched_at=fetched_at,
        is_available=spy_price is not None,
        sector_ret_20d=sector_ret_20d if sector_ret_20d else None,
    )


def compute_bounce_target(
    live_price: Optional[float],
    technicals: Optional[StockTechnicals],
) -> Tuple[Optional[float], str]:
    """
    Compute an explicit dollar bounce/trim target strictly above `live_price`.
    Prefers the nearest meaningful overhead moving average (20-Day EMA or 50-Day SMA
    at least +1.5% above live price), falling back to +1.5×ATR(14), then +5%.
    """
    if live_price is None or live_price <= 0:
        return (None, "Unavailable")

    min_overhead = live_price * 1.015
    candidates: List[Tuple[float, str]] = []
    if technicals is not None and technicals.is_available:
        if technicals.ema_20 is not None and technicals.ema_20 >= min_overhead:
            candidates.append((technicals.ema_20, "20-Day EMA"))
        if technicals.sma_50 is not None and technicals.sma_50 >= min_overhead:
            candidates.append((technicals.sma_50, "50-Day SMA"))

    if candidates:
        return min(candidates, key=lambda x: x[0])

    if technicals is not None and technicals.is_available and technicals.atr_14 is not None and technicals.atr_14 > 0:
        return (live_price + 1.5 * technicals.atr_14, "+1.5×ATR Bounce")

    return (live_price * 1.05, "+5% Technical Bounce")


def build_user_conviction(
    score: Optional[int],
    updated_at: Optional[datetime],
    as_of_utc: Optional[datetime] = None,
    max_age_days: int = CONVICTION_MAX_AGE_DAYS,
) -> UserConvictionResult:
    """Resolve a user conviction score (1–5) with strict fail-closed 30-day expiration."""
    if score is None or score not in CONVICTION_LABELS:
        return UserConvictionResult(
            score=None,
            raw_score=None,
            updated_at=None,
            expires_at=None,
            is_expired=False,
            is_available=False,
            max_age_days=max_age_days,
        )

    if updated_at is None:
        return UserConvictionResult(
            score=None,
            raw_score=int(score),
            updated_at=None,
            expires_at=None,
            is_expired=True,
            is_available=False,
            max_age_days=max_age_days,
        )

    now = ensure_utc(as_of_utc or datetime.now(timezone.utc))
    upd = ensure_utc(updated_at)
    exp = upd + timedelta(days=max_age_days)
    if now > exp:
        return UserConvictionResult(
            score=None,
            raw_score=int(score),
            updated_at=upd,
            expires_at=exp,
            is_expired=True,
            is_available=False,
            max_age_days=max_age_days,
        )

    return UserConvictionResult(
        score=int(score),
        raw_score=int(score),
        updated_at=upd,
        expires_at=exp,
        is_expired=False,
        is_available=True,
        max_age_days=max_age_days,
    )


def evaluate_pass1_quality(
    symbol: str,
    live_price: Optional[float],
    technicals: Optional[StockTechnicals],
    quant_rating_result: Optional[QuantRatingResult] = None,
    market_regime: Optional[MarketRegimeSnapshot] = None,
    conviction: Optional[UserConvictionResult] = None,
    fundamentals: Optional[object] = None,
) -> Pass1QualityResult:
    """
    Pass 1 (Zero Cost Basis — Bundle C Multi-Signal Quality Scorecard):
    Combines four transparent, fail-closed pillars (re-weighted over available data):
    - 40% Seeking Alpha Quant Rating
    - 25% Wall Street & SA Analyst Consensus (SA Wall St + Yahoo recommendationMean + SA Analysts)
    - 15% Fundamental Factor Health (SA Growth, Profitability, EPS Revisions)
    - 20% Relative Strength vs. SPY & SPDR Sector ETF + 200-Day SMA Structure
    Plus Anti-Echo-Chamber Divergence Detection against optional 30-day User Conviction.
    """
    sym = (symbol or "").strip().upper()
    conv = conviction if conviction is not None else build_user_conviction(None, None)

    tech_ok = technicals is not None and technicals.is_available
    regime_ok = market_regime is not None and market_regime.is_available
    fund_ok = fundamentals is not None and bool(getattr(fundamentals, "is_available", False))

    # 1. Relative Strength vs. SPY (20d & 60d) + SPDR Sector ETF (20d)
    rs_20d: Optional[float] = None
    rs_60d: Optional[float] = None
    if tech_ok and technicals is not None and regime_ok and market_regime is not None:
        if technicals.ret_20d_pct is not None and market_regime.spy_ret_20d_pct is not None:
            rs_20d = technicals.ret_20d_pct - market_regime.spy_ret_20d_pct
        if technicals.ret_60d_pct is not None and market_regime.spy_ret_60d_pct is not None:
            rs_60d = technicals.ret_60d_pct - market_regime.spy_ret_60d_pct

    primary_rs = rs_20d if rs_20d is not None else rs_60d
    if primary_rs is None:
        rs_label = "Unavailable"
    elif primary_rs >= RS_OUTPERFORM_THRESHOLD_PCT:
        rs_label = "Outperforming"
    elif primary_rs <= RS_LAG_THRESHOLD_PCT:
        rs_label = "Lagging"
    else:
        rs_label = "In-Line"

    sector_str = getattr(fundamentals, "sector", None) if fund_ok else None
    sa_ind_str = getattr(quant_rating_result, "sector_industry", None) if quant_rating_result is not None else None
    sector_etf = resolve_sector_etf(sector=sector_str, sector_industry=sa_ind_str)
    rs_sector_20d: Optional[float] = None
    rs_sector_label = "Unavailable"
    if (
        sector_etf
        and tech_ok
        and technicals is not None
        and technicals.ret_20d_pct is not None
        and regime_ok
        and market_regime is not None
        and market_regime.sector_ret_20d
        and sector_etf in market_regime.sector_ret_20d
    ):
        rs_sector_20d = technicals.ret_20d_pct - market_regime.sector_ret_20d[sector_etf]
        if rs_sector_20d >= RS_OUTPERFORM_THRESHOLD_PCT:
            rs_sector_label = "Outperforming"
        elif rs_sector_20d <= RS_LAG_THRESHOLD_PCT:
            rs_sector_label = "Lagging"
        else:
            rs_sector_label = "In-Line"

    # 2. Gather All Objective Quality Pillars
    weak_reasons: List[str] = []
    positive_reasons: List[str] = []

    # Pillar 1 (40%): Fresh Seeking Alpha Quant Rating
    quant_ok = (
        quant_rating_result is not None
        and quant_rating_result.is_available
        and quant_rating_result.quant_rating is not None
    )
    quant_score = float(quant_rating_result.quant_rating) if quant_ok and quant_rating_result else None
    if quant_score is not None:
        if quant_score < CORE_MIN_QUANT_RATING:
            weak_reasons.append(f"Quant Rating {quant_score:.2f} (< {CORE_MIN_QUANT_RATING:.1f})")
        elif quant_score > QUANT_BUY_THRESHOLD:
            positive_reasons.append(f"Quant Buy ({quant_score:.2f})")

    # Pillar 2 (25%): Wall Street & SA Analyst Consensus Blend
    analyst_parts: List[Tuple[float, float]] = []  # (score_1_to_5, weight)
    ws_weak_flag = False

    yf_rec_mean = _safe_float(getattr(fundamentals, "recommendation_mean", None)) if fund_ok else None
    yf_analyst_cnt = getattr(fundamentals, "analyst_count", None) if fund_ok else None
    if yf_rec_mean is not None and 1.0 <= yf_rec_mean <= 5.0:
        # Yahoo recommendationMean: 1.0 = Strong Buy, 5.0 = Strong Sell -> invert to 1..5 where 5 = Strong Buy
        yf_score = max(1.0, min(5.0, 6.0 - yf_rec_mean))
        w_yf = 2.0 if (yf_analyst_cnt is not None and yf_analyst_cnt >= 5) else 1.0
        analyst_parts.append((yf_score, w_yf))
        if yf_analyst_cnt is not None and yf_analyst_cnt >= 5 and yf_score < CORE_MIN_WALL_STREET_RATING:
            ws_weak_flag = True
            weak_reasons.append(f"Wall Street Consensus weak ({yf_score:.2f}/5 across {yf_analyst_cnt} analysts)")

    sa_ws = (
        float(quant_rating_result.wall_street_rating)
        if quant_ok and quant_rating_result and quant_rating_result.wall_street_rating is not None
        else None
    )
    if sa_ws is not None and 0 < sa_ws <= 5.0:
        analyst_parts.append((sa_ws, 1.5))
        if sa_ws < CORE_MIN_WALL_STREET_RATING and (yf_analyst_cnt is None or yf_analyst_cnt >= 5):
            if not ws_weak_flag:
                ws_weak_flag = True
                weak_reasons.append(f"SA Wall Street Rating weak ({sa_ws:.2f}/5)")

    sa_analysts = (
        float(quant_rating_result.sa_analyst_rating)
        if quant_ok and quant_rating_result and quant_rating_result.sa_analyst_rating is not None
        else None
    )
    if sa_analysts is not None and 0 < sa_analysts <= 5.0:
        analyst_parts.append((sa_analysts, 1.0))

    analyst_consensus_score: Optional[float] = None
    if analyst_parts:
        tot_w = sum(w for _, w in analyst_parts)
        analyst_consensus_score = round(sum(s * w for s, w in analyst_parts) / tot_w, 2)
        if analyst_consensus_score >= 3.8:
            positive_reasons.append(f"Analyst Consensus Buy ({analyst_consensus_score:.2f}/5)")

    # Pillar 3 (15%): SA Fundamental Factor Health (Growth, Profitability, EPS Revisions)
    factor_health_score: Optional[float] = None
    eps_rev_weak_flag = False
    q_metrics = (
        quant_rating_result.metrics
        if (quant_ok and quant_rating_result and isinstance(quant_rating_result.metrics, dict))
        else {}
    )
    fg = q_metrics.get("factor_grades") if isinstance(q_metrics.get("factor_grades"), dict) else {}
    if fg:
        fg_scores = [
            _GRADE_TO_SCORE[fg[k].upper()]
            for k in ("growth", "profitability", "eps_revisions")
            if isinstance(fg.get(k), str) and fg[k].upper() in _GRADE_TO_SCORE
        ]
        if fg_scores:
            factor_health_score = round(sum(fg_scores) / len(fg_scores), 2)
            if factor_health_score >= 3.8:
                positive_reasons.append(f"Strong Factor Health ({factor_health_score:.2f}/5)")
            elif factor_health_score < 2.2:
                weak_reasons.append(f"Weak Factor Grades ({factor_health_score:.2f}/5)")
        eps_g = (fg.get("eps_revisions") or "").upper()
        if eps_g in ("D", "D-", "F") and quant_score is not None and quant_score < 3.0:
            eps_rev_weak_flag = True
            weak_reasons.append(f"EPS Revisions grade {eps_g} with Quant {quant_score:.2f}")

    # Pillar 4 (20%): Long-Term Trend & Relative Strength vs. SPY & Sector ETF
    below_200 = False
    deep_drawdown = False
    catastrophic_dd = False
    dd_pct: Optional[float] = None
    trend_rs_components: List[float] = []

    if live_price is not None and live_price > 0 and tech_ok and technicals is not None:
        if technicals.sma_200 is not None:
            if live_price < technicals.sma_200:
                below_200 = True
                trend_rs_components.append(2.5)
                weak_reasons.append(f"below 200-Day SMA (${technicals.sma_200:,.2f})")
            else:
                trend_rs_components.append(4.2)
                positive_reasons.append("above 200-Day SMA")
        if technicals.high_52 is not None and technicals.high_52 > 0:
            dd_pct = ((technicals.high_52 - live_price) / technicals.high_52) * 100.0
            if dd_pct >= CORE_CATASTROPHIC_DRAWDOWN_PCT:
                catastrophic_dd = True
                deep_drawdown = True
                weak_reasons.append(f"-{dd_pct:.1f}% off 52W High (${technicals.high_52:,.2f})")
            elif dd_pct >= CORE_REVIEW_DRAWDOWN_PCT:
                deep_drawdown = True
                weak_reasons.append(f"-{dd_pct:.1f}% off 52W High (${technicals.high_52:,.2f})")

    if primary_rs is not None:
        if primary_rs >= 5.0:
            trend_rs_components.append(4.8)
        elif primary_rs >= RS_OUTPERFORM_THRESHOLD_PCT:
            trend_rs_components.append(4.2)
        elif primary_rs <= -8.0:
            trend_rs_components.append(1.4)
        elif primary_rs <= CORE_RS_LAG_TRIGGER_PCT:
            trend_rs_components.append(1.9)
        elif primary_rs <= RS_LAG_THRESHOLD_PCT:
            trend_rs_components.append(2.7)
        else:
            trend_rs_components.append(3.2)

    if rs_sector_20d is not None:
        if rs_sector_20d >= RS_OUTPERFORM_THRESHOLD_PCT:
            trend_rs_components.append(4.4)
            positive_reasons.append(f"Outperforming {sector_etf} ({rs_sector_20d:+.1f}% 20d)")
        elif rs_sector_20d <= RS_LAG_THRESHOLD_PCT:
            trend_rs_components.append(2.0)
            if rs_sector_20d <= CORE_RS_LAG_TRIGGER_PCT:
                weak_reasons.append(f"Lagging {sector_etf} ({rs_sector_20d:+.1f}% 20d)")
        else:
            trend_rs_components.append(3.2)

    if rs_label == "Outperforming" and primary_rs is not None:
        positive_reasons.append(f"Outperforming SPY ({primary_rs:+.1f}% 20d RS)")
    elif rs_label == "Lagging" and primary_rs is not None:
        if primary_rs <= CORE_RS_LAG_TRIGGER_PCT or below_200 or deep_drawdown:
            weak_reasons.append(f"Lagging SPY ({primary_rs:+.1f}% 20d RS)")

    trend_rs_score = (sum(trend_rs_components) / len(trend_rs_components)) if trend_rs_components else None

    # Weighted Composite Score (re-normalized across available pillars)
    weighted_pillars: List[Tuple[float, float]] = []
    if quant_score is not None:
        weighted_pillars.append((quant_score, 0.40))
    if analyst_consensus_score is not None:
        weighted_pillars.append((analyst_consensus_score, 0.25))
    if factor_health_score is not None:
        weighted_pillars.append((factor_health_score, 0.15))
    if trend_rs_score is not None:
        weighted_pillars.append((trend_rs_score, 0.20))

    composite_score: Optional[float] = None
    if weighted_pillars:
        w_sum = sum(w for _, w in weighted_pillars)
        composite_score = round(sum(s * w for s, w in weighted_pillars) / w_sum, 2)

    # 3. Classify Objective Quality Grade (Market- & Sector-Aware)
    low_quant = quant_score is not None and quant_score < CORE_MIN_QUANT_RATING
    has_fundamental_weakness = bool(low_quant or ws_weak_flag or eps_rev_weak_flag)
    # Align Pass 1 severe lag threshold with Core Thesis Review (-5% vs SPY, not outperforming sector)
    lagging_severe = bool(
        primary_rs is not None
        and primary_rs <= CORE_RS_LAG_TRIGGER_PCT
        and rs_sector_label != "Outperforming"
    )
    is_above_ema20_recovering = bool(
        live_price is not None
        and live_price > 0
        and tech_ok
        and technicals is not None
        and not technicals.is_falling_knife
        and technicals.ema_20 is not None
        and live_price > technicals.ema_20
    )
    is_recovering_above_mas = bool(
        is_above_ema20_recovering
        and technicals is not None
        and (technicals.sma_50 is None or live_price >= technicals.sma_50)
    )
    # Strong Recovery: high-quality leader surging out of a deep historical drawdown
    # (e.g., MU -35.7% off old 52W High, but +14.9% vs SPY, +12.1% vs XLK, Quant 4.99, Composite 4.7/5)
    is_strong_recovery = bool(
        is_above_ema20_recovering
        and not has_fundamental_weakness
        and rs_label == "Outperforming"
        and rs_sector_label != "Lagging"
        and (
            (composite_score is not None and composite_score >= 3.6)
            or (quant_score is not None and quant_score > QUANT_BUY_THRESHOLD)
        )
        and (not below_200 or (primary_rs is not None and primary_rs >= 5.0))
    )

    outperforming_market_or_sector = bool(
        rs_label == "Outperforming" or rs_sector_label == "Outperforming"
    )

    if (
        has_fundamental_weakness
        or (composite_score is not None and composite_score < 2.6)
        or (catastrophic_dd and not is_strong_recovery)
        or (
            below_200
            and not is_strong_recovery
            and (lagging_severe or (deep_drawdown and not outperforming_market_or_sector))
        )
        or (deep_drawdown and lagging_severe)
    ):
        quality_grade = QUALITY_WEAK
        quality_badge = "🔴 Weak / Review"
    elif (
        (is_strong_recovery and (deep_drawdown or catastrophic_dd or (dd_pct is not None and dd_pct >= 15.0)))
        or (
            not below_200
            and (deep_drawdown or (dd_pct is not None and dd_pct >= 15.0))
            and is_recovering_above_mas
            and (
                (composite_score is not None and composite_score >= 3.6)
                or (quant_score is not None and quant_score > QUANT_BUY_THRESHOLD and rs_label == "Outperforming")
            )
        )
    ):
        quality_grade = QUALITY_STRONG
        quality_badge = "🟢 Strong (Recovering)"
    elif (
        not below_200
        and not deep_drawdown
        and (
            (composite_score is not None and composite_score >= 3.6)
            or (quant_score is not None and quant_score > QUANT_BUY_THRESHOLD)
            or (rs_label == "Outperforming" and (quant_score is None or quant_score >= CORE_MIN_QUANT_RATING))
        )
    ):
        quality_grade = QUALITY_STRONG
        quality_badge = "🟢 Strong"
    else:
        quality_grade = QUALITY_NEUTRAL
        quality_badge = "🟡 Neutral / Watch"

    # 4. Anti-Echo-Chamber Divergence Detector & Soft Conviction Review Prompt
    divergence_warning: Optional[str] = None
    conviction_review_note: Optional[str] = None
    falling_knife = bool(tech_ok and technicals is not None and technicals.is_falling_knife)
    if conv.is_available and conv.score is not None:
        if conv.score >= 4 and (quality_grade == QUALITY_WEAK or falling_knife):
            details = "; ".join(weak_reasons) if weak_reasons else "active technical breakdown"
            divergence_warning = (
                f"⚡ Conviction vs. Market Divergence: Your conviction is High ({conv.score}/5), "
                f"but objective signals are Weak ({details}). Keep risk guardrails active."
            )
        elif conv.score <= 2 and quality_grade == QUALITY_STRONG and not falling_knife:
            score_txt = f"{composite_score:.1f}/5" if composite_score is not None else "High Quality"
            conviction_review_note = (
                f"💡 Conviction review suggested: You have rated this holding a lower conviction score "
                f"({conv.score}/5), but it is objectively rated High Quality ({score_txt} across Quant, "
                "analyst consensus, fundamentals, and relative strength). Consider updating your score."
            )

    all_reasons = tuple(weak_reasons if weak_reasons else positive_reasons)
    return Pass1QualityResult(
        symbol=sym,
        quality_grade=quality_grade,
        quality_badge=quality_badge,
        rs_20d_pct=rs_20d,
        rs_60d_pct=rs_60d,
        rs_label=rs_label,
        conviction=conv,
        divergence_warning=divergence_warning,
        reasons=all_reasons,
        composite_score=composite_score,
        analyst_consensus_score=analyst_consensus_score,
        factor_health_score=factor_health_score,
        sector_etf=sector_etf,
        rs_sector_20d_pct=rs_sector_20d,
        rs_sector_label=rs_sector_label,
        conviction_review_note=conviction_review_note,
    )


def evaluate_thesis_decision_state(
    thesis_status: Optional[str],
    thesis_guardrail_price: Optional[float],
    thesis_decided_at: Optional[datetime],
    live_price: Optional[float],
    quant_rating_result: Optional[QuantRatingResult] = None,
    has_active_review_trigger: bool = True,
    as_of_utc: Optional[datetime] = None,
    recheck_days: int = THESIS_RECHECK_DAYS,
) -> UserThesisDecision:
    """
    Resolve a user's Core Thesis Review decision ('INTACT' or 'EXIT_PLAN') against live market data.

    Rules:
    - Early Healing: If the stock no longer triggers any objective Thesis Review condition
      and status was 'INTACT', return inactive/non-retriggered so the card smoothly returns
      to Healthy Core Hold / Buy Zone.
    - Guardrail Protection ('INTACT'): Re-triggers Thesis Review immediately if live price
      breaks below `thesis_guardrail_price`, or fresh Quant Rating drops < CORE_MIN_QUANT_RATING.
    - 45-Day Live Re-Evaluation: After `recheck_days`, retests live conditions from scratch —
      only resurfaces Thesis Review if a review condition is STILL active.
    """
    clean_status = (thesis_status or "").strip().upper() or None
    if clean_status not in (THESIS_INTACT, THESIS_HOLD_ONLY, THESIS_EXIT_PLAN):
        return UserThesisDecision(
            status=None,
            guardrail_price=None,
            decided_at=None,
            expires_at=None,
            is_active=False,
            is_retriggered=False,
            retrigger_reason=None,
            recheck_days=recheck_days,
        )

    now = ensure_utc(as_of_utc or datetime.now(timezone.utc))
    decided = ensure_utc(thesis_decided_at) if thesis_decided_at is not None else None
    expires = decided + timedelta(days=recheck_days) if decided is not None else None

    # Early healing: stock fully recovered on its own while thesis was INTACT or HOLD_ONLY
    if clean_status in (THESIS_INTACT, THESIS_HOLD_ONLY) and not has_active_review_trigger:
        return UserThesisDecision(
            status=clean_status,
            guardrail_price=thesis_guardrail_price,
            decided_at=decided,
            expires_at=expires,
            is_active=False,
            is_retriggered=False,
            retrigger_reason=None,
            recheck_days=recheck_days,
        )

    # Active guardrail checks for INTACT and HOLD_ONLY
    if clean_status in (THESIS_INTACT, THESIS_HOLD_ONLY):
        if (
            live_price is not None
            and live_price > 0
            and thesis_guardrail_price is not None
            and thesis_guardrail_price > 0
            and live_price < thesis_guardrail_price
        ):
            return UserThesisDecision(
                status=clean_status,
                guardrail_price=thesis_guardrail_price,
                decided_at=decided,
                expires_at=expires,
                is_active=False,
                is_retriggered=True,
                retrigger_reason=(
                    f"Live price (${live_price:,.2f}) broke your confirmed guardrail floor "
                    f"(${thesis_guardrail_price:,.2f}) — please re-verify your thesis."
                ),
                recheck_days=recheck_days,
            )

        if (
            quant_rating_result is not None
            and quant_rating_result.is_available
            and quant_rating_result.quant_rating is not None
            and quant_rating_result.quant_rating < CORE_MIN_QUANT_RATING
        ):
            return UserThesisDecision(
                status=clean_status,
                guardrail_price=thesis_guardrail_price,
                decided_at=decided,
                expires_at=expires,
                is_active=False,
                is_retriggered=True,
                retrigger_reason=(
                    f"Fresh Quant Rating dropped to {quant_rating_result.quant_rating:.2f} "
                    f"(< {CORE_MIN_QUANT_RATING:.1f}) — please re-verify your thesis."
                ),
                recheck_days=recheck_days,
            )

    # 45-day timer re-evaluation: only resurface if review conditions are still active
    if expires is None or now > expires:
        if clean_status in (THESIS_INTACT, THESIS_HOLD_ONLY) and has_active_review_trigger:
            mode_lbl = "Hold & Watch" if clean_status == THESIS_HOLD_ONLY else "Thesis Intact"
            return UserThesisDecision(
                status=clean_status,
                guardrail_price=thesis_guardrail_price,
                decided_at=decided,
                expires_at=expires,
                is_active=False,
                is_retriggered=True,
                retrigger_reason=(
                    f"Confirmed '{mode_lbl}' {recheck_days}+ days ago and structural review "
                    "conditions are still active — please re-verify."
                ),
                recheck_days=recheck_days,
            )
        # For EXIT_PLAN past expiry, keep active only if review still applies or let user clear manually
        if clean_status == THESIS_EXIT_PLAN and not has_active_review_trigger:
            return UserThesisDecision(
                status=clean_status,
                guardrail_price=thesis_guardrail_price,
                decided_at=decided,
                expires_at=expires,
                is_active=False,
                is_retriggered=False,
                retrigger_reason=None,
                recheck_days=recheck_days,
            )

    return UserThesisDecision(
        status=clean_status,
        guardrail_price=thesis_guardrail_price,
        decided_at=decided,
        expires_at=expires,
        is_active=True,
        is_retriggered=False,
        retrigger_reason=None,
        recheck_days=recheck_days,
    )


def evaluate_pass2_technicals(
    symbol: str,
    live_price: Optional[float],
    technicals: Optional[StockTechnicals],
    bucket: str = BUCKET_CORE,
) -> Pass2TechnicalResult:
    """
    Pass 2 (Zero Cost Basis): Classify Price Action Posture & Explicit Structural Price Zones,
    including present-tense Guardrail Floors (< live_price), Bracketed Recovery Add Zones
    (Pullback Add < live_price + Confirmation Add > live_price), and concrete bounce targets.
    """
    sym = (symbol or "").strip().upper()
    bounce_price, bounce_label = compute_bounce_target(live_price, technicals)

    if live_price is None or live_price <= 0 or technicals is None or not technicals.is_available:
        return Pass2TechnicalResult(
            symbol=sym,
            posture=POSTURE_WEAK,
            posture_badge="ℹ️ Limited Technicals",
            buy_zone_low=None,
            buy_zone_high=None,
            buy_zone_label="Unavailable",
            bounce_target_price=bounce_price,
            bounce_target_label=bounce_label,
            structural_floor=None,
            structural_floor_label="Unavailable",
            trim_zone_start=None,
            trim_zone_label="Unavailable",
            forward_add_note="Add guidance paused until verified live price and daily history are available.",
            confirm_add_price=None,
            confirm_add_label="—",
        )

    confirm_add_price: Optional[float] = None
    confirm_add_label: str = "—"

    if bucket == BUCKET_MOMENTUM:
        buy_low: Optional[float] = None
        buy_high: Optional[float] = None
        buy_label = "Unavailable"
        if (
            technicals.sma_50 is not None
            and technicals.ema_20 is not None
            and technicals.sma_50 < technicals.ema_20
            and technicals.sma_50 <= live_price
        ):
            buy_low = technicals.sma_50
            buy_high = min(technicals.ema_20, live_price)
            buy_label = "50 SMA – 20 EMA"
        elif technicals.ema_20 is not None and technicals.ema_20 <= live_price:
            buy_low = technicals.ema_20 * 0.96
            buy_high = technicals.ema_20
            buy_label = "Near 20-Day EMA"
        elif technicals.sma_50 is not None and technicals.sma_50 <= live_price:
            buy_low = technicals.sma_50 * 0.96
            buy_high = technicals.sma_50
            buy_label = "Near 50-Day SMA"

        floor_candidates: List[Tuple[float, str]] = []
        if technicals.low_10 is not None and technicals.atr_14 is not None and technicals.atr_14 > 0:
            swing_floor = technicals.low_10 - technicals.atr_14
            if 0 < swing_floor < live_price:
                floor_candidates.append((swing_floor, "10-Day Low − 1×ATR"))
        if technicals.sma_50 is not None and technicals.atr_14 is not None and technicals.atr_14 > 0:
            ma_floor = technicals.sma_50 - technicals.atr_14
            if 0 < ma_floor < live_price:
                floor_candidates.append((ma_floor, "50 SMA − 1×ATR"))
        if technicals.sma_100 is not None and (live_price * 0.85) <= technicals.sma_100 < live_price:
            floor_candidates.append((technicals.sma_100, "100-Day SMA Floor"))

        if floor_candidates:
            structural_floor, structural_floor_label = max(floor_candidates, key=lambda x: x[0])
        else:
            fallback_pct = _momentum_atr_floor_pct(live_price, technicals.atr_14, 6.0)
            structural_floor = live_price * (1.0 - fallback_pct / 100.0)
            structural_floor_label = f"-{fallback_pct:.1f}% Present-Tense Floor"

        trim_start = (
            technicals.sma_50 * (1.0 + CORE_TRIM_STRETCH_PCT / 100.0)
            if technicals.sma_50 is not None
            else None
        )
        trim_label = f"+{CORE_TRIM_STRETCH_PCT:.0f}% above 50 SMA" if trim_start is not None else "Unavailable"
    else:
        cz = _compute_core_zones(technicals, live_price=live_price)
        buy_low = cz.buy_zone_low
        buy_high = cz.buy_zone_high
        buy_label = cz.buy_zone_label
        structural_floor = cz.review_floor
        structural_floor_label = cz.review_floor_label
        trim_start = cz.trim_zone_start
        trim_label = cz.trim_zone_label
        confirm_add_price = cz.confirm_add_price
        confirm_add_label = cz.confirm_add_label

    buy_range_str = (
        f"${buy_low:,.2f}–${buy_high:,.2f}"
        if buy_low is not None and buy_high is not None
        else "N/A"
    )
    confirm_str = (
        f"${confirm_add_price:,.2f} ({confirm_add_label})"
        if confirm_add_price is not None
        else None
    )

    is_early_recovery = bool(
        not technicals.is_falling_knife
        and technicals.ema_20 is not None
        and live_price > technicals.ema_20
        and (
            (technicals.sma_50_slope_pct is not None and technicals.sma_50_slope_pct <= 0.0)
            or (
                technicals.sma_50 is not None
                and technicals.sma_100 is not None
                and technicals.sma_100 > technicals.sma_50
            )
            or (
                technicals.high_52 is not None
                and technicals.high_52 > 0
                and ((technicals.high_52 - live_price) / technicals.high_52) * 100.0 >= 15.0
            )
        )
    )

    # Classify Pass 2 Posture
    if technicals.is_falling_knife:
        posture = POSTURE_FALLING_KNIFE
        posture_badge = "🔪 Falling Knife"
        forward_add_note = (
            "Active freefall below 20 EMA & 50 SMA — hands off for now. Wait for price to stabilize "
            "and reclaim the 20-Day EMA before adding."
        )
    elif (
        trim_start is not None
        and live_price > trim_start
        and technicals.rsi_14 is not None
        and technicals.rsi_14 > CORE_TRIM_RSI_THRESHOLD
    ):
        posture = POSTURE_EXTENDED
        posture_badge = "🟡 Extended / Trim Zone"
        forward_add_note = (
            f"Extended — do not chase here. Wait for a pullback into the Buy Zone ({buy_range_str})."
        )
    elif is_early_recovery:
        posture = POSTURE_RECOVERY
        posture_badge = "🔄 Early Recovery"
        if confirm_str and buy_low is not None and buy_high is not None:
            forward_add_note = (
                f"Bracketed Recovery Add — ⬇️ Pullback Add: {buy_range_str} ({buy_label}) if it retests support; "
                f"⬆️ Confirmation Add: above {confirm_str} if recovery momentum continues without pulling back."
            )
        elif confirm_str:
            forward_add_note = (
                f"Early recovery underway — watch for ⬆️ Confirmation Add above {confirm_str}."
            )
        else:
            forward_add_note = f"Early recovery underway — Pullback Add zone near {buy_range_str}."
    elif (
        buy_low is not None
        and buy_high is not None
        and buy_low <= live_price <= buy_high
        and (bucket == BUCKET_CORE or technicals.sma_50_slope_pct is None or technicals.sma_50_slope_pct >= 0)
    ):
        posture = POSTURE_BUY_ZONE
        posture_badge = "🟢 Pullback Buy Zone"
        forward_add_note = (
            f"Inside Buy Zone ({buy_range_str}). If adding capital, split into 2 tranches: "
            f"50% near current level and 50% near ${buy_low:,.2f}."
        )
    elif technicals.sma_50 is not None and live_price < technicals.sma_50:
        posture = POSTURE_WEAK
        posture_badge = "📉 Below 50-Day SMA"
        if confirm_str:
            forward_add_note = (
                f"Below 50-Day SMA (${technicals.sma_50:,.2f}) — wait for stabilization near {buy_range_str} "
                f"or ⬆️ Confirmation Add above {confirm_str}."
            )
        else:
            forward_add_note = (
                f"Below 50-Day SMA (${technicals.sma_50:,.2f}) — wait for price to stabilize or reclaim 50 SMA before adding."
            )
    else:
        posture = POSTURE_UPTREND
        posture_badge = "📈 Uptrend Hold"
        if buy_high is not None and live_price > buy_high:
            pct_above = ((live_price - buy_high) / buy_high) * 100.0
            forward_add_note = (
                f"Trading +{pct_above:.1f}% above Buy Zone ({buy_range_str}). "
                f"Wait for a pullback — set a Fidelity Price Alert at ${buy_high:,.2f} for Tranche 1."
            )
        else:
            forward_add_note = "Trend healthy — monitor moving averages for next pullback entry."

    return Pass2TechnicalResult(
        symbol=sym,
        posture=posture,
        posture_badge=posture_badge,
        buy_zone_low=buy_low,
        buy_zone_high=buy_high,
        buy_zone_label=buy_label,
        bounce_target_price=bounce_price,
        bounce_target_label=bounce_label,
        structural_floor=structural_floor,
        structural_floor_label=structural_floor_label,
        trim_zone_start=trim_start,
        trim_zone_label=trim_label,
        forward_add_note=forward_add_note,
        confirm_add_price=confirm_add_price,
        confirm_add_label=confirm_add_label,
    )


# ---------------------------------------------------------------------------
# Pure Core Zone & Action Plan Evaluator
# ---------------------------------------------------------------------------

def _compute_core_zones(
    tech: StockTechnicals,
    live_price: Optional[float] = None,
) -> PriceZones:
    """
    Compute present-tense Guardrail Floor, Pullback Buy Zone, Bracketed Recovery Confirmation
    Add level, and optional Overextended Trim Zone for a Core stock.

    Hard Invariant: Whenever `live_price > 0`, `review_floor` is ALWAYS strictly below
    `live_price` and `buy_zone_low` is NEVER above `live_price`.
    """
    ref_price = live_price if (live_price is not None and live_price > 0) else None

    # 1. Present-Tense Review / Guardrail Floor (ALWAYS strictly below live_price when known)
    review_floor: Optional[float] = None
    review_floor_label = "Unavailable"

    if ref_price is not None:
        max_safe_floor = ref_price * 0.985  # Must be at least 1.5% below current price

        # Primary: 200-Day SMA when strictly below price and within 25%
        if (
            tech.sma_200 is not None
            and 0 < tech.sma_200 < max_safe_floor
            and ((ref_price - tech.sma_200) / ref_price) <= 0.25
        ):
            review_floor = tech.sma_200
            review_floor_label = "200-Day SMA"
        else:
            candidates: List[Tuple[float, str]] = []
            if tech.sma_50 is not None and tech.atr_14 is not None and tech.atr_14 > 0:
                val = tech.sma_50 - tech.atr_14
                if 0 < val < max_safe_floor:
                    candidates.append((val, "50 SMA − 1×ATR"))
            if tech.ema_20 is not None and tech.atr_14 is not None and tech.atr_14 > 0:
                val = tech.ema_20 - tech.atr_14
                if 0 < val < max_safe_floor:
                    candidates.append((val, "20 EMA − 1×ATR"))
            if tech.low_10 is not None:
                val = (
                    tech.low_10 - 0.5 * tech.atr_14
                    if (tech.atr_14 is not None and tech.atr_14 > 0)
                    else tech.low_10
                )
                if 0 < val < max_safe_floor:
                    lbl = "10-Day Low − 0.5×ATR" if (tech.atr_14 is not None and tech.atr_14 > 0) else "10-Day Swing Low"
                    candidates.append((val, lbl))
            if tech.sma_200 is not None and 0 < tech.sma_200 < max_safe_floor:
                candidates.append((tech.sma_200, "200-Day SMA"))

            if candidates:
                # Prefer nearest meaningful structural support within 25% below live price
                near_candidates = [c for c in candidates if ((ref_price - c[0]) / ref_price) <= 0.25]
                chosen = max(near_candidates or candidates, key=lambda x: x[0])
                review_floor, review_floor_label = chosen
            else:
                atr_drop = (2.0 * tech.atr_14) if (tech.atr_14 is not None and tech.atr_14 > 0) else 0.0
                pct_drop = ref_price * 0.10
                drop = min(max(atr_drop, pct_drop), ref_price * 0.20)
                review_floor = ref_price - drop
                review_floor_label = f"-{(drop / ref_price) * 100.0:.1f}% Present-Tense Guardrail"
    else:
        floor_200 = tech.sma_200
        floor_drawdown = (
            tech.high_52 * (1.0 - CORE_REVIEW_DRAWDOWN_PCT / 100.0)
            if tech.high_52 is not None
            else None
        )
        if floor_200 is not None and floor_drawdown is not None:
            if floor_200 >= floor_drawdown:
                review_floor, review_floor_label = floor_200, "200-Day SMA"
            else:
                review_floor, review_floor_label = floor_drawdown, "-20% off 52W High"
        elif floor_200 is not None:
            review_floor, review_floor_label = floor_200, "200-Day SMA"
        elif floor_drawdown is not None:
            review_floor, review_floor_label = floor_drawdown, "-20% off 52W High"

    # 2. Buy Zone (Pullback Add <= live_price) & Optional Bracketed Confirmation Add (> live_price)
    buy_low: Optional[float] = None
    buy_high: Optional[float] = None
    buy_label = "Unavailable"
    confirm_add_price: Optional[float] = None
    confirm_add_label = "—"

    is_recovery_mode = bool(
        ref_price is not None
        and not tech.is_falling_knife
        and tech.ema_20 is not None
        and ref_price > tech.ema_20
        and (
            (tech.sma_50_slope_pct is not None and tech.sma_50_slope_pct <= 0.0)
            or (tech.sma_50 is not None and tech.sma_100 is not None and tech.sma_100 > tech.sma_50)
            or (
                tech.high_52 is not None
                and tech.high_52 > 0
                and ((tech.high_52 - ref_price) / tech.high_52) * 100.0 >= 15.0
            )
        )
    )

    if is_recovery_mode and ref_price is not None:
        # Pullback Add (strictly <= ref_price, width capped at CORE_BUY_ZONE_MAX_WIDTH_PCT)
        if tech.ema_20 is not None and tech.sma_50 is not None and tech.ema_20 < ref_price and tech.sma_50 <= ref_price:
            buy_high = max(tech.ema_20, tech.sma_50)
            raw_low = min(tech.ema_20, tech.sma_50)
            buy_low = max(raw_low, buy_high * (1.0 - CORE_BUY_ZONE_MAX_WIDTH_PCT / 100.0))
            buy_label = "20 EMA – 50 SMA Pullback"
        elif tech.ema_20 is not None and tech.ema_20 < ref_price:
            low_cand = (
                tech.low_10
                if (tech.low_10 is not None and 0 < tech.low_10 < tech.ema_20)
                else tech.ema_20 * 0.96
            )
            buy_high = tech.ema_20
            buy_low = max(
                min(low_cand, tech.ema_20 * 0.97),
                buy_high * (1.0 - CORE_BUY_ZONE_MAX_WIDTH_PCT / 100.0),
            )
            buy_label = "Near 20-Day EMA Pullback"
        else:
            buy_low = ref_price * 0.92
            buy_high = ref_price * 0.97
            buy_label = "-8% to -3% Pullback"

        # Confirmation Add (strictly > ref_price)
        min_conf = ref_price * 1.015
        max_conf = ref_price * 1.18
        conf_candidates: List[Tuple[float, str]] = []
        if tech.sma_50 is not None and min_conf <= tech.sma_50 * 1.01 <= max_conf:
            conf_candidates.append((tech.sma_50 * 1.01, "Reclaim 50-Day SMA + 1%"))
        if tech.sma_100 is not None and min_conf <= tech.sma_100 * 1.01 <= max_conf:
            conf_candidates.append((tech.sma_100 * 1.01, "Clear 100-Day SMA + 1%"))
        if tech.high_20 is not None and min_conf <= tech.high_20 * 1.01 <= max_conf:
            conf_candidates.append((tech.high_20 * 1.01, "20-Day Recovery High + 1%"))

        if conf_candidates:
            confirm_add_price, confirm_add_label = min(conf_candidates, key=lambda x: x[0])
        elif tech.atr_14 is not None and tech.atr_14 > 0:
            confirm_add_price = ref_price + tech.atr_14
            confirm_add_label = "Breakout Continuation (+1×ATR)"
        else:
            confirm_add_price = ref_price * 1.03
            confirm_add_label = "Recovery Continuation (+3%)"
    else:
        # Classic uptrend or below-MA Buy Zone (never placed above ref_price; width tightly capped)
        if (
            tech.sma_50 is not None
            and tech.sma_100 is not None
            and tech.sma_100 < tech.sma_50
            and (ref_price is None or tech.sma_100 <= ref_price)
        ):
            buy_high = tech.sma_50 if (ref_price is None or tech.sma_50 <= ref_price * 1.05) else ref_price
            min_low_cap = buy_high * (1.0 - CORE_BUY_ZONE_MAX_WIDTH_PCT / 100.0)
            if tech.sma_100 < min_low_cap:
                buy_low = min_low_cap
                buy_label = f"-{CORE_BUY_ZONE_MAX_WIDTH_PCT:.0f}% to 50 SMA (Capped)"
            else:
                buy_low = tech.sma_100
                buy_label = "100 SMA – 50 SMA"
        elif tech.sma_50 is not None and (ref_price is None or tech.sma_50 <= ref_price * 1.02):
            buy_low = tech.sma_50 * 0.95
            buy_high = tech.sma_50
            buy_label = "-5% to 50 SMA"
        elif ref_price is not None:
            # Stock is below 50 SMA — hug structural support tightly (max +6% above floor)
            # and expose reclaiming 50 SMA / 20 EMA as Confirmation / Breakout Entry!
            if review_floor is not None and review_floor < ref_price:
                buy_low = review_floor
                upper_cap = min(
                    ref_price * 0.97,
                    review_floor * (1.0 + CORE_SUPPORT_ZONE_BAND_PCT / 100.0),
                )
                buy_high = max(review_floor * 1.01, upper_cap)
                if buy_high >= ref_price:
                    buy_high = max(review_floor, ref_price * 0.995)
                buy_label = f"Support near {review_floor_label}"
            else:
                buy_low = ref_price * 0.92
                buy_high = ref_price * 0.97
                buy_label = "-8% to -3% Support"

            if not tech.is_falling_knife:
                if tech.sma_50 is not None and tech.sma_50 > ref_price * 1.01:
                    confirm_add_price = tech.sma_50 * 1.01
                    confirm_add_label = "Reclaim 50-Day SMA + 1%"
                elif tech.ema_20 is not None and tech.ema_20 > ref_price * 1.01:
                    confirm_add_price = tech.ema_20 * 1.01
                    confirm_add_label = "Reclaim 20-Day EMA + 1%"
        elif tech.high_52 is not None:
            buy_low = tech.high_52 * CORE_DIP_LOWER_MULT
            buy_high = tech.high_52 * CORE_DIP_UPPER_MULT
            buy_label = "-15% to -10% off 52W High"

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
        confirm_add_price=confirm_add_price,
        confirm_add_label=confirm_add_label,
    )


def compute_atr_adjusted_window(
    live_price: Optional[float],
    atr_14: Optional[float],
    base_pct: float,
    atr_multiplier: float = PROXIMITY_ATR_MULTIPLIER,
    max_pct: float = NEAR_BUY_ZONE_MAX_PCT,
) -> Tuple[float, bool]:
    """
    Return `(effective_pct, atr_expanded)` using `max(base_pct, atr_multiplier * ATR / live_price)`
    capped at `max_pct` so high-volatility stocks get a wider proximity window while calm stocks
    keep the fixed baseline percentage.
    """
    eff_base = float(base_pct)
    if live_price is not None and live_price > 0 and atr_14 is not None and atr_14 > 0:
        atr_pct = (float(atr_multiplier) * float(atr_14) / float(live_price)) * 100.0
        if atr_pct > eff_base:
            return (round(min(float(max_pct), atr_pct), 2), True)
    return (round(eff_base, 2), False)


def evaluate_guardrail_alert_proximity(
    live_price: Optional[float],
    floor_price: Optional[float],
    atr_14: Optional[float] = None,
    is_locked_thesis: bool = False,
    base_pct: float = CORE_ALERT_PROXIMITY_PCT,
    atr_multiplier: float = PROXIMITY_ATR_MULTIPLIER,
) -> GuardrailAlertProximity:
    """
    Determine whether a Core holding's Guardrail Floor warrants an active Fidelity Price Alert
    (`cushion <= max(base_pct, 1.5x ATR)` or an explicitly locked Thesis Review guardrail) vs.
    a passive awareness level only.
    """
    eff_thresh, atr_exp = compute_atr_adjusted_window(
        live_price=live_price,
        atr_14=atr_14,
        base_pct=base_pct,
        atr_multiplier=atr_multiplier,
        max_pct=CORE_ALERT_PROXIMITY_MAX_PCT,
    )
    if live_price is None or live_price <= 0 or floor_price is None or floor_price <= 0:
        return GuardrailAlertProximity(
            alert_needed=False,
            cushion_pct=None,
            effective_threshold_pct=eff_thresh,
            atr_expanded=atr_exp,
            is_locked_thesis=is_locked_thesis,
            reason="Floor level unavailable",
        )

    cushion_pct = ((float(live_price) - float(floor_price)) / float(live_price)) * 100.0
    win_tag = f"{eff_thresh:.1f}%{' (1.5×ATR)' if atr_exp else ''}"

    if is_locked_thesis:
        return GuardrailAlertProximity(
            alert_needed=True,
            cushion_pct=round(cushion_pct, 2),
            effective_threshold_pct=eff_thresh,
            atr_expanded=atr_exp,
            is_locked_thesis=True,
            reason=f"Locked thesis guardrail ({cushion_pct:.1f}% below live)",
        )

    if cushion_pct <= eff_thresh:
        return GuardrailAlertProximity(
            alert_needed=True,
            cushion_pct=round(cushion_pct, 2),
            effective_threshold_pct=eff_thresh,
            atr_expanded=atr_exp,
            is_locked_thesis=False,
            reason=f"Near floor ({cushion_pct:.1f}% below live · inside {win_tag} alert window)",
        )

    return GuardrailAlertProximity(
        alert_needed=False,
        cushion_pct=round(cushion_pct, 2),
        effective_threshold_pct=eff_thresh,
        atr_expanded=atr_exp,
        is_locked_thesis=False,
        reason=f"{cushion_pct:.1f}% cushion — awareness level only (alerts inside {win_tag})",
    )


def check_manual_target_proximity(
    custom_buy_target: Optional[float],
    custom_breakout_target: Optional[float],
    pass2: Optional[Pass2TechnicalResult],
    proximity_pct: float = MANUAL_TARGET_PROXIMITY_PCT,
) -> ManualTargetProximityResult:
    """
    Check if manually entered Watchlist targets are close to (within `proximity_pct`,
    default 2.0%) or inside TPE's dynamically calculated technical zones.
    Used both for helpful Watchlist card banners and to prevent duplicate Deploy Capital
    cards for tickers held in both Portfolio and Watchlist.
    """
    notices: List[str] = []
    buy_overlaps = False
    brk_overlaps = False

    if (
        custom_buy_target is not None
        and custom_buy_target > 0
        and pass2 is not None
        and pass2.buy_zone_low is not None
        and pass2.buy_zone_high is not None
        and pass2.buy_zone_low > 0
        and pass2.buy_zone_high > 0
    ):
        lo, hi = pass2.buy_zone_low, pass2.buy_zone_high
        if lo <= custom_buy_target <= hi:
            buy_overlaps = True
            notices.append(
                f"Manual Pullback Target (${custom_buy_target:,.2f}) falls inside TPE's automatic "
                f"Buy Zone (${lo:,.2f}–${hi:,.2f}) — consider resetting to Auto to track dynamically."
            )
        else:
            dist_lo = abs(custom_buy_target - lo) / lo * 100.0
            dist_hi = abs(custom_buy_target - hi) / hi * 100.0
            min_dist = min(dist_lo, dist_hi)
            if min_dist <= proximity_pct:
                buy_overlaps = True
                notices.append(
                    f"Manual Pullback Target (${custom_buy_target:,.2f}) is within {min_dist:.1f}% of TPE's "
                    f"automatic Buy Zone (${lo:,.2f}–${hi:,.2f}) — consider resetting to Auto."
                )

    if (
        custom_breakout_target is not None
        and custom_breakout_target > 0
        and pass2 is not None
        and pass2.confirm_add_price is not None
        and pass2.confirm_add_price > 0
    ):
        auto_c = pass2.confirm_add_price
        diff_pct = abs(custom_breakout_target - auto_c) / auto_c * 100.0
        if diff_pct <= proximity_pct:
            brk_overlaps = True
            notices.append(
                f"Manual Breakout Target (${custom_breakout_target:,.2f}) is within {diff_pct:.1f}% of TPE's "
                f"automatic Confirmation Entry (${auto_c:,.2f}, {pass2.confirm_add_label}) — consider resetting to Auto."
            )

    return ManualTargetProximityResult(
        has_notice=bool(notices),
        buy_overlaps_auto=buy_overlaps,
        breakout_overlaps_auto=brk_overlaps,
        notices=tuple(notices),
    )


def evaluate_buy_opportunity(
    symbol: str,
    source: str,
    live_price: Optional[float],
    technicals: Optional[StockTechnicals],
    pass1: Optional[Pass1QualityResult],
    pass2: Optional[Pass2TechnicalResult],
    quant_rating_result: Optional[QuantRatingResult] = None,
    capped_upside_pct: Optional[float] = None,
    custom_buy_target: Optional[float] = None,
    near_zone_pct: float = NEAR_BUY_ZONE_DEFAULT_PCT,
    thesis_rule_name: Optional[str] = None,
    bucket: Optional[str] = None,
    risk_tier: Optional[int] = None,
    exclude_tier1: bool = True,
    custom_breakout_target: Optional[float] = None,
    manual_targets_only: bool = False,
) -> BuyOpportunityEvaluation:
    """
    Pure Quality + Price/Entry buy-opportunity evaluator for Deploy Capital (Holdings + Watchlist).
    Tracks BOTH Pullback / Support entries AND Confirmation / Breakout entries (with a tight
    max(5%, 1xATR) breakout chase cap) and separates eligible stocks into:
      - `IN_BUY_ZONE`: inside Pullback Buy Zone / <= custom_buy_target OR freshly broke above
                       Confirmation/Breakout Entry within the chase cap
      - `NEAR_BUY_ZONE`: within `max(near_zone_pct, 1.5x ATR)` of either Pullback or Breakout target
      - `EXTENDED`: valid candidate waiting for a pullback or breakout
      - `EXCLUDED`: blocked (Falling Knife, Hold & Watch, Exit Plan, Do Not Trade, Tier 1, or missing price)
    """
    sym = (symbol or "").strip().upper()
    atr_14 = technicals.atr_14 if (technicals is not None and technicals.is_available) else None
    eff_near_pct, atr_exp = compute_atr_adjusted_window(
        live_price=live_price,
        atr_14=atr_14,
        base_pct=near_zone_pct,
        atr_multiplier=PROXIMITY_ATR_MULTIPLIER,
        max_pct=NEAR_BUY_ZONE_MAX_PCT,
    )
    atr_1x_pct = (
        (atr_14 / live_price) * 100.0
        if (atr_14 is not None and atr_14 > 0 and live_price is not None and live_price > 0)
        else 0.0
    )
    chase_window_pct = round(min(BREAKOUT_CHASE_MAX_PCT, max(BREAKOUT_CHASE_BASE_PCT, atr_1x_pct)), 1)

    eff_custom_buy = (
        float(custom_buy_target)
        if (custom_buy_target is not None and float(custom_buy_target) > 0)
        else None
    )
    eff_custom_breakout = (
        float(custom_breakout_target)
        if (custom_breakout_target is not None and float(custom_breakout_target) > 0)
        else None
    )

    buy_low = pass2.buy_zone_low if (pass2 is not None and not manual_targets_only) else None
    buy_high = pass2.buy_zone_high if (pass2 is not None and not manual_targets_only) else None
    buy_label = (
        "Custom Pullback Target"
        if eff_custom_buy is not None
        else (pass2.buy_zone_label if pass2 is not None else "Unavailable")
    )
    auto_confirm_price = (
        pass2.confirm_add_price
        if (pass2 is not None and not manual_targets_only and pass2.confirm_add_price is not None)
        else None
    )
    auto_confirm_label = (
        pass2.confirm_add_label
        if (pass2 is not None and auto_confirm_price is not None)
        else "—"
    )
    active_breakout_price = eff_custom_breakout if eff_custom_breakout is not None else auto_confirm_price
    active_breakout_label = (
        "Custom Breakout Target" if eff_custom_breakout is not None else auto_confirm_label
    )

    floor = pass2.structural_floor if pass2 is not None else None
    floor_label = pass2.structural_floor_label if pass2 is not None else "Unavailable"

    def _excluded(reason: str) -> BuyOpportunityEvaluation:
        return BuyOpportunityEvaluation(
            symbol=sym,
            source=source,
            group=OPP_GROUP_EXCLUDED,
            exclude_reason=reason,
            total_score=0.0,
            quality_score=0.0,
            price_score=0.0,
            live_price=live_price,
            buy_zone_low=buy_low,
            buy_zone_high=buy_high,
            buy_zone_label=buy_label,
            custom_buy_target=eff_custom_buy,
            structural_floor=floor,
            structural_floor_label=floor_label,
            distance_to_zone_pct=None,
            effective_near_window_pct=eff_near_pct,
            atr_expanded=atr_exp,
            alert_price=eff_custom_buy or buy_high or active_breakout_price,
            capped_upside_pct=capped_upside_pct,
            summary_note=reason,
            score_reasons=(reason,),
            entry_type=ENTRY_TYPE_PULLBACK,
            confirm_entry_price=active_breakout_price,
            confirm_entry_label=active_breakout_label,
            custom_breakout_target=eff_custom_breakout,
            is_custom_target=bool(eff_custom_buy or eff_custom_breakout),
            breakout_chase_window_pct=chase_window_pct,
        )

    # 1. Hard eligibility guardrails
    if live_price is None or live_price <= 0:
        return _excluded("Live price unavailable (fail-closed)")
    if bucket == BUCKET_DO_NOT_TRADE and not manual_targets_only:
        return _excluded("Assigned to Do Not Trade bucket")
    if thesis_rule_name == "CORE_THESIS_HOLD_ONLY" and not manual_targets_only:
        return _excluded("Hold & Watch active (new capital paused)")
    if thesis_rule_name == "CORE_THESIS_EXIT_PLAN" and not manual_targets_only:
        return _excluded("Weakened thesis (Exit / Trim Plan active)")
    if exclude_tier1 and risk_tier == 1:
        return _excluded("Tier 1 Tax Trap excluded (MLP / K-1 / PFIC)")
    if technicals is not None and technicals.is_available and technicals.is_falling_knife:
        return _excluded("Falling Knife active — wait for 20-Day EMA stabilization")
    if manual_targets_only and eff_custom_buy is None and eff_custom_breakout is None:
        return _excluded("No manual Watchlist target set")
    if (
        (buy_low is None or buy_high is None)
        and eff_custom_buy is None
        and active_breakout_price is None
    ):
        return _excluded("Insufficient history to compute an entry zone")

    # 2. Classify Entry Group (IN_BUY_ZONE vs NEAR_BUY_ZONE vs EXTENDED) & Entry Type (PULLBACK vs BREAKOUT)
    use_auto_pullback = (not manual_targets_only) and (eff_custom_buy is None)
    group = OPP_GROUP_EXTENDED
    entry_type = ENTRY_TYPE_PULLBACK
    dist_pct: Optional[float] = None
    alert_price: Optional[float] = eff_custom_buy or buy_high or active_breakout_price
    is_custom_active = False

    hit_custom_dip = bool(
        eff_custom_buy is not None
        and live_price <= eff_custom_buy
        and (floor is None or live_price >= floor or manual_targets_only)
    )
    in_tech_zone = bool(
        use_auto_pullback
        and buy_low is not None
        and buy_high is not None
        and buy_low <= live_price <= buy_high
    )
    breakout_above_pct: Optional[float] = (
        ((live_price - active_breakout_price) / active_breakout_price) * 100.0
        if (active_breakout_price is not None and active_breakout_price > 0)
        else None
    )
    hit_breakout = bool(
        breakout_above_pct is not None and 0.0 <= breakout_above_pct <= chase_window_pct
    )

    if in_tech_zone or hit_custom_dip:
        group = OPP_GROUP_IN_ZONE
        entry_type = ENTRY_TYPE_PULLBACK
        dist_pct = 0.0
        is_custom_active = hit_custom_dip
        alert_price = eff_custom_buy if hit_custom_dip else buy_high
    elif hit_breakout and active_breakout_price is not None and breakout_above_pct is not None:
        group = OPP_GROUP_IN_ZONE
        entry_type = ENTRY_TYPE_BREAKOUT
        dist_pct = round(breakout_above_pct, 2)
        is_custom_active = eff_custom_breakout is not None
        alert_price = active_breakout_price
    else:
        # Compare proximity to Pullback target (from above) vs Breakout target (from below)
        # Candidate tuple: (abs_dist_pct, signed_dist_pct, trigger_price, entry_type_str, is_custom)
        near_candidates: List[Tuple[float, float, float, str, bool]] = []
        ext_candidates: List[Tuple[float, float, float, str, bool]] = []

        # 2a. Pullback from above
        if eff_custom_buy is not None and live_price > eff_custom_buy:
            d_dip = ((live_price - eff_custom_buy) / eff_custom_buy) * 100.0
            cand = (d_dip, d_dip, eff_custom_buy, ENTRY_TYPE_PULLBACK, True)
            if d_dip <= eff_near_pct:
                near_candidates.append(cand)
            else:
                ext_candidates.append(cand)
        elif use_auto_pullback and buy_high is not None and buy_high > 0 and live_price > buy_high:
            d_dip = ((live_price - buy_high) / buy_high) * 100.0
            cand = (d_dip, d_dip, buy_high, ENTRY_TYPE_PULLBACK, False)
            if d_dip <= eff_near_pct:
                near_candidates.append(cand)
            else:
                ext_candidates.append(cand)
        elif use_auto_pullback and buy_low is not None and buy_low > 0 and live_price < buy_low:
            d_below = ((live_price - buy_low) / buy_low) * 100.0  # negative
            above_floor = floor is None or live_price >= floor
            if above_floor and abs(d_below) <= eff_near_pct:
                near_candidates.append((abs(d_below), d_below, buy_low, ENTRY_TYPE_PULLBACK, False))
            else:
                ext_candidates.append((abs(d_below), d_below, buy_low, ENTRY_TYPE_PULLBACK, False))

        # 2b. Breakout from below (approaching Confirmation / Breakout trigger)
        if active_breakout_price is not None and active_breakout_price > 0:
            if live_price < active_breakout_price:
                d_brk = ((active_breakout_price - live_price) / live_price) * 100.0
                cand_b = (d_brk, -d_brk, active_breakout_price, ENTRY_TYPE_BREAKOUT, eff_custom_breakout is not None)
                if d_brk <= eff_near_pct:
                    near_candidates.append(cand_b)
                else:
                    ext_candidates.append(cand_b)
            elif breakout_above_pct is not None and breakout_above_pct > chase_window_pct:
                # Ran past the breakout chase cap -> Extended
                ext_candidates.append(
                    (
                        breakout_above_pct,
                        breakout_above_pct,
                        active_breakout_price,
                        ENTRY_TYPE_BREAKOUT,
                        eff_custom_breakout is not None,
                    )
                )

        if near_candidates:
            _, best_signed, best_trig, best_etype, best_cust = min(near_candidates, key=lambda x: x[0])
            group = OPP_GROUP_NEAR_ZONE
            entry_type = best_etype
            dist_pct = round(best_signed, 2)
            alert_price = best_trig
            is_custom_active = best_cust
        elif ext_candidates:
            _, best_signed, best_trig, best_etype, best_cust = min(ext_candidates, key=lambda x: x[0])
            group = OPP_GROUP_EXTENDED
            entry_type = best_etype
            dist_pct = round(best_signed, 2)
            alert_price = best_trig
            is_custom_active = best_cust

    # 3. Quality Score (0–60 pts)
    reasons: List[str] = []
    base_q: Optional[float] = None
    if pass1 is not None and pass1.composite_score is not None:
        base_q = float(pass1.composite_score)
    elif quant_rating_result is not None and quant_rating_result.is_available and quant_rating_result.quant_rating is not None:
        base_q = float(quant_rating_result.quant_rating)

    if base_q is not None:
        comp_pts = max(0.0, min(38.0, ((base_q - 1.0) / 4.0) * 38.0))
        reasons.append(f"Quality {base_q:.2f}/5")
    else:
        comp_pts = 19.0
        reasons.append("Quality: Neutral (no rating)")

    rs_pts = 6.0
    if pass1 is not None:
        if pass1.rs_label == "Outperforming":
            rs_pts = 12.0 if pass1.rs_sector_label == "Outperforming" else 10.5
            reasons.append("Outperforming SPY")
        elif pass1.rs_label == "Lagging":
            rs_pts = 4.0 if pass1.rs_sector_label == "Outperforming" else 2.0
            reasons.append("Lagging SPY")
        else:
            rs_pts = 7.5 if pass1.rs_sector_label == "Outperforming" else 6.5

    conv_pts = 5.0
    if pass1 is not None and pass1.conviction is not None and pass1.conviction.is_available and pass1.conviction.score is not None:
        conv_pts = float(pass1.conviction.score) * 2.0
        reasons.append(f"Conv {pass1.conviction.score}/5")

    quality_score = round(max(0.0, min(60.0, comp_pts + rs_pts + conv_pts)), 1)

    # 4. Price / Entry Score (0–40 pts)
    if group == OPP_GROUP_IN_ZONE:
        if entry_type == ENTRY_TYPE_BREAKOUT:
            # Fresh breakout right above trigger = 22 pts; near edge of chase cap = 16 pts
            chase_ratio = max(0.0, min(1.0, (dist_pct or 0.0) / max(chase_window_pct, 1.0)))
            zone_pts = 22.0 - (chase_ratio * 6.0)
            reasons.append(f"Breakout Confirmed (+{dist_pct or 0.0:.1f}%)")
        elif buy_low is not None and buy_high is not None and buy_high > buy_low and in_tech_zone:
            depth = max(0.0, min(1.0, (buy_high - live_price) / (buy_high - buy_low)))
            zone_pts = 16.0 + (depth * 6.0)
            reasons.append("In Buy Zone")
        else:
            zone_pts = 19.0
            reasons.append("Custom Dip Target Hit" if hit_custom_dip else "In Buy Zone")
    elif group == OPP_GROUP_NEAR_ZONE:
        if entry_type == ENTRY_TYPE_BREAKOUT:
            d_pos = abs(dist_pct or 0.0)
            ratio = max(0.0, min(1.0, 1.0 - (d_pos / max(eff_near_pct, 0.5))))
            zone_pts = 6.0 + (ratio * 8.0)
            reasons.append(f"-{d_pos:.1f}% to Breakout")
        elif dist_pct is not None and dist_pct < 0:
            zone_pts = 15.0
            reasons.append(f"{abs(dist_pct):.1f}% below zone (above floor)")
        else:
            d_pos = max(0.0, dist_pct or 0.0)
            ratio = max(0.0, min(1.0, 1.0 - (d_pos / max(eff_near_pct, 0.5))))
            zone_pts = 6.0 + (ratio * 8.0)
            reasons.append(f"+{d_pos:.1f}% to Buy Zone")
    else:
        d_pos = abs(dist_pct or 0.0)
        zone_pts = max(0.0, 5.0 - (d_pos * 0.25))

    if capped_upside_pct is not None:
        clamped_up = max(-15.0, min(45.0, float(capped_upside_pct)))
        upside_pts = ((clamped_up + 15.0) / 60.0) * 12.0
        reasons.append(f"Target {capped_upside_pct:+.1f}%")
    else:
        upside_pts = 5.0

    posture = pass2.posture if pass2 is not None else None
    posture_pts = {
        POSTURE_BUY_ZONE: 6.0,
        POSTURE_RECOVERY: 5.0,
        POSTURE_UPTREND: 4.0,
        POSTURE_WEAK: 1.0,
        POSTURE_EXTENDED: 0.0,
    }.get(posture or "", 2.5)
    if group == OPP_GROUP_IN_ZONE and entry_type == ENTRY_TYPE_BREAKOUT:
        posture_pts = max(posture_pts, 5.0)

    price_score = round(max(0.0, min(40.0, zone_pts + upside_pts + posture_pts)), 1)
    total_score = round(min(100.0, quality_score + price_score), 1)

    # 5. Concise actionable note
    win_lbl = f"{eff_near_pct:.1f}%{' (1.5×ATR)' if atr_exp else ''}"
    if group == OPP_GROUP_IN_ZONE:
        if entry_type == ENTRY_TYPE_BREAKOUT and active_breakout_price is not None:
            summary_note = (
                f"⬆️ Breakout Confirmed (+{dist_pct or 0.0:.1f}% above ${active_breakout_price:,.2f}, "
                f"{active_breakout_label}; chase cap +{chase_window_pct:.1f}%) — ready for Tranche 1."
            )
        elif hit_custom_dip and eff_custom_buy is not None:
            summary_note = f"At or below your Custom Pullback Target (${eff_custom_buy:,.2f}) — ready to scale in."
        elif buy_low is not None and buy_high is not None:
            summary_note = (
                f"Inside Buy Zone (${buy_low:,.2f}–${buy_high:,.2f}, {buy_label}) — "
                f"scale in 2 tranches (50% now, 50% near ${buy_low:,.2f})."
            )
        else:
            summary_note = "Inside Buy Zone — ready for Tranche 1 entry."
    elif group == OPP_GROUP_NEAR_ZONE:
        if entry_type == ENTRY_TYPE_BREAKOUT and alert_price is not None:
            summary_note = (
                f"⬆️ Approaching Breakout ({abs(dist_pct or 0.0):.1f}% below ${alert_price:,.2f}, "
                f"{active_breakout_label}) — set Fidelity Price Alert at ${alert_price:,.2f}."
            )
        elif dist_pct is not None and dist_pct < 0 and buy_low is not None:
            summary_note = (
                f"{abs(dist_pct):.1f}% below Buy Zone low (${buy_low:,.2f}) while holding above structural support — "
                "watch for reversal confirmation before entering."
            )
        elif alert_price is not None and dist_pct is not None:
            summary_note = (
                f"+{dist_pct:.1f}% above {'Custom Target' if is_custom_active else 'Buy Zone'} "
                f"(inside {win_lbl} window) — set Fidelity Price Alert at ${alert_price:,.2f}."
            )
        else:
            summary_note = f"Approaching Buy Zone (inside {win_lbl} window)."
    else:
        if entry_type == ENTRY_TYPE_BREAKOUT and alert_price is not None:
            if dist_pct is not None and dist_pct > 0:
                summary_note = (
                    f"Extended (+{dist_pct:.1f}% past Breakout ${alert_price:,.2f}; above +{chase_window_pct:.1f}% chase cap) "
                    "— wait for pullback."
                )
            else:
                summary_note = (
                    f"Waiting ({abs(dist_pct or 0.0):.1f}% below Breakout ${alert_price:,.2f}) — monitor for confirmation."
                )
        elif dist_pct is not None and alert_price is not None:
            summary_note = f"Extended (+{dist_pct:.1f}% above ${alert_price:,.2f}) — wait for a pullback."
        else:
            summary_note = "Extended above Buy Zone — wait for a pullback."

    return BuyOpportunityEvaluation(
        symbol=sym,
        source=source,
        group=group,
        exclude_reason=None,
        total_score=total_score,
        quality_score=quality_score,
        price_score=price_score,
        live_price=live_price,
        buy_zone_low=buy_low,
        buy_zone_high=buy_high,
        buy_zone_label=buy_label,
        custom_buy_target=eff_custom_buy,
        structural_floor=floor,
        structural_floor_label=floor_label,
        distance_to_zone_pct=dist_pct,
        effective_near_window_pct=eff_near_pct,
        atr_expanded=atr_exp,
        alert_price=alert_price,
        capped_upside_pct=capped_upside_pct,
        summary_note=summary_note,
        score_reasons=tuple(reasons),
        entry_type=entry_type,
        confirm_entry_price=active_breakout_price,
        confirm_entry_label=active_breakout_label,
        custom_breakout_target=eff_custom_breakout,
        is_custom_target=is_custom_active,
        breakout_chase_window_pct=chase_window_pct,
    )


def passes_deploy_quality_gate(
    opp: BuyOpportunityEvaluation,
    min_score: float = DEPLOY_DEFAULT_MIN_SCORE,
    min_quality: Optional[float] = DEPLOY_DEFAULT_MIN_QUALITY,
) -> Tuple[bool, Optional[str]]:
    """
    Prune low-scoring or low-quality buy opportunities from the main actionable lists.
    Returns `(passes, reason_if_filtered)`.
    """
    reasons: List[str] = []
    if opp.total_score < float(min_score):
        reasons.append(f"Score {opp.total_score:.0f}/100 < {float(min_score):.0f}")
    if min_quality is not None and opp.quality_score < float(min_quality):
        reasons.append(f"Quality {opp.quality_score:.0f}/60 < {float(min_quality):.0f} (value-trap guard)")
    if reasons:
        return (False, " · ".join(reasons))
    return (True, None)


def evaluate_core_position(
    symbol: str,
    live_price: Optional[float],
    technicals: Optional[StockTechnicals],
    quant_rating_result: Optional[QuantRatingResult] = None,
    thesis_status: Optional[str] = None,
    thesis_guardrail_price: Optional[float] = None,
    thesis_decided_at: Optional[datetime] = None,
    as_of_utc: Optional[datetime] = None,
    pass1: Optional[Pass1QualityResult] = None,
    fundamentals: Optional[object] = None,
) -> CoreEvaluation:
    """
    Evaluate a Core holding (long leash) into an Existing Shares Plan and Adding Capital Plan.
    Strictly fail-closed if live price is missing.

    Bundle C: Market- & Sector-Aware Thesis Review triggers prevent broad market corrections
    from flagging healthy relative-strength leaders, while still catching fundamental breakdowns,
    company-specific RS lag, and catastrophic drawdowns (-35%+).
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
            forward_add_note="Adding capital is paused until a verified live price is available.",
            zones=empty_zones,
        )

    if technicals is None or not technicals.is_available:
        return CoreEvaluation(
            symbol=sym,
            priority=PRIORITY_ON_TRACK,
            status_badge="ℹ️ Limited History",
            rule_name="LIMITED_HISTORY",
            trigger_price=None,
            position_plan="Insufficient daily price history to compute Core moving averages and guardrails.",
            forward_add_note="Verify fundamentals manually until sufficient trading history is available.",
            zones=empty_zones,
        )

    zones = _compute_core_zones(technicals, live_price=live_price)

    # Check Market- & Sector-Aware Thesis Review triggers
    review_reasons: List[str] = []
    primary_rs = (
        (pass1.rs_20d_pct if pass1.rs_20d_pct is not None else pass1.rs_60d_pct)
        if pass1 is not None
        else None
    )
    sector_outperforming = bool(pass1 is not None and pass1.rs_sector_label == "Outperforming")
    # Technical drawdown / below-200 triggers are RS-gated when market context is available
    is_idiosyncratic_lag = (
        primary_rs is None  # When no market benchmark is provided, keep standalone technical check
        or (primary_rs <= CORE_RS_LAG_TRIGGER_PCT and not sector_outperforming)
    )

    # 1. Fundamental Breakdown Triggers (Always Fire regardless of SPY)
    quant_ok = (
        quant_rating_result is not None
        and quant_rating_result.is_available
        and quant_rating_result.quant_rating is not None
    )
    quant_score = float(quant_rating_result.quant_rating) if quant_ok and quant_rating_result else None
    if quant_score is not None and quant_score < CORE_MIN_QUANT_RATING:
        review_reasons.append(
            f"fresh Quant Rating dropped to {quant_score:.2f} (< {CORE_MIN_QUANT_RATING:.1f})"
        )

    fund_ok = fundamentals is not None and bool(getattr(fundamentals, "is_available", False))
    yf_rec_mean = _safe_float(getattr(fundamentals, "recommendation_mean", None)) if fund_ok else None
    yf_analyst_cnt = getattr(fundamentals, "analyst_count", None) if fund_ok else None
    if (
        yf_rec_mean is not None
        and 1.0 <= yf_rec_mean <= 5.0
        and yf_analyst_cnt is not None
        and yf_analyst_cnt >= 5
    ):
        yf_score = 6.0 - yf_rec_mean
        if yf_score < CORE_MIN_WALL_STREET_RATING:
            review_reasons.append(
                f"Wall Street Consensus weakened to {yf_score:.2f}/5 ({yf_analyst_cnt} analysts)"
            )

    q_metrics = (
        quant_rating_result.metrics
        if (quant_ok and quant_rating_result and isinstance(quant_rating_result.metrics, dict))
        else {}
    )
    fg = q_metrics.get("factor_grades") if isinstance(q_metrics.get("factor_grades"), dict) else {}
    eps_g = (fg.get("eps_revisions") or "").upper()
    if eps_g in ("D", "D-", "F") and quant_score is not None and quant_score < 3.0:
        review_reasons.append(f"EPS Revisions grade {eps_g} alongside Quant {quant_score:.2f}")

    # 2. Catastrophic Safety Net (-35%+) & Market/Sector-Relative Technical Breakdown
    has_fundamental_weakness = bool(review_reasons)
    below_200 = bool(technicals.sma_200 is not None and live_price < technicals.sma_200)
    is_strong_recovery = bool(
        not has_fundamental_weakness
        and not technicals.is_falling_knife
        and technicals.ema_20 is not None
        and live_price > technicals.ema_20
        and pass1 is not None
        and pass1.rs_label == "Outperforming"
        and pass1.rs_sector_label != "Lagging"
        and (
            (pass1.composite_score is not None and pass1.composite_score >= 3.6)
            or (quant_score is not None and quant_score > QUANT_BUY_THRESHOLD)
        )
        and (not below_200 or (primary_rs is not None and primary_rs >= 5.0))
    )

    if technicals.high_52 is not None and technicals.high_52 > 0:
        drawdown_pct = ((technicals.high_52 - live_price) / technicals.high_52) * 100.0
        if drawdown_pct >= CORE_CATASTROPHIC_DRAWDOWN_PCT and not is_strong_recovery:
            review_reasons.append(f"-{drawdown_pct:.1f}% off 52W High (${technicals.high_52:,.2f})")
        elif drawdown_pct >= CORE_REVIEW_DRAWDOWN_PCT and is_idiosyncratic_lag:
            rs_note = f", lagging SPY {primary_rs:+.1f}%" if primary_rs is not None else ""
            review_reasons.append(f"-{drawdown_pct:.1f}% off 52W High (${technicals.high_52:,.2f}{rs_note})")

    if below_200 and is_idiosyncratic_lag and not is_strong_recovery:
        rs_note = f", lagging SPY {primary_rs:+.1f}%" if primary_rs is not None else ""
        review_reasons.append(f"below 200-Day SMA (${technicals.sma_200:,.2f}{rs_note})")

    # Keep Core Thesis Review strictly synchronized with Pass 1 Weakness (single source of truth)
    if pass1 is not None and pass1.quality_grade == QUALITY_WEAK and not review_reasons:
        p1_reason = "; ".join(pass1.reasons) if pass1.reasons else "Pass 1 composite quality weakened"
        review_reasons.append(p1_reason)

    has_review_trigger = bool(review_reasons)
    thesis_decision = evaluate_thesis_decision_state(
        thesis_status=thesis_status,
        thesis_guardrail_price=thesis_guardrail_price,
        thesis_decided_at=thesis_decided_at,
        live_price=live_price,
        quant_rating_result=quant_rating_result,
        has_active_review_trigger=has_review_trigger,
        as_of_utc=as_of_utc,
    )

    buy_range_str = (
        f"${zones.buy_zone_low:,.2f}–${zones.buy_zone_high:,.2f}"
        if zones.buy_zone_low is not None and zones.buy_zone_high is not None
        else "N/A"
    )
    floor_str = f"${zones.review_floor:,.2f}" if zones.review_floor is not None else "N/A"
    confirm_str = (
        f"${zones.confirm_add_price:,.2f} ({zones.confirm_add_label})"
        if zones.confirm_add_price is not None
        else None
    )

    # 0. Explicit User EXIT_PLAN Decision (Orderly Trim / Exit Playbook)
    if thesis_decision.is_active and thesis_decision.status == THESIS_EXIT_PLAN:
        bounce_price, bounce_label = compute_bounce_target(live_price, technicals)
        bounce_str = f"${bounce_price:,.2f} ({bounce_label})" if bounce_price is not None else "overhead resistance"
        exit_stop_candidates: List[Tuple[float, str]] = []
        if technicals.low_10 is not None and 0 < technicals.low_10 < live_price * 0.99:
            exit_stop_candidates.append((technicals.low_10, "10-Day Swing Low"))
        if technicals.ema_20 is not None and 0 < technicals.ema_20 < live_price * 0.99:
            exit_stop_candidates.append((technicals.ema_20, "20-Day EMA"))
        if zones.review_floor is not None and zones.review_floor < live_price:
            exit_stop_candidates.append((zones.review_floor, zones.review_floor_label))
        if exit_stop_candidates:
            exit_stop, exit_stop_lbl = max(exit_stop_candidates, key=lambda x: x[0])
        else:
            exit_stop = live_price * 0.94
            exit_stop_lbl = "-6.0% Exit Stop"
        return CoreEvaluation(
            symbol=sym,
            priority=PRIORITY_URGENT,
            status_badge="✂️ Exit / Trim Plan",
            rule_name="CORE_THESIS_EXIT_PLAN",
            trigger_price=exit_stop,
            position_plan=(
                f"Thesis Weakened (Exit Plan active). Target trimming 50% on strength above {bounce_str}, "
                f"and protect remaining shares with a firm GTC stop below ${exit_stop:,.2f} ({exit_stop_lbl})."
            ),
            forward_add_note="Do not add capital while Exit / Trim Plan is active.",
            zones=zones,
            review_reasons=tuple(review_reasons),
            thesis_decision=thesis_decision,
            has_review_trigger=has_review_trigger,
        )

    # 0b. Explicit User INTACT Decision (Confirmed Recovery Plan with Active Guardrail Floor)
    if thesis_decision.is_active and thesis_decision.status == THESIS_INTACT and has_review_trigger:
        eff_guardrail = (
            thesis_decision.guardrail_price
            if (thesis_decision.guardrail_price is not None and thesis_decision.guardrail_price > 0)
            else zones.review_floor
        )
        guardrail_str = f"${eff_guardrail:,.2f}" if eff_guardrail is not None else floor_str
        exp_txt = (
            f" (auto-rechecks {thesis_decision.expires_at.strftime('%b %d')})"
            if thesis_decision.expires_at is not None
            else ""
        )
        if confirm_str and zones.buy_zone_low is not None and zones.buy_zone_high is not None:
            add_note = (
                f"Since the thesis is intact, recovery adds are bracketed: add on a pullback to "
                f"{buy_range_str} ({zones.buy_zone_label}), or add on confirmation if price rises above {confirm_str}."
            )
        elif confirm_str:
            add_note = f"Since the thesis is intact, watch to add on confirmation if price rises above {confirm_str}."
        else:
            add_note = f"Since the thesis is intact, target adding on pullbacks into {buy_range_str}."

        in_buy = (
            zones.buy_zone_low is not None
            and zones.buy_zone_high is not None
            and zones.buy_zone_low <= live_price <= zones.buy_zone_high
        )
        locked_prox = evaluate_guardrail_alert_proximity(
            live_price=live_price,
            floor_price=eff_guardrail,
            atr_14=technicals.atr_14 if technicals.is_available else None,
            is_locked_thesis=True,
        )
        return CoreEvaluation(
            symbol=sym,
            priority=PRIORITY_OPPORTUNITY if in_buy else PRIORITY_ON_TRACK,
            status_badge="🛡️ Thesis Confirmed",
            rule_name="CORE_THESIS_CONFIRMED",
            trigger_price=eff_guardrail,
            position_plan=(
                f"Thesis confirmed{exp_txt} — holding existing shares with an active guardrail alert at "
                f"{guardrail_str}. Auto-rechecks if price breaks below {guardrail_str} or fundamentals weaken."
            ),
            forward_add_note=add_note,
            zones=zones,
            review_reasons=tuple(review_reasons),
            thesis_decision=thesis_decision,
            has_review_trigger=has_review_trigger,
            alert_proximity=locked_prox,
        )

    # 0c. Explicit User HOLD_ONLY Decision (Hold & Watch — Guardrail Active, New Capital Paused)
    if thesis_decision.is_active and thesis_decision.status == THESIS_HOLD_ONLY and has_review_trigger:
        eff_guardrail = (
            thesis_decision.guardrail_price
            if (thesis_decision.guardrail_price is not None and thesis_decision.guardrail_price > 0)
            else zones.review_floor
        )
        guardrail_str = f"${eff_guardrail:,.2f}" if eff_guardrail is not None else floor_str
        exp_txt = (
            f" (auto-rechecks {thesis_decision.expires_at.strftime('%b %d')})"
            if thesis_decision.expires_at is not None
            else ""
        )
        locked_prox = evaluate_guardrail_alert_proximity(
            live_price=live_price,
            floor_price=eff_guardrail,
            atr_14=technicals.atr_14 if technicals.is_available else None,
            is_locked_thesis=True,
        )
        return CoreEvaluation(
            symbol=sym,
            priority=PRIORITY_ON_TRACK,
            status_badge="⏸️ Hold & Watch",
            rule_name="CORE_THESIS_HOLD_ONLY",
            trigger_price=eff_guardrail,
            position_plan=(
                f"Hold & Watch active{exp_txt} — holding existing shares with a firm guardrail alert at "
                f"{guardrail_str}. Auto-rechecks immediately if price breaks below {guardrail_str} or fundamentals weaken."
            ),
            forward_add_note=(
                "New capital paused — Hold & Watch mode active. Do not add shares until the stock reclaims "
                "its trend or you upgrade your decision to Intact — Open to Adding."
            ),
            zones=zones,
            review_reasons=tuple(review_reasons),
            thesis_decision=thesis_decision,
            has_review_trigger=has_review_trigger,
            alert_proximity=locked_prox,
        )

    # 1. URGENT: Structural / Fundamental Thesis Review
    if review_reasons:
        reasons_text = "; ".join(review_reasons)
        retrigger_prefix = (
            f"Re-triggered: {thesis_decision.retrigger_reason} "
            if thesis_decision.is_retriggered and thesis_decision.retrigger_reason
            else ""
        )
        pos_plan = (
            f"{retrigger_prefix}Thesis Review needed ({reasons_text}). Core holdings carry no blind stop — "
            f"choose Intact — Open to Adding, Hold & Watch (no new capital; both lock guardrail at "
            f"{floor_str} — {zones.review_floor_label}), or switch to an Exit / Trim Plan."
        )
        if technicals.is_falling_knife:
            add_note = (
                "🔪 Falling Knife active — hold off on adding new capital until price stabilizes and reclaims the 20-Day EMA."
            )
        elif confirm_str:
            add_note = (
                f"Pause new capital until you confirm your thesis. If Intact, recovery adds bracket at "
                f"{buy_range_str} (pullback) or above {confirm_str} (confirmation)."
            )
        else:
            add_note = (
                f"Pause new capital until you confirm your thesis (pullback support reference: {buy_range_str})."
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
            thesis_decision=thesis_decision,
            has_review_trigger=True,
        )

    # 2. URGENT: Falling Knife (present-tense steep decline below 20 EMA & 50 SMA)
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
                f"Active freefall below 20 EMA & 50 SMA (50 SMA slope {slope_str}, RSI {rsi_str}). "
                f"Hands off for now — hold Core leash and set a Guardrail Floor alert at {floor_str} ({zones.review_floor_label})."
            ),
            forward_add_note="Do not catch a falling knife — wait for price to stabilize and reclaim the 20-Day EMA before adding.",
            zones=zones,
            thesis_decision=thesis_decision,
            has_review_trigger=False,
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
            thesis_decision=thesis_decision,
            has_review_trigger=has_review_trigger,
        )

    # 4. OPPORTUNITY: Inside Buy Zone (2-Tranche Scale-In Window)
    atr_14_core = technicals.atr_14 if (technicals is not None and technicals.is_available) else None
    alert_prox = evaluate_guardrail_alert_proximity(
        live_price=live_price,
        floor_price=zones.review_floor,
        atr_14=atr_14_core,
        is_locked_thesis=False,
    )
    eff_near_pct, _ = compute_atr_adjusted_window(
        live_price=live_price,
        atr_14=atr_14_core,
        base_pct=NEAR_BUY_ZONE_DEFAULT_PCT,
        atr_multiplier=PROXIMITY_ATR_MULTIPLIER,
        max_pct=NEAR_BUY_ZONE_MAX_PCT,
    )

    if (
        zones.buy_zone_low is not None
        and zones.buy_zone_high is not None
        and zones.buy_zone_low <= live_price <= zones.buy_zone_high
    ):
        floor_action_txt = (
            f"Set a Fidelity Price Alert at {floor_str} ({zones.review_floor_label} — {alert_prox.cushion_pct:.1f}% below live)."
            if (alert_prox.alert_needed and alert_prox.cushion_pct is not None)
            else f"Awareness floor at {floor_str} ({zones.review_floor_label}, {alert_prox.cushion_pct:.1f}% cushion — no broker alert needed yet)."
            if alert_prox.cushion_pct is not None
            else f"Reference floor at {floor_str} ({zones.review_floor_label})."
        )
        return CoreEvaluation(
            symbol=sym,
            priority=PRIORITY_OPPORTUNITY,
            status_badge="🟢 In Buy Zone",
            rule_name="CORE_IN_BUY_ZONE",
            trigger_price=zones.buy_zone_high,
            position_plan=(
                f"Core thesis intact inside accumulation support ({zones.buy_zone_label}). "
                f"{floor_action_txt}"
            ),
            forward_add_note=(
                f"Inside Buy Zone ({buy_range_str}). If adding capital, split into 2 tranches: "
                f"50% near current level and 50% near ${zones.buy_zone_low:,.2f}."
            ),
            zones=zones,
            thesis_decision=thesis_decision,
            has_review_trigger=has_review_trigger,
            alert_proximity=alert_prox,
        )

    # 5. ON TRACK: Healthy Core Hold (or Bracketed Recovery when in Early Recovery without Thesis Review)
    if confirm_str and zones.buy_zone_low is not None and zones.buy_zone_high is not None:
        add_note = (
            f"Recovery adds are bracketed: add on a pullback to {buy_range_str} ({zones.buy_zone_label}), "
            f"or add on confirmation if price rises above {confirm_str}."
        )
        trigger_ref = zones.review_floor
    elif zones.buy_zone_high is not None and live_price > zones.buy_zone_high:
        pct_above = ((live_price - zones.buy_zone_high) / zones.buy_zone_high) * 100.0
        if pct_above <= eff_near_pct:
            add_note = (
                f"Approaching Buy Zone (+{pct_above:.1f}% above {buy_range_str}). "
                f"If deploying cash, set a Fidelity Alert at ${zones.buy_zone_high:,.2f} for Tranche 1."
            )
        else:
            add_note = (
                f"Trading +{pct_above:.1f}% above Buy Zone ({buy_range_str}). "
                "Wait for a pullback (reference zone only when deploying cash; no alert needed yet)."
            )
        trigger_ref = zones.review_floor if alert_prox.alert_needed else zones.buy_zone_high
    elif zones.buy_zone_low is not None and live_price < zones.buy_zone_low:
        add_note = (
            f"Below Buy Zone ({buy_range_str}) with structural support still intact above {floor_str}. "
            "Watch for a green reversal day / rising momentum before scaling in."
        )
        trigger_ref = zones.review_floor
    else:
        add_note = "Monitor moving averages for next pullback entry."
        trigger_ref = zones.review_floor

    if alert_prox.alert_needed and alert_prox.cushion_pct is not None:
        win_lbl = f"{alert_prox.effective_threshold_pct:.1f}%{' ATR' if alert_prox.atr_expanded else ''} window"
        pos_plan_healthy = (
            f"Core thesis & structure intact, but trading within {alert_prox.cushion_pct:.1f}% of floor ({win_lbl}). "
            f"Set a Fidelity Price Alert at {floor_str} ({zones.review_floor_label})."
        )
    elif alert_prox.cushion_pct is not None:
        pos_plan_healthy = (
            f"Core thesis & structure intact ({alert_prox.cushion_pct:.1f}% cushion above {floor_str} "
            f"{zones.review_floor_label} awareness floor — no broker alert needed yet)."
        )
    else:
        pos_plan_healthy = (
            f"Core thesis & structure intact. Reference Guardrail Floor: {floor_str} ({zones.review_floor_label})."
        )

    return CoreEvaluation(
        symbol=sym,
        priority=PRIORITY_ON_TRACK,
        status_badge="✅ Healthy Core Hold",
        rule_name="CORE_HEALTHY_HOLD",
        trigger_price=trigger_ref,
        position_plan=pos_plan_healthy,
        forward_add_note=add_note,
        zones=zones,
        thesis_decision=thesis_decision,
        has_review_trigger=has_review_trigger,
        alert_proximity=alert_prox,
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
    conviction: Optional[UserConvictionResult] = None,
    pass1: Optional[Pass1QualityResult] = None,
) -> MomentumEvaluation:
    """
    Evaluate a Momentum holding (shorter leash) into an exact Broker Order / Position Plan
    and Adding Capital Plan.

    Bundle C Enhancements:
    - Conviction-scaled, ATR-floored Momentum leash:
        High (4–5) -> Wide (-12%, 2.5x ATR, profit ratchet at +25%, no 5% MACD hair-trigger)
        Standard (3 / Not Rated) -> Balanced (-10%, 2.0x ATR, profit ratchet at +20%)
        Low (1–2) -> Tight (-7%, 1.5x ATR, profit ratchet at +15%)
    - Decisive 50-Day SMA breakdown check (no whipsaw on a 1-day wick below 50 SMA).
    """
    sym = (symbol or "").strip().upper()
    empty_zones = MomentumZones(None, None, "Unavailable", None, None, "Unavailable", None, "Unavailable")
    conv_score = (
        conviction.score
        if (conviction is not None and conviction.is_available and conviction.score is not None)
        else None
    )
    leash = get_momentum_leash_profile(conviction_score=conv_score, is_leveraged=is_leveraged)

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
            leash_label=leash.badge_label,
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

    # 2. Next Profit-Scaling Milestone (scaled by Conviction Leash)
    next_tier_price: Optional[float] = None
    next_tier_label = "Unavailable"
    if avg_cost is not None and avg_cost > 0 and gain_pct is not None:
        if gain_pct < leash.tier1_gain_pct:
            next_tier_price = avg_cost * (1.0 + leash.tier1_gain_pct / 100.0)
            next_tier_label = f"+{leash.tier1_gain_pct:.0f}% Profit Ratchet"
        elif gain_pct < leash.tier2_gain_pct:
            next_tier_price = avg_cost * (1.0 + leash.tier2_gain_pct / 100.0)
            next_tier_label = f"+{leash.tier2_gain_pct:.0f}% Strong Runner"
        elif gain_pct < leash.tier3_gain_pct:
            next_tier_price = avg_cost * (1.0 + leash.tier3_gain_pct / 100.0)
            next_tier_label = f"+{leash.tier3_gain_pct:.0f}% Rocket Ride"
        else:
            next_tier_price = live_price
            next_tier_label = f"Top Tier (≥{leash.tier3_gain_pct:.0f}% Gain)"
    elif sma_50 is not None:
        next_tier_price = sma_50 * (1.0 + leash.tier1_gain_pct / 100.0)
        next_tier_label = f"+{leash.tier1_gain_pct:.0f}% above 50 SMA"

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

    # 4. Profit-Scaling & ATR-Floored Trailing Stop Tiers (Conviction-Scaled!)
    macd_bearish = (
        macd_line is not None and macd_signal is not None and macd_line < macd_signal
    )

    if gain_pct is not None and gain_pct >= leash.tier1_gain_pct:
        if macd_bearish and leash.macd_hair_trigger:
            trail_pct = _momentum_atr_floor_pct(
                live_price, atr_14, leash.macd_trail_pct, atr_multiplier=leash.atr_multiplier
            )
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
                    f"Up +{gain_pct:.1f}% with MACD bearish cross ({leash.badge_label}). {summary} — "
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
                leash_label=leash.badge_label,
            )

        macd_watch_note = (
            " MACD recently crossed bearish — with High Conviction (Wide Leash), watch or optionally trim 25% without tightening into a hair-trigger stop."
            if (macd_bearish and not leash.macd_hair_trigger)
            else ""
        )

        if gain_pct >= leash.tier3_gain_pct:
            trail_pct = _momentum_atr_floor_pct(
                live_price, atr_14, leash.tier3_trail_pct, atr_multiplier=leash.atr_multiplier
            )
            trail_dlr = live_price * (trail_pct / 100.0)
            stop_price = live_price - trail_dlr
            summary = f"Trailing Stop {trail_pct:.1f}% (${trail_dlr:,.2f} / ~${stop_price:,.2f})"
            return MomentumEvaluation(
                symbol=sym,
                priority=PRIORITY_OPPORTUNITY,
                status_badge=f"🚀 Rocket Ride (≥{leash.tier3_gain_pct:.0f}%)",
                rule_name="MOMENTUM_ROCKET_RIDE",
                order_type="TRAILING STOP %",
                trigger_price=stop_price,
                trailing_stop_pct=trail_pct,
                trailing_stop_dollars=trail_dlr,
                recommended_order_summary=summary,
                position_plan=(
                    f"Up +{gain_pct:.1f}% ({leash.badge_label}). Consider trimming 1/3 into strength and setting a GTC "
                    f"{summary} (ATR-floored) on remaining shares.{macd_watch_note}{quant_warn}"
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
                leash_label=leash.badge_label,
            )

        if gain_pct >= leash.tier2_gain_pct:
            trail_pct = _momentum_atr_floor_pct(
                live_price, atr_14, leash.tier2_trail_pct, atr_multiplier=leash.atr_multiplier
            )
            trail_dlr = live_price * (trail_pct / 100.0)
            stop_price = live_price - trail_dlr
            summary = f"Trailing Stop {trail_pct:.1f}% (${trail_dlr:,.2f} / ~${stop_price:,.2f})"
            return MomentumEvaluation(
                symbol=sym,
                priority=PRIORITY_OPPORTUNITY,
                status_badge=f"🚀 Strong Runner (≥{leash.tier2_gain_pct:.0f}%)",
                rule_name="MOMENTUM_STRONG_RUNNER",
                order_type="TRAILING STOP %",
                trigger_price=stop_price,
                trailing_stop_pct=trail_pct,
                trailing_stop_dollars=trail_dlr,
                recommended_order_summary=summary,
                position_plan=(
                    f"Up +{gain_pct:.1f}% ({leash.badge_label}). Set GTC {summary} (ATR-floored) on 50–100% of shares "
                    f"(or trim 1/3 now and let the remainder run).{macd_watch_note}{quant_warn}"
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
                leash_label=leash.badge_label,
            )

        # Tier 1 Profit Ratchet
        trail_pct = _momentum_atr_floor_pct(
            live_price, atr_14, leash.tier1_trail_pct, atr_multiplier=leash.atr_multiplier
        )
        trail_dlr = live_price * (trail_pct / 100.0)
        stop_price = live_price - trail_dlr
        summary = f"Trailing Stop {trail_pct:.1f}% (${trail_dlr:,.2f} / ~${stop_price:,.2f})"
        return MomentumEvaluation(
            symbol=sym,
            priority=PRIORITY_OPPORTUNITY,
            status_badge=f"🚀 Profit Ratchet (≥{leash.tier1_gain_pct:.0f}%)",
            rule_name="MOMENTUM_PROFIT_RATCHET",
            order_type="TRAILING STOP %",
            trigger_price=stop_price,
            trailing_stop_pct=trail_pct,
            trailing_stop_dollars=trail_dlr,
            recommended_order_summary=summary,
            position_plan=(
                f"Up +{gain_pct:.1f}% ({leash.badge_label}). Set GTC {summary} (ATR-floored) to protect gains "
                f"while giving the winner room to breathe.{macd_watch_note}{quant_warn}"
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
            leash_label=leash.badge_label,
        )

    # 5. Gain < Tier 1 (or unknown avg cost): check if ALREADY below risk floor or decisively broken 50 SMA
    hard_stop_pct = leash.base_hard_stop_pct
    cost_stop = (
        avg_cost * (1.0 - hard_stop_pct / 100.0)
        if avg_cost is not None and avg_cost > 0
        else None
    )

    below_cost_stop = cost_stop is not None and live_price < cost_stop

    # Decisive 50-Day SMA breakdown (avoids whipsaw on a tiny 1-day wick below 50 SMA)
    rs_lagging_strongly = bool(
        pass1 is not None
        and pass1.rs_20d_pct is not None
        and pass1.rs_20d_pct <= CORE_RS_LAG_TRIGGER_PCT
        and pass1.rs_sector_label != "Outperforming"
    )
    weak_p1 = bool(pass1 is not None and pass1.quality_grade == QUALITY_WEAK)
    decisive_below_50 = False
    if sma_50 is not None and live_price < sma_50:
        if falling_knife or weak_p1 or rs_lagging_strongly:
            decisive_below_50 = True
        elif atr_14 is not None and atr_14 > 0 and live_price < (sma_50 - atr_14) and (sma_50_slope is not None and sma_50_slope < 0.0):
            decisive_below_50 = True
        elif atr_14 is None and live_price < (sma_50 * 0.97) and (sma_50_slope is not None and sma_50_slope < 0.0):
            decisive_below_50 = True

    if below_cost_stop or decisive_below_50:
        # Present-tense downside plan: compute a fresh floor strictly BELOW live_price
        floor_candidates: List[Tuple[float, str]] = []
        if low_10 is not None and atr_14 is not None and atr_14 > 0:
            swing_floor = low_10 - atr_14
            if 0 < swing_floor < live_price:
                floor_candidates.append((swing_floor, "10-Day Low − 1×ATR"))
        if sma_100 is not None and (live_price * 0.85) <= sma_100 < live_price:
            floor_candidates.append((sma_100, "100-Day SMA Floor"))

        if floor_candidates:
            floor_price, floor_label = max(floor_candidates, key=lambda x: x[0])
        else:
            fallback_pct = _momentum_atr_floor_pct(
                live_price, atr_14, max(6.0, hard_stop_pct * 0.7), atr_multiplier=leash.atr_multiplier
            )
            floor_price = live_price * (1.0 - fallback_pct / 100.0)
            floor_label = f"-{fallback_pct:.1f}% Present-Tense Floor"

        floor_dist_pct = ((live_price - floor_price) / live_price) * 100.0
        reason_bits = []
        if below_cost_stop and gain_pct is not None:
            reason_bits.append(f"down {gain_pct:.1f}% vs avg cost")
        if decisive_below_50 and sma_50 is not None:
            reason_bits.append(f"decisively below 50 SMA (${sma_50:,.2f})")
        reason_str = " & ".join(reason_bits) or "below short-leash support"

        bounce_price, bounce_label = compute_bounce_target(live_price, technicals)
        bounce_clause = (
            f"toward ${bounce_price:,.2f} ({bounce_label})"
            if bounce_price is not None
            else "into overhead resistance"
        )
        summary = f"Trim 50% on bounce {bounce_clause}; GTC Stop Floor at ${floor_price:,.2f} (-{floor_dist_pct:.1f}%)"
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
                f"Currently {reason_str} ({leash.badge_label}). Avoid panic-selling at lows: consider trimming 50% "
                f"on a bounce {bounce_clause}, set a firm GTC Stop at ${floor_price:,.2f} ({floor_label}, "
                f"-{floor_dist_pct:.1f}% from here), and re-evaluate in 5 days.{quant_warn}"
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
            leash_label=leash.badge_label,
        )

    # 6. Active Protection (above initial risk floor, gain < Tier 1)
    atr_noise_buffer = (atr_14 * leash.atr_multiplier) if (atr_14 is not None and atr_14 > 0) else (live_price * 0.06)
    max_safe_stop = max(0.01, live_price - atr_noise_buffer)

    stop_price: float
    stop_label: str
    if cost_stop is not None and cost_stop < live_price:
        # Ensure cost stop isn't tighter than ATR noise floor unless explicitly below it
        stop_price = min(cost_stop, max_safe_stop) if (gain_pct is not None and gain_pct >= 0) else cost_stop
        stop_label = f"-{hard_stop_pct:.0f}% Cost Stop ({leash.tier_name})"
        if sma_50 is not None and atr_14 is not None:
            struct_stop = sma_50 - atr_14
            if stop_price < struct_stop <= max_safe_stop:
                stop_price = struct_stop
                stop_label = "50 SMA − 1×ATR"
    elif sma_50 is not None and atr_14 is not None and (sma_50 - atr_14) < live_price:
        stop_price = min(sma_50 - atr_14, max_safe_stop)
        stop_label = "50 SMA − 1×ATR"
    else:
        fallback_pct = _momentum_atr_floor_pct(
            live_price, atr_14, hard_stop_pct, atr_multiplier=leash.atr_multiplier
        )
        stop_price = live_price * (1.0 - fallback_pct / 100.0)
        stop_label = f"-{fallback_pct:.1f}% ATR Risk Stop ({leash.tier_name})"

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
            f"Position within Momentum leash ({leash.badge_label}). Set {summary} ({stop_label}) to cap downside risk "
            f"while allowing room to reach the +{leash.tier1_gain_pct:.0f}% Profit Ratchet.{quant_warn}"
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
        leash_label=leash.badge_label,
    )


def _fmt_trader_plus_shares(qty: Optional[float]) -> str:
    """Format a share count concisely for Fidelity Trader Plus order instructions."""
    if qty is None or qty <= 0:
        return "all sh"
    q = float(qty)
    if abs(q - round(q)) < 1e-6:
        return f"{int(round(q)):,} sh"
    return f"{q:,.4f}".rstrip("0").rstrip(".") + " sh"


def _split_trader_plus_shares(
    qty: Optional[float],
    fraction: float = 0.5,
) -> Tuple[Optional[float], Optional[float]]:
    """
    Split an account's share count into (primary_leg_shares, remaining_shares)
    for Fidelity Trader Plus orders (where Sell bracket OCO requires a single Amount).
    Uses whole-share half-up rounding when qty >= 2 so the OCO leg always uses whole shares.
    """
    if qty is None or qty <= 0:
        return (None, None)
    q = float(qty)
    if q < 2.0:
        return (q, 0.0)
    whole_q = int(math.floor(q + 1e-9))
    if abs(q - whole_q) < 1e-6:
        primary = max(1, min(whole_q - 1, int(math.floor(whole_q * fraction + 0.5))))
        return (float(primary), float(whole_q - primary))
    primary = max(1, min(whole_q, int(math.floor(q * fraction + 0.5))))
    rem = round(q - primary, 4)
    if rem <= 1e-6:
        return (q, 0.0)
    return (float(primary), rem)


def _format_trader_plus_momentum_order(
    rule_name: str,
    quantity: Optional[float],
    live_price: Optional[float],
    trigger_price: Optional[float],
    bounce_target_price: Optional[float],
    trailing_stop_pct: Optional[float],
    fallback_order_type: str,
    fallback_summary: str,
) -> Tuple[str, str]:
    """
    Build a concise, glanceable Fidelity Trader Plus broker order label and instruction
    tailored to exact account share counts and Trader Plus order-ticket mechanics.
    """
    qty_str = _fmt_trader_plus_shares(quantity)

    if rule_name in ("MOMENTUM_DOWNSIDE_PLAN", "MOMENTUM_QUALITY_BREAKDOWN"):
        if bounce_target_price is not None and trigger_price is not None:
            trim_sh, rem_sh = _split_trader_plus_shares(quantity, 0.5)
            if trim_sh is not None and rem_sh is not None and rem_sh > 0:
                return (
                    "SELL BRACKET OCO + STOP",
                    f"Sell bracket (OCO, GTC) {_fmt_trader_plus_shares(trim_sh)}: "
                    f"Upper Limit ${bounce_target_price:,.2f} / Lower Stop ${trigger_price:,.2f}  +  "
                    f"Sell Stop (GTC) {_fmt_trader_plus_shares(rem_sh)} @ ${trigger_price:,.2f}",
                )
            return (
                "SELL BRACKET OCO",
                f"Sell bracket (OCO, GTC) {qty_str}: "
                f"Upper Limit ${bounce_target_price:,.2f} / Lower Stop ${trigger_price:,.2f}",
            )
        if trigger_price is not None:
            dist_txt = (
                f" (-{((live_price - trigger_price) / live_price) * 100.0:.1f}%)"
                if (live_price is not None and live_price > 0)
                else ""
            )
            return (
                "SELL STOP (GTC)",
                f"Sell Stop Loss (GTC) {qty_str} @ ${trigger_price:,.2f}{dist_txt}",
            )
        return (fallback_order_type, fallback_summary)

    if rule_name == "MOMENTUM_ROCKET_RIDE" and trailing_stop_pct is not None and trigger_price is not None:
        if quantity is not None and quantity >= 3.0:
            trim_sh, rem_sh = _split_trader_plus_shares(quantity, 1.0 / 3.0)
            if trim_sh is not None and rem_sh is not None and rem_sh > 0:
                return (
                    "TRAILING STOP %",
                    f"Sell Trailing Stop % (GTC) {qty_str} @ {trailing_stop_pct:.1f}% "
                    f"(~${trigger_price:,.2f}) · opt: Limit Sell {_fmt_trader_plus_shares(trim_sh)}, "
                    f"trail {_fmt_trader_plus_shares(rem_sh)}",
                )
        return (
            "TRAILING STOP %",
            f"Sell Trailing Stop % (GTC) {qty_str} @ {trailing_stop_pct:.1f}% (est. ${trigger_price:,.2f})",
        )

    if (
        rule_name in ("MOMENTUM_PROFIT_RATCHET", "MOMENTUM_STRONG_RUNNER", "MOMENTUM_MACD_EXHAUSTION")
        and trailing_stop_pct is not None
        and trigger_price is not None
    ):
        return (
            "TRAILING STOP %",
            f"Sell Trailing Stop % (GTC) {qty_str} @ {trailing_stop_pct:.1f}% (est. ${trigger_price:,.2f})",
        )

    if rule_name == "MOMENTUM_ACTIVE_PROTECTION" and trigger_price is not None:
        dist_txt = (
            f" (-{((live_price - trigger_price) / live_price) * 100.0:.1f}%)"
            if (live_price is not None and live_price > 0)
            else ""
        )
        return (
            "SELL STOP (GTC)",
            f"Sell Stop Loss (GTC) {qty_str} @ ${trigger_price:,.2f}{dist_txt}",
        )

    return (fallback_order_type, fallback_summary)


def evaluate_pass3_account_execution(
    symbol: str,
    bucket: str,
    live_price: Optional[float],
    account_pos: AccountPositionInput,
    technicals: Optional[StockTechnicals],
    pass1: Pass1QualityResult,
    pass2: Pass2TechnicalResult,
    quant_rating_result: Optional[QuantRatingResult] = None,
    market_regime: Optional[MarketRegimeSnapshot] = None,
    is_leveraged: bool = False,
    thesis_status: Optional[str] = None,
    thesis_guardrail_price: Optional[float] = None,
    thesis_decided_at: Optional[datetime] = None,
    as_of_utc: Optional[datetime] = None,
    fundamentals: Optional[object] = None,
) -> AccountExecutionPlan:
    """
    Pass 3: Combine cost-basis-free Pass 1 (Quality & RS) + Pass 2 (Technicals & Zones)
    with a specific account's Avg Cost, Shares, and Tax Treatment to produce an
    independent per-account execution plan with explicit dollar guidance.
    """
    sym = (symbol or "").strip().upper()
    gain_pct: Optional[float] = None
    if live_price is not None and live_price > 0 and account_pos.avg_cost is not None and account_pos.avg_cost > 0:
        gain_pct = ((live_price - account_pos.avg_cost) / account_pos.avg_cost) * 100.0

    if live_price is None or live_price <= 0:
        return AccountExecutionPlan(
            account_id=account_pos.account_id,
            account_number=account_pos.account_number,
            tax_treatment=account_pos.tax_treatment,
            quantity=account_pos.quantity,
            avg_cost=account_pos.avg_cost,
            basis=account_pos.basis,
            gain_pct=None,
            priority=PRIORITY_URGENT,
            status_badge="⚠️ Price Unavailable",
            rule_name="PRICE_UNAVAILABLE",
            order_type="UNAVAILABLE",
            trigger_price=None,
            bounce_target_price=None,
            trailing_stop_pct=None,
            trailing_stop_dollars=None,
            recommended_order_summary="Live price unavailable (fail-closed) — no order calculated.",
            position_plan="Live price unavailable (fail-closed). Click Refresh Live Prices or verify Symbol Mappings.",
        )

    market_stressed = bool(
        market_regime is not None
        and market_regime.is_available
        and (
            (market_regime.spy_ret_20d_pct is not None and market_regime.spy_ret_20d_pct <= -4.0)
            or (market_regime.vix_level is not None and market_regime.vix_level >= 25.0)
        )
    )
    rs_context = ""
    if market_stressed and pass1.rs_label == "Outperforming":
        rs_context = " Outperforming a stressed SPY — relative strength leader."
    elif pass1.rs_label == "Lagging" and pass1.rs_20d_pct is not None:
        rs_context = f" Lagging SPY ({pass1.rs_20d_pct:+.1f}% 20d RS)."

    bounce_clause = (
        f"toward ${pass2.bounce_target_price:,.2f} ({pass2.bounce_target_label})"
        if pass2.bounce_target_price is not None
        else "into overhead resistance"
    )
    floor_str = f"${pass2.structural_floor:,.2f}" if pass2.structural_floor is not None else "N/A"

    # ---- CORE BUCKET ----
    if bucket == BUCKET_CORE:
        core_eval = evaluate_core_position(
            symbol=sym,
            live_price=live_price,
            technicals=technicals,
            quant_rating_result=quant_rating_result,
            thesis_status=thesis_status,
            thesis_guardrail_price=thesis_guardrail_price,
            thesis_decided_at=thesis_decided_at,
            as_of_utc=as_of_utc,
            pass1=pass1,
            fundamentals=fundamentals,
        )
        # Respect active user thesis decisions (CONFIRMED or EXIT_PLAN) directly
        if core_eval.rule_name == "CORE_THESIS_CONFIRMED":
            guard_str = f"${core_eval.trigger_price:,.2f}" if core_eval.trigger_price is not None else floor_str
            summary = f"Thesis Confirmed · Guardrail Alert {guard_str}"
            return AccountExecutionPlan(
                account_id=account_pos.account_id,
                account_number=account_pos.account_number,
                tax_treatment=account_pos.tax_treatment,
                quantity=account_pos.quantity,
                avg_cost=account_pos.avg_cost,
                basis=account_pos.basis,
                gain_pct=gain_pct,
                priority=core_eval.priority,
                status_badge=core_eval.status_badge,
                rule_name=core_eval.rule_name,
                order_type="GUARDRAIL ALERT",
                trigger_price=core_eval.trigger_price,
                bounce_target_price=pass2.bounce_target_price,
                trailing_stop_pct=None,
                trailing_stop_dollars=None,
                recommended_order_summary=summary,
                position_plan=f"{core_eval.position_plan}{rs_context}",
            )

        if core_eval.rule_name == "CORE_THESIS_HOLD_ONLY":
            guard_str = f"${core_eval.trigger_price:,.2f}" if core_eval.trigger_price is not None else floor_str
            summary = f"Hold & Watch · Guardrail Alert {guard_str} · No New Capital"
            return AccountExecutionPlan(
                account_id=account_pos.account_id,
                account_number=account_pos.account_number,
                tax_treatment=account_pos.tax_treatment,
                quantity=account_pos.quantity,
                avg_cost=account_pos.avg_cost,
                basis=account_pos.basis,
                gain_pct=gain_pct,
                priority=core_eval.priority,
                status_badge=core_eval.status_badge,
                rule_name=core_eval.rule_name,
                order_type="GUARDRAIL ALERT",
                trigger_price=core_eval.trigger_price,
                bounce_target_price=pass2.bounce_target_price,
                trailing_stop_pct=None,
                trailing_stop_dollars=None,
                recommended_order_summary=summary,
                position_plan=f"{core_eval.position_plan}{rs_context}",
            )

        if core_eval.rule_name == "CORE_THESIS_EXIT_PLAN":
            stop_str = f"${core_eval.trigger_price:,.2f}" if core_eval.trigger_price is not None else floor_str
            summary = f"Exit Plan · Trim 50% {bounce_clause} · GTC Stop {stop_str}"
            return AccountExecutionPlan(
                account_id=account_pos.account_id,
                account_number=account_pos.account_number,
                tax_treatment=account_pos.tax_treatment,
                quantity=account_pos.quantity,
                avg_cost=account_pos.avg_cost,
                basis=account_pos.basis,
                gain_pct=gain_pct,
                priority=PRIORITY_URGENT,
                status_badge=core_eval.status_badge,
                rule_name=core_eval.rule_name,
                order_type="EXIT / TRIM PLAN",
                trigger_price=core_eval.trigger_price,
                bounce_target_price=pass2.bounce_target_price,
                trailing_stop_pct=None,
                trailing_stop_dollars=None,
                recommended_order_summary=summary,
                position_plan=f"{core_eval.position_plan}{rs_context}",
            )

        if core_eval.rule_name == "CORE_THESIS_REVIEW":
            reasons_text = "; ".join(core_eval.review_reasons or pass1.reasons) or "objective quality weakened"
            summary = f"Thesis Review · Guardrail Floor {floor_str} · Trim bounce {bounce_clause}"
            plan = f"{core_eval.position_plan}{rs_context}"
            return AccountExecutionPlan(
                account_id=account_pos.account_id,
                account_number=account_pos.account_number,
                tax_treatment=account_pos.tax_treatment,
                quantity=account_pos.quantity,
                avg_cost=account_pos.avg_cost,
                basis=account_pos.basis,
                gain_pct=gain_pct,
                priority=PRIORITY_URGENT,
                status_badge="🔍 Thesis Review",
                rule_name="CORE_THESIS_REVIEW",
                order_type="THESIS REVIEW",
                trigger_price=pass2.structural_floor,
                bounce_target_price=pass2.bounce_target_price,
                trailing_stop_pct=None,
                trailing_stop_dollars=None,
                recommended_order_summary=summary,
                position_plan=plan,
            )

        summary = (
            f"Price Alert at {floor_str} ({pass2.structural_floor_label})"
            if pass2.structural_floor is not None
            else core_eval.status_badge
        )
        if core_eval.rule_name == "CORE_OVEREXTENDED_TRIM":
            summary = f"Optional 20–25% Trim into strength (above ${pass2.trim_zone_start:,.2f})" if pass2.trim_zone_start else "Optional 20–25% Trim into strength"
        elif core_eval.rule_name == "CORE_IN_BUY_ZONE" and pass2.buy_zone_low is not None and pass2.buy_zone_high is not None:
            summary = f"In Buy Zone (${pass2.buy_zone_low:,.2f}–${pass2.buy_zone_high:,.2f}) · Floor Alert {floor_str}"

        return AccountExecutionPlan(
            account_id=account_pos.account_id,
            account_number=account_pos.account_number,
            tax_treatment=account_pos.tax_treatment,
            quantity=account_pos.quantity,
            avg_cost=account_pos.avg_cost,
            basis=account_pos.basis,
            gain_pct=gain_pct,
            priority=core_eval.priority,
            status_badge=core_eval.status_badge,
            rule_name=core_eval.rule_name,
            order_type="PRICE ALERT",
            trigger_price=core_eval.trigger_price,
            bounce_target_price=pass2.bounce_target_price,
            trailing_stop_pct=None,
            trailing_stop_dollars=None,
            recommended_order_summary=summary,
            position_plan=f"{core_eval.position_plan}{rs_context}",
        )

    # ---- MOMENTUM BUCKET ----
    # Pass 1 + Pass 2 override: Quality Breakdown + Technical Breakdown takes priority
    # even when an older account lot still sits at an unrealized gain.
    if (
        pass1.quality_grade == QUALITY_WEAK
        and pass2.posture in (POSTURE_WEAK, POSTURE_FALLING_KNIFE)
        and pass2.structural_floor is not None
        and pass2.structural_floor < live_price
    ):
        floor_price = pass2.structural_floor
        floor_dist_pct = ((live_price - floor_price) / live_price) * 100.0
        reasons_text = "; ".join(pass1.reasons) or "weak quality & broken trend"
        eff_bounce = pass2.bounce_target_price
        if eff_bounce is None:
            eff_bounce, _ = compute_bounce_target(live_price, technicals)
        fallback_summary = (
            f"Trim 50% on bounce {bounce_clause}; GTC Stop Floor at ${floor_price:,.2f} (-{floor_dist_pct:.1f}%)"
        )
        tp_order_type, tp_summary = _format_trader_plus_momentum_order(
            rule_name="MOMENTUM_QUALITY_BREAKDOWN",
            quantity=account_pos.quantity,
            live_price=live_price,
            trigger_price=floor_price,
            bounce_target_price=eff_bounce,
            trailing_stop_pct=None,
            fallback_order_type="DOWNSIDE PLAN",
            fallback_summary=fallback_summary,
        )
        gain_note = f" (Account P/L: {gain_pct:+.1f}%)" if gain_pct is not None else ""
        return AccountExecutionPlan(
            account_id=account_pos.account_id,
            account_number=account_pos.account_number,
            tax_treatment=account_pos.tax_treatment,
            quantity=account_pos.quantity,
            avg_cost=account_pos.avg_cost,
            basis=account_pos.basis,
            gain_pct=gain_pct,
            priority=PRIORITY_URGENT,
            status_badge="🛡️ Downside Action Plan",
            rule_name="MOMENTUM_QUALITY_BREAKDOWN",
            order_type=tp_order_type,
            trigger_price=floor_price,
            bounce_target_price=eff_bounce,
            trailing_stop_pct=None,
            trailing_stop_dollars=None,
            recommended_order_summary=tp_summary,
            position_plan=(
                f"Quality & technical breakdown ({reasons_text}){gain_note}. "
                f"Consider trimming 50% on a bounce {bounce_clause} and placing a firm GTC Stop at "
                f"${floor_price:,.2f} ({pass2.structural_floor_label}, -{floor_dist_pct:.1f}% from here)."
            ),
        )

    mom_eval = evaluate_momentum_position(
        symbol=sym,
        live_price=live_price,
        avg_cost=account_pos.avg_cost,
        technicals=technicals,
        quant_rating_result=quant_rating_result,
        is_leveraged=is_leveraged,
        conviction=pass1.conviction,
        pass1=pass1,
    )
    eff_bounce = pass2.bounce_target_price
    if eff_bounce is None and mom_eval.rule_name == "MOMENTUM_DOWNSIDE_PLAN":
        eff_bounce, _ = compute_bounce_target(live_price, technicals)
    tp_order_type, tp_summary = _format_trader_plus_momentum_order(
        rule_name=mom_eval.rule_name,
        quantity=account_pos.quantity,
        live_price=live_price,
        trigger_price=mom_eval.trigger_price,
        bounce_target_price=eff_bounce,
        trailing_stop_pct=mom_eval.trailing_stop_pct,
        fallback_order_type=mom_eval.order_type,
        fallback_summary=mom_eval.recommended_order_summary,
    )
    return AccountExecutionPlan(
        account_id=account_pos.account_id,
        account_number=account_pos.account_number,
        tax_treatment=account_pos.tax_treatment,
        quantity=account_pos.quantity,
        avg_cost=account_pos.avg_cost,
        basis=account_pos.basis,
        gain_pct=gain_pct,
        priority=mom_eval.priority,
        status_badge=mom_eval.status_badge,
        rule_name=mom_eval.rule_name,
        order_type=tp_order_type,
        trigger_price=mom_eval.trigger_price,
        bounce_target_price=eff_bounce,
        trailing_stop_pct=mom_eval.trailing_stop_pct,
        trailing_stop_dollars=mom_eval.trailing_stop_dollars,
        recommended_order_summary=tp_summary,
        position_plan=f"{mom_eval.position_plan}{rs_context}",
        leash_label=mom_eval.leash_label,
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
                    has_notes = bool(existing.notes and existing.notes.strip())
                    has_conviction = existing.conviction_score is not None
                    if has_notes or has_conviction:
                        existing.category = BUCKET_UNASSIGNED
                        existing.thesis_status = None
                        existing.thesis_guardrail_price = None
                        existing.thesis_decided_at = None
                    else:
                        self.session.delete(existing)
            else:
                bind = self.session.get_bind()
                dialect_name = bind.dialect.name if bind is not None else "postgresql"
                insert_fn = sqlite_insert if dialect_name == "sqlite" else pg_insert
                values_dict: Dict[str, object] = {
                    "user_id": user_id,
                    "symbol": sym,
                    "category": category,
                }
                stmt = insert_fn(UserTickerSettings).values(**values_dict)
                update_cols: Dict[str, object] = {"category": stmt.excluded.category}
                if category != BUCKET_CORE:
                    update_cols["thesis_status"] = None
                    update_cols["thesis_guardrail_price"] = None
                    update_cols["thesis_decided_at"] = None
                upsert_stmt = stmt.on_conflict_do_update(
                    index_elements=["user_id", "symbol"],
                    set_=update_cols,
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
                        if (existing.notes and existing.notes.strip()) or existing.conviction_score is not None:
                            existing.category = BUCKET_UNASSIGNED
                            existing.thesis_status = None
                            existing.thesis_guardrail_price = None
                            existing.thesis_decided_at = None
                        else:
                            self.session.delete(existing)
                else:
                    stmt = insert_fn(UserTickerSettings).values(
                        user_id=user_id,
                        symbol=sym,
                        category=category,
                    )
                    update_cols = {"category": stmt.excluded.category}
                    if category != BUCKET_CORE:
                        update_cols["thesis_status"] = None
                        update_cols["thesis_guardrail_price"] = None
                        update_cols["thesis_decided_at"] = None
                    self.session.execute(
                        stmt.on_conflict_do_update(
                            index_elements=["user_id", "symbol"],
                            set_=update_cols,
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

    def get_all_user_notes(self, user_id: int) -> Dict[str, str]:
        """Return `{UPPER_SYMBOL: notes}` for all rows with non-empty personal notes."""
        rows = self.session.execute(
            select(UserTickerSettings.symbol, UserTickerSettings.notes).where(
                UserTickerSettings.user_id == user_id,
                UserTickerSettings.notes.is_not(None),
            )
        ).fetchall()
        return {
            (r.symbol or "").strip().upper(): (r.notes or "").strip()
            for r in rows
            if r.symbol and r.notes and r.notes.strip()
        }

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
                if (
                    cleaned_notes is None
                    and existing.category == BUCKET_UNASSIGNED
                    and existing.conviction_score is None
                ):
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

    def get_user_conviction(
        self,
        user_id: int,
        symbol: str,
        as_of_utc: Optional[datetime] = None,
    ) -> UserConvictionResult:
        """Return fail-closed 30-day expiring conviction for `(user_id, symbol)`."""
        sym = (symbol or "").strip().upper()
        if not sym:
            return build_user_conviction(None, None, as_of_utc=as_of_utc)
        row = self.session.execute(
            select(UserTickerSettings).where(
                UserTickerSettings.user_id == user_id,
                UserTickerSettings.symbol == sym,
            )
        ).scalar_one_or_none()
        if row is None:
            return build_user_conviction(None, None, as_of_utc=as_of_utc)
        return build_user_conviction(row.conviction_score, row.conviction_updated_at, as_of_utc=as_of_utc)

    def get_all_user_convictions(
        self,
        user_id: int,
        as_of_utc: Optional[datetime] = None,
    ) -> Dict[str, UserConvictionResult]:
        """Return `{UPPER_SYMBOL: UserConvictionResult}` for all rows with a conviction set."""
        rows = self.session.execute(
            select(UserTickerSettings).where(
                UserTickerSettings.user_id == user_id,
                UserTickerSettings.conviction_score.is_not(None),
            )
        ).scalars().all()
        return {
            (r.symbol or "").strip().upper(): build_user_conviction(
                r.conviction_score,
                r.conviction_updated_at,
                as_of_utc=as_of_utc,
            )
            for r in rows
            if r.symbol
        }

    def set_user_conviction(
        self,
        user_id: int,
        symbol: str,
        score: Optional[int],
        now_utc: Optional[datetime] = None,
    ) -> None:
        """Upsert or clear optional user conviction (1–5) with UTC timestamp."""
        sym = (symbol or "").strip().upper()
        if not sym:
            raise ValueError("Symbol cannot be empty.")
        if score is not None and score not in CONVICTION_LABELS:
            raise ValueError(f"Conviction score must be between 1 and 5 (got {score}).")

        ts = ensure_utc(now_utc or datetime.now(timezone.utc)) if score is not None else None
        try:
            existing = self.session.execute(
                select(UserTickerSettings).where(
                    UserTickerSettings.user_id == user_id,
                    UserTickerSettings.symbol == sym,
                )
            ).scalar_one_or_none()

            if existing is not None:
                if (
                    score is None
                    and existing.category == BUCKET_UNASSIGNED
                    and not (existing.notes and existing.notes.strip())
                ):
                    self.session.delete(existing)
                else:
                    existing.conviction_score = score
                    existing.conviction_updated_at = ts
            elif score is not None:
                self.session.add(
                    UserTickerSettings(
                        user_id=user_id,
                        symbol=sym,
                        category=BUCKET_UNASSIGNED,
                        conviction_score=score,
                        conviction_updated_at=ts,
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

    def get_active_account_acknowledgements(
        self,
        user_id: int,
        bucket: str,
    ) -> Dict[Tuple[str, Optional[int]], RecommendationActions]:
        """
        Return the most recent active RecommendationActions row keyed by
        `(UPPER_SYMBOL, account_id)` for independent per-account order tracking.
        """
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
        latest_by_key: Dict[Tuple[str, Optional[int]], RecommendationActions] = {}
        for row in rows:
            sym = (row.symbol or "").strip().upper()
            key = (sym, row.account_id)
            if sym and key not in latest_by_key:
                latest_by_key[key] = row
        return latest_by_key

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
        account_id: Optional[int] = None,
    ) -> RecommendationActions:
        """
        Persist a Review / Order Placed acknowledgement and supersede any prior active row
        for the same `(user_id, symbol, bucket, account_id)`.
        """
        sym = (symbol or "").strip().upper()
        ts = ensure_utc(now_utc or datetime.now(timezone.utc))
        expires_at = ts + timedelta(days=snooze_days) if snooze_days is not None else None

        try:
            acct_filter = (
                RecommendationActions.account_id == account_id
                if account_id is not None
                else RecommendationActions.account_id.is_(None)
            )
            self.session.execute(
                update(RecommendationActions)
                .where(
                    RecommendationActions.user_id == user_id,
                    RecommendationActions.symbol == sym,
                    RecommendationActions.bucket == bucket,
                    acct_filter,
                    RecommendationActions.is_active.is_(True),
                )
                .values(is_active=False)
            )
            rec = RecommendationActions(
                user_id=user_id,
                symbol=sym,
                account_id=account_id,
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

    def clear_acknowledged_action(
        self,
        user_id: int,
        symbol: str,
        bucket: str,
        account_id: Optional[int] = None,
    ) -> None:
        """
        Unmark/clear active review/order acknowledgements for `(user_id, symbol, bucket)`.
        When `account_id` is provided, clears only that account's acknowledgement;
        when `account_id` is None, clears all active acknowledgements for that symbol.
        """
        sym = (symbol or "").strip().upper()
        try:
            conditions = [
                RecommendationActions.user_id == user_id,
                RecommendationActions.symbol == sym,
                RecommendationActions.bucket == bucket,
                RecommendationActions.is_active.is_(True),
            ]
            if account_id is not None:
                conditions.append(RecommendationActions.account_id == account_id)
            self.session.execute(
                update(RecommendationActions)
                .where(*conditions)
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

    # ------------------------------------------------------------------
    # Bulk Convictions & Core Thesis Review Decisions (Bundle A)
    # ------------------------------------------------------------------

    def bulk_set_user_convictions(
        self,
        user_id: int,
        convictions: Dict[str, Optional[int]],
        now_utc: Optional[datetime] = None,
    ) -> int:
        """
        Atomically upsert or clear multiple `(symbol -> score | None)` convictions for `user_id`.
        Passing `None` clears the conviction back to `NULL` ('Not Rated').
        """
        updated = 0
        ts = ensure_utc(now_utc or datetime.now(timezone.utc))
        try:
            for raw_sym, score in convictions.items():
                sym = (raw_sym or "").strip().upper()
                if not sym:
                    continue
                if score is not None and score not in CONVICTION_LABELS:
                    raise ValueError(f"Conviction score must be 1–5 or None (got {score} for {sym}).")

                existing = self.session.execute(
                    select(UserTickerSettings).where(
                        UserTickerSettings.user_id == user_id,
                        UserTickerSettings.symbol == sym,
                    )
                ).scalar_one_or_none()

                if existing is not None:
                    if (
                        score is None
                        and existing.category == BUCKET_UNASSIGNED
                        and not (existing.notes and existing.notes.strip())
                        and existing.thesis_status is None
                    ):
                        self.session.delete(existing)
                    else:
                        existing.conviction_score = score
                        existing.conviction_updated_at = ts if score is not None else None
                elif score is not None:
                    self.session.add(
                        UserTickerSettings(
                            user_id=user_id,
                            symbol=sym,
                            category=BUCKET_UNASSIGNED,
                            conviction_score=score,
                            conviction_updated_at=ts,
                        )
                    )
                updated += 1
            self.session.commit()
            return updated
        except Exception:
            self.session.rollback()
            raise

    def get_all_user_thesis_decisions(
        self,
        user_id: int,
    ) -> Dict[str, Tuple[Optional[str], Optional[float], Optional[datetime]]]:
        """Return `{UPPER_SYMBOL: (thesis_status, thesis_guardrail_price, thesis_decided_at)}`."""
        rows = self.session.execute(
            select(UserTickerSettings).where(
                UserTickerSettings.user_id == user_id,
                UserTickerSettings.thesis_status.is_not(None),
            )
        ).scalars().all()
        return {
            (r.symbol or "").strip().upper(): (
                r.thesis_status,
                r.thesis_guardrail_price,
                r.thesis_decided_at,
            )
            for r in rows
            if r.symbol
        }

    def set_user_thesis_decision(
        self,
        user_id: int,
        symbol: str,
        thesis_status: Optional[str],
        guardrail_price: Optional[float] = None,
        now_utc: Optional[datetime] = None,
    ) -> None:
        """Persist or clear an explicit Core Thesis Review decision ('INTACT', 'EXIT_PLAN', or None)."""
        sym = (symbol or "").strip().upper()
        if not sym:
            raise ValueError("Symbol cannot be empty.")
        clean_status = (thesis_status or "").strip().upper() or None
        if clean_status is not None and clean_status not in (THESIS_INTACT, THESIS_HOLD_ONLY, THESIS_EXIT_PLAN):
            raise ValueError(f"Unsupported thesis_status '{thesis_status}'.")

        ts = ensure_utc(now_utc or datetime.now(timezone.utc)) if clean_status is not None else None
        g_price = (
            float(guardrail_price)
            if (clean_status in (THESIS_INTACT, THESIS_HOLD_ONLY) and guardrail_price is not None and guardrail_price > 0)
            else None
        )

        try:
            existing = self.session.execute(
                select(UserTickerSettings).where(
                    UserTickerSettings.user_id == user_id,
                    UserTickerSettings.symbol == sym,
                )
            ).scalar_one_or_none()

            if existing is not None:
                if (
                    clean_status is None
                    and existing.category == BUCKET_UNASSIGNED
                    and existing.conviction_score is None
                    and not (existing.notes and existing.notes.strip())
                ):
                    self.session.delete(existing)
                else:
                    existing.thesis_status = clean_status
                    existing.thesis_guardrail_price = g_price
                    existing.thesis_decided_at = ts
            elif clean_status is not None:
                self.session.add(
                    UserTickerSettings(
                        user_id=user_id,
                        symbol=sym,
                        category=BUCKET_CORE,
                        thesis_status=clean_status,
                        thesis_guardrail_price=g_price,
                        thesis_decided_at=ts,
                    )
                )
            self.session.commit()
        except Exception:
            self.session.rollback()
            raise

    def clear_user_thesis_decision(self, user_id: int, symbol: str) -> None:
        """Reset any saved Core Thesis Review decision for `(user_id, symbol)`."""
        self.set_user_thesis_decision(user_id=user_id, symbol=symbol, thesis_status=None)

    # ------------------------------------------------------------------
    # After-Hours Gameplan Checklist CRUD (Per-User, Persisted in Postgres)
    # ------------------------------------------------------------------

    def get_active_gameplan_items(self, user_id: int) -> List[UserGameplanItems]:
        """Return active (uncompleted) After-Hours Gameplan checklist items for `user_id`."""
        stmt = (
            select(UserGameplanItems)
            .where(
                UserGameplanItems.user_id == user_id,
                UserGameplanItems.is_completed.is_(False),
            )
            .order_by(UserGameplanItems.sort_order.asc(), UserGameplanItems.created_at.asc(), UserGameplanItems.id.asc())
        )
        return list(self.session.execute(stmt).scalars().all())

    def add_gameplan_item(
        self,
        user_id: int,
        text: str,
        symbol: Optional[str] = None,
    ) -> UserGameplanItems:
        """Append a new item to the user's After-Hours Gameplan checklist."""
        clean_text = (text or "").strip()
        if not clean_text:
            raise ValueError("Gameplan item text cannot be empty.")
        clean_sym = (symbol or "").strip().upper()[:20] or None

        try:
            existing_orders = self.session.execute(
                select(UserGameplanItems.sort_order).where(
                    UserGameplanItems.user_id == user_id,
                    UserGameplanItems.is_completed.is_(False),
                )
            ).scalars().all()
            next_order = (max(existing_orders) + 1) if existing_orders else 0

            item = UserGameplanItems(
                user_id=user_id,
                text=clean_text,
                symbol=clean_sym,
                sort_order=next_order,
                is_completed=False,
            )
            self.session.add(item)
            self.session.commit()
            self.session.refresh(item)
            return item
        except Exception:
            self.session.rollback()
            raise

    def complete_gameplan_item(
        self,
        user_id: int,
        item_id: int,
        now_utc: Optional[datetime] = None,
    ) -> bool:
        """Mark a gameplan item completed (hiding it from the active checklist). Strictly scoped by `user_id`."""
        ts = ensure_utc(now_utc or datetime.now(timezone.utc))
        try:
            item = self.session.execute(
                select(UserGameplanItems).where(
                    UserGameplanItems.id == item_id,
                    UserGameplanItems.user_id == user_id,
                )
            ).scalar_one_or_none()
            if item is None:
                return False
            item.is_completed = True
            item.completed_at = ts
            self.session.commit()
            return True
        except Exception:
            self.session.rollback()
            raise

    def delete_gameplan_item(self, user_id: int, item_id: int) -> bool:
        """Permanently delete a gameplan item strictly scoped by `user_id`."""
        try:
            res = self.session.execute(
                delete(UserGameplanItems).where(
                    UserGameplanItems.id == item_id,
                    UserGameplanItems.user_id == user_id,
                )
            )
            self.session.commit()
            return bool(res.rowcount and res.rowcount > 0)
        except Exception:
            self.session.rollback()
            raise

    # ------------------------------------------------------------------
    # Personal Watchlist CRUD (Reuses existing `user_target_watchlists`)
    # ------------------------------------------------------------------

    def get_user_watchlist(self, user_id: int) -> List[UserTargetWatchlists]:
        """Return active monitored watchlist rows for `user_id`, sorted by symbol."""
        stmt = (
            select(UserTargetWatchlists)
            .where(
                UserTargetWatchlists.user_id == user_id,
                UserTargetWatchlists.is_monitored.is_(True),
            )
            .order_by(UserTargetWatchlists.symbol.asc())
        )
        return list(self.session.execute(stmt).scalars().all())

    def get_user_watchlist_targets(
        self,
        user_id: int,
    ) -> Dict[str, Tuple[Optional[float], Optional[float]]]:
        """Return `{SYMBOL: (custom_buy_target, custom_breakout_target)}` for active watchlist rows."""
        rows = self.get_user_watchlist(user_id)
        out: Dict[str, Tuple[Optional[float], Optional[float]]] = {}
        for r in rows:
            sym = (r.symbol or "").strip().upper()
            if not sym:
                continue
            c_buy = (
                float(r.custom_buy_target)
                if (r.custom_buy_target is not None and float(r.custom_buy_target) > 0)
                else None
            )
            c_brk = (
                float(r.custom_breakout_target)
                if (r.custom_breakout_target is not None and float(r.custom_breakout_target) > 0)
                else None
            )
            out[sym] = (c_buy, c_brk)
        return out

    def get_user_watchlist_map(self, user_id: int) -> Dict[str, Optional[float]]:
        """Return `{SYMBOL: custom_buy_target}` for all active monitored watchlist entries."""
        targets = self.get_user_watchlist_targets(user_id)
        return {sym: pair[0] for sym, pair in targets.items()}

    def is_in_watchlist(self, user_id: int, symbol: str) -> bool:
        """Check whether `symbol` is actively on `user_id`'s watchlist."""
        sym = (symbol or "").strip().upper()[:20]
        if not sym:
            return False
        row = self.session.execute(
            select(UserTargetWatchlists.id).where(
                UserTargetWatchlists.user_id == user_id,
                UserTargetWatchlists.symbol == sym,
                UserTargetWatchlists.is_monitored.is_(True),
            )
        ).first()
        return row is not None

    def add_to_watchlist(
        self,
        user_id: int,
        symbol: str,
        custom_buy_target: Optional[float] = None,
        custom_breakout_target: Optional[float] = None,
    ) -> UserTargetWatchlists:
        """Idempotently add or update `symbol` on `user_id`'s watchlist."""
        sym = (symbol or "").strip().upper()[:20]
        if not sym:
            raise ValueError("Symbol cannot be empty.")
        clean_buy: Optional[float] = None
        if custom_buy_target is not None:
            t_val = float(custom_buy_target)
            if t_val > 0 and math.isfinite(t_val):
                clean_buy = round(t_val, 4)
        clean_brk: Optional[float] = None
        if custom_breakout_target is not None:
            b_val = float(custom_breakout_target)
            if b_val > 0 and math.isfinite(b_val):
                clean_brk = round(b_val, 4)

        try:
            existing = self.session.execute(
                select(UserTargetWatchlists).where(
                    UserTargetWatchlists.user_id == user_id,
                    UserTargetWatchlists.symbol == sym,
                )
            ).scalars().first()
            if existing is not None:
                existing.is_monitored = True
                if custom_buy_target is not None:
                    existing.custom_buy_target = clean_buy
                if custom_breakout_target is not None:
                    existing.custom_breakout_target = clean_brk
                self.session.commit()
                self.session.refresh(existing)
                return existing

            row = UserTargetWatchlists(
                user_id=user_id,
                symbol=sym,
                custom_buy_target=clean_buy,
                custom_breakout_target=clean_brk,
                is_monitored=True,
            )
            self.session.add(row)
            self.session.commit()
            self.session.refresh(row)
            return row
        except Exception:
            self.session.rollback()
            raise

    def update_watchlist_targets(
        self,
        user_id: int,
        symbol: str,
        custom_buy_target: Optional[float] = None,
        custom_breakout_target: Optional[float] = None,
    ) -> UserTargetWatchlists:
        """
        Explicitly set or clear (`None` = Reset to Auto) manual Pullback and Breakout
        entry targets for `symbol` on `user_id`'s watchlist.
        """
        sym = (symbol or "").strip().upper()[:20]
        if not sym:
            raise ValueError("Symbol cannot be empty.")
        clean_buy: Optional[float] = None
        if custom_buy_target is not None:
            v = float(custom_buy_target)
            if v > 0 and math.isfinite(v):
                clean_buy = round(v, 4)
        clean_brk: Optional[float] = None
        if custom_breakout_target is not None:
            v = float(custom_breakout_target)
            if v > 0 and math.isfinite(v):
                clean_brk = round(v, 4)

        try:
            existing = self.session.execute(
                select(UserTargetWatchlists).where(
                    UserTargetWatchlists.user_id == user_id,
                    UserTargetWatchlists.symbol == sym,
                )
            ).scalars().first()
            if existing is None:
                existing = UserTargetWatchlists(
                    user_id=user_id,
                    symbol=sym,
                    custom_buy_target=clean_buy,
                    custom_breakout_target=clean_brk,
                    is_monitored=True,
                )
                self.session.add(existing)
            else:
                existing.is_monitored = True
                existing.custom_buy_target = clean_buy
                existing.custom_breakout_target = clean_brk
            self.session.commit()
            self.session.refresh(existing)
            return existing
        except Exception:
            self.session.rollback()
            raise

    def remove_from_watchlist(self, user_id: int, symbol: str) -> bool:
        """Remove `symbol` from `user_id`'s active watchlist (strictly per-user)."""
        sym = (symbol or "").strip().upper()[:20]
        if not sym:
            return False
        try:
            res = self.session.execute(
                delete(UserTargetWatchlists).where(
                    UserTargetWatchlists.user_id == user_id,
                    UserTargetWatchlists.symbol == sym,
                )
            )
            self.session.commit()
            return bool(res.rowcount and res.rowcount > 0)
        except Exception:
            self.session.rollback()
            raise
