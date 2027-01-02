"""Reject incomplete/stale build evidence; never execute the long suite here."""

import copy
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
from pathlib import Path
import runpy
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
MODULE = runpy.run_path(str(ROOT / 'packaging/desktop_regression.py'))
GLOBALS = MODULE['validate'].__globals__


class FullRegressionEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.now = datetime.now(timezone.utc)
        self.ids = ['test_a.First.test_one', 'test_a.First.test_two', 'test_b.Second.test_one']
        self.skips = [{'id': self.ids[1], 'reason': 'Original platform applicability'}]
        self.shard = 'desktop'
        self.entry = {'group': 'core', 'selected': list(self.ids), 'executed': list(self.ids)}
        self.current = {
            'ci': {
                'GITHUB_SHA': 'a' * 40,
                'GITHUB_RUN_ID': '12',
                'GITHUB_RUN_ATTEMPT': '2',
                'GITHUB_REPOSITORY': 'owner/repo',
                'GITHUB_WORKFLOW_REF': 'owner/repo/.github/workflows/windows-desktop.yml@refs/heads/main',
                'GITHUB_EVENT_NAME': 'push',
            },
            'runtime': {
                'python': '3.13.16',
                'sqlite': {'library_sha256': 'b' * 64},
                'dependency_lock_sha256': 'c' * 64,
                'locked_dependencies': {'pyside6': {'version': '6.12.0'}},
            },
            'source_inputs': {'quantlab/core.py': 'd' * 64},
        }
        self.manifest = {
            'head_sha': 'a' * 40,
            'python': '3.13.16',
            'platform': 'win32',
            'group': 'core',
            'core_shard': 'desktop',
            'run_completed': True,
            'successful': True,
            'tests_run': len(self.ids),
            **{key: list(self.ids) for key in ('discovered_ids', 'selected_ids', 'started_ids', 'stopped_ids')},
            **{key: [] for key in ('discovery_errors', 'failures', 'errors', 'expected_failures', 'unexpected_successes')},
            'skipped': self.skips,
        }
        self.receipt = {
            'schema_version': 2,
            'producer_job': 'regression',
            'shard': 'desktop',
            'completed': True,
            'successful': True,
            'returncode': 0,
            'validation_error': None,
            'started_at': (self.now - timedelta(minutes=29)).isoformat(),
            'completed_at': self.now.isoformat(),
            'context_before': copy.deepcopy(self.current),
            'context_after': copy.deepcopy(self.current),
            'files': {},
        }
        (self.root / 'regression.log').write_bytes(b'actual bounded test fixture log\n')
        self.store()

    def store(self):
        (self.root / 'tests.json').write_text(json.dumps(self.manifest), encoding='utf-8')
        self.receipt['files'] = {name: sha256((self.root / name).read_bytes()).hexdigest() for name in ('tests.json', 'regression.log')}
        (self.root / 'receipt.json').write_text(json.dumps(self.receipt), encoding='utf-8')

    def validate(self):
        return MODULE['validate'](self.root, self.current, self.ids, self.skips, self.shard, self.entry, now=self.now)

    def test_complete_real_bytes_and_full_order_are_accepted(self):
        self.assertEqual(self.validate(), self.receipt)

    def test_all_run_attempt_workflow_and_commit_mismatches_are_rejected(self):
        for key in self.current['ci']:
            with self.subTest(key=key):
                saved = copy.deepcopy(self.receipt)
                for phase in ('context_before', 'context_after'):
                    self.receipt[phase]['ci'][key] += '-different'
                self.store()
                with self.assertRaises(ValueError):
                    self.validate()
                self.receipt = saved

    def test_source_sqlite_lock_and_dependency_mismatch_are_rejected(self):
        for replacement in (
            {'source_inputs': {}},
            {'runtime': {'python': '3.13.15'}},
            {'runtime': {'sqlite': {'library_sha256': '0' * 64}}},
            {'runtime': {'dependency_lock_sha256': '0' * 64}},
            {'runtime': {'locked_dependencies': {}}},
        ):
            with self.subTest(replacement=replacement):
                saved = copy.deepcopy(self.receipt)
                self.receipt['context_after'].update(replacement)
                self.store()
                with self.assertRaises(ValueError):
                    self.validate()
                self.receipt = saved

    def test_missing_duplicate_reordered_and_fixture_blocked_cases_cannot_pass(self):
        for key in ('discovered_ids', 'selected_ids', 'started_ids', 'stopped_ids'):
            for value in ([], self.ids[:-1], [self.ids[0], self.ids[0], self.ids[2]], list(reversed(self.ids))):
                with self.subTest(key=key, value=value):
                    saved = copy.deepcopy(self.manifest)
                    self.manifest[key] = value
                    self.store()  # Rehash bytes so the semantic validator must reject.
                    with self.assertRaises(ValueError):
                        self.validate()
                    self.manifest = saved

    def test_failures_errors_discovery_fixture_and_expected_failure_are_rejected(self):
        for key in ('discovery_errors', 'failures', 'errors', 'expected_failures', 'unexpected_successes'):
            with self.subTest(key=key):
                self.manifest[key] = ['setUpClass (test_a.First)']
                self.store()
                with self.assertRaises(ValueError):
                    self.validate()
                self.manifest[key] = []

    def test_empty_success_false_counts_nonfull_suite_and_false_completion_rejected(self):
        for key, value in (
            ('run_completed', False),
            ('successful', False),
            ('tests_run', 0),
            ('tests_run', True),
            ('group', 'all'),
            ('group', 'research'),
            ('core_shard', 'paper'),
            ('core_shard', None),
            ('workers', 2),
            ('shard_identity_error', 'Source or local runtime identity changed during tests'),
            ('platform', 'linux'),
            ('python', '3.13.15'),
        ):
            with self.subTest(key=key):
                saved = copy.deepcopy(self.manifest)
                self.manifest[key] = value
                self.store()
                with self.assertRaises(ValueError):
                    self.validate()
                self.manifest = saved

    def test_unknown_omitted_or_changed_skip_is_rejected(self):
        for value in ([], [{'id': self.ids[0], 'reason': 'New skip'}], [{'id': self.ids[1], 'reason': 'Changed reason'}], self.skips * 2):
            with self.subTest(value=value):
                self.manifest['skipped'] = value
                self.store()
                with self.assertRaises(ValueError):
                    self.validate()

    def test_failed_producer_or_runner_never_authorizes_freeze(self):
        for key, value in (
            ('schema_version', True),
            ('schema_version', 1),
            ('shard', 'paper'),
            ('shard', None),
            ('producer_job', 'build'),
            ('successful', False),
            ('completed', False),
            ('returncode', 1),
            ('returncode', True),
            ('validation_error', 'fixture failure'),
        ):
            with self.subTest(key=key):
                saved = copy.deepcopy(self.receipt)
                self.receipt[key] = value
                self.store()
                with self.assertRaises(ValueError):
                    self.validate()
                self.receipt = saved

    def test_stale_future_naive_reversed_and_overlong_evidence_rejected(self):
        for started, completed in (
            (self.now - timedelta(hours=3, minutes=29), self.now - timedelta(hours=3)),
            (self.now, self.now + timedelta(minutes=2)),
            (self.now.replace(tzinfo=None), self.now.replace(tzinfo=None)),
            (self.now, self.now - timedelta(seconds=1)),
            (self.now - timedelta(seconds=2101), self.now),
        ):
            with self.subTest(started=started, completed=completed):
                self.receipt.update(started_at=started.isoformat(), completed_at=completed.isoformat())
                self.store()
                with self.assertRaises(ValueError):
                    self.validate()

    def test_tampered_or_missing_log_and_manifest_and_duplicate_json_refused(self):
        for name in ('regression.log', 'tests.json'):
            original = (self.root / name).read_bytes()
            with self.subTest(name=name):
                (self.root / name).write_bytes(original + b'changed')
                with self.assertRaises(ValueError):
                    self.validate()
                (self.root / name).unlink()
                with self.assertRaises(ValueError):
                    self.validate()
                (self.root / name).write_bytes(original)
        (self.root / 'receipt.json').write_text('{"successful":true,"successful":true}')
        with self.assertRaises(ValueError):
            self.validate()

    def test_research_shard_accepts_owned_worker_order_and_requires_two_cleaned_workers(self):
        self.shard = 'research'
        self.entry = {'group': 'research', 'selected': list(self.ids), 'executed': [self.ids[2], self.ids[0], self.ids[1]]}
        self.manifest.pop('core_shard')
        self.manifest.update(group='research', workers=2, cleanup_confirmed=True, started_ids=self.entry['executed'], stopped_ids=self.entry['executed'])
        self.receipt['shard'] = 'research'
        self.store()
        self.assertEqual(self.validate(), self.receipt)
        for key, value in (
            ('workers', 1),
            ('workers', None),
            ('workers', True),
            ('cleanup_confirmed', False),
            ('core_shard', 'desktop'),
            ('started_ids', list(self.ids)),
            ('stopped_ids', list(self.ids)),
            ('selected_ids', self.entry['executed']),
        ):
            with self.subTest(key=key, value=value):
                saved = copy.deepcopy(self.manifest)
                self.manifest[key] = value
                self.store()
                with self.assertRaises(ValueError):
                    self.validate()
                self.manifest = saved

    def test_skips_are_expected_in_executed_order_of_the_shard_only(self):
        self.entry = {'group': 'core', 'selected': [self.ids[0], self.ids[2]], 'executed': [self.ids[0], self.ids[2]]}
        self.manifest.update(selected_ids=self.entry['selected'], started_ids=self.entry['executed'], stopped_ids=self.entry['executed'], tests_run=2)
        for skipped, accepted in (([], True), (self.skips, False)):
            with self.subTest(skipped=skipped):
                self.manifest['skipped'] = skipped
                self.store()
                if accepted:
                    self.assertEqual(self.validate(), self.receipt)
                else:
                    with self.assertRaises(ValueError):
                        self.validate()

    def test_producer_executes_exact_shard_runner_and_records_failure_honestly(self):
        expected = {
            'desktop': ['--group', 'core', '--core-shard', 'desktop'],
            'rehearsal': ['--group', 'core', '--core-shard', 'rehearsal'],
            'rehearsal-daily': ['--group', 'core', '--core-shard', 'rehearsal-daily'],
            'full-day': ['--group', 'core', '--core-shard', 'full-day'],
            'full-day-by-hand': ['--group', 'core', '--core-shard', 'full-day-by-hand'],
            'full-day-matrix': ['--group', 'core', '--core-shard', 'full-day-matrix'],
            'close-review': ['--group', 'core', '--core-shard', 'close-review'],
            'market-review': ['--group', 'core', '--core-shard', 'market-review'],
            'research': ['--group', 'research', '--workers', '2'],
        }
        plan = {name: dict(self.entry) for name in MODULE['SHARDS']}
        plan['research'] = dict(self.entry, group='research')
        for shard, arguments in expected.items():
            for exit_code in (0, 1):
                with self.subTest(shard=shard, exit_code=exit_code):
                    folder = self.root / ('producer-' + shard + '-' + str(exit_code))

                    def execute(command, **options):
                        self.assertEqual(command[3:-2], ['tools/run_test_group.py'] + arguments)
                        self.assertEqual(command[-2], '--manifest')
                        target = Path(command[-1])
                        target.write_text(json.dumps(self.manifest), encoding='utf-8')
                        options['stdout'].write(b'actual injected runner output\n')
                        return SimpleNamespace(returncode=exit_code)

                    with (
                        patch.dict(GLOBALS, context=lambda job: copy.deepcopy(self.current), discover=lambda: (self.ids, self.skips, plan)),
                        patch.object(GLOBALS['subprocess'], 'run', side_effect=execute),
                    ):
                        status = MODULE['run'](folder, shard)
                    proof = MODULE['document'](folder / 'receipt.json')
                    self.assertEqual(proof['shard'], shard)
                    # The injected manifest is the desktop shard's: the research producer must reject it.
                    self.assertEqual(proof['successful'], exit_code == 0 and shard == 'desktop')
                    self.assertEqual(status, 0 if proof['successful'] else 1)
                    self.assertEqual(proof['returncode'], exit_code)
        with self.assertRaises(ValueError):
            MODULE['run'](self.root / 'unknown', 'all')
        self.assertFalse((self.root / 'unknown').exists())


