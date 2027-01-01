"""Second reviewer set: record-missing connect refusal, order change with no timeline, midnight rebuild."""

from datetime import date
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from quantlab.trading.application import daily_execution
from quantlab.trading.application.registry import initialize
from quantlab.trading.domain.validation import DomainError
from test_m15b_fee_lifecycle import FeeHarness, taipei
from test_m15b_fee_review import connect_as_auto_connect_does, restart_unconnected

MON = date(2026, 11, 2)


class ReviewerMore(unittest.TestCase):
    def setUp(self):
        initialize()

    def test_r8_deleted_cost_file_with_owner_rates_can_still_connect(self):
        h = FeeHarness(self, taipei(MON, 9, 30))
        _owner = h.bundle.sinopac_connection
        self.assertTrue(h.save_fees(discount='0.6').accepted)  # no ledger activity yet: immediate
        h.enable_book_and_strategy()
        h.seal_day(MON)
        h.clock.value = taipei(date(2026, 11, 3), 8, 0)
        (h.root / 'stock_maintenance.json').unlink()  # "record missing"
        restart_unconnected(h)
        receipt, view = connect_as_auto_connect_does(h)
        print('R8 receipt', receipt.accepted, receipt.code, 'phase', view.phase)
        self.assertTrue(receipt.accepted, receipt.code)

    def test_r9_absent_timeline_keeps_todays_daily_dispatch_order(self):
        """No fee timeline at all: the order in which saved daily intents are dispatched must be main's (stored order)."""
        seen = []
        rows = tuple(SimpleNamespace(action=action, phase='READY', not_before=0, key=action, instrument_id='x') for action in ('ENTRY', 'EXIT'))
        daily = SimpleNamespace(intents=rows, authorized_run='run')

        class Engine:
            lock = __import__('threading').RLock()
            journal_nearly_full = False
            fee_timeline = None
            state = SimpleNamespace(automatic=SimpleNamespace(daily=daily, auto_paused=False))
            clock = SimpleNamespace(now=lambda: 1)

        def record(engine, intent):
            seen.append(intent.action)
            raise DomainError('daily_signal_invalidated')

        with (
            patch.object(daily_execution, '_simulation', lambda engine: None),
            patch.object(daily_execution, '_authorized', lambda engine: daily),
            patch.object(daily_execution, '_store', lambda *a: None),
            patch.object(daily_execution.pending, 'expire', lambda *a: daily),
            patch.object(daily_execution.pending, 'invalidate', lambda *a: daily),
            patch.object(daily_execution, '_matching_record', record),
        ):
            daily_execution.dispatch_daily(Engine())
        print('R9 dispatch order', seen)
        self.assertEqual(seen, ['ENTRY', 'EXIT'])


if __name__ == '__main__':
    unittest.main()


class ReviewerMissingRecord(unittest.TestCase):
    def setUp(self):
        initialize()

    def test_r10_both_schedule_keys_missing_after_activation_is_reported_not_silently_reverted(self):
        from test_m15b_fee_review import ReviewerFeeCounterexamples

        h = ReviewerFeeCounterexamples._activated_rate_with_new_rate_seal(self)
        store = h.bundle.sinopac_connection.maintenance.store
        body = store.load()
        body.pop('cost_schedule_v1')
        body.pop('cost_schedule_head_v1')
        store.save(body)
        h.clock.value = taipei(date(2026, 11, 4), 10, 0)
        h.start()
        view = h.bundle.sinopac_connection.snapshot()
        print(
            'R10 phase',
            view.phase,
            'shown error',
            repr(view.fee_schedule_error),
            'engine tmf',
            h.engine.fees.futures_fee_per_contract,
            'issues',
            h.engine.state.issues,
            [(r.trade_date, r.invalidated) for r in h.engine.state.daily_account_closes],
        )
        self.assertTrue(view.fee_schedule_error, 'missing record is not reported at all')
