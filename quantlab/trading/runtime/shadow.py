"""Compose the shadow record with the market terminal and give it a thread of its own.

It receives trades and finished minutes and reads the K-line store. It is handed nothing that can order and no way back
into the program: what it needs to know besides comes as plain values the market thread hands over (``Facts``). The
architecture tests prove this along the imports and along the objects.

A fault stops here: the record says STOPPED and why, and quotes, reconciliation and exits go on.
"""

from datetime import date, datetime, time, timedelta
import logging
from threading import Event, Thread

from quantlab.build_info import build_commit
from quantlab.trading.adapters.storage.shadow_store import ShadowStore
from quantlab.trading.application.research_strategy_board import ResearchStrategyBoard
from quantlab.trading.application.research_strategy_contracts import REFETCH_PRIORITY
from quantlab.trading.application.shadow_contracts import ShadowQuery, ShadowView
from quantlab.trading.application.shadow_record import ShadowRecorder
from quantlab.trading.domain.research_strategies import TAIPEI, SessionSet
from quantlab.trading.domain.shadow_events import INSTRUMENT_ID, session_end, session_open
from quantlab.trading.domain.validation import DomainError
from quantlab.trading.domain.watch import watch_future

logger = logging.getLogger(__name__)
_IDLE_SECONDS = 0.5
_CLOSE_SECONDS = 1.5  # the program closes within two seconds
_CALENDAR_DAYS = 420  # more than the record looks back to judge a day
_DATES_EVERY = timedelta(minutes=1)
_NOT_CONNECTED = 'market_data_not_connected'


class Facts:
    """What the record may know of the rest of the program: values the market thread writes and the record reads."""

    def __init__(self) -> None:
        self.subscription_code = _NOT_CONNECTED
        self.backfilling = False
        self.settlements: frozenset[date] | None = None
        self.first_day = date.max  # of the calendar looked up; a day before it counts by its weekday
        self.trading_days: frozenset[date] = frozenset()
        self.wanted: date | None = None  # the one value the record writes: a day it would like to have downloaded again

    def ask_again(self, day: date) -> None:
        self.wanted = day

    def subscription(self) -> str:
        return self.subscription_code

    def history_pending(self) -> bool:
        return self.backfilling

    def settlement_days(self) -> frozenset[date]:
        if self.settlements is None:
            raise DomainError('settlement_days_unavailable', 'the settlement days have not been handed over')
        return self.settlements

    def previous_trading_day(self, day: date) -> date:
        current = day - timedelta(days=1)
        while current not in self.trading_days and (current >= self.first_day or current.weekday() >= 5):
            current -= timedelta(days=1)
        return current


class _HandOver:
    """The one side of the facts that reaches into the program; it stays with the market thread."""

    def __init__(self, facts: Facts, bundle) -> None:
        self.facts, self.market, self.history, self.board = facts, bundle.market_terminal, bundle.market_history, bundle.research_strategies
        self._dates_at: datetime | None = None
        self._calendar_of: date | None = None
        self._failed = ''

    def __call__(self) -> None:
        """Run on every round of the market thread; nothing of it may fail that round."""
        try:
            self._hand_over()
        except Exception as error:  # the record's own needs: a fault of them stays out of quotes and trading
            if type(error).__name__ != self._failed:
                self._failed = type(error).__name__
                logger.error('shadow record facts not handed over (%s)', self._failed)

    def _hand_over(self) -> None:
        self.facts.subscription_code = self.market.observed_code
        progress = self.history.progress(INSTRUMENT_ID)  # without waiting for its lock
        if progress is not None:
            self.facts.backfilling = progress[0]
        wanted = self.facts.wanted
        if wanted is not None and self.market.session.connected:
            self.facts.wanted = None
            # All of that session once more, although it is marked as downloaded, and after whatever anybody else waits for.
            self.history.request(watch_future('TMFR1'), session_open(wanted), session_end(wanted, False), REFETCH_PRIORITY, force=True)
        now = self.market.now()
        if self._dates_at is not None and now < self._dates_at:
            return
        self._dates_at = now + _DATES_EVERY
        self.facts.settlements = frozenset(self.board.settlement_days())
        today = now.astimezone(TAIPEI).date()
        if self._calendar_of != today:
            is_trading_day = self.board.is_trading_day or (lambda day: day.weekday() < 5)
            days = (today - timedelta(days=back) for back in range(_CALENDAR_DAYS))
            self.facts.trading_days = frozenset(day for day in days if is_trading_day(day))
            self.facts.first_day = today - timedelta(days=_CALENDAR_DAYS - 1)
            self._calendar_of = today


