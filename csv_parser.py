"""
Fidelity Trader Plus 'All Accounts' CSV Parser.

Handles Fidelity Trader Plus export quirks:
- Multiline quoted A1 cell containing the export timestamp (Eastern Time -> UTC).
- Dynamic header discovery independent of column order, with strict validation
  of required columns (Account, Symbol, Quantity, Basis) and silent ignoring of
  extra/unused columns.
- Quoted comma-formatted numbers (e.g., "1,000.00"), negative short quantities,
  '--' placeholders, and long security descriptions.
- Clean termination at the 'Disclosure' footer block.
- Automatic classification into EQUITY, CASH, and OPTION asset types.
"""
import csv
from dataclasses import dataclass, field
from datetime import datetime, timezone
import io
import re
from typing import Any, Dict, List, Optional
from zoneinfo import ZoneInfo

EASTERN_TZ = ZoneInfo("America/New_York")

ASSET_EQUITY = "EQUITY"
ASSET_CASH = "CASH"
ASSET_OPTION = "OPTION"

# Matches Fidelity compact or standard padded OCC option symbols, e.g. TQQQ270115C50, F270115C13, AAPL270115C00150000
_OCC_OPTION_RE = re.compile(r"^-?[A-Z]{1,6}\d{6}[CP]\d+(?:\.\d+)?$", re.IGNORECASE)
_CASH_SYMBOL_RE = re.compile(r"^CASH\s*\(.*\)$", re.IGNORECASE)
_KNOWN_CASH_SYMBOLS = {"SPAXX", "FCASH", "FDRXX", "FZFXX", "CORE"}

# Matches: "as of 12/10/2026 at 11:02:48 PM" inside multiline A1 cell
_EXPORT_TS_RE = re.compile(
    r"as\s+of\s+(\d{1,2}/\d{1,2}/\d{4})\s+at\s+(\d{1,2}:\d{2}:\d{2}\s+[AP]M)",
    re.IGNORECASE,
)

_NULL_TOKENS = {"", "--", "n/a", "na", "none", "null"}


@dataclass
class ParsedPortfolioUpload:
    """Structured result of parsing a Fidelity Trader Plus CSV export."""

    accounts: Dict[str, List[Dict[str, Any]]]
    exported_at: Optional[datetime] = None  # Timezone-aware UTC
    warnings: List[str] = field(default_factory=list)

    @property
    def account_names(self) -> List[str]:
        return list(self.accounts.keys())

    @property
    def total_positions(self) -> int:
        return sum(len(items) for items in self.accounts.values())

    @property
    def counts_by_asset_type(self) -> Dict[str, int]:
        counts = {ASSET_EQUITY: 0, ASSET_CASH: 0, ASSET_OPTION: 0}
        for items in self.accounts.values():
            for item in items:
                at = item.get("asset_type", ASSET_EQUITY)
                counts[at] = counts.get(at, 0) + 1
        return counts


