# M8：研究模型策略（ES10／ES18 可在策略頁啟用，永豐模擬自動下單）

Status: PROPOSED（規格由 Claude 撰寫；實作與自我檢查交給 agy；Claude 驗收，再由獨立 QA 把關）. Verification: NOT RUN.
Scope owner decisions: 2026-12-14 chat（見「擁有者決定」）。
Related: [m7-research-strategies.md](m7-research-strategies.md)（唯讀研究策略分頁與同一個模型）、[m2-sinopac-sim-auto-trading-spec.md](m2-sinopac-sim-auto-trading-spec.md)（模擬自動交易與安全邊界）、研究紀錄 `MarkAuto-research/STRATEGY_RECORD_ES10.md`（在 repo 外）。

## Problem

M7 把 ES10／ES18 放進市場頁的「研究策略」分頁，但只顯示建議，不能啟用。擁有者看到策略頁是空的，希望這兩個模型「做成策略頁裡真的可以啟用的策略」，在永豐模擬環境自動下單試跑。

現有自動交易引擎已經具備大部分能力：

- 日線策略「收盤做決定、存成待執行意圖、下一個交易日開盤送單」：[daily_execution.py](../../quantlab/trading/application/daily_execution.py)（`observe_daily`／`dispatch_daily`）、[daily_state.py](../../quantlab/trading/application/daily_state.py)（`DailyIntent`）、[runtime/daily_automatic.py](../../quantlab/trading/runtime/daily_automatic.py)（`route_daily`）。
- 保護性停損、到期日出場、持有上限出場：[coordinator.py](../../quantlab/trading/application/coordinator.py) `_exit_decision`，由 [automatic.py](../../quantlab/trading/application/automatic.py) `pump_automatic` 持續執行（暫停中也保護既有部位）。
- 微台近月換月：[strategy.py](../../quantlab/trading/domain/strategy.py) `resolve_tmf_near`（結算日前一個交易日起改用次月，結算日不開新倉）。
- 對帳、暫停／恢復、單日虧損鎖、開盤前檢查、一鍵全停。

但有五個地方不合 ES 模型：

1. 規則只能用宣告式欄位（close、sma5、sma20、return5、volume），表達不了 IBS、ATR 百分位、RSI(2)、分腿出場。
2. 策略方向固定（`StrategyForm.direction` 是單一 `Side`），ES 依訊號做多或做空。
3. 停損是「進場價的固定百分比」，ES 是 2×ATR14 的點數。
4. 期貨口數固定（`StrategyParameters.contracts`，送單時要求剛好等於），ES 依每筆 3% 風險定口數。
5. 平台風控是「共用資金 10 萬、單筆 2～3%、單日 1 萬」。以 2026-12 的波動，ES 一口停損約 4.2 萬元，照現有上限永遠下不了單。

## 擁有者決定

| # | 決定（2026-12-14） |
|---|---|
| D1 | ES10、ES18 都要成為策略頁裡**真的可以啟用**的策略。 |
| D2 | 只在**永豐模擬環境**下單；正式下單維持關閉（沿用 M2 第 3 節的永久安全邊界）。啟用由擁有者自己按，程式不得自動啟用。 |
| D3 | ES 使用**模擬專用的研究模型資金**，預設 2,000,000 元，可修改。照研究規則定口數：每筆風險 3%、保證金不超過資金一半。單日虧損上限另算，為這筆資金的 10%。**原本 10 萬元的平台上限、單筆 2～3%、單日 1 萬只管其他策略，不放寬。** |
| D4 | 規格與驗收由 Claude 負責；**實作與檢查交給 agy**；合併前要有獨立 QA。 |

本規格另外做的技術決定（Claude，依「選最安全的做法」）：

| # | 決定 | 理由 |
|---|---|---|
| T1 | 沿用「同一帳戶、同一商品只能有一個啟用中的策略」的既有規則：ES10 與 ES18 不能在同一個期貨帳戶同時啟用（兩者訊號大量重疊，同時啟用會變成雙倍部位）。 | 既有安全規則，不放寬。 |
| T2 | 模型決策的資料來源是程式自己的 K 線庫 `TAIFEX:TMFR1` 日盤分 K（M7 已在背景同步），與 M7 分頁、研究版完全同一套計算。 | 訊號必須和研究與 M7 顯示一致；不能改用單一月份合約自己拼。 |
| T3 | 實際部位只跟隨模型「從啟用之後」的動作：模型說進場且實際空手才進場；模型已持有但實際沒有部位時**不追單**。 | 避免啟用當下或漏單後追價。 |
| T4 | ES 的單日虧損上限觸發時，沿用既有語意：暫停整個自動執行，保護性出場照常，要擁有者確認後恢復。 | 與其他策略觸發虧損鎖的行為一致。 |
| T5 | 停損在夜盤的處理沿用引擎既有行為，不為 ES 另開夜盤下單路徑。 | 不擴大下單面；研究模型本身只看日盤。 |

