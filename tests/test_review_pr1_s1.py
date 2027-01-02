"""PR 1 review acceptance tests for S1 (PendingSubmit -> SUBMITTING wait window)."""

from collections import Counter
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D
from pathlib import Path
import tempfile
from threading import RLock
from types import SimpleNamespace
import unittest

import test_manual_trading as manual
from test_trading_execution_environments import _test_maintenance

from desktop_app.strings.catalog import ui_text
from quantlab.trading.adapters.shioaji.gateway import PENDING_PREFIX, ShioajiAdapter, order_tag
from quantlab.trading.adapters.storage.ledger import Ledger
from quantlab.trading.adapters.storage.notice_store import NoticeStore
from quantlab.trading.application import automatic, daily_state as daily_claims
from quantlab.trading.application.account_risk import seed_account_baseline
from quantlab.trading.application.context import Catalog
from quantlab.trading.application.contracts import SettingsForm, StrategyForm, UiAction
from quantlab.trading.application.events import cursor
from quantlab.trading.application.manual_contracts import ManualBookForm
from quantlab.trading.application.manual_trading import ManualTradingService
from quantlab.trading.application.notice_center import NoticeCenter
from quantlab.trading.application.notice_contracts import NoticeQuery
from quantlab.trading.application.preflight import PreflightFacts, record_preflight
from quantlab.trading.application.sinopac_contracts import SinopacAccountView, SinopacConnectionView
from quantlab.trading.application.state import ACTIVE
from quantlab.trading.application.workflows import run_research
from quantlab.trading.domain.auto_cycle import EvaluationCursor
from quantlab.trading.domain.automatic_calendar import calendar_for_instrument
from quantlab.trading.domain.live_bars import LiveBar
from quantlab.trading.domain.models import Environment, HoldingKind, OrderStatus, Quote, Side
from quantlab.trading.domain.strategy import StrategyParameters
from quantlab.trading.runtime import daily_automatic
from quantlab.trading.runtime.automatic import AutomaticRuntime
from quantlab.trading.runtime.build import synthetic_history
from quantlab.trading.runtime.manual_trading import ManualExecutionGateway, _OrderCacheFence
from quantlab.trading.runtime.notice_reader import NoticeReader
from quantlab.trading.runtime.notices import LoopFaults
from quantlab.trading.runtime.provenance import compute_profile
from quantlab.trading.runtime.sinopac_calendar import built_in_calendar

SIM = Environment.BROKER_SIMULATION


