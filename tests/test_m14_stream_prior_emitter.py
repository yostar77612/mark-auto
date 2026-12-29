"""Native replay fence: distinguish a still shared/retired emitter from a virgin physical subscription."""

from datetime import timedelta
import unittest

import full_day_rehearsal as rh
from quantlab.trading.domain.models import Quote
from test_m14_stream_capacity import venue


class PriorEmitterControls(unittest.TestCase):
    def pair(self, b, code, at, price=20000, *, late=False):
        for group in ('tick', 'bidask'):
            kind = group + ('_stk' if code == '0050' else '_fop')
            row = b.raw(kind, code=code, at=at, price=price)
            self.assertTrue(b.push(kind, row, late=late, signature=1 if group == 'tick' else 2))

    def test_confirmed_shared_pair_needs_unambiguous_post_ack_source_and_receipt(self):
        b, owner, a, ids, codes = venue(self, 1, with_stock=True)
        terminal = owner.consumer('existing-screen')
        terminal.market_subscribe(b._contracts.get(codes[0]))
        terminal.market_subscribe(b._contracts.get(codes[1]))
        self.assertEqual(a.sync_quote_streams(ids), {})
        ack = b.clock.now()
        for offset in (0, 1, 2):
            b.clock.value = ack + timedelta(seconds=offset)
            for iid, code in zip(ids, codes):
                self.pair(b, code, b.clock.now(), late=True)
                self.assertIsNone(a.stream_quotes(ids)[iid])
        b.clock.value = ack + timedelta(seconds=3)
        for iid, code in zip(ids, codes):
            self.pair(b, code, b.clock.now(), price=20030)
            q = a.stream_quotes(ids)[iid]
            self.assertIsInstance(q, Quote)
            self.assertEqual((q.last, q.source_at, q.received_at), (rh.D(20030), b.clock.now(), b.clock.now()))
        self.assertEqual((b.logins, len(b.polls), b.requests, b.net()), (1, 0, 0, 0))

    def test_reacquired_same_code_does_not_admit_delayed_old_pair_then_accepts_later_wire_events(self):
        b, _, a, ids, codes = venue(self, 1)
        key, code = ids[0], codes[0]
        self.assertEqual(a.sync_quote_streams(ids), {})
        b.clock.value += timedelta(seconds=3)
        self.pair(b, code, b.clock.now())
        self.assertIsInstance(a.stream_quotes(ids)[key], Quote)
        self.assertEqual(a.sync_quote_streams(()), {})
        b.clock.value += timedelta(seconds=3)
        self.assertEqual(a.sync_quote_streams(ids), {})
        ack = b.clock.now()
        for offset in (-1, 0, 1, 2):
            # Raw SDK callbacks from the previous emitter can arrive late, and
            # the allowed clock discrepancy can make their source appear ahead.
            b.clock.value = ack + timedelta(seconds=max(offset, 0))
            self.pair(b, code, ack + timedelta(seconds=offset), 19000, late=True)
            self.assertIsNone(a.stream_quotes(ids)[key])
        b.clock.value = ack + timedelta(seconds=3)
        self.pair(b, code, b.clock.now(), 20030)
        q = a.stream_quotes(ids)[key]
        self.assertIsInstance(q, Quote)
        self.assertEqual((q.last, q.source_at, q.received_at), (rh.D(20030), b.clock.now(), b.clock.now()))
        self.assertEqual((b.logins, len(b.polls), b.requests, b.net()), (1, 0, 0, 0))


if __name__ == '__main__':
    unittest.main()
