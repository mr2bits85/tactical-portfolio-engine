"""
Shared Rate-Limited `yfinance` Wall Street Targets & Fundamentals Cache Service (Bundle B).

Architecture & Rate-Limit Guarantees:
1. Shared Postgres Cache (`ticker_fundamentals_cache`, 48-hour TTL by default):
   - Shared globally across all users so concurrent users never duplicate `.info` calls.
   - Completely decoupled from live-price "Refresh Data" buttons (which only hit
     batched `yf.download` for `ticker_prices_live`).
2. Rate-Limit Protection:
   - Polite pacing delay (`0.25s`) between uncached `.info` HTTP requests.
   - Hard batch cap (`MAX_UNCACHED_BATCH = 15`) on any single bulk enrichment call.
   - Single-ticker manual refresh guarded by a 5-minute cooldown (`MANUAL_REFRESH_COOLDOWN_MINUTES`).
   - Fails gracefully on HTTP 429 / network errors (falls back cleanly to SA derived targets).
3. Safety-Net Guardrail Enrichment:
   - Extracts `summary_risk_flags` from `longBusinessSummary` (e.g., MLP / BDC / Royalty Trust)
     during the same `.info` call without bloating Postgres with full prose descriptions.
"""
from __future__ import annotations

from dataclasses import dataclass
import datetime
import logging
import math
import time
from typing import Any, Dict, Iterable, List, Optional, Tuple

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

try:
    import yfinance as yf
    _yfinance_available = True
except ImportError:
    _yfinance_available = False
    yf = None  # type: ignore

from market_data_service import MarketDataService, ensure_utc, format_et_timestamp
from models import TickerFundamentalsCache
from quant_ratings_service import QuantRatingResult
from security_guardrails import extract_summary_risk_flags

logger = logging.getLogger(__name__)

DEFAULT_FUNDAMENTALS_TTL_HOURS: int = 48
MANUAL_REFRESH_COOLDOWN_MINUTES: int = 5
BATCH_PACING_SECONDS: float = 0.25
MAX_UNCACHED_BATCH: int = 15


def _safe_float(val: Any) -> Optional[float]:
    if val is None or isinstance(val, bool):
        return None
    try:
        num = float(val)
        return num if math.isfinite(num) else None
    except (TypeError, ValueError):
        return None


def _safe_int(val: Any) -> Optional[int]:
    num = _safe_float(val)
    if num is None:
        return None
    try:
        return int(round(num))
    except (ValueError, OverflowError):
        return None


def _epoch_to_iso_date(val: Any) -> Optional[str]:
    num = _safe_float(val)
    if num is None or num <= 0:
        return None
    try:
        return datetime.datetime.fromtimestamp(num, tz=datetime.timezone.utc).date().isoformat()
    except Exception:
        return None


@dataclass(frozen=True)
class FundamentalsSnapshot:
    """Cached Wall Street consensus & companion fundamentals for a single ticker."""

    raw_symbol: str
    provider_symbol: str
    fetched_at: Optional[datetime.datetime]
    is_available: bool
    is_stale: bool = False
    target_mean_price: Optional[float] = None
    target_median_price: Optional[float] = None
    target_high_price: Optional[float] = None
    target_low_price: Optional[float] = None
    analyst_count: Optional[int] = None
    recommendation_key: Optional[str] = None
    recommendation_mean: Optional[float] = None
    sector: Optional[str] = None
    industry: Optional[str] = None
    quote_type: Optional[str] = None
    latest_analyst_action_date: Optional[datetime.date] = None
    fundamentals: Optional[Dict[str, Any]] = None
    error: Optional[str] = None
    cooldown_remaining_seconds: int = 0

    @property
    def fetched_at_et_str(self) -> str:
        if self.fetched_at is None:
            return "Unavailable"
        return format_et_timestamp(self.fetched_at)

    @property
    def summary_risk_flags(self) -> Tuple[str, ...]:
        if not self.fundamentals or not isinstance(self.fundamentals, dict):
            return ()
        raw = self.fundamentals.get("summary_risk_flags")
        if isinstance(raw, list):
            return tuple(str(x) for x in raw if x)
        return ()


