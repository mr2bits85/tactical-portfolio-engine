"""
Unit tests for Phase 3: TQQQ Manager (MVP) — QQQ 45/235 EMA, Wilder 14-Day ADX,
3-Tier Exposure Model, Independent ADX > 25 Buy Gate, Broker Trigger & 5% Buffer
Reference, and strict fail-closed MarketDataService integration.
"""
from datetime import datetime, timezone
import unittest
from unittest.mock import patch

import numpy as np
import pandas as pd
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from market_data_service import HistoricalDataResult, PriceQuote
from models import Base
from tqqq_service import (
    ADX_THRESHOLD,
    GATE_BUY_ALLOWED,
    GATE_EXIT_NO_GATE,
    GATE_WAIT,
    TIER_BEARISH,
    TIER_BULLISH,
    TIER_CAUTIOUS,
    TqqqManagerService,
    compute_qqq_indicators,
    compute_trigger_reference,
    evaluate_tqqq_signal,
)


def _make_ohlc(closes: np.ndarray, spread: float = 1.5) -> pd.DataFrame:
    dates = pd.bdate_range(end="2026-12-11", periods=len(closes))
    return pd.DataFrame(
        {
            "Open": closes,
            "High": closes + spread,
            "Low": np.maximum(0.5, closes - spread),
            "Close": closes,
            "Volume": np.full(len(closes), 1_000_000),
        },
        index=dates,
    )


