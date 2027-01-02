"""PR 2 S4 rewrite acceptance tests covering S4-9 through S4-15."""

import argparse
from dataclasses import replace
from datetime import datetime, timezone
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

from PySide6.QtCore import QCoreApplication, QEvent, QEventLoop, QLockFile, QTimer
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QMessageBox

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from desktop_app.features.trading import TradingWindow  # noqa: E402
from desktop_app.features.trading.shell_parts import CloseEngineState  # noqa: E402
from desktop_app.research_session import ResearchSession, UnifiedResearch  # noqa: E402
from desktop_app.strings.catalog import ui_text  # noqa: E402
from quantlab.research_core.adapters.workspace_store import WorkspaceLocator  # noqa: E402
from quantlab.trading.application.contracts import UiAction, UiReceipt  # noqa: E402
from quantlab.trading.application.sinopac_contracts import SinopacConnectionSettings, SinopacConnectionView  # noqa: E402
from quantlab.trading.domain.models import Environment  # noqa: E402
from tests import test_review_pr2_s4 as base  # noqa: E402
from tools.owned_trading_engine import source_environment, source_python  # noqa: E402


def _wait_loop(seconds: float) -> None:
    loop = QEventLoop()
    QTimer.singleShot(max(1, int(seconds * 1000)), loop.quit)
    loop.exec()


