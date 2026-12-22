# Hotfix: engine error boundaries and unsent exit claims

Status: IMPLEMENTED. Source: the 2026-12-22 code review (P0-1, P0-2, P0-3); the owner approved the claim rule on 2026-12-22.

## Observed

1. `TradingEngine.exit_lot` and the roll lifecycle indexed `engine.quotes` directly. Before the first refresh, or while one instrument's quote query kept failing, a forced exit, an expiry exit or a roll raised `KeyError`. The coordinator treats an unknown exception as a storage failure, so all automatic exits stopped until a restart.
2. The forced-exit claim is journaled before the order row. After such a fault, or when the process died in between, the claim came back as UNKNOWN. Nothing could settle it: the exit was never sent again and automatic trading could not be resumed.
3. The coordinator ran the market display, the alert scan and the trading cycle in one `try`. A locked K-line database latched the trading journal; a typed K-line error skipped the whole trading round.
4. The broker query worker only expected `DomainError`. Anything else ended the thread for good, with no visible sign.

## Rules

### R1 — A missing quote is a typed refusal

`TradingEngine.require_quote` raises `stale_quote`. A forced exit records a known miss and retries under the unchanged 30 second spacing and 13:43 cutoff.

### R2 — An exit claim may be settled as never sent only with complete proof

`automatic.reconcile_automatic` (the explicit reconcile action) settles an exit claim when **all** of these hold. Otherwise the claim stays UNKNOWN and nothing is sent.

| Side | Evidence |
| --- | --- |
| Reconciliation | every account freshly observed (30 seconds, checked again after the journal proof), no unmapped or unresolved order, the ledger healthy |
| Ledger | no order with that key in **any** snapshot of the verified journal; the order row is always written before the adapter call |
| Broker orders | the list covers the session of the claim, and holds no unexplained order on the closing side of that instrument |
| Broker fills | the net position equals the ledger |

Coverage of the session is proven, not assumed:
- a forced exit belongs to an intraday lot, so the lot's own entry order must still be in the broker list;
- a daily exit is only settled inside its own target session.

A settled forced exit becomes REJECTED and goes back through the ordinary exit checks and time window. A settled daily exit becomes KNOWN_NO_ORDER; it is not sent again, and the next close evaluates the position anew.

Not covered, unchanged: daily ENTRY claims (owner declaration only, `daily_resolution.declare_daily_not_sent`) and interrupted 1m/5m evaluations. A claim whose session is over also stays UNKNOWN.

### R3 — Stages fail alone, and every fault is visible

| Loop | A fault means | Visible as |
| --- | --- | --- |
| Market display poll | a market gap: queued bars are dropped, automatic entries pause with `automatic_market_gap`, protective exits go on. The aborted poll may have lost ticks, so the minutes in progress and the next minute of each instrument are incomplete and never become bars | the error code on every watched instrument |
| Alert scan | alerts only | the existing scanner gap warning |
| Trading cycle | unchanged: an unknown exception latches `storage_failed` | unchanged |
| Broker query | cached account facts are withdrawn, the book halts with `operation_failed`, the next round tries again | the manual trading reasons |

Broad `except` exists only at the outermost level of these loops. Each distinct fault is logged once per ten minutes with its type and code location, never its message, because a message may carry broker or account details.
