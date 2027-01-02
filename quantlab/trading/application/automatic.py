"""Completed-bar execution and durable protective exits using trusted cached facts."""

from dataclasses import replace
from datetime import datetime, timedelta
from functools import partial
import re
from typing import TYPE_CHECKING

from . import automatic_state as claims, daily_state as daily_claims
from .account_risk import assert_account_resume, observe_account_limits
from .automatic_capacity import assert_automatic_observation, automatic_daily_pnl, latest_protective_observation, shared_sim_allocations
from .coordinator import _entry_decision, _exit_decision
from .execution import (
    ExecutionService,
    _is_owner_submitted,
    awaiting_report,
    expire_pending_submissions,
    has_awaiting_report,
    is_awaiting_submit,
    is_program_exit,
)
from .exit_history import ExitHistory, exit_cancel_kind
from .preflight import assert_preflight
from .research_model_execution import (
    evaluate_intraday_research_model,
    is_research_model_record,
    observe_research_model_limits,
    resolve_research_model_spec,
)
from .sessions import resolve_session
from .state import ACTIVE
from quantlab.trading.domain.auto_cycle import (
    EXIT_REJECT_THRESHOLD,
    RETRY_INTERVAL,
    TAIPEI,
    EvaluationCursor,
    complete_buckets,
    evaluation_key,
    evaluation_key_matches,
    exit_price_worsened,
    exit_retry_interval,
    force_exit_due,
    force_exit_window,
    position_overdue,
    quote_usable,
)
from quantlab.trading.domain.automatic_calendar import automatic_day_calendar, calendar_for_instrument
from quantlab.trading.domain.live_bars import LiveBar
from quantlab.trading.domain.models import Environment, HoldingKind, Market, OrderStatus, Side
from quantlab.trading.domain.strategy import CompletedBar, is_index_future_contract, is_intraday_research_model, is_mxf, is_tmf, resolve_tmf_near
from quantlab.trading.domain.validation import DomainError
from quantlab.trading.ports.manual import ManualAccountObservation

if TYPE_CHECKING:
    from .engine import TradingEngine

UNCERTAIN = frozenset((OrderStatus.SUBMITTING, OrderStatus.UNKNOWN, OrderStatus.CANCEL_PENDING))
LOSS_LIMIT_ISSUES = frozenset(('daily_baseline_required', 'account_daily_loss_limit', 'research_model_daily_loss_limit'))


def _assert_simulation(engine: 'TradingEngine') -> None:
    engine.assert_execution_allowed()
    if engine.configuration.environment is not Environment.BROKER_SIMULATION:
        raise DomainError('capability_missing', 'completed-bar automatic execution requires broker simulation')


def _store(engine, kind, automatic) -> None:
    if automatic is not None and automatic != engine.state.automatic:
        engine._persist(kind, replace(engine.state, automatic=automatic))


def pause_automatic(engine: 'TradingEngine', reason: str) -> None:
    """A separate automatic latch; a manual resume cannot change this state."""
    with engine.lock:
        _assert_simulation(engine)
        automatic = claims.pause(engine.state.automatic, reason)
        if automatic != engine.state.automatic or not engine.state.stopped:
            engine._persist('automatic_paused', replace(engine.state, stopped=True, automatic=automatic))


def _accounts(engine) -> tuple[str, ...]:
    return tuple(sorted({row.form.account_ref for row in engine.state.strategies if row.parameters is not None}))


def _assert_reconciled_ledger(engine, tolerated) -> None:
    if (
        engine.storage_failed
        or engine.state.engine_closed
        or not engine.state.reconciled
        or set(engine.state.issues) - tolerated
        or engine.state.reconciliation
    ):
        raise DomainError('reconciliation_required', 'automatic execution requires a healthy reconciled ledger')


def _healthy(engine, reported=frozenset()) -> None:
    # The native manual ledger has dated per-account baselines. Its legacy
    # aggregate marker is preserved, never cleared or replaced with invented PnL.
    _assert_reconciled_ledger(engine, {'daily_baseline_required'} | reported)
    if engine.state.trading_day in engine.state.daily_locks:
        raise DomainError('risk_rejected')
    if any(job.status != 'APPLIED' for job in engine.state.corporate_actions) or any(job.status == 'FROZEN' for job in engine.state.rolls):
        raise DomainError('reconciliation_required', 'lifecycle work remains unresolved')


def assert_book_proofs(engine) -> None:
    """The confirmed virtual books and their baselines of today. Reads only."""
    supported = tuple(spec for spec in engine.catalog.instruments if spec.market is Market.STOCK or is_index_future_contract(spec))
    context = resolve_session(automatic_day_calendar(engine.calendar, supported), engine.clock.now())
    if context.trade_date != engine.state.trading_day:
        raise DomainError('account_daily_baseline_required', 'ledger day must be synchronized before accepting its closing evidence')
    allocations = shared_sim_allocations(engine)
    if not set(_accounts(engine)) <= {row.account_ref for row in allocations}:
        raise DomainError('manual_book_not_enabled', 'every automatic account needs a confirmed virtual book')
    automatic_daily_pnl(engine)  # Every shared book needs its own current dated baseline.


