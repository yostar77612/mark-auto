"""Independent authenticated local engine; GUI lifetime does not own positions."""

from collections import deque
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timezone
import json
import logging
from multiprocessing.connection import Client, Listener, answer_challenge, deliver_challenge
from multiprocessing import AuthenticationError
from pathlib import Path
import os
from threading import BoundedSemaphore, Event, Lock, Thread
from time import monotonic
import traceback
from uuid import uuid4

from quantlab.runtime_support import WindowsAppMutex
from quantlab.trading.adapters.storage.daily_backup import copy_day
from quantlab.trading.application.contracts import UiAction, UiReceipt
from quantlab.trading.application.research_strategy_contracts import ResearchStrategyView
from quantlab.trading.application.notice_contracts import NoticeBoard
from quantlab.trading.application.shadow_contracts import ShadowView
from quantlab.trading.application.manual_contracts import ManualOrderForm
from quantlab.trading.application.manual_routing import refusal_command
from quantlab.trading.application.codec import MAX_BYTES, dumps, loads
from quantlab.trading.domain.automatic_calendar import TAIPEI
from quantlab.trading.domain.models import Environment
from quantlab.trading.domain.validation import DomainError
from quantlab.trading.ports.storage import LeaseExpired
from .bootstrap import Beside, EngineFactory, RuntimeBundle, build_runtime
from .config import RuntimeLaunch
from .control_secret import protect
from .market_daily import start_market_daily
from .notice_reader import NoticeReader
from .protocol import Metrics, Operation, Request, Response
from .unix_socket import UnixEndpoint, unix_endpoint

logger = logging.getLogger(__name__)
_REPEATED_FAILURE_LOG_SECONDS = 600
_BACKUP_CHECK_SECONDS = 60
_NOTICE_SECONDS = 2
# The share of every command. A test fails when an action is not named here.
_ACTION_SHARES = {
    **dict.fromkeys(
        (
            UiAction.STOP_NEW,
            UiAction.CANCEL_ENTRIES,
            UiAction.FLATTEN,
            UiAction.CANCEL_MANUAL,
            UiAction.PAUSE_AUTO_STRATEGY,
            UiAction.RETIRE_AUTO_STRATEGY,
            UiAction.DISABLE_STRATEGY,
            UiAction.RECONCILE,
            UiAction.AUTO_RECONCILE,
            UiAction.DISCONNECT_MARKET_DATA,
            UiAction.DISCONNECT_SINOPAC,
            UiAction.SHUTDOWN_ENGINE,
        ),
        'safety',
    ),
    # It works, or waits for its turn, for minutes.
    **dict.fromkeys((UiAction.RESEARCH, UiAction.RESEARCH_MINUTES, UiAction.BUILD_AUTO_STRATEGY), 'research'),
    **dict.fromkeys(
        (
            UiAction.RESUME_AUTO_STRATEGY,
            UiAction.APPROVE_LIVE_INTENT,
            UiAction.AUTO_RESUME,
            UiAction.DECLARE_DAILY_NOT_SENT,
            UiAction.CHECK_PREFLIGHT,
            UiAction.PREVIEW_PREFLIGHT,
            UiAction.PREPARE_AUTOMATIC,
            UiAction.CONFIRM_AUTOMATIC,
            UiAction.CLEAR_STATE_CONFLICT,
            UiAction.SURVEY_LEDGER_CORRECTION,
            UiAction.CONFIRM_LEDGER_CORRECTION,
            UiAction.SAVE_ACCOUNT_RISK,
            UiAction.CREATE_TYPED_STRATEGY,
            UiAction.CLONE_STRATEGY,
            UiAction.REVISE_STRATEGY,
            UiAction.DELETE_STRATEGY,
            UiAction.ENABLE_MANUAL_BOOK,
            UiAction.PREVIEW_MANUAL,
            UiAction.SUBMIT_MANUAL,
            UiAction.AMEND_MANUAL,
            UiAction.ADOPT_MANUAL_ORDER,
            UiAction.DECLARE_MANUAL_NOT_SENT,
            UiAction.TEST_SIM_ORDER,
            UiAction.CREATE_STRATEGY,
            UiAction.VALIDATE,
            UiAction.DEPLOY,
            UiAction.STEP,
            UiAction.RESUME,
            UiAction.TRANSFER,
            UiAction.SAVE_SETTINGS,
            UiAction.SWITCH_CONTEXT,
            UiAction.SAVE_BROKER_SETTINGS,
            UiAction.CHECK_READINESS,
            UiAction.CONNECT_READ_ONLY,
            UiAction.ADD_CONTEXT,
            UiAction.SAVE_MARKET_DATA_SETTINGS,
            UiAction.CONNECT_MARKET_DATA,
            UiAction.SAVE_AND_CONNECT_SINOPAC,
            UiAction.SELECT_SINOPAC_ACCOUNTS,
            UiAction.ACTIVATE_SINOPAC_CA,
        ),
        'command',
    ),
}
# How many requests of each kind may be worked on at once. No kind can use the share of another, so that
# whatever hangs, a stop and the snapshot it needs still get a thread. A window whose snapshots are not answered
# asks for another every ten seconds: they take more than a minute to fill their share.
# The snapshot of a stop does not say so in its request, so it has a wide share and not one of its own.
_SHARES = {'safety': 8, 'snapshot': 8, 'command': 4, 'research': 4, 'read': 8}
_UNREAD = 4  # more connections than all shares together: what a new one asks can always be read, and be answered
_FULL_SECONDS = 1.0
# A round starts after 0.5 s and can also wait for daily sources. Leave time for both waits and the protective checks.
_MARKET_POLL_SECONDS = 0.1


