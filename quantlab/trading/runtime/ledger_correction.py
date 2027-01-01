"""Explicit owner-only broker-simulation ledger correction. No broker mutations.

The two native reads and the verified backup run without the composition, engine,
owner or execution-port locks. One ledger append is the only economic change.
"""

from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import timedelta
from threading import Lock
from time import monotonic_ns
from types import MappingProxyType, SimpleNamespace

from quantlab.trading.application.contracts import UiAction, UiCommand, UiReceipt
from quantlab.trading.application.daily_closes import _supported
from quantlab.trading.application.errors import ERROR_TABLE
from quantlab.trading.application.ledger_correction_contracts import CorrectionClaimView, CorrectionForm, CorrectionLotView, CorrectionView
from quantlab.trading.application.ledger_correction_evidence import PriceSource
from quantlab.trading.application.ledger_correction_projection import _prior_closes
from quantlab.trading.application.ledger_correction_state import _correction_calendar, correction_evidence_calendar, propose_correction
from quantlab.trading.application.ledger_correction_survey import CorrectionSurveys, ServerContext
from quantlab.trading.application.manual_contracts import ManualScope
from quantlab.trading.application.rollover_witness import engine_ledger_id, engine_witnesses
from quantlab.trading.domain.automatic_calendar import automatic_day_calendar
from quantlab.trading.domain.models import Environment, Market, Quote, Side
from quantlab.trading.domain.validation import DomainError, integer
from quantlab.trading.ports.contracts import BrokerOrder

from .ledger_correction_backup import back_up_before_correction
from .ledger_correction_reader import read_account, validate_read_binding
from .sinopac_transition import selection_over_capacity

_SURVEY = UiAction.SURVEY_LEDGER_CORRECTION
_CONFIRM = UiAction.CONFIRM_LEDGER_CORRECTION
_GAP = timedelta(seconds=10)
_WINDOW = timedelta(seconds=30)
_MAX_READ_NS = 8_000_000_000


def _check(ok, code='state_conflict', why=''):
    if not ok:
        raise DomainError(code, why)


def _intent(command):
    form = command.correction
    _check(type(command.action) is UiAction and type(form) is CorrectionForm and command.action in (_SURVEY, _CONFIRM), 'validation_failed')
    integer(command.expected_version, 'ledger version')
    scope = ManualScope(
        command.context_id, command.context_epoch, command.environment, command.account_ref, command.connection_generation, command.connection_revision
    )
    canonical = UiCommand(
        command.action,
        command.expected_version,
        environment=scope.environment,
        account_ref=scope.account_ref,
        context_id=scope.context_id,
        context_epoch=scope.context_epoch,
        connection_generation=scope.connection_generation,
        connection_revision=scope.connection_revision,
        correction=form,
    )
    _check(command == canonical and command.manual_no_admission is False, 'validation_failed')
    _check(
        scope.environment is Environment.BROKER_SIMULATION and scope.context_id == 'sinopac-simulation',
        'production_orders_disabled' if scope.environment is Environment.LIVE else 'capability_missing',
    )
    if command.action is _SURVEY:
        _check(form == CorrectionForm(form.instrument_id), 'validation_failed')
    else:
        _check(form.confirmed is True and bool(form.token and form.lot_ids) and bool(form.source) == (form.price is not None), 'validation_failed')
    return scope, form


@dataclass(frozen=True, eq=False)
class _Bound:
    engine: object
    manual: object
    owner: object
    adapter: object
    state: object
    scoped_state: object
    service: object
    journal: object
    fence: object
    digest: str
    shared: object
    session: object
    queries: object
    offset: int
    selected: tuple

    def same(self, other):
        return all(
            getattr(self, name) is getattr(other, name)
            for name in ('engine', 'manual', 'owner', 'adapter', 'state', 'service', 'journal', 'shared', 'session', 'queries')
        ) and (self.fence, self.digest, self.offset, self.selected, self.scoped_state.account_ref) == (
            other.fence,
            other.digest,
            other.offset,
            other.selected,
            other.scoped_state.account_ref,
        )


