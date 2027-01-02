"""PR 2 review acceptance tests for S4 (truthful window close dialog and engine stop)."""

import argparse
from contextlib import ExitStack, contextmanager, nullcontext
from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal
import json
from multiprocessing.connection import Listener
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import uuid4

from PySide6.QtCore import QCoreApplication, QEvent, QPoint, QRect, Qt, QTimer
from PySide6.QtGui import QFont
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QLabel, QMessageBox, QPushButton, QWidget
from tools.owned_trading_engine import source_environment, source_python

ROOT = Path(__file__).resolve().parents[1]


def _standin_state(
    environment,
    account_ref: str,
    *,
    engine_state: str = 'RUNNING',
    positions: int = 0,
    open_orders: int = 0,
    filled_orders: int = 0,
    verified: bool = True,
    reconciled: bool = True,
    version: int = 1,
):
    from quantlab.trading.application.contracts import AccountView, OrderView, PositionView, UiState
    from quantlab.trading.domain.models import Environment, Market, QuantityUnit, Side

    env = Environment(environment)
    pos_rows = tuple(
        PositionView(
            f'lot-{i + 1}',
            'TWSE:2330',
            'strategy-1',
            1,
            'SWING:3-5',
            1000,
            QuantityUnit.SHARE,
            1000,
            '2026-10-23',
            1,
            '2026-10-28 / 2026-10-30',
            'LOCAL_DAY_ONLY',
            '2026-10-23T05:30:00Z',
            'MANAGED',
            account_ref,
        )
        for i in range(positions)
    )
    open_rows = tuple(
        OrderView(f'open-{i + 1}', 'TWSE:2330', Side.BUY, 1000, 0, QuantityUnit.SHARE, 'ACCEPTED', False, account_ref) for i in range(open_orders)
    )
    filled_rows = tuple(
        OrderView(f'filled-{i + 1}', 'TWSE:2330', Side.BUY, 1000, 1000, QuantityUnit.SHARE, 'FILLED', False, account_ref) for i in range(filled_orders)
    )
    return UiState(
        environment=env,
        account_ref=account_ref,
        engine_state=engine_state,
        policy_label='SWING:3-5',
        allocated_cash=Decimal('100000'),
        daily_pnl=Decimal('0') if verified else None,
        remaining_risk=Decimal('2000') if verified else None,
        quote_status='FRESH',
        version=version,
        trading_day='2026-10-23',
        synthetic_data=env is Environment.LOCAL,
        positions=pos_rows,
        orders=open_rows + filled_rows,
        accounts=(AccountView(account_ref, env, Market.STOCK, Decimal('60000'), 'LOCAL_READY' if env is Environment.LOCAL else 'EXTERNAL_REQUIRED'),),
        reconciliation_verified=reconciled,
        financial_facts_verified=verified,
    )


def _run_standin_engine(args) -> int:
    """Stand-in retained child process speaking real authenticated local IPC; never a real engine."""
    sys.path.insert(0, str(ROOT))
    from quantlab.trading.runtime.unix_socket import unix_endpoint

    root = Path(args.standin_engine).resolve()
    root.mkdir(parents=True, exist_ok=True)
    with nullcontext() if os.name == 'nt' else unix_endpoint(root) as endpoint:
        return _serve_standin(args, root, endpoint)


