"""A5-A7: native stock/future payloads at calendar, suspension, freshness and clock boundaries."""

from datetime import timedelta
import unittest

import full_day_rehearsal as rh
from quantlab.trading.domain.models import Quote
from test_m14_stream_capacity import venue


class RawSessionTests(unittest.TestCase):
    def setUp(self):
        self.b, _, self.a, self.ids, self.codes = venue(self, 1, with_stock=True, declared_night=True)
        self.assertEqual(self.a.sync_quote_streams(self.ids), {})

    def emit(self, slot, lane, *, seconds=0, signature=2, **fields):
        kind = lane + ('_fop' if slot == 0 else '_stk')
        row = self.b.raw(kind, code=self.codes[slot], at=self.b.clock.now() + timedelta(seconds=seconds), **fields)
        self.assertTrue(self.b.push(kind, row, signature=signature))

    def result(self, slot):
        return self.a.stream_quotes(self.ids)[self.ids[slot]]

    def tearDown(self):
        self.assertEqual((self.b.logins, len(self.b.polls), self.b.requests, self.b.net()), (1, 0, 0, 0))

    def test_a5_a6_suspended_stock_invalidates_only_that_symbol_and_both_halves_must_recover(self):
        for slot in (0, 1):
            self.emit(slot, 'tick', signature=1)
            self.emit(slot, 'bidask', signature=2)
            self.assertIsInstance(self.result(slot), Quote)
        self.b.clock.value += timedelta(seconds=1)
        self.emit(1, 'bidask', signature=1, suspend=True)
        self.assertIsNone(self.result(1))
        self.assertIsInstance(self.result(0), Quote)
        self.b.clock.value += timedelta(seconds=1)
        self.emit(1, 'tick', signature=2)
        self.assertIsNone(self.result(1))
        self.emit(1, 'bidask', signature=1)
        self.assertEqual(self.result(1).source_at, self.b.clock.now())

    def test_a6_futures_night_never_makes_the_closed_stock_or_prior_day_session_tradable(self):
        for slot in (0, 1):
            self.emit(slot, 'tick')
            self.emit(slot, 'bidask')
            self.assertEqual(self.result(slot).session, 'DAY')
        self.b.clock.value = rh.taipei(rh.TODAY, 17)
        self.assertIsNone(self.result(0))
        self.assertIsNone(self.result(1))
        for slot in (0, 1):
            self.emit(slot, 'tick')
            self.emit(slot, 'bidask')
        self.assertEqual(self.result(0).session, 'NIGHT')
        self.assertIsNone(self.result(1))

    def test_a6_stock_preopen_and_postclose_never_create_an_executable_quote(self):
        for hour, minute in [(8, 30), (14, 0)]:
            self.b.clock.value = rh.taipei(rh.TODAY, hour, minute)
            for lane in ('tick', 'bidask'):
                self.emit(1, lane)
            self.assertIsNone(self.result(1))

    def test_a7_clock_leading_book_waits_one_or_two_seconds_but_three_is_refused(self):
        for lead in (1, 2):
            with self.subTest(seconds=lead):
                start = self.b.clock.now()
                self.emit(0, 'tick')
                self.emit(0, 'bidask', seconds=lead)
                before = self.result(0)
                # An older still-valid book is allowed, but never admit a future-dated book early.
                self.assertTrue(before is None or before.source_at < start)
                self.b.clock.value = start + timedelta(seconds=lead)
                q = self.result(0)
                self.assertIsInstance(q, Quote)
                self.assertEqual((q.source_at, q.received_at), (start, start))
                self.b.clock.value += timedelta(seconds=1)
        self.emit(0, 'tick')
        self.emit(0, 'bidask', seconds=3)
        self.b.clock.value += timedelta(seconds=3)
        self.assertIsNone(self.result(0))


if __name__ == '__main__':
    unittest.main()