def _pump_until(predicate, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while not predicate() and time.monotonic() < deadline:
        _wait_loop(0.02)
    return bool(predicate())


def _safe_cleanup_window(app: QApplication, window: TradingWindow, *events: threading.Event) -> None:
    from shiboken6 import isValid

    for event in events:
        event.set()
    if not isValid(window):
        return
    window.poll.stop()
    deadline = time.monotonic() + 5.0
    while (
        window._operation is not None or window._priority_operation is not None or window.auto_strategies.worker is not None
    ) and time.monotonic() < deadline:
        app.processEvents()
        QTest.qWait(10)
    if window.isVisible():
        window.research_close_guard = None
        window.setProperty('allow_close_for_tests', True)
        window.close()
    window.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    app.processEvents()


class _FakeResearchJobs:
    """Fake research job runner for exercising a real ResearchSession without launching worker processes."""

    def __init__(self, *, active: bool = False):
        self.active = active
        self.started: list[tuple[str, object]] = []
        self.cancelled = 0
        self.closed = 0
        self.event_log = SimpleNamespace(tail=lambda: [])
        self._events: list[dict] = []

    def start(self, operation: str, payload):
        self.started.append((operation, payload))
        self.active = True
        return f'fake-job-{len(self.started)}'

    def poll(self):
        events, self._events = self._events, []
        return events

    def push_terminal(self, job_id: str, *, kind: str = 'error') -> None:
        self.active = False
        self._events.append({'type': kind, 'job_id': job_id, 'error_code': 'operation_failed'})

    def cancel(self) -> None:
        self.cancelled += 1
        self.active = False

    def close(self) -> None:
        self.closed += 1
        self.active = False


class _AutoConnectPrefs:
    def __init__(self, enabled: bool = True):
        self._enabled = enabled

    def auto_connect(self) -> bool:
        return self._enabled

    def set_auto_connect(self, value: bool) -> None:
        self._enabled = bool(value)


def _run_s4_14_child(engine_root: Path, work_root: Path) -> int:
    """Child desktop process for S4-14: real run_window + real IPC + hung external stand-in engine."""
    import trading_runtime
    from quantlab.trading.runtime.ipc import IpcFacade

    app = QApplication.instance() or QApplication([])
    case = base.S4WindowCloseAcceptanceTests('test_s4_3_reused_preexisting_engine_states_continue_and_responds_after_five_seconds')
    case.app = app

    def open_ctx(_context_id, _account_ref):
        return IpcFacade(engine_root, environment=Environment.LOCAL, account_ref='local-stock')

    def drive(window):
        try:
            window.auto_preflight = None
            # Make the external stand-in engine stop answering, then start a real status read over IPC.
            (engine_root / 'hang.flag').touch()
            window.refresh()
            if not _pump_until(lambda: window._operation is not None, timeout=2.0):
                print('CHILD_ERROR no read in flight', flush=True)
                app.exit(2)
                return
            _wait_loop(0.15)
            # Confirm the real QMessageBox while the status read is blocked on the hung IPC pipe.
            modal_seen: dict[str, object] = {}

            def click_yes():
                box = app.activeModalWidget()
                if isinstance(box, QMessageBox):
                    modal_seen['seen'] = True
                    modal_seen['text'] = box.text()
                    box.button(QMessageBox.StandardButton.Yes).click()

            QTimer.singleShot(50, click_yes)
            print('CLOSE_CONFIRMING', flush=True)
            closed = window.close()
            print(
                f'CLOSE_RESULT closed={closed} modal={modal_seen.get("seen", False)}',
                flush=True,
            )
            if not closed or not modal_seen.get('seen'):
                app.exit(3)
        except BaseException as exc:
            print(f'CHILD_EXCEPTION {type(exc).__name__}: {exc}', flush=True)
            app.exit(4)

    with case._patched_run_window(open_ctx, drive):
        return trading_runtime.run_window(work_root / 'win-s4-14')


class S4RewriteAcceptanceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self) -> None:
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        self.temp = tempfile.TemporaryDirectory(prefix='pr2-s4-r3-')
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()

    def _run_modal(self, trigger, action):
        errors: list[BaseException] = []
        observed: dict[str, object] = {}

        def on_modal():
            box = self.app.activeModalWidget()
            try:
                self.assertIsInstance(box, QMessageBox, f'expected QMessageBox, got {type(box).__name__}')
                observed['box'] = box
                observed['icon'] = box.icon()
                observed['text'] = box.text()
                observed['default_is_cancel'] = box.defaultButton() is box.button(QMessageBox.StandardButton.Cancel)
                action(box, observed)
            except BaseException as exc:
                errors.append(exc)
                if isinstance(box, QMessageBox):
                    box.reject()

        QTimer.singleShot(0, on_modal)
        result = trigger()
        self.app.processEvents()
        if errors:
            raise errors[0]
        return result, observed

    def test_s4_9_slow_three_second_engine_shows_dialog_and_confirms_20_of_20(self) -> None:
        state = base._standin_state('LOCAL', 'local-stock', positions=1)
        stop_slow = threading.Event()
        self.addCleanup(stop_slow.set)

        class SlowFacade:
            def snapshot(self):
                stop_slow.wait(3.0)
                return state

            def execute(self, _command):
                return UiReceipt(True, 'completed', '')

        # Part 1: 1 s poll + 3 s status read, close pressed 20 times (cancelled): dialog appears 20 of 20.
        window = TradingWindow(SlowFacade(), state)
        self.addCleanup(_safe_cleanup_window, self.app, window, stop_slow)
        window.show()
        self.app.processEvents()

        asked_cancel = 0

        def cancel_dialog(_text: str) -> bool:
            nonlocal asked_cancel
            asked_cancel += 1
            return False

        window._confirm = cancel_dialog
        # Let the real 1 s poll start a 3 s status read.
        self.assertTrue(_pump_until(lambda: window._operation is not None, timeout=2.5))
        for _ in range(20):
            _wait_loop(0.08)
            self.assertFalse(window.close())
        self.assertEqual(asked_cancel, 20, f'dialog appeared only {asked_cancel} of 20 times while 3 s status read ran')
        window.poll.stop()

        # Part 2: 20 windows each polled by their real 1 s timer against the 3 s engine: confirming closes 20 of 20.
        windows: list[TradingWindow] = []
        for _ in range(20):
            win = TradingWindow(SlowFacade(), state)
            self.addCleanup(_safe_cleanup_window, self.app, win, stop_slow)
            win.show()
            windows.append(win)
        self.app.processEvents()
        self.assertTrue(_pump_until(lambda: all(w._operation is not None for w in windows), timeout=2.5))

        asked_confirm = 0
        closed_count = 0
        for win in windows:

            def confirm_dialog(_text: str) -> bool:
                nonlocal asked_confirm
                asked_confirm += 1
                return True

            win._confirm = confirm_dialog
            if win.close():
                closed_count += 1
        self.assertEqual(asked_confirm, 20, f'dialog appeared {asked_confirm} of 20 times before confirming')
        self.assertEqual(closed_count, 20, f'confirming closed only {closed_count} of 20 times')
        self.assertTrue(all(not w.isVisible() for w in windows))
        stop_slow.set()

    def test_s4_10_preflight_preview_due_or_in_flight_does_not_start_or_block_close(self) -> None:
        state = base._standin_state('LOCAL', 'local-stock', positions=1)

        # Subtest 1: AutoPreflight enabled and due while the close dialog is open -> nothing new sent, confirming closes.
        with self.subTest(case='preview_due_while_dialog_open'):
            snapshots: list[float] = []
            commands: list[UiAction] = []

            class DueFacade:
                def snapshot(self):
                    snapshots.append(time.monotonic())
                    return state

                def execute(self, command):
                    commands.append(command.action)
                    return UiReceipt(True, 'completed', '')

            window = TradingWindow(DueFacade(), state, auto_preflight=True)
            self.addCleanup(_safe_cleanup_window, self.app, window)
            window.show()
            window.setFocus()
            self.app.processEvents()
            # Ensure auto_preflight is immediately due at the next 1 s poll tick.
            window.auto_preflight.key = None
            window.auto_preflight.next_at = 0.0
            self.assertTrue(_pump_until(lambda: window._operation is None, timeout=2.0))
            snaps_before = len(snapshots)
            cmds_before = len(commands)

            def wait_then_confirm(_text: str) -> bool:
                _wait_loop(1.4)
                return True

            window._confirm = wait_then_confirm
            closed = window.close()
            self.assertEqual(len(commands), cmds_before, f'unexpected commands sent during close: {commands[cmds_before:]}')
            self.assertEqual(len(snapshots), snaps_before, '1 s poll sent a status read during close')
            self.assertTrue(closed, f'confirmed close failed: {window.notice.text()!r}')
            self.assertFalse(window.isVisible())
            self.assertNotIn(ui_text('v2.busy'), window.notice.text())

        # Subtest 2: Quiet PREVIEW_PREFLIGHT already in flight -> never blocks before dialog or after confirmation.
        with self.subTest(case='preview_already_in_flight'):
            entered, release = threading.Event(), threading.Event()
            self.addCleanup(release.set)

            class SlowPreviewFacade:
                def snapshot(self):
                    return state

                def execute(self, command):
                    if command.action is UiAction.PREVIEW_PREFLIGHT:
                        entered.set()
                        release.wait(10.0)
                    return UiReceipt(True, 'completed', '')

            window = TradingWindow(SlowPreviewFacade(), state, auto_preflight=True)
            self.addCleanup(_safe_cleanup_window, self.app, window, release)
            window.poll.stop()
            window.show()
            window.setFocus()
            self.app.processEvents()

            self.assertTrue(window.auto_preflight.step(window))
            self.assertTrue(entered.wait(2.0))
            self.assertIsNotNone(window._operation)
            self.assertIs(window._operation.command.action, UiAction.PREVIEW_PREFLIGHT)
            self.assertTrue(window._operation.quiet)

            asked = []
            window._confirm = lambda _t: (asked.append(True), True)[-1]
            closed = window.close()
            self.assertEqual(len(asked), 1, 'in-flight quiet preview blocked before the dialog')
            self.assertTrue(closed, f'in-flight quiet preview blocked after confirmation: {window.notice.text()!r}')
            self.assertFalse(window.isVisible())
            self.assertNotIn(ui_text('v2.busy'), window.notice.text())
            release.set()

    def test_s4_11_mutating_commands_priority_stop_auto_connect_and_build_worker_block_close(self) -> None:
        base_state = base._standin_state('BROKER_SIMULATION', 'sim-stock', positions=1)
        conn_state = replace(
            base_state,
            sinopac_connection=SinopacConnectionView(
                phase='DISCONNECTED',
                environment=None,
                settings=SinopacConnectionSettings(environment=Environment.BROKER_SIMULATION, key_ref='MarkAuto/v2/broker/test'),
            ),
        )

        def make_controlled(state, *, snapshot_fn=None, execute_fn=None, candidates_fn=None, startup_preferences=None):
            class ControlledFacade:
                def snapshot(self):
                    return snapshot_fn(state) if snapshot_fn else state

                def execute(self, command):
                    return execute_fn(command) if execute_fn else UiReceipt(True, 'completed', '')

                def candidates(self):
                    return candidates_fn() if candidates_fn else ()

            window = TradingWindow(ControlledFacade(), state, startup_preferences=startup_preferences)
            window.poll.stop()
            window.show()
            self.app.processEvents()
            return window

        # 1. User command (before dialog & after confirmation)
        for timing in ('before', 'after'):
            with self.subTest(kind='user_command', timing=timing):
                entered, release = threading.Event(), threading.Event()
                self.addCleanup(release.set)

                def exec_user(_command, ev=entered, rel=release):
                    ev.set()
                    rel.wait(10.0)
                    return UiReceipt(True, 'completed', '')

                window = make_controlled(base_state, execute_fn=exec_user)
                self.addCleanup(_safe_cleanup_window, self.app, window, release)
                asked = []

                if timing == 'before':
                    window.command(UiAction.RESEARCH, 'strategy-1:1')
                    self.assertTrue(entered.wait(2.0))
                    window._confirm = lambda _t: (asked.append(True), True)[-1]
                    self.assertFalse(window.close())
                    self.assertEqual(asked, [])
                else:

                    def start_and_confirm(_text: str, w=window, ev=entered) -> bool:
                        asked.append(True)
                        w.command(UiAction.RESEARCH, 'strategy-1:1')
                        self.assertTrue(ev.wait(2.0))
                        return True

                    window._confirm = start_and_confirm
                    self.assertFalse(window.close())
                    self.assertEqual(len(asked), 1)
                self.assertTrue(window.isVisible())
                self.assertIn(ui_text('v2.busy'), window.notice.text())
                _safe_cleanup_window(self.app, window, release)

        # 2. Priority stop (before dialog & after confirmation)
        for timing in ('before', 'after'):
            with self.subTest(kind='priority_stop', timing=timing):
                read_entered, read_release = threading.Event(), threading.Event()
                stop_entered, stop_release = threading.Event(), threading.Event()
                self.addCleanup(read_release.set)
                self.addCleanup(stop_release.set)

                def snap(state, ev=read_entered, rel=read_release):
                    if not ev.is_set():
                        ev.set()
                        rel.wait(10.0)
                    return state

                def exec_stop(command, ev=stop_entered, rel=stop_release):
                    if command.action is UiAction.STOP_NEW:
                        ev.set()
                        rel.wait(10.0)
                    return UiReceipt(True, 'completed', '')

                window = make_controlled(base_state, snapshot_fn=snap, execute_fn=exec_stop)
                self.addCleanup(_safe_cleanup_window, self.app, window, read_release, stop_release)
                asked = []

                def launch_priority(w=window, r_ev=read_entered, r_rel=read_release, s_ev=stop_entered):
                    w.refresh()
                    self.assertTrue(r_ev.wait(2.0))
                    w.command(UiAction.STOP_NEW)
                    self.assertTrue(s_ev.wait(2.0))
                    r_rel.set()
                    self.assertTrue(_pump_until(lambda: w._operation is None, timeout=2.0))
                    self.assertIsNotNone(w._priority_operation)

                if timing == 'before':
                    launch_priority()
                    window._confirm = lambda _t: (asked.append(True), True)[-1]
                    self.assertFalse(window.close())
                    self.assertEqual(asked, [])
                else:

                    def start_and_confirm(_text: str) -> bool:
                        asked.append(True)
                        launch_priority()
                        return True

                    window._confirm = start_and_confirm
                    self.assertFalse(window.close())
                    self.assertEqual(len(asked), 1)
                self.assertTrue(window.isVisible())
                self.assertIn(ui_text('v2.busy'), window.notice.text())
                _safe_cleanup_window(self.app, window, read_release, stop_release)

        # 3. Automatic connection command (before dialog & after confirmation)
        for timing in ('before', 'after'):
            with self.subTest(kind='auto_connect', timing=timing):
                entered, release = threading.Event(), threading.Event()
                self.addCleanup(release.set)

                def exec_connect(command, ev=entered, rel=release):
                    if command.action is UiAction.SAVE_AND_CONNECT_SINOPAC:
                        ev.set()
                        rel.wait(10.0)
                    return UiReceipt(True, 'completed', '')

                window = make_controlled(conn_state, execute_fn=exec_connect, startup_preferences=_AutoConnectPrefs(True))
                self.addCleanup(_safe_cleanup_window, self.app, window, release)
                asked = []

                if timing == 'before':
                    self.assertTrue(window.auto_connect.step(window))
                    self.assertTrue(entered.wait(2.0))
                    window._confirm = lambda _t: (asked.append(True), True)[-1]
                    self.assertFalse(window.close())
                    self.assertEqual(asked, [])
                else:

                    def start_and_confirm(_text: str, w=window, ev=entered) -> bool:
                        asked.append(True)
                        self.assertTrue(w.auto_connect.step(w))
                        self.assertTrue(ev.wait(2.0))
                        return True

                    window._confirm = start_and_confirm
                    self.assertFalse(window.close())
                    self.assertEqual(len(asked), 1)
                self.assertTrue(window.isVisible())
                self.assertIn(ui_text('v2.busy'), window.notice.text())
                _safe_cleanup_window(self.app, window, release)

        # 4. Strategy build/catalog worker (before dialog & after confirmation)
        for timing in ('before', 'after'):
            with self.subTest(kind='strategy_build_worker', timing=timing):
                entered, release = threading.Event(), threading.Event()
                self.addCleanup(release.set)

                def blocked_candidates(ev=entered, rel=release):
                    ev.set()
                    rel.wait(10.0)
                    return ()

                window = make_controlled(base_state, candidates_fn=blocked_candidates)
                self.addCleanup(_safe_cleanup_window, self.app, window, release)
                asked = []

                if timing == 'before':
                    window.auto_strategies.load_candidates()
                    self.assertTrue(entered.wait(2.0))
                    window._confirm = lambda _t: (asked.append(True), True)[-1]
                    self.assertFalse(window.close())
                    self.assertEqual(asked, [])
                else:

                    def start_and_confirm(_text: str, w=window, ev=entered) -> bool:
                        asked.append(True)
                        w.auto_strategies.load_candidates()
                        self.assertTrue(ev.wait(2.0))
                        return True

                    window._confirm = start_and_confirm
                    self.assertFalse(window.close())
                    self.assertEqual(len(asked), 1)
                self.assertTrue(window.isVisible())
                self.assertIn(ui_text('v2.busy'), window.notice.text())
                _safe_cleanup_window(self.app, window, release)

    def _open_real_research(self, name: str, close_inspector=None):
        bootstrap = self.root / name
        state = base._standin_state('LOCAL', 'local-stock', positions=0)

        class SimpleFacade:
            def snapshot(self):
                return state

            def execute(self, _command):
                return UiReceipt(True, 'completed', '')

        window = TradingWindow(SimpleFacade(), state, close_inspector=close_inspector)
        session = ResearchSession(window, bootstrap=bootstrap, restore_login=False)
        integration = UnifiedResearch(window, session=session)
        window.unified_research = integration
        window.show()
        self.app.processEvents()
        self.assertTrue(integration.ensure_open())
        self.assertIsNotNone(session.window)
        self.assertFalse(session._released)
        self.assertTrue(_pump_until(lambda: window._operation is None, timeout=3.0))
        fake_jobs = _FakeResearchJobs()
        session.state.jobs = fake_jobs
        session.window.jobs = fake_jobs

        def cleanup():
            if session.state is not None and session.state.jobs is not None:
                session.state.jobs.close()
            integration._pending_close = False
            window.poll.stop()
            window.setProperty('allow_close_for_tests', True)
            with patch.object(QMessageBox, 'question', return_value=QMessageBox.StandardButton.Yes):
                window.close()
            self.app.processEvents()
            if not session._released:
                session.release()
                self.app.processEvents()
            window.deleteLater()
            QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
            self.app.processEvents()

        self.addCleanup(cleanup)
        return window, session, integration, fake_jobs, bootstrap

    def _assert_research_usable(self, session: ResearchSession, integration: UnifiedResearch, bootstrap: Path) -> None:
        self.assertFalse(session._released, 'research session must not stay released while window remains open')
        self.assertIsNotNone(session.window)
        self.assertTrue(session.window.isEnabled(), 'embedded research host must remain enabled')
        self.assertTrue(integration.ensure_open())
        integration.show('strategy')
        self.app.processEvents()
        self.assertTrue(integration.panel.error.isHidden(), f'research panel showed error: {integration.panel.error.text()!r}')
        # Lock must still be held by the live research session.
        contender = QLockFile(str(WorkspaceLocator(bootstrap).lock_path))
        contender.setStaleLockTime(0)
        self.assertFalse(contender.tryLock(0), 'live research session must hold its single-writer lock')
        # A fake job must still be startable on the live host without restarting the app.
        fresh_jobs = _FakeResearchJobs()
        session.state.jobs = fresh_jobs
        session.window.jobs = fresh_jobs
        patched_services = replace(session.window.services, require_operation=lambda *_a, **_kw: None)
        with patch.object(session.window, 'services', patched_services):
            job_id = session.window.start_job('ui_demo', {})
        self.assertTrue(job_id)
        self.assertTrue(fresh_jobs.active)
        fresh_jobs.close()

    def test_s4_12_research_stays_usable_after_prompt_change_job_decline_and_async_reconcile_cancel(self) -> None:
        # Case A: Positions & orders change after confirmation -> window stays, research remains usable.
        with self.subTest(case='positions_and_orders_change_after_confirm'):
            entries = [CloseEngineState(Environment.LOCAL, True, 'RUNNING', 0, 0, displayed=True, identity=('l', 'p1'))]
            window, session, integration, _jobs, bootstrap = self._open_real_research('s4-12-change-pos', close_inspector=lambda _s, _r: tuple(entries))
            prompts: list[str] = []

            def confirm(text: str) -> bool:
                prompts.append(text)
                if len(prompts) == 1:
                    entries[0] = CloseEngineState(Environment.LOCAL, True, 'RUNNING', 2, 1, displayed=True, identity=('l', 'p1'))
                    return True
                return False

            window._confirm = confirm
            self.assertFalse(window.close())
            self.assertTrue(window.isVisible())
            self.assertEqual(len(prompts), 2)
            self.assertIn('2 筆', prompts[1])
            self.assertIn('1 筆', prompts[1])
            self._assert_research_usable(session, integration, bootstrap)

        # Case B: Engine becomes unreachable (unknown) after confirmation -> unknown shown (never 0), research usable.
        with self.subTest(case='engine_answer_becomes_unknown_after_confirm'):
            entries = [CloseEngineState(Environment.LOCAL, True, 'RUNNING', 0, 0, displayed=True, identity=('l', 'p1'))]
            window, session, integration, _jobs, bootstrap = self._open_real_research('s4-12-unknown', close_inspector=lambda _s, _r: tuple(entries))
            prompts: list[str] = []

            def confirm(text: str) -> bool:
                prompts.append(text)
                if len(prompts) == 1:
                    entries[0] = CloseEngineState(
                        Environment.LOCAL, True, 'UNKNOWN', None, None, reachable=False, verified=False, displayed=True, identity=('l', 'p1')
                    )
                    return True
                return False

            window._confirm = confirm
            self.assertFalse(window.close())
            self.assertTrue(window.isVisible())
            self.assertEqual(len(prompts), 2)
            self.assertIn('未知', prompts[1])
            self.assertNotIn('部位 0', prompts[1])
            self.assertNotIn('未完成委託 0', prompts[1])
            self._assert_research_usable(session, integration, bootstrap)

        # Case C: Research job question is declined -> window stays, job still active, research usable.
        with self.subTest(case='research_job_question_declined'):
            window, session, integration, fake_jobs, bootstrap = self._open_real_research('s4-12-job-decline')
            fake_jobs.active = True
            window._confirm = lambda _t: True
            with patch.object(QMessageBox, 'question', return_value=QMessageBox.StandardButton.No) as question:
                self.assertFalse(window.close())
            question.assert_called_once()
            self.assertTrue(window.isVisible())
            self.assertTrue(fake_jobs.active, 'declining the research job question must leave the running job active')
            self.assertTrue(window.poll.isActive(), 'poll must resume when close is declined by research guard')
            self._assert_research_usable(session, integration, bootstrap)

        # Case D: Async "close after reconcile" releases research, then outer close is declined -> research restored!
        with self.subTest(case='async_close_after_reconcile_then_cancel'):
            window, session, integration, fake_jobs, bootstrap = self._open_real_research('s4-12-async-reconcile')
            host = session.window
            host._wf_pending_reconcile = True
            host._wf_launch = {'fixture': 'wf-reconcile'}
            answers = [True, False]
            asked: list[str] = []

            def confirm_seq(text: str) -> bool:
                asked.append(text)
                return answers.pop(0)

            window._confirm = confirm_seq
            released_events: list[bool] = []
            session.released.connect(lambda: released_events.append(True))

            patched_services = replace(
                host.services,
                require_operation=lambda *_a, **_kw: None,
                recover_state=lambda *_a, **_kw: None,
            )
            with patch.object(host, 'services', patched_services):
                # First close: user confirms trading dialog -> research starts async reconcile and ignores close.
                self.assertFalse(window.close())
                self.assertTrue(window.isVisible())
                self.assertTrue(integration._pending_close)
                self.assertTrue(host._close_after_reconcile)
                self.assertEqual([op for op, _ in fake_jobs.started], ['ui_walk_forward_reconcile'])

                # Reconcile completes -> host closes & releases research -> triggers outer close -> user cancels!
                fake_jobs.push_terminal('fake-job-1')
                host.poll_jobs()
                self.assertTrue(
                    released_events,
                    f'reconcile completion must release research (status={host.status.text()!r}, '
                    f'close_after={host._close_after_reconcile}, released={session._released}, '
                    f'active={host.jobs.active}, visible={host.isVisible()}, hidden={host.isHidden()})',
                )
                self.assertTrue(
                    _pump_until(lambda: len(asked) >= 2, timeout=3.0),
                    f'expected outer close retry after reconcile release, got {len(asked)} prompt(s)',
                )
                self.assertTrue(
                    _pump_until(lambda: not session._released and session.window is not None and session.window.isEnabled(), timeout=3.0),
                    'research session was left released/disabled after async reconcile close was cancelled',
                )

            self.assertTrue(window.isVisible())
            self._assert_research_usable(session, integration, bootstrap)

        # Case E: Positions change during research job question (user accepts job cancel) -> never open window + dead research!
        with self.subTest(case='positions_change_during_research_job_question'):
            entries = [CloseEngineState(Environment.LOCAL, True, 'RUNNING', 0, 0, displayed=True, identity=('l', 'p1'))]
            window, session, integration, fake_jobs, bootstrap = self._open_real_research(
                's4-12-change-during-job-q', close_inspector=lambda _s, _r: tuple(entries)
            )
            fake_jobs.active = True
            window._confirm = lambda _t: True

            def accept_job_cancel(*_args, **_kwargs):
                entries[0] = CloseEngineState(Environment.LOCAL, True, 'RUNNING', 2, 1, displayed=True, identity=('l', 'p1'))
                return QMessageBox.StandardButton.Yes

            with patch.object(QMessageBox, 'question', side_effect=accept_job_cancel):
                closed = window.close()
            if not closed:
                self.assertTrue(window.isVisible())
                self._assert_research_usable(session, integration, bootstrap)
            else:
                self.assertFalse(window.isVisible())

    def test_s4_13_nested_close_from_updater_while_dialog_open_returns_false_and_cancels_install(self) -> None:
        from desktop_app.features.settings.maintenance import DownloadResult, MaintenancePanel
        from quantlab import update_install
        from quantlab.trading.runtime.ipc import IpcFacade
        from quantlab.update_check import ReleaseInfo, UpdateResult
        import trading_runtime

        self.addCleanup(setattr, update_install, '_pending', None)
        helper = base.S4WindowCloseAcceptanceTests('test_s4_6_update_triggered_close_uses_same_warning_dialog_and_cancel_aborts_install')
        helper.app = self.app
        helper.setUp()
        self.addCleanup(helper.temp.cleanup)
        self.addCleanup(helper._cleanup_children)

        owned: list[tuple[Path, subprocess.Popen]] = []
        steps: dict[str, object] = {}
        download_dir = self.root / 's4-13-dl'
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
            engine_root, proc = helper._start_standin('s4-13-local', 'LOCAL', 'local-stock', positions=1)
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

                def during_outer_dialog(box, _obs):
                    # Download completes while the user is reading the outer close dialog.
                    nested_direct = window.close()
                    steps['nested_direct_returned'] = nested_direct
                    panel.poll_download()
                    box2 = self.app.activeModalWidget()
                    steps['same_modal_box'] = box2 is box
                    steps['pending_after_nested'] = update_install.pending_install()
                    steps['installer_exists_after_nested'] = installer_path.exists()
                    box.button(QMessageBox.StandardButton.Cancel).click()

                outer_cancelled, _obs = self._run_modal(window.close, during_outer_dialog)
                steps['outer_cancelled'] = outer_cancelled
                steps['visible_after_cancel'] = window.isVisible()
                # Later ordinary close must NOT start the cancelled install.
                ordinary_closed, _obs2 = self._run_modal(
                    window.close,
                    lambda box, _obs: box.button(QMessageBox.StandardButton.Yes).click(),
                )
                steps['ordinary_closed'] = ordinary_closed
            except BaseException as exc:
                steps['error'] = exc
                self.app.exit(1)
            finally:
                panel.deleteLater()

        launched: list[list[str]] = []
        real_launch = update_install.launch_pending_install

        with (
            patch.object(update_install, 'can_install', return_value=True),
            patch.object(update_install, 'launch_pending_install', side_effect=lambda fn: real_launch(lambda cmd: launched.append(list(cmd)))),
            helper._patched_run_window(open_ctx, drive),
        ):
            rc = trading_runtime.run_window(self.root / 'win-s4-13')

        if 'error' in steps:
            raise steps['error']
        self.assertEqual(rc, 0)
        self.assertFalse(steps['nested_direct_returned'], 'nested close() while dialog is open must return False')
        self.assertTrue(steps['same_modal_box'], 'nested close() must not open a second dialog')
        self.assertFalse(steps['pending_after_nested'], 'nested updater close refusal must cancel pending install')
        self.assertFalse(steps['installer_exists_after_nested'], 'cancelled updater download must be removed')
        self.assertFalse(steps['outer_cancelled'])
        self.assertTrue(steps['visible_after_cancel'])
        self.assertTrue(steps['ordinary_closed'])
        self.assertEqual(launched, [], 'later ordinary close must never launch a cancelled update install')
        self.assertEqual(owned[0][1].poll(), 0)

    def test_s4_14_accepted_close_with_read_waiting_on_hung_ipc_engine_exits_zero_within_10s(self) -> None:
        helper = base.S4WindowCloseAcceptanceTests('test_s4_3_reused_preexisting_engine_states_continue_and_responds_after_five_seconds')
        helper.app = self.app
        helper.setUp()
        self.addCleanup(helper.temp.cleanup)
        self.addCleanup(helper._cleanup_children)

        engine_root, engine_proc = helper._start_standin('s4-14-hung-ext', 'LOCAL', 'local-stock', positions=1)
        work_root = self.root / 's4-14-child'
        work_root.mkdir()
        env = source_environment()
        if os.environ.get('PYTHONPATH'):
            env['PYTHONPATH'] = os.environ['PYTHONPATH'] + os.pathsep + env['PYTHONPATH']
        cmd = [
            source_python(),
            '-B',
            str(Path(__file__).resolve()),
            '--s4-14-child',
            str(engine_root),
            '--s4-14-work',
            str(work_root),
        ]
        creationflags = subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0
        child = subprocess.Popen(
            cmd,
            cwd=str(ROOT),
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            creationflags=creationflags,
        )
        lines: list[str] = []
        close_started: list[float] = []

        def read_stdout() -> None:
            assert child.stdout is not None
            for line in child.stdout:
                text = line.strip()
                lines.append(text)
                if text == 'CLOSE_CONFIRMING' and not close_started:
                    close_started.append(time.monotonic())

        reader = threading.Thread(target=read_stdout, daemon=True)
        reader.start()
        try:
            child.wait(timeout=20.0)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait(timeout=5.0)
            self.fail(f'child desktop process did not exit within timeout; stdout={lines!r}')
        finally:
            if child.poll() is None:
                child.kill()
                child.wait(timeout=5.0)
            reader.join(timeout=2.0)
            stderr = child.stderr.read() if child.stderr else ''
            if child.stdout:
                child.stdout.close()
            if child.stderr:
                child.stderr.close()

        elapsed = (time.monotonic() - close_started[0]) if close_started else 999.0
        self.assertEqual(
            child.returncode,
            0,
            f'desktop process exited with rc={child.returncode} ({hex(child.returncode & 0xFFFFFFFF)}), stdout={lines!r}, stderr={stderr[-600:]!r}',
        )
        self.assertLess(elapsed, 10.0, f'desktop process took {elapsed:.2f}s after accepted close')
        self.assertTrue(any('CLOSE_RESULT closed=True modal=True' in line for line in lines), lines)
        self.assertIsNone(engine_proc.poll(), 'external hung stand-in engine must remain running after window close')

    def test_s4_15_cancelled_close_resumes_polling_and_updates_screen_within_2s(self) -> None:
        current = [base._standin_state('LOCAL', 'local-stock', positions=0, version=1)]
        reads: list[float] = []

        class UpdatingFacade:
            def snapshot(self):
                reads.append(time.monotonic())
                return current[0]

            def execute(self, _command):
                return UiReceipt(True, 'completed', '')

        window = TradingWindow(UpdatingFacade(), current[0])
        self.addCleanup(_safe_cleanup_window, self.app, window)
        window.show()
        self.app.processEvents()
        self.assertTrue(window.poll.isActive())

        reads_before_dialog = len(reads)

        def hold_then_cancel(box, _obs):
            _wait_loop(1.25)
            self.assertEqual(len(reads), reads_before_dialog, '1 s poll must not read while close dialog is open')
            box.button(QMessageBox.StandardButton.Cancel).click()

        closed, _obs = self._run_modal(window.close, hold_then_cancel)
        self.assertFalse(closed)
        self.assertTrue(window.isVisible())
        self.assertTrue(window.poll.isActive(), '1 s poll must resume after cancelled close')

        # Update engine state after cancel and verify the screen refreshes within 2 s.
        current[0] = base._standin_state('LOCAL', 'local-stock', positions=1, version=2)
        cancelled_at = time.monotonic()
        updated = _pump_until(lambda: window.state.version >= 2 and len(window.state.positions) == 1, timeout=2.0)
        elapsed = time.monotonic() - cancelled_at
        self.assertTrue(updated, f'screen did not update within 2 s after cancel (version={window.state.version})')
        self.assertLessEqual(elapsed, 2.0)


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--s4-14-child', type=Path)
    parser.add_argument('--s4-14-work', type=Path)
    parsed, remaining = parser.parse_known_args()
    if parsed.s4_14_child is not None:
        raise SystemExit(_run_s4_14_child(parsed.s4_14_child, parsed.s4_14_work))
    unittest.main(argv=[sys.argv[0], *remaining])
