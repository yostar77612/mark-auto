"""The host-only E1 operator tool (tools/e1_host.py), driven through its own command line.

Synthetic archives in the real file layout stand in for TAIFEX; nothing touches the network or
the owner's real research workspace (an AppPaths root in a temporary directory is always given).
"""

from contextlib import closing, contextmanager, redirect_stderr
from datetime import date, datetime, timedelta, timezone
import importlib
import io
from io import StringIO
import json
from pathlib import Path
import shutil
import sqlite3
from tempfile import mkdtemp
import threading
import time
import types
import unittest
from unittest.mock import patch

from quantlab.core import canonical_json
from quantlab.reporting import demo_config
from quantlab.trading.runtime import e1_protocol as protocol
from quantlab.trading.runtime import e1_qualification as qualification
from quantlab.trading.runtime import e1_source as source
from quantlab.trading.runtime import e1_store as store


class _Lazy:
    """Import a module on first use. Every CI shard imports every test module while it discovers tests, and a
    second copy of tests.test_e1_minute (about 1,200 lines of cases, imported here as tests.*) was enough to
    tip the Linux 3.12 paper-remaining slices into an unrelated native Qt crash; tools.e1_host pulls in the
    research workspace stack. Neither is needed unless these tests actually run."""

    def __init__(self, name):
        self._name = name

    def __getattr__(self, attribute):
        return getattr(importlib.import_module(self._name), attribute)


minute = _Lazy('tests.test_e1_minute')
e1_host = _Lazy('tools.e1_host')

UTC = timezone.utc
BEFORE = datetime(2027, 1, 1, tzinfo=UTC)
AFTER = BEFORE + timedelta(days=200)
CONTRACT = 'TAIFEX:TMF:202712'
SPEC = json.dumps({'strategy_id': 'synthetic_contract_test', 'family': 'trend', 'parameters': {'fast': 2, 'slow': 5}, 'rules': {}})
HOLIDAYS = ('2027-02-08', '2027-02-09', '2027-02-10')
RANGE = ('--first', '2027-01-04', '--last', '2027-06-30')
EXPIRY = '2027-12-15'
_TEMPLATE = {}


def fake_calendar(days):
    return types.SimpleNamespace(sessions=[{'trade_date': day} for day in days])


def one_case(cls):
    """Run every scenario of a class as sub-tests of a single test case, each on a fresh fixture.

    The scenarios are ordinary test methods (setUp, cleanups and subTest keep them isolated and individually
    reported), but the runner sees one case per class. Every CI shard discovers every test case, and about
    70 extra cases were enough to tip the Linux 3.12 paper-remaining slices, which never run these tests,
    into an unrelated native Qt crash (the same 70 trivial cases reproduce it)."""
    scenarios = {name: member for name, member in vars(cls).items() if name.startswith('test_') and callable(member)}
    for name in scenarios:
        delattr(cls, name)

    def test_scenarios(self):
        self.doCleanups()
        for name, scenario in sorted(scenarios.items()):
            with self.subTest(name):
                self.setUp()
                try:
                    scenario(self)
                finally:
                    self.doCleanups()

    test_scenarios.__doc__ = 'All scenarios of ' + cls.__name__ + ' (see one_case).'
    cls.test_scenarios = test_scenarios
    return cls


