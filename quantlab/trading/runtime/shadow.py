"""Compose the shadow record with the market terminal and give it a thread of its own.

It receives trades and finished minutes and reads the K-line store. It is handed nothing that can order: no gateway,
engine, execution or facade, which the architecture test proves along the imports.

A fault stops here: the record says STOPPED and why, and quotes, reconciliation and exits go on.
"""

from datetime import date, datetime, time
import logging
from threading import Event, Thread

from quantlab.build_info import build_commit
from quantlab.trading.adapters.storage.shadow_store import ShadowStore
from quantlab.trading.application.research_strategy_board import ResearchStrategyBoard
from quantlab.trading.application.shadow_contracts import ShadowQuery, ShadowView
from quantlab.trading.application.shadow_record import ShadowRecorder
from quantlab.trading.domain.research_strategies import TAIPEI, SessionSet
from quantlab.trading.domain.shadow_events import INSTRUMENT_ID
from quantlab.trading.domain.watch import watch_future

logger = logging.getLogger(__name__)
_IDLE_SECONDS = 0.5
_CLOSE_SECONDS = 1.5  # the program closes within two seconds


class ShadowRuntime:
    def __init__(self, recorder: ShadowRecorder, *, autostart: bool = True):
        self.recorder = recorder
        self._stopped = Event()
        self._thread = Thread(target=self._run, name='shadow-record', daemon=True) if autostart else None
        if self._thread is not None:
            self._thread.start()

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
    market, connection, history = bundle.market_terminal, bundle.market_connection, bundle.market_history
    settlement_days = bundle.research_strategies.settlement_days
    # A board of its own: the one the screen reads keeps its caches to the threads of its readers.
    board = ResearchStrategyBoard(bundle.kline_store, settlement_days, market.now)

    def history_sessions(day: date) -> SessionSet:
        return board.load_sessions(INSTRUMENT_ID, now=datetime.combine(day, time(), TAIPEI)).sessions

    recorder = ShadowRecorder(
        ShadowStore(bundle.launch.root / 'market' / 'shadow_record.sqlite3'),
        bundle.kline_store,
        settlement_days=settlement_days,
        history_sessions=history_sessions,
        history_pending=lambda: history.is_backfilling(INSTRUMENT_ID),
        subscription=lambda: market.observed_code,
        now=market.now,
        commit=build_commit(),
    )
    shadow = ShadowRuntime(recorder, autostart=autostart)
    old_disconnected = connection.on_disconnected

    def disconnected():
        recorder.offer_note('market_data_not_connected')
        old_disconnected()

    market.on_observed_tick, market.on_observed_bars = recorder.offer_tick, recorder.offer_bars
    connection.on_disconnected = disconnected
    market.observe(watch_future('TMFR1'))
    bundle.shadow = shadow
    return shadow
