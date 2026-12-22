"""
Comprehensive offline unit tests for Phase 5A:
- Zero-dependency Black-Scholes-Merton pricing, dynamic spread tiers & anomalies (`options_pricing.py`)
- Tastytrade REST + DXLink JSON parsing & OAuth2 transport (`tastytrade_client.py`)
- OCC symbology, market-hours freshness, Postgres cache, zero-wipe protection,
  position analytics, and uncovered share lots (`options_data_service.py`)
"""
from datetime import date, datetime, timedelta, timezone
import math
import unittest
from unittest.mock import MagicMock

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from market_data_service import EASTERN_TZ
from models import AdjustedOptionDefinitions, Base, OptionInstruments, UnderlyingOptionMetrics
from options_data_service import (
    OptionsDataService,
    compute_option_position_metrics,
    compute_uncovered_share_lots,
    is_option_snapshot_fresh,
    is_options_market_open,
    parse_option_symbol,
)
from options_pricing import (
    ANOMALY_BELOW_PARITY,
    ANOMALY_CHEAP,
    ANOMALY_QUOTE,
    ANOMALY_RICH,
    SPREAD_TIER_NORMAL,
    SPREAD_TIER_TIGHT,
    SPREAD_TIER_WIDE,
    VALUATION_NATURAL,
    VALUATION_SMART_MID,
    black_scholes_merton,
    classify_bid_ask_spread,
    resolve_option_valuation,
)
from tastytrade_client import (
    DxLinkGreeksSnapshot,
    TastyMarketMetric,
    TastyOptionMetadata,
    TastyQuoteSnapshot,
    TastytradeClient,
    TastytradeCredentials,
    parse_dxlink_feed_data,
)


