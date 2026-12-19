"""
Seeking Alpha Quant Ratings Ingestion & Fail-Closed Freshness Service
(Phase 2, Steps 4 & 5).

Core Guarantees:
1. Flexible Multi-Format Parsing:
   - Reads Seeking Alpha .xlsx exports (All Quant Rated Stocks, All Quant Rated ETFs,
     or multi-sheet Portfolio/Watchlist exports with Summary/Ratings tabs).
   - Strictly ignores Seeking Alpha Price / Change % columns to protect Price Integrity.
   - Treats a valid numeric Quant Rating (0 < score <= 5.0) as mandatory per row.
2. Upsert-Only Persistence with Smart Column Preservation:
   - Chunked bulk upserts (PostgreSQL ON CONFLICT DO UPDATE; SQLite fallback for tests).
   - Never deletes symbols omitted from an upload; they naturally expire after
     QUANT_RATING_MAX_AGE_DAYS days.
   - Partial-column exports (e.g., Portfolio Summary without Company Name / Quant Ranking)
     preserve previously stored metadata columns instead of overwriting them with NULL.
3. Strict Fail-Closed Freshness:
   - Ratings older than QUANT_RATING_MAX_AGE_DAYS (default 7) NEVER return numeric scores.
   - All timestamps are stored in UTC and rendered explicitly in Eastern Time (ET).
"""
from __future__ import annotations

import datetime
import io
import math
import os
import posixpath
import re
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import dataclass, field
from typing import BinaryIO, Dict, FrozenSet, Iterable, Iterator, List, Optional, Sequence, Set, Tuple, Union

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from market_data_service import ensure_utc, format_et_timestamp
from models import TickerMappings, TickerQuantRatings
from security_guardrails import (
    SecurityGuardrailResult,
    SecurityGuardrailService,
    build_guardrail_result_from_codes,
    classify_security,
)

# Central configurable freshness cutoff (days). Tunable in one place.
QUANT_RATING_MAX_AGE_DAYS: int = 7

ASSET_CLASS_STOCK: str = "STOCK"
ASSET_CLASS_ETF: str = "ETF"

UPSERT_BATCH_SIZE: int = 1000

# Normalized (lowercase, single-space) header aliases across Seeking Alpha exports
_SYMBOL_ALIASES: FrozenSet[str] = frozenset({"symbol", "ticker"})
_QUANT_RATING_ALIASES: FrozenSet[str] = frozenset({"quant rating", "quant score"})
_SA_ANALYST_ALIASES: FrozenSet[str] = frozenset({
    "sa analyst ratings",
    "sa analyst rating",
    "sa analysts score",
    "sa analysts rating",
    "sa analysts ratings",
})
_WALL_STREET_ALIASES: FrozenSet[str] = frozenset({
    "wall street ratings",
    "wall street rating",
    "wall st. score",
    "wall st. rating",
    "wall st score",
    "wall st rating",
})
_QUANT_RANKING_ALIASES: FrozenSet[str] = frozenset({"quant ranking", "quant rank"})
_COMPANY_NAME_ALIASES: FrozenSet[str] = frozenset({"company name"})
_FUND_NAME_ALIASES: FrozenSet[str] = frozenset({"fund name"})
_GENERIC_NAME_ALIASES: FrozenSet[str] = frozenset({"name"})

# Bundle B: Extended optional Seeking Alpha columns (Stocks, ETFs & Optional Ownership)
_TRANSIENT_PRICE_ALIASES: FrozenSet[str] = frozenset({"price", "last price"})
_TARGET_RETURN_ALIASES: FrozenSet[str] = frozenset({"target price return %", "target price return"})
_MARKET_CAP_ALIASES: FrozenSet[str] = frozenset({"market cap", "aum"})
_SECTOR_INDUSTRY_ALIASES: FrozenSet[str] = frozenset({
    "sector & industry",
    "asset class & sub-class",
    "asset class & sub class",
    "industry",
    "sector",
})
_SA_ANALYST_COUNT_ALIASES: FrozenSet[str] = frozenset({"# sa analysts covering", "sa analysts covering"})
_DAYS_AT_QUANT_ALIASES: FrozenSet[str] = frozenset({"days at quant rating"})
_SHORT_INTEREST_ALIASES: FrozenSet[str] = frozenset({"short interest"})
_WEEK_VOL_SHARES_ALIASES: FrozenSet[str] = frozenset({"week vol / shares"})

# Stock Factor Grades (A+..F)
_STOCK_GRADE_COLUMNS: Dict[str, FrozenSet[str]] = {
    "valuation": frozenset({"valuation"}),
    "growth": frozenset({"growth"}),
    "profitability": frozenset({"profitability"}),
    "momentum": frozenset({"momentum"}),
    "eps_revisions": frozenset({"eps rev.", "eps rev", "eps revisions"}),
}

# ETF Factor Grades (A+..F)
_ETF_GRADE_COLUMNS: Dict[str, FrozenSet[str]] = {
    "etf_momentum": frozenset({"etf momentum"}),
    "etf_expenses": frozenset({"etf expenses"}),
    "etf_dividends": frozenset({"etf dividends"}),
    "etf_risk": frozenset({"etf risk"}),
    "etf_liquidity": frozenset({"etf liquidity"}),
}

# Dividend Columns (SA Yield % intentionally ignored — live yield is computed dynamically from Div Rate / live_price)
_DIVIDEND_GRADE_COLUMNS: Dict[str, FrozenSet[str]] = {
    "div_safety": frozenset({"div safety"}),
    "div_growth": frozenset({"div growth"}),
    "div_consistency": frozenset({"div consistency"}),
}
_DIV_RATE_FWD_ALIASES: FrozenSet[str] = frozenset({"div rate fwd", "dividend rate fwd"})
_DIV_RATE_TTM_ALIASES: FrozenSet[str] = frozenset({"div rate ttm", "dividend rate ttm"})
_PAYOUT_RATIO_ALIASES: FrozenSet[str] = frozenset({"payout ratio"})
_DIV_FREQUENCY_ALIASES: FrozenSet[str] = frozenset({"frequency", "div frequency"})
_EX_DIV_DATE_ALIASES: FrozenSet[str] = frozenset({"ex-div date", "ex div date"})
_DIV_GROWTH_5Y_ALIASES: FrozenSet[str] = frozenset({"div growth 5y"})
_CONSECUTIVE_YEARS_ALIASES: FrozenSet[str] = frozenset({"consecutive years"})