## Goals/Non-goals

Goals：

- 策略頁可以「從研究模型建立」ES10 或 ES18 策略（微台近月、日線、研究模型資金、最多口數），之後走既有流程：驗證 → 研究（在程式內重放模型）→ 啟用。
- 啟用後在永豐模擬環境：每天收盤後依模型決定隔天開盤要進場（含方向）、出場或不動作；開盤送單；盤中以模型停損價做保護性出場；結算日、持有上限都有出場。
- ES 的資金、單筆風險與單日虧損用 D3 的獨立額度；其他策略的上限完全不變。
- 策略清單、啟用確認、研究結果、執行狀態都看得出這是研究模型策略與它的依據。

Non-goals（本次不做）：

- 正式環境下單、任何「轉正式」入口（D2）。
- 新的可調參數（停損倍數、持有天數、腿的門檻都固定，與研究一致）；只開放「資金」與「最多口數」。
- 夜盤交易、盤中加碼、反手（持有中出現反向訊號：先等平倉，下一次空手才可能進場）。
- 改動 M7 唯讀分頁的行為（保持原樣，可並存）。
- 改動 `quantlab/trading/domain/research_strategies.py` 的模型規則。

## Design

### 1. 策略紀錄

- `StrategyParameters` 新增欄位 `research_model: str = ''`，值只能是 `''`、`'ES10'`、`'ES18'`。預設空字串，舊日誌解碼不受影響（codec 以 dataclass 預設值補缺欄位）。
- 研究模型策略的固定組合（`validate_strategy_parameters` 檢查，不符一律 `strategy_parameters_invalid`／`strategy_instrument_restricted`）：
  - 商品必須是 TMF（`is_tmf`），`instrument_rule == 'TMF_NEAR'`；
  - `bar_interval == '1d'`；持有型態 `HoldingKind.CUSTOM`，`min_days = 0`、`max_days = 5`（後備上限，比模型最長持有 4 天多 1 天）；
  - `1 <= contracts <= 5`（這是「最多口數」，不是固定口數）；`stop_fraction`、`entry_amount` 對 ES 不使用，但仍須是合法值（沿用既有驗證）。
- `StrategyForm`：`rule_kind = 'RESEARCH_MODEL'`（加入 `create_strategy` 的允許清單）。`direction` 型別不變、固定存 `Side.BUY`，對研究模型策略**沒有意義**，每一筆單的方向來自當天的模型意圖（見第 4 節）。
- 資金：研究模型策略的 `form.allocation` 就是 D3 的研究模型資金，允許 `500,000 <= allocation <= 10,000,000`，`risk_fraction` 必須是 `0.03`。其他策略維持原本的 `0 < allocation <= 100,000`。
- 環境：只允許 `Environment.BROKER_SIMULATION` 建立研究模型策略（LOCAL 與 LIVE 拒絕，代碼 `research_model_simulation_only`）。
- 名稱預設「ES10 微台日線均值回歸」／「ES18 微台日線均值回歸＋爆量腿」，可改。

### 2. 研究（啟用前的程式內證據）

- 「研究」對研究模型策略不呼叫既有的 `research()`（它用宣告式規則，會丟 `unregistered deterministic rule`）。改走新函式：在引擎鎖之外讀 K 線庫，取得最近 260 個交易日的 `TAIFEX:TMFR1` 日盤分 K 與結算日（與 M7 board 同一個來源與函式），`build_sessions` → `run_model(model_id, capital=allocation, risk_fraction=0.03)`。
- 保留的交易日少於 120 個時拒絕（`research_model_data_insufficient`）。
- 產出既有的 `ResearchResult`：`trades` 由 `ModelTrade` 對應（entry_index／exit_index 用交易日序號，entry／exit 為成交價，gross 與 costs 拆開），`net_pnl`、`drawdown` 由模型交易逐筆累計；`dataset_id` = 輸入資料的 SHA-256（模型代號、每個保留交易日的分 K、結算日集合）；`producer = 'markauto-research-model-1'`；`partition = 'TRAINING'`；`fingerprint` 照既有 `research_fingerprint(...)` 計算（含 `parameters`，因此 `research_model` 與最多口數都綁進證據）。
- 狀態變成 `RESEARCHED`，`evidence = 'RESEARCH_MODEL_TRAINING'`。部署時的 `_assert_strategy_evidence` 與重啟時的來源版本檢查照舊。
- 研究分頁顯示：交易筆數、扣成本淨損益、最大回撤、資料期間；並以固定文字附上研究紀錄：ES10「研究回測 2022-06～2026-08 扣成本 +60%，驗收段 2026-09～11 只跑一次 +2.48%」，ES18「研究回測 +78%，沒有驗收段」。