class ShadowRuntime:
    def __init__(self, recorder: ShadowRecorder, *, autostart: bool = True):
        self.recorder = recorder
        self._stopped = Event()
        self._thread = Thread(target=self._run, name='shadow-record', daemon=True) if autostart else None
        if self._thread is not None:
            self._thread.start()

    @property
    def alive(self) -> bool:
        return self._thread is None or self._thread.is_alive()

    def view(self, query: ShadowQuery) -> ShadowView:
        return self.recorder.view(query)

    def turn(self, timeout: float = 0.0) -> None:
        """One thing handed over and whatever is due; the outermost boundary of the shadow thread."""
        for work in (lambda: self.recorder.step(timeout), self.recorder.periodic):
            try:
                work()
            except Exception as error:
                try:
                    self.recorder.failed(error)
                except Exception as second:  # the thread must survive whatever fails while it reports a failure
                    logger.error('shadow record failure not recorded (%s)', type(second).__name__)

    def _run(self) -> None:
        while not self._stopped.is_set():
            self.turn(_IDLE_SECONDS)

    def close(self) -> None:
        self._stopped.set()
        self.recorder.wake()
        if self._thread is not None:
            self._thread.join(_CLOSE_SECONDS)
            if self._thread.is_alive():
                return  # still writing: SQLite keeps what was committed when the process ends
        self.recorder.store.close()


def attach_shadow(bundle, *, autostart: bool = True) -> ShadowRuntime:
    """Record the shadow decisions of the market terminal of ``bundle``; the research board must be attached."""
    market, connection = bundle.market_terminal, bundle.market_connection
    facts = Facts()
    hand_over = _HandOver(facts, bundle)

    store, now = bundle.kline_store, market.now  # nothing below may hold the bundle

    def history_sessions(day: date) -> SessionSet:
        # A new board each time: one that is kept answers from its cache until the last stored minute changes, and a day
        # before that can be completed without that.
        with store.reader() as bars:  # some two hundred and eighty reads, while the daily strategies need the store
            board = ResearchStrategyBoard(bars, facts.settlement_days, now)
            return board.load_sessions(INSTRUMENT_ID, now=datetime.combine(day, time(), TAIPEI)).sessions

    recorder = ShadowRecorder(
        ShadowStore(bundle.launch.root / 'market' / 'shadow_record.sqlite3'),
        store,
        settlement_days=facts.settlement_days,
        history_sessions=history_sessions,
        previous_trading_day=facts.previous_trading_day,
        history_pending=facts.history_pending,
        ask_again=facts.ask_again,
        subscription=facts.subscription,
        now=now,
        commit=build_commit(),
    )
    shadow = ShadowRuntime(recorder, autostart=autostart)
    old_disconnected = connection.on_disconnected

    def disconnected():
        facts.subscription_code = _NOT_CONNECTED
        recorder.offer_note(_NOT_CONNECTED)
        old_disconnected()

    market.on_observed_tick, market.on_observed_bars = recorder.offer_tick, recorder.offer_bars
    market.on_observed_late, market.on_observed_round = recorder.offer_late, hand_over
    market.on_observed_loss = recorder.offer_loss
    connection.on_disconnected = disconnected
    market.observe(watch_future('TMFR1'))
    hand_over()
    bundle.shadow = shadow
    return shadow