def _share(request: Request) -> str:
    if request.operation is Operation.SNAPSHOT:
        return 'snapshot'
    if request.operation in (Operation.COMMAND, Operation.BUILD_AUTO_STRATEGY, Operation.AUTO_STRATEGY_COMMAND):
        if not isinstance(request.command.action, UiAction):
            raise DomainError('validation_failed', 'typed UI action required')
        order = request.command.manual_order
        # A broker-simulation position is closed by a manual order that names it. The engine still checks that it only reduces.
        if request.command.action in (UiAction.PREVIEW_MANUAL, UiAction.SUBMIT_MANUAL) and isinstance(order, ManualOrderForm) and order.exit_lot_id:
            return 'safety'
        return _ACTION_SHARES[request.command.action]
    return 'read'


class _FailureLog:
    """One line per distinct fault: a loop that retries twice a second must not fill the engine log."""

    def __init__(self, stage: str, faults=None):
        self.stage, self.faults = stage, faults  # the notices count every one of them
        self.logged: dict[tuple[str, str], float] = {}

    def record(self, error: Exception) -> None:
        if self.faults is not None:
            self.faults.failed(self.stage, error)
        # Types and places only: a message may carry broker or account details.
        kind = f'{type(error).__name__}({error.code})' if isinstance(error, DomainError) else type(error).__name__
        frames = traceback.extract_tb(error.__traceback__, limit=-4)  # the innermost four
        places = ' < '.join(f'{Path(frame.filename).name}:{frame.lineno}' for frame in reversed(frames))
        now = monotonic()
        if now - self.logged.get((kind, places), -_REPEATED_FAILURE_LOG_SECONDS) < _REPEATED_FAILURE_LOG_SECONDS:
            return
        self.logged = {key: at for key, at in self.logged.items() if now - at < _REPEATED_FAILURE_LOG_SECONDS}
        self.logged[kind, places] = now
        logger.error('%s failed with %s at %s', self.stage, kind, places)

    def passed(self) -> None:
        if self.faults is not None:
            self.faults.passed(self.stage)


