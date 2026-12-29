"""M14-A10: observe real STOP/control and genuine protective submission during continuously delivered native book callbacks."""

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Event
from time import perf_counter_ns
import unittest

import full_day_rehearsal as rh
from quantlab.trading.application.contracts import UiAction
from quantlab.trading.domain.models import OrderStatus
from test_m14_stream_protection import assert_flat, holding


class Unreadable:
    @property
    def code(self):
        raise ValueError('synthetic-sensitive-payload-do-not-log')


class CallbackPressureTests(unittest.TestCase):
    def test_a10_stop_control_and_protective_submit_during_other_symbol_callback_faults(self):
        app, adverse = holding(self)
        b = app.broker
        iid, initial = app.spec.instrument_id, len(b.polls)
        started, stop = Event(), Event()
        unknown = b.raw('bidask_fop', code='OLDTEST')
        malformed = Unreadable()

        def flood():
            count = 0
            while not stop.is_set():
                # Simulate traffic already in flight from a removed product; never a successful new subscription.
                for i in range(64):
                    b.push('bidask_fop', malformed if i % 2 else unknown, signature=1 if i % 3 else 2, late=True)
                count += 64
                if count >= 1024:
                    started.set()
            return count

        with ThreadPoolExecutor(max_workers=2) as pool:
            worker = pool.submit(flood)
            try:
                self.assertTrue(started.wait(3))
                # A protocol snapshot and STOP must see the real runtime while the producer is still running.
                self.assertEqual(pool.submit(app.state).result(timeout=3).engine_state, 'RUNNING')
                self.assertTrue(pool.submit(app.accepted, UiAction.STOP_NEW).result(timeout=3).accepted)
                d1 = b.deliveries['bidask_fop']
                with self.assertLogs('quantlab.trading', 'WARNING') as logs:
                    pool.submit(app.query).result(timeout=3)
                self.assertGreater(b.deliveries['bidask_fop'], d1)
                self.assertTrue(any('unknown_code' in line and 'invalid_callback' in line for line in logs.output), logs.output)
                self.assertNotIn('synthetic-sensitive-payload-do-not-log', '\n'.join(logs.output))
                self.assertNotIn(b.account.account_id, '\n'.join(logs.output))
                self.assertFalse(worker.done())
                self.assertEqual(b.requests, 2, 'STOP is not itself an exit or an order')
                app.clock.value += timedelta(seconds=1)
                began = perf_counter_ns()
                app.tick(adverse)
                # The required one-second endpoint is the actual native submit, not the later
                # coordinator return after persisting the broker response. Both must finish under load.
                pending = pool.submit(app.trade)
                pending.result(timeout=3)
                full_round_seconds = (perf_counter_ns() - began) / 1e9
                self.assertEqual(len(b.submits), 3)
                self.assertEqual(b.submits[-1][1:], (rh.CODE, 'Sell', 4))
                native_seconds = (b.submits[-1][0] - began) / 1e9
                self.assertGreaterEqual(native_seconds, 0)
                self.assertLessEqual(native_seconds, 1)
                self.assertLessEqual(full_round_seconds, 3)
                self.assertEqual(app.orders()[-1], (50, 'Sell', 4, adverse - 1))
                reduction = app.engine.state.orders[-1]
                self.assertTrue(reduction.plan.reduce_only)
                self.assertEqual(reduction.status, OrderStatus.ACCEPTED)
                self.assertEqual(app.engine.journal.replay()[-1].sequence, app.engine.state.version)
                self.assertEqual(app.engine.quotes[iid].last, rh.D(adverse))
                self.assertFalse(worker.done())
            finally:
                stop.set()
                count = worker.result(timeout=3)
        self.assertGreaterEqual(count, 1024)
        self.assertEqual(len(b.polls), initial)
        b.fill_working()
        app.query()
        app.trade()
        assert_flat(self, app)
        self.assertTrue(app.engine.state.stopped)
        self.assertEqual(app.engine.journal.replay()[-1].sequence, app.engine.state.version)
        print(f'A10 native {native_seconds:.6f}s, durable coordinator {full_round_seconds:.6f}s, callbacks {count}')


if __name__ == '__main__':
    unittest.main()