class TestOptionsPricing(unittest.TestCase):
    def test_black_scholes_put_call_parity_and_greeks_signs(self):
        spot = 100.0
        strike = 105.0
        t_years = 0.5
        rate = 0.045
        div_yield = 0.015
        sigma = 0.30

        call = black_scholes_merton(spot, strike, t_years, rate, sigma, "C", div_yield=div_yield)
        put = black_scholes_merton(spot, strike, t_years, rate, sigma, "P", div_yield=div_yield)
        self.assertIsNotNone(call)
        self.assertIsNotNone(put)
        assert call is not None and put is not None

        # Exact European Put-Call Parity: C - P = S*e^(-qT) - K*e^(-rT)
        lhs = call.european_price - put.european_price
        rhs = spot * math.exp(-div_yield * t_years) - strike * math.exp(-rate * t_years)
        self.assertAlmostEqual(lhs, rhs, places=6)

        # Standard Greek sign conventions
        self.assertGreater(call.delta, 0.0)
        self.assertLess(call.delta, 1.0)
        self.assertLess(put.delta, 0.0)
        self.assertGreater(put.delta, -1.0)
        self.assertGreater(call.gamma, 0.0)
        self.assertAlmostEqual(call.gamma, put.gamma, places=6)
        self.assertGreater(call.vega, 0.0)
        self.assertAlmostEqual(call.vega, put.vega, places=6)
        self.assertLess(call.theta, 0.0)

    def test_black_scholes_intrinsic_floor_for_deep_itm_american_put_and_expiry(self):
        # Deep ITM put where European BS can dip slightly below intrinsic due to interest rates
        put = black_scholes_merton(50.0, 100.0, 1.0, 0.05, 0.15, "P")
        self.assertIsNotNone(put)
        assert put is not None
        self.assertLess(put.european_price, 50.0)
        self.assertAlmostEqual(put.price, 50.0, places=6)

        # At expiration (t_years = 0)
        exp_call = black_scholes_merton(110.0, 100.0, 0.0, 0.04, 0.30, "C")
        self.assertIsNotNone(exp_call)
        assert exp_call is not None
        self.assertAlmostEqual(exp_call.price, 10.0, places=6)
        self.assertEqual(exp_call.delta, 1.0)
        self.assertEqual(exp_call.theta, 0.0)

    def test_dynamic_spread_classification_handles_cheap_mu_and_leaps(self):
        # 1. Tight cheap option ($0.05 x $0.10 -> $0.05 wide <= $0.15 floor)
        s_cheap = classify_bid_ask_spread(0.05, 0.10, spot=12.0)
        self.assertEqual(s_cheap.tier, SPREAD_TIER_TIGHT)

        # 2. Zero-bid cheap OTM option ($0.00 x $0.10 -> Normal, not Wide)
        s_zero_ok = classify_bid_ask_spread(0.00, 0.10, spot=20.0)
        self.assertEqual(s_zero_ok.tier, SPREAD_TIER_NORMAL)

        # 3. Zero-bid wide OTM ($0.00 x $0.80 -> Wide)
        s_zero_wide = classify_bid_ask_spread(0.00, 0.80, spot=20.0)
        self.assertEqual(s_zero_wide.tier, SPREAD_TIER_WIDE)

        # 4. Micron-style high-IV / high-priced stock ($130 spot, $1.00 x $1.30 -> $0.30 wide = 26% of mid,
        #    but only 0.23% of spot <= 0.25% -> dynamically NORMAL!)
        s_mu = classify_bid_ask_spread(1.00, 1.30, spot=130.0, iv_index=0.60)
        self.assertEqual(s_mu.tier, SPREAD_TIER_NORMAL)
        self.assertIsNotNone(s_mu.spread_pct_of_daily_move)

        # 5. Expensive LEAPS ($25.00 x $25.40 -> 1.59% of mid -> TIGHT)
        s_leaps = classify_bid_ask_spread(25.00, 25.40, spot=150.0)
        self.assertEqual(s_leaps.tier, SPREAD_TIER_TIGHT)

        # 6. Genuinely wide illiquid spread ($1.00 x $2.00 on $25 stock -> 67% of mid & 4% of spot -> WIDE)
        s_wide = classify_bid_ask_spread(1.00, 2.00, spot=25.0)
        self.assertEqual(s_wide.tier, SPREAD_TIER_WIDE)

    def test_valuation_fallback_ladder_natural_mode_and_anomalies(self):
        # Smart Mid uses tight midpoint
        v_mid = resolve_option_valuation(
            quantity=1,
            valuation_mode=VALUATION_SMART_MID,
            is_quote_fresh=True,
            bid=2.40,
            ask=2.50,
            mark=2.44,
            spot=100.0,
            strike=100.0,
            t_years=30 / 365.0,
            option_type="C",
            underlying_iv_index=0.22,
        )
        self.assertAlmostEqual(v_mid.price or 0.0, 2.45, places=4)
        self.assertEqual(v_mid.source, "Mid")

        # Natural mode: Bid for Long, Ask for Short
        v_nat_long = resolve_option_valuation(
            quantity=2,
            valuation_mode=VALUATION_NATURAL,
            is_quote_fresh=True,
            bid=2.40,
            ask=2.50,
        )
        self.assertAlmostEqual(v_nat_long.price or 0.0, 2.40, places=4)
        self.assertEqual(v_nat_long.source, "Bid")

        v_nat_short = resolve_option_valuation(
            quantity=-2,
            valuation_mode=VALUATION_NATURAL,
            is_quote_fresh=True,
            bid=2.40,
            ask=2.50,
        )
        self.assertAlmostEqual(v_nat_short.price or 0.0, 2.50, places=4)
        self.assertEqual(v_nat_short.source, "Ask")

        # Stale quote falls back to Cached Prior -> then BS Theo
        v_prior = resolve_option_valuation(
            quantity=1,
            is_quote_fresh=False,
            last_good_mark=3.15,
            spot=100.0,
            strike=100.0,
            t_years=30 / 365.0,
            option_type="C",
            underlying_iv_index=0.25,
        )
        self.assertAlmostEqual(v_prior.price or 0.0, 3.15, places=4)
        self.assertEqual(v_prior.source, "Cached Prior")
        self.assertTrue(v_prior.is_stale_fallback)

        v_bs = resolve_option_valuation(
            quantity=1,
            is_quote_fresh=False,
            last_good_mark=None,
            spot=100.0,
            strike=100.0,
            t_years=30 / 365.0,
            option_type="C",
            underlying_iv_index=0.25,
        )
        self.assertIsNotNone(v_bs.price)
        self.assertEqual(v_bs.source, "Theoretical")
        self.assertTrue(v_bs.is_theoretical)

        # Anomaly: Below Parity
        v_parity = resolve_option_valuation(
            quantity=1,
            is_quote_fresh=True,
            bid=8.50,
            ask=8.60,
            spot=110.0,
            strike=100.0,
            t_years=30 / 365.0,
            option_type="C",
            underlying_iv_index=0.25,
        )
        self.assertIn(ANOMALY_BELOW_PARITY, v_parity.anomalies)

        # Anomaly: Rich vs Theo (tight spread, priced well above BS theo)
        v_rich = resolve_option_valuation(
            quantity=-1,
            is_quote_fresh=True,
            bid=5.40,
            ask=5.50,
            spot=100.0,
            strike=100.0,
            t_years=30 / 365.0,
            option_type="C",
            underlying_iv_index=0.25,  # BS theo ~$2.98
        )
        self.assertIn(ANOMALY_RICH, v_rich.anomalies)

        # Anomaly: Quote Anomaly (wide spread + far from BS theo)
        v_qa = resolve_option_valuation(
            quantity=1,
            is_quote_fresh=True,
            bid=3.00,
            ask=7.00,
            spot=100.0,
            strike=100.0,
            t_years=30 / 365.0,
            option_type="C",
            underlying_iv_index=0.25,
        )
        self.assertIn(ANOMALY_QUOTE, v_qa.anomalies)


