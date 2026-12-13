"""
Reliable, fail-closed MarketDataService for Tactical Portfolio Engine.

Enforces strict Price Integrity:
- Resolves broker/raw symbols via the global TickerMappings table before calling yfinance.
- Shares canonical per-symbol UTC-timestamped snapshots in `ticker_prices_live`
  with a configurable staleness cutoff (default: 15 minutes).
- Always returns typed `PriceQuote` / `HistoricalDataResult` objects with explicit
  UTC timestamps (rendered in Eastern Time in the UI).
- Fails closed: stale, missing, NaN/non-positive, or failed fetches return `price=None`
  and never fall back to outdated prices.
- Explicit refresh (`force_refresh=True`) always queries yfinance live and invalidates
  any existing DB snapshot for symbols whose live fetch fails.
"""
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import logging
import math
import time
from typing import Any, Dict, Iterable, List, Optional, Tuple
from zoneinfo import ZoneInfo

import pandas as pd
from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

try:
    import yfinance as yf
    _yfinance_available = True
except ImportError:
    yf = None  # type: ignore
    _yfinance_available = False

from models import TickerMappings, TickerPricesLive

logger = logging.getLogger(__name__)

DEFAULT_MAX_AGE_MINUTES = 15
YAHOO_FINANCE_BROKER = "Yahoo Finance"
EASTERN_TZ = ZoneInfo("America/New_York")


def ensure_utc(dt: datetime) -> datetime:
    """Ensure a datetime object is timezone-aware in UTC."""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def format_et_timestamp(dt: Optional[datetime]) -> str:
    """Format a datetime in US Eastern Time with explicit timezone label."""
    if dt is None:
        return "Never"
    et_dt = ensure_utc(dt).astimezone(EASTERN_TZ)
    return et_dt.strftime("%Y-%m-%d %I:%M:%S %p %Z")


def _validate_price(value: Any) -> Optional[float]:
    """Return a finite, strictly positive float or None."""
    if value is None or isinstance(value, bool):
        return None
    try:
        numeric = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(numeric) or numeric <= 0.0:
        return None
    return numeric


@dataclass(frozen=True)
class PriceQuote:
    """Immutable, fail-closed live price quote with explicit UTC timestamp."""

    raw_symbol: str
    provider_symbol: str
    price: Optional[float]
    fetched_at: Optional[datetime]
    previous_close: Optional[float] = None
    is_stale: bool = False
    error: Optional[str] = None

    @property
    def is_available(self) -> bool:
        """True only when a valid, fresh price and timestamp are present."""
        return (
            self.price is not None
            and not self.is_stale
            and self.error is None
            and self.fetched_at is not None
        )

    @property
    def daily_change_pct(self) -> Optional[float]:
        """Daily percentage change vs previous_close, or None if unavailable."""
        if (
            not self.is_available
            or self.price is None
            or self.previous_close is None
            or self.previous_close <= 0
        ):
            return None
        return ((self.price - self.previous_close) / self.previous_close) * 100.0

    @property
    def fetched_at_et_str(self) -> str:
        """Formatted Eastern Time string for UI display."""
        return format_et_timestamp(self.fetched_at)


@dataclass(frozen=True)
class HistoricalDataResult:
    """Immutable historical OHLCV fetch result with explicit UTC timestamp."""

    raw_symbol: str
    provider_symbol: str
    data: Optional[pd.DataFrame]
    fetched_at: datetime
    error: Optional[str] = None

    @property
    def is_available(self) -> bool:
        return (
            self.data is not None
            and not self.data.empty
            and self.error is None
        )

    @property
    def fetched_at_et_str(self) -> str:
        return format_et_timestamp(self.fetched_at)


