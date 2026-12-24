"""The facts of the morning are ready seconds after a bar has ended (M12-D). The minutes come from the real producers.

The minutes of a future are composed by pump_futures from the trades of the broker stream, which delivers each of them once.
A display that repeats them would hide that. The native SDK is an offline double.
"""

from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
import json
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import test_ds18_engine as ds18
import test_m2_automatic_runtime as producers
import test_m2_daily_runtime as daily
import test_research_model_strategies as models
from quantlab.trading.application import automatic, daily_execution
from quantlab.trading.application.contracts import StrategyForm
from quantlab.trading.application.preflight import record_preflight
from quantlab.trading.application.workflows import run_research
from quantlab.trading.domain.models import Environment, HoldingKind, Market, OrderStatus, Side
from quantlab.trading.domain.strategy import StrategyParameters
from quantlab.trading.domain.ticks import Tick
from quantlab.trading.domain.validation import DomainError
from quantlab.trading.runtime.preflight import sinopac_preflight_facts

D = Decimal
SIM = Environment.BROKER_SIMULATION
MINUTE = timedelta(minutes=1)
LATE = ('reconciliation', 'quotes', 'store')


class Morning:
    """A book with a daily and a minute strategy, left open overnight; the run is preserved and waits for the session."""

    def __init__(self, add_cleanup, kind):
        self.kind = kind
        self.fixture = fixture = daily.native.DailyNativeFixture(add_cleanup)
        self.bundle = daily.public_bundle(fixture)
        self.runtime, self.engine, self.future = self.bundle.automatic_runtime, fixture.engine, fixture.case.spec
        if kind == 'stock 1m':
            self.spec = fixture.spec
            self.record = fixture.deploy(interval='1m')
            self.declare('daily-future', '1d')
        else:
            self.spec = self.future
            fixture.deploy()
            self.record = self.deploy_ds18() if kind == 'DS18' else self.declare('minute-future', kind[-2:])
        fixture.start()
        fixture.close()
        fixture.close_other_accounts()
        self.day = fixture.next_session().trade_date
        self.ticks = producers.FakeTickQueue()
        self.bundle.manual_runtime.adapter = SimpleNamespace(
            tick_stream=self.ticks,
            connected=True,
            environment=SIM,
            subscriptions={'automatic': (self.future.instrument_id,)},
            subscribed_at={self.future.instrument_id: fixture.clock.now()},
            bindings=fixture.case.adapter.bindings,
        )
        opens = fixture.session(self.day, self.spec).opens_at
        fixture.clock.value = opens - timedelta(minutes=30)
        self.bundle.pump()
        assert self.engine.state.automatic.daily.waiting_session and not self.engine.state.automatic.auto_paused
        # The first signal with every market open.
        self.end = opens + 46 * MINUTE if kind == 'DS18' else fixture.session(self.day).opens_at + (5 if kind == 'future 5m' else 3) * MINUTE
        self.length = 5 * MINUTE if kind == 'future 5m' else MINUTE

    def declare(self, name, interval):
        engine, spec = self.engine, self.future
        definition = {
            'schema_version': 2,
            'strategy_id': name,
            'version': 1,
            'market': spec.market.value,
            'holding_policy': {'kind': HoldingKind.CUSTOM.value, 'min_days': 0, 'max_days': 10, 'night_enabled': False, 'expiry_action': 'EXIT'},
            'bar_interval': interval,
            'direction': 'LONG_ONLY',
            'entry': [{'field': 'close', 'operator': 'GT', 'value': '0' if interval != '1d' else '99999'}],
            'exit': [{'field': 'close', 'operator': 'LT', 'value': '10'}],
            'cost_version': engine.fees.version,
            'risk_ref': engine.risk().policy.version,
        }
        market, holding = spec.market, HoldingKind.CUSTOM
        scope = (name, market, holding, 0, 10, Side.BUY, spec.instrument_id, 'future-alias', SIM)
        form = StrategyForm(*scope, D('40000'), D('.02'), 'STRUCTURED_JSON', draft_json=json.dumps(definition))
        return self.deploy(engine.create_strategy(form, StrategyParameters(interval, D('.001'), D('40000'))), engine.history[spec.instrument_id])

    def deploy(self, reference, history):
        with self.engine.lock:
            self.engine.validate_strategy(reference)
            run_research(self.engine, reference, history)
            self.engine.deploy(reference)
        return self.engine.strategy(reference)

    def deploy_ds18(self):
        host = SimpleNamespace(engine=self.engine, clock=self.fixture.clock, front_spec=self.future)
        models._ModelFixture.install_board(host, ds18._synthetic_ds18_history(self.engine.state.trading_day))
        form = models._ModelFixture.make_form(
            host, name='DS18', holding_kind=HoldingKind.INTRADAY, max_days=0, allocation=D('1000000'), risk_fraction=D('0.02')
        )
        return self.deploy(self.engine.create_strategy(form, ds18._ds18_params()), ())

    def minutes(self):
        if self.kind == 'DS18':
            return ds18._ds18_day_bars(self.spec.instrument_id, self.day, up_to_min=45)
        price = D('20') if self.spec.market is Market.STOCK else D('25000')
        return [
            bar for bar in self.fixture.minutes(day=self.day, spec=self.spec, price=price) if self.fixture.session(self.day).opens_at <= bar.start < self.end
        ]

    def arrive(self, bar):
        """The trades of one minute, or for a stock the minute the display has made of them; it is handed over once."""
        if self.spec.market is Market.STOCK:
            self.fixture.clock.value = bar.end + timedelta(milliseconds=500)
            self.bundle.market_terminal.on_bars(bar.instrument_id, (bar,), bar.end, bar.trade_date)
        else:
            for second, price in zip((1, 15, 30, 45), (bar.open, bar.high, bar.low, bar.close)):
                at = bar.start + timedelta(seconds=second)
                self.fixture.clock.value = at
                self.ticks.ticks.append(Tick(bar.instrument_id, price, 1, at, at, bar.trade_date, source='SHIOAJI'))
            self.pump_without()
            self.fixture.clock.value = bar.end + timedelta(milliseconds=500)
        self.pump_without()

    missing = ''

    def pump_without(self):
        """A round in which one of the facts is not there yet, or an ordinary one."""
        fixture, now = self.fixture, self.fixture.clock.now()
        fixture.renew_capabilities(now)
        if self.missing != 'quotes':
            for spec in self.engine.catalog.instruments:
                fixture.quote(spec, now, D('20') if spec.market is Market.STOCK else D('20120') if self.kind == 'DS18' else D('25000'))
        if self.missing != 'reconciliation':
            fixture.adopt(now)
        if self.missing == 'store':
            with patch.object(daily_execution, 'observe_daily', side_effect=DomainError('kline_store_checking')):
                self.bundle.pump()
        else:
            self.bundle.pump()

    def pump_at(self, seconds):
        self.fixture.clock.value = self.end + timedelta(seconds=seconds)
        self.pump_without()

    def late(self, missing, seconds):
        for bar in self.minutes():
            # Without fresh account facts a minute that ends before the stock market opens pauses the run, as it always did.
            self.missing = missing if bar.end >= self.fixture.session(self.day).opens_at else ''
            self.arrive(bar)
        for moment in range(2, seconds, 9):
            self.pump_at(moment)
        assert not self.entries(), 'nothing is bought without the facts'
        self.missing = ''
        self.pump_at(seconds)

    def entries(self):
        return [row for row in self.engine.state.orders if row.plan.strategy_id == self.record.strategy_id and not row.plan.reduce_only]

    def claims(self):
        return [event.kind for event in self.engine.journal.replay()].count('automatic_evaluation_claimed')

    def evaluation(self):
        rows = [row for row in self.engine.state.automatic.evaluations if row.cursor.strategy_id == self.record.strategy_id]
        return [(row.cursor.bar_end, row.phase) for row in rows]


