"""PR 8 acceptance tests for L11: newest 100 saved research campaigns, active preservation and corrupt tolerance."""

from contextlib import ExitStack, closing
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication

from desktop_app.bootstrap import create_operation_ports, create_ui_services
from desktop_app.research_bootstrap import create_job_manager
from desktop_app.shell.window import MainWindow
from quantlab.core import canonical_json, content_hash, to_dict
from quantlab.reporting import write_json
from quantlab.research_core.adapters.settings_store import SettingsStore
from quantlab.research_core.adapters.workspace_store import AppPaths
from quantlab.strategies import builtin_strategies
from tests.test_t9_onboarding import sandbox_ui


def _hex_folder(prefix: str, index: int) -> str:
    return f'{prefix}{index:062x}'


def _write_campaign(root: Path, folder_name: str, *, mtime: int, sequence: int = 1, with_journal: bool = False) -> tuple[Path, dict]:
    spec = builtin_strategies()[0]
    strategy_hash = content_hash(spec)
    binding = {'config': {'ranking': {'minimum': '0', 'min_trades': 1}}, 'folder': folder_name}
    campaign_id = content_hash(binding)
    selected = [{'strategy_hash': strategy_hash}]
    attempt_id = f'att-{folder_name[:8]}'
    payload = {
        'campaign_id': campaign_id,
        'status': 'completed',
        'binding': binding,
        'selected': selected,
        'selection_hash': content_hash(selected),
        'source_manifest': {'source_type': 'synthetic', 'data_hash': '0' * 64},
        'attempts': [
            {
                'attempt_id': attempt_id,
                'family': spec.family,
                'sequence': sequence,
                'status': 'evaluated',
                'strategy_hash': strategy_hash,
                'spec': to_dict(spec),
            }
        ],
        'evaluations': {
            'oos': [{'status': 'evaluated', 'strategy_hash': strategy_hash, 'metrics': {'net_pnl': '100', 'trade_count': 5}}],
            'holdout': [{'status': 'evaluated', 'strategy_hash': strategy_hash, 'metrics': {'net_pnl': '80', 'trade_count': 4}}],
        },
    }
    path = root / 'campaigns' / folder_name / 'campaign.json'
    write_json(path, payload)
    if with_journal:
        journal = path.with_name('campaign.sqlite3')
        with closing(sqlite3.connect(journal)) as db:
            db.execute('CREATE TABLE state (id INTEGER PRIMARY KEY, payload TEXT)')
            db.execute('INSERT INTO state (id, payload) VALUES (1, ?)', (canonical_json(payload),))
            db.commit()
        os.utime(journal, (mtime, mtime))
    os.utime(path, (mtime, mtime))
    os.utime(path.parent, (mtime, mtime))
    reference = {'campaign_folder': folder_name, 'attempt_id': attempt_id, 'strategy_hash': strategy_hash}
    return path, reference