def assert_resume_proofs(engine) -> None:
    """For preparing and resuming only. Never on a dispatch round: a refusal there pauses and would hold back saved exits."""
    if getattr(engine, 'rollover_pending', False):
        raise DomainError('close_rollover_checking')
    assert_book_proofs(engine)
    supported = tuple(spec for spec in engine.catalog.instruments if spec.market is Market.STOCK or is_index_future_contract(spec))
    calendar = automatic_day_calendar(engine.calendar, supported)
    context = resolve_session(calendar, engine.clock.now())
    evidence = engine.state.automatic_daily_evidence
    if (
        evidence is not None
        and evidence.trade_date == context.trade_date
        and (evidence.calendar_id, evidence.calendar_version) != (calendar.calendar_id, calendar.version)
    ):
        from .rollover_witness import engine_ledger_id, engine_witnesses
        from .sessions import BASELINE_ISSUE, validate_baseline

        try:
            validate_baseline(
                evidence,
                environment=engine.configuration.environment,
                account_refs=tuple(engine.gateways),
                calendar=calendar,
                fees=engine.fees,
                now=engine.clock.now(),
                trade_date=context.trade_date,
                trusted_sources=frozenset((evidence.source_id,)),
                base_calendar=engine.calendar,
                catalog=engine.catalog,
                ledger_id=engine_ledger_id(engine),
                rollover_witnesses=engine_witnesses(engine),
                fee_timeline=getattr(engine, 'fee_timeline', None),
                mxf_fee_per_contract=getattr(engine, 'mxf_fee_per_contract', None),
            )
        except DomainError as error:
            if error.code == BASELINE_ISSUE:
                raise DomainError('account_daily_baseline_required', error.detail) from None
            raise


def _entry_proofs(engine) -> None:
    assert_book_proofs(engine)
    validator = getattr(engine, 'automatic_entry_validator', None)
    if not callable(validator):
        raise DomainError('capability_missing', 'current server-side automatic entry proofs are required')
    for reference in _accounts(engine):
        validator(reference)
        assert_automatic_observation(engine, reference)
        assert_account_resume(engine, reference)
        assert_preflight(engine, reference)
    _healthy(engine)


def _assert_entry_window(engine) -> None:
    scopes = set()
    for row in engine.state.strategies:
        if row.parameters is not None and row.state == 'ACTIVE' and row.policy.kind is HoldingKind.INTRADAY:
            inst = (
                resolve_research_model_spec(engine, row, allow_settlement_day=True).instrument_id if is_research_model_record(row) else row.form.instrument_id
            )
            scopes.add((inst, row.policy, engine.state.trading_day))
    scopes.update(
        (lot.instrument_id, lot.policy, lot.holding_origin)
        for lot in engine.state.positions
        if lot.quantity and lot.origin == 'MANAGED' and lot.policy.kind is HoldingKind.INTRADAY
    )
    for instrument_id, policy, day in scopes:
        session = calendar_for_instrument(engine.calendar, engine.catalog.resolve(instrument_id)).day_session(day)
        window = force_exit_window(policy.kind, engine.catalog.resolve(instrument_id).market, session)
        if window is not None and engine.clock.now() >= window.due_at:
            raise DomainError('intraday_force_exit')


def _missing_close(engine) -> DomainError | None:
    """Apply yesterday's sealed closes to a book with minute strategies only, or say why they cannot be used."""
    from .daily_execution import baseline_due, prepare_daily_baseline
    from .manual_book import release_manual_day_wait
    from .rollover_witness import engine_witnesses

    if baseline_due(engine):
        try:
            prepare_daily_baseline(engine)
        except DomainError as error:
            if engine.storage_failed:
                raise
            return error
    elif engine_witnesses(engine):
        release_manual_day_wait(engine)
    return None


def resume_automatic(engine: 'TradingEngine') -> None:
    """Explicit user action after current reconciliation, preflight and loss checks."""
    with engine.lock:
        _assert_simulation(engine)
        from .daily_execution import prepare_daily_baseline, records

        if records(engine):
            prepare_daily_baseline(engine)
        else:
            _missing_close(engine)  # what is missing then is refused by the entry proofs below
        observe_research_model_limits(engine)
        if engine.state.trading_day in engine.state.automatic.research_model_daily_locks and any(
            is_research_model_record(row) and row.state == 'ACTIVE' for row in engine.state.strategies
        ):
            raise DomainError('research_model_daily_loss_limit')
        assert_resume_proofs(engine)
        _entry_proofs(engine)
        automatic = claims.resume(engine.state.automatic, engine.clock.now(), user_confirmed=True, reconciled=True, preflight_passed=True)
        if automatic is None:
            raise DomainError('reconciliation_required', 'an automatic claim still has an unresolved outcome')
        from .daily_execution import authorize_run

        automatic = authorize_run(engine, automatic)
        engine.fence()
        engine._persist('automatic_resumed_explicitly', replace(engine.state, stopped=False, automatic=automatic))


def _decision_key(cursor: EvaluationCursor) -> str:
    return evaluation_key(cursor)


def _cursor_orders(engine, cursor):
    return tuple(
        order
        for order in engine.state.orders
        if evaluation_key_matches(order.key, cursor) and (not order.plan.reduce_only or is_program_exit(engine.state, order))
    )


def _evaluation_result(engine, cursor, previous_order_id=''):
    orders = _cursor_orders(engine, cursor)
    if not orders:
        return None, previous_order_id
    unknown = next((order for order in orders if order.status is OrderStatus.UNKNOWN), None)
    selected = next((order for order in orders if order.order_id == previous_order_id), unknown or orders[0])
    status = next(
        (status for status in (OrderStatus.UNKNOWN, OrderStatus.SUBMITTING, OrderStatus.CANCEL_PENDING) if any(order.status is status for order in orders)),
        selected.status,
    )
    return status, selected.order_id


