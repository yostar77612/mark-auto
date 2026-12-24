"""Sector minutes stored from empty broker answers are kept on disk and ignored by every reader."""

from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from quantlab.trading.adapters.storage.sector_minute_store import SectorMinuteStore
from quantlab.trading.application.sector_contracts import SectorHistoryQuery
from quantlab.trading.application.sector_minutes import MinuteAggregator, sector_history
from quantlab.trading.domain.sector_alerts import MinuteStat, SectorAlertParams

TAIPEI = timezone(timedelta(hours=8))


class StoredZeroMinuteTests(unittest.TestCase):
    """Minutes that earlier builds stored from empty answers stay on disk but are never read as data."""

    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = SectorMinuteStore(Path(self.temp.name).resolve() / 'minutes.sqlite3')
        self.addCleanup(self.store.close)

    def put(self, day, hour, minute, *, members=5, share=100, group='g1'):
        at = datetime(2026, 12, day, hour, minute, tzinfo=TAIPEI)
        self.store.append((MinuteStat(at.astimezone(timezone.utc), group, members * 10, members * 100, share, 0, 0, 0, 0, members, True),), at.date())

    def test_empty_days_do_not_push_real_days_out_of_the_five_day_baseline(self):
        self.put(10, 10, 0, share=300)
        for day in (14, 15, 16, 17, 18):
            self.put(day, 20, 0, members=0, share=0)
        self.assertEqual(self.store.share_baseline(date(2026, 12, 24), '10:00'), {'g1': (300, 1)})

    def test_replay_lists_neither_empty_minutes_nor_days_made_of_them(self):
        self.put(17, 3, 0, members=0, share=0)
        self.put(18, 10, 0)
        self.put(18, 10, 0, members=0, share=0, group='g2')  # a real minute of a group without quotes stays readable
        self.put(18, 15, 0, members=0, share=0)
        view = sector_history(self.store, SectorHistoryQuery('2026-12-18'), lambda group: group)
        self.assertEqual((view.days, view.minutes, view.minute), (('2026-12-18',), ('10:00',), '10:00'))
        self.assertEqual({row.group_id for row in view.rows}, {'g1', 'g2'})

    def test_empty_minutes_do_not_enter_the_burst_baseline_after_a_restart(self):
        for minute in range(3):
            self.put(24, 10, minute)
            self.put(24, 14, minute, members=0, share=0)
        minutes = MinuteAggregator(self.store, SectorAlertParams, lambda group: group)
        minutes.on_round(datetime(2026, 12, 24, 14, 30, tzinfo=TAIPEI), ())
        self.assertEqual(tuple(minutes._history['g1']), (50, 50, 50))


if __name__ == '__main__':
    unittest.main()
