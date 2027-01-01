"""Second independent review: attacks on the D1-D9 fixes. Every test prints what happened and asserts what the spec requires."""

from datetime import date
import unittest

from quantlab.trading.application.registry import initialize
from test_m15b_fee_lifecycle import FeeHarness, taipei

MON, TUE, WED, THU = date(2026, 11, 2), date(2026, 11, 3), date(2026, 11, 4), date(2026, 11, 5)
NEXT_THU = date(2026, 11, 12)


def show(tag, h):
    s = h.engine.state
    view = h.bundle.sinopac_connection.snapshot()
    body = h.bundle.sinopac_connection.maintenance.store.load()
    print(
        tag,
        'engine tmf',
        h.engine.fees.futures_fee_per_contract,
        'pending',
        view.pending_fees and (str(view.pending_fees.tmf_fee_per_contract), view.pending_fees.effective_day.isoformat()),
        'inputs',
        body['cost_inputs_v1']['tmf_fee_per_contract'],
        'err',
        view.fee_schedule_error,
        'closes',
        [(r.trade_date.isoformat(), r.invalidated) for r in s.daily_account_closes],
        'issues',
        s.issues,
    )


class R2Attack(unittest.TestCase):
    def setUp(self):
        initialize()

    def _pending_with_monday_seal(self):
        h = FeeHarness(self, taipei(MON, 10, 0))
        h.enable_book_and_strategy()
        self.assertTrue(h.save_fees(tmf=20).accepted)  # pending for Tuesday
        h.seal_day(MON)  # sealed under the old rate
        return h

    def test_a1_clock_glitch_forward_then_corrected(self):
        h = self._pending_with_monday_seal()
        old = h.engine.fees.futures_fee_per_contract
        h.clock.value = taipei(NEXT_THU, 10, 0)  # wrong PC clock, one screen refresh of the connection state
        h.bundle.sinopac_connection.snapshot()
        h.clock.value = taipei(MON, 15, 0)  # corrected
        h.refresh(emit_quote=False)
        show('A1 after correction', h)
        h.start()
        show('A1 after restart', h)
        self.assertEqual(h.engine.fees.futures_fee_per_contract, old, 'new rate in force before its effective day')
        self.assertNotIn('daily_close_unverified', h.engine.state.issues)

    def test_a2_clock_rollback_after_activation(self):
        h = self._pending_with_monday_seal()
        h.confirm_next_day(TUE)
        h.seal_day(TUE)
        show('A2 before rollback', h)
        h.clock.value = taipei(MON, 15, 0)  # PC clock set back one day
        h.start()
        show('A2 restart with earlier clock', h)
        h.clock.value = taipei(WED, 9, 30)  # corrected again
        h.start()
        show('A2 restart after correction', h)
        self.assertNotIn('daily_close_unverified', h.engine.state.issues)

    def test_a3_tampered_inputs_equal_to_pending_values(self):
        h = self._pending_with_monday_seal()
        store = h.bundle.sinopac_connection.maintenance.store
        body = store.load()
        body['cost_inputs_v1'] = dict(body['cost_inputs_v1'], tmf_fee_per_contract='20')
        store.save(body)
        h.clock.value = taipei(MON, 15, 0)
        h.start()
        show('A3 tampered, restart same day', h)
        # Reported as damage and nothing is judged. With no record to prove a rate, the recorded field is all there is
        # to connect with, so that stops and exits can still run; new entries wait.
        self.assertEqual(h.bundle.sinopac_connection.fee_schedule_error, 'fee_schedule_invalid')
        self.assertEqual([row.invalidated for row in h.engine.state.daily_account_closes], [False])
        self.assertNotIn('daily_close_unverified', h.engine.state.issues)

    def test_a4_record_lost_while_closed_then_repaired(self):
        h = self._pending_with_monday_seal()
        h.bundle.close()
        store = h.bundle.sinopac_connection.maintenance.store
        good = store.load()
        broken = dict(good)
        del broken['cost_schedule_head_v1']
        store.save(broken)
        h.clock.value = taipei(TUE, 9, 30)
        h.start()
        show('A4 damaged on effective day', h)
        with self.assertRaises(StopIteration):
            h.seal_day(TUE)  # nothing is captured or sealed while the rate cannot be proved
        show('A4 sealed while damaged', h)
        store = h.bundle.sinopac_connection.maintenance.store
        store.save(good)  # repaired exactly
        h.clock.value = taipei(WED, 9, 30)
        h.start()
        show('A4 after repair and restart', h)
        self.assertNotIn('daily_close_unverified', h.engine.state.issues)

    def test_a5_damaged_running_manual_entry_and_automatic_entry(self):
        h = self._pending_with_monday_seal()
        h.confirm_next_day(TUE)
        store = h.bundle.sinopac_connection.maintenance.store
        body = store.load()
        body['cost_schedule_v1'][0]['row_hash'] = '0' * 64
        store.save(body)
        h.refresh()
        h.refresh()
        show('A5 damaged while running', h)
        print('A5 unreadable flag', h.engine.fee_schedule_unreadable, 'stopped', h.engine.state.stopped)
        try:
            h.engine.assert_automatic_maintenance()
            code = 'ALLOWED'
        except Exception as error:
            code = getattr(error, 'code', repr(error))
        print('A5 automatic entry gate', code)
        self.assertEqual(code, 'fee_schedule_invalid')

    def test_a6_save_old_rate_again_while_pending(self):
        h = FeeHarness(self, taipei(MON, 10, 0))
        h.enable_book_and_strategy()
        old = h.engine.fees.futures_fee_per_contract
        self.assertTrue(h.save_fees(tmf=20).accepted)
        receipt = h.save_fees(tmf=old)
        view = h.bundle.sinopac_connection.snapshot()
        print('A6 receipt', receipt.accepted, receipt.code, 'pending', view.pending_fees and str(view.pending_fees.tmf_fee_per_contract))


if __name__ == '__main__':
    unittest.main()
