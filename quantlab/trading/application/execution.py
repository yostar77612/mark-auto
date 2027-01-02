"""Single execution authority: revalidate, reserve, journal, submit, reconcile."""

from dataclasses import replace
from datetime import datetime
from decimal import Decimal
from hashlib import sha256
from typing import Callable
from uuid import uuid4

from .automatic_capacity import latest_protective_observation
from .codec import dumps
from .exit_history import forced_exit_receipt_kind
from .state import ACTIVE, AppState, LocalOrder, replace_order
from quantlab.trading.domain.auto_cycle import awaiting_submit_report
from quantlab.trading.domain.models import Environment, OrderPlan, OrderStatus, Reservation
from quantlab.trading.domain.validation import DomainError
from quantlab.trading.domain.execution_policy import orders_enabled
from quantlab.trading.ports.contracts import OrderEvent
from quantlab.trading.ports.interfaces import ExecutionPort


def _is_owner_submitted(state, order) -> bool:
    return any(
        req.operation == 'SUBMIT' and (req.order_id == order.order_id or (not req.order_id and req.request_id == order.key)) for req in state.manual_requests
    )


def is_program_exit(state: AppState, order: LocalOrder) -> bool:
    """Only the lot-specific keys issued by exit_lot and its automatic callers qualify."""
    plan = order.plan
    lot = plan.exit_lot_id
    if not plan.reduce_only or not lot or _is_owner_submitted(state, order):
        return False
    key = order.key
    return (key.startswith('auto:') and key.endswith(f':exit:{lot}')) or key.startswith((f'exit:{lot}:', f'forced-exit:{lot}:', f'exit-retry:{lot}:'))


