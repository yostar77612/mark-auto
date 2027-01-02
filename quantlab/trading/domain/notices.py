"""When something wrong becomes a notice, and when it is over (M12-B): pure rules, no I/O and no clock.

``judge`` says what is wrong in one snapshot of the program. ``Episodes`` turns a row of such answers into notices: one when a
condition begins, one when it is over, and for an urgent one another every ten minutes in between.

Losing a connection or the quotes matters while the market is open. Such a notice ends with the session, unresolved, and the next
session is judged anew. A contract that simply does not trade is not an interruption: it has a notice of its own, once a session.

What a snapshot cannot tell is undecided. It neither begins nor ends a notice: a program that has just been started knows
nothing yet, and that is not the same as nothing being wrong.
"""

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
import re

from .shadow_events import session_end, session_open

URGENT, WARNING, INFO = 'URGENT', 'WARNING', 'INFO'
YES, NO, UNKNOWN = 'YES', 'NO', 'UNKNOWN'
UP, DOWN = 'UP', 'DOWN'  # of a part of the program; '' is undecided
LIMIT_LOCKED = 'limit_locked'  # why a quote was refused, told to the notices only; for the engine it is a refusal like any other

REPEAT_EVERY = timedelta(minutes=10)
CLEAR_FOR = timedelta(seconds=60)  # so long a condition stays away before it counts as over
FLAPPING_FOR = timedelta(minutes=10)  # and so long when it was over and came back within this time
ONCE_FOR = timedelta(hours=12)  # longer than a session, shorter than the time to the next one


@dataclass(frozen=True)
class Kind:
    level: str
    action: str
    confirm: timedelta = timedelta(0)  # how long it has to last before it is one
    family: str = ''  # of the same trouble under another name: the later name replaces the former
    clear: timedelta = CLEAR_FOR  # how long it has to stay away before it is over
    session: bool = False  # it is about the open market and ends with it
    once: bool = False  # told once a session, however often it comes back