def _metrics(bundle: RuntimeBundle) -> Metrics:
    engine = bundle.engine
    if engine is None:
        return Metrics(0, 0, 0, os.getpid())
    subscriptions = sum(len(getattr(broker, 'subscriptions', ())) for broker in engine.gateways.values())
    return Metrics(
        engine.quote_count,
        len(engine.quotes),
        len(engine.latencies),
        os.getpid(),
        subscriptions,
        sum(s.state == 'ACTIVE' for s in engine.state.strategies),
        len(engine.state.strategies),
    )


def _dispatch(bundle: RuntimeBundle, request: Request, executed: list[UiReceipt] | None = None) -> Response:
    """executed receives a command's receipt as soon as it exists, so that a later fault cannot take it away."""
    executed = [] if executed is None else executed
    now = datetime.now(timezone.utc)
    if not now < request.deadline or (request.deadline - now).total_seconds() > 30:
        raise DomainError('state_conflict', 'expired command envelope')
    if request.environment is not bundle.launch.environment or request.account_ref not in bundle.account_refs:
        raise DomainError('capability_missing', 'explicit running account/environment required')
    if request.operation is Operation.LIST_CANDIDATES:
        return Response(request.request_id, candidates=bundle.candidates())
    if request.operation in (Operation.BUILD_AUTO_STRATEGY, Operation.AUTO_STRATEGY_COMMAND):
        from quantlab.trading.application.auto_strategy_service import AUTO_STRATEGY_ACTIONS

        action = request.command.action
        if (request.operation is Operation.BUILD_AUTO_STRATEGY and action is not UiAction.BUILD_AUTO_STRATEGY) or (
            request.operation is Operation.AUTO_STRATEGY_COMMAND and (action not in AUTO_STRATEGY_ACTIONS or action is UiAction.BUILD_AUTO_STRATEGY)
        ):
            raise DomainError('validation_failed', 'auto operation/action mismatch')
    if request.operation is Operation.SNAPSHOT:
        state = bundle.snapshot(request.account_ref)
        return Response(request.request_id, state=replace(state, account_ref=request.account_ref) if bundle.launch.sinopac else state)
    if request.operation is Operation.MARKET_SERIES:
        if bundle.market_terminal is not None and bundle.market_terminal.active:
            return Response(request.request_id, series=bundle.market_terminal.series(request.series))
        with bundle.lock:
            engine = bundle.engine
            if engine is None or engine.live_market is None:
                raise DomainError('capability_missing', 'live market service unavailable')
            with engine.lock:
                return Response(request.request_id, series=engine.live_market.series(request.series))
    if request.operation is Operation.SYMBOL_DIRECTORY:
        return Response(request.request_id, instruments=bundle.market_terminal.instruments())
    if request.operation is Operation.MARKET_SELECT:
        live = bundle.market_terminal.select(request.series.instrument_id, request.series.period)
        bundle.market_terminal.active = True
        return Response(request.request_id, receipt=UiReceipt(True, 'completed', '', 'LIVE' if live else 'HISTORY'))
    if request.operation is Operation.MARKET_STATUS:
        return Response(request.request_id, market_status=bundle.market_terminal.status())
    if request.operation is Operation.MARKET_PREFERENCES:
        return Response(request.request_id, market_selected=bundle.market_terminal.selected)
    if request.operation is Operation.ORDER_BOOK:
        return Response(request.request_id, order_book=bundle.market_terminal.order_book(request.series.instrument_id))
    if request.operation is Operation.SECTOR_BOARD:
        return Response(request.request_id, sector=bundle.sector.board(request.sector.group_id))
    if request.operation is Operation.SECTOR_GROUPS:
        return Response(request.request_id, sector_groups=bundle.sector_groups.execute(request.sector_groups))
    if request.operation is Operation.SECTOR_HISTORY:
        return Response(request.request_id, sector_history=bundle.sector_history(request.sector_history))
    if request.operation is Operation.SCREENER:
        return Response(request.request_id, screener=bundle.screener_board.view(request.screener))
    if request.operation is Operation.SCREENER_SETTINGS:
        preferences = bundle.market_preferences
        params = preferences.screener if request.screener_params is None else preferences.save_screener(request.screener_params)
        return Response(request.request_id, screener_params=params)
    if request.operation is Operation.RESEARCH_STRATEGIES:
        board = getattr(bundle, 'research_strategies', None)
        view = ResearchStrategyView(request.research_strategy.instrument_id, 'OFFLINE') if board is None else board.view(request.research_strategy)
        return Response(request.request_id, research_strategy=view)
    if request.operation is Operation.SHADOW_RECORD:
        shadow = getattr(bundle, 'shadow', None)
        view = ShadowView(request.shadow.strategy_id, 'OFFLINE') if shadow is None else shadow.view(request.shadow)
        return Response(request.request_id, shadow=view)
    if request.operation is Operation.NOTICES:
        notices = getattr(bundle, 'notices', None)
        return Response(request.request_id, notices=NoticeBoard('OFFLINE') if notices is None else notices.view(request.notices))
    if request.operation is Operation.SECTOR_SETTINGS:
        settings = bundle.sector_settings
        params = settings.get() if request.sector_params is None else settings.save(request.sector_params)
        bundle.sector.interval_seconds = params.snapshot_seconds
        return Response(request.request_id, sector_params=params)
    if request.operation is Operation.ALERTS:
        return Response(request.request_id, alerts=bundle.alerts.execute(request.alert))
    if request.operation in (Operation.COMMAND, Operation.BUILD_AUTO_STRATEGY, Operation.AUTO_STRATEGY_COMMAND):
        if not isinstance(request.command.action, UiAction):
            raise DomainError('validation_failed', 'typed UI action required')
        correcting = request.command.action in (UiAction.SURVEY_LEDGER_CORRECTION, UiAction.CONFIRM_LEDGER_CORRECTION)
        if request.command.correction is not None and not correcting:
            raise DomainError('validation_failed', 'correction form is restricted to correction actions')
        if correcting and (request.command.account_ref != request.account_ref or request.command.environment is not request.environment):
            raise DomainError('state_conflict', 'correction command differs from authenticated envelope')
        if type(request.command.manual_no_admission) is not bool:
            raise DomainError('validation_failed', 'typed manual refusal marker required')
        if (
            bundle.manual_runtime is not None
            and bundle.manual_runtime.handles(request.command)
            and request.command.action is not UiAction.RECONCILE
            and (request.command.account_ref != request.account_ref or request.command.environment is not request.environment)
        ):
            denied = refusal_command(request.command)
            if denied is None:
                raise DomainError('state_conflict', 'manual command differs from authenticated account envelope')
            receipt = bundle.execute(denied)
            executed.append(receipt)
            state = bundle.snapshot(request.account_ref)
            return Response(request.request_id, state=replace(state, account_ref=request.account_ref), receipt=receipt)
        from quantlab.trading.application.auto_strategy_service import AUTO_STRATEGY_ACTIONS

        if request.command.action in AUTO_STRATEGY_ACTIONS:
            command = request.command
            if command.account_ref != request.account_ref or command.environment is not request.environment:
                raise DomainError('state_conflict', 'auto command differs from authenticated envelope')
            if command.auto_build is not None and command.auto_build.account_ref != request.account_ref:
                raise DomainError('state_conflict', 'auto build differs from authenticated account')
        if request.command.action.value == 'connect_read_only':
            receipt = bundle.connect_read_only(request.command)
        else:
            receipt = bundle.execute(request.command)
        executed.append(receipt)
        state = bundle.snapshot(request.account_ref)
        return Response(request.request_id, state=replace(state, account_ref=request.account_ref) if bundle.launch.sinopac else state, receipt=receipt)
    if request.operation is Operation.QUOTES:
        if request.environment is not Environment.LOCAL:
            raise DomainError('capability_missing', 'quote injection requires local simulation')
        if len(request.quotes.items) > 1000:
            raise DomainError('validation_failed', 'quote batch limit')
        engine = bundle.engine
        if engine is None:
            raise DomainError('capability_missing', 'disconnected context has no market-data port')
        with engine.lock:
            for quote in request.quotes.items:
                engine.quote(quote)
            return Response(request.request_id, metrics=_metrics(bundle))
    if request.operation is Operation.METRICS:
        engine = bundle.engine
        if engine is None:
            return Response(request.request_id, metrics=_metrics(bundle))
        with engine.lock:
            return Response(request.request_id, metrics=_metrics(bundle))
    raise DomainError('validation_failed', 'unsupported operation')


