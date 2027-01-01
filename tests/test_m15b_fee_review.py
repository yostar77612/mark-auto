"""Independent reviewer counterexamples for M15-B fees. Each test asserts what the spec requires."""

from dataclasses import replace
from datetime import date
from decimal import Decimal as D
import json
import unittest

from quantlab.trading.application.registry import initialize
from quantlab.trading.domain.models import Environment, HoldingKind
from quantlab.trading.runtime.bootstrap import build_runtime
from quantlab.trading.runtime.config import RuntimeLaunch
from quantlab.trading.runtime.stock_maintenance import StockMaintenanceSettings, StockMaintenanceStore
from quantlab.trading.adapters.shioaji.sdk_facade import ShioajiSDKFacade
from test_m15b_fee_lifecycle import FeeHarness, taipei
from test_m15b_fee_protection import (
    _deploy_researched_tmf_strategy,
    _enable_and_resume_automatic,
    _open_managed_position,
    _setup_futures_book,
)

SIM = Environment.BROKER_SIMULATION
MON, TUE, WED, THU = date(2026, 11, 2), date(2026, 11, 3), date(2026, 11, 4), date(2026, 11, 5)


def restart_unconnected(h: FeeHarness):
    """A program restart: a new host on the same files, before anything asked to connect."""
    h.bundle.close()
    h.bundle = build_runtime(
        RuntimeLaunch(h.root, SIM, account_ref='sinopac-pending', sinopac=True),
        sinopac_factory=lambda env: ShioajiSDKFacade(h.sdk, h.module, environment=env),
        secret_resolver=h.secrets,
        resource_factory=h._resource_factory,
        sinopac_clock=h.clock,
    )
    h.test.addCleanup(h._safe_close, h.bundle)
    return h.bundle.sinopac_connection


def connect_as_auto_connect_does(h: FeeHarness):
    owner = h.bundle.sinopac_connection
    view = owner.snapshot()
    receipt = h._exec_sinopac(view.settings)  # desktop auto_connect sends view.settings unchanged
    return receipt, owner.snapshot()


def file_body(h):
    return h.bundle.sinopac_connection.maintenance.store.load()


