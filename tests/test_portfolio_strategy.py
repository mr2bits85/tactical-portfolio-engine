"""
Unit tests for Phase 4A: Portfolio Segmentation, Technical Indicator & Price-Zone
Engine, Core Position Evaluation, and Persistent Review/Order Acknowledgement
with Auto-Reappear logic.
"""
from datetime import datetime, timedelta, timezone
import unittest

import numpy as np
import pandas as pd
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from models import Base
from portfolio_strategy_service import (
    ACK_ACTIVE,
    ACK_NEEDS_UPDATE,
    ACK_UNREVIEWED,
    BUCKET_CORE,
    BUCKET_MOMENTUM,
    BUCKET_UNASSIGNED,
    PRIORITY_ON_TRACK,
    PRIORITY_OPPORTUNITY,
    PRIORITY_URGENT,
    PortfolioStrategyService,
    StockTechnicals,
    classify_quant_rating,
    compute_stock_technicals,
    evaluate_acknowledgement_state,
    evaluate_core_position,
    evaluate_momentum_position,
)
from quant_ratings_service import QuantRatingResult


def _make_ohlc(closes: np.ndarray, spread: float = 1.0) -> pd.DataFrame:
    dates = pd.bdate_range(end="2026-12-11", periods=len(closes))
    return pd.DataFrame(
        {
            "Open": closes,
            "High": closes + spread,
            "Low": np.maximum(0.5, closes - spread),
            "Close": closes,
            "Volume": np.full(len(closes), 500_000),
        },
        index=dates,
    )


def _make_tech(**overrides) -> StockTechnicals:
    defaults = dict(
        symbol="AVGO",
        bar_count=260,
        latest_bar_date="2026-12-11",
        ema_20=310.0,
        sma_50=300.0,
        sma_50_slope_pct=2.5,
        sma_100=280.0,
        sma_200=250.0,
        high_52=350.0,
        rsi_14=55.0,
        macd_line=2.0,
        macd_signal=1.5,
        atr_14=6.0,
        adx_14=28.0,
        plus_di=25.0,
        minus_di=14.0,
        is_falling_knife=False,
        trend_label="📈 Uptrend",
        fetched_at=datetime.now(timezone.utc),
        is_available=True,
        error=None,
    )
    defaults.update(overrides)
    return StockTechnicals(**defaults)


