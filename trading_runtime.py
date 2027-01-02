"""Desktop composition root for v2 process launch and legacy navigation."""

from contextlib import closing
from hashlib import sha256
from pathlib import Path
import logging
import os
import subprocess
import sys
import tempfile
from threading import Thread
from time import monotonic, sleep

from desktop_app.strings.catalog import ui_text
from quantlab.runtime_support import WindowsAppMutex
from quantlab.trading.application.contextnavigation import CompositeFacade
from quantlab.trading.application.contracts import UiAction, UiCommand
from quantlab.trading.application.errors import ERROR_TABLE
from quantlab.trading.domain.models import Environment
from quantlab.trading.domain.validation import DomainError
from quantlab.trading.runtime.context_client import RuntimeContextManager
from quantlab.trading.runtime.context_client import _STARTED as _STARTED, ensure_engine as ensure_engine, shutdown as shutdown
from quantlab.trading.runtime.ipc import IpcFacade, read_session


_CLOSE_GRACE_SECONDS = 5.0
_FALLBACK_CLOSE_GRACE_SECONDS = 2.0
_CLOSE_INSPECT_TIMEOUT_SECONDS = 2.0
_ASFW_ANY = 0xFFFFFFFF  # Windows AllowSetForegroundWindow(ASFW_ANY)
_ACTIVE_INSTANCE: '_V2SingleInstance | None' = None


def _allow_foreground_handoff(pid: int | None = None) -> None:
    """Grant foreground activation permission to the existing v2 process on Windows."""
    if sys.platform != 'win32':
        return
    try:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.WinDLL('user32', use_last_error=True)
        user32.AllowSetForegroundWindow.argtypes = [wintypes.DWORD]
        user32.AllowSetForegroundWindow.restype = wintypes.BOOL
        target = pid if (isinstance(pid, int) and pid > 0) else _ASFW_ANY
        user32.AllowSetForegroundWindow(target)
    except (OSError, AttributeError, ValueError):
        pass


def _force_foreground_window(window) -> None:
    """Reinforce Qt raise_/activateWindow on Windows via SetForegroundWindow(winId); ignore failures."""
    if sys.platform != 'win32':
        return
    try:
        hwnd = int(window.winId())
        if hwnd <= 0:
            return
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.WinDLL('user32', use_last_error=True)
        user32.SetForegroundWindow.argtypes = [wintypes.HWND]
        user32.SetForegroundWindow.restype = wintypes.BOOL
        user32.SetForegroundWindow(hwnd)
    except (OSError, AttributeError, TypeError, ValueError):
        pass


