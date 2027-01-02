"""Explicit client contexts, bounded configuration, and independent host launch.

No SDK or credential resolver is imported here. Opening a broker context starts
its disconnected host; connecting is a separate, explicit UI command.
"""

from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import stat
import subprocess
from subprocess import PIPE, STDOUT, Popen
import sys
from typing import TYPE_CHECKING
from threading import RLock, Thread, local
import time
from uuid import uuid4

from quantlab.trading.application.contracts import ContextOption, UiAction, UiCommand, UiState
from quantlab.trading.domain.models import Environment
from quantlab.trading.domain.validation import DomainError, identity
from .config import RuntimeLaunch, RuntimeProfile, load_profile, read_runtime_document
from .engine_log import upgrade
from .engine_log import warn as warn_engine_log
from .ipc import IpcFacade, _SessionIdentity, _capture_authenticated_session, _session_identity, read_session

if TYPE_CHECKING:
    from .sinopac_settings import SinopacSettingsStore

_STARTED: dict[Path, subprocess.Popen] = {}
_CLOSED: dict[Path, tuple[UiState, int | None]] = {}  # the state and process of an engine closed from here
_CLOSED_IDENTITY: dict[Path, _SessionIdentity] = {}
_STATE_LOCK = RLock()
_CLOSE_EPOCH: dict[Path, int] = {}
_LAUNCH_EPOCH: dict[Path, int] = {}
_OBSERVED_LIVE: dict[Path, dict[_SessionIdentity, int]] = {}
_OBSERVATION_SEQ = 0
_EXECUTE_CAPTURE = local()
_SNAPSHOT_CAPTURE = local()
# How long a newly started engine may take to publish its session while it is still running. Opening the K-line cache
# runs its full integrity check after an unclean exit or every 30 days (OPT-1 P10); on a multi-GB cache that alone takes
# tens of seconds, so the former 15 s budget reported startup_failed and left a healthy engine running unowned.
_STARTUP_SECONDS = 180


