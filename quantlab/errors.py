"""Shared failure construction and the fixed desktop error-code catalogue.

Legacy exception modules remain their public import and pickle paths. Messages
are passed through verbatim; validation does not infer codes from arbitrary text.
"""

from dataclasses import dataclass
from enum import Enum


class RecoveryError(ValueError):
    pass


# Preserve the original public pickle path.
RecoveryError.__module__ = 'quantlab.analysis_recovery'


def fail(message, exception_type, *args):
    raise exception_type(message, *args)


def saved_candidate_reason(message):
    code = 'source_invalid_evidence'
    for fragment, reason in (
        ('strictly before', 'source_temporal_overlap'),
        ('Duplicate source candidate', 'source_duplicate_structure'),
        ('terminal completed', 'source_not_completed'),
        ('producer protocol', 'source_producer_unsupported'),
        ('Source registry', 'source_registry_mismatch'),
        ('Manual source', 'source_manual_exchange_missing'),
        ('Source provider Decimal context', 'source_provider_decimal_context_unsupported'),
        ('provider protocol implementation', 'source_provider_provenance_invalid'),
        ('provider protocol descriptor', 'source_provider_provenance_invalid'),
        ('Source provider receipt', 'source_provider_receipt_invalid'),
        ('provider protocol', 'source_provider_unsupported'),
        ('journal/export mismatch', 'source_journal_mismatch'),
        ('original dataset identity', 'source_dataset_mismatch'),
        ('Original dataset', 'source_dataset_mismatch'),
        ('original Dataset', 'source_dataset_mismatch'),
        ('No evaluated candidates', 'source_no_evaluated_candidates'),
        ('1..15', 'source_candidate_limit'),
        ('resource bounds', 'source_resource_limit'),
        ('audit byte limit', 'source_resource_limit'),
        ('Missing', 'source_missing_evidence'),
    ):
        if fragment in message:
            code = reason
            break
    return code


@dataclass(frozen=True)
class ErrorText:
    explanation: str
    action: str


