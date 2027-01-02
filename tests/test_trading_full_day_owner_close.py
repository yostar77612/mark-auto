"""Owner exits through the full rehearsal with the in-memory broker."""

from dataclasses import replace
from datetime import timedelta
from unittest.mock import patch
from uuid import uuid4

import unittest

import full_day_rehearsal as rehearsal
import test_m2_automatic_engine as automatic_fixture
import test_trading_full_day_notice_matrix as matrix
import test_trading_full_day_notices as notices
from quantlab.trading.application.contracts import UiAction
from quantlab.trading.application.manual_contracts import ManualMutationForm, ManualOrderForm
from quantlab.trading.domain.models import Environment, Side
from quantlab.trading.domain.validation import DomainError
from quantlab.trading.runtime.protocol import Operation


def assert_close_attribution(case, engine, before, old_lot, price, order_id):
    """Compare the plan, immutable strategy identity, execution fee and cash PnL with the actual fill."""
    ident = old_lot.strategy_id, old_lot.strategy_version
    saved = next(row for row in engine.state.positions if row.lot_id == old_lot.lot_id)
    exit_order = next(row for row in engine.state.orders if row.order_id == order_id)
    spec = engine.catalog.resolve(old_lot.instrument_id)
    plan = exit_order.plan
    expected_fee = engine.fees.transaction(spec, plan.side, price, old_lot.quantity, mxf_fee_per_contract=engine.mxf_fee_per_contract)
    gross = (price - old_lot.entry_price) * old_lot.quantity * spec.multiplier * (1 if old_lot.direction is Side.BUY else -1)
    case.assertGreater(expected_fee, 0)
    case.assertEqual((plan.exit_lot_id, plan.strategy_id, plan.strategy_version, exit_order.policy), (old_lot.lot_id, *ident, old_lot.policy))
    case.assertEqual((saved.strategy_id, saved.strategy_version, saved.quantity), (*ident, 0))
    case.assertEqual((exit_order.filled, exit_order.costs, saved.realized_pnl - old_lot.realized_pnl), (old_lot.quantity, expected_fee, gross - expected_fee))
    case.assertEqual((engine.state.costs - before.costs, engine.state.realized_pnl - before.realized_pnl), (expected_fee, gross - expected_fee))
    # The ordinary strategy valuation code, not the model's prediction or the owner's manual book.
    from quantlab.trading.application.performance import advance_tracks

    track = next(row for row in advance_tracks(engine) if (row.strategy_id, row.version) == ident)
    case.assertIn(old_lot.lot_id, track.lot_ids)
    entry = next(row for row in before.orders if row.order_id == old_lot.lot_id)
    if sum(row.lot_id in track.lot_ids for row in engine.state.positions) == 1:
        case.assertEqual(track.equity, saved.realized_pnl - entry.costs)


class DailyResourceRehearsal(rehearsal.Rehearsal):
    """An offline venue that publishes distinct daily limits and an account capability valid for that day."""

    def query(self):
        owner = self.bundle.sinopac_connection
        if not hasattr(self, 'daily_facts'):
            original = owner.resource_factory
            self.daily_facts = {}
            limits = {rehearsal.YESTERDAY: (18000, 22000), notices.DAY: (18010, 22010)}

            def resources(session, ref):
                standard = original(session, ref)
                now = self.clock.now()
                low, high = limits[now.date()]
                row = rehearsal.ContractPriceLimits(self.spec.instrument_id, rehearsal.D(low), rehearsal.D(high), now)
                self.daily_facts[now.date()] = row
                deadline = rehearsal.taipei(now.date() + timedelta(days=1), 0)
                return replace(
                    standard,
                    limits=(row,),
                    capabilities=tuple(replace(cap, checked_at=now, expires_at=deadline) for cap in standard.capabilities),
                )

            owner.resource_factory = resources
        super().query()


