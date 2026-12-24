"""The broker's daily market-data traffic: empty answers are failures, the day's rounds are budgeted, work resumes by itself."""

from contextlib import closing
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

from quantlab.trading.adapters.shioaji.snapshot_poller import ShioajiSnapshotSource
from quantlab.trading.adapters.storage.kline_store import KlineStore
from quantlab.trading.application.codec import dumps, loads
from quantlab.trading.application.history_sync import HistorySync
from quantlab.trading.application.sector_contracts import SectorBoardView
from quantlab.trading.application.sector_service import SectorService, in_session
from quantlab.trading.application.stock_screener import SCREENER_PRIORITY
from quantlab.trading.domain.sector import QuoteRow
from quantlab.trading.domain.validation import DomainError
from quantlab.trading.domain.watch import WatchInstrument, WatchKind
from quantlab.trading.ports.history import HistoryUsage

import quantlab.trading.runtime.protocol  # noqa: F401  (registers wire types)

TAIPEI = timezone(timedelta(hours=8))
MB = 1024 * 1024
LIMIT = 500 * MB
OPEN = datetime(2026, 12, 24, 10, 0, tzinfo=TAIPEI)  # a Thursday, in session
STOCKS = 1998


def stock(code):
    return WatchInstrument(f'TWSE:{code}', WatchKind.STOCK, 'TSE', code, 'N' + code, '24')


def quote(code, at, amount=100):
    return QuoteRow(code, Decimal(100), Decimal(1), '', 1000, amount, Decimal(1), at)


class Source:
    def __init__(self, rows=()):
        self.rows, self.connected, self.calls = list(rows), True, 0

    def snapshots(self, instruments):
        self.calls += 1
        return tuple(self.rows)


class EmptyRoundTests(unittest.TestCase):
    """The broker answers an exhausted quota with empty lists, never with an error."""

    def setUp(self):
        self.now = OPEN
        self.source = Source([quote('2330', OPEN), quote('2454', OPEN)])
        self.service = SectorService(lambda: (stock('2330'), stock('2454')), self.source, lambda: self.now)
        self.rounds = []
        self.service.on_round = lambda now, stats: self.rounds.append(now) or ()

    def test_an_empty_answer_keeps_the_last_round_and_is_shown_as_expired_not_as_a_closed_market(self):
        self.service.refresh()
        self.source.rows = []
        self.now = OPEN + timedelta(minutes=2)
        self.service.refresh()
        view = self.service.board()
        self.assertEqual((view.state, view.failed, view.stock_count, view.data_at), ('STALE', True, 2, OPEN))
        self.assertEqual(view.notice, 'NO_DATA')
        self.assertTrue(view.groups)
        self.assertEqual(self.rounds, [OPEN])  # nothing reached the minutes, the screener or the alerts

    def test_an_empty_answer_outside_the_session_is_not_stored_either(self):
        self.source.rows = []
        self.now = OPEN.replace(hour=20)
        self.service.refresh()
        self.assertEqual(self.rounds, [])
        self.assertEqual((self.service.board().state, self.service.board().failed), ('EMPTY', True))

    def test_empty_answers_do_not_poll_all_night(self):
        self.source.rows = []
        self.now = OPEN.replace(hour=13, minute=36)
        end = OPEN.replace(hour=7, minute=59) + timedelta(days=1)
        while self.now < end:
            if self.service.due():
                self.service.refresh()
            self.now += timedelta(seconds=10)
        self.assertLessEqual(self.source.calls, 8)
        self.source.rows = [quote('2330', OPEN)]
        self.now = end + timedelta(minutes=2)  # the traffic is back at 08:00 and so is the board
        self.assertTrue(self.service.due())

    def test_repeated_failures_in_session_back_off_but_retry_within_a_minute(self):
        self.source.rows = []
        times = []
        for _ in range(60):
            if self.service.due():
                times.append(self.now)
                self.service.refresh()
            self.now += timedelta(seconds=10)
        self.assertEqual(times[1] - times[0], timedelta(seconds=10))
        gaps = [second - first for first, second in zip(times, times[1:])]
        self.assertGreaterEqual(gaps[-1], timedelta(seconds=30))
        self.assertLessEqual(max(gaps), timedelta(minutes=1))
        self.source.rows = [quote('2330', self.now)]
        self.now += timedelta(minutes=1)
        self.service.refresh()
        self.assertEqual((self.service.board().state, self.service.board().failed, self.service.board().notice), ('LIVE', False, ''))
        self.assertTrue(self.service.due())

    def test_a_round_that_runs_dry_half_way_is_a_failed_round_not_a_smaller_market(self):
        codes = tuple(stock(str(1000 + index)) for index in range(1100))
        batches = []

        def snapshots(contracts):
            batches.append(len(contracts))
            if len(batches) > 1:
                return []
            stamp = int(OPEN.timestamp() * 1e9)
            fields = dict(close=100, change_rate=1, change_type='Up', volume_ratio=1, ts=stamp, total_amount=1, total_volume=1)
            return [SimpleNamespace(code=contract.code, **fields) for contract in contracts]

        facade = SimpleNamespace(market_contract=lambda code: SimpleNamespace(code=code), snapshots=snapshots)
        source = ShioajiSnapshotSource(SimpleNamespace(connected=True, facade=facade))
        with self.assertRaises(DomainError):
            source.snapshots(codes)