class LateMorningRoundTests(unittest.TestCase):
    def test_a_signal_is_bought_as_soon_as_the_facts_are_there_and_never_after_its_time(self):
        for kind in ('future 1m', 'future 5m', 'DS18', 'stock 1m'):
            for missing in LATE:
                for seconds in (5, 30, 59, 61):
                    with self.subTest(kind, missing=missing, seconds=seconds):
                        host = Morning(self.addCleanup, kind)
                        host.late(missing, seconds)
                        in_time = timedelta(seconds=seconds) < host.length
                        self.assertFalse(host.engine.state.automatic.auto_paused, host.engine.state.automatic.reasons)
                        self.assertEqual(len(host.entries()), int(in_time), host.engine.state.automatic)
                        self.assertEqual(host.evaluation(), [(host.end, 'COMPLETED')], 'registered in every case')
                        claims = host.claims()
                        host.runtime._enqueue((host.minutes()[-1],))
                        host.pump_at(seconds + 1)
                        host.pump_at(seconds + 2)
                        self.assertEqual((len(host.entries()), host.claims()), (int(in_time), claims), 'and judged once')

    def test_a_five_minute_signal_ends_with_the_next_bar(self):
        for seconds, count in ((299, 1), (301, 0)):
            with self.subTest(seconds=seconds):
                host = Morning(self.addCleanup, 'future 5m')
                host.late('quotes', seconds)
                self.assertEqual(len(host.entries()), count)


