"""Local strategy lifecycle, scheduling, valuation and distinct engine controls."""

import json
from dataclasses import replace
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from decimal import Decimal
from typing import TYPE_CHECKING

from .codec import dumps
from hashlib import sha256
from .events import poll_events, reconcile
from .execution import ExecutionService
from .research import _official_daily_inputs, research
from .research_model_execution import (
    RESEARCH_MODEL_EVIDENCE,
    assert_research_model_environment,
    is_research_model_record,
    research_model_evidence,
    research_model_evidence_materials,
)
from .state import ACTIVE
from .performance import advance_tracks, unrealized_liquidation
from .account_risk import account_net_mark, assert_account_resume, m2_account_refs, observe_account_limits
from .preflight import assert_preflight, engine_preflight_facts, record_preflight
from quantlab.trading.domain.models import Environment, HoldingKind, Market
from quantlab.trading.domain.arithmetic import decimal_operation
from quantlab.trading.domain.policies import transfer_position
from quantlab.trading.domain.validation import DomainError

if TYPE_CHECKING:
    from .engine import TradingEngine
    from .state import AppState, StrategyRecord
    from quantlab.trading.domain.strategy import CompletedBar

ZERO = Decimal('0')


def _store_research(engine: 'TradingEngine', record: 'StrategyRecord', evidence: str, result: object) -> None:
    blob = dumps(result)
    # Every later snapshot carries the evidence as an escaped string, so one large result could use up the whole reserve.
    engine.assert_journal_room(len(json.dumps(blob)) - len(json.dumps(record.research_blob)))
    engine.update_strategy(
        replace(record, state='RESEARCHED', evidence=evidence, evidence_hash=result.fingerprint, research_blob=blob), 'training_research_completed'
    )


def observed_since(engine: 'TradingEngine', spec) -> datetime:
    """Since when research may use data for this contract.

    A broker-read ``effective_at`` is only the time of the latest read, so a restart would discard the history the
    application has already seen. ``contract_history`` answers with the earliest retained read of the same terms.
    """
    history = getattr(engine, 'contract_history', None)
    first = None if history is None else history(engine.catalog.resolve(spec.instrument_id))
    return spec.effective_at if first is None else min(first.spec.effective_at, spec.effective_at)


def _since_latest_ex_date(record: 'StrategyRecord', history, days: tuple) -> tuple:
    """Official events are price ratios only, so what a position held across an ex-date earned is unknown.

    Research therefore covers the sessions from the latest ex-date on, where no position can cross one.
    A same-day policy never holds across one and keeps every session.
    """
    if not history.events or not record.policy.max_days:
        return days
    latest = max(event.ex_date for event in history.events)
    kept = tuple(day for day in days if day >= latest)
    if len(kept) < record.policy.max_days + 6:  # the coverage research() asks for
        raise DomainError('stock_history_since_ex_date_short', 'too few completed official days since the latest ex-date')
    return kept


