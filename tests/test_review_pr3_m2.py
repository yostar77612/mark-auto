from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from desktop_app.features.trading.notice_feed import subject_text
from quantlab.trading.domain.notices import Episodes, Snapshot, judge
from quantlab.trading.domain.validation import DomainError
from quantlab.trading.runtime import server
from quantlab.trading.runtime.notice_reader import NoticeReader
from quantlab.trading.runtime.notices import LoopFaults


class CycleTests(TestCase):
    def run_cycles(self, errors, *, position='YES', broker=False):
        self.bundle = SimpleNamespace(engine=SimpleNamespace(storage_failed=False), kline_store=None, loop_faults=LoopFaults())
        reader = NoticeReader(self.bundle)
        episodes = Episodes()
        changes = []
        self.completed = []
        now = datetime(2026, 12, 21, 1, tzinfo=timezone.utc)
        tick = -1

        def pump():
            if errors[tick]:
                raise errors[tick]
            self.completed.append(tick)

        def wait(seconds):
            nonlocal tick
            if tick >= 0:
                t = now + timedelta(seconds=tick)
                facts = Snapshot(t, position=position, faulted=reader._faulted())
                changes.extend((tick, action, row.level, row.subject) for action, row in episodes.step(judge(facts), t))
            tick += 1
            return tick == len(errors)

        self.bundle.poll_ports = self.bundle.pump = pump
        with (
            patch.object(server, 'Beside', return_value=SimpleNamespace(run=lambda *_: None)),
            patch.object(server, 'monotonic', lambda: tick),
            patch('quantlab.trading.runtime.notices.monotonic', lambda: tick),
            patch.object(server.logger, 'error') as log,
        ):
            (server._poll_broker if broker else server._coordinate)(self.bundle, SimpleNamespace(wait=wait))
        self.lines = [call.args[0] % call.args[1:] for call in log.call_args_list]
        return changes

    def test_hour_and_recovery(self):
        changes = self.run_cycles([DomainError('calendar_missing') for _ in range(3601)] + [None] * 61)
        self.assertEqual(len(self.lines), 7)
        self.assertRegex(self.lines[0], r'calendar_missing.*test_review_pr3_m2.py:\d+')
        self.assertEqual(
            changes,
            [(10, 'START', 'URGENT', 'TRADING'), *[(t, 'REPEAT', 'URGENT', 'TRADING') for t in range(610, 3601, 600)], (3661, 'END', 'URGENT', 'TRADING')],
        )
        self.assertFalse(self.bundle.engine.storage_failed)
        self.assertEqual(self.completed, list(range(3601, 3662)))
        self.assertIn('停損檢查目前沒有執行', subject_text('BACKGROUND_FAULT', 'TRADING'))

    def test_alternating_and_flat(self):
        errors = [DomainError('calendar_missing' if i % 2 else 'validation_failed') for i in range(12)]
        self.assertEqual(self.run_cycles(errors, position='NO'), [(10, 'START', 'WARNING', 'TRADING')])
        self.assertEqual(len(self.lines), 2)

    def test_a_relapse_resets_recovery_and_the_next_recovery_takes_one_minute(self):
        def failures(n):
            return [DomainError('calendar_missing') for _ in range(n)]

        changes = self.run_cycles(failures(11) + [None] * 55 + failures(1) + [None] * 61 + failures(11) + [None] * 61)
        self.assertEqual([(tick, action) for tick, action, *_ in changes], [(10, 'START'), (127, 'END'), (138, 'START'), (199, 'END')])

    def test_stuck_inside_first_pump(self):
        faults = LoopFaults()
        reader = NoticeReader(SimpleNamespace(loop_faults=faults, kline_store=None))

        def pump():
            with patch('quantlab.trading.runtime.notices.monotonic', return_value=11):
                observed.extend(reader._faulted())

        observed = []
        with (
            patch.object(server, 'Beside', return_value=SimpleNamespace(run=lambda *_: None)),
            patch('quantlab.trading.runtime.notices.monotonic', return_value=0),
        ):
            server._coordinate(SimpleNamespace(loop_faults=faults, pump=pump), SimpleNamespace(wait=lambda _, turns=iter([False, True]): next(turns)))
        self.assertEqual(observed, ['TRADING'])

    def test_transient_and_expected(self):
        self.assertEqual(self.run_cycles([DomainError('calendar_missing')] + [None] * 20), [])
        self.assertEqual(len(self.lines), 1)
        for code in (
            'not_connected',
            'market_data_not_connected',
            'session_closed',
            'daily_data_preparing',
            'daily_baseline_required',
            'account_daily_baseline_required',
        ):
            self.assertEqual(self.run_cycles([DomainError(code) for _ in range(15)]), [], code)
            self.assertEqual(len(self.lines), 1)

    def test_broker_and_unexpected(self):
        self.assertEqual(self.run_cycles([DomainError('calendar_missing') for _ in range(15)], broker=True), [])
        self.assertEqual(len(self.lines), 1)
        faults = self.bundle.loop_faults
        reader = NoticeReader(self.bundle)
        faults.failed('broker query', RuntimeError())
        self.assertEqual(reader._faulted(), ('BROKER_QUERY',))
        faults.passed('broker query')
        faults.failed('broker query', DomainError('not_connected'))
        self.assertEqual(reader._faulted(), ())
        self.run_cycles([RuntimeError()])
        self.assertTrue(self.bundle.engine.storage_failed)
