# M9：DS18 當沖研究模型策略（微台 1 分 K，永豐模擬）

Status: PROPOSED（規格由 Claude 撰寫；實作與自我檢查交給 agy；Claude 驗收，再由獨立 QA 把關）. Verification: NOT RUN.
Scope owner decisions: 2026-12-14 chat（見「擁有者決定」）。
Related: [m8-research-model-strategies.md](m8-research-model-strategies.md)（研究模型策略框架、獨立資金與風控、合約換月處理，本規格全部沿用）、研究紀錄 `MarkAuto-research/LOCK_D.md`、`holdout_ledger.md`（D-H1 段）、研究程式 `MarkAuto-research/scripts/scalp/`（在 repo 外）。

## Problem

D-SCALP 當沖研究找到的最佳候選 DS18（試驗 D-0043）沒有通過全部研究門檻（差「回到前高 ≤ 92 天」與多重測試校正兩項），但：

- 改用小台成本重算時夏普值 1.38，成本加倍仍賺錢；
- 擁有者破例授權後，在從沒用過的保留段 D-H1（2026-09-01～11-30，TMFR1）只跑一次：微台成本 +6.91%、回撤 1.29%、PF 2.19，通過 LOCK_D §十的 TMF 標準。但那段是跌勢，獲利大多來自 11 月的空單。

擁有者決定把 DS18 接上永豐模擬做前瞻觀察（「DS18 排在 M8 之後做」）。M8 已經建好研究模型策略框架（ES10／ES18，日線、留倉），DS18 是第一個**當沖、1 分 K、當天平倉**的研究模型。

## DS18 規則（凍結參數 D-0043，逐字沿用研究版）

研究程式：`scripts/scalp/families_b9b.py` 的 `_prepare_ds18_entries`（DS18_FROZEN）與 `scripts/scalp/engine.py` 的 `run_backtest`。參數：`vol_m = vol_a = 5.5`（bps）、`z_m = 5.5`、`z_a = 2.0`、`stop_mult = 10`、`morning_max_hold = 95`。

日盤每根 1 分 K（`minute_idx` = 距 08:45 的分鐘數，`mins_to_close` = 當日日盤長度 − minute_idx；一般日 300 分、結算日 285 分）：

- `med[t]`：同一個日盤內、到第 t 根為止最近 60 根 `high − low` 的中位數（至少 10 根，不足為無效）。`med_bps = med / close × 10000`。
- `o0` = 當日第一根開盤價；`run_hi`／`run_lo` = 到第 t 根為止的最高／最低；`pos = (close − run_lo) / (run_hi − run_lo)`。
- **早盤腿**：第 45 根（09:30 那根）收盤時，若 `med_bps ≥ 5.5`：`close − o0 ≥ 5.5 × med` 且 `pos ≥ 0.75` → 做多；`close − o0 ≤ −5.5 × med` 且 `pos ≤ 0.25` → 做空。最多持有 95 根。
- **午盤腿**：當天第一根同時滿足 `minute_idx ≥ 142`、`120 ≤ mins_to_close ≤ 150`、`med_bps ≥ 5.5`、`close < o0 − 2.0 × med`、`pos ≤ 0.30` 的 K 棒 → 做空（每天最多觸發一次），持有到收盤前強制平倉。
- 同時只能有一個部位；早盤部位還在時午盤訊號不進場。

研究引擎的成交規則（`engine.py` 檔頭）：

- 訊號在第 t 根收盤成立 → 第 t+1 根開盤以市價進場，加 1 點不利滑價；訊號 K 棒 index ≥ 10；進場 K 棒 `mins_to_close` 必須 > 30。
- 停損價 = 進場成交價 − 方向 × 10 × `med[t]`，往遠離進場價的方向取整到跳動單位。
- 停損：觸及即出場，以停損價加 1 點不利滑價成交；跳空穿越（進場後的 K 棒開盤已越過停損）以開盤價加滑價成交。
- 持有上限（早盤 95 根）：在 K 棒收盤判定，下一根開盤出場。
- 強制平倉：`mins_to_close ≤ 5` 那根的開盤出場（一般日 13:40、結算日 13:25）。
- 口數：每筆風險 1%（停損距離 × 乘數 × 口數 + 來回手續費稅 + 來回滑價 ≤ 1% 資金），保證金（15%）不超過資金一半，取整數口。

## 擁有者決定與技術決定

