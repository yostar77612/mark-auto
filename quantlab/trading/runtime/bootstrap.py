"""Host composition for local engines and explicit disconnected broker contexts."""

from dataclasses import dataclass, replace
from concurrent.futures import Future, wait
from contextlib import nullcontext
from datetime import date, datetime, timezone
from decimal import Decimal
import stat
from threading import Lock, RLock, Thread, current_thread
from time import monotonic
from typing import Callable, Protocol
from uuid import uuid4

from quantlab.trading.adapters.storage.ledger import Ledger
from quantlab.trading.application.contracts import (
    AccountView,
    MarketHealthView,
    MarketWatchView,
    OverviewMarketSummary,
    TradingFacade,
    UiAction,
    UiCommand,
    UiReceipt,
    UiState,
)
from quantlab.trading.application.codec import dumps, loads, register
from quantlab.trading.application.engine import TradingEngine
from quantlab.trading.application.facade import LocalFacade
from quantlab.trading.application.readiness_session import ReadinessSession
from quantlab.trading.domain.models import Environment, Market
from quantlab.trading.domain.validation import DomainError
from quantlab.trading.ports.storage import Journal, LeaseExpired
from .broker import FilesystemReferenceInspector, connect_profile_engine
from .config import RuntimeLaunch, RuntimeResources, load_profile, load_resources
from .gateway_cache import ReadOnlyGatewayCache


class WallClock:
    def now(self) -> datetime:
        return datetime.now(timezone.utc)


class EngineFactory(Protocol):
    """Trusted composition injection, never a module name from configuration.

    Called only by the explicit read-only connection action. It must return an
    already authenticated, read-only engine; any acquired resources on failure
    remain the factory's responsibility. Tests inject fault ports, not a broker.
    """

    def __call__(self, launch: RuntimeLaunch, resources: RuntimeResources) -> TradingEngine: ...


@dataclass(frozen=True)
class PublicVersionState:
    environment: Environment
    configuration_id: str
    account_refs: tuple[str, ...]
    high_water: int

    def __post_init__(self) -> None:
        if (
            self.environment is Environment.LOCAL
            or type(self.high_water) is not int
            or not 0 <= self.high_water <= 10**12
            or type(self.configuration_id) is not str
            or not self.configuration_id
            or type(self.account_refs) is not tuple
            or not self.account_refs
        ):
            raise DomainError('validation_failed', 'runtime public version checkpoint')


register(PublicVersionState)


def preview_preflight_receipt(bundle: 'RuntimeBundle', command: UiCommand) -> UiReceipt:
    """The broker checklist as it reads now: nothing is recorded, latched or versioned, so no version stamp is needed.

    Before an account is chosen and the manual book is enabled there is no engine at all; the facts collector then
    reports connection and session as they are and everything that needs an engine as not ready, which is exactly
    what the owner should read, so the preview does not wait for one.
    """
    from datetime import datetime, timezone
    from zoneinfo import ZoneInfo

    from quantlab.trading.application.errors import ERROR_TABLE
    from quantlab.trading.application.preflight import build_preflight
    from .preflight import sinopac_preflight_facts

    if type(command.account_ref) is not str:
        return UiReceipt(False, 'validation_failed', '')
    with bundle.lock:
        engine = bundle.engine
        if bundle.closing or bundle.closed or bundle.control_failed or bundle.sinopac_connection is None:
            return UiReceipt(False, 'capability_missing', '')
    try:
        reference = command.account_ref or (engine.state.account_ref if engine is not None else '')
        if not reference:
            return UiReceipt(False, 'validation_failed', '')
        facts = sinopac_preflight_facts(bundle, reference)
        if engine is not None and reference in engine.gateways:
            with engine.lock:
                view = build_preflight(reference, engine.state.trading_day, engine.clock.now(), engine.configuration.environment, facts)
        else:
            # Without an engine nothing here can judge the session calendar: say unknown, not a red 'closed', once connected.
            if facts.connected and facts.service_open is False:
                facts = replace(facts, service_open=None)
            now = datetime.now(timezone.utc)
            view = build_preflight(reference, now.astimezone(ZoneInfo('Asia/Taipei')).date(), now, bundle.launch.environment, facts)
        return UiReceipt(True, 'completed', '', '', view)
    except DomainError as error:
        entry = ERROR_TABLE.get(error.code, ERROR_TABLE['operation_failed'])
        return UiReceipt(False, error.code, entry.explanation + ' ' + entry.action)


class Beside:
    """Work that may wait for the K-line store or the broker, for callers that may not wait for either.

    One piece at a time, each on a thread of its own. While one is late nobody waits for it, and no other begins."""

    def __init__(self, name: str):
        self.name = name
        self._turn, self._late = Lock(), False

    def run(self, work: Callable[[], object], seconds: float) -> Future | None:
        """The finished work, or None when it is not done in time; it is then finished all the same."""
        until = monotonic() + seconds
        if not self._turn.acquire(timeout=0 if self._late else seconds):
            return None
        self._late = False
        done: Future = Future()

        def do() -> None:
            try:
                done.set_result(work())
            except BaseException as error:  # raised to whoever asks for the result
                done.set_exception(error)
            finally:
                self._turn.release()

        try:
            Thread(target=do, name=self.name, daemon=True).start()
        except RuntimeError:
            self._turn.release()
            raise
        if wait((done,), max(0.0, until - monotonic())).not_done:
            self._late = True
            return None
        return done


# A snapshot waits no longer than this for the market part, of which it then shows the round before.
_MARKET_VIEW_SECONDS = 0.3