class ReviewSimHarness(unittest.TestCase):
    """Real broker-simulation services on a fake SDK, SQLite ledger, simulated clock, and notices."""

    def setUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._dir.cleanup)
        self.root = Path(self._dir.name)
        self._ledger = None
        self.max_working_exits = 0
        self.max_broker_working_exits = 0
        self.setup_sim()

    def setup_sim(self, *, stock: bool = False, futures_capital: D = D('40000'), confirm_test: bool = True, use_ledger: bool = False):
        self.max_working_exits = 0
        self.max_broker_working_exits = 0
        if stock:
            fixture = manual.ManualStockTests()
            fixture.setUp()
            self.case, self.stock = fixture.case, fixture.stock
            self.addCleanup(self.case.owner.close)
        else:
            self.case = manual.ManualCoreTests()
            self.case.setUp()
            self.addCleanup(self.case.owner.close)
            self.stock = None
        if use_ledger or futures_capital != D('40000'):
            self._reconfigure_capital(futures_capital, confirm_test=confirm_test)
        elif not stock:
            if confirm_test:
                self.case.confirm_test()
            else:
                self.case.enable()
        self._wire_runtime()

    def _reconfigure_capital(self, futures_capital: D, *, confirm_test: bool = True):
        case = self.case
        if futures_capital > D('40000'):
            case.spec = replace(case.spec, margin=D('20000'))
            case.adapter.bindings[case.spec.instrument_id] = replace(case.adapter.bindings[case.spec.instrument_id], spec=case.spec)
            case.engine.catalog = Catalog(tuple(case.spec if s.instrument_id == case.spec.instrument_id else s for s in case.engine.catalog.instruments))
        ledger_path = self.root / 'sim-ledger.sqlite'
        self._ledger = Ledger(ledger_path, 'review-pr1-test', datetime.now(timezone.utc))
        self.addCleanup(self._ledger.close)
        case.adapter.allocations['future-alias'] = futures_capital
        engine = case.engine = self._new_engine(self._ledger, case)
        stock_alloc = max(D('5000'), D('100000') - futures_capital)
        with engine.lock:
            engine._persist('settings_changed', replace(engine.state, settings=SettingsForm(stock_alloc, futures_capital, D('0.02'))))
        engine.quote(Quote(case.spec.instrument_id, D('24999'), D('25000'), D('25000'), case.clock.now(), case.clock.now(), case.clock.now().date()))
        if self.stock is not None:
            engine.quote(Quote(self.stock.instrument_id, D('19.99'), D('20'), D('20'), case.clock.now(), case.clock.now(), case.clock.now().date()))
        case.service = ManualTradingService(
            engine,
            validate_scope=case.validate_scope,
            limits=tuple(case.service.limits.values()),
            cost_source=case.service.cost_source,
            margin_source=case.service.margin_source,
        )
        case.observe()
        scope = replace(case.scope, account_ref='future-alias')
        receipt = case.service.execute(
            replace(case.command(UiAction.ENABLE_MANUAL_BOOK, manual_book=ManualBookForm(scope, futures_capital, True)), account_ref='future-alias')
        )
        self.assertTrue(receipt.accepted, receipt)
        if confirm_test:
            form = case.prepare_test()
            self.assertTrue(case.service.execute(case.command(UiAction.TEST_SIM_ORDER, manual_order=form)).accepted)
            case.observe()
            self.assertEqual(case.service.snapshot(scope).test_status, 'PASSED')

    @staticmethod
    def _new_engine(journal, case):
        from quantlab.trading.application.engine import TradingEngine

        return TradingEngine(
            journal,
            case.clock,
            case.engine.calendar,
            case.engine.catalog,
            case.engine.gateways,
            configuration=case.engine.configuration,
            ownership_clock=lambda: datetime.now(timezone.utc),
            fees=case.engine.fees,
        )

    def _wire_runtime(self):
        case = self.case
        self.engine, self.clock = case.engine, case.clock
        effective = self.engine.calendar.sessions[0].opens_at
        self.engine.catalog = Catalog(tuple(replace(spec, effective_at=effective) for spec in self.engine.catalog.instruments))
        case.spec = self.engine.catalog.resolve(case.spec.instrument_id)
        if self.stock is not None:
            self.stock = self.engine.catalog.resolve(self.stock.instrument_id)
        for ref, binding in case.adapter.bindings.items():
            case.adapter.bindings[ref] = replace(binding, spec=self.engine.catalog.resolve(ref))
        for ref, cap in case.adapter.capabilities.items():
            case.adapter.capabilities[ref] = replace(cap, expires_at=self.clock.now() + timedelta(hours=12))
        self.engine.automatic_entry_check = lambda: _test_maintenance(self.engine.calendar, self.clock)
        self.engine.profile = compute_profile()
        self.engine.history = synthetic_history(self.engine.catalog, self.engine.calendar)
        self.engine.quotes = {key: replace(quote, source='SHIOAJI') for key, quote in self.engine.quotes.items()}
        self.fence = _OrderCacheFence()
        self.gateway = ManualExecutionGateway(case.adapter, self.fence)
        self.engine.gateways = {ref: self.gateway for ref in self.engine.gateways}
        accounts = tuple(SinopacAccountView(ref, '***' + ref, next(iter(case.adapter.capabilities[ref].markets)), True, True) for ref in self.engine.gateways)
        self.owner_view = SinopacConnectionView(environment=SIM, phase='CONNECTED', generation=case.scope.connection_generation, revision=3, accounts=accounts)
        selected = tuple(sorted(self.engine.gateways))
        self.owner = SimpleNamespace(
            preferences=SimpleNamespace(check_selection=lambda sel: None),
            lock=RLock(),
            snapshot=lambda: self.owner_view,
            _view=self.owner_view,
            selected=selected,
            shared=case.owner,
            session=SimpleNamespace(connected=True),
            query_ready=True,
            settings_error='',
        )
        self.manual_runtime_stub = SimpleNamespace(
            owner=self.owner,
            stamp=(self.owner_view.generation, 3, selected, case.owner),
            protective_stamp=None,
            error='',
            unrecognized=False,
            quote_refusals={},
            observed=(),
        )
        if not getattr(case.native, '_review_working_hooked', False):
            original_place = case.native.place_order

            def audited_place(*args, **kwargs):
                try:
                    return original_place(*args, **kwargs)
                finally:
                    self._track_working()

            case.native.place_order = audited_place
            case.native._review_working_hooked = True
        self.bundle = SimpleNamespace(
            lock=RLock(),
            launch=SimpleNamespace(root=self.root, environment=SIM),
            engine=self.engine,
            sinopac_connection=self.owner,
            manual_runtime=self.manual_runtime_stub,
            market_terminal=SimpleNamespace(now=self.clock.now, session=SimpleNamespace(connected=True), index_freshness=lambda: 'LIVE'),
            research_strategies=SimpleNamespace(settlement_days=lambda: frozenset()),
            shadow=None,
            kline_store=None,
            loop_faults=LoopFaults(),
            closing=False,
            resources_closed=False,
            control_failed=False,
        )
        self.runtime = AutomaticRuntime(self.bundle)
        self.engine.automatic_observation_validator = self.runtime.validate_observation
        self.engine.automatic_entry_validator = self.runtime.validate_entry
        self.engine.automatic_submission_guard = self.runtime.submission_guard
        self.engine.automatic_owner_stamp = self.runtime.owner_stamp
        self._init_notices()

    def _init_notices(self):
        notice_path = self.root / 'notices.sqlite3'
        self.notice_store = NoticeStore(notice_path)
        self.addCleanup(self.notice_store.close)
        days = tuple(row.trade_date for row in built_in_calendar().sessions if row.kind == 'DAY')
        self.notice_center = NoticeCenter(self.notice_store, days)
        self.notice_reader = NoticeReader(self.bundle)

    def look_notices(self):
        self.notice_reader.look(self.notice_center)
        return self.notice_center.board(NoticeQuery(), 'RECORDING').notices

    def active_notices(self):
        return tuple(row for row in self.look_notices() if row.ended_at is None)

    def deploy(
        self,
        *,
        stock: bool = False,
        intraday: bool = False,
        side: Side = Side.BUY,
        contracts: int = 1,
        stop_fraction: D = D('.001'),
        interval: str = '1m',
        name: str = 'review-auto',
        allocation: D | None = None,
    ):
        spec = self.stock if stock else self.case.spec
        account = 'stock-alias' if stock else 'future-alias'
        kind = HoldingKind.INTRADAY if intraday else HoldingKind.CUSTOM
        capital = next(book.capital for book in self.engine.state.manual_books if book.account_ref == account)
        alloc = capital if allocation is None else allocation
        form = StrategyForm(
            name,
            spec.market,
            kind,
            0,
            0 if intraday else 10,
            side,
            spec.instrument_id,
            account,
            SIM,
            alloc,
            D('.02'),
            'BUY_AND_HOLD',
        )
        parameters = StrategyParameters(
            interval,
            stop_fraction,
            D('25000') if stock else alloc,
            contracts=contracts,
            stock_intraday_enabled=intraday and stock,
            stock_intraday_confirmed=intraday and stock,
            instrument_rule='EXACT',
        )
        reference = self.engine.create_strategy(form, parameters)
        with self.engine.lock:
            self.engine.validate_strategy(reference)
            run_research(self.engine, reference, self.engine.history[spec.instrument_id])
            self.engine.deploy(reference)
            for ref in self.engine.gateways:
                if not any(row.account_ref == ref and row.trade_date == self.engine.state.trading_day for row in self.engine.state.account_daily_baselines):
                    self.engine._persist(
                        'offline_zero_genesis_proof', replace(self.engine.state, account_daily_baselines=seed_account_baseline(self.engine, ref))
                    )
                if not any(row.account_ref == ref and row.trade_date == self.engine.state.trading_day for row in self.engine.state.preflight):
                    record_preflight(self.engine, ref, PreflightFacts(True, True, True, None, True, True, True))
        return self.engine.strategy(reference)

    def set_quote(self, instrument_id: str, bid: D, ask: D, last: D | None = None):
        now = self.clock.now()
        last_price = bid if last is None else last
        self.engine.quote(Quote(instrument_id, bid, ask, last_price, now, now, now.date(), source='SHIOAJI'))

    def refresh(self, *, tolerate_error: bool = False):
        now = self.clock.now()
        for key, quote in tuple(self.engine.quotes.items()):
            self.engine.quote(replace(quote, source_at=now, received_at=now, trade_date=now.date()))
        try:
            observations = tuple(self.case.adapter.observe_manual(ref, cursor(self.engine, ref)) for ref in self.engine.gateways)
            self.manual_runtime_stub.observed = observations
            self.case.service.adopt(observations)
            self.manual_runtime_stub.error = ''
            self.manual_runtime_stub.protective_stamp = None
        except Exception as error:
            self.manual_runtime_stub.error = getattr(error, 'code', 'operation_failed')
            self.manual_runtime_stub.protective_stamp = (
                self.manual_runtime_stub.stamp
                if getattr(self.case.service, 'protective_batch_failed', False) and getattr(self.engine, 'manual_protective_observations', None)
                else None
            )
            if not tolerate_error:
                raise
        self._track_working()

    def broker_working_exits(self, lot_id: str | None = None):
        exit_by_tag = {order_tag(o.order_id): o.plan.exit_lot_id for o in self.engine.state.orders if o.plan.reduce_only}
        exit_by_ref = {o.broker_ref: o.plan.exit_lot_id for o in self.engine.state.orders if o.plan.reduce_only and o.broker_ref}
        matched = []
        for trade in self.case.native.trades:
            if trade.status.status not in ('PendingSubmit', 'PreSubmitted', 'Submitted', 'PartFilled'):
                continue
            owner_lot = exit_by_tag.get(getattr(trade.order, 'custom_field', '')) or exit_by_ref.get(getattr(trade.order, 'id', ''))
            if owner_lot and (lot_id is None or owner_lot == lot_id):
                matched.append((owner_lot, trade))
        return tuple(matched)

    def _track_working(self):
        local_counts = Counter(o.plan.exit_lot_id for o in self.engine.state.orders if o.plan.reduce_only and o.status in ACTIVE)
        local_max = max(local_counts.values(), default=0)
        broker_counts = Counter(owner_lot for owner_lot, _trade in self.broker_working_exits())
        broker_max = max(broker_counts.values(), default=0)
        self.max_broker_working_exits = max(self.max_broker_working_exits, broker_max)
        self.max_working_exits = max(self.max_working_exits, local_max, broker_max)

    def step_time(self, moment: datetime, *, bid: D | None = None, ask: D | None = None, last: D | None = None, tolerate_error: bool = False):
        self.clock.value = moment
        if bid is not None and ask is not None:
            self.set_quote(self.case.spec.instrument_id, bid, ask, last)
        self.refresh(tolerate_error=tolerate_error)

    def at(self, hour: int, minute: int = 0, second: int = 0, *, microsecond: int = 0, tolerate_error: bool = False):
        session = calendar_for_instrument(self.engine.calendar, self.case.spec).day_session(self.engine.state.trading_day)
        self.clock.value = session.opens_at.replace(hour=hour, minute=minute, second=second, microsecond=microsecond)
        self.refresh(tolerate_error=tolerate_error)

    def bar(self, *, stock: bool = False, final: bool = True, end: datetime | None = None):
        spec = self.stock if stock else self.case.spec
        bar_end = end or self.clock.now().replace(second=0, microsecond=0)
        price = D('20') if stock else D('25000')
        return LiveBar(spec.instrument_id, bar_end - timedelta(minutes=1), bar_end, bar_end.date(), 'DAY', price, price, price, price, 1000, final=final)

    def pump(self, bars: tuple[LiveBar, ...] = ()):
        if bars:
            self.runtime._enqueue(bars)
        self.runtime.pump()
        self._track_working()

    def placed(self) -> int:
        return sum(row[0] == 'place_order' for row in self.case.native._seen)

    def cancels(self) -> int:
        return sum(row[0] == 'cancel_order' for row in self.case.native._seen)

    def exit_orders(self, lot_id: str | None = None):
        return tuple(o for o in self.engine.state.orders if o.plan.reduce_only and (lot_id is None or o.plan.exit_lot_id == lot_id))

    def open_and_fill(
        self,
        *,
        stock: bool = False,
        intraday: bool = False,
        side: Side = Side.BUY,
        contracts: int = 1,
        stop_fraction: D = D('.001'),
        minute: int = 1,
    ):
        record = self.deploy(stock=stock, intraday=intraday, side=side, contracts=contracts, stop_fraction=stop_fraction)
        if self.engine.state.automatic.auto_paused:
            automatic.resume_automatic(self.engine)
        self.at(9, minute)
        before = self.placed()
        self.pump((self.bar(stock=stock),))
        self.assertEqual(self.placed(), before + 1, self.engine.state.automatic)
        trade = self.case.native.trades[-1]
        self.case.native.fill(trade, trade.order.quantity, D('20') if stock else D('25000'))
        self.refresh()
        return record, self.engine.state.positions[-1]

    def restart_engine(self, *, reconcile: bool = True):
        """Reopen a fresh TradingEngine, ManualTradingService and ShioajiAdapter on the same ledger and fake broker."""
        self.assertIsNotNone(self._ledger, 'restart_engine requires a SQLite-backed harness (pass futures_capital != 40000 or set up ledger)')
        old = self.engine
        case = self.case
        adapter = ShioajiAdapter(
            case.execution,
            case.clock,
            SIM,
            dict(case.adapter.accounts),
            tuple(case.adapter.bindings.values()),
            tuple(case.adapter.capabilities.values()),
            dict(case.adapter.allocations),
            sdk_version='1.7.9',
            read_only=False,
            execution_enabled=True,
            share_unit='Share',
        )
        adapter.attach_authenticated()
        case.adapter = adapter
        self.fence = _OrderCacheFence()
        self.gateway = ManualExecutionGateway(adapter, self.fence)
        gateways = {ref: self.gateway for ref in old.gateways}
        from quantlab.trading.application.engine import TradingEngine

        reopened = TradingEngine(
            self._ledger,
            case.clock,
            old.calendar,
            old.catalog,
            gateways,
            configuration=old.configuration,
            ownership_clock=lambda: datetime.now(timezone.utc),
            fees=old.fees,
            source_profile=old.profile,
            historical_bars=dict(old.history),
        )
        adapter.account_sequences.update({row.account_ref: row.sequence for row in reopened.state.cursors if row.account_ref in adapter.accounts})
        for order in reopened.state.orders:
            ref = order.broker_ref or (PENDING_PREFIX + order.order_id if order.status is OrderStatus.UNKNOWN else '')
            if ref:
                from quantlab.trading.ports.contracts import BrokerOrder

                adapter.orders[order.order_id] = BrokerOrder(order.order_id, order.plan, order.filled, order.average_price, order.status, ref, case.clock.now())
        for quote in old.quotes.values():
            reopened.quote(replace(quote, source_at=case.clock.now(), received_at=case.clock.now(), trade_date=case.clock.now().date()))
        case.engine = self.engine = reopened
        case.service = ManualTradingService(
            reopened,
            validate_scope=case.validate_scope,
            limits=tuple(case.service.limits.values()),
            cost_source=case.service.cost_source,
            margin_source=case.service.margin_source,
        )
        self._wire_runtime()
        if reconcile:
            self.refresh()
            automatic.reconcile_automatic(self.engine)


