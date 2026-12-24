"""The flow of the shadow record (M12-A). It watches, decides like the model and writes; it can order nothing.

The market thread only hands ticks and finished minutes over (``offer_*``, never waiting). Everything else runs on the
shadow's own thread, one ``step`` at a time.

A decision is what the model reports for the minutes known live:

* the close of a minute: replayed with one flat minute after it, the model shows what it does at the next open;
* a stop: the forming minute has reached it, and the replay with that minute confirms it;
* the open of ES10/ES18: decided by the close of the day before.

The price recorded is the first trade received once the decision was made. A day is observed only when every minute the
stored bars have was seen complete and they have every minute that was seen; otherwise the whole day is unobserved, with the
reason, and nothing is filled in later.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import date, datetime, time, timedelta
from decimal import Decimal
import logging
from queue import Empty, Full, Queue
from typing import Protocol

from quantlab.trading.domain import shadow_events as rules
from quantlab.trading.domain.live_bars import LiveBar
from quantlab.trading.domain.research_strategies import FORCED_MINUTES_TO_CLOSE, TAIPEI, SessionSet
from quantlab.trading.domain.ticks import Tick
from quantlab.trading.domain.validation import DomainError

from .shadow_contracts import SHADOW_STRATEGIES, ShadowComparison, ShadowMinuteDifference, ShadowQuery, ShadowView

logger = logging.getLogger(__name__)

QUEUE_LIMIT = 20_000
ROWS = 20
EXPORT_ROWS = 2_000
FINALIZE_AFTER = timedelta(minutes=10)
_PRELOAD_FROM = time(8, 0)  # the history is read before the open, so that the first trade does not wait for it
_PRELOAD_EVERY = timedelta(minutes=1)  # between attempts while it is not ready
_CHECK_EVERY = timedelta(seconds=5)
_IDLE_FINALIZE_EVERY = timedelta(seconds=30)
_SESSION_GUARD = time(8, 40), time(13, 50)  # no heavy work while decisions are due
_ALL = '*'
_NOT_CONNECTED = 'market_data_not_connected'
_CLOCK_BEHIND = 'tick_clock_behind'  # the code of trades refused because the clock of this computer is too far behind
_INCOMPLETE_BEFORE = ('shadow_previous_day_missing', 'shadow_previous_day_incomplete')
_RECORD_FAILURES = ('journal_failed', 'shadow_store_damaged', 'shadow_failed')


class ShadowStorePort(Protocol):
    @property
    def exists(self) -> bool: ...
    def add_minute(self, day: date, index: int, bar: LiveBar, incomplete: bool) -> None: ...
    def minutes(self, day: date) -> dict: ...
    def add_version(self, day: date, strategy_id: str, version: str) -> None: ...
    def since(self, strategy_id: str, version: str) -> date | None: ...
    def add_note(self, day: date, strategy_id: str, code: str) -> None: ...
    def notes(self, day: date) -> list: ...
    def add_decision(self, decision: rules.ShadowDecision) -> None: ...
    def decisions(self, strategy_id: str, version: str, day: date | None = None) -> tuple: ...
    def finalize(self, day: date, strategy_id: str, version: str, status: str, code: str, events, history) -> None: ...
    def days(self, strategy_id: str, version: str) -> dict: ...
    def model_events(self, strategy_id: str, version: str) -> tuple: ...
    def history_minutes(self, day: date) -> dict: ...
    def add_history(self, day: date, digest: str) -> None: ...
    def history_used(self, day: date) -> str | None: ...
    def recorded_dates(self) -> tuple: ...
    def close(self) -> None: ...


def _key(event: rules.ShadowEvent) -> tuple[str, str, date]:
    return event.action, event.leg, event.entry_date


@dataclass(frozen=True)
class _Pending:
    """A decision waiting for the first trade after it."""

    strategy_id: str
    key: tuple[str, str, date]
    decision_minute: int
    decided_at: datetime
    trigger_at: datetime  # what called for it: the close of the minute, or the trade at the stop


@dataclass(frozen=True)
class _History:
    """The closed sessions before a day, as the bar store had them at this revision."""

    day: date
    revision: int
    sessions: SessionSet


@dataclass
class _Day:
    date: date
    settlement: bool
    settlement_days: frozenset[date]
    recorded: dict[str, set] = field(default_factory=lambda: {key: set() for key in SHADOW_STRATEGIES})
    broken: dict[str, str] = field(default_factory=dict)  # strategy or '*' -> why no more is decided today
    bars: list[LiveBar] = field(default_factory=list)  # the finished minutes
    forming: LiveBar | None = None
    pending: list[_Pending] = field(default_factory=list)
    replays: dict[str, tuple[int, rules.Replay]] = field(default_factory=dict)  # the last one and its minute
    checked: dict[str, tuple] = field(default_factory=dict)  # the extremes a stop was last asked about
    history: SessionSet | None = None

    def broken_for(self, strategy_id: str) -> str:
        return self.broken.get(_ALL) or self.broken.get(strategy_id, '')


class ShadowRecorder:
    def __init__(
        self,
        store: ShadowStorePort,
        bars,  # read, missing_ranges, history_downloaded and revision, as the K-line store has them
        *,
        settlement_days: Callable[[], frozenset[date]],
        history_sessions: Callable[[date], SessionSet],  # the closed day sessions before that date
        previous_trading_day: Callable[[date], date],
        history_pending: Callable[[], bool],
        ask_again: Callable[[date], None],  # for the download of a day that lacks minutes; it may come or not
        subscription: Callable[[], str],  # why the futures contract is not being received, or ''
        now: Callable[[], datetime],
        commit: str = '',
    ):
        self.store, self.bars = store, bars
        self.settlement_days, self.history_sessions, self.history_pending = settlement_days, history_sessions, history_pending
        self.previous_trading_day = previous_trading_day
        self._preloaded: _History | None = None
        self._preload_at: datetime | None = None
        self.ask_again = ask_again
        self._asked: date | None = None  # the last day asked for
        self.subscription, self.now, self.commit = subscription, now, commit
        self.queue: Queue = Queue(QUEUE_LIMIT)
        self.fault = ''  # why nothing could be written the last time
        self.updated_at: datetime | None = None
        # The minutes in which something found the queue full. All of them: a thread stuck since the night also misses the day.
        self._overflow: set[datetime] = set()
        self._day: _Day | None = None
        self._unwritten: list[tuple[date, str, str]] = []
        self._check_at: datetime | None = None
        self._finalize_at: datetime | None = None
        self._received = False  # the subscription was held at least once by this process
        self._no_session: set[date] = set()
        self._noted: set[tuple[date, str, str]] = set()

    # ---- Called on the market thread, under its lock: only hand over.

    def offer_tick(self, tick: Tick, bars: tuple[LiveBar, ...]) -> None:
        if tick.instrument_id == rules.INSTRUMENT_ID:
            self._offer(('tick', tick, bars))

    def offer_bars(self, instrument_id: str, bars: tuple[LiveBar, ...], now: datetime, trade_date: date) -> None:
        if instrument_id == rules.INSTRUMENT_ID:
            self._offer(('bars', bars, now))

    def offer_late(self, tick: Tick) -> None:
        """A trade whose minute was over already: that minute, already taken as complete, lacks it."""
        if tick.instrument_id == rules.INSTRUMENT_ID:
            self._offer(('late', tick))

    def offer_loss(self, code: str, first: datetime, last: datetime) -> None:
        """Trades that never became ticks. Their minutes lack them anyway; only a wrong clock is worth its own words."""
        if code == _CLOCK_BEHIND:
            self._offer(('refused', first, last))

    def offer_note(self, code: str) -> None:
        self._offer(('note', code))

    def wake(self) -> None:
        self._offer(None)

    def _offer(self, item) -> None:
        try:
            self.queue.put_nowait(item)
        except Full:
            self._overflow.add(self.now().replace(second=0, microsecond=0))

    # ---- The shadow's own thread.

    def step(self, timeout: float = 0.0) -> bool:
        """Handle one thing handed over; False when there was none."""
        while self._overflow:
            full = self._overflow.pop().astimezone(TAIPEI)
            if self._in_session(full):  # the night's trades are not of the record's day
                self._break('shadow_queue_overflow', at=full)
        try:
            item = self.queue.get(timeout=timeout) if timeout else self.queue.get_nowait()
        except Empty:
            return False
        if item is None:
            return True
        if item[0] == 'tick':
            self._tick(item[1], item[2])
        elif item[0] == 'bars':
            self._closed(item[1], item[2])
        elif item[0] == 'late':
            self._late(item[1])
        elif item[0] == 'refused':
            for at in item[1:]:
                if self._in_session(at.astimezone(TAIPEI)):
                    self._break('shadow_clock_behind', at=at)
        elif self._in_session(self.now().astimezone(TAIPEI)):
            self._break(item[1])  # a disconnection after the close takes nothing from the day
        return True

    def failed(self, error: BaseException) -> None:
        """The thread's last resort: say so on the screen, give up on today and go on."""
        code = error.code if isinstance(error, DomainError) and error.code else 'shadow_failed'
        if code != self.fault:
            logger.error('shadow record failed (%s, %s)', code, type(error).__name__)
        self.fault = code
        if self._in_session(self.now().astimezone(TAIPEI)):  # a fault while judging does not take today's record
            self._break(code)

    def periodic(self) -> None:
        now = self.now()
        if self._check_at is not None and now < self._check_at:
            return
        self._check_at = now + _CHECK_EVERY
        self._flush_notes()
        local = now.astimezone(TAIPEI)
        if local.weekday() < 5 and _PRELOAD_FROM <= local.time() < rules.session_open(local.date()).time():
            self._preload(local.date(), now)
        if self._in_session(local):
            code = self.subscription()
            if not code:
                self._received = True
            elif self._received or code != _NOT_CONNECTED:
                self._break(code)
        if local.weekday() < 5 and _SESSION_GUARD[0] <= local.time() < _SESSION_GUARD[1]:
            return
        if self._finalize_at is None or now >= self._finalize_at:
            self._finalize_at = now + _IDLE_FINALIZE_EVERY  # also when it fails
            if self._finalize_one(now):
                self._finalize_at = now  # the next day of a backlog

    def _in_session(self, local: datetime) -> bool:
        day = local.date()
        return local.weekday() < 5 and rules.session_open(day) <= local < rules.session_end(day, day in self.settlement_days())

    def _break(self, code: str, strategy_id: str = _ALL, at: datetime | None = None) -> None:
        """No more decisions of the day of ``at`` (now). Outside a day session there is nothing to give up."""
        local = (at or self.now()).astimezone(TAIPEI)
        day = local.date()
        state = self._day if self._day is not None and self._day.date == day else None
        if state is not None:
            if strategy_id in state.broken:
                return
            state.broken[strategy_id] = code
        elif not self._in_session(local) or (day, strategy_id, code) in self._noted:
            return
        self._noted.add((day, strategy_id, code))
        self._note(day, strategy_id, code)

    def _register(self, day: date) -> None:
        for strategy_id in SHADOW_STRATEGIES:
            self._write(self.store.add_version, day, strategy_id, rules.strategy_version(strategy_id))

    def _note(self, day: date, strategy_id: str, code: str) -> None:
        try:
            self._register(day)
            self._write(self.store.add_note, day, strategy_id, code)
        except DomainError as error:
            self.fault = error.code
            if (day, strategy_id, code) not in self._unwritten:
                self._unwritten.append((day, strategy_id, code))

    def _flush_notes(self) -> None:
        unwritten, self._unwritten = self._unwritten, []
        for row in unwritten:
            self._note(*row)

    def _write(self, operation, *values) -> None:
        operation(*values)
        self.fault = ''
        self.updated_at = self.now()

    # ---- Live minutes.

    def _start_day(self, day: date, settlement_days: frozenset[date]) -> _Day:
        state = _Day(day, day in settlement_days, settlement_days)
        self._register(day)
        for strategy_id, code in self.store.notes(day):  # an earlier run of the program gave up on this day
            state.broken.setdefault(strategy_id, code)
        for strategy_id in SHADOW_STRATEGIES:
            state.recorded[strategy_id] = {_key(row.event) for row in self.store.decisions(strategy_id, rules.strategy_version(strategy_id), day)}
        self._day = state
        return state

    def _history(self, day: date) -> tuple[_History | None, str]:
        """The closed sessions before ``day`` for the daily models, or why they cannot be asked."""
        if self.history_pending():
            return None, 'shadow_history_pending'
        try:
            revision = self.bars.revision  # before the read: a write in between makes it old
            sessions = self.history_sessions(day)
            code = self._history_gap(day, sessions)
        except (DomainError, OSError) as error:
            known = isinstance(error, DomainError) and error.code != 'official_stock_invalid'  # how the revision reports a database error
            return None, error.code if known else 'kline_store_unavailable'
        return (None, code) if code else (_History(day, revision, sessions), '')

    def _history_gap(self, day: date, sessions: SessionSet) -> str:
        """The models decide by the close of the day before. Most of that day is enough for the model to take it as a
        session, but not for its close to be the close: it has to be downloaded to its end."""
        previous, settlement_days = self.previous_trading_day(day), self.settlement_days()
        code = rules.history_gap(sessions, previous)
        if code:
            return code
        official = self._official(previous, settlement_days)
        # A last minute without a trade looks like one that is missing; only a shadow that saw all of that day can tell.
        ended = bool(official) and (rules.reaches_the_close(official, settlement_days) or self._observed(previous))
        return '' if ended and self._whole(previous, official, settlement_days) else 'shadow_previous_day_incomplete'

    def _observed(self, day: date) -> bool:
        return self.store.days('DS18', rules.strategy_version('DS18')).get(day, ('', ''))[0] == 'OBSERVED'

    def _still_valid(self, history: _History | None, day: date) -> bool:
        """Any write to the bar store counts: reading a year again takes a second, before the open or at its first trade."""
        try:
            return history is not None and history.day == day and history.revision == self.bars.revision
        except (DomainError, OSError):
            return False

    def _preload(self, day: date, now: datetime) -> None:
        if self._preload_at is not None and now < self._preload_at:
            return
        self._preload_at = now + _PRELOAD_EVERY
        if self._still_valid(self._preloaded, day):
            return
        self._preloaded, code = self._history(day)
        previous = self.previous_trading_day(day)
        if code in _INCOMPLETE_BEFORE and self._asked != previous:
            self._asked = previous
            self.ask_again(previous)

    def _load_history(self, state: _Day) -> None:
        history, code = self._preloaded, ''
        if not self._still_valid(history, state.date):
            history, code = self._history(state.date)
        if history is not None:
            digest = rules.history_digest(history.sessions)
            self._write(self.store.add_history, state.date, digest)
            if self.store.history_used(state.date) == digest:
                state.history = history.sessions
                return
            code = 'shadow_history_changed'  # an earlier run of the program decided this open with another one
        for strategy_id in SHADOW_STRATEGIES:
            if strategy_id != 'DS18':
                self._break(code, strategy_id)

    def _late(self, tick: Tick) -> None:
        if tick.session == 'DAY' and self._in_session(tick.source_at.astimezone(TAIPEI)):
            self._break('shadow_minute_incomplete', at=tick.source_at)  # also when it arrives after the close

    def _tick(self, tick: Tick, bars: tuple[LiveBar, ...]) -> None:
        bar = bars[-1]
        if bar.session != 'DAY':
            return
        settlement_days = self._day.settlement_days if self._day is not None and self._day.date == bar.trade_date else self.settlement_days()
        index = rules.minute_index(bar, settlement_days)
        state = self._day
        if index is None:
            # The closing match is stamped with the end of the session: it belongs to no minute, but the last one is over.
            if state is not None and state.forming is not None and state.date == bar.trade_date and state.forming.end <= bar.start:
                self._finish(state, bars[:-1])
            return
        if state is None or state.date != bar.trade_date:
            if state is not None and bar.trade_date < state.date:
                return
            state = self._start_day(bar.trade_date, settlement_days)
            if index != 0:
                self._break('shadow_late_start')
            if not state.broken_for('ES10') or not state.broken_for('ES18'):
                self._load_history(state)
        forming = state.forming
        if forming is not None and bar.start < forming.start:
            return
        if forming is None and state.bars and bar.start <= state.bars[-1].start:
            return
        waiting = tuple(state.pending)  # decided before this trade arrived; it may be the first one after them
        if forming is not None and bar.start != forming.start:
            self._finish(state, bars[:-1])
        state.forming = bar
        if bar.incomplete:
            self._break('shadow_minute_incomplete')
        self._replay_forming(state, index, tick)
        self._resolve(state, waiting, tick)

    def _closed(self, live: tuple[LiveBar, ...], now: datetime) -> None:
        state = self._day
        if state is not None and state.forming is not None and state.forming.end <= now:
            self._finish(state, live)

    def _finish(self, state: _Day, live: tuple[LiveBar, ...]) -> None:
        """The forming minute is over. The market keeps only complete minutes, so one it did not keep was not complete."""
        bar, state.forming = state.forming, None
        complete = not bar.incomplete and any(other.start == bar.start and not other.incomplete for other in reversed(live))
        index = rules.minute_index(bar, state.settlement_days)
        self._write(self.store.add_minute, state.date, index, bar, not complete)
        state.bars.append(replace(bar, final=True, incomplete=not complete))
        if complete:
            self._decide_at_close(state, index)
        else:
            self._break('shadow_minute_incomplete')

    def _replay(self, state: _Day, strategy_id: str, bars: list[LiveBar]) -> rules.Replay:
        return rules.replay(strategy_id, state.history, bars, state.settlement_days, state.date)

    def _known(self, state: _Day, strategy_id: str, event: rules.ShadowEvent) -> bool:
        key = _key(event)
        return key in state.recorded[strategy_id] or any(row.strategy_id == strategy_id and row.key == key for row in state.pending)

    def _decide_at_close(self, state: _Day, index: int) -> None:
        """What the model does at the next open, as far as the closed minutes already decide it."""
        length = rules.session_minutes(state.settlement)
        if index + 1 >= length:
            return
        for strategy_id in SHADOW_STRATEGIES:
            if state.broken_for(strategy_id):
                continue
            if strategy_id != 'DS18':
                # The daily models decide at the open from the day before; inside a day only a settlement closes them.
                known = state.replays.get(strategy_id)
                if not (state.settlement and length - (index + 1) <= FORCED_MINUTES_TO_CLOSE and known and known[1].position):
                    continue
            last = state.bars[-1]
            for event in self._replay(state, strategy_id, [*state.bars, rules.following_minute(last)]).events:
                at_open = event.action == 'ENTER' and strategy_id == 'DS18' or event.reason in rules.AT_OPEN_REASONS
                if at_open and event.minute == index + 1 and event.trade_date == state.date and not self._known(state, strategy_id, event):
                    state.pending.append(_Pending(strategy_id, _key(event), index, self.now(), last.end))

    def _replay_forming(self, state: _Day, index: int, tick: Tick) -> None:
        bar = state.forming
        for strategy_id in SHADOW_STRATEGIES:
            known = state.replays.get(strategy_id)
            broken = state.broken_for(strategy_id)
            waiting = any(row.strategy_id == strategy_id for row in state.pending)
            wanted = waiting and (known is None or known[0] != index)
            if not broken:
                # DS18 is cheap enough for every minute; the daily models take a quarter second and are asked at the open.
                wanted = wanted or known is None or strategy_id == 'DS18' and known[0] != index
                position = known[1].position if known else None
                extremes = (index, bar.low, bar.high)
                if position is not None and rules.touched(position, bar) and state.checked.get(strategy_id) != extremes:
                    state.checked[strategy_id] = extremes
                    wanted = True
            if not wanted or strategy_id != 'DS18' and state.history is None:
                continue
            result = self._replay(state, strategy_id, [*state.bars, bar])
            state.replays[strategy_id] = index, result
            if not broken:
                self._take(state, strategy_id, result, index, tick)

    def _take(self, state: _Day, strategy_id: str, result: rules.Replay, index: int, tick: Tick) -> None:
        """What the replay newly shows in the forming minute. Earlier minutes are never filled in."""
        for event in result.events:
            if event.trade_date != state.date or event.minute != index or self._known(state, strategy_id, event):
                continue
            stop = event.reason in rules.STOP_REASONS
            if strategy_id != 'DS18' and index == 0 and not stop:
                # Decided by yesterday's close, so this first trade is already the first one after the decision.
                self._record(state, strategy_id, event, -1, tick, rules.session_open(state.date))
            else:
                state.pending.append(_Pending(strategy_id, _key(event), index if stop else index - 1, self.now(), tick.source_at))

    def _resolve(self, state: _Day, waiting: tuple[_Pending, ...], tick: Tick) -> None:
        for row in waiting:
            known = state.replays.get(row.strategy_id)
            if tick.received_at < row.decided_at or known is None:
                continue
            event = next((event for event in known[1].events if _key(event) == row.key and event.trade_date == state.date), None)
            if event is not None:
                state.pending.remove(row)
                self._record(state, row.strategy_id, event, row.decision_minute, tick, row.trigger_at)
            elif known[0] > row.decision_minute:
                state.pending.remove(row)  # no trade in that minute: the model did not act at that open after all

    def _record(self, state: _Day, strategy_id: str, event: rules.ShadowEvent, decision_minute: int, tick: Tick, trigger_at: datetime) -> None:
        delay = Decimal(str((tick.received_at - trigger_at).total_seconds())).quantize(Decimal('0.001'))
        decision = rules.ShadowDecision(
            strategy_id,
            rules.strategy_version(strategy_id),
            rules.strategy_params(strategy_id),
            self.commit,
            decision_minute,
            event,
            tick.price,
            tick.source_at,
            tick.received_at,
            delay,
        )
        self._write(self.store.add_decision, decision)
        state.recorded[strategy_id].add(_key(event))

    # ---- After the close.

    def _finalize_one(self, now: datetime) -> bool:
        """Judge the oldest day whose stored minutes are complete; True when one was judged."""
        dates = self.store.recorded_dates()
        if not dates:
            return False
        done = {strategy_id: self.store.days(strategy_id, rules.strategy_version(strategy_id)) for strategy_id in SHADOW_STRATEGIES}
        since = {strategy_id: self.store.since(strategy_id, rules.strategy_version(strategy_id)) for strategy_id in SHADOW_STRATEGIES}
        today = now.astimezone(TAIPEI).date()
        settlement_days = self.settlement_days()
        day = dates[0]
        while day <= today:
            current, day = day, day + timedelta(days=1)
            due = tuple(key for key in SHADOW_STRATEGIES if since[key] is not None and since[key] <= current and current not in done[key])
            if current.weekday() >= 5 or current in self._no_session or not due:
                continue
            if now < rules.session_end(current, current in settlement_days) + FINALIZE_AFTER:
                continue
            try:
                found = self._history_of(current, now, settlement_days)
                if found is None:
                    continue
                self._judge(current, settlement_days, *found, due)
            except (DomainError, OSError) as error:  # an OSError is how the bar store reports a file that does not answer
                if isinstance(error, DomainError) and not error.code.startswith('kline_'):
                    raise
                return False  # the bar store is busy or being checked; asked again later
            return True
        return False

    def _official(self, day: date, settlement_days: frozenset[date]) -> tuple[LiveBar, ...] | None:
        """The stored minutes of the day session, or None while they are not all from the download of the whole session.

        What live trades left in the store would be compared with itself."""
        start, end = rules.session_open(day), rules.session_end(day, day in settlement_days)
        if self.bars.missing_ranges(rules.INSTRUMENT_ID, start, end) or not self.bars.history_downloaded(rules.INSTRUMENT_ID, start, end):
            return None
        return tuple(
            bar for bar in self.bars.read(rules.INSTRUMENT_ID, start, end) if bar.trade_date == day and rules.minute_index(bar, settlement_days) is not None
        )

    def _whole(self, day: date, history: tuple[LiveBar, ...] | None, settlement_days: frozenset[date]) -> bool:
        """The download can be marked as done and still lack minutes: the end of the day, or some in between."""
        seen = {index: incomplete for index, (_prices, incomplete) in self.store.minutes(day).items()}
        return bool(history) and rules.history_covers(history, seen, settlement_days)

    def _history_of(self, day: date, now: datetime, settlement_days: frozenset[date]) -> tuple[tuple[LiveBar, ...], bool] | None:
        """What a day is judged with and whether it is all of it; None when it is still to come, or when there was no session.

        The verdict is for good, so a day that lacks minutes waits until the next trading day has been downloaded."""
        history = self._official(day, settlement_days)
        if self._whole(day, history, settlement_days):
            return history, True
        if not self._recorded(day):
            if history is not None and day < now.astimezone(TAIPEI).date():
                self._no_session.add(day)  # a holiday
            return None
        return (history or (), False) if self._overtaken(day, now, settlement_days) else None

    def _recorded(self, day: date) -> bool:
        """The shadow knows of a session that day: it saw trades, or it gave up on a trading day of the calendar."""
        return bool(self.store.minutes(day)) or bool(self.store.notes(day)) and self.previous_trading_day(day + timedelta(days=1)) == day

    def _overtaken(self, day: date, now: datetime, settlement_days: frozenset[date]) -> bool:
        later = day + timedelta(days=1)
        while now >= rules.session_end(later, later in settlement_days) + FINALIZE_AFTER:
            if later.weekday() < 5 and self._official(later, settlement_days):
                return True
            later += timedelta(days=1)
        return False

    def _judge(self, day: date, settlement_days: frozenset[date], history: tuple[LiveBar, ...], whole: bool, due: tuple[str, ...]) -> None:
        live = self.store.minutes(day)
        # What is missing of the day may hold an entry or an exit: the model is shown as far as it goes and nothing is compared.
        gap = '' if whole else 'shadow_history_incomplete'
        gap = gap or rules.observation_gap(history, {index: incomplete for index, (_prices, incomplete) in live.items()}, settlement_days)
        notes = self.store.notes(day)
        prices = {rules.minute_index(bar, settlement_days): (bar.open, bar.high, bar.low, bar.close) for bar in history}
        sessions = None
        for strategy_id in due:
            noted = [code for strategy, code in notes if strategy in (_ALL, strategy_id)]
            code = noted[0] if noted else gap
            if strategy_id != 'DS18':
                sessions = self.history_sessions(day) if sessions is None else sessions
                code = code or self._history_gap(day, sessions)
                if not code and self.store.history_used(day) not in (None, rules.history_digest(sessions)):
                    code = 'shadow_history_changed'  # the model now answers another question than the one decided at the open
            events = rules.replay(strategy_id, sessions, history, settlement_days, day).events
            status = 'UNOBSERVED' if code else 'OBSERVED'
            self._write(self.store.finalize, day, strategy_id, rules.strategy_version(strategy_id), status, code, events, prices)

    # ---- What the screen shows; called on the threads of its readers.

    def status(self, strategy_id: str) -> tuple[str, str]:
        if self.fault:
            return 'STOPPED', self.fault
        code = self.subscription()
        if code == _NOT_CONNECTED:
            return 'OFFLINE', code
        local = self.now().astimezone(TAIPEI)
        state = self._day if self._day is not None and self._day.date == local.date() else None
        # A day given up before its first trade has no state yet.
        noted = (why for day, name, why in tuple(self._noted) if day == local.date() and name in (_ALL, strategy_id))
        broken = state.broken_for(strategy_id) if state is not None else next(noted, '')
        if broken:
            return 'STOPPED' if broken in _RECORD_FAILURES else 'UNOBSERVED', broken
        if not self._in_session(local):
            return 'WAITING', ''
        if code:
            return 'UNOBSERVED', code
        return ('RECORDING', '') if state is not None else ('WAITING', '')

    def view(self, query: ShadowQuery) -> ShadowView:
        strategy_id = query.strategy_id
        state, code = self.status(strategy_id)
        try:
            return compose_view(self.store, query, state, code, self.updated_at)
        except DomainError as error:
            return ShadowView(strategy_id, 'STOPPED', error.code)  # no version: nothing of the record was read


