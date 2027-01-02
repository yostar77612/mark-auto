"""M4a explicitly confirmed updates and optional current-user startup."""

ENTRIES = (
    (69, 3086, 'update.installed', '目前版本：{0}'),
    (69, 3087, 'update.latest', '最新版本：{0}'),
    (69, 3088, 'update.published', '發布時間：{0}'),
    (69, 3089, 'update.unknown', '尚未檢查'),
    (69, 3090, 'update.install', '下載並安裝'),
    (69, 3091, 'update.confirm_title', '下載並安裝更新'),
    (
        69,
        3092,
        'update.confirm',
        '下載來源：{0}\n版本：{1}\n驗證碼（SHA256）前 12 碼：{2}\n\n安裝時會關閉本程式，本視窗啟動的引擎及其自動交易會停止。重啟後維持停止新倉，需您手動恢復。\n安裝檔尚未簽章；SHA256 只能確認檔案完整，不能證明發行者身分。\n\n是否下載並安裝？',
    ),
    (69, 3093, 'update.cancel', '取消下載'),
    (69, 3094, 'update.downloading', '正在下載並驗證更新，完成後將關閉本程式並安裝。'),
    (69, 3095, 'update.cancelled', '已取消更新；既有程式、設定與工作區保持完整。'),
    (69, 3096, 'update.ready', '下載已驗證，正在等候程式乾淨關閉。'),
    (
        69,
        3097,
        'update.manual',
        '「檢查更新」只核對版本；有新版本時可按「下載並安裝」，經使用者確認後下載並核對 SHA256，安裝前會關閉本程式。安裝檔尚未簽章，SHA256 只能確認檔案完整，不能證明發行者身分；也可前往發布頁下載安裝。',
    ),
    (69, 3098, 'autostart.enable', '開機時自動啟動 MarkAuto'),
    (
        69,
        3099,
        'autostart.hint',
        '只開啟程式，重啟後仍停止新倉，需手動恢復自動交易。交易引擎可要求 Windows 避免自動睡眠，但無法阻止手動睡眠、闔上筆電或電池耗盡。電腦睡眠或關機時不會自動交易。',
    ),
    (69, 3100, 'autostart.unavailable', '安裝 Windows 版後可設定開機自動啟動。'),
    (69, 3101, 'autostart.enabled', '已啟用開機自動啟動。'),
    (69, 3102, 'autostart.disabled', '已關閉開機自動啟動。'),
    (69, 3103, 'update.available', '有新版本 {0}，可按「下載並安裝」更新。'),
)