class ToolTestCase(unittest.TestCase):
    def setUp(self):
        self.root = Path(mkdtemp(prefix='markauto-e1-tool-'))
        self.addCleanup(shutil.rmtree, self.root, True)
        self.files = self.root / 'inputs'
        self.files.mkdir()
        self.bootstrap = self.root / 'MarkAuto'
        (self.bootstrap / 'state-v1').mkdir(parents=True)
        self.now = BEFORE
        self.spec_file = self.write('spec.json', SPEC)
        self.config_file = self.write('config.json', canonical_json(demo_config()))
        days = e1_host.trading_days(types.SimpleNamespace(dates_file=None, first='2027-01-04', last='2027-06-30', holiday=list(HOLIDAYS)))
        self.days = days
        self.official = minute.Official(fake_calendar(days))
        for patcher in (
            patch.object(protocol, 'utc_now', side_effect=lambda: self.now),
            patch.object(source, 'fetch_page', side_effect=lambda: self.official.page()),
            patch.object(source, 'fetch_archive', side_effect=lambda url: self.official.archive(url)),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def write(self, name, text):
        path = self.files / name
        path.write_text(text, encoding='utf-8')
        return str(path)

    @property
    def registry(self):
        return self.bootstrap / 'control-v1' / 'holdout-registry.sqlite3'

    def run_tool(self, *argv, bootstrap=True):
        out = StringIO()
        head = ['--bootstrap', str(self.bootstrap)] if bootstrap else []
        code = e1_host.main([*head, *argv], out=out)
        return code, out.getvalue()

    def freeze_arguments(self, *extra, interval='1m', holidays=HOLIDAYS, window=RANGE):
        arguments = ['freeze', '--spec', self.spec_file, '--config', self.config_file, '--campaign-ref', 'synthetic-campaign']
        arguments += ['--contract', CONTRACT, '--interval', interval, '--expiry', EXPIRY, *window]
        for day in holidays:
            arguments += ['--holiday', day]
        return [*arguments, *extra]

    def frozen(self, interval='1m', *extra):
        code, text = self.run_tool(*self.freeze_arguments('--commit', *extra, interval=interval))
        self.assertEqual(code, 0, text)
        for line in text.splitlines():
            if line.startswith('已凍結'):
                return line.rsplit('：', 1)[1].strip()
        self.fail(text)

    def capture(self, reference):
        self.now = AFTER
        return self.run_tool('capture', '--reference', reference, '--network')

    def host(self):
        return qualification.E1QualificationHost(self.bootstrap / 'state-v1', registry_path=self.registry)

    def use_template(self):
        """A frozen plan with every session captured. The capture calls are the slow part, so one copy is
        built per run and restored into the same bootstrap path (the plan embeds its absolute paths)."""
        if not _TEMPLATE:
            base = Path(mkdtemp(prefix='markauto-e1-tool-template-'))
            unittest.addModuleCleanup(shutil.rmtree, base, True)
            bootstrap = base / 'MarkAuto'
            (bootstrap / 'state-v1').mkdir(parents=True)
            own, self.bootstrap, self.now = self.bootstrap, bootstrap, BEFORE
            reference = self.frozen('1m')
            for _ in range(20):
                self.assertEqual(self.capture(reference)[0], 0)
            with closing(sqlite3.connect(self.registry)) as live, closing(sqlite3.connect(base / 'template.sqlite3')) as stored:
                live.backup(stored)
            _TEMPLATE.update(bootstrap=bootstrap, reference=reference, database=base / 'template.sqlite3')
            self.bootstrap = own
        self.bootstrap = _TEMPLATE['bootstrap']
        with closing(sqlite3.connect(_TEMPLATE['database'])) as stored, closing(sqlite3.connect(self.registry)) as live:
            stored.backup(live)
        self.now = AFTER
        return _TEMPLATE['reference']


@one_case
class FixtureTests(unittest.TestCase):
    def test_the_copied_fixture_constants_are_the_minute_tests_own(self):
        self.assertEqual((BEFORE, AFTER, CONTRACT, SPEC), (minute.BEFORE, minute.AFTER, minute.CONTRACT, minute.SPEC))


@one_case
class ConfigAndFreezeTests(ToolTestCase):
    def test_the_template_cannot_be_used_as_is(self):
        with redirect_stderr(StringIO()):
            code, text = self.run_tool('config-template')
        self.assertEqual(code, 0)
        self.assertIn('REPLACE', text)
        self.config_file = self.write('template.json', text)
        code, text = self.run_tool(*self.freeze_arguments('--commit'))
        self.assertEqual(code, 2)
        self.assertIn('未填的欄位', text)
        self.assertIn('initial_cash', text)
        self.assertIn('costs.commission_per_side', text)

    def test_a_dry_run_writes_nothing_and_says_how_to_commit(self):
        code, text = self.run_tool(*self.freeze_arguments())
        self.assertEqual(code, 0, text)
        self.assertIn('尚未凍結', text)
        self.assertIn('--commit', text)
        self.assertIn('綁定凍結當下的程式版本', text)
        self.assertIn(f'交易日 {len(self.days)} 天：2027-01-04', text)
        self.assertFalse(self.registry.exists())

    def test_commit_freezes_and_status_shows_calendar_facts_only(self):
        reference = self.frozen('1m')
        code, text = self.run_tool('status')
        self.assertEqual(code, 0)
        self.assertIn(reference, text)
        self.assertIn('週期 1m', text)
        self.assertIn(f'已擷取 0 天，待擷取 {len(self.days)} 天', text)
        self.assertIn('已凍結，等待擷取', text)

    def test_the_same_window_cannot_be_frozen_twice(self):
        self.frozen('1m')
        code, text = self.run_tool(*self.freeze_arguments('--commit', interval='5m'))
        self.assertEqual(code, 2)
        self.assertIn('重疊', text)

    def test_every_refusal_is_explained_before_anything_is_tried(self):
        cases = {
            'too few days': ((('--first', '2027-01-04', '--last', '2027-02-26')), '至少需要 120'),
            'first day already passed': ((('--first', '2026-12-01', '--last', '2027-06-30')), '晚於今天'),
            'minute window reaching expiry': ((('--first', '2027-01-04', '--last', '2028-01-14')), '最多 260'),
        }
        for name, (window, expected) in cases.items():
            with self.subTest(name):
                code, text = self.run_tool(*self.freeze_arguments(window=window))
                self.assertEqual(code, 2, text)
                self.assertIn(expected, text)
        window = ('--first', '2027-06-01', '--last', '2027-12-15')
        with self.subTest('expiry day inside a minute window'):
            code, text = self.run_tool(*self.freeze_arguments(window=window))
            self.assertEqual(code, 2, text)
            self.assertIn('不可包含到期日', text)
        self.assertFalse(self.registry.exists())

    def test_expiry_must_be_known_and_consistent(self):
        arguments = [value for value in self.freeze_arguments() if value not in ('--expiry', EXPIRY)]
        code, text = self.run_tool(*arguments)
        self.assertEqual(code, 2)
        self.assertIn('到期日缺少或互相矛盾', text)
        config = json.loads(canonical_json(demo_config()))
        config['instrument_expiries'] = {CONTRACT: '2027-12-22'}
        self.config_file = self.write('config-expiry.json', json.dumps(config))
        code, text = self.run_tool(*self.freeze_arguments())
        self.assertEqual(code, 2)
        self.assertIn('到期日缺少或互相矛盾', text)
        # A verified bundled expiry must agree with --expiry as well.
        known = {'expiry_date': '2027-12-15'}
        with patch('tools.e1_host.lookup_expiry', return_value=known):
            self.config_file = self.write('config-plain.json', canonical_json(demo_config()))
            code, text = self.run_tool(*self.freeze_arguments())
            self.assertEqual(code, 0, text)
            code, text = self.run_tool(*[value if value != EXPIRY else '2027-12-14' for value in self.freeze_arguments()])
            self.assertEqual(code, 2)

    def test_dates_file_and_range_are_validated(self):
        listed = self.write('days.txt', '# supplied by the owner\n' + '\n'.join(self.days) + '\n')
        arguments = self.freeze_arguments(window=('--dates-file', listed), holidays=())
        code, text = self.run_tool(*arguments)
        self.assertEqual(code, 0, text)
        duplicated = self.write('duplicated.txt', '\n'.join([*self.days, self.days[0]]))
        code, text = self.run_tool(*self.freeze_arguments(window=('--dates-file', duplicated), holidays=()))
        self.assertEqual(code, 2)
        self.assertIn('重複', text)
        broken = self.write('broken.txt', '2027-13-45\n')
        code, text = self.run_tool(*self.freeze_arguments(window=('--dates-file', broken), holidays=()))
        self.assertEqual(code, 2)
        code, text = self.run_tool(*self.freeze_arguments(window=('--first', '2027-06-30', '--last', '2027-01-04')))
        self.assertEqual(code, 2)
        code, text = self.run_tool(*self.freeze_arguments(window=()))
        self.assertEqual(code, 2)
        self.assertIn('--dates-file', text)
        code, text = self.run_tool(*self.freeze_arguments(window=RANGE, holidays=('not-a-date',)))
        self.assertEqual(code, 2)

    def test_bad_inputs_are_usage_errors_not_crashes(self):
        for name, mutate in {
            'missing spec': lambda a: [x if x != self.spec_file else str(self.files / 'missing.json') for x in a],
            'campaign ref': lambda a: [x if x != 'synthetic-campaign' else 'x' * 201 for x in a],
            'contract': lambda a: [x if x != CONTRACT else 'TAIFEX:TMF:2027' for x in a],
        }.items():
            with self.subTest(name):
                code, text = self.run_tool(*mutate(self.freeze_arguments()))
                self.assertEqual(code, 2, text)
        self.config_file = self.write('config-array.json', '[]')
        code, text = self.run_tool(*self.freeze_arguments())
        self.assertEqual(code, 2)
        self.config_file = self.write('config-dup.json', '{"a": 1, "a": 2}')
        code, text = self.run_tool(*self.freeze_arguments())
        self.assertEqual(code, 2)
        self.spec_file = self.write('spec-bad.json', '{"family": "nope"}')
        self.config_file = self.write('config-ok.json', canonical_json(demo_config()))
        code, text = self.run_tool(*self.freeze_arguments())
        self.assertEqual(code, 2)
        self.assertIn('協定拒絕', text)
        self.assertFalse(self.registry.exists())

    def test_synthetic_mode_is_labelled_and_never_becomes_evidence(self):
        code, text = self.run_tool(*self.freeze_arguments('--synthetic'))
        self.assertIn('合成驗證（不構成證據）', text)
        reference = self.frozen('1m', '--synthetic')
        code, text = self.run_tool('status')
        self.assertIn('合成驗證', text)
        self.assertIn(reference, text)
        code, text = self.run_tool('summary')
        self.assertIn('沒有已完成的正式評估', text)


@one_case
class AuthorityTests(ToolTestCase):
    def test_a_missing_workspace_is_refused_without_creating_it(self):
        empty = self.root / 'Nowhere'
        out = StringIO()
        code = e1_host.main(['--bootstrap', str(empty), 'status'], out=out)
        self.assertEqual(code, 2)
        self.assertIn('找不到研究工作區', out.getvalue())
        self.assertFalse(empty.exists())

    def test_legacy_irreversible_records_block_the_tool_like_the_research_app(self):
        legacy = self.bootstrap / 'state-v1' / 'provider_budgets'
        legacy.mkdir()
        (legacy / 'budget.json').write_text('{"spent": 1}', encoding='utf-8')
        code, text = self.run_tool('status')
        self.assertEqual(code, 2)
        self.assertIn('不可回復紀錄', text)

    def test_the_default_location_is_the_research_apps_own(self):
        seen = []

        def discover():
            seen.append(True)
            return e1_host.AppPaths(self.bootstrap)

        with patch('tools.e1_host.AppPaths.discover', side_effect=discover):
            code, text = self.run_tool('status', bootstrap=False)
        self.assertEqual(seen, [True])
        self.assertIn(code, (0, 1))

    def test_status_without_a_registry_says_so(self):
        code, text = self.run_tool('status')
        self.assertEqual(code, 1)
        self.assertIn('尚未凍結', text)


@one_case
class CaptureEvaluateTests(ToolTestCase):
    def test_capture_needs_the_network_flag_and_asks_for_nothing_without_it(self):
        reference = self.frozen('1m')
        self.now = AFTER
        code, text = self.run_tool('capture', '--reference', reference)
        self.assertEqual(code, 2)
        self.assertIn('--network', text)
        self.assertEqual(self.official.requests, [])

    def test_capture_takes_a_bounded_batch_and_status_shows_the_rest(self):
        reference = self.frozen('1m')
        code, text = self.capture(reference)
        self.assertEqual(code, 0, text)
        self.assertIn('已擷取 8 天', text)
        self.assertIn(f'待擷取 {len(self.days) - 8} 天', text)
        self.assertEqual(len(self.official.requests), 8)

    def test_an_unreachable_source_leaves_the_plan_alone_and_says_to_retry(self):
        reference = self.frozen('1m')
        self.now = AFTER
        with patch.object(source, 'fetch_page', side_effect=OSError('down')):
            code, text = self.run_tool('capture', '--reference', reference, '--network')
        self.assertEqual(code, 1)
        self.assertIn('稍後重試', text)
        code, text = self.run_tool('status')
        self.assertIn('已凍結，等待擷取', text)
        code, text = self.capture(reference)
        self.assertEqual(code, 0)

    def test_status_warns_before_an_archive_ages_out_of_the_official_page(self):
        reference = self.frozen('1m')
        first = self.days[0]
        for age, expected, absent in (
            (10, '已到期可擷取', '請盡快'),
            (30, '請盡快執行 capture', '可能已從期交所頁面消失'),
            (50, '可能已從期交所頁面消失', None),
        ):
            with self.subTest(age=age):
                self.now = self.official_day(first) + timedelta(days=age)
                code, text = self.run_tool('status', '--reference', reference)
                self.assertEqual(code, 0)
                self.assertIn(expected, text)
                if absent:
                    self.assertNotIn(absent, text)

    def official_day(self, day):
        year, month, number = (int(part) for part in day.split('-'))
        return BEFORE.replace(year=year, month=month, day=number, hour=6)

    def test_nothing_the_tool_prints_contains_prices_bars_or_a_verdict(self):
        reference = self.use_template()
        with patch.object(qualification, '_run_bounded', side_effect=minute.complete_outcome):
            code, text = self.run_tool('evaluate', '--reference', reference, '--commit')
        self.assertEqual(code, 0, text)
        outputs = [self.run_tool('status')[1], text]
        for output in outputs:
            self.assertNotIn('statistical_edge', output)
            self.assertNotRegex(output, r'\b2\d{4}\b')
        self.assertIn('已完成評估', outputs[0])

    def test_evaluate_is_a_one_shot_that_needs_commit(self):
        reference = self.use_template()
        code, text = self.run_tool('evaluate', '--reference', reference)
        self.assertEqual(code, 2)
        self.assertIn('只有一次機會', text)
        code, text = self.run_tool('status')
        self.assertIn('擷取中，可繼續擷取', text)
        with patch.object(qualification, '_run_bounded', side_effect=minute.complete_outcome):
            self.assertEqual(self.run_tool('evaluate', '--reference', reference, '--commit')[0], 0)
            code, text = self.run_tool('evaluate', '--reference', reference, '--commit')
        self.assertEqual(code, 1)
        self.assertIn('不能評估', text)

    def test_summary_lists_the_reader_projection_of_completed_plans(self):
        reference = self.use_template()
        self.assertIn('沒有已完成的正式評估', self.run_tool('summary')[1])
        with patch.object(qualification, '_run_bounded', side_effect=minute.complete_outcome):
            self.run_tool('evaluate', '--reference', reference, '--commit')
        code, text = self.run_tool('summary')
        self.assertEqual(code, 0)
        self.assertIn(reference, text)
        self.assertIn('週期 1m', text)
        self.assertIn('結論 statistical_edge', text)
        self.assertIn(f'樣本 {len(self.days)} 天', text)

    def test_cancel_needs_commit_and_keeps_the_window_consumed(self):
        reference = self.frozen('1m')
        code, text = self.run_tool('cancel', '--reference', reference)
        self.assertEqual(code, 2)
        self.assertEqual(self.run_tool('cancel', '--reference', reference, '--commit')[0], 0)
        code, text = self.run_tool('status')
        self.assertIn('已取消', text)
        code, text = self.run_tool(*self.freeze_arguments('--commit'))
        self.assertEqual(code, 2)
        code, text = self.run_tool('cancel', '--reference', 'f' * 64, '--commit')
        self.assertEqual(code, 1)


@one_case
class OverviewTests(ToolTestCase):
    def test_a_damaged_plan_is_listed_without_hiding_the_others(self):
        good = self.frozen('1m')
        host = self.host()
        with closing(sqlite3.connect(self.registry)) as db, db:
            plan = db.execute('SELECT plan FROM e1_plans WHERE reference=?', (good,)).fetchone()[0]
            db.execute('INSERT INTO e1_plans VALUES (?,?,?,?,?,?,?)', ('a' * 64, str(host.workspace), plan, 'reserved', None, None, None))
        rows = {row['reference']: row for row in host.overview()}
        self.assertEqual(rows['a' * 64], {'reference': 'a' * 64, 'status': 'unreadable'})
        self.assertEqual(rows[good]['status'], 'reserved')
        self.assertEqual(rows[good]['sessions'], len(self.days))
        self.assertEqual(rows[good]['pending_dates'], self.days)
        self.assertEqual(
            set(rows[good]),
            {
                'reference',
                'status',
                'interval',
                'contract_id',
                'evidence_mode',
                'sessions',
                'first_date',
                'last_date',
                'captured',
                'pending_dates',
                'source_current',
                'frozen_digest',
            },
        )
        code, text = self.run_tool('status')
        self.assertIn('資料無法驗證', text)
        self.assertIn(good, text)
        self.assertTrue(rows[good]['source_current'])
        self.assertNotIn('舊版程式', text)

    def test_a_plan_frozen_under_other_source_is_reported_as_stranded(self):
        reference = self.frozen('1m')
        with patch.object(protocol, 'RUNTIME_SOURCE_DIGEST', '0' * 64):
            (row,) = self.host().overview()
            code, text = self.run_tool('status')
        self.assertFalse(row['source_current'])
        self.assertIn('用舊版程式凍結', text)
        self.assertIn(reference, text)
        with patch.object(protocol, 'RUNTIME_SOURCE_DIGEST', '0' * 64):
            self.now = AFTER
            code, text = self.run_tool('capture', '--reference', reference, '--network')
        self.assertEqual(code, 1)

    def test_overview_is_bounded_and_fails_closed(self):
        self.frozen('1m')
        host = self.host()
        with patch.object(store, 'MAX_OVERVIEW_PLANS', 0):
            with self.assertRaises(qualification.DomainError):
                host.overview()
        self.registry.unlink()
        with self.assertRaises(qualification.DomainError):
            host.overview()


def weekdays(first, last):
    a, b = date.fromisoformat(first), date.fromisoformat(last)
    return [(a + timedelta(days=n)).isoformat() for n in range((b - a).days + 1) if (a + timedelta(days=n)).weekday() < 5]


@one_case
class ReaderCollisionTests(ToolTestCase):
    """status is a reader; a capture or an evaluation that commits at the same moment must not lose its plan."""

    def hold_a_read(self, seconds):
        release, started = threading.Event(), threading.Event()

        def reader():
            with store.connection(self.registry) as db:
                db.execute('SELECT reference FROM e1_plans').fetchall()
                started.set()
                release.wait(15)

        thread = threading.Thread(target=reader)
        thread.start()
        started.wait(10)
        timer = threading.Timer(seconds, release.set)
        timer.start()
        self.addCleanup(timer.cancel)
        self.addCleanup(release.set)
        self.addCleanup(thread.join, 20)
        return release

    def stored_status(self):
        with closing(sqlite3.connect(self.registry)) as db:
            return db.execute('SELECT status FROM e1_plans').fetchone()[0]

    def test_a_short_read_during_the_capture_claim_only_delays_it(self):
        reference = self.frozen('1m')
        self.now = AFTER
        self.hold_a_read(0.4)
        code, text = self.run_tool('capture', '--reference', reference, '--network')
        self.assertEqual(code, 0, text)
        self.assertEqual(self.stored_status(), 'captured')

    def test_a_read_that_outlasts_the_wait_leaves_the_plan_untouched_and_retryable(self):
        reference = self.frozen('1m')
        self.now = AFTER
        self.hold_a_read(4)
        code, text = self.run_tool('capture', '--reference', reference, '--network')
        self.assertEqual(code, 1)
        self.assertEqual(self.stored_status(), 'reserved')
        self.assertIn('稍後重試', text)
        time.sleep(2.5)
        self.assertEqual(self.capture(reference)[0], 0)

    def test_a_lock_that_stops_the_capture_write_hands_the_claim_back(self):
        reference = self.frozen('1m')
        self.now = AFTER
        real = source.minute_rows

        def rows_then_a_reader(plan, have, started):
            selected = real(plan, have, started)
            self.hold_a_read(2.4)
            return selected

        with patch.object(source, 'minute_rows', side_effect=rows_then_a_reader):
            code, text = self.run_tool('capture', '--reference', reference, '--network')
        self.assertEqual(code, 1)
        self.assertEqual(self.stored_status(), 'reserved')
        with closing(sqlite3.connect(self.registry)) as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM e1_captures').fetchone()[0], 0)

    def test_a_short_read_during_the_evaluate_claim_only_delays_it(self):
        reference = self.use_template()
        self.hold_a_read(0.4)
        with patch.object(qualification, '_run_bounded', side_effect=minute.complete_outcome):
            code, text = self.run_tool('evaluate', '--reference', reference, '--commit')
        self.assertEqual(code, 0, text)
        self.assertEqual(self.stored_status(), 'completed')


@one_case
class OperatorGuidanceTests(ToolTestCase):
    def test_evaluate_with_days_missing_is_refused_without_consuming_the_plan(self):
        reference = self.frozen('1m')
        self.assertEqual(self.capture(reference)[0], 0)
        code, text = self.run_tool('evaluate', '--reference', reference, '--commit')
        self.assertEqual(code, 1)
        self.assertIn('沒有被消耗', text)
        self.assertIn(f'還有 {len(self.days) - 8} 天沒有擷取', text)
        with closing(sqlite3.connect(self.registry)) as db:
            self.assertEqual(db.execute('SELECT status FROM e1_plans').fetchone()[0], 'captured')

    def test_evaluate_before_the_last_day_is_over_is_refused_without_consuming_the_plan(self):
        reference = self.use_template()
        self.now = BEFORE.replace(year=2027, month=6, day=30, hour=4)
        code, text = self.run_tool('evaluate', '--reference', reference, '--commit')
        self.assertEqual(code, 1)
        self.assertIn('還沒過完', text)
        self.assertNotIn('已被消耗', text)
        with closing(sqlite3.connect(self.registry)) as db:
            self.assertEqual(db.execute('SELECT status FROM e1_plans').fetchone()[0], 'captured')

    def test_evaluate_that_fails_after_the_claim_says_the_plan_is_consumed(self):
        reference = self.use_template()
        with patch.object(qualification, '_run_bounded', side_effect=RuntimeError('worker died')):
            code, text = self.run_tool('evaluate', '--reference', reference, '--commit')
        self.assertEqual(code, 1)
        self.assertIn('已被消耗', text)
        self.assertIn('請勿中斷', text)

    def test_evaluate_of_a_stranded_or_unknown_plan_is_refused(self):
        reference = self.use_template()
        with patch.object(protocol, 'RUNTIME_SOURCE_DIGEST', '0' * 64):
            code, text = self.run_tool('evaluate', '--reference', reference, '--commit')
        self.assertEqual(code, 1)
        self.assertIn('舊版程式', text)
        code, text = self.run_tool('evaluate', '--reference', 'f' * 64, '--commit')
        self.assertEqual(code, 1)
        self.assertIn('找不到', text)

    def test_cancel_of_a_plan_that_cannot_be_cancelled_changes_nothing_and_says_so(self):
        reference = self.frozen('1m')
        for state in ('completed', 'failed', 'committing', 'cancelled'):
            with closing(sqlite3.connect(self.registry)) as db, db:
                db.execute('UPDATE e1_plans SET status=?', (state,))
            code, text = self.run_tool('cancel', '--reference', reference, '--commit')
            self.assertEqual(code, 1, (state, text))
            self.assertNotIn('已取消。', text)
            with closing(sqlite3.connect(self.registry)) as db:
                self.assertEqual(db.execute('SELECT status FROM e1_plans').fetchone()[0], state)

    def test_a_stranded_plan_can_still_be_cancelled(self):
        reference = self.frozen('1m')
        with patch.object(protocol, 'RUNTIME_SOURCE_DIGEST', '0' * 64):
            self.assertEqual(self.run_tool('cancel', '--reference', reference, '--commit')[0], 0)
        self.assertIn('已取消', self.run_tool('status')[1])

    def test_a_plan_stuck_in_capturing_can_still_be_cancelled(self):
        reference = self.frozen('1m')
        with closing(sqlite3.connect(self.registry)) as db, db:
            db.execute("UPDATE e1_plans SET status='capturing'")
        self.assertEqual(self.run_tool('cancel', '--reference', reference, '--commit')[0], 0)

    def test_the_stranded_digests_are_shown_and_a_completed_plan_is_not_silently_hidden(self):
        reference = self.use_template()
        with patch.object(qualification, '_run_bounded', side_effect=minute.complete_outcome):
            self.assertEqual(self.run_tool('evaluate', '--reference', reference, '--commit')[0], 0)
        self.assertIn('結論 statistical_edge', self.run_tool('summary')[1])
        new = 'f' * 64
        with patch.object(protocol, 'RUNTIME_SOURCE_DIGEST', new), patch.object(protocol, 'source_digest', lambda: new):
            status_text = self.run_tool('status')[1]
            summary_text = self.run_tool('summary')[1]
        self.assertIn('完成後程式版本又變了', status_text)
        self.assertIn('ffffffffffff', status_text)
        self.assertIn('沒有已完成的正式評估', summary_text)
        self.assertIn('讀不到結果', summary_text)

    def test_every_line_the_tool_prints_survives_a_cp950_pipe(self):
        reference = self.frozen('1m')
        self.now = self.days_after(self.days[0], 30)
        with closing(sqlite3.connect(self.registry)) as db, db:
            db.execute('INSERT INTO e1_plans SELECT ?,workspace,plan,?,NULL,NULL,reserved_at FROM e1_plans', ('a' * 64, 'reserved'))
        for command in (
            ['status'],
            ['status', '--reference', reference],
            ['summary'],
            ['cancel', '--reference', reference],
            ['evaluate', '--reference', reference],
            ['capture', '--reference', reference],
            ['freeze'],
            self.freeze_arguments(),
            ['cancel', '--reference', 'f' * 64, '--commit'],
        ):
            out = io.TextIOWrapper(io.BytesIO(), encoding='cp950', errors='strict')
            try:
                with redirect_stderr(StringIO()):
                    e1_host.main(['--bootstrap', str(self.bootstrap), *command], out=out)
            except SystemExit:
                pass
            out.flush()
        with patch.object(protocol, 'RUNTIME_SOURCE_DIGEST', '0' * 64):
            out = io.TextIOWrapper(io.BytesIO(), encoding='cp950', errors='strict')
            e1_host.main(['--bootstrap', str(self.bootstrap), 'status'], out=out)
            out.flush()
        out = io.TextIOWrapper(io.BytesIO(), encoding='cp950', errors='strict')
        e1_host.main(['--bootstrap', str(self.bootstrap), *self.freeze_arguments('--commit')], out=out)
        out.flush()

    def days_after(self, day, age):
        year, month, number = (int(part) for part in day.split('-'))
        return BEFORE.replace(year=year, month=month, day=number, hour=6) + timedelta(days=age)

    def test_the_capture_hint_names_the_weekly_rhythm_and_the_number_of_runs(self):
        reference = self.frozen('1m')
        self.now = self.days_after(self.days[20], 3)
        code, text = self.run_tool('status', '--reference', reference)
        pending = sum(1 for day in self.days if day < self.now.astimezone(e1_host.TAIPEI).date().isoformat())
        self.assertIn(f'已到期可擷取 {pending} 天', text)
        self.assertIn(f'約需執行 capture {-(-pending // 8)} 次', text)

    def test_the_freeze_output_asks_for_a_weekly_capture(self):
        code, text = self.run_tool(*self.freeze_arguments('--commit'))
        self.assertEqual(code, 0, text)
        self.assertIn('至少每週執行一次 capture', text)
        self.assertNotIn('每隔數週', text)

    def test_the_lost_archive_warning_does_not_push_towards_an_irreversible_cancel(self):
        reference = self.frozen('1m')
        self.now = self.days_after(self.days[0], 50)
        text = self.run_tool('status', '--reference', reference)[1]
        self.assertIn('先執行 capture 確認', text)
        self.assertNotIn('請考慮取消', text)


@one_case
class CalendarGuardTests(ToolTestCase):
    def test_a_weekend_date_in_a_dates_file_is_refused(self):
        listed = self.write('weekend.txt', '\n'.join(sorted({*self.days, '2027-01-09'})))
        code, text = self.run_tool(*self.freeze_arguments(window=('--dates-file', listed), holidays=()))
        self.assertEqual(code, 2, text)
        self.assertIn('週六或週日', text)
        self.assertIn('2027-01-09', text)
        self.assertFalse(self.registry.exists())

    def test_the_preview_lists_the_weekdays_left_out_so_holidays_can_be_checked(self):
        code, text = self.run_tool(*self.freeze_arguments())
        self.assertEqual(code, 0, text)
        self.assertIn('範圍內沒有列入的平日 3 天', text)
        for holiday in HOLIDAYS:
            self.assertIn(holiday, text)
        code, text = self.run_tool(*self.freeze_arguments(holidays=()))
        self.assertIn('範圍內沒有列入的平日 0 天（視為休市）：無', text)

    def test_a_long_list_of_left_out_weekdays_is_shortened(self):
        listed = self.write('sparse.txt', '\n'.join(self.days[::3]))
        code, text = self.run_tool(*self.freeze_arguments(window=('--dates-file', listed), holidays=()))
        self.assertEqual(code, 2)
        self.assertIn('交易日只有', text)
        sparse = e1_host.unlisted_weekdays(self.days[::3])
        self.assertGreater(len(sparse), 40)
        self.assertIn('……（共', e1_host._listing(sparse))

    def test_a_dry_run_notices_that_the_window_is_already_taken(self):
        self.frozen('1m')
        code, text = self.run_tool(*self.freeze_arguments(interval='5m'))
        self.assertEqual(code, 2)
        self.assertIn('重疊', text)

    def test_a_dry_run_on_an_unreadable_registry_says_it_cannot_check(self):
        self.registry.parent.mkdir(parents=True)
        self.registry.write_bytes(b'this is not a database')
        code, text = self.run_tool(*self.freeze_arguments())
        self.assertEqual(code, 2)
        self.assertIn('無法讀取既有登記庫', text)

    def test_a_non_utf8_dates_file_is_a_usage_error_not_a_traceback(self):
        path = self.write('cp950-days.txt', '')
        (self.files / 'cp950-days.txt').write_bytes('2027-01-04\n日期\n'.encode('cp950'))
        code, text = self.run_tool(*self.freeze_arguments(window=('--dates-file', path), holidays=()))
        self.assertEqual(code, 2, text)
        self.assertIn('UTF-8', text)

    def test_a_malformed_instrument_expiries_is_a_usage_error_not_a_traceback(self):
        for value in ([], 'x', None, 5, {CONTRACT: ['2027-12-15']}):
            config = json.loads(canonical_json(demo_config()))
            config['instrument_expiries'] = value
            self.config_file = self.write('config-shape.json', json.dumps(config))
            code, text = self.run_tool(*self.freeze_arguments())
            self.assertEqual(code, 2, (value, text))

    def test_the_decimal_hint_is_shown_where_a_config_is_refused(self):
        config = json.loads(canonical_json(demo_config()))
        config['costs']['tax_rate'] = 0.00002
        self.config_file = self.write('config-float.json', json.dumps(config))
        code, text = self.run_tool(*self.freeze_arguments())
        self.assertEqual(code, 2)
        self.assertIn('"0.00002"', text)
        with redirect_stderr(StringIO()) as hint:
            self.run_tool('config-template')
        self.assertIn('小數請寫成字串', hint.getvalue())


@one_case
class KillSurvivingMutations(ToolTestCase):
    def test_status_never_reads_the_capture_payload_column(self):
        reference = self.frozen('1m')
        self.capture(reference)
        reads = []
        original = store.connection

        @contextmanager
        def spy(registry, **kw):
            with original(registry, **kw) as db:

                def authorizer(action, a1, a2, dbname, source):
                    if action == sqlite3.SQLITE_READ:
                        reads.append((a1, a2))
                    return sqlite3.SQLITE_OK

                db.set_authorizer(authorizer)
                yield db

        with patch.object(store, 'connection', spy):
            self.assertEqual(self.run_tool('status')[0], 0)
            self.assertEqual(self.run_tool('summary')[0], 0)
        self.assertIn(('e1_plans', 'plan'), reads)
        self.assertNotIn(('e1_captures', 'payload'), reads)

    def test_a_daily_window_may_end_on_the_expiry_day_with_its_early_close(self):
        listed = self.write('days.txt', '\n'.join(weekdays('2027-06-01', EXPIRY)))
        code, text = self.run_tool(*self.freeze_arguments(interval='1d', window=('--dates-file', listed), holidays=()))
        self.assertEqual(code, 0, text)

    def test_overview_lists_only_this_workspaces_plans(self):
        good = self.frozen('1m')
        host = self.host()
        with closing(sqlite3.connect(self.registry)) as db, db:
            plan = db.execute('SELECT plan FROM e1_plans WHERE reference=?', (good,)).fetchone()[0]
            db.execute('INSERT INTO e1_plans VALUES (?,?,?,?,?,?,?)', ('b' * 64, 'C:/some/other/workspace', plan, 'reserved', None, None, None))
        self.assertEqual([row['reference'] for row in host.overview()], [good])

    def test_first_day_equal_to_today_in_taipei_is_explained_and_tomorrow_is_fine(self):
        self.now = datetime(2027, 1, 3, 16, 30, tzinfo=timezone.utc)
        code, text = self.run_tool(*self.freeze_arguments())
        self.assertEqual(code, 2, text)
        self.assertIn('晚於今天', text)
        self.now = datetime(2027, 1, 3, 15, 30, tzinfo=timezone.utc)
        code, text = self.run_tool(*self.freeze_arguments())
        self.assertEqual(code, 0, text)

    def test_a_daily_window_with_days_after_the_expiry_is_explained(self):
        listed = self.write('after-expiry.txt', '\n'.join(weekdays('2027-06-01', '2027-12-16')))
        code, text = self.run_tool(*self.freeze_arguments(interval='1d', window=('--dates-file', listed), holidays=()))
        self.assertEqual(code, 2, text)
        self.assertIn('晚於到期日', text)

    def test_the_range_skips_weekends_and_listed_holidays_by_an_independent_count(self):
        code, text = self.run_tool(*self.freeze_arguments(window=('--first', '2027-01-04', '--last', '2027-01-10'), holidays=('2027-01-06',)))
        self.assertEqual(code, 2, text)
        self.assertIn('交易日只有 4 天', text)

    def test_capture_warning_thresholds_have_exact_boundaries(self):
        reference = self.frozen('1m')
        for age, soon, lost in ((27, False, False), (28, True, False), (42, True, False), (43, False, True)):
            with self.subTest(age=age):
                self.now = self.days_after(self.days[0], age)
                code, text = self.run_tool('status', '--reference', reference)
                self.assertEqual(code, 0)
                self.assertEqual('請盡快執行 capture' in text, soon, text)
                self.assertEqual('可能已從期交所頁面消失' in text, lost, text)

    def days_after(self, day, age):
        year, month, number = (int(part) for part in day.split('-'))
        return BEFORE.replace(year=year, month=month, day=number, hour=6) + timedelta(days=age)

    def test_terminal_plans_never_get_capture_warnings(self):
        reference = self.frozen('1m')
        self.now = self.days_after(self.days[0], 50)
        for state in ('cancelled', 'failed', 'completed'):
            with closing(sqlite3.connect(self.registry)) as db, db:
                db.execute('UPDATE e1_plans SET status=?', (state,))
            code, text = self.run_tool('status', '--reference', reference)
            self.assertEqual(code, 0)
            self.assertNotIn('請盡快', text, state)
            self.assertNotIn('消失', text, state)

    def test_status_reference_selects_only_that_plan(self):
        good = self.frozen('1m')
        host = self.host()
        with closing(sqlite3.connect(self.registry)) as db, db:
            plan = db.execute('SELECT plan FROM e1_plans WHERE reference=?', (good,)).fetchone()[0]
            db.execute('INSERT INTO e1_plans VALUES (?,?,?,?,?,?,?)', ('a' * 64, str(host.workspace), plan, 'reserved', None, None, None))
        text = self.run_tool('status', '--reference', good)[1]
        self.assertIn(good, text)
        self.assertNotIn('a' * 64, text)
        text = self.run_tool('status', '--reference', 'a' * 64)[1]
        self.assertIn('資料無法驗證', text)
        self.assertNotIn(good, text)


@one_case
class LockWaitTests(ToolTestCase):
    def hold_a_read(self, seconds):
        """A status-style reader: a read transaction (SHARED lock) that stays open for `seconds`."""
        release, started = threading.Event(), threading.Event()

        def reader():
            with store.connection(self.registry) as db:
                db.execute('SELECT reference FROM e1_plans').fetchall()
                started.set()
                release.wait(15)

        thread = threading.Thread(target=reader)
        thread.start()
        started.wait(10)
        timer = threading.Timer(seconds, release.set)
        timer.start()
        self.addCleanup(timer.cancel)
        self.addCleanup(release.set)
        self.addCleanup(thread.join, 20)

    def hold_a_write(self, seconds):
        """Another writer: BEGIN IMMEDIATE held (RESERVED lock) for `seconds`."""
        release, started = threading.Event(), threading.Event()

        def writer():
            with store.connection(self.registry, write=True) as db:
                db.execute('SELECT reference FROM e1_plans').fetchall()
                started.set()
                release.wait(15)

        thread = threading.Thread(target=writer)
        thread.start()
        started.wait(10)
        timer = threading.Timer(seconds, release.set)
        timer.start()
        self.addCleanup(timer.cancel)
        self.addCleanup(release.set)
        self.addCleanup(thread.join, 20)

    def pend_a_writer(self, seconds):
        """A writer waiting at COMMIT for a reader: while it waits, SQLite refuses NEW readers (PENDING lock)."""
        self.hold_a_read(seconds)
        started = threading.Event()

        def writer():
            started.set()
            with store.connection(self.registry, write=True, busy_ms=2000, commit_busy_ms=2000) as db:
                db.execute('UPDATE e1_plans SET status=status')

        thread = threading.Thread(target=writer)
        thread.start()
        started.wait(10)
        time.sleep(0.2)  # the writer is now parked in its commit, holding the PENDING lock
        self.addCleanup(thread.join, 20)

    def stored_status(self):
        with closing(sqlite3.connect(self.registry)) as db:
            return db.execute('SELECT status FROM e1_plans').fetchone()[0]

    def inject_before_next_read_after_a_write(self, action):
        """Run `action` right before the first read connection that follows a write connection (evaluate: the capture read after the claim)."""
        original = store.connection
        seen = {'wrote': False, 'done': False}

        @contextmanager
        def spy(registry, **kw):
            if kw.get('write'):
                seen['wrote'] = True
            elif seen['wrote'] and not seen['done']:
                seen['done'] = True
                action()
            with original(registry, **kw) as db:
                yield db

        return patch.object(store, 'connection', spy)

    # ---- the writes of evaluate (N01d, N01e) and capture/cancel/release (N02c, N08, N09)

    def test_a_reader_during_the_evaluate_binding_write_only_delays_it(self):
        """N01d: the dataset binding write waits for a reader instead of failing the plan."""
        reference = self.use_template()
        real = source.captured_dataset

        def dataset_then_a_reader(plan, captures):
            result = real(plan, captures)
            self.hold_a_read(0.4)
            return result

        with (
            patch.object(source, 'captured_dataset', side_effect=dataset_then_a_reader),
            patch.object(qualification, '_run_bounded', side_effect=minute.complete_outcome),
        ):
            code, text = self.run_tool('evaluate', '--reference', reference, '--commit')
        self.assertEqual(code, 0, text)
        self.assertEqual(self.stored_status(), 'completed')

    def test_a_reader_during_the_evaluate_receipt_write_only_delays_it(self):
        """N01e: the receipt write waits for a reader instead of failing a finished evaluation."""
        reference = self.use_template()

        def scored_then_a_reader(function, args, **kwargs):
            outcome = minute.complete_outcome(function, args, **kwargs)
            self.hold_a_read(0.4)
            return outcome

        with patch.object(qualification, '_run_bounded', side_effect=scored_then_a_reader):
            code, text = self.run_tool('evaluate', '--reference', reference, '--commit')
        self.assertEqual(code, 0, text)
        self.assertEqual(self.stored_status(), 'completed')

    def test_another_writer_during_the_capture_claim_only_delays_it(self):
        """N02c: BEGIN waits for a competing writer (the begin wait, not only the commit wait)."""
        reference = self.frozen('1m')
        self.now = AFTER
        self.hold_a_write(0.4)
        code, text = self.run_tool('capture', '--reference', reference, '--network')
        self.assertEqual(code, 0, text)
        self.assertEqual(self.stored_status(), 'captured')

    def test_cancel_waits_for_a_reader(self):
        """N09: terminate() waits for a reader, so a status read cannot make cancel fail."""
        reference = self.frozen('1m')
        self.hold_a_read(0.4)
        code, text = self.run_tool('cancel', '--reference', reference, '--commit')
        self.assertEqual(code, 0, text)
        self.assertEqual(self.stored_status(), 'cancelled')

    def test_handing_the_claim_back_waits_for_a_reader(self):
        """N08: an unreachable source plus a reader must hand the claim back, not fail the plan."""
        reference = self.frozen('1m')
        self.now = AFTER

        def unreachable_with_a_reader():
            self.hold_a_read(0.4)
            raise OSError('down')

        with patch.object(source, 'fetch_page', side_effect=unreachable_with_a_reader):
            code, text = self.run_tool('capture', '--reference', reference, '--network')
        self.assertEqual(code, 1)
        self.assertEqual(self.stored_status(), 'reserved')

    # ---- claims: only a committed claim counts (N04; N03 is covered by the controller's capture test)

    def test_a_lock_that_stops_the_evaluate_claim_leaves_the_plan_untouched(self):
        """N04: claimed is set after the claim commit; otherwise _fail ends the plan once the reader lets go."""
        reference = self.use_template()
        self.hold_a_read(2.4)  # outlasts the 2 s claim wait, ends before _fail's own 2 s wait does
        with patch.object(qualification, '_run_bounded', side_effect=minute.complete_outcome):
            code, text = self.run_tool('evaluate', '--reference', reference, '--commit')
        self.assertEqual(code, 1, text)
        self.assertEqual(self.stored_status(), 'captured')
        self.assertIn('沒有被消耗', text)

    # ---- reads that wait (N06, N07, N10): a writer parked at COMMIT makes SQLite refuse new readers

    def test_status_waits_while_a_writer_is_parked_at_commit(self):
        """N10: overview() waits instead of reporting the registry unreadable."""
        self.frozen('1m')
        self.pend_a_writer(0.6)
        code, text = self.run_tool('status')
        self.assertEqual(code, 0, text)
        self.assertNotIn('無法讀取登記庫', text)

    def test_the_capture_load_waits_while_a_writer_is_parked_at_commit(self):
        """N06: _load's read waits, so the capture is not refused on a transient lock."""
        reference = self.frozen('1m')
        self.now = AFTER
        self.pend_a_writer(0.6)
        code, text = self.run_tool('capture', '--reference', reference, '--network')
        self.assertEqual(code, 0, text)
        self.assertEqual(self.stored_status(), 'captured')

    def test_the_evaluate_dataset_read_after_the_claim_waits(self):
        """N07: the read that follows the claim must wait; failing it would consume the plan."""
        reference = self.use_template()
        with (
            self.inject_before_next_read_after_a_write(lambda: self.pend_a_writer(0.6)),
            patch.object(qualification, '_run_bounded', side_effect=minute.complete_outcome),
        ):
            code, text = self.run_tool('evaluate', '--reference', reference, '--commit')
        self.assertEqual(code, 0, text)
        self.assertEqual(self.stored_status(), 'completed')

    # ---- smaller guards the 57 tests let through (N11, N14, T18)

    def test_the_dry_run_waits_while_a_writer_is_parked_at_commit(self):
        """N11: window_taken() waits instead of refusing the dry run as 'registry unreadable'."""
        self.frozen('1m')
        self.pend_a_writer(0.6)
        window = ('--first', '2027-07-01', '--last', '2027-12-15')
        code, text = self.run_tool(*self.freeze_arguments(interval='1d', window=window, holidays=()))
        self.assertEqual(code, 0, text)

    def test_status_names_both_digests_of_a_stranded_plan(self):
        """N14: the frozen digest is shown in full 12 characters next to the current one."""
        self.frozen('1m')
        frozen, current = protocol.RUNTIME_SOURCE_DIGEST[:12], 'f' * 64
        with patch.object(protocol, 'RUNTIME_SOURCE_DIGEST', current):
            text = self.run_tool('status')[1]
        self.assertIn(frozen, text)
        self.assertIn(current[:12], text)

    def test_capture_of_a_stranded_plan_says_why_and_keeps_it(self):
        """T18: the refusal names the old-source cause."""
        reference = self.frozen('1m')
        self.now = AFTER
        with patch.object(protocol, 'RUNTIME_SOURCE_DIGEST', '0' * 64):
            code, text = self.run_tool('capture', '--reference', reference, '--network')
        self.assertEqual(code, 1)
        self.assertIn('舊版程式', text)
        self.assertEqual(self.stored_status(), 'reserved')


if __name__ == '__main__':
    unittest.main()