def _trades(model: tuple, shadow: tuple) -> dict[tuple[date, str, int], rules.TradeSides]:
    sides: dict[tuple[date, str, int], dict] = {}
    for event in model:
        name = 'model_entry' if event.action == 'ENTER' else 'model_exit'
        sides.setdefault((event.entry_date, event.leg, event.side), {})[name] = event
    for decision in shadow:
        event = decision.event
        name = 'shadow_entry' if event.action == 'ENTER' else 'shadow_exit'
        sides.setdefault((event.entry_date, event.leg, event.side), {})[name] = decision
    return {key: rules.TradeSides(**value) for key, value in sides.items()}


def _verdict(trade: rules.TradeSides, entry_date: date, days: dict) -> str:
    events = [row for row in (trade.model_entry, trade.model_exit) if row is not None]
    events += [row.event for row in (trade.shadow_entry, trade.shadow_exit) if row is not None]
    dates = {entry_date, *(event.trade_date for event in events)}
    first = min(days, default=None)
    if any(day not in days and (first is None or day >= first) for day in dates):
        return 'PENDING'
    if any(day not in days or days[day][0] != 'OBSERVED' for day in dates):
        return 'UNOBSERVED'
    return rules.classify(trade)


def _gaps(trade: rules.TradeSides) -> list[Decimal]:
    """Of the sides both have."""
    return [
        rules.price_gap(model.action, model.side, model.price, shadow.seen_price)
        for model, shadow in ((trade.model_entry, trade.shadow_entry), (trade.model_exit, trade.shadow_exit))
        if model is not None and shadow is not None
    ]


