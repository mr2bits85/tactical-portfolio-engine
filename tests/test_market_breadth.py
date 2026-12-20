"""
Unit tests for Part 3: S&P 500 Market Breadth Oscillator, % > 50/200-Day SMA,
SPY Time-of-Day RVOL, Contextual Recovery Confidence Score, Wikipedia loader
with static fallback, and 2-table PostgreSQL/SQLite persistence.
"""
from datetime import date, datetime, timedelta, timezone
import unittest
from unittest.mock import patch

import numpy as np
import pandas as pd
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import sessionmaker

from market_breadth_service import (
    BREADTH_MAX_STALE_TRADING_DAYS,
    BREADTH_MIN_CONSTITUENTS,
    OSC_STATE_NEUTRAL,
    OSC_STATE_OVERBOUGHT,
    OSC_STATE_OVERSOLD,
    STATIC_SP500_FALLBACK,
    MarketBreadthService,
    classify_close_range_pos,
    classify_oscillator_regime,
    classify_sma50_breadth,
    classify_spy_rvol,
    compute_market_breadth_metrics,
    compute_spy_rvol,
    count_elapsed_trading_days_et,
    evaluate_recovery_confidence,
    fetch_sp500_constituents,
    is_breadth_stale,
)
from models import Base, MarketBreadthDaily, MarketBreadthSnapshots


def _make_ohlcv(closes: np.ndarray, end_date: str = "2026-12-18", spread: float = 2.0, volume: float = 50_000_000.0) -> pd.DataFrame:
    dates = pd.bdate_range(end=end_date, periods=len(closes))
    return pd.DataFrame(
        {
            "Open": closes,
            "High": closes + spread,
            "Low": np.maximum(0.5, closes - spread),
            "Close": closes,
            "Volume": np.full(len(closes), volume),
        },
        index=dates,
    )


def _make_sp500_close_panel(
    num_days: int = 250,
    num_up: int = 16,
    num_down: int = 4,
    end_date: str = "2026-12-18",
) -> pd.DataFrame:
    dates = pd.bdate_range(end=end_date, periods=num_days)
    data = {}
    for i in range(num_up):
        base = np.linspace(100.0 + i, 160.0 + i, num_days)
        data[f"UP{i:03d}"] = base
    for j in range(num_down):
        base = np.linspace(160.0 + j, 100.0 + j, num_days)
        data[f"DN{j:03d}"] = base
    return pd.DataFrame(data, index=dates)


