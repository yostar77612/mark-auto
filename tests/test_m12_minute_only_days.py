"""An account with minute strategies only must be able to start its second day (M12-D).

The first day is traded and closed through the public pump, the second is prepared and confirmed by the owner. The native SDK
is an offline double.
"""

from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace
import unittest

import test_ds18_engine as ds18
import test_m2_daily_runtime as daily
from test_m12_preparation import failed
from test_trading_application import failing_append
from quantlab.trading.application import automatic, daily_execution
from quantlab.trading.application.contracts import UiAction, UiCommand
from quantlab.trading.application.preparation_contracts import PreparationConfirm
from quantlab.trading.application.preflight import record_preflight
from quantlab.trading.domain.automatic_calendar import calendar_for_instrument
from quantlab.trading.domain.models import Environment, OrderStatus, Side
from quantlab.trading.domain.validation import DomainError
from quantlab.trading.runtime.preflight import sinopac_preflight_facts

D = Decimal
SIM = Environment.BROKER_SIMULATION


class Host:
    """What both books share: the real pump, the close of a day and the owner's two commands."""

    def pump(self, bars=()):
        if bars:
            self.bundle.market_terminal.tape.append((bars[0].instrument_id, tuple(bars), self.clock.now()))
            self.bundle.poll_market()
        self.bundle.pump()

    def send(self, action, form=None):
        command = UiCommand(action, self.engine.state.version + self.bundle.version_offset, environment=SIM, preparation=form)
        return self.bundle.execute(command)

    def prepare(self):
        receipt = self.send(UiAction.PREPARE_AUTOMATIC)
        assert receipt.accepted, receipt
        return receipt.preparation

    def confirm(self, view):
        return self.send(UiAction.CONFIRM_AUTOMATIC, PreparationConfirm(view.token, True))

    def prepare_and_confirm(self, test):
        view = self.prepare()
        if view.ready:
            receipt = self.confirm(view)
            test.assertTrue(receipt.accepted, receipt)
            test.assertFalse(self.engine.state.automatic.auto_paused)
        return failed(view)

    def closes(self):
        return {row.account_ref: row for row in self.engine.state.daily_account_closes}