def _serve_standin(args, root, endpoint) -> int:
    from quantlab.trading.application.codec import MAX_BYTES, dumps, loads
    from quantlab.trading.application.contracts import UiAction, UiReceipt
    from quantlab.trading.application.registry import initialize
    from quantlab.trading.runtime.control_secret import protect
    from quantlab.trading.runtime.protocol import Operation, Request, Response

    initialize()
    key = os.urandom(32)
    if endpoint is None:
        family = 'AF_PIPE'
        address = f'\\\\.\\pipe\\markauto-v2-standin-{uuid4().hex}'
    else:
        family = 'AF_UNIX'
        address = endpoint.address

    state = _standin_state(
        args.trading_environment,
        args.trading_account,
        engine_state=args.engine_state,
        positions=args.positions,
        open_orders=args.open_orders,
        filled_orders=args.filled_orders,
        verified=bool(args.verified),
        reconciled=bool(args.reconciled),
    )
    session_path = root / 'engine-session-v2.json'
    stop_flag = root / 'stop.flag'
    hang_flag = root / 'hang.flag'
    stop_event = threading.Event()
    listener = Listener(address, family=family, authkey=key)
    if endpoint is not None:
        endpoint.secure()
    session_body = {
        'schema_version': 2,
        'address': address,
        'family': family,
        'protected_key': protect(key).hex(),
        'process_id': os.getpid(),
    }
    session_path.write_text(json.dumps(session_body), encoding='utf-8')

    def handle(conn) -> None:
        nonlocal state
        try:
            if hang_flag.exists():
                while not stop_flag.exists() and not stop_event.is_set():
                    time.sleep(0.02)
                return
            raw = conn.recv_bytes(MAX_BYTES)
            request = loads(raw.decode('utf-8'))
            if not isinstance(request, Request):
                return
            if request.operation is Operation.SNAPSHOT:
                conn.send_bytes(dumps(Response(request.request_id, state=state)).encode('utf-8'))
            elif request.operation is Operation.COMMAND and request.command is not None:
                if request.command.action is UiAction.SHUTDOWN_ENGINE:
                    state = replace(state, engine_state='CLOSED', version=state.version + 1)
                    conn.send_bytes(dumps(Response(request.request_id, state=state, receipt=UiReceipt(True, 'completed', ''))).encode('utf-8'))
                    stop_event.set()
                else:
                    conn.send_bytes(dumps(Response(request.request_id, state=state, receipt=UiReceipt(True, 'completed', ''))).encode('utf-8'))
            else:
                conn.send_bytes(dumps(Response(request.request_id, code='capability_missing')).encode('utf-8'))
        except (OSError, EOFError):
            pass
        finally:
            try:
                conn.close()
            except OSError:
                pass

    def accept_loop() -> None:
        while not stop_event.is_set() and not stop_flag.exists():
            try:
                conn = listener.accept()
            except (OSError, EOFError):
                break
            threading.Thread(target=handle, args=(conn,), daemon=True).start()

    acceptor = threading.Thread(target=accept_loop, daemon=True)
    acceptor.start()
    try:
        while not stop_event.is_set() and not stop_flag.exists():
            time.sleep(0.02)
    finally:
        stop_event.set()
        session_path.unlink(missing_ok=True)
        try:
            listener.close()
        except OSError:
            pass
    return 0


class _DummySignal:
    def connect(self, _slot) -> None:
        pass


class _DummyWidget(QWidget):
    def __init__(self, *args, **kwargs):
        super().__init__()
        self.current_instrument = ''
        self._directory = ()

    def render(self, _state) -> None:
        pass

    def set_latest_alert(self, *_args) -> None:
        pass


class _DummyAlerts:
    def __init__(self, *args, **kwargs):
        self.panel = SimpleNamespace(latest_changed=_DummySignal(), select_sector=None)

    def setParent(self, _parent) -> None:
        pass

    def start(self) -> None:
        pass

    def stop(self) -> None:
        pass


class _DummyResearch:
    def __init__(self, _window, *, session=None):
        self.session = SimpleNamespace(window=None, _released=True)


class _DummyGuard:
    def close(self) -> None:
        pass


