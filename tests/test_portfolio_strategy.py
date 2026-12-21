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

from data_processor import TAX_DEFERRED, TAX_ROTH, TAX_TAXABLE, infer_tax_treatment
from models import Base, Users
from portfolio_strategy_service import (
    ACK_ACTIVE,
    ACK_NEEDS_UPDATE,
    ACK_UNREVIEWED,
    BUCKET_CORE,
    BUCKET_MOMENTUM,
    BUCKET_UNASSIGNED,
    POSTURE_WEAK,
    PRIORITY_ON_TRACK,
    PRIORITY_OPPORTUNITY,
    PRIORITY_URGENT,
    QUALITY_STRONG,
    QUALITY_WEAK,
    AccountPositionInput,
    MarketRegimeSnapshot,
    PortfolioStrategyService,
    StockTechnicals,
    build_user_conviction,
    classify_quant_rating,
    compute_bounce_target,
    compute_market_regime,
    compute_stock_technicals,
    evaluate_acknowledgement_state,
    evaluate_core_position,
    evaluate_momentum_position,
    evaluate_pass1_quality,
    evaluate_pass2_technicals,
    evaluate_pass3_account_execution,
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

        # 2. MACD Bearish Cross while up >= 20% (Standard Leash) -> MOMENTUM_MACD_EXHAUSTION (URGENT)
        ev_macd = evaluate_momentum_position(
            "AMD", live_price=125.0, avg_cost=100.0,
            technicals=_make_tech(macd_line=-0.5, macd_signal=0.8, atr_14=2.0),
        )
        self.assertEqual(ev_macd.rule_name, "MOMENTUM_MACD_EXHAUSTION")
        self.assertEqual(ev_macd.priority, PRIORITY_URGENT)
        self.assertAlmostEqual(ev_macd.trailing_stop_pct, 8.0, places=1)
        self.assertLess(ev_macd.trigger_price, 125.0)

        # 3. Rocket Ride (>= 70% gain on Standard Leash, bullish MACD)
        ev_rocket = evaluate_momentum_position(
            "AMD", live_price=175.0, avg_cost=100.0,
            technicals=_make_tech(macd_line=2.0, macd_signal=1.0, atr_14=3.0),
        )
        self.assertEqual(ev_rocket.rule_name, "MOMENTUM_ROCKET_RIDE")
        self.assertAlmostEqual(ev_rocket.trailing_stop_pct, 8.0, places=1)

        # 4. Strong Runner (>= 40% gain on Standard Leash)
        ev_runner = evaluate_momentum_position(
            "AMD", live_price=145.0, avg_cost=100.0,
            technicals=_make_tech(macd_line=2.0, macd_signal=1.0, atr_14=2.0),
        )
        self.assertEqual(ev_runner.rule_name, "MOMENTUM_STRONG_RUNNER")
        self.assertAlmostEqual(ev_runner.trailing_stop_pct, 10.0, places=1)

        # 5. Profit Ratchet (>= 20% gain on Standard Leash) + 2.0x ATR floor clamping on high-volatility stock
        # ATR = 15 on $120 price -> 2.0 * 15 / 120 = 25.0% > 12% base
        ev_ratchet = evaluate_momentum_position(
            "AMD", live_price=120.0, avg_cost=100.0,
            technicals=_make_tech(macd_line=2.0, macd_signal=1.0, atr_14=15.0),
        )
        self.assertEqual(ev_ratchet.rule_name, "MOMENTUM_PROFIT_RATCHET")
        self.assertAlmostEqual(ev_ratchet.trailing_stop_pct, 25.0, places=2)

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
        from models import Users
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

    def test_conviction_persistence_expiry_and_per_account_acknowledgements(self):
        t0 = datetime(2026, 12, 1, 15, 0, 0, tzinfo=timezone.utc)
        self.svc.set_user_conviction(1, "nvda", 5, now_utc=t0)

        # Fresh within 30 days
        conv_fresh = self.svc.get_user_conviction(1, "NVDA", as_of_utc=t0 + timedelta(days=15))
        self.assertTrue(conv_fresh.is_available)
        self.assertFalse(conv_fresh.is_expired)
        self.assertEqual(conv_fresh.score, 5)

        # Fail-closed after 30 days
        conv_exp = self.svc.get_user_conviction(1, "NVDA", as_of_utc=t0 + timedelta(days=31))
        self.assertFalse(conv_exp.is_available)
        self.assertTrue(conv_exp.is_expired)
        self.assertIsNone(conv_exp.score)
        self.assertEqual(conv_exp.raw_score, 5)

        # Unassigning bucket preserves conviction score
        self.svc.set_user_category(1, "NVDA", BUCKET_CORE)
        self.svc.set_user_category(1, "NVDA", BUCKET_UNASSIGNED)
        conv_still = self.svc.get_user_conviction(1, "NVDA", as_of_utc=t0 + timedelta(days=1))
        self.assertTrue(conv_still.is_available)
        self.assertEqual(conv_still.score, 5)

        # Independent per-account order acknowledgements for NVDA in Account 101 vs Account 102
        self.svc.mark_action_acknowledged(
            user_id=1,
            symbol="NVDA",
            bucket=BUCKET_MOMENTUM,
            action_type="ORDER_PLACED",
            rule_name="MOMENTUM_STRONG_RUNNER",
            recommended_price=128.80,
            snooze_days=7,
            now_utc=t0,
            account_id=101,
        )
        self.svc.mark_action_acknowledged(
            user_id=1,
            symbol="NVDA",
            bucket=BUCKET_MOMENTUM,
            action_type="ORDER_PLACED",
            rule_name="MOMENTUM_DOWNSIDE_PLAN",
            recommended_price=131.00,
            snooze_days=7,
            now_utc=t0,
            account_id=102,
        )
        acct_acks = self.svc.get_active_account_acknowledgements(1, BUCKET_MOMENTUM)
        self.assertIn(("NVDA", 101), acct_acks)
        self.assertIn(("NVDA", 102), acct_acks)
        self.assertEqual(acct_acks[("NVDA", 101)].rule_name, "MOMENTUM_STRONG_RUNNER")
        self.assertEqual(acct_acks[("NVDA", 102)].rule_name, "MOMENTUM_DOWNSIDE_PLAN")

        # Clearing account 101 leaves account 102 intact!
        self.svc.clear_acknowledged_action(1, "NVDA", BUCKET_MOMENTUM, account_id=101)
        acct_acks_after = self.svc.get_active_account_acknowledgements(1, BUCKET_MOMENTUM)
        self.assertNotIn(("NVDA", 101), acct_acks_after)
        self.assertIn(("NVDA", 102), acct_acks_after)


class TestPart2ThreePassAndMultiAccount(unittest.TestCase):
    def test_market_regime_and_rs_vs_spy_outperformer_in_correction(self):
        # Empty SPY df fails closed
        empty_regime = compute_market_regime(None)
        self.assertFalse(empty_regime.is_available)

        # Construct SPY down -10% over last 20 bars, IWM down -13%, VIX at 28
        spy_closes = np.concatenate([np.linspace(500.0, 550.0, 230), np.linspace(550.0, 495.0, 21)])
        iwm_closes = np.concatenate([np.linspace(200.0, 220.0, 230), np.linspace(220.0, 191.4, 21)])
        vix_closes = np.concatenate([np.full(245, 16.0), np.linspace(18.0, 28.0, 6)])

        regime = compute_market_regime(
            _make_ohlc(spy_closes),
            _make_ohlc(iwm_closes),
            _make_ohlc(vix_closes),
        )
        self.assertTrue(regime.is_available)
        self.assertAlmostEqual(regime.spy_ret_20d_pct, -10.0, delta=0.5)
        self.assertAlmostEqual(regime.vix_level, 28.0, places=1)
        self.assertLess(regime.iwm_vs_spy_20d_pct, -2.0)

        # Stock down only -5% while SPY is down -10% -> +5% RS Outperforming!
        tech = _make_tech(ret_20d_pct=-5.0, ret_60d_pct=4.0, sma_200=250.0, high_52=330.0)
        p1 = evaluate_pass1_quality(
            symbol="AVGO",
            live_price=300.0,
            technicals=tech,
            market_regime=regime,
        )
        self.assertEqual(p1.rs_label, "Outperforming")
        self.assertGreater(p1.rs_20d_pct, 4.0)
        self.assertEqual(p1.quality_grade, QUALITY_STRONG)

    def test_pass1_conviction_divergence_never_suppresses_weak_quality(self):
        t0 = datetime(2026, 12, 10, 12, 0, 0, tzinfo=timezone.utc)
        high_conv = build_user_conviction(5, updated_at=t0, as_of_utc=t0 + timedelta(days=5))
        low_quant = QuantRatingResult(
            raw_symbol="MU", matched_symbol="MU", asset_class="STOCK", name="Micron",
            quant_rating=1.8, sa_analyst_rating=2.5, wall_street_rating=3.0, quant_ranking=4000,
            uploaded_at=t0, is_stale=False, is_available=True,
        )
        weak_tech = _make_tech(symbol="MU", sma_200=120.0, high_52=150.0, ret_20d_pct=-14.0)
        p1 = evaluate_pass1_quality(
            symbol="MU",
            live_price=95.0,
            technicals=weak_tech,
            quant_rating_result=low_quant,
            conviction=high_conv,
        )
        self.assertEqual(p1.quality_grade, QUALITY_WEAK)
        self.assertIsNotNone(p1.divergence_warning)
        self.assertIn("Conviction vs. Market Divergence", p1.divergence_warning)

        # Expired conviction produces no divergence warning (fail-closed)
        expired_conv = build_user_conviction(5, updated_at=t0, as_of_utc=t0 + timedelta(days=35))
        self.assertTrue(expired_conv.is_expired)
        p1_exp = evaluate_pass1_quality(
            symbol="MU",
            live_price=95.0,
            technicals=weak_tech,
            quant_rating_result=low_quant,
            conviction=expired_conv,
        )
        self.assertIsNone(p1_exp.divergence_warning)

    def test_pass2_explicit_bounce_target_and_downside_wording(self):
        tech = _make_tech(
            symbol="AMD", ema_20=92.50, sma_50=98.00, sma_50_slope_pct=-3.5, low_10=82.0, atr_14=2.5
        )
        b_price, b_label = compute_bounce_target(85.0, tech)
        self.assertAlmostEqual(b_price, 92.50, places=2)
        self.assertEqual(b_label, "20-Day EMA")
        self.assertGreater(b_price, 85.0)

        p2 = evaluate_pass2_technicals("AMD", 85.0, tech, bucket=BUCKET_MOMENTUM)
        self.assertEqual(p2.posture, POSTURE_WEAK)
        self.assertAlmostEqual(p2.bounce_target_price, 92.50, places=2)
        self.assertLess(p2.structural_floor, 85.0)

        # Momentum downside wording must include the explicit dollar bounce price
        mom = evaluate_momentum_position("AMD", live_price=85.0, avg_cost=100.0, technicals=tech)
        self.assertIn("$92.50", mom.recommended_order_summary)
        self.assertIn("20-Day EMA", mom.recommended_order_summary)

    def test_pass3_multi_account_execution_tailored_per_account(self):
        # Same healthy uptrending stock NVDA at $140 held in two accounts with different cost bases
        tech = _make_tech(
            symbol="NVDA", ema_20=138.0, sma_50=130.0, sma_50_slope_pct=3.0,
            sma_100=120.0, sma_200=110.0, high_52=145.0, low_10=133.0, atr_14=3.0,
            macd_line=2.0, macd_signal=1.0, ret_20d_pct=8.0,
        )
        p1 = evaluate_pass1_quality("NVDA", 140.0, tech)
        p2 = evaluate_pass2_technicals("NVDA", 140.0, tech, bucket=BUCKET_MOMENTUM)

        # Account 1: Rollover IRA bought early at $100 (+40% gain -> Strong Runner Trailing Stop)
        acct_ira = AccountPositionInput(
            account_id=101,
            account_number="Rollover IRA *2222",
            tax_treatment=TAX_DEFERRED,
            quantity=10.0,
            avg_cost=100.0,
            basis=1000.0,
        )
        # Account 2: ROTH IRA bought high at $165 (-15.2% loss -> Downside Action Plan w/ explicit bounce price)
        acct_roth = AccountPositionInput(
            account_id=102,
            account_number="ROTH IRA *3333",
            tax_treatment=TAX_ROTH,
            quantity=5.0,
            avg_cost=165.0,
            basis=825.0,
        )

        plan_ira = evaluate_pass3_account_execution(
            "NVDA", BUCKET_MOMENTUM, 140.0, acct_ira, tech, p1, p2
        )
        plan_roth = evaluate_pass3_account_execution(
            "NVDA", BUCKET_MOMENTUM, 140.0, acct_roth, tech, p1, p2
        )
        self.assertEqual(plan_ira.rule_name, "MOMENTUM_STRONG_RUNNER")
        self.assertEqual(plan_ira.order_type, "TRAILING STOP %")
        self.assertIn("Sell Trailing Stop % (GTC) 10 sh", plan_ira.recommended_order_summary)
        self.assertEqual(plan_roth.rule_name, "MOMENTUM_DOWNSIDE_PLAN")
        self.assertIn(plan_roth.order_type, ("SELL BRACKET OCO + STOP", "SELL STOP (GTC)"))
        self.assertIn("$", plan_roth.recommended_order_summary)
        self.assertLess(plan_roth.trigger_price, 140.0)

    def test_infer_tax_treatment(self):
        self.assertEqual(infer_tax_treatment("ROTH IRA *3333"), TAX_ROTH)
        self.assertEqual(infer_tax_treatment("Rollover IRA *2222"), TAX_DEFERRED)
        self.assertEqual(infer_tax_treatment("401(k) Plan *9999"), TAX_DEFERRED)
        self.assertEqual(infer_tax_treatment("Individual - TOD *1111"), TAX_TAXABLE)
        self.assertEqual(infer_tax_treatment("Joint Brokerage"), TAX_TAXABLE)


class TestBundleAStrategyFixesThesisAndGameplan(unittest.TestCase):
    """Verify Bundle A: Early Recovery / Falling Knife fix, strict below-price floors,
    bracketed recovery add zones, Core Thesis Decisions (45d live re-eval), bulk convictions,
    and After-Hours Gameplan checklist persistence."""

    def setUp(self):
        from models import Users
        self.engine = create_engine("sqlite:///:memory:")
        Base.metadata.create_all(self.engine)
        self.Session = sessionmaker(bind=self.engine)
        self.session = self.Session()
        self.user_a = Users(email="usera@test.local", role="admin")
        self.user_b = Users(email="userb@test.local", role="user")
        self.session.add_all([self.user_a, self.user_b])
        self.session.commit()
        self.svc = PortfolioStrategyService(self.session)

    def tearDown(self):
        self.session.close()
        self.engine.dispose()

    def test_v_recovery_amd_scenario_not_falling_knife_and_bracketed_adds(self):
        from portfolio_strategy_service import MarketRegimeSnapshot, POSTURE_RECOVERY, QUALITY_STRONG

        # Build a V-shaped recovery OHLCV series: sharp drop then strong rally above 20 EMA & 50 SMA
        # while lagging 50-day SMA 10-day slope is still strongly negative (< -5%)
        prices = [650.0] * 180 + [640.0 - i * 8.0 for i in range(30)] + [400.0 + i * 7.5 for i in range(16)]
        df = _make_ohlc(np.array(prices, dtype=float))
        live_p = float(prices[-1])
        tech = compute_stock_technicals("AMD", df, live_price=live_p)
        self.assertTrue(tech.is_available)
        self.assertGreater(live_p, tech.ema_20)
        self.assertGreater(live_p, tech.sma_50)
        # Critical fix: NEVER call an active recovery above 20 EMA & 50 SMA a Falling Knife!
        self.assertFalse(tech.is_falling_knife)
        self.assertIn("Early Recovery", tech.trend_label)

        # Pass 2 classifies as Early Recovery with strictly below-price Floor, Pullback Add <= live,
        # and Confirmation Add > live!
        p2 = evaluate_pass2_technicals("AMD", live_p, tech, bucket=BUCKET_CORE)
        self.assertEqual(p2.posture, POSTURE_RECOVERY)
        self.assertIsNotNone(p2.structural_floor)
        self.assertLess(p2.structural_floor, live_p)
        self.assertIsNotNone(p2.buy_zone_high)
        self.assertLessEqual(p2.buy_zone_high, live_p)
        self.assertIsNotNone(p2.confirm_add_price)
        self.assertGreater(p2.confirm_add_price, live_p)

        # Pass 1 recognizes Strong (Recovering) when above 200 SMA, Quant > 3.5, Outperforming SPY
        amd_like = StockTechnicals(
            symbol="AMD", bar_count=250, latest_bar_date="2026-12-18",
            ema_20=458.05, sma_50=494.03, sma_50_slope_pct=-6.94,
            sma_100=510.25, sma_200=452.35, high_52=658.52,
            rsi_14=57.64, macd_line=-6.9, macd_signal=-18.11,
            atr_14=22.0, adx_14=17.5, plus_di=31.2, minus_di=21.1,
            is_falling_knife=False, trend_label="🔄 Early Recovery",
            fetched_at=datetime.now(timezone.utc), is_available=True,
            low_10=410.0, high_20=515.0, ret_20d_pct=4.83, ret_60d_pct=-5.0,
        )
        spy_regime = MarketRegimeSnapshot(
            spy_price=600.0, spy_sma_50=590.0, spy_sma_200=560.0,
            spy_ret_1d_pct=0.4, spy_ret_20d_pct=1.94, spy_ret_60d_pct=4.0,
            spy_trend_label="🟢 Bullish", vix_level=16.0, vix_5d_change_pct=-5.0,
            iwm_vs_spy_1d_pct=0.2, iwm_vs_spy_20d_pct=1.0, breadth_label="🟢 Broad",
            fetched_at=datetime.now(timezone.utc), is_available=True,
        )
        q_buy = QuantRatingResult(
            raw_symbol="AMD", matched_symbol="AMD", asset_class="STOCK",
            name="AMD", quant_rating=4.99, sa_analyst_rating=4.0, wall_street_rating=4.2,
            quant_ranking=10, uploaded_at=datetime.now(timezone.utc), is_stale=False, is_available=True,
        )
        p1 = evaluate_pass1_quality("AMD", 512.84, amd_like, quant_rating_result=q_buy, market_regime=spy_regime)
        self.assertEqual(p1.quality_grade, QUALITY_STRONG)
        self.assertIn("Recovering", p1.quality_badge)

    def test_present_tense_guardrail_floor_always_strictly_below_live_price(self):
        # Even deep below 200 SMA and -40% off 52W High, review_floor MUST be strictly < live_price
        deep_dip = _make_tech(
            symbol="DIP", ema_20=62.0, sma_50=70.0, sma_50_slope_pct=-3.0,
            sma_100=80.0, sma_200=90.0, high_52=100.0, low_10=58.0, atr_14=3.0,
            rsi_14=38.0, is_falling_knife=False,
        )
        ev = evaluate_core_position("DIP", live_price=60.0, technicals=deep_dip)
        self.assertIsNotNone(ev.zones.review_floor)
        self.assertLess(ev.zones.review_floor, 60.0)
        if ev.zones.buy_zone_low is not None:
            self.assertLessEqual(ev.zones.buy_zone_low, 60.0)

    def test_core_thesis_decisions_guardrail_retrigger_and_45d_live_reeval(self):
        from portfolio_strategy_service import THESIS_EXIT_PLAN, THESIS_INTACT

        now = datetime(2026, 12, 19, 15, 0, tzinfo=timezone.utc)
        # Structurally impaired: -26.9% off 52W High (700 -> 512) triggers Core Thesis Review
        tech_impaired = _make_tech(
            symbol="AMD", ema_20=458.0, sma_50=494.0, sma_50_slope_pct=-6.0,
            sma_100=510.0, sma_200=452.0, high_52=700.0, low_10=420.0, atr_14=20.0,
            rsi_14=57.0, is_falling_knife=False,
        )

        # 1. Confirm Thesis Intact with guardrail $452.00 -> transitions to Thesis Confirmed
        ev_confirmed = evaluate_core_position(
            "AMD", live_price=512.0, technicals=tech_impaired,
            thesis_status=THESIS_INTACT, thesis_guardrail_price=452.0,
            thesis_decided_at=now - timedelta(days=5), as_of_utc=now,
        )
        self.assertEqual(ev_confirmed.rule_name, "CORE_THESIS_CONFIRMED")
        self.assertEqual(ev_confirmed.status_badge, "🛡️ Thesis Confirmed")
        self.assertAlmostEqual(ev_confirmed.trigger_price, 452.0, places=2)

        # 2. Live price breaks guardrail floor ($445 < $452) -> auto-retriggers Thesis Review!
        ev_broke = evaluate_core_position(
            "AMD", live_price=445.0, technicals=tech_impaired,
            thesis_status=THESIS_INTACT, thesis_guardrail_price=452.0,
            thesis_decided_at=now - timedelta(days=5), as_of_utc=now,
        )
        self.assertEqual(ev_broke.rule_name, "CORE_THESIS_REVIEW")
        self.assertTrue(ev_broke.thesis_decision.is_retriggered)
        self.assertIn("452.00", ev_broke.thesis_decision.retrigger_reason)

        # 3. 45+ days elapsed AND still impaired -> resurfaces Thesis Review
        ev_expired_impaired = evaluate_core_position(
            "AMD", live_price=512.0, technicals=tech_impaired,
            thesis_status=THESIS_INTACT, thesis_guardrail_price=452.0,
            thesis_decided_at=now - timedelta(days=46), as_of_utc=now,
        )
        self.assertEqual(ev_expired_impaired.rule_name, "CORE_THESIS_REVIEW")
        self.assertTrue(ev_expired_impaired.thesis_decision.is_retriggered)

        # 4. 45+ days elapsed BUT stock healed (<20% off 52W High, above 200 SMA) -> NO false alarm!
        tech_healed = _make_tech(
            symbol="AMD", ema_20=590.0, sma_50=560.0, sma_50_slope_pct=3.0,
            sma_100=530.0, sma_200=480.0, high_52=658.0, low_10=570.0, atr_14=15.0,
            rsi_14=60.0, is_falling_knife=False,
        )
        ev_healed = evaluate_core_position(
            "AMD", live_price=600.0, technicals=tech_healed,
            thesis_status=THESIS_INTACT, thesis_guardrail_price=452.0,
            thesis_decided_at=now - timedelta(days=50), as_of_utc=now,
        )
        self.assertEqual(ev_healed.rule_name, "CORE_HEALTHY_HOLD")
        self.assertFalse(ev_healed.thesis_decision.is_retriggered)

        # 5. Thesis Exit Plan -> switches to orderly Exit / Trim Plan
        ev_exit = evaluate_core_position(
            "AMD", live_price=512.0, technicals=tech_impaired,
            thesis_status=THESIS_EXIT_PLAN, thesis_guardrail_price=None,
            thesis_decided_at=now - timedelta(days=1), as_of_utc=now,
        )
        self.assertEqual(ev_exit.rule_name, "CORE_THESIS_EXIT_PLAN")
        self.assertEqual(ev_exit.status_badge, "✂️ Exit / Trim Plan")
        self.assertLess(ev_exit.trigger_price, 512.0)

    def test_bulk_convictions_thesis_persistence_and_gameplan_isolation(self):
        from portfolio_strategy_service import THESIS_INTACT

        # Bulk convictions (None = Not Rated, 1-5 = rated)
        cnt = self.svc.bulk_set_user_convictions(self.user_a.id, {"AMD": 5, "NVDA": 4, "CSTM": None})
        self.assertEqual(cnt, 3)
        convs = self.svc.get_all_user_convictions(self.user_a.id)
        self.assertEqual(convs["AMD"].score, 5)
        self.assertEqual(convs["NVDA"].score, 4)
        self.assertNotIn("CSTM", convs)

        # Clear AMD back to Not Rated
        self.svc.bulk_set_user_convictions(self.user_a.id, {"AMD": None})
        convs2 = self.svc.get_all_user_convictions(self.user_a.id)
        self.assertNotIn("AMD", convs2)

        # Thesis decision persistence & clear when moved to Momentum
        self.svc.set_user_category(self.user_a.id, "AMD", BUCKET_CORE)
        self.svc.set_user_thesis_decision(self.user_a.id, "AMD", THESIS_INTACT, guardrail_price=452.35)
        decisions = self.svc.get_all_user_thesis_decisions(self.user_a.id)
        self.assertEqual(decisions["AMD"][0], THESIS_INTACT)
        self.assertAlmostEqual(decisions["AMD"][1], 452.35, places=2)
        self.assertEqual(self.svc.get_all_user_thesis_decisions(self.user_b.id), {})

        self.svc.set_user_category(self.user_a.id, "AMD", BUCKET_MOMENTUM)
        self.assertNotIn("AMD", self.svc.get_all_user_thesis_decisions(self.user_a.id))

        # After-Hours Gameplan Checklist CRUD & strict user isolation
        item_a1 = self.svc.add_gameplan_item(self.user_a.id, "Buy 25 AMD above $515 after 10 AM", symbol="amd")
        item_a2 = self.svc.add_gameplan_item(self.user_a.id, "Check TQQQ ADX at noon")
        item_b1 = self.svc.add_gameplan_item(self.user_b.id, "User B task", symbol="MSFT")

        a_active = self.svc.get_active_gameplan_items(self.user_a.id)
        self.assertEqual([i.id for i in a_active], [item_a1.id, item_a2.id])
        self.assertEqual(a_active[0].symbol, "AMD")

        # User B cannot complete User A's item
        self.assertFalse(self.svc.complete_gameplan_item(self.user_b.id, item_a1.id))
        # User A completes item_a1 -> disappears from active list
        self.assertTrue(self.svc.complete_gameplan_item(self.user_a.id, item_a1.id))
        self.assertEqual([i.id for i in self.svc.get_active_gameplan_items(self.user_a.id)], [item_a2.id])
        # User B still has their item untouched
        self.assertEqual([i.id for i in self.svc.get_active_gameplan_items(self.user_b.id)], [item_b1.id])


class TestBundleCLogicCalibrationAndDoNotTrade(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite:///:memory:")
        Base.metadata.create_all(self.engine)
        self.Session = sessionmaker(bind=self.engine)
        self.session = self.Session()
        self.user = Users(email="bundlec@example.com", role="user")
        self.session.add(self.user)
        self.session.commit()
        self.svc = PortfolioStrategyService(self.session)

    def tearDown(self):
        self.session.close()
        self.engine.dispose()

    def test_do_not_trade_bucket_persistence_and_notes(self):
        from portfolio_strategy_service import (
            ASSIGNABLE_BUCKETS,
            BUCKET_DO_NOT_TRADE,
            THESIS_INTACT,
        )

        self.assertIn(BUCKET_DO_NOT_TRADE, ASSIGNABLE_BUCKETS)

        # Assign to Core with a Thesis Decision, then move to Do Not Trade -> clears thesis decision
        self.svc.set_user_category(self.user.id, "F", BUCKET_CORE)
        self.svc.set_user_thesis_decision(self.user.id, "F", THESIS_INTACT, guardrail_price=10.50)
        self.svc.set_user_ticker_notes(self.user.id, "F", "Wheel Strategy — selling monthly covered calls")

        self.svc.set_user_category(self.user.id, "F", BUCKET_DO_NOT_TRADE)
        cats = self.svc.get_user_categories(self.user.id)
        self.assertEqual(cats["F"], BUCKET_DO_NOT_TRADE)
        self.assertNotIn("F", self.svc.get_all_user_thesis_decisions(self.user.id))
        notes = self.svc.get_all_user_notes(self.user.id)
        self.assertIn("Wheel Strategy", notes["F"])

        # Bulk assign also supports Do Not Trade
        cnt = self.svc.bulk_set_user_categories(self.user.id, {"RGTI": BUCKET_DO_NOT_TRADE})
        self.assertEqual(cnt, 1)
        self.assertEqual(self.svc.get_user_categories(self.user.id)["RGTI"], BUCKET_DO_NOT_TRADE)

    def test_multi_signal_pass1_and_sector_etf_relative_strength(self):
        from fundamentals_service import FundamentalsSnapshot
        from portfolio_strategy_service import resolve_sector_etf

        self.assertEqual(resolve_sector_etf(sector="Technology"), "XLK")
        self.assertEqual(resolve_sector_etf(sector_industry="Semiconductors"), "XLK")
        self.assertEqual(resolve_sector_etf(sector="Financial Services"), "XLF")
        self.assertEqual(resolve_sector_etf(sector="Energy"), "XLE")

        now = datetime.now(timezone.utc)
        regime = MarketRegimeSnapshot(
            spy_price=580.0, spy_sma_50=590.0, spy_sma_200=560.0,
            spy_ret_1d_pct=-0.5, spy_ret_20d_pct=-6.0, spy_ret_60d_pct=-2.0,
            spy_trend_label="🟡 Pullback", vix_level=24.0, vix_5d_change_pct=12.0,
            iwm_vs_spy_1d_pct=-0.2, iwm_vs_spy_20d_pct=-1.0, breadth_label="🟡 Mixed",
            fetched_at=now, is_available=True,
            sector_ret_20d={"XLK": -8.0},
        )
        q_strong = QuantRatingResult(
            raw_symbol="MU", matched_symbol="MU", asset_class="STOCK", name="Micron",
            quant_rating=4.85, sa_analyst_rating=4.2, wall_street_rating=4.5,
            quant_ranking=5, uploaded_at=now, is_stale=False, is_available=True,
            sector_industry="Semiconductors",
            metrics={"factor_grades": {"growth": "A", "profitability": "A-", "eps_revisions": "A+"}},
        )
        fund_strong = FundamentalsSnapshot(
            raw_symbol="MU", provider_symbol="MU", fetched_at=now, is_available=True,
            sector="Technology", industry="Semiconductors",
            recommendation_mean=1.6, analyst_count=28,
        )
        # Stock down -4% over 20d while SPY -6% and XLK -8% -> Outperforming both!
        tech_mu = StockTechnicals(
            symbol="MU", bar_count=250, latest_bar_date="2026-12-18",
            ema_20=102.0, sma_50=100.0, sma_50_slope_pct=1.0,
            sma_100=96.0, sma_200=92.0, high_52=120.0, rsi_14=55.0,
            macd_line=1.2, macd_signal=0.8, atr_14=3.0, adx_14=24.0, plus_di=28.0, minus_di=18.0,
            is_falling_knife=False, trend_label="📈 Bullish Uptrend",
            fetched_at=now, is_available=True, low_10=99.0, high_20=110.0,
            ret_20d_pct=-4.0, ret_60d_pct=2.0,
        )
        p1 = evaluate_pass1_quality(
            "MU", 105.0, tech_mu, quant_rating_result=q_strong, market_regime=regime, fundamentals=fund_strong
        )
        self.assertEqual(p1.quality_grade, QUALITY_STRONG)
        self.assertIsNotNone(p1.composite_score)
        self.assertGreaterEqual(p1.composite_score, 4.0)
        self.assertIsNotNone(p1.analyst_consensus_score)
        self.assertGreaterEqual(p1.analyst_consensus_score, 4.0)
        self.assertIsNotNone(p1.factor_health_score)
        self.assertGreaterEqual(p1.factor_health_score, 4.3)
        self.assertEqual(p1.sector_etf, "XLK")
        self.assertAlmostEqual(p1.rs_sector_20d_pct, 4.0, places=1)
        self.assertEqual(p1.rs_sector_label, "Outperforming")

        # Partial missing data (no Quant, no Factor Grades) still re-normalizes cleanly over Yahoo + RS
        p1_partial = evaluate_pass1_quality(
            "MU", 105.0, tech_mu, quant_rating_result=None, market_regime=regime, fundamentals=fund_strong
        )
        self.assertIsNotNone(p1_partial.composite_score)
        self.assertEqual(p1_partial.quality_grade, QUALITY_STRONG)

    def test_market_and_sector_aware_core_thesis_review_triggers(self):
        from fundamentals_service import FundamentalsSnapshot

        now = datetime.now(timezone.utc)
        stressed_regime = MarketRegimeSnapshot(
            spy_price=550.0, spy_sma_50=585.0, spy_sma_200=560.0,
            spy_ret_1d_pct=-1.2, spy_ret_20d_pct=-10.0, spy_ret_60d_pct=-8.0,
            spy_trend_label="🔴 Downtrend", vix_level=29.0, vix_5d_change_pct=35.0,
            iwm_vs_spy_1d_pct=-0.5, iwm_vs_spy_20d_pct=-2.0, breadth_label="🔴 Narrow",
            fetched_at=now, is_available=True,
            sector_ret_20d={"XLK": -14.0},
        )
        fund_tech = FundamentalsSnapshot(
            raw_symbol="AVGO", provider_symbol="AVGO", fetched_at=now, is_available=True,
            sector="Technology", recommendation_mean=1.7, analyst_count=30,
        )
        q_ok = QuantRatingResult(
            raw_symbol="AVGO", matched_symbol="AVGO", asset_class="STOCK", name="Broadcom",
            quant_rating=4.5, sa_analyst_rating=4.0, wall_street_rating=4.5,
            quant_ranking=12, uploaded_at=now, is_stale=False, is_available=True,
        )

        # Case 1: Down -26% off 52W high & slightly below 200 SMA during a broad -10% SPY / -14% XLK selloff,
        # BUT stock is only down -8% over 20d (outperforming SPY by +2% and XLK by +6%) -> NO false Thesis Review!
        tech_outperf_dip = StockTechnicals(
            symbol="AVGO", bar_count=250, latest_bar_date="2026-12-18",
            ema_20=145.0, sma_50=155.0, sma_50_slope_pct=-2.0,
            sma_100=160.0, sma_200=152.0, high_52=200.0, rsi_14=46.0,
            macd_line=-1.0, macd_signal=-2.0, atr_14=5.0, adx_14=20.0, plus_di=20.0, minus_di=22.0,
            is_falling_knife=False, trend_label="🔄 Early Recovery",
            fetched_at=now, is_available=True, low_10=138.0, high_20=154.0,
            ret_20d_pct=-8.0, ret_60d_pct=-12.0,
        )
        p1_ok = evaluate_pass1_quality(
            "AVGO", 148.0, tech_outperf_dip, quant_rating_result=q_ok,
            market_regime=stressed_regime, fundamentals=fund_tech,
        )
        ev_no_false = evaluate_core_position(
            "AVGO", live_price=148.0, technicals=tech_outperf_dip,
            quant_rating_result=q_ok, pass1=p1_ok, fundamentals=fund_tech,
        )
        self.assertNotEqual(ev_no_false.rule_name, "CORE_THESIS_REVIEW")

        # Case 2: Same -26% dip, but lagging SPY by -8% AND lagging XLK by -4% -> DOES trigger Thesis Review!
        tech_laggard = StockTechnicals(
            symbol="AVGO", bar_count=250, latest_bar_date="2026-12-18",
            ema_20=156.0, sma_50=165.0, sma_50_slope_pct=-3.0,
            sma_100=170.0, sma_200=152.0, high_52=200.0, rsi_14=34.0,
            macd_line=-4.0, macd_signal=-2.0, atr_14=5.0, adx_14=26.0, plus_di=14.0, minus_di=32.0,
            is_falling_knife=True, trend_label="🔪 Falling Knife",
            fetched_at=now, is_available=True, low_10=144.0, high_20=168.0,
            ret_20d_pct=-18.0, ret_60d_pct=-22.0,
        )
        p1_lag = evaluate_pass1_quality(
            "AVGO", 148.0, tech_laggard, quant_rating_result=q_ok,
            market_regime=stressed_regime, fundamentals=fund_tech,
        )
        ev_lag = evaluate_core_position(
            "AVGO", live_price=148.0, technicals=tech_laggard,
            quant_rating_result=q_ok, pass1=p1_lag, fundamentals=fund_tech,
        )
        self.assertEqual(ev_lag.rule_name, "CORE_THESIS_REVIEW")

        # Case 3: Catastrophic -36% off 52W High ALWAYS fires Thesis Review even if outperforming
        tech_catastrophic = StockTechnicals(
            symbol="AVGO", bar_count=250, latest_bar_date="2026-12-18",
            ema_20=126.0, sma_50=135.0, sma_50_slope_pct=-4.0,
            sma_100=150.0, sma_200=140.0, high_52=200.0, rsi_14=42.0,
            macd_line=-1.0, macd_signal=-2.0, atr_14=5.0, adx_14=22.0, plus_di=18.0, minus_di=25.0,
            is_falling_knife=False, trend_label="📉 Downtrend",
            fetched_at=now, is_available=True, low_10=120.0, high_20=134.0,
            ret_20d_pct=-8.0, ret_60d_pct=-20.0,
        )
        ev_cat = evaluate_core_position(
            "AVGO", live_price=128.0, technicals=tech_catastrophic,
            quant_rating_result=q_ok, pass1=p1_ok, fundamentals=fund_tech,
        )
        self.assertEqual(ev_cat.rule_name, "CORE_THESIS_REVIEW")

        # Case 4: Fundamental Wall Street downgrade (rec_mean=3.8 => 2.2/5 < 2.8 with >= 5 analysts) ALWAYS fires
        fund_downgrade = FundamentalsSnapshot(
            raw_symbol="AVGO", provider_symbol="AVGO", fetched_at=now, is_available=True,
            sector="Technology", recommendation_mean=3.8, analyst_count=12,
        )
        ev_ws = evaluate_core_position(
            "AVGO", live_price=185.0, technicals=_make_tech(sma_200=160.0, high_52=200.0),
            quant_rating_result=q_ok, fundamentals=fund_downgrade,
        )
        self.assertEqual(ev_ws.rule_name, "CORE_THESIS_REVIEW")

    def test_conviction_scaled_momentum_leash_and_decisive_50sma_check(self):
        from portfolio_strategy_service import build_user_conviction

        now = datetime.now(timezone.utc)
        conv_high = build_user_conviction(5, now, as_of_utc=now)
        conv_low = build_user_conviction(2, now, as_of_utc=now)
        conv_none = build_user_conviction(None, None, as_of_utc=now)

        # Up +26% with bearish MACD cross & ATR = 3.0 on $126 price
        tech_macd = _make_tech(macd_line=-0.4, macd_signal=0.6, atr_14=3.0)

        # High Conviction (5/5): Wide Leash -> NO MACD hair-trigger stop; trails at 14% (Wide Tier 1 >= +25%)
        ev_hi = evaluate_momentum_position("NVDA", 126.0, 100.0, tech_macd, conviction=conv_high)
        self.assertEqual(ev_hi.rule_name, "MOMENTUM_PROFIT_RATCHET")
        self.assertAlmostEqual(ev_hi.trailing_stop_pct, 14.0, places=1)
        self.assertIn("Wide Leash", ev_hi.leash_label)

        # Not Rated (Standard Leash): MACD hair-trigger fires at 8.0%
        ev_std = evaluate_momentum_position("NVDA", 126.0, 100.0, tech_macd, conviction=conv_none)
        self.assertEqual(ev_std.rule_name, "MOMENTUM_MACD_EXHAUSTION")
        self.assertAlmostEqual(ev_std.trailing_stop_pct, 8.0, places=1)
        self.assertIn("Standard Leash", ev_std.leash_label)

        # Low Conviction (2/5): Tight Leash -> MACD hair-trigger fires at 6.0% (1.5*3/126 = 3.6% < 6.0%)
        ev_lo = evaluate_momentum_position("NVDA", 126.0, 100.0, tech_macd, conviction=conv_low)
        self.assertEqual(ev_lo.rule_name, "MOMENTUM_MACD_EXHAUSTION")
        self.assertAlmostEqual(ev_lo.trailing_stop_pct, 6.0, places=1)
        self.assertIn("Tight Leash", ev_lo.leash_label)

        # Tiny wick below 50 SMA (live=99.0 vs sma_50=100.0, atr_14=3.0 -> only 0.33x ATR below 50 SMA)
        # while still above -10% cost stop -> should NOT whipsaw into URGENT MOMENTUM_DOWNSIDE_PLAN!
        tech_tiny_wick = _make_tech(
            ema_20=99.5, sma_50=100.0, sma_50_slope_pct=-0.3,
            low_10=96.0, atr_14=3.0, is_falling_knife=False,
        )
        ev_wick = evaluate_momentum_position("NVDA", 99.0, 100.0, tech_tiny_wick, conviction=conv_none)
        self.assertEqual(ev_wick.rule_name, "MOMENTUM_ACTIVE_PROTECTION")
        self.assertEqual(ev_wick.priority, PRIORITY_ON_TRACK)

    def test_confirmed_core_thesis_natural_bracket_copy(self):
        from portfolio_strategy_service import THESIS_INTACT

        now = datetime(2026, 12, 19, 15, 0, tzinfo=timezone.utc)
        tech_rec = _make_tech(
            symbol="AMD", ema_20=458.0, sma_50=494.0, sma_50_slope_pct=-6.0,
            sma_100=510.0, sma_200=452.0, high_52=700.0, low_10=420.0, atr_14=20.0,
            rsi_14=57.0, is_falling_knife=False,
        )
        ev = evaluate_core_position(
            "AMD", live_price=512.0, technicals=tech_rec,
            thesis_status=THESIS_INTACT, thesis_guardrail_price=452.0,
            thesis_decided_at=now - timedelta(days=3), as_of_utc=now,
        )
        self.assertEqual(ev.rule_name, "CORE_THESIS_CONFIRMED")
        self.assertNotIn("Confirm whether your thesis", ev.position_plan)
        self.assertIn("Thesis confirmed", ev.position_plan)
        self.assertIn("holding existing shares", ev.position_plan)
        self.assertIn("452.00", ev.position_plan)
        self.assertIn("Since the thesis is intact", ev.forward_add_note)

    def test_mu_strong_recovery_and_ijr_pass3_sync(self):
        from fundamentals_service import FundamentalsSnapshot
        from portfolio_strategy_service import QUALITY_NEUTRAL

        now = datetime.now(timezone.utc)
        regime = MarketRegimeSnapshot(
            spy_price=590.0, spy_sma_50=585.0, spy_sma_200=560.0,
            spy_ret_1d_pct=0.2, spy_ret_20d_pct=-1.0, spy_ret_60d_pct=2.0,
            spy_trend_label="🟢 Bullish", vix_level=18.0, vix_5d_change_pct=-3.0,
            iwm_vs_spy_1d_pct=0.0, iwm_vs_spy_20d_pct=-0.5, breadth_label="🟡 Mixed",
            fetched_at=now, is_available=True,
            sector_ret_20d={"XLK": 1.8},
        )

        # Scenario 1: MU — -35.7% off 52W High ($1,254.61 -> $806.37), but surging +14.9% vs SPY,
        # +12.1% vs XLK, Quant 4.99, Composite ~4.7/5, above 20 EMA & 200 SMA (Early Recovery), Conv 5/5
        tech_mu = StockTechnicals(
            symbol="MU", bar_count=250, latest_bar_date="2026-12-19",
            ema_20=760.0, sma_50=790.0, sma_50_slope_pct=-4.0,
            sma_100=860.0, sma_200=740.0, high_52=1254.61, rsi_14=58.0,
            macd_line=5.0, macd_signal=-2.0, atr_14=32.0, adx_14=22.0, plus_di=30.0, minus_di=18.0,
            is_falling_knife=False, trend_label="🔄 Early Recovery",
            fetched_at=now, is_available=True, low_10=710.0, high_20=860.0,
            ret_20d_pct=13.9, ret_60d_pct=-8.0,
        )
        q_mu = QuantRatingResult(
            raw_symbol="MU", matched_symbol="MU", asset_class="STOCK", name="Micron",
            quant_rating=4.99, sa_analyst_rating=4.5, wall_street_rating=4.7,
            quant_ranking=1, uploaded_at=now, is_stale=False, is_available=True,
            sector_industry="Semiconductors",
            metrics={"factor_grades": {"growth": "A+", "profitability": "A", "eps_revisions": "A+"}},
        )
        f_mu = FundamentalsSnapshot(
            raw_symbol="MU", provider_symbol="MU", fetched_at=now, is_available=True,
            sector="Technology", recommendation_mean=1.4, analyst_count=35,
            target_mean_price=1300.0,
        )
        conv_5 = build_user_conviction(5, now, as_of_utc=now)

        p1_mu = evaluate_pass1_quality(
            "MU", 806.37, tech_mu, quant_rating_result=q_mu,
            market_regime=regime, conviction=conv_5, fundamentals=f_mu,
        )
        self.assertEqual(p1_mu.quality_grade, QUALITY_STRONG)
        self.assertIn("Recovering", p1_mu.quality_badge)
        self.assertIsNone(p1_mu.divergence_warning)
        self.assertGreaterEqual(p1_mu.composite_score, 4.4)

        ev_mu = evaluate_core_position(
            "MU", 806.37, tech_mu, quant_rating_result=q_mu,
            pass1=p1_mu, fundamentals=f_mu,
        )
        self.assertNotEqual(ev_mu.rule_name, "CORE_THESIS_REVIEW")

        # Scenario 2: IJR — slightly below 200 SMA with mild -2.4% RS vs SPY (above -5% trigger).
        # Pass 1 should be Neutral/Watch (not Weak), and Pass 3 MUST NOT force an orphaned Thesis Review!
        tech_ijr = StockTechnicals(
            symbol="IJR", bar_count=250, latest_bar_date="2026-12-19",
            ema_20=132.0, sma_50=136.56, sma_50_slope_pct=-1.5,
            sma_100=137.0, sma_200=137.14, high_52=146.0, rsi_14=46.0,
            macd_line=-0.5, macd_signal=-0.8, atr_14=2.2, adx_14=18.0, plus_di=20.0, minus_di=22.0,
            is_falling_knife=False, trend_label="📉 Below 50 SMA",
            fetched_at=now, is_available=True, low_10=127.6, high_20=136.0,
            ret_20d_pct=-3.4, ret_60d_pct=-2.0,
        )
        p1_ijr = evaluate_pass1_quality("IJR", 133.50, tech_ijr, market_regime=regime)
        self.assertEqual(p1_ijr.quality_grade, QUALITY_NEUTRAL)
        p2_ijr = evaluate_pass2_technicals("IJR", 133.50, tech_ijr, bucket=BUCKET_CORE)
        ev_ijr = evaluate_core_position("IJR", 133.50, tech_ijr, pass1=p1_ijr)
        ap_ijr = evaluate_pass3_account_execution(
            "IJR", BUCKET_CORE, 133.50,
            AccountPositionInput(1, "ROTH", "ROTH", 50.0, 125.0, 6250.0),
            tech_ijr, p1_ijr, p2_ijr, market_regime=regime,
        )
        self.assertEqual(ev_ijr.rule_name, ap_ijr.rule_name)
        self.assertNotEqual(ap_ijr.rule_name, "CORE_THESIS_REVIEW")

        # Scenario 3: Low conviction (2/5) on High Quality stock produces soft conviction_review_note (not orange divergence_warning)
        conv_2 = build_user_conviction(2, now, as_of_utc=now)
        p1_low_c = evaluate_pass1_quality(
            "MU", 806.37, tech_mu, quant_rating_result=q_mu,
            market_regime=regime, conviction=conv_2, fundamentals=f_mu,
        )
        self.assertIsNone(p1_low_c.divergence_warning)
        self.assertIsNotNone(p1_low_c.conviction_review_note)
        self.assertIn("Conviction review suggested", p1_low_c.conviction_review_note)

    def test_hold_and_watch_thesis_middle_ground_lifecycle(self):
        from portfolio_strategy_service import THESIS_HOLD_ONLY

        now = datetime(2026, 12, 20, 14, 0, tzinfo=timezone.utc)
        tech_impaired = _make_tech(
            symbol="AMD", ema_20=458.0, sma_50=494.0, sma_50_slope_pct=-6.0,
            sma_100=510.0, sma_200=452.0, high_52=700.0, low_10=420.0, atr_14=20.0,
            rsi_14=57.0, is_falling_knife=False,
        )

        # 1. Persist HOLD_ONLY with guardrail price in DB
        self.svc.set_user_category(self.user.id, "AMD", BUCKET_CORE)
        self.svc.set_user_thesis_decision(self.user.id, "AMD", THESIS_HOLD_ONLY, guardrail_price=452.0, now_utc=now)
        saved = self.svc.get_all_user_thesis_decisions(self.user.id)
        self.assertEqual(saved["AMD"][0], THESIS_HOLD_ONLY)
        self.assertAlmostEqual(saved["AMD"][1], 452.0, places=2)

        # 2. Active Hold & Watch -> PRIORITY_ON_TRACK, paused capital copy, guardrail locked
        ev_hold = evaluate_core_position(
            "AMD", live_price=512.0, technicals=tech_impaired,
            thesis_status=THESIS_HOLD_ONLY, thesis_guardrail_price=452.0,
            thesis_decided_at=now - timedelta(days=4), as_of_utc=now,
        )
        self.assertEqual(ev_hold.rule_name, "CORE_THESIS_HOLD_ONLY")
        self.assertEqual(ev_hold.priority, PRIORITY_ON_TRACK)
        self.assertEqual(ev_hold.status_badge, "⏸️ Hold & Watch")
        self.assertAlmostEqual(ev_hold.trigger_price, 452.0, places=2)
        self.assertIn("New capital paused", ev_hold.forward_add_note)

        # Pass 3 stays synchronized with CORE_THESIS_HOLD_ONLY
        p1 = evaluate_pass1_quality("AMD", 512.0, tech_impaired)
        p2 = evaluate_pass2_technicals("AMD", 512.0, tech_impaired, bucket=BUCKET_CORE)
        ap = evaluate_pass3_account_execution(
            "AMD", BUCKET_CORE, 512.0,
            AccountPositionInput(1, "ROTH", "ROTH", 10.0, 500.0, 5000.0),
            tech_impaired, p1, p2,
            thesis_status=THESIS_HOLD_ONLY, thesis_guardrail_price=452.0,
            thesis_decided_at=now - timedelta(days=4), as_of_utc=now,
        )
        self.assertEqual(ap.rule_name, "CORE_THESIS_HOLD_ONLY")
        self.assertIn("No New Capital", ap.recommended_order_summary)

        # 3. Guardrail breach ($440 < $452) -> auto-retriggers Thesis Review immediately
        ev_broke = evaluate_core_position(
            "AMD", live_price=440.0, technicals=tech_impaired,
            thesis_status=THESIS_HOLD_ONLY, thesis_guardrail_price=452.0,
            thesis_decided_at=now - timedelta(days=4), as_of_utc=now,
        )
        self.assertEqual(ev_broke.rule_name, "CORE_THESIS_REVIEW")
        self.assertTrue(ev_broke.thesis_decision.is_retriggered)

        # 4. 45+ days elapsed while still impaired -> resurfaces Thesis Review mentioning Hold & Watch
        ev_exp = evaluate_core_position(
            "AMD", live_price=512.0, technicals=tech_impaired,
            thesis_status=THESIS_HOLD_ONLY, thesis_guardrail_price=452.0,
            thesis_decided_at=now - timedelta(days=46), as_of_utc=now,
        )
        self.assertEqual(ev_exp.rule_name, "CORE_THESIS_REVIEW")
        self.assertTrue(ev_exp.thesis_decision.is_retriggered)
        self.assertIn("Hold & Watch", ev_exp.thesis_decision.retrigger_reason)

        # 5. Early healing when stock recovers (< 25% off 52W high & above 200 SMA)
        tech_healed = _make_tech(
            symbol="AMD", ema_20=590.0, sma_50=560.0, sma_50_slope_pct=3.0,
            sma_100=530.0, sma_200=480.0, high_52=658.0, low_10=570.0, atr_14=15.0,
            rsi_14=60.0, is_falling_knife=False,
        )
        ev_healed = evaluate_core_position(
            "AMD", live_price=600.0, technicals=tech_healed,
            thesis_status=THESIS_HOLD_ONLY, thesis_guardrail_price=452.0,
            thesis_decided_at=now - timedelta(days=10), as_of_utc=now,
        )
        self.assertEqual(ev_healed.rule_name, "CORE_HEALTHY_HOLD")
        self.assertFalse(ev_healed.thesis_decision.is_retriggered)

    def test_trader_plus_momentum_order_formatting_and_md_dollar_escape(self):
        from ui_components import escape_md_dollars

        # 1. KaTeX dollar escaping helper is idempotent and prevents math-mode garbling
        raw = "Thesis Review Needed (below 200-Day SMA ($935.87); -27.9% off 52W High ($1,141.60))"
        esc = escape_md_dollars(raw)
        self.assertEqual(
            esc,
            r"Thesis Review Needed (below 200-Day SMA (\$935.87); -27.9% off 52W High (\$1,141.60))",
        )
        self.assertEqual(escape_md_dollars(esc), esc)
        self.assertEqual(escape_md_dollars(None), "")

        # 2. Downside Plan with 7 shares -> 4 sh Sell bracket (OCO, GTC) + 3 sh Sell Stop (GTC)
        tech_down = _make_tech(
            symbol="XYZ", ema_20=161.06, sma_50=170.0, sma_50_slope_pct=-4.0,
            sma_100=175.0, sma_200=180.0, high_52=195.0, low_10=147.92, atr_14=5.0,
            rsi_14=42.0,
        )
        p1_down = evaluate_pass1_quality("XYZ", 156.37, tech_down)
        p2_down = evaluate_pass2_technicals("XYZ", 156.37, tech_down, bucket=BUCKET_MOMENTUM)

        plan_7 = evaluate_pass3_account_execution(
            "XYZ", BUCKET_MOMENTUM, 156.37,
            AccountPositionInput(1, "Individual *1111", TAX_TAXABLE, 7.0, 180.0, 1260.0),
            tech_down, p1_down, p2_down,
        )
        self.assertEqual(plan_7.order_type, "SELL BRACKET OCO + STOP")
        self.assertIn("Sell bracket (OCO, GTC) 4 sh: Upper Limit $161.06 / Lower Stop $142.92", plan_7.recommended_order_summary)
        self.assertIn("+  Sell Stop (GTC) 3 sh @ $142.92", plan_7.recommended_order_summary)

        # 3. Single share -> single Sell bracket (OCO, GTC) 1 sh with no second Stop order
        plan_1 = evaluate_pass3_account_execution(
            "XYZ", BUCKET_MOMENTUM, 156.37,
            AccountPositionInput(2, "ROTH *3333", TAX_ROTH, 1.0, 180.0, 180.0),
            tech_down, p1_down, p2_down,
        )
        self.assertEqual(plan_1.order_type, "SELL BRACKET OCO")
        self.assertEqual(
            plan_1.recommended_order_summary,
            "Sell bracket (OCO, GTC) 1 sh: Upper Limit $161.06 / Lower Stop $142.92",
        )

        # 4. Fractional shares (7.5 sh) -> whole shares in OCO (4 sh), remainder (3.5 sh) in Sell Stop
        plan_frac = evaluate_pass3_account_execution(
            "XYZ", BUCKET_MOMENTUM, 156.37,
            AccountPositionInput(3, "IRA *2222", TAX_DEFERRED, 7.5, 180.0, 1350.0),
            tech_down, p1_down, p2_down,
        )
        self.assertEqual(plan_frac.order_type, "SELL BRACKET OCO + STOP")
        self.assertIn("4 sh", plan_frac.recommended_order_summary)
        self.assertIn("3.5 sh", plan_frac.recommended_order_summary)

        # 5. Active Protection -> Sell Stop Loss (GTC) with exact share count
        tech_up = _make_tech(
            symbol="NVDA", ema_20=138.0, sma_50=130.0, sma_50_slope_pct=3.0,
            sma_100=120.0, sma_200=110.0, high_52=145.0, low_10=133.0, atr_14=3.0,
            macd_line=2.0, macd_signal=1.0, ret_20d_pct=8.0,
        )
        p1_up = evaluate_pass1_quality("NVDA", 140.0, tech_up)
        p2_up = evaluate_pass2_technicals("NVDA", 140.0, tech_up, bucket=BUCKET_MOMENTUM)
        plan_prot = evaluate_pass3_account_execution(
            "NVDA", BUCKET_MOMENTUM, 140.0,
            AccountPositionInput(4, "ROTH *3333", TAX_ROTH, 12.0, 135.0, 1620.0),
            tech_up, p1_up, p2_up,
        )
        self.assertEqual(plan_prot.rule_name, "MOMENTUM_ACTIVE_PROTECTION")
        self.assertEqual(plan_prot.order_type, "SELL STOP (GTC)")
        self.assertIn("Sell Stop Loss (GTC) 12 sh @ $", plan_prot.recommended_order_summary)

        # 6. Rocket Ride (>= +60% gain on Standard leash, 9 shares) -> includes optional 3 sh limit / 6 sh trail
        plan_rocket = evaluate_pass3_account_execution(
            "NVDA", BUCKET_MOMENTUM, 140.0,
            AccountPositionInput(5, "IRA *2222", TAX_DEFERRED, 9.0, 70.0, 630.0),
            tech_up, p1_up, p2_up,
        )
        self.assertEqual(plan_rocket.rule_name, "MOMENTUM_ROCKET_RIDE")
        self.assertEqual(plan_rocket.order_type, "TRAILING STOP %")
        self.assertIn("Sell Trailing Stop % (GTC) 9 sh", plan_rocket.recommended_order_summary)
        self.assertIn("Limit Sell 3 sh, trail 6 sh", plan_rocket.recommended_order_summary)

    def test_atr_adjusted_proximity_alerts_watchlist_crud_and_buy_opportunity_ranking(self):
        from portfolio_strategy_service import (
            BUCKET_DO_NOT_TRADE,
            OPP_GROUP_EXCLUDED,
            OPP_GROUP_EXTENDED,
            OPP_GROUP_IN_ZONE,
            OPP_GROUP_NEAR_ZONE,
            compute_atr_adjusted_window,
            evaluate_buy_opportunity,
            evaluate_guardrail_alert_proximity,
        )

        # 1. ATR-adjusted window: calm stock keeps fixed %, volatile stock expands to 1.5x ATR (capped)
        win_calm, exp_calm = compute_atr_adjusted_window(live_price=100.0, atr_14=1.5, base_pct=5.0)
        self.assertEqual(win_calm, 5.0)
        self.assertFalse(exp_calm)

        win_vol, exp_vol = compute_atr_adjusted_window(live_price=100.0, atr_14=6.0, base_pct=5.0)
        self.assertAlmostEqual(win_vol, 9.0, places=2)
        self.assertTrue(exp_vol)

        win_cap, exp_cap = compute_atr_adjusted_window(live_price=100.0, atr_14=20.0, base_pct=5.0, max_pct=15.0)
        self.assertEqual(win_cap, 15.0)
        self.assertTrue(exp_cap)

        # 2. Core Guardrail Floor proximity alerts
        # Calm stock with 16% cushion -> awareness only (no alert needed)
        prox_far = evaluate_guardrail_alert_proximity(live_price=100.0, floor_price=84.0, atr_14=2.0)
        self.assertFalse(prox_far.alert_needed)
        self.assertAlmostEqual(prox_far.cushion_pct, 16.0, places=1)

        # Calm stock with 7% cushion -> alert needed (<= 10%)
        prox_near = evaluate_guardrail_alert_proximity(live_price=100.0, floor_price=93.0, atr_14=2.0)
        self.assertTrue(prox_near.alert_needed)

        # Volatile stock (ATR 8.0 -> 1.5x ATR = 12%) with 11% cushion -> alert needed!
        prox_vol = evaluate_guardrail_alert_proximity(live_price=100.0, floor_price=89.0, atr_14=8.0)
        self.assertTrue(prox_vol.alert_needed)
        self.assertTrue(prox_vol.atr_expanded)
        self.assertAlmostEqual(prox_vol.effective_threshold_pct, 12.0, places=1)

        # Locked thesis guardrail always alerts even with >10% cushion
        prox_locked = evaluate_guardrail_alert_proximity(
            live_price=100.0, floor_price=80.0, atr_14=1.5, is_locked_thesis=True
        )
        self.assertTrue(prox_locked.alert_needed)
        self.assertTrue(prox_locked.is_locked_thesis)

        # 3. Watchlist CRUD + strict per-user isolation
        from models import Users

        user_other = Users(email="user_other@test.local", role="user")
        self.session.add(user_other)
        self.session.commit()

        self.svc.add_to_watchlist(self.user.id, "msft", custom_buy_target=410.0)
        self.svc.add_to_watchlist(self.user.id, "MSFT", custom_buy_target=405.0)  # idempotent update
        self.svc.add_to_watchlist(self.user.id, "NVDA")
        self.svc.add_to_watchlist(user_other.id, "AVGO")

        wl_a = self.svc.get_user_watchlist_map(self.user.id)
        wl_b = self.svc.get_user_watchlist_map(user_other.id)
        self.assertEqual(set(wl_a.keys()), {"MSFT", "NVDA"})
        self.assertAlmostEqual(wl_a["MSFT"], 405.0, places=2)
        self.assertIsNone(wl_a["NVDA"])
        self.assertEqual(set(wl_b.keys()), {"AVGO"})
        self.assertTrue(self.svc.is_in_watchlist(self.user.id, "MSFT"))
        self.assertFalse(self.svc.is_in_watchlist(self.user.id, "AVGO"))

        # User A cannot delete User B's watchlist entry
        self.assertFalse(self.svc.remove_from_watchlist(self.user.id, "AVGO"))
        self.assertTrue(self.svc.is_in_watchlist(user_other.id, "AVGO"))
        self.assertTrue(self.svc.remove_from_watchlist(self.user.id, "NVDA"))
        self.assertEqual(set(self.svc.get_user_watchlist_map(self.user.id).keys()), {"MSFT"})

        # 4. Buy Opportunity Evaluation: IN_BUY_ZONE vs NEAR_BUY_ZONE (ATR-expanded) vs EXTENDED vs EXCLUDED
        now = datetime.now(timezone.utc)
        q_strong = QuantRatingResult(
            raw_symbol="AVGO", matched_symbol="AVGO", asset_class="STOCK",
            name="Broadcom", quant_rating=4.9, sa_analyst_rating=4.3, wall_street_rating=4.5,
            quant_ranking=5, uploaded_at=now, is_stale=False, is_available=True,
        )
        q_mid = QuantRatingResult(
            raw_symbol="OLD", matched_symbol="OLD", asset_class="STOCK",
            name="Mid Co", quant_rating=2.6, sa_analyst_rating=2.8, wall_street_rating=2.9,
            quant_ranking=1500, uploaded_at=now, is_stale=False, is_available=True,
        )

        # In Buy Zone (Core uptrend Buy Zone = 100 SMA $90 to 50 SMA $96): high quality beats mid quality
        tech_in = _make_tech(
            symbol="AVGO", ema_20=102.0, sma_50=96.0, sma_50_slope_pct=2.0,
            sma_100=90.0, sma_200=85.0, high_52=110.0, low_10=94.0, atr_14=2.5,
        )
        p1_hi = evaluate_pass1_quality("AVGO", 94.0, tech_in, quant_rating_result=q_strong)
        p2_in = evaluate_pass2_technicals("AVGO", 94.0, tech_in, bucket=BUCKET_CORE)
        opp_hi = evaluate_buy_opportunity(
            "AVGO", "Core", 94.0, tech_in, p1_hi, p2_in,
            quant_rating_result=q_strong, capped_upside_pct=30.0,
        )
        p1_mid = evaluate_pass1_quality("OLD", 94.0, tech_in, quant_rating_result=q_mid)
        opp_mid = evaluate_buy_opportunity(
            "OLD", "Watchlist", 94.0, tech_in, p1_mid, p2_in,
            quant_rating_result=q_mid, capped_upside_pct=5.0,
        )
        self.assertEqual(opp_hi.group, OPP_GROUP_IN_ZONE)
        self.assertEqual(opp_mid.group, OPP_GROUP_IN_ZONE)
        self.assertGreater(opp_hi.total_score, opp_mid.total_score)

        # Volatile stock +7.4% above Core Buy Zone high ($94): ATR 6.0 on $101 -> 1.5x ATR = 8.91% -> catches NEAR_BUY_ZONE!
        tech_vol = _make_tech(
            symbol="MU", ema_20=100.0, sma_50=94.0, sma_50_slope_pct=3.0,
            sma_100=88.0, sma_200=80.0, high_52=112.0, low_10=92.0, atr_14=6.0,
        )
        p1_vol = evaluate_pass1_quality("MU", 101.0, tech_vol, quant_rating_result=q_strong)
        p2_vol = evaluate_pass2_technicals("MU", 101.0, tech_vol, bucket=BUCKET_CORE)
        opp_near = evaluate_buy_opportunity(
            "MU", "Core", 101.0, tech_vol, p1_vol, p2_vol,
            quant_rating_result=q_strong, near_zone_pct=5.0,
        )
        self.assertEqual(opp_near.group, OPP_GROUP_NEAR_ZONE)
        self.assertTrue(opp_near.atr_expanded)
        self.assertAlmostEqual(opp_near.alert_price, 94.0, places=2)

        # Calm stock +12% above Buy Zone high -> EXTENDED
        tech_ext = _make_tech(
            symbol="CALM", ema_20=100.0, sma_50=95.0, sma_50_slope_pct=2.0,
            sma_100=90.0, sma_200=85.0, high_52=115.0, low_10=95.0, atr_14=1.5,
        )
        p1_ext = evaluate_pass1_quality("CALM", 112.0, tech_ext, quant_rating_result=q_strong)
        p2_ext = evaluate_pass2_technicals("CALM", 112.0, tech_ext, bucket=BUCKET_CORE)
        opp_ext = evaluate_buy_opportunity("CALM", "Watchlist", 112.0, tech_ext, p1_ext, p2_ext)
        self.assertEqual(opp_ext.group, OPP_GROUP_EXTENDED)

        # Exclusions: Hold & Watch, Do Not Trade, Tier 1 Tax Trap
        opp_hold = evaluate_buy_opportunity(
            "AVGO", "Core", 98.0, tech_in, p1_hi, p2_in, thesis_rule_name="CORE_THESIS_HOLD_ONLY"
        )
        self.assertEqual(opp_hold.group, OPP_GROUP_EXCLUDED)
        opp_dnt = evaluate_buy_opportunity(
            "F", "Do Not Trade", 98.0, tech_in, p1_hi, p2_in, bucket=BUCKET_DO_NOT_TRADE
        )
        self.assertEqual(opp_dnt.group, OPP_GROUP_EXCLUDED)
        opp_mlp = evaluate_buy_opportunity(
            "EPD", "Watchlist", 98.0, tech_in, p1_hi, p2_in, risk_tier=1, exclude_tier1=True
        )
        self.assertEqual(opp_mlp.group, OPP_GROUP_EXCLUDED)

        # 5. Deploy Capital Quality & Score Pruning Gate
        from portfolio_strategy_service import passes_deploy_quality_gate

        ok_hi, why_hi = passes_deploy_quality_gate(opp_hi, min_score=70.0, min_quality=35.0)
        self.assertTrue(ok_hi)
        self.assertIsNone(why_hi)

        # Low-quality / mediocre setup in Buy Zone (like HSY ~61/100) is filtered cleanly
        ok_mid, why_mid = passes_deploy_quality_gate(opp_mid, min_score=70.0, min_quality=35.0)
        self.assertFalse(ok_mid)
        self.assertIn("Quality", why_mid or "")

        # Value-trap guard: even if score >= 70 purely from deep discount, Quality < 35 is caught
        from dataclasses import replace

        trap_opp = replace(opp_mid, total_score=72.0, quality_score=33.0, price_score=39.0)
        ok_trap, why_trap = passes_deploy_quality_gate(trap_opp, min_score=70.0, min_quality=35.0)
        self.assertFalse(ok_trap)
        self.assertIn("value-trap guard", why_trap or "")


class TestPart3AWatchlistAndDualEntries(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite:///:memory:")
        Base.metadata.create_all(self.engine)
        self.Session = sessionmaker(bind=self.engine)
        self.session = self.Session()
        self.user = Users(email="wl_tester@development.local", role="user")
        self.session.add(self.user)
        self.session.commit()
        self.svc = PortfolioStrategyService(self.session)

    def tearDown(self):
        self.session.close()
        self.engine.dispose()

    def test_tightened_buy_zone_width_caps(self):
        # Case 1 (CLS-style): Below BOTH 50 SMA and 100 SMA with deep 200 SMA floor ($181.84 vs $229 live)
        # Previously stretched to $181.84-$222.22 (~22% wide); now hugs floor +6% ($181.84-$192.75)
        tech_cls = _make_tech(
            symbol="CLS", ema_20=235.0, sma_50=248.0, sma_50_slope_pct=-1.5,
            sma_100=238.0, sma_200=181.84, high_52=290.0, low_10=218.0, atr_14=8.0,
            is_falling_knife=False,
        )
        p2_cls = evaluate_pass2_technicals("CLS", 229.0, tech_cls, bucket=BUCKET_CORE)
        self.assertAlmostEqual(p2_cls.buy_zone_low, 181.84, places=2)
        self.assertAlmostEqual(p2_cls.buy_zone_high, 181.84 * 1.06, places=2)
        self.assertLess((p2_cls.buy_zone_high - p2_cls.buy_zone_low) / p2_cls.buy_zone_low, 0.065)
        # Also exposes Confirmation Entry above 50 SMA
        self.assertIsNotNone(p2_cls.confirm_add_price)
        self.assertAlmostEqual(p2_cls.confirm_add_price, 248.0 * 1.01, places=2)

        # Case 2 (Parabolic uptrend): 100 SMA ($150) is 25% below 50 SMA ($200) -> capped at 10% ($180-$200)
        tech_fast = _make_tech(
            symbol="FAST", ema_20=210.0, sma_50=200.0, sma_50_slope_pct=5.0,
            sma_100=150.0, sma_200=130.0, high_52=225.0, low_10=205.0, atr_14=5.0,
        )
        p2_fast = evaluate_pass2_technicals("FAST", 215.0, tech_fast, bucket=BUCKET_CORE)
        self.assertAlmostEqual(p2_fast.buy_zone_high, 200.0, places=2)
        self.assertAlmostEqual(p2_fast.buy_zone_low, 180.0, places=2)
        self.assertIn("Capped", p2_fast.buy_zone_label)

    def test_breakout_confirmed_near_breakout_and_chase_cap(self):
        from portfolio_strategy_service import (
            ENTRY_TYPE_BREAKOUT,
            OPP_GROUP_EXTENDED,
            OPP_GROUP_IN_ZONE,
            OPP_GROUP_NEAR_ZONE,
            evaluate_buy_opportunity,
        )

        q_strong = QuantRatingResult(
            raw_symbol="CLS", matched_symbol="CLS", quant_rating=4.7,
            sa_analyst_rating=4.3, wall_street_rating=4.5, quant_ranking=25,
            asset_class="STOCK", name="Celestica", uploaded_at=datetime.now(timezone.utc),
            is_stale=False, is_available=True,
        )
        tech = _make_tech(
            symbol="CLS", ema_20=230.0, sma_50=225.0, sma_50_slope_pct=-0.5,
            sma_100=235.0, sma_200=190.0, high_52=280.0, low_10=215.0, atr_14=5.0,
        )
        p1 = evaluate_pass1_quality("CLS", 240.0, tech, quant_rating_result=q_strong)
        p2 = evaluate_pass2_technicals("CLS", 240.0, tech, bucket=BUCKET_CORE)

        # 1. Fresh breakout (+2.0% above custom breakout $235.00, within 5% chase cap) -> IN_BUY_ZONE / BREAKOUT
        opp_brk = evaluate_buy_opportunity(
            "CLS", "Watchlist", 239.70, tech, p1, p2,
            quant_rating_result=q_strong, custom_breakout_target=235.0,
        )
        self.assertEqual(opp_brk.group, OPP_GROUP_IN_ZONE)
        self.assertEqual(opp_brk.entry_type, ENTRY_TYPE_BREAKOUT)
        self.assertTrue(opp_brk.is_custom_target)

        # 2. Ran +12% past breakout ($263.20 vs $235.00, exceeds chase cap) -> EXTENDED (never chases!)
        opp_chased = evaluate_buy_opportunity(
            "CLS", "Watchlist", 263.20, tech, p1, p2,
            quant_rating_result=q_strong, custom_breakout_target=235.0,
            manual_targets_only=True,
        )
        self.assertEqual(opp_chased.group, OPP_GROUP_EXTENDED)
        self.assertEqual(opp_chased.entry_type, ENTRY_TYPE_BREAKOUT)

        # 3. Approaching breakout from below ($228 vs $235 = 3.1% below, inside 5% near window) -> NEAR_BUY_ZONE / BREAKOUT
        opp_near_brk = evaluate_buy_opportunity(
            "CLS", "Watchlist", 228.0, tech, p1, p2,
            quant_rating_result=q_strong, custom_breakout_target=235.0,
            manual_targets_only=True,
        )
        self.assertEqual(opp_near_brk.group, OPP_GROUP_NEAR_ZONE)
        self.assertEqual(opp_near_brk.entry_type, ENTRY_TYPE_BREAKOUT)
        self.assertAlmostEqual(opp_near_brk.alert_price, 235.0, places=2)

    def test_watchlist_dual_target_persistence_proximity_and_manual_only(self):
        from portfolio_strategy_service import (
            OPP_GROUP_EXTENDED,
            OPP_GROUP_IN_ZONE,
            check_manual_target_proximity,
            evaluate_buy_opportunity,
        )

        # Persist and reset both custom targets independently
        self.svc.add_to_watchlist(self.user.id, "CLS")
        self.assertEqual(self.svc.get_user_watchlist_targets(self.user.id)["CLS"], (None, None))

        self.svc.update_watchlist_targets(self.user.id, "CLS", custom_buy_target=185.0, custom_breakout_target=250.0)
        self.assertEqual(self.svc.get_user_watchlist_targets(self.user.id)["CLS"], (185.0, 250.0))

        # Reset breakout back to Auto while keeping pullback
        self.svc.update_watchlist_targets(self.user.id, "CLS", custom_buy_target=185.0, custom_breakout_target=None)
        self.assertEqual(self.svc.get_user_watchlist_targets(self.user.id)["CLS"], (185.0, None))

        # Proximity check (2.0% threshold)
        tech_cls = _make_tech(
            symbol="CLS", ema_20=235.0, sma_50=248.0, sma_50_slope_pct=-1.5,
            sma_100=238.0, sma_200=181.84, high_52=290.0, low_10=218.0, atr_14=8.0,
        )
        p2 = evaluate_pass2_technicals("CLS", 229.0, tech_cls, bucket=BUCKET_CORE)
        # Auto Buy Zone is ~$181.84-$192.75; auto confirm is ~$250.48
        # Inside zone ($185) + within 2% of confirm ($252) -> BOTH flagged
        prox_hit = check_manual_target_proximity(185.0, 252.0, p2)
        self.assertTrue(prox_hit.has_notice)
        self.assertTrue(prox_hit.buy_overlaps_auto)
        self.assertTrue(prox_hit.breakout_overlaps_auto)
        self.assertEqual(len(prox_hit.notices), 2)

        # Distinct manual targets > 2% away ($170 dip, $265 breakout) -> clear!
        prox_clear = check_manual_target_proximity(170.0, 265.0, p2)
        self.assertFalse(prox_clear.has_notice)
        self.assertFalse(prox_clear.buy_overlaps_auto)
        self.assertFalse(prox_clear.breakout_overlaps_auto)

        # Zero-overlap manual_targets_only mode: ignores TPE auto Buy Zone ($181.84-$192.75)
        # At live_price=$190 (inside auto zone!), a manual target of $170 stays EXTENDED (no duplicate hit)
        p1 = evaluate_pass1_quality("CLS", 190.0, tech_cls)
        opp_man = evaluate_buy_opportunity(
            "CLS", "Watchlist (Custom)", 190.0, tech_cls, p1, p2,
            custom_buy_target=170.0, manual_targets_only=True,
        )
        self.assertEqual(opp_man.group, OPP_GROUP_EXTENDED)
        # At live_price=$169 (below manual target $170) -> IN_BUY_ZONE
        opp_man_hit = evaluate_buy_opportunity(
            "CLS", "Watchlist (Custom)", 169.0, tech_cls, p1, p2,
            custom_buy_target=170.0, manual_targets_only=True,
        )
        self.assertEqual(opp_man_hit.group, OPP_GROUP_IN_ZONE)
        self.assertTrue(opp_man_hit.is_custom_target)


if __name__ == "__main__":
    unittest.main()
