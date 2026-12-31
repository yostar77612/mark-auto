"""M15-B part 1 integration tests: same-day rollover (B3) and controller rulings A2, A3, A4.

Uses RolloverRehearsal on the real RuntimeBundle / ManualRuntime / AutomaticRuntime stack.
"""

from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal
from threading import Event
import unittest
from unittest.mock import patch

import full_day_rehearsal as rehearsal
from quantlab.trading.application import automatic
from quantlab.trading.application.automatic_capacity import automatic_daily_pnl
from quantlab.trading.application.context import Catalog
from quantlab.trading.application.manual_book import manual_daily_pnl, manual_day_ready
from quantlab.trading.application.rollover_witness import RolloverKind
from quantlab.trading.domain.models import Market
from quantlab.trading.domain.validation import DomainError
from quantlab.trading.runtime import rollover_runtime, sinopac_resources
from test_m12_preparation import failed
from test_m15b_roll_b1 import D0, D1, D2, RolloverRehearsal

D = Decimal


def _add_month_to_resources(app: RolloverRehearsal, offset: int = 2):
    """Return a resource_transform that appends the offset-th TMF and MXF contracts using real _future_binding."""

    def transform(account_ref, res):
        if account_ref != app.fut_alias:
            return res
        owner = app.bundle.sinopac_connection
        now = owner.clock.now()
        facade = owner.shared.facade
        contracts = tuple(facade.execution_contracts('FUT'))
        extra_bindings = []
        extra_limits = []
        for root in ('TMF', 'MXF'):
            binding, info = sinopac_resources._future_binding(facade, now, offset, root=root, contracts=contracts)
            extra_bindings.append(binding)
            extra_limits.append(
                sinopac_resources.ContractPriceLimits(binding.spec.instrument_id, D(str(info.limit_down)), D(str(info.limit_up)), now)
            )
        all_bindings = (*res.bindings, *extra_bindings)
        return replace(res, catalog=Catalog(tuple(b.spec for b in all_bindings)), bindings=all_bindings, limits=(*res.limits, *extra_limits))

    return transform


