"""The host-only E1 operator tool (tools/e1_host.py), driven through its own command line.

Synthetic archives in the real file layout stand in for TAIFEX; nothing touches the network or
the owner's real research workspace (an AppPaths root in a temporary directory is always given).
"""

from contextlib import closing, redirect_stderr
from datetime import timedelta
from io import StringIO
import json
from pathlib import Path
import shutil
import sqlite3
from tempfile import mkdtemp
import types
import unittest
from unittest.mock import patch

from quantlab.core import canonical_json
from quantlab.reporting import demo_config
from quantlab.trading.runtime import e1_protocol as protocol
from quantlab.trading.runtime import e1_qualification as qualification
from quantlab.trading.runtime import e1_source as source
from quantlab.trading.runtime import e1_store as store
from tests import test_e1_minute as minute
from tools import e1_host

BEFORE, AFTER, CONTRACT, SPEC = minute.BEFORE, minute.AFTER, minute.CONTRACT, minute.SPEC
HOLIDAYS = ('2027-02-08', '2027-02-09', '2027-02-10')
RANGE = ('--first', '2027-01-04', '--last', '2027-06-30')
EXPIRY = '2027-12-15'


def fake_calendar(days):
    return types.SimpleNamespace(sessions=[{'trade_date': day} for day in days])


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
        """A frozen plan with every session captured (the capture calls are the slow part)."""
        reference = self.frozen('1m')
        for _ in range(20):
            self.assertEqual(self.capture(reference)[0], 0)
        return reference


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
        self.assertEqual(code, 1)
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
        with patch.object(e1_host, 'lookup_expiry', return_value=known):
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

        with patch.object(e1_host.AppPaths, 'discover', side_effect=discover):
            code, text = self.run_tool('status', bootstrap=False)
        self.assertEqual(seen, [True])
        self.assertIn(code, (0, 1))

    def test_status_without_a_registry_says_so(self):
        code, text = self.run_tool('status')
        self.assertEqual(code, 1)
        self.assertIn('尚未凍結', text)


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
            (30, '請盡快執行 capture', '很可能已從期交所頁面消失'),
            (50, '很可能已從期交所頁面消失', None),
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
        self.assertIn('已被消耗', text)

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
        self.assertEqual(code, 1)
        code, text = self.run_tool('cancel', '--reference', 'f' * 64, '--commit')
        self.assertEqual(code, 1)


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


if __name__ == '__main__':
    unittest.main()