class ExecutionService:
    """Callbacks are internal composition; the public boundary remains typed."""

    def __init__(
        self,
        broker: ExecutionPort,
        persist: Callable[[str, AppState], None],
        fence: Callable[[], None],
        clock: Callable[[], datetime],
        after_remote: Callable[[], None] = lambda: None,
    ):
        self.broker, self.persist, self.fence, self.clock = broker, persist, fence, clock
        self.after_remote = after_remote

    def commit(
        self, state: AppState, plan: OrderPlan, policy, reservation: Reservation, key: str, validate: Callable[[], None], *, request_hash: str | None = None
    ) -> str:
        if not orders_enabled(state.environment) or not orders_enabled(plan.environment):
            raise DomainError('production_orders_disabled')
        if plan.environment is not state.environment:
            raise DomainError('capability_missing', 'execution state/environment mismatch')
        request_hash = request_hash or sha256(dumps(plan).encode()).hexdigest()
        for prior in state.orders:
            if prior.key == key:
                if prior.request_hash != request_hash:
                    raise DomainError('state_conflict', 'idempotency key reused with changed command')
                return prior.order_id
        if plan.state_version != state.version or self.clock() >= plan.deadline:
            raise DomainError('state_conflict', 'expired or stale order plan')
        if not plan.reduce_only and (state.stopped or not state.reconciled or state.engine_closed or state.trading_day in state.daily_locks):
            raise DomainError('risk_rejected', 'new entries are stopped or not reconciled')
        validate()
        order_id = uuid4().hex
        order = LocalOrder(order_id, key, request_hash, plan, policy, replace(reservation, reservation_id=order_id), OrderStatus.SUBMITTING)
        proposed = replace(state, orders=(*state.orders, order))
        self.persist('order_submitting', proposed)
        # A durable intent and live ownership must exist before ANY adapter call.
        self.fence()
        try:
            receipt = self.broker.submit(plan, order_id)
        except DomainError as error:
            if error.code != 'outcome_unknown':
                # The port contract: a DomainError means the SDK was never invoked, so nothing was sent.
                refused = replace(
                    order,
                    status=OrderStatus.REJECTED,
                    reservation=replace(order.reservation, cash=Decimal('0'), risk=Decimal('0'), quantity=0, status=OrderStatus.REJECTED),
                )
                self.persist('order_not_sent', replace_order(proposed, refused))
                raise
            self._unknown_submission(proposed, order)
        except Exception:
            self._unknown_submission(proposed, order)
        try:
            self.after_remote()
        except Exception:
            unknown = replace_order(proposed, replace(order, status=OrderStatus.UNKNOWN))
            self.persist(
                'remote_persistence_unknown', replace(unknown, stopped=True, reconciled=False, issues=tuple(sorted(set((*unknown.issues, 'outcome_unknown')))))
            )
            raise DomainError('outcome_unknown', 'remote persistence must be reconciled') from None
        broker_ref = (receipt.broker_order_ref or '').strip()
        status = receipt.status if receipt.outcome_known else OrderStatus.UNKNOWN
        if status is OrderStatus.SUBMITTING and not broker_ref:
            status = OrderStatus.UNKNOWN
        updated = replace(order, status=status, broker_ref=broker_ref)
        if plan.reduce_only and status is OrderStatus.ACCEPTED and receipt.acceptance_sequence:
            from .events import with_cursor

            # Only this zero-fill exit event is covered by the receipt. Never advance past another report.
            previous = next((c.sequence for c in state.cursors if c.account_ref == plan.account_ref), 0)
            if receipt.acceptance_sequence == previous + 1:
                proposed = with_cursor(proposed, plan.account_ref, receipt.acceptance_sequence)
                updated = replace(updated, event_sequence=receipt.acceptance_sequence)
        if status is OrderStatus.REJECTED:
            updated = replace(updated, reservation=replace(updated.reservation, cash=Decimal('0'), risk=Decimal('0'), quantity=0, status=status))
        acknowledged = replace_order(proposed, updated)
        if status is OrderStatus.UNKNOWN:
            acknowledged = replace(acknowledged, stopped=True, reconciled=False, issues=tuple(sorted(set((*acknowledged.issues, 'outcome_unknown')))))
        receipt_kind = 'submission_receipt'
        if (
            plan.environment is Environment.BROKER_SIMULATION
            and key.startswith('forced-exit:')
            and is_program_exit(state, order)
            and status is not OrderStatus.UNKNOWN
            and broker_ref
            and '\n' not in broker_ref
            and '\r' not in broker_ref
        ):
            receipt_kind = forced_exit_receipt_kind(order_id, broker_ref)
        self.persist(receipt_kind, acknowledged)
        return order_id

    def _unknown_submission(self, proposed: AppState, order: LocalOrder) -> None:
        try:
            self.after_remote()
        finally:
            unknown = replace_order(proposed, replace(order, status=OrderStatus.UNKNOWN))
            self.persist('order_unknown', replace(unknown, stopped=True, reconciled=False, issues=tuple(sorted(set((*unknown.issues, 'outcome_unknown'))))))
        raise DomainError('outcome_unknown', 'submission needs remote reconciliation') from None

    def cancel(self, state: AppState, order_id: str) -> None:
        if not orders_enabled(state.environment):
            raise DomainError('production_orders_disabled')
        order = next((v for v in state.orders if v.order_id == order_id), None)
        if order is None or order.status not in ACTIVE:
            raise DomainError('state_conflict', 'order is not cancelable')
        if not orders_enabled(order.plan.environment):
            raise DomainError('production_orders_disabled')
        if order.plan.environment is not state.environment:
            raise DomainError('capability_missing', 'cancellation environment mismatch')
        if order.status in (OrderStatus.UNKNOWN, OrderStatus.SUBMITTING):
            raise DomainError('reconciliation_required', 'unknown order must be located before cancel')
        self.persist('cancel_pending', replace_order(state, replace(order, status=OrderStatus.CANCEL_PENDING)))
        self.fence()
        try:
            receipt = self.broker.cancel(order_id)
        except DomainError as error:
            if error.code != 'outcome_unknown':
                # Nothing was sent: restore the working order and leave the engine running.
                self.persist('cancel_not_sent', replace_order(state, order))
                raise
            self._unknown_cancel(state, order)
        except Exception:
            self._unknown_cancel(state, order)
        if receipt.status is OrderStatus.UNKNOWN:
            self._unknown_cancel(state, order)

    def _unknown_cancel(self, state: AppState, order: LocalOrder) -> None:
        unknown = replace_order(state, replace(order, status=OrderStatus.UNKNOWN))
        self.persist('cancel_unknown', replace(unknown, stopped=True, reconciled=False, issues=tuple(sorted(set((*unknown.issues, 'outcome_unknown'))))))
        raise DomainError('outcome_unknown', 'cancellation needs remote reconciliation') from None


