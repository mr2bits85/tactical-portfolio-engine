"""
Unit tests for Phase 2 Steps 4 & 5: Seeking Alpha Quant Ratings (.xlsx)
parsing, upsert-only persistence, partial-column preservation, share-class
symbol normalization, and strict 7-day fail-closed freshness.
"""
import datetime
import io
import unittest

import openpyxl
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from models import Base, TickerMappings, TickerQuantRatings
from quant_ratings_service import (
    ASSET_CLASS_ETF,
    ASSET_CLASS_STOCK,
    QUANT_RATING_MAX_AGE_DAYS,
    QuantRatingsService,
    parse_seeking_alpha_xlsx,
)
from ui_components import format_quant_rating_cell


def _build_xlsx_bytes(sheets: dict) -> bytes:
    """Build an in-memory .xlsx workbook from {sheet_name: [row_lists...]}."""
    wb = openpyxl.Workbook()
    first = True
    for name, rows in sheets.items():
        ws = wb.active if first else wb.create_sheet(title=name)
        ws.title = name
        first = False
        for row in rows:
            ws.append(row)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


class TestQuantRatings(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite:///:memory:")
        Base.metadata.create_all(self.engine)
        self.Session = sessionmaker(bind=self.engine)
        self.session = self.Session()
        self.service = QuantRatingsService(self.session)

    def tearDown(self):
        self.session.close()
        self.engine.dispose()

    def test_parse_stocks_and_etfs_screeners(self):
        stocks_bytes = _build_xlsx_bytes(
            {
                "Screener": [
                    [
                        "Rank",
                        "Symbol",
                        "Company Name",
                        "Price",
                        "Change %",
                        "Quant Rating",
                        "SA Analyst Ratings",
                        "Wall Street Ratings",
                        "Quant Ranking",
                    ],
                    [1, "MU", "Micron Technology, Inc.", 709.77, -0.039, 4.99, 4.0, 4.63, 1],
                    [2, "BRK.B", "Berkshire Hathaway Inc.", 480.0, 0.01, 3.45, "-", 4.10, 812],
                    [3, "NOQ", "No Quant Corp", 10.0, 0.0, "-", 3.5, 4.0, "-"],
                ]
            }
        )
        etfs_bytes = _build_xlsx_bytes(
            {
                "Screener": [
                    [
                        "Rank",
                        "Symbol",
                        "Fund Name",
                        "Price",
                        "Change %",
                        "Quant Rating",
                        "SA Analyst Ratings",
                        "Quant Ranking",
                    ],
                    [1, "SPY", "SPDR S&P 500 ETF Trust", 600.0, 0.005, 3.93, 3.23, 488],
                    [2, "SBIT", "ProShares UltraShort Bitcoin ETF", 82.72, 0.11, 4.98, "-", 2],
                ]
            }
        )

        parsed_stocks = parse_seeking_alpha_xlsx(stocks_bytes, filename="stocks.xlsx")
        self.assertEqual(parsed_stocks.sheet_name, "Screener")
        self.assertEqual(parsed_stocks.detected_asset_class, ASSET_CLASS_STOCK)
        self.assertEqual(parsed_stocks.row_count, 2)
        self.assertEqual(parsed_stocks.skipped_no_quant, 1)
        self.assertEqual(parsed_stocks.rows[0].symbol, "MU")
        self.assertAlmostEqual(parsed_stocks.rows[0].quant_rating, 4.99)
        self.assertAlmostEqual(parsed_stocks.rows[0].wall_street_rating, 4.63)
        self.assertEqual(parsed_stocks.rows[1].symbol, "BRK.B")
        self.assertIsNone(parsed_stocks.rows[1].sa_analyst_rating)

        parsed_etfs = parse_seeking_alpha_xlsx(etfs_bytes, filename="etfs.xlsx")
        self.assertEqual(parsed_etfs.detected_asset_class, ASSET_CLASS_ETF)
        self.assertEqual(parsed_etfs.row_count, 2)
        self.assertEqual(parsed_etfs.rows[1].symbol, "SBIT")
        self.assertIsNone(parsed_etfs.rows[1].sa_analyst_rating)
        self.assertNotIn("wall_street_rating", parsed_etfs.present_columns)

    def test_parse_multisheet_watchlist_summary_and_ratings_aliases(self):
        # Multi-sheet export matching Seeking Alpha Portfolio/Watchlist format
        watchlist_bytes = _build_xlsx_bytes(
            {
                "Holdings": [
                    ["Symbol", "Price", "Shares"],
                    ["AMD", 405.0, "-"],
                    ["TOTAL", "-", "-"],
                ],
                "Summary": [
                    ["Symbol", "Price", "Volume", "Quant Rating", "SA Analyst Ratings", "Wall Street Ratings"],
                    ["AMD", 405.09, 888962, 4.97, 3.89, 4.66],
                    ["TOTAL", "-", "-", "-", "-", "-"],
                ],
                "Ratings": [
                    ["Symbol", "Quant Score", "SA Analysts Score", "Wall St. Score", "Valuation Grade"],
                    ["AMD", 4.97, 3.89, 4.66, "C+"],
                ],
            }
        )
        parsed = parse_seeking_alpha_xlsx(watchlist_bytes, filename="watchlist.xlsx")
        self.assertEqual(parsed.sheet_name, "Summary")
        self.assertIsNone(parsed.detected_asset_class)
        self.assertEqual(parsed.row_count, 1)
        self.assertEqual(parsed.skipped_invalid, 1)  # TOTAL row
        self.assertEqual(parsed.rows[0].symbol, "AMD")
        self.assertAlmostEqual(parsed.rows[0].quant_rating, 4.97)
        self.assertNotIn("name", parsed.present_columns)
        self.assertNotIn("quant_ranking", parsed.present_columns)

        # Ratings-only workbook using alternate header names (Quant Score / SA Analysts Score / Wall St. Score)
        ratings_only_bytes = _build_xlsx_bytes(
            {
                "Dividends": [["Symbol", "Yield"], ["AMD", "-"]],
                "Ratings": [
                    ["Symbol", "Quant Score", "SA Analysts Score", "Wall St. Score", "Valuation Grade"],
                    ["COHR", 4.62, 4.12, 4.48, "B-"],
                    ["NOG", "Not Covered", 3.10, 4.00, "A"],
                ],
            }
        )
        parsed_r = parse_seeking_alpha_xlsx(ratings_only_bytes, filename="ratings_only.xlsx")
        self.assertEqual(parsed_r.sheet_name, "Ratings")
        self.assertEqual(parsed_r.row_count, 1)
        self.assertEqual(parsed_r.skipped_no_quant, 1)
        self.assertEqual(parsed_r.rows[0].symbol, "COHR")
        self.assertAlmostEqual(parsed_r.rows[0].sa_analyst_rating, 4.12)
        self.assertAlmostEqual(parsed_r.rows[0].wall_street_rating, 4.48)

    def test_upsert_preserves_omitted_symbols_and_partial_columns(self):
        t1 = datetime.datetime(2026, 12, 10, 15, 0, 0, tzinfo=datetime.timezone.utc)
        t2 = datetime.datetime(2026, 12, 11, 15, 0, 0, tzinfo=datetime.timezone.utc)

        # Initial full Stocks screener upload
        full_stocks = _build_xlsx_bytes(
            {
                "Screener": [
                    ["Symbol", "Company Name", "Quant Rating", "SA Analyst Ratings", "Wall Street Ratings", "Quant Ranking"],
                    ["AMD", "Advanced Micro Devices, Inc.", 4.50, 3.70, 4.55, 42],
                    ["AVGO", "Broadcom Inc.", 4.10, 3.50, 4.70, 120],
                ]
            }
        )
        res1 = self.service.upsert_parsed_upload(parse_seeking_alpha_xlsx(full_stocks), uploaded_at=t1)
        self.assertEqual(res1["upserted"], 2)

        # Second upload: partial Watchlist Summary (no Company Name, no Quant Ranking, AVGO omitted, AMD updated)
        # Also includes AVGO? No, omit AVGO and include a no-quant row for a test symbol to ensure skip.
        partial_watchlist = _build_xlsx_bytes(
            {
                "Summary": [
                    ["Symbol", "Quant Rating", "SA Analyst Ratings", "Wall Street Ratings"],
                    ["AMD", 4.97, 3.89, 4.66],
                    ["AVGO", "-", 4.99, 4.99],  # Missing quant rating -> MUST NOT overwrite AVGO!
                ]
            }
        )
        res2 = self.service.upsert_parsed_upload(parse_seeking_alpha_xlsx(partial_watchlist), uploaded_at=t2)
        self.assertEqual(res2["upserted"], 1)
        self.assertEqual(res2["skipped_no_quant"], 1)

        # Verify AMD got new ratings + new timestamp while preserving Company Name, Quant Ranking, and STOCK asset_class
        amd_row = self.session.execute(
            select(TickerQuantRatings).where(TickerQuantRatings.symbol == "AMD")
        ).scalar_one()
        self.assertAlmostEqual(amd_row.quant_rating, 4.97)
        self.assertAlmostEqual(amd_row.sa_analyst_rating, 3.89)
        self.assertAlmostEqual(amd_row.wall_street_rating, 4.66)
        self.assertEqual(amd_row.name, "Advanced Micro Devices, Inc.")
        self.assertEqual(amd_row.quant_ranking, 42)
        self.assertEqual(amd_row.asset_class, ASSET_CLASS_STOCK)
        self.assertEqual(amd_row.uploaded_at.replace(tzinfo=datetime.timezone.utc), t2)

        # Verify AVGO was untouched (preserved prior ratings and t1 timestamp)
        avgo_row = self.session.execute(
            select(TickerQuantRatings).where(TickerQuantRatings.symbol == "AVGO")
        ).scalar_one()
        self.assertAlmostEqual(avgo_row.quant_rating, 4.10)
        self.assertAlmostEqual(avgo_row.sa_analyst_rating, 3.50)
        self.assertEqual(avgo_row.uploaded_at.replace(tzinfo=datetime.timezone.utc), t1)

    def test_symbol_normalization_and_ticker_mappings(self):
        now = datetime.datetime(2026, 12, 11, 14, 0, 0, tzinfo=datetime.timezone.utc)
        stocks = _build_xlsx_bytes(
            {
                "Screener": [
                    ["Symbol", "Company Name", "Quant Rating", "SA Analyst Ratings", "Wall Street Ratings", "Quant Ranking"],
                    ["BRK.B", "Berkshire Hathaway Inc.", 3.45, 3.60, 4.10, 812],
                ]
            }
        )
        self.service.upsert_parsed_upload(parse_seeking_alpha_xlsx(stocks), uploaded_at=now)

        # Add Fidelity -> Yahoo mapping BRK/B -> BRK-B
        self.session.add(
            TickerMappings(broker_name="Fidelity", raw_symbol="BRK/B", provider_symbol="BRK-B")
        )
        self.session.commit()

        results = self.service.get_ratings(
            ["BRK/B", "BRK-B", "BRK.B"],
            broker_name="Fidelity",
            as_of_utc=now + datetime.timedelta(hours=1),
        )
        for key in ("BRK/B", "BRK-B", "BRK.B"):
            self.assertTrue(results[key].is_available, f"Expected match for {key}")
            self.assertEqual(results[key].matched_symbol, "BRK.B")
            self.assertAlmostEqual(results[key].quant_rating, 3.45)

    def test_strict_fail_closed_seven_day_freshness(self):
        upload_ts = datetime.datetime(2026, 12, 1, 14, 0, 0, tzinfo=datetime.timezone.utc)
        stocks = _build_xlsx_bytes(
            {
                "Screener": [
                    ["Symbol", "Company Name", "Quant Rating", "SA Analyst Ratings", "Wall Street Ratings", "Quant Ranking"],
                    ["AMD", "Advanced Micro Devices, Inc.", 4.97, 3.89, 4.66, 12],
                ]
            }
        )
        self.service.upsert_parsed_upload(parse_seeking_alpha_xlsx(stocks), uploaded_at=upload_ts)

        # 6.9 days later -> FRESH and available
        fresh_check_time = upload_ts + datetime.timedelta(days=6, hours=22)
        fresh_res = self.service.get_rating("AMD", as_of_utc=fresh_check_time)
        self.assertTrue(fresh_res.is_available)
        self.assertFalse(fresh_res.is_stale)
        self.assertAlmostEqual(fresh_res.quant_rating, 4.97)
        self.assertAlmostEqual(fresh_res.sa_analyst_rating, 3.89)
        self.assertAlmostEqual(fresh_res.wall_street_rating, 4.66)
        self.assertEqual(fresh_res.quant_ranking, 12)
        self.assertEqual(format_quant_rating_cell(fresh_res), "4.97")

        # 7.1 days later -> STALE, STRICTLY FAIL-CLOSED (all ratings None!)
        stale_check_time = upload_ts + datetime.timedelta(days=7, hours=2)
        stale_res = self.service.get_rating("AMD", as_of_utc=stale_check_time)
        self.assertFalse(stale_res.is_available)
        self.assertTrue(stale_res.is_stale)
        self.assertIsNone(stale_res.quant_rating)
        self.assertIsNone(stale_res.sa_analyst_rating)
        self.assertIsNone(stale_res.wall_street_rating)
        self.assertIsNone(stale_res.quant_ranking)
        self.assertIsNotNone(stale_res.uploaded_at)
        self.assertEqual(format_quant_rating_cell(stale_res), "—")

        # Configurable override: max_age_days=3 makes a 4-day-old rating stale
        override_check = upload_ts + datetime.timedelta(days=4)
        self.assertTrue(self.service.get_rating("AMD", max_age_days=QUANT_RATING_MAX_AGE_DAYS, as_of_utc=override_check).is_available)
        self.assertFalse(self.service.get_rating("AMD", max_age_days=3, as_of_utc=override_check).is_available)

        # Status summary accurately reflects fresh vs stale counts
        status_fresh = self.service.get_ratings_status(as_of_utc=fresh_check_time)
        self.assertEqual(status_fresh.stock_total, 1)
        self.assertEqual(status_fresh.stock_fresh, 1)
        self.assertEqual(status_fresh.stale_count, 0)

        status_stale = self.service.get_ratings_status(as_of_utc=stale_check_time)
        self.assertEqual(status_stale.stock_total, 1)
        self.assertEqual(status_stale.stock_fresh, 0)
        self.assertEqual(status_stale.stale_count, 1)

    def test_bundle_b_extended_columns_derived_target_and_guardrails(self):
        now = datetime.datetime(2026, 12, 19, 12, 0, tzinfo=datetime.timezone.utc)
        wb = _build_xlsx_bytes(
            {
                "Screener": [
                    [
                        "Symbol", "Company Name", "Price", "Quant Rating", "Target Price Return %",
                        "Valuation", "Growth", "Profitability", "Momentum", "EPS Rev.",
                        "Div Safety", "Div Rate FWD", "Payout Ratio", "Frequency", "Ex-Div Date",
                        "Market Cap", "Sector & Industry", "Short Interest",
                    ],
                    # Normal large-cap with valid target return (+63.724% -> $141.22 * 1.63724 = $231.21)
                    [
                        "NVDA", "NVIDIA Corporation", 141.22, 3.48, 0.63724,
                        "B+", "A+", "A+", "D+", "B-",
                        "A+", 1.0, 0.062, "Quarterly", 46358,
                        3398176900000, "Semiconductors", 0.0139,
                    ],
                    # Broken -100% target bug -> sa_target_price MUST be None!
                    [
                        "BUG1", "Buggy Target Corp", 50.0, 4.10, -1.0,
                        "A", "A", "A", "A", "A",
                        "-", "-", "-", "-", "-",
                        2000000000, "Software", 0.02,
                    ],
                    # Extreme +10,000% micro-cap outlier -> sa_target_price None + Tier 2 Micro-Cap!
                    [
                        "PARA", "Parabolic Technologies, Inc.", 2.26, 2.76, 106.18,
                        "A+", "B-", "D-", "F", "A-",
                        "-", "-", "-", "-", "-",
                        1537222, "Application Software", 0.18,
                    ],
                    # Direct MLP -> Tier 1 MLP_K1!
                    [
                        "MNR", "Mach Natural Resources LP", 7.17, 2.20, 1.09,
                        "A+", "F", "C+", "D-", "F",
                        "D-", 0.88, 1.8817, "Quarterly", 46342,
                        1221737700, "Oil and Gas Exploration and Production", 0.0066,
                    ],
                ]
            }
        )
        parsed = parse_seeking_alpha_xlsx(wb, filename="Stocks_BundleB.xlsx")
        self.assertEqual(parsed.row_count, 4)
        self.assertEqual(parsed.guardrail_tier_counts[1], 1)  # MNR
        self.assertEqual(parsed.guardrail_tier_counts[2], 1)  # PARA

        self.service.upsert_parsed_upload(parsed, uploaded_at=now)
        res = self.service.get_ratings(["NVDA", "BUG1", "PARA", "MNR"], as_of_utc=now + datetime.timedelta(hours=1))

        nvda = res["NVDA"]
        self.assertTrue(nvda.is_available)
        self.assertAlmostEqual(nvda.sa_target_price, 231.211, places=2)
        self.assertAlmostEqual(nvda.market_cap, 3398176900000.0)
        self.assertEqual(nvda.sector_industry, "Semiconductors")
        self.assertIsNone(nvda.risk_tier)
        self.assertEqual(nvda.metrics["factor_grades"]["growth"], "A+")
        self.assertAlmostEqual(nvda.metrics["dividends"]["payout_ratio_pct"], 6.2, places=1)
        self.assertEqual(nvda.metrics["dividends"]["ex_div_date"], "2026-12-02")
        # Ensure SA export Price is NEVER stored in metrics!
        self.assertNotIn("price", nvda.metrics)

        self.assertIsNone(res["BUG1"].sa_target_price)
        self.assertIsNone(res["PARA"].sa_target_price)
        self.assertEqual(res["PARA"].risk_tier, 2)
        self.assertEqual(res["MNR"].risk_tier, 1)
        self.assertIn("MLP_K1", res["MNR"].risk_flags)


if __name__ == "__main__":
    unittest.main()
