"""The owner's preparation of today's automatic trading, its confirmation, and the owner's removal of a false state_conflict.

Preparing reconciles and looks; it permits nothing. Confirming proves everything again and only then releases the loss locks
of earlier days and resumes. Every function runs under the engine writer lock of its caller.
"""

from collections.abc import Callable
from dataclasses import dataclass, replace
from functools import partial
from hashlib import sha256
from typing import TYPE_CHECKING

from . import automatic
from .account_risk import LOSS_LOCKS, loss_lock_age
from .automatic_state import ForcedAttempt
from .codec import dumps, loads
from .daily_resolution import _broker_match, _broker_shows_no_exit, _lists_every_order_since, _never_journaled
from .preflight import PreflightFacts, build_preflight, record_preflight
from .preparation_contracts import PreparationConfirm, PreparationItem, PreparationView, StuckExitView
from .sessions import resolve_session
from .state import AppState
from quantlab.trading.domain.automatic_calendar import TAIPEI, automatic_day_calendar
from quantlab.trading.domain.daily_signal_data import OfficialDailyHistory
from quantlab.trading.domain.models import Environment, Market, OrderStatus, Side
from quantlab.trading.domain.strategy import is_index_future_contract, is_research_model_parameters
from quantlab.trading.domain.validation import DomainError

if TYPE_CHECKING:
    from .engine import TradingEngine

CONFLICT = 'state_conflict'
EXIT_CLAIMS = ('CLAIMED', 'UNKNOWN')
NAMED_ISSUES = {CONFLICT: 'state_conflict_latched', 'daily_close_unverified': 'close_withdrawn'}  # here with their own remedy
OUTDATED = ('strategy_evidence_stale', 'daily_signal_basis_mismatch')  # only new research helps; other reasons may pass later
ACCEPTED = ('PASS', 'WARN')  # the states that leave the confirmation open


@dataclass(frozen=True)
class OwnerFacts:
    """What the runtime reads from its caches about the authenticated owner. Nothing here queries the broker."""

    stamp: str
    code: str  # why the owner is not available
    preflight: tuple[tuple[str, PreflightFacts], ...]
    settings_error: str = ''
    # What was read of the official daily history ahead of the locks, by (strategy_id, version): the verified history, or
    # the code of why there is none. Every minute bar written meanwhile empties the cache that an entry reads from.
    read_ahead: tuple[tuple[tuple[str, int], 'OfficialDailyHistory | str'], ...] = ()


def _code_of(check: Callable[[], object]) -> str:
    try:
        check()
    except DomainError as error:
        return error.code
    return ''


def _item(key: str, code: str, account_ref: str = '') -> PreparationItem:
    return PreparationItem(key, 'FAIL' if code else 'PASS', code, account_ref)


def _exit_claims(engine: 'TradingEngine') -> dict[str, object]:
    state = engine.state.automatic
    claims = {row.key: row for row in state.forced_attempts if row.status in automatic.UNCERTAIN}
    claims.update({row.key: row for row in state.daily.intents if row.action == 'EXIT' and row.phase in EXIT_CLAIMS})
    return claims


def _unresolved(engine: 'TradingEngine') -> bool:
    state = engine.state
    return (
        any(order.status in automatic.UNCERTAIN for order in state.orders)
        or any(not request.outcome_known for request in state.manual_requests)
        or any(row.phase != 'COMPLETED' or row.order_result in automatic.UNCERTAIN for row in state.automatic.evaluations)
        or any(row.status in automatic.UNCERTAIN for row in state.automatic.forced_attempts)
        or any(row.phase in EXIT_CLAIMS for row in state.automatic.daily.intents)
    )


def _broker_evidence(engine: 'TradingEngine', claim, lot) -> str:
    observation = engine.manual_observations.get(lot.account_ref) if lot is not None else None
    if observation is None or not 0 <= (engine.clock.now() - observation.as_of).total_seconds() <= 30:
        return 'exit_broker_unverified'
    known = next((row.order_id for row in engine.state.orders if row.key == claim.key), '')
    side = Side.SELL if lot.direction is Side.BUY else Side.BUY
    if any(row.local_order_id == known if known else _broker_match(engine, lot.instrument_id, side, row) for row in observation.orders):
        return 'exit_broker_order_found'
    if not _broker_shows_no_exit(engine, lot):
        return 'exit_broker_position_differs'
    if isinstance(claim, ForcedAttempt):
        covered = any(row.local_order_id == lot.lot_id for row in observation.orders)
    else:
        covered = claim.not_before <= observation.as_of < claim.deadline and _lists_every_order_since(engine, observation, claim.not_before)
    return 'exit_broker_no_order' if covered else 'exit_broker_history_missing'


