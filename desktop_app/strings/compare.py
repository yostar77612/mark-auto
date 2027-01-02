"""Traditional Chinese feature literals; ordered records preserve the original catalog."""

ENTRIES = (
    (2, 1412, 'compare.saved', '已儲存結果：勾選後比較，點欄名排序'),
    (2, 1413, 'compare.name', '選取／結果名稱'),
    (2, 1414, 'compare.family', '策略家族'),
    (2, 1415, 'compare.parameters', '主要參數'),
    (2, 1416, 'compare.range', '資料範圍'),
    (2, 1417, 'compare.created', '建立時間（台北）'),
    (2, 1418, 'compare.metric', '指標'),
    (2, 1419, 'compare.result', '結果 {0}'),
    (30, 1762, 'compare.overlay.title', '已儲存的樣本內權益與回撤疊圖'),
    (30, 1763, 'compare.overlay.empty', '尚無可顯示的權益資料。'),
    (30, 1764, 'compare.overlay.equity', '權益（基期調整後）'),
    (30, 1765, 'compare.overlay.drawdown', '回撤（自高點下跌的比例）'),
    (30, 1766, 'compare.overlay.value', '{}：權益 {}，回撤 {}'),
    (30, 1767, 'compare.overlay.legend', '{} {} {}'),
    (30, 1768, 'compare.overlay.summary', '{} 組結果｜{} 至 {}｜已略過 {} 筆無效資料'),
    (30, 1769, 'compare.overlay.cap', '最多顯示 {} 組結果，已選取 {} 組。'),
    (
        30,
        1770,
        'compare.overlay.normalisation',
        '採用樣本內每日收盤權益。各組以首筆權益為基準換算成 1.0，首筆權益須為正數。缺漏日期留空，不補值。按左右方向鍵查看各日期。',
    ),
)