| # | 決定 |
|---|---|
| D1（擁有者 2026-12-14） | DS18 排在 M8 之後，接上永豐模擬；正式下單維持關閉，啟用由擁有者自己按。 |
| T1（Claude） | 商品用**微台近月 TMF**。程式的自動交易目前只支援微台；小台需要擴充商品清單、費用與保證金，留到考慮實盤時另案處理。模擬成交不收真錢，研究也是用微台成本。 |
| T2（Claude，比照 M8 的 D3） | 沿用 M8 的研究模型獨立資金與風控：DS18 預設資金 1,000,000（與研究相同），範圍 500,000～10,000,000；單日虧損上限 10%；平台 10 萬元等上限不放寬。 |
| T3（Claude） | DS18 的口數規則是**每筆 1% 風險**（研究規則）。平台 `RiskPolicy.trade_fraction` 只允許 0.02／0.03 且不得修改，所以 DS18 的策略表單 `risk_fraction` 存 0.02 作為**上限檢查**，實際口數由模型的 1% 規則決定（必然在 2% 上限內）。 |
| T4（Claude） | 與 M8 相同，同一期貨帳戶同時只能有一個啟用中的研究模型策略。DS18 是當沖、ES 是留倉，同時啟用會在同一商品上互相干擾（既有規則也拒絕反向新倉）。 |
| T5（Claude） | 結算日不交易。既有 `resolve_tmf_near` 在結算日拒絕新倉；研究有交易結算日，這是保守的差異，寫進說明。 |
| T6（Claude） | 強制平倉沿用引擎既有的當沖時窗：微台 13:35 起（比研究的 13:40 早 5 分鐘），保守差異。 |

## Goals／Non-goals

Goals：

- 策略頁「從研究模型建立」可選 DS18（微台近月、1 分 K、當沖、資金預設 1,000,000、最多口數預設 5），之後走既有流程：驗證 → 研究（程式內重放）→ 啟用。
- 啟用後在永豐模擬：每根完成的 1 分 K 收盤依 DS18 規則判斷，成立就立刻送進場單；停損價由模型決定；早盤腿 95 根後出場；收盤前強制平倉；當天絕不留倉。
- App 版的訊號與研究版逐筆一致（同一份分 K 輸入時）。

Non-goals：

- 小台、正式下單、夜盤、加碼、反手、改參數（只開放資金與最多口數）。
- 改動 ES10／ES18 的任何行為。
- 改動研究程式或研究紀錄。

## Design

### 1. 領域模組（純函式，可逐筆比對）

新增 `quantlab/trading/domain/intraday_models.py`：

- 型別：`IntradayBar`（minute_idx、open、high、low、close）、`IntradaySession`（trade_date、settlement、session_minutes、bars）、`IntradaySignal`（side、leg、stop_distance、max_hold_bars）、`IntradayTrade`（與 ES 的 `ModelTrade` 同欄位概念）。
- `ds18_signal(session, t) -> IntradaySignal | None`：只看第 0..t 根，逐字實作上面的規則（含 `med` 的「同一日盤、最近 60 根、至少 10 根」中位數）。
- `run_ds18(sessions, capital, risk_fraction=0.01) -> 結果`：依「研究引擎的成交規則」重放，產生交易清單、損益與回撤，供程式內研究與驗收比對。口數、費用、滑價、取整與 `research_strategies.py` 的 TMF 常數一致（手續費每邊 30、期交稅 0.00002、滑價 1 點、乘數 10、保證金 15%／上限 50%）。
- 數值一律 `Decimal`；中位數對偶數個值取中間兩個的平均（與 pandas 相同）。
- 不得 import application／runtime。

### 2. 策略紀錄（沿用 M8 並泛化）

- `RESEARCH_MODELS` 加入 `'DS18'`。每個模型的固定組合改成一張表（domain）：
  - ES10／ES18：`CUSTOM`、`1d`、min 0／max 5、`risk_fraction` 0.03（行為完全不變）。
  - DS18：`INTRADAY`、`1m`、min 0／max 0、`risk_fraction` 0.02（T3），`instrument_rule` `TMF_NEAR`，最多口數 1～5。
- `validate_strategy_parameters`、`create_strategy`、`deploy` 依這張表檢查；ES 的判斷結果必須與 main 相同。
- 資金範圍與 M8 相同（500,000～10,000,000），預設由 UI 帶入 1,000,000。

### 3. 程式內研究

- `run_research` 的研究模型分支依模型分派：ES 照舊；DS18 從 K 線庫讀最近 120 個交易日以上的 `TAIFEX:TMFR1` 日盤分 K（與 M7／M8 同一個來源與結算日集合；結算日日盤到 13:30），組成 `IntradaySession`，跑 `run_ds18(capital=form.allocation)`，產生 `ResearchResult`（`evidence = 'RESEARCH_MODEL_TRAINING'`，`data_period` 填資料期間）。
- 保留的交易日少於 120 個拒絕（`research_model_data_insufficient`）；dataset_id、指紋與 M8 相同機制（含換月穩定的正規化合約 spec）。

