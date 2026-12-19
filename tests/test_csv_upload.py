"""
Phase 2, Step 3: Fidelity Trader Plus CSV Upload - Unit Test Suite

Tests FidelityPortfolioParser, user-scoped execute_state_override,
find_missing_user_accounts, and multi-user portfolio isolation against
an in-memory SQLite database.
"""
from datetime import datetime, timezone
import os
import sys
import unittest

from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from auth import get_or_create_user_record
from csv_parser import (
    ASSET_CASH,
    ASSET_EQUITY,
    ASSET_OPTION,
    FidelityPortfolioParser,
)
from data_processor import execute_state_override, find_missing_user_accounts
from models import Base, BrokerageAccounts, PortfolioSnapshots, Users


SAMPLE_FIDELITY_CSV = '''"Positions 
All Accounts 
as of 12/10/2026 at 11:02:48 PM"

Symbol,Account,Quantity,Last,$ Avg Cost,Basis,Description,Earnings Date,Div Ex-Date,Value
CSTM,Individual - TOD *1111,1,20.28,33.77,33.77,CONSTELLIUM SE (FRANCE) EUR0.02 CLASS A,Feb-16-2027,--,20.28
AMD,Rollover IRA *2222,1,407.45,458,458,ADVANCED MICRO DEVICES INC,Feb-1-2027,--,407.45
AVGO,Rollover IRA *2222,1,322.66,341.55,341.55,BROADCOM INC COM,Mar-2-2027,Dec-21-2026,322.66
Cash (SPAXX),Rollover IRA *2222,"1,000.00",1.00,--,--,FIDELITY GOVERNMENT MONEY MARKET,--,Nov-3-2025,"1,000.00"
TQQQ270115C50,Rollover IRA *2222,1,2.45,5.91,591.00,TQQQ JAN 15 2027 $50 CALL,--,--,245.00
STX,ROTH IRA *3333,1,504.57,750.16,750.16,SEAGATE TECHNOLOGY HLDGS PUB LTD CO SEAGATE TECHNOLOGY HOLDINGS PLC ORDINARY SHARES ISIN #IE00BKVD2N49,Jan-25-2027,Dec-23-2026,504.57
F270115C13,ROTH IRA *3333,-1,0.08,0.14,14.00,F JAN 15 2027 $13 CALL,Feb-8-2027,--,-8.00
TQQQ270319C48,ROTH IRA *3333,1,5.80,11.3,1130.00,TQQQ MAR 19 2027 $48 CALL,--,--,580.00


Disclosure
"The data and information in this spreadsheet is provided to you solely for your use and is not for distribution. 
Brokerage services are provided by Fidelity Brokerage Services LLC (FBS), 900 Salem Street, Smithfield, RI 02917."
'''


