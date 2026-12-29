"""Observe the native callback, broker query barrier, coordinator and fake venue boundary on independent real threads."""

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Event
from time import monotonic, perf_counter_ns
import unittest

import full_day_rehearsal as rh
from m14_stream_fake import installed

DAY = rh.TODAY


def holding(case):
    path = rh.day_path()
    app = installed(case)
    app.open_running(DAY, path)
    app.run(DAY, path, 1, 50)
    case.assertEqual(app.orders(), [(46, 'Buy', 4, 20121)])
    case.assertEqual(app.broker.requests, 2)
    case.assertEqual(app.broker.net(), 4)
    app.clock.value = rh.minute_start(DAY, 50)
    app.tick(20120)
    app.query()
    app.trade()
    lot = next(lot for lot in app.engine.state.positions if lot.quantity == 4)
    entry = next(order for order in app.engine.state.orders if order.order_id == lot.lot_id)
    stop = dict(app.engine.state.protection_stops).get(lot.lot_id, entry.plan.stop_price)
    adverse = min(19900, int(stop) - 2)
    return app, adverse


def latency_path(case):
    """Same coordinator-first phase on both versions: the next accounting poll is 0.5s away."""
    app, adverse = holding(case)
    app.clock.value += timedelta(seconds=1)
    baseline_count = len(app.broker.polls)
    at = perf_counter_ns()
    app.tick(adverse)
    app.trade()
    first = len(app.broker.submits) == 3
    if not first:
        Event().wait(max(0, 0.5 - (perf_counter_ns() - at) / 1e9))
        app.query()  # normal scheduled worker round, never replace the source of a price
        app.trade()
    case.assertEqual(len(app.broker.submits), 3, (app.orders(), app.automatic().reasons))
    when, code, side, quantity = app.broker.submits[-1]
    case.assertEqual((code, side, quantity), (rh.CODE, 'Sell', 4))
    case.assertEqual(app.orders()[-1], (50, 'Sell', 4, adverse - 1))
    extra = len(app.broker.polls) - baseline_count
    app.broker.fill_working()
    app.query()
    app.trade()
    assert_flat(case, app)
    return first, (when - at) / 1e9, extra


def assert_flat(case, app):
    case.assertEqual(app.broker.requests, 3)
    case.assertEqual(app.broker.net(), 0)
    case.assertFalse(any(row.quantity for row in app.engine.state.positions))
    case.assertEqual([row.status.value for row in app.engine.state.orders if row.plan.strategy_id.startswith('strategy-')], ['FILLED', 'FILLED'])


class ProtectionStreamTests(unittest.TestCase):
    def test_a2_decision_does_not_need_the_next_account_poll(self):
        first, seconds, extra = latency_path(self)
        self.assertTrue(first, 'exit must reach the venue before the next account worker round')
        self.assertLessEqual(seconds, 1.0)
        self.assertLess(seconds, 0.50, 'pinned pre-stream replay cannot obtain the adverse quote before its 0.5s scheduled poll')
        self.assertEqual(extra, 0)

    def test_a3_a_seven_second_account_query_does_not_block_prices_or_a_fresh_protective_order(self):
        app, adverse = holding(self)
        broker = app.broker
        before = len(broker.polls)
        # Respect the existing 15-second held-position query allowance. Trigger the new read when naturally due;
        # the last proven account fact is still within 30 seconds at the final adverse quote (+16s+7s).
        app.clock.value += timedelta(seconds=16)
        broker.block_accounts = True
        with ThreadPoolExecutor(max_workers=2) as pool:
            account = pool.submit(app.query)
            try:
                self.assertTrue(broker.account_entered.wait(3), 'the actual native list_positions call never blocked')
                started = monotonic()
                for elapsed in range(1, 8):
                    Event().wait(max(0, started + elapsed - monotonic()))
                    app.clock.value += timedelta(seconds=1)
                    price = 20120 + elapsed if elapsed < 7 else adverse
                    at = perf_counter_ns()
                    app.tick(price)
                    pool.submit(app.trade).result(timeout=1.0)
                    self.assertFalse(account.done())
                    quote = app.engine.quotes[app.spec.instrument_id]
                    self.assertEqual((quote.last, quote.source_at), (rh.D(price), app.clock.now()))
                    if elapsed == 7:
                        self.assertEqual(len(broker.submits), 3)
                        self.assertLessEqual((broker.submits[-1][0] - at) / 1e9, 1.0)
                self.assertGreaterEqual(monotonic() - started, 7.0)
                self.assertEqual(app.orders()[-1], (50, 'Sell', 4, adverse - 1))
            finally:
                broker.block_accounts = False
                broker.account_release.set()
                account.result(timeout=5)
        self.assertEqual(len(broker.polls), before)
        broker.fill_working()
        app.query()
        app.trade()
        assert_flat(self, app)

    def test_a3_fresh_prices_do_not_authorize_an_exit_with_31_second_old_account_facts(self):
        app, adverse = holding(self)
        before = len(app.broker.polls)
        app.clock.value += timedelta(seconds=31)
        app.tick(adverse)
        app.trade()
        self.assertEqual(app.engine.quotes[app.spec.instrument_id].source_at, app.clock.now())
        self.assertEqual(len(app.broker.polls), before)
        self.assertEqual(app.broker.requests, 2)
        self.assertEqual(app.broker.net(), 4)
        self.assertEqual([p.quantity for p in app.engine.state.positions if p.quantity], [4])


if __name__ == '__main__':
    unittest.main()
