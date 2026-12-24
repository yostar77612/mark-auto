"""Compose independent watch history and subscriptions without an execution capability."""

from datetime import timedelta
from time import monotonic

from quantlab.trading.adapters.shioaji.tick_stream import CLOCK_BEHIND
from quantlab.trading.adapters.storage.kline_store import KlineStore
from .market_terminal_settings import MarketTerminalSettings
from quantlab.trading.application.history_sync import HistorySync
from quantlab.trading.application.market_terminal_service import MarketTerminalService
from quantlab.trading.domain.validation import DomainError

_CLOCK_WARNING_SECONDS = 60.0


class SessionBridge:
    """Resolve the explicitly connected generation, never construct or log in to it."""

    def __init__(self, connection):
        self.connection = connection
        # Set by the sector board: sees every drained tick and yields slots to higher-priority users.
        self.monitor = None
        self._clock_refused_at = float('-inf')

    @property
    def warning_code(self):
        """While trades are refused because of the clock, only the user can repair it."""
        return 'market_clock_behind' if self.connected and monotonic() - self._clock_refused_at < _CLOCK_WARNING_SECONDS else ''

    @property
    def connected(self):
        session = self.connection.session
        return session is not None and session.connected

    def _session(self):
        session = self.connection.session
        if session is None:
            raise DomainError('market_data_not_connected')
        return session

    def history(self, instrument, start, end):
        return self._session().history(instrument, start, end)

    def usage(self):
        return self._session().usage() if self.connected else None

    def _with_slot(self, action):
        """Indices, the selected stock and the watchlist outrank sector monitoring for subscription slots."""
        try:
            action()
        except DomainError as error:
            if error.code != 'subscription_limit_reached' or self.monitor is None or not self.monitor.release_one():
                raise
            action()

    def subscribe(self, instrument):
        if self.monitor is not None:
            self.monitor.claim(instrument.instrument_id)
        self._with_slot(lambda: self._session().subscribe(instrument))

    def unsubscribe(self, instrument_id):
        self._session().unsubscribe(instrument_id)

    def drain_ticks(self, limit):
        ticks = self._session().drain_ticks(limit)
        if self.monitor is not None and ticks:
            self.monitor.on_ticks(ticks)
        return ticks

    def clock_behind(self, instrument_id):
        stream = self._session().tick_stream if self.connected else None
        return stream.lag(instrument_id) if stream is not None else timedelta(0)

    def hand_over(self, instrument_id):
        return self._session().tick_stream.hand_over(instrument_id)

    def forget(self, instrument_id):
        """Give the slot up although the broker refused to end the delivery. What it still sends is refused by the stream."""
        session = self.connection.session
        if session is None:
            return
        session.subscriptions.pop(instrument_id, None)
        session.tick_stream.set_active(set(session.subscriptions))

    def renew(self, instrument):
        """Subscribe afresh what is subscribed, which reads its reference price again. The broker is not told to end it first:
        when it refuses the new subscription, the one there is goes on."""
        session, key = self._session(), instrument.instrument_id
        contract = session.subscriptions.pop(key, None)  # None in a new session that has not been given its subscriptions yet
        try:
            session.subscribe(instrument)
        except DomainError:
            if contract is not None:
                session.subscriptions[key] = contract
            session.tick_stream.set_active(set(session.subscriptions))
            raise

    def drain_tick_losses(self):
        losses = self._session().drain_tick_losses()
        if any(loss.code == CLOCK_BEHIND for loss in losses):
            self._clock_refused_at = monotonic()
        return losses

    def subscribe_bidask(self, instrument):
        self._with_slot(lambda: self._session().subscribe_bidask(instrument))

    def unsubscribe_bidask(self, instrument_id):
        self._session().unsubscribe_bidask(instrument_id)

    def bidask(self, instrument_id):
        return self._session().bidask(instrument_id) if self.connected else None

    def quote_details(self, instrument_id):
        if not self.connected:
            return {}
        details = self._session().quote_details(instrument_id)
        details['source'] = 'SHIOAJI_SIMULATION' if self.connection.settings.environment.value == 'BROKER_SIMULATION' else 'SHIOAJI_LIVE'
        return details


def attach_terminal(bundle):
    connection = bundle.market_connection
    preferences = MarketTerminalSettings(bundle.launch.root / 'settings.json', lock=connection.settings_lock)
    store = KlineStore(bundle.launch.root / 'market' / 'klines.sqlite3', background_check=True)
    bridge = SessionBridge(connection)
    history = HistorySync(store, bridge)
    service = MarketTerminalService(
        store,
        history,
        bridge,
        lambda: connection.directory.items,
        watchlist=preferences.watchlist,
        selected=preferences.selected,
        save_watchlist=preferences.save_watchlist,
        save_selected=preferences.save_selected,
        warning_code=lambda: connection.error or bridge.warning_code or store.warning_code,
        clock_behind=bridge.clock_behind,
    )
    service.active = connection.settings.enabled
    connection.on_connected = lambda session: service.connected()
    connection.on_disconnected = service.disconnected
    bundle.market_terminal, bundle.kline_store, bundle.market_history = service, store, history
    bundle.market_preferences = preferences
    bundle.session_bridge = bridge
    from .market_alerts import attach_alerts

    attach_alerts(bundle)

    from .sector_board import attach_sector

    attach_sector(bundle)

    # Defer sibling runtime composition, matching attach_alerts and attach_sector.
    from .research_strategies import attach_research_strategies

    attach_research_strategies(bundle)

    from .shadow import attach_shadow

    attach_shadow(bundle)  # after the board, whose settlement dates it shares

    from .notices import attach_notices

    attach_notices(bundle)
