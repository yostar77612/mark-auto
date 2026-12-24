"""The minutes that arrive before the owner has resumed the day (M12-D). Real pump and engine, an offline double of the SDK."""

from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
import unittest

import test_ds18_engine as ds18
import test_m2_daily_runtime as daily
from test_m12_minute_only_days import Ds18Host, StockHost
from quantlab.trading.application import automatic
from quantlab.trading.application.contracts import UiAction
from quantlab.trading.application.errors import ERROR_TABLE


class MorningStartTests(unittest.TestCase):
    def setUp(self):
        self.host = Ds18Host(self.addCleanup)
        automatic.pause_automatic(self.host.engine, 'program_restarted')
        self.host.engine.quotes.clear()  # the fixture was built in the middle of the morning
        self.host.clock.value = self.host.session().opens_at

    def minutes(self, first, last):
        rows = ds18._ds18_day_bars(self.host.fx.front_spec.instrument_id, self.host.day, up_to_min=last)
        return tuple(rows[first:])

    def deliver(self, first, last, *, healthy=True):
        """One minute at a time, as the stream finishes them; the account facts are missing while it is not healthy."""
        host = self.host
        for bar in self.minutes(first, last):
            host.at(max(bar.end, host.clock.now() + timedelta(seconds=1)))
            host.bundle.manual_runtime.error = '' if healthy else 'manual_account_observation_required'
            host.pump((bar,))

    def resume(self):
        self.host.bundle.manual_runtime.error = ''
        receipt = self.host.send(UiAction.AUTO_RESUME)
        self.assertTrue(receipt.accepted, receipt)

    def entries(self):
        return ds18._ds18_orders(self.host.fx, self.host.record, reduce_only=False)

    def signal(self):
        return self.host.engine.strategy(f'{self.host.record.strategy_id}:{self.host.record.version}').recent_signal

    def test_the_first_signal_after_the_resume_is_the_one_of_the_whole_morning(self):
        self.deliver(0, 20, healthy=False)
        self.assertEqual((self.entries(), self.host.engine.state.automatic.evaluations), ([], ()))
        self.resume()
        self.deliver(21, 45)
        (entry,) = self.entries()
        self.assertEqual(entry.plan.decision_at, self.host.clock.now())
        self.assertNotEqual(self.signal(), 'research_model_session_incomplete')

    def test_a_signal_from_before_the_resume_is_never_made_up_for(self):
        self.deliver(0, 45, healthy=False)
        self.resume()
        self.host.pump(self.minutes(0, 45))
        self.deliver(46, 50)
        self.assertEqual(self.entries(), [])

    def test_a_minute_that_never_came_refuses_the_entries_of_the_day(self):
        self.deliver(0, 9, healthy=False)
        self.deliver(11, 20, healthy=False)
        self.resume()
        self.deliver(21, 45)
        self.assertEqual(self.entries(), [])
        self.assertEqual(self.signal(), 'research_model_session_incomplete')
        self.assertFalse(self.host.engine.state.automatic.auto_paused, 'the exits of a rule go on')

    def test_a_book_with_a_daily_strategy_keeps_them_too(self):
        fixture = daily.native.DailyNativeFixture(self.addCleanup)
        bundle = daily.public_bundle(fixture)
        fixture.deploy()
        bar = fixture.minutes(spec=fixture.case.spec)[0]
        fixture.refresh(bar.end + timedelta(minutes=20))
        bundle.manual_runtime.error = 'manual_account_observation_required'
        bundle.market_terminal.tape.append((bar.instrument_id, (bar,), fixture.clock.now()))
        bundle.poll_market()
        bundle.pump()
        self.assertEqual(fixture.engine.automatic_minute_bars[bar.instrument_id], (bar,))


class PositionAfterALoginTests(unittest.TestCase):
    """The test order of a new login shares the risk limits of every order; an open position may use them up."""

    def setUp(self):
        self.host = StockHost(self.addCleanup)
        self.assertEqual(self.host.trade(5, Decimal('20')), 1)
        automatic.pause_automatic(self.host.engine, 'program_restarted')
        state = self.host.engine.state
        requests = tuple(replace(row, scope=replace(row.scope, connection_generation='former-login')) for row in state.manual_requests)
        self.host.engine._persist('fixture_new_login', replace(state, manual_requests=requests))

    def permission(self):
        view = self.host.prepare()
        return next(row for row in view.items if row.key == 'permission')

    def test_the_preparation_says_what_still_happens_to_the_position_and_what_to_do(self):
        row = self.permission()
        self.assertEqual((row.state, row.code), ('UNKNOWN', 'preflight_permission_position'))
        text = ERROR_TABLE[row.code]
        for word in ('停損', '強制平倉', '訊號', '測試委託'):
            self.assertIn(word, text.explanation + text.action)
        self.assertTrue(text.action.startswith('先做測試委託'), 'a small position leaves room for it; waiting is only for a refused one')
        state = self.host.engine.state
        self.host.engine._persist('fixture_closed', replace(state, positions=tuple(replace(lot, quantity=0) for lot in state.positions)))
        self.host.engine.manual_observations = {key: replace(row, positions=()) for key, row in self.host.engine.manual_observations.items()}
        self.assertEqual(self.permission().code, 'preflight_permission')

    def test_the_stop_of_the_position_does_not_need_the_test_order(self):
        host = Ds18Host(self.addCleanup)
        (entry,) = host.morning()
        host.fill(entry, Decimal('20121'))
        state = host.engine.state
        requests = tuple(replace(row, scope=replace(row.scope, connection_generation='former-login')) for row in state.manual_requests)
        automatic.pause_automatic(host.engine, 'program_restarted')
        host.engine._persist('fixture_new_login', replace(host.engine.state, manual_requests=requests))
        host.at(host.clock.now() + timedelta(seconds=30), price=entry.plan.stop_price - 20)
        host.pump()
        (closing,) = ds18._ds18_orders(host.fx, host.record, reduce_only=True)
        self.assertEqual(closing.plan.exit_lot_id, entry.order_id)
        self.assertIn('preflight_permission', host.engine.state.automatic.reasons)


if __name__ == '__main__':
    unittest.main()
