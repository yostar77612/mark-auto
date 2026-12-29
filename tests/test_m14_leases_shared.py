"""M14-A session lifecycle and native budget checks. Only a strict in-memory client."""

from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from enum import Enum
from threading import Event
from time import monotonic, sleep
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from quantlab.trading.adapters.shioaji.sdk_facade import ShioajiSDKFacade
from quantlab.trading.adapters.shioaji.shared_session import SharedSDKSession
from quantlab.trading.domain.models import Environment
from quantlab.trading.domain.validation import DomainError
from test_trading_sdk_facade import QuoteVersion, contract


class QuoteType(Enum):
    Tick = 'tick'
    MarketBook = 'bidask'
    ExecutionBook = 'bid_ask'
    Quote = 'quote'


class Native:
    """No order, account query, snapshot or SDK network surface is provided."""

    def __init__(self):
        self.calls, self.callbacks, self.active = [], {}, set()
        self.fail = set()
        self.logout_result = True

    def login(self, *, api_key, secret_key, subscribe_trade):
        self.calls.append(('login', subscribe_trade))
        return []

    def logout(self):
        self.calls.append(('logout',))
        if self.logout_result:
            self.active.clear()
        return self.logout_result

    def _apply(self, action, key):
        self.calls.append((action, key))
        # A timeout can occur after native subscribe but before native release.
        if action == 'sub':
            self.active.add(key)
        if action in self.fail:
            raise TimeoutError('private account details')
        if action == 'unsub':
            self.active.discard(key)

    def subscribe(self, item, *, quote_type, version):
        self._apply('sub', (item.code, quote_type.value.replace('_', ''), version.value))

    def unsubscribe(self, item, *, quote_type, version):
        self._apply('unsub', (item.code, quote_type.value.replace('_', ''), version.value))

    def subscribe_scanner(self, scanner, *, region, security_type, exchange):
        self._apply('sub', ('scanner', scanner.id, region, security_type, exchange))

    def unsubscribe_scanner(self, scanner, *, region, security_type, exchange):
        self._apply('unsub', ('scanner', scanner.id, region, security_type, exchange))

    def set_on_tick_stk_v1_callback(self, fn, *, bind):
        self.calls.append(('set_tick',))
        self.callbacks['tick'] = fn

    def set_session_down_callback(self, fn):
        self.calls.append(('set_down',))
        self.callbacks['down'] = fn


def session(environment=Environment.BROKER_SIMULATION):
    native = Native()
    module = SimpleNamespace(__version__='1.7.9', QuoteType=QuoteType, QuoteVersion=QuoteVersion)
    owner = SharedSDKSession(ShioajiSDKFacade(native, module, environment=environment))
    owner.login(api_key='synthetic', secret_key='synthetic')
    return native, owner, owner.consumer('execution'), owner.consumer('terminal')