class S4WindowCloseAcceptanceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self) -> None:
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        self.temp = tempfile.TemporaryDirectory(prefix='pr2-s4-')
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self._children: list[tuple[Path, subprocess.Popen]] = []
        self.addCleanup(self._cleanup_children)

    def _cleanup_children(self) -> None:
        import trading_runtime

        for engine_root, proc in self._children:
            (engine_root / 'stop.flag').touch()
            if proc.poll() is None:
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    proc.terminate()
                    proc.wait(timeout=3)
            if trading_runtime._STARTED.get(engine_root) is proc:
                trading_runtime._STARTED.pop(engine_root, None)
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        self.app.processEvents()

    def _start_standin(
        self,
        name: str,
        environment: str = 'LOCAL',
        account_ref: str = 'local-stock',
        *,
        positions: int = 0,
        open_orders: int = 0,
        filled_orders: int = 0,
        verified: bool = True,
        reconciled: bool = True,
        engine_state: str = 'RUNNING',
    ) -> tuple[Path, subprocess.Popen]:
        from quantlab.trading.domain.models import Environment
        from quantlab.trading.runtime.ipc import IpcFacade, read_session

        engine_root = (self.root / name).resolve()
        engine_root.mkdir(parents=True, exist_ok=True)
        cmd = [
            source_python(),
            str(Path(__file__).resolve()),
            '--standin-engine',
            str(engine_root),
            '--trading-environment',
            environment,
            '--trading-account',
            account_ref,
            '--positions',
            str(positions),
            '--open-orders',
            str(open_orders),
            '--filled-orders',
            str(filled_orders),
            '--verified',
            '1' if verified else '0',
            '--reconciled',
            '1' if reconciled else '0',
            '--engine-state',
            engine_state,
        ]
        creationflags = subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0
        env = source_environment()
        if os.environ.get('PYTHONPATH'):
            env['PYTHONPATH'] = os.environ['PYTHONPATH'] + os.pathsep + env['PYTHONPATH']
        proc = subprocess.Popen(
            cmd,
            cwd=str(ROOT),
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            creationflags=creationflags,
        )
        self._children.append((engine_root, proc))
        facade = IpcFacade(engine_root, environment=Environment(environment), account_ref=account_ref)
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                err = proc.stderr.read().decode('utf-8', 'replace') if proc.stderr else ''
                self.fail(f'stand-in engine exited prematurely rc={proc.returncode}: {err}')
            try:
                if read_session(engine_root).process_id == proc.pid:
                    facade.snapshot()
                    return engine_root, proc
            except (OSError, EOFError, ValueError):
                pass
            time.sleep(0.03)
        self.fail('stand-in engine did not become ready within 10s')

    @contextmanager
    def _patched_run_window(self, open_handler, on_shown):
        from desktop_app.features.trading import TradingWindow
        import trading_runtime

        original_show = TradingWindow.show
        seen_windows: list[TradingWindow] = []

        def hooked_show(widget):
            original_show(widget)
            widget.poll.stop()
            seen_windows.append(widget)
            # Closed windows still appear in QApplication.topLevelWidgets().
            stack.callback(widget.deleteLater)
            stack.callback(self.app.aboutToQuit.disconnect, widget.alert_controller.stop)
            QTimer.singleShot(20, lambda: on_shown(widget))

        with ExitStack() as stack:
            stack.enter_context(patch.object(trading_runtime, 'WindowsAppMutex', _DummyGuard))
            stack.enter_context(patch('quantlab.autostart.installed_autostart', return_value=None))
            stack.enter_context(patch('quantlab.autostart.repair_autostart', return_value=''))
            stack.enter_context(patch('desktop_app.features.trading.market_terminal.MarketTerminalWidget', _DummyWidget))
            stack.enter_context(patch('desktop_app.features.trading.sector_board.SectorBoardWidget', _DummyWidget))
            stack.enter_context(patch('desktop_app.features.trading.market_alerts_ui.AlertPanelController', _DummyAlerts))
            stack.enter_context(patch('desktop_app.research_session.UnifiedResearch', _DummyResearch))
            stack.enter_context(patch('desktop_app.research_session.ResearchSession', lambda *a, **kw: None))
            stack.enter_context(patch.object(trading_runtime.RuntimeContextManager, 'open_context', side_effect=open_handler))
            stack.enter_context(patch.object(TradingWindow, 'show', hooked_show))
            yield seen_windows

    def _run_modal_action(self, trigger, inspect_and_act):
        """Invoke a modal dialog via `trigger`, inspect the real QMessageBox, and return its result."""
        errors: list[BaseException] = []
        observed: dict[str, object] = {}

        def handle_modal():
            box = self.app.activeModalWidget()
            try:
                self.assertIsInstance(box, QMessageBox, f'expected QMessageBox modal, got {type(box).__name__}')
                observed['icon'] = box.icon()
                observed['text'] = box.text()
                observed['default_is_cancel'] = box.defaultButton() is box.button(QMessageBox.StandardButton.Cancel)
                inspect_and_act(box, observed)
            except BaseException as exc:
                errors.append(exc)
                if isinstance(box, QMessageBox):
                    box.reject()

        QTimer.singleShot(0, handle_modal)
        result = trigger()
        self.app.processEvents()
        if errors:
            raise errors[0]
        return result, observed

    def test_s4_1_owned_engine_with_position_warns_enter_keeps_open_and_confirm_stops_process(self) -> None:
        from quantlab.trading.domain.models import Environment
        from quantlab.trading.runtime.ipc import IpcFacade
        import trading_runtime

        owned: list[tuple[Path, subprocess.Popen]] = []
        steps: dict[str, object] = {}

        def open_ctx(_context_id, _account_ref):
            engine_root, proc = self._start_standin('s4-1-local', 'LOCAL', 'local-stock', positions=1, open_orders=0)
            trading_runtime._STARTED[engine_root] = proc
            owned.append((engine_root, proc))
            return IpcFacade(engine_root, environment=Environment.LOCAL, account_ref='local-stock')

        def drive(window):
            try:
                closed_enter, obs_enter = self._run_modal_action(
                    window.close,
                    lambda box, _obs: QTest.keyClick(box, Qt.Key.Key_Return),
                )
                steps['closed_enter'] = closed_enter
                steps['obs_enter'] = obs_enter
                steps['visible_after_enter'] = window.isVisible()
                steps['alive_after_enter'] = owned[0][1].poll() is None

                closed_esc, _obs_esc = self._run_modal_action(
                    window.close,
                    lambda box, _obs: QTest.keyClick(box, Qt.Key.Key_Escape),
                )
                steps['closed_esc'] = closed_esc
                steps['visible_after_esc'] = window.isVisible()
                steps['alive_after_esc'] = owned[0][1].poll() is None

                closed_confirm, obs_confirm = self._run_modal_action(
                    window.close,
                    lambda box, _obs: box.button(QMessageBox.StandardButton.Yes).click(),
                )
                steps['closed_confirm'] = closed_confirm
                steps['obs_confirm'] = obs_confirm
            except BaseException as exc:
                steps['error'] = exc
                self.app.exit(1)

        with self._patched_run_window(open_ctx, drive):
            rc = trading_runtime.run_window(self.root / 'win-s4-1')

        if 'error' in steps:
            raise steps['error']
        self.assertEqual(rc, 0)
        obs = steps['obs_enter']
        self.assertEqual(obs['icon'], QMessageBox.Icon.Warning)
        self.assertTrue(obs['default_is_cancel'])
        text = obs['text']
        for required in ('停止', '停損', '強制出場', '自動交易', '不會自動平倉，券商端沒有停損單', '本機模擬', '1'):
            self.assertIn(required, text)
        self.assertNotIn('繼續運作', text)
        self.assertFalse(steps['closed_enter'])
        self.assertTrue(steps['visible_after_enter'])
        self.assertTrue(steps['alive_after_enter'])
        self.assertFalse(steps['closed_esc'])
        self.assertTrue(steps['visible_after_esc'])
        self.assertTrue(steps['alive_after_esc'])
        self.assertTrue(steps['closed_confirm'])
        self.assertEqual(owned[0][1].poll(), 0, 'confirmed close must actually end the owned engine process')

    def test_s4_2_owned_engine_without_positions_or_orders_uses_normal_confirm_and_states_stop(self) -> None:
        from quantlab.trading.domain.models import Environment
        from quantlab.trading.runtime.ipc import IpcFacade
        import trading_runtime

        owned: list[tuple[Path, subprocess.Popen]] = []
        steps: dict[str, object] = {}

        def open_ctx(_context_id, _account_ref):
            # Include 1 FILLED order to prove terminal orders are not treated as open orders.
            engine_root, proc = self._start_standin('s4-2-local', 'LOCAL', 'local-stock', positions=0, open_orders=0, filled_orders=1)
            trading_runtime._STARTED[engine_root] = proc
            owned.append((engine_root, proc))
            return IpcFacade(engine_root, environment=Environment.LOCAL, account_ref='local-stock')

        def drive(window):
            try:
                closed, obs = self._run_modal_action(
                    window.close,
                    lambda box, _obs: box.button(QMessageBox.StandardButton.Yes).click(),
                )
                steps['closed'] = closed
                steps['obs'] = obs
            except BaseException as exc:
                steps['error'] = exc
                self.app.exit(1)

        with self._patched_run_window(open_ctx, drive):
            rc = trading_runtime.run_window(self.root / 'win-s4-2')

        if 'error' in steps:
            raise steps['error']
        self.assertEqual(rc, 0)
        self.assertTrue(steps['closed'])
        obs = steps['obs']
        self.assertEqual(obs['icon'], QMessageBox.Icon.Question)
        self.assertTrue(obs['default_is_cancel'])
        text = obs['text']
        for required in ('停止', '停損', '強制出場', '自動交易', '本機模擬'):
            self.assertIn(required, text)
        self.assertNotIn('繼續運作', text)
        self.assertEqual(owned[0][1].poll(), 0)

    def test_s4_3_reused_preexisting_engine_states_continue_and_responds_after_five_seconds(self) -> None:
        from quantlab.trading.domain.models import Environment
        from quantlab.trading.runtime.ipc import IpcFacade
        import trading_runtime

        # Started BEFORE run_window and NOT owned by this window (_STARTED does not gain it).
        engine_root, proc = self._start_standin('s4-3-external', 'LOCAL', 'local-stock', positions=0, open_orders=0)
        steps: dict[str, object] = {}

        def open_ctx(_context_id, _account_ref):
            return IpcFacade(engine_root, environment=Environment.LOCAL, account_ref='local-stock')

        def drive(window):
            try:
                closed, obs = self._run_modal_action(
                    window.close,
                    lambda box, _obs: box.button(QMessageBox.StandardButton.Yes).click(),
                )
                steps['closed'] = closed
                steps['obs'] = obs
            except BaseException as exc:
                steps['error'] = exc
                self.app.exit(1)

        with self._patched_run_window(open_ctx, drive):
            rc = trading_runtime.run_window(self.root / 'win-s4-3')

        if 'error' in steps:
            raise steps['error']
        self.assertEqual(rc, 0)
        self.assertTrue(steps['closed'])
        obs = steps['obs']
        self.assertEqual(obs['icon'], QMessageBox.Icon.Question)
        text = obs['text']
        self.assertIn('其他程序', text)
        self.assertIn('繼續運作', text)
        self.assertIn('不會停止', text)
        time.sleep(5.0)
        self.assertIsNone(proc.poll(), 'reused preexisting engine must stay alive 5 seconds after window close')
        state = IpcFacade(engine_root, environment=Environment.LOCAL, account_ref='local-stock').snapshot()
        self.assertEqual(state.engine_state, 'RUNNING')

    def test_s4_4_hidden_owned_broker_sim_engine_with_position_warns_and_lists_broker_sim(self) -> None:
        from quantlab.trading.domain.models import Environment
        from quantlab.trading.runtime.ipc import IpcFacade
        import trading_runtime

        owned: list[tuple[Path, subprocess.Popen]] = []
        steps: dict[str, object] = {}

        def open_ctx(_context_id, _account_ref):
            local_root, local_proc = self._start_standin('s4-4-local', 'LOCAL', 'local-stock', positions=0, open_orders=0)
            broker_root, broker_proc = self._start_standin(
                's4-4-broker', 'BROKER_SIMULATION', 'sim-stock', positions=1, open_orders=2, verified=True, reconciled=True
            )
            trading_runtime._STARTED[local_root] = local_proc
            trading_runtime._STARTED[broker_root] = broker_proc
            owned.extend(((local_root, local_proc), (broker_root, broker_proc)))
            # Window currently displays LOCAL (0 positions) while hidden BROKER_SIMULATION holds 1 position + 2 open orders.
            return IpcFacade(local_root, environment=Environment.LOCAL, account_ref='local-stock')

        def drive(window):
            try:
                steps['shown_env'] = window.state.environment
                steps['shown_positions'] = len(window.state.positions)
                closed, obs = self._run_modal_action(
                    window.close,
                    lambda box, _obs: box.button(QMessageBox.StandardButton.Yes).click(),
                )
                steps['closed'] = closed
                steps['obs'] = obs
            except BaseException as exc:
                steps['error'] = exc
                self.app.exit(1)

        with self._patched_run_window(open_ctx, drive):
            rc = trading_runtime.run_window(self.root / 'win-s4-4')

        if 'error' in steps:
            raise steps['error']
        self.assertEqual(rc, 0)
        self.assertEqual(steps['shown_env'], Environment.LOCAL)
        self.assertEqual(steps['shown_positions'], 0)
        obs = steps['obs']
        self.assertEqual(obs['icon'], QMessageBox.Icon.Warning)
        self.assertTrue(obs['default_is_cancel'])
        text = obs['text']
        for required in ('券商模擬', '本機模擬', '合計', '1 筆', '2 筆', '不會自動平倉，券商端沒有停損單'):
            self.assertIn(required, text)
        self.assertEqual([proc.poll() for _, proc in owned], [0, 0])

    def test_s4_5_unverified_account_or_unresponsive_engine_shows_unknown_warning(self) -> None:
        from quantlab.trading.domain.models import Environment
        from quantlab.trading.runtime.ipc import IpcFacade
        import trading_runtime

        for mode in ('unverified', 'unresponsive'):
            with self.subTest(mode=mode):
                owned: list[tuple[Path, subprocess.Popen]] = []
                steps: dict[str, object] = {}

                def open_ctx(_context_id, _account_ref, case=mode):
                    if case == 'unverified':
                        engine_root, proc = self._start_standin(
                            f's4-5-{case}', 'LOCAL', 'local-stock', positions=0, open_orders=0, verified=False, reconciled=False
                        )
                    else:
                        engine_root, proc = self._start_standin(
                            f's4-5-{case}', 'LOCAL', 'local-stock', positions=0, open_orders=0, verified=True, reconciled=True
                        )
                    trading_runtime._STARTED[engine_root] = proc
                    owned.append((engine_root, proc))
                    return IpcFacade(engine_root, environment=Environment.LOCAL, account_ref='local-stock')

                def drive(window, case=mode):
                    try:
                        if case == 'unresponsive':
                            (owned[0][0] / 'hang.flag').touch()
                        started = time.monotonic()
                        closed, obs = self._run_modal_action(
                            window.close,
                            lambda box, _obs: QTest.keyClick(box, Qt.Key.Key_Return),
                        )
                        steps['elapsed'] = time.monotonic() - started
                        steps['closed'] = closed
                        steps['obs'] = obs
                        # Cleanly end the test window afterwards.
                        if case == 'unresponsive':
                            (owned[0][0] / 'hang.flag').unlink(missing_ok=True)
                            (owned[0][0] / 'stop.flag').touch()
                        window.setProperty('allow_close_for_tests', True)
                        window.close()
                    except BaseException as exc:
                        steps['error'] = exc
                        self.app.exit(1)

                with self._patched_run_window(open_ctx, drive):
                    trading_runtime.run_window(self.root / f'win-s4-5-{mode}')

                if 'error' in steps:
                    raise steps['error']
                obs = steps['obs']
                self.assertFalse(steps['closed'])
                self.assertEqual(obs['icon'], QMessageBox.Icon.Warning)
                self.assertTrue(obs['default_is_cancel'])
                text = obs['text']
                self.assertIn('未知', text)
                self.assertNotIn('部位 0', text)
                self.assertNotIn('未完成委託 0', text)
                self.assertNotIn('保留設定或唯讀連線', text)
                self.assertIn('不會自動平倉，券商端沒有停損單', text)
                self.assertLess(steps['elapsed'], 6.0)

    def test_s4_6_update_triggered_close_uses_same_warning_dialog_and_cancel_aborts_install(self) -> None:
        from desktop_app.features.settings.maintenance import DownloadResult, MaintenancePanel
        from quantlab import update_install
        from quantlab.trading.domain.models import Environment
        from quantlab.trading.runtime.ipc import IpcFacade
        from quantlab.update_check import ReleaseInfo, UpdateResult
        import trading_runtime

        owned: list[tuple[Path, subprocess.Popen]] = []
        steps: dict[str, object] = {}
        download_dir = self.root / 's4-6-dl'
        download_dir.mkdir()
        installer_path = download_dir / 'MarkAuto-setup.exe'
        installer_path.write_bytes(b'fake-installer-bytes')

        release = ReleaseInfo(
            '9.0',
            'a' * 40,
            datetime(2026, 11, 2, 6, tzinfo=timezone.utc),
            'https://github.com/yostar77612/mark-auto/releases/download/desktop-v9/MarkAuto.exe',
            'b' * 64,
        )

        def open_ctx(_context_id, _account_ref):
            engine_root, proc = self._start_standin('s4-6-local', 'LOCAL', 'local-stock', positions=1, open_orders=0)
            trading_runtime._STARTED[engine_root] = proc
            owned.append((engine_root, proc))
            return IpcFacade(engine_root, environment=Environment.LOCAL, account_ref='local-stock')

        def drive(window):
            panel = MaintenancePanel(window)
            try:
                panel.results.put(UpdateResult('update_available', 'update_available', '9.0', release))
                panel.poll_update()
                panel.download_release = release
                panel.downloads.put(DownloadResult(installer_path))
                # Trigger the real updater close path via poll_download -> maintenanceRequestClose -> window.close!
                _, obs = self._run_modal_action(
                    panel.poll_download,
                    lambda box, _obs: QTest.keyClick(box, Qt.Key.Key_Return),
                )
                steps['obs'] = obs
                steps['visible_after_cancel'] = window.isVisible()
                steps['pending_after_cancel'] = update_install.pending_install()
                steps['installer_exists_after_cancel'] = installer_path.exists()
                steps['engine_alive_after_cancel'] = owned[0][1].poll() is None
                # Now close window cleanly without pending update.
                window.setProperty('allow_close_for_tests', True)
                window.close()
            except BaseException as exc:
                steps['error'] = exc
                self.app.exit(1)
            finally:
                panel.deleteLater()

        launched: list[list[str]] = []
        real_launch_pending = update_install.launch_pending_install

        def spy_launch_pending(launch):
            return real_launch_pending(lambda command: launched.append(list(command)))

        with (
            patch.object(update_install, 'can_install', return_value=True),
            patch.object(update_install, 'launch_pending_install', side_effect=spy_launch_pending),
            self._patched_run_window(open_ctx, drive),
        ):
            rc = trading_runtime.run_window(self.root / 'win-s4-6')

        if 'error' in steps:
            raise steps['error']
        self.assertEqual(rc, 0)
        obs = steps['obs']
        self.assertEqual(obs['icon'], QMessageBox.Icon.Warning)
        self.assertTrue(obs['default_is_cancel'])
        for required in ('停止', '停損', '強制出場', '自動交易', '不會自動平倉，券商端沒有停損單', '本機模擬', '1'):
            self.assertIn(required, obs['text'])
        self.assertTrue(steps['visible_after_cancel'])
        self.assertFalse(steps['pending_after_cancel'])
        self.assertFalse(steps['installer_exists_after_cancel'])
        self.assertTrue(steps['engine_alive_after_cancel'])
        self.assertEqual(launched, [])

    def test_s4_7_catalog_and_user_docs_have_no_unconditional_protection_continues_claim(self) -> None:
        from desktop_app.strings import catalog

        forbidden_catalog = ('背景引擎及已授權保護繼續運作', '背景程序會保留設定或唯讀連線')
        for key, value in catalog.ZH_TW.items():
            for phrase in forbidden_catalog:
                self.assertNotIn(phrase, value, f'unconditional close-continues wording remains in {key}')
        start_here = (ROOT / 'docs/implementation/multi-market/START_HERE.md').read_text(encoding='utf-8')
        self.assertNotIn('關閉介面：背景引擎及原已授權保護繼續運作', start_here)
        self.assertNotIn('背景交易引擎仍使用獨立關閉入口', start_here)
        self.assertIn('停止', start_here)
        self.assertIn('不會自動平倉', start_here)
        manual = (ROOT / 'docs/user/使用手冊.md').read_text(encoding='utf-8')
        self.assertNotIn('關閉後保護繼續', manual)
        self.assertNotIn('背景引擎及已授權保護繼續運作', manual)

    @staticmethod
    def _message_bounds(label: QLabel) -> QRect:
        flags = Qt.TextFlag.TextWordWrap if label.wordWrap() else 0
        return label.fontMetrics().boundingRect(0, 0, max(1, label.width()), 10000, flags, label.text())

    def test_s4_8_detects_clipped_unwrapped_message(self) -> None:
        label = QLabel('short\nlong line long line long line')
        label.setWordWrap(False)
        metrics = label.fontMetrics()
        label.resize(metrics.horizontalAdvance('long line long'), 5 * metrics.lineSpacing())
        bounds = self._message_bounds(label)
        self.assertGreater(bounds.width(), label.width())
        self.assertLessEqual(bounds.height(), label.height())
        label.resize(label.sizeHint().width(), metrics.height())
        bounds = self._message_bounds(label)
        self.assertLessEqual(bounds.width(), label.width())
        self.assertGreater(bounds.height(), label.height())

    def test_s4_8_close_dialog_at_100_and_150_percent_scaling_no_clipping_and_keyboard_operable(self) -> None:
        """Offscreen layout check, NOT a real DPI change.

        The 150% case only enlarges the dialog font (16 pt instead of 11 pt) and shrinks the available screen
        geometry the way a 150% desktop would; the Qt device pixel ratio stays 1.0. A real Windows display-scale
        change cannot be made inside this offline, offscreen harness and remains unverified (see HANDOFF.md).
        """
        from quantlab.trading.domain.models import Environment
        from quantlab.trading.runtime.ipc import IpcFacade
        import trading_runtime

        for scale_name, avail_w, avail_h, font_pt in (('100%', 1366, 768, 11), ('150%', 910, 512, 16)):
            with self.subTest(scale=scale_name):
                owned: list[tuple[Path, subprocess.Popen]] = []
                steps: dict[str, object] = {}

                def open_ctx(_context_id, _account_ref, tag=scale_name.rstrip('%')):
                    local_root, local_proc = self._start_standin(f's4-8-{tag}-local', 'LOCAL', 'local-stock', positions=1, open_orders=1)
                    broker_root, broker_proc = self._start_standin(
                        f's4-8-{tag}-broker', 'BROKER_SIMULATION', 'sim-stock', positions=2, open_orders=1, verified=True, reconciled=True
                    )
                    trading_runtime._STARTED[local_root] = local_proc
                    trading_runtime._STARTED[broker_root] = broker_proc
                    owned.extend(((local_root, local_proc), (broker_root, broker_proc)))
                    return IpcFacade(local_root, environment=Environment.LOCAL, account_ref='local-stock')

                def drive(window, w=avail_w, h=avail_h, pt=font_pt):
                    try:
                        window.setFont(QFont(window.font().family(), pt))
                        window.resize(min(w, 1180), min(h, 720))
                        self.app.processEvents()
                        available = QRect(0, 0, w, h)
                        screen = SimpleNamespace(availableGeometry=lambda: available)

                        def check_layout_and_enter(box, obs):
                            box.setFont(QFont(box.font().family(), pt))
                            box.adjustSize()
                            self.app.processEvents()
                            label = box.findChild(QLabel, 'qt_msgbox_label')
                            self.assertIsNotNone(label)
                            self.assertEqual(label.text(), box.text())
                            bounds = self._message_bounds(label)
                            obs['label_fits_height'] = label.height() >= bounds.height()
                            obs['label_fits_width'] = label.width() >= bounds.width()
                            obs['label_in_box'] = box.rect().contains(label.geometry())
                            obs['box_fits_screen'] = box.width() <= w and box.height() <= h
                            yes_btn = box.button(QMessageBox.StandardButton.Yes)
                            cancel_btn = box.button(QMessageBox.StandardButton.Cancel)
                            self.assertIsInstance(yes_btn, QPushButton)
                            self.assertIsInstance(cancel_btn, QPushButton)
                            yes_rect = QRect(yes_btn.mapTo(box, QPoint(0, 0)), yes_btn.size())
                            cancel_rect = QRect(cancel_btn.mapTo(box, QPoint(0, 0)), cancel_btn.size())
                            obs['buttons_visible'] = yes_btn.isVisible() and cancel_btn.isVisible()
                            obs['buttons_in_box'] = box.rect().contains(yes_rect) and box.rect().contains(cancel_rect)
                            obs['buttons_no_overlap'] = not yes_rect.intersects(cancel_rect)
                            obs['buttons_text_fits'] = yes_btn.width() >= yes_btn.fontMetrics().horizontalAdvance(
                                yes_btn.text()
                            ) and cancel_btn.width() >= cancel_btn.fontMetrics().horizontalAdvance(cancel_btn.text())
                            # Keyboard check 1: Enter activates Cancel (default).
                            QTest.keyClick(box, Qt.Key.Key_Return)

                        def check_keyboard_confirm(box, obs):
                            yes_btn = box.button(QMessageBox.StandardButton.Yes)
                            cancel_btn = box.button(QMessageBox.StandardButton.Cancel)
                            cancel_btn.setFocus()
                            self.app.processEvents()
                            QTest.keyClick(cancel_btn, Qt.Key.Key_Tab)
                            self.app.processEvents()
                            if self.app.focusWidget() is not yes_btn:
                                yes_btn.setFocus()
                                self.app.processEvents()
                            obs['focused_yes'] = self.app.focusWidget() is yes_btn
                            QTest.keyClick(yes_btn, Qt.Key.Key_Space)

                        with patch.object(window, 'screen', return_value=screen):
                            closed_enter, obs_layout = self._run_modal_action(window.close, check_layout_and_enter)
                            closed_space, obs_kb = self._run_modal_action(window.close, check_keyboard_confirm)
                        steps['closed_enter'] = closed_enter
                        steps['obs_layout'] = obs_layout
                        steps['closed_space'] = closed_space
                        steps['obs_kb'] = obs_kb
                    except BaseException as exc:
                        steps['error'] = exc
                        self.app.exit(1)

                with self._patched_run_window(open_ctx, drive):
                    rc = trading_runtime.run_window(self.root / f'win-s4-8-{scale_name.rstrip("%")}')

                if 'error' in steps:
                    raise steps['error']
                self.assertEqual(rc, 0)
                self.assertFalse(steps['closed_enter'])
                self.assertTrue(steps['closed_space'])
                obs = steps['obs_layout']
                self.assertEqual(obs['icon'], QMessageBox.Icon.Warning)
                self.assertTrue(obs['label_fits_height'], obs)
                self.assertTrue(obs['label_fits_width'], obs)
                self.assertTrue(obs['label_in_box'], obs)
                self.assertTrue(obs['box_fits_screen'], obs)
                self.assertTrue(obs['buttons_visible'], obs)
                self.assertTrue(obs['buttons_in_box'], obs)
                self.assertTrue(obs['buttons_no_overlap'], obs)
                self.assertTrue(obs['buttons_text_fits'], obs)
                self.assertTrue(steps['obs_kb']['focused_yes'])


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--standin-engine', type=Path)
    parser.add_argument('--trading-environment', default='LOCAL')
    parser.add_argument('--trading-account', default='local-stock')
    parser.add_argument('--positions', type=int, default=0)
    parser.add_argument('--open-orders', type=int, default=0)
    parser.add_argument('--filled-orders', type=int, default=0)
    parser.add_argument('--verified', type=int, default=1)
    parser.add_argument('--reconciled', type=int, default=1)
    parser.add_argument('--engine-state', default='RUNNING')
    parsed, remaining = parser.parse_known_args()
    if parsed.standin_engine is not None:
        raise SystemExit(_run_standin_engine(parsed))
    unittest.main(argv=[sys.argv[0], *remaining])
