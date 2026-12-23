"""Actual daily research, retained SIM owner and native SDK execution boundaries."""

from dataclasses import replace
from contextlib import contextmanager
from datetime import timedelta, timezone
from decimal import Decimal
import json
import unittest
from unittest.mock import Mock, patch

import test_m2_automatic_engine as native_fixtures
from test_trading_application import NEARLY_FULL, failing_append, grow_snapshot
from official_daily_fixtures import FakeOfficialDailySource, fake_official_history, install_fake_official_source, publish_fake_daily_close
from quantlab.trading.application import automatic
from quantlab.trading.application.daily_execution import continue_daily_session, dispatch_daily, observe_daily
from quantlab.trading.application.account_risk import seed_account_baseline
from quantlab.trading.application.contracts import StrategyForm
from quantlab.trading.application.engine import TradingEngine
from quantlab.trading.application.events import cursor
from quantlab.trading.application.preflight import record_preflight
from quantlab.trading.application.research import entry_signal, exit_signal
from quantlab.trading.application.sessions import synchronize_session
from quantlab.trading.application.workflows import run_research
from quantlab.trading.domain.automatic_calendar import calendar_for_instrument
from quantlab.trading.domain.auto_cycle import complete_buckets
from quantlab.trading.domain.live_bars import LiveBar
from quantlab.trading.domain.models import Environment, HoldingKind, Market, OrderStatus, Side
from quantlab.trading.domain.validation import DomainError
from quantlab.trading.domain.strategy import CompletedBar, StrategyParameters
from quantlab.trading.ports.contracts import BrokerOrder
from quantlab.trading.runtime.daily_automatic import route_daily
from quantlab.trading.runtime.preflight import sinopac_preflight_facts

D = Decimal
SIM = Environment.BROKER_SIMULATION


class InjectedCrash(BaseException):
    """Process death after a successful durable append, before SDK admission."""


class CrashAfterDailyClaim:
    def __init__(self, journal):
        self.journal, self.crashed = journal, False

    def append(self, kind, payload, now, *, expected_sequence):
        event = self.journal.append(kind, payload, now, expected_sequence=expected_sequence)
        if kind == 'daily_dispatch_claimed' and not self.crashed:
            self.crashed = True
            raise InjectedCrash()
        return event

    def replay(self):
        return self.journal.replay()

    def replay_ends(self):
        return self.journal.replay_ends()

    def heartbeat(self, now):
        return self.journal.heartbeat(now)


