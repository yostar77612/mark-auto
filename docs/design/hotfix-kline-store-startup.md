# Hotfix: K-line store full check must not block engine startup

Status: PROPOSED（Claude 規格；agy 實作；Claude 驗收；獨立 QA）. Verification: NOT RUN.

## Incident (2026-12-18, owner's PC, build 44571da1)

Every launch failed after ~180 s with 「程式啟動失敗，原資料已保留。」. Evidence (stack dumps of the engine started from source on a workspace copy):

- `bootstrap.build_runtime` → `market_terminal.attach_terminal` → `KlineStore.__init__` → `_open` → `_full_check` (`PRAGMA quick_check`) blocks engine startup before the IPC endpoint is published.
- Owner's `market/klines.sqlite3` is 15.8 GB: quick_check takes ~3.5 min warm, ~19.5 min cold.
- The desktop waits `_STARTUP_SECONDS = 180` (`runtime/context_client.py`), then fails startup; `_close_window_engines` cannot confirm the child (no endpoint) and leaves it running. A killed/orphaned engine is an unclean exit → the next open runs the full check again.
- `KlineStore._record_open` deletes earlier `open:*` tokens only when `_wal_bytes(path) == 0`. Right after an unclean exit the WAL file is still non-empty (it persists until a checkpoint), so stale tokens are never cleared even after a passing check → `_full_check_due()` stays true → full check on every launch. Self-sustaining loop.
- A second launch during the 3-minute wait produced `startup_workspace_busy: owned engine endpoint identity changed` and another orphan.

Manual repair confirmed the diagnosis: checkpoint(TRUNCATE) + delete `open:*` + set `last_full_check` → launch in 7 s.

## Required changes

H1 — Stale tokens: after a passing full check on this open, clear earlier `open:*` tokens regardless of WAL size (run `PRAGMA wal_checkpoint(TRUNCATE)` first when possible; a failed checkpoint must not prevent clearing after a passing check). Keep this store's own token until `close()`. Never clear tokens without a passing check.

H2 — Background check: `KlineStore` construction must not run `quick_check` on the engine startup path. Open the database, record the open token, and run the full check on a background thread when it is due. Until it passes:
  - reads and writes that need integrity guarantees either wait for the check or fail closed with a user-visible warning code (e.g. `kline_store_checking` → 「K 線資料檢查中，完成前圖表與下載暫停」); pick the simplest safe option and document it;
  - a failing check keeps today's behaviour (preserve the file as `.bad-…` with its WAL/SHM, open a fresh store, set `kline_store_unavailable`) — performed safely without racing concurrent users (e.g. the store is unusable until the swap completes);
  - `close()` during a running check must not hang the engine shutdown for more than a few seconds (sqlite `interrupt()` is acceptable) and must leave the token so the next open checks again.
  - Engine startup (endpoint publication) must no longer depend on K-line store size.

H3 — Tests: a store with an `open:*` token and a non-empty WAL clears stale tokens after a passing check and the next open does not run a full check; construction returns without running quick_check (assert with a patched/slow check); warning code during check; failing background check preserves files exactly as before; close during check returns promptly and leaves the token. Existing kline_store tests keep their assertions.

Out of scope (record as follow-up only): raising `_STARTUP_SECONDS`, second-launch handling (`startup_workspace_busy`) — mention in PR.

## Constraints

- No change to bar data, schema, or `last_full_check` interval (30 days).
- No broker connection; synthetic temp databases only; never open the user's database.
- GitNexus impact for `KlineStore`, `_open`, `_record_open`, `attach_terminal`; detect-changes in the PR.
