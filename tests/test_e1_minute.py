"""Synthetic/mock minute-bar E1 tests. No network or real market/OOS data.

The official tick archives and their listing page are generated here in the layout of the
real files (CP950 text, padded product/month fields, night-session rows, spread rows, a
closing tick at 13:45:00) and handed to the host through the two fetch seams. They test the
code contract only and are not market evidence.
"""

import csv
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from dataclasses import replace
from decimal import Decimal
from http import client
import hashlib
import io
import json
from pathlib import Path
import shutil
import sqlite3
from tempfile import TemporaryDirectory, mkdtemp
import time
import unittest
from unittest.mock import patch
import zipfile

from quantlab.core import canonical_json, content_hash
from quantlab.data import SessionCalendar, aggregate_ticks
from quantlab.reporting import demo_config
from quantlab.trading.domain.validation import DomainError
from quantlab.trading.runtime import e1_protocol as protocol
from quantlab.trading.runtime import e1_qualification as qualification
from quantlab.trading.runtime import e1_source as source
from quantlab.trading.runtime import e1_store as store
from quantlab.trading.runtime.e1_reader import read_e1_summaries
from quantlab.verdict import LEVELS
from tests import test_e1_qualification as base

UTC = timezone.utc
BEFORE, AFTER, CONTRACT, SPEC = base.BEFORE, base.AFTER, base.CONTRACT, base.SPEC
MONTH = CONTRACT.rsplit(':', 1)[1]
HEADER = ('成交日期', '商品代號', '到期月份(週別)', '成交時間', '成交價格', '成交數量(B+S)', '近月價格', '遠月價格', '開盤集合競價')
PAGE = 'https://www.taifex.com.tw/cht/3/futPrevious30DaysSalesData'
REAL_PAGE, REAL_ARCHIVE = source.fetch_page, source.fetch_archive


def minute_calendar(count=120, *, include_end=True, first=1):
    sessions = []
    for index in range(count):
        at = BEFORE + timedelta(days=first + index, minutes=45)
        row = {
            'open': at,
            'end': at + timedelta(hours=5),
            'trade_date': at.date().isoformat(),
            'session': 'day',
            'contract_id': CONTRACT,
            'source': 'explicit-synthetic-test-calendar',
        }
        if include_end:
            row['include_end'] = True
        sessions.append(row)
    return SessionCalendar(sessions, version='synthetic-e1-minute-calendar-v1')


def day_ticks(trade_date, *, base_price, skip=(), closing=True):
    """Two ticks in every one of the 300 minutes of the day session, plus the closing tick."""
    stamp = trade_date.replace('-', '')
    rows = []
    for minute in range(300):
        if minute in skip:
            continue
        clock = (datetime(2000, 1, 1, 8, 45) + timedelta(minutes=minute)).strftime('%H%M')
        price = base_price + (minute * 7) % 23
        rows.append((stamp, 'TMF', MONTH, clock + '00', price, 2, '-', '-', '*' if minute == 0 else ' '))
        rows.append((stamp, 'TMF', MONTH, clock + '30', price + 1 + minute % 3, 2 * (1 + minute % 4), '-', '-', ' '))
    if closing:
        rows.append((stamp, 'TMF', MONTH, '134500', base_price + 5, 2, '-', '-', ' '))
    return rows


def noise(trade_date):
    """Rows the real archive carries that never belong to the planned day session."""
    stamp = trade_date.replace('-', '')
    previous = (date.fromisoformat(trade_date) - timedelta(days=1)).strftime('%Y%m%d')
    return [
        (stamp, 'MTX', MONTH, '090000', 99999, 2, '-', '-', ' '),
        (stamp, 'TMF', '202801', '090000', 99998, 2, '-', '-', ' '),
        (stamp, 'TMF', MONTH + '/202801', '090000', 15, 2, 30, 40, ' '),
        (previous, 'TMF', MONTH, '153000', 99997, 2, '-', '-', ' '),
        (stamp, 'TMF', MONTH, '030000', 99996, 2, '-', '-', ' '),
        (stamp, 'TMF', MONTH, '153000', 99995, 2, '-', '-', ' '),
        (stamp, 'TMF', MONTH, '134501', 99994, 2, '-', '-', ' '),
        (stamp, 'TMF', MONTH, '084459', 99993, 2, '-', '-', ' '),
    ]