@dataclass(frozen=True)
class MarketSeen:
    views: tuple[MarketWatchView, ...]
    health: OverviewMarketSummary
    revision: int
    connection: str


@dataclass
class RuntimeBundle:
    launch: RuntimeLaunch
    facade: TradingFacade
    journals: tuple[Journal, ...]
    engine: TradingEngine | None = None
    resources: RuntimeResources | None = None
    engine_factory: EngineFactory | None = None
    version_journal: Journal | None = None
    connect_timeout: float = 8.0
    market_terminal: object | None = None
    alerts: object | None = None
    sector: object | None = None
    sector_poller: object | None = None
    sector_groups: object | None = None
    sector_settings: object | None = None
    sector_minute_store: object | None = None
    screener: object | None = None
    screener_board: object | None = None
    research_strategies: object | None = None
    shadow: object | None = None  # M12-A: view(query) and close(); it never holds a gateway or the engine
    notices: object | None = None  # M12-B: view(query) and close(); it never holds a gateway or the engine
    loop_faults: object | None = None  # what the loops of the server met, for the notices
    market_daily_store: object | None = None
    market_daily_backfill: object | None = None
    market_preferences: object | None = None
    session_bridge: object | None = None
    sinopac_factory: object | None = None
    secret_resolver: object | None = None
    resource_factory: object | None = None
    sinopac_clock: object | None = None

    def __post_init__(self) -> None:
        if type(self.connect_timeout) not in (int, float) or not 0 < self.connect_timeout <= 8:
            raise DomainError('validation_failed', 'bounded readonly connection deadline required')
        from .watchlist_settings import WatchlistSettings

        self.watch_settings = WatchlistSettings(self.launch.root / 'settings.json')
        from .market_connection import MarketConnection

        if self.launch.sinopac:
            from .sinopac_connection import SinopacConnection, default_factory

            self.market_connection = SinopacConnection(
                self.launch.root,
                factory=self.sinopac_factory or default_factory,
                secrets=self.secret_resolver,
                resource_factory=self.resource_factory,
                environment=self.launch.environment,
                clock=self.sinopac_clock,
                ledger_state_reader=self._fee_ledger_probe,
            )
        else:
            self.market_connection = MarketConnection(self.launch.root)
        self.sinopac_connection = self.market_connection if self.launch.sinopac else None
        self.manual_runtime = None
        self.automatic_runtime = None
        if self.sinopac_connection is not None:
            from .manual_trading import ManualRuntime
            from .automatic import AutomaticRuntime

            self.manual_runtime = ManualRuntime(self)
            self.wake_facts = self.manual_runtime.wake_facts
            self.automatic_runtime = AutomaticRuntime(self)
        if self.engine is not None:
            self.watch_settings.restore(self.engine)
        # Every command and snapshot needs this lock, so nothing under it, or under the engine's, may wait for the market
        # terminal, its history or the K-line store: see _market and _market_command.
        self.lock = RLock()
        self.market_commands = Lock()  # taken before self.lock
        self.market_beside, self.market_seen = Beside('markauto-market-view'), None
        self.version_offset = 0
        self.transitioning = False
        self.closing = False
        self.resources_closed = False
        self.minute_research_active = None
        self.minute_research_retiring = None
        self.cleanup_unconfirmed = False
        self.legacy_disconnected = False
        self.legacy_disconnecting = False
        self.legacy_cleanup_unconfirmed = False
        self.control_failed = False
        self.connection_attempt = ''
        self.connection_deadline = 0.0
        self.connection_threads: set[Thread] = set()
        self.query_caches: tuple[ReadOnlyGatewayCache, ...] = ()
        self.query_instruments: tuple[str, ...] = ()
        self.quote_cursor = 0
        self.version_sequence = 0
        self.high_water = -1
        if self.version_journal is not None:
            for event in self.version_journal.replay():
                checkpoint = loads(event.payload)
                if (
                    not isinstance(checkpoint, PublicVersionState)
                    or checkpoint.environment is not self.launch.environment
                    or checkpoint.configuration_id != self.configuration_id
                    or checkpoint.account_refs != self.checkpoint_accounts
                    or checkpoint.high_water < self.high_water
                ):
                    raise DomainError('startup_workspace_incompatible', 'runtime public version context changed')
                self.high_water = checkpoint.high_water
                self.version_sequence = event.sequence
            self.version_offset = max(0, self.high_water + 1 - self.facade.snapshot().version)

    def _fee_ledger_probe(self):
        from .stock_maintenance import probe_engine_ledger

        with self.lock:
            engine = self.engine
        return probe_engine_ledger(engine, self.launch.root)

    def research_stocks(self, reference: str, start: date, end: date, *, stock_kind: str, day_trade=False, cancelled=lambda: False):
        """Explicit local research over this host's M1 store and selected strategy.

        Snapshot only under the writer lock; computation/evidence publication
        use a separate journal and never enable a strategy or connect a broker.
        """
        from .stock_research import run_stock_research

        with self.lock:
            if self.closing or self.engine is None:
                raise DomainError('capability_missing', 'an open strategy host is required for stock research')
            engine = self.engine
            with engine.lock:
                strategy = engine.strategy(reference)
                spec = engine.catalog.resolve(strategy.form.instrument_id)
                calendar, clock = engine.calendar, engine.clock
        return run_stock_research(
            self.launch.root,
            self.kline_store,
            strategy,
            spec,
            calendar,
            start,
            end,
            stock_kind=stock_kind,
            day_trade=day_trade,
            clock=clock,
            cancelled=lambda: self.closing or cancelled(),
        )

    @property
    def configuration_id(self) -> str:
        if self.launch.sinopac:
            return 'SINOPAC:' + self.launch.environment.value
        if self.resources is not None:
            return self.resources.profile.source_sha256
        if self.launch.environment is Environment.LOCAL:
            return ''
        return 'UNCONFIGURED:' + self.launch.environment.value + ':' + self.launch.account_ref

    def _checkpoint(self, version: int) -> None:
        if self.version_journal is None or version <= self.high_water:
            return
        value = PublicVersionState(self.launch.environment, self.configuration_id, self.checkpoint_accounts, version)
        try:
            event = self.version_journal.append(
                'runtime_public_version_published', dumps(value), datetime.now(timezone.utc), expected_sequence=self.version_sequence
            )
            if event.sequence != self.version_sequence + 1:
                raise DomainError('journal_failed', 'public version journal sequence mismatch')
        except LeaseExpired:
            raise
        except Exception as exc:
            self._control_failure()
            raise DomainError('journal_failed', 'public version cannot be durably published') from exc
        self.high_water, self.version_sequence = version, event.sequence

    def _control_failure(self) -> None:
        self.control_failed = True
        if self.engine is not None and not self.engine.storage_failed and (not self.engine.state.stopped or 'outcome_unknown' not in self.engine.state.issues):
            # A control-stamp failure is not a trade-journal failure. Stop new
            # exposure while preserving independently durable protective work.
            with self.engine.lock:
                self.engine._persist(
                    'runtime_control_unconfirmed',
                    replace(self.engine.state, stopped=True, issues=tuple(sorted(set((*self.engine.state.issues, 'outcome_unknown'))))),
                )

    @property
    def checkpoint_accounts(self) -> tuple[str, ...]:
        return (self.launch.account_ref,) if self.launch.sinopac else self.account_refs

    @property
    def account_refs(self) -> tuple[str, ...]:
        if self.launch.sinopac:
            return tuple(
                dict.fromkeys(
                    (
                        self.launch.account_ref,
                        *self.sinopac_connection.selected,
                        *(row['alias'] for row in self.sinopac_connection.preferences.known_accounts()),
                    )
                )
            )
        if self.resources is not None:
            config = self.resources.profile.configuration
            return tuple(ref for ref in (config.stock_account_ref, config.futures_account_ref) if ref)
        if self.engine is not None:
            return tuple(self.engine.gateways)
        return (self.launch.account_ref,)

    def candidates(self):
        from .auto_strategy import attach_auto_runtime

        with self.lock, self.engine.lock if self.engine is not None else nullcontext():
            attach_auto_runtime(self)
            if self.engine is None:
                raise DomainError('candidate_unavailable')
            return self.engine.auto_runtime.candidates()

    def _look_at_market(self) -> None:
        views = self.market_terminal.views()
        self.market_seen = MarketSeen(
            views, self.market_terminal.health(views), self.market_terminal.market_revision, self.market_connection.connection_status()
        )

    def _market(self) -> MarketSeen | None:
        """What the market terminal shows, or what it showed when it last answered, said to be as old as it is."""
        terminal = self.market_terminal
        if terminal is None or not terminal.active:
            return None
        done = self.market_beside.run(self._look_at_market, _MARKET_VIEW_SECONDS)
        if done is not None:
            done.result()
            return self.market_seen
        seen = self.market_seen
        if seen is None:
            blank = tuple(MarketWatchView(instrument_id=key, health=MarketHealthView(key)) for key in (*terminal.watchlist, terminal.selected))
            seen = MarketSeen(blank, OverviewMarketSummary(), 0, '')
        views = terminal.as_of_now(seen.views)
        health = replace(seen.health, instruments=tuple(view.health for view in views), has_warning=any(view.health.freshness != 'LIVE' for view in views))
        session, status = self.market_connection.session, self.market_connection.status
        lost = status == 'CONNECTED' and (session is None or not session.connected)
        return MarketSeen(views, health, seen.revision, 'DISCONNECTED' if lost else status)

    def snapshot(self, account_ref: str | None = None) -> UiState:
        market = self._market()
        with self.lock, self.engine.lock if self.engine is not None else nullcontext():
            self._expire_connection()
            if self.control_failed:
                raise DomainError('journal_failed', 'runtime control confirmation is unavailable')
            state = self.facade.snapshot()
            version = state.version + self.version_offset
            self._checkpoint(version)
            manual = self.manual_runtime.snapshot(account_ref or state.account_ref) if self.manual_runtime is not None else state.manual
            connection = self.sinopac_connection.snapshot() if self.sinopac_connection is not None else state.sinopac_connection
            if self.manual_runtime is not None:
                if self.engine is not None and self.engine.storage_failed:
                    manual = replace(
                        manual,
                        halted=True,
                        can_prepare=False,
                        can_preview=False,
                        can_submit=False,
                        can_test=False,
                        can_mutate=False,
                        reasons=tuple(sorted({*manual.reasons, 'engine_fault'})),
                    )
                connection = self.manual_runtime.connection_view(connection, manual)
            allocations = (
                {book.account_ref: book.capital for book in self.engine.state.manual_books}
                if self.manual_runtime is not None and self.engine is not None
                else {}
            )
            return replace(
                state,
                auto_strategies=tuple(row for row in state.auto_strategies if row.account_ref == (account_ref or state.account_ref)),
                watchlist=(
                    self.market_terminal.watchlist
                    if market is not None
                    else tuple(view.instrument_id for view in state.market_watch)
                    if self.watch_settings.watchlist is None
                    else self.watch_settings.watchlist
                ),
                market_watch=market.views if market is not None else state.market_watch,
                market_health=market.health if market is not None else state.market_health,
                market_revision=market.revision if market is not None else state.market_revision,
                market_connection=(
                    market.connection
                    if market is not None and self.sinopac_connection is None
                    else self.market_connection.connection_status()
                    if self.market_connection.settings.enabled or market is not None
                    else 'CONNECTING'
                    if self.transitioning
                    else 'CONNECTED'
                    if self.engine is not None
                    else 'DISCONNECTED'
                ),
                market_data_settings=self.market_connection.settings,
                market_data_error=self.market_connection.error,
                version=version,
                engine_state='CONNECTING' if self.transitioning else state.engine_state,
                configuration_id=self.configuration_id,
                sinopac_connection=connection,
                manual=manual,
                accounts=(
                    tuple(
                        AccountView(
                            item['alias'],
                            self.launch.environment,
                            Market(item['market']),
                            allocations.get(item['alias'], Decimal('0')),
                            'EXTERNAL_REQUIRED',
                        )
                        for item in self.sinopac_connection.preferences.known_accounts()
                    )
                    if self.sinopac_connection is not None
                    else state.accounts
                ),
            )

    @property
    def closed(self) -> bool:
        return self.engine.state.engine_closed if self.engine is not None else self.facade.state.engine_closed

    @staticmethod
    def wake_facts() -> None:
        """Before a command of the user that needs account facts of now; the manual runtime takes its place."""

    def execute(self, command: UiCommand) -> UiReceipt:
        from .automatic import PREPARATION_ACTIONS
        from .sinopac_connection import SINOPAC_ACTIONS

        if (
            isinstance(command, UiCommand)
            and command.correction is not None
            and command.action not in (UiAction.SURVEY_LEDGER_CORRECTION, UiAction.CONFIRM_LEDGER_CORRECTION)
        ):
            return UiReceipt(False, 'validation_failed', '')
        if isinstance(command, UiCommand) and (type(command.manual_no_admission) is not bool or command.manual_no_admission):
            if type(command.manual_no_admission) is not bool:
                return UiReceipt(False, 'validation_failed', '')
            if self.manual_runtime is None or not self.manual_runtime.handles(command) or self.closing or self.closed or self.control_failed:
                return UiReceipt(False, 'state_conflict', '')
            return self.manual_runtime.execute(command)
        if isinstance(command, UiCommand) and command.action in (UiAction.SURVEY_LEDGER_CORRECTION, UiAction.CONFIRM_LEDGER_CORRECTION):
            from .ledger_correction import execute_correction

            return execute_correction(self, command)
        if isinstance(command, UiCommand) and command.action is UiAction.DEPLOY:
            from .daily_deployment import prepare_daily_deployment

            prepared = prepare_daily_deployment(self, command)
            if prepared is not None:
                return prepared
        if isinstance(command, UiCommand) and command.action is UiAction.RESEARCH_MINUTES:
            from .minute_research_command import run_minute_command

            return run_minute_command(self, command)
        if isinstance(command, UiCommand) and command.action in PREPARATION_ACTIONS and self.automatic_runtime is None:
            return UiReceipt(False, 'production_orders_disabled' if self.launch.environment is Environment.LIVE else 'capability_missing', '')
        if self.automatic_runtime is not None and self.automatic_runtime.handles(command):
            if self.closing or self.closed or self.control_failed:
                return UiReceipt(False, 'state_conflict', '')
            self.wake_facts()
            return self.automatic_runtime.execute(command)
        if isinstance(command, UiCommand) and self.manual_runtime is not None and self.manual_runtime.handles(command):
            if self.closing or self.closed or self.control_failed:
                if self.control_failed and not self.closing and not self.closed and self.engine is not None:
                    from quantlab.trading.application.manual_trading import owner_exit_during_control_fault

                    if owner_exit_during_control_fault(self.engine.state, command):
                        from quantlab.trading.application.errors import ERROR_TABLE

                        text = ERROR_TABLE['journal_failed']
                        return UiReceipt(False, 'journal_failed', text.explanation + ' ' + text.action)
                return UiReceipt(False, 'state_conflict', '')
            self.wake_facts()
            return self.manual_runtime.execute(command)
        if isinstance(command, UiCommand) and command.action is UiAction.PREVIEW_PREFLIGHT and self.sinopac_connection is not None:
            return preview_preflight_receipt(self, command)
        if isinstance(command, UiCommand) and command.action is UiAction.CHECK_PREFLIGHT and self.sinopac_connection is not None:
            from quantlab.trading.application.preflight import record_preflight
            from quantlab.trading.application.errors import ERROR_TABLE
            from .preflight import sinopac_preflight_facts

            if type(command.expected_version) is not int or type(command.account_ref) is not str:
                return UiReceipt(False, 'validation_failed', '')
            with self.lock:
                engine, offset, owner = self.engine, self.version_offset, self.sinopac_connection
                if self.closing or self.closed or self.control_failed or engine is None or owner is None:
                    return UiReceipt(False, 'capability_missing', '')
            try:
                reference = command.account_ref or engine.state.account_ref
                with owner.lock:
                    view = owner.snapshot()
                    owner_stamp = view.environment, view.generation, view.revision, tuple(sorted(owner.selected)), owner.shared
                facts = sinopac_preflight_facts(self, reference)
                with self.lock, engine.lock, owner.lock:
                    view = owner.snapshot()
                    if (
                        self.closing
                        or self.closed
                        or self.control_failed
                        or self.engine is not engine
                        or self.sinopac_connection is not owner
                        or owner_stamp != (view.environment, view.generation, view.revision, tuple(sorted(owner.selected)), owner.shared)
                        or command.expected_version != engine.state.version + offset
                        or self.version_offset != offset
                    ):
                        raise DomainError('state_conflict')
                    record_preflight(engine, reference, facts)
                return UiReceipt(True, 'completed', '')
            except DomainError as error:
                entry = ERROR_TABLE.get(error.code, ERROR_TABLE['operation_failed'])
                return UiReceipt(False, error.code, entry.explanation + ' ' + entry.action)
        if isinstance(command, UiCommand) and (
            type(command.cancel_pending_fees) is not bool or (command.cancel_pending_fees and command.action is not UiAction.SAVE_AND_CONNECT_SINOPAC)
        ):
            return UiReceipt(False, 'validation_failed', '')
        if isinstance(command, UiCommand) and command.action in SINOPAC_ACTIONS:
            with self.lock:
                if self.closing or self.closed or command.expected_version != self.facade.snapshot().version + self.version_offset:
                    return UiReceipt(False, 'state_conflict', '')
            if self.sinopac_connection is None:
                if command.action is not UiAction.DISCONNECT_SINOPAC:
                    return UiReceipt(False, 'state_conflict', '')
                from .sinopac_legacy import disconnect_legacy

                return disconnect_legacy(self)
            receipt = self.sinopac_connection.execute(command)
            if receipt.accepted and self.market_terminal is not None and not command.cancel_pending_fees:
                self.market_terminal.active = True
            return receipt
        if isinstance(command, UiCommand) and (
            command.action in (UiAction.SAVE_MARKET_DATA_SETTINGS, UiAction.CONNECT_MARKET_DATA, UiAction.DISCONNECT_MARKET_DATA)
            or command.action is UiAction.SAVE_SETTINGS
            and command.watchlist is not None
        ):
            return self._market_command(command)
        # Keep the composition lock short. A research command can release the
        # engine's writer lock while its owned worker runs; host quoting stays live.
        with self.lock:
            if not isinstance(command, UiCommand) or not isinstance(command.action, UiAction) or type(command.expected_version) is not int:
                return UiReceipt(False, 'validation_failed', '')
            if self.control_failed:
                return UiReceipt(False, 'journal_failed', '')
            if self.transitioning and command.action not in (UiAction.STOP_NEW, UiAction.SHUTDOWN_ENGINE):
                return UiReceipt(False, 'state_conflict', '')
            # STOP and shutdown do not use the candidate/research runtime;
            # do not cold-import it with an urgent simulation control waiting.
            # The other actions/environments keep their original initialization.
            if self.launch.environment is not Environment.BROKER_SIMULATION or command.action not in (UiAction.STOP_NEW, UiAction.SHUTDOWN_ENGINE):
                from .auto_strategy import attach_auto_runtime

                attach_auto_runtime(self)
            facade, offset = self.facade, self.version_offset
            current = facade.snapshot().version + offset
            if command.expected_version != current:
                return UiReceipt(False, 'state_conflict', '')
            if self.transitioning and command.action in (UiAction.STOP_NEW, UiAction.SHUTDOWN_ENGINE):
                self.transitioning = False
                self.connection_attempt = ''  # A later completion cannot promote.
        return facade.execute(replace(command, expected_version=command.expected_version - offset))

    def _market_command(self, command: UiCommand) -> UiReceipt:
        """A change of the market connection or of the watchlist. It waits for the broker and the terminal, so it is made
        without the composition lock, which only checks it and counts it; another one waits and is then checked anew."""
        watch = command.action is UiAction.SAVE_SETTINGS
        with self.market_commands:
            with self.lock:
                if type(command.expected_version) is not int:
                    return UiReceipt(False, 'validation_failed', '')
                if self.control_failed:
                    return UiReceipt(False, 'journal_failed', '')
                if self.transitioning if watch else self.legacy_disconnecting or self.legacy_disconnected or self.legacy_cleanup_unconfirmed:
                    return UiReceipt(False, 'state_conflict', '')
                if self.closing or self.closed or command.expected_version != self.facade.snapshot().version + self.version_offset:
                    return UiReceipt(False, 'state_conflict', '')
                if watch and command.settings is not None:
                    return UiReceipt(False, 'validation_failed', '')
                if watch and (self.market_terminal is None or not self.market_terminal.active):
                    receipt = self.watch_settings.save(self.engine, command.watchlist)
                    if receipt.accepted:
                        self.version_offset += 1
                    return receipt
            if watch:
                try:
                    self.market_terminal.set_watchlist(command.watchlist)
                    receipt = UiReceipt(True, 'completed', '')
                except DomainError as exc:
                    from quantlab.trading.application.errors import ERROR_TABLE

                    error = ERROR_TABLE.get(exc.code, ERROR_TABLE['operation_failed'])
                    receipt = UiReceipt(False, exc.code, error.explanation + ' ' + error.action)
            else:
                receipt = self.market_connection.execute(command)
            if receipt.accepted:
                with self.lock:
                    self.version_offset += 1
                    if not watch and self.market_terminal is not None:
                        self.market_terminal.active = self.market_connection.settings.enabled
            return receipt

    def connect_read_only(self, command: UiCommand) -> UiReceipt:
        with self.lock:
            if not isinstance(command, UiCommand) or command.action is not UiAction.CONNECT_READ_ONLY or type(command.expected_version) is not int:
                return UiReceipt(False, 'validation_failed', '')
            if self.control_failed:
                return UiReceipt(False, 'journal_failed', '')
            if (
                self.closing
                or self.closed
                or self.legacy_disconnecting
                or self.legacy_disconnected
                or self.legacy_cleanup_unconfirmed
                or self.transitioning
                or self.connection_threads
                or command.expected_version != self.facade.snapshot().version + self.version_offset
            ):
                return UiReceipt(False, 'state_conflict', '')
            if self.launch.environment is Environment.LOCAL or self.engine is not None or self.engine_factory is None or self.resources is None:
                return UiReceipt(False, 'capability_missing', '')
            if isinstance(self.facade, ReadinessSession) and self.facade.state.settings != self.resources.profile.settings:
                return UiReceipt(False, 'state_conflict', '')
            attempt = uuid4().hex
            self.facade.begin_connection(attempt)
            self._checkpoint(self.facade.snapshot().version + self.version_offset)
            self.transitioning = True
            self.connection_attempt = attempt
            self.connection_deadline = monotonic() + self.connect_timeout
            worker = Thread(target=self._connect_worker, args=(attempt,), name='markauto-readonly-connect', daemon=True)
            self.connection_threads.add(worker)
            try:
                worker.start()
            except RuntimeError as exc:
                self.connection_threads.discard(worker)
                self.transitioning = False
                self.connection_attempt = ''
                self.facade.finish_connection(attempt, 'outcome_unknown')
                raise DomainError('outcome_unknown', 'owned connection worker did not start') from exc
            return UiReceipt(True, 'connection_pending', '')

    def _expire_connection(self) -> None:
        if self.transitioning and monotonic() >= self.connection_deadline:
            attempt = self.connection_attempt
            self.transitioning = False
            self.connection_attempt = ''
            if isinstance(self.facade, ReadinessSession):
                self.facade.finish_connection(attempt, 'outcome_unknown')

    @staticmethod
    def _discard_candidate(candidate: TradingEngine | None) -> None:
        if candidate is None:
            return
        try:
            if candidate.research_runner is not None:
                candidate.research_runner.close()
        finally:
            try:
                seen = set()
                for gateway in candidate.gateways.values():
                    if id(gateway) not in seen:
                        seen.add(id(gateway))
                        disconnect = getattr(gateway, 'disconnect', None)
                        if disconnect is not None:
                            try:
                                disconnect()
                            except Exception:
                                pass
            finally:
                candidate.journal.close()

    def _connect_worker(self, attempt: str) -> None:
        candidate = None
        adopted = False
        try:
            # Re-read every pinned byte immediately before the controlled entry.
            profile = load_profile(self.resources.profile.source_path, self.launch.environment)
            if profile.source_sha256 != self.resources.profile.source_sha256:
                raise DomainError('capability_missing', 'selected runtime profile changed')
            resources = load_resources(profile)
            candidate = self.engine_factory(self.launch, resources)
            if (
                candidate.configuration.environment is not self.launch.environment
                or set(candidate.gateways) != set(self.account_refs)
                or not candidate.configuration.read_only
                or candidate.configuration.broker_simulation_enabled
                or candidate.configuration.live_execution_enabled
            ):
                raise DomainError('capability_missing', 'connector must preserve readonly environment and explicit accounts')
            if candidate.simulation is not None:
                raise DomainError('capability_missing', 'broker contexts cannot adopt the local exchange controller')
            from .live_market import attach_market

            attach_market(candidate)
            self.watch_settings.restore(candidate)
            caches = {}
            for gateway in candidate.gateways.values():
                if id(gateway) not in caches:
                    scoped = tuple(ref for ref, port in candidate.gateways.items() if port is gateway)
                    caches[id(gateway)] = ReadOnlyGatewayCache(gateway, scoped, self.launch.environment, candidate.clock)
            candidate.gateways = {account: caches[id(gateway)] for account, gateway in candidate.gateways.items()}
            with self.lock:
                self._expire_connection()
                if self.closing or self.closed or self.control_failed or self.connection_attempt != attempt or not self.transitioning:
                    return
                old_version = self.facade.snapshot().version + self.version_offset
                self.facade.finish_connection(attempt)
                offset = max(0, old_version + 2 - candidate.state.version)
                self._checkpoint(candidate.state.version + offset)
                self.version_offset = offset
                self.engine, self.facade = candidate, LocalFacade(candidate)
                self.journals = (*self.journals, candidate.journal)
                self.resources = resources
                self.query_caches = tuple(caches.values())
                adopted = True
                self.transitioning = False
                self.connection_attempt = ''
        except DomainError as exc:
            with self.lock:
                if not self.closing and not self.closed and self.connection_attempt == attempt and isinstance(self.facade, ReadinessSession):
                    self.facade.finish_connection(attempt, exc.code)
                    self.transitioning = False
                    self.connection_attempt = ''
        except Exception:
            with self.lock:
                if not self.closing and not self.closed and self.connection_attempt == attempt and isinstance(self.facade, ReadinessSession):
                    self.facade.finish_connection(attempt, 'capability_missing')
                    self.transitioning = False
                    self.connection_attempt = ''
        finally:
            try:
                if not adopted:
                    self._discard_candidate(candidate)
            finally:
                with self.lock:
                    self.connection_threads.discard(current_thread())

    def heartbeat(self, report: Callable[[Exception], None] = lambda error: None) -> None:
        with self.lock:
            journals, engine = self.journals, self.engine
        now = datetime.now(timezone.utc)
        # Check every owner before reclaiming any expired lease.
        expired = []
        for recovering, batch in ((False, journals), (True, expired)):
            for journal in batch:
                trade = engine is not None and journal is engine.journal
                try:
                    if recovering:
                        if self.control_failed or (engine.storage_failed and not engine.lease_expired if engine else self.facade.storage_failed):
                            return
                        if trade:
                            with engine.lock:
                                engine.renew_writer()
                        else:
                            journal.reacquire(now)
                    elif trade and not engine.lease_expired:
                        with engine.lock:
                            engine.fence()
                    else:
                        journal.heartbeat(now)
                except LeaseExpired:
                    if recovering:
                        raise
                    expired.append(journal)
                except Exception as error:
                    report(error)
                    if trade or self.launch.environment is Environment.LOCAL:
                        engine.storage_failed = True
                        engine.lease_expired = False
                    else:
                        self._control_failure()

    def poll_market(self) -> None:
        if self.market_terminal is not None and not self.closing:
            self.market_terminal.poll()

    def poll_alerts(self) -> None:
        if self.alerts is not None and not self.closing:
            self.alerts.poll()

    def market_failed(self, code: str) -> None:
        """A failed display poll may have lost ticks: show it, and let no automatic strategy use the bars around it."""
        self.market_terminal.poll_failed(code)
        if self.automatic_runtime is not None:
            self.automatic_runtime.market_gap()

    def pump(self) -> None:
        with self.lock:
            self._expire_connection()
            engine = self.engine
        if self.closing or engine is None or engine.state.engine_closed or engine.storage_failed:
            return
        if self.manual_runtime is not None:
            # Cache-only market ingestion is independent of the account query worker.
            self.manual_runtime.pump_quotes(engine)
            from quantlab.trading.application.sessions import synchronize_session

            with engine.lock:
                synchronize_session(engine)
                from quantlab.trading.application.account_risk import observe_account_limits

                observe_account_limits(engine)
            rollover = getattr(self.manual_runtime, 'rollover', None)
            if rollover is not None:
                rollover.sync()
            if self.manual_runtime.adapter is not None:
                self.automatic_runtime.pump_futures(self.manual_runtime.adapter)
            self.automatic_runtime.pump()
            if rollover is not None:
                rollover.sync()
            return
        if engine.configuration.environment is not Environment.LOCAL:
            from quantlab.trading.application.coordinator import run_cycle, run_readonly_cycle

            with engine.lock:
                # Only actual normalized quotes from the selected gateway enter the
                # core; missing/expired quotes never become synthetic zero prices.
                selected = self.query_instruments
                seen = set()
                for gateway in engine.gateways.values():
                    if id(gateway) in seen:
                        continue
                    seen.add(id(gateway))
                    latest = getattr(gateway, 'latest', None)
                    if latest is None:
                        continue
                    for instrument_id in selected:
                        if self.closing:
                            break
                        try:
                            quote = latest(instrument_id)
                            prior = engine.quotes.get(instrument_id)
                            if quote is not None and (prior is None or quote != prior):
                                engine.quote(quote)
                        except DomainError:
                            continue
            if engine.configuration.read_only:
                run_readonly_cycle(engine)
            else:
                # SIM entries require the owner/preflight authority wired by
                # ManualRuntime above; the legacy host still services exits.
                run_cycle(
                    engine,
                    engine.history,
                    allow_entries=engine.configuration.environment is not Environment.BROKER_SIMULATION
                    and not engine.state.stopped
                    and not self.control_failed,
                )
        from quantlab.trading.application.market_cycle import poll_market

        with engine.lock:
            poll_market(engine)

    def poll_ports(self) -> None:
        """SDK waits run here, never on the decision/control writer lock."""
        if self.manual_runtime is not None:
            self.manual_runtime.refresh()
            return
        with self.lock:
            engine, caches = self.engine, self.query_caches
        if self.closing or engine is None or engine.state.engine_closed or engine.storage_failed or not caches:
            return
        with engine.lock:
            instruments = tuple(spec.instrument_id for spec in engine.catalog.instruments)
            priority = tuple(dict.fromkeys(lot.instrument_id for lot in engine.state.positions if lot.quantity))
            rotated = instruments[self.quote_cursor :] + instruments[: self.quote_cursor]
            selected = tuple(dict.fromkeys((*priority, *rotated)))[:8]
            self.quote_cursor = (self.quote_cursor + len(selected)) % max(1, len(instruments))
            self.query_instruments = selected
        for cache in caches:
            if self.closing or engine.state.engine_closed:
                return
            cache.poll(selected, cancelled=lambda: self.closing or engine.state.engine_closed)

    def broker_query_failed(self) -> None:
        """Withdraw the cached account facts. The legacy gateway caches already expire and report their own errors."""
        if self.manual_runtime is not None:
            self.manual_runtime.query_failed()

    def research_minutes(self, strategy, settings, *, calendar, deadline, cancel_event=None):
        from .minute_research_host import run_minute_research

        return run_minute_research(self, strategy, settings, calendar=calendar, deadline=deadline, cancel_event=cancel_event)

    def cancel_owned_workers(self) -> None:
        with self.lock:
            self.closing = True
            self.transitioning = False
            self.connection_attempt = ''
            if self.minute_research_active is not None:
                cancel, runner = self.minute_research_active
                cancel.set()
                runner.close()
        if self.engine is not None and self.engine.research_runner is not None:
            self.engine.research_runner.close()
        rollover = getattr(self.manual_runtime, 'rollover', None) if self.manual_runtime is not None else None
        if rollover is not None:
            rollover.cancel()

    def close(self) -> None:
        with self.lock:
            if self.resources_closed:
                return
            self.resources_closed = True
        self.cancel_owned_workers()
        if self.shadow is not None:
            self.shadow.close()
        if self.notices is not None:
            self.notices.close()
        if self.market_terminal is not None:
            history_closed = self.market_history.close()
            if self.minute_research_retiring is not None:
                history_closed = self.minute_research_retiring.close(timeout=0) and history_closed
            if history_closed and self.minute_research_active is None:
                self.kline_store.close()
            else:
                self.cleanup_unconfirmed = True
        self.market_connection.close()
        if self.sector_poller is not None:
            self.sector_poller.stop()
        if self.sector_minute_store is not None:
            self.sector_minute_store.close()
        if self.market_daily_backfill is not None:
            self.market_daily_backfill.close()
        if self.market_daily_store is not None:
            self.market_daily_store.close()
        errors = []
        if self.engine is not None and self.launch.environment is not Environment.LOCAL:
            seen_gateways = set()
            for gateway in self.engine.gateways.values():
                if id(gateway) not in seen_gateways:
                    seen_gateways.add(id(gateway))
                    disconnect = getattr(gateway, 'disconnect', None)
                    if disconnect is not None:

                        def close_gateway(operation=disconnect):
                            try:
                                operation()
                            except Exception as exc:
                                errors.append(exc)

                        # SDK logout has no supported timeout argument. Keep
                        # that uncertainty separate from closing our journals;
                        # an owned daemon cannot prolong the engine lifetime.
                        cleanup = Thread(target=close_gateway, name='markauto-readonly-disconnect', daemon=True)
                        try:
                            cleanup.start()
                        except RuntimeError:
                            self.cleanup_unconfirmed = True
                            continue
                        cleanup.join(0.25)
                        self.cleanup_unconfirmed = self.cleanup_unconfirmed or cleanup.is_alive()
        seen = set()
        for journal in reversed(self.journals):
            if id(journal) not in seen:
                seen.add(id(journal))
                try:
                    journal.close()
                except Exception as exc:
                    errors.append(exc)
        if errors:
            raise DomainError('operation_failed', 'owned runtime resource cleanup failed') from errors[0]