def check_event(state: AppState, event: OrderEvent) -> LocalOrder | None:
    order = next((v for v in state.orders if v.order_id == event.local_order_id), None)
    if order is None:
        raise DomainError('reconciliation_required', 'unowned broker event')
    event_key = f'{order.plan.account_ref}:{event.event_id}'
    if event_key in state.event_ids:
        if dict(state.event_hashes).get(event_key) != sha256(dumps(event).encode()).hexdigest():
            raise DomainError('reconciliation_required', 'event identity reused with changed payload')
        return None
    if order.broker_ref and order.broker_ref != event.broker_order_ref:
        raise DomainError('reconciliation_required', 'broker reference changed')
    if event.cumulative_quantity < order.filled or event.cumulative_quantity > order.plan.quantity:
        raise DomainError('reconciliation_required', 'nonmonotone fill cumulative quantity')
    if event.sequence <= order.event_sequence:
        raise DomainError('reconciliation_required', 'out of order event')
    if event.status is OrderStatus.SUBMITTING and order.status is not OrderStatus.SUBMITTING:
        raise DomainError('reconciliation_required', 'order cannot return to submitting')
    if order.status in (OrderStatus.REJECTED, OrderStatus.CANCELED, OrderStatus.FILLED):
        late_cancel_fill = (
            order.status is OrderStatus.CANCELED
            and event.cumulative_quantity > order.filled
            and event.status in (OrderStatus.PARTIALLY_FILLED, OrderStatus.FILLED)
        )
        if not late_cancel_fill and (event.status is not order.status or event.cumulative_quantity != order.filled):
            raise DomainError('reconciliation_required', 'terminal order cannot be revived')
    if event.cumulative_quantity == order.plan.quantity and event.status is not OrderStatus.FILLED:
        raise DomainError('reconciliation_required', 'full cumulative fill with inconsistent status')
    return order


def is_awaiting_submit(order: LocalOrder, now: datetime) -> bool:
    return awaiting_submit_report(order.status, order.broker_ref, order.plan.decision_at, now)


def is_uncertain_observation(order, local: LocalOrder | None, now: datetime) -> bool:
    # A new account report ends the gap after a cancel receipt. Only a matching submit can still be pending.
    if order.status is OrderStatus.SUBMITTING:
        return local is None or not is_awaiting_submit(local, now) or order.broker_order_ref != local.broker_ref
    return order.status in (OrderStatus.UNKNOWN, OrderStatus.CANCEL_PENDING)


def awaiting_report(engine, order: LocalOrder, now: datetime) -> bool:
    if order.status is not OrderStatus.CANCEL_PENDING:
        return is_awaiting_submit(order, now)
    if order.order_id not in getattr(engine, 'awaiting_exit_cancels', ()):
        return False
    observation = latest_protective_observation(engine, order.plan.account_ref)
    return observation is not None and 0 <= (now - observation.as_of).total_seconds() <= 30


