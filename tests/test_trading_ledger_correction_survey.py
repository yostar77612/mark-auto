"""Two actual synthetic reads and a server-bound receipt, with no execution port."""

from dataclasses import replace
from datetime import timedelta
from decimal import Decimal as D
from unittest import TestCase

from quantlab.trading.application.automatic_state import ForcedAttempt
from quantlab.trading.application.ledger_correction_evidence import PriceSource
from quantlab.trading.application.ledger_correction_survey import CorrectionSurveys, ReadReceipt, ServerContext
from quantlab.trading.application.manual_book import ManualRequest
from quantlab.trading.application.manual_contracts import ManualScope
from quantlab.trading.application.state import AppState, LocalOrder
from quantlab.trading.domain.calendar import TradingCalendar, TradingSession
from quantlab.trading.domain.models import Environment, OrderPlan, OrderStatus, Reservation, Side
from quantlab.trading.domain.validation import DomainError
from quantlab.trading.ports.contracts import BrokerOrder
from tests.test_trading_ledger_correction_evidence import AT, DAY, ENTRY, INS, LOT, SIM, snapshot, trade


def seconds(value):
    return AT + timedelta(seconds=value)


def receipt(offset, q=2, *, observed=False, order_rows=(), observed_limit='104'):
    as_of = seconds(offset)
    if observed:
        external = (trade('actual-external', 2, ((2, '105'),), limit=observed_limit),)
        obs = snapshot(q, refs=('actual-external',), at=as_of)
    else:
        external = ()
        obs = snapshot(q, at=as_of)
    ns = round(offset * 1_000_000_000)
    return ReadReceipt(replace(obs, orders=order_rows), external, f'read-{offset}', as_of, as_of, as_of, as_of, ns, ns)