def _stuck_view(engine: 'TradingEngine', key: str, claim, ledger: str, broker: str, *, settled: bool = False) -> StuckExitView:
    lot = next((row for row in engine.state.positions if row.lot_id == claim.lot_id), None)
    day = claim.attempted_at.astimezone(TAIPEI).date() if isinstance(claim, ForcedAttempt) else claim.target_trade_date
    return StuckExitView(key, lot.instrument_id if lot is not None else '', day, ledger, broker or _broker_evidence(engine, claim, lot), settled)


def _stuck_exits(engine: 'TradingEngine', before: dict[str, object], absent: frozenset[str]) -> tuple[StuckExitView, ...]:
    """Claims that are still open, and those the reconciliation has just proven never sent. absent: without an order in the whole ledger."""
    now = _exit_claims(engine)
    ordered = {row.key for row in engine.state.orders}
    ledger = {key: 'exit_order_recorded' if key in ordered else 'exit_never_journaled' if key in absent else 'exit_ledger_unverified' for key in now}
    rows = [_stuck_view(engine, key, row, ledger[key], '') for key, row in now.items()]
    state = engine.state.automatic
    unsent = {row.key for row in state.forced_attempts if row.status is OrderStatus.REJECTED and not row.order_id}
    unsent |= {row.key for row in state.daily.intents if row.phase == 'KNOWN_NO_ORDER' and not row.order_id}
    rows.extend(
        _stuck_view(engine, key, row, 'exit_never_journaled', 'exit_broker_no_order', settled=True)
        for key, row in before.items()
        if key not in now and key in unsent
    )
    return tuple(rows)


def _permission(engine: 'TradingEngine', view, row):
    """The permission is proven by a test order. That one needs the connection and the account first, and room for its risk."""
    if row.key != 'permission':
        return row
    if any(other.state != 'PASS' for other in view.checks if other.key == 'account'):  # never ready without the connection
        return replace(row, code='preflight_permission_waiting')
    return replace(row, code='preflight_permission_position') if any(lot.quantity for lot in engine.state.positions) else row


def _preflight_items(engine: 'TradingEngine', owner: OwnerFacts, reconcile_code: str) -> list[PreparationItem]:
    """The worst answer of any account for each check. ca is not needed for simulated orders."""
    day, now = engine.state.trading_day, engine.clock.now()
    views = tuple(build_preflight(reference, day, now, engine.configuration.environment, facts) for reference, facts in owner.preflight)
    # An owner that changed or left is a matter of the connection for the reader, not a conflict of commands.
    absent = 'preflight_connection' if owner.code == 'state_conflict' or not views and not owner.code else owner.code
    extra = {'connection': absent, 'reconciliation': reconcile_code}
    result = []
    for key in ('connection', 'account', 'permission', 'market', 'service', 'reconciliation'):
        failed = [(view.account_ref, _permission(engine, view, row)) for view in views for row in view.checks if row.key == key and row.state != 'PASS']
        account, worst = next((pair for pair in failed if pair[1].state == 'FAIL'), failed[0] if failed else ('', None))
        code = extra.get(key, '')
        if worst is not None and not (key == 'reconciliation' and code):
            result.append(PreparationItem(key, worst.state, worst.code, account if len(views) > 1 else ''))
        elif views or key in extra:
            result.append(_item(key, code))
        else:
            result.append(PreparationItem(key, 'UNKNOWN', 'preflight_permission_waiting' if key == 'permission' else 'preflight_' + key))
    return result


def _loss_code(engine: 'TradingEngine') -> str:
    state = engine.state
    ages = {code: loss_lock_age(state, code) for code in LOSS_LOCKS}
    for code, age in ages.items():
        if age == 'CURRENT':
            return code
    if state.trading_day in state.daily_locks:
        return 'account_daily_loss_limit'
    return 'loss_lock_undated' if 'UNDATED' in ages.values() else ''


def _holds_typed_lot(engine: 'TradingEngine') -> bool:
    typed = {(row.strategy_id, row.version) for row in engine.state.strategies if row.parameters is not None}
    return any(lot.quantity and lot.origin == 'MANAGED' and (lot.strategy_id, lot.strategy_version) in typed for lot in engine.state.positions)


def _strategy_code(engine: 'TradingEngine') -> str:
    active = any(row.parameters is not None and row.state == 'ACTIVE' for row in engine.state.strategies)
    return '' if active or _holds_typed_lot(engine) else 'preparation_no_strategy'


