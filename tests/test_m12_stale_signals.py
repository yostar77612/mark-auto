"""A signal that is judged too late is never bought, and no minute is lost before a strategy can take it (M12-D)."""

from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal
import unittest

import test_ds18_engine as ds18
import test_m2_daily_runtime as daily
from test_m12_minute_only_days import Ds18Host
from quantlab.trading.application.context import Catalog

D = Decimal
FIVE = timedelta(minutes=5)


class LateMorningTests(unittest.TestCase):
    """A daily stock and a five minute future share the book; the program stays open overnight and the run is preserved."""

    def setUp(self):
        case = daily.DailyRuntimeTests()
        self.addCleanup(case.doCleanups)
        case.setUp()
        self.fixture, self.bundle = case.fixture, case.bundle
        self.fixture.deploy()
        self.record = case.deploy_future_with_normal_five_minute_exit()
        self.fixture.start()
        self.engine, self.future = self.fixture.engine, self.fixture.case.spec
        self.terminal = self.bundle.market_terminal

    def overnight(self):
        fixture = self.fixture
        fixture.close()
        fixture.close_other_accounts()
        fixture.clock.value += timedelta(hours=8)
        self.bundle.pump()
        self.day = fixture.next_session().trade_date
        self.assertTrue(self.engine.state.automatic.daily.waiting_session)
        self.assertFalse(self.engine.state.automatic.auto_paused)
        self.minutes = fixture.minutes(day=self.day, spec=self.future, price=D('25000'))
        self.first = fixture.next_session().opens_at + FIVE  # 09:05, the first bar with the stock market open

    def trade(self, now):
        """One trade of the future; it carries every finished minute of the day."""
        self.fixture.clock.value = now
        self.terminal.on_tick(object(), tuple(bar for bar in self.minutes if bar.end <= now))
        self.bundle.pump()

    def entries(self):
        return [row for row in self.engine.state.orders if row.plan.strategy_id == self.record.strategy_id and not row.plan.reduce_only]

    def wait_without(self, missing, now):
        """Quotes or the account facts of the morning are not there yet."""
        self.fixture.renew_capabilities(now)
        if missing == 'reconciled':
            for spec in self.engine.catalog.instruments:
                self.fixture.quote(spec, now, D('20') if spec.instrument_id == self.fixture.spec.instrument_id else D('25000'))
        else:
            self.fixture.adopt(now)
        self.trade(now)
        self.assertEqual(self.entries(), [])
        self.assertFalse(self.engine.state.automatic.auto_paused, self.engine.state.automatic.reasons)

    def test_the_signal_of_the_first_bar_is_not_bought_minutes_later(self):
        for missing in ('reconciled', 'realtime'):
            with self.subTest(missing):
                if missing == 'realtime':
                    self.setUp()
                self.overnight()
                self.wait_without(missing, self.first + timedelta(seconds=1))
                late = self.first + timedelta(minutes=13, seconds=1)
                self.fixture.refresh(late)
                self.trade(late)
                self.assertFalse(self.engine.state.automatic.daily.waiting_session, self.engine.state.automatic)
                (order,) = self.entries()
                bar = datetime.fromisoformat(order.key.partition(self.future.instrument_id + ':5m:')[2])
                self.assertEqual(bar, self.first + 2 * FIVE, 'only the bar of 09:15')

    def test_the_first_bar_is_bought_when_the_morning_is_ready_a_few_seconds_late(self):
        self.overnight()
        self.wait_without('reconciled', self.first + timedelta(seconds=1))
        ready = self.first + timedelta(seconds=6)
        self.fixture.refresh(ready)
        self.trade(ready)
        self.assertEqual(len(self.entries()), 1, self.engine.state.automatic)

    def test_a_late_bar_still_closes_a_position(self):
        opening = self.fixture.session().opens_at + FIVE
        self.fixture.refresh(opening)
        self.minutes = self.fixture.minutes(spec=self.future, price=D('25000'))
        self.trade(opening)
        (entry,) = self.entries()
        self.fixture.case.native.fill(self.fixture.case.native.trades[-1], 1, D('25000'))
        self.fixture.adopt(opening + timedelta(seconds=1))
        late = opening + 2 * FIVE + timedelta(minutes=1)
        self.minutes = tuple(bar for bar in self.fixture.minutes(spec=self.future, price=D('24998')) if opening <= bar.start < opening + FIVE)
        self.fixture.refresh(late, futures_price=D('24998'))
        self.trade(late)
        closing = [row for row in self.engine.state.orders if row.plan.reduce_only]
        self.assertEqual([row.plan.exit_lot_id for row in closing], [entry.order_id])


