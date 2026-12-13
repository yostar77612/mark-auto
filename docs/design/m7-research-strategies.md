# M7：研究策略分頁（ES10／ES18 每日動作）

Status: PROPOSED（規格由 Claude 撰寫；實作交給 agy；Claude 驗收）. Verification: NOT RUN.
Scope owner decisions: 2026-12-11、2026-12-13 chat（見「使用者已確認的需求」）。
Related: [m6-stock-screener.md](m6-stock-screener.md)（同樣的引擎服務＋IPC＋報價分頁模式）、研究紀錄 `MarkAuto-research/STRATEGY_RECORD_ES10.md`（在 repo 外）。

## Problem

使用者要把研究出來、值得嘗試的策略放進程式裡試用。研究結果（E 軌）是兩個微台（TMF）日線均值回歸模型：

- **ES10**：四條腿依優先順序（均線＋收盤位置、高波動收低只做多、低波動收極端、RSI(2) 超賣超買），每筆風險 3%，停損 2×ATR14，持有 2～4 天。研究回測 2022-06～2026-08：245 筆，扣成本 +60%、成本加倍 +44%、最大回撤 13.6%；**驗收段 2026-09～11 只跑一次：+2.48%、回撤 6.54%**。
- **ES18**：ES10 再加第一優先的「爆量長黑長紅」腿。研究回測 +78%、回撤 15.5%，**沒有驗收段**（只能看前瞻資料）。

現況：

- 兩個模型已移植為純領域模組 [research_strategies.py](../../quantlab/trading/domain/research_strategies.py)（PR #297），並與研究版逐筆比對一致（ES10 245/245、ES18 257/257 筆，期末金額相同）。
- 程式自己的 K 線庫（`market/klines.sqlite3`，永豐 K 棒）已有 `TAIFEX:TMFR1`／`TAIFEX:TXFR1` 的 1 分 K，研究快照就是它的複本。
- 現有的策略框架（[strategies.py](../../quantlab/strategies.py) 五種家族、[strategy.py](../../quantlab/trading/domain/strategy.py) 宣告式規則）表達不了 IBS、ATR 百分位、RSI(2)、分腿出場與風險定量；自動交易路徑被 E1 分 K 證據閘門擋住，研究規則也要求研究出的策略**不自動啟用、不自動放進模擬**。
- 內建官方結算日資料原本只到 202609，PR #296 補到 202611。

## 使用者已確認的需求

| # | 決定 |
|---|---|
| 1 | 把可以嘗試的策略（ES10、ES18）放進程式（2026-12-11） |
| 2 | 規格、實作注意事項、實作規範由 Claude 寫；**實作交給 agy**；完成後 Claude 驗收（2026-12-13） |
| 3 | 不下單、不碰下單路徑；研究策略不自動啟用、不自動放進模擬（研究期間的常設規則） |

## Goals/Non-goals

Goals：

- 在市場頁報價分頁加「研究策略」分頁，顯示 ES10、ES18 **下一個交易日開盤要做什麼**（做多／做空幾口、停損距離、每口風險；或續抱、平倉、不動作）。
- 顯示模型目前的部位（方向、進場日與價、停損價、第幾天／上限）與近一年模型交易（最近 12 筆）及統計。
- 計算完全用程式自己的 K 線庫（TMFR1 日盤），與研究版同一套規則（直接呼叫 `research_strategies.run_model`）。

Non-goals（v1 不做）：

- 不下單、不產生委託、不接自動交易、不接 M3／E1、不寫任何交易狀態。
- 不新增可調參數、不讓使用者改資金（固定「每 100 萬資金」的口數；每口風險照列，使用者可自己換算）。
- 不改 `research_strategies.py`（已驗證凍結）；不改 `KlineStore`；不觸發任何 K 線下載。
- 不用驗收段以外的新資料「調參」：程式只顯示，不回寫研究。

## Design

### A. 資料與結算日