class _V2SingleInstance:
    """OS-backed single-instance lock and local-socket activation for the v2 desktop window."""

    def __init__(self, root: Path):
        normalized = os.path.normcase(str(root.resolve()))
        key = sha256(normalized.encode('utf-8')).hexdigest()[:24]
        self.lock_path = Path(tempfile.gettempdir()) / f'markauto-v2-window-{key}.lock'
        self.closing_path = Path(tempfile.gettempdir()) / f'markauto-v2-window-{key}.closing'
        self.server_name = f'markauto-v2-window-{key}'
        self._lock = None
        self._server = None
        self._window = None
        self.pending_inspections: dict[subprocess.Popen, Thread] = {}
        self._acquired = False
        self.owner_pid: int | None = None
        self.activations = 0

    def acquire(self) -> bool:
        from PySide6.QtCore import QLockFile

        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        lock = QLockFile(str(self.lock_path))
        lock.setStaleLockTime(0)  # Qt verifies OS PID liveness; a crashed process never leaves a blocking stale lock.
        if not lock.tryLock(0):
            try:
                info = lock.getLockInfo()
                pid = info[0] if isinstance(info, tuple) and info else 0
                self.owner_pid = int(pid) if isinstance(pid, int) and pid > 0 else None
            except Exception:
                self.owner_pid = None
            return False
        self._lock = lock
        self._acquired = True
        self.owner_pid = os.getpid()
        try:
            self.closing_path.unlink(missing_ok=True)
        except OSError:
            pass
        return True

    def mark_closing(self) -> None:
        """Record that this instance is closing (after Qt event loop exits, while shutting down engines)."""
        if self._server is not None:
            try:
                self._server.close()
            finally:
                self._server = None
        if self._acquired:
            try:
                self.closing_path.write_text(str(os.getpid()), encoding='utf-8')
            except OSError:
                pass

    def is_closing(self) -> bool:
        """Return True when the live lock holder has entered its shutdown phase."""
        try:
            recorded = self.closing_path.read_text(encoding='utf-8').strip()
        except OSError:
            return False
        if not recorded:
            return False
        return self.owner_pid is None or recorded == str(self.owner_pid)

    def attach_window(self, window) -> None:
        from PySide6.QtNetwork import QLocalServer

        self._window = window
        QLocalServer.removeServer(self.server_name)
        server = QLocalServer(window)
        if not server.listen(self.server_name):
            logging.getLogger(__name__).warning('Single-instance activation server could not listen on %s', self.server_name)
            return
        server.newConnection.connect(self._on_activation_connection)
        self._server = server

    def _on_activation_connection(self) -> None:
        while self._server is not None and self._server.hasPendingConnections():
            socket = self._server.nextPendingConnection()
            if socket is None:
                continue
            try:
                if not socket.bytesAvailable():
                    socket.waitForReadyRead(500)
                if bytes(socket.readAll()).strip() == b'ACTIVATE':
                    self.activations += 1
                    self._activate_window()
                    socket.write(b'ACTIVATED\n')
                    socket.flush()
                    if socket.bytesToWrite() > 0:
                        socket.waitForBytesWritten(500)
            finally:
                socket.disconnectFromServer()
                socket.deleteLater()

    def _activate_window(self) -> None:
        window = self._window
        if window is None:
            return
        if window.isMinimized():
            window.showNormal()
        else:
            window.show()
        window.raise_()
        window.activateWindow()
        _force_foreground_window(window)

    def activate_existing(self, timeout_ms: int = 1500) -> bool:
        from PySide6.QtNetwork import QLocalSocket

        socket = QLocalSocket()
        socket.connectToServer(self.server_name)
        if not socket.waitForConnected(timeout_ms):
            return False
        try:
            _allow_foreground_handoff(self.owner_pid)
            socket.write(b'ACTIVATE\n')
            socket.flush()
            if socket.bytesToWrite() > 0 and not socket.waitForBytesWritten(timeout_ms):
                return False
            if not socket.bytesAvailable() and not socket.waitForReadyRead(timeout_ms):
                return False
            return bytes(socket.readAll()).strip() == b'ACTIVATED'
        finally:
            socket.disconnectFromServer()

    def close(self) -> None:
        if self._server is not None:
            try:
                self._server.close()
            finally:
                self._server = None
        if self._acquired:
            try:
                from PySide6.QtNetwork import QLocalServer

                QLocalServer.removeServer(self.server_name)
            except Exception:
                pass
            try:
                self.closing_path.unlink(missing_ok=True)
            except OSError:
                pass
        if self._lock is not None:
            try:
                self._lock.unlock()
            finally:
                self._lock = None
        self._window = None
        self._acquired = False


def _notify_or_activate_existing(instance: _V2SingleInstance) -> bool:
    """Bring the existing v2 window to the foreground, or inform the user it is starting or closing."""
    from PySide6.QtWidgets import QApplication, QMessageBox

    app = QApplication.instance() or QApplication(sys.argv[:1])
    app.setApplicationName('MarkAuto')
    if instance.activate_existing():
        return True
    notice_key = 'desktop.v2.already_closing' if instance.is_closing() else 'desktop.v2.already_starting'
    QMessageBox.information(None, ui_text('v2.title'), ui_text(notice_key))
    return False


def _send_graceful_shutdown(root: Path, process: subprocess.Popen) -> None:
    """Ask one owned engine to stop, retrying a stale version at most three times; the caller confirms the exit."""
    # The accepted warning already waited for this exact child's snapshot.
    # A completed read (even an unverified account) still gets normal shutdown.
    inspection = _ACTIVE_INSTANCE.pending_inspections.get(process) if _ACTIVE_INSTANCE else None
    if inspection is not None and inspection.is_alive():
        raise DomainError('outcome_unknown', 'owned engine close inspection still pending')
    args = process.args  # ensure_engine always launches with both scope options
    facade = IpcFacade(
        root,
        environment=Environment(args[args.index('--trading-environment') + 1]),
        account_ref=args[args.index('--trading-account') + 1],
    )
    try:
        for _ in range(3):
            state = facade.snapshot()
            if state.engine_state == 'CLOSED':
                break
            receipt = facade.execute(UiCommand(UiAction.SHUTDOWN_ENGINE, state.version))
            if receipt.accepted:
                break
            if receipt.code != 'state_conflict':
                raise DomainError(receipt.code)
        else:
            raise DomainError('state_conflict', 'owned engine shutdown remained stale')
    except FileNotFoundError:
        # A concurrent normal close may remove the endpoint first.
        # The original Popen must still confirm its own exit.
        pass