# Define each code exactly once; labels below are a compatibility projection.
ERROR_TABLE = {
    'idea_auth_refresh_required': ErrorText('策略點子的登入授權需要更新。', '請在設定頁明確更新選定連線；若要求重新登入，請由您本人操作。'),
    'idea_auth_unavailable': ErrorText('策略點子無法使用目前的登入授權。', '請在設定頁檢查連線狀態；不要重複送出研究。'),
    'idea_stream_failed_uncoded': ErrorText('策略點子串流回報失敗，但未附錯誤碼。', '本次研究未完成；請稍後檢查官方服務狀態。'),
    'idea_stream_incomplete': ErrorText('策略點子串流回報未完成。', '本次研究未完成；不會採用部分候選。'),
    'idea_stream_error_uncoded': ErrorText('策略點子串流回報錯誤，但未附錯誤碼。', '本次研究未完成；請稍後檢查官方服務狀態。'),
    'idea_http_timeout': ErrorText('策略點子服務回覆通訊狀態 408。', '本次研究未完成；請稍後再由您決定重試。'),
    'idea_http_rate_limited': ErrorText('策略點子服務回覆通訊狀態 429。', '請核對官方用量；不要連續重試。'),
    'idea_http_server_error': ErrorText('策略點子服務回覆通訊狀態 500。', '本次研究未完成；請稍後再由您決定重試。'),
    'idea_http_bad_gateway': ErrorText('策略點子服務回覆通訊狀態 502。', '本次研究未完成；請稍後再由您決定重試。'),
    'idea_http_gateway_timeout': ErrorText('策略點子服務回覆通訊狀態 504。', '本次研究未完成；請稍後再由您決定重試。'),
    'extraction_terminal_missing_event_text': ErrorText('串流曾有文字，但結束回應未附候選文字。', '請保留研究狀態供維護人員檢查；不要自動重試。'),
    'extraction_output_missing': ErrorText('候選回應沒有文字區塊。', '請保留研究狀態供維護人員檢查；不要自動重試。'),
    'extraction_output_multiple': ErrorText('候選回應包含多個文字區塊。', '請保留研究狀態供維護人員檢查；不要自動重試。'),
    'extraction_output_too_large': ErrorText('候選回應超過既定大小上限。', '請縮小研究範圍；大小限制不變。'),
    'paper_manual_order_lock': ErrorText(
        '\u5df2\u505c\u6b62\u65b0\u59d4\u8a17\uff1b\u8acb\u5148\u6309\u300c\u6062\u5fa9\u65b0\u59d4\u8a17\u300d',
        '\u8acb\u5148\u6838\u5c0d\u5b8c\u6574\u53c3\u8003\u5feb\u7167\u4e26\u5c0d\u5e33\u3002',
    ),
    'agent_reference_not_found': ErrorText('找不到唯一且有效的訓練引用。', '請重新從 @ 清單選擇。'),
    'agent_tool_refused': ErrorText('AI 工具請求被拒絕：工具未註冊、未宣告能力或輸入格式不符。', '請改用已註冊的唯讀工具、明確的能力宣告與有效的 JSON 輸入。'),
    'explicit_host_recovery_required': ErrorText(
        '發現先前的 ChatGPT 記錄；不會重建識別或重設額度。請先檢查原登入資料，必要時使用進階明確復原。', '請核對官方連線與本機紀錄後再操作。'
    ),
    'first_use_check_unavailable': ErrorText('無法核對是否為首次設定；不會開始登入。', '請核對官方連線與本機紀錄後再操作。'),
    'registration_retry_required': ErrorText(
        '授權碼已失效；已保留待驗證註冊。請讀取本機連線，選定該紀錄後明確重新授權。尚未授予身分或推論權限。', '請核對官方連線與本機紀錄後再操作。'
    ),
    'host_initialization_required': ErrorText('尚未初始化本機安全識別。請明確選擇首次設定／復原。', '請核對官方連線與本機紀錄後再操作。'),
    'authorization_failed': ErrorText('本次授權未完成；請核對官方登入與本機連線狀態。不會自動重試。', '請核對官方連線與本機紀錄後再操作。'),
    'authorization_exchange_failed': ErrorText('授權交換階段未完成；不會自動重試。', '請核對官方連線與本機紀錄後再操作。'),
    'authorization_identity_failed': ErrorText('官方身分驗證階段未完成；不會自動重試。', '請核對官方連線與本機紀錄後再操作。'),
    'authorization_tokens_failed': ErrorText('登入回應格式驗證未完成；不會自動重試。', '請核對官方連線與本機紀錄後再操作。'),
    'authorization_storage_failed': ErrorText('本機連線儲存階段未完成；不會自動重試。', '請核對官方連線與本機紀錄後再操作。'),
    'authorization_busy': ErrorText('已有授權作業，請先等待或停止。', '請核對官方連線與本機紀錄後再操作。'),
    'authorization_timeout': ErrorText('官方授權等待逾時。', '請核對官方連線與本機紀錄後再操作。'),
    'account_mismatch': ErrorText('帳戶與原連線不符，原紀錄保留。', '請核對官方連線與本機紀錄後再操作。'),
    'previous_completion_unknown': ErrorText('先前請求完成狀態未知，禁止重送或退還次數。', '請核對官方連線與本機紀錄後再操作。'),
    'account_paused': ErrorText('此帳戶已暫停；新研究或模型不會解除限制。', '請核對官方連線與本機紀錄後再操作。'),
    'active_or_unknown_request': ErrorText('仍有執行中或結果未知的請求，無法解除暫停。', '請核對官方連線與本機紀錄後再操作。'),
    'unknown_outcome_requires_manual_resolution': ErrorText(
        '完成狀態未知，須另行核對；不能重設或退還次數。', '請到設定頁按「核對未知請求…」，自行核對官方用量並完成確認。'
    ),
    'resolution_confirmation_required': ErrorText('尚未完成這次人工核對的全部確認。', '請重新開啟「核對未知請求…」，閱讀說明並逐項確認。'),
    'unknown_request_owned_by_another_registration': ErrorText('未知請求屬於另一個已登入的帳號。', '請切換到原本送出請求的帳號，再按「核對未知請求…」。'),
    'no_resolvable_unknown_request': ErrorText('目前沒有可以人工核對的未知請求，或本機狀態已變更。', '請重新按「核對未知請求…」。'),
    'finished_request_unmappable': ErrorText(
        '已結束但結果未知的請求，無法從本機紀錄唯一對應到一個帳號。', '請保留本機紀錄，不要手動修改；這個情況需要後續版本處理。'
    ),
    'unknown_request_too_recent': ErrorText('這筆未知請求距離最後紀錄尚未滿五分鐘。', '請等待至少五分鐘，確認其他工具已停止，再重新核對。'),
    'unsupported_control_synchronous_mode': ErrorText('本機請求紀錄未使用必要的完整同步模式。', '請保留本機紀錄並檢查環境；這次人工核對未完成。'),
    'user_confirmed_consumed': ErrorText(
        '已由使用者確認消耗；帳號目前處於已知暫停。', '請先在 App 核對額度，再到「進階連線管理」按「核對額度後申請解除已知暫停」。'
    ),
    'local_signout_persistence_failed': ErrorText('本機登出保存失敗，請勿假設已登出。', '請核對官方連線與本機紀錄後再操作。'),
    'network_disabled': ErrorText('尚未同意本次連線。', '請核對官方連線與本機紀錄後再操作。'),
    'plan_scope_missing': ErrorText('此連線沒有訂閱推論權限。', '請核對官方連線與本機紀錄後再操作。'),
    'refresh_required': ErrorText('連線到期，請明確更新或重新授權。', '請核對官方連線與本機紀錄後再操作。'),
    'reauthorization_required': ErrorText('必須重新授權；不會重用不確定的舊憑證。', '請核對官方連線與本機紀錄後再操作。'),
    'http_transport_failed': ErrorText('連線官方模型服務時傳輸失敗（網路／TLS／連線中斷）；不會自動重試。', '請核對官方連線與本機紀錄後再操作。'),
    'deadline_exceeded': ErrorText('官方模型服務在期限內未完成；不會自動重試。', '請核對官方連線與本機紀錄後再操作。'),
    'redirect_rejected': ErrorText('官方模型服務要求轉址；依規則拒絕，不會自動重試。', '請核對官方連線與本機紀錄後再操作。'),
    'invalid_content_type': ErrorText('官方回應的內容類型不符；不會自動重試。', '請核對官方連線與本機紀錄後再操作。'),
    'compressed_response': ErrorText('官方回應使用不支援的壓縮；不會自動重試。', '請核對官方連線與本機紀錄後再操作。'),
    'stream_byte_limit': ErrorText('官方回應超過大小限制；不會自動重試。', '請核對官方連線與本機紀錄後再操作。'),
    'invalid_catalog': ErrorText('官方模型清單格式驗證未完成；不會自動重試。', '請核對官方連線與本機紀錄後再操作。'),
    'duplicate_model': ErrorText('官方模型清單含重複項目，已拒絕；不會自動重試。', '請核對官方連線與本機紀錄後再操作。'),
    'invalid_credential': ErrorText('本機存取憑證格式不符；不會自動重試。', '請核對官方連線與本機紀錄後再操作。'),
    'credential_diagnosis': ErrorText('官方回應 401：存取憑證未被接受；請重新授權，不會自動重試。', '請核對官方連線與本機紀錄後再操作。'),
    'grant_blocked': ErrorText('官方回應 403：此連線未被授予所需權限；不會自動重試。', '請核對官方連線與本機紀錄後再操作。'),
    'transient_blocked': ErrorText('官方服務暫時不可用（503 或使用量暫不可用）；不會自動重試。', '請核對官方連線與本機紀錄後再操作。'),
    'eligibility_blocked': ErrorText('官方表示此帳戶目前不符合訂閱共用資格；不會自動重試。', '請核對官方連線與本機紀錄後再操作。'),
    'quota_paused': ErrorText('官方表示方案用量已達上限；已暫停，不切換付費 API。', '請核對官方連線與本機紀錄後再操作。'),
    'configuration_blocked': ErrorText('官方表示此路由不受支援；不會自動重試。', '請核對官方連線與本機紀錄後再操作。'),
    'invalid_request': ErrorText('官方表示此請求能力不受支援；不會自動重試。', '請核對官方連線與本機紀錄後再操作。'),
    'models_http_bad_request': ErrorText('官方模型服務回應 400；不會自動重試。', '請核對官方連線與本機紀錄後再操作。'),
    'models_http_not_found': ErrorText('官方模型服務回應 404；不會自動重試。', '請核對官方連線與本機紀錄後再操作。'),
    'models_http_rate_limited': ErrorText('官方模型服務回應 429；不會自動重試。', '請核對官方連線與本機紀錄後再操作。'),
    'models_http_server_error': ErrorText('官方模型服務回應 5xx；不會自動重試。', '請核對官方連線與本機紀錄後再操作。'),
    'models_http_other': ErrorText('官方模型服務回應其他非成功狀態；不會自動重試。', '請核對官方連線與本機紀錄後再操作。'),
    'operation_failed_plan': ErrorText('官方模型服務作業未完成（未列入固定分類的本機檢查）；不會自動重試。', '請核對官方連線與本機紀錄後再操作。'),
    'operation_failed_auth': ErrorText('本機連線授權檢查未完成（未列入固定分類）；不會自動重試。', '請核對官方連線與本機紀錄後再操作。'),
    'operation_failed_local': ErrorText('本機檔案或儲存作業未完成；不會自動重試。', '請核對官方連線與本機紀錄後再操作。'),
    'history_confirmation_required': ErrorText('請先確認此時段的實際契約與日期歸屬。', '請核對並勾選時段確認。'),
    'history_expiry_invalid': ErrorText('請填寫有效到期年月 YYYYMM。', '請核對契約到期年月。'),
    'history_date_invalid': ErrorText('請明確填寫有效 YYYY-MM-DD 日期。', '請核對時段起迄日期。'),
    'history_session_invalid': ErrorText('時段驗證失敗。', '請核對實際契約、交易日與起迄時間。'),
    'history_session_limit': ErrorText('單次最多 128 個明確時段。', '請移除多餘時段後再加入。'),
    'history_session_duplicate': ErrorText('這個時段已加入。', '請核對已加入的時段清單。'),
    'history_session_day_overlap': ErrorText('同契約交易日的時段不可重複或重疊。', '請核對已加入的時段清單。'),
    'history_session_overlap': ErrorText('同契約時段不可重疊。', '請核對時段起迄時間與收盤端點。'),
    'history_file_required': ErrorText('請選擇本機 CSV 或 RPT 檔案。', '請重新選取歷史逐筆資料檔。'),
    'history_sessions_required': ErrorText('請先加入至少一個已確認時段。', '請核對時段並加入清單後再匯入。'),
    'operation_failed': ErrorText('作業失敗，未能完成。', '請保留現有資料，核對狀態後再操作。'),
    'validation_failed': ErrorText('輸入驗證失敗，作業未完成。', '請選擇資料並核對輸入、同意與確認欄位。'),
    'market_data_invalid': ErrorText('市場資料驗證失敗。', '請核對資料格式與週期，保留原檔。'),
    'restore_refresh_failed': ErrorText('還原登入時更新連線失敗。', '請重新登入 ChatGPT；不會自動重試。'),
    'refresh_endpoint_unreachable': ErrorText('目前離線，登入仍保留', '請在恢復連線後更新登入。'),
    'authorization_cleanup_failed': ErrorText('授權收尾階段未完成。', '請等待背景程序停止，再核對連線並重新登入。'),
    'startup_sqlite_old': ErrorText('無法啟動：資料庫引擎版本過舊。', '請安裝含 SQLite 3.51.3 或更新版本的 MarkAuto 安裝包。'),
    'startup_workspace_incompatible': ErrorText('無法啟動：工作區格式與此版本不相容。', '請使用相容版本開啟，或還原相容備份；原資料已保留。'),
    'startup_workspace_busy': ErrorText('無法啟動：工作區正由另一個程序使用。', '請切回既有視窗，或關閉該程序後再啟動。'),
    'startup_failed': ErrorText('程式啟動失敗，原資料已保留。', '請重新安裝相容版本，或還原相容備份。'),
}
# Download/import composition; all historical catalogue entries retain their bytes.
ERROR_TABLE.update(
    {
        'download_import_settings_required': ErrorText(
            '請先設定本次匯入的明確合約與版本化交易日曆。', '填妥合約與日曆，核對下載與匯入同意後重試；也可取消自動匯入，只下載檔案。'
        ),
        'download_import_source_invalid': ErrorText('下載檔案未通過自動匯入的格式、雜湊或資源檢查。', '保留原檔並核對下載結果；目前研究資料不變。'),
        'download_import_failed': ErrorText(
            '下載檔已保留，但自動匯入未完成；原研究資料已保留。', '核對 TMF 合約、完整交易日曆與資料品質後重試；不會自動補齊缺失行情。'
        ),
    }
)
# Explicit update/startup boundary failures; no raw network/OS diagnostics in UI.
ERROR_TABLE.update(
    {
        'update_check_failed': ErrorText('無法取得或驗證新版資訊。', '請檢查網路後重新檢查更新。'),
        'update_metadata_missing': ErrorText('此版本的發布資訊缺少安裝檔驗證資料。', '請稍後重新檢查，或前往官方發布頁。'),
        'update_not_installed': ErrorText('一鍵安裝僅適用已安裝的 Windows 版 MarkAuto。', '請從官方發布頁取得安裝程式。'),
        'update_source_rejected': ErrorText('更新下載來源不在允許的官方發布來源內。', '已中止更新；請重新檢查官方發布資訊。'),
        'update_download_failed': ErrorText('安裝檔下載不完整或無法寫入暫存資料夾。', '請檢查網路及暫存磁碟空間後重試。'),
        'update_download_timeout': ErrorText('安裝檔下載超過等候時間。', '已清除未完成下載；請檢查網路後重試。'),
        'update_download_cancelled': ErrorText('您已取消安裝檔下載。', '未執行安裝；可隨時重新檢查更新。'),
        'update_too_large': ErrorText('安裝檔超過允許的下載大小。', '已中止更新；請核對官方發布內容。'),
        'update_hash_mismatch': ErrorText('安裝檔驗證碼與發布資訊不符。', '已刪除下載檔且不會執行；請重新檢查更新。'),
        'update_shutdown_failed': ErrorText('無法確認程式與自有引擎已正常關閉，更新已中止。', '原版已保留；請等待作業結束後重新開啟程式並重試。'),
        'update_installer_failed': ErrorText('安裝程式回報錯誤，退出碼：{0}。', '更新未完成；請重新開啟原版並核對官方安裝說明。'),
        'update_install_start_failed': ErrorText('無法啟動更新安裝程式。', '原版已保留；請重新開啟程式後重試。'),
        'update_parent_timeout': ErrorText('原程式未在期限內退出，更新已中止。', '未強制結束任何程序；請正常關閉程式後重試。'),
        'update_app_running': ErrorText('仍有 MarkAuto 程序持有安裝鎖，更新已中止。', '請正常關閉所有 MarkAuto 視窗後重試。'),
        'update_restart_failed': ErrorText('安裝完成，但無法自動開啟新版程式。', '請使用桌面或開始功能表捷徑手動開啟 MarkAuto。'),
        'autostart_read_failed': ErrorText('無法讀取開機自動啟動設定。', '請檢查目前 Windows 使用者的登錄權限後重試。'),
        'autostart_write_failed': ErrorText('無法儲存開機自動啟動設定。', '原設定已保留；請檢查目前 Windows 使用者的登錄權限。'),
        'autostart_remove_failed': ErrorText('無法移除開機自動啟動設定。', '設定可能仍啟用；請檢查目前 Windows 使用者的登錄權限後重試。'),
    }
)


class AutostartError(RuntimeError):
    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


ERROR_LABELS = {code: text.explanation for code, text in ERROR_TABLE.items()}


# The catalogue is the sole code list. Keep public table keys plain strings.
ErrorCode = Enum('ErrorCode', {code.upper(): code for code in ERROR_TABLE}, type=str)

# ErrorText is still publicly re-exported by the desktop catalogue module.
ErrorText.__module__ = 'quantlab.desktop_errors'
