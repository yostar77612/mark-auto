"""Notices, the daily summary and the closing points of the performance curve (M12-B). Read only: nothing here can carry an order."""

from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal

from quantlab.trading.domain.validation import DomainError

KINDS = ('CURRENT', 'HISTORY', 'SUMMARY', 'CLOSES')
SOURCES = ('SHADOW', 'LOCAL', 'BROKER_SIMULATION')


@dataclass(frozen=True)
class NoticeQuery:
    kind: str = 'CURRENT'
    trade_date: date | None = None  # SUMMARY only: without a date the newest one

    def __post_init__(self) -> None:
        dated = self.trade_date is not None
        if self.kind not in KINDS or dated and (type(self.trade_date) is not date or self.kind != 'SUMMARY'):
            raise DomainError('validation_failed', 'notice query')


@dataclass(frozen=True)
class NoticeView:
    """The texts are notice.what.<code>, notice.position.<position> and notice.action.<action_code>."""

    notice_id: str  # the same as long as the condition lasts, also after a restart
    level: str  # URGENT, WARNING or INFO
    code: str  # what happened; never broker text or an account
    started_at: datetime
    notified_at: datetime  # when to tell the owner; it moves every ten minutes while an urgent one lasts
    ended_at: datetime | None = None  # None while it lasts
    position: str = 'UNKNOWN'  # YES, NO or UNKNOWN: whether an open position is affected
    action_code: str = ''  # what to do now
    subject: str = ''  # an instrument, the name of a strategy, a background task or a date
    detail_code: str = ''  # why, when the program knows
    detail: str = ''  # the sentence of the error table for it, '' when it has none
    superseded: bool = False  # it ended without a recovery: the same trouble got another name, or see unresolved
    unresolved: bool = False  # it still lasted when the session closed; the next session is judged anew


@dataclass(frozen=True)
class SummaryStrategy:
    """Results of one day. None is unknown or not observed and is never shown as zero."""

    strategy_id: str  # DS18, ES10 or ES18; another strategy with its own id
    model_net_pnl: Decimal | None = None
    shadow_net_pnl: Decimal | None = None
    simulated_net_pnl: Decimal | None = None


@dataclass(frozen=True)
class SummaryFault:
    code: str
    started_at: datetime
    seconds: int | None = None  # within the sessions somebody watched; None while it lasts
    subject: str = ''
    unresolved: bool = False  # it still lasted when the session of that day closed


@dataclass(frozen=True)
class DailySummaryView:
    trade_date: date
    complete: bool  # False: the stored minutes of the day were not complete yet
    created_at: datetime
    strategies: tuple[SummaryStrategy, ...] = ()
    differences: tuple[tuple[str, str], ...] = ()  # strategy, result code of the shadow comparison; one per trade
    faults: tuple[SummaryFault, ...] = ()
    unobserved: tuple[tuple[datetime, datetime], ...] = ()
    tomorrow: tuple[str, ...] = ()  # action codes of what needs the owner


@dataclass(frozen=True)
class ClosingPoint:
    """One verified close. A missing day has no point; points of different sources are never joined or added.

    Money is TWD since the version began. Costs are already taken off ``realized``."""

    trade_date: date
    source: str  # SHADOW, LOCAL or BROKER_SIMULATION
    strategy_id: str
    version: str
    realized: Decimal
    unrealized: Decimal
    costs: Decimal
    equity: Decimal
    revision: int = 0  # above 0: corrected so many times; every former value stays on file


@dataclass(frozen=True)
class NoticeBoard:
    state: str  # WAITING, RECORDING, UNSAVED, STOPPED or OFFLINE
    code: str = ''  # why it is UNSAVED or STOPPED
    notices: tuple[NoticeView, ...] = ()  # the newest first
    summary: DailySummaryView | None = None
    summary_dates: tuple[date, ...] = ()
    closes: tuple[ClosingPoint, ...] = ()
    checked_at: datetime | None = None  # when the program was last looked at
    unobserved: tuple[tuple[datetime, datetime], ...] = ()  # the sessions missed since the program was last open
    engine: str = ''  # which engine answered, the same for all of its accounts; the facade of the desktop fills it in
    run: str = ''  # and which start of it. Neither is ever shown