### 3. 每日決策（收盤後）

新增應用層模組 `quantlab/trading/application/research_model_execution.py`，提供 `observe_models(engine)`：

- 觸發：`route_daily` 在市場收盤的分支（`not _open(engine)`）每次 pump 都呼叫一次，冪等。
- 資料：引擎上由 runtime 注入的 `engine.research_model_source`（M7 的 `ResearchStrategyBoard` 或其薄包裝）。對每個「啟用中」或「仍持有 ES 部位」的研究模型策略，取得 `run_model(model_id, capital=form.allocation)` 的結果與資料日期。
- 只有當模型資料**已包含今天這個日盤、而且今天的日盤已收盤**時才決定（`session_closed`）。資料還沒到就什麼都不做，下一次 pump 再試。下一個交易日開盤前資料仍沒到：不產生意圖，策略列顯示原因「模型資料未更新，今日不動作」（代碼 `research_model_data_missing`），不暫停自動執行。
- 由模型結果與實際部位產生意圖（目標交易日 = 下一個交易日，`not_before`／`deadline` = 該日日盤開收盤，沿用 `pending.create_intent` 與 `claims.claim_cursor` 的冪等機制）：

| 實際 ES 部位 | 模型狀態 | 意圖 |
|---|---|---|
| 有 | `action.kind == 'EXIT'`（rule_exit、max_hold） | EXIT，原因帶 `action.reason` |
| 有 | 模型沒有部位，或模型部位方向與實際相反 | EXIT，原因 `model_flat` |
| 有 | `HOLD` 且方向相同 | 不動作 |
| 沒有 | `ENTER`，策略啟用中，且目標交易日不是結算日 | ENTRY，帶 side、stop_points、risk_per_contract、leg |
| 沒有 | `ENTER` 但目標交易日是結算日 | 不動作，策略列顯示「結算日不進場」 |
| 沒有 | `HOLD`／`EXIT`／`NONE` | 不動作（不追單，T3） |

- `DailyIntent` 新增選用欄位（全部有預設值，舊日誌可解碼）：`side: str = ''`（`'BUY'`／`'SELL'`）、`stop_points: Decimal | None = None`、`model_reason: str = ''`。`key` 的算法不變。
- `observe_daily` 的規則評估（`_make_actions`、`entry_signal`／`exit_signal`）必須**略過**研究模型策略；`records(engine)` 仍然要包含它們，`route_daily` 才會走日線路由。

### 4. 開盤送單

`dispatch_daily` 流程不變，研究模型策略的 ENTRY 在 `_entry_decision(..., daily_signal=intent)` 走新分支：

- 商品 = `resolve_tmf_near(今日)`；方向 = `intent.side`；決策價 = 買用 ask、賣用 bid（同既有）。
- 停損價 = 決策價 −（方向 × `stop_points`），以合約跳動單位往遠離進場價的方向取整（多單往下、空單往上）。
- 口數 = `min(contracts_for(allocation, 每口風險, 決策價), parameters.contracts)`。每口風險用**送單當下**的決策價與停損價重算：`|價−停損| × 10 + fee_tax(價, 1) + fee_tax(停損, 1) + 2 × 1 點 × 10`（與 `_next_action` 同一公式）。
- 口數是 0：不送單，意圖以 `known=True`、代碼 `research_model_size_zero` 結束，**不暫停自動執行**（現有 `dispatch_daily` 遇到任何代碼都會暫停，研究模型策略的這一種要例外）。
- 不使用 `fit_risk_budget`（口數由模型規則決定）；`submit` 內既有的獨立風險預算檢查（allocation × risk_fraction）照常執行，依構造應會通過。
- `engine.submit` 的兩個既有檢查對研究模型策略改為：
  - 方向：不比對 `strategy.form.direction`，改為要求 `plan.side` 等於這張單所屬、已 CLAIMED 的意圖的 `side`（在 `assert_daily_dispatch` 一併檢查）；
  - 口數：期貨原本要求 `plan.quantity == parameters.contracts`，研究模型策略改為 `1 <= plan.quantity <= parameters.contracts`。
