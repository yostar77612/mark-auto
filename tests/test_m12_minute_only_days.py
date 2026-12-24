"""An account with minute strategies only must be able to start its second day (M12-D).

The first day is traded and closed through the public pump, the second is prepared and confirmed by the owner. The native SDK
is an offline double.
"""

from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import test_ds18_engine as ds18
import test_m2_daily_runtime as daily
from test_m12_preparation import failed
from test_trading_application import failing_append
from quantlab.trading.application import automatic, daily_closes, daily_execution, daily_retention
from quantlab.trading.application.context import Catalog
from quantlab.trading.application.contracts import UiAction, UiCommand
from quantlab.trading.application.errors import ERROR_TABLE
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

    def rest_of_day(self, *, after=5, price=D('20'), quote_age=1, untraded=0):
        """Every minute after the first ones, and the pumps around the close of both markets."""
        fixture, session = self.fixture, self.fixture.session()
        bars = [row for row in fixture.minutes(price=price) if row.start >= session.opens_at + timedelta(minutes=after)]
        bars = bars[: len(bars) - untraded]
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
                    self.assert_stopped(host, 'close_missing')

    def test_a_new_calendar_version_makes_the_old_close_unusable(self):
        host = StockHost(self.addCleanup, entry_below=D('19'))
        host.trade(5, D('20'))
        host.rest_of_day()
        host.engine.calendar = replace(host.engine.calendar, version='another-version')
        self.assert_stopped(host, 'close_calendar_changed')

    def test_a_fill_that_arrives_after_the_close_was_sealed_withdraws_it(self):
        host = StockHost(self.addCleanup)
        host.trade(5, D('20'))
        host.rest_of_day()
        order = host.engine.state.orders[-1]
        changed = tuple(replace(row, costs=row.costs + 1) if row is order else row for row in host.engine.state.orders)
        host.engine._persist('fixture_late_cost', replace(host.engine.state, orders=changed))
        self.assert_stopped(host, 'close_withdrawn')

    def test_a_fee_changed_after_the_close_withdraws_it_for_good_and_the_screen_admits_it(self):
        host = StockHost(self.addCleanup, entry_below=D('19'))
        host.trade(5, D('20'))
        host.rest_of_day()
        host.pump()  # the sealed day is proven once; only the fee changes after that
        host.engine.fees = replace(host.engine.fees, minimum_fee=host.engine.fees.minimum_fee + 1)
        host.pump()
        self.assertIn('daily_close_unverified', host.engine.state.issues)
        self.assert_stopped(host, 'close_withdrawn')
        self.assertIn('沒有解除方法', ERROR_TABLE['close_withdrawn'].action)

    def test_the_real_shape_of_a_stock_close_leaves_a_held_position_without_a_baseline(self):
        """Nobody trades from 13:25 until the closing auction at 13:30. The rule wants every minute, so nothing is sealed."""
        host = StockHost(self.addCleanup)
        self.assertEqual(host.trade(5, D('20')), 1)
        host.rest_of_day(untraded=5)
        self.assertEqual(set(host.closes()), {'future-alias'}, 'the flat account is sealed, but one missing account stops both')
        self.assert_stopped(host)
        self.assertIn('最後 5 分鐘', ERROR_TABLE['close_missing_position'].explanation)

    def test_a_contract_that_joins_the_catalogue_overnight_costs_the_next_day(self):
        host = StockHost(self.addCleanup, entry_below=D('19'))
        host.trade(5, D('20'))
        host.rest_of_day()
        front = host.fixture.case.spec
        joined = replace(front, instrument_id='TMF:202612', delivery_month='202612', expiry=front.expiry + timedelta(days=28))
        host.engine.catalog = Catalog((*host.engine.catalog.instruments, joined))
        host.engine.quotes[joined.instrument_id] = replace(host.engine.quotes[front.instrument_id], instrument_id=joined.instrument_id)
        self.assert_stopped(host, 'close_calendar_changed')

    def test_a_last_minute_that_comes_after_the_close_still_completes_the_day(self):
        host = StockHost(self.addCleanup)
        self.assertEqual(host.trade(5, D('20')), 1)
        close = host.fixture.session().closes_at
        minutes = [row for row in host.fixture.minutes() if row.start >= host.fixture.session().opens_at + timedelta(minutes=5)]
        automatic.remember_bars(host.engine, tuple(minutes[:-1]))
        host.fixture.refresh(close - timedelta(seconds=1))
        host.fixture.adopt(close + timedelta(seconds=1))
        host.pump()
        self.assertNotIn('stock-alias', host.closes())
        host.pump(minutes[-1:])
        self.assertIn('stock-alias', host.closes())

    def test_a_selected_account_without_a_book_leaves_every_account_without_a_close(self):
        host = StockHost(self.addCleanup, entry_below=D('19'))
        host.trade(5, D('20'))
        books = host.engine.state.manual_books
        host.engine._persist('fixture_no_book', replace(host.engine.state, manual_books=tuple(row for row in books if row.account_ref != 'future-alias')))
        host.rest_of_day()
        self.assertEqual(host.closes(), {})
        host.next_morning()
        self.assertEqual(failed(host.prepare())['baseline'], 'close_needs_every_book')

    def test_the_closes_are_observed_once_in_a_round_and_after_the_exits(self):
        host = StockHost(self.addCleanup)
        host.trade(5, D('20'))
        host.fixture.refresh(host.fixture.session().closes_at + timedelta(seconds=1))
        order, exits, observe = [], automatic.pump_automatic, daily_execution.observe_closes
        for bar in host.bars(host.fixture.session().closes_at):
            host.bundle.market_terminal.on_bars(bar.instrument_id, (bar,), host.clock.now(), host.day)
        self.assertEqual(len(host.bundle.automatic_runtime.queue), 5)
        with (
            patch.object(automatic, 'pump_automatic', lambda engine: (order.append('exits'), exits(engine))),
            patch.object(daily_execution, 'observe_closes', lambda engine, bars: (order.append('closes'), observe(engine, bars))),
        ):
            host.pump()
        self.assertEqual(order, ['exits', 'closes'])

    def test_a_sealed_day_is_only_proven_again_when_the_ledger_changes(self):
        host = StockHost(self.addCleanup, entry_below=D('19'))
        host.trade(5, D('20'))
        host.rest_of_day()
        with patch.object(daily_retention, 'compact_daily_projection', side_effect=daily_retention.compact_daily_projection) as proof:
            host.pump()
            proof.reset_mock()
            for _ in range(20):
                host.pump()
            self.assertEqual(proof.call_count, 0)
            state = host.engine.state
            late = tuple(replace(row, costs=row.costs + 1) for row in state.orders)
            host.engine._persist('fixture_late_cost', replace(state, orders=late))
            host.pump()
            self.assertGreaterEqual(proof.call_count, 1)
        self.assertIn('daily_close_unverified', host.engine.state.issues)

    def test_every_record_the_closes_are_proven_from_asks_for_a_new_proof(self):
        host = StockHost(self.addCleanup)
        host.trade(5, D('20'))
        host.rest_of_day()
        host.pump()
        engine, state = host.engine, host.engine.state

        def anew(value):
            return tuple(list(value))  # equal, but another object, as every change of the ledger leaves one

        # The proof looks at identities, so an empty tuple, which Python shares, gets a row nobody can confuse with the old one.
        def changed(name):
            rows = getattr(state, name)
            return lambda: setattr(engine, 'state', replace(state, **{name: anew(rows) if rows else (None,)}))

        ledger = ('orders', 'positions', 'strategies', 'daily_account_closes', 'daily_close_archives', 'daily_closing_quotes')
        intents = replace(state.automatic, daily=replace(state.automatic.daily, intents=(None,)))
        changes = {name: changed(name) for name in ledger}
        changes['intents'] = lambda: setattr(engine, 'state', replace(state, automatic=intents))
        changes['trading_day'] = lambda: setattr(engine, 'state', replace(state, trading_day=state.trading_day + timedelta(days=1)))
        for name in ('fees', 'catalog', 'calendar'):
            changes[name] = lambda name=name: setattr(engine, name, replace(getattr(engine, name)))
        self.assertTrue(state.positions and state.orders and state.daily_closing_quotes, 'the day has something to prove')
        for name, change in changes.items():
            with self.subTest(name), patch.object(daily_retention, 'compact_daily_state') as proof:
                engine.state = state
                daily_closes._compact(engine)
                proof.reset_mock()
                daily_closes._compact(engine)
                self.assertEqual(proof.call_count, 0)
                change()
                daily_closes._compact(engine)
                self.assertEqual(proof.call_count, 1)

    def assert_stopped(self, host, reason='close_missing_position'):
        placed = host.fixture.placed()
        host.next_morning()
        view = host.prepare()
        self.assertFalse(view.ready)
        self.assertEqual(failed(view)['baseline'], reason)
        self.assertIn(reason, ERROR_TABLE)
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

    def unsent_exit_without_a_baseline(self):
        case = ds18.Ds18UnsentForcedExitTests()
        self.addCleanup(case.doCleanups)
        case.setUp()
        case.engine._persist('fixture', replace(case.engine.state, account_daily_baselines=()))
        return case

    def test_a_missing_close_alone_does_not_keep_an_unsent_exit_from_being_settled(self):
        """Only before the first round has written the missing baseline into the ledger as an issue."""
        case = self.unsent_exit_without_a_baseline()
        with self.assertRaises(DomainError) as refused:
            automatic.reconcile_automatic(case.engine)
        self.assertEqual(refused.exception.code, 'daily_close_unverified')
        self.assertIs(case.attempt().status, OrderStatus.REJECTED)

    def test_after_a_round_the_missing_baseline_is_an_issue_and_the_exit_stays_unknown(self):
        """What happens in the running program: the proof needs a ledger without open issues, and that rule stays."""
        case = self.unsent_exit_without_a_baseline()
        automatic.pump_automatic(case.engine)
        self.assertIn('account_daily_baseline_required', case.engine.state.issues)
        placed = case.fx.base.placed()
        with self.assertRaises(DomainError) as refused:
            automatic.reconcile_automatic(case.engine)
        self.assertEqual(refused.exception.code, 'reconciliation_required')
        self.assertIs(case.attempt().status, OrderStatus.UNKNOWN)
        self.assertEqual(case.fx.base.placed(), placed)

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
