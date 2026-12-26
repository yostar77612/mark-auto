"""Authenticated local IPC; bytes only, no pickle, no network listener."""

from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
from multiprocessing.connection import Client
from pathlib import Path
import os
from threading import BoundedSemaphore, Lock, Thread, local
from uuid import uuid4

from quantlab.trading.application.codec import MAX_BYTES, dumps, loads
from quantlab.trading.application.contextnavigation import bind_response_provenance, response_provenance as response_provenance
from quantlab.trading.application.contracts import MarketSeriesPage, MarketSeriesQuery, UiCommand, UiReceipt, UiState
from quantlab.trading.application.order_book_contracts import OrderBookView
from quantlab.trading.application.registry import initialize
from quantlab.trading.application.screener_contracts import ScreenerQuery, ScreenerView
from quantlab.trading.application.research_strategy_contracts import ResearchStrategyQuery, ResearchStrategyView
from quantlab.trading.application.notice_contracts import NoticeBoard, NoticeQuery
from quantlab.trading.application.shadow_contracts import ShadowQuery, ShadowView
from quantlab.trading.domain.screener import ScreenerParams
from quantlab.trading.domain.sector_alerts import SectorAlertParams
from quantlab.trading.application.sector_contracts import (
    SectorBoardView,
    SectorGroupsCommand,
    SectorGroupsView,
    SectorHistoryQuery,
    SectorHistoryView,
    SectorQuery,
)
from quantlab.trading.domain.models import Environment
from quantlab.trading.domain.validation import DomainError
from .control_secret import unprotect
from .protocol import Operation, Request, Response
from quantlab.trading.application.alert_contracts import AlertCommand, AlertOperation, AlertSnapshot
from .unix_socket import validate_unix_address


@dataclass(frozen=True)
class Session:
    address: str
    family: str
    key: bytes
    process_id: int


@dataclass(frozen=True)
class _SessionIdentity:
    process_id: int
    family: str
    address: str


_SESSION_CAPTURE = local()


def _session_identity(session: object) -> _SessionIdentity | None:
    process_id = getattr(session, 'process_id', None)
    family = getattr(session, 'family', None)
    address = getattr(session, 'address', None)
    expected_family = 'AF_PIPE' if os.name == 'nt' else 'AF_UNIX'
    if type(process_id) is not int or process_id <= 0:
        return None
    if family != expected_family or type(address) is not str or not address:
        return None
    if os.name == 'nt' and not address.startswith('\\\\.\\pipe\\markauto-v2-'):
        return None
    if os.name != 'nt' and not Path(address).is_absolute():
        return None
    return _SessionIdentity(process_id, family, address)


@contextmanager
def _capture_authenticated_session(target: 'IpcFacade'):
    stack = getattr(_SESSION_CAPTURE, 'stack', None)
    if stack is None:
        stack = []
        _SESSION_CAPTURE.stack = stack
    slot: list[tuple[Response, _SessionIdentity | None]] = []
    stack.append((target, slot))
    try:
        yield slot
    finally:
        stack.pop()


def read_session(root: Path) -> Session:
    path = root / 'engine-session-v2.json'
    if path.is_symlink() or path.stat().st_size > 8192:
        raise DomainError('validation_failed', 'local session metadata')
    body = json.loads(path.read_text(encoding='utf-8'))
    if set(body) != {'schema_version', 'address', 'family', 'protected_key', 'process_id'} or body['schema_version'] != 2:
        raise DomainError('validation_failed', 'session schema')
    expected_family = 'AF_PIPE' if os.name == 'nt' else 'AF_UNIX'
    if body['family'] != expected_family or type(body['address']) is not str or type(body['process_id']) is not int:
        raise DomainError('validation_failed', 'local session fields')
    if os.name == 'nt' and not body['address'].startswith('\\\\.\\pipe\\markauto-v2-'):
        raise DomainError('validation_failed', 'not a local named pipe')
    if os.name != 'nt':
        validate_unix_address(root, body['address'])
    key = unprotect(bytes.fromhex(body['protected_key']))
    if len(key) != 32:
        raise DomainError('validation_failed', 'invalid control key')
    return Session(body['address'], body['family'], key, body['process_id'])


