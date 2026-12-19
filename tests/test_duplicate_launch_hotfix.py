"""Regression tests for docs/design/hotfix-duplicate-launch.md (D1-D3)."""

from __future__ import annotations

import itertools
import json
import logging
from pathlib import Path
import subprocess
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from desktop_app.strings.catalog import ui_text
from quantlab.trading.domain.models import Environment
from quantlab.trading.domain.validation import DomainError
from quantlab.trading.runtime import context_client
from quantlab.trading.runtime.ipc import read_session
from tools.owned_trading_engine import OwnedEngineProcesses, source_environment, source_python
import desktop
import trading_runtime

ROOT = Path(__file__).resolve().parents[1]


def _child_env() -> dict[str, str]:
    env = source_environment()
    env['QT_QPA_PLATFORM'] = 'offscreen'
    env['PYTHONUTF8'] = '1'
    return env


class DuplicateLaunchHotfixTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='markauto-dup-launch-')
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve() / 'workspace'
        self.root.mkdir(parents=True, exist_ok=True)
        self.addCleanup(self._cleanup_temp_children)
        self._spawned: list[subprocess.Popen] = []

    def _cleanup_temp_children(self):
        for proc in self._spawned:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    pass

    def test_d1_second_launch_exits_zero_activates_running_window_without_spawning_engine(self):
        # Process 1 runs trading_runtime.run_window(root) with a real Qt window attached to _ACTIVE_INSTANCE.
        ready_file = self.root / 'first-ready.txt'
        report_file = self.root / 'first-report.json'
        stop_file = self.root / 'first-stop.txt'
        sentinel = self.root / 'sentinel.txt'
        sentinel.write_text('untouched', encoding='utf-8')

        first_script = '''
import json, sys
from pathlib import Path
from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication, QWidget
import trading_runtime

root = Path(sys.argv[1])
ready = Path(sys.argv[2])
report = Path(sys.argv[3])
stop = Path(sys.argv[4])

def body(*args, **kwargs):
    app = QApplication.instance() or QApplication(sys.argv[:1])
    window = QWidget()
    window.show()
    instance = trading_runtime._ACTIVE_INSTANCE
    assert instance is not None
    instance.attach_window(window)
    ready.write_text('ready', encoding='utf-8')

    def poll_stop():
        if stop.exists():
            report.write_text(json.dumps({'activations': instance.activations}), encoding='utf-8')
            window.close()
            app.quit()

    timer = QTimer(window)
    timer.timeout.connect(poll_stop)
    timer.start(25)
    return app.exec()

trading_runtime._run_window = body
raise SystemExit(trading_runtime.run_window(root))
'''
        first = subprocess.Popen(
            [source_python(), '-c', first_script, str(self.root), str(ready_file), str(report_file), str(stop_file)],
            cwd=ROOT,
            env=_child_env(),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        self._spawned.append(first)
        deadline = time.monotonic() + 15
        while not ready_file.exists() and time.monotonic() < deadline and first.poll() is None:
            time.sleep(0.05)
        self.assertTrue(ready_file.exists(), f'first instance did not become ready: rc={first.poll()}')

        # Process 2 runs trading_runtime.run_window(root): must activate Process 1, spawn no engine, and exit 0.
        second_script = '''
import json, sys
from pathlib import Path
from unittest.mock import patch
from PySide6.QtWidgets import QMessageBox
import trading_runtime

root = Path(sys.argv[1])
out = Path(sys.argv[2])
info_calls = []
crit_calls = []

def fail_body(*args, **kwargs):
    raise AssertionError('_run_window must never be called for duplicate launch')

with (
    patch.object(trading_runtime, '_run_window', side_effect=fail_body),
    patch.object(trading_runtime, 'ensure_engine', side_effect=AssertionError('must not spawn engine')),
    patch.object(QMessageBox, 'information', side_effect=lambda *a, **k: info_calls.append(a)),
    patch.object(QMessageBox, 'critical', side_effect=lambda *a, **k: crit_calls.append(a)),
):
    rc = trading_runtime.run_window(root)
out.write_text(json.dumps({'rc': rc, 'info': len(info_calls), 'critical': len(crit_calls)}), encoding='utf-8')
raise SystemExit(rc)
'''
        second_out = self.root.parent / 'second-report.json'
        second = subprocess.run(
            [source_python(), '-c', second_script, str(self.root), str(second_out)],
            cwd=ROOT,
            env=_child_env(),
            capture_output=True,
            text=True,
            timeout=20,
        )
        self.assertEqual(second.returncode, 0, second.stderr)
        second_report = json.loads(second_out.read_text(encoding='utf-8'))
        self.assertEqual(second_report, {'rc': 0, 'info': 0, 'critical': 0})

        stop_file.write_text('stop', encoding='utf-8')
        self.assertEqual(first.wait(timeout=15), 0)
        first_report = json.loads(report_file.read_text(encoding='utf-8'))
        self.assertEqual(first_report['activations'], 1)
        self.assertEqual(sentinel.read_text(encoding='utf-8'), 'untouched')
        self.assertFalse((self.root / 'engine-session-v2.json').exists())

    def test_d1_second_launch_while_first_is_starting_shows_non_error_notice_and_exits_zero(self):
        ready_file = self.root / 'starting-ready.txt'
        stop_file = self.root / 'starting-stop.txt'

        # First process holds the single-instance lock without having attached a window yet (still starting).
        first_script = '''
import sys, time
from pathlib import Path
import trading_runtime

root = Path(sys.argv[1])
ready = Path(sys.argv[2])
stop = Path(sys.argv[3])

def slow_startup(*args, **kwargs):
    ready.write_text('starting', encoding='utf-8')
    while not stop.exists():
        time.sleep(0.02)
    return 0

trading_runtime._run_window = slow_startup
raise SystemExit(trading_runtime.run_window(root))
'''
        first = subprocess.Popen(
            [source_python(), '-c', first_script, str(self.root), str(ready_file), str(stop_file)],
            cwd=ROOT,
            env=_child_env(),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        self._spawned.append(first)
        deadline = time.monotonic() + 15
        while not ready_file.exists() and time.monotonic() < deadline and first.poll() is None:
            time.sleep(0.05)
        self.assertTrue(ready_file.exists(), f'first instance did not hold lock: rc={first.poll()}')

        info_messages: list[tuple] = []
        with (
            patch.object(trading_runtime, '_run_window', side_effect=AssertionError('must not enter _run_window')),
            patch.object(trading_runtime, 'ensure_engine', side_effect=AssertionError('must not spawn engine')),
            patch('PySide6.QtWidgets.QMessageBox.information', side_effect=lambda *a, **k: info_messages.append(a)),
            patch('PySide6.QtWidgets.QMessageBox.critical', side_effect=AssertionError('must not show error dialog')),
        ):
            rc = trading_runtime.run_window(self.root)
        self.assertEqual(rc, 0)
        self.assertEqual(len(info_messages), 1)
        self.assertEqual(info_messages[0][2], ui_text('desktop.v2.already_starting'))
        self.assertIn('MarkAuto 已在啟動中，請稍候', info_messages[0][2])

        stop_file.write_text('stop', encoding='utf-8')
        self.assertEqual(first.wait(timeout=15), 0)

    def test_d1_stale_lock_from_crashed_first_process_does_not_block_new_launch(self):
        # Simulate a hard crash (os._exit) while holding the v2 window lock.
        crash_script = '''
import os, sys
from pathlib import Path
import trading_runtime

instance = trading_runtime._V2SingleInstance(Path(sys.argv[1]))
assert instance.acquire()
print(str(instance.lock_path), flush=True)
os._exit(9)
'''
        crashed = subprocess.run(
            [source_python(), '-c', crash_script, str(self.root)],
            cwd=ROOT,
            env=_child_env(),
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertEqual(crashed.returncode, 9, crashed.stderr)
        lock_path = Path(crashed.stdout.strip().splitlines()[-1])
        self.assertTrue(lock_path.exists(), 'crashed process should have left a stale lock file on disk')

        entered = []
        with patch.object(trading_runtime, '_run_window', side_effect=lambda *a, **k: (entered.append(True), 0)[1]):
            rc = trading_runtime.run_window(self.root)
        self.assertEqual(rc, 0)
        self.assertEqual(entered, [True])

    def test_d2_startup_timeout_with_unresponsive_child_terminates_only_own_popen_and_shows_new_message(self):
        engine_root = self.root / 'hung-engine'
        engine_root.mkdir(parents=True, exist_ok=True)
        hung_child = subprocess.Popen(
            [source_python(), '-c', 'import time; time.sleep(60)'],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        self._spawned.append(hung_child)

        def fake_open_context(self_mgr, selected, account):
            context_client._STARTED[engine_root] = hung_child
            raise DomainError('startup_failed', 'runtime startup deadline; inspect the owned process before retry')

        critical_calls: list[tuple] = []
        with (
            patch.object(trading_runtime, '_CLOSE_GRACE_SECONDS', 0.25),
            patch.object(trading_runtime.RuntimeContextManager, 'open_context', fake_open_context),
            patch('PySide6.QtWidgets.QMessageBox.critical', side_effect=lambda *a, **k: critical_calls.append(a)),
            self.assertLogs(trading_runtime.__name__, level=logging.WARNING) as logs,
        ):
            rc = trading_runtime.run_window(self.root)

        self.assertEqual(rc, 1)
        self.assertIsNotNone(hung_child.poll(), 'hung child Popen must be terminated as a last resort')
        self.assertNotIn(engine_root, context_client._STARTED)
        self.assertEqual(len(critical_calls), 1)
        shown = critical_calls[0][2]
        self.assertEqual(shown, ui_text('desktop.v2.engine_startup_failed'))
        self.assertNotIn('重新安裝相容版本', shown)
        self.assertTrue(any(str(hung_child.pid) in line and 'last resort' in line.lower() for line in logs.output), logs.output)

    def test_d2_startup_timeout_gracefully_shuts_down_real_engine_that_publishes_within_allowance(self):
        # Controlled caller clock triggers ensure_engine timeout immediately, while the real engine finishes
        # publishing within the 5s close allowance -> desktop shuts it down via IPC SHUTDOWN_ENGINE (exit 0).
        caller_clock = SimpleNamespace(monotonic=Mock(side_effect=itertools.chain((0,), itertools.repeat(context_client._STARTUP_SECONDS + 1))))
        critical_calls: list[tuple] = []
        with (
            OwnedEngineProcesses() as owned,
            patch.object(context_client, 'time', caller_clock),
            patch('PySide6.QtWidgets.QMessageBox.critical', side_effect=lambda *a, **k: critical_calls.append(a)),
        ):
            rc = trading_runtime.run_window(self.root)
            self.assertEqual(rc, 1)
            self.assertEqual(len(owned.owned), 1)
            child = owned.owned[0][0]
            self.assertEqual(child.poll(), 0, 'child that published within allowance should exit gracefully with code 0')
            self.assertNotIn(owned.owned[0][1].root, context_client._STARTED)
        self.assertEqual(len(critical_calls), 1)
        self.assertEqual(critical_calls[0][2], ui_text('desktop.v2.engine_startup_failed'))
        self.assertNotIn('重新安裝相容版本', critical_calls[0][2])

    def test_d3_foreign_endpoint_during_window_close_produces_no_crash_and_reclaims_only_own_child(self):
        with OwnedEngineProcesses() as foreign_owned:
            foreign_root = (self.root / 'foreign').resolve()
            foreign_facade = context_client.ensure_engine(foreign_root)
            foreign_process = foreign_owned.owned[0][0]
            self.assertEqual(read_session(foreign_root).process_id, foreign_process.pid)

            own_child = subprocess.Popen(
                [source_python(), '-c', 'import time; time.sleep(60)'],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            self._spawned.append(own_child)

            def body_that_registers_child_at_foreign_root(*args, **kwargs):
                # Simulate our desktop having tracked its own Popen for a root whose session file belongs to a foreign live PID.
                context_client._STARTED[foreign_root] = own_child
                return 0

            with (
                patch.object(trading_runtime, '_FALLBACK_CLOSE_GRACE_SECONDS', 0.2),
                patch.object(trading_runtime, '_run_window', side_effect=body_that_registers_child_at_foreign_root),
            ):
                rc = trading_runtime.run_window(self.root)

            self.assertEqual(rc, 0)
            self.assertIsNotNone(own_child.poll(), 'our own child must be reclaimed')
            self.assertNotIn(foreign_root, context_client._STARTED)
            # Foreign live engine must remain untouched and healthy.
            self.assertIsNone(foreign_process.poll(), 'foreign engine must never be signalled or terminated')
            self.assertEqual(read_session(foreign_root).process_id, foreign_process.pid)
            self.assertEqual(foreign_facade.snapshot().environment, Environment.LOCAL)

    def test_d1_engine_child_and_smoke_paths_are_unaffected_by_v2_window_lock(self):
        # Hold the v2 window single-instance lock for self.root.
        instance = trading_runtime._V2SingleInstance(self.root)
        self.assertTrue(instance.acquire())
        self.addCleanup(instance.close)

        # 1) A real --trading-engine child for the same root still starts and serves normally (never takes window lock).
        with OwnedEngineProcesses() as owned:
            facade = context_client.ensure_engine(self.root)
            self.assertEqual(facade.snapshot().environment, Environment.LOCAL)
            self.assertEqual(len(owned.owned), 1)
            self.assertEqual(read_session(self.root).process_id, owned.owned[0][0].pid)

        # 2) Legacy --tls-smoke and --smoke-test argument parsing/dispatch never take the v2 window lock.
        tls_report = self.root / 'tls-report.json'
        with patch('desktop_app.smoke.tls.write_report', return_value=0) as tls_smoke:
            self.assertEqual(desktop.main(['--tls-smoke', str(tls_report)]), 0)
            tls_smoke.assert_called_once_with(tls_report)

        smoke_report = self.root / 'smoke-report.json'
        with patch.object(desktop, 'run_gui', return_value=0) as legacy_gui:
            self.assertEqual(desktop.main(['--smoke-test', str(smoke_report), '--smoke-isolated']), 0)
            legacy_gui.assert_called_once()

    def test_d1_second_launch_while_first_is_closing_shows_closing_notice_and_exits_zero(self):
        ready_file = self.root / 'closing-ready.txt'
        stop_file = self.root / 'closing-stop.txt'

        # First process exits _run_window, enters finally -> mark_closing() -> waits inside _close_window_engines.
        first_script = '''
import sys, time
from pathlib import Path
import trading_runtime

root = Path(sys.argv[1])
ready = Path(sys.argv[2])
stop = Path(sys.argv[3])

trading_runtime._run_window = lambda *a, **k: 0

def slow_close(previous):
    ready.write_text('closing', encoding='utf-8')
    while not stop.exists():
        time.sleep(0.02)

trading_runtime._close_window_engines = slow_close
raise SystemExit(trading_runtime.run_window(root))
'''
        first = subprocess.Popen(
            [source_python(), '-c', first_script, str(self.root), str(ready_file), str(stop_file)],
            cwd=ROOT,
            env=_child_env(),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        self._spawned.append(first)
        deadline = time.monotonic() + 15
        while not ready_file.exists() and time.monotonic() < deadline and first.poll() is None:
            time.sleep(0.05)
        self.assertTrue(ready_file.exists(), f'first instance did not reach closing phase: rc={first.poll()}')

        info_messages: list[tuple] = []
        with (
            patch.object(trading_runtime, '_run_window', side_effect=AssertionError('must not enter _run_window')),
            patch.object(trading_runtime, 'ensure_engine', side_effect=AssertionError('must not spawn engine')),
            patch('PySide6.QtWidgets.QMessageBox.information', side_effect=lambda *a, **k: info_messages.append(a)),
            patch('PySide6.QtWidgets.QMessageBox.critical', side_effect=AssertionError('must not show error dialog')),
        ):
            rc = trading_runtime.run_window(self.root)
        self.assertEqual(rc, 0)
        self.assertEqual(len(info_messages), 1)
        self.assertEqual(info_messages[0][2], ui_text('desktop.v2.already_closing'))
        self.assertIn('MarkAuto 正在關閉，請稍後再開啟', info_messages[0][2])

        stop_file.write_text('stop', encoding='utf-8')
        self.assertEqual(first.wait(timeout=15), 0)

    def test_m6a_production_run_window_attaches_window_to_active_instance(self):
        from PySide6.QtWidgets import QApplication

        app = QApplication.instance() or QApplication(['test'])
        events: list[tuple[str, object]] = []
        fake_window = Mock()
        fake_window.show.side_effect = lambda: events.append(('show', fake_window))
        fake_window.close = Mock()

        fake_alerts = Mock()
        fake_alerts.panel = SimpleNamespace(select_sector=None, latest_changed=SimpleNamespace(connect=Mock()))
        fake_research = SimpleNamespace(session=SimpleNamespace(window=None, _released=True))

        fake_contexts = Mock()
        fake_contexts.selected_context = 'local'
        fake_contexts.selected_account = 'local-stock'
        fake_contexts.open_context.return_value = Mock()

        fake_facade = Mock()
        fake_facade.snapshot.return_value = Mock()
        fake_facade.alerts = Mock()

        def fake_attach(inst, window):
            events.append(('attach_window', window))

        def fake_exec():
            events.append(('exec', None))
            return 0

        with (
            patch.object(trading_runtime, 'WindowsAppMutex', return_value=Mock(close=Mock())),
            patch.object(trading_runtime, 'RuntimeContextManager', return_value=fake_contexts),
            patch.object(trading_runtime, 'CompositeFacade', return_value=fake_facade),
            patch.object(trading_runtime, '_presentation_options', return_value={}),
            patch.object(trading_runtime._V2SingleInstance, 'attach_window', autospec=True, side_effect=fake_attach) as attach_spy,
            patch('quantlab.autostart.installed_autostart', return_value=None),
            patch('quantlab.autostart.repair_autostart', return_value=''),
            patch('desktop_app.features.trading.TradingWindow', return_value=fake_window),
            patch('desktop_app.features.trading.market_terminal.MarketTerminalWidget', return_value=Mock()),
            patch('desktop_app.features.trading.market_alerts_ui.AlertPanelController', return_value=fake_alerts),
            patch('desktop_app.features.trading.sector_board.SectorBoardWidget', return_value=Mock()),
            patch('desktop_app.components.charts.CandlestickChart', return_value=Mock()),
            patch('desktop_app.shell.theme._apply_trading_page_theme'),
            patch('desktop_app.research_session.ResearchSession', return_value=fake_research.session),
            patch('desktop_app.research_session.UnifiedResearch', return_value=fake_research),
            patch.object(app, 'exec', side_effect=fake_exec),
        ):
            rc = trading_runtime.run_window(self.root)

        self.assertEqual(rc, 0)
        attach_spy.assert_called_once()
        self.assertIs(attach_spy.call_args.args[1], fake_window)
        self.assertEqual(events, [('show', fake_window), ('attach_window', fake_window), ('exec', None)])

    def test_m7_activation_server_only_triggers_on_exact_activate_payload(self):
        from PySide6.QtNetwork import QLocalSocket
        from PySide6.QtWidgets import QApplication, QWidget

        app = QApplication.instance() or QApplication(['test'])
        window = QWidget()
        self.addCleanup(window.close)
        instance = trading_runtime._V2SingleInstance(self.root)
        self.assertTrue(instance.acquire())
        self.addCleanup(instance.close)
        instance.attach_window(window)

        def send_payload(raw: bytes) -> bytes:
            client = QLocalSocket()
            client.connectToServer(instance.server_name)
            deadline = time.monotonic() + 2.0
            while client.state() != QLocalSocket.LocalSocketState.ConnectedState and time.monotonic() < deadline:
                app.processEvents()
                time.sleep(0.005)
            self.assertEqual(client.state(), QLocalSocket.LocalSocketState.ConnectedState)
            if raw:
                client.write(raw)
                client.flush()
            reply = b''
            end = time.monotonic() + 0.6
            while time.monotonic() < end:
                app.processEvents()
                if client.bytesAvailable():
                    reply += bytes(client.readAll())
                if client.state() == QLocalSocket.LocalSocketState.UnconnectedState:
                    break
                time.sleep(0.005)
            client.disconnectFromServer()
            app.processEvents()
            return reply

        with patch.object(instance, '_activate_window') as activate_spy:
            for bad in (b'PING\n', b'ACTIVATED\n', b'ACTIVATE_NOW\n', b'activate\n'):
                with self.subTest(payload=bad):
                    reply = send_payload(bad)
                    self.assertNotEqual(reply.strip(), b'ACTIVATED')
                    self.assertEqual(instance.activations, 0)
                    activate_spy.assert_not_called()

            reply = send_payload(b'ACTIVATE\n')
            self.assertEqual(reply.strip(), b'ACTIVATED')
            self.assertEqual(instance.activations, 1)
            activate_spy.assert_called_once_with()

    def test_m9_startup_failure_text_maps_known_codes_startup_failed_unknown_and_oserror(self):
        from quantlab.trading.application.errors import ERROR_TABLE

        for code in ('startup_workspace_incompatible', 'startup_workspace_busy', 'capability_missing'):
            with self.subTest(code=code):
                expected = ERROR_TABLE[code].explanation + ' ' + ERROR_TABLE[code].action
                self.assertEqual(trading_runtime._startup_failure_text(DomainError(code)), expected)

        fallback = ui_text('desktop.v2.engine_startup_failed')
        for exc in (DomainError('startup_failed'), DomainError('unknown_code_not_in_table'), OSError('disk full')):
            with self.subTest(exc=repr(exc)):
                shown = trading_runtime._startup_failure_text(exc)
                self.assertEqual(shown, fallback)
                self.assertNotIn('重新安裝相容版本', shown)

    def test_m10_activate_window_restores_minimized_with_show_normal_and_shows_otherwise(self):
        instance = trading_runtime._V2SingleInstance(self.root)

        minimized = Mock()
        minimized.isMinimized.return_value = True
        minimized.winId.return_value = 0
        instance._window = minimized
        with patch.object(trading_runtime, '_force_foreground_window'):
            instance._activate_window()
        minimized.showNormal.assert_called_once_with()
        minimized.show.assert_not_called()
        minimized.raise_.assert_called_once_with()
        minimized.activateWindow.assert_called_once_with()

        normal = Mock()
        normal.isMinimized.return_value = False
        normal.winId.return_value = 0
        instance._window = normal
        with patch.object(trading_runtime, '_force_foreground_window'):
            instance._activate_window()
        normal.show.assert_called_once_with()
        normal.showNormal.assert_not_called()
        normal.raise_.assert_called_once_with()
        normal.activateWindow.assert_called_once_with()

    def test_m13_windows_foreground_handoff_calls_allow_and_set_foreground_window_and_noop_on_non_windows(self):
        import ctypes

        # 1) Windows: AllowSetForegroundWindow(pid / ASFW_ANY) and SetForegroundWindow(winId).
        fake_user32 = Mock()
        with (
            patch.object(trading_runtime.sys, 'platform', 'win32'),
            patch.object(ctypes, 'WinDLL', return_value=fake_user32, create=True) as windll,
        ):
            trading_runtime._allow_foreground_handoff(4321)
            windll.assert_called_with('user32', use_last_error=True)
            fake_user32.AllowSetForegroundWindow.assert_called_with(4321)

            fake_user32.AllowSetForegroundWindow.reset_mock()
            trading_runtime._allow_foreground_handoff(None)
            fake_user32.AllowSetForegroundWindow.assert_called_with(trading_runtime._ASFW_ANY)

            # _activate_window calls raise_, activateWindow, and SetForegroundWindow(winId).
            win = Mock()
            win.isMinimized.return_value = False
            win.winId.return_value = 98765
            instance = trading_runtime._V2SingleInstance(self.root)
            instance._window = win
            instance._activate_window()
            win.raise_.assert_called_once_with()
            win.activateWindow.assert_called_once_with()
            fake_user32.SetForegroundWindow.assert_called_once_with(98765)

            # Failure in SetForegroundWindow must be ignored gracefully.
            fake_user32.SetForegroundWindow.side_effect = OSError('foreground denied')
            instance._activate_window()

        # 2) activate_existing calls _allow_foreground_handoff(owner_pid) strictly BEFORE writing b'ACTIVATE\n'.
        order: list[str] = []
        fake_socket = Mock()
        fake_socket.waitForConnected.return_value = True
        fake_socket.write.side_effect = lambda data: order.append(f'write:{data.strip().decode()}')
        fake_socket.bytesToWrite.return_value = 0
        fake_socket.bytesAvailable.return_value = 10
        fake_socket.readAll.return_value = b'ACTIVATED\n'

        instance2 = trading_runtime._V2SingleInstance(self.root)
        instance2.owner_pid = 54321
        with (
            patch('PySide6.QtNetwork.QLocalSocket', return_value=fake_socket),
            patch.object(trading_runtime, '_allow_foreground_handoff', side_effect=lambda pid: order.append(f'allow:{pid}')),
        ):
            self.assertTrue(instance2.activate_existing())
        self.assertEqual(order, ['allow:54321', 'write:ACTIVATE'])

        # 3) Non-Windows: neither helper touches WinDLL.
        with (
            patch.object(trading_runtime.sys, 'platform', 'linux'),
            patch.object(ctypes, 'WinDLL', create=True) as windll_linux,
        ):
            trading_runtime._allow_foreground_handoff(4321)
            win2 = Mock()
            win2.winId.return_value = 98765
            trading_runtime._force_foreground_window(win2)
            windll_linux.assert_not_called()


if __name__ == '__main__':
    unittest.main()