def run_research(engine: 'TradingEngine', reference: str, bars: tuple['CompletedBar', ...]) -> None:
    record = engine.strategy(reference)
    if record.state not in ('RULE_VALID', 'RESEARCHED'):
        raise DomainError('risk_rejected', 'validate rules before research')
    engine.assert_journal_room()
    now = engine.clock.now()
    if engine.profile is None:
        raise DomainError('source_invalid_evidence', 'v2 producer profile required')
    if is_research_model_record(record):
        assert_research_model_environment(record.form.environment)
        assert_research_model_environment(engine.configuration.environment)
        spec, calendar = research_model_evidence_materials(engine, record)
        fees, profile, mxf_fee = engine.fees, engine.profile, engine.mxf_fee_per_contract
        model_source = getattr(engine, 'research_model_source', None)
        if model_source is None:
            raise DomainError('research_model_source_unavailable', 'research model data source required')
        with engine.lock.suspended():
            result = research_model_evidence(record, spec, calendar, fees, profile, model_source, now, mxf_fee_per_contract=mxf_fee)
        current = engine.strategy(reference)
        current_spec, current_calendar = research_model_evidence_materials(engine, current)
        if (
            current.form != record.form
            or current.definition != record.definition
            or current.parameters != record.parameters
            or current.state != record.state
            or current.evidence_hash != record.evidence_hash
            or current_calendar != calendar
            or engine.fees != fees
            or engine.mxf_fee_per_contract != mxf_fee
            or current_spec != spec
            or engine.profile != profile
            or engine.state.engine_closed
            or engine.storage_failed
            or getattr(engine, 'research_model_source', None) is not model_source
        ):
            raise DomainError('state_conflict', 'research inputs or lifecycle changed while computing')
        _store_research(engine, record, RESEARCH_MODEL_EVIDENCE, result)
        return
    spec = engine._strategy_spec(engine.catalog.resolve(record.form.instrument_id), record)
    since = observed_since(engine, spec)
    training = tuple(bar for bar in bars if since <= bar.opened_at and bar.available_at < now)
    calendar, fees, profile = engine._strategy_calendar(record, spec.instrument_id), engine.fees, engine.profile
    official = (
        record.form.environment is Environment.BROKER_SIMULATION
        and spec.market is Market.STOCK
        and record.parameters is not None
        and record.parameters.bar_interval == '1d'
    )
    source = getattr(engine, 'daily_signal_source', None) if official else None
    if official and source is None:
        raise DomainError('daily_signal_source_unverified', 'official daily source required; generic history is not a fallback')
    owner_provider = getattr(engine, 'automatic_owner_stamp', None) if official else None
    owner = owner_provider() if callable(owner_provider) else None
    deadline = engine.ownership_clock() + timedelta(minutes=15)
    daily_history = None
    with engine.lock.suspended():
        if official:
            from quantlab.trading.domain.daily_signal_data import OfficialDailyHistory

            days = tuple(
                session.trade_date
                for session in calendar.sessions
                if session.kind == 'DAY'
                and since <= session.opens_at
                and session.closes_at < now
                and session.trade_date < now.astimezone(ZoneInfo('Asia/Taipei')).date()
            )
            if not days:
                raise DomainError('daily_signal_not_available', 'no prior completed applicable official DAY')
            daily_history = source.history(spec.instrument_id, calendar, through=days[-1], start=days[0])
            if not isinstance(daily_history, OfficialDailyHistory) or daily_history.observed_at > engine.clock.now():
                raise DomainError('daily_signal_source_unverified', 'trusted observed official history required')
            daily_history = daily_history.trim(days[0], days[-1])
            days = _since_latest_ex_date(record, daily_history, days)
            daily_history = daily_history.trim(days[0], days[-1])
            training = daily_history.raw_completed(calendar)
        arguments = {'source_profile': profile}
        if daily_history is not None:
            arguments['daily_history'] = daily_history
        if engine.research_runner is None:
            result = research(record, spec, calendar, training, fees, **arguments)
        else:
            result = engine.research_runner.run(record, spec, calendar, training, fees, deadline=deadline, **arguments)
        if daily_history is not None:
            basis = _official_daily_inputs(record, spec, calendar, training, daily_history)
            if result.daily_basis != basis or result.dataset_id != sha256(dumps((training, basis)).encode()).hexdigest():
                raise DomainError('daily_signal_basis_mismatch', 'research result does not bind the official input snapshot')
            latest = source.history(spec.instrument_id, calendar, through=days[-1], start=days[0])
            if (
                not isinstance(latest, OfficialDailyHistory)
                or latest.observed_at > engine.clock.now()
                or not basis.compatible(latest.research_basis(days[0], days[-1]))
            ):
                raise DomainError('daily_signal_basis_mismatch', 'official history changed while research was computing')
    current = engine.strategy(reference)
    if (
        current.form != record.form
        or current.definition != record.definition
        or current.parameters != record.parameters
        or current.state != record.state
        or current.evidence_hash != record.evidence_hash
        or engine._strategy_calendar(current, spec.instrument_id) != calendar
        or engine.fees != fees
        or engine._strategy_spec(engine.catalog.resolve(spec.instrument_id), current) != spec
        or engine.profile != profile
        or engine.state.engine_closed
        or engine.storage_failed
        or official
        and (
            getattr(engine, 'daily_signal_source', None) is not source
            or getattr(engine, 'automatic_owner_stamp', None) != owner_provider
            or callable(owner_provider)
            and owner_provider() != owner
        )
    ):
        raise DomainError('state_conflict', 'research inputs or lifecycle changed while computing')
    _store_research(engine, record, 'OFFICIAL_DAILY_TRAINING' if official else 'LOCAL_SYNTHETIC_TRAINING', result)
    if not hasattr(engine, 'research_stop_counts'):
        engine.research_stop_counts = {}
    engine.research_stop_counts[record.strategy_id, record.version, result.fingerprint] = result.stop_count


