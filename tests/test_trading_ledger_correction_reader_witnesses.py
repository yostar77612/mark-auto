"""Offline native-shaped correction observations. No credentials or execution port."""

from dataclasses import replace
from datetime import timedelta
from decimal import Decimal as D
from time import monotonic, sleep
from types import SimpleNamespace as NS
from unittest import TestCase

from quantlab.trading.adapters.shioaji.gateway import ShioajiAdapter
from quantlab.trading.adapters.shioaji.sdk import InstrumentBinding
from quantlab.trading.application.ledger_correction_evidence import PriceSource
from quantlab.trading.domain.models import Environment, InstrumentSpec, Market, OrderStatus, QuantityUnit, Side
from quantlab.trading.domain.validation import DomainError
from quantlab.trading.ports.contracts import OrderEvent
from quantlab.trading.runtime.ledger_correction_reader import read_account, validate_read_binding
from tests import test_trading_ledger_correction_survey as cases
from tests.test_trading_ledger_correction_evidence import AT, INS, SIM


def row(account, ref, code, market, side, qty, price, submitted, filled_at):
    stock = market is Market.STOCK
    order = NS(
        id=ref,
        account=account,
        action=side,
        quantity=qty,
        price=price,
        price_type='LMT',
        order_lot='Common' if stock else None,
        order_cond='Cash' if stock else None,
        daytrade_short=False if stock else None,
        order_type='ROD',
        octype=None if stock else 'New' if side == 'Buy' else 'Cover',
    )
    status = NS(
        id=ref,
        modified_price=None,
        status='Filled',
        deals=[NS(seq=ref + '-deal', quantity=qty, price=price, datetime=filled_at)],
        order_datetime=submitted,
        order_quantity=qty,
        deal_quantity=qty,
        cancel_quantity=0,
    )
    return NS(order=order, status=status, contract=NS(code=code, security_type='STK' if stock else 'FUT'))


class Fixture:
    def __init__(self):
        case = cases.CorrectionSurveyTests()
        case.setUp()
        self.ctx, self.service, self.entry = case.ctx, case.service, case.entry
        self.account = NS(account_id='fake-A', broker_id='fake-broker', account_type='F')
        self.calls = []
        self.clock_start = monotonic()
        self.entry_wire = row(self.account, self.entry.broker_ref, 'X', INS.market, 'Buy', 4, 100, AT - timedelta(hours=1), AT - timedelta(minutes=30))
        self.exit_wire = row(self.account, 'exit', 'X', INS.market, 'Sell', 2, 105, AT - timedelta(minutes=3), AT - timedelta(minutes=2))
        self.rows = [self.entry_wire, self.exit_wire]
        self.pos = [NS(code='X', direction='Buy', quantity=2, price=100)]
        a = object.__new__(ShioajiAdapter)
        a.accounts = {'sim-A': self.account}
        a.environment, a.connected, a.share_unit = SIM, True, 'Share'
        a.capabilities = {'sim-A': NS(can_query=True, expires_at=AT + timedelta(hours=1), odd_lot=False)}
        a.clock = NS(now=self.now)
        a.event_log, a.orders, a.bindings = [], {}, {'X': InstrumentBinding(INS, 'X')}
        a.client = NS(
            update_status=lambda *, account: self.call('refresh', account),
            list_trades=lambda: self.calls.append('orders') or list(self.rows),
            trade_cache_health=lambda *, account: self.call('health', account) or NS(state='Healthy', reasons=()),
            list_positions=self.native_positions,
        )
        self.adapter = a

    def call(self, label, account):
        assert account is self.account
        self.calls.append(label)

    def native_positions(self, *, account, unit):
        self.call('positions', account)
        assert unit == 'Share'
        return self.pos

    def now(self):
        return AT + timedelta(seconds=monotonic() - self.clock_start)

    def read(self, reserve=None):
        return read_account(
            self.adapter,
            self.ctx.state,
            'sim-A',
            self.ctx.instruments[0].instrument_id,
            reserve_position=reserve if reserve is not None else lambda: self.calls.append('reserve'),
        )