### 4. 盤中執行（引擎既有 1 分 K 自動路徑）

- `automatic.on_completed_bars` 對 DS18 策略（bar_interval `1m`）在每根完成的 1 分 K：
  - 從 `engine.automatic_minute_bars[近月合約]`（同一交易日、final、不完整的不算）組成當日 `IntradaySession`；K 棒缺漏時照實際有的 K 棒計算（與研究版處理缺漏的方式相同：`minute_idx` 依時間、`med` 只用實際存在的 K 棒）。
  - 空手且策略 ACTIVE：`ds18_signal(session, t)` 成立、且進場時間的 `mins_to_close > 30`、當天不是結算日 → 送進場單：方向來自訊號；決策價 = 買用 ask、賣用 bid；停損價 = 決策價 − 方向 × `stop_distance`，往遠離進場價的方向取整；口數 = min(1% 風險口數, 最多口數)，0 口就不送單、記錄原因、**不暫停**。
  - 持有 DS18 部位：早盤腿持有滿 95 根（以進場那根之後完成的 K 棒計）→ 送出場單；停損由既有 `_exit_decision` 的保護性出場處理（`OrderPlan.stop_price`）；強制平倉由既有 `force_exit_window`（INTRADAY、微台 13:35）處理。
  - 午盤腿每天最多一次：當天已經觸發過（不論是否成交）就不再進場；用持久化的評估游標記錄，重啟後不重複。
- 冪等：沿用 `claims.claim_cursor`（策略、版本、商品、`1m`、K 棒結束時間），同一根 K 棒不會評估兩次；任何未知委託結果照既有規則暫停。
- 下單檢查沿用 M8：`submit` 對研究模型策略的方向以本次決策為準（DS18 不經過日線意圖，請設計一個等價、可驗證的方向來源，例如本次評估游標對應的決策紀錄），口數 1～最多口數；風控用研究模型獨立資金（`RiskPolicy(total_budget=allocation, trade_fraction=0.02, daily_fraction=0.10, group_fraction=0.04)`），平台與帳戶層排除研究模型部位（M8 已完成）。
- DS18 不走 M8 的收盤決策（`observe_models`）與開盤派送；ES 不走這條 1 分 K 路徑。

### 5. 介面

- 「從研究模型建立」的模型清單加入 DS18，說明：「DS18 微台當沖（早盤順勢、午盤空頭），1 分 K，當天平倉」；研究紀錄一句：「研究回測 2022-06～2026-08 未通過全部門檻；保留段 2026-09～11 破例只跑一次 +6.9%（跌勢、多為空單）」。
- 選 DS18 時資金預設 1,000,000、最多口數預設 5，名稱預設「DS18 微台當沖」。
- 清單：持有政策顯示「研究模型 DS18（當沖）」；選取說明顯示今天的狀態（等待訊號、早盤進場方向與停損、午盤做空、已平倉、口數不足、結算日不交易）。
- 啟用確認：模型、資金、每筆風險 1%、停損 10 倍分鐘中位波幅、最多口數、13:35 起強制平倉、只在永豐模擬下單、研究紀錄一句、同帳戶只能啟用一個研究模型策略。
- 字串加在 `desktop_app/strings/research_model_strategies.py`，`tools/repin_baselines.py --write` 更新基準。

## 實作注意事項

1. 研究版的 `med` 在同一個日盤內計算，不跨日；不要用 M7／M8 的日 K 序列或 `median_range()`。
2. 研究版訊號用的是 TXFR1（大台連續）價格，App 執行用微台近月自己的分 K。兩者在同一份輸入上必須逐筆一致；不同輸入造成的差異是預期內的，驗收時用同一份 K 線比對。
3. `RiskPolicy` 的驗證與預設值不得修改（T3 的做法就是為了避開它）。
4. 既有當沖路徑（`on_completed_bars`、`_assert_entry_window`、`force_exit_window`、`_force_lot`）對一般策略的行為一字不改；研究模型分支只在 DS18 走。
5. 進場檢查 `_entry_proofs`、`_assert_entry_window` 照舊；13:35 之後不得有新倉。
6. 午盤腿「每天最多一次」必須在重啟後仍成立（持久化），否則重啟可能重複放空。
7. 早盤腿的 95 根要用實際完成的 K 棒數，缺漏的分鐘不算；若 K 棒停止更新（斷線），由既有行情中斷規則暫停新倉，保護性停損仍有效。
8. 日誌與 codec：新欄位一律有預設值並在預設時不寫入（比照 M8 `codec.py` 的做法），舊日誌、ES 的研究指紋與 wire bytes 不得改變。
9. M8 的已知坑（合約換月後 `form.instrument_id` 不在清單、平台風控必須排除研究模型、說明性原因不得擋啟用）全部適用於 DS18，並各自要有測試。
10. 測試只用合成分 K 與既有 fake gateway／clock；不得開啟研究快照或使用者資料庫，不得連線券商。

