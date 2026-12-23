"""Compose local alerts with the market session, tick stream and durable history."""

from datetime import datetime, timedelta
from functools import partial
from typing import Callable
from zoneinfo import ZoneInfo
from threading import RLock
from time import monotonic

from quantlab.trading.adapters.shioaji.scanner_stream import ShioajiScannerStream
from quantlab.trading.adapters.storage.alert_store import JsonAlertStore
from quantlab.trading.application.alert_contracts import AlertCommand, AlertSnapshot
from quantlab.trading.application.alert_observer import AlertTickObserver
from quantlab.trading.application.alert_service import AlertService
from quantlab.trading.application.contracts import MarketWatchView
from quantlab.trading.domain.live_bars import LiveBar
from quantlab.trading.domain.ticks import Tick
from quantlab.trading.domain.validation import DomainError

_HISTORY_RETRY_SECONDS = 10.0


class RuntimeAlerts:
    """Serialize alert mutations without acquiring the runtime's composition lock.

    Rules read the market while this lock is held, so the order is alerts first, market second. Whatever the market
    calls under its own lock (on_tick, on_bars, save_watchlist) must therefore never wait for this lock.
    Persistence and indicators belong to their existing adapter/application owners.
    """

    def __init__(self, bundle):
        self.market = bundle.market_terminal
        self.connection = bundle.market_connection
        self.lock = RLock()
        self.service = AlertService(JsonAlertStore(bundle.launch.root), now=self.market.now())
        self.service.watchlist = self.market.watchlist
        self.observer = AlertTickObserver(self.service, self._facts, self._history, self._backfilling)
        self._scanner: ShioajiScannerStream | None = None
        self._arrived: dict[str, list[Callable[[], tuple]]] = {}  # handed over since the last round, by instrument
        # What waits for its turn, oldest instrument first, each with the quote table of the round it arrived in.
        self._pending: dict[str, list[tuple[dict[str, MarketWatchView], Callable[[], tuple]]]] = {}
        self._warning_before_failure: str | None = None
        self._history_retry_at: dict[str, float] = {}
        self._history_was_read = False  # in this round
        self._views: dict[str, MarketWatchView] = {}  # the quote table that belongs to the fact under evaluation

    def _facts(self, instrument_id):
        """None for an instrument the screen no longer shows; an edit can remove it at any moment."""
        return self._views.get(instrument_id)

    def _history(self, instrument_id):
        if monotonic() < self._history_retry_at.get(instrument_id, 0.0):
            raise DomainError('kline_store_unavailable', 'unreadable history, asked again later')
        now = self.market.now()
        with self.market.store_access():  # a refusal here costs nothing and is not remembered
            self._history_was_read = True
            try:
                return self.market.store.read(instrument_id, now - timedelta(days=self.market.history.settings.daily_lookback_days), now)
            except (DomainError, OSError) as error:
                # A damaged year takes long to fail, and this thread also sends protective exits.
                if not isinstance(error, DomainError) or error.code != 'kline_store_checking':
                    self._history_retry_at[instrument_id] = monotonic() + _HISTORY_RETRY_SECONDS
                raise

    def _backfilling(self, instrument_id):
        return self.market.history.is_backfilling(instrument_id)

    def execute(self, command: AlertCommand) -> AlertSnapshot:
        with self.lock:
            return self.service.execute(command)

    def record_sector(self, alert):
        """A sector alert enters the same log as rule alerts; its click-through target is the group."""
        from datetime import timedelta
        from decimal import Decimal
        from uuid import uuid4

        from quantlab.trading.domain.alerts import AlertEvent, AlertKind

        kind = AlertKind.SECTOR_BURST if alert.kind == 'BURST' else AlertKind.SECTOR_FLOW
        eok = Decimal(10**8)
        label = alert.at.astimezone(ZoneInfo('Asia/Taipei')).strftime('%H:%M')
        if alert.kind == 'BURST':
            args = (
                label,
                alert.group_name,
                alert.direction,
                f'{Decimal(alert.amount) / eok:.1f}',
                f'{Decimal(alert.baseline) / eok:.1f}',
                f'{alert.ratio:.1f}',
            )
        else:
            args = (
                label,
                alert.group_name,
                alert.direction,
                'x',
                str(alert.baseline),
                f'{Decimal(alert.amount) / eok:.1f}',
                f'{Decimal(alert.detail) / eok:.1f}',
                str(alert.monitored),
                str(alert.members),
            )
        event = AlertEvent(
            str(uuid4()),
            'sector.' + alert.kind.lower(),
            kind,
            'SECTOR:' + alert.group_id,
            alert.at + timedelta(minutes=1),
            alert.ratio,
            'alert.event.' + kind.value.lower(),
            args,
        )
        with self.lock:
            self.service.record_event(event)

    def record_screen(self, instrument, condition, at):
        """A condition-triggered K-line download enters the same log; its click-through target is the stock."""
        from uuid import uuid4

        from quantlab.trading.domain.alerts import AlertEvent, AlertKind

        event = AlertEvent(
            str(uuid4()),
            'screen.' + condition.lower(),
            AlertKind.SCREEN_DOWNLOAD,
            instrument.instrument_id,
            at,
            None,
            'alert.event.screen_download',
            (condition, instrument.code, instrument.name),
        )
        with self.lock:
            self.service.record_event(event)

    def poll(self):
        """Evaluate what the market poll handed over, and the scanner.

        A fault ends the round and costs that instrument its waiting facts; the others wait for the next round. A lasting
        fault therefore neither silences the others nor lets the facts pile up. Without a quote table nothing can be judged, so
        a market that cannot give one costs the facts of that round, and what already waits keeps its own.

        A round also ends after it has read the history of one instrument. That takes seconds, happens for every watched
        instrument when the market opens, and this thread sends the protective exits between two rounds. A fact that waits
        keeps the quote table of its own round: judged by a later one, a trade that was live would count as delayed.
        """
        with self.lock:
            arrived, self._arrived = self._arrived, {}
            self._history_was_read = False
            emitted = []
            try:
                if arrived:
                    views = {view.instrument_id: view for view in self.market.views()}
                    for instrument_id, facts in arrived.items():
                        self._pending.setdefault(instrument_id, []).extend((views, evaluate) for evaluate in facts)
                while self._pending and not self._history_was_read:
                    for views, evaluate in self._pending.pop(next(iter(self._pending))):
                        self._views = views
                        emitted.extend(evaluate())
            finally:  # the scanner has its turn in every round, whatever happened to an instrument
                emitted.extend(self.service.poll_scanner())
            if self._warning_before_failure is not None:
                self.service.warning, self._warning_before_failure = self._warning_before_failure, None
            return tuple(emitted)

    def poll_failed(self):
        with self.lock:
            if self._warning_before_failure is None:
                self._warning_before_failure = self.service.warning
            self.service.warning = 'alert.scanner_gap'

    def save_watchlist(self, save, requested):
        save(requested)
        self.service.watchlist = requested  # one assignment, without the lock: see the class comment

    def on_tick(self, tick: Tick, bars: tuple[LiveBar, ...]):
        """Called inside the market poll, so it only takes the facts: a rule or its storage must never fail that poll.

        The thread that polls the market also evaluates the alerts, so the hand-over needs no lock.
        """
        self._arrived.setdefault(tick.instrument_id, []).append(partial(self._observe_tick, tick, bars))

    def on_bars(self, instrument_id: str, bars: tuple[LiveBar, ...], now: datetime, trade_date):
        self._arrived.setdefault(instrument_id, []).append(partial(self._observe_bars, instrument_id, bars, now, trade_date))

    def _observe_tick(self, tick: Tick, bars: tuple[LiveBar, ...]):
        if self._backfilling(tick.instrument_id):
            return ()
        return self.observer.on_tick(tick, bars)

    def history_completed(self, instrument_id: str):
        with self.lock:
            self._history_retry_at.pop(instrument_id, None)
            self.observer.reset(instrument_id)

    def _observe_bars(self, instrument_id: str, bars: tuple[LiveBar, ...], now: datetime, trade_date):
        if not self.market.session.connected or self._backfilling(instrument_id):
            return ()
        # Session-end final bars remain eligible after the clock closes.
        facts = self._facts(instrument_id)
        if facts is None or facts.health.freshness not in ('LIVE', 'CLOSED'):
            return ()
        return self.observer.on_bars(instrument_id, bars, now, trade_date)

    def _forget_session(self):
        self._arrived.clear()
        self._pending.clear()
        self._history_retry_at.clear()
        self.observer = AlertTickObserver(self.service, self._facts, self._history, self._backfilling)

    def connected(self, session):
        with self.lock:
            self._forget_session()  # again: the market may have polled once more after disconnected()
            self._detach_scanner()
            try:
                self._scanner = ShioajiScannerStream(session.facade, session.sdk_module)
            except (session.sdk_module.ShioajiError, OSError):
                raise DomainError('market_data_not_connected', 'scanner callback registration') from None
            self.service.set_scanner(self._scanner)
            self.service.watchlist = self.market.watchlist

    def _detach_scanner(self):
        scanner, self._scanner = self._scanner, None
        try:
            if scanner is not None:
                scanner.close()
        except DomainError:
            # Logout follows this callback and releases any rejected unsubscribe.
            self.service.warning = 'alert.scanner_gap'
        finally:
            self.service.scanner = None

    def disconnected(self):
        with self.lock:
            self._detach_scanner()
            self._forget_session()


def attach_alerts(bundle):
    alerts = RuntimeAlerts(bundle)
    market, connection = bundle.market_terminal, bundle.market_connection
    old_tick, old_bars = market.on_tick, market.on_bars
    old_connected, old_disconnected = connection.on_connected, connection.on_disconnected
    old_save = market.save_watchlist
    old_complete = market.history.on_complete

    def on_tick(tick, bars):
        old_tick(tick, bars)
        alerts.on_tick(tick, bars)

    def on_bars(instrument_id, bars, now, trade_date):
        old_bars(instrument_id, bars, now, trade_date)
        alerts.on_bars(instrument_id, bars, now, trade_date)

    def connected(session):
        old_connected(session)
        alerts.connected(session)

    def disconnected():
        alerts.disconnected()
        old_disconnected()

    def history_completed(instrument_id):
        old_complete(instrument_id)
        alerts.history_completed(instrument_id)

    market.on_tick, market.on_bars = on_tick, on_bars
    market.save_watchlist = lambda requested: alerts.save_watchlist(old_save, requested)
    connection.on_connected, connection.on_disconnected = connected, disconnected
    market.history.on_complete = history_completed
    bundle.alerts = alerts
