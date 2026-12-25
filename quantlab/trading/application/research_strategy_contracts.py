"""Typed read models for the research-strategy tab. They cross the engine boundary, so everything is a plain value.

The tab only shows what the researched models (ES10, ES18) would do; nothing here can place or route an order.
"""

from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from quantlab.trading.domain.research_strategies import STRATEGY_IDS
from quantlab.trading.domain.validation import DomainError, identity

# OFFLINE: the K-line store is not attached; EMPTY: no stored day sessions; ACCUMULATING: fewer kept sessions than the
# warm-up needs (progress_sessions / progress_needed); READY: the models ran on the last closed session.
BOARD_STRATEGY_IDS = (*STRATEGY_IDS, 'DS18')
MODEL_SERIES = ('TAIFEX:TMFR1', 'TAIFEX:TXFR1')  # what the daily models can be run on
# A day of such a series fetched again: after everything the user or the background waits for. It is not an optional download:
# the parts of a series are fetched oldest first, so while it was held back the day's own bars would be as well.
REFETCH_PRIORITY = 1_000
STATES = ('OFFLINE', 'EMPTY', 'ACCUMULATING', 'READY')
ACTIONS = ('NONE', 'ENTER', 'EXIT', 'HOLD')
LEGS = ('', 'leg1', 'leg2', 'leg3', 'leg4', 'leg5')
EXIT_REASONS = ('', 'rule_exit', 'max_hold', 'stop', 'stop_gap', 'settlement_forced_close', 'skipped_session_exit')

DS18_STATES = ('OFFLINE', 'EMPTY', 'READY')
DS18_LEGS = ('', 'ds18_morn_L', 'ds18_morn_S', 'ds18_aft_S')
DS18_EXIT_REASONS = ('', 'stop', 'time_exit', 'forced_close', 'forced_close_tail_missing')
DS18_TODAY_STATUSES = ('', 'in_progress', 'awaiting_close_delay', 'incomplete')
DS18_FORWARD_START = date(2026, 12, 1)
DS18_FORWARD_CAPITAL = Decimal('300000')
DS18_FORWARD_QTY = 1


@dataclass(frozen=True)
class ResearchStrategyQuery:
    """Which price series to read; the models trade the TMF near month, so the default is its continuous series."""

    instrument_id: str = 'TAIFEX:TMFR1'

    def __post_init__(self) -> None:
        identity(self.instrument_id)
        if self.instrument_id not in MODEL_SERIES:
            raise DomainError('validation_failed', 'research strategy series')


@dataclass(frozen=True)
class ResearchTradeView:
    """One closed model trade, per contract in points (the screen multiplies by the contracts it shows)."""

    leg: str
    side: int
    entry_date: date
    entry_price: Decimal
    exit_date: date
    exit_price: Decimal
    points: Decimal
    reason: str

    def __post_init__(self) -> None:
        if self.leg not in LEGS[1:] or self.side not in (1, -1) or self.reason not in EXIT_REASONS[1:]:
            raise DomainError('validation_failed', 'research trade view')


@dataclass(frozen=True)
class ResearchStrategyRow:
    """One model: the next-open action, the open model position and the recent closed trades.

    contracts is the TMF count the model would trade for the reference capital (risk 3%, margin within half)."""

    strategy_id: str
    action: str = 'NONE'
    side: int = 0
    leg: str = ''
    action_reason: str = ''
    stop_points: Decimal | None = None
    risk_per_contract: Decimal | None = None
    contracts: int = 0
    position_side: int = 0
    position_leg: str = ''
    position_entry_date: date | None = None
    position_entry_price: Decimal | None = None
    position_stop: Decimal | None = None
    position_sessions: int = 0
    position_max_sessions: int = 0
    trades: tuple[ResearchTradeView, ...] = ()
    trade_count: int = 0
    win_count: int = 0
    net_points: Decimal = Decimal('0')
    capital_per_contract: Decimal | None = None

    def __post_init__(self) -> None:
        if (
            self.strategy_id not in STRATEGY_IDS
            or self.action not in ACTIONS
            or self.side not in (-1, 0, 1)
            or self.position_side not in (-1, 0, 1)
            or self.leg not in LEGS
            or self.position_leg not in LEGS
            or self.action_reason not in EXIT_REASONS
            or min(self.contracts, self.position_sessions, self.position_max_sessions, self.trade_count, self.win_count) < 0
            or self.win_count > self.trade_count
            or (self.stop_points is not None and self.stop_points < 0)
            or (self.risk_per_contract is not None and self.risk_per_contract < 0)
            or (self.capital_per_contract is not None and (self.capital_per_contract <= 0 or self.action != 'ENTER'))
        ):
            raise DomainError('validation_failed', 'research strategy row')