class TestMarketBreadthPureMath(unittest.TestCase):
    def test_static_fallback_integrity(self):
        self.assertGreaterEqual(len(STATIC_SP500_FALLBACK), 450)
        self.assertEqual(len(STATIC_SP500_FALLBACK), len(set(STATIC_SP500_FALLBACK)))
        for sym in STATIC_SP500_FALLBACK:
            self.assertNotIn(".", sym)
            self.assertEqual(sym, sym.upper())

    def test_oscillator_and_breadth_math_bullish_and_sma200(self):
        # 250 bars -> unlocks both 50-day and 200-day SMA breadth
        sp500_df = _make_sp500_close_panel(num_days=250, num_up=18, num_down=2)
        spy_df = _make_ohlcv(np.linspace(500.0, 620.0, 250), spread=2.0)
        vix_df = _make_ohlcv(np.full(250, 14.0), spread=0.5)
        iwm_df = _make_ohlcv(np.linspace(200.0, 240.0, 250), spread=1.0)

        snap, daily_df = compute_market_breadth_metrics(
            sp500_close_df=sp500_df,
            spy_df=spy_df,
            vix_df=vix_df,
            iwm_df=iwm_df,
            constituents_requested=20,
        )

        self.assertTrue(snap.is_available)
        self.assertEqual(snap.constituents_scanned, 20)
        self.assertEqual(snap.advances, 18)
        self.assertEqual(snap.declines, 2)
        # RANA = (18 - 2) / 20 * 1000 = +800
        self.assertAlmostEqual(snap.rana, 800.0, places=1)
        # All 18 UP stocks are above 50 & 200 SMA -> 90.0%
        self.assertAlmostEqual(snap.pct_above_50sma, 90.0, places=1)
        self.assertAlmostEqual(snap.pct_above_200sma, 90.0, places=1)
        # Strongly advancing market should register Overbought (>= +4%)
        self.assertEqual(snap.oscillator_state, OSC_STATE_OVERBOUGHT)
        self.assertGreaterEqual(snap.cramer_proxy_pct, 4.0)
        # Calm bull market (SPY > 50 SMA, VIX 14, Oscillator never <= -4%) -> Recovery on Standby!
        self.assertFalse(snap.recovery.is_active)
        self.assertEqual(snap.recovery.tone, "standby")
        self.assertGreaterEqual(len(daily_df), 200)
        self.assertEqual(len(snap.history), 90)

    def test_oscillator_oversold_and_recovery_activation(self):
        # 18 down stocks, 2 up stocks -> deeply oversold (-4% or lower) + SPY < 50 SMA + VIX >= 20
        sp500_df = _make_sp500_close_panel(num_days=120, num_up=2, num_down=18)
        spy_df = _make_ohlcv(np.linspace(600.0, 480.0, 120), spread=3.0)
        vix_df = _make_ohlcv(np.linspace(15.0, 26.0, 120), spread=0.5)
        iwm_df = _make_ohlcv(np.linspace(230.0, 180.0, 120), spread=1.0)

        snap, _ = compute_market_breadth_metrics(
            sp500_close_df=sp500_df,
            spy_df=spy_df,
            vix_df=vix_df,
            iwm_df=iwm_df,
            constituents_requested=20,
        )

        self.assertEqual(snap.oscillator_state, OSC_STATE_OVERSOLD)
        self.assertLessEqual(snap.cramer_proxy_pct, -4.0)
        self.assertAlmostEqual(snap.pct_above_50sma, 10.0, places=1)
        self.assertIsNone(snap.pct_above_200sma)  # only 120 bars (< 200)
        # Stress triggers all active
        self.assertTrue(snap.recovery.is_active)
        self.assertGreaterEqual(len(snap.recovery.activation_reasons), 3)
        self.assertEqual(len(snap.recovery.checks), 7)

    def test_spy_rvol_intraday_and_daily_fallback(self):
        # Build 6 trading days of 5-minute intraday bars in America/New_York
        # Prior 5 days have 1000 volume per bar; today has 1500 per bar -> RVOL = 1.50x
        days = pd.bdate_range("2026-12-11", periods=6)
        rows = []
        idx_list = []
        for d_idx, d in enumerate(days):
            vol = 1500.0 if d_idx == 5 else 1000.0
            for minute_offset in (0, 5, 10, 15):
                ts = pd.Timestamp(
                    year=d.year,
                    month=d.month,
                    day=d.day,
                    hour=10,
                    minute=minute_offset,
                    tz="America/New_York",
                )
                idx_list.append(ts)
                rows.append({"Volume": vol})
        intraday_df = pd.DataFrame(rows, index=pd.DatetimeIndex(idx_list))

        rvol, is_intraday, cutoff = compute_spy_rvol(intraday_df, spy_daily_vol=None)
        self.assertTrue(is_intraday)
        self.assertAlmostEqual(rvol, 1.50, places=2)
        self.assertIn("10:15 AM", cutoff)

        # Fallback to 20-day daily average volume when intraday is empty
        daily_vols = pd.Series([100.0] * 20 + [140.0])
        rvol_fb, is_intra_fb, lbl_fb = compute_spy_rvol(pd.DataFrame(), spy_daily_vol=daily_vols)
        self.assertFalse(is_intra_fb)
        self.assertAlmostEqual(rvol_fb, 1.40, places=2)
        self.assertIn("fallback", lbl_fb.lower())

    def test_recovery_confidence_scoring_tiers(self):
        # High Confidence (>= 65) during active stress (VIX >= 20)
        high = evaluate_recovery_confidence(
            max_rana_3d=650.0,         # +25
            mcclellan_now=12.0,        # +20
            mcclellan_prev=-5.0,
            mcclellan_5d_low=-30.0,
            mcclellan_10d_low=-30.0,
            vix_now=21.0,              # VIX >= 20 activates scorecard; down & >5% off peak -> +15
            vix_prev=23.0,
            vix_5d_high=26.0,
            spy_close_now=550.0,
            spy_sma_50=560.0,
            spy_10d_low=545.0,         # within 2% & osc +42 higher -> +5
            spy_ret_1d_pct=1.2,
            iwm_ret_1d_pct=2.1,        # green & leading SPY -> +15
            spy_close_range_pos=0.85,  # >= 0.70 on green day -> +10
            spy_rvol=1.25,             # >= 1.0 on green day -> +10
            spy_rvol_cutoff_label="as of 3:55 PM EST",
            osc_10d_min=-5.1,
        )
        self.assertTrue(high.is_active)
        self.assertEqual(high.total_score, 100)
        self.assertEqual(high.tone, "good")
        self.assertIn("HIGH CONFIDENCE", high.verdict)

        # Moderate (35-64)
        mod = evaluate_recovery_confidence(
            max_rana_3d=520.0,         # +15 (PARTIAL)
            mcclellan_now=-15.0,
            mcclellan_prev=-22.0,
            mcclellan_5d_low=-30.0,    # hooking up +15 >= 10 -> +10 (PARTIAL)
            mcclellan_10d_low=-30.0,
            vix_now=22.0,
            vix_prev=24.0,
            vix_5d_high=25.0,          # 12% drop -> +15 (MET)
            spy_close_now=550.0,
            spy_sma_50=560.0,
            spy_10d_low=500.0,
            spy_ret_1d_pct=0.5,
            iwm_ret_1d_pct=0.2,        # lagging SPY -> 0
            spy_close_range_pos=0.45,  # < 0.70 -> 0
            spy_rvol=0.75,             # < 1.0 -> 0
            spy_rvol_cutoff_label="as of 2:00 PM EST",
            osc_10d_min=-4.5,
        )
        self.assertTrue(mod.is_active)
        self.assertEqual(mod.total_score, 40)
        self.assertEqual(mod.tone, "warn")
        self.assertIn("MODERATE", mod.verdict)

        # Calm market -> inactive standby regardless of low bottom-detection score
        calm = evaluate_recovery_confidence(
            max_rana_3d=150.0,
            mcclellan_now=10.0,
            mcclellan_prev=12.0,
            mcclellan_5d_low=5.0,
            mcclellan_10d_low=2.0,
            vix_now=13.5,
            vix_prev=13.2,
            vix_5d_high=14.0,
            spy_close_now=600.0,
            spy_sma_50=580.0,
            spy_10d_low=590.0,
            spy_ret_1d_pct=0.2,
            iwm_ret_1d_pct=0.1,
            spy_close_range_pos=0.55,
            spy_rvol=0.90,
            spy_rvol_cutoff_label="as of 4:00 PM EST",
            osc_10d_min=-1.2,
        )
        self.assertFalse(calm.is_active)
        self.assertEqual(calm.tone, "standby")
        self.assertEqual(len(calm.activation_reasons), 0)

    def test_classifiers_and_trading_day_staleness(self):
        self.assertEqual(classify_oscillator_regime(-4.01)[0], OSC_STATE_OVERSOLD)
        self.assertEqual(classify_oscillator_regime(0.5)[0], OSC_STATE_NEUTRAL)
        self.assertEqual(classify_oscillator_regime(4.0)[0], OSC_STATE_OVERBOUGHT)
        self.assertIn("Washout", classify_sma50_breadth(18.0))
        self.assertIn("Overheated", classify_sma50_breadth(82.0))
        self.assertEqual(classify_spy_rvol(1.3), "Institutional")
        self.assertEqual(classify_spy_rvol(0.7), "Low Drift")
        self.assertIn("Strong", classify_close_range_pos(0.85))
        self.assertIn("Fading", classify_close_range_pos(0.20))

        # Friday 2026-12-18 4:15 PM EST (= 21:15 UTC)
        fri_scan = datetime(2026, 12, 18, 21, 15, tzinfo=timezone.utc)
        # Saturday -> 0 trading days elapsed -> Fresh
        sat = datetime(2026, 12, 19, 15, 0, tzinfo=timezone.utc)
        self.assertEqual(count_elapsed_trading_days_et(fri_scan, now_utc=sat), 0)
        self.assertFalse(is_breadth_stale(fri_scan, now_utc=sat)[0])
        # Monday morning -> 1 trading day elapsed -> Fresh
        mon = datetime(2026, 12, 21, 15, 0, tzinfo=timezone.utc)
        self.assertEqual(count_elapsed_trading_days_et(fri_scan, now_utc=mon), 1)
        self.assertFalse(is_breadth_stale(fri_scan, now_utc=mon)[0])
        # Tuesday afternoon -> 2 trading days elapsed -> Fresh (<= 2)
        tue = datetime(2026, 12, 22, 19, 0, tzinfo=timezone.utc)
        self.assertEqual(count_elapsed_trading_days_et(fri_scan, now_utc=tue), 2)
        self.assertFalse(is_breadth_stale(fri_scan, now_utc=tue)[0])
        # Wednesday morning -> 3 trading days elapsed -> STALE!
        wed = datetime(2026, 12, 23, 15, 0, tzinfo=timezone.utc)
        self.assertEqual(count_elapsed_trading_days_et(fri_scan, now_utc=wed), 3)
        stale_flag, reason = is_breadth_stale(fri_scan, now_utc=wed)
        self.assertTrue(stale_flag)
        self.assertIsNotNone(reason)

    def test_wikipedia_constituent_loader_and_fallback(self):
        fake_syms = ["BRK.B", "BF.B"] + [f"T{i:03d}" for i in range(498)]
        fake_df = pd.DataFrame({"Symbol": fake_syms})
        with patch("market_breadth_service.pd.read_html", return_value=[fake_df]):
            tickers, src = fetch_sp500_constituents()
        self.assertEqual(src, "wikipedia")
        self.assertEqual(len(tickers), 500)
        self.assertIn("BRK-B", tickers)
        self.assertIn("BF-B", tickers)

        with patch("market_breadth_service.pd.read_html", side_effect=RuntimeError("Wikipedia 403")):
            fb_tickers, fb_src = fetch_sp500_constituents()
        self.assertEqual(fb_src, "static_fallback")
        self.assertEqual(len(fb_tickers), len(STATIC_SP500_FALLBACK))


