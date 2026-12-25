"""M12-C: the K-line store is locked, or the market is out of reach for ten minutes, while the day runs."""

import sqlite3
from threading import enumerate as enumerate_threads
import unittest

import full_day_rehearsal as rehearsal

DAY = rehearsal.TODAY
ENTRY = (46, 'Buy', 4, 20121)  # its stop is 19921
INDEX = 'INDEX:IX0001'


def falling_path(first: int):
    """The model's day, but from minute ``first`` on the price is below the stop of the morning long."""
    path = list(rehearsal.day_path())
    path[first:] = [(19900, 19910, 19890, 19900)] * (len(path) - first)
    return path


class LockedStoreTests(unittest.TestCase):
    def test_a_store_locked_for_seconds_does_not_hold_back_the_stop_and_charts_resume(self):
        app, path = rehearsal.installed(self), falling_path(55)
        app.open_running(DAY, path)
        app.run(DAY, path, 1, 50)
        app.feed.trading = True  # from here on the charts write every finished minute to the store
        app.run(DAY, path, 50, 55)

        def stored(first, last):
            bars = app.bundle.kline_store.read(INDEX, rehearsal.minute_start(DAY, first), rehearsal.minute_start(DAY, last))
            return [rehearsal.minute_index(bar.start) for bar in bars]

        def poll_ends():
            for thread in enumerate_threads():
                if thread.name == 'markauto-market-poll':
                    thread.join(10)

        self.assertTrue(stored(50, 55))
        other = sqlite3.connect(app.root / 'market' / 'klines.sqlite3', isolation_level=None)
        self.addCleanup(other.close)
        other.execute('BEGIN IMMEDIATE')  # another writer; the blocked poll waits out the two second busy timeout, and no round waits for it
        with self.assertLogs('quantlab.trading.runtime.server', 'ERROR') as logged:
            app.run(DAY, path, 55, 58)
            poll_ends()
            app.trade()  # the first round after the poll has failed hears of it
        other.execute('ROLLBACK')
        poll_ends()  # these minutes pass in no time; the waiting poll would find them all over

        self.assertIn('market poll failed', logged.output[0])
        self.assertEqual(app.orders(), [ENTRY, (55, 'Sell', 4, 19899)])  # while the charts still waited
        self.assertEqual(app.broker.net(), 0)
        self.assertEqual(app.broker.requests, 3)  # the test order, the entry, the stop
        self.assertIn('automatic_market_gap', app.automatic().reasons)  # new entries wait for the owner
        app.run(DAY, path, 58, 63)
        self.assertTrue(stored(59, 63))


class TenMinuteOutageTests(unittest.TestCase):
    def test_no_entry_is_made_across_an_outage_without_the_owner(self):
        app, path = rehearsal.installed(self), rehearsal.day_path()
        app.open_running(DAY, path)
        app.run(DAY, path, 1, 34)
        app.broker.offline = True
        app.run(DAY, path, 34, 44)
        app.broker.offline = False
        app.run(DAY, path, 44, 60)

        self.assertEqual(rehearsal.model_orders(DAY, path)[0], ENTRY)  # with every minute there it would have entered
        self.assertEqual(app.orders(), [])
        self.assertEqual(app.broker.requests, 1)
        self.assertTrue(app.automatic().auto_paused)
        self.assertIn('preflight_market', app.automatic().reasons)

    def test_a_stop_crossed_during_the_outage_is_sent_once_after_it(self):
        app, path = rehearsal.installed(self), falling_path(56)
        app.open_running(DAY, path)
        app.run(DAY, path, 1, 55)
        app.broker.offline = True
        app.run(DAY, path, 55, 65)
        self.assertEqual(app.broker.requests, 2)  # the test order and the entry
        app.broker.offline = False
        app.run(DAY, path, 65, 70)

        self.assertEqual(app.orders(), [ENTRY, (65, 'Sell', 4, 19899)])
        self.assertEqual(app.broker.requests, 3)
        self.assertEqual(app.broker.net(), 0)


if __name__ == '__main__':
    unittest.main()
