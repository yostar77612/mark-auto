# Hotfix: a second launch must not crash or orphan an engine

Status: PROPOSED (spec by Claude; implementation by agy; acceptance by Claude; independent QA). Verification: NOT RUN.
Owner request: 2026-12-19 「把啟動中重複點擊會跳錯的問題修掉」.

## Observed (2026-12-18, owner's PC)

1. The owner opened MarkAuto. The window was slow to appear (see [hotfix-kline-store-startup.md](hotfix-kline-store-startup.md)), so the owner clicked the shortcut again.
2. The second process (`desktop.py` → `trading_entry.launch` → `run_window`) started its own engine child for the same context root.
3. It then failed with `startup_workspace_busy: owned engine endpoint identity changed` (`trading_runtime._close_window_engines`) and then `outcome_unknown: owned engine shutdown unconfirmed; retained processes were not terminated`. The user saw 「程式啟動失敗，原資料已保留。請重新安裝相容版本，或還原相容備份。」 plus a PyInstaller 「Unhandled exception in script」 traceback window.
4. Engine processes from both launches were left running with no window. One of them held the ledger writer lease (`ownership_conflict: another active writer`), so later launches also failed. Manual cleanup was needed.

## Root cause

- The v2 window path (`run_window` in `trading_runtime.py`) has no single-instance guard.
  - The legacy GUI uses `acquire_instance_lock` (a `QLockFile` in `desktop.py`).
  - `WindowsAppMutex` is only an installer-visibility guard. Two holders are allowed.
- `context_client.ensure_engine` spawns a new child when it cannot connect to an existing endpoint, even while another live desktop is still starting that same engine.
- When startup fails or the window closes in an abnormal state, `_close_window_engines` raises. It does not finish with its own child, so the child can be left running.

## Required behaviour

D1 — Single instance for the v2 window.
- A second launch of the v2 desktop, while another v2 desktop process is alive (starting or running) for the same user, must not start any engine. It must not read or write that instance's engines or workspaces.
- Instead it must:
  - bring the existing window to the foreground if it exists;
  - otherwise (still starting) show a short non-error notice, 「MarkAuto 已在啟動中，請稍候」, then exit with code 0.
- No traceback and no 「程式啟動失敗」 dialog.
- Use an OS-level guard that a crash cannot leave stale. A Qt `QLockFile` with liveness check like the legacy path, a named mutex with ownership, or `QLocalServer`/`QLocalSocket` activation are all acceptable. The activation request may use `QLocalSocket` to ask the first instance to raise its window.
- The legacy `--smoke-*`, `--trading-engine` (engine child) and installer/update paths must keep working. Engine children must never take the window lock.

D2 — Failed startup must not orphan its own child.
- If `ensure_engine` times out or fails after spawning a child, the desktop must try a graceful shutdown of that child before exiting:
  - IPC `SHUTDOWN_ENGINE` if the endpoint is up;
  - otherwise wait for the remaining close allowance;
  - only as a last resort terminate *that exact Popen*, never anything found by name.
- It must also report a clear startup failure message instead of the 「重新安裝相容版本」 text.
- Respect the existing rule "never terminate or search by name". Termination is allowed only for the Popen this desktop created, and only after the graceful path failed. Record that in a log line.

D3 — `_close_window_engines` with a foreign endpoint.
- When the session file points to a different live process (not our child), treat it as "not ours".
- Still wait for or shut down our own child per D2.
- Do not raise a crash dialog.

## Out of scope
- `_STARTUP_SECONDS` stays at 180 s. The engine now starts in seconds after #312.
- No change to engine ledger leases or K-line store.

## Tests
- Two v2 launches in sequence. The second exits 0 without spawning an engine and without touching the first's endpoint, and the first receives an activation request. Use real processes or the existing owned-engine harness; synthetic roots only.
- A stale guard left by a crashed first process does not block a new launch.
- Startup timeout with a child that never publishes. The desktop shuts the child down gracefully, or terminates exactly that Popen as a last resort. No process is left. The user sees the new message.
- A foreign endpoint during close produces no crash.
- Engine child (`--trading-engine`) and smoke paths are unaffected.

## Constraints
- No broker connection. Never open the user's real data under `%LOCALAPPDATA%\MarkAuto-v2`.
- User-visible strings only through `tools/repin_baselines.py --write`.
- Existing test assertions are unchanged.
- GitNexus impact and detect-changes go in the PR.