class LateModelSignalTests(unittest.TestCase):
    def setUp(self):
        self.host = Ds18Host(self.addCleanup)
        self.end = self.host.session().opens_at + timedelta(minutes=46)
        self.bars = ds18._ds18_day_bars(self.host.fx.front_spec.instrument_id, self.host.day, up_to_min=45)

    def judged_after(self, seconds):
        self.host.at(self.end + timedelta(seconds=seconds))
        self.host.pump(self.bars)
        rows = [row for row in self.host.engine.state.automatic.evaluations if row.cursor.strategy_id == self.host.record.strategy_id]
        self.assertEqual([(row.cursor.bar_end, row.phase) for row in rows], [(self.end, 'COMPLETED')], 'registered in every case')
        self.assertFalse(self.host.engine.state.automatic.auto_paused)
        return ds18._ds18_orders(self.host.fx, self.host.record, reduce_only=False)

    def test_a_signal_of_the_minute_before_is_still_bought(self):
        self.assertEqual(len(self.judged_after(59)), 1)

    def test_a_signal_is_over_when_the_next_minute_has_ended(self):
        self.assertEqual(self.judged_after(60), [])
        self.assertEqual(self.host.engine.state.automatic.intraday_decisions, ())

    def test_a_signal_of_ten_minutes_ago_is_registered_and_not_bought(self):
        self.assertEqual(self.judged_after(11 * 60), [])

    def test_the_holding_time_ends_on_a_late_bar_too(self):
        (entry,) = self.judged_after(1)
        self.host.fill(entry, D('20121'))
        due = self.end + timedelta(minutes=95)
        rows = ds18._ds18_day_bars(self.host.fx.front_spec.instrument_id, self.host.day, up_to_min=140)[46:]
        self.host.at(due + timedelta(minutes=5))
        self.host.pump(rows)
        (closing,) = ds18._ds18_orders(self.host.fx, self.host.record, reduce_only=True)
        self.assertEqual(closing.plan.exit_lot_id, entry.order_id)


class FirstDeliveryTests(unittest.TestCase):
    """The display goes on while there is no strategy, no contract or no ledger day yet that could take its minutes."""

    def setUp(self):
        self.fixture = daily.native.DailyNativeFixture(self.addCleanup)
        self.bundle = daily.public_bundle(self.fixture)
        self.engine, self.key = self.fixture.engine, self.fixture.spec.instrument_id
        self.minutes = self.fixture.minutes()

    def trade(self, count):
        now = self.minutes[count - 1].end
        self.fixture.refresh(max(now, self.fixture.clock.now() + timedelta(seconds=1)))
        self.bundle.market_terminal.on_tick(object(), self.minutes[:count])
        self.bundle.pump()

    def cached(self):
        return getattr(self.engine, 'automatic_minute_bars', {}).get(self.key, ())

    def test_a_strategy_deployed_in_the_session_gets_the_minutes_before_it(self):
        for count in range(1, 8):
            self.trade(count)
        self.assertEqual(self.cached(), ())
        before = self.fixture.placed()
        self.fixture.deploy(interval='5m')
        self.fixture.start()
        for count in range(8, 11):
            self.trade(count)
        self.assertEqual(self.cached(), self.minutes[:10])
        self.assertEqual(self.fixture.placed(), before + 1, self.engine.state.automatic)

    def test_a_contract_that_joins_the_catalogue_gets_the_minutes_before_it(self):
        self.fixture.deploy(interval='5m')
        self.fixture.start()
        whole = self.engine.catalog
        absent = replace(whole.instruments[0], instrument_id='TWSE:9999')
        self.minutes = tuple(replace(bar, instrument_id=absent.instrument_id) for bar in self.minutes)
        self.key = absent.instrument_id
        for count in range(1, 4):
            self.trade(count)
        self.assertEqual(self.cached(), ())
        self.engine.quotes[absent.instrument_id] = replace(self.engine.quotes[self.fixture.spec.instrument_id], instrument_id=absent.instrument_id)
        self.engine.catalog = Catalog((*whole.instruments, absent))
        self.trade(4)
        self.assertEqual(self.cached(), self.minutes[:4])

    def test_minutes_that_come_before_the_ledger_has_changed_its_day_come_again(self):
        self.fixture.deploy(interval='5m')
        self.fixture.start()
        tomorrow = self.fixture.next_session()
        self.minutes = self.fixture.minutes(day=tomorrow.trade_date)
        self.bundle.market_terminal.on_tick(object(), self.minutes[:2])
        self.bundle.pump()
        self.assertEqual(self.cached(), ())
        self.trade(3)
        self.assertEqual(self.engine.state.trading_day, tomorrow.trade_date)
        self.assertEqual(self.cached(), self.minutes[:3])


if __name__ == '__main__':
    unittest.main()
