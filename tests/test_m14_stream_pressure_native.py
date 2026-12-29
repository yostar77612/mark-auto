"""M14-A10: actual native admission latency, distinct from durable coordinator completion.

The earlier responsiveness test also measures when the entire coordinator
returns after the journaled receipt. Keep it as a separate, stricter
diagnostic; this oracle measures the actual submission boundary required by A2.
"""

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Event
from time import perf_counter_ns
import unittest

import full_day_rehearsal as rh
from quantlab.trading.application.contracts import UiAction
from quantlab.trading.domain.models import OrderStatus
from test_m14_stream_protection import assert_flat, holding
from test_m14_stream_responsiveness import Unreadable


class NativePressureTests(unittest.TestCase):
    def test_a10_actual_native_submit_while_invalid_other_symbol_callbacks_never_stop(self):
        app, adverse = holding(self)
        b = app.broker
        iid, initial = app.spec.instrument_id, len(b.polls)
        started, stop, native_returned = Event(), Event(), Event()
        unknown = b.raw('bidask_fop', code='OLDTEST')
        malformed = Unreadable()
        actual_place = b.place_order

        def measured_place(*args, **kwargs):
            # The same native fake executes the entire call and records the real
            # perf-counter timestamp and economic payload; no decision is mocked.
            result = actual_place(*args, **kwargs)
            native_returned.set()
            return result

        b.place_order = measured_place

        def flood():
            count = 0
            while not stop.is_set():
                for index in range(64):
                    b.push('bidask_fop', malformed if index % 2 else unknown, signature=1 if index % 3 else 2, late=True)
                count += 64
                if count >= 1024:
                    started.set()
            return count

        with ThreadPoolExecutor(max_workers=2) as pool:
            worker = pool.submit(flood)
            try:
                self.assertTrue(started.wait(3))
                self.assertEqual(pool.submit(app.state).result(timeout=3).engine_state, 'RUNNING')
                stop_started = perf_counter_ns()
                self.assertTrue(pool.submit(app.accepted, UiAction.STOP_NEW).result(timeout=3).accepted)
                stop_ack_seconds = (perf_counter_ns() - stop_started) / 1e9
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
                pending = pool.submit(app.trade)
                # A Python Event observer can wake after the native boundary
                # under CPU pressure, so compare the recorded native timestamp,
                # not scheduler wake time. Retain the exact one-second cap.
                self.assertTrue(native_returned.wait(3), 'no native order observed')
                self.assertFalse(worker.done())
                self.assertEqual(len(b.submits), 3)
                self.assertEqual(b.submits[-1][1:], (rh.CODE, 'Sell', 4))
                native_seconds = (b.submits[-1][0] - began) / 1e9
                self.assertGreaterEqual(native_seconds, 0)
                self.assertLessEqual(native_seconds, 1.0)
                # A submitted order still needs its original durable result,
                # with the flood running. Do not release the pressure to finish.
                pending.result(timeout=3)
                round_seconds = (perf_counter_ns() - began) / 1e9
                self.assertEqual(app.engine.quotes[iid].last, rh.D(adverse))
                self.assertFalse(worker.done())
                self.assertEqual(app.orders()[-1], (50, 'Sell', 4, adverse - 1))
                reduction = app.engine.state.orders[-1]
                self.assertTrue(reduction.plan.reduce_only)
                self.assertEqual(reduction.status, OrderStatus.ACCEPTED)
                self.assertEqual(app.engine.journal.replay()[-1].sequence, app.engine.state.version)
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
        print(f'A10 STOP {stop_ack_seconds:.6f}s, native {native_seconds:.6f}s, durable round {round_seconds:.6f}s, callbacks {count}')