def _is_owner_exit_order(state, order) -> bool:
    return _is_owner_submitted(state, order) or any(
        req.operation == 'AMEND' and req.order_id == order.order_id and req.status != 'REJECTED' for req in state.manual_requests
    )


def _today_program_exits(state, lot_id: str) -> tuple:
    today = state.trading_day
    return tuple(
        order
        for order in state.orders
        if order.plan.exit_lot_id == lot_id
        and is_program_exit(state, order)
        and order.plan.environment is Environment.BROKER_SIMULATION
        and order.plan.decision_at.astimezone(TAIPEI).date() == today
    )


def _today_lot_exits(engine, lot_id: str) -> tuple:
    """Also require a fresh observation after we cancel an owner's order in the forced window."""
    today = engine.state.trading_day
    cancels = _exit_cancel_history(engine)
    return tuple(
        order
        for order in engine.state.orders
        if order.plan.reduce_only
        and order.plan.exit_lot_id == lot_id
        and order.plan.environment is Environment.BROKER_SIMULATION
        and (
            (is_program_exit(engine.state, order) and order.plan.decision_at.astimezone(TAIPEI).date() == today)
            or (order.order_id in cancels and cancels[order.order_id][1].astimezone(TAIPEI).date() == today)
        )
    )


def _consecutive_rejected(orders: tuple) -> int:
    count = 0
    for order in reversed(orders):
        if order.status is OrderStatus.REJECTED:
            count += 1
        else:
            break
    return count


def _record_exit_rejection_pause(engine, lot_id: str) -> int:
    streak = _consecutive_rejected(_today_program_exits(engine.state, lot_id))
    if streak >= EXIT_REJECT_THRESHOLD:
        pause_automatic(engine, 'exit_rejected')
    return streak


def _submitted_with_broker_ref(engine, order) -> bool:
    history = getattr(engine, 'exit_history', None)
    return bool(order.broker_ref and history is not None and history.numbered.get(order.order_id) == order.broker_ref)


def _needs_owner_confirmation(engine, order) -> bool:
    # A reference learned by tag is enough to apply fills, never proof of a submission receipt.
    return 'outcome_unknown' in engine.state.issues and not _submitted_with_broker_ref(engine, order)


def _exit_cancel_history(engine) -> dict[str, tuple[int, datetime]]:
    history = getattr(engine, 'exit_history', None)
    if history is None:  # In-memory engines have no journal and supply their event list.
        history = ExitHistory()
        for kind, _ in engine.events:
            history.record(kind)
    return history.cancels


def _healthy_broker_order_confirmed(engine, order) -> bool:
    now = engine.clock.now()
    obs = latest_protective_observation(engine, order.plan.account_ref)
    if (
        not isinstance(obs, ManualAccountObservation)
        or obs.environment is not Environment.BROKER_SIMULATION
        or obs.source != 'SHIOAJI_SCOPED_REFRESH_HEALTHY'
        or obs.unmapped
        or not 0 <= (now - obs.as_of).total_seconds() <= 30
    ):
        return False
    validator = getattr(engine, 'automatic_observation_validator', None)
    if callable(validator):
        try:
            validator(order.plan.account_ref, obs)
        except DomainError:
            return False
    return any(
        row.local_order_id == order.order_id
        and row.broker_order_ref == order.broker_ref
        and row.status is order.status
        and row.cumulative_quantity == order.filled
        for row in obs.orders
    )


def _in_forced_exit_window(engine, lot_id: str) -> bool:
    lot = next((row for row in engine.state.positions if row.lot_id == lot_id and row.quantity), None)
    if lot is None:
        return False
    try:
        spec = engine.catalog.resolve(lot.instrument_id)
        session = calendar_for_instrument(engine.calendar, spec).day_session(lot.holding_origin)
        window = force_exit_window(lot.policy.kind, spec.market, session)
    except DomainError:
        return False
    return window is not None and engine.clock.now() >= window.due_at


def _exit_observation_confirmed(engine, lot, last_order, now) -> bool:
    if _needs_owner_confirmation(engine, last_order):
        return False
    if not last_order.broker_ref:
        return True
    obs = latest_protective_observation(engine, lot.account_ref)
    cancels = _exit_cancel_history(engine)
    cancel_at = cancels[last_order.order_id][1] if last_order.order_id in cancels else None
    anchor = max(last_order.plan.decision_at, cancel_at) if cancel_at is not None else last_order.plan.decision_at
    if not isinstance(obs, ManualAccountObservation) or not 0 <= (now - obs.as_of).total_seconds() <= 30 or obs.as_of < anchor:
        return False
    return any(
        row.local_order_id == last_order.order_id and row.status is last_order.status and row.cumulative_quantity == last_order.filled for row in obs.orders
    )