def _selected_book(state, account_ref, instrument):
    # All identities remain global. Changing only the presentation account
    # must not change another lot, duplicate an entry or make an orphan owned.
    lots = [lot for lot in state.positions if lot.account_ref == account_ref and lot.instrument_id == instrument and lot.quantity]
    ids = {lot.lot_id for lot in lots}
    _check(bool(lots) and all(lot.origin == 'MANAGED' for lot in lots), 'reconciliation_required', 'selected entry required')
    _check(len(lots) == len(ids) == sum(lot.lot_id in ids for lot in state.positions), 'reconciliation_required', 'duplicate selected lot')
    entries = [row for row in state.orders if row.order_id in ids]
    _check(
        len(entries) == len(ids)
        and {row.order_id for row in entries} == ids
        and all(row.plan.account_ref == account_ref and row.plan.instrument_id == instrument and not row.plan.reduce_only for row in entries),
        'reconciliation_required',
        'selected entry required',
    )
    return state if state.account_ref == account_ref else replace(state, account_ref=account_ref)


@contextmanager
def _available(lock):
    # A correction is an ordinary command. If another operation owns a lock,
    # leave immediately; never pin the writer or composition while waiting.
    _check(lock.acquire(blocking=False), 'engine_busy')
    try:
        yield
    finally:
        lock.release()


@contextmanager
def _locked(bundle, command, scope, instrument, *, match=None):
    with _available(bundle.lock):
        _check(
            bundle.launch.environment is Environment.BROKER_SIMULATION,
            'production_orders_disabled' if bundle.launch.environment is Environment.LIVE else 'capability_missing',
        )
        engine, manual, owner = bundle.engine, bundle.manual_runtime, bundle.sinopac_connection
        _check(engine is not None and manual is not None and owner is not None and manual.owner is owner, 'not_connected')
        with _available(engine.lock), _available(owner.lock):
            _check(not (bundle.closing or bundle.closed or bundle.control_failed or bundle.resources_closed or engine.storage_failed))
            config, state = engine.configuration, engine.state
            _check(
                config.environment is state.environment is Environment.BROKER_SIMULATION
                and config.read_only is False
                and config.broker_simulation_enabled is True
                and engine.explicit_cost_schedule is True,
                'capability_missing',
            )
            _check(state.engine_closed is False and state.automatic.auto_paused is True and 'state_conflict' not in state.issues)
            _check(command.expected_version == state.version + bundle.version_offset)
            _check(manual.service is not None and manual.service.engine is engine and manual.adapter is not None, 'not_connected')
            # Manual reconciliation is expected to reject this mismatch. Nothing here
            # relaxes validate_scope or authorizes any existing financial command.
            _check(manual.error in ('', 'reconciliation_required'), manual.error or 'not_connected')
            stamp = manual._live_connected_stamp()
            _check(stamp is not None and stamp == manual.stamp and owner.query_ready is True, 'not_connected')
            generation, revision, selected, shared = stamp
            _check(
                owner._view.environment is Environment.BROKER_SIMULATION and (generation, revision) == (scope.connection_generation, scope.connection_revision)
            )
            _check(not selection_over_capacity(owner, selected), 'account_query_capacity')
            owner.preferences.check_selection(selected)
            account = [a for a in owner.accounts if a.alias == scope.account_ref]
            _check(scope.account_ref in selected and len(account) == 1 and account[0].signed is True, 'account_not_signed')
            spec = engine.catalog.resolve(instrument)
            _check(spec.market is account[0].market is engine.manual_markets.get(scope.account_ref), 'capability_missing')
            _check(
                manual.adapter.environment is scope.environment and manual.adapter.connected and scope.account_ref in manual.adapter.accounts, 'not_connected'
            )
            _check(
                engine.gateways.get(scope.account_ref) is not None and getattr(engine.gateways[scope.account_ref], 'adapter', None) is manual.adapter,
                'not_connected',
            )
            # The persisted primary account is not an authority to access a different
            # account. Only a real signed selected owner, matching account-specific
            # gateway and positively identified managed entry can supply this view.
            scoped = _selected_book(state, scope.account_ref, instrument)
            journal = engine.journal
            digest = journal.assert_current_owner(engine.ownership_clock(), expected_sequence=state.version)
            bound = _Bound(
                engine,
                manual,
                owner,
                manual.adapter,
                state,
                scoped,
                manual.service,
                journal,
                journal.fence,
                digest,
                shared,
                owner.session,
                manual.reads.queries,
                bundle.version_offset,
                selected,
            )
            if match is not None:
                _check(bound.same(match))
            calendar = correction_evidence_calendar(engine.calendar, spec)
            session = calendar.day_session(state.trading_day)
            now = owner.clock.now()
            _check(now.astimezone(session.closes_at.tzinfo).date() == state.trading_day and now < session.closes_at, 'session_closed', 'next ledger day')
            yield bound, ServerContext(scoped, scope, session, engine.catalog.instruments, True, True, calendar), now


