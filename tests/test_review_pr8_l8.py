"""PR 8 acceptance tests for L8: same-version payload cleanup, shortcut protection and UI summary."""

from contextlib import ExitStack
import os
from pathlib import Path
import shutil
import struct
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from PySide6.QtWidgets import QApplication, QMessageBox

from desktop_app.features.settings.maintenance import MaintenancePanel
from desktop_app.strings.catalog import ui_text
from quantlab import __version__
from quantlab.payload_cleanup import execute_payload_cleanup, plan_payload_cleanup, read_shortcut_target
from tests.test_t9_onboarding import sandbox_ui

ROOT = Path(__file__).resolve().parents[1]
_LNK_CLSID = bytes.fromhex('0114020000000000c000000000000046')


def _build_lnk(target: str, *, unicode_info: bool = False) -> bytes:
    """Build a minimal valid MS-SHLLINK (.lnk) binary pointing to ``target``."""
    flags = 0x00000002  # HasLinkInfo
    if unicode_info:
        flags |= 0x00000080  # IsUnicode
    header = struct.pack('<I16sI', 76, _LNK_CLSID, flags) + b'\x00' * 52
    vol_id = struct.pack('<IIII', 17, 3, 0, 16) + b'\x00'
    if unicode_info:
        link_info_header_size = 36
        ansi_bytes = target.encode('ascii', 'replace') + b'\x00'
        ansi_suffix = b'\x00'
        uni_bytes = target.encode('utf-16le') + b'\x00\x00'
        uni_suffix = b'\x00\x00'
        vol_offset = link_info_header_size
        ansi_offset = vol_offset + len(vol_id)
        ansi_suffix_offset = ansi_offset + len(ansi_bytes)
        uni_offset = ansi_suffix_offset + len(ansi_suffix)
        uni_suffix_offset = uni_offset + len(uni_bytes)
        body = vol_id + ansi_bytes + ansi_suffix + uni_bytes + uni_suffix
        link_info_size = link_info_header_size + len(body)
        link_info = (
            struct.pack(
                '<IIIIIIIII',
                link_info_size,
                link_info_header_size,
                0x00000001,
                vol_offset,
                ansi_offset,
                0,
                ansi_suffix_offset,
                uni_offset,
                uni_suffix_offset,
            )
            + body
        )
    else:
        link_info_header_size = 28
        ansi_bytes = target.encode('ascii') + b'\x00'
        ansi_suffix = b'\x00'
        vol_offset = link_info_header_size
        ansi_offset = vol_offset + len(vol_id)
        ansi_suffix_offset = ansi_offset + len(ansi_bytes)
        body = vol_id + ansi_bytes + ansi_suffix
        link_info_size = link_info_header_size + len(body)
        link_info = (
            struct.pack(
                '<IIIIIII',
                link_info_size,
                link_info_header_size,
                0x00000001,
                vol_offset,
                ansi_offset,
                0,
                ansi_suffix_offset,
            )
            + body
        )
    return header + link_info + struct.pack('<I', 0)