class M15bRolloverB3AndRulingsTests(unittest.TestCase):
    def _morning_running_day2(self, *, with_stock: bool = False) -> RolloverRehearsal:
        """Seal 2027-01-21 normally, prepare & resume on 2027-01-22 09:05 so automatic trading is RUNNING."""
        app = RolloverRehearsal(self, with_stock=with_stock, include_next=True, mxf=True, start_day=D1)
        app.broker.months = ('202702', '202703', '202704')
        app.setup_day0()
        app.seal_day(D1, stock_price=D('100'), fut_price=D('29000'))
        app.advance_and_renew(rehearsal.taipei(D2, 9, 5), wait_rollover=True)
        view = app.prepare()
        self.assertTrue(view.ready, failed(view))
        self.assertEqual((app.baseline_item(view).state, app.baseline_item(view).code), ('PASS', ''))
        self.assertTrue(app.confirm(view).accepted)
        self.assertFalse(app.engine.state.automatic.auto_paused)
        self.assertFalse(app.engine.state.stopped)
        return app

    def test_b3_month_joins_at_1000_holds_baseline_stops_trading_and_preserves_daily_loss(self):
        app = self._morning_running_day2(with_stock=True)
        baselines_before = app.engine.state.account_daily_baselines
        pnl_before = automatic_daily_pnl(app.engine)
        manual_pnls_before = {b.account_ref: manual_daily_pnl(app.engine, b) for b in app.engine.state.manual_books}
        orders_mark = app.broker.requests

        # At 10:00 on D2, April (TMFD7/MXFD7) joins the broker catalogue.
        app.resource_transform = _add_month_to_resources(app, offset=2)
        app.clock.value = rehearsal.taipei(D2, 10, 0)
        past = app.clock.now() - timedelta(minutes=1)
        for ref, cap in tuple(app.bundle.manual_runtime.adapter.capabilities.items()):
            app.bundle.manual_runtime.adapter.capabilities[ref] = replace(cap, checked_at=past - timedelta(minutes=5), expires_at=past)
        # Run ONLY the query worker (_renew_facts -> _materialize) BEFORE pump().
        app.query()
        app._follow_the_fake_clock()

        # Ruling A2: catalogue change on existing running engine IMMEDIATELY pauses automatic trading inside _materialize.
        self.assertIn('TMF:202704', {s.instrument_id for s in app.engine.catalog.instruments})
        self.assertIn('MXF:202704', {s.instrument_id for s in app.engine.catalog.instruments})
        self.assertTrue(app.engine.state.automatic.auto_paused)
        self.assertIn('manual_restarted', app.engine.state.automatic.reasons)
        self.assertTrue(app.engine.state.stopped)

        app.wait_rollover()
        app.clock.value += timedelta(seconds=3)
        app.emit_all_quotes()
        app.cycle()

        # SAME_DAY witness published; still stopped until owner explicitly resumes.
        witnesses = getattr(app.engine, 'rollover_witnesses', ())
        self.assertTrue(any(w.kind is RolloverKind.SAME_DAY and w.added_instrument_ids == ('MXF:202704', 'TMF:202704') for w in witnesses), witnesses)
        for book in app.engine.state.manual_books:
            self.assertTrue(manual_day_ready(app.engine, book))

        # Daily loss accounting is completely unchanged.
        self.assertEqual(app.engine.state.account_daily_baselines, baselines_before)
        self.assertEqual(automatic_daily_pnl(app.engine), pnl_before)
        self.assertEqual({b.account_ref: manual_daily_pnl(app.engine, b) for b in app.engine.state.manual_books}, manual_pnls_before)

        view = app.prepare()
        self.assertTrue(view.ready, failed(view))
        self.assertEqual((app.baseline_item(view).state, app.baseline_item(view).code), ('PASS', 'close_rollover_accepted'))
        app.assert_invariants(
            orders_since=orders_mark,
            expected_new_orders=0,
            expected_broker_pos={},
            expected_ledger_pos={},
            expected_logins=1,
            expected_paused=True,
            expected_stopped=True,
            min_comparator_calls=1,
        )
        self.assertTrue(any(kind == 'SAME_DAY' for kind, _, _ in app.lock_checks))

        # Owner explicitly confirms -> resumes.
        receipt = app.confirm(view)
        self.assertTrue(receipt.accepted, receipt)
        app.assert_invariants(
            orders_since=orders_mark,
            expected_new_orders=0,
            expected_broker_pos={},
            expected_ledger_pos={},
            expected_logins=1,
            expected_paused=False,
            expected_stopped=False,
            min_comparator_calls=1,
        )

    def test_a2_materialize_with_unchanged_catalogue_adds_no_automatic_paused_event(self):
        """Ruling A2: rebuilding ManualTradingService with an unchanged catalogue does NOT add an extra automatic_paused."""
        app = self._morning_running_day2(with_stock=False)
        manual = app.bundle.manual_runtime
        stamp = manual.stamp
        app.clock.value = rehearsal.taipei(D2, 10, 0)
        resources = manual._resources(stamp[2])
        # Rebuild with identical contracts (only effective_at advanced) -> no automatic_paused from _materialize.
        manual._materialize(stamp, resources)
        self.assertFalse(app.engine.state.automatic.auto_paused)
        self.assertEqual(app.engine.state.events[-1], 'manual_restart_requires_confirmation')

    def test_a3_refused_same_day_change_blocks_minute_only_automatic_resume(self):
        """Ruling A3 part 1: proves assert_book_proofs must validate_baseline when today's evidence mismatches.

        Without that check, automatic_daily_pnl alone would pass on stale 09:05 account_daily_baselines
        and allow a minute-only strategy to resume after a refused 10:00 catalogue change.
        """
        app = self._morning_running_day2(with_stock=True)
        orders_mark = app.broker.requests

        # At 10:00, April joins AND stock 2330 changes CFI class (refused B3 change!).
        app.resource_transform = _add_month_to_resources(app, offset=2)
        app.page_bytes = b'Date Stock Updated:2027/01/22<table><tr><td>2330 TSMC</td><td>TW0002330008</td><td>CEOGEU</td></tr></table>'
        app.bundle.sinopac_connection.classifications.clear()
        app.advance_and_renew(rehearsal.taipei(D2, 10, 0), wait_rollover=True)

        self.assertEqual(getattr(app.engine, 'rollover_witnesses', ()), ())
        for book in app.engine.state.manual_books:
            self.assertFalse(manual_day_ready(app.engine, book))

        # assert_book_proofs, prepare(), confirm() and resume_automatic() must ALL refuse!
        with self.assertRaises(DomainError) as err:
            automatic.assert_book_proofs(app.engine)
        self.assertEqual(err.exception.code, 'account_daily_baseline_required')

        view = app.prepare()
        self.assertFalse(view.ready)
        self.assertEqual((app.baseline_item(view).state, app.baseline_item(view).code), ('FAIL', 'close_calendar_changed'))
        self.assertFalse(app.confirm(view).accepted)
        with self.assertRaises(DomainError) as resume_err:
            automatic.resume_automatic(app.engine)
        self.assertEqual(resume_err.exception.code, 'account_daily_baseline_required')
        app.assert_invariants(
            orders_since=orders_mark,
            expected_new_orders=0,
            expected_broker_pos={},
            expected_ledger_pos={},
            expected_logins=1,
            expected_paused=True,
            expected_stopped=True,
            min_comparator_calls=1,
        )

    def test_a3_and_a4_b3_pending_window_clears_manual_day_wait_and_latches_nothing_irreversible(self):
        """Rulings A3 part 2 & A4: adopt() during B3 pending window latches manual_day_baseline_required while
        baseline_due is already False; once witness arrives, _missing_close clears it and nothing permanent latched.
        """
        app = self._morning_running_day2(with_stock=False)
        orders_mark = app.broker.requests
        entered, release = Event(), Event()
        orig_same = rollover_runtime.same_day_additions

        def gated_same(*args, **kwargs):
            entered.set()
            release.wait(10.0)
            return orig_same(*args, **kwargs)

        app.resource_transform = _add_month_to_resources(app, offset=2)
        with patch.object(rollover_runtime, 'same_day_additions', side_effect=gated_same):
            try:
                app.advance_and_renew(rehearsal.taipei(D2, 10, 0), wait_rollover=False)
                self.assertTrue(entered.wait(5.0), 'same_day_additions worker did not start')
                # Pending window: rollover_pending is True, adopt() already ran and latched manual_day_baseline_required.
                self.assertTrue(getattr(app.engine, 'rollover_pending', False))
                self.assertIn('manual_day_baseline_required', app.engine.state.manual_books[0].reasons)

                # Run an extra coordinator/query round and prepare() while pending.
                app.cycle()
                pending_view = app.prepare()
                self.assertFalse(pending_view.ready)
                self.assertEqual((app.baseline_item(pending_view).state, app.baseline_item(pending_view).code), ('UNKNOWN', 'close_rollover_checking'))
                self.assertFalse(app.confirm(pending_view).accepted)
                self.assertEqual(app.engine.state.preflight_blocks, ())
                self.assertFalse(any(c.invalidated for c in app.engine.state.daily_account_closes))
            finally:
                release.set()

        app.wait_rollover()
        self.assertFalse(getattr(app.engine, 'rollover_pending', False))

        # After accepted witness arrives, prepare() -> _missing_close clears manual_day_baseline_required!
        view = app.prepare()
        self.assertTrue(view.ready, failed(view))
        self.assertEqual((app.baseline_item(view).state, app.baseline_item(view).code), ('PASS', 'close_rollover_accepted'))
        self.assertNotIn('manual_day_baseline_required', app.engine.state.manual_books[0].reasons)
        self.assertEqual(app.engine.state.preflight_blocks, ())
        self.assertFalse(any(c.invalidated for c in app.engine.state.daily_account_closes))
        self.assertTrue(app.confirm(view).accepted)
        app.assert_invariants(
            orders_since=orders_mark,
            expected_new_orders=0,
            expected_broker_pos={},
            expected_ledger_pos={},
            expected_logins=1,
            expected_paused=False,
            expected_stopped=False,
            min_comparator_calls=1,
        )

    def test_a4_b1_rebuild_to_publish_window_latches_nothing_irreversible(self):
        """Ruling A4 on B1: immediately after _materialize rollover_pending is already True, and rounds run before
        the witness publishes latch no preflight block, invalidated close, or un-clearable issue/book reason.
        """
        app = RolloverRehearsal(self, with_stock=False, include_next=True, mxf=True, start_day=D0)
        app.setup_day0()
        app.seal_day(D0, fut_price=D('29000'))
        orders_mark = app.broker.requests

        entered, release = Event(), Event()
        orig_prev = rollover_runtime.roll.rollover_additions

        def gated_prev(*args, **kwargs):
            entered.set()
            release.wait(10.0)
            return orig_prev(*args, **kwargs)

        with patch.object(rollover_runtime.roll, 'rollover_additions', side_effect=gated_prev):
            try:
                app.advance_and_renew(rehearsal.taipei(D1, 9, 5), wait_rollover=False)
                self.assertTrue(entered.wait(5.0), 'rollover_additions worker did not start')
                self.assertTrue(getattr(app.engine, 'rollover_pending', False))

                # Run full query + coordinator + prepare rounds during the pending window.
                app.cycle()
                pending_view = app.prepare()
                self.assertFalse(pending_view.ready)
                self.assertEqual((app.baseline_item(pending_view).state, app.baseline_item(pending_view).code), ('UNKNOWN', 'close_rollover_checking'))
                self.assertFalse(app.confirm(pending_view).accepted)
                self.assertEqual(app.engine.state.preflight_blocks, ())
                self.assertFalse(any(c.invalidated for c in app.engine.state.daily_account_closes))
            finally:
                release.set()

        app.wait_rollover()
        app.clock.value += timedelta(seconds=3)
        app.emit_all_quotes()
        app.cycle()

        view = app.prepare()
        self.assertTrue(view.ready, failed(view))
        self.assertEqual((app.baseline_item(view).state, app.baseline_item(view).code), ('PASS', 'close_rollover_accepted'))
        self.assertNotIn('account_daily_baseline_required', app.engine.state.issues)
        self.assertNotIn('manual_day_baseline_required', app.engine.state.manual_books[0].reasons)
        self.assertEqual(app.engine.state.preflight_blocks, ())
        self.assertFalse(any(c.invalidated for c in app.engine.state.daily_account_closes))
        self.assertTrue(app.confirm(view).accepted)
        app.assert_invariants(
            orders_since=orders_mark,
            expected_new_orders=0,
            expected_broker_pos={},
            expected_ledger_pos={},
            expected_logins=1,
            expected_paused=False,
            expected_stopped=False,
            min_comparator_calls=2,
        )


if __name__ == '__main__':
    unittest.main()