class NativeWitnessTests(TestCase):
    def test_mixed_account_physical_filter_and_global_event_or_lot_identity_collision(self):
        for change in ('distinct', 'local collision', 'event hidden behind wrong last owner', 'lot collision'):
            f = Fixture()
            stock_account = NS(account_id='other', broker_id='fake-broker', account_type='S')
            # Per-broker order references may repeat on a different physical account.
            f.rows = [row(stock_account, f.entry.broker_ref, 'unselected-stock', Market.STOCK, 'Sell', 2, 100, AT, AT)]
            collision = change in ('local collision', 'event hidden behind wrong last owner')
            other = replace(
                f.entry, order_id=f.entry.order_id if collision else 'stock-local', key='unrelated', plan=replace(f.entry.plan, account_ref='sim-stock')
            )
            lot = replace(f.ctx.state.positions[0], account_ref='sim-stock', lot_id=f.entry.order_id if change == 'lot collision' else 'stock-local')
            f.ctx = replace(f.ctx, state=replace(f.ctx.state, orders=(f.entry, other), positions=(*f.ctx.state.positions, lot)))
            if change == 'event hidden behind wrong last owner':
                f.adapter.event_log.append(OrderEvent('new-event', f.entry.order_id, f.entry.broker_ref, OrderStatus.FILLED, 4, 4, D(100), AT, 1, 'fixture'))
            if change == 'distinct':
                receipt = f.read().receipt
                self.assertEqual(receipt.observation.orders, ())
                self.assertEqual(f.service.survey(f.ctx, receipt, INS.instrument_id, now=f.now())[1].observed, ())
                continue
            with self.subTest(change=change), self.assertRaises(DomainError):
                f.read()
            self.assertFalse(f.calls)

    def test_declared_evidence_still_requires_a_consistent_owned_entry_in_the_journal(self):
        for change in ('quantity above plan', 'rejected but filled', 'empty original broker ref', 'unexplained basis', 'lost released quantity'):
            f = Fixture()
            f.rows = []
            entry = f.entry
            if change == 'quantity above plan':
                entry = replace(entry, filled=9)
            elif change == 'rejected but filled':
                entry = replace(entry, status=OrderStatus.REJECTED)
            elif change == 'empty original broker ref':
                entry = replace(entry, broker_ref='')
            elif change == 'unexplained basis':
                entry = replace(entry, average_price=D(3))
            else:
                entry = replace(entry, released_quantity=2)
            f.ctx = replace(f.ctx, state=replace(f.ctx.state, orders=(entry,)))
            with self.subTest(change=change), self.assertRaises(DomainError):
                f.service.survey(f.ctx, f.read().receipt, INS.instrument_id, now=f.now())

    def test_other_mapped_order_cannot_reuse_fill_identity_or_have_impossible_chronology(self):
        for change in ('duplicate elsewhere', 'fill before submission', 'fill from future', 'order from future'):
            f = Fixture()
            other = replace(INS, instrument_id='Y-202610')
            f.ctx = replace(f.ctx, instruments=(INS, other))
            f.adapter.bindings['Y'] = InstrumentBinding(other, 'Y')
            trade = row(f.account, 'other', 'Y', other.market, 'Buy', 4, 100, AT - timedelta(hours=2), AT - timedelta(hours=1))
            local = replace(f.entry, order_id='other-local', broker_ref='other', plan=replace(f.entry.plan, instrument_id=other.instrument_id))
            f.rows = [f.entry_wire, trade]
            f.ctx = replace(f.ctx, state=replace(f.ctx.state, orders=(f.entry, local)))
            if change == 'duplicate elsewhere':
                trade.status.deals[0].seq = f.entry_wire.status.deals[0].seq
            elif change == 'fill before submission':
                trade.status.deals[0].datetime = trade.status.order_datetime - timedelta(minutes=5)
            elif change == 'fill from future':
                trade.status.deals[0].datetime = AT + timedelta(minutes=2)
            else:
                trade.status.order_datetime = AT + timedelta(minutes=2)
            with self.subTest(change=change), self.assertRaises(DomainError):
                f.read()

    def test_only_exactly_mapped_unrelated_working_orders_may_coexist(self):
        for change in ('working', 'partial', 'unknown', 'unmapped', 'selected', 'inconsistent remainder', 'changed average'):
            f = Fixture()
            f.rows = []
            other = replace(INS, instrument_id='Y-202610')
            f.ctx = replace(f.ctx, instruments=(INS, other))
            f.adapter.bindings['Y'] = InstrumentBinding(other, 'Y')
            selected = change == 'selected'
            spec = INS if selected else other
            trade = row(f.account, 'working', 'X' if selected else 'Y', spec.market, 'Buy', 4, 100, AT - timedelta(hours=1), AT - timedelta(minutes=30))
            partial = change in ('partial', 'changed average')
            trade.status.status = 'Inactive' if change == 'unknown' else 'PartFilled' if partial else 'Submitted'
            trade.status.deal_quantity = 1 if partial else 0
            if partial:
                trade.status.deals[0].quantity = 1
            else:
                trade.status.deals = []
            if change == 'inconsistent remainder':
                trade.status.cancel_quantity = 1
            f.rows = [trade]
            local = replace(
                f.entry,
                order_id='working-id',
                broker_ref='working',
                key='legitimate-known',
                status=OrderStatus.PARTIALLY_FILLED if partial else OrderStatus.ACCEPTED,
                plan=replace(f.entry.plan, instrument_id=spec.instrument_id),
                filled=1 if partial else 0,
                average_price=D(99 if change == 'changed average' else 100 if partial else 0),
            )
            if change != 'unmapped':
                f.ctx = replace(f.ctx, state=replace(f.ctx.state, orders=(f.entry, local)))
            with self.subTest(change=change):
                if change in ('working', 'partial'):
                    receipt = f.read().receipt
                    self.assertEqual(receipt.observation.orders[0].status, local.status)
                    self.assertEqual(f.service.survey(f.ctx, receipt, INS.instrument_id, now=f.now())[1].observed, ())
                else:
                    with self.assertRaises(DomainError):
                        receipt = f.read().receipt
                        f.service.survey(f.ctx, receipt, INS.instrument_id, now=f.now())

    def test_prior_observed_market_exit_is_recognized_only_with_owned_true_reference_and_exact_economics(self):
        for change in ('market', 'range market', 'not observed', 'wrong average', 'not reducing', 'declared provenance'):
            f = Fixture()
            trade = f.exit_wire
            trade.order.price_type = 'MKP' if change == 'range market' else 'MKT'
            trade.order.price = 0
            local = replace(
                f.entry,
                order_id='earlier-correction',
                broker_ref=trade.order.id,
                key=(
                    'owner-correction:declared:'
                    if change == 'declared provenance'
                    else 'ordinary:'
                    if change == 'not observed'
                    else 'owner-correction:observed:'
                )
                + 'proof',
                plan=replace(
                    f.entry.plan, side=Side.SELL, quantity=2, reduce_only=change != 'not reducing', limit_price=D(99 if change == 'wrong average' else 105)
                ),
                filled=2,
                average_price=D(105),
            )
            f.ctx = replace(f.ctx, state=replace(f.ctx.state, orders=(f.entry, local)))
            with self.subTest(change=change):
                if change not in ('market', 'range market'):
                    with self.assertRaises(DomainError):
                        f.read()
                    continue
                receipt = f.read().receipt
                self.assertEqual(receipt.external, ())
                self.assertEqual(receipt.observation.orders[1].broker_order_ref, trade.order.id)
                self.assertEqual(receipt.observation.orders[1].average_price, D(105))
                self.assertNotIn(local.order_id, dict(receipt.observation.amended_prices))
                self.assertEqual(f.service.survey(f.ctx, receipt, INS.instrument_id, now=f.now())[1].observed, ())

    def test_reserved_once_immediately_before_each_actual_query_including_failures(self):
        f = Fixture()
        r = f.read()
        expected = ['refresh', 'orders', 'health', 'reserve', 'positions']
        self.assertEqual(f.calls, expected)
        validate_read_binding(f.adapter, f.ctx.state, 'sim-A', r)
        self.assertEqual(f.calls, expected)

        def no_budget():
            f.calls.append('budget-denied')
            raise DomainError('rate_limited')

        f.calls.clear()
        with self.assertRaisesRegex(DomainError, 'rate_limited'):
            f.read(no_budget)
        self.assertEqual(f.calls, ['refresh', 'orders', 'health', 'budget-denied'])

        def broken(**kwargs):
            f.calls.append('native-failed')
            raise OSError('fake unavailable')

        f.calls.clear()
        f.adapter.client.list_positions = broken
        with self.assertRaisesRegex(DomainError, 'position query unavailable'):
            f.read()
        self.assertEqual(f.calls, ['refresh', 'orders', 'health', 'reserve', 'native-failed'])

    def test_missing_budget_or_wrong_environment_account_never_read(self):
        for bad in (None, 0, False):
            f = Fixture()
            with self.subTest(bad=bad), self.assertRaises(DomainError):
                read_account(f.adapter, f.ctx.state, 'sim-A', INS.instrument_id, reserve_position=bad)
            self.assertFalse(f.calls)
        for env, ref in ((Environment.LIVE, 'sim-A'), (Environment.LOCAL, 'sim-A'), (SIM, 'other')):
            f = Fixture()
            f.adapter.environment = env
            with self.subTest(env=env, ref=ref), self.assertRaises(DomainError):
                read_account(f.adapter, f.ctx.state, ref, INS.instrument_id, reserve_position=lambda: self.fail('reserved'))
            self.assertFalse(f.calls)

    def test_independent_real_gap_accepts_stable_and_rejects_equal_economics_changed_provenance(self):
        # One actual >10 s wait for all controls, not a synthetic monotonic clock.
        fixtures = []
        for change in ('none', 'deal identity', 'timestamp', 'time in force', 'physical account', 'same quantity changed owners'):
            f = Fixture()
            declared = change == 'same quantity changed owners'
            if declared:
                f.rows = []
            first = f.read().receipt
            token, _ = f.service.survey(f.ctx, first, INS.instrument_id, now=f.now())
            fixtures.append((change, f, first, token, declared))
        sleep(10.06)
        for change, f, first, token, declared in fixtures:
            with self.subTest(change=change):
                clicked = f.now()
                if change == 'deal identity':
                    f.entry_wire.status.deals[0].seq = 'different-fill'
                elif change == 'timestamp':
                    f.entry_wire.status.deals[0].datetime += timedelta(seconds=1)
                elif change == 'time in force':
                    f.exit_wire.order.order_type = 'IOC'
                elif change == 'physical account':
                    f.account.account_id = 'fake-B'
                elif declared:
                    entry = replace(f.entry, plan=replace(f.entry.plan, strategy_id='shifted'))
                    f.ctx = replace(f.ctx, state=replace(f.ctx.state, orders=(entry,), positions=(replace(f.ctx.state.positions[0], strategy_id='shifted'),)))
                second = f.read().receipt
                self.assertGreaterEqual(second.started_ns - first.finished_ns, 10_000_000_000)
                self.assertEqual(f.calls, ['refresh', 'orders', 'health', 'reserve', 'positions'] * 2)
                args = dict(token=token, lot_ids=(f.entry.order_id,), confirmed=True, clicked_at=clicked, now=f.now())
                if declared:
                    args.update(price=D(104), source=PriceSource.DECLARED)
                if change == 'none':
                    self.assertEqual(f.service.confirm(f.ctx, second, **args).evidence.observed[0].order.broker_ref, 'exit')
                else:
                    with self.assertRaises(DomainError):
                        f.service.confirm(f.ctx, second, **args)

    def test_raw_position_sign_product_and_unit(self):
        for mutation in ('negative sell', 'bool qty', 'wrong unit', 'wrong account market', 'wrong native trade kind', 'missing native trade kind'):
            f = Fixture()
            if mutation == 'negative sell':
                f.pos[0].quantity, f.pos[0].direction = -2, 'Sell'
            elif mutation == 'bool qty':
                f.pos[0].quantity = True
            elif mutation == 'wrong unit':
                f.adapter.share_unit = 'Common'
            elif mutation == 'wrong account market':
                f.account.account_type = 'S'
            elif mutation == 'wrong native trade kind':
                f.exit_wire.contract.security_type = 'STK'
            else:
                del f.exit_wire.contract.security_type
            with self.subTest(mutation=mutation), self.assertRaises(DomainError):
                f.read()

    def test_native_whole_lot_covers_cash_only_and_scales_deals_exactly_once(self):
        stock = InstrumentSpec('cash-stock', Market.STOCK, 'TWD', QuantityUnit.SHARE, 1000, D(1), D('0.05'), 'cash-stock', 'v1', 'fixture', AT)
        for change in ('none', 'short', 'odd', 'margin order', 'margin position', 'negative sell', 'wrong kind'):
            f = Fixture()
            f.account.account_type = 'S'
            f.ctx = replace(f.ctx, instruments=(stock,))
            f.adapter.bindings = {'X': InstrumentBinding(stock, 'X')}
            trade = row(f.account, 'stock-exit', 'X', stock.market, 'Sell', 1, 105, AT - timedelta(minutes=3), AT - timedelta(minutes=1))
            f.rows = [trade]
            pos = NS(code='X', direction='Buy', quantity=2000, price=100, cond='Cash', margin_purchase_amount=0, collateral=0, short_sale_margin=0)
            f.pos = [pos]
            if change == 'short':
                trade.order.daytrade_short = True
            elif change == 'odd':
                trade.order.order_lot = 'IntradayOdd'
            elif change == 'margin order':
                trade.order.order_cond = 'MarginTrading'
            elif change == 'margin position':
                pos.collateral = 1
            elif change == 'negative sell':
                pos.direction, pos.quantity = 'Sell', -2000
            elif change == 'wrong kind':
                trade.contract.security_type = 'FUT'
            with self.subTest(change=change):
                if change != 'none':
                    with self.assertRaises(DomainError):
                        f.read()
                    continue
                receipt = f.read().receipt
                self.assertEqual(receipt.external[0].quantity, 1000)
                self.assertEqual(receipt.external[0].deals[0].quantity, 1000)
                self.assertEqual((receipt.observation.positions[0].quantity, receipt.observation.positions[0].sellable_quantity), (2000, 0))
                self.assertEqual(receipt.observation.positions[0].source, 'SHIOAJI_OBSERVED_UNFINANCED_CASH_LONG')

    def test_one_iteration_of_live_deals_and_post_backup_no_native_revalidation(self):
        f = Fixture()
        old = f.entry_wire.status.deals

        class Once:
            count = 0

            def __iter__(self):
                self.count += 1
                if self.count > 1:
                    raise AssertionError('live DealsView was traversed twice')
                return iter(old)

        f.entry_wire.status.deals = Once()
        result = f.read()
        self.assertEqual((result.receipt.observation.orders[0].average_price, result.entries[0].deals[0].price), (D(100), D(100)))
        calls = list(f.calls)
        validate_read_binding(f.adapter, f.ctx.state, 'sim-A', result)
        event = OrderEvent('new-event', f.entry.order_id, f.entry.broker_ref, OrderStatus.FILLED, 4, 4, D(100), AT, 1, 'fixture')
        f.adapter.event_log.append(event)
        with self.assertRaises(DomainError):
            validate_read_binding(f.adapter, f.ctx.state, 'sim-A', result)
        self.assertEqual(f.calls, calls)
        f.adapter.event_log.clear()
        f.account.account_id = 'rebound'
        with self.assertRaises(DomainError):
            validate_read_binding(f.adapter, f.ctx.state, 'sim-A', result)
        self.assertEqual(f.calls, calls)