class StockHost(Host):
    """A 5 minute stock strategy that buys at once, or below a price."""

    def __init__(self, add_cleanup, *, entry_below=None):
        self.fixture = daily.native.DailyNativeFixture(add_cleanup)
        self.bundle = daily.public_bundle(self.fixture)
        self.engine, self.clock = self.fixture.engine, self.fixture.clock
        self.fixture.deploy(interval='5m', entry_below=entry_below, exit_below=D('10'))
        self.fixture.start()
        self.day = self.engine.state.trading_day

    def bars(self, end, price=D('20'), minutes=5, day=None):
        rows = self.fixture.minutes(day=day or self.day, price=price)
        return tuple(row for row in rows if end - timedelta(minutes=minutes) <= row.start < end)

    def trade(self, minute, price, day=None):
        """The five minutes that end `minute` minutes after the opening, and the fill of what they caused."""
        fixture = self.fixture
        end = fixture.session(day or self.day).opens_at + timedelta(minutes=minute)
        fixture.refresh(end, stock_price=price)
        before = fixture.placed()
        self.pump(self.bars(end, price, day=day))
        if fixture.placed() > before:
            order = self.engine.state.orders[-1]
            fixture.case.native.fill(fixture.case.native.trades[-1], order.plan.quantity // 1000, order.plan.limit_price)
            fixture.adopt(end + timedelta(seconds=1))
        return fixture.placed() - before

    def rest_of_day(self, *, after=5, price=D('20'), quote_age=1):
        """Every minute after the first ones, and the pumps around the close of both markets."""
        fixture, session = self.fixture, self.fixture.session()
        bars = [row for row in fixture.minutes(price=price) if row.start >= session.opens_at + timedelta(minutes=after)]
        automatic.remember_bars(self.engine, tuple(bars[:-1]))
        fixture.refresh(session.closes_at - timedelta(seconds=quote_age), stock_price=price)
        self.clock.value = session.closes_at
        self.pump(bars[-1:])
        fixture.adopt(session.closes_at + timedelta(seconds=1))
        self.pump()
        self.after_all_closes()

    def _stale(self):
        quote = self.engine.quotes[self.fixture.spec.instrument_id]
        return (self.clock.now() - quote.received_at).total_seconds() > 30

    def after_all_closes(self):
        last = max(self.fixture.session(spec=spec).closes_at for spec in self.engine.catalog.instruments)
        self.fixture.adopt(last + timedelta(seconds=2))
        self.pump()

    def next_morning(self, minute=1, price=D('20')):
        self.day = self.fixture.next_session().trade_date
        self.fixture.refresh(self.fixture.next_session().opens_at + timedelta(minutes=minute), stock_price=price)
        self.pump()


class Ds18Host(Host):
    def __init__(self, add_cleanup):
        case = ds18.Ds18IntradayExecutionTests()
        add_cleanup(case.doCleanups)
        self.case, self.fx = case, None
        self.fx, self.record, self.day = case._setup_active_ds18()
        self.engine, self.clock = self.fx.engine, self.fx.clock
        self.bundle = daily.public_bundle(SimpleNamespace(bundle=self.fx.bundle, engine=self.engine, case=self.fx.case))

    def session(self, day=None):
        return calendar_for_instrument(self.engine.calendar, self.fx.front_spec).day_session(day or self.day)

    def at(self, moment, price=D('20120')):
        for reference, row in tuple(self.fx.case.adapter.capabilities.items()):
            self.fx.case.adapter.capabilities[reference] = replace(row, checked_at=moment, expires_at=moment + timedelta(hours=8))
        self.fx.set_time(moment, price=price)

    def morning(self, day=None):
        """The minutes that make DS18 buy, fed as they would arrive after a start before the opening."""
        day = day or self.day
        opens = self.session(day).opens_at
        bars = ds18._ds18_day_bars(self.fx.front_spec.instrument_id, day, up_to_min=45)
        self.at(opens + timedelta(minutes=46))
        self.pump(bars)
        return ds18._ds18_orders(self.fx, self.record, reduce_only=False)

    def fill(self, order, price):
        ds18._fill_order(self.fx, order.order_id, order.plan.quantity, price)
        self.at(self.clock.now() + timedelta(seconds=5))


class MinuteOnlyDaysTests(unittest.TestCase):
    def test_a_stock_strategy_of_five_minutes_enters_on_the_second_day(self):
        """Cash stock cannot be sold on the day it was bought, so the first day ends flat without a signal."""
        host = StockHost(self.addCleanup, entry_below=D('19'))
        self.assertEqual(host.trade(5, D('20')), 0)
        host.rest_of_day()
        self.assertEqual({row.net_pnl for row in host.closes().values()}, {D('0')})
        host.next_morning()
        self.assertEqual(host.prepare_and_confirm(self), {})
        self.assertEqual(host.trade(10, D('18.5'), host.day), 1, host.engine.state.automatic)
        self.assertFalse(host.engine.state.orders[-1].plan.reduce_only)

    def test_a_position_held_overnight_is_valued_at_the_verified_close(self):
        host = StockHost(self.addCleanup)
        self.assertEqual(host.trade(5, D('20')), 1)
        host.rest_of_day(price=D('21'))
        close = host.closes()['stock-alias']
        self.assertEqual(close.closing_quote_refs, (host.fixture.spec.instrument_id,))
        self.assertGreater(close.net_pnl, D('0'))
        host.next_morning(price=D('21'))
        self.assertEqual(host.prepare_and_confirm(self), {})
        baseline = next(row for row in host.engine.state.account_daily_baselines if row.account_ref == 'stock-alias')
        self.assertEqual((baseline.trade_date, baseline.previous_close_pnl), (host.day, close.net_pnl))

    def test_missing_evidence_keeps_the_second_day_stopped(self):
        """Nothing is guessed: without the proof of yesterday's close there is no baseline and no resume."""

        def one_minute_missing(host):
            host.rest_of_day(after=6)

        def quote_too_old(host):
            host.rest_of_day(quote_age=11)

        def engine_off_at_the_close(host):
            pass

        for spoil in (one_minute_missing, quote_too_old, engine_off_at_the_close):
            with self.subTest(spoil.__name__):
                host = StockHost(self.addCleanup)
                host.trade(5, D('20'))
                spoil(host)
                self.assertNotIn('stock-alias', host.closes())
                self.assert_stopped(host)

    def test_an_engine_that_was_off_at_the_close_seals_a_flat_day_only_on_that_day(self):
        for evening in (True, False):
            with self.subTest(evening=evening):
                host = StockHost(self.addCleanup, entry_below=D('19'))
                host.trade(5, D('20'))
                if evening:
                    host.after_all_closes()
                self.assertEqual(bool(host.closes()), evening)
                if evening:
                    host.next_morning()
                    self.assertEqual(host.prepare_and_confirm(self), {})
                else:
                    self.assert_stopped(host)

    def test_a_new_calendar_version_makes_the_old_close_unusable(self):
        host = StockHost(self.addCleanup, entry_below=D('19'))
        host.trade(5, D('20'))
        host.rest_of_day()
        host.engine.calendar = replace(host.engine.calendar, version='another-version')
        self.assert_stopped(host)

    def test_a_fill_that_arrives_after_the_close_was_sealed_withdraws_it(self):
        host = StockHost(self.addCleanup)
        host.trade(5, D('20'))
        host.rest_of_day()
        order = host.engine.state.orders[-1]
        changed = tuple(replace(row, costs=row.costs + 1) if row is order else row for row in host.engine.state.orders)
        host.engine._persist('fixture_late_cost', replace(host.engine.state, orders=changed))
        self.assert_stopped(host)

    def assert_stopped(self, host):
        placed = host.fixture.placed()
        host.next_morning()
        view = host.prepare()
        self.assertFalse(view.ready)
        self.assertEqual(failed(view)['baseline'], 'account_daily_baseline_required')
        self.assertEqual(failed(view)['reconciliation'], 'daily_close_unverified')
        self.assertFalse(host.confirm(view).accepted)
        self.assertFalse(host.send(UiAction.AUTO_RESUME).accepted)
        state = host.engine.state
        self.assertTrue(state.stopped and state.automatic.auto_paused)
        self.assertFalse(any(row.trade_date == state.trading_day for row in state.account_daily_baselines))
        self.assertEqual(host.fixture.placed(), placed)

    def test_nothing_is_written_during_the_session_or_twice_after_it(self):
        host = StockHost(self.addCleanup, entry_below=D('19'))
        host.trade(5, D('20'))
        version = host.engine.state.version
        host.pump()
        self.assertEqual(host.engine.state.version, version)
        host.rest_of_day()
        version = host.engine.state.version
        for _ in range(3):
            host.pump()
        self.assertEqual(host.engine.state.version, version)

    def test_a_ledger_without_strategies_gets_no_event_and_no_new_lock(self):
        """The ledger of the owner today, and one with virtual books for manual orders only."""
        for books in (False, True):
            with self.subTest(books=books):
                fixture = daily.native.DailyNativeFixture(self.addCleanup)
                bundle = daily.public_bundle(fixture)
                engine = fixture.engine
                if not books:
                    engine._persist('fixture', replace(engine.state, manual_books=(), orders=(), manual_requests=()))
                last = max(fixture.session(spec=spec).closes_at for spec in engine.catalog.instruments)
                fixture.clock.value = last + timedelta(seconds=2)
                state = engine.state
                self.assertFalse(daily_execution.baseline_due(engine))
                for _ in range(3):
                    bundle.pump()
                self.assertIs(engine.state, state)

    def test_another_account_without_a_book_does_not_make_the_first_day_wait(self):
        host = Ds18Host(self.addCleanup)
        host.engine.gateways = {**host.engine.gateways, 'no-book': host.engine.gateways['future-alias']}
        self.assertFalse(daily_execution.baseline_due(host.engine))

    def test_a_complete_minute_of_an_unhealthy_session_is_kept_and_decides_nothing(self):
        host = StockHost(self.addCleanup, entry_below=D('19'))
        host.trade(5, D('20'))
        host.clock.value += timedelta(minutes=5)
        self.assertTrue(host._stale())
        placed, evaluations = host.fixture.placed(), host.engine.state.automatic.evaluations
        host.pump(host.bars(host.clock.now().replace(second=0), price=D('18')))
        self.assertEqual(len(host.engine.automatic_minute_bars[host.fixture.spec.instrument_id]), 10)
        self.assertTrue(host.engine.state.automatic.auto_paused)
        self.assertEqual((host.fixture.placed(), host.engine.state.automatic.evaluations), (placed, evaluations))

    def test_the_ordinary_resume_also_applies_the_sealed_close(self):
        host = StockHost(self.addCleanup, entry_below=D('19'))
        host.trade(5, D('20'))
        host.rest_of_day()
        host.next_morning()
        for reference in sorted(host.engine.gateways):
            record_preflight(host.engine, reference, sinopac_preflight_facts(host.bundle, reference))
        receipt = host.send(UiAction.AUTO_RESUME)
        self.assertTrue(receipt.accepted, receipt)

    def test_a_close_that_cannot_be_written_is_a_storage_failure(self):
        host = StockHost(self.addCleanup, entry_below=D('19'))
        host.trade(5, D('20'))
        with failing_append(host.engine, 'daily_account_close_sealed'), self.assertRaises(DomainError):
            host.rest_of_day()
        self.assertTrue(host.engine.storage_failed)

    def test_a_baseline_that_cannot_be_written_is_reported_as_a_storage_failure(self):
        host = StockHost(self.addCleanup, entry_below=D('19'))
        host.trade(5, D('20'))
        host.rest_of_day()
        host.next_morning()
        with failing_append(host.engine, 'daily_account_baselines_applied'):
            self.assertEqual(host.send(UiAction.AUTO_RECONCILE).code, 'journal_failed')
        self.assertTrue(host.engine.storage_failed)

    def test_a_missing_close_does_not_keep_an_unsent_exit_from_being_settled(self):
        case = ds18.Ds18UnsentForcedExitTests()
        self.addCleanup(case.doCleanups)
        case.setUp()
        engine = case.engine
        engine._persist('fixture', replace(engine.state, account_daily_baselines=()))
        with self.assertRaises(DomainError) as refused:
            automatic.reconcile_automatic(engine)
        self.assertEqual(refused.exception.code, 'daily_close_unverified')
        self.assertIs(case.attempt().status, OrderStatus.REJECTED)

    def test_ds18_trades_on_the_second_day(self):
        host = Ds18Host(self.addCleanup)
        (entry,) = host.morning()
        host.fill(entry, D('20121'))
        session = host.session()
        host.at(session.closes_at - timedelta(minutes=9))
        host.pump()
        (closing,) = ds18._ds18_orders(host.fx, host.record, reduce_only=True)
        host.fill(closing, D('20120'))
        self.assertFalse(any(row.quantity for row in host.engine.state.positions))
        host.at(session.closes_at + timedelta(seconds=2))
        host.pump()
        self.assertEqual(set(host.closes()), set(host.engine.gateways))

        calendar = calendar_for_instrument(host.engine.calendar, host.fx.front_spec)
        host.day = calendar.advance(host.day, 1)
        host.at(host.session().opens_at + timedelta(minutes=20))
        host.pump()
        view = host.prepare()
        self.assertEqual(failed(view), {})
        self.assertTrue(host.confirm(view).accepted)
        orders = host.morning()
        self.assertEqual(len(orders), 2, host.engine.state.automatic)
        self.assertIs(orders[-1].plan.side, Side.BUY)


if __name__ == '__main__':
    unittest.main()