class TestFidelityPortfolioParser(unittest.TestCase):
    """Tests for Fidelity Trader Plus CSV parsing and classification."""

    def test_parses_real_fidelity_trader_plus_sample(self):
        parsed = FidelityPortfolioParser.parse_csv(SAMPLE_FIDELITY_CSV)

        # Export timestamp: 12/10/2026 11:02:48 PM EST == 2026-12-11 04:02:48 UTC
        self.assertEqual(
            parsed.exported_at,
            datetime(2026, 12, 11, 4, 2, 48, tzinfo=timezone.utc),
        )

        # Accounts & totals (Disclosure block excluded cleanly)
        self.assertEqual(len(parsed.accounts), 3)
        self.assertEqual(parsed.total_positions, 8)
        self.assertEqual(
            parsed.counts_by_asset_type,
            {ASSET_EQUITY: 4, ASSET_CASH: 1, ASSET_OPTION: 3},
        )

        # Quoted comma cash row with '--' basis/avg_cost
        rollover = {h["symbol"]: h for h in parsed.accounts["Rollover IRA *2222"]}
        cash = rollover["Cash (SPAXX)"]
        self.assertEqual(cash["asset_type"], ASSET_CASH)
        self.assertEqual(cash["quantity"], 1000.0)
        self.assertIsNone(cash["avg_cost"])
        self.assertIsNone(cash["basis"])
        self.assertEqual(cash["value"], 1000.0)

        # Long & short options with signed quantities & negative short value
        roth = {h["symbol"]: h for h in parsed.accounts["ROTH IRA *3333"]}
        short_call = roth["F270115C13"]
        self.assertEqual(short_call["asset_type"], ASSET_OPTION)
        self.assertEqual(short_call["quantity"], -1.0)
        self.assertEqual(short_call["avg_cost"], 0.14)
        self.assertEqual(short_call["basis"], 14.0)
        self.assertEqual(short_call["value"], -8.0)

        # Long STX description preserved intact
        stx = roth["STX"]
        self.assertEqual(stx["asset_type"], ASSET_EQUITY)
        self.assertIn("ISIN #IE00BKVD2N49", stx["description"])

    def test_reordered_columns_extra_ignored_and_derived_avg_cost(self):
        csv_text = (
            "Delta,Basis,Theta,Quantity,Account,Open Interest,Symbol\n"
            "0.55,1000.00,-0.02,10,ROTH *9999,500,AAPL\n"
            "0.40,591.00,-0.05,1,ROTH *9999,120,TQQQ270115C50\n"
            "-0.20,14.00,0.01,-1,ROTH *9999,80,F270115C13\n"
        )
        parsed = FidelityPortfolioParser.parse_csv(csv_text)
        self.assertEqual(parsed.total_positions, 3)

        holdings = {h["symbol"]: h for h in parsed.accounts["ROTH *9999"]}
        # Derived avg_cost for equity: 1000 / 10 = 100.0
        self.assertAlmostEqual(holdings["AAPL"]["avg_cost"], 100.0, places=4)
        # Derived avg_cost for long option: 591 / (1 * 100) = 5.91
        self.assertAlmostEqual(holdings["TQQQ270115C50"]["avg_cost"], 5.91, places=4)
        # Derived avg_cost for short option: abs(14 / (-1 * 100)) = 0.14
        self.assertAlmostEqual(holdings["F270115C13"]["avg_cost"], 0.14, places=4)

    def test_missing_required_column_raises_clear_error(self):
        bad_csv = "Symbol,Account,Quantity,Last\nAAPL,ROTH *1111,10,200.00\n"
        with self.assertRaises(ValueError) as ctx:
            FidelityPortfolioParser.parse_csv(bad_csv)
        self.assertIn("Basis", str(ctx.exception))


