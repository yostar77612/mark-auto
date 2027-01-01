"""Additional M13-B pre-persist invariants; no I/O, SDK, fees reducer or journal writes.

The controller must bind both raw entry/external proofs to each actual complete
read, recheck them under its lock, verify backup, run the one canonical fill
reducer on an in-memory state and append ONE owner_ledger_correction event.
Passing these checks is neither an authorization nor proof that this happened.
"""

from collections import defaultdict
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

from quantlab.trading.domain.arithmetic import decimal_operation
from quantlab.trading.domain.calendar import TradingCalendar
from quantlab.trading.domain.costs import FeeSchedule
from quantlab.trading.domain.models import Environment, Market, OrderStatus, Side
from quantlab.trading.domain.risk import AccountDailyBaseline
from quantlab.trading.domain.validation import DomainError, decimal_value, integer
from quantlab.trading.ports.contracts import FillEvent

from .automatic_state import pause
from .context import Catalog
from .daily_closes import SOURCE_ID, _changed
from .daily_retention import archive_changed
from .ledger_correction_evidence import PriceSource, ReductionEvidence, _instant, _trade_day
from .ledger_correction_survey import CorrectionDecision
from .sessions import validate_baseline
from .state import AppState


def _require(ok: bool, why: str) -> None:
    if not ok:
        raise DomainError('reconciliation_required', why)


@dataclass(frozen=True)
class EntryExecutionProof:
    """Actual SDK entry order deals from the very same healthy broker read.

    No query timestamp, normalized updated_at, journal sequence, or inferred
    date is a substitute. An old mapped order no longer retained by the broker
    cannot supply this proof; wait for a legitimate Case B if necessary.
    """

    lot_id: str
    broker_ref: str
    deals: tuple[FillEvent, ...]