def is_uncertain_order(engine, order: LocalOrder, now: datetime) -> bool:
    return order.status in (OrderStatus.UNKNOWN, OrderStatus.SUBMITTING, OrderStatus.CANCEL_PENDING) and not awaiting_report(engine, order, now)


def has_awaiting_report(engine, now: datetime) -> bool:
    return any(awaiting_report(engine, order, now) for order in engine.state.orders)


def is_awaiting_manual_request(state: AppState, request, now: datetime) -> bool:
    if request.outcome_known or request.operation != 'SUBMIT' or request.status != 'SUBMITTING' or not request.order_id:
        return False
    order = next((row for row in state.orders if row.order_id == request.order_id), None)
    return order is not None and is_awaiting_submit(order, now)


def expire_pending_submissions(engine, *, account_ref: str = '') -> bool:
    """Escalate PendingSubmit orders that reached the 10-second limit into UNKNOWN."""
    now = engine.clock.now()
    state = engine.state
    expired = tuple(
        order
        for order in state.orders
        if order.status is OrderStatus.SUBMITTING and (not account_ref or order.plan.account_ref == account_ref) and not is_awaiting_submit(order, now)
    )
    if not expired:
        return False
    engine._persist('submission_report_timeout', unknown_submissions(state, expired))
    return True


def unknown_submissions(state: AppState, submissions: tuple[LocalOrder, ...]) -> AppState:
    from . import automatic_state as claims, daily_state as daily_claims
    from .manual_book import halt_manual_state
    from .manual_contracts import ManualPurpose

    by_id = {order.order_id: order for order in submissions}
    by_key = {order.key: order for order in submissions}
    orders = tuple(replace(order, status=OrderStatus.UNKNOWN) if order.order_id in by_id else order for order in state.orders)
    manual_touched = False
    diagnostic_accounts: set[str] = set()
    requests = []
    for req in state.manual_requests:
        matched = by_id.get(req.order_id) or (by_key.get(req.request_id) if not req.order_id else None)
        if not req.outcome_known and matched is not None:
            manual_touched = True
            if req.purpose is ManualPurpose.DIAGNOSTIC_TMF:
                diagnostic_accounts.add(req.scope.account_ref)
            requests.append(replace(req, order_id=req.order_id or matched.order_id, status='UNKNOWN', reason='outcome_unknown'))
        else:
            requests.append(req)
    books = tuple(
        replace(book, test_status='UNKNOWN', test_reason='outcome_unknown') if book.account_ref in diagnostic_accounts else book for book in state.manual_books
    )
    auto = state.automatic
    for attempt in tuple(auto.forced_attempts):
        matched = by_id.get(attempt.order_id) or by_key.get(attempt.key)
        if attempt.status is OrderStatus.SUBMITTING and matched is not None:
            changed = claims.transition_force_attempt(auto, attempt.lot_id, attempt.attempt, OrderStatus.UNKNOWN, order_id=matched.order_id)
            if changed is not None:
                auto = changed
    for intent in tuple(auto.daily.intents):
        matched = by_id.get(intent.order_id) or by_key.get(intent.key)
        if intent.phase == 'CLAIMED' and matched is not None:
            daily = daily_claims.record_result(auto.daily, intent.key, known=False, order_id=matched.order_id, code='outcome_unknown')
            auto = claims.pause(replace(auto, daily=daily), 'order_result_unknown')
    for row in auto.evaluations:
        if row.phase == 'CLAIMED' and row.order_id in by_id:
            auto = claims.complete_evaluation(auto, row.cursor, OrderStatus.UNKNOWN, order_id=row.order_id, code='outcome_unknown')
    proposed = replace(
        state,
        orders=orders,
        manual_requests=tuple(requests),
        manual_books=books,
        automatic=auto,
        stopped=True,
        reconciled=False,
        issues=tuple(sorted(set((*state.issues, 'outcome_unknown')))),
    )
    if manual_touched:
        proposed = halt_manual_state(proposed, 'outcome_unknown')
    return proposed