class OwnerCloseTests(notices.Day):
    def begin(self, last=50):
        self.app, self.path = rehearsal.installed(self, notices=True), rehearsal.day_path()
        self.app.restart(rehearsal.taipei(notices.DAY, 8, 20))
        start = self.app.open_after_restart(notices.DAY, self.path)
        self.app.run(notices.DAY, self.path, start, last)

    held = matrix.SilentTests.held
    lot = matrix.SilentTests.lot

    def preview(self):
        app, lot = self.app, self.lot()
        app.query()
        quote = app.engine.quotes[lot.instrument_id]
        side = Side.SELL if lot.direction is Side.BUY else Side.BUY
        price = quote.bid if side is Side.SELL else quote.ask
        form = ManualOrderForm(app.state().manual.scope, uuid4().hex, lot.instrument_id, side, lot.quantity, price, price, exit_lot_id=lot.lot_id)
        receipt = app.accepted(UiAction.PREVIEW_MANUAL, manual_order=form)
        return replace(form, confirmed=True, preview_id=receipt.reference)

    def exposure(self, net, active, total, *, broker_net=None):
        app = self.app
        signed = sum(row.quantity * (1 if row.direction is Side.BUY else -1) for row in app.engine.state.positions)
        working = sum(t.status.status in ('Submitted', 'PartFilled') for t in app.broker.trades)
        self.assertEqual((app.broker.net(), signed, working, len(app.broker.trades)), (net if broker_net is None else broker_net, net, active, total))

    def test_running(self):
        self.held('running')
        app = self.app
        count = len(app.broker.trades)
        form = self.preview()
        app.accepted(UiAction.SUBMIT_MANUAL, manual_order=form)
        self.assertTrue(app.automatic().auto_paused)
        app.broker.fill_working()
        app.query()
        app.trade()
        self.exposure(0, 0, count + 1)

    def test_chase(self):
        self.held('running')
        app = self.app
        app.broker.hold = True
        matrix.SentExitTests.falling(self, matrix.START, matrix.START + 3)
        app.query()
        count = len(app.broker.trades)
        state = app.state()
        lot = self.lot()
        order = dict(state.manual.strategy_exits)[lot.lot_id]
        quote = app.engine.quotes[lot.instrument_id]
        form = ManualMutationForm(state.manual.scope, uuid4().hex, order, price=quote.bid, confirmed=True)
        app.accepted(UiAction.AMEND_MANUAL, manual_mutation=form)
        app.query()
        self.assertTrue(app.automatic().auto_paused)
        self.exposure(4, 1, count)

    def test_double(self):
        self.held('stopped by the owner')
        app = self.app
        app.broker.hold = True
        count = len(app.broker.trades)
        form = self.preview()
        app.accepted(UiAction.SUBMIT_MANUAL, manual_order=form)
        app.do(UiAction.SUBMIT_MANUAL, manual_order=form)
        app.query()
        again = replace(form, request_id=uuid4().hex, preview_id='', confirmed=False)
        self.assertFalse(app.do(UiAction.PREVIEW_MANUAL, manual_order=again).accepted)
        matrix.SentExitTests.falling(self, matrix.START, matrix.START + 3)
        self.exposure(4, 1, count + 1)

    def test_timeout_with_and_without_delivery(self):
        for delivered in (True, False):
            with self.subTest(delivered=delivered):
                self.held('running')
                app = self.app
                count, calls = len(app.broker.trades), app.broker.requests
                form = self.preview()
                app.broker.hold = True
                if delivered:
                    app.broker.place_mode = 'TIMEOUT'
                else:
                    app.broker.lose_request = TimeoutError('offline test')
                receipt = app.do(UiAction.SUBMIT_MANUAL, manual_order=form)
                self.assertEqual(receipt.code, 'outcome_unknown')
                app.do(UiAction.SUBMIT_MANUAL, manual_order=form)
                app.broker.place_mode = 'Submitted'
                app.restart(app.engine.clock.now())
                app.query()
                state = app.state()
                self.assertTrue(app.automatic().auto_paused)
                if delivered:
                    self.assertIsNone(state.manual.pending)
                    self.assertTrue(app.engine.state.orders[-1].broker_ref)
                else:
                    self.assertEqual(state.manual.pending.order_id, receipt.reference)
                    mutation = ManualMutationForm(state.manual.scope, uuid4().hex, receipt.reference, confirmed=True)
                    app.accepted(UiAction.DECLARE_MANUAL_NOT_SENT, manual_mutation=mutation)
                    app.query()
                    self.assertIsNone(app.state().manual.pending)
                self.assertEqual(app.broker.requests, calls + 1)
                self.exposure(4, int(delivered), count + int(delivered))
                app.close()

    def test_stop_first(self):
        self.held('running')
        app = self.app
        count = len(app.broker.trades)
        form = self.preview()
        app.broker.hold = True
        matrix.SentExitTests.falling(self, matrix.START, matrix.START + 1)
        app.query()
        self.assertFalse(app.do(UiAction.SUBMIT_MANUAL, manual_order=form).accepted)
        self.exposure(4, 1, count + 1)

    def test_partial_fill_then_stop(self):
        self.held('running')
        app = self.app
        count = len(app.broker.trades)
        app.accepted(UiAction.SUBMIT_MANUAL, manual_order=self.preview())
        app.broker.fill_quantity = 2
        app.broker.fill_working()
        app.broker.hold = True
        app.query()
        matrix.SentExitTests.falling(self, matrix.START, matrix.START + 2)
        self.exposure(2, 1, count + 1)

    def test_unconfirmed_wrong_side_wrong_size_and_stale(self):
        self.held('running')
        app = self.app
        count = len(app.broker.trades)
        form = self.preview()
        for fields in (dict(side=Side.BUY), dict(quantity=1)):
            candidate = replace(form, **fields, confirmed=False, request_id=uuid4().hex, preview_id='')
            self.assertFalse(app.do(UiAction.PREVIEW_MANUAL, manual_order=candidate).accepted)
            self.exposure(4, 0, count)
        self.assertFalse(app.do(UiAction.SUBMIT_MANUAL, manual_order=replace(form, confirmed=False)).accepted)
        self.exposure(4, 0, count)
        form = self.preview()
        app.accepted(UiAction.STOP_NEW)
        self.assertFalse(app.do(UiAction.SUBMIT_MANUAL, manual_order=form).accepted)
        self.exposure(4, 0, count)

    def test_short(self):
        self.begin(155)
        app = self.app
        self.assertIs(self.lot().direction, Side.SELL)
        count = len(app.broker.trades)
        form = self.preview()
        app.accepted(UiAction.SUBMIT_MANUAL, manual_order=form)
        app.broker.fill_working()
        app.query()
        self.exposure(0, 0, count + 1)

    def test_long_stopped_and_paused_states(self):
        for state in ('paused by a fault', 'stopped by the owner'):
            with self.subTest(state=state):
                self.held(state)
                self.close_filled(Side.BUY)
                self.app.close()

    def test_short_stopped_and_paused_states(self):
        for stopped in (False, True):
            with self.subTest(stopped=stopped):
                self.begin(155)
                app = self.app
                if stopped:
                    app.accepted(UiAction.STOP_NEW)
                else:
                    app.feed.fault = KeyError('offline rehearsal')
                    with self.assertLogs(notices.LOGGER, 'ERROR'):
                        app.trade()
                    app.feed.fault = None
                self.assertTrue(app.automatic().auto_paused)
                self.close_filled(Side.SELL)
                app.close()

    def close_filled(self, direction):
        app, lot = self.app, self.lot()
        self.assertIs(lot.direction, direction)
        n = len(app.broker.trades)
        form = self.preview()
        before = app.engine.state
        answer = app.accepted(UiAction.SUBMIT_MANUAL, manual_order=form)
        self.assertTrue(app.automatic().auto_paused)
        self.assertEqual(app.broker.trades[-1].order.quantity, lot.quantity)
        app.broker.fill_working()
        app.query()
        assert_close_attribution(self, app.engine, before, lot, form.limit_price, answer.reference)
        self.exposure(0, 0, n + 1)

    def test_es_model_owner_close_fee_and_realized_by_original_version(self):
        from quantlab.trading.application.daily_closes import daily_close_evidence
        from quantlab.trading.application.research_model_execution import evaluate_models, model_key, observe_models
        from quantlab.trading.domain.research_strategies import ModelResult, NextAction

        for model in ('ES10', 'ES18'):
            with self.subTest(model=model):
                # A real full-day runtime and genuine simulated SDK fills; only model input is scripted.
                app = self.app = DailyResourceRehearsal(self, root=rehearsal.temporary_root(self), now=rehearsal.taipei(rehearsal.YESTERDAY, 10))
                app.start()
                app.tick(20000)
                app.query()
                app.enable_book()
                app.diagnostic()
                engine, day = app.engine, rehearsal.YESTERDAY
                _, bars = rehearsal.model_fixtures._synthetic_entry_bars(day, total_days=135)
                engine.research_model_source = rehearsal.ResearchStrategyBoard(rehearsal.model_fixtures._FakeKlineStore(bars), frozenset, app.clock.now)
                capital = rehearsal.D('2000000')
                form = rehearsal.StrategyForm(
                    model,
                    rehearsal.Market.INDEX_FUTURE,
                    rehearsal.HoldingKind.CUSTOM,
                    0,
                    5,
                    Side.BUY,
                    app.spec.instrument_id,
                    app.alias,
                    rehearsal.SIM,
                    capital,
                    rehearsal.D('.03'),
                    'RESEARCH_MODEL',
                    expiry_action='EXIT',
                )
                parameters = rehearsal.StrategyParameters('1d', rehearsal.D('.02'), capital, contracts=2, instrument_rule='TMF_NEAR', research_model=model)
                ref = engine.create_strategy(form, parameters)
                with engine.lock:
                    engine.validate_strategy(ref)
                    rehearsal.run_research(engine, ref, ())
                    engine.deploy(ref)
                app.morning()
                app.resume()
                engine.research_model_source = rehearsal.model_fixtures._ScriptedModelSource(
                    ModelResult(model, day, (), None, NextAction('ENTER', 1, 'leg1', rehearsal.D('350'), rehearsal.D('3600')), capital)
                )
                app.close_of_day(day)
                # Let a real post-close observation and the ordinary coordinator seal the previous DAY.
                # A simulated close cannot borrow the next morning's position, valuation or quote.
                app.clock.value = rehearsal.taipei(day, 13, 45, 12)
                app.query()
                for _ in range(8):
                    app.trade()
                    if any(close.account_ref == app.alias and close.trade_date == day for close in engine.state.daily_account_closes):
                        break
                evidence = daily_close_evidence(engine, notices.DAY)
                self.assertEqual((evidence.previous_trade_date, evidence.account_refs, evidence.as_of), (day, (app.alias,), rehearsal.taipei(day, 13, 45)))
                app.clock.value = rehearsal.taipei(day, 14, 1)
                self.assertTrue(engine.daily_signal_cached_only)  # preserve real runtime's cache boundary
                prepared = evaluate_models(engine.research_model_source, (model_key(engine.strategy(ref)),), day, app.clock.now())
                self.assertIsNotNone(prepared)
                observe_models(engine, prepared)
                self.assertEqual(engine.state.automatic.daily.intents[-1].phase, 'READY')
                self.path = rehearsal.day_path()
                app.open_running(notices.DAY, self.path)
                app.run(notices.DAY, self.path, 1, 4)
                self.assertEqual(set(app.daily_facts), {day, notices.DAY})
                today_limit = app.bundle.manual_runtime.service.limits[app.spec.instrument_id]
                self.assertEqual((today_limit.lower, today_limit.upper, today_limit.observed_at.date()), (18010, 22010, notices.DAY))
                lot = self.lot()
                self.assertEqual((lot.strategy_id, lot.strategy_version), (engine.strategy(ref).strategy_id, engine.strategy(ref).version))
                self.assertGreater(app.broker.net(), 0)
                # The daily strategy may enter from 08:45, but the manual SIM window opens only at 09:00.
                app.query()
                early = app.engine.quotes[lot.instrument_id].bid
                before_open = ManualOrderForm(
                    app.state().manual.scope, uuid4().hex, lot.instrument_id, Side.SELL, lot.quantity, early, early, exit_lot_id=lot.lot_id
                )
                count = len(app.broker.trades)
                refused = app.do(UiAction.PREVIEW_MANUAL, manual_order=before_open)
                self.assertEqual((refused.accepted, refused.code), (False, 'session_closed'))
                self.exposure(lot.quantity, 0, count)
                app.run(notices.DAY, self.path, 4, 17)
                self.close_filled(Side.BUY)
                app.close()

    def test_chase_refused_and_unknown(self):
        self.held('running')
        app = self.app
        app.broker.hold = True
        matrix.SentExitTests.falling(self, matrix.START, matrix.START + 3)
        app.query()
        count, sent = len(app.broker.trades), app.broker.requests
        state, lot = app.state(), self.lot()
        assigned = dict(state.manual.strategy_exits)[lot.lot_id]
        quote = app.engine.quotes[lot.instrument_id]
        form = ManualMutationForm(state.manual.scope, uuid4().hex, assigned, price=quote.bid, confirmed=True)
        before = len([row for row in app.broker._seen if row[0] == 'update_order'])
        refused = app.do(UiAction.AMEND_MANUAL, manual_mutation=replace(form, price=quote.ask, request_id=uuid4().hex))
        self.assertEqual((refused.accepted, refused.code), (False, 'state_conflict'))
        self.assertEqual(len([row for row in app.broker._seen if row[0] == 'update_order']), before)
        self.exposure(4, 1, count)
        # Fail only the offline broker reply. Keep the real guard, gateway, ledger and order handler.
        with patch.object(app.broker, 'update_order', side_effect=TimeoutError('offline rehearsal')) as change:
            unknown = app.do(UiAction.AMEND_MANUAL, manual_mutation=form)
            change.assert_called_once()
            self.assertNotIn('qty', change.call_args.kwargs)
            self.assertEqual((unknown.accepted, unknown.code), (False, 'outcome_unknown'))
            again = app.do(UiAction.AMEND_MANUAL, manual_mutation=form)
            self.assertFalse(again.accepted)
            change.assert_called_once()
        self.assertEqual(app.broker.requests, sent)
        self.exposure(4, 1, count)

    def test_amend_vs_forced_cancel_and_replace(self):
        self.held('running')
        app = self.app
        count = len(app.broker.trades)
        app.broker.hold = True
        app.accepted(UiAction.SUBMIT_MANUAL, manual_order=self.preview())
        app.query()
        self.exposure(4, 1, count + 1)
        app.silence(notices.DAY, matrix.START, 285)
        app.broker.quotes_down = False
        app.run(notices.DAY, self.path, 288, 290)
        app.query()
        state, lot = app.state(), self.lot()
        old = dict(state.manual.strategy_exits)[lot.lot_id]
        form = ManualMutationForm(state.manual.scope, uuid4().hex, old, price=app.engine.quotes[lot.instrument_id].bid, confirmed=True)
        app.accepted(UiAction.AMEND_MANUAL, manual_mutation=form)
        self.exposure(4, 1, count + 1)
        for minute, active, created in ((290, 0, 1), (291, 1, 2), (292, 0, 2), (293, 1, 3)):
            app.minute(notices.DAY, minute, self.path[minute])
            app.query()
            self.exposure(4, active, count + created)
        stale = app.do(UiAction.AMEND_MANUAL, manual_mutation=replace(form, request_id=uuid4().hex))
        self.assertFalse(stale.accepted)
        self.assertNotEqual(dict(app.state().manual.strategy_exits)[lot.lot_id], old)
        self.exposure(4, 1, count + 3)

    def test_untagged_broker_receipt_restart_adoption(self):
        for filled in (0, 2, 4):
            with self.subTest(filled=filled):
                self.held('running')
                app = self.app
                count, hits = len(app.broker.trades), app.broker.requests
                form = self.preview()
                app.broker.place_mode, app.broker.hold = 'TIMEOUT', True
                result = app.do(UiAction.SUBMIT_MANUAL, manual_order=form)
                self.assertEqual(result.code, 'outcome_unknown')
                app.broker.place_mode = 'Submitted'
                trade = app.broker.trades[-1]
                trade.order.custom_field = ''  # no local identity on the broker echo: explicit adoption required
                if filled:
                    app.broker.fill(trade, filled, form.limit_price)
                app.restart(app.engine.clock.now())
                app.query()
                manual = app.state().manual
                self.assertEqual(manual.pending.order_id, result.reference)
                self.assertTrue(manual.pending.candidates)
                mutation = ManualMutationForm(manual.scope, uuid4().hex, result.reference, confirmed=True)
                app.accepted(UiAction.ADOPT_MANUAL_ORDER, manual_mutation=mutation)
                app.query()
                app.trade()
                app.query()
                self.assertIsNone(app.state().manual.pending)
                self.assertEqual(app.broker.requests, hits + 1)
                self.exposure(4 - filled, int(filled < 4), count + 1)
                app.close()

    def test_owner_close_latches_next_ds18_entry(self):
        # Counterfactual: same clock, strategy, feed and prices, without the owner's close or latch.
        self.held('running')
        ordinary_app = self.app
        ordinary_app.run(notices.DAY, self.path, matrix.START, 156)
        arrived = [row for row in ordinary_app.orders() if row[0] == 151 and row[1] == 'Sell']
        self.assertEqual(len(arrived), 1, ordinary_app.orders())
        self.assertIs(self.lot().direction, Side.SELL)
        self.assertEqual(self.lot().quantity, arrived[0][2])
        self.exposure(-arrived[0][2], 0, len(ordinary_app.broker.trades))
        ordinary_app.close()
        self.held('running')
        app = self.app
        count = len(app.broker.trades)
        self.close_filled(Side.BUY)
        app.run(notices.DAY, self.path, matrix.START, 156)
        ordinary = rehearsal.model_day(notices.DAY, self.path)
        self.assertTrue(any(t.side == -1 and t.entry_minute < 156 for t in ordinary), ordinary)
        self.assertIn('owner_closed_position', app.automatic().reasons)
        self.assertTrue(app.automatic().auto_paused)
        self.exposure(0, 0, count + 1)

    def test_submit_after_quote_changes_without_ledger_write(self):
        self.held('running')
        app = self.app
        form = self.preview()
        count = len(app.broker.trades)
        version = app.engine.state.version
        app.broker.price += 3
        quote = app.engine.quotes[form.instrument_id]
        app.engine.quote(replace(quote, bid=quote.bid + 3, ask=quote.ask + 3, last=quote.last + 3))
        self.assertEqual(app.engine.state.version, version)
        result = app.do(UiAction.SUBMIT_MANUAL, manual_order=form)
        self.assertEqual((result.accepted, result.code), (False, 'state_conflict'))
        self.exposure(4, 0, count)

    def test_control_fault_diagnostic_is_narrow_and_never_reaches_the_broker(self):
        self.held('running')
        app, lot = self.app, self.lot()
        form = self.preview()
        count = len(app.broker.trades)
        valid = app.command(UiAction.SUBMIT_MANUAL, manual_order=form)
        app.bundle.control_failed = True
        try:
            unchanged = (
                replace(valid, environment=Environment.LIVE),
                replace(valid, environment=Environment.LOCAL),
                replace(valid, account_ref='wrong-fixture-account'),
                replace(valid, manual_order=replace(form, exit_lot_id='foreign-lot')),
                replace(valid, action=UiAction.SUBMIT_MANUAL, manual_order=replace(form, exit_lot_id='')),
            )
            for invalid in unchanged:
                receipt = app.bundle.execute(invalid)
                self.assertEqual((receipt.accepted, receipt.code, receipt.message), (False, 'state_conflict', ''))
                self.exposure(lot.quantity, 0, count)
            specific = app.bundle.execute(valid)
            self.assertEqual((specific.accepted, specific.code), (False, 'journal_failed'))
            self.assertTrue(specific.message)
            self.exposure(lot.quantity, 0, count)
            app.bundle.closing = True
            stopped = app.bundle.execute(valid)
            self.assertEqual((stopped.accepted, stopped.code, stopped.message), (False, 'state_conflict', ''))
            self.exposure(lot.quantity, 0, count)
        finally:
            app.bundle.closing = app.bundle.control_failed = False

    def test_preexisting_manual_lot_keeps_exact_control_failure_receipt(self):
        self.begin(22)
        app = self.app
        app.query()
        quote = app.engine.quotes[app.spec.instrument_id]
        entry = ManualOrderForm(app.state().manual.scope, uuid4().hex, app.spec.instrument_id, Side.BUY, 1, quote.ask, quote.ask - 20)
        ack = app.accepted(UiAction.PREVIEW_MANUAL, manual_order=entry)
        app.accepted(UiAction.SUBMIT_MANUAL, manual_order=replace(entry, confirmed=True, preview_id=ack.reference))
        app.broker.fill_working()
        app.query()
        lot = self.lot()
        count = len(app.broker.trades)
        self.assertTrue(lot.strategy_id.startswith('manual-sim-'))
        form = self.preview()
        valid = app.command(UiAction.SUBMIT_MANUAL, manual_order=form)
        app.bundle.control_failed = True
        try:
            receipt = app.bundle.execute(valid)
            self.assertEqual((receipt.accepted, receipt.code, receipt.message), (False, 'state_conflict', ''))
            self.exposure(lot.quantity, 0, count)
        finally:
            app.bundle.control_failed = False

    def test_real_trade_append_and_control_checkpoint_fail_independently(self):
        for broken in ('control_checkpoint', 'trade_append'):
            with self.subTest(broken=broken):
                self.held('running')
                app, count = self.app, len(self.app.broker.trades)
                form = self.preview()
                command = app.command(UiAction.SUBMIT_MANUAL, manual_order=form)
                calls = app.broker.requests
                try:
                    if broken == 'control_checkpoint':
                        # A write to the public VERSION journal fails. The trading journal still accepts its stop event.
                        self.assertIsNotNone(app.bundle.version_journal)
                        with patch.object(app.bundle.version_journal, 'append', side_effect=OSError('fake control storage')):
                            with self.assertRaises(DomainError) as failed:
                                app.bundle._checkpoint(app.bundle.high_water + 1)
                        self.assertEqual(failed.exception.code, 'journal_failed')
                        self.assertTrue(app.bundle.control_failed)
                        self.assertFalse(app.engine.storage_failed)
                        self.assertEqual(app.engine.state.events[-1], 'runtime_control_unconfirmed')
                        answer = app.bundle.execute(command)
                    else:
                        # The real writer reaches its first append (pause-before-send) and cannot persist it.
                        with automatic_fixture.failing_append(app.engine, 'automatic_paused') as append:
                            answer = app.bundle.execute(command)
                        self.assertTrue(append.called)
                        self.assertTrue(app.engine.storage_failed)
                        self.assertFalse(app.bundle.control_failed)
                        self.assertFalse(app.engine.state.reconciled)
                    self.assertEqual((answer.accepted, answer.code), (False, 'journal_failed'))
                    self.assertEqual(app.broker.requests, calls)
                    self.exposure(4, 0, count)
                finally:
                    # Only tear down this throwaway fixture. The production application must never clear either latch.
                    app.close()

    def test_safety_failures_before_broker(self):
        for fault in ('mismatch', 'runtime', 'storage', 'engine_closed', 'stale', 'session_closed', 'live'):
            with self.subTest(fault=fault):
                self.held('running')
                app = self.app
                form = self.preview()
                command = app.command(UiAction.SUBMIT_MANUAL, manual_order=form)
                count, calls = len(app.broker.trades), app.broker.requests
                before = app.clock.value
                want_broker_net = 4
                try:
                    if fault == 'mismatch':
                        app.broker.elsewhere = 1
                        reads = sum(x[0] == 'list_positions' for x in app.broker._seen)
                        for _ in range(30):
                            app.clock.value += timedelta(seconds=1)
                            app.query()
                            if sum(x[0] == 'list_positions' for x in app.broker._seen) > reads:
                                break
                        self.assertGreater(sum(x[0] == 'list_positions' for x in app.broker._seen), reads)
                        self.assertEqual(app.bundle.manual_runtime.error, 'reconciliation_required')
                        self.assertFalse(app.engine.state.reconciled)
                        want_broker_net = 5
                        command = app.command(UiAction.PREVIEW_MANUAL, manual_order=replace(form, confirmed=False, preview_id=''))
                    elif fault == 'runtime':
                        app.bundle.control_failed = True
                    elif fault == 'storage':
                        app.engine.storage_failed = True
                    elif fault == 'engine_closed':
                        app.engine._persist('test_engine_closed', replace(app.engine.state, engine_closed=True))
                    elif fault == 'stale':
                        quote = app.engine.quotes[form.instrument_id]
                        app.engine.quotes[form.instrument_id] = replace(quote, source_at=app.clock.now() - timedelta(seconds=31))
                    elif fault == 'session_closed':
                        app.clock.value = rehearsal.taipei(notices.DAY, 14, 30)
                        app.query()
                        command = app.command(UiAction.PREVIEW_MANUAL, manual_order=replace(form, confirmed=False, preview_id=''))
                    else:
                        live_scope = replace(form.scope, environment=Environment.LIVE)
                        command = replace(command, environment=Environment.LIVE, manual_order=replace(form, scope=live_scope))
                        direct = app.bundle.manual_runtime.service.execute(replace(command, expected_version=app.engine.state.version))
                        self.assertEqual((direct.accepted, direct.code), (False, 'production_orders_disabled'))
                    # A failing post-command snapshot must not hide the actual IPC receipt.
                    executed = []
                    envelope = rehearsal.Request(
                        uuid4().hex, rehearsal.SIM, app.alias, rehearsal.datetime.now(rehearsal.UTC) + timedelta(seconds=20), Operation.COMMAND, command
                    )
                    try:
                        response = rehearsal.server._dispatch(app.bundle, rehearsal.loads(rehearsal.dumps(envelope)), executed)
                    except DomainError as error:
                        if fault == 'live':
                            # Service refused LIVE above; the SIM wire also refuses the forged LIVE envelope before dispatch.
                            self.assertEqual((error.code, executed), ('state_conflict', []))
                            self.assertEqual(app.broker.requests, calls)
                            self.exposure(4, 0, count)
                            continue
                        self.assertIn(fault, ('runtime', 'storage'))
                        self.assertEqual(error.code, 'journal_failed')
                        self.assertEqual(len(executed), 1)
                        result = executed[0]
                    else:
                        result = response.receipt
                    self.assertFalse(result.accepted, result)
                    code = result.code
                    self.assertIn(
                        code,
                        {
                            'mismatch': {'reconciliation_required'},
                            'runtime': {'journal_failed'},
                            'storage': {'journal_failed'},
                            'engine_closed': {'state_conflict'},
                            'stale': {'stale_quote'},
                            'session_closed': {'session_closed'},
                            'live': {'state_conflict', 'production_orders_disabled'},
                        }[fault],
                    )
                    self.assertEqual(app.broker.requests, calls)
                    self.exposure(4, 0, count, broker_net=want_broker_net)
                finally:
                    app.engine.storage_failed = app.bundle.control_failed = False
                    app.clock.value = before
                    app.close()

    def test_four_stalled_research_requests_leave_both_exits_the_same_safety_budget(self):
        from threading import Thread
        from time import monotonic, sleep
        from test_m12_stop_beside_reads import Engine
        from quantlab.trading.domain.strategy import CompletedBar
        from quantlab.trading.runtime import ipc, server
        from quantlab.trading.runtime.research_worker import SpawnResearchRunner, WorkerFault

        latencies = []
        for owner in ('manual', 'strategy'):
            with self.subTest(owner=owner):
                if owner == 'strategy':
                    self.held('running')
                else:
                    self.begin(44)  # enough genuinely completed training minutes, still before the first strategy entry
                    app = self.app
                    app.query()
                    scope, spec = app.state().manual.scope, app.spec
                    quote = app.engine.quotes[spec.instrument_id]
                    entry = ManualOrderForm(scope, uuid4().hex, spec.instrument_id, Side.BUY, 1, quote.ask, quote.ask - 20)
                    ack = app.accepted(UiAction.PREVIEW_MANUAL, manual_order=entry)
                    app.accepted(UiAction.SUBMIT_MANUAL, manual_order=replace(entry, confirmed=True, preview_id=ack.reference))
                    app.broker.fill_working()
                    app.query()
                app, lot = self.app, self.lot()
                self.assertEqual(lot.strategy_id.startswith('manual-sim-'), owner == 'manual')
                n = len(app.broker.trades)
                self.exposure(lot.quantity, 0, n)
                # Supply research data through its normal training-history input. Use only completed,
                # nonconflicting live minutes already delivered by this fake DAY, never a holdout or future bar.
                spec = app.spec
                available = app.clock.now()
                complete = tuple(
                    sorted(
                        (
                            bar
                            for bar in app.engine.automatic_minute_bars[spec.instrument_id]
                            if bar.final and not bar.incomplete and spec.effective_at <= bar.start and bar.end < available
                        ),
                        key=lambda bar: bar.start,
                    )
                )
                self.assertEqual(len({bar.start for bar in complete}), len(complete))
                # One intervening completed minute makes every next training open strictly after prior bar availability.
                training = tuple(
                    CompletedBar(bar.start, bar.end, bar.end, bar.open, bar.close, bar.volume, high=bar.high, low=bar.low) for bar in complete[::2]
                )[-12:]
                self.assertGreaterEqual(len(training), 11)
                self.assertTrue(all(first.available_at < second.opened_at for first, second in zip(training, training[1:])))
                previous_history = app.engine.history
                app.engine.history = {**previous_history, spec.instrument_id: training}
                # Four real authenticated research requests: one child held after decode and three jobs waiting their turn.
                refs = []
                for i in range(4):
                    spec = app.spec
                    form = rehearsal.StrategyForm(
                        f'offline safety control {i}',
                        rehearsal.Market.INDEX_FUTURE,
                        rehearsal.HoldingKind.CUSTOM,
                        0,
                        5,
                        Side.BUY,
                        spec.instrument_id,
                        app.alias,
                        rehearsal.SIM,
                        rehearsal.D('40000'),
                        rehearsal.D('.02'),
                        'BUY_AND_HOLD',
                    )
                    parameters = rehearsal.StrategyParameters('1m', rehearsal.D('.02'), rehearsal.D('40000'))
                    name = app.engine.create_strategy(form, parameters)
                    app.engine.validate_strategy(name)
                    refs.append(name)
                link = Engine(app.root, app.state())
                link.handlers.bundle = app.bundle
                client = ipc.IpcFacade(link.root, environment=rehearsal.SIM, account_ref=app.alias)
                previous = app.engine.research_runner
                runner = SpawnResearchRunner(max_seconds=60, diagnostic_fault=WorkerFault.STALL_AFTER_DECODE)
                threads, results = [], []
                try:
                    with patch.object(ipc, 'read_session', return_value=link.session):
                        # Without the diagnostic stall the same real command/training input must finish in its own worker.
                        control = client.execute(app.command(UiAction.RESEARCH, target_id=refs[0]))
                        self.assertTrue(control.accepted, control)
                        record = app.engine.strategy(refs[0])
                        self.assertEqual(record.state, 'RESEARCHED')
                        self.assertEqual(rehearsal.loads(record.research_blob).observations, len(training))
                        self.assertTrue(previous.last_child_ready)
                        self.assertTrue(previous.last_cleanup_verified)
                        self.exposure(lot.quantity, 0, n)
                        app.engine.research_runner = runner
                        for occupied, ref in enumerate(refs, 1):
                            command = app.command(UiAction.RESEARCH, target_id=ref)
                            worker = Thread(target=lambda c=command: results.append(client.execute(c)), daemon=True)
                            threads.append(worker)
                            worker.start()
                            until = monotonic() + 10
                            while link.handlers.shares['research']._value != 4 - occupied or not runner.last_child_ready:
                                self.assertLess(monotonic(), until, results)
                                sleep(0.01)
                        self.assertEqual(link.handlers.shares['research']._value, 0)
                        # Both arms start from an actual new healthy positions read, not a cached observation
                        # or the manual arm's incidental post-entry refresh. Do not bypass the account read budget.
                        reads = sum(row[0] == 'list_positions' for row in app.broker._seen)
                        for _ in range(30):
                            app.clock.value += timedelta(seconds=1)
                            app.query()
                            if sum(row[0] == 'list_positions' for row in app.broker._seen) > reads:
                                break
                        self.assertGreater(sum(row[0] == 'list_positions' for row in app.broker._seen), reads)
                        self.assertEqual(set(app.engine.manual_observations), set(app.engine.gateways))
                        observed = app.engine.manual_observations[lot.account_ref]
                        now = app.clock.now()
                        self.assertEqual((observed.source, observed.as_of.date()), ('SHIOAJI_SCOPED_REFRESH_HEALTHY', now.date()))
                        self.assertTrue(0 <= (now - observed.as_of).total_seconds() <= 30)
                        self.assertTrue(app.engine.state.reconciled)
                        self.assertEqual(link.handlers.shares['research']._value, 0)
                        self.assertTrue(all(worker.is_alive() for worker in threads))
                        quote = app.engine.quotes[lot.instrument_id]
                        self.assertTrue(0 <= (now - quote.source_at).total_seconds() <= 30)
                        source = app.state().manual.scope
                        form = ManualOrderForm(source, uuid4().hex, lot.instrument_id, Side.SELL, lot.quantity, quote.bid, quote.bid, exit_lot_id=lot.lot_id)
                        preview = app.command(UiAction.PREVIEW_MANUAL, manual_order=form)
                        self.assertEqual(
                            server._share(rehearsal.Request(uuid4().hex, rehearsal.SIM, app.alias, app.clock.now(), Operation.COMMAND, preview)), 'safety'
                        )
                        began = monotonic()
                        ack = client.execute(replace(preview, expected_version=client.snapshot().version))
                        self.assertTrue(ack.accepted, ack)
                        submission = replace(
                            preview,
                            action=UiAction.SUBMIT_MANUAL,
                            expected_version=client.snapshot().version,
                            manual_order=replace(form, confirmed=True, preview_id=ack.reference),
                        )
                        self.assertEqual(
                            server._share(rehearsal.Request(uuid4().hex, rehearsal.SIM, app.alias, app.clock.now(), Operation.COMMAND, submission)), 'safety'
                        )
                        sent = client.execute(submission)
                        elapsed = monotonic() - began
                        self.assertTrue(sent.accepted, sent)
                        self.assertLess(elapsed, 3, 'existing real-research safety window')
                        self.assertTrue(all(t.is_alive() for t in threads))
                        self.assertEqual(link.handlers.shares['research']._value, 0)
                        latencies.append(elapsed)
                        app.broker.fill_working()
                        app.query()
                        self.exposure(0, 0, n + 1)
                finally:
                    runner.close()
                    for worker in threads:
                        worker.join(10)
                    link.close()
                    app.engine.research_runner = previous
                    app.engine.history = previous_history
                    app.close()
        self.assertEqual(len(latencies), 2)
        self.assertLess(abs(latencies[0] - latencies[1]), 0.8, latencies)


