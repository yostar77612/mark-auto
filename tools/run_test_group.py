"""Run exact, module-granularity partitions of the ordinary unittest discovery.

Windows timings from the 12e088f full-suite run put saved-pool/research and
walk-forward integration in a separate job. New modules default to core; no
case is excluded. Module boundaries preserve unittest module/class fixtures.
"""

from __future__ import annotations

import argparse
from collections import deque
from concurrent.futures import ThreadPoolExecutor
import ctypes
import faulthandler
import hashlib
import json
import os
from pathlib import Path
import platform
import sqlite3
import subprocess
import tempfile
import time
import traceback
import uuid
import sys
import unittest
from itertools import islice

# Running this file directly must have the same application import path as
# `python -m unittest discover -s tests`.
ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

RESEARCH_MODULES = frozenset(
    {
        "test_saved_candidate_pool",
        "test_desktop_saved_candidate_pool",
        "test_research",
        "test_walk_forward",
        "test_desktop_walk_forward",
        "test_desktop_walk_forward_runtime",
        "test_desktop_walk_forward_smoke",
        "test_desktop_walk_forward_terminal",
        "test_result_reference_layers",
    }
)
GROUPS = ("all", "core", "research")

# Seven existing paper modules account for 344.37 s of the observed 773.35 s
# Windows 3.11 remaining run at a9bcdb2. Rebalance whole modules only.
PAPER_MODULES = frozenset(
    {
        'test_paper',
        'test_paper_diagnostics',
        'test_paper_replay',
        'test_paper_replay_policy',
        'test_paper_replay_storage',
        'test_paper_replay_timeout_diagnostics',
        'test_paper_replay_wal',
    }
)
# Windows 'remaining' ran at 93% of its fifteen-minute cap (median 831-838 s, worst 897 s of 900 s), so any slow
# runner cancelled it and cost a full rerun, while 'paper' used about 90-150 s. These ten whole modules are the
# costliest in 'remaining' on both Python profiles (about 245 s on 3.11, 177 s on 3.12) and move to the 'paper'
# runner. Linux merges paper and remaining into one slice, so its partition is unchanged. Whole modules only.
# core-modules-v6: 'remaining' (Windows) still ranged from 8.2 to 15.2 minutes for identical code on different runners
# (the 3.11 job was cancelled at the cap once more, every module scaling together by ~1.8x) while 'paper' needed about 200 s.
# Ten more whole modules (about 177 s of tests on 3.12, 145 s on 3.11 on a fast runner; test_e1_minute alone is 70 s) join
# 'paper', leaving about 390 s of tests in 'remaining' and 370 s in 'paper' on 3.12. No test limit or timeout changes.
BALANCE_MODULES = frozenset(
    {
        'test_chatgpt_plan',
        'test_core_shards',
        'test_e1_minute',
        'test_e1_qualification',
        'test_idea_research',
        'test_import_graph',
        'test_live_market_service',
        'test_m2_automatic_engine',
        'test_m2_daily_retention',
        'test_m2_daily_runtime',
        'test_m2_manual_daily_baseline',
        'test_m3_integration',
        'test_market_terminal_ui',
        'test_minute_research_host',
        'test_research_analysis',
        'test_ui_snapshot',
        'test_update_install',
        'test_wf_wizard',
        # core-modules-v19
        'test_account_queries',
        'test_affected_tests',
        'test_cli',
        'test_linux_core_slices',
        'test_stock_research_after_ex_date',
    }
)
# core-modules-v7: 'remaining' (Windows) grew to 524-905 s in five runs of 2026-12-23 and was cancelled at the cap on main
# (e951ffd7, 3.12) although all its tests had passed, while 'desktop' needed 288-489 s and 'trading' 347-506 s. Its five
# costliest whole modules (234 s of tests on 3.12, 197 s on 3.11 in that run) go to those two: three to 'desktop' (146 s),
# two to 'trading' (88 s). At the same runner speeds no shard then needs more than about 675 s. All five were in the
# Linux slice 'overflow-2' and stay there. No test limit or timeout changes.
# core-modules-v8: the M12, full-day rehearsal, shadow record and UX-2 modules add about 550 s of tests (local timings)
# and the four shards already needed up to about 675 s on a slow runner, so these families get a fifth runner of their
# own, whole modules by name prefix; a new module of a family lands there without another edit. No module that existed
# before matches a prefix. No test limit or timeout changes.
# core-modules-v9: in the CI run of 9d18a007 'remaining' needed 815 and 842 s of the 900 s cap, 'desktop' 672 s and
# 'rehearsal' 650 s, with about 300 s more rehearsal tests to come. The full-day modules get a runner of their own,
# 'full-day', and 'rehearsal' keeps the other families; each half needed at most about 300 s of tests, so either has room
# for all of the coming ones. Two whole modules of 'remaining' (about 135 s, new with the market allowance work) join
# 'paper'; five of its costlier ones, the third such module and one desktop module (about 160 s together) join 'trading'.
# At the module times of that run no shard then needs more than about 660 s. No test limit or timeout changes.
# core-modules-v10: isolate the costliest whole modules in 'full-day' and 'rehearsal' via explicit overrides ahead of
# existing family prefix defaults so every shard stays comfortably within the unchanged 900 s job cap without altering
# any test limit, timeout, or other family routing.
# v11: keep the new 284 s owner-close module off full-day (historical 621 s of 900 s).
# rehearsal-daily took at most 315 s in those CI runs. All profiles keep the module whole.
REHEARSAL_PREFIXES = ('test_m12_', 'test_shadow_', 'test_ux2_')
FULL_DAY_PREFIX = 'test_trading_full_day_'
CORE_SHARD_OVERRIDES = {
    'test_trading_full_day_by_hand': 'full-day-by-hand',
    'test_trading_full_day_notice_matrix': 'full-day-matrix',
    'test_trading_full_day_owner_close': 'rehearsal-daily',
    'test_m12_exit_before_daily_data': 'rehearsal-daily',
    'test_m12_slow_store': 'rehearsal-daily',
    # core-modules-v12: the M15-B rollover modules (about 230 s of tests) took both 'paper-remaining' jobs past the
    # unchanged 900 s cap, so they go to the two slices with the most room. No test limit or timeout changes.
    'test_m15b_roll_b1': 'rehearsal',
    'test_m15b_roll_b3_and_rulings': 'rehearsal',
    'test_m15b_roll_correction_and_guards': 'rehearsal',
    'test_m15b_roll_retry_review': 'rehearsal',
    # core-modules-v13: the M15-B fee modules (about 200 s of tests) would all have landed in 'remaining'; they are
    # split over three slices that had room. No test limit or timeout changes.
    'test_m15b_fee_review5_rulings': 'full-day-by-hand',
    'test_m15b_fee_lifecycle': 'full-day-matrix',
    'test_m15b_fee_review': 'full-day-matrix',
    'test_m15b_fee_protection': 'full-day-matrix',
    'test_m15b_fee_review_clock': 'rehearsal-daily',
    'test_m15b_fee_review_more': 'rehearsal-daily',
    'test_m15b_fee_review_damage': 'rehearsal-daily',
    'test_m15b_fee_mutants': 'rehearsal-daily',
    'test_m15b_fee_review_capture': 'rehearsal-daily',
    'test_m15b_fee_review_unloaded': 'rehearsal-daily',
    'test_m15b_fee_review_control': 'rehearsal-daily',
    'test_m15b_fee_schedule': 'rehearsal-daily',
    'test_m15b_fee_pause_codes': 'rehearsal-daily',
    # core-modules-v15: spread PR 2 across existing slices to keep the close matrices off paper-remaining.
    'test_review_pr2_l5': 'rehearsal',
    'test_review_pr2_s4': 'full-day-matrix',
    'test_review_pr2_s4_r2': 'rehearsal',
    'test_review_pr2_s4_r3': 'full-day-matrix',
    'test_review_pr2_s4_r5': 'rehearsal-daily',
    # core-modules-v16: spread PR 8 across existing slices to keep it off paper-remaining.
    'test_review_pr8_l8': 'rehearsal',
    'test_review_pr8_l9': 'full-day-matrix',
    'test_review_pr8_l10': 'rehearsal-daily',
    'test_review_pr8_l11': 'full-day-by-hand',
    # PR 2's S4 round-two tests can leave a dummy alert controller active in rehearsal.
    'test_review_pr8_m6': 'full-day-by-hand',
    # core-modules-v17
    'test_review_pr9_display': 'rehearsal',
    # core-modules-v18: keep the slow exit history scale tests on a separate shard from the other PR 1 modules.
    'test_review_pr1_acceptance': 'rehearsal',
    'test_review_pr1_exit_history': 'full-day-by-hand',
    'test_review_pr1_exit_origin': 'rehearsal-daily',
    'test_review_pr1_findings': 'rehearsal',
    'test_review_pr1_l1_combined': 'full-day-by-hand',
    'test_review_pr1_round2': 'rehearsal',
    'test_review_pr1_s1': 'full-day-by-hand',
    'test_review_pr1_s3': 'rehearsal',
    'test_review_pr1_second_read': 'full-day-by-hand',
    'test_review_pr1_submission_recovery': 'rehearsal',
    'test_review_pr1_third_read': 'full-day-by-hand',
    'test_review_pr1_transient': 'rehearsal-daily',
    # core-modules-v19: run 53318624485 lost remaining at 909 s. Spread about 274 s across four jobs,
    # move PR 7 to paper (Linux overflow), and share full-day and matrix work with lighter shards.
    'test_trading_full_day_notice_shadow_recovery': 'rehearsal',
    # core-modules-v20: run 53324920962, including the Linux close deadline and both cancelled tails.
    'test_review_pr2_s4_close_deadline': 'close-review',
    'test_trading_full_day_notices': 'close-review',
    'test_m12_late_morning_rounds': 'close-review',
    'test_m15b_roll_review': 'close-review',
    'test_m15b_roll_b2_refusals': 'close-review',
    'test_review_pr7_paper': 'market-review',
    'test_observer_symbol_pins': 'market-review',
    'test_trading_lifecycle': 'market-review',
    'test_research_model_strategies': 'market-review',
    'test_broker_allowance': 'market-review',
    'test_desktop_smoke_isolation': 'market-review',
    'test_m12_notice_ui': 'market-review',
    'test_review_pr1_exit_history_scale': 'market-review',
    'test_market_quota': 'market-review',
    'test_review_pr4_wake': 'market-review',
    'test_review_pr2_s4_18': 'market-review',
    'test_es_missing_days': 'rehearsal-daily',
    'test_m2_daily_native': 'rehearsal-daily',
}
CORE_SHARDS = (
    'desktop',
    'paper',
    'remaining',
    'trading',
    'rehearsal',
    'rehearsal-daily',
    'full-day',
    'full-day-by-hand',
    'full-day-matrix',
    'close-review',
    'market-review',
)
CORE_SHARD_PLAN = 'core-modules-v20'
# c054 Windows remaining log: these two additional UI modules account for
# approximately 118 seconds. Keep them whole and retain the fifteen-minute cap.
LEGACY_DESKTOP_MODULES = frozenset(
    {
        'test_analysis_recovery_ui',
        'test_market_history_ui',
        'test_ui_operations_registry',
        'test_ui_redesign_data_results',
        # core-modules-v7
        'test_ds18_engine',
        'test_m11b_ds18_mxf',
        # core-modules-v19
        'test_b4_appearance',
        'test_claude_r3_fresh',
        'test_fail_closed_producer_profile',
        'test_m14_stream_capacity',
        'test_m15_roll_r3_rulings',
        'test_m2_strategy_management',
        'test_restart_availability_contract',
        'test_review_l6_connection',
        'test_review_pr3_m1',
    }
)
OTHER_TRADING_MODULES = frozenset(
    {
        'test_quality_gate_v2_boundaries',
        'test_research_strategy_board',
        # core-modules-v9
        'test_duplicate_launch_hotfix',
        'test_m1_market_runtime',
        'test_manual_runtime_integration',
        'test_market_terminal_service',
        'test_model_history_order',
        'test_page_services_r1',
        # core-modules-v19
        'test_m14_stream_market_controls',
        'test_m14_stream_notice_activity',
        'test_m14_stream_protection',
    }
)
LINUX_PASSTHROUGH_SHARDS = ('rehearsal', 'rehearsal-daily', 'full-day', 'full-day-by-hand', 'full-day-matrix', 'close-review', 'market-review')
LINUX_CORE_SLICES = (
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
)
LINUX_CORE_PLAN = 'linux-core-whole-modules-v10'
# With two Linux slices each job needed 8-10 minutes on a fast runner and more than 15 on a slow one (the same job
# ranged from 8.8 to over 15 minutes across runs of identical code, and per-module times scaled together, so it is
# the runner, not a test): paper-remaining and UI paper-remaining were cancelled by the unchanged 900 s job cap in most
# recent runs, main included. A third slice takes sixteen whole modules from both sides (about 335 s of tests each on
# a fast runner, so even a 1.7x slower runner stays near 12 minutes). Every other module keeps the side it had; the
# Windows shards are untouched. No test limit or timeout changes.
# linux-core-whole-modules-v3: the core tests grew to about 1400-1430 s at median runner speed (15 main runs per slice,
# offline 3.11/3.12 and UI 3.12) and new modules land in paper-remaining (597 s). The slowest runner seen was 1.42x the
# median, so three even slices would still need about 765 s of the 900 s cap. The cancelled overflow job (run
# 47240313183) also spent 317 s in apt-get, which normally takes about 10 s: its 523 s of tests had all passed. A fourth
# slice takes 23 whole modules (18 from paper-remaining, four from overflow, one from desktop-trading) and leaves
# 333-370 s of tests in each. The Windows shards are untouched. No test limit or timeout changes.
# linux-core-whole-modules-v5: every module of the Windows 'rehearsal' families, new ones included, runs in a fifth slice
# of the same name; every other module keeps its v3 slice. Spread over four slices, the first CI run of those families
# took paper-remaining to 663-766 s and overflow-2 to 550-753 s of the 900 s cap. Together they need about 440-460 s
# of tests on Linux. No test limit or timeout changes.
# linux-core-whole-modules-v6: the full-day modules get the slice 'full-day', as on Windows, so neither half of the former
# 'rehearsal' slice (482 s at 9d18a007) passes the cap when the coming tests arrive. 'UI paper-remaining' needed 722 s, so
# its two costliest modules (about 120 s of tests) go to 'overflow'. No test limit or timeout changes.
# linux-core-whole-modules-v7: explicitly pass through the three new Windows override roles ('rehearsal-daily',
# 'full-day-by-hand', 'full-day-matrix') alongside 'rehearsal' and 'full-day'; all other slices remain unchanged.
LINUX_OVERFLOW_MODULES = frozenset(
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
LINUX_SECOND_OVERFLOW_MODULES = frozenset(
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


def core_shard_for_module(module):
    if module in RESEARCH_MODULES:
        raise ValueError('Research modules cannot enter a core shard')
    if module in CORE_SHARD_OVERRIDES:
        return CORE_SHARD_OVERRIDES[module]
    if module.startswith(REHEARSAL_PREFIXES):
        return 'rehearsal'
    # Ahead of the trading prefixes: the full-day modules start with 'test_trading_' too.
    if module.startswith(FULL_DAY_PREFIX):
        return 'full-day'
    # Keep every module intact; the new platform has its own unchanged-budget
    # runner rather than consuming the legacy remaining runner's fifteen minutes.
    if module.startswith(('test_trading_', 'test_broker_', 'test_runtime_context_')) or module in OTHER_TRADING_MODULES:
        return 'trading'
    if module in PAPER_MODULES or module in BALANCE_MODULES:
        return 'paper'
    return 'desktop' if module.startswith('test_desktop_') or module in LEGACY_DESKTOP_MODULES else 'remaining'


def linux_core_slice_for_module(module):
    shard = core_shard_for_module(module)
    # Keep es_missing_days and m2_daily_native on their Linux slices despite their Windows moves.
    if module in LINUX_OVERFLOW_MODULES:
        return 'overflow'
    if module in LINUX_SECOND_OVERFLOW_MODULES:
        return 'overflow-2'
    if shard in LINUX_PASSTHROUGH_SHARDS:
        return shard
    return 'desktop-trading' if shard in ('desktop', 'trading') else 'paper-remaining'


def linux_core_assignments(suite):
    selected = list(cases(suite))
    expected = [case.id() for case in selected]
    assigned = {name: [] for name in LINUX_CORE_SLICES}
    for case in selected:
        assigned[linux_core_slice_for_module(type(case).__module__)].append(case.id())
    union = sum(assigned.values(), [])
    if not all(assigned.values()) or len(expected) != len(set(expected)) or len(union) != len(set(union)) or set(union) != set(expected):
        raise ValueError('Linux slices must cover each original core case exactly once')
    return assigned


def core_shard_assignments(suite):
    selected = list(cases(suite))
    expected = [case.id() for case in selected]
    assigned = {name: [] for name in CORE_SHARDS}
    for case in selected:
        assigned[core_shard_for_module(type(case).__module__)].append(case.id())
    flattened = sum(assigned.values(), [])
    if not all(assigned.values()) or len(expected) != len(set(expected)) or len(flattened) != len(set(flattened)) or set(flattened) != set(expected):
        raise ValueError('Core shards must cover each selected case exactly once')
    return assigned


def _ordered_source_bytes(paths):
    """Fresh raw reads in input order, with at most four reads/results in flight."""
    paths = iter(paths)
    with ThreadPoolExecutor(max_workers=4, thread_name_prefix='source-identity') as pool:
        pending = deque(pool.submit(path.read_bytes) for path in islice(paths, 4))
        try:
            while pending:
                yield pending.popleft().result()
                for path in islice(paths, 1):
                    pending.append(pool.submit(path.read_bytes))
        finally:
            # A read exception still propagates; never return a partial digest.
            # Join running reads before returning so no source worker outlives it.
            for future in pending:
                future.cancel()


def portable_source_identity(start_directory='tests'):
    """Source bytes plus relative names; host paths remain separate evidence."""
    # Resolve both sides: Windows temporary roots can contain 8.3 aliases.
    root = ROOT.resolve()
    paths = set(root.glob('*.py')) | set(root.glob('requirements*'))
    paths |= {root / 'pyproject.toml', root / '.gitattributes'}
    for directory in ('quantlab', 'desktop_app', 'tests', 'tools', 'packaging', '.github/workflows'):
        paths |= {
            path
            for path in (root / directory).rglob('*')
            if path.is_file() and '__pycache__' not in path.parts and path.suffix in {'.py', '.ps1', '.cs', '.json', '.gz', '.csv', '.yml', '.yaml', '.txt'}
        }
    paths |= set(Path(start_directory).resolve().glob('*.py'))
    named = {}
    for path in paths:
        path = path.resolve()
        if not path.is_file():
            continue
        try:
            name = path.relative_to(root).as_posix()
        except ValueError:
            name = '__test_suite__/' + path.name
        if name in named and named[name] != path:
            raise ValueError('Ambiguous portable source path')
        named[name] = path
    digest = hashlib.sha256()
    ordered = sorted(named.items())
    for (name, _), raw in zip(ordered, _ordered_source_bytes(path for _, path in ordered)):
        digest.update(name.encode('utf-8') + b'\0' + str(len(raw)).encode('ascii') + b'\0' + raw)
    return digest.hexdigest()


# Two test parents, not two total processes: tests retain their bounded children.
# Whole modules preserve every module/class fixture and intra-module order.
RESEARCH_WORKERS = (
    frozenset(
        {
            'test_walk_forward',
            'test_desktop_saved_candidate_pool',
            'test_desktop_walk_forward',
            'test_desktop_walk_forward_runtime',
            'test_desktop_walk_forward_smoke',
            'test_result_reference_layers',
        }
    ),
    frozenset({'test_saved_candidate_pool', 'test_research', 'test_desktop_walk_forward_terminal'}),
)
WINDOWS_RESEARCH_SKIPS = {
    'test_desktop_walk_forward_smoke.WalkForwardSmokeProcessTests.test_full_smoke_preserves_all_gates_settings_and_120_second_budget': 'Frozen installer harness owns isolated Windows profile smoke',
    'test_desktop_walk_forward_smoke.WalkForwardSmokeProcessTests.test_omitted_module_malformed_result_reference_and_worker_failure_fail_overall': 'Frozen installer harness owns isolated Windows profile smoke',
    'test_research.BoundedWorkerCleanupTests.test_real_worker_success_waits_for_owned_kill_and_reap': 'SIGTERM/SIGKILL lifecycle requires POSIX',
    'test_research.BoundedWorkerCleanupTests.test_sequential_backtest_and_generator_hangs_leave_no_child_residue': 'Backtest patch requires fork',
    'test_research.ResearchTests.test_hanging_backtest_is_killed': 'Patch inheritance uses POSIX fork; production default is spawn',
    'test_research.ResearchTests.test_worker_memory_limit_rejects_large_allocation': 'RLIMIT_AS verification requires Linux',
}


def worker_assignments(suite):
    if len(RESEARCH_WORKERS) != 2 or RESEARCH_WORKERS[0] & RESEARCH_WORKERS[1] or set().union(*RESEARCH_WORKERS) != RESEARCH_MODULES:
        raise ValueError('Worker modules must cover the original research group exactly')
    selected = list(cases(suite))
    assigned = [[case.id() for case in selected if type(case).__module__ in modules] for modules in RESEARCH_WORKERS]
    expected = [case.id() for case in selected]
    union = assigned[0] + assigned[1]
    if not all(assigned) or len(union) != len(set(union)) or set(union) != set(expected):
        raise ValueError('Workers must cover each selected case exactly once')
    return assigned


def execution_identity(start_directory):
    # All application/test Python sources, including imported fixture helpers.
    paths = set(ROOT.glob('*.py')) | set((ROOT / 'quantlab').glob('*.py'))
    paths |= set((ROOT / 'tests').glob('*.py')) | {Path(__file__).resolve()}
    paths |= set(Path(start_directory).resolve().glob('*.py'))
    digest = hashlib.sha256()
    ordered = sorted(paths)
    for path, raw in zip(ordered, _ordered_source_bytes(ordered)):
        digest.update(str(path).encode('utf-8') + b'\0' + raw + b'\0')
    return {
        'source_sha256': digest.hexdigest(),
        'head_sha': os.environ.get('GITHUB_SHA'),
        'executable': sys.executable,
        'python': sys.version,
        'sqlite_version': sqlite3.sqlite_version,
        'environment': {name: os.environ.get(name) for name in ('TEMP', 'TMP', 'RUNNER_TEMP', 'QT_QPA_PLATFORM')},
        'tempfile_gettempdir': tempfile.gettempdir(),
    }


def write_manifest(path, value):
    # A sibling unique temporary avoids partial/stale success evidence.
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix='.' + path.name, suffix='.tmp', dir=path.parent)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            json.dump(value, stream, indent=2)
            stream.write('\n')
        os.replace(name, path)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def read_worker_report(path, *, limit=None):
    def unique(pairs):
        value = {}
        for key, item in pairs:
            if key in value:
                raise ValueError('Duplicate worker report key')
            value[key] = item
        return value

    def nonfinite(value):
        raise ValueError('Nonfinite worker report value')

    if limit is None:
        raw = path.read_text(encoding='utf-8')
    else:
        with path.open('rb') as stream:
            raw = stream.read(limit + 1)
        if len(raw) > limit:
            raise ValueError('Worker report exceeds bound')
        raw = raw.decode('utf-8')
    return json.loads(raw, object_pairs_hook=unique, parse_constant=nonfinite)


def validate_worker_reports(parent, assignments, reports, tokens):
    if len(reports) != 2 or len(tokens) != 2 or len(assignments) != 2:
        raise ValueError('Exactly two worker reports required')
    selected = assignments[0] + assignments[1]
    if (
        not all(assignments)
        or len(selected) != len(set(selected))
        or len(parent['selected_ids']) != len(selected)
        or set(selected) != set(parent['selected_ids'])
    ):
        raise ValueError('Worker assignments do not cover the original selection exactly once')
    for index, (expected, report, token) in enumerate(zip(assignments, reports, tokens)):
        if (
            type(report) is not dict
            or type(report.get('worker_index')) is not int
            or report.get('worker_index') != index
            or report.get('worker_token') != token
            or report.get('identity') != parent['identity']
            or report.get('group') != 'research'
            or report.get('discovered_ids') != parent['discovered_ids']
            or report.get('partitions') != parent['partitions']
            or report.get('selected_ids') != expected
            or report.get('discovery_errors') != []
            or report.get('run_completed') is not True
            or report.get('successful') is not True
            or type(report.get('tests_run')) is not int
            or report['tests_run'] != len(expected)
            or report.get('started_ids') != expected
            or report.get('stopped_ids') != expected
            or any(report.get(key) != [] for key in ('failures', 'errors', 'expected_failures', 'unexpected_successes'))
        ):
            raise ValueError('Incomplete, failed or inconsistent worker report: ' + str(index))
        expected_skips = [{'id': test_id, 'reason': WINDOWS_RESEARCH_SKIPS[test_id]} for test_id in expected if test_id in WINDOWS_RESEARCH_SKIPS]
        if report.get('skipped') != expected_skips:
            raise ValueError('Unexpected or missing original applicability skips: ' + str(index))


def new_owned_tree(pid):
    from quantlab.research_core.adapters.job_process import _WindowsProcessTree

    return _WindowsProcessTree(pid)


def tree_empty(tree):
    from ctypes import wintypes as w

    class Accounting(ctypes.Structure):
        _fields_ = [(name, ctypes.c_int64) for name in ('TotalUserTime', 'TotalKernelTime', 'ThisPeriodTotalUserTime', 'ThisPeriodTotalKernelTime')]
        _fields_ += [(name, w.DWORD) for name in ('TotalPageFaultCount', 'TotalProcesses', 'ActiveProcesses', 'TotalTerminatedProcesses')]

    kernel = tree.kernel
    kernel.QueryInformationJobObject.argtypes = [w.HANDLE, ctypes.c_int, ctypes.c_void_p, w.DWORD, ctypes.c_void_p]
    info = Accounting()
    if not tree.handle or not kernel.QueryInformationJobObject(tree.handle, 1, ctypes.byref(info), ctypes.sizeof(info), None):
        raise RuntimeError('Cannot verify original worker Job ownership')
    return info.ActiveProcesses == 0


def run_parallel(args, manifest, research):
    started = time.monotonic()
    assignments = worker_assignments(research)
    manifest.update(
        workers=2,
        identity=execution_identity(args.start_directory),
        worker_assignments=assignments,
        worker_results=[],
        owned_workers=[],
        successful=False,
        aggregate_id_order='worker index, then original intra-worker discovery order; not wall-clock chronology',
    )
    tokens = [uuid.uuid4().hex for _ in assignments]
    work = Path(tempfile.mkdtemp(prefix='research-workers-', dir=args.manifest.parent))
    manifest['worker_evidence_directory'] = str(work)
    write_manifest(args.manifest, manifest)
    owned = []
    problem = None
    try:
        for index in range(2):
            output = work / ('worker-' + str(index) + '.json')
            log = work / ('worker-' + str(index) + '.log')
            command = [
                sys.executable,
                str(Path(__file__).resolve()),
                '--group',
                'research',
                '--manifest',
                str(output),
                '--start-directory',
                args.start_directory,
                '--worker-index',
                str(index),
                '--worker-token',
                tokens[index],
            ]
            with log.open('wb') as stream:
                process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=stream, stderr=stream)
            item = {'process': process, 'tree': None, 'output': output, 'log': log}
            owned.append(item)  # Retain original process even if Job assignment fails.
            item['tree'] = new_owned_tree(process.pid)
            # No discovery/test executes until the original Job owns the child.
            process.stdin.write((tokens[index] + '\n').encode('ascii'))
            process.stdin.flush()
            process.stdin.close()
        # The existing workflow's original 15-minute JOB cap remains authoritative; no independent or
        # restarted allowance is added. Each worker applies RecordingResult's per-test watchdog.
        while any(item['process'].poll() is None for item in owned):
            time.sleep(0.05)
        reports = manifest['worker_results']
        natural_exits = True
        for item in owned:
            natural = item['process'].returncode == 0 and tree_empty(item['tree'])
            manifest['owned_workers'].append({'exit_code': item['process'].returncode, 'natural_exit_and_quiescent': natural})
            natural_exits = natural_exits and natural
            if not item['output'].exists():
                reports.append({'report_error': 'missing worker report'})
            elif item['output'].stat().st_size > 8 * 1024 * 1024:
                reports.append({'report_error': 'worker report exceeds bound'})
            else:
                try:
                    reports.append(read_worker_report(item['output']))
                except (ValueError, OSError) as error:
                    reports.append({'report_error': type(error).__name__})
        if not natural_exits:
            raise ValueError('Worker failed or left descendants; cleanup cannot convert this to PASS')
        validate_worker_reports(manifest, assignments, reports, tokens)
        if execution_identity(args.start_directory) != manifest['identity']:
            raise ValueError('Sources or runtime identity changed during execution')
        manifest.update(run_completed=True, successful=True, tests_run=sum(report['tests_run'] for report in reports))
        for key in ('started_ids', 'stopped_ids', 'failures', 'errors', 'skipped', 'expected_failures', 'unexpected_successes'):
            manifest[key] = [value for report in reports for value in report[key]]
    except BaseException as error:
        problem = type(error).__name__ + ': ' + str(error)
        manifest.update(successful=False, supervision_error=problem)
    finally:
        for item in owned:
            process, tree = item['process'], item['tree']
            try:
                if tree is not None:
                    if not tree_empty(tree):
                        manifest['successful'] = False
                        tree.stop_and_join()
                    if not tree_empty(tree):
                        raise RuntimeError('Worker descendants remain active')
                elif process.poll() is None:
                    process.kill()  # Startup gate was never released.
                process.wait(timeout=4)
            except BaseException as error:
                manifest.update(successful=False, cleanup_error=type(error).__name__ + ': ' + str(error))
            finally:
                try:
                    if process.stdin is not None and not process.stdin.closed:
                        process.stdin.close()
                except OSError as error:
                    manifest.update(successful=False, cleanup_error=type(error).__name__ + ': ' + str(error))
                try:
                    if tree is not None:
                        tree.close()
                except BaseException as error:
                    manifest.update(successful=False, cleanup_error=type(error).__name__ + ': ' + str(error))
            # Separate logs avoid blocked PIPEs and interleaved unittest lines.
            with item['log'].open('r', encoding='utf-8', errors='replace') as stream:
                for chunk in iter(lambda: stream.read(65536), ''):
                    sys.stderr.write(chunk)
        manifest['cleanup_confirmed'] = 'cleanup_error' not in manifest
        manifest['wall_seconds'] = time.monotonic() - started
        write_manifest(args.manifest, manifest)
    if manifest.get('successful') is True and manifest['cleanup_confirmed']:
        print('\n----------------------------------------------------------------------', file=sys.stderr)
        print('Ran ' + str(manifest['tests_run']) + ' tests in ' + format(manifest['wall_seconds'], '.3f') + 's', file=sys.stderr)
        print('Aggregate of 2 owned workers; original research selection unchanged', file=sys.stderr)
        print('OK (skipped=' + str(len(manifest['skipped'])) + ')', file=sys.stderr)
        return 0
    print('Research worker execution FAILED: ' + (problem or manifest.get('cleanup_error', 'forced cleanup')), file=sys.stderr)
    return 1