def _read(bundle, command, scope, form, bound):
    manual, engine = bound.manual, bound.engine
    # The adapter materializes/rebinds only in the query worker. Leave the
    # execution port and writer locks open throughout all native waits.
    _check(manual.refresh_lock.acquire(blocking=False), 'engine_busy')
    try:
        with _locked(bundle, command, scope, form.instrument_id, match=bound):
            pass
        started = monotonic_ns()

        def reserve_position():
            # Disconnect, ledger mutation or late native order response cannot
            # use a stale authorization to start a position query.
            _check(0 <= monotonic_ns() - started < _MAX_READ_NS, 'manual_account_observation_required')
            with _locked(bundle, command, scope, form.instrument_id, match=bound):
                futures = engine.manual_markets[scope.account_ref] is Market.INDEX_FUTURE
            bound.queries.reserve(futures=futures)

        result = read_account(bound.adapter, bound.scoped_state, scope.account_ref, form.instrument_id, reserve_position=reserve_position)
        _check(0 <= monotonic_ns() - started < _MAX_READ_NS, 'manual_account_observation_required')
        return result
    finally:
        manual.refresh_lock.release()


def _quote(engine, spec, now):
    q = engine.quotes.get(spec.instrument_id)
    if isinstance(q, Quote) and q.quality == 'VERIFIED' and all(0 <= (now - ts).total_seconds() <= 30 for ts in (q.source_at, q.received_at)):
        return q.last
    return None


