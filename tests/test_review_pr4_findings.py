"""Regression tests for recovery across all journals owned by one runtime."""

from dataclasses import replace
from unittest import TestCase

import full_day_rehearsal as rehearsal
from quantlab.trading.adapters.storage.ledger import Ledger
from quantlab.trading.domain.models import Environment
from quantlab.trading.runtime.bootstrap import build_runtime
from quantlab.trading.runtime.config import RuntimeLaunch


class RecoveryTests(TestCase):
    def setUp(self):
        self.root = rehearsal.temporary_root(self)

    def start(self):
        app = rehearsal.Rehearsal(self, root=self.root, now=rehearsal.taipei(rehearsal.TODAY, 10), notices=True)
        app.start()
        return app

    def test_takeover_blocks_every_journal(self):
        app = self.start()
        journals = app.bundle.journals
        engine = app.engine
        engine._persist('halt', replace(engine.state, stopped=True, issues=('outcome_unknown',)))
        before = [journal.fence for journal in journals]
        app.lease.seconds += 31
        first = journals[0]
        replacement = Ledger(first.path, first.scope, engine.ownership_clock())
        self.addCleanup(replacement.close)
        app.beat()
        app.beat()
        self.assertTrue(app.bundle.control_failed)
        self.assertEqual([journal.fence for journal in journals], before)

    def test_trade_takeover_blocks_control_recovery(self):
        app = self.start()
        journals = app.bundle.journals
        before = [journal.fence for journal in journals]
        app.lease.seconds += 31
        trade = app.engine.journal
        replacement = Ledger(trade.path, trade.scope, app.engine.ownership_clock())
        self.addCleanup(replacement.close)
        app.beat()
        app.beat()
        self.assertEqual([journal.fence for journal in journals], before)

    def test_failed_storage_blocks_other_journals(self):
        lease = rehearsal.LeaseClock(self)
        for environment in (Environment.LOCAL, Environment.BROKER_SIMULATION):
            with self.subTest(environment=environment):
                bundle = build_runtime(
                    RuntimeLaunch(self.root / environment.value, environment, account_ref='local-stock' if environment is Environment.LOCAL else 'fixture')
                )
                self.addCleanup(bundle.close)
                target = bundle.engine or bundle.facade
                target.storage_failed = True
                before = [journal.fence for journal in bundle.journals]
                lease.seconds += 31
                bundle.heartbeat()
                self.assertEqual([journal.fence for journal in bundle.journals], before)

    def test_expiry_and_corruption_are_ledger_faults(self):
        from quantlab.trading.ports.storage import LeaseExpired
        from quantlab.trading.runtime.notice_reader import NoticeReader

        lease = rehearsal.LeaseClock(self)
        bundle = build_runtime(RuntimeLaunch(self.root))
        self.addCleanup(bundle.close)
        engine = bundle.engine
        reader = NoticeReader(bundle)
        lease.seconds += 31
        with self.assertRaises(LeaseExpired):
            engine.fence()
        transient = reader._lock(engine, engine.state)
        engine.journal._db.execute("UPDATE events SET payload='broken'")
        bundle.heartbeat()
        self.assertEqual((transient, reader._lock(engine, engine.state)), ('LEDGER', 'LEDGER'))

    def test_manual_restart_on_wake(self):
        from quantlab.trading.domain.models import OrderStatus

        app = self.start()
        app.tick(20000)
        app.query()
        app.enable_book()
        app.diagnostic()
        state = app.engine.state
        request = next(row for row in state.manual_requests if row.operation == 'SUBMIT')
        sending = replace(request, status='SUBMITTING', outcome_known=False)
        intent = replace(sending, request_id='unsent', order_id='', status='PENDING')
        order = replace(state.orders[-1], status=OrderStatus.SUBMITTING)
        app.engine._persist('interrupted', replace(state, manual_requests=(intent, sending), orders=(order,)))
        count = app.broker.requests
        app.lease.seconds += 31
        app.beat()
        state = app.engine.state
        intent, sending = state.manual_requests
        self.assertEqual((intent.status, intent.reason, intent.outcome_known), ('REJECTED', 'manual_not_submitted', True))
        self.assertEqual((sending.status, sending.order_id, sending.outcome_known), ('UNKNOWN', order.order_id, False))
        self.assertTrue(state.manual_books[0].halted)
        self.assertEqual(app.broker.requests, count)

    def test_append_immediately_after_reacquire_commit(self):
        from contextlib import contextmanager
        from datetime import datetime, timedelta, timezone

        now = datetime.now(timezone.utc)
        late = now + timedelta(seconds=31)
        ledger = Ledger(self.root / 'version', 'version', now)
        self.addCleanup(ledger.close)
        lock = ledger._writing

        @contextmanager
        def append_on_release():
            with lock:
                ledger._writing = lock
                yield
            ledger.append('checkpoint', 'next', late, expected_sequence=0)

        ledger._writing = append_on_release()
        ledger.reacquire(late)
        self.assertEqual(ledger.replay_ends()[-1].payload, 'next')

    def test_expired_checkpoint_returns_receipt_without_request_fault(self):
        from datetime import datetime, timedelta, timezone
        from unittest.mock import Mock

        from quantlab.trading.application.codec import dumps, loads
        from quantlab.trading.application.contracts import UiAction, UiCommand, UiReceipt
        from quantlab.trading.runtime import server
        from quantlab.trading.runtime.protocol import Operation, Request

        lease = rehearsal.LeaseClock(self)
        launch = RuntimeLaunch(self.root, Environment.BROKER_SIMULATION, account_ref='fixture')
        bundle = build_runtime(launch)
        self.addCleanup(bundle.close)
        receipt = UiReceipt(True, 'ok', 'done')
        bundle.execute = Mock(return_value=receipt)
        command = UiCommand(UiAction.STOP_NEW, 0)
        deadline = datetime.now(timezone.utc) + timedelta(seconds=20)
        request = Request('wake', launch.environment, launch.account_ref, deadline, Operation.COMMAND, command)
        connection = Mock()
        connection.recv_bytes.return_value = dumps(request).encode()
        lease.seconds += 31
        server._Handlers(bundle, b'fixture')._request(connection)
        response = loads(connection.send_bytes.call_args.args[0].decode())
        self.assertEqual(response.receipt, receipt)
        self.assertIsNone(response.state)
        self.assertFalse(bundle.loop_faults.stalled)
        self.assertFalse(bundle.loop_faults.failing.get('REQUEST'))

    def test_only_strategy_positions_keep_idle_engine_awake(self):
        from types import SimpleNamespace

        from quantlab.trading.runtime.server import _needs_power

        lot = SimpleNamespace(quantity=1, origin='MANAGED', strategy_id='manual-sim-book')
        state = SimpleNamespace(engine_closed=False, stopped=True, positions=(lot,), orders=())
        engine = SimpleNamespace(state=state)
        self.assertFalse(_needs_power(engine))
        lot.strategy_id = 'strategy'
        self.assertTrue(_needs_power(engine))