class ReviewerFeeCounterexamples(unittest.TestCase):
    def setUp(self):
        initialize()

    def _held_position(self):
        h = FeeHarness(self, taipei(MON, 9, 30))
        _setup_futures_book(h)
        self.assertTrue(h.save_fees(tmf=28).accepted)
        ref = _deploy_researched_tmf_strategy(h, name='Held', kind=HoldingKind.CUSTOM, min_days=0, max_days=5)
        _enable_and_resume_automatic(h)
        lot = _open_managed_position(h, ref, entry_price=D('20000'), stop_price=D('19950'))
        return h, lot

    def test_r1_damaged_schedule_then_restart_can_still_connect_to_protect_the_position(self):
        h, _ = self._held_position()
        store = h.bundle.sinopac_connection.maintenance.store
        body = store.load()
        del body['cost_schedule_head_v1']  # "record missing"
        store.save(body)
        restart_unconnected(h)
        receipt, view = connect_as_auto_connect_does(h)
        print('R1 receipt', receipt.accepted, receipt.code, 'phase', view.phase, 'engine', h.bundle.engine)
        self.assertTrue(receipt.accepted, 'cannot connect, so no stop/forced/strategy exit can run: ' + receipt.code)

    def test_r2_clock_earlier_than_last_record_can_still_connect(self):
        h, _ = self._held_position()
        # The schedule was recorded Monday; the PC clock is now corrected to the previous Friday.
        h.clock.value = taipei(date(2026, 10, 30), 9, 30)
        restart_unconnected(h)
        receipt, view = connect_as_auto_connect_does(h)
        print('R2 receipt', receipt.accepted, receipt.code, 'phase', view.phase)
        self.assertTrue(receipt.accepted, receipt.code)

    def _activated_rate_with_new_rate_seal(self):
        h = FeeHarness(self, taipei(MON, 10, 0))
        h.enable_book_and_strategy()
        self.assertTrue(h.save_fees(tmf=20).accepted)  # pending for Tuesday
        h.seal_day(MON)
        h.confirm_next_day(TUE)
        self.assertEqual(h.engine.fees.futures_fee_per_contract, D('20'))
        h.seal_day(TUE)
        h.confirm_next_day(WED)
        self.assertNotIn('daily_close_unverified', h.engine.state.issues)
        return h

    def test_r3_damage_after_activation_does_not_silently_revert_to_superseded_rate(self):
        h = self._activated_rate_with_new_rate_seal()
        store = h.bundle.sinopac_connection.maintenance.store
        good = store.load()
        print('R3 cost_inputs on disk after activation:', good['cost_inputs_v1'])
        broken = dict(good)
        del broken['cost_schedule_head_v1']
        store.save(broken)
        h.clock.value = taipei(WED, 10, 0)
        h.refresh()
        h.refresh()
        _settings_json = json.loads((h.root / 'settings.json').read_text(encoding='utf-8'))
        print(
            'R3 engine tmf after damage:',
            h.engine.fees.futures_fee_per_contract,
            'issues',
            h.engine.state.issues,
            'stopped',
            h.engine.state.stopped,
            'reasons',
            h.engine.state.automatic.reasons,
            'seals invalidated',
            [(r.trade_date, r.invalidated) for r in h.engine.state.daily_account_closes],
        )
        store.save(good)  # the owner restores the file exactly
        h.refresh()
        h.refresh()
        h.start()
        print(
            'R3 after exact repair + restart: tmf',
            h.engine.fees.futures_fee_per_contract,
            'issues',
            h.engine.state.issues,
            'seals invalidated',
            [(r.trade_date, r.invalidated) for r in h.engine.state.daily_account_closes],
        )
        self.assertNotIn('daily_close_unverified', h.engine.state.issues)

    def test_r3b_damage_after_activation_engine_keeps_the_rate_in_force(self):
        h = self._activated_rate_with_new_rate_seal()
        store = h.bundle.sinopac_connection.maintenance.store
        body = store.load()
        body['cost_schedule_v1'][0]['row_hash'] = '0' * 64
        store.save(body)
        h.clock.value = taipei(WED, 10, 0)
        h.refresh()
        h.refresh()
        self.assertEqual(h.engine.fees.futures_fee_per_contract, D('20'), 'reverted to the superseded rate')

    def test_r4_ledger_not_loaded_change_is_pending_not_refused(self):
        h = FeeHarness(self, taipei(MON, 10, 0))
        h.enable_book_and_strategy()  # an existing owner: virtual book, no fee schedule yet
        self.assertNotIn('cost_schedule_v1', file_body(h))
        restart_unconnected(h)
        owner = h.bundle.sinopac_connection
        view = owner.snapshot()
        receipt = h._exec_sinopac(replace(view.settings, tmf_fee_per_contract=D('25'), api_key_expires_on=date(2027, 12, 31)))
        print('R4 receipt', receipt.accepted, receipt.code, 'phase', owner.snapshot().phase)
        self.assertTrue(receipt.accepted, 'ruling 7: not loaded means pending, got ' + receipt.code)

    def test_r5_mxf_only_change_pending_then_applies_next_day_and_owner_resumes_days_2_and_3(self):
        h = FeeHarness(self, taipei(MON, 9, 30))
        _setup_futures_book(h)
        _deploy_researched_tmf_strategy(h, name='Resume', kind=HoldingKind.INTRADAY)
        _enable_and_resume_automatic(h)
        h.seal_day(MON)
        h.clock.value = taipei(MON, 15, 0)
        self.assertTrue(h.save_fees(mxf=14).accepted)
        self.assertEqual(h.engine.mxf_fee_per_contract, h.bundle.sinopac_connection.snapshot().settings.mxf_fee_per_contract)
        self.assertNotEqual(h.engine.mxf_fee_per_contract, D('14'))
        h.clock.value = taipei(TUE, 0, 30)
        h.start()
        self.assertEqual(h.engine.mxf_fee_per_contract, D('14'))
        for day in (TUE, WED, THU):
            h.confirm_next_day(day)
            _enable_and_resume_automatic(h)
            print('R5', day, 'auto_paused', h.engine.state.automatic.auto_paused, 'issues', h.engine.state.issues)
            self.assertFalse(h.engine.state.automatic.auto_paused)
            self.assertNotIn('daily_close_unverified', h.engine.state.issues)
            h.seal_day(day)

    def test_r6_rate_change_evening_restart_after_midnight_owner_resumes_and_third_day(self):
        h = FeeHarness(self, taipei(MON, 9, 30))
        _setup_futures_book(h)
        _deploy_researched_tmf_strategy(h, name='Resume', kind=HoldingKind.INTRADAY)
        _enable_and_resume_automatic(h)
        h.seal_day(MON)
        h.clock.value = taipei(MON, 15, 0)
        self.assertTrue(h.save_fees(discount='0.6', minimum_fee=15, tmf=22).accepted)
        self.assertTrue(h.save_fees(discount='0.5', minimum_fee=10, tmf=21).accepted)
        self.assertTrue(h.cancel_pending().accepted)
        self.assertTrue(h.save_fees(discount='0.6', minimum_fee=15, tmf=22).accepted)
        h.clock.value = taipei(TUE, 0, 30)
        h.start()
        self.assertEqual(h.engine.fees.futures_fee_per_contract, D('22'))
        for day in (TUE, WED, THU):
            h.confirm_next_day(day)
            _enable_and_resume_automatic(h)
            self.assertNotIn('daily_close_unverified', h.engine.state.issues)
            h.seal_day(day)

    def test_r7_legacy_inconsistent_preference_discount_keeps_todays_behaviour(self):
        """No schedule: the absent timeline must behave as today, where the discount comes from settings.json."""
        h = FeeHarness(self, taipei(MON, 10, 0))
        h.enable_book_and_strategy()
        self.assertNotIn('cost_schedule_v1', file_body(h))
        owner = h.bundle.sinopac_connection
        # settings.json holds 0.5 (what the engine of main uses); stock_maintenance.json cost_inputs holds 1.
        owner.preferences.save(replace(owner.configuration, fee_discount=D('0.5')), owner.selected)
        StockMaintenanceStore(h.root).save(StockMaintenanceSettings(discount=D('1')))
        restart_unconnected(h)
        print('R7 configuration discount after start', h.bundle.sinopac_connection.configuration.fee_discount)
        self.assertEqual(h.bundle.sinopac_connection.configuration.fee_discount, D('0.5'))