class WaitingBarTests(unittest.TestCase):
    """What waits for the facts is one bar of each contract, and nothing of it outlives what it belongs to."""

    def setUp(self):
        self.host = Morning(self.addCleanup, 'future 1m')
        self.runtime, self.engine = self.host.runtime, self.host.engine
        self.host.missing = 'quotes'
        for bar in self.host.minutes():
            self.host.arrive(bar)

    def waiting(self):
        return self.runtime.undecided[1] if self.runtime.undecided is not None else {}

    def ready(self, seconds=5):
        self.host.missing = ''
        self.host.pump_at(seconds)

    def test_however_long_it_waits_one_bar_of_a_contract_is_kept(self):
        self.assertEqual({key: bar.end for key, bar in self.waiting().items()}, {self.host.spec.instrument_id: self.host.end})
        self.ready()
        self.assertEqual((self.waiting(), len(self.host.entries())), ({}, 1))

    def test_a_pause_while_it_waits_ends_it_and_a_resume_does_not_bring_it_back(self):
        automatic.pause_automatic(self.engine, 'automatic_paused')
        self.host.pump_at(2)
        self.assertEqual(self.waiting(), {})
        self.host.missing = ''
        self.host.pump_at(4)
        for reference in sorted(self.engine.gateways):
            record_preflight(self.engine, reference, sinopac_preflight_facts(self.host.bundle, reference))
        daily_execution.prepare_daily_baseline(self.engine)
        with patch.object(automatic, 'on_completed_bars', side_effect=automatic.on_completed_bars) as judged:
            automatic.resume_automatic(self.engine)
            self.host.pump_at(5)
        judged.assert_not_called()
        self.assertEqual(self.host.entries(), [])

    def test_a_gap_an_overflow_and_a_former_connection_end_it(self):
        def former():
            self.runtime.queue.append((self.engine, self.host.bundle.sinopac_connection, ('former',), (self.host.minutes()[-1],)))

        for name, spoil in (
            ('gap', lambda: self.runtime.market_gap()),
            ('overflow', lambda: setattr(self.runtime, 'overflow', True)),
            ('former', former),
        ):
            with self.subTest(name):
                self.setUp()
                self.assertTrue(self.waiting())
                spoil()
                self.ready()
                self.assertEqual((self.waiting(), self.host.entries()), ({}, []))
                self.assertIn('automatic_market_gap', self.engine.state.automatic.reasons)

    def test_a_new_connection_or_engine_does_not_get_the_bar_of_the_former_one(self):
        engine, owner, stamp = self.runtime.undecided[0]
        for name, former in (('stamp', (engine, owner, ('former',))), ('owner', (engine, object(), stamp)), ('engine', (object(), owner, stamp))):
            with self.subTest(name):
                self.setUp()
                self.runtime.undecided = former, self.runtime.undecided[1]
                self.ready()
                self.assertEqual((self.waiting(), self.host.entries()), ({}, []))

    def test_a_bar_of_yesterday_is_gone_when_the_ledger_has_changed_its_day(self):
        key = self.host.spec.instrument_id
        former = replace(self.waiting()[key], trade_date=self.host.day - timedelta(days=3))
        self.runtime.undecided = self.runtime.undecided[0], {key: former}
        with patch.object(automatic, 'on_completed_bars', side_effect=automatic.on_completed_bars) as judged:
            self.ready()
        judged.assert_not_called()

    def test_an_exit_of_a_late_round_is_sent_as_well(self):
        self.ready()
        (entry,) = self.host.entries()
        native, fixture = self.host.fixture.case.native, self.host.fixture
        native.fill(native.trades[-1], 1, entry.plan.limit_price)
        fixture.adopt(fixture.clock.now())
        state = self.engine.state
        self.engine._persist('fixture_wait', replace(state, automatic=replace(state.automatic, daily=replace(state.automatic.daily, waiting_session=True))))
        bar = next(row for row in fixture.minutes(day=self.host.day, spec=self.host.spec, price=D('5')) if row.start == self.host.end)
        self.runtime._enqueue((bar,))
        fixture.clock.value = bar.end + timedelta(seconds=40)
        self.host.missing = 'store'
        self.host.pump_without()
        self.assertFalse(any(row.plan.reduce_only for row in self.engine.state.orders))
        fixture.clock.value = bar.end + timedelta(seconds=90)
        self.host.missing = ''
        self.host.pump_without()
        self.assertEqual([row.plan.exit_lot_id for row in self.engine.state.orders if row.plan.reduce_only], [entry.order_id])
        self.assertIsNot(self.engine.state.orders[-1].status, OrderStatus.UNKNOWN)


if __name__ == '__main__':
    unittest.main()
