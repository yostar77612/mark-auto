# M3 E1 trusted-host implementation contract

Protocol: `m3-prospective-e1-v1`. Decision and limits:
[ADR 0008](../adr/0008-prospective-e1-qualification.md).
This replaces neither historical research results nor the display-only WF verdict.

## Host interface

`E1QualificationHost(workspace, registry_path=...)` takes the research state
workspace and the existing separate bootstrap control authority. Neither location
may be supplied by an AI/tool result. Symlinked paths and a registry inside
restorable state refuse. Use the same authority selected by `research_controls`;
a fresh location does not establish historical provenance.

1. `freeze(campaign_ref=..., contract_id=..., signal_spec_json=..., calendar=...,
   config=..., evidence_mode='production') -> reference` freezes and consumes the
   future window. The source endpoint and evaluation policy are fixed by code,
   not model/user JSON. Unsupported stop/target/quantity parameters refuse.
2. Later, explicitly invoke `capture(reference, network_authorized=True)` on the
   host while the official report is available. It returns `None`, not data,
   counts or metrics. Repeated already-captured identical rows are not overwritten;
   a no-new-session response is not an evaluation. There are no implicit retries.
3. After every declared session was captured, explicitly invoke
   `evaluate(reference)`. It returns `None`; it never returns a backtest payload.
   The local reader is the only E1 summary projection. Failed/in-progress/unknown
   attempts cannot resume or retry. `cancel(reference)` retains consumed coverage.
4. Construct `ResearchWorkspaceCandidateCatalog(workspace,
   qualification_registry=authority)`. Alternatively a trusted composition can
   inject `read_e1_summaries(workspace, registry_path=authority)`. Supplying both
   registry configuration and a custom reader is rejected. No default path is
   guessed, and old JSON/sidecar/WF claims cannot supply qualification.

The API is host-only. No command is registered with the AI harness or added to
UI/IPC schemas. In this change there is no automatic capture, evaluation or LIVE
transition and no true-market execution. Future owner operation and separate
integration determine when this flow runs.

## Persistence and frozen inputs

`reservations` and `coverage` remain the existing schemas. E1 reserves a prospective
coverage identity; it does not pretend that future bar contents already exist.
`e1_plans` and `e1_captures` are separate versioned records in the same authority.
The exact observed dataset is frozen durably before the evaluation worker starts.

## Evaluation policy (m3-e1-policy-v4; the rules below date from the 2026-11-26 backtest review)

- A frozen calendar has at least `minimum_observations` = 120 full-day sessions
  (about six months), so one regime cannot carry the verdict; a shorter window
  refuses at freeze instead of consuming dates that can never qualify.
- `statistical_edge` needs at least 30 closed trades and all four p values
  (Student t, i.i.d. bootstrap, Newey-West t, circular block bootstrap) below
  0.05, then both chronological halves of the daily returns must compound above
  1 (`regime_check`); a failing half is the high flag `half_sample_not_positive`
  and yields `fragile_edge`.
- Coverage rows stay keyed by the exact contract, but an E1 freeze conflicts
  with any earlier E1 or campaign row of the same product (`holdout_scope`): every
  TAIFEX:TMF delivery month is one market, so a window tried on one month cannot
  be retried on another. Campaign holdouts keep their per-contract check; an E1
  window is frozen before its first session, so they cannot inform its receipt.
- Lock waits are bounded and explicit (`connection(busy_ms=, commit_busy_ms=)`, each
  0..2000 ms, default 0). `reserve()` waits in two places:
  - Its first transaction waits up to 2 s at COMMIT, never at BEGIN, for a competitor
    that merely probes the lock. A reader that outlasts that wait fails the freeze
    closed: the transaction rolls back, nothing is durable and the window is still free.
  - Its post-commit confirmation waits up to 2 s, BEGIN included, for a competing
    writer that will itself refuse. A reader that outlasts that wait also raises, but
    the reservation is already durable: the plan stays `committing`, its coverage is
    consumed and it can never be resumed.
  The operator's own reads can collide with a write (the status command is a reader that holds
  a lock for a few milliseconds), so everything the host does after a plan exists waits the same
  2 s (BEGIN and COMMIT): capture's claim and write, evaluate's claim, binding and receipt,
  `release_capture`, `terminate`, and the reads of `_load`, evaluate's capture read, `overview` and
  `window_taken`. A plan is only treated as claimed once the claim's commit succeeded, so a lock that
  stops that commit leaves the plan untouched (the call fails and can be repeated). A lock that stops
  capture's final write rolls it back as a whole and the claim is handed back; a lock that outlasts
  the wait on evaluate's later writes consumes the plan like any failure after the claim.
  The 2 s is SQLite's nominal busy timeout (a sum of sleeps, not wall-clock time), so a loaded host
  can wait longer.