@dataclass(frozen=True)
class ResolvedTargetPrice:
    """Unified Wall Street target resolution prioritizing yfinance (with analyst count) then SA derived target."""

    target_price: Optional[float]
    live_upside_pct: Optional[float]
    source_label: str
    analyst_count: Optional[int] = None
    low_coverage_warning: bool = False
    target_low: Optional[float] = None
    target_high: Optional[float] = None
    latest_action_date: Optional[datetime.date] = None


def resolve_target_price(
    live_price: Optional[float],
    fundamentals: Optional[FundamentalsSnapshot],
    quant_res: Optional[QuantRatingResult] = None,
) -> ResolvedTargetPrice:
    """
    Resolve the most reliable Wall Street price target and compute live upside strictly
    against verified `live_price` (never Seeking Alpha's export price).
    """
    valid_live = live_price if (live_price is not None and live_price > 0) else None

    # 1. Primary: Cached yfinance consensus target (includes analyst_count!)
    if (
        fundamentals is not None
        and fundamentals.is_available
        and fundamentals.target_mean_price is not None
        and fundamentals.target_mean_price > 0
    ):
        tgt = float(fundamentals.target_mean_price)
        upside = (((tgt - valid_live) / valid_live) * 100.0) if valid_live is not None else None
        cnt = fundamentals.analyst_count
        low_cov = cnt is not None and cnt < 3
        src = (
            f"Yahoo Finance Consensus ({cnt} analyst{'s' if cnt != 1 else ''})"
            if cnt is not None
            else "Yahoo Finance Consensus"
        )
        return ResolvedTargetPrice(
            target_price=tgt,
            live_upside_pct=upside,
            source_label=src,
            analyst_count=cnt,
            low_coverage_warning=low_cov,
            target_low=fundamentals.target_low_price,
            target_high=fundamentals.target_high_price,
            latest_action_date=fundamentals.latest_analyst_action_date,
        )

    # 2. Fallback: Seeking Alpha transiently derived target price
    if (
        quant_res is not None
        and quant_res.is_available
        and quant_res.sa_target_price is not None
        and quant_res.sa_target_price > 0
    ):
        tgt = float(quant_res.sa_target_price)
        upside = (((tgt - valid_live) / valid_live) * 100.0) if valid_live is not None else None
        return ResolvedTargetPrice(
            target_price=tgt,
            live_upside_pct=upside,
            source_label="Seeking Alpha Derived Target (Analyst count N/A)",
            analyst_count=None,
            low_coverage_warning=True,
        )

    return ResolvedTargetPrice(
        target_price=None,
        live_upside_pct=None,
        source_label="Unavailable",
    )


def _extract_fundamentals_payload(info: Dict[str, Any]) -> Dict[str, Any]:
    """Extract compact high-value companion metrics from a single yfinance `.info` dict."""
    summary_flags = extract_summary_risk_flags(info.get("longBusinessSummary"))
    payload: Dict[str, Any] = {
        "shortName": info.get("shortName"),
        "longName": info.get("longName"),
        "marketCap": _safe_float(info.get("marketCap")),
        "forwardPE": _safe_float(info.get("forwardPE")),
        "trailingPE": _safe_float(info.get("trailingPE")),
        "pegRatio": _safe_float(info.get("pegRatio") or info.get("trailingPegRatio")),
        "beta": _safe_float(info.get("beta")),
        "shortPercentOfFloat": _safe_float(info.get("shortPercentOfFloat")),
        "heldPercentInstitutions": _safe_float(info.get("heldPercentInstitutions")),
        "heldPercentInsiders": _safe_float(info.get("heldPercentInsiders")),
        "revenueGrowth": _safe_float(info.get("revenueGrowth")),
        "earningsGrowth": _safe_float(info.get("earningsGrowth")),
        "returnOnEquity": _safe_float(info.get("returnOnEquity")),
        "freeCashflow": _safe_float(info.get("freeCashflow")),
        "totalDebt": _safe_float(info.get("totalDebt")),
        "totalCash": _safe_float(info.get("totalCash")),
        "payoutRatio": _safe_float(info.get("payoutRatio")),
        "dividendRate": _safe_float(info.get("dividendRate")),
        "exDividendDate": _epoch_to_iso_date(info.get("exDividendDate")),
        "earningsDate": _epoch_to_iso_date(info.get("earningsTimestamp") or info.get("earningsTimestampStart")),
        "netExpenseRatio": _safe_float(info.get("netExpenseRatio")),
        "category": info.get("category"),
        "summary_risk_flags": summary_flags,
    }
    return {k: v for k, v in payload.items() if v is not None and v != []}