class TestSymbologyAndMarketHours(unittest.TestCase):
    def test_parse_fidelity_compact_and_standard_occ_symbols(self):
        p1 = parse_option_symbol("TQQQ270115C50")
        self.assertIsNotNone(p1)
        assert p1 is not None
        self.assertEqual(p1.underlying_symbol, "TQQQ")
        self.assertEqual(p1.expiration, date(2027, 1, 15))
        self.assertEqual(p1.option_type, "C")
        self.assertEqual(p1.strike, 50.0)
        self.assertEqual(p1.occ_21_symbol, "TQQQ  270115C00050000")
        self.assertEqual(p1.fallback_streamer_symbol, ".TQQQ270115C50")
        self.assertFalse(p1.is_adjusted_root)

        # Leading minus short Fidelity put with decimal strike
        p2 = parse_option_symbol("-F260619P12.5")
        self.assertIsNotNone(p2)
        assert p2 is not None
        self.assertEqual(p2.underlying_symbol, "F")
        self.assertEqual(p2.option_type, "P")
        self.assertEqual(p2.strike, 12.5)
        self.assertEqual(p2.occ_21_symbol, "F     260619P00012500")
        self.assertEqual(p2.fallback_streamer_symbol, ".F260619P12.5")

        # Standard 21-char OCC roundtrip
        p3 = parse_option_symbol("SPY   251219C00600000")
        self.assertIsNotNone(p3)
        assert p3 is not None
        self.assertEqual(p3.underlying_symbol, "SPY")
        self.assertEqual(p3.strike, 600.0)
        self.assertEqual(p3.occ_21_symbol, "SPY   251219C00600000")

        # Adjusted option root (trailing digit)
        p4 = parse_option_symbol("NVDA1260619C100")
        self.assertIsNotNone(p4)
        assert p4 is not None
        self.assertEqual(p4.root_symbol, "NVDA1")
        self.assertEqual(p4.underlying_symbol, "NVDA")
        self.assertTrue(p4.is_adjusted_root)
        self.assertEqual(p4.occ_21_symbol, "NVDA1 260619C00100000")

        # Invalid equity symbol returns None
        self.assertIsNone(parse_option_symbol("AAPL"))
        self.assertIsNone(parse_option_symbol(""))

    def test_market_hours_aware_freshness(self):
        # Friday 2026-12-18 11:00 AM ET (Regular options session open)
        fri_11am = datetime(2026, 12, 18, 11, 0, tzinfo=EASTERN_TZ).astimezone(timezone.utc)
        self.assertTrue(is_options_market_open(fri_11am))

        ok_live, lbl_live = is_option_snapshot_fresh(
            fri_11am - timedelta(minutes=10), now_utc=fri_11am
        )
        self.assertTrue(ok_live)
        self.assertEqual(lbl_live, "Live")

        ok_stale, lbl_stale = is_option_snapshot_fresh(
            fri_11am - timedelta(minutes=25), now_utc=fri_11am
        )
        self.assertFalse(ok_stale)
        self.assertEqual(lbl_stale, "Stale")

        # Friday 4:30 PM ET fetch -> remains fresh ("Last Close") all Saturday & Sunday!
        fri_430pm = datetime(2026, 12, 18, 16, 30, tzinfo=EASTERN_TZ).astimezone(timezone.utc)
        sat_noon = datetime(2026, 12, 19, 12, 0, tzinfo=EASTERN_TZ).astimezone(timezone.utc)
        self.assertFalse(is_options_market_open(sat_noon))
        ok_wknd, lbl_wknd = is_option_snapshot_fresh(fri_430pm, now_utc=sat_noon)
        self.assertTrue(ok_wknd)
        self.assertEqual(lbl_wknd, "Last Close")

        # Monday 9:31 AM ET -> market opened, Friday 4:30 PM snapshot turns Stale!
        mon_931am = datetime(2026, 12, 21, 9, 31, tzinfo=EASTERN_TZ).astimezone(timezone.utc)
        self.assertTrue(is_options_market_open(mon_931am))
        ok_mon, lbl_mon = is_option_snapshot_fresh(fri_430pm, now_utc=mon_931am)
        self.assertFalse(ok_mon)
        self.assertEqual(lbl_mon, "Stale")


