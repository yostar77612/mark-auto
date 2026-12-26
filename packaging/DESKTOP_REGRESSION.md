# Complete desktop regression before freezing

The Windows installer workflow keeps its original 35-minute build limit and
adds a separate 35-minute complete regression job. The observed 3,531-case run
alone took 1,757.097 seconds before freeze or installer lifecycle checks; those
operations cannot reliably share the remaining build window. No case, native
smoke deadline, dependency preflight or installer lifecycle check is removed.

`build.ps1` with no phase arguments still runs the original complete
`python -m unittest discover -s tests -v` before freezing. `-RegressionOnly`
prepares the same private Python 3.13.16/SQLite runtime, locked dependencies,
native Qt/authentication preflights and runs the existing single-process
`tools/run_test_group.py --group all`. It produces no frozen package.

The designated CI regression job records the exact ordered discovery,
selection, starts/stops, outcomes, complete log bytes and clean source/runtime
identities before/after. Its immutable artifact name includes workflow run,
attempt and exact checkout SHA. The build job depends on successful regression,
downloads only that artifact in the current run and calls `-RegressionReceipt`.
External proof reuse is restricted to these jobs of this workflow, not a local
skip-tests switch or a supplied empty success JSON.

Before freeze, the consumer independently discovers the entire current suite
and verifies the same ordered IDs, completed starts/stops, source file hashes,
head, repository/workflow/event/run/attempt, interpreter identity, actual pinned
SQLite DLL hash and every locked dependency version/metadata/lock hash. It
rejects failures, fixture/discovery errors, missing/duplicate/reordered cases,
expected failures, changed/missing log bytes, stale/future receipts and unknown
skips. The explicit 33 Windows applicability skips in
`desktop_regression_skips.json` are the original platform/optional Streamlit
reasons; they must exactly match both fresh declarations and actual outcomes.
No new skip is introduced by this phase split.

Both full-history checkouts retain the exact legacy compatibility baseline
4095c3e9fdd2e91f1423d6d1bf76466834cdb417. Verified original proof/log/manifest are
retained under `dist/validation/desktop-regression/` as `<shard>-<file>` (see below), with a separate consumer
verification receipt, and travel with installer evidence. A missing or rejected
proof stops before license collection, PyInstaller and installer compilation.
Publication still requires the existing successful build/quality and exact-head
Quantlab gates; no workflow obtains extra credentials or write permissions.

## Sharded regression (2026-12)

The single regression job reached 32.8 minutes of its 35-minute cap (one run was
cancelled at the cap), with only about 30 seconds of setup: the time is the
serial suite. The cap is unchanged. The regression job is now a matrix with one
leg per shard of the partition the offline Windows CI already runs
(`tools/run_test_group.py`): the nine whole-module core shards `desktop`,
`paper`, `remaining`, `trading`, `rehearsal`, `rehearsal-daily`, `full-day`,
`full-day-by-hand`, `full-day-matrix`
(`--group core --core-shard <name>`) and the `research` group with its two owned
workers (`--group research --workers 2`).
Each leg has its own 35-minute cap and uploads
`desktop-full-regression-<run>-<attempt>-<sha>-<shard>`.

The build job downloads every artifact of this run, attempt and head (one folder
per artifact) and `desktop_regression.py verify` requires exactly one folder per
shard, no other folder, and validates each receipt (schema 2, naming its shard)
as before: same run/attempt/head/source/runtime identity, completed and
successful, unchanged log/manifest bytes, fresh timestamps. From one fresh
discovery it recomputes the shard plan and requires that the shards' selections
together cover every discovered case exactly once. Each shard manifest must
report the full discovery, its exact selection, starts/stops in the order that
shard executes (research: worker 0 then worker 1, original order within each),
no failures/errors, and exactly the reviewed skips that fall in that shard. Core
shards must name their shard; research must report two workers with confirmed
cleanup. The retained evidence is `dist/validation/desktop-regression/<shard>-receipt.json`,
`<shard>-tests.json` and `<shard>-regression.log`: the release step uploads every candidate file
as a release asset under its base name, so names must be unique across shards.
The local build without phase arguments still runs the complete
`python -m unittest discover -s tests -v`.

Because every proof must come from the same run attempt, "Re-run failed jobs"
after one failed leg cannot pass verification: the legs that passed keep the
earlier attempt's artifacts. Use "Re-run all jobs". The 7,200-second age bound
applies to each leg's proof, so legs that waited unusually long for runners can
also expire before the build job verifies them; rerun all jobs in that case too.
