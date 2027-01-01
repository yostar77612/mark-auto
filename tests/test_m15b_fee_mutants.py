"""M15-B mutant-killing verification: proves the three required fee mutants are caught."""

from dataclasses import replace
from datetime import date
from decimal import Decimal as D
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from quantlab.trading.application import daily_closes, fee_timeline
from quantlab.trading.application.registry import initialize
from quantlab.trading.application.sessions import fee_fingerprint
from quantlab.trading.domain.validation import DomainError
from quantlab.trading.runtime.sinopac_calendar import built_in_calendar
from quantlab.trading.runtime.stock_maintenance import LedgerFeeProbe, StockMaintenanceSettings, StockMaintenanceStore
from test_m15b_fee_lifecycle import FeeHarness, taipei


class M15bFeeMutantTests(unittest.TestCase):
    def setUp(self):
        initialize()

    def test_mutant_1_judging_old_seal_with_current_fees_is_caught(self):
        """Mutant: effective_fees_for_day ignores the timeline and returns current engine.fees."""
        day1 = date(2026, 11, 2)
        day2 = date(2026, 11, 3)

        def scenario():
            h = FeeHarness(self, taipei(day1, 9, 30))
            h.enable_book_and_strategy()
            h.save_fees(tmf=22)
            h.seal_day(day1)
            h.confirm_next_day(day2)
            self.assertEqual(h.engine.fees.futures_fee_per_contract, D('22'))
            self.assertNotIn('daily_close_unverified', h.engine.state.issues)
            self.assertFalse(h.engine.state.daily_account_closes[0].invalidated)

        # Control: real implementation passes.
        scenario()

        # Mutant: always judge seals with current fees instead of trade-date fees -> MUST FAIL!
        def mutant_effective(engine, trade_date):
            return engine.fees

        with (
            patch.object(daily_closes, 'effective_fees_for_day', side_effect=mutant_effective),
            patch.object(fee_timeline, 'effective_fees_for_day', side_effect=mutant_effective),
        ):
            with self.assertRaises((AssertionError, DomainError)):
                scenario()

    def test_mutant_2_effective_today_instead_of_next_trading_day_is_caught(self):
        """Mutant: saving a fee change makes it take effect today instead of next trading day."""
        day1 = date(2026, 11, 2)
        day2 = date(2026, 11, 3)

        def assert_waits_for_next_trading_day(store: StockMaintenanceStore):
            probe = LedgerFeeProbe(loaded=True, has_activity=True, trading_day=day1)
            snap = store.save_maintenance(
                key_ref='MarkAuto/v2/broker/sinopac',
                expires_on=date(2027, 6, 1),
                settings=StockMaintenanceSettings(tmf_fee_per_contract=D('22')),
                today=day1,
                calendar=built_in_calendar(),
                ledger_probe=probe,
            )
            self.assertEqual(snap.active.tmf_fee_per_contract, D('30'))
            self.assertIsNotNone(snap.pending)
            self.assertEqual(snap.pending.effective_day, day2)

        # Control: real implementation passes.
        with TemporaryDirectory() as root:
            store = StockMaintenanceStore(Path(root))
            assert_waits_for_next_trading_day(store)

        # Mutant: treat active ledger as immediate (effective today instead of next trading day) -> MUST FAIL!
        with TemporaryDirectory() as root:
            store = StockMaintenanceStore(Path(root))
            original = store.save_maintenance

            def mutant_effective_today(**kwargs):
                kwargs['ledger_probe'] = replace(kwargs['ledger_probe'], has_activity=False)
                return original(**kwargs)

            with patch.object(store, 'save_maintenance', side_effect=mutant_effective_today):
                with self.assertRaises(AssertionError):
                    assert_waits_for_next_trading_day(store)

    def test_mutant_3_guessing_when_schedule_is_missing_is_caught(self):
        """Mutant: missing schedule on multi-version settings silently fabricates a timeline."""
        day1 = date(2026, 11, 2)
        day2 = date(2026, 11, 3)

        def check_missing_schedule_does_not_guess(store: StockMaintenanceStore):
            v1 = StockMaintenanceSettings(discount=D('0.9'))
            v2 = StockMaintenanceSettings(discount=D('0.7'))
            store.save(v1)
            store.save(v2)
            state = store.schedule_state(day2)
            self.assertIsNone(state.timeline)
            # An old seal from v1 must NOT be excused when schedule is missing; save must be refused.
            with self.assertRaises(DomainError) as caught:
                store.save_maintenance(
                    key_ref='MarkAuto/v2/broker/sinopac',
                    expires_on=date(2027, 6, 1),
                    settings=StockMaintenanceSettings(discount=D('0.5')),
                    today=day2,
                    calendar=built_in_calendar(),
                    ledger_probe=LedgerFeeProbe(
                        loaded=True,
                        has_activity=True,
                        trading_day=day2,
                        sealed_fingerprints=((day1, fee_fingerprint(v1.fees())),),
                    ),
                )
            self.assertEqual(caught.exception.code, 'fee_schedule_unverified')

        # Control: real implementation passes.
        with TemporaryDirectory() as root:
            check_missing_schedule_does_not_guess(StockMaintenanceStore(Path(root)))

        # Mutant: fabricate a timeline from current fees when schedule is missing -> MUST FAIL!
        with TemporaryDirectory() as root:
            store = StockMaintenanceStore(Path(root))
            original_state = store.schedule_state

            def mutant_guess(as_of=None):
                res = original_state(as_of)
                if res.timeline is None:
                    from quantlab.trading.application.fee_timeline import FeeTimeline, FeeTimelineEntry

                    cur = res.active
                    fees = cur.fees()
                    guessed = FeeTimeline(
                        (
                            FeeTimelineEntry(
                                1,
                                'SET',
                                date(2026, 1, 1),
                                as_of or day2,
                                cur.discount,
                                cur.minimum_fee,
                                cur.tmf_fee_per_contract,
                                cur.slippage_ticks,
                                cur.mxf_fee_per_contract,
                                fees.version,
                                fee_fingerprint(fees),
                            ),
                        )
                    )
                    return replace(res, timeline=guessed)
                return res

            with patch.object(store, 'schedule_state', side_effect=mutant_guess):
                with self.assertRaises(AssertionError):
                    check_missing_schedule_does_not_guess(store)


if __name__ == '__main__':
    unittest.main()