- EXIT 意圖：沿用既有 `engine.exit_lot(lot_id, protective=False, key=intent.key)`。

### 5. 出場與保護

- 保護性停損：`OrderPlan.stop_price` 存模型停損價，既有 `_exit_decision` 在新鮮報價觸及停損價時送保護性出場。
- 結算日：既有 `_exit_decision` 的到期日規則（交易日 ≥ 合約到期日就出場）照舊；模型是在結算日 13:25 平倉，這裡會更早（開盤後第一次 pump），屬於較保守的差異，寫進說明。
- 持有上限：模型的 max_hold 由 EXIT 意圖處理；`policy.max_days = 5` 是後備上限。
- 持有中出現反向進場訊號：模型本身會先平倉才可能反手，實際部位跟著 EXIT 意圖；既有 `submit` 也拒絕和現有部位反向的新倉。

### 6. 研究模型資金與風控（D3）

ES 是一個獨立的風控單位，所有數字只看「屬於研究模型策略版本的部位、委託與成本」：

- `automatic_risk_context` 遇到研究模型策略時回傳 ES 專用的容量：已配置資金 = `form.allocation`；現金 = 資金 + ES 已實現損益 − ES 已扣成本；占用 = ES 持有口數 × 保證金（沿用 `effective_strategy_spec`）。`allocations` 只放這一筆，日損益用第 7 點的 ES 日損益。
- `submit` 對研究模型策略使用 `RiskPolicy(total_budget=form.allocation, trade_fraction=Decimal('0.03'), daily_fraction=Decimal('0.10'), group_fraction=Decimal('0.04'))`：公式與上限比例和平台相同，只把基準換成 ES 資金。不得修改 `RiskPolicy` 的驗證或預設值。
- 平台與帳戶層的計算（`account_net_mark` 用於帳戶日損益、`account_entry_rejection`、`observe_account_limits`、`automatic_daily_pnl`、`automatic_capacity` 的虛擬帳本）**排除** ES 的部位、委託與成本，讓其他策略的上限和以前完全一樣。
- **對帳不排除**：券商部位與程式帳本的比對（`events.reconcile`、`validate_observation` 等）仍包含 ES 部位。
- ES 日損益 = 今天已平倉 ES 部位的淨損益（含今天的成本）＋仍持有 ES 部位以最新報價計算的未實現損益（相對進場價）。≤ −10% × 資金時：記錄 `research_model_daily_loss_limit`，暫停自動執行（T4）。當天不可恢復 ES 新倉（同既有 daily lock 語意）。
- 期貨帳戶仍需要既有的「已確認虛擬模擬帳本」（`_entry_proofs`）。ES 資金不計入 `manual_allocations_valid` 的平台上限。

### 7. Runtime 組裝

- 在 bootstrap 組好 M7 board 之後，把它注入引擎：`engine.research_model_source = <board 或包裝>`。沒有注入時，研究模型策略的研究與每日決策一律拒絕（`research_model_source_unavailable`），不得改用其他資料。
- `route_daily` 收盤分支呼叫 `research_model_execution.observe_models(engine)`。
- K 線庫讀取與模型計算不得在持有 `engine.lock` 時執行（比照 `run_research` 的 `engine.lock.suspended()` 與 M7 board 的快取）；拿到結果後再進鎖寫意圖，並確認期間策略與部位沒變（不一致就丟棄、下次再算）。

### 8. 介面

- 策略頁「策略與版本清單」加一個按鈕「從研究模型建立」（環境不是永豐模擬時停用，提示原因）。對話框欄位：模型（ES10／ES18，各附一行說明與研究紀錄）、期貨帳戶、資金（預設 2,000,000，500,000～10,000,000）、最多口數（1～5，預設 2）、名稱。送出後走既有建立策略命令（`UiAction` 與 IPC 沿用，必要時新增欄位），不另開下單或狀態寫入路徑。
- 策略清單：商品顯示「微台近月」；持有政策顯示「研究模型 ES10（1～4 天）」；選取後的說明顯示模型最近一次決策（例如「下一個開盤：做多，停損 33,861」「模型資料未更新，今日不動作」「結算日不進場」「口數不足：資金不足 1 口」）。
- 啟用確認文字：模型、資金、每筆風險 3%、停損 2×ATR14、最多口數、「只在永豐模擬下單」、研究紀錄一句、以及「ES10 與 ES18 不能在同一帳戶同時啟用」。
- 「調整參數產生新版本」對研究模型策略只開放資金與最多口數。
- 所有字串放新模組 `desktop_app/strings/research_model_strategies.py`，用 `tools/repin_baselines.py --write` 更新鎖定。

