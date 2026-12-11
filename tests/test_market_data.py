"""
Phase 2, Step 1: Reliable Market Data - Unit Test Suite

Tests MarketDataService against a real in-memory SQLite database (SQLAlchemy)
with mocked yfinance calls, plus ui_components fail-closed formatting helpers.
Compatible with both `python -m unittest` and `pytest`.
"""
from datetime import datetime, timedelta, timezone
import os
import sys
import unittest
from unittest.mock import MagicMock, patch

import pandas as pd
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

# Ensure project root is importable
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from market_data_service import (
    DEFAULT_MAX_AGE_MINUTES,
    MarketDataService,
    PriceQuote,
    format_et_timestamp,
)
from models import Base, TickerMappings, TickerPricesLive
from ui_components import (
    format_fetched_cell,
    format_market_value_cell,
    format_price_cell,
)


def _make_mock_ticker(last_price=150.25, prev_close=148.00, hist_closes=None):
    """Build a mock yfinance.Ticker with configurable fast_info and history."""
    ticker = MagicMock()
    ticker.fast_info = {
        "last_price": last_price,
        "previous_close": prev_close,
    }
    if hist_closes is None:
        ticker.history.return_value = pd.DataFrame()
    else:
        dates = pd.date_range(end=datetime.now(timezone.utc), periods=len(hist_closes), freq="D")
        ticker.history.return_value = pd.DataFrame({"Close": hist_closes}, index=dates)
    return ticker


