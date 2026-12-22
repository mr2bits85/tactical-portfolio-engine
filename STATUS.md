# Tactical Portfolio Engine - Development Status

## Project Philosophy: Signal vs. Noise
The previous iteration of this app was over-engineered. We are doing a "Soft Reset" of the frontend and logic layers while preserving the GCP/Cloud SQL infrastructure. 
**Core Mandates:**
1. **No Caching Nightmares:** All prices must display a visible "Last Fetched" timestamp.
2. **Simple Uploads:** Uploading a CSV wipes the old portfolio state and becomes the new "Single Source of Truth." No complex transaction math.
3. **Admin First:** The primary developer account must have Admin access to fix mappings globally.

---

## Phase 1: The Purge & Admin Access
- [x] **Step 1: Clean the UI Slate.** Delete all broken UI placeholders on the TQQQ, Core, and Momentum pages. Strip the app down to a basic navigation sidebar.
- [x] **Step 2: Fix Admin Access.** Modify the database or the `get_current_user()` logic so the primary developer email is recognized as `role='admin'`. Ensure the Settings page is accessible.
- [x] **Step 3: Global Symbol Mapping.** Build a simple UI on the Settings page to add/edit/delete ticker mappings (e.g., `BRK/B` to `BRK-B`). 

## Phase 2: Data Foundations & Uploads
- [x] **Step 1: Reliable Market Data.** Rip out unreliable cached `yfinance` calls. Implement a strict on-demand fetcher that returns a price and a `timestamp`. Ensure this timestamp is rendered in the UI anywhere a price is shown.
- [~] **Step 2: Tastytrade API Prep *(Deferred / Out of Scope for MVP)*.** Scaffold the connection utilities for the Tastytrade API to replace `yfinance`.
- [x] **Step 3: Fidelity CSV Upload.** Rebuild the upload manager. Logic: Read CSV -> Wipe current holdings for user -> Insert new holdings. 
- [x] **Step 4: Quant Ratings Upload.** Build a unified uploader (`pages/2_Uploads.py`) for Seeking Alpha Quant Ratings (`.xlsx` Stocks, ETFs, and Watchlists) with chunked upsert-only persistence.
- [x] **Step 5: Quant Freshness.** Add configurable 7-day fail-closed logic (`QUANT_RATING_MAX_AGE_DAYS = 7`) to globally discard/ignore expired Quant Ratings across UI and calculations.

## Phase 3: TQQQ Manager (MVP)
- [x] **Step 1: Indicators.** Calculate QQQ current price, 45-day EMA, 235-day EMA, and 14-day Wilder ADX (strict threshold of 25) via `tqqq_service.py`.
- [x] **Step 2: Dashboard UI.** Build a clean dashboard (`pages/3_TQQQ_Manager.py`) displaying all 4 metrics, Broker Trigger & 5% Buffer Reference (QQQ + same-day TQQQ), 1-year Altair charts, and user TQQQ holdings.
- [x] **Step 3: Action Logic.** Display explicit 3-tier Exposure State (Bullish 100%, Cautiously Optimistic 50%, Bearish 0%) and independent ADX > 25 Buy Gate (bypassed for Bearish protective exits).

## Phase 4: Core vs. Momentum
- [x] **Step 1: Portfolio Segmentation.** Update the UI (`pages/1_Portfolio.py`) to assign and segment holdings into "Core" (long leash) vs. "Momentum" (shorter leash), persisted per user in `user_ticker_settings`.
- [x] **Step 2: Core View.** Build the card-based Core dashboard showing live price (ET), daily performance, Quant Rating (< 7 days old), Buy/Trim/Review zones, CSV Earnings Date, Health Score placeholder, and persistent Review/Hide tracking.
- [x] **Step 3: Momentum View.** Build the card-based Momentum dashboard (`pages/1_Portfolio.py`) with ATR-floored scaled trailing stops, MACD exhaustion, Falling Knife filter, and present-tense downside plans.
- [x] **Step 4: Trigger Tracking.** Add a persistent "Order placed at broker" checkbox on Momentum cards (`recommendation_actions`) with automatic resurfacing when rules change, stops shift ≥ 2%, or 7 days elapse.

## Next Session: MVP Polish & Refinements (Part 1 Complete)
- [x] **Smart CSV Upload Warnings (`pages/2_Uploads.py`):**
  - Suppresses wipe/replace warnings on first-time and normal uploads; shows the explicit missing-account warning and list of empty accounts only when previously saved accounts have 0 holdings in the uploaded CSV.