class ReviewPr8L11Tests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(patch('socket.socket', side_effect=AssertionError('network forbidden')))
        self.stack.enter_context(sandbox_ui())

    def _window(self):
        folder = Path(self.stack.enter_context(tempfile.TemporaryDirectory(prefix='pr8-l11-')))
        paths = AppPaths(folder / 'workspace').ensure()
        jobs = create_job_manager(paths)
        window = MainWindow(paths, jobs, SettingsStore(paths.state / 'settings.json'), services=create_ui_services(create_operation_ports()))
        for timer in window.findChildren(QTimer):
            timer.stop()
        self.addCleanup(self._cleanup, window, jobs)
        return window, paths

    def _cleanup(self, window, jobs):
        for timer in window.findChildren(QTimer):
            timer.stop()
        window.close()
        window.deleteLater()
        jobs.close()
        self.app.processEvents()

    def _listed_folders(self, window) -> list[str]:
        return [window.candidate_choice.itemData(i)['campaign_folder'] for i in range(window.candidate_choice.count())]

    def test_l11_1_120_campaigns_lists_newest_100_and_notes_20_older(self):
        window, paths = self._window()
        base = 1_700_000_000
        # Alphabetically earliest hex folders are the OLDEST; alphabetically last hex folders are the NEWEST.
        for i in range(100):
            _write_campaign(paths.state, _hex_folder('00', i), mtime=base + i * 10)
        for i in range(20):
            _write_campaign(paths.state, _hex_folder('ff', i), mtime=base + 10_000 + i * 10)

        window.refresh_views()
        self.app.processEvents()

        folders = self._listed_folders(window)
        self.assertEqual(len(folders), 100)
        expected_newest = [_hex_folder('ff', i) for i in range(19, -1, -1)]
        self.assertEqual(folders[:20], expected_newest)
        for i in range(20):
            self.assertNotIn(_hex_folder('00', i), folders)

        notice = getattr(window.strategy_page, 'history_notice', None)
        self.assertIsNotNone(notice)
        self.assertFalse(notice.isHidden())
        self.assertIn('20', notice.text())

    def test_analysis_files_do_not_count_as_campaigns(self):
        window, paths = self._window()
        for i in range(120):
            stamp = 1700000000 + i
            path, _ = _write_campaign(paths.state, _hex_folder('00', i), mtime=stamp)
            analysis = path.with_name('analysis.json')
            write_json(analysis, {'kind': 'analysis'})
            os.utime(analysis, (stamp, stamp))
        window.refresh_views()
        self.assertEqual(len(self._listed_folders(window)), 100)
        self.assertEqual(self._listed_folders(window)[-1], _hex_folder('00', 20))
        self.assertIn('20', window.strategy_page.history_notice.text())

    def test_l11_2_active_candidate_at_rank_110_stays_listed_and_selected(self):
        window, paths = self._window()
        base = 1_700_000_000
        refs = {}
        # 120 campaigns ordered by mtime: idx 0 is oldest (rank 120), idx 10 is rank 110, idx 119 is rank 1 (newest).
        # Make rank 110 start with 'ff' so alphabetical sort also excludes it on the unchanged product.
        for i in range(120):
            folder_name = _hex_folder('ff', i) if i == 10 else _hex_folder('00', i)
            _, ref = _write_campaign(paths.state, folder_name, mtime=base + i * 10, with_journal=(i == 10))
            refs[i] = ref

        rank_110_ref = refs[10]  # 110th newest (outside top 100)
        write_json(paths.state / 'active_candidate.json', rank_110_ref)

        window.refresh_views()
        self.app.processEvents()

        folders = self._listed_folders(window)
        self.assertIn(rank_110_ref['campaign_folder'], folders)
        self.assertEqual(window.active_candidate, rank_110_ref)
        self.assertEqual(window.candidate_choice.currentData(), rank_110_ref)

        # Subsequent refresh keeps rank-110 active candidate listed and selected.
        window.refresh_views()
        self.app.processEvents()
        self.assertIn(rank_110_ref['campaign_folder'], self._listed_folders(window))
        self.assertEqual(window.candidate_choice.currentData(), rank_110_ref)

    def test_l11_3_one_corrupt_file_keeps_other_99_and_marks_corrupt(self):
        window, paths = self._window()
        base = 1_700_000_000
        corrupt_folder = _hex_folder('aa', 95)
        for i in range(100):
            if i == 95:
                bad = paths.state / 'campaigns' / corrupt_folder / 'campaign.json'
                bad.parent.mkdir(parents=True, exist_ok=True)
                bad.write_text('{corrupt json', encoding='utf-8')
                os.utime(bad, (base + i * 10, base + i * 10))
                os.utime(bad.parent, (base + i * 10, base + i * 10))
            else:
                _write_campaign(paths.state, _hex_folder('aa', i), mtime=base + i * 10)

        window.refresh_views()
        self.app.processEvents()

        folders = self._listed_folders(window)
        self.assertEqual(len(folders), 99)
        self.assertNotIn(corrupt_folder, folders)
        # History table keeps all 99 valid rows plus a marked unreadable row.
        self.assertEqual(window.history_table.rowCount(), 100)
        notice = getattr(window.strategy_page, 'history_notice', None)
        self.assertIsNotNone(notice)
        self.assertFalse(notice.isHidden())
        self.assertIn('1', notice.text())

    def test_listed_campaign_includes_all_json_files_in_history(self):
        window, paths = self._window()
        path, _ = _write_campaign(paths.state, _hex_folder('bb', 0), mtime=1700000000)
        write_json(path.with_name('analysis.json'), {'kind': 'analysis'})
        write_json(path.with_name('notes.json'), {'kind': 'notes'})
        window.refresh_views()
        entries = json.loads(window.history.toPlainText())
        self.assertCountEqual([Path(e['file']).name for e in entries], ['campaign.json', 'analysis.json', 'notes.json'])
        self.assertEqual(window.candidate_choice.count(), 1)

    def test_l11_4_fewer_than_100_campaigns_matches_previous_behavior(self):
        window, paths = self._window()
        base = 1_700_000_000
        for i in range(5):
            _write_campaign(paths.state, _hex_folder('bb', i), mtime=base + i * 10)

        window.refresh_views()
        self.app.processEvents()

        self.assertEqual(window.candidate_choice.count(), 5)
        self.assertEqual(window.history_table.rowCount(), 5)
        self.assertEqual(window.evaluation_table.rowCount(), 10)
        notice = getattr(window.strategy_page, 'history_notice', None)
        if notice is not None:
            self.assertTrue(notice.isHidden())


if __name__ == '__main__':
    unittest.main()
