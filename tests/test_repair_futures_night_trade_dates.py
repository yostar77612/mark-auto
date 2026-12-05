"""The night-session trade-date repair tool: which rows it rewrites, what it never touches, and that it leaves a clean store behind."""

from contextlib import closing, redirect_stdout
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from io import StringIO
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest import mock
from zoneinfo import ZoneInfo

from quantlab.trading.adapters.storage.kline_store import KlineStore
from quantlab.trading.domain.live_bars import LiveBar
from tools import repair_futures_night_trade_dates as tool


TAIPEI = ZoneInfo('Asia/Taipei')
BUGGY = date(2026, 1, 2)  # what next_trade_day answered for every evening before the verified 2026 calendar


def minute(instrument_id, local, trade_date, session, price='18000'):
    start = datetime(*local, tzinfo=TAIPEI)
    value = Decimal(price)
    return LiveBar(instrument_id, start, start + timedelta(minutes=1), trade_date, session, value, value, value, value, 7, final=True)


def day_minutes(instrument_id, *days):
    return tuple(minute(instrument_id, (d.year, d.month, d.day, 9, 0), d, 'DAY') for d in days)


TXF = 'TAIFEX:TXFR1'
CALENDAR = (
    date(2022, 3, 1),  # Tuesday
    date(2022, 3, 2),  # Wednesday; Thursday 2022-03-03 stands in for a holiday (no day session stored)
    date(2022, 3, 4),  # Friday
    date(2022, 3, 7),  # Monday
    date(2025, 12, 30),
    date(2025, 12, 31),
    date(2026, 1, 2),  # 2026-01-01 is a holiday
    date(2026, 1, 5),
)
# (Taipei time, stored trade_date, expected trade_date after the repair)
NIGHTS = (
    ((2022, 3, 1, 20, 0), BUGGY, date(2022, 3, 2)),  # evening part
    ((2022, 3, 2, 2, 0), BUGGY, date(2022, 3, 2)),  # small hours of the same session
    ((2022, 3, 2, 21, 0), BUGGY, date(2022, 3, 4)),  # the next day session is after the holiday
    ((2022, 3, 4, 22, 0), BUGGY, date(2022, 3, 7)),  # Friday evening -> Monday
    ((2022, 3, 5, 3, 0), BUGGY, date(2022, 3, 7)),  # Saturday small hours -> Monday
    ((2025, 12, 30, 21, 0), BUGGY, date(2025, 12, 31)),
    ((2025, 12, 31, 21, 0), BUGGY, date(2026, 1, 2)),  # New Year's Eve was already right
    ((2026, 1, 2, 21, 0), date(2026, 1, 5), date(2026, 1, 5)),  # inside the verified calendar: never touched
)


def build_store(path, *, nights=NIGHTS, calendar=CALENDAR, extra=()):
    with closing(KlineStore(path)) as store:
        store.upsert(day_minutes(TXF, *calendar) + tuple(minute(TXF, local, stored, 'NIGHT') for local, stored, _ in nights) + extra)
        store.mark_coverage(TXF, datetime(2022, 1, 1, tzinfo=timezone.utc), datetime(2026, 1, 6, tzinfo=timezone.utc))


def rows(path):
    with closing(sqlite3.connect(path)) as db:
        return db.execute('SELECT instrument_id, start_utc, trade_date, session, open, high, low, close, volume, source FROM bars_1m ORDER BY 1, 2').fetchall()


def run(context, *argv):
    out = StringIO()
    with mock.patch.object(tool, 'markauto_running', return_value=False), redirect_stdout(out):
        code = tool.main(['--context', str(context), *argv])
    return code, out.getvalue()


class RepairNightTradeDatesTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.context = Path(self.folder.name)
        self.path = self.context / 'market' / 'klines.sqlite3'
        self.path.parent.mkdir(parents=True)

    def night_dates(self):
        with closing(sqlite3.connect(self.path)) as db:
            stored = dict(db.execute("SELECT start_utc, trade_date FROM bars_1m WHERE session='NIGHT'").fetchall())
        return {datetime.fromisoformat(key).astimezone(TAIPEI).timetuple()[:5]: value for key, value in stored.items()}

    def test_dry_run_reports_and_changes_nothing(self):
        build_store(self.path)
        before = rows(self.path)
        code, out = run(self.context)
        self.assertEqual(0, code)
        self.assertEqual(before, rows(self.path))
        self.assertIn('要改 6 根', out)
        self.assertIn('2022-03-01 20:00 台北：2026-01-02 → 2022-03-02', out)
        self.assertIn('dry run', out)

    def test_commit_rewrites_only_buggy_night_rows_and_is_idempotent(self):
        build_store(self.path)
        before = rows(self.path)
        code, out = run(self.context, '--commit')
        self.assertEqual(0, code, out)
        self.assertEqual({local: expected.isoformat() for local, _, expected in NIGHTS}, self.night_dates())
        after = rows(self.path)
        # Only trade_date of night rows changed: day rows, prices, volumes and sources are identical.
        self.assertEqual(len(before), len(after))
        for old, new in zip(before, after):
            self.assertEqual(old[:2] + old[3:], new[:2] + new[3:])
            if old[3] == 'DAY':
                self.assertEqual(old, new)
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(1, db.execute('SELECT COUNT(*) FROM coverage').fetchone()[0])
            self.assertEqual(0, db.execute("SELECT COUNT(*) FROM meta WHERE key GLOB 'open:*'").fetchone()[0])
        wal = Path(str(self.path) + '-wal')
        self.assertTrue(not wal.exists() or wal.stat().st_size == 0)
        code, out = run(self.context, '--commit')
        self.assertEqual(0, code)
        self.assertIn('合計要改 0 根', out)
        self.assertEqual(after, rows(self.path))

    def test_repaired_store_reopens_and_groups_night_minutes_by_their_trading_date(self):
        build_store(self.path)
        run(self.context, '--commit')
        with closing(KlineStore(self.path)) as store:
            daily = store.read_daily(TXF, datetime(2022, 2, 28, tzinfo=TAIPEI), datetime(2022, 3, 8, tzinfo=TAIPEI))
        by_date = {bar.trade_date: bar.volume for bar in daily}
        # 2022-03-02 holds its day minute plus the two minutes of the night session that opened on 2022-03-01.
        self.assertEqual({date(2022, 3, 1): 7, date(2022, 3, 2): 21, date(2022, 3, 4): 14, date(2022, 3, 7): 21}, by_date)

    def test_refuses_while_markauto_runs(self):
        build_store(self.path)
        before = rows(self.path)
        out = StringIO()
        with mock.patch.object(tool, 'markauto_running', return_value=True), redirect_stdout(out):
            self.assertEqual(2, tool.main(['--context', str(self.context), '--commit']))
        self.assertIn('MarkAuto 正在執行', out.getvalue())
        self.assertEqual(before, rows(self.path))

    def test_refuses_to_write_while_a_store_holds_the_file_open(self):
        build_store(self.path)
        before = rows(self.path)
        store = KlineStore(self.path)  # an open store keeps its token until close()
        try:
            code, out = run(self.context, '--commit')
            dry_code, dry_out = run(self.context)  # a dry run only reads, so it still reports
        finally:
            store.close()
        self.assertEqual(2, code)
        self.assertIn('開啟中的標記', out)
        self.assertEqual(0, dry_code)
        self.assertIn('要改 6 根', dry_out)
        self.assertEqual(before, rows(self.path))

    def test_an_evening_far_from_any_stored_trading_date_is_left_alone(self):
        far = ((2021, 6, 1, 21, 0), BUGGY, BUGGY)  # the first stored day session is nine months later
        build_store(self.path, nights=NIGHTS + (far,))
        code, out = run(self.context, '--commit')
        self.assertEqual(0, code, out)
        self.assertIn('無法判定（14 天內找不到交易日）1 根', out)
        self.assertEqual(BUGGY.isoformat(), self.night_dates()[(2021, 6, 1, 21, 0)])

    def test_without_a_later_trading_date_the_next_weekday_is_used(self):
        nights = (((2022, 3, 4, 22, 0), BUGGY, date(2022, 3, 7)),)  # Friday evening, nothing stored afterwards
        build_store(self.path, nights=nights, calendar=(date(2022, 3, 3), date(2022, 3, 4)))
        code, out = run(self.context, '--commit')
        self.assertEqual(0, code, out)
        self.assertEqual({(2022, 3, 4, 22, 0): '2022-03-07'}, self.night_dates())

    def test_other_futures_count_towards_the_calendar_and_are_repaired_too(self):
        tmf = 'TAIFEX:TMFR1'
        extra = (minute(tmf, (2022, 3, 2, 21, 0), BUGGY, 'NIGHT'),)  # TMF holds no day session of its own here
        build_store(self.path, extra=extra)
        code, out = run(self.context, '--commit')
        self.assertEqual(0, code, out)
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual('2022-03-04', db.execute('SELECT trade_date FROM bars_1m WHERE instrument_id=?', (tmf,)).fetchone()[0])


if __name__ == '__main__':
    unittest.main()