- [x] **Symbol Mapping Guidance (`pages/5_Settings.py`):**
  - Surfaces failing/unmapped portfolio symbols directly on **Settings → Symbol Mappings** showing both the failing Portfolio Symbol (`Raw Symbol`) and current invalid Yahoo lookup (`Provider Symbol`), with 1-click form pre-fill and clear guidance.
- [x] **Status Grouping & Clickable Summary Cards (`pages/1_Portfolio.py`):**
  - Groups holdings strictly by status under clear headings and converts top count summaries into clickable filter buttons (`All Active`, `Urgent/Review`, `Buy/Trim or Profit Ratchet`, `On Track/Active Protection`, `Reviewed/Orders Placed`).
- [x] **Dedicated Stock Detail Page (`pages/6_Stock_Detail.py`):**
  - Clickable from Portfolio cards/tables and Dashboard: all Seeking Alpha ratings (fail-closed `< 7d`), interactive 1-year Price + toggleable Moving Averages chart, full calculated technicals (`MACD`, `ATR`, `RSI`, `ADX`, SMAs, 52W High), per-account position table, and per-user personal **Notes** (`user_ticker_settings.notes`).
- [~] **Bucket Naming & Small Long-Term / Speculative Positions *(Deferred for now)*:**
  - Keeping Core & Momentum for now; revisit an optional long-term small/speculative bucket later if needed.

## Upcoming: Part 2 & Part 3 Enhancements
- [x] **Part 2 — 3-Pass Decision Engine, Multi-Account Execution & Market Context:**
  - Refactored into Pass 1 (Quality / Quant / `RS vs. SPY` / Expiring 30-day User Conviction with `⚡ Conviction vs. Market Divergence` anti-echo-chamber warning) → Pass 2 (Technical Posture & explicit dollar `Bounce / Trim Target` + Buy/Floor Zones) → Pass 3 (Per-Account Execution & independent per-account `ORDER_PLACED` tracking via `recommendation_actions.account_id` + auto-inferred `brokerage_accounts.tax_treatment`).
  - Added lightweight **Market Regime Context Strip** (`SPY`, `IWM`, `^VIX`) on Portfolio and live **Pass 1/2 Readout + 30-day Expiring Conviction control** on Stock Detail (`pages/6_Stock_Detail.py`).
- [x] **Bundle A — Strategy Engine Fixes, UX Polish & Action Center (`f2b8d6e74a06`):**
  - Fixed lagging "Falling Knife" blind spot (requires present-tense freefall below 20 EMA & 50 SMA) and added **`🔄 Early Recovery`** posture + `🟢 Strong (Recovering)` Pass 1 recognition.
  - Enforced strictly below-price **Present-Tense Guardrail Floors**, **Bracketed Recovery Add Zones** (`⬇️ Pullback Add` + `⬆️ Confirmation Add`), and explicit **Core Thesis Decisions** (`🛡️ Thesis Intact` with auto-retrigger guardrail & 45-day live re-evaluation, or `✂️ Exit / Trim Plan`).
  - UX fixes: 2-step CSV upload (`pages/2_Uploads.py`), bulk conviction assignment & explicit **`— Not Rated`** (`NULL`) default (`pages/1_Portfolio.py`, `pages/6_Stock_Detail.py`), and fixed Stock Detail search hijacking by removing the redundant holdings dropdown.
  - Built new **🎯 Action Center & After-Hours Gameplan** page (`pages/0_Action_Center.py`) backed by `user_gameplan_items` + unified Core/Momentum/TQQQ outstanding actions queue.
