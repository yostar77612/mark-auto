"""B1 catalogue and worker/log contract; no Qt windows or child processes."""

from desktop_app.research_bootstrap import create_job_manager

from quantlab.research_core.adapters import job_worker


import ast
from contextlib import contextmanager, nullcontext
import hashlib
import json
from pathlib import Path
import pickle
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

from quantlab import desktop_runtime as runtime
from quantlab.analysis_recovery import RecoveryError
from quantlab.core import ValidationError
from quantlab.desktop_errors import error_message, exception_code
from quantlab.errors import ERROR_LABELS, ERROR_TABLE, ErrorCode
# Source scans below use current physical paths.


ROOT = Path(__file__).resolve().parents[1]
SECRET = 'private-token C:/private/account'
# Captured by AST-reading git show 17b5b1b:quantlab/errors.py, with the renderer
# from that commit. JSON: {code: [explanation, action, error_message(code)]},
# ensure_ascii=False, sort_keys=True, UTF-8. No baseline code is added in B1.
BASELINE_COUNT = 64
BASELINE_SHA256 = '32bbb3f29a7841c5689efadfa7f8a800b9d2bbcfa299d7372d2f110a3d73da49'


@contextmanager
def log_directory():
    # Inherit workspace ACLs; Python's Windows private temp ACL excludes the
    # restricted test runner. Only the real log file lives in this directory.
    directory = ROOT / 'tests' / ('.b1-log-' + uuid4().hex)
    directory.mkdir()
    try:
        yield directory
    finally:
        for path in directory.iterdir():
            path.unlink()
        directory.rmdir()


def defined_keys(source):
    """Retain duplicate keys that importing a dict would silently discard."""
    keys = []
    for node in ast.walk(ast.parse(source)):
        literal = None
        if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id in {'ERROR_LABELS', 'ERROR_TABLE'} for t in node.targets):
            literal = node.value
        elif (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id in {'ERROR_LABELS', 'ERROR_TABLE'}
            and node.func.attr == 'update'
            and node.args
        ):
            literal = node.args[0]
        if isinstance(literal, ast.Dict):
            keys.extend(ast.literal_eval(key) for key in literal.keys)
    return keys