class TestTastytradeClientAndDxLink(unittest.TestCase):
    def test_dxlink_parser_handles_full_and_compact_formats(self):
        # 1. FULL dict format
        full_msg = {
            "type": "FEED_DATA",
            "channel": 3,
            "data": [
                {
                    "eventType": "Greeks",
                    "eventSymbol": ".TQQQ270115C50",
                    "price": 18.25,
                    "volatility": 0.68,
                    "delta": 0.72,
                    "gamma": 0.015,
                    "theta": -0.021,
                    "vega": 0.24,
                    "rho": 0.19,
                }
            ],
        }
        g_full, _ = parse_dxlink_feed_data(full_msg)
        self.assertIn(".TQQQ270115C50", g_full)
        self.assertAlmostEqual(g_full[".TQQQ270115C50"].delta or 0.0, 0.72, places=4)
        self.assertAlmostEqual(g_full[".TQQQ270115C50"].implied_volatility or 0.0, 0.68, places=4)

        # 2. COMPACT flat format (with leading eventType token)
        compact_msg = {
            "type": "FEED_DATA",
            "channel": 3,
            "data": [
                "Greeks",
                [
                    "Greeks",
                    ".F260619P12.5",
                    1.15,
                    0.42,
                    -0.38,
                    0.09,
                    -0.012,
                    0.04,
                    -0.02,
                ],
            ],
        }
        g_comp, _ = parse_dxlink_feed_data(compact_msg)
        self.assertIn(".F260619P12.5", g_comp)
        self.assertAlmostEqual(g_comp[".F260619P12.5"].delta or 0.0, -0.38, places=4)
        self.assertAlmostEqual(g_comp[".F260619P12.5"].theta or 0.0, -0.012, places=4)

    def test_oauth_user_agent_and_401_retry(self):
        mock_http = MagicMock()

        token_resp = MagicMock()
        token_resp.status_code = 200
        token_resp.json.return_value = {"access_token": "tok_v1", "expires_in": 900}

        token_resp_2 = MagicMock()
        token_resp_2.status_code = 200
        token_resp_2.json.return_value = {"access_token": "tok_v2", "expires_in": 900}

        mock_http.post.side_effect = [token_resp, token_resp_2]

        resp_401 = MagicMock()
        resp_401.status_code = 401
        resp_401.text = "Expired"

        resp_ok = MagicMock()
        resp_ok.status_code = 200
        resp_ok.json.return_value = {
            "data": {
                "items": [
                    {
                        "symbol": "SPY",
                        "implied-volatility-index-rank": "0.42",
                        "implied-volatility-percentile": "0.55",
                        "implied-volatility-index": "0.18",
                        "liquidity-rating": 5,
                    }
                ]
            }
        }
        mock_http.get.side_effect = [resp_401, resp_ok]

        creds = TastytradeCredentials(
            client_secret="sec",
            refresh_token="ref",
            user_agent="my-custom-app/2.0",
        )
        client = TastytradeClient(creds, http_session=mock_http)
        metrics = client.get_market_metrics(["SPY"])

        self.assertIn("SPY", metrics)
        self.assertAlmostEqual(metrics["SPY"].iv_rank or 0.0, 42.0, places=2)
        self.assertAlmostEqual(metrics["SPY"].iv_index or 0.0, 0.18, places=4)
        self.assertEqual(metrics["SPY"].liquidity_rating, 5)
        self.assertEqual(mock_http.post.call_count, 2)

        # Verify User-Agent header was attached on every request
        post_headers = mock_http.post.call_args_list[0].kwargs["headers"]
        self.assertEqual(post_headers["User-Agent"], "my-custom-app/2.0")
        get_headers = mock_http.get.call_args_list[1].kwargs["headers"]
        self.assertEqual(get_headers["User-Agent"], "my-custom-app/2.0")
        self.assertEqual(get_headers["Authorization"], "Bearer tok_v2")