class PolicyTests(unittest.TestCase):
    def pace(self, used, now=OPEN, *, limit=LIMIT, wanted=10, stocks=STOCKS):
        from quantlab.trading.domain.market_quota import snapshot_pace

        return snapshot_pace(used, limit, stocks, now, wanted)

    def test_a_fresh_smallest_tier_starts_at_thirty_seconds_and_a_larger_tier_keeps_the_chosen_pace(self):
        early = OPEN.replace(hour=8, minute=55)
        self.assertEqual(self.pace(0, early), 30)
        self.assertEqual(self.pace(0, early, limit=2048 * MB), 10)
        self.assertEqual(self.pace(0, early, stocks=100, wanted=7), 7)

    def test_the_user_pace_is_never_made_faster(self):
        self.assertEqual(self.pace(0, OPEN.replace(hour=13, minute=30), wanted=25), 25)

    def test_snapshots_stop_at_their_reserve_and_the_closing_round_at_the_history_reserve(self):
        self.assertIsNone(self.pace(int(LIMIT * 0.71)))
        evening = OPEN.replace(hour=13, minute=36)
        self.assertEqual(self.pace(int(LIMIT * 0.71), evening), 10)
        self.assertIsNone(self.pace(int(LIMIT * 0.91), evening))

    def test_optional_downloads_leave_room_for_the_rest_of_the_session(self):
        from quantlab.trading.domain.market_quota import downloads_allowed

        early, late = OPEN.replace(hour=8, minute=55), OPEN.replace(hour=14)
        self.assertTrue(downloads_allowed(0, LIMIT, STOCKS, early))
        self.assertFalse(downloads_allowed(int(LIMIT * 0.30), LIMIT, STOCKS, early))
        self.assertTrue(downloads_allowed(int(LIMIT * 0.75), LIMIT, STOCKS, late))
        self.assertFalse(downloads_allowed(int(LIMIT * 0.81), LIMIT, STOCKS, late))

    def test_the_traffic_day_turns_at_eight(self):
        from quantlab.trading.domain.market_quota import next_reset, traffic_day

        self.assertEqual(traffic_day(OPEN.replace(hour=7, minute=59)), date(2026, 12, 23))
        self.assertEqual(traffic_day(OPEN.replace(hour=8)), date(2026, 12, 24))
        self.assertEqual(next_reset(OPEN.replace(hour=7)), OPEN.replace(hour=8))
        friday = OPEN + timedelta(days=1)
        self.assertEqual(next_reset(friday), datetime(2026, 12, 28, 8, tzinfo=TAIPEI))  # the broker resets on trading days


