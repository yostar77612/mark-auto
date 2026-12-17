# M11：小台（MXF）模擬自動交易與 DS18 小台固定 1 口

Status: PROPOSED（規格由 Claude 撰寫；實作交給 agy；Claude 驗收，再由獨立 QA 把關）. Verification: NOT RUN.
Scope owner decisions: 2026-12-17 chat（見「擁有者決定」）。
Related: [m8-research-model-strategies.md](m8-research-model-strategies.md)、[m9-ds18-intraday-model.md](m9-ds18-intraday-model.md)、[m10-ds18-research-tab.md](m10-ds18-research-tab.md)、[m2-sinopac-sim-auto-trading-spec.md](m2-sinopac-sim-auto-trading-spec.md)（第 3 節永久安全邊界）。

## Problem

擁有者的實際規劃是「30 萬資金、每次 1 口小台」做 DS18（M10 的唯讀前瞻紀錄已用這個口徑）。但程式的模擬自動交易只認微台：商品清單（`runtime/sinopac_resources.py` `_future_binding` 只綁 TMF 近月／次月）、`domain/strategy.py` 的 `is_tmf`／`resolve_tmf_near`／`TMF_CONSERVATIVE_MARGIN`、`domain/automatic_calendar.py` 的 `calendar_for_instrument`、`domain/costs.py` 單一期貨手續費（`futures_fee_per_contract = tmf_fee_per_contract`）、`application/` 多處 TMF 判斷（約 26 個檔案、121 處）。另外，DS18 以 1 口小台的單筆風險常在資金的 9% 左右（最差曾到 17%），超過平台「單筆 2～3%、單日 10%」。

## 擁有者決定

| # | 決定（2026-12-17） |
|---|---|
| D1 | 做小台模擬自動交易（「1 好」）。正式下單維持關閉（M2 第 3 節）。 |
| D2 | DS18 小台策略在永豐模擬**每次固定 1 口**，不受單筆風險比例上限限制；**該策略單日虧損上限為其資金的 25%**；只限模擬；其他策略風控不變。 |
| D3 | （沿用）擁有者目前還沒有永豐期貨帳戶；程式要先就緒，開戶後才能實際下模擬單。 |

技術決定（Claude）：

| # | 決定 |
|---|---|
| T1 | 小台只開放給**研究模型 DS18**（新變體 `DS18` + 商品 `MXF`）。一般策略精靈、ES10／ES18 仍只用微台，避免擴大影響面。 |
| T2 | 小台合約識別碼比照微台：`MXF:YYYYMM`（`underlying='MXF'`、乘數 50、交易所 TAIFEX）。近月規則與微台相同：結算日前一個交易日起換次月，結算日不開新倉。 |
| T3 | D2 的實作不得修改 `RiskPolicy` 的驗證與預設值。做法：研究模型 DS18-MXF 的風控單位用 `RiskPolicy(total_budget = allocation × 6, trade_fraction = 0.03, daily_fraction = 0.25/6, group_fraction = 0.04)`，等效於「單筆風險上限 18% 資金（只作為異常停損的安全網，回測最差 17%）、單日 25%」；口數固定 1（`parameters.contracts = 1`，送單時檢查 quantity == 1）。研究模型單日鎖（M8 `research_model_daily_locks`）對這個變體用 25%。所有數字集中在 domain 的研究模型規格表。 |
| T4 | 資金：DS18-MXF 預設 300,000，範圍 300,000～10,000,000（小台原始保證金 175,250，當沖減收約 88,000；模擬環境保證金由券商回報，取不到時用保守常數 175,250 並標示）。 |
| T5 | 手續費：新增小台每口手續費設定（預設 40 元／邊，設定頁可改），期交稅同 0.00002。研究成本與 M10 前瞻紀錄一致。 |

## 交付

### M11-A：平台認得小台（不接任何策略）

