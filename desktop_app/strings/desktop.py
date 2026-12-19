"""Traditional Chinese feature literals; ordered records preserve the original catalog."""

ENTRIES = (
    (
        0,
        1347,
        'desktop.history_smoke_fixture.tick_csv_header',
        '成交日期,商品代號,到期月份(週別),成交時間,成交價格,成交數量(B+S),近月價格,遠月價格,開盤集合競價\n',
    ),
    (0, 1348, 'desktop.offer_workspace_after_recovery_block.reconciliation_title', '原始作業仍需核對'),
    (
        0,
        1349,
        'desktop.offer_workspace_after_recovery_block.recovery_blocked',
        '原始分析停止紀錄或工作區還原狀態無法安全核對。既有資料未修復、刪除或重送。\n可選擇其他工作區供下次啟動使用；原始帳戶與不可逆紀錄會保留。',
    ),
    (0, 1350, 'desktop.offer_workspace_after_recovery_block.choose_workspace', '選擇其他工作區'),
    (0, 1351, 'desktop.offer_workspace_after_recovery_block.dialog_title', '選擇其他或空白工作區'),
    (0, 1352, 'desktop.offer_workspace_after_recovery_block.unchanged_title', '工作區未變更'),
    (0, 1353, 'desktop.offer_workspace_after_recovery_block.invalid_directory', '所選資料夾未通過安全驗證；原始設定與資料保留。'),
    (0, 1354, 'desktop.offer_workspace_after_recovery_block.configured_title', '下次啟動工作區已設定'),
    (0, 1355, 'desktop.offer_workspace_after_recovery_block.restart_hint', '請重新開啟程式。原始資料未搬移；切換工作區不會清除未知請求或修復不可逆紀錄。'),
    (0, 1356, 'desktop.main.startup_failed', 'MarkAuto 無法啟動'),
    (78, 3629, 'desktop.v2.already_starting', 'MarkAuto 已在啟動中，請稍候'),
    (78, 3630, 'desktop.v2.engine_startup_failed', '無法啟動交易引擎，原資料已保留。請確認沒有其他 MarkAuto 視窗正在執行，稍候再重新開啟。'),
    (78, 3631, 'desktop.v2.already_closing', 'MarkAuto 正在關閉，請稍後再開啟'),
)