def _sync_results(engine, *, observed: bool = False) -> None:
    for row in tuple(engine.state.automatic.evaluations):
        status, order_id = _evaluation_result(engine, row.cursor, row.order_id)
        if status is OrderStatus.UNKNOWN:
            # 'order_result_unknown' stops the forced exits from being repeated. An entry the broker had accepted, whose cancel
            # got no answer, is no doubt about an exit, and what it may still fill has to be closed.
            unknown = [order for order in _cursor_orders(engine, row.cursor) if order.status is OrderStatus.UNKNOWN]
            reasons = engine.state.automatic.reasons
            known_cancel = row.order_result is OrderStatus.UNKNOWN and 'entry_cancel_unknown' in reasons and 'order_result_unknown' not in reasons
            accepted_entries = row.phase == 'COMPLETED' and all(
                order.broker_ref
                and not order.plan.reduce_only
                and (row.order_result in (OrderStatus.ACCEPTED, OrderStatus.PARTIALLY_FILLED) or order.order_id in engine.entry_cancels or known_cancel)
                for order in unknown
            )
            reason = 'entry_cancel_unknown' if accepted_entries else 'order_result_unknown'
            updated = replace(row, order_result=status, order_id=row.order_id or order_id)
            automatic = claims.pause(
                replace(engine.state.automatic, evaluations=tuple(updated if old.cursor == row.cursor else old for old in engine.state.automatic.evaluations)),
                reason,
            )
            if automatic != engine.state.automatic or not engine.state.stopped:
                engine._persist('automatic_evaluation_unknown', replace(engine.state, stopped=True, automatic=automatic))
            continue
        if status is None or status in UNCERTAIN:
            continue
        if row.phase == 'CLAIMED' or observed:
            _store(
                engine,
                'automatic_evaluation_observed',
                claims.complete_evaluation(
                    engine.state.automatic,
                    row.cursor,
                    status,
                    order_id=order_id,
                    observed=observed,
                ),
            )
    for intent in tuple(engine.state.automatic.daily.intents):
        if intent.phase != 'CLAIMED':
            continue
        order = next((row for row in engine.state.orders if row.key == intent.key and (not intent.order_id or row.order_id == intent.order_id)), None)
        if order is not None and order.status not in UNCERTAIN:
            daily = daily_claims.record_result(engine.state.automatic.daily, intent.key, known=True, order_id=order.order_id)
            _store(engine, 'daily_dispatch_observed', replace(engine.state.automatic, daily=daily))
    for row in tuple(engine.state.automatic.forced_attempts):
        order = next((order for order in engine.state.orders if order.key == row.key), None)
        if order is None or order.status == row.status:
            continue
        # UNKNOWN resolves by explicit reconcile, or automatically in the forced-exit window
        # when the broker gave an order ref at submit and a healthy account query confirms a definite status.
        auto_recover = (
            row.status is OrderStatus.UNKNOWN
            and not observed
            and order.status not in UNCERTAIN
            and _submitted_with_broker_ref(engine, order)
            and _healthy_broker_order_confirmed(engine, order)
            and _in_forced_exit_window(engine, row.lot_id)
        )
        cancel_unconfirmed = (
            row.status is OrderStatus.CANCEL_PENDING
            and order.status in (OrderStatus.ACCEPTED, OrderStatus.PARTIALLY_FILLED)
            and _healthy_broker_order_confirmed(engine, order)
        )
        late_rejected = (
            row.status in (OrderStatus.ACCEPTED, OrderStatus.PARTIALLY_FILLED, OrderStatus.CANCEL_PENDING)
            and order.status is OrderStatus.REJECTED
            and _healthy_broker_order_confirmed(engine, order)
        )
        if row.status is OrderStatus.UNKNOWN and not observed and not auto_recover:
            continue
        _store(
            engine,
            'automatic_force_observed',
            claims.transition_force_attempt(
                engine.state.automatic,
                row.lot_id,
                row.attempt,
                order.status,
                order_id=order.order_id,
                observed=observed or auto_recover or cancel_unconfirmed or late_rejected or order.status is OrderStatus.CANCELED,
            ),
        )


def _owned_automatic_order(engine, order, force_keys) -> bool:
    plan = order.plan
    record = next((row for row in engine.state.strategies if (row.strategy_id, row.version) == (plan.strategy_id, plan.strategy_version)), None)
    if record is None or record.parameters is None or record.form.account_ref != plan.account_ref:
        return False
    if record.form.environment is not plan.environment or plan.environment is not Environment.BROKER_SIMULATION:
        return False
    prefix = f'auto:{plan.strategy_id}:{plan.strategy_version}:{plan.instrument_id}:{record.parameters.bar_interval}:'
    if plan.reduce_only and not is_program_exit(engine.state, order):
        return False
    if (not plan.reduce_only or order.key.startswith('auto:')) and not order.key.startswith(prefix):
        return False
    if order.key.startswith('forced-exit:') and order.key not in force_keys:
        return False
    if plan.instrument_id == record.form.instrument_id:
        return True
    if record.parameters.instrument_rule not in ('TMF_NEAR', 'MXF_NEAR'):
        return False
    root = 'MXF' if record.parameters.instrument_rule == 'MXF_NEAR' else 'TMF'
    try:
        spec = engine.catalog.resolve(plan.instrument_id)
        return is_mxf(spec) if root == 'MXF' else is_tmf(spec)
    except DomainError as error:
        if error.code == 'instrument_unresolved' and is_research_model_record(record):
            return re.fullmatch(rf'(?:TAIFEX:)?{root}:?[0-9]{{6}}', plan.instrument_id) is not None
        raise


def _revalue_positions(engine) -> None:
    """A restart values open positions before their first quote and recorded that as an issue nothing removed.

    Value them again: the issue stays only while a quote is really missing. The engine stays stopped either way.
    """
    if 'stale_quote' in engine.state.issues:
        engine._persist('automatic_valuation_retried', replace(engine.state, issues=tuple(code for code in engine.state.issues if code != 'stale_quote')))
        observe_account_limits(engine)
        observe_research_model_limits(engine)