def _reclaim_owned_engines(previous: dict, *, grace_seconds: float = _CLOSE_GRACE_SECONDS) -> None:
    """Gracefully stop children launched by this desktop; terminate only that exact Popen as a last resort.

    Never searches for or terminates processes by name, and never signals a foreign session endpoint.
    """
    logger = logging.getLogger(__name__)
    deadline = monotonic() + max(0.0, grace_seconds)
    for root, process in tuple(_STARTED.items()):
        if previous.get(root) is process:
            continue
        try:
            # Allow a late answer within the fallback grace, then recheck ownership.
            inspection = _ACTIVE_INSTANCE.pending_inspections.get(process) if _ACTIVE_INSTANCE else None
            if inspection is not None:
                inspection.join(max(0.0, deadline - monotonic()))
            while process.poll() is None:
                try:
                    session = read_session(root)
                except FileNotFoundError:
                    if monotonic() >= deadline:
                        break
                    sleep(0.02)
                    continue
                if session.process_id != process.pid:
                    # Endpoint belongs to a different process: treat it as not ours and never signal it.
                    logger.warning(
                        'Session endpoint at %s belongs to foreign PID %s (not owned child %s); leaving foreign endpoint untouched',
                        root,
                        session.process_id,
                        process.pid,
                    )
                    remaining = max(0.0, deadline - monotonic())
                    if remaining > 0:
                        try:
                            process.wait(timeout=remaining)
                        except subprocess.TimeoutExpired:
                            pass
                    break
                try:
                    _send_graceful_shutdown(root, process)
                except (DomainError, OSError, EOFError, ValueError) as exc:
                    logger.warning('Graceful shutdown for owned engine %s did not confirm (%s)', process.pid, type(exc).__name__)
                remaining = max(0.0, deadline - monotonic())
                if process.poll() is None and remaining > 0:
                    try:
                        process.wait(timeout=remaining)
                    except subprocess.TimeoutExpired:
                        pass
                break
            if process.poll() is None:
                logger.warning(
                    'Terminating owned engine PID %s as last resort after graceful shutdown allowance expired',
                    process.pid,
                )
                try:
                    process.terminate()
                    process.wait(timeout=5)
                except (OSError, subprocess.TimeoutExpired) as exc:
                    logger.error('Last-resort termination of owned engine PID %s failed (%s)', process.pid, type(exc).__name__)
        finally:
            if process.poll() is not None and _STARTED.get(root) is process:
                _STARTED.pop(root, None)


def _startup_failure_text(exc: BaseException) -> str:
    if isinstance(exc, DomainError) and exc.code != 'startup_failed' and exc.code in ERROR_TABLE:
        error = ERROR_TABLE[exc.code]
        return error.explanation + ' ' + error.action
    return ui_text('desktop.v2.engine_startup_failed')


def _process_scope(process: subprocess.Popen, fallback_environment: Environment, fallback_account: str) -> tuple[Environment, str]:
    """Read the explicit environment/account scope from a retained engine child's command line."""
    args = getattr(process, 'args', ())
    if isinstance(args, (list, tuple)):
        try:
            environment = Environment(args[args.index('--trading-environment') + 1])
        except (ValueError, IndexError):
            environment = fallback_environment
        try:
            account_ref = str(args[args.index('--trading-account') + 1])
        except (ValueError, IndexError):
            account_ref = fallback_account
        return environment, account_ref
    return fallback_environment, fallback_account


