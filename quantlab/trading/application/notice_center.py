"""The flow of the notices, the daily summary and the closing points (M12-B). It is told values and writes them down.

Everything of the program reaches it as a ``Snapshot``, a ``DayResults`` or a closing point: it holds nothing that could
send, change or resume anything. ``turn`` runs on the notice thread alone; ``board`` is called by the readers of the screen
and only takes what the last turn has published or what is on disk.

What cannot be written waits in memory and is shown all the same: a full disk is when the owner needs the notices most.
"""

from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from hashlib import sha256
import json
import logging
from typing import Protocol

from quantlab.trading.domain import shadow_events as shadow_rules
from quantlab.trading.domain.notices import INFO, KINDS, NO, UNKNOWN, URGENT, WARNING, YES, Episodes, Notice, Snapshot, Strategy, judge, unobserved
from quantlab.trading.domain.research_strategies import TAIPEI
from quantlab.trading.domain.validation import DomainError

from .codec import dumps, loads
from .notice_contracts import read_reduction
from .errors import ERROR_TABLE
from .notice_contracts import ClosingPoint, DailySummaryView, NoticeBoard, NoticeQuery, NoticeView, SummaryFault, SummaryStrategy
from .shadow_contracts import ShadowView

logger = logging.getLogger(__name__)

KEEP_DAYS = 90
SHOWN = timedelta(hours=24)
MAX_SHOWN = 200
MAX_HISTORY = 500
MAX_WAITING = 5_000
SUMMARY_AT = 14, 30
SUMMARY_DAYS = 14  # how far back a missing or incomplete summary is made up for, in calendar days
_MINUTE = timedelta(minutes=1)


class NoticeStorePort(Protocol):
    def add(self, rows) -> None: ...
    def prune(self, before: date) -> None: ...
    def notices(self, since: datetime | None = None, limit: int = 500) -> tuple[Notice, ...]: ...
    def seen(self, day: date) -> frozenset[int]: ...
    def looked(self, day: date) -> frozenset[int]: ...
    def seen_dates(self) -> tuple[date, ...]: ...
    def last_seen(self) -> tuple[date, int] | None: ...
    def summary(self, day: date) -> tuple[bool, str] | None: ...
    def summary_dates(self) -> dict[date, bool]: ...
    def closes(self) -> list[tuple]: ...
    def revisions(self) -> dict[tuple[str, ...], int]: ...
    def remembered(self) -> dict[str, str]: ...
    def close(self) -> None: ...


@dataclass(frozen=True)
class Fill:
    """An entry or an exit that happened, of the shadow record or of a simulated order."""

    key: str  # the same whenever it is seen again
    code: str
    subject: str
    at: datetime | None = None  # None: when it was seen


@dataclass(frozen=True)
class Close:
    point: ClosingPoint
    model: str = ''  # DS18, ES10 or ES18 when the strategy is one of them
    began: bool = False  # the version began that day, so that its first close is the result of the day


@dataclass(frozen=True)
class ShadowDay:
    """What the shadow record says of one day of one strategy."""

    strategy_id: str
    judged: bool  # with everything known of it; otherwise it is asked again
    model: Decimal | None = None
    shadow: Decimal | None = None
    differences: tuple[str, ...] = ()
    close: ClosingPoint | None = None


def shadow_day(view: ShadowView, status: tuple[str, str] | None, closing_price: Decimal | None, day: date) -> ShadowDay:
    """The results of ``day`` from the comparison of the shadow record, with its classes and its nets (M12-A)."""
    strategy_id = view.strategy_id
    if status is None:
        return ShadowDay(strategy_id, False)
    if any(row.trade_date <= day for row in view.today):
        # A trade that began by then ended on a day not judged yet: neither the result nor the close of this day is known.
        return ShadowDay(strategy_id, False)
    observed, whole = status[0] == 'OBSERVED', status[1] != 'shadow_history_incomplete'
    closed = [row for row in view.comparisons if row.exit_date == day]
    model = None
    if whole and all(row.model_net_pnl is not None or row.model_entry_price is None and row.model_exit_price is None for row in closed):
        model = sum((row.model_net_pnl for row in closed if row.model_net_pnl is not None), Decimal('0'))
    shadow = None
    # One the shadow never made counts as nothing; one it entered and never left has no result.
    unfinished = [row for row in closed if row.shadow_net_pnl is None and (row.shadow_entry_price is not None or row.shadow_exit_price is not None)]
    if observed and not unfinished:
        shadow = sum((row.shadow_net_pnl for row in closed if row.shadow_net_pnl is not None), Decimal('0'))
    results = tuple(row.result for row in view.comparisons if day in (row.trade_date, row.exit_date) and row.result != 'MATCH')
    if not observed and not results:
        results = ('UNOBSERVED',)
    close = _shadow_close(view, day, closing_price) if observed else None
    return ShadowDay(strategy_id, True, model, shadow, results, close)