def reconcile_automatic(engine: 'TradingEngine', *, reported: frozenset[str] = frozenset(), history=None) -> None:
    """Use the runtime worker's accepted cache; reconciliation never resumes trading.

    reported names issues the caller shows and judges by itself; they stay in the ledger and the resume still refuses them.
    history returns the verified events of the ledger, for a caller that needs the same reading.
    """
    with engine.lock:
        _assert_simulation(engine)
        if engine.storage_failed or engine.state.engine_closed:
            raise DomainError('capability_missing')
        for reference in _accounts(engine):
            assert_automatic_observation(engine, reference)
        if any(not row.outcome_known for row in engine.state.manual_requests):
            raise DomainError('reconciliation_required', 'a manual operation still has an unresolved outcome')
        from .daily_execution import prepare_daily_baseline, reconcile_daily, records
        from .daily_resolution import release_unsent_exits, unsent_exit_claims

        _revalue_positions(engine)
        unsent = unsent_exit_claims(engine, history)
        missing = None
        if records(engine):
            prepare_daily_baseline(engine)
        else:
            # It stops new risk below. An exit that was never sent is settled all the same, unless the missing baseline is an
            # issue of the ledger already, as it is after the first round of a day: a proof needs a ledger without open issues.
            missing = _missing_close(engine)
        reconcile_daily(engine, unsent=unsent)
        force_keys = {row.key for row in engine.state.automatic.forced_attempts}
        owned_result = any(_owned_automatic_order(engine, row, force_keys) for row in engine.state.orders)
        _sync_results(engine, observed=True)
        unresolved = any(row.phase != 'COMPLETED' or row.order_result in UNCERTAIN for row in engine.state.automatic.evaluations)
        unresolved = unresolved or any(row.status in UNCERTAIN and row.key not in unsent for row in engine.state.automatic.forced_attempts)
        confirmed = owned_result and not unresolved and 'outcome_unknown' in engine.state.issues
        if unsent:
            # A latched loss limit forbids new risk; it neither casts doubt on this proof nor on a protective exit.
            _assert_reconciled_ledger(engine, LOSS_LIMIT_ISSUES | ({'outcome_unknown'} if confirmed else set()))
            release_unsent_exits(engine, unsent)
        if confirmed:
            engine._persist(
                'automatic_outcome_confirmed', replace(engine.state, issues=tuple(code for code in engine.state.issues if code != 'outcome_unknown'))
            )
        if missing is not None:
            raise missing
        _healthy(engine, reported)
        if any(row.status in UNCERTAIN for row in engine.state.automatic.forced_attempts):
            raise DomainError('order_result_unknown', 'a forced exit could not be proven sent or unsent')
        pause_automatic(engine, 'reconciled_waiting_resume')


def _history(engine, instrument_id, interval, buckets=()) -> dict[str, tuple[CompletedBar, ...]]:
    duration = {'1m': timedelta(minutes=1), '5m': timedelta(minutes=5)}.get(interval)
    historical = tuple(
        bar
        for bar in engine.history.get(instrument_id, ())
        if (bar.ended_at - bar.opened_at == duration if duration else bar.ended_at - bar.opened_at > timedelta(minutes=5))
    )
    converted = tuple(CompletedBar(bar.start, bar.end, bar.end, bar.open, bar.close, bar.volume) for bar in buckets)
    by_end = {bar.ended_at: bar for bar in (*historical, *converted)}
    return {instrument_id: tuple(by_end[end] for end in sorted(by_end))}


def remember_bars(engine: 'TradingEngine', bars: tuple[LiveBar, ...]) -> dict[str, tuple[LiveBar, ...]]:
    """One same-day cache; conflicting final deliveries remain unavailable.

    The display also delivers instruments no strategy can trade, such as the indices; they are not evidence here.
    """
    tradable = {spec.instrument_id for spec in engine.catalog.instruments}
    bars = tuple(bar for bar in bars if bar.instrument_id in tradable)
    cache = getattr(engine, 'automatic_minute_bars', {})
    for instrument_id in {bar.instrument_id for bar in bars}:
        current = tuple(bar for bar in cache.get(instrument_id, ()) if bar.trade_date == engine.state.trading_day)
        incoming = tuple(
            bar for bar in bars if bar.instrument_id == instrument_id and bar.trade_date == engine.state.trading_day and bar.final and not bar.incomplete
        )
        cache[instrument_id] = tuple(dict.fromkeys((*current, *incoming)))
    engine.automatic_minute_bars = cache
    return cache


