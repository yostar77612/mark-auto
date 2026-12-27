"""Notices, the daily summary and the closing points of the performance curve (M12-B). Read only: nothing here can carry an order."""

from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from hashlib import sha256
import json
import re
import weakref

from quantlab.trading.domain.validation import DomainError

KINDS = ('CURRENT', 'HISTORY', 'SUMMARY', 'CLOSES')
SOURCES = ('SHADOW', 'LOCAL', 'BROKER_SIMULATION')


_PREFIX = 'ledger-reduction:'
_SCOPE = r'[0-9a-f]{64}'


def reduction(local: int | None, broker: int | None) -> bool:
    return type(local) is int and type(broker) is int and abs(local) > abs(broker) and local * broker >= 0


def scope_tag(account: str, generation: str, revision: int) -> str:
    if not account or not generation or type(revision) is not int or revision < 0:
        return ''
    return sha256(json.dumps([account, generation, revision], ensure_ascii=True, separators=(',', ':')).encode('ascii')).hexdigest()


def reduction_subject(instrument: str, tag: str, local: int, broker: int) -> str:
    if not instrument or any(c.isspace() for c in instrument) or not re.fullmatch(_SCOPE, tag) or not reduction(local, broker):
        return ''
    return f'{instrument} {_PREFIX}{tag}:{local}:{broker}'


def read_reduction(subject: str) -> tuple[str, str, int, int] | None:
    if not isinstance(subject, str):
        return None
    instrument, separator, detail = subject.partition(' ')
    if not separator or not detail.startswith(_PREFIX):
        return None
    parts = detail[len(_PREFIX) :].split(':')
    if len(parts) != 3 or not re.fullmatch(_SCOPE, parts[0]) or not all(re.fullmatch(r'-?[0-9]{1,18}', qty) for qty in parts[1:]):
        return None
    tag, local, broker = parts[0], int(parts[1]), int(parts[2])
    return (instrument, tag, local, broker) if reduction_subject(instrument, tag, local, broker) == subject else None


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


class _IdentityRef(weakref.ref):
    """Exact object-identity weak key for lock-free, value-collision-free provenance lookup."""

    __slots__ = ('_hash',)

    def __new__(cls, obj: object, callback=None):
        self = super().__new__(cls, obj, callback)
        self._hash = id(obj)
        return self

    def __hash__(self) -> int:
        return self._hash

    def __eq__(self, other: object) -> bool:
        if self is other:
            return True
        if not isinstance(other, _IdentityRef):
            return False
        me = self()
        return me is not None and me is other()


_PROVENANCE: dict[_IdentityRef, tuple[str, str]] = {}


def _drop_provenance(ref: _IdentityRef, _table: dict[_IdentityRef, tuple[str, str]] = _PROVENANCE) -> None:
    if ref() is None:
        _table.pop(ref, None)


def bind_response_provenance(obj: object, engine: str, run: str) -> None:
    """Bind opaque authenticated (engine, run) proof to an exact response or state object identity (lock-free)."""
    if obj is None or not engine or not run:
        return
    try:
        ref = _IdentityRef(obj, _drop_provenance)
    except TypeError:
        return
    _PROVENANCE[ref] = (engine, run)


def response_provenance(obj: object) -> tuple[str, str]:
    """Return opaque authenticated (engine, run) proof for this exact object identity, or ('', '') (lock-free)."""
    if obj is None:
        return '', ''
    try:
        probe = _IdentityRef(obj)
    except TypeError:
        return '', ''
    return _PROVENANCE.get(probe, ('', ''))


def copy_response_provenance(source: object, target: object) -> None:
    """Propagate exact authenticated proof when a boundary replaces or stamps a state object."""
    engine, run = response_provenance(source)
    if engine and run:
        bind_response_provenance(target, engine, run)
