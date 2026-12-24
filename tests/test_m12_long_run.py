"""An application left open for weeks: the display hands over every retained minute with each trade (M12-D)."""

from dataclasses import replace
from datetime import timedelta
import unittest
from unittest.mock import patch

import test_m2_daily_runtime as daily
from quantlab.trading.runtime.automatic import MAX_BATCH_BARS
from quantlab.trading.runtime import daily_automatic


class LongRunTests(unittest.TestCase):
    """The real queue and engine; the display is a tape that retains thirty days, as the market terminal does."""

    def setUp(self):
        self.fixture = daily.native.DailyNativeFixture(self.addCleanup)
        self.bundle = daily.public_bundle(self.fixture)
        self.fixture.deploy(interval='5m')
        self.fixture.start()
        self.runtime, self.engine = self.bundle.automatic_runtime, self.engine_of()
        self.terminal = self.bundle.market_terminal
        self.key = self.fixture.spec.instrument_id
        today = self.fixture.minutes()
        former = [row.trade_date for row in self.fixture.engine.calendar.sessions if row.trade_date < today[0].trade_date][-20:]
        self.retained = tuple(bar for day in former for bar in self.fixture.minutes(day=day))
        self.today = today

    def engine_of(self):
        return self.fixture.engine

    def trade(self, count):
        """The `count` first minutes of today are complete; every trade carries them and all that is retained."""
        now = self.today[count - 1].end
        self.fixture.refresh(max(now, self.fixture.clock.now() + timedelta(seconds=1)))
        self.live = (*self.retained, *self.today[:count])
        self.terminal.on_tick(object(), (*self.live, replace(self.today[count], final=False)))

    def cached(self):
        return getattr(self.engine, 'automatic_minute_bars', {}).get(self.key, ())

    def test_weeks_of_retained_minutes_do_not_stop_the_run_and_the_day_is_still_complete(self):
        self.assertGreater(len(self.retained), MAX_BATCH_BARS)
        for count in range(1, 12):
            for _ in range(3):
                self.trade(count)
            self.bundle.pump()
            self.assertFalse(self.engine.state.automatic.auto_paused, self.engine.state.automatic.reasons)
        self.assertEqual(self.cached(), self.today[:11])
        self.assertTrue(self.engine.state.automatic.evaluations)

    def test_a_minute_is_queued_once_however_many_trades_carry_it(self):
        self.trade(1)
        self.assertEqual(len(self.runtime.queue), 1)
        for _ in range(50):
            self.trade(1)
        self.assertEqual(len(self.runtime.queue), 1)
        self.trade(2)
        self.assertEqual([len(batch[-1]) for batch in self.runtime.queue][1:], [1])

    def test_a_minute_delivered_again_with_other_content_is_still_a_conflict(self):
        self.trade(2)
        self.bundle.pump()
        corrected = replace(self.today[1], close=self.today[1].close + 1)
        for _ in range(3):
            self.terminal.on_tick(object(), (*self.live, corrected))
        self.assertEqual(len(self.runtime.queue), 1)
        self.bundle.pump()
        self.assertEqual(self.cached(), (*self.today[:2], corrected))

    def test_a_new_connection_gets_the_minutes_of_the_day_again(self):
        self.trade(3)
        self.bundle.pump()
        base, manual = self.fixture.base, self.bundle.manual_runtime
        base.owner_view = replace(base.owner_view, revision=base.owner_view.revision + 1)
        manual.stamp = (base.owner_view.generation, base.owner_view.revision, *manual.stamp[2:])
        self.engine.automatic_minute_bars = {}
        self.trade(3)
        self.bundle.pump()
        self.assertEqual(self.cached(), self.today[:3])

    def test_a_minute_of_the_next_trade_date_does_not_hide_the_day_of_the_ledger(self):
        self.trade(3)
        self.runtime.queue.clear()
        self.runtime._deliver_again()
        tomorrow = self.fixture.minutes(day=self.fixture.next_session().trade_date)[0]
        self.terminal.on_tick(object(), (*self.live, tomorrow))
        self.bundle.pump()
        self.assertEqual(self.cached(), self.today[:3])

    def test_a_real_overflow_still_stops_and_the_lost_minutes_come_again(self):
        self.trade(1)
        self.bundle.pump()
        with patch('quantlab.trading.runtime.automatic.MAX_QUEUED_BATCHES', 1):
            self.trade(2)
            self.trade(3)
        self.bundle.pump()
        self.assertIn('automatic_market_gap', self.engine.state.automatic.reasons)
        self.assertEqual(self.cached(), self.today[:1])
        self.trade(3)
        self.bundle.pump()
        self.assertEqual(self.cached(), self.today[:3])

    def test_minutes_of_a_former_owner_stop_the_run_and_come_again(self):
        self.trade(2)
        batch = self.runtime.queue.popleft()
        self.runtime.queue.append((*batch[:2], ('former',), batch[3]))
        self.bundle.pump()
        self.assertIn('automatic_market_gap', self.engine.state.automatic.reasons)
        self.trade(2)
        self.bundle.pump()
        self.assertEqual(self.cached(), self.today[:2])

    def test_a_round_in_which_nothing_could_be_decided_is_made_up_for_without_another_trade(self):
        self.trade(5)
        placed = self.fixture.placed()
        with patch('quantlab.trading.application.daily_execution.records', return_value=(1,)):
            with patch.object(daily_automatic, 'route_daily', return_value=False):
                self.bundle.pump()
                self.bundle.pump()
            self.assertEqual((len(self.runtime.queue), self.fixture.placed()), (0, placed))
            with patch.object(daily_automatic, 'route_daily', return_value=True):
                self.bundle.pump()
                self.assertEqual(self.fixture.placed(), placed + 1)
                self.bundle.pump()
        self.assertEqual(self.fixture.placed(), placed + 1)


if __name__ == '__main__':
    unittest.main()
