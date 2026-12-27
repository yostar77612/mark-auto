"""Offline predicates only; not integration or correction ledger acceptance."""

from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal as D
from unittest import TestCase

from quantlab.trading.application.ledger_correction_evidence import ExternalTerminalOrder, PriceSource, owner_price, reduction_evidence
from quantlab.trading.domain.calendar import TradingSession
from quantlab.trading.domain.models import Environment, HoldingPolicy, InstrumentSpec, Market, OrderStatus, PositionLot, QuantityUnit, Side
from quantlab.trading.domain.validation import DomainError
from quantlab.trading.ports.contracts import BrokerPosition, FillEvent
from quantlab.trading.ports.manual import ManualAccountObservation, UnmappedBrokerOrder

AT = datetime(2026, 10, 23, 10, tzinfo=timezone(timedelta(hours=8)))
DAY = TradingSession(AT.date(), AT.replace(hour=9), AT.replace(hour=13, minute=45))
ENTRY = AT - timedelta(minutes=30)
SIM = Environment.BROKER_SIMULATION
INS = InstrumentSpec(
    'X-202610', Market.INDEX_FUTURE, 'TWD', QuantityUnit.CONTRACT, 1, D(50), D(1), 'X', 'v1', 'fixture', AT, date(2026, 10, 31), delivery_month='202610'
)
LOT = PositionLot('lot-A', 'sim-A', INS.instrument_id, 'strategy', 1, HoldingPolicy(), 4, D(100), AT.date(), 4)


def snapshot(q=0, *, refs=(), at=AT, ins=INS):
    pos = (
        (
            BrokerPosition(
                'sim-A', ins.instrument_id, q, abs(q), ins.unit, D(100), 'SHIOAJI_OBSERVED_UNFINANCED_CASH_LONG' if ins.market is Market.STOCK else 'fixture'
            ),
        )
        if q
        else ()
    )
    return ManualAccountObservation('sim-A', SIM, (), pos, (), at, unmapped=tuple(UnmappedBrokerOrder(ref) for ref in refs))


def trade(ref, qty, prices=(), *, side=Side.SELL, status=OrderStatus.FILLED, limit='0'):
    fills = tuple(FillEvent('sim-A', f'{ref}.{n}', INS.instrument_id, side, count, INS.unit, D(px), None, AT) for n, (count, px) in enumerate(prices))
    submitted_at = AT - timedelta(minutes=1) if not fills else None
    return ExternalTerminalOrder(
        ref, 'sim-A', INS.instrument_id, side, INS.unit, qty, sum(row.quantity for row in fills), status, D(limit), fills, submitted_at
    )


def with_chronology(observation, lots, spec, rows):
    return reduction_evidence(observation, lots, spec, rows, entry_decisions=tuple((lot.lot_id, ENTRY) for lot in lots), sessions=(DAY,))


