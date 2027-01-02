"""Typed presentation boundary. No Qt, SDK, persistence or risk implementation."""

from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from enum import Enum
from typing import Protocol, runtime_checkable

from quantlab.trading.domain.models import Environment, HoldingKind, Market, QuantityUnit, Side
from quantlab.trading.domain.live_bars import DataGap, LiveBar
from quantlab.trading.domain.freshness import LiveMarketSettings
from quantlab.trading.domain.validation import DomainError, identity, integer
from quantlab.trading.domain.strategy import StrategyParameters
from quantlab.trading.domain.strategy import StrategyDefaults as StrategyDefaults, strategy_defaults as strategy_defaults
from quantlab.trading.domain.risk import AccountRiskLimits
from .auto_strategy_views import AutoStrategyView, CandidateSummaryView
from quantlab.trading.domain.signal_strategy import SizingRule as SizingRule, SizingKind as SizingKind
from .candidate_intake import AutoBuildRequest as AutoBuildRequest
from .preflight import PreflightView
from .ledger_correction_contracts import CorrectionForm, CorrectionView
from .preparation_contracts import PreparationConfirm, PreparationView
from .automatic_state import EvaluationStatus
from .broker_settings import BrokerReadiness, BrokerSettings
from .market_settings import MarketDataSettings
from .manual_contracts import (
    ManualBookForm,
    ManualInstrumentView as ManualInstrumentView,
    ManualMutationForm,
    ManualOrderForm,
    ManualPendingView as ManualPendingView,
    ManualPreviewView as ManualPreviewView,
    ManualPurpose as ManualPurpose,
    ManualScope as ManualScope,
    ManualTradingView,
)
from .sinopac_contracts import (
    PendingFeeView as PendingFeeView,
    SinopacAccountView as SinopacAccountView,
    SinopacConnectionSettings,
    SinopacConnectionView,
    SinopacReadiness as SinopacReadiness,
)


@dataclass(frozen=True)
class MarketHealthView:
    instrument_id: str = ''
    freshness: str = 'UNKNOWN'
    history_error: str = ''
    incomplete: bool = False


@dataclass(frozen=True)
class MarketWatchView:
    instrument_id: str = ''
    price: Decimal | None = None
    reference_price: Decimal | None = None
    change: Decimal | None = None
    change_percent: Decimal | None = None
    source_at: datetime | None = None
    received_at: datetime | None = None
    trade_date: date | None = None
    session: str = ''
    source: str = ''
    bars: tuple[LiveBar, ...] = ()
    gaps: tuple[DataGap, ...] = ()
    health: MarketHealthView = MarketHealthView()
    bid: Decimal | None = None
    ask: Decimal | None = None
    open: Decimal | None = None
    high: Decimal | None = None
    low: Decimal | None = None
    total_volume: int | None = None
    receive_latency: str = ''
    price_tick: Decimal | None = None


@dataclass(frozen=True)
class OverviewMarketSummary:
    instruments: tuple[MarketHealthView, ...] = ()
    subscription_count: int = 0
    subscription_limit: int = LiveMarketSettings.subscription_limit
    market_revision: int = 0
    has_warning: bool = False


@dataclass(frozen=True)
class MarketSeriesQuery:
    instrument_id: str
    period: str = '1m'
    offset: int = 0
    limit: int = LiveMarketSettings.series_page_limit
    market_revision: int | None = None
    retry_history: bool = False

    def __post_init__(self) -> None:
        identity(self.instrument_id)
        if type(self.retry_history) is not bool:
            raise DomainError('validation_failed', 'history retry flag')
        if self.period not in ('1m', '3m', '5m', '15m', '30m', '60m', '1d', '1w'):
            raise DomainError('validation_failed', 'market series period')
        integer(self.offset, 'series offset')
        integer(self.limit, 'series limit', 1)
        if self.market_revision is not None:
            integer(self.market_revision, 'market revision')


