"""Financial oracle using an actual unconsumed prior-day seal, not a hand-assembled baseline."""

import unittest
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal as D
from types import SimpleNamespace as NS

import test_m2_daily_closes as closing_fixture
from quantlab.trading.application.codec import dumps
from quantlab.trading.application.daily_closes import _changed, daily_close_evidence
from quantlab.trading.application.ledger_correction_evidence import PriceSource, owner_price, reduction_evidence
from quantlab.trading.application.ledger_correction_state import propose_correction
from quantlab.trading.application.ledger_correction_survey import CorrectionDecision
from quantlab.trading.application.state import replace_order
from quantlab.trading.domain.costs import FeeSchedule
from quantlab.trading.domain.models import OrderStatus, Side
from quantlab.trading.domain.strategy import effective_strategy_spec
from quantlab.trading.ports.manual import ManualAccountObservation
from quantlab.trading.ports.contracts import BrokerPosition
from quantlab.trading.domain.risk import RiskPolicy


class StockEconomicTests(unittest.TestCase):
    def test_real_close_consumed_t_plus_two_over_weekend_and_loss_on_partial_stock(self):
        for price_source in (PriceSource.DECLARED, PriceSource.ESTIMATED):
            with self.subTest(source=price_source):
                fixture = closing_fixture.DailyClosesTests()
                fixture.setUp()
                e = fixture.engine
                e.fees = FeeSchedule()
                e.risk = lambda: NS(policy=RiskPolicy())
                stock = fixture.stock
                fixture.day = next(day for day in e.calendar.days if day >= fixture.day and day.weekday() == 3)
                thu = fixture.day
                fri = fixture.target()
                self.assertEqual(fri.weekday(), 4)
                lot = replace(fixture.lot, entry_trade_date=thu, quantity=2000, sellable_quantity=2000)
                entry = e.state.orders[-1]
                when = fixture.session().opens_at + timedelta(minutes=1)
                e.state = replace(
                    e.state,
                    positions=(lot,),
                    trading_day=thu,
                    account_daily_baselines=tuple(replace(b, trade_date=thu) for b in e.state.account_daily_baselines),
                )
                e.state = replace_order(
                    e.state,
                    replace(
                        entry,
                        filled=2000,
                        costs=D(27),
                        broker_ref='genuine-fixture-ref',
                        reservation=replace(entry.reservation, quantity=2000, cash=D(0), risk=D(80000), status=OrderStatus.FILLED),
                        plan=replace(entry.plan, quantity=2000, decision_at=when, deadline=when + timedelta(seconds=20)),
                    ),
                )
                seal, _ = fixture.seal()
                self.assertIsNone(seal.consumed_on)
                self.assertFalse(_changed(e, seal))
                evidenced = daily_close_evidence(e, fri)
                self.assertEqual(evidenced.account_previous_close, ((lot.account_ref, seal.net_pnl),))
                now = fixture.session(day=fri).opens_at + timedelta(minutes=61)
                e.clock.value = now
                e.state = replace(
                    e.state, trading_day=fri, stopped=True, reconciled=False, issues=('account_daily_baseline_required', 'reconciliation_required')
                )
                e.gateways[lot.account_ref] = object()  # The proposal has no right to call the venue.
                old = dumps(e.state)
                fresh = fixture.quote(source_at=now, received_at=now, trade_date=fri)
                self.assertEqual(fresh.source_at, now)
                observed = BrokerPosition(lot.account_ref, lot.instrument_id, 1000, 1000, stock.unit, D(10), 'SHIOAJI_OBSERVED_UNFINANCED_CASH_LONG')
                receipt = ManualAccountObservation(lot.account_ref, e.state.environment, (), (observed,), (), now)
                proof = reduction_evidence(receipt, e.state.positions, stock, ())
                px = D(2)
                decision = CorrectionDecision(proof, lot.account_ref, e.state.version, now, owner_price(proof, px, price_source, D(10)))
                proposal = propose_correction(e, decision, NS(entries=(), receipt=NS(orders_at=now)))
                self.assertEqual(dumps(e.state), old)
                corrected = proposal.orders[-1]
                rem = proposal.positions[0]
                sale = proposal.manual_receivables[-1]
                cost = e.fees.transaction(effective_strategy_spec(stock), Side.SELL, px, 1000, mxf_fee_per_contract=e.mxf_fee_per_contract)
                self.assertEqual((corrected.filled, corrected.costs, corrected.broker_ref, corrected.plan.decision_at), (1000, cost, '', now))
                self.assertEqual((rem.quantity, rem.sellable_quantity, rem.realized_pnl), (1000, 1000, (px - lot.entry_price) * 1000 * stock.multiplier - cost))
                self.assertEqual((sale.available_on, sale.amount), (e.calendar.advance(fri, 2), 1000 * px - cost))
                self.assertEqual((sale.available_on.weekday(), (sale.available_on - fri).days), (1, 4))
                self.assertIn((lot.account_ref, fri), proposal.account_daily_locks)
                self.assertEqual(proposal.automatic_daily_evidence, evidenced)
                self.assertEqual(proposal.daily_account_closes[0], replace(seal, consumed_on=fri))
                self.assertNotIn('daily_close_unverified', proposal.issues)
                e.state = proposal
                self.assertEqual(daily_close_evidence(e, fri), evidenced)
                self.assertFalse(_changed(e, proposal.daily_account_closes[0]))
