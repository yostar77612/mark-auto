"""PR 2 review round 1 findings for S4: dead owned engines, CLOSED before facts, mixed ownership, changed set.

The window is real. A fake transport serves synthetic snapshots and signals retained stand-in children to exit.
"""

import os
import subprocess
import sys
import threading
import time
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from PySide6.QtCore import QCoreApplication, QEvent, QEventLoop, Qt, QTimer
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QMessageBox

from desktop_app.features.trading import TradingWindow
from desktop_app.features.trading.shell_parts import CloseEngineState
from desktop_app.strings.catalog import ui_text
from quantlab.trading.application.contracts import UiAction, UiReceipt
from quantlab.trading.domain.models import Environment
from quantlab.trading.runtime.ipc import IpcFacade
from quantlab.trading.runtime.protocol import Operation
from tests import test_review_pr2_s4 as base
from tools.owned_trading_engine import source_environment, source_python
import trading_runtime


class CloseReviewRound1Tests(unittest.TestCase):
    setUpClass = base.S4WindowCloseAcceptanceTests.__dict__['setUpClass']
    _cleanup_children = base.S4WindowCloseAcceptanceTests._cleanup_children
    _patched_run_window = base.S4WindowCloseAcceptanceTests._patched_run_window
    _run_modal_action = base.S4WindowCloseAcceptanceTests._run_modal_action

    def setUp(self) -> None:
        base.S4WindowCloseAcceptanceTests.setUp(self)
        self._states = {}
        self._processes = {}
        self._hung_roots: set[Path] = set()
        self._hang_release = threading.Event()
        self.addCleanup(self._hang_release.set)
        self.enterContext(patch.object(IpcFacade, 'request', autospec=True, side_effect=self._request))
        self.enterContext(patch.object(trading_runtime, 'read_session', side_effect=self._session))

    def _session(self, root):
        return SimpleNamespace(process_id=self._processes[root].pid)

    def _request(self, facade, operation, command=None, **_kwargs):
        root = facade.root
        state = self._states[root]
        if self._processes[root].poll() is not None:
            raise EOFError
        if root in self._hung_roots and operation is Operation.SNAPSHOT:
            self._hang_release.wait(10.0)
            raise TimeoutError('hung stand-in released')
        if operation is Operation.SNAPSHOT:
            return SimpleNamespace(state=state)
        self.assertIs(operation, Operation.COMMAND)
        self.assertIs(command.action, UiAction.SHUTDOWN_ENGINE)
        state = replace(state, engine_state='CLOSED', version=state.version + 1)
        self._states[root] = state
        (root / 'stop.flag').touch()
        return SimpleNamespace(state=state, receipt=UiReceipt(True, 'completed', ''))

    def _start_standin(self, name, environment='LOCAL', account_ref='local-stock', **facts):
        root = self.root / name
        root.mkdir()
        env = source_environment()
        if os.environ.get('PYTHONPATH'):
            env['PYTHONPATH'] = os.environ['PYTHONPATH'] + os.pathsep + env['PYTHONPATH']
        proc = subprocess.Popen(
            [
                source_python(),
                str(Path(__file__).resolve()),
                '--standin-engine',
                str(root),
                '--trading-environment',
                environment,
                '--trading-account',
                account_ref,
            ],
            cwd=base.ROOT,
            env=env,
            stdin=subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0,
        )
        self._children.append((root, proc))
        self._processes[root] = proc
        self._states[root] = base._standin_state(environment, account_ref, **facts)
        return root, proc

    def _kill(self, proc: subprocess.Popen) -> None:
        proc.kill()
        proc.wait(timeout=10)
        self.assertIsNotNone(proc.poll())

    # Finding 1: an owned engine whose process already exited.
    def test_s4_5_dead_owned_engine_alone_is_unknown_and_never_described_as_continuing(self) -> None:
        owned: list[tuple[Path, subprocess.Popen]] = []
        steps: dict[str, object] = {}

        def open_ctx(_context_id, _account_ref):
            engine_root, proc = self._start_standin('r1-dead-only', 'LOCAL', 'local-stock', positions=1)
            trading_runtime._STARTED[engine_root] = proc
            owned.append((engine_root, proc))
            return IpcFacade(engine_root, environment=Environment.LOCAL, account_ref='local-stock')

        def drive(window):
            try:
                self._kill(owned[0][1])
                steps['screen_state'] = window.state.engine_state
                closed, obs = self._run_modal_action(window.close, lambda box, _obs: box.button(QMessageBox.StandardButton.Yes).click())
                steps['closed'], steps['obs'] = closed, obs
            except BaseException as exc:
                steps['error'] = exc
                self.app.exit(1)

        with self._patched_run_window(open_ctx, drive):
            trading_runtime.run_window(self.root / 'win-r1-dead-only')
        if 'error' in steps:
            raise steps['error']
        self.assertEqual(steps['screen_state'], 'RUNNING')
        self.assertTrue(steps['closed'])
        obs = steps['obs']
        self.assertEqual(obs['icon'], QMessageBox.Icon.Warning)
        self.assertTrue(obs['default_is_cancel'])
        text = obs['text']
        self.assertIn('未知', text)
        self.assertIn('已經結束', text)
        self.assertNotIn('繼續運作', text)
        self.assertNotIn('其他程序', text)
        self.assertNotIn('部位 0', text)
        self.assertIn('不會自動平倉，券商端沒有停損單', text)

    def test_s4_5_dead_owned_engine_next_to_a_live_owned_engine_is_listed_as_unknown(self) -> None:
        owned: list[tuple[Path, subprocess.Popen]] = []
        steps: dict[str, object] = {}

        def open_ctx(_context_id, _account_ref):
            local_root, local_proc = self._start_standin('r1-live-local', 'LOCAL', 'local-stock')
            broker_root, broker_proc = self._start_standin('r1-dead-broker', 'BROKER_SIMULATION', 'sim-stock', positions=2)
            trading_runtime._STARTED[local_root] = local_proc
            trading_runtime._STARTED[broker_root] = broker_proc
            owned.extend(((local_root, local_proc), (broker_root, broker_proc)))
            return IpcFacade(local_root, environment=Environment.LOCAL, account_ref='local-stock')

        def drive(window):
            try:
                self._kill(owned[1][1])
                closed, obs = self._run_modal_action(window.close, lambda box, _obs: box.button(QMessageBox.StandardButton.Yes).click())
                steps['closed'], steps['obs'] = closed, obs
            except BaseException as exc:
                steps['error'] = exc
                self.app.exit(1)

        with self._patched_run_window(open_ctx, drive):
            trading_runtime.run_window(self.root / 'win-r1-dead-next-to-live')
        if 'error' in steps:
            raise steps['error']
        self.assertTrue(steps['closed'])
        obs = steps['obs']
        self.assertEqual(obs['icon'], QMessageBox.Icon.Warning)
        text = obs['text']
        self.assertIn('券商模擬：部位 未知、未完成委託 未知', text)
        self.assertIn('本機模擬：部位 0 筆、未完成委託 0 筆', text)
        self.assertIn('已經結束', text)
        self.assertIn('合計：部位 未知', text)
        self.assertEqual(owned[0][1].poll(), 0)

    # Finding 2: CLOSED must not hide unverified books.
    def test_s4_5_closed_unverified_broker_simulation_is_unknown_with_warning_style(self) -> None:
        steps: dict[str, object] = {}
        engine_root, _proc = self._start_standin(
            'r2-closed-unverified', 'BROKER_SIMULATION', 'sim-stock', verified=False, reconciled=False, engine_state='CLOSED'
        )

        def open_ctx(_context_id, _account_ref):
            return IpcFacade(engine_root, environment=Environment.BROKER_SIMULATION, account_ref='sim-stock')

        def drive(window):
            try:
                steps['screen'] = (window.state.engine_state, window.state.financial_facts_verified, len(window.state.positions))
                closed, obs = self._run_modal_action(window.close, lambda box, _obs: QTest.keyClick(box, Qt.Key.Key_Return))
                steps['closed'], steps['obs'] = closed, obs
                window.setProperty('allow_close_for_tests', True)
                window.close()
            except BaseException as exc:
                steps['error'] = exc
                self.app.exit(1)

        with self._patched_run_window(open_ctx, drive):
            trading_runtime.run_window(self.root / 'win-r2-closed-unverified', environment=Environment.BROKER_SIMULATION, account_ref='sim-stock')
        if 'error' in steps:
            raise steps['error']
        self.assertEqual(steps['screen'], ('CLOSED', False, 0))
        obs = steps['obs']
        self.assertFalse(steps['closed'])
        self.assertEqual(obs['icon'], QMessageBox.Icon.Warning)
        self.assertTrue(obs['default_is_cancel'])
        text = obs['text']
        self.assertIn('未知', text)
        self.assertNotIn('0 筆', text)
        self.assertIn('券商端沒有停損單', text)

        current = base._standin_state('BROKER_SIMULATION', 'sim-stock', engine_state='CLOSED', positions=2)
        from desktop_app.features.trading.shell_parts import build_close_prompt

        text, warning = build_close_prompt((), current, reachable=True)
        self.assertFalse(warning)
        self.assertIn('持倉 2 筆', text)

    # Finding 3: the displayed engine is reused while this window owns another one.
    def test_s4_3_reused_displayed_engine_is_mentioned_next_to_an_owned_stopping_one(self) -> None:
        owned: list[tuple[Path, subprocess.Popen]] = []
        steps: dict[str, object] = {}
        external_root, external_proc = self._start_standin('r3-external-broker', 'BROKER_SIMULATION', 'sim-stock', positions=2, open_orders=1)

        def open_ctx(_context_id, _account_ref):
            local_root, local_proc = self._start_standin('r3-owned-local', 'LOCAL', 'local-stock', positions=1)
            trading_runtime._STARTED[local_root] = local_proc
            owned.append((local_root, local_proc))
            return IpcFacade(external_root, environment=Environment.BROKER_SIMULATION, account_ref='sim-stock')

        def drive(window):
            try:
                steps['shown'] = window.state.environment
                closed, obs = self._run_modal_action(window.close, lambda box, _obs: box.button(QMessageBox.StandardButton.Yes).click())
                steps['closed'], steps['obs'] = closed, obs
            except BaseException as exc:
                steps['error'] = exc
                self.app.exit(1)

        with self._patched_run_window(open_ctx, drive):
            rc = trading_runtime.run_window(self.root / 'win-r3-mixed', environment=Environment.BROKER_SIMULATION, account_ref='sim-stock')
        if 'error' in steps:
            raise steps['error']
        self.assertEqual(rc, 0)
        self.assertTrue(steps['closed'])
        self.assertEqual(steps['shown'], Environment.BROKER_SIMULATION)
        obs = steps['obs']
        self.assertEqual(obs['icon'], QMessageBox.Icon.Warning)
        self.assertTrue(obs['default_is_cancel'])
        text = obs['text']
        for required in ('停損', '強制出場', '自動交易', '不會自動平倉，券商端沒有停損單', '本機模擬：部位 1 筆'):
            self.assertIn(required, text)
        self.assertIn('會繼續運作', text)
        self.assertIn('券商模擬：部位 2 筆、未完成委託 1 筆', text)
        self.assertEqual(owned[0][1].poll(), 0)
        self.assertIsNone(external_proc.poll(), 'the reused engine must keep running after the window closes')
        self.assertEqual(IpcFacade(external_root, environment=Environment.BROKER_SIMULATION, account_ref='sim-stock').snapshot().engine_state, 'RUNNING')

    def test_s4_3_reused_engine_with_same_environment_and_account_is_listed_separately(self) -> None:
        external_root, external_proc = self._start_standin('r3-external-local', positions=3)
        steps = {}

        def open_ctx(_context_id, _account_ref):
            root, proc = self._start_standin('r3-owned-local-empty')
            trading_runtime._STARTED[root] = proc
            return IpcFacade(external_root)

        def drive(window):
            try:
                steps['closed'], steps['obs'] = self._run_modal_action(window.close, lambda box, _obs: box.button(QMessageBox.StandardButton.Yes).click())
            except BaseException as exc:
                steps['error'] = exc
                self.app.exit(1)

        with self._patched_run_window(open_ctx, drive):
            rc = trading_runtime.run_window(self.root / 'win-r3-same-scope')
        if 'error' in steps:
            raise steps['error']
        self.assertEqual(rc, 0)
        self.assertTrue(steps['closed'])
        self.assertIsNone(external_proc.poll())
        obs = steps['obs']
        self.assertEqual(obs['icon'], QMessageBox.Icon.Question)
        self.assertIn('本機模擬：部位 0 筆、未完成委託 0 筆', obs['text'])
        self.assertIn('本機模擬：部位 3 筆、未完成委託 0 筆', obs['text'])
        self.assertIn('會繼續運作', obs['text'])

    def test_s4_3_prompt_reports_displayed_engine_when_entries_only_cover_other_engines(self) -> None:
        from desktop_app.features.trading.shell_parts import CloseEngineState, build_close_prompt

        entries = (CloseEngineState(Environment.LOCAL, True, 'RUNNING', 0, 0),)
        current = base._standin_state('BROKER_SIMULATION', 'sim-stock', positions=3, open_orders=1)
        text, warning = build_close_prompt(entries, current, reachable=True)
        self.assertFalse(warning)
        self.assertIn('本機模擬：部位 0 筆、未完成委託 0 筆', text)
        self.assertIn('券商模擬：部位 3 筆、未完成委託 1 筆', text)
        self.assertIn('會繼續運作', text)

    # Finding 4: the set of stopping engines can change while the dialog is open.
    def test_s4_1_engine_started_while_dialog_is_open_is_described_before_shutdown(self) -> None:
        owned: list[tuple[Path, subprocess.Popen]] = []
        steps: dict[str, object] = {}
        errors: list[BaseException] = []

        def open_ctx(_context_id, _account_ref):
            local_root, local_proc = self._start_standin('r4-local', 'LOCAL', 'local-stock')
            trading_runtime._STARTED[local_root] = local_proc
            owned.append((local_root, local_proc))
            return IpcFacade(local_root, environment=Environment.LOCAL, account_ref='local-stock')

        def second_dialog() -> None:
            box = self.app.activeModalWidget()
            try:
                self.assertIsInstance(box, QMessageBox)
                steps['second_icon'] = box.icon()
                steps['second_text'] = box.text()
                steps['late_alive_while_asked'] = owned[1][1].poll() is None
                box.button(QMessageBox.StandardButton.Cancel).click()
            except BaseException as exc:
                errors.append(exc)
                if isinstance(box, QMessageBox):
                    box.reject()

        def drive(window):
            timer = QTimer(window)
            timer.setSingleShot(True)
            timer.timeout.connect(second_dialog)

            def first_dialog_action(box, _obs) -> None:
                root, proc = self._start_standin('r4-late-broker', 'BROKER_SIMULATION', 'sim-stock', positions=1)
                trading_runtime._STARTED[root] = proc
                owned.append((root, proc))
                timer.start(50)
                box.button(QMessageBox.StandardButton.Yes).click()

            try:
                closed, obs = self._run_modal_action(window.close, first_dialog_action)
                steps['closed_first'], steps['first_text'] = closed, obs['text']
                timer.stop()
                if closed:
                    return
                steps['visible'] = window.isVisible()
                steps['alive_after_cancel'] = [proc.poll() is None for _, proc in owned]
                if errors:
                    raise errors[0]
                # The set is stable now, so one confirmation closes and stops both engines.
                closed, obs = self._run_modal_action(window.close, lambda box, _obs: box.button(QMessageBox.StandardButton.Yes).click())
                steps['closed_second'], steps['third_text'] = closed, obs['text']
            except BaseException as exc:
                steps['error'] = exc
                self.app.exit(1)

        with self._patched_run_window(open_ctx, drive):
            trading_runtime.run_window(self.root / 'win-r4-changed-set')
        if 'error' in steps:
            raise steps['error']
        self.assertNotIn('券商模擬', steps['first_text'])
        self.assertFalse(steps['closed_first'], 'a changed set must be shown again, not closed silently')
        self.assertTrue(steps['visible'])
        self.assertEqual(steps['alive_after_cancel'], [True, True])
        self.assertTrue(steps['late_alive_while_asked'])
        self.assertEqual(steps['second_icon'], QMessageBox.Icon.Warning)
        self.assertIn('券商模擬：部位 1 筆', steps['second_text'])
        self.assertIn('本機模擬', steps['second_text'])
        self.assertTrue(steps['closed_second'])
        self.assertIn('券商模擬：部位 1 筆', steps['third_text'])
        self.assertEqual([proc.poll() for _, proc in owned], [0, 0])

    def test_s4_1_description_that_keeps_changing_cancels_the_close(self) -> None:
        owned: list[tuple[Path, subprocess.Popen]] = []
        steps: dict[str, object] = {'texts': []}
        errors: list[BaseException] = []

        def open_ctx(_context_id, _account_ref):
            local_root, local_proc = self._start_standin('r4b-local', 'LOCAL', 'local-stock')
            trading_runtime._STARTED[local_root] = local_proc
            owned.append((local_root, local_proc))
            return IpcFacade(local_root, environment=Environment.LOCAL, account_ref='local-stock')

        def drive(window):
            timer = QTimer(window)
            timer.setSingleShot(True)

            def answer() -> None:
                box = self.app.activeModalWidget()
                try:
                    self.assertIsInstance(box, QMessageBox)
                    steps['texts'].append(box.text())
                    number = len(steps['texts'])
                    root, proc = self._start_standin(f'r4b-late-{number}', 'BROKER_SIMULATION', f'sim-{number}', positions=1)
                    trading_runtime._STARTED[root] = proc
                    owned.append((root, proc))
                    if number < 3:
                        timer.start(50)
                    box.button(QMessageBox.StandardButton.Yes).click()
                except BaseException as exc:
                    errors.append(exc)
                    if isinstance(box, QMessageBox):
                        box.reject()

            timer.timeout.connect(answer)
            try:
                timer.start(0)
                steps['closed'] = window.close()
                timer.stop()
                self.app.processEvents()
                steps['visible'] = window.isVisible()
                steps['alive'] = [proc.poll() is None for _, proc in owned]
                steps['feedback'] = window.notice.text()
                window.setProperty('allow_close_for_tests', True)
                window.close()
            except BaseException as exc:
                steps['error'] = exc
                self.app.exit(1)

        with self._patched_run_window(open_ctx, drive):
            trading_runtime.run_window(self.root / 'win-r4-keeps-changing')
        if 'error' in steps:
            raise steps['error']
        if errors:
            raise errors[0]
        from desktop_app.strings.catalog import ui_text

        self.assertEqual(len(steps['texts']), 3, 'the description is shown three times, then the close is cancelled')
        self.assertFalse(steps['closed'])
        self.assertTrue(steps['visible'])
        self.assertTrue(all(steps['alive']), 'nothing may be stopped after a cancelled close')
        self.assertIn(ui_text('v2.close_changed'), steps['feedback'])

    # Review round 2 item 3: multiple hung owned engines share one inspection deadline.
    def test_s4_5_multiple_hung_owned_engines_share_one_inspection_deadline(self) -> None:
        local_root, local_proc = self._start_standin('r2-par-local', 'LOCAL', 'local-stock')
        broker_root, broker_proc = self._start_standin('r2-par-broker', 'BROKER_SIMULATION', 'sim-stock', positions=1, open_orders=2)
        live_root, live_proc = self._start_standin('r2-par-live', 'LIVE', 'live-stock')
        extra_root, extra_proc = self._start_standin('r2-par-extra', 'BROKER_SIMULATION', 'sim-futures')
        self._hung_roots.update((local_root, live_root, extra_root))
        for root, proc in ((local_root, local_proc), (broker_root, broker_proc), (live_root, live_proc), (extra_root, extra_proc)):
            trading_runtime._STARTED[root] = proc

        current = self._states[local_root]
        started = time.monotonic()
        entries = trading_runtime._inspect_close_engines({}, current, True)
        elapsed = time.monotonic() - started
        self._hang_release.set()

        self.assertLess(elapsed, 3.5, f'3 hung engines took {elapsed:.2f}s; inspection must share one deadline')
        self.assertEqual(len(entries), 4)
        healthy = [entry for entry in entries if entry.reachable]
        hung = [entry for entry in entries if not entry.reachable]
        self.assertEqual(len(healthy), 1)
        self.assertEqual(healthy[0].environment, Environment.BROKER_SIMULATION)
        self.assertTrue(healthy[0].will_stop)
        self.assertTrue(healthy[0].verified)
        self.assertEqual((healthy[0].positions, healthy[0].open_orders), (1, 2))
        self.assertEqual(len(hung), 3)
        for entry in hung:
            self.assertTrue(entry.will_stop)
            self.assertFalse(entry.verified)
            self.assertIsNone(entry.positions)
            self.assertIsNone(entry.open_orders)


