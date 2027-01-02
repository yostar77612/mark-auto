"""M12-B notices: what happened, whether a position is affected, what to do now."""

ENTRIES = (
    (78, 3996, 'notice.title', '通知'),
    (78, 3997, 'notice.level.urgent', '緊急'),
    (78, 3998, 'notice.level.warning', '警告'),
    (78, 3999, 'notice.level.info', '資訊'),
    (78, 4000, 'notice.recovered', '已恢復：{0}'),
    (78, 4001, 'notice.what.exit_unsent', '該出場的部位還沒送出出場單。'),
    (78, 4002, 'notice.what.exit_unknown', '出場單送出後結果不明，程式不會自動重送。'),
    (78, 4003, 'notice.what.exit_overdue', '已經收盤，當沖部位還沒平掉。'),
    (78, 4004, 'notice.what.order_unknown', '有一筆委託結果不明，程式不會自動重送。'),
    (78, 4005, 'notice.what.ledger_failed', '交易帳本寫入失敗，自動交易已停止。'),
    (78, 4006, 'notice.what.engine_fault', '交易引擎發生錯誤，已停止送出所有委託，包含停損與平倉。'),
    (78, 4007, 'notice.what.engine_stalled', '電腦睡眠或停頓太久，交易引擎已鎖住，不再送出任何委託。'),
    (78, 4008, 'notice.what.broker_disconnected', '券商連線中斷，程式無法送單或查詢部位。'),
    (78, 4009, 'notice.what.reconcile_interrupted', '對帳沒有成功，停損與出場單送不出去；有部位的話，目前沒有保護。'),
    (78, 4010, 'notice.what.market_interrupted', '盤中行情中斷。'),
    (78, 4011, 'notice.what.automatic_paused', '自動交易被暫停，不會再開新倉。'),
    (78, 4012, 'notice.what.strategy_disabled', '策略已停用，不會再開新倉。'),
    (78, 4013, 'notice.what.strategy_evidence_expired', '策略的研究結果已失效，不能自動交易。'),
    (78, 4014, 'notice.what.shadow_stopped', '影子紀錄已停止。'),
    (78, 4015, 'notice.what.backup_failed', '今天的備份沒有完成。'),
    (78, 4016, 'notice.what.background_fault', '背景工作發生錯誤，程式會繼續重試。'),
    (78, 4017, 'notice.what.shadow_entry', '影子紀錄進場，沒有送單。'),
    (78, 4018, 'notice.what.shadow_exit', '影子紀錄出場，沒有送單。'),
    (78, 4019, 'notice.what.simulated_entry', '模擬單進場成交。'),
    (78, 4020, 'notice.what.simulated_exit', '模擬單出場成交。'),
    (78, 4021, 'notice.what.summary_ready', '每日摘要已完成。'),
    (78, 4022, 'notice.what.summary_partial', '每日摘要已產生，但資料不完整，補齊後會更新。'),
    (78, 4023, 'notice.what.unobserved_sessions', '上次關閉後，有交易時段沒有觀測到。'),
    (78, 4024, 'notice.what.engine_silent', '交易引擎沒有回應。'),
    (78, 4025, 'notice.position.yes', '有部位受影響。'),
    (78, 4026, 'notice.position.no', '沒有影響部位。'),
    (78, 4027, 'notice.position.unknown', '無法確認有沒有影響部位。'),
    (
        78,
        4028,
        'notice.action.close_at_broker',
        '先不要在券商端取消或平倉：程式可能同時送單，變成反向部位。券商端部位是 0 就不用平倉。要自己平倉：1. 設定頁的「執行環境」選「券商模擬」'
        '，再按「檢查並關閉引擎」。2. 總覽出現「引擎：已關閉」才繼續，沒看到就停手。3. 到券商端取消還沒成交的委託，再把部位平到 0。4. 關掉'
        '程式再重新開啟；紀錄和券商不同時，自動交易會保持停止。做完之前不要切換環境或重新連線。',
    ),
    (
        78,
        4029,
        'notice.action.check_broker_order',
        '先不要在券商端取消或平倉，只查這筆委託有沒有成交，再回來對帳。要自己平倉：1. 設定頁的「執行環境」選「券商模擬」，再按「檢查並關閉引擎」。'
        '2. 總覽出現「引擎：已關閉」才繼續，沒看到就停手。3. 到券商端取消還沒成交的委託，再把部位平到 0。4. 關掉程式再重新開啟；紀錄和券商'
        '不同時，自動交易會保持停止。做完之前不要切換環境或重新連線。',
    ),
    (
        78,
        4030,
        'notice.action.restart_and_reconcile',
        '引擎已鎖住，現在不會再送單。要平倉：先到券商端取消還沒成交的委託，再把部位平到 0。處理完，設定頁的「執行環境」選「券商模擬」，按「檢查並關'
        '閉引擎」，再關掉程式重新開啟並對帳。引擎關不掉或還是鎖住，就重新開機。',
    ),
    (
        78,
        4031,
        'notice.action.reconnect_broker',
        '先不要在券商端取消或平倉：重新連線後，程式可能馬上送出停損或出場單。先看部位和委託，再重新連線。要自己平倉：1. 設定頁的「執行環境」選「券'
        '商模擬」，再按「檢查並關閉引擎」。2. 總覽出現「引擎：已關閉」才繼續，沒看到就停手。3. 到券商端取消還沒成交的委託，再把部位平到 0。4'
        '. 關掉程式再重新開啟；紀錄和券商不同時，自動交易會保持停止。做完之前不要切換環境或重新連線。',
    ),
    (
        78,
        4032,
        'notice.action.check_broker_position',
        '先不要在券商端取消或平倉：恢復後，程式可能馬上送出停損或出場單。先核對部位，並檢查網路連線。要自己平倉：1. 設定頁的「執行環境」選「券商模'
        '擬」，再按「檢查並關閉引擎」。2. 總覽出現「引擎：已關閉」才繼續，沒看到就停手。3. 到券商端取消還沒成交的委託，再把部位平到 0。4. '
        '關掉程式再重新開啟；紀錄和券商不同時，自動交易會保持停止。做完之前不要切換環境或重新連線。',
    ),
    (78, 4033, 'notice.action.check_connection', '檢查網路與行情連線。'),
    (78, 4034, 'notice.action.prepare_and_resume', '到總覽頁執行「準備今天的自動交易」，再確認恢復。'),
    (78, 4035, 'notice.action.check_strategy', '到策略頁確認是否要重新啟用。'),
    (78, 4036, 'notice.action.rerun_research', '到策略頁重新研究，再部署。'),
    (78, 4037, 'notice.action.check_disk', '檢查磁碟空間，以及檔案有沒有被其他程式佔用。'),
    (78, 4038, 'notice.action.restart_when_flat', '沒有部位時重新啟動程式；一直出現請查看引擎紀錄。'),
    (78, 4039, 'notice.action.read_summary', '到總覽頁查看每日摘要。'),
    (78, 4040, 'notice.action.nothing', '不用處理。'),
    (78, 4041, 'notice.state.waiting', '通知正在啟動'),
    (78, 4042, 'notice.state.recording', '通知運作中'),
    (78, 4043, 'notice.state.unsaved', '通知有顯示，但沒有存檔'),
    (78, 4044, 'notice.state.stopped', '通知已停止，異常不會提醒'),
    (78, 4045, 'notice.state.offline', '通知沒有啟動'),
    (78, 4046, 'notice.reason.journal_failed', '通知檔寫入失敗，請檢查磁碟空間'),
    (78, 4047, 'notice.reason.notice_store_damaged', '通知檔損壞，原檔保留、不會覆蓋'),
    (78, 4048, 'notice.reason.notice_thread_stopped', '背景的通知工作沒有回應'),
    (78, 4049, 'notice.task.market', '行情更新'),
    (78, 4050, 'notice.task.alerts', '警示掃描'),
    (78, 4051, 'notice.task.trading', '交易判斷中斷，停損檢查目前沒有執行'),
    (78, 4052, 'notice.task.broker_query', '券商查詢'),
    (78, 4053, 'notice.task.heartbeat', '帳本寫入權'),
    (78, 4054, 'notice.task.request', '畫面查詢'),
    (78, 4055, 'notice.task.notices', '異常監看'),
    (78, 4056, 'notice.what.quote_interrupted', '持倉合約的報價中斷，程式無法判斷停損，部位目前沒有保護。'),
    (78, 4057, 'notice.what.quote_untraded', '持倉合約最近沒有新的成交價，程式無法判斷停損。'),
    (78, 4058, 'notice.what.exit_unfilled', '出場單已送出，但一直沒有成交，部位還在。'),
    (78, 4059, 'notice.what.exit_partly_filled', '出場單只成交一部分，部位還沒平完；對象後面的數字是「剩餘/全部」數量。'),
    (78, 4060, 'notice.what.exit_left_open', '已經收盤，出場單沒有全部成交，部位沒有平掉。'),
    (
        78,
        4061,
        'notice.action.watch_price',
        '先不要在券商端取消或平倉：有可用的報價時，程式仍可能送出停損。先留意這個合約的價格。要自己平倉：1. 設定頁的「執行環境」選「券商模擬」，再'
        '按「檢查並關閉引擎」。2. 總覽出現「引擎：已關閉」才繼續，沒看到就停手。3. 到券商端取消還沒成交的委託，再把部位平到 0。4. 關掉程式'
        '再重新開啟；紀錄和券商不同時，自動交易會保持停止。做完之前不要切換環境或重新連線。',
    ),
    (
        78,
        4062,
        'notice.action.check_exit_order',
        '先不要在券商端取消或平倉：程式會馬上再送一張，變成反向部位。可以不動，讓這張出場單繼續等成交。要自己平倉：1. 設定頁的「執行環境」選「券商'
        '模擬」，再按「檢查並關閉引擎」。2. 總覽出現「引擎：已關閉」才繼續，沒看到就停手。3. 到券商端取消還沒成交的委託，再把部位平到 0。4.'
        ' 關掉程式再重新開啟；紀錄和券商不同時，自動交易會保持停止。做完之前不要切換環境或重新連線。',
    ),
    (
        78,
        4063,
        'notice.action.watch_next_session',
        '先不要在券商端取消或平倉：下一個交易時段程式可能再送出場單。先核對部位。要自己平倉：1. 設定頁的「執行環境」選「券商模擬」，再按「檢查並關'
        '閉引擎」。2. 總覽出現「引擎：已關閉」才繼續，沒看到就停手。3. 到券商端取消還沒成交的委託，再把部位平到 0。4. 關掉程式再重新開啟；'
        '紀錄和券商不同時，自動交易會保持停止。做完之前不要切換環境或重新連線。',
    ),
    (78, 4064, 'notice.what.position_mismatch', '券商端的部位比程式紀錄多，或方向相反；程式不會替它停損或平倉。'),
    (78, 4065, 'notice.what.quote_limit_locked', '合約鎖漲跌停，停損可能送不出去或無法成交。'),
    (78, 4066, 'notice.what.position_unrecognized', '券商帳戶有程式不認得的合約部位，對帳不會成功；程式不會替它停損，也不會開新倉。'),
    (78, 4299, 'notice.what.exit_rejected', '出場單連續多次被券商拒絕，部位還沒平掉。'),
    (
        78,
        4300,
        'notice.action.check_rejected_exit',
        '請到券商端確認並處理；程式仍會定期重試，先不要直接平倉以免重複下單。要自己平倉：1. 設定頁的「執行環境」選「券商模擬」，再按「檢查並關閉引擎」。'
        '2. 總覽出現「引擎：已關閉」才繼續，沒看到就停手。3. 到券商端取消還沒成交的委託，再把部位平到 0。4. 關掉程式再重新開啟；紀錄和券商不同時，自動交易會'
        '保持停止。做完之前不要切換環境或重新連線。',
    ),
    (78, 4301, 'notice.what.engine_recovered', '交易引擎停頓後已重新取得寫入權，新倉仍暫停。下方為停頓起訖時間（台灣時間）。'),
    (78, 4302, 'notice.what.ledger_usage', '帳本用量已達 50%，達 75% 時只停新倉，出場不受影響。'),
    (78, 4303, 'notice.what.ledger_limit', '帳本用量已達 75%，只停新倉，出場不受影響。'),
    (78, 4304, 'notice.action.check_ledger', '請到設定頁的備份分頁查看帳本用量。'),
)
