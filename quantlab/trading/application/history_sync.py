"""One background history worker with coverage, priorities and conservative quotas."""

from collections import deque
from dataclasses import dataclass, replace
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
import logging
from threading import Condition, Event, Lock, Thread
from time import monotonic, sleep
from typing import Callable
from zoneinfo import ZoneInfo

from quantlab.trading.domain.market_quota import QUERIES_PER_TEN_SECONDS, Purpose, traffic_day
from quantlab.trading.domain.validation import DomainError, aware, decimal_value, integer
from quantlab.trading.domain.live_bars import LiveBar
from quantlab.trading.domain.watch import WatchInstrument
from .market_traffic import TrafficBudget
from .research_strategy_contracts import MODEL_SERIES, REFETCH_PRIORITY
from quantlab.trading.ports.history import HistorySessionPort, HistoryTarget, HistoryUsage, KlineStorePort

logger = logging.getLogger(__name__)
_TAIPEI = ZoneInfo('Asia/Taipei')
AFTER_CLOSE = time(13, 35)


@dataclass(frozen=True)
class HistorySettings:
    minute_lookback_days: int = 60
    daily_lookback_days: int = 365
    chunk_days: int = 29
    earliest: date = date(2020, 3, 2)
    quota_reserve_ratio: Decimal = Decimal('0.10')
    daily_bar_limit: int = 3_000_000

    def __post_init__(self) -> None:
        for name in ('minute_lookback_days', 'daily_lookback_days', 'chunk_days', 'daily_bar_limit'):
            integer(getattr(self, name), name, 1)
        decimal_value(self.quota_reserve_ratio, 'quota reserve')
        if self.chunk_days > 29 or self.minute_lookback_days > self.daily_lookback_days or not 0 <= self.quota_reserve_ratio < 1:
            raise DomainError('validation_failed', 'history settings range')
        if type(self.earliest) is not date or self.earliest < date(2020, 3, 2):
            raise DomainError('validation_failed', 'history earliest date')


@dataclass(frozen=True)
class HistoryRequest:
    instrument: HistoryTarget
    start: datetime
    end: datetime
    priority: int = 0
    force: bool = False
    generation: int = 0


@dataclass(frozen=True)
class HistorySyncState:
    pending: int
    running: str
    paused: bool
    quota_known: bool
    usage: HistoryUsage | None
    history_error: tuple[tuple[str, str], ...]
    optional_held: bool = False  # optional downloads wait for traffic; everything else goes on


# A failed query (most often the broker timing out while the session opens: every K-line query timed out
# between 09:01 and 09:13 on 2026-11-20, then the same queries returned within 4 s) is retried after these
# delays before its error is shown; the user's retry button still retries at once.
RETRY_DELAYS = (30.0, 60.0, 120.0, 240.0, 300.0)
# Fallback retry interval only when a custom KlineStorePort lacks on_check_done event notification; never touches SDK.
CHECKING_RETRY_DELAY = 5.0
# Bounds how fast the worker can repeat an unexpected failure.
UNEXPECTED_FAILURE_PAUSE = 1.0
# Requests from this priority on are optional: they wait while the budget says the allowance is needed elsewhere.
OPTIONAL_PRIORITY = 10_000
HOLD_RECHECK = 60.0
TODAY_SPAN = timedelta(days=29)  # one query: what starts later belongs to the day's upkeep, not to the years behind a chart
# A quota pause looks at the usage again this often, and at once when the broker's traffic day turns at 08:00.
QUOTA_RECHECK = 600.0