# Optional Ownership Flow Columns (captured automatically if user adds them to SA Screener)
_OWNERSHIP_PCT_COLUMNS: Dict[str, FrozenSet[str]] = {
    "insider_pct": frozenset({"insider %"}),
    "institutional_pct": frozenset({"institutional %"}),
    "inst_total_last_qtr_pct": frozenset({"institutions total last quarter %"}),
    "inst_bought_last_qtr_pct": frozenset({"institutions bought last quarter %"}),
    "inst_sold_last_qtr_pct": frozenset({"institutions sold last quarter %"}),
    "insiders_bought_last_qtr_pct": frozenset({"insiders bought last quarter %"}),
    "insiders_total_last_qtr_pct": frozenset({"insiders total last quarter %"}),
}

# Target Price Return ratio bounds (Excel decimal fraction: -1.0 = -100% bug, +5.0 = +500% outlier)
SA_TARGET_MIN_RATIO: float = -0.99
SA_TARGET_MAX_RATIO: float = 5.0

_VALID_LETTER_GRADES: FrozenSet[str] = frozenset({
    "A+", "A", "A-", "B+", "B", "B-", "C+", "C", "C-", "D+", "D", "D-", "F",
})

# Preferred worksheet names when scanning multi-sheet Seeking Alpha workbooks
_PREFERRED_SHEET_NAMES: Tuple[str, ...] = ("screener", "summary", "ratings")

# Non-symbol footer/placeholder tokens to skip cleanly
_IGNORED_SYMBOL_TOKENS: FrozenSet[str] = frozenset({
    "",
    "-",
    "--",
    "N/A",
    "NA",
    "TOTAL",
    "GRAND TOTAL",
    "SUMMARY",
    "AVERAGE",
})

_MISSING_VALUE_TOKENS: FrozenSet[str] = frozenset({
    "",
    "-",
    "--",
    "n/a",
    "na",
    "none",
    "null",
    "not covered",
    "pending",
})


@dataclass(frozen=True)
class ParsedQuantRow:
    """Single validated Seeking Alpha rating row ready for upsert."""

    symbol: str
    quant_rating: float
    sa_analyst_rating: Optional[float] = None
    wall_street_rating: Optional[float] = None
    quant_ranking: Optional[int] = None
    name: Optional[str] = None
    asset_class: Optional[str] = None
    market_cap: Optional[float] = None
    sector_industry: Optional[str] = None
    sa_target_price: Optional[float] = None
    risk_tier: Optional[int] = None
    risk_flags: Tuple[str, ...] = ()
    metrics: Optional[Dict[str, object]] = None


@dataclass
class ParsedQuantUpload:
    """Structured result of parsing a Seeking Alpha .xlsx export."""

    filename: str
    sheet_name: str
    detected_asset_class: Optional[str]
    present_columns: FrozenSet[str]
    rows: List[ParsedQuantRow] = field(default_factory=list)
    skipped_no_quant: int = 0
    skipped_invalid: int = 0
    warnings: List[str] = field(default_factory=list)

    @property
    def row_count(self) -> int:
        return len(self.rows)

    @property
    def asset_class_label(self) -> str:
        if self.detected_asset_class == ASSET_CLASS_STOCK:
            return "Stocks"
        if self.detected_asset_class == ASSET_CLASS_ETF:
            return "ETFs"
        return "Mixed / Watchlist"

    @property
    def guardrail_tier_counts(self) -> Dict[int, int]:
        counts = {1: 0, 2: 0, 3: 0}
        for r in self.rows:
            if r.risk_tier in counts:
                counts[r.risk_tier] += 1
        return counts


@dataclass(frozen=True)
class QuantRatingResult:
    """
    Immutable fail-closed Quant Rating lookup result.

    When `is_available` is False (missing or stale > max_age_days), all numeric
    rating fields (`quant_rating`, `sa_analyst_rating`, `wall_street_rating`,
    `quant_ranking`, `sa_target_price`, `metrics`) are strictly None so downstream
    UI and calculations cannot accidentally display or aggregate expired ratings.
    Structural guardrails (`risk_tier`, `risk_flags`) remain available even if ratings age out!
    """

    raw_symbol: str
    matched_symbol: Optional[str]
    asset_class: Optional[str]
    name: Optional[str]
    quant_rating: Optional[float]
    sa_analyst_rating: Optional[float]
    wall_street_rating: Optional[float]
    quant_ranking: Optional[int]
    uploaded_at: Optional[datetime.datetime]
    is_stale: bool
    is_available: bool
    max_age_days: int = QUANT_RATING_MAX_AGE_DAYS
    error: Optional[str] = None
    market_cap: Optional[float] = None
    sector_industry: Optional[str] = None
    sa_target_price: Optional[float] = None
    risk_tier: Optional[int] = None
    risk_flags: Tuple[str, ...] = ()
    metrics: Optional[Dict[str, object]] = None

    @property
    def uploaded_at_et_str(self) -> str:
        if self.uploaded_at is None:
            return "Unavailable"
        return format_et_timestamp(self.uploaded_at)

    @property
    def age_days(self) -> Optional[float]:
        if self.uploaded_at is None:
            return None
        now_utc = datetime.datetime.now(datetime.timezone.utc)
        delta = now_utc - ensure_utc(self.uploaded_at)
        return max(0.0, delta.total_seconds() / 86400.0)


@dataclass(frozen=True)
class QuantRatingsStatus:
    """Global freshness summary for stored Seeking Alpha Quant Ratings."""

    max_age_days: int
    total_count: int
    fresh_count: int
    stale_count: int
    latest_uploaded_at: Optional[datetime.datetime]
    stock_total: int
    stock_fresh: int
    stock_latest_uploaded_at: Optional[datetime.datetime]
    etf_total: int
    etf_fresh: int
    etf_latest_uploaded_at: Optional[datetime.datetime]
    other_total: int
    other_fresh: int
    other_latest_uploaded_at: Optional[datetime.datetime]


# ---------------------------------------------------------------------------
# Parsing helpers
# ---------------------------------------------------------------------------

def _normalize_header(value: object) -> str:
    if value is None:
        return ""
    return re.sub(r"\s+", " ", str(value).strip()).lower()


def _normalize_symbol(value: object) -> Optional[str]:
    if value is None or isinstance(value, bool):
        return None
    cleaned = str(value).strip().upper()
    if cleaned in _IGNORED_SYMBOL_TOKENS:
        return None
    # Real ticker symbols do not contain whitespace and fit within VARCHAR(20)
    if len(cleaned) > 20 or any(ch.isspace() for ch in cleaned):
        return None
    return cleaned


