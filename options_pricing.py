"""
Zero-Dependency Black-Scholes-Merton Pricing, Dynamic Spread Classification,
Smart Valuation Resolution, and Anomaly Detection for Tactical Portfolio Engine.

All spread and anomaly cutoffs are exposed as top-level constants so they can
be calibrated easily against real-world option chains (e.g., low-priced names
like F vs. high-IV/high-priced names like MU and LEAPS) and synced to the Wiki.
"""
from __future__ import annotations

from dataclasses import dataclass
import math
from typing import Optional, Tuple

# ==============================================================================
# Tunable Pricing, Spread & Anomaly Constants
# ==============================================================================
DEFAULT_RISK_FREE_RATE = 0.0425  # 4.25% fallback when ^IRX is unavailable

# Valuation modes
VALUATION_SMART_MID = "SMART_MID"
VALUATION_NATURAL = "NATURAL"

# Spread tier codes
SPREAD_TIER_TIGHT = "TIGHT"
SPREAD_TIER_NORMAL = "NORMAL"
SPREAD_TIER_WIDE = "WIDE"
SPREAD_TIER_UNAVAILABLE = "UNAVAILABLE"

# Dynamic non-blocking spread thresholds
SPREAD_TIGHT_DOLLARS = 0.15
SPREAD_TIGHT_PCT = 10.0
SPREAD_NORMAL_PCT = 25.0
SPREAD_HIGH_PRICE_CUTOFF = 3.00
SPREAD_NORMAL_DOLLARS_HIGH_PRICE = 0.35
SPREAD_NORMAL_PCT_OF_SPOT = 0.25  # 0.25% of underlying spot (accommodates MU / LEAPS)
SPREAD_ZERO_BID_ASK_WIDE_FLOOR = 0.15

# Anomaly / mispricing thresholds (comparing market price vs. BS theoretical)
ANOMALY_THEO_DIFF_PCT = 20.0
ANOMALY_THEO_DIFF_DOLLARS = 0.20
PARITY_TOLERANCE_DOLLARS = 0.03

ANOMALY_BELOW_PARITY = "BELOW_PARITY"
ANOMALY_QUOTE = "QUOTE_ANOMALY"
ANOMALY_RICH = "RICH_VS_THEO"
ANOMALY_CHEAP = "CHEAP_VS_THEO"

SQRT_2 = math.sqrt(2.0)
SQRT_2PI = math.sqrt(2.0 * math.pi)
TRADING_DAYS_PER_YEAR = 252.0


def _norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / SQRT_2))


def _norm_pdf(x: float) -> float:
    return math.exp(-0.5 * x * x) / SQRT_2PI


def _is_valid_pos(val: Optional[float]) -> bool:
    return val is not None and isinstance(val, (int, float)) and math.isfinite(val) and float(val) > 0.0


def _is_valid_nonneg(val: Optional[float]) -> bool:
    return val is not None and isinstance(val, (int, float)) and math.isfinite(val) and float(val) >= 0.0


@dataclass(frozen=True)
class BlackScholesResult:
    """Black-Scholes-Merton theoretical option price and Greeks."""

    price: float
    european_price: float
    intrinsic: float
    extrinsic: float
    delta: float
    gamma: float
    theta: float  # per calendar day ($/share/day)
    vega: float  # per +1% IV move ($/share)
    rho: float  # per +1% rate move ($/share)
    sigma_used: float
    rate_used: float
    div_yield_used: float


@dataclass(frozen=True)
class SpreadAssessment:
    """Transparent 3-tier bid-ask spread evaluation."""

    tier: str  # TIGHT, NORMAL, WIDE, UNAVAILABLE
    spread_dollars: Optional[float] = None
    spread_pct: Optional[float] = None
    spread_pct_of_spot: Optional[float] = None
    spread_pct_of_daily_move: Optional[float] = None
    label: str = "—"


@dataclass(frozen=True)
class OptionValuationResult:
    """Resolved contract mark price, explicit source, BS theoretical check, and anomaly flags."""

    price: Optional[float]
    source: str  # Mid, Mark, Close, Last, Cached Prior, BS Theo, Natural Bid, Natural Ask, Unavailable
    is_theoretical: bool
    is_stale_fallback: bool
    spread: SpreadAssessment
    bs_theo_price: Optional[float] = None
    bs_sigma_source: Optional[str] = None  # "Underlying IV" | "Contract IV"
    bs_fallback_greeks: Optional[BlackScholesResult] = None
    theo_diff_dollars: Optional[float] = None
    theo_diff_pct: Optional[float] = None
    anomalies: Tuple[str, ...] = ()

    @property
    def is_available(self) -> bool:
        return self.price is not None and math.isfinite(self.price) and self.price >= 0.0


