# Hotfix: engine error boundaries and unsent exit claims

Status: IMPLEMENTED. Source: the 2026-12-22 code review (P0-1, P0-2, P0-3); the owner approved the claim rule on 2026-12-22.

## Observed

1. `TradingEngine.exit_lot` and the roll lifecycle indexed `engine.quotes` directly. Before the first refresh, or while one instrument's quote query kept failing, a forced exit, an expiry exit or a roll raised `KeyError`. The coordinator treats an unknown exception as a storage failure, so all automatic exits stopped until a restart.
2. The forced-exit claim is journaled before the order row. After such a fault, or when the process died in between, the claim came back as UNKNOWN. Nothing could settle it: the exit was never sent again and automatic trading could not be resumed.
3. The coordinator ran the market display, the alert scan and the trading cycle in one `try`. A locked K-line database latched the trading journal; a typed K-line error skipped the whole trading round.
4. The broker query worker only expected `DomainError`. Anything else ended the thread for good, with no visible sign.

## Rules

### R1 — A missing quote is a typed refusal

`TradingEngine.require_quote` raises `stale_quote`. A forced exit records a known miss and retries under the unchanged 30 second spacing and 13:43 cutoff. A roll that already closed its old contract, or is about to, waits for a quote that passes the age rule of the risk check: a frozen roll never thaws. The waiting writes no event and is not shown; rolls run in the local environment only.

### R2 — An exit claim may be settled as never sent only with complete proof

`automatic.reconcile_automatic` (the explicit reconcile action) settles an exit claim when **all** of these hold. Otherwise the claim stays UNKNOWN and nothing is sent.

| Side | Evidence |
| --- | --- |
| Reconciliation | every account freshly observed (30 seconds, checked again after the journal proof), no unmapped or unresolved order, the ledger reconciled without open issues. A latched loss limit does not count as an issue here: it forbids new risk, and a losing day is exactly when the position must not stay overnight |
| Ledger | no order with that key in **any** snapshot of the verified journal; the order row is always written before the adapter call |
| Broker orders | the list covers the session of the claim, and holds no unexplained order on the closing side of that instrument |
| Broker fills | the net position equals the ledger |

Coverage of the session is proven, not assumed:
- a forced exit belongs to an intraday lot, so the lot's own entry order must still be in the broker list;
- a daily exit is only settled inside its own target session, and every known order of that session must be in the list.

A settled forced exit becomes REJECTED and goes back through the ordinary exit checks and time window. A settled daily exit becomes KNOWN_NO_ORDER; it is not sent again, and the next close evaluates the position anew.

When a forced claim cannot be settled, the reconcile action now says so (`order_result_unknown`) instead of reporting success.

A restart values open positions before the first quote arrives and used to leave the issue `stale_quote` in the ledger for good, so neither reconcile nor resume could ever succeed with an open position. The reconcile action values the positions again; the issue stays only while a quote is really missing. The engine stays stopped until the user resumes.

Known limits, unchanged by this fix:
- daily ENTRY claims (owner declaration only, `daily_resolution.declare_daily_not_sent`) and interrupted 1m/5m evaluations are not covered;
- a daily claim whose session is over stays UNKNOWN. A forced claim can be settled for as long as the broker still lists the entry order, usually only the same day; after that it stays UNKNOWN and automatic trading cannot be resumed;
- no forced exit is sent after 13:43. The position is then overdue, and the app has no other way to close a strategy's position.

### R3 — Stages fail alone, and every fault is visible

| Loop | A fault means | Visible as |
| --- | --- | --- |
| Market display poll | a market gap: automatic entries pause with `automatic_market_gap`, protective exits go on. The aborted poll may have lost ticks, so the minutes in progress and the next minute of each instrument are incomplete and never become bars. Bars that are already complete stay available, because the futures stream delivers each minute once and a later resume must not find a hole | the error code beside the chart, on every watched instrument, until the next good poll |
| Alerts (rules and scanner) | the waiting facts of the failing instrument are lost, nothing else; the others wait for the next round. The lock order is alerts first, market second: what the market calls under its own lock (ticks, bars, a watchlist edit) never waits for the alert lock. The market poll only hands ticks and bars over; rules, their history reads and their storage run in the alert stage | the existing scanner gap warning, until the next good round |
| Trading cycle | unchanged: an unknown exception latches `storage_failed`. A gap that cannot be applied counts as a trading fault | unchanged |
| Broker query | cached account facts are withdrawn, the book halts with `operation_failed`, the next round tries again | the manual trading reasons |
| `stock_maintenance.json` (key dates, fees) unavailable | the last verified dates stay in use, exits are sent. New entries ask for the file again: a saved daily entry waits and is sent once the file answers, a minute strategy that wants to enter is refused and pauses | `settings_unavailable` beside the automatic state, one log line |
| `settings.json` (which broker account an alias means) unavailable | no order leaves, exits included: this is the check against the wrong account. A program that holds the file for less than a tenth of a second is waited for. Longer: a stop is sent in the next round after the file is back, a forced exit within 30 seconds, but not after 13:43. The screen and the stop button keep working with the last known names, in the engine and in the window, which reads the file itself. A window opened only now has no last known names and does not start | the pause reason, the manual trading reasons, one log line |
| Afterwards | account facts and exits recover by themselves. Automatic entries, a daily authorization and a halted manual book wait for the owner, as after every pause | unchanged |
| Journal heartbeat | unchanged: `storage_failed` | unchanged, and now logged |

Broad `except` exists only at the outermost level of these loops. Each distinct fault is logged once per ten minutes with its type and code location, never its message, because a message may carry broker or account details.

### R4 — The display cannot revoke a strategy

Two ordinary situations used to reach automatic trading through the shared market feed:
- switching the chart left the old instrument's half-built minute behind; closing it later made the poll fail. A minute of an instrument that is no longer subscribed is dropped, and the minute in which a subscription began is incomplete, because its earlier trades are missing. The futures stream that feeds the strategies follows the same rule, for a new subscription and for a new session;
- a finished minute of an instrument outside the trading catalog, such as the always subscribed indices, made `observe_daily` raise `instrument_unresolved` and revoked every authorized daily run. Only catalog instruments enter the automatic bar cache.