class _BoundedAuthentication:
    def __init__(self, connection):
        self.connection = connection

    def send_bytes(self, value: bytes) -> None:
        self.connection.send_bytes(value)

    def recv_bytes(self, maxlength: int = 256) -> bytes:
        if not self.connection.poll(2):
            raise AuthenticationError('local authentication deadline')
        return self.connection.recv_bytes(min(maxlength, 256))


class _Handlers:
    """Bounded clients may wait for research without owning the writer lock.

    A connection takes one of the slots; once its request is read, it also needs a place in the share of its kind, or is
    answered 'engine_busy' without being executed."""

    def __init__(self, bundle: RuntimeBundle, key: bytes):
        self.bundle, self.key = bundle, key
        self.slots, self.lock = BoundedSemaphore(sum(_SHARES.values()) + _UNREAD), Lock()
        self.shares = {name: BoundedSemaphore(size) for name, size in _SHARES.items()}
        self.threads: set[Thread] = set()
        self.faults = _FailureLog('request', getattr(bundle, 'loop_faults', None))

    def start(self, connection) -> None:
        # Shares cannot fill the slots: only a burst of connections not read yet does, and that is over at once.
        if not self.slots.acquire(timeout=_FULL_SECONDS):
            connection.close()
            return
        thread = Thread(target=self._handle, args=(connection,), name='markauto-local-request', daemon=True)
        with self.lock:
            self.threads.add(thread)
        thread.start()

    def _handle(self, connection) -> None:
        try:
            with connection:
                authentication = _BoundedAuthentication(connection)
                deliver_challenge(authentication, self.key)
                answer_challenge(authentication, self.key)
                self._request(connection)
        except (OSError, EOFError, AuthenticationError):
            pass
        finally:
            from threading import current_thread

            with self.lock:
                self.threads.discard(current_thread())
            self.slots.release()

    def _request(self, connection) -> None:
        request_id, commanded = '', False
        executed: list[UiReceipt] = []
        try:
            if not connection.poll(2):
                return
            value = loads(connection.recv_bytes(MAX_BYTES).decode('utf-8'))
            if not isinstance(value, Request):
                raise DomainError('validation_failed', 'typed request required')
            request_id, commanded = value.request_id, value.command is not None
            share = self.shares[_share(value)]
            if not share.acquire(blocking=False):
                raise DomainError('engine_busy', 'too many requests of this kind are waiting')
            try:
                response = _dispatch(self.bundle, value, executed)
            finally:
                share.release()
        except Exception as exc:
            # A dropped connection would read as a dead engine, so every fault is answered.
            typed = isinstance(exc, DomainError)
            if (executed and not isinstance(exc, LeaseExpired)) or not typed and request_id:
                self.faults.record(exc)
            if executed:
                response = Response(request_id, receipt=executed[0])  # it took effect; only the state is missing
            elif typed:
                response = Response(request_id, code=exc.code)
            else:
                response = Response(request_id, code='outcome_unknown' if commanded else 'operation_failed')
        try:
            encoded = dumps(response)
        except DomainError as exc:
            if executed:
                self.faults.record(exc)
            encoded = dumps(Response(request_id, receipt=executed[0]) if executed else Response(request_id, code='validation_failed'))
        connection.send_bytes(encoded.encode('utf-8'))

    def join(self) -> None:
        deadline = monotonic() + 3
        while monotonic() < deadline:
            with self.lock:
                active = tuple(self.threads)
            if not active:
                return
            active[0].join(min(0.1, max(0, deadline - monotonic())))
        raise DomainError('operation_failed', 'owned request handlers did not finish')


