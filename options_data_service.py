"""
Options Symbology Resolver, Market-Hours-Aware Postgres Cache, and Position
Analytics Engine for Tactical Portfolio Engine (Phase 5A).

Enforces Core Mandate #1 (Price & Data Integrity):
- Every option quote, Greek, and underlying IVR carries an explicit UTC timestamp
  rendered in US Eastern Time (ET).
- Intraday (Mon-Fri 9:30 AM - 4:15 PM ET): quotes & Greeks expire after 15 min.
- Outside market hours (evenings, overnight, weekends): any snapshot fetched at
  or after the most recent 4:15 PM ET market close remains fresh (`Last Close`)
  until the next 9:30 AM ET market open.
- Never overwrites a previously saved valid closing mark (`last_good_mark`) with
  empty/zero API payloads.
- Always pairs prices with explicit source badges (`Mid`, `Mark`, `Close`, `Last`,
  `Cached Prior`, `BS Theo`, `Natural Bid`, `Natural Ask`, or `Unavailable`).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, time as dt_time, timedelta, timezone
import logging
import math
import re
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.orm import Session

from market_data_service import EASTERN_TZ, ensure_utc, format_et_timestamp
from models import (
    AdjustedOptionDefinitions,
    OptionInstruments,
    UnderlyingOptionMetrics,
)
from options_pricing import (
    DEFAULT_RISK_FREE_RATE,
    VALUATION_SMART_MID,
    OptionValuationResult,
    compute_intrinsic_value,
    resolve_option_valuation,
)
from tastytrade_client import (
    DxLinkGreeksSnapshot,
    TastyMarketMetric,
    TastyOptionMetadata,
    TastyQuoteSnapshot,
    TastytradeAPIError,
    TastytradeClient,
    load_tastytrade_credentials,
)

logger = logging.getLogger(__name__)

# Cache TTL constants
OPTION_QUOTE_TTL_MINUTES = 15
OPTION_GREEKS_TTL_MINUTES = 15
UNDERLYING_METRICS_TTL_HOURS = 4
OPTION_METADATA_TTL_HOURS = 24
OPTION_WATCH_DTE_THRESHOLD = 21

MARKET_OPEN_ET = dt_time(9, 30)
MARKET_CLOSE_ET = dt_time(16, 15)

# Matches:
# - Fidelity compact: TQQQ270115C50, -F260619P12.5, NVDA1260619C100
# - Standard 21-char OCC: "SPY   251219C00600000", "NVDA1 260619C00100000"
_OCC_PARSE_RE = re.compile(
    r"^-?\s*([A-Z]{1,6}\d?)\s*(\d{6})([CP])(\d+(?:\.\d+)?)\s*$",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class ParsedOptionContract:
    """Normalized OCC contract components parsed from Fidelity or standard OCC format."""

    raw_symbol: str
    root_symbol: str
    underlying_symbol: str
    expiration: date
    option_type: str  # "C" or "P"
    strike: float
    occ_21_symbol: str
    fallback_streamer_symbol: str
    is_adjusted_root: bool = False


def _format_streamer_strike(strike: float) -> str:
    """Format strike for dxFeed streamer symbol (50.0 -> '50', 12.5 -> '12.5')."""
    rounded = round(float(strike), 4)
    if abs(rounded - round(rounded)) < 1e-6:
        return str(int(round(rounded)))
    return f"{rounded:.4f}".rstrip("0").rstrip(".")


def parse_option_symbol(raw_symbol: str) -> Optional[ParsedOptionContract]:
    """
    Parse Fidelity compact option symbols (`TQQQ270115C50`, `-F260619P12.5`,
    `NVDA1260619C100`) or standard 21-char padded OCC symbols (`SPY   251219C00600000`)
    into a normalized `ParsedOptionContract`.
    """
    if not raw_symbol or not isinstance(raw_symbol, str):
        return None
    cleaned = raw_symbol.strip().upper()
    if cleaned.startswith("-"):
        cleaned = cleaned[1:].strip()

    match = _OCC_PARSE_RE.match(cleaned)
    if not match:
        return None

    root_raw, yymmdd, opt_type, strike_str = match.groups()
    root = root_raw.upper()

    # Validate YYMMDD
    try:
        yy = int(yymmdd[0:2])
        mm = int(yymmdd[2:4])
        dd = int(yymmdd[4:6])
        exp_date = date(2000 + yy, mm, dd)
    except ValueError:
        return None

    # Detect standard 8-digit zero-padded OCC strike (thousandths of a dollar) vs Fidelity compact strike
    if "." not in strike_str and len(strike_str) == 8 and strike_str.isdigit():
        strike = int(strike_str) / 1000.0
    else:
        try:
            strike = float(strike_str)
        except ValueError:
            return None

    if not math.isfinite(strike) or strike <= 0.0:
        return None

    # Trailing digit on OCC root (e.g., NVDA1, SPWR2) signals an adjusted/non-standard option
    underlying = root.rstrip("0123456789") or root
    is_adjusted_root = underlying != root

    strike_milli = int(round(strike * 1000.0))
    occ_21 = f"{root:<6}{exp_date:%y%m%d}{opt_type.upper()}{strike_milli:08d}"
    streamer = f".{root}{exp_date:%y%m%d}{opt_type.upper()}{_format_streamer_strike(strike)}"

    return ParsedOptionContract(
        raw_symbol=cleaned,
        root_symbol=root,
        underlying_symbol=underlying,
        expiration=exp_date,
        option_type=opt_type.upper(),
        strike=strike,
        occ_21_symbol=occ_21,
        fallback_streamer_symbol=streamer,
        is_adjusted_root=is_adjusted_root,
    )


def is_options_market_open(now_utc: Optional[datetime] = None) -> bool:
    """Return True during regular US equity/ETF options session (Mon-Fri 9:30 AM - 4:15 PM ET)."""
    now_et = ensure_utc(now_utc or datetime.now(timezone.utc)).astimezone(EASTERN_TZ)
    if now_et.weekday() >= 5:  # Saturday / Sunday
        return False
    t = now_et.time()
    return MARKET_OPEN_ET <= t < MARKET_CLOSE_ET


def get_most_recent_market_close_et(now_utc: Optional[datetime] = None) -> datetime:
    """
    Return the timezone-aware Eastern Time datetime of the most recent completed
    4:15 PM ET options market close.
    """
    now_et = ensure_utc(now_utc or datetime.now(timezone.utc)).astimezone(EASTERN_TZ)
    d = now_et.date()

    if now_et.weekday() < 5 and now_et.time() >= MARKET_CLOSE_ET:
        target_date = d
    else:
        # Walk back to previous weekday
        target_date = d - timedelta(days=1)
        while target_date.weekday() >= 5:
            target_date -= timedelta(days=1)

    return datetime.combine(target_date, MARKET_CLOSE_ET, tzinfo=EASTERN_TZ)


def is_option_snapshot_fresh(
    fetched_at: Optional[datetime],
    *,
    now_utc: Optional[datetime] = None,
    max_age_minutes: int = OPTION_QUOTE_TTL_MINUTES,
) -> Tuple[bool, str]:
    """
    Market-hours-aware freshness evaluator.

    - During regular options hours (Mon-Fri 9:30 AM - 4:15 PM ET):
      fresh iff age <= `max_age_minutes` -> `(True, "Live")`, else `(False, "Stale")`.
    - Outside regular options hours (evenings, overnight, weekends):
      fresh iff fetched at or after the most recent 4:15 PM ET close (or age <= `max_age_minutes`)
      -> `(True, "Last Close")`, else `(False, "Stale")`.
    """
    if fetched_at is None:
        return False, "Unfetched"

    now = ensure_utc(now_utc or datetime.now(timezone.utc))
    fetched = ensure_utc(fetched_at)
    age = now - fetched

    if is_options_market_open(now):
        if age <= timedelta(minutes=max_age_minutes):
            return True, "Live"
        return False, "Stale"

    recent_close_utc = get_most_recent_market_close_et(now).astimezone(timezone.utc)
    if fetched >= recent_close_utc or age <= timedelta(minutes=max_age_minutes):
        return True, "Last Close"
    return False, "Stale"


@dataclass(frozen=True)
class CachedOptionSnapshot:
    """Cached option contract metadata, quote, last-good fallback, and Greeks."""

    occ_symbol: str
    underlying_symbol: Optional[str]
    streamer_symbol: Optional[str]
    shares_per_contract: int
    cash_deliverable: Optional[float]
    is_adjusted: bool
    strike: Optional[float]
    expiration: Optional[date]
    option_type: Optional[str]
    # Quote fields
    bid: Optional[float] = None
    ask: Optional[float] = None
    mid: Optional[float] = None
    mark: Optional[float] = None
    close_price: Optional[float] = None
    last_price: Optional[float] = None
    prev_close: Optional[float] = None
    volume: Optional[int] = None
    open_interest: Optional[int] = None
    quote_updated_at: Optional[datetime] = None
    quote_fetched_at: Optional[datetime] = None
    is_quote_fresh: bool = False
    quote_status: str = "Unfetched"
    # Last-known-good protection
    last_good_mark: Optional[float] = None
    last_good_source: Optional[str] = None
    last_good_at: Optional[datetime] = None
    # Greeks fields
    delta: Optional[float] = None
    gamma: Optional[float] = None
    theta: Optional[float] = None
    vega: Optional[float] = None
    rho: Optional[float] = None
    implied_volatility: Optional[float] = None
    greeks_fetched_at: Optional[datetime] = None
    is_greeks_fresh: bool = False
    greeks_status: str = "Unfetched"


@dataclass(frozen=True)
class CachedUnderlyingMetrics:
    """Cached Tastytrade underlying market metrics (IVR, IV Percentile, Liquidity, Earnings)."""

    symbol: str
    iv_rank: Optional[float] = None  # 0..100
    iv_percentile: Optional[float] = None  # 0..100
    iv_index: Optional[float] = None  # decimal
    iv_5d_change: Optional[float] = None
    liquidity_rating: Optional[int] = None  # 1..5
    liquidity_value: Optional[float] = None
    beta: Optional[float] = None
    earnings_date: Optional[date] = None
    fetched_at: Optional[datetime] = None
    is_fresh: bool = False


@dataclass(frozen=True)
class OptionsRefreshSummary:
    """Result summary returned after running a Tastytrade refresh."""

    success: bool
    contracts_requested: int
    metadata_updated: int = 0
    quotes_updated: int = 0
    greeks_updated: int = 0
    metrics_updated: int = 0
    warnings: Tuple[str, ...] = ()
    error: Optional[str] = None


@dataclass(frozen=True)
class OptionPositionAnalytics:
    """Complete computed analytics for a single held option position row."""

    account_number: str
    raw_symbol: str
    occ_symbol: str
    underlying_symbol: str
    description: str
    quantity: float  # >0 Long, <0 Short
    direction: str  # "LONG" or "SHORT"
    option_type: str  # "C" or "P"
    strike: float
    expiration: date
    dte: int
    dte_status: str  # "EXPIRED", "WATCH_21D", "NORMAL"
    shares_per_contract: int
    cash_deliverable: Optional[float]
    is_adjusted: bool
    # Underlying context
    spot_price: Optional[float]
    # Valuation & BS cross-check
    valuation: OptionValuationResult
    bid: Optional[float]
    ask: Optional[float]
    quote_status: str
    quote_fetched_at: Optional[datetime]
    # Moneyness & Intrinsic/Extrinsic
    intrinsic_per_share: Optional[float]
    extrinsic_per_share: Optional[float]
    moneyness: str  # "ITM", "ATM", "OTM", "—"
    pct_to_strike: Optional[float]
    # Cost basis & Live P/L
    avg_cost: Optional[float]
    basis: Optional[float]
    live_market_value: Optional[float]
    unrealized_pl_dollars: Optional[float]
    unrealized_pl_pct: Optional[float]
    pct_credit_captured: Optional[float]  # Only for SHORT contracts
    # Per-contract & Position-scaled Greeks
    delta: Optional[float]
    gamma: Optional[float]
    theta: Optional[float]
    vega: Optional[float]
    implied_volatility: Optional[float]
    greeks_source: str  # "DXLink", "BS Theo", "Unavailable"
    pos_delta: Optional[float]  # share-equivalent delta
    pos_theta: Optional[float]  # $/day
    pos_gamma: Optional[float]
    pos_vega: Optional[float]


@dataclass(frozen=True)
class UncoveredShareLot:
    """Equity holding with >= 100 uncovered shares eligible for Covered Calls."""

    account_number: str
    symbol: str
    total_shares: float
    short_call_contracts: int
    covered_shares: int
    uncovered_shares: float
    eligible_cc_contracts: int
    strategy_bucket: str
    spot_price: Optional[float] = None
    iv_rank: Optional[float] = None
    liquidity_rating: Optional[int] = None


def _select_best_positive_quote(q: TastyQuoteSnapshot) -> Tuple[Optional[float], Optional[str]]:
    """Choose the best positive reference mark from a Tastytrade REST quote for last_good preservation."""
    if q.bid is not None and q.ask is not None and q.bid > 0 and q.ask >= q.bid:
        return (q.bid + q.ask) / 2.0, "Mid"
    if q.mark is not None and q.mark > 0:
        return q.mark, "Mark"
    if q.mid is not None and q.mid > 0:
        return q.mid, "Mid"
    if q.close_price is not None and q.close_price > 0:
        return q.close_price, "Close"
    if q.last_price is not None and q.last_price > 0:
        return q.last_price, "Last"
    return None, None


class OptionsDataService:
    """Manages OCC resolution, Tastytrade sync, and fail-closed Postgres caching."""

    def __init__(
        self,
        db_session: Session,
        *,
        client: Optional[TastytradeClient] = None,
    ):
        self.db = db_session
        self._client = client

    def _get_client(self) -> Optional[TastytradeClient]:
        if self._client is not None:
            return self._client
        creds = load_tastytrade_credentials()
        if creds is None:
            return None
        self._client = TastytradeClient(creds)
        return self._client

    def get_cached_option_snapshots(
        self,
        raw_symbols: Sequence[str],
        *,
        now_utc: Optional[datetime] = None,
    ) -> Dict[str, CachedOptionSnapshot]:
        """
        Instant 0-API-call Postgres read returning cached metadata, quotes, and Greeks
        keyed by normalized `occ_21_symbol`.
        """
        now = ensure_utc(now_utc or datetime.now(timezone.utc))
        parsed_by_occ: Dict[str, ParsedOptionContract] = {}
        for raw in raw_symbols:
            parsed = parse_option_symbol(raw)
            if parsed is not None:
                parsed_by_occ[parsed.occ_21_symbol] = parsed

        if not parsed_by_occ:
            return {}

        occ_list = list(parsed_by_occ.keys())
        rows = (
            self.db.execute(
                select(OptionInstruments).where(OptionInstruments.occ_symbol.in_(occ_list))
            )
            .scalars()
            .all()
        )
        row_map = {r.occ_symbol: r for r in rows}

        # Check AdjustedOptionDefinitions overrides (match by occ_21 or raw compact symbol)
        raw_variants = list(
            {p.occ_21_symbol for p in parsed_by_occ.values()}
            | {p.raw_symbol for p in parsed_by_occ.values()}
        )
        adj_rows = (
            self.db.execute(
                select(AdjustedOptionDefinitions).where(
                    AdjustedOptionDefinitions.occ_symbol.in_(raw_variants)
                )
            )
            .scalars()
            .all()
        )
        adj_map = {a.occ_symbol: a for a in adj_rows}

        out: Dict[str, CachedOptionSnapshot] = {}
        for occ, parsed in parsed_by_occ.items():
            row = row_map.get(occ)
            adj = adj_map.get(occ) or adj_map.get(parsed.raw_symbol)

            shares_per_contract = (
                adj.shares_per_contract
                if adj is not None
                else (row.shares_per_contract if row is not None else 100)
            )
            cash_deliverable = (
                adj.cash_deliverable
                if adj is not None
                else (row.cash_deliverable if row is not None else None)
            )
            is_adjusted = bool(
                (adj is not None)
                or (row is not None and row.is_adjusted)
                or parsed.is_adjusted_root
                or shares_per_contract != 100
                or (cash_deliverable is not None and cash_deliverable > 0)
            )

            if row is None:
                out[occ] = CachedOptionSnapshot(
                    occ_symbol=occ,
                    underlying_symbol=parsed.underlying_symbol,
                    streamer_symbol=parsed.fallback_streamer_symbol,
                    shares_per_contract=shares_per_contract,
                    cash_deliverable=cash_deliverable,
                    is_adjusted=is_adjusted,
                    strike=parsed.strike,
                    expiration=parsed.expiration,
                    option_type=parsed.option_type,
                )
                continue

            q_fresh, q_status = is_option_snapshot_fresh(
                row.quote_fetched_at,
                now_utc=now,
                max_age_minutes=OPTION_QUOTE_TTL_MINUTES,
            )
            g_fresh, g_status = is_option_snapshot_fresh(
                row.greeks_fetched_at,
                now_utc=now,
                max_age_minutes=OPTION_GREEKS_TTL_MINUTES,
            )

            out[occ] = CachedOptionSnapshot(
                occ_symbol=occ,
                underlying_symbol=row.underlying_symbol or parsed.underlying_symbol,
                streamer_symbol=row.streamer_symbol or parsed.fallback_streamer_symbol,
                shares_per_contract=shares_per_contract,
                cash_deliverable=cash_deliverable,
                is_adjusted=is_adjusted,
                strike=row.strike if row.strike is not None else parsed.strike,
                expiration=row.expiration or parsed.expiration,
                option_type=row.option_type or parsed.option_type,
                bid=row.bid if q_fresh else None,
                ask=row.ask if q_fresh else None,
                mid=row.mid if q_fresh else None,
                mark=row.mark if q_fresh else None,
                close_price=row.close_price if q_fresh else None,
                last_price=row.last_price if q_fresh else None,
                prev_close=row.prev_close if q_fresh else None,
                volume=row.volume if q_fresh else None,
                open_interest=row.open_interest if q_fresh else None,
                quote_updated_at=ensure_utc(row.quote_updated_at) if row.quote_updated_at else None,
                quote_fetched_at=ensure_utc(row.quote_fetched_at) if row.quote_fetched_at else None,
                is_quote_fresh=q_fresh,
                quote_status=q_status,
                last_good_mark=row.last_good_mark,
                last_good_source=row.last_good_source,
                last_good_at=ensure_utc(row.last_good_at) if row.last_good_at else None,
                delta=row.delta if g_fresh else None,
                gamma=row.gamma if g_fresh else None,
                theta=row.theta if g_fresh else None,
                vega=row.vega if g_fresh else None,
                rho=row.rho if g_fresh else None,
                implied_volatility=row.implied_volatility if g_fresh else None,
                greeks_fetched_at=ensure_utc(row.greeks_fetched_at) if row.greeks_fetched_at else None,
                is_greeks_fresh=g_fresh,
                greeks_status=g_status,
            )

        return out

    def get_cached_underlying_metrics(
        self,
        underlyings: Sequence[str],
        *,
        now_utc: Optional[datetime] = None,
    ) -> Dict[str, CachedUnderlyingMetrics]:
        """Instant 0-API-call Postgres read for underlying IVR, IV Index, Liquidity & Earnings."""
        now = ensure_utc(now_utc or datetime.now(timezone.utc))
        clean_syms = list(dict.fromkeys(s.strip().upper() for s in underlyings if s and s.strip()))
        if not clean_syms:
            return {}

        rows = (
            self.db.execute(
                select(UnderlyingOptionMetrics).where(
                    UnderlyingOptionMetrics.symbol.in_(clean_syms)
                )
            )
            .scalars()
            .all()
        )
        out: Dict[str, CachedUnderlyingMetrics] = {}
        cutoff = timedelta(hours=UNDERLYING_METRICS_TTL_HOURS)
        for row in rows:
            fetched = ensure_utc(row.fetched_at)
            # Outside market hours, treat metrics fetched after close as fresh too
            fresh_by_ttl = (now - fetched) <= cutoff
            fresh_off_hours = (not is_options_market_open(now)) and (
                fetched >= get_most_recent_market_close_et(now).astimezone(timezone.utc)
            )
            is_fresh = fresh_by_ttl or fresh_off_hours
            out[row.symbol] = CachedUnderlyingMetrics(
                symbol=row.symbol,
                iv_rank=row.iv_rank,
                iv_percentile=row.iv_percentile,
                iv_index=row.iv_index,
                iv_5d_change=row.iv_5d_change,
                liquidity_rating=row.liquidity_rating,
                liquidity_value=row.liquidity_value,
                beta=row.beta,
                earnings_date=row.earnings_date,
                fetched_at=fetched,
                is_fresh=is_fresh,
            )
        return out

    def refresh_options_for_positions(
        self,
        raw_symbols: Sequence[str],
        *,
        extra_underlyings: Sequence[str] = (),
        force_refresh: bool = False,
        now_utc: Optional[datetime] = None,
        dxlink_timeout_sec: float = 5.0,
    ) -> OptionsRefreshSummary:
        """
        Synchronize contract metadata, live REST Bid/Ask/Mark quotes, DXLink Greeks,
        and underlying market-metrics (IVR/Liquidity/Earnings) from Tastytrade into Postgres.
        """
        now = ensure_utc(now_utc or datetime.now(timezone.utc))
        parsed_by_occ: Dict[str, ParsedOptionContract] = {}
        for raw in raw_symbols:
            parsed = parse_option_symbol(raw)
            if parsed is not None:
                parsed_by_occ[parsed.occ_21_symbol] = parsed

        all_underlyings = sorted(
            {p.underlying_symbol for p in parsed_by_occ.values()}
            | {u.strip().upper() for u in extra_underlyings if u and u.strip()}
        )

        if not parsed_by_occ and not all_underlyings:
            return OptionsRefreshSummary(success=True, contracts_requested=0)

        client = self._get_client()
        if client is None:
            return OptionsRefreshSummary(
                success=False,
                contracts_requested=len(parsed_by_occ),
                error=(
                    "Tastytrade API credentials not configured. Set TASTYTRADE_CLIENT_SECRET and "
                    "TASTYTRADE_REFRESH_TOKEN in .streamlit/secrets.toml (local) or Cloud Run Secret Manager."
                ),
            )

        warnings: List[str] = []
        metadata_updated = 0
        quotes_updated = 0
        greeks_updated = 0
        metrics_updated = 0

        try:
            occ_list = list(parsed_by_occ.keys())
            existing_rows = (
                self.db.execute(
                    select(OptionInstruments).where(OptionInstruments.occ_symbol.in_(occ_list))
                )
                .scalars()
                .all()
                if occ_list
                else []
            )
            row_map: Dict[str, OptionInstruments] = {r.occ_symbol: r for r in existing_rows}

            # Ensure baseline DB row exists for every parsed contract
            for occ, parsed in parsed_by_occ.items():
                if occ not in row_map:
                    row = OptionInstruments(
                        occ_symbol=occ,
                        underlying_symbol=parsed.underlying_symbol,
                        streamer_symbol=parsed.fallback_streamer_symbol,
                        shares_per_contract=100,
                        is_adjusted=parsed.is_adjusted_root,
                        strike=parsed.strike,
                        expiration=parsed.expiration,
                        option_type=parsed.option_type,
                    )
                    self.db.add(row)
                    row_map[occ] = row

            # 1. Mark parsed contract metadata locally (avoids /instruments/equity-options 403 on read-only grants;
            #    OCC 21-char symbols and .ROOTYYMMDD[CP]STRIKE streamer symbols resolve deterministically,
            #    while AdjustedOptionDefinitions handles any corporate-action deliverable overrides.)
            for occ, parsed in parsed_by_occ.items():
                row = row_map[occ]
                if not row.underlying_symbol:
                    row.underlying_symbol = parsed.underlying_symbol
                if not row.streamer_symbol:
                    row.streamer_symbol = parsed.fallback_streamer_symbol
                if row.strike is None:
                    row.strike = parsed.strike
                if row.expiration is None:
                    row.expiration = parsed.expiration
                if not row.option_type:
                    row.option_type = parsed.option_type
                if row.metadata_fetched_at is None:
                    row.metadata_fetched_at = now
                    metadata_updated += 1

            # 2. Fetch batched REST quotes (Bid/Ask/Mid/Mark/Close + REST Greeks when included!)
            quotes_needed = [
                occ
                for occ in occ_list
                if force_refresh
                or not is_option_snapshot_fresh(
                    row_map[occ].quote_fetched_at,
                    now_utc=now,
                    max_age_minutes=OPTION_QUOTE_TTL_MINUTES,
                )[0]
            ]
            rest_greeks_filled: set[str] = set()
            if quotes_needed:
                try:
                    quote_map: Dict[str, TastyQuoteSnapshot] = client.get_market_data_by_type(
                        options=quotes_needed
                    )
                    for occ in quotes_needed:
                        q = quote_map.get(occ)
                        if q is None:
                            continue
                        row = row_map[occ]
                        row.bid = q.bid
                        row.ask = q.ask
                        row.mid = q.mid
                        row.mark = q.mark
                        row.close_price = q.close_price
                        row.last_price = q.last_price
                        row.prev_close = q.prev_close
                        row.volume = q.volume
                        row.open_interest = q.open_interest
                        row.quote_updated_at = q.updated_at
                        row.quote_fetched_at = now

                        # Zero-wipe protection: only update last_good_mark when a valid positive mark arrived
                        best_px, best_src = _select_best_positive_quote(q)
                        if best_px is not None:
                            row.last_good_mark = best_px
                            row.last_good_source = best_src
                            row.last_good_at = q.updated_at or now
                        quotes_updated += 1

                        # Capture REST Greeks immediately if /market-data/by-type provided them
                        if any(
                            val is not None
                            for val in (q.delta, q.gamma, q.theta, q.vega, q.implied_volatility)
                        ):
                            row.delta = q.delta
                            row.gamma = q.gamma
                            row.theta = q.theta
                            row.vega = q.vega
                            row.rho = q.rho
                            row.implied_volatility = q.implied_volatility
                            row.greeks_fetched_at = now
                            rest_greeks_filled.add(occ)
                            greeks_updated += 1
                except TastytradeAPIError as exc:
                    warnings.append(f"REST option quotes fetch failed: {exc}")

            # 3. Fetch batched DXLink Greeks snapshot ONLY for any contracts whose Greeks were not returned via REST
            greeks_needed_occ = [
                occ
                for occ in occ_list
                if occ not in rest_greeks_filled
                and (
                    force_refresh
                    or not is_option_snapshot_fresh(
                        row_map[occ].greeks_fetched_at,
                        now_utc=now,
                        max_age_minutes=OPTION_GREEKS_TTL_MINUTES,
                    )[0]
                )
            ]
            if greeks_needed_occ:
                streamer_to_occ: Dict[str, str] = {}
                for occ in greeks_needed_occ:
                    sym = row_map[occ].streamer_symbol or parsed_by_occ[occ].fallback_streamer_symbol
                    if sym:
                        streamer_to_occ[sym] = occ

                if streamer_to_occ:
                    try:
                        greeks_map, _ = client.get_dxlink_greeks_snapshot(
                            list(streamer_to_occ.keys()),
                            timeout_sec=dxlink_timeout_sec,
                            include_quotes=False,
                        )
                        for streamer_sym, g in greeks_map.items():
                            occ = streamer_to_occ.get(streamer_sym)
                            if occ is None:
                                continue
                            has_any_greek = any(
                                val is not None
                                for val in (g.delta, g.gamma, g.theta, g.vega, g.implied_volatility)
                            )
                            if not has_any_greek:
                                continue
                            row = row_map[occ]
                            row.delta = g.delta
                            row.gamma = g.gamma
                            row.theta = g.theta
                            row.vega = g.vega
                            row.rho = g.rho
                            row.implied_volatility = g.implied_volatility
                            row.greeks_fetched_at = now
                            greeks_updated += 1
                    except TastytradeAPIError as exc:
                        warnings.append(
                            f"DXLink Greeks snapshot unavailable ({exc}); REST quotes & BS fallback still active."
                        )

            # 4. Fetch batched underlying Market Metrics (IVR, IV Percentile, Liquidity, Earnings)
            if all_underlyings:
                existing_metrics = {
                    m.symbol: m
                    for m in self.db.execute(
                        select(UnderlyingOptionMetrics).where(
                            UnderlyingOptionMetrics.symbol.in_(all_underlyings)
                        )
                    )
                    .scalars()
                    .all()
                }
                metrics_cutoff = now - timedelta(hours=UNDERLYING_METRICS_TTL_HOURS)
                metrics_needed = [
                    sym
                    for sym in all_underlyings
                    if force_refresh
                    or sym not in existing_metrics
                    or ensure_utc(existing_metrics[sym].fetched_at) < metrics_cutoff
                ]
                if metrics_needed:
                    try:
                        metric_map: Dict[str, TastyMarketMetric] = client.get_market_metrics(
                            metrics_needed
                        )
                        for sym, m in metric_map.items():
                            mrow = existing_metrics.get(sym)
                            if mrow is None:
                                mrow = UnderlyingOptionMetrics(symbol=sym, fetched_at=now)
                                self.db.add(mrow)
                                existing_metrics[sym] = mrow
                            mrow.iv_rank = m.iv_rank
                            mrow.iv_percentile = m.iv_percentile
                            mrow.iv_index = m.iv_index
                            mrow.iv_5d_change = m.iv_5d_change
                            mrow.liquidity_rating = m.liquidity_rating
                            mrow.liquidity_value = m.liquidity_value
                            mrow.beta = m.beta
                            mrow.earnings_date = m.earnings_date
                            mrow.fetched_at = now
                            metrics_updated += 1
                    except TastytradeAPIError as exc:
                        warnings.append(f"Underlying market metrics fetch failed: {exc}")

            self.db.commit()
            return OptionsRefreshSummary(
                success=True,
                contracts_requested=len(parsed_by_occ),
                metadata_updated=metadata_updated,
                quotes_updated=quotes_updated,
                greeks_updated=greeks_updated,
                metrics_updated=metrics_updated,
                warnings=tuple(warnings),
            )
        except Exception as exc:
            self.db.rollback()
            logger.exception("Options refresh failed unexpectedly")
            return OptionsRefreshSummary(
                success=False,
                contracts_requested=len(parsed_by_occ),
                warnings=tuple(warnings),
                error=str(exc),
            )


def compute_option_position_metrics(
    *,
    account_number: str,
    raw_symbol: str,
    description: str,
    quantity: float,
    avg_cost: Optional[float],
    basis: Optional[float],
    snapshot: Optional[CachedOptionSnapshot],
    underlying_spot: Optional[float],
    underlying_metrics: Optional[CachedUnderlyingMetrics] = None,
    valuation_mode: str = VALUATION_SMART_MID,
    risk_free_rate: float = DEFAULT_RISK_FREE_RATE,
    div_yield: float = 0.0,
    today_et: Optional[date] = None,
) -> Optional[OptionPositionAnalytics]:
    """
    Compute complete live valuation, BS cross-check, moneyness, DTE, Long/Short P/L,
    and position-scaled Greeks for a held option position.
    """
    parsed = parse_option_symbol(raw_symbol)
    if parsed is None:
        return None

    ref_today = today_et or datetime.now(EASTERN_TZ).date()
    exp_date = (snapshot.expiration if snapshot and snapshot.expiration else parsed.expiration)
    strike = (snapshot.strike if snapshot and snapshot.strike is not None else parsed.strike)
    opt_type = (snapshot.option_type if snapshot and snapshot.option_type else parsed.option_type)
    underlying = (
        snapshot.underlying_symbol
        if snapshot and snapshot.underlying_symbol
        else parsed.underlying_symbol
    )
    shares_per_contract = snapshot.shares_per_contract if snapshot else 100
    cash_deliverable = snapshot.cash_deliverable if snapshot else None
    is_adjusted = bool(
        (snapshot and snapshot.is_adjusted)
        or parsed.is_adjusted_root
        or shares_per_contract != 100
    )

    dte = (exp_date - ref_today).days
    if dte < 0:
        dte_status = "EXPIRED"
    elif dte <= OPTION_WATCH_DTE_THRESHOLD:
        dte_status = "WATCH_21D"
    else:
        dte_status = "NORMAL"

    t_years = max(0.0, (dte + 0.25) / 365.0) if dte >= 0 else 0.0
    underlying_iv_idx = underlying_metrics.iv_index if underlying_metrics else None

    valuation = resolve_option_valuation(
        quantity=quantity,
        valuation_mode=valuation_mode,
        is_quote_fresh=bool(snapshot and snapshot.is_quote_fresh),
        bid=snapshot.bid if snapshot else None,
        ask=snapshot.ask if snapshot else None,
        mid=snapshot.mid if snapshot else None,
        mark=snapshot.mark if snapshot else None,
        close_price=snapshot.close_price if snapshot else None,
        last_price=snapshot.last_price if snapshot else None,
        last_good_mark=snapshot.last_good_mark if snapshot else None,
        spot=underlying_spot,
        strike=strike,
        t_years=t_years,
        option_type=opt_type,
        contract_iv=snapshot.implied_volatility if snapshot else None,
        underlying_iv_index=underlying_iv_idx,
        risk_free_rate=risk_free_rate,
        div_yield=div_yield,
    )

    # Intrinsic / Extrinsic & Moneyness
    intrinsic_ps: Optional[float] = None
    extrinsic_ps: Optional[float] = None
    moneyness = "—"
    pct_to_strike: Optional[float] = None

    if underlying_spot is not None and underlying_spot > 0:
        intrinsic_ps = compute_intrinsic_value(underlying_spot, strike, opt_type)
        if valuation.price is not None:
            extrinsic_ps = max(0.0, valuation.price - intrinsic_ps)
        pct_to_strike = ((strike - underlying_spot) / underlying_spot) * 100.0
        if abs(pct_to_strike) <= 2.0:
            moneyness = "ATM"
        elif intrinsic_ps > 0.0:
            moneyness = "ITM"
        else:
            moneyness = "OTM"

    # Normalize avg_cost per share if missing but basis is present
    eff_avg_cost = avg_cost
    if eff_avg_cost is None and basis is not None and quantity != 0:
        eff_avg_cost = abs(float(basis) / (float(quantity) * shares_per_contract))

    qty = float(quantity)
    is_short = qty < 0.0
    direction = "SHORT" if is_short else "LONG"

    # Valuation & P/L
    live_mv: Optional[float] = None
    unrealized_pl: Optional[float] = None
    unrealized_pl_pct: Optional[float] = None
    pct_credit_captured: Optional[float] = None

    if valuation.is_available and valuation.price is not None:
        px = float(valuation.price)
        live_mv = qty * px * shares_per_contract
        if eff_avg_cost is not None:
            if is_short:
                unrealized_pl = (eff_avg_cost - px) * abs(qty) * shares_per_contract
                if eff_avg_cost > 0:
                    pct_credit_captured = ((eff_avg_cost - px) / eff_avg_cost) * 100.0
                    unrealized_pl_pct = pct_credit_captured
            else:
                unrealized_pl = (px - eff_avg_cost) * qty * shares_per_contract
                if eff_avg_cost > 0:
                    unrealized_pl_pct = ((px - eff_avg_cost) / eff_avg_cost) * 100.0

    # Greeks: live DXLink when fresh, else BS theoretical fallback (clearly badged!)
    delta: Optional[float] = None
    gamma: Optional[float] = None
    theta: Optional[float] = None
    vega: Optional[float] = None
    iv_out: Optional[float] = None
    greeks_source = "Unavailable"

    if snapshot is not None and snapshot.is_greeks_fresh and snapshot.delta is not None:
        delta = snapshot.delta
        gamma = snapshot.gamma
        theta = snapshot.theta
        vega = snapshot.vega
        iv_out = snapshot.implied_volatility
        greeks_source = "DXLink"
    elif valuation.bs_fallback_greeks is not None:
        bs_g = valuation.bs_fallback_greeks
        delta = bs_g.delta
        gamma = bs_g.gamma
        theta = bs_g.theta
        vega = bs_g.vega
        iv_out = bs_g.sigma_used
        greeks_source = "Theoretical"

    pos_delta = (delta * qty * shares_per_contract) if delta is not None else None
    pos_theta = (theta * qty * shares_per_contract) if theta is not None else None
    pos_gamma = (gamma * qty * shares_per_contract) if gamma is not None else None
    pos_vega = (vega * qty * shares_per_contract) if vega is not None else None

    return OptionPositionAnalytics(
        account_number=account_number,
        raw_symbol=raw_symbol,
        occ_symbol=parsed.occ_21_symbol,
        underlying_symbol=underlying,
        description=description or "",
        quantity=qty,
        direction=direction,
        option_type=opt_type,
        strike=strike,
        expiration=exp_date,
        dte=dte,
        dte_status=dte_status,
        shares_per_contract=shares_per_contract,
        cash_deliverable=cash_deliverable,
        is_adjusted=is_adjusted,
        spot_price=underlying_spot,
        valuation=valuation,
        bid=snapshot.bid if (snapshot and snapshot.is_quote_fresh) else None,
        ask=snapshot.ask if (snapshot and snapshot.is_quote_fresh) else None,
        quote_status=snapshot.quote_status if snapshot else "Unfetched",
        quote_fetched_at=snapshot.quote_fetched_at if snapshot else None,
        intrinsic_per_share=intrinsic_ps,
        extrinsic_per_share=extrinsic_ps,
        moneyness=moneyness,
        pct_to_strike=pct_to_strike,
        avg_cost=eff_avg_cost,
        basis=basis,
        live_market_value=live_mv,
        unrealized_pl_dollars=unrealized_pl,
        unrealized_pl_pct=unrealized_pl_pct,
        pct_credit_captured=pct_credit_captured,
        delta=delta,
        gamma=gamma,
        theta=theta,
        vega=vega,
        implied_volatility=iv_out,
        greeks_source=greeks_source,
        pos_delta=pos_delta,
        pos_theta=pos_theta,
        pos_gamma=pos_gamma,
        pos_vega=pos_vega,
    )


def compute_uncovered_share_lots(
    equity_positions: Sequence[Dict[str, Any]],
    option_positions: Sequence[OptionPositionAnalytics],
    *,
    bucket_by_symbol: Optional[Dict[str, str]] = None,
    spot_by_symbol: Optional[Dict[str, Optional[float]]] = None,
    metrics_by_symbol: Optional[Dict[str, CachedUnderlyingMetrics]] = None,
) -> List[UncoveredShareLot]:
    """
    Identify equity share lots per `(account_number, symbol)` with >= 100 uncovered
    shares available for selling Covered Calls.
    """
    short_calls_by_acct_sym: Dict[Tuple[str, str], int] = {}
    covered_shares_by_acct_sym: Dict[Tuple[str, str], int] = {}

    for opt in option_positions:
        if opt.option_type == "C" and opt.quantity < 0 and opt.dte >= 0:
            key = (opt.account_number, opt.underlying_symbol.upper())
            contracts = int(abs(round(opt.quantity)))
            short_calls_by_acct_sym[key] = short_calls_by_acct_sym.get(key, 0) + contracts
            covered_shares_by_acct_sym[key] = (
                covered_shares_by_acct_sym.get(key, 0) + contracts * opt.shares_per_contract
            )

    lots: List[UncoveredShareLot] = []
    for eq in equity_positions:
        acct = str(eq.get("account_number") or "")
        sym = str(eq.get("symbol") or "").strip().upper()
        qty = float(eq.get("quantity") or 0.0)
        if not acct or not sym or qty < 100.0:
            continue

        key = (acct, sym)
        short_calls = short_calls_by_acct_sym.get(key, 0)
        covered_sh = covered_shares_by_acct_sym.get(key, 0)
        uncovered = max(0.0, qty - covered_sh)
        eligible_contracts = int(math.floor(uncovered / 100.0))
        if eligible_contracts <= 0:
            continue

        bucket = (bucket_by_symbol or {}).get(sym, "Unassigned")
        spot = (spot_by_symbol or {}).get(sym)
        metric = (metrics_by_symbol or {}).get(sym)
        lots.append(
            UncoveredShareLot(
                account_number=acct,
                symbol=sym,
                total_shares=qty,
                short_call_contracts=short_calls,
                covered_shares=covered_sh,
                uncovered_shares=uncovered,
                eligible_cc_contracts=eligible_contracts,
                strategy_bucket=bucket,
                spot_price=spot,
                iv_rank=metric.iv_rank if metric else None,
                liquidity_rating=metric.liquidity_rating if metric else None,
            )
        )

    lots.sort(key=lambda x: (-x.eligible_cc_contracts, x.symbol, x.account_number))
    return lots