if __name__ == '__main__':
    unittest.main()


class ReviewerFeeFollowUps(unittest.TestCase):
    def setUp(self):
        initialize()

    def test_r3c_transient_damage_while_running_persists_no_permanent_lock(self):
        h = ReviewerFeeCounterexamples._activated_rate_with_new_rate_seal(self)
        with h.engine.lock:  # a normal running session, as after an owner resume
            h.engine._persist(
                'test_sim_running',
                replace(h.engine.state, stopped=False, automatic=replace(h.engine.state.automatic, auto_paused=False, reasons=())),
            )
        store = h.bundle.sinopac_connection.maintenance.store
        good = store.load()
        broken = dict(good)
        del broken['cost_schedule_head_v1']
        store.save(broken)
        h.clock.value = taipei(WED, 10, 0)
        h.refresh()
        h.refresh()
        print(
            'R3c engine tmf while damaged',
            h.engine.fees.futures_fee_per_contract,
            'issues',
            h.engine.state.issues,
            'invalidated',
            [(r.trade_date, r.invalidated) for r in h.engine.state.daily_account_closes],
        )
        from quantlab.trading.application.daily_closes import observe_daily_closes

        observe_daily_closes(h.engine, ())  # the ordinary close observation of the running round
        print(
            'R3c after next close observation while damaged: issues',
            h.engine.state.issues,
            [(r.trade_date, r.invalidated) for r in h.engine.state.daily_account_closes],
        )
        store.save(good)
        h.refresh()
        h.start()
        print(
            'R3c after exact repair + restart: tmf',
            h.engine.fees.futures_fee_per_contract,
            'issues',
            h.engine.state.issues,
            'invalidated',
            [(r.trade_date, r.invalidated) for r in h.engine.state.daily_account_closes],
        )
        self.assertNotIn('daily_close_unverified', h.engine.state.issues)

    def test_control_no_fee_change_same_helper_sequence(self):
        h = FeeHarness(self, taipei(MON, 9, 30))
        _setup_futures_book(h)
        _deploy_researched_tmf_strategy(h, name='Resume', kind=HoldingKind.INTRADAY)
        _enable_and_resume_automatic(h)
        h.seal_day(MON)
        h.clock.value = taipei(TUE, 0, 30)
        h.start()
        for day in (TUE, WED, THU):
            h.confirm_next_day(day)
            _enable_and_resume_automatic(h)
            h.seal_day(day)