- [x] **Bundle B — Expanded Seeking Alpha Data, Cached `yfinance` Enrichment & Tax-Trap Guardrails (`a3c9e7f85b07`):**
  - Expanded `quant_ratings_service.py` to ingest Seeking Alpha Factor Grades (`Valuation`, `Growth`, `Profitability`, `Momentum`, `EPS Rev.`, ETF grades), Dividends & Payout Ratio (dynamically computing live forward yield against `yfinance` live price), `Market Cap`/`AUM`, `Sector & Industry`, `Asset Class & Sub-class`, optional Ownership flow, and transiently derived `sa_target_price` (rejecting `-100%` bugs and extreme outliers; never storing SA `Price`).
  - Built shared 48-hour rate-limited `fundamentals_service.py` (`ticker_fundamentals_cache`, `0.25s` pacing, 15-symbol batch cap, 5-min Stock Detail manual refresh cooldown, never busted by Refresh Prices).
  - Built 3-tier `security_guardrails.py` classifier (Tier 1 MLPs / K-1 Commodity LPs / Foreign UCITS PFICs; Tier 2 Option-Income ROC / Foreign OTC `$50` fee / Micro-Caps; Tier 3 **⚡ Leveraged ETFs**, REITs, BDCs, Royalty Trusts, ADRs, 1099 MLP ETFs) + Admin Overrides (`security_flag_overrides`) on Settings.
  - Upgraded **Stock Detail** (`pages/6_Stock_Detail.py`), rebuilt **🔍 Discovery** (`pages/4_Discovery.py`) with instant Postgres screening + per-tier guardrail toggles + capped Top-15 live enrichment, and added guardrail/tax-location pills to **Portfolio** (`pages/1_Portfolio.py`).
- [x] **Bundle C — Strategy Logic Calibration, Multi-Signal Pass 1 & `🔒 Do Not Trade` Bucket:**
  - Added **`🔒 Do Not Trade`** bucket (`BUCKET_DO_NOT_TRADE`) across Portfolio Inbox, Bulk Manage, Stock Detail, and a dedicated quiet Portfolio tab (zero stops/triggers, excluded from Action Center and daily OHLCV fetches) for Wheel Strategy and multi-year untouchable holds.
  - Added **SPDR Sector ETF Relative Strength** (`XLK`–`XLC`) fetched once per Eastern day alongside `SPY`/`IWM`/`^VIX` and upgraded **Pass 1** into a fail-closed weighted **Multi-Signal Quality Scorecard** (40% Quant + 25% Wall Street & SA Analyst Consensus + 15% SA Factor Health + 20% RS vs SPY/Sector & 200 SMA).
  - Upgraded **Core Thesis Review** triggers to be **market- & sector-aware** (technical `-25%` drawdown / below-200-SMA triggers suppress false alarms during broad market selloffs unless lagging SPY & not outperforming sector; catastrophic `-35%+` and fundamental downgrades always fire).
  - Implemented **Conviction-Scaled Momentum Leashes** (High Conviction `4–5` Wide `2.5× ATR` no MACD hair-trigger; Neutral/Not Rated Standard `2.0× ATR`; Low Conviction `1–2` Tight `1.5× ATR`) and decisive 50-SMA breakdown filtering.
  - Renamed Core/Momentum card bottom plans to **`🛡️ Existing Shares Plan`** and **`➕ Adding Capital Plan`** with natural present-tense bracket copy when Thesis Intact is confirmed.
- [x] **Part 3 — Market Breadth Oscillator & Regime Integration:**
  - [x] **Schema & Dependencies (`b4d0f8a96c08`):** Add `lxml>=5.0.0` to `requirements.txt` and create `market_breadth_snapshots` + `market_breadth_daily` Postgres tables via Alembic migration.
  - [x] **Breadth Engine (`market_breadth_service.py`):** 1-year S&P 500 chunked scan (`pd.read_html` Wikipedia + static fallback), self-centering S&P Short-Range Oscillator (`-4%`/`+4%`), McClellan Oscillator + Advances/Declines (RANA), `% > 50-Day` & `% > 200-Day SMA`, SPY Time-of-Day RVOL & Closing Range Position, Contextual Recovery Confidence Score (0–100 & 7 checks; standby unless `SPY < 50 SMA`, `VIX ≥ 20`, or 10d Oscillator `≤ -4%`), 15-min scan cooldown, and 2-trading-day fail-closed staleness.
  - [x] **UI Integration (`app.py`, `pages/1_Portfolio.py`, `pages/7_Deploy_Capital.py`, `ui_components.py`):** Expanded 6-card Market Regime Strip (0 API calls on page load), `🔄 Run Breadth Scan` button on Home Dashboard (and on Portfolio when missing/stale), collapsible **📊 Market Breadth Deep Dive** (stacked 2-panel Oscillator + McClellan Altair chart + `% > 50-Day SMA` toggle + contextual Recovery Scorecard), and Deploy Capital extreme Oscillator context banners.
  - [x] **Housekeeping & Unit Tests:** Delete unused `pages/_2_Resolution_Center.py` (and remove sidebar link) and standalone `Oscillator/main.py`; add full offline pytest suite (`tests/test_market_breadth.py`).
