"""Facade callback registration, SDK normalization and bounded tick delivery.

No bars, calendar guesses, aggregation or freshness calculations belong here.
The SDK thread only translates and appends under a short lock; the consumer
drains independently. Loss envelopes coalesce by instrument, bounding metadata
by the active subscription count rather than by the number of lost ticks.
"""

from collections import deque
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from heapq import heapify, heappop, heappush
from itertools import count
import logging
from threading import Lock
from time import monotonic
from types import SimpleNamespace
from typing import Callable

from quantlab.trading.domain.freshness import LiveMarketSettings
from quantlab.trading.domain.ticks import Tick
from quantlab.trading.domain.watch import WatchInstrument
from quantlab.trading.domain.validation import DomainError, integer
from quantlab.trading.ports.interfaces import Clock
from quantlab.trading.ports.tick_stream import TickLoss
from .sdk import InstrumentBinding, TradeDateResolver, market_time, sdk_decimal, sdk_text, sdk_time, sdk_value
from .sdk_facade import ShioajiSDKFacade

logger = logging.getLogger(__name__)

# A trade from the future means that the clock of this computer is behind. A trade arrives within some 30 ms, so a clock
# that is 0.1 s behind is enough. Up to this bound the trade waits until the clock has reached it; beyond it, it is lost.
MAX_CLOCK_BEHIND = timedelta(seconds=2)
CLOCK_BEHIND = 'tick_clock_behind'
_NOT_ORDERED_YET = datetime.max.replace(tzinfo=timezone.utc)


def tick_side(raw: object) -> str:
    """SDK tick_type: 1 outer (外盤, buy), 2 inner (內盤, sell), anything else undecided."""
    value = getattr(raw, 'tick_type', 0)
    value = getattr(value, 'value', value)
    return {1: 'BUY', 2: 'SELL'}.get(value, 'NONE') if type(value) is int else 'NONE'


def normalise_tick(raw: object, instrument_id: str, received_at: datetime, resolver: TradeDateResolver | None) -> Tick:
    """Validate SDK input once, including Domain Tick's ordering/session rules."""
    if resolver is None:
        raise DomainError('calendar_missing', 'explicit trade-date/session mapping required')
    source_at = sdk_time(sdk_value(raw, 'datetime'))
    trade_date, session = resolver.session_at(instrument_id, source_at)
    return Tick(
        instrument_id,
        sdk_decimal(sdk_value(raw, 'close'), 'tick price'),
        sdk_value(raw, 'volume'),
        source_at,
        received_at,
        trade_date,
        session,
        source='SHIOAJI',
        side=tick_side(raw),
    )


def watch_tick(raw: object, instrument_id: str, received_at: datetime, resolver: TradeDateResolver | None) -> Tick:
    """A callback of the SDK: its datetime is the Taipei wall clock without a timezone, which normalise_tick refuses."""
    exact = SimpleNamespace(
        datetime=market_time(sdk_value(raw, 'datetime')),
        close=sdk_value(raw, 'close'),
        volume=sdk_value(raw, 'volume'),
        tick_type=getattr(raw, 'tick_type', 0),
    )
    return normalise_tick(exact, instrument_id, received_at, resolver)


