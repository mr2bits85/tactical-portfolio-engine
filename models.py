from sqlalchemy import Integer, String, Float, DateTime, Date, Boolean, Text, JSON, UniqueConstraint, func
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship
from typing import Optional
import datetime

class Base(DeclarativeBase):
    pass

class Users(Base):
    __tablename__ = 'users'

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    email: Mapped[str] = mapped_column(String(255), unique=True, nullable=False)
    role: Mapped[str] = mapped_column(String(50), nullable=False, default='user')  # admin or user
    created_at: Mapped[datetime.datetime] = mapped_column(DateTime, server_default=func.now())

class UserTickerSettings(Base):
    __tablename__ = 'user_ticker_settings'
    __table_args__ = (
        UniqueConstraint(
            'user_id',
            'symbol',
            name='uq_user_ticker_settings_user_symbol',
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(Integer, nullable=False)  # Foreign key to users.id
    symbol: Mapped[str] = mapped_column(String(20), nullable=False)
    category: Mapped[str] = mapped_column(String(50), nullable=False)  # Core, Momentum, etc.
    custom_stop_loss: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    conviction_score: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)  # 1-5 user conviction
    conviction_updated_at: Mapped[Optional[datetime.datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    thesis_status: Mapped[Optional[str]] = mapped_column(String(30), nullable=True)  # INTACT, EXIT_PLAN, or None
    thesis_guardrail_price: Mapped[Optional[float]] = mapped_column(Float, nullable=True)  # Re-trigger floor (< live_price)
    thesis_decided_at: Mapped[Optional[datetime.datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    notes: Mapped[Optional[str]] = mapped_column(Text, nullable=True)

class BrokerageAccounts(Base):
    __tablename__ = 'brokerage_accounts'
    __table_args__ = (
        UniqueConstraint(
            'user_id',
            'broker_name',
            'account_number',
            name='uq_brokerage_account_user_broker_num',
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(Integer, nullable=False)  # Foreign key to users.id
    broker_name: Mapped[str] = mapped_column(String(50), nullable=False)  # e.g., Fidelity, E-Trade
    account_number: Mapped[str] = mapped_column(String(255), nullable=False)  # Matches Fidelity's string identifier
    tax_treatment: Mapped[Optional[str]] = mapped_column(String(30), nullable=True)  # ROTH, TAX_DEFERRED, TAXABLE

class PortfolioSnapshots(Base):
    __tablename__ = 'portfolio_snapshots'

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    account_id: Mapped[int] = mapped_column(Integer, nullable=False)  # Foreign key to brokerage_accounts.id
    symbol: Mapped[str] = mapped_column(String(30), nullable=False)
    asset_type: Mapped[str] = mapped_column(String(20), nullable=False, default='EQUITY', server_default='EQUITY')
    description: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    total_quantity: Mapped[float] = mapped_column(Float, nullable=False)
    last_price: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    avg_cost: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    basis: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    value: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    earnings_date: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    div_ex_date: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    capture_date: Mapped[datetime.date] = mapped_column(Date, nullable=False)
    snapshot_at: Mapped[Optional[datetime.datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    is_approved: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)

class UserTargetWatchlists(Base):
    __tablename__ = 'user_target_watchlists'

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(Integer, nullable=False)  # Foreign key to users.id
    symbol: Mapped[str] = mapped_column(String(20), nullable=False)
    custom_buy_target: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    custom_breakout_target: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    is_monitored: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_at: Mapped[datetime.datetime] = mapped_column(DateTime, server_default=func.now())

class RecommendationActions(Base):
    __tablename__ = 'recommendation_actions'

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(Integer, nullable=False)  # Foreign key to users.id
    account_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)  # Optional FK to brokerage_accounts.id
    symbol: Mapped[str] = mapped_column(String(20), nullable=False)
    bucket: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)  # Core, Momentum
    action_type: Mapped[str] = mapped_column(String(50), nullable=False)  # REVIEWED, ORDER_PLACED, etc.
    rule_name: Mapped[Optional[str]] = mapped_column(String(120), nullable=True)
    recommended_price: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    custom_action_details: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    acknowledged_at: Mapped[Optional[datetime.datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    expires_at: Mapped[Optional[datetime.datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default='true')
    timestamp: Mapped[datetime.datetime] = mapped_column(DateTime, server_default=func.now())
    notes: Mapped[Optional[str]] = mapped_column(Text, nullable=True)

class TickerMetadata(Base):
    __tablename__ = 'ticker_metadata'

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    symbol: Mapped[str] = mapped_column(String(20), unique=True, nullable=False)
    name: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    sector: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)

class TickerPricesLive(Base):
    __tablename__ = 'ticker_prices_live'

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    symbol: Mapped[str] = mapped_column(String(20), unique=True, nullable=False)
    price: Mapped[float] = mapped_column(Float, nullable=False)
    previous_close: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    fetched_at: Mapped[datetime.datetime] = mapped_column(DateTime(timezone=True), nullable=False)

class TickerIndicators(Base):
    __tablename__ = 'ticker_indicators'

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    symbol: Mapped[str] = mapped_column(String(20), nullable=False)
    rsi: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    macd: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    sma_50: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    sma_100: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    atr: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    updated_at: Mapped[datetime.datetime] = mapped_column(DateTime, server_default=func.now(), onupdate=func.now())

class OptionInstruments(Base):
    __tablename__ = 'option_instruments'

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    occ_symbol: Mapped[str] = mapped_column(String(30), unique=True, nullable=False)
    underlying_symbol: Mapped[Optional[str]] = mapped_column(String(20), nullable=True, index=True)
    streamer_symbol: Mapped[Optional[str]] = mapped_column(String(40), nullable=True, index=True)
    shares_per_contract: Mapped[int] = mapped_column(Integer, nullable=False, default=100)
    cash_deliverable: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    is_adjusted: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default='false')
    deliverables_json: Mapped[Optional[list]] = mapped_column(JSON, nullable=True)
    strike: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    expiration: Mapped[Optional[datetime.date]] = mapped_column(Date, nullable=True)
    option_type: Mapped[Optional[str]] = mapped_column(String(10), nullable=True)
    metadata_fetched_at: Mapped[Optional[datetime.datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    # Live REST Quote Snapshot
    bid: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    ask: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    mid: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    mark: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    close_price: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    last_price: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    prev_close: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    volume: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    open_interest: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    quote_updated_at: Mapped[Optional[datetime.datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    quote_fetched_at: Mapped[Optional[datetime.datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    # Last-Known-Good Fallback Protection (never overwritten by zero/empty API payloads)
    last_good_mark: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    last_good_source: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    last_good_at: Mapped[Optional[datetime.datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    # Live DXLink Greeks Snapshot
    delta: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    gamma: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    theta: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    vega: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    rho: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    implied_volatility: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    greeks_fetched_at: Mapped[Optional[datetime.datetime]] = mapped_column(DateTime(timezone=True), nullable=True)


class UnderlyingOptionMetrics(Base):
    __tablename__ = 'underlying_option_metrics'

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    symbol: Mapped[str] = mapped_column(String(20), unique=True, nullable=False, index=True)
    iv_rank: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    iv_percentile: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    iv_index: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    iv_5d_change: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    liquidity_rating: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    liquidity_value: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    beta: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    earnings_date: Mapped[Optional[datetime.date]] = mapped_column(Date, nullable=True)
    fetched_at: Mapped[datetime.datetime] = mapped_column(DateTime(timezone=True), nullable=False)

class TickerQuantRatings(Base):
    __tablename__ = 'ticker_quant_ratings'
    __table_args__ = (
        UniqueConstraint('symbol', name='uq_ticker_quant_ratings_symbol'),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    symbol: Mapped[str] = mapped_column(String(20), nullable=False)
    asset_class: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)  # 'STOCK', 'ETF', or None
    name: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    quant_rating: Mapped[float] = mapped_column(Float, nullable=False)
    sa_analyst_rating: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    wall_street_rating: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    quant_ranking: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    uploaded_at: Mapped[datetime.datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    market_cap: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    sector_industry: Mapped[Optional[str]] = mapped_column(String(120), nullable=True)
    sa_target_price: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    risk_tier: Mapped[Optional[int]] = mapped_column(Integer, nullable=True, index=True)
    risk_flags: Mapped[Optional[list]] = mapped_column(JSON, nullable=True)
    metrics: Mapped[Optional[dict]] = mapped_column(JSON, nullable=True)
    updated_at: Mapped[datetime.datetime] = mapped_column(DateTime, server_default=func.now(), onupdate=func.now())

class MarketRegime(Base):
    __tablename__ = 'market_regime'

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    anchor_symbol: Mapped[str] = mapped_column(String(10), nullable=False)
    indicator_name: Mapped[str] = mapped_column(String(50), nullable=False)
    indicator_value: Mapped[float] = mapped_column(Float, nullable=False)
    calculated_at: Mapped[datetime.datetime] = mapped_column(DateTime, server_default=func.now())

class TickerMappings(Base):
    __tablename__ = 'ticker_mappings'

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    broker_name: Mapped[str] = mapped_column(String(50), nullable=False)
    raw_symbol: Mapped[str] = mapped_column(String(20), nullable=False)
    provider_symbol: Mapped[str] = mapped_column(String(20), nullable=False)

class AdjustedOptionDefinitions(Base):
    __tablename__ = 'adjusted_option_definitions'

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    occ_symbol: Mapped[str] = mapped_column(String(30), nullable=False)
    shares_per_contract: Mapped[int] = mapped_column(Integer, nullable=False)
    cash_deliverable: Mapped[Optional[float]] = mapped_column(Float, nullable=True)


class UserGameplanItems(Base):
    __tablename__ = 'user_gameplan_items'

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    text: Mapped[str] = mapped_column(Text, nullable=False)
    symbol: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    sort_order: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default='0')
    is_completed: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default='false')
    completed_at: Mapped[Optional[datetime.datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime.datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class TickerFundamentalsCache(Base):
    __tablename__ = 'ticker_fundamentals_cache'

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    symbol: Mapped[str] = mapped_column(String(20), unique=True, nullable=False, index=True)
    fetched_at: Mapped[datetime.datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    target_mean_price: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    target_median_price: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    target_high_price: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    target_low_price: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    analyst_count: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    recommendation_key: Mapped[Optional[str]] = mapped_column(String(30), nullable=True)
    recommendation_mean: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    sector: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    industry: Mapped[Optional[str]] = mapped_column(String(120), nullable=True)
    quote_type: Mapped[Optional[str]] = mapped_column(String(40), nullable=True)
    latest_analyst_action_date: Mapped[Optional[datetime.date]] = mapped_column(Date, nullable=True)
    fundamentals: Mapped[Optional[dict]] = mapped_column(JSON, nullable=True)


class SecurityFlagOverrides(Base):
    __tablename__ = 'security_flag_overrides'

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    symbol: Mapped[str] = mapped_column(String(20), unique=True, nullable=False, index=True)
    override_tier: Mapped[int] = mapped_column(Integer, nullable=False)  # 0=Force Safe/Exempt, 1/2/3=Force Tier
    flag_code: Mapped[Optional[str]] = mapped_column(String(40), nullable=True)
    note: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    updated_at: Mapped[datetime.datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class MarketBreadthSnapshots(Base):
    __tablename__ = 'market_breadth_snapshots'

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    scanned_at: Mapped[datetime.datetime] = mapped_column(DateTime(timezone=True), nullable=False, index=True)
    latest_bar_date: Mapped[datetime.date] = mapped_column(Date, nullable=False)
    constituents_scanned: Mapped[int] = mapped_column(Integer, nullable=False)
    constituents_requested: Mapped[int] = mapped_column(Integer, nullable=False)
    cramer_proxy_pct: Mapped[float] = mapped_column(Float, nullable=False)
    oscillator_state: Mapped[str] = mapped_column(String(20), nullable=False)  # OVERSOLD, NEUTRAL, OVERBOUGHT
    mcclellan_osc: Mapped[float] = mapped_column(Float, nullable=False)
    rana: Mapped[float] = mapped_column(Float, nullable=False)
    advances: Mapped[int] = mapped_column(Integer, nullable=False)
    declines: Mapped[int] = mapped_column(Integer, nullable=False)
    pct_above_50sma: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    pct_above_200sma: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    spy_rvol: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    spy_rvol_is_intraday: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default='false')
    spy_rvol_cutoff_label: Mapped[Optional[str]] = mapped_column(String(40), nullable=True)
    spy_close_range_pos: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    spy_ret_1d_pct: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    iwm_ret_1d_pct: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    vix_level: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    osc_10d_min: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    recovery_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default='false')
    recovery_score: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default='0')
    recovery_verdict: Mapped[Optional[str]] = mapped_column(String(120), nullable=True)
    recovery_activation_reasons: Mapped[Optional[list]] = mapped_column(JSON, nullable=True)
    recovery_checks: Mapped[Optional[list]] = mapped_column(JSON, nullable=True)


class MarketBreadthDaily(Base):
    __tablename__ = 'market_breadth_daily'

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    bar_date: Mapped[datetime.date] = mapped_column(Date, unique=True, nullable=False, index=True)
    cramer_proxy_pct: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    mcclellan_osc: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    rana: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    advances: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    declines: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    pct_above_50sma: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    pct_above_200sma: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    updated_at: Mapped[datetime.datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())