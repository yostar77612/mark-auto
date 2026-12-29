"""The original engine-refusal latch applies at the new coordinator boundary."""

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Event
import unittest
from unittest.mock import patch

from quantlab.trading.domain.auto_cycle import quote_usable
from quantlab.trading.domain.models import Market
from quantlab.trading.domain.validation import DomainError
from quantlab.trading.runtime.server import _coordinate
import test_manual_runtime_integration as integration
from test_m14_stream_notice_activity import HeldStockActivity


class CoordinatorQuoteRefusalTests(unittest.TestCase):
    def running(self, f):
        from dataclasses import replace

        with f.engine.lock:
            f.engine._persist('fixture_existing_run', replace(f.engine.state, stopped=False))
        self.assertEqual(f.runtime.error, '')
        self.assertTrue(f.engine.state.reconciled)
        self.assertFalse(f.engine.state.stopped)
        self.assertIn(f.account, f.engine.manual_observations)

    def refuse(self, f):
        f.clock.value += timedelta(seconds=2)
        f.emit('tick')
        f.emit('bidask')
        with patch.object(f.engine, 'quote', side_effect=DomainError('stale_quote', 'another source')) as rejected:
            _coordinate(f.bundle, integration.Rounds(lambda: None))
        self.assertTrue(any(call.args[0].instrument_id == f.key and call.args[0].source_at == f.clock.now() for call in rejected.call_args_list))

    def assert_halted(self, f):
        self.assertEqual((f.runtime.error, f.engine.state.reconciled, tuple(f.engine.manual_observations)), ('stale_quote', False, ()))
        self.assertTrue(f.engine.state.stopped)
        self.assertEqual(f.engine.manual_protective_observations, {})
        self.assertEqual(f.runtime.notice_facts.error, 'stale_quote')
        self.assertEqual(dict(f.runtime.notice_facts.adopted_as_of), {})

    def test_actual_fresh_native_quote_rejected_in_coordinator_withdraws_price_and_halts(self):
        f = HeldStockActivity(self)
        self.running(f)
        previous = f.engine.quotes[f.key]
        self.assertTrue(quote_usable(previous, f.clock.now()))
        other = next(spec.instrument_id for spec in f.engine.catalog.instruments if spec.market is Market.INDEX_FUTURE)
        other_quote = f.engine.quotes.get(other)
        self.refuse(f)
        self.assert_halted(f)
        self.assertIsNone(f.engine.quotes.get(f.key))
        self.assertFalse(quote_usable(f.engine.quotes.get(f.key), f.clock.now()))
        self.assertEqual(f.engine.quotes.get(other), other_quote)  # not a market-wide cache purge

        # A later valid pair is market-only until actual account adoption.
        f.advance(1, tick=True, refresh=False)
        self.assertTrue(quote_usable(f.engine.quotes[f.key], f.clock.now()))
        self.assert_halted(f)
        f.unchanged()

    def test_account_batch_started_before_coordinator_refusal_cannot_restore_authority(self):
        f = HeldStockActivity(self)
        self.running(f)
        entered, release = Event(), Event()
        original = f.native.list_positions

        def blocked(*args, **kwargs):
            entered.set()
            if not release.wait(5):
                raise AssertionError('blocked fake accounting request not released')
            return original(*args, **kwargs)

        f.clock.value += timedelta(seconds=16)
        with patch.object(f.native, 'list_positions', new=blocked), ThreadPoolExecutor(max_workers=1) as pool:
            inflight = pool.submit(f.bundle.poll_ports)
            try:
                self.assertTrue(entered.wait(2), 'actual native account read never started')
                self.refuse(f)
                self.assertFalse(inflight.done())
                self.assert_halted(f)
            finally:
                release.set()
                inflight.result(timeout=3)
        self.assert_halted(f)  # the now-complete older account batch was discarded
        self.assertIsNone(f.engine.quotes.get(f.key))
        self.assertEqual(f.engine.journal.replay()[-1].sequence, f.engine.state.version)
        f.unchanged()

        # New ordinary account adoption after the failure may recover the
        # account authority. It is not authorization to resume new risk.
        f.advance(16, tick=True)
        self.assertEqual(f.runtime.error, '')
        self.assertTrue(f.engine.state.reconciled)
        self.assertIn(f.account, f.engine.manual_observations)
        self.assertTrue(f.engine.state.stopped)
        self.assertTrue(quote_usable(f.engine.quotes[f.key], f.clock.now()))
        f.unchanged()

    def test_strictly_older_callback_never_triggers_the_nonolder_engine_fault_path(self):
        f = HeldStockActivity(self)
        self.running(f)
        quote = f.engine.quotes[f.key]
        old_version = f.engine.state.version
        from tests.market_time_fixtures import wall_clock

        f.clock.value += timedelta(seconds=2)
        for kind in ('tick', 'bidask'):
            f.emit(kind, datetime=wall_clock(quote.source_at - timedelta(milliseconds=500)))
        _coordinate(f.bundle, integration.Rounds(lambda: None))
        self.assertEqual(f.runtime.error, '')
        self.assertTrue(f.engine.state.reconciled)
        self.assertFalse(f.engine.state.stopped)
        self.assertEqual(f.engine.state.version, old_version)
        self.assertEqual(f.engine.quotes[f.key], quote)
        f.unchanged()