class OwnerStockTests(unittest.TestCase):
    def test_stock_exit(self):
        for state, sellable in (('running', False), ('running', True), ('paused', True), ('stopped', True)):
            with self.subTest(state=state, sellable=sellable):
                fixture = automatic_fixture.AutomaticEngineTests()
                self.addCleanup(fixture.doCleanups)
                fixture.use_stock_fixture()
                case = fixture.case
                if sellable:
                    proof = case.adapter.capabilities['stock-alias']
                    case.engine.automatic_capabilities = {'stock-alias': replace(proof, day_trade=True)}
                record, lot = fixture.open_and_fill(stock=True, intraday=sellable)
                if state == 'paused':
                    automatic_fixture.automatic.pause_automatic(case.engine, 'automatic_paused')
                elif state == 'stopped':
                    receipt = automatic_fixture.LocalFacade(case.engine).execute(case.command(UiAction.STOP_NEW))
                    self.assertTrue(receipt.accepted, receipt)
                self.assertEqual(case.engine.state.automatic.auto_paused, state != 'running')
                count = len(case.native.trades)
                before = case.engine.state
                price = case.engine.quotes[lot.instrument_id].bid
                form = ManualOrderForm(case.scope, uuid4().hex, lot.instrument_id, Side.SELL, lot.quantity, price, price, exit_lot_id=lot.lot_id)
                receipt = case.service.execute(case.command(UiAction.PREVIEW_MANUAL, manual_order=form))
                if sellable:
                    self.assertTrue(receipt.accepted, receipt)
                    form = replace(form, confirmed=True, preview_id=receipt.reference)
                    result = case.service.execute(case.command(UiAction.SUBMIT_MANUAL, manual_order=form))
                    self.assertTrue(result.accepted, result)
                    case.native.fill(case.native.trades[-1], 1, price)
                    fixture.refresh()
                    assert_close_attribution(self, case.engine, before, lot, price, result.reference)
                    plan = case.engine.state.orders[-1].plan
                    self.assertEqual((plan.strategy_id, plan.strategy_version), (record.strategy_id, record.version))
                else:
                    self.assertEqual((receipt.accepted, receipt.code), (False, 'exit_unavailable'))
                working = sum(t.status.status in ('Submitted', 'PartFilled') for t in case.native.trades)
                remote = sum(row.quantity for row in case.adapter.observe_manual('stock-alias', 0).positions)
                local = sum(p.quantity for p in case.engine.state.positions)
                net = 0 if sellable else 1000
                self.assertEqual((remote, local, working, len(case.native.trades)), (net, net, 0, count + int(sellable)))