def _snapshots_with_deadline(facades: list[IpcFacade], timeout: float) -> list[tuple[object | None, Thread]]:
    """Query owned engines' snapshots in parallel under one shared deadline so hung children cannot compound."""
    results: list[object | None] = [None] * len(facades)
    workers: list[Thread] = []
    for index, facade in enumerate(facades):

        def read(slot: int = index, client: IpcFacade = facade) -> None:
            try:
                results[slot] = client.snapshot()
            except Exception:
                results[slot] = None

        worker = Thread(target=read, name='markauto-close-inspect', daemon=True)
        worker.start()
        workers.append(worker)
    deadline = monotonic() + max(0.0, timeout)
    for worker in workers:
        worker.join(max(0.0, deadline - monotonic()))
    return list(zip(results, workers))


def _inspect_close_engines(previous: dict, current_state, current_reachable: bool, *, current_source: str | None = None, pending=None):
    """Inspect all engines owned by this window using the exact ownership rule of _close_window_engines."""
    from desktop_app.features.trading.shell_parts import CloseEngineState, close_state_counts

    owned = []
    query_indexes: list[int] = []
    query_facades: list[IpcFacade] = []
    current_owned = False
    for root, process in tuple(_STARTED.items()):
        if previous.get(root) is process:
            continue
        environment, account_ref = _process_scope(process, current_state.environment, current_state.account_ref)
        facade = IpcFacade(root, environment=environment, account_ref=account_ref)
        source = facade.notice_source()
        matches_current = (
            source == current_source if current_source is not None else (environment, account_ref) == (current_state.environment, current_state.account_ref)
        )
        current_owned |= matches_current
        if process.poll() is None:
            try:
                session = read_session(root)
            except (DomainError, OSError, ValueError):
                session = None
            if session is not None and session.process_id == process.pid:
                query_indexes.append(len(owned))
                query_facades.append(facade)
        owned.append((process, environment, source, matches_current))

    states: list[object | None] = [None] * len(owned)
    if pending is not None:
        pending.clear()
    if query_facades:
        for slot, (state, worker) in zip(query_indexes, _snapshots_with_deadline(query_facades, _CLOSE_INSPECT_TIMEOUT_SECONDS)):
            states[slot] = state
            if pending is not None and state is None and worker.is_alive():
                pending[owned[slot][0]] = worker

    entries = []
    for (process, environment, source, matches_current), state in zip(owned, states):
        exited = process.poll() is not None
        if exited or state is None:
            entries.append(
                CloseEngineState(
                    environment,
                    will_stop=not exited,
                    engine_state='UNKNOWN',
                    positions=None,
                    open_orders=None,
                    reachable=False,
                    verified=False,
                    exited=exited,
                    displayed=matches_current,
                    identity=(source, process),
                )
            )
        else:
            verified, positions, open_orders = close_state_counts(state, reachable=True)
            entries.append(
                CloseEngineState(
                    state.environment,
                    True,
                    state.engine_state,
                    positions,
                    open_orders,
                    verified=verified,
                    displayed=matches_current,
                    identity=(source, process),
                )
            )
    if not current_owned:
        reachable = current_reachable and current_source != ''
        verified, positions, open_orders = close_state_counts(current_state, reachable=reachable)
        entries.append(
            CloseEngineState(
                current_state.environment, False, current_state.engine_state, positions, open_orders, reachable, verified, identity=(current_source or '', None)
            )
        )
    return tuple(entries)


def _close_window_engines(previous: dict) -> None:
    """Close only retained children launched during this desktop lifetime.

    Discovered/reused hosts have no new Popen handle and remain independent.
    A shutdown receipt is only an acknowledgement: success requires zero exit
    from the original retained process. This function never terminates a child:
    it raises and leaves the unconfirmed ones retained. Unless an update install
    is pending, run_window then calls _reclaim_owned_engines, which as a last
    resort terminates only this process's own Popen, never a process by name.
    """
    started = monotonic()
    deadline = started + 5
    errors = []
    for root, process in tuple(_STARTED.items()):
        if previous.get(root) is process:
            continue
        try:
            while process.poll() is None:
                try:
                    session = read_session(root)
                except FileNotFoundError:
                    # Startup can fail before publishing its endpoint. Give
                    # only this retained child the remaining close allowance.
                    if monotonic() >= deadline:
                        raise DomainError('outcome_unknown', 'owned engine endpoint unavailable') from None
                    sleep(0.02)
                    continue
                if session.process_id != process.pid:
                    raise DomainError('startup_workspace_busy', 'owned engine endpoint identity changed')
                _send_graceful_shutdown(root, process)
                break
            if process.wait(timeout=max(0, deadline - monotonic())) != 0:
                raise DomainError('operation_failed', 'owned engine exited abnormally')
            if _STARTED.get(root) is process:
                _STARTED.pop(root)
            logging.getLogger(__name__).info('Owned engine %s exited normally after %.3fs', process.pid, monotonic() - started)
        except (DomainError, OSError, EOFError, subprocess.TimeoutExpired) as exc:
            errors.append(exc)
            logging.getLogger(__name__).error('Owned engine %s shutdown unconfirmed (%s)', process.pid, type(exc).__name__)
    if errors:
        raise DomainError('outcome_unknown', 'owned engine shutdown unconfirmed; retained processes were not terminated') from errors[0]