class S1PendingSubmitAcceptanceTests(ReviewSimHarness):
    """Acceptance rows S1-1 through S1-11."""

    def test_s1_1_entry_pending_submit_then_submitted_then_filled(self):
        self.deploy()
        automatic.resume_automatic(self.engine)
        self.at(9, 1, 0)
        self.case.native.place_mode = 'PendingSubmit'
        before = self.placed()
        self.pump((self.bar(),))
        self.assertEqual(self.placed(), before + 1)
        order = self.engine.state.orders[-1]
        self.assertEqual(order.status, OrderStatus.SUBMITTING)
        self.assertTrue(order.broker_ref)
        self.assertFalse(self.engine.state.stopped)
        self.assertFalse(self.engine.state.automatic.auto_paused)
        self.assertNotIn('outcome_unknown', self.engine.state.issues)

        # 1 second later: broker transitions PendingSubmit -> Submitted.
        self.case.native.trades[-1].status.status = 'Submitted'
        self.at(9, 1, 1)
        self.pump()
        order = self.engine.state.orders[-1]
        self.assertEqual(order.status, OrderStatus.ACCEPTED)
        self.assertFalse(self.engine.state.stopped)
        self.assertFalse(self.engine.state.automatic.auto_paused)
        self.assertEqual(self.engine.state.automatic.evaluations[0].phase, 'COMPLETED')

        # Order fills: position booked, total 1 order sent, never paused/stopped.
        self.case.native.fill(self.case.native.trades[-1], 1, D('25000'))
        self.at(9, 1, 2)
        self.pump()
        self.assertEqual(self.placed(), before + 1)
        self.assertFalse(self.engine.state.stopped)
        self.assertFalse(self.engine.state.automatic.auto_paused)
        self.assertEqual(sum(lot.quantity for lot in self.engine.state.positions), 1)

    def test_s1_2_pending_submit_direct_to_filled_cancelled_failed(self):
        for target_status in ('Filled', 'Cancelled', 'Failed'):
            with self.subTest(target_status=target_status):
                self.setUp()
                self.deploy()
                automatic.resume_automatic(self.engine)
                self.at(9, 1, 0)
                self.case.native.place_mode = 'PendingSubmit'
                before = self.placed()
                self.pump((self.bar(),))
                self.assertEqual(self.engine.state.orders[-1].status, OrderStatus.SUBMITTING)
                self.assertFalse(self.engine.state.automatic.auto_paused)

                trade = self.case.native.trades[-1]
                if target_status == 'Filled':
                    self.case.native.fill(trade, 1, D('25000'))
                else:
                    trade.status.status = target_status
                self.at(9, 1, 1)
                self.pump()
                order = self.engine.state.orders[-1]
                expected = {'Filled': OrderStatus.FILLED, 'Cancelled': OrderStatus.CANCELED, 'Failed': OrderStatus.REJECTED}[target_status]
                self.assertEqual(order.status, expected)
                self.assertEqual(self.placed(), before + 1)
                self.assertFalse(self.engine.state.stopped)
                self.assertFalse(self.engine.state.automatic.auto_paused)
                self.assertEqual(order.reservation.cash, D('0'))
                if target_status == 'Filled':
                    self.assertEqual(sum(lot.quantity for lot in self.engine.state.positions), 1)
                else:
                    self.assertEqual(sum(lot.quantity for lot in self.engine.state.positions), 0)
                    self.assertEqual(order.reservation.risk, D('0'))
                    self.assertEqual(order.reservation.quantity, 0)

    def test_s1_3_pending_submit_9_9s_waiting_10s_unknown_stop_and_notice(self):
        self.deploy()
        automatic.resume_automatic(self.engine)
        self.at(9, 1, 0)
        self.look_notices()
        self.case.native.place_mode = 'PendingSubmit'
        self.pump((self.bar(),))
        self.assertEqual(self.engine.state.orders[-1].status, OrderStatus.SUBMITTING)

        # At 9.9 seconds: still waiting, not stopped, not paused, no urgent notice.
        self.at(9, 1, 9, microsecond=900_000)
        self.pump()
        self.assertEqual(self.engine.state.orders[-1].status, OrderStatus.SUBMITTING)
        self.assertFalse(self.engine.state.stopped)
        self.assertFalse(self.engine.state.automatic.auto_paused)
        self.assertEqual([n for n in self.active_notices() if n.level == 'URGENT'], [])

        # At 10.0 seconds: becomes UNKNOWN, engine stops, automatic pauses, urgent notice emitted.
        self.at(9, 1, 10, tolerate_error=True)
        self.pump()
        self.assertEqual(self.engine.state.orders[-1].status, OrderStatus.UNKNOWN)
        self.assertTrue(self.engine.state.stopped)
        self.assertTrue(self.engine.state.automatic.auto_paused)
        self.assertIn('outcome_unknown', self.engine.state.issues)
        urgent = [n for n in self.active_notices() if n.level == 'URGENT']
        self.assertTrue(any(n.code == 'ORDER_UNKNOWN' for n in urgent), urgent)

        # Inactive must still map immediately to UNKNOWN.
        from quantlab.trading.adapters.shioaji.mapping import STATUS_MAP

        self.assertEqual(STATUS_MAP['Inactive'], OrderStatus.UNKNOWN)
        self.assertEqual(STATUS_MAP['PendingSubmit'], OrderStatus.SUBMITTING)

    def _run_forced_window(self, *, pending_first: bool) -> int:
        self.setUp()
        _, lot = self.open_and_fill(intraday=True)
        self.case.native.place_mode = 'PendingSubmit' if pending_first else 'Submitted'
        session = calendar_for_instrument(self.engine.calendar, self.case.spec).day_session(self.engine.state.trading_day)
        start = session.opens_at.replace(hour=13, minute=35, second=0)
        for sec in range(0, 8 * 60 + 1, 5):
            now = start + timedelta(seconds=sec)
            if pending_first:
                for trade in self.case.native.trades:
                    if trade.status.status == 'PendingSubmit':
                        trade.status.status = 'Submitted'
            self.step_time(now)
            self.pump()
            if self.cancels() and any(o.status is OrderStatus.CANCEL_PENDING for o in self.engine.state.orders):
                self.step_time(now + timedelta(seconds=1))
                self.pump()
        self.assertLessEqual(self.max_working_exits, 1)
        return len(self.exit_orders(lot.lot_id))

    def test_s1_4_forced_exit_pending_submit_then_submitted_matches_control(self):
        control_count = self._run_forced_window(pending_first=False)
        pending_count = self._run_forced_window(pending_first=True)
        self.assertGreaterEqual(control_count, 10)
        self.assertLessEqual(abs(pending_count - control_count), 1, (pending_count, control_count))

    def test_s1_5_forced_exit_pending_submit_over_10s_recovers_when_healthy_query_confirms(self):
        _, lot = self.open_and_fill(intraday=True)
        self.case.native.place_mode = 'PendingSubmit'
        self.at(13, 35, 0)
        self.pump()
        first_exit = self.exit_orders(lot.lot_id)[-1]
        self.assertEqual(first_exit.status, OrderStatus.SUBMITTING)
        self.assertTrue(first_exit.broker_ref)

        # Wait past 10 seconds -> turns UNKNOWN.
        self.at(13, 35, 11, tolerate_error=True)
        self.pump()
        first_exit = self.exit_orders(lot.lot_id)[-1]
        self.assertEqual(first_exit.status, OrderStatus.UNKNOWN)
        self.assertIn('order_result_unknown', self.engine.state.automatic.reasons)

        # Broker confirms order #1 is Submitted (has broker order ref) via healthy query; NO manual reconcile.
        self.case.native.trades[-1].status.status = 'Submitted'
        self.case.native.place_mode = 'Submitted'
        self.at(13, 35, 12)
        self.pump()
        self.assertEqual(self.exit_orders(lot.lot_id)[-1].status, OrderStatus.ACCEPTED)

        # At 13:35:31 -> cancels #1, confirms CANCELED, and automatically resends #2 without manual intervention.
        self.at(13, 35, 31)
        self.pump()
        self.assertEqual(self.cancels(), 2)  # 1 diagnostic + 1 forced exit cancel
        self.at(13, 35, 32)
        self.pump()
        exits = self.exit_orders(lot.lot_id)
        self.assertEqual(len(exits), 2)
        self.assertEqual(exits[-1].status, OrderStatus.ACCEPTED)
        self.assertLessEqual(self.max_working_exits, 1)

        # Fill #2 -> flat.
        self.case.native.fill(self.case.native.trades[-1], 1, D('25000'))
        self.at(13, 35, 35)
        self.pump()
        self.assertEqual(sum(p.quantity for p in self.engine.state.positions), 0)
        self.assertLessEqual(self.max_broker_working_exits, 1)

    def test_s1_5b_forced_exit_recovery_survives_restart_without_manual(self):
        for restart_before_confirm in (False, True):
            with self.subTest(restart_before_confirm=restart_before_confirm):
                self.setUp()
                self.setup_sim(futures_capital=D('95000'), use_ledger=True)
                _, lot = self.open_and_fill(intraday=True)
                session = calendar_for_instrument(self.engine.calendar, self.case.spec).day_session(self.engine.state.trading_day)
                t0 = session.opens_at.replace(hour=13, minute=35, second=0)

                self.case.native.place_mode = 'PendingSubmit'
                self.step_time(t0)
                self.pump()
                self.assertEqual(self.exit_orders(lot.lot_id)[-1].status, OrderStatus.SUBMITTING)
                self.assertTrue(self.exit_orders(lot.lot_id)[-1].broker_ref)

                # Wait > 10s -> turns UNKNOWN with broker_ref persisted in ledger.
                self.step_time(t0 + timedelta(seconds=11), tolerate_error=True)
                self.pump()
                self.assertEqual(self.exit_orders(lot.lot_id)[-1].status, OrderStatus.UNKNOWN)
                self.assertIn('order_result_unknown', self.engine.state.automatic.reasons)

                if restart_before_confirm:
                    self.clock.value = t0 + timedelta(seconds=12)
                    self.restart_engine(reconcile=False)
                    self.case.native.trades[-1].status.status = 'Submitted'
                    self.case.native.place_mode = 'Submitted'
                    self.step_time(t0 + timedelta(seconds=13), tolerate_error=True)
                    self.pump()
                else:
                    self.case.native.trades[-1].status.status = 'Submitted'
                    self.case.native.place_mode = 'Submitted'
                    self.step_time(t0 + timedelta(seconds=12))
                    self.pump()
                    self.clock.value = t0 + timedelta(seconds=15)
                    self.restart_engine(reconcile=False)
                    self.step_time(t0 + timedelta(seconds=16), tolerate_error=True)
                    self.pump()

                # Must automatically cancel and resend after restart without manual reconcile/resume.
                for sec in (31, 32, 62, 63):
                    self.step_time(t0 + timedelta(seconds=sec), tolerate_error=True)
                    self.pump()
                exits = self.exit_orders(lot.lot_id)
                self.assertGreaterEqual(len(exits), 2, 'forced exit must reprice after restart without manual recovery')
                self.assertEqual(exits[-1].status, OrderStatus.ACCEPTED)
                self.assertEqual(len(self.broker_working_exits(lot.lot_id)), 1)
                self.assertLessEqual(self.max_broker_working_exits, 1)

                # Fill latest forced exit -> flat.
                self.case.native.fill(self.case.native.trades[-1], 1, D('25000'))
                self.step_time(t0 + timedelta(seconds=65), tolerate_error=True)
                self.pump()
                self.assertEqual(sum(p.quantity for p in self.engine.state.positions), 0)

    def test_s1_5c_unrelated_unknown_or_slow_entry_does_not_block_first_forced_exit(self):
        # Subtest 1: unrelated 'order_result_unknown' pause must not block another position's first forced exit or retries.
        with self.subTest('unrelated_unknown_reason'):
            self.setUp()
            _, lot = self.open_and_fill(intraday=True)
            automatic.pause_automatic(self.engine, 'order_result_unknown')
            session = calendar_for_instrument(self.engine.calendar, self.case.spec).day_session(self.engine.state.trading_day)
            t0 = session.opens_at.replace(hour=13, minute=35, second=0)
            self.step_time(t0)
            self.pump()
            self.assertEqual(len(self.exit_orders(lot.lot_id)), 1)
            self.assertEqual(self.exit_orders(lot.lot_id)[0].status, OrderStatus.ACCEPTED)
            self.step_time(t0 + timedelta(seconds=30))
            self.pump()
            self.step_time(t0 + timedelta(seconds=31))
            self.pump()
            self.assertEqual(len(self.exit_orders(lot.lot_id)), 2)
            self.assertLessEqual(self.max_broker_working_exits, 1)

        # Subtest 2: lot's own entry timed out >10s then filled -> must still get its first forced exit at 13:35.
        with self.subTest('own_entry_slow_then_filled'):
            self.setUp()
            self.deploy(intraday=True)
            automatic.resume_automatic(self.engine)
            self.at(9, 1, 0)
            self.case.native.place_mode = 'PendingSubmit'
            self.pump((self.bar(),))
            self.at(9, 1, 11, tolerate_error=True)
            self.pump()
            self.assertIn('order_result_unknown', self.engine.state.automatic.reasons)
            self.case.native.place_mode = 'Submitted'
            self.case.native.fill(self.case.native.trades[-1], 1, D('25000'))
            self.at(9, 1, 15)
            self.pump()
            lot = self.engine.state.positions[-1]
            self.assertEqual(lot.quantity, 1)
            self.at(13, 35, 0, tolerate_error=True)
            self.pump()
            self.assertEqual(len(self.exit_orders(lot.lot_id)), 1)
            self.assertEqual(self.exit_orders(lot.lot_id)[0].status, OrderStatus.ACCEPTED)
            self.assertLessEqual(self.max_broker_working_exits, 1)

        # Subtest 3: two intraday positions (stock Lot A at 13:20 + futures Lot B at 13:35);
        # Lot A's forced exit times out (no broker ref), Lot B still force-exits & resends.
        with self.subTest('second_position_beside_unresolved_forced_unknown'):
            self.setUp()
            self.setup_sim(stock=True)
            self.case.adapter.capabilities['stock-alias'] = replace(self.case.adapter.capabilities['stock-alias'], day_trade=True)
            _, lot_a = self.open_and_fill(stock=True, intraday=True, minute=1)
            _, lot_b = self.open_and_fill(stock=False, intraday=True, minute=2)

            orig_place = self.case.native.place_order
            failed_once = {'done': False}

            def timeout_first_only(contract, order, timeout=30000, cb=None):
                if not failed_once['done']:
                    failed_once['done'] = True
                    raise TimeoutError('lost stock forced exit without broker ref')
                return orig_place(contract, order, timeout=timeout, cb=cb)

            self.case.native.place_order = timeout_first_only
            stock_session = calendar_for_instrument(self.engine.calendar, self.stock).day_session(self.engine.state.trading_day)
            t_stock = stock_session.opens_at.replace(hour=13, minute=20, second=0)
            self.step_time(t_stock, tolerate_error=True)
            self.pump()
            self.assertEqual(len(self.exit_orders(lot_a.lot_id)), 1)
            self.assertEqual(self.exit_orders(lot_a.lot_id)[0].status, OrderStatus.UNKNOWN)
            self.assertEqual(self.exit_orders(lot_a.lot_id)[0].broker_ref, '')

            # At 13:35:00 futures Lot B must still get its first forced exit and resend at 13:35:31; Lot A stays at 1.
            fut_session = calendar_for_instrument(self.engine.calendar, self.case.spec).day_session(self.engine.state.trading_day)
            t_fut = fut_session.opens_at.replace(hour=13, minute=35, second=0)
            self.step_time(t_fut, tolerate_error=True)
            self.pump()
            self.assertEqual(len(self.exit_orders(lot_a.lot_id)), 1)
            self.assertEqual(len(self.exit_orders(lot_b.lot_id)), 1)
            self.assertEqual(self.exit_orders(lot_b.lot_id)[0].status, OrderStatus.ACCEPTED)
            self.assertEqual(len(self.broker_working_exits(lot_b.lot_id)), 1)

            self.step_time(t_fut + timedelta(seconds=31), tolerate_error=True)
            self.pump()
            self.step_time(t_fut + timedelta(seconds=32), tolerate_error=True)
            self.pump()
            self.assertEqual(len(self.exit_orders(lot_a.lot_id)), 1)
            self.assertEqual(len(self.exit_orders(lot_b.lot_id)), 2)
            self.assertEqual(self.exit_orders(lot_b.lot_id)[-1].status, OrderStatus.ACCEPTED)
            self.assertLessEqual(self.max_broker_working_exits, 1)

    def test_s1_6_submit_timeout_no_broker_ref_never_resends(self):
        # Case A: timeout during place_order (no broker ref).
        _, lot = self.open_and_fill(intraday=True)
        self.case.native.place_mode = 'TIMEOUT'
        self.at(13, 35, 0)
        self.pump()
        exits = self.exit_orders(lot.lot_id)
        self.assertEqual(len(exits), 1)
        self.assertEqual(exits[0].status, OrderStatus.UNKNOWN)
        self.assertEqual(exits[0].broker_ref, '')
        self.at(13, 35, 35, tolerate_error=True)
        self.pump()
        self.at(13, 36, 10, tolerate_error=True)
        self.pump()
        self.assertEqual(len(self.exit_orders(lot.lot_id)), 1)

        # Case B: PendingSubmit with empty broker order ref -> immediately UNKNOWN, never resends.
        self.setUp()
        _, lot2 = self.open_and_fill(intraday=True)
        orig_place = self.case.native.place_order

        def place_without_id(contract, order, timeout=30000, cb=None):
            trade = orig_place(contract, order, timeout=timeout, cb=cb)
            trade.order.id = ''
            trade.status.status = 'PendingSubmit'
            return trade

        self.case.native.place_order = place_without_id
        self.at(13, 35, 0)
        self.pump()
        exits2 = self.exit_orders(lot2.lot_id)
        self.assertEqual(len(exits2), 1)
        self.assertEqual(exits2[0].status, OrderStatus.UNKNOWN)
        self.assertEqual(exits2[0].broker_ref, '')
        self.at(13, 35, 35, tolerate_error=True)
        self.pump()
        self.assertEqual(len(self.exit_orders(lot2.lot_id)), 1)

    def test_s1_7_bars_and_daily_signal_during_pending_submit_wait(self):
        # Part A: minute bar arrives while another strategy's order is awaiting PendingSubmit.
        self.setup_sim(stock=True)
        self.deploy(stock=False, name='fut-strat')
        self.deploy(stock=True, name='stk-strat')
        automatic.resume_automatic(self.engine)
        self.at(9, 1, 0)
        self.case.native.place_mode = 'PendingSubmit'
        before = self.placed()
        self.pump((self.bar(stock=False),))
        self.assertEqual(self.placed(), before + 1)
        self.assertEqual(self.engine.state.orders[-1].status, OrderStatus.SUBMITTING)
        self.assertFalse(self.engine.state.automatic.auto_paused)

        # Stock minute bar arrives while futures order is still PendingSubmit (< 10s).
        self.at(9, 1, 2)
        self.pump((self.bar(stock=True, end=self.clock.now().replace(second=0, microsecond=0)),))
        self.assertFalse(self.engine.state.automatic.auto_paused)
        self.assertEqual(self.placed(), before + 1)  # deferred, no new entry while awaiting

        # Futures order confirms Submitted -> next pump evaluates stock bar at most once.
        self.case.native.trades[-1].status.status = 'Submitted'
        self.case.native.place_mode = 'Submitted'
        self.at(9, 1, 3)
        self.pump()
        self.assertFalse(self.engine.state.automatic.auto_paused)
        self.assertEqual(self.placed(), before + 2)
        self.at(9, 1, 4)
        self.pump()
        self.assertEqual(self.placed(), before + 2)  # never double-enters

        # Part B: saved daily signal READY while another order is awaiting PendingSubmit.
        self.setUp()
        self.setup_sim(stock=True)
        stk = self.deploy(stock=True, name='stk-1m')
        daily_rec = self.deploy(stock=False, interval='1d', name='fut-1d')
        automatic.resume_automatic(self.engine)
        calendar = calendar_for_instrument(self.engine.calendar, self.case.spec)
        today = self.engine.state.trading_day
        prev_day = next(row for row in reversed(calendar.sessions) if row.kind == 'DAY' and row.trade_date < today)
        cursor_1d = EvaluationCursor(daily_rec.strategy_id, daily_rec.version, self.case.spec.instrument_id, '1d', prev_day.closes_at)
        intent = daily_claims.create_intent(
            cursor_1d, 'future-alias', 'ENTRY', self.case.spec.instrument_id, '', daily_rec.evidence_hash, calendar, prev_day.closes_at
        )
        with self.engine.lock:
            self.engine._persist(
                'fixture_daily_intent',
                replace(
                    self.engine.state,
                    automatic=replace(self.engine.state.automatic, daily=daily_claims.append_batch(self.engine.state.automatic.daily, (intent,))),
                ),
            )
            self.engine._persist(
                'fixture_daily_open',
                replace(
                    self.engine.state,
                    automatic=replace(self.engine.state.automatic, daily=replace(self.engine.state.automatic.daily, waiting_session=False)),
                ),
            )
        self.at(9, 1, 0)
        self.case.native.place_mode = 'PendingSubmit'
        before = self.placed()
        automatic.on_completed_bars(self.engine, (self.bar(stock=True),))
        self.assertEqual(self.placed(), before + 1)
        self.assertFalse(self.engine.state.automatic.auto_paused)

        # route_daily runs while stock order is awaiting PendingSubmit -> does NOT pause, does NOT dispatch yet.
        self.at(9, 1, 2)
        ran = daily_automatic.route_daily(self.runtime, self.engine, ())
        self.assertFalse(ran)
        self.assertFalse(self.engine.state.automatic.auto_paused)
        self.assertEqual(self.placed(), before + 1)

        # Stock order confirms -> route_daily dispatches daily signal once!
        self.case.native.trades[-1].status.status = 'Submitted'
        self.case.native.place_mode = 'Submitted'
        self.at(9, 1, 3)
        ran = daily_automatic.route_daily(self.runtime, self.engine, ())
        self.assertTrue(ran)
        self.assertFalse(self.engine.state.automatic.auto_paused)
        self.assertEqual(self.placed(), before + 2)
        self.assertEqual(stk.strategy_id, self.engine.state.strategies[0].strategy_id)

    def test_s1_8_other_instrument_stop_fires_in_one_round_during_pending_submit(self):
        self.setup_sim(stock=True)
        # Open a stock position first (on day T, make it sellable so stop can fire).
        _, stock_lot = self.open_and_fill(stock=True)
        with self.engine.lock:
            self.engine._persist(
                'fixture_sellable_stock',
                replace(
                    self.engine.state,
                    positions=tuple(
                        replace(p, sellable_quantity=p.quantity, entry_trade_date=p.entry_trade_date - timedelta(days=3)) if p.lot_id == stock_lot.lot_id else p
                        for p in self.engine.state.positions
                    ),
                    manual_acquisitions=tuple(
                        replace(a, available_on=self.engine.state.trading_day) if a.lot_id == stock_lot.lot_id else a
                        for a in self.engine.state.manual_acquisitions
                    ),
                ),
            )
        self.deploy(stock=False, name='fut-pending')
        self.at(9, 2, 0)
        self.case.native.place_mode = 'PendingSubmit'
        before = self.placed()
        self.pump((self.bar(stock=False),))
        self.assertEqual(self.placed(), before + 1)
        self.assertEqual(self.engine.state.orders[-1].status, OrderStatus.SUBMITTING)

        # Stock drops below stop price while futures entry is awaiting PendingSubmit.
        self.case.native.place_mode = 'Submitted'
        self.at(9, 2, 2)
        self.set_quote(self.stock.instrument_id, D('19.50'), D('19.51'), D('19.50'))
        self.pump()
        # Stock stop-loss fired in 1 round!
        stock_exits = self.exit_orders(stock_lot.lot_id)
        self.assertEqual(len(stock_exits), 1)
        self.assertEqual(stock_exits[0].status, OrderStatus.ACCEPTED)
        # Futures order was neither canceled nor duplicated.
        self.assertEqual(self.cancels(), 1)  # only the initial diagnostic cancel

        # Also check manual PendingSubmit shows submitting text without halting manual book.
        self.setUp()
        self.at(9, 5, 0)
        form, _ = self.case.normal('manual-pending-sub')
        self.case.native.place_mode = 'PendingSubmit'
        receipt = self.case.service.execute(self.case.command(UiAction.SUBMIT_MANUAL, manual_order=form))
        self.assertTrue(receipt.accepted, receipt)
        self.refresh()
        view = self.case.service.snapshot(self.case.scope)
        self.assertFalse(view.halted)
        self.assertIsNotNone(view.pending)
        self.assertEqual(view.pending.status, 'SUBMITTING')
        self.assertIn('傳送中', ui_text('m2m.submitting'))

    def test_s1_9_diagnostic_test_order_pending_submit_then_submitted_cancels_once_and_passes(self):
        self.setup_sim(futures_capital=D('40000'), confirm_test=False)
        self.at(9, 5, 0)
        form = self.case.prepare_test()
        self.case.native.place_mode = 'PendingSubmit'
        receipt = self.case.service.execute(self.case.command(UiAction.TEST_SIM_ORDER, manual_order=form))
        self.assertTrue(receipt.accepted, receipt)
        self.assertEqual(self.cancels(), 0)
        self.assertEqual(self.case.service.snapshot(self.case.scope).test_status, 'PENDING')
        self.assertFalse(self.case.service.snapshot(self.case.scope).halted)

        # Still PendingSubmit at +1s -> still waiting, 0 cancels.
        self.at(9, 5, 1)
        self.assertEqual(self.cancels(), 0)
        self.assertEqual(self.case.service.snapshot(self.case.scope).test_status, 'PENDING')

        # Broker confirms Submitted -> automatically cancels ONCE.
        self.case.native.trades[-1].status.status = 'Submitted'
        self.at(9, 5, 2)
        self.assertEqual(self.cancels(), 1)

        # Next observation confirms Cancelled -> PASSED, total 1 cancel.
        self.at(9, 5, 3)
        self.assertEqual(self.cancels(), 1)
        self.assertEqual(self.case.service.snapshot(self.case.scope).test_status, 'PASSED')

    def test_s1_10_restart_during_pending_submit_becomes_unknown_zero_orders_after_restart(self):
        self.setup_sim(futures_capital=D('95000'), use_ledger=True)
        self.deploy()
        automatic.resume_automatic(self.engine)
        self.at(9, 1, 0)
        self.case.native.place_mode = 'PendingSubmit'
        self.pump((self.bar(),))
        self.assertEqual(self.engine.state.orders[-1].status, OrderStatus.SUBMITTING)
        placed_before = self.placed()

        # Restart process while order is PendingSubmit -> becomes UNKNOWN, 0 orders sent after restart.
        self.clock.value += timedelta(seconds=2)
        self.restart_engine(reconcile=False)
        self.assertEqual(self.engine.state.orders[-1].status, OrderStatus.UNKNOWN)
        self.assertTrue(self.engine.state.stopped)
        self.assertFalse(self.engine.state.reconciled)
        self.pump()
        self.assertEqual(self.placed(), placed_before)

    def test_s1_11_stock_and_futures_repeat_s1_1(self):
        for stock in (False, True):
            with self.subTest(market='STOCK' if stock else 'FUTURES'):
                self.setUp()
                if stock:
                    self.setup_sim(stock=True)
                self.deploy(stock=stock)
                automatic.resume_automatic(self.engine)
                self.at(9, 1, 0)
                self.case.native.place_mode = 'PendingSubmit'
                before = self.placed()
                self.pump((self.bar(stock=stock),))
                self.assertEqual(self.engine.state.orders[-1].status, OrderStatus.SUBMITTING)
                self.assertFalse(self.engine.state.stopped)
                self.assertFalse(self.engine.state.automatic.auto_paused)

                self.case.native.trades[-1].status.status = 'Submitted'
                self.at(9, 1, 1)
                self.pump()
                self.assertEqual(self.engine.state.orders[-1].status, OrderStatus.ACCEPTED)
                self.assertFalse(self.engine.state.automatic.auto_paused)

                self.case.native.fill(self.case.native.trades[-1], 1, D('20') if stock else D('25000'))
                self.at(9, 1, 2)
                self.pump()
                self.assertEqual(self.placed(), before + 1)
                self.assertFalse(self.engine.state.stopped)
                self.assertFalse(self.engine.state.automatic.auto_paused)
                expected_qty = 1000 if stock else 1
                self.assertEqual(sum(p.quantity for p in self.engine.state.positions), expected_qty)


if __name__ == '__main__':
    unittest.main()