@dataclass(frozen=True)
class _Valuation:
    """A detached valuation; no SDK, broker gateway, writer lock, live clock or journal."""

    state: object
    configuration: object
    catalog: object
    calendar: object
    fees: object
    mxf_fee_per_contract: object
    budget: object
    gateways: tuple
    manual_markets: object
    quotes: object
    rollover_ledger_id: str
    rollover_witnesses: tuple
    rollover_pending: bool
    fee_timeline: object = None

    @classmethod
    def capture(cls, engine):
        return cls(
            engine.state,
            engine.configuration,
            engine.catalog,
            engine.calendar,
            engine.fees,
            engine.mxf_fee_per_contract,
            engine.risk().policy.total_budget,
            tuple(sorted(engine.gateways)),
            MappingProxyType(dict(engine.manual_markets)),
            MappingProxyType(dict(engine.quotes)),
            engine_ledger_id(engine),
            engine_witnesses(engine),
            bool(getattr(engine, 'rollover_pending', False)),
            getattr(engine, 'fee_timeline', None),
        )

    def at(self, now):
        budget = self.budget
        return SimpleNamespace(
            state=self.state,
            configuration=self.configuration,
            catalog=self.catalog,
            calendar=self.calendar,
            fees=self.fees,
            mxf_fee_per_contract=self.mxf_fee_per_contract,
            fee_timeline=self.fee_timeline,
            gateways=self.gateways,
            manual_markets=self.manual_markets,
            quotes=self.quotes,
            rollover_ledger_id=self.rollover_ledger_id,
            rollover_witnesses=self.rollover_witnesses,
            rollover_pending=self.rollover_pending,
            clock=SimpleNamespace(now=lambda: now),
            risk=lambda: SimpleNamespace(policy=SimpleNamespace(total_budget=budget)),
        )

    def verify(self, engine, sampled, current):
        _check(
            self.state is engine.state
            and self.configuration is engine.configuration
            and self.catalog is engine.catalog
            and self.calendar is engine.calendar
            and self.fees is engine.fees
            and self.mxf_fee_per_contract == engine.mxf_fee_per_contract
            and self.fee_timeline == getattr(engine, 'fee_timeline', None)
            and self.budget == engine.risk().policy.total_budget
            and self.gateways == tuple(sorted(engine.gateways))
            and self.manual_markets == engine.manual_markets
            and self.quotes == engine.quotes
            and self.rollover_ledger_id == engine_ledger_id(engine)
            and self.rollover_witnesses == engine_witnesses(engine)
            and self.rollover_pending == bool(getattr(engine, 'rollover_pending', False))
            and sampled <= current
        )
        # No price may quietly age past the 30-second eligibility boundary while
        # a large previous-day seal is being verified.
        for key, q in self.quotes.items():
            if isinstance(q, Quote) and q.instrument_id == key and q.quality == 'VERIFIED':
                _check(
                    all(timedelta(0) <= sampled - stamp <= _WINDOW for stamp in (q.source_at, q.received_at))
                    == all(timedelta(0) <= current - stamp <= _WINDOW for stamp in (q.source_at, q.received_at))
                )


def _view(engine, state, evidence, read, token, now):
    spec = evidence.instrument
    by_id = {lot.lot_id: lot for lot in state.positions if lot.account_ref == state.account_ref and lot.instrument_id == spec.instrument_id}
    lots = tuple(
        CorrectionLotView(row.lot_id, row.quantity, by_id[row.lot_id].direction, by_id[row.lot_id].entry_price, spec.multiplier) for row in evidence.reductions
    )
    local = sum(lot.quantity * (1 if lot.direction is Side.BUY else -1) for lot in by_id.values())
    observed = sum(row.quantity for row in read.receipt.observation.positions if row.instrument_id == spec.instrument_id)
    claims = tuple(
        CorrectionClaimView(claim.lot_id, claim.order.broker_ref, claim.order.quantity, claim.order.filled, claim.average_price, claim.limit_price)
        for claim in evidence.observed
    )
    calendar = automatic_day_calendar(engine.calendar, _supported(engine))
    calendars = {ref: _correction_calendar(engine, ref) for ref in engine.gateways}
    baseline = _prior_closes(
        state,
        engine.catalog,
        engine.fees,
        calendar,
        calendars,
        now,
        base_calendar=engine.calendar,
        account_markets=dict(engine.manual_markets),
        ledger_id=engine_ledger_id(engine),
        rollover_witnesses=engine_witnesses(engine),
        fee_timeline=getattr(engine, 'fee_timeline', None),
        mxf_fee_per_contract=getattr(engine, 'mxf_fee_per_contract', None),
    )
    index = calendar.index(state.trading_day)
    recovery = calendar.days[index + 1] if not baseline and index + 1 < len(calendar.days) else None
    receipt = read.receipt
    return CorrectionView(
        token,
        spec.instrument_id,
        local,
        observed,
        lots,
        claims,
        _quote(engine, spec, now),
        '' if baseline else 'account_daily_baseline_required',
        recovery,
        spec.tick_size,
        spec.price_bands,
        receipt.started,
        receipt.finished + _GAP,
        receipt.started + _WINDOW,
    )


@dataclass(frozen=True)
class _Pending:
    surveys: CorrectionSurveys
    bound: _Bound
    scope: ManualScope
    view: CorrectionView
    started_ns: int
    finished_ns: int