def cases(suite):
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            yield from cases(item)
        else:
            yield item


def partition(suite):
    """Validate exact coverage before execution; retain discovery order."""
    discovered = list(cases(suite))
    ids = [case.id() for case in discovered]
    if not ids or len(ids) != len(set(ids)):
        raise ValueError("Discovery must be nonempty with unique test IDs")
    selected = {"core": [], "research": []}
    for case in discovered:
        group = "research" if type(case).__module__ in RESEARCH_MODULES else "core"
        selected[group].append(case)
    core = {case.id() for case in selected["core"]}
    research = {case.id() for case in selected["research"]}
    if not core or not research or core & research or core | research != set(ids):
        raise ValueError("Core/research must be nonempty, disjoint, and cover discovery exactly")
    return {"all": suite, **{name: unittest.TestSuite(items) for name, items in selected.items()}}


SINGLE_TEST_SECONDS = 300


class RecordingResult(unittest.TextTestResult):
    """Record actual starts separately: failed fixtures can prevent starts."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.started_ids = []
        self.stopped_ids = []

    def startTest(self, test):
        self.started_ids.append(test.id())
        # A native Qt hang inside one test otherwise burns the whole 15 minute job
        # silently; dump every thread and fail fast so the hang is both visible
        # and cheap to rerun.
        faulthandler.dump_traceback_later(SINGLE_TEST_SECONDS, exit=True, file=sys.__stderr__)
        super().startTest(test)

    def stopTest(self, test):
        # Still under the watchdog: a crash or hang while destroying this test's widgets is reported here. A Python
        # exception from a widget's event() override is reported too, but must not abort every remaining test.
        try:
            flush_deferred_deletes()
        except Exception:
            traceback.print_exc(file=sys.__stderr__)
        faulthandler.cancel_dump_traceback_later()
        self.stopped_ids.append(test.id())
        super().stopTest(test)


def flush_deferred_deletes():
    """Destroy the widgets a test queued with deleteLater() before the next test starts.

    processEvents() alone does not run deferred deletions, so windows piled up across modules until some later
    test happened to spin an event loop (QTest.qWait) and the whole pile was destroyed inside that test: CI then
    blamed an unrelated test for a native crash. Flushing here keeps each test's destruction inside that test.

    The test's other posted events (queued signal calls, layout and update requests) are delivered first, for the
    same reason: left queued, the next module's first processEvents() delivered them and crashed there when their
    receiver was already gone (PR #241: DeferredDeleteFlushTests crashed in its first processEvents()).
    """
    qtcore = sys.modules.get('PySide6.QtCore')
    if qtcore is None or qtcore.QCoreApplication.instance() is None:
        return
    qtcore.QCoreApplication.sendPostedEvents(None, 0)
    qtcore.QCoreApplication.sendPostedEvents(None, qtcore.QEvent.Type.DeferredDelete)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--group", choices=GROUPS, required=True)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--start-directory", default="tests")
    parser.add_argument('--workers', type=int, choices=(1, 2), default=1)
    parser.add_argument('--core-shard', choices=CORE_SHARDS)
    parser.add_argument('--core-slice', choices=LINUX_CORE_SLICES)
    parser.add_argument('--worker-index', type=int, choices=(0, 1), help=argparse.SUPPRESS)
    parser.add_argument('--worker-token', help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.core_slice is not None and (
        sys.platform != 'linux'
        or args.group != 'core'
        or args.workers != 1
        or args.core_shard is not None
        or args.worker_index is not None
        or args.worker_token is not None
    ):
        parser.error('Core slices are supported only for independent Linux core runners')
    if args.core_shard is not None and (
        sys.platform != 'win32' or args.group != 'core' or args.workers != 1 or args.worker_index is not None or args.worker_token is not None
    ):
        parser.error('Core shards are supported only for independent Windows core runners')
    if args.workers == 2 and (sys.platform != 'win32' or args.group != 'research'):
        parser.error('Two workers are supported only for Windows research')
    if args.worker_index is not None or args.worker_token is not None:
        if args.worker_index is None or not args.worker_token or len(args.worker_token) != 32 or args.workers != 1 or args.group != 'research':
            parser.error('Invalid owned-worker arguments')
        if sys.stdin.buffer.readline(34) != (args.worker_token + '\n').encode('ascii'):
            parser.error('Owned-worker startup gate was not released')
    loader = unittest.TestLoader()
    suite = loader.discover(args.start_directory)
    manifest = {
        "head_sha": os.environ.get("GITHUB_SHA"),
        "python": platform.python_version(),
        "platform": sys.platform,
        "group": args.group,
        "discovered_ids": [case.id() for case in cases(suite)],
        "selected_ids": [],
        "partitions": {},
        "discovery_errors": list(loader.errors),
        "run_completed": False,
        "started_ids": [],
    }
    try:
        if loader.errors:
            raise ValueError("Discovery failed:\n" + "\n".join(loader.errors))
        groups = partition(suite)
        manifest["partitions"] = {name: [case.id() for case in cases(groups[name])] for name in ("core", "research")}
        manifest["selected_ids"] = [case.id() for case in cases(groups[args.group])]
        if args.core_shard is not None:
            assignments = core_shard_assignments(groups['core'])
            selected = assignments[args.core_shard]
            groups['core'] = unittest.TestSuite(case for case in cases(groups['core']) if case.id() in set(selected))
            manifest.update(
                selected_ids=selected,
                core_shard=args.core_shard,
                core_shard_plan=CORE_SHARD_PLAN,
                core_shard_assignments=assignments,
                shard_context={
                    'head_sha': os.environ.get('GITHUB_SHA'),
                    'run_id': os.environ.get('GITHUB_RUN_ID'),
                    'run_attempt': os.environ.get('GITHUB_RUN_ATTEMPT'),
                    'python_profile': str(sys.version_info.major) + '.' + str(sys.version_info.minor),
                    'source_sha256': portable_source_identity(args.start_directory),
                },
                local_identity_before=execution_identity(args.start_directory),
            )
        if args.worker_index is not None:
            assignments = worker_assignments(groups['research'])
            selected = assignments[args.worker_index]
            groups['research'] = unittest.TestSuite(case for case in cases(groups['research']) if case.id() in set(selected))
            manifest.update(
                selected_ids=selected, worker_index=args.worker_index, worker_token=args.worker_token, identity=execution_identity(args.start_directory)
            )
        if args.core_slice is not None:
            assignments = linux_core_assignments(groups['core'])
            selected = assignments[args.core_slice]
            groups['core'] = unittest.TestSuite(case for case in cases(groups['core']) if case.id() in set(selected))
            manifest.update(
                selected_ids=selected,
                core_slice=args.core_slice,
                core_slice_plan=LINUX_CORE_PLAN,
                core_slice_assignments=assignments,
                core_slice_context={
                    'head_sha': os.environ.get('GITHUB_SHA'),
                    'run_id': os.environ.get('GITHUB_RUN_ID'),
                    'run_attempt': os.environ.get('GITHUB_RUN_ATTEMPT'),
                    'python_profile': str(sys.version_info.major) + '.' + str(sys.version_info.minor),
                    'source_sha256': portable_source_identity(args.start_directory),
                },
                local_identity_before=execution_identity(args.start_directory),
            )
    except ValueError as error:
        manifest["selection_error"] = str(error)
        print(error, file=sys.stderr)
        status = 2
    else:
        status = None
    # Written before running tests so a failure/cancellation still has inventory.
    args.manifest.parent.mkdir(parents=True, exist_ok=True)
    write_manifest(args.manifest, manifest)
    if status is not None:
        return status
    # Keep only the selected owner after inventory validation. Otherwise the
    # discovery suite and alternate partitions retain completed TestCase objects
    # (including native windows) after unittest removes them from this suite.
    selected_suite = groups[args.group]
    del suite, groups
    if args.workers == 2:
        return run_parallel(args, manifest, selected_suite)
    result = unittest.TextTestRunner(verbosity=2, resultclass=RecordingResult).run(selected_suite)
    manifest.update(
        {
            "run_completed": True,
            "started_ids": result.started_ids,
            "stopped_ids": result.stopped_ids,
            "tests_run": result.testsRun,
            "successful": result.wasSuccessful(),
            "failures": [test.id() for test, _ in result.failures],
            "errors": [test.id() for test, _ in result.errors],
            "skipped": [{"id": test.id(), "reason": reason} for test, reason in result.skipped],
            "expected_failures": [test.id() for test, _ in result.expectedFailures],
            "unexpected_successes": [test.id() for test in result.unexpectedSuccesses],
        }
    )
    if args.core_shard is not None or args.core_slice is not None:
        manifest['local_identity_after'] = execution_identity(args.start_directory)
        manifest['source_sha256_after'] = portable_source_identity(args.start_directory)
        if (
            manifest['local_identity_after'] != manifest['local_identity_before']
            or manifest['source_sha256_after'] != manifest['shard_context' if args.core_shard is not None else 'core_slice_context']['source_sha256']
        ):
            manifest['successful'] = False
            manifest['shard_identity_error'] = 'Source or local runtime identity changed during tests'
    write_manifest(args.manifest, manifest)
    return 0 if manifest['successful'] else 1


if __name__ == "__main__":
    raise SystemExit(main())
