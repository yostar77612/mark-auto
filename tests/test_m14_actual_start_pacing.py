"""Adversarial actual fake-SDK-entry cadence; no real provider or account."""

from concurrent.futures import ThreadPoolExecutor
from fractions import Fraction
from math import inf, nextafter
from threading import Event
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from quantlab.trading.adapters.shioaji import shared_session
from quantlab.trading.domain.models import Environment
from quantlab.trading.domain.validation import DomainError
from test_m14_leases_shared import session
from test_trading_sdk_facade import contract


class ActualStartPacingTests(unittest.TestCase):
    def setUp(self):
        self.now = 0.0
        self.clock_error = None
        self.clock = patch.object(shared_session, 'monotonic', side_effect=self._elapsed)
        self.clock.start()
        self.addCleanup(self.clock.stop)
        self.native, self.owner, self.execution, self.market = session()
        self.engine = self.execution.execution_quote_view()
        self.addCleanup(self.owner.close)
        self.actual_entries = []
        self._native_subscribe = self.native.subscribe
        self._native_scanner = self.native.subscribe_scanner
        self.native.subscribe = self._actual_quote
        self.native.subscribe_scanner = self._actual_scanner

    def _elapsed(self):
        if self.clock_error is not None:
            raise self.clock_error
        return self.now

    def _actual_quote(self, item, **fields):
        # Timestamp on actual fake SDK method entry, not the admission clock,
        # caller's reservation, or the production completion ledger.
        self.actual_entries.append((self.now, 'quote', item.code))
        return self._native_subscribe(item, **fields)

    def _actual_scanner(self, scanner, **fields):
        self.actual_entries.append((self.now, 'scanner', scanner.id))
        return self._native_scanner(scanner, **fields)

    def quote(self, code, *, view=None, remove=False, kind='tick'):
        view = self.engine if view is None else view
        method = view.unsubscribe if remove else view.subscribe
        method(contract(code), quote_type=kind, version='v1')

    def scanner(self, code):
        self.market.subscribe_scanner(SimpleNamespace(id=code), region='TW', security_type='STK', exchange='TSE')

    def starts(self):
        return [time for time, _, _ in self.actual_entries]

    def assert_rolling_at_most_fifty(self):
        # Independent exact representation avoids the same rounded-boundary
        # error in the oracle as in a broken floating-point pacer.
        starts = [Fraction(value) for value in self.starts()]
        for endpoint in starts:
            self.assertLessEqual(sum(endpoint - 5 < ts <= endpoint for ts in starts), 50)

    def assert_denied(self, call):
        entries = tuple(self.actual_entries)
        with self.assertRaises(DomainError) as denied:
            call()
        self.assertEqual(denied.exception.code, 'rate_limited')
        self.assertEqual(tuple(self.actual_entries), entries)

    def first_49(self):
        for index in range(49):
            self.quote(f'A{index}')
        self.assertEqual(self.starts(), [0.0] * 49)

    def delayed_acquire(self, code, later):
        prepare = self.owner.facade._prepare_subscription

        def wrap(start, stop, item, fields):
            acquire, release = prepare(start, stop, item, fields)
            if item.code != code:
                return acquire, release

            def delayed():
                # Explicit scheduling seam BETWEEN reserve and native entry.
                self.now = later
                return acquire()

            return delayed, release

        return patch.object(self.owner.facade, '_prepare_subscription', new=wrap)

    def next_49(self):
        self.now = 5.0
        for index in range(49):
            self.quote(f'B{index}')

    def test_delayed_fiftieth_real_entry_blocks_fifty_first_in_rolling_window(self):
        self.first_49()
        with self.delayed_acquire('LATE', 4.75):
            self.quote('LATE')
        self.assertEqual(self.starts()[-1], 4.75)
        self.next_49()
        self.assert_denied(lambda: self.scanner('blocked-51'))
        self.assertEqual(len([t for t in self.starts() if 0 < t <= 5]), 50)
        self.now = 9.749
        self.assert_denied(lambda: self.quote('before-boundary'))
        self.now = 9.75
        self.scanner('at-boundary')
        self.assert_rolling_at_most_fifty()

    def test_rounding_to_five_does_not_expire_sub_boundary_completions(self):
        # 5.0 - 2**-54 rounds to 5.0 although the represented difference
        # is strictly smaller than five seconds. Old float subtraction
        # therefore incorrectly grants the 51st actual start.
        completed = 2.0**-54
        self.now = completed
        for index in range(50):
            self.quote(f'ROUND{index}')
        self.assertEqual(self.starts(), [completed] * 50)
        self.now = 5.0
        self.assertEqual(self.now - completed, 5.0)
        self.assertLess(Fraction(self.now) - Fraction(completed), 5)
        self.assert_denied(lambda: self.quote('ROUND-TOO-EARLY'))
        self.now = nextafter(5.0, inf)
        self.quote('ROUND-AFTER')
        self.assert_rolling_at_most_fifty()

    def test_mixed_integer_float_clock_uses_exact_boundary_not_lossy_conversion(self):
        # int(2**55+4) is halfway between adjacent binary64 values. At
        # now=float(2**55+8) the true represented age is four seconds,
        # although mixed-type subtraction converts the old int and gives 8.
        completed = 2**55 + 4
        self.now = completed
        for index in range(50):
            self.quote(f'MIXED{index}')
        self.now = float(2**55 + 8)
        self.assertEqual(self.now - completed, 8.0)
        self.assertEqual(Fraction(self.now) - Fraction(completed), 4)
        self.assert_denied(lambda: self.quote('MIXED-TOO-EARLY'))
        self.now = 2**55 + 9
        self.assertEqual(Fraction(self.now) - Fraction(completed), 5)
        self.quote('MIXED-EXACT-BOUNDARY')
        self.assert_rolling_at_most_fifty()

    def test_late_failed_native_entry_is_charged_even_after_uncertain_release(self):
        self.first_49()
        self.native.fail.add('sub')
        try:
            with self.delayed_acquire('FAILED', 4.75), self.assertRaises(TimeoutError):
                self.quote('FAILED')
        finally:
            self.native.fail.clear()
        self.assertEqual(self.starts()[-1], 4.75)
        self.assertEqual(self.owner.subscription_count, 50)  # uncertain slot retained
        self.quote('FAILED', remove=True)
        self.assertEqual(self.owner.subscription_count, 49)
        self.next_49()
        self.assert_denied(lambda: self.scanner('blocked-failure-credit'))
        self.assert_rolling_at_most_fifty()

    def test_irrevocably_abandoned_admission_also_spends_completion_bound(self):
        self.first_49()
        failure = RuntimeError('synthetic local lease allocation failure')

        def abandon(*args, **kwargs):
            self.now = 4.75
            raise failure

        with patch.object(shared_session, '_Lease', side_effect=abandon), self.assertRaises(RuntimeError) as raised:
            self.quote('ABANDON')
        self.assertIs(raised.exception, failure)
        self.assertEqual(self.starts(), [0.0] * 49)
        self.assertEqual(self.owner.subscription_count, 49)
        self.next_49()
        self.assert_denied(lambda: self.quote('blocked-abandonment-credit'))
        self.assert_rolling_at_most_fifty()

    def test_native_completion_upper_bound_not_entry_time_is_conservative(self):
        self.first_49()

        def slow_return(item, **fields):
            value = self._actual_quote(item, **fields)
            self.now = 4.75
            return value

        with patch.object(self.native, 'subscribe', new=slow_return):
            self.quote('SLOW')
        self.assertEqual(self.starts()[-1], 0.0)
        self.next_49()
        self.assert_denied(lambda: self.quote('paid-until-actual-return'))
        self.assert_rolling_at_most_fifty()

    def test_completion_clock_error_preserves_primary_native_exception_and_holds_owner(self):
        self.quote('ALREADY-HELD')
        original = TimeoutError('synthetic failed physical acquisition')
        clock_error = RuntimeError('synthetic completion clock unavailable')

        def fail(item, **fields):
            self._actual_quote(item, **fields)
            self.clock_error = clock_error
            raise original

        with patch.object(self.native, 'subscribe', new=fail), self.assertRaises(TimeoutError) as raised:
            self.quote('UNCERTAIN')
        self.assertIs(raised.exception, original)
        self.assertEqual(self.owner.subscription_count, 2)
        self.clock_error = None
        self.now = 1_000.0
        before = tuple(self.actual_entries)
        # Existing deduplicated holder is not a new physical start.
        self.quote('ALREADY-HELD', view=self.execution)
        self.assertEqual(tuple(self.actual_entries), before)
        self.assert_denied(lambda: self.scanner('clock-terminal'))
        self.quote('UNCERTAIN', remove=True)  # existing release still possible
        self.assertEqual(self.owner.subscription_count, 1)
        self.assert_denied(lambda: self.quote('no-clock-reset-on-release'))

    def test_false_native_ack_preserves_original_reason_even_with_faulty_completion_clock(self):
        def false_after_effect(item, **fields):
            self._actual_quote(item, **fields)
            self.now = float('inf')
            return False

        with patch.object(self.native, 'subscribe', new=false_after_effect), self.assertRaises(DomainError) as raised:
            self.quote('FALSE-ACK')
        self.assertEqual(raised.exception.code, 'market_data_not_connected')
        self.assertEqual(self.owner.subscription_count, 1)
        self.now = 1_000.0
        self.assert_denied(lambda: self.quote('clock-terminal'))
        self.quote('FALSE-ACK', remove=True)

    def test_success_with_unknown_completion_clock_does_not_publish_certain_lease(self):
        def unreadable_after_effect(item, **fields):
            self._actual_quote(item, **fields)
            self.now = float('nan')

        with patch.object(self.native, 'subscribe', new=unreadable_after_effect), self.assertRaises(DomainError) as raised:
            self.quote('UNKNOWN-END')
        self.assertEqual(raised.exception.code, 'rate_limited')
        self.assertEqual(self.owner.subscription_count, 1)
        self.assertTrue(self.engine.has_retired_quote(contract('UNKNOWN-END')))
        self.assertEqual(self.starts(), [0.0])
        self.now = 1_000.0
        self.assert_denied(lambda: self.quote('new-after-unknown'))
        self.quote('UNKNOWN-END', remove=True)
        self.assertEqual(self.owner.subscription_count, 0)

    def test_backward_completion_clock_holds_pending_without_publishing_quote(self):
        self.now = 10.0
        self.quote('HELD')

        def backward_end(item, **fields):
            self._actual_quote(item, **fields)
            self.now = 9.0

        with patch.object(self.native, 'subscribe', new=backward_end), self.assertRaises(DomainError) as raised:
            self.quote('BACKWARD-END')
        self.assertEqual(raised.exception.code, 'rate_limited')
        self.assertEqual(self.owner.subscription_count, 2)
        self.assertTrue(self.engine.has_retired_quote(contract('BACKWARD-END')))
        self.now = 1000.0
        self.assert_denied(lambda: self.quote('AFTER-BACKWARD'))
        self.quote('BACKWARD-END', remove=True)

    def test_invalid_initial_clock_denies_without_native_attempt_and_never_recovers_by_time(self):
        for bad in (float('nan'), float('inf'), float('-inf'), -1, True, '0'):
            with self.subTest(clock=repr(bad)):
                native, owner, execution, _ = session()
                try:
                    engine = execution.execution_quote_view()
                    self.now = bad
                    with self.assertRaises(DomainError) as denied:
                        engine.subscribe(contract('BAD'), quote_type='tick', version='v1')
                    self.assertEqual(denied.exception.code, 'rate_limited')
                    self.now = 1000.0
                    with self.assertRaises(DomainError) as later:
                        engine.subscribe(contract('LATER'), quote_type='tick', version='v1')
                    self.assertEqual(later.exception.code, 'rate_limited')
                    self.assertEqual(native.calls, [('login', True)])
                    self.assertEqual(owner.subscription_count, 0)
                finally:
                    owner.close()

    def test_clock_rollback_and_admission_exception_are_terminal_not_refunds(self):
        self.now = 10.0
        self.quote('FIRST')
        self.now = 9.0
        self.assert_denied(lambda: self.quote('ROLLBACK'))
        self.now = 10_000.0
        self.assert_denied(lambda: self.quote('FUTURE'))
        native, owner, execution, _ = session()
        try:
            error = RuntimeError('synthetic admission clock read failed')
            engine = execution.execution_quote_view()
            self.clock_error = error
            with self.assertRaises(RuntimeError) as raised:
                engine.subscribe(contract('CLOCK'), quote_type='tick', version='v1')
            self.assertIs(raised.exception, error)
            self.clock_error = None
            with self.assertRaises(DomainError) as later:
                engine.subscribe(contract('LATER'), quote_type='tick', version='v1')
            self.assertEqual(later.exception.code, 'rate_limited')
            self.assertEqual(native.calls, [('login', True)])
        finally:
            self.clock_error = None
            owner.close()

    def test_existing_shared_live_market_fake_only_paced_execution_quote_guard_unchanged(self):
        native, owner, execution, market = session(Environment.LIVE)
        try:
            with self.assertRaises(DomainError):
                execution.execution_quote_view()
            self.assertEqual(native.calls, [('login', True)])
            # Already-permitted shared read-only native market lease path;
            # this fake never provides any real order/account/network method.
            for index in range(50):
                market.market_subscribe(contract(f'V{index}'))
            with self.assertRaises(DomainError) as denied:
                market.market_subscribe(contract('V50'))
            self.assertEqual(denied.exception.code, 'rate_limited')
            self.assertEqual(sum(row[0] == 'sub' for row in native.calls), 50)
            self.now = 5.0
            market.market_subscribe(contract('V50'))
            self.assertEqual(sum(row[0] == 'sub' for row in native.calls), 51)
            with self.assertRaises(DomainError):
                execution.execution_quote_view()
        finally:
            owner.close()

    def test_one_inflight_native_boundary_does_not_hold_order_or_callback_lock(self):
        entered, release = Event(), Event()
        second_started, second_invoked = Event(), Event()
        seen = []
        self.market.set_on_tick_stk_v1_callback(lambda *args: seen.append(args))

        def stalled(item, **fields):
            if item.code == 'SLOW':
                entered.set()
                if not release.wait(5):
                    raise AssertionError('test must release owned fake native boundary')
            else:
                second_invoked.set()
            return self._actual_quote(item, **fields)

        def refused_order():
            # Original actual shared guard, invalid contract; no fake/native
            # order creation or submission surface exists.
            with self.assertRaises(DomainError) as refused:
                self.execution.place_order(contract('INVALIDR1'), object())
            return refused.exception.code

        def second_attempt():
            second_started.set()
            self.quote('SECOND')

        with patch.object(self.native, 'subscribe', new=stalled), ThreadPoolExecutor(max_workers=4) as pool:
            first = pool.submit(self.quote, 'SLOW')
            try:
                self.assertTrue(entered.wait(2))
                second = pool.submit(second_attempt)
                self.assertTrue(second_started.wait(2))
                self.assertFalse(second_invoked.is_set())
                self.assertEqual(pool.submit(refused_order).result(1), 'instrument_unresolved')
                pool.submit(self.native.callbacks['tick'], 'TSE', 'fixture').result(1)
                self.assertEqual(seen, [('TSE', 'fixture')])
                self.assertFalse(second_invoked.is_set())
                self.assertEqual(self.owner.subscription_count, 1)
            finally:
                release.set()
            first.result(2)
            second.result(2)
        self.assertTrue(second_invoked.is_set())
        self.assertEqual([row[2] for row in self.actual_entries], ['SLOW', 'SECOND'])


if __name__ == '__main__':
    unittest.main()