def _parse_rating_score(value: object) -> Optional[float]:
    """Parse a Seeking Alpha numeric score (expected in (0.0, 5.0])."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        num = float(value)
    else:
        raw = str(value).strip()
        if raw.lower() in _MISSING_VALUE_TOKENS:
            return None
        raw = raw.replace(",", "")
        try:
            num = float(raw)
        except ValueError:
            return None

    if not math.isfinite(num) or num <= 0.0 or num > 5.0:
        return None
    return round(num, 4)


def _parse_rank_int(value: object) -> Optional[int]:
    """Parse an integer Quant Ranking (supports int, float, '1,234', or '488 out of 4195')."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    if isinstance(value, float):
        if math.isfinite(value) and value > 0 and value.is_integer():
            return int(value)
        return None

    raw = str(value).strip()
    if raw.lower() in _MISSING_VALUE_TOKENS:
        return None
    match = re.match(r"^([\d,]+)(?:\s+out\s+of\b.*)?$", raw, flags=re.IGNORECASE)
    if not match:
        return None
    try:
        rank = int(match.group(1).replace(",", ""))
        return rank if rank > 0 else None
    except ValueError:
        return None


def _parse_name(value: object) -> Optional[str]:
    if value is None or isinstance(value, bool):
        return None
    cleaned = str(value).strip()
    if not cleaned or cleaned.lower() in _MISSING_VALUE_TOKENS:
        return None
    return cleaned[:255]


