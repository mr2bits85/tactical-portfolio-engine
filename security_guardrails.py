"""
3-Tier Tax-Trap & Security Warning Classifier (Bundle B).

Deterministic, zero-API-call guardrail engine run automatically on every Seeking Alpha
.xlsx upload, cross-checked against cached yfinance business summaries on lookup,
and overrideable by Admins via `security_flag_overrides`.

Tiers:
- Tier 1 (Severe Tax Traps — Excluded from Discovery by default + Red Warning Banner):
    MLP_K1, COMMODITY_K1_ETF, FOREIGN_UCITS_PFIC
- Tier 2 (Structural / Fee / Liquidity Traps — Excluded by default via toggle + Amber Warning):
    OPTION_INCOME_ROC, FOREIGN_OTC_FEE, MICRO_CAP_PENNY
- Tier 3 (Badged Categories — Included in searches by default + Clear Badge / Tax-Location Note):
    LEVERAGED_ETF, REIT, BDC, ROYALTY_TRUST, FOREIGN_ADR, CCORP_MLP_ETF
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import re
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from models import SecurityFlagOverrides

# ---------------------------------------------------------------------------
# Flag Codes & Metadata
# ---------------------------------------------------------------------------

FLAG_MLP_K1 = "MLP_K1"
FLAG_COMMODITY_K1_ETF = "COMMODITY_K1_ETF"
FLAG_FOREIGN_UCITS_PFIC = "FOREIGN_UCITS_PFIC"

FLAG_OPTION_INCOME_ROC = "OPTION_INCOME_ROC"
FLAG_FOREIGN_OTC_FEE = "FOREIGN_OTC_FEE"
FLAG_MICRO_CAP_PENNY = "MICRO_CAP_PENNY"

FLAG_LEVERAGED_ETF = "LEVERAGED_ETF"
FLAG_REIT = "REIT"
FLAG_BDC = "BDC"
FLAG_ROYALTY_TRUST = "ROYALTY_TRUST"
FLAG_FOREIGN_ADR = "FOREIGN_ADR"
FLAG_CCORP_MLP_ETF = "CCORP_MLP_ETF"

MICRO_CAP_STOCK_USD: float = 500_000_000.0   # $500M
MICRO_CAP_ETF_AUM_USD: float = 50_000_000.0  # $50M

FLAG_METADATA: Dict[str, Dict[str, object]] = {
    FLAG_MLP_K1: {
        "tier": 1,
        "badge": "🚨 MLP (Schedule K-1)",
        "short_label": "MLP / K-1",
        "title": "Master Limited Partnership (Schedule K-1 & IRA UBTI Tax Trap)",
        "detail": (
            "Issues a late Schedule K-1 instead of a 1099-DIV (multi-state filing complexity) "
            "and can trigger IRS UBTI tax penalties inside Roth/Traditional IRAs if UBTI exceeds $1,000."
        ),
    },
    FLAG_COMMODITY_K1_ETF: {
        "tier": 1,
        "badge": "🚨 Commodity LP (K-1)",
        "short_label": "Commodity K-1",
        "title": "Commodity / Futures Partnership ETF (Schedule K-1 Tax Trap)",
        "detail": (
            "Structured as a Limited Partnership issuing a Schedule K-1 with 60/40 mark-to-market "
            "tax reporting each year. Consider a 'No K-1' ETF alternative (e.g., OILK, BCI, SDCI) instead."
        ),
    },
    FLAG_FOREIGN_UCITS_PFIC: {
        "tier": 1,
        "badge": "🚨 Foreign UCITS (PFIC)",
        "short_label": "UCITS PFIC",
        "title": "Foreign-Domiciled UCITS ETF (IRS PFIC Form 8621 + $50 Foreign Fee)",
        "detail": (
            "Holding a non-US ETF in a US taxable account triggers punitive IRS PFIC (Form 8621) "
            "tax reporting, and OTC 'F'-suffix trades often carry Fidelity's $50 foreign settlement fee."
        ),
    },
    FLAG_OPTION_INCOME_ROC: {
        "tier": 2,
        "badge": "⚠️ Option-Income / ROC ETF",
        "short_label": "Option-Income",
        "title": "Synthetic Option-Income / Covered-Call Yield ETF (NAV Erosion & ROC)",
        "detail": (
            "High headline distributions frequently include Return of Capital (ROC) requiring cost-basis "
            "adjustments, with capped upside and structural NAV erosion during volatile drawdowns."
        ),
    },
    FLAG_FOREIGN_OTC_FEE: {
        "tier": 2,
        "badge": "⚠️ Foreign OTC ($50 Fee)",
        "short_label": "Foreign OTC",
        "title": "Foreign Ordinary OTC Share (Fidelity $50 Settlement Fee Risk)",
        "detail": (
            "5-letter 'F'-ending OTC tickers represent foreign ordinary shares that often incur a "
            "$50 foreign settlement fee per trade at Fidelity, thin liquidity, and potential PFIC exposure."
        ),
    },
    FLAG_MICRO_CAP_PENNY: {
        "tier": 2,
        "badge": "⚠️ Micro-Cap / Illiquid",
        "short_label": "Micro-Cap",
        "title": "Micro-Cap / Low-Liquidity Security (< $500M Stock Cap or < $50M ETF AUM)",
        "detail": (
            "Elevated volatility, wide bid-ask spreads, dilution/delisting risk, and thin or stale "
            "Wall Street analyst coverage."
        ),
    },
    FLAG_LEVERAGED_ETF: {
        "tier": 3,
        "badge": "⚡ Leveraged / Inverse ETF",
        "short_label": "Leveraged ETF",
        "title": "Leveraged / Inverse Daily Reset ETF (Volatility Decay)",
        "detail": (
            "Designed for tactical / trend-gated exposure rather than passive buy-and-hold due to "
            "daily compounding drag in choppy sideways markets."
        ),
    },
    FLAG_REIT: {
        "tier": 3,
        "badge": "🏢 REIT (Ordinary Div)",
        "short_label": "REIT",
        "title": "Real Estate Investment Trust (Tax-Location Awareness)",
        "detail": (
            "REIT dividends are mostly non-qualified ordinary income — generally more tax-efficient "
            "inside a Roth or Traditional IRA than a Taxable brokerage account."
        ),
    },
    FLAG_BDC: {
        "tier": 3,
        "badge": "🏦 BDC (Ordinary Div)",
        "short_label": "BDC",
        "title": "Business Development Company (Tax-Location Awareness)",
        "detail": (
            "High-payout BDC distributions are generally taxed as ordinary income — better suited "
            "for tax-advantaged accounts (Roth/IRA) than Taxable accounts."
        ),
    },
    FLAG_ROYALTY_TRUST: {
        "tier": 3,
        "badge": "⛽ Royalty Trust (WHFIT)",
        "short_label": "Royalty Trust",
        "title": "Royalty / Grantor Trust (WHFIT Tax Booklets & Depleting Asset)",
        "detail": (
            "Issues late WHFIT tax booklets rather than simple qualified dividends, and underlying "
            "commodity reserves deplete over time."
        ),
    },
    FLAG_FOREIGN_ADR: {
        "tier": 3,
        "badge": "🌐 Foreign ADR",
        "short_label": "Foreign ADR",
        "title": "Foreign American Depositary Receipt (Withholding Tax & ADR Fee)",
        "detail": (
            "Foreign dividends may have foreign tax withheld (recoverable via Form 1116 in Taxable "
            "accounts, not in IRAs) plus a small annual ADR pass-through fee (~$0.01–$0.05/share)."
        ),
    },
    FLAG_CCORP_MLP_ETF: {
        "tier": 3,
        "badge": "🧾 MLP ETF (1099 / No K-1)",
        "short_label": "MLP ETF (1099)",
        "title": "MLP-Focused ETF (Issues 1099-DIV — No K-1)",
        "detail": (
            "Avoids Schedule K-1 by issuing a standard 1099-DIV, though C-Corp MLP ETFs carry "
            "fund-level tax drag and Return-of-Capital (ROC) cost-basis adjustments."
        ),
    },
}

# ---------------------------------------------------------------------------
# Curated Lists & Regex Patterns
# ---------------------------------------------------------------------------

_KNOWN_MLP_TICKERS = frozenset({
    "ET", "EPD", "MPLX", "PAA", "WES", "SUN", "CAPL", "USAC", "DKL", "CQP",
    "GEL", "NGL", "BIP", "BEP", "IEP", "AB", "LAZ", "MNR", "TXO", "XIFR",
    "GHI", "ARLP", "NRP", "SPH", "NMM", "KNOP", "DLNG", "SMLP", "GLP", "MMLP",
    "ENLC", "NS", "HEP", "CEQP", "MMP", "SHLX", "DCP", "OAS", "BSM", "VNOM",
})

_KNOWN_K1_COMMODITY_ETFS = frozenset({
    "USO", "BNO", "UGA", "USL", "UNG", "UNL", "DBC", "DBE", "DBO", "DBA",
    "DBB", "DBP", "UUP", "UDN", "GSG", "USCI", "SOYB", "CORN", "WEAT", "CANE",
    "BDRY", "BWET", "UCO", "SCO", "BOIL", "KOLD", "AGQ", "ZSL", "UGL", "GLL",
    "YCS", "EUO", "ULE", "YCL", "UVXY", "SVXY", "VIXY", "VIXM", "SVIX", "UVIX",
})

_KNOWN_CCORP_MLP_ETFS = frozenset({
    "AMLP", "MLPA", "AMZA", "MLPX", "ENFR", "EMLP", "TPYP", "USAI",
})

_KNOWN_LEVERAGED_ETFS = frozenset({
    "TQQQ", "SQQQ", "QLD", "QID", "SSO", "SDS", "UPRO", "SPXU", "SPXL", "SPXS",
    "SOXL", "SOXS", "TNA", "TZA", "LABU", "LABD", "TECL", "TECS", "DFEN", "FNGU",
    "FNGD", "BULZ", "BERZ", "NVDL", "NVDU", "NVDX", "NVD", "NVDS", "TSLL", "TSLQ",
    "CONL", "MSTU", "MSTX", "MSTZ", "PLTU", "PTIR", "METU", "FBL", "SBIT", "BITU",
    "BITI", "MUU", "CRWL", "AAPU", "AMZU", "GGLL", "MSFU", "YINN", "YANG", "TMF",
    "TMV", "TBT", "FAS", "FAZ", "ERX", "ERY", "NUGT", "DUST", "JNUG", "JDST",
    "USD", "ROM", "UYG", "DRN", "CURE", "DPST", "GUSH", "DRIP",
})

_KNOWN_BDC_TICKERS = frozenset({
    "ARCC", "MAIN", "OBDC", "FSK", "BXSL", "HTGC", "GBDC", "PSEC", "TPVG",
    "SAR", "OXSQ", "CION", "SCM", "TRIN", "CSWC", "FDUS", "GLAD", "GAIN",
    "NMFC", "OCSL", "TCPC", "BCSF", "MFIC", "SLRC", "GSBD", "TSLX", "MSDL",
    "NCDL", "PFLT", "PNNT", "BBDC", "CCAP", "WHF", "RWAY", "HRZN", "KBDC",
})

_KNOWN_ROYALTY_TRUSTS = frozenset({
    "SJT", "PBT", "MVO", "CRT", "BPT", "MSB", "SBR", "PRT", "PVL", "MTR",
    "VOC", "NDRO", "PER", "ROYT", "WHR",
})

_NO_K1_RE = re.compile(r"\b(NO[\s\-]*K[\-\s]*1|K[\-\s]*1\s*FREE)\b", re.IGNORECASE)
_MLP_NAME_RE = re.compile(
    r"(\bL\.?\s*P\.?\b(?!\s*ETF)|\bLIMITED\s+PARTNERSHIP\b|\bPARTNERS,?\s+L\.?P\.?\b|\bCOMMON\s+UNITS\b|\bMASTER\s+LIMITED\b)",
    re.IGNORECASE,
)
_K1_ETF_NAME_RE = re.compile(
    r"(\bLP\s+ETF\b|\bINVESCO\s+DB\b|\bUNITED\s+STATES\s+(OIL|BRENT|NATURAL\s+GAS|GASOLINE|12\s+MONTH)\b|\bTEUCRIUM\b|\bCOMMODITY\s+INDEX\s+TRACKING\s+FUND\b)",
    re.IGNORECASE,
)
_OPTION_INCOME_NAME_RE = re.compile(
    r"(\bYIELDMAX\b|\bWEEKLYPAY\b|\bOPTION\s+INCOME\b|\bCOVERED\s+CALL\b|\bBUYWRITE\b|\b0DTE\b|\bHIGH\s+INCOME\s+ETF\b|\bINCOME\s+STRATEGY\s+ETF\b)",
    re.IGNORECASE,
)
_LEVERAGED_NAME_RE = re.compile(
    r"(\b2X\b|\b3X\b|\b1\.5X\b|\b1\.75X\b|\bULTRA\b|\bULTRASHORT\b|\bINVERSE\b|\bDAILY\s+TARGET\b|\bBEAR\s+[123]X\b|\bBULL\s+[23]X\b|\bSHORT\s+DAILY\b)",
    re.IGNORECASE,
)
_FIVE_LETTER_F_RE = re.compile(r"^[A-Z]{4}F$")
_FIVE_LETTER_Y_RE = re.compile(r"^[A-Z]{4}Y$")


@dataclass(frozen=True)
class SecurityGuardrailResult:
    """Structured 3-tier guardrail assessment for a single ticker."""

    symbol: str
    risk_tier: Optional[int]          # 1, 2, 3, or None (clean)
    flags: Tuple[str, ...] = ()
    override_applied: bool = False
    override_note: Optional[str] = None

    @property
    def is_flagged(self) -> bool:
        return self.risk_tier is not None and len(self.flags) > 0

    @property
    def badges(self) -> List[str]:
        return [
            str(FLAG_METADATA[f]["badge"])
            for f in self.flags
            if f in FLAG_METADATA
        ]

    @property
    def short_labels(self) -> List[str]:
        return [
            str(FLAG_METADATA[f]["short_label"])
            for f in self.flags
            if f in FLAG_METADATA
        ]

    def flag_details(self) -> List[Dict[str, object]]:
        return [
            {"code": f, **FLAG_METADATA[f]}
            for f in self.flags
            if f in FLAG_METADATA
        ]


def extract_summary_risk_flags(business_summary: Optional[str]) -> List[str]:
    """Scan a yfinance `longBusinessSummary` for structural tax-trap signals."""
    if not business_summary:
        return []
    low = business_summary.lower()
    detected: List[str] = []
    if (
        ("master limited partnership" in low or "publicly traded partnership" in low)
        and "converted to a corporation" not in low
        and "converted from a master limited partnership" not in low
    ):
        detected.append(FLAG_MLP_K1)
    if "business development company" in low:
        detected.append(FLAG_BDC)
    if "royalty trust" in low:
        detected.append(FLAG_ROYALTY_TRUST)
    if "real estate investment trust" in low:
        detected.append(FLAG_REIT)
    return detected


def classify_security(
    symbol: str,
    name: Optional[str] = None,
    asset_class: Optional[str] = None,
    sector_industry: Optional[str] = None,
    market_cap: Optional[float] = None,
    business_summary: Optional[str] = None,
    summary_flags: Optional[Iterable[str]] = None,
    override: Optional[Tuple[int, Optional[str], Optional[str]]] = None,
) -> SecurityGuardrailResult:
    """
    Classify a security into Tier 1 / Tier 2 / Tier 3 guardrails (or clean `None`).

    Args:
        override: Optional `(override_tier, flag_code, note)` from `security_flag_overrides`.
                  `override_tier == 0` forces Exempt/Safe (`risk_tier=None, flags=()`).
    """
    sym = (symbol or "").strip().upper()
    if not sym:
        return SecurityGuardrailResult(symbol="", risk_tier=None, flags=())

    # 0. Admin override always wins
    if override is not None:
        ov_tier, ov_code, ov_note = override
        if ov_tier == 0:
            return SecurityGuardrailResult(
                symbol=sym,
                risk_tier=None,
                flags=(),
                override_applied=True,
                override_note=ov_note or "Admin Exempt / Safe",
            )
        if ov_tier in (1, 2, 3):
            default_code = {
                1: FLAG_MLP_K1,
                2: FLAG_FOREIGN_OTC_FEE,
                3: FLAG_LEVERAGED_ETF,
            }[ov_tier]
            code = ov_code if (ov_code in FLAG_METADATA) else default_code
            return SecurityGuardrailResult(
                symbol=sym,
                risk_tier=ov_tier,
                flags=(code,),
                override_applied=True,
                override_note=ov_note,
            )

    clean_name = (name or "").strip()
    upper_name = clean_name.upper()
    clean_ac = (asset_class or "").strip().upper() or None
    upper_ind = (sector_industry or "").strip().upper()
    is_etf = (clean_ac == "ETF") or (" ETF" in upper_name) or upper_name.endswith("ETF")
    is_no_k1 = bool(_NO_K1_RE.search(clean_name))

    flags: List[str] = []

    def _add(code: str) -> None:
        if code not in flags:
            flags.append(code)

    # ---- TIER 1: Severe Tax Traps ----
    # 1a. C-Corp MLP ETFs (exempt from Tier 1 MLP_K1; tagged Tier 3 instead!)
    if sym in _KNOWN_CCORP_MLP_ETFS:
        _add(FLAG_CCORP_MLP_ETF)
    else:
        # 1b. Direct MLPs (K-1 + IRA UBTI)
        if sym in _KNOWN_MLP_TICKERS:
            _add(FLAG_MLP_K1)
        elif not is_etf and not is_no_k1 and clean_name and _MLP_NAME_RE.search(clean_name):
            _add(FLAG_MLP_K1)

    # 1c. K-1 Commodity / Futures Partnership ETFs (strictly exempting No K-1 funds!)
    if not is_no_k1:
        if sym in _KNOWN_K1_COMMODITY_ETFS:
            _add(FLAG_COMMODITY_K1_ETF)
        elif is_etf and clean_name and _K1_ETF_NAME_RE.search(clean_name):
            _add(FLAG_COMMODITY_K1_ETF)

    # 1d. Foreign-Domiciled UCITS ETFs (IRS PFIC Form 8621 + $50 Fee)
    if "UCITS" in upper_name or (is_etf and _FIVE_LETTER_F_RE.match(sym)):
        _add(FLAG_FOREIGN_UCITS_PFIC)

    # ---- TIER 2: Structural / Fee / Liquidity Traps ----
    # 2a. Synthetic Option-Income / Covered-Call ROC ETFs
    if is_etf and (
        _OPTION_INCOME_NAME_RE.search(clean_name)
        or ("RELATIVE VALUE" in upper_ind and ("INCOME" in upper_name or "YIELD" in upper_name or "OPTION" in upper_name))
    ):
        _add(FLAG_OPTION_INCOME_ROC)

    # 2b. Foreign OTC Ordinary Shares ($50 Fidelity fee) — non-ETF 5-letter F tickers
    if not is_etf and _FIVE_LETTER_F_RE.match(sym) and FLAG_FOREIGN_UCITS_PFIC not in flags:
        _add(FLAG_FOREIGN_OTC_FEE)

    # 2c. Micro-Cap / Low-AUM Liquidity Trap
    if market_cap is not None and market_cap > 0:
        if is_etf and market_cap < MICRO_CAP_ETF_AUM_USD:
            _add(FLAG_MICRO_CAP_PENNY)
        elif not is_etf and market_cap < MICRO_CAP_STOCK_USD:
            _add(FLAG_MICRO_CAP_PENNY)

    # ---- TIER 3: Badged Categories (Included in searches by default) ----
    # 3a. Leveraged / Inverse ETFs (Tier 3 per user preference!)
    if (
        sym in _KNOWN_LEVERAGED_ETFS
        or "LEVERAGED" in upper_ind
        or "DEDICATED SHORT" in upper_ind
        or (is_etf and clean_name and _LEVERAGED_NAME_RE.search(clean_name))
    ):
        _add(FLAG_LEVERAGED_ETF)

    # 3b. REITs
    if "REIT" in upper_ind or (not is_etf and (" REIT" in upper_name or "REAL ESTATE INVESTMENT TRUST" in upper_name)):
        _add(FLAG_REIT)

    # 3c. BDCs
    if sym in _KNOWN_BDC_TICKERS or (not is_etf and "BUSINESS DEVELOPMENT" in upper_name):
        _add(FLAG_BDC)

    # 3d. Royalty Trusts
    if sym in _KNOWN_ROYALTY_TRUSTS or "ROYALTY TRUST" in upper_name:
        _add(FLAG_ROYALTY_TRUST)

    # 3e. Foreign ADRs
    if _FIVE_LETTER_Y_RE.match(sym) or " ADR" in upper_name or "(ADR)" in upper_name or "DEPOSITARY" in upper_name:
        _add(FLAG_FOREIGN_ADR)

    # ---- Layer 3: Cross-check yfinance longBusinessSummary signals ----
    extra_summary_flags: List[str] = list(summary_flags or [])
    if business_summary:
        extra_summary_flags.extend(extract_summary_risk_flags(business_summary))
    for sf in extra_summary_flags:
        if sf == FLAG_MLP_K1 and (is_etf or sym in _KNOWN_CCORP_MLP_ETFS or is_no_k1):
            continue
        if sf in FLAG_METADATA:
            _add(sf)

    if not flags:
        return SecurityGuardrailResult(symbol=sym, risk_tier=None, flags=())

    # Sort flags by severity (Tier 1 -> Tier 2 -> Tier 3)
    flags.sort(key=lambda code: (int(FLAG_METADATA[code]["tier"]), code))
    min_tier = min(int(FLAG_METADATA[code]["tier"]) for code in flags)
    return SecurityGuardrailResult(
        symbol=sym,
        risk_tier=min_tier,
        flags=tuple(flags),
    )


def build_guardrail_result_from_codes(
    symbol: str,
    flag_codes: Optional[Sequence[str]],
    override_note: Optional[str] = None,
) -> SecurityGuardrailResult:
    """Rehydrate a `SecurityGuardrailResult` from stored DB `risk_flags` codes."""
    sym = (symbol or "").strip().upper()
    valid = [f for f in (flag_codes or []) if f in FLAG_METADATA]
    if not valid:
        return SecurityGuardrailResult(symbol=sym, risk_tier=None, flags=())
    valid.sort(key=lambda code: (int(FLAG_METADATA[code]["tier"]), code))
    min_tier = min(int(FLAG_METADATA[code]["tier"]) for code in valid)
    return SecurityGuardrailResult(
        symbol=sym,
        risk_tier=min_tier,
        flags=tuple(valid),
        override_applied=bool(override_note),
        override_note=override_note,
    )


# ---------------------------------------------------------------------------
# Admin Override CRUD Service
# ---------------------------------------------------------------------------

class SecurityGuardrailService:
    """Manages Admin overrides in `security_flag_overrides`."""

    def __init__(self, session: Session) -> None:
        self.session = session

    def get_all_overrides(self) -> List[SecurityFlagOverrides]:
        stmt = select(SecurityFlagOverrides).order_by(SecurityFlagOverrides.symbol)
        return list(self.session.execute(stmt).scalars().all())

    def get_override_map(self) -> Dict[str, Tuple[int, Optional[str], Optional[str]]]:
        rows = self.get_all_overrides()
        return {
            (r.symbol or "").strip().upper(): (int(r.override_tier), r.flag_code, r.note)
            for r in rows
            if r.symbol
        }

    def upsert_override(
        self,
        symbol: str,
        override_tier: int,
        flag_code: Optional[str] = None,
        note: Optional[str] = None,
    ) -> None:
        sym = (symbol or "").strip().upper()[:20]
        if not sym:
            raise ValueError("Symbol cannot be empty.")
        if override_tier not in (0, 1, 2, 3):
            raise ValueError("override_tier must be 0 (Exempt/Safe), 1, 2, or 3.")
        clean_flag = (flag_code or "").strip().upper() or None
        if clean_flag is not None and clean_flag not in FLAG_METADATA:
            raise ValueError(f"Unknown flag_code '{flag_code}'.")
        if override_tier == 0:
            clean_flag = None
        clean_note = (note or "").strip()[:255] or None
        now_utc = datetime.now(timezone.utc)

        try:
            bind = self.session.get_bind()
            dialect_name = bind.dialect.name if bind is not None else "postgresql"
            insert_fn = sqlite_insert if dialect_name == "sqlite" else pg_insert
            stmt = insert_fn(SecurityFlagOverrides).values(
                symbol=sym,
                override_tier=override_tier,
                flag_code=clean_flag,
                note=clean_note,
                updated_at=now_utc,
            )
            self.session.execute(
                stmt.on_conflict_do_update(
                    index_elements=["symbol"],
                    set_={
                        "override_tier": stmt.excluded.override_tier,
                        "flag_code": stmt.excluded.flag_code,
                        "note": stmt.excluded.note,
                        "updated_at": stmt.excluded.updated_at,
                    },
                )
            )
            self.session.commit()
        except Exception:
            self.session.rollback()
            raise

    def delete_override(self, symbol: str) -> bool:
        sym = (symbol or "").strip().upper()
        try:
            res = self.session.execute(
                delete(SecurityFlagOverrides).where(SecurityFlagOverrides.symbol == sym)
            )
            self.session.commit()
            return bool(res.rowcount and res.rowcount > 0)
        except Exception:
            self.session.rollback()
            raise