class ErrorCatalogTests(unittest.TestCase):
    def test_source_keys_are_unique_and_enum_is_exact(self):
        keys = defined_keys((ROOT / 'quantlab/errors.py').read_text(encoding='utf-8-sig'))
        self.assertEqual(len(keys), len(set(keys)))
        self.assertEqual(set(keys), set(ERROR_TABLE))
        self.assertEqual(len(ErrorCode.__members__), len(keys))
        self.assertEqual({member.value for member in ErrorCode}, set(keys))
        self.assertEqual(ERROR_LABELS, {code: row.explanation for code, row in ERROR_TABLE.items()})
        for code, row in ERROR_TABLE.items():
            self.assertRegex(code, r'^[a-z][a-z0-9_]*$')
            self.assertTrue(row.explanation and row.action)

    def test_duplicate_guard_observes_overwrites_in_literals_and_updates(self):
        for source in (
            "ERROR_TABLE = {'duplicate': 1, 'duplicate': 2}",
            "ERROR_LABELS = {'duplicate': 1}\nERROR_LABELS.update({'duplicate': 2})",
            "ERROR_TABLE = {'duplicate': 1}\nERROR_TABLE.update({'duplicate': 2})",
        ):
            keys = defined_keys(source)
            self.assertNotEqual(len(keys), len(set(keys)))

    def test_existing_message_bytes_match_17b5b1b(self):
        payload = {code: [row.explanation, row.action, error_message(code)] for code, row in ERROR_TABLE.items()}
        # M4a admits exactly these eighteen new boundary errors. Verify their
        # complete rendered bytes, then keep the historical 64-entry digest.
        m4a_additions = {
            'update_check_failed': ('無法取得或驗證新版資訊。', '請檢查網路後重新檢查更新。'),
            'update_metadata_missing': ('此版本的發布資訊缺少安裝檔驗證資料。', '請稍後重新檢查，或前往官方發布頁。'),
            'update_not_installed': ('一鍵安裝僅適用已安裝的 Windows 版 MarkAuto。', '請從官方發布頁取得安裝程式。'),
            'update_source_rejected': ('更新下載來源不在允許的官方發布來源內。', '已中止更新；請重新檢查官方發布資訊。'),
            'update_download_failed': ('安裝檔下載不完整或無法寫入暫存資料夾。', '請檢查網路及暫存磁碟空間後重試。'),
            'update_download_timeout': ('安裝檔下載超過等候時間。', '已清除未完成下載；請檢查網路後重試。'),
            'update_download_cancelled': ('您已取消安裝檔下載。', '未執行安裝；可隨時重新檢查更新。'),
            'update_too_large': ('安裝檔超過允許的下載大小。', '已中止更新；請核對官方發布內容。'),
            'update_hash_mismatch': ('安裝檔驗證碼與發布資訊不符。', '已刪除下載檔且不會執行；請重新檢查更新。'),
            'update_shutdown_failed': ('無法確認程式與自有引擎已正常關閉，更新已中止。', '原版已保留；請等待作業結束後重新開啟程式並重試。'),
            'update_installer_failed': ('安裝程式回報錯誤，退出碼：{0}。', '更新未完成；請重新開啟原版並核對官方安裝說明。'),
            'update_install_start_failed': ('無法啟動更新安裝程式。', '原版已保留；請重新開啟程式後重試。'),
            'update_parent_timeout': ('原程式未在期限內退出，更新已中止。', '未強制結束任何程序；請正常關閉程式後重試。'),
            'update_app_running': ('仍有 MarkAuto 程序持有安裝鎖，更新已中止。', '請正常關閉所有 MarkAuto 視窗後重試。'),
            'update_restart_failed': ('安裝完成，但無法自動開啟新版程式。', '請使用桌面或開始功能表捷徑手動開啟 MarkAuto。'),
            'autostart_read_failed': ('無法讀取開機自動啟動設定。', '請檢查目前 Windows 使用者的登錄權限後重試。'),
            'autostart_write_failed': ('無法儲存開機自動啟動設定。', '原設定已保留；請檢查目前 Windows 使用者的登錄權限。'),
            'autostart_remove_failed': ('無法移除開機自動啟動設定。', '設定可能仍啟用；請檢查目前 Windows 使用者的登錄權限後重試。'),
        }
        for code, (explanation, action) in m4a_additions.items():
            self.assertEqual(payload.pop(code), [explanation, action, f'{explanation} {action}（錯誤代碼：{code}）'])
        # D6 adds a not-found message; retain every historical byte assertion.
        reference = payload.pop('agent_reference_not_found')
        self.assertEqual(
            reference[:2],
            [
                '\u627e\u4e0d\u5230\u552f\u4e00\u4e14\u6709\u6548\u7684\u8a13\u7df4\u5f15\u7528\u3002',
                '\u8acb\u91cd\u65b0\u5f9e @ \u6e05\u55ae\u9078\u64c7\u3002',
            ],
        )
        # R1 adds six fixed messages and intentionally points one existing action to the new UI.
        # Assert those approved bytes, then restore only that action for the original 64-entry digest.
        additions = {
            'download_import_settings_required': (
                '請先設定本次匯入的明確合約與版本化交易日曆。',
                '填妥合約與日曆，核對下載與匯入同意後重試；也可取消自動匯入，只下載檔案。',
            ),
            'download_import_source_invalid': ('下載檔案未通過自動匯入的格式、雜湊或資源檢查。', '保留原檔並核對下載結果；目前研究資料不變。'),
            'download_import_failed': (
                '下載檔已保留，但自動匯入未完成；原研究資料已保留。',
                '核對 TMF 合約、完整交易日曆與資料品質後重試；不會自動補齊缺失行情。',
            ),
            'idea_auth_refresh_required': ('策略點子的登入授權需要更新。', '請在設定頁明確更新選定連線；若要求重新登入，請由您本人操作。'),
            'idea_auth_unavailable': ('策略點子無法使用目前的登入授權。', '請在設定頁檢查連線狀態；不要重複送出研究。'),
            'idea_stream_failed_uncoded': ('策略點子串流回報失敗，但未附錯誤碼。', '本次研究未完成；請稍後檢查官方服務狀態。'),
            'idea_stream_incomplete': ('策略點子串流回報未完成。', '本次研究未完成；不會採用部分候選。'),
            'idea_stream_error_uncoded': ('策略點子串流回報錯誤，但未附錯誤碼。', '本次研究未完成；請稍後檢查官方服務狀態。'),
            'idea_http_timeout': ('策略點子服務回覆通訊狀態 408。', '本次研究未完成；請稍後再由您決定重試。'),
            'idea_http_rate_limited': ('策略點子服務回覆通訊狀態 429。', '請核對官方用量；不要連續重試。'),
            'idea_http_server_error': ('策略點子服務回覆通訊狀態 500。', '本次研究未完成；請稍後再由您決定重試。'),
            'idea_http_bad_gateway': ('策略點子服務回覆通訊狀態 502。', '本次研究未完成；請稍後再由您決定重試。'),
            'idea_http_gateway_timeout': ('策略點子服務回覆通訊狀態 504。', '本次研究未完成；請稍後再由您決定重試。'),
            'extraction_output_missing': ('候選回應沒有文字區塊。', '請保留研究狀態供維護人員檢查；不要自動重試。'),
            'extraction_output_multiple': ('候選回應包含多個文字區塊。', '請保留研究狀態供維護人員檢查；不要自動重試。'),
            'extraction_output_too_large': ('候選回應超過既定大小上限。', '請縮小研究範圍；大小限制不變。'),
            'extraction_terminal_missing_event_text': ('串流曾有文字，但結束回應未附候選文字。', '請保留研究狀態供維護人員檢查；不要自動重試。'),
            'resolution_confirmation_required': ('尚未完成這次人工核對的全部確認。', '請重新開啟「核對未知請求…」，閱讀說明並逐項確認。'),
            'unknown_request_owned_by_another_registration': ('未知請求屬於另一個已登入的帳號。', '請切換到原本送出請求的帳號，再按「核對未知請求…」。'),
            # R2 (PR #83 D8, owner approved) shortens this action now that K2 reconciliation exists.
            'no_resolvable_unknown_request': ('目前沒有可以人工核對的未知請求，或本機狀態已變更。', '請重新按「核對未知請求…」。'),
            # R2 adds one fixed message for refused, ambiguous K2 records.
            'finished_request_unmappable': (
                '已結束但結果未知的請求，無法從本機紀錄唯一對應到一個帳號。',
                '請保留本機紀錄，不要手動修改；這個情況需要後續版本處理。',
            ),
            'unknown_request_too_recent': ('這筆未知請求距離最後紀錄尚未滿五分鐘。', '請等待至少五分鐘，確認其他工具已停止，再重新核對。'),
            'unsupported_control_synchronous_mode': ('本機請求紀錄未使用必要的完整同步模式。', '請保留本機紀錄並檢查環境；這次人工核對未完成。'),
            'user_confirmed_consumed': (
                '已由使用者確認消耗；帳號目前處於已知暫停。',
                '請先在 App 核對額度，再到「進階連線管理」按「核對額度後申請解除已知暫停」。',
            ),
        }
        additions['refresh_endpoint_unreachable'] = ('目前離線，登入仍保留', '請在恢復連線後更新登入。')
        for code, expected in additions.items():
            self.assertEqual(payload.pop(code)[:2], list(expected))
        code = 'unknown_outcome_requires_manual_resolution'
        old_action = '請核對官方連線與本機紀錄後再操作。'
        new_action = '請到設定頁按「核對未知請求…」，自行核對官方用量並完成確認。'
        self.assertEqual(payload[code][1], new_action)
        self.assertEqual(payload[code][2], f'{payload[code][0]} {new_action}（錯誤代碼：{code}）')
        payload[code][1] = old_action
        payload[code][2] = f'{payload[code][0]} {old_action}（錯誤代碼：{code}）'
        # A1-D1 and the paper stop lock (A1) each add one B1 registry entry; all 64 historical bytes stay locked.
        self.assertEqual(len(payload), BASELINE_COUNT + 2)
        payload.pop('agent_tool_refused')
        payload.pop('paper_manual_order_lock')
        self.assertEqual(len(payload), BASELINE_COUNT)
        self.assertEqual(hashlib.sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True).encode('utf-8')).hexdigest(), BASELINE_SHA256)

    def test_single_text_table_and_literal_display_codes(self):
        paths = (
            sorted((ROOT / 'quantlab').glob('*.py'))
            + sorted(
                [
                    *ROOT.glob('desktop*.py'),
                    *(
                        ROOT / relative
                        for relative in (
                            'quantlab/assistant/adapters/chatgpt/auth.py',
                            'quantlab/assistant/adapters/chatgpt/provider.py',
                            'quantlab/research_core/adapters/market_layout.py',
                        )
                    ),
                ]
            )
            + sorted((ROOT / 'desktop_app').rglob('*.py'))
        )
        tables = []
        for path in paths:
            tree = ast.parse(path.read_text(encoding='utf-8-sig'))
            for node in ast.walk(tree):
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == 'error_message' and node.args:
                    code = node.args[0]
                    if isinstance(code, ast.Constant) and isinstance(code.value, str):
                        self.assertIn(code.value, ERROR_TABLE, str(path))
                if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id == 'ErrorCode':
                    self.assertIn(node.attr, ErrorCode.__members__, str(path))
                if isinstance(node, ast.Dict):
                    for key, value in zip(node.keys, node.values):
                        if not isinstance(key, ast.Constant) or key.value not in ERROR_TABLE:
                            continue
                        # Code-routing maps and UI string keys are not message tables.
                        is_text = isinstance(value, ast.Constant) and isinstance(value.value, str) and any('\u3400' <= c <= '\u9fff' for c in value.value)
                        is_row = isinstance(value, ast.Call) and isinstance(value.func, ast.Name) and value.func.id == 'ErrorText'
                        if is_text or is_row:
                            tables.append(path.relative_to(ROOT).as_posix())
        self.assertEqual(set(tables), {'quantlab/errors.py'})
        self.assertEqual(len(tables), len(ERROR_TABLE))

    def test_unknown_fallbacks_and_exception_pickle_paths_are_unchanged(self):
        for value in (None, [], {}, SECRET, 1):
            self.assertEqual(error_message(value), error_message('operation_failed'))
        for exc, expected in (
            (RuntimeError(SECRET), 'operation_failed'),
            (ValidationError(SECRET), 'validation_failed'),
            (OSError(SECRET), 'operation_failed_local'),
        ):
            exc.code = SECRET
            self.assertEqual(exception_code(exc), expected)
            self.assertEqual(str(exc), SECRET)
        exc = ValidationError(SECRET)
        exc.code = 'market_data_invalid'
        self.assertEqual(exception_code(exc), 'market_data_invalid')
        for exc in (exc, RecoveryError(SECRET)):
            restored = pickle.loads(pickle.dumps(exc))
            self.assertIs(type(restored), type(exc))
            self.assertEqual(str(restored), SECRET)
        self.assertEqual(RecoveryError.__module__, 'quantlab.analysis_recovery')


