"""M15-B part 1 integration tests: M13-A ledger correction after rollover, witness security, and off-lock races.

Uses RolloverRehearsal on the real RuntimeBundle / ManualRuntime / AutomaticRuntime / ledger_correction stack.
"""

from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
from threading import Event
import unittest
from unittest.mock import patch

import full_day_rehearsal as rehearsal
from quantlab.trading.application import daily_closes
from quantlab.trading.application.contracts import UiAction, UiCommand
from quantlab.trading.application.ledger_correction_contracts import CorrectionForm
from quantlab.trading.application.manual_book import manual_day_ready
from quantlab.trading.application.rollover_witness import RolloverKind, RolloverWitness, engine_ledger_id, judging_calendar
from quantlab.trading.domain.automatic_calendar import automatic_day_calendar
from quantlab.trading.domain.models import Environment, Market
from quantlab.trading.domain.validation import DomainError
from quantlab.trading.runtime import ledger_correction as lc_runtime
from quantlab.trading.runtime import ledger_correction_reader as lc_reader
from quantlab.trading.runtime import rollover_runtime
from test_m12_preparation import failed
from test_m15b_roll_b1 import D0, D1, D2, RolloverRehearsal
from test_m15b_roll_b3_and_rulings import _add_month_to_resources

D = Decimal
SIM = Environment.BROKER_SIMULATION


