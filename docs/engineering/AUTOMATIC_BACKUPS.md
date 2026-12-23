# Opt-in automatic research-state backups

In Settings and Backup, choose an absolute local folder outside both the active workspace and the application's bootstrap folder, enable daily automatic backup, and save. Existing and new installations remain disabled until explicitly enabled.

UNC/device destinations and Windows mapped network drives are rejected before filesystem probing. Hard-linked state files, configuration, and matching destination entries are rejected; symbolic links and Windows reparse points remain prohibited. Configuration must be a regular file, preventing a special file from blocking a settings read.

The desktop checks once per minute while open. It waits for the research worker, local model server, local-model setup/probe worker, authentication flow, and pending reconciliation to be idle. It uses the existing cancellable backup worker, so archiving is not performed on the UI thread. Closing the application does not install a daemon or Windows scheduled task. Restore remains an explicit manual action with confirmation.

A durable per-workspace attempt watermark lives in the application's bootstrap folder, outside restored research state and outside the irreversible AI-budget ledger. Each UTC day permits at most one admitted attempt. Cancellation, worker failure, a crash, or a clock moving backwards cannot cause a same-day automatic retry. Changing the destination or toggling the option does not reset this watermark. A clock incorrectly set far in the future can therefore delay future automatic backups; the visible status and manual backup remain available.

Storage is bounded without automatic deletion: at most seven matching archives or orphan ZIP temporaries, a conservative 2 GiB managed-file budget, and at least 528 MiB free space before admission. The folder scan has a 10,000-entry bound. Matching unknown files and orphan temporary files count toward the cap, but are never deleted or overwritten. When capacity or configuration checks fail, the panel pauses with a visible error; move files or choose another external folder and save the settings to resume. No attempt is consumed while waiting on busy workers or failing capacity checks.

Archives retain BackupManager's size/file limits, manifest hashes, schema-2 WAL runtime barrier, and raw state bytes. Credentials, cache/model files, scheduler configuration, and irreversible research controls are outside the archived research-state directory. Restoring does not refund AI budgets or reset consumed holdouts.

Verification: tests/test_automatic_backup.py covers real archive/restore, raw-byte schema-2 preservation, exclusions, unsafe paths, malformed settings, day/restart/rollback handling, storage limits, failed writes and cancellations. tests/test_desktop_automatic_backup.py uses pinned Qt and a real JobManager archive worker to cover asynchronous completion, cancellation, idle admission and visible errors. Native Windows testing remains necessary for platform-specific filesystem and process behavior.

## Daily copy of the trading files

The trading engine keeps its own copies, without any setting. They are separate from the research archives above, which do not contain the trading ledgers.

- One minute after an engine starts, and once every later day (Taipei date), it copies the ledgers, settings, maintenance data, the key behind the account aliases, the owner's sector groups and alert rules, and the shadow record to `backups\<date>\` beside them. K lines, daily quotes and the symbol list are left out: they can be downloaded again. So are the history of alerts, the minutes of the sector flow and the engine log, which no decision depends on. An engine copies only its own folder, so an environment that is not started gets no new copy. The list of environments, `contexts-v2.json`, lies in the folder of the local one.
- SQLite makes the copies, so what an open ledger still keeps in its write-ahead log is included. A folder gets its date only when every database in it passed `PRAGMA quick_check`. A failed attempt is logged in the engine log and made again after a minute; until it succeeds the day has no copy at all, also not of the files that are fine.
- The last 30 copies are kept. Only folders named exactly like a date in this folder are removed.
- The copies are on the same disk. They help against a damaged or wrongly edited file, not against a broken disk. Whoever copies them elsewhere should know that they hold the trading records and the key behind the account aliases.

There is no restore in the program, on purpose: a ledger of yesterday knows nothing of the orders of today. To put a copy back by hand:

1. Close MarkAuto and wait until no `MarkAuto.exe` is left.
2. Move the damaged file away together with its `-wal` and `-shm` files. Keep them.
3. Copy the file of the wanted day to its place.
4. Start MarkAuto and reconcile with the broker before anything else. Orders and fills made after that day are missing from the ledger until then.

Verification: tests/test_trading_daily_backup.py.