class MarketDataService:
    """
    Fail-closed on-demand market data service backed by shared UTC snapshots
    in `ticker_prices_live` and symbol translation via `ticker_mappings`.
    """

    def __init__(
        self,
        session: Session,
        max_age_minutes: int = DEFAULT_MAX_AGE_MINUTES,
        max_retries: int = 2,
        retry_delay_seconds: float = 1.0,
    ):
        self.session = session
        self.max_age_minutes = max_age_minutes
        self.max_retries = max_retries
        self.retry_delay_seconds = retry_delay_seconds

        if not _yfinance_available:
            logger.error("yfinance library not installed. MarketDataService cannot fetch live data.")

    # ------------------------------------------------------------------
    # Symbol Resolution (TickerMappings)
    # ------------------------------------------------------------------

    def resolve_symbols(
        self,
        symbols: Iterable[str],
        broker_name: Optional[str] = None,
    ) -> Dict[str, str]:
        """
        Resolve raw symbols to Yahoo Finance provider symbols via `ticker_mappings`.

        Lookup priority for each normalized symbol:
        1. Exact `(broker_name, raw_symbol)` match when `broker_name` is provided.
        2. Fallback `('Yahoo Finance', raw_symbol)` match.
        3. When `broker_name` is None (broker-agnostic lookup), any matching `raw_symbol`
           in `ticker_mappings`.
        4. Normalized `raw_symbol` unchanged.
        """
        normalized: List[str] = []
        seen = set()
        for sym in symbols:
            if not sym:
                continue
            clean = sym.strip().upper()
            if clean and clean not in seen:
                seen.add(clean)
                normalized.append(clean)

        if not normalized:
            return {}

        broker_map: Dict[str, str] = {}
        yahoo_map: Dict[str, str] = {}
        any_broker_map: Dict[str, str] = {}

        try:
            if broker_name:
                broker_candidates = [YAHOO_FINANCE_BROKER]
                if broker_name != YAHOO_FINANCE_BROKER:
                    broker_candidates.insert(0, broker_name)
                stmt = select(TickerMappings).where(
                    func.upper(TickerMappings.raw_symbol).in_(normalized),
                    TickerMappings.broker_name.in_(broker_candidates),
                )
            else:
                stmt = select(TickerMappings).where(
                    func.upper(TickerMappings.raw_symbol).in_(normalized),
                )
            rows = self.session.execute(stmt).scalars().all()
            for row in rows:
                raw_key = row.raw_symbol.strip().upper()
                provider_val = row.provider_symbol.strip().upper()
                if not provider_val:
                    continue
                if broker_name and row.broker_name == broker_name:
                    broker_map[raw_key] = provider_val
                elif row.broker_name == YAHOO_FINANCE_BROKER:
                    yahoo_map[raw_key] = provider_val
                elif raw_key not in any_broker_map:
                    any_broker_map[raw_key] = provider_val
        except Exception as exc:
            logger.warning(f"Failed to query TickerMappings (falling back to raw symbols): {exc}")

        resolved: Dict[str, str] = {}
        for raw in normalized:
            resolved[raw] = (
                broker_map.get(raw)
                or yahoo_map.get(raw)
                or (any_broker_map.get(raw) if broker_name is None else None)
                or raw
            )
        return resolved

    def resolve_symbol(self, symbol: str, broker_name: Optional[str] = None) -> str:
        """Resolve a single raw symbol to its provider symbol."""
        clean = (symbol or "").strip().upper()
        if not clean:
            return ""
        mapping = self.resolve_symbols([clean], broker_name=broker_name)
        return mapping.get(clean, clean)

    # ------------------------------------------------------------------
    # Public Quote API
    # ------------------------------------------------------------------

    def get_quotes(
        self,
        symbols: Iterable[str],
        broker_name: Optional[str] = None,
        max_age_minutes: Optional[int] = None,
        force_refresh: bool = False,
        auto_fetch_missing: bool = True,
    ) -> Dict[str, PriceQuote]:
        """
        Retrieve fail-closed `PriceQuote` objects keyed by normalized raw symbol.

        Behavior:
        - `force_refresh=True`: Always bypasses DB reads, pulls every requested symbol
          live from yfinance, upserts successes to `ticker_prices_live`, and deletes
          any stale DB rows for symbols whose live pull failed.
        - `force_refresh=False`: Reads shared snapshots from `ticker_prices_live`.
          Rows within `max_age_minutes` are returned immediately with their exact UTC
          `fetched_at`. Missing or stale (> `max_age_minutes`) symbols are either
          live-fetched (`auto_fetch_missing=True`) or returned fail-closed with
          `price=None, is_stale=True` (`auto_fetch_missing=False`).
        """
        ttl_minutes = self.max_age_minutes if max_age_minutes is None else max_age_minutes
        resolved_map = self.resolve_symbols(symbols, broker_name=broker_name)
        if not resolved_map:
            return {}

        now_utc = datetime.now(timezone.utc)
        cutoff_utc = now_utc - timedelta(minutes=ttl_minutes)
        quotes: Dict[str, PriceQuote] = {}

        if force_refresh:
            to_fetch_raw = list(resolved_map.keys())
        else:
            provider_symbols = list(dict.fromkeys(resolved_map.values()))
            db_rows = self._read_db_snapshots(provider_symbols)
            to_fetch_raw = []

            for raw_sym, prov_sym in resolved_map.items():
                row = db_rows.get(prov_sym)
                if row is not None and row.fetched_at is not None:
                    row_ts = ensure_utc(row.fetched_at)
                    valid_price = _validate_price(row.price)
                    if valid_price is not None and row_ts >= cutoff_utc:
                        quotes[raw_sym] = PriceQuote(
                            raw_symbol=raw_sym,
                            provider_symbol=prov_sym,
                            price=valid_price,
                            fetched_at=row_ts,
                            previous_close=_validate_price(row.previous_close),
                            is_stale=False,
                            error=None,
                        )
                        continue
                    # Stale snapshot
                    if auto_fetch_missing:
                        to_fetch_raw.append(raw_sym)
                    else:
                        quotes[raw_sym] = PriceQuote(
                            raw_symbol=raw_sym,
                            provider_symbol=prov_sym,
                            price=None,
                            fetched_at=row_ts,
                            previous_close=None,
                            is_stale=True,
                            error=f"Price stale (older than {ttl_minutes} minutes)",
                        )
                else:
                    # Missing snapshot
                    if auto_fetch_missing:
                        to_fetch_raw.append(raw_sym)
                    else:
                        quotes[raw_sym] = PriceQuote(
                            raw_symbol=raw_sym,
                            provider_symbol=prov_sym,
                            price=None,
                            fetched_at=None,
                            previous_close=None,
                            is_stale=True,
                            error="No recent price available",
                        )

        if to_fetch_raw:
            providers_to_fetch = list(dict.fromkeys(resolved_map[r] for r in to_fetch_raw))
            live_results = self._fetch_live_batch(providers_to_fetch)

            # Persist successes and invalidate failures atomically
            try:
                existing_rows = self._read_db_snapshots(providers_to_fetch)
                for prov_sym, (price, prev_close, fetched_at, err) in live_results.items():
                    if price is not None and err is None:
                        existing = existing_rows.get(prov_sym)
                        if existing is not None:
                            existing.price = price
                            existing.previous_close = prev_close
                            existing.fetched_at = fetched_at
                        else:
                            self.session.add(
                                TickerPricesLive(
                                    symbol=prov_sym,
                                    price=price,
                                    previous_close=prev_close,
                                    fetched_at=fetched_at,
                                )
                            )
                    else:
                        # Fail-closed: purge any stale DB row for symbols that failed refresh
                        if prov_sym in existing_rows:
                            self.session.execute(
                                delete(TickerPricesLive).where(TickerPricesLive.symbol == prov_sym)
                            )
                self.session.commit()
            except Exception as exc:
                self.session.rollback()
                logger.error(f"Failed to persist live price snapshots: {exc}", exc_info=True)

            for raw_sym in to_fetch_raw:
                prov_sym = resolved_map[raw_sym]
                price, prev_close, fetched_at, err = live_results.get(
                    prov_sym,
                    (None, None, datetime.now(timezone.utc), "Live fetch returned no result"),
                )
                quotes[raw_sym] = PriceQuote(
                    raw_symbol=raw_sym,
                    provider_symbol=prov_sym,
                    price=price if err is None else None,
                    fetched_at=fetched_at if (price is not None and err is None) else None,
                    previous_close=prev_close if err is None else None,
                    is_stale=False,
                    error=err,
                )

        return quotes

    def get_quote(
        self,
        symbol: str,
        broker_name: Optional[str] = None,
        max_age_minutes: Optional[int] = None,
        force_refresh: bool = False,
        auto_fetch_missing: bool = True,
    ) -> PriceQuote:
        """Convenience wrapper for fetching a single symbol's `PriceQuote`."""
        clean = (symbol or "").strip().upper()
        if not clean:
            return PriceQuote(
                raw_symbol="",
                provider_symbol="",
                price=None,
                fetched_at=None,
                error="Empty symbol provided",
            )
        results = self.get_quotes(
            [clean],
            broker_name=broker_name,
            max_age_minutes=max_age_minutes,
            force_refresh=force_refresh,
            auto_fetch_missing=auto_fetch_missing,
        )
        return results[clean]

    def refresh_quotes(
        self,
        symbols: Iterable[str],
        broker_name: Optional[str] = None,
    ) -> Dict[str, PriceQuote]:
        """Explicitly force a live yfinance pull for all supplied symbols."""
        return self.get_quotes(
            symbols,
            broker_name=broker_name,
            force_refresh=True,
            auto_fetch_missing=True,
        )

    # ------------------------------------------------------------------
    # Historical Data & Metadata (On-Demand with UTC Timestamp)
    # ------------------------------------------------------------------

    def get_historical_data(
        self,
        symbol: str,
        period: str = "1mo",
        interval: str = "1d",
        broker_name: Optional[str] = None,
    ) -> HistoricalDataResult:
        """
        Fetch live historical OHLCV data on-demand with an explicit UTC timestamp.
        Used by indicators (e.g., Phase 3 TQQQ EMAs & ADX) and anchor calculations.
        """
        raw_sym = (symbol or "").strip().upper()
        now_utc = datetime.now(timezone.utc)
        if not raw_sym:
            return HistoricalDataResult(
                raw_symbol="",
                provider_symbol="",
                data=None,
                fetched_at=now_utc,
                error="Empty symbol provided",
            )

        prov_sym = self.resolve_symbol(raw_sym, broker_name=broker_name)
        if not _yfinance_available:
            return HistoricalDataResult(
                raw_symbol=raw_sym,
                provider_symbol=prov_sym,
                data=None,
                fetched_at=now_utc,
                error="yfinance library is not installed",
            )

        last_error: Optional[str] = None
        for attempt in range(self.max_retries + 1):
            try:
                ticker = yf.Ticker(prov_sym)
                hist = ticker.history(period=period, interval=interval)
                fetched_at = datetime.now(timezone.utc)
                if hist is None or hist.empty:
                    return HistoricalDataResult(
                        raw_symbol=raw_sym,
                        provider_symbol=prov_sym,
                        data=None,
                        fetched_at=fetched_at,
                        error=f"No historical data returned for {prov_sym}",
                    )
                return HistoricalDataResult(
                    raw_symbol=raw_sym,
                    provider_symbol=prov_sym,
                    data=hist,
                    fetched_at=fetched_at,
                    error=None,
                )
            except Exception as exc:
                last_error = str(exc)
                logger.warning(
                    f"Historical fetch attempt {attempt + 1} failed for {prov_sym}: {exc}"
                )
                if attempt < self.max_retries:
                    time.sleep(self.retry_delay_seconds * (attempt + 1))

        return HistoricalDataResult(
            raw_symbol=raw_sym,
            provider_symbol=prov_sym,
            data=None,
            fetched_at=datetime.now(timezone.utc),
            error=last_error or f"Failed to fetch historical data for {prov_sym}",
        )

    def get_historical_data_batch(
        self,
        symbols: Iterable[str],
        period: str = "2y",
        interval: str = "1d",
        broker_name: Optional[str] = None,
    ) -> Dict[str, HistoricalDataResult]:
        """
        Batch-fetch historical OHLCV DataFrames for multiple symbols via a single
        `yf.download` call with per-symbol fallback for any missed ticker.

        Returns `{UPPER_RAW_SYMBOL: HistoricalDataResult}` with strict fail-closed
        handling for any symbol that fails to load.
        """
        raw_list = list(
            dict.fromkeys(
                (s or "").strip().upper() for s in symbols if s and str(s).strip()
            )
        )
        if not raw_list:
            return {}

        now_utc = datetime.now(timezone.utc)
        resolved_map = self.resolve_symbols(raw_list, broker_name=broker_name)

        if not _yfinance_available:
            return {
                raw: HistoricalDataResult(
                    raw_symbol=raw,
                    provider_symbol=resolved_map.get(raw, raw),
                    data=None,
                    fetched_at=now_utc,
                    error="yfinance library is not installed",
                )
                for raw in raw_list
            }

        unique_prov = list(dict.fromkeys(resolved_map[r] for r in raw_list))

        if len(unique_prov) == 1:
            single_raw = raw_list[0]
            single_res = self.get_historical_data(
                single_raw,
                period=period,
                interval=interval,
                broker_name=broker_name,
            )
            return {
                raw: HistoricalDataResult(
                    raw_symbol=raw,
                    provider_symbol=single_res.provider_symbol,
                    data=single_res.data.copy() if single_res.data is not None else None,
                    fetched_at=single_res.fetched_at,
                    error=single_res.error,
                )
                for raw in raw_list
            }

        batch_df = None
        for attempt in range(self.max_retries):
            try:
                batch_df = yf.download(
                    tickers=unique_prov,
                    period=period,
                    interval=interval,
                    group_by="ticker",
                    auto_adjust=True,
                    progress=False,
                    threads=True,
                )
                break
            except Exception as exc:
                logger.warning(f"Batch historical yf.download attempt {attempt + 1} failed: {exc}")
                if attempt < self.max_retries - 1:
                    time.sleep(self.retry_delay_seconds)

        batch_ts = datetime.now(timezone.utc)
        by_prov: Dict[str, HistoricalDataResult] = {}
        missing_prov: List[str] = []

        if batch_df is not None and not batch_df.empty:
            for prov in unique_prov:
                sub_df = self._extract_ohlcv_from_batch_df(batch_df, prov)
                if sub_df is not None and not sub_df.empty:
                    by_prov[prov] = HistoricalDataResult(
                        raw_symbol=prov,
                        provider_symbol=prov,
                        data=sub_df,
                        fetched_at=batch_ts,
                        error=None,
                    )
                else:
                    missing_prov.append(prov)
        else:
            missing_prov = list(unique_prov)

        for prov in missing_prov:
            by_prov[prov] = self.get_historical_data(
                prov,
                period=period,
                interval=interval,
                broker_name=YAHOO_FINANCE_BROKER,
            )

        results: Dict[str, HistoricalDataResult] = {}
        for raw in raw_list:
            prov = resolved_map[raw]
            prov_res = by_prov[prov]
            results[raw] = HistoricalDataResult(
                raw_symbol=raw,
                provider_symbol=prov,
                data=prov_res.data.copy() if prov_res.data is not None else None,
                fetched_at=prov_res.fetched_at,
                error=prov_res.error,
            )
        return results

    @staticmethod
    def _extract_ohlcv_from_batch_df(
        batch_df: pd.DataFrame, symbol: str
    ) -> Optional[pd.DataFrame]:
        """Extract a clean single-symbol OHLCV DataFrame from a batched yf.download result."""
        try:
            if isinstance(batch_df.columns, pd.MultiIndex):
                top_level = batch_df.columns.get_level_values(0)
                second_level = batch_df.columns.get_level_values(1)
                if symbol in top_level:
                    sub = batch_df[symbol].copy()
                elif symbol in second_level:
                    sub = batch_df.xs(symbol, axis=1, level=1).copy()
                else:
                    return None
            else:
                sub = batch_df.copy()

            if sub is None or sub.empty:
                return None
            if not {"High", "Low", "Close"}.issubset(set(sub.columns)):
                return None
            sub = sub.dropna(subset=["High", "Low", "Close"], how="any")
            return sub if not sub.empty else None
        except Exception:
            return None

    def get_ticker_info(
        self,
        symbol: str,
        broker_name: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        """Fetch basic metadata for a symbol via yfinance using TickerMappings resolution."""
        raw_sym = (symbol or "").strip().upper()
        if not raw_sym or not _yfinance_available:
            return None
        prov_sym = self.resolve_symbol(raw_sym, broker_name=broker_name)
        try:
            info = yf.Ticker(prov_sym).info
            if not info:
                return None
            return {
                "symbol": info.get("symbol", prov_sym),
                "shortName": info.get("shortName"),
                "longName": info.get("longName"),
                "sector": info.get("sector"),
                "industry": info.get("industry"),
                "marketCap": info.get("marketCap"),
                "currency": info.get("currency"),
                "exchange": info.get("exchange"),
                "quoteType": info.get("quoteType"),
            }
        except Exception as exc:
            logger.error(f"Failed to get ticker info for {prov_sym}: {exc}")
            return None

    # ------------------------------------------------------------------
    # Internal DB & yfinance Helpers
    # ------------------------------------------------------------------

    def _read_db_snapshots(
        self, provider_symbols: List[str]
    ) -> Dict[str, TickerPricesLive]:
        if not provider_symbols:
            return {}
        try:
            stmt = select(TickerPricesLive).where(
                TickerPricesLive.symbol.in_(provider_symbols)
            )
            rows = self.session.execute(stmt).scalars().all()
            return {row.symbol.upper(): row for row in rows}
        except Exception as exc:
            logger.error(f"Failed to read ticker_prices_live snapshots: {exc}")
            return {}

    def _fetch_live_batch(
        self, provider_symbols: List[str]
    ) -> Dict[str, Tuple[Optional[float], Optional[float], datetime, Optional[str]]]:
        """
        Fetch live prices for one or more provider symbols with per-symbol failure isolation.
        Returns `{provider_symbol: (price, previous_close, fetched_at_utc, error)}`.
        """
        unique_symbols = list(dict.fromkeys(provider_symbols))
        now_utc = datetime.now(timezone.utc)

        if not _yfinance_available:
            return {
                sym: (None, None, now_utc, "yfinance library is not installed")
                for sym in unique_symbols
            }

        results: Dict[str, Tuple[Optional[float], Optional[float], datetime, Optional[str]]] = {}

        if len(unique_symbols) == 1:
            sym = unique_symbols[0]
            results[sym] = self._fetch_single_live(sym)
            return results

        # Multi-symbol batch via yf.download for speed & rate-limit friendliness
        batch_df = None
        for attempt in range(self.max_retries):
            try:
                batch_df = yf.download(
                    tickers=unique_symbols,
                    period="5d",
                    interval="1d",
                    group_by="ticker",
                    auto_adjust=False,
                    progress=False,
                    threads=True,
                )
                break
            except Exception as exc:
                logger.warning(f"Batch yf.download attempt {attempt + 1} failed: {exc}")
                if attempt < self.max_retries - 1:
                    time.sleep(self.retry_delay_seconds)

        batch_ts = datetime.now(timezone.utc)
        missing_for_fallback: List[str] = []

        if batch_df is not None and not batch_df.empty:
            for sym in unique_symbols:
                price, prev_close = self._extract_from_batch_df(batch_df, sym)
                if price is not None:
                    results[sym] = (price, prev_close, batch_ts, None)
                else:
                    missing_for_fallback.append(sym)
        else:
            missing_for_fallback = list(unique_symbols)

        # Isolated per-symbol fallback for any ticker missed by batch download
        for sym in missing_for_fallback:
            results[sym] = self._fetch_single_live(sym)

        return results

    @staticmethod
    def _extract_from_batch_df(
        batch_df: pd.DataFrame, symbol: str
    ) -> Tuple[Optional[float], Optional[float]]:
        """Extract latest valid Close and previous Close for `symbol` from yf.download DataFrame."""
        try:
            if isinstance(batch_df.columns, pd.MultiIndex):
                top_level = batch_df.columns.get_level_values(0)
                second_level = batch_df.columns.get_level_values(1)
                if symbol in top_level:
                    sub = batch_df[symbol]
                    close_series = sub["Close"] if "Close" in sub.columns else None
                elif symbol in second_level and "Close" in top_level:
                    close_series = batch_df["Close"][symbol]
                else:
                    return None, None
            else:
                close_series = batch_df["Close"] if "Close" in batch_df.columns else None

            if close_series is None:
                return None, None

            valid_closes = [
                p for p in (_validate_price(v) for v in close_series.dropna().tolist())
                if p is not None
            ]
            if not valid_closes:
                return None, None

            latest = valid_closes[-1]
            prev_close = valid_closes[-2] if len(valid_closes) >= 2 else None
            return latest, prev_close
        except Exception:
            return None, None

    def _fetch_single_live(
        self, provider_symbol: str
    ) -> Tuple[Optional[float], Optional[float], datetime, Optional[str]]:
        """
        Fetch a single symbol live via fast_info with 5d daily history fallback.
        Uses bounded retries so invalid symbols fail quickly without hanging the UI.
        """
        last_error: Optional[str] = None

        for attempt in range(self.max_retries + 1):
            try:
                ticker = yf.Ticker(provider_symbol)
                price: Optional[float] = None
                prev_close: Optional[float] = None

                # 1. Try fast_info first (lowest latency, live intraday quote)
                try:
                    fi = ticker.fast_info
                    if fi is not None:
                        price = _validate_price(fi.get("last_price"))
                        prev_close = _validate_price(fi.get("previous_close"))
                except Exception:
                    pass

                # 2. Fallback to 5d daily history when fast_info lacks a valid price
                if price is None or prev_close is None:
                    hist = ticker.history(period="5d", interval="1d")
                    if hist is not None and not hist.empty and "Close" in hist.columns:
                        valid_closes = [
                            p
                            for p in (_validate_price(v) for v in hist["Close"].dropna().tolist())
                            if p is not None
                        ]
                        if price is None and valid_closes:
                            price = valid_closes[-1]
                        if prev_close is None and len(valid_closes) >= 2:
                            prev_close = valid_closes[-2]

                fetched_at = datetime.now(timezone.utc)
                if price is not None:
                    return price, prev_close, fetched_at, None

                # Deterministic empty/invalid ticker: do not waste retries sleeping
                return (
                    None,
                    None,
                    fetched_at,
                    f"No valid market price returned for {provider_symbol}",
                )

            except Exception as exc:
                last_error = str(exc)
                logger.warning(
                    f"Live fetch attempt {attempt + 1} failed for {provider_symbol}: {exc}"
                )
                if attempt < self.max_retries:
                    time.sleep(self.retry_delay_seconds * (attempt + 1))

        return (
            None,
            None,
            datetime.now(timezone.utc),
            last_error or f"Failed to fetch live price for {provider_symbol}",
        )


def get_market_data_service(
    session: Session,
    max_age_minutes: int = DEFAULT_MAX_AGE_MINUTES,
) -> MarketDataService:
    """Factory function to create a MarketDataService instance."""
    return MarketDataService(session, max_age_minutes=max_age_minutes)
