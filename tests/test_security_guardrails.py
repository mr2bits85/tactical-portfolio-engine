"""Unit tests for the 3-Tier Tax-Trap & Security Warning Classifier (Bundle B)."""
import unittest

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from models import Base
from security_guardrails import (
    FLAG_BDC,
    FLAG_CCORP_MLP_ETF,
    FLAG_COMMODITY_K1_ETF,
    FLAG_FOREIGN_ADR,
    FLAG_FOREIGN_OTC_FEE,
    FLAG_FOREIGN_UCITS_PFIC,
    FLAG_LEVERAGED_ETF,
    FLAG_MICRO_CAP_PENNY,
    FLAG_MLP_K1,
    FLAG_OPTION_INCOME_ROC,
    FLAG_REIT,
    FLAG_ROYALTY_TRUST,
    SecurityGuardrailService,
    classify_security,
)


class TestSecurityGuardrailsClassifier(unittest.TestCase):
    def test_tier1_mlps_k1_commodities_and_ucits_pfic(self):
        # Direct MLPs (by name and by curated ticker)
        r_mnr = classify_security("MNR", name="Mach Natural Resources LP", asset_class="STOCK", market_cap=1.2e9)
        self.assertEqual(r_mnr.risk_tier, 1)
        self.assertIn(FLAG_MLP_K1, r_mnr.flags)

        r_et = classify_security("ET", name="Energy Transfer", asset_class="STOCK", market_cap=55e9)
        self.assertEqual(r_et.risk_tier, 1)
        self.assertIn(FLAG_MLP_K1, r_et.flags)

        # K-1 Commodity LP ETFs
        r_uso = classify_security("USO", name="United States Oil Fund LP ETF", asset_class="ETF", market_cap=1.5e9)
        self.assertEqual(r_uso.risk_tier, 1)
        self.assertIn(FLAG_COMMODITY_K1_ETF, r_uso.flags)

        r_dbc = classify_security("DBC", name="Invesco DB Commodity Index Tracking Fund", asset_class="ETF", market_cap=1.2e9)
        self.assertEqual(r_dbc.risk_tier, 1)
        self.assertIn(FLAG_COMMODITY_K1_ETF, r_dbc.flags)

        # Critical exemption: 'No K-1' / 'K-1 Free' commodity ETFs must NOT be flagged Tier 1!
        r_oilk = classify_security(
            "OILK",
            name="ProShares K-1 Free Crude Oil ETF",
            asset_class="ETF",
            sector_industry="Commodity Energy",
            market_cap=200e6,
        )
        self.assertNotEqual(r_oilk.risk_tier, 1)
        self.assertNotIn(FLAG_COMMODITY_K1_ETF, r_oilk.flags)

        # Foreign UCITS ETF (PFIC Form 8621 + $50 fee)
        r_ucits = classify_security("FCBRF", name="iShares Core MSCI World UCITS ETF", asset_class="ETF", market_cap=5e9)
        self.assertEqual(r_ucits.risk_tier, 1)
        self.assertIn(FLAG_FOREIGN_UCITS_PFIC, r_ucits.flags)

    def test_tier2_option_income_foreign_otc_and_microcap(self):
        r_ym = classify_security(
            "MRNY",
            name="YieldMax MRNA Option Income Strategy ETF",
            asset_class="ETF",
            sector_industry="Alternative Relative Value",
            market_cap=120e6,
        )
        self.assertEqual(r_ym.risk_tier, 2)
        self.assertIn(FLAG_OPTION_INCOME_ROC, r_ym.flags)

        r_otc = classify_security("BYDDF", name="BYD Company Limited", asset_class="STOCK", market_cap=90e9)
        self.assertEqual(r_otc.risk_tier, 2)
        self.assertIn(FLAG_FOREIGN_OTC_FEE, r_otc.flags)

        r_micro = classify_security("PARA", name="Parabolic Technologies, Inc.", asset_class="STOCK", market_cap=1.5e6)
        self.assertEqual(r_micro.risk_tier, 2)
        self.assertIn(FLAG_MICRO_CAP_PENNY, r_micro.flags)

    def test_tier3_leveraged_etfs_reits_bdcs_adrs_and_ccorp_mlp_etfs(self):
        # Leveraged ETFs MUST be Tier 3 (not Tier 1/2!) per user preference
        r_tqqq = classify_security("TQQQ", name="ProShares UltraPro QQQ", asset_class="ETF", market_cap=20e9)
        self.assertEqual(r_tqqq.risk_tier, 3)
        self.assertIn(FLAG_LEVERAGED_ETF, r_tqqq.flags)

        r_ptir = classify_security(
            "PTIR",
            name="GraniteShares 2x Long PLTR Daily ETF",
            asset_class="ETF",
            sector_industry="Alternative Equity Leveraged",
            market_cap=300e6,
        )
        self.assertEqual(r_ptir.risk_tier, 3)
        self.assertIn(FLAG_LEVERAGED_ETF, r_ptir.flags)

        # REIT, BDC, Royalty Trust, ADR, C-Corp MLP ETF
        r_reit = classify_security("O", name="Realty Income Corporation", asset_class="STOCK", sector_industry="Retail REITs", market_cap=50e9)
        self.assertEqual(r_reit.risk_tier, 3)
        self.assertIn(FLAG_REIT, r_reit.flags)

        r_bdc = classify_security("ARCC", name="Ares Capital Corporation", asset_class="STOCK", market_cap=14e9)
        self.assertEqual(r_bdc.risk_tier, 3)
        self.assertIn(FLAG_BDC, r_bdc.flags)

        r_roy = classify_security("SJT", name="San Juan Basin Royalty Trust", asset_class="STOCK", market_cap=600e6)
        self.assertEqual(r_roy.risk_tier, 3)
        self.assertIn(FLAG_ROYALTY_TRUST, r_roy.flags)

        r_adr = classify_security("BYDDY", name="BYD Company Limited ADR", asset_class="STOCK", market_cap=90e9)
        self.assertEqual(r_adr.risk_tier, 3)
        self.assertIn(FLAG_FOREIGN_ADR, r_adr.flags)

        r_amlp = classify_security("AMLP", name="Alerian MLP ETF", asset_class="ETF", market_cap=8e9)
        self.assertEqual(r_amlp.risk_tier, 3)
        self.assertIn(FLAG_CCORP_MLP_ETF, r_amlp.flags)
        self.assertNotIn(FLAG_MLP_K1, r_amlp.flags)

        # Clean large-cap stock -> None
        r_nvda = classify_security("NVDA", name="NVIDIA Corporation", asset_class="STOCK", sector_industry="Semiconductors", market_cap=3.4e12)
        self.assertIsNone(r_nvda.risk_tier)
        self.assertEqual(r_nvda.flags, ())

    def test_yfinance_summary_safety_net_and_admin_overrides(self):
        # Unknown ticker whose yfinance business summary reveals it is an MLP
        r_sum = classify_security(
            "NEWLP",
            name="New Energy Holdings",
            asset_class="STOCK",
            market_cap=2e9,
            business_summary="New Energy Holdings operates as a master limited partnership in midstream pipelines.",
        )
        self.assertEqual(r_sum.risk_tier, 1)
        self.assertIn(FLAG_MLP_K1, r_sum.flags)

        # Admin Override CRUD in SQLite
        engine = create_engine("sqlite:///:memory:")
        Base.metadata.create_all(engine)
        Session = sessionmaker(bind=engine)
        session = Session()
        try:
            svc = SecurityGuardrailService(session)
            svc.upsert_override("ET", override_tier=0, note="Test exempt")
            ov_map = svc.get_override_map()
            r_exempt = classify_security("ET", name="Energy Transfer LP", override=ov_map.get("ET"))
            self.assertIsNone(r_exempt.risk_tier)
            self.assertTrue(r_exempt.override_applied)

            svc.upsert_override("XYZ", override_tier=1, flag_code=FLAG_MLP_K1, note="Custom MLP")
            ov_map2 = svc.get_override_map()
            r_forced = classify_security("XYZ", name="XYZ Corp", override=ov_map2.get("XYZ"))
            self.assertEqual(r_forced.risk_tier, 1)
            self.assertEqual(r_forced.flags, (FLAG_MLP_K1,))

            self.assertTrue(svc.delete_override("XYZ"))
            self.assertNotIn("XYZ", svc.get_override_map())
        finally:
            session.close()
            engine.dispose()


if __name__ == "__main__":
    unittest.main()