class MultiMarketDayBroker(rehearsal.RehearsalBroker, rehearsal.manual_fixtures.MultiAccountManualSDK):
    """The full-day SDK fake with an independently selected cash-equity account and share units."""

    list_positions = rehearsal.manual_fixtures.MultiAccountManualSDK.list_positions

    def snapshots(self, contracts, timeout=30000, cb=None):
        rows = super().snapshots(contracts, timeout=timeout, cb=cb)
        for row in rows:
            if row.code == '0050':
                row.buy_price, row.sell_price, row.close = 19.99, 20, 20
        return rows

    def stock_net(self):
        return sum(
            (t.status.deal_quantity if t.order.action == 'Buy' else -t.status.deal_quantity) * 1000
            for t in self.trades
            if t.order.account is self.stock_account
        )


class FullDayStockTests(unittest.TestCase):
    def stock_day(self, sellable):
        from test_trading_adapters import ShioajiContractTests
        from quantlab.trading.domain.watch import WatchInstrument, WatchKind

        app = rehearsal.Rehearsal(self, root=rehearsal.temporary_root(self), now=rehearsal.taipei(notices.DAY, 10))
        app.broker = MultiMarketDayBroker(app.spec, app.clock)
        app.start()
        owner = app.bundle.sinopac_connection
        future = app.alias
        stock_ref = next(row.alias for row in owner.accounts if row.market is rehearsal.Market.STOCK)
        stock_case = ShioajiContractTests()
        stock_case.setUp()
        binding = stock_case.adapter().bindings[stock_case.spec.instrument_id]
        existing = owner.resource_factory(owner, future)
        spec = replace(binding.spec, effective_at=existing.calendar.sessions[0].opens_at)
        binding = replace(binding, spec=spec)
        stock = replace(
            existing,
            catalog=rehearsal.Catalog((spec,)),
            bindings=(binding,),
            accounts=tuple(row for row in owner.accounts if row.alias == stock_ref),
            capabilities=(replace(existing.capabilities[0], account_ref=stock_ref, markets=frozenset((rehearsal.Market.STOCK,)), day_trade=sellable),),
            limits=(rehearsal.ContractPriceLimits(spec.instrument_id, rehearsal.D(18), rehearsal.D(22), app.clock.now()),),
        )
        owner.resource_factory = lambda _owner, alias: stock if alias == stock_ref else existing
        owner.selected = (future, stock_ref)
        owner.publish(accounts=tuple(rehearsal.SinopacAccountView(row.alias, '***fixture', row.market, True, True) for row in owner.accounts))
        app.query()
        app._follow_the_fake_clock()
        # The account switch may rematerialize a previously occupied physical
        # lease. Use genuinely later exchange events beyond the ACK fence.
        app.clock.value += timedelta(seconds=3)
        app.tick(20000)
        app.original_market.pair('0050', stock=True, price=20, bid=19.99, ask=20)
        app.query()
        app.enable_book()
        app.diagnostic()
        app.alias = stock_ref
        app.enable_book(rehearsal.D(60000))
        engine = app.engine
        form = rehearsal.StrategyForm(
            'ordinary cash-stock rehearsal',
            rehearsal.Market.STOCK,
            rehearsal.HoldingKind.INTRADAY if sellable else rehearsal.HoldingKind.CUSTOM,
            0,
            0 if sellable else 10,
            Side.BUY,
            spec.instrument_id,
            stock_ref,
            rehearsal.SIM,
            rehearsal.D(60000),
            rehearsal.D('.02'),
            'BUY_AND_HOLD',
        )
        options = rehearsal.StrategyParameters(
            '1m', rehearsal.D('.001'), rehearsal.D(25000), stock_intraday_enabled=sellable, stock_intraday_confirmed=sellable
        )
        ref = engine.create_strategy(form, options)
        history = automatic_fixture.synthetic_history(engine.catalog, engine.calendar)
        with engine.lock:
            engine.validate_strategy(ref)
            rehearsal.run_research(engine, ref, history[spec.instrument_id])
            engine.deploy(ref)
        app.query()
        app.accepted(UiAction.AUTO_RECONCILE)
        for account in (future, stock_ref):
            app.alias = account
            app.query()
            scope = app.state().manual.scope
            book = next(row for row in engine.state.manual_books if row.account_ref == account)
            self.assertEqual(scope.account_ref, account)
            app.accepted(UiAction.RESUME, manual_book=rehearsal.ManualBookForm(scope, book.capital, True))
        app.resume()
        # Equities feed their dedicated execution quote stream as well as the
        # independent display/watchlist feed. Never manufacture a lot or bar.
        stock_item = WatchInstrument(spec.instrument_id, WatchKind.STOCK, 'TSE', '0050', 'fixture equity')
        owner.directory.items = (*owner.directory.items, stock_item)
        terminal = app.bundle.market_terminal
        terminal.set_watchlist((stock_item.instrument_id,))
        self.assertIn(stock_item.instrument_id, app.feed.subscribed)
        for _ in range(10):
            now = app.clock.now()
            app.original_market.pair('0050', stock=True, price=20, bid=19.99, ask=20)
            app.feed.ticks.append(rehearsal.Tick(stock_item.instrument_id, rehearsal.D(20), 1000, now, now, now.date(), source='SHIOAJI'))
            app.cycle()
            if any(p.quantity for p in engine.state.positions):
                break
            app.clock.value += timedelta(seconds=15)
        self.assertTrue(any(p.quantity for p in engine.state.positions), (engine.state.automatic, tuple(t.status.status for t in app.broker.trades)))
        lot = next(p for p in engine.state.positions if p.quantity)
        self.assertEqual((lot.strategy_id, lot.strategy_version, lot.quantity), (engine.strategy(ref).strategy_id, engine.strategy(ref).version, 1000))
        self.assertEqual(app.broker.stock_net(), 1000)
        return app, lot

    def test_all_stock_states_in_the_full_rehearsal(self):
        for status, sellable in (('not-sellable', False), ('running', True), ('paused', True), ('stopped', True)):
            with self.subTest(status=status):
                app, lot = self.stock_day(sellable)
                if status == 'paused':
                    automatic_fixture.automatic.pause_automatic(app.engine, 'automatic_paused')
                elif status == 'stopped':
                    app.accepted(UiAction.STOP_NEW)
                self.assertEqual(app.automatic().auto_paused, status in ('paused', 'stopped'))
                count = len(app.broker.trades)
                app.query()
                quote = app.engine.quotes[lot.instrument_id]
                form = ManualOrderForm(
                    app.state().manual.scope, uuid4().hex, lot.instrument_id, Side.SELL, lot.quantity, quote.bid, quote.bid, exit_lot_id=lot.lot_id
                )
                answer = app.do(UiAction.PREVIEW_MANUAL, manual_order=form)
                if sellable:
                    self.assertTrue(answer.accepted, answer)
                    before = app.engine.state
                    sent = app.accepted(UiAction.SUBMIT_MANUAL, manual_order=replace(form, confirmed=True, preview_id=answer.reference))
                    app.broker.fill_working()
                    app.query()
                    assert_close_attribution(self, app.engine, before, lot, quote.bid, sent.reference)
                else:
                    self.assertEqual((answer.accepted, answer.code), (False, 'exit_unavailable'))
                local = sum((p.quantity if p.direction is Side.BUY else -p.quantity) for p in app.engine.state.positions if p.account_ref == lot.account_ref)
                active = sum(t.status.status in ('Submitted', 'PartFilled') for t in app.broker.trades)
                net = 0 if sellable else 1000
                self.assertEqual((app.broker.stock_net(), local, active, len(app.broker.trades)), (net, net, 0, count + int(sellable)))
                app.close()