_NOW = timedelta(0)
KINDS: Mapping[str, Kind] = {
    # An order on its way for a moment is no exit that was not sent.
    'EXIT_UNSENT': Kind(URGENT, 'CLOSE_AT_BROKER', timedelta(seconds=10), 'EXIT'),
    'EXIT_REJECTED': Kind(URGENT, 'CHECK_REJECTED_EXIT', _NOW, 'EXIT'),
    'EXIT_UNKNOWN': Kind(URGENT, 'CHECK_BROKER_ORDER', _NOW, 'EXIT'),
    'EXIT_OVERDUE': Kind(URGENT, 'CLOSE_AT_BROKER', timedelta(seconds=10), 'EXIT'),
    # The order is at the broker: closing by hand as well would sell twice, and once it is cancelled the engine sends another
    # one. The reader measures how long it has been there.
    'EXIT_UNFILLED': Kind(URGENT, 'CHECK_EXIT_ORDER', _NOW, 'EXIT'),
    'EXIT_PARTLY_FILLED': Kind(URGENT, 'CHECK_EXIT_ORDER', _NOW, 'EXIT'),
    'EXIT_LEFT_OPEN': Kind(WARNING, 'WATCH_NEXT_SESSION', timedelta(seconds=30), 'EXIT'),  # the fill of the closing auction may still come
    'ORDER_UNKNOWN': Kind(URGENT, 'CHECK_BROKER_ORDER'),
    # The heartbeat runs every five seconds and names a stall; until then it looks like a failed write.
    'LEDGER_FAILED': Kind(URGENT, 'RESTART_AND_RECONCILE', timedelta(seconds=6), 'ENGINE'),
    'ENGINE_FAULT': Kind(URGENT, 'RESTART_AND_RECONCILE', timedelta(seconds=6), 'ENGINE'),
    'ENGINE_STALLED': Kind(URGENT, 'RESTART_AND_RECONCILE', _NOW, 'ENGINE'),
    'BROKER_DISCONNECTED': Kind(URGENT, 'RECONNECT_BROKER', timedelta(seconds=10), session=True),
    'RECONCILE_INTERRUPTED': Kind(URGENT, 'CHECK_BROKER_POSITION', session=True),
    # More than the ledger holds, or the other way round. A fill is at the broker a moment before it is in the ledger.
    'POSITION_MISMATCH': Kind(URGENT, 'CLOSE_AT_BROKER', timedelta(seconds=10), session=True),
    # Of a contract the program does not know: it may well be the owner's own, but nothing is reconciled while it is there.
    'POSITION_UNRECOGNIZED': Kind(WARNING, 'CLOSE_AT_BROKER', timedelta(seconds=10), session=True),
    'QUOTE_INTERRUPTED': Kind(URGENT, 'CHECK_BROKER_POSITION', timedelta(seconds=10), 'QUOTE', session=True),
    'QUOTE_LIMIT_LOCKED': Kind(URGENT, 'WATCH_PRICE', timedelta(seconds=10), 'QUOTE', session=True),
    'QUOTE_UNTRADED': Kind(WARNING, 'WATCH_PRICE', timedelta(seconds=10), 'QUOTE', FLAPPING_FOR, session=True, once=True),
    'MARKET_INTERRUPTED': Kind(WARNING, 'CHECK_CONNECTION', session=True),
    'AUTOMATIC_PAUSED': Kind(WARNING, 'PREPARE_AND_RESUME', clear=_NOW),  # only the owner ends it, at once
    'STRATEGY_DISABLED': Kind(INFO, 'CHECK_STRATEGY'),  # his own doing
    'STRATEGY_EVIDENCE_EXPIRED': Kind(WARNING, 'RERUN_RESEARCH'),
    'SHADOW_STOPPED': Kind(WARNING, 'CHECK_DISK'),
    'LEDGER_USAGE': Kind(WARNING, 'CHECK_LEDGER'),
    'BACKUP_FAILED': Kind(WARNING, 'CHECK_DISK'),
    'BACKGROUND_FAULT': Kind(WARNING, 'RESTART_WHEN_FLAT'),
    'SHADOW_ENTRY': Kind(INFO, 'NOTHING'),
    'SHADOW_EXIT': Kind(INFO, 'NOTHING'),
    'SIMULATED_ENTRY': Kind(INFO, 'NOTHING'),
    'SIMULATED_EXIT': Kind(INFO, 'NOTHING'),
    'SUMMARY_READY': Kind(INFO, 'READ_SUMMARY'),
    'SUMMARY_PARTIAL': Kind(INFO, 'READ_SUMMARY'),
    'UNOBSERVED_SESSIONS': Kind(INFO, 'NOTHING'),
    'ENGINE_RECOVERED': Kind(INFO, 'PREPARE_AND_RESUME'),
}
# They happen; they do not last.
EVENTS = frozenset(code for code, kind in KINDS.items() if kind.level == INFO)
LATE_REPORT = KINDS['POSITION_MISMATCH'].confirm  # a delayed fill report has the same confirmation window
SENDING = timedelta(seconds=10)  # an order handed to the broker for so long without an answer is in doubt as well
_LOCKS = {'STALLED': 'ENGINE_STALLED', 'LEDGER': 'LEDGER_FAILED', 'FAULT': 'ENGINE_FAULT'}
# Whether a position is affected follows from the trouble itself, not from what the book holds now.
_EXITS = tuple(code for code, kind in KINDS.items() if kind.family == 'EXIT')
QUOTES = tuple(code for code, kind in KINDS.items() if kind.family == 'QUOTE')
_OWN_POSITION = frozenset((*_EXITS, *QUOTES, 'ORDER_UNKNOWN', 'POSITION_MISMATCH', 'POSITION_UNRECOGNIZED', 'SHADOW_STOPPED', 'BACKUP_FAILED'))


