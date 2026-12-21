"""
Tactical Portfolio Engine - In-App Guide & Wiki Reference Hub.

Live-synced documentation for every metric, score, target level, trailing stop,
breadth indicator, TQQQ gate, and security guardrail used across the app.
"""
import html
import os
import sys
from typing import Optional

import streamlit as st

sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from auth import get_current_user
from ui_components import escape_md_dollars, render_sidebar
from wiki_content import (
    GlossaryItem,
    WikiEntry,
    WikiTopic,
    get_glossary_items,
    get_topic_map,
    get_wiki_topics,
    search_wiki,
)

st.set_page_config(
    page_title="Tactical Portfolio Engine - Guide & Wiki",
    page_icon="📖",
    layout="wide",
)

GLOSSARY_TAB_KEY = "glossary"


def load_css() -> None:
    css_path = os.path.join(os.path.dirname(os.path.dirname(__file__)), "assets", "style.css")
    if os.path.exists(css_path):
        with open(css_path, encoding="utf-8") as f:
            st.markdown(f"<style>{f.read()}</style>", unsafe_allow_html=True)


def _select_section(section_key: str, *, clear_search: bool = False) -> None:
    """Update active Guide & Wiki section and keep URL query param synchronized."""
    st.session_state["wiki_selected_topic"] = section_key
    st.session_state["_wiki_last_qp"] = section_key
    if clear_search:
        st.session_state["_wiki_clear_search_pending"] = True
    st.query_params["topic"] = section_key


def _render_entry_card(
    entry: WikiEntry,
    *,
    topic_badge: Optional[WikiTopic] = None,
    show_jump_button: bool = False,
    key_prefix: str = "entry",
) -> None:
    """Render a single scannable Guide & Wiki reference card."""
    with st.container(border=True):
        badge_html = (
            f'<span class="wiki-topic-pill">{html.escape(topic_badge.icon)} {html.escape(topic_badge.title)}</span>'
            if topic_badge is not None
            else ""
        )
        st.markdown(
            f'<div class="wiki-entry-header">'
            f'<div class="wiki-entry-title">{html.escape(entry.title)}</div>'
            f"{badge_html}"
            "</div>"
            f'<div class="wiki-summary-box"><strong>What It Means:</strong> {html.escape(entry.summary)}</div>',
            unsafe_allow_html=True,
        )

        st.markdown("**How It's Calculated & Applied**")
        st.markdown(escape_md_dollars(entry.how_it_works))

        if entry.example:
            example_html = html.escape(entry.example).replace("\n", "<br/>")
            st.markdown(
                '<div class="wiki-example-box">'
                '<div class="wiki-example-label">🧮 Worked Numerical Example</div>'
                f"{example_html}"
                "</div>",
                unsafe_allow_html=True,
            )

        footer_left, footer_right = st.columns([4.0, 1.3])
        with footer_left:
            if entry.tags:
                pills = "".join(
                    f'<span class="wiki-tag-pill">#{html.escape(tag)}</span>'
                    for tag in entry.tags[:8]
                )
                st.markdown(f'<div class="wiki-tag-strip">{pills}</div>', unsafe_allow_html=True)
        if show_jump_button and topic_badge is not None:
            with footer_right:
                st.write("")
                if st.button(
                    f"Open {topic_badge.icon} Section →",
                    key=f"{key_prefix}_jump_{topic_badge.key}_{entry.id}",
                    use_container_width=True,
                ):
                    _select_section(topic_badge.key, clear_search=True)
                    st.rerun()


def _render_glossary_rows(items: list[GlossaryItem]) -> None:
    """Render clean, readable A-Z glossary rows."""
    if not items:
        st.info("No glossary terms match that filter.")
        return
    rows_html = []
    for item in items:
        rows_html.append(
            '<div class="wiki-glossary-row">'
            f'<div class="wiki-glossary-term">{html.escape(item.term)}</div>'
            f'<div class="wiki-glossary-cat">{html.escape(item.category)}</div>'
            f'<div class="wiki-glossary-def">{html.escape(item.definition)}</div>'
            "</div>"
        )
    st.markdown("".join(rows_html), unsafe_allow_html=True)


load_css()
current_user = get_current_user()
render_sidebar(current_user)

topics = get_wiki_topics()
topic_map = get_topic_map()
valid_keys = {t.key for t in topics} | {GLOSSARY_TAB_KEY}

# Resolve deep-linked query param (?topic=...) without fighting interactive tab clicks
qp_raw = st.query_params.get("topic")
if isinstance(qp_raw, list):
    qp_raw = qp_raw[0] if qp_raw else None
qp_topic = (qp_raw or "").strip().lower()

if qp_topic in valid_keys and st.session_state.get("_wiki_last_qp") != qp_topic:
    st.session_state["wiki_selected_topic"] = qp_topic
    st.session_state["_wiki_last_qp"] = qp_topic

active_section = st.session_state.get("wiki_selected_topic", "overview")
if active_section not in valid_keys:
    active_section = "overview"
    st.session_state["wiki_selected_topic"] = active_section