def _evidence_items(engine: 'TradingEngine', owner: OwnerFacts) -> list[PreparationItem]:
    """The check that an entry makes, ahead of it, for every strategy that may enter.

    A held lot keeps the confirmation open, because its exit by signal needs a resumed run: the owner is warned instead.
    """
    active = tuple(row for row in engine.state.strategies if row.parameters is not None and row.state == 'ACTIVE')
    held, ahead, rows = _holds_typed_lot(engine), dict(owner.read_ahead), []
    for record in active:
        read = ahead.get((record.strategy_id, record.version))
        history = read if isinstance(read, OfficialDailyHistory) else None
        code = _code_of(partial(engine._assert_strategy_evidence, record, history=history))
        if not code:
            continue
        if code == 'daily_signal_not_available' and isinstance(read, str):
            code = read
        state = 'WARN' if held else 'FAIL' if code in OUTDATED else 'UNKNOWN'
        rows.append(PreparationItem('evidence', state, code, subject=f'{record.form.name} v{record.version}'))
    return rows or [_item('evidence', '') for _ in active[:1]]


def _manual_stop(engine: 'TradingEngine') -> PreparationItem:
    """What the owner stopped by hand stays stopped. A run on daily bars would end tonight on it, although it resumed today."""
    state = engine.state
    daily = any(row.parameters is not None and row.parameters.bar_interval == '1d' for row in state.strategies)
    halted = tuple(row for row in state.manual_books if row.halted) if daily else ()
    if not halted and not state.manual_stopped:
        return _item('manual', '')
    # The resume of a book is refused while it holds a position. A daily run needs every halted book back, any other one of them.
    held = {lot.strategy_id for lot in state.positions if lot.quantity}
    stuck = tuple(row for row in halted or state.manual_books if row.book_id in held)
    if stuck and (halted or len(stuck) == len(state.manual_books)):
        book, code = stuck[0], 'manual_stop_position'
    else:
        book, code = halted[0] if halted else None, 'manual_stop_active' if state.manual_stopped else 'manual_book_halted'
    return _item('manual', code, book.account_ref if book is not None and len(state.manual_books) > 1 else '')


def earlier_locks(engine: 'TradingEngine') -> tuple[str, ...]:
    return tuple(code for code in sorted(LOSS_LOCKS) if loss_lock_age(engine.state, code) == 'EARLIER')


def _close_gap(engine: 'TradingEngine') -> str:
    """Why yesterday's close cannot be the baseline of today, for the reader. The rules of the evidence are not judged here."""
    state = engine.state
    if 'daily_close_unverified' in state.issues:
        return NAMED_ISSUES['daily_close_unverified']
    books = {row.account_ref for row in state.manual_books}
    if not set(engine.gateways) <= books:
        return 'close_needs_every_book'
    specs = tuple(row for row in engine.catalog.instruments if row.market is Market.STOCK or is_index_future_contract(row))
    try:
        days = automatic_day_calendar(engine.calendar, specs).days
    except DomainError:
        return 'account_daily_baseline_required'
    former = [day for day in days if day < state.trading_day][-1:]
    sealed = {row.account_ref for row in state.daily_account_closes if [row.trade_date] == former and not row.invalidated}
    if set(engine.gateways) <= sealed:
        return 'close_calendar_changed'
    models = {(row.strategy_id, row.version) for row in state.strategies if is_research_model_parameters(row.parameters)}
    held = any(
        lot.quantity and lot.account_ref not in sealed and lot.entry_trade_date < state.trading_day and (lot.strategy_id, lot.strategy_version) not in models
        for lot in state.positions
    )
    return 'close_missing_position' if held else 'close_missing'