def _needs_power(engine) -> bool:
    from quantlab.trading.application.manual_book import MANUAL_PREFIX
    from quantlab.trading.application.state import ACTIVE
    from quantlab.trading.domain.automatic_calendar import calendar_for_instrument
    from quantlab.trading.domain.models import Market
    from quantlab.trading.domain.strategy import is_index_future_contract

    if engine is None or engine.state.engine_closed:
        return False
    state = engine.state
    if any(lot.quantity and lot.origin == 'MANAGED' and not lot.strategy_id.startswith(MANUAL_PREFIX) for lot in state.positions):
        return True
    if any(order.status in ACTIVE for order in state.orders):
        return True
    if state.stopped or state.automatic.auto_paused:
        return False
    now = engine.clock.now()
    return any(
        session.opens_at <= now <= session.closes_at
        for spec in engine.catalog.instruments
        if spec.market is Market.STOCK or is_index_future_contract(spec)
        for session in calendar_for_instrument(engine.calendar, spec).sessions
    )


def _power_requests(bundle, stopped, request):
    # Windows ties ES_CONTINUOUS to the calling thread and clears it on thread/process exit.
    required = False
    while not stopped.wait(5):
        active = _needs_power(bundle.engine)
        if required != active:
            if request(0x80000001 if active else 0x80000000):
                required = active
            else:
                logger.warning('SetThreadExecutionState failed')
    if required:
        request(0x80000000)