class TestTqqqIndicatorsAndSignals(unittest.TestCase):
    def test_strong_uptrend_indicators(self):
        # Smooth upward trend from 300 to 600 over 300 trading days
        closes = np.linspace(300.0, 600.0, 300)
        df = compute_qqq_indicators(_make_ohlc(closes, spread=1.0))
        latest = df.iloc[-1]

        self.assertGreater(latest["Close"], latest["EMA_45"])
        self.assertGreater(latest["EMA_45"], latest["EMA_235"])
        self.assertGreater(latest["ADX_14"], ADX_THRESHOLD)
        self.assertGreater(latest["PLUS_DI"], latest["MINUS_DI"])

    def test_strong_downtrend_indicators(self):
        # Smooth downward trend from 600 to 300 over 300 trading days
        closes = np.linspace(600.0, 300.0, 300)
        df = compute_qqq_indicators(_make_ohlc(closes, spread=1.0))
        latest = df.iloc[-1]

        self.assertLess(latest["Close"], latest["EMA_45"])
        self.assertLess(latest["EMA_45"], latest["EMA_235"])
        self.assertGreater(latest["ADX_14"], ADX_THRESHOLD)
        self.assertGreater(latest["MINUS_DI"], latest["PLUS_DI"])

    def test_choppy_sideways_market_adx_below_25(self):
        # Tight oscillating sideways market around 500
        x = np.arange(300)
        closes = 500.0 + 1.0 * np.sin(x * 1.5)
        df = compute_qqq_indicators(_make_ohlc(closes, spread=2.0))
        latest = df.iloc[-1]
        self.assertLess(latest["ADX_14"], ADX_THRESHOLD)

    def test_insufficient_history_fails_closed(self):
        closes = np.linspace(400.0, 500.0, 150)  # < 235 bars
        with self.assertRaises(ValueError):
            compute_qqq_indicators(_make_ohlc(closes))

    def test_multiindex_yfinance_columns_supported(self):
        closes = np.linspace(350.0, 550.0, 260)
        base = _make_ohlc(closes)
        base.columns = pd.MultiIndex.from_tuples([(c, "QQQ") for c in base.columns])
        df = compute_qqq_indicators(base)
        self.assertIn("EMA_45", df.columns)
        self.assertIn("EMA_235", df.columns)
        self.assertIn("ADX_14", df.columns)

    def test_all_six_tier_and_adx_gate_combinations(self):
        # 1. Bullish (2/2) + ADX > 25 -> BUY_ALLOWED
        s1 = evaluate_tqqq_signal(qqq_price=520.0, ema_45=500.0, ema_235=470.0, adx_14=30.0)
        self.assertEqual(s1.active_signals, 2)
        self.assertEqual(s1.tier_name, TIER_BULLISH)
        self.assertEqual(s1.target_exposure_pct, 100)
        self.assertEqual(s1.buy_gate_status, GATE_BUY_ALLOWED)

        # 2. Bullish (2/2) + ADX <= 25 (including exact boundary 25.0) -> WAIT
        s2 = evaluate_tqqq_signal(qqq_price=520.0, ema_45=500.0, ema_235=470.0, adx_14=25.0)
        self.assertEqual(s2.tier_name, TIER_BULLISH)
        self.assertEqual(s2.target_exposure_pct, 100)
        self.assertEqual(s2.buy_gate_status, GATE_WAIT)

        # 3. Cautiously Optimistic (1/2) + ADX > 25 -> BUY_ALLOWED
        s3 = evaluate_tqqq_signal(qqq_price=485.0, ema_45=500.0, ema_235=470.0, adx_14=28.5)
        self.assertEqual(s3.active_signals, 1)
        self.assertEqual(s3.tier_name, TIER_CAUTIOUS)
        self.assertEqual(s3.target_exposure_pct, 50)
        self.assertEqual(s3.buy_gate_status, GATE_BUY_ALLOWED)

        # 4. Cautiously Optimistic (1/2) + ADX <= 25 -> WAIT
        s4 = evaluate_tqqq_signal(qqq_price=485.0, ema_45=470.0, ema_235=500.0, adx_14=18.2)
        self.assertEqual(s4.active_signals, 1)
        self.assertEqual(s4.tier_name, TIER_CAUTIOUS)
        self.assertEqual(s4.target_exposure_pct, 50)
        self.assertEqual(s4.buy_gate_status, GATE_WAIT)

        # 5. Bearish (0/2) + ADX > 25 -> EXIT_NO_GATE
        s5 = evaluate_tqqq_signal(qqq_price=450.0, ema_45=490.0, ema_235=470.0, adx_14=32.0)
        self.assertEqual(s5.active_signals, 0)
        self.assertEqual(s5.tier_name, TIER_BEARISH)
        self.assertEqual(s5.target_exposure_pct, 0)
        self.assertEqual(s5.buy_gate_status, GATE_EXIT_NO_GATE)

        # 6. Bearish (0/2) + ADX <= 25 -> EXIT_NO_GATE (never waits for ADX!)
        s6 = evaluate_tqqq_signal(qqq_price=450.0, ema_45=490.0, ema_235=470.0, adx_14=14.0)
        self.assertEqual(s6.active_signals, 0)
        self.assertEqual(s6.tier_name, TIER_BEARISH)
        self.assertEqual(s6.target_exposure_pct, 0)
        self.assertEqual(s6.buy_gate_status, GATE_EXIT_NO_GATE)

    def test_trigger_reference_and_five_percent_buffers(self):
        # QQQ at 500, EMA at 490 (-2% move -> TQQQ ~ -6% move from 80.00 -> 75.20), .NDX EMA at 20,000
        trig = compute_trigger_reference(
            label="45-Day EMA",
            period=45,
            ema_value=490.0,
            qqq_live_price=500.0,
            tqqq_live_price=80.0,
            ndx_ema_value=20000.0,
            buffer_pct=0.05,
        )
        self.assertTrue(trig.is_qqq_above)
        self.assertAlmostEqual(trig.ndx_exact, 20000.0)
        self.assertAlmostEqual(trig.ndx_buffer, 19000.0)  # 20000 * 0.95
        self.assertAlmostEqual(trig.qqq_exact, 490.0)
        self.assertAlmostEqual(trig.qqq_buffer, 465.5)  # 490 * 0.95
        self.assertAlmostEqual(trig.tqqq_same_day_equiv, 75.20, places=2)
        self.assertAlmostEqual(trig.tqqq_buffer, 75.20 * 0.95, places=2)

        # Missing TQQQ live price & .NDX EMA -> those fields fail closed to None while QQQ stays valid
        trig_no_tqqq = compute_trigger_reference(
            label="45-Day EMA",
            period=45,
            ema_value=490.0,
            qqq_live_price=500.0,
            tqqq_live_price=None,
            ndx_ema_value=None,
        )
        self.assertAlmostEqual(trig_no_tqqq.qqq_exact, 490.0)
        self.assertAlmostEqual(trig_no_tqqq.qqq_buffer, 465.5)
        self.assertIsNone(trig_no_tqqq.ndx_exact)
        self.assertIsNone(trig_no_tqqq.ndx_buffer)
        self.assertIsNone(trig_no_tqqq.tqqq_same_day_equiv)
        self.assertIsNone(trig_no_tqqq.tqqq_buffer)


