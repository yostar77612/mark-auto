"""M15-B fee schedule persistence, integrity, crash-safety, concurrency and legacy rules (B5)."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import date, datetime, time, timezone
from decimal import Decimal as D
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from quantlab.trading.adapters.shioaji.sdk_facade import ShioajiSDKFacade
from quantlab.trading.application.contracts import UiAction, UiCommand
from quantlab.trading.application.fee_timeline import effective_costs_for_day, effective_fees_for_day
from quantlab.trading.application.sessions import fee_fingerprint
from quantlab.trading.application.sinopac_contracts import SinopacConnectionSettings
from quantlab.trading.domain.automatic_calendar import TAIPEI
from quantlab.trading.domain.calendar import TradingCalendar, TradingSession
from quantlab.trading.domain.validation import DomainError
from quantlab.trading.runtime.sinopac_calendar import built_in_calendar
from quantlab.trading.runtime.sinopac_connection import SinopacConnection
from quantlab.trading.runtime.stock_maintenance import (
    LedgerFeeProbe,
    StockMaintenanceSettings,
    StockMaintenanceStore,
)
from test_market_session import FakeApi, FakeSecrets


def taipei(day: date, hour: int = 10, minute: int = 0) -> datetime:
    return datetime.combine(day, time(hour, minute), tzinfo=TAIPEI).astimezone(timezone.utc)


def make_calendar(days: tuple[date, ...]) -> TradingCalendar:
    return TradingCalendar(
        'test-m15b-cal',
        'cal-v1',
        'synthetic',
        tuple(TradingSession(day, taipei(day, 9, 0), taipei(day, 13, 30)) for day in days),
    )


class FeeScheduleStorageTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.store = StockMaintenanceStore(self.root)
        self.key_ref = 'MarkAuto/v2/broker/sinopac'
        self.cal = built_in_calendar()
        self.day1 = date(2026, 11, 2)
        self.day2 = date(2026, 11, 3)
        self.day3 = date(2026, 11, 4)

    def _save(self, settings, *, today=None, probe=None, cal=None):
        return self.store.save_maintenance(
            key_ref=self.key_ref,
            expires_on=date(2027, 6, 1),
            settings=settings,
            today=today or self.day1,
            calendar=cal or self.cal,
            ledger_probe=probe or LedgerFeeProbe(loaded=True, has_activity=True, trading_day=today or self.day1),
        )

    def test_old_settings_file_migrates_only_when_every_seal_and_summary_matches(self):
        old_settings = StockMaintenanceSettings(discount=D('0.8'), minimum_fee=D('15'), tmf_fee_per_contract=D('28'), mxf_fee_per_contract=D('38'))
        self.store.save(old_settings)
        # Old file has no schedule yet: timeline is absent.
        initial = self.store.schedule_state(self.day2)
        self.assertIsNone(initial.timeline)
        self.assertEqual(initial.error_code, '')
        self.assertEqual(initial.active, old_settings)

        # Mismatched seal prevents creating the schedule and preserves the file byte-for-byte.
        before_bytes = self.store.store.path.read_bytes()
        bad_fp = fee_fingerprint(StockMaintenanceSettings(discount=D('0.5')).fees())
        good_fp = fee_fingerprint(old_settings.fees())
        probe_mismatch = LedgerFeeProbe(
            loaded=True,
            has_activity=True,
            trading_day=self.day2,
            sealed_fingerprints=((self.day1, good_fp), (date(2026, 10, 30), bad_fp)),
        )
        with self.assertRaises(DomainError) as caught:
            self._save(StockMaintenanceSettings(discount=D('0.6')), today=self.day2, probe=probe_mismatch)
        self.assertEqual(caught.exception.code, 'fee_schedule_unverified')
        self.assertEqual(self.store.store.path.read_bytes(), before_bytes)
        self.assertIsNone(self.store.schedule_state(self.day2).timeline)

        # An unloaded ledger counts as existing: the change waits for the next day, nothing is applied now.
        waiting = self._save(StockMaintenanceSettings(discount=D('0.6')), today=self.day2, probe=LedgerFeeProbe(loaded=False, has_activity=True))
        self.assertEqual(waiting.active, old_settings)
        self.assertEqual((waiting.pending.effective_day, waiting.pending.fee_discount), (self.day3, D('0.6')))
        self.store.store.path.write_bytes(before_bytes)

        # When every seal/summary equals current fees, row 1 starts at the earliest sealed trade date.
        earliest = date(2026, 10, 28)
        probe_match = LedgerFeeProbe(
            loaded=True,
            has_activity=True,
            trading_day=self.day2,
            sealed_fingerprints=((self.day1, good_fp), (earliest, good_fp)),
        )
        migrated = self._save(StockMaintenanceSettings(discount=D('0.6')), today=self.day2, probe=probe_match)
        self.assertEqual(migrated.active, old_settings)
        self.assertIsNotNone(migrated.pending)
        self.assertEqual(migrated.pending.effective_day, self.day3)
        self.assertEqual(migrated.pending.fee_discount, D('0.6'))
        self.assertIsNotNone(migrated.timeline)
        self.assertEqual(migrated.timeline.entries[0].effective_day, earliest)
        self.assertEqual(migrated.timeline.fees_for(earliest), old_settings.fees())
        self.assertIsNone(migrated.timeline.fees_for(date(2026, 10, 27)))
        self.assertEqual(migrated.timeline.fees_for(self.day3), StockMaintenanceSettings(discount=D('0.6')).fees())

    def test_multi_version_file_without_schedule_never_guesses_current_rate_as_always_in_force(self):
        v1 = StockMaintenanceSettings(discount=D('0.9'))
        v2 = StockMaintenanceSettings(discount=D('0.7'))
        self.store.save(v1)
        self.store.save(v2)
        # No schedule key, two cost versions recorded -> timeline MUST be absent.
        self.assertIsNone(self.store.schedule_state(self.day2).timeline)
        before_bytes = self.store.store.path.read_bytes()
        # With activity but no matching seals, refusing avoids assuming v2 was always in force.
        with self.assertRaises(DomainError) as caught:
            self._save(
                StockMaintenanceSettings(discount=D('0.5')),
                today=self.day2,
                probe=LedgerFeeProbe(loaded=True, has_activity=True, trading_day=self.day2, sealed_fingerprints=()),
            )
        self.assertEqual(caught.exception.code, 'fee_schedule_unverified')
        self.assertEqual(self.store.store.path.read_bytes(), before_bytes)
        # With a seal matching v1 (not current v2), still refused.
        with self.assertRaises(DomainError) as caught:
            self._save(
                StockMaintenanceSettings(discount=D('0.5')),
                today=self.day2,
                probe=LedgerFeeProbe(loaded=True, has_activity=True, trading_day=self.day2, sealed_fingerprints=((self.day1, fee_fingerprint(v1.fees())),)),
            )
        self.assertEqual(caught.exception.code, 'fee_schedule_unverified')
        self.assertEqual(self.store.store.path.read_bytes(), before_bytes)
        # Only when all seals match current v2 does Rule 8 allow seeding from earliest sealed date.
        ok = self._save(
            StockMaintenanceSettings(discount=D('0.5')),
            today=self.day2,
            probe=LedgerFeeProbe(loaded=True, has_activity=True, trading_day=self.day2, sealed_fingerprints=((self.day1, fee_fingerprint(v2.fees())),)),
        )
        self.assertEqual(ok.timeline.entries[0].effective_day, self.day1)
        self.assertEqual(ok.pending.effective_day, self.day3)

    def test_damaged_edited_reordered_or_missing_schedule_is_refused_and_file_preserved(self):
        self._save(StockMaintenanceSettings(discount=D('0.8')), today=self.day1, probe=LedgerFeeProbe(loaded=True, has_activity=False))
        self._save(StockMaintenanceSettings(discount=D('0.6')), today=self.day1)
        valid_body = self.store.store.load()

        def corrupt_cases():
            # 1. Schedule removed while head remains.
            b1 = json.loads(json.dumps(valid_body))
            del b1['cost_schedule_v1']
            yield 'missing_schedule_key', b1
            # 2. Head removed while schedule remains.
            b2 = json.loads(json.dumps(valid_body))
            del b2['cost_schedule_head_v1']
            yield 'missing_head', b2
            # 3. Empty schedule list.
            b3 = json.loads(json.dumps(valid_body))
            b3['cost_schedule_v1'] = []
            yield 'empty_schedule', b3
            # 4. Edited discount value in row 1.
            b4 = json.loads(json.dumps(valid_body))
            b4['cost_schedule_v1'][0]['discount'] = '0.5'
            yield 'edited_discount', b4
            # 5. Edited MXF value in row 2.
            b5 = json.loads(json.dumps(valid_body))
            b5['cost_schedule_v1'][1]['mxf_fee_per_contract'] = '99'
            yield 'edited_mxf', b5
            # 6. Reordered rows.
            b6 = json.loads(json.dumps(valid_body))
            b6['cost_schedule_v1'] = list(reversed(b6['cost_schedule_v1']))
            yield 'reordered_rows', b6
            # 7. Truncated last row.
            b7 = json.loads(json.dumps(valid_body))
            b7['cost_schedule_v1'] = b7['cost_schedule_v1'][:1]
            yield 'truncated_tail', b7
            # 8. Edited cost_inputs_v1 disagrees with schedule.
            b8 = json.loads(json.dumps(valid_body))
            b8['cost_inputs_v1']['discount'] = '0.4'
            yield 'edited_cost_inputs', b8

        for label, mutated in corrupt_cases():
            with self.subTest(case=label):
                self.store.store.save(mutated)
                raw_before = self.store.store.path.read_bytes()
                state = self.store.schedule_state(self.day2)
                self.assertIsNone(state.timeline)
                self.assertEqual(state.error_code, 'fee_schedule_invalid')
                with self.assertRaises(DomainError) as caught:
                    self._save(StockMaintenanceSettings(discount=D('0.5')), today=self.day2)
                self.assertEqual(caught.exception.code, 'fee_schedule_invalid')
                with self.assertRaises(DomainError) as caught_cancel:
                    self.store.cancel_pending_fee(today=self.day1)
                self.assertEqual(caught_cancel.exception.code, 'fee_schedule_invalid')
                self.assertEqual(self.store.store.path.read_bytes(), raw_before)

    def test_no_calendar_coverage_for_next_trading_day_refuses_save(self):
        short_cal = make_calendar((self.day1,))
        before_exists = self.store.store.path.exists()
        with self.assertRaises(DomainError) as caught:
            self._save(StockMaintenanceSettings(discount=D('0.5')), today=self.day1, cal=short_cal)
        self.assertEqual(caught.exception.code, 'fee_calendar_coverage_missing')
        self.assertEqual(self.store.store.path.exists(), before_exists)

    def test_mxf_only_stock_only_and_same_version_different_values(self):
        # Initial immediate setup on empty workspace.
        base = StockMaintenanceSettings(discount=D('1'), minimum_fee=D('20'), tmf_fee_per_contract=D('30'), mxf_fee_per_contract=D('40'))
        self._save(base, today=self.day1, probe=LedgerFeeProbe(loaded=True, has_activity=False))
        # MXF-only change on Day 1 -> pending Day 2; FeeSchedule version & fingerprint stay identical while MXF changes!
        mxf_only = replace(base, mxf_fee_per_contract=D('45'))
        snap = self._save(mxf_only, today=self.day1)
        self.assertEqual(snap.active.mxf_fee_per_contract, D('40'))
        self.assertEqual(snap.pending.effective_day, self.day2)
        self.assertEqual(snap.pending.mxf_fee_per_contract, D('45'))
        self.assertEqual(snap.pending.fee_version, base.fees().version)
        self.assertEqual(fee_fingerprint(mxf_only.fees()), fee_fingerprint(base.fees()))
        day2_snap = self.store.schedule_state(self.day2)
        self.assertEqual(day2_snap.active.mxf_fee_per_contract, D('45'))
        self.assertTrue(day2_snap.rate_changed_today)
        self.assertEqual(day2_snap.timeline.mxf_fee_for(self.day1), D('40'))
        self.assertEqual(day2_snap.timeline.mxf_fee_for(self.day2), D('45'))

        # Stock-only change (discount + minimum fee) on Day 2 -> pending Day 3; TMF & MXF stay unchanged.
        stock_only = replace(mxf_only, discount=D('0.5'), minimum_fee=D('10'))
        snap2 = self._save(stock_only, today=self.day2)
        self.assertEqual(snap2.active.discount, D('1'))
        self.assertEqual(snap2.pending.effective_day, self.day3)
        self.assertEqual(snap2.pending.fee_discount, D('0.5'))
        self.assertEqual(snap2.pending.minimum_fee, D('10'))
        self.assertEqual(snap2.pending.tmf_fee_per_contract, D('30'))
        self.assertEqual(snap2.pending.mxf_fee_per_contract, D('45'))

        # Same version text but different fee values in engine -> timeline consistency rejects and falls back to current!
        timeline = self.store.schedule_state(self.day3).timeline
        tampered_same_version = replace(stock_only.fees(), minimum_fee=D('99'))
        self.assertEqual(tampered_same_version.version, stock_only.fees().version)
        self.assertNotEqual(fee_fingerprint(tampered_same_version), fee_fingerprint(stock_only.fees()))
        fake_engine = SimpleNamespace(
            fees=tampered_same_version,
            mxf_fee_per_contract=D('45'),
            fee_timeline=timeline,
            state=SimpleNamespace(trading_day=self.day3),
            clock=SimpleNamespace(now=lambda: taipei(self.day3, 10, 0)),
        )
        # Because engine.fees disagrees with timeline on day3 (same version, different values),
        # querying day1 falls back to tampered_same_version instead of validating with day1's rate!
        self.assertEqual(effective_fees_for_day(fake_engine, self.day1), tampered_same_version)
        # Legitimate engine.fees on day3 resolves day1 to base and day2 to mxf_only.
        good_engine = SimpleNamespace(**(vars(fake_engine) | {'fees': stock_only.fees()}))
        self.assertEqual(effective_costs_for_day(good_engine, self.day1), (base.fees(), D('40')))
        self.assertEqual(effective_costs_for_day(good_engine, self.day2), (mxf_only.fees(), D('45')))
        self.assertEqual(effective_costs_for_day(good_engine, self.day3), (stock_only.fees(), D('45')))

    def test_two_concurrent_writers_preserve_valid_append_only_chain(self):
        self._save(StockMaintenanceSettings(discount=D('1')), today=self.day1, probe=LedgerFeeProbe(loaded=True, has_activity=False))

        def write_discount(value: str):
            writer = StockMaintenanceStore(self.root)
            return writer.save_maintenance(
                key_ref=self.key_ref,
                expires_on=date(2027, 6, 1),
                settings=StockMaintenanceSettings(discount=D(value)),
                today=self.day1,
                calendar=self.cal,
                ledger_probe=LedgerFeeProbe(loaded=True, has_activity=True, trading_day=self.day1),
            )

        discounts = ('0.9', '0.8', '0.7', '0.6', '0.5', '0.4')
        with ThreadPoolExecutor(max_workers=6) as pool:
            futures = [pool.submit(write_discount, d) for d in discounts]
            results = [f.result() for f in futures]
        self.assertEqual(len(results), len(discounts))
        final = self.store.schedule_state(self.day1)
        self.assertEqual(final.error_code, '')
        self.assertIsNotNone(final.timeline)
        self.assertEqual(len(final.timeline.entries), 1 + len(discounts))
        self.assertEqual(final.active.discount, D('1'))
        self.assertIn(str(final.pending.fee_discount), discounts)
        self.assertEqual(final.pending.effective_day, self.day2)


class FeeCrashAndTwoFileAuthorityTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.api, self.secrets = FakeApi(), FakeSecrets()
        self.account = SimpleNamespace(account_type='S', broker_id='9A95', account_id='1234567', signed=True, person_id='PRIVATE_PERSON')
        self.api.list_accounts = lambda: [self.account]
        self.api.list_positions = lambda **kw: []
        module = SimpleNamespace(__version__='1.7.9', QuoteType=lambda value: value, QuoteVersion=lambda value: value, Unit=lambda value: value)
        self.factory = lambda env: ShioajiSDKFacade(self.api, module, environment=env)
        self.clock = SimpleNamespace(now=lambda: taipei(date(2026, 11, 2), 10, 0))

    def _owner(self, *, reader=None):
        owner = SinopacConnection(self.root, factory=self.factory, secrets=self.secrets, clock=self.clock, ledger_state_reader=reader)
        self.addCleanup(owner.close)
        return owner

    def _cmd(self, owner, settings, *, cancel=False):
        view = owner.snapshot()
        return UiCommand(
            UiAction.SAVE_AND_CONNECT_SINOPAC,
            0,
            sinopac_settings=settings,
            connection_revision=view.revision,
            connection_generation=view.generation,
            cancel_pending_fees=cancel,
        )

    def test_crash_between_two_settings_files_overwrites_display_preferences_from_authority(self):
        owner = self._owner()
        # First save on empty workspace -> immediate.
        first = SinopacConnectionSettings(fee_discount=D('0.8'), minimum_fee=D('18'), tmf_fee_per_contract=D('28'), mxf_fee_per_contract=D('42'))
        r1 = owner.execute(self._cmd(owner, first))
        self.assertTrue(r1.accepted)
        owner.worker.join(2)

        # Simulate crash RIGHT AFTER stock_maintenance.json atomic replace, BEFORE settings.json save!
        second = SinopacConnectionSettings(fee_discount=D('0.5'), minimum_fee=D('10'), tmf_fee_per_contract=D('25'), mxf_fee_per_contract=D('36'))
        with patch.object(owner.preferences, 'save', side_effect=OSError('simulated power loss between files')):
            with self.assertRaises(OSError):
                owner.execute(self._cmd(owner, second))

        # settings.json still shows stale 0.8 while stock_maintenance.json atomically committed 0.5.
        stale_pref, _ = owner.preferences.load()
        self.assertEqual(stale_pref.fee_discount, D('0.8'))

        # After restart, stock_maintenance.json is the single authority and overwrites settings.json.
        restarted = self._owner()
        view = restarted.snapshot()
        self.assertEqual(view.settings.fee_discount, D('0.5'))
        self.assertEqual(view.settings.minimum_fee, D('10'))
        self.assertEqual(view.settings.tmf_fee_per_contract, D('25'))
        self.assertEqual(view.settings.mxf_fee_per_contract, D('36'))
        synced_pref, _ = restarted.preferences.load()
        self.assertEqual(synced_pref.fee_discount, D('0.5'))

    def test_crash_before_atomic_replace_preserves_prior_state_and_refuses_cleanly(self):
        owner = self._owner()
        first = SinopacConnectionSettings(fee_discount=D('0.8'), minimum_fee=D('18'), tmf_fee_per_contract=D('28'), mxf_fee_per_contract=D('42'))
        self.assertTrue(owner.execute(self._cmd(owner, first)).accepted)
        owner.worker.join(2)
        before_maint = owner.maintenance.store.path.read_bytes()
        before_pref = owner.preferences.store.path.read_bytes()

        second = SinopacConnectionSettings(fee_discount=D('0.4'), minimum_fee=D('12'), tmf_fee_per_contract=D('22'), mxf_fee_per_contract=D('35'))
        with patch('quantlab.research_core.adapters.settings_store.atomic_write', side_effect=OSError('disk full before replace')):
            receipt = owner.execute(self._cmd(owner, second))
        self.assertFalse(receipt.accepted)
        self.assertEqual(receipt.code, 'settings_unavailable')
        self.assertEqual(owner.maintenance.store.path.read_bytes(), before_maint)
        self.assertEqual(owner.preferences.store.path.read_bytes(), before_pref)

        restarted = self._owner()
        self.assertEqual(restarted.snapshot().settings.fee_discount, D('0.8'))

    def test_unloaded_ledger_file_on_disk_forces_pending_not_immediate(self):
        owner = self._owner()
        first = SinopacConnectionSettings(fee_discount=D('0.9'))
        self.assertTrue(owner.execute(self._cmd(owner, first)).accepted)
        owner.worker.join(2)
        owner.close()

        # Ledger file now exists on disk, engine is not loaded -> Ruling 7: treat as existing -> pending!
        (self.root / 'manual-trading-v2.sqlite').write_bytes(b'placeholder-unloaded-ledger')
        restarted = self._owner()
        second = SinopacConnectionSettings(fee_discount=D('0.5'))
        receipt = restarted.execute(self._cmd(restarted, second))
        self.assertTrue(receipt.accepted)
        restarted.worker.join(2)
        view = restarted.snapshot()
        self.assertEqual(view.settings.fee_discount, D('0.9'))
        self.assertIsNotNone(view.pending_fees)
        self.assertEqual(view.pending_fees.effective_day, date(2026, 11, 3))
        self.assertEqual(view.pending_fees.fee_discount, D('0.5'))

        # Cancel pending without disconnecting.
        cancel = restarted.execute(self._cmd(restarted, view.settings, cancel=True))
        self.assertTrue(cancel.accepted)
        self.assertEqual(cancel.code, 'completed')
        after = restarted.snapshot()
        self.assertEqual(after.phase, 'CONNECTED')
        self.assertIsNone(after.pending_fees)
        self.assertEqual(after.settings.fee_discount, D('0.9'))

    def test_connection_reconnect_with_active_fees_preserves_pending_fee_change(self):
        owner = self._owner()
        first = SinopacConnectionSettings(fee_discount=D('0.9'))
        self.assertTrue(owner.execute(self._cmd(owner, first)).accepted)
        owner.worker.join(2)
        owner.close()
        (self.root / 'manual-trading-v2.sqlite').write_bytes(b'placeholder-unloaded-ledger')

        restarted = self._owner()
        self.assertTrue(restarted.execute(self._cmd(restarted, SinopacConnectionSettings(fee_discount=D('0.5')))).accepted)
        restarted.worker.join(2)
        self.assertEqual(restarted.snapshot().pending_fees.fee_discount, D('0.5'))

        # Reconnect / update key expiry using current active settings -> MUST preserve pending 0.5!
        active_with_new_expiry = replace(restarted.snapshot().settings, api_key_expires_on=date(2027, 9, 1))
        self.assertTrue(restarted.execute(self._cmd(restarted, active_with_new_expiry)).accepted)
        restarted.worker.join(2)
        view = restarted.snapshot()
        self.assertEqual(view.settings.fee_discount, D('0.9'))
        self.assertIsNotNone(view.pending_fees)
        self.assertEqual(view.pending_fees.fee_discount, D('0.5'))
        self.assertEqual(view.pending_fees.effective_day, date(2026, 11, 3))


if __name__ == '__main__':
    unittest.main()