def _shadow_net(strategy_id: str, trade: rules.TradeSides, quantity: int) -> Decimal | None:
    entry, leave = trade.shadow_entry, trade.shadow_exit
    if entry is None or leave is None:
        return None
    side = entry.event.side
    return rules.round_trip_net(
        strategy_id, side, rules.shadow_fill('ENTER', side, entry.seen_price), rules.shadow_fill('EXIT', side, leave.seen_price), quantity
    )


def _row(strategy_id: str, entry_date: date, leg: str, side: int, trade: rules.TradeSides, result: str) -> ShadowComparison:
    model_in, model_out, seen_in, seen_out = trade.model_entry, trade.model_exit, trade.shadow_entry, trade.shadow_exit
    closing = model_out or (seen_out.event if seen_out else None)
    # One size for both sides, so that the two nets differ by the prices alone. The replay of a later day sizes the same
    # trade from another window of history; the size of the entry stands.
    quantity = next(event for event in (model_in, model_out, seen_in and seen_in.event, seen_out and seen_out.event) if event).quantity
    model_net = None
    if model_out:
        model_net = rules.round_trip_net(strategy_id, side, model_in.price, model_out.price, quantity) if model_in else model_out.net_pnl
    gaps = _gaps(trade)
    points = sum(gaps, Decimal('0')) if gaps else None
    return ShadowComparison(
        entry_date,
        result,
        side,
        closing.reason if closing else '',
        model_in.minute if model_in else None,
        model_in.price if model_in else None,
        model_out.minute if model_out else None,
        model_out.price if model_out else None,
        model_net,
        seen_in.event.minute if seen_in else None,
        seen_in.seen_price if seen_in else None,
        seen_out.event.minute if seen_out else None,
        seen_out.seen_price if seen_out else None,
        _shadow_net(strategy_id, trade, quantity),
        seen_in.delay_seconds if seen_in else None,
        seen_out.delay_seconds if seen_out else None,
        leg,
        closing.trade_date if closing else None,
        quantity,
        points,
        None if points is None else points * rules.point_value(strategy_id) * quantity,
    )