class TestMarketDataService(unittest.TestCase):
    """Core MarketDataService tests using an in-memory SQLAlchemy database."""

    def setUp(self):
        self.engine = create_engine("sqlite:///:memory:")
        Base.metadata.create_all(bind=self.engine)
        self.Session = sessionmaker(bind=self.engine)
        self.session = self.Session()
        self.service = MarketDataService(
            self.session,
            max_age_minutes=DEFAULT_MAX_AGE_MINUTES,
            max_retries=1,
            retry_delay_seconds=0.0,
        )

    def tearDown(self):
        self.session.close()
        self.engine.dispose()

    # ------------------------------------------------------------------
    # TickerMappings Resolution
    # ------------------------------------------------------------------

    def test_resolve_symbols_priority_and_fallback(self):
        self.session.add_all(
            [
                TickerMappings(broker_name="Fidelity", raw_symbol="BRK/B", provider_symbol="BRK-B"),
                TickerMappings(broker_name="Yahoo Finance", raw_symbol="BRK/B", provider_symbol="BRK.B"),
                TickerMappings(broker_name="Yahoo Finance", raw_symbol="VIX", provider_symbol="^VIX"),
            ]
        )
        self.session.commit()

        # Broker-specific mapping beats Yahoo Finance fallback
        fidelity_map = self.service.resolve_symbols([" brk/b ", "vix", "AAPL"], broker_name="Fidelity")
        self.assertEqual(fidelity_map["BRK/B"], "BRK-B")
        self.assertEqual(fidelity_map["VIX"], "^VIX")
        self.assertEqual(fidelity_map["AAPL"], "AAPL")

        # Without broker_name, falls back to Yahoo Finance mapping
        default_map = self.service.resolve_symbols(["BRK/B", "VIX"], broker_name=None)
        self.assertEqual(default_map["BRK/B"], "BRK.B")
        self.assertEqual(default_map["VIX"], "^VIX")

    # ------------------------------------------------------------------
    # Shared DB Snapshot Freshness & Fail-Closed Behavior
    # ------------------------------------------------------------------

    def test_fresh_db_snapshot_served_without_yfinance_call(self):
        recent_ts = datetime.now(timezone.utc) - timedelta(minutes=3)
        self.session.add(
            TickerPricesLive(
                symbol="AAPL",
                price=215.50,
                previous_close=210.00,
                fetched_at=recent_ts,
            )
        )
        self.session.commit()

        with patch("market_data_service.yf.Ticker") as mock_ticker_cls:
            quote = self.service.get_quote("AAPL", force_refresh=False, auto_fetch_missing=True)

        mock_ticker_cls.assert_not_called()
        self.assertTrue(quote.is_available)
        self.assertEqual(quote.price, 215.50)
        self.assertEqual(quote.previous_close, 210.00)
        self.assertFalse(quote.is_stale)
        self.assertAlmostEqual(quote.daily_change_pct, ((215.50 - 210.00) / 210.00) * 100.0, places=4)

    def test_stale_db_snapshot_fails_closed_when_auto_fetch_disabled(self):
        stale_ts = datetime.now(timezone.utc) - timedelta(minutes=20)
        self.session.add(
            TickerPricesLive(
                symbol="AAPL",
                price=199.00,
                previous_close=198.00,
                fetched_at=stale_ts,
            )
        )
        self.session.commit()

        with patch("market_data_service.yf.Ticker") as mock_ticker_cls:
            quote = self.service.get_quote("AAPL", force_refresh=False, auto_fetch_missing=False)

        mock_ticker_cls.assert_not_called()
        self.assertFalse(quote.is_available)
        self.assertIsNone(quote.price)
        self.assertTrue(quote.is_stale)
        self.assertIsNotNone(quote.fetched_at)
        self.assertIn("stale", (quote.error or "").lower())

    def test_stale_db_snapshot_auto_fetches_live_and_updates_canonical_row(self):
        stale_ts = datetime.now(timezone.utc) - timedelta(minutes=25)
        self.session.add(
            TickerPricesLive(
                symbol="AAPL",
                price=199.00,
                previous_close=198.00,
                fetched_at=stale_ts,
            )
        )
        self.session.commit()

        mock_ticker = _make_mock_ticker(last_price=222.40, prev_close=220.00)
        with patch("market_data_service.yf.Ticker", return_value=mock_ticker) as mock_cls:
            quote = self.service.get_quote("AAPL", force_refresh=False, auto_fetch_missing=True)

        mock_cls.assert_called_once_with("AAPL")
        self.assertTrue(quote.is_available)
        self.assertEqual(quote.price, 222.40)

        # Verify single canonical row updated in place (no duplicate rows)
        rows = self.session.execute(select(TickerPricesLive)).scalars().all()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].price, 222.40)
        self.assertGreater(rows[0].fetched_at.replace(tzinfo=timezone.utc), stale_ts)

    def test_force_refresh_always_pulls_live_even_when_snapshot_is_fresh(self):
        very_recent_ts = datetime.now(timezone.utc) - timedelta(seconds=10)
        self.session.add(
            TickerPricesLive(
                symbol="SPY",
                price=500.00,
                previous_close=498.00,
                fetched_at=very_recent_ts,
            )
        )
        self.session.commit()

        mock_ticker = _make_mock_ticker(last_price=501.75, prev_close=498.00)
        with patch("market_data_service.yf.Ticker", return_value=mock_ticker) as mock_cls:
            quotes = self.service.refresh_quotes(["SPY"])

        mock_cls.assert_called_once_with("SPY")
        self.assertTrue(quotes["SPY"].is_available)
        self.assertEqual(quotes["SPY"].price, 501.75)

        row = self.session.execute(
            select(TickerPricesLive).where(TickerPricesLive.symbol == "SPY")
        ).scalar_one()
        self.assertEqual(row.price, 501.75)

    def test_failed_force_refresh_purges_stale_db_row_and_fails_closed(self):
        recent_ts = datetime.now(timezone.utc) - timedelta(minutes=2)
        self.session.add(
            TickerPricesLive(
                symbol="BADTICKER",
                price=42.00,
                previous_close=41.00,
                fetched_at=recent_ts,
            )
        )
        self.session.commit()

        bad_ticker = _make_mock_ticker(last_price=None, prev_close=None, hist_closes=[])
        with patch("market_data_service.yf.Ticker", return_value=bad_ticker):
            quote = self.service.get_quote("BADTICKER", force_refresh=True)

        self.assertFalse(quote.is_available)
        self.assertIsNone(quote.price)
        self.assertIsNotNone(quote.error)

        # Ensure old row was deleted from DB (fail-closed)
        remaining = self.session.execute(
            select(TickerPricesLive).where(TickerPricesLive.symbol == "BADTICKER")
        ).scalar_one_or_none()
        self.assertIsNone(remaining)

    def test_nan_and_non_positive_prices_rejected(self):
        for bad_val in [float("nan"), float("inf"), 0.0, -10.5]:
            bad_ticker = _make_mock_ticker(last_price=bad_val, prev_close=None, hist_closes=[])
            with patch("market_data_service.yf.Ticker", return_value=bad_ticker):
                quote = self.service.get_quote("TEST", force_refresh=True)
            self.assertFalse(quote.is_available, f"Expected failure for price={bad_val}")
            self.assertIsNone(quote.price)

    def test_batch_fetch_isolates_invalid_symbol_and_uses_mapping(self):
        self.session.add(
            TickerMappings(broker_name="Fidelity", raw_symbol="BRK/B", provider_symbol="BRK-B")
        )
        self.session.commit()

        dates = pd.date_range(end=datetime.now(timezone.utc), periods=2, freq="D")
        cols = pd.MultiIndex.from_tuples(
            [
                ("BRK-B", "Close"),
                ("SPY", "Close"),
                ("INVALID_XYZ", "Close"),
            ]
        )
        batch_df = pd.DataFrame(
            [
                [450.0, 500.0, float("nan")],
                [455.0, 505.0, float("nan")],
            ],
            index=dates,
            columns=cols,
        )
        invalid_fallback = _make_mock_ticker(last_price=None, prev_close=None, hist_closes=[])

        with patch("market_data_service.yf.download", return_value=batch_df) as mock_dl, \
             patch("market_data_service.yf.Ticker", return_value=invalid_fallback):
            quotes = self.service.refresh_quotes(
                ["BRK/B", "SPY", "INVALID_XYZ"],
                broker_name="Fidelity",
            )

        mock_dl.assert_called_once()
        self.assertTrue(quotes["BRK/B"].is_available)
        self.assertEqual(quotes["BRK/B"].provider_symbol, "BRK-B")
        self.assertEqual(quotes["BRK/B"].price, 455.0)
        self.assertEqual(quotes["BRK/B"].previous_close, 450.0)

        self.assertTrue(quotes["SPY"].is_available)
        self.assertEqual(quotes["SPY"].price, 505.0)

        self.assertFalse(quotes["INVALID_XYZ"].is_available)
        self.assertIsNone(quotes["INVALID_XYZ"].price)
        self.assertIsNotNone(quotes["INVALID_XYZ"].error)

    def test_get_historical_data_returns_timestamped_result(self):
        self.session.add(
            TickerMappings(broker_name="Yahoo Finance", raw_symbol="VIX", provider_symbol="^VIX")
        )
        self.session.commit()

        mock_ticker = _make_mock_ticker(hist_closes=[14.5, 15.2, 16.0])
        with patch("market_data_service.yf.Ticker", return_value=mock_ticker) as mock_cls:
            res = self.service.get_historical_data("VIX", period="5d", interval="1d")

        mock_cls.assert_called_once_with("^VIX")
        self.assertTrue(res.is_available)
        self.assertEqual(res.provider_symbol, "^VIX")
        self.assertEqual(len(res.data), 3)
        self.assertIsNotNone(res.fetched_at.tzinfo)


