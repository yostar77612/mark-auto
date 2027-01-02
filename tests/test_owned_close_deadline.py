"""S4-18. Time the desktop through process exit with a slow owned engine."""

from contextlib import ExitStack
import os
from pathlib import Path
import runpy
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

from PySide6.QtWidgets import QApplication, QMessageBox

from quantlab import update_install
from tests import test_review_pr2_s4 as base
from tests.test_trading_graceful_exit import FakeEngine
import trading_runtime as runtime


def _delay_snapshot(root):
    if (root / 'hang').exists():
        time.sleep(30)
    elif (root / 'delay').exists():
        time.sleep(float((root / 'delay').read_text()))


def _serve():
    from quantlab.trading.application import codec
    from quantlab.trading.runtime.protocol import Operation

    root = Path(sys.argv[sys.argv.index('--standin-engine') + 1])
    decode = codec.loads

    def receive(raw):
        request = decode(raw)
        if request.operation is Operation.SNAPSHOT:
            _delay_snapshot(root)
        elif request.operation is Operation.COMMAND and request.command.action is runtime.UiAction.SHUTDOWN_ENGINE:
            (root / 'shutdown').touch()
        return request

    with patch.object(codec, 'loads', receive):
        runpy.run_path(base.__file__, run_name='__main__')


def _desktop(root, transport, delay, update):
    case = base.S4WindowCloseAcceptanceTests()
    case.app = QApplication([])
    case.root = root
    case._children = []
    owned = root / 'owned'
    engine = FakeEngine(['completed'])
    engine.args = ['--trading-environment', 'LOCAL', '--trading-account', 'local-stock']
    state = base._standin_state('LOCAL', 'local-stock', positions=1)
    healthy = delay not in ('never', 'latehang')

    def snapshot():
        _delay_snapshot(owned)
        return state

    def open_context(*args):
        nonlocal engine
        if transport == 'ipc':
            popen = subprocess.Popen

            def launch(cmd, **kwargs):
                return popen([cmd[0], '-B', '-m', __spec__.name, *cmd[2:]], **kwargs)

            with patch.object(subprocess, 'Popen', launch):
                _, engine = case._start_standin('owned', positions=1)
        else:
            owned.mkdir()
        runtime._STARTED[owned] = engine
        return runtime.IpcFacade(owned)

    def drive(window):
        window.auto_preflight = None
        if delay == 'never':
            (owned / 'hang').touch()
        else:
            (owned / 'delay').write_text('3' if delay == 'latehang' else delay)
        close = window.close
        if update:
            download = root / 'download'
            download.mkdir()
            update_install._pending = update_install.InstallRequest(download / 'fake.exe', '0', root, {})
            close = case.app.property('maintenanceRequestClose')

        def confirm(box, _):
            print('CONFIRM', time.monotonic(), flush=True)
            box.button(QMessageBox.StandardButton.Yes).click()

        accepted, _ = case._run_modal_action(close, confirm)
        if delay == 'latehang':
            (owned / 'hang').touch()
        print('ACCEPTED', accepted, time.monotonic(), flush=True)

    with ExitStack() as stack:
        stack.callback(case._cleanup_children)
        stack.enter_context(case._patched_run_window(open_context, drive))
        stack.enter_context(patch.object(runtime._V2SingleInstance, 'attach_window'))
        if transport == 'fake':
            stack.enter_context(patch.object(runtime.IpcFacade, 'snapshot', side_effect=snapshot))
            stack.enter_context(patch.object(runtime.IpcFacade, 'execute', side_effect=engine.execute))
            stack.enter_context(patch.object(runtime, 'read_session', return_value=Mock(process_id=engine.pid)))
        launch = stack.enter_context(patch.object(update_install, 'launch_pending_install'))
        abort = stack.enter_context(patch.object(runtime, '_abort_update'))
        result = runtime.run_window(root / 'window')
        print('RETURN', time.monotonic(), flush=True)
        if update and not healthy:
            abort.assert_called_once_with('update_shutdown_failed')
            launch.assert_not_called()
            case.assertEqual(result, 1)
            case.assertIsNone(engine.poll())
        else:
            case.assertEqual(result, 0)
            abort.assert_not_called()
            if update:
                launch.assert_called_once()
                case.assertTrue(update_install.pending_install())
            case.assertIsNotNone(engine.poll())
            if healthy:
                case.assertEqual(engine.poll(), 0)
                if transport == 'ipc':
                    case.assertTrue((owned / 'shutdown').exists())
                else:
                    case.assertEqual(engine.sent, [(runtime.UiAction.SHUTDOWN_ENGINE, state.version)])
            else:
                case.assertNotEqual(engine.poll(), 0)


class CloseDeadlineTests(unittest.TestCase):
    def check_close(self, transport, delay, update):
        root = Path(tempfile.gettempdir()) / uuid4().hex
        root.mkdir()
        self.addCleanup(shutil.rmtree, root)
        child = subprocess.run(
            [sys.executable, '-B', '-m', __name__, root, transport, delay, str(int(update))],
            env=dict(os.environ, QT_QPA_PLATFORM='offscreen', LOCALAPPDATA=str(root), APPDATA=str(root)),
            capture_output=True, text=True, timeout=45,
        )
        ended = time.monotonic()
        self.assertEqual(child.returncode, 0, child.stderr)
        self.assertIn('ACCEPTED True', child.stdout)
        confirmed = next(float(line.split()[1]) for line in child.stdout.splitlines() if line.startswith('CONFIRM '))
        self.assertLess(ended - confirmed, 10)
        if delay in ('latehang', 'never'):
            accepted = next(float(line.split()[2]) for line in child.stdout.splitlines() if line.startswith('ACCEPTED '))
            returned = next(float(line.split()[1]) for line in child.stdout.splitlines() if line.startswith('RETURN '))
            self.assertGreaterEqual(returned - accepted, runtime._CLOSE_GRACE_SECONDS - 0.05)

    def matrix(self, transport, update):
        for delay in ('2.5', '3', '4', '0', 'latehang', 'never'):
            with self.subTest(delay=delay):
                self.check_close(transport, delay, update)

    def test_normal(self):
        self.matrix('fake', False)

    def test_update(self):
        self.matrix('fake', True)

    def test_normal_ipc(self):
        self.matrix('ipc', False)

    def test_update_ipc(self):
        self.matrix('ipc', True)


if __name__ == '__main__':
    if sys.argv[1] == '--standin-engine':
        _serve()
    else:
        _desktop(Path(sys.argv[1]), sys.argv[2], sys.argv[3], bool(int(sys.argv[4])))