def _items(engine: 'TradingEngine', owner: OwnerFacts, reconcile_code: str) -> tuple[PreparationItem, ...]:
    from .rollover_witness import rollover_accepted_for_day

    state = engine.state
    pending = bool(getattr(engine, 'rollover_pending', False))
    preflight_reconcile = '' if pending and reconcile_code == 'daily_close_unverified' else reconcile_code
    items = [] if state.automatic.auto_paused else [_item('automatic', 'preparation_already_running')]
    items += _preflight_items(engine, owner, preflight_reconcile)
    if owner.settings_error:
        items.append(_item('settings', owner.settings_error))
    blocked = any((reference, state.trading_day) in state.preflight_blocks for reference in engine.gateways)
    baseline = _code_of(lambda: automatic.assert_resume_proofs(engine))
    if baseline == 'close_rollover_checking':
        shown = 'close_rollover_checking'
        baseline_item = PreparationItem('baseline', 'UNKNOWN', 'close_rollover_checking')
    elif baseline:
        shown = _close_gap(engine) if baseline in ('account_daily_baseline_required', 'manual_book_not_enabled') else baseline
        baseline_item = _item('baseline', shown)
    elif rollover_accepted_for_day(engine):
        shown = 'close_rollover_accepted'
        baseline_item = PreparationItem('baseline', 'PASS', 'close_rollover_accepted')
    else:
        shown = ''
        baseline_item = _item('baseline', '')
    items += [
        _item('today', 'preflight_blocked' if blocked else ''),
        _item('orders', 'order_result_unknown' if _unresolved(engine) else ''),
        _item('loss', _loss_code(engine)),
        baseline_item,
        _item('strategy', _strategy_code(engine)),
        *_evidence_items(engine, owner),
        _manual_stop(engine),
    ]
    suppressed = {'daily_baseline_required', baseline} | ({'account_daily_baseline_required'} if baseline == 'close_rollover_checking' else set())
    left = set(state.issues) - set(LOSS_LOCKS) - suppressed
    items += [_item('state', NAMED_ISSUES.get(code, code)) for code in sorted(left) if NAMED_ISSUES.get(code, code) != shown]
    return tuple(items)


def _digest(value: object) -> str:
    return sha256(dumps(value).encode()).hexdigest()


def _facts_digest(engine: 'TradingEngine', owner: OwnerFacts, items: tuple[PreparationItem, ...]) -> str:
    """Everything the owner's decision rests on, without times that change every second."""
    state = engine.state
    return _digest(
        (
            state.trading_day,
            owner.stamp,
            tuple(engine.gateways),
            tuple((row.key, row.state, row.code, row.account_ref, row.subject) for row in items),
            state.issues,
            state.account_daily_locks,
            state.automatic.research_model_daily_locks,
            state.manual_stopped,
            state.automatic.reasons,
            tuple((row.strategy_id, row.version, row.state, row.evidence_hash) for row in state.strategies),
            tuple((row.lot_id, row.quantity) for row in state.positions),
            tuple((row.order_id, row.status.value, row.filled) for row in state.orders),
            tuple((row.key, row.status.value) for row in state.automatic.forced_attempts),
            tuple((row.key, row.phase) for row in state.automatic.daily.intents),
        )
    )


def _acted(state: AppState) -> bool:
    """Any sign that this ledger ever had an order, a position, a virtual book, or something that leads to one."""
    claims = state.automatic
    return bool(
        state.orders
        or state.positions
        or state.manual_books
        or state.manual_requests
        or state.manual_receivables
        or state.manual_acquisitions
        or state.corporate_actions
        or state.rolls
        or state.protection_stops
        or state.reconciliation
        or state.event_ids
        or state.event_hashes
        or state.last_remote_sequence
        or any(row.sequence for row in state.cursors)
        or state.realized_pnl
        or state.costs
        or state.daily_locks
        or state.account_daily_locks
        or claims.resumed_at is not None
        or claims.evaluations
        or claims.forced_attempts
        or claims.intraday_decisions
        or claims.intraday_afternoon_days
        or claims.research_model_daily_locks
        or claims.daily.intents
        or claims.daily.authorized_run
    )


def _never_acted(engine: 'TradingEngine') -> str:
    """'' only when every single event of the verified ledger shows that nothing ever happened in it."""
    if _acted(engine.state):
        return 'state_conflict_has_history'
    sequence, last = 0, None
    for event in engine.journal.replay():
        sequence += 1
        last = loads(event.payload)
        if event.sequence != sequence or not isinstance(last, AppState) or last.version != sequence or last.environment is not Environment.BROKER_SIMULATION:
            return 'state_conflict_unproven'
        if _acted(last):
            return 'state_conflict_has_history'
    return '' if last == engine.state else 'state_conflict_unproven'


def assess_conflict(engine: 'TradingEngine') -> tuple[str, str]:
    """NONE, CLEARABLE or BLOCKED, and the reason. Reads only."""
    if CONFLICT not in engine.state.issues:
        return 'NONE', ''
    try:
        if resolve_session(engine.calendar, engine.clock.now(), night_enabled=engine.state.settings.night_enabled).trade_date < engine.state.trading_day:
            return 'BLOCKED', 'state_conflict_day_ahead'  # the ledger is still ahead of the calendar: it would be flagged again
        reason = _never_acted(engine)
    except DomainError:
        reason = 'state_conflict_unproven'
    return ('BLOCKED', reason) if reason else ('CLEARABLE', 'state_conflict_latched')


