"""Pure pre-persist invariant fixtures, not the B1-B14 integration gate."""

from dataclasses import replace
from datetime import timedelta
from decimal import Decimal as D
from types import SimpleNamespace
from unittest import TestCase

from quantlab.trading.application.context import Catalog
from quantlab.trading.application.daily_closes import DailyAccountClose, SOURCE_ID, _financial_fingerprint, _order_fingerprint
from quantlab.trading.application.daily_retention import DailyCloseArchive, order_digest
from quantlab.trading.application.ledger_correction_evidence import PriceSource, owner_price, reduction_evidence
from quantlab.trading.application.ledger_correction_projection import EntryExecutionProof, require_correction_projection, require_entry_inventory
from quantlab.trading.application.ledger_correction_survey import CorrectionDecision
from quantlab.trading.application.registry import initialize
from quantlab.trading.application.sessions import DailyBaselineEvidence, fee_fingerprint
from quantlab.trading.application.state import AppState, LocalOrder
from quantlab.trading.domain.calendar import TradingCalendar
from quantlab.trading.domain.costs import FeeSchedule
from quantlab.trading.domain.models import OrderPlan, OrderStatus, Reservation, Side
from quantlab.trading.domain.risk import AccountDailyBaseline
from quantlab.trading.domain.validation import DomainError
from quantlab.trading.ports.contracts import FillEvent
from tests.test_trading_ledger_correction_evidence import AT, DAY, INS, LOT, SIM, snapshot, trade


