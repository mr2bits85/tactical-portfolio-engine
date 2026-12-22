"""
Lightweight, zero-SDK Tastytrade Production API Client (OAuth2 REST + DXLink WebSocket).

Uses `requests` and `websockets` directly so the client works identically across
local Python 3.14 and Cloud Run Python 3.12 with zero third-party SDK breakage.

Credentials resolution order (identical to `database.py`):
1. Environment variables (`TASTYTRADE_CLIENT_SECRET`, `TASTYTRADE_REFRESH_TOKEN`, optional `TASTYTRADE_USER_AGENT`)
2. Streamlit secrets (`.streamlit/secrets.toml`)
"""
from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
import json
import logging
import math
import os
import time
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

import requests

try:
    import websockets  # type: ignore

    _websockets_available = True
except ImportError:
    websockets = None  # type: ignore
    _websockets_available = False

try:
    import streamlit as st

    _streamlit_available = True
except ImportError:
    st = None  # type: ignore
    _streamlit_available = False

logger = logging.getLogger(__name__)

TASTYTRADE_API_BASE = "https://api.tastyworks.com"
DEFAULT_USER_AGENT = "tactical-portfolio-engine/1.0"
DEFAULT_HTTP_TIMEOUT_SEC = 15.0
DEFAULT_DXLINK_TIMEOUT_SEC = 5.0

INSTRUMENTS_BATCH_SIZE = 50
MARKET_DATA_BATCH_SIZE = 100
METRICS_BATCH_SIZE = 50

DXLINK_GREEKS_FIELDS = [
    "eventSymbol",
    "price",
    "volatility",
    "delta",
    "gamma",
    "theta",
    "vega",
    "rho",
]
DXLINK_QUOTE_FIELDS = [
    "eventSymbol",
    "bidPrice",
    "askPrice",
]


def _safe_st_secret(key: str) -> Optional[str]:
    if not _streamlit_available or st is None or not hasattr(st, "secrets"):
        return None
    try:
        val = st.secrets.get(key)
        return str(val).strip() if val is not None and str(val).strip() else None
    except Exception:
        return None


