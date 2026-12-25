"""Offline persistence, successful-query coverage and recovery contracts."""

from dataclasses import replace
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
import sqlite3
import tempfile
from threading import Event, Thread
from time import monotonic, sleep
import unittest
from unittest.mock import Mock, patch
import unittest.mock

from quantlab.trading.adapters.storage import kline_store as kline_store_module
from quantlab.trading.adapters.storage.kline_store import KlineStore
from quantlab.trading.domain.live_bars import LiveBar
from quantlab.trading.domain.validation import DomainError
from quantlab.trading.ports.history import StoreUnavailable

START = datetime(2026, 10, 30, 1, tzinfo=timezone.utc)


def minute(offset=0, close='10.123456789123456789'):
    start = START + timedelta(minutes=offset)
    price = Decimal(close)
    return LiveBar('TWSE:2330', start, start + timedelta(minutes=1), date(2026, 10, 30), 'REGULAR', price, price, price, price, 12, final=True)


class KlineStoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / 'market' / 'klines.sqlite3'
        self.store = KlineStore(self.path)

    def tearDown(self):
        self.store.close()
        self.temp.cleanup()

    def test_minute_extent_gives_first_last_and_coverage_end_without_counting(self):
        self.assertIsNone(self.store.minute_extent('TWSE:2330'))
        self.store.upsert((minute(0), minute(5), minute(2)))
        extent = self.store.minute_extent('TWSE:2330')
        self.assertEqual(extent[:2], (minute(0).start, minute(5).start))
        self.assertIsNone(extent[2])  # nothing marked as covered yet
        self.store.mark_coverage('TWSE:2330', minute(0).start, minute(5).end)
        self.assertEqual(self.store.minute_extent('TWSE:2330')[2], minute(5).end)
        self.assertIsNone(self.store.minute_extent('TWSE:2317'))

    def vm_steps(self, instrument_id):
        steps = []
        self.store._db.set_progress_handler(lambda: steps.append(1) and 0, 1)
        try:
            self.store.minute_extent(instrument_id)
        finally:
            self.store._db.set_progress_handler(None, 0)
        return len(steps)

    def test_minute_extent_does_constant_work_however_many_bars_an_instrument_has(self):
        self.store.upsert(tuple(replace(minute(offset), instrument_id='TWSE:1101') for offset in range(2000)))
        small = self.vm_steps('TWSE:1101')
        self.store.upsert(tuple(replace(minute(offset), instrument_id='TWSE:1101') for offset in range(2000, 20000)))
        large = self.vm_steps('TWSE:1101')
        self.assertLess(small, 200)  # a pair of index seeks, not a walk over 2,000 rows
        self.assertLessEqual(large, small + 20)  # ten times the rows, the same work

    def test_instrument_ids_match_the_full_union_scan_for_minute_and_daily_rows(self):
        self.assertEqual(self.store.instrument_ids(), ())
        for instrument, offsets in (('TWSE:2330', range(5)), ('TPEX:6488', range(3)), ('INDEX:IX0001', range(2)), ('TWSE:1101', range(1))):
            self.store.upsert(tuple(replace(minute(offset), instrument_id=instrument) for offset in offsets))
        with self.store._db:
            for instrument in ('TWSE:2330', 'TWSE:0050', 'TWSE:9999'):
                self.store._db.execute('INSERT INTO bars_1d VALUES(?,?,?,?,?,?,?,?,?)', (instrument, '2026-10-29', '1', '1', '1', '1', 1, 'digest', 'OFFICIAL'))
        union = tuple(
            row[0] for row in self.store._db.execute('SELECT instrument_id FROM bars_1m UNION SELECT instrument_id FROM bars_1d ORDER BY instrument_id')
        )
        self.assertEqual(self.store.instrument_ids(), union)
        self.assertEqual(union, ('INDEX:IX0001', 'TPEX:6488', 'TWSE:0050', 'TWSE:1101', 'TWSE:2330', 'TWSE:9999'))

    def test_decimal_roundtrip_sorted_half_open_read_and_last(self):
        self.store.upsert((minute(2), minute(0), minute(1)))
        self.assertEqual(self.store.read('TWSE:2330', START, START + timedelta(minutes=2)), (minute(0), minute(1)))
        self.assertEqual(self.store.last_bar('TWSE:2330'), minute(2))
        self.assertIsNone(self.store.last_bar('TWSE:9999'))
        self.store.close()
        self.store = KlineStore(self.path)
        self.assertEqual(self.store.last_bar('TWSE:2330').close, Decimal('10.123456789123456789'))

    def test_repeated_reads_decode_only_new_or_upserted_rows_and_match_a_fresh_store(self):
        import quantlab.trading.adapters.storage.kline_store as module

        self.store.upsert(tuple(minute(offset) for offset in range(10)), source='LIVE_TICKS')
        hour = timedelta(hours=1)
        self.assertEqual(len(self.store.read_cached('TWSE:2330', START, START + hour)), 10)
        decoded = []
        original = module._decode

        def counting(row):
            decoded.append(row[1])
            return original(row)

        with unittest.mock.patch.object(module, '_decode', counting):
            # Nothing changed: the sliding window decodes nothing again.
            self.assertEqual(len(self.store.read_cached('TWSE:2330', START, START + hour + timedelta(seconds=5))), 10)
            self.assertEqual(decoded, [])
            # An official correction of an old bar and a new bar: only rows from the corrected bar on are decoded.
            self.store.upsert((minute(3, close='20'),))
            self.store.upsert((minute(10, close='21'),), source='LIVE_TICKS')
            # A live bar never replaces an official one; the read must still show the official price.
            self.store.upsert((minute(3, close='30'),), source='LIVE_TICKS')
            bars = self.store.read_cached('TWSE:2330', START + timedelta(minutes=1), START + hour + timedelta(seconds=10))
            self.assertEqual(len(decoded), 8)
        self.assertEqual([bar.start for bar in bars], [minute(offset).start for offset in range(1, 11)])
        self.assertEqual(bars[2].close, Decimal('20'))
        self.assertEqual(bars[-1].close, Decimal('21'))
        # A range ending earlier than the cached one is a plain read; every answer equals a fresh store's.
        # A narrow read that ends before a later correction keeps that correction pending for the next wide read.
        self.store.upsert((minute(8, close='40'),))
        self.assertEqual(len(self.store.read_cached('TWSE:2330', START, START + timedelta(minutes=5))), 5)
        self.assertEqual(self.store.read_cached('TWSE:2330', START, START + hour + timedelta(seconds=20))[8].close, Decimal('40'))
        with closing(KlineStore(self.path)) as fresh:
            self.assertEqual(
                self.store.read_cached('TWSE:2330', START, START + timedelta(minutes=4)), fresh.read('TWSE:2330', START, START + timedelta(minutes=4))
            )
            self.assertEqual(self.store.read_cached('TWSE:2330', START, START + hour), fresh.read('TWSE:2330', START, START + hour))

    def test_cached_reads_evict_oldest_with_pending_upserts_and_plain_reads_never_fill_the_cache(self):
        hour = timedelta(hours=1)

        def bars(code, offsets, close='10'):
            return tuple(replace(minute(offset, close), instrument_id='TWSE:' + code) for offset in offsets)

        codes = [str(2300 + index) for index in range(7)]
        for code in codes:
            self.store.upsert(bars(code, range(3)), source='LIVE_TICKS')
        self.store.read('TWSE:' + codes[0], START, START + hour)
        self.assertEqual(self.store._recent, {})
        for code in codes:
            self.store.read_cached('TWSE:' + code, START, START + hour)
            # Every cached instrument keeps receiving live minutes, as during market hours.
            for other in codes:
                self.store.upsert(bars(other, (3,), close='11'), source='LIVE_TICKS')
        self.assertLessEqual(len(self.store._recent), 4)
        self.assertTrue(set(self.store._dirty) <= set(self.store._recent))
        with closing(KlineStore(self.path)) as fresh:
            for code in codes:
                self.assertEqual(self.store.read_cached('TWSE:' + code, START, START + hour), fresh.read('TWSE:' + code, START, START + hour))

    def test_cached_reads_follow_rows_written_by_another_connection(self):
        window = START, START + timedelta(hours=1)
        self.store.upsert((minute(0), minute(1)), source='LIVE_TICKS')
        for number, (read, more) in enumerate(((self.store.read_cached, ()), (self.store.read_watched, (('TWSE:2330',),)))):
            with self.subTest(read.__name__):
                self.assertEqual(read('TWSE:2330', *window, *more), self.store.read('TWSE:2330', *window))
                with closing(KlineStore(self.path)) as other:
                    other.upsert((minute(0, close=str(50 + number)), minute(2 + number)))
                bars = read('TWSE:2330', *window, *more)
                self.assertEqual((len(bars), bars[0].close), (3 + number, Decimal(50 + number)))

    def test_official_history_overwrites_live_and_live_cannot_overwrite_official(self):
        self.store.upsert((minute(close='11'),), source='LIVE_TICKS')
        self.store.upsert((minute(close='12'),), source='SHIOAJI_KBARS')
        self.store.upsert((minute(close='13'),), source='LIVE_TICKS')
        self.assertEqual(self.store.last_bar('TWSE:2330').close, Decimal('12'))
        self.store.upsert((minute(close='14'),))
        self.assertEqual(self.store.last_bar('TWSE:2330').close, Decimal('14'))

    def test_coverage_includes_empty_holidays_and_merges_adjacency(self):
        day = timedelta(days=1)
        self.store.mark_coverage('TWSE:2330', START + day, START + day * 2)
        self.store.mark_coverage('TWSE:2330', START + day * 3, START + day * 4)
        self.assertEqual(
            self.store.missing_ranges('TWSE:2330', START, START + day * 5),
            ((START, START + day), (START + day * 2, START + day * 3), (START + day * 4, START + day * 5)),
        )
        self.store.mark_coverage('TWSE:2330', START + day * 2, START + day * 3)
        self.store.mark_coverage('TWSE:2330', START, START + day)
        self.assertEqual(self.store.missing_ranges('TWSE:2330', START, START + day * 4), ())
        self.assertEqual(self.store.read('TWSE:2330', START, START + day * 4), ())
        self.assertEqual(self.store.missing_ranges('TWSE:9999', START, START + day), ((START, START + day),))
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM coverage').fetchone(), (1,))

    def test_query_counter_is_durable_and_scoped_to_day(self):
        self.store.record_queried_bars(START.date(), 12)
        self.store.record_queried_bars(START.date(), 3)
        self.store.close()
        self.store = KlineStore(self.path)
        self.assertEqual(self.store.queried_bars(START.date()), 15)
        self.assertEqual(self.store.queried_bars(START.date() + timedelta(days=1)), 0)

    def test_corruption_preserved_and_rebuilt_with_warning(self):
        self.store.close()
        self.path.write_bytes(b'not a database; preserve these user bytes')
        self.store = KlineStore(self.path)
        self.assertEqual(self.store.warning_code, 'kline_store_unavailable')
        self.assertEqual(self.store.recovered_path.read_bytes(), b'not a database; preserve these user bytes')
        self.assertIsNone(self.store.last_bar('TWSE:2330'))
        self.store.upsert((minute(),))
        self.assertEqual(self.store.last_bar('TWSE:2330'), minute())

    def test_unknown_schema_preserves_existing_user_data(self):
        self.store.upsert((minute(),))
        self.store.close()
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("UPDATE meta SET value='99' WHERE key='schema_version'")
            db.commit()
        self.store = KlineStore(self.path)
        with closing(sqlite3.connect(self.store.recovered_path)) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM bars_1m').fetchone(), (1,))
            self.assertEqual(db.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone(), ('99',))

    def test_input_boundary_rejects_forming_nan_float_naive_and_bad_ohlc_atomically(self):
        invalid = (
            replace(minute(), final=False),
            replace(minute(), incomplete=True),
            replace(minute(), open=Decimal('NaN')),
            replace(minute(), close=10.0),
            replace(minute(), start=START.replace(tzinfo=None)),
            replace(minute(), high=Decimal('1')),
            replace(minute(), volume=True),
            replace(minute(), end=START + timedelta(minutes=2)),
        )
        for bar in invalid:
            with self.subTest(bar=bar), self.assertRaises(DomainError):
                self.store.upsert((minute(1), bar))
        self.assertIsNone(self.store.last_bar('TWSE:2330'))

    def test_utc_normalization_keeps_offsets_from_creating_duplicate_minutes(self):
        taipei = timezone(timedelta(hours=8))
        bar = minute()
        local = replace(bar, start=bar.start.astimezone(taipei), end=bar.end.astimezone(taipei))
        self.store.upsert((local, bar))
        self.assertEqual(self.store.read('TWSE:2330', START, START + timedelta(minutes=1)), (bar,))

    def test_live_bar_does_not_claim_query_coverage(self):
        self.store.upsert((minute(),), source='LIVE_TICKS')
        self.assertEqual(self.store.missing_ranges('TWSE:2330', START, START + timedelta(minutes=1)), ((START, START + timedelta(minutes=1)),))

    @staticmethod
    def sdk_minutes(instrument_id, opening, day, count, seed):
        """`count` minutes from `opening` in one trade date, priced as the SDK's float text ('2012.25', '2035.0')."""
        bars = []
        for index in range(count):
            start = opening + timedelta(minutes=index * 3)
            base = round(2000 + (index * 37 + seed) % 101 * 0.25, 2)
            first, last = base, round(base + (index % 7 - 3) * 0.5, 2)
            prices = [Decimal(repr(value)) for value in (first, max(first, last) + (index % 3), min(first, last) - (index % 4) * 0.25, last)]
            session = 'NIGHT' if start.astimezone(timezone(timedelta(hours=8))).hour >= 15 else 'DAY'
            bars.append(LiveBar(instrument_id, start, start + timedelta(minutes=1), day, session, *prices, 1 + index % 9, final=True))
        return tuple(bars)

    def test_read_daily_equals_aggregating_the_stored_minutes_of_each_trade_date(self):
        from quantlab.trading.domain.live_bars import aggregate_bars

        night = datetime(2026, 11, 18, 7, tzinfo=timezone.utc)  # 15:00 in Taipei: the night session of the 19th opens
        stored = (
            *self.sdk_minutes('TAIFEX:TXFR1', night, date(2026, 11, 19), 400, 1),
            *self.sdk_minutes('TAIFEX:TXFR1', night + timedelta(days=1), date(2026, 11, 20), 400, 5),
            *self.sdk_minutes('TWSE:2330', night, date(2026, 11, 19), 50, 9),
        )
        self.store.upsert(stored)
        start, end = night + timedelta(minutes=30), night + timedelta(days=1, minutes=600)
        daily = self.store.read_daily('TAIFEX:TXFR1', start, end)
        minutes = self.store.read('TAIFEX:TXFR1', start, end)
        groups = {}
        for bar in minutes:
            groups.setdefault(bar.trade_date, []).append(bar)
        expected = tuple(aggregate_bars(tuple(members), '1d', now=end, trade_date_closed=True)[0] for members in groups.values())
        self.assertEqual(len(daily), 2)
        self.assertEqual(daily, expected)
        # The SDK's float text comes back as the very same text, so a chart shows the stored digits.
        self.assertEqual(
            [tuple(map(str, (bar.open, bar.high, bar.low, bar.close))) for bar in daily],
            [tuple(map(str, (bar.open, bar.high, bar.low, bar.close))) for bar in expected],
        )
        self.assertEqual({bar.session for bar in daily}, {'ALL'})
        self.assertEqual(self.store.read_daily('TWSE:2317', start, end), ())

    def test_read_daily_compares_extremes_as_numbers_not_text(self):
        def at(offset, opening, high, low, closing):
            start = START + timedelta(minutes=offset)
            return LiveBar(
                'TWSE:2330', start, start + timedelta(minutes=1), date(2026, 10, 30), 'DAY', *map(Decimal, (opening, high, low, closing)), 1, final=True
            )

        # As text '99.9' > '100.5' and '9.5' > '10.0'; as numbers the high is 100.5 and the low 9.5.
        self.store.upsert((at(0, '99.5', '99.5', '99.0', '99.5'), at(1, '100.0', '100.5', '9.5', '100.0'), at(2, '99.0', '99.9', '10.0', '99.0')))
        (day,) = self.store.read_daily('TWSE:2330', START, START + timedelta(minutes=3))
        self.assertEqual((day.open, day.high, day.low, day.close, day.volume), (Decimal('99.5'), Decimal('100.5'), Decimal('9.5'), Decimal('99.0'), 3))
        self.assertEqual((day.start, day.end), (START, START + timedelta(minutes=3)))

    def test_read_daily_keeps_a_price_finer_than_a_double_ordered(self):
        self.store.upsert((minute(0), minute(1, '10.123456789123456781')))
        (day,) = self.store.read_daily('TWSE:2330', START, START + timedelta(minutes=2))
        self.assertEqual((day.open, day.close, day.volume), (Decimal('10.123456789123456789'), Decimal('10.123456789123456781'), 24))
        self.assertTrue(day.low <= min(day.open, day.close) <= max(day.open, day.close) <= day.high)
        self.assertLess(day.high - day.low, Decimal('1e-14'))