- The 120-session minimum is enforced where a plan becomes live (`validate_plan`,
  used by freeze, capture, evaluate and the reader), not in the structural
  `calendar_for`. A plan frozen under an older, shorter minimum therefore stays
  loadable so it can be cancelled or marked failed, but it can never be captured,
  evaluated or read as evidence (its policy and source digest differ). Its coverage
  stays consumed.

## Minute plans (m3-e1-policy-v4, ADR 0009)

`freeze(..., dataset_interval='1d' | '1m' | '5m')` freezes the interval with the plan. A
receipt qualifies only that interval (`candidate_intake.QUALIFIED_EXECUTION_INTERVALS`):
`1m` evidence qualifies `1m` execution, `5m` evidence `5m` execution, `1d` evidence none.

- Source: the per-trading-date tick archives that the official 30-day page
  (`TICK_SOURCE_URL`) links. Only links found verbatim on that page are fetched, through
  `downloads.fetch` (official host, byte and time limits) and `downloads.inspect_archive`
  (member and expansion limits); `downloads.py` is part of the source digest and is shipped
  with the frozen provenance sources.
- Local archives instead of a request: `capture(reference, archive_directory=Path)` (exactly one of
  `network_authorized=True` or `archive_directory`; minute plans only) reads official archives already saved on
  this computer, so the 30-trading-date window of the official page stops being a deadline for every day the
  owner has saved. Accepted layouts: the official file name `Daily_YYYY_MM_DD.zip` (flat or in sub-folders up to 4
  levels deep) and the app's download cache entry `<date>/csv/<sha256>/archive.zip` (its folder name must be the
  archive's SHA-256, otherwise it is ignored; the folder is always read relative to the root that was given).
  At most 5,000 files and 5,000 folders are scanned (more refuses the call and hands the claim back), a
  sub-folder the operating system will not list is skipped, links and Windows reparse points are never
  followed, files above the download limit are ignored, and a date with several different files is
  ambiguous and stays pending. Minute plans only: a `1d` plan refuses before any claim is taken. Everything after the bytes are in hand is identical to the site path (archive
  checks, one member, day-session rows of the planned contract and date, complete minute grid, closed-day rule),
  so a file that does not hold the date it is named for is simply an incomplete day (and so is a damaged,
  truncated or mis-saved local file, which stays pending and can be replaced), and the stored row records
  `origin` (`official_site` or `local_file`) beside the archive digest. A local file is weaker than the site
  path: nothing authenticates it as the official bytes (the site is reached over TLS, a folder is only as
  trustworthy as whoever can write to it, and `origin` is what tells the two apart afterwards), but a session
  still needs its complete real day of ticks and the plan was frozen before that day.
- Session data: outright TMF rows of the planned contract inside the session's clock window,
  turned into the complete 1-minute grid by the repository's tick importer. Stored per slot:
  the bars, the tick count, the archive member digest and the archive digest (never ticks).
  A `5m` plan buckets the stored 1-minute grid when the dataset is rebuilt. Every minute needs
  a trade; nothing is filled. The 13:45:00 closing tick joins the last bar.
- Capture: only closed sessions of an earlier Taipei calendar day, at most
  `max_capture_sessions` (8) listed files per call. A session whose archive is unlisted or
  not complete yet is skipped and stays pending (that call still writes the sessions that are
  ready and leaves the plan `captured`). If the source cannot be reached (transport, HTTP
  protocol or listing failure), nothing is written and the `capturing` claim is handed back
  (`store.release_capture`); if handing it back fails, the plan is failed like any interrupted
  capture. From the official site a present but wrong file
  (bad archive, changed schema, malformed ticks) fails the plan; a local file like that is only an unusable
  day and stays pending.
