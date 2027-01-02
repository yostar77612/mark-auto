"""Exact Linux job slices use actual whole-module CLI execution and drift guards."""

import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from tests import test_core_shards as core_fixture
from tools import run_test_group as group


OVERFLOW_FIXTURE = 'test_e1_minute'
SECOND_OVERFLOW_FIXTURE = 'test_ds18_engine'


class LinuxOverflowSliceTests(unittest.TestCase):
    """The rehearsal families have their own slice, both overflow slices are explicit lists, the rest keep their side."""

    EXPECTED = frozenset(
        {
            'test_analysis_recovery_ui',
            'test_desktop_market_smoke',
            'test_desktop_smoke_terminal',
            'test_desktop_unified_research',
            'test_e1_minute',
            'test_es_missing_days',
            'test_live_market_service',
            'test_m2_daily_runtime',
            'test_m2_manual_daily_baseline',
            'test_smoke_timeout_diagnostics',
            'test_trading_application',
            'test_trading_e1_host_tool',
            'test_ui_snapshot',
            # linux-core-whole-modules-v9
            'test_linux_core_slices',
            'test_stock_research_after_ex_date',
        }
    )
    EXPECTED_SECOND = frozenset(
        {
            'test_acceptance_process',
            'test_ds18_engine',
            'test_duplicate_launch_hotfix',
            'test_e1_qualification',
            'test_idea_research',
            'test_import_graph',
            'test_layout_items',
            'test_m11b_ds18_mxf',
            'test_m2_automatic_engine',
            'test_m2_daily_native',
            'test_m2_daily_retention',
            'test_m3_integration',
            'test_market_terminal_ui',
            'test_market_watch_ui',
            'test_minute_research_host',
            'test_official_daily_large_pump',
            'test_page_services_r1',
            'test_research_analysis',
            'test_research_strategy_board',
            'test_wf_wizard',
            # linux-core-whole-modules-v9
            'test_account_queries',
            'test_affected_tests',
            'test_b4_appearance',
            'test_claude_r3_fresh',
            'test_cli',
            'test_fail_closed_producer_profile',
            'test_m14_stream_market_controls',
            'test_m14_stream_notice_activity',
            'test_m14_stream_protection',
            'test_m15_roll_r3_rulings',
            'test_restart_availability_contract',
            'test_review_l6_connection',
            'test_review_pr3_m1',
        }
    )

    def test_the_overflow_modules_are_pinned_and_real(self):
        self.assertEqual(
            group.LINUX_CORE_SLICES,
            (
                'desktop-trading',
                'paper-remaining',
                'overflow',
                'overflow-2',
                'rehearsal',
                'rehearsal-daily',
                'full-day',
                'full-day-by-hand',
                'full-day-matrix',
                'close-review',
                'market-review',
            ),
        )
        self.assertEqual(group.LINUX_CORE_PLAN, 'linux-core-whole-modules-v10')
        self.assertEqual(group.LINUX_OVERFLOW_MODULES, self.EXPECTED)
        self.assertEqual(group.LINUX_SECOND_OVERFLOW_MODULES, self.EXPECTED_SECOND)
        self.assertFalse(self.EXPECTED & self.EXPECTED_SECOND)
        self.assertEqual(
            (self.EXPECTED | self.EXPECTED_SECOND) & set(core_fixture.EXPECTED_CORE_SHARD_OVERRIDES), {'test_es_missing_days', 'test_m2_daily_native'}
        )
        tests = Path(__file__).resolve().parent
        for name, modules in (('overflow', self.EXPECTED), ('overflow-2', self.EXPECTED_SECOND)):
            for module in modules:
                self.assertTrue((tests / (module + '.py')).is_file(), module)
                self.assertEqual(group.linux_core_slice_for_module(module), name, module)
                self.assertNotIn(module, group.RESEARCH_MODULES)

    def test_every_other_module_keeps_its_two_slice_side_and_windows_shards_are_unchanged(self):
        tests = Path(__file__).resolve().parent
        for path in sorted(tests.glob('test_*.py')):
            module = path.stem
            if module in group.RESEARCH_MODULES or module in self.EXPECTED | self.EXPECTED_SECOND:
                continue
            if module in core_fixture.EXPECTED_CORE_SHARD_OVERRIDES:
                self.assertEqual(group.linux_core_slice_for_module(module), core_fixture.EXPECTED_CORE_SHARD_OVERRIDES[module], module)
                continue
            if module.startswith(core_fixture.EXPECTED_REHEARSAL_PREFIXES):
                self.assertEqual(group.linux_core_slice_for_module(module), 'rehearsal', module)
                continue
            if module.startswith(core_fixture.EXPECTED_FULL_DAY_PREFIX):
                self.assertEqual(group.linux_core_slice_for_module(module), 'full-day', module)
                continue
            shard = group.core_shard_for_module(module)
            self.assertEqual(group.linux_core_slice_for_module(module), 'desktop-trading' if shard in ('desktop', 'trading') else 'paper-remaining', module)
        # a module of a rehearsal family needs no list, today's or a later one
        for module in (
            'test_m12_future',
            'test_m12_exit_before_daily_data_future',
            'test_m12_slow_store_future',
            'test_shadow_record',
            'test_ux2_future',
        ):
            self.assertEqual(group.linux_core_slice_for_module(module), 'rehearsal', module)
        for module in (
            'test_trading_full_day_future',
            'test_trading_full_day_by_hand_future',
            'test_trading_full_day_notice_matrix_future',
            'test_trading_full_day_owner_close_future',
        ):
            self.assertEqual(group.linux_core_slice_for_module(module), 'full-day', module)
        for module, role in core_fixture.EXPECTED_CORE_SHARD_OVERRIDES.items():
            self.assertEqual(group.core_shard_for_module(module), role, module)
            expected = {'test_es_missing_days': 'overflow', 'test_m2_daily_native': 'overflow-2'}.get(module, role)
            self.assertEqual(group.linux_core_slice_for_module(module), expected, module)
        # the Windows side of a moved module is whatever it always was
        self.assertEqual(group.core_shard_for_module('test_e1_minute'), 'paper')  # Windows balance, no effect on Linux
        self.assertEqual(group.core_shard_for_module('test_trading_e1_host_tool'), 'trading')
        self.assertEqual(group.core_shard_for_module('test_desktop_smoke_terminal'), 'desktop')
        self.assertEqual(group.core_shard_for_module('test_import_graph'), 'paper')


