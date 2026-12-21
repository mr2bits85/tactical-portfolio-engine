"""
Unit tests for the live-synced Guide & Wiki content engine (`wiki_content.py`).
"""
import unittest

from fundamentals_service import (
    DEFAULT_FUNDAMENTALS_TTL_HOURS,
    MANUAL_REFRESH_COOLDOWN_MINUTES,
    MAX_UNCACHED_BATCH,
)
from market_breadth_service import (
    BREADTH_MAX_STALE_TRADING_DAYS,
    BREADTH_SCAN_COOLDOWN_MINUTES,
    OSCILLATOR_OVERBOUGHT,
    OSCILLATOR_OVERSOLD,
)
from market_data_service import DEFAULT_MAX_AGE_MINUTES
from portfolio_strategy_service import (
    CORE_BUY_ZONE_MAX_WIDTH_PCT,
    CORE_SUPPORT_ZONE_BAND_PCT,
    DEPLOY_DEFAULT_MIN_QUALITY,
    DEPLOY_DEFAULT_MIN_SCORE,
    MANUAL_TARGET_PROXIMITY_PCT,
)
from quant_ratings_service import QUANT_RATING_MAX_AGE_DAYS
from security_guardrails import FLAG_METADATA
from tqqq_service import (
    ADX_PERIOD,
    ADX_THRESHOLD,
    FAST_EMA_PERIOD,
    SLOW_EMA_PERIOD,
)
from wiki_content import (
    get_glossary_items,
    get_topic_map,
    get_wiki_topics,
    search_wiki,
)


