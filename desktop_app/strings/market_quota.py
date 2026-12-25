"""Why market-wide quotes or downloads are slower or paused: the broker's daily market-data traffic and query limits."""

ENTRIES = (
    (78, 3892, 'market_quota.slowed', '流量吃緊，已放慢；爆量警示暫停判斷'),
    (78, 3893, 'market_quota.paused', '流量將滿，暫停更新；預計 {0} 恢復'),
    (78, 3894, 'market_quota.no_data', '券商沒有回傳報價，稍後重試'),
    (78, 3895, 'market_quota.downloads_held', '選股的 K 線下載暫停中，收盤後或額度恢復後自動接續'),
    (78, 3896, 'market_quota.slowed_tip', '為了讓今天的行情流量用到收盤，全市場報價改為每 {0} 秒更新。'),
    (78, 3897, 'market_quota.paused_tip', '今天的行情流量快用完，全市場報價先暫停，預計 {0} 恢復。自選報價不受影響。'),
    (78, 3898, 'market_quota.no_data_tip', '券商沒有回傳報價，先保留上一次的資料，稍後自動重試。'),
    (78, 3899, 'market_quota.rule', '依券商規定，全市場報價最快每 60 秒更新。'),
    (78, 3900, 'market_quota.alert_delay', '族群警示在每分鐘結束後約 40–60 秒才會出現。'),
    (78, 3901, 'market_quota.data_time', '資料時間 {0}'),
    (78, 3902, 'market_quota.no_burst', '目前沒有每分鐘的報價，爆量警示暫停判斷；恢復每 60 秒更新後自動繼續。'),
)
