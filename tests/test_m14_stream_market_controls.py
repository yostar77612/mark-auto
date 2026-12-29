"""M14-A counterfactual venue traffic while real strategy positions, stop checks and account gates are active."""

from datetime import timedelta
import unittest

from quantlab.trading.domain.auto_cycle import quote_usable
from quantlab.trading.domain.notices import LIMIT_LOCKED
from test_m14_stream_protection import holding
import full_day_rehearsal as rh


class MarketControlsTests(unittest.TestCase):
    def unchanged(self, app, before):
        self.assertEqual(len(app.broker.polls), before, 'a market problem must not resume fixed snapshot polling')
        self.assertEqual(app.broker.requests, 2)
        self.assertEqual(app.broker.net(), 4)
        self.assertEqual([p.quantity for p in app.engine.state.positions if p.quantity], [4])

    def test_a4_forty_seconds_of_book_only_cannot_refresh_an_old_adverse_trade(self):
        app, adverse = holding(self)
        b = app.broker
        iid, before = app.spec.instrument_id, len(b.polls)
        # The stop has not evaluated this adverse trade yet. Only the book keeps changing after it.
        app.clock.value += timedelta(seconds=1)
        app.tick(adverse)
        last_trade = app.clock.now()
        b.stopped_streams.add('tick_fop')
        for s in range(1, 41):
            app.clock.value += timedelta(seconds=1)
            b.push('bidask_fop', b.raw('bidask_fop', price=adverse + s), signature=1 if s % 2 else 2)
        app.query()  # the account is fresh; only market evidence is too old
        app.trade()
        quote = app.engine.quotes.get(iid)
        if quote is not None:
            self.assertLessEqual(quote.source_at, last_trade)
        self.assertFalse(quote_usable(quote, app.clock.now()))
        self.unchanged(app, before)

    def test_a4_fresh_account_and_moving_book_cannot_open_on_a_stale_signal_trade(self):
        from m14_stream_fake import installed

        day, path = rh.TODAY, rh.day_path()
        app = installed(self)
        app.open_running(day, path)
        app.run(day, path, 1, 46)  # complete the actual AM entry signal candle (but not minute 46)
        self.assertEqual(app.orders(), [])
        self.assertEqual(rh.model_orders(day, path)[0][:3], (46, 'Buy', 4))
        before = len(app.broker.polls)
        last = app.clock.now()
        app.broker.stopped_streams.add('tick_fop')
        for second in range(1, 41):
            app.clock.value = last + timedelta(seconds=second)
            self.assertTrue(app.broker.push('bidask_fop', app.broker.raw('bidask_fop', price=20120 + second)))
        app.query()
        app.trade()
        self.assertFalse(quote_usable(app.engine.quotes.get(app.spec.instrument_id), app.clock.now()))
        self.assertEqual((len(app.broker.polls), app.broker.requests, app.broker.net()), (before, 1, 0))
        self.assertFalse(any(p.quantity for p in app.engine.state.positions))
        self.assertEqual(app.orders(), [])

    def test_a5_no_current_book_and_one_sided_markets_cannot_send_an_exit(self):
        app, adverse = holding(self)
        b = app.broker
        iid, before = app.spec.instrument_id, len(b.polls)
        app.clock.value += timedelta(seconds=31)  # age the old bid and ask
        b.stopped_streams.add('bidask_fop')
        self.assertTrue(b.push('tick_fop', b.raw('tick_fop', price=adverse)))
        app.query()
        app.trade()
        self.unchanged(app, before)
        b.stopped_streams.clear()
        for bid, ask in ((['0'], [str(adverse + 1)]), ([str(adverse - 1)], ['0'])):
            app.clock.value += timedelta(seconds=1)
            self.assertTrue(b.push('tick_fop', b.raw('tick_fop', price=adverse)))
            self.assertTrue(b.push('bidask_fop', b.raw('bidask_fop', bid_price=bid, ask_price=ask), signature=1))
            app.trade()
            self.assertEqual(app.bundle.manual_runtime.quote_refusals.get(iid), LIMIT_LOCKED)
            self.unchanged(app, before)

    def test_a6_trial_callbacks_must_not_trigger_the_real_stop(self):
        app, adverse = holding(self)
        b = app.broker
        iid, before = app.spec.instrument_id, len(b.polls)
        app.clock.value += timedelta(seconds=1)
        for kind in ('tick_fop', 'bidask_fop'):
            self.assertTrue(b.push(kind, b.raw(kind, price=adverse, simtrade=True)))
        app.trade()
        quote = app.engine.quotes.get(iid)
        self.assertTrue(quote is None or quote.last != rh.D(adverse))
        self.unchanged(app, before)

    def test_a7_reversed_and_duplicate_messages_do_not_reopen_a_stop(self):
        app, adverse = holding(self)
        b = app.broker
        iid, before = app.spec.instrument_id, len(b.polls)
        app.clock.value += timedelta(seconds=2)
        earlier = app.clock.now() - timedelta(seconds=1)
        for kind in ('bidask_fop', 'tick_fop'):
            b.delay(kind, b.raw(kind, price=adverse, at=earlier))
            b.delay(kind, b.raw(kind, price=20130))
            self.assertTrue(b.release(newest=True))
            self.assertTrue(b.release())
            # A repeated exchange timestamp carrying a different price cannot replace the accepted update.
            self.assertTrue(b.push(kind, b.raw(kind, price=adverse)))
        app.trade()
        quote = app.engine.quotes[iid]
        self.assertEqual((quote.last, quote.bid, quote.ask, quote.source_at), (rh.D(20130), rh.D(20129), rh.D(20131), app.clock.now()))
        self.unchanged(app, before)


if __name__ == '__main__':
    unittest.main()