class TestOptionsDataServiceAndAnalytics(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite:///:memory:")
        Base.metadata.create_all(self.engine)
        self.Session = sessionmaker(bind=self.engine)
        self.db = self.Session()

    def tearDown(self):
        self.db.close()
        self.engine.dispose()

    def test_refresh_cache_zero_wipe_protection_and_adjusted_override(self):
        now = datetime(2026, 12, 22, 15, 0, tzinfo=timezone.utc)  # Tue 10:00 AM ET
        occ = "F     270115C00013000"

        mock_client = MagicMock(spec=TastytradeClient)
        mock_client.get_equity_options_metadata.return_value = {
            occ: TastyOptionMetadata(
                occ_symbol=occ,
                underlying_symbol="F",
                streamer_symbol=".F270115C13",
                shares_per_contract=100,
                is_adjusted=False,
                strike=13.0,
                expiration=date(2027, 1, 15),
                option_type="C",
            )
        }
        mock_client.get_market_data_by_type.return_value = {
            occ: TastyQuoteSnapshot(
                symbol=occ,
                instrument_type="Equity Option",
                bid=1.40,
                ask=1.50,
                mid=1.45,
                mark=1.45,
                close_price=1.42,
                updated_at=now,
            )
        }
        mock_client.get_dxlink_greeks_snapshot.return_value = (
            {
                ".F270115C13": DxLinkGreeksSnapshot(
                    streamer_symbol=".F270115C13",
                    delta=0.45,
                    gamma=0.08,
                    theta=-0.015,
                    vega=0.03,
                    rho=0.01,
                    implied_volatility=0.38,
                )
            },
            {},
        )
        mock_client.get_market_metrics.return_value = {
            "F": TastyMarketMetric(
                symbol="F",
                iv_rank=54.0,
                iv_percentile=61.0,
                iv_index=0.36,
                liquidity_rating=4,
                earnings_date=date(2027, 2, 4),
            )
        }

        svc = OptionsDataService(self.db, client=mock_client)
        res = svc.refresh_options_for_positions(["F270115C13"], force_refresh=True, now_utc=now)
        self.assertTrue(res.success)
        self.assertEqual(res.quotes_updated, 1)
        self.assertEqual(res.greeks_updated, 1)
        self.assertEqual(res.metrics_updated, 1)

        # Verify cached read returns fresh data
        snaps = svc.get_cached_option_snapshots(["F270115C13"], now_utc=now + timedelta(minutes=5))
        snap = snaps[occ]
        self.assertTrue(snap.is_quote_fresh)
        self.assertTrue(snap.is_greeks_fresh)
        self.assertAlmostEqual(snap.last_good_mark or 0.0, 1.45, places=4)
        self.assertAlmostEqual(snap.delta or 0.0, 0.45, places=4)

        # Now simulate an off-hours empty/zero API payload -> last_good_mark MUST NOT be wiped!
        mock_client.get_market_data_by_type.return_value = {
            occ: TastyQuoteSnapshot(
                symbol=occ,
                instrument_type="Equity Option",
                bid=0.0,
                ask=0.0,
                mid=0.0,
                mark=0.0,
            )
        }
        res2 = svc.refresh_options_for_positions(
            ["F270115C13"],
            force_refresh=True,
            now_utc=now + timedelta(minutes=20),
        )
        self.assertTrue(res2.success)
        snaps2 = svc.get_cached_option_snapshots(
            ["F270115C13"], now_utc=now + timedelta(minutes=21)
        )
        self.assertAlmostEqual(snaps2[occ].last_good_mark or 0.0, 1.45, places=4)

        # Add an AdjustedOptionDefinitions override -> respected immediately
        self.db.add(
            AdjustedOptionDefinitions(
                occ_symbol=occ,
                shares_per_contract=50,
                cash_deliverable=125.0,
            )
        )
        self.db.commit()
        snaps3 = svc.get_cached_option_snapshots(
            ["F270115C13"], now_utc=now + timedelta(minutes=21)
        )
        self.assertTrue(snaps3[occ].is_adjusted)
        self.assertEqual(snaps3[occ].shares_per_contract, 50)
        self.assertAlmostEqual(snaps3[occ].cash_deliverable or 0.0, 125.0, places=2)

    def test_position_analytics_long_short_pl_and_uncovered_share_lots(self):
        now = datetime(2026, 12, 22, 15, 0, tzinfo=timezone.utc)
        occ_short_call = "F     270115C00013000"
        self.db.add(
            OptionInstruments(
                occ_symbol=occ_short_call,
                underlying_symbol="F",
                streamer_symbol=".F270115C13",
                shares_per_contract=100,
                strike=13.0,
                expiration=date(2027, 1, 15),
                option_type="C",
                bid=0.45,
                ask=0.55,
                mid=0.50,
                mark=0.50,
                quote_fetched_at=now,
                last_good_mark=0.50,
                last_good_source="Mid",
                last_good_at=now,
                delta=0.30,
                gamma=0.05,
                theta=-0.015,
                vega=0.02,
                implied_volatility=0.35,
                greeks_fetched_at=now,
            )
        )
        self.db.add(
            UnderlyingOptionMetrics(
                symbol="F",
                iv_rank=52.0,
                iv_index=0.34,
                liquidity_rating=4,
                fetched_at=now,
            )
        )
        self.db.commit()

        svc = OptionsDataService(self.db)
        snap = svc.get_cached_option_snapshots(["F270115C13"], now_utc=now)[occ_short_call]
        metric = svc.get_cached_underlying_metrics(["F"], now_utc=now)["F"]

        # Short 2 calls sold at $1.00 avg_cost, currently $0.50 mid -> +$100 profit, 50% credit captured!
        pos = compute_option_position_metrics(
            account_number="ROTH-1",
            raw_symbol="F270115C13",
            description="F JAN 15 2027 $13 CALL",
            quantity=-2.0,
            avg_cost=1.00,
            basis=-200.0,
            snapshot=snap,
            underlying_spot=11.50,
            underlying_metrics=metric,
            today_et=date(2026, 12, 22),
        )
        self.assertIsNotNone(pos)
        assert pos is not None
        self.assertEqual(pos.direction, "SHORT")
        self.assertEqual(pos.dte, 24)
        self.assertEqual(pos.dte_status, "NORMAL")
        self.assertAlmostEqual(pos.live_market_value or 0.0, -100.0, places=2)
        self.assertAlmostEqual(pos.unrealized_pl_dollars or 0.0, 100.0, places=2)
        self.assertAlmostEqual(pos.pct_credit_captured or 0.0, 50.0, places=1)
        self.assertAlmostEqual(pos.pos_delta or 0.0, -60.0, places=2)  # 0.30 * -2 * 100
        self.assertAlmostEqual(pos.pos_theta or 0.0, 3.0, places=2)  # -0.015 * -2 * 100 = +$3/day

        # Uncovered Share Lots: 550 shares of F in ROTH-1 minus 2 short calls (200 covered) = 350 uncovered -> 3 eligible CCs
        lots = compute_uncovered_share_lots(
            equity_positions=[
                {"account_number": "ROTH-1", "symbol": "F", "quantity": 550.0},
                {"account_number": "TAX-2", "symbol": "AAPL", "quantity": 75.0},  # < 100 -> excluded
            ],
            option_positions=[pos],
            bucket_by_symbol={"F": "Do Not Trade"},
            spot_by_symbol={"F": 11.50},
            metrics_by_symbol={"F": metric},
        )
        self.assertEqual(len(lots), 1)
        self.assertEqual(lots[0].symbol, "F")
        self.assertEqual(lots[0].short_call_contracts, 2)
        self.assertEqual(lots[0].uncovered_shares, 350.0)
        self.assertEqual(lots[0].eligible_cc_contracts, 3)
        self.assertEqual(lots[0].strategy_bucket, "Do Not Trade")


if __name__ == "__main__":
    unittest.main()