def default_root() -> Path:
    # Additive v2-only location. Never discovers v1 data or credential stores.
    return Path(os.environ.get('LOCALAPPDATA', str(Path.home() / '.local' / 'share'))) / 'MarkAuto-v2' / 'local'


def run_window(
    root: Path | None = None,
    *,
    environment: Environment | None = None,
    account_ref: str | None = None,
    profile_path: Path | None = None,
    contexts_path: Path | None = None,
    research_bootstrap: Path | None = None,
) -> int:
    # UI and independent engine each own a handle to the existing installer
    # presence guard. Closing one lifetime must not expose the other's files.
    global _ACTIVE_INSTANCE
    from quantlab.update_install import cancel_pending_install, launch_pending_install, pending_install

    result = 1
    try:
        with closing(WindowsAppMutex()):
            instance = _V2SingleInstance(root or default_root())
            if not instance.acquire():
                _notify_or_activate_existing(instance)
                return 0
            previous_instance = _ACTIVE_INSTANCE
            _ACTIVE_INSTANCE = instance
            previous = dict(_STARTED)
            try:
                try:
                    result = _run_window(
                        root,
                        environment=environment,
                        account_ref=account_ref,
                        profile_path=profile_path,
                        contexts_path=contexts_path,
                        research_bootstrap=research_bootstrap,
                        startup_previous=previous,
                    )
                finally:
                    instance.mark_closing()
                    try:
                        _close_window_engines(previous)
                    except (DomainError, OSError) as exc:
                        if pending_install():
                            raise
                        _reclaim_owned_engines(previous, grace_seconds=_FALLBACK_CLOSE_GRACE_SECONDS)
                        logging.getLogger(__name__).warning('Recovered unconfirmed owned engines on window close (%s)', type(exc).__name__)
            finally:
                _ACTIVE_INSTANCE = previous_instance
                instance.close()
    except (DomainError, OSError):
        if not pending_install():
            raise
        _abort_update('update_shutdown_failed')
        return 1
    if result != 0:
        cancel_pending_install()
        return result
    # All retained child exits are confirmed and our guard has been released.
    # The independent helper additionally waits for this exact desktop PID and
    # refuses another application/engine's still-present installation guard.
    try:
        launch_pending_install(
            lambda command: subprocess.Popen(
                command,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=subprocess.CREATE_NO_WINDOW,
                close_fds=True,
            )
        )
    except OSError:
        _abort_update('update_install_start_failed')
        return 1
    return result


def _abort_update(code: str) -> None:
    from PySide6.QtWidgets import QMessageBox
    from quantlab.desktop_errors import error_message
    from quantlab.update_install import cancel_pending_install

    try:
        cancel_pending_install()
    except OSError:
        # A complete download can remain when the OS refuses removal; no
        # installer is launched and no installed/user file has been touched.
        logging.getLogger(__name__).error('Update temporary download cleanup refused')
    QMessageBox.critical(None, 'MarkAuto', error_message(code))