- 價格：`TAIFEX:TMFR1` 日盤 1 分 K（`KlineStore.read`）。**每個日曆日只讀 08:45～13:45 台北時間的區間**（約 365 次小範圍查詢，有索引，避免讀進夜盤；不新增 KlineStore 方法）。只保留 `trade_date` 等於該日的列。
- 視窗：今天往前 `window_start(today, 260)`（約一年），足夠暖機（80 個時段）並留下約 180 個時段的模型交易。
- **當天時段收盤前不算**（`session_closed`：結算日 13:30、平常 13:45）；不然盤中半天的資料會被當成「不足 60% 的跳過日」。
- 結算日來源（聯集）：內建官方資料 `quantlab.taifex_expiries.load_expiries()` 的每列 `expiry_date`（第一次用到時才載入並快取，避免壞檔影響市場終端組裝），加上引擎商品目錄中 TMF 合約的 `InstrumentSpec.expiry`（未來月份），以及第三個星期三後備（從內建資料最後一個月的下一個月到今天台北時間所在月份的下一個月，內建與目錄都沒有的月份補上 `third_wednesday(year, month)`）。在 runtime 組裝，傳給服務一個 `settlement_days()` callable。下次結算 `next_settlement` 取 `> 資料日` 且 `≥ 今天` 的最早結算日。
- 快取：key = (商品, 最後一根 K 棒的 end, 今天日期, 結算日集合)；沒變就直接回傳上一次的 view。

### B. 引擎服務（application）

- [research_strategy_contracts.py](../../quantlab/trading/application/research_strategy_contracts.py)：`ResearchStrategyQuery`、`ResearchStrategyView`、`ResearchStrategyRow`、`ResearchTradeView`（已由 Claude 起草，見 WIP 提交 `f01fd89d`，agy 可依本規格調整，但欄位語意不變）。
- [research_strategy_board.py](../../quantlab/trading/application/research_strategy_board.py)：`ResearchStrategyBoard.view(query)`（已起草）。狀態：
  - `OFFLINE`：沒有 K 線庫。
  - `EMPTY`：沒有任何保留的時段，或讀取失敗（`code` 帶原因）。
  - `ACCUMULATING`：保留時段 ≤ 80（`sessions`／`progress_needed`=81）。
  - `READY`：兩個模型都跑完。
- 每列 `contracts` = `contracts_for(100 萬, 每口風險, 最後收盤價)`，只在 `action == 'ENTER'` 時有值。
- runtime 新檔 `quantlab/trading/runtime/research_strategies.py`（future）：`attach_research_strategies(bundle)`，在 [market_terminal.py](../../quantlab/trading/runtime/market_terminal.py) `attach_terminal` 呼叫完 `attach_sector(bundle)` 後呼叫；設定 `bundle.research_strategies = ResearchStrategyBoard(bundle.kline_store, settlement_days, now)`。[bootstrap.py](../../quantlab/trading/runtime/bootstrap.py) `RuntimeBundle` 加欄位 `research_strategies: object | None = None`。

### C. IPC

- [protocol.py](../../quantlab/trading/runtime/protocol.py)：`Operation.RESEARCH_STRATEGIES = 'RESEARCH_STRATEGIES'`；`Request.research_strategy: ResearchStrategyQuery | None = None`（放在最後，保持既有欄位順序）；`Response.research_strategy: ResearchStrategyView | None = None`（同樣放最後）；`__post_init__` 檢查 operation 是 RESEARCH_STRATEGIES 時 query 型別正確；`register(ResearchStrategyQuery, ResearchStrategyView, ResearchStrategyRow, ResearchTradeView)`。
- [server.py](../../quantlab/trading/runtime/server.py) `_dispatch`：`bundle.research_strategies` 為 None 時回 `ResearchStrategyView(query.instrument_id, 'OFFLINE')`，否則回 `board.view(query)`。
- [ipc.py](../../quantlab/trading/runtime/ipc.py)：`IpcFacade.request` 的**明確參數清單**加 `research_strategy`，並傳進 `Request(...)`；新增方法 `research_strategies(query) -> ResearchStrategyView`，回應型別不對就 `DomainError('validation_failed', 'missing research strategy view')`。
- [contextnavigation.py](../../quantlab/trading/application/contextnavigation.py)：加 `research_strategies(query)` 轉送（照 `screener` 的寫法）。

### D. UI