class TestUIComponents(unittest.TestCase):
    """Verify Eastern Time formatting and fail-closed table cell renderers."""

    def test_format_et_timestamp_winter_and_summer(self):
        # Winter (EST = UTC-5): 2026-12-10 19:30:05 UTC -> 02:30:05 PM EST
        winter_utc = datetime(2026, 12, 10, 19, 30, 5, tzinfo=timezone.utc)
        self.assertEqual(format_et_timestamp(winter_utc), "2026-12-10 02:30:05 PM EST")

        # Summer (EDT = UTC-4): 2026-07-10 18:00:00 UTC -> 02:00:00 PM EDT
        summer_utc = datetime(2026, 7, 10, 18, 0, 0, tzinfo=timezone.utc)
        self.assertEqual(format_et_timestamp(summer_utc), "2026-07-10 02:00:00 PM EDT")

        self.assertEqual(format_et_timestamp(None), "Never")

    def test_fail_closed_table_formatters(self):
        ts = datetime(2026, 12, 10, 19, 30, 5, tzinfo=timezone.utc)

        fresh = PriceQuote(
            raw_symbol="AAPL",
            provider_symbol="AAPL",
            price=200.5,
            fetched_at=ts,
            previous_close=198.0,
        )
        self.assertEqual(format_price_cell(fresh), "$200.50")
        self.assertEqual(format_market_value_cell(10, fresh), "$2,005.00")
        self.assertEqual(format_fetched_cell(fresh), "2026-12-10 02:30:05 PM EST")

        stale = PriceQuote(
            raw_symbol="AAPL",
            provider_symbol="AAPL",
            price=None,
            fetched_at=ts,
            is_stale=True,
            error="Price stale",
        )
        self.assertEqual(format_price_cell(stale), "Unavailable")
        self.assertEqual(format_market_value_cell(10, stale), "Unavailable")
        self.assertIn("Stale", format_fetched_cell(stale))

        failed = PriceQuote(
            raw_symbol="BAD",
            provider_symbol="BAD",
            price=None,
            fetched_at=None,
            error="Fetch failed",
        )
        self.assertEqual(format_price_cell(failed), "Unavailable")
        self.assertEqual(format_market_value_cell(10, failed), "Unavailable")
        self.assertEqual(format_fetched_cell(failed), "Fetch failed")

        self.assertEqual(format_price_cell(None), "Unavailable")
        self.assertEqual(format_market_value_cell(10, None), "Unavailable")


if __name__ == "__main__":
    unittest.main()