def _about(subject: str) -> str:
    """The instrument of a subject; what is left of a partly filled exit stands behind it."""
    return subject.partition(' ')[0]


@dataclass(frozen=True)
class Strategy:
    strategy_id: str
    version: int
    name: str
    state: str
    evidence_expired: bool = False

    @property
    def key(self) -> str:
        return f'{self.strategy_id}:{self.version}'


@dataclass(frozen=True)
class Snapshot:
    """What the program says of itself at one moment. Undecided is '' or None."""

    now: datetime
    in_session: bool | None = None  # the day session, 08:45 to 13:45 (13:30 on a settlement day)
    position: str = UNKNOWN
    lock: str | None = None  # why the engine sends nothing any more: STALLED, LEDGER or FAULT; '' when it works
    exits: tuple[tuple[str, str], ...] | None = None  # (instrument, code) of every exit that is due and in doubt
    exits_known: bool = True  # False: of some position it could not be told
    unknown_orders: tuple[str, ...] | None = None  # instruments
    sending: tuple[tuple[str, str], ...] = ()  # (instrument, code) of what is on its way to the broker right now
    quotes: tuple[tuple[str, bool], ...] | None = None  # open positions whose quote gets no answer; True: a stop of the program depends on it
    locked: tuple[tuple[str, bool], ...] = ()  # the same of contracts that have no buyer or no seller: they are at their limit
    untraded: tuple[str, ...] = ()  # open positions whose quote is answered but too old to judge their stop by: nothing traded
    unjudged: frozenset[tuple[str, str]] = frozenset()  # (code, instrument) that this moment says nothing about, as an auction
    # Instruments of which the broker holds more than the ledger, or the opposite; False: a report under way would explain it.
    mismatched: tuple[tuple[str, bool], ...] | None = None
    unrecognized: bool | None = None  # the broker holds a contract that is not in the catalog
    ended: tuple[tuple[str, str, datetime], ...] = ()  # (code, instrument) that ended with a session of the instrument, and when
    book: bool = True  # False: there never was a ledger, so there is no position of the program
    broker: str = ''
    broker_code: str = ''
    reconciliation: str = ''
    market: str = ''
    automatic: str = ''  # RUNNING, PAUSED by the owner or the routine of the day, or HALTED by a fault
    automatic_code: str = ''
    resumed_at: datetime | None = None  # the last time the owner resumed it
    strategies: tuple[Strategy, ...] | None = None
    shadow: str = ''
    shadow_code: str = ''
    backup: str = ''
    ledger_percent: int | None = None
    faulted: tuple[str, ...] = ()  # the background loops that met an unexpected exception since the last look
    market_connected: bool = False
    settlements: frozenset[date] | None = None  # the days that close at 13:30
    subscription_failures: frozenset[str] = frozenset()  # positively refused subscription of a non-flat position


@dataclass(frozen=True)
class Condition:
    code: str
    subject: str = ''
    level: str = WARNING
    position: str = UNKNOWN
    detail: str = ''  # a code of the error table, never text of the broker
    confirm: timedelta | None = None  # instead of the one of its kind
    since: datetime | None = None  # it cannot have begun before: an older notice of it is over

    @property
    def key(self) -> tuple[str, str]:
        return self.code, self.subject


@dataclass(frozen=True)
class Judgement:
    raised: tuple[Condition, ...] = ()
    undecided: frozenset[str | tuple[str, str]] = frozenset()  # codes, or a code of one instrument
    position: str | None = None  # as it is now, for what is still undecided
    ended: tuple[tuple[str, str, datetime], ...] = ()