def _presentation_options(root: Path) -> dict:
    from quantlab.research_core.adapters.settings_store import SettingsStore

    store = SettingsStore(root / 'trading-presentation-v1.json')
    try:
        saved = store.load()
    except (OSError, ValueError, RuntimeError):
        saved = {}

    def save(key, values):
        current = store.load()
        current[key] = list(values)
        store.save(current)

    return {
        'position_columns': saved.get('position_columns'),
        'save_position_columns': lambda values: save('position_columns', values),
        'order_columns': saved.get('order_columns'),
        'save_order_columns': lambda values: save('order_columns', values),
        'strategy_columns': saved.get('strategy_columns'),
        'save_strategy_columns': lambda values: save('strategy_columns', values),
        'performance_columns': saved.get('performance_columns'),
        'save_performance_columns': lambda values: save('performance_columns', values),
        'windows_notices': saved.get('windows_notices'),
        'save_windows_notices': lambda values: save('windows_notices', values),
    }


def _run_window(
    root: Path | None = None,
    *,
    environment: Environment | None = None,
    account_ref: str | None = None,
    profile_path: Path | None = None,
    contexts_path: Path | None = None,
    research_bootstrap: Path | None = None,
    startup_previous: dict | None = None,
) -> int:
    # Qt remains optional until the desktop entry is explicitly selected.
    from PySide6.QtWidgets import QApplication, QMessageBox

    # Presentation is assembled here, not imported by the application core.
    from desktop_app.features.trading import TradingWindow
    from desktop_app.features.trading.market_terminal import MarketTerminalWidget
    from desktop_app.features.trading.market_alerts_ui import AlertPanelController
    from desktop_app.features.trading.market_terminal_layout import OPTIONAL_PANELS, PANEL_IDS, terminal_preset
    from desktop_app.components.charts import CandlestickChart
    from quantlab.research_core.adapters.market_layout import LayoutStore
    from quantlab.trading.adapters.storage.startup_preferences import StartupPreferences
    from quantlab.trading.runtime.sinopac_calendar import built_in_calendar
    from desktop_app.features.market.workspace import WorkspacePanel
    from desktop_app.shell.theme import (
        rise_fall_colors,
        _apply_terminal_theme,
        _apply_trading_page_theme,
        style_strategy_table,
        style_automatic_controls,
    )

    # Share the installed product icon without starting its legacy runtime.
    from desktop_app.components.icon import application_icon

    app = QApplication.instance() or QApplication(sys.argv[:1])
    from quantlab import __version__

    app.setApplicationName('MarkAuto')
    app.setOrganizationName('MarkAuto')
    app.setApplicationVersion(__version__)
    app.setWindowIcon(application_icon(app))
    from quantlab.autostart import installed_autostart, repair_autostart
    from quantlab.desktop_errors import error_message
    from quantlab.update_download import download_installer
    from quantlab.update_install import can_install, cancel_pending_install, queue_install

    app.setProperty('autostartController', installed_autostart())
    app.setProperty('maintenanceDownload', download_installer)
    app.setProperty('maintenanceCanInstall', can_install)
    app.setProperty('maintenanceQueueInstall', queue_install)
    app.setProperty('maintenanceCancelInstall', cancel_pending_install)

    autostart_error = repair_autostart()
    if autostart_error:
        QMessageBox.warning(None, 'MarkAuto', error_message(autostart_error))
    if startup_previous is None:
        startup_previous = dict(_STARTED)
    try:
        contexts = RuntimeContextManager(root or default_root(), contexts_path)
        selected, account = contexts.selected_context, account_ref or contexts.selected_account
        if environment is not None:
            account = account_ref or ('local-stock' if environment is Environment.LOCAL else '')
            if not account:
                raise DomainError('validation_failed', 'non-local account alias must be explicitly selected')
            selected = contexts.configure_launch(environment, account, profile_path)
        current = contexts.open_context(selected, account)
        contexts.persist_selection(selected, account)
        facade = CompositeFacade(contexts, selected, current)
    except (OSError, ValueError) as exc:
        _reclaim_owned_engines(startup_previous, grace_seconds=_CLOSE_GRACE_SECONDS)
        QMessageBox.critical(None, ui_text('v2.title'), _startup_failure_text(exc))
        return 1
    initial = facade.snapshot()
    layout_store = LayoutStore(
        root or default_root(),
        panel_ids=PANEL_IDS,
        areas=('left', 'center', 'right'),
        file_name='market-terminal-layout-v1.json',
        default_layout=terminal_preset(),
        optional_panels=OPTIONAL_PANELS,
    )

    def notify_alert(message):
        host = research.session.window
        if host is not None:
            host.notify_local(message, completion=True)

    # The alert panel renders restored events while it is constructed, before the
    # terminal that hosts it exists: names fall back to codes, colours to defaults.
    terminal = None
    alerts = AlertPanelController(
        facade.alerts,
        lambda operation, completed: terminal._submit(operation, completed),
        lambda: terminal.current_instrument,
        lambda key, occurred_at: terminal.select_instrument(key, occurred_at),
        lambda key: next((item.name for item in (terminal._directory if terminal else ()) if item.instrument_id == key), key.split(':')[-1]),
        notify_alert,
        lambda: rise_fall_colors(terminal),
    )
    terminal = MarketTerminalWidget(
        facade,
        CandlestickChart(compact_header=True),
        initial,
        layout_store=layout_store,
        index_chart=CandlestickChart(show_volume=False),
        panel_factory=WorkspacePanel,
        colours=rise_fall_colors,
        alerts_panel=alerts.panel,
        style_terminal=_apply_terminal_theme,
    )
    from desktop_app.components.async_status import AsyncStatus

    from desktop_app.features.trading.market_terminal_rows import source_text, state_label
    from desktop_app.features.trading.sector_board import SectorBoardWidget

    sector_board = SectorBoardWidget(
        facade,
        CandlestickChart(compact_header=True),  # it may be 90 pixels high
        colours=rise_fall_colors,
        open_in_watch=lambda key: (window.market_tabs.setCurrentWidget(terminal), terminal.select_instrument(key)),
        add_to_watch=lambda key: terminal.add_watch(key),
        chart_labels=lambda key: (source_text(terminal._market_environment()), state_label(terminal._view(key).health.freshness)),
    )
    alerts.panel.select_sector = lambda group_id: (window.market_tabs.setCurrentWidget(sector_board), sector_board.select_group(group_id))
    pending_inspections = {}
    window = TradingWindow(
        facade,
        initial,
        market_watch=terminal,
        sector_board=sector_board,
        strategy_error_texts={code: (text.explanation, text.action) for code, text in ERROR_TABLE.items()},
        style_strategy_table=style_strategy_table,
        style_automatic_controls=style_automatic_controls,
        research_status_factory=AsyncStatus,
        startup_preferences=StartupPreferences(root or default_root()),
        auto_preflight=True,
        trading_days=built_in_calendar().days,
        close_inspector=lambda state, reachable: _inspect_close_engines(
            startup_previous, state, reachable, current_source=facade.book_source(state.context_id, state.context_epoch),
            pending=pending_inspections,
        ),
        **_presentation_options(root or default_root()),
    )
    updater_close_accepted = False

    def request_update_close() -> bool:
        nonlocal updater_close_accepted
        updater_close_accepted = False
        accepted = window.close()
        if accepted:
            updater_close_accepted = True
        else:
            cancel_pending_install()
        return accepted

    app.setProperty('maintenanceRequestClose', request_update_close)
    _apply_trading_page_theme(window)
    from desktop_app.research_session import ResearchSession, UnifiedResearch

    # One presenter/controller/session in the same Qt application. Explicit
    # test bootstraps never discover or restore the user's remembered login.
    research = UnifiedResearch(window, session=ResearchSession(window, bootstrap=research_bootstrap, restore_login=research_bootstrap is None))
    window.unified_research = research
    alerts.setParent(window)
    window.alert_controller = alerts
    alerts.panel.latest_changed.connect(terminal.set_latest_alert)
    app.aboutToQuit.connect(alerts.stop)
    alerts.start()
    window.show()
    if _ACTIVE_INSTANCE is not None:
        _ACTIVE_INSTANCE.attach_window(window)
    try:
        result = app.exec()
    finally:
        app.setProperty('maintenanceRequestClose', None)
    if _ACTIVE_INSTANCE is not None and window._close_accepted:
        _ACTIVE_INSTANCE.pending_inspections = pending_inspections
    if not updater_close_accepted:
        cancel_pending_install()
    # The normal close path already joins original workers and reconciles. An
    # externally requested event-loop exit must not unlock a still-busy session.
    if research.session.window is not None and not research.session._released:
        if not research.session.request_close():
            return 1
    # run_window confirms all children started by this desktop have exited
    # before releasing the install guard. Reused hosts remain independent.
    return result
