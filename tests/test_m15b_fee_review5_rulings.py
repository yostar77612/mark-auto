"""Product-path (generated_resources) tests for REVIEW-4 (D1/D2/D3/save) and REVIEW-5 (D1 unchanged connect)."""

from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal as D
from pathlib import Path
import unittest

from quantlab.trading.application.contracts import UiAction, UiCommand
from quantlab.trading.application.daily_closes import observe_daily_closes
from quantlab.trading.application.registry import initialize
from quantlab.trading.domain.automatic_calendar import calendar_for_instrument
from quantlab.trading.domain.costs import FeeSchedule
from quantlab.trading.domain.live_bars import LiveBar
from quantlab.trading.domain.models import Environment, HoldingKind
from quantlab.trading.domain.validation import DomainError
from quantlab.trading.runtime.sinopac_settings import SinopacSettingsStore
from quantlab.trading.runtime.stock_maintenance import StockMaintenanceSettings, StockMaintenanceStore
from test_m15b_fee_generated_resources import MON, TUE, WED, ProductionFeeHarness
from test_m15b_fee_lifecycle import taipei

SIM = Environment.BROKER_SIMULATION


def _disconnect(h: ProductionFeeHarness) -> None:
    owner = h.bundle.sinopac_connection
    view = owner.snapshot()
    cmd = UiCommand(
        UiAction.DISCONNECT_SINOPAC,
        h.bundle.snapshot().version,
        connection_revision=view.revision,
        connection_generation=view.generation,
    )
    receipt = h.bundle.execute(cmd)
    h.test.assertTrue(receipt.accepted, receipt)
    if owner.worker is not None and owner.worker.is_alive():
        owner.worker.join(3)
    h.test.assertEqual(owner.snapshot().phase, 'DISCONNECTED')


def _connect_unchanged(h: ProductionFeeHarness):
    owner = h.bundle.sinopac_connection
    view = owner.snapshot()
    receipt = h._exec_sinopac(view.settings)
    h.test.assertTrue(receipt.accepted, receipt)
    after = owner.snapshot()
    h.test.assertEqual(after.phase, 'CONNECTED', f'error_code={after.error_code}')
    wanted = (h.alias,)
    if tuple(sorted(owner.selected)) != wanted:
        cmd = UiCommand(
            UiAction.SELECT_SINOPAC_ACCOUNTS,
            h.bundle.snapshot().version,
            sinopac_accounts=wanted,
            connection_revision=after.revision,
            connection_generation=after.generation,
        )
        sel = h.bundle.execute(cmd)
        h.test.assertTrue(sel.accepted, sel)
        owner.worker.join(3)
    return receipt, owner.snapshot()