- [market_terminal_widgets.py](../../desktop_app/features/trading/market_terminal_widgets.py) `build_terminal`：在「選股」分頁之後加第 5 個分頁 `host.research = ResearchStrategyPanel(host)`，分頁名稱 `research.tab_label`（「研究策略」，不加下拉符號）。
- 新檔 `desktop_app/features/trading/research_strategy_panel.py`（future），結構比照 [screener_panel.py](../../desktop_app/features/trading/screener_panel.py)：`PendingRequests`／`_Result`／`start_request` 非同步取資料、`showEvent` 啟動計時器（60 秒）並立即刷新、`hideEvent` 停止、只畫最新一次請求的結果。
- 版面（由上而下）：
  1. 兩個互斥按鈕「ES10 四腿」「ES18 五腿」（objectName `research_strategy_es10`／`research_strategy_es18`），預設 ES10。
  2. 資料列（`research_info`）：`微台近月 TMFR1 日盤 · 資料到 {date}（{n} 個交易日） · 下次結算 {date}（當天 13:25 前平倉）`；`stale` 為真時（非盤中且今天與 `data_date` 相差超過 4 個日曆天）於尾端加上 ` · 資料可能不是最新，請確認 K 線已更新`；OFFLINE／EMPTY／ACCUMULATING 顯示對應說明（ACCUMULATING 顯示 `{n}/{needed}`）；有 `code` 時加 `原因：{code}`。
  3. 動作列（`research_action`，粗體）：依 `session_in_progress` 加上前綴「`今日開盤（已開盤）：`」（盤中，今天 08:45～13:45 已有分 K 但未收盤）或「`下一個開盤：`」（非盤中），其後為：
     - ENTER（≥1 口）：`{做多／做空} {contracts} 口（每 100 萬資金，每筆風險 3%） · 停損距離約 {stop} 點 · 每口風險約 {risk} 元 · 依據：{腿名}`
     - ENTER（0 口）：`{做多／做空}訊號，但每 100 萬資金不足 1 口（每口風險約 {risk} 元，超過資金 3%；約需 {capital_wan} 萬元資金才做 1 口） · 停損距離約 {stop} 點 · 依據：{腿名}`
     - EXIT：`平倉{多單／空單}（{原因}）`
     - HOLD：`續抱{多單／空單}（第 {held}／{max} 天） · 停損 {stop}`
     - NONE：`不動作`
  4. 部位列（`research_position`）：有部位時 `模型部位：{方向}，{進場日} 進場 {進場價}，停損 {停損價}`；沒有則 `模型部位：空手`。
  5. 近一年統計（`research_summary`）：`近一年模型交易 {trade_count} 筆，獲利 {win_count} 筆，合計每口 {net_points} 點（含滑價、未含手續費稅）`。
  6. 交易表（`research_strategy_trades`，最近 12 筆，新的在上）：進場日、出場日、方向、依據（腿名）、點數、出場原因；點數正負用既有漲跌色（`host.colours`）。
  7. 固定說明（`research_note`，自動換行）：研究回測與驗收段數字（見 Problem）＋「研究模型，只顯示建議動作，不會自動下單；請自行判斷。」
- 腿名：leg1「均線＋收盤位置」、leg2「高波動收低」、leg3「低波動收極端」、leg4「RSI(2) 超買超賣」、leg5「爆量長黑長紅」。
- 出場原因：rule_exit「收盤突破前高／跌破前低或 RSI 回中」、max_hold「持有到期」、stop「停損」、stop_gap「跳空停損」、settlement_forced_close「結算日平倉」、skipped_session_exit「資料缺漏平倉」。
- 數字格式：點數以千分位整數顯示（四捨五入，`ROUND_HALF_UP`；統計與交易表帶正負號，0 顯示 `0`）；價格用既有 `market_terminal_rows.price_number`；金額千分位；**負號用 ASCII `-`**。
- 全部字串用 `ui_text` key（`research_strat.*`），新模組 `desktop_app/strings/research_strategies.py`，orders 從 `(78, 3466)` 開始連號，登記到 [translation_parts.py](../../desktop_app/strings/translation_parts.py) `PARTS` 最前面。

### E. 失敗行為

- K 線庫讀不到：`EMPTY`＋原因碼，分頁其他區塊清空，不影響報價、選股、族群頁。
- 內建結算日資料載入失敗：第一次用到時才載入（組裝階段不拋錯），失敗時顯示 `EMPTY`＋原因碼 `settlement_days_unavailable`。
- 引擎沒連線或 IPC 失敗：資料列顯示「讀取失敗」，保留上一次畫面。
- 結算日資料缺月份：模型仍照跑（沒有結算日就當一般日），資料列照常；這是已知限制，記在 Rollout。

### F. 考慮過但不採用

- **放進策略精靈／自動交易**：自動交易路徑需要 E1 分 K 證據才能建置，研究規則也禁止自動啟用；本版只顯示建議動作。
- **新增 `KlineStore.read_session()`**：可以少查詢次數，但要改共用儲存元件；逐日 08:45～13:45 查詢已夠快。
- **用 `read_daily`**：它把夜盤一起併成一根日 K，且結算日沒有 13:30 截斷，規則會跟研究版不同。

## 實作規範（給 agy）