class TestTechnicalsAndCoreEvaluation(unittest.TestCase):
    def test_compute_technicals_full_uptrend_and_short_history(self):
        # Full 260-bar smooth uptrend
        up_df = _make_ohlc(np.linspace(100.0, 220.0, 260), spread=1.0)
        tech = compute_stock_technicals("AVGO", up_df, live_price=222.0)
        self.assertTrue(tech.is_available)
        self.assertIsNotNone(tech.ema_20)
        self.assertIsNotNone(tech.sma_50)
        self.assertIsNotNone(tech.sma_100)
        self.assertIsNotNone(tech.sma_200)
        self.assertGreater(tech.sma_50_slope_pct, 0.0)
        self.assertGreater(tech.rsi_14, 50.0)
        self.assertFalse(tech.is_falling_knife)
        self.assertEqual(tech.trend_label, "📈 Uptrend")

        # Short 80-bar history (newer IPO/ETF): gracefully leaves SMA_100 & SMA_200 as None
        short_df = _make_ohlc(np.linspace(50.0, 70.0, 80), spread=0.5)
        short_tech = compute_stock_technicals("NEWCO", short_df, live_price=71.0)
        self.assertTrue(short_tech.is_available)
        self.assertIsNotNone(short_tech.sma_50)
        self.assertIsNone(short_tech.sma_100)
        self.assertIsNone(short_tech.sma_200)

        # Too short (< 20 bars) fails closed
        tiny_tech = compute_stock_technicals("TINY", _make_ohlc(np.linspace(10.0, 12.0, 10)))
        self.assertFalse(tiny_tech.is_available)

    def test_falling_knife_detected_on_steep_downtrend(self):
        down_df = _make_ohlc(np.linspace(300.0, 120.0, 260), spread=1.0)
        tech = compute_stock_technicals("DROP", down_df, live_price=118.0)
        self.assertTrue(tech.is_available)
        self.assertTrue(tech.is_falling_knife)
        self.assertEqual(tech.trend_label, "🔪 Falling Knife")

    def test_core_evaluation_regimes_and_fail_closed_quant(self):
        # 1. Missing live price -> fail closed
        ev_missing = evaluate_core_position("AVGO", None, _make_tech())
        self.assertEqual(ev_missing.rule_name, "PRICE_UNAVAILABLE")
        self.assertEqual(ev_missing.priority, PRIORITY_URGENT)

        # 2. Healthy Core Hold above Buy Zone (280–300)
        ev_hold = evaluate_core_position("AVGO", 325.0, _make_tech())
        self.assertEqual(ev_hold.rule_name, "CORE_HEALTHY_HOLD")
        self.assertEqual(ev_hold.priority, PRIORITY_ON_TRACK)
        self.assertIn("Wait for a pullback", ev_hold.forward_add_note)

        # 3. Inside Buy Zone (280–300)
        ev_buy = evaluate_core_position("AVGO", 290.0, _make_tech())
        self.assertEqual(ev_buy.rule_name, "CORE_IN_BUY_ZONE")
        self.assertEqual(ev_buy.priority, PRIORITY_OPPORTUNITY)
        self.assertIn("2 tranches", ev_buy.forward_add_note)

        # 4. Overextended Optional Trim (> +25% above 50 SMA = >375 AND RSI > 75)
        ev_trim = evaluate_core_position("AVGO", 385.0, _make_tech(rsi_14=79.0, high_52=390.0))
        self.assertEqual(ev_trim.rule_name, "CORE_OVEREXTENDED_TRIM")
        self.assertEqual(ev_trim.priority, PRIORITY_OPPORTUNITY)

        # 5. Thesis Review: below 200 SMA or -20% off 52W High
        ev_rev = evaluate_core_position("AVGO", 240.0, _make_tech())
        self.assertEqual(ev_rev.rule_name, "CORE_THESIS_REVIEW")
        self.assertEqual(ev_rev.priority, PRIORITY_URGENT)
        self.assertGreaterEqual(len(ev_rev.review_reasons), 2)

        # 6. Fresh low Quant Rating (< 2.5) triggers Thesis Review; stale Quant Rating is ignored (fail-closed)
        now = datetime.now(timezone.utc)
        fresh_low_quant = QuantRatingResult(
            raw_symbol="AVGO", matched_symbol="AVGO", asset_class="STOCK", name="Broadcom",
            quant_rating=2.1, sa_analyst_rating=3.0, wall_street_rating=4.0, quant_ranking=3000,
            uploaded_at=now, is_stale=False, is_available=True,
        )
        ev_q_low = evaluate_core_position("AVGO", 325.0, _make_tech(), quant_rating_result=fresh_low_quant)
        self.assertEqual(ev_q_low.rule_name, "CORE_THESIS_REVIEW")

        stale_quant = QuantRatingResult(
            raw_symbol="AVGO", matched_symbol="AVGO", asset_class="STOCK", name="Broadcom",
            quant_rating=None, sa_analyst_rating=None, wall_street_rating=None, quant_ranking=None,
            uploaded_at=now - timedelta(days=10), is_stale=True, is_available=False,
        )
        ev_q_stale = evaluate_core_position("AVGO", 325.0, _make_tech(), quant_rating_result=stale_quant)
        self.assertEqual(ev_q_stale.rule_name, "CORE_HEALTHY_HOLD")

        # 7. Falling Knife (above 200 SMA but steep decline)
        ev_knife = evaluate_core_position(
            "AVGO", 295.0, _make_tech(is_falling_knife=True, sma_50_slope_pct=-6.0, rsi_14=28.0)
        )
        self.assertEqual(ev_knife.rule_name, "CORE_FALLING_KNIFE")
        self.assertEqual(ev_knife.priority, PRIORITY_URGENT)

    def test_quant_rating_pastel_badge_tiers(self):
        now = datetime.now(timezone.utc)

        def _q(score, avail=True):
            return QuantRatingResult(
                raw_symbol="AMD", matched_symbol="AMD", asset_class="STOCK", name="AMD",
                quant_rating=score if avail else None, sa_analyst_rating=None,
                wall_street_rating=None, quant_ranking=None,
                uploaded_at=now, is_stale=not avail, is_available=avail,
            )

        self.assertEqual(classify_quant_rating(_q(4.50))[0], "quant-buy")
        self.assertEqual(classify_quant_rating(_q(3.50))[0], "quant-hold")  # boundary: > 3.5 is buy
        self.assertEqual(classify_quant_rating(_q(2.75))[0], "quant-hold")
        self.assertEqual(classify_quant_rating(_q(2.00))[0], "quant-hold")  # boundary: < 2.0 is sell
        self.assertEqual(classify_quant_rating(_q(1.45))[0], "quant-sell")
        self.assertEqual(classify_quant_rating(_q(4.99, avail=False)), ("quant", "Quant: —"))
        self.assertEqual(classify_quant_rating(None), ("quant", "Quant: —"))

    def test_momentum_evaluation_all_regimes_and_present_tense_floor(self):
        # 1. Missing live price -> fail closed
        ev_none = evaluate_momentum_position("AMD", None, 100.0, _make_tech())
        self.assertEqual(ev_none.rule_name, "PRICE_UNAVAILABLE")

        # 2. MACD Bearish Cross while up >= 15% -> MOMENTUM_MACD_EXHAUSTION (URGENT)
        ev_macd = evaluate_momentum_position(
            "AMD", live_price=125.0, avg_cost=100.0,
            technicals=_make_tech(macd_line=-0.5, macd_signal=0.8, atr_14=2.0),
        )
        self.assertEqual(ev_macd.rule_name, "MOMENTUM_MACD_EXHAUSTION")
        self.assertEqual(ev_macd.priority, PRIORITY_URGENT)
        self.assertAlmostEqual(ev_macd.trailing_stop_pct, 5.0, places=1)
        self.assertLess(ev_macd.trigger_price, 125.0)

        # 3. Rocket Ride (>= 50% gain, bullish MACD)
        ev_rocket = evaluate_momentum_position(
            "AMD", live_price=160.0, avg_cost=100.0,
            technicals=_make_tech(macd_line=2.0, macd_signal=1.0, atr_14=3.0),
        )
        self.assertEqual(ev_rocket.rule_name, "MOMENTUM_ROCKET_RIDE")
        self.assertAlmostEqual(ev_rocket.trailing_stop_pct, 6.0, places=1)

        # 4. Strong Runner (>= 30% gain)
        ev_runner = evaluate_momentum_position(
            "AMD", live_price=135.0, avg_cost=100.0,
            technicals=_make_tech(macd_line=2.0, macd_signal=1.0, atr_14=2.0),
        )
        self.assertEqual(ev_runner.rule_name, "MOMENTUM_STRONG_RUNNER")
        self.assertAlmostEqual(ev_runner.trailing_stop_pct, 8.0, places=1)

        # 5. Profit Ratchet (>= 15% gain) + ATR floor clamping on high-volatility stock
        # ATR = 15 on $120 price -> 1.5 * 15 / 120 = 18.75% > 10% base
        ev_ratchet = evaluate_momentum_position(
            "AMD", live_price=120.0, avg_cost=100.0,
            technicals=_make_tech(macd_line=2.0, macd_signal=1.0, atr_14=15.0),
        )
        self.assertEqual(ev_ratchet.rule_name, "MOMENTUM_PROFIT_RATCHET")
        self.assertAlmostEqual(ev_ratchet.trailing_stop_pct, 18.75, places=2)

        # 6. Present-Tense Downside Plan (already down -15% below avg cost & below declining 50 SMA)
        # MUST produce a fresh floor strictly BELOW live_price (never a stale stop above price!)
        ev_down = evaluate_momentum_position(
            "AMD", live_price=85.0, avg_cost=100.0,
            technicals=_make_tech(sma_50=96.0, sma_50_slope_pct=-3.5, low_10=82.0, atr_14=2.5),
        )
        self.assertEqual(ev_down.rule_name, "MOMENTUM_DOWNSIDE_PLAN")
        self.assertEqual(ev_down.priority, PRIORITY_URGENT)
        self.assertIsNotNone(ev_down.trigger_price)
        self.assertLess(ev_down.trigger_price, 85.0)
        self.assertAlmostEqual(ev_down.trigger_price, 79.5, places=2)  # 82.0 - 2.5

        # 7. Active Protection (gain < 15%, above -8% cost stop)
        ev_active = evaluate_momentum_position(
            "AMD", live_price=105.0, avg_cost=100.0,
            technicals=_make_tech(sma_50=98.0, sma_50_slope_pct=1.5, atr_14=2.0),
        )
        self.assertEqual(ev_active.rule_name, "MOMENTUM_ACTIVE_PROTECTION")
        self.assertEqual(ev_active.priority, PRIORITY_ON_TRACK)
        self.assertLess(ev_active.trigger_price, 105.0)