def _shadow_close(view: ShadowView, day: date, closing_price: Decimal | None) -> ClosingPoint | None:
    """The trades the shadow finished up to that day and the open one at the last stored price; None when that is unknown."""
    realized = unrealized = costs = Decimal('0')
    for row in view.comparisons:
        if row.trade_date > day or row.shadow_entry_price is None:
            continue
        entry = shadow_rules.shadow_fill('ENTER', row.side, row.shadow_entry_price)
        if row.exit_date is not None and row.exit_date <= day:
            if row.result == 'UNOBSERVED' or row.shadow_net_pnl is None or row.shadow_exit_price is None:
                continue  # as in the totals of the record
            leave = shadow_rules.shadow_fill('EXIT', row.side, row.shadow_exit_price)
            gross = (leave - entry) * row.side * shadow_rules.point_value(view.strategy_id) * row.quantity
            realized, costs = realized + row.shadow_net_pnl, costs + gross - row.shadow_net_pnl
        else:
            if row.result == 'UNOBSERVED' or closing_price is None:
                return None
            leave = shadow_rules.shadow_fill('EXIT', row.side, closing_price)
            unrealized += shadow_rules.round_trip_net(view.strategy_id, row.side, entry, leave, row.quantity)
    return ClosingPoint(day, 'SHADOW', view.strategy_id, view.version, realized, unrealized, costs, realized + unrealized)


def _group_correction_advice(judgement):
    # A known reduction adds guidance to the existing urgent interruption.
    # Do not issue a second urgent alert for that same discrepancy.
    if not any(row.code == 'RECONCILE_INTERRUPTED' and row.level == URGENT for row in judgement.raised):
        return judgement
    return replace(
        judgement,
        raised=tuple(replace(row, level=WARNING) if row.code == 'POSITION_MISMATCH' and read_reduction(row.subject) else row for row in judgement.raised),
    )


def _action(notice: Notice) -> str:
    if notice.code == 'POSITION_MISMATCH' and read_reduction(notice.subject):
        return 'CHECK_BROKER_POSITION'
    return KINDS[notice.code].action


def _view(notice: Notice) -> NoticeView:
    entry = ERROR_TABLE.get(notice.detail)
    return NoticeView(
        notice.notice_id,
        notice.level,
        notice.code,
        notice.started_at,
        notice.notified_at,
        notice.ended_at,
        notice.position,
        _action(notice),
        notice.subject,
        notice.detail,
        entry.explanation if entry is not None else '',
        notice.superseded,
        notice.unresolved,
    )