class SharedLeaseTests(unittest.TestCase):
    def setUp(self):
        self.native, self.owner, self.execution, self.market = session()
        self.engine = self.execution.execution_quote_view()
        self.addCleanup(self.owner.close)
        self.now = 0.0
        clock = patch('quantlab.trading.adapters.shioaji.shared_session.monotonic', side_effect=lambda: self.now)
        clock.start()
        self.addCleanup(clock.stop)

    def counts(self):
        return Counter(row[0] for row in self.native.calls)

    def quote(self, who, code='2330', kind='tick', remove=False):
        (who.unsubscribe if remove else who.subscribe)(contract(code), quote_type=kind, version='v1')

    def scanner(self, number, remove=False):
        (self.market.unsubscribe_scanner if remove else self.market.subscribe_scanner)(
            SimpleNamespace(id=str(number)), region='TW', security_type='STK', exchange='TSE'
        )

    def test_physical_leases_dedupe_market_books_bars_scanners_and_detach_separately(self):
        c = contract()
        self.market.market_subscribe_bidask(c)
        self.quote(self.engine, kind='bidask')
        self.quote(self.engine, kind='bid_ask')
        self.market.market_subscribe(c)
        self.quote(self.execution)
        self.quote(self.engine)
        self.scanner(1)
        self.scanner(1)
        self.market.market_subscribe(contract('IDX', security_type='IND'))
        self.assertEqual(self.engine.subscription_count, 4)
        self.assertEqual(self.counts(), {'login': 1, 'sub': 4})
        self.market.market_subscribe_bidask(c, remove=True)
        self.execution.logout()  # child drains too, watch retains its own tick and scanner
        self.assertEqual(self.engine.subscription_count, 3)
        self.assertEqual(self.counts()['unsub'], 1)
        self.market.logout()
        self.assertEqual(self.engine.subscription_count, 0)
        self.assertEqual(self.counts(), {'login': 1, 'sub': 4, 'unsub': 4})
        self.assertEqual(self.native.active, set())

    def test_rate_50_attempts_before_native_including_ambiguous_failure_and_all_consumers(self):
        self.native.fail.add('sub')
        with self.assertRaises(TimeoutError):
            self.quote(self.engine, 'FAIL')
        self.native.fail.clear()
        self.quote(self.engine, 'FAIL', remove=True)
        self.market.market_subscribe(contract('SHARED'))
        self.quote(self.execution, 'SHARED')
        self.market.market_subscribe_bidask(contract('SHARED'))
        self.quote(self.engine, 'SHARED', kind='bid_ask')
        self.scanner(0)
        for i in range(46):
            self.quote(self.engine, f'K{i}')
        self.assertEqual(self.counts()['sub'], 50)
        self.assertEqual(self.engine.subscription_count, 49)
        for self.now in (0, 4.999):
            with self.assertRaises(DomainError) as denied:
                self.scanner(1)
            self.assertEqual(denied.exception.code, 'rate_limited')
            self.assertEqual(self.counts()['sub'], 50)
        self.now = 5
        self.scanner(1)
        self.assertEqual(self.counts()['sub'], 51)
        self.assertEqual(self.engine.subscription_count, 50)

    def test_200_limit_has_execution_reserve_even_when_auxiliary_arrives_first(self):
        for i in range(64):
            self.now += 0.11
            self.scanner(i)
        with self.assertRaises(DomainError) as denied:
            self.market.market_subscribe_bidask(contract('REFUSE'))
        self.assertEqual(denied.exception.code, 'subscription_limit_reached')
        self.assertEqual(self.counts()['sub'], 64)
        for i in range(68):
            for kind in ('tick', 'bid_ask'):
                self.now += 0.11
                self.quote(self.engine, f'F{i}', kind)
        self.quote(self.execution, 'F0')  # new holder, no new slot even when full
        with self.assertRaises(DomainError) as denied:
            self.quote(self.engine, 'OVER')
        self.assertEqual(denied.exception.code, 'subscription_limit_reached')
        self.assertEqual(self.engine.subscription_count, len(self.native.active))
        self.assertEqual(self.engine.subscription_count, 200)
        self.assertEqual(self.counts(), {'sub': 200, 'login': 1})
        self.scanner(0, remove=True)
        self.now += 5
        self.quote(self.engine, 'OVER')
        self.assertEqual(self.engine.subscription_count, 200)
        self.assertIn(('F0', 'tick', 'v1'), self.native.active)

    def test_uncertain_native_results_survive_wrong_owner_release_and_detach(self):
        self.native.fail.add('sub')
        with self.assertRaises(TimeoutError):
            self.quote(self.engine)
        self.assertEqual(self.engine.subscription_count, 1)
        self.quote(self.execution, remove=True)
        self.assertEqual(self.counts()['unsub'], 0)
        self.native.fail = {'unsub'}
        with self.assertRaises(TimeoutError):
            self.quote(self.execution)
        with self.assertRaises(DomainError):
            self.execution.logout()
        self.assertFalse(self.engine.attached)
        self.assertEqual((self.engine.subscription_count, self.counts()['sub'], self.counts()['unsub']), (1, 1, 2))
        self.native.fail.clear()
        parent = self.owner.consumer('execution')
        child = parent.execution_quote_view()
        self.quote(child)  # confirm release of uncertain prior native slot before new acquire
        self.assertEqual([r[0] for r in self.native.calls][-2:], ['unsub', 'sub'])
        self.assertEqual((child.subscription_count, len(self.native.active)), (1, 1))
        self.native.fail.add('unsub')
        with self.assertRaises(TimeoutError):
            self.quote(child, remove=True)
        self.quote(self.market, remove=True)
        self.assertEqual((child.subscription_count, len(self.native.active)), (1, 1))
        self.native.fail.clear()
        self.quote(child, remove=True)
        self.assertEqual((child.subscription_count, len(self.native.active)), (0, 0))

    def test_local_sdk_capability_refusal_never_creates_uncertain_slot(self):
        # A genuinely absent native enum, version, subscribe, or unsubscribe
        # can be recognized *before* a call reaches the SDK. No phantom lease.
        for attr in ('QuoteType', 'QuoteVersion'):
            with patch.object(self.owner.facade._module, attr, None):
                with self.assertRaises(DomainError):
                    self.quote(self.engine)
                with self.assertRaises(DomainError):
                    self.market.market_subscribe(contract('MARKET'))
        for attr in ('subscribe', 'unsubscribe', 'subscribe_scanner', 'unsubscribe_scanner'):
            with patch.object(self.native, attr, None):
                with self.assertRaises(DomainError):
                    if 'scanner' in attr:
                        self.scanner(1)
                    else:
                        self.quote(self.engine)
        self.assertEqual(self.counts(), {'login': 1})
        self.assertEqual(self.owner.subscription_count, 0)
        self.assertEqual(len(self.owner._starts), 0)
        self.execution.logout()
        self.market.logout()
        self.assertEqual(self.counts(), {'login': 1})

    def test_native_domain_error_or_false_after_effect_remains_uncertain(self):
        raw_subscribe, raw_unsubscribe = self.native.subscribe, self.native.unsubscribe

        def rejected(*args, **kwargs):
            raw_subscribe(*args, **kwargs)
            raise DomainError('capability_missing')

        with patch.object(self.native, 'subscribe', rejected):
            with self.assertRaises(DomainError):
                self.quote(self.engine)
        self.assertEqual(self.owner.subscription_count, 1)
        self.assertEqual(len(self.owner._starts), 1)

        def missing_ack(*args, **kwargs):
            raw_unsubscribe(*args, **kwargs)
            return False

        with patch.object(self.native, 'unsubscribe', missing_ack):
            with self.assertRaises(DomainError):
                self.quote(self.engine, remove=True)
            self.assertFalse(self.native.active)  # release acted, but acknowledgement was lost
            self.assertEqual(self.owner.subscription_count, 1)
            before = self.counts()['sub']
            with self.assertRaises(DomainError):
                self.quote(self.engine)
            self.assertEqual(self.counts()['sub'], before)
        self.quote(self.engine)  # prior release confirms, reacquire physically
        self.assertEqual(self.owner.subscription_count, 1)
        self.assertEqual(len(self.native.active), 1)
        self.assertEqual(len(self.owner._starts), 2)
        self.assertEqual([c[0] for c in self.native.calls][-2:], ['unsub', 'sub'])

    def test_failed_native_acquire_returning_false_still_consumes_a_physical_slot(self):
        original = self.native.subscribe

        def false_result(*args, **kw):
            original(*args, **kw)
            return False

        with patch.object(self.native, 'subscribe', false_result):
            with self.assertRaises(DomainError):
                self.quote(self.engine)
        self.assertEqual(len(self.owner._starts), 1)
        self.assertEqual(self.owner.subscription_count, 1)
        self.assertEqual(len(self.native.active), 1)
        self.execution.logout()
        self.assertFalse(self.engine.attached)
        self.assertEqual(self.owner.subscription_count, 0)
        self.assertFalse(self.native.active)

    def test_stale_parent_or_child_never_detaches_or_subscribes_for_replacement(self):
        self.assertIs(self.execution.execution_quote_view(), self.engine)
        self.assertTrue(self.engine.attached)
        for name in ('login', 'Order', 'place_order', 'cancel_order', 'update_order', 'snapshots', 'list_positions', 'contracts', 'market_subscribe'):
            self.assertFalse(hasattr(self.engine, name), name)
        self.engine.logout()
        replacement_child = self.execution.execution_quote_view()
        self.quote(replacement_child, 'FIRST')
        self.engine.logout()
        self.assertFalse(self.engine.attached)
        self.assertTrue(replacement_child.attached)
        self.assertEqual(self.counts()['unsub'], 0)
        self.execution.logout()
        replacement = self.owner.consumer('execution')
        child = replacement.execution_quote_view()
        self.quote(child, 'NEW')
        self.execution.logout()
        self.engine.logout()
        self.assertTrue(child.attached)
        for stale in (self.execution, self.engine, replacement_child):
            with self.assertRaises(DomainError):
                self.quote(stale, 'NEW', remove=True)
            with self.assertRaises(DomainError):
                stale.set_on_tick_stk_v1_callback(lambda *_: None)
            self.assertFalse(stale.claim_bootstrap('NEW'))
        self.assertEqual(self.counts(), {'login': 1, 'sub': 2, 'unsub': 1})
        self.owner.close()
        self.assertFalse(child.attached)
        self.assertEqual(self.counts()['logout'], 1)

    def test_execution_child_requires_correct_identity_and_environment(self):
        with self.assertRaises(DomainError):
            self.quote(self.engine, '2330', kind='quote')
        self.assertEqual(self.counts(), {'login': 1})
        with self.assertRaises(DomainError):
            self.market.execution_quote_view()
        self.engine.logout()
        conflict = self.owner.consumer('engine')
        with self.assertRaises(DomainError):
            self.execution.execution_quote_view()
        self.assertTrue(conflict.attached)
        native, owner, live, _ = session(Environment.LIVE)
        try:
            with self.assertRaises(DomainError):
                live.execution_quote_view()
            self.assertEqual(native.calls, [('login', True)])
        finally:
            owner.close()

    def test_aliasing_does_not_bypass_contract_validation_or_conflate_markets(self):
        self.market.market_subscribe(contract('S'))
        self.market.market_subscribe(contract('S', region='OTHER'))
        self.market.market_subscribe(contract('S', target_code='OTHER'))
        self.assertEqual(self.counts()['sub'], 3)
        for item in (contract('S', region='OTHER'), contract('S', target_code='OTHER')):
            with self.assertRaises(DomainError):
                self.engine.subscribe(item, quote_type='tick', version='v1')
        self.quote(self.engine, 'S')
        self.assertEqual(self.counts()['sub'], 3)
        self.market.logout()
        self.assertEqual(self.engine.subscription_count, 1)

    def test_fanout_and_session_down_callbacks_install_once_and_defer_sanitized_logs(self):
        seen = []
        self.execution.set_on_tick_stk_v1_callback(lambda *_: (_ for _ in ()).throw(ValueError('private account details')))
        self.engine.set_on_tick_stk_v1_callback(lambda *args: seen.append(args))
        self.execution.set_session_down_callback(lambda: seen.append('bar down'))
        self.engine.set_session_down_callback(lambda: seen.append('quote down'))
        self.assertEqual((self.counts()['set_tick'], self.counts()['set_down']), (1, 1))
        with patch('quantlab.trading.adapters.shioaji.shared_session.logger') as log:
            self.native.callbacks['tick']('TSE', 123)
            self.native.callbacks['down']()
            self.assertFalse(log.mock_calls)
            self.assertEqual(self.owner.callback_errors, 1)
            self.assertEqual(self.owner.last_callback_error, 'set_on_tick_stk_v1_callback:ValueError')
            self.engine.flush_callback_errors()
            self.engine.flush_callback_errors()
            self.assertEqual(log.error.call_count, 1)
            self.assertNotIn('private', str(log.mock_calls))
        self.assertEqual(seen, [('TSE', 123), 'bar down', 'quote down'])
        self.execution.logout()
        self.native.callbacks['tick']('TSE', 456)
        self.assertEqual(len(seen), 3)

    def test_only_provably_first_physical_emitter_can_claim_initial_pair(self):
        c = contract('FIRST')
        self.assertTrue(self.engine.claim_initial_quote_pair(c))
        self.engine.subscribe(c, quote_type='tick', version='v1')
        self.engine.subscribe(c, quote_type='bid_ask', version='v1')
        self.assertFalse(self.engine.has_retired_quote(c))
        self.assertFalse(self.engine.claim_initial_quote_pair(c))
        self.execution.logout()
        child = self.owner.consumer('execution').execution_quote_view()
        self.assertFalse(child.claim_initial_quote_pair(c))
        self.assertTrue(child.has_retired_quote(c))
        # An already active bar/watch emitter is not a proven first pair.
        c2 = contract('BAR')
        self.market.market_subscribe(c2)
        self.assertFalse(child.claim_initial_quote_pair(c2))
        self.assertTrue(child.has_retired_quote(c2))
        self.assertEqual(self.counts()['sub'], 3)

    def test_first_emitter_proof_fails_closed_on_other_view_start_or_retire_after_claim(self):
        # A market view races the first-ever pair claim.
        c = contract('RACE')
        self.assertTrue(self.engine.claim_initial_quote_pair(c))
        self.market.market_subscribe(c)
        self.engine.subscribe(c, quote_type='tick', version='v1')
        self.engine.subscribe(c, quote_type='bid_ask', version='v1')
        self.assertTrue(self.engine.has_retired_quote(c))
        # Native market lease started and retired before the quote view acquired.
        c2 = contract('RACE2')
        self.assertTrue(self.engine.claim_initial_quote_pair(c2))
        self.market.market_subscribe(c2)
        self.market.market_subscribe(c2, remove=True)
        self.engine.subscribe(c2, quote_type='tick', version='v1')
        self.engine.subscribe(c2, quote_type='bid_ask', version='v1')
        self.assertTrue(self.engine.has_retired_quote(c2))

    def test_first_emitter_proof_tracks_unknown_start_and_bounds_history_fail_closed(self):
        c = contract('UNKNOWN')
        self.native.fail.add('sub')
        with self.assertRaises(TimeoutError):
            self.execution.subscribe(c, quote_type='tick', version='v1')
        self.assertTrue(self.engine.has_retired_quote(c))
        self.assertFalse(self.engine.claim_initial_quote_pair(c))
        self.native.fail.clear()
        self.execution.unsubscribe(c, quote_type='tick', version='v1')
        self.assertTrue(self.engine.has_retired_quote(c))
        with patch('quantlab.trading.adapters.shioaji.shared_session._QUOTE_HISTORY_LIMIT', 3):
            self.assertTrue(self.engine.claim_initial_quote_pair(contract('LAST')))
            self.assertFalse(self.engine.claim_initial_quote_pair(contract('OVERFLOW')))
            self.assertTrue(self.engine.has_retired_quote(contract('NEW')))
        self.assertFalse(self.engine.claim_initial_quote_pair(contract('FOREVER')))
        self.assertEqual(len(self.owner._pair_claims) + len(self.owner._retired_quotes), 3)

    def test_bootstrap_and_leases_are_session_scoped_and_atomic_under_concurrent_claims(self):
        with ThreadPoolExecutor(max_workers=8) as pool:
            claims = list(pool.map(lambda _: self.engine.claim_bootstrap('A'), range(32)))
            list(pool.map(lambda _: self.quote(self.engine, 'A'), range(32)))
        self.assertEqual(claims.count(True), 1)
        self.assertEqual(self.counts(), {'login': 1, 'sub': 1})
        self.engine.logout()
        self.assertFalse(self.execution.execution_quote_view().claim_bootstrap('A'))
        other, owner, parent, _ = session()
        try:
            self.assertTrue(parent.execution_quote_view().claim_bootstrap('A'))
            self.assertEqual(other.calls, [('login', True)])
        finally:
            owner.close()

    def _wait_revoked(self, view):
        limit = monotonic() + 2
        while view.attached and monotonic() < limit:
            sleep(0.002)
        self.assertFalse(view.attached)

    def test_slow_subscribe_does_not_hold_protective_order_gate_and_late_result_stays_revoked(self):
        slow, release = Event(), Event()
        original = self.native.subscribe

        def stalled(*args, **kw):
            slow.set()
            if not release.wait(5):
                raise AssertionError('test must release stalled fake')
            return original(*args, **kw)

        def check_guard():
            # Real shared financial guard path, but a redirected contract fails
            # before any order is constructed or handed to a native client.
            with self.assertRaises(DomainError) as refused:
                self.execution.place_order(contract('INVALIDR1'), object())
            return refused.exception.code

        with patch.object(self.native, 'subscribe', stalled), ThreadPoolExecutor(max_workers=3) as pool:
            acquiring = pool.submit(self.quote, self.engine)
            try:
                self.assertTrue(slow.wait(2))
                self.assertEqual(pool.submit(check_guard).result(1), 'instrument_unresolved')
                closing = pool.submit(self.execution.logout)
                self._wait_revoked(self.engine)
                self.assertFalse(closing.done())
                self.assertFalse(self.execution.attached)
                self.assertEqual(self.owner.subscription_count, 1)  # counts the pending native operation
            finally:
                release.set()
            with self.assertRaises(DomainError) as stale:
                acquiring.result(2)
            self.assertEqual(stale.exception.code, 'market_data_not_connected')
            closing.result(2)
        self.assertEqual(self.counts(), {'login': 1, 'sub': 1, 'unsub': 1})
        self.assertEqual((self.owner.subscription_count, self.native.active), (0, set()))

    def test_slow_callback_registration_after_revocation_does_not_resurrect_user_callback(self):
        entered, release, seen = Event(), Event(), []
        original = self.native.set_on_tick_stk_v1_callback

        def stalled(*args, **kw):
            entered.set()
            if not release.wait(5):
                raise AssertionError('test must release stalled fake')
            return original(*args, **kw)

        with patch.object(self.native, 'set_on_tick_stk_v1_callback', stalled), ThreadPoolExecutor(max_workers=2) as pool:
            registering = pool.submit(self.engine.set_on_tick_stk_v1_callback, lambda *_: seen.append('revoked'))
            try:
                self.assertTrue(entered.wait(2))
                closing = pool.submit(self.execution.logout)
                self._wait_revoked(self.engine)
            finally:
                release.set()
            with self.assertRaises(DomainError):
                registering.result(2)
            closing.result(2)
        new = self.owner.consumer('execution').execution_quote_view()
        new.set_on_tick_stk_v1_callback(lambda *_: seen.append('replacement'))
        self.native.callbacks['tick']('TSE', 9)
        self.assertEqual((self.counts()['set_tick'], seen), (1, ['replacement']))

    def test_close_unknown_does_not_mark_residual_lease_freed_or_log_out_twice(self):
        native, owner, parent, _ = session()
        child = parent.execution_quote_view()
        self.quote(child)
        native.fail.add('unsub')
        native.logout_result = False
        with self.assertRaises(DomainError):
            owner.close()
        self.assertFalse(child.attached)
        self.assertFalse(owner.logout_confirmed)
        self.assertEqual(owner.subscription_count, 1)
        with self.assertRaises(DomainError) as repeat:
            owner.close()
        self.assertEqual(repeat.exception.code, 'outcome_unknown')
        self.assertEqual([r[0] for r in native.calls].count('logout'), 1)


if __name__ == '__main__':
    unittest.main()