_COMMANDS = (Operation.SNAPSHOT, Operation.COMMAND, Operation.BUILD_AUTO_STRATEGY, Operation.AUTO_STRATEGY_COMMAND)
_ANSWER_SECONDS = 10


def _writes(request: Request) -> bool:
    return (
        request.operation in (Operation.MARKET_SELECT, Operation.QUOTES)
        or request.sector_groups is not None
        and request.sector_groups.action != 'LIST'
        or request.alert is not None
        and request.alert.operation is not AlertOperation.SNAPSHOT
        or request.screener is not None
        and bool(request.screener.download_id)
        or request.sector_params is not None
        or request.screener_params is not None
    )


class _Desk:
    """What this process may have waiting at one engine beside commands and snapshots, which never wait here.

    An engine of an earlier version has 8 places for all requests: 4 reads and 1 write leave it room for a stop. The engine
    goes on with a request whose client has given up, so that one keeps its place until the engine is done with it."""

    def __init__(self):
        self.reads, self.writes = BoundedSemaphore(4), BoundedSemaphore(1)

    def enter(self, request: Request) -> BoundedSemaphore | None:
        if request.operation in _COMMANDS:
            return None
        place = self.writes if _writes(request) else self.reads
        if not place.acquire(timeout=_ANSWER_SECONDS):
            raise DomainError('engine_busy', 'earlier requests are still waiting for the engine')
        return place


def _token(value: str) -> str:
    """To tell engines apart by: neither a folder nor an address leaves this module."""
    return sha256(value.encode('utf-8')).hexdigest()[:16]


def _run_token(identity: _SessionIdentity) -> str:
    """Bind run provenance strictly to the authenticated session identity."""
    return _token(f'{identity.family} {identity.address} {identity.process_id}')


_DESKS: dict[Path, _Desk] = {}  # one for each engine, whichever facade asks it
_DESKS_LOCK = Lock()


def _desk(root: Path) -> _Desk:
    with _DESKS_LOCK:
        return _DESKS.setdefault(root.resolve(), _Desk())


def _leave_when_answered(connection, held: ExitStack) -> None:
    with held:  # the connection and its place
        try:
            connection.poll(None)
        except (OSError, EOFError):
            pass  # the engine is gone, and its places with it


