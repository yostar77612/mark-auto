"""Offline one-step ledger corrections. No gateway, store, or execution port is available."""

from dataclasses import replace
from datetime import timedelta
from decimal import Decimal as D, localcontext
from types import SimpleNamespace
from unittest import TestCase

from quantlab.trading.application.context import Catalog
from quantlab.trading.application.contracts import StrategyForm
from quantlab.trading.application.daily_closes import SOURCE_ID, _changed
from quantlab.trading.application.ledger_correction_evidence import ExternalTerminalOrder, PriceSource, _trade_day, owner_price, reduction_evidence
from quantlab.trading.application.ledger_correction_projection import EntryExecutionProof
from quantlab.trading.application.ledger_correction_state import GAP, correction_evidence_calendar, propose_correction, propose_scoped_correction
from quantlab.trading.application.ledger_correction_survey import CorrectionDecision, ReadReceipt, ServerContext
from quantlab.trading.application.manual_contracts import ManualScope
from quantlab.trading.application.manual_book import ManualBook
from quantlab.trading.application.state import StrategyRecord
from quantlab.trading.domain.automatic_calendar import automatic_day_calendar
from quantlab.trading.domain.calendar import TradingCalendar, TradingSession
from quantlab.trading.domain.models import HoldingKind, Market, OrderStatus, QuantityUnit, Quote, Side
from quantlab.trading.domain.risk import AccountRiskLimits, RiskPolicy
from quantlab.trading.domain.strategy import StrategyParameters
from quantlab.trading.domain.validation import DomainError
from quantlab.trading.ports.contracts import FillEvent
from tests import test_trading_ledger_correction_projection as fixtures
from tests.test_trading_ledger_correction_evidence import AT, DAY, INS, SIM, snapshot


class _NoGateway:
    def __getattr__(self, name):
        raise AssertionError(f'unexpected gateway access: {name}')