@decimal_operation
def require_entry_inventory(
    state: AppState,
    evidence: ReductionEvidence,
    *,
    proofs: tuple[EntryExecutionProof, ...],
    calendar: TradingCalendar,
    observed_at: datetime,
) -> None:
    """Every external claim was supported by actually filled entry inventory at its own time.

    Previously released quantity is conservatively deducted upfront even when
    the timestamp of that release is unavailable. Every external order needs
    its own genuine submission timestamp, including filled and partially filled
    orders. A first execution or refresh time cannot substitute for it.
    The full outstanding requested quantity occupies inventory; a canceled
    remainder is not released without a proved terminal timestamp (this
    evidence type does not contain one). Equal timestamps establish no priority.
    """
    if not evidence.observed:
        _require(not proofs, 'unrelated entry execution proof')
        return
    _require(state.environment is Environment.BROKER_SIMULATION, 'entry proof only supports simulation')
    spec = evidence.instrument
    required = {claim.lot_id for claim in evidence.observed}
    _require(
        type(proofs) is tuple
        and all(isinstance(row, EntryExecutionProof) for row in proofs)
        and len(proofs) == len(required)
        and {row.lot_id for row in proofs} == required,
        'each observed lot needs complete actual entry execution proof',
    )
    lots = {row.lot_id: row for row in state.positions if row.lot_id in required}
    entries = {row.order_id: row for row in state.orders if row.order_id in required}
    _require(
        len(lots) == len(entries) == len(required)
        and sum(row.lot_id in required for row in state.positions) == len(required)
        and sum(row.order_id in required for row in state.orders) == len(required)
        and len({row.broker_ref for row in proofs}) == len(proofs)
        and {row.broker_ref for row in proofs}.isdisjoint(claim.order.broker_ref for claim in evidence.observed),
        'distinct original lots, entries and broker order identities required',
    )
    seen = {deal.execution_ref for claim in evidence.observed for deal in claim.order.deals}
    for proof in proofs:
        lot, entry = lots[proof.lot_id], entries[proof.lot_id]
        integer(entry.released_quantity, 'previous entry releases')
        integer(entry.filled, 'original entry fills', 1)
        _require(
            entry.plan.account_ref == lot.account_ref == state.account_ref
            and entry.plan.instrument_id == lot.instrument_id == spec.instrument_id
            and entry.plan.side is lot.direction
            and entry.plan.unit is spec.unit
            and not entry.plan.reduce_only
            and entry.plan.strategy_id == lot.strategy_id
            and entry.plan.strategy_version == lot.strategy_version
            and lot.origin == 'MANAGED'
            and bool(entry.broker_ref)
            and entry.broker_ref == proof.broker_ref
            and entry.filled == lot.quantity + entry.released_quantity
            and entry.average_price == lot.entry_price
            and entry.status in (OrderStatus.FILLED, OrderStatus.CANCELED)
            and type(proof.deals) is tuple
            and entry.filled <= entry.plan.quantity
            and (entry.status is OrderStatus.FILLED) == (entry.filled == entry.plan.quantity),
            'original entry inventory or broker identity cannot be established',
        )
        received: list[tuple[datetime, int]] = []
        total, quantity = Decimal(0), 0
        for deal in proof.deals:
            _require(
                isinstance(deal, FillEvent)
                and deal.execution_ref not in seen
                and deal.account_ref == lot.account_ref
                and deal.instrument_id == lot.instrument_id
                and deal.side is lot.direction
                and deal.unit is spec.unit,
                'entry execution identity or scope differs',
            )
            moment = _instant(deal.occurred_at)
            _require(
                _instant(entry.plan.decision_at) < moment <= _instant(observed_at) and _trade_day(deal.occurred_at, calendar.sessions) >= lot.entry_trade_date,
                'entry execution time is not established for this lot',
            )
            spec.validate_price(deal.price)
            seen.add(deal.execution_ref)
            quantity += deal.quantity
            total += deal.quantity * deal.price
            received.append((moment, deal.quantity))
        _require(quantity > 0 and quantity == entry.filled and total / quantity == entry.average_price, 'incomplete original entry fills')
        filled_at: dict[datetime, int] = defaultdict(int)
        requested_at: dict[datetime, int] = defaultdict(int)
        for claim in evidence.observed:
            if claim.lot_id != lot.lot_id:
                continue
            order = claim.order
            _require(order.submitted_at is not None, 'every observed order needs its actual broker submission time')
            assert order.submitted_at is not None
            submitted = _instant(order.submitted_at)
            _require(
                _instant(entry.plan.decision_at) < submitted <= _instant(observed_at)
                and _trade_day(order.submitted_at, calendar.sessions) >= lot.entry_trade_date,
                'closing submission is not attributable to the original lot',
            )
            requested_at[submitted] += order.quantity
            for deal in order.deals:
                filled = _instant(deal.occurred_at)
                _require(submitted <= filled <= _instant(observed_at), 'closing deal precedes order submission or follows observation')
                filled_at[filled] += deal.quantity
        released, outstanding = entry.released_quantity, 0
        for moment in sorted(filled_at.keys() | requested_at.keys()):
            available = sum(qty for stamp, qty in received if stamp < moment) - released
            # Same-timestamp requests all reserve capacity before any fills at
            # that timestamp. Only proven fills consume that commitment; an
            # unfilled canceled remainder conservatively remains outstanding.
            outstanding += requested_at[moment]
            _require(
                0 <= filled_at[moment] <= outstanding <= available,
                'closing order requested quantity overlaps or exceeds original entry inventory at submission',
            )
            outstanding -= filled_at[moment]
            released += filled_at[moment]