class CorrectionEvidenceTests(TestCase):
    def test_observed_multi_fill_and_zero_cancel_keep_actual_evidence_and_market_fallback(self):
        close = trade('REAL1', 4, ((1, '111'), (3, '110')))
        cancel = trade('REAL2', 4, status=OrderStatus.CANCELED, limit='102')
        plan = with_chronology(snapshot(refs=('REAL1', 'REAL2')), (LOT,), INS, (cancel, close))
        self.assertEqual(
            [(row.order.broker_ref, row.limit_price, row.average_price) for row in plan.observed],
            [('REAL1', D('110.25'), D('110.25')), ('REAL2', D(102), D(0))],
        )
        self.assertEqual(plan.observed[0].order.deals, close.deals)
        with self.assertRaises(DomainError):
            owner_price(plan, D(99), PriceSource.DECLARED)

    def test_observed_canceled_partial_and_short_partial(self):
        row = trade('r', 4, ((2, '91'),), side=Side.BUY, status=OrderStatus.CANCELED, limit='92')
        plan = with_chronology(snapshot(-2, refs=('r',)), (replace(LOT, direction=Side.SELL),), INS, (row,))
        self.assertEqual((plan.reductions[0].quantity, plan.observed[0].limit_price), (2, D(92)))

    def test_declared_requires_real_positive_tick_and_explicit_classification(self):
        plan = reduction_evidence(snapshot(2), (LOT,), INS, ())
        self.assertEqual((plan.reductions[0].quantity, plan.observed), (2, ()))
        self.assertFalse(owner_price(plan, D(110), PriceSource.DECLARED, D(100)).quote_warning)
        self.assertTrue(owner_price(plan, D(111), PriceSource.ESTIMATED, D(100)).quote_warning)
        for px, source in (
            (D(0), PriceSource.DECLARED),
            (D('101.2'), PriceSource.DECLARED),
            (100.0, PriceSource.DECLARED),
            (D('NaN'), PriceSource.ESTIMATED),
            (D(101), PriceSource.OBSERVED),
            (D(101), 'estimated'),
        ):
            with self.subTest(px=px, source=source), self.assertRaises(DomainError):
                owner_price(plan, px, source)

    def test_no_new_or_flipped_exposure(self):
        for quantity in (4, 5, -1):
            with self.subTest(quantity=quantity), self.assertRaises(DomainError):
                reduction_evidence(snapshot(quantity), (LOT,), INS, ())

    def test_no_unrelated_orders_or_invented_rows(self):
        valid = trade('r', 4, ((4, '112'),))
        obs = snapshot(refs=('r',))
        invalid = (
            (obs, ()),
            (snapshot(), (valid,)),
            (snapshot(refs=('r', 'r')), (valid, valid)),
            (replace(obs, unmapped=(UnmappedBrokerOrder('r', ('possible-local',)),)), (valid,)),
            (obs, (replace(valid, account_ref='another'),)),
            (obs, (replace(valid, instrument_id='other'),)),
            (obs, (replace(valid, side=Side.BUY),)),
            (obs, (replace(valid, unit=QuantityUnit.SHARE),)),
            (obs, (replace(valid, status=OrderStatus.ACCEPTED),)),
            (obs, (replace(valid, deals=()),)),
            (obs, (replace(valid, deals=(replace(valid.deals[0], occurred_at=AT + timedelta(seconds=1)),)),)),
            (obs, (replace(valid, deals=(replace(valid.deals[0], side=Side.BUY),)),)),
            (obs, (replace(valid, deals=(replace(valid.deals[0], quantity=2),) * 2),)),
            (obs, (trade('r', 4, status=OrderStatus.CANCELED),)),
        )
        for i, (observation, rows) in enumerate(invalid):
            with self.subTest(case=i), self.assertRaises(DomainError):
                with_chronology(observation, (LOT,), INS, rows)

    def test_multi_lot_full_unique_or_reject(self):
        lots = (LOT, replace(LOT, lot_id='lot-B', quantity=2, sellable_quantity=2))
        self.assertEqual(len(reduction_evidence(snapshot(), lots, INS, ()).reductions), 2)
        first, second = trade('r4', 4, ((4, '110'),)), trade('r2', 2, ((2, '100'),))
        plan = with_chronology(snapshot(refs=('r4', 'r2')), lots, INS, (first, second))
        self.assertEqual({(row.order.broker_ref, row.lot_id) for row in plan.observed}, {('r4', 'lot-A'), ('r2', 'lot-B')})
        for obs, rows in (
            (snapshot(1), ()),
            (snapshot(refs=('r6',)), (trade('r6', 6, ((6, '110'),)),)),
            (snapshot(refs=('r4', 'r2', 'c')), (first, second, trade('c', 1, status=OrderStatus.CANCELED, limit='100'))),
        ):
            with self.subTest(rows=len(rows)), self.assertRaises(DomainError):
                with_chronology(obs, lots, INS, rows)
        with self.assertRaises(DomainError):
            reduction_evidence(snapshot(), (LOT, replace(lots[1], direction=Side.SELL)), INS, ())

    def test_observed_claim_requires_each_deal_after_original_entry_decision(self):
        row = trade('r', 4, ((2, '110'), (2, '111')))
        obs = snapshot(refs=('r',))
        self.assertEqual(with_chronology(obs, (LOT,), INS, (row,)).reductions[0].quantity, 4)
        for at in (ENTRY - timedelta(minutes=3), ENTRY):
            changed = replace(row, deals=(replace(row.deals[0], occurred_at=at), row.deals[1]))
            with self.subTest(at=at), self.assertRaises(DomainError):
                with_chronology(obs, (LOT,), INS, (changed,))
        with self.assertRaises(DomainError):
            reduction_evidence(obs, (LOT,), INS, (row,))
        with self.assertRaises(DomainError):
            reduction_evidence(obs, (LOT,), INS, (row,), entry_decisions=((LOT.lot_id, ENTRY),), sessions=(DAY, DAY))

    def test_verified_trade_date_and_not_naive_civil_date_controls_attribution(self):
        # A futures night session belongs to the following trading day.
        night = TradingSession(AT.date(), DAY.opens_at - timedelta(hours=18), DAY.opens_at - timedelta(hours=4), 'NIGHT')
        moment = night.opens_at + timedelta(hours=1)
        row = trade('night', 4, ((4, '110'),))
        row = replace(row, deals=(replace(row.deals[0], occurred_at=moment.astimezone(timezone.utc)),))
        obs = snapshot(refs=('night',))
        decisions = ((LOT.lot_id, night.opens_at + timedelta(minutes=1)),)
        self.assertEqual(reduction_evidence(obs, (LOT,), INS, (row,), entry_decisions=decisions, sessions=(night, DAY)).observed[0].lot_id, LOT.lot_id)
        with self.assertRaises(DomainError):
            reduction_evidence(obs, (LOT,), INS, (row,), entry_decisions=decisions, sessions=(DAY,))
        prior = replace(DAY, trade_date=AT.date() - timedelta(days=3), opens_at=DAY.opens_at - timedelta(days=3), closes_at=DAY.closes_at - timedelta(days=3))
        old = replace(row, deals=(replace(row.deals[0], occurred_at=prior.opens_at + timedelta(minutes=1)),))
        decisions = ((LOT.lot_id, prior.opens_at - timedelta(minutes=1)),)
        # The old deal is after the decision but still before the lot entry trading day.
        with self.assertRaises(DomainError):
            reduction_evidence(obs, (LOT,), INS, (old,), entry_decisions=decisions, sessions=(prior, DAY))

    def test_canceled_zero_fill_needs_its_own_attributable_timestamp(self):
        filled = trade('r', 4, ((4, '110'),))
        canceled = trade('c', 4, status=OrderStatus.CANCELED, limit='101')
        obs = snapshot(refs=('r', 'c'))
        self.assertEqual(len(with_chronology(obs, (LOT,), INS, (filled, canceled)).observed), 2)
        for stamp in (None, ENTRY, ENTRY - timedelta(seconds=1), AT + timedelta(seconds=1), AT.replace(tzinfo=None)):
            with self.subTest(stamp=stamp), self.assertRaises(DomainError):
                with_chronology(obs, (LOT,), INS, (filled, replace(canceled, submitted_at=stamp)))

    def test_unverified_cash_stock_fails(self):
        stock = InstrumentSpec('cash-stock', Market.STOCK, 'TWD', QuantityUnit.SHARE, 1000, D(1), D('0.05'), 'cash-stock', 'v1', 'fixture', AT)
        observation = snapshot(2, ins=stock)
        lot = replace(LOT, instrument_id=stock.instrument_id)
        self.assertEqual(reduction_evidence(observation, (lot,), stock, ()).reductions[0].quantity, 2)
        with self.assertRaises(DomainError):
            reduction_evidence(replace(observation, positions=(replace(observation.positions[0], source='UNKNOWN'),)), (lot,), stock, ())