def build_runtime(
    launch: RuntimeLaunch,
    *,
    engine_factory: EngineFactory | None = None,
    sinopac_factory=None,
    secret_resolver=None,
    resource_factory=None,
    sinopac_clock=None,
) -> RuntimeBundle:
    if not isinstance(launch, RuntimeLaunch):
        raise DomainError('validation_failed', 'typed runtime launch required')
    if str(launch.root).startswith(('\\\\', '//')):
        raise DomainError('validation_failed', 'runtime journals require a selected local directory')
    for ancestor in (launch.root, *launch.root.parents):
        try:
            info = ancestor.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(info.st_mode) or getattr(info, 'st_file_attributes', 0) & 1024:
            raise DomainError('validation_failed', 'redirected runtime journal root refused')
    launch.root.mkdir(parents=True, exist_ok=True)
    if launch.environment is Environment.LOCAL:
        from .build import create_engine

        engine = create_engine(launch.root)
        # The composition root owns the optional local-exchange resource; the
        # authenticated host itself knows only the Journal lifecycle contract.
        journals = (engine.journal, engine.simulation.ledger)
        bundle = RuntimeBundle(launch, LocalFacade(engine), journals, engine)
        from .market_terminal import attach_terminal

        attach_terminal(bundle)
        if bundle.automatic_runtime is not None:
            bundle.automatic_runtime.attach_terminal()
        return bundle
    resources = None
    settings = None
    stock = futures = Decimal('0')
    refs = (launch.account_ref,)
    if launch.profile_path is not None:
        profile = load_profile(launch.profile_path, launch.environment)
        resources = load_resources(profile)
        refs = tuple(ref for ref in (profile.configuration.stock_account_ref, profile.configuration.futures_account_ref) if ref)
        if launch.account_ref not in refs:
            raise DomainError('capability_missing', 'selected account is outside the pinned profile')
        settings = profile.settings
        stock, futures = profile.stock_allocation, profile.futures_allocation
    journal = Ledger(launch.root / 'readiness-v2.sqlite', 'runtime-readiness-' + launch.environment.value, datetime.now(timezone.utc))
    versions = None
    try:
        inspector = FilesystemReferenceInspector((launch.profile_path.parent,)) if launch.profile_path is not None else FilesystemReferenceInspector(())
        session = ReadinessSession(
            journal, launch.environment, refs, launch.account_ref, WallClock(), inspector, settings=settings, stock_allocation=stock, futures_allocation=futures
        )
        versions = Ledger(launch.root / 'runtime-control-v2.sqlite', 'runtime-public-version-' + launch.environment.value, datetime.now(timezone.utc))
        bundle = RuntimeBundle(
            launch,
            session,
            (journal, versions),
            resources=resources,
            engine_factory=engine_factory or connect_profile_engine,
            version_journal=versions,
            sinopac_factory=sinopac_factory,
            secret_resolver=secret_resolver,
            resource_factory=resource_factory,
            sinopac_clock=sinopac_clock,
        )
        from .market_terminal import attach_terminal

        attach_terminal(bundle)
        if bundle.automatic_runtime is not None:
            bundle.automatic_runtime.attach_terminal()
        return bundle
    except BaseException:
        journal.close()
        if versions is not None:
            versions.close()
        raise