def compute_intrinsic_value(spot: float, strike: float, option_type: str) -> float:
    """Return exact per-share intrinsic value for a Call ('C'/'CALL') or Put ('P'/'PUT')."""
    opt = (option_type or "").strip().upper()
    if opt.startswith("C"):
        return max(0.0, float(spot) - float(strike))
    if opt.startswith("P"):
        return max(0.0, float(strike) - float(spot))
    raise ValueError(f"Unsupported option_type: {option_type!r}")


def black_scholes_merton(
    spot: float,
    strike: float,
    t_years: float,
    rate: float,
    sigma: float,
    option_type: str,
    div_yield: float = 0.0,
) -> Optional[BlackScholesResult]:
    """
    Compute Black-Scholes-Merton theoretical option price and Greeks using stdlib math.

    Returns None if inputs are invalid (`spot <= 0`, `strike <= 0`, or invalid option_type).
    Floors the returned `price` at intrinsic parity (`max(european_price, intrinsic)`)
    so deep-ITM American options never show theoretical value below parity.
    """
    if not (_is_valid_pos(spot) and _is_valid_pos(strike)):
        return None
    opt = (option_type or "").strip().upper()
    if not (opt.startswith("C") or opt.startswith("P")):
        return None
    is_call = opt.startswith("C")

    S = float(spot)
    K = float(strike)
    r = float(rate) if (rate is not None and math.isfinite(rate)) else DEFAULT_RISK_FREE_RATE
    q = max(0.0, float(div_yield)) if (div_yield is not None and math.isfinite(div_yield)) else 0.0
    intrinsic = compute_intrinsic_value(S, K, opt)

    # At or past expiration -> exact intrinsic settlement
    if t_years is None or not math.isfinite(t_years) or t_years <= 0.0:
        if is_call:
            delta = 1.0 if S > K else (0.5 if S == K else 0.0)
        else:
            delta = -1.0 if S < K else (-0.5 if S == K else 0.0)
        return BlackScholesResult(
            price=intrinsic,
            european_price=intrinsic,
            intrinsic=intrinsic,
            extrinsic=0.0,
            delta=delta,
            gamma=0.0,
            theta=0.0,
            vega=0.0,
            rho=0.0,
            sigma_used=float(sigma) if _is_valid_pos(sigma) else 0.0,
            rate_used=r,
            div_yield_used=q,
        )

    if not _is_valid_pos(sigma):
        return None

    T = float(t_years)
    vol = max(0.005, min(float(sigma), 5.0))  # clamp to 0.5% .. 500% IV for numeric safety
    sqrt_t = math.sqrt(T)
    vol_sqrt_t = vol * sqrt_t

    d1 = (math.log(S / K) + (r - q + 0.5 * vol * vol) * T) / vol_sqrt_t
    d2 = d1 - vol_sqrt_t

    disc_r = math.exp(-r * T)
    disc_q = math.exp(-q * T)
    nd1 = _norm_pdf(d1)

    if is_call:
        N_d1 = _norm_cdf(d1)
        N_d2 = _norm_cdf(d2)
        euro_price = max(0.0, S * disc_q * N_d1 - K * disc_r * N_d2)
        delta = disc_q * N_d1
        theta_annual = (
            -(S * disc_q * nd1 * vol) / (2.0 * sqrt_t)
            - r * K * disc_r * N_d2
            + q * S * disc_q * N_d1
        )
        rho = (K * T * disc_r * N_d2) / 100.0
    else:
        N_neg_d1 = _norm_cdf(-d1)
        N_neg_d2 = _norm_cdf(-d2)
        euro_price = max(0.0, K * disc_r * N_neg_d2 - S * disc_q * N_neg_d1)
        delta = disc_q * (_norm_cdf(d1) - 1.0)
        theta_annual = (
            -(S * disc_q * nd1 * vol) / (2.0 * sqrt_t)
            + r * K * disc_r * N_neg_d2
            - q * S * disc_q * N_neg_d1
        )
        rho = (-K * T * disc_r * N_neg_d2) / 100.0

    gamma = (disc_q * nd1) / (S * vol_sqrt_t)
    vega = (S * disc_q * nd1 * sqrt_t) / 100.0
    theta_daily = theta_annual / 365.0
    price = max(euro_price, intrinsic)
    extrinsic = max(0.0, price - intrinsic)

    return BlackScholesResult(
        price=price,
        european_price=euro_price,
        intrinsic=intrinsic,
        extrinsic=extrinsic,
        delta=delta,
        gamma=gamma,
        theta=theta_daily,
        vega=vega,
        rho=rho,
        sigma_used=vol,
        rate_used=r,
        div_yield_used=q,
    )