def _heartbeat(bundle: RuntimeBundle, stopped: Event) -> None:
    faults = _FailureLog('journal heartbeat', getattr(bundle, 'loop_faults', None))
    while not stopped.wait(5):
        try:
            bundle.heartbeat(faults.record)
        except Exception as error:
            faults.record(error)
            target = bundle.engine if bundle.engine is not None else bundle.facade
            target.storage_failed = True
        else:
            faults.passed()


def _coordinate(bundle: RuntimeBundle, stopped: Event) -> None:
    """Market display, alerts and trading fail independently.

    A display or alert fault never skips protective exits and never latches the trade journal; a trading fault does.
    What a failed stage means for trading is applied inside the trading stage, so a fault there stays fail-closed.

    The market poll and the alerts wait for the K-line store and the broker. They run before the trading of the same round,
    unless they take long: exits, stops and entries then go on without them, and what they hand over is used when it comes.
    """
    seen = getattr(bundle, 'loop_faults', None)
    market, alerts, trading = _FailureLog('market poll', seen), _FailureLog('alert scan', seen), _FailureLog('trading cycle', seen)
    beside, failures = Beside('markauto-market-poll'), deque()

    def look() -> None:
        try:
            bundle.poll_market()
        except Exception as error:
            market.record(error)
            failures.append(error.code if isinstance(error, DomainError) else 'operation_failed')
        else:
            market.passed()
        try:
            bundle.poll_alerts()
        except Exception as error:
            alerts.record(error)
            bundle.alerts.poll_failed()
        else:
            alerts.passed()

    while not stopped.wait(0.5):
        if seen is not None:
            seen.begin_cycle()
        try:
            if (looked := beside.run(look, _MARKET_POLL_SECONDS)) is not None:
                looked.result()
            while failures:
                bundle.market_failed(failures.popleft())
            bundle.pump()
        except DomainError as error:
            trading.record(error)
        except Exception as error:
            trading.record(error)
            target = bundle.engine if bundle.engine is not None else bundle.facade
            target.storage_failed = True
        else:
            trading.passed()


