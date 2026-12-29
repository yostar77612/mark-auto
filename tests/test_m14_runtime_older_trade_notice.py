"""The legacy once-only stale-trade warning follows real older stream events."""

from datetime import timedelta
import unittest
from unittest.mock import patch

from quantlab.trading.domain.auto_cycle import quote_usable
from quantlab.trading.runtime.server import _coordinate
import test_manual_runtime_integration as integration
from test_m14_stream_notice_activity import HeldStockActivity
from tests.market_time_fixtures import wall_clock

LOGGER = 'quantlab.trading.runtime.manual_trading'


class OlderTradeNoticeTests(unittest.TestCase):
    def cycle(self, fixture):
        _coordinate(fixture.bundle, integration.Rounds(lambda: None))

    def test_five_actual_older_trades_warn_once_without_renewing_or_refusing_current_quote(self):
        f = HeldStockActivity(self)
        prior, version = f.engine.quotes[f.key], f.engine.state.version
        refusals = f.runtime.notice_facts.quote_refusals
        source = prior.source_at - timedelta(milliseconds=500)
        self.assertTrue(quote_usable(prior, f.clock.now()))
        with self.assertLogs(LOGGER, 'WARNING') as logs:
            for _ in range(5):
                f.clock.value += timedelta(seconds=8)
                f.emit('tick', datetime=wall_clock(source))
                f.emit('bidask', datetime=wall_clock(source))
                self.cycle(f)
        self.assertEqual(len(logs.output), 1)
        self.assertIn(f'Quote refused: {f.key} stale_quote (older than the quote before it)', logs.output[0])
        self.assertEqual(f.engine.quotes[f.key], prior)
        self.assertFalse(quote_usable(f.engine.quotes[f.key], f.clock.now()))
        self.assertEqual(f.runtime.notice_facts.quote_refusals, refusals)
        self.assertEqual((f.runtime.error, f.engine.state.reconciled, f.engine.state.version), ('', True, version))
        f.unchanged()

    def test_equal_duplicate_trial_wrong_session_and_obsolete_owner_never_warn_for_old_trade(self):
        f = HeldStockActivity(self)
        prior = f.engine.quotes[f.key]
        with self.assertNoLogs(LOGGER, 'WARNING'):
            f.clock.value += timedelta(seconds=1)
            f.emit('tick', datetime=wall_clock(prior.source_at))
            self.cycle(f)
            f.clock.value += timedelta(seconds=1)
            f.emit('tick', datetime=wall_clock(prior.source_at - timedelta(milliseconds=500)), simtrade=True)
            self.cycle(f)
            f.clock.value += timedelta(seconds=1)
            f.emit('tick', datetime=wall_clock(prior.source_at - timedelta(days=1)))
            self.cycle(f)
            f.clock.value += timedelta(seconds=1)
            f.emit('tick', datetime=wall_clock(prior.source_at - timedelta(milliseconds=500)))
            # Old telemetry was queued but this owner is no longer current.
            f.owner.publish(generation='new-fake-owner-epoch', phase='CONNECTED')
            self.cycle(f)
        self.assertNotIn(f.key, f.engine.quotes)
        f.unchanged()

    def test_diagnostic_cache_failure_cannot_block_fresh_joined_price(self):
        f = HeldStockActivity(self)
        previous = f.engine.quotes[f.key]
        f.clock.value += timedelta(seconds=1)
        f.emit('tick')
        f.emit('bidask')
        with patch.object(f.runtime.adapter, 'drain_quote_older_trades', side_effect=RuntimeError('diagnostic-only')):
            self.cycle(f)
        current = f.engine.quotes[f.key]
        self.assertGreater(current.source_at, previous.source_at)
        self.assertEqual(current.source_at, f.clock.now())
        self.assertTrue(quote_usable(current, f.clock.now()))
        self.assertEqual(f.runtime.error, '')
        self.assertTrue(f.engine.state.reconciled)
        f.unchanged()