- 商品清單：期貨帳戶除了 TMF，也綁定 MXF 近月與次月（`sinopac_resources`），spec 欄位比照 TMF；無法取得時 fail-closed 且不影響 TMF。
- domain：新增產品表（TMF：乘數 10、保守保證金 50,000；MXF：乘數 50、保守保證金 175,250），把「只認 TMF」的判斷改成「認得表內的指數期貨」：`is_tmf` 保留原意義，新增 `is_index_future_contract(spec)`、`resolve_near(instruments, calendar, day, root)`（`resolve_tmf_near` 改為呼叫它、行為不變）、`calendar_for_instrument` 支援 MXF（與 TMF 同時段與結算規則）。
- 費用：`FeeSchedule` 支援依產品的期貨每口手續費（TMF 沿用現有設定；MXF 新設定預設 40）；設定頁加一欄「小台每口手續費」。
- 一般策略、手動下單、ES、DS18-TMF 的行為**一字不改**；新程式碼路徑只在 MXF 出現時才生效。所有用到 `is_tmf` 的地方逐一判斷：是「微台限定」就不動，是「期貨通用」才改用新判斷，並在 PR 說明列表。
- 測試：MXF 合約綁定、近月換月與結算日、手續費與稅、日曆、TMF 行為回歸、LIVE／LOCAL 不可能送 MXF 單。

### M11-B：DS18 小台固定 1 口

- 研究模型規格表新增 DS18-MXF 變體（INTRADAY、1m、0..0、`instrument_rule = 'MXF_NEAR'`、固定 1 口、T3 風控、T4 資金範圍、單日 25%）。
- 引擎：M9 的 1 分 K 研究模型路徑支援 MXF（訊號規則不變；停損價取整用小台跳動單位；口數固定 1，0 口情況不存在，但保證金不足時拒單且不暫停）；送單檢查固定 1 口；T3 風控；研究模型資金隔離與平台排除照 M8。
- 程式內研究：DS18-MXF 用 TMFR1 分 K（同指數）跑 `run_ds18(fixed_quantity=1, point_value=50, fee_per_side=設定值)`，與 M10 一致。
- 介面：「從研究模型建立」選 DS18 時可選商品「微台／小台」；選小台時資金預設 300,000、口數固定 1（不可改）、確認文字說明「每次固定 1 口小台、單筆停損可能達資金 9%～17%、單日虧損上限 25%、只在永豐模擬」。
- 測試：建立／研究／啟用／盤中進場與出場、固定 1 口、T3 等效上限（停損風險 18% 以上拒單）、25% 單日鎖、TMF 版 DS18 與 ES 行為不變、LIVE／LOCAL 拒絕。

## 實作注意事項

1. `RiskPolicy` 驗證與預設不得修改（T3 用既有範圍內的參數組合達成）。
2. 正式環境（LIVE）任何新路徑都必須拒絕，並有測試；不得新增或放寬正式下單。
3. TMF 的所有既有行為（含 M8～M10）不變；既有測試不得為了通過而改斷言。
4. M8 的坑全部適用（合約換月、研究模型風控隔離、說明性原因不擋啟用、codec 新欄位預設不寫入）。
5. GitNexus impact／detect-changes；`strategy.py`、`engine.submit`、`automatic_calendar`、`sinopac_resources` 的影響會是 HIGH，PR 說明要列出呼叫者與測試。
6. 不得連線券商、不得開啟使用者資料庫；測試只用合成資料與 fake gateway。

## 驗收標準

- AC1 每一節都有程式與測試，CI 全綠。
- AC2 TMF 路徑行為不變（既有測試不改斷言即通過）。
- AC3 LIVE／LOCAL 不可能經由任何新路徑送單。
- AC4 DS18-MXF 在合成資料上端到端：建立 → 研究 → 啟用 → 盤中進場（固定 1 口）→ 停損／95 根／強制平倉出場；風控數字符合 T3／D2。
- AC5 實機（擁有者開期貨戶前）：設定頁有小台手續費欄位、建立視窗可選小台（模擬環境）；開戶後再做實際模擬單驗證。