1. 分支 `agy/research-strategies-panel`，工作樹 `.worktrees/agy-scalp`；基底已含 PR #297 的領域模組、Claude 起草的契約與服務（`f01fd89d`）與本規格。完成後 push 並開 PR 到 `main`（PR #297 合併前，PR 會連帶顯示它的提交，這是正常的）。**不得 merge**。
2. **不得修改** `quantlab/trading/domain/research_strategies.py`（已逐筆驗證凍結）；若發現它的問題，寫進 PR 說明，交給 Claude。
3. 不改 `KlineStore`、不改任何下單路徑、自動交易、M3／E1、G3 檔案與 saved-candidate profile；不新增網路請求；測試不連網。
4. 層次：domain ← application ← runtime；UI（`desktop_app`）只能 import application 的契約，不 import domain 或 runtime。函式內的區域 import 必須有原因註解（`test_import_graph`）。
5. 金額與價格一律 `Decimal`；跨 IPC 的型別全部是 frozen dataclass，並在 `protocol.py` `register(...)`。
6. 字串：只能用 `ui_text` key；新字串模組 orders 連號；完成後跑 `python tools/repin_baselines.py --write`（會補 inventory 與字串 catalog 的基準）。**`tests/fixtures/r7_base.json` 等鎖定基準檔不可手改**；若測試要求改，停下來寫進 PR，由 Claude 處理。
7. 每一個新的 objectName 與 accessibleName 都要設；不得改動既有 objectName。
8. Commit 訊息與 PR 說明用英文；PR 說明列出：改了哪些檔、測試結果（指令與數量）、任何偏離本規格之處。
9. 用主工作區的 `C:/Users/Mark/Desktop/Mark auto/.venv/Scripts/python.exe` 跑測試（系統 Python 的 SQLite 版本不夠），環境變數 `QT_QPA_PLATFORM=offscreen`、`PYTHONUTF8=1`；`unittest discover` 不要加 `-t`。

## 實作注意事項（過去踩過的坑）

1. **`IpcFacade.request` 參數是明確清單**：新欄位沒加進去，請求會靜默送出 None（M5 #206、M6 都踩過）。一定要用真實的 `ContextIpcFacade` → `_dispatch` 路徑測（照 `tests/test_runtime_context_client_v2.py` 的 `ScreenerTransportTests`）。
2. **`contextnavigation.py` 的轉送**也要加，並測 `CompositeFacade` 轉送（`test_context_navigation_v2` 類型的測試）。
3. **codec 只解碼已註冊的型別**：漏了 `register(...)` 會在執行期丟 `unregistered DTO`。巢狀型別（`ResearchStrategyRow`、`ResearchTradeView`）也要註冊。
4. `Request`／`Response` 新欄位**放最後、要有預設值**，不要動既有欄位順序（既有呼叫用位置參數）。
5. **當天未收盤的時段不能進模型**，否則會被當成「資料缺漏的跳過日」，觸發「資料缺漏平倉」和取消進場。測試要涵蓋盤中呼叫。
6. **結算日**：`load_expiries()` 屬於基礎設施層，只能在 runtime 組裝時 import，不能從 application import（層次規則）。
7. **字串禁用字元**：`test_m1_ui_defects` 禁止 U+25B8、U+25BE、U+2212；負號用 `-`。
8. **新模組要登記**：`tools/repin_baselines.py --write` 會加 `docs/analysis/08_REFACTOR_INVENTORY.md` 的列；沒登記 `test_layer_gate` 會失敗。
9. **Qt 測試**：在 offscreen 下建立面板、餵假的 view 呼叫 `render_view`，不要真的開引擎；不要用會搶焦點的操作。Linux CI 的 PySide6 曾在 `qWait` 段錯誤（E1 筆記），避免在新測試裡長時間 `qWait`。
10. **cp950**：本機跑 `test_repo_layout` 要 `PYTHONUTF8=1`；所有檔案寫成 UTF-8、LF。
11. `ruff check` 與 `ruff format --check` 都要過（專案設定在 `pyproject.toml`）。
12. 介面上顯示的模型口數、每口風險都要標明「每 100 萬資金」「研究模型」，避免被誤認為帳戶實際部位。

## Safety constraints (live trading disabled, G3, OOS/budget)

- 正式下單維持停用；本功能**只讀、只顯示**，不新增也不改動任何下單、模擬下單或自動交易路徑。
- G3 檔案與 saved-candidate profile 區塊不動（清單見 [CONTRIBUTING.md](../CONTRIBUTING.md)）。
- 研究驗收段已用完：程式顯示的是之後的前瞻資料，不回寫研究、不做任何調參。
- 不讀帳戶、不讀憑證；金額運算維持 Decimal；所有 timeout 不變。

## Test plan