- Window: at most `max_minute_sessions` (260) sessions, none on or after the contract's expiry
  day, every session `include_end`, `settlement_mode='unsettled_pnl'` with no settlement or
  roll events.
- Evaluation: the same engine and statistics over one continuous series; the observations are
  the daily returns. `evaluate` claims the attempt (`evaluating`), rebuilds the dataset with
  no connection open (a connection aborts statements five seconds after it opens), then binds
  the dataset durably (`dataset_binding`, written only while it is still empty) before scoring.
- Reader: `dataset_binding.bar_count` must equal `protocol.expected_bars` (one per session for
  `1d`, otherwise sessions x minutes / interval).
- The archives cover the last 30 trading dates only (about six weeks), so a session not
  captured in time can never be captured from the site (a copy already saved on this computer can still be read with the local source). Without such a copy the plan cannot complete; cancel it. Coverage is
  per product and stays consumed, so the replacement plan starts after the cancelled window.

The initial reservation first enters `committing`. Only a post-commit timestamp
before the first observation changes it to `reserved`; a crash/late commit cannot
be retried. Capture exclusively claims `capturing` before the request and moves
to quiescent `captured` after a successful append, even one that adds no session (a minute plan whose source cannot be
reached hands the claim back to its previous status instead). Evaluation and another
capture refuse while a capture is in flight; an interrupted capture is consumed
and cannot resume. Only sessions closed before request start are admitted.
Completion admission changes to
`evaluating` once; a valid receipt atomically changes it to `completed`. All
failure/cancellation/unknown states retain reservation coverage and cannot confer
E1. Receipt creation cannot occur from a display-only verdict or a mixed strategy.

The receipt contains only protocol/reference/plan/dataset/source hashes, actual
completion timestamp, verdict, sample count and result hash. The reader checks
all bindings against the same read transaction and the current source version.
Historical terminal rows remain reserved but are not active evidence. Old-source
receipts are ignored, never upgraded. Hash checks detect inconsistent records;
they do not authenticate a registry coherently rewritten by an attacker.
Stored captures and results are never AI conversation/tool/prompt material.

## Operator tool (`tools/e1_host.py`)

The protocol has no UI, IPC operation, AI tool or scheduler; the owner operates it from the host with
`python -m tools.e1_host` (workspace and registry are the research app's own `AppPaths.state` and
`research_controls(paths)` authority; `--bootstrap` selects another AppPaths root; no location is
guessed, and only `freeze --commit` creates anything, the registry file and its directory).

- `config-template` prints a backtest configuration with `REPLACE` placeholders that must be filled
  with numbers the owner verified; `freeze` refuses a configuration that still contains one.
- `freeze` is a dry run unless `--commit`: it builds the plan with the protocol's own validation,
  reads (never writes) whether its window is already taken, prints the summary and writes nothing.
  The trading calendar is supplied by the owner (`--dates-file`, or `--first/--last` weekdays minus
  `--holiday` days); a weekend date is refused, and the preview lists every weekday inside the range
  that the calendar leaves out, so a missed holiday or a wrongly listed day can be checked against
  the official calendar. Nothing is inferred. The expiry comes from
  `--expiry`, the configuration or the bundled verified table, and all that are present must agree.
  Common refusals (fewer than 120 days, more than 260 minute days, first day not after today, minute
  window reaching the expiry day) are explained in words before the protocol is called.
- `capture` needs exactly one source: `--network` (the official site), `--from-dir FOLDER` or `--from-app-cache`
  (the app's own `AppPaths.cache`, filled by the data page's download button; it is empty until that has been used).
  A request-driven call takes at most `max_capture_sessions` listed sessions; a local run keeps calling while it
  still adds sessions (at most 40 calls), and prints calendar facts only. `status` lists plans with state, interval, planned/captured/pending
  trade dates and warns when a pending date is at least 28 calendar days old (capture soon) or more
  than 42 (the archive may have left the official page; a long holiday can stretch 30 trading dates
  past 42 days, so run capture before concluding). Each capture call takes at most 8 sessions, so the
  rhythm is at least weekly, repeating until the due count in `status` is 0.
  `evaluate` and `cancel` need `--commit`. Before the single evaluation attempt is claimed the tool
  checks the plan state, that its source is current, that no planned day is uncaptured and that the
  last day is over, and says so without consuming the plan; once evaluation starts it must not be
  interrupted. `cancel` refuses (exit 1, nothing changed) a plan that is already completed, failed,
  committing or cancelled. `summary` is the reader's own projection of completed production plans
  and says how many completed plans it cannot read because the source changed.