def judge(facts: Snapshot, *, was_running: bool = False, deployed: frozenset[str] | None = None) -> Judgement:
    """``was_running``: automatic trading ran when it was last seen. ``deployed``: the strategies that were active then."""
    raised: list[Condition] = []
    undecided: set[str | tuple[str, str]] = set(facts.unjudged)

    def add(code: str, subject: str = '', *, position: str = facts.position, level: str = '', **more) -> None:
        raised.append(Condition(code, subject, level or KINDS[code].level, position, **more))

    if facts.ledger_percent is None:
        undecided.add('LEDGER_USAGE')
    elif facts.ledger_percent >= 50:
        add('LEDGER_USAGE', level=URGENT if facts.ledger_percent >= 75 else WARNING)
    if facts.lock is None:
        undecided.update(_LOCKS.values())
    elif facts.lock:
        code = _LOCKS[facts.lock]
        # Without a position a fault of the engine stops new entries only.
        add(code, level=WARNING if not facts.book or code == 'ENGINE_FAULT' and facts.position == NO else URGENT)
    if facts.exits is None or not facts.exits_known:
        undecided.update(_EXITS)
    for subject, code in dict.fromkeys(facts.exits or ()):
        blocked = code == 'EXIT_UNSENT' and re.fullmatch(r'[0-9]{4}-[0-9]{2}-[0-9]{2}', subject.partition(' ')[2])
        add(code, subject, position=YES if code != 'EXIT_UNKNOWN' else UNKNOWN, level=WARNING if blocked else KINDS[code].level)
    if facts.unknown_orders is None:
        undecided.add('ORDER_UNKNOWN')
    for subject in dict.fromkeys(facts.unknown_orders or ()):
        add('ORDER_UNKNOWN', subject, position=UNKNOWN)
    known = {row.key for row in raised}
    for subject, code in dict.fromkeys(facts.sending):
        if (code, subject) not in known:
            add(code, subject, position=UNKNOWN, confirm=SENDING)
    # A native refusal is confirmed loss of coverage, unlike ordinary market
    # silence. It needs no grace period, active session, or account refresh.
    for subject in sorted(facts.subscription_failures):
        add('QUOTE_INTERRUPTED', subject, position=YES, level=URGENT, confirm=timedelta(0))
    if facts.quotes is None:
        undecided.update(QUOTES)
    elif facts.in_session:
        for subject, protective in facts.quotes:
            if subject in facts.subscription_failures:
                continue
            add('QUOTE_INTERRUPTED', subject, position=YES, level=URGENT if protective else WARNING)
        for subject, protective in facts.locked:
            add('QUOTE_LIMIT_LOCKED', subject, position=YES, level=URGENT if protective else WARNING)
        for subject in facts.untraded:
            add('QUOTE_UNTRADED', subject, position=YES)

    if facts.mismatched is None or not facts.in_session:
        undecided.add('POSITION_MISMATCH')
    else:
        for subject, plain in facts.mismatched:
            add('POSITION_MISMATCH', subject, position=YES, confirm=None if plain else LATE_REPORT)
    if facts.unrecognized is None or not facts.in_session:
        undecided.add('POSITION_UNRECOGNIZED')
    elif facts.unrecognized:
        add('POSITION_UNRECOGNIZED', position=YES)

    # Between two sessions nothing can be closed: a connection lost at night waits for the next opening.
    for code, part, detail in (
        ('BROKER_DISCONNECTED', facts.broker, facts.broker_code),
        ('RECONCILE_INTERRUPTED', '' if facts.broker == DOWN else facts.reconciliation, ''),
    ):
        if not part or part == DOWN and not facts.in_session:
            undecided.add(code)
        elif part == DOWN and facts.position != NO:
            add(code, detail=detail)
    if not facts.market or not facts.in_session:
        undecided.add('MARKET_INTERRUPTED')
    elif facts.market == DOWN:
        add('MARKET_INTERRUPTED')

    if facts.automatic == 'HALTED' and was_running:
        add('AUTOMATIC_PAUSED', detail=facts.automatic_code, since=facts.resumed_at)
    elif facts.automatic != 'RUNNING':
        undecided.add('AUTOMATIC_PAUSED')  # a pause ends when the owner resumes, not when its reason goes
    if facts.strategies is None:
        undecided.add('STRATEGY_EVIDENCE_EXPIRED')
    for row in facts.strategies or ():
        if row.evidence_expired and (deployed is None or row.key in deployed):
            add('STRATEGY_EVIDENCE_EXPIRED', row.name)
    for code, part, detail in (('SHADOW_STOPPED', facts.shadow, facts.shadow_code), ('BACKUP_FAILED', facts.backup, '')):
        if not part:
            undecided.add(code)
        elif part == DOWN:
            add(code, position=NO, detail=detail)
    for stage in facts.faulted:
        if stage == 'TRADING_RETRY':
            undecided.add(('BACKGROUND_FAULT', 'TRADING'))
        elif not (facts.lock and stage in ('HEARTBEAT', 'TRADING')):  # the lock says more
            add('BACKGROUND_FAULT', stage, level=URGENT if stage == 'TRADING' and facts.position == YES else WARNING)
    return Judgement(tuple(raised), frozenset(undecided), None if facts.strategies is None else facts.position, facts.ended)