def on_completed_bars(engine: 'TradingEngine', bars: tuple[LiveBar, ...]) -> None:
    """Claim once before evaluating each finalized bucket after explicit resume."""
    with engine.lock:
        _assert_simulation(engine)
        cache = remember_bars(engine, bars)
        expire_pending_submissions(engine)
        _sync_results(engine)
        if engine.state.automatic.auto_paused:
            return
        if has_awaiting_report(engine, engine.clock.now()):
            return
        from .daily_execution import scheduled_waiting

        exits_only = scheduled_waiting(engine)
        if not exits_only:
            try:
                _entry_proofs(engine)
                _assert_entry_window(engine)
                if engine.state.stopped:
                    raise DomainError('automatic_paused')
            except DomainError as error:
                pause_automatic(engine, error.code)
                return
        for record in tuple(engine.state.strategies):
            owned = tuple(
                lot
                for lot in engine.state.positions
                if lot.quantity and lot.origin == 'MANAGED' and (lot.strategy_id, lot.strategy_version) == (record.strategy_id, record.version)
            )
            if record.parameters is None or (record.state != 'ACTIVE' and not owned):
                continue
            if record.parameters.bar_interval == '1d':
                continue  # Daily decisions are saved at close, never dispatched there.
            if is_intraday_research_model(record.parameters):
                if evaluate_intraday_research_model(engine, record, owned, cache, bars, exits_only):
                    return
                continue
            entry_id = record.form.instrument_id
            if record.state == 'ACTIVE' and record.parameters.instrument_rule == 'TMF_NEAR':
                entry_id = resolve_tmf_near(engine.catalog.instruments, engine.calendar, engine.state.trading_day).instrument_id
            instruments = {lot.instrument_id for lot in owned} | ({entry_id} if record.state == 'ACTIVE' else set())
            for instrument_id in sorted(instruments & {bar.instrument_id for bar in bars}):
                spec = engine.catalog.resolve(instrument_id)
                session = calendar_for_instrument(engine.calendar, spec).day_session(engine.state.trading_day)
                interval = record.parameters.bar_interval
                buckets = complete_buckets(cache.get(instrument_id, ()), interval, session, engine.clock.now())
                history = _history(engine, instrument_id, interval, buckets)
                for bar in buckets:
                    cursor = EvaluationCursor(record.strategy_id, record.version, instrument_id, interval, bar.end)
                    automatic = claims.claim_cursor(engine.state.automatic, cursor, engine.clock.now(), bar.end + (bar.end - bar.start))
                    if automatic is None:
                        continue
                    _store(engine, 'automatic_evaluation_claimed', automatic)
                    key, code = _decision_key(cursor), ''
                    try:
                        for lot in owned:
                            if lot.instrument_id == instrument_id and not _today_program_exits(engine.state, lot.lot_id):
                                send = partial(
                                    _exit_decision,
                                    engine,
                                    lot,
                                    history,
                                    intraday_timer=False,
                                    evaluate_signal=True,
                                    as_of=bar.end,
                                    decision_key=key + ':exit:' + lot.lot_id,
                                )
                                _submit_managed_exit(engine, lot, send)
                        enters = not exits_only and not claims.entry_expired(automatic, cursor)
                        if enters and not engine.journal_nearly_full and record.state == 'ACTIVE' and instrument_id == entry_id:
                            _entry_decision(engine, record, history, decision_key=key, as_of=bar.end)
                    except DomainError as error:
                        if engine.storage_failed:
                            raise
                        code = error.code
                    result, order_id = _evaluation_result(engine, cursor)
                    result = OrderStatus.UNKNOWN if result is None and code == 'outcome_unknown' else result
                    if (
                        result is OrderStatus.SUBMITTING
                        and not code
                        and any(is_awaiting_submit(order, engine.clock.now()) for order in _cursor_orders(engine, cursor))
                    ):
                        evals = tuple(
                            replace(row, order_result=OrderStatus.SUBMITTING, order_id=order_id) if row.cursor == cursor else row
                            for row in engine.state.automatic.evaluations
                        )
                        _store(engine, 'automatic_evaluation_submitting', replace(engine.state.automatic, evaluations=evals))
                        return
                    _store(
                        engine,
                        'automatic_evaluation_completed',
                        claims.complete_evaluation(
                            engine.state.automatic,
                            cursor,
                            result,
                            order_id=order_id,
                            code=code,
                        ),
                    )
                    if (
                        result in UNCERTAIN or code and code not in ('journal_failed', 'fee_schedule_invalid')
                    ):  # the entry itself used up the space kept for exits
                        pause_automatic(engine, code or 'order_result_unknown')
                        return


def _cancel_late_entries(engine) -> None:
    """An intraday entry still working when the forced exit is due could open a position again after it was closed.

    Until a cancel is confirmed every exit of the contract is refused. So nothing is cancelled there while an intraday
    position can still be closed.
    """
    now = engine.clock.now()
    for order in engine.state.orders:
        plan = order.plan
        if plan.reduce_only or order.policy.kind is not HoldingKind.INTRADAY or order.status not in (OrderStatus.ACCEPTED, OrderStatus.PARTIALLY_FILLED):
            continue
        spec = next((row for row in engine.catalog.instruments if row.instrument_id == plan.instrument_id), None)
        automatic = any(
            (row.strategy_id, row.version) == (plan.strategy_id, plan.strategy_version) and row.parameters is not None for row in engine.state.strategies
        )
        if spec is None or not automatic:  # the account report refuses an order of an unknown contract
            continue
        try:
            window = force_exit_window(order.policy.kind, spec.market, calendar_for_instrument(engine.calendar, spec).day_session(engine.state.trading_day))
            held = any(
                lot.quantity and lot.policy.kind is HoldingKind.INTRADAY and (lot.account_ref, lot.instrument_id) == (plan.account_ref, plan.instrument_id)
                for lot in engine.state.positions
            )
            tried = engine.entry_cancels.get(order.order_id)
            if not window.due_at <= now <= window.closes_at or held and now <= window.retry_cutoff or tried is not None and now - tried < RETRY_INTERVAL:
                continue
            _cancel_exit(engine, order)
        except DomainError as error:
            if engine.storage_failed:
                raise
            pause_automatic(engine, 'entry_cancel_unknown' if error.code == 'outcome_unknown' else error.code)


