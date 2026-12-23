"""End-to-end v2 application acceptance against durable local exchange faults."""

from contextlib import closing
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
import sqlite3
import tempfile
from threading import Event, Thread
import unittest
from unittest.mock import patch

from quantlab.trading.adapters.simulated.broker import FaultPlan
from quantlab.trading.adapters.storage.ledger import COMPRESSED, Ledger
from quantlab.trading.application.codec import dumps, loads
from quantlab.trading.application.contracts import SettingsForm, StrategyForm, UiAction, UiCommand
from quantlab.trading.application.errors import ERROR_TABLE
from quantlab.trading.application.events import poll_events, reconcile
from quantlab.trading.application.execution import ExecutionService
from quantlab.trading.application.facade import LocalFacade
from quantlab.trading.application.state import AppState
from quantlab.trading.application.workflows import cancel_entries, fill_local_pending, mark_risk, run_research, step
from quantlab.trading.domain.models import Environment, HoldingKind, Market, OrderPlan, OrderStatus, Side
from quantlab.trading.domain.validation import DomainError
from quantlab.trading.ports.contracts import BrokerPosition
from quantlab.trading.runtime.build import create_engine


D = Decimal
WORKSPACE = Path(__file__).resolve().parents[2]
EARLY_WARNING = 2 * 1024 * 1024  # half of the 4 MiB a journal event may hold
NEARLY_FULL = 3 * 1024 * 1024  # new entries stop here


def grow_snapshot(engine, size):
    """Pad the durable state with one inert broker event id, as years of history would."""
    padding = 'x' * (size - len(dumps(engine.state)))
    engine._persist('fixture_history', replace(engine.state, event_ids=(*engine.state.event_ids, padding)))


def failing_append(engine, kind):
    """One failed journal write of that kind: a real storage failure, whose code a nearly full journal shares."""
    append = engine.journal.append

    def write(name, *args, **values):
        if name == kind:
            raise DomainError('journal_failed', 'fixture')
        return append(name, *args, **values)

    return patch.object(engine.journal, 'append', side_effect=write)