class LinuxCoreSliceTests(unittest.TestCase):
    @staticmethod
    def write_suite(root, **keywords):
        core_fixture.CoreShardRunnerTests().write_suite(root, **keywords)
        # one synthetic module on each overflow list, with the same fixture body as the others
        for name in (OVERFLOW_FIXTURE, SECOND_OVERFLOW_FIXTURE):
            (root / (name + '.py')).write_text((root / 'test_paper.py').read_text(encoding='utf-8'), encoding='utf-8')

    def run_slice(self, root, name, drift=None):
        code = "import sys\nfrom tools import run_test_group as g\ng.sys.platform='linux'\n"
        if drift is not None:
            code += (
                'original=g.' + drift + '\ncalls=0\n'
                'def changing(start):\n global calls\n calls+=1\n value=original(start)\n'
                ' if calls>1:\n'
                "  if isinstance(value,dict): value['source_sha256']+='-changed'\n"
                "  else: value='0'*64 if value!='0'*64 else '1'*64\n"
                ' return value\ng.' + drift + '=changing\n'
            )
        output = root / (name + '.json')
        code += "raise SystemExit(g.main(['--group','core','--core-slice',sys.argv[2],'--start-directory',sys.argv[1],'--manifest',sys.argv[3]]))\n"
        result = subprocess.run(
            [sys.executable, '-c', code, str(root), name, str(output)],
            cwd=group.ROOT,
            env=dict(os.environ, GITHUB_SHA='a' * 40, GITHUB_RUN_ID='123456', GITHUB_RUN_ATTEMPT='2'),
            capture_output=True,
            text=True,
            timeout=15,
        )
        return result, json.loads(output.read_text(encoding='utf-8'))

    def test_actual_four_job_union_preserves_modules_order_fixtures_and_native_results(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self.write_suite(root)
            reports = []
            for name, modules in (
                ('desktop-trading', ('test_desktop_synthetic', 'test_trading_synthetic')),
                ('paper-remaining', ('test_future_synthetic', 'test_paper')),
                ('overflow', (OVERFLOW_FIXTURE,)),
                ('overflow-2', (SECOND_OVERFLOW_FIXTURE,)),
                ('rehearsal', ('test_m12_synthetic',)),
                ('rehearsal-daily', ('test_m12_exit_before_daily_data', 'test_m12_slow_store', 'test_trading_full_day_owner_close')),
                ('full-day', ('test_trading_full_day_synthetic',)),
                ('full-day-by-hand', ('test_trading_full_day_by_hand',)),
                ('full-day-matrix', ('test_trading_full_day_notice_matrix',)),
                ('close-review', ('test_review_pr2_s4_close_deadline',)),
                ('market-review', ('test_review_pr7_paper',)),
            ):
                result, report = self.run_slice(root, name)
                self.assertEqual(result.returncode, 0, result.stderr)
                expected = [module + '.Fixture.' + method for module in modules for method in ('test_a', 'test_b')]
                for key in ('selected_ids', 'started_ids', 'stopped_ids'):
                    self.assertEqual(report[key], expected)
                self.assertEqual(report['tests_run'], len(expected))
                self.assertTrue(report['run_completed'])
                self.assertEqual(report['core_slice_plan'], 'linux-core-whole-modules-v10')
                self.assertEqual(report['local_identity_before'], report['local_identity_after'])
                self.assertEqual(report['source_sha256_after'], report['core_slice_context']['source_sha256'])
                self.assertEqual(report['core_slice_context']['run_attempt'], '2')
                for module in modules:
                    for marker in ('MODULE_SETUP:', 'MODULE_TEARDOWN:', 'CLASS_SETUP:', 'CLASS_TEARDOWN:'):
                        self.assertEqual(result.stdout.count(marker + module), 1)
                self.assertNotIn('test_research', result.stdout)
                reports.append(report)
            selected = sum((report['started_ids'] for report in reports), [])
            self.assertEqual(len(selected), len(set(selected)))
            self.assertEqual(set(selected), set(reports[0]['partitions']['core']))
            for report in reports[1:]:
                self.assertEqual(reports[0]['core_slice_assignments'], report['core_slice_assignments'])
                self.assertEqual(reports[0]['core_slice_context'], report['core_slice_context'])

    def test_actual_failure_and_skip_remain_owned_by_unmodified_result(self):
        for outcome, code, field in (("self.fail('synthetic failure')", 1, 'failures'), ("self.skipTest('synthetic skip')", 0, 'skipped')):
            with self.subTest(outcome=outcome), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                self.write_suite(root, outcome=outcome)
                result, report = self.run_slice(root, 'desktop-trading')
                self.assertEqual(result.returncode, code, result.stderr)
                self.assertEqual(report['tests_run'], 4)
                self.assertEqual(len(report[field]), 2)
                self.assertEqual(report['errors'], [])
                self.assertEqual(report['started_ids'], report['selected_ids'])
                self.assertEqual(report['stopped_ids'], report['selected_ids'])

    def test_actual_source_and_local_drift_fail_even_after_fixture_success(self):
        for drift in ('portable_source_identity', 'execution_identity'):
            with self.subTest(drift=drift), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                self.write_suite(root)
                result, report = self.run_slice(root, 'paper-remaining', drift)
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertTrue(report['run_completed'])
                self.assertFalse(report['successful'])
                self.assertIn('shard_identity_error', report)
                self.assertEqual(report['failures'], [])
                self.assertEqual(report['errors'], [])

    def test_invalid_linux_slice_roles_are_rejected_before_discovery(self):
        for slice_name in ('desktop-trading', 'rehearsal-daily', 'full-day-by-hand', 'full-day-matrix', 'close-review', 'market-review'):
            for platform, arguments in (
                ('win32', ['--group', 'core']),
                ('linux', ['--group', 'research']),
                ('linux', ['--group', 'all']),
                ('linux', ['--group', 'core', '--workers', '2']),
                ('linux', ['--group', 'core', '--core-shard', 'desktop']),
                ('linux', ['--group', 'core', '--worker-index', '0']),
                ('linux', ['--group', 'core', '--worker-token', 'a' * 32]),
            ):
                with self.subTest(slice_name=slice_name, platform=platform, args=arguments), patch.object(group.sys, 'platform', platform):
                    with patch.object(group.unittest.TestLoader, 'discover') as discover:
                        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as error:
                            group.main(arguments + ['--core-slice', slice_name, '--manifest', 'unused.json'])
                        self.assertEqual(error.exception.code, 2)
                        discover.assert_not_called()


if __name__ == '__main__':
    unittest.main()