def _poll_broker(bundle: RuntimeBundle, stopped: Event) -> None:
    """A dead worker would silently end reconciliation, quotes and protective exits, so any fault is retried."""
    faults, failed = _FailureLog('broker query', getattr(bundle, 'loop_faults', None)), False
    while not stopped.wait(0.5):
        try:
            if failed:
                bundle.broker_query_failed()
                failed = False
            bundle.poll_ports()
        except DomainError as error:
            faults.record(error)
        except Exception as error:
            faults.record(error)
            failed = True
        else:
            faults.passed()


def _watch_notices(bundle: RuntimeBundle, stopped: Event) -> None:
    """In a thread of its own: it only reads, takes no trading lock, and whatever it meets stays here. While it fails nothing
    is published, and the notices say after half a minute that nobody keeps them."""
    faults, reader = _FailureLog('notice watch', getattr(bundle, 'loop_faults', None)), NoticeReader(bundle)
    while not stopped.wait(_NOTICE_SECONDS):
        try:
            bundle.notices.turn(reader)
        except Exception as error:
            faults.record(error)
        else:
            faults.passed()


def _backup_daily(root: Path, stopped: Event, seen=None) -> None:
    """In a thread of its own: neither a slow nor a full disk may delay an order or a reconciliation."""
    faults = _FailureLog('daily backup', seen)
    while not stopped.wait(_BACKUP_CHECK_SECONDS):
        try:
            copied = copy_day(root, datetime.now(TAIPEI).date())
        except Exception as error:
            faults.record(error)
        else:
            if copied is not None:  # None: there is a copy of today, which need not be a whole one
                faults.passed()


def serve(
    root: Path,
    *,
    launch: RuntimeLaunch | None = None,
    engine_factory: EngineFactory | None = None,
    sinopac_factory=None,
    secret_resolver=None,
    resource_factory=None,
    sinopac_clock=None,
    market_daily_fetch=None,
) -> int:
    # Acquire before even the Unix endpoint or engine/workspace is opened.
    # The shared helper is a no-op outside Windows and preserves the v1 name.
    with closing(WindowsAppMutex()):
        ports = {'sinopac_factory': sinopac_factory, 'secret_resolver': secret_resolver, 'resource_factory': resource_factory, 'sinopac_clock': sinopac_clock}
        if os.name == 'nt':
            return _serve(root, launch=launch, engine_factory=engine_factory, market_daily_fetch=market_daily_fetch, **ports)
        with unix_endpoint(root) as endpoint:
            return _serve(root, launch=launch, engine_factory=engine_factory, endpoint=endpoint, market_daily_fetch=market_daily_fetch, **ports)