class TestTqqqManagerServiceFailClosed(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite:///:memory:")
        Base.metadata.create_all(self.engine)
        self.Session = sessionmaker(bind=self.engine)
        self.session = self.Session()

    def tearDown(self):
        self.session.close()
        self.engine.dispose()

    def test_fails_closed_when_qqq_quote_unavailable(self):
        now = datetime.now(timezone.utc)
        svc = TqqqManagerService(self.session)
        bad_qqq = PriceQuote("QQQ", "QQQ", price=None, fetched_at=None, error="Yahoo timeout")
        good_tqqq = PriceQuote("TQQQ", "TQQQ", price=80.0, fetched_at=now)
        hist = HistoricalDataResult("QQQ", "QQQ", _make_ohlc(np.linspace(400, 500, 300)), now)

        with patch.object(svc.market_data, "get_quotes", return_value={"QQQ": bad_qqq, "TQQQ": good_tqqq}), \
             patch.object(svc.market_data, "get_historical_data", return_value=hist):
            result = svc.analyze()
            self.assertFalse(result.is_available)
            self.assertIsNone(result.signal)
            self.assertIn("fail-closed", result.error or "")

    def test_fails_closed_when_history_unavailable(self):
        now = datetime.now(timezone.utc)
        svc = TqqqManagerService(self.session)
        good_qqq = PriceQuote("QQQ", "QQQ", price=510.0, fetched_at=now)
        good_tqqq = PriceQuote("TQQQ", "TQQQ", price=80.0, fetched_at=now)
        bad_hist = HistoricalDataResult("QQQ", "QQQ", None, now, error="Empty history")

        with patch.object(svc.market_data, "get_quotes", return_value={"QQQ": good_qqq, "TQQQ": good_tqqq}), \
             patch.object(svc.market_data, "get_historical_data", return_value=bad_hist):
            result = svc.analyze()
            self.assertFalse(result.is_available)
            self.assertIsNone(result.signal)

    def test_happy_path_produces_complete_analysis(self):
        now = datetime.now(timezone.utc)
        svc = TqqqManagerService(self.session)
        good_qqq = PriceQuote("QQQ", "QQQ", price=605.0, previous_close=600.0, fetched_at=now)
        good_tqqq = PriceQuote("TQQQ", "TQQQ", price=90.0, previous_close=88.0, fetched_at=now)
        good_ndx = PriceQuote("^NDX", "^NDX", price=25000.0, previous_close=24800.0, fetched_at=now)
        qqq_hist = HistoricalDataResult("QQQ", "QQQ", _make_ohlc(np.linspace(300.0, 600.0, 300)), now)
        ndx_hist = HistoricalDataResult("^NDX", "^NDX", _make_ohlc(np.linspace(15000.0, 25000.0, 300)), now)

        def _hist_side_effect(sym, **_kwargs):
            return ndx_hist if sym == "^NDX" else qqq_hist

        with patch.object(svc.market_data, "get_quotes", return_value={"QQQ": good_qqq, "TQQQ": good_tqqq, "^NDX": good_ndx}), \
             patch.object(svc.market_data, "get_historical_data", side_effect=_hist_side_effect):
            result = svc.analyze()
            self.assertTrue(result.is_available)
            self.assertIsNotNone(result.signal)
            self.assertEqual(result.signal.tier_name, TIER_BULLISH)
            self.assertEqual(result.signal.buy_gate_status, GATE_BUY_ALLOWED)
            self.assertIsNotNone(result.fast_trigger)
            self.assertIsNotNone(result.slow_trigger)
            self.assertIsNotNone(result.fast_trigger.ndx_exact)
            self.assertIsNotNone(result.fast_trigger.ndx_buffer)
            self.assertIsNotNone(result.fast_trigger.tqqq_same_day_equiv)
            self.assertIsNotNone(result.fast_trigger.tqqq_buffer)


if __name__ == "__main__":
    unittest.main()