- [x] **Part 3A — Watchlist Hub, Dual Entry Targets & Tightened Buy Zones (`c5e1a9b07d09`):**
  - [x] **Schema (`c5e1a9b07d09`):** Add nullable `custom_breakout_target` column to `user_target_watchlists` + `update_watchlist_targets` / `get_user_watchlist_targets` service helpers.
  - [x] **Tightened Buy Zones & Dual Entry Engine (`portfolio_strategy_service.py`):** Cap below-50-SMA support zones at `review_floor` to `+6%` and `100 SMA–50 SMA` / Early Recovery zones at `10%` max width; track `⬆️ Breakout Confirmed` (with `+5%` / `1×ATR` chase cap) and `⬆️ Near Breakout` alongside Pullback entries; add `2.0%` manual-vs-auto proximity check and zero-overlap `manual_targets_only` evaluation for stocks in both Portfolio and Watchlist.
  - [x] **Deploy Capital & Card-Based Watchlist Tab (`pages/7_Deploy_Capital.py`, `app.py`, `assets/style.css`):** Symbol-only Add-to-Watchlist form, stateful 2-tab layout (`💰 Deploy Capital` + `⭐ Watchlist (N)`), Portfolio-style Watchlist cards (Alphabetical default + Most Actionable sort toggle) with `💼 In Portfolio` tag, inline Pullback/Breakout target editing & `Reset to Auto`, `2.0%` proximity warning banner, inline `Remove` button, and removal of old delete buttons from Extended/Waiting drawer.
  - [x] **Unit Tests:** Expand `tests/test_portfolio_strategy.py` covering tightened zone caps, Breakout tracking & chase cap, target persistence/resets, `2.0%` proximity checks, and zero-overlap evaluation.
- [x] **Part 3C — In-App Guide & Wiki Reference Hub:**
  - [x] **Live-Synced Content Engine (`wiki_content.py`):** Structured 8-topic reference hub + A–Z Glossary importing real thresholds/guardrails live from the engine, complete with worked numerical examples and global search.
  - [x] **Wiki Page & Contextual Navigation (`pages/8_Guide_Wiki.py`, `ui_components.py`, `assets/style.css`, all 9 pages):** Dedicated searchable `📖 Guide & Wiki` page, sidebar entry, and 1-click contextual `📖 Guide` deep-link buttons across every page.
  - [x] **Unit Tests (`tests/test_wiki_content.py`):** Automated checks for topic coverage, live-constant sync, complete `FLAG_METADATA` guardrail coverage, and search accuracy.
- [ ] **Part 3B (Follow-up) — Deploy Capital Layer 2 (Portfolio Fit / Diversification):** Layer diversification & position-sizing fit on top of Deploy Capital Layer 1 (`pages/7_Deploy_Capital.py`).

## Phase 5: Options Strategy Engine (Planned — Staged Rollout)
*Architecture: Fidelity CSV remains the single source of truth for open option & stock holdings; Tastytrade API (funded account, OAuth2 Client Secret + Personal Grant Refresh Token) serves strictly as the market data, IVR, and DXLink Greeks provider—cached in Postgres with fail-closed Eastern Time timestamps.*
- [x] **Phase 5A — Tastytrade Data Engine, Black-Scholes Pricing & Area 1 (`⚡ Options` → Current Holdings) (`d6f2b0c18e10`):**
  - [x] **Tastytrade OAuth2 Client & Secrets (`tastytrade_client.py`):** Direct `requests` + `websockets` client reading `TASTYTRADE_CLIENT_SECRET` + `TASTYTRADE_REFRESH_TOKEN` via `.streamlit/secrets.toml` locally and Cloud Run Secret Manager in production (mandatory `User-Agent`, automatic 15-min token refresh, `401` retry, and Admin **🔌 Test Tastytrade Connection** in Settings).
  - [x] **Symbol Resolver, Schema & Market-Hours Cache (`d6f2b0c18e10`, `options_data_service.py`):** Deterministic Fidelity compact → 21-char OCC → DXLink streamer resolver; extended `option_instruments` + added `underlying_option_metrics`; market-hours-aware freshness (`15 min` intraday, `Last Close` preserved overnight/weekends) + `last_good_mark` zero-wipe protection + `AdjustedOptionDefinitions` overrides.
  - [x] **Black-Scholes-Merton & Smart Pricing (`options_pricing.py`):** Zero-dependency `math.erf` Theoretical price & fallback Greeks, dynamic 3-tier bid-ask spread badges (`Tight` / `Normal` / `Wide`), Smart Mid vs. `Market Exit (Bid for long/Ask for short)` toggle, explicit `[Source]` pills, and non-blocking anomaly flags (`Below Parity`, `Quote Anomaly`, `Rich`/`Cheap vs Theo`).
  - [x] **Live Quotes, REST/DXLink Greeks & IVR:** Batched REST `GET /market-data/by-type` (Bid/Ask/Mid/Mark + live REST Greeks), DXLink WebSocket fallback, and batched `GET /market-metrics` (IVR, IV Percentile, IV Index, Liquidity ★, Earnings).
  - [x] **Dedicated `⚡ Options` Page (`pages/9_Options.py`) & UI Wiring:** Sidebar link + 3-tab hub with Area 1 (*Current Holdings*) grouped by underlying (KPI strip, live P/L, DTE, Greeks, IVR, Intrinsic/Extrinsic, Credit Cap %, Eligible Uncovered 100-Share Lots) and 1-click jump from Portfolio's Options tab.
  - [x] **Unit Tests (`tests/test_options_data.py`):** Offline test coverage for Black-Scholes parity/Greeks, dynamic spreads, valuation fallback & anomalies, OCC parsing, market-hours caching, zero-wipe protection, mocked OAuth2/DXLink, and Long/Short P/L & uncovered share lots (98/98 total suite passing).