class HistorySync:
    """Requests are nonblocking; exactly one worker issues SDK calls.

    run_next is the deterministic offline/manual driver. An internal lock keeps it
    serialized even if a caller invokes it while the background worker is active.
    Errors retain only public codes, never exception or credential text.
    """

    def __init__(
        self,
        store: KlineStorePort,
        session: HistorySessionPort,
        settings: HistorySettings | None = None,
        *,
        now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
        clock: Callable[[], float] = monotonic,
        wait: Callable[[float], None] = sleep,
        autostart: bool = True,
        rate_limiter: Callable[[], None] | None = None,
    ):
        self.store, self.session = store, session
        self.settings = settings or HistorySettings()
        self.now, self.clock, self.wait = now, clock, wait
        self._condition = Condition()
        self._serial = Lock()
        self._rate_lock = Lock()
        self._shared_rate_limiter = rate_limiter
        self._queue: list[HistoryRequest] = []
        self._errors: dict[str, str] = {}
        self._failed: dict[str, HistoryRequest] = {}
        self._deferred: list[tuple[float, HistoryRequest]] = []
        self._checking_deferred: list[HistoryRequest] = []
        self._check_callback_registered = False
        self._attempts: dict[str, int] = {}
        self._gave_up: set[str] = set()  # series of which one part fetched again was given up while more of them wait
        self._running = ''
        self._paused = False
        self._paused_day: date | None = None  # traffic day of a quota pause; None for any other pause
        self._paused_at = 0.0
        self._held_until = 0.0
        self._read_at = float('-inf')  # when the usage was last read
        self.budget: TrafficBudget | None = None
        self._offline = False
        self._unproven: list[tuple[datetime, HistoryRequest, datetime, datetime]] = []
        self._usage: HistoryUsage | None = None
        self._stopped = Event()
        self._requests: deque[float] = deque()
        self._after_close_day: date | None = None
        self._disconnected_at: datetime | None = None
        self._generations: dict[str, int] = {}
        self.on_complete: Callable[[str], None] = lambda instrument_id: None
        self._register_check_wakeup()
        self._thread = Thread(target=self._work, name='market-history', daemon=True) if autostart else None
        if self._thread is not None:
            self._thread.start()

    def request(self, instrument: HistoryTarget, start: datetime, end: datetime, priority: int = 0, *, force: bool = False) -> None:
        start, end = aware(start).astimezone(timezone.utc), aware(end).astimezone(timezone.utc)
        earliest = datetime.combine(self.settings.earliest, time(), _TAIPEI).astimezone(timezone.utc)
        start = max(start, earliest)
        if end <= start:
            return
        with self._condition:
            if self._stopped.is_set():
                return
            item = HistoryRequest(instrument, start, end, priority, force, self._generations.get(instrument.instrument_id, 0))
            retained = []
            for old in self._queue:
                if old.instrument.instrument_id == instrument.instrument_id and old.force == force and old.end >= item.start and old.start <= item.end:
                    item = replace(item, start=min(old.start, item.start), end=max(old.end, item.end), priority=min(old.priority, item.priority))
                else:
                    retained.append(old)
            self._queue = retained + [item]
            self._condition.notify_all()

    def _lookback(self, instrument: WatchInstrument, days: int, priority: int) -> None:
        end = self.now().astimezone(timezone.utc).replace(second=0, microsecond=0)
        self.request(instrument, end - timedelta(days=days), end, priority)

    def connected(self, indices: tuple[WatchInstrument, ...], watchlist: tuple[WatchInstrument, ...], main: WatchInstrument | None = None) -> None:
        if main is not None:
            self._lookback(main, self.settings.daily_lookback_days if main in (*indices, *watchlist) else self.settings.minute_lookback_days, 0)
        for index, instrument in enumerate((*indices, *watchlist)):
            self._lookback(instrument, self.settings.daily_lookback_days, 2 + index)
        self._offline = False
        self.resume()

    def watch_added(self, instrument: WatchInstrument) -> None:
        self._lookback(instrument, self.settings.daily_lookback_days, 1)

    def browse(self, instrument: WatchInstrument, period: str = '1m', is_watchlisted: bool = False) -> None:
        annual = is_watchlisted or period in ('1d', '1w') or instrument.code in ('IX0001', 'IX0043')
        self._lookback(instrument, self.settings.daily_lookback_days if annual else self.settings.minute_lookback_days, 0)

    def refresh(self, instrument: WatchInstrument, period: str = '1m', is_watchlisted: bool = False) -> None:
        with self._condition:
            failed = self._failed.pop(instrument.instrument_id, None)
            deferred = [item for _, item in self._deferred if item.instrument.instrument_id == instrument.instrument_id]
            deferred.extend(item for item in self._checking_deferred if item.instrument.instrument_id == instrument.instrument_id)
            self._forget_retries(instrument.instrument_id)
        failed = failed or (deferred[0] if deferred else None)
        if failed is not None:
            self.request(instrument, failed.start, failed.end, 0, force=failed.force)
        self.browse(instrument, period, is_watchlisted)
        self.resume()

    def watch_removed(self, instrument_id: str, *, timeout: float | None = None) -> bool:
        if timeout is not None and not 0 <= timeout <= 2:
            raise DomainError('validation_failed', 'bounded history cancel timeout required')
        acquired = self._condition.acquire() if timeout is None else self._condition.acquire(timeout=timeout)
        if not acquired:
            return False
        try:
            self._generations[instrument_id] = self._generations.get(instrument_id, 0) + 1
            self._failed.pop(instrument_id, None)
            self._forget_retries(instrument_id)
            self._queue = [item for item in self._queue if item.instrument.instrument_id != instrument_id]
            return True
        finally:
            self._condition.release()

    def disconnected(self) -> None:
        self._disconnected_at = self.now().astimezone(timezone.utc)
        with self._condition:
            self._offline, self._paused, self._paused_day = True, True, None

    def reconnected(self, instruments: tuple[WatchInstrument, ...]) -> None:
        end = self.now().astimezone(timezone.utc).replace(second=0, microsecond=0)
        if self._disconnected_at is not None:
            for index, instrument in enumerate(instruments):
                self.request(instrument, self._disconnected_at.replace(second=0, microsecond=0), end, index)
        self._disconnected_at = None
        self._offline = False
        self.resume()

    def after_close(self, instruments: tuple[WatchInstrument, ...], *, trading_day: bool = True) -> None:
        local = self.now().astimezone(_TAIPEI)
        if not trading_day or local.weekday() >= 5 or local.time() < AFTER_CLOSE or self._after_close_day == local.date():
            return
        self._after_close_day = local.date()
        start = datetime.combine(local.date(), time(9), _TAIPEI)
        end = datetime.combine(local.date(), time(13, 31), _TAIPEI)
        for index, instrument in enumerate(instruments):
            self.request(instrument, start, end, index, force=True)

    def resume(self) -> None:
        with self._condition:
            if self._offline:
                return  # the user's retry button must not send queries into a lost connection
            self._paused = False
            self._paused_day = None
            self._condition.notify_all()

    def resume_if_new_day(self) -> None:
        """End a quota pause once the usage may have changed; the next request then reads it before asking for bars.

        Empty answers that nothing proved real by 08:00 are asked for again with the new allowance."""
        with self._condition:
            today = traffic_day(self.now())
            for asked, item, start, stop in self._unproven:
                if traffic_day(asked) != today and item.generation == self._generations.get(item.instrument.instrument_id, 0):
                    self.request(item.instrument, start, stop, item.priority, force=item.force)
            self._unproven = [entry for entry in self._unproven if traffic_day(entry[0]) == today]
            if (
                not self._offline
                and self._paused_day is not None
                and (traffic_day(self.now()) != self._paused_day or self.clock() - self._paused_at >= QUOTA_RECHECK)
            ):
                self.resume()

    def _optional_waits(self) -> bool:
        return self.clock() < self._held_until

    def _earlier_waits(self, item: HistoryRequest) -> bool:
        """The daily models' series are stored oldest first, so a part to be asked for again holds back everything after it."""
        if item.instrument.instrument_id not in MODEL_SERIES:
            return False
        waiting = (*self._queue, *(other for _, other in self._deferred), *self._checking_deferred)
        return any(other.instrument.instrument_id == item.instrument.instrument_id and other.start < item.start for other in waiting)

    def _urgency(self, item: HistoryRequest) -> int:
        """What waits for an earlier part of a models' series lends that part its place in the queue."""
        if item.instrument.instrument_id not in MODEL_SERIES:
            return item.priority
        same = (other for other in self._queue if other.instrument.instrument_id == item.instrument.instrument_id)
        return min(other.priority for other in same if other.start >= item.start)

    def _ready(self) -> list[int]:
        """Queue positions that may run now."""
        waits = self._optional_waits()
        return [index for index, item in enumerate(self._queue) if (not waits or item.priority < OPTIONAL_PRIORITY) and not self._earlier_waits(item)]

    def state(self) -> HistorySyncState:
        with self._condition:
            held = self._optional_waits() and any(item.priority >= OPTIONAL_PRIORITY for item in self._queue)
            return HistorySyncState(len(self._queue), self._running, self._paused, self._usage is not None, self._usage, tuple(self._errors.items()), held)

    def is_backfilling(self, instrument_id: str) -> bool:
        with self._condition:
            return self._pending(instrument_id)

    def progress(self, instrument_id: str) -> tuple[bool, HistorySyncState] | None:
        """Nonblocking research observation; None means the publication lock is busy."""
        if not self._condition.acquire(blocking=False):
            return None
        try:
            return self._pending(instrument_id), self.state()
        finally:
            self._condition.release()

    def next_retry_in(self) -> float | None:
        """Seconds until the earliest scheduled retry, or None when no retry is waiting."""
        with self._condition:
            return max(0.0, min(due for due, _ in self._deferred) - self.clock()) if self._deferred else None

    def _pending(self, instrument_id: str) -> bool:
        return (
            self._running == instrument_id
            or any(item.instrument.instrument_id == instrument_id for item in self._queue)
            or any(item.instrument.instrument_id == instrument_id for _, item in self._deferred)
            or any(item.instrument.instrument_id == instrument_id for item in self._checking_deferred)
        )

    def _forget_retries(self, instrument_id: str) -> None:
        self._attempts.pop(instrument_id, None)
        self._deferred = [(due, item) for due, item in self._deferred if item.instrument.instrument_id != instrument_id]
        self._checking_deferred = [item for item in self._checking_deferred if item.instrument.instrument_id != instrument_id]

    def _store_checking(self) -> bool:
        return getattr(self.store, 'warning_code', '') == 'kline_store_checking'

    def _register_check_wakeup(self) -> None:
        if self._check_callback_registered:
            return
        subscribe = getattr(self.store, 'on_check_done', None)
        if callable(subscribe) and self._store_checking():
            self._check_callback_registered = True
            subscribe(self._on_store_check_done)

    def _on_store_check_done(self) -> None:
        with self._condition:
            self._check_callback_registered = False
            self._promote_checking_deferred()
            self._condition.notify_all()

    def _promote_checking_deferred(self) -> None:
        if not self._checking_deferred or self._store_checking():
            return
        ready = self._checking_deferred
        self._checking_deferred = []
        for item in ready:
            if item.generation == self._generations.get(item.instrument.instrument_id, 0):
                self.request(item.instrument, item.start, item.end, item.priority, force=item.force)

    def _promote_due_retries(self) -> None:
        now = self.clock()
        due = [item for at, item in self._deferred if at <= now]
        if due:
            self._deferred = [(at, item) for at, item in self._deferred if at > now]
            for item in due:
                self.request(item.instrument, item.start, item.end, item.priority, force=item.force)

    def _defer_checking(self, item: HistoryRequest) -> None:
        """Defer a request while KlineStore is running its startup check without consuming retry attempts or recording errors."""
        with self._condition:
            instrument_id = item.instrument.instrument_id
            if item.generation != self._generations.get(instrument_id, 0):
                return
            if callable(getattr(self.store, 'on_check_done', None)):
                merged = item
                retained: list[HistoryRequest] = []
                for old in self._checking_deferred:
                    if old.instrument.instrument_id == instrument_id and old.force == merged.force and old.end >= merged.start and old.start <= merged.end:
                        merged = replace(
                            merged,
                            start=min(old.start, merged.start),
                            end=max(old.end, merged.end),
                            priority=min(old.priority, merged.priority),
                        )
                    else:
                        retained.append(old)
                retained.append(merged)
                self._checking_deferred = retained
                self._register_check_wakeup()
                if not self._store_checking():
                    self._promote_checking_deferred()
                self._condition.notify_all()
                return
            merged = item
            retained_timed: list[tuple[float, HistoryRequest]] = []
            for at, old in self._deferred:
                if old.instrument.instrument_id == instrument_id and old.force == merged.force and old.end >= merged.start and old.start <= merged.end:
                    merged = replace(
                        merged,
                        start=min(old.start, merged.start),
                        end=max(old.end, merged.end),
                        priority=min(old.priority, merged.priority),
                    )
                else:
                    retained_timed.append((at, old))
            retained_timed.append((self.clock() + CHECKING_RETRY_DELAY, merged))
            self._deferred = retained_timed
            self._condition.notify_all()

    def _schedule_retry(self, item: HistoryRequest) -> bool:
        with self._condition:
            instrument_id = item.instrument.instrument_id
            if item.priority == REFETCH_PRIORITY and instrument_id in self._gave_up:
                return False
            attempt = self._attempts.get(instrument_id, 0)
            if attempt >= len(RETRY_DELAYS) or item.generation != self._generations.get(instrument_id, 0):
                self._attempts.pop(instrument_id, None)
                return False
            self._attempts[instrument_id] = attempt + 1
            self._deferred.append((self.clock() + RETRY_DELAYS[attempt], item))
            self._condition.notify_all()
            return True

    def _fail(self, item: HistoryRequest, code: str) -> None:
        """Show the failure and keep the range for the retry button, which starts with a full set of retries."""
        with self._condition:
            self._attempts.pop(item.instrument.instrument_id, None)
            if item.priority == REFETCH_PRIORITY and self._more_to_refetch(item):
                self._gave_up.add(item.instrument.instrument_id)
            else:
                self._gave_up.discard(item.instrument.instrument_id)
            self._errors[item.instrument.instrument_id] = code
            self._failed[item.instrument.instrument_id] = item

    def _more_to_refetch(self, item: HistoryRequest) -> bool:
        """Each of them would be retried for as long again, with the day's own bars waiting behind them all: they get one try."""
        return any(other.priority == REFETCH_PRIORITY and other.instrument.instrument_id == item.instrument.instrument_id for other in self._queue)

    def _work(self) -> None:
        while not self._stopped.is_set():
            try:
                self._wait_for_request()
                self.run_next()
            except Exception as error:  # a background worker must never die silently, whatever the failure was
                # Only the type is logged: the text of an SDK failure may quote a credential.
                logger.warning('history worker step failed (%s); continuing with the next request', type(error).__name__)
                self._stopped.wait(UNEXPECTED_FAILURE_PAUSE)

    def _wait_for_request(self) -> None:
        with self._condition:
            while not self._stopped.is_set():
                self._promote_checking_deferred()
                self._promote_due_retries()
                self.resume_if_new_day()
                checking = self._store_checking()
                if self._ready() and not self._paused and not checking:
                    return
                if checking:
                    self._register_check_wakeup()
                    if not self._store_checking():
                        continue
                wakes = [due for due, _ in self._deferred]
                if self._paused_day is not None:
                    wakes.append(self._paused_at + QUOTA_RECHECK)
                elif self._queue and self._optional_waits():
                    wakes.append(self._held_until)
                wake = min(wakes, default=None)
                timeout = None if wake is None else max(0.05, wake - self.clock())
                if checking and self._queue and not self._paused and not callable(getattr(self.store, 'on_check_done', None)):
                    timeout = CHECKING_RETRY_DELAY if timeout is None else min(timeout, CHECKING_RETRY_DELAY)
                self._condition.wait(timeout)

    def reserve_query(self) -> None:
        """Share this authority with other workers using the same SDK session."""
        if self._shared_rate_limiter is not None:
            self._shared_rate_limiter()
            return
        if self.budget is not None:
            self.budget.count_kbars_query()
        self.reserve_rate()

    def reserve_rate(self) -> None:
        """One market-data query of any kind; snapshots share the broker's limit per ten seconds."""
        with self._rate_lock:
            self._rate_limit()

    def _rate_limit(self) -> None:
        now = self.clock()
        while self._requests and now - self._requests[0] >= 10:
            self._requests.popleft()
        if len(self._requests) >= QUERIES_PER_TEN_SECONDS:
            self.wait(max(0, 10 - (now - self._requests[0])))
            now = self.clock()
            while self._requests and now - self._requests[0] >= 10:
                self._requests.popleft()
        self._requests.append(now)

    def _available(self) -> bool:
        day = self.now().astimezone(_TAIPEI).date()
        if self.store.queried_bars(day) >= self.settings.daily_bar_limit:
            return False
        self._read_at = self.clock()
        try:
            self._usage = self.session.usage()
        except (OSError, RuntimeError, ValueError):
            # Usage is an external optional SDK operation; absence is explicitly allowed.
            self._usage = None
        usage = self._usage
        if self.budget is not None:
            self.budget.observe(usage)
        return usage is None or Decimal(usage.limit_bytes - usage.used_bytes) >= usage.limit_bytes * self.settings.quota_reserve_ratio

    def run_next(self) -> bool:
        with self._serial:
            with self._condition:
                self._promote_checking_deferred()
                self._promote_due_retries()
                ready = self._ready()
                if self._stopped.is_set() or self._paused or not ready:
                    return False
                index = min(ready, key=lambda i: self._urgency(self._queue[i]))
                item = self._queue.pop(index)
                self._running = item.instrument.instrument_id
            try:
                self._sync(item)
            except DomainError as exc:
                if exc.code == 'kline_store_checking':
                    self._defer_checking(item)
                elif exc.code != 'history_query_failed' or not self._schedule_retry(item):
                    self._fail(item, exc.code)
            except (OSError, RuntimeError, ValueError):
                # The cache/session ports perform external disk and SDK I/O.
                if not self._schedule_retry(item):
                    self._fail(item, 'history_query_failed')
            except Exception:
                # A defect, not an I/O failure: show it at once and leave logging and surviving it to the caller.
                self._fail(item, 'history_query_failed')
                raise
            finally:
                with self._condition:
                    self._running = ''
                    self._condition.notify_all()
            return True

    def _pause_for_quota(self, item: HistoryRequest, start: datetime) -> None:
        self.request(item.instrument, start, item.end, item.priority, force=item.force)
        with self._condition:
            self._paused, self._paused_day, self._paused_at = True, traffic_day(self.now()), self.clock()
        self._errors[item.instrument.instrument_id] = 'history_quota_low'

    def _held_back(self, item: HistoryRequest, start: datetime, rest: datetime) -> bool:
        """Put a request off, from `rest` on, while the purpose of its next part must leave the allowance to a more important one."""
        optional = item.priority >= OPTIONAL_PRIORITY
        purpose = Purpose.OPTIONAL if optional else Purpose.TODAY if start >= self._recent_since() or item.priority == REFETCH_PRIORITY else Purpose.OLDER
        if self.budget is None or self.budget.allows(purpose):
            return False
        if self.clock() - self._read_at >= QUOTA_RECHECK:  # the figure that holds it back may be out of date
            self._available()
            if self.budget.allows(purpose):
                return False
        until = self.clock() + HOLD_RECHECK
        if optional:
            with self._condition:
                self._held_until = until  # holds all of them, so a long queue asks once
            self.request(item.instrument, rest, item.end, item.priority, force=item.force)
            return True
        with self._condition:
            self._deferred.append((until, replace(item, start=rest)))
        self._errors[item.instrument.instrument_id] = 'history_quota_low'
        return True

    def _settle_empty(self) -> None:
        """Record empty answers as fetched once a later query of the same traffic day returned data: then the allowance was
        not used up when they were given. Without that proof the range is simply asked for again."""
        proof = self.budget.answered_at if self.budget is not None else None
        if proof is None:
            return
        with self._condition:
            proven = [entry for entry in self._unproven if entry[0] <= proof and traffic_day(entry[0]) == traffic_day(proof)]
            self._unproven = [entry for entry in self._unproven if entry not in proven]
            for _, item, start, stop in proven:
                if item.generation == self._generations.get(item.instrument.instrument_id, 0):
                    self.store.mark_coverage(item.instrument.instrument_id, start, stop)

    def _record_answer(self, item: HistoryRequest, bars: tuple[LiveBar, ...], asked: datetime, start: datetime, stop: datetime) -> bool:
        """Store the bars; True when the range may be recorded as fetched."""
        self.store.record_queried_bars(self.now().astimezone(_TAIPEI).date(), len(bars))
        if self.budget is None:
            return True
        self.budget.spent(bars=len(bars), answered=bool(bars))
        if not bars:
            self._note_empty(asked, item, start, stop)
        return bool(bars)

    def _note_empty(self, asked: datetime, item: HistoryRequest, start: datetime, stop: datetime) -> None:
        """One entry per stretch: ranges that touch are kept as one, as young as its last answer."""
        with self._condition:
            apart = []
            for entry in self._unproven:
                same = entry[1].instrument.instrument_id == item.instrument.instrument_id and entry[1].generation == item.generation
                if same and entry[2] <= stop and entry[3] >= start:
                    start, stop = min(start, entry[2]), max(stop, entry[3])
                else:
                    apart.append(entry)
            self._unproven = [*apart, (asked, item, start, stop)]

    def _recent_since(self) -> datetime:
        # On a full hour, so the seconds a request waits do not turn its last weeks into older history.
        return self.now().astimezone(timezone.utc).replace(minute=0, second=0, microsecond=0) - TODAY_SPAN + timedelta(hours=1)

    def _wanted(self, item: HistoryRequest, ranges: tuple[tuple[datetime, datetime], ...]) -> tuple[tuple[datetime, datetime], ...]:
        """What is still to be asked for. A range answered with nothing today is not asked for again before the reset, and
        the last weeks of a chart come first: they have a share of the allowance of their own. Not so for the daily models'
        series: their readers take a new last bar as the sign that everything before it is there."""
        if self.budget is None or item.force:
            return ranges
        for _, other, start, stop in self._unproven:
            if other.instrument.instrument_id == item.instrument.instrument_id:
                ranges = tuple(part for first, last in ranges for part in ((first, min(last, start)), (max(first, stop), last)) if part[0] < part[1])
        if item.priority >= OPTIONAL_PRIORITY or item.instrument.instrument_id in MODEL_SERIES:
            return ranges
        cut = self._recent_since()
        recent = tuple((max(first, cut), last) for first, last in ranges if last > cut)
        return (*recent, *((first, min(last, cut)) for first, last in ranges if first < cut))

    def _sync(self, item: HistoryRequest) -> None:
        if self._store_checking():
            raise DomainError('kline_store_checking', 'K-line store integrity check in progress')
        self._settle_empty()
        local = self.now().astimezone(_TAIPEI)
        intraday = local.weekday() < 5 and time(9) <= local.time() < time(13, 30)
        ranges = ((item.start, item.end),) if item.force and not intraday else self.store.missing_ranges(item.instrument.instrument_id, item.start, item.end)
        wanted = self._wanted(item, ranges)
        for index, (start, end) in enumerate(wanted):
            later = [first for first, _ in wanted[index + 1 :]]
            while start < end:
                rest = min((start, *later))  # where an interrupted request goes on: older parts may still be to come
                with self._condition:
                    if self._stopped.is_set() or item.generation != self._generations.get(item.instrument.instrument_id, 0):
                        return
                stop = min(end, start + timedelta(days=self.settings.chunk_days))
                if self._held_back(item, start, rest):
                    return
                if not self._available():
                    self._pause_for_quota(item, rest)
                    return
                self.reserve_query()
                asked = self.now()
                with self._condition:
                    if self._stopped.is_set() or item.generation != self._generations.get(item.instrument.instrument_id, 0):
                        return
                bars = self.session.history(item.instrument, start, stop)
                if any(bar.instrument_id != item.instrument.instrument_id or not start <= bar.start < stop or bar.end > stop for bar in bars):
                    raise DomainError('history_query_failed', 'history range identity')
                if not bars and not self._available():
                    # Beyond the daily traffic the broker answers with nothing: never record that range as fetched.
                    self._pause_for_quota(item, rest)
                    return
                fetched = self._record_answer(item, bars, asked, start, stop)
                with self._condition:
                    if self._stopped.is_set() or item.generation != self._generations.get(item.instrument.instrument_id, 0):
                        return
                    self.store.upsert(bars, source='SHIOAJI_KBARS')
                    if fetched:
                        self.store.mark_coverage(item.instrument.instrument_id, start, stop)
                self._settle_empty()
                start = stop
                # Yield between chunks so a newly selected main chart takes priority.
                with self._condition:
                    higher = any(other.priority < item.priority for other in self._queue)
                rest = min(([start] if start < item.end else []) + later, default=None)
                if higher and rest is not None:
                    self.request(item.instrument, rest, item.end, item.priority, force=item.force)
                    return
        self._errors.pop(item.instrument.instrument_id, None)
        self._failed.pop(item.instrument.instrument_id, None)
        with self._condition:
            self._attempts.pop(item.instrument.instrument_id, None)
            self._gave_up.discard(item.instrument.instrument_id)
        self.on_complete(item.instrument.instrument_id)

    def close(self, timeout: float = 2) -> bool:
        if not 0 <= timeout <= 2:
            raise DomainError('validation_failed', 'bounded history close timeout required')
        until = monotonic() + timeout
        self._stopped.set()
        if self._condition.acquire(timeout=max(0, until - monotonic())):
            try:
                self._condition.notify_all()
            finally:
                self._condition.release()
        if self._thread is not None:
            self._thread.join(timeout=max(0, until - monotonic()))
        return not self._running and (self._thread is None or not self._thread.is_alive())