class DailyNativeFixture:
    """Compose the existing native fixture without importing its TestCase globally.

    Capabilities and quotes are explicit offline input tapes. Reconciliation
    always uses the actual fake SDK observation and ManualTradingService.adopt.
    Only initial zero genesis is seeded; day rollover never rewrites baseline,
    stopped/reconciled/automatic pause state or daily loss latches.
    """

    def __init__(self, add_cleanup, *, stock=True):
        self.base = native_fixtures.AutomaticEngineTests()
        add_cleanup(self.base.doCleanups)
        self.base.setUp()
        if stock:
            self.base.use_stock_fixture()
        self.engine, self.clock = self.base.engine, self.base.clock
        self.bundle, self.runtime = self.base.bundle, self.base.runtime
        self.case = self.base.case
        self.spec = self.base.stock if stock else self.case.spec
        self.account_ref = 'stock-alias' if stock else 'future-alias'
        self.signal_day = self.engine.state.trading_day
        self.initial_native_orders = self.placed()
        self.reference = ''

    def placed(self):
        return self.base.placed()

    def deploy(self, *, entry_amount=D('25000'), allocation=None, interval='1d', entry_below=None, exit_below=None, legacy=False):
        capital = next(book.capital for book in self.engine.state.manual_books if book.account_ref == self.account_ref)
        form = StrategyForm(
            'daily-next-session-native',
            self.spec.market,
            HoldingKind.CUSTOM,
            0,
            10,
            Side.BUY,
            self.spec.instrument_id,
            self.account_ref,
            SIM,
            capital if allocation is None else allocation,
            D('.02'),
            'BUY_AND_HOLD',
        )
        parameters = None if legacy else StrategyParameters(interval, D('.001'), entry_amount)
        if exit_below is not None:
            definition = {
                'schema_version': 2,
                'strategy_id': 'daily-native-exit',
                'version': 1,
                'market': self.spec.market.value,
                'holding_policy': {'kind': HoldingKind.CUSTOM.value, 'min_days': 0, 'max_days': 10, 'night_enabled': False, 'expiry_action': 'EXIT'},
                'bar_interval': interval,
                'direction': 'LONG_ONLY',
                'entry': [
                    {'field': 'close', 'operator': 'LT' if entry_below is not None else 'GT', 'value': str(entry_below) if entry_below is not None else '0'}
                ],
                'exit': [{'field': 'close', 'operator': 'LT', 'value': str(exit_below)}],
                'cost_version': self.engine.fees.version,
                'risk_ref': self.engine.risk().policy.version,
            }
            form = replace(form, rule_kind='STRUCTURED_JSON', draft_json=json.dumps(definition))
        reference = self.engine.create_strategy(form, parameters)
        if self.spec.market is Market.STOCK and interval == '1d' and not legacy:
            # Explicit synthetic official-input tape; generic history alone is not source evidence.
            historical = tuple(bar for bar in self.engine.history[self.spec.instrument_id] if bar.ended_at.date() < self.clock.now().date())
            install_fake_official_source(self.engine, fake_official_history(self.spec.instrument_id, historical, self.clock.now()))
        with self.engine.lock:
            self.engine.validate_strategy(reference)
            run_research(self.engine, reference, self.engine.history[self.spec.instrument_id])
            self.engine.deploy(reference)
            for account in self.engine.gateways:
                self.engine._persist(
                    'daily_fixture_initial_zero_genesis', replace(self.engine.state, account_daily_baselines=seed_account_baseline(self.engine, account))
                )
                record_preflight(self.engine, account, sinopac_preflight_facts(self.bundle, account))
        self.reference = reference
        return self.engine.strategy(reference)

    def start(self):
        self.engine.automatic_owner_stamp = self.runtime.owner_stamp
        automatic.resume_automatic(self.engine)

    def session(self, day=None, spec=None):
        return calendar_for_instrument(self.engine.calendar, spec or self.spec).day_session(day or self.signal_day)

    def next_session(self):
        calendar = calendar_for_instrument(self.engine.calendar, self.spec)
        return calendar.day_session(calendar.advance(self.signal_day, 1))

    def minutes(self, *, day=None, price=D('20'), spec=None):
        spec = spec or self.spec
        session = self.session(day, spec)
        return tuple(
            LiveBar(spec.instrument_id, start, start + timedelta(minutes=1), session.trade_date, 'DAY', price, price, price, price, 1000, final=True)
            for offset in range((session.closes_at - session.opens_at) // timedelta(minutes=1))
            for start in (session.opens_at + timedelta(minutes=offset),)
        )

    def renew_capabilities(self, at):
        # Fake resource-query input, not a preflight PASS or broker funds report.
        for reference, capability in tuple(self.case.adapter.capabilities.items()):
            self.case.adapter.capabilities[reference] = replace(capability, checked_at=at, expires_at=at + timedelta(hours=8))

    def quote(self, spec, at, price):
        self.clock.value = at
        previous = self.engine.quotes[spec.instrument_id]
        tick = D('.01') if spec.market is Market.STOCK else D('1')
        self.engine.quote(replace(previous, bid=price - tick, ask=price, last=price, source_at=at, received_at=at, trade_date=at.date(), source='SHIOAJI'))

    def adopt(self, at):
        self.clock.value = at
        rows = tuple(self.case.adapter.observe_manual(reference, cursor(self.engine, reference)) for reference in self.engine.gateways)
        self.case.service.adopt(rows)

    def refresh(self, at, *, stock_price=D('20'), futures_price=D('25000'), renew=True):
        if renew:
            self.renew_capabilities(at)
        for spec in self.engine.catalog.instruments:
            self.quote(spec, at, stock_price if spec.market is Market.STOCK else futures_price)
        self.adopt(at)
        if self.spec.market is Market.STOCK and getattr(self.engine, 'daily_signal_source', None) is not None:
            session = next(
                (row for row in calendar_for_instrument(self.engine.calendar, self.spec).sessions if row.kind == 'DAY' and row.trade_date == at.date()), None
            )
            if session is not None and at >= session.closes_at:
                self.publish_official_close(day=session.trade_date, price=stock_price)

    def publish_official_close(self, *, day=None, price=D('20')):
        if self.spec.market is Market.STOCK and isinstance(getattr(self.engine, 'daily_signal_source', None), FakeOfficialDailySource):
            publish_fake_daily_close(self.engine, self.spec.instrument_id, day or self.signal_day, price)

    def close(self, *, day=None, price=None):
        session = self.session(day)
        price = price if price is not None else D('20') if self.spec.market is Market.STOCK else D('25000')
        self.refresh(
            session.closes_at - timedelta(seconds=1),
            stock_price=price if self.spec.market is Market.STOCK else D('20'),
            futures_price=price if self.spec.market is not Market.STOCK else D('25000'),
        )
        self.clock.value = session.closes_at
        self.publish_official_close(day=session.trade_date, price=price)
        minutes = self.minutes(day=day, price=price)
        daily = complete_buckets(minutes, '1d', session, self.clock.now())
        observe_daily(self.engine, minutes)
        self.adopt(session.closes_at + timedelta(seconds=1))
        observe_daily(self.engine, ())
        return daily

    def close_other_accounts(self):
        for spec in sorted(self.engine.catalog.instruments, key=lambda row: self.session(spec=row).closes_at):
            if spec.instrument_id == self.spec.instrument_id:
                continue
            session = self.session(spec=spec)
            self.quote(spec, session.closes_at - timedelta(seconds=1), D('20') if spec.market is Market.STOCK else D('25000'))
            self.adopt(self.clock.now())
            self.clock.value = session.closes_at
            observe_daily(self.engine, self.minutes(spec=spec, price=D('20') if spec.market is Market.STOCK else D('25000')))
            self.adopt(session.closes_at + timedelta(seconds=1))
            observe_daily(self.engine, ())

    def next_day(self, *, stock_price=D('12'), futures_price=D('25000'), session=None):
        session = session or self.next_session()
        self.refresh(session.opens_at + timedelta(minutes=1), stock_price=stock_price, futures_price=futures_price)
        facts = tuple((reference, sinopac_preflight_facts(self.bundle, reference)) for reference in sorted(self.engine.gateways))
        continue_daily_session(self.engine, facts)


class DailyNativeTests(unittest.TestCase):
    def setUp(self):
        self.fixture = DailyNativeFixture(self.addCleanup)

    def test_daily_strategy_uses_real_training_and_deployment_without_submitting(self):
        fixture = self.fixture
        before = fixture.placed()
        record = fixture.deploy()
        self.assertEqual((record.parameters.bar_interval, record.state), ('1d', 'ACTIVE'))
        self.assertTrue(record.evidence_hash)
        self.assertTrue(record.research_blob)
        self.assertEqual(record.evidence, 'OFFICIAL_DAILY_TRAINING')
        self.assertEqual(fixture.placed(), before)
        self.assertEqual(fixture.engine.state.automatic.daily.intents, ())

    def test_legacy_daily_training_keeps_exact_synthetic_evidence_without_official_source(self):
        fixture = self.fixture
        before = fixture.placed()
        record = fixture.deploy(legacy=True)
        self.assertIsNone(record.parameters)
        self.assertEqual(record.evidence, 'LOCAL_SYNTHETIC_TRAINING')
        self.assertIsNone(fixture.engine.daily_signal_source)
        self.assertEqual(fixture.placed(), before)
        self.assertEqual(fixture.engine.state.automatic.daily.intents, ())

    def test_verified_close_saves_next_session_signal_without_reserving_or_sending(self):
        fixture = self.fixture
        record = fixture.deploy()
        fixture.start()
        before = fixture.placed()
        orders, books = fixture.engine.state.orders, fixture.engine.state.manual_books
        bars = fixture.close()
        intents = fixture.engine.state.automatic.daily.intents
        self.assertEqual(len(bars), 1)
        self.assertEqual(len(intents), 1)
        intent = intents[0]
        target = fixture.next_session()
        self.assertEqual((intent.cursor.strategy_id, intent.phase, intent.action), (record.strategy_id, 'READY', 'ENTRY'))
        self.assertEqual((intent.target_trade_date, intent.not_before, intent.deadline), (target.trade_date, target.opens_at, target.closes_at))
        self.assertEqual(fixture.placed(), before)
        self.assertEqual(fixture.engine.state.orders, orders)
        self.assertEqual(fixture.engine.state.manual_books, books)
        observe_daily(fixture.engine, fixture.minutes())
        self.assertEqual(fixture.engine.state.automatic.daily.intents, intents)
        dispatch_daily(fixture.engine)
        self.assertFalse(fixture.engine.state.automatic.auto_paused)
        self.assertEqual(fixture.placed(), before)

    def test_next_verified_session_sizes_from_current_quote_and_dispatches_once(self):
        fixture = self.fixture
        record = fixture.deploy()
        fixture.start()
        fixture.close()
        fixture.close_other_accounts()
        intent = fixture.engine.state.automatic.daily.intents[0]
        before = fixture.placed()
        fixture.next_day(stock_price=D('12'))
        dispatch_daily(fixture.engine)
        self.assertEqual(fixture.placed(), before + 1, fixture.engine.state.automatic)
        order = fixture.engine.state.orders[-1]
        self.assertEqual((order.plan.strategy_id, order.key, order.plan.limit_price, order.plan.quantity), (record.strategy_id, intent.key, D('12'), 2000))
        self.assertEqual(fixture.engine.state.automatic.daily.intents[0].phase, 'DISPATCHED')
        dispatch_daily(fixture.engine)
        self.assertEqual(fixture.placed(), before + 1)
        self.assertFalse(fixture.engine.state.automatic.auto_paused)
        self.assertEqual(fixture.case.native.financial_queries, 0)

    def ready_next_day(self):
        fixture = self.fixture
        fixture.deploy()
        fixture.start()
        fixture.close()
        fixture.close_other_accounts()
        fixture.next_day()
        return fixture

    def assert_no_dispatch(self, fixture, code):
        before = fixture.placed()
        dispatch_daily(fixture.engine)
        self.assertEqual(fixture.placed(), before)
        self.assertTrue(fixture.engine.state.automatic.auto_paused)
        self.assertIn(code, fixture.engine.state.automatic.reasons)

    def test_current_quote_below_one_board_lot_cannot_reuse_close_size(self):
        fixture = self.fixture
        fixture.deploy()
        fixture.start()
        fixture.close()
        fixture.close_other_accounts()
        fixture.next_day(stock_price=D('26'))
        before = fixture.placed()
        dispatch_daily(fixture.engine)
        self.assertEqual(fixture.placed(), before)
        intent = fixture.engine.state.automatic.daily.intents[0]
        self.assertEqual(intent.phase, 'KNOWN_NO_ORDER')
        self.assertFalse(intent.order_id)
        self.assertFalse(any(order.key == intent.key for order in fixture.engine.state.orders))

    def test_stale_current_quote_blocks_saved_daily_entry(self):
        fixture = self.ready_next_day()
        fixture.clock.value += timedelta(seconds=11)
        fixture.adopt(fixture.clock.now())
        self.assert_no_dispatch(fixture, 'preflight_market')

    def test_stale_current_observation_blocks_saved_daily_entry(self):
        fixture = self.ready_next_day()
        fixture.clock.value += timedelta(seconds=31)
        for spec in fixture.engine.catalog.instruments:
            fixture.quote(spec, fixture.clock.now(), D('12') if spec.market is Market.STOCK else D('25000'))
        self.assert_no_dispatch(fixture, 'preflight_reconciliation')

    def test_expired_current_capability_blocks_saved_daily_entry(self):
        fixture = self.ready_next_day()
        capability = fixture.case.adapter.capabilities[fixture.account_ref]
        fixture.case.adapter.capabilities[fixture.account_ref] = replace(
            capability, checked_at=fixture.clock.now() - timedelta(minutes=1), expires_at=fixture.clock.now()
        )
        self.assert_no_dispatch(fixture, 'capability_missing')

    def test_owner_change_revokes_saved_daily_entry_before_native_call(self):
        fixture = self.ready_next_day()
        fixture.base.owner_view = replace(fixture.base.owner_view, revision=fixture.base.owner_view.revision + 1)
        before = fixture.placed()
        with self.assertRaises(DomainError):
            dispatch_daily(fixture.engine)
        self.assertEqual(fixture.placed(), before)

    def test_direct_submit_cannot_reuse_ready_daily_identity_without_durable_claim(self):
        fixture = self.ready_next_day()
        record = fixture.engine.strategy(fixture.reference)
        intent = fixture.engine.state.automatic.daily.intents[0]
        plan = replace(fixture.base.direct_plan(record, stock=True), limit_price=D('12'), stop_price=D('11.98'))
        before = tuple(fixture.case.native._seen)
        with self.assertRaises(DomainError) as raised:
            fixture.engine.submit(plan, record.policy, intent.key)
        self.assertEqual(raised.exception.code, 'daily_signal_not_authorized')
        self.assertEqual(tuple(fixture.case.native._seen), before)
        self.assertEqual(fixture.engine.state.automatic.daily.intents[0].phase, 'READY')

    def test_unknown_native_daily_submit_keeps_reservation_and_never_resends(self):
        fixture = self.ready_next_day()
        fixture.case.native.place_mode = 'TIMEOUT'
        before = fixture.placed()
        dispatch_daily(fixture.engine)
        self.assertEqual(fixture.placed(), before + 1)
        order = fixture.engine.state.orders[-1]
        intent = fixture.engine.state.automatic.daily.intents[0]
        self.assertEqual((intent.phase, intent.order_id), ('UNKNOWN', order.order_id))
        self.assertGreater(order.reservation.cash, D('0'))
        self.assertTrue(fixture.engine.state.automatic.auto_paused)
        self.assertFalse(fixture.engine.state.automatic.daily.authorized_run)
        dispatch_daily(fixture.engine)
        self.assertEqual(fixture.placed(), before + 1)
        self.assertEqual(fixture.engine.state.orders[-1].reservation, order.reservation)

    def test_actual_restart_preserves_saved_signal_but_revokes_dispatch_authority(self):
        fixture = self.fixture
        fixture.deploy()
        fixture.start()
        fixture.close()
        old = fixture.engine
        intents = old.state.automatic.daily.intents
        before = fixture.placed()
        restarted = TradingEngine(
            old.journal,
            fixture.clock,
            old.calendar,
            old.catalog,
            old.gateways,
            configuration=old.configuration,
            ownership_clock=fixture.clock.now,
            source_profile=old.profile,
            fees=old.fees,
            historical_bars=old.history,
            daily_signal_source=old.daily_signal_source,
        )
        self.assertEqual(restarted.state.automatic.daily.intents, intents)
        self.assertTrue(restarted.state.automatic.auto_paused)
        self.assertTrue(restarted.state.stopped)
        self.assertFalse(restarted.state.automatic.daily.authorized_run)
        self.assertIn('program_restarted', restarted.state.automatic.reasons)
        dispatch_daily(restarted)
        self.assertEqual(fixture.placed(), before)

    def test_crash_after_durable_claim_restarts_unknown_without_native_replay(self):
        fixture = self.ready_next_day()
        old = fixture.engine
        old.journal = CrashAfterDailyClaim(old.journal)
        before = fixture.placed()
        with self.assertRaises(InjectedCrash):
            dispatch_daily(old)
        self.assertEqual(fixture.placed(), before)
        restarted = TradingEngine(
            old.journal,
            fixture.clock,
            old.calendar,
            old.catalog,
            old.gateways,
            configuration=old.configuration,
            ownership_clock=fixture.clock.now,
            source_profile=old.profile,
            fees=old.fees,
            historical_bars=old.history,
            daily_signal_source=old.daily_signal_source,
        )
        intent = restarted.state.automatic.daily.intents[0]
        self.assertEqual((intent.phase, intent.code), ('UNKNOWN', 'daily_signal_unresolved'))
        self.assertFalse(intent.order_id)
        self.assertFalse(restarted.state.automatic.daily.authorized_run)
        dispatch_daily(restarted)
        self.assertEqual(fixture.placed(), before)

    def test_saved_signal_expires_at_target_close_without_catch_up_order(self):
        fixture = self.fixture
        fixture.deploy()
        fixture.start()
        fixture.close()
        before = tuple(fixture.case.native._seen)
        fixture.clock.value = fixture.next_session().closes_at
        dispatch_daily(fixture.engine)
        intent = fixture.engine.state.automatic.daily.intents[0]
        self.assertEqual((intent.phase, intent.code, intent.order_id), ('EXPIRED', 'daily_signal_expired', ''))
        fixture.clock.value += timedelta(days=1)
        dispatch_daily(fixture.engine)
        self.assertEqual(tuple(fixture.case.native._seen), before)

    def test_owned_daily_exit_is_saved_at_close_then_uses_next_day_quote_once(self):
        fixture = DailyNativeFixture(self.addCleanup, stock=False)
        self.fixture = fixture
        record = fixture.deploy(entry_amount=D('40000'), entry_below=D('25005'), exit_below=D('24999'))
        fixture.start()
        fixture.close()
        fixture.next_day()
        dispatch_daily(fixture.engine)
        entry = fixture.engine.state.orders[-1]
        self.assertFalse(entry.plan.reduce_only)
        fixture.case.native.fill(fixture.case.native.trades[-1], 1, D('25000'))
        fixture.adopt(fixture.clock.now())
        lot = next(row for row in fixture.engine.state.positions if row.strategy_id == record.strategy_id and row.quantity)
        day = fixture.engine.state.trading_day
        before, reservations = fixture.placed(), fixture.engine.reservations()
        fixture.close(day=day, price=D('24998'))
        saved = [row for row in fixture.engine.state.automatic.daily.intents if row.action == 'EXIT']
        self.assertEqual(len(saved), 1)
        intent = saved[0]
        self.assertEqual((intent.lot_id, intent.phase), (lot.lot_id, 'READY'))
        self.assertTrue(intent.key.endswith(':exit:' + lot.lot_id))
        self.assertEqual(fixture.placed(), before)
        self.assertEqual(fixture.engine.reservations(), reservations)
        calendar = calendar_for_instrument(fixture.engine.calendar, fixture.spec)
        target = calendar.day_session(calendar.advance(day, 1))
        fixture.next_day(session=target, futures_price=D('25010'))
        now = fixture.clock.now()
        current = (CompletedBar(now - timedelta(minutes=1), now, now, D('25010'), D('25010'), 1),)
        self.assertFalse(entry_signal(record, current, now))
        self.assertFalse(exit_signal(record, current, now))
        dispatch_daily(fixture.engine)
        self.assertEqual(fixture.placed(), before + 1, fixture.engine.state.automatic)
        exit_order = fixture.engine.state.orders[-1]
        self.assertEqual((exit_order.key, exit_order.plan.exit_lot_id), (intent.key, lot.lot_id))
        self.assertTrue(exit_order.plan.reduce_only)
        self.assertEqual((exit_order.plan.quantity, exit_order.plan.limit_price), (1, D('25009')))
        dispatch_daily(fixture.engine)
        self.assertEqual(fixture.placed(), before + 1)
        self.assertEqual(next(row.phase for row in fixture.engine.state.automatic.daily.intents if row.key == intent.key), 'DISPATCHED')
        self.assertEqual(fixture.case.native.financial_queries, 0)

    def restart(self, fixture):
        """Replay the journal into a new engine and rebind the same authenticated owner."""
        old = fixture.engine
        engine = TradingEngine(
            old.journal,
            fixture.clock,
            old.calendar,
            old.catalog,
            old.gateways,
            configuration=old.configuration,
            ownership_clock=fixture.clock.now,
            source_profile=old.profile,
            fees=old.fees,
            historical_bars=old.history,
            daily_signal_source=old.daily_signal_source,
        )
        for name in (
            'manual_markets',
            'automatic_observation_validator',
            'automatic_entry_validator',
            'automatic_submission_guard',
            'automatic_owner_stamp',
            'automatic_entry_check',
        ):
            setattr(engine, name, getattr(old, name))
        engine.quotes.update(old.quotes)  # the fixture's quote tape continues from its last tick
        fixture.engine = fixture.base.engine = fixture.bundle.engine = fixture.case.service.engine = engine

    def saved_exit_on_its_day(self):
        """An open daily position whose saved EXIT is due today."""
        fixture = self.fixture = DailyNativeFixture(self.addCleanup, stock=False)
        fixture.deploy(entry_amount=D('40000'), entry_below=D('25005'), exit_below=D('24999'))
        fixture.start()
        fixture.close()
        fixture.next_day()
        dispatch_daily(fixture.engine)
        fixture.case.native.fill(fixture.case.native.trades[-1], 1, D('25000'))
        fixture.adopt(fixture.clock.now())
        day = fixture.engine.state.trading_day
        fixture.close(day=day, price=D('24998'))
        calendar = calendar_for_instrument(fixture.engine.calendar, fixture.spec)
        session = calendar.day_session(calendar.advance(day, 1))
        fixture.next_day(session=session, futures_price=D('25010'))
        return fixture, session

    def exit_claim_interrupted_before_its_order(self):
        """A real saved EXIT whose process died between the durable claim and the order row."""
        fixture, session = self.saved_exit_on_its_day()
        old = fixture.engine
        old.journal = CrashAfterDailyClaim(old.journal)
        with self.assertRaises(InjectedCrash):
            dispatch_daily(old)
        self.restart(fixture)
        fixture.refresh(fixture.clock.now() + timedelta(seconds=5), futures_price=D('25010'))
        return fixture, session

    def exit_intent(self):
        return next(row for row in self.fixture.engine.state.automatic.daily.intents if row.action == 'EXIT')

    def exit_beside_a_ready_entry(self, *, entry_first):
        """The saved EXIT of one strategy and the READY ENTRY of a second one, due on the same day."""
        fixture, _ = self.saved_exit_on_its_day()
        engine = fixture.engine
        exit_intent = self.exit_intent()
        strategy = next(row for row in engine.state.strategies if row.strategy_id == exit_intent.cursor.strategy_id)
        used = next(row for row in engine.state.automatic.daily.intents if row.action == 'ENTRY')
        times = {name: getattr(exit_intent, name) for name in ('created_at', 'target_trade_date', 'not_before', 'deadline')}
        waiting = replace(used, cursor=replace(exit_intent.cursor, strategy_id='second'), phase='READY', order_id='', code='', **times)
        intents = (waiting, exit_intent) if entry_first else (exit_intent, waiting)
        automatic_state = replace(engine.state.automatic, daily=replace(engine.state.automatic.daily, intents=intents))
        with engine.lock:
            second = replace(strategy, strategy_id='second')
            engine._persist('fixture_second_entry', replace(engine.state, strategies=(*engine.state.strategies, second), automatic=automatic_state))
        return fixture

    def assert_only_the_exit_is_sent(self, fixture, entry):
        engine, before = fixture.engine, fixture.placed()
        dispatch_daily(engine)
        self.assertEqual(fixture.placed(), before + 1)
        self.assertTrue(engine.state.orders[-1].plan.reduce_only)
        self.assertFalse(engine.state.automatic.auto_paused)
        self.assertEqual({row.action: (row.phase, row.code) for row in engine.state.automatic.daily.intents}, {'ENTRY': entry, 'EXIT': ('DISPATCHED', '')})

    def test_a_saved_exit_is_sent_while_an_entry_waits_for_the_maintenance_file(self):
        for entry_first in (True, False):
            with self.subTest(entry_first=entry_first):
                fixture = self.exit_beside_a_ready_entry(entry_first=entry_first)
                fixture.engine.automatic_entry_check = Mock(side_effect=DomainError('settings_unavailable'))
                self.assert_only_the_exit_is_sent(fixture, ('READY', ''))

    def test_a_contract_with_another_official_expiry_drops_the_saved_entry_and_sends_the_saved_exit(self):
        for entry_first in (True, False):
            with self.subTest(entry_first=entry_first):
                fixture = self.exit_beside_a_ready_entry(entry_first=entry_first)
                fixture.engine.official_expiries = {fixture.spec.delivery_month: fixture.spec.expiry + timedelta(days=1)}
                self.assert_only_the_exit_is_sent(fixture, ('INVALIDATED', 'contract_expiry_mismatch'))

    def test_a_new_calendar_version_keeps_the_book_and_retires_only_the_saved_signals(self):
        """An update after the baseline of the day was taken: positions stay protected and the saved EXIT is decided again.

        Taken before that, the closes of the old version are no baseline either (test_m2_daily_closes), and the run waits one more day.
        """
        fixture, _ = self.saved_exit_on_its_day()
        engine, before = fixture.engine, fixture.placed()
        held, orders, issues = engine.state.positions, engine.state.orders, engine.state.issues
        engine.calendar = replace(engine.calendar, version='the-next-year-v1')
        synchronize_session(engine)
        dispatch_daily(engine)
        self.assertEqual((engine.state.positions, engine.state.orders, engine.state.issues, fixture.placed()), (held, orders, issues, before))
        self.assertEqual((self.exit_intent().phase, self.exit_intent().code), ('INVALIDATED', 'daily_signal_invalidated'))
        self.assertIsNotNone(engine.exit_lot(next(lot.lot_id for lot in held if lot.quantity), protective=True))
        self.assertEqual(fixture.placed(), before + 1)

    def test_interrupted_exit_claim_is_settled_by_reconcile_and_never_sent_again(self):
        fixture, _ = self.exit_claim_interrupted_before_its_order()
        before = fixture.placed()
        self.assertEqual(self.exit_intent().phase, 'UNKNOWN')

        automatic.reconcile_automatic(fixture.engine)

        self.assertEqual((self.exit_intent().phase, self.exit_intent().order_id, self.exit_intent().code), ('KNOWN_NO_ORDER', '', ''))
        self.assertTrue(fixture.engine.state.automatic.auto_paused)
        automatic.resume_automatic(fixture.engine)
        dispatch_daily(fixture.engine)
        self.assertEqual(fixture.placed(), before)

    def test_the_current_owner_and_ledger_lease_are_required_to_settle_a_daily_claim(self):
        fixture, _ = self.exit_claim_interrupted_before_its_order()
        engine = fixture.engine
        guard, fence = engine.automatic_submission_guard, engine.fence

        def refuse(*args, **kwargs):
            raise DomainError('state_conflict')

        for name in ('automatic_submission_guard', 'fence'):
            with self.subTest(name):
                setattr(engine, name, refuse)
                with self.assertRaises(DomainError):
                    automatic.reconcile_automatic(engine)
                self.assertIn('UNKNOWN', {row.phase for row in engine.state.automatic.daily.intents if row.action == 'EXIT'})
                engine.automatic_submission_guard, engine.fence = guard, fence

        held, settled, persist = [], [], engine._persist

        @contextmanager
        def watched(*args, **kwargs):
            with guard(*args, **kwargs):
                held.append(True)
                try:
                    yield
                finally:
                    held.pop()

        def record(kind, state):
            if kind == 'daily_exit_never_sent':
                settled.append(bool(held))
            persist(kind, state)

        engine.automatic_submission_guard = watched
        with patch.object(engine, '_persist', record):
            automatic.reconcile_automatic(engine)
        self.assertEqual(settled, [True], 'the owner must be held while the claim is settled')

    def test_interrupted_exit_claim_stays_unknown_when_the_broker_side_is_not_conclusive(self):
        fixture, session = self.exit_claim_interrupted_before_its_order()
        engine, before = fixture.engine, fixture.placed()
        observations = engine.manual_observations
        reference = fixture.account_ref
        held = replace(observations[reference], positions=())
        for reason, rows, moment in (
            ('position differs from the ledger', {**observations, reference: held}, fixture.clock.now()),
            ('the session of the claim is over', observations, session.closes_at),
        ):
            with self.subTest(reason=reason):
                fixture.clock.value = moment
                engine.manual_observations = {key: replace(row, as_of=moment) for key, row in rows.items()}
                with self.assertRaises(DomainError) as caught:
                    automatic.reconcile_automatic(engine)
                self.assertEqual(caught.exception.code, 'daily_signal_unresolved')
                self.assertEqual(self.exit_intent().phase, 'UNKNOWN')
                self.assertEqual(fixture.placed(), before)

    def assert_exit_stays_unresolved(self, fixture, before):
        with self.assertRaises(DomainError) as caught:
            automatic.reconcile_automatic(fixture.engine)
        self.assertEqual(caught.exception.code, 'daily_signal_unresolved')
        self.assertEqual(self.exit_intent().phase, 'UNKNOWN')
        self.assertEqual(fixture.placed(), before)

    def test_an_exit_order_row_anywhere_in_the_journal_keeps_the_daily_claim_unresolved(self):
        for legacy in (False, True):
            with self.subTest(legacy=legacy):
                fixture, _ = self.exit_claim_interrupted_before_its_order()
                engine, intent = fixture.engine, self.exit_intent()
                key = intent.key
                if legacy:
                    end = intent.cursor.bar_end
                    key = key.replace(end.astimezone(timezone.utc).isoformat(), end.astimezone(timezone(timedelta(hours=8))).isoformat())
                    self.assertNotEqual(key, intent.key)
                state = engine.state
                sent = replace(state.orders[-1], order_id='lost-exit', key=key)
                engine._persist('fixture_order', replace(state, orders=(*state.orders, sent)))
                engine._persist('fixture_removed', replace(engine.state, orders=state.orders))
                self.assert_exit_stays_unresolved(fixture, fixture.placed())

    def test_a_broker_list_with_an_unexplained_exit_or_without_todays_known_order_is_not_conclusive(self):
        fixture, session = self.exit_claim_interrupted_before_its_order()
        engine, before, reference = fixture.engine, fixture.placed(), fixture.account_ref
        observations, state = engine.manual_observations, engine.state
        entry = state.orders[-1]
        plan = replace(entry.plan, side=Side.SELL)
        stranger = BrokerOrder('broker-only', plan, 0, D('0'), OrderStatus.CANCELED, 'broker-only-ref', fixture.clock.now())
        engine.manual_observations = {**observations, reference: replace(observations[reference], orders=(*observations[reference].orders, stranger))}
        self.assert_exit_stays_unresolved(fixture, before)
        engine.manual_observations = observations
        today = replace(
            entry,
            order_id='today',
            key='manual-today',
            broker_ref='known-ref',
            plan=replace(entry.plan, decision_at=session.opens_at, deadline=session.opens_at + timedelta(seconds=30)),
            status=OrderStatus.CANCELED,
            filled=0,
        )
        engine._persist('fixture_today', replace(state, orders=(*state.orders, today)))
        self.assert_exit_stays_unresolved(fixture, before)

    def test_interrupted_entry_claim_is_not_settled_by_reconcile(self):
        fixture = self.ready_next_day()
        old = fixture.engine
        old.journal = CrashAfterDailyClaim(old.journal)
        with self.assertRaises(InjectedCrash):
            dispatch_daily(old)
        self.restart(fixture)
        fixture.refresh(fixture.clock.now() + timedelta(seconds=5), stock_price=D('12'))
        with self.assertRaises(DomainError) as caught:
            automatic.reconcile_automatic(fixture.engine)
        self.assertEqual(caught.exception.code, 'daily_signal_unresolved')
        self.assertEqual(fixture.engine.state.automatic.daily.intents[0].phase, 'UNKNOWN')

    def test_a_nearly_full_journal_drops_a_daily_entry_without_pausing_the_run(self):
        fixture = self.ready_next_day()
        grow_snapshot(fixture.engine, NEARLY_FULL)
        before = fixture.placed()
        dispatch_daily(fixture.engine)
        intent = fixture.engine.state.automatic.daily.intents[0]
        self.assertEqual((intent.phase, intent.code, intent.order_id), ('INVALIDATED', 'journal_failed', ''))
        self.assertEqual(fixture.placed(), before)
        self.assertFalse(fixture.engine.state.automatic.auto_paused)

    def test_a_daily_entry_that_uses_up_the_last_free_space_does_not_pause_the_run(self):
        fixture = self.ready_next_day()
        before = fixture.placed()
        with patch.object(fixture.engine, 'assert_journal_room', side_effect=DomainError('journal_failed')):
            dispatch_daily(fixture.engine)
        intent = fixture.engine.state.automatic.daily.intents[0]
        self.assertEqual((intent.phase, intent.code), ('KNOWN_NO_ORDER', 'journal_failed'))
        self.assertEqual(fixture.placed(), before)
        self.assertFalse(fixture.engine.state.automatic.auto_paused)

    def test_a_failed_journal_write_leaves_the_daily_entry_unknown_and_pauses(self):
        fixture = self.ready_next_day()
        before = fixture.placed()
        with failing_append(fixture.engine, 'order_submitting'):
            dispatch_daily(fixture.engine)
        self.assertEqual(fixture.placed(), before)
        self.assertEqual(fixture.engine.state.automatic.daily.intents[0].phase, 'UNKNOWN')
        self.assertTrue(fixture.engine.state.automatic.auto_paused)
        self.assertTrue(fixture.engine.storage_failed)

    def test_a_saved_daily_entry_waits_for_the_maintenance_file_and_is_then_sent(self):
        fixture = self.ready_next_day()
        engine, owner = fixture.engine, fixture.bundle.sinopac_connection
        check, before = engine.automatic_entry_check, fixture.placed()
        owner.settings_error = 'settings_unavailable'
        engine.automatic_entry_check = Mock(side_effect=DomainError('settings_unavailable'))
        for _ in range(2):
            route_daily(fixture.runtime, engine, ())
        self.assertEqual((engine.state.automatic.daily.intents[0].phase, fixture.placed()), ('READY', before))
        self.assertFalse(engine.state.automatic.auto_paused)
        self.assertEqual(engine.transient_automatic_reason, 'settings_unavailable', 'shown to the owner')
        owner.settings_error, engine.automatic_entry_check = '', check
        route_daily(fixture.runtime, engine, ())
        self.assertEqual((fixture.placed(), engine.transient_automatic_reason), (before + 1, ''))

    def test_daily_exit_without_a_quote_is_refused_before_it_is_claimed(self):
        fixture = self.fixture = DailyNativeFixture(self.addCleanup, stock=False)
        fixture.deploy(entry_amount=D('40000'), entry_below=D('25005'), exit_below=D('24999'))
        fixture.start()
        fixture.close()
        fixture.next_day()
        dispatch_daily(fixture.engine)
        fixture.case.native.fill(fixture.case.native.trades[-1], 1, D('25000'))
        fixture.adopt(fixture.clock.now())
        day = fixture.engine.state.trading_day
        fixture.close(day=day, price=D('24998'))
        calendar = calendar_for_instrument(fixture.engine.calendar, fixture.spec)
        fixture.next_day(session=calendar.day_session(calendar.advance(day, 1)), futures_price=D('25010'))
        del fixture.engine.quotes[fixture.spec.instrument_id]
        dispatch_daily(fixture.engine)
        self.assertEqual(self.exit_intent().phase, 'READY')
        self.assertIn('stale_quote', fixture.engine.state.automatic.reasons)
        self.assertFalse(fixture.engine.storage_failed)

    def test_daily_observe_dispatch_and_continuation_reject_live_before_native_call(self):
        fixture = self.fixture
        fixture.deploy()
        fixture.engine.configuration = replace(fixture.engine.configuration, environment=Environment.LIVE)
        before = tuple(fixture.case.native._seen)
        for action in (
            lambda: observe_daily(fixture.engine, fixture.minutes()),
            lambda: dispatch_daily(fixture.engine),
            lambda: continue_daily_session(fixture.engine, ()),
        ):
            with self.subTest(action=action):
                with self.assertRaises(DomainError) as raised:
                    action()
                self.assertEqual(raised.exception.code, 'production_orders_disabled')
                self.assertEqual(tuple(fixture.case.native._seen), before)


if __name__ == '__main__':
    unittest.main()