def _to_float(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(num):
        return None
    return num


def _to_int(value: Any) -> Optional[int]:
    f = _to_float(value)
    if f is None:
        return None
    return int(round(f))


def _parse_iso_datetime(value: Any) -> Optional[datetime]:
    if not value:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    s = str(value).strip()
    if not s:
        return None
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _parse_iso_date(value: Any) -> Optional[date]:
    if not value:
        return None
    if isinstance(value, date) and not isinstance(value, datetime):
        return value
    s = str(value).strip()
    if not s:
        return None
    try:
        return date.fromisoformat(s[:10])
    except ValueError:
        return None


def _normalize_pct_0_100(value: Optional[float]) -> Optional[float]:
    """
    Tastytrade market-metrics often returns IVR / IV Percentile as a 0..1 decimal
    (e.g., `0.452` = 45.2%) or occasionally as 0..100. Normalize cleanly to 0..100.
    """
    if value is None:
        return None
    if 0.0 <= abs(value) <= 1.5:
        return value * 100.0
    return value


def _normalize_iv_decimal(value: Optional[float]) -> Optional[float]:
    """Normalize IV index / volatility to decimal (e.g., 0.35 = 35%)."""
    if value is None or value <= 0.0:
        return None
    if value > 5.0:
        return value / 100.0
    return value


def _chunked(items: Sequence[str], size: int) -> Iterable[List[str]]:
    for i in range(0, len(items), size):
        yield list(items[i : i + size])


@dataclass(frozen=True)
class TastytradeCredentials:
    """Loaded OAuth2 Personal Grant credentials for Tastytrade."""

    client_secret: str
    refresh_token: str
    user_agent: str = DEFAULT_USER_AGENT


def load_tastytrade_credentials() -> Optional[TastytradeCredentials]:
    """Load Tastytrade OAuth2 credentials from env vars or `.streamlit/secrets.toml`."""
    client_secret = (os.getenv("TASTYTRADE_CLIENT_SECRET") or "").strip() or _safe_st_secret(
        "TASTYTRADE_CLIENT_SECRET"
    )
    refresh_token = (os.getenv("TASTYTRADE_REFRESH_TOKEN") or "").strip() or _safe_st_secret(
        "TASTYTRADE_REFRESH_TOKEN"
    )
    user_agent = (
        (os.getenv("TASTYTRADE_USER_AGENT") or "").strip()
        or _safe_st_secret("TASTYTRADE_USER_AGENT")
        or DEFAULT_USER_AGENT
    )
    if not client_secret or not refresh_token:
        return None
    return TastytradeCredentials(
        client_secret=client_secret,
        refresh_token=refresh_token,
        user_agent=user_agent,
    )


def get_tastytrade_credential_status() -> Dict[str, Any]:
    """Return masked configuration presence flags for admin Settings diagnostics."""
    has_secret = bool(
        (os.getenv("TASTYTRADE_CLIENT_SECRET") or "").strip()
        or _safe_st_secret("TASTYTRADE_CLIENT_SECRET")
    )
    has_refresh = bool(
        (os.getenv("TASTYTRADE_REFRESH_TOKEN") or "").strip()
        or _safe_st_secret("TASTYTRADE_REFRESH_TOKEN")
    )
    ua = (
        (os.getenv("TASTYTRADE_USER_AGENT") or "").strip()
        or _safe_st_secret("TASTYTRADE_USER_AGENT")
        or DEFAULT_USER_AGENT
    )
    source = (
        "Environment Variables (Cloud Run / .env)"
        if (os.getenv("TASTYTRADE_CLIENT_SECRET") or os.getenv("TASTYTRADE_REFRESH_TOKEN"))
        else (".streamlit/secrets.toml" if (has_secret or has_refresh) else "Not Configured")
    )
    return {
        "configured": has_secret and has_refresh,
        "has_client_secret": has_secret,
        "has_refresh_token": has_refresh,
        "user_agent": ua,
        "source": source,
    }


@dataclass(frozen=True)
class TastyOptionMetadata:
    occ_symbol: str
    underlying_symbol: Optional[str]
    streamer_symbol: Optional[str]
    shares_per_contract: int = 100
    cash_deliverable: Optional[float] = None
    is_adjusted: bool = False
    deliverables: Optional[List[Dict[str, Any]]] = None
    strike: Optional[float] = None
    expiration: Optional[date] = None
    option_type: Optional[str] = None


@dataclass(frozen=True)
class TastyQuoteSnapshot:
    symbol: str
    instrument_type: str
    bid: Optional[float] = None
    ask: Optional[float] = None
    mid: Optional[float] = None
    mark: Optional[float] = None
    close_price: Optional[float] = None
    last_price: Optional[float] = None
    prev_close: Optional[float] = None
    volume: Optional[int] = None
    open_interest: Optional[int] = None
    updated_at: Optional[datetime] = None
    # Tastytrade /market-data/by-type also includes live Greeks & IV on equity options!
    delta: Optional[float] = None
    gamma: Optional[float] = None
    theta: Optional[float] = None
    vega: Optional[float] = None
    rho: Optional[float] = None
    implied_volatility: Optional[float] = None
    tick_size: Optional[float] = None


@dataclass(frozen=True)
class TastyMarketMetric:
    symbol: str
    iv_rank: Optional[float] = None  # 0..100
    iv_percentile: Optional[float] = None  # 0..100
    iv_index: Optional[float] = None  # decimal, e.g. 0.35
    iv_5d_change: Optional[float] = None
    liquidity_rating: Optional[int] = None  # 1..5
    liquidity_value: Optional[float] = None
    beta: Optional[float] = None
    earnings_date: Optional[date] = None


@dataclass(frozen=True)
class DxLinkGreeksSnapshot:
    streamer_symbol: str
    delta: Optional[float] = None
    gamma: Optional[float] = None
    theta: Optional[float] = None
    vega: Optional[float] = None
    rho: Optional[float] = None
    implied_volatility: Optional[float] = None
    theo_price: Optional[float] = None


@dataclass(frozen=True)
class TastyConnectionTestResult:
    ok: bool
    oauth_ok: bool
    metrics_ok: bool
    dxlink_token_ok: bool
    spy_ivr: Optional[float] = None
    spy_iv_index: Optional[float] = None
    dxlink_url: Optional[str] = None
    error: Optional[str] = None


class TastytradeAPIError(RuntimeError):
    """Raised when a Tastytrade REST or DXLink API call fails."""


def parse_dxlink_feed_data(
    message: Dict[str, Any],
    compact_fields_by_type: Optional[Dict[str, List[str]]] = None,
) -> Tuple[Dict[str, DxLinkGreeksSnapshot], Dict[str, Tuple[Optional[float], Optional[float]]]]:
    """
    Parse a DXLink `FEED_DATA` message in either `COMPACT` or `FULL` format.

    Returns:
        `(greeks_map, quotes_map)` keyed by `eventSymbol` (`streamer_symbol`).
    """
    greeks_out: Dict[str, DxLinkGreeksSnapshot] = {}
    quotes_out: Dict[str, Tuple[Optional[float], Optional[float]]] = {}

    if not isinstance(message, dict) or message.get("type") != "FEED_DATA":
        return greeks_out, quotes_out

    raw_data = message.get("data")
    if not isinstance(raw_data, list) or not raw_data:
        return greeks_out, quotes_out

    field_map = compact_fields_by_type or {
        "Greeks": DXLINK_GREEKS_FIELDS,
        "Quote": DXLINK_QUOTE_FIELDS,
    }

    def _record_dict(event_type: str, item: Dict[str, Any]) -> None:
        sym = str(item.get("eventSymbol") or "").strip()
        if not sym:
            return
        if event_type == "Greeks":
            greeks_out[sym] = DxLinkGreeksSnapshot(
                streamer_symbol=sym,
                delta=_to_float(item.get("delta")),
                gamma=_to_float(item.get("gamma")),
                theta=_to_float(item.get("theta")),
                vega=_to_float(item.get("vega")),
                rho=_to_float(item.get("rho")),
                implied_volatility=_normalize_iv_decimal(_to_float(item.get("volatility"))),
                theo_price=_to_float(item.get("price")),
            )
        elif event_type == "Quote":
            quotes_out[sym] = (
                _to_float(item.get("bidPrice")),
                _to_float(item.get("askPrice")),
            )

    # Case A: FULL format -> data is a list of dicts with "eventType"
    if isinstance(raw_data[0], dict):
        for item in raw_data:
            if not isinstance(item, dict):
                continue
            ev_type = str(item.get("eventType") or "")
            _record_dict(ev_type, item)
        return greeks_out, quotes_out

    # Case B: COMPACT format -> pairs of [eventType, [val1, val2, ...]]
    # Note: DXLink COMPACT arrays can either omit eventType per row (matching `acceptEventFields`)
    # or prepend eventType before eventSymbol. Handle both defensively!
    idx = 0
    while idx + 1 < len(raw_data):
        ev_type = str(raw_data[idx])
        payload = raw_data[idx + 1]
        idx += 2
        if not isinstance(payload, list):
            continue
        fields = field_map.get(ev_type)
        if not fields:
            continue

        # Flatten nested list-of-lists if any, or iterate flat stride
        if payload and isinstance(payload[0], list):
            rows = payload
        else:
            stride = len(fields)
            # Detect optional leading eventType token inside the flat list
            if payload and payload[0] == ev_type and (len(payload) % (stride + 1) == 0):
                rows = [
                    payload[pos + 1 : pos + 1 + stride]
                    for pos in range(0, len(payload), stride + 1)
                ]
            else:
                rows = [
                    payload[pos : pos + stride]
                    for pos in range(0, len(payload), stride)
                ]

        for row in rows:
            if not isinstance(row, list):
                continue
            if len(row) == len(fields) + 1 and row[0] == ev_type:
                row = row[1:]
            if len(row) < len(fields):
                continue
            row_dict = {fields[i]: row[i] for i in range(len(fields))}
            _record_dict(ev_type, row_dict)

    return greeks_out, quotes_out


def _run_async_coro(coro: Any) -> Any:
    """Safely execute an async coroutine from sync Streamlit or test code."""
    try:
        asyncio.get_running_loop()
        loop_running = True
    except RuntimeError:
        loop_running = False

    if not loop_running:
        return asyncio.run(coro)

    with ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, coro).result()


