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

## Phase 5: Options Strategy Engine (Future Vision)
- [ ] *Pending MVP Completion.* Will include grouping by underlying, unassigned leg alerts, strategy assignment (Wheel, Spreads, Butterflies), Profit/Loss charts using live Bid/Ask, and "Gatekeeper" logic (Moneyness, IVR > 60) for alternative pivot recommendations.