- `E1QualificationHost.overview()` backs `status`: calendar dates and plan state only, never prices,
  bars, verdicts or results; a plan that fails verification is listed as `unreadable`. It also says
  whether the plan's source digest still equals the running code (`source_current`) and the first
  12 characters of the digest it was frozen under.
- A plan is bound to the digest of the exact E1 source files (`SOURCE_FILES`) it was frozen under.
  Any later change to those files, even a comment, makes the running code refuse to capture, evaluate
  or read it, and the six-month window stays consumed. The tool runs from a source checkout, so a
  `git pull` or a branch switch there is enough: run it from a dedicated worktree pinned at the
  commit the plan was frozen on, and keep it there until the plan has completed and `summary` has
  been written down. A completed plan is stranded the same way: after an update `summary` no longer
  lists it. `status` shows the frozen and the current digest and warns for live and completed plans.
- A planned day that turns out not to trade (a typhoon closure, a missed holiday) is never listed on
  the official page, so the plan can never capture it and can never complete. The protocol has no
  closed-session amendment; cancel the plan and freeze a new one after the cancelled window.
- Production wiring is not done: the automatic-strategy catalog is still built without this
  registry (`quantlab/trading/runtime/auto_strategy.py`), and a build also needs training-input
  preparation that is not composed. Wiring needs the research workspace and registry to reach the
  engine host processes (`RuntimeLaunch` crosses process boundaries), which is a separate change.

## Files and verification scope

- `trading/runtime/e1_protocol.py`: strict prospective plan/policy/source bindings.
- `trading/runtime/e1_store.py`: shared atomic irreversible authority.
- `trading/runtime/e1_source.py`: bounded fixed-source host HTTPS capture/import (daily report
  and minute tick archives).
- `trading/runtime/e1_qualification.py`: freeze/capture/single evaluation/receipt.
- `trading/runtime/e1_reader.py`: metadata-only readonly E1 projection.
- `trading/runtime/candidate_catalog.py`: explicit registry composition option.
- `research.py`: new-campaign atomic OOS-plus-holdout accounting.
- `saved_candidate_pool.py` and saved-pool validator: additive producer profile
  and producer-specific union verification; historical profiles unchanged.
- Packaging includes exact provenance source bytes for the new reader/evaluator.

Focused verification covers prospective dates and session timing, commit-clock
crossing, exact spec/source/dataset identity, complete capture, shared overlap,
concurrency, interruption, failure/no retry, real synthetic bounded evaluation,
receipt tampering, readonly payload denial, historical compatibility, explicit
network action, redirect/size refusal and dynamic AI/log leakage sentinels.
Synthetic checks do not certify market profitability, native Windows packaging,
UI integration or any real user's dataset. Formal acceptance score is unchanged.

The historical UI registry golden remains unchanged. The additive
`tests/fixtures/ui_operations_e1_exposure_delta.json` changes exactly four expected
leaves: `holdout_registry.holdout_hash` and `reservation_id` for the synthetic
240-bar fixture and 241-bar mock subscription campaign. Their reservation now
covers OOS plus holdout, rather than holdout alone. Tests pin the delta, derive
both old and new identities independently from synthetic bars and coverage,
reject tampering, and assert the new identities on every platform. All other
golden values, exact Windows comparisons, and old-dispatcher/registry equality
remain intact; observed hashes are never masked or rewritten.

## Independent branch integration

The current `STOCK_SIGNAL_PROFILE_V1` (the earlier separate E1 profile was folded into it before release) binds its current research source tuple.
A separate stock branch changes core/backtest sources. Combining those branches
requires ONE new combined exact-source profile and consolidated baseline commit;
neither standalone profile can be relabeled as evidence for the combined runtime.