class IpcFacade:
    _use_instance_closed_cache = True

    def __init__(self, root: Path, *, environment: Environment = Environment.LOCAL, account_ref: str = 'local-stock'):
        initialize()
        from quantlab.trading.domain.validation import identity

        if not isinstance(environment, Environment):
            raise DomainError('validation_failed', 'explicit environment required')
        identity(account_ref)
        self.root = root
        self.environment, self.account_ref = environment, account_ref
        self.closed_state: UiState | None = None
        self.desk = _desk(root)
        self._engine = _token(str(root.resolve()))

    def request(
        self,
        operation: Operation,
        *,
        command: UiCommand | None = None,
        quotes=None,
        series: MarketSeriesQuery | None = None,
        alert: AlertCommand | None = None,
        sector: SectorQuery | None = None,
        sector_groups: SectorGroupsCommand | None = None,
        sector_params: SectorAlertParams | None = None,
        sector_history: SectorHistoryQuery | None = None,
        screener: ScreenerQuery | None = None,
        screener_params: ScreenerParams | None = None,
        research_strategy: ResearchStrategyQuery | None = None,
        shadow: ShadowQuery | None = None,
        notices: NoticeQuery | None = None,
    ) -> Response:
        envelope = Request(
            uuid4().hex,
            self.environment,
            self.account_ref,
            datetime.now(timezone.utc) + timedelta(seconds=_ANSWER_SECONDS),
            operation,
            command,
            quotes,
            series=series,
            sector=sector,
            sector_groups=sector_groups,
            sector_params=sector_params,
            sector_history=sector_history,
            screener=screener,
            screener_params=screener_params,
            research_strategy=research_strategy,
            shadow=shadow,
            notices=notices,
            alert=alert,
        )
        with ExitStack() as held:
            place = self.desk.enter(envelope)
            if place is not None:
                held.callback(place.release)
            session = read_session(self.root)
            envelope = replace(envelope, deadline=datetime.now(timezone.utc) + timedelta(seconds=_ANSWER_SECONDS))  # it may have waited for its place
            connection = held.enter_context(Client(session.address, family=session.family, authkey=session.key))
            connection.send_bytes(dumps(envelope).encode('utf-8'))
            if not connection.poll(_ANSWER_SECONDS):
                if place is not None:
                    Thread(target=_leave_when_answered, args=(connection, held.pop_all()), name='markauto-late-answer', daemon=True).start()
                raise DomainError('outcome_unknown', 'local response timed out; refresh before retry')
            response = loads(connection.recv_bytes(MAX_BYTES).decode('utf-8'))
        if not isinstance(response, Response) or response.request_id != envelope.request_id:
            raise DomainError('validation_failed', 'response identity mismatch')
        if response.code:
            raise DomainError(response.code, 'engine rejected request')
        stack = getattr(_SESSION_CAPTURE, 'stack', None)
        if stack:
            session_identity = _session_identity(session)
            for owner, slot in stack:
                if owner is self:
                    slot.append((response, session_identity))
        return response

    def candidates(self):
        return self.request(Operation.LIST_CANDIDATES).candidates

    def market_series(self, query: MarketSeriesQuery) -> MarketSeriesPage:
        response = self.request(Operation.MARKET_SERIES, series=query)
        if not isinstance(response.series, MarketSeriesPage):
            raise DomainError('validation_failed', 'missing market series page')
        return response.series

    def symbol_directory(self):
        return self.request(Operation.SYMBOL_DIRECTORY).instruments

    def select_market_instrument(self, instrument_id: str, period: str = '1m') -> bool:
        response = self.request(Operation.MARKET_SELECT, series=MarketSeriesQuery(instrument_id, period))
        if not isinstance(response.receipt, UiReceipt) or response.receipt.reference not in ('LIVE', 'HISTORY'):
            raise DomainError('validation_failed', 'missing market selection receipt')
        return response.receipt.reference == 'LIVE'

    def market_status(self):
        return self.request(Operation.MARKET_STATUS).market_status

    def order_book(self, instrument_id: str):
        response = self.request(Operation.ORDER_BOOK, series=MarketSeriesQuery(instrument_id))
        if not isinstance(response.order_book, OrderBookView):
            raise DomainError('validation_failed', 'missing order book')
        return response.order_book

    def sector_board(self, query: SectorQuery) -> SectorBoardView:
        response = self.request(Operation.SECTOR_BOARD, sector=query)
        if not isinstance(response.sector, SectorBoardView):
            raise DomainError('validation_failed', 'missing sector board')
        return response.sector

    def sector_groups(self, command: SectorGroupsCommand) -> SectorGroupsView:
        response = self.request(Operation.SECTOR_GROUPS, sector_groups=command)
        if not isinstance(response.sector_groups, SectorGroupsView):
            raise DomainError('validation_failed', 'missing sector groups')
        return response.sector_groups

    def sector_history(self, query: SectorHistoryQuery) -> SectorHistoryView:
        response = self.request(Operation.SECTOR_HISTORY, sector_history=query)
        if not isinstance(response.sector_history, SectorHistoryView):
            raise DomainError('validation_failed', 'missing sector history')
        return response.sector_history

    def sector_settings(self, params=None) -> SectorAlertParams:
        response = self.request(Operation.SECTOR_SETTINGS, sector_params=params)
        if not isinstance(response.sector_params, SectorAlertParams):
            raise DomainError('validation_failed', 'missing sector settings')
        return response.sector_params

    def screener(self, query: ScreenerQuery) -> ScreenerView:
        response = self.request(Operation.SCREENER, screener=query)
        if not isinstance(response.screener, ScreenerView):
            raise DomainError('validation_failed', 'missing screener view')
        return response.screener

    def screener_settings(self, params=None) -> ScreenerParams:
        response = self.request(Operation.SCREENER_SETTINGS, screener_params=params)
        if not isinstance(response.screener_params, ScreenerParams):
            raise DomainError('validation_failed', 'missing screener settings')
        return response.screener_params

    def research_strategies(self, query: ResearchStrategyQuery) -> ResearchStrategyView:
        response = self.request(Operation.RESEARCH_STRATEGIES, research_strategy=query)
        if not isinstance(response.research_strategy, ResearchStrategyView):
            raise DomainError('validation_failed', 'missing research strategy view')
        return response.research_strategy

    def shadow_record(self, query: ShadowQuery) -> ShadowView:
        response = self.request(Operation.SHADOW_RECORD, shadow=query)
        if not isinstance(response.shadow, ShadowView):
            raise DomainError('validation_failed', 'missing shadow record')
        return response.shadow

    def notice_source(self) -> str:
        """Which engine this facade asks: the same for every account of it, whatever facade asks."""
        return self._engine

    def book_source(self, context_id: str, context_epoch: int) -> str:
        """This facade has one engine, whatever the context."""
        return self._engine

    def notices(self, query: NoticeQuery) -> NoticeBoard:
        with _capture_authenticated_session(self) as captured:
            response = self.request(Operation.NOTICES, notices=query)
        if not isinstance(response.notices, NoticeBoard):
            raise DomainError('validation_failed', 'missing notices')
        authenticated_identity = next((ident for resp, ident in reversed(captured) if resp is response), None)
        if authenticated_identity is None:
            raise DomainError('state_conflict', 'unauthenticated notice response identity')
        try:
            current_session = read_session(self.root)
        except (OSError, ValueError, DomainError) as exc:
            raise DomainError('state_conflict', 'engine session unavailable during read') from exc
        current_identity = _session_identity(current_session)
        if current_identity is None or current_identity != authenticated_identity:
            raise DomainError('state_conflict', 'engine started again during read')
        return replace(response.notices, engine=self._engine, run=_run_token(authenticated_identity))

    def market_preferences(self) -> str:
        return self.request(Operation.MARKET_PREFERENCES).market_selected

    def alerts(self, command: AlertCommand) -> AlertSnapshot:
        response = self.request(Operation.ALERTS, alert=command)
        if not isinstance(response.alerts, AlertSnapshot):
            raise DomainError('validation_failed', 'missing alert snapshot')
        return response.alerts

    def snapshot(self) -> UiState:
        if self._use_instance_closed_cache and self.closed_state is not None:
            return self.closed_state
        with _capture_authenticated_session(self) as captured:
            response = self.request(Operation.SNAPSHOT)
        if not isinstance(response.state, UiState):
            raise DomainError('validation_failed', 'missing read model')
        authenticated_identity = next(
            (ident for resp, ident in reversed(captured) if resp.request_id == response.request_id and resp.state is not None),
            None,
        )
        if authenticated_identity is not None:
            bind_response_provenance(response.state, self._engine, _run_token(authenticated_identity))
        self.environment, self.account_ref = response.state.environment, response.state.account_ref
        return response.state

    def execute(self, command: UiCommand) -> UiReceipt:
        from quantlab.trading.application.auto_strategy_service import AUTO_STRATEGY_ACTIONS
        from quantlab.trading.application.contracts import UiAction

        operation = (
            Operation.BUILD_AUTO_STRATEGY
            if command.action is UiAction.BUILD_AUTO_STRATEGY
            else Operation.AUTO_STRATEGY_COMMAND
            if command.action in AUTO_STRATEGY_ACTIONS
            else Operation.COMMAND
        )
        with _capture_authenticated_session(self) as captured:
            response = self.request(operation, command=command)
        if not isinstance(response.receipt, UiReceipt):
            raise DomainError('validation_failed', 'missing command receipt')
        authenticated_identity = next(
            (ident for resp, ident in reversed(captured) if resp.request_id == response.request_id and resp.receipt is response.receipt),
            None,
        )
        if authenticated_identity is not None:
            run = _run_token(authenticated_identity)
            bind_response_provenance(response.receipt, self._engine, run)
            if response.state is not None:
                bind_response_provenance(response.state, self._engine, run)
        if response.state is not None and response.state.engine_state == 'CLOSED':
            self.closed_state = response.state
        return response.receipt