def classify_bid_ask_spread(
    bid: Optional[float],
    ask: Optional[float],
    mid: Optional[float] = None,
    spot: Optional[float] = None,
    iv_index: Optional[float] = None,
) -> SpreadAssessment:
    """
    Classify an option's bid-ask spread into a non-blocking 3-tier quality badge
    (`TIGHT`, `NORMAL`, `WIDE`) that scales across cheap options, high-IV momentum
    stocks (e.g., MU), and LEAPS.
    """
    if not (_is_valid_nonneg(bid) and _is_valid_pos(ask)):
        return SpreadAssessment(tier=SPREAD_TIER_UNAVAILABLE, label="—")

    b = float(bid)  # type: ignore[arg-type]
    a = float(ask)  # type: ignore[arg-type]
    if a < b:
        return SpreadAssessment(tier=SPREAD_TIER_UNAVAILABLE, label="Crossed")

    spread_dollars = a - b
    ref_mid = float(mid) if _is_valid_pos(mid) else ((b + a) / 2.0)
    spread_pct = (spread_dollars / ref_mid * 100.0) if ref_mid > 0.0 else None

    spread_pct_of_spot = (
        (spread_dollars / float(spot) * 100.0) if _is_valid_pos(spot) else None
    )
    spread_pct_of_daily_move = None
    if _is_valid_pos(spot) and _is_valid_pos(iv_index):
        expected_1d_move = float(spot) * float(iv_index) / math.sqrt(TRADING_DAYS_PER_YEAR)
        if expected_1d_move > 0.0:
            spread_pct_of_daily_move = (spread_dollars / expected_1d_move) * 100.0

    # Zero-bid contracts: tiny $0.00 x $0.05/$0.10/$0.15 spreads are normal on cheap OTM options;
    # larger zero-bid asks (e.g., $0.00 x $0.80) are wide.
    if b == 0.0:
        if a <= SPREAD_ZERO_BID_ASK_WIDE_FLOOR + 1e-9:
            return SpreadAssessment(
                tier=SPREAD_TIER_NORMAL,
                spread_dollars=spread_dollars,
                spread_pct=spread_pct,
                spread_pct_of_spot=spread_pct_of_spot,
                spread_pct_of_daily_move=spread_pct_of_daily_move,
                label="🟡 Normal",
            )
        return SpreadAssessment(
            tier=SPREAD_TIER_WIDE,
            spread_dollars=spread_dollars,
            spread_pct=spread_pct,
            spread_pct_of_spot=spread_pct_of_spot,
            spread_pct_of_daily_move=spread_pct_of_daily_move,
            label="🟠 Wide",
        )

    # Tight: <= $0.15 OR <= 10% of mid
    if spread_dollars <= SPREAD_TIGHT_DOLLARS + 1e-9 or (
        spread_pct is not None and spread_pct <= SPREAD_TIGHT_PCT + 1e-9
    ):
        return SpreadAssessment(
            tier=SPREAD_TIER_TIGHT,
            spread_dollars=spread_dollars,
            spread_pct=spread_pct,
            spread_pct_of_spot=spread_pct_of_spot,
            spread_pct_of_daily_move=spread_pct_of_daily_move,
            label="🟢 Tight",
        )

    # Normal: <= 25% of mid, OR high-priced contract (mid >= $3) with <= $0.35 spread,
    # OR spread <= 0.25% of underlying spot (dynamically scales for MU / AVGO / LEAPS).
    is_normal_by_pct = spread_pct is not None and spread_pct <= SPREAD_NORMAL_PCT + 1e-9
    is_normal_by_high_price = (
        ref_mid >= SPREAD_HIGH_PRICE_CUTOFF
        and spread_dollars <= SPREAD_NORMAL_DOLLARS_HIGH_PRICE + 1e-9
    )
    is_normal_by_spot = (
        spread_pct_of_spot is not None
        and spread_pct_of_spot <= SPREAD_NORMAL_PCT_OF_SPOT + 1e-9
    )

    if is_normal_by_pct or is_normal_by_high_price or is_normal_by_spot:
        return SpreadAssessment(
            tier=SPREAD_TIER_NORMAL,
            spread_dollars=spread_dollars,
            spread_pct=spread_pct,
            spread_pct_of_spot=spread_pct_of_spot,
            spread_pct_of_daily_move=spread_pct_of_daily_move,
            label="🟡 Normal",
        )

    return SpreadAssessment(
        tier=SPREAD_TIER_WIDE,
        spread_dollars=spread_dollars,
        spread_pct=spread_pct,
        spread_pct_of_spot=spread_pct_of_spot,
        spread_pct_of_daily_move=spread_pct_of_daily_move,
        label="🟠 Wide",
    )


