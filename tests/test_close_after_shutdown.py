from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import trading_runtime
from desktop_app.features.trading.shell_parts import build_close_prompt
from tests.test_review_pr2_s4 import _standin_state


class CloseAfterShutdownTests(unittest.TestCase):
    def setUp(self):
        self.closed = _standin_state('LOCAL', 'local-stock', engine_state='CLOSED')
        self.child = SimpleNamespace(pid=1, poll=lambda: None)
        self.children = {Path('fake-local'): self.child}

    def inspect(self, current, snapshots=()):
        with (
            patch.dict(trading_runtime._STARTED, self.children, clear=True),
            patch.object(trading_runtime, 'read_session', return_value=SimpleNamespace(process_id=1)),
            patch.object(trading_runtime, '_snapshots_with_deadline', return_value=snapshots),
        ):
            entries = trading_runtime._inspect_close_engines({}, current, True)
        return entries, build_close_prompt(entries, current, reachable=True)

    def test_empty_shutdown_stays_identical_through_process_exit(self):
        expected = '引擎目前為 已關閉，仍記錄持倉 0 筆。\n關閉介面不會平倉；本機監控及保護已隨引擎停止。請保留未完成事項並在恢復後對帳。'
        responding = self.inspect(self.closed, [self.closed])
        winding_down = self.inspect(self.closed, [None])
        self.child.poll = lambda: 0
        exited = self.inspect(self.closed)
        for stage, result in [('responding', responding), ('winding_down', winding_down), ('exited', exited)]:
            with self.subTest(stage=stage):
                self.assertEqual(result[1], (expected, False))
        self.assertEqual(responding, winding_down)
        self.assertEqual(winding_down, exited)

    def test_exit_without_verified_empty_shutdown_warns_unknown(self):
        self.child.poll = lambda: 1
        for facts in [dict(engine_state='RUNNING'), dict(verified=False), dict(positions=1), dict(open_orders=1)]:
            with self.subTest(facts=facts):
                state = _standin_state('LOCAL', 'local-stock', **{'engine_state': 'CLOSED', **facts})
                _, (prompt, warning) = self.inspect(state)
                self.assertTrue(warning)
                self.assertIn('未知', prompt)

    def test_position_in_fresh_snapshot_or_another_owned_engine_still_warns(self):
        for other in (False, True):
            with self.subTest(other=other):
                if other:
                    self.child.poll = lambda: 0
                    self.children[Path('fake-sim')] = SimpleNamespace(pid=1, poll=lambda: None, args=['--trading-environment', 'BROKER_SIMULATION'])
                state = _standin_state('BROKER_SIMULATION' if other else 'LOCAL', 'local-stock', positions=1)
                _, (prompt, warning) = self.inspect(self.closed, [state])
                self.assertTrue(warning)
                self.assertIn('部位 1 筆', prompt)