class TestStateOverrideAndMultiUser(unittest.TestCase):
    """Tests for user-scoped state override, missing-account guard, and multi-user isolation."""

    def setUp(self):
        self.engine = create_engine("sqlite:///:memory:")
        Base.metadata.create_all(bind=self.engine)
        self.Session = sessionmaker(bind=self.engine)
        self.session = self.Session()
        self.user_a = get_or_create_user_record(self.session, "user_a@example.com")
        self.user_b = get_or_create_user_record(self.session, "user_b@example.com")

    def tearDown(self):
        self.session.close()
        self.engine.dispose()

    def test_user_auto_provisioning_is_idempotent(self):
        again = get_or_create_user_record(self.session, "  USER_A@Example.com ")
        self.assertEqual(again.id, self.user_a.id)
        self.assertEqual(again.role, "user")

    def test_missing_account_preserved_by_default_and_wiped_when_confirmed(self):
        # Initial upload with 3 accounts
        initial = FidelityPortfolioParser.parse_csv(SAMPLE_FIDELITY_CSV)
        res1 = execute_state_override(initial, self.session, user_id=self.user_a.id)
        self.assertEqual(res1["accounts_updated"], 3)
        self.assertEqual(res1["positions_saved"], 8)

        # Follow-up upload containing ONLY Individual - TOD *1111 (missing Rollover IRA & ROTH IRA)
        partial_csv = (
            "Symbol,Account,Quantity,Basis\n"
            "MSFT,Individual - TOD *1111,5,2000.00\n"
        )
        partial = FidelityPortfolioParser.parse_csv(partial_csv)

        missing = find_missing_user_accounts(
            self.session,
            user_id=self.user_a.id,
            incoming_account_numbers=partial.account_names,
        )
        missing_names = {m["account_number"]: m["position_count"] for m in missing}
        self.assertEqual(
            missing_names,
            {"ROTH IRA *3333": 3, "Rollover IRA *2222": 4},
        )

        # Commit confirming wipe ONLY for ROTH IRA *3333 (keep Rollover IRA *2222)
        res2 = execute_state_override(
            partial,
            self.session,
            user_id=self.user_a.id,
            accounts_to_wipe=["ROTH IRA *3333"],
        )
        self.assertEqual(res2["accounts_updated"], 1)
        self.assertEqual(res2["positions_saved"], 1)
        self.assertEqual(res2["accounts_wiped"], 1)
        self.assertEqual(res2["positions_wiped"], 3)

        # Verify DB state:
        # - Individual - TOD *1111 replaced with MSFT (1 pos)
        # - Rollover IRA *2222 preserved untouched (4 pos)
        # - ROTH IRA *3333 wiped (0 pos)
        rows = self.session.execute(
            select(BrokerageAccounts.account_number, PortfolioSnapshots.symbol)
            .join(PortfolioSnapshots, BrokerageAccounts.id == PortfolioSnapshots.account_id)
            .where(BrokerageAccounts.user_id == self.user_a.id)
        ).fetchall()

        by_acct = {}
        for acct_num, sym in rows:
            by_acct.setdefault(acct_num, []).append(sym)

        self.assertEqual(by_acct.get("Individual - TOD *1111"), ["MSFT"])
        self.assertEqual(len(by_acct.get("Rollover IRA *2222", [])), 4)
        self.assertNotIn("ROTH IRA *3333", by_acct)

    def test_multi_user_isolation_even_with_identical_account_names(self):
        csv_a = "Symbol,Account,Quantity,Basis\nAAPL,ROTH IRA *3333,10,1500.00\n"
        csv_b = "Symbol,Account,Quantity,Basis\nNVDA,ROTH IRA *3333,20,2400.00\n"

        execute_state_override(
            FidelityPortfolioParser.parse_csv(csv_a),
            self.session,
            user_id=self.user_a.id,
        )
        execute_state_override(
            FidelityPortfolioParser.parse_csv(csv_b),
            self.session,
            user_id=self.user_b.id,
        )

        # User A re-uploads with different holding; User B's ROTH IRA *3333 must remain untouched
        csv_a_v2 = "Symbol,Account,Quantity,Basis\nAMD,ROTH IRA *3333,5,1000.00\n"
        execute_state_override(
            FidelityPortfolioParser.parse_csv(csv_a_v2),
            self.session,
            user_id=self.user_a.id,
        )

        a_syms = self.session.execute(
            select(PortfolioSnapshots.symbol)
            .join(BrokerageAccounts, BrokerageAccounts.id == PortfolioSnapshots.account_id)
            .where(BrokerageAccounts.user_id == self.user_a.id)
        ).scalars().all()
        b_syms = self.session.execute(
            select(PortfolioSnapshots.symbol)
            .join(BrokerageAccounts, BrokerageAccounts.id == PortfolioSnapshots.account_id)
            .where(BrokerageAccounts.user_id == self.user_b.id)
        ).scalars().all()

        self.assertEqual(a_syms, ["AMD"])
        self.assertEqual(b_syms, ["NVDA"])

    def test_clear_user_portfolio_data_isolated_and_toggles(self):
        from datetime import datetime, timezone
        from data_processor import clear_user_portfolio_data
        from models import RecommendationActions, UserTickerSettings

        csv_a = "Symbol,Account,Quantity,Basis\nAAPL,ROTH IRA *3333,10,1500.00\nNVDA,Individual - TOD *1111,5,500.00\n"
        csv_b = "Symbol,Account,Quantity,Basis\nMSFT,ROTH IRA *3333,20,4000.00\n"

        execute_state_override(FidelityPortfolioParser.parse_csv(csv_a), self.session, user_id=self.user_a.id)
        execute_state_override(FidelityPortfolioParser.parse_csv(csv_b), self.session, user_id=self.user_b.id)

        now_utc = datetime.now(timezone.utc)
        # Seed ticker settings & action logs for both users
        self.session.add_all(
            [
                UserTickerSettings(
                    user_id=self.user_a.id,
                    symbol="AAPL",
                    category="Core",
                    conviction_score=5,
                    conviction_updated_at=now_utc,
                    notes="Keep this note",
                ),
                UserTickerSettings(
                    user_id=self.user_a.id,
                    symbol="NVDA",
                    category="Momentum",
                    conviction_score=4,
                    conviction_updated_at=now_utc,
                ),
                UserTickerSettings(
                    user_id=self.user_b.id,
                    symbol="MSFT",
                    category="Core",
                    conviction_score=5,
                    conviction_updated_at=now_utc,
                ),
                RecommendationActions(
                    user_id=self.user_a.id,
                    symbol="AAPL",
                    bucket="Core",
                    action_type="REVIEWED",
                    is_active=True,
                ),
                RecommendationActions(
                    user_id=self.user_b.id,
                    symbol="MSFT",
                    bucket="Core",
                    action_type="REVIEWED",
                    is_active=True,
                ),
            ]
        )
        self.session.commit()

        # Wipe User A accounts/holdings + buckets, keeping convictions
        res = clear_user_portfolio_data(
            self.session,
            user_id=self.user_a.id,
            clear_buckets=True,
            clear_convictions=False,
        )
        self.assertEqual(res["accounts_deleted"], 2)
        self.assertEqual(res["positions_deleted"], 2)
        self.assertEqual(res["actions_deleted"], 1)
        self.assertEqual(res["buckets_cleared"], 2)
        self.assertEqual(res["convictions_cleared"], 0)

        # User A holdings/accounts gone, convictions & notes still intact
        a_accts = self.session.execute(
            select(BrokerageAccounts).where(BrokerageAccounts.user_id == self.user_a.id)
        ).scalars().all()
        self.assertEqual(len(a_accts), 0)

        a_aapl = self.session.execute(
            select(UserTickerSettings).where(
                UserTickerSettings.user_id == self.user_a.id,
                UserTickerSettings.symbol == "AAPL",
            )
        ).scalar_one()
        self.assertEqual(a_aapl.category, "Unassigned")
        self.assertEqual(a_aapl.conviction_score, 5)
        self.assertEqual(a_aapl.notes, "Keep this note")

        # Now also clear convictions for User A: NVDA row pruned, AAPL row kept for its note
        res2 = clear_user_portfolio_data(
            self.session,
            user_id=self.user_a.id,
            clear_buckets=False,
            clear_convictions=True,
        )
        self.assertEqual(res2["convictions_cleared"], 2)
        a_remaining = self.session.execute(
            select(UserTickerSettings).where(UserTickerSettings.user_id == self.user_a.id)
        ).scalars().all()
        self.assertEqual([r.symbol for r in a_remaining], ["AAPL"])
        self.assertIsNone(a_remaining[0].conviction_score)
        self.assertEqual(a_remaining[0].notes, "Keep this note")

        # User B completely untouched
        b_syms = self.session.execute(
            select(PortfolioSnapshots.symbol)
            .join(BrokerageAccounts, BrokerageAccounts.id == PortfolioSnapshots.account_id)
            .where(BrokerageAccounts.user_id == self.user_b.id)
        ).scalars().all()
        self.assertEqual(b_syms, ["MSFT"])
        b_setting = self.session.execute(
            select(UserTickerSettings).where(UserTickerSettings.user_id == self.user_b.id)
        ).scalar_one()
        self.assertEqual(b_setting.category, "Core")
        self.assertEqual(b_setting.conviction_score, 5)
        b_actions = self.session.execute(
            select(RecommendationActions).where(RecommendationActions.user_id == self.user_b.id)
        ).scalars().all()
        self.assertEqual(len(b_actions), 1)

    def test_is_local_dev_user_guard(self):
        from unittest.mock import patch
        import auth

        with patch.dict(os.environ, {"DEV_USER_EMAIL": "local_tester@development.local"}, clear=False):
            os.environ.pop("K_SERVICE", None)
            with patch.object(auth, "_get_configured_dev_email", return_value="local_tester@development.local"):
                self.assertTrue(auth.is_local_dev_user({"email": "local_tester@development.local"}))
                self.assertFalse(auth.is_local_dev_user({"email": "realuser@gmail.com"}))
                self.assertFalse(auth.is_local_dev_user(None))

                # Must ALWAYS be False in Cloud Run (K_SERVICE set)
                with patch.dict(os.environ, {"K_SERVICE": "tactical-portfolio-engine-run"}, clear=False):
                    self.assertFalse(auth.is_local_dev_user({"email": "local_tester@development.local"}))


if __name__ == "__main__":
    unittest.main()