def _prior_closes(
    before: AppState,
    catalog: Catalog,
    fees: FeeSchedule,
    calendar: TradingCalendar,
    account_calendars: dict[str, TradingCalendar],
    now: datetime,
    *,
    base_calendar: TradingCalendar | None = None,
    account_markets: dict[str, Market] | None = None,
    ledger_id: str = '',
    rollover_witnesses: tuple = (),
    fee_timeline=None,
    mxf_fee_per_contract=None,
):
    from .rollover_witness import RolloverKind, judge_envelope_rollover, judging_calendar

    index = calendar.index(before.trading_day)
    if not index:
        return ()
    prior = calendar.days[index - 1]
    old = SimpleNamespace(
        state=before,
        catalog=catalog,
        fees=fees,
        mxf_fee_per_contract=mxf_fee_per_contract,
        fee_timeline=fee_timeline,
        clock=SimpleNamespace(now=lambda: now),
    )
    book_markets = {book.account_ref: book.market for book in before.manual_books if book.market is not None}
    markets = dict(book_markets)
    if account_markets:
        markets.update(account_markets)
    result = []
    rolled_added = None
    for reference, account_calendar in account_calendars.items():
        rows = [row for row in before.daily_account_closes if row.account_ref == reference and row.trade_date == prior]
        _require(len(rows) <= 1, 'duplicate previous close')
        if not rows:
            return ()
        close = rows[0]
        if close.invalidated or close.source_id != SOURCE_ID or _changed(old, close):
            return ()
        judged = judging_calendar(
            base_calendar=base_calendar,
            catalog=catalog,
            current_calendar=account_calendar,
            sealed_calendar_id=close.calendar_id,
            sealed_calendar_version=close.calendar_version,
            sealed_day=prior,
            target_day=before.trading_day,
            ledger_id=ledger_id,
            account_ref=reference,
            market=markets.get(reference),
            allowed_kinds=frozenset((RolloverKind.PREVIOUS_DAY,)),
            witnesses=rollover_witnesses,
        )
        if judged is None or close.as_of != judged.day_session(prior).closes_at or not close.as_of <= close.captured_at <= now:
            return ()
        if (close.calendar_id, close.calendar_version) != (account_calendar.calendar_id, account_calendar.version):
            matched = next(
                row
                for row in rollover_witnesses
                if row.ledger_id == ledger_id
                and row.account_ref == reference
                and row.sealed_calendar_id == close.calendar_id
                and row.sealed_calendar_version == close.calendar_version
                and row.sealed_day == prior
                and row.target_day == before.trading_day
                and row.kind is RolloverKind.PREVIOUS_DAY
            )
            added = frozenset(matched.added_instrument_ids)
            if rolled_added is None:
                rolled_added = added
            elif rolled_added != added:
                return ()
        _require(close.consumed_on in (None, before.trading_day), 'previous close consumed on another day')
        result.append(close)
    if rolled_added is not None:
        if (
            judge_envelope_rollover(
                base_calendar=base_calendar,
                catalog=catalog,
                current_calendar=calendar,
                sealed_day=prior,
                target_day=before.trading_day,
                ledger_id=ledger_id,
                witnesses=rollover_witnesses,
                expected_added=rolled_added,
            )
            is None
        ):
            return ()
    return tuple(result)