def resolve_option_valuation(
    *,
    quantity: float,
    valuation_mode: str = VALUATION_SMART_MID,
    is_quote_fresh: bool = False,
    bid: Optional[float] = None,
    ask: Optional[float] = None,
    mid: Optional[float] = None,
    mark: Optional[float] = None,
    close_price: Optional[float] = None,
    last_price: Optional[float] = None,
    last_good_mark: Optional[float] = None,
    spot: Optional[float] = None,
    strike: Optional[float] = None,
    t_years: Optional[float] = None,
    option_type: Optional[str] = None,
    contract_iv: Optional[float] = None,
    underlying_iv_index: Optional[float] = None,
    risk_free_rate: float = DEFAULT_RISK_FREE_RATE,
    div_yield: float = 0.0,
) -> OptionValuationResult:
    """
    Resolve an option contract's valuation price, explicit source badge,
    Black-Scholes-Merton theoretical cross-check, and non-blocking anomaly flags.
    """
    spread = (
        classify_bid_ask_spread(bid, ask, mid=mid, spot=spot, iv_index=underlying_iv_index)
        if is_quote_fresh
        else SpreadAssessment(tier=SPREAD_TIER_UNAVAILABLE, label="—")
    )

    # 1. Compute Black-Scholes-Merton reference price
    # - For mispricing / anomaly comparison, prefer underlying's 30d IV index so we
    #   don't tautologically plug the contract's own IV back into BS.
    # - For theoretical fallback pricing & fallback Greeks, prefer contract's own IV
    #   when available, else underlying IV index.
    bs_benchmark: Optional[BlackScholesResult] = None
    bs_sigma_source: Optional[str] = None
    bs_fallback: Optional[BlackScholesResult] = None

    if _is_valid_pos(spot) and _is_valid_pos(strike) and option_type and t_years is not None:
        if _is_valid_pos(underlying_iv_index):
            bs_benchmark = black_scholes_merton(
                spot=float(spot),  # type: ignore[arg-type]
                strike=float(strike),  # type: ignore[arg-type]
                t_years=float(t_years),
                rate=risk_free_rate,
                sigma=float(underlying_iv_index),  # type: ignore[arg-type]
                option_type=option_type,
                div_yield=div_yield,
            )
            if bs_benchmark is not None:
                bs_sigma_source = "Underlying IV"

        fallback_sigma = contract_iv if _is_valid_pos(contract_iv) else underlying_iv_index
        if _is_valid_pos(fallback_sigma):
            bs_fallback = black_scholes_merton(
                spot=float(spot),  # type: ignore[arg-type]
                strike=float(strike),  # type: ignore[arg-type]
                t_years=float(t_years),
                rate=risk_free_rate,
                sigma=float(fallback_sigma),  # type: ignore[arg-type]
                option_type=option_type,
                div_yield=div_yield,
            )
            if bs_benchmark is None and bs_fallback is not None:
                bs_benchmark = bs_fallback
                bs_sigma_source = "Contract IV"

    # 2. Resolve price along the chosen hierarchy
    price: Optional[float] = None
    source = "Unavailable"
    is_theoretical = False
    is_stale_fallback = False

    is_short = float(quantity) < 0.0
    mode = (valuation_mode or VALUATION_SMART_MID).upper()

    if is_quote_fresh:
        # Market Exit / liquidation mode (Bid for Longs, Ask for Shorts)
        if mode == VALUATION_NATURAL:
            if is_short and _is_valid_pos(ask):
                price = float(ask)  # type: ignore[arg-type]
                source = "Ask"
            elif (not is_short) and _is_valid_pos(bid):
                price = float(bid)  # type: ignore[arg-type]
                source = "Bid"

        # Smart Mid (or fallback if Natural side was missing/zero)
        if price is None:
            has_two_sided = _is_valid_pos(bid) and _is_valid_pos(ask) and float(ask) >= float(bid)  # type: ignore[arg-type]
            computed_mid = (
                (float(bid) + float(ask)) / 2.0  # type: ignore[arg-type]
                if (_is_valid_nonneg(bid) and _is_valid_pos(ask) and float(ask) >= float(bid))  # type: ignore[arg-type]
                else None
            )

            if has_two_sided and spread.tier in (SPREAD_TIER_TIGHT, SPREAD_TIER_NORMAL):
                price = computed_mid
                source = "Mid"
            elif (
                _is_valid_pos(mark)
                and (
                    not _is_valid_nonneg(bid)
                    or not _is_valid_pos(ask)
                    or (float(bid) <= float(mark) <= float(ask))  # type: ignore[arg-type]
                )
            ):
                price = float(mark)  # type: ignore[arg-type]
                source = "Mark"
            elif computed_mid is not None and computed_mid > 0.0:
                price = computed_mid
                source = "Mid"
            elif _is_valid_pos(close_price):
                price = float(close_price)  # type: ignore[arg-type]
                source = "Close"
            elif _is_valid_pos(last_price):
                price = float(last_price)  # type: ignore[arg-type]
                source = "Last"

    # Tier 3: Last-known-good saved price when live fetch is stale/empty
    if price is None and _is_valid_pos(last_good_mark):
        price = float(last_good_mark)  # type: ignore[arg-type]
        source = "Cached Prior"
        is_stale_fallback = True

    # Tier 4: Black-Scholes-Merton theoretical fallback
    if price is None and bs_fallback is not None:
        price = bs_fallback.price
        source = "Theoretical"
        is_theoretical = True

    # 3. Compute theoretical comparison & non-blocking anomaly flags
    bs_theo_price = bs_benchmark.price if bs_benchmark is not None else None
    theo_diff_dollars: Optional[float] = None
    theo_diff_pct: Optional[float] = None
    anomalies: list[str] = []

    if price is not None and not is_theoretical:
        # Check parity against intrinsic value
        if _is_valid_pos(spot) and _is_valid_pos(strike) and option_type:
            intrinsic = compute_intrinsic_value(float(spot), float(strike), option_type)  # type: ignore[arg-type]
            if intrinsic > 0.0 and price < intrinsic - PARITY_TOLERANCE_DOLLARS:
                anomalies.append(ANOMALY_BELOW_PARITY)

        # Check divergence vs. BS theoretical price
        if bs_theo_price is not None and bs_theo_price > 0.0:
            theo_diff_dollars = price - bs_theo_price
            theo_diff_pct = (theo_diff_dollars / bs_theo_price) * 100.0
            exceeds_abs = abs(theo_diff_dollars) >= ANOMALY_THEO_DIFF_DOLLARS
            exceeds_pct = abs(theo_diff_pct) >= ANOMALY_THEO_DIFF_PCT

            if exceeds_abs and exceeds_pct:
                if spread.tier == SPREAD_TIER_WIDE:
                    anomalies.append(ANOMALY_QUOTE)
                elif theo_diff_dollars > 0.0:
                    anomalies.append(ANOMALY_RICH)
                else:
                    anomalies.append(ANOMALY_CHEAP)

    return OptionValuationResult(
        price=price,
        source=source,
        is_theoretical=is_theoretical,
        is_stale_fallback=is_stale_fallback,
        spread=spread,
        bs_theo_price=bs_theo_price,
        bs_sigma_source=bs_sigma_source,
        bs_fallback_greeks=bs_fallback,
        theo_diff_dollars=theo_diff_dollars,
        theo_diff_pct=theo_diff_pct,
        anomalies=tuple(anomalies),
    )