class CorrectionStateTests(TestCase):
    def engine(self, *, stock=False, now=AT, seal=True, invalid=False, model=False):
        f = fixtures.CorrectionProjectionTests()
        f.setUp()
        if stock:
            spec = replace(
                INS, instrument_id='SIM-A', market=Market.STOCK, exchange='TWSE', unit=QuantityUnit.SHARE, multiplier=D(1), expiry=None, delivery_month=None
            )
        else:
            spec = replace(INS, instrument_id='MXF202610', exchange='TAIFEX')
        sessions = tuple(
            replace(DAY, trade_date=DAY.trade_date + timedelta(days=n), opens_at=DAY.opens_at + timedelta(days=n), closes_at=DAY.closes_at + timedelta(days=n))
            for n in (-1, 0, 3, 4)
        )
        base = TradingCalendar('explicit-days', 'v1', 'fixture', sessions)
        f.calendar = automatic_day_calendar(base, (spec,))
        f.prior = f.calendar.sessions[0]
        lot = replace(f.lot, instrument_id=spec.instrument_id)
        entry = f.make_entry(lot, f.prior.opens_at)
        entry = replace(entry, plan=replace(entry.plan, unit=spec.unit), reservation=replace(entry.reservation, risk=D(100000)))
        f.catalog = Catalog((spec,))
        f.entry = entry
        book = ManualBook('manual-sim-example', lot.account_ref, D(10000), f.prior.trade_date, market=spec.market)
        state = replace(f.base, positions=(lot,), orders=(entry,), manual_books=(book,), account_risk_limits=(AccountRiskLimits(lot.account_ref),))
        if model:
            form = StrategyForm('test-model', spec.market, HoldingKind.CUSTOM, 0, 5, Side.BUY, spec.instrument_id, lot.account_ref, SIM, D(10000), D('.01'))
            record = StrategyRecord(
                lot.strategy_id,
                lot.strategy_version,
                form,
                lot.policy,
                state='ACTIVE',
                parameters=StrategyParameters('1d', D('.01'), D(10000), research_model='ES10'),
            )
            state = replace(state, strategies=(record,))
        if seal:
            state = replace(state, daily_account_closes=(f.close(state, invalidated=invalid),))
        return SimpleNamespace(
            state=state,
            clock=SimpleNamespace(now=lambda: now),
            catalog=f.catalog,
            fees=f.fees,
            configuration=SimpleNamespace(environment=SIM, stock_account_ref=lot.account_ref if stock else ''),
            risk=lambda: SimpleNamespace(policy=RiskPolicy()),
            mxf_fee_per_contract=D(47),
            calendar=base,
            gateways={lot.account_ref: _NoGateway()},
            quotes={spec.instrument_id: Quote(spec.instrument_id, D(100), D(101), D(100), now, now, now.date())},
        )

    def declared(self, engine, *, remaining=0, price=D(1), source=PriceSource.DECLARED):
        now = engine.clock.now()
        instrument = engine.catalog.instruments[0]
        evidence = reduction_evidence(snapshot(remaining, ins=instrument, at=now), engine.state.positions, instrument, ())
        decision = CorrectionDecision(evidence, engine.state.account_ref, engine.state.version, now, owner_price(evidence, price, source))
        return propose_correction(engine, decision, SimpleNamespace(entries=(), receipt=SimpleNamespace(orders_at=now)))

    def test_valid_close_consumed_before_loss_and_both_existing_loss_limits_apply(self):
        e = self.engine()
        before = e.state
        after = self.declared(e)
        order = after.orders[-1]
        fee = e.fees.transaction(e.catalog.instruments[0], Side.SELL, D(1), 4, mxf_fee_per_contract=e.mxf_fee_per_contract)
        gross = (D(1) - D(100)) * 4 * D(50)
        self.assertEqual((order.filled, order.costs, after.costs, after.realized_pnl, after.daily_pnl), (4, fee, fee, gross - fee, gross - fee))
        self.assertEqual((order.broker_ref, order.plan.decision_at, order.plan.exit_lot_id), ('', AT, before.positions[0].lot_id))
        self.assertTrue(order.key.startswith('owner-correction:declared:'))
        self.assertEqual((after.positions[0].quantity, after.orders[0].reservation.risk, after.orders[0].released_quantity), (0, D(0), 4))
        self.assertEqual(after.account_daily_baselines[0].source_id, SOURCE_ID)
        self.assertEqual(after.automatic_daily_evidence.previous_close_total_pnl, D(123))
        self.assertEqual(after.daily_account_closes[0].consumed_on, AT.date())
        self.assertFalse(_changed(SimpleNamespace(state=after, catalog=e.catalog, fees=e.fees), after.daily_account_closes[0]))
        self.assertEqual(after.account_daily_locks, (*before.account_daily_locks, (before.account_ref, AT.date())))
        self.assertEqual(after.daily_locks, (AT.date(),))
        self.assertIn('account_daily_loss_limit', after.issues)
        self.assertTrue(after.automatic.auto_paused and after.stopped and not after.automatic.daily.authorized_run and not after.reconciled)
        self.assertEqual((before.event_ids, before.event_hashes, before.cursors), (after.event_ids, after.event_hashes, after.cursors))
        self.assertIs(e.state, before)
        self.assertIsNone(before.daily_account_closes[0].consumed_on)

    def test_missing_or_invalid_seal_never_revalued_or_resolved(self):
        for seal, invalid in ((False, False), (True, True)):
            with self.subTest(seal=seal):
                e = self.engine(seal=seal, invalid=invalid)
                before = e.state
                after = self.declared(e, remaining=2, price=D(98), source=PriceSource.ESTIMATED)
                self.assertEqual(before.daily_account_closes, after.daily_account_closes)
                self.assertEqual(before.account_daily_baselines, after.account_daily_baselines)
                self.assertEqual(before.automatic_daily_evidence, after.automatic_daily_evidence)
                self.assertIn(GAP, after.issues)
                self.assertTrue(after.orders[-1].key.startswith('owner-correction:estimated:'))
                self.assertEqual((after.positions[0].quantity, after.orders[0].reservation.quantity), (2, 2))
                self.assertIs(e.state, before)

    def test_cash_stock_preopen_uses_current_verified_ledger_day_for_t_plus_two(self):
        e = self.engine(stock=True, now=AT.replace(hour=8))
        after = self.declared(e, remaining=2, price=D(99))
        fee = e.fees.transaction(e.catalog.instruments[0], Side.SELL, D(99), 2)
        self.assertEqual(len(after.manual_receivables), 1)
        receipt = after.manual_receivables[0]
        self.assertEqual((receipt.account_ref, receipt.available_on, receipt.amount), (e.state.account_ref, AT.date() + timedelta(days=4), D(198) - fee))
        self.assertEqual((after.manual_acquisitions, e.state.manual_receivables), ((), ()))
        self.assertEqual(after.positions[0].sellable_quantity, 2)
        self.assertEqual(after.orders[0].released_quantity, 2)

    def test_model_loss_remains_isolated_from_platform_account_loss_but_latches_model(self):
        e = self.engine(model=True)
        prior = e.state.account_daily_locks
        after = self.declared(e)
        self.assertEqual(after.account_daily_locks, prior)
        self.assertEqual(after.automatic.research_model_daily_locks, (AT.date(),))
        self.assertIn('research_model_daily_loss_limit', after.automatic.reasons)
        self.assertIn('research_model_daily_loss_limit', after.issues)
        self.assertIn('owner_ledger_correction', after.automatic.reasons)

    def test_manual_only_loss_latches_even_when_the_independent_portfolio_baseline_is_pending(self):
        e = self.engine(seal=False)
        before = e.state
        book = replace(before.manual_books[0], opening_day=AT.date(), reasons=('existing_guard',))
        lot = replace(before.positions[0], strategy_id=book.book_id, entry_trade_date=AT.date())
        entry = replace(
            before.orders[0],
            plan=replace(before.orders[0].plan, strategy_id=book.book_id, decision_at=AT.replace(hour=9), deadline=AT.replace(hour=9, minute=1)),
        )
        e.state = replace(before, manual_books=(book,), positions=(lot,), orders=(entry,), account_risk_limits=(), daily_baseline_required=True)
        for price, hit in ((D(99), False), (D(1), True)):
            with self.subTest(price=price):
                after = self.declared(e, price=price)
                self.assertEqual(AT.date() in after.daily_locks, hit)
                self.assertEqual(after.manual_books[0].halted, hit)
                self.assertEqual('risk_rejected' in after.manual_books[0].reasons, hit)
                self.assertIn('existing_guard', after.manual_books[0].reasons)
                self.assertTrue(after.daily_baseline_required)
                self.assertEqual(after.account_daily_baselines, ())
                self.assertEqual(after.account_daily_locks, before.account_daily_locks)
        with localcontext() as ambient:
            ambient.prec = 2
            near = self.declared(e, price=D(51))
        self.assertEqual(near.realized_pnl, D(-9989))
        self.assertNotIn(AT.date(), near.daily_locks)
        self.assertEqual(near.manual_books, e.state.manual_books)

    def test_unverified_remaining_quote_cannot_create_or_overwrite_an_unproved_portfolio_mark(self):
        for quality, age in (('DELAYED', 0), ('VERIFIED', 31)):
            with self.subTest(quality=quality, age=age):
                e = self.engine()
                e.state = replace(e.state, daily_pnl=D(321))
                key = e.catalog.instruments[0].instrument_id
                e.quotes[key] = replace(e.quotes[key], quality=quality, bid=D(1), ask=D(2), last=D(1), source_at=AT - timedelta(seconds=age))
                after = self.declared(e, remaining=2, price=D(99))
                self.assertIn('stale_quote', after.issues)
                self.assertEqual(after.daily_pnl, e.state.daily_pnl)
                self.assertEqual(after.daily_locks, e.state.daily_locks)
                self.assertEqual((after.positions[0].quantity, after.orders[-1].filled), (2, 2))

    def test_missing_account_market_fails_closed_without_even_inspecting_the_gateway(self):
        e = self.engine()
        e.state = replace(e.state, manual_books=(replace(e.state.manual_books[0], market=None),))
        with self.assertRaises(DomainError) as caught:
            self.declared(e)
        self.assertEqual(caught.exception.code, 'capability_missing')

    def test_observed_partial_terminal_uses_actual_ref_and_fills_only_real_quantity(self):
        e = self.engine()
        before = e.state
        lot = before.positions[0]
        spec = e.catalog.instruments[0]
        entry = before.orders[0]
        at = AT - timedelta(minutes=5)
        submitted = AT - timedelta(minutes=10)
        order = ExternalTerminalOrder(
            'real-exit',
            lot.account_ref,
            spec.instrument_id,
            Side.SELL,
            spec.unit,
            4,
            2,
            OrderStatus.CANCELED,
            D(93),
            (FillEvent(lot.account_ref, 'exit-exec', spec.instrument_id, Side.SELL, 2, spec.unit, D(94), None, at),),
            submitted,
        )
        evidence = reduction_evidence(
            snapshot(2, refs=(order.broker_ref,), ins=spec),
            before.positions,
            spec,
            (order,),
            entry_decisions=((lot.lot_id, entry.plan.decision_at),),
            sessions=e.calendar.sessions,
        )
        decision = CorrectionDecision(evidence, lot.account_ref, before.version, AT, None)
        entry_deal = FillEvent(
            lot.account_ref, 'entry-exec', spec.instrument_id, Side.BUY, 4, spec.unit, D(100), None, entry.plan.decision_at + timedelta(seconds=2)
        )
        evidence_read = SimpleNamespace(entries=(EntryExecutionProof(lot.lot_id, entry.broker_ref, (entry_deal,)),), receipt=SimpleNamespace(orders_at=AT))
        after = propose_correction(e, decision, evidence_read)
        close = after.orders[-1]
        self.assertEqual(
            (close.broker_ref, close.plan.quantity, close.filled, close.average_price, close.status), ('real-exit', 4, 2, D(94), OrderStatus.CANCELED)
        )
        self.assertEqual(after.orders[0].released_quantity, 2)
        self.assertTrue(close.key.startswith('owner-correction:observed:'))
        with self.assertRaises(DomainError):
            propose_correction(e, decision, SimpleNamespace(entries=(), receipt=evidence_read.receipt))
        self.assertIs(e.state, before)

    def test_evidence_time_uses_product_day_and_only_explicit_actual_futures_night(self):
        e = self.engine()
        future = e.catalog.instruments[0]
        stock = self.engine(stock=True).catalog.instruments[0]
        night = TradingSession(AT.date(), DAY.opens_at - timedelta(hours=18), DAY.opens_at - timedelta(hours=4), 'NIGHT')
        base = replace(e.calendar, sessions=tuple(sorted((*e.calendar.sessions, night), key=lambda row: row.opens_at)))
        futures = correction_evidence_calendar(base, future)
        shares = correction_evidence_calendar(base, stock)
        early = AT.replace(hour=8, minute=45, second=2)
        proved_night = night.opens_at + timedelta(minutes=1)
        self.assertEqual(_trade_day(early, futures.sessions), AT.date())
        self.assertEqual(_trade_day(proved_night, futures.sessions), AT.date())
        for stamp, calendar in (
            (early, shares),
            (proved_night, shares),
            (proved_night, correction_evidence_calendar(e.calendar, future)),
            (early - timedelta(minutes=1), futures),
            (night.closes_at + timedelta(seconds=1), futures),
        ):
            with self.subTest(stamp=stamp), self.assertRaises(DomainError):
                _trade_day(stamp, calendar.sessions)

    def test_contract_expiry_cutoff_is_stricter_than_the_whole_futures_account(self):
        for minute, allowed in ((29, True), (30, False), (35, False)):
            e = self.engine(now=AT.replace(hour=13, minute=minute), seal=False)
            future = replace(e.catalog.instruments[0], expiry=AT.date())
            other = replace(e.catalog.instruments[0], instrument_id='TMF202610')
            e.catalog = Catalog((future, other))
            if allowed:
                self.assertEqual(self.declared(e).positions[0].quantity, 0)
            else:
                with self.assertRaises(DomainError):
                    self.declared(e)

    def test_authenticated_nonprimary_account_never_rebinds_primary_ledger_or_other_orders(self):
        e = self.engine(seal=False)
        extra = self.engine(stock=True, seal=False)
        target = e.state.account_ref
        primary = 'other-stock'
        a = e.state
        # Keep an actual position and its owned original order in primary scope.
        b = extra.state
        other_lot = replace(b.positions[0], lot_id='other-lot', account_ref=primary)
        old = b.orders[0]
        other_order = replace(
            old,
            order_id=other_lot.lot_id,
            key='original-other',
            broker_ref='other-broker-ref',
            plan=replace(old.plan, account_ref=primary),
            reservation=replace(old.reservation, account_ref=primary),
        )
        other_book = replace(b.manual_books[0], book_id='manual-sim-other', account_ref=primary)
        original = replace(
            a, account_ref=primary, positions=(other_lot, *a.positions), orders=(other_order, *a.orders), manual_books=(other_book, *a.manual_books)
        )
        e.state = original
        instrument = e.catalog.instruments[0]
        e.catalog = Catalog((instrument, *extra.catalog.instruments))
        e.quotes = {**e.quotes, **extra.quotes}
        e.gateways = {target: _NoGateway(), primary: _NoGateway()}
        scoped = replace(original, account_ref=target)
        calendar = correction_evidence_calendar(e.calendar, instrument)
        scope = ManualScope('sinopac-simulation', 2, SIM, target, 'fake-healthy-generation', 3)
        context = ServerContext(scoped, scope, calendar.day_session(AT.date()), e.catalog.instruments, True, True, calendar)
        obs = snapshot(2, ins=instrument)
        receipt = ReadReceipt(obs, (), 'actual-second-fixture', AT, AT, AT, AT, 10, 11)
        read = SimpleNamespace(receipt=receipt, entries=())
        evidence = reduction_evidence(obs, a.positions, instrument, ())
        decision = CorrectionDecision(evidence, target, scoped.version, AT, owner_price(evidence, D(99), PriceSource.DECLARED))
        after = propose_scoped_correction(e, scoped, decision, read, context=context)
        self.assertIs(e.state, original)
        self.assertEqual(after.account_ref, primary)
        self.assertEqual((after.positions[0], after.orders[0]), (other_lot, other_order))
        self.assertEqual((after.positions[1].quantity, after.orders[-1].plan.account_ref, after.orders[-1].filled), (2, target, 2))
        self.assertEqual(after.positions[0], original.positions[0])
        tampered = replace(scoped, issues=())
        duplicate = replace(original, positions=(replace(other_lot, lot_id=a.positions[0].lot_id), *a.positions))
        wrong_obs = replace(receipt, observation=replace(obs, account_ref=primary, positions=tuple(replace(row, account_ref=primary) for row in obs.positions)))
        for global_state, local, ctx, raw in (
            (original, original, replace(context, state=original), read),
            (original, tampered, replace(context, state=tampered), read),
            (original, scoped, replace(context, scope=replace(scope, account_ref=primary)), read),
            (original, scoped, context, SimpleNamespace(receipt=wrong_obs, entries=())),
            (original, scoped, replace(context, writable=False), read),
            (duplicate, scoped, context, read),
        ):
            e.state = global_state
            with self.subTest(scope=ctx.scope.account_ref), self.assertRaises(DomainError):
                propose_scoped_correction(e, local, decision, raw, context=ctx)
            self.assertIs(e.state, global_state)