class ShardedEvidenceFolderTests(unittest.TestCase):
    """The build consumes exactly one proof per shard of this run/attempt/head and full coverage."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve() / 'proof'
        self.root.mkdir()
        self.ci = {'GITHUB_RUN_ID': '12', 'GITHUB_RUN_ATTEMPT': '2', 'GITHUB_SHA': 'a' * 40}
        self.current = {'ci': self.ci}
        self.ids = ['test_' + name + '.Case.test_one' for name in MODULE['SHARDS']]
        self.plan = {name: {'group': 'core', 'selected': [test], 'executed': [test]} for name, test in zip(MODULE['SHARDS'], self.ids)}
        self.seen = []
        for shard in MODULE['SHARDS']:
            (self.root / MODULE['artifact_name'](self.ci, shard)).mkdir()

    def validate_all(self):
        def one(directory, current, ids, skips, shard, entry, *, now=None):
            self.assertEqual(directory.name, MODULE['artifact_name'](self.ci, shard))
            self.seen.append((shard, entry['selected']))
            return {'shard': shard}

        with patch.dict(GLOBALS, validate=one):
            return MODULE['validate_all'](self.root, self.current, self.ids, [], self.plan)

    def test_every_shard_of_this_run_attempt_and_head_is_validated(self):
        self.assertEqual(list(self.validate_all()), list(MODULE['SHARDS']))
        self.assertEqual(self.seen, [(shard, self.plan[shard]['selected']) for shard in MODULE['SHARDS']])
        self.assertEqual(MODULE['artifact_name'](self.ci, 'paper'), 'desktop-full-regression-12-2-' + 'a' * 40 + '-paper')

    def test_missing_extra_or_other_attempt_shard_folders_are_rejected(self):
        name = MODULE['artifact_name'](self.ci, 'research')
        (self.root / name).rmdir()
        with self.assertRaises(ValueError):
            self.validate_all()
        (self.root / name.replace('-12-2-', '-12-1-')).mkdir()
        with self.assertRaises(ValueError):
            self.validate_all()
        (self.root / name).mkdir()
        with self.assertRaises(ValueError):
            self.validate_all()
        self.assertEqual(self.seen, [])

    def test_plan_must_cover_full_discovery_exactly_once_in_shard_order(self):
        for change in (
            lambda plan: plan['paper'].update(selected=[], executed=[]),
            lambda plan: plan['paper'].update(selected=[self.ids[0]], executed=[self.ids[0]]),
            lambda plan: plan['paper'].update(selected=self.ids[1:3], executed=self.ids[1:3]),
            lambda plan: plan['paper'].update(executed=[self.ids[0]]),
            lambda plan: plan.pop('research'),
            lambda plan: plan.update(extra=plan.pop('desktop')),
        ):
            with self.subTest(change=change):
                saved = copy.deepcopy(self.plan)
                change(self.plan)
                with self.assertRaises(ValueError):
                    self.validate_all()
                self.plan = saved
        self.assertEqual(self.seen, [])

    def test_discovery_plan_uses_core_shards_and_owned_worker_execution_order(self):
        class Case(unittest.TestCase):
            def test_one(self):
                pass

        names = {name: 'test_' + name for name in ('a', 'b', 'c', 'd', 'e', 'f', 'g', 'h', 'i', 'j', 'k', 'l', 'r1', 'r2')}
        suite = unittest.TestSuite([type('Case', (Case,), {'__module__': module})('test_one') for module in names.values()])
        ids = [case.id() for case in suite]
        core = {shard: [ids[index]] for index, shard in enumerate(MODULE['SHARDS'][:11])}
        core['remaining'] = [ids[2], ids[11]]
        research = unittest.TestSuite(list(suite)[12:])
        import tools.run_test_group as runner

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            (root / 'packaging').mkdir()
            (root / 'packaging/desktop_regression_skips.json').write_text('{"schema_version":1,"skips":{}}')
            with (
                patch.dict(GLOBALS, ROOT=root),
                patch.object(unittest.TestLoader, 'discover', return_value=suite),
                patch.object(runner, 'partition', return_value={'all': suite, 'core': unittest.TestSuite(), 'research': research}),
                patch.object(runner, 'core_shard_assignments', return_value=core),
                patch.object(runner, 'worker_assignments', return_value=[[ids[13]], [ids[12]]]),
            ):
                found, skips, plan = MODULE['discover']()
        self.assertEqual(found, ids)
        self.assertEqual(skips, [])
        self.assertEqual(plan['research'], {'group': 'research', 'selected': ids[12:], 'executed': [ids[13], ids[12]]})
        self.assertEqual(plan['remaining'], {'group': 'core', 'selected': [ids[2], ids[11]], 'executed': [ids[2], ids[11]]})

    def test_new_v10_shards_enforce_missing_extra_order_identity_and_forged_digest(self):
        now = datetime.now(timezone.utc)
        for shard in ('rehearsal-daily', 'full-day-by-hand', 'full-day-matrix', 'close-review', 'market-review'):
            with self.subTest(missing_folder=shard):
                folder = self.root / MODULE['artifact_name'](self.ci, shard)
                folder.rmdir()
                with self.assertRaises(ValueError):
                    self.validate_all()
                folder.mkdir()
            with self.subTest(validate_new_shard=shard), tempfile.TemporaryDirectory() as tmp:
                proof_dir = Path(tmp).resolve()
                ids = ['test_override.Case.test_a', 'test_override.Case.test_b']
                entry = {'group': 'core', 'selected': list(ids), 'executed': list(ids)}
                current = {
                    'ci': {
                        'GITHUB_SHA': 'a' * 40,
                        'GITHUB_RUN_ID': '12',
                        'GITHUB_RUN_ATTEMPT': '2',
                        'GITHUB_REPOSITORY': 'owner/repo',
                        'GITHUB_WORKFLOW_REF': 'owner/repo/.github/workflows/windows-desktop.yml@refs/heads/main',
                        'GITHUB_EVENT_NAME': 'push',
                    },
                    'runtime': {'python': '3.13.16'},
                    'source_inputs': {'tools/run_test_group.py': 'd' * 64},
                }
                base_manifest = {
                    'head_sha': 'a' * 40,
                    'python': '3.13.16',
                    'platform': 'win32',
                    'group': 'core',
                    'core_shard': shard,
                    'run_completed': True,
                    'successful': True,
                    'tests_run': 2,
                    'discovered_ids': list(ids),
                    'selected_ids': list(ids),
                    'started_ids': list(ids),
                    'stopped_ids': list(ids),
                    'discovery_errors': [],
                    'failures': [],
                    'errors': [],
                    'expected_failures': [],
                    'unexpected_successes': [],
                    'skipped': [],
                }
                base_receipt = {
                    'schema_version': 2,
                    'producer_job': 'regression',
                    'shard': shard,
                    'completed': True,
                    'successful': True,
                    'returncode': 0,
                    'validation_error': None,
                    'started_at': (now - timedelta(minutes=5)).isoformat(),
                    'completed_at': now.isoformat(),
                    'context_before': copy.deepcopy(current),
                    'context_after': copy.deepcopy(current),
                    'files': {},
                }
                (proof_dir / 'regression.log').write_bytes(b'shard log\n')

                def write_case(manifest, receipt, *, tamper_digest=False):
                    (proof_dir / 'tests.json').write_text(json.dumps(manifest), encoding='utf-8')
                    files = {name: sha256((proof_dir / name).read_bytes()).hexdigest() for name in ('tests.json', 'regression.log')}
                    if tamper_digest:
                        files['tests.json'] = '0' * 64
                    receipt['files'] = files
                    (proof_dir / 'receipt.json').write_text(json.dumps(receipt), encoding='utf-8')

                write_case(base_manifest, copy.deepcopy(base_receipt))
                self.assertEqual(MODULE['validate'](proof_dir, current, ids, [], shard, entry, now=now)['shard'], shard)

                for mode in ('reordered', 'wrong-sha', 'wrong-run', 'wrong-attempt', 'wrong-producer', 'wrong-shard', 'forged-digest', 'unknown-skip'):
                    manifest = copy.deepcopy(base_manifest)
                    receipt = copy.deepcopy(base_receipt)
                    tamper = False
                    if mode == 'reordered':
                        manifest['started_ids'] = list(reversed(ids))
                    elif mode == 'wrong-sha':
                        receipt['context_before']['ci']['GITHUB_SHA'] = 'b' * 40
                        receipt['context_after']['ci']['GITHUB_SHA'] = 'b' * 40
                    elif mode == 'wrong-run':
                        receipt['context_before']['ci']['GITHUB_RUN_ID'] = '99'
                        receipt['context_after']['ci']['GITHUB_RUN_ID'] = '99'
                    elif mode == 'wrong-attempt':
                        receipt['context_before']['ci']['GITHUB_RUN_ATTEMPT'] = '1'
                        receipt['context_after']['ci']['GITHUB_RUN_ATTEMPT'] = '1'
                    elif mode == 'wrong-producer':
                        receipt['producer_job'] = 'build'
                    elif mode == 'wrong-shard':
                        manifest['core_shard'] = 'rehearsal' if shard == 'rehearsal-daily' else 'full-day'
                    elif mode == 'forged-digest':
                        tamper = True
                    else:
                        manifest['skipped'] = [{'id': ids[0], 'reason': 'unreviewed skip'}]
                    write_case(manifest, receipt, tamper_digest=tamper)
                    with self.subTest(shard=shard, mode=mode), self.assertRaises(ValueError):
                        MODULE['validate'](proof_dir, current, ids, [], shard, entry, now=now)

    def test_verification_refuses_a_single_shard_and_producer_requires_one(self):
        with tempfile.TemporaryDirectory() as folder:
            for argv in (
                ['verify', '--directory', folder, '--output', folder + '/out.json', '--shard', 'desktop'],
                ['run', '--directory', folder + '/fresh'],
                ['run', '--directory', folder + '/fresh', '--shard', 'all'],
            ):
                with self.subTest(argv=argv), patch('sys.stderr'), self.assertRaises(SystemExit):
                    MODULE['main'](argv)
            self.assertFalse((Path(folder) / 'fresh').exists())

    def write_proofs(self):
        receipts = {}
        for shard in MODULE['SHARDS']:
            folder = self.root / MODULE['artifact_name'](self.ci, shard)
            (folder / 'tests.json').write_text('{"shard": "' + shard + '"}', encoding='utf-8')
            (folder / 'regression.log').write_bytes(b'log ' + shard.encode())
            (folder / 'receipt.json').write_text('{"receipt": "' + shard + '"}', encoding='utf-8')
            receipts[shard] = {'files': {name: sha256((folder / name).read_bytes()).hexdigest() for name in ('tests.json', 'regression.log')}}
        return receipts

    def test_retained_evidence_has_unique_release_asset_names_and_exact_bytes(self):
        receipts = self.write_proofs()
        retained = self.root.parent / 'retained'
        shards = MODULE['retain'](self.root, self.current, receipts, self.plan, retained)
        names = sorted(path.name for path in retained.rglob('*') if path.is_file())
        self.assertEqual(names, sorted(shard + '-' + name for shard in MODULE['SHARDS'] for name in MODULE['FILES']))
        self.assertEqual(len(names), len(set(names)))
        self.assertFalse(any(path.is_dir() for path in retained.iterdir()))
        for shard in MODULE['SHARDS']:
            source = self.root / MODULE['artifact_name'](self.ci, shard)
            for name in MODULE['FILES']:
                self.assertEqual((retained / (shard + '-' + name)).read_bytes(), (source / name).read_bytes())
            self.assertEqual(shards[shard]['producer_receipt_sha256'], sha256((source / 'receipt.json').read_bytes()).hexdigest())
            self.assertEqual(shards[shard]['tests_run'], 1)

    def test_retention_refuses_bytes_that_differ_from_the_verified_receipt(self):
        receipts = self.write_proofs()
        receipts['paper']['files']['regression.log'] = '0' * 64
        with self.assertRaises(ValueError):
            MODULE['retain'](self.root, self.current, receipts, self.plan, self.root.parent / 'retained')

    def test_shards_are_exactly_the_offline_windows_core_shards_plus_research(self):
        from tools.run_test_group import CORE_SHARDS

        self.assertEqual(MODULE['SHARDS'], tuple(CORE_SHARDS) + ('research',))


class RegressionWorkflowBoundaryTests(unittest.TestCase):
    def test_context_requires_exact_clean_head_and_full_history_baseline(self):
        ci = {'GITHUB_SHA': 'a' * 40}
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            (root / 'one.py').write_bytes(b'# exact source bytes\n')

            def git(command, **options):
                if command[1:3] == ['rev-parse', 'HEAD']:
                    return ci['GITHUB_SHA']
                if command[1] == 'status':
                    return ''
                return b'one.py\0'

            with (
                patch.dict(GLOBALS, ROOT=root, ci_identity=lambda job: ci, runtime_identity=lambda: {'test': 'synthetic runtime identity'}),
                patch.object(GLOBALS['subprocess'], 'check_output', side_effect=git),
                patch.object(GLOBALS['subprocess'], 'run') as baseline,
            ):
                value = MODULE['context']('build')
                self.assertEqual(value['source_inputs'], {'one.py': sha256((root / 'one.py').read_bytes()).hexdigest()})
                self.assertEqual(baseline.call_args.args[0], ['git', 'cat-file', '-e', '4095c3e9fdd2e91f1423d6d1bf76466834cdb417^{commit}'])
                baseline.side_effect = GLOBALS['subprocess'].CalledProcessError(1, 'git cat-file')
                with self.assertRaises(GLOBALS['subprocess'].CalledProcessError):
                    MODULE['context']('build')
            with patch.dict(GLOBALS, ci_identity=lambda job: ci), patch.object(GLOBALS['subprocess'], 'check_output', side_effect=['a' * 40, ' M changed.py']):
                with self.assertRaises(ValueError):
                    MODULE['context']('build')

    def test_ci_identity_rejects_local_wrong_job_missing_run_and_other_workflow(self):
        env = {
            'GITHUB_ACTIONS': 'true',
            'GITHUB_JOB': 'build',
            'GITHUB_SHA': 'a' * 40,
            'GITHUB_REPOSITORY': 'owner/repo',
            'GITHUB_RUN_ID': '12',
            'GITHUB_RUN_ATTEMPT': '1',
            'GITHUB_WORKFLOW_REF': 'owner/repo/.github/workflows/windows-desktop.yml@refs/heads/main',
            'GITHUB_EVENT_NAME': 'push',
        }
        self.assertEqual(MODULE['ci_identity']('build', env)['GITHUB_SHA'], 'a' * 40)
        for key, value in (
            ('GITHUB_ACTIONS', 'false'),
            ('GITHUB_JOB', 'quality'),
            ('GITHUB_RUN_ID', ''),
            ('GITHUB_RUN_ATTEMPT', '0'),
            ('GITHUB_WORKFLOW_REF', 'owner/repo/.github/workflows/other.yml@main'),
            ('GITHUB_SHA', 'unknown'),
        ):
            with self.subTest(key=key):
                with self.assertRaises(ValueError):
                    MODULE['ci_identity']('build', dict(env, **{key: value}))

    def test_declared_skip_not_in_reviewed_policy_fails_independent_discovery(self):
        class UnknownSkip(unittest.TestCase):
            @unittest.skip('Unreviewed platform escape')
            def test_unknown(self):
                pass

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            (root / 'packaging').mkdir()
            (root / 'packaging/desktop_regression_skips.json').write_text('{"schema_version":1,"skips":{}}')
            with patch.dict(GLOBALS, ROOT=root), patch.object(unittest.TestLoader, 'discover', return_value=unittest.TestSuite([UnknownSkip('test_unknown')])):
                with self.assertRaises(ValueError):
                    MODULE['discover']()

    def test_default_local_regression_and_both_35_minute_jobs_remain_enforced(self):
        workflow = (ROOT / '.github/workflows/windows-desktop.yml').read_text()
        regression = workflow.split('  regression:', 1)[1].split('  build:', 1)[0]
        build = workflow.split('  build:', 1)[1].split('  release:', 1)[0]
        self.assertIn('timeout-minutes: 35', regression)
        self.assertIn('timeout-minutes: 35', build)
        self.assertIn('fetch-depth: 0', regression)
        self.assertIn('fetch-depth: 0', build)
        self.assertIn('needs: [quality, regression]', build)
        exact = 'desktop-full-regression-${{ github.run_id }}-${{ github.run_attempt }}-${{ github.sha }}'
        self.assertIn('name: ' + exact + '-${{ matrix.shard }}\n', regression)
        self.assertIn('pattern: ' + exact + '-*\n', build)
        self.assertIn('merge-multiple: false', build)
        self.assertIn('fail-fast: false', regression)
        self.assertIn('shard: [' + ', '.join(MODULE['SHARDS']) + ']\n', regression)
        self.assertIn('-RegressionOnly -RegressionShard ${{ matrix.shard }}\n', regression)
        script = (ROOT / 'packaging/build.ps1').read_text()
        self.assertIn('--shard $RegressionShard', script)
        self.assertIn("throw 'The regression producer runs exactly one named shard'", script)
        self.assertIn('& $python -m unittest discover -s tests -v', script)
        self.assertLess(script.index('desktop_regression.py verify'), script.index('-m PyInstaller'))
        self.assertIn('Regression producer and receipt consumer are separate phases', script)