class FundamentalsService:
    """Manages shared 48-hour Postgres-cached `yfinance` consensus & fundamentals."""

    def __init__(
        self,
        session: Session,
        ttl_hours: int = DEFAULT_FUNDAMENTALS_TTL_HOURS,
        pacing_seconds: float = BATCH_PACING_SECONDS,
        max_uncached_batch: int = MAX_UNCACHED_BATCH,
        manual_cooldown_minutes: int = MANUAL_REFRESH_COOLDOWN_MINUTES,
    ) -> None:
        self.session = session
        self.ttl_hours = ttl_hours
        self.pacing_seconds = pacing_seconds
        self.max_uncached_batch = max_uncached_batch
        self.manual_cooldown_minutes = manual_cooldown_minutes
        self._market_service = MarketDataService(session)

    def _row_to_snapshot(
        self,
        raw_sym: str,
        prov_sym: str,
        row: TickerFundamentalsCache,
        is_stale: bool = False,
        error: Optional[str] = None,
        cooldown_remaining_seconds: int = 0,
    ) -> FundamentalsSnapshot:
        return FundamentalsSnapshot(
            raw_symbol=raw_sym,
            provider_symbol=prov_sym,
            fetched_at=ensure_utc(row.fetched_at),
            is_available=True,
            is_stale=is_stale,
            target_mean_price=row.target_mean_price,
            target_median_price=row.target_median_price,
            target_high_price=row.target_high_price,
            target_low_price=row.target_low_price,
            analyst_count=row.analyst_count,
            recommendation_key=row.recommendation_key,
            recommendation_mean=row.recommendation_mean,
            sector=row.sector,
            industry=row.industry,
            quote_type=row.quote_type,
            latest_analyst_action_date=row.latest_analyst_action_date,
            fundamentals=row.fundamentals if isinstance(row.fundamentals, dict) else None,
            error=error,
            cooldown_remaining_seconds=cooldown_remaining_seconds,
        )

    def _read_cache_rows(self, provider_symbols: List[str]) -> Dict[str, TickerFundamentalsCache]:
        if not provider_symbols:
            return {}
        stmt = select(TickerFundamentalsCache).where(
            TickerFundamentalsCache.symbol.in_(provider_symbols)
        )
        rows = self.session.execute(stmt).scalars().all()
        return {r.symbol.upper(): r for r in rows}

    def _fetch_single_from_yfinance(
        self,
        provider_symbol: str,
        include_recency: bool = False,
    ) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
        """Pull `.info` (and optionally `.upgrades_downgrades` recency) for one symbol."""
        if not _yfinance_available:
            return None, "yfinance library is not installed"

        try:
            ticker = yf.Ticker(provider_symbol)
            info = ticker.info
            if not info or not isinstance(info, dict):
                return None, f"No fundamentals returned for {provider_symbol}"

            # Detect empty stub dicts returned by yfinance on invalid symbols
            if not any(
                info.get(k) is not None
                for k in ("quoteType", "shortName", "longName", "marketCap", "targetMeanPrice", "sector")
            ):
                return None, f"No valid metadata found for {provider_symbol}"

            latest_action_date: Optional[datetime.date] = None
            if include_recency and (info.get("quoteType") or "").upper() == "EQUITY":
                try:
                    ud = ticker.upgrades_downgrades
                    if ud is not None and not ud.empty:
                        idx_max = ud.index.max()
                        if hasattr(idx_max, "date"):
                            latest_action_date = idx_max.date()
                except Exception:
                    pass

            record = {
                "symbol": provider_symbol,
                "fetched_at": datetime.datetime.now(datetime.timezone.utc),
                "target_mean_price": _safe_float(info.get("targetMeanPrice")),
                "target_median_price": _safe_float(info.get("targetMedianPrice")),
                "target_high_price": _safe_float(info.get("targetHighPrice")),
                "target_low_price": _safe_float(info.get("targetLowPrice")),
                "analyst_count": _safe_int(info.get("numberOfAnalystOpinions")),
                "recommendation_key": (str(info.get("recommendationKey")).strip()[:30] if info.get("recommendationKey") else None),
                "recommendation_mean": _safe_float(info.get("recommendationMean")),
                "sector": (str(info.get("sector")).strip()[:100] if info.get("sector") else None),
                "industry": (str(info.get("industry")).strip()[:120] if info.get("industry") else None),
                "quote_type": (str(info.get("quoteType")).strip()[:40] if info.get("quoteType") else None),
                "latest_analyst_action_date": latest_action_date,
                "fundamentals": _extract_fundamentals_payload(info),
            }
            return record, None
        except Exception as exc:
            logger.warning(f"yfinance fundamentals fetch failed for {provider_symbol}: {exc}")
            return None, str(exc)

    def _upsert_cache_record(self, record: Dict[str, Any]) -> TickerFundamentalsCache:
        bind = self.session.get_bind()
        dialect_name = bind.dialect.name if bind is not None else "postgresql"
        insert_fn = sqlite_insert if dialect_name == "sqlite" else pg_insert
        stmt = insert_fn(TickerFundamentalsCache).values(**record)
        update_cols = {k: getattr(stmt.excluded, k) for k in record if k != "symbol"}
        # Preserve previous latest_analyst_action_date if this call didn't request recency
        if record.get("latest_analyst_action_date") is None:
            update_cols.pop("latest_analyst_action_date", None)
        self.session.execute(
            stmt.on_conflict_do_update(index_elements=["symbol"], set_=update_cols)
        )
        self.session.commit()
        return self.session.execute(
            select(TickerFundamentalsCache).where(TickerFundamentalsCache.symbol == record["symbol"])
        ).scalar_one()

    def get_fundamentals(
        self,
        symbol: str,
        broker_name: Optional[str] = None,
        auto_fetch: bool = True,
        force_refresh: bool = False,
        include_recency: bool = True,
        as_of_utc: Optional[datetime.datetime] = None,
    ) -> FundamentalsSnapshot:
        """
        Retrieve a single ticker's cached `FundamentalsSnapshot`.

        - Serves directly from `ticker_fundamentals_cache` (0 API calls) if within `ttl_hours`.
        - Enforces `manual_cooldown_minutes` on `force_refresh=True` so repeated clicks cannot
          hammer Yahoo Finance.
        - Fails gracefully to existing cached row (if any) on HTTP 429 or transient errors.
        """
        raw = (symbol or "").strip().upper()
        if not raw:
            return FundamentalsSnapshot(raw_symbol="", provider_symbol="", fetched_at=None, is_available=False, error="Empty symbol")

        prov = self._market_service.resolve_symbol(raw, broker_name=broker_name)
        now_utc = ensure_utc(as_of_utc or datetime.datetime.now(datetime.timezone.utc))
        ttl_cutoff = now_utc - datetime.timedelta(hours=self.ttl_hours)
        cooldown_delta = datetime.timedelta(minutes=self.manual_cooldown_minutes)

        cached = self._read_cache_rows([prov]).get(prov)

        if cached is not None:
            cached_ts = ensure_utc(cached.fetched_at)
            is_fresh = cached_ts >= ttl_cutoff
            if force_refresh:
                elapsed = now_utc - cached_ts
                if elapsed < cooldown_delta:
                    remaining = int((cooldown_delta - elapsed).total_seconds())
                    return self._row_to_snapshot(
                        raw,
                        prov,
                        cached,
                        is_stale=not is_fresh,
                        cooldown_remaining_seconds=max(1, remaining),
                    )
            elif is_fresh:
                # Fresh cache hit! If Stock Detail wants recency and we haven't pulled it yet for an equity,
                # still serve from cache without blocking unless explicitly refreshed.
                return self._row_to_snapshot(raw, prov, cached, is_stale=False)

        if not auto_fetch and not force_refresh:
            if cached is not None:
                return self._row_to_snapshot(raw, prov, cached, is_stale=True)
            return FundamentalsSnapshot(
                raw_symbol=raw,
                provider_symbol=prov,
                fetched_at=None,
                is_available=False,
                error="Not yet cached",
            )

        rec, err = self._fetch_single_from_yfinance(prov, include_recency=include_recency)
        if rec is not None and err is None:
            try:
                saved = self._upsert_cache_record(rec)
                return self._row_to_snapshot(raw, prov, saved, is_stale=False)
            except Exception as db_exc:
                self.session.rollback()
                logger.error(f"Failed to persist fundamentals cache for {prov}: {db_exc}")
                return FundamentalsSnapshot(
                    raw_symbol=raw,
                    provider_symbol=prov,
                    fetched_at=rec["fetched_at"],
                    is_available=True,
                    target_mean_price=rec["target_mean_price"],
                    target_median_price=rec["target_median_price"],
                    target_high_price=rec["target_high_price"],
                    target_low_price=rec["target_low_price"],
                    analyst_count=rec["analyst_count"],
                    recommendation_key=rec["recommendation_key"],
                    recommendation_mean=rec["recommendation_mean"],
                    sector=rec["sector"],
                    industry=rec["industry"],
                    quote_type=rec["quote_type"],
                    latest_analyst_action_date=rec["latest_analyst_action_date"],
                    fundamentals=rec["fundamentals"],
                )

        # Graceful fallback on 429 / failure: keep prior cached snapshot if available
        if cached is not None:
            return self._row_to_snapshot(raw, prov, cached, is_stale=True, error=err)
        return FundamentalsSnapshot(
            raw_symbol=raw,
            provider_symbol=prov,
            fetched_at=None,
            is_available=False,
            error=err or "Fundamentals unavailable",
        )

    def get_fundamentals_batch(
        self,
        symbols: Iterable[str],
        broker_name: Optional[str] = None,
        auto_fetch_missing: bool = False,
        max_uncached: Optional[int] = None,
        as_of_utc: Optional[datetime.datetime] = None,
    ) -> Dict[str, FundamentalsSnapshot]:
        """
        Batch-read cached fundamentals from Postgres (0 API calls for cached rows).
        When `auto_fetch_missing=True`, fetches at most `max_uncached` (default 15)
        uncached/stale tickers with polite pacing (`0.25s` between calls).
        """
        resolved_map = self._market_service.resolve_symbols(symbols, broker_name=broker_name)
        if not resolved_map:
            return {}

        now_utc = ensure_utc(as_of_utc or datetime.datetime.now(datetime.timezone.utc))
        ttl_cutoff = now_utc - datetime.timedelta(hours=self.ttl_hours)
        unique_provs = list(dict.fromkeys(resolved_map.values()))
        cached_rows = self._read_cache_rows(unique_provs)

        results: Dict[str, FundamentalsSnapshot] = {}
        to_fetch_provs: List[str] = []

        for raw, prov in resolved_map.items():
            row = cached_rows.get(prov)
            if row is not None and ensure_utc(row.fetched_at) >= ttl_cutoff:
                results[raw] = self._row_to_snapshot(raw, prov, row, is_stale=False)
            else:
                if auto_fetch_missing and prov not in to_fetch_provs:
                    to_fetch_provs.append(prov)
                if row is not None:
                    results[raw] = self._row_to_snapshot(raw, prov, row, is_stale=True)
                else:
                    results[raw] = FundamentalsSnapshot(
                        raw_symbol=raw,
                        provider_symbol=prov,
                        fetched_at=None,
                        is_available=False,
                        error="Not yet cached",
                    )

        cap = self.max_uncached_batch if max_uncached is None else max_uncached
        if auto_fetch_missing and to_fetch_provs and cap > 0:
            fetched_rows: Dict[str, TickerFundamentalsCache] = {}
            for idx, prov in enumerate(to_fetch_provs[:cap]):
                if idx > 0 and self.pacing_seconds > 0:
                    time.sleep(self.pacing_seconds)
                rec, err = self._fetch_single_from_yfinance(prov, include_recency=False)
                if rec is not None and err is None:
                    try:
                        fetched_rows[prov] = self._upsert_cache_record(rec)
                    except Exception as exc:
                        self.session.rollback()
                        logger.warning(f"Batch fundamentals upsert failed for {prov}: {exc}")

            for raw, prov in resolved_map.items():
                if prov in fetched_rows:
                    results[raw] = self._row_to_snapshot(raw, prov, fetched_rows[prov], is_stale=False)

        return results