def _check_baseline(
    before: AppState,
    prepared: AppState,
    catalog: Catalog,
    fees: FeeSchedule,
    calendar: TradingCalendar,
    account_calendars: dict[str, TradingCalendar],
    now: datetime,
    *,
    base_calendar: TradingCalendar | None = None,
    account_markets: dict[str, Market] | None = None,
    ledger_id: str = '',
    rollover_witnesses: tuple = (),
    fee_timeline=None,
    mxf_fee_per_contract=None,
) -> bool:
    """Validate the pre-economic baseline projection without reimplementing its financial proofs."""
    _require(
        replace(
            prepared,
            account_daily_baselines=before.account_daily_baselines,
            automatic_daily_evidence=before.automatic_daily_evidence,
            daily_account_closes=before.daily_account_closes,
            issues=before.issues,
        )
        == before,
        'baseline preparation modified economic or unrelated state',
    )
    prior = _prior_closes(
        before,
        catalog,
        fees,
        calendar,
        account_calendars,
        now,
        base_calendar=base_calendar,
        account_markets=account_markets,
        ledger_id=ledger_id,
        rollover_witnesses=rollover_witnesses,
        fee_timeline=fee_timeline,
        mxf_fee_per_contract=mxf_fee_per_contract,
    )
    if not prior:
        _require(prepared == before, 'no complete verified prior close; baseline cannot be invented')
        return False
    evidence = prepared.automatic_daily_evidence
    _require(evidence is not None, 'verified prior close must be consumed before correction')
    assert evidence is not None
    _require(
        prepared.issues == tuple(code for code in before.issues if code != 'account_daily_baseline_required'),
        'only the proved account baseline issue may clear',
    )
    references = tuple(sorted(account_calendars))
    validate_baseline(
        evidence,
        environment=before.environment,
        account_refs=references,
        calendar=calendar,
        fees=fees,
        now=now,
        trade_date=before.trading_day,
        trusted_sources=frozenset((SOURCE_ID,)),
        base_calendar=base_calendar,
        catalog=catalog,
        ledger_id=ledger_id,
        rollover_witnesses=rollover_witnesses,
        fee_timeline=fee_timeline,
        mxf_fee_per_contract=mxf_fee_per_contract,
    )
    splits = tuple(sorted((row.account_ref, row.net_pnl) for row in prior))
    _require(evidence.account_previous_close == splits, 'baseline must equal the unchanged prior-close evidence')
    prior_keys = {(row.account_ref, row.trade_date) for row in prior}
    expected_closes = tuple(
        replace(row, consumed_on=before.trading_day) if (row.account_ref, row.trade_date) in prior_keys else row for row in before.daily_account_closes
    )
    _require(prepared.daily_account_closes == expected_closes, 'prior close must be consumed on the current day only')
    old_rows = {row.account_ref: row for row in before.account_daily_baselines}
    new_rows = {row.account_ref: row for row in prepared.account_daily_baselines}
    _require(len(old_rows) == len(before.account_daily_baselines) and len(new_rows) == len(prepared.account_daily_baselines), 'duplicate account baseline')
    expected = dict(old_rows)
    for ref, pnl in splits:
        previous = old_rows.get(ref)
        _require(previous is None or previous.trade_date != before.trading_day or previous.previous_close_pnl == pnl, 'same-day baseline changed')
        expected[ref] = AccountDailyBaseline(ref, before.trading_day, pnl, SOURCE_ID)
    _require(new_rows == expected, 'exact prior-close account baselines required')
    return True