def _still_fresh(pending, now):
    ns = monotonic_ns()
    _check(
        pending.view.confirm_after <= now <= pending.view.expires_at
        and ns - pending.finished_ns >= 10_000_000_000
        and ns - pending.started_ns <= 30_000_000_000,
        'reconciliation_required',
        'survey timing',
    )


def _map_after_save(bound, mappings, filename):
    if mappings:
        if bound.manual.port_lock.acquire(blocking=False):
            try:
                bound.adapter.orders.update(mappings)
            except Exception:
                pass  # The durable event is final. Restart rebuilds its observed mappings.
            else:
                return UiReceipt(True, 'completed', '', filename)
            finally:
                bound.manual.port_lock.release()
        return UiReceipt(True, 'completed', '帳本已更正；請重新啟動並對帳，再準備自動交易。', filename)
    return UiReceipt(True, 'completed', '', filename)


class _Controller:
    def __init__(self):
        self.gate, self.pending = Lock(), None

    def run(self, bundle, command):
        _check(self.gate.acquire(blocking=False), 'engine_busy')
        try:
            old, self.pending = self.pending, None  # an attempted use/replacement is single-shot
            scope, form = _intent(command)
            is_survey = command.action is _SURVEY
            with _locked(bundle, command, scope, form.instrument_id) as (bound, _, clicked_at):
                if not is_survey:
                    _check(
                        old is not None
                        and old.scope == scope
                        and old.bound.same(bound)
                        and old.view.instrument_id == form.instrument_id
                        and old.view.token == form.token
                        and form.lot_ids == tuple(row.lot_id for row in old.view.lots),
                        'reconciliation_required',
                        'new survey required',
                    )
                    _still_fresh(old, clicked_at)
                    _check(bool(old.view.claims) == (form.price is None), 'validation_failed')
            read = _read(bundle, command, scope, form, bound)
            with _locked(bundle, command, scope, form.instrument_id, match=bound) as (_, ctx, now):
                valuation = _Valuation.capture(bound.engine) if is_survey else None
            if is_survey:
                surveys = CorrectionSurveys()
                token, ev = surveys.survey(ctx, read.receipt, form.instrument_id, now=now)
                view = _view(valuation.at(now), ctx.state, ev, read, token, now)
                with _locked(bundle, command, scope, form.instrument_id, match=bound) as (_, current_ctx, issued):
                    valuation.verify(bound.engine, now, issued)
                    validate_read_binding(bound.adapter, current_ctx.state, scope.account_ref, read)
                    _check(
                        read.receipt.finished <= issued <= view.expires_at and monotonic_ns() - read.receipt.started_ns <= 30_000_000_000,
                        'reconciliation_required',
                        'survey timing',
                    )
                    self.pending = _Pending(surveys, bound, scope, view, read.receipt.started_ns, read.receipt.finished_ns)
                    return UiReceipt(True, 'completed', '', correction=view)
            decision = old.surveys.confirm(
                ctx,
                read.receipt,
                token=form.token,
                lot_ids=form.lot_ids,
                confirmed=form.confirmed,
                clicked_at=clicked_at,
                now=now,
                price=form.price,
                source=PriceSource(form.source) if form.source else None,
                recent_quote=old.view.recent_quote,
            )
            # The independently verified, standalone pre-image may never be replaced by a copy of a live WAL file.
            name = back_up_before_correction(
                bound.journal,
                bound.state.version,
                now,
                expected_digest=bound.digest,
                ownership_clock=bound.engine.ownership_clock,
                deadline_ns=old.started_ns + 30_000_000_000,
                monotonic_clock=monotonic_ns,
            )
            with _locked(bundle, command, scope, form.instrument_id, match=bound) as (_, ctx, now):
                _still_fresh(old, now)
                valuation = _Valuation.capture(bound.engine)
            # Full old-seal validation can be expensive on a nearly full ledger.
            # Never hold safety locks while calculating a purely hypothetical state.
            model = valuation.at(now)
            proof = SimpleNamespace(receipt=read.receipt, entries=read.entries)
            current_decision = replace(decision, decision_at=now)
            if bound.scoped_state is bound.state:
                proposed = propose_correction(model, current_decision, proof)
            else:
                from quantlab.trading.application.ledger_correction_state import propose_scoped_correction

                proposed = propose_scoped_correction(model, ctx.state, current_decision, proof, context=ctx)
            _check(proposed.account_ref == bound.state.account_ref and proposed.version == bound.state.version)
            original = {row.order_id for row in bound.state.orders}
            mappings = {
                row.order_id: BrokerOrder(row.order_id, row.plan, row.filled, row.average_price, row.status, row.broker_ref, now)
                for row in proposed.orders
                if row.order_id not in original and row.broker_ref and row.key.startswith('owner-correction:observed:')
            }
            with _locked(bundle, command, scope, form.instrument_id, match=bound) as (_, ctx, checked):
                valuation.verify(bound.engine, now, checked)
                _check(len(mappings) == len(decision.evidence.observed) and all(key not in bound.adapter.orders for key in mappings))
                validate_read_binding(bound.adapter, ctx.state, scope.account_ref, read)
                final = bound.owner.clock.now()
                _still_fresh(old, final)
                _check(now <= final < ctx.session.closes_at and proposed.stopped is True and proposed.automatic.auto_paused is True)
                bound.engine._persist('owner_ledger_correction', proposed)
                return _map_after_save(bound, mappings, name)
        finally:
            self.gate.release()