@dataclass(frozen=True)
class MarketSeriesPage:
    instrument_id: str
    period: str
    bars: tuple[LiveBar, ...] = ()
    gaps: tuple[DataGap, ...] = ()
    offset: int = 0
    total: int = 0
    next_offset: int | None = None
    market_revision: int = 0


class UiAction(str, Enum):
    RESEARCH_MINUTES = 'research_minutes'
    BUILD_AUTO_STRATEGY = 'build_auto_strategy'
    PAUSE_AUTO_STRATEGY = 'pause_auto_strategy'
    RESUME_AUTO_STRATEGY = 'resume_auto_strategy'
    RETIRE_AUTO_STRATEGY = 'retire_auto_strategy'
    APPROVE_LIVE_INTENT = 'approve_live_intent'
    AUTO_RESUME = 'auto_resume'
    AUTO_RECONCILE = 'auto_reconcile'
    DECLARE_DAILY_NOT_SENT = 'declare_daily_not_sent'
    CHECK_PREFLIGHT = 'check_preflight'
    PREVIEW_PREFLIGHT = 'preview_preflight'
    PREPARE_AUTOMATIC = 'prepare_automatic'
    CONFIRM_AUTOMATIC = 'confirm_automatic'
    CLEAR_STATE_CONFLICT = 'clear_state_conflict'
    SURVEY_LEDGER_CORRECTION = 'survey_ledger_correction'
    CONFIRM_LEDGER_CORRECTION = 'confirm_ledger_correction'
    SAVE_ACCOUNT_RISK = 'save_account_risk'
    CREATE_TYPED_STRATEGY = 'create_typed_strategy'
    DISABLE_STRATEGY = 'disable_strategy'
    CLONE_STRATEGY = 'clone_strategy'
    REVISE_STRATEGY = 'revise_strategy'
    DELETE_STRATEGY = 'delete_strategy'
    ENABLE_MANUAL_BOOK = 'enable_manual_book'
    PREVIEW_MANUAL = 'preview_manual'
    SUBMIT_MANUAL = 'submit_manual'
    CANCEL_MANUAL = 'cancel_manual'
    AMEND_MANUAL = 'amend_manual'
    ADOPT_MANUAL_ORDER = 'adopt_manual_order'
    DECLARE_MANUAL_NOT_SENT = 'declare_manual_not_sent'
    TEST_SIM_ORDER = 'test_sim_order'
    CREATE_STRATEGY = 'create_strategy'
    VALIDATE = 'validate'
    RESEARCH = 'research'
    DEPLOY = 'deploy'
    STEP = 'step'
    RECONCILE = 'reconcile'
    STOP_NEW = 'stop_new'
    RESUME = 'resume'
    CANCEL_ENTRIES = 'cancel_entries'
    FLATTEN = 'flatten'
    TRANSFER = 'transfer'
    SAVE_SETTINGS = 'save_settings'
    SWITCH_CONTEXT = 'switch_context'
    SHUTDOWN_ENGINE = 'shutdown_engine'
    SAVE_BROKER_SETTINGS = 'save_broker_settings'
    CHECK_READINESS = 'check_readiness'
    CONNECT_READ_ONLY = 'connect_read_only'
    ADD_CONTEXT = 'add_context'
    SAVE_MARKET_DATA_SETTINGS = 'save_market_data_settings'
    CONNECT_MARKET_DATA = 'connect_market_data'
    DISCONNECT_MARKET_DATA = 'disconnect_market_data'
    SAVE_AND_CONNECT_SINOPAC = 'save_and_connect_sinopac'
    SELECT_SINOPAC_ACCOUNTS = 'select_sinopac_accounts'
    ACTIVATE_SINOPAC_CA = 'activate_sinopac_ca'
    DISCONNECT_SINOPAC = 'disconnect_sinopac'


