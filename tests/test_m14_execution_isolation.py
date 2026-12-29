"""Execution quotes must be timely and a missing neighbour must not halt the account."""

from dataclasses import replace
from datetime import timedelta
import unittest

from quantlab.trading.application.context import Catalog
import test_m14_quote_join as joins
import test_m14_stream_protection as protection


class StreamIsolationTests(unittest.TestCase):
    def test_delayed_book_never_refreshes_execution(self):
        case = joins.JoinTests()
        case.setUp()
        case.join.confirm(case.fut, case.clock.now(), strict=False)
        case.advance(70)
        case.emit('tick_fop', 70)
        case.emit('bidask_fop', 39)
        self.assertIsNone(case.join.latest(case.fut))
        case.emit('bidask_fop', 40)
        self.assertEqual(case.join.latest(case.fut).source_at, case.clock.now())
        case.clock.value += timedelta(microseconds=1)
        self.assertIsNone(case.join.latest(case.fut))
        case.emit('bidask_fop', 70)
        self.assertEqual(case.join.latest(case.fut).source_at, joins.NOW + timedelta(seconds=70))

    def test_missing_next_contract_does_not_block_existing_exit(self):
        app, adverse = protection.holding(self)
        manual = app.bundle.manual_runtime
        polls = len(app.broker.polls)
        specs = app.engine.catalog.instruments
        key = next(row.instrument_id for row in app.engine.state.positions if row.quantity)
        held = app.engine.catalog.resolve(key)
        # A newly listed contract is not resolvable by the fake broker yet.
        other = replace(held, instrument_id='TMF:202712')
        app.engine.catalog = Catalog((*specs, other))
        app.clock.value += timedelta(seconds=1)
        app.query()
        self.assertEqual(manual.error, '')
        self.assertIn(other.instrument_id, manual.notice_facts.subscription_failures)
        self.assertIn(key, manual.automatic_subscription)
        self.assertNotIn(other.instrument_id, manual.automatic_subscription)
        self.assertEqual(app.broker.net(), 4)
        app.tick(adverse)
        app.trade()
        self.assertEqual(app.orders()[-1], (50, 'Sell', 4, adverse - 1))
        app.broker.fill_working()
        app.query()
        app.trade()
        protection.assert_flat(self, app)
        self.assertEqual(len(app.broker.polls), polls)