# Header
st.title("📖 Guide & Wiki")
st.caption(
    "Plain-English definitions, exact formulas, and worked numerical examples for every score, target, stop, "
    "breadth gauge, and tax guardrail in Tactical Portfolio Engine. All thresholds stay automatically synced "
    "with the live strategy engine."
)

# Live Global Search Bar
if st.session_state.pop("_wiki_clear_search_pending", False):
    st.session_state["wiki_search_query"] = ""

search_col, clear_col = st.columns([5.2, 0.9])
with search_col:
    search_query = st.text_input(
        "Search Guide & Wiki",
        placeholder="Search any term, formula, score, or guardrail (e.g., RANA, Buy Zone, Price Score, ADX, Leash, K-1, Chase Cap)...",
        label_visibility="collapsed",
        key="wiki_search_query",
    )
with clear_col:
    if st.button(
        "✖ Clear",
        use_container_width=True,
        disabled=not bool((search_query or "").strip()),
        key="wiki_clear_search_btn",
    ):
        st.session_state["_wiki_clear_search_pending"] = True
        st.rerun()

trimmed_query = (search_query or "").strip()

if trimmed_query:
    matched_entries, matched_glossary = search_wiki(trimmed_query)
    total_hits = len(matched_entries) + len(matched_glossary)
    if total_hits == 0:
        st.info(
            f"No reference topics or glossary terms matched **`{trimmed_query}`**. "
            "Try searching for terms like `RANA`, `Buy Zone`, `Price Score`, `ADX`, `Leash`, `K-1`, `Chase Cap`, `Recovery`, or `Tranche`."
        )
    else:
        st.markdown(
            f"Found **{len(matched_entries)}** reference topic card(s) and "
            f"**{len(matched_glossary)}** glossary term(s) matching **`{trimmed_query}`**."
        )
        if matched_entries:
            st.subheader("📘 Matching Guide Sections")
            for topic, entry in matched_entries:
                _render_entry_card(
                    entry,
                    topic_badge=topic,
                    show_jump_button=True,
                    key_prefix="search",
                )
        if matched_glossary:
            st.subheader("🔤 Matching A–Z Glossary Terms")
            _render_glossary_rows(matched_glossary)
else:
    # Two-row stateful topic navigation bar (8 topics + A-Z Glossary = 9 buttons)
    nav_items = [(t.key, f"{t.icon} {t.title}") for t in topics] + [
        (GLOSSARY_TAB_KEY, "🔤 A–Z Quick Glossary")
    ]
    row1 = nav_items[:5]
    row2 = nav_items[5:]

    cols1 = st.columns(len(row1))
    for col, (sec_key, sec_label) in zip(cols1, row1):
        with col:
            if st.button(
                sec_label,
                type="primary" if active_section == sec_key else "secondary",
                use_container_width=True,
                key=f"wiki_nav_{sec_key}",
            ):
                _select_section(sec_key)
                st.rerun()

    cols2 = st.columns(len(row2))
    for col, (sec_key, sec_label) in zip(cols2, row2):
        with col:
            if st.button(
                sec_label,
                type="primary" if active_section == sec_key else "secondary",
                use_container_width=True,
                key=f"wiki_nav_{sec_key}",
            ):
                _select_section(sec_key)
                st.rerun()

    st.write("")

    if active_section == GLOSSARY_TAB_KEY:
        glossary_items = list(get_glossary_items())
        categories = sorted({item.category for item in glossary_items})
        st.markdown(
            '<div class="wiki-topic-header">'
            '<div class="wiki-topic-title">🔤 A–Z Quick Glossary</div>'
            '<div class="wiki-topic-subtitle">'
            f"{len(glossary_items)} plain-English definitions of trading indicators, platform scores, and tax guardrails."
            "</div>"
            "</div>",
            unsafe_allow_html=True,
        )
        cat_col, _ = st.columns([1.8, 3.2])
        with cat_col:
            selected_cat = st.selectbox(
                "Filter by Category",
                options=["All Categories"] + categories,
                index=0,
                key="wiki_glossary_category_filter",
            )
        filtered = (
            glossary_items
            if selected_cat == "All Categories"
            else [g for g in glossary_items if g.category == selected_cat]
        )
        _render_glossary_rows(filtered)
    else:
        topic = topic_map[active_section]
        st.markdown(
            '<div class="wiki-topic-header">'
            f'<div class="wiki-topic-title">{html.escape(topic.icon)} {html.escape(topic.title)}</div>'
            f'<div class="wiki-topic-subtitle">{html.escape(topic.subtitle)}</div>'
            "</div>",
            unsafe_allow_html=True,
        )
        for entry in topic.entries:
            _render_entry_card(entry, key_prefix=topic.key)

st.markdown("---")
st.caption(
    "Live-Synced Reference · Thresholds, TTL windows, scoring weights, and guardrail tiers are imported directly "
    "from the active Tactical Portfolio Engine Python modules so this guide never drifts from live calculations."
)