- 契約：每個 dataclass 的驗證（狀態、動作、腿名、原因、方向、非負數）。
- 服務（假 store，合成分 K）：OFFLINE／EMPTY／ACCUMULATING／READY；只讀 08:45～13:45；**盤中呼叫時不含當天**；G1 情境（盤中 `session_in_progress=True`、收盤後 `False`、資料過舊 `stale` 邊界與長假盤中優先於 `stale`、夜盤 K 棒不算今天已開盤、`next_settlement >= 今天`）；結算日 13:30 截斷與 13:29／13:31 跨收盤快取失效；快取（store 沒新資料不重算、今天首根分 K 進來即失效）；讀取失敗回 EMPTY＋原因碼；`contracts` 只在 ENTER 有值且等於 `contracts_for`。
- 服務結果與 `run_model` 一致：同一組合成資料直接跑 `run_model`，比對 action、position 與交易。
- runtime：`attach_research_strategies` 設定 `bundle.research_strategies`；結算日 = 內建資料 ∪ TMF 合約到期日。
- IPC：真實 `ContextIpcFacade` → `_dispatch` 往返型別正確；`bundle.research_strategies` 為 None 回 OFFLINE；`contextnavigation` 轉送。
- UI（offscreen）：分頁存在且在「選股」之後；按鈕切換 ES10／ES18；四種動作文字；四種狀態說明；交易表欄位與顏色；說明文字；objectName／accessibleName；無禁用字元。
- 跑 `tools/affected_tests.py` 列出的模組、`tools/check_layers.py`、ruff、`repin_baselines.py`；推送前跑完整 `python -m unittest discover -s tests`（記下本機已知的主機專屬失敗）。

## 驗收標準（Claude 驗收時逐條檢查）

1. 規格每一節都實作；偏離處在 PR 說明中有理由。
2. 用研究快照（程式 K 線庫的複本）餵服務：ES10／ES18 的 action、position、最近交易與直接呼叫 `run_model` 的結果一致；資料日期與交易日數正確。
3. 盤中、收盤後、結算日、資料缺漏日四種時間點的行為正確。
4. IPC 往返、轉送、OFFLINE 行為正確；沒有任何下單相關的 import 或呼叫。
5. 全部測試、層次檢查、ruff 通過；CI 全綠；獨立 QA PASS。
6. 打包安裝後，在已安裝的程式中用 UIA 確認分頁、文字與數字（不搶焦點）。

## 實機驗收後修正

- **H1（背景 K 線同步）**：`MarketTerminalService` 新增 `keep_synced(instruments)` 與 `self.background`（預設空 tuple），只保持 K 線同步、不訂閱即時報價、不出現在自選。第一次連線在 `history.connected(...)` 後以較低優先序（50）請求 365 天歷史；斷線重連時與 `subscriptions` 合併去重交給 `history.reconnected(...)`；收盤後在 `history.after_close(...)` 之後另外處理，條件為台北時間平日 13:50 之後、當日 `trading_day` 為真、且同一交易日只補一次，強制補抓當日 `08:45～13:46`（期貨日盤時段，`force=True`），不改動共用 `history_sync.py`。`attach_research_strategies` 在 `bundle.market_terminal` 存在時自動呼叫 `keep_synced((watch_future('TMFR1'),))`。
- **H2（小區塊可捲動版面與交易表最小高度）**：`ResearchStrategyPanel` 保留頂部 ES10／ES18 按鈕列固定，將資料列、動作、部位、統計、交易表、固定說明放進 `QScrollArea`（`objectName='research_scroll'`、`widgetResizable=True`、關閉水平捲軸），文字標籤維持自動換行且垂直策略不壓縮，交易表依表頭與列高動態計算最小高度（至少可顯示 6 列，不寫死像素），避免在左上報價分頁區被截斷。

## Rollout/Verification status

1. PR #296：結算日資料更新（Claude）。
2. PR #297：領域模組（Claude），已與研究版逐筆一致。
3. 本規格＋實作：agy 在 `agy/research-strategies-panel` 實作，Claude 驗收、獨立 QA、CI 全綠後合併，再打包安裝並實機檢查。

已知限制：內建結算日資料需要定期用 `tools/update_taifex_expiries.py` 更新；內建資料之後的月份，先用引擎商品目錄的 TMF 到期日（只有尚未到期的合約），沒有的月份用第三個星期三補上（遇到假日調整的月份會不準，直到內建資料更新）。
回退：本功能獨立，可整個 revert；不影響其他分頁。

Implementation: IMPLEMENTED (PR #299 + this follow-up). Automated verification: PASS (independent QA on #299). Real-App visual check: PENDING.
