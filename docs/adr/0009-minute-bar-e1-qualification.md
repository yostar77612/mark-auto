# ADR 0009: Minute-bar E1 qualification

日期: 2026-11-29
狀態: Accepted (owner request 2026-11-29, follows the 2026-11-26 backtest review)

Supplements [ADR 0008](0008-prospective-e1-qualification.md).

## 背景

The backtest review found that E1 judged a spec on daily bars while execution re-evaluates
the same spec on one session's 1m/5m bars. Every lookback then counts minutes instead of
days, which is a different strategy that no E1 receipt had tested. The interim guard
`QUALIFIED_EXECUTION_INTERVALS = {'1d': ()}` therefore refused every automatic build with
`candidate_data_mismatch` until E1 could judge the interval that will trade.

## 決策

The prospective protocol, registry schema, single-attempt rules and reader checks are unchanged
apart from three additions: a store function that hands back a capture claim, the reader's
bar-count rule, and the order of evaluate's claim and binding (below). What changes is the data
a plan freezes and reads:

- The plan freezes `dataset_interval` in `1d`, `1m`, `5m` (policy `m3-e1-policy-v4`). A
  receipt qualifies only that interval: `1m` evidence qualifies `1m` execution, `5m`
  evidence `5m` execution, `1d` evidence none (`candidate_intake`).
- Minute plans read the official per-trading-date tick archive that TAIFEX links from its
  30-day page. Only links found verbatim on that page are used, through the repository's
  official-host transport with its size, expansion-ratio and time limits. No endpoint is
  constructed and no model, UI or file supplies one.
- For each planned session the host keeps the outright rows of the planned contract inside
  the session's own clock window (night-session, other-month, other-product and spread rows
  never enter), lets the repository's tick importer build the 1-minute grid, and stores that
  grid (at most 300 bars) with the archive and member digests. Ticks are not stored. A `5m`
  plan derives its buckets from the complete stored 1-minute grid when the dataset is rebuilt.
- The same archives may instead be read from files already on the owner's computer (the official file
  name, or the app's own download cache entry named by its digest), which removes the 30-trading-date
  deadline for every day that was saved. Nothing else changes: the session must still yield its complete
  real day of ticks, a file that does not hold the day it is named for is just an incomplete day, a date
  with several different files is left pending, and each stored session records whether it came from
  the official site or a local file. A local file is weaker than the site path: the site is reached over
  TLS, while a local file is only as good as whoever can write that folder (ADR 0008 states that a coherent
  rewrite by the same user is not detected, and `origin` is the way to tell the two apart afterwards). It does
  not let evidence predate the plan, because the plan is frozen before the days it names and the files are
  checked for those days. A damaged or mis-saved local file is only an unusable day (it stays pending), not
  the end of the plan, because the owner can simply replace it.
- Every minute of the declared session must hold at least one trade. A minute nobody traded
  in is never filled in; the session is then simply not captured yet, because the archive
  of a trading date can be published late. The closing tick at 13:45:00 joins the last bar.
- Sessions are captured only once closed and only from an earlier Taipei calendar day, at
  most eight per call, counting files the page actually lists so unlisted dates cannot
  starve later ones.
- An unreachable source (a transport, HTTP-protocol or listing failure) hands the capture claim
  back and writes nothing, so a flaky connection cannot end a window that took months to
  observe. A session the page does not list, or whose archive is not complete yet, just stays
  pending: that call still writes the sessions that are ready and leaves the plan `captured`.
  A file from the site that is present but wrong (bad archive, changed schema, malformed ticks) ends the plan.
- Evaluation is the unchanged engine and the unchanged statistics on one continuous series;
  the observations are the daily returns (last equity per trade date), so the 120-session,
  30-closed-trade and half-sample rules mean exactly what they meant for daily plans.
- A minute window holds at most 260 sessions, never the contract's expiry day (it closes
  early and the engine refuses an open position there without a final settlement), uses
  `unsettled_pnl` with no settlement or roll events (their prices cannot exist before the
  window) and marks every session `include_end` so the closing tick is accepted.
- `evaluate` claims its single attempt first, rebuilds the dataset with no lock held, then
  binds it durably before scoring. Rebuilding the dataset takes about 2 s for a 120-session 1m window (36,000 bars) and 4 to 7 s for a
  260-session one (78,000 bars), a 260-session 5m window (15,600 bars) about 2 s (measured on two
  machines, load dependent), against a connection's five-second deadline; scoring is separate.

## 後果

- The engine carries a position across sessions; the executor is flat at 13:35 of every
  session. E1 therefore qualifies the signal on the bar width that will trade, while E2
  remains the estimate of execution behaviour. A minute receipt is not a guarantee that the
  intraday-flat execution will earn the measured returns.
- The tick archives cover only the last 30 trading dates. A session not captured in time
  can never be captured and the plan can never complete. It must be cancelled, and because
  coverage is kept per product and stays consumed, a new plan can only freeze on dates after the
  cancelled window has ended; the cancelled window cannot be frozen again.
- A genuinely empty minute makes the plan unusable for the same reason. Observed TMF day
  sessions are dense (two real archives, 108k and 135k day-session ticks, covered all 300
  minutes), so this is expected to be rare, and the alternative, fabricating bars, is
  refused.
- E1 also trades 13:35 to 13:45 and its bars are built from official ticks (B+S halved, the
  closing tick joined to the last bar), while the executor uses broker bars; the two
  constructions may differ in detail.
- A frozen plan is bound to the digest of the E1 source files, so installing a build that changes any
  of them (even a comment) strands every plan in flight for the remaining months.
- Operation is manual and unforgiving: nothing schedules a capture, an archive not captured
  within the last 30 trading dates is lost, a crash during a capture leaves the plan in
  `capturing` (it can still be cancelled, never resumed), and both "try again later" and "the plan is over" surface as
  `candidate_unavailable`. Far-month contracts trade thinner than the near month, so an empty
  minute (which stops a plan from ever completing) is more likely there; the density claim above
  rests on two near-month trading days. A planned day that never trades (a typhoon closure) is
  never listed, so the plan cannot complete; the owner supplies the calendar and must cancel the plan
  and freeze a new one on the dates after the cancelled window if that happens.
- `tools/e1_host.py` lets the owner freeze (dry run unless `--commit`), capture (`--network`, `--from-dir` or `--from-app-cache`), inspect,
  evaluate and cancel; it still needs an owner who remembers to run it at least weekly, and a source
  checkout that stays pinned (see the protocol document).
- Nothing here schedules or operates the protocol. The production catalog is still built
  without a qualification registry, so automatic builds stay unavailable until a trusted
  composition supplies one and the owner runs freeze, capture and evaluate on the host.
  No order path, LIVE permission or AI surface changes. The owner's 2026-11-01 D1 decision is
  unchanged: production orders disabled by default.