class CorrectionProjectionTests(TestCase):
    def setUp(self):
        initialize()
        self.fees = FeeSchedule()
        self.catalog = Catalog((INS,))
        self.prior = replace(
            DAY, trade_date=DAY.trade_date - timedelta(days=1), opens_at=DAY.opens_at - timedelta(days=1), closes_at=DAY.closes_at - timedelta(days=1)
        )
        self.calendar = TradingCalendar('account-day', 'v1', 'verified-fixture', (self.prior, DAY))
        self.lot = replace(LOT, entry_trade_date=self.prior.trade_date)
        self.entry = self.make_entry(self.lot, self.prior.opens_at)
        self.base = AppState(
            version=2,
            environment=SIM,
            account_ref=LOT.account_ref,
            trading_day=AT.date(),
            positions=(self.lot,),
            orders=(self.entry,),
            issues=('reconciliation_required',),
            account_daily_locks=((LOT.account_ref, self.prior.trade_date),),
        )

    def make_entry(self, lot, decision, *, released=0):
        plan = OrderPlan(
            'original-plan',
            lot.account_ref,
            SIM,
            lot.instrument_id,
            lot.strategy_id,
            lot.strategy_version,
            lot.direction,
            lot.quantity + released,
            INS.unit,
            D(100),
            D(90),
            False,
            decision,
            decision + timedelta(seconds=20),
            1,
        )
        reservation = Reservation('entry-res', lot.account_ref, lot.instrument_id, 'risk', D(0), D(100), lot.quantity, OrderStatus.FILLED)
        return LocalOrder(
            lot.lot_id,
            'original-key',
            'request',
            plan,
            lot.policy,
            reservation,
            OrderStatus.FILLED,
            filled=lot.quantity + released,
            average_price=D(100),
            broker_ref='actual-entry',
            released_quantity=released,
        )

    def close(self, state, *, modern=True, invalidated=False):
        scope = SimpleNamespace(state=state, catalog=self.catalog, fees=self.fees)
        digest, count = order_digest(scope, LOT.account_ref, self.prior.closes_at)
        return DailyAccountClose(
            LOT.account_ref,
            self.prior.trade_date,
            self.prior.closes_at,
            self.prior.closes_at + timedelta(seconds=10),
            D(123),
            (),
            _financial_fingerprint(scope, LOT.account_ref),
            () if modern else ((self.entry.order_id, _order_fingerprint(scope, self.entry)),),
            self.calendar.calendar_id,
            self.calendar.version,
            fee_fingerprint(self.fees),
            invalidated=invalidated,
            order_digest=digest if modern else '',
            order_count=count if modern else 0,
        )

    def baseline(self, state):
        close = state.daily_account_closes[0]
        evidence = DailyBaselineEvidence(
            SIM,
            (LOT.account_ref,),
            self.prior.trade_date,
            AT.date(),
            self.calendar.calendar_id,
            self.calendar.version,
            self.fees.version,
            fee_fingerprint(self.fees),
            close.net_pnl,
            self.prior.closes_at,
            SOURCE_ID,
            account_previous_close=((LOT.account_ref, close.net_pnl),),
        )
        return replace(
            state,
            automatic_daily_evidence=evidence,
            account_daily_baselines=(AccountDailyBaseline(LOT.account_ref, AT.date(), close.net_pnl, SOURCE_ID),),
            daily_account_closes=(replace(close, consumed_on=AT.date()),),
            issues=tuple(code for code in state.issues if code != 'account_daily_baseline_required'),
        )

    def decision(self):
        evidence = reduction_evidence(snapshot(2), (self.lot,), INS, ())
        return CorrectionDecision(evidence, LOT.account_ref, self.base.version, AT, owner_price(evidence, D(105), PriceSource.DECLARED))

    def after(self, prepared, *, gap=False, observed=False):
        old = prepared.orders[0]
        new_entry = replace(old, released_quantity=2, reservation=replace(old.reservation, quantity=2, risk=D(50)))
        lot = replace(prepared.positions[0], quantity=2, sellable_quantity=2, realized_pnl=D(440))
        plan = OrderPlan(
            'correction-plan',
            lot.account_ref,
            SIM,
            lot.instrument_id,
            lot.strategy_id,
            lot.strategy_version,
            Side.SELL,
            2,
            INS.unit,
            D(105),
            old.plan.stop_price,
            True,
            AT,
            AT + timedelta(seconds=30),
            prepared.version,
            exit_lot_id=lot.lot_id,
        )
        reservation = Reservation('correction-res', lot.account_ref, lot.instrument_id, 'risk', D(0), D(0), 0, OrderStatus.FILLED)
        key = 'owner-correction:observed:receipt' if observed else 'owner-correction:declared:receipt'
        order = LocalOrder(
            'correction-id',
            key,
            'request',
            plan,
            lot.policy,
            reservation,
            OrderStatus.FILLED,
            filled=2,
            average_price=D(105),
            broker_ref='external' if observed else '',
            costs=D(60),
        )
        return replace(
            prepared,
            orders=(new_entry, order),
            positions=(lot,),
            costs=D(60),
            realized_pnl=D(440),
            issues=(*prepared.issues, 'account_daily_baseline_required') if gap else prepared.issues,
            account_daily_locks=(*prepared.account_daily_locks, (LOT.account_ref, AT.date())),
        )

    def check(self, before, prepared, after, decision=None, **proofs):
        require_correction_projection(
            before,
            prepared,
            after,
            decision or self.decision(),
            catalog=self.catalog,
            fees=self.fees,
            calendar=self.calendar,
            account_refs=(LOT.account_ref,),
            account_calendars=((LOT.account_ref, self.calendar),),
            **proofs,
        )

    def test_consume_verified_legacy_or_digest_close_in_memory_before_correction(self):
        for modern in (False, True):
            with self.subTest(modern=modern):
                state = replace(
                    self.base, daily_account_closes=(self.close(self.base, modern=modern),), issues=(*self.base.issues, 'account_daily_baseline_required')
                )
                prepared = self.baseline(state)
                after = self.after(prepared)
                self.check(state, prepared, after)
                self.assertIsNone(state.daily_account_closes[0].consumed_on)
                self.assertEqual(after.daily_account_closes[0].consumed_on, AT.date())
                self.assertEqual(after.version, state.version)
                self.assertNotIn('account_daily_baseline_required', after.issues)
                self.assertIn('reconciliation_required', after.issues)

    def test_prior_baseline_must_not_be_fabricated_or_applied_after_economic_delta(self):
        before = replace(self.base, daily_account_closes=(self.close(self.base),))
        prepared = self.baseline(before)
        with self.assertRaises(DomainError):
            self.check(before, before, self.after(before))
        contaminated = replace(prepared, positions=self.after(prepared).positions)
        with self.assertRaises(DomainError):
            self.check(before, contaminated, self.after(prepared))
        wrong = replace(prepared, account_daily_baselines=(replace(prepared.account_daily_baselines[0], previous_close_pnl=D(124)),))
        with self.assertRaises(DomainError):
            self.check(before, wrong, self.after(wrong))
        existing = replace(before, account_daily_baselines=(AccountDailyBaseline(LOT.account_ref, AT.date(), D(321), 'old'),))
        with self.assertRaises(DomainError):
            self.check(existing, self.baseline(existing), self.after(self.baseline(existing)))

    def test_missing_or_invalid_prior_stays_missing_and_visible(self):
        for before in (self.base, replace(self.base, daily_account_closes=(self.close(self.base, invalidated=True),))):
            with self.subTest(before=before.daily_account_closes):
                self.check(before, before, self.after(before, gap=True))
                with self.assertRaises(DomainError):
                    self.check(before, before, self.after(before))
                if before.daily_account_closes:
                    fake = self.baseline(before)
                    with self.assertRaises(DomainError):
                        self.check(before, fake, self.after(fake))
                    cleared = replace(self.after(before, gap=True), daily_account_closes=(replace(before.daily_account_closes[0], invalidated=False),))
                    with self.assertRaises(DomainError):
                        self.check(before, before, cleared)

    def test_old_valid_archive_and_protection_cannot_change_or_resume(self):
        prior = self.close(self.base)
        archive = DailyCloseArchive(
            prior.account_ref,
            prior.trade_date,
            prior.as_of,
            prior.net_pnl,
            prior.ledger_fingerprint,
            prior.order_digest,
            prior.order_count,
            prior.fee_fingerprint,
        )
        state = replace(self.base, daily_account_closes=(prior,), daily_close_archives=(archive,))
        prepared = self.baseline(state)
        valid = self.after(prepared)
        self.check(state, prepared, valid)
        entry, order = valid.orders
        mutations = (
            replace(valid, stopped=False),
            replace(valid, reconciled=True),
            replace(valid, automatic=replace(valid.automatic, auto_paused=False)),
            replace(valid, account_daily_locks=()),
            replace(valid, issues=()),
            replace(valid, daily_close_archives=(replace(archive, invalidated=True),)),
            replace(valid, daily_account_closes=(replace(valid.daily_account_closes[0], invalidated=True),)),
            replace(valid, orders=(replace(entry, plan=replace(entry.plan, stop_price=D(80))), order)),
            replace(valid, positions=(replace(valid.positions[0], entry_price=D(999)),)),
            replace(valid, version=3),
            replace(valid, last_remote_sequence=99),
        )
        for i, bad in enumerate(mutations):
            with self.subTest(i=i), self.assertRaises(DomainError):
                self.check(state, prepared, bad)

    def test_declared_order_never_fakes_broker_reference_or_adds_exposure(self):
        valid = self.after(self.base, gap=True)
        self.check(self.base, self.base, valid)
        entry, order = valid.orders
        for bad_order in (
            replace(order, broker_ref='invented'),
            replace(order, key='normal-broker-order'),
            replace(order, costs=D(61)),
            replace(order, plan=replace(order.plan, decision_at=self.prior.closes_at)),
            replace(order, plan=replace(order.plan, reduce_only=False)),
            replace(order, plan=replace(order.plan, side=Side.BUY)),
            replace(order, plan=replace(order.plan, quantity=3)),
        ):
            with self.subTest(order=bad_order), self.assertRaises(DomainError):
                self.check(self.base, self.base, replace(valid, orders=(entry, bad_order)))

    def observed(self, lot, entry, *, qty=2, at=None, submitted_at=None, cancel_at=None):
        moment = at or AT - timedelta(minutes=5)
        row = trade('external', qty, ((qty, '105'),))
        row = replace(row, deals=(replace(row.deals[0], occurred_at=moment),), submitted_at=submitted_at or AT - timedelta(minutes=6))
        rows = (row,)
        if cancel_at is not None:
            cancel = trade('canceled', lot.quantity, status=OrderStatus.CANCELED, limit='105')
            rows += (replace(cancel, submitted_at=cancel_at),)
        return self.observed_rows(lot, entry, rows)

    def observed_rows(self, lot, entry, rows):
        observation = snapshot(lot.quantity - sum(row.filled for row in rows), refs=tuple(order.broker_ref for order in rows))
        return reduction_evidence(observation, (lot,), INS, rows, entry_decisions=((lot.lot_id, entry.plan.decision_at),), sessions=self.calendar.sessions)

    def proof(self, lot, *, times, quantities):
        deals = tuple(
            FillEvent(lot.account_ref, f'entry-deal-{i}', lot.instrument_id, lot.direction, qty, INS.unit, D(100), None, stamp)
            for i, (stamp, qty) in enumerate(zip(times, quantities, strict=True))
        )
        return EntryExecutionProof(lot.lot_id, 'actual-entry', deals)

    def test_actual_entry_fills_not_intent_time_bound_available_inventory(self):
        lot = replace(self.lot, entry_trade_date=AT.date())
        entry = self.make_entry(lot, DAY.opens_at)
        state = replace(self.base, orders=(entry,), positions=(lot,))
        proof = self.proof(lot, times=(AT - timedelta(minutes=20), AT - timedelta(minutes=1)), quantities=(2, 2))
        early = self.observed(lot, entry)
        require_entry_inventory(state, early, proofs=(proof,), calendar=self.calendar, observed_at=AT)
        too_large = self.observed(lot, entry, qty=3)
        with self.assertRaises(DomainError):
            require_entry_inventory(state, too_large, proofs=(proof,), calendar=self.calendar, observed_at=AT)
        equal = self.observed(lot, entry, at=proof.deals[0].occurred_at, submitted_at=proof.deals[0].occurred_at)
        with self.assertRaises(DomainError):
            require_entry_inventory(state, equal, proofs=(proof,), calendar=self.calendar, observed_at=AT)
        missing = self.observed(lot, entry)
        with self.assertRaises(DomainError):
            require_entry_inventory(state, missing, proofs=(), calendar=self.calendar, observed_at=AT)

    def test_entry_deals_must_be_complete_owned_and_economically_consistent(self):
        lot = replace(self.lot, entry_trade_date=AT.date())
        entry = self.make_entry(lot, DAY.opens_at)
        state = replace(self.base, orders=(entry,), positions=(lot,))
        evidence = self.observed(lot, entry)
        proof = self.proof(lot, times=(AT - timedelta(minutes=30),), quantities=(4,))
        require_entry_inventory(state, evidence, proofs=(proof,), calendar=self.calendar, observed_at=AT)
        for wrong in (
            replace(proof, broker_ref='wrong'),
            replace(proof, deals=()),
            replace(proof, deals=(replace(proof.deals[0], quantity=3),)),
            replace(proof, deals=(replace(proof.deals[0], price=D(101)),)),
            replace(proof, deals=(replace(proof.deals[0], side=Side.SELL),)),
            replace(proof, deals=(replace(proof.deals[0], account_ref='other'),)),
            replace(proof, deals=(replace(proof.deals[0], execution_ref=evidence.observed[0].order.deals[0].execution_ref),)),
            replace(proof, deals=(replace(proof.deals[0], occurred_at=self.prior.closes_at),)),
        ):
            with self.subTest(wrong=wrong), self.assertRaises(DomainError):
                require_entry_inventory(state, evidence, proofs=(wrong,), calendar=self.calendar, observed_at=AT)

    def test_prior_released_inventory_and_zero_fill_cancel_are_chronologically_charged(self):
        lot = replace(self.lot, quantity=2, sellable_quantity=2, entry_trade_date=AT.date())
        entry = self.make_entry(lot, DAY.opens_at, released=2)
        state = replace(self.base, orders=(entry,), positions=(lot,))
        proof = self.proof(lot, times=(AT - timedelta(minutes=20), AT - timedelta(minutes=1)), quantities=(2, 2))
        already_released = self.observed(lot, entry, qty=1)
        with self.assertRaises(DomainError):
            require_entry_inventory(state, already_released, proofs=(proof,), calendar=self.calendar, observed_at=AT)
        after_fills = self.observed(lot, entry, qty=1, at=AT - timedelta(seconds=10), submitted_at=AT - timedelta(seconds=20))
        require_entry_inventory(state, after_fills, proofs=(proof,), calendar=self.calendar, observed_at=AT)
        too_early_cancel = self.observed(
            lot, entry, qty=1, at=AT - timedelta(seconds=10), submitted_at=AT - timedelta(seconds=20), cancel_at=AT - timedelta(minutes=2)
        )
        with self.assertRaises(DomainError):
            require_entry_inventory(state, too_early_cancel, proofs=(proof,), calendar=self.calendar, observed_at=AT)

    def test_whole_order_must_fit_at_its_genuine_submission_not_first_or_later_fill(self):
        lot = replace(self.lot, entry_trade_date=AT.date())
        entry = self.make_entry(lot, DAY.opens_at)
        state = replace(self.base, orders=(entry,), positions=(lot,))

        def time(minute):
            return AT.replace(hour=9, minute=minute)

        proof = self.proof(lot, times=(time(35), time(53)), quantities=(1, 3))
        sufficient = self.proof(lot, times=(time(35), time(53)), quantities=(2, 2))
        row = trade('two-lots', 2, ((1, '105'), (1, '105')))
        row = replace(row, submitted_at=time(43), deals=(replace(row.deals[0], occurred_at=time(45)), replace(row.deals[1], occurred_at=time(56))))
        valid = self.observed_rows(lot, entry, (row,))
        require_entry_inventory(state, valid, proofs=(sufficient,), calendar=self.calendar, observed_at=AT)
        with self.assertRaises(DomainError):
            require_entry_inventory(state, valid, proofs=(proof,), calendar=self.calendar, observed_at=AT)
        missing = self.observed_rows(lot, entry, (replace(row, submitted_at=None),))
        for checked in (sufficient, proof):
            with self.assertRaises(DomainError):
                require_entry_inventory(state, missing, proofs=(checked,), calendar=self.calendar, observed_at=AT)
        canceled = trade('partially-canceled', 4, ((1, '105'),), status=OrderStatus.CANCELED, limit='105')
        canceled = replace(canceled, submitted_at=time(43), deals=(replace(canceled.deals[0], occurred_at=time(45)),))
        for candidate in (canceled, replace(canceled, submitted_at=None)):
            evidence = self.observed_rows(lot, entry, (candidate,))
            with self.assertRaises(DomainError):
                require_entry_inventory(state, evidence, proofs=(proof,), calendar=self.calendar, observed_at=AT)
        late_cancel = replace(canceled, submitted_at=time(54), deals=(replace(canceled.deals[0], occurred_at=time(56)),))
        require_entry_inventory(state, self.observed_rows(lot, entry, (late_cancel,)), proofs=(proof,), calendar=self.calendar, observed_at=AT)

    def test_independent_orders_and_concurrent_commitments_use_cumulative_inventory(self):
        lot = replace(self.lot, entry_trade_date=AT.date())
        entry = self.make_entry(lot, DAY.opens_at)
        state = replace(self.base, orders=(entry,), positions=(lot,))

        def time(minute):
            return AT.replace(hour=9, minute=minute)

        proof = self.proof(lot, times=(time(30),), quantities=(4,))

        def broker_row(ref, qty, filled, submitted, execution, status=OrderStatus.FILLED):
            row = trade(ref, qty, ((filled, '105'),), status=status, limit='105')
            return replace(row, submitted_at=time(submitted), deals=(replace(row.deals[0], occurred_at=time(execution)),))

        independent = (broker_row('a', 2, 2, 35, 40), broker_row('b', 2, 2, 41, 50))
        overlapping_but_covered = (independent[0], replace(independent[1], submitted_at=time(35)))
        for rows in (independent, overlapping_but_covered):
            evidence = self.observed_rows(lot, entry, rows)
            require_entry_inventory(state, evidence, proofs=(proof,), calendar=self.calendar, observed_at=AT)
        # The cumulative four fills alone fit. The simultaneous requested
        # six lots do not, and no authenticated cancel time releases the remainder.
        first = broker_row('a', 3, 3, 35, 50)
        second = broker_row('b', 3, 1, 40, 45, OrderStatus.CANCELED)
        canceled_earlier = broker_row('a', 3, 1, 35, 40, OrderStatus.CANCELED)
        full_later = broker_row('b', 3, 3, 41, 50)
        for rows in ((first, second), (first, replace(second, submitted_at=time(35))), (canceled_earlier, full_later)):
            evidence = self.observed_rows(lot, entry, rows)
            with self.subTest(rows=rows), self.assertRaises(DomainError):
                require_entry_inventory(state, evidence, proofs=(proof,), calendar=self.calendar, observed_at=AT)

    def test_observed_projection_refuses_absent_entry_proof_and_accepts_complete_raw_deals(self):
        evidence = self.observed(self.lot, self.entry)
        decision = CorrectionDecision(evidence, LOT.account_ref, self.base.version, AT, None)
        after = self.after(self.base, gap=True, observed=True)
        with self.assertRaises(DomainError):
            self.check(self.base, self.base, after, decision)
        proof = self.proof(self.lot, times=(self.prior.opens_at + timedelta(minutes=10),), quantities=(4,))
        self.check(self.base, self.base, after, decision, entry_proofs=(proof,), entry_calendar=self.calendar, entry_observed_at=AT)
        with self.assertRaises(DomainError):
            self.check(self.base, self.base, after, decision, entry_proofs=(proof,), entry_calendar=self.calendar, entry_observed_at=AT - timedelta(seconds=31))