def _alive(process_id: int) -> bool:
    if process_id <= 0:
        return True  # Unknown metadata is not permission to replace an owner.
    if os.name != 'nt':
        try:
            os.kill(process_id, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            pass
        return True
    # Read-only process identity probe; never signal, terminate or steal a live
    # process. Access denied stays conservatively alive.
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.GetExitCodeProcess.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
    kernel.GetExitCodeProcess.restype = wintypes.BOOL
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    kernel.CloseHandle.restype = wintypes.BOOL
    handle = kernel.OpenProcess(0x1000, False, process_id)
    if not handle:
        return ctypes.get_last_error() != 87
    try:
        code = wintypes.DWORD()
        return not kernel.GetExitCodeProcess(handle, ctypes.byref(code)) or code.value == 259
    finally:
        kernel.CloseHandle(handle)


def _next_observation_seq() -> int:
    global _OBSERVATION_SEQ
    _OBSERVATION_SEQ += 1
    return _OBSERVATION_SEQ


def _record_observed_identity(root: Path, session_identity: _SessionIdentity) -> None:
    seen = _OBSERVED_LIVE.setdefault(root, {})
    seen[session_identity] = _next_observation_seq()
    if len(seen) > 32:
        oldest = min(seen, key=seen.__getitem__)
        seen.pop(oldest, None)


@contextmanager
def _capture_execute_result(target: 'ContextIpcFacade'):
    stack = getattr(_EXECUTE_CAPTURE, 'stack', None)
    if stack is None:
        stack = []
        _EXECUTE_CAPTURE.stack = stack
    slot: list[tuple[UiState | None, _SessionIdentity | None]] = []
    stack.append((target, slot))
    try:
        yield slot
    finally:
        stack.pop()


def _record_execute_result(target: 'ContextIpcFacade', state: UiState | None, session_identity: _SessionIdentity | None) -> None:
    stack = getattr(_EXECUTE_CAPTURE, 'stack', None)
    if stack:
        owner, slot = stack[-1]
        if owner is target:
            slot.append((state, session_identity))


@contextmanager
def _track_snapshot_request(target: 'ContextIpcFacade'):
    stack = getattr(_SNAPSHOT_CAPTURE, 'stack', None)
    if stack is None:
        stack = []
        _SNAPSHOT_CAPTURE.stack = stack
    seen = [False]
    stack.append((target, seen))
    try:
        yield seen
    finally:
        stack.pop()


def _mark_snapshot_request_seen(target: 'ContextIpcFacade') -> None:
    stack = getattr(_SNAPSHOT_CAPTURE, 'stack', None)
    if stack:
        owner, seen = stack[-1]
        if owner is target:
            seen[0] = True


def _record_live_observation(root: Path, session_identity: _SessionIdentity | None, *, expected_close_epoch: int | None = None) -> None:
    with _STATE_LOCK:
        if session_identity is not None:
            _record_observed_identity(root, session_identity)
        known = _CLOSED.get(root)
        closed_identity = _CLOSED_IDENTITY.get(root)
        if known is None:
            return
        if expected_close_epoch is None or _CLOSE_EPOCH.get(root, 0) == expected_close_epoch:
            _CLOSED.pop(root, None)
            _CLOSED_IDENTITY.pop(root, None)
            return
        if session_identity is not None and closed_identity is not None:
            if session_identity != closed_identity:
                _CLOSED.pop(root, None)
                _CLOSED_IDENTITY.pop(root, None)
            return
        closed_pid = known[1]
    # A shutdown was cached while this observation was in flight; only invalidate
    # it if the session now belongs to a different replacement process.
    try:
        session = read_session(root)
    except (OSError, ValueError, DomainError):
        return
    current_identity = _session_identity(session)
    replaced = current_identity != closed_identity if current_identity is not None and closed_identity is not None else session.process_id != closed_pid
    if replaced:
        with _STATE_LOCK:
            if _CLOSED.get(root) is known:
                _CLOSED.pop(root, None)
                _CLOSED_IDENTITY.pop(root, None)


def _clear_closed(root: Path, *, expected_close_epoch: int | None = None) -> None:
    _record_live_observation(root, None, expected_close_epoch=expected_close_epoch)


def _clear_closed_if_replaced(root: Path, session_or_pid: object) -> None:
    session_identity = session_or_pid if isinstance(session_or_pid, _SessionIdentity) else _session_identity(session_or_pid)
    session_pid = session_identity.process_id if session_identity is not None else getattr(session_or_pid, 'process_id', session_or_pid)
    with _STATE_LOCK:
        if session_identity is not None:
            _record_observed_identity(root, session_identity)
        known = _CLOSED.get(root)
        closed_identity = _CLOSED_IDENTITY.get(root)
        if known is None:
            return
        replaced = session_identity != closed_identity if session_identity is not None and closed_identity is not None else session_pid != known[1]
        if replaced:
            _CLOSED.pop(root, None)
            _CLOSED_IDENTITY.pop(root, None)
            _LAUNCH_EPOCH[root] = _LAUNCH_EPOCH.get(root, 0) + 1


def _mark_launch(root: Path) -> None:
    with _STATE_LOCK:
        _CLOSED.pop(root, None)
        _CLOSED_IDENTITY.pop(root, None)
        _LAUNCH_EPOCH[root] = _LAUNCH_EPOCH.get(root, 0) + 1


def _probe_live(facade: 'ContextIpcFacade'):
    root = facade.launch.root.resolve()
    with _STATE_LOCK:
        close_epoch = _CLOSE_EPOCH.get(root, 0)
    with _track_snapshot_request(facade) as seen:
        state = IpcFacade.snapshot(facade)  # authenticated probe; cached CLOSED is no answer
    if not seen[0] and getattr(state, 'engine_state', None) != 'CLOSED':
        _clear_closed(root, expected_close_epoch=close_epoch)
    return state


class ContextIpcFacade(IpcFacade):
    """Bind each envelope and read model to explicitly configured identity.

    Account selection is client navigation, not a mutation of the shared book.
    It cannot change a strategy/order's explicit account or the host's mode.
    """

    _use_instance_closed_cache = False

    def __init__(self, launch: RuntimeLaunch, configuration_id: str = ''):
        self.launch, self.configuration_id = launch, configuration_id
        super().__init__(launch.root, environment=launch.environment, account_ref=launch.account_ref)

    def _matches_closed_context(self, closed: UiState) -> bool:
        if closed.environment is not self.launch.environment:
            return False
        if self.configuration_id and closed.configuration_id != self.configuration_id:
            return False
        accounts = getattr(closed, 'accounts', None)
        if accounts is None:
            return True
        configured = any(item.account_ref == self.launch.account_ref and item.environment is self.launch.environment for item in accounts)
        pending_alias = not accounts and not getattr(closed, 'financial_facts_verified', True) and closed.account_ref == self.launch.account_ref
        connection_owner = (
            self.launch.sinopac and self.launch.account_ref == 'sinopac-pending' and closed.configuration_id == 'SINOPAC:' + self.launch.environment.value
        )
        return configured or pending_alias or connection_owner

    def request(self, operation, *, command=None, quotes=None, **optional):
        # Every other envelope field (series, alert, sector...) passes straight through: listing them here by hand is what
        # once hid the sector requests from the desktop.
        self.environment, self.account_ref = self.launch.environment, self.launch.account_ref
        fields = {name: value for name, value in optional.items() if value is not None}
        root = self.launch.root.resolve()
        with _STATE_LOCK:
            close_epoch = _CLOSE_EPOCH.get(root, 0)
        with _capture_authenticated_session(self) as captured:
            response = super().request(operation, command=command, quotes=quotes, **fields)
        session_identity = next((ident for resp, ident in reversed(captured) if resp is response), None)
        _mark_snapshot_request_seen(self)
        if response.state is not None:
            state = response.state
            if state.engine_state != 'CLOSED':
                _record_live_observation(root, session_identity, expected_close_epoch=close_epoch)
            configured = any(item.account_ref == self.launch.account_ref and item.environment is self.launch.environment for item in state.accounts)
            pending_alias = not state.accounts and not state.financial_facts_verified and state.account_ref == self.launch.account_ref
            connection_owner = (
                self.launch.sinopac and self.launch.account_ref == 'sinopac-pending' and state.configuration_id == 'SINOPAC:' + self.launch.environment.value
            )
            if state.environment is not self.launch.environment or not (configured or pending_alias or connection_owner):
                if session_identity is not None:
                    with _STATE_LOCK:
                        _record_observed_identity(root, session_identity)
                raise DomainError('capability_missing', 'host identity differs from selected context')
            if self.configuration_id and state.configuration_id != self.configuration_id:
                if session_identity is not None:
                    with _STATE_LOCK:
                        _record_observed_identity(root, session_identity)
                raise DomainError('startup_workspace_incompatible', 'running profile differs from explicitly selected profile')
            response = replace(response, state=replace(state, account_ref=self.launch.account_ref))
        elif command is None or getattr(command, 'action', None) is not UiAction.SHUTDOWN_ENGINE:
            _record_live_observation(root, session_identity, expected_close_epoch=close_epoch)
        _record_execute_result(self, response.state, session_identity)
        return response

    def execute(self, command):
        root = self.launch.root.resolve()
        with _STATE_LOCK:
            launch_epoch = _LAUNCH_EPOCH.get(root, 0)
            close_epoch = _CLOSE_EPOCH.get(root, 0)
            start_seq = _OBSERVATION_SEQ
        with _capture_execute_result(self) as captured:
            receipt = super().execute(command)
        self.closed_state = None  # subsequent reads must probe the endpoint again
        if captured:
            closed_state, session_identity = captured[-1]
            if closed_state is not None and closed_state.engine_state == 'CLOSED' and session_identity is not None:
                with _STATE_LOCK:
                    seen_other = any(obs_id != session_identity and seq > start_seq for obs_id, seq in _OBSERVED_LIVE.get(root, {}).items())
                    if _LAUNCH_EPOCH.get(root, 0) == launch_epoch and _CLOSE_EPOCH.get(root, 0) == close_epoch and not seen_other:
                        _CLOSED[root] = closed_state, session_identity.process_id
                        _CLOSED_IDENTITY[root] = session_identity
                        _CLOSE_EPOCH[root] = _CLOSE_EPOCH.get(root, 0) + 1
        return receipt

    def snapshot(self):
        """The book and the connection of one engine are read through two facades, and only one of them closes it. The other one
        would call that engine unreachable, and nothing on the screen would say that it is closed."""
        root = self.launch.root.resolve()
        with _STATE_LOCK:
            close_epoch = _CLOSE_EPOCH.get(root, 0)
        with _track_snapshot_request(self) as seen:
            try:
                state = super().snapshot()
            except (OSError, EOFError):
                with _STATE_LOCK:
                    known = _CLOSED.get(root)
                    closed_identity = _CLOSED_IDENTITY.get(root)
                    process = _STARTED.get(root)
                if known is None or closed_identity is None or (process is not None and process.poll() is None):
                    raise
                closed, process_id = known
                if closed_identity.process_id != process_id or not self._matches_closed_context(closed):
                    raise
                try:
                    session = read_session(root)
                except FileNotFoundError:
                    session = None
                if session is not None:
                    session_identity = _session_identity(session)
                    if session_identity is None:
                        raise
                    if session_identity != closed_identity:
                        _clear_closed_if_replaced(root, session_identity)
                        raise
                    if _alive(session_identity.process_id):
                        raise
                with _STATE_LOCK:
                    if _CLOSED.get(root) is not known or _CLOSED_IDENTITY.get(root) != closed_identity:
                        raise
                    process = _STARTED.get(root)
                if process is not None and process.poll() is None:
                    raise
                return replace(closed, account_ref=self.launch.account_ref)
        if not seen[0] and getattr(state, 'engine_state', None) != 'CLOSED':
            _clear_closed(root, expected_close_epoch=close_epoch)
        return state


def start_logged(root, args):
    upgrade(root)
    flags = subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0
    command = [sys.executable]
    if not getattr(sys, 'frozen', False):
        command.extend(('-B', str(Path(__file__).resolve().parents[3] / 'desktop.py')))
    command.extend(('--engine-log', str(root)))
    # Start draining before the engine can fill the pipe during logger startup.
    reader, output = os.pipe()

    def wait_for_logger():
        # Keep a second read handle so a dead logger cannot break engine writes.
        with os.fdopen(reader, 'rb') as backup:
            if status := writer.wait():
                warn_engine_log(root, f'Engine log process exited ({status})')
                while backup.read(65536):
                    pass

    with os.fdopen(output, 'wb') as pipe:
        writer = Popen(command, stdin=reader, stdout=PIPE, stderr=subprocess.DEVNULL, creationflags=flags)
        watcher = Thread(target=wait_for_logger, daemon=True)
        watcher.start()
        with writer.stdout:
            ready = writer.stdout.read(1)
        process = subprocess.Popen(
            args,
            stdin=subprocess.DEVNULL,
            stdout=pipe if ready else subprocess.DEVNULL,
            stderr=STDOUT,
            close_fds=True,
            env=dict(os.environ, MARKAUTO_LOG_STREAM='1', PYTHONUNBUFFERED='1'),
            creationflags=flags,
        )
    process.log_writer = watcher
    return process


def ensure_engine(root: Path, *, launch: RuntimeLaunch | None = None, configuration_id: str = '') -> IpcFacade:
    root = root.resolve()
    launch = RuntimeLaunch(root) if launch is None else replace(launch, root=launch.root.resolve())
    if launch.root != root:
        raise DomainError('validation_failed', 'runtime context root differs')
    if launch.environment is not Environment.LOCAL and not configuration_id:
        if launch.profile_path is not None:
            profile = load_profile(launch.profile_path, launch.environment)
            if launch.account_ref not in (profile.configuration.stock_account_ref, profile.configuration.futures_account_ref):
                raise DomainError('capability_missing', 'selected account is absent from runtime profile')
            configuration_id = profile.source_sha256
        else:
            configuration_id = 'UNCONFIGURED:' + launch.environment.value + ':' + launch.account_ref
    root.mkdir(parents=True, exist_ok=True)
    facade = ContextIpcFacade(launch, configuration_id)
    try:
        if getattr(_probe_live(facade), 'engine_state', None) != 'CLOSED':
            return facade
    except DomainError:
        # An authenticated wrong-context response is not a failed local launch.
        # Never overwrite its session or fall back to another environment.
        raise
    except (OSError, EOFError):
        pass
    try:
        session = read_session(root)
    except FileNotFoundError:
        pass
    else:
        _clear_closed_if_replaced(root, session)
        if _alive(session.process_id):
            raise DomainError('startup_workspace_busy', 'existing runtime is alive or cannot be verified') from None
    executable = Path(sys.executable).resolve()
    args = [str(executable)]
    if not getattr(sys, 'frozen', False):
        args.append(str(Path(__file__).resolve().parents[3] / 'desktop.py'))
    args.extend(('--trading-engine', str(root), '--trading-environment', launch.environment.value, '--trading-account', launch.account_ref))
    if launch.profile_path is not None:
        args.extend(('--trading-profile', str(launch.profile_path)))
    if launch.sinopac:
        args.append('--trading-sinopac')
    _mark_launch(root)
    process = start_logged(root, args)
    with _STATE_LOCK:
        _CLOSED.pop(root, None)
        _CLOSED_IDENTITY.pop(root, None)
        _STARTED[root] = process
    deadline = time.monotonic() + _STARTUP_SECONDS
    while time.monotonic() < deadline:
        if process.poll() is not None:
            process.log_writer.join(timeout=2)
            raise DomainError('startup_failed', 'configured runtime did not start; existing data retained')
        try:
            session = read_session(root)
            if session.process_id == process.pid:
                if getattr(_probe_live(facade), 'engine_state', None) != 'CLOSED':
                    return facade
        except DomainError as exc:
            if exc.code in ('capability_missing', 'startup_workspace_incompatible'):
                raise
        except (OSError, EOFError, ValueError):
            pass
        time.sleep(0.1)
    raise DomainError('startup_failed', 'runtime startup deadline; inspect the owned process before retry')


@dataclass(frozen=True)
class _Entry:
    context_id: str
    label: str
    launch: RuntimeLaunch
    profile: RuntimeProfile | None = None
    error: str = ''
    settings: 'SinopacSettingsStore | None' = field(default=None, compare=False, repr=False)  # kept: it remembers the last known names

    def accounts(self) -> tuple[str, ...]:
        if self.settings is not None:
            aliases = (row['alias'] for row in self.settings.known_accounts())
            return tuple(dict.fromkeys((*self.settings.known_selection(), *aliases))) or (self.launch.account_ref,)
        if self.profile:
            config = self.profile.configuration
            return tuple(ref for ref in (config.stock_account_ref, config.futures_account_ref) if ref)
        if self.launch.environment is Environment.LOCAL:
            return 'local-stock', 'local-futures'
        return (self.launch.account_ref,)

    def option(self) -> ContextOption:
        return ContextOption(self.context_id, self.label, self.launch.environment, self.accounts(), 'UNAVAILABLE' if self.error else 'CONFIGURED')

    def expected_configuration(self) -> str:
        if self.launch.sinopac:
            return 'SINOPAC:' + self.launch.environment.value
        if self.profile:
            return self.profile.source_sha256
        if self.launch.environment is Environment.LOCAL:
            return ''
        return 'UNCONFIGURED:' + self.launch.environment.value + ':' + self.launch.account_ref


class RuntimeContextManager:
    """File references select isolated hosts; no startup credential discovery."""

    def __init__(self, base_root: Path, registry_path: Path | None = None):
        self.base_root = base_root.resolve()
        self.registry_path = registry_path or self.base_root / 'contexts-v2.json'
        if not self.registry_path.is_absolute():
            raise DomainError('validation_failed', 'absolute context registry required')
        self._entries: dict[str, _Entry] = {}
        self._registry_body: dict | None = None
        self.selected_context, self.selected_account = '', ''
        self.connection_context = ''
        self._lock = RLock()
        if self.registry_path.exists():
            self._load()
        if not self._entries:
            self._entries['local'] = _Entry('local', '', RuntimeLaunch(self.base_root))
            self.selected_context, self.selected_account = 'local', 'local-stock'
        if not any(entry.launch.environment is Environment.LOCAL for entry in self._entries.values()):
            if len(self._entries) >= 32:
                raise DomainError('validation_failed', 'context registry must leave room for the local lab')
            local_root = self.base_root
            if any(entry.launch.root.resolve() == local_root for entry in self._entries.values()):
                local_root = self.base_root / 'context-engines' / 'local'
            self._entries['local'] = _Entry('local', '', RuntimeLaunch(local_root))

        for root in {self.base_root, *(entry.launch.root for entry in self._entries.values()), *(self.base_root / 'context-engines').glob('*')}:
            upgrade(root)

    def _entry(self, context_id: str, label: str, launch: RuntimeLaunch, *, strict: bool = False) -> _Entry:
        if not re.fullmatch(r'[a-z0-9][a-z0-9_-]{0,79}', context_id):
            raise DomainError('validation_failed', 'bounded context identity required')
        if context_id == 'local' and launch.environment is not Environment.LOCAL:
            raise DomainError('validation_failed', 'local context identity is reserved for the local lab')
        if label:
            identity(label, 'context label')
        profile, error = None, ''
        if launch.profile_path is not None:
            try:
                profile = load_profile(launch.profile_path, launch.environment)
                if launch.account_ref not in (profile.configuration.stock_account_ref, profile.configuration.futures_account_ref):
                    raise DomainError('capability_missing', 'selected account is not in this profile')
            except DomainError as exc:
                if strict:
                    raise
                error = exc.code
        settings = None
        if launch.sinopac:
            from .sinopac_settings import SinopacSettingsStore

            settings = SinopacSettingsStore(launch.root)
        return _Entry(context_id, label or (profile.profile_alias if profile else ''), launch, profile, error, settings)

    def _load(self) -> None:
        body = read_runtime_document(self.registry_path)
        if (
            set(body)
            not in (
                {'schema_version', 'selected_context', 'selected_account', 'contexts'},
                {'schema_version', 'selected_context', 'selected_account', 'contexts', 'connection_context'},
            )
            or type(body['contexts']) is not list
            or not 1 <= len(body['contexts']) <= 32
        ):
            raise DomainError('validation_failed', 'context registry schema')
        entries, roots = {}, set()
        for item in body['contexts']:
            if type(item) is not dict or set(item) not in (
                {'context_id', 'label', 'root', 'environment', 'account_ref', 'profile_path'},
                {'context_id', 'label', 'root', 'environment', 'account_ref', 'profile_path', 'sinopac'},
            ):
                raise DomainError('validation_failed', 'context record schema')
            if any(type(item[name]) is not str for name in ('context_id', 'label', 'root', 'environment', 'account_ref')) or (
                item['profile_path'] is not None and type(item['profile_path']) is not str
            ):
                raise DomainError('validation_failed', 'context record types')
            try:
                environment = Environment(item['environment'])
            except ValueError as exc:
                raise DomainError('validation_failed', 'unknown configured runtime environment') from exc
            launch = RuntimeLaunch(
                Path(item['root']),
                environment,
                Path(item['profile_path']) if item['profile_path'] else None,
                item['account_ref'],
                sinopac=item.get('sinopac', False),
            )
            root = launch.root.resolve()
            if item['context_id'] in entries or root in roots:
                raise DomainError('validation_failed', 'contexts must have independent engine directories')
            roots.add(root)
            entry = self._entry(item['context_id'], item['label'], launch)
            entries[entry.context_id] = entry
        selected, account = body['selected_context'], body['selected_account']
        if type(selected) is not str or type(account) is not str or selected not in entries:
            raise DomainError('validation_failed', 'selected registry context/account is unavailable')
        if account not in entries[selected].accounts() and not entries[selected].error:
            # A remembered account that no longer exists (for example its alias was
            # re-keyed by the alias hardening) never selects another broker account:
            # start on the local engine and let the owner choose again.
            local = entries.get('local')
            if local is None or not local.accounts():
                raise DomainError('validation_failed', 'selected registry context/account is unavailable')
            selected, account = 'local', local.accounts()[0]
        self._entries, self.selected_context, self.selected_account = entries, selected, account
        connection = body.get('connection_context', '')
        if type(connection) is not str or connection and (connection not in entries or not entries[connection].launch.sinopac):
            raise DomainError('validation_failed', 'connection context identity')
        self.connection_context = connection
        self._registry_body = body

    def _save(self, entries: dict[str, _Entry], selected: str, account: str) -> None:
        if not 1 <= len(entries) <= 32:
            raise DomainError('validation_failed', 'context registry capacity exceeded')
        body = {
            'schema_version': 1,
            'selected_context': selected,
            'selected_account': account,
            'contexts': [
                {
                    'context_id': entry.context_id,
                    'label': entry.label,
                    'root': str(entry.launch.root),
                    'environment': entry.launch.environment.value,
                    'account_ref': entry.launch.account_ref,
                    'profile_path': str(entry.launch.profile_path) if entry.launch.profile_path else None,
                    **({'sinopac': True} if entry.launch.sinopac else {}),
                }
                for entry in entries.values()
            ],
        }
        if self.connection_context:
            body['connection_context'] = self.connection_context
        self.registry_path.parent.mkdir(parents=True, exist_ok=True)
        for path in (self.registry_path, *self.registry_path.parents):
            try:
                info = path.lstat()
            except FileNotFoundError:
                continue
            if stat.S_ISLNK(info.st_mode) or getattr(info, 'st_file_attributes', 0) & 1024:
                raise DomainError('validation_failed', 'redirected registry refused')
        if self.registry_path.exists():
            if self._registry_body is None or read_runtime_document(self.registry_path) != self._registry_body:
                raise DomainError('state_conflict', 'context registry changed in another process')
        temp = self.registry_path.with_name('contexts-' + uuid4().hex + '.tmp')
        try:
            with temp.open('x', encoding='utf-8') as stream:
                stream.write(json.dumps(body, ensure_ascii=True, sort_keys=True))
                stream.flush()
                os.fsync(stream.fileno())
            temp.replace(self.registry_path)
            self._registry_body = body
        finally:
            temp.unlink(missing_ok=True)

    def list_contexts(self) -> tuple[ContextOption, ...]:
        with self._lock:
            return tuple(entry.option() for entry in self._entries.values())

    def open_context(self, context_id: str, account_ref: str) -> IpcFacade:
        with self._lock:
            entry = self._entries.get(context_id)
        if entry is None or account_ref not in entry.accounts():
            raise DomainError('capability_missing', 'unknown configured context/account')
        if entry.error:
            raise DomainError(entry.error, 'selected profile is unavailable; current context retained')
        launch = replace(entry.launch, account_ref=account_ref)
        if entry.launch.sinopac:
            # The process seed and configuration identity do not change when a
            # client selects another discovered account in the same host.
            ensure_engine(entry.launch.root, launch=entry.launch, configuration_id=entry.expected_configuration())
            return ContextIpcFacade(launch, entry.expected_configuration())
        return ensure_engine(launch.root, launch=launch, configuration_id=entry.expected_configuration())

    def open_sinopac(self, environment: Environment) -> IpcFacade:
        if environment not in (Environment.BROKER_SIMULATION, Environment.LIVE):
            raise DomainError('capability_missing', 'broker connection environment required')
        context_id = 'sinopac-simulation' if environment is Environment.BROKER_SIMULATION else 'sinopac-live'
        with self._lock:
            entry = self._entries.get(context_id)
            if entry is None:
                launch = RuntimeLaunch(self.base_root / 'context-engines' / context_id, environment, account_ref='sinopac-pending', sinopac=True)
                entry = self._entry(context_id, '', launch)
            entries = {**self._entries, context_id: entry}
            previous = self.connection_context
            self.connection_context = context_id
            try:
                self._save(entries, self.selected_context, self.selected_account)
            except Exception:
                self.connection_context = previous
                raise
            self._entries = entries
        return ensure_engine(entry.launch.root, launch=entry.launch, configuration_id=entry.expected_configuration())

    def current_sinopac(self):
        with self._lock:
            entry = self._entries.get(self.connection_context)
        if entry is None:
            return None
        return ensure_engine(entry.launch.root, launch=entry.launch, configuration_id=entry.expected_configuration())

    def register_profile(self, profile_ref: str, environment: Environment) -> ContextOption:
        if environment is Environment.LOCAL:
            raise DomainError('capability_missing', 'local simulation does not consume broker profiles')
        profile = load_profile(Path(profile_ref), environment)
        account = profile.configuration.stock_account_ref or profile.configuration.futures_account_ref
        key = sha256((environment.value + '\0' + str(profile.source_path.resolve())).encode('utf-8')).hexdigest()[:20]
        context_id = environment.value.lower() + '-' + key
        launch = RuntimeLaunch(self.base_root / 'context-engines' / context_id, environment, profile.source_path, account)
        entry = self._entry(context_id, profile.profile_alias, launch, strict=True)
        with self._lock:
            previous = self._entries.get(context_id)
            if previous is not None and previous.expected_configuration() != entry.expected_configuration():
                try:
                    session = read_session(previous.launch.root)
                except FileNotFoundError:
                    pass
                else:
                    _clear_closed_if_replaced(previous.launch.root.resolve(), session)
                    if _alive(session.process_id):
                        raise DomainError('startup_workspace_busy', 'close the old configured engine before replacing its profile')
            entries = {**self._entries, context_id: entry}
            self._save(entries, self.selected_context, self.selected_account)
            self._entries = entries
        return entry.option()

    def configure_launch(self, environment: Environment, account_ref: str, profile_path: Path | None) -> str:
        if environment is Environment.LOCAL:
            if profile_path is not None or account_ref not in ('local-stock', 'local-futures'):
                raise DomainError('capability_missing', 'explicit local lab identity required')
            return next(key for key, entry in self._entries.items() if entry.launch.environment is Environment.LOCAL)
        if profile_path is not None:
            option = self.register_profile(str(profile_path), environment)
            if account_ref not in option.account_refs:
                raise DomainError('capability_missing', 'requested account not present in runtime profile')
            return option.context_id
        with self._lock:
            for context_id, entry in self._entries.items():
                if entry.launch.sinopac and entry.launch.environment is environment and account_ref in entry.accounts():
                    return context_id
        context_id = environment.value.lower() + '-' + sha256(account_ref.encode('utf-8')).hexdigest()[:20]
        launch = RuntimeLaunch(self.base_root / 'context-engines' / context_id, environment, None, account_ref)
        entry = self._entry(context_id, '', launch)
        with self._lock:
            entries = {**self._entries, context_id: entry}
            self._save(entries, self.selected_context, self.selected_account)
            self._entries = entries
        return context_id

    def persist_selection(self, context_id: str, account_ref: str) -> None:
        with self._lock:
            entry = self._entries.get(context_id)
            if entry is None or account_ref not in entry.accounts():
                raise DomainError('capability_missing', 'selected account is not configured')
            self._save(self._entries, context_id, account_ref)
            self.selected_context, self.selected_account = context_id, account_ref


def shutdown(root: Path, *, launch: RuntimeLaunch | None = None, configuration_id: str = '') -> None:
    launch = RuntimeLaunch(root.resolve()) if launch is None else launch
    facade = ContextIpcFacade(launch, configuration_id)
    state = facade.snapshot()
    receipt = facade.execute(UiCommand(UiAction.SHUTDOWN_ENGINE, state.version))
    if not receipt.accepted:
        raise DomainError(receipt.code)
    with _STATE_LOCK:
        process = _STARTED.pop(root.resolve(), None)
    if process is not None:
        status = process.wait(timeout=15)
        process.log_writer.join(timeout=2)
        if status != 0:
            raise DomainError('operation_failed', 'owned engine did not exit cleanly')