@dataclass(frozen=True)
class StrategyForm:
    name: str
    market: Market
    holding_kind: HoldingKind
    min_days: int
    max_days: int
    direction: Side
    instrument_id: str
    account_ref: str
    environment: Environment
    allocation: Decimal
    risk_fraction: Decimal
    rule_kind: str = 'MA_CROSS'
    parent_strategy_id: str = ''
    new_entries_only: bool = True
    draft_json: str = ''
    expiry_action: str = 'EXIT'
    roll_contract_id: str = ''


@dataclass(frozen=True)
class SettingsForm:
    stock_allocation: Decimal
    futures_allocation: Decimal
    risk_fraction: Decimal
    daily_loss_fraction: Decimal = Decimal('0.10')
    night_enabled: bool = False


@dataclass(frozen=True)
class DailyNotSentForm:
    intent_key: str
    confirmed: bool = False


@dataclass(frozen=True)
class AutoStrategyCommand:
    """Version-bound owner intent; never an execution-enablement flag."""

    strategy_id: str
    version: int
    frozen_hash: str
    confirmed: bool = False

    def __post_init__(self) -> None:
        identity(self.strategy_id)
        identity(self.frozen_hash)
        integer(self.version, 'auto strategy version', 1)
        if type(self.confirmed) is not bool:
            raise DomainError('validation_failed', 'explicit confirmation required')


@dataclass(frozen=True)
class UiCommand:
    action: UiAction
    expected_version: int
    target_id: str = ''
    strategy: StrategyForm | None = None
    settings: SettingsForm | None = None
    environment: Environment | None = None
    account_ref: str = ''
    destination_strategy_id: str = ''
    broker_settings: BrokerSettings | None = None
    context_id: str = ''
    profile_ref: str = ''
    context_epoch: int | None = None
    watchlist: tuple[str, ...] | None = None
    market_data_settings: MarketDataSettings | None = None
    sinopac_settings: SinopacConnectionSettings | None = None
    sinopac_accounts: tuple[str, ...] | None = None
    connection_revision: int | None = None
    connection_generation: str = ''
    manual_book: ManualBookForm | None = None
    manual_order: ManualOrderForm | None = None
    manual_mutation: ManualMutationForm | None = None
    # Deny-only forwarding after an outer preflight refused the original request.
    # It never grants permission to execute the financial command body.
    manual_no_admission: bool = False
    strategy_parameters: StrategyParameters | None = None
    account_risk: AccountRiskLimits | None = None
    daily_not_sent: DailyNotSentForm | None = None
    auto_build: AutoBuildRequest | None = None
    auto_strategy: AutoStrategyCommand | None = None
    preparation: PreparationConfirm | None = None  # CONFIRM_AUTOMATIC and CLEAR_STATE_CONFLICT
    correction: CorrectionForm | None = None
    cancel_pending_fees: bool = False


@dataclass(frozen=True)
class UiReceipt:
    accepted: bool
    code: str
    message: str
    reference: str = ''
    preflight: PreflightView | None = None  # only PREVIEW_PREFLIGHT fills it: a read-only checklist, never recorded
    preparation: PreparationView | None = None  # only PREPARE_AUTOMATIC fills it
    correction: CorrectionView | None = None


@dataclass(frozen=True)
class StrategyView:
    strategy_id: str
    name: str
    version: int
    market: Market
    instrument_id: str
    holding_kind: HoldingKind
    policy_label: str
    state: str
    account_ref: str
    environment: Environment
    evidence: str
    allocation: Decimal = Decimal('0')
    risk_fraction: Decimal = Decimal('0.02')
    expiry_action: str = 'EXIT'
    roll_contract_id: str = ''
    today_order_count: int | None = None
    today_pnl: Decimal | None = None
    activity_state: str | None = None
    parameters: StrategyParameters | None = None
    recent_signal: str = ''
    margin_source: str = ''
    resolved_instrument_id: str = ''
    entry_block_code: str = ''
    research_summary: str = ''
    model_notice_code: str = ''
    expiry_conflict: tuple[date, date] | None = None  # the last trading day of the broker and of TAIFEX when they differ
    max_days: int | None = None


