"""
Part 3: S&P 500 Market Breadth Oscillator & Contextual Recovery Confidence Service.

Architecture:
- Pure calculation layer (100% offline-testable, zero network/DB side effects):
  - S&P Short-Range Oscillator (MarketEdge / Cramer Proxy %) with self-centering
    50-day SPY RSI regime baseline (>= +4% Overbought, <= -4% Oversold).
  - S&P 500 McClellan Oscillator + Daily Advances / Declines & RANA.
  - Bonus Breadth Metrics from the same 1-year S&P 500 scan:
    % of S&P 500 > 50-Day SMA and % of S&P 500 > 200-Day SMA.
  - Daily Institutional Tape Gauges: SPY Time-of-Day RVOL (EST/EDT-aware with
    20-day daily volume fallback) and SPY Closing Range Position (%).
  - Contextual Recovery Confidence Score (0-100 & 7 weighted checks): computed on
    every scan, but activated in the UI only during stressed/oversold regimes
    (SPY < 50-Day SMA, VIX >= 20, or Oscillator <= -4% within last 10 trading days).
- Ingestion & Persistence layer:
  - Loads S&P 500 constituents from Wikipedia via pd.read_html (lxml) with an
    embedded static S&P 500 fallback list if Wikipedia is unreachable.
  - Downloads macro anchors (SPY, ^VIX, IWM 1y + SPY 1mo/5m) first, then polls
    S&P 500 constituents in polite 100-ticker chunks with straggler retries.
  - Persists typed snapshots in `market_breadth_snapshots` and upserts daily
    time-series rows by `bar_date` into `market_breadth_daily` atomically.
  - Enforces a shared 15-minute cooldown and 2-trading-day fail-closed staleness
    window in US Eastern Time.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
import logging
import math
import time
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

import numpy as np
import pandas as pd
from sqlalchemy import delete, desc, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

try:
    import yfinance as yf
    _yfinance_available = True
except ImportError:
    yf = None  # type: ignore
    _yfinance_available = False

from market_data_service import EASTERN_TZ, ensure_utc, format_et_timestamp
from models import MarketBreadthDaily, MarketBreadthSnapshots

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Tunable Constants
# ---------------------------------------------------------------------------

WIKIPEDIA_SP500_URL: str = "https://en.wikipedia.org/wiki/List_of_S%26P_500_companies"
BREADTH_SCAN_PERIOD: str = "1y"
BREADTH_HISTORY_DAYS: int = 90
BREADTH_SCAN_COOLDOWN_MINUTES: int = 15
BREADTH_MAX_STALE_TRADING_DAYS: int = 2
BREADTH_MIN_CONSTITUENTS: int = 350
BREADTH_SNAPSHOT_RETENTION_ROWS: int = 30

CHUNK_SIZE: int = 100
CHUNK_PAUSE_SECONDS: float = 1.5

# Contrarian oscillator thresholds
OSCILLATOR_OVERBOUGHT: float = 4.0
OSCILLATOR_OVERSOLD: float = -4.0

OSC_STATE_OVERSOLD: str = "OVERSOLD"
OSC_STATE_NEUTRAL: str = "NEUTRAL"
OSC_STATE_OVERBOUGHT: str = "OVERBOUGHT"

# Breadth % above SMA extreme thresholds
SMA50_WASHOUT_PCT: float = 20.0
SMA50_OVERHEATED_PCT: float = 80.0

# Institutional RVOL thresholds
RVOL_HIGH_THRESHOLD: float = 1.2
RVOL_LOW_THRESHOLD: float = 0.8

# Contextual Recovery Confidence activation thresholds
RECOVERY_VIX_THRESHOLD: float = 20.0
RECOVERY_OSC_LOOKBACK_DAYS: int = 10

# Embedded static S&P 500 fallback list (Yahoo-normalized, e.g., BRK-B, BF-B)
# Used automatically if Wikipedia is unreachable or changes HTML layout.
STATIC_SP500_FALLBACK: Tuple[str, ...] = (
    "A", "AAPL", "ABBV", "ABNB", "ABT", "ACGL", "ACN", "ADBE", "ADI", "ADM",
    "ADP", "ADSK", "AEE", "AEP", "AES", "AFL", "AIG", "AIZ", "AJG", "AKAM",
    "ALB", "ALGN", "ALL", "ALLE", "AMAT", "AMCR", "AMD", "AME", "AMGN", "AMP",
    "AMT", "AMZN", "ANET", "AON", "AOS", "APA", "APD", "APH", "APO", "APTV",
    "ARE", "ATO", "AVB", "AVGO", "AVY", "AWK", "AXON", "AXP", "AZO", "BA",
    "BAC", "BALL", "BAX", "BBY", "BDX", "BEN", "BF-B", "BG", "BIIB", "BK",
    "BKNG", "BKR", "BLDR", "BLK", "BMY", "BR", "BRK-B", "BRO", "BSX", "BWA",
    "BX", "BXP", "C", "CAG", "CAH", "CARR", "CAT", "CB", "CBOE", "CBRE",
    "CCI", "CCL", "CDNS", "CDW", "CE", "CEG", "CF", "CFG", "CHD", "CHRW",
    "CHTR", "CI", "CINF", "CL", "CLX", "CMCSA", "CME", "CMG", "CMI", "CMS",
    "CNC", "CNP", "COF", "COIN", "COO", "COP", "COR", "COST", "CPAY", "CPB",
    "CPRT", "CPT", "CRL", "CRM", "CRWD", "CSCO", "CSGP", "CSX", "CTAS", "CTRA",
    "CTSH", "CTVA", "CVS", "CVX", "CZR", "D", "DAL", "DASH", "DAY", "DD",
    "DDOG", "DE", "DECK", "DELL", "DG", "DGX", "DHI", "DHR", "DIS", "DLR",
    "DLTR", "DOC", "DOV", "DOW", "DPZ", "DRI", "DTE", "DUK", "DVA", "DVN",
    "DXCM", "EA", "EBAY", "ECL", "ED", "EFX", "EG", "EIX", "EL", "ELV",
    "EMN", "EMR", "ENPH", "EOG", "EPAM", "EQIX", "EQR", "EQT", "ERIE", "ES",
    "ESS", "ETN", "ETR", "EVRG", "EW", "EXC", "EXE", "EXPD", "EXPE", "EXR",
    "F", "FANG", "FAST", "FCX", "FDS", "FDX", "FE", "FFIV", "FI", "FICO",
    "FIS", "FITB", "FMC", "FOX", "FOXA", "FRT", "FSLR", "FTNT", "FTV", "GD",
    "GDDY", "GE", "GEHC", "GEN", "GEV", "GILD", "GIS", "GL", "GLW", "GM",
    "GNRC", "GOOG", "GOOGL", "GPC", "GPN", "GRMN", "GS", "GWW", "HAL", "HAS",
    "HBAN", "HCA", "HD", "HIG", "HII", "HLT", "HOLX", "HON", "HPE", "HPQ",
    "HRL", "HSIC", "HST", "HSY", "HUBB", "HUM", "HWM", "IBM", "ICE", "IDXX",
    "IEX", "IFF", "INCY", "INTC", "INTU", "INVH", "IP", "IPG", "IQV", "IR",
    "IRM", "ISRG", "IT", "ITW", "IVZ", "J", "JBHT", "JBL", "JCI", "JKHY",
    "JNJ", "JPM", "K", "KDP", "KEY", "KEYS", "KHC", "KIM", "KKR", "KLAC",
    "KMB", "KMI", "KMX", "KO", "KR", "KVUE", "L", "LDOS", "LEN", "LH",
    "LHX", "LII", "LIN", "LKQ", "LLY", "LMT", "LNT", "LOW", "LRCX", "LULU",
    "LUV", "LVS", "LW", "LYB", "LYV", "MA", "MAA", "MAR", "MAS", "MCD",
    "MCHP", "MCK", "MCO", "MDLZ", "MDT", "MET", "META", "MGM", "MHK", "MKC",
    "MKTX", "MLM", "MMC", "MMM", "MNST", "MO", "MOH", "MOS", "MPC", "MPWR",
    "MRK", "MRNA", "MS", "MSCI", "MSFT", "MSI", "MTB", "MTCH", "MTD", "MU",
    "NCLH", "NDAQ", "NDSN", "NEE", "NEM", "NFLX", "NI", "NKE", "NOC", "NOW",
    "NRG", "NSC", "NTAP", "NTRS", "NUE", "NVDA", "NVR", "NWS", "NWSA", "NXPI",
    "O", "ODFL", "OKE", "OMC", "ON", "ORCL", "ORLY", "OTIS", "OXY", "PANW",
    "PARA", "PAYC", "PAYX", "PCAR", "PCG", "PEG", "PEP", "PFE", "PFG", "PG",
    "PGR", "PH", "PHM", "PKG", "PLD", "PLTR", "PM", "PNC", "PNR", "PNW",
    "PODD", "POOL", "PPG", "PPL", "PRU", "PSA", "PSX", "PTC", "PWR", "PYPL",
    "QCOM", "RCL", "REG", "REGN", "RF", "RJF", "RL", "RMD", "ROK", "ROL",
    "ROP", "ROST", "RSG", "RTX", "RVTY", "SBAC", "SBUX", "SCHW", "SHW", "SJM",
    "SLB", "SMCI", "SNA", "SNPS", "SO", "SOLV", "SPG", "SPGI", "SRE", "STE",
    "STLD", "STT", "STX", "STZ", "SW", "SWK", "SWKS", "SYF", "SYK", "SYY",
    "T", "TAP", "TDG", "TDY", "TECH", "TEL", "TER", "TFC", "TGT", "TJX",
    "TKO", "TMO", "TMUS", "TPL", "TPR", "TRGP", "TRMB", "TROW", "TRV", "TSCO",
    "TSLA", "TSN", "TT", "TTWO", "TXN", "TXT", "TYL", "UAL", "UBER", "UDR",
    "UHS", "ULTA", "UNH", "UNP", "UPS", "URI", "USB", "V", "VICI", "VLO",
    "VLTO", "VMC", "VRSK", "VRSN", "VRTX", "VST", "VTR", "VTRS", "VZ", "WAB",
    "WAT", "WBA", "WBD", "WDAY", "WDC", "WEC", "WELL", "WFC", "WM", "WMB",
    "WMT", "WRB", "WSM", "WST", "WTW", "WY", "WYNN", "XEL", "XOM", "XYL",
    "YUM", "ZBH", "ZBRA", "ZTS",
)


# ---------------------------------------------------------------------------
# Immutable Data Transfer Objects
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class RecoveryCheckItem:
    """Single weighted check within the 0-100 Recovery Confidence Scorecard."""

    name: str
    status: str  # MET, PARTIAL, NOT MET
    points: int
    max_points: int
    detail: str

    def to_dict(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "status": self.status,
            "points": int(self.points),
            "max_points": int(self.max_points),
            "detail": self.detail,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "RecoveryCheckItem":
        return cls(
            name=str(data.get("name", "")),
            status=str(data.get("status", "NOT MET")),
            points=int(data.get("points", 0)),
            max_points=int(data.get("max_points", 0)),
            detail=str(data.get("detail", "")),
        )


@dataclass(frozen=True)
class RecoveryScorecard:
    """Contextual Recovery Confidence Score (active only during stressed/oversold regimes)."""

    is_active: bool
    activation_reasons: Tuple[str, ...]
    total_score: int
    verdict: str
    tone: str  # good, warn, urgent, standby
    checks: Tuple[RecoveryCheckItem, ...] = field(default_factory=tuple)


@dataclass(frozen=True)
class BreadthHistoryPoint:
    """One trading day in the 90-day breadth history."""

    bar_date: date
    cramer_proxy_pct: Optional[float]
    mcclellan_osc: Optional[float]
    rana: Optional[float]
    advances: Optional[int]
    declines: Optional[int]
    pct_above_50sma: Optional[float]
    pct_above_200sma: Optional[float]


@dataclass(frozen=True)
class MarketBreadthSnapshot:
    """Complete fail-closed Market Breadth snapshot read from Postgres (0 API calls)."""

    is_available: bool
    is_stale: bool
    scanned_at: Optional[datetime]
    latest_bar_date: Optional[date]
    constituents_scanned: int
    constituents_requested: int
    cramer_proxy_pct: Optional[float]
    oscillator_state: str
    oscillator_label: str
    oscillator_tone: str  # oversold, neutral, overbought, stale
    mcclellan_osc: Optional[float]
    rana: Optional[float]
    advances: Optional[int]
    declines: Optional[int]
    pct_above_50sma: Optional[float]
    pct_above_200sma: Optional[float]
    spy_rvol: Optional[float]
    spy_rvol_label: str
    spy_rvol_is_intraday: bool
    spy_rvol_cutoff_label: Optional[str]
    spy_close_range_pos: Optional[float]
    spy_close_range_label: str
    spy_ret_1d_pct: Optional[float]
    iwm_ret_1d_pct: Optional[float]
    vix_level: Optional[float]
    osc_10d_min: Optional[float]
    recovery: RecoveryScorecard
    history: Tuple[BreadthHistoryPoint, ...] = field(default_factory=tuple)
    stale_reason: Optional[str] = None

    @property
    def scanned_at_et_str(self) -> str:
        return format_et_timestamp(self.scanned_at)


@dataclass(frozen=True)
class BreadthScanResult:
    """Outcome of a manual or scheduled breadth scan invocation."""

    success: bool
    skipped_cooldown: bool
    cooldown_remaining_minutes: float
    message: str
    snapshot: Optional[MarketBreadthSnapshot] = None
    source_used: str = ""


# ---------------------------------------------------------------------------
# Pure Helpers & Classifiers
# ---------------------------------------------------------------------------

def _safe_float(val: Any) -> Optional[float]:
    if val is None or isinstance(val, bool):
        return None
    try:
        num = float(val)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(num):
        return None
    return num


def _normalize_date_index(obj: Any) -> Any:
    """Normalize a pandas Series or DataFrame DatetimeIndex to timezone-naive midnight dates."""
    if obj is None or len(obj) == 0:
        return obj
    copy = obj.copy()
    idx = pd.to_datetime(copy.index)
    if getattr(idx, "tz", None) is not None:
        idx = idx.tz_convert(EASTERN_TZ).tz_localize(None)
    copy.index = idx.normalize()
    copy = copy[~copy.index.duplicated(keep="last")].sort_index()
    return copy


def classify_oscillator_regime(cramer_proxy_pct: Optional[float]) -> Tuple[str, str, str]:
    """
    Classify the S&P Short-Range Oscillator using contrarian deployment semantics:
      <= -4.0% -> OVERSOLD   (🟢 Oversold,   tone='oversold')
      >= +4.0% -> OVERBOUGHT (🔴 Overbought, tone='overbought')
      else     -> NEUTRAL    (⚪ Neutral,    tone='neutral')
    """
    if cramer_proxy_pct is None or not math.isfinite(cramer_proxy_pct):
        return ("UNAVAILABLE", "Unavailable", "stale")
    if cramer_proxy_pct <= OSCILLATOR_OVERSOLD:
        return (OSC_STATE_OVERSOLD, "🟢 Oversold", "oversold")
    if cramer_proxy_pct >= OSCILLATOR_OVERBOUGHT:
        return (OSC_STATE_OVERBOUGHT, "🔴 Overbought", "overbought")
    return (OSC_STATE_NEUTRAL, "⚪ Neutral", "neutral")


def classify_sma50_breadth(pct_above_50sma: Optional[float]) -> str:
    """Classify % of S&P 500 stocks trading above their 50-day SMA."""
    if pct_above_50sma is None or not math.isfinite(pct_above_50sma):
        return "Unavailable"
    if pct_above_50sma < SMA50_WASHOUT_PCT:
        return "🟢 Washout (<20%)"
    if pct_above_50sma > SMA50_OVERHEATED_PCT:
        return "🔴 Overheated (>80%)"
    if pct_above_50sma >= 50.0:
        return "Healthy"
    return "🟡 Weak (<50%)"


def classify_spy_rvol(rvol: Optional[float]) -> str:
    """Classify SPY Relative Volume participation."""
    if rvol is None or not math.isfinite(rvol) or rvol <= 0:
        return "Unavailable"
    if rvol >= RVOL_HIGH_THRESHOLD:
        return "Institutional"
    if rvol < RVOL_LOW_THRESHOLD:
        return "Low Drift"
    return "Normal"


def classify_close_range_pos(range_pos: Optional[float]) -> str:
    """Classify SPY intraday / closing range position (0.0 to 1.0)."""
    if range_pos is None or not math.isfinite(range_pos):
        return "Unavailable"
    pct = range_pos * 100.0
    if pct >= 70.0:
        return f"Top {max(1, round(100.0 - pct))}% (Strong)"
    if pct <= 30.0:
        return f"Bottom {max(1, round(pct))}% (Fading)"
    return f"{pct:.0f}% of Range"


def count_elapsed_trading_days_et(
    scanned_at: datetime,
    now_utc: Optional[datetime] = None,
) -> int:
    """
    Count US weekday business days strictly elapsed between scan date (ET) and now (ET).
    Friday 4:15 PM ET -> Sat/Sun = 0 days, Monday = 1 day, Tuesday = 2 days, Wednesday = 3 days.
    """
    ref_utc = ensure_utc(now_utc) if now_utc is not None else datetime.now(timezone.utc)
    scan_et_date = ensure_utc(scanned_at).astimezone(EASTERN_TZ).date()
    now_et_date = ref_utc.astimezone(EASTERN_TZ).date()
    if now_et_date <= scan_et_date:
        return 0
    next_day = scan_et_date + timedelta(days=1)
    return int(len(pd.bdate_range(start=next_day, end=now_et_date)))


def is_breadth_stale(
    scanned_at: Optional[datetime],
    max_trading_days: int = BREADTH_MAX_STALE_TRADING_DAYS,
    now_utc: Optional[datetime] = None,
) -> Tuple[bool, Optional[str]]:
    """Return (is_stale, reason) using trading-day-aware Eastern Time staleness."""
    if scanned_at is None:
        return True, "No breadth scan has been run yet."
    elapsed = count_elapsed_trading_days_et(scanned_at, now_utc=now_utc)
    if elapsed > max_trading_days:
        return (
            True,
            f"Breadth scan is stale ({elapsed} trading days old; max {max_trading_days}). Click Run Breadth Scan.",
        )
    return False, None


def _empty_snapshot(
    is_stale: bool = False,
    scanned_at: Optional[datetime] = None,
    stale_reason: Optional[str] = None,
    history: Sequence[BreadthHistoryPoint] = (),
) -> MarketBreadthSnapshot:
    return MarketBreadthSnapshot(
        is_available=False,
        is_stale=is_stale,
        scanned_at=scanned_at,
        latest_bar_date=None,
        constituents_scanned=0,
        constituents_requested=0,
        cramer_proxy_pct=None,
        oscillator_state="UNAVAILABLE",
        oscillator_label="Unavailable",
        oscillator_tone="stale",
        mcclellan_osc=None,
        rana=None,
        advances=None,
        declines=None,
        pct_above_50sma=None,
        pct_above_200sma=None,
        spy_rvol=None,
        spy_rvol_label="Unavailable",
        spy_rvol_is_intraday=False,
        spy_rvol_cutoff_label=None,
        spy_close_range_pos=None,
        spy_close_range_label="Unavailable",
        spy_ret_1d_pct=None,
        iwm_ret_1d_pct=None,
        vix_level=None,
        osc_10d_min=None,
        recovery=RecoveryScorecard(
            is_active=False,
            activation_reasons=(),
            total_score=0,
            verdict="UNAVAILABLE",
            tone="standby",
            checks=(),
        ),
        history=tuple(history),
        stale_reason=stale_reason,
    )


# ---------------------------------------------------------------------------
# Constituent Loader (Wikipedia via pd.read_html + lxml, with Static Fallback)
# ---------------------------------------------------------------------------

def fetch_sp500_constituents(
    url: str = WIKIPEDIA_SP500_URL,
    min_expected: int = 450,
) -> Tuple[List[str], str]:
    """
    Fetch current S&P 500 ticker symbols from Wikipedia via pd.read_html (lxml),
    normalizing '.' to '-' for Yahoo Finance (e.g., BRK.B -> BRK-B).
    Automatically falls back to STATIC_SP500_FALLBACK on any HTTP/parse failure.
    """
    try:
        tables = pd.read_html(url, storage_options={"User-Agent": "Mozilla/5.0"})
        if not tables:
            raise ValueError("Wikipedia returned zero HTML tables.")
        first_table = tables[0]
        if "Symbol" not in first_table.columns:
            raise ValueError(f"Expected 'Symbol' column, found {list(first_table.columns)}")
        raw_symbols = (
            first_table["Symbol"]
            .dropna()
            .astype(str)
            .str.strip()
            .str.upper()
            .str.replace(".", "-", regex=False)
            .tolist()
        )
        deduped = list(dict.fromkeys(s for s in raw_symbols if s))
        if len(deduped) < min_expected:
            raise ValueError(
                f"Wikipedia returned only {len(deduped)} symbols (expected >= {min_expected})."
            )
        return deduped, "wikipedia"
    except Exception as exc:
        logger.warning(
            "Wikipedia S&P 500 constituent fetch failed (%s); using static fallback list (%d tickers).",
            exc,
            len(STATIC_SP500_FALLBACK),
        )
        return list(STATIC_SP500_FALLBACK), "static_fallback"


# ---------------------------------------------------------------------------
# Pure Calculation Engine
# ---------------------------------------------------------------------------

def compute_spy_rvol(
    spy_intraday_df: Optional[pd.DataFrame],
    spy_daily_vol: Optional[pd.Series],
) -> Tuple[Optional[float], bool, str]:
    """
    Compute SPY Time-of-Day Relative Volume (RVOL) from 5-minute intraday bars
    (cumulative volume through current ET time-of-day vs prior 20 trading days),
    gracefully falling back to 20-day average daily volume if intraday bars are absent.

    Returns:
        (rvol_ratio, is_intraday, cutoff_label)
    """
    if (
        spy_intraday_df is not None
        and not spy_intraday_df.empty
        and "Volume" in spy_intraday_df.columns
    ):
        try:
            df_in = spy_intraday_df.dropna(subset=["Volume"]).copy()
            if not df_in.empty:
                idx = pd.to_datetime(df_in.index)
                if getattr(idx, "tz", None) is None:
                    idx = idx.tz_localize(EASTERN_TZ)
                else:
                    idx = idx.tz_convert(EASTERN_TZ)
                df_in.index = idx

                cutoff_dt = idx[-1]
                cutoff_time = cutoff_dt.time()
                cutoff_label = cutoff_dt.strftime("%I:%M %p %Z").lstrip("0")

                same_time_bars = df_in[idx.time <= cutoff_time]
                cum_vol_by_day = same_time_bars["Volume"].groupby(
                    same_time_bars.index.date
                ).sum()

                if len(cum_vol_by_day) >= 2:
                    today_cum_vol = float(cum_vol_by_day.iloc[-1])
                    hist_avg_vol = float(cum_vol_by_day.iloc[:-1].tail(20).mean())
                    if math.isfinite(today_cum_vol) and math.isfinite(hist_avg_vol) and hist_avg_vol > 0:
                        return round(today_cum_vol / hist_avg_vol, 2), True, f"as of {cutoff_label}"
        except Exception as exc:
            logger.warning("Intraday SPY RVOL calculation failed (%s); falling back to daily volume.", exc)

    if spy_daily_vol is not None:
        clean_vol = spy_daily_vol.dropna()
        if len(clean_vol) >= 21:
            today_v = float(clean_vol.iloc[-1])
            avg_20d = float(clean_vol.iloc[-21:-1].mean())
            if math.isfinite(today_v) and math.isfinite(avg_20d) and avg_20d > 0:
                return round(today_v / avg_20d, 2), False, "20d daily fallback"

    return None, False, "Volume unavailable"


def evaluate_recovery_confidence(
    *,
    max_rana_3d: Optional[float],
    mcclellan_now: Optional[float],
    mcclellan_prev: Optional[float],
    mcclellan_5d_low: Optional[float],
    mcclellan_10d_low: Optional[float],
    vix_now: Optional[float],
    vix_prev: Optional[float],
    vix_5d_high: Optional[float],
    spy_close_now: Optional[float],
    spy_sma_50: Optional[float],
    spy_10d_low: Optional[float],
    spy_ret_1d_pct: Optional[float],
    iwm_ret_1d_pct: Optional[float],
    spy_close_range_pos: Optional[float],
    spy_rvol: Optional[float],
    spy_rvol_cutoff_label: Optional[str],
    osc_10d_min: Optional[float],
) -> RecoveryScorecard:
    """
    Evaluate the 7 weighted bottom-detection checks (0-100) AND determine
    contextual activation (active only during stressed / oversold regimes).
    """
    activation_reasons: List[str] = []
    if spy_close_now is not None and spy_sma_50 is not None and spy_close_now < spy_sma_50:
        activation_reasons.append(f"SPY below 50-Day SMA (${spy_close_now:,.2f} < ${spy_sma_50:,.2f})")
    if vix_now is not None and vix_now >= RECOVERY_VIX_THRESHOLD:
        activation_reasons.append(f"VIX elevated ({vix_now:.2f} ≥ {RECOVERY_VIX_THRESHOLD:.0f})")
    if osc_10d_min is not None and osc_10d_min <= OSCILLATOR_OVERSOLD:
        activation_reasons.append(
            f"Oscillator hit oversold ({osc_10d_min:+.2f}% ≤ {OSCILLATOR_OVERSOLD:.0f}% in last {RECOVERY_OSC_LOOKBACK_DAYS}d)"
        )

    is_active = len(activation_reasons) > 0
    checks: List[RecoveryCheckItem] = []
    total_score = 0

    # --- Check 1: Breadth Thrust (25 pts) ---
    if max_rana_3d is not None and max_rana_3d >= 600.0:
        pts, status = 25, "MET"
        detail = f"3-day peak RANA is {max_rana_3d:+.1f} (≥ +600 strong thrust)"
    elif max_rana_3d is not None and max_rana_3d >= 500.0:
        pts, status = 15, "PARTIAL"
        detail = f"3-day peak RANA is {max_rana_3d:+.1f} (+500 to +599 moderate thrust)"
    elif max_rana_3d is not None:
        pts, status = 0, "NOT MET"
        detail = f"3-day peak RANA is {max_rana_3d:+.1f} (needs ≥ +500)"
    else:
        pts, status = 0, "NOT MET"
        detail = "RANA data unavailable"
    total_score += pts
    checks.append(RecoveryCheckItem("Breadth Thrust (RANA)", status, pts, 25, detail))

    # --- Check 2: McClellan Momentum (20 pts) ---
    if mcclellan_now is not None and mcclellan_now > 0.0:
        pts, status = 20, "MET"
        detail = f"McClellan at {mcclellan_now:+.2f} (reclaimed 0 line)"
    elif (
        mcclellan_now is not None
        and mcclellan_prev is not None
        and mcclellan_5d_low is not None
        and mcclellan_now > mcclellan_prev
        and (mcclellan_now - mcclellan_5d_low) >= 10.0
    ):
        pts, status = 10, "PARTIAL"
        detail = f"McClellan at {mcclellan_now:+.2f} (hooking up +{mcclellan_now - mcclellan_5d_low:.1f} off 5d low)"
    elif mcclellan_now is not None:
        low_txt = f"{mcclellan_5d_low:+.2f}" if mcclellan_5d_low is not None else "—"
        pts, status = 0, "NOT MET"
        detail = f"McClellan at {mcclellan_now:+.2f} (still weak/falling; 5d low: {low_txt})"
    else:
        pts, status = 0, "NOT MET"
        detail = "McClellan Oscillator unavailable"
    total_score += pts
    checks.append(RecoveryCheckItem("McClellan Momentum", status, pts, 20, detail))

    # --- Check 3: VIX Cooling Down (15 pts) ---
    if (
        vix_now is not None
        and vix_prev is not None
        and vix_5d_high is not None
        and vix_5d_high > 0
    ):
        vix_drop = ((vix_5d_high - vix_now) / vix_5d_high) * 100.0
        if vix_now < vix_prev and vix_drop >= 5.0:
            pts, status = 15, "MET"
            detail = f"VIX at {vix_now:.2f} (down today, {vix_drop:.1f}% below 5d peak)"
        elif vix_now >= vix_prev:
            pts, status = 0, "NOT MET"
            detail = f"VIX rising today ({vix_prev:.2f} → {vix_now:.2f}; {vix_drop:.1f}% off 5d peak)"
        else:
            pts, status = 0, "NOT MET"
            detail = f"VIX at {vix_now:.2f} (only {vix_drop:.1f}% off 5d peak {vix_5d_high:.2f})"
    else:
        pts, status = 0, "NOT MET"
        detail = "VIX data unavailable"
    total_score += pts
    checks.append(RecoveryCheckItem("VIX Cooling Down", status, pts, 15, detail))

    # --- Check 4: Broad Leadership - Small Caps vs SPY (15 pts) ---
    if iwm_ret_1d_pct is not None and spy_ret_1d_pct is not None:
        if iwm_ret_1d_pct > 0.0 and iwm_ret_1d_pct > spy_ret_1d_pct:
            pts, status = 15, "MET"
            detail = f"IWM ({iwm_ret_1d_pct:+.2f}%) is green and leading SPY ({spy_ret_1d_pct:+.2f}%)"
        else:
            pts, status = 0, "NOT MET"
            detail = f"IWM ({iwm_ret_1d_pct:+.2f}%) vs SPY ({spy_ret_1d_pct:+.2f}%) — no small-cap leadership"
    else:
        pts, status = 0, "NOT MET"
        detail = "IWM/SPY daily return unavailable"
    total_score += pts
    checks.append(RecoveryCheckItem("Broad Leadership (IWM)", status, pts, 15, detail))

    # --- Check 5: Strong Intraday / Closing Action (10 pts) ---
    if spy_close_range_pos is not None and spy_ret_1d_pct is not None:
        if spy_close_range_pos >= 0.70 and spy_ret_1d_pct > 0.0:
            pts, status = 10, "MET"
            detail = f"SPY finishing in top {max(1, round((1.0 - spy_close_range_pos) * 100.0))}% of today's range"
        else:
            pts, status = 0, "NOT MET"
            detail = f"SPY at {spy_close_range_pos * 100.0:.0f}% of today's range (needs ≥ 70% on green day)"
    else:
        pts, status = 0, "NOT MET"
        detail = "SPY intraday range unavailable"
    total_score += pts
    checks.append(RecoveryCheckItem("Strong Close (SPY)", status, pts, 10, detail))

    # --- Check 6: Institutional Volume - Time-of-Day RVOL (10 pts) ---
    vol_desc = (
        f"{spy_rvol:.2f}x 20d RVOL ({spy_rvol_cutoff_label})"
        if (spy_rvol is not None and spy_rvol_cutoff_label)
        else (f"{spy_rvol:.2f}x 20d RVOL" if spy_rvol is not None else "RVOL unavailable")
    )
    if spy_ret_1d_pct is not None and spy_rvol is not None and spy_ret_1d_pct > 0.0 and spy_rvol >= 1.0:
        pts, status = 10, "MET"
        detail = f"Green day on {vol_desc}"
    else:
        ret_str = f"{spy_ret_1d_pct:+.2f}%" if spy_ret_1d_pct is not None else "—"
        pts, status = 0, "NOT MET"
        detail = f"SPY {ret_str} on {vol_desc}"
    total_score += pts
    checks.append(RecoveryCheckItem("Institutional Volume", status, pts, 10, detail))

    # --- Check 7: Bullish Divergence on Retest (5 pts) ---
    if (
        spy_close_now is not None
        and spy_10d_low is not None
        and mcclellan_now is not None
        and mcclellan_10d_low is not None
    ):
        near_price_low = spy_close_now <= spy_10d_low * 1.02
        higher_osc = (mcclellan_now - mcclellan_10d_low) >= 20.0
        if near_price_low and higher_osc:
            pts, status = 5, "MET"
            detail = f"SPY near 10d low while McClellan is +{mcclellan_now - mcclellan_10d_low:.1f} pts higher"
        else:
            pts, status = 0, "NOT MET"
            detail = "No active 10-day retest divergence"
    else:
        pts, status = 0, "NOT MET"
        detail = "Insufficient data for 10-day divergence"
    total_score += pts
    checks.append(RecoveryCheckItem("Bullish Divergence", status, pts, 5, detail))

    if total_score >= 65:
        verdict = "HIGH CONFIDENCE: LIKELY BOTTOM / REAL RECOVERY"
        tone = "good" if is_active else "standby"
    elif total_score >= 35:
        verdict = "MODERATE: EARLY STABILIZATION (WATCH FOR FOLLOW-THROUGH)"
        tone = "warn" if is_active else "standby"
    else:
        verdict = "LOW CONFIDENCE: HIGH RISK OF DEAD-CAT BOUNCE OR MORE SELLING"
        tone = "urgent" if is_active else "standby"

    return RecoveryScorecard(
        is_active=is_active,
        activation_reasons=tuple(activation_reasons),
        total_score=total_score,
        verdict=verdict,
        tone=tone,
        checks=tuple(checks),
    )


def compute_market_breadth_metrics(
    sp500_close_df: pd.DataFrame,
    spy_df: Optional[pd.DataFrame],
    vix_df: Optional[pd.DataFrame],
    iwm_df: Optional[pd.DataFrame],
    spy_intraday_df: Optional[pd.DataFrame] = None,
    constituents_requested: Optional[int] = None,
    scanned_at: Optional[datetime] = None,
) -> Tuple[MarketBreadthSnapshot, pd.DataFrame]:
    """
    Compute all Market Breadth Oscillator, McClellan, RANA, % > 50/200 SMA,
    SPY RVOL, Closing Range, and Contextual Recovery Confidence metrics from
    in-memory DataFrames.

    Returns:
        (MarketBreadthSnapshot, daily_summary_df)
    """
    if sp500_close_df is None or sp500_close_df.empty:
        raise ValueError("S&P 500 close DataFrame is empty.")

    close_df = _normalize_date_index(sp500_close_df).dropna(axis=1, how="all")
    if close_df.empty or len(close_df) < 25:
        raise ValueError("Insufficient S&P 500 trading history (need at least 25 trading days).")

    constituents_scanned = int(close_df.shape[1])
    req_count = int(constituents_requested) if constituents_requested is not None else constituents_scanned

    # Core Breadth: Advances, Declines, RANA, McClellan Oscillator
    daily_change = close_df.diff()
    advances = (daily_change > 0).sum(axis=1).astype(int)
    declines = (daily_change < 0).sum(axis=1).astype(int)
    total_ad = (advances + declines).replace(0, np.nan)

    rana = ((advances - declines) / total_ad) * 1000.0
    ema_19 = rana.ewm(alpha=0.10, adjust=False).mean()
    ema_39 = rana.ewm(alpha=0.05, adjust=False).mean()
    mcclellan_osc = ema_19 - ema_39

    # MarketEdge S&P Short-Range Oscillator Proxy (50%-Par Multi-MA + Self-Centering SPY RSI)
    pct_adv = (advances / total_ad) * 100.0
    breadth_multi_ma = (
        pct_adv.rolling(10).mean()
        + pct_adv.rolling(14).mean()
        + pct_adv.rolling(21).mean()
    ) / 3.0 - 50.0

    # Normalize macro series
    spy_norm = _normalize_date_index(spy_df) if (spy_df is not None and not spy_df.empty) else pd.DataFrame()
    vix_norm = _normalize_date_index(vix_df) if (vix_df is not None and not vix_df.empty) else pd.DataFrame()
    iwm_norm = _normalize_date_index(iwm_df) if (iwm_df is not None and not iwm_df.empty) else pd.DataFrame()

    spy_close = spy_norm["Close"].dropna() if ("Close" in spy_norm.columns) else pd.Series(dtype=float)
    spy_high = spy_norm["High"].dropna() if ("High" in spy_norm.columns) else pd.Series(dtype=float)
    spy_low = spy_norm["Low"].dropna() if ("Low" in spy_norm.columns) else pd.Series(dtype=float)
    spy_vol = spy_norm["Volume"].dropna() if ("Volume" in spy_norm.columns) else pd.Series(dtype=float)
    vix_close = vix_norm["Close"].dropna() if ("Close" in vix_norm.columns) else pd.Series(dtype=float)
    iwm_close = iwm_norm["Close"].dropna() if ("Close" in iwm_norm.columns) else pd.Series(dtype=float)

    if len(spy_close) >= 20:
        spy_delta = spy_close.diff()
        avg_gain = spy_delta.clip(lower=0).ewm(alpha=1.0 / 14.0, adjust=False).mean()
        avg_loss = (-spy_delta.clip(upper=0)).ewm(alpha=1.0 / 14.0, adjust=False).mean().replace(0, 1e-9)
        spy_rsi = 100.0 - (100.0 / (1.0 + (avg_gain / avg_loss)))
        # Self-centering against its own 50-day regime baseline to avoid bull-market upward drift
        momentum_osc = (spy_rsi - spy_rsi.ewm(span=50, adjust=False).mean()) * 0.40
        momentum_aligned = momentum_osc.reindex(breadth_multi_ma.index).ffill()
        raw_proxy = 0.80 * breadth_multi_ma + 0.20 * momentum_aligned
        cramer_proxy = raw_proxy.rolling(3).mean()
    else:
        cramer_proxy = breadth_multi_ma.rolling(3).mean()

    # Bonus Breadth Metrics: % of S&P 500 > 50-Day SMA and > 200-Day SMA
    sma_50_df = close_df.rolling(50, min_periods=50).mean()
    valid_50 = (close_df.notna() & sma_50_df.notna()).sum(axis=1).replace(0, np.nan)
    pct_above_50 = ((close_df > sma_50_df).sum(axis=1) / valid_50) * 100.0

    sma_200_df = close_df.rolling(200, min_periods=200).mean()
    valid_200 = (close_df.notna() & sma_200_df.notna()).sum(axis=1).replace(0, np.nan)
    pct_above_200 = ((close_df > sma_200_df).sum(axis=1) / valid_200) * 100.0

    daily_df = pd.DataFrame(
        {
            "advances": advances,
            "declines": declines,
            "rana": rana,
            "mcclellan_osc": mcclellan_osc,
            "cramer_proxy_pct": cramer_proxy,
            "pct_above_50sma": pct_above_50,
            "pct_above_200sma": pct_above_200,
        }
    )

    valid_daily = daily_df.dropna(subset=["cramer_proxy_pct", "mcclellan_osc", "rana"])
    if valid_daily.empty:
        raise ValueError("Unable to compute valid Market Breadth Oscillator series from history.")

    latest_ts = valid_daily.index[-1]
    latest_bar_date = latest_ts.date() if hasattr(latest_ts, "date") else pd.Timestamp(latest_ts).date()
    latest_row = valid_daily.iloc[-1]

    cramer_now = float(latest_row["cramer_proxy_pct"])
    mcc_now = float(latest_row["mcclellan_osc"])
    rana_now = float(latest_row["rana"])
    adv_now = int(latest_row["advances"])
    dec_now = int(latest_row["declines"])
    pct50_now = _safe_float(latest_row["pct_above_50sma"])
    pct200_now = _safe_float(latest_row["pct_above_200sma"])

    osc_state, osc_label, osc_tone = classify_oscillator_regime(cramer_now)

    # SPY RVOL & Closing Range Position
    spy_rvol, rvol_is_intraday, rvol_cutoff_lbl = compute_spy_rvol(spy_intraday_df, spy_vol)
    spy_rvol_lbl = classify_spy_rvol(spy_rvol)

    spy_close_now = _safe_float(spy_close.iloc[-1]) if len(spy_close) >= 1 else None
    spy_sma_50 = _safe_float(spy_close.rolling(50, min_periods=50).mean().iloc[-1]) if len(spy_close) >= 50 else None
    spy_10d_low = _safe_float(spy_close.tail(10).min()) if len(spy_close) >= 1 else None
    spy_ret_1d = _safe_float(spy_close.pct_change().iloc[-1] * 100.0) if len(spy_close) >= 2 else None
    iwm_ret_1d = _safe_float(iwm_close.pct_change().iloc[-1] * 100.0) if len(iwm_close) >= 2 else None

    vix_now = _safe_float(vix_close.iloc[-1]) if len(vix_close) >= 1 else None
    vix_prev = _safe_float(vix_close.iloc[-2]) if len(vix_close) >= 2 else None
    vix_5d_high = _safe_float(vix_close.tail(5).max()) if len(vix_close) >= 1 else None

    spy_close_range_pos: Optional[float] = None
    if len(spy_close) >= 1 and len(spy_high) >= 1 and len(spy_low) >= 1:
        hi = _safe_float(spy_high.iloc[-1])
        lo = _safe_float(spy_low.iloc[-1])
        cl = _safe_float(spy_close.iloc[-1])
        if hi is not None and lo is not None and cl is not None:
            day_range = hi - lo
            raw_pos = ((cl - lo) / day_range) if day_range > 0 else 0.5
            spy_close_range_pos = max(0.0, min(1.0, raw_pos))
    spy_close_range_lbl = classify_close_range_pos(spy_close_range_pos)

    # Recovery inputs
    max_rana_3d = _safe_float(valid_daily["rana"].tail(3).max())
    mcc_prev = _safe_float(valid_daily["mcclellan_osc"].iloc[-2]) if len(valid_daily) >= 2 else None
    mcc_5d_low = _safe_float(valid_daily["mcclellan_osc"].tail(5).min())
    mcc_10d_low = _safe_float(valid_daily["mcclellan_osc"].tail(10).min())
    osc_10d_min = _safe_float(valid_daily["cramer_proxy_pct"].tail(RECOVERY_OSC_LOOKBACK_DAYS).min())

    recovery = evaluate_recovery_confidence(
        max_rana_3d=max_rana_3d,
        mcclellan_now=mcc_now,
        mcclellan_prev=mcc_prev,
        mcclellan_5d_low=mcc_5d_low,
        mcclellan_10d_low=mcc_10d_low,
        vix_now=vix_now,
        vix_prev=vix_prev,
        vix_5d_high=vix_5d_high,
        spy_close_now=spy_close_now,
        spy_sma_50=spy_sma_50,
        spy_10d_low=spy_10d_low,
        spy_ret_1d_pct=spy_ret_1d,
        iwm_ret_1d_pct=iwm_ret_1d,
        spy_close_range_pos=spy_close_range_pos,
        spy_rvol=spy_rvol,
        spy_rvol_cutoff_label=rvol_cutoff_lbl,
        osc_10d_min=osc_10d_min,
    )

    scan_ts = ensure_utc(scanned_at) if scanned_at is not None else datetime.now(timezone.utc)
    hist_slice = valid_daily.tail(BREADTH_HISTORY_DAYS)
    history_points = tuple(
        BreadthHistoryPoint(
            bar_date=idx.date() if hasattr(idx, "date") else pd.Timestamp(idx).date(),
            cramer_proxy_pct=_safe_float(r["cramer_proxy_pct"]),
            mcclellan_osc=_safe_float(r["mcclellan_osc"]),
            rana=_safe_float(r["rana"]),
            advances=int(r["advances"]) if pd.notna(r["advances"]) else None,
            declines=int(r["declines"]) if pd.notna(r["declines"]) else None,
            pct_above_50sma=_safe_float(r["pct_above_50sma"]),
            pct_above_200sma=_safe_float(r["pct_above_200sma"]),
        )
        for idx, r in hist_slice.iterrows()
    )

    snapshot = MarketBreadthSnapshot(
        is_available=True,
        is_stale=False,
        scanned_at=scan_ts,
        latest_bar_date=latest_bar_date,
        constituents_scanned=constituents_scanned,
        constituents_requested=req_count,
        cramer_proxy_pct=round(cramer_now, 2),
        oscillator_state=osc_state,
        oscillator_label=osc_label,
        oscillator_tone=osc_tone,
        mcclellan_osc=round(mcc_now, 2),
        rana=round(rana_now, 2),
        advances=adv_now,
        declines=dec_now,
        pct_above_50sma=round(pct50_now, 1) if pct50_now is not None else None,
        pct_above_200sma=round(pct200_now, 1) if pct200_now is not None else None,
        spy_rvol=round(spy_rvol, 2) if spy_rvol is not None else None,
        spy_rvol_label=spy_rvol_lbl,
        spy_rvol_is_intraday=rvol_is_intraday,
        spy_rvol_cutoff_label=rvol_cutoff_lbl,
        spy_close_range_pos=round(spy_close_range_pos, 4) if spy_close_range_pos is not None else None,
        spy_close_range_label=spy_close_range_lbl,
        spy_ret_1d_pct=round(spy_ret_1d, 2) if spy_ret_1d is not None else None,
        iwm_ret_1d_pct=round(iwm_ret_1d, 2) if iwm_ret_1d is not None else None,
        vix_level=round(vix_now, 2) if vix_now is not None else None,
        osc_10d_min=round(osc_10d_min, 2) if osc_10d_min is not None else None,
        recovery=recovery,
        history=history_points,
        stale_reason=None,
    )
    return snapshot, valid_daily


# ---------------------------------------------------------------------------
# yfinance Extraction & Polite Chunked Download Helpers
# ---------------------------------------------------------------------------

def _extract_ticker_frame(raw_df: pd.DataFrame, symbol: str) -> pd.DataFrame:
    """Extract single-symbol OHLCV DataFrame from a multi- or single-ticker yf.download result."""
    if raw_df is None or raw_df.empty:
        return pd.DataFrame()
    if isinstance(raw_df.columns, pd.MultiIndex):
        lvl0 = raw_df.columns.get_level_values(0)
        lvl1 = raw_df.columns.get_level_values(1)
        if symbol in lvl1:
            return raw_df.xs(symbol, axis=1, level=1).dropna(how="all")
        if symbol in lvl0:
            return raw_df.xs(symbol, axis=1, level=0).dropna(how="all")
        return pd.DataFrame()
    return raw_df.dropna(how="all")


def _extract_close_frame(raw_df: pd.DataFrame, requested_tickers: Sequence[str]) -> pd.DataFrame:
    """Extract a Close-price DataFrame (columns = tickers) cleanly regardless of yfinance shape."""
    if raw_df is None or raw_df.empty:
        return pd.DataFrame()
    if isinstance(raw_df.columns, pd.MultiIndex):
        if "Close" in raw_df.columns.get_level_values(0):
            close_obj = raw_df["Close"]
        elif "Close" in raw_df.columns.get_level_values(1):
            close_obj = raw_df.xs("Close", axis=1, level=1)
        else:
            return pd.DataFrame()
    elif "Close" in raw_df.columns:
        close_obj = raw_df["Close"]
    else:
        return pd.DataFrame()

    if isinstance(close_obj, pd.Series):
        col_name = requested_tickers[0] if requested_tickers else "TICKER"
        return close_obj.to_frame(name=col_name)
    return close_obj.copy()


def _download_with_retry(
    tickers: Sequence[str],
    period: str = BREADTH_SCAN_PERIOD,
    interval: str = "1d",
    retries: int = 3,
    pause: float = 2.0,
) -> pd.DataFrame:
    """Download OHLCV via yfinance with polite backoff retries."""
    if not _yfinance_available or yf is None:
        raise RuntimeError("yfinance is not installed.")
    ticker_arg: Any = list(tickers) if len(tickers) > 1 else tickers[0]
    for attempt in range(1, retries + 1):
        try:
            df = yf.download(
                ticker_arg,
                period=period,
                interval=interval,
                progress=False,
                auto_adjust=False,
                threads=True,
            )
            if df is not None and not df.empty:
                return df
        except Exception as exc:
            logger.warning("yfinance download attempt %d/%d failed: %s", attempt, retries, exc)
        if attempt < retries:
            time.sleep(pause * attempt)
    return pd.DataFrame()


def _download_sp500_closes_chunked(
    tickers: Sequence[str],
    period: str = BREADTH_SCAN_PERIOD,
    chunk_size: int = CHUNK_SIZE,
    chunk_pause: float = CHUNK_PAUSE_SECONDS,
    progress_callback: Optional[Callable[[str], None]] = None,
) -> pd.DataFrame:
    """Download 1-year daily Close prices for S&P 500 constituents in polite chunks + 1 retry pass."""
    frames: List[pd.DataFrame] = []
    total = len(tickers)
    num_chunks = max(1, math.ceil(total / chunk_size))

    for idx in range(num_chunks):
        start = idx * chunk_size
        chunk = list(tickers[start : start + chunk_size])
        if progress_callback:
            progress_callback(
                f"Downloading S&P 500 chunk {idx + 1}/{num_chunks} ({len(chunk)} tickers)..."
            )
        raw = _download_with_retry(chunk, period=period, interval="1d", retries=2, pause=2.0)
        close_chunk = _extract_close_frame(raw, chunk)
        if not close_chunk.empty:
            frames.append(_normalize_date_index(close_chunk))
        if idx < num_chunks - 1 and chunk_pause > 0:
            time.sleep(chunk_pause)

    combined = pd.concat(frames, axis=1) if frames else pd.DataFrame()
    if not combined.empty:
        combined = combined.loc[:, ~combined.columns.duplicated(keep="last")]

    # Retry pass for any stragglers throttled during the initial sweep
    missing = [
        t for t in tickers
        if t not in combined.columns or combined[t].dropna().empty
    ]
    if missing and len(missing) <= 250:
        if progress_callback:
            progress_callback(f"Retrying {len(missing)} throttled S&P 500 ticker(s)...")
        time.sleep(max(1.5, chunk_pause))
        retry_chunks = max(1, math.ceil(len(missing) / chunk_size))
        for r_idx in range(retry_chunks):
            r_chunk = missing[r_idx * chunk_size : (r_idx + 1) * chunk_size]
            retry_raw = _download_with_retry(r_chunk, period=period, interval="1d", retries=2, pause=2.5)
            retry_close = _extract_close_frame(retry_raw, r_chunk)
            if not retry_close.empty:
                retry_norm = _normalize_date_index(retry_close)
                for col in retry_norm.columns:
                    if not retry_norm[col].dropna().empty:
                        combined[col] = retry_norm[col]
            if r_idx < retry_chunks - 1 and chunk_pause > 0:
                time.sleep(chunk_pause)

    return combined


# ---------------------------------------------------------------------------
# Database Service (Persistence, Cooldown, Fail-Closed Reads)
# ---------------------------------------------------------------------------

class MarketBreadthService:
    """
    Shared Market Breadth Oscillator service backed by PostgreSQL
    (`market_breadth_snapshots` + `market_breadth_daily`).
    """

    def __init__(
        self,
        session: Session,
        cooldown_minutes: int = BREADTH_SCAN_COOLDOWN_MINUTES,
        max_stale_trading_days: int = BREADTH_MAX_STALE_TRADING_DAYS,
        min_constituents: int = BREADTH_MIN_CONSTITUENTS,
    ):
        self.session = session
        self.cooldown_minutes = cooldown_minutes
        self.max_stale_trading_days = max_stale_trading_days
        self.min_constituents = min_constituents

    def get_cooldown_remaining_minutes(
        self,
        now_utc: Optional[datetime] = None,
    ) -> float:
        """Return remaining cooldown minutes before another scan is allowed (0.0 if ready)."""
        latest_ts = self.session.execute(
            select(MarketBreadthSnapshots.scanned_at)
            .order_by(desc(MarketBreadthSnapshots.scanned_at))
            .limit(1)
        ).scalar_one_or_none()
        if latest_ts is None:
            return 0.0
        ref_utc = ensure_utc(now_utc) if now_utc is not None else datetime.now(timezone.utc)
        elapsed_min = (ref_utc - ensure_utc(latest_ts)).total_seconds() / 60.0
        remaining = float(self.cooldown_minutes) - elapsed_min
        return max(0.0, round(remaining, 1))

    def get_latest_snapshot(
        self,
        history_days: int = BREADTH_HISTORY_DAYS,
        now_utc: Optional[datetime] = None,
    ) -> MarketBreadthSnapshot:
        """
        Instant 0-API-call read from Postgres.
        Fails closed (is_available=False, is_stale=True) if missing or older than
        `max_stale_trading_days` US trading days in Eastern Time.
        """
        row = self.session.execute(
            select(MarketBreadthSnapshots)
            .order_by(desc(MarketBreadthSnapshots.scanned_at))
            .limit(1)
        ).scalar_one_or_none()

        if row is None:
            return _empty_snapshot(
                is_stale=False,
                scanned_at=None,
                stale_reason="No Market Breadth scan has been run yet. Click Run Breadth Scan to populate.",
            )

        daily_rows = (
            self.session.execute(
                select(MarketBreadthDaily)
                .order_by(desc(MarketBreadthDaily.bar_date))
                .limit(history_days)
            )
            .scalars()
            .all()
        )
        daily_rows.reverse()  # chronological order for charts
        history_points = tuple(
            BreadthHistoryPoint(
                bar_date=r.bar_date,
                cramer_proxy_pct=r.cramer_proxy_pct,
                mcclellan_osc=r.mcclellan_osc,
                rana=r.rana,
                advances=r.advances,
                declines=r.declines,
                pct_above_50sma=r.pct_above_50sma,
                pct_above_200sma=r.pct_above_200sma,
            )
            for r in daily_rows
        )

        scanned_utc = ensure_utc(row.scanned_at)
        stale, reason = is_breadth_stale(
            scanned_utc,
            max_trading_days=self.max_stale_trading_days,
            now_utc=now_utc,
        )
        if stale:
            return _empty_snapshot(
                is_stale=True,
                scanned_at=scanned_utc,
                stale_reason=reason,
                history=history_points,
            )

        osc_state, osc_label, osc_tone = classify_oscillator_regime(row.cramer_proxy_pct)
        rvol_lbl = classify_spy_rvol(row.spy_rvol)
        range_lbl = classify_close_range_pos(row.spy_close_range_pos)

        raw_checks = row.recovery_checks if isinstance(row.recovery_checks, list) else []
        checks = tuple(
            RecoveryCheckItem.from_dict(item)
            for item in raw_checks
            if isinstance(item, dict)
        )
        raw_reasons = row.recovery_activation_reasons if isinstance(row.recovery_activation_reasons, list) else []
        reasons = tuple(str(x) for x in raw_reasons if x)

        rec_active = bool(row.recovery_active)
        rec_score = int(row.recovery_score or 0)
        if not rec_active:
            rec_tone = "standby"
        elif rec_score >= 65:
            rec_tone = "good"
        elif rec_score >= 35:
            rec_tone = "warn"
        else:
            rec_tone = "urgent"

        recovery = RecoveryScorecard(
            is_active=rec_active,
            activation_reasons=reasons,
            total_score=rec_score,
            verdict=row.recovery_verdict or "UNAVAILABLE",
            tone=rec_tone,
            checks=checks,
        )

        return MarketBreadthSnapshot(
            is_available=True,
            is_stale=False,
            scanned_at=scanned_utc,
            latest_bar_date=row.latest_bar_date,
            constituents_scanned=int(row.constituents_scanned),
            constituents_requested=int(row.constituents_requested),
            cramer_proxy_pct=row.cramer_proxy_pct,
            oscillator_state=osc_state,
            oscillator_label=osc_label,
            oscillator_tone=osc_tone,
            mcclellan_osc=row.mcclellan_osc,
            rana=row.rana,
            advances=row.advances,
            declines=row.declines,
            pct_above_50sma=row.pct_above_50sma,
            pct_above_200sma=row.pct_above_200sma,
            spy_rvol=row.spy_rvol,
            spy_rvol_label=rvol_lbl,
            spy_rvol_is_intraday=bool(row.spy_rvol_is_intraday),
            spy_rvol_cutoff_label=row.spy_rvol_cutoff_label,
            spy_close_range_pos=row.spy_close_range_pos,
            spy_close_range_label=range_lbl,
            spy_ret_1d_pct=row.spy_ret_1d_pct,
            iwm_ret_1d_pct=row.iwm_ret_1d_pct,
            vix_level=row.vix_level,
            osc_10d_min=row.osc_10d_min,
            recovery=recovery,
            history=history_points,
            stale_reason=None,
        )

    def save_snapshot_and_history(
        self,
        snapshot: MarketBreadthSnapshot,
        daily_df: pd.DataFrame,
    ) -> None:
        """
        Persist the latest scan snapshot and upsert daily time-series rows by `bar_date`
        in a single atomic database transaction.
        """
        if not snapshot.is_available or snapshot.scanned_at is None or snapshot.latest_bar_date is None:
            raise ValueError("Cannot persist an unavailable MarketBreadthSnapshot.")

        snap_row = MarketBreadthSnapshots(
            scanned_at=ensure_utc(snapshot.scanned_at),
            latest_bar_date=snapshot.latest_bar_date,
            constituents_scanned=int(snapshot.constituents_scanned),
            constituents_requested=int(snapshot.constituents_requested),
            cramer_proxy_pct=float(snapshot.cramer_proxy_pct),
            oscillator_state=snapshot.oscillator_state,
            mcclellan_osc=float(snapshot.mcclellan_osc),
            rana=float(snapshot.rana),
            advances=int(snapshot.advances),
            declines=int(snapshot.declines),
            pct_above_50sma=snapshot.pct_above_50sma,
            pct_above_200sma=snapshot.pct_above_200sma,
            spy_rvol=snapshot.spy_rvol,
            spy_rvol_is_intraday=bool(snapshot.spy_rvol_is_intraday),
            spy_rvol_cutoff_label=snapshot.spy_rvol_cutoff_label,
            spy_close_range_pos=snapshot.spy_close_range_pos,
            spy_ret_1d_pct=snapshot.spy_ret_1d_pct,
            iwm_ret_1d_pct=snapshot.iwm_ret_1d_pct,
            vix_level=snapshot.vix_level,
            osc_10d_min=snapshot.osc_10d_min,
            recovery_active=bool(snapshot.recovery.is_active),
            recovery_score=int(snapshot.recovery.total_score),
            recovery_verdict=snapshot.recovery.verdict,
            recovery_activation_reasons=list(snapshot.recovery.activation_reasons),
            recovery_checks=[c.to_dict() for c in snapshot.recovery.checks],
        )
        self.session.add(snap_row)

        # Upsert daily breadth history rows cleanly by bar_date
        now_utc = ensure_utc(snapshot.scanned_at)
        daily_records: List[Dict[str, Any]] = []
        for idx, r in daily_df.iterrows():
            b_date = idx.date() if hasattr(idx, "date") else pd.Timestamp(idx).date()
            c_pct = _safe_float(r.get("cramer_proxy_pct"))
            m_osc = _safe_float(r.get("mcclellan_osc"))
            r_val = _safe_float(r.get("rana"))
            p50 = _safe_float(r.get("pct_above_50sma"))
            p200 = _safe_float(r.get("pct_above_200sma"))
            daily_records.append(
                {
                    "bar_date": b_date,
                    "cramer_proxy_pct": round(c_pct, 2) if c_pct is not None else None,
                    "mcclellan_osc": round(m_osc, 2) if m_osc is not None else None,
                    "rana": round(r_val, 2) if r_val is not None else None,
                    "advances": int(r["advances"]) if pd.notna(r.get("advances")) else None,
                    "declines": int(r["declines"]) if pd.notna(r.get("declines")) else None,
                    "pct_above_50sma": round(p50, 1) if p50 is not None else None,
                    "pct_above_200sma": round(p200, 1) if p200 is not None else None,
                    "updated_at": now_utc,
                }
            )

        if daily_records:
            dialect = self.session.bind.dialect.name if self.session.bind is not None else ""
            if dialect == "postgresql":
                stmt = pg_insert(MarketBreadthDaily).values(daily_records)
                stmt = stmt.on_conflict_do_update(
                    index_elements=["bar_date"],
                    set_={
                        "cramer_proxy_pct": stmt.excluded.cramer_proxy_pct,
                        "mcclellan_osc": stmt.excluded.mcclellan_osc,
                        "rana": stmt.excluded.rana,
                        "advances": stmt.excluded.advances,
                        "declines": stmt.excluded.declines,
                        "pct_above_50sma": stmt.excluded.pct_above_50sma,
                        "pct_above_200sma": stmt.excluded.pct_above_200sma,
                        "updated_at": stmt.excluded.updated_at,
                    },
                )
                self.session.execute(stmt)
            elif dialect == "sqlite":
                stmt = sqlite_insert(MarketBreadthDaily).values(daily_records)
                stmt = stmt.on_conflict_do_update(
                    index_elements=["bar_date"],
                    set_={
                        "cramer_proxy_pct": stmt.excluded.cramer_proxy_pct,
                        "mcclellan_osc": stmt.excluded.mcclellan_osc,
                        "rana": stmt.excluded.rana,
                        "advances": stmt.excluded.advances,
                        "declines": stmt.excluded.declines,
                        "pct_above_50sma": stmt.excluded.pct_above_50sma,
                        "pct_above_200sma": stmt.excluded.pct_above_200sma,
                        "updated_at": stmt.excluded.updated_at,
                    },
                )
                self.session.execute(stmt)
            else:
                for rec in daily_records:
                    existing = self.session.execute(
                        select(MarketBreadthDaily).where(
                            MarketBreadthDaily.bar_date == rec["bar_date"]
                        )
                    ).scalar_one_or_none()
                    if existing is not None:
                        for k, v in rec.items():
                            setattr(existing, k, v)
                    else:
                        self.session.add(MarketBreadthDaily(**rec))

        self.session.flush()

        # Keep snapshot table compact (retain last BREADTH_SNAPSHOT_RETENTION_ROWS scans)
        keep_ids = (
            self.session.execute(
                select(MarketBreadthSnapshots.id)
                .order_by(desc(MarketBreadthSnapshots.scanned_at), desc(MarketBreadthSnapshots.id))
                .limit(BREADTH_SNAPSHOT_RETENTION_ROWS)
            )
            .scalars()
            .all()
        )
        if keep_ids:
            self.session.execute(
                delete(MarketBreadthSnapshots).where(MarketBreadthSnapshots.id.not_in(keep_ids))
            )

        self.session.commit()

    def run_breadth_scan(
        self,
        force: bool = False,
        progress_callback: Optional[Callable[[str], None]] = None,
        now_utc: Optional[datetime] = None,
    ) -> BreadthScanResult:
        """
        Execute a full 1-year S&P 500 breadth scan (respecting the shared 15-min cooldown),
        persist results atomically, and return a BreadthScanResult.
        """
        ref_utc = ensure_utc(now_utc) if now_utc is not None else datetime.now(timezone.utc)

        if not force:
            remaining = self.get_cooldown_remaining_minutes(now_utc=ref_utc)
            if remaining > 0.0:
                existing_snap = self.get_latest_snapshot(now_utc=ref_utc)
                return BreadthScanResult(
                    success=False,
                    skipped_cooldown=True,
                    cooldown_remaining_minutes=remaining,
                    message=(
                        f"Breadth scan is on cooldown — please wait {remaining:.0f} more minute(s) "
                        f"(last scanned {existing_snap.scanned_at_et_str})."
                    ),
                    snapshot=existing_snap,
                )

        if not _yfinance_available or yf is None:
            return BreadthScanResult(
                success=False,
                skipped_cooldown=False,
                cooldown_remaining_minutes=0.0,
                message="yfinance is not available in this environment.",
            )

        try:
            if progress_callback:
                progress_callback("Loading S&P 500 constituent list (Wikipedia + static fallback)...")
            tickers, source_used = fetch_sp500_constituents()

            # 1. Macro & intraday benchmark data FIRST (before the 500-ticker chunks)
            if progress_callback:
                progress_callback("Downloading macro anchors (SPY, ^VIX, IWM 1y daily + SPY 5m intraday)...")
            macro_raw = _download_with_retry(
                ["SPY", "^VIX", "IWM"],
                period=BREADTH_SCAN_PERIOD,
                interval="1d",
                retries=3,
                pause=2.0,
            )
            spy_df = _extract_ticker_frame(macro_raw, "SPY")
            vix_df = _extract_ticker_frame(macro_raw, "^VIX")
            iwm_df = _extract_ticker_frame(macro_raw, "IWM")

            spy_intraday_df = pd.DataFrame()
            for attempt in range(1, 4):
                try:
                    spy_intraday_df = yf.Ticker("SPY").history(period="1mo", interval="5m")
                    if spy_intraday_df is not None and not spy_intraday_df.empty:
                        break
                except Exception as exc:
                    logger.warning("SPY 5m intraday fetch attempt %d/3 failed: %s", attempt, exc)
                if attempt < 3:
                    time.sleep(1.5 * attempt)

            # 2. Polite chunked S&P 500 1-year download
            sp500_close = _download_sp500_closes_chunked(
                tickers=tickers,
                period=BREADTH_SCAN_PERIOD,
                chunk_size=CHUNK_SIZE,
                chunk_pause=CHUNK_PAUSE_SECONDS,
                progress_callback=progress_callback,
            )
            valid_count = int(sp500_close.dropna(axis=1, how="all").shape[1]) if not sp500_close.empty else 0
            if valid_count < self.min_constituents:
                return BreadthScanResult(
                    success=False,
                    skipped_cooldown=False,
                    cooldown_remaining_minutes=0.0,
                    message=(
                        f"Breadth scan aborted (fail-closed): only {valid_count}/{len(tickers)} S&P 500 "
                        f"constituents returned usable data (minimum required: {self.min_constituents}). "
                        "Previous cached breadth data was preserved."
                    ),
                    source_used=source_used,
                )

            if progress_callback:
                progress_callback("Computing Oscillator, McClellan, % > 50/200 SMA, RVOL & Recovery Score...")
            scan_ts = datetime.now(timezone.utc)
            snapshot, daily_df = compute_market_breadth_metrics(
                sp500_close_df=sp500_close,
                spy_df=spy_df,
                vix_df=vix_df,
                iwm_df=iwm_df,
                spy_intraday_df=spy_intraday_df,
                constituents_requested=len(tickers),
                scanned_at=scan_ts,
            )

            if progress_callback:
                progress_callback("Saving breadth snapshot & daily history to Postgres...")
            self.save_snapshot_and_history(snapshot, daily_df)
            fresh_snapshot = self.get_latest_snapshot(now_utc=scan_ts)

            return BreadthScanResult(
                success=True,
                skipped_cooldown=False,
                cooldown_remaining_minutes=float(self.cooldown_minutes),
                message=(
                    f"Market Breadth scan complete ({valid_count}/{len(tickers)} S&P 500 stocks via {source_used}): "
                    f"Oscillator {fresh_snapshot.cramer_proxy_pct:+.2f}% ({fresh_snapshot.oscillator_label}), "
                    f"McClellan {fresh_snapshot.mcclellan_osc:+.1f}."
                ),
                snapshot=fresh_snapshot,
                source_used=source_used,
            )
        except Exception as exc:
            self.session.rollback()
            logger.error("Market Breadth scan failed: %s", exc, exc_info=True)
            return BreadthScanResult(
                success=False,
                skipped_cooldown=False,
                cooldown_remaining_minutes=0.0,
                message=f"Market Breadth scan failed: {exc}",
            )


# ---------------------------------------------------------------------------
# CLI Entry Point (for Manual Runs & Future 4:15 PM ET Cloud Scheduler Job)
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    import argparse
    from database import SessionLocal

    parser = argparse.ArgumentParser(description="Run S&P 500 Market Breadth Oscillator scan.")
    parser.add_argument("--force", action="store_true", help="Bypass the 15-minute cooldown.")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
    db = SessionLocal()
    try:
        svc = MarketBreadthService(db)
        res = svc.run_breadth_scan(force=args.force, progress_callback=lambda m: print(f"  -> {m}"))
        print(res.message)
        if not res.success and not res.skipped_cooldown:
            raise SystemExit(1)
    finally:
        db.close()
