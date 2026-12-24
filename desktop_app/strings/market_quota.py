"""Why market-wide quotes or downloads are slower or paused: the broker's daily market-data traffic."""

ENTRIES = (
    (78, 4300, 'market_quota.slowed', '為了讓今天的行情流量用到收盤，報價改為每 {0} 秒更新'),
    (78, 4301, 'market_quota.paused', '今天的行情流量快用完，全市場報價先暫停；自選報價照常更新，預計 {0} 恢復'),
    (78, 4302, 'market_quota.no_data', '券商沒有回傳報價，稍後自動重試'),
    (78, 4303, 'market_quota.downloads_held', '行情流量吃緊，選股的 K 線下載先暫停；收盤後或流量恢復後自動接續'),
)