@dataclass(frozen=True)
class PositionView:
    lot_id: str
    instrument_id: str
    strategy_id: str
    strategy_version: int
    policy_label: str
    quantity: int
    unit: QuantityUnit
    sellable_quantity: int
    entry_day: str
    held_days: int
    exit_window: str
    protection: str
    quote_time: str
    source: str
    account_ref: str = ''
    direction: Side = Side.BUY
    unrealized_pnl: Decimal | None = None
    quote_freshness: str = 'UNKNOWN'
    sellable_day: str = ''


@dataclass(frozen=True)
class ReconciliationView:
    account_ref: str
    instrument_id: str
    local_quantity: int | None
    broker_quantity: int | None
    sellable_quantity: int | None
    unit: QuantityUnit
    kind: str = 'POSITION'
    broker_order_ref: str = ''
    status: str = ''
    as_of: str = ''


@dataclass(frozen=True)
class OrderView:
    order_id: str
    instrument_id: str
    side: Side
    quantity: int
    filled: int
    unit: QuantityUnit
    state: str
    reduce_only: bool
    account_ref: str = ''


@dataclass(frozen=True)
class MarketView:
    instrument_id: str
    market: Market
    unit: QuantityUnit
    price: Decimal | None
    quote_time: str
    availability: str
    source: str
    underlying: str = ''
    delivery_month: str = ''
    expiry_day: str = ''


@dataclass(frozen=True)
class PerformanceView:
    strategy_id: str
    version: int
    market: Market
    policy_label: str
    environment: Environment
    net_pnl: Decimal | None
    unrealized_pnl: Decimal | None
    costs: Decimal
    drawdown: Decimal | None
    holding_days: str
    drawdown_coverage: str = 'LEGACY_UNKNOWN'
    drawdown_as_of: str = ''
    drawdown_basis: str = 'RECORDED_NET_LIQUIDATION_V1'
    attributed_pnl: Decimal | None = None


@dataclass(frozen=True)
class AccountView:
    account_ref: str
    environment: Environment
    market: Market
    allocation: Decimal
    readiness: str


@dataclass(frozen=True)
class ContextOption:
    context_id: str
    label: str
    environment: Environment
    account_refs: tuple[str, ...]
    status: str = 'CONFIGURED'


@dataclass(frozen=True)
class AccountRiskView:
    account_ref: str
    limits: AccountRiskLimits
    daily_pnl: Decimal | None
    daily_loss_limit: Decimal
    position_count: int
    paused: bool
    reasons: tuple[str, ...] = ()


@dataclass(frozen=True)
class StrategyProductView:
    instrument_id: str
    market: Market
    holding_kinds: tuple[HoldingKind, ...]
    stock_intraday_optional: bool = False


@dataclass(frozen=True)
class DailyIntentView:
    strategy_id: str
    version: int
    instrument_id: str
    action: str
    lot_id: str
    bar_end: datetime
    evaluated_at: datetime
    target_trade_date: str
    not_before: datetime
    deadline: datetime
    phase: str
    order_id: str = ''
    code: str = ''
    intent_key: str = ''
    side: str = ''
    stop_points: Decimal | None = None
    model_reason: str = ''


@dataclass(frozen=True)
class DailySignalDataView:
    strategy_id: str
    version: int
    instrument_id: str
    status: str = 'UNVERIFIED'
    source: str = ''
    price_mode: str = ''
    adjustment_method: str = ''
    trade_date: date | None = None
    available_at: datetime | None = None
    source_digest: str = ''
    reason: str = 'daily_signal_source_unverified'
    verified_at: datetime | None = None
    expires_at: datetime | None = None