class ShioajiTickStream:
    def __init__(
        self,
        facade: ShioajiSDKFacade,
        clock: Clock,
        bindings: tuple[InstrumentBinding, ...],
        resolver: TradeDateResolver | None,
        connected: Callable[[], bool],
        settings: LiveMarketSettings,
        session_down: Callable[..., None],
        *,
        watch_instruments: tuple[WatchInstrument, ...] = (),
        tick_normalizer: Callable = normalise_tick,
        on_accepted: Callable[[object, Tick], None] = lambda raw, tick: None,
        elapsed: Callable[[], float] = monotonic,
    ) -> None:
        self.facade, self.clock, self.resolver, self.connected = facade, clock, resolver, connected
        self.by_code = {binding.sdk_code: binding.spec.instrument_id for binding in bindings}
        self.by_code.update((item.code, item.instrument_id) for item in watch_instruments)
        self.tick_normalizer, self.on_accepted, self.elapsed = tick_normalizer, on_accepted, elapsed
        self.limit = settings.queue_limit
        self._lock = Lock()
        self._ticks: deque[Tick] = deque()
        # Ahead of the clock, a heap by the time of the trade and then of the arrival; counts towards the limit.
        self._waiting: list[tuple[datetime, int, Tick]] = []
        self._arrival = count()
        self._reported: set[str] = set()
        self.defer_diagnostics = False
        self._deferred_logs: list[tuple[int, str, tuple]] = []
        self._since: dict[str, tuple[datetime, float]] = {}  # the subscription, by the clock and by the time that passes
        self._lags: dict[str, timedelta] = {}
        self._losses: dict[str, TickLoss] = {}
        self._active: frozenset[str] = frozenset()
        self._registered = False
        self.session_down = session_down

    def start(self) -> None:
        if not self._registered:
            self.facade.set_on_tick_stk_v1_callback(self.on_tick)
            self.facade.set_on_tick_fop_v1_callback(self.on_tick)
            self.facade.set_session_down_callback(self.session_down)
            self._registered = True

    def set_active(self, instrument_ids: set[str]) -> None:
        with self._lock:
            self._active = frozenset(instrument_ids)
            self._ticks = deque(tick for tick in self._ticks if tick.instrument_id in self._active)
            self._waiting = [row for row in self._waiting if row[2].instrument_id in self._active]
            heapify(self._waiting)
            made = (self.clock.now(), self.elapsed())
            self._since = {key: self._since.get(key, made) for key in self._active}
            self._lags = {key: lag for key, lag in self._lags.items() if key in self._active}
            self._losses = {key: loss for key, loss in self._losses.items() if key in self._active}

    def lag(self, instrument_id: str) -> timedelta:
        """How much too early the clock dated the subscription: what the first trade is ahead of it, and what it was set since."""
        return self._lags.get(instrument_id, timedelta(0))

    def hand_over(self, instrument_id: str) -> tuple[tuple[Tick, ...], TickLoss | None]:
        """Another reader takes the subscription over, as if it were made now.

        Its lag is measured anew: the clock may have been set since the first reader subscribed. What arrived before and has
        not been drained is returned; the trades are still delivered, and a loss is taken out, for they are of the first one.
        """
        with self._lock:
            waiting = (row[2] for row in sorted(self._waiting, key=lambda row: row[:2]))
            before = tuple(tick for tick in (*self._ticks, *waiting) if tick.instrument_id == instrument_id)
            self._since[instrument_id] = self.clock.now(), self.elapsed()
            self._lags.pop(instrument_id, None)
            return before, self._losses.pop(instrument_id, None)

    def on_tick(self, *args: object) -> None:
        """The single callback guard; never expose vendor exception text."""
        try:
            raw = args[-1]  # bind=False delivers (tick); a bound or legacy call is (context/exchange, tick)
            if not self.connected():
                return
            # A trial match (試撮: stocks 08:30-09:00, futures before each session) is a snapshot of the simulated
            # opening price with its cumulative simulated volume, not a trade: it must not reach quotes, tape or bars.
            if getattr(raw, 'simtrade', False) is True:
                return
            instrument_id = self.by_code[sdk_text(sdk_value(raw, 'code'))]
            with self._lock:
                if instrument_id not in self._active:
                    return
            tick = self.tick_normalizer(raw, instrument_id, _NOT_ORDERED_YET, self.resolver)
            now = self.clock.now()
            if tick.source_at - now <= MAX_CLOCK_BEHIND:
                self.on_accepted(raw, tick)
            with self._lock:
                if instrument_id not in self._active:
                    return
                self._release(now)  # what waited goes before what came later
                ahead = tick.source_at - now
                if instrument_id not in self._lags:
                    made, at = self._since[instrument_id]
                    moved = now - made - timedelta(seconds=self.elapsed() - at)
                    self._lags[instrument_id] = max(moved + min(max(ahead, timedelta(0)), MAX_CLOCK_BEHIND), timedelta(0))
                if ahead > MAX_CLOCK_BEHIND:
                    self._lose(tick, CLOCK_BEHIND)
                elif len(self._ticks) + len(self._waiting) >= self.limit:
                    self._lose(tick, 'tick_queue_overflow')
                elif ahead > timedelta(0):
                    heappush(self._waiting, (tick.source_at, next(self._arrival), tick))
                else:
                    self._ticks.append(replace(tick, received_at=now))
            if ahead > timedelta(0):
                self._report(ahead)
        except Exception as error:
            self._refused(error.code if isinstance(error, DomainError) else type(error).__name__)

    def _refused(self, reason: str) -> None:
        self._diagnostic('refused: ' + reason, logging.ERROR, 'Shioaji tick callback rejected (%s); delivery continues', reason)

    def _diagnostic(self, key: str, level: int, message: str, *args: object) -> None:
        with self._lock:
            if key in self._reported:
                return
            self._reported.add(key)
            if self.defer_diagnostics:
                self._deferred_logs.append((level, message, args))
                return
        logger.log(level, message, *args)

    def flush_diagnostics(self) -> None:
        with self._lock:
            rows, self._deferred_logs = self._deferred_logs, []
        for level, message, args in rows:
            logger.log(level, message, *args)

    def _lose(self, tick: Tick, code: str) -> None:
        previous = self._losses.get(tick.instrument_id)
        self._losses[tick.instrument_id] = TickLoss(
            tick.instrument_id,
            min(previous.first_source_at, tick.source_at) if previous else tick.source_at,
            max(previous.last_source_at, tick.source_at) if previous else tick.source_at,
            previous.count + 1 if previous else 1,
            code,
        )

    def _release(self, now: datetime) -> None:
        """Hand over what the clock has reached. The Tick itself still refuses a receipt before its trade."""
        while self._waiting and self._waiting[0][0] <= now:
            self._ticks.append(replace(heappop(self._waiting)[2], received_at=now))
        while self._waiting and self._waiting[0][0] - now > MAX_CLOCK_BEHIND:  # the clock was set back meanwhile
            self._lose(heappop(self._waiting)[2], CLOCK_BEHIND)

    def _report(self, ahead: timedelta) -> None:
        kind = 'refused' if ahead > MAX_CLOCK_BEHIND else 'held back'
        self._diagnostic(kind, logging.WARNING, 'The clock of this computer is at least %.3f s behind the exchange; trades are %s', ahead.total_seconds(), kind)

    def drain_ticks(self, max_items: int) -> tuple[Tick, ...]:
        integer(max_items, 'tick drain budget')
        with self._lock:
            self._release(self.clock.now())
            return tuple(self._ticks.popleft() for _ in range(min(max_items, len(self._ticks))))

    def drain_tick_losses(self) -> tuple[TickLoss, ...]:
        with self._lock:
            result = tuple(self._losses.values())
            self._losses.clear()
            return result
