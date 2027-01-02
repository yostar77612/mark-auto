# 分層式重構盤點報告（R0）

本文件是 [分層式重構規格書](07_LAYERED_REFACTOR_SPEC.md) 的逐檔盤點，提供後續搬檔、分層閘門與責任拆分的依據。只改結構、不改行為；不增加功能或依賴，不新增下單路徑，真實交易維持永久停用。

## 1 範圍、基線與方法

- 盤點日期：2026-10-29；程式基線：`main@7b59809`。盤點工作樹為 `claude/refactor-a-inventory`、`HEAD=f20de6c4aa799268e11c4ac1067cf76d43af5f42`；`git diff --name-only 7b59809 HEAD` 只有規格文件 `07_LAYERED_REFACTOR_SPEC.md`，因此程式行號仍對應基線。07 的歷史基線敘述不覆寫本次控制者指定的基線。
- 範圍：`git ls-files '*.py'`，排除路徑前綴 `tests/`、`archives/`，R0 基線共 **310 檔**；R1 新增 `tools/check_layers.py` 後為 **311 檔**。包含套件初始化檔、打包 hook、開發工具及 `docs/script samples/strategy_sample.py`；不是只盤點產品入口可達的檔案。
- 本版完成 R0 盤點：第 2–6 節的逐檔歸屬、相依違規、匯入副作用、G3 例外與 PR 順序，加上第 7–10 節的共用、死碼、過度防禦與大檔拆分清單。R1 實作與執行方式見 6.1；完整 PR A 仍需獨立 QA、全測試與打包驗收。
- 在作業系統暫存目錄 `%TEMP%/r0-slice1-inventory/` 使用一次性 Python 腳本：由 Git 取得檔案集合，讀取 UTF-8 原始碼、計算 LF 數量（等同 `wc -l`），以 `ast.parse`、`ast.walk` 擷取匯入及定義；輸出表格與違規。腳本與中間 JSON 均不納入版本控制，不 import／執行產品模組。分層、目標與例外是閱讀模組責任、定義及匯入後的人工判定，不由檔名或匯入數量自動推論。
- 匯入解析涵蓋 `import`、`from ... import ...`、相對匯入、別名、函式內匯入與條件／型別檢查區塊。先以受追蹤模組表解析實際子模組；`from quantlab import strict_json` 解析為 `quantlab.strict_json`，匯入符號則歸到宣告匯入的模組。每個 `(path, line, imported module, rule)` 記一筆，同一敘述的多個符號不重複計數；不同位置的同模組匯入分別保留。
- 第 3 節是 **3.1 的模組相依清單**，不是完整副作用或動態執行掃描。一般標準函式庫匯入不直接算跨層邊；例如 SQLite 實際連線、讀檔、時鐘呼叫仍須按責任拆分，不能因沒出現在清單就當作允許。`importlib` 字串、callback 註冊與 re-export 的間接傳遞不併入 145 筆；第 3.2、4 節補充已確認的行為。既有交易閘門的 IO、SDK 與動態載入限制全部保留。
- GitNexus 綁定目前工作樹的絕對路徑 目前儲存庫工作樹（使用者絕對路徑省略），排除同名舊測試工作樹。已執行 `node .gitnexus/run.cjs status`：CLI 未讀到 current commit，顯示 stale；但 `.gitnexus/meta.json` 的 `lastCommit` 與 `git rev-parse HEAD` 都是上述完整 SHA，索引時間為 `2026-10-29T07:18:24.291Z`，MCP 列表也指向此索引。本次依這個交叉確認使用現有索引，沒有下載 extension 或重建索引。首次同名查詢不採為本報告證據。
- GitNexus 綁定目前工作樹的絕對路徑 `<local-user-home>/Desktop/Mark auto`，排除同名舊測試工作樹。已執行 `node .gitnexus/run.cjs status`：CLI 未讀到 current commit，顯示 stale；但 `.gitnexus/meta.json` 的 `lastCommit` 與 `git rev-parse HEAD` 都是上述完整 SHA，索引時間為 `2026-10-29T07:18:24.291Z`，MCP 列表也指向此索引。本次依這個交叉確認使用現有索引，沒有下載 extension 或重建索引。首次同名查詢不採為本報告證據。

### 1.1 分層判定與目標解讀

層名稱沿用 3.1，另外明列 `tooling`，不把工具誤當成 runtime 的第七層。同層模組可相依；`ports` 是 application 所有的契約，表中統一記為 `application`。Infrastructure 可以引用 `quantlab/trading/ports/`，不能因為服務模組也含某個 DTO 或常數就匯入整個 application 服務。Presentation 可讀 domain 值與呼叫 application，但不能直接依賴 infrastructure、composition 或外部 SDK。Shared 只依賴標準函式庫與其他 shared，不反向匯入產品層。

混合模組按應保留的主要責任歸層，違規照列，不藉改成 composition 消除問題。例如 `quantlab/desktop_runtime.py:1219` 的 `JobManager` 屬 application；同檔 `CredentialVault`／`BackupManager` 的 IO 是待拆責任。`desktop_ui.py:1284` 混入 worker 執行，但整檔仍以 presentation 盤點。`desktop_market_layout.py:67` 的 `LayoutStore` 是 infrastructure。`quantlab/capital_scenario.py:49` 含 deadline 協調，因此屬 application，不能標成無時鐘的純 domain。

Composition 包含根目錄 launchers、桌面 bootstrap 與既有 `quantlab/trading/runtime/` 組裝／process／IPC 支援範圍（不是准許其他服務任意移入該範圍）。`desktop_pages/mount.py:11` 僅掛載 UI 頁面，仍是 presentation。`tools/`、`packaging/`、獨立 smoke 與範例腳本均是 tooling；runtime 模組不得反向依賴 tooling，只有 composition 的顯式 smoke 入口可組裝它。

目標路徑須區分 B 的整檔搬移與 C/D/E 的責任抽取，不代表當下已完成分層；所有既有檔案的整檔搬移均在 B 完成。研究套件採 **`quantlab/research_core/`**，保留 `quantlab/research.py` 的模組身份；其子目錄使用 `domain/`、`application/`、`ports/`、`adapters/`。依 R4，E 只對已列違規或大於 600 行的研究檔案抽取責任，表內研究目標是抽取後的新落點，不是 E 的整檔搬移清單；無觸發者留原路徑。G3 依擁有者第 5 節決定可搬移及拆分，產品行為與歷史 producer profile bytes 必須不變。ChatGPT 非 UI 新抽出服務／port 使用 `quantlab/assistant/application/`，實作使用 `quantlab/assistant/adapters/chatgpt/`；G3 auth/provider 本體於 B 純搬至該 adapter 目錄的 `auth.py`／`provider.py`，D 再依責任拆分。

桌面元件採 `desktop_app/shell/`、`features/<功能>/`、`components/`、`strings/`；所有 `quantlab/trading/` 檔案保持現有路徑。表中 shared 字串目錄是 3.2 明定的例外，雖在 `desktop_app/strings/`，不因此依賴 PySide6。尚未拆開的檔案只列一個主要落點；slice 2 再列拆分後各責任的子模組。

## 2 逐檔分層與目標路徑

共 311 列：domain 29、application 57、infrastructure 41、presentation 97、composition 21、shared 8、tooling 58（含 R1 新增閘門）。表內行數是包含空白、註解的實體換行數，B 修改的列已更新至本輪工作樹；其他來源定位仍是 R0 基線證據；備註的來源定位是定義／匯入證據，不是宣稱該行涵蓋整檔所有責任。

| path | lines | layer | target path | note |
|---|---:|---|---|---|
| `desktop.py` | 422 | composition | `desktop.py` | 啟動入口；C/D 抽出非 launcher 組裝至 desktop_app/bootstrap.py；`_prepare_startup_workspace`，`desktop.py:38` |
| `desktop_accessibility.py` | 150 | presentation | `desktop_app/shell/accessibility.py` | 語意名稱與鍵盤導覽；`semantic_name`，`desktop_accessibility.py:25` |
| `desktop_automatic_backup.py` | 155 | presentation | `desktop_app/features/settings/automatic_backup.py` | 備份設定 UI，直接依賴 adapter；匯入違規見第 3 節；`AutomaticBackupPanel`，`desktop_automatic_backup.py:9` |
| `desktop_capital_scenario.py` | 22 | application | `desktop_app/features/capital_scenario/worker.py` | worker 用例混入 UI；B 先純搬，D 抽取核心責任；匯入違規見第 3 節；`execute`，`desktop_capital_scenario.py:13` |
| `desktop_chart_memory.py` | 96 | presentation | `desktop_app/features/market/chart_memory.py` | 記憶體圖表偏好；`ChartMemory`，`desktop_chart_memory.py:6` |
| `desktop_chart_popout.py` | 190 | presentation | `desktop_app/features/market/chart_popout.py` | 唯讀圖表浮窗；`save_position`，`desktop_chart_popout.py:11` |
| `desktop_charts.py` | 349 | presentation | `desktop_app/components/charts.py` | Qt 圖表；直接引用持久化 drawings 模組；匯入違規見第 3 節；`_paint_drawings`，`desktop_charts.py:25` |
| `desktop_chatgpt_auth.py` | 337 | infrastructure | `quantlab/assistant/adapters/chatgpt/auth.py` | OAuth、DPAPI 與 JWT adapter；匯入違規見第 3 節；`AuthError`，`desktop_chatgpt_auth.py:51` |
| `desktop_chatgpt_provider.py` | 591 | infrastructure | `quantlab/assistant/adapters/chatgpt/provider.py` | ChatGPT HTTP、stream 與 receipt adapter；匯入違規見第 3 節；`PlanError`，`desktop_chatgpt_provider.py:68` |
| `desktop_chatgpt_states.py` | 63 | presentation | `desktop_app/features/assistant/states.py` | 固定連線狀態文案；`outcome_state`，`desktop_chatgpt_states.py:20` |
| `desktop_chatgpt_ui.py` | 449 | presentation | `desktop_app/features/assistant/connection.py` | Qt 連線 UI 混合 OAuth 及 provider 控制；匯入違規見第 3 節；`_ref`，`desktop_chatgpt_ui.py:119` |
| `desktop_expiry_inputs.py` | 112 | presentation | `desktop_app/components/expiry_inputs.py` | 到期日輸入元件與資料讀取混合；匯入違規見第 3 節；`ExpiryPicker`，`desktop_expiry_inputs.py:10` |
| `desktop_forms.py` | 148 | presentation | `desktop_app/components/forms.py` | 研究與 paper 表單；C 按責任拆分；匯入違規見第 3 節；`number`，`desktop_forms.py:65` |
| `desktop_help.py` | 200 | presentation | `desktop_app/components/help.py` | 漸進提示與展開狀態；`help_button`，`desktop_help.py:29` |
| `desktop_icon.py` | 14 | presentation | `desktop_app/components/icon.py` | Qt artwork 載入；`application_icon`，`desktop_icon.py:9` |
| `desktop_market.py` | 229 | presentation | `desktop_app/features/market/dashboard.py` | 行情畫面混合資料投影；匯入違規見第 3 節；`_identity`，`desktop_market.py:66` |
| `desktop_market_layout.py` | 114 | infrastructure | `quantlab/research_core/adapters/market_layout.py` | LayoutStore 寫檔；B 搬核心 adapter；`preset`，`desktop_market_layout.py:17` |
| `desktop_market_workspace.py` | 324 | presentation | `desktop_app/features/market/workspace.py` | 可移動 UI panel 與 LayoutStore 使用者；匯入違規見第 3 節；`_button`，`desktop_market_workspace.py:17` |
| `desktop_order_lines.py` | 155 | presentation | `desktop_app/features/paper/order_lines.py` | 紙上委託線與手勢投影；`tick_price`，`desktop_order_lines.py:12` |
| `desktop_pages/__init__.py` | 13 | presentation | `desktop_app/shell/pages.py` | 頁面／presenter 與顯示輔助：`__init__`；`desktop_pages/__init__.py:1` |
| `desktop_pages/app_header.py` | 213 | presentation | `desktop_app/shell/app_header.py` | 頁面／presenter 與顯示輔助：`app_header`；`_CloseWatcher`，`desktop_pages/app_header.py:17` |
| `desktop_pages/assistant.py` | 216 | presentation | `desktop_app/features/assistant/assistant.py` | 頁面／presenter 與顯示輔助：`assistant`；`AssistantPanel`，`desktop_pages/assistant.py:19` |
| `desktop_pages/assistant_completion.py` | 161 | presentation | `desktop_app/features/assistant/assistant_completion.py` | 頁面／presenter 與顯示輔助：`assistant_completion`；匯入違規見第 3 節；`reference_catalog`，`desktop_pages/assistant_completion.py:21` |
| `desktop_pages/assistant_details.py` | 154 | presentation | `desktop_app/features/assistant/assistant_details.py` | 頁面／presenter 與顯示輔助：`assistant_details`；`redacted`，`desktop_pages/assistant_details.py:22` |
| `desktop_pages/assistant_manifest.py` | 144 | presentation | `desktop_app/features/assistant/assistant_manifest.py` | 頁面／presenter 與顯示輔助：`assistant_manifest`；`field_label`，`desktop_pages/assistant_manifest.py:12` |
| `desktop_pages/assistant_models.py` | 150 | presentation | `desktop_app/features/assistant/assistant_models.py` | 頁面／presenter 與顯示輔助：`assistant_models`；`advertised_efforts`，`desktop_pages/assistant_models.py:12` |
| `desktop_pages/assistant_permissions.py` | 77 | presentation | `desktop_app/features/assistant/assistant_permissions.py` | 頁面／presenter 與顯示輔助：`assistant_permissions`；`ResearchPermission`，`desktop_pages/assistant_permissions.py:17` |
| `desktop_pages/assistant_runtime.py` | 214 | application | `desktop_app/features/assistant/worker.py` | 對話 worker 與 process 協調，沒有 Qt 物件；B 已純搬至 desktop_app，D 抽取核心責任；匯入違規見第 3 節；`host_context`，`desktop_pages/assistant_runtime.py:21` |
| `desktop_pages/async_status.py` | 78 | presentation | `desktop_app/components/async_status.py` | 頁面／presenter 與顯示輔助：`async_status`；`AsyncStatus`，`desktop_pages/async_status.py:12` |
| `desktop_pages/backtest.py` | 285 | presentation | `desktop_app/features/backtest/backtest.py` | 頁面／presenter 與顯示輔助：`backtest`；匯入違規見第 3 節；`BacktestPage`，`desktop_pages/backtest.py:21` |
| `desktop_pages/backtest_summary_card.py` | 115 | presentation | `desktop_app/features/backtest/backtest_summary_card.py` | 頁面／presenter 與顯示輔助：`backtest_summary_card`；`ReportSummaryCard`，`desktop_pages/backtest_summary_card.py:13` |
| `desktop_pages/backup_inspection.py` | 85 | presentation | `desktop_app/features/settings/backup_inspection.py` | 頁面／presenter 與顯示輔助：`backup_inspection`；匯入違規見第 3 節；`BackupInspectionPanel`，`desktop_pages/backup_inspection.py:12` |
| `desktop_pages/bindings.py` | 276 | presentation | `desktop_app/shell/bindings.py` | 頁面／presenter 與顯示輔助：`bindings`；`StateField`，`desktop_pages/bindings.py:4` |
| `desktop_pages/chatgpt_reconciliation.py` | 199 | presentation | `desktop_app/features/assistant/chatgpt_reconciliation.py` | 頁面／presenter 與顯示輔助：`chatgpt_reconciliation`；`ReconciliationDialog`，`desktop_pages/chatgpt_reconciliation.py:9` |
| `desktop_pages/command_palette.py` | 207 | presentation | `desktop_app/components/command_palette.py` | 頁面／presenter 與顯示輔助：`command_palette`；`_Filter`，`desktop_pages/command_palette.py:10` |
| `desktop_pages/compare.py` | 457 | presentation | `desktop_app/features/compare/compare.py` | 頁面／presenter 與顯示輔助：`compare`；匯入違規見第 3 節；`ComparePage`，`desktop_pages/compare.py:33` |
| `desktop_pages/compare_equity.py` | 269 | presentation | `desktop_app/features/compare/compare_equity.py` | 頁面／presenter 與顯示輔助：`compare_equity`；`series_pen`，`desktop_pages/compare_equity.py:25` |
| `desktop_pages/compare_table.py` | 161 | presentation | `desktop_app/features/compare/compare_table.py` | 頁面／presenter 與顯示輔助：`compare_table`；`safe_text`，`desktop_pages/compare_table.py:19` |
| `desktop_pages/connection_test.py` | 73 | presentation | `desktop_app/features/assistant/connection_test.py` | 頁面／presenter 與顯示輔助：`connection_test`；匯入違規見第 3 節；`ConnectionTest`，`desktop_pages/connection_test.py:15` |
| `desktop_pages/data.py` | 290 | presentation | `desktop_app/features/data/data.py` | 頁面／presenter 與顯示輔助：`data`；`DataPage`，`desktop_pages/data.py:15` |
| `desktop_pages/data_gaps.py` | 109 | presentation | `desktop_app/features/data/data_gaps.py` | 頁面／presenter 與顯示輔助：`data_gaps`；`segment_text`，`desktop_pages/data_gaps.py:17` |
| `desktop_pages/design.py` | 64 | presentation | `desktop_app/components/design.py` | 頁面／presenter 與顯示輔助：`design`；`card`，`desktop_pages/design.py:10` |
| `desktop_pages/diagnostics.py` | 76 | presentation | `desktop_app/features/settings/diagnostics.py` | 頁面／presenter 與顯示輔助：`diagnostics`；`snapshot_for_state`，`desktop_pages/diagnostics.py:11` |
| `desktop_pages/download_import.py` | 66 | presentation | `desktop_app/features/data/download_import.py` | 頁面／presenter 與顯示輔助：`download_import`；`DownloadImportControls`，`desktop_pages/download_import.py:10` |
| `desktop_pages/equity.py` | 147 | presentation | `desktop_app/components/equity.py` | 頁面／presenter 與顯示輔助：`equity`；`EquityPlot`，`desktop_pages/equity.py:15` |
| `desktop_pages/error_guidance.py` | 47 | presentation | `desktop_app/components/error_guidance.py` | 頁面／presenter 與顯示輔助：`error_guidance`；`next_step`，`desktop_pages/error_guidance.py:27` |
| `desktop_pages/host.py` | 234 | presentation | `desktop_app/shell/host.py` | 頁面／presenter 與顯示輔助：`host`；`PageState`，`desktop_pages/host.py:8` |
| `desktop_pages/idea_research.py` | 110 | presentation | `desktop_app/features/strategy/idea_research.py` | 頁面／presenter 與顯示輔助：`idea_research`；`open_url`，`desktop_pages/idea_research.py:83` |
| `desktop_pages/job_progress.py` | 182 | presentation | `desktop_app/components/job_progress.py` | 頁面／presenter 與顯示輔助：`job_progress`；`JobProgress`，`desktop_pages/job_progress.py:19` |
| `desktop_pages/log_table.py` | 79 | presentation | `desktop_app/features/settings/log_table.py` | 頁面／presenter 與顯示輔助：`log_table`；`choose_log_export`，`desktop_pages/log_table.py:14` |
| `desktop_pages/maintenance.py` | 115 | presentation | `desktop_app/features/settings/maintenance.py` | 頁面／presenter 與顯示輔助：`maintenance`；匯入違規見第 3 節；`installed_payload_root`，`desktop_pages/maintenance.py:19` |
| `desktop_pages/market.py` | 227 | presentation | `desktop_app/features/market/market.py` | 頁面／presenter 與顯示輔助：`market`；匯入違規見第 3 節；`MarketPage`，`desktop_pages/market.py:12` |
| `desktop_pages/mount.py` | 361 | presentation | `desktop_app/shell/mount.py` | 僅組合 UI 頁面，沒有 adapter 接線；屬 presentation；`mount_pages`，`desktop_pages/mount.py:11` |
| `desktop_pages/notification_log.py` | 146 | presentation | `desktop_app/shell/notification_log.py` | 頁面／presenter 與顯示輔助：`notification_log`；`safe_operation`，`desktop_pages/notification_log.py:20` |
| `desktop_pages/notifications.py` | 318 | presentation | `desktop_app/shell/notifications.py` | 頁面／presenter 與顯示輔助：`notifications`；`Toast`，`desktop_pages/notifications.py:16` |
| `desktop_pages/onboarding.py` | 217 | presentation | `desktop_app/shell/onboarding.py` | 頁面／presenter 與顯示輔助：`onboarding`；`GettingStarted`，`desktop_pages/onboarding.py:19` |
| `desktop_pages/palette_commands.py` | 67 | presentation | `desktop_app/shell/palette_commands.py` | 頁面／presenter 與顯示輔助：`palette_commands`；`register_pages`，`desktop_pages/palette_commands.py:14` |
| `desktop_pages/paper.py` | 383 | presentation | `desktop_app/features/paper/paper.py` | 頁面／presenter 與顯示輔助：`paper`；匯入違規見第 3 節；`pending_orders`，`desktop_pages/paper.py:20` |
| `desktop_pages/paper_layout.py` | 200 | presentation | `desktop_app/features/paper/paper_layout.py` | 頁面／presenter 與顯示輔助：`paper_layout`；匯入違規見第 3 節；`wrapped`，`desktop_pages/paper_layout.py:19` |
| `desktop_pages/paper_readiness.py` | 41 | presentation | `desktop_app/features/paper/paper_readiness.py` | 頁面／presenter 與顯示輔助：`paper_readiness`；匯入違規見第 3 節；`refresh_readiness`，`desktop_pages/paper_readiness.py:8` |
| `desktop_pages/paper_tabs.py` | 248 | presentation | `desktop_app/features/paper/paper_tabs.py` | 頁面／presenter 與顯示輔助：`paper_tabs`；匯入違規見第 3 節；`PnlDelegate`，`desktop_pages/paper_tabs.py:22` |
| `desktop_pages/preferences.py` | 106 | presentation | `desktop_app/features/settings/preferences.py` | 頁面／presenter 與顯示輔助：`preferences`；匯入違規見第 3 節；`disclosure_value`，`desktop_pages/preferences.py:9` |
| `desktop_pages/quick_start.py` | 87 | presentation | `desktop_app/features/onboarding/quick_start.py` | 頁面／presenter 與顯示輔助：`quick_start`；匯入違規見第 3 節；`QuickStart`，`desktop_pages/quick_start.py:12` |
| `desktop_pages/quick_start_chain.py` | 53 | presentation | `desktop_app/features/onboarding/quick_start_chain.py` | 頁面／presenter 與顯示輔助：`quick_start_chain`；`QuickStartChain`，`desktop_pages/quick_start_chain.py:4` |
| `desktop_pages/redesign_strategy_layout.py` | 365 | presentation | `desktop_app/features/strategy/redesign_strategy_layout.py` | 頁面／presenter 與顯示輔助：`redesign_strategy_layout`；`note`，`desktop_pages/redesign_strategy_layout.py:26` |
| `desktop_pages/replay_controls.py` | 142 | presentation | `desktop_app/features/paper/replay_controls.py` | 頁面／presenter 與顯示輔助：`replay_controls`；`ReplayControls`，`desktop_pages/replay_controls.py:11` |
| `desktop_pages/result_layers.py` | 201 | presentation | `desktop_app/components/result_layers.py` | 頁面／presenter 與顯示輔助：`result_layers`；`result_snapshot_lines`，`desktop_pages/result_layers.py:7` |
| `desktop_pages/result_panels.py` | 141 | presentation | `desktop_app/components/result_panels.py` | 頁面／presenter 與顯示輔助：`result_panels`；`WalkForwardResults`，`desktop_pages/result_panels.py:10` |
| `desktop_pages/result_widgets.py` | 252 | presentation | `desktop_app/components/result_widgets.py` | 頁面／presenter 與顯示輔助：`result_widgets`；匯入違規見第 3 節；`numeric`，`desktop_pages/result_widgets.py:40` |
| `desktop_pages/settings.py` | 317 | presentation | `desktop_app/features/settings/settings.py` | 頁面／presenter 與顯示輔助：`settings`；匯入違規見第 3 節；`SettingsPage`，`desktop_pages/settings.py:13` |
| `desktop_pages/settings_layout.py` | 165 | presentation | `desktop_app/features/settings/settings_layout.py` | 頁面／presenter 與顯示輔助：`settings_layout`；`open_folder`，`desktop_pages/settings_layout.py:13` |
| `desktop_pages/shortcuts.py` | 57 | presentation | `desktop_app/shell/shortcuts.py` | 頁面／presenter 與顯示輔助：`shortcuts`；`install_shortcuts`，`desktop_pages/shortcuts.py:10` |
| `desktop_pages/strategy.py` | 441 | presentation | `desktop_app/features/strategy/strategy.py` | 頁面／presenter 與顯示輔助：`strategy`；匯入違規見第 3 節；`StrategyPage`，`desktop_pages/strategy.py:13` |
| `desktop_pages/strategy_tabs.py` | 40 | presentation | `desktop_app/features/strategy/strategy_tabs.py` | 頁面／presenter 與顯示輔助：`strategy_tabs`；`strategy_tabs`，`desktop_pages/strategy_tabs.py:8` |
| `desktop_pages/views.py` | 236 | presentation | `desktop_app/shell/views.py` | 頁面／presenter 與顯示輔助：`views`；匯入違規見第 3 節；`ViewCoordinator`，`desktop_pages/views.py:14` |
| `desktop_pages/wf_wizard.py` | 368 | presentation | `desktop_app/features/walk_forward/wf_wizard.py` | 頁面／presenter 與顯示輔助：`wf_wizard`；`failure_hint`，`desktop_pages/wf_wizard.py:14` |
| `desktop_pages/widgets.py` | 160 | presentation | `desktop_app/components/widgets.py` | 頁面／presenter 與顯示輔助：`widgets`；匯入違規見第 3 節；`PanelCard`，`desktop_pages/widgets.py:29` |
| `desktop_presentation.py` | 131 | presentation | `desktop_app/components/formatting.py` | 顯示格式化混入 dataset 讀取；匯入違規見第 3 節；`display_status`，`desktop_presentation.py:62` |
| `desktop_privacy.py` | 175 | presentation | `desktop_app/components/privacy.py` | 遮罩與隱私顯示元件；`mask_money`，`desktop_privacy.py:34` |
| `desktop_recovery_smoke.py` | 265 | tooling | `desktop_app/smoke/recovery.py` | 可選打包驗證腳本，非 runtime layer；`_remaining`，`desktop_recovery_smoke.py:26` |
| `desktop_research_runtime.py` | 69 | composition | `desktop_app/research_bootstrap.py` | 既有研究 session 與 v2 視窗接線；`ResearchUnavailable`，`desktop_research_runtime.py:16` |
| `desktop_smoke/__init__.py` | 1 | tooling | `desktop_app/smoke/__init__.py` | 開發／打包／驗證／範例腳本；不屬 runtime layers；`_SmokeSettingsView`，`desktop_smoke/__init__.py:11` |
| `desktop_strings.py` | 207 | shared | `desktop_app/strings/catalog.py` | 字串查詢入口；C 依功能拆分，呼叫入口固定；`stage_error_message`，`desktop_strings.py:1726` |
| `desktop_theme.py` | 441 | presentation | `desktop_app/shell/theme.py` | QSS 與 UI 外觀套用；`load_appearance`，`desktop_theme.py:110` |
| `desktop_timeinput.py` | 205 | presentation | `desktop_app/components/timeinput.py` | 日期／時間輸入元件；`taipei_to_utc_iso`，`desktop_timeinput.py:19` |
| `desktop_tls_smoke.py` | 369 | tooling | `desktop_app/smoke/tls.py` | 可選打包 TLS 驗證腳本；`safe_path`，`desktop_tls_smoke.py:36` |
| `desktop_trading/__init__.py` | 5 | presentation | `desktop_app/features/trading/__init__.py` | 既有 v2 UI／row 投影：`__init__`；保留現行較嚴格交易閘門；`desktop_trading/__init__.py:1` |
| `desktop_trading/broker_panel.py` | 174 | presentation | `desktop_app/features/trading/broker_panel.py` | 既有 v2 UI／row 投影：`broker_panel`；保留現行較嚴格交易閘門；`BrokerPanel`，`desktop_trading/broker_panel.py:46` |
| `desktop_trading/dashboard.py` | 166 | presentation | `desktop_app/features/trading/dashboard.py` | 既有 v2 UI／row 投影：`dashboard`；保留現行較嚴格交易閘門；`DashboardWidget`，`desktop_trading/dashboard.py:16` |
| `desktop_trading/dashboard_rows.py` | 135 | presentation | `desktop_app/features/trading/dashboard_rows.py` | 既有 v2 UI／row 投影：`dashboard_rows`；保留現行較嚴格交易閘門；`StatusLight`，`desktop_trading/dashboard_rows.py:18` |
| `desktop_trading/labels.py` | 88 | presentation | `desktop_app/features/trading/labels.py` | 既有 v2 UI／row 投影：`labels`；保留現行較嚴格交易閘門；`state_label`，`desktop_trading/labels.py:74` |
| `desktop_trading/market_watch.py` | 296 | presentation | `desktop_app/features/trading/market_watch.py` | 既有 v2 UI／row 投影：`market_watch`；保留現行較嚴格交易閘門；`_Result`，`desktop_trading/market_watch.py:18` |
| `desktop_trading/market_watch_rows.py` | 133 | presentation | `desktop_app/features/trading/market_watch_rows.py` | 既有 v2 UI／row 投影：`market_watch_rows`；保留現行較嚴格交易閘門；`value_text`，`desktop_trading/market_watch_rows.py:13` |
| `desktop_trading/reconciliation_rows.py` | 29 | presentation | `desktop_app/features/trading/reconciliation_rows.py` | 既有 v2 UI／row 投影：`reconciliation_rows`；保留現行較嚴格交易閘門；`reconciliation_cells`，`desktop_trading/reconciliation_rows.py:8` |
| `desktop_trading/rendering.py` | 167 | presentation | `desktop_app/features/trading/rendering.py` | 既有 v2 UI／row 投影：`rendering`；保留現行較嚴格交易閘門；`render_tables`，`desktop_trading/rendering.py:10` |
| `desktop_trading/research_panel.py` | 78 | presentation | `desktop_app/features/trading/research_panel.py` | 既有 v2 UI／row 投影：`research_panel`；保留現行較嚴格交易閘門；`ResearchPanel`，`desktop_trading/research_panel.py:9` |
| `desktop_trading/widgets.py` | 134 | presentation | `desktop_app/features/trading/widgets.py` | 既有 v2 UI／row 投影：`widgets`；保留現行較嚴格交易閘門；`fit_available_screen`，`desktop_trading/widgets.py:29` |
| `desktop_trading/window.py` | 598 | presentation | `desktop_app/features/trading/window.py` | 既有 v2 UI／row 投影：`window`；保留現行較嚴格交易閘門；`_Operation`，`desktop_trading/window.py:32` |
| `desktop_trading/wizard.py` | 325 | presentation | `desktop_app/features/trading/wizard.py` | 既有 v2 UI／row 投影：`wizard`；保留現行較嚴格交易閘門；`StrategyWizard`，`desktop_trading/wizard.py:41` |
| `desktop_trading/workspaces.py` | 403 | presentation | `desktop_app/features/trading/workspaces.py` | 既有 v2 UI／row 投影：`workspaces`；保留現行較嚴格交易閘門；`build`，`desktop_trading/workspaces.py:38` |
| `desktop_ui.py` | 30 | composition | `desktop_app/shell/main_window.py` | PR C: shell split leaves registrar and window factory |
| `desktop_ui_polish.py` | 167 | presentation | `desktop_app/shell/polish.py` | 主視窗標籤與停用提示；`DisabledHint`，`desktop_ui_polish.py:8` |
| `desktop_walk_forward.py` | 314 | presentation | `desktop_app/features/walk_forward/presenter.py` | 桌面請求與結果轉譯混合 worker；D 抽離執行責任；`_folder`，`desktop_walk_forward.py:29` |
| `docs/script samples/strategy_sample.py` | 338 | tooling | `docs/script samples/strategy_sample.py` | 開發／打包／驗證／範例腳本；不屬 runtime layers；`dats_source`，`docs/script samples/strategy_sample.py:11` |
| `packaging/broker_package.py` | 181 | tooling | `packaging/broker_package.py` | 開發／打包／驗證／範例腳本；不屬 runtime layers；`digest`，`packaging/broker_package.py:23` |
| `packaging/broker_probe.py` | 120 | tooling | `packaging/broker_probe.py` | 開發／打包／驗證／範例腳本；不屬 runtime layers；`_output`，`packaging/broker_probe.py:16` |
| `packaging/broker_probe_runtime_hook.py` | 12 | tooling | `packaging/broker_probe_runtime_hook.py` | 開發／打包／驗證／範例腳本；不屬 runtime layers；`packaging/broker_probe_runtime_hook.py:1` |
| `packaging/build_broker_portable.py` | 205 | tooling | `packaging/build_broker_portable.py` | 開發／打包／驗證／範例腳本；不屬 runtime layers；`_run`，`packaging/build_broker_portable.py:23` |
| `packaging/build_manifest.py` | 82 | tooling | `packaging/build_manifest.py` | 開發／打包／驗證／範例腳本；不屬 runtime layers；`sha256`，`packaging/build_manifest.py:13` |
| `packaging/clean_windows_kit.py` | 97 | tooling | `packaging/clean_windows_kit.py` | 開發／打包／驗證／範例腳本；不屬 runtime layers；`digest`，`packaging/clean_windows_kit.py:16` |
| `packaging/collect_licenses.py` | 90 | tooling | `packaging/collect_licenses.py` | 開發／打包／驗證／範例腳本；不屬 runtime layers；`_reject_reparse_ancestry`，`packaging/collect_licenses.py:25` |
| `packaging/desktop_regression.py` | 283 | tooling | `packaging/desktop_regression.py` | 開發／打包／驗證／範例腳本；不屬 runtime layers；`digest`，`packaging/desktop_regression.py:31` |
| `packaging/early_multiprocessing_runtime_hook.py` | 14 | tooling | `packaging/early_multiprocessing_runtime_hook.py` | 開發／打包／驗證／範例腳本；不屬 runtime layers；`packaging/early_multiprocessing_runtime_hook.py:1` |
| `packaging/fetch_baseline.py` | 61 | tooling | `packaging/fetch_baseline.py` | 開發／打包／驗證／範例腳本；不屬 runtime layers；`fetch`，`packaging/fetch_baseline.py:23` |
| `packaging/fetch_sources.py` | 43 | tooling | `packaging/fetch_sources.py` | 開發／打包／驗證／範例腳本；不屬 runtime layers；`main`，`packaging/fetch_sources.py:22` |
| `packaging/payload_inventory.py` | 92 | tooling | `packaging/payload_inventory.py` | 開發／打包／驗證／範例腳本；不屬 runtime layers；`reject_alternate_streams`，`packaging/payload_inventory.py:10` |
| `packaging/qt_licenses.py` | 291 | tooling | `packaging/qt_licenses.py` | 開發／打包／驗證／範例腳本；不屬 runtime layers；`reject_links`，`packaging/qt_licenses.py:77` |
| `packaging/sqlite_runtime_hook.py` | 7 | tooling | `packaging/sqlite_runtime_hook.py` | 開發／打包／驗證／範例腳本；不屬 runtime layers；`packaging/sqlite_runtime_hook.py:1` |
| `packaging/validate_tls.py` | 51 | tooling | `packaging/validate_tls.py` | 開發／打包／驗證／範例腳本；不屬 runtime layers；`validate`，`packaging/validate_tls.py:18` |
| `packaging/version_resource.py` | 63 | tooling | `packaging/version_resource.py` | 開發／打包／驗證／範例腳本；不屬 runtime layers；`version_tuple`，`packaging/version_resource.py:14` |
| `packaging/wait_for_gates.py` | 66 | tooling | `packaging/wait_for_gates.py` | 開發／打包／驗證／範例腳本；不屬 runtime layers；`api`，`packaging/wait_for_gates.py:9` |
| `quantlab/__init__.py` | 3 | shared | `quantlab/__init__.py` | 版本常數；無 IO；R4 無違規／超大觸發，原址保留；`quantlab/__init__.py:1` |
| `quantlab/__main__.py` | 110 | composition | `quantlab/__main__.py` | 研究 CLI 組裝與啟動；R4 無違規／超大觸發，原址保留；`parser`，`quantlab/__main__.py:13` |
| `quantlab/agent_manifest.py` | 107 | domain | `quantlab/agent_manifest.py` | 已投影資料的 manifest 與比較規則；R4 無違規／超大觸發，原址保留；`row_schema`，`quantlab/agent_manifest.py:23` |
| `quantlab/agent_read_tools.py` | 332 | application | `quantlab/assistant/application/read_tools.py` | 唯讀工具用例；仍直接使用 paper/reporting；E 按責任抽取；匯入違規見第 3 節；`TrainingEvidence`，`quantlab/agent_read_tools.py:51` |
| `quantlab/agent_return.py` | 107 | domain | `quantlab/agent_return.py` | 有界 JSON 回傳封套；R4 無違規／超大觸發，原址保留；`_json`，`quantlab/agent_return.py:21` |
| `quantlab/agent_skills.py` | 203 | infrastructure | `quantlab/assistant/adapters/skills.py` | 本地 skill 檔案載入；混有 session 協調；E 按責任抽取；匯入違規見第 3 節；`_name`，`quantlab/agent_skills.py:24` |
| `quantlab/agent_tool_contract.py` | 178 | domain | `quantlab/agent_tool_contract.py` | 封閉 JSON schema 與驗證詞彙；R4 無違規／超大觸發，原址保留；`validate`，`quantlab/agent_tool_contract.py:116` |
| `quantlab/agent_tools.py` | 141 | application | `quantlab/agent_tools.py` | 記憶體工具註冊與授權流程；R4 無違規／超大觸發，原址保留；`_refusal`，`quantlab/agent_tools.py:13` |
| `quantlab/analysis_contracts.py` | 363 | domain | `quantlab/research_core/domain/analysis_contracts.py` | 純分析 wire grammar；仍從 research 服務取得驗證規則；E 按責任抽取；匯入違規見第 3 節；`_fail`，`quantlab/analysis_contracts.py:42` |
| `quantlab/analysis_recovery.py` | 768 | infrastructure | `quantlab/research_core/adapters/analysis_recovery.py` | SQLite 復原日誌與作業鎖；E 按責任抽取；`_fail`，`quantlab/analysis_recovery.py:86` |
| `quantlab/analysis_recovery_windows.py` | 424 | infrastructure | `quantlab/analysis_recovery_windows.py` | Windows handle 與復原 helper；R4 無違規／超大觸發，原址保留；`_kernel`，`quantlab/analysis_recovery_windows.py:25` |
| `quantlab/assistant_chat.py` | 49 | application | `quantlab/assistant_chat.py` | 唯讀對話分派用例；R4 無違規／超大觸發，原址保留；`ChatDispatcher`，`quantlab/assistant_chat.py:10` |
| `quantlab/automatic_backup.py` | 183 | infrastructure | `quantlab/research_core/adapters/automatic_backup.py` | 備份排程與檔案實作混合；E 按責任抽取；匯入違規見第 3 節；`AutomaticBackup`，`quantlab/automatic_backup.py:28` |
| `quantlab/backtest.py` | 374 | application | `quantlab/backtest.py` | 回測執行；含來源檔雜湊，非純 domain；`_performance_metrics`，`quantlab/backtest.py:21` |
| `quantlab/backtest_summary.py` | 14 | domain | `quantlab/backtest_summary.py` | 樣本警告規則；R4 無違規／超大觸發，原址保留；`warning_keys`，`quantlab/backtest_summary.py:7` |
| `quantlab/backup_inspection.py` | 158 | infrastructure | `quantlab/research_core/adapters/backup_inspection.py` | ZIP 與備份 metadata 讀取；E 按責任抽取；匯入違規見第 3 節；`ArchiveMetadata`，`quantlab/backup_inspection.py:24` |
| `quantlab/build_info.py` | 18 | shared | `quantlab/build_info.py` | 版本識別（與 `__version__` 同層）：讀取凍結版內建 build-info.json 的來源 commit；`build_commit`，`quantlab/build_info.py:8` |
| `quantlab/capital_scenario.py` | 113 | application | `quantlab/capital_scenario.py` | 抽樣計算與取消／deadline 協調；使用 monotonic；R4 無違規／超大觸發，原址保留；`empty_result`，`quantlab/capital_scenario.py:19` |
| `quantlab/chart_data.py` | 285 | domain | `quantlab/chart_data.py` | OHLCV 聚合規則；R4 無違規／超大觸發，原址保留；`AggregationResult`，`quantlab/chart_data.py:28` |
| `quantlab/chart_drawings.py` | 253 | infrastructure | `quantlab/chart_drawings.py` | 圖形值物件混合 DrawingStore 檔案儲存；R4 無違規／超大觸發，原址保留；`Anchor`，`quantlab/chart_drawings.py:24` |
| `quantlab/configuration.py` | 37 | domain | `quantlab/configuration.py` | BacktestConfig 純解碼；R4 無違規／超大觸發，原址保留；`config_from_json`，`quantlab/configuration.py:4` |
| `quantlab/core.py` | 342 | domain | `quantlab/core.py` | 不可變研究資料模型與驗證；`ValidationError`，`quantlab/core.py:12` |
| `quantlab/data.py` | 498 | infrastructure | `quantlab/data.py` | 本地資料匯入與 calendar 混合；`parse_timestamp`，`quantlab/data.py:24` |
| `quantlab/data_gap_report.py` | 100 | application | `quantlab/research_core/application/data_gap_report.py` | 匯入品質投影；混入 desktop 錯誤呈現；E 按責任抽取；匯入違規見第 3 節；`Gap`，`quantlab/data_gap_report.py:15` |
| `quantlab/desktop_errors.py` | 38 | presentation | `desktop_app/components/desktop_errors.py` | 桌面例外分類；混入 runtime 依賴；E 按責任抽取；匯入違規見第 3 節；`error_message`，`quantlab/desktop_errors.py:7` |
| `quantlab/desktop_feedback.py` | 171 | presentation | `quantlab/desktop_feedback.py` | 無 Qt 的 UI 完成／停止文案投影；R4 無違規／超大觸發，原址保留；`stop_presentation`，`quantlab/desktop_feedback.py:77` |
| `quantlab/desktop_runtime.py` | 119 | infrastructure | `quantlab/desktop_runtime.py` | 工作管理用例混合路徑、vault、備份與 process IO；不是整檔 composition；保留本體與既有路徑，見 G3 相依限制；匯入違規見第 3 節；`_OperationExecutorRegistry`，`quantlab/desktop_runtime.py:52` |
| `quantlab/research_core/adapters/workspace_store.py` | 297 | infrastructure | `quantlab/research_core/adapters/workspace_store.py` | E3 done: Workspace discovery and durable compatibility markers; moved bodies retain safety ordering. |
| `quantlab/research_core/adapters/settings_store.py` | 28 | infrastructure | `quantlab/research_core/adapters/settings_store.py` | E3 done: Versioned settings IO; moved bodies retain safety ordering. |
| `quantlab/research_core/adapters/state_json.py` | 30 | infrastructure | `quantlab/research_core/adapters/state_json.py` | E3 done: Bounded state JSON codec and reader; moved bodies retain safety ordering. |
| `quantlab/research_core/adapters/runtime_safety.py` | 58 | infrastructure | `quantlab/research_core/adapters/runtime_safety.py` | E3 done: WAL admission and session clock guard; moved bodies retain safety ordering. |
| `quantlab/research_core/adapters/event_log.py` | 77 | infrastructure | `quantlab/research_core/adapters/event_log.py` | E3 done: Bounded redacted status log with injected error catalog; moved bodies retain safety ordering. |
| `quantlab/research_core/adapters/walk_forward_owner.py` | 50 | infrastructure | `quantlab/research_core/adapters/walk_forward_owner.py` | E3 done: Durable original-writer claim and verification; moved bodies retain safety ordering. |
| `quantlab/research_core/application/job_manager.py` | 282 | application | `quantlab/research_core/application/job_manager.py` | E3 done: Port-driven admission, deadlines, cancellation and recovery proof; moved bodies retain safety ordering. |
| `desktop_app/research_session.py` | 378 | composition | `desktop_app/research_session.py` | E3 done: Qt session separated from Qt-free adapter defaults; moved bodies retain safety ordering. |
| `quantlab/diagnostics.py` | 127 | application | `quantlab/research_core/application/diagnostics.py` | 診斷組合用例；混有讀檔與 UI 標籤；E 按責任抽取；匯入違規見第 3 節；`fixed`，`quantlab/diagnostics.py:21` |
| `quantlab/download_import.py` | 177 | application | `quantlab/research_core/application/download_import.py` | 下載與嚴格匯入流程協調；E 按責任抽取；匯入違規見第 3 節；`import_settings`，`quantlab/download_import.py:18` |
| `quantlab/downloads.py` | 250 | infrastructure | `quantlab/downloads.py` | 官方 HTTP 與 archive 下載；R4 無違規／超大觸發，原址保留；`official_url`，`quantlab/downloads.py:38` |
| `quantlab/errors.py` | 182 | shared | `quantlab/errors.py` | 固定錯誤碼與共用例外；R4 無違規／超大觸發，原址保留；`RecoveryError`，`quantlab/errors.py:11` |
| `quantlab/idea_research.py` | 662 | application | `quantlab/research_core/application/idea_research.py` | 搜尋、擷取與候選採用流程；混有 IdeaStore；E 按責任抽取；匯入違規見第 3 節；`new_task`，`quantlab/idea_research.py:98` |
| `quantlab/idea_search.py` | 354 | infrastructure | `quantlab/idea_search.py` | Responses stream 邊界與搜尋結果處理；R4 無違規／超大觸發，原址保留；`SearchUnavailable`，`quantlab/idea_search.py:39` |
| `quantlab/idea_sources.py` | 136 | shared | `quantlab/idea_sources.py` | 固定網址與封鎖設定；R4 無違規／超大觸發，原址保留；`quantlab/idea_sources.py:1` |
| `quantlab/indicators.py` | 434 | domain | `quantlab/indicators.py` | Decimal 指標公式；R4 無違規／超大觸發，原址保留；`IndicatorResourceLimitError`，`quantlab/indicators.py:27` |
| `quantlab/job_stages.py` | 31 | shared | `quantlab/job_stages.py` | 固定工作階段標籤；R4 無違規／超大觸發，原址保留；`normalize_stage`，`quantlab/job_stages.py:6` |
| `quantlab/manual_exchange.py` | 326 | infrastructure | `quantlab/research_core/adapters/manual_exchange.py` | 手動交換檔案與 generator adapter；E 按責任抽取；匯入違規見第 3 節；`_strict`，`quantlab/manual_exchange.py:37` |
| `quantlab/market.py` | 265 | domain | `quantlab/market.py` | 不可變行情資料值；R4 無違規／超大觸發，原址保留；`MarketValidationError`，`quantlab/market.py:13` |
| `quantlab/market_history.py` | 1 | infrastructure | `quantlab/market_history.py` | T5-E4 DONE: metadata only; all implementation and consumers moved directly to the four research_core owners; no imports or exports. |
| `quantlab/market_providers.py` | 520 | infrastructure | `quantlab/market_providers.py` | 官方行情 HTTP 與 cache 實作；R4 無違規／超大觸發，原址保留；`official_url`，`quantlab/market_providers.py:60` |
| `quantlab/paper.py` | 969 | application | `quantlab/research_core/application/paper.py` | 紙上交易狀態與風控服務；混有 SQLite journal；E 按責任抽取；`JournalConflict`，`quantlab/paper.py:47` |
| `quantlab/paper_amend.py` | 46 | application | `quantlab/paper_amend.py` | 既有 paper 修改用例；R4 無違規／超大觸發，原址保留；`execute`，`quantlab/paper_amend.py:10` |
| `quantlab/paper_replay.py` | 337 | application | `quantlab/research_core/application/paper_replay.py` | 回播協調；混有 SQLite 持久化；E 按責任抽取；匯入違規見第 3 節；`_require_wal_runtime`，`quantlab/paper_replay.py:24` |
| `quantlab/paper_tab_data.py` | 133 | presentation | `quantlab/paper_tab_data.py` | 純畫面 row 投影；R4 無違規／超大觸發，原址保留；`number`，`quantlab/paper_tab_data.py:7` |
| `quantlab/payload_cleanup.py` | 121 | infrastructure | `quantlab/payload_cleanup.py` | 安裝版本目錄清理實作；R4 無違規／超大觸發，原址保留；`parse_version`，`quantlab/payload_cleanup.py:17` |
| `quantlab/product_keys.py` | 43 | shared | `quantlab/product_keys.py` | 純顯示識別字轉換；R4 無違規／超大觸發，原址保留；`converge_key`，`quantlab/product_keys.py:17` |
| `quantlab/provider.py` | 146 | infrastructure | `quantlab/provider.py` | 預設關閉 HTTP transport；匯入違規見第 3 節；`HTTPTransport`，`quantlab/provider.py:18` |
| `quantlab/replay_pacing.py` | 52 | application | `quantlab/replay_pacing.py` | 回播 pacing 與 monotonic 時鐘協調；R4 無違規／超大觸發，原址保留；`ReplayPacer`，`quantlab/replay_pacing.py:13` |
| `quantlab/reporting.py` | 358 | infrastructure | `quantlab/research_core/adapters/reporting.py` | 結果檔、CSV 匯出與資料持久化；E 按責任抽取；匯入違規見第 3 節；`saved_analysis_entries`，`quantlab/reporting.py:24` |
| `quantlab/research.py` | 1038 | application | `quantlab/research.py` | 研究 campaign 協調與 SQLite 預算混合；匯入違規見第 3 節；`registry_json_schema`，`quantlab/research.py:51` |
| `quantlab/research_analysis.py` | 545 | application | `quantlab/research_analysis.py` | 分析流程與 journal 混合；G3 provider 直接匯入；保留本體與既有路徑，見 G3 相依限制；匯入違規見第 3 節；`_safe_path`，`quantlab/research_analysis.py:60` |
| `quantlab/response_output.py` | 54 | infrastructure | `quantlab/response_output.py` | Responses wire 輸出重組；依賴 transport error；R4 無違規／超大觸發，原址保留；`CompletedOutput`，`quantlab/response_output.py:8` |
| `quantlab/runtime_support.py` | 170 | infrastructure | `quantlab/runtime_support.py` | durable IO 與 Windows mutex；不是純 shared；保留本體與既有路徑，見 G3 相依限制；`RuntimeSafetyError`，`quantlab/runtime_support.py:14` |
| `quantlab/saved_candidate_pool.py` | 1439 | application | `quantlab/saved_candidate_pool.py` | 候選來源 admission 與固定 producer profiles；保留本體與既有路徑，見 G3 相依限制；匯入違規見第 3 節；`SavedCandidatePool`，`quantlab/saved_candidate_pool.py:1160` |
| `quantlab/significance.py` | 311 | domain | `quantlab/significance.py` | 純統計推論公式；R4 無違規／超大觸發，原址保留；`_decimal`，`quantlab/significance.py:33` |
| `quantlab/sqlite_runtime.py` | 84 | infrastructure | `quantlab/sqlite_runtime.py` | 原生 SQLite 載入驗證與來源雜湊；R4 無違規／超大觸發，原址保留；`loaded_library`，`quantlab/sqlite_runtime.py:15` |
| `quantlab/startup_timing.py` | 47 | shared | `quantlab/startup_timing.py` | 共用記憶體計時工具；R4 無違規／超大觸發，原址保留；`StartupTiming`，`quantlab/startup_timing.py:11` |
| `quantlab/strategies.py` | 195 | domain | `quantlab/strategies.py` | 有限策略規則與訊號產生；`builtin_strategies`，`quantlab/strategies.py:15` |
| `quantlab/strict_json.py` | 51 | infrastructure | `quantlab/strict_json.py` | JSON 邊界含檔案讀取；不是純 shared；R4 無違規／超大觸發，原址保留；`_unique_keys`，`quantlab/strict_json.py:9` |
| `quantlab/taifex_expiries.py` | 81 | infrastructure | `quantlab/taifex_expiries.py` | 本地到期日資料讀取與驗證；R4 無違規／超大觸發，原址保留；`_iso`，`quantlab/taifex_expiries.py:15` |
| `quantlab/tls_trust.py` | 37 | infrastructure | `quantlab/tls_trust.py` | 平台 TLS trust context adapter；R4 無違規／超大觸發，原址保留；`build_trust_context`，`quantlab/tls_trust.py:11` |
| `quantlab/trade_statistics.py` | 152 | domain | `quantlab/trade_statistics.py` | 純成交描述統計；R4 無違規／超大觸發，原址保留；`_number`，`quantlab/trade_statistics.py:46` |
| `quantlab/trading/adapters/shioaji/__init__.py` | 6 | infrastructure | `quantlab/trading/adapters/shioaji/__init__.py` | 既有 adapter 實作；保留路徑；`quantlab/trading/adapters/shioaji/__init__.py:1` |
| `quantlab/trading/adapters/shioaji/gateway.py` | 419 | infrastructure | `quantlab/trading/adapters/shioaji/gateway.py` | 既有 adapter 實作；保留路徑；`ShioajiAdapter`，`quantlab/trading/adapters/shioaji/gateway.py:45` |
| `quantlab/trading/adapters/shioaji/mapping.py` | 177 | infrastructure | `quantlab/trading/adapters/shioaji/mapping.py` | 既有 adapter 實作；保留路徑；`stock_sdk_quantity`，`quantlab/trading/adapters/shioaji/mapping.py:24` |
| `quantlab/trading/adapters/shioaji/market_data.py` | 122 | infrastructure | `quantlab/trading/adapters/shioaji/market_data.py` | 既有 adapter 實作；保留路徑；`MarketDataContext`，`quantlab/trading/adapters/shioaji/market_data.py:16` |
| `quantlab/trading/adapters/shioaji/sdk.py` | 138 | infrastructure | `quantlab/trading/adapters/shioaji/sdk.py` | 既有 adapter 實作；保留路徑；`BrokerCredentials`，`quantlab/trading/adapters/shioaji/sdk.py:17` |
| `quantlab/trading/adapters/shioaji/sdk_facade.py` | 251 | infrastructure | `quantlab/trading/adapters/shioaji/sdk_facade.py` | 既有 adapter 實作；保留路徑；`_budget`，`quantlab/trading/adapters/shioaji/sdk_facade.py:25` |
| `quantlab/trading/adapters/shioaji/sdk_loader.py` | 21 | infrastructure | `quantlab/trading/adapters/shioaji/sdk_loader.py` | 既有 adapter 實作；保留路徑；`load_pinned_sdk`，`quantlab/trading/adapters/shioaji/sdk_loader.py:9` |
| `quantlab/trading/adapters/shioaji/secrets.py` | 103 | infrastructure | `quantlab/trading/adapters/shioaji/secrets.py` | 既有 adapter 實作；保留路徑；`CredentialBackend`，`quantlab/trading/adapters/shioaji/secrets.py:19` |
| `quantlab/trading/adapters/shioaji/stock_grid.py` | 97 | infrastructure | `quantlab/trading/adapters/shioaji/stock_grid.py` | 既有 adapter 實作；保留路徑；`StockGridEvidence`，`quantlab/trading/adapters/shioaji/stock_grid.py:49` |
| `quantlab/trading/adapters/shioaji/tick_stream.py` | 113 | infrastructure | `quantlab/trading/adapters/shioaji/tick_stream.py` | 既有 adapter 實作；保留路徑；`normalise_tick`，`quantlab/trading/adapters/shioaji/tick_stream.py:26` |
| `quantlab/trading/adapters/simulated/__init__.py` | 5 | infrastructure | `quantlab/trading/adapters/simulated/__init__.py` | 既有 adapter 實作；保留路徑；`quantlab/trading/adapters/simulated/__init__.py:1` |
| `quantlab/trading/adapters/simulated/broker.py` | 427 | infrastructure | `quantlab/trading/adapters/simulated/broker.py` | 既有 adapter 實作；保留路徑；`FaultPlan`，`quantlab/trading/adapters/simulated/broker.py:41` |
| `quantlab/trading/adapters/simulated/tick_feed.py` | 74 | infrastructure | `quantlab/trading/adapters/simulated/tick_feed.py` | 既有 adapter 實作；保留路徑；`SimulatedTickFeed`，`quantlab/trading/adapters/simulated/tick_feed.py:17` |
| `quantlab/trading/adapters/storage/__init__.py` | 1 | infrastructure | `quantlab/trading/adapters/storage/__init__.py` | 既有 adapter 實作；保留路徑；`quantlab/trading/adapters/storage/__init__.py:1` |
| `quantlab/trading/adapters/storage/ledger.py` | 141 | infrastructure | `quantlab/trading/adapters/storage/ledger.py` | 既有 adapter 實作；保留路徑；`Ledger`，`quantlab/trading/adapters/storage/ledger.py:14` |
| `quantlab/trading/application/__init__.py` | 1 | application | `quantlab/trading/application/__init__.py` | 既有交易用例／契約；保留路徑；`quantlab/trading/application/__init__.py:1` |
| `quantlab/trading/application/broker_settings.py` | 252 | application | `quantlab/trading/application/broker_settings.py` | 既有交易用例／契約；保留路徑；`BrokerSettings`，`quantlab/trading/application/broker_settings.py:14` |
| `quantlab/trading/application/codec.py` | 117 | application | `quantlab/trading/application/codec.py` | 既有交易用例／契約；保留路徑；`register`，`quantlab/trading/application/codec.py:15` |
| `quantlab/trading/application/concurrency.py` | 40 | application | `quantlab/trading/application/concurrency.py` | 既有交易用例／契約；保留路徑；`WriterLock`，`quantlab/trading/application/concurrency.py:8` |
| `quantlab/trading/application/context.py` | 102 | application | `quantlab/trading/application/context.py` | 既有交易用例／契約；保留路徑；`AccountGateway`，`quantlab/trading/application/context.py:22` |
| `quantlab/trading/application/contextnavigation.py` | 143 | application | `quantlab/trading/application/contextnavigation.py` | 既有交易用例／契約；保留路徑；`_failure`，`quantlab/trading/application/contextnavigation.py:12` |
| `quantlab/trading/application/contracts.py` | 360 | application | `quantlab/trading/application/contracts.py` | 既有交易用例／契約；保留路徑；`MarketHealthView`，`quantlab/trading/application/contracts.py:17` |
| `quantlab/trading/application/coordinator.py` | 187 | application | `quantlab/trading/application/coordinator.py` | 既有交易用例／契約；保留路徑；`_attention`，`quantlab/trading/application/coordinator.py:27` |
| `quantlab/trading/application/engine.py` | 505 | application | `quantlab/trading/application/engine.py` | 既有交易用例／契約；保留路徑；`TradingEngine`，`quantlab/trading/application/engine.py:36` |
| `quantlab/trading/application/errors.py` | 48 | application | `quantlab/trading/application/errors.py` | 既有交易用例／契約；保留路徑；`quantlab/trading/application/errors.py:1` |
| `quantlab/trading/application/events.py` | 253 | application | `quantlab/trading/application/events.py` | 既有交易用例／契約；保留路徑；`cursor`，`quantlab/trading/application/events.py:26` |
| `quantlab/trading/application/execution.py` | 115 | application | `quantlab/trading/application/execution.py` | 既有交易用例／契約；保留路徑；`ExecutionService`，`quantlab/trading/application/execution.py:18` |
| `quantlab/trading/application/facade.py` | 139 | application | `quantlab/trading/application/facade.py` | 既有交易用例／契約；保留路徑；`LocalFacade`，`quantlab/trading/application/facade.py:19` |
| `quantlab/trading/application/lifecycle.py` | 364 | application | `quantlab/trading/application/lifecycle.py` | 既有交易用例／契約；保留路徑；`_issue`，`quantlab/trading/application/lifecycle.py:24` |
| `quantlab/trading/application/lifecycle_models.py` | 39 | application | `quantlab/trading/application/lifecycle_models.py` | 既有交易用例／契約；保留路徑；`CorporateActionJob`，`quantlab/trading/application/lifecycle_models.py:11` |
| `quantlab/trading/application/live_market.py` | 377 | application | `quantlab/trading/application/live_market.py` | 既有交易用例／契約；保留路徑；`_affected_minute`，`quantlab/trading/application/live_market.py:41` |
| `quantlab/trading/application/market_cycle.py` | 27 | application | `quantlab/trading/application/market_cycle.py` | 既有交易用例／契約；保留路徑；`poll_market`，`quantlab/trading/application/market_cycle.py:12` |
| `quantlab/trading/application/market_views.py` | 45 | application | `quantlab/trading/application/market_views.py` | 既有交易用例／契約；保留路徑；`market_watch_view`，`quantlab/trading/application/market_views.py:10` |
| `quantlab/trading/application/performance.py` | 187 | application | `quantlab/trading/application/performance.py` | 既有交易用例／契約；保留路徑；`VersionEquityTrack`，`quantlab/trading/application/performance.py:29` |
| `quantlab/trading/application/provenance.py` | 37 | application | `quantlab/trading/application/provenance.py` | 既有交易用例／契約；保留路徑；`ProducerProfile`，`quantlab/trading/application/provenance.py:11` |
| `quantlab/trading/application/readiness_session.py` | 240 | application | `quantlab/trading/application/readiness_session.py` | 既有交易用例／契約；保留路徑；`ReadinessState`，`quantlab/trading/application/readiness_session.py:22` |
| `quantlab/trading/application/reconciliation_state.py` | 23 | application | `quantlab/trading/application/reconciliation_state.py` | 既有交易用例／契約；保留路徑；`confirmed_availability`，`quantlab/trading/application/reconciliation_state.py:10` |
| `quantlab/trading/application/reconciliation_views.py` | 66 | application | `quantlab/trading/application/reconciliation_views.py` | 既有交易用例／契約；保留路徑；`differences`，`quantlab/trading/application/reconciliation_views.py:11` |
| `quantlab/trading/application/registry.py` | 32 | application | `quantlab/trading/application/registry.py` | 既有交易用例／契約；保留路徑；`initialize`，`quantlab/trading/application/registry.py:12` |
| `quantlab/trading/application/research.py` | 155 | application | `quantlab/trading/application/research.py` | 既有交易用例／契約；保留路徑；`ResearchTrade`，`quantlab/trading/application/research.py:19` |
| `quantlab/trading/application/reservations.py` | 40 | application | `quantlab/trading/application/reservations.py` | 既有交易用例／契約；保留路徑；`current_reservations`，`quantlab/trading/application/reservations.py:16` |
| `quantlab/trading/application/scope.py` | 36 | application | `quantlab/trading/application/scope.py` | 既有交易用例／契約；保留路徑；`refresh_scope`，`quantlab/trading/application/scope.py:15` |
| `quantlab/trading/application/sessions.py` | 236 | application | `quantlab/trading/application/sessions.py` | 既有交易用例／契約；保留路徑；`SessionContext`，`quantlab/trading/application/sessions.py:29` |
| `quantlab/trading/application/state.py` | 101 | application | `quantlab/trading/application/state.py` | 既有交易用例／契約；保留路徑；`StrategyRecord`，`quantlab/trading/application/state.py:21` |
| `quantlab/trading/application/views.py` | 294 | application | `quantlab/trading/application/views.py` | 既有交易用例／契約；保留路徑；`_financial_facts_current`，`quantlab/trading/application/views.py:22` |
| `quantlab/trading/application/watchlist.py` | 56 | application | `quantlab/trading/application/watchlist.py` | 既有交易用例／契約；保留路徑；`validate_watchlist`，`quantlab/trading/application/watchlist.py:15` |
| `quantlab/trading/application/workflows.py` | 235 | application | `quantlab/trading/application/workflows.py` | 既有交易用例／契約；保留路徑；`run_research`，`quantlab/trading/application/workflows.py:27` |
| `quantlab/trading/domain/__init__.py` | 1 | domain | `quantlab/trading/domain/__init__.py` | 既有純交易模型／規則；保留路徑；`quantlab/trading/domain/__init__.py:1` |
| `quantlab/trading/domain/arithmetic.py` | 23 | domain | `quantlab/trading/domain/arithmetic.py` | 既有純交易模型／規則；保留路徑；`decimal_operation`，`quantlab/trading/domain/arithmetic.py:14` |
| `quantlab/trading/domain/calendar.py` | 86 | domain | `quantlab/trading/domain/calendar.py` | 既有純交易模型／規則；保留路徑；`TradingSession`，`quantlab/trading/domain/calendar.py:10` |
| `quantlab/trading/domain/costs.py` | 104 | domain | `quantlab/trading/domain/costs.py` | 既有純交易模型／規則；保留路徑；`FeeSchedule`，`quantlab/trading/domain/costs.py:19` |
| `quantlab/trading/domain/freshness.py` | 57 | domain | `quantlab/trading/domain/freshness.py` | 既有純交易模型／規則；保留路徑；`Freshness`，`quantlab/trading/domain/freshness.py:10` |
| `quantlab/trading/domain/lifecycle.py` | 134 | domain | `quantlab/trading/domain/lifecycle.py` | 既有純交易模型／規則；保留路徑；`CorporateAction`，`quantlab/trading/domain/lifecycle.py:18` |
| `quantlab/trading/domain/live_bars.py` | 200 | domain | `quantlab/trading/domain/live_bars.py` | 既有純交易模型／規則；保留路徑；`LiveBar`，`quantlab/trading/domain/live_bars.py:19` |
| `quantlab/trading/domain/models.py` | 458 | domain | `quantlab/trading/domain/models.py` | 既有純交易模型／規則；保留路徑；`Market`，`quantlab/trading/domain/models.py:12` |
| `quantlab/trading/domain/policies.py` | 107 | domain | `quantlab/trading/domain/policies.py` | 既有純交易模型／規則；保留路徑；`HoldingWindow`，`quantlab/trading/domain/policies.py:14` |
| `quantlab/trading/domain/quote_stats.py` | 46 | domain | `quantlab/trading/domain/quote_stats.py` | 既有純交易模型／規則；保留路徑；`TradeDateClose`，`quantlab/trading/domain/quote_stats.py:13` |
| `quantlab/trading/domain/risk.py` | 204 | domain | `quantlab/trading/domain/risk.py` | 既有純交易模型／規則；保留路徑；`RiskPolicy`，`quantlab/trading/domain/risk.py:15` |
| `quantlab/trading/domain/strategy.py` | 278 | domain | `quantlab/trading/domain/strategy.py` | 既有純交易模型／規則；保留路徑；`Rule`，`quantlab/trading/domain/strategy.py:20` |
| `quantlab/trading/domain/ticks.py` | 33 | domain | `quantlab/trading/domain/ticks.py` | 既有純交易模型／規則；保留路徑；`Tick`，`quantlab/trading/domain/ticks.py:11` |
| `quantlab/trading/domain/validation.py` | 45 | domain | `quantlab/trading/domain/validation.py` | 既有純交易模型／規則；保留路徑；`DomainError`，`quantlab/trading/domain/validation.py:7` |
| `quantlab/trading/ports/__init__.py` | 1 | application | `quantlab/trading/ports/__init__.py` | port／資料契約，不是服務實作；保留路徑；`quantlab/trading/ports/__init__.py:1` |
| `quantlab/trading/ports/contracts.py` | 247 | application | `quantlab/trading/ports/contracts.py` | port／資料契約，不是服務實作；保留路徑；`ConnectionState`，`quantlab/trading/ports/contracts.py:14` |
| `quantlab/trading/ports/interfaces.py` | 70 | application | `quantlab/trading/ports/interfaces.py` | port／資料契約，不是服務實作；保留路徑；`Clock`，`quantlab/trading/ports/interfaces.py:22` |
| `quantlab/trading/ports/storage.py` | 30 | application | `quantlab/trading/ports/storage.py` | port／資料契約，不是服務實作；保留路徑；`Fence`，`quantlab/trading/ports/storage.py:10` |
| `quantlab/trading/ports/tick_stream.py` | 38 | application | `quantlab/trading/ports/tick_stream.py` | port／資料契約，不是服務實作；保留路徑；`TickLoss`，`quantlab/trading/ports/tick_stream.py:9` |
| `quantlab/trading/runtime/__init__.py` | 1 | composition | `quantlab/trading/runtime/__init__.py` | 既有 runtime 組裝與 process/IPC 支援邊界；保留路徑；`quantlab/trading/runtime/__init__.py:1` |
| `quantlab/trading/runtime/bootstrap.py` | 719 | composition | `quantlab/trading/runtime/bootstrap.py` | 既有 runtime 組裝與 process/IPC 支援邊界；保留路徑；`WallClock`，`quantlab/trading/runtime/bootstrap.py:26` |
| `quantlab/trading/runtime/broker.py` | 353 | composition | `quantlab/trading/runtime/broker.py` | 既有 runtime 組裝與 process/IPC 支援邊界；保留路徑；`_pairs`，`quantlab/trading/runtime/broker.py:31` |
| `quantlab/trading/runtime/build.py` | 366 | composition | `quantlab/trading/runtime/build.py` | 既有 runtime 組裝與 process/IPC 支援邊界；保留路徑；`SimulationClock`，`quantlab/trading/runtime/build.py:28` |
| `quantlab/trading/runtime/config.py` | 360 | composition | `quantlab/trading/runtime/config.py` | 既有 runtime 組裝與 process/IPC 支援邊界；保留路徑；`RuntimeLaunch`，`quantlab/trading/runtime/config.py:27` |
| `quantlab/trading/runtime/context_client.py` | 374 | composition | `quantlab/trading/runtime/context_client.py` | 既有 runtime 組裝與 process/IPC 支援邊界；保留路徑；`_alive`，`quantlab/trading/runtime/context_client.py:29` |
| `quantlab/trading/runtime/control_secret.py` | 37 | composition | `quantlab/trading/runtime/control_secret.py` | 既有 runtime 組裝與 process/IPC 支援邊界；保留路徑；`_Blob`，`quantlab/trading/runtime/control_secret.py:8` |
| `quantlab/trading/runtime/gateway_cache.py` | 214 | composition | `quantlab/trading/runtime/gateway_cache.py` | 既有 runtime 組裝與 process/IPC 支援邊界；保留路徑；`ReadOnlyGatewayCache`，`quantlab/trading/runtime/gateway_cache.py:21` |
| `quantlab/trading/runtime/ipc.py` | 98 | composition | `quantlab/trading/runtime/ipc.py` | 既有 runtime 組裝與 process/IPC 支援邊界；保留路徑；`Session`，`quantlab/trading/runtime/ipc.py:22` |
| `quantlab/trading/runtime/live_market.py` | 106 | composition | `quantlab/trading/runtime/live_market.py` | 既有 runtime 組裝與 process/IPC 支援邊界；保留路徑；`CalendarResolver`，`quantlab/trading/runtime/live_market.py:15` |
| `quantlab/trading/runtime/protocol.py` | 69 | composition | `quantlab/trading/runtime/protocol.py` | 既有 runtime 組裝與 process/IPC 支援邊界；保留路徑；`Operation`，`quantlab/trading/runtime/protocol.py:14` |
| `quantlab/trading/runtime/provenance.py` | 20 | composition | `quantlab/trading/runtime/provenance.py` | 既有 runtime 組裝與 process/IPC 支援邊界；保留路徑；`compute_profile`，`quantlab/trading/runtime/provenance.py:11` |
| `quantlab/trading/runtime/research_worker.py` | 402 | composition | `quantlab/trading/runtime/research_worker.py` | 既有 runtime 組裝與 process/IPC 支援邊界；保留路徑；`WorkerFault`，`quantlab/trading/runtime/research_worker.py:41` |
| `quantlab/trading/runtime/server.py` | 288 | composition | `quantlab/trading/runtime/server.py` | 既有 runtime 組裝與 process/IPC 支援邊界；保留路徑；`_metrics`，`quantlab/trading/runtime/server.py:25` |
| `quantlab/trading/runtime/unix_socket.py` | 108 | composition | `quantlab/trading/runtime/unix_socket.py` | 既有 runtime 組裝與 process/IPC 支援邊界；保留路徑；`_prefix`，`quantlab/trading/runtime/unix_socket.py:19` |
| `quantlab/trading/runtime/watchlist_settings.py` | 39 | composition | `quantlab/trading/runtime/watchlist_settings.py` | 既有 runtime 組裝與 process/IPC 支援邊界；保留路徑；`WatchlistSettings`，`quantlab/trading/runtime/watchlist_settings.py:14` |
| `quantlab/ui_preferences.py` | 29 | presentation | `quantlab/ui_preferences.py` | 無 Qt 的 UI 偏好投影；R4 無違規／超大觸發，原址保留；`page_row`，`quantlab/ui_preferences.py:4` |
| `quantlab/update_check.py` | 86 | infrastructure | `quantlab/update_check.py` | 使用者觸發的 HTTP 版本查詢；R4 無違規／超大觸發，原址保留；`UpdateResult`，`quantlab/update_check.py:28` |
| `quantlab/value_bounds.py` | 71 | domain | `quantlab/value_bounds.py` | 依賴 core 的數值／metadata 規則；不是 shared；R4 無違規／超大觸發，原址保留；`_bounded_number`，`quantlab/value_bounds.py:11` |
| `quantlab/verdict.py` | 109 | domain | `quantlab/verdict.py` | 純 OOS 顯示判定規則；R4 無違規／超大觸發，原址保留；`_number`，`quantlab/verdict.py:19` |
| `quantlab/walk_forward.py` | 814 | application | `quantlab/research_core/application/walk_forward.py` | 固定候選池選擇協調與 SQLite state；E 按責任抽取；匯入違規見第 3 節；`_bounds`，`quantlab/walk_forward.py:39` |
| `quantlab/web_fetch.py` | 368 | infrastructure | `quantlab/web_fetch.py` | 公開 HTTPS 文件擷取 adapter；R4 無違規／超大觸發，原址保留；`FetchBlocked`，`quantlab/web_fetch.py:54` |
| `quantlab/wf_estimate.py` | 21 | presentation | `quantlab/wf_estimate.py` | 畫面時間估計；R4 無違規／超大觸發，原址保留；`estimated_seconds`，`quantlab/wf_estimate.py:11` |
| `quantlab/windows_paths.py` | 54 | shared | `quantlab/windows_paths.py` | 跨層路徑拼寫工具；無讀寫副作用；保留本體與既有路徑，見 G3 相依限制；`canonical_path`，`quantlab/windows_paths.py:14` |
| `tools/bench_backtest_scale.py` | 57 | tooling | `tools/bench_backtest_scale.py` | 開發／打包／驗證／範例腳本；不屬 runtime layers；`main`，`tools/bench_backtest_scale.py:17` |
| `tools/bench_worker_latency.py` | 189 | tooling | `tools/bench_worker_latency.py` | 開發／打包／驗證／範例腳本；不屬 runtime layers；`summary`，`tools/bench_worker_latency.py:23` |
| `tools/bump_version.py` | 52 | tooling | `tools/bump_version.py` | 開發／打包／驗證／範例腳本；不屬 runtime layers；`versions`，`tools/bump_version.py:27` |
| `tools/check_layers.py` | 218 | tooling | `tools/check_layers.py` | R1 全 repo 匯入分層閘門；只解析來源、不執行產品碼；`tools/check_layers.py:1` |
| `tools/check_trading_architecture.py` | 276 | tooling | `tools/check_trading_architecture.py` | 開發／打包／驗證／範例腳本；不屬 runtime layers；`Finding`，`tools/check_trading_architecture.py:22` |
| `tools/ci_changes.py` | 95 | tooling | `tools/ci_changes.py` | 開發／打包／驗證／範例腳本；不屬 runtime layers；`is_doc_candidate`，`tools/ci_changes.py:23` |
| `tools/diagnose_paper_replay.py` | 1071 | tooling | `tools/diagnose_paper_replay.py` | 開發／打包／驗證／範例腳本；不屬 runtime layers；`Timings`，`tools/diagnose_paper_replay.py:26` |
| `tools/diagnose_research_phases.py` | 401 | tooling | `tools/diagnose_research_phases.py` | 開發／打包／驗證／範例腳本；不屬 runtime layers；`source_key`，`tools/diagnose_research_phases.py:36` |
| `tools/diagnose_wfo_storage.py` | 472 | tooling | `tools/diagnose_wfo_storage.py` | 開發／打包／驗證／範例腳本；不屬 runtime layers；`canonical`，`tools/diagnose_wfo_storage.py:39` |
| `tools/extract_desktop_smoke_r2.py` | 51 | tooling | `tools/extract_desktop_smoke_r2.py` | 開發／打包／驗證／範例腳本；不屬 runtime layers；`main`，`tools/extract_desktop_smoke_r2.py:23` |
| `tools/generate_significance_goldens.py` | 24 | tooling | `tools/generate_significance_goldens.py` | 開發／打包／驗證／範例腳本；不屬 runtime layers；`generate`，`tools/generate_significance_goldens.py:10` |
| `tools/generate_welch_goldens.py` | 28 | tooling | `tools/generate_welch_goldens.py` | 開發／打包／驗證／範例腳本；不屬 runtime layers；`generate`，`tools/generate_welch_goldens.py:9` |
| `tools/install_desktop_auth.py` | 114 | tooling | `tools/install_desktop_auth.py` | 開發／打包／驗證／範例腳本；不屬 runtime layers；`requirements_text`，`tools/install_desktop_auth.py:26` |
| `tools/install_sqlite_runtime.py` | 170 | tooling | `tools/install_sqlite_runtime.py` | 開發／打包／驗證／範例腳本；不屬 runtime layers；`reject_links`，`tools/install_sqlite_runtime.py:39` |
| `tools/list_unverified_goldens.py` | 55 | tooling | `tools/list_unverified_goldens.py` | 開發／打包／驗證／範例腳本；不屬 runtime layers；`golden_entries`，`tools/list_unverified_goldens.py:21` |
| `tools/lm1_slice1_probe.py` | 125 | tooling | `tools/lm1_slice1_probe.py` | 開發／打包／驗證／範例腳本；不屬 runtime layers；`measure`，`tools/lm1_slice1_probe.py:16` |
| `tools/m1_market_probe.py` | 122 | tooling | `tools/m1_market_probe.py` | 開發／打包／驗證／範例腳本；不屬 runtime layers；`read_keys`，`tools/m1_market_probe.py:40` |
| `tools/make_icon.py` | 58 | tooling | `tools/make_icon.py` | 開發／打包／驗證／範例腳本；不屬 runtime layers；`_chunk`，`tools/make_icon.py:12` |
| `tools/measure_ci_margin.py` | 83 | tooling | `tools/measure_ci_margin.py` | 開發／打包／驗證／範例腳本；不屬 runtime layers；`summarize`，`tools/measure_ci_margin.py:20` |
| `tools/owned_trading_engine.py` | 134 | tooling | `tools/owned_trading_engine.py` | M2-8 測試／開發引擎生命週期；原生 Python 啟動、保留自有 Popen 身分、正常認證關閉及失敗清理；CI 端點移除競態仍須保留程序零退出；產品 runtime 不匯入。 |
| `tools/probe_windows_guest_host.py` | 224 | tooling | `tools/probe_windows_guest_host.py` | 開發／打包／驗證／範例腳本；不屬 runtime layers；`query_kvm_api`，`tools/probe_windows_guest_host.py:42` |
| `tools/quality_gate.py` | 244 | tooling | `tools/quality_gate.py` | 開發／打包／驗證／範例腳本；不屬 runtime layers；`v2_import_allowance`，`tools/quality_gate.py:36` |
| `tools/research_app.py` | 404 | tooling | `tools/research_app.py` | 開發／打包／驗證／範例腳本；不屬 runtime layers；`guard`，`tools/research_app.py:37` |
| `tools/research_campaign.py` | 95 | tooling | `tools/research_campaign.py` | 開發／打包／驗證／範例腳本；不屬 runtime layers；`run_fixture_campaign`，`tools/research_campaign.py:21` |
| `tools/run_test_group.py` | 620 | tooling | `tools/run_test_group.py` | 開發／打包／驗證／範例腳本；不屬 runtime layers；`core_shard_for_module`，`tools/run_test_group.py:78` |
| `tools/store_sinopac_key.py` | 59 | tooling | `tools/store_sinopac_key.py` | 開發／打包／驗證／範例腳本；不屬 runtime layers；`_write`，`tools/store_sinopac_key.py:35` |
| `tools/trading_load_probe.py` | 494 | tooling | `tools/trading_load_probe.py` | 開發／打包／驗證／範例腳本；不屬 runtime layers；`process_memory`，`tools/trading_load_probe.py:42` |
| `tools/trading_load_report.py` | 10 | tooling | `tools/trading_load_report.py` | 開發／打包／驗證／範例腳本；不屬 runtime layers；`write_report`，`tools/trading_load_report.py:9` |
| `tools/ui_readability_audit.py` | 217 | tooling | `tools/ui_readability_audit.py` | 開發／打包／驗證／範例腳本；不屬 runtime layers；`_luminance`，`tools/ui_readability_audit.py:26` |
| `tools/ui_redesign_preview.py` | 210 | tooling | `tools/ui_redesign_preview.py` | 開發／打包／驗證／範例腳本；不屬 runtime layers；`isolate`，`tools/ui_redesign_preview.py:15` |
| `tools/ui_snapshot.py` | 391 | tooling | `tools/ui_snapshot.py` | 開發／打包／驗證／範例腳本；不屬 runtime layers；`parse_size`，`tools/ui_snapshot.py:19` |
| `tools/ui_test_gate.py` | 252 | tooling | `tools/ui_test_gate.py` | 開發／打包／驗證／範例腳本；不屬 runtime layers；`producer_assignments`，`tools/ui_test_gate.py:26` |
| `tools/ui_theme_diff.py` | 63 | tooling | `tools/ui_theme_diff.py` | 開發／打包／驗證／範例腳本；不屬 runtime layers；`compare`，`tools/ui_theme_diff.py:14` |
| `tools/update_taifex_expiries.py` | 107 | tooling | `tools/update_taifex_expiries.py` | 開發／打包／驗證／範例腳本；不屬 runtime layers；`SettlementTable`，`tools/update_taifex_expiries.py:17` |
| `tools/validate_core_shards.py` | 282 | tooling | `tools/validate_core_shards.py` | 開發／打包／驗證／範例腳本；不屬 runtime layers；`read_core_report`，`tools/validate_core_shards.py:70` |
| `tools/validate_market_download.py` | 58 | tooling | `tools/validate_market_download.py` | 開發／打包／驗證／範例腳本；不屬 runtime layers；`validate`，`tools/validate_market_download.py:17` |
| `tools/validate_market_history_import.py` | 101 | tooling | `tools/validate_market_history_import.py` | 開發／打包／驗證／範例腳本；不屬 runtime layers；`validate`，`tools/validate_market_history_import.py:23` |
| `tools/validate_official_history.py` | 408 | tooling | `tools/validate_official_history.py` | 開發／打包／驗證／範例腳本；不屬 runtime layers；`verified_oct8_calendar`，`tools/validate_official_history.py:35` |
| `tools/validate_real_ai.py` | 396 | tooling | `tools/validate_real_ai.py` | 開發／打包／驗證／範例腳本；不屬 runtime layers；`sha256_file`，`tools/validate_real_ai.py:110` |
| `tools/validate_web_search.py` | 164 | tooling | `tools/validate_web_search.py` | 開發／打包／驗證／範例腳本；不屬 runtime layers；`summarize`，`tools/validate_web_search.py:31` |
| `tools/verify_format_equivalence.py` | 104 | tooling | `tools/verify_format_equivalence.py` | 開發／打包／驗證／範例腳本；不屬 runtime layers；`equivalent`，`tools/verify_format_equivalence.py:26` |
| `trading_entry.py` | 11 | composition | `trading_entry.py` | 根目錄 launcher／桌面接線；保留路徑；`launch`，`trading_entry.py:6` |
| `trading_runtime.py` | 103 | composition | `trading_runtime.py` | 根目錄 launcher／桌面接線；保留路徑；`default_root`，`trading_runtime.py:18` |

| `quantlab/research_core/__init__.py` | 0 | shared | `quantlab/research_core/__init__.py` | PR D; slice 2a responsibility owner |
| `quantlab/research_core/adapters/job_process.py` | 326 | application | `quantlab/research_core/adapters/job_process.py` | PR D; slice 2a real owner |
| `quantlab/research_core/adapters/job_worker.py` | 198 | application | `quantlab/research_core/adapters/job_worker.py` | PR D; slice 2a real owner |
| `quantlab/research_core/adapters/saved_pool_source.py` | 297 | application | `quantlab/research_core/adapters/saved_pool_source.py` | PR D; slice 2a real owner |
| `quantlab/research_core/adapters/workspace_backup.py` | 334 | infrastructure | `quantlab/research_core/adapters/workspace_backup.py` | PR D; slice 2a real owner |
| `quantlab/research_core/adapters/__init__.py` | 0 | infrastructure | `quantlab/research_core/adapters/__init__.py` | PR D; slice 2a owner; extracted orchestration retains application classification |
| `quantlab/research_core/application/job_requests.py` | 264 | application | `quantlab/research_core/application/job_requests.py` | PR D; slice 2a real owner |
| `quantlab/research_core/application/saved_pool_attempts.py` | 302 | application | `quantlab/research_core/application/saved_pool_attempts.py` | PR D; slice 2a real owner |
| `quantlab/research_core/application/saved_pool_validation.py` | 442 | application | `quantlab/research_core/application/saved_pool_validation.py` | PR D; slice 2a real owner |
| `quantlab/research_core/application/__init__.py` | 1 | application | `quantlab/research_core/application/__init__.py` | PR D; slice 2a real owner |
| `quantlab/research_core/domain/job_protocol.py` | 53 | domain | `quantlab/research_core/domain/job_protocol.py` | PR D; slice 2a real owner |
| `quantlab/research_core/domain/saved_pool.py` | 52 | domain | `quantlab/research_core/domain/saved_pool.py` | PR D; slice 2a real owner |
| `quantlab/research_core/ports/jobs.py` | 26 | application | `quantlab/research_core/ports/jobs.py` | PR D; slice 2a real owner |
| `quantlab/research_core/ports/__init__.py` | 1 | application | `quantlab/research_core/ports/__init__.py` | PR D; slice 2a real owner |
| `tools/refactor/split_core_runtime.py` | 626 | tooling | `tools/refactor/split_core_runtime.py` | PR D reproducible repair |
| `tools/refactor/split_core_controller_fixes.py` | 136 | tooling | `tools/refactor/split_core_controller_fixes.py` | PR D reproducible repair |

| `quantlab/assistant/application/connection_contracts.py` | 420 | application | `quantlab/assistant/application/connection_contracts.py` | PR D slice 2b responsibility owner |
| `quantlab/assistant/application/connection_controller.py` | 387 | application | `quantlab/assistant/application/connection_controller.py` | PR D slice 2b responsibility owner |
| `quantlab/assistant/application/context_usage.py` | 9 | application | `quantlab/assistant/application/context_usage.py` | PR D slice 2b responsibility owner |
| `quantlab/assistant/domain/connection_errors.py` | 15 | domain | `quantlab/assistant/domain/connection_errors.py` | PR D slice 2b responsibility owner |
| `quantlab/assistant/ports/connection.py` | 21 | application | `quantlab/assistant/ports/connection.py` | PR D slice 2b responsibility owner |
| `desktop_app/connection_composition.py` | 17 | composition | `desktop_app/connection_composition.py` | PR D slice 2b responsibility owner |
| `desktop_app/features/assistant/connection_presenter.py` | 233 | presentation | `desktop_app/features/assistant/connection_presenter.py` | PR D slice 2b responsibility owner |
| `desktop_app/features/capital_scenario/presenter.py` | 29 | presentation | `desktop_app/features/capital_scenario/presenter.py` | PR D slice 2b responsibility owner |
| `desktop_app/features/walk_forward/rows.py` | 56 | presentation | `desktop_app/features/walk_forward/rows.py` | PR D slice 2b responsibility owner |
| `quantlab/assistant/adapters/chatgpt/connection_worker.py` | 189 | infrastructure | `quantlab/assistant/adapters/chatgpt/connection_worker.py` | PR D slice 2b responsibility owner |
| `quantlab/assistant/adapters/chatgpt/connection_probe.py` | 72 | infrastructure | `quantlab/assistant/adapters/chatgpt/connection_probe.py` | PR D slice 2b responsibility owner |
| `quantlab/research_core/application/walk_forward_operations.py` | 206 | application | `quantlab/research_core/application/walk_forward_operations.py` | PR D slice 2b responsibility owner |
| `quantlab/research_core/application/walk_forward_projection.py` | 74 | application | `quantlab/research_core/application/walk_forward_projection.py` | PR D slice 2b responsibility owner |
| `quantlab/research_core/application/walk_forward_inputs.py` | 15 | application | `quantlab/research_core/application/walk_forward_inputs.py` | PR D slice 2b responsibility owner |

| `quantlab/assistant/adapters/chatgpt/account_paths.py` | 26 | infrastructure | `quantlab/assistant/adapters/chatgpt/account_paths.py` | T4 extracted owner; behaviour preserved. |
| `quantlab/assistant/adapters/chatgpt/account_store.py` | 179 | infrastructure | `quantlab/assistant/adapters/chatgpt/account_store.py` | T4 extracted owner; behaviour preserved. |
| `quantlab/assistant/adapters/chatgpt/account_summary.py` | 32 | infrastructure | `quantlab/assistant/adapters/chatgpt/account_summary.py` | T4 extracted owner; behaviour preserved. |
| `quantlab/assistant/adapters/chatgpt/campaign_receipts.py` | 70 | infrastructure | `quantlab/assistant/adapters/chatgpt/campaign_receipts.py` | T4 extracted owner; behaviour preserved. |
| `quantlab/assistant/adapters/chatgpt/finished_reconciliation.py` | 88 | infrastructure | `quantlab/assistant/adapters/chatgpt/finished_reconciliation.py` | T4 extracted owner; behaviour preserved. |
| `quantlab/assistant/adapters/chatgpt/identity.py` | 221 | infrastructure | `quantlab/assistant/adapters/chatgpt/identity.py` | T4 extracted owner; behaviour preserved. |
| `quantlab/assistant/adapters/chatgpt/loopback.py` | 92 | infrastructure | `quantlab/assistant/adapters/chatgpt/loopback.py` | T4 extracted owner; behaviour preserved. |
| `quantlab/assistant/adapters/chatgpt/provenance.py` | 91 | infrastructure | `quantlab/assistant/adapters/chatgpt/provenance.py` | T4 extracted owner; behaviour preserved. |
| `quantlab/assistant/adapters/chatgpt/resolution_audit.py` | 209 | infrastructure | `quantlab/assistant/adapters/chatgpt/resolution_audit.py` | T4 extracted owner; behaviour preserved. |
| `quantlab/assistant/adapters/chatgpt/response_stream.py` | 167 | infrastructure | `quantlab/assistant/adapters/chatgpt/response_stream.py` | T4 extracted owner; behaviour preserved. |
| `quantlab/assistant/adapters/chatgpt/transport.py` | 127 | infrastructure | `quantlab/assistant/adapters/chatgpt/transport.py` | T4 extracted owner; behaviour preserved. |
| `quantlab/assistant/adapters/chatgpt/unknown_reconciliation.py` | 88 | infrastructure | `quantlab/assistant/adapters/chatgpt/unknown_reconciliation.py` | T4 extracted owner; behaviour preserved. |
| `quantlab/assistant/adapters/chatgpt/vault.py` | 174 | infrastructure | `quantlab/assistant/adapters/chatgpt/vault.py` | T4 extracted owner; behaviour preserved. |
| `quantlab/assistant/domain/auth_protocol.py` | 186 | domain | `quantlab/assistant/domain/auth_protocol.py` | T4 extracted owner; behaviour preserved. |
| `quantlab/assistant/domain/auth_tokens.py` | 45 | domain | `quantlab/assistant/domain/auth_tokens.py` | T4 extracted owner; behaviour preserved. |
| `quantlab/assistant/domain/plan_protocol.py` | 183 | domain | `quantlab/assistant/domain/plan_protocol.py` | T4 extracted owner; behaviour preserved. |
| `quantlab/assistant/domain/source_components.py` | 28 | domain | `quantlab/assistant/domain/source_components.py` | T4 extracted owner; behaviour preserved. |
| `quantlab/assistant/ports/auth.py` | 25 | application | `quantlab/assistant/ports/auth.py` | T4 extracted owner; behaviour preserved. |
| `quantlab/research_core/domain/receipts.py` | 65 | domain | `quantlab/research_core/domain/receipts.py` | T4 extracted owner; behaviour preserved. |
| `quantlab/shared/runtime_errors.py` | 5 | shared | `quantlab/shared/runtime_errors.py` | T4 extracted owner; behaviour preserved. |
| `tools/refactor/adapt_test_paths.py` | 352 | tooling | `tools/refactor/adapt_test_paths.py` | T4 extracted owner; behaviour preserved. |
| `tools/refactor/extract_runtime_error.py` | 139 | tooling | `tools/refactor/extract_runtime_error.py` | T4 extracted owner; behaviour preserved. |
| `tools/refactor/move_desktop_app.py` | 394 | tooling | `tools/refactor/move_desktop_app.py` | T4 extracted owner; behaviour preserved. |
| `tools/refactor/repair_paths.py` | 283 | tooling | `tools/refactor/repair_paths.py` | T4 extracted owner; behaviour preserved. |
| `tools/refactor/split_core_assistant.py` | 200 | tooling | `tools/refactor/split_core_assistant.py` | PR D reproducible repair |
| `tools/refactor/split_core_lock_paths.py` | 97 | tooling | `tools/refactor/split_core_lock_paths.py` | PR D reproducible repair |
| `tools/refactor/split_core_profile.py` | 99 | tooling | `tools/refactor/split_core_profile.py` | PR D reproducible repair |
| `tools/refactor/split_core_slice1_references.py` | 77 | tooling | `tools/refactor/split_core_slice1_references.py` | PR D reproducible repair |
| `tools/refactor/split_core_test_paths.py` | 94 | tooling | `tools/refactor/split_core_test_paths.py` | PR D reproducible repair |
| `tools/refactor/split_core_ui.py` | 692 | tooling | `tools/refactor/split_core_ui.py` | PR D reproducible repair |
| `tools/refactor/verify_moves.py` | 258 | tooling | `tools/refactor/verify_moves.py` | T4 extracted owner; behaviour preserved. |

| `quantlab/assistant/domain/__init__.py` | 0 | domain | `quantlab/assistant/domain/__init__.py` | PR D extracted responsibility owner (r3c inventory completion) |
| `quantlab/assistant/ports/__init__.py` | 0 | application | `quantlab/assistant/ports/__init__.py` | PR D extracted responsibility owner (r3c inventory completion) |
| `quantlab/research_core/domain/__init__.py` | 0 | domain | `quantlab/research_core/domain/__init__.py` | PR D extracted responsibility owner (r3c inventory completion) |
| `tools/refactor/split_core_r3c.py` | 241 | tooling | `tools/refactor/split_core_r3c.py` | PR D reproducible repair |
| `desktop_app/__init__.py` | 0 | presentation | `desktop_app/__init__.py` | PR D extracted responsibility owner (r3c inventory completion) |
| `desktop_app/components/__init__.py` | 0 | presentation | `desktop_app/components/__init__.py` | PR D extracted responsibility owner (r3c inventory completion) |
| `desktop_app/features/__init__.py` | 0 | presentation | `desktop_app/features/__init__.py` | PR D extracted responsibility owner (r3c inventory completion) |
| `desktop_app/features/assistant/__init__.py` | 0 | presentation | `desktop_app/features/assistant/__init__.py` | PR D extracted responsibility owner (r3c inventory completion) |
| `desktop_app/features/backtest/__init__.py` | 0 | presentation | `desktop_app/features/backtest/__init__.py` | PR D extracted responsibility owner (r3c inventory completion) |
| `desktop_app/features/capital_scenario/__init__.py` | 0 | presentation | `desktop_app/features/capital_scenario/__init__.py` | PR D extracted responsibility owner (r3c inventory completion) |
| `desktop_app/features/compare/__init__.py` | 0 | presentation | `desktop_app/features/compare/__init__.py` | PR D extracted responsibility owner (r3c inventory completion) |
| `desktop_app/features/data/__init__.py` | 0 | presentation | `desktop_app/features/data/__init__.py` | PR D extracted responsibility owner (r3c inventory completion) |
| `desktop_app/features/market/__init__.py` | 0 | presentation | `desktop_app/features/market/__init__.py` | PR D extracted responsibility owner (r3c inventory completion) |
| `desktop_app/features/onboarding/__init__.py` | 0 | presentation | `desktop_app/features/onboarding/__init__.py` | PR D extracted responsibility owner (r3c inventory completion) |
| `desktop_app/features/paper/__init__.py` | 0 | presentation | `desktop_app/features/paper/__init__.py` | PR D extracted responsibility owner (r3c inventory completion) |
| `desktop_app/features/settings/__init__.py` | 0 | presentation | `desktop_app/features/settings/__init__.py` | PR D extracted responsibility owner (r3c inventory completion) |
| `desktop_app/features/strategy/__init__.py` | 0 | presentation | `desktop_app/features/strategy/__init__.py` | PR D extracted responsibility owner (r3c inventory completion) |
| `desktop_app/features/walk_forward/__init__.py` | 0 | presentation | `desktop_app/features/walk_forward/__init__.py` | PR D extracted responsibility owner (r3c inventory completion) |
| `desktop_app/shell/__init__.py` | 0 | presentation | `desktop_app/shell/__init__.py` | PR D extracted responsibility owner (r3c inventory completion) |
| `desktop_app/strings/__init__.py` | 0 | shared | `desktop_app/strings/__init__.py` | PR D extracted responsibility owner (r3c inventory completion) |
| `quantlab/assistant/__init__.py` | 0 | shared | `quantlab/assistant/__init__.py` | PR D extracted responsibility owner (r3c inventory completion) |
| `quantlab/assistant/adapters/__init__.py` | 0 | infrastructure | `quantlab/assistant/adapters/__init__.py` | PR D extracted responsibility owner (r3c inventory completion) |
| `quantlab/assistant/adapters/chatgpt/__init__.py` | 0 | infrastructure | `quantlab/assistant/adapters/chatgpt/__init__.py` | PR D extracted responsibility owner (r3c inventory completion) |
| `quantlab/shared/__init__.py` | 1 | shared | `quantlab/shared/__init__.py` | PR D extracted responsibility owner (r3c inventory completion) |

| `tools/refactor/split_core_r3d.py` | 206 | tooling | `tools/refactor/split_core_r3d.py` | PR D reproducible repair |

| `tools/refactor/split_core_r3f.py` | 146 | tooling | `tools/refactor/split_core_r3f.py` | PR D reproducible repair |


### 2.1 PR C slice 1 added responsibilities

The 311-row R0 baseline above stays fixed. These additions record the shared error leaf already cherry-picked into C and the strings/forms/charts extractions.

| path | lines | layer | target path | note |
|---|---:|---|---|---|
| `desktop_app/components/chart_annotations.py` | 129 | presentation | `desktop_app/components/chart_annotations.py` | PR C slice 1 responsibility extraction; existing behavior retained. |
| `desktop_app/components/chart_footer.py` | 47 | presentation | `desktop_app/components/chart_footer.py` | PR C slice 1 responsibility extraction; existing behavior retained. |
| `desktop_app/components/chart_geometry.py` | 37 | presentation | `desktop_app/components/chart_geometry.py` | PR C slice 1 responsibility extraction; existing behavior retained. |
| `desktop_app/components/chart_interaction.py` | 78 | presentation | `desktop_app/components/chart_interaction.py` | PR C slice 1 responsibility extraction; existing behavior retained. |
| `desktop_app/components/chart_paint.py` | 134 | presentation | `desktop_app/components/chart_paint.py` | PR C slice 1 responsibility extraction; existing behavior retained. |
| `desktop_app/components/chart_paint_footer.py` | 51 | presentation | `desktop_app/components/chart_paint_footer.py` | PR C slice 1 responsibility extraction; existing behavior retained. |
| `desktop_app/components/form_values.py` | 48 | presentation | `desktop_app/components/form_values.py` | PR C slice 1 responsibility extraction; existing behavior retained. |
| `desktop_app/components/job_messages.py` | 20 | presentation | `desktop_app/components/job_messages.py` | PR C slice 1 responsibility extraction; existing behavior retained. |
| `desktop_app/components/result_tables.py` | 143 | presentation | `desktop_app/components/result_tables.py` | PR C slice 1 responsibility extraction; existing behavior retained. |
| `desktop_app/features/backtest/forms.py` | 126 | presentation | `desktop_app/features/backtest/forms.py` | PR C slice 1 responsibility extraction; existing behavior retained. |
| `desktop_app/features/backtest/summary.py` | 193 | presentation | `desktop_app/features/backtest/summary.py` | PR C slice 1 responsibility extraction; existing behavior retained. |
| `desktop_app/features/paper/forms.py` | 198 | presentation | `desktop_app/features/paper/forms.py` | PR C slice 1 responsibility extraction; existing behavior retained. |
| `desktop_app/features/paper/policy_form.py` | 64 | presentation | `desktop_app/features/paper/policy_form.py` | PR C slice 1 responsibility extraction; existing behavior retained. |
| `desktop_app/features/research/forms.py` | 90 | presentation | `desktop_app/features/research/forms.py` | PR C slice 1 responsibility extraction; existing behavior retained. |
| `desktop_app/features/strategy/forms.py` | 157 | presentation | `desktop_app/features/strategy/forms.py` | PR C slice 1 responsibility extraction; existing behavior retained. |
| `desktop_app/features/strategy/summary.py` | 120 | presentation | `desktop_app/features/strategy/summary.py` | PR C slice 1 responsibility extraction; existing behavior retained. |
| `desktop_app/features/walk_forward/forms.py` | 155 | presentation | `desktop_app/features/walk_forward/forms.py` | PR C slice 1 responsibility extraction; existing behavior retained. |
| `desktop_app/strings/access.py` | 21 | shared | `desktop_app/strings/access.py` | PR C slice 1 responsibility extraction; existing behavior retained. |
| `desktop_app/strings/alias_parts.py` | 45 | shared | `desktop_app/strings/alias_parts.py` | PR C slice 1 responsibility extraction; existing behavior retained. |
| `desktop_app/strings/aliases/__init__.py` | 1 | shared | `desktop_app/strings/aliases/__init__.py` | PR C slice 1 responsibility extraction; existing behavior retained. |
| `desktop_app/strings/aliases/automatic_backup.py` | 28 | shared | `desktop_app/strings/aliases/automatic_backup.py` | PR C slice 1 responsibility extraction; existing behavior retained. |
| `desktop_app/strings/aliases/charts.py` | 68 | shared | `desktop_app/strings/aliases/charts.py` | PR C slice 1 responsibility extraction; existing behavior retained. |
| `desktop_app/strings/aliases/chatgpt_ui.py` | 77 | shared | `desktop_app/strings/aliases/chatgpt_ui.py` | PR C slice 1 responsibility extraction; existing behavior retained. |
| `desktop_app/strings/aliases/desktop.py` | 15 | shared | `desktop_app/strings/aliases/desktop.py` | PR C slice 1 responsibility extraction; existing behavior retained. |
| `desktop_app/strings/aliases/forms.py` | 344 | shared | `desktop_app/strings/aliases/forms.py` | PR C slice 1 responsibility extraction; existing behavior retained. |
| `desktop_app/strings/aliases/market.py` | 172 | shared | `desktop_app/strings/aliases/market.py` | PR C slice 1 responsibility extraction; existing behavior retained. |
| `desktop_app/strings/aliases/presentation.py` | 46 | shared | `desktop_app/strings/aliases/presentation.py` | PR C slice 1 responsibility extraction; existing behavior retained. |
| `desktop_app/strings/aliases/ui/__init__.py` | 1 | shared | `desktop_app/strings/aliases/ui/__init__.py` | PR C slice 1 responsibility extraction; existing behavior retained. |
| `desktop_app/strings/aliases/ui/analysis.py` | 66 | shared | `desktop_app/strings/aliases/ui/analysis.py` | PR C slice 1 responsibility extraction; existing behavior retained. |
| `desktop_app/strings/aliases/ui/assistant.py` | 21 | shared | `desktop_app/strings/aliases/ui/assistant.py` | PR C slice 1 responsibility extraction; existing behavior retained. |
| `desktop_app/strings/aliases/ui/backtest.py` | 12 | shared | `desktop_app/strings/aliases/ui/backtest.py` | PR C slice 1 responsibility extraction; existing behavior retained. |
| `desktop_app/strings/aliases/ui/data.py` | 29 | shared | `desktop_app/strings/aliases/ui/data.py` | PR C slice 1 responsibility extraction; existing behavior retained. |
| `desktop_app/strings/aliases/ui/market.py` | 22 | shared | `desktop_app/strings/aliases/ui/market.py` | PR C slice 1 responsibility extraction; existing behavior retained. |
| `desktop_app/strings/aliases/ui/paper.py` | 42 | shared | `desktop_app/strings/aliases/ui/paper.py` | PR C slice 1 responsibility extraction; existing behavior retained. |
| `desktop_app/strings/aliases/ui/polish.py` | 43 | shared | `desktop_app/strings/aliases/ui/polish.py` | PR C slice 1 responsibility extraction; existing behavior retained. |
| `desktop_app/strings/aliases/ui/results.py` | 38 | shared | `desktop_app/strings/aliases/ui/results.py` | PR C slice 1 responsibility extraction; existing behavior retained. |
| `desktop_app/strings/aliases/ui/settings.py` | 34 | shared | `desktop_app/strings/aliases/ui/settings.py` | PR C slice 1 responsibility extraction; existing behavior retained. |
| `desktop_app/strings/aliases/ui/shell.py` | 105 | shared | `desktop_app/strings/aliases/ui/shell.py` | PR C slice 1 responsibility extraction; existing behavior retained. |
| `desktop_app/strings/aliases/ui/strategy.py` | 46 | shared | `desktop_app/strings/aliases/ui/strategy.py` | PR C slice 1 responsibility extraction; existing behavior retained. |
| `desktop_app/strings/aliases/ui/walk_forward.py` | 46 | shared | `desktop_app/strings/aliases/ui/walk_forward.py` | PR C slice 1 responsibility extraction; existing behavior retained. |
| `desktop_app/strings/aliases/walk_forward.py` | 149 | shared | `desktop_app/strings/aliases/walk_forward.py` | PR C slice 1 responsibility extraction; existing behavior retained. |
| `desktop_app/strings/appearance.py` | 11 | shared | `desktop_app/strings/appearance.py` | PR C slice 1 responsibility extraction; existing behavior retained. |
| `desktop_app/strings/assistant.py` | 57 | shared | `desktop_app/strings/assistant.py` | PR C slice 1 responsibility extraction; existing behavior retained. |
| `desktop_app/strings/async_strings.py` | 14 | shared | `desktop_app/strings/async_strings.py` | PR C slice 1 responsibility extraction; existing behavior retained. |
| `desktop_app/strings/automatic_backup.py` | 33 | shared | `desktop_app/strings/automatic_backup.py` | PR C slice 1 responsibility extraction; existing behavior retained. |
| `desktop_app/strings/backtest.py` | 16 | shared | `desktop_app/strings/backtest.py` | PR C slice 1 responsibility extraction; existing behavior retained. |
| `desktop_app/strings/backup_inspection.py` | 21 | shared | `desktop_app/strings/backup_inspection.py` | PR C slice 1 responsibility extraction; existing behavior retained. |
| `desktop_app/strings/capital.py` | 34 | shared | `desktop_app/strings/capital.py` | PR C slice 1 responsibility extraction; existing behavior retained. |
| `desktop_app/strings/catalog_data.py` | 11 | shared | `desktop_app/strings/catalog_data.py` | PR C slice 1 responsibility extraction; existing behavior retained. |
| `desktop_app/strings/charts.py` | 66 | shared | `desktop_app/strings/charts.py` | PR C slice 1 responsibility extraction; existing behavior retained. |
| `desktop_app/strings/chatgpt_reconciliation.py` | 34 | shared | `desktop_app/strings/chatgpt_reconciliation.py` | PR C slice 1 responsibility extraction; existing behavior retained. |
| `desktop_app/strings/chatgpt_reconciliation_k2.py` | 25 | shared | `desktop_app/strings/chatgpt_reconciliation_k2.py` | PR C slice 1 responsibility extraction; existing behavior retained. |
| `desktop_app/strings/chatgpt_ui.py` | 97 | shared | `desktop_app/strings/chatgpt_ui.py` | PR C slice 1 responsibility extraction; existing behavior retained. |
| `desktop_app/strings/compare.py` | 26 | shared | `desktop_app/strings/compare.py` | PR C slice 1 responsibility extraction; existing behavior retained. |
| `desktop_app/strings/connection_test.py` | 15 | shared | `desktop_app/strings/connection_test.py` | PR C slice 1 responsibility extraction; existing behavior retained. |
| `desktop_app/strings/dashboard.py` | 28 | shared | `desktop_app/strings/dashboard.py` | PR C slice 1 responsibility extraction; existing behavior retained. |
| `desktop_app/strings/data.py` | 18 | shared | `desktop_app/strings/data.py` | PR C slice 1 responsibility extraction; existing behavior retained. |
| `desktop_app/strings/desktop.py` | 24 | shared | `desktop_app/strings/desktop.py` | PR C slice 1 responsibility extraction; existing behavior retained. |
| `desktop_app/strings/diagnostics.py` | 8 | shared | `desktop_app/strings/diagnostics.py` | PR C slice 1 responsibility extraction; existing behavior retained. |
| `desktop_app/strings/download_import.py` | 19 | shared | `desktop_app/strings/download_import.py` | PR C slice 1 responsibility extraction; existing behavior retained. |
| `desktop_app/strings/errors.py` | 34 | shared | `desktop_app/strings/errors.py` | PR C slice 1 responsibility extraction; existing behavior retained. |
| `desktop_app/strings/expiry.py` | 17 | shared | `desktop_app/strings/expiry.py` | PR C slice 1 responsibility extraction; existing behavior retained. |
| `desktop_app/strings/forms.py` | 344 | shared | `desktop_app/strings/forms.py` | PR C slice 1 responsibility extraction; existing behavior retained. |
| `desktop_app/strings/header.py` | 17 | shared | `desktop_app/strings/header.py` | PR C slice 1 responsibility extraction; existing behavior retained. |
| `desktop_app/strings/help.py` | 22 | shared | `desktop_app/strings/help.py` | PR C slice 1 responsibility extraction; existing behavior retained. |
| `desktop_app/strings/idea.py` | 97 | shared | `desktop_app/strings/idea.py` | PR C slice 1 responsibility extraction; existing behavior retained. |
| `desktop_app/strings/import_strings.py` | 13 | shared | `desktop_app/strings/import_strings.py` | PR C slice 1 responsibility extraction; existing behavior retained. |
| `desktop_app/strings/job.py` | 16 | shared | `desktop_app/strings/job.py` | PR C slice 1 responsibility extraction; existing behavior retained. |
| `desktop_app/strings/keyboard.py` | 8 | shared | `desktop_app/strings/keyboard.py` | PR C slice 1 responsibility extraction; existing behavior retained. |
| `desktop_app/strings/logs.py` | 50 | shared | `desktop_app/strings/logs.py` | PR C slice 1 responsibility extraction; existing behavior retained. |
| `desktop_app/strings/maintenance.py` | 23 | shared | `desktop_app/strings/maintenance.py` | PR C slice 1 responsibility extraction; existing behavior retained. |
| `desktop_app/strings/manifest.py` | 30 | shared | `desktop_app/strings/manifest.py` | PR C slice 1 responsibility extraction; existing behavior retained. |
| `desktop_app/strings/market.py` | 208 | shared | `desktop_app/strings/market.py` | PR C slice 1 responsibility extraction; existing behavior retained. |
| `desktop_app/strings/notifications.py` | 17 | shared | `desktop_app/strings/notifications.py` | PR C slice 1 responsibility extraction; existing behavior retained. |
| `desktop_app/strings/onboarding.py` | 38 | shared | `desktop_app/strings/onboarding.py` | PR C slice 1 responsibility extraction; existing behavior retained. |
| `desktop_app/strings/orders.py` | 10 | shared | `desktop_app/strings/orders.py` | PR C slice 1 responsibility extraction; existing behavior retained. |
| `desktop_app/strings/outcome.py` | 13 | shared | `desktop_app/strings/outcome.py` | PR C slice 1 responsibility extraction; existing behavior retained. |
| `desktop_app/strings/palette.py` | 24 | shared | `desktop_app/strings/palette.py` | PR C slice 1 responsibility extraction; existing behavior retained. |
| `desktop_app/strings/panel.py` | 6 | shared | `desktop_app/strings/panel.py` | PR C slice 1 responsibility extraction; existing behavior retained. |
| `desktop_app/strings/paper.py` | 61 | shared | `desktop_app/strings/paper.py` | PR C slice 1 responsibility extraction; existing behavior retained. |
| `desktop_app/strings/popout.py` | 8 | shared | `desktop_app/strings/popout.py` | PR C slice 1 responsibility extraction; existing behavior retained. |
| `desktop_app/strings/presentation.py` | 46 | shared | `desktop_app/strings/presentation.py` | PR C slice 1 responsibility extraction; existing behavior retained. |
| `desktop_app/strings/privacy.py` | 6 | shared | `desktop_app/strings/privacy.py` | PR C slice 1 responsibility extraction; existing behavior retained. |
| `desktop_app/strings/quick_start.py` | 19 | shared | `desktop_app/strings/quick_start.py` | PR C slice 1 responsibility extraction; existing behavior retained. |
| `desktop_app/strings/redesign.py` | 129 | shared | `desktop_app/strings/redesign.py` | PR C slice 1 responsibility extraction; existing behavior retained. |
| `desktop_app/strings/replay.py` | 17 | shared | `desktop_app/strings/replay.py` | PR C slice 1 responsibility extraction; existing behavior retained. |
| `desktop_app/strings/results.py` | 19 | shared | `desktop_app/strings/results.py` | PR C slice 1 responsibility extraction; existing behavior retained. |
| `desktop_app/strings/settings.py` | 15 | shared | `desktop_app/strings/settings.py` | PR C slice 1 responsibility extraction; existing behavior retained. |
| `desktop_app/strings/strategy.py` | 7 | shared | `desktop_app/strings/strategy.py` | PR C slice 1 responsibility extraction; existing behavior retained. |
| `desktop_app/strings/tables.py` | 3 | shared | `desktop_app/strings/tables.py` | PR C slice 1 responsibility extraction; existing behavior retained. |
| `desktop_app/strings/timeinput.py` | 11 | shared | `desktop_app/strings/timeinput.py` | PR C slice 1 responsibility extraction; existing behavior retained. |
| `desktop_app/strings/tooltip.py` | 33 | shared | `desktop_app/strings/tooltip.py` | PR C slice 1 responsibility extraction; existing behavior retained. |
| `desktop_app/strings/trade_structure.py` | 38 | shared | `desktop_app/strings/trade_structure.py` | PR C slice 1 responsibility extraction; existing behavior retained. |
| `desktop_app/strings/translation_parts.py` | 147 | shared | `desktop_app/strings/translation_parts.py` | PR C slice 1 responsibility extraction; existing behavior retained. |
| `desktop_app/strings/ui/__init__.py` | 1 | shared | `desktop_app/strings/ui/__init__.py` | PR C slice 1 responsibility extraction; existing behavior retained. |
| `desktop_app/strings/ui/analysis.py` | 71 | shared | `desktop_app/strings/ui/analysis.py` | PR C slice 1 responsibility extraction; existing behavior retained. |
| `desktop_app/strings/ui/assistant.py` | 21 | shared | `desktop_app/strings/ui/assistant.py` | PR C slice 1 responsibility extraction; existing behavior retained. |
| `desktop_app/strings/ui/backtest.py` | 12 | shared | `desktop_app/strings/ui/backtest.py` | PR C slice 1 responsibility extraction; existing behavior retained. |
| `desktop_app/strings/ui/data.py` | 29 | shared | `desktop_app/strings/ui/data.py` | PR C slice 1 responsibility extraction; existing behavior retained. |
| `desktop_app/strings/ui/market.py` | 22 | shared | `desktop_app/strings/ui/market.py` | PR C slice 1 responsibility extraction; existing behavior retained. |
| `desktop_app/strings/ui/paper.py` | 52 | shared | `desktop_app/strings/ui/paper.py` | PR C slice 1 responsibility extraction; existing behavior retained. |
| `desktop_app/strings/ui/polish.py` | 41 | shared | `desktop_app/strings/ui/polish.py` | PR C slice 1 responsibility extraction; existing behavior retained. |
| `desktop_app/strings/ui/results.py` | 38 | shared | `desktop_app/strings/ui/results.py` | PR C slice 1 responsibility extraction; existing behavior retained. |
| `desktop_app/strings/ui/settings.py` | 34 | shared | `desktop_app/strings/ui/settings.py` | PR C slice 1 responsibility extraction; existing behavior retained. |
| `desktop_app/strings/ui/shell.py` | 115 | shared | `desktop_app/strings/ui/shell.py` | PR C slice 1 responsibility extraction; existing behavior retained. |
| `desktop_app/strings/ui/strategy.py` | 51 | shared | `desktop_app/strings/ui/strategy.py` | PR C slice 1 responsibility extraction; existing behavior retained. |
| `desktop_app/strings/ui/walk_forward.py` | 56 | shared | `desktop_app/strings/ui/walk_forward.py` | PR C slice 1 responsibility extraction; existing behavior retained. |
| `desktop_app/strings/unified.py` | 27 | shared | `desktop_app/strings/unified.py` | PR C slice 1 responsibility extraction; existing behavior retained. |
| `desktop_app/strings/v2.py` | 398 | shared | `desktop_app/strings/v2.py` | PR C slice 1 responsibility extraction; existing behavior retained. |
| `desktop_app/strings/walk_forward.py` | 238 | shared | `desktop_app/strings/walk_forward.py` | PR C slice 1 responsibility extraction; existing behavior retained. |
| `desktop_app/strings/watch.py` | 55 | shared | `desktop_app/strings/watch.py` | PR C slice 1 responsibility extraction; existing behavior retained. |
| `desktop_app/strings/wf.py` | 44 | shared | `desktop_app/strings/wf.py` | PR C slice 1 responsibility extraction; existing behavior retained. |
| `desktop_app/strings/worker.py` | 12 | shared | `desktop_app/strings/worker.py` | PR C slice 1 responsibility extraction; existing behavior retained. |
| `desktop_app/strings/workspace.py` | 33 | shared | `desktop_app/strings/workspace.py` | PR C slice 1 responsibility extraction; existing behavior retained. |
| `quantlab/shared/__init__.py` | 1 | shared | `quantlab/shared/__init__.py` | PR C slice 1 responsibility extraction; existing behavior retained. |
| `quantlab/shared/runtime_errors.py` | 5 | shared | `quantlab/shared/runtime_errors.py` | PR C slice 1 responsibility extraction; existing behavior retained. |
| `tools/refactor/extract_runtime_error.py` | 139 | tooling | `tools/refactor/extract_runtime_error.py` | PR C slice 1 responsibility extraction; existing behavior retained. |
| `tools/refactor/split_ui_catalog_check.py` | 60 | tooling | `tools/refactor/split_ui_catalog_check.py` | PR C slice 1 responsibility extraction; existing behavior retained. |
| `tools/refactor/split_ui_fixture_lines.py` | 155 | tooling | `tools/refactor/split_ui_fixture_lines.py` | PR C slice 1 responsibility extraction; existing behavior retained. |
| `tools/refactor/split_ui_modules.py` | 262 | tooling | `tools/refactor/split_ui_modules.py` | PR C slice 1 responsibility extraction; existing behavior retained. |
| `tools/refactor/split_ui_references.py` | 222 | tooling | `tools/refactor/split_ui_references.py` | PR C slice 1 responsibility extraction; existing behavior retained. |
| `tools/refactor/split_ui_strings.py` | 274 | tooling | `tools/refactor/split_ui_strings.py` | PR C slice 1 responsibility extraction; existing behavior retained. |
| `tools/refactor/split_ui_tests.py` | 459 | tooling | `tools/refactor/split_ui_tests.py` | PR C slice 1 responsibility extraction; existing behavior retained. |

### 2.2 PR C slice 2 added responsibilities

| Source | Lines | Layer | Target | Reason |
| --- | ---: | --- | --- | --- |
| `desktop_app/bootstrap.py` | 151 | composition | `desktop_app/bootstrap.py` | PR C: slice 2 responsibility extraction |
| `desktop_app/features/analysis/presenter.py` | 130 | presentation | `desktop_app/features/analysis/presenter.py` | PR C: slice 2 responsibility extraction |
| `desktop_app/features/market/chart_presenter.py` | 76 | presentation | `desktop_app/features/market/chart_presenter.py` | PR C: slice 2 responsibility extraction |
| `desktop_app/features/market/history_dialog.py` | 257 | presentation | `desktop_app/features/market/history_dialog.py` | PR C: slice 2 responsibility extraction |
| `desktop_app/features/market/indicator_controls.py` | 145 | presentation | `desktop_app/features/market/indicator_controls.py` | PR C: slice 2 responsibility extraction |
| `desktop_app/features/market/indicator_presenter.py` | 168 | presentation | `desktop_app/features/market/indicator_presenter.py` | PR C: slice 2 responsibility extraction |
| `desktop_app/features/market/layout.py` | 165 | presentation | `desktop_app/features/market/layout.py` | PR C: slice 2 responsibility extraction |
| `desktop_app/features/market/preferences.py` | 102 | presentation | `desktop_app/features/market/preferences.py` | PR C: slice 2 responsibility extraction |
| `desktop_app/features/market/rows.py` | 158 | presentation | `desktop_app/features/market/rows.py` | PR C: slice 2 responsibility extraction |
| `desktop_app/features/market/watchlist_presenter.py` | 145 | presentation | `desktop_app/features/market/watchlist_presenter.py` | PR C: slice 2 responsibility extraction |
| `desktop_app/features/strategy/idea_events.py` | 58 | presentation | `desktop_app/features/strategy/idea_events.py` | PR C: slice 2 responsibility extraction |
| `desktop_app/features/strategy/idea_labels.py` | 49 | presentation | `desktop_app/features/strategy/idea_labels.py` | PR C: slice 2 responsibility extraction |
| `desktop_app/features/strategy/idea_layout.py` | 193 | presentation | `desktop_app/features/strategy/idea_layout.py` | PR C: slice 2 responsibility extraction |
| `desktop_app/features/strategy/idea_links.py` | 10 | presentation | `desktop_app/features/strategy/idea_links.py` | PR C: slice 2 responsibility extraction |
| `desktop_app/features/strategy/idea_presenter.py` | 182 | presentation | `desktop_app/features/strategy/idea_presenter.py` | PR C: slice 2 responsibility extraction |
| `desktop_app/features/strategy/idea_rows.py` | 131 | presentation | `desktop_app/features/strategy/idea_rows.py` | PR C: slice 2 responsibility extraction |
| `desktop_app/shell/job_presenter.py` | 209 | presentation | `desktop_app/shell/job_presenter.py` | PR C: slice 2 responsibility extraction |
| `desktop_app/shell/navigation.py` | 34 | presentation | `desktop_app/shell/navigation.py` | PR C: slice 2 responsibility extraction |
| `desktop_app/shell/services.py` | 31 | presentation | `desktop_app/shell/services.py` | PR C: slice 2 responsibility extraction |
| `desktop_app/shell/setup.py` | 174 | presentation | `desktop_app/shell/setup.py` | PR C: slice 2 responsibility extraction |
| `desktop_app/shell/window.py` | 158 | presentation | `desktop_app/shell/window.py` | PR C: slice 2 responsibility extraction |
| `quantlab/research_core/adapters/ui_files.py` | 49 | infrastructure | `quantlab/research_core/adapters/ui_files.py` | PR C: slice 2 responsibility extraction |
| `quantlab/research_core/adapters/ui_idea_stream.py` | 47 | infrastructure | `quantlab/research_core/adapters/ui_idea_stream.py` | PR C: slice 2 responsibility extraction |
| `quantlab/research_core/adapters/ui_repository.py` | 93 | infrastructure | `quantlab/research_core/adapters/ui_repository.py` | PR C: slice 2 responsibility extraction |
| `quantlab/research_core/application/analysis_operations.py` | 126 | application | `quantlab/research_core/application/analysis_operations.py` | PR C: slice 2 responsibility extraction |
| `quantlab/research_core/application/paper_operations.py` | 182 | application | `quantlab/research_core/application/paper_operations.py` | PR C: slice 2 responsibility extraction |
| `quantlab/research_core/application/research_operations.py` | 110 | application | `quantlab/research_core/application/research_operations.py` | PR C: slice 2 responsibility extraction |
| `quantlab/research_core/application/ui_operations/assistant.py` | 138 | application | `quantlab/research_core/application/ui_operations/assistant.py` | PR C: slice 2 responsibility extraction |
| `quantlab/research_core/application/ui_operations/backup.py` | 15 | application | `quantlab/research_core/application/ui_operations/backup.py` | PR C: slice 2 responsibility extraction |
| `quantlab/research_core/application/ui_operations/binding_policy.py` | 9 | application | `quantlab/research_core/application/ui_operations/binding_policy.py` | PR C: slice 2 responsibility extraction |
| `quantlab/research_core/application/ui_operations/data.py` | 124 | application | `quantlab/research_core/application/ui_operations/data.py` | PR C: slice 2 responsibility extraction |
| `quantlab/research_core/application/ui_operations/derived.py` | 23 | application | `quantlab/research_core/application/ui_operations/derived.py` | PR C: slice 2 responsibility extraction |
| `quantlab/research_core/application/ui_operations/idea.py` | 68 | application | `quantlab/research_core/application/ui_operations/idea.py` | PR C: slice 2 responsibility extraction |
| `quantlab/research_core/application/ui_operations/lifecycle.py` | 23 | application | `quantlab/research_core/application/ui_operations/lifecycle.py` | PR C: slice 2 responsibility extraction |
| `quantlab/research_core/application/ui_operations/market.py` | 131 | application | `quantlab/research_core/application/ui_operations/market.py` | PR C: slice 2 responsibility extraction |
| `quantlab/research_core/application/ui_operations/registry.py` | 135 | application | `quantlab/research_core/application/ui_operations/registry.py` | PR C: slice 2 responsibility extraction |
| `quantlab/research_core/domain/market_sessions.py` | 136 | domain | `quantlab/research_core/domain/market_sessions.py` | T5-E4 DONE: authoritative session values/policy and canonical digests; shared by UI and history pipeline. |
| `quantlab/research_core/ports/idea_records.py` | 9 | application | `quantlab/research_core/ports/idea_records.py` | PR C: slice 2 responsibility extraction |
| `quantlab/research_core/ports/ui_operations.py` | 128 | application | `quantlab/research_core/ports/ui_operations.py` | PR C: slice 2 responsibility extraction |
| `tools/refactor/split_ui_consumers.py` | 174 | tooling | `tools/refactor/split_ui_consumers.py` | PR C: slice 2 responsibility extraction |
| `tools/refactor/split_ui_finish.py` | 77 | tooling | `tools/refactor/split_ui_finish.py` | PR C: slice 2 responsibility extraction |
| `tools/refactor/split_ui_idea.py` | 190 | tooling | `tools/refactor/split_ui_idea.py` | PR C: slice 2 responsibility extraction |
| `tools/refactor/split_ui_inputs.py` | 117 | tooling | `tools/refactor/split_ui_inputs.py` | PR C: slice 2 responsibility extraction |
| `tools/refactor/split_ui_market.py` | 218 | tooling | `tools/refactor/split_ui_market.py` | PR C: slice 2 responsibility extraction |
| `tools/refactor/split_ui_oracles.py` | 96 | tooling | `tools/refactor/split_ui_oracles.py` | PR C: slice 2 responsibility extraction |
| `tools/refactor/split_ui_shell.py` | 318 | tooling | `tools/refactor/split_ui_shell.py` | PR C: slice 2 responsibility extraction |
| `tools/refactor/split_ui_slice2.py` | 268 | tooling | `tools/refactor/split_ui_slice2.py` | PR C: slice 2 responsibility extraction |
| `tools/refactor/split_ui_verify.py` | 56 | tooling | `tools/refactor/split_ui_verify.py` | PR C: slice 2 responsibility extraction |
| `tools/refactor/split_ui_workers.py` | 431 | tooling | `tools/refactor/split_ui_workers.py` | PR C: slice 2 responsibility extraction |

| `tools/refactor/split_ui_r3b.py` | 150 | tooling | `tools/refactor/split_ui_r3b.py` | PR C repair replay; existing behavior retained. |

| `tools/refactor/split_ui_r3c.py` | 103 | tooling | `tools/refactor/split_ui_r3c.py` | PR C repair replay; existing behavior retained. |

| `tools/refactor/split_ui_r3d.py` | 96 | tooling | `tools/refactor/split_ui_r3d.py` | PR C repair replay; existing behavior retained. |

| `tools/refactor/split_ui_r3f.py` | 81 | tooling | `tools/refactor/split_ui_r3f.py` | PR C repair replay; existing behavior retained. |

| `tools/refactor/measure_ui_sizes.py` | 81 | tooling | `tools/refactor/measure_ui_sizes.py` | PR C r4 size/replay audit. |
| `tools/refactor/measure_core_sizes.py` | 83 | tooling | `tools/refactor/measure_core_sizes.py` | PR D r5: complete base-relative size measurement including migration tooling and exact section 10.3 exception gate. |

| `tools/refactor/check_ui_scripts.py` | 59 | tooling | `tools/refactor/check_ui_scripts.py` | PR C r4b: audit every historical UI script for byte-identical reruns. |

| `tools/refactor/replay_pr_c.py` | 234 | tooling | `tools/refactor/replay_pr_c.py` | PR C r5: ordered content and mechanical replay. |

| `tools/refactor/replay_pr_c_content.json` | 778 | tooling | `tools/refactor/replay_pr_c_content.json` | PR C r5: ordered content and mechanical replay. |

| `tools/refactor/replay_pr_c_mechanical.py` | 376 | tooling | `tools/refactor/replay_pr_c_mechanical.py` | PR C r5: ordered content and mechanical replay. |

| `tools/refactor/replay_pr_c_inventory.json` | 4 | tooling | `tools/refactor/replay_pr_c_inventory.json` | PR C r5: ordered content and mechanical replay. |

| `tools/refactor/split_core_r4.py` | 376 | tooling | `tools/refactor/split_core_r4.py` | C/D merged source inventory; existing layer assignment. |

| `tools/refactor/split_core_r8.py` | 33 | tooling | `tools/refactor/split_core_r8.py` | C/D merged source inventory; existing layer assignment. |
| `tools/refactor/split_core_r10.py` | 58 | tooling | `tools/refactor/split_core_r10.py` | T4-r10 reproducible integration repair; existing tools/ layer assignment. |

PR E shared-component owners (content-only):

| path | lines | layer | target path | note |
|---|---:|---|---|---|
| `desktop_app/components/tables.py` | 17 | presentation | `desktop_app/components/tables.py` | T5-E1 section 7 consolidation; no move. |
| `desktop_app/components/fields.py` | 10 | presentation | `desktop_app/components/fields.py` | T5-E1 section 7 consolidation; no move. |
| `desktop_app/components/validation_feedback.py` | 46 | presentation | `desktop_app/components/validation_feedback.py` | T5-E1 section 7 consolidation; no move. |
| `quantlab/shared/time.py` | 11 | shared | `quantlab/shared/time.py` | T5-E1 section 7 consolidation; no move. |
| `tools/refactor/e_components.py` | 341 | tooling | `tools/refactor/e_components.py` | T5-E1 section 7 consolidation; no move. |

PR E4 market/history owners (content-only):

| path | lines | layer | target path | note |
|---|---:|---|---|---|
| `quantlab/research_core/adapters/history_decoder.py` | 241 | infrastructure | `quantlab/research_core/adapters/history_decoder.py` | T5-E4 DONE: bounded CSV/tick decoding and bar/provenance projection. |
| `quantlab/research_core/adapters/market_history.py` | 306 | infrastructure | `quantlab/research_core/adapters/market_history.py` | T5-E4 DONE: bounded cache IO, advisory lock and exclusive publication. |
| `quantlab/research_core/application/history_import.py` | 43 | application | `quantlab/research_core/application/history_import.py` | T5-E4 DONE: import sequencing through explicit HistoryStorage port. |
| `quantlab/research_core/ports/history.py` | 16 | application | `quantlab/research_core/ports/history.py` | T5-E4 DONE: local history storage capabilities. |
| `quantlab/research_core/ports/market_data.py` | 30 | application | `quantlab/research_core/ports/market_data.py` | T5-E4 DONE: official daily MarketDataProvider and result Protocols. |
| `tools/refactor/e_market_history.py` | 158 | tooling | `tools/refactor/e_market_history.py` | T5-E4 DONE: reproducible E4 extraction and direct reference edits. |
| `tools/refactor/scan_market_imports.py` | 100 | tooling | `tools/refactor/scan_market_imports.py` | T5-E4 DONE: import and patch-target resolution without running tests. |
| `tools/refactor/e_market_history_references.json` | 257 | tooling | `tools/refactor/e_market_history_references.json` | T5-E4 DONE: anchored mechanical reference recipes and port definitions. |

| `tools/refactor/cleanup_e2.py` | 75 | tooling | `tools/refactor/cleanup_e2.py` | Existing E2/E3 tooling; inventory completion verified during E4. |
| `tools/refactor/e_runtime.py` | 416 | tooling | `tools/refactor/e_runtime.py` | Existing E2/E3 tooling; inventory completion verified during E4. |
| `tools/refactor/scan_runtime_imports.py` | 118 | tooling | `tools/refactor/scan_runtime_imports.py` | Existing E2/E3 tooling; inventory completion verified during E4. |

| `desktop_app/smoke/auth.py` | 99 | tooling | `desktop_app/smoke/auth.py` | T5-E6: record E owner/tooling assignment; no allowlist growth. |
| `desktop_app/smoke/fixtures.py` | 60 | tooling | `desktop_app/smoke/fixtures.py` | T5-E6: record E owner/tooling assignment; no allowlist growth. |
| `desktop_app/smoke/history.py` | 184 | tooling | `desktop_app/smoke/history.py` | T5-E6: record E owner/tooling assignment; no allowlist growth. |
| `desktop_app/smoke/lifecycle.py` | 43 | tooling | `desktop_app/smoke/lifecycle.py` | T5-E6: record E owner/tooling assignment; no allowlist growth. |
| `desktop_app/smoke/market.py` | 173 | tooling | `desktop_app/smoke/market.py` | T5-E6: record E owner/tooling assignment; no allowlist growth. |
| `desktop_app/smoke/runner.py` | 282 | tooling | `desktop_app/smoke/runner.py` | M2 CI: run frozen recovery after the original manager joins, before walk-forward; unchanged 120s outer and 40s recovery caps; no allowlist growth. |
| `desktop_app/smoke/walk_forward.py` | 176 | tooling | `desktop_app/smoke/walk_forward.py` | T5-E6: record E owner/tooling assignment; no allowlist growth. |
| `tools/refactor/e_smoke.py` | 257 | tooling | `tools/refactor/e_smoke.py` | T5-E6: record E owner/tooling assignment; no allowlist growth. |

| `tools/refactor/e6_references.py` | 31 | tooling | `tools/refactor/e6_references.py` | T5-E6: exact mechanical reference replay; assertions preserved. |

| `tests/fixtures/layered_paths/e6_service_relocations.json` | 1357 | tooling | `tests/fixtures/layered_paths/e6_service_relocations.json` | T5-E6: reviewed service relocation fixture; excluded from runtime layer scanning. |
| `tests/legacy_history.py` | 32 | tooling | `tests/legacy_history.py` | T5-E6: test-only legacy history interface fixture; excluded from runtime layer scanning. |
| `tools/refactor/e6_references.json` | 1821 | tooling | `tools/refactor/e6_references.json` | T5-E6: anchored mechanical reference recipes. |
| `tools/refactor/e7_references.py` | 60 | tooling | `tools/refactor/e7_references.py` | T5-E7: exact owner-reference and fixture-interface correction replay. |
| `desktop_app/components/disclosure.py` | 17 | presentation | `desktop_app/components/disclosure.py` | M1: reviewed new module; existing rows and layer rules retained. |
| `desktop_app/features/trading/context_header.py` | 44 | presentation | `desktop_app/features/trading/context_header.py` | M1: reviewed new module; existing rows and layer rules retained. |
| `desktop_app/strings/m1_ui.py` | 14 | shared | `desktop_app/strings/m1_ui.py` | M1: reviewed new module; existing rows and layer rules retained. |
| `desktop_app/strings/marketdata.py` | 18 | shared | `desktop_app/strings/marketdata.py` | M1: reviewed new module; existing rows and layer rules retained. |
| `quantlab/trading/adapters/shioaji/market_session.py` | 267 | infrastructure | `quantlab/trading/adapters/shioaji/market_session.py` | M1: reviewed new module; existing rows and layer rules retained. |
| `quantlab/trading/adapters/shioaji/symbol_directory.py` | 75 | infrastructure | `quantlab/trading/adapters/shioaji/symbol_directory.py` | M1: reviewed new module; existing rows and layer rules retained. |
| `quantlab/trading/adapters/storage/kline_store.py` | 195 | infrastructure | `quantlab/trading/adapters/storage/kline_store.py` | M1: reviewed new module; existing rows and layer rules retained. |
| `quantlab/trading/application/history_sync.py` | 329 | application | `quantlab/trading/application/history_sync.py` | M1: reviewed new module; existing rows and layer rules retained. |
| `quantlab/trading/application/market_settings.py` | 24 | application | `quantlab/trading/application/market_settings.py` | M1: reviewed new module; existing rows and layer rules retained. |
| `quantlab/trading/application/manual_contracts.py` | 179 | application | `quantlab/trading/application/manual_contracts.py` | M2-2: immutable manual SIM intents and read models; accepted context/account/generation scope, app virtual funds provenance, unknown receipt identity and unprotected risk estimates; no execution authority or SDK. |
| `quantlab/trading/application/manual_book.py` | 239 | application | `quantlab/trading/application/manual_book.py` | M2-2: durable app-owned virtual book/intents, current allocation constraints, conservative settled-stock tranches and source-tagged internal risk capacity; no broker finance or research evidence fabrication. |
| `quantlab/trading/application/manual_trading.py` | 876 | application | `quantlab/trading/application/manual_trading.py` | M2-2: explicit scoped manual SIM commands/previews/diagnostic, canonical submit, interrupted-request recovery, durable absent-key preflight rejection, readiness and nonfinancial observation adoption; no automatic cycle or native SDK access. |
| `quantlab/trading/ports/manual.py` | 57 | application | `quantlab/trading/ports/manual.py` | M2-2: immutable verified price limits and nonfinancial account/order/position observation boundary. |
| `quantlab/trading/domain/execution_policy.py` | 7 | domain | `quantlab/trading/domain/execution_policy.py` | M2-2: single side-effect-free LOCAL/SIM order-environment predicate; LIVE has no flag/CA override. |
| `tests/test_manual_contracts.py` | 138 | tooling | `tests/test_manual_contracts.py` | M2-2: typed wire compatibility, malformed input, unit/price-band, virtual-source and UNKNOWN request-identity regression fixtures; no engine process or broker session. |
| `tests/test_manual_trading.py` | 985 | tooling | `tests/test_manual_trading.py` | M2-2: 30 strict offline SDK-to-engine manual execution cases, exact preflight rejection and deny-only routing, failure/UNKNOWN identity, genuine fills, stock units/partial cancel/T+2, stop/restart/generation/current-allocation rules and unchanged automatic authority. |
| `tests/test_manual_consumer_execution.py` | 93 | tooling | `tests/test_manual_consumer_execution.py` | M2-2: detached/closed shared execution views revoke all native mutations; LIVE guard, lifecycle serialization and strict price-only SDK update remain covered by in-memory fakes. |
| `tests/test_live_order_guard.py` | 267 | tooling | `tests/test_live_order_guard.py` | M2-2: 8 fake SDK/in-memory engine cases cover direct manual routes, replay/read-only recovery and every production mutation authority denying LIVE while SIM deadlines/delegation remain intact. |
| `quantlab/trading/application/market_terminal_service.py` | 326 | application | `quantlab/trading/application/market_terminal_service.py` | M1: reviewed new module; existing rows and layer rules retained. |
| `quantlab/trading/application/market_terminal_views.py` | 57 | application | `quantlab/trading/application/market_terminal_views.py` | M1: reviewed new module; existing rows and layer rules retained. |
| `quantlab/trading/domain/watch.py` | 41 | domain | `quantlab/trading/domain/watch.py` | M1: reviewed new module; existing rows and layer rules retained. |
| `quantlab/trading/ports/history.py` | 54 | application | `quantlab/trading/ports/history.py` | M1: reviewed new module; existing rows and layer rules retained. |
| `quantlab/trading/ports/market_settings.py` | 11 | application | `quantlab/trading/ports/market_settings.py` | M1: reviewed new module; existing rows and layer rules retained. |
| `quantlab/trading/runtime/market_connection.py` | 129 | composition | `quantlab/trading/runtime/market_connection.py` | M1: reviewed new module; existing rows and layer rules retained. |
| `quantlab/trading/runtime/market_terminal.py` | 72 | composition | `quantlab/trading/runtime/market_terminal.py` | M1: reviewed new module; existing rows and layer rules retained. |
| `quantlab/trading/runtime/market_terminal_settings.py` | 42 | composition | `quantlab/trading/runtime/market_terminal_settings.py` | M1: reviewed new module; existing rows and layer rules retained. |
| `tools/m1_connection_snapshot.py` | 41 | tooling | `tools/m1_connection_snapshot.py` | M1: reviewed new module; existing rows and layer rules retained. |
| `desktop_app/features/trading/market_terminal.py` | 309 | presentation | `desktop_app/features/trading/market_terminal.py` | M1: reviewed new module; existing rows and layer rules retained. |
| `desktop_app/features/trading/market_terminal_layout.py` | 154 | presentation | `desktop_app/features/trading/market_terminal_layout.py` | M1: reviewed new module; existing rows and layer rules retained. |
| `desktop_app/features/trading/market_terminal_rows.py` | 93 | presentation | `desktop_app/features/trading/market_terminal_rows.py` | M1: reviewed new module; existing rows and layer rules retained. |
| `desktop_app/features/trading/market_terminal_search.py` | 98 | presentation | `desktop_app/features/trading/market_terminal_search.py` | M1: reviewed new module; existing rows and layer rules retained. |
| `desktop_app/features/trading/market_terminal_widgets.py` | 237 | presentation | `desktop_app/features/trading/market_terminal_widgets.py` | M1: reviewed new module; existing rows and layer rules retained. |
| `desktop_app/strings/terminal.py` | 52 | shared | `desktop_app/strings/terminal.py` | M1: reviewed new module; existing rows and layer rules retained. |
| `quantlab/trading/application/symbol_search.py` | 30 | application | `quantlab/trading/application/symbol_search.py` | M1: reviewed new module; existing rows and layer rules retained. |
| `tools/m1_terminal_snapshot.py` | 147 | tooling | `tools/m1_terminal_snapshot.py` | M1: reviewed new module; existing rows and layer rules retained. |
| `tools/m5_market_probe.py` | 102 | tooling | `tools/m5_market_probe.py` | M5: reviewed new module; existing rows and layer rules retained. |
| `desktop_app/features/trading/alert_panel.py` | 328 | presentation | `desktop_app/features/trading/alert_panel.py` | M1: reviewed new module; existing rows and layer rules retained. |
| `desktop_app/features/trading/market_alerts_ui.py` | 130 | presentation | `desktop_app/features/trading/market_alerts_ui.py` | M1: reviewed new module; existing rows and layer rules retained. |
| `desktop_app/strings/alerts.py` | 77 | shared | `desktop_app/strings/alerts.py` | M1: reviewed new module; existing rows and layer rules retained. |
| `quantlab/trading/adapters/shioaji/scanner_stream.py` | 118 | infrastructure | `quantlab/trading/adapters/shioaji/scanner_stream.py` | M1: reviewed new module; existing rows and layer rules retained. |
| `quantlab/trading/adapters/storage/alert_store.py` | 119 | infrastructure | `quantlab/trading/adapters/storage/alert_store.py` | M1: reviewed new module; existing rows and layer rules retained. |
| `quantlab/trading/application/alert_contracts.py` | 106 | application | `quantlab/trading/application/alert_contracts.py` | M1: reviewed new module; existing rows and layer rules retained. |
| `quantlab/trading/application/alert_observer.py` | 105 | application | `quantlab/trading/application/alert_observer.py` | M1: reviewed new module; existing rows and layer rules retained. |
| `quantlab/trading/application/alert_service.py` | 116 | application | `quantlab/trading/application/alert_service.py` | M1: reviewed new module; existing rows and layer rules retained. |
| `quantlab/trading/domain/alerts.py` | 270 | domain | `quantlab/trading/domain/alerts.py` | M1: reviewed new module; existing rows and layer rules retained. |
| `quantlab/trading/ports/alerts.py` | 22 | application | `quantlab/trading/ports/alerts.py` | M1: reviewed new module; existing rows and layer rules retained. |
| `quantlab/trading/runtime/market_alerts.py` | 137 | composition | `quantlab/trading/runtime/market_alerts.py` | M1: reviewed new module; existing rows and layer rules retained. |
| `desktop_app/features/trading/trading_page.py` | 162 | presentation | `desktop_app/features/trading/trading_page.py` | M2-6: accepted-state environment controls, scoped confirmations and position-table presentation; no SDK or IO. |
| `desktop_app/strings/m2_trading.py` | 57 | shared | `desktop_app/strings/m2_trading.py` | M2-6: 53 additive literal catalogue records through order2805; historical records unchanged. |
| `desktop_app/features/trading/page_help.py` | 47 | presentation | `desktop_app/features/trading/page_help.py` | M2-6 owner additions: short summaries and fully owned keyboard-accessible plain-text dialogs; no SDK or IO. |
| `desktop_app/features/trading/trading_page_widgets.py` | 82 | presentation | `desktop_app/features/trading/trading_page_widgets.py` | M2-6 guidelines: six default position columns with injected preference persistence, and actionable empty-table overlays; no SDK or IO. |

| `tests/test_market_settings_fix.py` | 127 | tooling | `tests/test_market_settings_fix.py` | Owner-requested installed 0.3.0 regressions: actual Qt save/status, typed alert selections and nonoverlapping empty-chart text; no SDK or financial operations. |
| `quantlab/trading/application/sinopac_contracts.py` | 113 | application | `quantlab/trading/application/sinopac_contracts.py` | M2-1: scoped reference settings, redacted accounts and independent connection read model; no SDK or IO. |
| `tests/test_sinopac_contracts.py` | 98 | tooling | `tests/test_sinopac_contracts.py` | M2-1: pure boundary and old-wire compatibility checks; no engine or broker. |
| `tests/test_sinopac_facade_environment.py` | 30 | tooling | `tests/test_sinopac_facade_environment.py` | M2-1: explicit immutable facade environment using inert SDK stand-ins. |
| `quantlab/trading/adapters/shioaji/account_discovery.py` | 44 | infrastructure | `quantlab/trading/adapters/shioaji/account_discovery.py` | M2-1: full native identity to stable masked alias; no persistence or SDK construction. |
| `quantlab/trading/adapters/shioaji/shared_session.py` | 199 | infrastructure | `quantlab/trading/adapters/shioaji/shared_session.py` | M2-1: one native owner, independent callback consumers and quote/scanner leases. |
| `quantlab/trading/runtime/sinopac_calendar.py` | 72 | composition | `quantlab/trading/runtime/sinopac_calendar.py` | M2-1: explicit 2026 common-window dates and versioned source references. |
| `quantlab/trading/runtime/sinopac_certificate.py` | 35 | composition | `quantlab/trading/runtime/sinopac_certificate.py` | M2-1: optional reference-only CA transition; native person identity remains internal. |
| `quantlab/trading/runtime/sinopac_classification.py` | 42 | composition | `quantlab/trading/runtime/sinopac_classification.py` | M2-1: bounded public ISIN classification with published date and response hash. |
| `quantlab/trading/runtime/sinopac_connection.py` | 177 | composition | `quantlab/trading/runtime/sinopac_connection.py` | M2-1: explicit generation/revision owner lifecycle; inert startup and deadline acceptance. |
| `quantlab/trading/runtime/sinopac_legacy.py` | 54 | composition | `quantlab/trading/runtime/sinopac_legacy.py` | M2-1: bounded confirmed legacy logout barrier before unified login. |
| `quantlab/trading/runtime/sinopac_resources.py` | 151 | composition | `quantlab/trading/runtime/sinopac_resources.py` | M2-1: generated account-scoped contract/calendar/estimated-fee resources and daily limits. |
| `quantlab/trading/runtime/sinopac_settings.py` | 110 | composition | `quantlab/trading/runtime/sinopac_settings.py` | M2-1: reference preferences and masked historical alias metadata; no credentials. |
| `quantlab/trading/runtime/sinopac_transition.py` | 210 | composition | `quantlab/trading/runtime/sinopac_transition.py` | M2-1: owned SDK candidate acceptance/cleanup, discovery, selection and truthful readiness. |
| `tests/test_sinopac_ca_classification.py` | 48 | tooling | `tests/test_sinopac_ca_classification.py` | M2-1: fake-only connection/resource/routing regression; no real SDK or broker. |
| `tests/test_sinopac_connection.py` | 182 | tooling | `tests/test_sinopac_connection.py` | M2-1: fake-only connection/resource/routing regression; no real SDK or broker. |
| `tests/test_sinopac_market_adoption.py` | 41 | tooling | `tests/test_sinopac_market_adoption.py` | M2-1: fake-only connection/resource/routing regression; no real SDK or broker. |
| `tests/test_sinopac_resources.py` | 72 | tooling | `tests/test_sinopac_resources.py` | M2-1: fake-only connection/resource/routing regression; no real SDK or broker. |
| `tests/test_sinopac_runtime_routing.py` | 294 | tooling | `tests/test_sinopac_runtime_routing.py` | M2-1: fake-only connection/resource/routing regression; no real SDK or broker. |
| `tests/test_sinopac_shared_session.py` | 70 | tooling | `tests/test_sinopac_shared_session.py` | M2-1: fake-only connection/resource/routing regression; no real SDK or broker. |
| `tools/store_sinopac_ca.py` | 30 | tooling | `tools/store_sinopac_ca.py` | M2-1: explicit password-only Windows credential enrollment; never loads SDK or activates CA. |

| `desktop_app/features/trading/sinopac_panel_text.py` | 92 | presentation | `desktop_app/features/trading/sinopac_panel_text.py` | M2-1: literal Chinese phase, signed, certificate and four-readiness rendering; no vendor messages, SDK or IO. |
| `desktop_app/features/trading/sinopac_ui.py` | 54 | presentation | `desktop_app/features/trading/sinopac_ui.py` | M2-1: connection signal/receipt/snapshot bridge with independent generation/revision; no SDK or IO. |
| `desktop_app/strings/sinopac_connection.py` | 86 | shared | `desktop_app/strings/sinopac_connection.py` | M2-1: 72 additive literal records, phase62/orders2806–2877; no alias or historical-value changes. |
| `tests/test_sinopac_panel_ui.py` | 189 | tooling | `tests/test_sinopac_panel_ui.py` | M2-1: reference-only Qt controls, masked account intents, Decimal drafts, CA picker and stale Cancel-confirmation proof. |
| `tests/test_sinopac_window_ui.py` | 287 | tooling | `tests/test_sinopac_window_ui.py` | M2-1: real TradingWindow with fake async connection facts; independent book/revision and both-size keyboard/layout proofs. |

M2-1 replaces the former M1 `market_data_panel.py` module and the old primary
twelve-reference BrokerPanel form with the single three-step connection panel.
The existing BrokerPanel target now has315 lines (class297, no function over50);
its historical source-path row remains relocation evidence, not a second form.
Legacy profile import and offline metadata commands remain available. The shared
backend owner registers sinopac_contracts.py in its own additive inventory commit.

Window remains an inherited624-line orchestration module (TradingWindow533,
apply_state91). M2-1 moves connection wiring/render/receipt ownership into the
54-line sinopac_ui.py instead of adding another controller framework. The next
narrow split is context navigation/confirmation from the remaining window owner;
financial book validation stays at the application boundary. No size threshold
or existing assertion changes. The legacy measure_ui_sizes --check diagnostic
also reports pre-existing historical rows outside this feature; this slice does
not regenerate unrelated rows or claim that diagnostic is a current CI failure.
| `tools/affected_tests.py` | 242 | tooling | `tools/affected_tests.py` | R8 開發工具：由 git diff 與 import 圖選出受影響測試模組；只讀來源、不匯入產品碼；既有列與分層規則不變。 |
| `tools/repin_baselines.py` | 406 | tooling | `tools/repin_baselines.py` | R6 開發工具：重生字串目錄、盤點登記、樣式表雜湊與頁面服務觀察點基準；只產生預期值，不改斷言、不碰 G3 與 r7_base；既有列與分層規則不變。 |

| `desktop_app/features/trading/manual_actions.py` | 285 | presentation | `desktop_app/features/trading/manual_actions.py` | M2-2: scope-captured manual confirmation and existing asynchronous command port; no SDK or economic authorization. |
| `desktop_app/features/trading/manual_form.py` | 91 | presentation | `desktop_app/features/trading/manual_form.py` | M2-2: Decimal inputs and server-provided whole-lot conversion. Readability exception: 58-line constructor keeps one compact form layout together; no execution logic. |
| `desktop_app/features/trading/manual_intents.py` | 59 | presentation | `desktop_app/features/trading/manual_intents.py` | M2-2: pending UI identity survives unknown outcomes; never substitutes for the execution journal. |
| `desktop_app/features/trading/manual_presenter.py` | 197 | presentation | `desktop_app/features/trading/manual_presenter.py` | M2-2: accepted manual facts, readiness and source labels; no risk calculations. Readability exception: 107-line render function projects one accepted snapshot atomically into this bounded form. |
| `desktop_app/strings/m2_manual.py` | 93 | shared | `desktop_app/strings/m2_manual.py` | M2-2: additive phase63 literal catalogue records following the M2-1 phase62. |
| `tests/test_m2_manual_ui.py` | 568 | tooling | `tests/test_m2_manual_ui.py` | M2-2: actual offscreen controls, asynchronous fake facade and exact intent identity regressions; no SDK/process orders. Readability exception: 568-line test module and 464-line test class group 29 short cases with one owned Qt fixture; native Cancel test owns its application loop after prior quit; no production-class exception. |


| `quantlab/trading/runtime/manual_resources.py` | 71 | composition | `quantlab/trading/runtime/manual_resources.py` | M2-2: lazy version-one owned resource Ledger retaining only masked alias markets and typed bindings for prior obligations; no credentials/native accounts. |
| `quantlab/trading/runtime/manual_trading.py` | 367 | composition | `quantlab/trading/runtime/manual_trading.py` | M2-2: one aggregate manual SIM engine, strict native scope, bounded worker observations, serialized ExecutionPort and pure readiness projections; no automatic cycle. |
| `tests/test_manual_runtime.py` | 163 | tooling | `tests/test_manual_runtime.py` | M2-2: pure CAS, failed-query, resource-schema, reference-only startup and logical market-clock/real-lease boundaries. |
| `tests/test_manual_runtime_integration.py` | 364 | tooling | `tests/test_manual_runtime_integration.py` | M2-2: actual bundle/codec/dispatch/canonical engine with strict offline SDK; aggregate aliases, diagnostic/replay, owned authenticated Pipe cleanup and late-resource shutdown. |
| `tests/test_manual_runtime_scope.py` | 84 | tooling | `tests/test_manual_runtime_scope.py` | M2-2: native revision retained through presentation offsets; only current context epoch projected, admitted result scopes preserved, foreign outer/form denied. |

M2-2 runtime readability audit: the new runtime module is 367 lines and
ManualRuntime exactly 300; the resource module is 71 and all three new test
modules are below 400. Function exceptions are _materialize 95 (one ownership
handoff keeps journal acquisition, restored cursor/order seeding and adoption
under the same close/generation checks), refresh 53 (visibly separates input
capture, native waits and writer adoption), and the test fixture setUp 76 (one
explicit authenticated fake owner/resource/native-query audit fixture shared by
single-account and aggregate cases). No generic factory/registry is introduced
to split these short-lived composition transactions.

Existing bootstrap grows 647→693 lines, RuntimeBundle 513→551. Its changed
function spans are __post_init__ 58, snapshot 62, execute 70 and build_runtime 74;
the inherited _connect_worker remains 65. The additional code only wires the
separate ManualRuntime, pure atomic projections and trusted Clock dependency.
The required plan for this inherited file over 600 lines is to extract the legacy
read-only connection worker and its attempt/version lifecycle behind the same
EngineFactory contract in a separate scoped change; the new manual engine/core
is already outside it. CompositeFacade.execute 78 retains one accepted-intent
boundary; server _dispatch 63 and inherited _serve 138 retain their authenticated
request and owned-lifetime boundaries. This slice changes no size threshold.

The independent M2-2 runtime baseline records exactly one additional production
submit forwarder (runtime/manual_trading.py, submit, self.adapter), after the
unchanged exhaustive oracle failed on that tuple alone. The v1 caller/writer
sets, the sole TradingEngine.submit→execution.commit set and all guard-order
assertions remain exact. These five path rows are additive; historical source
counts, relocations, fixture hashes and unrelated baselines are not regenerated.


| `quantlab/trading/application/manual_routing.py` | 71 | application | `quantlab/trading/application/manual_routing.py` | M2-2 P1: pure confirmed-request deny copy and already-held same-owner facade routing; no host opening, financial call, scope rewriting or new operation. |
| `tests/test_manual_no_admission_routing.py` | 193 | tooling | `tests/test_manual_no_admission_routing.py` | M2-2 P1: real Composite/bundle/codec/authenticated-Pipe proof for outer-CAS refusal, original identity, no added SDK mutation, current/stale owner and preserved UNKNOWN. |

P1 routing adds only these two Python paths; prior source/fixture identity rows
remain historical. The new modules have no function over 50 lines and are below
400 lines. CompositeFacade remains below 300 lines; its execute function grows
to 86 while preserving one accepted-intent boundary. Existing ManualRuntime
becomes 306 lines (file 374): the six lines over the readability target keep the
deny-only action guard and exact authoritative-result scope retention beside
the same command dispatch, without a second lifecycle owner or result cache.
Its existing _materialize 95 / refresh 53 exceptions and bootstrap split plan
remain unchanged. No caller/commit oracle, risk threshold, catalogue or other
historical baseline is relaxed or repinned by this independent path baseline.

| `tests/test_trading_engine_cleanup.py` | 267 | tooling | `tests/test_trading_engine_cleanup.py` | M2-8: retained-owned-process success/failure/timeout cleanup, normal endpoint-removal race and live/abnormal-exit counterexamples; foreign-host preservation; fake SDK only. |
| `tests/test_m2_guidelines.py` | 175 | tooling | `tests/test_m2_guidelines.py` | M2-6: title/help placement, button roles, Cancel-default confirmations, column persistence, units and keyboard acceptance; no SDK or engine process. |
| `tests/test_m2_readability.py` | 156 | tooling | `tests/test_m2_readability.py` | M2-6: first-start/date/readability and accessible full explanations with unknown financial facts; original assertions retained. |
| `tests/test_m2_trading_page.py` | 321 | tooling | `tests/test_m2_trading_page.py` | M2-6: accepted environment switching, LIVE UI refusal, explicit page ownership, context confirmation and populated position layout. |
| `tests/test_m2_order_report.py` | 153 | tooling | `tests/test_m2_order_report.py` | M2-2: six-column order defaults, native keyboard preference persistence, canonical quantities/identity and account confirmation regressions; no SDK calls. |
| `quantlab/trading/runtime/sinopac_aliases.py` | 43 | composition | `quantlab/trading/runtime/sinopac_aliases.py` | Account alias hardening: workspace-only random key lifecycle; exclusive create and fail-closed read; no broker credentials. |

| `tests/test_sinopac_account_aliases.py` | 218 | tooling | `tests/test_sinopac_account_aliases.py` | Account alias hardening: offline HMAC migration, privacy, key loss and journal reconciliation guards. |

| `desktop_app/strings/m2_maintenance.py` | 12 | shared | `desktop_app/strings/m2_maintenance.py` | M2-9 additive official daily data, immutable costs and maintenance; offline-only tests and no LIVE routing. |
| `quantlab/trading/adapters/official/stock_data.py` | 175 | infrastructure | `quantlab/trading/adapters/official/stock_data.py` | M2-9 additive official daily data, immutable costs and maintenance; offline-only tests and no LIVE routing. |
| `quantlab/trading/adapters/storage/daily_stock_store.py` | 157 | infrastructure | `quantlab/trading/adapters/storage/daily_stock_store.py` | M2-9 additive official daily data, immutable costs and maintenance; offline-only tests and no LIVE routing. |
| `quantlab/trading/application/stock_history.py` | 122 | application | `quantlab/trading/application/stock_history.py` | M2-9 additive official daily data, immutable costs and maintenance; offline-only tests and no LIVE routing. |
| `quantlab/trading/domain/maintenance.py` | 97 | domain | `quantlab/trading/domain/maintenance.py` | M2-9 additive official daily data, immutable costs and maintenance; offline-only tests and no LIVE routing. |
| `quantlab/trading/domain/stock_history.py` | 112 | domain | `quantlab/trading/domain/stock_history.py` | M2-9 additive official daily data, immutable costs and maintenance; offline-only tests and no LIVE routing. |
| `quantlab/trading/ports/stock_history.py` | 36 | application | `quantlab/trading/ports/stock_history.py` | M2-9 additive official daily data, immutable costs and maintenance; offline-only tests and no LIVE routing. |
| `quantlab/trading/runtime/stock_history.py` | 82 | composition | `quantlab/trading/runtime/stock_history.py` | M2-9 additive official daily data, immutable costs and maintenance; offline-only tests and no LIVE routing. |
| `quantlab/trading/runtime/stock_maintenance.py` | 104 | composition | `quantlab/trading/runtime/stock_maintenance.py` | M2-9 additive official daily data, immutable costs and maintenance; offline-only tests and no LIVE routing. |
| `quantlab/trading/application/stock_research.py` | 172 | application | `quantlab/trading/application/stock_research.py` | M2-9 stock training service and immutable durable evidence; additive, no legacy daily changes. |
| `quantlab/trading/application/stock_research_service.py` | 105 | application | `quantlab/trading/application/stock_research_service.py` | M2-9 stock training service and immutable durable evidence; additive, no legacy daily changes. |
| `quantlab/trading/runtime/stock_research.py` | 28 | composition | `quantlab/trading/runtime/stock_research.py` | M2-9 stock training service and immutable durable evidence; additive, no legacy daily changes. |
| `quantlab/trading/domain/promotion.py` | 317 | domain | `quantlab/trading/domain/promotion.py` | M3-1: pure domain/port types for AI-strategy to simulation auto trading (frozen signal strategy, named thresholds, stage state machine); no I/O, no SDK, no v1 import. |
| `quantlab/trading/domain/signal_strategy.py` | 287 | domain | `quantlab/trading/domain/signal_strategy.py` | M3-1: pure domain/port types for AI-strategy to simulation auto trading (frozen signal strategy, named thresholds, stage state machine); no I/O, no SDK, no v1 import. |
| `quantlab/trading/ports/candidates.py` | 13 | application | `quantlab/trading/ports/candidates.py` | M3-1: pure domain/port types for AI-strategy to simulation auto trading (frozen signal strategy, named thresholds, stage state machine); no I/O, no SDK, no v1 import. |
| `quantlab/trading/ports/signals.py` | 9 | application | `quantlab/trading/ports/signals.py` | M3-1: pure domain/port types for AI-strategy to simulation auto trading (frozen signal strategy, named thresholds, stage state machine); no I/O, no SDK, no v1 import. |
| `quantlab/trading/adapters/shioaji/minute_history.py` | 79 | infrastructure | `quantlab/trading/adapters/shioaji/minute_history.py` | M2-7: read-only resolved TMF history binding; fake SDK time/identity/quota tests; no login or order API. |
| `quantlab/trading/application/minute_research.py` | 159 | application | `quantlab/trading/application/minute_research.py` | M2-7: deterministic completed-signal/next-open minute engine and research-only evidence; daily activation unchanged. |
| `quantlab/trading/domain/minute_research.py` | 149 | domain | `quantlab/trading/domain/minute_research.py` | M2-7: TRAINING settings, explicit complete session grid and 1m/5m aggregation; no missing-bar fabrication. |
| `quantlab/trading/runtime/minute_research.py` | 91 | composition | `quantlab/trading/runtime/minute_research.py` | M2-7: M1 cache/refill plus bounded worker composition and selected snapshot admission. |

| `tests/test_minute_research.py` | 338 | tooling | `tests/test_minute_research.py` | M2-7: synthetic next-open/holding/cost/cutoff/grid/evidence tests and real bounded spawn. |
| `tests/test_minute_research_history.py` | 208 | tooling | `tests/test_minute_research_history.py` | M2-7: real SQLite/HistorySync with fake SDK; completeness, exact contract identity, timestamp, quota and revision tests. |
| `quantlab/trading/adapters/storage/minute_receipts.py` | 63 | infrastructure | `quantlab/trading/adapters/storage/minute_receipts.py` | Registered by tools/repin_baselines.py: new module; existing rows and layer rules retained. |
| `quantlab/trading/application/minute_receipt.py` | 69 | application | `quantlab/trading/application/minute_receipt.py` | Registered by tools/repin_baselines.py: new module; existing rows and layer rules retained. |
| `quantlab/trading/domain/minute_contract.py` | 51 | domain | `quantlab/trading/domain/minute_contract.py` | Registered by tools/repin_baselines.py: new module; existing rows and layer rules retained. |
| `quantlab/trading/runtime/minute_receipt_store.py` | 38 | composition | `quantlab/trading/runtime/minute_receipt_store.py` | Registered by tools/repin_baselines.py: new module; existing rows and layer rules retained. |
| `quantlab/trading/runtime/minute_research_host.py` | 118 | composition | `quantlab/trading/runtime/minute_research_host.py` | Registered by tools/repin_baselines.py: new module; existing rows and layer rules retained. |
| `quantlab/trading/runtime/minute_research_wait.py` | 38 | composition | `quantlab/trading/runtime/minute_research_wait.py` | Registered by tools/repin_baselines.py: new module; existing rows and layer rules retained. |
| `tests/test_minute_research_host.py` | 501 | tooling | `tests/test_minute_research_host.py` | M2-7 continuation: real generated resources/host/M1/spawn/SQLite receipts; cancellation, shared quota, historical validity and persistence fixtures only. |
| `quantlab/trading/application/account_risk.py` | 206 | application | `quantlab/trading/application/account_risk.py` | M2-5 engine: register account risk authority, immutable preflight boundary and cached Sinopac preflight composition; no layer rules or assertions changed. |
| `quantlab/trading/application/preflight.py` | 143 | application | `quantlab/trading/application/preflight.py` | M2-5 engine: register account risk authority, immutable preflight boundary and cached Sinopac preflight composition; no layer rules or assertions changed. |
| `quantlab/trading/runtime/preflight.py` | 87 | composition | `quantlab/trading/runtime/preflight.py` | M2-5 engine: register account risk authority, immutable preflight boundary and cached Sinopac preflight composition; no layer rules or assertions changed. |
| `quantlab/trading/application/automatic.py` | 399 | application | `quantlab/trading/application/automatic.py` | M2-3 completed-bar execution, durable claims, shared SIM capacity, trusted close evidence and runtime owner binding; engine-only delivery |
| `quantlab/trading/application/automatic_baseline.py` | 66 | application | `quantlab/trading/application/automatic_baseline.py` | M2-3 completed-bar execution, durable claims, shared SIM capacity, trusted close evidence and runtime owner binding; engine-only delivery |
| `quantlab/trading/application/automatic_capacity.py` | 185 | application | `quantlab/trading/application/automatic_capacity.py` | M2-3 completed-bar execution, durable claims, shared SIM capacity, trusted close evidence and runtime owner binding; engine-only delivery |
| `quantlab/trading/application/automatic_state.py` | 149 | application | `quantlab/trading/application/automatic_state.py` | M2-3 completed-bar execution, durable claims, shared SIM capacity, trusted close evidence and runtime owner binding; engine-only delivery |
| `quantlab/trading/domain/auto_cycle.py` | 136 | domain | `quantlab/trading/domain/auto_cycle.py` | M2-3 completed-bar execution, durable claims, shared SIM capacity, trusted close evidence and runtime owner binding; engine-only delivery |
| `quantlab/trading/domain/automatic_calendar.py` | 84 | domain | `quantlab/trading/domain/automatic_calendar.py` | M2-3 completed-bar execution, durable claims, shared SIM capacity, trusted close evidence and runtime owner binding; engine-only delivery |
| `quantlab/trading/runtime/automatic.py` | 348 | composition | `quantlab/trading/runtime/automatic.py` | M2-3 completed-bar execution, durable claims, shared SIM capacity, trusted close evidence and runtime owner binding; engine-only delivery |

| `tests/test_minute_research_basis.py` | 136 | tooling | `tests/test_minute_research_basis.py` | M2-7: explicit fixed-model assumption/UNKNOWN basis, generated SDK host, unchanged legacy wire hashes and preserved contract/grid/cancellation guards. |
| `quantlab/trading/application/daily_closes.py` | 267 | application | `quantlab/trading/application/daily_closes.py` | M2-3 daily-close signals, attested account closes and next verified DAY dispatch; engine-only native verification. |
| `quantlab/trading/application/daily_execution.py` | 327 | application | `quantlab/trading/application/daily_execution.py` | M2-3 daily-close signals, attested account closes and next verified DAY dispatch; engine-only native verification. |
| `quantlab/trading/application/daily_recovery.py` | 61 | application | `quantlab/trading/application/daily_recovery.py` | M2-3 daily-close signals, attested account closes and next verified DAY dispatch; engine-only native verification. |
| `quantlab/trading/application/daily_state.py` | 232 | application | `quantlab/trading/application/daily_state.py` | M2-3 daily-close signals, attested account closes and next verified DAY dispatch; engine-only native verification. |
| `quantlab/trading/runtime/daily_automatic.py` | 75 | composition | `quantlab/trading/runtime/daily_automatic.py` | M2-3 daily-close signals, attested account closes and next verified DAY dispatch; engine-only native verification. |
| `desktop_app/features/trading/readiness_guidance.py` | 64 | presentation | `desktop_app/features/trading/readiness_guidance.py` | U1 read-only account readiness disclosure and copy; no engine contract changes. |
| `desktop_app/strings/account_readiness.py` | 47 | shared | `desktop_app/strings/account_readiness.py` | U1 read-only account readiness disclosure and copy; no engine contract changes. |
| `desktop_app/features/trading/manual_exit_preview.py` | 113 | presentation | `desktop_app/features/trading/manual_exit_preview.py` | U2 confirmed manual recovery and exact exit preview UI; financial authority remains in the existing backend. |
| `desktop_app/features/trading/manual_recovery.py` | 117 | presentation | `desktop_app/features/trading/manual_recovery.py` | U2 confirmed manual recovery and exact exit preview UI; financial authority remains in the existing backend. |
| `desktop_app/strings/manual_review.py` | 34 | shared | `desktop_app/strings/manual_review.py` | U2 confirmed manual recovery and exact exit preview UI; financial authority remains in the existing backend. |
| `quantlab/trading/application/daily_resolution.py` | 126 | application | `quantlab/trading/application/daily_resolution.py` | Registered by tools/repin_baselines.py: new module; existing rows and layer rules retained. |
| `quantlab/trading/application/daily_retention.py` | 155 | application | `quantlab/trading/application/daily_retention.py` | Registered by tools/repin_baselines.py: new module; existing rows and layer rules retained. |
| `desktop_app/features/trading/strategy_controls.py` | 191 | presentation | `desktop_app/features/trading/strategy_controls.py` | Registered by tools/repin_baselines.py: new module; existing rows and layer rules retained. |
| `desktop_app/features/trading/strategy_options.py` | 176 | presentation | `desktop_app/features/trading/strategy_options.py` | Registered by tools/repin_baselines.py: new module; existing rows and layer rules retained. |
| `desktop_app/strings/strategy_management.py` | 46 | shared | `desktop_app/strings/strategy_management.py` | Registered by tools/repin_baselines.py: new module; existing rows and layer rules retained. |
| `quantlab/trading/runtime/candidate_catalog.py` | 78 | composition | `quantlab/trading/runtime/candidate_catalog.py` | M3-2 composition bridge; unchanged v1 callable and validated E1 summary boundary |
| `quantlab/trading/runtime/v1_signal_source.py` | 62 | composition | `quantlab/trading/runtime/v1_signal_source.py` | M3-2 composition bridge; unchanged v1 callable and validated E1 summary boundary |
| `desktop_app/features/settings/autostart_panel.py` | 54 | presentation | `desktop_app/features/settings/autostart_panel.py` | M4a manual update and optional HKCU autostart boundary |
| `desktop_app/strings/m4a_maintenance.py` | 27 | shared | `desktop_app/strings/m4a_maintenance.py` | M4a manual update and optional HKCU autostart boundary |
| `quantlab/autostart.py` | 89 | infrastructure | `quantlab/autostart.py` | M4a manual update and optional HKCU autostart boundary |
| `quantlab/update_download.py` | 115 | infrastructure | `quantlab/update_download.py` | M4a manual update and optional HKCU autostart boundary |
| `quantlab/update_install.py` | 193 | infrastructure | `quantlab/update_install.py` | M4a manual update and optional HKCU autostart boundary |
| `quantlab/trading/adapters/official/daily_signal_events.py` | 66 | infrastructure | `quantlab/trading/adapters/official/daily_signal_events.py` | Registered by tools/repin_baselines.py: new module; existing rows and layer rules retained. |
| `quantlab/trading/application/daily_signal_data.py` | 152 | application | `quantlab/trading/application/daily_signal_data.py` | Registered by tools/repin_baselines.py: new module; existing rows and layer rules retained. |
| `quantlab/trading/domain/daily_signal_data.py` | 147 | domain | `quantlab/trading/domain/daily_signal_data.py` | Registered by tools/repin_baselines.py: new module; existing rows and layer rules retained. |
| `quantlab/trading/ports/daily_signals.py` | 11 | application | `quantlab/trading/ports/daily_signals.py` | Registered by tools/repin_baselines.py: new module; existing rows and layer rules retained. |
| `quantlab/trading/runtime/official_daily_source.py` | 149 | composition | `quantlab/trading/runtime/official_daily_source.py` | Registered by tools/repin_baselines.py: new module; existing rows and layer rules retained. |
| `quantlab/trading/application/auto_strategy_views.py` | 57 | application | `quantlab/trading/application/auto_strategy_views.py` | M3-3 signal strategy application services; existing domain and M2 interfaces unchanged |
| `quantlab/trading/application/candidate_intake.py` | 151 | application | `quantlab/trading/application/candidate_intake.py` | M3-3 signal strategy application services; existing domain and M2 interfaces unchanged |
| `quantlab/trading/application/promotion_service.py` | 308 | application | `quantlab/trading/application/promotion_service.py` | M3-3 signal strategy application services; existing domain and M2 interfaces unchanged |
| `quantlab/trading/application/signal_executor.py` | 40 | application | `quantlab/trading/application/signal_executor.py` | M3-3 signal strategy application services; existing domain and M2 interfaces unchanged |
| `quantlab/trading/application/signal_research.py` | 259 | application | `quantlab/trading/application/signal_research.py` | M3-3 signal strategy application services; existing domain and M2 interfaces unchanged |
| `desktop_app/features/trading/account_risk_controls.py` | 94 | presentation | `desktop_app/features/trading/account_risk_controls.py` | U4 risk, preflight and daily execution presentation |
| `desktop_app/features/trading/automatic_status.py` | 210 | presentation | `desktop_app/features/trading/automatic_status.py` | U4 risk, preflight and daily execution presentation |
| `desktop_app/features/trading/daily_execution.py` | 94 | presentation | `desktop_app/features/trading/daily_execution.py` | U4 risk, preflight and daily execution presentation |
| `desktop_app/strings/automatic_risk.py` | 63 | shared | `desktop_app/strings/automatic_risk.py` | U4 risk, preflight and daily execution presentation |
| `desktop_app/strings/strategy_market_empty.py` | 8 | shared | `desktop_app/strings/strategy_market_empty.py` | A strategy market empty guidance |
| `desktop_app/strings/connection_failures.py` | 7 | shared | `desktop_app/strings/connection_failures.py` | Registered by tools/repin_baselines.py: new module; existing rows and layer rules retained. |
| `quantlab/trading/application/daily_signal_projection.py` | 88 | application | `quantlab/trading/application/daily_signal_projection.py` | Registered by tools/repin_baselines.py: new module; existing rows and layer rules retained. |
| `quantlab/trading/runtime/daily_deployment.py` | 95 | composition | `quantlab/trading/runtime/daily_deployment.py` | Registered by tools/repin_baselines.py: new module; existing rows and layer rules retained. |
| `quantlab/trading/runtime/daily_source_cache.py` | 65 | composition | `quantlab/trading/runtime/daily_source_cache.py` | Registered by tools/repin_baselines.py: new module; existing rows and layer rules retained. |
| `tools/import_official_daily.py` | 215 | tooling | `tools/import_official_daily.py` | Registered by tools/repin_baselines.py: new module; existing rows and layer rules retained. |
| `desktop_app/features/trading/strategy_research_feedback.py` | 122 | presentation | `desktop_app/features/trading/strategy_research_feedback.py` | Strategy research progress, exact-target results and navigation-only next steps |
| `desktop_app/strings/strategy_research_feedback.py` | 17 | shared | `desktop_app/strings/strategy_research_feedback.py` | Strategy research progress, exact-target results and navigation-only next steps |
| `quantlab/trading/runtime/stock_signal_research.py` | 180 | composition | `quantlab/trading/runtime/stock_signal_research.py` | Registered by tools/repin_baselines.py: new module; existing rows and layer rules retained. |
| `desktop_app/features/trading/auto_strategy_rows.py` | 248 | presentation | `desktop_app/features/trading/auto_strategy_rows.py` | M3-4/5 owner-intent integration and reference-only UI; LIVE hard-disabled |
| `desktop_app/features/trading/build_auto_dialog.py` | 99 | presentation | `desktop_app/features/trading/build_auto_dialog.py` | M3-4/5 owner-intent integration and reference-only UI; LIVE hard-disabled |
| `desktop_app/features/trading/promotion_panel.py` | 159 | presentation | `desktop_app/features/trading/promotion_panel.py` | M3-4/5 owner-intent integration and reference-only UI; LIVE hard-disabled |
| `desktop_app/strings/m3_ui.py` | 89 | shared | `desktop_app/strings/m3_ui.py` | M3-4/5 owner-intent integration and reference-only UI; LIVE hard-disabled |
| `quantlab/trading/application/auto_strategy_service.py` | 143 | application | `quantlab/trading/application/auto_strategy_service.py` | M3-4/5 owner-intent integration and reference-only UI; LIVE hard-disabled |
| `quantlab/trading/runtime/auto_strategy.py` | 72 | composition | `quantlab/trading/runtime/auto_strategy.py` | M3-4/5 owner-intent integration and reference-only UI; LIVE hard-disabled |
| `quantlab/trading/runtime/e1_protocol.py` | 250 | composition | `quantlab/trading/runtime/e1_protocol.py` | Registered by tools/repin_baselines.py: new module; existing rows and layer rules retained. |
| `quantlab/trading/runtime/e1_qualification.py` | 186 | composition | `quantlab/trading/runtime/e1_qualification.py` | Registered by tools/repin_baselines.py: new module; existing rows and layer rules retained. |
| `quantlab/trading/runtime/e1_reader.py` | 105 | composition | `quantlab/trading/runtime/e1_reader.py` | Registered by tools/repin_baselines.py: new module; existing rows and layer rules retained. |
| `quantlab/trading/runtime/e1_source.py` | 100 | composition | `quantlab/trading/runtime/e1_source.py` | Registered by tools/repin_baselines.py: new module; existing rows and layer rules retained. |
| `quantlab/trading/runtime/e1_store.py` | 141 | composition | `quantlab/trading/runtime/e1_store.py` | Registered by tools/repin_baselines.py: new module; existing rows and layer rules retained. |
| `desktop_app/strings/strategy_risk_hint.py` | 6 | shared | `desktop_app/strings/strategy_risk_hint.py` | Registered by tools/repin_baselines.py: new module; existing rows and layer rules retained. |
| `desktop_app/strings/assistant_claude_code.py` | 20 | shared | `desktop_app/strings/assistant_claude_code.py` | Registered by tools/repin_baselines.py: new module; existing rows and layer rules retained. |
| `desktop_app/features/trading/strategy_explain.py` | 77 | presentation | `desktop_app/features/trading/strategy_explain.py` | Registered by tools/repin_baselines.py: new module; existing rows and layer rules retained. |
| `desktop_app/strings/strategy_explain.py` | 23 | shared | `desktop_app/strings/strategy_explain.py` | Registered by tools/repin_baselines.py: new module; existing rows and layer rules retained. |
| `quantlab/research_core/adapters/workspace_archive.py` | 208 | infrastructure | `quantlab/research_core/adapters/workspace_archive.py` | Registered by tools/repin_baselines.py: new module; existing rows and layer rules retained. |
| `tools/archive_workspace.py` | 61 | tooling | `tools/archive_workspace.py` | Registered by tools/repin_baselines.py: new module; existing rows and layer rules retained. |
| `desktop_app/strings/m2_manual_connection.py` | 11 | shared | `desktop_app/strings/m2_manual_connection.py` | Registered by tools/repin_baselines.py: new module; existing rows and layer rules retained. |
| `desktop_app/features/trading/minute_research_feedback.py` | 31 | presentation | `desktop_app/features/trading/minute_research_feedback.py` | Registered by tools/repin_baselines.py: new module; existing rows and layer rules retained. |
| `desktop_app/strings/minute_research_ui.py` | 18 | shared | `desktop_app/strings/minute_research_ui.py` | Registered by tools/repin_baselines.py: new module; existing rows and layer rules retained. |
| `quantlab/trading/runtime/minute_research_command.py` | 79 | composition | `quantlab/trading/runtime/minute_research_command.py` | Registered by tools/repin_baselines.py: new module; existing rows and layer rules retained. |
| `desktop_app/features/trading/order_book_panel.py` | 163 | presentation | `desktop_app/features/trading/order_book_panel.py` | Registered by tools/repin_baselines.py: new module; existing rows and layer rules retained. |
| `desktop_app/strings/m5_sector.py` | 24 | shared | `desktop_app/strings/m5_sector.py` | Registered by tools/repin_baselines.py: new module; existing rows and layer rules retained. |
| `quantlab/trading/adapters/shioaji/bidask_stream.py` | 65 | infrastructure | `quantlab/trading/adapters/shioaji/bidask_stream.py` | Registered by tools/repin_baselines.py: new module; existing rows and layer rules retained. |
| `quantlab/trading/application/order_book_contracts.py` | 42 | application | `quantlab/trading/application/order_book_contracts.py` | Registered by tools/repin_baselines.py: new module; existing rows and layer rules retained. |
| `quantlab/trading/domain/bidask.py` | 38 | domain | `quantlab/trading/domain/bidask.py` | Registered by tools/repin_baselines.py: new module; existing rows and layer rules retained. |
| `desktop_app/features/trading/sector_board.py` | 376 | presentation | `desktop_app/features/trading/sector_board.py` | Registered by tools/repin_baselines.py: new module; existing rows and layer rules retained. |
| `quantlab/trading/adapters/shioaji/snapshot_poller.py` | 66 | infrastructure | `quantlab/trading/adapters/shioaji/snapshot_poller.py` | Registered by tools/repin_baselines.py: new module; existing rows and layer rules retained. |
| `quantlab/trading/application/sector_contracts.py` | 63 | application | `quantlab/trading/application/sector_contracts.py` | Registered by tools/repin_baselines.py: new module; existing rows and layer rules retained. |
| `quantlab/trading/application/sector_service.py` | 150 | application | `quantlab/trading/application/sector_service.py` | Registered by tools/repin_baselines.py: new module; existing rows and layer rules retained. |
| `quantlab/trading/domain/concept_groups.py` | 33 | domain | `quantlab/trading/domain/concept_groups.py` | Registered by tools/repin_baselines.py: new module; existing rows and layer rules retained. |
| `quantlab/trading/domain/industry_names.py` | 48 | domain | `quantlab/trading/domain/industry_names.py` | Registered by tools/repin_baselines.py: new module; existing rows and layer rules retained. |
| `quantlab/trading/domain/sector.py` | 117 | domain | `quantlab/trading/domain/sector.py` | Registered by tools/repin_baselines.py: new module; existing rows and layer rules retained. |
| `quantlab/trading/ports/sector.py` | 13 | application | `quantlab/trading/ports/sector.py` | Registered by tools/repin_baselines.py: new module; existing rows and layer rules retained. |
| `quantlab/trading/runtime/sector_board.py` | 80 | composition | `quantlab/trading/runtime/sector_board.py` | Registered by tools/repin_baselines.py: new module; existing rows and layer rules retained. |
| `tools/m5_sector_snapshot.py` | 146 | tooling | `tools/m5_sector_snapshot.py` | Registered by tools/repin_baselines.py: new module; existing rows and layer rules retained. |
| `desktop_app/features/trading/sector_editor.py` | 202 | presentation | `desktop_app/features/trading/sector_editor.py` | Registered by tools/repin_baselines.py: new module; existing rows and layer rules retained. |
| `quantlab/trading/adapters/storage/sector_store.py` | 164 | infrastructure | `quantlab/trading/adapters/storage/sector_store.py` | Registered by tools/repin_baselines.py: new module; existing rows and layer rules retained. |
| `quantlab/trading/application/sector_group_editor.py` | 45 | application | `quantlab/trading/application/sector_group_editor.py` | Registered by tools/repin_baselines.py: new module; existing rows and layer rules retained. |
| `quantlab/trading/domain/sector_groups.py` | 60 | domain | `quantlab/trading/domain/sector_groups.py` | Registered by tools/repin_baselines.py: new module; existing rows and layer rules retained. |
| `desktop_app/features/trading/sector_settings_dialog.py` | 106 | presentation | `desktop_app/features/trading/sector_settings_dialog.py` | Registered by tools/repin_baselines.py: new module; existing rows and layer rules retained. |
| `quantlab/trading/adapters/storage/sector_minute_store.py` | 87 | infrastructure | `quantlab/trading/adapters/storage/sector_minute_store.py` | Registered by tools/repin_baselines.py: new module; existing rows and layer rules retained. |
| `quantlab/trading/application/sector_minutes.py` | 120 | application | `quantlab/trading/application/sector_minutes.py` | Registered by tools/repin_baselines.py: new module; existing rows and layer rules retained. |
| `quantlab/trading/domain/sector_alerts.py` | 139 | domain | `quantlab/trading/domain/sector_alerts.py` | Registered by tools/repin_baselines.py: new module; existing rows and layer rules retained. |
| `quantlab/trading/runtime/sector_settings.py` | 41 | composition | `quantlab/trading/runtime/sector_settings.py` | Registered by tools/repin_baselines.py: new module; existing rows and layer rules retained. |
| `quantlab/trading/application/sector_monitor.py` | 211 | application | `quantlab/trading/application/sector_monitor.py` | Registered by tools/repin_baselines.py: new module; existing rows and layer rules retained. |
| `quantlab/trading/domain/sector_flow.py` | 93 | domain | `quantlab/trading/domain/sector_flow.py` | Registered by tools/repin_baselines.py: new module; existing rows and layer rules retained. |
| `desktop_app/features/trading/auto_connect.py` | 65 | presentation | `desktop_app/features/trading/auto_connect.py` | Registered by tools/repin_baselines.py: new module; existing rows and layer rules retained. |
| `desktop_app/strings/auto_connect.py` | 9 | shared | `desktop_app/strings/auto_connect.py` | Registered by tools/repin_baselines.py: new module; existing rows and layer rules retained. |
| `quantlab/trading/adapters/storage/startup_preferences.py` | 31 | infrastructure | `quantlab/trading/adapters/storage/startup_preferences.py` | Registered by tools/repin_baselines.py: new module; existing rows and layer rules retained. |
| `desktop_app/features/trading/auto_preflight.py` | 44 | presentation | `desktop_app/features/trading/auto_preflight.py` | Registered by tools/repin_baselines.py: new module; existing rows and layer rules retained. |
| `desktop_app/features/trading/sector_replay.py` | 200 | presentation | `desktop_app/features/trading/sector_replay.py` | Registered by tools/repin_baselines.py: new module; existing rows and layer rules retained. |
| `desktop_app/features/trading/flow_layout.py` | 63 | presentation | `desktop_app/features/trading/flow_layout.py` | Registered by tools/repin_baselines.py: new module; existing rows and layer rules retained. |
| `desktop_app/components/layout_items.py` | 36 | presentation | `desktop_app/components/layout_items.py` | layout_items: QLayout reads without itemAt() wrappers |
| `tools/bulk_kline_backfill.py` | 117 | tooling | `tools/bulk_kline_backfill.py` | bulk_kline_backfill: top-N 1-year K-line download tool |
| `tools/bench_snapshot.py` | 153 | tooling | `tools/bench_snapshot.py` | bench_snapshot: offline views.snapshot timing on a scaled LOCAL engine (OPT-1 P2) |
| `quantlab/shared/sqlite_open.py` | 14 | shared | `quantlab/shared/sqlite_open.py` | sqlite_open: the single sqlite_uri + mode SQLite open (OPT-1 P4; five call sites) |
| `tools/bench_series.py` | 315 | tooling | `tools/bench_series.py` | bench_series: offline series() timing, codec and UI cost, payload and shared-reader steady reads on both chart engines (OPT-1 P8, P11) |
| `tools/bench_tick_loss.py` | 121 | tooling | `tools/bench_tick_loss.py` | bench_tick_loss: offline LiveMarketService.poll() timing under retained tick losses (OPT-1 P9) |
| `tools/bench_kline_open.py` | 99 | tooling | `tools/bench_kline_open.py` | bench_kline_open: offline KlineStore open / quick_check timing (OPT-1 P10, measure only) |
| `quantlab/trading/domain/futures_hours.py` | 80 | domain | `quantlab/trading/domain/futures_hours.py` | Registered by tools/repin_baselines.py: new module; existing rows and layer rules retained. |
| `tools/bench_backtest_repeat.py` | 82 | tooling | `tools/bench_backtest_repeat.py` | bench_backtest_repeat: frozen vs live run_backtest timing on one Dataset (OPT-1 P7) |
| `desktop_app/strings/m6_screener.py` | 8 | shared | `desktop_app/strings/m6_screener.py` | Registered by tools/repin_baselines.py: new module; existing rows and layer rules retained. |
| `quantlab/trading/application/stock_screener.py` | 230 | application | `quantlab/trading/application/stock_screener.py` | Registered by tools/repin_baselines.py: new module; existing rows and layer rules retained. |
| `desktop_app/features/trading/screener_panel.py` | 295 | presentation | `desktop_app/features/trading/screener_panel.py` | Registered by tools/repin_baselines.py: new module; existing rows and layer rules retained. |
| `desktop_app/features/trading/screener_settings_dialog.py` | 100 | presentation | `desktop_app/features/trading/screener_settings_dialog.py` | Registered by tools/repin_baselines.py: new module; existing rows and layer rules retained. |
| `quantlab/trading/application/screener_board.py` | 122 | application | `quantlab/trading/application/screener_board.py` | Registered by tools/repin_baselines.py: new module; existing rows and layer rules retained. |
| `quantlab/trading/application/screener_contracts.py` | 82 | application | `quantlab/trading/application/screener_contracts.py` | Registered by tools/repin_baselines.py: new module; existing rows and layer rules retained. |
| `quantlab/trading/domain/screener.py` | 64 | domain | `quantlab/trading/domain/screener.py` | Registered by tools/repin_baselines.py: new module; existing rows and layer rules retained. |
| `quantlab/trading/adapters/official/market_daily_data.py` | 136 | infrastructure | `quantlab/trading/adapters/official/market_daily_data.py` | Registered by tools/repin_baselines.py: new module; existing rows and layer rules retained. |
| `quantlab/trading/adapters/storage/market_daily_store.py` | 148 | infrastructure | `quantlab/trading/adapters/storage/market_daily_store.py` | Registered by tools/repin_baselines.py: new module; existing rows and layer rules retained. |
| `quantlab/trading/application/market_daily.py` | 157 | application | `quantlab/trading/application/market_daily.py` | Registered by tools/repin_baselines.py: new module; existing rows and layer rules retained. |
| `quantlab/trading/domain/market_daily.py` | 92 | domain | `quantlab/trading/domain/market_daily.py` | Registered by tools/repin_baselines.py: new module; existing rows and layer rules retained. |
| `quantlab/trading/ports/market_daily.py` | 14 | application | `quantlab/trading/ports/market_daily.py` | Registered by tools/repin_baselines.py: new module; existing rows and layer rules retained. |
| `quantlab/trading/runtime/market_daily.py` | 99 | composition | `quantlab/trading/runtime/market_daily.py` | Registered by tools/repin_baselines.py: new module; existing rows and layer rules retained. |
| `desktop_app/features/trading/series_reader.py` | 57 | presentation | `desktop_app/features/trading/series_reader.py` | series_reader: tail-first chart series reads shared by the sector board, market terminal and legacy watch (OPT-1 P8, P11) |
| `desktop_app/strings/backtest_review.py` | 6 | shared | `desktop_app/strings/backtest_review.py` | Registered by tools/repin_baselines.py: new module; existing rows and layer rules retained. |
| `tools/e1_host.py` | 431 | tooling | `tools/e1_host.py` | Registered by tools/repin_baselines.py: new module; existing rows and layer rules retained. |
| `quantlab/research_core/domain/validation_metrics.py` | 375 | domain | `quantlab/research_core/domain/validation_metrics.py` | Pure shared research validation metrics (DSR, drawdown recovery, top-K exclusion, cost stress, parameter plateau, WF window stability). |
| `quantlab/trading/domain/stock_future_research.py` | 290 | domain | `quantlab/trading/domain/stock_future_research.py` | Pure domain rules for TAIFEX single-stock futures intraday research (date-versioned tick bands, risk sizing, sparse minute aggregation). |
| `quantlab/trading/application/stock_future_research.py` | 235 | application | `quantlab/trading/application/stock_future_research.py` | Single-stock futures intraday research runner reusing App typed strategy signals, FeeSchedule and InstrumentSpec. |
| `quantlab/trading/adapters/storage/readonly_snapshot.py` | 135 | infrastructure | `quantlab/trading/adapters/storage/readonly_snapshot.py` | Read-only SQLite URI (?mode=ro&immutable=1) snapshot reader and TAIFEX stock-future specs loader. |
| `quantlab/trading/domain/stock_daily_portfolio.py` | 326 | domain | `quantlab/trading/domain/stock_daily_portfolio.py` | Pure domain primitives for Taiwan cash-equity daily portfolio research (TWSE/TPEX tick bands, price limits, entitlements, whole-lot risk sizing). |
| `quantlab/trading/application/stock_daily_portfolio.py` | 638 | application | `quantlab/trading/application/stock_daily_portfolio.py` | Multi-stock daily portfolio research engine for Categories A & B with price-limit, corporate-action entitlement, and suspension handling. |
| `quantlab/trading/adapters/storage/readonly_official_daily.py` | 271 | infrastructure | `quantlab/trading/adapters/storage/readonly_official_daily.py` | Strictly read-only SQLite adapter for KlineStore-format official daily stock databases. |
| `tools/repair_futures_night_trade_dates.py` | 211 | tooling | `tools/repair_futures_night_trade_dates.py` | Registered by tools/repin_baselines.py: new module; existing rows and layer rules retained. |
| `quantlab/trading/domain/research_strategies.py` | 458 | domain | `quantlab/trading/domain/research_strategies.py` | Registered by tools/repin_baselines.py: new module; existing rows and layer rules retained. |
| `quantlab/trading/application/research_strategy_board.py` | 125 | application | `quantlab/trading/application/research_strategy_board.py` | Registered by tools/repin_baselines.py: new module; existing rows and layer rules retained. |
| `quantlab/trading/application/research_strategy_contracts.py` | 108 | application | `quantlab/trading/application/research_strategy_contracts.py` | Registered by tools/repin_baselines.py: new module; existing rows and layer rules retained. |
| `desktop_app/features/trading/research_strategy_panel.py` | 288 | presentation | `desktop_app/features/trading/research_strategy_panel.py` | Registered by tools/repin_baselines.py: new module; existing rows and layer rules retained. |
| `desktop_app/strings/research_strategies.py` | 55 | shared | `desktop_app/strings/research_strategies.py` | Registered by tools/repin_baselines.py: new module; existing rows and layer rules retained. |
| `quantlab/trading/runtime/research_strategies.py` | 46 | composition | `quantlab/trading/runtime/research_strategies.py` | Registered by tools/repin_baselines.py: new module; existing rows and layer rules retained. |
| `quantlab/trading/application/research_model_execution.py` | 463 | application | `quantlab/trading/application/research_model_execution.py` | Registered by tools/repin_baselines.py: new module; existing rows and layer rules retained. |
| `desktop_app/features/trading/research_model_dialog.py` | 295 | presentation | `desktop_app/features/trading/research_model_dialog.py` | Registered by tools/repin_baselines.py: new module; existing rows and layer rules retained. |
| `desktop_app/features/trading/research_model_view.py` | 171 | presentation | `desktop_app/features/trading/research_model_view.py` | Registered by tools/repin_baselines.py: new module; existing rows and layer rules retained. |
| `desktop_app/strings/research_model_strategies.py` | 58 | shared | `desktop_app/strings/research_model_strategies.py` | Registered by tools/repin_baselines.py: new module; existing rows and layer rules retained. |
| `quantlab/trading/domain/intraday_models.py` | 466 | domain | `quantlab/trading/domain/intraday_models.py` | Registered by tools/repin_baselines.py: new module; existing rows and layer rules retained. |
| `tools/compare_ds18_research.py` | 245 | tooling | `tools/compare_ds18_research.py` | Registered by tools/repin_baselines.py: new module; existing rows and layer rules retained. |
| `quantlab/trading/adapters/storage/daily_backup.py` | 56 | infrastructure | `quantlab/trading/adapters/storage/daily_backup.py` | Registered by tools/repin_baselines.py: new module; existing rows and layer rules retained. |
| `tools/review_m12e_calculations.py` | 1008 | tooling | `tools/review_m12e_calculations.py` | Registered by tools/repin_baselines.py: new module; existing rows and layer rules retained. |
| `desktop_app/features/trading/preparation_dialog.py` | 5 | presentation | `desktop_app/features/trading/preparation_dialog.py` | Registered by tools/repin_baselines.py: new module; existing rows and layer rules retained. |
| `desktop_app/strings/m12_recovery.py` | 3 | shared | `desktop_app/strings/m12_recovery.py` | Registered by tools/repin_baselines.py: new module; existing rows and layer rules retained. |
| `desktop_app/strings/m12_shadow.py` | 3 | shared | `desktop_app/strings/m12_shadow.py` | Registered by tools/repin_baselines.py: new module; existing rows and layer rules retained. |
| `desktop_app/strings/ux2_pages.py` | 3 | shared | `desktop_app/strings/ux2_pages.py` | Registered by tools/repin_baselines.py: new module; existing rows and layer rules retained. |
| `desktop_app/strings/ux2_shell.py` | 3 | shared | `desktop_app/strings/ux2_shell.py` | Registered by tools/repin_baselines.py: new module; existing rows and layer rules retained. |
| `quantlab/trading/application/preparation_contracts.py` | 50 | application | `quantlab/trading/application/preparation_contracts.py` | Registered by tools/repin_baselines.py: new module; existing rows and layer rules retained. |
| `quantlab/trading/application/shadow_contracts.py` | 67 | application | `quantlab/trading/application/shadow_contracts.py` | Registered by tools/repin_baselines.py: new module; existing rows and layer rules retained. |
| `desktop_app/features/trading/conclusion.py` | 354 | presentation | `desktop_app/features/trading/conclusion.py` | M12 batch 1 |
| `desktop_app/features/trading/market_judgement.py` | 174 | presentation | `desktop_app/features/trading/market_judgement.py` | M12 batch 1 |
| `desktop_app/features/trading/market_quota_notice.py` | 28 | presentation | `desktop_app/features/trading/market_quota_notice.py` | M12 batch 1 |
| `desktop_app/features/trading/shadow_panel.py` | 599 | presentation | `desktop_app/features/trading/shadow_panel.py` | M12 batch 1 |
| `desktop_app/features/trading/shell_parts.py` | 217 | presentation | `desktop_app/features/trading/shell_parts.py` | M12 batch 1 |
| `desktop_app/strings/market_quota.py` | 15 | shared | `desktop_app/strings/market_quota.py` | M12 batch 1 |
| `quantlab/trading/adapters/storage/market_traffic_store.py` | 49 | infrastructure | `quantlab/trading/adapters/storage/market_traffic_store.py` | M12 batch 1 |
| `quantlab/trading/adapters/storage/shadow_store.py` | 266 | infrastructure | `quantlab/trading/adapters/storage/shadow_store.py` | M12 batch 1 |
| `quantlab/trading/application/market_traffic.py` | 175 | application | `quantlab/trading/application/market_traffic.py` | M12 batch 1 |
| `quantlab/trading/application/preparation.py` | 424 | application | `quantlab/trading/application/preparation.py` | M12 batch 1 |
| `quantlab/trading/application/shadow_record.py` | 775 | application | `quantlab/trading/application/shadow_record.py` | M12 batch 1 |
| `quantlab/trading/domain/market_quota.py` | 113 | domain | `quantlab/trading/domain/market_quota.py` | M12 batch 1 |
| `quantlab/trading/domain/shadow_events.py` | 328 | domain | `quantlab/trading/domain/shadow_events.py` | M12 batch 1 |
| `quantlab/trading/runtime/shadow.py` | 184 | composition | `quantlab/trading/runtime/shadow.py` | M12 batch 1 |
| `quantlab/trading/application/account_queries.py` | 154 | application | `quantlab/trading/application/account_queries.py` | Broker simulation account and quote quotas |
| `quantlab/trading/application/quote_rounds.py` | 67 | application | `quantlab/trading/application/quote_rounds.py` | Broker simulation account and quote quotas |
| `quantlab/trading/domain/account_quota.py` | 73 | domain | `quantlab/trading/domain/account_quota.py` | Broker simulation account and quote quotas |
| `desktop_app/features/trading/notice_feed.py` | 540 | presentation | `desktop_app/features/trading/notice_feed.py` | Second batch integration: M12-B, ES, UX3 and desktop notices |
| `desktop_app/features/trading/notice_summary.py` | 239 | presentation | `desktop_app/features/trading/notice_summary.py` | Second batch integration: M12-B, ES, UX3 and desktop notices |
| `desktop_app/features/trading/notice_ui.py` | 884 | presentation | `desktop_app/features/trading/notice_ui.py` | Second batch integration: M12-B, ES, UX3 and desktop notices |
| `desktop_app/features/trading/notification_settings.py` | 60 | presentation | `desktop_app/features/trading/notification_settings.py` | Second batch integration: M12-B, ES, UX3 and desktop notices |
| `desktop_app/features/trading/performance_chart.py` | 242 | presentation | `desktop_app/features/trading/performance_chart.py` | Second batch integration: M12-B, ES, UX3 and desktop notices |
| `desktop_app/features/trading/performance_names.py` | 54 | presentation | `desktop_app/features/trading/performance_names.py` | Second batch integration: M12-B, ES, UX3 and desktop notices |
| `desktop_app/features/trading/performance_panel.py` | 427 | presentation | `desktop_app/features/trading/performance_panel.py` | Second batch integration: M12-B, ES, UX3 and desktop notices |
| `desktop_app/features/trading/performance_series.py` | 148 | presentation | `desktop_app/features/trading/performance_series.py` | Second batch integration: M12-B, ES, UX3 and desktop notices |
| `desktop_app/features/trading/settings_broker_panel.py` | 199 | presentation | `desktop_app/features/trading/settings_broker_panel.py` | Second batch integration: M12-B, ES, UX3 and desktop notices |
| `desktop_app/features/trading/settings_tabs.py` | 195 | presentation | `desktop_app/features/trading/settings_tabs.py` | Second batch integration: M12-B, ES, UX3 and desktop notices |
| `desktop_app/features/trading/strategy_actions.py` | 110 | presentation | `desktop_app/features/trading/strategy_actions.py` | Second batch integration: M12-B, ES, UX3 and desktop notices |
| `desktop_app/features/trading/trading_page_state.py` | 203 | presentation | `desktop_app/features/trading/trading_page_state.py` | Second batch integration: M12-B, ES, UX3 and desktop notices |
| `desktop_app/features/trading/workspace_market.py` | 70 | presentation | `desktop_app/features/trading/workspace_market.py` | Second batch integration: M12-B, ES, UX3 and desktop notices |
| `desktop_app/features/trading/workspace_overview.py` | 42 | presentation | `desktop_app/features/trading/workspace_overview.py` | Second batch integration: M12-B, ES, UX3 and desktop notices |
| `desktop_app/features/trading/workspace_parts.py` | 47 | presentation | `desktop_app/features/trading/workspace_parts.py` | Second batch integration: M12-B, ES, UX3 and desktop notices |
| `desktop_app/features/trading/workspace_performance.py` | 119 | presentation | `desktop_app/features/trading/workspace_performance.py` | Second batch integration: M12-B, ES, UX3 and desktop notices |
| `desktop_app/features/trading/workspace_settings.py` | 136 | presentation | `desktop_app/features/trading/workspace_settings.py` | Second batch integration: M12-B, ES, UX3 and desktop notices |
| `desktop_app/features/trading/workspace_strategy.py` | 120 | presentation | `desktop_app/features/trading/workspace_strategy.py` | Second batch integration: M12-B, ES, UX3 and desktop notices |
| `desktop_app/features/trading/workspace_trading.py` | 170 | presentation | `desktop_app/features/trading/workspace_trading.py` | Second batch integration: M12-B, ES, UX3 and desktop notices |
| `desktop_app/strings/engine_busy.py` | 3 | shared | `desktop_app/strings/engine_busy.py` | Second batch integration: M12-B, ES, UX3 and desktop notices |
| `desktop_app/strings/m12_notice_ui.py` | 95 | shared | `desktop_app/strings/m12_notice_ui.py` | Second batch integration: M12-B, ES, UX3 and desktop notices |
| `desktop_app/strings/m12_notices.py` | 130 | shared | `desktop_app/strings/m12_notices.py` | Second batch integration: M12-B, ES, UX3 and desktop notices |
| `desktop_app/strings/ux2_performance.py` | 71 | shared | `desktop_app/strings/ux2_performance.py` | Second batch integration: M12-B, ES, UX3 and desktop notices |
| `desktop_app/strings/ux2_settings.py` | 42 | shared | `desktop_app/strings/ux2_settings.py` | Second batch integration: M12-B, ES, UX3 and desktop notices |
| `desktop_app/strings/ux2_trading.py` | 41 | shared | `desktop_app/strings/ux2_trading.py` | Second batch integration: M12-B, ES, UX3 and desktop notices |
| `quantlab/trading/adapters/storage/notice_store.py` | 199 | infrastructure | `quantlab/trading/adapters/storage/notice_store.py` | Second batch integration: M12-B, ES, UX3 and desktop notices |
| `quantlab/trading/application/notice_center.py` | 525 | application | `quantlab/trading/application/notice_center.py` | Second batch integration: M12-B, ES, UX3 and desktop notices |
| `quantlab/trading/application/notice_contracts.py` | 162 | application | `quantlab/trading/application/notice_contracts.py` | Second batch integration: M12-B, ES, UX3 and desktop notices |
| `quantlab/trading/domain/notices.py` | 382 | domain | `quantlab/trading/domain/notices.py` | Second batch integration: M12-B, ES, UX3 and desktop notices |
| `quantlab/trading/runtime/notice_exits.py` | 218 | composition | `quantlab/trading/runtime/notice_exits.py` | Second batch integration: M12-B, ES, UX3 and desktop notices |
| `quantlab/trading/runtime/notice_reader.py` | 625 | composition | `quantlab/trading/runtime/notice_reader.py` | Second batch integration: M12-B, ES, UX3 and desktop notices |
| `quantlab/trading/runtime/notices.py` | 83 | composition | `quantlab/trading/runtime/notices.py` | Second batch integration: M12-B, ES, UX3 and desktop notices |
| `desktop_app/features/trading/ledger_correction_dialog.py` | 354 | presentation | `desktop_app/features/trading/ledger_correction_dialog.py` | Registered by tools/repin_baselines.py: new module; existing rows and layer rules retained. |
| `desktop_app/features/trading/ledger_correction_entry.py` | 99 | presentation | `desktop_app/features/trading/ledger_correction_entry.py` | Registered by tools/repin_baselines.py: new module; existing rows and layer rules retained. |
| `quantlab/trading/application/ledger_correction_contracts.py` | 68 | application | `quantlab/trading/application/ledger_correction_contracts.py` | Registered by tools/repin_baselines.py: new module; existing rows and layer rules retained. |
| `quantlab/trading/application/ledger_correction_evidence.py` | 284 | application | `quantlab/trading/application/ledger_correction_evidence.py` | Registered by tools/repin_baselines.py: new module; existing rows and layer rules retained. |
| `quantlab/trading/application/ledger_correction_notice.py` | 56 | application | `quantlab/trading/application/ledger_correction_notice.py` | Registered by tools/repin_baselines.py: new module; existing rows and layer rules retained. |
| `quantlab/trading/application/ledger_correction_projection.py` | 533 | application | `quantlab/trading/application/ledger_correction_projection.py` | Registered by tools/repin_baselines.py: new module; existing rows and layer rules retained. |
| `quantlab/trading/application/ledger_correction_state.py` | 294 | application | `quantlab/trading/application/ledger_correction_state.py` | Registered by tools/repin_baselines.py: new module; existing rows and layer rules retained. |
| `quantlab/trading/application/ledger_correction_survey.py` | 346 | application | `quantlab/trading/application/ledger_correction_survey.py` | Registered by tools/repin_baselines.py: new module; existing rows and layer rules retained. |
| `quantlab/trading/runtime/ledger_correction.py` | 515 | composition | `quantlab/trading/runtime/ledger_correction.py` | Registered by tools/repin_baselines.py: new module; existing rows and layer rules retained. |
| `quantlab/trading/runtime/ledger_correction_backup.py` | 112 | composition | `quantlab/trading/runtime/ledger_correction_backup.py` | Registered by tools/repin_baselines.py: new module; existing rows and layer rules retained. |
| `quantlab/trading/runtime/ledger_correction_reader.py` | 370 | composition | `quantlab/trading/runtime/ledger_correction_reader.py` | Registered by tools/repin_baselines.py: new module; existing rows and layer rules retained. |
| `quantlab/trading/adapters/shioaji/execution_stream.py` | 260 | infrastructure | `quantlab/trading/adapters/shioaji/execution_stream.py` | M14-A: existing authenticated simulation quote lease consumer; native subscription and diagnostic-only first snapshot in slow worker, joined current-lease trade and book alone provide executable quotes; snapshot does not seed or floor prices. |
| `quantlab/trading/adapters/shioaji/quote_join.py` | 457 | infrastructure | `quantlab/trading/adapters/shioaji/quote_join.py` | M14-A: per-instrument V1 trade and book normalization, honest source and receipt, connection and suspension fences; non-executable notice receipt and older-trade diagnostics. |
| `quantlab/trading/application/rollover_witness.py` | 311 | application | `quantlab/trading/application/rollover_witness.py` | Registered by tools/repin_baselines.py: new module; existing rows and layer rules retained. |
| `quantlab/trading/runtime/roll_calendar_evidence.py` | 228 | composition | `quantlab/trading/runtime/roll_calendar_evidence.py` | Registered by tools/repin_baselines.py: new module; existing rows and layer rules retained. |
| `quantlab/trading/runtime/rollover_runtime.py` | 784 | composition | `quantlab/trading/runtime/rollover_runtime.py` | Registered by tools/repin_baselines.py: new module; existing rows and layer rules retained. |
| `quantlab/trading/runtime/same_day_roll.py` | 55 | composition | `quantlab/trading/runtime/same_day_roll.py` | Registered by tools/repin_baselines.py: new module; existing rows and layer rules retained. |
| `quantlab/trading/application/fee_timeline.py` | 229 | application | `quantlab/trading/application/fee_timeline.py` | Registered by tools/repin_baselines.py: new module; existing rows and layer rules retained. |
| `quantlab/trading/adapters/engine_log_stream.py` | 28 | infrastructure | `quantlab/trading/adapters/engine_log_stream.py` | Registered by tools/repin_baselines.py: new module; existing rows and layer rules retained. |
| `quantlab/trading/application/exit_history.py` | 67 | application | `quantlab/trading/application/exit_history.py` | Registered by tools/repin_baselines.py: new module; existing rows and layer rules retained. |
| `quantlab/trading/runtime/engine_log.py` | 180 | composition | `quantlab/trading/runtime/engine_log.py` | Registered by tools/repin_baselines.py: new module; existing rows and layer rules retained. |

## 3 跨層匯入違規（GitNexus + AST）

### 3.1 靜態匯入明細

依第 2 節分層，**145 筆、50 檔**。其中包含 2 筆 `shiboken6`：它是 Qt binding 輔助套件，但 3.1 白名單只明列 PySide6，本盤點採字面規則列為既有例外，不暗自擴大可用 SDK。被匯入的模組即使只有某個常數被使用，也按整個模組的層計算；不能因匯入移到函式內就豁免。

下列「位置」即 importer 的 `path.py:line`，箭頭右側是已解析的 imported module。這是未套用 allowlist 的現況；G3 的既有違規也保留可見。R1 應從這份人工分層及完整掃描建立有理由、只能縮減的 allowlist，不在本 slice 修改 gate 或 allowlist。

| 位置（importer） → imported module | 違反規則（3.1） |
|---|---|
| `desktop_automatic_backup.py:6` → `quantlab.automatic_backup` | presentation 不得依賴 infrastructure |
| `desktop_automatic_backup.py:88` → `quantlab.analysis_recovery` | presentation 不得依賴 infrastructure |
| `desktop_capital_scenario.py:6` → `quantlab.desktop_feedback` | application 不得依賴 presentation |
| `desktop_capital_scenario.py:9` → `desktop_walk_forward` | application 不得依賴 presentation |
| `desktop_capital_scenario.py:45` → `desktop_pages.job_progress` | application 不得依賴 presentation |
| `desktop_charts.py:21` → `quantlab.chart_drawings` | presentation 不得依賴 infrastructure |
| `desktop_chatgpt_auth.py:437` → `quantlab.desktop_runtime` | infrastructure 不得依賴 application 服務實作（非 port） |
| `desktop_chatgpt_auth.py:465` → `quantlab.desktop_runtime` | infrastructure 不得依賴 application 服務實作（非 port） |
| `desktop_chatgpt_provider.py:34` → `quantlab.research` | infrastructure 不得依賴 application 服務實作（非 port） |
| `desktop_chatgpt_provider.py:1314` → `quantlab.research_analysis` | infrastructure 不得依賴 application 服務實作（非 port） |
| `desktop_chatgpt_provider.py:1328` → `quantlab.research_analysis` | infrastructure 不得依賴 application 服務實作（非 port） |
| `desktop_chatgpt_provider.py:1377` → `quantlab.research_analysis` | infrastructure 不得依賴 application 服務實作（非 port） |
| `desktop_chatgpt_provider.py:1411` → `quantlab.research_analysis` | infrastructure 不得依賴 application 服務實作（非 port） |
| `desktop_chatgpt_ui.py:1312` → `desktop_chatgpt_auth` | presentation 不得依賴 infrastructure |
| `desktop_chatgpt_ui.py:1313` → `desktop_chatgpt_provider` | presentation 不得依賴 infrastructure |
| `desktop_chatgpt_ui.py:1384` → `desktop_chatgpt_auth` | presentation 不得依賴 infrastructure |
| `desktop_chatgpt_ui.py:1438` → `desktop_chatgpt_auth` | presentation 不得依賴 infrastructure |
| `desktop_chatgpt_ui.py:1439` → `desktop_chatgpt_provider` | presentation 不得依賴 infrastructure |
| `desktop_expiry_inputs.py:7` → `quantlab.taifex_expiries` | presentation 不得依賴 infrastructure |
| `desktop_forms.py:323` → `quantlab.reporting` | presentation 不得依賴 infrastructure |
| `desktop_forms.py:329` → `quantlab.__main__` | presentation 不得依賴 composition |
| `desktop_forms.py:370` → `quantlab.__main__` | presentation 不得依賴 composition |
| `desktop_forms.py:457` → `quantlab.__main__` | presentation 不得依賴 composition |
| `desktop_forms.py:571` → `quantlab.__main__` | presentation 不得依賴 composition |
| `desktop_market.py:113` → `quantlab.reporting` | presentation 不得依賴 infrastructure |
| `desktop_market.py:888` → `quantlab.market_history` | presentation 不得依賴 infrastructure |
| `desktop_market.py:908` → `quantlab.market_history` | presentation 不得依賴 infrastructure |
| `desktop_market_workspace.py:12` → `desktop_market_layout` | presentation 不得依賴 infrastructure |
| `desktop_pages/assistant_completion.py:11` → `quantlab.agent_skills` | presentation 不得依賴 infrastructure |
| `desktop_pages/assistant_runtime.py:18` → `desktop_pages.assistant_models` | application 不得依賴 presentation |
| `desktop_pages/assistant_runtime.py:58` → `desktop_chatgpt_auth` | application 不得依賴 infrastructure |
| `desktop_pages/assistant_runtime.py:61` → `desktop_chatgpt_provider` | application 不得依賴 infrastructure |
| `desktop_pages/backtest.py:3` → `quantlab.strict_json` | presentation 不得依賴 infrastructure |
| `desktop_pages/backtest.py:9` → `quantlab.reporting` | presentation 不得依賴 infrastructure |
| `desktop_pages/backtest.py:183` → `quantlab.__main__` | presentation 不得依賴 composition |
| `desktop_pages/backup_inspection.py:8` → `quantlab.backup_inspection` | presentation 不得依賴 infrastructure |
| `desktop_pages/compare.py:7` → `quantlab.reporting` | presentation 不得依賴 infrastructure |
| `desktop_pages/compare.py:254` → `quantlab.analysis_recovery` | presentation 不得依賴 infrastructure |
| `desktop_pages/compare.py:313` → `quantlab.analysis_recovery` | presentation 不得依賴 infrastructure |
| `desktop_pages/connection_test.py:86` → `desktop_chatgpt_auth` | presentation 不得依賴 infrastructure |
| `desktop_pages/connection_test.py:89` → `desktop_chatgpt_provider` | presentation 不得依賴 infrastructure |
| `desktop_pages/maintenance.py:15` → `quantlab.payload_cleanup` | presentation 不得依賴 infrastructure |
| `desktop_pages/maintenance.py:16` → `quantlab.update_check` | presentation 不得依賴 infrastructure |
| `desktop_pages/market.py:5` → `quantlab.reporting` | presentation 不得依賴 infrastructure |
| `desktop_pages/market.py:8` → `quantlab.chart_drawings` | presentation 不得依賴 infrastructure |
| `desktop_pages/market.py:70` → `quantlab.market_providers` | presentation 不得依賴 infrastructure |
| `desktop_pages/market.py:111` → `quantlab.market_history` | presentation 不得依賴 infrastructure |
| `desktop_pages/market.py:161` → `quantlab.reporting` | presentation 不得依賴 infrastructure |
| `desktop_pages/paper.py:12` → `quantlab.reporting` | presentation 不得依賴 infrastructure |
| `desktop_pages/paper_layout.py:10` → `quantlab.strict_json` | presentation 不得依賴 infrastructure |
| `desktop_pages/paper_readiness.py:5` → `quantlab.reporting` | presentation 不得依賴 infrastructure |
| `desktop_pages/paper_tabs.py:3` → `quantlab.strict_json` | presentation 不得依賴 infrastructure |
| `desktop_pages/paper_tabs.py:9` → `shiboken6` | presentation 不得依賴外部 SDK（3.1 明列僅 PySide6） |
| `desktop_pages/preferences.py:4` → `quantlab.runtime_support` | presentation 不得依賴 infrastructure |
| `desktop_pages/quick_start.py:7` → `quantlab.reporting` | presentation 不得依賴 infrastructure |
| `desktop_pages/result_widgets.py:5` → `shiboken6` | presentation 不得依賴外部 SDK（3.1 明列僅 PySide6） |
| `desktop_pages/settings.py:134` → `quantlab.__main__` | presentation 不得依賴 composition |
| `desktop_pages/strategy.py:6` → `quantlab.reporting` | presentation 不得依賴 infrastructure |
| `desktop_pages/strategy.py:368` → `quantlab.__main__` | presentation 不得依賴 composition |
| `desktop_pages/views.py:7` → `quantlab.reporting` | presentation 不得依賴 infrastructure |
| `desktop_pages/widgets.py:6` → `quantlab.strict_json` | presentation 不得依賴 infrastructure |
| `desktop_presentation.py:125` → `quantlab.reporting` | presentation 不得依賴 infrastructure |
| `desktop_ui.py:23` → `quantlab.reporting` | presentation 不得依賴 infrastructure |
| `desktop_ui.py:124` → `desktop_chatgpt_auth` | presentation 不得依賴 infrastructure |
| `desktop_ui.py:127` → `desktop_chatgpt_provider` | presentation 不得依賴 infrastructure |
| `desktop_ui.py:290` → `desktop_chatgpt_provider` | presentation 不得依賴 infrastructure |
| `desktop_ui.py:318` → `desktop_chatgpt_auth` | presentation 不得依賴 infrastructure |
| `desktop_ui.py:321` → `desktop_chatgpt_provider` | presentation 不得依賴 infrastructure |
| `desktop_ui.py:494` → `desktop_chatgpt_auth` | presentation 不得依賴 infrastructure |
| `desktop_ui.py:497` → `desktop_chatgpt_provider` | presentation 不得依賴 infrastructure |
| `desktop_ui.py:516` → `desktop_chatgpt_auth` | presentation 不得依賴 infrastructure |
| `desktop_ui.py:519` → `desktop_chatgpt_provider` | presentation 不得依賴 infrastructure |
| `desktop_ui.py:526` → `quantlab.analysis_recovery` | presentation 不得依賴 infrastructure |
| `desktop_ui.py:543` → `desktop_chatgpt_auth` | presentation 不得依賴 infrastructure |
| `desktop_ui.py:546` → `desktop_chatgpt_provider` | presentation 不得依賴 infrastructure |
| `desktop_ui.py:553` → `quantlab.analysis_recovery` | presentation 不得依賴 infrastructure |
| `desktop_ui.py:568` → `quantlab.analysis_recovery` | presentation 不得依賴 infrastructure |
| `desktop_ui.py:588` → `desktop_chatgpt_auth` | presentation 不得依賴 infrastructure |
| `desktop_ui.py:591` → `desktop_chatgpt_provider` | presentation 不得依賴 infrastructure |
| `desktop_ui.py:620` → `quantlab.runtime_support` | presentation 不得依賴 infrastructure |
| `desktop_ui.py:633` → `quantlab.__main__` | presentation 不得依賴 composition |
| `desktop_ui.py:709` → `quantlab.__main__` | presentation 不得依賴 composition |
| `desktop_ui.py:721` → `quantlab.manual_exchange` | presentation 不得依賴 infrastructure |
| `desktop_ui.py:774` → `quantlab.__main__` | presentation 不得依賴 composition |
| `desktop_ui.py:795` → `desktop_chatgpt_auth` | presentation 不得依賴 infrastructure |
| `desktop_ui.py:798` → `desktop_chatgpt_provider` | presentation 不得依賴 infrastructure |
| `desktop_ui.py:807` → `quantlab.__main__` | presentation 不得依賴 composition |
| `desktop_ui.py:854` → `quantlab.data` | presentation 不得依賴 infrastructure |
| `desktop_ui.py:883` → `quantlab.market_history` | presentation 不得依賴 infrastructure |
| `desktop_ui.py:904` → `quantlab.market_providers` | presentation 不得依賴 infrastructure |
| `desktop_ui.py:1066` → `quantlab.downloads` | presentation 不得依賴 infrastructure |
| `desktop_ui.py:1094` → `desktop_chatgpt_provider` | presentation 不得依賴 infrastructure |
| `desktop_ui.py:1097` → `desktop_chatgpt_auth` | presentation 不得依賴 infrastructure |
| `desktop_ui.py:1100` → `quantlab.idea_search` | presentation 不得依賴 infrastructure |
| `desktop_ui.py:1148` → `desktop_chatgpt_auth` | presentation 不得依賴 infrastructure |
| `desktop_ui.py:1151` → `desktop_chatgpt_provider` | presentation 不得依賴 infrastructure |
| `desktop_ui.py:1202` → `quantlab.manual_exchange` | presentation 不得依賴 infrastructure |
| `desktop_ui.py:1205` → `quantlab.__main__` | presentation 不得依賴 composition |
| `desktop_ui.py:1341` → `quantlab.data` | presentation 不得依賴 infrastructure |
| `desktop_ui.py:1674` → `quantlab.analysis_recovery` | presentation 不得依賴 infrastructure |
| `desktop_ui.py:1814` → `quantlab.analysis_recovery` | presentation 不得依賴 infrastructure |
| `quantlab/agent_read_tools.py:25` → `quantlab.reporting` | application 不得依賴 infrastructure |
| `quantlab/agent_skills.py:14` → `quantlab.agent_tools` | infrastructure 不得依賴 application 服務實作（非 port） |
| `quantlab/analysis_contracts.py:8` → `quantlab.research` | domain 不得依賴 application 服務實作（非 port） |
| `quantlab/automatic_backup.py:20` → `quantlab.desktop_runtime` | infrastructure 不得依賴 application 服務實作（非 port） |
| `quantlab/backup_inspection.py:15` → `quantlab.desktop_runtime` | infrastructure 不得依賴 application 服務實作（非 port） |
| `quantlab/data_gap_report.py:8` → `quantlab.desktop_errors` | application 不得依賴 presentation |
| `quantlab/data_gap_report.py:98` → `quantlab.data` | application 不得依賴 infrastructure |
| `quantlab/desktop_errors.py:29` → `quantlab.runtime_support` | presentation 不得依賴 infrastructure |
| `quantlab/desktop_runtime.py:31` → `quantlab.runtime_support` | application 不得依賴 infrastructure |
| `quantlab/desktop_runtime.py:550` → `quantlab.desktop_errors` | application 不得依賴 presentation |
| `quantlab/desktop_runtime.py:586` → `quantlab.desktop_errors` | application 不得依賴 presentation |
| `quantlab/desktop_runtime.py:651` → `quantlab.analysis_recovery` | application 不得依賴 infrastructure |
| `quantlab/desktop_runtime.py:676` → `quantlab.analysis_recovery` | application 不得依賴 infrastructure |
| `quantlab/desktop_runtime.py:740` → `quantlab.analysis_recovery` | application 不得依賴 infrastructure |
| `quantlab/desktop_runtime.py:802` → `quantlab.analysis_recovery` | application 不得依賴 infrastructure |
| `quantlab/desktop_runtime.py:870` → `quantlab.analysis_recovery` | application 不得依賴 infrastructure |
| `quantlab/desktop_runtime.py:957` → `quantlab.analysis_recovery` | application 不得依賴 infrastructure |
| `quantlab/desktop_runtime.py:1009` → `quantlab.__main__` | application 不得依賴 composition |
| `quantlab/desktop_runtime.py:1038` → `quantlab.desktop_errors` | application 不得依賴 presentation |
| `quantlab/desktop_runtime.py:1311` → `quantlab.analysis_recovery` | application 不得依賴 infrastructure |
| `quantlab/desktop_runtime.py:1413` → `quantlab.analysis_recovery` | application 不得依賴 infrastructure |
| `quantlab/desktop_runtime.py:1431` → `quantlab.analysis_recovery` | application 不得依賴 infrastructure |
| `quantlab/desktop_runtime.py:1541` → `quantlab.analysis_recovery` | application 不得依賴 infrastructure |
| `quantlab/desktop_runtime.py:1544` → `quantlab.analysis_recovery_windows` | application 不得依賴 infrastructure |
| `quantlab/diagnostics.py:8` → `quantlab.desktop_feedback` | application 不得依賴 presentation |
| `quantlab/download_import.py:11` → `quantlab.data` | application 不得依賴 infrastructure |
| `quantlab/download_import.py:13` → `quantlab.reporting` | application 不得依賴 infrastructure |
| `quantlab/download_import.py:14` → `quantlab.runtime_support` | application 不得依賴 infrastructure |
| `quantlab/download_import.py:154` → `quantlab.downloads` | application 不得依賴 infrastructure |
| `quantlab/idea_research.py:23` → `quantlab.idea_search` | application 不得依賴 infrastructure |
| `quantlab/idea_research.py:36` → `quantlab.reporting` | application 不得依賴 infrastructure |
| `quantlab/idea_research.py:37` → `quantlab.response_output` | application 不得依賴 infrastructure |
| `quantlab/idea_research.py:39` → `quantlab.web_fetch` | application 不得依賴 infrastructure |
| `quantlab/manual_exchange.py:20` → `quantlab.research` | infrastructure 不得依賴 application 服務實作（非 port） |
| `quantlab/paper_replay.py:18` → `quantlab.data` | application 不得依賴 infrastructure |
| `quantlab/provider.py:131` → `quantlab.research` | infrastructure 不得依賴 application 服務實作（非 port） |
| `quantlab/reporting.py:32` → `quantlab.research_analysis` | infrastructure 不得依賴 application 服務實作（非 port） |
| `quantlab/research.py:9` → `quantlab.runtime_support` | application 不得依賴 infrastructure |
| `quantlab/research_analysis.py:469` → `quantlab.analysis_recovery` | application 不得依賴 infrastructure |
| `quantlab/research_analysis.py:486` → `quantlab.analysis_recovery` | application 不得依賴 infrastructure |
| `quantlab/research_analysis.py:507` → `quantlab.analysis_recovery` | application 不得依賴 infrastructure |
| `quantlab/saved_candidate_pool.py:28` → `quantlab.data` | application 不得依賴 infrastructure |
| `quantlab/walk_forward.py:30` → `quantlab.data` | application 不得依賴 infrastructure |
| `quantlab/walk_forward.py:32` → `quantlab.runtime_support` | application 不得依賴 infrastructure |

### 3.2 最大違規群的 GitNexus 補充

使用目前工作樹的 `context` 與 upstream `impact`，以符號及 `file_path` 消除同名歧義；下列數字為查詢回傳的影響數，不等同匯入違規數，也不取代測試。

| 違規群／定位 | 圖譜與原始碼交叉確認 | 後續意義 |
|---|---|---|
| `desktop_ui.py:1284`，39 筆匯入違規 | `context(execute_ui_operation)` 顯示 preview 的 `build_window` 與多組分析／研究測試呼叫；outgoing 只列 `_root`、`ui_text`。`impact` 為 LOW、direct 1、total 3、processes 0（預設不含測試）。原始碼 `desktop_ui.py:1248` 的 handler dict 與 `desktop_ui.py:1302` 的動態派送另證明 worker 路徑，`desktop_ui.py:1312` 註冊 callback。 | 圖譜未展開 dict handler 不代表沒有工作流程。C 拆視窗，D 拆 worker／provider 接線；驗證 spawn registrar 與字串 patch 路徑。 |
| `quantlab/desktop_runtime.py:1219`，16 筆匯入違規 | `context(JobManager)` 顯示 `desktop.py`、`desktop_ui.py`、assistant runtime、設定／比較／策略頁匯入，以及 `tools/bench_worker_latency.py` 的 `job_sample` 呼叫；`impact` 回報 **HIGH**、direct 26、total 65、`processes_affected=2`，列出 benchmark 的 `job_sample`／`main`。 | 後續 D 必須揭露 HIGH；工作排程、備份、vault、復原與 OS process 控制不能一次當成純搬檔。圖譜列出的 process 不涵蓋所有動態 GUI 路徑。 |
| `desktop_chatgpt_provider.py:1127`，5 筆匯入違規；UI 另有 5 筆 | `context(ChatGPTPlanProvider)` 顯示 `desktop_ui.py`、`desktop_chatgpt_ui.py`、`desktop_pages/assistant_runtime.py`、`desktop_pages/connection_test.py` 的匯入，以及測試中的 `SyntheticPlanProvider` 繼承。`impact` 為 MEDIUM、direct 6、total 28、processes 0。 | 涉及連線、對話、研究與 reconciliation，不只單一畫面；G3 本體保留，由非 G3 application port／composition 限縮新呼叫端。 |

新文件在圖譜中尚不存在：對 `docs/analysis/08_REFACTOR_INVENTORY.md` 的 impact 回報 `UNKNOWN / Target not found`。已用檔案存在檢查與 `git grep` 確認原先只有 07 的預期產出引用；本次僅新增文件，沒有將 UNKNOWN 解讀為程式碼安全或死碼證據。

## 4 匯入期副作用與載入順序

只解析原始碼，不透過 import 驗證，避免意外執行打包腳本。檢查模組頂層、條件分支、class body、decorator／預設引數，並追讀頂層直接呼叫的本地函式；區分「正常 import」、「特定 frozen／script 條件成立」與「之後呼叫函式」。一般常數、dataclass 定義、純字串／數值計算不算外部 IO。

### 4.1 已確認的檔案 IO、環境修改與 hook

| 位置 | 觸發條件與副作用 |
|---|---|
| `packaging/collect_licenses.py:58`、`packaging/collect_licenses.py:63` | 頂層直接讀 notice archive／Qt notices 與 distribution metadata；並非只定義函式。 |
| `packaging/collect_licenses.py:67`、`packaging/collect_licenses.py:76`、`packaging/collect_licenses.py:80`、`packaging/collect_licenses.py:87`、`packaging/collect_licenses.py:90` | 建目錄、複製 license、寫入 notice archive／Qt notices；import 即可能改動 build output。 |
| `packaging/build_broker_portable.py:20` | 頂層 `runpy.run_path` 讀取並執行 `broker_package.py`；不代表當場 build 或登入 SDK。 |
| `packaging/sqlite_runtime_hook.py:7` | frozen 啟動 hook 直接 `verify`；`quantlab/sqlite_runtime.py:39` 的實作讀 pin、開記憶體 SQLite 並驗證已載入 library bytes。普通環境缺 `_MEIPASS` 也可能直接失敗。 |
| `packaging/broker_probe_runtime_hook.py:11`、`packaging/broker_probe_runtime_hook.py:12` | 只在 frozen 且明確 `--broker-sdk-probe` 時 `runpy` 執行 probe、寫出驗證報告並退出；`packaging/broker_probe.py:37` 會載入 SDK，仍不建 client／登入。 |
| `packaging/early_multiprocessing_runtime_hook.py:14` | 只在 Windows frozen child 的 `is_forking` 條件下 `freeze_support()`，可能直接派送 worker；需保持早於 Qt。 |
| `packaging/desktop_regression.py:25` | 頂層 `sys.path.insert`。 |
| `packaging/validate_tls.py:13` | ROOT 尚未存在於 `sys.path` 時插入。 |
| `tools/bench_backtest_scale.py:14`、`tools/bench_worker_latency.py:20` | 頂層插入 repo root 至 `sys.path`。 |
| `tools/diagnose_paper_replay.py:20`、`tools/diagnose_paper_replay.py:21` | 修改 `sys.path`，並以 `os.environ.setdefault` 設定 `QT_QPA_PLATFORM=offscreen`。 |
| `tools/diagnose_research_phases.py:24`、`tools/install_desktop_auth.py:22` | ROOT 不在搜尋路徑時修改 `sys.path`。 |
| `tools/lm1_slice1_probe.py:13`、`tools/run_test_group.py:32`、`tools/ui_redesign_preview.py:12` | 頂層修改 `sys.path`。 |
| `tools/research_app.py:18` | `__package__` 為空／None 的 script 載入方式才修改 `sys.path`；不是每種 package import 都會觸發。 |
| `tools/ui_test_gate.py:17`、`tools/update_taifex_expiries.py:13`、`tools/validate_core_shards.py:22` | 頂層或 ROOT 缺席條件下修改 `sys.path`。 |
| `tools/validate_market_download.py:13`、`tools/validate_market_history_import.py:15`、`tools/validate_real_ai.py:26`、`tools/validate_web_search.py:20` | 頂層或 ROOT 缺席條件下修改 `sys.path`；搬檔須重核相對父目錄。 |

### 4.2 記憶體註冊與載入順序

| 位置 | 副作用與限制 |
|---|---|
| `desktop_ui.py:9`、`desktop_ui.py:1312`、`desktop_ui.py:1313` | 查詢 worker import 狀態，向 runtime 註冊 executor 與 registrar 字串；普通 UI 與 worker 載入走不同 Qt 分支。改檔名須同步更新字串，不能只改 Python import。 |
| `quantlab/desktop_runtime.py:69`、`quantlab/desktop_runtime.py:71` | 建立 executor registry 與 ContextVar；是記憶體狀態，沒有因此建立 GUI、vault、檔案或 worker。 |
| `quantlab/agent_tools.py:122`、`quantlab/agent_tools.py:123`、`quantlab/agent_read_tools.py:332` | 建立並填入工具 registry；`create_registry` 註冊 handler，不在 import 當下執行讀取工作。 |
| `quantlab/trading/application/live_market.py:38`、`quantlab/trading/application/readiness_session.py:71`、`quantlab/trading/application/research.py:46`、`quantlab/trading/application/state.py:101` | 頂層註冊 codec DTO，修改 `quantlab/trading/application/codec.py:20` 的 `_TYPES`。 |
| `quantlab/trading/runtime/bootstrap.py:62`、`quantlab/trading/runtime/config.py:172`、`quantlab/trading/runtime/protocol.py:69` | 頂層註冊 runtime wire 型別；路徑參與型別識別，故本輪保持交易核心路徑。 |
| `quantlab/trading/application/errors.py:46`、`quantlab/trading/application/errors.py:47` | 匯入即檢查錯誤碼重疊，發現碰撞會 raise；不可當成無條件可刪的防禦碼。 |
| `docs/script samples/strategy_sample.py:102` | class body 建立 `Position()`；範例還依賴歷史 `trader` 模組，不能當成可安全 import 的產品模組。 |

### 4.3 Qt／第三方模組載入（不等同建立應用程式）

以下是靜態上會在模組／class 定義階段遇到的第三方 import 位置，條件分支未證明成立者亦保留。Qt import 可能載入 native binding／DLL；不宣稱它會呼叫 `QApplication` 或讀取使用者設定。函式內的延遲 import 不列在此表。`desktop_ui.py` 的 Qt 分支另外受 `_worker_import` 控制。

| 模組 | 頂層 import 定位與目標 |
|---|---|
| `desktop_accessibility.py` | `desktop_accessibility.py:3` → `PySide6.QtCore`；`desktop_accessibility.py:4` → `PySide6.QtWidgets` |
| `desktop_automatic_backup.py` | `desktop_automatic_backup.py:4` → `PySide6.QtCore`；`desktop_automatic_backup.py:5` → `PySide6.QtWidgets` |
| `desktop_chart_popout.py` | `desktop_chart_popout.py:3` → `PySide6.QtCore`；`desktop_chart_popout.py:4` → `PySide6.QtGui`；`desktop_chart_popout.py:5` → `PySide6.QtWidgets` |
| `desktop_charts.py` | `desktop_charts.py:18` → `PySide6.QtCore`；`desktop_charts.py:19` → `PySide6.QtGui`；`desktop_charts.py:20` → `PySide6.QtWidgets` |
| `desktop_chatgpt_ui.py` | `desktop_chatgpt_ui.py:17` → `PySide6.QtCore`；`desktop_chatgpt_ui.py:18` → `PySide6.QtWidgets` |
| `desktop_expiry_inputs.py` | `desktop_expiry_inputs.py:3` → `PySide6.QtCore`；`desktop_expiry_inputs.py:4` → `PySide6.QtWidgets` |
| `desktop_forms.py` | `desktop_forms.py:18` → `PySide6.QtCore`；`desktop_forms.py:19` → `PySide6.QtWidgets` |
| `desktop_help.py` | `desktop_help.py:3` → `PySide6.QtCore`；`desktop_help.py:4` → `PySide6.QtWidgets` |
| `desktop_icon.py` | `desktop_icon.py:5` → `PySide6.QtGui`；`desktop_icon.py:6` → `PySide6.QtWidgets` |
| `desktop_market.py` | `desktop_market.py:15` → `PySide6.QtCore`；`desktop_market.py:16` → `PySide6.QtWidgets` |
| `desktop_market_workspace.py` | `desktop_market_workspace.py:7` → `PySide6.QtCore`；`desktop_market_workspace.py:8` → `PySide6.QtGui`；`desktop_market_workspace.py:9` → `PySide6.QtWidgets` |
| `desktop_order_lines.py` | `desktop_order_lines.py:6` → `PySide6.QtCore`；`desktop_order_lines.py:7` → `PySide6.QtGui` |
| `desktop_pages/app_header.py` | `desktop_pages/app_header.py:5` → `PySide6.QtCore`；`desktop_pages/app_header.py:6` → `PySide6.QtWidgets` |
| `desktop_pages/assistant.py` | `desktop_pages/assistant.py:3` → `PySide6.QtCore`；`desktop_pages/assistant.py:4` → `PySide6.QtGui`；`desktop_pages/assistant.py:5` → `PySide6.QtWidgets` |
| `desktop_pages/assistant_completion.py` | `desktop_pages/assistant_completion.py:6` → `PySide6.QtCore`；`desktop_pages/assistant_completion.py:7` → `PySide6.QtWidgets` |
| `desktop_pages/assistant_details.py` | `desktop_pages/assistant_details.py:7` → `PySide6.QtCore`；`desktop_pages/assistant_details.py:8` → `PySide6.QtWidgets` |
| `desktop_pages/assistant_manifest.py` | `desktop_pages/assistant_manifest.py:5` → `PySide6.QtCore`；`desktop_pages/assistant_manifest.py:6` → `PySide6.QtWidgets` |
| `desktop_pages/assistant_models.py` | `desktop_pages/assistant_models.py:5` → `PySide6.QtCore`；`desktop_pages/assistant_models.py:6` → `PySide6.QtWidgets` |
| `desktop_pages/assistant_permissions.py` | `desktop_pages/assistant_permissions.py:5` → `PySide6.QtCore`；`desktop_pages/assistant_permissions.py:6` → `PySide6.QtWidgets` |
| `desktop_pages/async_status.py` | `desktop_pages/async_status.py:3` → `PySide6.QtCore`；`desktop_pages/async_status.py:4` → `PySide6.QtWidgets` |
| `desktop_pages/backtest.py` | `desktop_pages/backtest.py:4` → `PySide6.QtCore`；`desktop_pages/backtest.py:5` → `PySide6.QtGui`；`desktop_pages/backtest.py:6` → `PySide6.QtWidgets` |
| `desktop_pages/backtest_summary_card.py` | `desktop_pages/backtest_summary_card.py:3` → `PySide6.QtWidgets` |
| `desktop_pages/backup_inspection.py` | `desktop_pages/backup_inspection.py:3` → `PySide6.QtCore`；`desktop_pages/backup_inspection.py:4` → `PySide6.QtWidgets` |
| `desktop_pages/chatgpt_reconciliation.py` | `desktop_pages/chatgpt_reconciliation.py:3` → `PySide6.QtCore`；`desktop_pages/chatgpt_reconciliation.py:4` → `PySide6.QtWidgets` |
| `desktop_pages/command_palette.py` | `desktop_pages/command_palette.py:3` → `PySide6.QtCore`；`desktop_pages/command_palette.py:4` → `PySide6.QtWidgets` |
| `desktop_pages/compare.py` | `desktop_pages/compare.py:8` → `PySide6.QtCore`；`desktop_pages/compare.py:9` → `PySide6.QtWidgets` |
| `desktop_pages/compare_equity.py` | `desktop_pages/compare_equity.py:8` → `PySide6.QtCore`；`desktop_pages/compare_equity.py:9` → `PySide6.QtGui`；`desktop_pages/compare_equity.py:10` → `PySide6.QtWidgets` |
| `desktop_pages/compare_table.py` | `desktop_pages/compare_table.py:6` → `PySide6.QtCore` |
| `desktop_pages/connection_test.py` | `desktop_pages/connection_test.py:6` → `PySide6.QtCore`；`desktop_pages/connection_test.py:7` → `PySide6.QtWidgets` |
| `desktop_pages/data.py` | `desktop_pages/data.py:1` → `PySide6.QtCore`；`desktop_pages/data.py:2` → `PySide6.QtWidgets` |
| `desktop_pages/data_gaps.py` | `desktop_pages/data_gaps.py:6` → `PySide6.QtCore`；`desktop_pages/data_gaps.py:7` → `PySide6.QtGui`；`desktop_pages/data_gaps.py:8` → `PySide6.QtWidgets` |
| `desktop_pages/design.py` | `desktop_pages/design.py:3` → `PySide6.QtCore`；`desktop_pages/design.py:4` → `PySide6.QtWidgets` |
| `desktop_pages/diagnostics.py` | `desktop_pages/diagnostics.py:5` → `PySide6.QtWidgets` |
| `desktop_pages/download_import.py` | `desktop_pages/download_import.py:3` → `PySide6.QtWidgets` |
| `desktop_pages/equity.py` | `desktop_pages/equity.py:5` → `PySide6.QtCore`；`desktop_pages/equity.py:6` → `PySide6.QtGui`；`desktop_pages/equity.py:7` → `PySide6.QtWidgets` |
| `desktop_pages/error_guidance.py` | `desktop_pages/error_guidance.py:3` → `PySide6.QtCore`；`desktop_pages/error_guidance.py:4` → `PySide6.QtWidgets` |
| `desktop_pages/idea_research.py` | `desktop_pages/idea_research.py:9` → `PySide6.QtCore`；`desktop_pages/idea_research.py:10` → `PySide6.QtGui`；`desktop_pages/idea_research.py:11` → `PySide6.QtWidgets` |
| `desktop_pages/job_progress.py` | `desktop_pages/job_progress.py:6` → `PySide6.QtWidgets` |
| `desktop_pages/log_table.py` | `desktop_pages/log_table.py:8` → `PySide6.QtWidgets` |
| `desktop_pages/maintenance.py` | `desktop_pages/maintenance.py:9` → `PySide6.QtCore`；`desktop_pages/maintenance.py:10` → `PySide6.QtWidgets` |
| `desktop_pages/market.py` | `desktop_pages/market.py:2` → `PySide6.QtWidgets` |
| `desktop_pages/notifications.py` | `desktop_pages/notifications.py:6` → `PySide6.QtCore`；`desktop_pages/notifications.py:7` → `PySide6.QtGui`；`desktop_pages/notifications.py:8` → `PySide6.QtWidgets` |
| `desktop_pages/onboarding.py` | `desktop_pages/onboarding.py:3` → `PySide6.QtWidgets` |
| `desktop_pages/paper.py` | `desktop_pages/paper.py:6` → `PySide6.QtCore`；`desktop_pages/paper.py:13` → `PySide6.QtWidgets` |
| `desktop_pages/paper_layout.py` | `desktop_pages/paper_layout.py:3` → `PySide6.QtCore`；`desktop_pages/paper_layout.py:4` → `PySide6.QtWidgets` |
| `desktop_pages/paper_tabs.py` | `desktop_pages/paper_tabs.py:6` → `PySide6.QtCore`；`desktop_pages/paper_tabs.py:7` → `PySide6.QtGui`；`desktop_pages/paper_tabs.py:8` → `PySide6.QtWidgets`；`desktop_pages/paper_tabs.py:9` → `shiboken6` |
| `desktop_pages/preferences.py` | `desktop_pages/preferences.py:3` → `PySide6.QtWidgets` |
| `desktop_pages/quick_start.py` | `desktop_pages/quick_start.py:3` → `PySide6.QtWidgets` |
| `desktop_pages/redesign_strategy_layout.py` | `desktop_pages/redesign_strategy_layout.py:3` → `PySide6.QtCore`；`desktop_pages/redesign_strategy_layout.py:4` → `PySide6.QtWidgets` |
| `desktop_pages/replay_controls.py` | `desktop_pages/replay_controls.py:3` → `PySide6.QtCore`；`desktop_pages/replay_controls.py:4` → `PySide6.QtWidgets` |
| `desktop_pages/result_panels.py` | `desktop_pages/result_panels.py:3` → `PySide6.QtWidgets` |
| `desktop_pages/result_widgets.py` | `desktop_pages/result_widgets.py:5` → `shiboken6`；`desktop_pages/result_widgets.py:7` → `PySide6.QtCore`；`desktop_pages/result_widgets.py:8` → `PySide6.QtGui`；`desktop_pages/result_widgets.py:9` → `PySide6.QtWidgets` |
| `desktop_pages/settings.py` | `desktop_pages/settings.py:6` → `PySide6.QtCore`；`desktop_pages/settings.py:7` → `PySide6.QtGui`；`desktop_pages/settings.py:8` → `PySide6.QtWidgets` |
| `desktop_pages/settings_layout.py` | `desktop_pages/settings_layout.py:3` → `PySide6.QtCore`；`desktop_pages/settings_layout.py:4` → `PySide6.QtGui`；`desktop_pages/settings_layout.py:5` → `PySide6.QtWidgets` |
| `desktop_pages/shortcuts.py` | `desktop_pages/shortcuts.py:3` → `PySide6.QtGui`；`desktop_pages/shortcuts.py:4` → `PySide6.QtWidgets` |
| `desktop_pages/strategy.py` | `desktop_pages/strategy.py:3` → `PySide6.QtWidgets` |
| `desktop_pages/strategy_tabs.py` | `desktop_pages/strategy_tabs.py:3` → `PySide6.QtCore`；`desktop_pages/strategy_tabs.py:4` → `PySide6.QtWidgets` |
| `desktop_pages/views.py` | `desktop_pages/views.py:8` → `PySide6.QtCore` |
| `desktop_pages/wf_wizard.py` | `desktop_pages/wf_wizard.py:3` → `PySide6.QtCore`；`desktop_pages/wf_wizard.py:4` → `PySide6.QtGui`；`desktop_pages/wf_wizard.py:5` → `PySide6.QtWidgets` |
| `desktop_pages/widgets.py` | `desktop_pages/widgets.py:4` → `PySide6.QtCore`；`desktop_pages/widgets.py:7` → `PySide6.QtWidgets` |
| `desktop_privacy.py` | `desktop_privacy.py:5` → `PySide6.QtCore`；`desktop_privacy.py:6` → `PySide6.QtWidgets` |
| `desktop_research_runtime.py` | `desktop_research_runtime.py:9` → `PySide6.QtCore`；`desktop_research_runtime.py:10` → `PySide6.QtGui` |
| `desktop_theme.py` | `desktop_theme.py:5` → `PySide6.QtCore`；`desktop_theme.py:6` → `PySide6.QtGui`；`desktop_theme.py:7` → `PySide6.QtWidgets` |
| `desktop_timeinput.py` | `desktop_timeinput.py:10` → `PySide6.QtCore`；`desktop_timeinput.py:11` → `PySide6.QtWidgets` |
| `desktop_trading/broker_panel.py` | `desktop_trading/broker_panel.py:3` → `PySide6.QtCore`；`desktop_trading/broker_panel.py:4` → `PySide6.QtWidgets` |
| `desktop_trading/dashboard.py` | `desktop_trading/dashboard.py:7` → `PySide6.QtCore`；`desktop_trading/dashboard.py:8` → `PySide6.QtWidgets` |
| `desktop_trading/market_watch.py` | `desktop_trading/market_watch.py:9` → `PySide6.QtCore`；`desktop_trading/market_watch.py:10` → `PySide6.QtGui`；`desktop_trading/market_watch.py:11` → `PySide6.QtWidgets` |
| `desktop_trading/research_panel.py` | `desktop_trading/research_panel.py:3` → `PySide6.QtCore`；`desktop_trading/research_panel.py:4` → `PySide6.QtWidgets` |
| `desktop_trading/widgets.py` | `desktop_trading/widgets.py:3` → `PySide6.QtCore`；`desktop_trading/widgets.py:4` → `PySide6.QtWidgets` |
| `desktop_trading/window.py` | `desktop_trading/window.py:6` → `PySide6.QtCore`；`desktop_trading/window.py:7` → `PySide6.QtGui`；`desktop_trading/window.py:8` → `PySide6.QtWidgets` |
| `desktop_trading/wizard.py` | `desktop_trading/wizard.py:6` → `PySide6.QtCore`；`desktop_trading/wizard.py:8` → `PySide6.QtWidgets` |
| `desktop_trading/workspaces.py` | `desktop_trading/workspaces.py:4` → `PySide6.QtCore`；`desktop_trading/workspaces.py:5` → `PySide6.QtWidgets` |
| `desktop_ui.py` | `desktop_ui.py:1411` → `PySide6.QtCore`；`desktop_ui.py:1412` → `PySide6.QtGui`；`desktop_ui.py:1413` → `PySide6.QtWidgets` |
| `desktop_ui_polish.py` | `desktop_ui_polish.py:4` → `PySide6.QtCore`；`desktop_ui_polish.py:5` → `PySide6.QtWidgets` |
| `docs/script samples/strategy_sample.py` | `docs/script samples/strategy_sample.py:2` → `pandas` |
| `tools/generate_significance_goldens.py` | `tools/generate_significance_goldens.py:7` → `scipy` |
| `tools/generate_welch_goldens.py` | `tools/generate_welch_goldens.py:6` → `scipy` |
| `tools/research_app.py` | `tools/research_app.py:12` → `streamlit` |
| `tools/trading_load_probe.py` | `tools/trading_load_probe.py:25` → `PySide6.QtCore`；`tools/trading_load_probe.py:26` → `PySide6.QtTest`；`tools/trading_load_probe.py:27` → `PySide6.QtWidgets` |
| `tools/ui_theme_diff.py` | `tools/ui_theme_diff.py:11` → `PySide6.QtGui` |

### 4.4 明確排除的「呼叫期」動作

- `desktop.py:198`、`trading_runtime.py:65` 的 `QApplication(...)` 都在啟動函式內，**未發現本範圍模組於普通 import 時直接建立 QApplication**。工具的 `tools/lm1_slice1_probe.py:31`、`tools/trading_load_probe.py:222`、`tools/ui_readability_audit.py:131`、`tools/ui_redesign_preview.py:181`、`tools/ui_snapshot.py:219` 也都在函式／方法內。
- `quantlab/trading/adapters/shioaji/sdk_loader.py:16` 的 `import shioaji` 只在 `load_pinned_sdk()` 內；`desktop_chatgpt_auth.py:246` 的 `import jwt` 也在驗證函式內。本次沒有發現正常產品模組 import 會自動載入這兩個 SDK；第 4.1 的明確 frozen probe 是不同條件。
- `quantlab/backtest.py:370`、`quantlab/research.py:824`、`desktop_chatgpt_provider.py:441` 的來源檔雜湊讀取在執行／provenance 函式內，不誤列為 eager IO，但搬檔仍會破壞其路徑與身份契約。
- `quantlab/taifex_expiries.py:10` 只建立資料路徑，讀檔在 `quantlab/taifex_expiries.py:64` 的 `load_expiries()`；`Path(...)` 本身不是讀檔證據。`Path.resolve()` 等路徑正規化可能查詢檔案系統 metadata，與上述讀寫內容／建立應用程式分開理解。

## 5 G3 來源與歷史 producer 身份

擁有者已於 2026-10-29 明確批准本次重構搬移及拆分八個 G3 檔，前提是產品行為不變、QA 逐檔複核，並同步更新 CONTRIBUTING 鎖定清單。舊控制者的「全部保持原路徑與 bytes」裁定不再適用；A 不修改產品模組，B 只機械搬移與更新 import，D/E 依責任拆分。

- 目前八個 G3：`quantlab/research.py`、`quantlab/provider.py`、`quantlab/core.py`、`quantlab/strategies.py`、`quantlab/backtest.py`、`quantlab/data.py`、`quantlab/assistant/adapters/chatgpt/auth.py`、`quantlab/assistant/adapters/chatgpt/provider.py`。後兩檔由根目錄的 `desktop_chatgpt_auth.py`／`desktop_chatgpt_provider.py` 於 B 搬入；dependency manifest 同步到該 adapter 目錄。歷史 producer 的舊檔名 hash keys 保留作為身份，不代表檔案仍在根目錄。
- saved_candidate_pool 的歷史 producer profile 字面值原始 bytes、每個歷史 digest 與其安全判定逐位元保留，拆出資料模組時加原始 bytes 比對測試。不得重寫舊 profile 或讓新來源假冒歷史 producer；新來源用明確的新身份，舊結果仍以原 profile 驗證。
- `packaging/markauto.spec:22`、`packaging/markauto.spec:23` 將 auth/provider 來源資料複製到 `quantlab/assistant/adapters/chatgpt`（B 前目的地為 `.`）；同檔第 24 行將 dependency manifest 放在相同目錄。engine 來源仍複製到 `quantlab`。這些資料檔是執行期來源 SHA-256/provenance 驗證的必要輸入：`quantlab/backtest.py:370` 讀取 core/data/strategies/backtest 原始 bytes 並計算 SHA-256，第 371 行將 source_hashes 寫入 result manifest；`quantlab/research.py:824`、`quantlab/research.py:825` 對 research/provider/core/strategies/backtest 的 UTF-8 文字計算 engine source identity。B 同步資料目的地、來源查找與測試路徑；不能只更新 import 或刪掉驗證。D 拆分後完整來源集合仍需被驗證。
- quantlab/research.py 保留該模組名稱，新的研究責任使用 quantlab/research_core/，避免同名檔案與套件衝突。E 按第 10 節抽取 domain、port 與 adapter；既有檔若保留須有實際的流程責任，不能成為 re-export shim。

## 6 PR 順序與相依關係

**A -> B -> {C, D} -> E，恰好五個重構 PR。** 所有既有檔案的整檔搬移在 B 完成；C、D、E 是責任抽取與內容修改，不能再混入整檔重新命名。研究檔的 R0 目標表示 E 抽取責任的新落點，原始模組的剩餘實際責任可留原址；不為目錄整齊全面搬家。

| PR | 前置與可平行性 | 內容與界線 |
|---|---|---|
| A | 無 | 規格、完整 R0、R1、固定 92 筆原始違規身份、固定搬移映射與防新增測試、CI。不改產品模組。 |
| B | A | 102 個桌面來源整檔搬移；腳本批次更新 import、patch、registrar、套件與打包來源。auth/provider、market layout 歸 infrastructure；其餘依第 2 節，仍混有顯示依賴的 worker 先留 desktop_app。只改路徑，不改產品行為。 |
| C | B；與 D 在獨立 worktree 平行 | strings、shell/main window、forms、market、charts、idea UI 責任拆分；字串保留單一真正查詢入口。 |
| D | B；與 C 平行 | desktop_runtime、ChatGPT UI/control/auth/provider、saved candidate pool、worker 的核心責任拆分；用 ports 和 composition 接線，歷史 profile bytes 不變。 |
| E | C、D 合併 | R4 共用元件、R0 研究違規與過大檔的責任抽取；R5 死碼與過度防禦清理、刪 archives、更新架構與貢獻文件。E 不再拆成其他 PR。 |

B 的唯一 R0 落點修正：desktop_pages/__init__.py 搬至 desktop_app/shell/pages.py；shell/__init__.py 必須為空 metadata，保留 worker guard 先於 Qt 載入。其餘 101 對映以原始 A fixture 逐項比對，102 來源與 92 債務身份不變。

smoke 使用 desktop_app/smoke/，避免本機 packaging/ namespace 被已安裝 PyPI packaging 套件遮蔽。仍有 UI import 的 application worker 先純搬到 desktop_app/features/*/worker.py，D 再抽取核心責任；不在 B 引入 quantlab 反向依賴 UI。上述差異均是有證據的落點修正。

每個 PR 都需 upstream impact，揭露 HIGH/CRITICAL，commit 前完整 detect_changes；以腳本同步 import/patch/registrar。開發中跑相關群組，送 PR 前全測試與打包 smoke；CI 全綠、獨立 QA 後合併。擁有者已批准本機全測試的唯一例外：與最新 main 完全相同且僅由 symlink 權限造成的失敗，CI 各群仍須全綠。不得把檔案鎖、逾時、其他失敗列為例外。

### 6.1 R1 分層閘門與既有違規基線

- python tools/check_layers.py 掃描所有 tracked Python，排除 tests/、archives/；未分層、遺失、語法錯誤、新違規與 stale allowlist 都失敗。既有交易與品質閘門保持獨立。
- tools/layer_map.json 決定來源實際層，ports 只開放 application 契約。
- tools/layer_allowlist.json 初始 92 筆，對應 145 個匯入位置，固定原始 (path, target module, rule)；各筆理由保留。tests/test_layer_gate.py 原始 BASELINE 不重生。
- tools/layer_relocations.json 是本次 B 的固定一對一整檔映射，測試固定其 SHA-256。搬移後的 finding 只還原該來源與目標的 R0 身份；不准新增來源、目標或規則，原檔與新檔同時存在直接失敗，無法共用一筆豁免。allowlist 本身不因搬檔新增或重寫身份。
- CI 明確使用 --baseline-ref HEAD^，與 PR merge 的第一個 parent（main）或主線上一版比較，拒絕把已移除的舊債加回。最初主線尚無此閘門時，固定 92 筆測試仍限制首次基線。
- 測試保留所有 forbidden edges、ports、相對/別名/條件/局部 import、未分層、CLI 注入、stale、fake 新增與同數替換負測試；新增搬移身份不變、不能擴張/換目標、重複來源、已刪除債務不能恢復的負測試。CI 與完整 discovery 均包含本模組。

## 7 重複程式碼與共用候選

依規格 4.2，計算的是相同責任的出現處，不以三個呼叫或三個相似名稱湊數。`extract` 至少有三處；只有兩處的候選記為 `tolerate`，E 不為它新增抽象。既有共用元件可在 B 純搬移；下表的新合併工作全部由 **E** 擁有。C/D 先拆責任，E 再合併重複，不能把這些內容修改塞進 B。

GitNexus 先查詢 table/row/form/chart/async/provider 流程，再讀表列來源；例如圖中 `MarketWatchWidget.load_series` 的 completion callback 與 `MaintenancePanel.check_payloads -> AsyncStatus.set_state` 是不同工作流程，共用範圍只能是顯示，不是工作生命週期。

| 候選／判定 | 出現位置與相同責任 | 最低共同層／建議落點及合併界線 | PR |
|---|---|---|---|
| 表格填列與欄寬／`extract`（3 處） | `desktop_forms.py:1009` 的 `ResultTable.set_rows`；`desktop_pages/result_widgets.py:157` 的可排序填列；`desktop_forms.py:1240` 的 fills tooltip／欄寬處理 | `desktop_app/components/tables.py`：列到 item、header、欄寬上限與 tooltip 的呈現機制。不同欄位 schema、排序鍵、隱私遮罩、UTC/Taipei 顯示仍由各 rows adapter 提供；不把 financial/raw role 或缺值語意丟掉。 | E |
| row 的金額／缺值格式化／`extract`（3 處） | `desktop_forms.py:1090` 的 `_report_number`；`desktop_presentation.py:69` 的 `display_number`；`desktop_pages/result_widgets.py:69` 的 `shown` | `desktop_app/components/formatting.py`：共用顯示數值解析與格式策略；保留 missing、undefined、zero、diagnostics_required 的差異，保留報告精度與百分比／金額分支。只投影，不把四捨五入結果寫回研究資料。 | E |
| 表單欄位／`extract`（3 處） | `desktop_forms.py:125` 的 label、buddy、accessibleName；`desktop_pages/data.py:150` 的檔案欄位；`desktop_market.py:101` 的 `_named`（用於 `desktop_market.py:804` 的月份欄位） | `desktop_app/components/fields.py`：命名、可及性、label/buddy 與欄位容器。日期／Decimal／選項驗證留給相應輸入 adapter；不以一個萬用表單取代各功能的明確 payload。 | E |
| 驗證提示顯示／`extract`（3 處） | `desktop_ui.py:1662` 的 `form_feedback`；`desktop_pages/error_guidance.py:54` 的 `run_inline`；`desktop_market.py:1000` 的 `accept_import` 錯誤 label | `desktop_app/components/validation_feedback.py`：固定錯誤碼到 label／下一步的呈現。各入口的驗證與 confirm 保留；不把 exception 原文、路徑或憑證傳給共用 renderer。 | E |
| 圖表 widget／`tolerate`（2 個 candlestick host，已共用實作） | `desktop_market.py:1160` 的 dashboard chart；`desktop_chart_popout.py:56` 的 popout chart | 既有 `CandlestickChart` 到 `desktop_app/components/charts.py`，C 的內部拆分見第 10 節。兩處都已用同一 class，不再抽 ChartFactory／基底階層；`desktop_pages/compare_equity.py:94` 是 equity overlay，不能冒充第三個 candlestick 實作。 | E（保留既有共用，無新增抽取） |
| 非同步狀態顯示／`extract`（3 處） | `desktop_pages/async_status.py:35` 的 loading/empty/error/stale；`desktop_market.py:271` 的 loading 標籤；`desktop_pages/idea_research.py:544` 的工作結果標籤 | `desktop_app/components/async_status.py`：狀態文字、錯誤碼與 action 可見性。各 presenter 把自己的狀態映射到顯示值；`desktop_pages/job_progress.py:38` 的取消防重入、worker deadline、unknown 不重試等仍由原 owner 控制。 | E |
| 外部行情服務 port／`tolerate`（2 個官方日資料來源） | `quantlab/market_providers.py:146` 的 TWSE parser；`quantlab/market_providers.py:202` 的 TAIFEX parser；共用 transport 已在 `quantlab/market_providers.py:504` 注入 | 若第三種同契約 transport 出現，純 `str -> bytes` 契約候選落點為 `quantlab/shared/http_types.py`（只依賴標準函式庫）；本輪保留注入點，不新增通用 HTTP 基底類。行情 `MarketSeries` 等業務型別的 port 應由 `quantlab/research_core/ports/` 擁有，不能放進 shared 後反向 import domain。ChatGPT G3 與 v2 broker 契約不是第三個相同 port，不能為共用而改它們。 | E — DONE (T5-E4): `MarketDataProvider(Protocol)` in `quantlab/research_core/ports/market_data.py`; `create_market_provider(config)` in `desktop_app/research_bootstrap.py`; transport/consent checks unchanged. |
| aware timestamp 轉換／`extract`（3 處） | `desktop_forms.py:1231` 的 ISO/Z 解析；`desktop_pages/result_widgets.py:61` 的 ISO/Z 解析；`quantlab/market_history.py:66` 的 session ISO/Z 解析 | `quantlab/shared/time.py`：純 aware ISO 解析／UTC 正規化，不依賴 UI 或 domain。各入口仍保留自己的長度、timezone、錯誤型別檢查；UTC 與 Taipei 的最後格式化留在 presentation。不得把 naive timestamp 默認成任何時區。 | E |

不同 JSON 設定不視為可直接合併：`quantlab/market_history.py:55` 使用 `ensure_ascii=False, allow_nan=False`，`quantlab/chart_drawings.py:103` 的 Unicode 預設不同，`quantlab/market_providers.py:472` 的 cache 編碼設定也不同。它們會影響 bytes／digest，不能只因都呼叫 `json.dumps` 就共用同一預設；G3 的 canonical/hash 更不在抽取範圍。

### 7.1 PR E outcome (T5-E1)

Content-only extraction against main `909fc49`; no files renamed. Counts below are static production call expressions, excluding tests and migration scripts. Caller-specific schemas, ordering, raw/financial roles, privacy, timestamp display zones, precision, validation and lifecycle remain with their existing owners. `tools/refactor/e_components.py` reproduces all mechanical caller/import edits.

| Section 7 candidate | Outcome | Final owner and production call sites / boundary |
|---|---|---|
| Table fill / widths | merged | `desktop_app/components/tables.py`: `fill_table` has 3 callers (`components/forms.py`, `components/result_tables.py`, `components/result_widgets.py` under `desktop_app/`); `resize_columns` has 3 (`components/result_tables.py`, `components/result_widgets.py`, `features/backtest/summary.py`). Fills reuse ResultTable filling. Header schemas and exact tooltip/raw-role construction remain in the adapters; the shared fill mechanism installs their items unchanged. |
| Row amount / missing-value formatting | merged | `desktop_app/components/formatting.py:finite_decimal` unifies bounded finite parsing used by `display_number`, `features/backtest/summary.py:_report_number`, and `components/result_widgets.py` display/sort adapters (3 responsibility owners; 8 call expressions). Missing/undefined/zero/diagnostics_required, report type admission, units, percent and precision remain unchanged in callers. |
| Form fields | merged | `desktop_app/components/fields.py:named_field`: base `components/forms.py`, `features/data/data.py`, and market `history_dialog.py`, `dashboard.py`, `layout.py`, `indicator_controls.py` (6 caller modules; 36 call expressions). Data file fields retain their unnamed object identity; date/Decimal/choice validation stays local. |
| Validation feedback | merged | `desktop_app/components/validation_feedback.py`: catalogue and next-step text copied verbatim from `components/error_guidance.py`; `show_feedback` has 4 call sites across 3 modules (`shell/window.py:form_feedback`, `components/error_guidance.py:run_inline`, `features/market/history_dialog.py:add_session` and `accept_import`). Privacy masking precedes rendering, and only the existing inline caller adds guidance/accessibility text. Exception classification, confirmation and highlight timers stay local. |
| Chart widget | tolerated | Already merged in `desktop_app/components/charts.py:CandlestickChart`, used by `features/market/layout.py` and `features/market/chart_popout.py` (2 hosts). Equity overlay is a distinct responsibility; no new chart abstraction. |
| Async status | already merged | `desktop_app/components/async_status.py:AsyncStatus` has 4 construction sites: `features/backtest/backtest.py`, `features/settings/log_table.py`, `features/settings/maintenance.py`, `shell/onboarding.py`. Market `watchlist_presenter.py:set_loading` controls refresh-button state/text; strategy job state is already delegated to its presenter and shared job components. Their distinct text/lifecycle remains local, with no new generic state machine. |
| External market service port | implemented (T5-E4) | `quantlab/research_core/ports/market_data.py:MarketDataProvider` is the Protocol port; `desktop_app/research_bootstrap.py:create_market_provider(config)` selects from the dict registry, backed by `quantlab/market_providers.py`. Existing transport and consent checks remain unchanged; ChatGPT/broker contracts remain distinct. |
| Aware ISO timestamp conversion | merged | `quantlab/shared/time.py:aware_iso_utc` has 3 callers: `desktop_app/features/backtest/summary.py`, `desktop_app/components/result_widgets.py`, `quantlab/research_core/domain/market_sessions.py`. String ISO/Z parsing normalizes to UTC and rejects naive input. Each caller keeps its previous length/timezone checks, exception handling and final UTC/Taipei formatting. |
| JSON encoding / canonicalization boundary | tolerated | `quantlab/research_core/domain/market_sessions.py`, `quantlab/research_core/adapters/market_history.py`, `quantlab/chart_drawings.py`, `quantlab/market_providers.py` retain distinct Unicode/allow_nan/cache byte policies. G3 canonical/hash code untouched. |

Existing tests changed only by mechanical imports: `tests/test_accessibility_walk.py`, `tests/test_error_guidance_u7.py`, `tests/test_strict_json_a3.py`; reasons are recorded under slice `T5-E1` in `.tmp-layered/test-edit-reasons.json`. No assertions changed. The requested prohibition on GitNexus/unittest/commits supersedes the older common workflow for this round; controller owns full tests, packaging, CI and commits.

## 8 死碼候選

本節列「圖上沒有直接呼叫」的候選與實際處置，不將它當成可刪清單。查詢綁定 目前儲存庫工作樹（使用者絕對路徑省略），索引 commit／來源基線交叉確認同第 1 節。以 GitNexus `context` 與 upstream `impact` 核對，CLI 重現例：
本節列「圖上沒有直接呼叫」的候選與實際處置，不將它當成可刪清單。查詢綁定 `<local-user-home>/Desktop/Mark auto`，索引 commit／來源基線交叉確認同第 1 節。以 GitNexus `context` 與 upstream `impact` 核對，CLI 重現例：

```powershell
node .gitnexus/run.cjs context _training_status --repo .
node .gitnexus/run.cjs impact _training_status --direction upstream --repo .
```

其餘使用相同索引的 MCP context/impact（同名時指定 `file_path`）。下表的 `UNKNOWN / 0 / 0` 分別是 risk、direct callers、affected processes，**不是 LOW**。`_WorkerBindings` 雖沒有建構呼叫，impact 仍辨識到模組 import；也不能算未使用。

文字確認方法：`git ls-files -z` 取得**所有受追蹤檔案，不限 `.py`**，分批作為 `rg -n -- <pattern> <files...>` 的明確引數；搜尋完整 symbol、模組名／路徑、別名與登錄點，涵蓋 tests（含 fixtures）、packaging（含 spec）、tools、`.github`、`pyproject.toml`、文件、字串式 import 與 `mock.patch`。因此不依賴 rg 的 ignore 規則，也不會漏掉同檔中的 callback 引用。起初對整個工作目錄遞迴搜尋碰到無法讀取的未追蹤 `tmp*` 目錄，已改用上述受追蹤全集重跑，所有批次只有 rg exit 0（命中）或 1（未命中），沒有搜尋錯誤。參考計數排除定義本身；本報告新寫入的名稱不拿來證明程式仍被使用。

| 候選與定義證據 | GitNexus 結果 | text-search 確認與裁定 | E 處置 |
|---|---|---|---|
| `_order`，`quantlab/chart_data.py:47` | context incoming 空；UNKNOWN / 0 / 0 | **kept (reason: sorting callback)**。`quantlab/chart_data.py:171`、`quantlab/chart_data.py:172`、`quantlab/chart_data.py:186` 均以 `key=_order` 傳入 sorted。 | 保留；不是直接 call expression 仍會執行。 |
| `_training_packet`，`quantlab/research_analysis.py:80` | context incoming 空；UNKNOWN / 0 / 0 | **kept (reason: bounded worker target)**。`quantlab/research_analysis.py:193` 傳給 `_run_bounded`，不是未使用的資料轉換。 | 保留訓練資料邊界與 worker timeout。 |
| `_training_status`，`quantlab/agent_tools.py:115` | CLI context incoming 空；UNKNOWN / 0 / 0 | **kept (reason: registry handler)**。`quantlab/agent_tools.py:139` 登錄 handler；`tests/test_agent_skills_d7.py:96`、`tests/test_agent_skills_d7.py:97` 也注入它；字串 tool name 在 `quantlab/agent_tools.py:126`。 | 保留登錄與呼叫契約。 |
| `_worker_gui_unavailable`，`desktop_ui.py:1405` | context incoming 空；UNKNOWN / 0 / 0 | **kept (reason: worker-only alias target)**。`desktop_ui.py:1409` 指派給 `result_snapshot_lines`；這是禁止 worker 使用 GUI 的失敗路徑。 | 保留到 C 的 worker/UI 分離完成，不能依零 callers 先刪。 |
| `_WorkerBindings`，`desktop_ui.py:1398` | 無直接建構 call；impact MEDIUM，direct 7、總影響 24、processes 0，主要為模組 imports | **kept (reason: conditional base alias)**。`desktop_ui.py:1408` 指派 `SharedStateBindings`；之後 `desktop_ui.py:1497` 用在 MainWindow 的繼承關係。import 影響含 desktop launcher、research runtime、diagnostic tools，非七個直接 constructor 呼叫。 | 隨 C 分離 worker import；目前保留。 |
| `local_time`，`quantlab/backup_inspection.py:76` | 指定檔案的 impact：UNKNOWN / 0 / 0 | **kept (reason: injected default)**。`desktop_pages/backup_inspection.py:8` 匯入、`desktop_pages/backup_inspection.py:13` 作為 `format_time` 預設值；`desktop_market.py:917` 的同名區域函式另計，不混用。 | 保留 locale/time 邊界。 |
| `WorkspacePanel.dragEnterEvent`，`desktop_market_workspace.py:122` | UNKNOWN / 0 / 0 | **kept (reason: Qt virtual event)**。完整名稱搜尋只有定義（0 個 Python 文字呼叫），但它是 QWidget override，與 `desktop_market_workspace.py:126` 的 dropEvent 配對；Qt 事件分派不需 Python call site。 | 保留，不能僅以 text-search 0 refs 判死。 |
| `StrategyConfig.add_realtime_features`，`docs/script samples/strategy_sample.py:139` | context 僅 has_method；UNKNOWN / 0 / 0 | **kept (reason: documentation example)**。全集搜尋除定義外 0 refs；屬已標示不可直接執行的示例，文件讀者是其用途，非產品擴充點。 | 不假稱有產品 callers；本輪不刪個別示例方法。 |
| `StrategyConfig.selectStocks`，`docs/script samples/strategy_sample.py:167` | context 僅 has_method；UNKNOWN / 0 / 0 | **kept (reason: documentation example)**。全集搜尋除定義外 0 refs；同上，不為刪死碼破壞示例敘述。 | 與整份範例文件一起維護。 |
| 模組 `docs/script samples/strategy_sample.py:1` | File context incoming 空；UNKNOWN / 0 / 0 | **kept (reason: referenced documentation artifact)**。模組路徑搜尋命中 `docs/analysis/01_PROJECT_ARCHITECTURE.md` 的示例表及 `02_EXISTING_FEATURES.md`；沒有產品入口不等於文件無用。 | 保留 tooling 歸屬，不納入產品 import。 |

以上 **10 個候選全部 kept**；本次沒有足以列為 **confirmed dead (text-search: 0 refs)** 的產品符號。這是逐項反證後的結果，不是宣稱全 repo 沒有死碼。E 的 archives 刪除是第 6 節已指定的範圍，與這些 callback、範例的存廢分開；真正刪除前仍需重新確認當時圖與文字參照。

### 8.1 PR E outcome

All ten section-8 candidates remain **kept**; no dead-code candidate was removed in E.
Final owners: `_order` — `quantlab/chart_data.py`; `_training_packet` —
`quantlab/research_analysis.py`; `_training_status` — `quantlab/agent_tools.py`;
`local_time` — `quantlab/backup_inspection.py`; `WorkspacePanel.dragEnterEvent` —
`desktop_app/features/market/workspace.py`; the two StrategyConfig example methods and
example module — `docs/script samples/strategy_sample.py` (non-runnable historical
example, intentionally excluded from the product legacy-import ban).
The old `_worker_gui_unavailable` and `_WorkerBindings` symbols were already absent
at E's starting head after C's worker/UI separation. E removes nothing for them;
the retained worker boundary lives in `quantlab/research_core/adapters/job_worker.py`,
and the UI binding owner is `desktop_app/shell/bindings.py`.

## 9 過度防禦程式碼

依規格 4.3，以下是 **E 的內容清理清單**。需要先形成明確內部型別／presenter 邊界的項目已寫出前置條件；不能在 R0 或搬檔 PR 順手刪除，也不能把「內部呼叫」當成可以刪除反序列化驗證的理由。

| 類別／證據 | 問題與 removal note | owner |
|---|---|---|
| 重複內部條件：`desktop_pages/result_widgets.py:74` | `shown` 在 `desktop_pages/result_widgets.py:72` 已對 None return，ID/hash 分支又判 `value is not None`。刪除第二個 None 條件，保留前面的 MISSING／None／零值區分及外部數值檢查。 | E |
| 掩蓋固定內部型別：`desktop_ui.py:175`、`desktop_ui.py:323`、`desktop_ui.py:505` | `getattr(paths, 'bootstrap', None)` 把缺少 AppPaths 欄位當成合法 None。`quantlab/desktop_runtime.py:229` 已宣告 AppPaths，`quantlab/desktop_runtime.py:231` 明確有 Optional bootstrap。C/D 固定內部參數為 AppPaths 後改為 `paths.bootstrap or paths.root`；保留 bootstrap 為 None 的合法語意與所有 credential path 檢查。 | E |
| 已建立狀態的 getattr fallback：`desktop_charts.py:583` | `_marker_index` 在 `desktop_charts.py:322` 的 series layer reset 建立，正常 paint 先經 set_series。C 在 constructor 也明確初始化後，改直接取欄位，刪除吞掉初始化錯誤的 `{}` fallback；`desktop_charts.py:436` 同步處理。 | E |
| 理論型別錯誤的兜底：`desktop_market.py:428` | `_render_chart` 把 aggregate 的 ValueError 與 TypeError 都當成行情壞資料並清空圖。C 先把來源／timeframe 驗證固定在 adapter/presenter 邊界後，只處理契約內的資料錯誤，移除遮掩內部錯誤的 TypeError catch；保留真實資料失敗的錯誤顯示。未完成該邊界前不刪整個 try/except。 | E |
| 未讀取的內部參數／default：`desktop_ui.py:450` | `_prepare_paper_operation` 的 `paths`、`emit=None`、`descendants_stopped=False` 在函式體未被讀取。現有呼叫如 `desktop_ui.py:946`、`desktop_ui.py:953`、`desktop_ui.py:1044` 也不提供這兩個 keyword。刪除這三個參數並同步私有 helper 的呼叫；不可刪 dispatcher／recovery 真正使用的同名參數，不動 policy 驗證。 | E |
| 未讀取的繪圖參數：`desktop_charts.py:565` | `_prepare_chart_geometry` 不使用 painter `p`；真正繪字走 `text` callback。GitNexus context 指到 `desktop_charts.py:540` 的 paintEvent 呼叫，全集 rg 也只有這兩處。移除 `p` 參數及該實參，保留 font metrics、geometry 與 callback，避免假裝 helper 擁有 painter。 | E |
| 未使用的 extension／Optional 候選，**kept**：`desktop_pages/async_status.py:35` | `exception=None` 沒有被讀取，但 `tests/test_async_status_c4.py:85`、`tests/test_async_status_c4.py:91`、`tests/test_error_guidance_u7.py:178` 刻意傳敏感例外證明不外洩。因此不能當「零使用的擴充點」刪除；保留丟棄原始例外的契約，不增加格式化 exception 的功能。 | E（保留） |
| 無實作的 extension 候選，**kept**：`quantlab/paper.py:434` | `_fault(point)` 的空實作是交易 journal 故障注入 seam，不是未使用抽象；它與 commit 邊界的測試一起保留。也不以少寫幾行為理由移除 `desktop_forms.py:1214` 的多型 `set_rows(..., columns=None)` 參數或 Qt callback 必須接受的 event 參數。 | E（保留） |

**明確排除的刻意安全邊界：** 使用者輸入（如 `desktop_forms.py:65`）、外部 API 回應（如 `quantlab/market_providers.py:325`）、讀檔／反序列化（如 `quantlab/market_history.py:265`、`quantlab/saved_candidate_pool.py:1198`）、IPC（如 `quantlab/desktop_runtime.py:1623`）的檢查均保留。Shioaji 的單一受限 lazy loader、禁止 pickle/eval／動態執行、真實下單停用、憑證／TLS 防護不列入清理。`tools/check_trading_architecture.py:116` 與 `tools/quality_gate.py:129` 所在安全掃描不放寬。

另外保留 OOS／holdout 隔離、不可逆預算、deadline／timeout、取消後未知結果的 fail-closed 行為、來源 SHA-256／producer profile、路徑 reparse/symlink 與 WAL／restore／process-tree 證據。重複驗證若跨越了 IPC、磁碟或不可信 payload，仍是兩個邊界；不能拿本節的內部型別清理去刪除它。G3 八檔須遵循第 5 節逐檔 QA；frozen profiles 的 bytes 不受本節 removal note 授權。

### 9.1 PR E outcome

| Inventory item | Outcome | Final path and reason |
|---|---|---|
| shown duplicate None test | removed | `desktop_app/components/result_widgets.py`: only the second condition removed; MISSING/None/zero and numeric checks retained. |
| AppPaths bootstrap fallback | removed | `quantlab/research_core/application/ui_operations/idea.py`, `quantlab/research_core/application/ui_operations/assistant.py`, `quantlab/research_core/application/analysis_operations.py`: former desktop_ui operation owners now read `paths.bootstrap or paths.root`; actual worker input is AppPaths, constructed in `quantlab/research_core/adapters/job_worker.py`. Credential/path checks retained. Unlisted uses stay untouched, including assistant/recovery and the SettingsPage workspace bootstrap fallback (`getattr(paths, 'bootstrap', None) or paths.root`) behind its storage port. |
| marker-index fallback | removed | `desktop_app/components/charts.py` and `desktop_app/components/chart_geometry.py`: constructor already initializes the index before any paint; both reads now access the field. |
| market TypeError catch | precondition not met | `desktop_app/features/market/chart_presenter.py`: aggregation still validates source and timeframe itself; no complete presenter/adapter admission contract exists. Keep ValueError/TypeError handling and invalid-data display. |
| prepare-paper unused parameters | removed | `quantlab/research_core/application/paper_operations.py`: remove paths, emit and descendants_stopped only from the private helper; all eight private call sites updated; dispatcher/recovery signatures and policy validation retained. |
| geometry painter parameter | removed | `desktop_app/components/chart_geometry.py` and private call in `desktop_app/components/charts.py`: font metrics, geometry and text callback retained. |
| async exception parameter | kept | `desktop_app/components/async_status.py`: sensitive exception discard contract unchanged. |
| fault injection / polymorphic / Qt arguments | kept | `quantlab/paper.py`, `desktop_app/components/result_tables.py` and Qt overrides: fault seam, set_rows columns argument and event signatures unchanged. |
| Explicit safety boundaries and following paragraph | kept | User/API/file/serialization/IPC checks, Shioaji loader, pickle/eval/dynamic-execution bans, live/credential/TLS guards, OOS/holdout isolation, irreversible budgets, deadline/timeout, unknown-result fail-closed, producer profiles, reparse/symlink/WAL/restore/process evidence unchanged. |

No GitNexus or unittest execution in E2, per owner instruction. Mechanical private
calls/import-reference edits are reproducible with `tools/refactor/cleanup_e2.py`.
The archive is retired from the tracked tree. The obsolete quality-gate missing-file exception is removed in T5-E9.
Tests read fixed historical blobs at main `909fc49`; no security assertion is dropped.

## 10 大於 600 行的責任拆分方案

以 `git ls-files -z '*.py'` 為全集，排除 `tests/`、`archives/` 前綴，逐檔 `Path(path).read_bytes().count(b'\n')`，等同 `wc -l` 的 LF 計數（不以 `splitlines()` 計數）。結果 **實測 21 檔，下面列出 21 檔，measured count = listed count = 21**；每個行數都與題定基線及第 2 節相同。

第 2 節的桌面來源目標是 B 整檔搬移落點；研究目標則是 D/E 的責任抽取落點。本節是內容拆分的最終模組。B 只搬既有檔案，C/D/E 從搬好的本體抽出新模組與責任；不留下舊路徑 re-export shim。每個新模組以 ≤400 行、每類別 ≤300 行為目標，依責任而非等分切割；歷史 producer profile bytes 必須保留，G3 依第 5 節已授權拆分。所有 anchors 都指目前基線的原檔行號。

| 原檔 | LF 行數 | owner | 責任 → 目標模組（基線證據） |
|---|---:|---|---|
| `desktop_strings.py` | 4316 | C | 查詢入口／locale fallback → `desktop_app/strings/catalog.py`（`desktop_strings.py:1755`）；按 key 第一段拆 catalog dictionaries → `desktop_app/strings/assistant.py`（`desktop_strings.py:12`）、`desktop_app/strings/market.py`（`desktop_strings.py:93`）及其他同名功能檔，所有後置 `ZH_TW.update` 保持覆蓋順序（`desktop_strings.py:1701`）；歷史文字 key aliases → `desktop_app/strings/aliases.py` 再依前綴分資料檔（`desktop_strings.py:2992`）；worker stage 錯誤顯示 → `desktop_app/components/job_messages.py`（`desktop_strings.py:1726`）。catalog 保留單一真正查詢實作，不是舊模組 shim。 |
| `quantlab/saved_candidate_pool.py` | 2063 | D；frozen-data 大小例外 | producer profile 字面值留原檔原位元（`quantlab/saved_candidate_pool.py:1010`、`quantlab/saved_candidate_pool.py:1098`）；保留真正的 admission 協調與 profile 選擇本體（`quantlab/saved_candidate_pool.py:1426`、`quantlab/saved_candidate_pool.py:1777`），不是整檔搬走後 re-export。bounded JSON／read-only campaign IO → `quantlab/research_core/adapters/saved_pool_source.py`（`quantlab/saved_candidate_pool.py:1198`、`quantlab/saved_candidate_pool.py:1374`）；snapshot／attempt／selection 驗證 → `quantlab/research_core/application/saved_pool_validation.py`、`saved_pool_attempts.py`（`quantlab/saved_candidate_pool.py:1543`、`quantlab/saved_candidate_pool.py:1871`、`quantlab/saved_candidate_pool.py:1967`），profile 作明確參數傳入，避免回 import 造成循環。凍結資料本身已超過 600 行，故原檔不承諾 ≤400；逐位元比對 profile 與既有 producer 身份。 |
| `desktop_ui.py` | 1902 | C（D 使用已協調契約） | 視窗／導航／掛載 → `desktop_app/shell/main_window.py`（`desktop_ui.py:1497`、`desktop_ui.py:1629`）；busy／poll／notification 投影 → `desktop_app/shell/job_presenter.py`（`desktop_ui.py:1687`、`desktop_ui.py:1715`）；分析／研究／paper handler 分別抽到 `quantlab/research_core/application/analysis_operations.py`、`research_operations.py`、`paper_operations.py`（`desktop_ui.py:489`、`desktop_ui.py:625`、`desktop_ui.py:938`），移除 UI 字串相依、只回錯誤碼／資料；provider/auth 的實體建立與 handler registry → `desktop_app/bootstrap.py`（`desktop_ui.py:121`、`desktop_ui.py:1284`）；分析顯示文字 → `desktop_app/features/analysis/presenter.py`（`desktop_ui.py:360`）。C 擁有此來源檔修改，D 不平行重寫同一組 handlers。 |
| `quantlab/desktop_runtime.py` | 1840 | D; E3 DONE | 原路徑留必要的 workspace／credential 本體（`quantlab/desktop_runtime.py:229`、`quantlab/desktop_runtime.py:438`），及 G3 auth 所引用的 write 工具；不把它們搬走再用 shim 補回。備份 archive／restore IO → `quantlab/research_core/adapters/workspace_backup.py`（`quantlab/desktop_runtime.py:626`）；process-tree／spawn／IPC → `quantlab/research_core/adapters/job_process.py`、`job_worker.py`（`quantlab/desktop_runtime.py:1057`、`quantlab/desktop_runtime.py:972`）；launch request 準備 → `quantlab/research_core/application/job_requests.py`（`quantlab/desktop_runtime.py:1325`、`quantlab/desktop_runtime.py:1376`、`quantlab/desktop_runtime.py:1444`）；JobManager 的實際 admission／生命週期協調留本體並只依賴 process/storage port（`quantlab/desktop_runtime.py:1219`、`quantlab/desktop_runtime.py:1573`）；registry 接線交 composition（`quantlab/desktop_runtime.py:74`、`quantlab/desktop_runtime.py:83`）。剩餘本體若仍超標，須附具體職責與進一步抽取方案；不得弱化 credential 邊界以湊行數。  PR E (R4 research-core layering) further-extraction plan for the current 860-line residue (all ranges below refer to current `quantlab/desktop_runtime.py`): workspace schema/marker IO (65-86, 109-154) and AppPaths/WorkspaceLocator discovery, bootstrap pointer and path admission (167-360) -> `quantlab/research_core/adapters/workspace_store.py`; SettingsStore version validation and persistence (363-380) -> `quantlab/research_core/adapters/settings_store.py`, with bounded JSON encoding/reading (58-62, 157-164) -> `quantlab/research_core/adapters/state_json.py` for workspace, settings and event-log consumers; runtime-safety checks: SQLite WAL admission (89-106) and RuntimeGuard startup/session-marker, clock discontinuity and reconciliation-required state (549-574) -> `quantlab/research_core/adapters/runtime_safety.py` (an adapter because it performs SQLite/filesystem IO); bounded redacted event-log rotation/validation (484-546) -> `quantlab/research_core/adapters/event_log.py`, with an injected fixed error-code catalog; JobManager admission, walk-forward ownership proof, deadlines, cancellation and quiescence/release orchestration (577-860) -> `quantlab/research_core/application/job_manager.py`, using the existing `ports/jobs.py` process/storage ports and request service; walk-forward ownership-file IO (626-663) -> `quantlab/research_core/adapters/walk_forward_owner.py` behind the storage port, so application orchestration does not import storage adapters; default adapter construction (38-45) -> composition in `desktop_app/research_bootstrap.py`. Credential handling (CredentialVault 383-464, DesktopCredentialReference 467-481) -> kept: `quantlab/desktop_runtime.py` in PR E; ChatGPT G3 vault imports CredentialVault._crypt and atomic_write here (`quantlab/assistant/adapters/chatgpt/vault.py:132-172`), and the pickle-safe reference must continue resolving secrets only in the HTTP child. Retain that DPAPI/bootstrap credential boundary and the runtime_support atomic_write binding (23-28) until a separately reviewed auth/provenance migration can update all consumers without a re-export shim or historical-profile changes. PR E must update consumers directly, preserve workspace/WAL write ordering, fixed error codes and process-local recovery proofs, and measure every new owner against the section 4 size targets; no code moves in r11. |
| `desktop_chatgpt_ui.py` | 1462 | D | request/event/options 資料與驗證 → `quantlab/assistant/application/connection_contracts.py`（`desktop_chatgpt_ui.py:180`、`desktop_chatgpt_ui.py:237`、`desktop_chatgpt_ui.py:334`、`desktop_chatgpt_ui.py:400`）；連線狀態轉移 → `quantlab/assistant/application/connection_controller.py`（`desktop_chatgpt_ui.py:427`），拆 Qt signals／字串後才成核心服務；widget 與 render → `desktop_app/features/assistant/connection.py`、`connection_presenter.py`（`desktop_chatgpt_ui.py:826`、`desktop_chatgpt_ui.py:1117`）；執行 request 的外部 auth/provider 轉接 → `quantlab/assistant/adapters/chatgpt/connection_worker.py`（`desktop_chatgpt_ui.py:1300`），由 composition 注入，auth/provider 依下列方案抽取，provenance 驗證不得移除。 |
| `desktop_chatgpt_provider.py` | 1460 | D | B 純搬至 assistant adapter；D 按 SSE/HTTP transport（原164、297行）→ transport.py、reservation/unknown receipt reconciliation（原459、748行）→ provider.py (_reserve transaction), account_store.py (account-control barriers), unknown_reconciliation.py (unknown-request snapshots), finished_reconciliation.py (finished-request evidence), resolution_audit.py (registration/digest/audit binding), campaign_receipts.py (campaign receipt projection)、provider 執行與完整來源 provenance（原431、1127行）→ provider.py 拆分，路徑均在 quantlab/assistant/adapters/chatgpt/。application 以 Protocol 呼叫，歷史 profile digest 不改，新來源身份明確區分。 |
| `desktop_forms.py` | 1361 | C | 通用欄位與數字／日期輸入 → `desktop_app/components/forms.py`、`form_values.py`（`desktop_forms.py:65`、`desktop_forms.py:107`）；策略／回測／campaign／walk-forward payload 表單 → 各自的 `desktop_app/features/strategy/forms.py`、`backtest/forms.py`、`research/forms.py`、`walk_forward/forms.py`（`desktop_forms.py:161`、`desktop_forms.py:280`、`desktop_forms.py:382`、`desktop_forms.py:463`）；paper intent/quote/snapshot/action 與 policy editor → `desktop_app/features/paper/forms.py`、`policy_form.py`（`desktop_forms.py:611`、`desktop_forms.py:798`、`desktop_forms.py:866`）；結果表／summary text → `desktop_app/components/result_tables.py`、`desktop_app/features/backtest/summary.py`、`desktop_app/features/strategy/summary.py`（`desktop_forms.py:1000`、`desktop_forms.py:1105`、`desktop_forms.py:1255`）。E 再做第 7 節跨實作合併。 |
| `desktop_market.py` | 1314 | C | dashboard widget → `desktop_app/features/market/dashboard.py`（`desktop_market.py:157`）；watchlist／series selection → `watchlist_presenter.py`（`desktop_market.py:277`、`desktop_market.py:331`）；chart／indicator 投影與 preferences → `chart_presenter.py`、`indicator_presenter.py`（`desktop_market.py:402`、`desktop_market.py:515`、`desktop_market.py:614`）；歷史檔案／session 輸入 dialog → `history_dialog.py`（`desktop_market.py:775`、`desktop_market.py:903`）；widgets layout → `layout.py` 與 `indicator_controls.py`（`desktop_market.py:1014`、`desktop_market.py:1193`）。目標短名均位於 `desktop_app/features/market/`；讀 cache／store 經 application port。 |
| `quantlab/research.py` | 1093 | E | DSL validation/fingerprint（原174、197行）→ quantlab/research_core/domain/strategy_validation.py；provider/bounded worker（原259、418行）→ quantlab/research_core/adapters/research_worker.py，介面到 ports/；campaign/holdout/reconciliation（原581、806、1024行）留有實際協調責任的 application 服務。保留歷史 producer profiles、資料隔離、OOS/holdout消耗與deadline；不建立與 quantlab/research.py 同名套件。 |
| `tools/diagnose_paper_replay.py` | 1070 | E | CLI 與 child-mode dispatch 留 `tools/diagnose_paper_replay.py`（`tools/diagnose_paper_replay.py:1027`）；timing／connect instrumentation → `tools/paper_replay_diagnostics/timing.py`（`tools/diagnose_paper_replay.py:26`、`tools/diagnose_paper_replay.py:74`）；UI/worker observation → `worker_probe.py`（`tools/diagnose_paper_replay.py:160`、`tools/diagnose_paper_replay.py:438`）；persistence/journal mode → `persistence.py`（`tools/diagnose_paper_replay.py:329`、`tools/diagnose_paper_replay.py:540`）；connection cases／orchestration → `connection_cases.py`、`connections.py`（`tools/diagnose_paper_replay.py:636`、`tools/diagnose_paper_replay.py:810`、`tools/diagnose_paper_replay.py:966`）。子程序 CLI 參數、timeout 與證據格式保留，不把診斷用 180 秒冒充產品 30 秒 gate。 |
| `quantlab/paper.py` | 969 | E | 純資料與 reducer → `quantlab/research_core/domain/paper_state.py`（`quantlab/paper.py:99`、`quantlab/paper.py:152`、`quantlab/paper.py:251`）；risk 計算 → `quantlab/research_core/domain/paper_risk.py`（`quantlab/paper.py:546`、`quantlab/paper.py:636`、`quantlab/paper.py:661`）；SQLite transaction／append／restore → `quantlab/research_core/adapters/paper_journal.py`（`quantlab/paper.py:411`、`quantlab/paper.py:441`、`quantlab/paper.py:477`）；paper-only command／reconcile 協調留 `quantlab/research_core/application/paper.py`（`quantlab/paper.py:689`、`quantlab/paper.py:891`），依賴 `quantlab/research_core/ports/paper_journal.py`。`quantlab/paper.py:960` 的 LiveBroker 禁用行為保持，絕不趁拆分引入真實 broker。 |
| `desktop_smoke/__init__.py` | 961 | E（B 先純搬至 desktop_app/smoke） | **DONE (T5-E5)**: orchestrator → `desktop_app/smoke/runner.py`（`desktop_smoke/__init__.py:701`）；auth fixture → `auth.py`（`desktop_smoke/__init__.py:32`）；market UI/result → `market.py`（`desktop_smoke/__init__.py:154`、`desktop_smoke/__init__.py:277`）；history fixture/result → `history.py`（`desktop_smoke/__init__.py:315`、`desktop_smoke/__init__.py:361`）；walk-forward fixture/result → `walk_forward.py`（`desktop_smoke/__init__.py:493`、`desktop_smoke/__init__.py:551`）；worker teardown → `lifecycle.py`（`desktop_smoke/__init__.py:663`、`desktop_smoke/__init__.py:673`）。`desktop_app/smoke/__init__.py` 僅 package metadata；所有 callers 指向真正 runner，不 re-export 舊入口，保留 smoke deadline／證據。 `_SmokeSettingsView`、`_smoke_steps` → `desktop_app/smoke/fixtures.py`；所有原函式完整搬移，沒有拆分函式。 |
| `desktop_chatgpt_auth.py` | 881 | D | B 純搬；D 將 TLS/JWT/identity verification（原111、206行）→ identity.py、DPAPI vault（原337行）→ vault.py、loopback/OAuth lifecycle（原489、536行）→ auth.py。路徑均在 quantlab/assistant/adapters/chatgpt/。來源 bytes 全集合納入原有驗證，保留 callback/state/nonce/PKCE/JWT/TLS、vault 與執行緒終止閘門。 |
| `quantlab/walk_forward.py` | 810 | E | fold／plan／bounds → `quantlab/research_core/domain/walk_forward_plan.py`（`quantlab/walk_forward.py:51`、`quantlab/walk_forward.py:62`、`quantlab/walk_forward.py:160`）；state 讀寫／驗證／SQLite → `quantlab/research_core/adapters/walk_forward_state.py`（`quantlab/walk_forward.py:286`、`quantlab/walk_forward.py:339`、`quantlab/walk_forward.py:360`）；fold scoring → `quantlab/research_core/application/walk_forward_scoring.py`（`quantlab/walk_forward.py:695`）；run／cancel／reconcile 留 `quantlab/research_core/application/walk_forward.py`（`quantlab/walk_forward.py:518`、`quantlab/walk_forward.py:565`、`quantlab/walk_forward.py:746`）。OOS reservation（`quantlab/walk_forward.py:663`）經原有 ledger 契約，不改 budget／source provenance 或 frozen profiles。 |
| `quantlab/analysis_recovery.py` | 768 | E | disposition／launch/receipt 值驗證 → `quantlab/research_core/domain/analysis_recovery.py`（`quantlab/analysis_recovery.py:418`、`quantlab/analysis_recovery.py:536`）；admission OS lock → `quantlab/research_core/adapters/analysis_admission.py`（`quantlab/analysis_recovery.py:186`）；SQLite read/replay/append → `quantlab/research_core/adapters/analysis_recovery.py`（`quantlab/analysis_recovery.py:260`、`quantlab/analysis_recovery.py:319`、`quantlab/analysis_recovery.py:460`）；inspect/register/restore-epoch 協調 → `quantlab/research_core/application/analysis_recovery.py`（`quantlab/analysis_recovery.py:548`、`quantlab/analysis_recovery.py:610`、`quantlab/analysis_recovery.py:747`）。停機 receipt publisher 的受限能力仍封裝在 adapter（`quantlab/analysis_recovery.py:707`），不放進 shared。 |
| `desktop_charts.py` | 765 | C | Qt widget／事件／viewport → `desktop_app/components/charts.py`（`desktop_charts.py:217`、`desktop_charts.py:444`）；ChartTrace／Marker／ReferenceLine 與 annotation setters → `chart_annotations.py`（`desktop_charts.py:97`、`desktop_charts.py:126`、`desktop_charts.py:175`）；geometry → `chart_geometry.py`（`desktop_charts.py:565`）；bars/references/panes/footer paint → `chart_paint.py`、`chart_footer.py`（`desktop_charts.py:598`、`desktop_charts.py:627`、`desktop_charts.py:672`、`desktop_charts.py:724`）。短名均在 `desktop_app/components/`；renderer 接收資料／投影，不擁有 drawing storage，避免用 mixin 數量掩飾原 class 責任。 |
| `quantlab/market_history.py` | 675 | E — DONE (T5-E4) | session 值與政策驗證 → `quantlab/research_core/domain/market_sessions.py`（`quantlab/market_history.py:75`、`quantlab/market_history.py:121`）；CSV/tick decode／bar projection → `quantlab/research_core/adapters/history_decoder.py`（`quantlab/market_history.py:220`、`quantlab/market_history.py:265`、`quantlab/market_history.py:371`）；bounded local IO／cache entries／locking 留 `quantlab/research_core/adapters/market_history.py`（`quantlab/market_history.py:428`、`quantlab/market_history.py:512`、`quantlab/market_history.py:563`）；import 協調 → `quantlab/research_core/application/history_import.py`（`quantlab/market_history.py:622`）。檔案與時間驗證仍在入境處，不把 local data 標成即時或可信行情。 |
| `quantlab/idea_research.py` | 662 | E | task／候選證據與採用驗證 → `quantlab/research_core/domain/idea_candidates.py`（`quantlab/idea_research.py:98`、`quantlab/idea_research.py:179`、`quantlab/idea_research.py:613`）；extraction request/output → `quantlab/research_core/application/idea_extraction.py`（`quantlab/idea_research.py:242`、`quantlab/idea_research.py:290`）；records/temp/cache → `quantlab/research_core/adapters/idea_store.py`（`quantlab/idea_research.py:341`）；search/fetch/extract 流程留 `quantlab/research_core/application/idea_research.py`（`quantlab/idea_research.py:407`），並依 `quantlab/research_core/ports/idea_sources.py` 注入 caller/fetcher/store；thread pool 排程可獨立到 adapter（`quantlab/idea_research.py:545`），不改取消、費用或來源引述驗證。 |
| `tools/run_test_group.py` | 620 | E | CLI／unittest 執行入口留 `tools/run_test_group.py`（`tools/run_test_group.py:479`）；discovery／partition／固定 shard assignment → `tools/test_group_partition.py`（`tools/run_test_group.py:78`、`tools/run_test_group.py:192`、`tools/run_test_group.py:445`）；source/runtime identity 與 manifest 校驗 → `tools/test_group_evidence.py`（`tools/run_test_group.py:135`、`tools/run_test_group.py:204`、`tools/run_test_group.py:261`）；owned process tree／parallel worker → `tools/test_group_workers.py`（`tools/run_test_group.py:298`、`tools/run_test_group.py:319`）；RecordingResult 留 runner（`tools/run_test_group.py:462`）。拆分不得改 discovery 集合、skip 條件、timeout、run-attempt identity 或聚合成功定義。 |
| `desktop_pages/idea_research.py` | 617 | C | dialog widget／layout → `desktop_app/features/strategy/idea_research.py`（`desktop_pages/idea_research.py:96`）；consent/start/retry/adopt／event 投影 → `idea_presenter.py`（`desktop_pages/idea_research.py:295`、`desktop_pages/idea_research.py:306`、`desktop_pages/idea_research.py:367`、`desktop_pages/idea_research.py:566`）；search/source/candidate rows 與明細 → `idea_rows.py`（`desktop_pages/idea_research.py:440`、`desktop_pages/idea_research.py:464`、`desktop_pages/idea_research.py:500`）。短名均在 `desktop_app/features/strategy/`；網路／storage 操作走 application，不進 widget。 |
| `desktop_walk_forward.py` | 609 | D | paths／saved-pool plan／preview/execute → `quantlab/research_core/application/walk_forward_operations.py`（`desktop_walk_forward.py:29`、`desktop_walk_forward.py:57`、`desktop_walk_forward.py:108`、`desktop_walk_forward.py:215`），先去掉 UI 字串、回固定資料；compact result → 同 application 的 `walk_forward_projection.py`（`desktop_walk_forward.py:168`）；狀態、OOS 文字與 row adapter 留 `desktop_app/features/walk_forward/presenter.py`、`rows.py`（`desktop_walk_forward.py:346`、`desktop_walk_forward.py:351`、`desktop_walk_forward.py:437`、`desktop_walk_forward.py:560`）。worker 不 import presentation；OOS 未評估／已消耗語意不變。 |

字串責任的其餘具體落點包括 `desktop_app/strings/forms.py`（`desktop_strings.py:608`）、`charts.py`（`desktop_strings.py:1298`）、`job.py`（`desktop_strings.py:1668`）、`appearance.py`（`desktop_strings.py:1774`）、`workspace.py`（`desktop_strings.py:1887`）、`v2.py`（`desktop_strings.py:2565`），短名均在 `desktop_app/strings/`。較大的 `ui.*` 群（`desktop_strings.py:112`）再按第二段的功能／操作名稱拆到 `desktop_app/strings/ui/`；aliases 同樣依所指向的功能分到 `desktop_app/strings/aliases/` 的資料檔，`aliases.py` 彙整時應改選不同名稱如 `alias_catalog.py`，避免檔案／套件同名衝突。這些均是 C 的資料責任切分，不新增 locale 行為。

G3 拆分以第 5 節授權為準；saved-pool frozen-data 只有資料字面值 bytes 例外。E 涉及 paper、recovery、test runner 的結構修改須跑各自的故障／deadline／provenance 與 coverage 測試，不能只跑文件 gate。後續各 PR 仍依第 6 節重做 symbol impact、完整 detect_changes、全測試及打包 smoke；本次只更新盤點文件。

### 10.1 PR C size exceptions

T5-E5 smoke rows: **DONE**. `desktop_app/smoke/__init__.py` is metadata only;
final definition paths are listed below and current size exceptions are in 10.4.

Measurements include both PR C UI extraction and PR D presentation residues after integration. Behavior and responsibility boundaries are unchanged.

| path:line | symbol | kind | lines | reason |
|---|---|---|---:|---|
| `desktop_app/features/assistant/chatgpt_reconciliation.py:10` | `__init__` | function | 59 | Existing PR D presentation residue; retained for behavior-preserving C/D integration and documented alongside PR C exceptions. |
| `desktop_app/features/assistant/connection.py:1` | `<module>` | file | 449 | Existing PR D presentation residue; retained for behavior-preserving C/D integration and documented alongside PR C exceptions. |
| `desktop_app/features/assistant/connection.py:11` | `ChatGPTConnectionPanel` | class | 439 | Existing PR D presentation residue; retained for behavior-preserving C/D integration and documented alongside PR C exceptions. |
| `desktop_app/features/assistant/connection.py:14` | `__init__` | function | 109 | Existing PR D presentation residue; retained for behavior-preserving C/D integration and documented alongside PR C exceptions. |
| `desktop_app/features/assistant/connection.py:294` | `_render` | function | 101 | Existing PR D presentation residue; retained for behavior-preserving C/D integration and documented alongside PR C exceptions. |
| `desktop_app/features/assistant/worker.py:35` | `_chatgpt_reply` | function | 99 | Existing PR D presentation residue; retained for behavior-preserving C/D integration and documented alongside PR C exceptions. |
| `desktop_app/features/backtest/backtest.py:23` | `__init__` | function | 104 | body unchanged in PR C (import-only edit); retained as one ordered Qt construction sequence. |
| `desktop_app/features/backtest/backtest.py:222` | `show_result` | function | 64 | body unchanged in PR C (import-only edit); retained as one ordered Qt construction sequence. |
| `desktop_app/features/backtest/backtest_summary_card.py:55` | `_set_structure` | function | 61 | body unchanged in PR C (import-only edit); retained as one ordered Qt construction sequence. |
| `desktop_app/features/backtest/forms.py:14` | `__init__` | function | 59 | Retained as one ordered Qt construction or report sequence; preserves field, section and formatting order. |
| `desktop_app/features/backtest/summary.py:51` | `backtest_summary_text` | function | 71 | Retained as one ordered Qt construction or report sequence; preserves field, section and formatting order. PR E: line/span refreshed after shared-component extraction; behavior retained. |
| `desktop_app/features/compare/compare.py:1` | `<module>` | file | 457 | Existing PR D presentation residue; retained for behavior-preserving C/D integration and documented alongside PR C exceptions. |
| `desktop_app/features/compare/compare.py:33` | `ComparePage` | class | 425 | Existing PR D presentation residue; retained for behavior-preserving C/D integration and documented alongside PR C exceptions. |
| `desktop_app/features/compare/compare.py:83` | `_analysis_section` | function | 56 | Existing PR D presentation residue; retained for behavior-preserving C/D integration and documented alongside PR C exceptions. |
| `desktop_app/features/compare/compare.py:308` | `_refresh_recovery_controls` | function | 66 | Existing PR D presentation residue; retained for behavior-preserving C/D integration and documented alongside PR C exceptions. |
| `desktop_app/features/compare/compare.py:375` | `_analysis_event` | function | 51 | Existing PR D presentation residue; retained for behavior-preserving C/D integration and documented alongside PR C exceptions. |
| `desktop_app/features/data/data.py:17` | `__init__` | function | 124 | body unchanged in PR C (import-only edit); retained as one ordered Qt construction sequence. PR E: line/span refreshed after shared-component extraction; behavior retained. |
| `desktop_app/features/market/chart_presenter.py:11` | `_render_chart` | function | 66 | Retained as one ordered Qt construction or report sequence; preserves field, section and formatting order. |
| `desktop_app/features/market/history_dialog.py:31` | `__init__` | function | 103 | Retained as one ordered Qt construction or report sequence; preserves field, section and formatting order. PR E: line/span refreshed after shared-component extraction; behavior retained. |
| `desktop_app/features/market/indicator_controls.py:27` | `_build_market_indicators` | function | 57 | Retained as one ordered Qt construction or report sequence; preserves field, section and formatting order. PR E: line/span refreshed after shared-component extraction; behavior retained. |
| `desktop_app/features/market/indicator_presenter.py:69` | `_apply_indicators` | function | 89 | Retained as one ordered Qt construction or report sequence; preserves field, section and formatting order. |
| `desktop_app/features/market/market.py:69` | `load_market_cache` | function | 75 | body unchanged in PR C (import-only edit); retained as one ordered Qt construction sequence. |
| `desktop_app/features/market/market.py:145` | `bind_result_layers` | function | 83 | Retained as one ordered Qt construction or report sequence; preserves field, section and formatting order. |
| `desktop_app/features/market/preferences.py:31` | `restore_preferences` | function | 72 | Retained as one ordered Qt construction or report sequence; preserves field, section and formatting order. |
| `desktop_app/features/paper/paper_layout.py:30` | `build_paper` | function | 162 | body unchanged in PR C (import-only edit); retained as one ordered Qt construction sequence. |
| `desktop_app/features/settings/settings.py:13` | `SettingsPage` | class | 308 | Existing PR D presentation residue; retained for behavior-preserving C/D integration and documented alongside PR C exceptions. |
| `desktop_app/features/settings/settings.py:157` | `_chatgpt_event` | function | 61 | Existing PR D presentation residue; retained for behavior-preserving C/D integration and documented alongside PR C exceptions. |
| `desktop_app/features/strategy/redesign_strategy_layout.py:171` | `build_strategy` | function | 68 | body unchanged in PR C (import-only edit); retained as one ordered Qt construction sequence. |
| `desktop_app/features/strategy/redesign_strategy_layout.py:241` | `build_research` | function | 125 | body unchanged in PR C (import-only edit); retained as one ordered Qt construction sequence. |
| `desktop_app/features/strategy/strategy.py:1` | `<module>` | file | 441 | body unchanged in PR C (import-only edit); retained as one ordered Qt construction sequence. |
| `desktop_app/features/strategy/strategy.py:13` | `StrategyPage` | class | 429 | body unchanged in PR C (import-only edit); retained as one ordered Qt construction sequence. |
| `desktop_app/features/strategy/strategy.py:40` | `_walk_forward_section` | function | 65 | body unchanged in PR C (import-only edit); retained as one ordered Qt construction sequence. |
| `desktop_app/features/strategy/strategy.py:246` | `_walk_forward_event` | function | 85 | body unchanged in PR C (import-only edit); retained as one ordered Qt construction sequence. |
| `desktop_app/features/strategy/summary.py:14` | `candidate_summary_text` | function | 100 | Retained as one ordered Qt construction or report sequence; preserves field, section and formatting order. |
| `desktop_app/features/walk_forward/presenter.py:84` | `oos_statistics_text` | function | 62 | body unchanged in PR C (import-only edit); decomposition assigned to PR D per section 10 desktop_walk_forward row. |
| `desktop_app/features/walk_forward/presenter.py:170` | `preview_text` | function | 121 | body unchanged in PR C (import-only edit); decomposition assigned to PR D per section 10 desktop_walk_forward row. |
| `desktop_app/features/walk_forward/rows.py:5` | `result_rows` | function | 52 | Existing PR D presentation residue; retained for behavior-preserving C/D integration and documented alongside PR C exceptions. |
| `desktop_app/features/walk_forward/wf_wizard.py:146` | `__init__` | function | 88 | Existing PR D presentation residue; retained for behavior-preserving C/D integration and documented alongside PR C exceptions. |
| `desktop_app/research_bootstrap.py:55` | `open` | function | 73 | Retained as one ordered Qt construction sequence; preserves dialog lifetime and signal wiring. |
| `desktop_app/shell/host.py:143` | `_page_services` | function | 88 | body unchanged in PR C (import-only edit); retained as one ordered Qt construction sequence. |
| `desktop_app/shell/window.py:96` | `closeEvent` | function | 61 | Retained as one ordered Qt construction or report sequence; preserves field, section and formatting order. PR E: line/span refreshed after shared-component extraction; behavior retained. |
| `desktop_app/smoke/auth.py:10` | `_auth_smoke_dependencies` | function | 90 | T5-E5 DONE: complete definition moved verbatim to its final owner; justified exception in 10.4. |
| `desktop_app/smoke/market.py:9` | `_market_smoke_ui` | function | 118 | T5-E5 DONE: complete definition moved verbatim to its final owner; justified exception in 10.4. |
| `desktop_app/smoke/history.py:55` | `_check_history_worker_result` | function | 74 | T5-E5 DONE: complete definition moved verbatim to its final owner; justified exception in 10.4. |
| `desktop_app/smoke/history.py:131` | `_history_smoke_ui` | function | 54 | T5-E5 DONE: complete definition moved verbatim to its final owner; justified exception in 10.4. |
| `desktop_app/smoke/walk_forward.py:6` | `_walk_forward_smoke_fixture` | function | 56 | T5-E5 DONE: complete definition moved verbatim to its final owner; justified exception in 10.4. |
| `desktop_app/smoke/walk_forward.py:64` | `_check_walk_forward_smoke_result` | function | 113 | T5-E5 DONE: complete definition moved verbatim to its final owner; justified exception in 10.4. |
| `desktop_app/smoke/runner.py:15` | `run_smoke` | function | 262 | T5-E5 DONE: complete definition moved verbatim to its final owner; justified exception in 10.4. |
| `desktop_app/smoke/runner.py:60` | `complete_smoke` | function | 175 | T5-E5 DONE: complete definition moved verbatim to its final owner; justified exception in 10.4. |
| `desktop_app/smoke/recovery.py:59` | `_prepare_plan` | function | 58 | Existing PR D presentation residue; retained for behavior-preserving C/D integration and documented alongside PR C exceptions. T5-E5 DONE: final recovery owner retained verbatim, including its 40-second cap and reserve. |
| `desktop_app/smoke/recovery.py:119` | `run_recovery_smoke` | function | 147 | Existing PR D presentation residue; retained for behavior-preserving C/D integration and documented alongside PR C exceptions. T5-E5 DONE: final recovery owner retained verbatim, including its 40-second cap and reserve. |

### 10.2 PR C ordered replay contract

Run `python -B tools/refactor/replay_pr_c.py --root <fresh-detached-6b78239>`.
The driver verifies both the exact base commit and a clean detached checkout.
`replay_pr_c_content.json` records the reviewed content reference and a reason
for each authored module or split source. Consumer imports, patch targets,
location tables, digest pins and inventories are excluded from that content set.
The executing tooling package bootstraps its own authored sources; the recorded
content reference pins the product and new characterization modules. Use
`--content-ref <PR-head>` to override that pin; before commit, use `--expect-root <PR-C-worktree>` to supply authored working bytes and
compare every PR path, including deletions and new tooling, plus the whole tree.
The PR set is the source diff from 6b78239 to HEAD, extended with expected-tree
uncommitted and untracked paths when --expect-root is supplied.

Order: content installation; runtime-error extraction; isolated strings, modules,
workers, market, idea, inputs and shell preparations; slice-2 composition;
reference and dependency injection; source-scanner adaptations; r3b, r3c and r3f
repairs; compatibility/inventory preparation; formatting and exact selector
normalization; page-service location generation and digest re-pinning; r3d
validation; final formatting; catalog and layer/size verification; whole-tree
comparison. Preparation output is applied only to mechanical consumers in the PR set;
reviewed split module bodies come exclusively from the content phase.

The comparison normalizes CRLF/LF for .py, .json and .md bytes. Every PR path
is compared with the head or expected tree. Whole-tree Git status also identifies
any modified or untracked path outside the PR set, ignoring .tmp-layered/,
__pycache__ directories and *.pyc files. Preparation and source scratch directories
stay outside the replay root. Each extra path is printed as `outside PR: <path>`.
The final line is `replay: <N> paths, <C> content, <M> mechanical, <D> differences, <O> outside-PR changes`.
A nonzero D or O exits 1. No whole-PR patch or scratch input is used.
Reason recording is optional; neither replay nor its inputs depend on local
operator reports. `check_ui_scripts.py` validates replay in an isolated base
checkout and requires unchanged bytes and status in the audited PR tree.

### 10.3 PR D size exceptions

T5-E5 smoke rows: **DONE**. `desktop_app/smoke/__init__.py` is metadata only;
final definition paths are listed below and current size exceptions are in 10.4.

E3 completion annotation for the section 10.3 `quantlab/desktop_runtime.py:1`
plan row: **DONE**. Workspace, settings, JSON state, WAL/session safety, redacted
logs and durable walk-forward ownership now live in the six named
`quantlab/research_core/adapters/` owners; lifecycle coordination lives in
`quantlab/research_core/application/job_manager.py`, with process/storage ports.
`desktop_app/research_bootstrap.py` composes defaults without Qt imports;
`desktop_app/research_session.py` owns the unchanged Qt session. CredentialVault,
DesktopCredentialReference and the atomic_write binding stay in desktop_runtime.
The historical 10.3 sizes/locations below remain evidence of PR D, not E3's head.


Run `python -B tools/refactor/measure_core_sizes.py --check` (default `--base 3429f2c`).
The path set is exactly `git diff --name-only --diff-filter=AM 3429f2c HEAD`:
every `.py` except `tests/`, including `tools/refactor/` and all other tooling.
Only `tests/` is excluded: test code is outside the product size rules.
One-shot migration scripts are measured and justified item by item below; they
are not imported by product code. Their ordered rewrite rules, extraction owner
tables and verification steps remain together so a reviewer can replay the migration.
The checker reads those working-tree sources, prints every exceeding item, and
requires exact table equality (kind, path, definition start and inclusive span).
Files use physical lines; classes/functions use AST `lineno..end_lineno`, excluding
decorator lines. Paths below encode the start; the lines column encodes the span.
Base evidence always refers to Git object `3429f2c`, with old source locations for
extracted definitions. Verbatim means the complete definition text was compared;
AST-identical permits formatting changes only, and is stated separately.

Coverage: **106 modules, 132 exceptions (17 files, 5 classes, 110 functions)**.
This includes **20 one-shot migration-tool exceptions (2 files, 18 functions)**.
For the other 112 exceptions, the existing base comparison remains:
**81 inherited/moved items without a larger corresponding span (including two
new files assembled from inherited owners), 31 items grew in physical lines**;
the latter include formatting-only growth and nested file/class/function counts,
not 31 independent behavior changes. Every positive delta is explained below.
Only files further changed by PR D enter this measurement; PR C-only files from
10.1 are excluded. Some D-modified UI residues also appear in the historical
C/D integration table in 10.1; 10.3 is the complete D-relative acceptance set.
These are explicit size exceptions, not claims that all inherited code meets the
new-module targets. The two assembled owners retain related payload/evidence
contracts; further decomposition is deferred to avoid splitting their schemas
and ordered validation across modules during this extraction.

| kind | path | name | lines | justification |
|---|---|---|---:|---|
| file | `desktop.py:1` | `<module>` | 427 | Pre-existing composition root (430 lines at base `desktop.py:1`); imports now address extracted backup/auth owners and worker composition. Retain launcher/startup ordering; reduced to 427 lines. |
| function | `desktop.py:181` | `run_gui` | 203 | Pre-existing GUI startup (212 lines at base `desktop.py:175`); only the runtime/backup import block changed and contracted by 9 lines. Retain QApplication, lock, recovery and shutdown ordering. |
| function | `desktop_app/features/assistant/chatgpt_reconciliation.py:10` | `__init__` | 59 | Pre-existing definition, verbatim vs base `desktop_app/features/assistant/chatgpt_reconciliation.py:10` (59 lines). Retain ordered Qt construction or report rendering and its existing lifecycle. |
| file | `desktop_app/features/assistant/connection.py:1` | `<module>` | 449 | Presentation residue from base `desktop_app/features/assistant/connection.py:1` (1462 lines); contracts, state machine and worker moved out, leaving the ordered Qt panel and its imports (449 lines). Keep widget lifetime and signal wiring together. |
| class | `desktop_app/features/assistant/connection.py:11` | `ChatGPTConnectionPanel` | 439 | Moved/reformatted from base `desktop_app/features/assistant/connection.py:826` (445 lines); AST identical (including literals), 6 fewer physical lines. Retain ordered Qt construction or report rendering and its existing lifecycle. |
| function | `desktop_app/features/assistant/connection.py:14` | `__init__` | 109 | Moved/reformatted from base `desktop_app/features/assistant/connection.py:829` (110 lines); AST identical (including literals), 1 fewer physical lines. Retain ordered Qt construction or report rendering and its existing lifecycle. |
| function | `desktop_app/features/assistant/connection.py:294` | `_render` | 101 | Grew from base `desktop_app/features/assistant/connection.py:1117` (99 lines) by 2 lines solely through formatting/spacing; AST identical (including literals). Retain ordered Qt construction or report rendering and its existing lifecycle. |
| function | `desktop_app/features/assistant/worker.py:35` | `_chatgpt_reply` | 99 | Grew from base `desktop_app/features/assistant/worker.py:35` (93 lines) by 6 lines: split lazy transport/parser/provider imports plus deferral comments and blank lines. Reply execution body otherwise matches; retain bounded reply/receipt sequencing. |
| file | `desktop_app/features/compare/compare.py:1` | `<module>` | 457 | Pre-existing file, 457 lines at base `desktop_app/features/compare/compare.py:1`; lazy validation now uses the application owner and the subscription-contract import target changed. Keep the existing compare-page lifecycle; no span growth. |
| class | `desktop_app/features/compare/compare.py:33` | `ComparePage` | 425 | Pre-existing class, 425 lines at base `desktop_app/features/compare/compare.py:33`; only the application validation and subscription-contract import targets changed. Keep the existing comparison/recovery UI lifecycle. |
| function | `desktop_app/features/compare/compare.py:83` | `_analysis_section` | 56 | Pre-existing definition, verbatim vs base `desktop_app/features/compare/compare.py:83` (56 lines). Retain ordered Qt construction or report rendering and its existing lifecycle. |
| function | `desktop_app/features/compare/compare.py:308` | `_refresh_recovery_controls` | 66 | Pre-existing definition, verbatim vs base `desktop_app/features/compare/compare.py:308` (66 lines). Retain ordered Qt construction or report rendering and its existing lifecycle. |
| function | `desktop_app/features/compare/compare.py:375` | `_analysis_event` | 51 | Pre-existing definition, verbatim vs base `desktop_app/features/compare/compare.py:375` (51 lines). Retain ordered Qt construction or report rendering and its existing lifecycle. |
| class | `desktop_app/features/settings/settings.py:13` | `SettingsPage` | 308 | Pre-existing class, 308 lines at base `desktop_app/features/settings/settings.py:13`; only the official-authorization helper import target changed. Keep settings signal and account-event wiring together. |
| function | `desktop_app/features/settings/settings.py:157` | `_chatgpt_event` | 61 | Pre-existing definition, verbatim vs base `desktop_app/features/settings/settings.py:157` (61 lines). Retain ordered Qt construction or report rendering and its existing lifecycle. |
| function | `desktop_app/features/strategy/redesign_strategy_layout.py:171` | `build_strategy` | 68 | Pre-existing definition, verbatim vs base `desktop_app/features/strategy/redesign_strategy_layout.py:171` (68 lines). Retain ordered Qt construction or report rendering and its existing lifecycle. |
| function | `desktop_app/features/strategy/redesign_strategy_layout.py:241` | `build_research` | 125 | Pre-existing definition, verbatim vs base `desktop_app/features/strategy/redesign_strategy_layout.py:241` (125 lines). Retain ordered Qt construction or report rendering and its existing lifecycle. |
| file | `desktop_app/features/strategy/strategy.py:1` | `<module>` | 441 | Grew from base `desktop_app/features/strategy/strategy.py:1` (440 lines) by 1 line: result_rows now has its own import; other edits redirect request/source helpers. Existing strategy page retained. |
| class | `desktop_app/features/strategy/strategy.py:13` | `StrategyPage` | 429 | Grew from base `desktop_app/features/strategy/strategy.py:13` (428 lines) by 1 line for the split result_rows import; other changes are helper import targets. Preserve the existing strategy/walk-forward page lifecycle. |
| function | `desktop_app/features/strategy/strategy.py:40` | `_walk_forward_section` | 65 | Pre-existing definition, verbatim vs base `desktop_app/features/strategy/strategy.py:40` (65 lines). Retain ordered Qt construction or report rendering and its existing lifecycle. |
| function | `desktop_app/features/strategy/strategy.py:246` | `_walk_forward_event` | 85 | Grew from base `desktop_app/features/strategy/strategy.py:246` (84 lines) by 1 line solely to split the result_rows import from the presenter imports. Keep event rendering order. |
| function | `desktop_app/features/walk_forward/presenter.py:84` | `oos_statistics_text` | 62 | Grew from base `desktop_app/features/walk_forward/presenter.py:349` (61 lines) by 1 line: consume the worker-projected oos_statistics (or derive the fallback) instead of computing raw-return statistics in this formatter. Retain the ordered localized report. |
| function | `desktop_app/features/walk_forward/presenter.py:170` | `preview_text` | 121 | Moved/reformatted from base `desktop_app/features/walk_forward/presenter.py:435` (121 lines); AST identical (including literals), 0 fewer physical lines. Retain ordered Qt construction or report rendering and its existing lifecycle. |
| function | `desktop_app/features/walk_forward/rows.py:5` | `result_rows` | 52 | Grew from base `desktop_app/features/walk_forward/presenter.py:558` (50 lines) by 2 lines solely through formatting/spacing; AST identical (including literals). Retain ordered Qt construction or report rendering and its existing lifecycle. |
| function | `desktop_app/features/walk_forward/wf_wizard.py:146` | `__init__` | 88 | Pre-existing definition, verbatim vs base `desktop_app/features/walk_forward/wf_wizard.py:146` (88 lines). Retain ordered Qt construction or report rendering and its existing lifecycle. |
| function | `desktop_app/smoke/auth.py:10` | `_auth_smoke_dependencies` | 90 | T5-E5 DONE: complete definition moved verbatim to its final owner; justified exception in 10.4. |
| function | `desktop_app/smoke/market.py:9` | `_market_smoke_ui` | 118 | T5-E5 DONE: complete definition moved verbatim to its final owner; justified exception in 10.4. |
| function | `desktop_app/smoke/history.py:55` | `_check_history_worker_result` | 74 | T5-E5 DONE: complete definition moved verbatim to its final owner; justified exception in 10.4. |
| function | `desktop_app/smoke/history.py:131` | `_history_smoke_ui` | 54 | T5-E5 DONE: complete definition moved verbatim to its final owner; justified exception in 10.4. |
| function | `desktop_app/smoke/walk_forward.py:6` | `_walk_forward_smoke_fixture` | 56 | T5-E5 DONE: complete definition moved verbatim to its final owner; justified exception in 10.4. |
| function | `desktop_app/smoke/walk_forward.py:64` | `_check_walk_forward_smoke_result` | 113 | T5-E5 DONE: complete definition moved verbatim to its final owner; justified exception in 10.4. |
| function | `desktop_app/smoke/runner.py:15` | `run_smoke` | 262 | T5-E5 DONE: complete definition moved verbatim to its final owner; justified exception in 10.4. |
| function | `desktop_app/smoke/runner.py:60` | `complete_smoke` | 175 | T5-E5 DONE: complete definition moved verbatim to its final owner; justified exception in 10.4. |
| function | `desktop_app/smoke/recovery.py:59` | `_prepare_plan` | 58 | Pre-existing definition (58 lines at base `desktop_app/smoke/recovery.py:59`); only the saved-pool source adapter import target changed. Keep recovery-fixture preparation order; PR E owns smoke decomposition. T5-E5 DONE: final recovery owner retained verbatim, including its 40-second cap and reserve. |
| function | `desktop_app/smoke/recovery.py:119` | `run_recovery_smoke` | 147 | Pre-existing definition, verbatim vs base `desktop_app/smoke/recovery.py:119` (147 lines). Retain the existing smoke verification sequence; PR E owns smoke decomposition. T5-E5 DONE: final recovery owner retained verbatim, including its 40-second cap and reserve. |
| function | `quantlab/assistant/adapters/chatgpt/account_store.py:25` | `_open_account_controls` | 58 | Grew from base `quantlab/assistant/adapters/chatgpt/provider.py:459` (45 lines) by 13 lines solely through formatting/spacing; AST identical (including literals). Keep control-store transaction/locking and failure cleanup together. |
| function | `quantlab/assistant/adapters/chatgpt/account_store.py:106` | `_installation_barrier` | 74 | Grew from base `quantlab/assistant/adapters/chatgpt/provider.py:525` (57 lines) by 17 lines solely through formatting/spacing; AST identical (including literals). Keep control-store transaction/locking and failure cleanup together. |
| function | `quantlab/assistant/adapters/chatgpt/auth.py:137` | `accept_callback` | 71 | Pre-existing definition, verbatim vs base `quantlab/assistant/adapters/chatgpt/auth.py:630` (71 lines). Keep OAuth callback validation and session admission together. |
| function | `quantlab/assistant/adapters/chatgpt/connection_probe.py:7` | `run_probe` | 66 | Moved from base `desktop_app/features/assistant/connection_test.py:80` (67 lines); import owners changed, comments shortened and generator expressions parenthesized (66 lines now). Keep one bounded worker probe with sanitized event projection. |
| function | `quantlab/assistant/adapters/chatgpt/connection_worker.py:35` | `run_connection_request` | 155 | Moved from base `desktop_app/features/assistant/connection.py:1300` (163 lines); worker/auth/probe imports now address extracted owners, comments removed and expressions parenthesized (155 lines now). Keep the action dispatch and its cancellation/finally cleanup together. |
| function | `quantlab/assistant/adapters/chatgpt/finished_reconciliation.py:21` | `_finished_request_snapshot` | 59 | Moved verbatim from base `quantlab/assistant/adapters/chatgpt/provider.py:911` (59 lines). Keep the finished-request evidence snapshot checks together. |
| function | `quantlab/assistant/adapters/chatgpt/identity.py:63` | `request` | 64 | Grew from base `quantlab/assistant/adapters/chatgpt/auth.py:143` (61 lines) by 3 lines solely through formatting/spacing; AST identical (including literals). Keep the bounded TLS/identity verification operation and its rejection ordering together. |
| function | `quantlab/assistant/adapters/chatgpt/identity.py:164` | `verify` | 58 | Grew from base `quantlab/assistant/adapters/chatgpt/auth.py:241` (46 lines) by 12 lines solely through formatting/spacing; AST identical (including literals). Keep the bounded TLS/identity verification operation and its rejection ordering together. |
| file | `quantlab/assistant/adapters/chatgpt/provider.py:1` | `<module>` | 591 | Provider residue from base `quantlab/assistant/adapters/chatgpt/provider.py:1` (1460 lines); transport, stream, protocol, account controls and reconciliation internals extracted. Remaining provider execution/catalog and reconciliation entry operations stay together (591 lines); not a claim of file byte identity. |
| function | `quantlab/assistant/adapters/chatgpt/provider.py:257` | `_execute` | 82 | Pre-existing definition, verbatim vs base `quantlab/assistant/adapters/chatgpt/provider.py:1318` (82 lines). Keep provider execution or reconciliation admission and cleanup together. |
| function | `quantlab/assistant/adapters/chatgpt/provider.py:465` | `resolve_finished_unknown_request` | 86 | Pre-existing definition, verbatim vs base `quantlab/assistant/adapters/chatgpt/provider.py:1005` (86 lines). Keep provider execution or reconciliation admission and cleanup together. |
| function | `quantlab/assistant/adapters/chatgpt/resolution_audit.py:134` | `_confirmed_registration` | 62 | Moved/reformatted from base `quantlab/assistant/adapters/chatgpt/provider.py:844` (65 lines); AST identical (including literals), 3 fewer physical lines. Keep confirmed registration/digest binding checks together. |
| function | `quantlab/assistant/adapters/chatgpt/transport.py:31` | `_response` | 86 | Grew from base `quantlab/assistant/adapters/chatgpt/provider.py:300` (62 lines) by 24 lines solely through formatting/spacing; AST identical (including literals). Keep the bounded HTTP response/close lifecycle together. |
| file | `quantlab/assistant/application/connection_contracts.py:1` | `<module>` | 420 | Assembled inherited request/event/subscription contracts and allowlisted constants from base `desktop_app/features/assistant/connection.py:1` (1462-line source module; contracts precede ConnectionController at line 427). 420-line Qt-free contract owner keeps payload validation and its schemas together; presentation-dependent mask lookup is an explicit literal here. |
| function | `quantlab/assistant/application/connection_contracts.py:128` | `official_authorization_url` | 51 | Moved/reformatted from base `desktop_app/features/assistant/connection.py:126` (51 lines); AST identical (including literals), 0 fewer physical lines. Keep the complete allowlisted event/URL validation contract together. |
| function | `quantlab/assistant/application/connection_contracts.py:248` | `__post_init__` | 66 | Moved/reformatted from base `desktop_app/features/assistant/connection.py:344` (53 lines); AST identical (including literals), 1 fewer physical lines. Keep the complete allowlisted event/URL validation contract together. |
| function | `quantlab/assistant/application/connection_contracts.py:341` | `__post_init__` | 52 | Moved/reformatted from base `desktop_app/features/assistant/connection.py:344` (53 lines); AST identical (including literals), 1 fewer physical lines. Keep the complete allowlisted event/URL validation contract together. |
| class | `quantlab/assistant/application/connection_controller.py:34` | `ConnectionStateMachine` | 354 | Extracted/renamed from ConnectionController at base `desktop_app/features/assistant/connection.py:427` (397 lines). Qt signals and localized text moved behind emit/present callbacks, leaving a 354-line application state machine. Keep request/quiescence/terminal/account state transitions in one owner. |
| function | `quantlab/assistant/application/connection_controller.py:91` | `request` | 76 | Moved from base `desktop_app/features/assistant/connection.py:488` (80 lines); text/signal mutations routed through present/emit callbacks and expressions parenthesized (76 lines now). Keep request admission, quiescence and dispatch as one transition. |
| function | `quantlab/assistant/application/connection_controller.py:183` | `apply_event` | 61 | Moved from base `desktop_app/features/assistant/connection.py:584` (69 lines); localized output and signals delegated through present/emit callbacks (61 lines now). Keep terminal-event state transition and sanitized presentation dispatch together. |
| function | `quantlab/assistant/domain/auth_protocol.py:115` | `_validate_record` | 72 | Grew from base `quantlab/assistant/adapters/chatgpt/auth.py:289` (46 lines) by 26 lines solely through formatting/spacing; AST identical (including literals). Keep the complete credential-record schema validation together. |
| function | `quantlab/backup_inspection.py:89` | `inspect_archive` | 69 | Pre-existing definition, verbatim vs base `quantlab/backup_inspection.py:88` (69 lines). Keep archive path/member validation and manifest inspection together. |
| file | `quantlab/desktop_runtime.py:1` | `<module>` | 860 | Runtime residue from base `quantlab/desktop_runtime.py:1` (1840 lines); backup/process/request/worker responsibilities extracted. PR E (R4 research-core layering) further-extraction plan for the current 860-line residue (all ranges below refer to current `quantlab/desktop_runtime.py`): workspace schema/marker IO (65-86, 109-154) and AppPaths/WorkspaceLocator discovery, bootstrap pointer and path admission (167-360) -> `quantlab/research_core/adapters/workspace_store.py`; SettingsStore version validation and persistence (363-380) -> `quantlab/research_core/adapters/settings_store.py`, with bounded JSON encoding/reading (58-62, 157-164) -> `quantlab/research_core/adapters/state_json.py` for workspace, settings and event-log consumers; runtime-safety checks: SQLite WAL admission (89-106) and RuntimeGuard startup/session-marker, clock discontinuity and reconciliation-required state (549-574) -> `quantlab/research_core/adapters/runtime_safety.py` (an adapter because it performs SQLite/filesystem IO); bounded redacted event-log rotation/validation (484-546) -> `quantlab/research_core/adapters/event_log.py`, with an injected fixed error-code catalog; JobManager admission, walk-forward ownership proof, deadlines, cancellation and quiescence/release orchestration (577-860) -> `quantlab/research_core/application/job_manager.py`, using the existing `ports/jobs.py` process/storage ports and request service; walk-forward ownership-file IO (626-663) -> `quantlab/research_core/adapters/walk_forward_owner.py` behind the storage port, so application orchestration does not import storage adapters; default adapter construction (38-45) -> composition in `desktop_app/research_bootstrap.py`. Credential handling (CredentialVault 383-464, DesktopCredentialReference 467-481) -> kept: `quantlab/desktop_runtime.py` in PR E; ChatGPT G3 vault imports CredentialVault._crypt and atomic_write here (`quantlab/assistant/adapters/chatgpt/vault.py:132-172`), and the pickle-safe reference must continue resolving secrets only in the HTTP child. Retain that DPAPI/bootstrap credential boundary and the runtime_support atomic_write binding (23-28) until a separately reviewed auth/provenance migration can update all consumers without a re-export shim or historical-profile changes. PR E must update consumers directly, preserve workspace/WAL write ordering, fixed error codes and process-local recovery proofs, and measure every new owner against the section 4 size targets; no code moves in r11. |
| function | `quantlab/desktop_runtime.py:267` | `_validate` | 63 | Grew from base `quantlab/desktop_runtime.py:325` (60 lines) by 3 lines solely for the deferred BackupManager adapter import, comment and blank line. Keep the workspace-path admission/probe checks together. |
| file | `quantlab/research.py:1` | `<module>` | 1038 | G3 research residue from base `quantlab/research.py:1` (1093 lines); receipt validation extracted and engine_source_hashes explicitly includes its new owner, leaving 1038 lines. Owner-approved split retains remaining historical source text; this file is not byte-identical to the PR base and remains formatter-excluded. |
| function | `quantlab/research.py:308` | `generate` | 66 | Pre-existing definition, verbatim vs base `quantlab/research.py:307` (66 lines). Retain the existing formatter-excluded G3 campaign/safety operation. |
| function | `quantlab/research.py:493` | `_campaign_config` | 54 | Pre-existing definition, verbatim vs base `quantlab/research.py:492` (54 lines). Retain the existing formatter-excluded G3 campaign/safety operation. |
| function | `quantlab/research.py:582` | `_reserve_holdout` | 80 | Pre-existing definition, verbatim vs base `quantlab/research.py:581` (80 lines). Retain the existing formatter-excluded G3 campaign/safety operation. |
| function | `quantlab/research.py:751` | `run_campaign` | 216 | Pre-existing definition, 216 lines at base `quantlab/research.py:806`; only engine_source_hashes path construction and the receipts.py provenance entry changed. Retain ordered campaign/checkpoint/holdout handling in the formatter-excluded G3 research residue. |
| function | `quantlab/research.py:969` | `reconcile_interrupted_campaign` | 70 | Pre-existing definition, verbatim vs base `quantlab/research.py:1024` (70 lines). Retain the existing formatter-excluded G3 campaign/safety operation. |
| file | `quantlab/research_analysis.py:1` | `<module>` | 545 | Pre-existing file, 545 lines at base `quantlab/research_analysis.py:1`; only saved-pool source adapter and extracted receipt-validator imports changed. Keep existing analysis provenance/build/run/reconcile owners; no span growth. |
| function | `quantlab/research_analysis.py:125` | `build_analysis_packet` | 136 | Pre-existing definition, 136 lines at base `quantlab/research_analysis.py:125`; only the saved-pool source adapter import changed. Keep ordered packet/provenance construction; no span growth. |
| function | `quantlab/research_analysis.py:390` | `run_analysis` | 70 | Pre-existing definition, verbatim vs base `quantlab/research_analysis.py:390` (70 lines). Retain the existing analysis execution/reconciliation ordering. |
| function | `quantlab/research_analysis.py:480` | `_reconcile_analysis` | 66 | Pre-existing definition, verbatim vs base `quantlab/research_analysis.py:480` (66 lines). Retain the existing analysis execution/reconciliation ordering. |
| function | `quantlab/research_core/adapters/job_process.py:20` | `__init__` | 64 | Moved verbatim from base `quantlab/desktop_runtime.py:1060` (64 lines). Keep Windows process-tree admission/handle ownership together. |
| function | `quantlab/research_core/adapters/job_process.py:128` | `_launch_job_process` | 65 | Grew from base `quantlab/desktop_runtime.py:1509` (63 lines) by 2 lines for the job_worker import and spacing; worker/registrar references qualified and relative imports relocated. Keep spawn, recovery-tree admission and failure cleanup together. |
| function | `quantlab/research_core/adapters/job_process.py:264` | `_drain` | 60 | Extracted from nested drain at base `quantlab/desktop_runtime.py:1628` (64 lines, inside JobManager.poll); now explicit self/events parameters and compacted condition (60 lines). Keep the bounded IPC validation and terminal-packet ordering as one operation. |
| function | `quantlab/research_core/adapters/job_worker.py:106` | `_job_worker` | 83 | Moved from base `quantlab/desktop_runtime.py:972` (83 lines); only three relative imports made absolute. Keep the worker result/error/finally lifecycle and credential-safe error projection together. |
| function | `quantlab/research_core/adapters/saved_pool_source.py:230` | `_validate_source_registry` | 68 | Grew from base `quantlab/saved_candidate_pool.py:1683` (47 lines) by 21 lines solely through formatting/spacing; AST identical (including literals). Keep original source-registry identity/reservation validation together. |
| function | `quantlab/research_core/adapters/workspace_backup.py:63` | `_recover` | 55 | Moved from base `quantlab/desktop_runtime.py:656` (55 lines); only the analysis_recovery relative import made absolute. Keep restore transaction and epoch recovery ordering. |
| function | `quantlab/research_core/adapters/workspace_backup.py:152` | `_create` | 54 | Moved verbatim from base `quantlab/desktop_runtime.py:745` (54 lines). Keep backup publication and transaction cleanup together. |
| function | `quantlab/research_core/adapters/workspace_backup.py:215` | `_restore` | 80 | Moved from base `quantlab/desktop_runtime.py:808` (80 lines); only the analysis_recovery relative import made absolute. Keep validated restore, epoch advancement and rollback ordering together. |
| function | `quantlab/research_core/application/job_requests.py:132` | `_prepare_analysis_job` | 67 | Moved from base `quantlab/desktop_runtime.py:1376` (67 lines); method de-indented into application function and relative imports made absolute. Keep approved-plan and recovery-proof request checks together. |
| function | `quantlab/research_core/application/job_requests.py:201` | `_prepare_other_job` | 64 | Moved/reformatted from base `quantlab/desktop_runtime.py:1444` (64 lines); AST identical (including literals), 0 fewer physical lines. Keep operation-specific request admission and deadline checks together. |
| function | `quantlab/research_core/application/saved_pool_attempts.py:101` | `_admit_source_attempt` | 120 | Grew from base `quantlab/saved_candidate_pool.py:1910` (78 lines) by 42 lines solely through formatting/spacing; AST identical (including literals). Keep attempt identity, lineage, output and result evidence validation together. |
| file | `quantlab/research_core/application/saved_pool_validation.py:1` | `<module>` | 442 | Assembled inherited evidence validators from base `quantlab/saved_candidate_pool.py:1` (2063-line source module), including provider (1532), snapshot (1582) and ChatGPT evidence (1845). The 442-line application owner keeps snapshot/provenance checks together; multiline formatting and injected frozen-profile arguments explain the larger individual spans. |
| function | `quantlab/research_core/application/saved_pool_validation.py:48` | `_validate_provider` | 56 | Grew from base `quantlab/saved_candidate_pool.py:1532` (48 lines) by 8 lines from multiline predicate formatting and spacing; the value_bounds import is now absolute. Keep the complete allowlisted provider/limit validation in one operation. |
| function | `quantlab/research_core/application/saved_pool_validation.py:106` | `validate_admission_snapshot` | 166 | Grew from base `quantlab/saved_candidate_pool.py:1582` (91 lines) by 75 lines: multiline required-field tuples/predicates plus explicit profiles/audited_producer keyword inputs replacing frozen-module globals. Keep atomic snapshot identity, count, event-bound and attempt-chain validation together. |
| function | `quantlab/research_core/application/saved_pool_validation.py:285` | `_validate_chatgpt_provider` | 113 | Grew from base `quantlab/saved_candidate_pool.py:1845` (63 lines) by 50 lines from multiline descriptor/limit/request literals and predicates plus split research/receipt imports. Keep archived descriptor and request/receipt consistency checks together; no new provider calls. |
| function | `quantlab/research_core/application/walk_forward_operations.py:150` | `execute_walk_forward` | 57 | Moved from base `desktop_app/features/walk_forward/presenter.py:214` (58 lines); inject dataset_loader instead of the UI inputs object, resolve research_controls in application code, relocate saved-pool import and shorten comments; merged inputs-port forwarding restores the caller-supplied controls and dataset (57 lines now). Keep operation admission and immutable preview/run binding together. |
| function | `quantlab/research_core/domain/receipts.py:9` | `_validated_receipt_snapshot` | 57 | Moved verbatim from base `quantlab/research.py:727` (57 lines). Keep strict receipt-envelope rejection and credential-safe projection together. |
| file | `quantlab/saved_candidate_pool.py:1` | `<module>` | 1439 | Frozen historical producer/profile blocks retained in the source owner from base `quantlab/saved_candidate_pool.py:1` (2063 lines); source/admission helpers extracted and an explicit current split profile added (1439 lines now). Historical literal bytes stay frozen; the file as a whole changed and remains formatter-excluded. |
| function | `quantlab/saved_candidate_pool.py:1322` | `admit_saved_campaign_pool` | 65 | Pre-existing definition, verbatim vs base `quantlab/saved_candidate_pool.py:1465` (65 lines). Retain the admission entry operation beside its frozen producer profiles. |
| file | `quantlab/walk_forward.py:1` | `<module>` | 814 | Grew from base `quantlab/walk_forward.py:1` (810 lines) by 4 lines: import frozen profile values explicitly and pass them to the extracted validator (one call expanded). Keep the existing walk-forward execution/state protocol. |
| function | `quantlab/walk_forward.py:81` | `__post_init__` | 78 | Grew from base `quantlab/walk_forward.py:81` (77 lines) by 1 line for explicit frozen-profile imports/validator inputs. Existing WalkForwardPlan admission checks retained together. |
| function | `quantlab/walk_forward.py:361` | `_validate_state` | 122 | Grew from base `quantlab/walk_forward.py:360` (119 lines) by 3 lines for explicit frozen-profile imports and the expanded validator call. Keep persisted-state validation as one ordered rejection sequence. |
| function | `quantlab/walk_forward.py:569` | `run_walk_forward` | 56 | Pre-existing definition, verbatim vs base `quantlab/walk_forward.py:565` (56 lines). Retain the existing walk-forward execution/checkpoint ordering. |
| function | `tools/bench_worker_latency.py:114` | `main` | 71 | Pre-existing definition, verbatim vs base `tools/bench_worker_latency.py:111` (71 lines). Existing diagnostic/test-orchestration tooling; retain its ordered operation and cleanup outside runtime decomposition. |
| file | `tools/diagnose_paper_replay.py:1` | `<module>` | 1071 | Grew from base `tools/diagnose_paper_replay.py:1` (1070 lines) by 1 line: import the extracted job_worker adapter and redirect worker patch ownership. Existing diagnostic instrumentation retained as tooling, outside runtime decomposition. |
| function | `tools/diagnose_paper_replay.py:76` | `_instrument_connect` | 57 | Pre-existing definition, verbatim vs base `tools/diagnose_paper_replay.py:74` (57 lines). Existing diagnostic/test-orchestration tooling; retain its ordered operation and cleanup outside runtime decomposition. |
| function | `tools/diagnose_paper_replay.py:162` | `_diagnosed_worker` | 89 | Pre-existing definition, verbatim vs base `tools/diagnose_paper_replay.py:160` (89 lines). Existing diagnostic/test-orchestration tooling; retain its ordered operation and cleanup outside runtime decomposition. |
| function | `tools/diagnose_paper_replay.py:331` | `_journal_mode_probe` | 69 | Pre-existing definition, verbatim vs base `tools/diagnose_paper_replay.py:329` (69 lines). Existing diagnostic/test-orchestration tooling; retain its ordered operation and cleanup outside runtime decomposition. |
| function | `tools/diagnose_paper_replay.py:440` | `observe` | 99 | Pre-existing diagnostic (100 lines at base `tools/diagnose_paper_replay.py:438`); patches now address job_worker and the obsolete runtime import was removed (99 lines now). Keep patch restoration and fixture cleanup in the same observation lifecycle. |
| function | `tools/diagnose_paper_replay.py:637` | `_connection_probe` | 172 | Pre-existing definition, verbatim vs base `tools/diagnose_paper_replay.py:636` (172 lines). Existing diagnostic/test-orchestration tooling; retain its ordered operation and cleanup outside runtime decomposition. |
| function | `tools/diagnose_paper_replay.py:811` | `_connection_case` | 145 | Pre-existing definition, verbatim vs base `tools/diagnose_paper_replay.py:810` (145 lines). Existing diagnostic/test-orchestration tooling; retain its ordered operation and cleanup outside runtime decomposition. |
| function | `tools/diagnose_paper_replay.py:967` | `observe_connections` | 59 | Pre-existing definition, verbatim vs base `tools/diagnose_paper_replay.py:966` (59 lines). Existing diagnostic/test-orchestration tooling; retain its ordered operation and cleanup outside runtime decomposition. |
| function | `tools/quality_gate.py:130` | `scan` | 88 | Grew from base `tools/quality_gate.py:130` (86 lines) by 2 lines: identity.py added to the existing credential/desktop source-owner sets after extraction. Keep the static scanner in one pass; no gate rule removed. |
| function | `tools/refactor/split_core_assistant.py:105` | `references` | 85 | One-shot migration script: ordered assistant import/patch ownership rules and C-owned exclusion table kept as one readable sequence so a reviewer can replay the migration; not imported by product code. |
| function | `tools/refactor/split_core_controller_fixes.py:18` | `rewrite` | 115 | One-shot migration script: ordered controller-discovered source-owner and current-profile corrections kept as one readable sequence so a reviewer can replay the migration; not imported by product code. |
| function | `tools/refactor/split_core_lock_paths.py:42` | `update` | 52 | One-shot migration script: ordered explicit G3 lock paths, Ruff exclusions and inventory updates kept as one readable sequence so a reviewer can replay the migration; not imported by product code. |
| function | `tools/refactor/split_core_profile.py:32` | `emit` | 64 | One-shot migration script: ordered historical-byte checks, current producer-profile generation and fixture pin updates kept as one readable sequence so a reviewer can replay the migration; not imported by product code. |
| function | `tools/refactor/split_core_r3c.py:80` | `repair_profiles` | 66 | One-shot migration script: ordered historical/current source-fixture and profile repair rules kept as one readable sequence so a reviewer can replay the migration; not imported by product code. |
| function | `tools/refactor/split_core_r4.py:108` | `repair` | 107 | One-shot migration script: ordered C/D integration owner-map and import/patch repair rules kept as one readable sequence so a reviewer can replay the migration; not imported by product code. |
| function | `tools/refactor/split_core_r4.py:269` | `scan_desktop_r7` | 98 | One-shot migration script: ordered desktop import, module-attribute and literal patch-seam verification steps kept as one readable sequence so a reviewer can replay the migration; not imported by product code. |
| file | `tools/refactor/split_core_runtime.py:1` | `<module>` | 626 | One-shot migration script: ordered runtime/saved-pool extraction owner tables and their caller/patch repair stages kept as one readable sequence so a reviewer can replay the migration; not imported by product code. |
| function | `tools/refactor/split_core_runtime.py:46` | `saved_pool` | 74 | One-shot migration script: ordered saved-pool domain/source/validation/attempt owner tables and generated module text kept as one readable sequence so a reviewer can replay the migration; not imported by product code. |
| function | `tools/refactor/split_core_runtime.py:122` | `runtime` | 141 | One-shot migration script: ordered backup/process/worker/request/protocol owner tables and generated module text kept as one readable sequence so a reviewer can replay the migration; not imported by product code. |
| function | `tools/refactor/split_core_runtime.py:265` | `references` | 84 | One-shot migration script: ordered runtime adapter import and caller lookup rewrite rules kept as one readable sequence so a reviewer can replay the migration; not imported by product code. |
| function | `tools/refactor/split_core_runtime.py:351` | `finalize_patch_targets` | 57 | One-shot migration script: ordered test mock/patch lookup ownership rewrite rules kept as one readable sequence so a reviewer can replay the migration; not imported by product code. |
| function | `tools/refactor/split_core_runtime.py:470` | `repair_r3a` | 147 | One-shot migration script: ordered lifecycle ownership, port construction and reference lookup repairs kept as one readable sequence so a reviewer can replay the migration; not imported by product code. |
| function | `tools/refactor/split_core_test_paths.py:20` | `rewrite` | 71 | One-shot migration script: ordered historical/current test-source ownership and patch-path rewrite rules kept as one readable sequence so a reviewer can replay the migration; not imported by product code. |
| file | `tools/refactor/split_core_ui.py:1` | `<module>` | 692 | One-shot migration script: ordered connection/walk-forward owner tables, extraction text and caller/boundary repair stages kept as one readable sequence so a reviewer can replay the migration; not imported by product code. |
| function | `tools/refactor/split_core_ui.py:26` | `extract_connection` | 139 | One-shot migration script: ordered connection contract/controller/presenter owner tables and generated module text kept as one readable sequence so a reviewer can replay the migration; not imported by product code. |
| function | `tools/refactor/split_core_ui.py:167` | `extract_walk_forward` | 95 | One-shot migration script: ordered walk-forward operation/projection owner tables and generated module text kept as one readable sequence so a reviewer can replay the migration; not imported by product code. |
| function | `tools/refactor/split_core_ui.py:285` | `migrate_references` | 58 | One-shot migration script: ordered connection/walk-forward symbol-owner tables and caller rewrite rules kept as one readable sequence so a reviewer can replay the migration; not imported by product code. |
| function | `tools/refactor/split_core_ui.py:350` | `finish_boundaries` | 158 | One-shot migration script: ordered UI/application boundary, port and worker rewrite rules kept as one readable sequence so a reviewer can replay the migration; not imported by product code. |
| function | `tools/refactor/split_core_ui.py:607` | `repair_r3b_references` | 71 | One-shot migration script: ordered error-catalog, presenter and worker lookup rewrite rules kept as one readable sequence so a reviewer can replay the migration; not imported by product code. |
| function | `tools/research_campaign.py:21` | `run_fixture_campaign` | 75 | Pre-existing definition (75 lines at base `tools/research_campaign.py:21`); only _WindowsProcessTree import redirected to the process adapter. Keep fixture process, timeout and output verification ordering. |
| file | `tools/run_test_group.py:1` | `<module>` | 620 | Pre-existing tooling file (620 lines at base `tools/run_test_group.py:1`); only _WindowsProcessTree import target changed. Test-group scheduling/ownership decomposition is outside PR D runtime scope. |
| function | `tools/run_test_group.py:319` | `run_parallel` | 116 | Pre-existing definition, verbatim vs base `tools/run_test_group.py:319` (116 lines). Existing diagnostic/test-orchestration tooling; retain its ordered operation and cleanup outside runtime decomposition. |
| function | `tools/run_test_group.py:479` | `main` | 138 | Pre-existing definition, verbatim vs base `tools/run_test_group.py:479` (138 lines). Existing diagnostic/test-orchestration tooling; retain its ordered operation and cleanup outside runtime decomposition. |
| function | `tools/ui_readability_audit.py:120` | `run` | 77 | Grew from base `tools/ui_readability_audit.py:120` (76 lines) by 1 line solely to split the BackupManager import to the extracted adapter. Keep the existing audit capture/cleanup lifecycle. |
| function | `tools/ui_redesign_preview.py:27` | `build_window` | 59 | Grew from base `tools/ui_redesign_preview.py:27` (58 lines) by 1 line solely to split the BackupManager import to the extracted adapter. Keep existing preview fixture construction ordering. |
| function | `tools/ui_redesign_preview.py:88` | `capture` | 82 | Pre-existing definition, verbatim vs base `tools/ui_redesign_preview.py:87` (82 lines). Existing diagnostic/test-orchestration tooling; retain its ordered operation and cleanup outside runtime decomposition. |
| function | `tools/ui_snapshot.py:85` | `page_metrics` | 53 | Pre-existing definition, verbatim vs base `tools/ui_snapshot.py:85` (53 lines). Existing diagnostic/test-orchestration tooling; retain its ordered operation and cleanup outside runtime decomposition. |
| function | `tools/ui_snapshot.py:206` | `capture` | 137 | Grew from base `tools/ui_snapshot.py:206` (136 lines) by 1 line solely to split the BackupManager import to the extracted adapter. Keep snapshot widget traversal/capture/cleanup together. |

### 10.4 PR E size exceptions

E5 smoke plan: **DONE**. Direct owners: fixtures, auth, market, history,
walk_forward, lifecycle and runner under desktop_app/smoke/. Package metadata
exports no implementation names. All moved definitions retain exact source bytes;
runner callbacks, recovery helper, timeouts and terminal evidence remain whole.

E3 desktop_runtime and E4 market_history plans: DONE. The history domain owns
session values, policy checks and canonical digests; decoder owns tick parsing and
bar/provenance projection; cache adapter owns bounded local IO, locks and atomic
publication; application owns import sequencing through HistoryStorage. The old
market_history location contains metadata only, no imports or re-exported names.
Every other consumer uses its direct owner. MarketDataProvider is wired by a plain
composition registry; market widgets receive typed services through PageHost.

Measurements retain the existing C/D bases and replace their rows for E changes
since `909fc49`. All current exceptions are listed with exact AST spans.

| kind | path | name | lines | justification |
|---|---|---|---:|---|
| file | `desktop.py:1` | `<module>` | 422 | Inherited frozen composition root; E9 removes unused class imports only. Construction still imports the same class through create_job_manager; startup, shutdown and side effects are preserved. |
| function | `desktop.py:171` | `run_gui` | 208 | Inherited frozen composition root; E9 removes unused class imports only. Construction still imports the same class through create_job_manager; startup, shutdown and side effects are preserved. |
| function | `desktop_app/features/assistant/chatgpt_reconciliation.py:10` | `__init__` | 59 | Inherited existing lifecycle or tooling responsibility; E adjusts only owner references, composed construction or injected IO ports. Keep ordered validation, persistence and cleanup together. |
| file | `desktop_app/features/assistant/connection.py:1` | `<module>` | 449 | Inherited existing lifecycle or tooling responsibility; E adjusts only owner references, composed construction or injected IO ports. Keep ordered validation, persistence and cleanup together. |
| class | `desktop_app/features/assistant/connection.py:11` | `ChatGPTConnectionPanel` | 439 | Inherited existing lifecycle or tooling responsibility; E adjusts only owner references, composed construction or injected IO ports. Keep ordered validation, persistence and cleanup together. |
| function | `desktop_app/features/assistant/connection.py:14` | `__init__` | 109 | Inherited existing lifecycle or tooling responsibility; E adjusts only owner references, composed construction or injected IO ports. Keep ordered validation, persistence and cleanup together. |
| function | `desktop_app/features/assistant/connection.py:294` | `_render` | 101 | Inherited existing lifecycle or tooling responsibility; E adjusts only owner references, composed construction or injected IO ports. Keep ordered validation, persistence and cleanup together. |
| function | `desktop_app/features/assistant/worker.py:35` | `_chatgpt_reply` | 99 | Inherited existing lifecycle or tooling responsibility; E adjusts only owner references, composed construction or injected IO ports. Keep ordered validation, persistence and cleanup together. |
| function | `desktop_app/features/backtest/summary.py:51` | `backtest_summary_text` | 71 | Inherited existing lifecycle or tooling responsibility; E adjusts only owner references, composed construction or injected IO ports. Keep ordered validation, persistence and cleanup together. |
| file | `desktop_app/features/compare/compare.py:1` | `<module>` | 457 | Inherited existing lifecycle or tooling responsibility; E adjusts only owner references, composed construction or injected IO ports. Keep ordered validation, persistence and cleanup together. |
| class | `desktop_app/features/compare/compare.py:33` | `ComparePage` | 425 | Inherited existing lifecycle or tooling responsibility; E adjusts only owner references, composed construction or injected IO ports. Keep ordered validation, persistence and cleanup together. |
| function | `desktop_app/features/compare/compare.py:83` | `_analysis_section` | 56 | Inherited existing lifecycle or tooling responsibility; E adjusts only owner references, composed construction or injected IO ports. Keep ordered validation, persistence and cleanup together. |
| function | `desktop_app/features/compare/compare.py:308` | `_refresh_recovery_controls` | 66 | Inherited existing lifecycle or tooling responsibility; E adjusts only owner references, composed construction or injected IO ports. Keep ordered validation, persistence and cleanup together. |
| function | `desktop_app/features/compare/compare.py:375` | `_analysis_event` | 51 | Inherited existing lifecycle or tooling responsibility; E adjusts only owner references, composed construction or injected IO ports. Keep ordered validation, persistence and cleanup together. |
| function | `desktop_app/features/data/data.py:17` | `__init__` | 124 | Inherited existing lifecycle or tooling responsibility; E adjusts only owner references, composed construction or injected IO ports. Keep ordered validation, persistence and cleanup together. |
| function | `desktop_app/features/market/history_dialog.py:31` | `__init__` | 103 | Inherited existing lifecycle or tooling responsibility; E adjusts only owner references, composed construction or injected IO ports. Keep ordered validation, persistence and cleanup together. |
| function | `desktop_app/features/market/indicator_controls.py:27` | `_build_market_indicators` | 57 | Inherited existing lifecycle or tooling responsibility; E adjusts only owner references, composed construction or injected IO ports. Keep ordered validation, persistence and cleanup together. |
| function | `desktop_app/features/market/market.py:69` | `load_market_cache` | 75 | Inherited existing lifecycle or tooling responsibility; E4 changes only direct owner references or composed ports; preserve ordered validation and cleanup. |
| function | `desktop_app/features/market/market.py:145` | `bind_result_layers` | 83 | Inherited existing lifecycle or tooling responsibility; E4 changes only direct owner references or composed ports; preserve ordered validation and cleanup. |
| class | `desktop_app/features/settings/settings.py:13` | `SettingsPage` | 305 | Inherited existing lifecycle or tooling responsibility; E adjusts only owner references, composed construction or injected IO ports. Keep ordered validation, persistence and cleanup together. |
| function | `desktop_app/features/settings/settings.py:156` | `_chatgpt_event` | 61 | Inherited existing lifecycle or tooling responsibility; E adjusts only owner references, composed construction or injected IO ports. Keep ordered validation, persistence and cleanup together. |
| function | `desktop_app/features/strategy/redesign_strategy_layout.py:171` | `build_strategy` | 68 | Inherited existing lifecycle or tooling responsibility; E adjusts only owner references, composed construction or injected IO ports. Keep ordered validation, persistence and cleanup together. |
| function | `desktop_app/features/strategy/redesign_strategy_layout.py:241` | `build_research` | 125 | Inherited existing lifecycle or tooling responsibility; E adjusts only owner references, composed construction or injected IO ports. Keep ordered validation, persistence and cleanup together. |
| file | `desktop_app/features/strategy/strategy.py:1` | `<module>` | 441 | Inherited existing lifecycle or tooling responsibility; E adjusts only owner references, composed construction or injected IO ports. Keep ordered validation, persistence and cleanup together. |
| class | `desktop_app/features/strategy/strategy.py:13` | `StrategyPage` | 429 | Inherited existing lifecycle or tooling responsibility; E adjusts only owner references, composed construction or injected IO ports. Keep ordered validation, persistence and cleanup together. |
| function | `desktop_app/features/strategy/strategy.py:40` | `_walk_forward_section` | 65 | Inherited existing lifecycle or tooling responsibility; E adjusts only owner references, composed construction or injected IO ports. Keep ordered validation, persistence and cleanup together. |
| function | `desktop_app/features/strategy/strategy.py:246` | `_walk_forward_event` | 85 | Inherited existing lifecycle or tooling responsibility; E adjusts only owner references, composed construction or injected IO ports. Keep ordered validation, persistence and cleanup together. |
| function | `desktop_app/features/walk_forward/presenter.py:84` | `oos_statistics_text` | 62 | Inherited existing lifecycle or tooling responsibility; E adjusts only owner references, composed construction or injected IO ports. Keep ordered validation, persistence and cleanup together. |
| function | `desktop_app/features/walk_forward/presenter.py:170` | `preview_text` | 121 | Inherited existing lifecycle or tooling responsibility; E adjusts only owner references, composed construction or injected IO ports. Keep ordered validation, persistence and cleanup together. |
| function | `desktop_app/features/walk_forward/rows.py:5` | `result_rows` | 52 | Inherited existing lifecycle or tooling responsibility; E adjusts only owner references, composed construction or injected IO ports. Keep ordered validation, persistence and cleanup together. |
| function | `desktop_app/features/walk_forward/wf_wizard.py:146` | `__init__` | 88 | Inherited existing lifecycle or tooling responsibility; E adjusts only owner references, composed construction or injected IO ports. Keep ordered validation, persistence and cleanup together. |
| function | `desktop_app/research_session.py:55` | `open` | 73 | Existing Qt session moved verbatim from research_bootstrap to keep default runtime composition Qt-free; preserve construction, shutdown and signal order. |
| function | `desktop_app/shell/host.py:147` | `_page_services` | 88 | Inherited existing lifecycle or tooling responsibility; E4 changes only direct owner references or composed ports; preserve ordered validation and cleanup. |
| function | `desktop_app/shell/window.py:96` | `closeEvent` | 61 | Inherited existing lifecycle or tooling responsibility; E adjusts only owner references, composed construction or injected IO ports. Keep ordered validation, persistence and cleanup together. |
| function | `desktop_app/smoke/auth.py:10` | `_auth_smoke_dependencies` | 90 | T5-E5: complete inherited definition moved verbatim; keep ordered fixtures, validation, timer callbacks and terminal evidence together as section 10 specifies no further function split. |
| function | `desktop_app/smoke/history.py:55` | `_check_history_worker_result` | 74 | T5-E5: complete inherited definition moved verbatim; keep ordered fixtures, validation, timer callbacks and terminal evidence together as section 10 specifies no further function split. |
| function | `desktop_app/smoke/history.py:131` | `_history_smoke_ui` | 54 | T5-E5: complete inherited definition moved verbatim; keep ordered fixtures, validation, timer callbacks and terminal evidence together as section 10 specifies no further function split. |
| function | `desktop_app/smoke/market.py:9` | `_market_smoke_ui` | 118 | T5-E5: complete inherited definition moved verbatim; keep ordered fixtures, validation, timer callbacks and terminal evidence together as section 10 specifies no further function split. |
| function | `desktop_app/smoke/recovery.py:59` | `_prepare_plan` | 58 | T5-E5: complete inherited definition moved verbatim; keep ordered fixtures, validation, timer callbacks and terminal evidence together as section 10 specifies no further function split. |
| function | `desktop_app/smoke/recovery.py:119` | `run_recovery_smoke` | 147 | T5-E5: complete inherited definition moved verbatim; keep ordered fixtures, validation, timer callbacks and terminal evidence together as section 10 specifies no further function split. |
| function | `desktop_app/smoke/runner.py:15` | `run_smoke` | 268 | M2 CI: inherit the existing ordered smoke exception; move recovery admission before the walk-forward tail, with timer stop/restart and cleanup evidence; original checks and 120s/40s budgets unchanged. |
| function | `desktop_app/smoke/runner.py:60` | `complete_smoke` | 181 | M2 CI: inherit the existing timer-callback exception; join the original manager before recovery, then run all walk-forward checks; same outer deadline, recovery admission and final predicates. |
| function | `desktop_app/smoke/walk_forward.py:6` | `_walk_forward_smoke_fixture` | 56 | T5-E5: complete inherited definition moved verbatim; keep ordered fixtures, validation, timer callbacks and terminal evidence together as section 10 specifies no further function split. |
| function | `desktop_app/smoke/walk_forward.py:64` | `_check_walk_forward_smoke_result` | 113 | T5-E5: complete inherited definition moved verbatim; keep ordered fixtures, validation, timer callbacks and terminal evidence together as section 10 specifies no further function split. |
| function | `quantlab/assistant/adapters/chatgpt/account_store.py:25` | `_open_account_controls` | 58 | Inherited existing lifecycle or tooling responsibility; E adjusts only owner references, composed construction or injected IO ports. Keep ordered validation, persistence and cleanup together. |
| function | `quantlab/assistant/adapters/chatgpt/account_store.py:106` | `_installation_barrier` | 74 | Inherited existing lifecycle or tooling responsibility; E adjusts only owner references, composed construction or injected IO ports. Keep ordered validation, persistence and cleanup together. |
| function | `quantlab/assistant/adapters/chatgpt/auth.py:137` | `accept_callback` | 71 | Inherited existing lifecycle or tooling responsibility; E adjusts only owner references, composed construction or injected IO ports. Keep ordered validation, persistence and cleanup together. |
| function | `quantlab/assistant/adapters/chatgpt/connection_probe.py:7` | `run_probe` | 66 | Inherited existing lifecycle or tooling responsibility; E adjusts only owner references, composed construction or injected IO ports. Keep ordered validation, persistence and cleanup together. |
| function | `quantlab/assistant/adapters/chatgpt/connection_worker.py:35` | `run_connection_request` | 155 | Inherited existing lifecycle or tooling responsibility; E adjusts only owner references, composed construction or injected IO ports. Keep ordered validation, persistence and cleanup together. |
| function | `quantlab/assistant/adapters/chatgpt/finished_reconciliation.py:21` | `_finished_request_snapshot` | 59 | Inherited existing lifecycle or tooling responsibility; E adjusts only owner references, composed construction or injected IO ports. Keep ordered validation, persistence and cleanup together. |
| function | `quantlab/assistant/adapters/chatgpt/identity.py:63` | `request` | 64 | Inherited existing lifecycle or tooling responsibility; E adjusts only owner references, composed construction or injected IO ports. Keep ordered validation, persistence and cleanup together. |
| function | `quantlab/assistant/adapters/chatgpt/identity.py:164` | `verify` | 58 | Inherited existing lifecycle or tooling responsibility; E adjusts only owner references, composed construction or injected IO ports. Keep ordered validation, persistence and cleanup together. |
| file | `quantlab/assistant/adapters/chatgpt/provider.py:1` | `<module>` | 591 | Inherited existing lifecycle or tooling responsibility; E adjusts only owner references, composed construction or injected IO ports. Keep ordered validation, persistence and cleanup together. |
| function | `quantlab/assistant/adapters/chatgpt/provider.py:257` | `_execute` | 82 | Inherited existing lifecycle or tooling responsibility; E adjusts only owner references, composed construction or injected IO ports. Keep ordered validation, persistence and cleanup together. |
| function | `quantlab/assistant/adapters/chatgpt/provider.py:465` | `resolve_finished_unknown_request` | 86 | Inherited existing lifecycle or tooling responsibility; E adjusts only owner references, composed construction or injected IO ports. Keep ordered validation, persistence and cleanup together. |
| function | `quantlab/assistant/adapters/chatgpt/resolution_audit.py:134` | `_confirmed_registration` | 62 | Inherited existing lifecycle or tooling responsibility; E adjusts only owner references, composed construction or injected IO ports. Keep ordered validation, persistence and cleanup together. |
| function | `quantlab/assistant/adapters/chatgpt/transport.py:31` | `_response` | 86 | Inherited existing lifecycle or tooling responsibility; E adjusts only owner references, composed construction or injected IO ports. Keep ordered validation, persistence and cleanup together. |
| file | `quantlab/assistant/application/connection_contracts.py:1` | `<module>` | 420 | Inherited existing lifecycle or tooling responsibility; E adjusts only owner references, composed construction or injected IO ports. Keep ordered validation, persistence and cleanup together. |
| function | `quantlab/assistant/application/connection_contracts.py:128` | `official_authorization_url` | 51 | Inherited existing lifecycle or tooling responsibility; E adjusts only owner references, composed construction or injected IO ports. Keep ordered validation, persistence and cleanup together. |
| function | `quantlab/assistant/application/connection_contracts.py:248` | `__post_init__` | 66 | Inherited existing lifecycle or tooling responsibility; E adjusts only owner references, composed construction or injected IO ports. Keep ordered validation, persistence and cleanup together. |
| function | `quantlab/assistant/application/connection_contracts.py:341` | `__post_init__` | 52 | Inherited existing lifecycle or tooling responsibility; E adjusts only owner references, composed construction or injected IO ports. Keep ordered validation, persistence and cleanup together. |
| class | `quantlab/assistant/application/connection_controller.py:34` | `ConnectionStateMachine` | 354 | Inherited existing lifecycle or tooling responsibility; E adjusts only owner references, composed construction or injected IO ports. Keep ordered validation, persistence and cleanup together. |
| function | `quantlab/assistant/application/connection_controller.py:91` | `request` | 76 | Inherited existing lifecycle or tooling responsibility; E adjusts only owner references, composed construction or injected IO ports. Keep ordered validation, persistence and cleanup together. |
| function | `quantlab/assistant/application/connection_controller.py:183` | `apply_event` | 61 | Inherited existing lifecycle or tooling responsibility; E adjusts only owner references, composed construction or injected IO ports. Keep ordered validation, persistence and cleanup together. |
| function | `quantlab/assistant/domain/auth_protocol.py:115` | `_validate_record` | 72 | Inherited existing lifecycle or tooling responsibility; E adjusts only owner references, composed construction or injected IO ports. Keep ordered validation, persistence and cleanup together. |
| function | `quantlab/backup_inspection.py:90` | `inspect_archive` | 69 | Inherited existing lifecycle or tooling responsibility; E adjusts only owner references, composed construction or injected IO ports. Keep ordered validation, persistence and cleanup together. |
| file | `quantlab/research.py:1` | `<module>` | 1038 | Inherited existing lifecycle or tooling responsibility; E adjusts only owner references, composed construction or injected IO ports. Keep ordered validation, persistence and cleanup together. |
| function | `quantlab/research.py:308` | `generate` | 66 | Inherited existing lifecycle or tooling responsibility; E adjusts only owner references, composed construction or injected IO ports. Keep ordered validation, persistence and cleanup together. |
| function | `quantlab/research.py:493` | `_campaign_config` | 54 | Inherited existing lifecycle or tooling responsibility; E adjusts only owner references, composed construction or injected IO ports. Keep ordered validation, persistence and cleanup together. |
| function | `quantlab/research.py:582` | `_reserve_holdout` | 80 | Inherited existing lifecycle or tooling responsibility; E adjusts only owner references, composed construction or injected IO ports. Keep ordered validation, persistence and cleanup together. |
| function | `quantlab/research.py:751` | `run_campaign` | 216 | Inherited existing lifecycle or tooling responsibility; E adjusts only owner references, composed construction or injected IO ports. Keep ordered validation, persistence and cleanup together. |
| function | `quantlab/research.py:969` | `reconcile_interrupted_campaign` | 70 | Inherited existing lifecycle or tooling responsibility; E adjusts only owner references, composed construction or injected IO ports. Keep ordered validation, persistence and cleanup together. |
| file | `quantlab/research_analysis.py:1` | `<module>` | 545 | Inherited existing lifecycle or tooling responsibility; E adjusts only owner references, composed construction or injected IO ports. Keep ordered validation, persistence and cleanup together. |
| function | `quantlab/research_analysis.py:125` | `build_analysis_packet` | 136 | Inherited existing lifecycle or tooling responsibility; E adjusts only owner references, composed construction or injected IO ports. Keep ordered validation, persistence and cleanup together. |
| function | `quantlab/research_analysis.py:390` | `run_analysis` | 70 | Inherited existing lifecycle or tooling responsibility; E adjusts only owner references, composed construction or injected IO ports. Keep ordered validation, persistence and cleanup together. |
| function | `quantlab/research_analysis.py:480` | `_reconcile_analysis` | 66 | Inherited existing lifecycle or tooling responsibility; E adjusts only owner references, composed construction or injected IO ports. Keep ordered validation, persistence and cleanup together. |
| function | `quantlab/research_core/adapters/history_decoder.py:90` | `_decode` | 104 | Moved verbatim from market_history: bounded tick decoding, schema validation, source mutation checks and minute projection form one atomic validation pass; retain ordering and error messages. |
| function | `quantlab/research_core/adapters/job_process.py:20` | `__init__` | 64 | Inherited existing lifecycle or tooling responsibility; E adjusts only owner references, composed construction or injected IO ports. Keep ordered validation, persistence and cleanup together. |
| function | `quantlab/research_core/adapters/job_process.py:128` | `_launch_job_process` | 65 | Inherited existing lifecycle or tooling responsibility; E adjusts only owner references, composed construction or injected IO ports. Keep ordered validation, persistence and cleanup together. |
| function | `quantlab/research_core/adapters/job_process.py:264` | `_drain` | 60 | Inherited existing lifecycle or tooling responsibility; E adjusts only owner references, composed construction or injected IO ports. Keep ordered validation, persistence and cleanup together. |
| function | `quantlab/research_core/adapters/job_worker.py:105` | `_job_worker` | 94 | Inherited existing lifecycle or tooling responsibility; E adjusts only owner references, composed construction or injected IO ports. Keep ordered validation, persistence and cleanup together. |
| function | `quantlab/research_core/adapters/market_history.py:84` | `load_history` | 82 | Moved verbatim from market_history: cache schema/digest/session/counter validation must complete before accepting a cached snapshot; preserve fail-closed checks and error messages. |
| function | `quantlab/research_core/adapters/saved_pool_source.py:230` | `_validate_source_registry` | 68 | Inherited existing lifecycle or tooling responsibility; E adjusts only owner references, composed construction or injected IO ports. Keep ordered validation, persistence and cleanup together. |
| function | `quantlab/research_core/adapters/workspace_backup.py:61` | `_recover` | 55 | Inherited existing lifecycle or tooling responsibility; E adjusts only owner references, composed construction or injected IO ports. Keep ordered validation, persistence and cleanup together. |
| function | `quantlab/research_core/adapters/workspace_backup.py:150` | `_create` | 54 | Inherited existing lifecycle or tooling responsibility; E adjusts only owner references, composed construction or injected IO ports. Keep ordered validation, persistence and cleanup together. |
| function | `quantlab/research_core/adapters/workspace_backup.py:213` | `_restore` | 80 | Inherited existing lifecycle or tooling responsibility; E adjusts only owner references, composed construction or injected IO ports. Keep ordered validation, persistence and cleanup together. |
| function | `quantlab/research_core/adapters/workspace_store.py:204` | `_validate` | 63 | Verbatim inherited path admission and write-probe checks; preserve ordered symlink, system-directory, compatibility and permission checks. |
| function | `quantlab/research_core/application/job_requests.py:132` | `_prepare_analysis_job` | 67 | Inherited existing lifecycle or tooling responsibility; E adjusts only owner references, composed construction or injected IO ports. Keep ordered validation, persistence and cleanup together. |
| function | `quantlab/research_core/application/job_requests.py:201` | `_prepare_other_job` | 64 | Inherited existing lifecycle or tooling responsibility; E adjusts only owner references, composed construction or injected IO ports. Keep ordered validation, persistence and cleanup together. |
| function | `quantlab/research_core/application/saved_pool_attempts.py:101` | `_admit_source_attempt` | 120 | Inherited existing lifecycle or tooling responsibility; E adjusts only owner references, composed construction or injected IO ports. Keep ordered validation, persistence and cleanup together. |
| file | `quantlab/research_core/application/saved_pool_validation.py:1` | `<module>` | 442 | Inherited existing lifecycle or tooling responsibility; E adjusts only owner references, composed construction or injected IO ports. Keep ordered validation, persistence and cleanup together. |
| function | `quantlab/research_core/application/saved_pool_validation.py:48` | `_validate_provider` | 56 | Inherited existing lifecycle or tooling responsibility; E adjusts only owner references, composed construction or injected IO ports. Keep ordered validation, persistence and cleanup together. |
| function | `quantlab/research_core/application/saved_pool_validation.py:106` | `validate_admission_snapshot` | 166 | Inherited existing lifecycle or tooling responsibility; E adjusts only owner references, composed construction or injected IO ports. Keep ordered validation, persistence and cleanup together. |
| function | `quantlab/research_core/application/saved_pool_validation.py:285` | `_validate_chatgpt_provider` | 113 | Inherited existing lifecycle or tooling responsibility; E adjusts only owner references, composed construction or injected IO ports. Keep ordered validation, persistence and cleanup together. |
| function | `quantlab/research_core/application/walk_forward_operations.py:150` | `execute_walk_forward` | 57 | Inherited existing lifecycle or tooling responsibility; E adjusts only owner references, composed construction or injected IO ports. Keep ordered validation, persistence and cleanup together. |
| function | `quantlab/research_core/domain/receipts.py:9` | `_validated_receipt_snapshot` | 57 | Inherited existing lifecycle or tooling responsibility; E adjusts only owner references, composed construction or injected IO ports. Keep ordered validation, persistence and cleanup together. |
| file | `quantlab/saved_candidate_pool.py:1` | `<module>` | 1439 | Inherited existing lifecycle or tooling responsibility; E adjusts only owner references, composed construction or injected IO ports. Keep ordered validation, persistence and cleanup together. |
| function | `quantlab/saved_candidate_pool.py:1322` | `admit_saved_campaign_pool` | 65 | Inherited existing lifecycle or tooling responsibility; E adjusts only owner references, composed construction or injected IO ports. Keep ordered validation, persistence and cleanup together. |
| file | `quantlab/walk_forward.py:1` | `<module>` | 814 | Inherited existing lifecycle or tooling responsibility; E adjusts only owner references, composed construction or injected IO ports. Keep ordered validation, persistence and cleanup together. |
| function | `quantlab/walk_forward.py:81` | `__post_init__` | 78 | Inherited existing lifecycle or tooling responsibility; E adjusts only owner references, composed construction or injected IO ports. Keep ordered validation, persistence and cleanup together. |
| function | `quantlab/walk_forward.py:361` | `_validate_state` | 122 | Inherited existing lifecycle or tooling responsibility; E adjusts only owner references, composed construction or injected IO ports. Keep ordered validation, persistence and cleanup together. |
| function | `quantlab/walk_forward.py:569` | `run_walk_forward` | 56 | Inherited existing lifecycle or tooling responsibility; E adjusts only owner references, composed construction or injected IO ports. Keep ordered validation, persistence and cleanup together. |
| function | `tools/bench_worker_latency.py:115` | `main` | 71 | Inherited existing lifecycle or tooling responsibility; E adjusts only owner references, composed construction or injected IO ports. Keep ordered validation, persistence and cleanup together. |
| file | `tools/diagnose_paper_replay.py:1` | `<module>` | 1071 | Inherited existing lifecycle or tooling responsibility; E adjusts only owner references, composed construction or injected IO ports. Keep ordered validation, persistence and cleanup together. |
| function | `tools/diagnose_paper_replay.py:76` | `_instrument_connect` | 57 | Inherited existing lifecycle or tooling responsibility; E adjusts only owner references, composed construction or injected IO ports. Keep ordered validation, persistence and cleanup together. |
| function | `tools/diagnose_paper_replay.py:162` | `_diagnosed_worker` | 89 | Inherited existing lifecycle or tooling responsibility; E adjusts only owner references, composed construction or injected IO ports. Keep ordered validation, persistence and cleanup together. |
| function | `tools/diagnose_paper_replay.py:331` | `_journal_mode_probe` | 69 | Inherited existing lifecycle or tooling responsibility; E adjusts only owner references, composed construction or injected IO ports. Keep ordered validation, persistence and cleanup together. |
| function | `tools/diagnose_paper_replay.py:440` | `observe` | 99 | Inherited existing lifecycle or tooling responsibility; E adjusts only owner references, composed construction or injected IO ports. Keep ordered validation, persistence and cleanup together. |
| function | `tools/diagnose_paper_replay.py:637` | `_connection_probe` | 172 | Inherited existing lifecycle or tooling responsibility; E adjusts only owner references, composed construction or injected IO ports. Keep ordered validation, persistence and cleanup together. |
| function | `tools/diagnose_paper_replay.py:811` | `_connection_case` | 145 | Inherited existing lifecycle or tooling responsibility; E adjusts only owner references, composed construction or injected IO ports. Keep ordered validation, persistence and cleanup together. |
| function | `tools/diagnose_paper_replay.py:967` | `observe_connections` | 59 | Inherited existing lifecycle or tooling responsibility; E adjusts only owner references, composed construction or injected IO ports. Keep ordered validation, persistence and cleanup together. |
| function | `tools/quality_gate.py:137` | `scan` | 88 | Inherited existing lifecycle or tooling responsibility; E adjusts only owner references, composed construction or injected IO ports. Keep ordered validation, persistence and cleanup together. |
| file | `tools/refactor/e_runtime.py:1` | `<module>` | 416 | One-shot E3 migration: ordered owner extraction and mechanical import/patch/fixture rewrites remain together for replay; never imported by product code. |
| function | `tools/refactor/e_runtime.py:292` | `repair_references` | 62 | One-shot E3 migration: ordered owner extraction and mechanical import/patch/fixture rewrites remain together for replay; never imported by product code. |
| function | `tools/refactor/e_runtime.py:356` | `worker_calls` | 55 | One-shot E3 migration: ordered owner extraction and mechanical import/patch/fixture rewrites remain together for replay; never imported by product code. |
| function | `tools/refactor/e_smoke.py:195` | `inventory` | 54 | T5-E5 one-shot mechanical migration: keep ordered owner/reference and exact-size inventory updates together for idempotent replay; not product runtime. |
| function | `tools/refactor/split_core_assistant.py:105` | `references` | 85 | Ordered migration or exact size/import verification sequence; retain its reviewable check and reporting steps; no product behavior or size threshold changed. |
| function | `tools/refactor/split_core_controller_fixes.py:18` | `rewrite` | 115 | Ordered migration or exact size/import verification sequence; retain its reviewable check and reporting steps; no product behavior or size threshold changed. |
| function | `tools/refactor/split_core_lock_paths.py:42` | `update` | 52 | Ordered migration or exact size/import verification sequence; retain its reviewable check and reporting steps; no product behavior or size threshold changed. |
| function | `tools/refactor/split_core_profile.py:32` | `emit` | 64 | Ordered migration or exact size/import verification sequence; retain its reviewable check and reporting steps; no product behavior or size threshold changed. |
| function | `tools/refactor/split_core_r3c.py:80` | `repair_profiles` | 66 | Ordered migration or exact size/import verification sequence; retain its reviewable check and reporting steps; no product behavior or size threshold changed. |
| function | `tools/refactor/split_core_r4.py:108` | `repair` | 107 | Ordered migration or exact size/import verification sequence; retain its reviewable check and reporting steps; no product behavior or size threshold changed. |
| function | `tools/refactor/split_core_r4.py:269` | `scan_desktop_r7` | 98 | Ordered migration or exact size/import verification sequence; retain its reviewable check and reporting steps; no product behavior or size threshold changed. |
| file | `tools/refactor/split_core_runtime.py:1` | `<module>` | 626 | Ordered migration or exact size/import verification sequence; retain its reviewable check and reporting steps; no product behavior or size threshold changed. |
| function | `tools/refactor/split_core_runtime.py:46` | `saved_pool` | 74 | Ordered migration or exact size/import verification sequence; retain its reviewable check and reporting steps; no product behavior or size threshold changed. |
| function | `tools/refactor/split_core_runtime.py:122` | `runtime` | 141 | Ordered migration or exact size/import verification sequence; retain its reviewable check and reporting steps; no product behavior or size threshold changed. |
| function | `tools/refactor/split_core_runtime.py:265` | `references` | 84 | Ordered migration or exact size/import verification sequence; retain its reviewable check and reporting steps; no product behavior or size threshold changed. |
| function | `tools/refactor/split_core_runtime.py:351` | `finalize_patch_targets` | 57 | Ordered migration or exact size/import verification sequence; retain its reviewable check and reporting steps; no product behavior or size threshold changed. |
| function | `tools/refactor/split_core_runtime.py:470` | `repair_r3a` | 147 | Ordered migration or exact size/import verification sequence; retain its reviewable check and reporting steps; no product behavior or size threshold changed. |
| function | `tools/refactor/split_core_test_paths.py:20` | `rewrite` | 71 | Ordered migration or exact size/import verification sequence; retain its reviewable check and reporting steps; no product behavior or size threshold changed. |
| file | `tools/refactor/split_core_ui.py:1` | `<module>` | 692 | Ordered migration or exact size/import verification sequence; retain its reviewable check and reporting steps; no product behavior or size threshold changed. |
| function | `tools/refactor/split_core_ui.py:26` | `extract_connection` | 139 | Ordered migration or exact size/import verification sequence; retain its reviewable check and reporting steps; no product behavior or size threshold changed. |
| function | `tools/refactor/split_core_ui.py:167` | `extract_walk_forward` | 95 | Ordered migration or exact size/import verification sequence; retain its reviewable check and reporting steps; no product behavior or size threshold changed. |
| function | `tools/refactor/split_core_ui.py:285` | `migrate_references` | 58 | Ordered migration or exact size/import verification sequence; retain its reviewable check and reporting steps; no product behavior or size threshold changed. |
| function | `tools/refactor/split_core_ui.py:350` | `finish_boundaries` | 158 | Ordered migration or exact size/import verification sequence; retain its reviewable check and reporting steps; no product behavior or size threshold changed. |
| function | `tools/refactor/split_core_ui.py:607` | `repair_r3b_references` | 71 | Ordered migration or exact size/import verification sequence; retain its reviewable check and reporting steps; no product behavior or size threshold changed. |
| function | `tools/research_campaign.py:21` | `run_fixture_campaign` | 75 | Inherited existing lifecycle or tooling responsibility; E adjusts only owner references, composed construction or injected IO ports. Keep ordered validation, persistence and cleanup together. |
| file | `tools/run_test_group.py:1` | `<module>` | 620 | Inherited existing lifecycle or tooling responsibility; E adjusts only owner references, composed construction or injected IO ports. Keep ordered validation, persistence and cleanup together. |
| function | `tools/run_test_group.py:319` | `run_parallel` | 116 | Inherited existing lifecycle or tooling responsibility; E adjusts only owner references, composed construction or injected IO ports. Keep ordered validation, persistence and cleanup together. |
| function | `tools/run_test_group.py:479` | `main` | 138 | Inherited existing lifecycle or tooling responsibility; E adjusts only owner references, composed construction or injected IO ports. Keep ordered validation, persistence and cleanup together. |
| function | `tools/ui_readability_audit.py:120` | `run` | 79 | Inherited existing lifecycle or tooling responsibility; E adjusts only owner references, composed construction or injected IO ports. Keep ordered validation, persistence and cleanup together. |
| function | `tools/ui_redesign_preview.py:27` | `build_window` | 61 | Inherited existing lifecycle or tooling responsibility; E adjusts only owner references, composed construction or injected IO ports. Keep ordered validation, persistence and cleanup together. |
| function | `tools/ui_redesign_preview.py:90` | `capture` | 82 | Inherited existing lifecycle or tooling responsibility; E adjusts only owner references, composed construction or injected IO ports. Keep ordered validation, persistence and cleanup together. |
| function | `tools/ui_snapshot.py:85` | `page_metrics` | 53 | Inherited existing lifecycle or tooling responsibility; E adjusts only owner references, composed construction or injected IO ports. Keep ordered validation, persistence and cleanup together. |
| function | `tools/ui_snapshot.py:206` | `capture` | 139 | Inherited existing lifecycle or tooling responsibility; E adjusts only owner references, composed construction or injected IO ports. Keep ordered validation, persistence and cleanup together. |
| function | `tools/validate_market_history_import.py:25` | `validate` | 63 | Inherited existing lifecycle or tooling responsibility; E4 changes only direct owner references or composed ports; preserve ordered validation and cleanup. |
| function | `trading_runtime.py:45` | `_run_window` | 59 | Inherited existing lifecycle or tooling responsibility; E adjusts only owner references, composed construction or injected IO ports. Keep ordered validation, persistence and cleanup together. |


## M2-2 explicit readability exceptions — first-round handoff

Measured at backend source3795a891ba25c28c57f2349d6a4a31916404b036 / inventory300cacbfda13a4b1f33c18f87604c5968d6f317c. AST spans include the definition line and end line; file counts use splitlines(). These are explicit exceptions to docs/CONTRIBUTING.md:215's400/300/50 readability targets, not evidence that the targets were met. No threshold, skip, implementation or test assertion is changed by recording them.

| Kind | Path / line | Symbol | Lines | Specific reason |
|---|---|---|---:|---|
| file | `quantlab/trading/application/manual_trading.py:1` | `<module>` | 876 | First-round manual SIM application coordinator keeps accepted scope, transient previews, durable request identity, guarded canonical execution and report adoption together. This exceeds600 and requires the concrete split plan below; it is not a permanent architecture exemption. |
| class | `quantlab/trading/application/manual_trading.py:52` | `ManualTradingService` | 825 | One service owns the existing engine writer/journal and the exact request state machine; splitting ownership during the frozen safety fix could separate absence proof from admission or reconciliation. Read-only projection can be extracted without creating another execution authority. |
| function | `quantlab/trading/application/manual_trading.py:242` | `ManualTradingService._prepare` | 101 | Shows the ordered current account/market/quote/limit/unit/capacity/risk checks and exact preview economics before caching the preview. Keep the canonical RiskService and same accepted evidence; later separate pure preview projection/calculation without changing check order, risk policy or confirmation identity. |
| function | `quantlab/trading/application/manual_trading.py:354` | `ManualTradingService._submit` | 89 | Keeps exact preview revalidation, durable manual intent, sole TradingEngine.submit call, known/UNKNOWN receipt handling and diagnostic cancellation visibly ordered. Do not create a second ExecutionService.commit caller or split the existing writer/fence boundary. |
| function | `quantlab/trading/application/manual_trading.py:444` | `ManualTradingService._mutate` | 51 | Keeps owned-order/partial-fill restrictions, price-only conservative risk check, durable mutation identity, fence and unknown-outcome latch in one reviewable mutation sequence. The one-line target excess is documented, not hidden by moving validation after the SDK call. |
| function | `quantlab/trading/application/manual_trading.py:532` | `ManualTradingService.execute` | 70 | The single typed dispatcher makes scope/replay/version admission, deny-only sealing and matching durable preflight rejection ordering explicit. Future helpers may format receipts or validate typed action shape; they must not admit a request outside the existing writer or turn generic errors into known broker outcomes. |
| function | `quantlab/trading/application/manual_trading.py:631` | `ManualTradingService.adopt` | 92 | Preserves one serialized adoption of complete native observations, the existing fill reducer, ownership reconciliation, halted books and request completion. Collection stays outside the writer; event application and durable state adoption remain inside it, with no second ledger/reducer. |
| function | `quantlab/trading/application/manual_trading.py:786` | `ManualTradingService.snapshot` | 91 | Builds the complete UI projection from current accepted scope, app-owned capacity, reasons, request identities and readiness. This read-only projection is the first narrow extraction candidate; keep current-scope capture under the same writer and preserve original admitted scopes on previews/results. |
| file | `tests/test_manual_trading.py:1` | `<module>` | 985 | Strict fake SDK through real adapter/engine/journal cases intentionally retain complete admission, reconciliation, UNKNOWN/restart and T+2 evidence. Over600 requires the test split below; do not replace actual-chain cases with permissive stubs to reduce size. |
| class | `tests/test_manual_trading.py:116` | `ManualCoreTests` | 675 | Shared offline composition supports canonical-path cases and precise native-call assertions. Grouping avoids divergent fake authority, but exceeds300 and is a recorded split debt, not a new size limit. |
| function | `tests/test_manual_trading.py:117` | `ManualCoreTests.setUp` | 60 | Explicitly constructs the immutable SIM facade/shared owner, source-tagged attempt capability, real adapter, in-memory journal, engine, quote, limits and service. Extract only the reusable fixture construction, preserving its explicit environment and zero real SDK/secret access. |

Required narrow split plan for the two files over600:

1. Product first seam: move read-only readiness/instrument/manual-view projection into a dedicated application projection module after capturing immutable facts under the current engine writer. Keep scope validation, preview identity/cache, absence-proof rejection, durable intent/order changes, canonical submit, SDK mutation and report adoption in the existing service/engine writer/journal. No new execution port, authority framework, risk policy, commit caller or second reconciliation state machine is introduced. Preserve all current DTO scope/UNKNOWN semantics and existing RiskService/fence checks; demonstrate unchanged outputs with the existing strict-fake tests before removing any old body.
2. Test first seam: extract only the shared strict SDK/composition fixture into a test-support module, then group preflight/restart and stock-settlement cases into focused test classes/modules with explicit discovery mapping. Retain every assertion, native call count, fault injection, test case and failure identity/migration accounting. No count cap, timeout or skip is changed. A later behavior-preserving split needs its own graph impact, independent full discovery and focused/restart proofs; it is not performed during this frozen first-round handoff.


### M2-2 remembered-order-column readability audit

Only two optional window preference inputs and the existing column selector are
extended. The new20-line presentation-options helper keeps preference IO in the
composition root and preserves the existing inherited window split plan: extract
context navigation/confirmation without changing accepted scope or financial
validation. These inherited window/function size exceptions are not new limits.
Measured spans: window.py655 lines (TradingWindow563, operation helper55); trading_runtime.py173 lines.

## M2-1 runtime composition readability exceptions

These are measured current-source exceptions, not raised targets or claimed
compliance. M2-1 and M2-2 extend the retained LOCAL/legacy-readonly host with shared
SinoPac/manual composition and explicit old-session retirement. The small final fix
initializes three internal flags and refuses re-entry after unknown logout;
no guard, deadline, journal or financial caller changes.

| Kind | Path / symbol | Current lines | Reason |
| --- | --- | ---: | --- |
| file | `quantlab/trading/runtime/bootstrap.py` | 771 | Retained three-environment composition, public-version durability and legacy/shared lifecycle admission; narrow split plan below. |
| class | `bootstrap.py` / `RuntimeBundle` | 625 | One existing lifecycle lock, version journal and writer owner; keep shutdown/UNKNOWN semantics together during this safety handoff. |
| function | `RuntimeBundle.__post_init__` | 66 | Ordered owner/store restoration and explicit lifecycle initialization. |
| function | `RuntimeBundle.execute` | 115 | Existing public dispatch, short-lock scope and fail-closed legacy admission. |
| function | `RuntimeBundle._connect_worker` | 65 | Owned candidate validation, late-completion rejection and close ordering remain atomic in responsibility. |
| function | `bootstrap.build_runtime` | 78 | Explicit LOCAL, pinned legacy profile and unified host composition share the existing lifecycle owner. |

Required narrow split for the file over600: first move read-only public/market
snapshot projection to a dedicated runtime projection helper, then the existing
legacy read-only connect-worker implementation to its runtime owner. Preserve
the current bundle RLock, version journal, cancellation/closing flags, bounded
join/cleanup evidence and single engine ownership; do not introduce a second
lifecycle state machine, generic DI framework, financial commit caller or policy
fallback. Use existing transition and authenticated-IPC regressions plus a full
suite/startup check before removing old bodies. This later behavior-preserving
extraction is outside the final first-round safety correction. The independent
inventory baseline only updates owned measurements; no test or source cap moves.

## M2-9 offline test inventory (2026-11-02)

- `tests/test_m2_stock_history.py`: synthetic native-schema parsers, all-or-nothing
  SQLite import, retained source revisions, point-in-time adjustment, five-year
  exact-session admission and fake HTTP boundary failures. No recorded exchange
  sample or live endpoint validation is claimed.
- `tests/test_m2_stock_maintenance.py`: immutable legacy cost wire, Taiwan fee/tax
  variants, cost-history preservation, expiry dates and fail-closed calendar/
  versioned expiry-file integration, fake login expiry refusal.
- New production modules are registered in the layer table above by the baseline
  tool. No source was moved and no layer exception or G3 allowance was added.

### M2-9 continuation test registration (2026-11-02)

`tests/test_m2_stock_research.py` exercises the actual stock runtime service,
SQLite daily store and durable evidence with explicitly synthetic exchange
schemas: complete five-year dense history, point-in-time signals/raw fills,
explicit stock/day-trade/ETF fees, unknown entitlements, cancellation/deadline,
source/storage failures and unchanged earlier artifacts. The existing
`tests/test_m2_stock_maintenance.py` and `tests/test_sinopac_panel_ui.py` gain
snapshot/minimal-checklist assertions; no existing assertion is removed.
### M2-7 continuation owned lifecycle measurements (2026-11-02)

The existing bootstrap remains over600 lines; this narrow addition wires an
owned research-only entry and cancellation/retiring lifetime without introducing
a new execution path. Retain the prior documented projection/legacy extraction
plan; do not split shared shutdown ownership incidentally during this feature.
Current RuntimeBundle.close is51 lines, including the rule that an unretired
history worker prevents closing its shared cache and sets cleanup uncertainty.
The existing research_worker is402 lines after optional cancellation propagation;
its15-minute spawn/deadline/cleanup authority remains intact. These are measured
exceptions, not raised targets. All production modules newly introduced in this continuation remain below150 lines.