@dataclass(frozen=True)
class AutomaticView:
    state: str = 'PAUSED_WAITING_RESUME'
    reasons: tuple[str, ...] = ('program_restarted',)
    evaluations: tuple[EvaluationStatus, ...] = ()
    daily_intents: tuple[DailyIntentView, ...] = ()
    next_session_at: datetime | None = None
    daily_signal_data: tuple[DailySignalDataView, ...] = ()


@dataclass(frozen=True)
class UiState:
    environment: Environment
    account_ref: str
    engine_state: str
    policy_label: str
    allocated_cash: Decimal
    daily_pnl: Decimal | None
    remaining_risk: Decimal | None
    quote_status: str
    version: int
    trading_day: str
    synthetic_data: bool
    issues: tuple[str, ...] = ()
    strategies: tuple[StrategyView, ...] = ()
    positions: tuple[PositionView, ...] = ()
    orders: tuple[OrderView, ...] = ()
    markets: tuple[MarketView, ...] = ()
    performance: tuple[PerformanceView, ...] = ()
    accounts: tuple[AccountView, ...] = ()
    events: tuple[str, ...] = ()
    settings: SettingsForm = SettingsForm(Decimal('60000'), Decimal('40000'), Decimal('0.02'))
    cost_version: str = 'local-demo-cost-v1'
    risk_version: str = 'local-risk-v2'
    quote_revision: int = 0
    broker_settings: BrokerSettings = BrokerSettings()
    broker_readiness: BrokerReadiness | None = None
    reconciliation: tuple[ReconciliationView, ...] = ()
    reconciliation_verified: bool = False
    contexts: tuple[ContextOption, ...] = ()
    context_id: str = ''
    context_epoch: int = 0
    financial_facts_verified: bool = True
    configuration_id: str = ''
    market_revision: int = 0
    market_watch: tuple[MarketWatchView, ...] = ()
    market_health: OverviewMarketSummary = OverviewMarketSummary()
    market_connection: str = 'UNKNOWN'
    watchlist: tuple[str, ...] = ()
    unrealized_pnl: Decimal | None = None
    remaining_daily_loss: Decimal | None = None
    today_fill_count: int | None = None
    market_data_settings: MarketDataSettings = MarketDataSettings()
    market_data_error: str = ''
    sinopac_connection: SinopacConnectionView = SinopacConnectionView()
    manual: ManualTradingView = ManualTradingView()
    strategy_products: tuple[StrategyProductView, ...] = ()
    account_risks: tuple[AccountRiskView, ...] = ()
    preflight: tuple[PreflightView, ...] = ()
    automatic: AutomaticView = AutomaticView()
    auto_strategies: tuple[AutoStrategyView, ...] = ()
    stock_sellable_day: str = ''
    ledger_percent: int | None = None
    ledger_days: int | None = None


class TradingFacade(Protocol):
    def candidates(self) -> tuple[CandidateSummaryView, ...]: ...

    def snapshot(self) -> UiState: ...

    def execute(self, command: UiCommand) -> UiReceipt: ...

    def market_series(self, query: MarketSeriesQuery) -> MarketSeriesPage: ...


@dataclass(frozen=True)
class ContextNavigationRequest:
    expected_context_id: str
    expected_epoch: int
    context_id: str
    environment: Environment
    account_ref: str


@runtime_checkable
class ContextNavigationPort(Protocol):
    def navigate_context(self, request: ContextNavigationRequest) -> UiReceipt: ...


class ContextPort(Protocol):
    def list_contexts(self) -> tuple[ContextOption, ...]: ...

    def open_context(self, context_id: str, account_ref: str) -> TradingFacade: ...

    def register_profile(self, profile_ref: str, environment: Environment) -> ContextOption: ...

    def persist_selection(self, context_id: str, account_ref: str) -> None: ...

    def open_sinopac(self, environment: Environment) -> TradingFacade: ...

    def current_sinopac(self) -> TradingFacade | None: ...
