"""Second independent review: D3 retry after a failed comparison."""

from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import full_day_rehearsal as rehearsal
import test_m15b_roll_review as rv
from quantlab.trading.application.manual_book import manual_day_ready
from quantlab.trading.domain.models import Side
from quantlab.trading.runtime import rollover_runtime
from test_m15b_roll_b1 import D0, D1, RolloverRehearsal

D = Decimal


class Broken:
    """sqlite3 stand-in for the comparison's read connection only."""

    def __init__(self):
        self.real = rollover_runtime.sqlite3
        self.broken = True
        self.calls = []
        self.clock = None

    def connect(self, *args, **kwargs):
        self.calls.append(self.clock.now() if self.clock else None)
        if self.broken:
            raise self.real.DatabaseError('database disk image is malformed')
        return self.real.connect(*args, **kwargs)

    def module(self):
        return SimpleNamespace(connect=self.connect, Error=self.real.Error)


class PermanentFailure(rv.Base):
    def _sealed(self, position=False):
        app = RolloverRehearsal(self, with_stock=False, include_next=True, mxf=True, start_day=D0)
        app.setup_day0()
        if position:
            app.open_feb_position(rehearsal.taipei(D0, 11, 0), price=D('29000'), stop_price=D('28900'))
        app.seal_day(D0, fut_price=D('29050') if position else D('29000'))
        return app

    def step(self, app, seconds=3):
        app.clock.value += timedelta(seconds=seconds)
        app.emit_all_quotes()
        app.cycle()
        app.wait_rollover()

    def test_permanently_unreadable_journal(self):
        app = self._sealed()
        broken = Broken()
        broken.clock = app.clock
        with patch.object(rollover_runtime, 'sqlite3', broken.module()), self.assertLogs(rollover_runtime.logger, 'WARNING') as logs:
            app.advance_and_renew(rehearsal.taipei(D1, 9, 5), wait_rollover=True)
            mark = app.broker.requests
            start = app.clock.now()
            pendings = []
            for _ in range(40):
                self.step(app)
                pendings.append(app.engine.rollover_pending)
            span = (app.clock.now() - start).total_seconds()
            gaps = [round((b - a).total_seconds()) for a, b in zip(broken.calls, broken.calls[1:])]
            view = app.prepare()
            item = app.baseline_item(view)
            self.state_line(
                app,
                f'permanent span={span}s reads={len(broken.calls)} gaps={gaps} warnings={len(logs.records)} pending_after_steps={sum(pendings)} baseline={item.state}/{item.code}',
            )
            self.assertEqual(item.state, 'FAIL')
            self.assertFalse(view.ready)
            self.assertFalse(any(manual_day_ready(app.engine, b) for b in app.engine.state.manual_books))
            self.assertEqual(app.engine.rollover_witnesses, ())
            self.assertFalse(app.engine.rollover_pending)
            self.assertTrue(all(gap >= 30 for gap in gaps), gaps)
            self.assertEqual(app.broker.requests, mark)

    def test_stop_fires_while_the_comparison_keeps_failing(self):
        app = self._sealed(position=True)
        broken = Broken()
        broken.clock = app.clock
        mark = app.broker.requests
        with patch.object(rollover_runtime, 'sqlite3', broken.module()):
            app.advance_and_renew(rehearsal.taipei(D1, 9, 5), wait_rollover=True)
            for _ in range(12):
                self.step(app)
            self.assertEqual(app.broker.requests, mark)
            app.broker.prices['TMFB7'] = D('28850')
            for _ in range(15):
                self.step(app)
            order = app.engine.state.orders[-1]
            self.state_line(
                app, f'stop-during-failure reads={len(broken.calls)} last={order.plan.instrument_id}/{order.plan.side.value}/{order.plan.reduce_only}'
            )
            self.assertEqual(app.broker.requests - mark, 1)
            self.assertEqual((order.plan.instrument_id, order.plan.side, order.plan.reduce_only), ('TMF:202702', Side.SELL, True))
            self.assertEqual(app.broker.broker_positions(), {})
            self.assertEqual(app.ledger_positions(), {})

    def test_clock_put_back_after_a_failure(self):
        app = self._sealed()
        broken = Broken()
        broken.clock = app.clock
        with patch.object(rollover_runtime, 'sqlite3', broken.module()):
            app.advance_and_renew(rehearsal.taipei(D1, 9, 5), wait_rollover=True)
            broken.broken = False
            coordinator = app.bundle.manual_runtime.rollover
            before = len(broken.calls)
            retry = coordinator._retry
            app.clock.value = rehearsal.taipei(D1, 9, 5) - timedelta(hours=1)
            coordinator.sync()
            coordinator.wait()
            put_back = len(broken.calls) - before
            app.clock.value = retry[1] + timedelta(seconds=1)
            coordinator.sync()
            coordinator.wait()
            caught_up = len(broken.calls) - before
            print(
                'STATE clock-back reads_while_behind=',
                put_back,
                'reads_after_catch_up=',
                caught_up,
                'pending=',
                app.engine.rollover_pending,
                'witnesses=',
                len(app.engine.rollover_witnesses),
                flush=True,
            )
            self.assertEqual(put_back, 0)
            self.assertEqual(caught_up, 1)
            self.assertTrue(app.engine.rollover_witnesses)


class FailureWhileHistoryChanges(rv.Base):
    def test_stale_failed_attempt_does_not_leave_pending_forever(self):
        from threading import Event

        app = RolloverRehearsal(self, with_stock=False, include_next=True, mxf=True, start_day=D0)
        app.setup_day0()
        app.open_feb_position(rehearsal.taipei(D0, 11, 0), price=D('29000'), stop_price=D('28900'))
        app.seal_day(D0, fut_price=D('29050'))
        entered, release = Event(), Event()
        calls = []

        def failing(snap):
            calls.append(app.clock.now())
            entered.set()
            release.wait(30.0)
            raise RuntimeError('synthetic comparison failure')

        mark = app.broker.requests
        with patch.object(rollover_runtime, 'compute_rollover_witnesses', side_effect=failing):
            app.advance_and_renew(rehearsal.taipei(D1, 9, 5), wait_rollover=False)
            self.assertTrue(entered.wait(5.0))
            app.broker.prices['TMFB7'] = D('28850')
            for _ in range(3):
                app.clock.value += timedelta(seconds=3)
                app.emit_all_quotes()
                app.cycle()
            self.assertEqual(app.broker.requests - mark, 1)
            release.set()
            for _ in range(20):
                app.wait_rollover()
                app.clock.value += timedelta(seconds=3)
                app.emit_all_quotes()
                app.cycle()
            app.wait_rollover()
        self.state_line(app, f'stale-failure attempts={len(calls)}')
        self.assertFalse(app.engine.rollover_pending)
        self.assertEqual(app.engine.rollover_witnesses, ())
        self.assertEqual(app.broker.requests - mark, 1)
        self.assertLessEqual(len(calls), 5)


if __name__ == '__main__':
    unittest.main()