def oracle(trade_date, rows):
    """Independent minute OHLCV of the day-session outright rows: (minute, o, h, l, c, volume)."""
    stamp = trade_date.replace('-', '')
    grouped = {}
    for stamp_text, product, expiry, clock, price, quantity, near, far, flag in rows:
        if product != 'TMF' or expiry != MONTH or stamp_text != stamp or not '084500' <= clock <= '134500':
            continue
        minute = min(int(clock[:2]) * 60 + int(clock[2:4]) - (8 * 60 + 45), 299)
        grouped.setdefault(minute, []).append((clock, int(price), int(quantity) // 2))
    result = []
    for minute in sorted(grouped):
        ticks = sorted(grouped[minute], key=lambda tick: tick[0])
        prices = [tick[1] for tick in ticks]
        result.append((minute, prices[0], max(prices), min(prices), prices[-1], sum(tick[2] for tick in ticks)))
    return result


def csv_bytes(rows, *, header=HEADER, pad=True):
    text = io.StringIO()
    writer = csv.writer(text, lineterminator='\r\n')
    writer.writerow(header[:-1] + (header[-1] + ' ',))
    for row in rows:
        values = [str(value) for value in row]
        if pad:
            values[1], values[2] = values[1].ljust(7), values[2].ljust(11)
        writer.writerow(values)
    return text.getvalue().encode('cp950')


def zip_bytes(content, *, names=('Daily.csv',)):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, 'w', zipfile.ZIP_DEFLATED) as archive:
        for name in names:
            archive.writestr(name, content)
    return buffer.getvalue()


def url_for(trade_date):
    year, month, day = trade_date.split('-')
    return f'https://www.taifex.com.tw/file/taifex/Dailydownload/DailydownloadCSV/Daily_{year}_{month}_{day}.zip'


class Official:
    """The listing page and the per-trading-date archives, as the host's two fetch seams see them."""

    cache = {}

    def __init__(self, calendar):
        self.rows, self.zips, self.requests = {}, {}, []
        for index, session in enumerate(calendar.sessions):
            key = (session['trade_date'], index)
            if key not in Official.cache:
                rows = day_ticks(session['trade_date'], base_price=20000 + index * 3) + noise(session['trade_date'])
                Official.cache[key] = (rows, zip_bytes(csv_bytes(rows)))
            self.rows[session['trade_date']], self.zips[url_for(session['trade_date'])] = Official.cache[key]

    def replace(self, trade_date, rows=None, raw=None):
        if rows is not None:
            self.rows[trade_date] = rows
        self.zips[url_for(trade_date)] = raw if raw is not None else zip_bytes(csv_bytes(self.rows[trade_date]))

    def drop(self, trade_date):
        del self.zips[url_for(trade_date)]

    def page(self):
        return ('<html><body>' + ''.join(f'<a href="{url}">file</a>' for url in sorted(self.zips)) + '</body></html>').encode()

    def archive(self, url):
        self.requests.append(url)
        return self.zips[url]


_TEMPLATES = {}


def captured_template(interval, mode):
    """Freeze and capture one full plan once per module; evaluation tests restore it in milliseconds
    instead of replaying 120 sessions of ticks each time."""
    key = (interval, mode)
    if key not in _TEMPLATES:
        root = Path(mkdtemp(prefix='markauto-e1-minute-'))
        unittest.addModuleCleanup(shutil.rmtree, root, True)
        workspace = root / 'state'
        workspace.mkdir()
        registry = root / 'controls' / 'holdout-registry.sqlite3'
        calendar = minute_calendar(120)
        official = Official(calendar)
        clock = {'now': BEFORE}
        host = qualification.E1QualificationHost(workspace, registry_path=registry)
        with (
            patch.object(protocol, 'utc_now', side_effect=lambda: clock['now']),
            patch.object(source, 'fetch_page', side_effect=official.page),
            patch.object(source, 'fetch_archive', side_effect=official.archive),
        ):
            reference = host.freeze(
                campaign_ref='synthetic-campaign',
                contract_id=CONTRACT,
                signal_spec_json=SPEC,
                calendar=calendar,
                config=replace(demo_config(), instrument_expiries={CONTRACT: '2027-12-15'}),
                evidence_mode=mode,
                dataset_interval=interval,
            )
            clock['now'] = AFTER
            for _ in range(20):
                host.capture(reference, network_authorized=True)
        template = root / 'template.sqlite3'
        with closing(sqlite3.connect(registry)) as live, closing(sqlite3.connect(template)) as saved:
            live.backup(saved)
        _TEMPLATES[key] = (workspace, registry, template, reference)
    return _TEMPLATES[key]


def complete_outcome(function, args, **kwargs):
    return {
        'value': {
            'verdict': 'statistical_edge',
            'sample_count': len({bar.trade_date for bar in args[0].bars}),
            'result_hash': content_hash(['synthetic-result', args[1]]),
        }
    }


class MinuteTestCase(unittest.TestCase):
    sessions = 120

    def setUp(self):
        self.temporary = TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.workspace = self.root / 'state'
        self.workspace.mkdir()
        self.registry = self.root / 'controls' / 'holdout-registry.sqlite3'
        self.host = qualification.E1QualificationHost(self.workspace, registry_path=self.registry)
        self.calendar = minute_calendar(self.sessions)
        self.config = replace(demo_config(), instrument_expiries={CONTRACT: '2027-12-15'})
        self.official = Official(self.calendar)
        self.now = BEFORE
        for patcher in (
            patch.object(protocol, 'utc_now', side_effect=lambda: self.now),
            patch.object(source, 'fetch_page', side_effect=lambda: self.official.page()),
            patch.object(source, 'fetch_archive', side_effect=lambda url: self.official.archive(url)),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def freeze(self, interval='1m', **changes):
        values = {
            'campaign_ref': 'synthetic-campaign',
            'contract_id': CONTRACT,
            'signal_spec_json': SPEC,
            'calendar': self.calendar,
            'config': self.config,
            'dataset_interval': interval,
        }
        values.update(changes)
        return self.host.freeze(**values)

    def capture_once(self, reference):
        self.now = AFTER
        self.assertIsNone(self.host.capture(reference, network_authorized=True))

    def captured(self, reference):
        with base.database(self.registry) as db:
            return [slot for (slot,) in db.execute('SELECT slot FROM e1_captures WHERE reference=? ORDER BY slot', (reference,))]

    def capture_all(self, reference):
        for _ in range(len(self.calendar.sessions)):
            self.capture_once(reference)
            if len(self.captured(reference)) == len(self.calendar.sessions):
                return
        self.fail('capture never finished')

    def complete(self, reference):
        self.capture_all(reference)
        with patch.object(qualification, '_run_bounded', side_effect=complete_outcome):
            self.assertIsNone(self.host.evaluate(reference))

    def use_captured(self, interval, mode='production'):
        """Continue from a fully captured plan: a fresh copy of its registry, the clock after the window."""
        workspace, registry, template, reference = captured_template(interval, mode)
        with closing(sqlite3.connect(template)) as saved, closing(sqlite3.connect(registry)) as live:
            saved.backup(live)
        self.workspace, self.registry = workspace, registry
        self.host = qualification.E1QualificationHost(workspace, registry_path=registry)
        self.now = AFTER
        return reference

    def status(self, reference):
        with store.connection(self.registry) as db:
            return store.load(db, reference, self.workspace)[1]

    def refused(self, function):
        with self.assertRaises(DomainError) as caught:
            function()
        self.assertEqual(str(caught.exception), 'candidate_unavailable')
        self.assertIsNone(caught.exception.__cause__)

    def stored_dataset(self, reference):
        with store.connection(self.registry) as db:
            plan = store.load(db, reference, self.workspace)[0]
            captures = db.execute('SELECT slot,payload,captured_at,digest FROM e1_captures WHERE reference=? ORDER BY slot', (reference,)).fetchall()
        return plan, source.captured_dataset(plan, captures)


class MinutePlanTests(MinuteTestCase):
    def test_policy_pins_the_minute_rules(self):
        self.assertEqual(protocol.POLICY['version'], 'm3-e1-policy-v4')
        self.assertEqual(protocol.POLICY['dataset_intervals'], ['1d', '1m', '5m'])
        self.assertEqual(protocol.POLICY['max_minute_sessions'], 260)
        self.assertEqual(protocol.POLICY['max_capture_sessions'], 8)
        self.assertEqual(protocol.POLICY['minimum_observations'], 120)
        self.assertEqual(protocol.INTERVAL_MINUTES, {'1m': 1, '5m': 5})
        self.assertEqual(protocol.TICK_SOURCE_URL, PAGE)
        self.assertEqual(protocol.source_url_for('1d'), protocol.SOURCE_URL)
        self.assertEqual(protocol.source_url_for('1m'), PAGE)
        self.assertIn('downloads.py', protocol.SOURCE_FILES)

    def test_minute_plans_freeze_with_their_interval_and_tick_source(self):
        for interval in ('1m', '5m'):
            with self.subTest(interval=interval):
                with TemporaryDirectory() as other:
                    host = qualification.E1QualificationHost(self.workspace, registry_path=Path(other) / 'controls' / 'registry.sqlite3')
                    reference = host.freeze(
                        campaign_ref='synthetic-campaign',
                        contract_id=CONTRACT,
                        signal_spec_json=SPEC,
                        calendar=self.calendar,
                        config=self.config,
                        dataset_interval=interval,
                    )
                    with store.connection(Path(other) / 'controls' / 'registry.sqlite3') as db:
                        plan = store.load(db, reference, self.workspace)[0]
                    self.assertEqual((plan['dataset_interval'], plan['source_url']), (interval, PAGE))
                    self.assertEqual(plan['policy'], protocol.POLICY)

    def test_expected_bars_per_interval(self):
        plan = {'dataset_interval': '1d'}
        self.assertEqual(protocol.expected_bars(plan, self.calendar), 120)
        self.assertEqual(protocol.expected_bars({'dataset_interval': '1m'}, self.calendar), 120 * 300)
        self.assertEqual(protocol.expected_bars({'dataset_interval': '5m'}, self.calendar), 120 * 60)

    def test_unknown_interval_refuses_before_anything_is_reserved(self):
        for interval in ('15m', '1h', 'tick', '', None, ['1m']):
            with self.subTest(interval=interval):
                self.refused(lambda: self.freeze(interval))
        self.assertFalse(self.registry.exists())

    def test_minute_windows_the_engine_cannot_score_refuse(self):
        windows = {
            'session without the closing-tick flag': (minute_calendar(120, include_end=False), self.config),
            'too many sessions': (minute_calendar(261), self.config),
            'expiry day inside the window': (self.calendar, replace(self.config, instrument_expiries={CONTRACT: self.calendar.sessions[-1]['trade_date']})),
            'daily settlement mode': (self.calendar, replace(self.config, settlement_mode='daily_mtm')),
            'settlement events': (self.calendar, replace(self.config, settlement_events=({'kind': 'daily'},))),
            'roll events': (self.calendar, replace(self.config, roll_events=({'known_at': 1},))),
        }
        for name, (calendar, config) in windows.items():
            with self.subTest(name):
                self.refused(lambda: self.freeze(calendar=calendar, config=config))
        self.assertFalse(self.registry.exists())

    def test_the_same_windows_stay_open_to_daily_plans(self):
        # Only the minute engine run needs these; the daily protocol is unchanged.
        calendar, _ = base.fixtures()
        reference = self.host.freeze(
            campaign_ref='synthetic-campaign', contract_id=CONTRACT, signal_spec_json=SPEC, calendar=calendar, config=self.config, dataset_interval='1d'
        )
        with store.connection(self.registry) as db:
            plan = store.load(db, reference, self.workspace)[0]
        self.assertEqual((plan['dataset_interval'], plan['source_url']), ('1d', protocol.SOURCE_URL))

    def test_plan_interval_and_source_must_agree(self):
        reference = self.freeze('1m')
        with store.connection(self.registry) as db:
            plan = store.load(db, reference, self.workspace)[0]
        for field, value in (('source_url', protocol.SOURCE_URL), ('dataset_interval', '1d'), ('dataset_interval', '15m')):
            with self.subTest(field=field, value=value):
                with self.assertRaises(DomainError):
                    protocol.validate_plan({**plan, field: value}, workspace=self.workspace, registry=self.registry)
        daily, _ = base.fixtures()
        host = qualification.E1QualificationHost(self.workspace, registry_path=self.root / 'other' / 'registry.sqlite3')
        daily_reference = host.freeze(campaign_ref='synthetic-campaign', contract_id=CONTRACT, signal_spec_json=SPEC, calendar=daily, config=self.config)
        with store.connection(self.root / 'other' / 'registry.sqlite3') as db:
            daily_plan = store.load(db, daily_reference, self.workspace)[0]
        with self.assertRaises(DomainError):
            protocol.validate_plan({**daily_plan, 'source_url': PAGE}, workspace=self.workspace, registry=self.root / 'other' / 'registry.sqlite3')

    def test_a_minute_window_overlapping_a_daily_window_of_the_product_refuses(self):
        daily, _ = base.fixtures()
        self.host.freeze(campaign_ref='synthetic-campaign', contract_id=CONTRACT, signal_spec_json=SPEC, calendar=daily, config=self.config)
        self.refused(lambda: self.freeze('1m'))


class OfficialRowTests(MinuteTestCase):
    def session(self, index=0):
        return self.calendar.sessions[index]

    def plan(self, **changes):
        plan = {'contract_id': CONTRACT, 'evidence_mode': 'production', 'calendar': {'version': self.calendar.version}}
        plan.update(changes)
        return plan

    def row(self, rows, index=0, plan=None):
        raw = csv_bytes(rows)
        return source._session_row(plan or self.plan(), self.session(index), raw, '1' * 64, 'official_site')

    def test_day_rows_keep_only_the_planned_contract_inside_the_session_window(self):
        trade_date = self.session()['trade_date']
        rows = day_ticks(trade_date, base_price=20000) + noise(trade_date)
        kept = source._day_rows(CONTRACT, self.session(), source._text(csv_bytes(rows)))
        self.assertEqual(len(kept), 601)
        self.assertEqual({row[1].strip() for row in kept}, {'TMF'})
        self.assertEqual({row[2].strip() for row in kept}, {MONTH})
        self.assertEqual(min(row[3] for row in kept), '084500')
        self.assertEqual(max(row[3] for row in kept), '134500')

    def test_day_rows_refuse_a_changed_schema_or_malformed_row(self):
        trade_date = self.session()['trade_date']
        good = day_ticks(trade_date, base_price=20000)[:2]
        cases = {
            'renamed column': csv_bytes(good, header=HEADER[:3] + ('time',) + HEADER[4:]),
            'missing column': b'x,y\r\n1,2\r\n',
            'short row': csv_bytes(good) + b'20270102,TMF\r\n',
            'clock not six digits': csv_bytes(good + [(trade_date.replace('-', ''), 'TMF', MONTH, '9:00', 1, 2, '-', '-', ' ')]),
        }
        for name, raw in cases.items():
            with self.subTest(name):
                with self.assertRaises(DomainError):
                    source._day_rows(CONTRACT, self.session(), source._text(raw))

    def test_text_reads_utf8_and_cp950_and_refuses_binary(self):
        self.assertEqual(source._text('成交'.encode('utf-8-sig')), '成交')
        self.assertEqual(source._text('成交'.encode('cp950')), '成交')
        with self.assertRaises(DomainError):
            source._text(b'a\x00b')

    def test_a_complete_session_becomes_its_exact_minute_grid(self):
        trade_date = self.session()['trade_date']
        rows = day_ticks(trade_date, base_price=20000) + noise(trade_date)
        result = self.row(rows)
        self.assertEqual(result['tick_count'], 601)
        self.assertEqual(result['member_sha256'], '1' * 64)
        self.assertEqual(result['origin'], 'official_site')
        expected = oracle(trade_date, rows)
        self.assertEqual(len(result['bars']), 300)
        self.assertEqual(len(expected), 300)
        opens = self.session()['open']
        for (minute, o, h, l, c, v), item in zip(expected, result['bars']):
            start = opens + timedelta(minutes=minute)
            self.assertEqual(
                item,
                [protocol.text_time(start), protocol.text_time(start + timedelta(minutes=1)), str(o), str(h), str(l), str(c), v],
            )

    def test_the_closing_tick_at_the_session_end_joins_the_last_minute(self):
        trade_date = self.session()['trade_date']
        with_close = self.row(day_ticks(trade_date, base_price=20000, closing=True))
        without = self.row(day_ticks(trade_date, base_price=20000, closing=False))
        self.assertEqual(with_close['bars'][:299], without['bars'][:299])
        self.assertEqual(with_close['bars'][299][5], str(20000 + 5))
        self.assertEqual(with_close['bars'][299][6], without['bars'][299][6] + 1)
        self.assertEqual(len(with_close['bars']), 300)

    def test_a_minute_nobody_traded_in_is_never_filled_in(self):
        trade_date = self.session()['trade_date']
        for skipped in (0, 150, 299):
            with self.subTest(skipped=skipped):
                self.assertIsNone(self.row(day_ticks(trade_date, base_price=20000, skip=(skipped,), closing=False)))

    def test_a_file_without_any_planned_session_row_is_not_complete_yet(self):
        trade_date = self.session()['trade_date']
        self.assertIsNone(self.row(noise(trade_date)))
        self.assertIsNone(self.row([]))

    def test_malformed_ticks_in_the_planned_window_refuse(self):
        trade_date = self.session()['trade_date']
        rows = day_ticks(trade_date, base_price=20000)
        stamp = trade_date.replace('-', '')
        for name, extra in {
            'odd B+S quantity': (stamp, 'TMF', MONTH, '100000', 20000, 3, '-', '-', ' '),
            'spread price columns on an outright row': (stamp, 'TMF', MONTH, '100000', 20000, 2, 5, 6, ' '),
            'non-numeric price': (stamp, 'TMF', MONTH, '100000', 'abc', 2, '-', '-', ' '),
        }.items():
            with self.subTest(name):
                with self.assertRaises(DomainError):
                    self.row(rows + [extra])

    def test_synthetic_mode_labels_the_session_data_synthetic(self):
        trade_date = self.session()['trade_date']
        rows = day_ticks(trade_date, base_price=20000)
        self.assertEqual(len(self.row(rows, plan=self.plan(evidence_mode='synthetic_validation'))['bars']), 300)

    def test_five_minute_buckets_equal_direct_tick_aggregation(self):
        trade_date = self.session()['trade_date']
        rows = day_ticks(trade_date, base_price=20000) + noise(trade_date)
        session = self.session()
        plan = {
            'contract_id': CONTRACT,
            'evidence_mode': 'production',
            'calendar': {'version': self.calendar.version},
            'dataset_interval': '5m',
        }
        result = source._session_row(plan, session, csv_bytes(rows), '1' * 64, 'official_site')
        minutes = source._minute_bars(plan, session, result, '2' * 64)
        buckets = source._rebucket(minutes, 5)
        ticks = []
        for stamp, product, expiry, clock, price, quantity, near, far, flag in rows:
            if product == 'TMF' and expiry == MONTH and stamp == trade_date.replace('-', '') and '084500' <= clock <= '134500':
                moment = datetime(int(stamp[:4]), int(stamp[4:6]), int(stamp[6:]), int(clock[:2]), int(clock[2:4]), int(clock[4:]))
                ticks.append(
                    {
                        'timestamp': moment.replace(tzinfo=timezone(timedelta(hours=8))).astimezone(UTC),
                        'contract_id': CONTRACT,
                        'price': Decimal(price),
                        'quantity': int(quantity) // 2,
                        'source_type': 'official_local',
                    }
                )
        direct = aggregate_ticks(ticks, timeframe_minutes=5, calendar=SessionCalendar([dict(session)], version=self.calendar.version))
        self.assertEqual(len(direct.bars), 60)
        self.assertEqual(len(buckets), 60)
        for mine, theirs in zip(buckets, direct.bars):
            self.assertEqual(
                (mine.timestamp, mine.end, mine.open, mine.high, mine.low, mine.close, mine.volume),
                (theirs.timestamp, theirs.end, theirs.open, theirs.high, theirs.low, theirs.close, theirs.volume),
            )

    def test_rebucket_refuses_a_partial_bucket(self):
        trade_date = self.session()['trade_date']
        plan = {'contract_id': CONTRACT, 'evidence_mode': 'production', 'calendar': {'version': self.calendar.version}}
        minutes = source._minute_bars(plan, self.session(), self.row(day_ticks(trade_date, base_price=20000)), '2' * 64)
        self.assertEqual(source._rebucket(minutes, 1), minutes)
        with self.assertRaises(DomainError):
            source._rebucket(minutes[:299], 5)


class PendingSessionTests(MinuteTestCase):
    def test_only_closed_sessions_of_an_earlier_taipei_day_are_asked_for(self):
        session = self.calendar.sessions[0]
        closed = session['end']
        for when, expected in (
            (closed - timedelta(minutes=1), []),
            (closed + timedelta(hours=1), []),
            (closed + timedelta(hours=10, minutes=14), []),
            (closed + timedelta(hours=10, minutes=15), [0]),
            (closed + timedelta(days=3), [0, 1, 2]),
        ):
            with self.subTest(when=when.isoformat()):
                found = source.pending_slots(self.calendar, set(), when)
                self.assertEqual([slot for slot in found if slot < 3], expected)

    def test_captured_sessions_are_not_asked_for_again(self):
        self.assertEqual(source.pending_slots(self.calendar, set(), AFTER), list(range(120)))
        self.assertEqual(source.pending_slots(self.calendar, {0, 1, 5}, AFTER)[:6], [2, 3, 4, 6, 7, 8])
        self.assertEqual(source.pending_slots(self.calendar, set(range(120)), AFTER), [])


class MinuteSourceTests(MinuteTestCase):
    def plan(self):
        reference = self.freeze('1m')
        with store.connection(self.registry) as db:
            return store.load(db, reference, self.workspace)[0]

    def test_rows_carry_the_archive_digest_and_the_planned_sessions_only(self):
        plan = self.plan()
        selected = source.minute_rows(plan, set(), AFTER)
        self.assertEqual(sorted(selected), list(range(8)))
        for slot, (row, digest) in selected.items():
            self.assertEqual(digest, hashlib.sha256(self.official.zips[url_for(self.calendar.sessions[slot]['trade_date'])]).hexdigest())
            self.assertEqual(len(row['bars']), 300)
        self.assertEqual(len(self.official.requests), 8)

    def test_sessions_the_page_does_not_list_are_skipped(self):
        plan = self.plan()
        self.official.drop(self.calendar.sessions[1]['trade_date'])
        selected = source.minute_rows(plan, set(), AFTER)
        self.assertEqual(sorted(selected), [0, 2, 3, 4, 5, 6, 7, 8])

    def test_sessions_that_are_no_longer_listed_cannot_starve_the_ones_behind_them(self):
        plan = self.plan()
        for index in range(10):
            self.official.drop(self.calendar.sessions[index]['trade_date'])
        self.assertEqual(sorted(source.minute_rows(plan, set(), AFTER)), list(range(10, 18)))
        self.assertEqual(sorted(source.minute_rows(plan, set(range(10, 14)), AFTER)), list(range(14, 22)))

    def test_an_incomplete_archive_is_skipped_not_terminal(self):
        plan = self.plan()
        trade_date = self.calendar.sessions[2]['trade_date']
        self.official.replace(trade_date, day_ticks(trade_date, base_price=1, skip=(10,)))
        self.assertNotIn(2, source.minute_rows(plan, set(), AFTER))

    def test_transport_and_listing_failures_are_unavailable(self):
        plan = self.plan()
        for name, patcher in {
            'page transport': patch.object(source, 'fetch_page', side_effect=OSError('down')),
            'page validation': patch.object(source, 'fetch_page', side_effect=source.ValidationError('HTTP 503')),
            'no archive links': patch.object(source, 'fetch_page', return_value=b'<html>nothing</html>'),
            'archive transport': patch.object(source, 'fetch_archive', side_effect=OSError('reset')),
            'archive validation': patch.object(source, 'fetch_archive', side_effect=source.ValidationError('truncated')),
        }.items():
            with self.subTest(name), patcher:
                with self.assertRaises(source.SourceUnavailable):
                    source.minute_rows(plan, set(), AFTER)

    def test_files_that_are_present_but_wrong_refuse(self):
        plan = self.plan()
        trade_date = self.calendar.sessions[0]['trade_date']
        rows = day_ticks(trade_date, base_price=20000)
        cases = {
            'not a zip': b'PK-not-really',
            'two members': zip_bytes(csv_bytes(rows), names=('a.csv', 'b.csv')),
            'wrong member type': zip_bytes(csv_bytes(rows), names=('a.rpt',)),
            'empty archive': zip_bytes(b'', names=()),
        }
        for name, raw in cases.items():
            with self.subTest(name):
                self.official.replace(trade_date, raw=raw)
                with self.assertRaises(DomainError):
                    source.minute_rows(plan, set(), AFTER)

    def test_the_two_fetch_seams_ask_the_official_site_with_bounds(self):
        with patch.object(source.downloads, 'fetch', return_value=b'x') as fetch:
            self.assertEqual(REAL_PAGE(), b'x')
            self.assertEqual(REAL_ARCHIVE(url_for('2027-01-02')), b'x')
        (page, archive) = fetch.call_args_list
        self.assertEqual((page.args, page.kwargs), ((PAGE,), {'limit': source.downloads.MAX_PAGE}))
        self.assertEqual((archive.args, archive.kwargs), ((url_for('2027-01-02'),), {'limit': source.downloads.MAX_DOWNLOAD}))


class MinuteCaptureTests(MinuteTestCase):
    def test_capture_writes_complete_sessions_in_bounded_batches(self):
        reference = self.freeze('1m')
        self.capture_once(reference)
        self.assertEqual(self.captured(reference), list(range(8)))
        self.assertEqual(self.status(reference), 'captured')
        self.capture_once(reference)
        self.assertEqual(self.captured(reference), list(range(16)))
        with base.database(self.registry) as db:
            payload, digest = db.execute('SELECT payload,digest FROM e1_captures WHERE reference=? AND slot=0', (reference,)).fetchone()
        captured = json.loads(payload)
        self.assertEqual(set(captured), {'row', 'response_digest'})
        self.assertEqual(len(captured['row']['bars']), 300)
        self.assertEqual(content_hash(captured), digest)

    def test_a_second_capture_never_rewrites_a_stored_session(self):
        reference = self.freeze('1m')
        self.capture_once(reference)
        with base.database(self.registry) as db:
            before = db.execute('SELECT slot,payload,captured_at FROM e1_captures ORDER BY slot').fetchall()
        self.official.replace(self.calendar.sessions[0]['trade_date'], day_ticks(self.calendar.sessions[0]['trade_date'], base_price=5))
        self.capture_once(reference)
        with base.database(self.registry) as db:
            after = db.execute('SELECT slot,payload,captured_at FROM e1_captures ORDER BY slot').fetchall()
        self.assertEqual(after[:8], before)

    def test_sessions_that_are_not_published_yet_wait_without_ending_the_plan(self):
        reference = self.freeze('1m')
        for index in (0, 3):
            self.official.drop(self.calendar.sessions[index]['trade_date'])
        self.capture_once(reference)
        self.assertEqual(self.captured(reference), [1, 2, 4, 5, 6, 7, 8, 9])
        self.assertEqual(self.status(reference), 'captured')
        for index in (0, 3):
            self.official.replace(self.calendar.sessions[index]['trade_date'])
        self.capture_once(reference)
        self.assertEqual(self.captured(reference), list(range(16)))

    def test_nothing_new_leaves_a_quiet_captured_plan(self):
        reference = self.freeze('1m')
        self.now = BEFORE + timedelta(hours=1)
        self.assertIsNone(self.host.capture(reference, network_authorized=True))
        self.assertEqual(self.captured(reference), [])
        self.assertEqual(self.status(reference), 'captured')
        self.assertEqual(self.official.requests, [])

    def test_network_authorization_is_explicit(self):
        reference = self.freeze('1m')
        self.now = AFTER
        for value in (False, None, 1, 'yes'):
            self.refused(lambda: self.host.capture(reference, network_authorized=value))
        self.assertEqual(self.official.requests, [])
        self.assertEqual(self.status(reference), 'reserved')

    def test_an_unreachable_source_hands_the_claim_back_and_the_plan_lives_on(self):
        reference = self.freeze('1m')
        for failure in (OSError('down'), source.ValidationError('HTTP 503')):
            with patch.object(source, 'fetch_page', side_effect=failure):
                self.now = AFTER
                self.refused(lambda: self.host.capture(reference, network_authorized=True))
            self.assertEqual(self.status(reference), 'reserved')
            self.assertEqual(self.captured(reference), [])
        self.capture_once(reference)
        self.assertEqual(self.status(reference), 'captured')
        with patch.object(source, 'fetch_archive', side_effect=OSError('reset')):
            self.refused(lambda: self.host.capture(reference, network_authorized=True))
        self.assertEqual(self.status(reference), 'captured')
        self.assertEqual(self.captured(reference), list(range(8)))

    def test_a_failed_release_ends_the_plan_like_an_interrupted_capture(self):
        reference = self.freeze('1m')
        self.now = AFTER
        with patch.object(source, 'fetch_page', side_effect=OSError('down')), patch.object(store, 'release_capture', side_effect=RuntimeError('locked')):
            self.refused(lambda: self.host.capture(reference, network_authorized=True))
        self.assertEqual(self.status(reference), 'failed')

    def test_release_only_hands_back_a_capturing_claim(self):
        reference = self.freeze('1m')
        store.release_capture(self.registry, self.workspace, reference, 'captured')
        self.assertEqual(self.status(reference), 'reserved')
        with self.assertRaises(DomainError):
            store.release_capture(self.registry, self.workspace, reference, 'completed')
        with self.assertRaises(DomainError):
            store.release_capture(self.registry, self.workspace, 'f' * 64, 'reserved')

    def test_a_present_but_wrong_archive_ends_the_plan(self):
        reference = self.freeze('1m')
        self.official.replace(self.calendar.sessions[1]['trade_date'], raw=b'PK-not-really')
        self.now = AFTER
        self.refused(lambda: self.host.capture(reference, network_authorized=True))
        self.assertEqual(self.status(reference), 'failed')
        self.assertEqual(self.captured(reference), [])

    def test_a_failed_plan_still_blocks_its_window(self):
        reference = self.freeze('1m')
        self.official.replace(self.calendar.sessions[0]['trade_date'], raw=b'PK-not-really')
        self.now = AFTER
        self.refused(lambda: self.host.capture(reference, network_authorized=True))
        self.now = BEFORE
        self.refused(lambda: self.freeze('1m'))

    def test_the_minute_capture_does_not_touch_the_daily_endpoint(self):
        reference = self.freeze('1m')
        with patch.object(source, 'fetch_daily', side_effect=AssertionError('daily endpoint used')):
            self.capture_once(reference)
        self.assertEqual(len(self.captured(reference)), 8)


class MinuteEvaluationTests(MinuteTestCase):
    def payload(self, reference, slot):
        with base.database(self.registry) as db:
            return db.execute('SELECT payload FROM e1_captures WHERE reference=? AND slot=?', (reference, slot)).fetchone()[0]

    def test_a_complete_minute_plan_becomes_interval_bound_evidence(self):
        for interval, bars_per_session in (('1m', 300), ('5m', 60)):
            with self.subTest(interval=interval):
                reference = self.use_captured(interval)
                with patch.object(qualification, '_run_bounded', side_effect=complete_outcome):
                    self.assertIsNone(self.host.evaluate(reference))
                (evidence,) = read_e1_summaries(self.workspace, registry_path=self.registry)
                self.assertEqual((evidence.dataset_family, evidence.dataset_interval, evidence.sample_count), ('TMF', interval, 120))
                self.assertEqual((evidence.verdict, evidence.oos_consumed, evidence.candidate_ref), ('statistical_edge', True, reference))
                plan, (dataset, binding) = self.stored_dataset(reference)
                self.assertEqual(self.status(reference), 'completed')
                self.assertEqual(binding['bar_count'], 120 * bars_per_session)
                self.assertEqual(binding['source_type'], 'official_local')
                self.assertEqual(len(dataset.bars), 120 * bars_per_session)
                self.assertEqual({bar.session for bar in dataset.bars}, {'day'})
                self.assertEqual({bar.end - bar.timestamp for bar in dataset.bars}, {timedelta(minutes=int(interval[:-1]))})
                self.assertEqual((dataset.manifest['bar_granularity'], dataset.manifest['source_url']), (interval, PAGE))

    def test_the_minute_dataset_is_the_oracle_grid(self):
        reference = self.use_captured('1m')
        _, (dataset, binding) = self.stored_dataset(reference)
        first = self.calendar.sessions[0]
        expected = oracle(first['trade_date'], self.official.rows[first['trade_date']])
        for (minute, o, h, l, c, v), bar in zip(expected, dataset.bars):
            self.assertEqual(
                (bar.timestamp, bar.end, bar.open, bar.high, bar.low, bar.close, bar.volume),
                (first['open'] + timedelta(minutes=minute), first['open'] + timedelta(minutes=minute + 1), Decimal(o), Decimal(h), Decimal(l), Decimal(c), v),
            )
        digests = [json.loads(self.payload(reference, slot))['response_digest'] for slot in range(120)]
        self.assertEqual(binding['source_hash'], content_hash(digests))
        self.assertEqual(digests[0], hashlib.sha256(self.official.zips[url_for(first['trade_date'])]).hexdigest())

    def test_synthetic_validation_data_is_never_returned_as_evidence(self):
        reference = self.use_captured('1m', 'synthetic_validation')
        _, (dataset, binding) = self.stored_dataset(reference)
        self.assertEqual((binding['source_type'], dataset.manifest['source_type']), ('synthetic', 'synthetic'))
        with patch.object(qualification, '_run_bounded', side_effect=complete_outcome):
            self.assertIsNone(self.host.evaluate(reference))
        self.assertEqual(self.status(reference), 'completed')
        self.assertEqual(read_e1_summaries(self.workspace, registry_path=self.registry), ())

    def test_evaluating_before_every_session_is_captured_consumes_the_plan(self):
        reference = self.use_captured('1m')
        with base.database(self.registry) as db:
            db.execute('DELETE FROM e1_captures WHERE reference=? AND slot=5', (reference,))
        with patch.object(qualification, '_run_bounded', side_effect=complete_outcome):
            self.refused(lambda: self.host.evaluate(reference))
        self.assertEqual(self.status(reference), 'failed')
        self.assertEqual(read_e1_summaries(self.workspace, registry_path=self.registry), ())

    def test_evaluation_waits_for_the_last_planned_session_to_close(self):
        reference = self.use_captured('1m')
        self.now = self.calendar.sessions[-1]['end'] - timedelta(minutes=1)
        with patch.object(qualification, '_run_bounded', side_effect=complete_outcome):
            self.refused(lambda: self.host.evaluate(reference))
        self.assertEqual(self.status(reference), 'captured')

    def test_slow_dataset_replay_never_runs_inside_a_connection_deadline(self):
        # A write connection aborts statements five seconds after it opens; replaying a long
        # minute window takes longer than that, so the replay must happen with no lock held.
        reference = self.use_captured('1m')
        real = source.captured_dataset

        def slow(plan, captures):
            time.sleep(5.3)
            return real(plan, captures)

        with patch.object(source, 'captured_dataset', side_effect=slow), patch.object(qualification, '_run_bounded', side_effect=complete_outcome):
            self.assertIsNone(self.host.evaluate(reference))
        self.assertEqual(self.status(reference), 'completed')

    def test_the_claim_is_durable_before_the_replay_starts(self):
        reference = self.use_captured('1m')
        seen = []
        real = source.captured_dataset

        def watch(plan, captures):
            with store.connection(self.registry) as db:
                _, status, binding, _ = store.load(db, reference, self.workspace)
            seen.append((status, binding))
            return real(plan, captures)

        with patch.object(source, 'captured_dataset', side_effect=watch), patch.object(qualification, '_run_bounded', side_effect=complete_outcome):
            self.host.evaluate(reference)
        self.assertEqual(seen, [('evaluating', None)])
        # A second evaluation of the same plan has nothing left to claim.
        with patch.object(qualification, '_run_bounded', side_effect=complete_outcome):
            self.refused(lambda: self.host.evaluate(reference))
        self.assertEqual(self.status(reference), 'completed')

    def test_a_failed_replay_consumes_the_attempt_and_scores_nothing(self):
        reference = self.use_captured('1m')
        with patch.object(source, 'captured_dataset', side_effect=RuntimeError('replay broke')), patch.object(qualification, '_run_bounded') as scored:
            self.refused(lambda: self.host.evaluate(reference))
        scored.assert_not_called()
        self.assertEqual(self.status(reference), 'failed')
        with patch.object(qualification, '_run_bounded', side_effect=complete_outcome):
            self.refused(lambda: self.host.evaluate(reference))

    def test_a_binding_someone_else_wrote_is_never_overwritten(self):
        reference = self.use_captured('1m')
        real = source.captured_dataset

        def interfere(plan, captures):
            with base.database(self.registry) as db:
                db.execute("UPDATE e1_plans SET dataset_binding='{}' WHERE reference=?", (reference,))
            return real(plan, captures)

        with patch.object(source, 'captured_dataset', side_effect=interfere), patch.object(qualification, '_run_bounded') as scored:
            self.refused(lambda: self.host.evaluate(reference))
        scored.assert_not_called()
        self.assertEqual(self.status(reference), 'failed')

    def test_tampered_captured_bars_are_refused_at_evaluation(self):
        reference = self.use_captured('1m')
        payload = json.loads(self.payload(reference, 7))
        payload['row']['bars'][10][2] = '1'
        with base.database(self.registry) as db:
            db.execute('UPDATE e1_captures SET payload=? WHERE reference=? AND slot=7', (json.dumps(payload, sort_keys=True, separators=(',', ':')), reference))
        with patch.object(qualification, '_run_bounded', side_effect=complete_outcome):
            self.refused(lambda: self.host.evaluate(reference))
        self.assertEqual(self.status(reference), 'failed')

    def test_a_capture_row_with_the_wrong_shape_is_refused(self):
        reference = self.use_captured('1m')
        plan, _ = self.stored_dataset(reference)
        row = json.loads(self.payload(reference, 3))['row']
        session = self.calendar.sessions[3]
        broken = {
            'extra key': {**row, 'note': 1},
            'missing bar': {**row, 'bars': row['bars'][:-1]},
            'moved bar': {**row, 'bars': [row['bars'][1], row['bars'][0], *row['bars'][2:]]},
            'zero ticks': {**row, 'tick_count': 0},
            'bad member digest': {**row, 'member_sha256': 'nope'},
            'bad price': {**row, 'bars': [[*row['bars'][0][:2], 'x', *row['bars'][0][3:]], *row['bars'][1:]]},
            'float volume': {**row, 'bars': [[*row['bars'][0][:6], 1.5], *row['bars'][1:]]},
        }
        for name, value in broken.items():
            with self.subTest(name), self.assertRaises(DomainError):
                source._minute_bars(plan, session, value, '2' * 64)
        self.assertEqual(len(source._minute_bars(plan, session, row, '2' * 64)), 300)

    def test_reader_refuses_a_receipt_whose_bar_count_is_not_the_interval_grid(self):
        reference = self.use_captured('1m')
        with patch.object(qualification, '_run_bounded', side_effect=complete_outcome):
            self.host.evaluate(reference)
        self.assertEqual(len(read_e1_summaries(self.workspace, registry_path=self.registry)), 1)
        with base.database(self.registry) as db:
            binding = json.loads(db.execute('SELECT dataset_binding FROM e1_plans WHERE reference=?', (reference,)).fetchone()[0])
            binding['bar_count'] = 120
            db.execute('UPDATE e1_plans SET dataset_binding=? WHERE reference=?', (json.dumps(binding, sort_keys=True, separators=(',', ':')), reference))
        with self.assertRaises(DomainError):
            read_e1_summaries(self.workspace, registry_path=self.registry)

    def test_a_relabelled_interval_cannot_be_read_as_evidence(self):
        reference = self.use_captured('5m')
        with patch.object(qualification, '_run_bounded', side_effect=complete_outcome):
            self.host.evaluate(reference)
        with base.database(self.registry) as db:
            plan = db.execute('SELECT plan FROM e1_plans WHERE reference=?', (reference,)).fetchone()[0]
            self.assertIn('"dataset_interval":"5m"', plan)
            db.execute('UPDATE e1_plans SET plan=? WHERE reference=?', (plan.replace('"dataset_interval":"5m"', '"dataset_interval":"1m"'), reference))
        with self.assertRaises(DomainError):
            read_e1_summaries(self.workspace, registry_path=self.registry)

    def test_the_real_engine_scores_the_captured_minutes_and_the_receipt_matches_it(self):
        reference = self.use_captured('1m')
        plan, (dataset, _) = self.stored_dataset(reference)
        config = protocol.validate_plan(plan, workspace=self.workspace, registry=self.registry)[1]
        direct = qualification._evaluate(dataset, plan['spec_json'], config)
        self.assertEqual(direct['sample_count'], 120)
        self.assertIn(direct['verdict'], LEVELS)
        self.assertIsNone(self.host.evaluate(reference))
        with store.connection(self.registry) as db:
            receipt = store.load(db, reference, self.workspace)[3]
        self.assertEqual(receipt['outcome'], direct)
        (evidence,) = read_e1_summaries(self.workspace, registry_path=self.registry)
        self.assertEqual((evidence.dataset_interval, evidence.verdict, evidence.sample_count), ('1m', direct['verdict'], 120))


def calendar_with_expiry_day_last(count=120):
    """Sessions of a minute plan whose last session is the contract's expiry day (closes 13:30, not 13:45)."""
    rows = [dict(row) for row in minute_calendar(count).sessions]
    last = rows[-1]
    last['end'] = last['open'] + timedelta(hours=4, minutes=45)  # 13:30 Taipei, the TMF_EXPIRY_CLOSE
    return SessionCalendar(rows, version='synthetic-e1-minute-calendar-v1'), last['trade_date']


class WindowRuleIsolationTests(MinuteTestCase):
    def test_a_minute_window_ending_on_the_expiry_day_refuses_but_the_day_before_is_fine(self):
        # The pre-existing session-time rule accepts a 13:30 close on the expiry day, so only the new
        # minute rule (trade_date >= expiry) can refuse this window.  Mutation: `>=` -> `>`.
        calendar, expiry = calendar_with_expiry_day_last()
        config = replace(self.config, instrument_expiries={CONTRACT: expiry})
        self.refused(lambda: self.freeze('1m', calendar=calendar, config=config))
        self.assertFalse(self.registry.exists())
        # Control: the very same window is a valid DAILY plan, and moving the expiry one day later makes
        # the minute window (whose last session then is the day BEFORE expiry, full 13:45 close) valid.
        calendar_full = minute_calendar(120)
        later = (self.calendar.sessions[-1]['open'] + timedelta(days=1)).date().isoformat()
        reference = self.freeze('1m', calendar=calendar_full, config=replace(self.config, instrument_expiries={CONTRACT: later}))
        self.assertEqual(self.status(reference), 'reserved')

    def test_a_well_formed_roll_event_is_refused_for_minute_plans_only(self):
        # `{'known_at': 1}` (the PR's own fixture) fails config decoding long before the roll rule, so it
        # cannot isolate it.  A decodable roll event can.  Mutation: remove `config.roll_events`.
        first = self.calendar.sessions[0]['open']
        event = {
            'known_at': first - timedelta(days=1),
            'effective_at': first + timedelta(days=30),
            'from_contract': CONTRACT,
            'to_contract': base.NEXT_MONTH,
        }
        config = replace(self.config, roll_events=(event,), instrument_expiries={CONTRACT: '2027-12-15', base.NEXT_MONTH: '2028-01-19'})
        self.refused(lambda: self.freeze('1m', config=config))
        self.assertFalse(self.registry.exists())
        # Control: protocol.validate_plan accepts this very config for a daily plan, so the refusal above
        # is the minute rule and nothing else.
        daily, _ = base.fixtures()
        reference = self.host.freeze(
            campaign_ref='synthetic-campaign', contract_id=CONTRACT, signal_spec_json=SPEC, calendar=daily, config=config, dataset_interval='1d'
        )
        self.assertEqual(self.status(reference), 'reserved')


class EvaluationRaceTests(MinuteTestCase):
    def test_a_plan_cancelled_during_the_replay_is_never_bound_or_scored(self):
        # Mutation: drop `status='evaluating'` from the binding UPDATE.  Without it the binding is written
        # onto the cancelled plan and the engine runs for nothing before the receipt write refuses.
        reference = self.use_captured('1m')
        real = source.captured_dataset

        def cancelling(plan, captures):
            self.host.cancel(reference)
            return real(plan, captures)

        with (
            patch.object(source, 'captured_dataset', side_effect=cancelling),
            patch.object(qualification, '_run_bounded') as scored,
        ):
            self.refused(lambda: self.host.evaluate(reference))
        scored.assert_not_called()
        self.assertEqual(self.status(reference), 'cancelled')
        with store.connection(self.registry) as db:
            self.assertIsNone(store.load(db, reference, self.workspace)[2])


class CaptureIntegrityIsolationTests(MinuteTestCase):
    def completed(self):
        return self.use_captured('1m')

    def edit_capture(self, reference, slot, edit=None, captured_at=None):
        with base.database(self.registry) as db:
            payload = json.loads(db.execute('SELECT payload FROM e1_captures WHERE reference=? AND slot=?', (reference, slot)).fetchone()[0])
            if edit is not None:
                edit(payload)
                db.execute(
                    'UPDATE e1_captures SET payload=? WHERE reference=? AND slot=?',
                    (json.dumps(payload, sort_keys=True, separators=(',', ':')), reference, slot),
                )
            if captured_at is not None:
                db.execute('UPDATE e1_captures SET captured_at=? WHERE reference=? AND slot=?', (captured_at, reference, slot))

    def evaluate_refused(self, reference):
        with patch.object(qualification, '_run_bounded', side_effect=complete_outcome):
            self.refused(lambda: self.host.evaluate(reference))
        self.assertEqual(self.status(reference), 'failed')

    def test_a_valid_looking_edit_of_a_stored_bar_is_caught_by_the_capture_digest(self):
        # Mutation: drop `content_hash(captured) != digest` in _minute_dataset.  The PR's tamper test sets an
        # open price of 1, which Bar validation refuses anyway; a plausible +1 volume is only caught by the digest.
        reference = self.completed()
        self.edit_capture(reference, 7, edit=lambda payload: payload['row']['bars'][10].__setitem__(6, payload['row']['bars'][10][6] + 1))
        self.evaluate_refused(reference)

    def test_a_capture_stamped_before_its_session_closed_is_refused_at_replay(self):
        # Mutation: drop `timestamp(captured_at) < session['end']` in _minute_dataset.
        reference = self.completed()
        self.edit_capture(reference, 3, captured_at=protocol.text_time(self.calendar.sessions[3]['end'] - timedelta(minutes=1)))
        self.evaluate_refused(reference)

    def test_the_reader_refuses_a_coherently_rewritten_receipt_with_the_wrong_bar_count(self):
        # Mutation: drop the `bar_count == expected_bars` comparison in e1_reader.  The PR's test edits only the
        # binding, which the receipt's own binding hash already refuses; rewriting binding hash and receipt hash
        # together leaves the bar-count rule as the only defence.
        reference = self.completed()
        with patch.object(qualification, '_run_bounded', side_effect=complete_outcome):
            self.host.evaluate(reference)
        self.assertEqual(len(read_e1_summaries(self.workspace, registry_path=self.registry)), 1)
        with base.database(self.registry) as db:
            binding = json.loads(db.execute('SELECT dataset_binding FROM e1_plans WHERE reference=?', (reference,)).fetchone()[0])
            receipt = json.loads(db.execute('SELECT receipt FROM e1_plans WHERE reference=?', (reference,)).fetchone()[0])
            binding['bar_count'] = len(self.calendar.sessions)
            receipt['dataset_binding_hash'] = content_hash(binding)
            receipt['receipt_hash'] = content_hash({key: value for key, value in receipt.items() if key != 'receipt_hash'})
            db.execute(
                'UPDATE e1_plans SET dataset_binding=?, receipt=? WHERE reference=?',
                (canonical_json(binding), canonical_json(receipt), reference),
            )
        with self.assertRaises(DomainError):
            read_e1_summaries(self.workspace, registry_path=self.registry)


class StoredRowIsolationTests(MinuteTestCase):
    def setUp(self):
        super().setUp()
        reference = self.freeze('1m')
        self.capture_once(reference)
        with store.connection(self.registry) as db:
            self.plan = store.load(db, reference, self.workspace)[0]
        with base.database(self.registry) as db:
            self.row = json.loads(db.execute('SELECT payload FROM e1_captures WHERE reference=? AND slot=3', (reference,)).fetchone()[0])['row']
        self.session = self.calendar.sessions[3]

    def bars_with(self, index, position, value):
        bars = [list(item) for item in self.row['bars']]
        bars[index][position] = value
        return {**self.row, 'bars': bars}

    def test_each_stored_timestamp_is_checked_on_its_own(self):
        # Mutations: drop only the start check / only the end check of a stored 1-minute bar.  The PR's
        # 'moved bar' case breaks both timestamps at once, so either check alone satisfies it.
        start = self.row['bars'][20][0]
        end = self.row['bars'][20][1]
        for name, row in {
            'end one minute late': self.bars_with(20, 1, self.row['bars'][21][1]),
            'end equal to start': self.bars_with(20, 1, start),
            'start one minute late': self.bars_with(20, 0, end),
        }.items():
            with self.subTest(name), self.assertRaises(DomainError):
                source._minute_bars(self.plan, self.session, row, '2' * 64)


class ArchiveEdgeIsolationTests(MinuteTestCase):
    def test_a_malformed_tick_that_is_the_only_trade_of_its_minute_fails_instead_of_looking_empty(self):
        # Mutation: drop `quality['malformed_rows']` from the first guard of _session_row.  The importer drops
        # the malformed row, minute 10 then looks untraded and the session would be skipped silently forever.
        trade_date = self.calendar.sessions[0]['trade_date']
        rows = day_ticks(trade_date, base_price=20000, skip=(10,))
        rows.append((trade_date.replace('-', ''), 'TMF', MONTH, '085500', 20000, 3, '-', '-', ' '))  # odd B+S quantity
        plan = {'contract_id': CONTRACT, 'evidence_mode': 'production', 'calendar': {'version': self.calendar.version}}
        with self.assertRaises(DomainError):
            source._session_row(plan, self.calendar.sessions[0], csv_bytes(rows), '1' * 64, 'official_site')

    def test_a_plan_with_nothing_due_makes_no_request_at_all(self):
        # Mutation: drop `if not pending: return {}` in minute_rows (the listing page would be fetched, and an
        # unreachable page would turn a quiet capture into an error).
        reference = self.freeze('1m')
        self.now = BEFORE + timedelta(hours=1)
        with patch.object(source, 'fetch_page', side_effect=AssertionError('no request expected')):
            self.assertIsNone(self.host.capture(reference, network_authorized=True))
        self.assertEqual(self.status(reference), 'captured')


class ListingFormatIsolationTests(MinuteTestCase):
    def test_a_date_listed_only_as_a_fixed_width_rpt_is_not_listed_for_us(self):
        # Mutation: drop `item['format'] == 'csv'`.  The rpt link would be fetched and the wrong member type
        # would then end the plan; the session must simply stay pending.
        reference = self.freeze('1m')
        with store.connection(self.registry) as db:
            plan = store.load(db, reference, self.workspace)[0]
        trade_date = self.calendar.sessions[0]['trade_date']
        year, month, day = trade_date.split('-')
        rpt = f'https://www.taifex.com.tw/file/taifex/Dailydownload/Dailydownload/Daily_{year}_{month}_{day}.zip'
        self.official.zips.pop(url_for(trade_date))
        self.official.zips[rpt] = b'PK-rpt-never-fetched'
        selected = source.minute_rows(plan, set(), AFTER)
        self.assertNotIn(0, selected)
        self.assertEqual(sorted(selected), list(range(1, 9)))
        self.assertNotIn(rpt, self.official.requests)


class ArchiveRowFilterIsolationTests(MinuteTestCase):
    def session(self):
        return self.calendar.sessions[0]

    def test_rows_of_another_trade_date_inside_the_clock_window_never_enter(self):
        # Mutation: drop the `day != stamp` term of _day_rows.  Without it the importer sees ticks the
        # calendar does not cover and the whole session is refused (the plan would end).
        trade_date = self.session()['trade_date']
        rows = day_ticks(trade_date, base_price=20000)
        foreign = [
            ('20200101', 'TMF', MONTH, '100000', 99991, 2, '-', '-', ' '),
            ('29990101', 'TMF', MONTH, '100000', 99992, 2, '-', '-', ' '),
            (trade_date.replace('-', ''), 'TMF', MONTH + 'W2', '100000', 99993, 2, '-', '-', ' '),
        ]
        kept = source._day_rows(CONTRACT, self.session(), source._text(csv_bytes(rows + foreign)))
        self.assertEqual(len(kept), len(rows))
        plan = {'contract_id': CONTRACT, 'evidence_mode': 'production', 'calendar': {'version': self.calendar.version}}
        clean = source._session_row(plan, self.session(), csv_bytes(rows), '1' * 64, 'official_site')
        self.assertEqual(source._session_row(plan, self.session(), csv_bytes(rows + foreign), '1' * 64, 'official_site'), clean)


class ArchiveToleranceTests(MinuteTestCase):
    """Real archives are tolerated where the repository importer is: blank lines, HTTP protocol errors."""

    def test_a_blank_line_in_the_archive_is_not_a_malformed_tick(self):
        # The repository importer (csv.DictReader) skips blank lines; _day_rows must not end the plan over one.
        session = self.calendar.sessions[0]
        rows = day_ticks(session['trade_date'], base_price=20000)
        raw = csv_bytes(rows)
        plan = {'contract_id': CONTRACT, 'evidence_mode': 'production', 'calendar': {'version': self.calendar.version}}
        clean = source._session_row(plan, session, raw, '1' * 64, 'official_site')
        for name, variant in {'trailing blank line': raw + b'\r\n', 'blank line in the middle': raw.replace(b'\r\n', b'\r\n\r\n', 3)}.items():
            with self.subTest(name):
                self.assertEqual(source._session_row(plan, session, variant, '1' * 64, 'official_site'), clean)

    def test_http_protocol_errors_hand_the_claim_back_like_any_unreachable_source(self):
        reference = self.freeze('1m')
        for error in (client.IncompleteRead(b'abc', 10), client.BadStatusLine('x'), client.LineTooLong('status line')):
            with self.subTest(type(error).__name__):
                self.now = AFTER
                with patch.object(source, 'fetch_archive', side_effect=error):
                    self.refused(lambda: self.host.capture(reference, network_authorized=True))
                self.assertEqual(self.status(reference), 'reserved')


if __name__ == '__main__':
    unittest.main()