- [ ] **Phase 5B — Area 2 (Active Strategies, Multi-Wheel Campaigns, Ledger & Payoff Charts):**
  - [ ] **Strategy Campaign & Trade Ledger Schema:** Support multiple independent named campaigns on the same underlying/account (e.g., two separate `F` Wheels running puts & calls simultaneously), allocating specific open option leg slices + share lots per campaign alongside a persistent realized Trade/Event Ledger (`SELL_TO_OPEN`, `BUY_TO_CLOSE`, `EXPIRED_WORTHLESS`, `ASSIGNED_PUT`, `CALLED_AWAY`, `ROLL`, `DIVIDEND`).
  - [ ] **Auto-Grouping, Legged-In Spreads & 1-Click Reconciliation:** Smart auto-detection for Covered Calls, Wheel stages (CSP vs. CC), Diagonals/PMCCs (including legging into spreads over time), Verticals, Iron Condors, and Butterflies with manual overrides; automatic vanished-leg prompt on CSV upload for 1-click expired/closed/assigned logging.
  - [ ] **Campaign Metrics, Alerts & Payoff Charts:** Track Net Greeks, Adjusted Cost Basis, Running Return vs. Capital Risked (total & annualized), % of Max Profit captured (50% profit-take trigger), 21-DTE roll/manage alerts, Earnings collision warnings, interactive Altair Payoff Charts (Expiration + T+0), and Action Center / Gameplan integration.
- [ ] **Phase 5C — Area 3 (Options Income Opportunities Scanner & Gatekeeper):**
  - [ ] **3-Stage API-Polite Funnel Scanner:** Explicit `🔄 Scan Income Opportunities` button (with cooldown) running: (1) 1× batched `GET /market-metrics` across eligible Portfolio/LEAPS/Watchlist underlyings, (2) 24h Postgres-cached `GET /option-chains/{symbol}/nested` pruned locally to target DTE & strike bands, and (3) 1× batched DXLink `Quote + Greeks` snapshot burst.
  - [ ] **Right-Now Opportunity Ranking:** Score & rank live opportunities across Covered Calls (on ≥100-share lots / Wheel CC stages), PMCC / Diagonal short-call leg-in opportunities (protecting LEAPS cost basis), Cash-Secured Puts (anchored to Buy Zones + available `SPAXX` cash / Wheel CSP stages), and High-IVR Credit Spreads / Gatekeeper pivots (`IVR > 60`), weighted on Annualized RoC%, IVR edge, Bid/Ask liquidity, Delta/POP, Pass 1 Quality, Earnings safety, and Guardrails—with 1-click staging to After-Hours Gameplan.
- [ ] **Phase 5D — Guide & Wiki Update:**
  - [ ] Add an **⚡ Options, Greeks, Wheel & Income Scoring** section with worked numerical examples to `wiki_content.py` and link `📖 Guide` from the `⚡ Options` page.