## 實作注意事項（已知的坑）

1. `dispatch_daily` 遇到任何 `DomainError` 代碼都會 `pause_automatic`。研究模型策略的「口數為 0」是正常結果，不能讓它暫停整個自動執行；但其他錯誤（報價過期、對帳、未知結果）照舊暫停。
2. `resolve_tmf_near` 在結算日會丟 `strategy_settlement_day`，`submit` 也拒絕到期日當天的新倉。所以收盤決策時就不能為「目標日是結算日」產生 ENTRY 意圖，否則開盤送單時會丟錯並暫停全部自動執行。
3. `observe_daily` 的 `_make_actions` 會對每個 1d 策略呼叫 `entry_signal`，研究模型策略沒有規則會丟例外。要在 `observe_daily` 裡略過，但 `records(engine)` 仍要包含它們。
4. `engine.submit` 有兩個會擋下研究模型策略的既有檢查：`strategy.form.direction is not plan.side`、`plan.quantity != parameters.contracts`。只針對研究模型策略放行到第 4 節的規則，其他策略的判斷一字不改。
5. 自動交易的帳戶層數字（`account_net_mark`、`automatic_capacity`、`automatic_daily_pnl`）同時被對帳、績效與畫面使用。排除 ES 只能用在第 6 節列出的風控計算；不得讓對帳或「交易頁的帳戶總損益」少算 ES 部位。若要加參數，預設行為維持現狀。
6. 平台 `RiskPolicy.total_budget` 是 100,000，`trade_fraction` 只接受 0.02／0.03，`daily_fraction` 最多 0.10。ES 用新的 policy 實例（第 6 節），不得改這些驗證或預設值。
7. K 線庫的 TMFR1 資料在收盤後約 13:50 才強制補齊（M7 #301 的 `keep_synced`），`observe_daily` 在 13:45 收盤就會跑。研究模型的決策必須等到資料包含今天的日盤，不能用不完整的今天去算。
8. 研究快照資料庫沒有 `meta.schema_version`，用 `KlineStore` 開啟會被隔離成損毀檔。測試一律用合成的分 K 或 tests 既有 fixture，不得開啟研究快照或使用者的 K 線庫。
9. `run_model` 是純函式但很慢（260 天 × 300 分 K）。不得在持有 `engine.lock` 時計算；同一份資料重複呼叫要用 M7 board 的快取或等價的快取。
10. 引擎重啟時（`restart_automatic_state`）既有規則是暫停、不自動恢復；已存的 ES 意圖沿用 `daily_state` 的過期與恢復機制，不得新增自動恢復。
11. `DailyIntent`、`StrategyParameters` 都會進日誌：新欄位一定要有預設值，舊日誌與舊 fixture 必須能原樣解碼，`tests/fixtures/` 的鎖定檔不得手改。若某個鎖定基準檔必須變，停下來寫進 PR 說明，由 Claude 依 f05328b 的 fixture-only 模式處理。
12. GitNexus 對 `submit`、`_entry_decision`、`dispatch_daily`、`automatic_risk_context`、`account_net_mark` 的影響評估會是 HIGH／CRITICAL。改動前跑 impact，在 PR 說明列出受影響的呼叫者與對應測試。
13. 架構分層：UI 只能 import application 契約；新模組要過 `tools/check_layers.py` 與 `tools/check_trading_architecture.py`，必要時在後者的允許清單加入新模組（M7 #299 的做法）。

## 實作規範（給 agy）

