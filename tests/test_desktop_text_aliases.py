"""R3: pre-migration bytes, one-hop aliases and AST catalog coverage."""

import ast
from collections import defaultdict
import json
from pathlib import Path
import re
import unittest
from unittest.mock import patch

import desktop_app.strings.catalog as strings

ROOT = Path(__file__).resolve().parents[1]
GENERIC = re.compile(r'(?:^|\.)text_\d+$')
SEMANTIC = re.compile(r'[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*){2,}$')
FROZEN = {
    'quantlab/research.py',
    'quantlab/provider.py',
    'quantlab/core.py',
    'quantlab/strategies.py',
    'quantlab/backtest.py',
    'quantlab/data.py',
    'quantlab/assistant/adapters/chatgpt/auth.py',
    'quantlab/assistant/adapters/chatgpt/provider.py',
    'quantlab/saved_candidate_pool.py',
}

# Finite dynamic families, tied to their existing consumers. Expanding one
# requires reviewing its suffix list, rather than exempting an entire scope.
DYNAMIC_PREFIXES = {
    'job.stage.': (
        'desktop_app/components/job_progress.py',
        ('unknown', 'prepare_operation', 'load_data', 'build_candidates', 'run_backtest', 'run_campaign', 'run_operation', 'write_result'),
    ),
    'compare.': ('desktop_app/features/compare/compare_table.py', ('name', 'family', 'parameters', 'range', 'created')),
    'results.': (
        'desktop_app/components/result_widgets.py',
        ('evaluations_reserved', 'evaluation_limit', 'folds', 'evaluated_oos_folds', 'orders', 'fills', 'positions', 'stop'),
    ),
    'settings.': ('desktop_app/features/settings/settings_layout.py', ('general', 'connection', 'backup', 'about')),
    'strategy.tabs.': ('desktop_app/features/strategy/strategy_tabs.py', ('settings', 'research', 'walk_forward')),
    'wf.': ('desktop_app/features/walk_forward/wf_wizard.py', ('quick', 'standard', 'strict', 'custom', 'train', 'validation', 'oos', 'holdout')),
    'wf.step.': ('desktop_app/features/walk_forward/wf_wizard.py', ('0', '1', '2', '3', '4')),
}


def source_paths():
    """Application/tool sources plus tests; exclude archived fixture code."""
    yield from ROOT.glob('*.py')
    for package in ('desktop_app', 'quantlab', 'tools', 'tests'):
        for path in (ROOT / package).rglob('*.py'):
            if 'fixtures' not in path.relative_to(ROOT).parts:
                yield path


def lane_catalog_additions():
    """Read literal Lane updates after the R3 catalog, before retained keys."""
    source = (ROOT / 'desktop_app/strings/catalog.py').read_text(encoding='utf-8-sig')
    lines, tree = source.splitlines(), ast.parse(source)
    retained = next(
        node.lineno
        for node in tree.body
        if isinstance(node, ast.Assign) and any(isinstance(target, ast.Name) and target.id == 'RETAINED_CATALOG_KEYS' for target in node.targets)
    )
    lane_lines = [index + 1 for index, line in enumerate(lines[: retained - 1]) if line.startswith('# Lane ')]
    assert lane_lines, 'Expected trailing Lane catalog blocks'
    additions = {}
    for node in tree.body:
        if not lane_lines[0] < node.lineno < retained:
            continue
        # Lane blocks may be followed by registry assignments (for example operation names); only updates add text.
        if not (isinstance(node, ast.Expr) and isinstance(node.value, ast.Call)):
            continue
        call = node.value
        assert isinstance(call.func, ast.Attribute) and isinstance(call.func.value, ast.Name)
        assert (call.func.value.id, call.func.attr) == ('ZH_TW', 'update')
        assert lines[node.lineno - 2].startswith('# Lane '), 'Every trailing update needs its Lane marker'
        assert len(call.args) == 1 and not call.keywords and isinstance(call.args[0], ast.Subscript)
        assert isinstance(call.args[0].value, ast.Name) and call.args[0].value.id == '_ZH_TW_CHUNKS'
        phase = ast.literal_eval(call.args[0].slice)
        block = strings._ZH_TW_CHUNKS[phase]
        assert all(isinstance(key, str) and isinstance(value, str) for key, value in block.items())
        assert not additions.keys() & block.keys(), 'Duplicate Lane catalog keys'
        additions.update(block)
    return additions


class DesktopTextAliasTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.fixture = json.loads((ROOT / 'tests/fixtures/desktop_text_alias_map.json').read_text(encoding='utf-8'))
        cls.old = cls.fixture['strings']
        cls.trees = {}
        for path in source_paths():
            name = path.relative_to(ROOT).as_posix()
            source = path.read_text(encoding='utf-8-sig')
            # Tests contribute only to the forbidden-literal check. Avoid
            # parsing hundreds of unrelated test modules on every CI run.
            if name.startswith('tests/') and not re.search(r'\.text_\d+', source):
                continue
            cls.trees[name] = ast.parse(source, filename=name, feature_version=(3, 11))

    def test_snapshot_provenance_and_complete_alias_set(self):
        self.assertEqual(self.fixture['source_commit'], 'd96fd4cbce3f127e50a9d7ada0a27729630a8769')
        self.assertEqual(self.fixture['source_path'], 'desktop_strings.py')
        self.assertEqual(self.fixture['source_sha256'], '03eedc0c9a53d68aa6791e84d6c94fb2e30dd1c34b87d01435d7a5ae073b477f')
        self.assertEqual(len(self.old), 1323)
        self.assertEqual(set(strings.TEXT_ALIASES), set(self.old))
        self.assertTrue(all(GENERIC.search(key) for key in self.old))

    def test_every_historical_string_and_utf8_byte_sequence(self):
        for old, expected in self.old.items():
            new = strings.TEXT_ALIASES[old]
            if old == 'ui.__init__.text_3':
                # Owner D1 (2026-11-01): one reviewed banner wording delta.
                self.assertEqual(expected, '研究模式・實盤停用')
                expected = '研究模式・正式下單停用'
            elif old == 'ui._settings_page.text_16':
                self.assertEqual(expected, '更新不會自動下載或執行；請核對官方專案、驗證碼 與發行說明。')
                expected = '「檢查更新」只核對版本。「下載並安裝」須經確認，下載後核對 SHA256，安裝前會關閉程式。SHA256 只能確認檔案完整，不能證明發行者身分。'
            with self.subTest(old=old, new=new):
                for locale in (None, strings.DEFAULT_LOCALE, 'unknown-locale'):
                    actual = strings.ui_text(old, locale)
                    self.assertEqual(actual, expected)
                    self.assertEqual(actual.encode('utf-8'), expected.encode('utf-8'))
                    self.assertEqual(actual, strings.ui_text(new, locale))

    def test_semantic_targets_are_unique_or_documented_identical_merges(self):
        grouped = defaultdict(list)
        previous = self.fixture['preserved']['catalog']
        for old, new in strings.TEXT_ALIASES.items():
            self.assertIsNotNone(SEMANTIC.fullmatch(new), new)
            self.assertIsNone(GENERIC.search(new))
            self.assertIn(new, strings.ZH_TW)
            self.assertNotIn(new, strings.TEXT_ALIASES)
            self.assertNotIn(new, previous)
            grouped[new].append(old)
        merges = json.loads((ROOT / 'tests/fixtures/desktop_text_alias_merges.json').read_text(encoding='utf-8'))
        self.assertEqual({key: values for key, values in grouped.items() if len(values) > 1}, merges)
        for old_keys in merges.values():
            self.assertEqual(len({self.old[key] for key in old_keys}), 1)

    def test_existing_catalog_patches_and_registries_are_preserved(self):
        previous = self.fixture['preserved']
        # Pin both sides of the D1 badge and PR 2 update wording changes.
        expected = previous['catalog'].copy()
        self.assertEqual(expected['header.live_disabled'], '研究模式・實盤停用')
        expected['header.live_disabled'] = '研究模式・正式下單停用'
        self.assertEqual(
            expected['maintenance.available'],
            '有新版本 {0}。請自行按「開啟專案 Releases 頁面」下載並核對安裝檔 SHA256；本工具不會下載或安裝。',
        )
        expected['maintenance.available'] = (
            '有新版本 {0}。有完整發布資訊時可按「下載並安裝」經確認後核對 SHA256 並關閉程式更新，或按「開啟專案 Releases 頁面」自行下載核對。'
        )
        self.assertEqual(expected['maintenance.update_error'], '無法核對更新資訊。請稍後重試，或自行查看專案發布頁；不會下載或安裝。')
        expected['maintenance.update_error'] = '無法核對更新資訊。請稍後重試，或自行查看專案發布頁。'
        # PR 9: pin both sides of the reviewed wording changes.
        changes = {
            'expiry.uncovered': (
                '內建到期日僅涵蓋 202510–202609 月契約；其他月份或週契約請手動提供到期日，不推算。交易日曆仍須手動提供。',
                '內建到期日僅涵蓋 {}–{} 月契約；其他月份或週契約請手動提供到期日，不推算。交易日曆仍須手動提供。',
            ),
            'privacy.exports_raw': ('匯出檔案保留未遮罩的原始資料', '只遮蔽研究頁面。匯出檔案保留未遮罩的原始資料'),
            'compare.overlay.title': ('Saved in-sample equity and drawdown overlay', '已儲存的樣本內權益與回撤疊圖'),
            'compare.overlay.empty': ('No saved equity to display.', '尚無可顯示的權益資料。'),
            'compare.overlay.equity': ('Equity (rebased)', '權益（基期調整後）'),
            'compare.overlay.drawdown': ('Drawdown (peak-to-trough fraction)', '回撤（自高點下跌的比例）'),
            'compare.overlay.value': ('{}: equity {}; drawdown {}', '{}：權益 {}，回撤 {}'),
            'compare.overlay.summary': ('{} series | {} - {} | {} invalid observations omitted', '{} 組結果｜{} 至 {}｜已略過 {} 筆無效資料'),
            'compare.overlay.cap': ('Displaying up to {} of {} selected results.', '最多顯示 {} 組結果，已選取 {} 組。'),
            'compare.overlay.normalisation': (
                'Daily closing in-sample equity; each series rebased to 1.0 at its own first observation (positive initial equity required). Missing dates remain gaps. Left/Right keys inspect dates.',
                '採用樣本內每日收盤權益。各組以首筆權益為基準換算成 1.0，首筆權益須為正數。缺漏日期留空，不補值。按左右方向鍵查看各日期。',
            ),
            'quick_start.action': ('SYNTHETIC quick start', '快速開始（合成資料）'),
            'quick_start.tooltip': (
                'Create isolated synthetic demo data, apply the default strategy, and run a backtest. Available while idle.',
                '在獨立環境建立合成資料，套用預設策略並執行回測。僅在沒有作業執行時可用。',
            ),
            'quick_start.busy': ('Wait until the current job finishes before starting the synthetic demo.', '請等目前的作業完成後，再啟動合成資料示範。'),
            'quick_start.confirm': (
                'SYNTHETIC: synthetic data, not real market data. Create an isolated demo and run a backtest? No performance guarantee. Cancel is the default.',
                '本示範使用合成資料，並非真實行情。要在獨立環境建立示範資料並執行回測嗎？本示範不保證績效。預設選項為取消。',
            ),
            'quick_start.data': (
                'SYNTHETIC: synthetic data, not real market data. Creating demo data.',
                '本示範使用合成資料，並非真實行情。正在建立示範資料。',
            ),
            'quick_start.backtest': (
                'SYNTHETIC: synthetic data, not real market data. Running the default strategy backtest.',
                '本示範使用合成資料，並非真實行情。正在用預設策略執行回測。',
            ),
            'quick_start.done': ('SYNTHETIC: synthetic data, not real market data. Results ready.', '本示範使用合成資料，並非真實行情。回測結果已就緒。'),
            'quick_start.cancelled': ('Synthetic quick start cancelled.', '已取消合成資料示範。'),
            'quick_start.dataset': ('SYNTHETIC demo dataset', '合成示範資料集'),
            'quick_start.disclaimer': (
                'SYNTHETIC: synthetic data, not real market data. Demonstration only; no performance guarantee.',
                '本示範使用合成資料，並非真實行情。結果僅供示範，不保證績效。',
            ),
        }
        for key, (before, after) in changes.items():
            self.assertEqual(expected[key], before, key)
            expected[key] = after
        self.assertEqual({key: strings.ZH_TW[key] for key in previous['catalog']}, expected)
        for name, value in previous['registries'].items():
            self.assertEqual(json.loads(json.dumps(getattr(strings, name))), value, name)
        # New catalog entries belong only to trailing, explicitly marked Lane
        # updates. Historical catalog and alias text remain pinned above.
        historical = set(previous['catalog']) | set(strings.TEXT_ALIASES.values())
        additions = lane_catalog_additions()
        # A lane may restate a historical key with new wording (the pinned snapshot then records it); every other new key is a lane key.
        self.assertEqual(set(strings.ZH_TW) - historical, set(additions) - historical)
        for key, value in additions.items():
            self.assertIsNone(GENERIC.search(key), key)
            self.assertRegex(key, r'^[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)+$')
            self.assertEqual(strings.ZH_TW[key], value)
        self.assertFalse(set(strings.ZH_TW) & set(self.old))
        self.assertIs(strings.LOCALES[strings.DEFAULT_LOCALE], strings.ZH_TW)

    def test_alias_lookup_is_single_hop_and_reads_locale_at_call_time(self):
        old = next(iter(self.old))
        new = strings.TEXT_ALIASES[old]

        class CountingAliases(dict):
            reads = 0

            def get(self, key, default=None):
                self.reads += 1
                return super().get(key, default)

        aliases = CountingAliases(strings.TEXT_ALIASES)
        with patch.object(strings, 'TEXT_ALIASES', aliases), patch.dict(strings.LOCALES, {'partial': {new: 'Translated {0}'}}):
            self.assertEqual(strings.ui_text(old, 'partial'), 'Translated {0}')
            self.assertEqual(aliases.reads, 1)
            with patch.dict(strings.LOCALES['partial'], {new: 'Changed at call time'}):
                self.assertEqual(strings.ui_text(old, 'partial'), 'Changed at call time')
            strings.LOCALES['partial'].clear()
            self.assertEqual(strings.ui_text(old, 'partial'), self.old[old])
        for locale in (None, 'unknown-locale'):
            with self.assertRaises(KeyError):
                strings.ui_text('missing.semantic.key', locale)

    def test_no_generic_literals_outside_alias_table(self):
        for name, tree in self.trees.items():
            if name in FROZEN or name == 'tests/test_desktop_text_aliases.py':
                continue
            allowed_nodes = set()
            if name == 'desktop_app/strings/catalog.py':
                alias = next(
                    node
                    for node in tree.body
                    if isinstance(node, ast.Assign) and any(isinstance(target, ast.Name) and target.id == 'TEXT_ALIASES' for target in node.targets)
                )
                allowed_nodes = {id(node) for node in ast.walk(alias)}
            if name.startswith('desktop_app/strings/aliases/'):
                for statement in tree.body:
                    if not isinstance(statement, ast.Assign) or not any(isinstance(t, ast.Name) and t.id == 'ENTRIES' for t in statement.targets):
                        continue
                    for row in statement.value.elts:
                        order, key, value = row.elts
                        self.assertEqual(strings.TEXT_ALIASES[ast.literal_eval(key)], ast.literal_eval(value))
                        allowed_nodes.add(id(key))
            for node in ast.walk(tree):
                if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in allowed_nodes:
                    self.assertIsNone(GENERIC.search(node.value), f'{name}:{node.lineno}: {node.value}')

    def test_no_missing_literal_lookups_or_unused_catalog_keys(self):
        referenced = set(strings.TEXT_ALIASES.values()) | set(strings.RETAINED_CATALOG_KEYS)
        referenced.update(strings.LOG_OPERATION_NAMES.values())
        referenced.update(strings.LOG_EVENT_NAMES.values())
        valid = set(strings.ZH_TW) | set(strings.TEXT_ALIASES)
        for prefix, (consumer, suffixes) in DYNAMIC_PREFIXES.items():
            self.assertTrue(any(isinstance(node, ast.Constant) and node.value == prefix for node in ast.walk(self.trees[consumer])), consumer)
            for suffix in suffixes:
                key = prefix + suffix
                self.assertIn(key, valid)
                referenced.add(key)
        for name, tree in self.trees.items():
            if name in FROZEN or name.startswith('tests/'):
                continue
            for node in ast.walk(tree):
                if isinstance(node, ast.Constant) and isinstance(node.value, str) and name != 'desktop_app/strings/catalog.py':
                    referenced.add(node.value)
                if isinstance(node, ast.Call) and (
                    (isinstance(node.func, ast.Name) and node.func.id == 'ui_text') or (isinstance(node.func, ast.Attribute) and node.func.attr == 'ui_text')
                ):
                    args = [node.args[0]]
                    while args:
                        arg = args.pop()
                        if isinstance(arg, ast.IfExp):
                            args.extend((arg.body, arg.orelse))
                        elif isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                            self.assertTrue(arg.value in valid, f'{name}:{node.lineno}: {arg.value}')
                            referenced.add(arg.value)
        self.assertEqual(set(strings.ZH_TW) - referenced, set())

    def test_no_duplicate_catalog_dict_keys_and_frozen_alias_compatibility(self):
        for node in ast.walk(self.trees['desktop_app/strings/catalog.py']):
            if isinstance(node, ast.Dict):
                keys = [key.value for key in node.keys if isinstance(key, ast.Constant)]
                self.assertEqual(len(keys), len(set(keys)), f'duplicate dict key at {node.lineno}')
        # Frozen files currently contain no old callers. If an unchangeable
        # caller is added, it must resolve through the same pinned fixture.
        for name in FROZEN:
            for node in ast.walk(self.trees[name]):
                if isinstance(node, ast.Constant) and isinstance(node.value, str) and GENERIC.search(node.value):
                    self.assertEqual(strings.ui_text(node.value), self.old[node.value])

    def test_help_widget_names_still_match_the_unchanged_baseline(self):
        from PySide6.QtWidgets import QApplication, QVBoxLayout, QWidget
        from desktop_app.components.help import MOVED_STRINGS, help_button

        app = QApplication.instance() or QApplication([])
        parent = QWidget()
        layout = QVBoxLayout(parent)
        baseline = json.loads((ROOT / 'tests/fixtures/desktop_widget_names.json').read_text(encoding='utf-8'))
        try:
            for key in MOVED_STRINGS:
                button = help_button(layout, key, strings.ui_text(key))
                self.assertIn(button.objectName(), baseline)
                self.assertEqual(button.toolTip(), strings.ui_text(key))
            self.assertIsNotNone(app)
        finally:
            parent.close()


if __name__ == '__main__':
    unittest.main()