@dataclass(frozen=True)
class Notice:
    notice_id: str
    code: str
    subject: str
    level: str
    position: str
    detail: str
    started_at: datetime
    notified_at: datetime  # the last time the owner was to be told
    ended_at: datetime | None = None
    superseded: bool = False  # it ended without a recovery: under another name, or unresolved
    unresolved: bool = False  # it still lasted when the session closed

    @property
    def key(self) -> tuple[str, str]:
        return self.code, self.subject


def _within(earlier: datetime, now: datetime, span: timedelta) -> bool:
    """False as well when the clock was set back: what was measured with the old one says nothing."""
    return timedelta(0) <= now - earlier < span


@dataclass
class Episodes:
    active: dict[tuple[str, str], Notice] = field(default_factory=dict)
    ended: dict[tuple[str, str], datetime] = field(default_factory=dict)
    told: dict[tuple[str, str], datetime] = field(default_factory=dict)  # when each last began
    _seen: dict[tuple[str, str], datetime] = field(default_factory=dict)  # raised, not confirmed yet
    _clear: dict[tuple[str, str], datetime] = field(default_factory=dict)  # gone, not over yet
    _flapping: set[tuple[str, str]] = field(default_factory=set)

    @classmethod
    def of(cls, notices: Iterable[Notice]) -> 'Episodes':
        """As an earlier run of the program left them."""
        result = cls()
        for row in sorted(notices, key=lambda row: row.started_at):
            if row.code in EVENTS:
                continue
            result.told[row.key] = row.started_at
            if row.ended_at is None:
                result.active[row.key] = row
            elif not row.superseded:
                result.ended[row.key] = row.ended_at
        return result

    def step(self, judgement: Judgement, now: datetime, closed: Callable[[datetime], datetime | None] = lambda started: None) -> list[tuple[str, Notice]]:
        """What changed: START, REPEAT, POSITION, END, REPLACED or CLOSED with the notice as it is now.

        ``closed``: when the session in which something began was over, or None while it is not."""
        changes = []
        for notice in tuple(self.active.values()):
            ends = [closed(notice.started_at)] if KINDS[notice.code].session else []
            ends += [at for code, subject, at in judgement.ended if (code, subject) == (notice.code, _about(notice.subject)) and notice.started_at < at]
            over = min((at for at in ends if at is not None), default=None)
            if over is not None and over <= now:
                changes.append(('CLOSED', self._end(notice, over, superseded=True, unresolved=True)))
        raised = {row.key: row for row in judgement.raised}
        changes += [change for row in judgement.raised for change in self._raise(row, now)]
        self._seen = {key: at for key, at in self._seen.items() if key in raised}
        named = {(KINDS[code].family, _about(subject)) for code, subject in raised if (code, subject) in self.active and KINDS[code].family}
        for key, notice in tuple(self.active.items()):
            if key in raised:
                continue
            about = _about(key[1])
            if (KINDS[key[0]].family, about) in named:
                changes.append(('REPLACED', self._end(notice, now, superseded=True)))
                continue
            if key[0] in judgement.undecided or (key[0], about) in judgement.undecided:
                self._clear.pop(key, None)
                if judgement.position not in (None, notice.position) and key[0] not in _OWN_POSITION:
                    self.active[key] = notice = replace(notice, position=judgement.position)
                    changes.append(('POSITION', notice))
                continue
            since = self._clear.setdefault(key, now)
            if now < since:
                self._clear[key] = since = now
            if now - since >= (FLAPPING_FOR if key in self._flapping else KINDS[key[0]].clear):
                self.ended[key] = since
                changes.append(('END', self._end(notice, since)))
        return changes

    def _end(self, notice: Notice, at: datetime, *, superseded: bool = False, unresolved: bool = False) -> Notice:
        del self.active[notice.key]
        self._clear.pop(notice.key, None)
        self._flapping.discard(notice.key)
        return replace(notice, ended_at=max(at, notice.started_at), superseded=superseded, unresolved=unresolved)

    def _raise(self, row: Condition, now: datetime) -> list[tuple[str, Notice]]:
        self._clear.pop(row.key, None)
        notice, changes = self.active.get(row.key), []
        if notice is not None and row.since is not None and row.since > notice.started_at:
            changes, notice = [('END', self._end(notice, row.since))], None
        if notice is None:
            if KINDS[row.code].once and row.key in self.told and _within(self.told[row.key], now, ONCE_FOR):
                return changes
            confirm = KINDS[row.code].confirm if row.confirm is None else row.confirm
            if _within(self._seen.setdefault(row.key, now), now, confirm):
                return []
            if now < self._seen[row.key]:
                self._seen[row.key] = now
                return []
            notice = Notice(f'{row.code}:{row.subject}:{now.isoformat()}', row.code, row.subject, row.level, row.position, row.detail, now, now)
            if (
                row.key != ('BACKGROUND_FAULT', 'TRADING')
                and KINDS[row.code].clear
                and row.key in self.ended
                and _within(self.ended[row.key], now, FLAPPING_FOR)
            ):
                self._flapping.add(row.key)
            self.active[row.key], self.told[row.key] = notice, now
            return [*changes, ('START', notice)]
        worse = row.level == URGENT != notice.level
        due = row.level == URGENT and row.code != 'LEDGER_USAGE' and not _within(notice.notified_at, now, REPEAT_EVERY)
        moved = row.position != notice.position
        notice = replace(notice, level=URGENT if worse else notice.level, position=row.position, notified_at=now if worse or due else notice.notified_at)
        self.active[row.key] = notice
        return [('REPEAT', notice)] if worse or due else [('POSITION', notice)] if moved else []


def unobserved(
    day: date, settlement: bool, seen: Iterable[int], after: datetime | None = None, until: datetime | None = None
) -> tuple[tuple[datetime, datetime], ...]:
    """The stretches of the day session of ``day`` without a seen minute, from ``after`` to ``until``."""
    opens, closes = session_open(day), session_end(day, settlement)
    first = 0 if after is None else max(0, -((opens - after) // timedelta(minutes=1)))
    end = closes if until is None else min(closes, until)
    seen = set(seen)
    missing = [index for index in range(first, max(first, (end - opens) // timedelta(minutes=1))) if index not in seen]
    result: list[tuple[datetime, datetime]] = []
    for index in missing:
        start = opens + timedelta(minutes=index)
        if result and result[-1][1] == start:
            result[-1] = result[-1][0], start + timedelta(minutes=1)
        else:
            result.append((start, start + timedelta(minutes=1)))
    return tuple(result)