class M15bRolloverCorrectionAndGuardsTests(unittest.TestCase):
    def test_ledger_correction_m13a_after_rollover_survey_and_confirm_use_same_judgement(self):
        app = RolloverRehearsal(self, with_stock=False, include_next=True, mxf=True, start_day=D0)
        app.setup_day0()
        app.open_feb_position(rehearsal.taipei(D0, 11, 0), price=D('29000'), stop_price=D('28900'))
        app.seal_day(D0, fut_price=D('29050'))

        # Rollover to D1 (Mar joins): rollover witnesses are computed & published.
        app.advance_and_renew(rehearsal.taipei(D1, 9, 5), wait_rollover=True)
        saved_witnesses = app.engine.rollover_witnesses
        self.assertTrue(saved_witnesses)

        # Broker position was externally reduced to 0 and yesterday's trades are no longer in today's trade cache (Case B).
        app.broker.trades.clear()
        app.broker.external_positions['F'] = {}
        app.clock.value = rehearsal.taipei(D1, 9, 10)
        app.emit_all_quotes()
        app.query()
        self.assertEqual(app.bundle.manual_runtime.error, 'reconciliation_required')
        orders_mark = app.broker.requests

        ns_value = [1_000_000_000]
        fake_ns = lambda: ns_value[0]

        def survey_cmd():
            state = app.state()
            scope = state.manual.scope
            return UiCommand(
                UiAction.SURVEY_LEDGER_CORRECTION,
                state.version,
                environment=SIM,
                account_ref=app.fut_alias,
                context_id=scope.context_id,
                context_epoch=scope.context_epoch,
                connection_generation=scope.connection_generation,
                connection_revision=scope.connection_revision,
                correction=CorrectionForm('TMF:202702'),
            )

        with (
            patch.object(lc_runtime, 'monotonic_ns', fake_ns),
            patch.object(lc_reader, 'monotonic_ns', fake_ns),
        ):
            # 1. Without witnesses (or with forged witness): survey sees no valid prior close!
            with app.bundle.lock, app.engine.lock:
                app.engine.rollover_witnesses = ()
            r_no_w = app.request(rehearsal.Operation.COMMAND, survey_cmd()).receipt
            self.assertTrue(r_no_w.accepted, r_no_w)
            self.assertEqual(r_no_w.correction.baseline_reason, 'account_daily_baseline_required')
            self.assertEqual(r_no_w.correction.earliest_recovery, D2)

            # 2. With valid rollover witnesses: BOTH survey and confirm accept D0's rolled-over close!
            with app.bundle.lock, app.engine.lock:
                app.engine.rollover_witnesses = saved_witnesses
            r_survey = app.request(rehearsal.Operation.COMMAND, survey_cmd()).receipt
            self.assertTrue(r_survey.accepted, r_survey)
            view = r_survey.correction
            self.assertEqual(view.baseline_reason, '')
            self.assertIsNone(view.earliest_recovery)
            self.assertEqual((view.ledger_quantity, view.broker_quantity), (1, 0))

            # Wait 12 seconds (between 10s gap and 30s expiry), then confirm Case B declared correction.
            app.clock.value += timedelta(seconds=12)
            ns_value[0] += 12_000_000_000
            app.emit_all_quotes()
            state = app.state()
            scope = state.manual.scope
            confirm_cmd = UiCommand(
                UiAction.CONFIRM_LEDGER_CORRECTION,
                state.version,
                environment=SIM,
                account_ref=app.fut_alias,
                context_id=scope.context_id,
                context_epoch=scope.context_epoch,
                connection_generation=scope.connection_generation,
                connection_revision=scope.connection_revision,
                correction=CorrectionForm(
                    'TMF:202702',
                    view.token,
                    tuple(row.lot_id for row in view.lots),
                    D('29050'),
                    'declared',
                    True,
                ),
            )
            r_confirm = app.request(rehearsal.Operation.COMMAND, confirm_cmd).receipt
            self.assertTrue(r_confirm.accepted, (r_confirm.code, r_confirm.message))

        # Correction consumed D0's close using the reduced envelope, populated D1 baseline, zeroed ledger position, and stayed stopped.
        self.assertIsNotNone(app.engine.state.automatic_daily_evidence)
        self.assertEqual(app.engine.state.automatic_daily_evidence.trade_date, D1)
        self.assertTrue(any(row.account_ref == app.fut_alias and row.trade_date == D1 for row in app.engine.state.account_daily_baselines))
        app.assert_invariants(
            orders_since=orders_mark,
            expected_new_orders=0,
            expected_broker_pos={},
            expected_ledger_pos={},
            expected_logins=1,
            expected_paused=True,
            expected_stopped=True,
            min_comparator_calls=2,
        )

    def test_witness_security_forged_stale_wrong_ledger_wrong_account_stock_and_absent_defaults(self):
        app = RolloverRehearsal(self, with_stock=True, include_next=True, mxf=True, start_day=D0)
        app.setup_day0()
        app.seal_day(D0, stock_price=D('100'), fut_price=D('29000'))
        app.advance_and_renew(rehearsal.taipei(D1, 9, 5), wait_rollover=True)
        orders_mark = app.broker.requests

        valid_witnesses = app.engine.rollover_witnesses
        fut_w = next(w for w in valid_witnesses if w.account_ref == app.fut_alias)
        env_w = next(w for w in valid_witnesses if w.account_ref is None)
        self.assertEqual(fut_w.added_instrument_ids, ('MXF:202703', 'TMF:202703'))

        # 1. Default-absent attributes behave identically to today (refused).
        with app.bundle.lock, app.engine.lock:
            delattr(app.engine, 'rollover_witnesses')
            delattr(app.engine, 'rollover_pending')
        with self.assertRaises(DomainError) as err:
            daily_closes.daily_close_evidence(app.engine, D1)
        self.assertEqual(err.exception.code, 'daily_close_unverified')
        self.assertFalse(manual_day_ready(app.engine, app.engine.state.manual_books[0]))
        view_absent = app.prepare()
        self.assertFalse(view_absent.ready)
        self.assertEqual((app.baseline_item(view_absent).state, app.baseline_item(view_absent).code), ('FAIL', 'close_calendar_changed'))

        # 2. Forged, stale, wrong-ledger, wrong-account, and stock-account witnesses are ALL refused.
        bad_sets = {
            'forged_added_ids': (
                replace(fut_w, added_instrument_ids=('TMF:202702',)),
                replace(env_w, added_instrument_ids=('TMF:202702',)),
            ),
            'forged_version': (
                replace(fut_w, sealed_calendar_version='forged-version'),
                replace(env_w, sealed_calendar_version='forged-version'),
            ),
            'stale_partial_added_ids': (
                replace(fut_w, added_instrument_ids=('TMF:202703',)),
                replace(env_w, added_instrument_ids=('TMF:202703',)),
            ),
            'other_ledger': (
                replace(fut_w, ledger_id='other-ledger-id'),
                replace(env_w, ledger_id='other-ledger-id'),
            ),
            'other_account': (
                replace(fut_w, account_ref='other-futures-alias'),
                env_w,
            ),
            'missing_envelope_witness': (fut_w,),
        }
        for label, witness_tuple in bad_sets.items():
            with self.subTest(label=label):
                with app.bundle.lock, app.engine.lock:
                    app.engine.rollover_witnesses = witness_tuple
                    app.engine.rollover_pending = False
                with self.assertRaises(DomainError) as err:
                    daily_closes.daily_close_evidence(app.engine, D1)
                self.assertEqual(err.exception.code, 'daily_close_unverified')
                view = app.prepare()
                self.assertFalse(view.ready)
                self.assertEqual((app.baseline_item(view).state, app.baseline_item(view).code), ('FAIL', 'close_calendar_changed'))

        # Stock account stays strictly on exact path even if handed a matching-shaped witness.
        stk_cal = daily_closes._account_calendar(app.engine, app.stock_alias)
        stk_witness = RolloverWitness(
            engine_ledger_id(app.engine),
            app.stock_alias,
            stk_cal.calendar_id,
            'different-stock-version',
            D0,
            D1,
            RolloverKind.PREVIOUS_DAY,
            ('MXF:202703', 'TMF:202703'),
        )
        self.assertIsNone(
            judging_calendar(
                base_calendar=app.engine.calendar,
                catalog=app.engine.catalog,
                current_calendar=stk_cal,
                sealed_calendar_id=stk_cal.calendar_id,
                sealed_calendar_version='different-stock-version',
                sealed_day=D0,
                target_day=D1,
                ledger_id=engine_ledger_id(app.engine),
                account_ref=app.stock_alias,
                market=Market.STOCK,
                allowed_kinds=frozenset((RolloverKind.PREVIOUS_DAY,)),
                witnesses=(stk_witness,),
            )
        )
        app.assert_invariants(
            orders_since=orders_mark,
            expected_new_orders=0,
            expected_broker_pos={},
            expected_ledger_pos={},
            expected_logins=1,
            expected_paused=True,
            expected_stopped=True,
            min_comparator_calls=2,
        )

    def test_catalogue_changed_during_off_lock_computation_discards_stale_and_recomputes(self):
        app = RolloverRehearsal(self, with_stock=False, include_next=True, mxf=True, start_day=D0)
        app.setup_day0()
        app.seal_day(D0, fut_price=D('29000'))
        orders_mark = app.broker.requests

        first_entered = Event()
        release_first = Event()
        calls = []
        orig_prev = rollover_runtime.roll.rollover_additions

        def controlled_prev(*args, **kwargs):
            idx = len(calls)
            calls.append(idx)
            if idx == 0:
                first_entered.set()
                release_first.wait(10.0)
            return orig_prev(*args, **kwargs)

        with patch.object(rollover_runtime.roll, 'rollover_additions', side_effect=controlled_prev):
            try:
                # Trigger rollover check #1 for Mar joining (TMFC7/MXFC7).
                app.advance_and_renew(rehearsal.taipei(D1, 9, 5), wait_rollover=False)
                self.assertTrue(first_entered.wait(5.0), 'worker #1 did not enter rollover_additions')

                # Prove worker #1 holds NEITHER bundle.lock NOR engine.lock by acquiring both non-blocking on main thread!
                self.assertTrue(app.bundle.lock.acquire(blocking=False), 'bundle.lock was held during rollover comparison')
                try:
                    self.assertTrue(app.engine.lock.acquire(blocking=False), 'engine.lock was held during rollover comparison')
                    try:
                        self.assertTrue(getattr(app.engine, 'rollover_pending', False))
                    finally:
                        app.engine.lock.release()
                finally:
                    app.bundle.lock.release()

                # While worker #1 is still blocked, April (TMFD7/MXFD7) ALSO joins past the 5-min resource cache TTL!
                app.resource_transform = _add_month_to_resources(app, offset=2)
                app.advance_and_renew(rehearsal.taipei(D1, 9, 11), wait_rollover=False)
            finally:
                release_first.set()

            app.wait_rollover()

        # Worker #1's stale ('MXF:202703', 'TMF:202703') result was discarded; worker #2 published all 4 added contracts!
        app.clock.value += timedelta(seconds=3)
        app.emit_all_quotes()
        app.cycle()
        witnesses = app.engine.rollover_witnesses
        self.assertTrue(witnesses)
        for w in witnesses:
            self.assertEqual(w.added_instrument_ids, ('MXF:202703', 'MXF:202704', 'TMF:202703', 'TMF:202704'))

        view = app.prepare()
        self.assertTrue(view.ready, failed(view))
        self.assertEqual((app.baseline_item(view).state, app.baseline_item(view).code), ('PASS', 'close_rollover_accepted'))
        self.assertTrue(app.confirm(view).accepted)
        app.assert_invariants(
            orders_since=orders_mark,
            expected_new_orders=0,
            expected_broker_pos={},
            expected_ledger_pos={},
            expected_logins=1,
            expected_paused=False,
            expected_stopped=False,
            min_comparator_calls=3,
        )


if __name__ == '__main__':
    unittest.main()