def _parse_optional_float(value: object) -> Optional[float]:
    """Parse a raw float, optional $ / commas, or shorthand suffix (K/M/B/T)."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        num = float(value)
        return num if math.isfinite(num) else None
    raw = str(value).strip()
    if not raw or raw.lower() in _MISSING_VALUE_TOKENS:
        return None
    clean = raw.replace("$", "").replace(",", "").replace("%", "").strip()
    mult = 1.0
    if clean and clean[-1].upper() in ("K", "M", "B", "T"):
        suffix = clean[-1].upper()
        mult = {"K": 1e3, "M": 1e6, "B": 1e9, "T": 1e12}[suffix]
        clean = clean[:-1].strip()
    try:
        num = float(clean) * mult
        return num if math.isfinite(num) else None
    except ValueError:
        return None


def _parse_excel_pct(value: object) -> Optional[float]:
    """
    Parse a Seeking Alpha Excel percentage cell to percentage points (e.g., 0.2278 -> 22.78).
    Handles both Excel raw decimal ratios ('0.0619') and explicit '%' strings ('6.19%').
    """
    if value is None or isinstance(value, bool):
        return None
    raw_str = str(value).strip()
    if not raw_str or raw_str.lower() in _MISSING_VALUE_TOKENS:
        return None
    has_pct_sign = "%" in raw_str
    num = _parse_optional_float(raw_str)
    if num is None:
        return None
    if has_pct_sign:
        return round(num, 2)
    return round(num * 100.0, 2)


def _parse_excel_ratio(value: object) -> Optional[float]:
    """Parse a Seeking Alpha Excel percentage cell as a decimal ratio (e.g., 0.6372 for +63.72%)."""
    if value is None or isinstance(value, bool):
        return None
    raw_str = str(value).strip()
    if not raw_str or raw_str.lower() in _MISSING_VALUE_TOKENS:
        return None
    has_pct_sign = "%" in raw_str
    num = _parse_optional_float(raw_str)
    if num is None:
        return None
    return (num / 100.0) if has_pct_sign else num


def _parse_letter_grade(value: object) -> Optional[str]:
    if value is None or isinstance(value, bool):
        return None
    cleaned = str(value).strip().upper()
    return cleaned if cleaned in _VALID_LETTER_GRADES else None


def _parse_optional_int(value: object) -> Optional[int]:
    num = _parse_optional_float(value)
    if num is None:
        return None
    try:
        return int(round(num))
    except (ValueError, OverflowError):
        return None


def _parse_excel_date(value: object) -> Optional[str]:
    """Parse an Excel serial day integer (e.g., 46358 -> '2026-12-02') or clean date string."""
    if value is None or isinstance(value, bool):
        return None
    raw = str(value).strip()
    if not raw or raw.lower() in _MISSING_VALUE_TOKENS:
        return None
    num = _parse_optional_float(raw)
    if num is not None and 20000 <= num <= 80000:
        try:
            d = datetime.date(1899, 12, 30) + datetime.timedelta(days=int(num))
            return d.isoformat()
        except Exception:
            return None
    return raw[:30]


def _match_header_row(row_values: Sequence[object]) -> Optional[Tuple[Dict[str, int], Optional[str]]]:
    """
    Attempt to map a row's headers to canonical field indices.
    Returns (column_map, detected_asset_class) if both `symbol` and `quant_rating`
    are found; otherwise returns None.
    """
    col_map: Dict[str, int] = {}
    detected_asset_class: Optional[str] = None

    for idx, cell in enumerate(row_values):
        norm = _normalize_header(cell)
        if not norm:
            continue
        if norm in _SYMBOL_ALIASES and "symbol" not in col_map:
            col_map["symbol"] = idx
        elif norm in _QUANT_RATING_ALIASES and "quant_rating" not in col_map:
            col_map["quant_rating"] = idx
        elif norm in _SA_ANALYST_ALIASES and "sa_analyst_rating" not in col_map:
            col_map["sa_analyst_rating"] = idx
        elif norm in _WALL_STREET_ALIASES and "wall_street_rating" not in col_map:
            col_map["wall_street_rating"] = idx
        elif norm in _QUANT_RANKING_ALIASES and "quant_ranking" not in col_map:
            col_map["quant_ranking"] = idx
        elif norm in _COMPANY_NAME_ALIASES and "name" not in col_map:
            col_map["name"] = idx
            detected_asset_class = ASSET_CLASS_STOCK
        elif norm in _FUND_NAME_ALIASES and "name" not in col_map:
            col_map["name"] = idx
            detected_asset_class = ASSET_CLASS_ETF
        elif norm in _GENERIC_NAME_ALIASES and "name" not in col_map:
            col_map["name"] = idx
        elif norm in _TRANSIENT_PRICE_ALIASES and "_transient_price" not in col_map:
            col_map["_transient_price"] = idx
        elif norm in _TARGET_RETURN_ALIASES and "_target_return_pct" not in col_map:
            col_map["_target_return_pct"] = idx
        elif norm in _MARKET_CAP_ALIASES and "market_cap" not in col_map:
            col_map["market_cap"] = idx
            if norm == "aum" and detected_asset_class is None:
                detected_asset_class = ASSET_CLASS_ETF
        elif norm in _SECTOR_INDUSTRY_ALIASES and "sector_industry" not in col_map:
            col_map["sector_industry"] = idx
        elif norm in _SA_ANALYST_COUNT_ALIASES and "sa_analyst_count" not in col_map:
            col_map["sa_analyst_count"] = idx
        elif norm in _DAYS_AT_QUANT_ALIASES and "days_at_quant_rating" not in col_map:
            col_map["days_at_quant_rating"] = idx
        elif norm in _SHORT_INTEREST_ALIASES and "short_interest_pct" not in col_map:
            col_map["short_interest_pct"] = idx
        elif norm in _WEEK_VOL_SHARES_ALIASES and "week_vol_shares_pct" not in col_map:
            col_map["week_vol_shares_pct"] = idx
        elif norm in _DIV_RATE_FWD_ALIASES and "div_rate_fwd" not in col_map:
            col_map["div_rate_fwd"] = idx
        elif norm in _DIV_RATE_TTM_ALIASES and "div_rate_ttm" not in col_map:
            col_map["div_rate_ttm"] = idx
        elif norm in _PAYOUT_RATIO_ALIASES and "payout_ratio_pct" not in col_map:
            col_map["payout_ratio_pct"] = idx
        elif norm in _DIV_FREQUENCY_ALIASES and "div_frequency" not in col_map:
            col_map["div_frequency"] = idx
        elif norm in _EX_DIV_DATE_ALIASES and "ex_div_date" not in col_map:
            col_map["ex_div_date"] = idx
        elif norm in _DIV_GROWTH_5Y_ALIASES and "div_growth_5y_pct" not in col_map:
            col_map["div_growth_5y_pct"] = idx
        elif norm in _CONSECUTIVE_YEARS_ALIASES and "consecutive_years" not in col_map:
            col_map["consecutive_years"] = idx
        else:
            for k, aliases in _STOCK_GRADE_COLUMNS.items():
                if norm in aliases and f"fg:{k}" not in col_map:
                    col_map[f"fg:{k}"] = idx
                    break
            for k, aliases in _ETF_GRADE_COLUMNS.items():
                if norm in aliases and f"efg:{k}" not in col_map:
                    col_map[f"efg:{k}"] = idx
                    if detected_asset_class is None:
                        detected_asset_class = ASSET_CLASS_ETF
                    break
            for k, aliases in _DIVIDEND_GRADE_COLUMNS.items():
                if norm in aliases and f"dg:{k}" not in col_map:
                    col_map[f"dg:{k}"] = idx
                    break
            for k, aliases in _OWNERSHIP_PCT_COLUMNS.items():
                if norm in aliases and f"own:{k}" not in col_map:
                    col_map[f"own:{k}"] = idx
                    break

    if "symbol" in col_map and "quant_rating" in col_map:
        return col_map, detected_asset_class
    return None


def _ordered_sheet_names(sheet_names: Sequence[str]) -> List[str]:
    """Order worksheet names so Screener / Summary / Ratings are checked first."""
    lower_to_orig = {s.lower(): s for s in sheet_names}
    ordered: List[str] = []
    for preferred in _PREFERRED_SHEET_NAMES:
        if preferred in lower_to_orig:
            ordered.append(lower_to_orig[preferred])
    for name in sheet_names:
        if name not in ordered:
            ordered.append(name)
    return ordered


_OOXML_MAIN_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
_OOXML_REL_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_OOXML_PKG_REL_NS = "http://schemas.openxmlformats.org/package/2006/relationships"


def _col_letters_to_index(col_letters: str) -> int:
    """Convert Excel column letters (e.g., 'A'->0, 'Z'->25, 'AA'->26) to 0-based index."""
    idx = 0
    for ch in col_letters:
        if "A" <= ch <= "Z":
            idx = idx * 26 + (ord(ch) - ord("A") + 1)
        elif "a" <= ch <= "z":
            idx = idx * 26 + (ord(ch) - ord("a") + 1)
    return idx - 1


def _load_ooxml_shared_strings(zf: zipfile.ZipFile) -> List[str]:
    """Load xl/sharedStrings.xml if present."""
    if "xl/sharedStrings.xml" not in zf.namelist():
        return []
    shared: List[str] = []
    si_tag = f"{{{_OOXML_MAIN_NS}}}si"
    t_tag = f"{{{_OOXML_MAIN_NS}}}t"
    with zf.open("xl/sharedStrings.xml") as f:
        for _event, elem in ET.iterparse(f, events=("end",)):
            if elem.tag == si_tag:
                shared.append("".join(t.text or "" for t in elem.iter(t_tag)))
                elem.clear()
    return shared


def _list_ooxml_sheets(zf: zipfile.ZipFile) -> List[Tuple[str, str]]:
    """
    Return [(sheet_name, zip_member_path), ...] from xl/workbook.xml and
    xl/_rels/workbook.xml.rels.
    """
    rels_map: Dict[str, str] = {}
    if "xl/_rels/workbook.xml.rels" in zf.namelist():
        rels_root = ET.fromstring(zf.read("xl/_rels/workbook.xml.rels"))
        for rel in rels_root.findall(f"{{{_OOXML_PKG_REL_NS}}}Relationship"):
            r_id = rel.attrib.get("Id")
            target = rel.attrib.get("Target")
            if r_id and target:
                if target.startswith("/"):
                    member = target.lstrip("/")
                else:
                    member = posixpath.normpath(posixpath.join("xl", target))
                rels_map[r_id] = member

    if "xl/workbook.xml" not in zf.namelist():
        raise ValueError("Missing xl/workbook.xml in workbook archive.")

    wb_root = ET.fromstring(zf.read("xl/workbook.xml"))
    sheets: List[Tuple[str, str]] = []
    for idx, sheet_el in enumerate(wb_root.findall(f".//{{{_OOXML_MAIN_NS}}}sheet"), start=1):
        name = sheet_el.attrib.get("name", f"Sheet{idx}")
        r_id = sheet_el.attrib.get(f"{{{_OOXML_REL_NS}}}id")
        member = rels_map.get(r_id or "", f"xl/worksheets/sheet{idx}.xml")
        if member in zf.namelist():
            sheets.append((name, member))
    return sheets


def _iter_ooxml_sheet_rows(
    zf: zipfile.ZipFile,
    member_path: str,
    shared_strings: Sequence[str],
    max_rows: Optional[int] = None,
) -> Iterator[List[object]]:
    """
    Stream row value lists from an OOXML worksheet's <sheetData> block.
    Stops immediately when </sheetData> closes, safely ignoring malformed
    <conditionalFormatting> or styling XML emitted by Seeking Alpha.
    """
    sheet_data_tag = f"{{{_OOXML_MAIN_NS}}}sheetData"
    row_tag = f"{{{_OOXML_MAIN_NS}}}row"
    c_tag = f"{{{_OOXML_MAIN_NS}}}c"
    v_tag = f"{{{_OOXML_MAIN_NS}}}v"
    is_tag = f"{{{_OOXML_MAIN_NS}}}is"
    t_tag = f"{{{_OOXML_MAIN_NS}}}t"

    yielded = 0
    with zf.open(member_path) as f:
        for _event, elem in ET.iterparse(f, events=("end",)):
            if elem.tag == row_tag:
                cells: Dict[int, object] = {}
                next_col = 0
                for c_el in elem.findall(c_tag):
                    ref = c_el.attrib.get("r", "")
                    if ref:
                        col_letters = "".join(ch for ch in ref if ch.isalpha())
                        col_idx = _col_letters_to_index(col_letters) if col_letters else next_col
                    else:
                        col_idx = next_col
                    next_col = col_idx + 1

                    cell_type = c_el.attrib.get("t")
                    val: object = None
                    if cell_type == "inlineStr":
                        is_el = c_el.find(is_tag)
                        if is_el is not None:
                            val = "".join(t.text or "" for t in is_el.iter(t_tag))
                    else:
                        v_el = c_el.find(v_tag)
                        if v_el is not None and v_el.text is not None:
                            if cell_type == "s":
                                try:
                                    val = shared_strings[int(v_el.text)]
                                except (ValueError, IndexError):
                                    val = None
                            elif cell_type == "b":
                                val = v_el.text == "1"
                            else:
                                val = v_el.text
                    cells[col_idx] = val

                if cells:
                    width = max(cells.keys()) + 1
                    row_list: List[object] = [cells.get(i) for i in range(width)]
                else:
                    row_list = []

                elem.clear()
                yield row_list
                yielded += 1
                if max_rows is not None and yielded >= max_rows:
                    return
            elif elem.tag == sheet_data_tag:
                elem.clear()
                return


def parse_seeking_alpha_xlsx(
    file_source: Union[bytes, bytearray, BinaryIO, str, os.PathLike],
    filename: str = "seeking_alpha_export.xlsx",
) -> ParsedQuantUpload:
    """
    Parse a Seeking Alpha .xlsx workbook using streaming OOXML (<sheetData>) parsing.

    Supports:
    - All Quant Rated Stocks (`Screener` sheet)
    - All Quant Rated ETFs (`Screener` sheet)
    - Multi-sheet Portfolio/Watchlist exports (`Summary` or `Ratings` sheets)

    Safely ignores non-standard <conditionalFormatting> XML emitted by Seeking Alpha,
    strictly ignores Price / Change %, and skips any row without a numeric Quant Rating.
    """
    if isinstance(file_source, (bytes, bytearray)):
        stream: Union[BinaryIO, str, os.PathLike] = io.BytesIO(file_source)
    else:
        stream = file_source
        if hasattr(stream, "seek"):
            stream.seek(0)

    try:
        zf = zipfile.ZipFile(stream, "r")
    except Exception as exc:
        raise ValueError(f"Unable to open '{filename}' as an Excel (.xlsx) workbook: {exc}") from exc

    with zf:
        try:
            sheets = _list_ooxml_sheets(zf)
            shared_strings = _load_ooxml_shared_strings(zf)
        except Exception as exc:
            raise ValueError(f"Invalid Excel (.xlsx) structure in '{filename}': {exc}") from exc

        sheet_lookup = {name: member for name, member in sheets}
        sheet_names = [name for name, _ in sheets]

        selected_sheet_name: Optional[str] = None
        selected_member: Optional[str] = None
        col_map: Optional[Dict[str, int]] = None
        detected_asset_class: Optional[str] = None
        header_row_idx = 0

        for sheet_name in _ordered_sheet_names(sheet_names):
            member = sheet_lookup[sheet_name]
            for row_idx, row in enumerate(
                _iter_ooxml_sheet_rows(zf, member, shared_strings, max_rows=5),
                start=1,
            ):
                matched = _match_header_row(row)
                if matched is not None:
                    col_map, detected_asset_class = matched
                    selected_sheet_name = sheet_name
                    selected_member = member
                    header_row_idx = row_idx
                    break
            if selected_sheet_name is not None:
                break

        if selected_sheet_name is None or selected_member is None or col_map is None:
            raise ValueError(
                f"Could not find required columns ('Symbol' and 'Quant Rating' / 'Quant Score') "
                f"in any sheet of '{filename}'. Sheets inspected: {', '.join(sheet_names)}."
            )

        present_columns: Set[str] = set()
        for opt_col in (
            "sa_analyst_rating",
            "wall_street_rating",
            "quant_ranking",
            "name",
            "market_cap",
            "sector_industry",
        ):
            if opt_col in col_map:
                present_columns.add(opt_col)
        if "_transient_price" in col_map and "_target_return_pct" in col_map:
            present_columns.add("sa_target_price")
        if any(
            k.startswith(("fg:", "efg:", "dg:", "own:"))
            or k in (
                "sa_analyst_count",
                "days_at_quant_rating",
                "short_interest_pct",
                "week_vol_shares_pct",
                "div_rate_fwd",
                "div_rate_ttm",
                "payout_ratio_pct",
                "div_frequency",
                "ex_div_date",
                "div_growth_5y_pct",
                "consecutive_years",
            )
            for k in col_map
        ):
            present_columns.add("metrics")
        if detected_asset_class is not None:
            present_columns.add("asset_class")

        sym_idx = col_map["symbol"]
        quant_idx = col_map["quant_rating"]
        sa_idx = col_map.get("sa_analyst_rating")
        ws_idx = col_map.get("wall_street_rating")
        rank_idx = col_map.get("quant_ranking")
        name_idx = col_map.get("name")
        price_idx = col_map.get("_transient_price")
        tgt_ret_idx = col_map.get("_target_return_pct")
        mcap_idx = col_map.get("market_cap")
        ind_idx = col_map.get("sector_industry")

        fg_indices = {k[3:]: idx for k, idx in col_map.items() if k.startswith("fg:")}
        efg_indices = {k[4:]: idx for k, idx in col_map.items() if k.startswith("efg:")}
        dg_indices = {k[3:]: idx for k, idx in col_map.items() if k.startswith("dg:")}
        own_indices = {k[4:]: idx for k, idx in col_map.items() if k.startswith("own:")}

        def _cell(r: Sequence[object], idx: Optional[int]) -> object:
            return r[idx] if (idx is not None and idx < len(r)) else None

        parsed_by_symbol: Dict[str, ParsedQuantRow] = {}
        duplicate_symbols: List[str] = []
        skipped_no_quant = 0
        skipped_invalid = 0
        warnings: List[str] = []

        for row_num, row in enumerate(
            _iter_ooxml_sheet_rows(zf, selected_member, shared_strings),
            start=1,
        ):
            if row_num <= header_row_idx:
                continue
            if not row or all(cell is None or str(cell).strip() == "" for cell in row):
                continue

            raw_sym_cell = _cell(row, sym_idx)
            symbol = _normalize_symbol(raw_sym_cell)
            if symbol is None:
                skipped_invalid += 1
                continue

            raw_quant_cell = _cell(row, quant_idx)
            quant_rating = _parse_rating_score(raw_quant_cell)
            if quant_rating is None:
                skipped_no_quant += 1
                continue

            sa_rating = _parse_rating_score(_cell(row, sa_idx))
            ws_rating = _parse_rating_score(_cell(row, ws_idx))
            quant_rank = _parse_rank_int(_cell(row, rank_idx))
            name_val = _parse_name(_cell(row, name_idx))
            mcap_val = _parse_optional_float(_cell(row, mcap_idx))
            if mcap_val is not None and mcap_val <= 0:
                mcap_val = None
            raw_ind = _parse_name(_cell(row, ind_idx))
            sector_ind = raw_ind[:120] if raw_ind else None

            # Transient Target Price derivation (SA Price is NEVER stored!)
            sa_target_price: Optional[float] = None
            if price_idx is not None and tgt_ret_idx is not None:
                t_price = _parse_optional_float(_cell(row, price_idx))
                t_ratio = _parse_excel_ratio(_cell(row, tgt_ret_idx))
                if (
                    t_price is not None
                    and t_price > 0
                    and t_ratio is not None
                    and SA_TARGET_MIN_RATIO < t_ratio <= SA_TARGET_MAX_RATIO
                ):
                    derived = t_price * (1.0 + t_ratio)
                    if math.isfinite(derived) and derived > 0:
                        sa_target_price = round(derived, 4)

            # Build structured JSON metrics dict (only populated keys)
            metrics_dict: Dict[str, object] = {}
            if fg_indices:
                fg_vals = {
                    k: g
                    for k, idx in fg_indices.items()
                    if (g := _parse_letter_grade(_cell(row, idx))) is not None
                }
                if fg_vals:
                    metrics_dict["factor_grades"] = fg_vals
            if efg_indices:
                efg_vals = {
                    k: g
                    for k, idx in efg_indices.items()
                    if (g := _parse_letter_grade(_cell(row, idx))) is not None
                }
                if efg_vals:
                    metrics_dict["etf_grades"] = efg_vals

            div_dict: Dict[str, object] = {}
            for k, idx in dg_indices.items():
                if (g := _parse_letter_grade(_cell(row, idx))) is not None:
                    div_dict[k] = g
            if (v := _parse_optional_float(_cell(row, col_map.get("div_rate_fwd")))) is not None and v >= 0:
                div_dict["rate_fwd"] = round(v, 4)
            if (v := _parse_optional_float(_cell(row, col_map.get("div_rate_ttm")))) is not None and v >= 0:
                div_dict["rate_ttm"] = round(v, 4)
            if (v := _parse_excel_pct(_cell(row, col_map.get("payout_ratio_pct")))) is not None and v >= 0:
                div_dict["payout_ratio_pct"] = v
            if (v := _parse_name(_cell(row, col_map.get("div_frequency")))) is not None:
                div_dict["frequency"] = v[:40]
            if (v := _parse_excel_date(_cell(row, col_map.get("ex_div_date")))) is not None:
                div_dict["ex_div_date"] = v
            if (v := _parse_excel_pct(_cell(row, col_map.get("div_growth_5y_pct")))) is not None:
                div_dict["div_growth_5y_pct"] = v
            if (v := _parse_name(_cell(row, col_map.get("consecutive_years")))) is not None:
                div_dict["consecutive_years"] = v[:40]
            if div_dict:
                metrics_dict["dividends"] = div_dict

            if own_indices:
                own_vals = {
                    k: v
                    for k, idx in own_indices.items()
                    if (v := _parse_excel_pct(_cell(row, idx))) is not None
                }
                if own_vals:
                    metrics_dict["ownership"] = own_vals

            if (v := _parse_optional_int(_cell(row, col_map.get("sa_analyst_count")))) is not None and v >= 0:
                metrics_dict["sa_analyst_count"] = v
            if (v := _parse_optional_int(_cell(row, col_map.get("days_at_quant_rating")))) is not None and v >= 0:
                metrics_dict["days_at_quant_rating"] = v
            if (v := _parse_excel_pct(_cell(row, col_map.get("short_interest_pct")))) is not None and v >= 0:
                metrics_dict["short_interest_pct"] = v
            if (v := _parse_excel_pct(_cell(row, col_map.get("week_vol_shares_pct")))) is not None and v >= 0:
                metrics_dict["week_vol_shares_pct"] = v

            # Run 3-tier Tax-Trap & Security Guardrails classifier (zero API calls)
            guardrail = classify_security(
                symbol=symbol,
                name=name_val,
                asset_class=detected_asset_class,
                sector_industry=sector_ind,
                market_cap=mcap_val,
            )

            if symbol in parsed_by_symbol:
                duplicate_symbols.append(symbol)

            parsed_by_symbol[symbol] = ParsedQuantRow(
                symbol=symbol,
                quant_rating=quant_rating,
                sa_analyst_rating=sa_rating,
                wall_street_rating=ws_rating,
                quant_ranking=quant_rank,
                name=name_val,
                asset_class=detected_asset_class,
                market_cap=mcap_val,
                sector_industry=sector_ind,
                sa_target_price=sa_target_price,
                risk_tier=guardrail.risk_tier,
                risk_flags=guardrail.flags,
                metrics=metrics_dict if metrics_dict else None,
            )

        if duplicate_symbols:
            unique_dupes = sorted(set(duplicate_symbols))
            sample = ", ".join(unique_dupes[:5])
            suffix = f" (+{len(unique_dupes) - 5} more)" if len(unique_dupes) > 5 else ""
            warnings.append(
                f"Deduplicated {len(duplicate_symbols)} duplicate symbol row(s) (kept last occurrence): {sample}{suffix}"
            )

        return ParsedQuantUpload(
            filename=filename,
            sheet_name=selected_sheet_name,
            detected_asset_class=detected_asset_class,
            present_columns=frozenset(present_columns),
            rows=list(parsed_by_symbol.values()),
            skipped_no_quant=skipped_no_quant,
            skipped_invalid=skipped_invalid,
            warnings=warnings,
        )


# ---------------------------------------------------------------------------
# Service: Upsert, Fail-Closed Lookup, and Freshness Status
# ---------------------------------------------------------------------------

def _share_class_candidates(symbol: str) -> List[str]:
    """
    Generate ordered lookup candidates for share-class symbol normalization.
    Example: Fidelity 'BRK/B' or Yahoo 'BRK-B' -> ['BRK/B', 'BRK.B', 'BRK-B'].
    """
    candidates: List[str] = []

    def _add(sym: str) -> None:
        s = sym.strip().upper()
        if s and s not in candidates:
            candidates.append(s)

    _add(symbol)
    if "/" in symbol:
        _add(symbol.replace("/", "."))
        _add(symbol.replace("/", "-"))
    if "-" in symbol:
        _add(symbol.replace("-", "."))
        _add(symbol.replace("-", "/"))
    if "." in symbol:
        _add(symbol.replace(".", "-"))
        _add(symbol.replace(".", "/"))
    return candidates


class QuantRatingsService:
    """
    Upsert-only persistence and strict fail-closed retrieval for Seeking Alpha
    Quant Ratings with a configurable freshness window (default 7 days).
    """

    def __init__(
        self,
        session: Session,
        max_age_days: int = QUANT_RATING_MAX_AGE_DAYS,
    ) -> None:
        self.session = session
        self.max_age_days = max_age_days

    def _load_mappings_lookup(self, broker_name: Optional[str]) -> Dict[str, str]:
        """Build raw_symbol -> provider_symbol map prioritizing broker_name then Yahoo Finance."""
        stmt = select(TickerMappings)
        all_mappings = self.session.execute(stmt).scalars().all()

        yahoo_map: Dict[str, str] = {}
        broker_map: Dict[str, str] = {}
        target_broker = (broker_name or "").strip().lower()

        for m in all_mappings:
            raw_key = (m.raw_symbol or "").strip().upper()
            prov_val = (m.provider_symbol or "").strip().upper()
            if not raw_key or not prov_val:
                continue
            b_name = (m.broker_name or "").strip().lower()
            if b_name == "yahoo finance":
                yahoo_map[raw_key] = prov_val
            if target_broker and b_name == target_broker:
                broker_map[raw_key] = prov_val

        merged = dict(yahoo_map)
        merged.update(broker_map)
        return merged

    def upsert_parsed_upload(
        self,
        parsed_upload: ParsedQuantUpload,
        uploaded_at: Optional[datetime.datetime] = None,
        batch_size: int = UPSERT_BATCH_SIZE,
    ) -> Dict[str, object]:
        """
        Atomically bulk-upsert all validated rows in `parsed_upload`.

        - Preserves any existing symbols NOT included in `parsed_upload`.
        - Preserves existing optional columns (`sa_analyst_rating`, `wall_street_rating`,
          `quant_ranking`, `name`, `asset_class`) if those columns were absent from
          the uploaded sheet.
        """
        ts_utc = ensure_utc(uploaded_at or datetime.datetime.now(datetime.timezone.utc))

        if not parsed_upload.rows:
            return {
                "filename": parsed_upload.filename,
                "sheet_name": parsed_upload.sheet_name,
                "asset_class": parsed_upload.asset_class_label,
                "upserted": 0,
                "skipped_no_quant": parsed_upload.skipped_no_quant,
                "skipped_invalid": parsed_upload.skipped_invalid,
                "uploaded_at": ts_utc,
            }

        bind = self.session.get_bind()
        dialect_name = bind.dialect.name if bind is not None else "postgresql"
        insert_fn = sqlite_insert if dialect_name == "sqlite" else pg_insert

        present = parsed_upload.present_columns
        override_map = SecurityGuardrailService(self.session).get_override_map()

        payloads = []
        for r in parsed_upload.rows:
            ov = override_map.get(r.symbol)
            if ov is not None:
                g_res = classify_security(
                    symbol=r.symbol,
                    name=r.name,
                    asset_class=r.asset_class,
                    sector_industry=r.sector_industry,
                    market_cap=r.market_cap,
                    override=ov,
                )
                eff_tier = g_res.risk_tier
                eff_flags = list(g_res.flags) if g_res.flags else None
            else:
                eff_tier = r.risk_tier
                eff_flags = list(r.risk_flags) if r.risk_flags else None

            payloads.append(
                {
                    "symbol": r.symbol,
                    "asset_class": r.asset_class,
                    "name": r.name,
                    "quant_rating": r.quant_rating,
                    "sa_analyst_rating": r.sa_analyst_rating,
                    "wall_street_rating": r.wall_street_rating,
                    "quant_ranking": r.quant_ranking,
                    "uploaded_at": ts_utc,
                    "market_cap": r.market_cap,
                    "sector_industry": r.sector_industry,
                    "sa_target_price": r.sa_target_price,
                    "risk_tier": eff_tier,
                    "risk_flags": eff_flags,
                    "metrics": r.metrics,
                }
            )

        try:
            for start in range(0, len(payloads), batch_size):
                chunk = payloads[start : start + batch_size]
                stmt = insert_fn(TickerQuantRatings).values(chunk)

                update_cols = {
                    "quant_rating": stmt.excluded.quant_rating,
                    "uploaded_at": stmt.excluded.uploaded_at,
                }
                for opt_col in (
                    "sa_analyst_rating",
                    "wall_street_rating",
                    "quant_ranking",
                    "name",
                    "market_cap",
                    "sector_industry",
                    "sa_target_price",
                    "metrics",
                ):
                    if opt_col in present:
                        update_cols[opt_col] = getattr(stmt.excluded, opt_col)
                if "name" in present or "sector_industry" in present or "market_cap" in present:
                    update_cols["risk_tier"] = stmt.excluded.risk_tier
                    update_cols["risk_flags"] = stmt.excluded.risk_flags
                if "asset_class" in present and parsed_upload.detected_asset_class in (
                    ASSET_CLASS_STOCK,
                    ASSET_CLASS_ETF,
                ):
                    update_cols["asset_class"] = stmt.excluded.asset_class

                upsert_stmt = stmt.on_conflict_do_update(
                    index_elements=["symbol"],
                    set_=update_cols,
                )
                self.session.execute(upsert_stmt)

            self.session.commit()
        except Exception:
            self.session.rollback()
            raise

        return {
            "filename": parsed_upload.filename,
            "sheet_name": parsed_upload.sheet_name,
            "asset_class": parsed_upload.asset_class_label,
            "upserted": len(payloads),
            "skipped_no_quant": parsed_upload.skipped_no_quant,
            "skipped_invalid": parsed_upload.skipped_invalid,
            "uploaded_at": ts_utc,
        }

    def get_ratings(
        self,
        symbols: Iterable[str],
        broker_name: Optional[str] = None,
        max_age_days: Optional[int] = None,
        as_of_utc: Optional[datetime.datetime] = None,
    ) -> Dict[str, QuantRatingResult]:
        """
        Batch-fetch Quant Ratings for `symbols` with strict fail-closed freshness.
        Returns a dict keyed by uppercased requested symbol.
        """
        effective_max_days = self.max_age_days if max_age_days is None else max_age_days
        now_utc = ensure_utc(as_of_utc or datetime.datetime.now(datetime.timezone.utc))
        cutoff_delta = datetime.timedelta(days=effective_max_days)

        requested = list(
            dict.fromkeys(
                s.strip().upper() for s in symbols if s and str(s).strip()
            )
        )
        if not requested:
            return {}

        mappings = self._load_mappings_lookup(broker_name)

        # Build prioritized lookup candidates per requested symbol
        candidates_by_req: Dict[str, List[str]] = {}
        all_candidates: Set[str] = set()

        for req in requested:
            cands: List[str] = []
            for base in (req, mappings.get(req)):
                if not base:
                    continue
                for variant in _share_class_candidates(base):
                    if variant not in cands:
                        cands.append(variant)
            candidates_by_req[req] = cands
            all_candidates.update(cands)

        rows_by_symbol: Dict[str, TickerQuantRatings] = {}
        if all_candidates:
            stmt = select(TickerQuantRatings).where(
                TickerQuantRatings.symbol.in_(all_candidates)
            )
            for row in self.session.execute(stmt).scalars().all():
                rows_by_symbol[row.symbol.upper()] = row

        results: Dict[str, QuantRatingResult] = {}
        for req in requested:
            matched_row: Optional[TickerQuantRatings] = None
            for cand in candidates_by_req[req]:
                if cand in rows_by_symbol:
                    matched_row = rows_by_symbol[cand]
                    break

            if matched_row is None:
                results[req] = QuantRatingResult(
                    raw_symbol=req,
                    matched_symbol=None,
                    asset_class=None,
                    name=None,
                    quant_rating=None,
                    sa_analyst_rating=None,
                    wall_street_rating=None,
                    quant_ranking=None,
                    uploaded_at=None,
                    is_stale=False,
                    is_available=False,
                    max_age_days=effective_max_days,
                    error="No Quant rating on file",
                )
                continue

            row_ts_utc = ensure_utc(matched_row.uploaded_at)
            age = now_utc - row_ts_utc
            stored_flags = tuple(matched_row.risk_flags) if matched_row.risk_flags else ()

            if age > cutoff_delta:
                # Fail closed: NEVER expose numeric ratings past freshness cutoff
                # Structural risk guardrails remain visible for safety even when ratings expire
                results[req] = QuantRatingResult(
                    raw_symbol=req,
                    matched_symbol=matched_row.symbol,
                    asset_class=matched_row.asset_class,
                    name=matched_row.name,
                    quant_rating=None,
                    sa_analyst_rating=None,
                    wall_street_rating=None,
                    quant_ranking=None,
                    uploaded_at=row_ts_utc,
                    is_stale=True,
                    is_available=False,
                    max_age_days=effective_max_days,
                    error=f"Quant rating expired (> {effective_max_days} days old)",
                    market_cap=matched_row.market_cap,
                    sector_industry=matched_row.sector_industry,
                    sa_target_price=None,
                    risk_tier=matched_row.risk_tier,
                    risk_flags=stored_flags,
                    metrics=None,
                )
            else:
                results[req] = QuantRatingResult(
                    raw_symbol=req,
                    matched_symbol=matched_row.symbol,
                    asset_class=matched_row.asset_class,
                    name=matched_row.name,
                    quant_rating=matched_row.quant_rating,
                    sa_analyst_rating=matched_row.sa_analyst_rating,
                    wall_street_rating=matched_row.wall_street_rating,
                    quant_ranking=matched_row.quant_ranking,
                    uploaded_at=row_ts_utc,
                    is_stale=False,
                    is_available=True,
                    max_age_days=effective_max_days,
                    error=None,
                    market_cap=matched_row.market_cap,
                    sector_industry=matched_row.sector_industry,
                    sa_target_price=matched_row.sa_target_price,
                    risk_tier=matched_row.risk_tier,
                    risk_flags=stored_flags,
                    metrics=matched_row.metrics if isinstance(matched_row.metrics, dict) else None,
                )

        return results

    def get_rating(
        self,
        symbol: str,
        broker_name: Optional[str] = None,
        max_age_days: Optional[int] = None,
        as_of_utc: Optional[datetime.datetime] = None,
    ) -> QuantRatingResult:
        """Fetch a single symbol's fail-closed QuantRatingResult."""
        cleaned = (symbol or "").strip().upper()
        if not cleaned:
            effective_max_days = self.max_age_days if max_age_days is None else max_age_days
            return QuantRatingResult(
                raw_symbol="",
                matched_symbol=None,
                asset_class=None,
                name=None,
                quant_rating=None,
                sa_analyst_rating=None,
                wall_street_rating=None,
                quant_ranking=None,
                uploaded_at=None,
                is_stale=False,
                is_available=False,
                max_age_days=effective_max_days,
                error="Empty symbol",
            )
        return self.get_ratings(
            [cleaned],
            broker_name=broker_name,
            max_age_days=max_age_days,
            as_of_utc=as_of_utc,
        )[cleaned]

    def get_ratings_status(
        self,
        max_age_days: Optional[int] = None,
        as_of_utc: Optional[datetime.datetime] = None,
    ) -> QuantRatingsStatus:
        """Summarize stored Quant Ratings counts and freshness by asset class."""
        effective_max_days = self.max_age_days if max_age_days is None else max_age_days
        now_utc = ensure_utc(as_of_utc or datetime.datetime.now(datetime.timezone.utc))
        cutoff_delta = datetime.timedelta(days=effective_max_days)

        stmt = select(TickerQuantRatings.asset_class, TickerQuantRatings.uploaded_at)
        records = self.session.execute(stmt).fetchall()

        total_count = 0
        fresh_count = 0
        latest_all: Optional[datetime.datetime] = None

        stock_total = 0
        stock_fresh = 0
        stock_latest: Optional[datetime.datetime] = None

        etf_total = 0
        etf_fresh = 0
        etf_latest: Optional[datetime.datetime] = None

        other_total = 0
        other_fresh = 0
        other_latest: Optional[datetime.datetime] = None

        for asset_class, uploaded_at in records:
            total_count += 1
            ts_utc = ensure_utc(uploaded_at) if uploaded_at is not None else None
            is_fresh = ts_utc is not None and (now_utc - ts_utc) <= cutoff_delta

            if is_fresh:
                fresh_count += 1
            if ts_utc is not None and (latest_all is None or ts_utc > latest_all):
                latest_all = ts_utc

            if asset_class == ASSET_CLASS_STOCK:
                stock_total += 1
                if is_fresh:
                    stock_fresh += 1
                if ts_utc is not None and (stock_latest is None or ts_utc > stock_latest):
                    stock_latest = ts_utc
            elif asset_class == ASSET_CLASS_ETF:
                etf_total += 1
                if is_fresh:
                    etf_fresh += 1
                if ts_utc is not None and (etf_latest is None or ts_utc > etf_latest):
                    etf_latest = ts_utc
            else:
                other_total += 1
                if is_fresh:
                    other_fresh += 1
                if ts_utc is not None and (other_latest is None or ts_utc > other_latest):
                    other_latest = ts_utc

        return QuantRatingsStatus(
            max_age_days=effective_max_days,
            total_count=total_count,
            fresh_count=fresh_count,
            stale_count=total_count - fresh_count,
            latest_uploaded_at=latest_all,
            stock_total=stock_total,
            stock_fresh=stock_fresh,
            stock_latest_uploaded_at=stock_latest,
            etf_total=etf_total,
            etf_fresh=etf_fresh,
            etf_latest_uploaded_at=etf_latest,
            other_total=other_total,
            other_fresh=other_fresh,
            other_latest_uploaded_at=other_latest,
        )