class ServiceQuotaTests(unittest.TestCase):
    def setUp(self):
        self.now, self.used = OPEN, 0
        self.stocks = tuple(stock(str(1000 + index)) for index in range(STOCKS))
        self.source = Source([quote('1000', OPEN)])
        self.service = SectorService(lambda: self.stocks, self.source, lambda: self.now)
        self.service.usage = lambda: None if self.used is None else HistoryUsage(self.used, LIMIT)

    def test_a_slowed_board_names_its_pace_and_stays_live_between_two_rounds(self):
        self.used = 200 * MB
        self.service.refresh()
        view = self.service.board()
        self.assertEqual((view.state, view.interval_seconds, view.notice), ('LIVE', 60, 'QUOTA_SLOWED'))
        self.now += timedelta(seconds=65)
        self.assertEqual(self.service.board().state, 'LIVE')
        self.now += timedelta(seconds=30)
        self.assertEqual(self.service.board().state, 'STALE')

    def test_a_paused_board_asks_for_nothing_and_names_the_reset(self):
        self.service.refresh()
        self.used = 400 * MB
        self.now += timedelta(minutes=2)
        self.service.refresh()
        self.assertEqual(self.source.calls, 1)
        view = self.service.board()
        self.assertEqual((view.state, view.notice, view.stock_count), ('STALE', 'QUOTA_PAUSED', 1))
        self.assertEqual(view.resume_at, OPEN.replace(hour=8) + timedelta(days=1))
        self.assertEqual(loads(dumps(view)), view)
        self.assertFalse(self.service.due())

    def test_unreadable_usage_is_counted_locally_against_the_smallest_tier(self):
        self.used = None
        self.service.refresh()
        self.assertEqual(self.service.board().interval_seconds, 30)
        for _ in range(500):
            self.now += timedelta(seconds=1)
            self.service.refresh()
        self.assertLess(self.source.calls, 420)
        self.assertEqual(self.service.board().notice, 'QUOTA_PAUSED')

    def test_a_slowed_pace_does_not_speed_up_again_during_the_same_session(self):
        self.used = 200 * MB
        self.service.refresh()
        self.now = OPEN.replace(hour=12)  # what is left would now allow thirty seconds
        self.service.refresh()
        self.assertEqual(self.service.board().interval_seconds, 60)

    def test_a_new_chosen_interval_or_a_new_day_is_not_held_to_the_slower_pace(self):
        self.source.rows = [quote('1000', OPEN)]
        self.service.usage = lambda: HistoryUsage(0, 100 * LIMIT)
        self.service.interval_seconds = 30
        self.service.refresh()
        self.service.interval_seconds = 10
        self.service.refresh()
        self.assertEqual((self.service.board().interval_seconds, self.service.board().notice), (10, ''))
        self.used, self.service.usage = 200 * MB, lambda: HistoryUsage(self.used, LIMIT)
        self.service.refresh()
        self.assertEqual(self.service.board().interval_seconds, 60)
        self.used, self.now = 0, OPEN.replace(hour=9) + timedelta(days=1)
        self.service.refresh()
        self.assertEqual(self.service.board().interval_seconds, 30)

    def test_slowed_rounds_land_once_in_every_minute(self):
        self.used = 200 * MB
        self.service.refresh()
        self.now += timedelta(seconds=self.service.next_wait(0))
        self.assertEqual(self.now.second, 40)
        self.assertEqual(self.service.next_wait(0), 60)

    def test_the_views_carry_a_known_notice_only(self):
        with self.assertRaises(DomainError):
            SectorBoardView('LIVE', notice='vendor text')


class Broker:
    """A broker with one daily quota: measured bytes per row, empty answers beyond it, a reset at 08:00."""

    ROW, BAR = 450, 120

    def __init__(self, clock, rows):
        self.clock, self.rows, self.connected = clock, rows, True
        self.day, self.used, self.rounds, self.bars = None, LIMIT, [], []

    def _roll(self):
        now = self.clock()
        day = (now - timedelta(hours=8)).date()
        if self.day is not None and day != self.day:
            self.used = 0
        self.day = day

    def usage(self):
        self._roll()
        return HistoryUsage(self.used, LIMIT)

    def spend(self, size):
        self._roll()
        if self.used >= LIMIT:
            return False
        self.used += size
        return True

    def snapshots(self, instruments):
        if not self.spend(len(instruments) * self.ROW):
            return ()
        self.rounds.append(self.clock())
        return tuple(replace(row, at=self.clock()) for row in self.rows)

    def history(self, instrument, start, end):
        if self.spend(int((end - start) / timedelta(days=7) * 5 * 270 * self.BAR)):
            self.bars.append((self.clock(), instrument.code))
        return ()