def _check_new_orders(before: AppState, after: AppState, decision: CorrectionDecision) -> tuple:
    evidence = decision.evidence
    targets = {row.lot_id: row.quantity for row in evidence.reductions}
    lots = {row.lot_id: row for row in before.positions}
    new_lots = {row.lot_id: row for row in after.positions}
    old_orders = {row.order_id: row for row in before.orders}
    new_orders = {row.order_id: row for row in after.orders}
    _require(
        len(targets) == len(evidence.reductions)
        and bool(targets)
        and len(lots) == len(before.positions) == len(new_lots) == len(after.positions)
        and lots.keys() == new_lots.keys()
        and len(old_orders) == len(before.orders)
        and len(new_orders) == len(after.orders)
        and old_orders.keys() <= new_orders.keys(),
        'correction cannot erase or duplicate lots or orders',
    )
    _require(targets.keys() <= lots.keys() and targets.keys() <= old_orders.keys(), 'correction lot must have its existing entry')
    for lot_id, old in lots.items():
        current = new_lots[lot_id]
        if lot_id not in targets:
            _require(current == old, 'unselected lot changed')
            continue
        delta = targets[lot_id]
        _require(
            old.account_ref == decision.account_ref
            and old.instrument_id == evidence.instrument.instrument_id
            and 0 < delta <= old.quantity
            and current.quantity == old.quantity - delta
            and current.sellable_quantity == max(0, old.sellable_quantity - delta)
            and replace(current, quantity=old.quantity, sellable_quantity=old.sellable_quantity, realized_pnl=old.realized_pnl) == old,
            'selected lot changed beyond its verified reduction',
        )
    for order_id, old in old_orders.items():
        current = new_orders[order_id]
        if order_id not in targets:
            _require(current == old, 'unrelated order changed')
            continue
        delta = targets[order_id]
        _require(
            current.released_quantity == old.released_quantity + delta
            and current.reservation.quantity == old.reservation.quantity - delta
            and Decimal(0) <= current.reservation.risk <= old.reservation.risk
            and replace(current, released_quantity=old.released_quantity, reservation=old.reservation) == old
            and replace(current.reservation, quantity=old.reservation.quantity, risk=old.reservation.risk) == old.reservation,
            'original entry reservation changed beyond the verified reduction',
        )
    added = tuple(row for row in after.orders if row.order_id not in old_orders)
    existing_refs = {(row.plan.account_ref, row.broker_ref) for row in before.orders if row.broker_ref}
    new_refs = [(row.plan.account_ref, row.broker_ref) for row in added if row.broker_ref]
    _require(len(set(new_refs)) == len(new_refs) and existing_refs.isdisjoint(new_refs), 'correction reuses an existing broker identity')
    _require(len({row.key for row in after.orders}) == len(after.orders), 'duplicate correction order key')
    spec = evidence.instrument
    if evidence.observed:
        _require(decision.owner_price is None, 'observed corrections cannot supply a declared price')
        expected = [
            (
                claim.lot_id,
                claim.order.broker_ref,
                claim.order.quantity,
                claim.order.filled,
                claim.limit_price,
                claim.average_price,
                claim.order.status,
                PriceSource.OBSERVED,
            )
            for claim in evidence.observed
        ]
    else:
        owner = decision.owner_price
        _require(owner is not None and owner.source in (PriceSource.DECLARED, PriceSource.ESTIMATED), 'explicit Case B price source required')
        assert owner is not None
        spec.validate_price(owner.price)
        expected = [(row.lot_id, '', row.quantity, row.quantity, owner.price, owner.price, OrderStatus.FILLED, owner.source) for row in evidence.reductions]
    _require(len(added) == len(expected), 'every correction must have exactly its verified terminal order')
    for order in added:
        plan = order.plan
        lot = lots.get(plan.exit_lot_id)
        _require(lot is not None and lot.lot_id in targets, 'correction does not identify an existing lot')
        assert lot is not None
        _require(
            plan.reduce_only
            and plan.instrument_id == lot.instrument_id == spec.instrument_id
            and plan.account_ref == lot.account_ref == decision.account_ref
            and plan.environment is before.environment
            and plan.unit is spec.unit
            and plan.side is (Side.SELL if lot.direction is Side.BUY else Side.BUY)
            and (plan.strategy_id, plan.strategy_version) == (lot.strategy_id, lot.strategy_version)
            and plan.decision_at == decision.decision_at
            and plan.state_version == before.version
            and plan.stop_price == dict(before.protection_stops).get(lot.lot_id, old_orders[lot.lot_id].plan.stop_price)
            and order.policy == lot.policy
            and order.reservation.account_ref == lot.account_ref
            and order.reservation.instrument_id == lot.instrument_id
            and order.reservation.quantity == 0
            and order.reservation.cash == 0
            and order.reservation.risk == 0
            and order.reservation.status is order.status
            and (order.filled or not order.costs),
            'correction order must be terminal, scoped, reduce-only and decided now',
        )
        decimal_value(order.costs, 'correction costs', nonnegative=True)
        matches = [
            row
            for row in expected
            if row[:7] == (lot.lot_id, order.broker_ref, plan.quantity, order.filled, plan.limit_price, order.average_price, order.status)
            and order.key.startswith('owner-correction:' + row[7].value + ':')
        ]
        _require(len(matches) == 1, 'correction order differs from the selected evidence or provenance')
        expected.remove(matches[0])
    _require(not expected, 'missing terminal correction order')
    _require(
        after.costs - before.costs == sum((order.costs for order in added), Decimal(0))
        and after.realized_pnl - before.realized_pnl == sum((new_lots[key].realized_pnl - lots[key].realized_pnl for key in targets), Decimal(0)),
        'correction financial totals disagree with the canonical reducer output',
    )
    return added