class TestMarketBreadthPersistence(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite:///:memory:")
        Base.metadata.create_all(self.engine)
        self.Session = sessionmaker(bind=self.engine)
        self.session = self.Session()

    def tearDown(self):
        self.session.close()
        self.engine.dispose()

    def test_empty_db_fails_closed(self):
        svc = MarketBreadthService(self.session)
        snap = svc.get_latest_snapshot()
        self.assertFalse(snap.is_available)
        self.assertFalse(snap.is_stale)
        self.assertEqual(svc.get_cooldown_remaining_minutes(), 0.0)

    def test_save_load_roundtrip_upsert_idempotency_and_cooldown(self):
        svc = MarketBreadthService(self.session, cooldown_minutes=15)
        sp500_df = _make_sp500_close_panel(num_days=120, num_up=4, num_down=16)
        spy_df = _make_ohlcv(np.linspace(550.0, 500.0, 120), spread=2.5)
        vix_df = _make_ohlcv(np.linspace(16.0, 24.0, 120), spread=0.5)
        iwm_df = _make_ohlcv(np.linspace(210.0, 190.0, 120), spread=1.0)

        scan_ts = datetime(2026, 12, 18, 21, 15, tzinfo=timezone.utc)
        snap, daily_df = compute_market_breadth_metrics(
            sp500_close_df=sp500_df,
            spy_df=spy_df,
            vix_df=vix_df,
            iwm_df=iwm_df,
            constituents_requested=20,
            scanned_at=scan_ts,
        )
        svc.save_snapshot_and_history(snap, daily_df)

        # Instant read back
        loaded = svc.get_latest_snapshot(now_utc=scan_ts + timedelta(minutes=5))
        self.assertTrue(loaded.is_available)
        self.assertFalse(loaded.is_stale)
        self.assertEqual(loaded.constituents_scanned, 20)
        self.assertAlmostEqual(loaded.cramer_proxy_pct, snap.cramer_proxy_pct, places=2)
        self.assertTrue(loaded.recovery.is_active)
        self.assertEqual(len(loaded.recovery.checks), 7)
        self.assertEqual(len(loaded.history), 90)
        self.assertLess(loaded.history[0].bar_date, loaded.history[-1].bar_date)

        # Cooldown enforced 5 minutes later
        rem = svc.get_cooldown_remaining_minutes(now_utc=scan_ts + timedelta(minutes=5))
        self.assertAlmostEqual(rem, 10.0, places=1)
        cd_res = svc.run_breadth_scan(force=False, now_utc=scan_ts + timedelta(minutes=5))
        self.assertFalse(cd_res.success)
        self.assertTrue(cd_res.skipped_cooldown)

        # Upserting same dates again should not duplicate MarketBreadthDaily rows
        count_before = self.session.execute(select(func.count(MarketBreadthDaily.id))).scalar_one()
        svc.save_snapshot_and_history(snap, daily_df)
        count_after = self.session.execute(select(func.count(MarketBreadthDaily.id))).scalar_one()
        self.assertEqual(count_before, count_after)

        # Reading 4 trading days later fails closed as stale
        stale_snap = svc.get_latest_snapshot(now_utc=datetime(2026, 12, 24, 15, 0, tzinfo=timezone.utc))
        self.assertFalse(stale_snap.is_available)
        self.assertTrue(stale_snap.is_stale)
        self.assertIsNotNone(stale_snap.scanned_at)

    def test_scan_aborts_fail_closed_when_too_few_constituents(self):
        svc = MarketBreadthService(self.session, min_constituents=BREADTH_MIN_CONSTITUENTS)
        # Seed a valid prior snapshot first
        sp500_df = _make_sp500_close_panel(num_days=60, num_up=15, num_down=5)
        spy_df = _make_ohlcv(np.linspace(500.0, 550.0, 60))
        vix_df = _make_ohlcv(np.full(60, 14.0))
        iwm_df = _make_ohlcv(np.linspace(200.0, 220.0, 60))
        prior_ts = datetime(2026, 12, 18, 16, 0, tzinfo=timezone.utc)
        prior_snap, prior_daily = compute_market_breadth_metrics(
            sp500_df, spy_df, vix_df, iwm_df, constituents_requested=20, scanned_at=prior_ts
        )
        svc.save_snapshot_and_history(prior_snap, prior_daily)

        # Now mock a degraded Yahoo response returning only 20 tickers (< 350 minimum)
        with patch("market_breadth_service.fetch_sp500_constituents", return_value=(list(STATIC_SP500_FALLBACK), "static_fallback")), \
             patch("market_breadth_service._download_with_retry", return_value=pd.DataFrame()), \
             patch("market_breadth_service._download_sp500_closes_chunked", return_value=sp500_df), \
             patch("market_breadth_service.yf") as mock_yf:
            mock_yf.Ticker.return_value.history.return_value = pd.DataFrame()
            res = svc.run_breadth_scan(force=True)

        self.assertFalse(res.success)
        self.assertFalse(res.skipped_cooldown)
        self.assertIn("fail-closed", res.message.lower())
        # Verify prior valid snapshot was NOT overwritten
        snap_count = self.session.execute(select(func.count(MarketBreadthSnapshots.id))).scalar_one()
        self.assertEqual(snap_count, 1)


if __name__ == "__main__":
    unittest.main()
