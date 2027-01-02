"""PR 2 review acceptance tests for L5 (update documentation consistency)."""

import re
import unittest
from pathlib import Path

from PySide6.QtWidgets import QApplication, QLabel

from desktop_app.features.settings.maintenance import MaintenancePanel
from desktop_app.strings import catalog
from desktop_app.strings.catalog import ui_text
from quantlab.update_check import UpdateResult
from tests import test_docs_layering as docs_layering

ROOT = Path(__file__).resolve().parents[1]
STALE_UPDATE_CLAIM = re.compile(
    r'不(?:會)?下載(?:或|、|與|及)?不?(?:會)?安裝'
    r'|更新不會自動下載或執行'
    r'|本(?:工具|程式)不會下載'
    r'|does not download or install'
    r'|will not download or install'
    r'|never downloads? or installs?',
    re.IGNORECASE,
)
PACKAGING_TEXT_SUFFIXES = frozenset({'.md', '.txt', '.iss', '.ps1', '.py', '.cmd'})
# Historical records and the review-fix spec itself quote the pre-fix state.
EXCLUDED_DOCS = {
    'docs/analysis/06_PRODUCT_OPTIMIZATION_PLAN.md',
    'docs/design/review-fixes-2027-01-01.md',
}


class L5UpdateDocumentationAcceptanceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = QApplication.instance() or QApplication([])

    def _assert_update_contract_text(self, text: str, label: str) -> None:
        self.assertIn('檢查更新', text, label)
        self.assertIn('下載並安裝', text, label)
        self.assertIn('SHA256', text, label)
        self.assertTrue('關閉程式' in text or '關閉本程式' in text, label)
        self.assertTrue('未簽章' in text or '尚未簽章' in text, label)
        self.assertIn('完整', text, label)
        self.assertIn('發行者身分', text, label)

    def test_l5_1_readme_manual_and_settings_update_descriptions_are_consistent(self) -> None:
        readme = (ROOT / 'README.md').read_text(encoding='utf-8')
        manual = (ROOT / 'docs/user/使用手冊.md').read_text(encoding='utf-8')

        self._assert_update_contract_text(readme, 'README.md')
        self._assert_update_contract_text(manual, 'docs/user/使用手冊.md')

        # Settings page renders update.manual + MaintenancePanel + update.confirm dialog.
        panel = MaintenancePanel()
        self.addCleanup(panel.deleteLater)
        settings_texts = '\n'.join(
            (
                ui_text('ui.settings_page.current_version'),
                ui_text('update.manual'),
                ui_text('update.confirm'),
                *(label.text() for label in panel.findChildren(QLabel)),
            )
        )
        self._assert_update_contract_text(settings_texts, 'settings page and update dialog')
        self.assertIn('完整', ui_text('update.confirm'))
        self.assertIn('發行者身分', ui_text('update.confirm'))

        # Even when release metadata is absent, the status beside the visible 下載並安裝 button must not deny download/install.
        panel.results.put(UpdateResult('update_available', 'update_available', '9.0'))
        panel.poll_update()
        self.assertFalse(panel.install_button.isHidden())
        self.assertIsNone(STALE_UPDATE_CLAIM.search(panel.status.text()), panel.status.text())

    def test_l5_2_no_stale_no_download_or_install_claim_in_active_docs(self) -> None:
        hits: list[str] = []
        for key, value in sorted(catalog.ZH_TW.items()):
            match = STALE_UPDATE_CLAIM.search(value)
            if match is not None:
                hits.append(f'catalog:{key}: {match.group(0)}')
        for path in sorted((ROOT / 'desktop_app/strings').rglob('*.py')):
            relative = path.relative_to(ROOT).as_posix()
            text = path.read_text(encoding='utf-8')
            for lineno, line in enumerate(text.splitlines(), 1):
                match = STALE_UPDATE_CLAIM.search(line)
                if match is not None:
                    hits.append(f'{relative}:{lineno}: {match.group(0)}')
        for path in docs_layering.document_paths():
            relative = path.relative_to(ROOT).as_posix()
            if relative in EXCLUDED_DOCS:
                continue
            text = path.read_text(encoding='utf-8')
            match = STALE_UPDATE_CLAIM.search(text)
            if match is not None:
                hits.append(f'{relative}: {match.group(0)}')
        for path in sorted((ROOT / 'packaging').rglob('*')):
            if not path.is_file() or path.suffix.lower() not in PACKAGING_TEXT_SUFFIXES:
                continue
            relative = path.relative_to(ROOT).as_posix()
            text = path.read_text(encoding='utf-8', errors='replace')
            match = STALE_UPDATE_CLAIM.search(text)
            if match is not None:
                hits.append(f'{relative}: {match.group(0)}')
        self.assertEqual(hits, [], '\n'.join(hits))

    def test_l5_4_settings_page_update_hint_agrees_with_the_update_contract(self) -> None:
        # Review round 1: ui.settings_page.manual_update_hint is shown on the same settings page as update.manual.
        hint = ui_text('ui.settings_page.manual_update_hint')
        for required in ('檢查更新', '下載並安裝', '確認', '關閉程式'):
            self.assertIn(required, hint)
        self.assertNotIn('更新不會自動下載或執行', hint)
        layout = (ROOT / 'desktop_app/features/settings/settings_layout.py').read_text(encoding='utf-8')
        self.assertIn("ui_text('ui.settings_page.manual_update_hint')", layout)
        self.assertIn("ui_text('update.manual')", layout)

    def test_l5_3_documentation_links_and_layout_checks_pass(self) -> None:
        # Verify all active markdown relative links & images resolve.
        broken = []
        for source in docs_layering.document_paths():
            text = docs_layering.active_markdown(source.read_text(encoding='utf-8'))
            targets = [m.group(1) for pattern in (docs_layering.LINK, docs_layering.REFERENCE) for m in pattern.finditer(text)]
            for target in targets:
                path = docs_layering.link_path(source, target)
                if path is not None and not path.exists():
                    broken.append(str(source.relative_to(ROOT)) + ': ' + target)
        self.assertEqual(broken, [], '\n'.join(broken))
        # README line budget and manual layout invariants remain intact.
        readme_text = (ROOT / 'README.md').read_text(encoding='utf-8')
        self.assertLessEqual(len(readme_text.splitlines()), 150)
        self.assertIn('docs/analysis/t15_p3_notes.md', readme_text)
        self.assertIn('docs/user/使用手冊.md', readme_text)
        manual = (ROOT / 'docs/user/使用手冊.md').read_text(encoding='utf-8')
        self.assertEqual(len(re.findall(r'!\[[^\]]*\]\((img/[^)]+)\)', manual)), 7)
        for heading in ('資料匯入與更新', 'AI 策略中心', '回測與結果', '比較與策略選擇', '紙上交易與復原', '市場總覽', '設定與備份'):
            self.assertIn('## ' + heading + '\n', manual)


if __name__ == '__main__':
    unittest.main()