def _total(values: list[Decimal]) -> Decimal | None:
    return sum(values, Decimal('0')) if values else None


def _differences(store: ShadowStorePort, day: date) -> tuple[ShadowMinuteDifference, ...]:
    """The minutes of a judged day in which what was seen live is not what was stored."""
    stored = store.history_minutes(day)
    if not stored:
        return ()
    live = store.minutes(day)
    result = []
    for index in sorted({*live, *stored}):
        prices, incomplete = live.get(index, ((), False))
        if prices != stored.get(index, ()) or incomplete:
            result.append(ShadowMinuteDifference(index, prices, stored.get(index, ()), incomplete))
    return tuple(result)


def compose_view(store: ShadowStorePort, query: ShadowQuery, state: str, code: str, updated_at: datetime | None) -> ShadowView:
    strategy_id = query.strategy_id
    version = rules.strategy_version(strategy_id)
    days = store.days(strategy_id, version)
    trades = _trades(store.model_events(strategy_id, version), store.decisions(strategy_id, version))
    rows: list[ShadowComparison] = []
    waiting: list[ShadowComparison] = []
    gaps: list[Decimal] = []
    model_net: list[Decimal] = []
    shadow_net: list[Decimal] = []
    for (entry_date, leg, side), trade in trades.items():
        result = _verdict(trade, entry_date, days)
        row = _row(strategy_id, entry_date, leg, side, trade, result)
        if result == 'PENDING':
            if trade.shadow_entry is not None or trade.shadow_exit is not None:
                waiting.append(row)
            continue
        rows.append(row)
        if result == 'UNOBSERVED':
            continue
        gaps.extend(_gaps(trade))
        # The two totals cover the same trades: a closed one of the model that the shadow entered and never left has
        # nothing to set against. A trade one side never made counts as nothing for it.
        never_entered = trade.shadow_entry is None and trade.shadow_exit is None
        unmatched = row.model_net_pnl is not None and row.shadow_net_pnl is None and not never_entered
        if not unmatched and (row.model_net_pnl is not None or row.shadow_net_pnl is not None):
            model_net.append(row.model_net_pnl or Decimal('0'))
            shadow_net.append(row.shadow_net_pnl or Decimal('0'))

    def order(row: ShadowComparison):
        minute = row.model_entry_minute if row.model_entry_minute is not None else row.shadow_entry_minute
        return row.trade_date, -1 if minute is None else minute

    rows.sort(key=order, reverse=True)
    waiting.sort(key=order, reverse=True)
    compared = [row for row in rows if row.result != 'UNOBSERVED']
    matched = sum(1 for row in compared if row.result in ('MATCH', 'PRICE'))
    return ShadowView(
        strategy_id,
        state,
        code,
        observed_days=sum(1 for status, _ in days.values() if status == 'OBSERVED'),
        unobserved_days=sum(1 for status, _ in days.values() if status != 'OBSERVED'),
        trade_count=sum(1 for row in compared if row.model_exit_price is not None),
        match_rate=Decimal(matched) / len(compared) if compared else None,
        mean_price_gap=_total(gaps) / len(gaps) if gaps else None,
        model_net_pnl=_total(model_net),
        shadow_net_pnl=_total(shadow_net),
        comparisons=tuple(rows[: EXPORT_ROWS if query.all_rows else ROWS]),
        differences=_differences(store, query.trade_date) if query.trade_date else (),
        updated_at=updated_at,
        version=version,
        today=tuple(waiting[: EXPORT_ROWS if query.all_rows else ROWS]),
        differences_date=query.trade_date,
    )