def cancel_entries(engine: 'TradingEngine') -> None:
    engine.assert_execution_allowed()
    failures = []
    for order in tuple(engine.state.orders):
        if order.status in ACTIVE and not order.plan.reduce_only:
            service = ExecutionService(engine.gateways[order.plan.account_ref], engine._persist, engine.fence, engine.clock.now)
            try:
                service.cancel(engine.state, order.order_id)
            except DomainError as exc:
                failures.append(exc.code)
    if engine.simulation:
        engine.simulation.persist_remote()
    if not engine.state.manual_books:
        poll_events(engine)
    if failures:
        engine._persist(
            'entry_cancel_requires_attention',
            replace(engine.state, stopped=True, reconciled=False, issues=tuple(sorted(set((*engine.state.issues, *failures))))),
        )


def resume(engine: 'TradingEngine') -> None:
    if engine.state.manual_books:
        raise DomainError('manual_confirmation_required', 'manual books require scoped explicit resume')
    if not engine.state.reconciled or engine.state.issues or engine.storage_failed or engine.state.engine_closed:
        raise DomainError('reconciliation_required', 'engine requires reconciled healthy state')
    if engine.state.trading_day in engine.state.daily_locks:
        raise DomainError('risk_rejected', 'daily loss stop cannot be cleared today')
    if any(job.status != 'APPLIED' for job in engine.state.corporate_actions) or any(job.status == 'FROZEN' for job in engine.state.rolls):
        raise DomainError('reconciliation_required', 'durable lifecycle work remains unresolved')
    assert_account_resume(engine)
    for account_ref in sorted(m2_account_refs(engine)):
        assert_preflight(engine, account_ref)
    engine.fence()
    engine._persist('entries_resumed_explicitly', replace(engine.state, stopped=False))


def transfer(engine: 'TradingEngine', lot_id: str, destination: str) -> None:
    lot = next((p for p in engine.state.positions if p.lot_id == lot_id and p.quantity), None)
    strategy = engine.strategy(destination)
    if strategy.state not in ('ACTIVE', 'RESEARCHED') or not strategy.evidence_hash:
        raise DomainError('risk_rejected', 'validated destination version required')
    if lot is None or strategy.form.account_ref != lot.account_ref or strategy.form.instrument_id != lot.instrument_id:
        raise DomainError('state_conflict', 'transfer scope mismatch')
    pending = sum(o.status in ACTIVE and o.plan.instrument_id == lot.instrument_id for o in engine.state.orders)
    moved = transfer_position(lot, strategy.strategy_id, strategy.version, strategy.policy, reconciled=engine.state.reconciled, pending_orders=pending)
    proposed = replace(engine.state, positions=tuple(moved if p.lot_id == lot_id else p for p in engine.state.positions))
    tracks = advance_tracks(engine, proposed_state=proposed)
    engine._persist('position_transferred_explicitly', replace(proposed, performance_tracks=tracks))


@decimal_operation
def total_mark(engine: 'TradingEngine') -> Decimal:
    result = engine.state.realized_pnl
    for lot in engine.state.positions:
        if not lot.quantity:
            continue
        result += unrealized_liquidation(engine, lot)
    return result


@decimal_operation
def _risk_mark(engine: 'TradingEngine') -> 'tuple[AppState, bool] | None':
    if engine.configuration.environment is not Environment.LOCAL and engine.state.daily_baseline_required:
        return None  # No invented new-day zero/baseline; protection remains independent.
    pnl = total_mark(engine) - engine.state.daily_baseline_pnl
    settings = engine.state.settings
    hit = -pnl >= Decimal('100000') * settings.daily_loss_fraction
    locks = engine.state.daily_locks
    if hit and engine.state.trading_day not in locks:
        locks = (*locks, engine.state.trading_day)
    tracks = advance_tracks(engine)
    proposed = replace(engine.state, daily_pnl=pnl, daily_locks=locks, stopped=engine.state.stopped or hit, performance_tracks=tracks)
    return proposed, hit


def observe_risk(engine: 'TradingEngine') -> None:
    """Record the same valuation/stop without issuing any execution command."""
    prepared = _risk_mark(engine)
    if prepared is not None:
        proposed, _hit = prepared
        if proposed != engine.state:
            engine._persist('portfolio_observed_read_only', proposed)


@decimal_operation
def mark_risk(engine: 'TradingEngine') -> None:
    observe_account_limits(engine)
    prepared = _risk_mark(engine)
    if prepared is None:
        return
    proposed, hit = prepared
    engine._persist('portfolio_marked', proposed)
    if hit:
        try:
            cancel_entries(engine)
        except DomainError:
            # A bad unrelated report cannot suppress a legal known-lot exit.
            # Storage/ownership failures remain authoritative in submit/fence.
            pass
        # Protective exits are attempted independently; illegal stock exits stay
        # visible rather than inventing an intraday qualification or fill.
        for lot in tuple(engine.state.positions):
            if lot.quantity:
                try:
                    engine.exit_lot(lot.lot_id, protective=True)
                except DomainError as exc:
                    if engine.storage_failed:
                        raise
                    engine._persist(
                        'protective_exit_requires_attention', replace(engine.state, stopped=True, issues=tuple(sorted(set((*engine.state.issues, exc.code)))))
                    )


