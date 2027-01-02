import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import uuid
from unittest.mock import Mock, patch

from PySide6.QtWidgets import QApplication, QMessageBox

import trading_runtime as runtime
from tests import test_review_pr2_s4 as base
from tests import test_review_pr2_s4_r3 as r3
from tests.test_trading_graceful_exit import FakeEngine


def confirm_close(box, _):
    print('CLOSE', flush=True)
    box.button(QMessageBox.StandardButton.Yes).click()


def _child(root, mode):
    real_ipc = mode == 'ipc'
    app = QApplication([])
    case = base.S4WindowCloseAcceptanceTests()
    case.app = app
    case.root = root
    case._children = []
    engine_root = root / 'owned'
    hung = False
    reading = threading.Event()
    recovered = threading.Event()
    engine = FakeEngine(['completed'])
    engine.args = ['--trading-environment', 'LOCAL', '--trading-account', 'local-stock']
    state = base._standin_state('LOCAL', 'local-stock', positions=1, open_orders=1)

    def snapshot():
        if hung:
            reading.set()
            if not recovered.wait(10):
                raise TimeoutError
        return state

    def open_context(*args):
        if real_ipc:
            popen = subprocess.Popen

            def launch(cmd, **kwargs):
                return popen([cmd[0], '-B', *cmd[1:]], **kwargs)

            with patch.object(subprocess, 'Popen', launch):
                _, process = case._start_standin('owned', positions=1, open_orders=1)
        else:
            process = engine
        runtime._STARTED[engine_root] = process
        return runtime.IpcFacade(engine_root)

    def drive(window):
        nonlocal hung
        window.auto_preflight = None
        window.research_close_guard = lambda: True
        if real_ipc:
            (engine_root / 'hang.flag').touch()
        hung = True
        window.refresh()
        if real_ipc:
            r3._wait_loop(0.15)
        elif not reading.wait(2):
            app.exit(2)
            return
        closed, dialog = case._run_modal_action(window.close, confirm_close)
        if not closed or dialog['icon'] != QMessageBox.Icon.Warning:
            app.exit(3)
        else:
            print('ACCEPTED', flush=True)
            if mode == 'late':
                threading.Timer(0.5, recovered.set).start()

    with case._patched_run_window(open_context, drive):
        if real_ipc:
            try:
                result = runtime.run_window(root / 'window')
                case.assertIsNotNone(case._children[0][1].poll())
                return result
            finally:
                case._cleanup_children()
        with (
            patch.object(runtime.IpcFacade, 'snapshot', side_effect=snapshot),
            patch.object(runtime.IpcFacade, 'execute', side_effect=engine.execute),
            patch.object(runtime, 'read_session', return_value=Mock(process_id=FakeEngine.pid)),
            patch.object(runtime._V2SingleInstance, 'attach_window'),
        ):
            result = runtime.run_window(root / 'window')
            if mode == 'late':
                case.assertEqual(engine.sent, [(runtime.UiAction.SHUTDOWN_ENGINE, state.version)])
                case.assertFalse(engine.terminated)
            else:
                case.assertTrue(engine.terminated)
            return result


def timed_exit(case, root, args, timeout):
    """Measure from the flushed close marker through process exit on the parent's clock."""
    lines = []
    started = []
    with subprocess.Popen(
        [sys.executable, '-B', '-m', *args],
        cwd=base.ROOT,
        env=dict(os.environ, PYTHONPATH=str(base.ROOT / 'tests'), QT_QPA_PLATFORM='offscreen', LOCALAPPDATA=str(root), APPDATA=str(root)),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        errors='replace',
    ) as child:

        def read_output():
            for line in child.stdout:
                if line.strip() == 'CLOSE':
                    started.append(time.monotonic())
                lines.append(line)

        reader = threading.Thread(target=read_output)
        reader.start()
        try:
            child.wait(timeout=timeout)
            ended = time.monotonic()
        finally:
            if child.poll() is None:
                child.kill()
            reader.join()
    output = ''.join(lines)
    case.assertEqual(child.returncode, 0, output)
    case.assertEqual(len(started), 1, output)
    case.assertLess(ended - started[0], 10)
    return output


class OwnedCloseTests(unittest.TestCase):
    def _check_exit(self, mode):
        root = Path(tempfile.gettempdir()) / uuid.uuid4().hex
        root.mkdir()
        try:
            output = timed_exit(self, root, [__name__, mode, root], timeout=35)
            self.assertIn('ACCEPTED', output)
        finally:
            shutil.rmtree(root)

    def test_owned_hung_client(self):
        self._check_exit('fake')

    def test_owned_hung_ipc(self):
        self._check_exit('ipc')

    def test_late_reply_with_position_and_open_order_stops_gracefully(self):
        self._check_exit('late')


if __name__ == '__main__':
    raise SystemExit(_child(Path(sys.argv[2]), sys.argv[1]))