_NOTES = {
    'selected entry required': '找不到可證明屬於這個帳戶與商品的原始進場紀錄，不能更正。',
    'unresolved manual, automatic or forced operation': '這個帳戶還有結果未明的操作。請先核對委託與成交，再重新檢查。',
    'broker position must be strictly smaller without a reversal or ambiguous partial reduction': '只可把帳本減到券商實際數量。若券商較多、方向相反，或多筆部位無法區分，不能更正。',
    'external order attribution is missing or ambiguous': '券商委託無法唯一對應到一筆原始部位。請等委託清單清空後重新檢查。',
    'unrelated or non-closing external order': '帳戶還有與本次平倉不符的券商委託。請先核對，再重新檢查。',
    'pending local order': '部位仍有有效委託，或帳戶有未確認的委託。請先核對，再重新檢查。',
    'incomplete external deal evidence': '券商成交明細不足，無法核對這筆平倉。',
    'incomplete refresh': '未取得完整的券商更新，不能更正。',
    'unknown or ambiguous contract': '券商合約無法唯一辨識，不能更正。',
    'unhealthy trade cache': '券商委託清單未能完整更新，請重新檢查。',
    'physical account or pending events changed after read': '帳戶或成交回報在備份期間有變動，未寫入更正。請重新檢查。',
    'next ledger day': '請等下一個交易日再更正。',
    'new survey required': '帳戶、帳本、連線、部位或代碼已變更，請重新檢查。',
    'survey timing': '兩次完整讀取必須相隔至少 10 秒，且在第一次讀取起 30 秒內完成；請重新檢查。',
    'evidence changed; survey again': '兩次讀到的委託、成交或部位不同，請重新檢查。',
    'unrelated position mismatch': '同一帳戶還有其他商品的部位不符，不能只更正這個商品。',
}


def execute_correction(bundle, command):
    """The bundle dispatches here only for the two explicit general-slot actions."""
    try:
        with _available(bundle.lock):
            controller = getattr(bundle, '_ledger_correction', None)
            if controller is None:
                bundle._ledger_correction = controller = _Controller()
        return controller.run(bundle, command)
    except DomainError as error:
        text = ERROR_TABLE.get(error.code, ERROR_TABLE['operation_failed'])
        return UiReceipt(False, error.code, _NOTES.get(error.detail, text.explanation + ' ' + text.action))
    except Exception:
        # No vendor exception, account data or filesystem names across the IPC boundary.
        text = ERROR_TABLE['operation_failed']
        return UiReceipt(False, 'operation_failed', text.explanation + ' ' + text.action)