## 實作規範（給 agy）

沿用 M8 的實作規範（不得 merge；LIVE／LOCAL 一律拒絕並有測試；不得修改 `research_strategies.py`、`history_sync.py`、對帳判斷、`RiskPolicy`、既有風控數字；GitNexus impact／detect-changes；完整測試與靜態檢查；英文 commit 與 PR、繁體中文回覆）。

## Test plan

1. 領域：`ds18_signal` 的早盤多／空、午盤空、`med_bps` 不足、`pos` 不符、warmup、午盤每天一次；`med` 中位數（奇偶數、不足 10 根）；`run_ds18` 的進場滑價、停損取整、停損觸及與跳空、95 根出場、`mins_to_close ≤ 5` 強制平倉、30 分鐘內不進場、1% 口數與保證金上限、一次一個部位。
2. 策略紀錄：DS18 只能 INTRADAY／1m／0..0／TMF_NEAR／risk 0.02；ES 的組合與行為不變（回歸）。
3. 研究：合成分 K 產生 RESEARCHED，`ResearchResult` 與直接呼叫 `run_ds18` 一致；資料不足、來源缺少都拒絕。
4. 盤中：完成 K 棒觸發進場（方向、停損、口數）、0 口不送單不暫停、95 根出場、強制平倉、午盤每天一次且重啟後不重複、同一根 K 棒不重複評估、結算日不進場、13:35 後不進場。
5. 風控隔離：DS18 虧損不觸發平台單日鎖；DS18 單日虧損 ≥ 10% 暫停自動執行；對帳包含 DS18 部位。
6. 安全：LIVE／LOCAL 建立、研究、送單全部拒絕；ES 與 DS18 同帳戶同時啟用被拒。
7. 介面（offscreen）：模型清單含 DS18、預設值、清單與選取說明文字、啟用確認文字、字串來源。

## 驗收標準

- AC1 每條規則有程式與測試，CI 全綠。
- AC2（Claude 驗收時執行）：用研究版 `run_backtest` 與 App 版 `run_ds18` 在同一份分 K 上比對：D-H1 段（36 筆）與研究期（2022-06～2026-08）以同一初始資金、單段連續重放，進出場日期、分鐘、方向、口數、成交價全部一致。
- AC3 ES10／ES18 與其他策略行為不變（既有測試不需修改即通過）。
- AC4 LIVE／LOCAL 不可能經由任何新路徑送單。
- AC5 實機：模擬環境可建立 DS18、研究通過、啟用確認文字正確（Claude 只看不按啟用；若程式在正式環境則只確認按鈕停用）。

## 交付順序

1. **M9-A**：領域模組 `intraday_models.py` 與其測試（純函式，不接引擎）。Claude 驗收時做 AC2 的逐筆比對。
2. **M9-B**：策略紀錄、程式內研究、盤中執行、風控、介面與測試。
3. 安裝與實機檢查（Claude）。

## 已知行為

- **收盤強制平倉後暫停自動執行**：13:35 起依既有當沖語意進入強制平倉時窗並暫停自動執行；下一個交易日需在開盤前確認連線與狀態後，手動按「恢復自動執行」。
- **中途啟動當天不進場**：DS18 仰賴當日開盤（08:45、`minute_idx = 0`）建立 `o0`、`run_hi`/`run_lo` 與盤中波幅基準。若程式在開盤後才啟動或重啟導致快取缺少當日第一根 K 棒，當天不再進新倉（顯示「今日資料不完整（例如中途啟動），今日不進場」，不暫停自動執行）；已持有的部位仍受保護性停損與 13:35 強制平倉保護；95 分鐘（95 根）時間出場**只在自動執行恢復後**才會判定，暫停中（包含重啟後尚未恢復）不執行，部位會抱到 13:35 強制平倉。重啟時部位佔滿風險額度的話，新登入的測試委託會被風險限制拒絕，平倉前無法恢復，因此這種情況下 95 根出場不會發生（M12-C 演練實測）。即使程式在開盤前就啟動，只要當天 08:45 那根 K 棒缺漏或異常，當天也不進場（比研究版保守）；時間後備只用於中途啟動的情況。
- **固定資金計算口數（不複利）**：盤中執行一律以策略表單設定的資金（`allocation`）計算每筆 1% 風險口數，不隨歷史盈虧複利；程式內研究重放（`run_ds18`）則沿用研究版的逐筆權益複利規則。這是執行安全與研究重放之間的已知差異。