class ReaderTests(unittest.TestCase):
    """Long reads go through a connection of their own: nobody waits for them, and they can change nothing."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / 'a folder # with 100% odd % names' / 'klines.sqlite3'
        self.store = KlineStore(self.path)
        self.addCleanup(self.store.close)
        self.store.upsert(tuple(minute(index) for index in range(5)))

    def test_it_reads_what_the_store_reads_also_what_was_written_meanwhile(self):
        span = 'TWSE:2330', minute(0).start, minute(10).start
        with self.store.reader() as reader:
            self.assertEqual((reader.read(*span), reader.last_bar('TWSE:2330')), (self.store.read(*span), minute(4)))
            self.assertIsNone(reader.last_bar('TWSE:2317'))
            self.store.upsert((minute(5),))
            self.assertEqual((reader.read(*span), reader.last_bar('TWSE:2330')), (self.store.read(*span), minute(5)))

    def test_it_can_write_nothing_and_is_closed_afterwards(self):
        with self.store.reader() as reader:
            with self.assertRaises(sqlite3.OperationalError):
                reader._db.execute('DELETE FROM bars_1m')
        with self.assertRaises(sqlite3.ProgrammingError):
            reader._db.execute('SELECT 1')
        self.assertEqual(len(self.store.read('TWSE:2330', minute(0).start, minute(10).start)), 5)

    def test_closing_the_store_ends_a_long_read_first_so_the_next_start_checks_nothing(self):
        """The write-ahead log is only emptied by the last connection, and a log that is left means a full check of the file."""
        reading, ended = Event(), []

        def read_on():
            try:
                with self.store.reader() as reader:
                    while True:
                        reader.read('TWSE:2330', minute(0).start, minute(10).start)
                        reading.set()
                        sleep(0.005)
            except OSError as error:
                ended.append(type(error))

        thread = Thread(target=read_on, daemon=True)
        thread.start()
        self.assertTrue(reading.wait(5))
        self.store.upsert((minute(6),))
        began = monotonic()
        self.store.close()
        self.assertLess(monotonic() - began, 1)
        thread.join(5)
        self.assertEqual(ended, [StoreUnavailable])
        self.assertIn(kline_store_module._wal_bytes(self.path), (0, None))
        with self.assertRaises(StoreUnavailable), self.store.reader():
            pass
        with patch.object(KlineStore, '_full_check', autospec=True) as check:
            KlineStore(self.path).close()
        check.assert_not_called()

    def test_a_query_that_is_running_is_broken_off(self):
        endless = 'WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i+1 FROM n) SELECT COUNT(*) FROM n'
        running, ended = Event(), []

        def query():
            with self.store.reader() as reader:
                running.set()
                try:
                    reader._db.execute(endless).fetchone()
                except sqlite3.OperationalError as error:
                    ended.append(str(error))

        thread = Thread(target=query, daemon=True)
        thread.start()
        self.assertTrue(running.wait(5))
        sleep(0.05)
        self.store.close()
        thread.join(5)
        self.assertEqual(ended, ['interrupted'])

    def test_a_store_that_is_not_ready_or_gone_is_told_apart(self):
        with patch.object(self.store, '_checking', True), self.assertRaises(DomainError) as raised, self.store.reader():
            pass
        self.assertEqual(raised.exception.code, 'kline_store_checking')
        with patch.object(self.store, 'path', self.path.with_name('missing.sqlite3')), self.assertRaises(OSError), self.store.reader():
            pass
        self.assertFalse(self.path.with_name('missing.sqlite3').exists())


def _corrupt_middle(path):
    """Overwrite 2,000 bytes in the middle of the file: quick_check fails, the schema still reads."""
    raw = bytearray(path.read_bytes())
    middle = len(raw) // 2
    raw[middle : middle + 2000] = b'\xff' * 2000
    path.write_bytes(bytes(raw))
    return bytes(raw)


class IntegrityCheckScheduleTests(unittest.TestCase):
    """OPT-1 P10: when the full integrity check must run, a corrupt cache is still preserved and rebuilt."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / 'market' / 'klines.sqlite3'
        store = KlineStore(self.path)
        store.upsert(tuple(minute(index) for index in range(3000)))
        self.store = store

    def tearDown(self):
        self.store.close()
        self.temp.cleanup()

    def assertPreservedAndRebuilt(self, corrupted):
        self.assertEqual(self.store.warning_code, 'kline_store_unavailable')
        self.assertEqual(self.store.recovered_path.read_bytes(), corrupted)
        self.assertIsNone(self.store.last_bar('TWSE:2330'))
        self.store.upsert((minute(),))
        self.assertEqual(self.store.last_bar('TWSE:2330'), minute())

    def test_corruption_after_an_unclean_exit_is_preserved_and_rebuilt(self):
        self.store._db.close()  # the process ends without KlineStore.close()
        corrupted = _corrupt_middle(self.path)
        self.store = KlineStore(self.path)
        self.assertPreservedAndRebuilt(corrupted)

    def test_corruption_after_a_clean_close_with_a_non_empty_wal_is_preserved(self):
        self.store.close()
        corrupted = _corrupt_middle(self.path)
        wal = Path(str(self.path) + '-wal')
        wal.write_bytes(b'\x00' * 4096)  # left behind by a writer that did not checkpoint
        self.store = KlineStore(self.path)
        self.assertPreservedAndRebuilt(corrupted)