class WholeDayTests(unittest.TestCase):
    def test_the_smallest_tier_lasts_the_whole_day_with_downloads_and_an_overnight_start_on_an_empty_quota(self):
        from quantlab.trading.domain.market_quota import downloads_allowed

        now = [OPEN.replace(hour=7, minute=39)]
        stocks = tuple(stock(str(1000 + index)) for index in range(STOCKS))
        broker = Broker(lambda: now[0], (quote('1000', OPEN), quote('1001', OPEN)))
        service = SectorService(lambda: stocks, broker, lambda: now[0], concepts=lambda: ())
        service.usage = broker.usage
        accepted, lowest, at_close, notices, paces = [], LIMIT, None, set(), []
        service.on_round = lambda moment, stats: accepted.append(moment) or ()
        with TemporaryDirectory() as folder, closing(KlineStore(Path(folder) / 'klines.sqlite3')) as store:
            sync = HistorySync(store, broker, now=lambda: now[0], clock=lambda: now[0].timestamp(), wait=lambda seconds: None, autostart=False)
            sync.optional_allowed = lambda usage: downloads_allowed(usage.used_bytes, usage.limit_bytes, STOCKS, now[0])
            for index in range(5):  # the watchlist and the strategy future after a day away
                sync.request(stock(str(2000 + index)), now[0] - timedelta(days=2), now[0], index)
            surged, next_round, end = False, now[0], OPEN.replace(hour=7, minute=30) + timedelta(days=1)
            while now[0] < end:
                sync.resume_if_new_day()
                while sync.run_next():
                    pass
                if now[0] >= next_round:
                    if service.due():
                        service.refresh()
                    next_round = now[0] + timedelta(seconds=max(1, service.next_wait(0)))
                if not surged and now[0] >= OPEN.replace(hour=9, minute=10):
                    surged = True
                    for index in range(14):  # fourteen surging stocks ask for a year each
                        sync.request(stock(str(1100 + index)), now[0] - timedelta(days=365), OPEN - timedelta(hours=21), SCREENER_PRIORITY)
                if now[0] >= OPEN.replace(hour=8):
                    lowest = min(lowest, LIMIT - broker.used)
                if in_session(now[0]):
                    notices.add(service.board().notice)
                    paces.append(service.board().interval_seconds)
                    at_close = broker.used
                now[0] += timedelta(seconds=1 if in_session(now[0]) else 5)
            sync.close()
        session = [moment for moment in accepted if in_session(moment)]
        minutes = {moment.strftime('%H:%M') for moment in session}
        wanted = {(OPEN.replace(hour=8, minute=56) + timedelta(minutes=index)).strftime('%H:%M') for index in range(279)}
        self.assertEqual(wanted - minutes, set())  # every minute of the session has its round
        self.assertEqual(notices, {'QUOTA_SLOWED'})
        self.assertEqual(list(dict.fromkeys(paces)), [30, 60])
        self.assertEqual(paces, sorted(paces))  # slowed once, never back and forth
        self.assertLessEqual(max(second - first for first, second in zip(session, session[1:])), timedelta(seconds=61))
        self.assertLessEqual(at_close, LIMIT * 0.71)
        self.assertGreaterEqual(lowest, LIMIT * 0.10)
        needed = [moment for moment, code in broker.bars if code.startswith('200')]
        self.assertLess(max(needed), OPEN.replace(hour=8, minute=15))  # no restart needed after the 07:39 pause
        self.assertEqual(sync.state().pending, 0)  # the held downloads finished after the close
        self.assertTrue(any(moment > OPEN.replace(hour=13, minute=35) for moment, code in broker.bars if code.startswith('11')))
        self.assertLessEqual(len([moment for moment in broker.rounds if not in_session(moment)]), 3)


if __name__ == '__main__':
    unittest.main()