class FidelityPortfolioParser:
    """
    Parses Fidelity Trader Plus 'All Accounts' CSV exports.
    Treats the CSV as the authoritative source for portfolio holdings & cost basis.
    """

    REQUIRED_COLUMNS = {
        "account": ("account",),
        "symbol": ("symbol",),
        "quantity": ("quantity",),
        "basis": ("basis", "cost basis total"),
    }

    OPTIONAL_COLUMNS = {
        "avg_cost": ("$ avg cost", "avg cost", "average cost basis"),
        "description": ("description",),
        "last_price": ("last", "last price"),
        "value": ("value", "current value"),
        "earnings_date": ("earnings date",),
        "div_ex_date": ("div ex-date", "ex-div date"),
    }

    @classmethod
    def parse_csv(cls, file_contents: str) -> ParsedPortfolioUpload:
        """
        Parse raw Fidelity Trader Plus CSV text into a `ParsedPortfolioUpload`.

        Raises:
            ValueError: If no valid header row is found or any required column
                        (Account, Symbol, Quantity, Basis) is missing.
        """
        if not file_contents or not file_contents.strip():
            raise ValueError("Uploaded CSV file is empty.")

        cleaned_text = file_contents.lstrip("\ufeff")
        rows = list(csv.reader(io.StringIO(cleaned_text)))

        exported_at: Optional[datetime] = None
        header_idx: Optional[int] = None
        col_indices: Dict[str, int] = {}

        # 1. Scan top rows for A1 export timestamp and dynamic header row
        for idx, row in enumerate(rows):
            if exported_at is None:
                for cell in row:
                    ts = cls._extract_export_timestamp(cell)
                    if ts is not None:
                        exported_at = ts
                        break

            normalized_cells = [c.strip().lower() for c in row]
            matched_required = cls._match_columns(normalized_cells, cls.REQUIRED_COLUMNS)

            # Treat a row as the header row once it contains at least 2 required column names
            if len(matched_required) >= 2:
                missing_keys = [
                    key for key in cls.REQUIRED_COLUMNS if key not in matched_required
                ]
                if missing_keys:
                    pretty_missing = ", ".join(k.title() for k in missing_keys)
                    raise ValueError(
                        f"CSV header is missing required column(s): {pretty_missing}. "
                        "Required columns are: Account, Symbol, Quantity, Basis."
                    )
                header_idx = idx
                col_indices = dict(matched_required)
                col_indices.update(cls._match_columns(normalized_cells, cls.OPTIONAL_COLUMNS))
                break

        if header_idx is None:
            raise ValueError(
                "Could not locate a valid Fidelity Trader Plus header row. "
                "Expected required columns: Account, Symbol, Quantity, Basis."
            )

        # 2. Parse position rows until Disclosure footer
        grouped_accounts: Dict[str, List[Dict[str, Any]]] = {}
        warnings: List[str] = []

        for row_num, row in enumerate(rows[header_idx + 1 :], start=header_idx + 2):
            if not row or all(not cell.strip() for cell in row):
                continue

            first_cell_lower = row[0].strip().lower()
            if (
                first_cell_lower.startswith("disclosure")
                or first_cell_lower.startswith("brokerage services are provided")
                or first_cell_lower.startswith("the data and information in this spreadsheet")
            ):
                break

            account_id = cls._get_cell(row, col_indices.get("account"))
            raw_symbol = cls._get_cell(row, col_indices.get("symbol"))

            if not account_id or not raw_symbol:
                warnings.append(f"Skipped row {row_num}: missing Account or Symbol.")
                continue

            if account_id.lower() in {"account total", "total", "pending activity"} or raw_symbol.lower() in {
                "account total",
                "pending activity",
            }:
                warnings.append(f"Skipped summary row {row_num} ({raw_symbol}).")
                continue

            quantity = cls._parse_optional_float(cls._get_cell(row, col_indices.get("quantity")))
            if quantity is None:
                warnings.append(f"Skipped row {row_num} ({raw_symbol}): invalid or missing Quantity.")
                continue

            description = cls._get_cell(row, col_indices.get("description"))
            if description and len(description) > 255:
                description = description[:255]

            asset_type = cls.classify_asset_type(raw_symbol, description)
            normalized_symbol = cls._normalize_symbol(raw_symbol, asset_type)

            basis = cls._parse_optional_float(cls._get_cell(row, col_indices.get("basis")))
            avg_cost = cls._parse_optional_float(cls._get_cell(row, col_indices.get("avg_cost")))
            last_price = cls._parse_optional_float(cls._get_cell(row, col_indices.get("last_price")))
            value = cls._parse_optional_float(cls._get_cell(row, col_indices.get("value")))
            earnings_date = cls._clean_optional_text(cls._get_cell(row, col_indices.get("earnings_date")))
            div_ex_date = cls._clean_optional_text(cls._get_cell(row, col_indices.get("div_ex_date")))

            # Derive Avg Cost if column was omitted/blank and Basis & Quantity are available
            if avg_cost is None and basis is not None and quantity != 0 and asset_type != ASSET_CASH:
                multiplier = 100.0 if asset_type == ASSET_OPTION else 1.0
                avg_cost = abs(basis / (quantity * multiplier))

            holding = {
                "symbol": normalized_symbol,
                "asset_type": asset_type,
                "description": description or None,
                "quantity": quantity,
                "last_price": last_price,
                "avg_cost": avg_cost,
                "basis": basis,
                "value": value,
                "earnings_date": earnings_date,
                "div_ex_date": div_ex_date,
            }

            grouped_accounts.setdefault(account_id, []).append(holding)

        return ParsedPortfolioUpload(
            accounts=grouped_accounts,
            exported_at=exported_at,
            warnings=warnings,
        )

    @staticmethod
    def classify_asset_type(symbol: str, description: Optional[str] = None) -> str:
        """Classify a Fidelity position row as CASH, OPTION, or EQUITY."""
        sym = (symbol or "").strip()
        sym_upper = sym.upper()
        desc_upper = (description or "").upper()

        if (
            _CASH_SYMBOL_RE.match(sym)
            or sym_upper.endswith("**")
            or sym_upper in _KNOWN_CASH_SYMBOLS
            or "MONEY MARKET" in desc_upper
        ):
            return ASSET_CASH

        if _OCC_OPTION_RE.match(sym):
            return ASSET_OPTION

        return ASSET_EQUITY

    @staticmethod
    def _normalize_symbol(symbol: str, asset_type: str) -> str:
        clean = symbol.strip()
        if asset_type == ASSET_CASH:
            return clean[:30]
        if asset_type == ASSET_OPTION and clean.startswith("-"):
            clean = clean[1:]
        return clean.upper()[:30]

    @staticmethod
    def _match_columns(
        normalized_cells: List[str],
        column_aliases: Dict[str, tuple],
    ) -> Dict[str, int]:
        matched: Dict[str, int] = {}
        for canonical_key, aliases in column_aliases.items():
            for idx, cell in enumerate(normalized_cells):
                if cell in aliases:
                    matched[canonical_key] = idx
                    break
        return matched

    @staticmethod
    def _extract_export_timestamp(cell_text: str) -> Optional[datetime]:
        if not cell_text:
            return None
        match = _EXPORT_TS_RE.search(cell_text)
        if not match:
            return None
        date_part, time_part = match.group(1), match.group(2).upper()
        try:
            naive_dt = datetime.strptime(f"{date_part} {time_part}", "%m/%d/%Y %I:%M:%S %p")
            return naive_dt.replace(tzinfo=EASTERN_TZ).astimezone(timezone.utc)
        except ValueError:
            return None

    @staticmethod
    def _get_cell(row: List[str], idx: Optional[int]) -> str:
        if idx is None or idx >= len(row):
            return ""
        return row[idx].strip()

    @staticmethod
    def _clean_optional_text(value: str) -> Optional[str]:
        if not value or value.strip().lower() in _NULL_TOKENS:
            return None
        return value.strip()

    @staticmethod
    def _parse_optional_float(value: str) -> Optional[float]:
        """Safely strip $, commas, and whitespace; return None for blank/'--' values."""
        if not value or value.strip().lower() in _NULL_TOKENS:
            return None
        clean_val = value.replace("$", "").replace(",", "").strip()
        try:
            return float(clean_val)
        except ValueError:
            return None