def _failing_connection(fragment):
    """A sqlite3 connection whose statements containing fragment fail, as a full or locked disk would."""

    class Failing(sqlite3.Connection):
        def execute(self, sql, *args):
            if fragment in sql:
                raise sqlite3.OperationalError('disk I/O error')
            return super().execute(sql, *args)

    real = sqlite3.connect
    return unittest.mock.patch.object(sqlite3, 'connect', lambda *a, **k: real(*a, factory=Failing, **k))


TOKEN_WRITE = 'INSERT OR REPLACE INTO meta VALUES(?,?)'
TOKEN_DELETE = 'DELETE FROM meta WHERE key=?'


class IntegrityCheckFlagTests(unittest.TestCase):
    """OPT-1 P10: quick_check is skipped only when every earlier store closed cleanly, the WAL is empty and the check is recent."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / 'market' / 'klines.sqlite3'
        self.store = KlineStore(self.path)
        self.store.upsert(tuple(minute(index) for index in range(3000)))
        self.others = []

    def tearDown(self):
        for store in (self.store, *self.others):
            store.close()
        self.temp.cleanup()

    def meta(self, key):
        with closing(sqlite3.connect(self.path)) as db:
            row = db.execute('SELECT value FROM meta WHERE key=?', (key,)).fetchone()
        return row[0] if row else None

    def tokens(self):
        with closing(sqlite3.connect(self.path)) as db:
            return {key for (key,) in db.execute("SELECT key FROM meta WHERE key GLOB 'open:*'")}

    def set_meta(self, key, value):
        with closing(sqlite3.connect(self.path)) as db:
            db.execute('INSERT OR REPLACE INTO meta VALUES(?,?)', (key, value))
            db.commit()

    def checks(self, open_store):
        with unittest.mock.patch.object(KlineStore, '_full_check', autospec=True, side_effect=KlineStore._full_check) as check:
            store = open_store()
        return store, check.call_count

    def reopen(self):
        self.store, count = self.checks(lambda: KlineStore(self.path))
        return count

    def another(self):
        store, count = self.checks(lambda: KlineStore(self.path))
        self.others.append(store)
        return store, count

    def test_clean_close_and_recent_check_skip_the_full_check(self):
        self.assertEqual(self.tokens(), {self.store._token})
        checked = self.meta('last_full_check')
        self.assertIsNotNone(checked)
        self.store.close()
        self.assertEqual(self.tokens(), set())
        self.assertEqual(self.reopen(), 0)
        self.assertEqual(self.meta('last_full_check'), checked)
        self.assertEqual(self.store.warning_code, '')
        self.assertEqual(len(self.store.read('TWSE:2330', minute().start, minute(3000).start)), 3000)

    def test_token_left_by_an_unclean_exit_runs_the_full_check_and_is_then_cleared(self):
        self.store._db.close()  # the process ends without KlineStore.close()
        self.assertEqual(len(self.tokens()), 1)
        self.assertEqual(self.reopen(), 1)
        self.assertEqual(self.tokens(), {self.store._token})  # the checked open clears the stale token
        self.store.close()
        self.assertEqual(self.reopen(), 0)

    def test_non_empty_wal_runs_the_full_check(self):
        self.store.close()
        Path(str(self.path) + '-wal').write_bytes(b'\x00' * 4096)
        self.assertEqual(self.reopen(), 1)

    def test_unreadable_wal_counts_as_non_empty(self):
        with unittest.mock.patch.object(Path, 'stat', side_effect=PermissionError):
            self.assertIsNone(kline_store_module._wal_bytes(self.path))
        with unittest.mock.patch.object(Path, 'stat', side_effect=FileNotFoundError):
            self.assertEqual(kline_store_module._wal_bytes(self.path), 0)
        self.store.close()
        with unittest.mock.patch.object(kline_store_module, '_wal_bytes', return_value=None):
            self.assertEqual(self.reopen(), 1)

    def test_missing_check_time_runs_the_full_check(self):
        self.store.close()
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("DELETE FROM meta WHERE key='last_full_check'")
            db.commit()
        self.assertEqual(self.reopen(), 1)

    def test_periodic_full_check_interval_is_the_owner_chosen_30_days(self):
        self.assertEqual(kline_store_module._FULL_CHECK_INTERVAL, timedelta(days=30))  # owner decision 2026-11-21 (M6 D3)

    def test_overdue_future_or_unreadable_check_time_runs_the_full_check(self):
        now = datetime.now(timezone.utc)
        interval = kline_store_module._FULL_CHECK_INTERVAL
        for value in (
            (now - interval - timedelta(days=1)).isoformat(),
            (now + timedelta(days=1)).isoformat(),
            now.replace(tzinfo=None).isoformat(),
            'not a time',
        ):
            with self.subTest(value=value):
                self.store.close()
                self.set_meta('last_full_check', value)
                self.assertEqual(self.reopen(), 1)
                self.assertNotEqual(self.meta('last_full_check'), value)  # the passed check is recorded
        self.store.close()
        self.set_meta('last_full_check', (now - interval + timedelta(days=1)).isoformat())
        self.assertEqual(self.reopen(), 0)

    def test_a_store_that_dies_while_another_closes_last_is_still_seen(self):
        other, count = self.another()
        self.assertEqual(count, 1)  # the first store's token is live
        self.store._db.close()  # the first store exits without close() while the other is open
        other.close()  # the other store is the last connection: SQLite checkpoints and deletes the WAL
        self.others.remove(other)
        self.assertFalse(Path(str(self.path) + '-wal').exists())
        self.assertEqual(self.reopen(), 1)
        self.store.close()
        self.assertEqual(self.reopen(), 0)

    def test_a_live_store_keeps_its_token_when_another_store_opens(self):
        other, _ = self.another()
        other.close()
        self.others.remove(other)
        third, count = self.another()
        self.assertEqual(count, 1)
        self.assertIn(self.store._token, self.tokens())  # a non-empty WAL means it may be live: never cleared
        self.store._db.close()  # now the first store dies, and the third store closes last
        third.close()
        self.others.remove(third)
        self.assertEqual(self.reopen(), 1)

    def test_every_read_reports_a_failing_database_as_a_disk_error(self):
        """The application layer may not know sqlite3, so another type would pass every handler there."""
        self.store.upsert((minute(),))
        window = minute().start - timedelta(days=1), minute().end
        for name, arguments in (
            ('read', ('TWSE:2330', *window)),
            ('read_cached', ('TWSE:2330', *window)),
            ('read_watched', ('TWSE:2330', *window, ('TWSE:2330',))),
            ('read_daily', ('TWSE:2330', *window)),
            ('last_bar', ('TWSE:2330',)),
            ('instrument_ids', ()),
            ('minute_extent', ('TWSE:2330',)),
        ):
            silent = sqlite3.OperationalError('disk I/O error')
            silent.sqlite_errorcode = sqlite3.SQLITE_IOERR
            overflow = sqlite3.OperationalError('integer overflow')  # two damaged volumes of one stock
            overflow.sqlite_errorcode = sqlite3.SQLITE_ERROR
            undecodable = sqlite3.OperationalError('Could not decode to UTF-8 column')  # raised by Python: it has no SQLite code
            for error, reported in ((silent, StoreUnavailable), (undecodable, OSError), (overflow, OSError), (sqlite3.DatabaseError('malformed'), OSError)):
                broken = SimpleNamespace(execute=Mock(side_effect=error))
                with self.subTest(name, error=error), patch.object(self.store, '_db', broken), self.assertRaises(OSError) as raised:
                    getattr(self.store, name)(*arguments)
                self.assertIs(type(raised.exception), reported)

    def test_only_a_database_that_did_not_answer_closes_the_store_for_every_stock(self):
        """Every other code is about the rows that were read, and must cost only the stock they belong to."""
        silent = {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED, sqlite3.SQLITE_IOERR, sqlite3.SQLITE_IOERR_READ, sqlite3.SQLITE_CANTOPEN}
        silent |= {sqlite3.SQLITE_BUSY_SNAPSHOT, sqlite3.SQLITE_PROTOCOL, sqlite3.SQLITE_INTERRUPT}
        for code in (
            *silent,
            sqlite3.SQLITE_ERROR,
            sqlite3.SQLITE_CORRUPT,
            sqlite3.SQLITE_NOTADB,
            sqlite3.SQLITE_AUTH,
            sqlite3.SQLITE_FULL,
            sqlite3.SQLITE_READONLY,
        ):
            error = sqlite3.OperationalError('fault')
            error.sqlite_errorcode = code
            with self.subTest(code=code), patch.object(self.store, '_db', SimpleNamespace(execute=Mock(side_effect=error))):
                with self.assertRaises(OSError) as raised:
                    self.store.last_bar('TWSE:2330')
                self.assertIs(type(raised.exception), StoreUnavailable if code in silent else OSError)

    def test_a_locked_full_check_is_still_temporarily_unavailable_without_recovery(self):
        self.store._db.close()  # the left-over token forces the full check
        with _failing_connection('PRAGMA quick_check'), self.assertRaises(DomainError) as raised:
            KlineStore(self.path)
        self.assertEqual((raised.exception.code, raised.exception.detail), ('kline_store_unavailable', 'cache is temporarily unavailable'))
        self.assertEqual([name for name in self.path.parent.iterdir() if '.bad-' in name.name], [])
        self.assertEqual(self.reopen(), 1)

    def test_failed_open_token_write_falls_back_to_the_full_check(self):
        self.store.close()
        with _failing_connection(TOKEN_WRITE):
            self.assertEqual(self.reopen(), 1)
        self.assertEqual(self.store.warning_code, '')
        self.assertEqual(self.tokens(), set())  # the failed write was rolled back
        self.store.upsert((minute(3000),))
        self.assertEqual(self.store.last_bar('TWSE:2330'), minute(3000))

    def test_failed_close_token_delete_leaves_the_next_open_checking(self):
        self.store.close()
        with _failing_connection(TOKEN_DELETE):
            store = KlineStore(self.path)
            store.close()
        self.assertEqual(self.tokens(), {store._token})
        self.assertEqual(self.reopen(), 1)

    def test_corruption_found_by_the_fallback_check_is_preserved_and_rebuilt(self):
        self.store.close()
        corrupted = _corrupt_middle(self.path)
        with _failing_connection(TOKEN_WRITE):
            self.store = KlineStore(self.path)
        self.assertEqual(self.store.warning_code, 'kline_store_unavailable')
        self.assertEqual(self.store.recovered_path.read_bytes(), corrupted)
        self.assertIsNone(self.store.last_bar('TWSE:2330'))

    def test_corruption_found_by_the_periodic_check_is_preserved_and_rebuilt(self):
        self.store.close()
        overdue = datetime.now(timezone.utc) - kline_store_module._FULL_CHECK_INTERVAL - timedelta(days=1)
        self.set_meta('last_full_check', overdue.isoformat())
        corrupted = _corrupt_middle(self.path)
        self.store = KlineStore(self.path)
        self.assertEqual(self.store.warning_code, 'kline_store_unavailable')
        self.assertEqual(self.store.recovered_path.read_bytes(), corrupted)


class HotfixStartupIntegrityTests(unittest.TestCase):
    """Hotfix H1-H3: stale token cleanup with non-empty WAL, non-blocking background check, safe recovery and close."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / 'market' / 'klines.sqlite3'

    def _tokens(self, path: Path) -> set[str]:
        with closing(sqlite3.connect(path)) as db:
            return {key for (key,) in db.execute("SELECT key FROM meta WHERE key GLOB 'open:*'")}

    def _meta(self, path: Path, key: str) -> str | None:
        with closing(sqlite3.connect(path)) as db:
            row = db.execute('SELECT value FROM meta WHERE key=?', (key,)).fetchone()
        return row[0] if row else None

    def _make_crashed_db_with_nonempty_wal(self, target: Path) -> tuple[str, bytes]:
        """Create a realistic hard-killed WAL database: stale open:* token on disk AND non-empty -wal file."""
        import shutil

        seed_path = Path(self.temp.name) / 'seed' / 'klines.sqlite3'
        seed = KlineStore(seed_path)
        try:
            seed.upsert(tuple(minute(i) for i in range(500)))
            stale_token = seed._token
            wal_path = Path(str(seed_path) + '-wal')
            self.assertGreater(wal_path.stat().st_size, 0)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(seed_path, target)
            shutil.copy2(wal_path, Path(str(target) + '-wal'))
            wal_bytes = wal_path.read_bytes()
        finally:
            seed.close()
        self.assertGreater(kline_store_module._wal_bytes(target), 0)
        return stale_token, wal_bytes

    def test_h1_stale_token_with_nonempty_wal_is_cleared_after_passing_check_and_next_open_skips_check(self):
        stale_token, _ = self._make_crashed_db_with_nonempty_wal(self.path)
        self.assertGreater(kline_store_module._wal_bytes(self.path), 0)

        with unittest.mock.patch.object(KlineStore, '_full_check', autospec=True, side_effect=KlineStore._full_check) as check:
            store = KlineStore(self.path)
        try:
            self.assertEqual(check.call_count, 1)
            self.assertEqual(store.warning_code, '')
            tokens = self._tokens(self.path)
            self.assertNotIn(stale_token, tokens)
            self.assertEqual(tokens, {store._token})
            self.assertEqual(len(store.read('TWSE:2330', minute(0).start, minute(500).start)), 500)
        finally:
            store.close()

        self.assertEqual(self._tokens(self.path), set())
        with unittest.mock.patch.object(KlineStore, '_full_check', autospec=True, side_effect=KlineStore._full_check) as check2:
            reopened = KlineStore(self.path)
        try:
            self.assertEqual(check2.call_count, 0)
        finally:
            reopened.close()

    def test_h1_failed_checkpoint_does_not_prevent_clearing_stale_tokens_after_passing_check(self):
        stale_token, _ = self._make_crashed_db_with_nonempty_wal(self.path)
        with _failing_connection('PRAGMA wal_checkpoint'):
            store = KlineStore(self.path)
        try:
            tokens = self._tokens(self.path)
            self.assertNotIn(stale_token, tokens)
            self.assertEqual(tokens, {store._token})
        finally:
            store.close()

        with unittest.mock.patch.object(KlineStore, '_full_check', autospec=True, side_effect=KlineStore._full_check) as check:
            reopened = KlineStore(self.path)
        try:
            self.assertEqual(check.call_count, 0)
        finally:
            reopened.close()

    def test_h1_never_clears_stale_tokens_without_passing_check(self):
        stale_token, _ = self._make_crashed_db_with_nonempty_wal(self.path)
        with _failing_connection('PRAGMA quick_check'), self.assertRaises(DomainError):
            KlineStore(self.path)
        self.assertIn(stale_token, self._tokens(self.path))

    def test_h2_background_check_returns_immediately_fails_closed_while_checking_then_recovers(self):
        import threading
        import time

        stale_token, _ = self._make_crashed_db_with_nonempty_wal(self.path)
        started = threading.Event()
        release = threading.Event()
        real_check = KlineStore._full_check

        def slow_check(store_self):
            started.set()
            release.wait(timeout=5.0)
            return real_check(store_self)

        self.addCleanup(release.set)
        with unittest.mock.patch.object(KlineStore, '_full_check', autospec=True, side_effect=slow_check) as check:
            t0 = time.monotonic()
            store = KlineStore(self.path, background_check=True)
            elapsed = time.monotonic() - t0
            self.addCleanup(store.close)
            self.assertLess(elapsed, 0.5)
            self.assertTrue(started.wait(timeout=2.0))
            self.assertEqual(store.warning_code, 'kline_store_checking')

            # Every read/write/revision/daily call fails closed with kline_store_checking without blocking.
            calls = (
                lambda: store.read('TWSE:2330', minute(0).start, minute(10).start),
                lambda: store.read_cached('TWSE:2330', minute(0).start, minute(10).start),
                lambda: store.read_daily('TWSE:2330', minute(0).start, minute(10).start),
                lambda: store.last_bar('TWSE:2330'),
                lambda: store.upsert((minute(501),)),
                lambda: store.mark_coverage('TWSE:2330', minute(0).start, minute(10).end),
                lambda: store.missing_ranges('TWSE:2330', minute(0).start, minute(10).end),
                lambda: store.queried_bars(START.date()),
                lambda: store.record_queried_bars(START.date(), 1),
                lambda: store.instrument_ids(),
                lambda: store.minute_extent('TWSE:2330'),
                lambda: store.revision,
                lambda: store.verification_revision,
                lambda: store.daily_history('TWSE:2330', START.date(), START.date() + timedelta(days=1)),
                lambda: store.daily_coverage('TWSE:2330', START.date(), START.date() + timedelta(days=1)),
            )
            for fn in calls:
                with self.assertRaises(DomainError) as raised:
                    fn()
                self.assertEqual(raised.exception.code, 'kline_store_checking')

            release.set()
            self.assertTrue(store.wait_for_check(timeout=5.0))
            self.assertEqual(check.call_count, 1)

        self.assertEqual(store.warning_code, '')
        self.assertEqual(len(store.read('TWSE:2330', minute(0).start, minute(500).start)), 500)
        tokens = self._tokens(self.path)
        self.assertNotIn(stale_token, tokens)
        self.assertEqual(tokens, {store._token})
        store.close()
        self.assertEqual(self._tokens(self.path), set())
        with unittest.mock.patch.object(KlineStore, '_full_check', autospec=True, side_effect=KlineStore._full_check) as check_next:
            next_store = KlineStore(self.path, background_check=True)
            self.addCleanup(next_store.close)
            self.assertTrue(next_store.wait_for_check(timeout=5.0))
            self.assertEqual(check_next.call_count, 0)

    def test_h2_failing_background_check_preserves_corrupt_files_and_rebuilds(self):
        seed = KlineStore(self.path)
        seed.upsert(tuple(minute(i) for i in range(3000)))
        seed._db.close()  # unclean exit leaves open:* token
        corrupted = _corrupt_middle(self.path)

        store = KlineStore(self.path, background_check=True)
        self.addCleanup(store.close)
        self.assertTrue(store.wait_for_check(timeout=5.0))
        self.assertEqual(store.warning_code, 'kline_store_unavailable')
        self.assertIsNotNone(store.recovered_path)
        self.assertEqual(store.recovered_path.read_bytes(), corrupted)
        self.assertTrue(Path(str(store.recovered_path) + '-wal').exists())
        self.assertIsNone(store.last_bar('TWSE:2330'))
        store.upsert((minute(),))
        self.assertEqual(store.last_bar('TWSE:2330'), minute())

    def test_h2_temporary_operational_error_during_background_check_does_not_destroy_db(self):
        stale_token, _ = self._make_crashed_db_with_nonempty_wal(self.path)
        with _failing_connection('PRAGMA quick_check'):
            store = KlineStore(self.path, background_check=True)
            self.assertTrue(store.wait_for_check(timeout=5.0))
        try:
            self.assertEqual(store.warning_code, 'kline_store_temporarily_unavailable')
            self.assertIsNone(store.recovered_path)
            self.assertEqual([p for p in self.path.parent.iterdir() if '.bad-' in p.name], [])
            with self.assertRaises(DomainError) as raised:
                store.last_bar('TWSE:2330')
            self.assertEqual(raised.exception.code, 'kline_store_unavailable')
        finally:
            store.close()
        # Token stays so the next open runs a full check again.
        tokens = self._tokens(self.path)
        self.assertIn(stale_token, tokens)
        self.assertIn(store._token, tokens)

    def test_h2_close_during_real_sqlite_quick_check_interrupts_promptly_and_leaves_token(self):
        import threading
        import time

        seed = KlineStore(self.path)
        seed.upsert(tuple(minute(i) for i in range(2000)))
        seed._db.close()

        started = threading.Event()
        real_check = KlineStore._full_check

        def slow_sqlite_check(store_self):
            def progress():
                started.set()
                time.sleep(0.02)
                return 0

            store_self._db.set_progress_handler(progress, 50)
            try:
                return real_check(store_self)
            finally:
                try:
                    store_self._db.set_progress_handler(None, 0)
                except sqlite3.Error:
                    pass

        with unittest.mock.patch.object(KlineStore, '_full_check', autospec=True, side_effect=slow_sqlite_check):
            store = KlineStore(self.path, background_check=True)
            self.assertTrue(started.wait(timeout=3.0))
            t0 = time.monotonic()
            store.close()
            elapsed = time.monotonic() - t0
        self.assertLess(elapsed, 1.5)
        self.assertIn(store._token, self._tokens(self.path))

        # Next open must still run the full check.
        with unittest.mock.patch.object(KlineStore, '_full_check', autospec=True, side_effect=KlineStore._full_check) as check_next:
            reopened = KlineStore(self.path)
            self.addCleanup(reopened.close)
        self.assertEqual(check_next.call_count, 1)

    def test_h2_close_during_blocked_python_check_returns_promptly_and_leaves_token(self):
        import threading
        import time

        seed = KlineStore(self.path)
        seed.upsert(tuple(minute(i) for i in range(100)))
        seed._db.close()

        started = threading.Event()
        release = threading.Event()

        def blocked_check(store_self):
            started.set()
            release.wait(timeout=10.0)

        self.addCleanup(release.set)
        with unittest.mock.patch.object(KlineStore, '_full_check', autospec=True, side_effect=blocked_check):
            store = KlineStore(self.path, background_check=True)
            self.assertTrue(started.wait(timeout=2.0))
            t0 = time.monotonic()
            store.close()
            elapsed = time.monotonic() - t0
            self.assertLess(elapsed, 2.5)
            release.set()
            self.assertTrue(store.wait_for_check(timeout=5.0))
        self.assertIn(store._token, self._tokens(self.path))

    def test_h2_engine_startup_via_build_runtime_does_not_wait_for_quick_check(self):
        import threading
        import time
        from quantlab.trading.application.contracts import MarketSeriesQuery
        from quantlab.trading.application.research_strategy_contracts import ResearchStrategyQuery
        from quantlab.trading.application.screener_contracts import ScreenerQuery
        from quantlab.trading.runtime.bootstrap import build_runtime
        from quantlab.trading.runtime.config import RuntimeLaunch

        root = Path(self.temp.name) / 'workspace'
        db_path = root / 'market' / 'klines.sqlite3'
        self._make_crashed_db_with_nonempty_wal(db_path)

        started = threading.Event()
        release = threading.Event()
        real_check = KlineStore._full_check

        def slow_check(store_self):
            started.set()
            release.wait(timeout=5.0)
            return real_check(store_self)

        self.addCleanup(release.set)
        with unittest.mock.patch.object(KlineStore, '_full_check', autospec=True, side_effect=slow_check):
            t0 = time.monotonic()
            bundle = build_runtime(RuntimeLaunch(root))
            startup_elapsed = time.monotonic() - t0
            self.addCleanup(bundle.close)
            self.addCleanup(bundle.market_connection.close)

            self.assertLess(startup_elapsed, 3.0)
            self.assertTrue(started.wait(timeout=2.0))
            self.assertEqual(bundle.kline_store.warning_code, 'kline_store_checking')
            self.assertEqual(bundle.market_terminal.status().warning_code, 'kline_store_checking')

            # Snapshot, poll, directory, research strategies, and screener all respond cleanly without blocking.
            bundle.market_terminal.active = True
            snap = bundle.snapshot()
            self.assertIsNotNone(snap)
            bundle.market_terminal.poll()
            self.assertTrue(len(bundle.market_terminal.instruments()) >= 1)
            with self.assertRaises(DomainError) as series_err:
                bundle.market_terminal.series(MarketSeriesQuery('INDEX:IX0001', '1m'))
            self.assertEqual(series_err.exception.code, 'kline_store_checking')
            rs_view = bundle.research_strategies.view(ResearchStrategyQuery())
            self.assertEqual(rs_view.code, 'kline_store_checking')
            sc_view = bundle.screener_board.view(ScreenerQuery('DOWNLOADED'))
            self.assertEqual(sc_view.code, 'kline_store_checking')

            release.set()
            self.assertTrue(bundle.kline_store.wait_for_check(timeout=5.0))

        self.assertEqual(bundle.kline_store.warning_code, '')
        self.assertEqual(bundle.market_terminal.status().warning_code, '')
        page = bundle.market_terminal.series(MarketSeriesQuery('INDEX:IX0001', '1m'))
        self.assertEqual(page.instrument_id, 'INDEX:IX0001')

    def test_h2_ui_render_status_shows_and_clears_checking_warning(self):
        from types import SimpleNamespace
        from desktop_app.features.trading.market_terminal_widgets import render_status
        from desktop_app.strings.catalog import ui_text
        from quantlab.trading.application.history_sync import HistorySyncState
        from quantlab.trading.application.market_terminal_service import MarketTerminalStatus

        texts = {'status': '', 'history_error': '', 'messages': []}

        class _Label:
            def __init__(self, key):
                self._key = key

            def setText(self, val):
                texts[self._key] = val

            def text(self):
                return texts[self._key]

            def setToolTip(self, val):
                pass

            def setAccessibleDescription(self, val):
                pass

        host = SimpleNamespace(
            state=SimpleNamespace(
                market_health=SimpleNamespace(subscription_count=2, subscription_limit=50, instruments=(), stale_or_missing=False),
                market_connection='CONNECTED',
            ),
            status=_Label('status'),
            history_error=_Label('history_error'),
            latest_alert='',
            _last_warning='',
            show_message=lambda msg: texts['messages'].append(msg),
            _terminal_status=MarketTerminalStatus(True, 2, 50, '', None, HistorySyncState(0, '', False, False, None, ()), 'kline_store_checking'),
        )
        render_status(host)
        self.assertEqual(texts['history_error'], ui_text('terminal.cache_checking'))
        self.assertEqual(texts['messages'], [])

        host._terminal_status = MarketTerminalStatus(True, 2, 50, '', None, HistorySyncState(0, '', False, False, None, ()), '')
        render_status(host)
        self.assertEqual(texts['history_error'], '')

    def test_n3_ui_render_status_shows_temp_unavailable_without_rebuilt_message(self):
        from types import SimpleNamespace
        from desktop_app.features.trading.market_terminal_widgets import render_status
        from desktop_app.strings.catalog import ui_text
        from quantlab.trading.application.history_sync import HistorySyncState
        from quantlab.trading.application.market_terminal_service import MarketTerminalStatus

        texts = {'status': '', 'history_error': '', 'messages': []}

        class _Label:
            def __init__(self, key):
                self._key = key

            def setText(self, val):
                texts[self._key] = val

            def text(self):
                return texts[self._key]

            def setToolTip(self, val):
                pass

            def setAccessibleDescription(self, val):
                pass

        host = SimpleNamespace(
            state=SimpleNamespace(
                market_health=SimpleNamespace(subscription_count=2, subscription_limit=50, instruments=(), stale_or_missing=False),
                market_connection='CONNECTED',
            ),
            status=_Label('status'),
            history_error=_Label('history_error'),
            latest_alert='',
            _last_warning='',
            show_message=lambda msg: texts['messages'].append(msg),
            _terminal_status=MarketTerminalStatus(
                True, 2, 50, '', None, HistorySyncState(0, '', False, False, None, ()), 'kline_store_temporarily_unavailable'
            ),
        )
        render_status(host)
        self.assertEqual(texts['history_error'], ui_text('terminal.cache_temp_unavailable'))
        self.assertEqual(texts['messages'], [])

    def test_n2_ui_render_status_shows_recovery_failed_without_rebuilt_message(self):
        from types import SimpleNamespace
        from desktop_app.features.trading.market_terminal_widgets import render_status
        from desktop_app.strings.catalog import ui_text
        from quantlab.trading.application.history_sync import HistorySyncState
        from quantlab.trading.application.market_terminal_service import MarketTerminalStatus

        texts = {'status': '', 'history_error': '', 'messages': []}

        class _Label:
            def __init__(self, key):
                self._key = key

            def setText(self, val):
                texts[self._key] = val

            def text(self):
                return texts[self._key]

            def setToolTip(self, val):
                pass

            def setAccessibleDescription(self, val):
                pass

        host = SimpleNamespace(
            state=SimpleNamespace(
                market_health=SimpleNamespace(subscription_count=2, subscription_limit=50, instruments=(), stale_or_missing=False),
                market_connection='CONNECTED',
            ),
            status=_Label('status'),
            history_error=_Label('history_error'),
            latest_alert='',
            _last_warning='',
            show_message=lambda msg: texts['messages'].append(msg),
            _terminal_status=MarketTerminalStatus(True, 2, 50, '', None, HistorySyncState(0, '', False, False, None, ()), 'kline_store_recovery_failed'),
        )
        render_status(host)
        self.assertEqual(texts['history_error'], ui_text('terminal.cache_recovery_failed'))
        self.assertEqual(texts['messages'], [])

    def test_b1_history_sync_defers_during_checking_and_recovers_including_after_close(self):
        import threading
        import time
        from zoneinfo import ZoneInfo
        from quantlab.trading.application.history_sync import HistorySync
        from quantlab.trading.domain.watch import WatchInstrument, WatchKind, watch_future
        from quantlab.trading.ports.history import HistoryUsage

        taipei = ZoneInfo('Asia/Taipei')
        after_close_now = datetime(2026, 10, 30, 13, 55, tzinfo=taipei).astimezone(timezone.utc)
        stock = WatchInstrument('TWSE:2330', WatchKind.STOCK, 'TSE', '2330', 'TSMC')
        index = WatchInstrument('INDEX:IX0001', WatchKind.INDEX, 'INDEX', 'IX0001', 'TAIEX')
        tmfr1 = watch_future('TMFR1')

        class _FakeHistorySession:
            def __init__(self):
                self.calls = []
                self.usage_calls = 0
                self.lock = threading.Lock()

            def usage(self):
                with self.lock:
                    self.usage_calls += 1
                return HistoryUsage(0, 500 * 1024 * 1024)

            def history(self, instrument, start, end):
                with self.lock:
                    self.calls.append((instrument.instrument_id, start, end))
                return (
                    LiveBar(
                        instrument.instrument_id,
                        start,
                        start + timedelta(minutes=1),
                        start.date(),
                        'REGULAR',
                        Decimal('100'),
                        Decimal('101'),
                        Decimal('99'),
                        Decimal('100'),
                        10,
                        final=True,
                    ),
                )

        self._make_crashed_db_with_nonempty_wal(self.path)
        started = threading.Event()
        release = threading.Event()
        real_check = KlineStore._full_check

        def slow_check(store_self):
            started.set()
            release.wait(timeout=5.0)
            return real_check(store_self)

        self.addCleanup(release.set)
        elapsed = 0.0
        session = _FakeHistorySession()
        with unittest.mock.patch.object(KlineStore, '_full_check', autospec=True, side_effect=slow_check):
            store = KlineStore(self.path, background_check=True)
            self.addCleanup(store.close)
            self.assertTrue(started.wait(timeout=2.0))

            sync = HistorySync(
                store,
                session,
                now=lambda: after_close_now,
                clock=lambda: elapsed,
                wait=lambda _s: None,
                autostart=False,
            )
            self.addCleanup(sync.close)
            sync.connected((index,), (stock,))
            sync.request(tmfr1, after_close_now - timedelta(days=5), after_close_now, 50)
            sync.after_close((stock,), trading_day=True)

            # Driving run_next while checking defers into event-driven waiting with zero SDK usage() or history() calls.
            while sync.run_next():
                pass
            self.assertEqual(session.usage_calls, 0)
            self.assertEqual(session.calls, [])
            self.assertEqual(sync.state().history_error, ())
            self.assertEqual(sync._failed, {})
            self.assertEqual(sync._attempts, {})
            self.assertIsNone(sync.next_retry_in())
            self.assertTrue(sync.is_backfilling(stock.instrument_id))
            self.assertTrue(sync.is_backfilling(index.instrument_id))
            self.assertTrue(sync.is_backfilling(tmfr1.instrument_id))

            release.set()
            self.assertTrue(store.wait_for_check(timeout=5.0))

        # Check completion callback automatically re-enqueues every deferred item (including after_close force=True).
        count = 0
        while sync.run_next():
            count += 1
            self.assertLess(count, 200)
        self.assertGreater(session.usage_calls, 0)
        self.assertEqual(sync.state().history_error, ())
        self.assertEqual(sync._failed, {})
        self.assertIsNone(sync.next_retry_in())
        called_ids = {cid for cid, _, _ in session.calls}
        self.assertEqual(called_ids, {index.instrument_id, stock.instrument_id, tmfr1.instrument_id})
        after_close_start = datetime(2026, 10, 30, 9, 0, tzinfo=taipei).astimezone(timezone.utc)
        after_close_end = datetime(2026, 10, 30, 13, 31, tzinfo=taipei).astimezone(timezone.utc)
        self.assertIn((stock.instrument_id, after_close_start, after_close_end), session.calls)

        # Also verify real autostart worker thread makes ZERO SDK usage()/history() calls while checking
        # (even across multiple force=True items and 0.4s wait) and wakes on check completion event.
        path2 = Path(self.temp.name) / 'market_b1_autostart' / 'klines.sqlite3'
        self._make_crashed_db_with_nonempty_wal(path2)
        started2 = threading.Event()
        release2 = threading.Event()
        self.addCleanup(release2.set)
        session2 = _FakeHistorySession()
        other = WatchInstrument('TWSE:2317', WatchKind.STOCK, 'TSE', '2317', 'Hon Hai')

        def slow_check2(store_self):
            started2.set()
            release2.wait(timeout=5.0)
            return real_check(store_self)

        with unittest.mock.patch.object(KlineStore, '_full_check', autospec=True, side_effect=slow_check2):
            store2 = KlineStore(path2, background_check=True)
            self.addCleanup(store2.close)
            self.assertTrue(started2.wait(timeout=2.0))
            sync2 = HistorySync(store2, session2, now=lambda: after_close_now, autostart=True)
            self.addCleanup(sync2.close)
            sync2.request(tmfr1, after_close_now - timedelta(days=2), after_close_now, 50, force=True)
            sync2.after_close((stock, other), trading_day=True)
            time.sleep(0.4)
            self.assertEqual(session2.usage_calls, 0)
            self.assertEqual(session2.calls, [])
            self.assertEqual(sync2.state().history_error, ())
            release2.set()
            self.assertTrue(store2.wait_for_check(timeout=5.0))
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline and (
                sync2.is_backfilling(tmfr1.instrument_id) or sync2.is_backfilling(stock.instrument_id) or sync2.is_backfilling(other.instrument_id)
            ):
                time.sleep(0.05)
        self.assertEqual(sync2.state().history_error, ())
        self.assertEqual({cid for cid, _, _ in session2.calls}, {tmfr1.instrument_id, stock.instrument_id, other.instrument_id})

    def test_b2_stub_store_without_on_check_done_never_calls_sdk_usage_for_force_or_normal(self):
        from zoneinfo import ZoneInfo
        from quantlab.trading.application.history_sync import CHECKING_RETRY_DELAY, HistorySync
        from quantlab.trading.domain.watch import WatchInstrument, WatchKind
        from quantlab.trading.ports.history import HistoryUsage

        taipei = ZoneInfo('Asia/Taipei')
        after_close_now = datetime(2026, 10, 30, 13, 55, tzinfo=taipei).astimezone(timezone.utc)
        stock = WatchInstrument('TWSE:2330', WatchKind.STOCK, 'TSE', '2330', 'TSMC')
        other = WatchInstrument('TWSE:2317', WatchKind.STOCK, 'TSE', '2317', 'Hon Hai')

        class _CheckingStubStore:
            def __init__(self):
                self.checking = True

            def missing_ranges(self, instrument_id, start, end):
                if self.checking:
                    raise DomainError('kline_store_checking', 'checking')
                return ((start, end),)

            def queried_bars(self, day):
                if self.checking:
                    raise DomainError('kline_store_checking', 'checking')
                return 0

            def record_queried_bars(self, day, count):
                pass

            def upsert(self, bars, source='SHIOAJI_KBARS'):
                pass

            def mark_coverage(self, instrument_id, start, end):
                pass

        class _CountingSession:
            def __init__(self):
                self.usage_calls = 0
                self.history_calls = []

            def usage(self):
                self.usage_calls += 1
                return HistoryUsage(0, 500 * 1024 * 1024)

            def history(self, instrument, start, end):
                self.history_calls.append(instrument.instrument_id)
                return ()

        store = _CheckingStubStore()
        session = _CountingSession()
        elapsed = 0.0
        sync = HistorySync(store, session, now=lambda: after_close_now, clock=lambda: elapsed, wait=lambda _s: None, autostart=False)
        self.addCleanup(sync.close)
        sync.after_close((stock,), trading_day=True)  # force=True
        sync.request(other, after_close_now - timedelta(hours=1), after_close_now, 1, force=False)

        while sync.run_next():
            pass
        self.assertEqual(session.usage_calls, 0)
        self.assertEqual(session.history_calls, [])
        self.assertGreaterEqual(CHECKING_RETRY_DELAY, 5.0)
        self.assertAlmostEqual(sync.next_retry_in(), CHECKING_RETRY_DELAY)

        store.checking = False
        elapsed += CHECKING_RETRY_DELAY
        while sync.run_next():
            pass
        self.assertEqual(set(session.history_calls), {stock.instrument_id, other.instrument_id})

    def test_m32_defer_checking_respects_generation_and_watch_removed_never_retries(self):
        import threading
        from zoneinfo import ZoneInfo
        from quantlab.trading.application.history_sync import HistorySync
        from quantlab.trading.domain.watch import WatchInstrument, WatchKind
        from quantlab.trading.ports.history import HistoryUsage

        taipei = ZoneInfo('Asia/Taipei')
        now = datetime(2026, 10, 30, 13, 55, tzinfo=taipei).astimezone(timezone.utc)
        removed = WatchInstrument('TWSE:2330', WatchKind.STOCK, 'TSE', '2330', 'TSMC')
        kept = WatchInstrument('TWSE:2317', WatchKind.STOCK, 'TSE', '2317', 'Hon Hai')

        class _Session:
            def __init__(self):
                self.calls = []

            def usage(self):
                return HistoryUsage(0, 500 * 1024 * 1024)

            def history(self, instrument, start, end):
                self.calls.append(instrument.instrument_id)
                return ()

        # Case 1: end-to-end with real KlineStore — removing an instrument during checking prevents re-request after check completes.
        self._make_crashed_db_with_nonempty_wal(self.path)
        started = threading.Event()
        release = threading.Event()
        real_check = KlineStore._full_check
        self.addCleanup(release.set)

        def slow_check(store_self):
            started.set()
            release.wait(timeout=5.0)
            return real_check(store_self)

        session = _Session()
        with unittest.mock.patch.object(KlineStore, '_full_check', autospec=True, side_effect=slow_check):
            store = KlineStore(self.path, background_check=True)
            self.addCleanup(store.close)
            self.assertTrue(started.wait(timeout=2.0))
            sync = HistorySync(store, session, now=lambda: now, autostart=False)
            self.addCleanup(sync.close)
            sync.request(removed, now - timedelta(hours=1), now, 0)
            sync.request(kept, now - timedelta(hours=1), now, 1)
            while sync.run_next():
                pass
            self.assertTrue(sync.is_backfilling(removed.instrument_id))
            self.assertTrue(sync.watch_removed(removed.instrument_id))
            self.assertFalse(sync.is_backfilling(removed.instrument_id))
            release.set()
            self.assertTrue(store.wait_for_check(timeout=5.0))
        while sync.run_next():
            pass
        self.assertEqual(session.calls, [kept.instrument_id])

        # Case 2 (direct M32 mutation killer): watch_removed fires while _sync is in-flight right before _defer_checking runs.
        session2 = _Session()
        holder: dict[str, HistorySync] = {}

        class _RaceStubStore:
            def missing_ranges(self, instrument_id, start, end):
                holder['sync'].watch_removed(instrument_id)
                raise DomainError('kline_store_checking', 'checking')

            def queried_bars(self, day):
                return 0

            def record_queried_bars(self, day, count):
                pass

            def upsert(self, bars, source='SHIOAJI_KBARS'):
                pass

            def mark_coverage(self, instrument_id, start, end):
                pass

        sync2 = HistorySync(_RaceStubStore(), session2, now=lambda: now, autostart=False)
        self.addCleanup(sync2.close)
        holder['sync'] = sync2
        sync2.request(removed, now - timedelta(hours=1), now, 0)
        self.assertTrue(sync2.run_next())
        # Must NOT have been re-queued into _deferred or _checking_deferred because generation was bumped by watch_removed.
        self.assertFalse(sync2.is_backfilling(removed.instrument_id))
        self.assertIsNone(sync2.next_retry_in())
        self.assertEqual(sync2._checking_deferred, [])
        self.assertEqual(sync2._deferred, [])

    def test_n2_background_recovery_rename_or_reopen_failure_marks_unavailable_and_fails_closed(self):
        # Case 1: OSError while renaming corrupt DB to .bad-...
        seed = KlineStore(self.path)
        seed.upsert(tuple(minute(i) for i in range(3000)))
        seed._db.close()
        corrupted = _corrupt_middle(self.path)

        with unittest.mock.patch.object(Path, 'rename', side_effect=OSError('permission denied')):
            store = KlineStore(self.path, background_check=True)
            self.addCleanup(store.close)
            self.assertTrue(store.wait_for_check(timeout=5.0))

        self.assertFalse(store._checking)
        self.assertTrue(store._db_closed)
        self.assertEqual(store.warning_code, 'kline_store_recovery_failed')
        self.assertIsNone(store.recovered_path)
        self.assertEqual(self.path.read_bytes(), corrupted)
        with self.assertRaises(DomainError) as raised:
            store.last_bar('TWSE:2330')
        self.assertEqual(raised.exception.code, 'kline_store_unavailable')
        store.close()

        # Case 2: DomainError while reopening fresh DB after rename succeeded
        path2 = Path(self.temp.name) / 'market2' / 'klines.sqlite3'
        seed2 = KlineStore(path2)
        seed2.upsert(tuple(minute(i) for i in range(3000)))
        seed2._db.close()
        corrupted2 = _corrupt_middle(path2)

        real_open = KlineStore._open
        calls = {'n': 0}

        def fail_on_reopen(store_self, *, allow_background=False):
            calls['n'] += 1
            if calls['n'] >= 2:
                raise DomainError('kline_store_unavailable', 'reopen disk error')
            return real_open(store_self, allow_background=allow_background)

        with unittest.mock.patch.object(KlineStore, '_open', autospec=True, side_effect=fail_on_reopen):
            store2 = KlineStore(path2, background_check=True)
            self.addCleanup(store2.close)
            self.assertTrue(store2.wait_for_check(timeout=5.0))

        self.assertFalse(store2._checking)
        self.assertTrue(store2._db_closed)
        self.assertEqual(store2.warning_code, 'kline_store_recovery_failed')
        self.assertIsNotNone(store2.recovered_path)
        self.assertEqual(store2.recovered_path.read_bytes(), corrupted2)
        with self.assertRaises(DomainError) as raised2:
            store2.read('TWSE:2330', minute(0).start, minute(10).start)
        self.assertEqual(raised2.exception.code, 'kline_store_unavailable')

    def test_n4_try_exclusive_restores_locking_mode_and_timeout_on_database_error(self):
        class _FailBeginExclusive(sqlite3.Connection):
            def execute(self, sql, *args):
                if sql == 'BEGIN EXCLUSIVE':
                    raise sqlite3.DatabaseError('database disk image is malformed')
                return super().execute(sql, *args)

        real_connect = sqlite3.connect
        with unittest.mock.patch.object(sqlite3, 'connect', lambda *a, **k: real_connect(*a, factory=_FailBeginExclusive, **k)):
            store = KlineStore(self.path)
        self.addCleanup(store.close)
        before_timeout = store._db.execute('PRAGMA busy_timeout').fetchone()[0]
        self.assertGreater(before_timeout, 0)
        with self.assertRaises(sqlite3.DatabaseError):
            store._try_exclusive()
        self.assertEqual(store._db.execute('PRAGMA locking_mode').fetchone()[0].lower(), 'normal')
        self.assertEqual(store._db.execute('PRAGMA busy_timeout').fetchone()[0], before_timeout)

    def test_n5_close_and_background_thread_exit_close_db_exactly_once(self):
        import threading

        # Interleaving A: close() finishes setting _closed while thread is still blocked; thread's finally must close _db once.
        self._make_crashed_db_with_nonempty_wal(self.path)
        started = threading.Event()
        release = threading.Event()
        self.addCleanup(release.set)

        def blocked(store_self):
            started.set()
            release.wait(timeout=5.0)

        close_count = {'n': 0}

        class _CountingConn(sqlite3.Connection):
            def close(self):
                close_count['n'] += 1
                return super().close()

        real_connect = sqlite3.connect
        with (
            unittest.mock.patch.object(sqlite3, 'connect', lambda *a, **k: real_connect(*a, factory=_CountingConn, **k)),
            unittest.mock.patch.object(KlineStore, '_full_check', autospec=True, side_effect=blocked),
            unittest.mock.patch.object(kline_store_module, '_CLOSE_INTERRUPT_WAIT_SECONDS', 0.05),
        ):
            store = KlineStore(self.path, background_check=True)
            self.assertTrue(started.wait(timeout=2.0))
            store.close()
            self.assertEqual(close_count['n'], 0)  # thread still owns _db until finally
            release.set()
            self.assertTrue(store.wait_for_check(timeout=5.0))
        self.assertTrue(store._db_closed)
        self.assertEqual(close_count['n'], 1)

        # Interleaving B: thread finishes cleanly before close() runs; close() must close _db once.
        path2 = Path(self.temp.name) / 'market_n5b' / 'klines.sqlite3'
        self._make_crashed_db_with_nonempty_wal(path2)
        close_count['n'] = 0
        with unittest.mock.patch.object(sqlite3, 'connect', lambda *a, **k: real_connect(*a, factory=_CountingConn, **k)):
            store2 = KlineStore(path2, background_check=True)
            self.assertTrue(store2.wait_for_check(timeout=5.0))
            self.assertEqual(close_count['n'], 0)
            store2.close()
            store2.close()  # idempotent
        self.assertTrue(store2._db_closed)
        self.assertEqual(close_count['n'], 1)

    def test_n6_market_revision_changes_on_background_check_completion_without_record_open_write(self):
        import threading
        from quantlab.trading.application.history_sync import HistorySync
        from quantlab.trading.application.market_terminal_service import MarketTerminalService
        from quantlab.trading.ports.history import HistoryUsage

        class _StubSession:
            connected = False

            def usage(self):
                return HistoryUsage(0, 1000)

            def history(self, instrument, start, end):
                return ()

            def subscribe(self, instrument):
                pass

            def unsubscribe(self, instrument_id):
                pass

            def drain_ticks(self, limit):
                return ()

            def drain_tick_losses(self):
                return ()

            def quote_details(self, instrument_id):
                return {}

        self._make_crashed_db_with_nonempty_wal(self.path)
        started = threading.Event()
        release = threading.Event()
        real_check = KlineStore._full_check
        self.addCleanup(release.set)

        def slow_check(store_self):
            started.set()
            release.wait(timeout=5.0)
            return real_check(store_self)

        with (
            unittest.mock.patch.object(KlineStore, '_full_check', autospec=True, side_effect=slow_check),
            unittest.mock.patch.object(KlineStore, '_record_open', autospec=True, return_value=True),
        ):
            store = KlineStore(self.path, background_check=True)
            self.addCleanup(store.close)
            self.assertTrue(started.wait(timeout=2.0))
            stub = _StubSession()
            history = HistorySync(store, stub, autostart=False)
            self.addCleanup(history.close)
            service = MarketTerminalService(store, history, stub, lambda: ())
            rev_during = service.market_revision
            release.set()
            self.assertTrue(store.wait_for_check(timeout=5.0))
            rev_after = service.market_revision
        self.assertNotEqual(rev_after, rev_during)
        self.assertGreater(rev_after, rev_during)

    def test_m10_h1_executes_wal_checkpoint_truncate_on_passing_check(self):
        self._make_crashed_db_with_nonempty_wal(self.path)
        executed = []

        class _SpyConn(sqlite3.Connection):
            def execute(self, sql, *args):
                executed.append(sql)
                return super().execute(sql, *args)

        real_connect = sqlite3.connect
        with unittest.mock.patch.object(sqlite3, 'connect', lambda *a, **k: real_connect(*a, factory=_SpyConn, **k)):
            store = KlineStore(self.path)
            self.addCleanup(store.close)
        self.assertIn('PRAGMA wal_checkpoint(TRUNCATE)', executed)

    def test_m13_background_check_defers_fallback_full_check_when_record_open_fails(self):
        import threading

        # Start from a clean, recently checked DB so full=False on open, then fail TOKEN_WRITE in _record_open.
        seed = KlineStore(self.path)
        seed.upsert((minute(0),))
        seed.close()

        started = threading.Event()
        release = threading.Event()
        check_thread_ids = []
        main_tid = threading.get_ident()
        real_check = KlineStore._full_check
        self.addCleanup(release.set)

        def tracked_check(store_self):
            check_thread_ids.append(threading.get_ident())
            started.set()
            release.wait(timeout=5.0)
            return real_check(store_self)

        with _failing_connection(TOKEN_WRITE), unittest.mock.patch.object(KlineStore, '_full_check', autospec=True, side_effect=tracked_check):
            store = KlineStore(self.path, background_check=True)
            self.addCleanup(store.close)
            self.assertEqual(store.warning_code, 'kline_store_checking')
            self.assertTrue(started.wait(timeout=2.0))
            self.assertEqual(len(check_thread_ids), 1)
            self.assertNotEqual(check_thread_ids[0], main_tid)
            release.set()
            self.assertTrue(store.wait_for_check(timeout=5.0))
        self.assertEqual(store.warning_code, '')

    def test_m17_market_terminal_retain_swallows_checking_and_reraises_other_errors(self):
        from quantlab.trading.application.history_sync import HistorySync
        from quantlab.trading.application.market_terminal_service import MarketTerminalService
        from quantlab.trading.ports.history import HistoryUsage

        class _StubStore:
            def __init__(self, exc):
                self.exc = exc

            def upsert(self, bars, source='LIVE_TICKS'):
                raise self.exc

        class _StubSession:
            connected = False

            def usage(self):
                return HistoryUsage(0, 1000)

            def history(self, instrument, start, end):
                return ()

            def subscribe(self, instrument):
                pass

            def unsubscribe(self, instrument_id):
                pass

            def drain_ticks(self, limit):
                return ()

            def drain_tick_losses(self):
                return ()

            def quote_details(self, instrument_id):
                return {}

        stub_session = _StubSession()
        bar = minute(0)
        checking_store = _StubStore(DomainError('kline_store_checking', 'checking'))
        hist1 = HistorySync(checking_store, stub_session, autostart=False)
        self.addCleanup(hist1.close)
        svc1 = MarketTerminalService(checking_store, hist1, stub_session, lambda: (), now=lambda: bar.end)
        svc1._retain((bar,))
        self.assertEqual(svc1._live[bar.instrument_id], (bar,))

        broken_store = _StubStore(DomainError('kline_store_unavailable', 'broken'))
        hist2 = HistorySync(broken_store, stub_session, autostart=False)
        self.addCleanup(hist2.close)
        svc2 = MarketTerminalService(broken_store, hist2, stub_session, lambda: (), now=lambda: bar.end)
        with self.assertRaises(DomainError) as raised:
            svc2._retain((bar,))
        self.assertEqual(raised.exception.code, 'kline_store_unavailable')

    def test_m19_market_terminal_poll_swallows_checking_and_reraises_other_errors(self):
        from zoneinfo import ZoneInfo
        from quantlab.trading.application.history_sync import HistorySync
        from quantlab.trading.application.market_terminal_service import MarketTerminalService
        from quantlab.trading.domain.watch import FIXED_INDICES
        from quantlab.trading.ports.history import HistoryUsage

        taipei = ZoneInfo('Asia/Taipei')
        now = datetime(2026, 10, 30, 13, 40, tzinfo=taipei).astimezone(timezone.utc)

        class _StubStore:
            def __init__(self, exc):
                self.exc = exc

            def last_bar(self, instrument_id):
                raise self.exc

        class _StubSession:
            connected = True

            def usage(self):
                return HistoryUsage(0, 1000)

            def history(self, instrument, start, end):
                return ()

            def subscribe(self, instrument):
                pass

            def unsubscribe(self, instrument_id):
                pass

            def drain_ticks(self, limit):
                return ()

            def drain_tick_losses(self):
                return ()

            def quote_details(self, instrument_id):
                return {}

        stub_session = _StubSession()
        checking_store = _StubStore(DomainError('kline_store_checking', 'checking'))
        hist1 = HistorySync(checking_store, stub_session, now=lambda: now, autostart=False)
        self.addCleanup(hist1.close)
        svc1 = MarketTerminalService(checking_store, hist1, stub_session, lambda: (), now=lambda: now)
        svc1.active = True
        svc1.subscriptions[FIXED_INDICES[0].instrument_id] = FIXED_INDICES[0]
        svc1.poll()  # must not raise and must not latch after_close_day
        self.assertIsNone(hist1._after_close_day)

        broken_store = _StubStore(DomainError('kline_store_unavailable', 'broken'))
        hist2 = HistorySync(broken_store, stub_session, now=lambda: now, autostart=False)
        self.addCleanup(hist2.close)
        svc2 = MarketTerminalService(broken_store, hist2, stub_session, lambda: (), now=lambda: now)
        svc2.active = True
        svc2.subscriptions[FIXED_INDICES[0].instrument_id] = FIXED_INDICES[0]
        with self.assertRaises(DomainError) as raised:
            svc2.poll()
        self.assertEqual(raised.exception.code, 'kline_store_unavailable')


if __name__ == '__main__':
    unittest.main()
