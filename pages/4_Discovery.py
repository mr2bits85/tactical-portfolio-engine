"""
Tactical Portfolio Engine - Discovery & Opportunity Screener (Bundle B)
Instant Postgres-backed screener over fresh (< 7 days) Seeking Alpha Stocks & ETFs with:
- 3-Tier Tax-Trap & Security Warning Guardrail toggles (Tier 1 & Tier 2 hidden by default;
  Tier 3 including ⚡ Leveraged ETFs shown with clear inline warning badges).
- Factor Grades, Market Cap / AUM, Payout Ratio, and capped Seeking Alpha target upside.
- Optional rate-limited Top-15 Live Price & Analyst Count enrichment (zero burst risk).
"""
import datetime
import html
import os
import sys
from typing import Any, Dict, List, Optional

import pandas as pd
import streamlit as st
from sqlalchemy import select

sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from auth import get_current_user, get_or_create_user_record
from database import SessionLocal
from fundamentals_service import (
    MAX_UNCACHED_BATCH,
    FundamentalsService,
    resolve_target_price,
)
from market_data_service import MarketDataService, ensure_utc
from models import TickerQuantRatings
from portfolio_strategy_service import PortfolioStrategyService
from quant_ratings_service import (
    ASSET_CLASS_ETF,
    ASSET_CLASS_STOCK,
    QUANT_RATING_MAX_AGE_DAYS,
    QuantRatingsService,
)
from security_guardrails import (
    FLAG_BDC,
    FLAG_CCORP_MLP_ETF,
    FLAG_COMMODITY_K1_ETF,
    FLAG_FOREIGN_ADR,
    FLAG_FOREIGN_OTC_FEE,
    FLAG_FOREIGN_UCITS_PFIC,
    FLAG_LEVERAGED_ETF,
    FLAG_METADATA,
    FLAG_MICRO_CAP_PENNY,
    FLAG_MLP_K1,
    FLAG_OPTION_INCOME_ROC,
    FLAG_REIT,
    FLAG_ROYALTY_TRUST,
    SecurityGuardrailService,
    classify_security,
)
from ui_components import (
    escape_md_dollars,
    format_et_timestamp,
    render_sidebar,
    render_wiki_link_button,
)

st.set_page_config(
    page_title="Tactical Portfolio Engine - Discovery",
    page_icon="🔍",
    layout="wide",
)


def load_css():
    css_path = os.path.join(os.path.dirname(os.path.dirname(__file__)), "assets", "style.css")
    if os.path.exists(css_path):
        with open(css_path) as f:
            st.markdown(f"<style>{f.read()}</style>", unsafe_allow_html=True)


def _fmt_cap(val: Optional[float]) -> str:
    if val is None or val <= 0:
        return "—"
    if val >= 1e12:
        return f"${val / 1e12:.2f}T"
    if val >= 1e9:
        return f"${val / 1e9:.2f}B"
    if val >= 1e6:
        return f"${val / 1e6:.1f}M"
    return f"${val:,.0f}"


def _fmt_grade_summary(metrics: Optional[Dict[str, Any]], asset_class: Optional[str]) -> str:
    if not metrics or not isinstance(metrics, dict):
        return "—"
    if asset_class == ASSET_CLASS_ETF:
        eg = metrics.get("etf_grades") or {}
        parts = [
            f"Mom:{eg['etf_momentum']}" if eg.get("etf_momentum") else "",
            f"Exp:{eg['etf_expenses']}" if eg.get("etf_expenses") else "",
            f"Liq:{eg['etf_liquidity']}" if eg.get("etf_liquidity") else "",
            f"Risk:{eg['etf_risk']}" if eg.get("etf_risk") else "",
        ]
    else:
        fg = metrics.get("factor_grades") or {}
        parts = [
            f"V:{fg['valuation']}" if fg.get("valuation") else "",
            f"G:{fg['growth']}" if fg.get("growth") else "",
            f"P:{fg['profitability']}" if fg.get("profitability") else "",
            f"M:{fg['momentum']}" if fg.get("momentum") else "",
            f"E:{fg['eps_revisions']}" if fg.get("eps_revisions") else "",
        ]
    clean = [p for p in parts if p]
    return " · ".join(clean) if clean else "—"