def survey(
    engine: 'TradingEngine',
    owner: OwnerFacts,
    *,
    reconcile_code: str = '',
    before: dict[str, object] | None = None,
    absent: frozenset[str] = frozenset(),
) -> PreparationView:
    """before holds the exit claims from ahead of the reconciliation; without it the evidence about them is not collected."""
    items = _items(engine, owner, reconcile_code)
    conflict, reason = assess_conflict(engine)
    return PreparationView(
        engine.state.account_ref,
        engine.state.trading_day,
        engine.clock.now(),
        all(row.state in ACCEPTED for row in items),
        items,
        earlier_locks(engine),
        () if before is None else _stuck_exits(engine, before, absent),
        conflict,
        reason,
        _facts_digest(engine, owner, items) + '.' + _digest((engine.state.trading_day, conflict, reason)),
    )


def _reconcile(engine: 'TradingEngine', history: Callable[[], tuple] | None = None) -> None:
    """The ordinary reconciliation. What the survey reports by itself does not hide whether the accounts agree."""
    automatic.reconcile_automatic(engine, reported=frozenset((*LOSS_LOCKS, CONFLICT, 'account_daily_baseline_required')), history=history)


def _read_once(engine: 'TradingEngine') -> Callable[[], tuple]:
    """A long ledger takes seconds to verify while the writer is held; the proof and its display share one reading.

    It is read again only when events were appended in between. The engine keeps its own ledger all the while: the heartbeat
    of another thread recognizes it by its identity and would take a fault of any other object for one of the control records.
    """
    events = ()

    def read():
        nonlocal events
        if len(events) != engine.state.version:
            events = engine.journal.replay()
        return events

    return read


def prepare(engine: 'TradingEngine', read: Callable[[], OwnerFacts]) -> PreparationView:
    before, code, history = _exit_claims(engine), '', _read_once(engine)
    # Read before the reconciliation: it sends nothing, so a claim that is still open after it has the same history.
    absent = _never_journaled(engine, frozenset(before), history) if before else frozenset()
    if engine.state.automatic.auto_paused:  # looking must not stop a run that is going on, and reconciling pauses it
        code = _code_of(lambda: _reconcile(engine, history))
    if engine.storage_failed:
        raise DomainError('journal_failed')
    return survey(engine, read(), reconcile_code=code, before=before, absent=absent)


def _assert_ready(view: PreparationView, token: str) -> None:
    failed = next((row for row in view.items if row.state not in ACCEPTED), None)
    if failed is not None:
        raise DomainError(failed.code)
    if view.token.partition('.')[0] != token.partition('.')[0]:
        raise DomainError('preparation_changed')


def _assert_confirmed(form: PreparationConfirm | None) -> PreparationConfirm:
    if not isinstance(form, PreparationConfirm) or form.confirmed is not True:
        raise DomainError('preparation_confirmation_required')
    return form


def _release_earlier_locks(engine: 'TradingEngine') -> None:
    """The dated records stay. Trading stays stopped until the resume that follows has passed all of its own checks."""
    codes = earlier_locks(engine)
    if codes:
        issues = tuple(code for code in engine.state.issues if code not in codes)
        engine._persist('earlier_loss_locks_released', replace(engine.state, issues=issues, stopped=True))


def confirm(engine: 'TradingEngine', form: PreparationConfirm | None, read: Callable[[], OwnerFacts]) -> None:
    form = _assert_confirmed(form)
    _assert_ready(survey(engine, read()), form.token)
    _reconcile(engine)
    owner = read()
    _assert_ready(survey(engine, owner), form.token)
    _release_earlier_locks(engine)
    recorded = {row.account_ref for row in engine.state.preflight if row.trade_date == engine.state.trading_day}
    for reference, facts in owner.preflight:
        if reference not in recorded:
            record_preflight(engine, reference, facts)  # the very facts that have just passed: a failing record would lock the day
    automatic.resume_automatic(engine)


def clear_conflict(engine: 'TradingEngine', form: PreparationConfirm | None, back_up: Callable[[], str]) -> str:
    """One event, one code less, and only after a verified copy of the ledger exists. Returns the name of the copy."""
    form = _assert_confirmed(form)
    if engine.storage_failed:
        raise DomainError('journal_failed')
    engine.assert_execution_allowed()
    conflict, reason = assess_conflict(engine)
    if conflict != 'CLEARABLE':
        raise DomainError(reason or 'preparation_changed')
    if form.token.partition('.')[2] != _digest((engine.state.trading_day, conflict, reason)):
        raise DomainError('preparation_changed')
    copy = back_up()
    engine._persist('state_conflict_cleared_by_owner', replace(engine.state, issues=tuple(code for code in engine.state.issues if code != CONFLICT)))
    return copy