def _cancel_exit(engine, order) -> None:
    if order.status not in (OrderStatus.ACCEPTED, OrderStatus.PARTIALLY_FILLED) or _needs_owner_confirmation(engine, order):
        return
    guard = getattr(engine, 'automatic_submission_guard', None)
    if not callable(guard):
        raise DomainError('capability_missing', 'current owner execution guard is required')
    now = engine.clock.now()
    if not order.plan.reduce_only:
        engine.entry_cancels[order.order_id] = now

    def persist(kind: str, proposed) -> None:
        if kind == 'cancel_pending' and order.plan.reduce_only:
            kind = exit_cancel_kind(order.order_id, now)
        engine._persist(kind, proposed)

    with guard(order.plan.account_ref, reduce_only=True):
        service = ExecutionService(engine.gateways[order.plan.account_ref], persist, engine.fence, engine.clock.now)
        service.cancel(engine.state, order.order_id)
        # Only a successful automatic cancel receipt bridges the gap to the next account read.
        engine.awaiting_exit_cancels = {*getattr(engine, 'awaiting_exit_cancels', ()), order.order_id}


def _submit_managed_exit(engine, lot, send_fn) -> None:
    before_ids = {order.order_id for order in engine.state.orders}
    try:
        send_fn()
    except DomainError:
        if engine.storage_failed:
            raise
        created = next((order for order in reversed(_today_program_exits(engine.state, lot.lot_id)) if order.order_id not in before_ids), None)
        if created is None or created.status is not OrderStatus.REJECTED:
            raise
    _record_exit_rejection_pause(engine, lot.lot_id)


def _awaiting_instrument_report(engine, lot, now) -> bool:
    return any(
        order.plan.account_ref == lot.account_ref and order.plan.instrument_id == lot.instrument_id and awaiting_report(engine, order, now)
        for order in engine.state.orders
    )


def _manage_non_forced_exit(engine, lot, record, spec) -> None:
    now = engine.clock.now()
    today_exits = _today_program_exits(engine.state, lot.lot_id)
    if _consecutive_rejected(today_exits) >= EXIT_REJECT_THRESHOLD:
        pause_automatic(engine, 'exit_rejected')
    pending = tuple(order for order in engine.state.orders if order.plan.reduce_only and order.plan.exit_lot_id == lot.lot_id and order.status in ACTIVE)
    if pending:
        if any(order.status is OrderStatus.UNKNOWN for order in pending):
            pause_automatic(engine, 'order_result_unknown')
            return
        if any(order.status in UNCERTAIN for order in pending):
            return
        if any(not is_program_exit(engine.state, order) or _is_owner_exit_order(engine.state, order) for order in pending):
            return
        session = calendar_for_instrument(engine.calendar, spec).day_session(engine.state.trading_day)
        if not session.opens_at <= now < session.closes_at:
            return
        order = pending[-1]
        cancels = _exit_cancel_history(engine)
        extra_cancels = sum(
            max(0, cancels[row.order_id][0] - (1 if row.status is OrderStatus.CANCELED else 0)) for row in today_exits if row.order_id in cancels
        )
        attempts_so_far = max(0, len(today_exits) - 1) + extra_cancels
        interval = exit_retry_interval(attempts_so_far, 0, forced=False)
        last_cancel_at = cancels[order.order_id][1] if order.order_id in cancels else None
        anchor = max(order.plan.decision_at, last_cancel_at) if last_cancel_at is not None else order.plan.decision_at
        if now - anchor < interval:
            return
        if not exit_price_worsened(order.plan.side, order.plan.limit_price, engine.quotes.get(lot.instrument_id), now):
            return
        _cancel_exit(engine, order)
        _sync_results(engine)
        return
    if _awaiting_instrument_report(engine, lot, now):
        return
    if today_exits:
        last = today_exits[-1]
        if last.status not in (OrderStatus.CANCELED, OrderStatus.REJECTED, OrderStatus.FILLED):
            return
        session = calendar_for_instrument(engine.calendar, spec).day_session(engine.state.trading_day)
        if not session.opens_at <= now < session.closes_at:
            return
        if not _exit_observation_confirmed(engine, lot, last, now):
            return
        cancels = _exit_cancel_history(engine)
        extra_cancels = sum(
            max(0, cancels[row.order_id][0] - (1 if row.status is OrderStatus.CANCELED else 0)) for row in today_exits if row.order_id in cancels
        )
        resends_today = max(0, len(today_exits) - 1) + extra_cancels
        streak = _consecutive_rejected(today_exits)
        interval = exit_retry_interval(resends_today, streak, forced=False)
        if now - last.plan.decision_at < interval:
            return
        quote = engine.quotes.get(lot.instrument_id)
        if not quote_usable(quote, now) or (quote.bid <= 0 if lot.direction is Side.BUY else quote.ask <= 0):
            return
        key = f'exit-retry:{lot.lot_id}:{engine.state.trading_day.isoformat()}:{len(today_exits) + 1}'
        _submit_managed_exit(engine, lot, lambda: engine.exit_lot(lot.lot_id, protective=True, key=key))
        return
    current_session = calendar_for_instrument(engine.calendar, spec).day_session(engine.state.trading_day)
    buckets = complete_buckets(
        getattr(engine, 'automatic_minute_bars', {}).get(lot.instrument_id, ()),
        record.parameters.bar_interval,
        current_session,
        now,
    )
    _submit_managed_exit(
        engine,
        lot,
        lambda: _exit_decision(
            engine, lot, _history(engine, lot.instrument_id, record.parameters.bar_interval, buckets), intraday_timer=False, evaluate_signal=False
        ),
    )