class TastytradeClient:
    """Production Tastytrade REST + DXLink WebSocket market data client."""

    def __init__(
        self,
        credentials: TastytradeCredentials,
        *,
        base_url: str = TASTYTRADE_API_BASE,
        http_session: Optional[requests.Session] = None,
        timeout_sec: float = DEFAULT_HTTP_TIMEOUT_SEC,
    ):
        self.credentials = credentials
        self.base_url = base_url.rstrip("/")
        self.http = http_session or requests.Session()
        self.timeout_sec = timeout_sec
        self._access_token: Optional[str] = None
        self._token_expires_at: float = 0.0

    def _base_headers(self, *, include_auth: bool = True) -> Dict[str, str]:
        headers = {
            "User-Agent": self.credentials.user_agent,
            "Accept": "application/json",
        }
        if include_auth:
            token = self._ensure_access_token()
            headers["Authorization"] = f"Bearer {token}"
        return headers

    def _ensure_access_token(self, *, force_refresh: bool = False) -> str:
        now = time.monotonic()
        if (
            not force_refresh
            and self._access_token
            and now < (self._token_expires_at - 60.0)
        ):
            return self._access_token

        url = f"{self.base_url}/oauth/token"
        payload = {
            "grant_type": "refresh_token",
            "refresh_token": self.credentials.refresh_token,
            "client_secret": self.credentials.client_secret,
        }
        headers = {
            "User-Agent": self.credentials.user_agent,
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        try:
            resp = self.http.post(url, json=payload, headers=headers, timeout=self.timeout_sec)
        except requests.RequestException as exc:
            raise TastytradeAPIError(f"Tastytrade OAuth request failed: {exc}") from exc

        if resp.status_code != 200:
            detail = resp.text[:300]
            raise TastytradeAPIError(
                f"Tastytrade OAuth token exchange failed (HTTP {resp.status_code}): {detail}"
            )

        body = resp.json()
        access_token = body.get("access_token")
        if not access_token:
            raise TastytradeAPIError("Tastytrade OAuth response missing access_token.")

        expires_in = _to_float(body.get("expires_in")) or 900.0
        self._access_token = str(access_token)
        self._token_expires_at = now + max(120.0, expires_in)
        return self._access_token

    def _get_json(
        self,
        path: str,
        *,
        params: Any = None,
    ) -> Dict[str, Any]:
        url = f"{self.base_url}{path}"
        for attempt in range(2):
            headers = self._base_headers(include_auth=True)
            try:
                resp = self.http.get(url, params=params, headers=headers, timeout=self.timeout_sec)
            except requests.RequestException as exc:
                raise TastytradeAPIError(f"Tastytrade GET {path} failed: {exc}") from exc

            if resp.status_code == 401 and attempt == 0:
                self._ensure_access_token(force_refresh=True)
                continue

            if resp.status_code == 429:
                raise TastytradeAPIError(
                    "Tastytrade API rate limit reached (HTTP 429). Wait a moment before refreshing again."
                )

            if resp.status_code >= 400:
                raise TastytradeAPIError(
                    f"Tastytrade GET {path} failed (HTTP {resp.status_code}): {resp.text[:300]}"
                )

            return resp.json()

        raise TastytradeAPIError(f"Tastytrade GET {path} failed after token retry.")

    def get_equity_options_metadata(
        self, occ_symbols: Sequence[str]
    ) -> Dict[str, TastyOptionMetadata]:
        """Fetch contract metadata, deliverables, and DXLink streamer symbols for OCC options."""
        unique_syms = list(dict.fromkeys(s for s in occ_symbols if s))
        if not unique_syms:
            return {}

        results: Dict[str, TastyOptionMetadata] = {}
        for batch in _chunked(unique_syms, INSTRUMENTS_BATCH_SIZE):
            params: List[Tuple[str, str]] = [("with-expired", "true")]
            for sym in batch:
                params.append(("symbol[]", sym))

            payload = self._get_json("/instruments/equity-options", params=params)
            items = (payload.get("data") or {}).get("items") or []
            for item in items:
                occ = str(item.get("symbol") or "")
                if not occ:
                    continue
                shares = _to_int(item.get("shares-per-contract")) or 100
                deliverables = item.get("deliverables")
                cash_deliv: Optional[float] = None
                is_adjusted = shares != 100

                if isinstance(deliverables, list) and deliverables:
                    equity_shares_total = 0
                    for d in deliverables:
                        if not isinstance(d, dict):
                            continue
                        dtype = str(d.get("deliverable-type") or "").lower()
                        amt = _to_float(d.get("amount"))
                        if "cash" in dtype and amt and amt > 0:
                            cash_deliv = (cash_deliv or 0.0) + amt
                            is_adjusted = True
                        elif "equity" in dtype or "shares" in dtype:
                            if amt is not None:
                                equity_shares_total += int(round(amt))
                    if len(deliverables) > 1:
                        is_adjusted = True
                    if equity_shares_total > 0 and equity_shares_total != 100:
                        shares = equity_shares_total
                        is_adjusted = True

                raw_opt_type = str(item.get("option-type") or "").strip().upper()
                opt_type = "C" if raw_opt_type.startswith("C") else ("P" if raw_opt_type.startswith("P") else None)

                results[occ] = TastyOptionMetadata(
                    occ_symbol=occ,
                    underlying_symbol=str(item.get("underlying-symbol") or "").strip().upper() or None,
                    streamer_symbol=str(item.get("streamer-symbol") or "").strip() or None,
                    shares_per_contract=shares,
                    cash_deliverable=cash_deliv,
                    is_adjusted=is_adjusted,
                    deliverables=deliverables if isinstance(deliverables, list) else None,
                    strike=_to_float(item.get("strike-price")),
                    expiration=_parse_iso_date(item.get("expiration-date")),
                    option_type=opt_type,
                )
        return results

    def get_market_data_by_type(
        self,
        *,
        options: Sequence[str] = (),
        equities: Sequence[str] = (),
    ) -> Dict[str, TastyQuoteSnapshot]:
        """Fetch batched REST snapshot quotes (Bid/Ask/Mid/Mark/Close) up to 100 symbols/call."""
        opt_list = list(dict.fromkeys(s for s in options if s))
        eq_list = list(dict.fromkeys(s.strip().upper() for s in equities if s and s.strip()))
        if not opt_list and not eq_list:
            return {}

        results: Dict[str, TastyQuoteSnapshot] = {}

        def _consume_items(items: List[Dict[str, Any]]) -> None:
            for item in items:
                sym = str(item.get("symbol") or "")
                if not sym:
                    continue
                results[sym] = TastyQuoteSnapshot(
                    symbol=sym,
                    instrument_type=str(item.get("instrument-type") or ""),
                    bid=_to_float(item.get("bid")),
                    ask=_to_float(item.get("ask")),
                    mid=_to_float(item.get("mid")),
                    mark=_to_float(item.get("mark")),
                    close_price=_to_float(item.get("close")),
                    last_price=_to_float(item.get("last")),
                    prev_close=_to_float(item.get("prev-close")),
                    volume=_to_int(item.get("volume")),
                    open_interest=_to_int(item.get("open-interest")),
                    updated_at=_parse_iso_datetime(item.get("updated-at")),
                    delta=_to_float(item.get("delta")),
                    gamma=_to_float(item.get("gamma")),
                    theta=_to_float(item.get("theta")),
                    vega=_to_float(item.get("vega")),
                    rho=_to_float(item.get("rho")),
                    implied_volatility=_normalize_iv_decimal(_to_float(item.get("volatility"))),
                    tick_size=_to_float(item.get("tick-size")),
                )

        # Query option batches & equity batches cleanly respecting the 100-symbol cap
        for batch in _chunked(opt_list, MARKET_DATA_BATCH_SIZE):
            payload = self._get_json(
                "/market-data/by-type",
                params={"equity-option": ",".join(batch)},
            )
            _consume_items((payload.get("data") or {}).get("items") or [])

        for batch in _chunked(eq_list, MARKET_DATA_BATCH_SIZE):
            payload = self._get_json(
                "/market-data/by-type",
                params={"equity": ",".join(batch)},
            )
            _consume_items((payload.get("data") or {}).get("items") or [])

        return results

    def get_market_metrics(self, underlyings: Sequence[str]) -> Dict[str, TastyMarketMetric]:
        """Fetch batched underlying IVR, IV Percentile, IV Index, Liquidity, Beta & Earnings."""
        syms = list(dict.fromkeys(s.strip().upper() for s in underlyings if s and s.strip()))
        if not syms:
            return {}

        results: Dict[str, TastyMarketMetric] = {}
        for batch in _chunked(syms, METRICS_BATCH_SIZE):
            payload = self._get_json(
                "/market-metrics",
                params={"symbols": ",".join(batch)},
            )
            items = (payload.get("data") or {}).get("items") or []
            for item in items:
                sym = str(item.get("symbol") or "").strip().upper()
                if not sym:
                    continue
                raw_ivr = _to_float(
                    item.get("implied-volatility-index-rank")
                    if item.get("implied-volatility-index-rank") is not None
                    else item.get("tos-implied-volatility-index-rank")
                )
                raw_ivp = _to_float(item.get("implied-volatility-percentile"))
                raw_iv_idx = _to_float(item.get("implied-volatility-index"))
                raw_iv_5d = _to_float(item.get("implied-volatility-index-5-day-change"))
                earnings_obj = item.get("earnings")
                earnings_dt = (
                    _parse_iso_date(earnings_obj.get("expected-report-date"))
                    if isinstance(earnings_obj, dict)
                    else None
                )

                results[sym] = TastyMarketMetric(
                    symbol=sym,
                    iv_rank=_normalize_pct_0_100(raw_ivr),
                    iv_percentile=_normalize_pct_0_100(raw_ivp),
                    iv_index=_normalize_iv_decimal(raw_iv_idx),
                    iv_5d_change=raw_iv_5d,
                    liquidity_rating=_to_int(item.get("liquidity-rating")),
                    liquidity_value=_to_float(item.get("liquidity-value")),
                    beta=_to_float(item.get("beta")),
                    earnings_date=earnings_dt,
                )
        return results

    def get_api_quote_token(self) -> Tuple[str, str]:
        """Mint a temporary DXLink WebSocket quote token and URL."""
        payload = self._get_json("/api-quote-tokens")
        data = payload.get("data") or {}
        token = str(data.get("token") or "").strip()
        dxlink_url = str(data.get("dxlink-url") or "").strip()
        if not token or not dxlink_url:
            raise TastytradeAPIError("Tastytrade /api-quote-tokens missing token or dxlink-url.")
        return token, dxlink_url

    def get_dxlink_greeks_snapshot(
        self,
        streamer_symbols: Sequence[str],
        *,
        timeout_sec: float = DEFAULT_DXLINK_TIMEOUT_SEC,
        include_quotes: bool = False,
    ) -> Tuple[Dict[str, DxLinkGreeksSnapshot], Dict[str, Tuple[Optional[float], Optional[float]]]]:
        """
        Open a short-lived DXLink WebSocket session, subscribe in one batch to
        `Greeks` (and optionally `Quote`) for all `streamer_symbols`, collect
        one snapshot burst within `timeout_sec`, and close cleanly.
        """
        unique_syms = list(dict.fromkeys(s.strip() for s in streamer_symbols if s and s.strip()))
        if not unique_syms:
            return {}, {}
        if not _websockets_available or websockets is None:
            raise TastytradeAPIError("`websockets` package is not installed for DXLink Greeks streaming.")

        token, dxlink_url = self.get_api_quote_token()
        return _run_async_coro(
            self._collect_dxlink_snapshot_async(
                dxlink_url=dxlink_url,
                quote_token=token,
                streamer_symbols=unique_syms,
                timeout_sec=timeout_sec,
                include_quotes=include_quotes,
            )
        )

    async def _collect_dxlink_snapshot_async(
        self,
        *,
        dxlink_url: str,
        quote_token: str,
        streamer_symbols: List[str],
        timeout_sec: float,
        include_quotes: bool,
    ) -> Tuple[Dict[str, DxLinkGreeksSnapshot], Dict[str, Tuple[Optional[float], Optional[float]]]]:
        greeks_map: Dict[str, DxLinkGreeksSnapshot] = {}
        quotes_map: Dict[str, Tuple[Optional[float], Optional[float]]] = {}
        target_set = set(streamer_symbols)
        deadline = time.monotonic() + max(1.5, float(timeout_sec))
        compact_fields: Dict[str, List[str]] = {"Greeks": list(DXLINK_GREEKS_FIELDS)}
        if include_quotes:
            compact_fields["Quote"] = list(DXLINK_QUOTE_FIELDS)

        async with websockets.connect(
            dxlink_url,
            open_timeout=min(timeout_sec, 10.0),
            close_timeout=2.0,
        ) as ws:
            # 1. SETUP
            await ws.send(
                json.dumps(
                    {
                        "type": "SETUP",
                        "channel": 0,
                        "version": "0.1-DXF-JS/0.3.0",
                        "keepaliveTimeout": 60,
                        "acceptKeepaliveTimeout": 60,
                    }
                )
            )

            # 2. AUTH (send immediately or upon UNAUTHORIZED)
            await ws.send(json.dumps({"type": "AUTH", "channel": 0, "token": quote_token}))

            channel_requested = False
            subscribed = False

            while time.monotonic() < deadline:
                remaining = max(0.05, deadline - time.monotonic())
                try:
                    raw_msg = await asyncio.wait_for(ws.recv(), timeout=remaining)
                except asyncio.TimeoutError:
                    break

                try:
                    msg = json.loads(raw_msg)
                except (TypeError, ValueError):
                    continue

                msg_type = msg.get("type")
                if msg_type == "KEEPALIVE":
                    await ws.send(json.dumps({"type": "KEEPALIVE", "channel": 0}))
                    continue

                if msg_type == "AUTH_STATE":
                    state = str(msg.get("state") or "").upper()
                    if state == "AUTHORIZED" and not channel_requested:
                        channel_requested = True
                        await ws.send(
                            json.dumps(
                                {
                                    "type": "CHANNEL_REQUEST",
                                    "channel": 3,
                                    "service": "FEED",
                                    "parameters": {"contract": "AUTO"},
                                }
                            )
                        )
                    continue

                if msg_type == "CHANNEL_OPENED" and msg.get("channel") == 3 and not subscribed:
                    subscribed = True
                    await ws.send(
                        json.dumps(
                            {
                                "type": "FEED_SETUP",
                                "channel": 3,
                                "acceptDataFormat": "COMPACT",
                                "acceptAggregationPeriod": 0.1,
                                "acceptEventFields": compact_fields,
                            }
                        )
                    )
                    add_items = [{"type": "Greeks", "symbol": s} for s in streamer_symbols]
                    if include_quotes:
                        add_items.extend({"type": "Quote", "symbol": s} for s in streamer_symbols)
                    await ws.send(
                        json.dumps(
                            {
                                "type": "FEED_SUBSCRIPTION",
                                "channel": 3,
                                "reset": True,
                                "add": add_items,
                            }
                        )
                    )
                    continue

                if msg_type == "FEED_CONFIG" and isinstance(msg.get("eventFields"), dict):
                    for k, v in msg["eventFields"].items():
                        if isinstance(v, list) and v:
                            compact_fields[str(k)] = [str(f) for f in v]
                    continue

                if msg_type == "FEED_DATA":
                    g_batch, q_batch = parse_dxlink_feed_data(msg, compact_fields)
                    greeks_map.update(g_batch)
                    quotes_map.update(q_batch)
                    # Stop early once every requested contract has returned Greeks
                    have_all_greeks = target_set.issubset(greeks_map.keys())
                    have_all_quotes = (not include_quotes) or target_set.issubset(quotes_map.keys())
                    if have_all_greeks and have_all_quotes:
                        break

        return greeks_map, quotes_map

    def test_connection(self) -> TastyConnectionTestResult:
        """Run a lightweight 3-step live check: OAuth2, SPY market-metrics, DXLink token."""
        oauth_ok = False
        metrics_ok = False
        dxlink_ok = False
        spy_ivr: Optional[float] = None
        spy_iv: Optional[float] = None
        dxlink_url: Optional[str] = None

        try:
            self._ensure_access_token(force_refresh=True)
            oauth_ok = True

            metrics = self.get_market_metrics(["SPY"])
            spy_m = metrics.get("SPY")
            if spy_m is not None:
                metrics_ok = True
                spy_ivr = spy_m.iv_rank
                spy_iv = spy_m.iv_index

            _tok, dxlink_url = self.get_api_quote_token()
            dxlink_ok = True
            return TastyConnectionTestResult(
                ok=True,
                oauth_ok=oauth_ok,
                metrics_ok=metrics_ok,
                dxlink_token_ok=dxlink_ok,
                spy_ivr=spy_ivr,
                spy_iv_index=spy_iv,
                dxlink_url=dxlink_url,
            )
        except Exception as exc:
            return TastyConnectionTestResult(
                ok=False,
                oauth_ok=oauth_ok,
                metrics_ok=metrics_ok,
                dxlink_token_ok=dxlink_ok,
                spy_ivr=spy_ivr,
                spy_iv_index=spy_iv,
                dxlink_url=dxlink_url,
                error=str(exc),
            )