def _utc(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat()


@dataclass
class _Memory:
    """What an earlier look saw. It outlives the program."""

    running: bool = False
    deployed: frozenset[str] | None = None
    position: str | None = None  # None: there never was a ledger
    values: dict[str, str] = field(default_factory=dict)  # as written


class NoticeCenter:
    def __init__(self, store: NoticeStorePort, trading_days: tuple[date, ...]):
        self.store, self.trading_days = store, trading_days
        self.settlements: frozenset[date] = frozenset()  # the days that close at 13:30
        self.fault = ''  # why nothing could be written the last time
        self.checked_at: datetime | None = None
        self._episodes = Episodes()
        self._memory = _Memory()
        self._loaded = False
        self._first_look: datetime | None = None
        self._waiting: list[tuple[str, tuple]] = []  # rows not on disk yet
        self._recent: dict[str, Notice] = {}  # what CURRENT shows
        self._published: tuple[Notice, ...] = ()
        self._missed: tuple[tuple[datetime, datetime], ...] = ()
        self._minutes: set[tuple[date, int]] = set()  # seen by this process
        self._looked: set[tuple[date, int]] = set()
        self._last_seen: tuple[date, int] | None = None
        self._first_day: date | None = None  # nothing is summed up before the program first ran
        self._summaries: dict[date, bool] = {}
        self._written: dict[date, DailySummaryView] = {}  # by this process: shown also when the disk refuses them
        self._closes: dict[tuple[str, str, str, str], Close] = {}
        self._revisions: dict[tuple[str, ...], int] = {}  # the last one of each point, also of those taken back
        self._pruned: date | None = None

    @property
    def position(self) -> str | None:
        """Of the program's own book when it was last known, perhaps before a restart; None when it never had one."""
        return self._memory.position or (None if self._loaded and self.fault != 'notice_store_damaged' else UNKNOWN)

    # ---- The notice thread.

    def turn(self, facts: Snapshot, fills: tuple[Fill, ...] = (), closes: tuple[Close, ...] = (), revoked: tuple[tuple, ...] = ()) -> None:
        now = facts.now.astimezone(timezone.utc)
        facts = replace(facts, now=now)
        if facts.settlements is not None:
            self.settlements = facts.settlements
        self._first_look = self._first_look or now
        self._load(facts)
        resumed = facts.resumed_at is not None and self.checked_at is not None and facts.resumed_at > self.checked_at
        judgement = judge(facts, was_running=self._memory.running or resumed, deployed=self._memory.deployed)
        for change, notice in self._episodes.step(_group_correction_advice(judgement), now, self._session_over):
            self._changed(change, notice, now)
        self._disabled(facts, now)
        for fill in fills:
            position = NO if fill.code.startswith('SHADOW') else YES if fill.code.endswith('ENTRY') else facts.position
            self._event(fill.key, fill.code, fill.subject, fill.at or now, position)
        self._remember(facts)
        self._mark_minute(facts)
        self._add_closes(closes, revoked, now)
        self._write(now)
        self._publish(now)
        self.checked_at = now

    def _load(self, facts: Snapshot) -> None:
        if self._loaded:
            return
        try:
            known = self.store.notices(facts.now - SHOWN, limit=100_000)
            values, last, dates = self.store.remembered(), self.store.last_seen(), self.store.seen_dates()
            summaries, closes, revisions = self.store.summary_dates(), self.store.closes(), self.store.revisions()
        except DomainError as error:
            self._failed(error)  # meanwhile the notices go on without what earlier runs wrote
            self._loaded = error.code == 'notice_store_damaged'  # that is out of reach for good
            return
        self._loaded, self.fault = True, ''
        former = Episodes.of(known)
        for key, notice in self._episodes.active.items():  # told again while the file did not answer: the former one goes on in it
            if key in former.active:
                self._changed('REPLACED', replace(former.active[key], ended_at=notice.started_at, superseded=True), notice.started_at)
        self._episodes.active, self._episodes.ended = {**former.active, **self._episodes.active}, {**former.ended, **self._episodes.ended}
        self._episodes.told = {**former.told, **self._episodes.told}
        self._recent = {**{row.notice_id: row for row in known}, **self._recent}
        deployed = json.loads(values['deployed']) if 'deployed' in values else None
        self._memory = _Memory(values.get('running') == '1', None if deployed is None else frozenset(deployed), values.get('position'), values)
        self._summaries, self._last_seen = {**summaries, **self._summaries}, last
        self._first_day = min((day for day in (*dates[:1], self._first_day) if day is not None), default=None)
        self._revisions = {**revisions, **self._revisions}
        for row in closes:
            point = ClosingPoint(date.fromisoformat(row[0]), *row[1:4], *(Decimal(value) for value in row[4:8]), row[10])
            self._closes.setdefault(tuple(row[:4]), Close(point, row[8], bool(row[9])))
        if last is not None:
            self._missed = self._gaps(last, self._first_look)
            if self._missed:
                self._event('unobserved:' + _utc(self._missed[0][0]), 'UNOBSERVED_SESSIONS', '', facts.now, UNKNOWN)

    def _gaps(self, last: tuple[date, int], now: datetime) -> tuple[tuple[datetime, datetime], ...]:
        after = shadow_rules.session_open(last[0]) + (last[1] + 1) * _MINUTE
        today = now.astimezone(TAIPEI).date()
        days = [day for day in self.trading_days if last[0] <= day <= today][-KEEP_DAYS:]
        return tuple(gap for day in days for gap in unobserved(day, day in self.settlements, (), after, now))

    def _session_over(self, started: datetime) -> datetime | None:
        """When the session of that moment closed, or when this program was last open in it."""
        day = started.astimezone(TAIPEI).date()
        end = shadow_rules.session_end(day, day in self.settlements)
        if self.checked_at is not None and self.checked_at >= end or (self._first_look or started) <= started:
            return end
        if (self._first_look or started) < end:
            return end  # opened again in the same session: it goes on
        try:
            minutes = self.store.looked(day)
        except DomainError:
            return end
        return min(end, shadow_rules.session_open(day) + (max(minutes) + 1) * _MINUTE) if minutes else end

    def _changed(self, change: str, notice: Notice, now: datetime) -> None:
        self._recent[notice.notice_id] = notice
        if change == 'START':
            self._waiting.append(('notice', self._row(notice)))
        else:
            at = notice.ended_at if notice.ended_at is not None else now
            self._waiting.append(('mark', (notice.notice_id, change, _utc(at), notice.level, notice.position)))

    @staticmethod
    def _row(notice: Notice) -> tuple:
        return notice.notice_id, notice.code, notice.subject, notice.level, notice.position, notice.detail, _utc(notice.started_at)

    def _event(self, key: str, code: str, subject: str, at: datetime, position: str) -> None:
        notice_id = sha256(key.encode()).hexdigest()[:32]
        if notice_id in self._recent:
            return
        at = at.astimezone(timezone.utc)
        notice = Notice(notice_id, code, subject, KINDS[code].level, position, '', at, at, at)
        self._recent[notice_id] = notice
        self._waiting += [('notice', self._row(notice)), ('mark', (notice_id, 'END', _utc(at), notice.level, position))]

    def _disabled(self, facts: Snapshot, now: datetime) -> None:
        for row in facts.strategies or ():
            if row.state == 'DISABLED' and self._memory.deployed is not None and row.key in self._memory.deployed:
                self._event(f'disabled:{row.key}:{_utc(now)}', 'STRATEGY_DISABLED', row.name, now, facts.position)

    def _remember(self, facts: Snapshot) -> None:
        if not self._loaded:
            return  # it would hide what an earlier run remembered
        memory = self._memory
        if facts.automatic:
            memory.running = facts.automatic == 'RUNNING'
        if facts.strategies is not None:
            memory.deployed = self._deployed(facts.strategies, memory.deployed)
        if facts.strategies is not None:  # with the ledger open: not the guess of a program just started
            memory.position = facts.position
        values = {'running': str(int(memory.running))}
        if memory.position is not None:
            values['position'] = memory.position
        if memory.deployed is not None:
            values['deployed'] = json.dumps(sorted(memory.deployed))
        for name, value in values.items():
            if memory.values.get(name) != value:
                memory.values[name] = value
                self._waiting.append(('remembered', (name, value)))

    @staticmethod
    def _deployed(strategies: tuple[Strategy, ...], before: frozenset[str] | None) -> frozenset[str]:
        """A strategy whose evidence expired was active: it is remembered until it has been researched again."""
        return frozenset(row.key for row in strategies if row.state == 'ACTIVE' or row.evidence_expired and (before is None or row.key in before))

    def _mark_minute(self, facts: Snapshot) -> None:
        if not facts.in_session:
            return
        day = facts.now.astimezone(TAIPEI).date()
        seen = day, (facts.now - shadow_rules.session_open(day)) // _MINUTE
        if seen not in self._looked:
            self._looked.add(seen)
            self._waiting.append(('looked', (day.isoformat(), seen[1])))
        if facts.market_connected and seen not in self._minutes:
            self._minutes.add(seen)
            self._first_day = self._first_day or day
            self._waiting.append(('seen', (day.isoformat(), seen[1])))

    def _add_closes(self, closes: tuple[Close, ...], revoked: tuple[tuple[str, str, str, str], ...], now: datetime) -> None:
        for close in closes:
            point = close.point
            key = point.trade_date.isoformat(), point.source, point.strategy_id, point.version
            former = self._closes.get(key)
            if key in revoked or former is not None and replace(former.point, revision=0) == replace(point, revision=0):
                continue
            if former is not None:  # more is known of that day now; both values stay on file
                logger.warning('closing point of %s corrected (%s)', point.trade_date, point.source)
            self._revisions[key] = revision = self._revisions.get(key, -1) + 1
            close = replace(close, point=replace(point, revision=revision))
            self._closes = {**self._closes, key: close}  # readers of the screen iterate over it
            values = (str(value) for value in (point.realized, point.unrealized, point.costs, point.equity))
            self._waiting.append(('close', (*key, *values, close.model, int(close.began), revision, _utc(now))))
        for key in revoked:
            if key in self._closes:
                self._waiting.append(('revoked', (*key, self._closes[key].point.revision)))
                self._closes = {other: close for other, close in self._closes.items() if other != key}

    def _write(self, now: datetime) -> None:
        today = now.astimezone(TAIPEI).date()
        try:
            if self._waiting:
                self.store.add(self._waiting)
                self._waiting = []
            if self._pruned != today:
                self.store.prune(today - timedelta(days=KEEP_DAYS))
                self._pruned = today
            self.fault = ''
        except DomainError as error:
            self._failed(error)
            self._waiting = self._waiting[-MAX_WAITING:]

    def _failed(self, error: DomainError) -> None:
        if error.code != self.fault:
            logger.error('notices not saved (%s)', error.code)
        self.fault = error.code

    def _publish(self, now: datetime) -> None:
        for key, row in tuple(self._recent.items()):
            if row.ended_at is not None and now - row.ended_at > SHOWN:
                del self._recent[key]
        self._recent.update((row.notice_id, row) for row in self._episodes.active.values())
        rows = sorted(self._recent.values(), key=lambda row: (row.ended_at is None, row.notified_at), reverse=True)[:MAX_SHOWN]
        self._published = tuple(sorted(rows, key=lambda row: row.started_at, reverse=True))

    # ---- The daily summary.

    def due_days(self, now: datetime) -> tuple[tuple[date, bool], ...]:
        """(day, whether it is written even when the stored minutes are not complete), the oldest first."""
        if not self._loaded or self._first_day is None:
            return ()
        local = now.astimezone(TAIPEI)
        result = []
        for day in self.trading_days:
            if not max(self._first_day, local.date() - timedelta(days=SUMMARY_DAYS)) <= day <= local.date() or self._summaries.get(day):
                continue
            if now < shadow_rules.session_end(day, day in self.settlements):
                continue
            late = day < local.date() or (local.hour, local.minute) >= SUMMARY_AT
            result.append((day, late and day not in self._summaries))
        return tuple(result)

    def add_shadow_closes(self, rows: tuple[ShadowDay, ...], now: datetime) -> None:
        self._add_closes(tuple(Close(row.close, row.strategy_id) for row in rows if row.close is not None), (), now)

    def add_day(self, day: date, rows: tuple[ShadowDay, ...], now: datetime, *, late: bool, deployed: bool = False) -> bool:
        """Write the summary of a day, or not yet."""
        complete = all(row.judged for row in rows)
        if not complete and not late:
            return False
        self.add_shadow_closes(rows, now)
        try:
            seen = self.store.seen(day)
        except DomainError:
            seen = frozenset()  # of an earlier run; what this one saw is known
        seen |= {minute for other, minute in self._minutes if other == day}
        summary = DailySummaryView(
            day,
            complete,
            now.astimezone(timezone.utc),
            tuple(SummaryStrategy(row.strategy_id, row.model, row.shadow) for row in rows),
            tuple((row.strategy_id, result) for row in rows for result in row.differences),
            (),
            unobserved(day, day in self.settlements, seen),
            self._tomorrow(day, now, deployed),
        )
        self._summaries[day], self._written[day] = complete, summary
        self._waiting.append(('summary', (day.isoformat(), int(complete), dumps(summary))))
        code = 'SUMMARY_READY' if complete else 'SUMMARY_PARTIAL'
        self._event(f'{code}:{day}', code, day.isoformat(), now, NO)
        self._write(now)
        self._publish(now)
        return True

    def _simulated(self, day: date) -> dict[str, Decimal | None]:
        """The closing points of the day less those of the trading day before; without one of them the result is unknown."""
        before = max((other for other in self.trading_days if other < day), default=None)
        points = {
            (close.point.trade_date, close.point.strategy_id, close.point.version): close
            for close in self._closes.values()
            if close.point.source == 'BROKER_SIMULATION' and close.point.trade_date in (before, day)
        }
        results: dict[str, Decimal | None] = {}
        for (when, *version), close in points.items():
            today, former = points.get((day, *version)), points.get((before, *version))
            if when != day and today is not None:
                continue  # counted with the point of the day
            start = Decimal('0') if close.began and when == day else former.point.equity if former is not None else None
            value = None if today is None or start is None else today.point.equity - start
            name = close.model or close.point.strategy_id
            total = results.get(name, Decimal('0'))
            results[name] = None if value is None or total is None else total + value
        return results

    def _tomorrow(self, day: date, now: datetime, deployed: bool) -> tuple[str, ...]:
        """What still needs the owner; of an earlier day nothing can be said any more."""
        if day != now.astimezone(TAIPEI).date():
            return ()
        actions = [_action(row) for row in self._episodes.active.values() if row.level != INFO]
        return tuple(dict.fromkeys((*actions, *(('PREPARE_AND_RESUME',) if deployed else ()))))

    # ---- What the screen shows; called on the threads of its readers.

    def board(self, query: NoticeQuery, state: str, code: str = '') -> NoticeBoard:
        if state == 'RECORDING' and self.fault:
            state, code = 'UNSAVED', self.fault
        board = NoticeBoard(state, code, checked_at=self.checked_at, unobserved=self._missed)
        if query.kind == 'CURRENT':
            return replace(board, notices=tuple(_view(row) for row in self._published))
        if query.kind == 'CLOSES':
            return replace(
                board,
                closes=tuple(
                    sorted((close.point for close in self._closes.values()), key=lambda row: (row.source, row.strategy_id, row.version, row.trade_date))
                ),
            )
        try:
            if query.kind == 'HISTORY':
                # What is not on disk yet belongs to it as well.
                rows = {row.notice_id: row for row in (*self.store.notices(limit=MAX_HISTORY), *self._published)}
                return replace(board, notices=tuple(_view(row) for row in sorted(rows.values(), key=lambda row: row.started_at, reverse=True)[:MAX_HISTORY]))
            dates = tuple(sorted({*self.store.summary_dates(), *self._written}, reverse=True))
            day = query.trade_date or (dates[0] if dates else None)
            summary = self._written.get(day)
            if summary is None and day is not None:
                found = self.store.summary(day)
                summary = loads(found[1]) if found is not None else None
            earlier = self.store.notices(limit=100_000)
            return replace(board, summary=self._with_faults(summary, earlier) if summary is not None else None, summary_dates=dates)
        except DomainError as error:
            board = replace(board, state='UNSAVED', code=error.code)
            if query.kind == 'HISTORY':
                return replace(board, notices=tuple(_view(row) for row in self._published))
            dates = tuple(sorted(self._written, reverse=True))
            summary = self._written.get(query.trade_date or (dates[0] if dates else None))
            return replace(board, summary=self._with_faults(summary, ()) if summary is not None else None, summary_dates=dates)

    def _with_faults(self, summary: DailySummaryView, earlier: tuple[Notice, ...]) -> DailySummaryView:
        """What may still change after the summary was written, as it is known now: the simulated results and the faults."""
        day = summary.trade_date
        start = datetime.combine(day, datetime.min.time(), TAIPEI)
        rows = {row.notice_id: row for row in (*earlier, *self._published)}.values()
        try:
            looked = self.store.looked(day)
        except DomainError:
            looked = frozenset()
        looked |= {minute for other, minute in tuple(self._looked) if other == day}
        faults = [
            self._fault(row, day, looked)
            for row in rows
            if row.level != INFO and row.started_at < start + timedelta(days=1) and (row.ended_at is None or row.ended_at >= start)
        ]
        results = self._simulated(day)
        strategies = tuple(replace(row, simulated_net_pnl=results.pop(row.strategy_id, None)) for row in summary.strategies)
        strategies += tuple(SummaryStrategy(name, simulated_net_pnl=value) for name, value in sorted(results.items()))
        return replace(summary, strategies=strategies, faults=tuple(sorted(faults, key=lambda row: row.started_at)[:MAX_HISTORY]))

    def _fault(self, row: Notice, day: date, looked: frozenset[int]) -> SummaryFault:
        """How long it lasted within the session of that day, as far as somebody watched; outside of it, how long it lasted."""
        opens, closes = shadow_rules.session_open(day), shadow_rules.session_end(day, day in self.settlements)
        now = self.checked_at or closes
        end = row.ended_at or now
        lasting = row.ended_at is None and now < closes
        if end <= opens or row.started_at >= closes:
            return SummaryFault(row.code, row.started_at, None if row.ended_at is None else int((end - row.started_at).total_seconds()), row.subject)
        first, last = max(opens, row.started_at), min(closes, end)
        watched = timedelta(0)
        for minute in looked:
            begins = opens + minute * _MINUTE
            watched += max(timedelta(0), min(last, begins + _MINUTE) - max(first, begins))
        unresolved = row.unresolved or row.ended_at is None and not lasting or row.ended_at is not None and row.ended_at > closes
        return SummaryFault(row.code, row.started_at, None if lasting else int(watched.total_seconds()), row.subject, unresolved)