@decimal_operation
def fill_local_pending(engine: 'TradingEngine') -> None:
    if engine.simulation is None or engine.state.environment is not Environment.LOCAL:
        raise DomainError('capability_missing', 'local-only simulation control')
    for order in tuple(engine.state.orders):
        if order.status.value not in ('ACCEPTED', 'PARTIALLY_FILLED'):
            continue
        remaining = order.plan.quantity - order.filled
        if not remaining:
            continue
        spec = engine.catalog.resolve(order.plan.instrument_id)
        # All current plans are limit orders. Spread/slippage is represented in
        # the decision quote and cost reserve, never a fill beyond its limit.
        price = order.plan.limit_price
        average = (order.average_price * order.filled + price * remaining) / order.plan.quantity
        fee = engine.fees.incremental_transaction(
            spec, order.plan.side, average, order.plan.quantity, order.costs, mxf_fee_per_contract=engine.mxf_fee_per_contract
        )
        engine.fence()
        engine.simulation.fill(order.plan.account_ref, order.order_id, remaining, price, fee)
        engine.simulation.persist_remote()
    poll_events(engine)


def step(engine: 'TradingEngine', history: dict[str, tuple['CompletedBar', ...]]) -> None:
    if engine.state.environment is not Environment.LOCAL or engine.simulation is None or engine.state.engine_closed:
        raise DomainError('capability_missing', 'only running local simulation can advance')
    next_day = engine.calendar.advance(engine.state.trading_day, 1)
    baseline = total_mark(engine)
    from quantlab.trading.domain.risk import AccountDailyBaseline

    accounts = m2_account_refs(engine)
    account_baselines = (
        *tuple(row for row in engine.state.account_daily_baselines if row.account_ref not in accounts),
        *(AccountDailyBaseline(account, next_day, account_net_mark(engine, account), 'LOCAL_DAY_ADVANCE') for account in sorted(accounts)),
    )
    tracks = tuple(replace(track, daily_baseline=track.equity, trade_date=next_day) for track in advance_tracks(engine))
    now = engine.calendar.day_session(next_day).opens_at + timedelta(minutes=5)
    engine.simulation.advance(next_day, now)
    engine._persist(
        'trading_day_advanced',
        replace(
            engine.state,
            trading_day=next_day,
            daily_baseline_pnl=baseline,
            daily_pnl=ZERO,
            performance_tracks=tracks,
            account_daily_baselines=account_baselines,
        ),
    )
    # Simulation composition updates quote state through the regular quote port.
    for instrument, bars in history.items():
        current = next((b for b in bars if b.opened_at.date() == next_day), None)
        if current:
            spec = engine.catalog.resolve(instrument)
            from quantlab.trading.domain.models import Quote

            engine.quote(Quote(instrument, current.open, spec.shift_ticks(current.open, 1), current.open, now, now, next_day, sequence=engine.quote_count + 1))
    reconcile(engine)
    for account_ref in sorted(accounts):
        record_preflight(engine, account_ref, engine_preflight_facts(engine, account_ref))
    # Reconciliation keeps new risk stopped until explicitly resumed. A normal
    # local day step retains an already-authorized RUNNING decision across days.
    # The caller remembers that intent, while restart always remains stopped.


def execute_day(engine: 'TradingEngine', history: dict[str, tuple['CompletedBar', ...]], *, allow_entries: bool) -> None:
    from .coordinator import run_cycle
    from .lifecycle import run_lifecycle

    if engine.state.environment is not Environment.LOCAL or engine.simulation is None:
        raise DomainError('capability_missing', 'explicit day-end composition is local-only')
    run_lifecycle(engine)
    fill_local_pending(engine)
    run_lifecycle(engine)
    fill_local_pending(engine)
    run_lifecycle(engine)
    run_cycle(engine, history, allow_entries=allow_entries)
    fill_local_pending(engine)
    # This action represents a complete simulated day, unlike a broker tick.
    # It explicitly reaches the local intraday end boundary without changing
    # the injected clock or pretending broker orders filled synchronously.
    for lot in tuple(engine.state.positions):
        if lot.quantity and lot.policy.kind is HoldingKind.INTRADAY:
            engine.exit_lot(lot.lot_id, protective=True)
    fill_local_pending(engine)
    mark_risk(engine)
