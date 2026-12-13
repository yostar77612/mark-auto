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
STATES = ('OFFLINE', 'EMPTY', 'ACCUMULATING', 'READY')
ACTIONS = ('NONE', 'ENTER', 'EXIT', 'HOLD')
LEGS = ('', 'leg1', 'leg2', 'leg3', 'leg4', 'leg5')
EXIT_REASONS = ('', 'rule_exit', 'max_hold', 'stop', 'stop_gap', 'settlement_forced_close', 'skipped_session_exit')


@dataclass(frozen=True)
class ResearchStrategyQuery:
    """Which price series to read; the models trade the TMF near month, so the default is its continuous series."""

    instrument_id: str = 'TAIFEX:TMFR1'

    def __post_init__(self) -> None:
        identity(self.instrument_id)
        if self.instrument_id not in ('TAIFEX:TMFR1', 'TAIFEX:TXFR1'):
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

    def __post_init__(self) -> None:
        identity(self.instrument_id)
        if (
            self.state not in STATES
            or self.sessions < 0
            or self.progress_needed < 0
            or self.capital <= 0
            or type(self.session_in_progress) is not bool
            or type(self.stale) is not bool
        ):
            raise DomainError('validation_failed', 'research strategy view')
