"""Unchanged broker settings must work with both settings files read-only."""

from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal as D
from pathlib import Path
import shutil
from tempfile import gettempdir
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import uuid4

from quantlab.trading.application.contracts import UiAction, UiCommand
from quantlab.trading.application.registry import initialize
from quantlab.trading.domain.models import HoldingKind
from quantlab.trading.domain.validation import DomainError
from quantlab.trading.runtime.sinopac_connection import SinopacConnection
import test_m15b_fee_generated_resources as production
from test_m15b_fee_review5_rulings import _disconnect


class ConnectOnlyTests(unittest.TestCase):
    def setUp(self):
        initialize()

    def _fixture(self):
        # Inherit the runner's directory permissions for SQLite on restricted Windows accounts.
        root = Path(gettempdir()) / ('fee-' + uuid4().hex)
        root.mkdir()
        workspace = SimpleNamespace(name=str(root), cleanup=lambda: shutil.rmtree(root))
        with patch.object(production, 'TemporaryDirectory', return_value=workspace):
            return production.ProductionFeeHarness(self, production.taipei(production.MON, 9, 30))

    def _connect(self, h):
        owner = h.bundle.sinopac_connection
        view = owner.snapshot()
        mirror = owner.preferences.store.load()['sinopac_fee_mirror_v1']
        with patch.object(owner.maintenance.store, 'save', side_effect=AssertionError('maintenance write')) as maintenance:
            receipt = h._exec_sinopac(view.settings)
            self.assertTrue(receipt.accepted, receipt)
            self.assertEqual(receipt.code, 'connection_pending')
            after = owner.snapshot()
            self.assertEqual(after.phase, 'CONNECTED', after.error_code)
            self.assertGreater(after.revision, view.revision)
            self.assertNotEqual(after.generation, view.generation)
            self.assertEqual(owner.selected, (h.alias,))
            self.assertTrue(owner.query_ready)
            self.assertEqual(after.pending_fees, view.pending_fees)
            self.assertEqual(after.fee_schedule_error, view.fee_schedule_error)
            maintenance.assert_not_called()
        saved = owner.preferences.store.load()
        self.assertEqual(saved['sinopac_fee_mirror_v1'], mirror)
        self.assertEqual(
            saved['sinopac_connection_v1'],
            {
                'environment': view.settings.environment.value,
                'key_ref': view.settings.key_ref,
                'certificate_path': view.settings.certificate_path,
                'certificate_secret_ref': view.settings.certificate_secret_ref,
                'fee_discount': str(view.settings.fee_discount),
                'selected': [h.alias],
            },
        )
        return after

    def test_read_only_restart_and_reconnect_still_protect_the_held_lot(self):
        for damage in ('intact', 'truncated', 'cost_inputs_v1', 'cost_versions_v1', 'deleted'):
            for restart in (False, True):
                with self.subTest(damage=damage, restart=restart):
                    h = self._fixture()
                    h.setup_futures_book()
                    self.assertTrue(h.save_fees(discount='0.6', minimum_fee=12, tmf=20, mxf=32).accepted)
                    ref = h.deploy_tmf_strategy(name='Read only', kind=HoldingKind.CUSTOM, min_days=0, max_days=5)
                    h.resume_automatic()
                    lot = h.open_managed_lot(ref, entry_price=D('20000'), stop_price=D('19950'))
                    owner = h.bundle.sinopac_connection
                    store = owner.maintenance.store
                    previous = owner.snapshot()
                    self.assertIsNotNone(previous.pending_fees)
                    if restart:
                        h.bundle.close()
                    else:
                        _disconnect(h)
                    if damage == 'deleted':
                        store.path.unlink()
                    elif damage == 'truncated':
                        store.path.write_text('{', encoding='utf-8')
                    elif damage != 'intact':
                        store.save({**store.load(), damage: []})
                    h.clock.value += timedelta(seconds=10)
                    if restart:
                        owner = h.start_unconnected()
                        self.assertGreater(owner.snapshot().revision, previous.revision)
                    view = self._connect(h)
                    self.assertEqual(view.fee_schedule_error, '' if damage == 'intact' else 'fee_schedule_invalid')
                    if damage == 'deleted':
                        self.assertFalse(store.path.exists())
                        if not restart:
                            self.assertEqual(view.settings.api_key_expires_on, date(2027, 12, 31))
                            clear = h._exec_sinopac(replace(view.settings, api_key_expires_on=None))
                            self.assertFalse(clear.accepted)
                            self.assertEqual(clear.code, 'fee_schedule_invalid')
                            self.assertFalse(store.path.exists())
                    calls = h.generated_calls
                    h.clock.value += timedelta(minutes=6)
                    h.sdk.price = 19900
                    h.refresh()
                    self.assertGreater(h.generated_calls, calls)
                    before = len(h.sdk.trades)
                    h.bundle.pump()
                    self.assertEqual(len(h.sdk.trades), before + 1)
                    self.assertTrue(h.engine.state.orders[-1].plan.reduce_only)
                    self.assertEqual(h.engine.state.orders[-1].plan.exit_lot_id, lot.lot_id)
                    h.sdk.fill_all(D('19900'))
                    h.clock.value += timedelta(seconds=2)
                    h.refresh()
                    self.assertEqual(h.sdk.list_positions(), [])
                    self.assertEqual(sum(row.quantity for row in h.engine.state.positions), 0)

    def test_each_edited_field_requires_a_successful_write(self):
        h = self._fixture()
        owner = h.bundle.sinopac_connection
        view = owner.snapshot()
        original = owner.maintenance.store.path.read_bytes()
        for field, value in (
            ('fee_discount', D('0.55')),
            ('minimum_fee', D('15')),
            ('tmf_fee_per_contract', D('21')),
            ('mxf_fee_per_contract', D('33')),
            ('api_key_expires_on', date(2028, 1, 1)),
        ):
            with self.subTest(field=field), patch('quantlab.research_core.adapters.settings_store.atomic_write', side_effect=OSError('read-only')):
                receipt = h._exec_sinopac(replace(view.settings, **{field: value}))
                self.assertFalse(receipt.accepted)
                self.assertEqual(receipt.code, 'settings_unavailable')
                self.assertEqual(owner.snapshot().generation, view.generation)
                self.assertEqual(owner.maintenance.store.path.read_bytes(), original)

    def test_invalid_expiry_keeps_the_shown_date_and_saving_writes_it_back(self):
        h = self._fixture()
        self.assertTrue(h.save_fees(tmf=24).accepted)
        owner = h.bundle.sinopac_connection
        store = owner.maintenance.store
        original = owner.snapshot().settings
        body = store.load()
        body['key_expiry_dates_v1'][original.key_ref] = 'invalid'
        store.save(body)
        revision = owner._view.revision
        shown = owner.snapshot()
        self.assertEqual(shown.settings, original)
        self.assertEqual(shown.revision, revision)
        self.assertEqual(shown.fee_schedule_error, '')
        self.assertEqual(owner.settings_error, 'validation_failed')
        self.assertTrue(h._exec_sinopac(shown.settings).accepted)
        self.assertEqual(owner.snapshot().phase, 'CONNECTED')
        self.assertEqual(owner.settings_error, '')
        body['key_expiry_dates_v1'][original.key_ref] = original.api_key_expires_on.isoformat()
        self.assertEqual(store.load(), body)

    def test_a_date_field_left_blank_never_erases_the_saved_date(self):
        h = self._fixture()
        self.assertTrue(h.save_fees(tmf=24).accepted)
        owner = h.bundle.sinopac_connection
        original = owner.snapshot().settings
        for saved in ('invalid', original.api_key_expires_on.isoformat()):
            with self.subTest(saved=saved):
                owner = h.bundle.sinopac_connection
                store = owner.maintenance.store
                body = store.load()
                body['key_expiry_dates_v1'][original.key_ref] = 'invalid'
                store.save(body)
                h.bundle.close()
                owner = h.start_unconnected()
                store = owner.maintenance.store
                view = owner.snapshot()
                self.assertIsNone(view.settings.api_key_expires_on)
                body = store.load()
                body['key_expiry_dates_v1'][original.key_ref] = saved
                store.save(body)
                self.assertTrue(h._exec_sinopac(view.settings).accepted)
                fee = view.settings.tmf_fee_per_contract + D('1')
                self.assertTrue(h._exec_sinopac(replace(owner.snapshot().settings, tmf_fee_per_contract=fee)).accepted)
                self.assertEqual(store.load()['key_expiry_dates_v1'][original.key_ref], saved)

    def test_a_refused_maintenance_write_is_never_reported_as_saved(self):
        h = self._fixture()
        owner = h.bundle.sinopac_connection
        view = owner.snapshot()
        original = owner.maintenance.store.path.read_bytes()
        with patch.object(owner.maintenance.store, 'save', side_effect=DomainError('settings_unavailable', 'fixture')):
            receipt = h._exec_sinopac(replace(view.settings, tmf_fee_per_contract=D('21')))
        self.assertFalse(receipt.accepted, receipt)
        self.assertEqual(receipt.code, 'settings_unavailable')
        self.assertEqual(owner.snapshot().generation, view.generation)
        self.assertEqual(owner.maintenance.store.path.read_bytes(), original)

    def test_initial_default_login_records_discovered_accounts_without_selecting_any(self):
        h = self._fixture()
        factory = h.bundle.sinopac_connection.factory
        h.bundle.close()
        root = h.root / 'fresh'
        root.mkdir()
        owner = SinopacConnection(root, factory=factory, secrets=h.secrets, clock=h.clock)
        self.addCleanup(owner.close)

        initial = owner.snapshot()
        command = UiCommand(
            UiAction.SAVE_AND_CONNECT_SINOPAC,
            0,
            connection_revision=initial.revision,
            connection_generation=initial.generation,
            sinopac_settings=initial.settings,
        )
        receipt = owner.execute(command)
        self.assertTrue(receipt.accepted, receipt)
        owner.worker.join(3)
        self.assertFalse(owner.worker.is_alive())
        view = owner.snapshot()
        self.assertEqual(view.phase, 'CONNECTED')
        self.assertFalse(owner.maintenance.store.path.exists())
        self.assertTrue(view.accounts)
        self.assertEqual(
            [(row['alias'], row['label'], row['market']) for row in owner.preferences.known_accounts()],
            [(account.alias, account.label, account.market.value) for account in view.accounts],
        )
        self.assertFalse(any(account.selected for account in view.accounts))
        self.assertEqual(owner.selected, ())
        self.assertFalse(owner.query_ready)
        self.assertEqual(owner.preferences.store.load()['sinopac_connection_v1']['selected'], [])
        self.assertEqual(owner.preferences.load(), (initial.settings, ()))

    def test_damaged_file_refuses_actual_changes_and_preserves_evidence(self):
        for key, error in (
            ('truncated', 'settings_unavailable'),
            ('cost_inputs_v1', 'fee_schedule_invalid'),
            ('cost_versions_v1', 'fee_schedule_invalid'),
            ('key_expiry_dates_v1', 'validation_failed'),
            ('deleted', 'fee_schedule_invalid'),
        ):
            with self.subTest(damage=key):
                h = self._fixture()
                self.assertTrue(h.save_fees(tmf=24).accepted)
                owner = h.bundle.sinopac_connection
                store = owner.maintenance.store
                if key == 'truncated':
                    store.path.write_text('{', encoding='utf-8')
                elif key == 'deleted':
                    store.path.unlink()
                else:
                    store.save({**store.load(), key: []})
                raw = store.path.read_bytes() if store.path.exists() else None
                view = self._connect(h)
                for edit in (dict(minimum_fee=D('11')), dict(api_key_expires_on=date(2028, 1, 1))):
                    response = h._exec_sinopac(replace(view.settings, **edit))
                    self.assertFalse(response.accepted, response)
                    self.assertEqual(response.code, error)
                    self.assertEqual(owner.snapshot().generation, view.generation)
                    self.assertEqual(store.path.read_bytes() if store.path.exists() else None, raw)