class CorrectionSurveyTests(TestCase):
    def setUp(self):
        self.service = CorrectionSurveys()
        self.scope = ManualScope('context', 3, SIM, 'sim-A', 'connection', 2)
        self.session = DAY
        plan = OrderPlan(
            'entry-plan', 'sim-A', SIM, INS.instrument_id, 'strategy', 1, Side.BUY, 4, INS.unit, D(100), D(90), False, seconds(-86400), seconds(-86380), 1
        )
        reserved = Reservation('res', 'sim-A', INS.instrument_id, 'risk', D(0), D(100), 4, OrderStatus.FILLED)
        self.entry = LocalOrder(
            LOT.lot_id, 'entry-key', 'hash', plan, LOT.policy, reserved, OrderStatus.FILLED, filled=4, average_price=D(100), broker_ref='actual-entry'
        )
        self.state = AppState(version=2, environment=SIM, account_ref='sim-A', trading_day=AT.date(), positions=(LOT,), orders=(self.entry,))
        self.ctx = ServerContext(self.state, self.scope, self.session, (INS,), True, True)

    def start(self, first=None, ctx=None):
        return self.service.survey(ctx or self.ctx, first or receipt(0), INS.instrument_id, now=AT)[0]

    def finish(self, token, second=None, *, ctx=None, now=10, **options):
        values = dict(token=token, lot_ids=(LOT.lot_id,), confirmed=True, clicked_at=seconds(5), now=seconds(now), price=D(101), source=PriceSource.DECLARED)
        values.update(options)
        return self.service.confirm(ctx or self.ctx, second or receipt(now), **values)

    def test_owner_decision_at_current_time_never_deal_time_and_consumes_once(self):
        token = self.start()
        result = self.finish(token)
        self.assertEqual(result.decision_at, seconds(10))
        self.assertEqual((result.account_ref, result.version, result.owner_price.price), ('sim-A', 2, D(101)))
        self.assertEqual(self.ctx.state, self.state)
        with self.assertRaises(DomainError):
            self.finish(token)

    def test_exact_inclusive_boundaries_and_distinct_actual_reads(self):
        for now in (10, 30):
            self.assertEqual(self.finish(self.start(), now=now).decision_at, seconds(now))
        for now in (9.999999, 30.000001):
            with self.subTest(now=now), self.assertRaises(DomainError):
                self.finish(self.start(), now=now)
        for second in (
            replace(receipt(10), read_id='read-0'),
            replace(receipt(10), started_ns=9_999_999_999),
            replace(receipt(10), finished_ns=30_000_000_001),
        ):
            with self.assertRaises(DomainError):
                self.finish(self.start(), second)
        with self.assertRaises(DomainError):
            replace(receipt(10), positions_at=AT)
        with self.assertRaises(DomainError):
            replace(receipt(10), orders_at=AT)
        with self.assertRaises(DomainError):
            replace(receipt(10), observation=snapshot(at=AT))
        with self.assertRaises(DomainError):
            self.finish(self.start(), clicked_at=seconds(10.1))

    def test_wrong_token_confirmation_or_case_b_price(self):
        for opts in ({'confirmed': False}, {'confirmed': 1}, {'lot_ids': ()}, {'source': None}, {'price': None}):
            with self.subTest(opts=opts), self.assertRaises(DomainError):
                self.finish(self.start(), **opts)
        self.start()
        with self.assertRaises(DomainError):
            self.finish('wrong')

    def test_scope_ledger_and_stable_read_economics(self):
        for ctx in (
            replace(self.ctx, scope=replace(self.scope, connection_revision=3)),
            replace(self.ctx, state=replace(self.state, version=3)),
            replace(self.ctx, scope=replace(self.scope, context_id='other')),
            replace(self.ctx, writable=False),
            replace(self.ctx, connected=False),
        ):
            with self.subTest(ctx=ctx.scope.context_id), self.assertRaises(DomainError):
                self.finish(self.start(), ctx=ctx)
        with self.assertRaises(DomainError):
            self.finish(self.start(), receipt(10, q=1))
        first = receipt(0, observed=True)
        second = receipt(10, observed=True)
        result = self.finish(self.start(first), second, price=None, source=None)
        self.assertEqual(result.evidence.observed[0].order.broker_ref, 'actual-external')
        self.assertIsNone(result.owner_price)
        with self.assertRaises(DomainError):
            self.finish(self.start(first), receipt(10, observed=True, observed_limit='103'), price=None, source=None)
        with self.assertRaises(DomainError):
            self.finish(self.start(first), second)

    def test_observed_claim_binds_actual_entry_order_decision_not_just_lot_direction(self):
        first = receipt(0, observed=True)
        second = receipt(10, observed=True)
        entry = replace(self.entry, plan=replace(self.entry.plan, decision_at=ENTRY, deadline=ENTRY + timedelta(seconds=20)))
        ctx = replace(self.ctx, state=replace(self.state, orders=(entry,)))
        valid = self.finish(self.start(first, ctx=ctx), second, ctx=ctx, price=None, source=None)
        self.assertEqual(valid.evidence.observed[0].lot_id, LOT.lot_id)
        external = first.external[0]
        bad = replace(external, deals=(replace(external.deals[0], occurred_at=ENTRY - timedelta(minutes=3)),))
        with self.assertRaises(DomainError):
            self.start(replace(first, external=(bad,)), ctx=ctx)
        # Even when the same external row remains visible, a changed original decision
        # cannot be mistaken for the already-shown valid evidence.
        token = self.start(first, ctx=ctx)
        moved = replace(entry, plan=replace(entry.plan, decision_at=AT, deadline=AT + timedelta(seconds=20)))
        changed = replace(ctx, state=replace(ctx.state, orders=(moved,)))
        with self.assertRaises(DomainError):
            self.finish(token, second, ctx=changed, price=None, source=None)

    def test_observed_claim_rejects_prior_trading_date_with_complete_calendar(self):
        plain = receipt(0, observed=True)
        earlier = TradingSession(AT.date() - timedelta(days=3), DAY.opens_at - timedelta(days=3), DAY.closes_at - timedelta(days=3))
        calendar = TradingCalendar('account-day', 'v1', 'fixture', (earlier, DAY))
        original = earlier.opens_at - timedelta(minutes=10)
        entry = replace(self.entry, plan=replace(self.entry.plan, decision_at=original, deadline=original + timedelta(seconds=20)))
        ctx = replace(self.ctx, state=replace(self.state, orders=(entry,)), calendar=calendar)
        self.assertTrue(self.start(plain, ctx=ctx))
        bad = plain.external[0]
        bad = replace(bad, deals=(replace(bad.deals[0], occurred_at=earlier.opens_at + timedelta(minutes=10)),))
        with self.assertRaises(DomainError):
            self.start(replace(plain, external=(bad,)), ctx=ctx)

    def test_mapped_refresh_timestamp_may_differ_but_economic_changes_must_fail(self):
        row = BrokerOrder(self.entry.order_id, self.entry.plan, 4, D(100), OrderStatus.FILLED, self.entry.broker_ref, AT)
        token = self.start(receipt(0, order_rows=(row,)))
        self.assertEqual(self.finish(token, receipt(10, order_rows=(replace(row, updated_at=seconds(10)),))).version, 2)
        for bad in (replace(row, status=OrderStatus.CANCELED), replace(row, broker_order_ref='different'), replace(row, average_price=D(99))):
            with self.assertRaises(DomainError):
                self.finish(self.start(receipt(0, order_rows=(row,))), receipt(10, order_rows=(bad,)))

    def test_rejects_changed_day_close_live_or_unknown_work(self):
        pending = ManualRequest(self.scope, 'manual', 'AMEND', 'hash')
        for state in (
            replace(self.state, trading_day=seconds(-86400).date()),
            replace(self.state, environment=Environment.LOCAL),
            replace(self.state, environment=Environment.LIVE),
            replace(self.state, engine_closed=True),
            replace(self.state, issues=('state_conflict',)),
            replace(self.state, manual_requests=(pending,)),
            replace(self.state, orders=()),
            replace(self.state, automatic=replace(self.state.automatic, auto_paused=False)),
            replace(self.state, orders=(replace(self.entry, status=OrderStatus.UNKNOWN),)),
            replace(self.state, automatic=replace(self.state.automatic, forced_attempts=(ForcedAttempt('any', 1, AT),))),
        ):
            with self.subTest(state=state.environment), self.assertRaises(DomainError):
                self.start(ctx=replace(self.ctx, state=state))
        close = replace(self.session, opens_at=seconds(-3600), closes_at=seconds(10))
        ctx = replace(self.ctx, session=close)
        with self.assertRaises(DomainError):
            self.finish(self.start(ctx=ctx), ctx=ctx)

    def test_unrelated_positions_unknown_instruments_and_unowned_amends(self):
        unrelated = replace(LOT, lot_id='another', instrument_id='other')
        ctx = replace(self.ctx, state=replace(self.state, positions=(LOT, unrelated)))
        with self.assertRaises(DomainError):
            self.start(ctx=ctx)
        with self.assertRaises(DomainError):
            self.start(ctx=replace(ctx, instruments=(INS, replace(INS, instrument_id='other'))))
        first = receipt(0)
        bad = replace(first, observation=replace(first.observation, amended_prices=((self.entry.order_id, D(109)),)))
        with self.assertRaises(DomainError):
            self.start(bad)