@decimal_operation
def require_correction_projection(
    before: AppState,
    prepared: AppState,
    proposed: AppState,
    decision: CorrectionDecision,
    *,
    catalog: Catalog,
    fees: FeeSchedule,
    calendar: TradingCalendar,
    account_refs: tuple[str, ...],
    account_calendars: tuple[tuple[str, TradingCalendar], ...],
    entry_proofs: tuple[EntryExecutionProof, ...] = (),
    entry_calendar: TradingCalendar | None = None,
    entry_observed_at: datetime | None = None,
    risk_quotes=None,
    manual_budget=None,
    valuation_calendar=None,
    mxf_fee_per_contract=None,
    base_calendar: TradingCalendar | None = None,
    account_markets: dict[str, Market] | None = None,
    ledger_id: str = '',
    rollover_witnesses: tuple = (),
    fee_timeline=None,
) -> None:
    """Validate a purely in-memory proposal. The sole existing reducer must supply financial values."""
    now = decision.decision_at
    _instant(now)
    per_account = dict(account_calendars)
    _require(
        bool(per_account)
        and len(per_account) == len(account_calendars) == len(account_refs)
        and set(account_refs) == per_account.keys()
        and decision.account_ref in per_account
        and {book.account_ref for book in before.manual_books} <= per_account.keys()
        and len({(row.account_ref, row.trade_date) for row in before.daily_account_closes}) == len(before.daily_account_closes)
        and len({(row.account_ref, row.trade_date) for row in before.daily_close_archives}) == len(before.daily_close_archives)
        and before.environment is Environment.BROKER_SIMULATION
        and before.account_ref == decision.account_ref
        and before.version == prepared.version == proposed.version == decision.version
        and before.automatic.auto_paused
        and not before.engine_closed
        and 'state_conflict' not in before.issues
        and catalog.resolve(decision.evidence.instrument.instrument_id) == decision.evidence.instrument,
        'correction account, ledger version or contract changed',
    )
    if decision.evidence.observed:
        _require(
            entry_calendar is not None
            and entry_observed_at is not None
            and timedelta(0) <= _instant(now) - _instant(entry_observed_at) <= timedelta(seconds=30),
            'fresh complete entry execution proof required',
        )
        assert entry_calendar is not None and entry_observed_at is not None
        require_entry_inventory(before, decision.evidence, proofs=entry_proofs, calendar=entry_calendar, observed_at=entry_observed_at)
    else:
        _require(not entry_proofs, 'unrelated entry execution proof')
    session = per_account[decision.account_ref].day_session(before.trading_day)
    _require(now.astimezone(session.closes_at.tzinfo).date() == before.trading_day and now < session.closes_at, 'wait for next ledger trading day')
    if entry_calendar is not None:
        product_day = entry_calendar.day_session(before.trading_day)
        _require(now < product_day.closes_at, 'wait for next instrument trading day')
    baseline = _check_baseline(
        before,
        prepared,
        catalog,
        fees,
        calendar,
        per_account,
        now,
        base_calendar=base_calendar or valuation_calendar,
        account_markets=account_markets,
        ledger_id=ledger_id,
        rollover_witnesses=rollover_witnesses,
        fee_timeline=fee_timeline,
        mxf_fee_per_contract=mxf_fee_per_contract,
    )
    expected_books = prepared.manual_books
    allowed_automatic = (prepared.automatic, pause(prepared.automatic, 'owner_ledger_correction'))
    if risk_quotes is not None:
        # Start with the old ES latches, never trust a new latch from the
        # proposal. Re-evaluate the canonical threshold using this command's
        # frozen quotes, ledger day, and actual amended economics.
        from .research_model_execution import research_model_limit_state

        view = SimpleNamespace(
            state=replace(proposed, automatic=allowed_automatic[1]),
            configuration=SimpleNamespace(environment=before.environment),
            calendar=valuation_calendar or entry_calendar or calendar,
            catalog=catalog,
            quotes=risk_quotes,
            clock=SimpleNamespace(now=lambda: now),
        )
        if manual_budget is not None:
            from .manual_book import manual_loss_after_correction

            # Do not validate a proposed halt against itself. Rebuild the exact
            # prior book flags, then require the unchanged manual loss authority.
            neutral = replace(view.state, manual_books=prepared.manual_books, daily_locks=prepared.daily_locks)
            manual = SimpleNamespace(
                **dict(vars(view), state=neutral),
                gateways=account_refs,
                fees=fees,
                mxf_fee_per_contract=mxf_fee_per_contract,
                fee_timeline=fee_timeline,
                rollover_ledger_id=ledger_id,
                rollover_witnesses=rollover_witnesses,
            )
            manual_expected = manual_loss_after_correction(manual, manual_budget)
            expected_books = manual_expected.manual_books
            _require(set(manual_expected.daily_locks) <= set(proposed.daily_locks), 'manual loss latch was omitted')
        _, expected = research_model_limit_state(view)
        allowed_automatic = (expected.automatic,)
        _require(set(expected.issues) <= set(proposed.issues), 'correction cannot hide research risk')

    _require(
        proposed.stopped
        and proposed.automatic.auto_paused
        and not proposed.automatic.daily.authorized_run
        and not proposed.reconciled
        and set(prepared.issues) <= set(proposed.issues)
        and proposed.manual_books == expected_books
        and proposed.automatic in allowed_automatic
        and (baseline or 'account_daily_baseline_required' in proposed.issues)
        and set(prepared.account_daily_locks) <= set(proposed.account_daily_locks)
        and set(prepared.daily_locks) <= set(proposed.daily_locks)
        and (not prepared.manual_stopped or proposed.manual_stopped),
        'correction cannot resume, clear protective latches or conceal missing baseline',
    )
    allowed = (
        'positions',
        'orders',
        'costs',
        'realized_pnl',
        'daily_pnl',
        'account_daily_locks',
        'daily_locks',
        'manual_receivables',
        'manual_books',
        'automatic',
        'stopped',
        'reconciled',
        'issues',
        'manual_stopped',
        'event_ids',
        'event_hashes',
    )
    _require(replace(proposed, **{name: getattr(prepared, name) for name in allowed}) == prepared, 'unrelated ledger state or broker cursor changed')
    _require(
        proposed.event_ids[: len(prepared.event_ids)] == prepared.event_ids and proposed.event_hashes[: len(prepared.event_hashes)] == prepared.event_hashes,
        'existing event provenance was removed or rewritten',
    )
    added = _check_new_orders(prepared, proposed, decision)
    _require(proposed.manual_receivables[: len(prepared.manual_receivables)] == prepared.manual_receivables, 'existing receivables changed')
    receipts = proposed.manual_receivables[len(prepared.manual_receivables) :]
    if decision.evidence.instrument.market is Market.STOCK and any(row.account_ref == decision.account_ref for row in prepared.manual_books):
        expected_day = per_account[decision.account_ref].advance(before.trading_day, 2)
        _require(
            bool(receipts)
            and all(row.account_ref == decision.account_ref and row.available_on == expected_day and row.amount >= 0 for row in receipts)
            and sum(row.filled for row in added) > 0,
            'stock correction must retain conservative T+2 receipts',
        )
    else:
        _require(not receipts, 'unexpected non-stock correction receivables')
    original = SimpleNamespace(
        state=before,
        catalog=catalog,
        fees=fees,
        mxf_fee_per_contract=mxf_fee_per_contract,
        fee_timeline=fee_timeline,
        clock=SimpleNamespace(now=lambda: now),
    )
    final = SimpleNamespace(
        state=proposed,
        catalog=catalog,
        fees=fees,
        mxf_fee_per_contract=mxf_fee_per_contract,
        fee_timeline=fee_timeline,
        clock=SimpleNamespace(now=lambda: now),
    )
    # The exact existing close and archive proofs are used, not cloned hashes.
    _require(
        all(
            old.invalidated or _changed(original, old) or not _changed(final, new)
            for old, new in zip(before.daily_account_closes, proposed.daily_account_closes, strict=True)
        )
        and all(row.invalidated or archive_changed(original, row) or not archive_changed(final, row) for row in before.daily_close_archives),
        'correction would damage an unchanged daily seal or archive',
    )