class TestWikiContent(unittest.TestCase):
    def test_all_eight_topics_exist_with_unique_entry_ids(self):
        expected_keys = [
            "overview",
            "market_breadth",
            "portfolio",
            "zones_stops",
            "deploy_capital",
            "tqqq",
            "guardrails",
            "data_freshness",
        ]
        topics = get_wiki_topics()
        self.assertEqual([t.key for t in topics], expected_keys)

        topic_map = get_topic_map()
        self.assertEqual(set(topic_map.keys()), set(expected_keys))

        seen_ids = set()
        for topic in topics:
            self.assertTrue(topic.icon.strip())
            self.assertTrue(topic.title.strip())
            self.assertTrue(topic.subtitle.strip())
            self.assertGreaterEqual(len(topic.entries), 2, f"Topic {topic.key} should have >= 2 entries")
            for entry in topic.entries:
                self.assertNotIn(entry.id, seen_ids, f"Duplicate entry ID: {entry.id}")
                seen_ids.add(entry.id)
                self.assertTrue(entry.title.strip())
                self.assertTrue(entry.summary.strip())
                self.assertTrue(entry.how_it_works.strip())

    def test_calculation_topics_include_worked_numerical_examples(self):
        topic_map = get_topic_map()
        calc_topics = [
            "market_breadth",
            "portfolio",
            "zones_stops",
            "deploy_capital",
            "tqqq",
            "data_freshness",
        ]
        for key in calc_topics:
            with_examples = [e for e in topic_map[key].entries if e.example and e.example.strip()]
            self.assertGreaterEqual(
                len(with_examples),
                1,
                f"Expected worked numerical example(s) in topic '{key}'",
            )

    def test_live_constants_are_dynamically_synced(self):
        topic_map = get_topic_map()

        def _topic_text(key: str) -> str:
            t = topic_map[key]
            return " ".join(
                f"{e.title} {e.summary} {e.how_it_works} {e.example or ''}" for e in t.entries
            )

        freshness_text = _topic_text("data_freshness")
        self.assertIn(f"{DEFAULT_MAX_AGE_MINUTES} minutes", freshness_text)
        self.assertIn(f"{QUANT_RATING_MAX_AGE_DAYS} days", freshness_text)
        self.assertIn(f"{DEFAULT_FUNDAMENTALS_TTL_HOURS} hours", freshness_text)
        self.assertIn(f"{MAX_UNCACHED_BATCH}", freshness_text)
        self.assertIn(f"{MANUAL_REFRESH_COOLDOWN_MINUTES}-min", freshness_text)
        self.assertIn(f"{BREADTH_MAX_STALE_TRADING_DAYS} US trading days", freshness_text)
        self.assertIn(f"{BREADTH_SCAN_COOLDOWN_MINUTES}-min", freshness_text)

        zones_text = _topic_text("zones_stops")
        self.assertIn(f"{CORE_SUPPORT_ZONE_BAND_PCT:.0f}%", zones_text)
        self.assertIn(f"{CORE_BUY_ZONE_MAX_WIDTH_PCT:.0f}%", zones_text)

        deploy_text = _topic_text("deploy_capital")
        self.assertIn(f"{int(DEPLOY_DEFAULT_MIN_SCORE)}/100", deploy_text)
        self.assertIn(f"{int(DEPLOY_DEFAULT_MIN_QUALITY)}/60", deploy_text)
        self.assertIn(f"{MANUAL_TARGET_PROXIMITY_PCT:.1f}%", deploy_text)

        tqqq_text = _topic_text("tqqq")
        self.assertIn(f"{FAST_EMA_PERIOD}-Day EMA", tqqq_text)
        self.assertIn(f"{SLOW_EMA_PERIOD}-Day EMA", tqqq_text)
        self.assertIn(f"{ADX_PERIOD}-Day Wilder ADX > {ADX_THRESHOLD:.0f}", tqqq_text)

        breadth_text = _topic_text("market_breadth")
        self.assertIn(f"{OSCILLATOR_OVERBOUGHT:+.0f}%", breadth_text)
        self.assertIn(f"{OSCILLATOR_OVERSOLD:+.0f}%", breadth_text)

    def test_guardrails_topic_covers_every_flag_metadata_entry(self):
        guardrails_topic = get_topic_map()["guardrails"]
        combined = " ".join(f"{e.title} {e.summary} {e.how_it_works}" for e in guardrails_topic.entries)
        for flag_code, meta in FLAG_METADATA.items():
            self.assertIn(
                flag_code,
                combined,
                f"Guardrail code '{flag_code}' missing from Guide & Wiki",
            )
            self.assertIn(
                meta["badge"],
                combined,
                f"Guardrail badge for '{flag_code}' missing from Guide & Wiki",
            )
            self.assertIn(
                meta["detail"],
                combined,
                f"Guardrail detail for '{flag_code}' missing from Guide & Wiki",
            )

    def test_glossary_is_sorted_and_complete(self):
        items = get_glossary_items()
        self.assertGreaterEqual(len(items), 25)
        terms_lower = [item.term.lower() for item in items]
        self.assertEqual(terms_lower, sorted(terms_lower))
        for item in items:
            self.assertTrue(item.term.strip())
            self.assertTrue(item.category.strip())
            self.assertTrue(item.definition.strip())

    def test_search_wiki_key_terms_and_edge_cases(self):
        expected_hits = {
            "RANA": "market_breadth",
            "Price Score": "deploy_capital",
            "Buy Zone": "zones_stops",
            "ADX": "tqqq",
            "Leash": "zones_stops",
            "K-1": "guardrails",
            "Chase Cap": "deploy_capital",
            "Recovery": "market_breadth",
        }
        for query, expected_topic_key in expected_hits.items():
            entries, glossary = search_wiki(query)
            self.assertTrue(
                len(entries) > 0 or len(glossary) > 0,
                f"Expected hits for query '{query}'",
            )
            entry_topics = {topic.key for topic, _ in entries}
            self.assertIn(
                expected_topic_key,
                entry_topics,
                f"Expected topic '{expected_topic_key}' in search results for '{query}' (got {entry_topics})",
            )

        # Multi-token case-insensitive search
        multi_entries, _ = search_wiki("buy zone 10%")
        self.assertGreaterEqual(len(multi_entries), 1)

        # Empty / whitespace / non-matching queries return empty lists cleanly
        self.assertEqual(search_wiki(""), ([], []))
        self.assertEqual(search_wiki("   "), ([], []))
        self.assertEqual(search_wiki("zzzz_nonexistent_xyz_999"), ([], []))


if __name__ == "__main__":
    unittest.main()