class TestSegmentationAndAckPersistence(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite:///:memory:")
        Base.metadata.create_all(self.engine)
        self.Session = sessionmaker(bind=self.engine)
        self.session = self.Session()
        self.svc = PortfolioStrategyService(self.session)

    def tearDown(self):
        self.session.close()
        self.engine.dispose()

    def test_multi_user_bucket_upserts_and_unassign(self):
        self.svc.set_user_category(1, "amd", BUCKET_CORE)
        self.svc.set_user_category(2, "AMD", BUCKET_MOMENTUM)
        self.assertEqual(self.svc.get_user_categories(1), {"AMD": BUCKET_CORE})
        self.assertEqual(self.svc.get_user_categories(2), {"AMD": BUCKET_MOMENTUM})

        # Reassign user 1 AMD -> Momentum, then Unassigned
        self.svc.set_user_category(1, "AMD", BUCKET_MOMENTUM)
        self.assertEqual(self.svc.get_user_categories(1), {"AMD": BUCKET_MOMENTUM})

        self.svc.set_user_category(1, "AMD", BUCKET_UNASSIGNED)
        self.assertEqual(self.svc.get_user_categories(1), {})
        # User 2 remains completely isolated
        self.assertEqual(self.svc.get_user_categories(2), {"AMD": BUCKET_MOMENTUM})

    def test_acknowledgement_persistence_and_auto_reappear(self):
        t0 = datetime(2026, 12, 1, 15, 0, 0, tzinfo=timezone.utc)
        ack = self.svc.mark_action_acknowledged(
            user_id=1,
            symbol="AVGO",
            bucket=BUCKET_CORE,
            action_type="REVIEWED",
            rule_name="CORE_HEALTHY_HOLD",
            recommended_price=300.0,
            snooze_days=7,
            now_utc=t0,
        )

        # 1. Same rule, tiny price move (<2%), within 7 days -> ACK_ACTIVE (stays hidden)
        st_active = evaluate_acknowledgement_state(
            ack, "CORE_HEALTHY_HOLD", 303.0, now_utc=t0 + timedelta(days=3)
        )
        self.assertEqual(st_active.status, ACK_ACTIVE)

        # 2. Rule changed -> ACK_NEEDS_UPDATE (auto-reappears!)
        st_rule = evaluate_acknowledgement_state(
            ack, "CORE_IN_BUY_ZONE", 300.0, now_utc=t0 + timedelta(days=2)
        )
        self.assertEqual(st_rule.status, ACK_NEEDS_UPDATE)
        self.assertIn("Signal changed", st_rule.reason or "")

        # 3. Trigger price moved >= 2% -> ACK_NEEDS_UPDATE (auto-reappears!)
        st_price = evaluate_acknowledgement_state(
            ack, "CORE_HEALTHY_HOLD", 310.0, now_utc=t0 + timedelta(days=2)
        )
        self.assertEqual(st_price.status, ACK_NEEDS_UPDATE)
        self.assertIn("Trigger shifted", st_price.reason or "")

        # 4. Snooze expired (> 7 days) -> ACK_NEEDS_UPDATE (auto-reappears!)
        st_exp = evaluate_acknowledgement_state(
            ack, "CORE_HEALTHY_HOLD", 300.0, now_utc=t0 + timedelta(days=8)
        )
        self.assertEqual(st_exp.status, ACK_NEEDS_UPDATE)
        self.assertIn("expired", st_exp.reason or "")

        # 5. Clearing acknowledgement resets to ACK_UNREVIEWED
        self.svc.clear_acknowledged_action(1, "AVGO", BUCKET_CORE)
        active_map = self.svc.get_active_acknowledgements(1, BUCKET_CORE)
        self.assertNotIn("AVGO", active_map)
        self.assertEqual(
            evaluate_acknowledgement_state(active_map.get("AVGO"), "CORE_HEALTHY_HOLD", 300.0).status,
            ACK_UNREVIEWED,
        )

    def test_personal_notes_persistence_isolation_and_bucket_preservation(self):
        # Notes on an unassigned symbol do not pollute get_user_categories
        self.svc.set_user_ticker_notes(1, "mu", "Long-term AI memory thesis intact.")
        self.assertEqual(self.svc.get_user_ticker_notes(1, "MU"), "Long-term AI memory thesis intact.")
        self.assertEqual(self.svc.get_user_ticker_notes(2, "MU"), "")
        self.assertEqual(self.svc.get_user_categories(1), {})

        # Assigning a bucket preserves notes; unassigning a bucket ALSO preserves notes
        self.svc.set_user_category(1, "MU", BUCKET_CORE)
        self.assertEqual(self.svc.get_user_categories(1), {"MU": BUCKET_CORE})
        self.assertEqual(self.svc.get_user_ticker_notes(1, "MU"), "Long-term AI memory thesis intact.")

        self.svc.set_user_category(1, "MU", BUCKET_UNASSIGNED)
        self.assertEqual(self.svc.get_user_categories(1), {})
        self.assertEqual(self.svc.get_user_ticker_notes(1, "MU"), "Long-term AI memory thesis intact.")

        # Clearing notes while unassigned cleans up the row cleanly
        self.svc.set_user_ticker_notes(1, "MU", "   ")
        self.assertEqual(self.svc.get_user_ticker_notes(1, "MU"), "")


if __name__ == "__main__":
    unittest.main()