class WorkerLogTests(unittest.TestCase):
    def manager(self, directory, packets):
        paths = SimpleNamespace(logs=Path(directory))
        paths.ensure = lambda: paths
        manager = create_job_manager(paths)
        manager._operation = 'ui_campaign'
        manager.job_id = 'b1-offline'
        manager.process = SimpleNamespace(is_alive=lambda: True)
        pending = list(packets)
        manager.receiver = SimpleNamespace(poll=lambda: bool(pending), recv_bytes=lambda limit: json.dumps(pending.pop(0)).encode('utf-8'))
        return manager

    def test_worker_exception_code_reaches_real_jsonl_and_schema(self):
        for exc, expected in ((ValidationError(SECRET), 'validation_failed'), (OSError(SECRET), 'operation_failed_local')):
            with self.subTest(exception=type(exc).__name__), log_directory() as directory:
                packets = []
                sender = SimpleNamespace(send_bytes=lambda raw: packets.append(json.loads(raw)), close=Mock())
                with (
                    patch.object(runtime.sys, 'platform', 'win32'),
                    patch('quantlab.research_core.adapters.job_worker._worker_recovery_guard', return_value=nullcontext()),
                    patch('quantlab.research_core.adapters.job_worker._worker_operation_executor', return_value=Mock(side_effect=exc)),
                ):
                    job_worker._job_worker(sender, SimpleNamespace(wait=lambda seconds: True), 'ui_campaign', {}, '.', None, 'b1-offline')
                self.assertEqual(packets[-1]['error_code'], expected)
                manager = self.manager(directory, packets)
                manager.poll()
                raw = manager.event_log.path.read_text(encoding='utf-8')
                records = [json.loads(line) for line in raw.splitlines()]
                self.assertEqual(records[-1]['error_code'], expected)
                self.assertEqual(records[-1]['event'], 'error')
                self.assertNotIn(SECRET, raw)
                self.assertNotIn('error_type', raw)
                self.assertEqual([json.loads(line) for line in manager.event_log.tail()], records)

    def test_untrusted_or_missing_packet_code_uses_fixed_fallback(self):
        for code in (None, SECRET, [], {}):
            with self.subTest(code=code), log_directory() as directory:
                packet = {'job_id': 'b1-offline', 'type': 'error', 'message': SECRET, 'error_code': code}
                manager = self.manager(directory, [packet])
                manager.poll()
                record = json.loads(manager.event_log.path.read_text(encoding='utf-8'))
                self.assertEqual(record['error_code'], 'operation_failed')
                self.assertNotIn(SECRET, json.dumps(record))

    def test_logging_disabled_and_diagnostic_write_failures_remain_nonfatal(self):
        with log_directory() as directory:
            manager = self.manager(directory, [])
            manager.logging_enabled = False
            manager._log('error', error_code='validation_failed')
            self.assertFalse(manager.event_log.path.exists())
            manager.logging_enabled = True
            with patch.object(manager.event_log, 'append', side_effect=OSError(SECRET)):
                manager._log('error', error_code='validation_failed')