def _force_lot(engine, lot, window) -> None:
    now = engine.clock.now()
    pause_automatic(engine, 'intraday_force_exit')
    _record_exit_rejection_pause(engine, lot.lot_id)
    if position_overdue(window, now, lot.quantity):
        pause_automatic(engine, 'automatic_overdue_position')
        return
    if not force_exit_due(window, now):
        return
    previous = next((row for row in engine.state.automatic.forced_attempts if row.lot_id == lot.lot_id), None)
    prev_order = next((order for order in engine.state.orders if order.key == previous.key), None) if previous is not None else None
    if previous is not None and 'order_result_unknown' in engine.state.automatic.reasons:
        pre_order_failure = previous.status is OrderStatus.REJECTED and not previous.order_id and prev_order is None
        confirmed_safe = pre_order_failure or (
            previous.status not in UNCERTAIN
            and prev_order is not None
            and prev_order.status not in UNCERTAIN
            and (
                (prev_order.status is OrderStatus.REJECTED and not prev_order.broker_ref)
                or (not _needs_owner_confirmation(engine, prev_order) and _healthy_broker_order_confirmed(engine, prev_order))
            )
        )
        if not confirmed_safe:
            return
    pending = tuple(order for order in engine.state.orders if order.plan.reduce_only and order.plan.exit_lot_id == lot.lot_id and order.status in ACTIVE)
    if pending:
        if any(order.status in UNCERTAIN for order in pending):
            if any(order.status is OrderStatus.UNKNOWN for order in pending):
                pause_automatic(engine, 'order_result_unknown')
            return
        cancels = _exit_cancel_history(engine)
        cancel_times = [cancels[order.order_id][1] for order in pending if order.order_id in cancels]
        anchors = [*([] if previous is None else [previous.attempted_at]), *cancel_times]
        if anchors and not force_exit_due(window, now, max(anchors)):
            return
        for order in pending:
            _cancel_exit(engine, order)
        _sync_results(engine)
        return  # A cancel receipt is not terminal cancellation evidence.
    if _awaiting_instrument_report(engine, lot, now):
        return
    if previous is not None and previous.status is OrderStatus.UNKNOWN:
        return
    if prev_order is not None and not _exit_observation_confirmed(engine, lot, prev_order, now):
        return
    prior_exits = _today_lot_exits(engine, lot.lot_id)
    if prior_exits and prior_exits[-1].status in (OrderStatus.CANCELED, OrderStatus.REJECTED):
        last = prior_exits[-1]
        if not _exit_observation_confirmed(engine, lot, last, now):
            return
        if previous is None and last.status is OrderStatus.REJECTED and is_program_exit(engine.state, last) and now - last.plan.decision_at < RETRY_INTERVAL:
            return
    entry_filled = next((order.filled for order in engine.state.orders if order.order_id == lot.lot_id), 0)
    closed = sum(order.filled for order in engine.state.orders if order.plan.exit_lot_id == lot.lot_id)
    # The recorded fills themselves explain the position, so it is not a report that is still missing.
    automatic = claims.claim_force_attempt(engine.state.automatic, lot.lot_id, window, now, entry_filled_later=entry_filled - closed == lot.quantity)
    if automatic is None:
        return
    _store(engine, 'automatic_force_claimed', automatic)
    attempt = next(row for row in automatic.forced_attempts if row.lot_id == lot.lot_id)
    code = ''
    try:
        engine.exit_lot(lot.lot_id, protective=True, key=attempt.key)
    except DomainError as error:
        if engine.storage_failed:
            raise
        code = error.code
    order = next((order for order in engine.state.orders if order.key == attempt.key), None)
    status = order.status if order is not None else OrderStatus.UNKNOWN if code == 'outcome_unknown' else OrderStatus.REJECTED
    _store(
        engine,
        'automatic_force_result',
        claims.transition_force_attempt(
            engine.state.automatic,
            lot.lot_id,
            attempt.attempt,
            status,
            order_id=order.order_id if order is not None else '',
        ),
    )
    _record_exit_rejection_pause(engine, lot.lot_id)
    if code:
        pause_automatic(engine, code)


def pump_automatic(engine: 'TradingEngine') -> None:
    """Protect known holdings while paused; never refresh or poll a broker port."""
    with engine.lock:
        _assert_simulation(engine)
        if engine.storage_failed or engine.state.engine_closed:
            raise DomainError('capability_missing')
        expire_pending_submissions(engine)
        _sync_results(engine)
        from .daily_execution import scheduled_waiting

        observe_account_limits(engine)
        observe_research_model_limits(engine)
        waiting = scheduled_waiting(engine)
        if engine.state.stopped and not engine.state.automatic.auto_paused and not waiting:
            pause_automatic(engine, next((code for code in engine.state.issues if code != 'daily_baseline_required'), 'automatic_paused'))
        for lot in tuple(engine.state.positions):
            if not lot.quantity or lot.origin != 'MANAGED':
                continue
            record = next((row for row in engine.state.strategies if (row.strategy_id, row.version) == (lot.strategy_id, lot.strategy_version)), None)
            if record is None or record.parameters is None:
                continue
            try:
                spec = engine.catalog.resolve(lot.instrument_id)
                session = calendar_for_instrument(engine.calendar, spec).day_session(lot.holding_origin)
                window = force_exit_window(lot.policy.kind, spec.market, session)
                if window is not None and engine.clock.now() >= window.due_at:
                    _force_lot(engine, lot, window)
                else:
                    _manage_non_forced_exit(engine, lot, record, spec)
            except DomainError as error:
                if engine.storage_failed:
                    raise
                pause_automatic(engine, error.code)
        _cancel_late_entries(engine)  # after the exits: a slow cancel must not delay them