load_css()
current_user = get_current_user()
render_sidebar(current_user)

hdr_col, guide_col = st.columns([4.6, 0.85])
with hdr_col:
    st.title("🔍 Discovery & Opportunity Screener")
    st.caption(
        f"Screen fresh (< {QUANT_RATING_MAX_AGE_DAYS}d) Seeking Alpha Stocks & ETFs with "
        "3-Tier Tax-Trap & Security Guardrails, automatic batched Recent Prices (live intraday or last market close), "
        "and optional capped Top-15 Wall Street Analyst enrichment."
    )
with guide_col:
    st.write("")
    render_wiki_link_button("guardrails", key="discovery_wiki_btn")

session = SessionLocal()
try:
    disc_flash = st.session_state.pop("discovery_flash", None)
    if disc_flash:
        st.success(escape_md_dollars(disc_flash))

    current_user_id = None
    if current_user and isinstance(current_user, dict) and current_user.get("email"):
        current_user_id = current_user.get("id")
        if current_user_id is None:
            current_user_id = get_or_create_user_record(session, current_user["email"]).id

    quant_svc = QuantRatingsService(session)
    q_status = quant_svc.get_ratings_status()

    if q_status.fresh_count == 0:
        st.warning(
            f"⚠️ No fresh Seeking Alpha Quant Ratings (< {QUANT_RATING_MAX_AGE_DAYS} days old) found in the database. "
            "Upload your Seeking Alpha Stocks and/or ETFs `.xlsx` exports on the **Uploads** page to unlock Discovery."
        )
        st.page_link("pages/2_Uploads.py", label="Go to Uploads →", icon="📤")
        st.stop()

    latest_ts = format_et_timestamp(q_status.latest_uploaded_at) if q_status.latest_uploaded_at else "—"
    st.info(
        f"Fresh Screener Universe: **{q_status.stock_fresh:,} Stocks** · **{q_status.etf_fresh:,} ETFs** "
        f"(Latest Upload: **{latest_ts}**)"
    )

    # ==========================================================
    # Filter & Guardrail Controls
    # ==========================================================
    f1, f2, f3, f4 = st.columns([1.2, 1.4, 1.3, 1.6])
    with f1:
        asset_filter = st.selectbox(
            "Asset Class",
            options=["Stocks", "ETFs", "All"],
            index=0,
            key="disc_asset_class",
        )
    with f2:
        min_quant = st.slider(
            "Min Quant Rating",
            min_value=1.0,
            max_value=5.0,
            value=3.5,
            step=0.1,
            key="disc_min_quant",
        )
    with f3:
        cap_options = {
            "Any Size": 0.0,
            "≥ $50M (ETF Min)": 50e6,
            "≥ $500M": 500e6,
            "≥ $1B": 1e9,
            "≥ $10B (Large Cap)": 10e9,
        }
        cap_choice = st.selectbox(
            "Min Market Cap / AUM",
            options=list(cap_options.keys()),
            index=2 if asset_filter == "Stocks" else 0,
            key="disc_min_cap",
        )
        min_cap_usd = cap_options[cap_choice]
    with f4:
        search_query = st.text_input(
            "Search Symbol, Name, or Industry",
            placeholder="e.g., Semiconductors, NVDA, Biotech...",
            key="disc_search_q",
        )

    with st.expander("🛡️ Security & Tax-Trap Guardrail Filters", expanded=True):
        g_hdr_c1, g_hdr_c2 = st.columns([6.0, 0.55])
        with g_hdr_c1:
            st.caption("Filter out tax headaches, high-fee/illiquid structures, or specific badged categories.")
        with g_hdr_c2:
            with st.popover("ℹ️", help="View short investor explanations of every Tier 1, Tier 2, and Tier 3 asset type"):
                st.markdown("#### 🛡️ Guardrail Tier Explainer")
                st.caption("Why these asset types are flagged or filtered out by default:")

                st.markdown("**🚨 Tier 1 — Severe Tax Traps (Hidden by default)**")
                for code in (FLAG_MLP_K1, FLAG_COMMODITY_K1_ETF, FLAG_FOREIGN_UCITS_PFIC):
                    m = FLAG_METADATA[code]
                    st.markdown(f"- **{m['badge']}** — {m['detail']}")

                st.markdown("**⚠️ Tier 2 — Structural / Fee / Liquidity Caution (Hidden by default)**")
                for code in (FLAG_OPTION_INCOME_ROC, FLAG_FOREIGN_OTC_FEE, FLAG_MICRO_CAP_PENNY):
                    m = FLAG_METADATA[code]
                    st.markdown(f"- **{m['badge']}** — {m['detail']}")

                st.markdown("**ℹ️ Tier 3 — Badged Categories (Shown with clear warnings)**")
                for code in (
                    FLAG_LEVERAGED_ETF,
                    FLAG_REIT,
                    FLAG_BDC,
                    FLAG_ROYALTY_TRUST,
                    FLAG_FOREIGN_ADR,
                    FLAG_CCORP_MLP_ETF,
                ):
                    m = FLAG_METADATA[code]
                    st.markdown(f"- **{m['badge']}** — {m['detail']}")

        g1, g2, g3, g4 = st.columns([1.6, 1.7, 1.5, 1.8])
        with g1:
            hide_tier1 = st.checkbox(
                "Hide Tier 1 Tax Traps (MLPs, K-1 Commodity LPs, UCITS PFICs)",
                value=True,
                key="disc_hide_t1",
            )
        with g2:
            hide_tier2 = st.checkbox(
                "Hide Tier 2 Caution (Option-Income ROC, Foreign OTC $50 Fee, Micro-Caps)",
                value=True,
                key="disc_hide_t2",
            )
        with g3:
            show_tier3 = st.checkbox(
                "Include Tier 3 Badged (⚡ Leveraged ETFs, REITs, BDCs, ADRs)",
                value=True,
                key="disc_show_t3",
            )
        with g4:
            tier3_codes = [
                FLAG_LEVERAGED_ETF,
                FLAG_REIT,
                FLAG_BDC,
                FLAG_ROYALTY_TRUST,
                FLAG_FOREIGN_ADR,
                FLAG_CCORP_MLP_ETF,
            ]
            excluded_t3_codes = st.multiselect(
                "Exclude Specific Tier 3 Types (optional)",
                options=tier3_codes,
                default=[],
                format_func=lambda c: str(FLAG_METADATA[c]["badge"]),
                disabled=not show_tier3,
                key="disc_excl_t3",
            )

    s1, s2 = st.columns([2.0, 1.2])
    with s1:
        sort_by = st.selectbox(
            "Sort Results By",
            options=[
                "Quant Rating (High → Low)",
                "Quant Ranking (Best First)",
                "Market Cap / AUM (Largest)",
                "Wall Street Rating (High → Low)",
            ],
            index=0,
            key="disc_sort_by",
            help=(
                "Quant Rating is Seeking Alpha's 1.00–5.00 score (many top stocks tie at 4.99). "
                "Quant Ranking is Seeking Alpha's exact #1, #2, #3... overall rank that breaks those ties."
            ),
        )
    with s2:
        max_rows = st.selectbox(
            "Rows to Display",
            options=[25, 50, 100, 200],
            index=1,
            key="disc_max_rows",
        )

    # ==========================================================
    # Query Fresh Seeking Alpha Rows (0 yfinance Calls!)
    # ==========================================================
    now_utc = datetime.datetime.now(datetime.timezone.utc)
    cutoff_utc = now_utc - datetime.timedelta(days=QUANT_RATING_MAX_AGE_DAYS)
    override_map = SecurityGuardrailService(session).get_override_map()

    stmt = select(TickerQuantRatings).where(
        TickerQuantRatings.uploaded_at >= cutoff_utc,
        TickerQuantRatings.quant_rating >= min_quant,
    )
    if asset_filter == "Stocks":
        stmt = stmt.where(TickerQuantRatings.asset_class == ASSET_CLASS_STOCK)
    elif asset_filter == "ETFs":
        stmt = stmt.where(TickerQuantRatings.asset_class == ASSET_CLASS_ETF)

    raw_rows = session.execute(stmt).scalars().all()
    q_lower = (search_query or "").strip().lower()

    filtered_items: List[Dict[str, Any]] = []
    hidden_counts = {1: 0, 2: 0, 3: 0}

    for row in raw_rows:
        sym = (row.symbol or "").strip().upper()
        if not sym:
            continue
        if min_cap_usd > 0 and (row.market_cap is None or row.market_cap < min_cap_usd):
            continue
        if q_lower:
            haystack = f"{sym} {row.name or ''} {row.sector_industry or ''}".lower()
            if q_lower not in haystack:
                continue

        # Apply live admin overrides cleanly over stored flags
        ov = override_map.get(sym)
        if ov is not None:
            g_res = classify_security(
                symbol=sym,
                name=row.name,
                asset_class=row.asset_class,
                sector_industry=row.sector_industry,
                market_cap=row.market_cap,
                override=ov,
            )
        else:
            g_res = classify_security(
                symbol=sym,
                name=row.name,
                asset_class=row.asset_class,
                sector_industry=row.sector_industry,
                market_cap=row.market_cap,
            )

        if g_res.risk_tier == 1 and hide_tier1:
            hidden_counts[1] += 1
            continue
        if g_res.risk_tier == 2 and hide_tier2:
            hidden_counts[2] += 1
            continue
        if g_res.risk_tier == 3:
            if not show_tier3 or any(f in excluded_t3_codes for f in g_res.flags):
                hidden_counts[3] += 1
                continue

        metrics = row.metrics if isinstance(row.metrics, dict) else {}
        div_info = metrics.get("dividends") if isinstance(metrics.get("dividends"), dict) else {}
        payout_pct = div_info.get("payout_ratio_pct")
        div_rate_fwd = div_info.get("rate_fwd") or div_info.get("rate_ttm")

        filtered_items.append(
            {
                "row": row,
                "symbol": sym,
                "guardrail": g_res,
                "metrics": metrics,
                "payout_pct": payout_pct,
                "div_rate_fwd": div_rate_fwd,
            }
        )

    # Sort cleanly
    if sort_by == "Quant Ranking (Best First)":
        filtered_items.sort(
            key=lambda x: (
                x["row"].quant_ranking if x["row"].quant_ranking is not None else 999999,
                -(x["row"].quant_rating or 0.0),
                x["symbol"],
            )
        )
    elif sort_by == "Market Cap / AUM (Largest)":
        filtered_items.sort(
            key=lambda x: (
                -(x["row"].market_cap or 0.0),
                -(x["row"].quant_rating or 0.0),
                x["symbol"],
            )
        )
    elif sort_by == "Wall Street Rating (High → Low)":
        filtered_items.sort(
            key=lambda x: (
                -(x["row"].wall_street_rating or 0.0),
                -(x["row"].quant_rating or 0.0),
                x["symbol"],
            )
        )
    else:
        filtered_items.sort(
            key=lambda x: (
                -(x["row"].quant_rating or 0.0),
                x["row"].quant_ranking if x["row"].quant_ranking is not None else 999999,
                x["symbol"],
            )
        )

    visible_items = filtered_items[:max_rows]
    st.caption(
        f"Showing **{len(visible_items):,}** of **{len(filtered_items):,}** matching securities "
        f"(Filtered out by guardrails: **{hidden_counts[1]}** Tier-1 Tax Traps, "
        f"**{hidden_counts[2]}** Tier-2 Caution, **{hidden_counts[3]}** Tier-3)."
    )

    if not hide_tier1 and any(it["guardrail"].risk_tier == 1 for it in visible_items):
        st.error(
            "🚨 **Tier 1 Tax Traps are currently visible!** Securities badged with **🚨 MLP (Schedule K-1)**, "
            "**🚨 Commodity LP (K-1)**, or **🚨 Foreign UCITS (PFIC)** carry severe tax reporting headaches."
        )

    if not visible_items:
        st.info("No securities matched your current filters. Try lowering Min Quant Rating or adjusting Market Cap.")
    else:
        # Optional Rate-Limited Top-15 Wall Street Analyst Enrichment + Stock Detail Jump
        act_c1, act_c2, act_c3 = st.columns([2.3, 1.4, 1.1])
        with act_c1:
            enrich_top_btn = st.button(
                f"✨ Enrich Top {min(MAX_UNCACHED_BATCH, len(visible_items))} with Analyst Count & Yahoo Targets",
                key="disc_enrich_top15",
                help=(
                    f"Pulls 48h cached Wall Street consensus targets & analyst counts from Yahoo Finance "
                    f"(strictly capped at {MAX_UNCACHED_BATCH} uncached tickers with polite pacing)."
                ),
            )
        with act_c2:
            pick_sym = st.selectbox(
                "Inspect Symbol",
                options=[it["symbol"] for it in visible_items],
                label_visibility="collapsed",
                key="disc_inspect_pick",
            )
        with act_c3:
            if st.button("🔎 Stock Detail", type="primary", use_container_width=True, key="disc_open_detail"):
                st.session_state["selected_detail_symbol"] = pick_sym
                st.query_params["symbol"] = pick_sym
                st.switch_page("pages/6_Stock_Detail.py")

        visible_syms = [it["symbol"] for it in visible_items]
        top_syms = visible_syms[:MAX_UNCACHED_BATCH]

        market_svc = MarketDataService(session)
        fund_svc = FundamentalsService(session)

        # Always populate Recent Price (live intraday during market hours, last market close when closed)
        # via the shared 15-min Postgres snapshot cache + 1 single batched yf.download call for any uncached rows.
        with st.spinner(f"Loading recent prices for {len(visible_syms)} displayed security(ies)..."):
            recent_quotes = market_svc.get_quotes(
                visible_syms,
                auto_fetch_missing=True,
            )

        if enrich_top_btn:
            with st.spinner(f"Enriching top {len(top_syms)} finalists with Wall Street analyst counts & targets..."):
                enriched_funds = fund_svc.get_fundamentals_batch(
                    visible_syms,
                    auto_fetch_missing=False,
                )
                top_funds = fund_svc.get_fundamentals_batch(
                    top_syms,
                    auto_fetch_missing=True,
                    max_uncached=MAX_UNCACHED_BATCH,
                )
                enriched_funds.update(top_funds)
        else:
            # Always read already-cached fundamentals from Postgres (0 extra API calls!)
            enriched_funds = fund_svc.get_fundamentals_batch(
                visible_syms,
                auto_fetch_missing=False,
            )

        table_rows = []
        for it in visible_items:
            row = it["row"]
            sym = it["symbol"]
            g_res = it["guardrail"]
            q = recent_quotes.get(sym)
            f_snap = enriched_funds.get(sym)
            recent_p = q.price if (q is not None and q.is_available) else None

            # Prefer cached Yahoo consensus target (reliable analyst count), else SA derived target
            yf_tgt = (
                float(f_snap.target_mean_price)
                if (f_snap is not None and f_snap.is_available and f_snap.target_mean_price and f_snap.target_mean_price > 0)
                else None
            )
            tgt_val = yf_tgt if yf_tgt is not None else row.sa_target_price

            upside_val: Optional[float] = None
            if recent_p is not None and recent_p > 0 and tgt_val is not None and tgt_val > 0:
                upside_val = round(((float(tgt_val) - recent_p) / recent_p) * 100.0, 1)

            analyst_val: Optional[int] = (
                int(f_snap.analyst_count)
                if (f_snap and f_snap.is_available and f_snap.analyst_count is not None)
                else None
            )

            table_rows.append(
                {
                    "Symbol": sym,
                    "Warnings / Badges": " | ".join(g_res.badges) if g_res.is_flagged else "✅ Clean",
                    "Name": (row.name or "—")[:38],
                    "Quant": round(row.quant_rating, 2) if row.quant_rating is not None else None,
                    "Rank": row.quant_ranking,
                    "Factor Grades": _fmt_grade_summary(it["metrics"], row.asset_class),
                    "Size (Cap/AUM)": _fmt_cap(row.market_cap),
                    "Industry / Sub-Class": (row.sector_industry or "—")[:30],
                    "Recent Price": round(float(recent_p), 2) if recent_p is not None else None,
                    "Target": round(float(tgt_val), 2) if tgt_val is not None else None,
                    "Target % Upside": upside_val,
                    "Analysts": analyst_val,
                    "Payout %": round(float(it["payout_pct"]), 0) if it["payout_pct"] is not None else None,
                }
            )

        st.dataframe(
            pd.DataFrame(table_rows),
            use_container_width=True,
            hide_index=True,
            column_config={
                "Quant": st.column_config.NumberColumn("Quant", format="%.2f"),
                "Recent Price": st.column_config.NumberColumn("Recent Price", format="$%.2f"),
                "Target": st.column_config.NumberColumn("Target", format="$%.2f"),
                "Target % Upside": st.column_config.NumberColumn("Target % Upside", format="%.1f%%"),
                "Analysts": st.column_config.NumberColumn("Analysts", format="%d"),
                "Payout %": st.column_config.NumberColumn("Payout %", format="%.0f%%"),
            },
        )

        # Quick Watchlist Adder from Screener Results
        if current_user_id is not None and visible_syms:
            st.markdown("")
            strat_svc = PortfolioStrategyService(session)
            existing_wl = set(strat_svc.get_user_watchlist_map(current_user_id).keys())
            wl_c1, wl_c2, wl_c3 = st.columns([3.2, 1.4, 1.2])
            with wl_c1:
                wl_picks = st.multiselect(
                    "⭐ Add Screener Result(s) to Watchlist",
                    options=visible_syms,
                    format_func=lambda s: f"{s} ★ (already watched)" if s in existing_wl else s,
                    placeholder="Pick symbol(s) from the table above to add to your Deploy Capital Watchlist...",
                    key="disc_watchlist_multiselect",
                )
            with wl_c2:
                st.write("")
                st.write("")
                if st.button(
                    "⭐ Add to Watchlist",
                    type="primary",
                    disabled=not wl_picks,
                    use_container_width=True,
                    key="disc_add_wl_btn",
                ):
                    for sym_add in wl_picks:
                        strat_svc.add_to_watchlist(current_user_id, sym_add)
                    st.session_state["discovery_flash"] = (
                        f"⭐ Added **{', '.join(wl_picks)}** to your Watchlist — open **💰 Deploy Capital** to see their Buy-Zone ranking."
                    )
                    st.rerun()
            with wl_c3:
                st.write("")
                st.write("")
                st.page_link("pages/7_Deploy_Capital.py", label="💰 Deploy Capital", use_container_width=True)

except Exception as exc:
    st.error(f"An error occurred loading Discovery: {exc}")
finally:
    session.close()

st.markdown("---")
st.caption("Tactical Portfolio Engine v1.0.0")