class CloseBusyPollReviewTests(unittest.TestCase):
    """Review round 2 item 1: post-confirmation close must not block on pure status reads."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.app = QApplication.instance() or QApplication([])

    def _pump_until(self, predicate, timeout: float = 3.0) -> None:
        deadline = time.monotonic() + timeout
        while not predicate() and time.monotonic() < deadline:
            loop = QEventLoop()
            QTimer.singleShot(20, loop.quit)
            loop.exec()
        self.assertTrue(predicate())

    def _drain_window(self, window: TradingWindow, *events: threading.Event) -> None:
        from shiboken6 import isValid

        for event in events:
            event.set()
        if not isValid(window):
            return
        window.poll.stop()
        deadline = time.monotonic() + 5.0
        while (window._operation is not None or window._priority_operation is not None) and time.monotonic() < deadline:
            self.app.processEvents()
            QTest.qWait(10)
        if window.isVisible():
            window.research_close_guard = None
            window.setProperty('allow_close_for_tests', True)
            window.close()
        window.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        self.app.processEvents()

    def _make_window(self, snapshot_fn, execute_fn=None, *, close_inspector=None):
        state = base._standin_state('LOCAL', 'local-stock', positions=1)

        class ControlledFacade:
            def snapshot(self):
                return snapshot_fn(state)

            def execute(self, command):
                if execute_fn is not None:
                    return execute_fn(command)
                return UiReceipt(True, 'completed', '')

        window = TradingWindow(ControlledFacade(), state, close_inspector=close_inspector)
        window.show()
        self.app.processEvents()
        return window, state

    def test_s4_1_poll_in_flight_at_confirmation_allows_close_window_branch(self) -> None:
        entered, release = threading.Event(), threading.Event()
        observed: dict[str, object] = {}

        def slow_snapshot(state):
            entered.set()
            release.wait(10.0)
            return state

        window, _state = self._make_window(slow_snapshot)
        self.addCleanup(self._drain_window, window, release)

        timer = QTimer(window)
        timer.setInterval(25)

        def confirm_once_poll_is_in_flight() -> None:
            box = self.app.activeModalWidget()
            if not isinstance(box, QMessageBox) or not entered.is_set():
                return
            timer.stop()
            observed['in_flight'] = window._operation is not None
            observed['is_status_read'] = window._operation is not None and window._operation.command is None
            box.button(QMessageBox.StandardButton.Yes).click()

        timer.timeout.connect(confirm_once_poll_is_in_flight)
        timer.start()
        window.refresh()
        closed = window.close()
        timer.stop()

        self.assertTrue(observed.get('in_flight'), '1 s poll should be in flight when user confirms')
        self.assertTrue(observed.get('is_status_read'))
        self.assertTrue(closed, f'confirmed close refused during read-only poll: {window.notice.text()!r}')
        self.assertFalse(window.isVisible())
        self.assertFalse(window.poll.isActive())
        self.assertNotIn(ui_text('v2.busy'), window.notice.text())

    def test_s4_1_poll_in_flight_keeps_ownership_recheck_and_blocks_commands(self) -> None:
        with self.subTest(case='ownership_recheck_with_poll'):
            entered, release = threading.Event(), threading.Event()
            entries = [CloseEngineState(Environment.LOCAL, True, 'RUNNING', 0, 0, displayed=True, identity=('local', 'p1'))]

            def slow_snapshot(state):
                entered.set()
                release.wait(10.0)
                return state

            window, _state = self._make_window(slow_snapshot, close_inspector=lambda _s, _r: tuple(entries))
            self.addCleanup(self._drain_window, window, release)
            prompts: list[str] = []

            def confirm(text: str) -> bool:
                prompts.append(text)
                if len(prompts) == 1:
                    self._pump_until(entered.is_set)
                    self.assertIsNotNone(window._operation)
                    self.assertIsNone(window._operation.command)
                    entries.append(CloseEngineState(Environment.BROKER_SIMULATION, True, 'RUNNING', 1, 0, identity=('broker', 'p2')))
                else:
                    self.assertIsNotNone(window._operation)
                    self.assertIsNone(window._operation.command)
                return True

            window._confirm = confirm
            window.refresh()
            self.assertTrue(window.close())
            self.assertEqual(len(prompts), 2, 'ownership change during in-flight poll must still re-prompt')
            self.assertNotIn('券商模擬', prompts[0])
            self.assertIn('券商模擬：部位 1 筆', prompts[1])
            self.assertFalse(window.isVisible())
            self._drain_window(window, release)

        with self.subTest(case='command_in_flight_blocks'):
            entered, release = threading.Event(), threading.Event()

            def execute(_command):
                entered.set()
                release.wait(10.0)
                return UiReceipt(True, 'completed', '')

            window, _state = self._make_window(lambda state: state, execute)
            window.poll.stop()
            self.addCleanup(self._drain_window, window, release)

            def confirm(_text: str) -> bool:
                window.command(UiAction.RESEARCH, 'strategy-1:1')
                self._pump_until(entered.is_set)
                self.assertIsNotNone(window._operation)
                self.assertIsNotNone(window._operation.command)
                return True

            window._confirm = confirm
            self.assertFalse(window.close())
            self.assertTrue(window.isVisible())
            self.assertIn(ui_text('v2.busy'), window.notice.text())
            self._drain_window(window, release)

        with self.subTest(case='priority_command_in_flight_blocks'):
            poll_entered, poll_release = threading.Event(), threading.Event()
            stop_entered, stop_release = threading.Event(), threading.Event()

            def snapshot(state):
                if not poll_entered.is_set():
                    poll_entered.set()
                    poll_release.wait(10.0)
                return state

            def execute(command):
                if command.action is UiAction.STOP_NEW:
                    stop_entered.set()
                    stop_release.wait(10.0)
                return UiReceipt(True, 'completed', '')

            window, _state = self._make_window(snapshot, execute)
            window.poll.stop()
            self.addCleanup(self._drain_window, window, poll_release, stop_release)

            def confirm(_text: str) -> bool:
                window.refresh()
                self._pump_until(poll_entered.is_set)
                window.command(UiAction.STOP_NEW)
                self._pump_until(stop_entered.is_set)
                poll_release.set()
                self._pump_until(lambda: window._operation is None)
                self.assertIsNotNone(window._priority_operation)
                return True

            window._confirm = confirm
            self.assertFalse(window.close())
            self.assertTrue(window.isVisible())
            self.assertIn(ui_text('v2.busy'), window.notice.text())
            self._drain_window(window, poll_release, stop_release)

    def test_s4_1_poll_in_flight_at_confirmation_allows_close_research_branch(self) -> None:
        with self.subTest(case='poll_in_flight_allows_close'):
            entered, release = threading.Event(), threading.Event()

            def slow_snapshot(state):
                entered.set()
                release.wait(10.0)
                return state

            window, _state = self._make_window(slow_snapshot)
            self.addCleanup(self._drain_window, window, release)
            window._confirm = lambda _text: True
            guard_saw_poll: list[bool] = []

            def guard() -> bool:
                self._pump_until(entered.is_set)
                guard_saw_poll.append(window._operation is not None and window._operation.command is None)
                return True

            window.research_close_guard = guard
            window.refresh()
            closed = window.close()
            self.assertEqual(guard_saw_poll, [True])
            self.assertTrue(closed, f'research close branch refused during read-only poll: {window.notice.text()!r}')
            self.assertFalse(window.isVisible())
            self.assertNotIn(ui_text('v2.busy'), window.notice.text())
            self._drain_window(window, release)

        with self.subTest(case='command_in_flight_blocks_research_branch'):
            entered, release = threading.Event(), threading.Event()

            def execute(_command):
                entered.set()
                release.wait(10.0)
                return UiReceipt(True, 'completed', '')

            window, _state = self._make_window(lambda state: state, execute)
            window.poll.stop()
            self.addCleanup(self._drain_window, window, release)
            window._confirm = lambda _text: True

            def guard() -> bool:
                window.command(UiAction.RESEARCH, 'strategy-1:1')
                self._pump_until(entered.is_set)
                return True

            window.research_close_guard = guard
            self.assertFalse(window.close())
            self.assertTrue(window.isVisible())
            self.assertIn(ui_text('v2.busy'), window.notice.text())
            self._drain_window(window, release)

        with self.subTest(case='priority_command_blocks_research_branch'):
            poll_entered, poll_release = threading.Event(), threading.Event()
            stop_entered, stop_release = threading.Event(), threading.Event()

            def snapshot(state):
                if not poll_entered.is_set():
                    poll_entered.set()
                    poll_release.wait(10.0)
                return state

            def execute(command):
                if command.action is UiAction.STOP_NEW:
                    stop_entered.set()
                    stop_release.wait(10.0)
                return UiReceipt(True, 'completed', '')

            window, _state = self._make_window(snapshot, execute)
            window.poll.stop()
            self.addCleanup(self._drain_window, window, poll_release, stop_release)
            window._confirm = lambda _text: True

            def guard() -> bool:
                window.refresh()
                self._pump_until(poll_entered.is_set)
                window.command(UiAction.STOP_NEW)
                self._pump_until(stop_entered.is_set)
                poll_release.set()
                self._pump_until(lambda: window._operation is None)
                self.assertIsNotNone(window._priority_operation)
                return True

            window.research_close_guard = guard
            self.assertFalse(window.close())
            self.assertTrue(window.isVisible())
            self.assertIn(ui_text('v2.busy'), window.notice.text())
            self._drain_window(window, poll_release, stop_release)

        with self.subTest(case='ownership_change_in_research_branch_with_poll_cancels_close'):
            entered, release = threading.Event(), threading.Event()
            entries = [CloseEngineState(Environment.LOCAL, True, 'RUNNING', 0, 0, displayed=True, identity=('local', 'p1'))]

            def slow_snapshot(state):
                entered.set()
                release.wait(10.0)
                return state

            window, _state = self._make_window(slow_snapshot, close_inspector=lambda _s, _r: tuple(entries))
            self.addCleanup(self._drain_window, window, release)
            window._confirm = lambda _text: True

            def guard() -> bool:
                self._pump_until(entered.is_set)
                entries.append(CloseEngineState(Environment.BROKER_SIMULATION, True, 'RUNNING', 1, 0, identity=('broker', 'p2')))
                return True

            window.research_close_guard = guard
            window.refresh()
            self.assertFalse(window.close())
            self.assertTrue(window.isVisible())
            self.assertIn(ui_text('v2.close_changed'), window.notice.text())
            self._drain_window(window, release)


class UpdateHintReviewTests(unittest.TestCase):
    def test_l5_1_legacy_settings_hint_describes_confirmed_install_and_sha256(self) -> None:
        from desktop_app.strings.catalog import ui_text

        hint = ui_text('ui.settings_page.manual_update_hint')
        for phrase in ('檢查更新', '下載並安裝', '確認', 'SHA256', '完整', '發行者身分'):
            self.assertIn(phrase, hint)


if __name__ == '__main__' and sys.argv[1:2] == ['--standin-engine']:
    stop_flag = Path(sys.argv[2]) / 'stop.flag'
    while not stop_flag.exists():
        time.sleep(0.02)
