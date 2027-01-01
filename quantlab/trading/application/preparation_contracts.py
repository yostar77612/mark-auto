"""The owner's preparation of today's automatic trading (M12-D). Reading it changes nothing and permits nothing."""

from dataclasses import dataclass
from datetime import date, datetime

from quantlab.trading.domain.validation import DomainError, identity


@dataclass(frozen=True)
class PreparationItem:
    key: str
    state: str  # PASS, FAIL, UNKNOWN, or WARN: shown as a problem, but it does not refuse the confirmation
    code: str = ''  # the reason, a key of the error table, which also names the remedy
    account_ref: str = ''  # which account, when there are several
    subject: str = ''  # which strategy, when the item is about one


@dataclass(frozen=True)
class StuckExitView:
    """A forced exit of an earlier day that nobody could prove sent or unsent."""

    key: str
    instrument_id: str
    trade_date: date
    ledger_code: str
    broker_code: str
    settled_by_reconciliation: bool = False  # the rule of #315 applies: proven never sent


@dataclass(frozen=True)
class PreparationView:
    account_ref: str
    trading_day: date
    checked_at: datetime
    ready: bool
    items: tuple[PreparationItem, ...]
    old_loss_locks: tuple[str, ...] = ()  # codes of an earlier day that the confirmation would release
    stuck_exits: tuple[StuckExitView, ...] = ()
    conflict: str = 'NONE'  # NONE, CLEARABLE or BLOCKED; about state_conflict only
    conflict_code: str = ''
    token: str = ''  # what the owner saw; the confirmation is refused when anything has changed since


@dataclass(frozen=True)
class PreparationConfirm:
    token: str
    confirmed: bool = False

    def __post_init__(self) -> None:
        identity(self.token, 'preparation token')
        if type(self.confirmed) is not bool:
            raise DomainError('validation_failed', 'explicit confirmation required')