def _serve(
    root: Path,
    *,
    launch: RuntimeLaunch | None,
    engine_factory: EngineFactory | None,
    endpoint: UnixEndpoint | None = None,
    sinopac_factory=None,
    secret_resolver=None,
    resource_factory=None,
    sinopac_clock=None,
    market_daily_fetch=None,
) -> int:
    root = root.resolve()
    launch = launch or RuntimeLaunch(root)
    if launch.root.resolve() != root:
        raise DomainError('validation_failed', 'launch and server roots differ')
    bundle = build_runtime(
        launch,
        engine_factory=engine_factory,
        sinopac_factory=sinopac_factory,
        secret_resolver=secret_resolver,
        resource_factory=resource_factory,
        sinopac_clock=sinopac_clock,
    )
    if market_daily_fetch is not None:
        start_market_daily(bundle, market_daily_fetch)  # the real engine only: tests never touch the network
    family = 'AF_PIPE' if os.name == 'nt' else 'AF_UNIX'
    address = '\\\\.\\pipe\\markauto-v2-' + uuid4().hex if os.name == 'nt' else endpoint.address
    key = os.urandom(32)
    # Authenticate in bounded handlers, so an unauthenticated peer cannot hold
    # the accept loop or prevent the ownership heartbeat/protective processing.
    listener = None
    metadata = root / 'engine-session-v2.json'
    temp = root / ('session-' + uuid4().hex + '.tmp')
    try:
        listener = Listener(address, family=family, authkey=None)
        handlers = _Handlers(bundle, key)
        if os.name != 'nt':
            endpoint.secure()
        body = {'schema_version': 2, 'address': address, 'family': family, 'protected_key': protect(key).hex(), 'process_id': os.getpid()}
        temp.write_text(json.dumps(body, sort_keys=True), encoding='utf-8')
        if os.name != 'nt':
            os.chmod(temp, 0o600)
        temp.replace(metadata)
    except BaseException:
        if listener is not None:
            listener.close()
        if temp.exists():
            temp.unlink()
        bundle.close()
        raise
    stopped = Event()

    watcher = Thread(target=_heartbeat, args=(bundle, stopped), name='markauto-ownership-heartbeat', daemon=True)
    watcher.start()
    if os.name == 'nt':
        from ctypes import windll

        Thread(target=_power_requests, args=(bundle, stopped, windll.kernel32.SetThreadExecutionState), name='markauto-power', daemon=True).start()

    coordinator = Thread(target=_coordinate, args=(bundle, stopped), name='markauto-broker-coordinator', daemon=True)
    coordinator.start()

    query_worker = Thread(target=_poll_broker, args=(bundle, stopped), name='markauto-broker-query', daemon=True)
    query_worker.start()

    backup_worker = Thread(target=_backup_daily, args=(root, stopped, bundle.loop_faults), name='markauto-daily-backup', daemon=True)
    backup_worker.start()

    notice_worker = Thread(target=_watch_notices, args=(bundle, stopped), name='markauto-notices', daemon=True)
    notice_worker.start()
    if bundle.loop_faults is not None:
        bundle.loop_faults.threads = (('HEARTBEAT', watcher), ('TRADING', coordinator), ('BROKER_QUERY', query_worker), ('BACKUP', backup_worker))

    def accept_clients() -> None:
        while not stopped.is_set():
            try:
                connection = listener.accept()
            except (OSError, EOFError):
                continue
            if stopped.is_set():
                connection.close()
                return
            handlers.start(connection)

    acceptor = Thread(target=accept_clients, name='markauto-local-accept', daemon=True)
    acceptor.start()
    try:
        while not stopped.wait(0.1):
            if bundle.closed:
                break
    finally:
        stopped.set()
        try:
            bundle.cancel_owned_workers()
            # Wake our own raw accept without changing ACLs or killing processes.
            try:
                with Client(address, family=family, authkey=None):
                    pass
            except (OSError, EOFError):
                pass
            acceptor.join(2)
            handlers.join()
            watcher.join(2)
            backup_worker.join(2)
            notice_worker.join(2)
            coordinator.join(3)
            # A provider query without a cancellable API may still be waiting.
            # It owns only normalized port/cache state, never a core journal; the
            # cancelled generation drops its late result before any core transition.
            query_worker.join(0.2)
            listener.close()
            if coordinator.is_alive():
                raise DomainError('operation_failed', 'owned connector query did not finish; journal remains fenced')
            bundle.close()
            if metadata.exists():
                try:
                    current = json.loads(metadata.read_text(encoding='utf-8'))
                    if current.get('process_id') == os.getpid():
                        metadata.unlink()
                except (OSError, ValueError):
                    pass
        finally:
            if endpoint is not None:
                # Even when a failed join deliberately keeps the journal fenced,
                # close this Unix listener before releasing its private directory.
                listener.close()
    return 0