- 分支 `agy/m8-research-model-strategies`（基底含本規格），對 main 開 PR；**不得 merge**。
- 正式環境（`Environment.LIVE`）的任何送單、改單、撤單路徑不得新增或放寬；所有新路徑在 LIVE 與 LOCAL 下都必須拒絕，並有測試證明。
- 不得修改：`quantlab/trading/domain/research_strategies.py`（模型規則）、`quantlab/trading/application/history_sync.py`、對帳模組的判斷、`RiskPolicy` 的驗證與預設值、任何已存在的風控門檻數字。
- 每個改動的函式先跑 GitNexus impact（`node .gitnexus/run.cjs impact "<symbol>" --direction upstream --repo .`），commit 前跑 `detect-changes --scope all`，結果摘要寫進 PR 說明。
- 測試用 `C:/Users/Mark/Desktop/Mark auto/.venv/Scripts/python.exe`，環境變數 `QT_QPA_PLATFORM=offscreen`、`PYTHONUTF8=1`。至少跑：`tools/affected_tests.py` 列出的模組、新測試、`tools/repin_baselines.py --write`、`tools/check_layers.py`、`tools/check_trading_architecture.py`、`ruff check .`、`ruff format --check .`、完整 `python -m unittest discover -s tests`。
- 只用合成資料與既有的 fake gateway／fake clock；不得連線券商、不得開啟使用者或研究的資料庫、不得送出任何真實或模擬委託。
- commit 與 PR 說明用英文；回覆 Claude 用繁體中文。

## Test plan

單元與整合測試（新檔 `tests/test_research_model_strategies.py`，必要時拆檔）：

1. 建立：研究模型策略只在 BROKER_SIMULATION 可建立；欄位組合不合（非 TMF、非 1d、非 TMF_NEAR、口數 0 或 6、資金 499,999 或 10,000,001、risk 0.02）全部拒絕；一般策略的 100,000 上限仍然有效（回歸測試）。
2. 研究：合成分 K（≥120 個交易日）產生 RESEARCHED 與 `RESEARCH_MODEL_TRAINING`，`ResearchResult` 的交易筆數、淨損益與直接呼叫 `run_model` 一致；資料不足拒絕；未注入資料來源拒絕。
3. 每日決策：第 3 節表格的每一列各一個測試；資料未含今天不產生意圖；目標日是結算日不產生 ENTRY；同一天重複 pump 不重複產生意圖；`observe_daily` 不對研究模型策略呼叫 `entry_signal`。
4. 送單：做多與做空各一筆，停損價取整方向正確，口數 = min(模型口數, 最多口數)；模型口數 0 時不送單、不暫停；`submit` 接受 1～最多口數、拒絕超過；方向必須等於意圖；一般策略的方向與固定口數檢查不變（回歸測試）。
5. 風控隔離：ES 的一次停損虧損（約 4.2 萬）不觸發平台帳戶的單日虧損鎖，其他策略的上限數字不變；ES 日損益 ≤ −10% 資金時暫停自動執行；對帳仍看得到 ES 部位。
6. 出場：觸及停損價送保護性出場；EXIT 意圖（rule_exit、max_hold、model_flat）在下一個開盤送出；到期日規則照舊。
7. 安全：LIVE 與 LOCAL 下建立、研究、決策、送單全部拒絕；ES10 與 ES18 同帳戶同時啟用被拒。
8. 日誌相容：沒有新欄位的舊 `DailyIntent`／`StrategyParameters` 可以解碼，預設值正確。
9. UI（offscreen）：「從研究模型建立」對話框的預設值與範圍；非模擬環境按鈕停用；清單與啟用確認文字包含第 8 節的內容；字串都從新字串模組來。

## 驗收標準（Claude 驗收、獨立 QA 複核）

- AC1 第 1～8 節的每一條規則都有對應程式與測試，Test plan 全部存在且通過，CI 全綠。
- AC2 在合成資料上端到端：建立 → 研究 → 啟用 → 收盤決策 → 開盤送單（fake gateway 回報成交）→ 盤中觸及停損出場；逐筆與 `run_model` 的模型交易比對一致（進出日期與方向；價格差異只來自決策報價與成交回報）。
- AC3 其他策略的行為完全不變：既有自動交易、日線、當沖、手動下單的測試不需修改即通過（新增欄位造成的鎖定基準更新除外，且只能是 fixture-only commit）。
- AC4 LIVE／LOCAL 不可能經由任何新路徑送單。
- AC5 不追單、結算日不進場、口數為 0 不暫停、資料未更新不動作這四種情況在畫面上都有清楚原因。
- AC6 實機（Claude 在擁有者電腦上，只看不按啟用）：策略頁能建立 ES10 策略、研究通過、啟用確認文字正確；**不由 Claude 按下啟用**。

## 交付順序

1. **M8-A（引擎）**：第 1～7 節與其測試，不含 UI。
2. **M8-B（介面）**：第 8 節、IPC 欄位、字串與 UI 測試，基於 M8-A 合併後的 main。
3. 安裝檔與實機檢查（Claude）。
