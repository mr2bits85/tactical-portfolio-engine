"""
Tactical Portfolio Engine - Live-Synced Guide & Wiki Content Engine.

All numeric thresholds, TTL windows, strategy weights, and security guardrail
descriptions are imported directly from the active engine modules so the
reference guide stays accurate automatically whenever parameters are tuned.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple

from fundamentals_service import (
    DEFAULT_FUNDAMENTALS_TTL_HOURS,
    MANUAL_REFRESH_COOLDOWN_MINUTES,
    MAX_UNCACHED_BATCH,
)
from market_breadth_service import (
    BREADTH_HISTORY_DAYS,
    BREADTH_MAX_STALE_TRADING_DAYS,
    BREADTH_MIN_CONSTITUENTS,
    BREADTH_SCAN_COOLDOWN_MINUTES,
    OSCILLATOR_OVERBOUGHT,
    OSCILLATOR_OVERSOLD,
    RECOVERY_OSC_LOOKBACK_DAYS,
    RECOVERY_VIX_THRESHOLD,
    RVOL_HIGH_THRESHOLD,
    RVOL_LOW_THRESHOLD,
    SMA50_OVERHEATED_PCT,
    SMA50_WASHOUT_PCT,
)
from market_data_service import DEFAULT_MAX_AGE_MINUTES
from portfolio_strategy_service import (
    BREAKOUT_CHASE_BASE_PCT,
    BREAKOUT_CHASE_MAX_PCT,
    CONVICTION_MAX_AGE_DAYS,
    CORE_ALERT_PROXIMITY_MAX_PCT,
    CORE_ALERT_PROXIMITY_PCT,
    CORE_BUY_ZONE_MAX_WIDTH_PCT,
    CORE_CATASTROPHIC_DRAWDOWN_PCT,
    CORE_MIN_QUANT_RATING,
    CORE_MIN_WALL_STREET_RATING,
    CORE_REVIEW_DRAWDOWN_PCT,
    CORE_RS_LAG_TRIGGER_PCT,
    CORE_SUPPORT_ZONE_BAND_PCT,
    CORE_TRIM_RSI_THRESHOLD,
    CORE_TRIM_STRETCH_PCT,
    DEFAULT_REVIEW_SNOOZE_DAYS,
    DEPLOY_DEFAULT_MIN_QUALITY,
    DEPLOY_DEFAULT_MIN_SCORE,
    DEPLOY_PATIENCE_GAP_PTS,
    FALLING_KNIFE_RSI,
    FALLING_KNIFE_SLOPE_PCT,
    MANUAL_TARGET_PROXIMITY_PCT,
    MOMENTUM_ATR_MULTIPLIER,
    MOMENTUM_BASE_HARD_STOP_PCT,
    MOMENTUM_LEVERAGED_HARD_STOP_PCT,
    MOMENTUM_TIER1_GAIN_PCT,
    MOMENTUM_TIER2_GAIN_PCT,
    MOMENTUM_TIER3_GAIN_PCT,
    NEAR_BUY_ZONE_DEFAULT_PCT,
    NEAR_BUY_ZONE_MAX_PCT,
    PROXIMITY_ATR_MULTIPLIER,
    QUANT_BUY_THRESHOLD,
    QUANT_SELL_THRESHOLD,
    RS_LAG_THRESHOLD_PCT,
    RS_OUTPERFORM_THRESHOLD_PCT,
    THESIS_RECHECK_DAYS,
    TRIGGER_CHANGE_THRESHOLD_PCT,
)
from quant_ratings_service import QUANT_RATING_MAX_AGE_DAYS
from security_guardrails import FLAG_METADATA
from tqqq_service import (
    ADX_PERIOD,
    ADX_THRESHOLD,
    DOWNSIDE_BUFFER_PCT,
    FAST_EMA_PERIOD,
    LEVERAGE_MULTIPLIER,
    SLOW_EMA_PERIOD,
)


@dataclass(frozen=True)
class WikiEntry:
    """Single reference topic card inside the Guide & Wiki."""

    id: str
    title: str
    summary: str
    how_it_works: str
    example: Optional[str] = None
    tags: Tuple[str, ...] = ()


@dataclass(frozen=True)
class WikiTopic:
    """Category of related Wiki entries linked from app pages."""

    key: str
    icon: str
    title: str
    subtitle: str
    entries: Tuple[WikiEntry, ...]


@dataclass(frozen=True)
class GlossaryItem:
    """Single A-Z quick-lookup definition."""

    term: str
    category: str
    definition: str


def _build_guardrail_entries() -> Tuple[WikiEntry, ...]:
    """Build Security & Tax-Trap Guardrail entries dynamically from FLAG_METADATA."""
    tier_defs = [
        (
            1,
            "guardrails_tier1",
            "Tier 1 — Severe Tax Traps (Hidden by Default)",
            "Structures that trigger Schedule K-1 partnership filings, UBTI risk inside IRAs, or punitive PFIC tax rules. Hidden by default on Discovery and excluded from Deploy Capital unless explicitly toggled on.",
        ),
        (
            2,
            "guardrails_tier2",
            "Tier 2 — Structural, Fee & Liquidity Caution (Hidden by Default)",
            "Securities with return-of-capital yield decay, foreign OTC broker surcharges ($50 Fidelity fee), or micro-cap/penny liquidity risk. Hidden by default on Discovery and Deploy Capital.",
        ),
        (
            3,
            "guardrails_tier3",
            "Tier 3 — Badged Informational Categories (Shown with Warnings)",
            "Legitimate investments that require extra awareness around leverage decay, tax-account placement (ordinary income vs. qualified dividends), or foreign withholding. Visible by default with inline pills.",
        ),
    ]

    entries: List[WikiEntry] = []
    for tier_num, entry_id, title, summary in tier_defs:
        lines: List[str] = []
        tags: List[str] = [f"tier {tier_num}", "guardrail", "tax"]
        for code, meta in FLAG_METADATA.items():
            if int(meta.get("tier", 0)) == tier_num:
                badge = str(meta.get("badge", code))
                detail = str(meta.get("detail", ""))
                lines.append(f"- **{badge}** (`{code}`): {detail}")
                tags.append(code.lower())
                tags.append(str(meta.get("short_label", "")).lower())

        example_txt = None
        if tier_num == 1:
            example_txt = (
                "Example: Holding an energy MLP (e.g., ET or EPD) in a Roth IRA can trigger Unrelated Business "
                "Taxable Income (UBTI) above $1,000, and holding it in a taxable account generates a delayed Schedule K-1 "
                "instead of a 1099-DIV."
            )
        elif tier_num == 2:
            example_txt = (
                "Example: A 5-letter foreign ordinary ticker ending in 'F' (e.g., LVMHF) can incur a $50 Fidelity "
                "foreign settlement fee on each buy/sell order, whereas a US-listed ADR avoids that surcharge."
            )
        elif tier_num == 3:
            example_txt = (
                "Example: A REIT or BDC held in a Taxable brokerage account typically pays non-qualified ordinary "
                "dividends taxed at your top marginal bracket, so Portfolio cards flag tax-location awareness "
                "(Roth / IRA is usually more tax-efficient)."
            )

        entries.append(
            WikiEntry(
                id=entry_id,
                title=title,
                summary=summary,
                how_it_works="\n".join(lines),
                example=example_txt,
                tags=tuple(dict.fromkeys(tags)),
            )
        )

    entries.append(
        WikiEntry(
            id="guardrails_overrides",
            title="Admin Guardrail Overrides (Settings)",
            summary=(
                "Admins can manually override the automated classifier in Settings → Security Guardrail Overrides "
                "when a security converts structure (e.g., an MLP converting to a C-Corp) or a new ticker needs flagging."
            ),
            how_it_works=(
                "- **Tier 0 (`Exempt / Safe`):** Clears automatic flags for that symbol globally.\n"
                "- **Tier 1 / 2 / 3:** Forces the specified risk tier and optional flag badge across Portfolio, "
                "Discovery, Deploy Capital, and Stock Detail.\n"
                "- Stored globally in `security_flag_overrides` and applied live over Seeking Alpha & Yahoo data."
            ),
            example=(
                "Example: If a pipeline partnership converts to a standard 1099 C-Corp, adding a Tier 0 override "
                "in Settings immediately removes the Tier 1 K-1 warning everywhere in the app."
            ),
            tags=("override", "admin", "settings", "c-corp", "exempt"),
        )
    )
    return tuple(entries)


def get_wiki_topics() -> Tuple[WikiTopic, ...]:
    """Return all structured Guide & Wiki topics synced to live engine constants."""
    buf_pct = int(round(DOWNSIDE_BUFFER_PCT * 100.0))

    return (
        WikiTopic(
            key="overview",
            icon="🏠",
            title="Platform Overview & Core Philosophy",
            subtitle="How Tactical Portfolio Engine separates high-signal decisions from market noise.",
            entries=(
                WikiEntry(
                    id="overview_philosophy",
                    title="Signal vs. Noise & Fail-Closed Integrity",
                    summary=(
                        "Every page in Tactical Portfolio Engine follows three core mandates designed to prevent "
                        "stale-data mistakes and emotional overrides."
                    ),
                    how_it_works=(
                        f"1. **Fail-Closed Data Integrity:** Every live price displays an Eastern Time (ET) timestamp "
                        f"and expires after **{DEFAULT_MAX_AGE_MINUTES} minutes**. Seeking Alpha Quant Ratings expire "
                        f"after **{QUANT_RATING_MAX_AGE_DAYS} days**. Stale or missing feeds render as `Unavailable` "
                        "or `—` rather than silently reusing outdated numbers.\n"
                        "2. **Single-Source-of-Truth CSV Uploads:** Uploading a Fidelity Trader Plus CSV replaces your "
                        "current holdings snapshot cleanly—no fragile manual transaction math.\n"
                        "3. **Objective Guardrails First:** Personal Conviction (1–5) expires automatically after "
                        f"**{CONVICTION_MAX_AGE_DAYS} days** and triggers a **Divergence Warning** if your view clashes "
                        "with objective fundamentals or price action."
                    ),
                    example=(
                        "Example: If Yahoo Finance fails to return a live quote for a ticker, the app displays "
                        "'Unavailable' and excludes that row from live portfolio valuation rather than inventing a price."
                    ),
                    tags=("philosophy", "fail-closed", "signal", "noise", "mandates", "overview"),
                ),
                WikiEntry(
                    id="overview_workflow",
                    title="Daily & Weekly Workflow Map",
                    summary="How the app's pages fit together into a fast morning and after-hours routine.",
                    how_it_works=(
                        "- **🏠 Dashboard:** Morning Command Center showing Action Center queue count, TQQQ exposure tier, "
                        "available cash & top Buy-Zone setups, Data Health, and the 6-card Market Regime Strip.\n"
                        "- **🎯 Action Center:** Your After-Hours Gameplan checklist plus pending Core decisions, Momentum "
                        "broker orders, and TQQQ signals in one queue.\n"
                        "- **📈 Portfolio:** Deep position management across Core, Momentum, Do Not Trade, and Options.\n"
                        "- **💰 Deploy Capital & Watchlist:** Ranks Holdings + Watchlist on Quality (60) + Price/Entry (40) "
                        "and manages custom Pullback & Breakout Watchlist targets.\n"
                        "- **📊 TQQQ Manager:** Dedicated QQQ-driven 45/235 EMA + ADX > 25 exposure engine.\n"
                        "- **🔍 Discovery:** Screens fresh Seeking Alpha stocks & ETFs with 3-tier tax guardrails.\n"
                        "- **📋 Stock Detail:** Full single-symbol research sheet with 1-year chart, technicals, Wall Street "
                        "targets, conviction control, personal notes, and 3-way Core Thesis Review."
                    ),
                    tags=("workflow", "pages", "dashboard", "routine", "navigation"),
                ),
            ),
        ),
        WikiTopic(
            key="market_breadth",
            icon="🌐",
            title="Market Regime & Breadth Oscillator",
            subtitle="S&P 500 internals, contrarian timing bands, institutional volume, and contextual bottom detection.",
            entries=(
                WikiEntry(
                    id="breadth_oscillator",
                    title="S&P Short-Range Oscillator (MarketEdge / Cramer Proxy %)",
                    summary=(
                        "A contrarian short-term market timing gauge measuring whether the S&P 500 is stretched "
                        "(Overbought) or washed out (Oversold) based on internal breadth and SPY momentum."
                    ),
                    how_it_works=(
                        "- **80% Internal Breadth:** Computes daily `% Advancing` across ~500 S&P 500 stocks, averages "
                        "its 10-day, 14-day, and 21-day moving averages, and centers around 50% (`multi_ma - 50`).\n"
                        "- **20% Self-Centering SPY Momentum:** Computes SPY's 14-day Wilder RSI and subtracts its own "
                        "50-day EMA (`(RSI - EMA50(RSI)) × 0.40`) to prevent upward bull-market drift.\n"
                        "- **Smoothing:** 3-day simple moving average of the 80/20 blend.\n"
                        f"- **Contrarian Zones:** `≤ {OSCILLATOR_OVERSOLD:+.0f}%` = **🟢 Oversold** (favorable buying risk/reward) · "
                        f"`{OSCILLATOR_OVERSOLD:+.0f}% to {OSCILLATOR_OVERBOUGHT:+.0f}%` = **⚪ Neutral** · "
                        f"`≥ {OSCILLATOR_OVERBOUGHT:+.0f}%` = **🔴 Overbought** (market stretched; be selective / keep Tranche 2 dry)."
                    ),
                    example=(
                        "Example: If the 10/14/21-day average of advancing S&P 500 stocks drops to 44% (breadth = -6.0) "
                        "and SPY's 14-day RSI sits 10 pts below its 50-day RSI baseline (momentum = -4.0), the raw blend "
                        "is 0.80×(-6.0) + 0.20×(-4.0) = -5.6%. After 3-day smoothing, a reading of -5.2% triggers 🟢 Oversold "
                        "and displays a favorable context banner on Deploy Capital."
                    ),
                    tags=("oscillator", "marketedge", "cramer", "oversold", "overbought", "breadth", "contrarian"),
                ),
                WikiEntry(
                    id="breadth_mcclellan_rana",
                    title="Advances / Declines, RANA & McClellan Oscillator",
                    summary=(
                        "Measures true daily S&P 500 participation—how many stocks are actually rising vs. falling—rather "
                        "than relying solely on index price action."
                    ),
                    how_it_works=(
                        "- **RANA (Ratio-Adjusted Net Advances):** `((Advances − Declines) / (Advances + Declines)) × 1000` "
                        "(ranges from `-1000` to `+1000`). Normalizes breadth regardless of minor constituent count shifts.\n"
                        "- **S&P 500 McClellan Oscillator:** `EMA_19(RANA, α=0.10) − EMA_39(RANA, α=0.05)`.\n"
                        "  - **Above 0:** Short-term breadth momentum is positive/expanding.\n"
                        "  - **Below 0:** Internal selling pressure dominates; hooking up off deep lows signals early stabilization."
                    ),
                    example=(
                        "Example: On a broad rally day with 390 Advances and 110 Declines across the S&P 500:\n"
                        "RANA = ((390 − 110) / 500) × 1000 = +560 (a moderate breadth thrust; ≥ +600 is a strong institutional thrust)."
                    ),
                    tags=("mcclellan", "rana", "advances", "declines", "breadth", "thrust"),
                ),
                WikiEntry(
                    id="breadth_sma_pct",
                    title="% of S&P 500 Above 50-Day & 200-Day SMA",
                    summary=(
                        "Institutional participation gauge computed at zero extra API cost from the 1-year S&P 500 scan. "
                        "Spots narrow mega-cap rallies, overheated markets, and capitulation washouts."
                    ),
                    how_it_works=(
                        "- **% > 50-Day SMA:** Share of S&P 500 stocks closing above their own 50-day simple moving average.\n"
                        f"  - `< {SMA50_WASHOUT_PCT:.0f}%` = **🟢 Washout** (historically near short/medium-term bottoms)\n"
                        f"  - `> {SMA50_OVERHEATED_PCT:.0f}%` = **🔴 Overheated** (crowded rally; pullback risk elevated)\n"
                        "  - `50%–80%` = **Healthy** · `20%–50%` = **🟡 Weak**\n"
                        "- **% > 200-Day SMA:** Long-term structural bull vs. bear health across the broad S&P 500."
                    ),
                    example=(
                        "Example: If SPY hits a new high while % > 50-Day SMA falls from 72% down to 43%, it warns you "
                        "that mega-caps are masking broad deterioration underneath the surface."
                    ),
                    tags=("sma50", "sma200", "breadth", "washout", "overheated", "participation"),
                ),
                WikiEntry(
                    id="breadth_rvol_close",
                    title="SPY Time-of-Day RVOL & Closing Range Position",
                    summary=(
                        "Two everyday institutional tape gauges showing whether today's market move has real volume "
                        "conviction and whether buyers are holding gains into the close."
                    ),
                    how_it_works=(
                        "- **SPY Time-of-Day RVOL:** Compares SPY's cumulative 5-minute intraday volume up to the exact "
                        "current Eastern Time against the 20-day average cumulative volume at that *same* time of day "
                        "(falling back to 20-day daily average volume if intraday bars are unavailable).\n"
                        f"  - `≥ {RVOL_HIGH_THRESHOLD:.1f}x` = **Institutional** (real participation)\n"
                        f"  - `{RVOL_LOW_THRESHOLD:.1f}x–{RVOL_HIGH_THRESHOLD:.1f}x` = **Normal**\n"
                        f"  - `< {RVOL_LOW_THRESHOLD:.1f}x` = **Low Drift** (thin conviction)\n"
                        "- **SPY Closing Range Position:** `(Close − Day Low) / (Day High − Day Low)` expressed as 0%–100%. "
                        "`≥ 70%` = Strong Finish (top 30% of range); `≤ 30%` = Fading into the close."
                    ),
                    example=(
                        "Example: At 1:30 PM ET, SPY has traded 42M shares vs. a 20-day 1:30 PM average of 30M shares → "
                        "RVOL = 1.40x (Institutional). If SPY's range is $590–$600 and it sits at $598.50, Closing Range "
                        "Position = (598.50 − 590) / 10 = 85% (Top 15%, Strong)."
                    ),
                    tags=("rvol", "volume", "closing range", "spy", "institutional", "intraday"),
                ),
                WikiEntry(
                    id="breadth_recovery_score",
                    title="Contextual Recovery Confidence Score (0–100 & 7 Checks)",
                    summary=(
                        "A 7-check bottom-detection scorecard that separates genuine post-selloff reversals from "
                        "dead-cat bounces—automatically put on Standby during calm bull markets so it never cries wolf."
                    ),
                    how_it_works=(
                        "**Contextual Activation (activates only if ≥ 1 stress condition is true):**\n"
                        f"1. `SPY Close < SPY 50-Day SMA`, OR\n"
                        f"2. `VIX ≥ {RECOVERY_VIX_THRESHOLD:.0f}`, OR\n"
                        f"3. S&P Oscillator touched `≤ {OSCILLATOR_OVERSOLD:+.0f}%` within the past **{RECOVERY_OSC_LOOKBACK_DAYS} trading days**.\n\n"
                        "**7 Weighted Checks (100 pts total):**\n"
                        "- **Breadth Thrust (25 pts):** 3-day peak RANA `≥ +600` (25 pts) or `+500 to +599` (15 pts).\n"
                        "- **McClellan Momentum (20 pts):** Above `0` (20 pts) or rising `+10+` pts off 5-day low (10 pts).\n"
                        "- **VIX Cooling Down (15 pts):** Down today AND `≥ 5%` below its 5-day peak.\n"
                        "- **Broad Leadership (15 pts):** `IWM` is green today AND outperforming `SPY`.\n"
                        "- **Strong Close (10 pts):** `SPY` green AND in top 30% (`≥ 70%`) of today's range.\n"
                        "- **Institutional Volume (10 pts):** `SPY` green on `RVOL ≥ 1.0x`.\n"
                        "- **Bullish Divergence (5 pts):** `SPY` within 2% of 10-day low while McClellan is `+20+` pts above its 10-day low.\n\n"
                        "**Verdicts:** `≥ 65` High Confidence (Likely Bottom) · `35–64` Moderate (Early Stabilization) · `< 35` Low Confidence (Dead-Cat Bounce Risk)."
                    ),
                    example=(
                        "Example: After a pullback (VIX peaked at 26, now 22.5 → down & 13.5% off peak = +15 pts), "
                        "3-day peak RANA hits +640 (+25), McClellan reclaims +5 (+20), IWM leads SPY (+15) → "
                        "75/100 (HIGH CONFIDENCE: LIKELY BOTTOM). In a calm uptrend (SPY > 50 SMA, VIX = 14, Osc = +1%), "
                        "the scorecard stays on green Standby instead of flashing a misleading low score."
                    ),
                    tags=("recovery", "confidence", "bottom", "dead-cat", "vix", "iwm", "scorecard"),
                ),
            ),
        ),
        WikiTopic(
            key="portfolio",
            icon="📈",
            title="Portfolio Buckets & 3-Pass Decision Engine",
            subtitle="How holdings are segmented and evaluated objectively across Quality, Technicals, and Account Execution.",
            entries=(
                WikiEntry(
                    id="portfolio_buckets",
                    title="Strategy Buckets (Core, Momentum, Do Not Trade)",
                    summary=(
                        "Every equity holding is assigned to a bucket that controls its leash length, stop rules, "
                        "and whether it appears in the Action Center."
                    ),
                    how_it_works=(
                        "- **🏛️ Core (Long Leash):** High-conviction compounders you want to hold through normal volatility. "
                        "No blind trailing stops—uses Pullback Buy Zones, market-aware Thesis Review Floors, and optional overextended trims.\n"
                        "- **🚀 Momentum (Shorter Leash):** Tactical swing/trend positions protected by conviction-scaled "
                        "ATR-floored trailing stops and Profit Ratchets.\n"
                        "- **🔒 Do Not Trade:** Wheel Strategy shares (covered calls) or untouchable multi-year holds. "
                        "Zero stops, zero trade triggers, excluded from Action Center and daily OHLCV fetches.\n"
                        "- **📥 Unassigned:** Newly uploaded holdings waiting in the Portfolio Inbox until you assign a bucket. "
                        "(`TQQQ` is routed automatically to the dedicated TQQQ Manager.)"
                    ),
                    tags=("buckets", "core", "momentum", "do not trade", "wheel", "unassigned"),
                ),
                WikiEntry(
                    id="portfolio_pass1",
                    title="Pass 1 — Multi-Signal Quality Scorecard (1.0–5.0)",
                    summary=(
                        "Cost-basis-free assessment of company quality combining Seeking Alpha Quant, Wall Street & SA "
                        "Analyst Consensus, SA Factor Grades, and Relative Strength vs. SPY & its SPDR Sector ETF."
                    ),
                    how_it_works=(
                        "**Weighted Composite Score (weights re-normalize fail-closed if a signal is missing):**\n"
                        "- **40% Seeking Alpha Quant Rating** (fresh `< 7 days`; `> 3.5` green Buy, `2.0–3.5` yellow Hold, `< 2.0` red Sell).\n"
                        "- **25% Wall Street & SA Analyst Consensus** (averages available analyst ratings).\n"
                        "- **15% SA Factor Health** (letter grades A+ = 5.0 down to F = 1.0 across Valuation, Growth, Profitability, Momentum, EPS Revisions).\n"
                        "- **20% Price & Relative Strength Health** (20d/60d RS vs. SPY, 20d RS vs. SPDR Sector ETF `XLK`–`XLC`, and position vs. 200-Day SMA).\n\n"
                        f"**RS Labels:** Outperforming (`≥ {RS_OUTPERFORM_THRESHOLD_PCT:+.0f}%` vs SPY over 20d) · "
                        f"Lagging (`≤ {RS_LAG_THRESHOLD_PCT:+.0f}%`) · In-Line (between).\n"
                        "**Grades:** `≥ 3.6` → **🟢 Strong** · `2.6–3.59` → **🟡 Neutral / Watch** · `< 2.6` → **🔴 Weak / Review**."
                    ),
                    example=(
                        "Example: A stock with Quant = 4.60 (40%), Analyst Consensus = 4.40 (25%), Factor Health = 4.30 (15%), "
                        "and RS/200-SMA Health = 4.50 (20%) scores:\n"
                        "(4.60×0.40) + (4.40×0.25) + (4.30×0.15) + (4.50×0.20) = 1.84 + 1.10 + 0.645 + 0.90 = 4.48 / 5.0 → 🟢 Strong."
                    ),
                    tags=("pass 1", "quality", "composite", "quant", "relative strength", "rs", "sector etf", "factor grades"),
                ),
                WikiEntry(
                    id="portfolio_conviction",
                    title="Expiring Personal Conviction (1–5) & Divergence Warnings",
                    summary=(
                        "Optional personal conviction rating that scales Momentum leash width and adds up to 10 pts "
                        "in Deploy Capital, while expiring automatically so stale biases never linger."
                    ),
                    how_it_works=(
                        f"- **Default:** `— Not Rated` (`NULL` in Postgres — neutral, not forced to a default number).\n"
                        f"- **Automatic Expiry:** Expires fail-closed after **{CONVICTION_MAX_AGE_DAYS} days**.\n"
                        "- **Anti-Echo-Chamber Divergence Warning:** High Conviction (`4–5`) **never hides** a Weak Pass 1 "
                        "grade or Falling Knife—instead it displays an orange `⚡ Conviction vs. Market Divergence` banner "
                        "prompting you to verify your thesis objectively."
                    ),
                    example=(
                        "Example: Rating a Momentum holding 5/5 widens its trailing stop leash to 2.5× ATR so normal pullbacks "
                        "don't shake you out, but if Quant drops to 1.8 and it breaks below its 200 SMA, the Divergence banner "
                        "immediately warns that the market disagrees with your 5/5 rating."
                    ),
                    tags=("conviction", "divergence", "expiry", "echo chamber", "30 days"),
                ),
                WikiEntry(
                    id="portfolio_pass2_pass3",
                    title="Pass 2 (Technical Postures) & Pass 3 (Per-Account Execution)",
                    summary=(
                        "Pass 2 classifies live price action independently of your cost basis; Pass 3 tailors execution "
                        "orders separately for each brokerage account (Roth, IRA, Taxable)."
                    ),
                    how_it_works=(
                        "**Pass 2 Postures:**\n"
                        "- **🟢 Pullback Buy Zone:** Trading inside support during a healthy trend.\n"
                        "- **📈 Uptrend Hold:** Healthy trend above moving averages.\n"
                        "- **🔄 Early Recovery:** Above 20-Day EMA after a drawdown/flat 50 SMA—enables bracketed Pullback + Confirmation entries.\n"
                        "- **🟡 Extended / Trim Zone:** More than `+25%` above 50 SMA AND `RSI(14) > 75`.\n"
                        "- **📉 Below 50-Day SMA:** Weak structure awaiting stabilization or reclaim.\n"
                        f"- **🔪 Falling Knife:** Active present-tense freefall below both 20 EMA & 50 SMA with steep downward 50 SMA slope "
                        f"(`< {FALLING_KNIFE_SLOPE_PCT:.0f}%` / 10d) or `RSI < {FALLING_KNIFE_RSI:.0f}`—suppresses buy signals.\n\n"
                        "**Pass 3 Per-Account Execution:** Evaluates each account's own cost basis, gain %, tax treatment "
                        "(Roth / Tax-Deferred / Taxable), and independent `Order Placed` checkbox."
                    ),
                    example=(
                        "Example: If you hold AVGO in both a Roth IRA (+48% gain) and a Taxable account (+12% gain), "
                        "Pass 3 computes separate Momentum Profit Ratchet stops and independent broker order checkboxes for each account."
                    ),
                    tags=("pass 2", "pass 3", "posture", "falling knife", "early recovery", "tax treatment", "roth", "ira"),
                ),
            ),
        ),
        WikiTopic(
            key="zones_stops",
            icon="🛡️",
            title="Buy Zones, Breakouts, Floors & Stops",
            subtitle="Exact rules behind Pullback Buy Zones, Confirmation Entries, Core Thesis Reviews, and Momentum trailing stops.",
            entries=(
                WikiEntry(
                    id="zones_buy_zones",
                    title="Tightened Pullback Buy Zones & Confirmation / Breakout Entries",
                    summary=(
                        "Every stock gets an actionable, width-capped Pullback / Support Buy Zone strictly below or around "
                        "current price—plus an automatic Confirmation / Breakout Entry when below its 50-Day SMA or recovering."
                    ),
                    how_it_works=(
                        f"- **Classic Uptrend (`100 SMA < 50 SMA`):** Anchored at `50-Day SMA` down to `100-Day SMA`, "
                        f"**capped at {CORE_BUY_ZONE_MAX_WIDTH_PCT:.0f}% max width** (`max(100 SMA, 50 SMA × {1 - CORE_BUY_ZONE_MAX_WIDTH_PCT/100:.2f})`) "
                        "so fast-moving stocks never produce overly wide 20%+ bands.\n"
                        f"- **Below-50-SMA Support:** Hugs the structural floor (`review_floor`, typically 200-Day SMA) "
                        f"up to **+{CORE_SUPPORT_ZONE_BAND_PCT:.0f}% above the floor** (`min(live × 0.97, floor × {1 + CORE_SUPPORT_ZONE_BAND_PCT/100:.2f})`).\n"
                        f"- **Early Recovery:** Pullback band between `20 EMA` and `50 SMA` (capped at {CORE_BUY_ZONE_MAX_WIDTH_PCT:.0f}% width).\n"
                        "- **⬆️ Confirmation / Breakout Entry:** Automatically computed when below 50 SMA or in Early Recovery "
                        "(e.g., `Reclaim 50-Day SMA + 1%`, `Clear 100-Day SMA + 1%`, or `20-Day Recovery High + 1%`)."
                    ),
                    example=(
                        "Example 1 (Below 50 SMA): Stock at $229 with 50 SMA = $248 and 200 SMA floor = $181.84 →\n"
                        "⬇️ Pullback / Support Zone = $181.84 – $192.75 (+6% band hugging support).\n"
                        "⬆️ Confirmation / Breakout Entry = $250.48 (Reclaim 50-Day SMA + 1%).\n\n"
                        "Example 2 (Fast Uptrend): Stock at $215 with 50 SMA = $200 and 100 SMA = $150 →\n"
                        "Capped at 10% width: $180.00 – $200.00 (-10% to 50 SMA) instead of $150 – $200."
                    ),
                    tags=("buy zone", "pullback", "support", "confirmation", "breakout", "width cap", "sma"),
                ),
                WikiEntry(
                    id="zones_core_thesis",
                    title="Core Thesis Review, Guardrail Floors & Alert Proximity",
                    summary=(
                        "Core holdings avoid blind stop-outs during normal market selloffs while still catching genuine "
                        "fundamental deterioration or catastrophic drops."
                    ),
                    how_it_works=(
                        "**Market- & Sector-Aware Review Triggers:**\n"
                        f"- **Technical Drawdown (`≥ {CORE_REVIEW_DRAWDOWN_PCT:.0f}%` off 52W High or below 200 SMA):** "
                        f"Only triggers if the stock is genuinely lagging SPY (`≤ {CORE_RS_LAG_TRIGGER_PCT:.0f}%` 20d RS) "
                        "AND not outperforming its sector ETF—suppressing false alarms during broad market dips.\n"
                        f"- **Always-Fire Triggers:** Catastrophic drawdown (`≥ {CORE_CATASTROPHIC_DRAWDOWN_PCT:.0f}%`), "
                        f"fresh Quant Rating `< {CORE_MIN_QUANT_RATING:.1f}`, or Wall Street consensus `< {CORE_MIN_WALL_STREET_RATING:.1f}`.\n"
                        f"- **3-Way Thesis Decision (on Stock Detail):** `🛡️ Intact` (locks guardrail floor, open to adding), "
                        f"`⏸️ Hold & Watch` (locks floor, pauses new capital), or `✂️ Weakened (Exit Plan)`. "
                        f"Locked decisions auto-recheck after **{THESIS_RECHECK_DAYS} days** or immediately if price breaks the guardrail floor.\n"
                        f"- **Alert Proximity:** Core Fidelity alerts only surface in Action Center when price is within "
                        f"`max({CORE_ALERT_PROXIMITY_PCT:.0f}%, {PROXIMITY_ATR_MULTIPLIER:.1f}×ATR)` (max `{CORE_ALERT_PROXIMITY_MAX_PCT:.0f}%`) of the floor."
                    ),
                    example=(
                        "Example: A Core stock at $150 has a 200-SMA floor at $115 (23.3% cushion) and ATR = $4 (1.5×ATR = 4%). "
                        "Since 23.3% > 10%, it stays calmly out of the Action Center as a 'Reference Floor (Awareness)' "
                        "until price comes within 10% ($127.80)."
                    ),
                    tags=("core", "thesis review", "guardrail", "floor", "45 days", "alert proximity", "drawdown"),
                ),
                WikiEntry(
                    id="zones_momentum_stops",
                    title="Conviction-Scaled Momentum Leashes, Profit Ratchets & Auto-Resurface",
                    summary=(
                        "Momentum stops adapt to both volatility (ATR) and your Conviction (1–5), automatically "
                        "tightening into Profit Ratchets as gains grow."
                    ),
                    how_it_works=(
                        "**Conviction-Scaled Leash Multipliers:**\n"
                        "- **High Conviction (`4–5`):** Wide Leash (`2.5× ATR`, suppresses hair-trigger MACD exits).\n"
                        f"- **Standard / Not Rated (`3` or `NULL`):** Standard Leash (`{MOMENTUM_ATR_MULTIPLIER:.1f}× ATR`, base hard stop `{MOMENTUM_BASE_HARD_STOP_PCT:.0f}%`, leveraged `{MOMENTUM_LEVERAGED_HARD_STOP_PCT:.0f}%`).\n"
                        "- **Low Conviction (`1–2`):** Tight Leash (`1.5× ATR`).\n\n"
                        "**Profit Ratchet Tiers (Standard Leash, floored by ATR):**\n"
                        f"- Gain `≥ +{MOMENTUM_TIER1_GAIN_PCT:.0f}%` → 12% trail (min `2.0× ATR`)\n"
                        f"- Gain `≥ +{MOMENTUM_TIER2_GAIN_PCT:.0f}%` → 10% trail (min `2.0× ATR`)\n"
                        f"- Gain `≥ +{MOMENTUM_TIER3_GAIN_PCT:.0f}%` → 8% trail (min `2.0× ATR`)\n\n"
                        f"**Auto-Resurface Rule:** Checking `Order placed at broker` snoozes the alert for **{DEFAULT_REVIEW_SNOOZE_DAYS} days**, "
                        f"but automatically resurfaces early if the active rule changes or the recommended stop moves by `≥ {TRIGGER_CHANGE_THRESHOLD_PCT:.0f}%`."
                    ),
                    example=(
                        "Example: A $100 Momentum stock with ATR = $3.50 (3.5%): Standard leash floor = 2.0 × 3.5% = 7.0% ($93.00). "
                        "If it rallies +45% to $145, Tier 2 Profit Ratchet locks a 10% trail ($130.50). If you check 'Order Placed' at "
                        "$130.50 and the stock climbs to $150 (new stop $135.00, +3.4% move ≥ 2%), Action Center automatically resurfaces it "
                        "so you raise your Fidelity trailing stop."
                    ),
                    tags=("momentum", "leash", "atr", "profit ratchet", "trailing stop", "resurface", "order placed"),
                ),
            ),
        ),
        WikiTopic(
            key="deploy_capital",
            icon="💰",
            title="Deploy Capital & Watchlist Scoring",
            subtitle="Exact 100-point ranking math, quality pruning, breakout chase caps, 2-tranche sizing, and Watchlist overrides.",
            entries=(
                WikiEntry(
                    id="deploy_score_math",
                    title="100-Point Opportunity Score (60 Quality + 40 Price/Entry)",
                    summary=(
                        "Ranks eligible Holdings and Watchlist candidates purely on Company Quality (60 pts) plus "
                        "Price/Entry attractiveness (40 pts) so your next dollar goes to strong setups at great entries."
                    ),
                    how_it_works=(
                        "**Quality Score (0–60 pts):**\n"
                        "- **Composite Quality (`0–38 pts`):** Scales Pass 1 Composite Score (`1.0–5.0`) linearly to `0–38` (neutral `19` if unrated).\n"
                        "- **Relative Strength (`0–12 pts`):** Outperforming SPY + Sector = `12.0` (`10.5` SPY only); In-Line = `6.5–7.5`; Lagging = `2.0–4.0`.\n"
                        "- **Fresh Conviction (`0–10 pts`):** `Score × 2` (`1–5` → `2–10 pts`; neutral `5.0` when Not Rated).\n\n"
                        "**Price / Entry Score (0–40 pts):**\n"
                        "- **Zone / Breakout Position (`0–22 pts`):**\n"
                        "  - *In Pullback Zone:* `16–22 pts` (deeper toward `buy_zone_low` = closer to `22`; custom dip hit = `19`).\n"
                        "  - *Breakout Confirmed:* `16–22 pts` (right at breakout = `22`; decays smoothly toward `16` at edge of chase cap).\n"
                        "  - *Near Entry:* `6–14 pts` (closer to trigger = `14`). *Extended:* `0–5 pts`.\n"
                        "- **Wall Street Target Upside (`0–12 pts`):** Upside clamped to `[-15%, +45%]` mapped linearly to `0–12` (neutral `5` if no target).\n"
                        "- **Technical Posture Bonus (`0–6 pts`):** Pullback Buy Zone `6`, Early Recovery / Breakout `5`, Uptrend `4`, Weak `1`, Extended `0`."
                    ),
                    example=(
                        "Example: Strong compounder (Composite 4.50/5 → 33.3 pts, Outperforming SPY & Sector → 12 pts, "
                        "Conviction Not Rated → 5 pts = 50.3/60 Quality) sitting halfway into its Buy Zone (19 pts), "
                        "with +25% Wall Street upside (8 pts), and Pullback Buy Zone posture (6 pts) = 33.0/40 Price → "
                        "Total Score = 83/100."
                    ),
                    tags=("deploy capital", "score", "quality score", "price score", "60", "40", "ranking", "formula"),
                ),
                WikiEntry(
                    id="deploy_gates_sizing",
                    title="Quality Pruning Gate, Breakout Chase Cap & 2-Tranche Sizing",
                    summary=(
                        "Prevents deploying capital into value traps or chasing extended breakouts, and splits cash into "
                        "two disciplined tranches."
                    ),
                    how_it_works=(
                        f"- **Default Quality Pruning Gate:** Actionable & Near-Entry cards require **Score ≥ {int(DEPLOY_DEFAULT_MIN_SCORE)}/100** "
                        f"AND **Quality ≥ {int(DEPLOY_DEFAULT_MIN_QUALITY)}/60** (value-trap guard). Setups below the cutoff move to the collapsed "
                        "`Below Score / Quality Threshold` drawer.\n"
                        f"- **Patience Callout:** If top Near-Entry leaders outscore your best currently-in-zone stock by `≥ {int(DEPLOY_PATIENCE_GAP_PTS)} pts`, "
                        "a callout suggests waiting with Fidelity alerts instead of forcing capital today.\n"
                        f"- **Breakout Chase Cap:** A breakout stays actionable from `0%` up to **`max({BREAKOUT_CHASE_BASE_PCT:.0f}%, 1×ATR)`** "
                        f"(max `{BREAKOUT_CHASE_MAX_PCT:.0f}%`) above the breakout level. Beyond that, it moves to `Extended`.\n"
                        f"- **Near Entry Window:** `max({NEAR_BUY_ZONE_DEFAULT_PCT:.0f}%, {PROXIMITY_ATR_MULTIPLIER:.1f}×ATR)` (max `{NEAR_BUY_ZONE_MAX_PCT:.0f}%`).\n"
                        "- **2-Tranche Sizing:** Splits selected cash 50% / 50%—Tranche 1 at current entry, Tranche 2 reserved near support low (or breakout retest)."
                    ),
                    example=(
                        "Example: With $5,000 cash on a $100 stock inside a $95–$102 Buy Zone:\n"
                        "Tranche 1 (50% = $2,500): ~25 shares @ ~$100 now · Tranche 2 (50% = $2,500): reserve ~26 shares near $95."
                    ),
                    tags=("pruning", "value trap", "chase cap", "tranche", "sizing", "patience", "breakout"),
                ),
                WikiEntry(
                    id="deploy_watchlist_overrides",
                    title="Watchlist Manual Overrides, 2.0% Proximity Rule & Zero Overlap",
                    summary=(
                        "Watchlist cards let you customize Pullback or Breakout targets without overwriting TPE's "
                        "automatic math or creating duplicate entries on Deploy Capital."
                    ),
                    how_it_works=(
                        "- **Separate Nullable Overrides:** Editing targets on the `⭐ Watchlist` tab saves `custom_buy_target` "
                        "and/or `custom_breakout_target` in `user_target_watchlists`. Clicking **↩️ Reset Auto** clears them back to `NULL`.\n"
                        f"- **{MANUAL_TARGET_PROXIMITY_PCT:.1f}% Proximity Notice:** If a manual target falls inside TPE's auto Buy Zone or "
                        f"within **{MANUAL_TARGET_PROXIMITY_PCT:.1f}%** of TPE's auto Pullback/Breakout level, the Watchlist card displays an amber banner "
                        "noting the overlap so you can reset to Auto if desired.\n"
                        "- **Zero-Overlap Portfolio + Watchlist Rule:**\n"
                        "  - *Portfolio Only:* Evaluated once on TPE automatic targets.\n"
                        "  - *Watchlist Only:* Evaluated once on manual override (if set) else TPE automatic.\n"
                        f"  - *In Both Portfolio & Watchlist:* Portfolio evaluates on TPE auto targets, PLUS a separate `⭐ Watchlist · Custom Target` "
                        f"card evaluates **strictly on any non-overlapping (> {MANUAL_TARGET_PROXIMITY_PCT:.1f}% away) manual target(s)**."
                    ),
                    example=(
                        "Example: You own NVDA (TPE auto Buy Zone $120–$130) and also watch it with a deep manual Pullback "
                        "Target of $110 (8.3% below $120). Deploy Capital evaluates NVDA once as a Core Holding ($120–$130) "
                        "and once as Watchlist · Custom ($110). If you instead typed $129 (inside $120–$130), no duplicate card is spawned."
                    ),
                    tags=("watchlist", "custom target", "override", "proximity", "2%", "overlap", "in portfolio"),
                ),
            ),
        ),
        WikiTopic(
            key="tqqq",
            icon="📊",
            title="TQQQ Manager Strategy",
            subtitle="QQQ-driven 3-tier exposure rules, independent ADX trend gate, and same-day 3× buffer projections.",
            entries=(
                WikiEntry(
                    id="tqqq_tiers",
                    title="3-Tier Exposure Model (45-Day & 235-Day QQQ EMAs)",
                    summary=(
                        "Uses QQQ (not TQQQ, which suffers leverage decay) to set target TQQQ portfolio exposure across "
                        "three unambiguous states."
                    ),
                    how_it_works=(
                        f"- **🟢 Bullish (100% Target Exposure — 2/2 signals):** `QQQ > {FAST_EMA_PERIOD}-Day EMA` AND `QQQ > {SLOW_EMA_PERIOD}-Day EMA`.\n"
                        f"- **🟡 Cautiously Optimistic (50% Target Exposure — 1/2 signals):** `QQQ` is above **one** EMA and below the other.\n"
                        f"- **🔴 Bearish (0% Target Exposure / Cash — 0/2 signals):** `QQQ < {FAST_EMA_PERIOD}-Day EMA` AND `QQQ < {SLOW_EMA_PERIOD}-Day EMA`."
                    ),
                    example=(
                        "Example: QQQ trades at $515, 45-Day EMA = $522, 235-Day EMA = $485 → QQQ is below the 45 EMA "
                        "but above the 235 EMA (1/2 signals) → 🟡 Cautiously Optimistic (50% Target Exposure)."
                    ),
                    tags=("tqqq", "qqq", "ema", "45", "235", "exposure", "bullish", "bearish"),
                ),
                WikiEntry(
                    id="tqqq_adx_buffers",
                    title="Independent ADX > 25 Buy Gate & 5% Downside Buffers",
                    summary=(
                        "Filters out choppy, whipsaw sideways markets before buying TQQQ, while never blocking "
                        "protective exits in a Bearish breakdown."
                    ),
                    how_it_works=(
                        f"- **Buy Gate (`{ADX_PERIOD}-Day Wilder ADX > {ADX_THRESHOLD:.0f}`):**\n"
                        f"  - When exposure calls for buying/adding (50% or 100%) AND `ADX > {ADX_THRESHOLD:.0f}` → **✅ Buy Allowed** (strong trend).\n"
                        f"  - When `ADX ≤ {ADX_THRESHOLD:.0f}` → **⏸️ Wait / Hold** (choppy sideways market; avoid leverage decay whipsaws).\n"
                        "  - **Bearish Override:** When 0/2 EMAs are active (**🔴 Bearish 0%**), the ADX gate is **bypassed** so protective exits execute immediately.\n"
                        f"- **Same-Day ~{int(LEVERAGE_MULTIPLIER)}× TQQQ Projection & {buf_pct}% Buffers:** Translates QQQ's exact EMA distance into "
                        f"an intraday ~{int(LEVERAGE_MULTIPLIER)}× TQQQ equivalent price plus a `{buf_pct}%` downside buffer for setting Fidelity alerts."
                    ),
                    example=(
                        "Example: QQQ is at $500 and its 45-Day EMA is $490 (-2.0% lower). For TQQQ at $80, the same-day ~3× "
                        "projection is $80 × (1 − 3 × 0.02) = $75.20, and the -5% buffer alert level is $75.20 × 0.95 = $71.44 "
                        "(valid intraday only, resets daily)."
                    ),
                    tags=("adx", "buy gate", "25", "buffer", "5%", "3x", "tqqq", "ndx"),
                ),
            ),
        ),
        WikiTopic(
            key="guardrails",
            icon="🚨",
            title="Security & Tax-Trap Guardrails",
            subtitle="Live 3-tier classification rules synced directly from security_guardrails.py.",
            entries=_build_guardrail_entries(),
        ),
        WikiTopic(
            key="data_freshness",
            icon="⏱️",
            title="Data Freshness, Caching & Uploads",
            subtitle="All TTL windows, rate-limit protections, CSV override rules, and symbol mappings.",
            entries=(
                WikiEntry(
                    id="freshness_ttl_matrix",
                    title="Cache Lifetimes & Fail-Closed Expiration Table",
                    summary=(
                        "Every external feed uses a deliberate TTL so pages stay fast without violating Yahoo Finance "
                        "rate limits or displaying silently stale data."
                    ),
                    how_it_works=(
                        f"- **Live Quotes (`ticker_prices_live`):** **{DEFAULT_MAX_AGE_MINUTES} minutes** (fail-closed; `🔄 Refresh Data` pulls live immediately).\n"
                        f"- **Seeking Alpha Quant Ratings (`ticker_quant_ratings`):** **{QUANT_RATING_MAX_AGE_DAYS} days** (fail-closed; expired ratings are hidden globally).\n"
                        f"- **Yahoo Fundamentals & Targets (`ticker_fundamentals_cache`):** **{DEFAULT_FUNDAMENTALS_TTL_HOURS} hours** "
                        f"(shared Postgres cache; capped at **{MAX_UNCACHED_BATCH}** uncached tickers per batch click; **{MANUAL_REFRESH_COOLDOWN_MINUTES}-min** Stock Detail manual cooldown; never busted by Refresh Prices).\n"
                        f"- **S&P 500 Market Breadth (`market_breadth_snapshots` / `daily`):** **{BREADTH_MAX_STALE_TRADING_DAYS} US trading days** "
                        f"(business-day aware in ET so weekends stay fresh; **{BREADTH_SCAN_COOLDOWN_MINUTES}-min** scan cooldown; aborts fail-closed if `< {BREADTH_MIN_CONSTITUENTS}` constituents return data; stores **{BREADTH_HISTORY_DAYS}+** days for charting).\n"
                        "- **Daily 2-Year OHLCV & Market Regime (`session_cache.py`):** Cached once per Eastern trading day in `st.session_state` and shared across Dashboard, Action Center, Portfolio, Stock Detail, and Deploy Capital.\n"
                        f"- **User Decisions:** Personal Conviction expires after **{CONVICTION_MAX_AGE_DAYS} days**; Core Thesis locks re-evaluate after **{THESIS_RECHECK_DAYS} days**."
                    ),
                    example=(
                        "Example: A Market Breadth scan run on Friday at 4:15 PM ET remains fresh on Saturday, Sunday, "
                        "Monday, and Tuesday (≤ 2 trading days elapsed), and automatically marks Stale on Wednesday morning."
                    ),
                    tags=("ttl", "cache", "freshness", "stale", "cooldown", "48h", "7 days", "15 min", "fail-closed"),
                ),
                WikiEntry(
                    id="freshness_csv_mappings",
                    title="Fidelity CSV Uploads & Global Symbol Mappings",
                    summary=(
                        "How portfolio CSV uploads update your holdings and how broker ticker formatting quirks "
                        "are translated for Yahoo Finance."
                    ),
                    how_it_works=(
                        "- **State Override Model:** Uploading a Fidelity Trader Plus CSV replaces all positions for the accounts "
                        "included in the file. If a previously stored account has 0 holdings in the new CSV, Uploads shows an "
                        "explicit missing-account warning listing that account before wiping it.\n"
                        "- **Asset Classification:** Automatically separates rows into `EQUITY`, `CASH` (SPAXX/FCASH/etc., feeding "
                        "Deploy Capital cash balances), and `OPTION` contracts.\n"
                        "- **Seeking Alpha `.xlsx` Uploads:** Global upsert-only persistence (omitted symbols keep prior fresh ratings until "
                        f"they expire at {QUANT_RATING_MAX_AGE_DAYS} days). Seeking Alpha's static `Price` column is intentionally never stored.\n"
                        "- **Global Symbol Mappings (Settings):** Admins map broker-formatted symbols that Yahoo doesn't recognize "
                        "(e.g., Fidelity `BRK/B` → Yahoo `BRK-B`), with live diagnostics highlighting any failing holding automatically."
                    ),
                    example=(
                        "Example: Fidelity exports Berkshire Hathaway Class B as `BRK/B`, which fails on Yahoo Finance. "
                        "Adding a single `Fidelity: BRK/B → BRK-B` mapping in Settings resolves live quotes, charts, and "
                        "Quant Ratings across every page."
                    ),
                    tags=("csv", "fidelity", "upload", "symbol mapping", "brk/b", "quant", "xlsx", "settings"),
                ),
            ),
        ),
    )


def get_glossary_items() -> Tuple[GlossaryItem, ...]:
    """Return an A-Z quick-lookup glossary of trading and platform terms."""
    items = [
        GlossaryItem("ADX (Average Directional Index)", "Technicals", "14-day Wilder indicator measuring trend strength (not direction). Above 25 signals a strong trend; below 25 signals choppy sideways action."),
        GlossaryItem("ATR (Average True Range)", "Technicals", "14-day Wilder measure of a stock's average daily dollar price swing. Used to scale Momentum stops, alert proximity windows, and breakout chase caps to each stock's volatility."),
        GlossaryItem("BDC (Business Development Company)", "Guardrails", "Publicly traded middle-market lender paying high dividends that are typically taxed as non-qualified ordinary income (Tier 3 badge)."),
        GlossaryItem("Breakout / Confirmation Entry", "Entries", "An entry trigger above current price (e.g., Reclaim 50-Day SMA + 1%) confirming buyers have regained control on a recovering or below-50-SMA stock."),
        GlossaryItem("Breakout Chase Cap", "Deploy Capital", f"Maximum distance above a Breakout Entry (max({BREAKOUT_CHASE_BASE_PCT:.0f}%, 1×ATR), capped at {BREAKOUT_CHASE_MAX_PCT:.0f}%) where a breakout remains actionable before turning Extended."),
        GlossaryItem("Buy Zone (Pullback / Support)", "Entries", f"Width-capped support band below or near current price (≤ {CORE_BUY_ZONE_MAX_WIDTH_PCT:.0f}% wide in uptrends; ≤ {CORE_SUPPORT_ZONE_BAND_PCT:.0f}% above floor below 50 SMA) for scaling into dips."),
        GlossaryItem("Closing Range Position", "Market Breadth", "Where SPY finished within today's High–Low range: (Close − Low) / (High − Low). ≥ 70% indicates strong buying into the close; ≤ 30% indicates fading."),
        GlossaryItem("Composite Quality Score", "Portfolio", "Pass 1 weighted 1.0–5.0 quality score blending Quant Rating (40%), Analyst Consensus (25%), SA Factor Health (15%), and RS/200-SMA Health (20%)."),
        GlossaryItem("Conviction (1–5)", "Portfolio", f"Optional personal rating expiring automatically after {CONVICTION_MAX_AGE_DAYS} days. Scales Momentum leash width (1.5× / 2.0× / 2.5× ATR) and adds up to 10 pts in Deploy Capital."),
        GlossaryItem("Divergence Warning", "Portfolio", "Anti-echo-chamber alert triggered when High personal Conviction (4–5) conflicts with a Weak Pass 1 score or Falling Knife price action."),
        GlossaryItem("Do Not Trade Bucket", "Portfolio", "Quiet holding bucket for Wheel Strategy shares or untouchable multi-year positions—zero stops, zero triggers, excluded from Action Center."),
        GlossaryItem("EMA (Exponential Moving Average)", "Technicals", "Moving average that weights recent trading days more heavily than older days (used for 20 EMA, QQQ 45/235 EMAs, and McClellan EMAs)."),
        GlossaryItem("Fail-Closed", "Data Integrity", "Design rule where stale, expired, or failed external data renders as Unavailable/— rather than silently displaying outdated numbers."),
        GlossaryItem("Falling Knife", "Technicals", f"Active present-tense freefall below both 20 EMA & 50 SMA with steep falling 50 SMA (< {FALLING_KNIFE_SLOPE_PCT:.0f}%/10d) or RSI < {FALLING_KNIFE_RSI:.0f}; suppresses buy signals."),
        GlossaryItem("K-1 (Schedule K-1)", "Guardrails", "Partnership tax form issued by MLPs and commodity LPs (Tier 1 Tax Trap)—often arrives late in tax season and can trigger UBTI inside IRAs."),
        GlossaryItem("MACD", "Technicals", "12/26/9 Moving Average Convergence Divergence momentum indicator; bullish when MACD Line ≥ Signal Line."),
        GlossaryItem("McClellan Oscillator", "Market Breadth", "Internal breadth momentum indicator equal to the 19-day EMA (α=0.10) minus 39-day EMA (α=0.05) of S&P 500 RANA."),
        GlossaryItem("PFIC (Passive Foreign Investment Co.)", "Guardrails", "Foreign-domiciled pooled funds (e.g., UCITS ETFs) subject to punitive IRS Form 8621 taxation for US investors (Tier 1 Tax Trap)."),
        GlossaryItem("Profit Ratchet", "Momentum", f"Automatic tightening of Momentum trailing stops at +{MOMENTUM_TIER1_GAIN_PCT:.0f}% (12%), +{MOMENTUM_TIER2_GAIN_PCT:.0f}% (10%), and +{MOMENTUM_TIER3_GAIN_PCT:.0f}% (8%) gains (floored by ATR)."),
        GlossaryItem("Quant Rating", "Seeking Alpha", f"Seeking Alpha's 1.00–5.00 quantitative stock/ETF rating (> {QUANT_BUY_THRESHOLD:.1f} Buy, {QUANT_SELL_THRESHOLD:.1f}–{QUANT_BUY_THRESHOLD:.1f} Hold, < {QUANT_SELL_THRESHOLD:.1f} Sell); expires after {QUANT_RATING_MAX_AGE_DAYS} days."),
        GlossaryItem("RANA (Ratio-Adjusted Net Advances)", "Market Breadth", "Daily S&P 500 breadth score: ((Advances − Declines) / (Advances + Declines)) × 1000. Readings ≥ +600 mark a strong breadth thrust."),
        GlossaryItem("Recovery Confidence Score", "Market Breadth", f"0–100 bottom-detection score across 7 checks; stays on Standby in calm bull markets and activates when SPY < 50 SMA, VIX ≥ {RECOVERY_VIX_THRESHOLD:.0f}, or 10d Oscillator ≤ {OSCILLATOR_OVERSOLD:+.0f}%."),
        GlossaryItem("REIT (Real Estate Investment Trust)", "Guardrails", "Real estate trust paying mostly non-qualified ordinary dividends (Tier 3 badge; typically better held in Roth/IRA accounts)."),
        GlossaryItem("ROC (Return of Capital)", "Guardrails", "Distributions common in high-yield option-income ETFs (Tier 2 Caution) that can erode NAV and reduce cost basis over time."),
        GlossaryItem("RS (Relative Strength)", "Portfolio", f"Stock's 20-day or 60-day return minus SPY (or its SPDR Sector ETF). ≥ {RS_OUTPERFORM_THRESHOLD_PCT:+.0f}% = Outperforming; ≤ {RS_LAG_THRESHOLD_PCT:+.0f}% = Lagging."),
        GlossaryItem("RSI (Relative Strength Index)", "Technicals", "14-day Wilder momentum oscillator (0–100). > 75 signals overbought stretch; < 30 signals oversold selling pressure."),
        GlossaryItem("RVOL (Time-of-Day Relative Volume)", "Market Breadth", f"SPY's cumulative intraday volume up to the current ET minute divided by its 20-day average at the same time of day (≥ {RVOL_HIGH_THRESHOLD:.1f}x Institutional; < {RVOL_LOW_THRESHOLD:.1f}x Low Drift)."),
        GlossaryItem("S&P Short-Range Oscillator", "Market Breadth", f"MarketEdge/Cramer Proxy % blending 80% 10/14/21-day S&P breadth and 20% self-centering SPY RSI (≤ {OSCILLATOR_OVERSOLD:+.0f}% Oversold; ≥ {OSCILLATOR_OVERBOUGHT:+.0f}% Overbought)."),
        GlossaryItem("SMA (Simple Moving Average)", "Technicals", "Equal-weighted average closing price over N trading days (50-Day, 100-Day, and 200-Day SMAs anchor trends and support floors)."),
        GlossaryItem("Tranche", "Deploy Capital", "Splitting a planned cash purchase into two 50% halves—Tranche 1 at initial entry and Tranche 2 reserved near deeper support or a breakout retest."),
        GlossaryItem("VIX", "Market Regime", "CBOE Volatility Index measuring 30-day expected S&P 500 volatility (< 18 Calm, 18–25 Watchful, ≥ 25 Elevated)."),
    ]
    items.sort(key=lambda x: x.term.lower())
    return tuple(items)


def get_topic_map() -> Dict[str, WikiTopic]:
    """Return `{topic.key: WikiTopic}` lookup map."""
    return {t.key: t for t in get_wiki_topics()}


def search_wiki(query: str) -> Tuple[List[Tuple[WikiTopic, WikiEntry]], List[GlossaryItem]]:
    """
    Case-insensitive search across all Wiki entries (title, summary, formula,
    worked example, tags) and A-Z Glossary definitions.
    """
    q = (query or "").strip().lower()
    if not q:
        return [], []

    tokens = [tok for tok in q.split() if tok]
    matched_entries: List[Tuple[WikiTopic, WikiEntry]] = []
    for topic in get_wiki_topics():
        for entry in topic.entries:
            haystack = " ".join(
                [
                    topic.title,
                    entry.title,
                    entry.summary,
                    entry.how_it_works,
                    entry.example or "",
                    " ".join(entry.tags),
                ]
            ).lower()
            if all(tok in haystack for tok in tokens):
                matched_entries.append((topic, entry))

    matched_glossary: List[GlossaryItem] = []
    for item in get_glossary_items():
        haystack = f"{item.term} {item.category} {item.definition}".lower()
        if all(tok in haystack for tok in tokens):
            matched_glossary.append(item)

    return matched_entries, matched_glossary