@dataclass(frozen=True)
class Ds18TradeView:
    """One closed DS18 forward trade (fixed 1 MTX contract, 50 TWD/point, 40 TWD/side + tax)."""

    trade_date: date
    leg: str
    side: int
    quantity: int
    entry_minute: int
    entry_price: Decimal
    stop_price: Decimal
    exit_minute: int
    exit_price: Decimal
    reason: str
    net_pnl: Decimal

    def __post_init__(self) -> None:
        if (
            self.leg not in DS18_LEGS[1:]
            or self.side not in (1, -1)
            or self.quantity < 1
            or self.entry_minute < 0
            or self.exit_minute < 0
            or self.reason not in DS18_EXIT_REASONS[1:]
        ):
            raise DomainError('validation_failed', 'ds18 trade view')


@dataclass(frozen=True)
class Ds18ForwardView:
    """Read-only DS18 forward record (from 2026-12-01, 300,000 TWD capital, fixed 1 MTX contract)."""

    state: str = 'EMPTY'
    latest_date: date | None = None
    latest_trades: tuple[Ds18TradeView, ...] = ()
    today_status: str = ''
    forward_start: date = DS18_FORWARD_START
    capital: Decimal = DS18_FORWARD_CAPITAL
    fixed_quantity: int = DS18_FORWARD_QTY
    trading_days: int = 0
    trade_count: int = 0
    win_count: int = 0
    net_pnl: Decimal = Decimal('0')
    return_pct: Decimal = Decimal('0')
    max_drawdown: Decimal = Decimal('0')
    max_drawdown_pct: Decimal = Decimal('0')
    worst_trade: Decimal | None = None
    last_updated: date | None = None
    trades: tuple[Ds18TradeView, ...] = ()
    code: str = ''
    stale: bool = False

    def __post_init__(self) -> None:
        if (
            self.state not in DS18_STATES
            or self.today_status not in DS18_TODAY_STATUSES
            or self.capital <= 0
            or self.fixed_quantity < 1
            or min(self.trading_days, self.trade_count, self.win_count) < 0
            or self.win_count > self.trade_count
            or self.max_drawdown < 0
            or self.max_drawdown_pct < 0
            or type(self.stale) is not bool
        ):
            raise DomainError('validation_failed', 'ds18 forward view')


@dataclass(frozen=True)
class ResearchStrategyView:
    instrument_id: str
    state: str = 'EMPTY'
    data_date: date | None = None
    last_close: Decimal | None = None
    capital: Decimal = Decimal('1000000')
    first_date: date | None = None
    sessions: int = 0
    progress_needed: int = 0
    next_settlement: date | None = None
    rows: tuple[ResearchStrategyRow, ...] = ()
    code: str = ''  # reason code when the K-line store cannot be read
    session_in_progress: bool = False
    stale: bool = False
    ds18: Ds18ForwardView | None = None

    def __post_init__(self) -> None:
        identity(self.instrument_id)
        if (
            self.state not in STATES
            or self.sessions < 0
            or self.progress_needed < 0
            or self.capital <= 0
            or type(self.session_in_progress) is not bool
            or type(self.stale) is not bool
            or (self.ds18 is not None and not isinstance(self.ds18, Ds18ForwardView))
        ):
            raise DomainError('validation_failed', 'research strategy view')