class ReviewPr8L8Tests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(patch('socket.socket', side_effect=AssertionError('network forbidden')))
        self.stack.enter_context(sandbox_ui())

    def _temp(self) -> Path:
        return Path(self.stack.enter_context(tempfile.TemporaryDirectory(prefix='pr8-l8-'))).resolve()

    def _make_install(self, version_dir: Path, name: str, *, complete: bool = True, size: int = 2048, mtime: int = 1_700_000_000) -> Path:
        install = version_dir / name
        install.mkdir(parents=True, exist_ok=True)
        exe = install / 'MarkAuto.exe'
        exe.write_bytes(b'x' * size)
        os.utime(exe, (mtime, mtime))
        if complete:
            inv = install / 'payload-inventory.txt'
            inv.write_text('0' * 64 + '  MarkAuto.exe\r\n', encoding='ascii')
            os.utime(inv, (mtime, mtime))
        os.utime(install, (mtime, mtime))
        return install

    def test_l8_1_same_version_sixteen_installs_lists_fourteen_keeps_running_and_rollback(self):
        root = self._temp() / 'payloads'
        version_dir = root / __version__
        installs = [self._make_install(version_dir, f'is-{i:02d}', complete=(i != 3), size=4096, mtime=1_700_000_000 + i * 100) for i in range(1, 17)]
        running = installs[15]  # is-16 (newest)
        rollback = installs[14]  # is-15 (newest complete other than running)
        incomplete = installs[2]  # is-03 (missing payload-inventory.txt)
        shortcuts = (running / 'MarkAuto.exe',)

        plan = plan_payload_cleanup(root, __version__, current_install=running, shortcut_targets=shortcuts)
        self.assertEqual(plan.reason, '')
        self.assertEqual(len(plan.candidates), 14)
        self.assertNotIn(running, plan.candidates)
        self.assertNotIn(rollback, plan.candidates)
        self.assertIn(incomplete, plan.candidates)
        self.assertEqual(plan.incomplete, (incomplete,))
        expected_bytes = sum(f.stat().st_size for c in plan.candidates for f in c.rglob('*') if f.is_file())
        self.assertEqual(plan.reclaimable_bytes, expected_bytes)

        # UI confirmation dialog shows candidate count, reclaimable space and incomplete tag; default is No.
        panel = MaintenancePanel()
        self.addCleanup(panel.deleteLater)
        with (
            patch('desktop_app.features.settings.maintenance.installed_payload_root', return_value=root),
            patch('desktop_app.features.settings.maintenance.installed_current_install', return_value=running),
            patch('desktop_app.features.settings.maintenance.read_installed_shortcut_targets', return_value=shortcuts),
            patch('desktop_app.features.settings.maintenance.QMessageBox.question', return_value=QMessageBox.No) as question,
        ):
            panel.cleanup_button.click()
            self.assertEqual(question.call_args.args[-1], QMessageBox.No)
            dialog_text = question.call_args.args[2]
            self.assertIn('14', dialog_text)
            self.assertIn('KB', dialog_text)
            self.assertIn('未完成', dialog_text)
            self.assertIn('is-03', dialog_text)

        result = execute_payload_cleanup(plan, shortcut_targets=shortcuts)
        self.assertEqual(result.reason, '')
        self.assertEqual(len(result.deleted), 14)
        self.assertEqual(sorted(p.name for p in version_dir.iterdir()), ['is-15', 'is-16'])

    def test_partial_delete_cannot_replace_rollback(self):
        root = self._temp() / 'payloads'
        old, rollback, running = [self._make_install(root / __version__, f'is-{i}', mtime=1700000000 + i) for i in range(3)]
        shortcuts = (running / 'MarkAuto.exe',)

        def plan():
            return plan_payload_cleanup(root, __version__, current_install=running, shortcut_targets=shortcuts)

        (old / 'extra.dll').write_bytes(b'x')
        self.assertEqual(plan().candidates, (old,))
        with patch('quantlab.payload_cleanup.shutil.rmtree', side_effect=PermissionError('locked')):
            self.assertEqual(execute_payload_cleanup(plan()).reason, 'delete_failed')
        self.assertFalse((old / 'payload-inventory.txt').exists())
        retry = plan()
        self.assertEqual(retry.incomplete, (old,))
        self.assertEqual(execute_payload_cleanup(retry).deleted, (old,))
        self.assertTrue((rollback / 'MarkAuto.exe').exists())

    def test_each_payload_file_inspected_at_most_twice_during_execution(self):
        from quantlab import payload_cleanup

        root = self._temp() / 'payloads'
        installs = [self._make_install(root / __version__, f'is-{i:02}', mtime=1700000000 + i) for i in range(16)]
        running = installs[-1]
        plan = plan_payload_cleanup(root, __version__, current_install=running, shortcut_targets=(running / 'MarkAuto.exe',))
        with patch.object(payload_cleanup, '_inspect', wraps=payload_cleanup._inspect) as inspect:
            result = execute_payload_cleanup(plan)
        self.assertEqual(len(result.deleted), 14)
        visits = [call.args[0] for call in inspect.call_args_list if call.args[0].name == 'MarkAuto.exe']
        for candidate in plan.candidates:
            self.assertEqual(visits.count(candidate / 'MarkAuto.exe'), 2)

    def test_readable_cloud_shortcut_with_reparse_attribute(self):
        shortcut = self._temp() / 'Mark Auto.lnk'
        target = Path(r'C:\payloads\0.4.0\is-01\MarkAuto.exe')
        shortcut.write_bytes(_build_lnk(str(target)))
        info = shortcut.lstat()
        cloud_file = SimpleNamespace(st_mode=info.st_mode, st_size=info.st_size, st_file_attributes=0x400)
        with patch.object(Path, 'lstat', return_value=cloud_file):
            self.assertEqual(read_shortcut_target(shortcut), target)

    def test_invalid_shortcut_encoding_is_unreadable(self):
        shortcut = self._temp() / 'Mark Auto.lnk'
        shortcut.write_bytes(_build_lnk('X.exe').replace(b'X.exe', b'\xff.exe'))
        # Use the strict UTF-8 path because some Windows code pages accept every byte.
        with patch('quantlab.payload_cleanup.sys.platform', 'linux'), self.assertRaisesRegex(ValueError, 'shortcut_unreadable'):
            read_shortcut_target(shortcut)

    def test_l8_2_shortcut_target_install_is_also_kept(self):
        from quantlab.payload_cleanup import read_installed_shortcut_targets

        base = self._temp()
        root = base / 'payloads'
        version_dir = root / __version__
        installs = [self._make_install(version_dir, f'is-{i:02d}', complete=True, mtime=1_700_000_000 + i * 100) for i in range(1, 7)]
        running = installs[5]  # is-06
        rollback = installs[4]  # is-05
        shortcut_install = installs[1]  # is-02

        # Exercise real offline binary MS-SHLLINK parsing for both ASCII and Unicode paths.
        lnk_dir = base / 'shortcuts'
        lnk_dir.mkdir()
        start_lnk = lnk_dir / 'Mark Auto.lnk'
        desktop_lnk = lnk_dir / 'Mark Auto 多市場平台.lnk'
        start_lnk.write_bytes(_build_lnk(str(shortcut_install / 'MarkAuto.exe'), unicode_info=False))
        desktop_lnk.write_bytes(_build_lnk(str(running / 'MarkAuto.exe'), unicode_info=True))

        targets = lambda: read_installed_shortcut_targets((start_lnk, desktop_lnk))
        plan = plan_payload_cleanup(root, __version__, current_install=running, shortcut_targets=targets)
        self.assertEqual(plan.reason, '')
        self.assertNotIn(running, plan.candidates)
        self.assertNotIn(rollback, plan.candidates)
        self.assertNotIn(shortcut_install, plan.candidates)
        self.assertEqual([p.name for p in plan.candidates], ['is-01', 'is-03', 'is-04'])

        result = execute_payload_cleanup(plan, shortcut_targets=targets)
        self.assertEqual(result.reason, '')
        self.assertEqual(len(result.deleted), 3)
        self.assertEqual(sorted(p.name for p in version_dir.iterdir()), ['is-02', 'is-05', 'is-06'])

    def test_l8_3_unreadable_shortcut_link_or_bad_name_refuses_with_reason(self):
        from quantlab.payload_cleanup import read_installed_shortcut_targets

        # Case 1: unreadable / corrupt shortcut refuses with explicit reason.
        base = self._temp()
        root = base / 'payloads'
        version_dir = root / __version__
        installs = [self._make_install(version_dir, f'is-{i:02d}', mtime=1_700_000_000 + i * 100) for i in range(1, 5)]
        running = installs[-1]
        corrupt_lnk = base / 'broken.lnk'
        corrupt_lnk.write_bytes(b'NOT A VALID LNK')

        for label, provider in (
            ('none', None),
            ('empty', ()),
            ('corrupt_lnk', lambda: read_installed_shortcut_targets((corrupt_lnk,))),
            ('outside_root', (base / 'outside' / 'MarkAuto.exe',)),
        ):
            with self.subTest(shortcut_case=label):
                plan = plan_payload_cleanup(root, __version__, current_install=running, shortcut_targets=provider)
                self.assertTrue(plan.reason)
                self.assertEqual(plan.candidates, ())
                self.assertEqual(execute_payload_cleanup(plan, shortcut_targets=provider).deleted, ())

        panel = MaintenancePanel()
        self.addCleanup(panel.deleteLater)
        with (
            patch('desktop_app.features.settings.maintenance.installed_payload_root', return_value=root),
            patch('desktop_app.features.settings.maintenance.installed_current_install', return_value=running),
            patch('desktop_app.features.settings.maintenance.read_installed_shortcut_targets', side_effect=ValueError('shortcut_unreadable')),
        ):
            panel.cleanup_button.click()
            self.assertIn('捷徑', panel.status.text())

        # Case 2: reparse point / link inside install tree refuses with reason.
        shortcuts = (running / 'MarkAuto.exe',)
        original_lstat = Path.lstat

        def fake_reparse(path):
            info = original_lstat(path)
            if path == installs[0]:
                return SimpleNamespace(st_mode=info.st_mode, st_file_attributes=0x400)
            return info

        with patch.object(Path, 'lstat', fake_reparse):
            link_plan = plan_payload_cleanup(root, __version__, current_install=running, shortcut_targets=shortcuts)
        self.assertEqual(link_plan.reason, 'unsafe_link')
        self.assertEqual(link_plan.candidates, ())
        with (
            patch('desktop_app.features.settings.maintenance.installed_payload_root', return_value=root),
            patch('desktop_app.features.settings.maintenance.installed_current_install', return_value=running),
            patch('desktop_app.features.settings.maintenance.read_installed_shortcut_targets', return_value=shortcuts),
            patch.object(Path, 'lstat', fake_reparse),
        ):
            panel.cleanup_button.click()
            self.assertIn('連結', panel.status.text())

        # Case 3: bad install directory name refuses with reason.
        bad_root = self._temp() / 'payloads'
        bad_vdir = bad_root / __version__
        good_a = self._make_install(bad_vdir, 'is-01', mtime=1_700_000_100)
        good_b = self._make_install(bad_vdir, 'is-02', mtime=1_700_000_200)
        (bad_vdir / 'bad name!').mkdir()
        bad_plan = plan_payload_cleanup(bad_root, __version__, current_install=good_b, shortcut_targets=(good_b / 'MarkAuto.exe',))
        self.assertTrue(bad_plan.reason)
        self.assertEqual(bad_plan.candidates, ())
        self.assertEqual(execute_payload_cleanup(bad_plan, shortcut_targets=(good_b / 'MarkAuto.exe',)).deleted, ())
        self.assertTrue(good_a.exists())
        with (
            patch('desktop_app.features.settings.maintenance.installed_payload_root', return_value=bad_root),
            patch('desktop_app.features.settings.maintenance.installed_current_install', return_value=good_b),
            patch('desktop_app.features.settings.maintenance.read_installed_shortcut_targets', return_value=(good_b / 'MarkAuto.exe',)),
        ):
            panel.cleanup_button.click()
            self.assertIn('名稱', panel.status.text())

    def test_l8_4_tree_change_after_planning_deletes_zero(self):
        root = self._temp() / 'payloads'
        version_dir = root / __version__
        installs = [self._make_install(version_dir, f'is-{i:02d}', mtime=1_700_000_000 + i * 100) for i in range(1, 5)]
        running = installs[-1]
        shortcuts = (running / 'MarkAuto.exe',)

        plan = plan_payload_cleanup(root, __version__, current_install=running, shortcut_targets=shortcuts)
        self.assertEqual(len(plan.candidates), 2)
        # Mutate directory contents after planning.
        (installs[0] / 'unexpected.txt').write_text('changed', encoding='ascii')
        result = execute_payload_cleanup(plan, shortcut_targets=shortcuts)
        self.assertEqual(result.deleted, ())
        self.assertTrue(result.reason)
        self.assertEqual(len(list(version_dir.iterdir())), 4)

    def test_l8_5_mid_cleanup_failure_stops_immediately_and_reports_deleted_count(self):
        root = self._temp() / 'payloads'
        version_dir = root / __version__
        installs = [self._make_install(version_dir, f'is-{i:02d}', mtime=1_700_000_000 + i * 100) for i in range(1, 7)]
        running = installs[-1]
        shortcuts = (running / 'MarkAuto.exe',)

        plan = plan_payload_cleanup(root, __version__, current_install=running, shortcut_targets=shortcuts)
        self.assertEqual(len(plan.candidates), 4)
        real_rmtree = shutil.rmtree
        attempted: list[Path] = []

        def flaky_rmtree(path, *, onerror):
            attempted.append(Path(path))
            if len(attempted) == 2:
                onerror(os.unlink, str(path), (PermissionError, PermissionError('locked'), None))
                return
            real_rmtree(path, onerror=onerror)

        with patch('quantlab.payload_cleanup.shutil.rmtree', side_effect=flaky_rmtree):
            result = execute_payload_cleanup(plan, shortcut_targets=shortcuts)

        self.assertEqual(result.reason, 'delete_failed')
        self.assertEqual(result.deleted, (plan.candidates[0],))
        self.assertEqual(attempted, [plan.candidates[0], plan.candidates[1]])
        self.assertFalse(plan.candidates[0].exists())
        self.assertTrue(plan.candidates[2].exists())
        self.assertTrue(plan.candidates[3].exists())

    def test_l8_6_single_install_shows_nothing_to_clean(self):
        root = self._temp() / 'payloads'
        version_dir = root / __version__
        only = self._make_install(version_dir, 'is-only', complete=True)
        shortcuts = (only / 'MarkAuto.exe',)

        plan = plan_payload_cleanup(root, __version__, current_install=only, shortcut_targets=shortcuts)
        self.assertEqual(plan.reason, '')
        self.assertEqual(plan.candidates, ())

        panel = MaintenancePanel()
        self.addCleanup(panel.deleteLater)
        with (
            patch('desktop_app.features.settings.maintenance.installed_payload_root', return_value=root),
            patch('desktop_app.features.settings.maintenance.installed_current_install', return_value=only),
            patch('desktop_app.features.settings.maintenance.read_installed_shortcut_targets', return_value=shortcuts),
            patch('desktop_app.features.settings.maintenance.QMessageBox.question') as question,
        ):
            panel.cleanup_button.click()
            question.assert_not_called()
            self.assertEqual(panel.status.text(), ui_text('maintenance.nothing'))

    def test_older_version_keeps_individual_candidates_until_last_deletion(self):
        root = self._temp() / 'payloads'
        old = root / '0.2.0'
        attempts = tuple(self._make_install(old, name) for name in ('is-01', 'is-02'))
        rollback = self._make_install(root / '0.3.0', 'is-03')
        running = self._make_install(root / '0.4.0', 'is-04')
        plan = plan_payload_cleanup(root, '0.4.0', current_install=running, shortcut_targets=(running / 'MarkAuto.exe',))
        self.assertEqual(plan.candidates, attempts)
        result = execute_payload_cleanup(plan)
        self.assertEqual(result.reason, '')
        self.assertEqual(result.deleted, attempts)
        self.assertFalse(old.exists())
        self.assertTrue(rollback.exists())
        self.assertTrue(running.exists())

    def test_legacy_version_cleanup_removes_all_old_attempts(self):
        root = self._temp() / 'payloads'
        old = root / '0.2.0'
        self._make_install(old, 'is-01')
        self._make_install(old, 'is-02', complete=False)
        rollback = self._make_install(root / '0.3.0', 'is-03')
        running = self._make_install(root / '0.4.0', 'is-04')
        plan = plan_payload_cleanup(root, '0.4.0')
        result = execute_payload_cleanup(plan)
        self.assertEqual(result.reason, '')
        self.assertFalse(old.exists())
        self.assertTrue(rollback.exists())
        self.assertTrue(running.exists())

    def test_l8_7_cross_version_cleanup_and_installer_no_auto_delete(self):
        root = self._temp() / 'payloads'
        old_a = self._make_install(root / '0.2.0', 'is-01', complete=True, mtime=1_700_000_100)
        old_b = self._make_install(root / '0.3.0', 'is-02', complete=True, mtime=1_700_000_200)
        curr = self._make_install(root / '0.4.0', 'is-03', complete=True, mtime=1_700_000_300)
        shortcuts = (curr / 'MarkAuto.exe',)

        plan = plan_payload_cleanup(root, '0.4.0', current_install=curr, shortcut_targets=shortcuts)
        self.assertEqual(plan.reason, '')
        self.assertEqual(plan.candidates, (old_a,))
        result = execute_payload_cleanup(plan, shortcut_targets=shortcuts)
        self.assertEqual(result.reason, '')
        self.assertFalse(old_a.exists())
        self.assertTrue(old_b.exists())
        self.assertTrue(curr.exists())

        iss = (ROOT / 'packaging' / 'markauto.iss').read_text(encoding='utf-8-sig')
        self.assertNotIn('[InstallDelete]', iss)
        self.assertNotIn('DelTree(', iss)


if __name__ == '__main__':
    unittest.main()