class ApplicationLifecycleTests(unittest.TestCase):
    def setUp(self) -> None:
        (WORKSPACE / 't').mkdir(parents=True, exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(prefix='v2-application-', dir=WORKSPACE / 't')
        self.root = Path(self.temp.name)
        self.engine = create_engine(self.root / 'platform')
        self.facade = LocalFacade(self.engine)
        self.command(UiAction.RECONCILE)
        self.command(UiAction.RESUME)

    def tearDown(self) -> None:
        self.close_engine()
        self.temp.cleanup()

    def close_engine(self) -> None:
        if self.engine is not None:
            self.engine.journal.close()
            self.engine.simulation.ledger.close()
            self.engine = None

    def restart(self) -> None:
        self.close_engine()
        self.engine = create_engine(self.root / 'platform')
        self.facade = LocalFacade(self.engine)

    def command(self, action: UiAction, *, accepted: bool = True, **values: object):
        receipt = self.facade.execute(UiCommand(action, self.engine.state.version, **values))
        self.assertEqual(receipt.accepted, accepted, receipt)
        return receipt

    def deploy(
        self, market: Market = Market.STOCK, *, parent: str = '', max_days: int = 5, kind: HoldingKind = HoldingKind.SWING, direction: Side = Side.BUY
    ) -> str:
        spec = next(s for s in self.engine.catalog.instruments if s.market is market)
        account = 'local-stock' if market is Market.STOCK else 'local-futures'
        form = StrategyForm(
            'acceptance-' + market.value,
            market,
            kind,
            0 if kind is HoldingKind.INTRADAY else 3,
            max_days,
            direction,
            spec.instrument_id,
            account,
            Environment.LOCAL,
            D('30000'),
            D('0.02'),
            'BUY_AND_HOLD',
            parent,
        )
        reference = self.command(UiAction.CREATE_STRATEGY, strategy=form).reference
        self.command(UiAction.VALIDATE, target_id=reference)
        self.command(UiAction.RESEARCH, target_id=reference)
        self.command(UiAction.DEPLOY, target_id=reference)
        return reference

    def order_plan(self, reference: str, *, quantity: int | None = None, name: str = 'entry') -> OrderPlan:
        record = self.engine.strategy(reference)
        spec = self.engine.catalog.resolve(record.form.instrument_id)
        quote = self.engine.quotes[spec.instrument_id]
        price = quote.ask if record.form.direction is Side.BUY else quote.bid
        sign = 1 if record.form.direction is Side.BUY else -1
        return OrderPlan(
            name,
            record.form.account_ref,
            Environment.LOCAL,
            spec.instrument_id,
            record.strategy_id,
            record.version,
            record.form.direction,
            quantity or spec.lot_size,
            spec.unit,
            price,
            price - spec.tick_size * 10 * sign,
            False,
            self.engine.clock.now(),
            self.engine.clock.now() + timedelta(seconds=30),
            self.engine.state.version,
        )

    def submit(self, reference: str, *, fault: FaultPlan | None = None, quantity: int | None = None, key: str = 'entry') -> tuple[str, OrderPlan]:
        plan = self.order_plan(reference, quantity=quantity, name=key)
        if fault is not None:
            self.engine.gateways[plan.account_ref].queue_fault(fault)
        order_id = self.engine.submit(plan, self.engine.strategy(reference).policy, key)
        return order_id, plan

    def test_all_three_markets_complete_entry_hold_exit_and_preserve_environment(self) -> None:
        references = [self.deploy(market) for market in Market]
        # Each local market completes a real ledger lifecycle. Two 20k-margin
        # futures plus costs cannot concurrently fit the initial 40k cash account;
        # their shared-capital rejection is verified separately below.
        for index, reference in enumerate(references):
            self.submit(reference, key=f'market-{index}')
            fill_local_pending(self.engine)
            positions = [p for p in self.engine.state.positions if p.quantity]
            self.assertEqual(len(positions), 1)
            for _ in range(3):
                step(self.engine, self.engine.history)
            self.assertIsNotNone(self.engine.exit_lot(positions[0].lot_id))
            fill_local_pending(self.engine)
            self.assertFalse(any(p.quantity for p in self.engine.state.positions))
            self.assertFalse(any(r.quantity for r in self.engine.reservations()))
            resume_receipt = self.facade.execute(UiCommand(UiAction.RESUME, self.engine.state.version))
            self.assertTrue(resume_receipt.accepted, resume_receipt)
        self.assertEqual(len([p for p in self.engine.state.positions if not p.quantity]), 3)
        self.assertTrue(all(o.status is OrderStatus.FILLED for o in self.engine.state.orders))
        self.assertTrue(all(view.environment is Environment.LOCAL for view in self.facade.snapshot().performance))
        self.assertGreater(self.engine.state.costs, 0)

    def test_two_futures_do_not_reuse_the_same_margin_cash(self) -> None:
        index = self.deploy(Market.INDEX_FUTURE)
        future = self.deploy(Market.STOCK_FUTURE)
        self.submit(index, key='index-margin')
        before = self.engine.gateways['local-futures'].submission_count
        with self.assertRaises(DomainError):
            self.submit(future, key='future-margin')
        self.assertEqual(self.engine.gateways['local-futures'].submission_count, before)
        self.assertGreater(self.engine.reservations()[0].cash, D('20000'))

    def test_future_short_lifecycle_and_coincident_exit_signals_reduce_once(self) -> None:
        reference = self.deploy(Market.INDEX_FUTURE, direction=Side.SELL)
        self.submit(reference)
        fill_local_pending(self.engine)
        lot = self.engine.state.positions[0]
        self.assertEqual(lot.direction, Side.SELL)
        for _ in range(3):
            step(self.engine, self.engine.history)
        first = self.engine.exit_lot(lot.lot_id)
        self.assertIsNotNone(first)
        self.assertIsNone(self.engine.exit_lot(lot.lot_id, protective=True))
        self.assertEqual(len([o for o in self.engine.state.orders if o.plan.reduce_only]), 1)
        fill_local_pending(self.engine)
        self.assertEqual(self.engine.state.positions[0].quantity, 0)
        self.assertFalse(self.engine.gateways['local-futures'].remote_state.positions)

    def test_stock_five_trading_days_and_restart_preserve_remote_order_and_policy(self) -> None:
        reference = self.deploy()
        order_id, _ = self.submit(reference)
        fill_local_pending(self.engine)
        original = self.engine.state.positions[0]
        for _ in range(2):
            step(self.engine, self.engine.history)
        self.restart()
        self.assertTrue(self.engine.state.stopped)
        self.assertFalse(self.engine.state.reconciled)
        self.assertEqual(self.engine.state.positions[0].entry_trade_date, original.entry_trade_date)
        self.assertIn(order_id, self.engine.gateways['local-stock'].remote_state.orders)
        self.command(UiAction.RECONCILE)
        for _ in range(3):
            step(self.engine, self.engine.history)
        position = self.engine.state.positions[0]
        self.assertEqual(self.engine.calendar.age(position.entry_trade_date, self.engine.state.trading_day), 5)
        self.assertEqual(position.policy, original.policy)
        self.assertEqual(position.sellable_quantity, position.quantity)
        self.assertIsNotNone(self.engine.exit_lot(position.lot_id))
        fill_local_pending(self.engine)
        remote = self.engine.gateways['local-stock'].snapshot('local-stock')
        self.assertGreater(remote.unsettled_receivables, 0)
        for _ in range(2):
            step(self.engine, self.engine.history)
        self.assertEqual(self.engine.gateways['local-stock'].snapshot('local-stock').unsettled_receivables, 0)

    def test_exact_idempotency_retry_and_conflicting_content(self) -> None:
        reference = self.deploy()
        order_id, plan = self.submit(reference)
        broker = self.engine.gateways[plan.account_ref]
        count = broker.submission_count
        self.assertEqual(self.engine.submit(plan, self.engine.strategy(reference).policy, 'entry'), order_id)
        self.assertEqual(broker.submission_count, count)
        with self.assertRaises(DomainError) as raised:
            self.engine.submit(replace(plan, limit_price=plan.limit_price + D('0.05')), self.engine.strategy(reference).policy, 'entry')
        self.assertEqual(raised.exception.code, 'state_conflict')
        self.assertEqual(broker.submission_count, count)

    def test_unknown_after_accept_durable_restart_and_query_without_resubmit(self) -> None:
        reference = self.deploy()
        order_id, plan = self.submit(reference, fault=FaultPlan(unknown_after_accept=True))
        self.assertEqual(self.engine.state.orders[0].status, OrderStatus.UNKNOWN)
        reservation = self.engine.reservations()[0]
        self.assertGreater(reservation.cash, 0)
        self.assertGreater(reservation.risk, 0)
        self.assertEqual(self.engine.submit(plan, self.engine.strategy(reference).policy, 'entry'), order_id)
        self.restart()
        broker = self.engine.gateways['local-stock']
        self.assertIn(order_id, broker.remote_state.orders)
        self.command(UiAction.RECONCILE)
        self.assertEqual(self.engine.state.orders[0].status, OrderStatus.ACCEPTED)
        self.assertEqual(broker.submission_count, 0)
        self.assertEqual(len(broker.remote_state.orders), 1)

    def test_partial_fill_cancel_retains_owned_risk_and_releases_only_remainder(self) -> None:
        reference = self.deploy()
        order_id, plan = self.submit(reference, fault=FaultPlan(partial_quantity=1000), quantity=2000)
        poll_events(self.engine)
        before = self.engine.state.orders[0].reservation
        self.assertEqual(self.engine.state.positions[0].quantity, 1000)
        service = ExecutionService(self.engine.gateways[plan.account_ref], self.engine._persist, self.engine.fence, self.engine.clock.now)
        service.cancel(self.engine.state, order_id)
        poll_events(self.engine)
        order = self.engine.state.orders[0]
        self.assertEqual(order.status, OrderStatus.CANCELED)
        self.assertEqual(order.filled, 1000)
        self.assertEqual(order.reservation.quantity, 1000)
        self.assertEqual(order.reservation.cash, 0)
        self.assertGreater(order.reservation.risk, 0)
        self.assertLess(order.reservation.risk, before.risk)
        required = self.engine.fees.loss_at_stop(self.engine.catalog.resolve(plan.instrument_id), plan.limit_price, plan.stop_price, order.filled, plan.side)
        self.assertGreaterEqual(order.reservation.risk, required)

    def test_partial_cancel_fill_race_cannot_erase_filled_position(self) -> None:
        reference = self.deploy()
        order_id, plan = self.submit(reference, fault=FaultPlan(partial_quantity=1000, cancel_fill_race=True), quantity=2000)
        poll_events(self.engine)
        ExecutionService(self.engine.gateways[plan.account_ref], self.engine._persist, self.engine.fence, self.engine.clock.now).cancel(
            self.engine.state, order_id
        )
        poll_events(self.engine)
        self.assertEqual(self.engine.state.orders[0].status, OrderStatus.FILLED)
        self.assertEqual(self.engine.state.orders[0].filled, plan.quantity)
        self.assertEqual(self.engine.state.positions[0].quantity, plan.quantity)

    def test_exit_of_partial_fill_does_not_release_unfilled_entry_cash(self) -> None:
        reference = self.deploy()
        broker = self.engine.gateways['local-stock']
        broker.capabilities = replace(broker.capabilities, day_trade=True)
        entry_id, plan = self.submit(reference, fault=FaultPlan(partial_quantity=1000), quantity=2000)
        poll_events(self.engine)
        prior_cash = self.engine.state.orders[0].reservation.cash
        self.assertGreater(prior_cash, 0)
        exit_id = self.engine.exit_lot(self.engine.state.positions[0].lot_id, protective=True)
        exit_order = next(o for o in self.engine.state.orders if o.order_id == exit_id)
        spec = self.engine.catalog.resolve(plan.instrument_id)
        fee = self.engine.fees.transaction(spec, exit_order.plan.side, exit_order.plan.limit_price, 1000)
        self.engine.simulation.fill(plan.account_ref, exit_id, 1000, exit_order.plan.limit_price, fee)
        self.engine.simulation.persist_remote()
        poll_events(self.engine)
        entry = next(o for o in self.engine.state.orders if o.order_id == entry_id)
        self.assertEqual(entry.filled, 1000)
        self.assertEqual(entry.status, OrderStatus.PARTIALLY_FILLED)
        self.assertEqual(entry.reservation.quantity, 1000)
        self.assertEqual(entry.reservation.cash, prior_cash)
        self.assertEqual(self.engine.state.positions[0].quantity, 0)

    def test_duplicate_events_do_not_duplicate_fills_and_accounts_are_independent(self) -> None:
        stock = self.deploy()
        future = self.deploy(Market.INDEX_FUTURE)
        self.submit(stock, fault=FaultPlan(duplicate_event=True), key='stock')
        self.submit(future, fault=FaultPlan(duplicate_event=True), key='future')
        fill_local_pending(self.engine)
        self.assertEqual(sorted(p.quantity for p in self.engine.state.positions), [1, 1000])
        state = self.engine.state
        poll_events(self.engine)
        self.assertEqual(self.engine.state, state)

    def test_sequence_gap_quarantines_and_query_reconstructs_missing_fill(self) -> None:
        reference = self.deploy()
        order_id, plan = self.submit(reference, fault=FaultPlan(drop_event=True))
        broker = self.engine.gateways[plan.account_ref]
        fee = self.engine.fees.transaction(self.engine.catalog.resolve(plan.instrument_id), plan.side, plan.limit_price, plan.quantity)
        self.engine.simulation.fill(plan.account_ref, order_id, plan.quantity, plan.limit_price, fee)
        self.engine.simulation.persist_remote()
        with self.assertRaises(DomainError):
            poll_events(self.engine)
        self.assertTrue(self.engine.state.stopped)
        self.assertFalse(self.engine.state.reconciled)
        reconcile(self.engine)
        self.assertEqual(self.engine.state.positions[0].quantity, plan.quantity)
        self.assertEqual(broker.submission_count, 1)

    def test_out_of_order_events_quarantine_without_double_bookkeeping(self) -> None:
        reference = self.deploy()
        order_id, plan = self.submit(reference)
        broker = self.engine.gateways[plan.account_ref]
        self.engine.simulation.fill(plan.account_ref, order_id, plan.quantity, plan.limit_price, D('20'))
        broker.reorder_events(tuple(reversed(tuple(e.sequence for e in broker.remote_state.events))))
        with self.assertRaises(DomainError):
            poll_events(self.engine)
        self.assertFalse(self.engine.state.positions)
        self.assertFalse(self.engine.state.reconciled)
        reconcile(self.engine)
        self.assertEqual(self.engine.state.positions[0].quantity, plan.quantity)

    def test_terminal_rejection_cannot_be_revived_by_later_acceptance_event(self) -> None:
        reference = self.deploy()
        _, plan = self.submit(reference, fault=FaultPlan(reject=True))
        broker = self.engine.gateways[plan.account_ref]
        poll_events(self.engine)
        first = broker.remote_state.events[-1]
        broker.remote_state.events.append(replace(first, event_id='inconsistent-late-accept', sequence=first.sequence + 1, status=OrderStatus.ACCEPTED))
        with self.assertRaises(DomainError):
            poll_events(self.engine)
        self.assertEqual(self.engine.state.orders[0].status, OrderStatus.REJECTED)
        self.assertFalse(self.engine.reservations())
        self.assertFalse(self.engine.state.reconciled)

    def test_reused_event_identity_with_different_economics_is_quarantined(self) -> None:
        reference = self.deploy()
        _, plan = self.submit(reference)
        broker = self.engine.gateways[plan.account_ref]
        poll_events(self.engine)
        first = broker.remote_state.events[-1]
        # The transport has delivered a different event under an already-used
        # identity. This is not an exact duplicate and cannot be silently ignored.
        broker.remote_state.events.append(
            replace(
                first,
                sequence=first.sequence + 1,
                status=OrderStatus.FILLED,
                cumulative_quantity=plan.quantity,
                last_fill_quantity=plan.quantity,
                last_fill_price=plan.limit_price,
            )
        )
        with self.assertRaises(DomainError):
            poll_events(self.engine)
        self.assertFalse(self.engine.state.positions)
        self.assertFalse(self.engine.state.reconciled)

    def test_external_mobile_order_and_position_freeze_scope_and_are_never_flattened(self) -> None:
        reference = self.deploy()
        broker = self.engine.gateways['local-stock']
        external_plan = self.order_plan(reference, name='external')
        broker.submit(external_plan, 'mobile-unfilled')
        self.command(UiAction.RECONCILE, accepted=False)
        self.assertIn('external_order_difference', self.engine.state.issues)
        broker.cancel('mobile-unfilled')
        broker.external_position(BrokerPosition('local-stock', external_plan.instrument_id, 2000, 2000, external_plan.unit, D('10'), 'EXTERNAL'))
        self.command(UiAction.RECONCILE, accepted=False)
        self.assertIn('external_position_difference', self.engine.state.issues)
        self.assertFalse(self.engine.state.positions)
        before = broker.remote_state.positions[external_plan.instrument_id]
        before_submissions = broker.submission_count
        receipt = self.command(UiAction.FLATTEN, target_id='mobile-unowned', accepted=False)
        self.assertEqual(receipt.code, 'exit_unavailable')
        self.assertEqual(broker.submission_count, before_submissions)
        self.assertEqual(broker.remote_state.positions[external_plan.instrument_id], before)

    def test_today_new_stock_protective_exit_is_explicitly_blocked(self) -> None:
        reference = self.deploy()
        self.submit(reference)
        fill_local_pending(self.engine)
        self.assertIsNone(self.engine.exit_lot(self.engine.state.positions[0].lot_id, protective=True))
        self.assertTrue(self.engine.state.stopped)
        self.assertIn('exit_unavailable', self.engine.state.issues)
        self.assertEqual(len(self.engine.state.orders), 1)

    def test_journal_failure_before_submit_retains_state_and_never_calls_broker(self) -> None:
        reference = self.deploy()
        broker = self.engine.gateways['local-stock']
        plan = self.order_plan(reference)
        prior_orders = self.engine.state.orders
        self.engine.journal.fail_writes = True
        with self.assertRaises(DomainError):
            self.engine.submit(plan, self.engine.strategy(reference).policy, 'disk-full')
        self.assertEqual(broker.submission_count, 0)
        self.assertEqual(self.engine.state.orders, prior_orders)
        self.assertTrue(self.engine.storage_failed)
        self.assertTrue(self.engine.state.stopped)

    def test_journal_failure_after_remote_accept_recovers_without_repeating_submission(self) -> None:
        reference = self.deploy()
        plan = self.order_plan(reference)
        original_append = self.engine.journal.append

        def fail_receipt(kind, *args, **kwargs):
            if kind == 'submission_receipt':
                raise OSError('injected durable write failure after exchange acceptance')
            return original_append(kind, *args, **kwargs)

        with patch.object(self.engine.journal, 'append', fail_receipt), self.assertRaises(DomainError):
            self.engine.submit(plan, self.engine.strategy(reference).policy, 'accept-before-disk-failure')
        remote_ids = tuple(self.engine.gateways['local-stock'].remote_state.orders)
        self.assertEqual(len(remote_ids), 1)
        self.assertEqual(self.engine.state.orders[0].status, OrderStatus.SUBMITTING)
        self.assertTrue(self.engine.storage_failed)
        self.restart()
        self.assertEqual(self.engine.state.orders[0].status, OrderStatus.UNKNOWN)
        self.command(UiAction.RECONCILE)
        self.assertEqual(self.engine.state.orders[0].status, OrderStatus.ACCEPTED)
        self.assertEqual(tuple(self.engine.gateways['local-stock'].remote_state.orders), remote_ids)
        self.assertEqual(self.engine.gateways['local-stock'].submission_count, 0)

    def test_second_writer_and_expired_owner_are_fenced_before_broker_call(self) -> None:
        reference = self.deploy()
        broker = self.engine.gateways['local-stock']
        wall = datetime.now(timezone.utc)
        with self.assertRaises(DomainError):
            Ledger(self.engine.journal.path, 'platform-local', wall)
        newer = Ledger(self.engine.journal.path, 'platform-local', wall + timedelta(seconds=40))
        try:
            with self.assertRaises(DomainError):
                self.engine.submit(self.order_plan(reference), self.engine.strategy(reference).policy, 'stale-owner')
            self.assertEqual(broker.submission_count, 0)
        finally:
            newer.close()

    def test_strategy_new_version_keeps_old_position_policy_until_explicit_transfer(self) -> None:
        reference = self.deploy()
        self.submit(reference)
        fill_local_pending(self.engine)
        old = self.engine.state.positions[0]
        updated = self.deploy(parent=old.strategy_id, max_days=30, kind=HoldingKind.POSITION)
        self.assertEqual(self.engine.state.positions[0].strategy_version, 1)
        self.assertEqual(self.engine.state.positions[0].policy.max_days, 5)
        self.command(UiAction.TRANSFER, target_id=old.lot_id, destination_strategy_id=updated)
        moved = self.engine.state.positions[0]
        self.assertEqual(moved.strategy_version, 2)
        self.assertEqual(moved.policy.max_days, 30)
        self.assertEqual(moved.entry_trade_date, old.entry_trade_date)

    def test_unvalidated_strategy_version_cannot_take_over_existing_position(self) -> None:
        reference = self.deploy()
        self.submit(reference)
        fill_local_pending(self.engine)
        old = self.engine.state.positions[0]
        form = replace(self.engine.strategy(reference).form, parent_strategy_id=old.strategy_id, holding_kind=HoldingKind.POSITION, max_days=30)
        draft_reference = self.command(UiAction.CREATE_STRATEGY, strategy=form).reference
        self.command(UiAction.TRANSFER, target_id=old.lot_id, destination_strategy_id=draft_reference, accepted=False)
        self.assertEqual(self.engine.state.positions[0], old)

    def test_presentation_boundary_rejects_untyped_strategy_and_float_money(self) -> None:
        reference = self.deploy()
        form = self.engine.strategy(reference).form
        for value in ('untyped', replace(form, allocation=1000.0), replace(form, name=123)):
            with self.subTest(value=value):
                self.command(UiAction.CREATE_STRATEGY, strategy=value, accepted=False)

    def test_fresh_quote_does_not_authorize_entry_outside_explicit_market_session(self) -> None:
        reference = self.deploy()
        record = self.engine.strategy(reference)
        current = self.engine.quotes[record.form.instrument_id]
        self.engine.clock.current = self.engine.calendar.day_session(self.engine.state.trading_day).closes_at + timedelta(minutes=1)
        self.engine.quote(replace(current, source_at=self.engine.clock.now(), received_at=self.engine.clock.now(), sequence=current.sequence + 1))
        broker = self.engine.gateways[record.form.account_ref]
        with self.assertRaises(DomainError):
            self.submit(reference, key='closed-session')
        self.assertEqual(broker.submission_count, 0)

    def test_partial_fault_fees_match_remote_cash_and_local_net_pnl(self) -> None:
        reference = self.deploy()
        self.submit(reference, fault=FaultPlan(partial_quantity=1000), quantity=2000)
        poll_events(self.engine)
        order = self.engine.state.orders[0]
        remote = self.engine.gateways['local-stock'].snapshot('local-stock')
        self.assertEqual(remote.equity, D('60000') - order.costs)
        self.assertEqual(self.engine.state.realized_pnl, -order.costs)

    def test_daily_loss_latch_survives_settings_reconciliation_and_restart(self) -> None:
        reference = self.deploy(Market.INDEX_FUTURE)
        self.submit(reference)
        fill_local_pending(self.engine)
        lot = self.engine.state.positions[0]
        current = self.engine.quotes[lot.instrument_id]
        price = current.last - D('1100')
        self.engine.quote(replace(current, bid=price, ask=price + D('1'), last=price, sequence=current.sequence + 1))
        mark_risk(self.engine)
        self.assertIn(self.engine.state.trading_day, self.engine.state.daily_locks)
        self.assertTrue(self.engine.state.stopped)
        self.command(UiAction.SAVE_SETTINGS, settings=SettingsForm(D('60000'), D('40000'), D('0.03')))
        self.assertIn(self.engine.state.trading_day, self.engine.state.daily_locks)
        self.restart()
        self.command(UiAction.RECONCILE)
        self.command(UiAction.RESUME, accepted=False)
        self.assertIn(self.engine.state.trading_day, self.engine.state.daily_locks)

    def test_commit_revalues_existing_loss_before_accepting_new_entry(self) -> None:
        future = self.deploy(Market.INDEX_FUTURE)
        stock = self.deploy()
        self.submit(future)
        fill_local_pending(self.engine)
        lot = self.engine.state.positions[0]
        current = self.engine.quotes[lot.instrument_id]
        price = current.last - D('1100')
        self.engine.quote(replace(current, bid=price, ask=price + D('1'), last=price, sequence=current.sequence + 1))
        with self.assertRaises(DomainError):
            self.submit(stock, key='new-risk-after-loss')
        self.assertIn(self.engine.state.trading_day, self.engine.state.daily_locks)

    def test_restore_old_backup_with_submitting_queue_never_replays_old_command(self) -> None:
        reference = self.deploy()
        plan = self.order_plan(reference)
        original_append = self.engine.journal.append

        def fail_receipt(kind, *args, **kwargs):
            if kind == 'submission_receipt':
                raise OSError('crash before receipt persisted')
            return original_append(kind, *args, **kwargs)

        with patch.object(self.engine.journal, 'append', fail_receipt), self.assertRaises(DomainError):
            self.engine.submit(plan, self.engine.strategy(reference).policy, 'restore-pending')
        saved = self.root / 'backup.sqlite'
        self.engine.journal.backup(saved)
        self.close_engine()
        # Restore only this test's own trading database. The independent exchange
        # ledger remains current, just as a real broker cannot be rolled back.
        target = self.root / 'platform' / 'trading-v2.sqlite'
        target.write_bytes(saved.read_bytes())
        self.engine = create_engine(self.root / 'platform')
        self.facade = LocalFacade(self.engine)
        self.assertEqual(self.engine.state.orders[0].status, OrderStatus.UNKNOWN)
        self.assertFalse(self.engine.state.reconciled)
        self.assertTrue(self.engine.state.stopped)
        self.assertEqual(self.engine.gateways['local-stock'].submission_count, 0)
        self.command(UiAction.RECONCILE)
        self.assertEqual(self.engine.gateways['local-stock'].submission_count, 0)
        self.assertEqual(len(self.engine.gateways['local-stock'].remote_state.orders), 1)

    def test_startup_verifies_the_whole_journal_without_keeping_every_snapshot(self) -> None:
        import sqlite3

        self.deploy()
        expected, original = self.engine.state, Ledger.replay

        def replay(ledger):  # The simulated exchange keeps its own small ledger and still replays it.
            self.assertNotEqual(ledger.path.name, 'trading-v2.sqlite', 'startup must not keep every snapshot')
            return original(ledger)

        with patch.object(Ledger, 'replay', replay):
            self.restart()
        self.assertEqual(self.engine.state.strategies, expected.strategies)
        self.assertEqual(self.engine.state.version, expected.version + 1)
        self.close_engine()
        # Neither the first nor the last event: only reading the complete chain can notice this row.
        with closing(sqlite3.connect(self.root / 'platform' / 'trading-v2.sqlite')) as db:
            db.execute("UPDATE events SET kind='forged' WHERE seq=3")
            db.commit()
        with self.assertRaises(DomainError) as caught:
            create_engine(self.root / 'platform')
        self.assertEqual(caught.exception.code, 'journal_failed')

    def test_nearly_full_journal_refuses_a_new_entry_before_writing_and_never_latches(self) -> None:
        reference = self.deploy()
        broker, text = self.engine.gateways['local-stock'], ERROR_TABLE['journal_failed'].explanation
        self.assertNotIn(text, self.facade.snapshot().issues)
        grow_snapshot(self.engine, NEARLY_FULL)
        before = self.engine.state, self.engine.reservations(), broker.submission_count
        with self.assertRaises(DomainError) as caught:
            self.submit(reference, key='late')
        self.assertEqual(caught.exception.code, 'journal_failed')
        self.assertEqual((self.engine.state, self.engine.reservations(), broker.submission_count), before)
        self.assertFalse(self.engine.storage_failed)
        # Visible before the next signal is lost, but derived: nothing for the user to clear.
        self.assertIn(text, self.facade.snapshot().issues)
        self.assertEqual(self.engine.state.issues, ())
        self.restart()
        self.assertIn(text, self.facade.snapshot().issues)
        self.command(UiAction.RECONCILE)
        self.command(UiAction.RESUME)
        with self.assertRaises(DomainError) as caught:
            self.submit(reference, key='late')
        self.assertEqual(caught.exception.code, 'journal_failed')
        self.engine._persist('fixture_history_removed', replace(self.engine.state, event_ids=()))
        self.assertNotIn(text, self.facade.snapshot().issues)
        self.submit(reference, key='late')
        self.assertEqual(self.engine.state.orders[-1].status, OrderStatus.ACCEPTED)

    def test_the_last_quarter_is_not_spent_on_strategies_or_research(self) -> None:
        reference = self.deploy()
        engine = self.engine
        form = engine.strategy(reference).form
        draft = engine.create_strategy(form)
        engine.validate_strategy(draft)
        bars = engine.history[form.instrument_id]
        with patch('quantlab.trading.application.workflows.dumps', return_value='x' * NEARLY_FULL):
            with self.assertRaises(DomainError) as refused:
                run_research(engine, draft, bars)  # one large result may not jump over the limit either
        self.assertEqual(refused.exception.code, 'journal_failed')
        run_research(engine, draft, bars)
        blob = engine.strategy(draft).research_blob
        grow_snapshot(engine, NEARLY_FULL - len(blob) // 2)
        run_research(engine, draft, bars)  # it replaces a result of the same size, so there is room
        self.assertEqual(engine.strategy(draft).state, 'RESEARCHED')
        grow_snapshot(engine, NEARLY_FULL)
        version = engine.state.version
        with patch('quantlab.trading.application.workflows.research', side_effect=AssertionError('research for nothing')):
            for refused_call in (lambda: engine.create_strategy(form), lambda: engine.clone_strategy(reference), lambda: run_research(engine, draft, bars)):
                with self.assertRaises(DomainError) as refused:
                    refused_call()
                self.assertEqual(refused.exception.code, 'journal_failed')
        self.assertEqual((engine.state.version, engine.storage_failed, engine.strategy(draft).research_blob), (version, False, blob))

    def test_the_limit_is_inclusive_and_also_counts_items_that_could_not_be_read_back(self) -> None:
        engine = self.engine
        engine.snapshot_bytes = NEARLY_FULL - 1
        self.assertFalse(engine.journal_nearly_full)
        engine.snapshot_bytes = NEARLY_FULL
        self.assertTrue(engine.journal_nearly_full)
        engine._persist('fixture_events', replace(engine.state, event_ids=tuple(str(index) for index in range(7499))))
        self.assertFalse(engine.journal_nearly_full)
        engine._persist('fixture_events', replace(engine.state, event_ids=(*engine.state.event_ids, 'one more')))
        self.assertLess(engine.snapshot_bytes, EARLY_WARNING)
        self.assertTrue(engine.journal_nearly_full)

    def test_nearly_full_journal_still_exits_cancels_reports_and_reconciles(self) -> None:
        held, working = self.deploy(), self.deploy(Market.INDEX_FUTURE)
        entry, plan = self.submit(held, key='held')
        fill_local_pending(self.engine)
        for _ in range(3):
            step(self.engine, self.engine.history)
        self.command(UiAction.RESUME)
        waiting, _ = self.submit(working, key='open')
        grow_snapshot(self.engine, NEARLY_FULL)
        self.assertEqual(self.engine.submit(plan, self.engine.strategy(held).policy, 'held'), entry)  # an exact retry is not a new entry
        lot = next(p for p in self.engine.state.positions if p.lot_id == entry)
        cancel_entries(self.engine)
        self.assertEqual(next(o.status for o in self.engine.state.orders if o.order_id == waiting), OrderStatus.CANCELED)
        closing = self.engine.exit_lot(lot.lot_id)
        fill_local_pending(self.engine)
        self.assertEqual(next(o.status for o in self.engine.state.orders if o.order_id == closing), OrderStatus.FILLED)
        self.assertFalse(any(p.quantity for p in self.engine.state.positions))
        self.restart()
        self.assertFalse(self.engine.state.reconciled)
        self.command(UiAction.RECONCILE)
        self.assertTrue(self.engine.state.reconciled)
        self.assertFalse(self.engine.storage_failed)

    def test_snapshot_size_is_logged_once_per_crossing(self) -> None:
        with self.assertLogs('quantlab.trading.application.engine', 'WARNING') as logs:
            grow_snapshot(self.engine, EARLY_WARNING)
            self.engine._persist('unchanged_size', self.engine.state)
            self.assertEqual(len(logs.output), 1)
            grow_snapshot(self.engine, NEARLY_FULL)
            self.engine._persist('unchanged_size', self.engine.state)
            self.assertEqual(len(logs.output), 2)
            self.engine._persist('fixture_history_removed', replace(self.engine.state, event_ids=()))
            self.assertEqual(len(logs.output), 2)
            grow_snapshot(self.engine, EARLY_WARNING)
            self.assertEqual(len(logs.output), 3)
        self.assertNotIn(ERROR_TABLE['journal_failed'].explanation, self.facade.snapshot().issues)  # entries still work here
        with self.assertLogs('quantlab.trading.application.engine', 'WARNING') as logs:
            self.restart()
        self.assertEqual(len(logs.output), 1)

    def test_state_that_could_not_be_read_back_is_refused_before_it_is_written(self) -> None:
        expected = self.engine.state.version
        with self.assertRaises(DomainError) as caught:
            self.engine._persist('oversized_collection', replace(self.engine.state, event_ids=tuple(map(str, range(10001)))))
        self.assertEqual(caught.exception.code, 'validation_failed')
        self.assertTrue(self.engine.storage_failed)
        self.restart()
        self.assertEqual(self.engine.state.version, expected + 1)
        self.assertEqual(self.engine.state.event_ids, ())


class DashboardApplicationTests(unittest.TestCase):
    """One application table owns daily metrics and position valuation wiring."""

    def test_daily_values_and_live_only_position_valuation(self):
        from test_live_market_wiring import memory_engine
        from quantlab.trading.application.state import StrategyRecord, LocalOrder
        from quantlab.trading.application.performance import seed_track
        from quantlab.trading.domain.models import HoldingPolicy, PositionLot, Quote, Reservation

        engine = memory_engine()
        now = engine.clock.now()
        day = engine.state.trading_day
        next_day = engine.calendar.advance(day, 1)
        next_now = engine.calendar.day_session(next_day).opens_at + timedelta(minutes=5)
        spec = engine.catalog.instruments[0]
        form = StrategyForm(
            'dashboard', spec.market, HoldingKind.SWING, 3, 5, Side.BUY, spec.instrument_id, 'local-stock', Environment.LOCAL, D('30000'), D('.02')
        )
        record = StrategyRecord('strategy', 1, form, HoldingPolicy())
        plan = OrderPlan(
            'today',
            'local-stock',
            Environment.LOCAL,
            spec.instrument_id,
            'strategy',
            1,
            Side.BUY,
            1000,
            spec.unit,
            D('10'),
            D('9'),
            False,
            next_now,
            next_now + timedelta(seconds=30),
            0,
        )
        reserve = Reservation('reserve', 'local-stock', spec.instrument_id, 'group', D('0'), D('0'), 0, OrderStatus.FILLED)
        old_plan = replace(plan, plan_id='old', decision_at=now, deadline=now + timedelta(seconds=30))
        old_order = LocalOrder('old', 'old', 'hash', old_plan, record.policy, reserve, OrderStatus.FILLED, filled=1000, fill_count_day=day, daily_fill_count=4)
        order = LocalOrder('today', 'today', 'hash', plan, record.policy, reserve, OrderStatus.FILLED, filled=1000, fill_count_day=next_day, daily_fill_count=2)
        lot = PositionLot('today', 'local-stock', spec.instrument_id, 'strategy', 1, record.policy, 1000, D('10'), next_day, 0)
        track = replace(seed_track('strategy', 1, now, day), trade_date=next_day, last_at=next_now, equity=D('125'), peak=D('125'), daily_baseline=D('100'))
        engine.clock.current = next_now

        class MarketService:
            market_revision = 0

            def __init__(self, freshness):
                from quantlab.trading.application.contracts import MarketHealthView, MarketWatchView

                health = MarketHealthView(spec.instrument_id, freshness)
                self.view = MarketWatchView(spec.instrument_id, health=health)

            def views(self):
                return (self.view,)

            def overview(self):
                from quantlab.trading.application.contracts import OverviewMarketSummary

                return OverviewMarketSummary((self.view.health,))

        for age, quality, shared_health, expected_pnl, expected_today in (
            (0, 'VERIFIED', None, D('1000'), D('25')),
            (11, 'VERIFIED', None, None, None),
            (61, 'VERIFIED', None, None, None),
            (0, 'UNVERIFIED', None, None, None),
            (0, 'VERIFIED', 'LIVE', D('1000'), D('25')),
            (0, 'VERIFIED', 'DELAYED', None, None),
            (0, 'VERIFIED', 'STOPPED', None, None),
            (0, 'VERIFIED', 'CLOSED', None, None),
            (0, 'VERIFIED', 'UNKNOWN', None, None),
        ):
            with self.subTest(age=age, quality=quality, shared_health=shared_health):
                engine.live_market = MarketService(shared_health) if shared_health is not None else None
                engine.state = replace(
                    engine.state, trading_day=next_day, strategies=(record,), orders=(old_order, order), positions=(lot,), performance_tracks=(track,)
                )
                engine.quotes[spec.instrument_id] = Quote(
                    spec.instrument_id,
                    D('11'),
                    D('11'),
                    D('11'),
                    next_now - timedelta(seconds=age),
                    next_now - timedelta(seconds=age),
                    next_day,
                    quality=quality,
                )
                view = LocalFacade(engine).snapshot()
                self.assertEqual((view.strategies[0].today_order_count, view.strategies[0].today_pnl), (1, expected_today))
                self.assertEqual((view.positions[0].unrealized_pnl, view.unrealized_pnl), (expected_pnl, expected_pnl))
                self.assertEqual(view.today_fill_count, 2)
                self.assertEqual(view.positions[0].quote_time, engine.quotes[spec.instrument_id].source_at.isoformat())
                self.assertIn(str(engine.calendar.advance(next_day, 5)), view.positions[0].exit_window)
        engine.state = replace(
            engine.state, performance_tracks=(replace(track, daily_baseline=None),), orders=(replace(order, fill_count_day=None, daily_fill_count=None),)
        )
        self.assertIsNone(LocalFacade(engine).snapshot().strategies[0].today_pnl)
        self.assertIsNone(LocalFacade(engine).snapshot().today_fill_count)
        for stopped, reconciled, locks, expected in (
            (False, True, (), 'RUNNING'),
            (True, True, (), 'PAUSED'),
            (False, False, (), 'PAUSED'),
            (True, True, (next_day,), 'RISK_STOPPED'),
        ):
            with self.subTest(stopped=stopped, reconciled=reconciled, locks=locks):
                engine.state = replace(engine.state, strategies=(replace(record, state='ACTIVE'),), stopped=stopped, reconciled=reconciled, daily_locks=locks)
                self.assertEqual(LocalFacade(engine).snapshot().strategies[0].activity_state, expected)

    def test_local_day_rollover_and_dated_fill_counts(self):
        from types import SimpleNamespace
        from test_live_market_wiring import memory_engine
        from quantlab.trading.application.events import apply_event
        from quantlab.trading.application.state import LocalOrder, StrategyRecord
        from quantlab.trading.application.performance import seed_track
        from quantlab.trading.domain.models import HoldingPolicy, Quote, Reservation
        from quantlab.trading.ports.contracts import OrderEvent

        engine = memory_engine()
        spec = engine.catalog.instruments[0]
        now = engine.clock.now()
        day = engine.state.trading_day
        form = StrategyForm('daily', spec.market, HoldingKind.SWING, 3, 5, Side.BUY, spec.instrument_id, 'local-stock', Environment.LOCAL, D('30000'), D('.02'))
        record = StrategyRecord('strategy', 1, form, HoldingPolicy())
        plan = OrderPlan(
            'entry',
            'local-stock',
            Environment.LOCAL,
            spec.instrument_id,
            'strategy',
            1,
            Side.BUY,
            3000,
            spec.unit,
            D('10'),
            D('9'),
            False,
            now,
            now + timedelta(seconds=30),
            0,
        )
        reserve = Reservation('reserve', 'local-stock', spec.instrument_id, 'group', D('0'), D('0'), 3000, OrderStatus.ACCEPTED)
        order = LocalOrder('entry', 'entry', 'hash', plan, record.policy, reserve, OrderStatus.ACCEPTED)
        engine.state = replace(engine.state, strategies=(record,), orders=(order,), performance_tracks=(seed_track('strategy', 1, now, day),))

        class Gateway:
            def inspect(self, account):
                return SimpleNamespace(day_trade=True)

        class Simulation:
            def advance(self, trade_day, current):
                engine.clock.current = current

        engine.gateways = {'local-stock': Gateway()}
        engine.quotes[spec.instrument_id] = Quote(spec.instrument_id, D('10'), D('10'), D('10'), now, now, day)
        for sequence, current_day in enumerate((day, engine.calendar.advance(day, 1)), 1):
            with self.subTest(day=current_day):
                current = engine.calendar.day_session(current_day).opens_at + timedelta(minutes=5)
                engine.clock.current = current
                engine.state = replace(engine.state, trading_day=current_day)
                apply_event(
                    engine,
                    OrderEvent(
                        f'fill-{sequence}', 'entry', 'broker', OrderStatus.PARTIALLY_FILLED, sequence * 1000, 1000, D('10'), current, sequence, 'SIMULATED'
                    ),
                )
                self.assertEqual(LocalFacade(engine).snapshot().today_fill_count, 1)
        engine.gateways = {}
        engine.simulation = Simulation()
        current = engine.clock.now()
        engine.quotes[spec.instrument_id] = Quote(spec.instrument_id, D('10'), D('10'), D('10'), current, current, current_day)
        step(engine, {})
        current = engine.clock.now()
        engine.quotes[spec.instrument_id] = Quote(spec.instrument_id, D('10'), D('10'), D('10'), current, current, engine.state.trading_day)
        view = LocalFacade(engine).snapshot()
        self.assertEqual((view.strategies[0].today_order_count, view.strategies[0].today_pnl, view.today_fill_count), (0, D('0'), 0))


class LedgerCompressionTests(unittest.TestCase):
    """Large journal payloads are stored compressed; the hash chain and every reader keep seeing plain text."""

    NOW = datetime(2026, 11, 8, 1, tzinfo=timezone.utc)
    BIG = '{"orders":[' + ','.join('{"id":"order-%05d","state":"FILLED","price":"10.05"}' % n for n in range(4000)) + ']}'

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name).resolve() / 'ledger.sqlite'
        self.clock = self.NOW

    def rows(self):
        import sqlite3

        db = sqlite3.connect(self.path)
        try:
            return db.execute('SELECT seq, payload FROM events ORDER BY seq').fetchall(), db.execute('SELECT schema_version FROM metadata').fetchall()
        finally:
            db.close()

    def test_large_payloads_are_compressed_small_ones_are_not_and_replay_is_exact(self):
        ledger = Ledger(self.path, 'compression', self.NOW)
        ledger.append('small', '{"a":1}', self.NOW, expected_sequence=0)
        ledger.append('large', self.BIG, self.NOW, expected_sequence=1)
        self.assertEqual([event.payload for event in ledger.replay()], ['{"a":1}', self.BIG])
        ledger.close()
        rows, version = self.rows()
        self.assertEqual(version, [(3,)])
        self.assertIsInstance(rows[0][1], str)
        self.assertIsInstance(rows[1][1], bytes)
        self.assertLess(len(rows[1][1]), len(self.BIG.encode()) / 8)
        reopened = Ledger(self.path, 'compression', self.NOW + timedelta(seconds=60))
        self.assertEqual([event.payload for event in reopened.replay()], ['{"a":1}', self.BIG])
        reopened.close()

    def test_a_schema_2_file_opens_keeps_its_old_rows_and_chains_new_compressed_rows(self):
        import sqlite3
        from hashlib import sha256

        db = sqlite3.connect(self.path)
        db.executescript(
            '''
            CREATE TABLE metadata(schema_version INTEGER NOT NULL);
            INSERT INTO metadata VALUES(2);
            CREATE TABLE owner(scope TEXT PRIMARY KEY, owner TEXT NOT NULL, generation INTEGER NOT NULL, expires REAL NOT NULL);
            CREATE TABLE events(seq INTEGER PRIMARY KEY, kind TEXT NOT NULL, payload TEXT NOT NULL, previous_hash TEXT NOT NULL, digest TEXT NOT NULL);
            '''
        )
        previous = '0' * 64
        for sequence, payload in ((1, self.BIG), (2, '{"b":2}')):
            digest = sha256(f'{sequence}\nold\n{previous}\n{payload}'.encode()).hexdigest()
            db.execute('INSERT INTO events VALUES(?,?,?,?,?)', (sequence, 'old', payload, previous, digest))
            previous = digest
        db.commit()
        db.close()
        ledger = Ledger(self.path, 'compression', self.NOW)
        ledger.append('new', self.BIG, self.NOW, expected_sequence=2)
        self.assertEqual([event.payload for event in ledger.replay()], [self.BIG, '{"b":2}', self.BIG])
        ledger.close()
        rows, version = self.rows()
        self.assertEqual(version, [(3,)])
        self.assertEqual([type(payload) for _, payload in rows], [str, str, bytes])  # nothing old was rewritten

    def test_tampered_or_hostile_compressed_rows_fail_closed(self):
        import sqlite3
        import zlib

        ledger = Ledger(self.path, 'compression', self.NOW)
        ledger.append('large', self.BIG, self.NOW, expected_sequence=0)
        ledger.close()
        rows, _ = self.rows()
        good = rows[0][1]
        bad = {
            'flipped byte': good[:-5] + bytes([good[-5] ^ 1]) + good[-4:],
            'truncated': good[:-20],
            'unknown encoding': b'XXXX' + good[4:],
            'decompression bomb': b'MAZ1' + zlib.compress(b'0' * (5 * 1024 * 1024)),
        }
        for name, payload in bad.items():
            with self.subTest(name):
                db = sqlite3.connect(self.path)
                db.execute('UPDATE events SET payload=? WHERE seq=1', (payload,))
                db.commit()
                db.close()
                self.clock += timedelta(minutes=5)
                reader = Ledger(self.path, 'compression', self.clock)
                with self.assertRaises(DomainError) as caught:
                    reader.replay()
                self.assertEqual(caught.exception.code, 'journal_failed')
                reader.close()
                db = sqlite3.connect(self.path)
                db.execute('UPDATE events SET payload=? WHERE seq=1', (good,))
                db.commit()
                db.close()

    def test_a_newer_schema_than_this_build_knows_is_refused(self):
        import sqlite3

        Ledger(self.path, 'compression', self.NOW).close()
        db = sqlite3.connect(self.path)
        db.execute('UPDATE metadata SET schema_version=4')
        db.commit()
        db.close()
        with self.assertRaises(DomainError):
            Ledger(self.path, 'compression', self.NOW + timedelta(minutes=5))


class CodecCollectionLimitTests(unittest.TestCase):
    """Encoding refuses exactly the collections decoding refuses, wherever they are nested."""

    def test_the_largest_decodable_collections_still_round_trip(self):
        largest = tuple(str(n) for n in range(10000))
        for value in (largest, frozenset(largest), (largest, largest), AppState(event_ids=largest)):
            self.assertEqual(loads(dumps(value)), value)

    def test_one_more_item_is_refused_at_every_level(self):
        over = tuple(str(n) for n in range(10001))
        for value in (over, frozenset(over), (('nested', over),), AppState(event_ids=over), AppState(event_hashes=tuple((n, n) for n in over))):
            with self.subTest(type(value).__name__), self.assertRaises(DomainError) as caught:
                dumps(value)
            self.assertEqual((caught.exception.code, caught.exception.detail), ('validation_failed', 'wire collection'))


class LedgerReplayEndsTests(unittest.TestCase):
    """`replay_ends` keeps two events but refuses exactly what `replay` refuses."""

    NOW = datetime(2026, 11, 8, 1, tzinfo=timezone.utc)

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)

    def ledger(self, name, payloads):
        ledger = Ledger(Path(self.directory.name).resolve() / f'{name}.sqlite', 'ends', self.NOW)
        self.addCleanup(ledger.close)
        for index, payload in enumerate(payloads):
            ledger.append(f'kind-{index}', payload, self.NOW, expected_sequence=index)
        return ledger

    def test_a_heartbeat_waits_for_the_append_of_another_thread(self):
        """Both share one connection; a collision used to end the version journal, and with it every snapshot."""
        ledger = self.ledger('shared', ())
        validate, appending, finish, faults = ledger._validate, Event(), Event(), []

        def slow(now):
            validate(now)
            if not appending.is_set():
                appending.set()
                finish.wait(5)

        def run(action):
            try:
                action()
            except Exception as error:
                faults.append(error)

        ledger._validate = slow
        append = Thread(target=run, args=(lambda: ledger.append('kind', '{}', self.NOW, expected_sequence=0),))
        heartbeat = Thread(target=run, args=(lambda: ledger.heartbeat(self.NOW),))
        append.start()
        self.assertTrue(appending.wait(5))
        heartbeat.start()
        heartbeat.join(0.2)
        self.assertTrue(heartbeat.is_alive(), 'the append is still open')
        finish.set()
        append.join(5)
        heartbeat.join(5)
        self.assertEqual(faults, [])
        self.assertEqual([event.sequence for event in ledger.replay()], [1])

    def test_closing_waits_for_a_heartbeat_and_releases_the_lease(self):
        """Closing the connection under a running statement ends the process with an access violation."""
        ledger = Ledger(Path(self.directory.name).resolve() / 'closing.sqlite', 'ends', self.NOW)
        validate, beating, finish, faults = ledger._validate, Event(), Event(), []

        def slow(now):
            validate(now)
            beating.set()
            finish.wait(5)

        def run(action):
            try:
                action()
            except Exception as error:
                faults.append(error)

        ledger._validate = slow
        heartbeat = Thread(target=run, args=(lambda: ledger.heartbeat(self.NOW),))
        closing = Thread(target=run, args=(ledger.close,))
        heartbeat.start()
        self.assertTrue(beating.wait(5))
        closing.start()
        closing.join(0.2)
        self.assertTrue(closing.is_alive(), 'the heartbeat is still inside')
        finish.set()
        heartbeat.join(5)
        closing.join(5)
        self.assertEqual(faults, [])
        Ledger(ledger.path, ledger.scope, self.NOW).close()  # a lease left behind would refuse this for thirty seconds

    def test_closing_ends_the_connection_even_when_the_lease_cannot_be_released(self):
        ledger = Ledger(Path(self.directory.name).resolve() / 'locked.sqlite', 'ends', self.NOW)
        ledger._db.execute('PRAGMA busy_timeout=0')
        with closing(sqlite3.connect(ledger.path, isolation_level=None)) as writer:
            writer.execute('BEGIN IMMEDIATE')
            with self.assertRaises(sqlite3.OperationalError):
                ledger.close()
        with self.assertRaises(sqlite3.ProgrammingError):
            ledger.heartbeat(self.NOW)

    def test_returns_the_first_and_last_event_of_the_replayed_chain(self):
        for count, positions in ((0, ()), (1, (0,)), (2, (0, 1)), (5, (0, 4))):
            with self.subTest(count=count):
                ledger = self.ledger(f'ends-{count}', [f'{{"n":{n}}}' for n in range(count)])
                events = ledger.replay()
                self.assertEqual(len(events), count)
                self.assertEqual(ledger.replay_ends(), tuple(events[index] for index in positions))

    def test_refuses_and_accepts_the_same_corruptions_as_replay(self):
        plain = [f'{{"n":{n}}}' for n in range(5)]
        large = [f'{{"n":{n},"pad":"{"ab" * 1000}"}}' for n in range(5)]
        refused = {
            'middle payload': (plain, ("UPDATE events SET payload='{\"n\":9}' WHERE seq=3",)),
            'middle kind': (plain, ("UPDATE events SET kind='forged' WHERE seq=3",)),
            'middle digest': (plain, (f"UPDATE events SET digest='{'0' * 64}' WHERE seq=3",)),
            'broken link': (plain, (f"UPDATE events SET previous_hash='{'0' * 64}' WHERE seq=3",)),
            'corrupt compressed payload': (large, ("UPDATE events SET payload=CAST(substr(payload, 1, 20) AS BLOB) WHERE seq=3",)),
            'unknown payload encoding': (large, ("UPDATE events SET payload=x'58585858' WHERE seq=3",)),
            'deleted middle row': (plain, ('DELETE FROM events WHERE seq=3',)),
            'deleted first row': (plain, ('DELETE FROM events WHERE seq=1',)),
            'missing sequence': (plain, ('UPDATE events SET seq=6 WHERE seq=5',)),
            'swapped rows': (
                plain,
                ('UPDATE events SET seq=99 WHERE seq=2', 'UPDATE events SET seq=2 WHERE seq=3', 'UPDATE events SET seq=3 WHERE seq=99'),
            ),
        }
        for name, (payloads, statements) in refused.items():
            with self.subTest(name):
                ledger = self.ledger(name.replace(' ', '-'), payloads)
                for statement in statements:
                    self.assertEqual(ledger._db.execute(statement).rowcount, 1)
                for read in (ledger.replay, ledger.replay_ends):
                    with self.assertRaises(DomainError) as caught:
                        read()
                    self.assertEqual((caught.exception.code, caught.exception.detail), ('journal_failed', 'journal integrity mismatch'))
        # Correctly hashed and linked, but event 4 is missing.
        ledger = self.ledger('rehashed-gap', plain)
        rows = {event.sequence: event for event in ledger.replay()}
        last = rows[5]
        digest = sha256(f'5\n{last.kind}\n{rows[3].digest}\n{last.payload}'.encode()).hexdigest()
        ledger._db.execute('DELETE FROM events WHERE seq=4')
        ledger._db.execute('UPDATE events SET previous_hash=?, digest=? WHERE seq=5', (rows[3].digest, digest))
        garbage = self.ledger('garbage-stream', large)
        garbage._db.execute('UPDATE events SET payload=? WHERE seq=3', (COMPRESSED + b'garbage',))
        for damaged in (ledger, garbage):
            for read in (damaged.replay, damaged.replay_ends):
                with self.assertRaises(DomainError) as caught:
                    read()
                self.assertEqual(caught.exception.code, 'journal_failed')
        # A shorter chain is still a valid chain; the ledger never claimed to detect a removed tail.
        ledger = self.ledger('truncated-tail', plain)
        ledger._db.execute('DELETE FROM events WHERE seq>3')
        self.assertEqual([event.sequence for event in ledger.replay()], [1, 2, 3])
        self.assertEqual([event.sequence for event in ledger.replay_ends()], [1, 3])

    def test_memory_does_not_grow_with_the_number_of_events(self):
        import tracemalloc

        size, count = 256 * 1024, 60
        ledger = self.ledger('memory', [f'{n:08d}' + 'x' * (size - 8) for n in range(count)])
        tracemalloc.start()
        try:
            first, last = ledger.replay_ends()
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
        self.assertEqual((first.sequence, last.sequence), (1, count))
        self.assertLess(peak, 12 * size, 'only the outer events and the row being verified may be alive')


if __name__ == '__main__':
    unittest.main()