class M15bReview5RulingsTests(unittest.TestCase):
    def setUp(self):
        initialize()

    def test_review5_d1_unchanged_connect_never_refused_and_protects_across_restart_and_reconnect(self):
        def damage_truncated(root: Path):
            (root / 'stock_maintenance.json').write_text('{', encoding='utf-8')

        def damage_cost_inputs(root: Path):
            store = StockMaintenanceStore(root).store
            body = store.load()
            body['cost_inputs_v1'] = {'bad': 'schema'}
            store.save(body)

        def damage_cost_versions(root: Path):
            store = StockMaintenanceStore(root).store
            body = store.load()
            body['cost_versions_v1'] = []
            store.save(body)

        def damage_deleted(root: Path):
            (root / 'stock_maintenance.json').unlink()

        def damage_hash_head(root: Path):
            store = StockMaintenanceStore(root).store
            body = store.load()
            del body['cost_schedule_head_v1']
            store.save(body)

        def damage_non_dict_expiry(root: Path):
            store = StockMaintenanceStore(root).store
            body = store.load()
            body['key_expiry_dates_v1'] = []
            store.save(body)

        damages = (
            ('truncated', damage_truncated),
            ('bad_cost_inputs', damage_cost_inputs),
            ('bad_cost_versions', damage_cost_versions),
            ('whole_file_deleted', damage_deleted),
            ('bad_hash_head', damage_hash_head),
            ('non_dict_key_expiry', damage_non_dict_expiry),
        )
        for label, corrupt in damages:
            for action in ('restart', 'reconnect'):
                with self.subTest(damage=label, action=action):
                    h = ProductionFeeHarness(self, taipei(MON, 9, 30))
                    h.setup_futures_book()
                    self.assertTrue(h.save_fees(discount='0.6', minimum_fee=12, tmf=20, mxf=32).accepted)
                    ref = h.deploy_tmf_strategy(name='R5 Protect', kind=HoldingKind.CUSTOM, min_days=0, max_days=5)
                    h.resume_automatic()
                    lot = h.open_managed_lot(ref, entry_price=D('20000'), stop_price=D('19950'))
                    self.assertEqual(h.sdk.list_positions()[0].quantity, 1)

                    maint_path = h.root / 'stock_maintenance.json'
                    if action == 'restart':
                        h.bundle.close()
                        corrupt(h.root)
                        existed = maint_path.exists()
                        raw_before = maint_path.read_bytes() if existed else None
                        h.clock.value += timedelta(seconds=10)
                        h.start_unconnected()
                        _connect_unchanged(h)
                    else:
                        corrupt(h.root)
                        existed = maint_path.exists()
                        raw_before = maint_path.read_bytes() if existed else None
                        _disconnect(h)
                        h.clock.value += timedelta(seconds=10)
                        _connect_unchanged(h)

                    # Neither fee values nor API key expiry differed from screen -> connected WITHOUT writing maintenance file.
                    self.assertEqual(maint_path.exists(), existed)
                    if existed:
                        self.assertEqual(maint_path.read_bytes(), raw_before)

                    # Refresh through generated_resources and trigger stop exit at 19900.
                    calls_before = h.generated_calls
                    h.clock.value += timedelta(minutes=6)
                    h.sdk.price = 19900
                    h.refresh()
                    self.assertGreater(h.generated_calls, calls_before)
                    self.assertEqual(h.bundle.manual_runtime.error, '')

                    before_orders = len(h.sdk.trades)
                    h.bundle.pump()
                    self.assertEqual(len(h.sdk.trades), before_orders + 1)
                    exit_order = h.engine.state.orders[-1]
                    self.assertTrue(exit_order.plan.reduce_only)
                    self.assertEqual(exit_order.plan.exit_lot_id, lot.lot_id)

    def test_review5_d1_old_install_unchanged_connect_protects_across_restart_and_reconnect(self):
        damages = (
            ('truncated', lambda root: (root / 'stock_maintenance.json').write_text('{', encoding='utf-8')),
            ('bad_cost_inputs', lambda root: StockMaintenanceStore(root).store.save({'cost_inputs_v1': {'bad': 'schema'}})),
        )
        for label, corrupt in damages:
            for action in ('restart', 'reconnect'):
                with self.subTest(damage=label, action=action):
                    h = ProductionFeeHarness(self, taipei(MON, 9, 30))
                    h.setup_futures_book()
                    ref = h.deploy_tmf_strategy(name='Old R5 Protect', kind=HoldingKind.CUSTOM, min_days=0, max_days=5)
                    h.resume_automatic()
                    lot = h.open_managed_lot(ref, entry_price=D('20000'), stop_price=D('19950'))

                    maint_path = h.root / 'stock_maintenance.json'
                    if action == 'restart':
                        h.bundle.close()
                        corrupt(h.root)
                        raw_before = maint_path.read_bytes()
                        h.clock.value += timedelta(seconds=10)
                        h.start_unconnected()
                        _connect_unchanged(h)
                    else:
                        corrupt(h.root)
                        raw_before = maint_path.read_bytes()
                        _disconnect(h)
                        h.clock.value += timedelta(seconds=10)
                        _connect_unchanged(h)

                    self.assertEqual(maint_path.read_bytes(), raw_before)
                    h.clock.value += timedelta(minutes=6)
                    h.sdk.price = 19900
                    h.refresh()
                    before_orders = len(h.sdk.trades)
                    h.bundle.pump()
                    self.assertEqual(len(h.sdk.trades), before_orders + 1)
                    self.assertTrue(h.engine.state.orders[-1].plan.reduce_only)
                    self.assertEqual(h.engine.state.orders[-1].plan.exit_lot_id, lot.lot_id)

    def test_review5_save_answer_refuses_only_when_owner_changed_unwritable_value_matches_main_errors(self):
        # 1. Truncated stock_maintenance.json (old install & schedule install): changed expiry or fee refuses with main's settings_unavailable.
        for with_schedule in (False, True):
            with self.subTest(case='truncated', with_schedule=with_schedule):
                h = ProductionFeeHarness(self, taipei(MON, 9, 30))
                if with_schedule:
                    self.assertTrue(h.save_fees(tmf=24).accepted)
                maint_path = h.root / 'stock_maintenance.json'
                maint_path.write_text('{', encoding='utf-8')
                raw_before = maint_path.read_bytes()
                view = h.bundle.sinopac_connection.snapshot()
                for changed in (
                    replace(view.settings, api_key_expires_on=date(2028, 1, 15)),
                    replace(view.settings, tmf_fee_per_contract=D('21')),
                ):
                    receipt = h._exec_sinopac(changed)
                    self.assertFalse(receipt.accepted, receipt)
                    self.assertEqual(receipt.code, 'settings_unavailable')
                    self.assertEqual(maint_path.read_bytes(), raw_before)

        # 2. Non-dict key_expiry_dates_v1: changed expiry or fee refuses with main's validation_failed.
        for with_schedule in (False, True):
            with self.subTest(case='non_dict_key_expiry', with_schedule=with_schedule):
                h = ProductionFeeHarness(self, taipei(MON, 9, 30))
                if with_schedule:
                    self.assertTrue(h.save_fees(tmf=24).accepted)
                store = StockMaintenanceStore(h.root).store
                body = store.load()
                body['key_expiry_dates_v1'] = []
                store.save(body)
                raw_before = store.path.read_bytes()
                view = h.bundle.sinopac_connection.snapshot()
                for changed in (
                    replace(view.settings, api_key_expires_on=date(2028, 1, 15)),
                    replace(view.settings, tmf_fee_per_contract=D('21')),
                ):
                    receipt = h._exec_sinopac(changed)
                    self.assertFalse(receipt.accepted, receipt)
                    self.assertEqual(receipt.code, 'validation_failed')
                    self.assertEqual(store.path.read_bytes(), raw_before)

        # 3. Bad cost_inputs_v1 / bad cost_versions_v1: changed expiry or fee refuses with main's validation_failed (old) or fee_schedule_invalid (schedule).
        for with_schedule, expected_code in ((False, 'validation_failed'), (True, 'fee_schedule_invalid')):
            for bad_field, bad_value in (('cost_inputs_v1', {'bad': 'schema'}), ('cost_versions_v1', [])):
                with self.subTest(case=bad_field, with_schedule=with_schedule):
                    h = ProductionFeeHarness(self, taipei(MON, 9, 30))
                    if with_schedule:
                        self.assertTrue(h.save_fees(tmf=24).accepted)
                    store = StockMaintenanceStore(h.root).store
                    body = store.load()
                    body[bad_field] = bad_value
                    store.save(body)
                    raw_before = store.path.read_bytes()
                    view = h.bundle.sinopac_connection.snapshot()
                    for changed in (
                        replace(view.settings, api_key_expires_on=date(2028, 1, 15)),
                        replace(view.settings, tmf_fee_per_contract=D('21')),
                    ):
                        receipt = h._exec_sinopac(changed)
                        self.assertFalse(receipt.accepted, receipt)
                        self.assertEqual(receipt.code, expected_code)
                        self.assertEqual(store.path.read_bytes(), raw_before)

        # 4. Deleted maintenance file under G2: changing expiry or fee (while running OR after restart) refuses with fee_schedule_invalid and creates no file.
        h_del = ProductionFeeHarness(self, taipei(MON, 9, 30))
        self.assertTrue(h_del.save_fees(tmf=24).accepted)
        maint_path = h_del.root / 'stock_maintenance.json'
        maint_path.unlink()
        h_del.refresh()
        view_del = h_del.bundle.sinopac_connection.snapshot()
        r_exp_live = h_del._exec_sinopac(replace(view_del.settings, api_key_expires_on=date(2028, 1, 15)))
        self.assertFalse(r_exp_live.accepted, r_exp_live)
        self.assertEqual(r_exp_live.code, 'fee_schedule_invalid')
        self.assertFalse(maint_path.exists())
        r_fee_live = h_del._exec_sinopac(replace(view_del.settings, tmf_fee_per_contract=D('21')))
        self.assertFalse(r_fee_live.accepted, r_fee_live)
        self.assertEqual(r_fee_live.code, 'fee_schedule_invalid')
        self.assertFalse(maint_path.exists())
        h_del.bundle.close()
        owner_re = h_del.start_unconnected()
        view_re = owner_re.snapshot()
        self.assertIsNone(view_re.settings.api_key_expires_on)
        r_exp_re = h_del._exec_sinopac(replace(view_re.settings, api_key_expires_on=date(2027, 12, 31)))
        self.assertFalse(r_exp_re.accepted, r_exp_re)
        self.assertEqual(r_exp_re.code, 'fee_schedule_invalid')
        self.assertFalse(maint_path.exists())

        # 5. Contrast: damaged schedule head on an existing file -> saving new expiry DOES write the expiry while preserving damaged schedule.
        h_dmg = ProductionFeeHarness(self, taipei(MON, 9, 30))
        self.assertTrue(h_dmg.save_fees(tmf=24).accepted)
        store_dmg = StockMaintenanceStore(h_dmg.root).store
        body_dmg = store_dmg.load()
        del body_dmg['cost_schedule_head_v1']
        store_dmg.save(body_dmg)
        h_dmg.refresh()
        view_dmg = h_dmg.bundle.sinopac_connection.snapshot()
        r_ok = h_dmg._exec_sinopac(replace(view_dmg.settings, api_key_expires_on=date(2028, 6, 30)))
        self.assertTrue(r_ok.accepted, r_ok)
        after_dmg = store_dmg.load()
        self.assertEqual(after_dmg['key_expiry_dates_v1']['MarkAuto/v2/broker/sinopac'], '2028-06-30')
        self.assertNotIn('cost_schedule_head_v1', after_dmg)

    def test_task2_d1_bad_key_expiry_string_behaves_as_main_repairs_from_screen_and_never_freezes_closes(self):
        for with_schedule in (False, True):
            with self.subTest(with_schedule=with_schedule):
                h = ProductionFeeHarness(self, taipei(MON, 9, 30))
                h.setup_futures_book()
                if with_schedule:
                    self.assertTrue(h.save_fees(tmf=24).accepted)
                ref = h.deploy_tmf_strategy(name='D1 Expiry', kind=HoldingKind.CUSTOM, min_days=0, max_days=5)
                h.resume_automatic()
                lot = h.open_managed_lot(ref, entry_price=D('20000'), stop_price=D('19950'))

                store = StockMaintenanceStore(h.root).store
                body = store.load()
                body['key_expiry_dates_v1'] = {'MarkAuto/v2/broker/sinopac': 'not-a-date'}
                store.save(body)

                calls_before = h.generated_calls
                h.clock.value += timedelta(minutes=6)
                h.sdk.price = 20000
                h.refresh()
                self.assertGreater(h.generated_calls, calls_before)
                self.assertEqual(h.bundle.manual_runtime.error, '')
                view = h.bundle.sinopac_connection.snapshot()
                # D1: bad API key expiry date string is NOT a fee record problem.
                self.assertEqual(view.fee_schedule_error, '')
                self.assertFalse(h.engine.fee_schedule_unreadable)
                if with_schedule:
                    self.assertIsNotNone(h.engine.fee_timeline)
                # Matches main: settings_error, entry_check & AUTO_RESUME report validation_failed.
                self.assertEqual(h.bundle.sinopac_connection.settings_error, 'validation_failed')
                with self.assertRaises(DomainError) as entry_err:
                    h.engine.assert_automatic_maintenance()
                self.assertEqual(entry_err.exception.code, 'validation_failed')
                resume_bad = h.bundle.execute(UiCommand(UiAction.AUTO_RESUME, h.bundle.snapshot().version, environment=SIM, account_ref=h.alias))
                self.assertFalse(resume_bad.accepted)
                self.assertEqual(resume_bad.code, 'validation_failed')

                # Stop exit still runs (same as main).
                h.sdk.price = 19900
                h.clock.value += timedelta(seconds=5)
                h.refresh()
                before_orders = len(h.sdk.trades)
                h.bundle.pump()
                self.assertEqual(len(h.sdk.trades), before_orders + 1)
                self.assertTrue(h.engine.state.orders[-1].plan.reduce_only)
                self.assertEqual(h.engine.state.orders[-1].plan.exit_lot_id, lot.lot_id)
                h.sdk.fill_all(D('19900'))
                h.clock.value += timedelta(seconds=2)
                h.refresh()

                # D1: close capture & sealing are NEVER frozen by a bad API key expiry date string (matches main).
                sealed = h.seal_day(MON, price=D('19900'))
                self.assertEqual(sealed.trade_date, MON)
                self.assertFalse(sealed.invalidated)

                # D1: saving from the screen writes and repairs the bad expiry date string (matches main).
                view_before_save = h.bundle.sinopac_connection.snapshot()
                repaired = h._exec_sinopac(replace(view_before_save.settings, api_key_expires_on=date(2027, 12, 31)))
                self.assertTrue(repaired.accepted, repaired)
                self.assertEqual(h.bundle.sinopac_connection.snapshot().phase, 'CONNECTED')
                self.assertEqual(h.bundle.sinopac_connection.settings_error, '')
                self.assertEqual(h.bundle.sinopac_connection.snapshot().fee_schedule_error, '')
                self.assertEqual(store.load()['key_expiry_dates_v1']['MarkAuto/v2/broker/sinopac'], '2027-12-31')
                if with_schedule:
                    self.assertIn('cost_schedule_v1', store.load())

                # After repair + next day confirmation, AUTO_RESUME succeeds cleanly.
                h.confirm_next_day(TUE, price=D('19900'))
                h.resume_automatic(price=D('19900'))
                self.assertFalse(h.engine.state.automatic.auto_paused)

                # Restart with a bad expiry date string: unchanged auto-connect connects without clobbering the file;
                # entering a valid date from the screen overwrites and repairs it.
                body2 = store.load()
                body2['key_expiry_dates_v1']['MarkAuto/v2/broker/sinopac'] = 'bad-date-again'
                store.save(body2)
                h.bundle.close()
                owner_after = h.start_unconnected()
                self.assertEqual(owner_after.settings_error, 'validation_failed')
                self.assertEqual(owner_after.snapshot().fee_schedule_error, '')
                _connect_unchanged(h)
                self.assertEqual(store.load()['key_expiry_dates_v1']['MarkAuto/v2/broker/sinopac'], 'bad-date-again')
                repaired2 = h._exec_sinopac(replace(h.bundle.sinopac_connection.snapshot().settings, api_key_expires_on=date(2027, 12, 31)))
                self.assertTrue(repaired2.accepted, repaired2)
                self.assertEqual(h.bundle.sinopac_connection.snapshot().phase, 'CONNECTED')
                self.assertEqual(h.bundle.sinopac_connection.settings_error, '')
                self.assertEqual(store.load()['key_expiry_dates_v1']['MarkAuto/v2/broker/sinopac'], '2027-12-31')

                # A bad expiry date string on an unrelated key ref must not trigger any fee or settings error (exact main behavior).
                body3 = store.load()
                body3['key_expiry_dates_v1']['MarkAuto/v2/broker/other'] = 'not-a-date'
                store.save(body3)
                h.clock.value += timedelta(minutes=6)
                h.refresh()
                self.assertEqual(h.bundle.sinopac_connection.settings_error, '')
                self.assertEqual(h.bundle.sinopac_connection.snapshot().fee_schedule_error, '')
                self.assertFalse(h.engine.fee_schedule_unreadable)

    def test_task2_d2_malformed_fee_mirror_in_settings_never_stops_start_and_behaves_as_main(self):
        bad_mirrors = (
            {'discount': '1'},
            'not-a-dict',
            ['bad'],
            {
                'discount': '0.6',
                'minimum_fee': '12',
                'tmf_fee_per_contract': '20',
                'mxf_fee_per_contract': '32',
                'schedule_existed': 'yes',
            },
            {
                'discount': 'not-a-decimal',
                'minimum_fee': '12',
                'tmf_fee_per_contract': '20',
                'mxf_fee_per_contract': '32',
                'schedule_existed': True,
            },
            {
                'discount': '0',
                'minimum_fee': '12',
                'tmf_fee_per_contract': '20',
                'mxf_fee_per_contract': '32',
                'schedule_existed': True,
            },
        )
        # 1. Old installation (no schedule): malformed mirror treated as absent -> exact main behavior.
        for bad_mirror in bad_mirrors:
            with self.subTest(mode='old_install', mirror=bad_mirror):
                h = ProductionFeeHarness(self, taipei(MON, 9, 30))
                owner = h.bundle.sinopac_connection
                owner.preferences.save(replace(owner.configuration, fee_discount=D('0.5')), owner.selected)
                StockMaintenanceStore(h.root).save(
                    StockMaintenanceSettings(discount=D('1'), minimum_fee=D('15'), tmf_fee_per_contract=D('25'), mxf_fee_per_contract=D('35'))
                )
                h.bundle.close()
                pref_store = SinopacSettingsStore(h.root).store
                pref_body = pref_store.load()
                pref_body['sinopac_fee_mirror_v1'] = bad_mirror
                pref_store.save(pref_body)

                self.assertIsNone(SinopacSettingsStore(h.root).load_fee_mirror())
                h.start(set_expiry=False)
                self.assertEqual(h.bundle.sinopac_connection.snapshot().fee_schedule_error, '')
                self.assertIsNone(h.engine.fee_timeline)
                self.assertFalse(h.engine.fee_schedule_unreadable)
                self.assertEqual(h.engine.fees, FeeSchedule.taiwan(discount=D('0.5'), minimum_fee=D('15'), futures_fee_per_contract=D('25')))
                self.assertEqual(h.engine.mxf_fee_per_contract, D('35'))

        # 2. Scheduled installation: malformed mirror does not stop start, verified schedule loads & repairs mirror.
        h2 = ProductionFeeHarness(self, taipei(MON, 9, 30))
        self.assertTrue(h2.save_fees(discount='0.6', minimum_fee=12, tmf=20, mxf=32).accepted)
        h2.bundle.close()
        pref_store2 = SinopacSettingsStore(h2.root).store
        pref_body2 = pref_store2.load()
        pref_body2['sinopac_fee_mirror_v1'] = {'discount': '1'}
        pref_store2.save(pref_body2)

        self.assertIsNone(SinopacSettingsStore(h2.root).load_fee_mirror())
        h2.start(set_expiry=False)
        self.assertEqual(h2.bundle.sinopac_connection.snapshot().fee_schedule_error, '')
        self.assertIsNotNone(h2.engine.fee_timeline)
        self.assertEqual(h2.engine.fees, FeeSchedule.taiwan(discount=D('0.6'), minimum_fee=D('12'), futures_fee_per_contract=D('20')))
        self.assertEqual(h2.engine.mxf_fee_per_contract, D('32'))
        repaired_mirror = SinopacSettingsStore(h2.root).load_fee_mirror()
        self.assertIsNotNone(repaired_mirror)
        self.assertEqual(
            (
                repaired_mirror.discount,
                repaired_mirror.minimum_fee,
                repaired_mirror.tmf_fee_per_contract,
                repaired_mirror.mxf_fee_per_contract,
                repaired_mirror.schedule_existed,
            ),
            (D('0.6'), D('12'), D('20'), D('32'), True),
        )

    def test_task2_d3_truncated_or_unreadable_maintenance_freezes_close_capture_and_sealing(self):
        """Standing ruling D3: truncated/unreadable stock_maintenance.json freezes close capture and sealing while it lasts."""
        for with_schedule in (False, True):
            with self.subTest(with_schedule=with_schedule):
                h = ProductionFeeHarness(self, taipei(MON, 9, 30))
                h.setup_futures_book()
                if with_schedule:
                    self.assertTrue(h.save_fees(tmf=20).accepted)
                h.seal_day(MON)
                h.confirm_next_day(TUE)
                ref = h.deploy_tmf_strategy(name='D3 Freeze', kind=HoldingKind.CUSTOM, min_days=0, max_days=5)
                h.resume_automatic()
                lot = h.open_managed_lot(ref, entry_price=D('20000'), stop_price=D('19950'))

                maint_path = h.root / 'stock_maintenance.json'
                good_bytes = maint_path.read_bytes()
                maint_path.write_text('{', encoding='utf-8')

                calls_before = h.generated_calls
                h.clock.value += timedelta(minutes=6)
                h.sdk.price = 19900
                h.refresh()
                self.assertGreater(h.generated_calls, calls_before)
                self.assertEqual(h.bundle.manual_runtime.error, '')
                self.assertTrue(h.engine.fee_schedule_unreadable)
                self.assertEqual(h.bundle.sinopac_connection.snapshot().fee_schedule_error, 'fee_schedule_invalid')
                self.assertEqual(h.bundle.sinopac_connection.settings_error, 'settings_unavailable')

                before_orders = len(h.sdk.trades)
                h.bundle.pump()
                self.assertEqual(len(h.sdk.trades), before_orders + 1)
                self.assertEqual(h.engine.state.orders[-1].plan.exit_lot_id, lot.lot_id)
                h.sdk.fill_all(D('19900'))
                h.clock.value += timedelta(seconds=2)
                h.refresh()

                session_tue = calendar_for_instrument(h.calendar, h.spec).day_session(TUE)
                h.clock.value = session_tue.closes_at
                h.refresh()
                bar_tue = LiveBar(
                    h.spec.instrument_id,
                    session_tue.opens_at,
                    session_tue.closes_at,
                    TUE,
                    'DAY',
                    D('19900'),
                    D('19900'),
                    D('19900'),
                    D('19900'),
                    10,
                    final=True,
                )
                observe_daily_closes(h.engine, (bar_tue,))
                h.clock.value = session_tue.closes_at + timedelta(seconds=2)
                h.refresh()
                observe_daily_closes(h.engine, (bar_tue,))
                self.assertEqual([q.trade_date for q in h.engine.state.daily_closing_quotes if q.trade_date == TUE], [])
                self.assertEqual([(c.trade_date, c.invalidated) for c in h.engine.state.daily_account_closes], [(MON, False)])
                self.assertNotIn('daily_close_unverified', h.engine.state.issues)

                maint_path.write_bytes(good_bytes)
                h.clock.value += timedelta(minutes=6)
                h.refresh()
                self.assertFalse(h.engine.fee_schedule_unreadable)
                self.assertEqual(h.bundle.sinopac_connection.snapshot().fee_schedule_error, '')
                self.assertEqual(h.bundle.sinopac_connection.settings_error, '')
                self.assertEqual([(c.trade_date, c.invalidated) for c in h.engine.state.daily_account_closes], [(MON, False)])
                self.assertNotIn('daily_close_unverified', h.engine.state.issues)

    def test_review5_g2_whole_file_deleted_unchanged_restart_preserves_closes_and_recovers(self):
        """G2 whole-file-deleted full lifecycle using unchanged auto-connect (set_expiry=False) per save-answer ruling."""
        h = ProductionFeeHarness(self, taipei(MON, 9, 30))
        h.setup_futures_book()
        self.assertTrue(h.save_fees(discount='0.6', minimum_fee=12, tmf=20, mxf=32).accepted)
        h.seal_day(MON)
        h.confirm_next_day(TUE)
        self.assertEqual(h.engine.fees.futures_fee_per_contract, D('20'))
        h.seal_day(TUE)

        maint_path = h.root / 'stock_maintenance.json'
        good_bytes = maint_path.read_bytes()
        h.bundle.close()
        maint_path.unlink()

        h.clock.value = taipei(WED, 9, 30)
        h.start(set_expiry=False)
        view = h.bundle.sinopac_connection.snapshot()
        self.assertEqual(view.fee_schedule_error, 'fee_schedule_invalid')
        self.assertEqual(h.bundle.sinopac_connection.settings_error, '')
        self.assertTrue(h.engine.fee_schedule_unreadable)
        self.assertIsNone(h.engine.fee_timeline)
        self.assertEqual(h.engine.fees, FeeSchedule.taiwan(discount=D('0.6'), minimum_fee=D('12'), futures_fee_per_contract=D('20')))
        self.assertEqual(h.engine.mxf_fee_per_contract, D('32'))
        self.assertEqual([(c.trade_date, c.invalidated) for c in h.engine.state.daily_account_closes], [(MON, False), (TUE, False)])
        self.assertNotIn('daily_close_unverified', h.engine.state.issues)
        self.assertFalse(maint_path.exists())

        with self.assertRaises(DomainError) as entry_err:
            h.engine.assert_automatic_maintenance()
        self.assertEqual(entry_err.exception.code, 'fee_schedule_invalid')

        session_wed = calendar_for_instrument(h.calendar, h.spec).day_session(WED)
        h.clock.value = session_wed.closes_at
        h.refresh()
        bar_wed = LiveBar(
            h.spec.instrument_id, session_wed.opens_at, session_wed.closes_at, WED, 'DAY', D('20000'), D('20000'), D('20000'), D('20000'), 10, final=True
        )
        observe_daily_closes(h.engine, (bar_wed,))
        self.assertEqual([c.trade_date for c in h.engine.state.daily_account_closes], [MON, TUE])

        h.bundle.close()
        maint_path.write_bytes(good_bytes)
        h.clock.value = taipei(WED, 9, 30)
        h.start(set_expiry=False)
        self.assertEqual(h.bundle.sinopac_connection.snapshot().fee_schedule_error, '')
        self.assertFalse(h.engine.fee_schedule_unreadable)
        self.assertIsNotNone(h.engine.fee_timeline)
        self.assertEqual(h.engine.fees.futures_fee_per_contract, D('20'))
        self.assertEqual([(c.trade_date, c.invalidated) for c in h.engine.state.daily_account_closes], [(MON, False), (TUE, False)])
        self.assertNotIn('daily_close_unverified', h.engine.state.issues)
        h.confirm_next_day(WED)
        self.assertNotIn('daily_close_unverified', h.engine.state.issues)


if __name__ == '__main__':
    unittest.main()
