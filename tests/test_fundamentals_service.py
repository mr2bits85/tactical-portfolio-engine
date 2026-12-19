"""Unit tests for the shared 48-hour rate-limited yfinance FundamentalsService (Bundle B)."""
from datetime import date, datetime, timedelta, timezone
import unittest
from unittest.mock import patch

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from fundamentals_service import (
    FundamentalsService,
    resolve_target_price,
)
from models import Base
from quant_ratings_service import QuantRatingResult


class TestFundamentalsService(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite:///:memory:")
        Base.metadata.create_all(self.engine)
        self.Session = sessionmaker(bind=self.engine)
        self.session = self.Session()
        self.svc = FundamentalsService(
            self.session,
            ttl_hours=48,
            pacing_seconds=0.0,
            max_uncached_batch=2,
            manual_cooldown_minutes=5,
        )

    def tearDown(self):
        self.session.close()
        self.engine.dispose()

    def _fake_record(self, sym: str, mean_tgt: float = 230.0, count: int = 58, fetched_at: datetime = None):
        return (
            {
                "symbol": sym,
                "fetched_at": fetched_at or datetime.now(timezone.utc),
                "target_mean_price": mean_tgt,
                "target_median_price": mean_tgt - 1.0,
                "target_high_price": mean_tgt + 50.0,
                "target_low_price": mean_tgt - 50.0,
                "analyst_count": count,
                "recommendation_key": "buy",
                "recommendation_mean": 1.65,
                "sector": "Technology",
                "industry": "Semiconductors",
                "quote_type": "EQUITY",
                "latest_analyst_action_date": date(2026, 11, 12),
                "fundamentals": {"forwardPE": 28.5, "summary_risk_flags": []},
            },
            None,
        )

    def test_fresh_cache_hit_makes_zero_yfinance_calls_and_enforces_cooldown(self):
        t0 = datetime(2026, 12, 19, 12, 0, tzinfo=timezone.utc)
        with patch.object(
            self.svc,
            "_fetch_single_from_yfinance",
            return_value=self._fake_record("NVDA", 231.21, 58, fetched_at=t0),
        ) as mock_fetch:
            # First lookup fetches once and persists
            snap1 = self.svc.get_fundamentals("NVDA", as_of_utc=t0)
            self.assertTrue(snap1.is_available)
            self.assertEqual(snap1.analyst_count, 58)
            self.assertEqual(mock_fetch.call_count, 1)

            # Second lookup 10 hours later hits shared Postgres cache -> 0 API calls!
            snap2 = self.svc.get_fundamentals("NVDA", as_of_utc=t0 + timedelta(hours=10))
            self.assertTrue(snap2.is_available)
            self.assertFalse(snap2.is_stale)
            self.assertEqual(mock_fetch.call_count, 1)

            # Manual force_refresh within 5-min cooldown is blocked gracefully!
            snap_cd = self.svc.get_fundamentals(
                "NVDA",
                force_refresh=True,
                as_of_utc=t0 + timedelta(minutes=2),
            )
            self.assertGreater(snap_cd.cooldown_remaining_seconds, 0)
            self.assertEqual(mock_fetch.call_count, 1)

            # Manual force_refresh AFTER 5-min cooldown succeeds
            snap_ref = self.svc.get_fundamentals(
                "NVDA",
                force_refresh=True,
                as_of_utc=t0 + timedelta(minutes=6),
            )
            self.assertEqual(snap_ref.cooldown_remaining_seconds, 0)
            self.assertEqual(mock_fetch.call_count, 2)

    def test_batch_enforces_uncached_cap_and_429_graceful_fallback(self):
        t0 = datetime(2026, 12, 19, 12, 0, tzinfo=timezone.utc)
        # Seed NVDA in cache first
        with patch.object(
            self.svc,
            "_fetch_single_from_yfinance",
            return_value=self._fake_record("NVDA", 231.0, 58, fetched_at=t0),
        ):
            self.svc.get_fundamentals("NVDA", as_of_utc=t0)

        # Request 4 symbols (1 cached + 3 uncached) with max_uncached_batch=2 -> only 2 fetched!
        with patch.object(
            self.svc,
            "_fetch_single_from_yfinance",
            side_effect=lambda sym, include_recency=False: self._fake_record(sym, 100.0, 10, fetched_at=t0),
        ) as mock_batch:
            res = self.svc.get_fundamentals_batch(
                ["NVDA", "AMD", "AVGO", "MSFT"],
                auto_fetch_missing=True,
                as_of_utc=t0 + timedelta(hours=1),
            )
            self.assertEqual(mock_batch.call_count, 2)
            self.assertTrue(res["NVDA"].is_available)
            self.assertTrue(res["AMD"].is_available)
            self.assertTrue(res["AVGO"].is_available)
            self.assertFalse(res["MSFT"].is_available)

        # Simulate HTTP 429 after cache expires (> 48h) -> gracefully returns stale cache
        with patch.object(
            self.svc,
            "_fetch_single_from_yfinance",
            return_value=(None, "HTTP 429 Too Many Requests"),
        ):
            fallback = self.svc.get_fundamentals("NVDA", as_of_utc=t0 + timedelta(hours=60))
            self.assertTrue(fallback.is_available)
            self.assertTrue(fallback.is_stale)
            self.assertAlmostEqual(fallback.target_mean_price, 231.0, places=2)

    def test_target_price_hierarchy_yfinance_primary_and_sa_fallback(self):
        t0 = datetime(2026, 12, 19, 12, 0, tzinfo=timezone.utc)
        with patch.object(
            self.svc,
            "_fetch_single_from_yfinance",
            return_value=self._fake_record("NVDA", 230.0, 58, fetched_at=t0),
        ):
            snap = self.svc.get_fundamentals("NVDA", as_of_utc=t0)

        sa_res = QuantRatingResult(
            raw_symbol="NVDA", matched_symbol="NVDA", asset_class="STOCK", name="NVIDIA",
            quant_rating=4.5, sa_analyst_rating=4.0, wall_street_rating=4.5, quant_ranking=50,
            uploaded_at=t0, is_stale=False, is_available=True, sa_target_price=220.0,
        )

        # Primary: yfinance consensus ($230 across 58 analysts) vs live $150 -> +53.3%
        tgt_primary = resolve_target_price(150.0, snap, sa_res)
        self.assertAlmostEqual(tgt_primary.target_price, 230.0, places=2)
        self.assertAlmostEqual(tgt_primary.live_upside_pct, 53.333, places=2)
        self.assertEqual(tgt_primary.analyst_count, 58)
        self.assertFalse(tgt_primary.low_coverage_warning)

        # Fallback: when yfinance has no target -> uses SA derived $220 vs live $150
        tgt_fallback = resolve_target_price(150.0, None, sa_res)
        self.assertAlmostEqual(tgt_fallback.target_price, 220.0, places=2)
        self.assertIn("Seeking Alpha Derived", tgt_fallback.source_label)
        self.assertTrue(tgt_fallback.low_coverage_warning)


if __name__ == "__main__":
    unittest.main()
