"""One manual SIM engine on the authenticated owner; no strategy scheduling.

Only the query worker discovers resources and collects native observations.
Snapshots and command scope validation never query the SDK or broker finances.
"""

from collections.abc import Mapping
from copy import copy
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from functools import cached_property
import logging
from threading import Event, Lock
from time import monotonic
from types import MappingProxyType
import sqlite3
from zoneinfo import ZoneInfo

from quantlab.trading.adapters.shioaji.gateway import PENDING_PREFIX, UNRESOLVED_POSITION, ShioajiAdapter
from quantlab.trading.adapters.shioaji.market_data import OneSidedQuote
from quantlab.trading.adapters.shioaji.sdk import SDK_VERSION
from quantlab.trading.adapters.storage.ledger import Ledger
from quantlab.trading.adapters.storage.market_traffic_store import AccountQueryStore
from quantlab.trading.application.account_queries import WANTED, AccountQueries, PositionReads
from quantlab.trading.application.context import Catalog, ExecutionConfiguration
from quantlab.trading.application.contracts import UiAction, UiReceipt
from quantlab.trading.application.engine import TradingEngine
from quantlab.trading.application.facade import LocalFacade
from quantlab.trading.application.ledger_correction_notice import observed_reductions
from quantlab.trading.application.notice_contracts import scope_tag
from quantlab.trading.application.manual_contracts import ManualScope, ManualTradingView
from quantlab.trading.application.manual_routing import refusal_command
from quantlab.trading.application.quote_rounds import QuoteRounds
from quantlab.trading.application.state import ACTIVE
from quantlab.trading.domain.account_quota import watched
from quantlab.trading.domain.market_quota import engine_bytes_ahead
from quantlab.trading.domain.models import Environment, Market, OrderStatus, Quote
from quantlab.trading.domain.notices import LIMIT_LOCKED
from quantlab.trading.domain.strategy import index_future_product
from quantlab.trading.domain.validation import DomainError
from quantlab.trading.ports.contracts import BrokerOrder
from quantlab.trading.ports.manual import ManualAccountObservation
from .manual_resources import ManualResourceStore
from .rollover_runtime import RolloverCoordinator, has_calendar_mismatch
from .sinopac_transition import selection_over_capacity

MANUAL_ACTIONS = frozenset(
    (
        UiAction.ENABLE_MANUAL_BOOK,
        UiAction.PREVIEW_MANUAL,
        UiAction.SUBMIT_MANUAL,
        UiAction.TEST_SIM_ORDER,
        UiAction.CANCEL_MANUAL,
        UiAction.AMEND_MANUAL,
        UiAction.ADOPT_MANUAL_ORDER,
        UiAction.DECLARE_MANUAL_NOT_SENT,
    )
)
_REPEATED_REFUSAL_LOG_SECONDS = 600.0
_AROUND_SESSION = timedelta(minutes=5)
_USABLE_SECONDS = 29  # every rule downstream takes account facts of at most 30 seconds
_WAKE_SECONDS = 3.0
logger = logging.getLogger(__name__)
ATTEMPT_SOURCE = 'APP_CONFIRMED_SIM_MANUAL_ATTEMPT_KEY_PERMISSION_UNVERIFIED'
_NO_TIMELINE = object()


def _same_catalog(left, right):
    if left is None or len(left.instruments) != len(right.instruments):
        return False
    by_id = {spec.instrument_id: spec for spec in left.instruments}
    return all(
        spec.instrument_id in by_id and replace(spec, effective_at=by_id[spec.instrument_id].effective_at) == by_id[spec.instrument_id]
        for spec in right.instruments
    )


def _needs_next_future(instruments):
    counts = {}
    for spec in instruments:
        if spec.market is Market.INDEX_FUTURE:
            product = index_future_product(spec)
            key = product.root if product is not None else spec.underlying
            counts[key] = counts.get(key, 0) + 1
    return not counts or any(count < 2 for count in counts.values())


def _update_automatic_margin_sources(engine, resources):
    """Retained contracts keep provenance until an explicit resource replaces it."""
    unverified = set(getattr(engine, 'unverified_automatic_margins', ()))
    for resource in resources:
        for binding in resource.bindings:
            if binding.spec.market is not Market.STOCK:
                if resource.margin_source.startswith('BROKER_VERIFIED'):
                    unverified.discard(binding.spec.instrument_id)
                else:
                    unverified.add(binding.spec.instrument_id)
    engine.unverified_automatic_margins = frozenset(unverified)


@dataclass
class _OrderCacheFence:
    lock: Lock = field(default_factory=Lock)
    revision: int = 0


class ManualExecutionGateway:
    """Serialize adapter cache mutation; financial observations stay unavailable."""

    def __init__(self, adapter, fence):
        self.adapter, self.fence = adapter, fence

    def inspect(self, account_ref):
        return self.adapter.inspect(account_ref)

    def submit(self, plan, local_order_id):
        with self.fence.lock:
            self.fence.revision += 1
            return self.adapter.submit(plan, local_order_id)

    def cancel(self, local_order_id):
        with self.fence.lock:
            self.fence.revision += 1
            return self.adapter.cancel(local_order_id)

    def amend(self, local_order_id, price, quantity=None):
        with self.fence.lock:
            self.fence.revision += 1
            return self.adapter.amend(local_order_id, price, quantity)

    def adopt_order(self, local_order_id, broker_order_ref):
        with self.fence.lock:
            self.fence.revision += 1
            self.adapter.adopt_order(local_order_id, broker_order_ref)

    def release_unsent(self, local_order_id):
        with self.fence.lock:
            self.fence.revision += 1
            self.adapter.release_unsent(local_order_id)

    def snapshot(self, account_ref):
        raise DomainError('manual_account_observation_required', 'simulation financial facts remain unavailable')

    def refresh(self, account_ref):
        raise DomainError('manual_account_observation_required', 'use account-scoped manual observations')

    def events(self, account_ref, after_sequence=0):
        raise DomainError('manual_account_observation_required', 'use the complete manual observation batch')

    def disconnect(self):
        with self.fence.lock:
            self.fence.revision += 1
            self.adapter.disconnect()


class _ObservationClient:
    """A detached reader has no financial, order, login or subscription operation."""

    def __init__(self, native, check):
        self.native, self.check = native, check

    def update_status(self, *, account):
        self.check()
        return self.native.update_status(account=account)

    def list_trades(self):
        self.check()
        return self.native.list_trades()

    def trade_cache_health(self, *, account):
        self.check()
        return self.native.trade_cache_health(account=account)

    def list_positions(self, *, account, unit):
        self.check()
        return self.native.list_positions(account=account, unit=unit)


class _ObservationRound:
    """Stage only the cache mutations of a read-only, account-scoped observation.

    The query worker is the sole producer. Native waits may overlap an admitted
    command; the completed batch can never overwrite that command's cache.
    The same PositionReads counts native calls, including failed/discarded ones.
    """

    def __init__(self, adapter, fence, *, current=None, deadline=None):
        self.adapter, self.fence = adapter, fence
        self.current, self.deadline, self.obsolete = current, deadline, False
        with fence.lock:
            self.revision = fence.revision
            self.orders = dict(adapter.orders)  # also detects M13 owner correction mappings
            self.sequence = adapter.sequence
            self.event_count = len(adapter.event_log)
            reader = self.reader = copy(adapter)
            reader.read_only, reader.execution_enabled = True, False
            reader.client = _ObservationClient(adapter.client, self._check_read)
            reader.orders = dict(self.orders)
            reader.trades = dict(adapter.trades)
            reader.positions_read = dict(adapter.positions_read)
            reader.account_sequences = dict(adapter.account_sequences)
            reader.event_log = list(adapter.event_log)

    def _check_read(self):
        if not self.adapter.connected or self.revision != self.fence.revision or self.current is not None and not self.current():
            self.obsolete = True
            raise DomainError('state_conflict', 'obsolete account reader')
        if self.deadline is not None and monotonic() >= self.deadline:
            raise DomainError('manual_account_observation_required', 'bounded manual observation deadline')

    def invalidate_failed_positions(self):
        adapter = self.adapter
        with self.fence.lock:
            for ref in tuple(adapter.positions_read):
                if ref not in self.reader.positions_read:
                    adapter.positions_read.pop(ref, None)

    def publish(self):
        adapter, reader = self.adapter, self.reader
        with self.fence.lock:
            if not adapter.connected or self.fence.revision != self.revision or adapter.sequence != self.sequence or adapter.orders != self.orders:
                return False
            adapter.orders, adapter.trades = reader.orders, reader.trades
            adapter.positions_read, adapter.account_sequences = reader.positions_read, reader.account_sequences
            adapter.sequence = reader.sequence
            adapter.event_log.extend(reader.event_log[self.event_count :])
            return True


_EMPTY_REFUSALS: Mapping[str, str] = MappingProxyType({})
_EMPTY_ADOPTED: Mapping[str, datetime] = MappingProxyType({})


@dataclass(frozen=True)
class _NoticeFacts:
    """Lock-verified immutable notice state bound to the owner/selection stamp that produced it."""

    stamp: object = None
    observed: tuple[ManualAccountObservation, ...] = ()
    quote_refusals: Mapping[str, str] = field(default_factory=lambda: _EMPTY_REFUSALS)
    unrecognized: bool = False
    error: str = ''
    adopted_as_of: Mapping[str, datetime] = field(default_factory=lambda: _EMPTY_ADOPTED)
    subscription_failures: frozenset[str] = frozenset()
    account_publication: object = field(default_factory=object, repr=False, compare=False)


class ManualRuntime:
    def __init__(self, bundle):
        self.bundle, self.owner = bundle, bundle.sinopac_connection
        self.service = self.adapter = self.stamp = None
        self.error = 'not_connected'
        self.logged: dict[str, float] = {}  # when each code was last written to the log
        self.protective_stamp = None
        self.notice_facts = _NoticeFacts(error=self.error)
        self.quote_refusals: dict[str, str] = {}  # why the last round took no quote of an instrument, for the notices
        self.observed: tuple[ManualAccountObservation, ...] = ()  # what the broker answered last, adopted or not, for the notices
        self.unrecognized = False  # the last round met a position of a contract that is not in the catalog; for the notices too
        self.last_scopes = {}
        self.refresh_lock = Lock()
        self.order_fence = _OrderCacheFence()
        self.port_lock = self.order_fence.lock  # M13 owner-correction mappings share the original short cache fence.
        self._notice_lock = Lock()
        self.automatic_subscription = None
        self.stream_refusals = (None, {})
        self._coordinator_quote_fault = object()  # Fences account batches collected before a writer-side quote refusal.
        self.resource_store = ManualResourceStore(bundle)
        self.rollover = RolloverCoordinator(self)
        self._observed_bases: list[tuple[datetime, object]] = []
        self.owner.on_account_query = lambda market: self.queries.reserve(futures=market is Market.INDEX_FUTURE)
        self.reads = PositionReads(self._now, AccountQueries(self._now))  # every connection starts anew, on the count on disk
        self.rounds = QuoteRounds()
        self.quote_load = 0, 0  # contracts of the catalogue, and those with a position or a working order
        self.facts_awake = Event()  # cleared while the account facts are left to grow old, see domain/account_quota.py
        self.facts_awake.set()

    def _now(self):
        return self.owner.clock.now()

    @cached_property
    def queries(self):
        from .sector_board import tally_path

        return AccountQueries(self._now, AccountQueryStore(tally_path(self.bundle.launch.root, 'account_queries.json')))

    def _check_automatic_maintenance(self, engine):
        # Called under the engine writer lock; same owner lock order as submission.
        with self.owner.lock:
            today = self.owner.clock.now().astimezone(ZoneInfo('Asia/Taipei')).date()
            schedule_reader = getattr(self.owner.maintenance, 'schedule_state', None)
            expected = bool(getattr(self.owner, 'fee_schedule_expected', False))

            def read_schedule():
                if not callable(schedule_reader):
                    return None
                try:
                    return schedule_reader(today, schedule_expected=expected)
                except TypeError:
                    return schedule_reader(today)

            try:
                self.owner.maintenance.pre_open(
                    engine.calendar,
                    today,
                    self.owner.configuration.key_ref,
                    futures_required=any(market is Market.INDEX_FUTURE for market in engine.manual_markets.values()),
                ).require_automatic_entry()
            except DomainError as error:
                if error.code == 'api_key_expiry_unknown' and expected:
                    fee_state = read_schedule()
                    if fee_state is not None and fee_state.error_code:
                        raise DomainError(fee_state.error_code) from None
                raise
            fee_state = read_schedule()
            if fee_state is not None and fee_state.error_code:
                raise DomainError(fee_state.error_code)

    def _accepted(self):
        view = self.owner.snapshot()
        if self.bundle.closing or self.bundle.resources_closed or view.phase != 'CONNECTED' or view.environment is not Environment.BROKER_SIMULATION:
            raise DomainError('production_orders_disabled' if view.environment is Environment.LIVE else 'not_connected')
        if self.owner.shared is None or self.owner.shared.callback_errors:
            raise DomainError('manual_account_observation_required')
        if selection_over_capacity(self.owner, self.owner.selected):
            raise DomainError('account_query_capacity')
        if not self.owner.query_ready:
            raise DomainError('manual_account_observation_required')
        selected = tuple(sorted(self.owner.selected))
        self.owner.preferences.check_selection(selected)
        if not selected:
            raise DomainError('accounts_not_selected')
        return view, selected, self.owner.shared

    def validate_scope(self, scope):
        view, selected, shared = self._accepted()
        if self.error:
            raise DomainError(self.error, 'manual observation is not currently healthy')
        if (
            self.stamp != (view.generation, view.revision, selected, shared)
            or (scope.connection_generation, scope.connection_revision, scope.environment) != (view.generation, view.revision, Environment.BROKER_SIMULATION)
            or scope.context_id != 'sinopac-simulation'
        ):
            raise DomainError('state_conflict', 'manual owner generation or selection changed')
        if scope.account_ref not in selected:
            raise DomainError('capability_missing', 'manual account is not selected')
        actual = next((row for row in self.owner.accounts if row.alias == scope.account_ref), None)
        if actual is None or actual.signed is not True:
            raise DomainError('account_not_signed' if actual is not None and actual.signed is False else 'account_sign_unknown')

    def snapshot(self, account_ref):
        view = self.owner.snapshot()
        if account_ref not in self.owner.selected or not view.generation:
            return ManualTradingView(reasons=('not_connected' if view.phase != 'CONNECTED' else 'accounts_not_selected',))
        prior = self.last_scopes.get(account_ref)
        scope = ManualScope('sinopac-simulation', 0, self.bundle.launch.environment, account_ref, view.generation, view.revision)
        if prior is not None and (prior.connection_generation, prior.connection_revision) == (view.generation, view.revision):
            scope = prior
        error = 'account_query_capacity' if view.phase == 'CONNECTED' and selection_over_capacity(self.owner, self.owner.selected) else self.error
        if self.service is None or account_ref not in self.bundle.engine.gateways:
            return ManualTradingView(scope, reasons=(error,))
        result = self.service.snapshot(scope)
        if error == 'reconciliation_required':
            cached = self._correction_reductions(view, account_ref)
            if cached:
                result = replace(result, correction_reductions=cached)
        if error:
            return replace(
                result,
                halted=True,
                can_prepare=False,
                can_preview=False,
                can_submit=False,
                can_test=False,
                can_mutate=False,
                reasons=tuple(sorted(set((*result.reasons, error)))),
            )
        return result

    def _correction_reductions(self, view, account):
        """Show a reduction even before the in-session notice. No refresh, adoption, callback, or financial authority."""
        facts, engine = self.notice_facts, self.bundle.engine
        state, stamp = engine.state, self._live_connected_stamp()
        if (
            not stamp
            or stamp != self.stamp
            or stamp != facts.stamp
            or facts.stamp[3] is not stamp[3]
            or stamp[:2] != (view.generation, view.revision)
            or account not in stamp[2]
            or view.environment is not Environment.BROKER_SIMULATION
            or view.error_code
            or not self.owner.query_ready
            or facts.unrecognized
            or facts.error != 'reconciliation_required'
            or engine.storage_failed
        ):
            return ()
        rows = observed_reductions(
            state, facts.observed, account, scope_tag(account, view.generation, view.revision), engine.catalog, self.owner.clock.now(), accounts=view.accounts
        )
        current = self._live_connected_stamp()
        if self.notice_facts is not facts or self.bundle.engine is not engine or engine.state is not state or current != stamp or current[3] is not stamp[3]:
            return ()
        return rows

    def handles(self, command):
        return command.action in MANUAL_ACTIONS or self.service is not None and command.action in (UiAction.RESUME, UiAction.FLATTEN, UiAction.RECONCILE)

    def connection_view(self, view, manual):
        reason = next((code for code in manual.reasons if code != 'manual_book_not_enabled'), 'manual_book_not_enabled')
        ready = (
            manual.scope is not None
            and manual.scope.environment is Environment.BROKER_SIMULATION
            and manual.scope.connection_generation == view.generation
            and manual.scope.connection_revision == view.revision
            and manual.test_status == 'PASSED'
            and manual.can_submit
        )
        if view.environment is Environment.LIVE:
            ready, reason = False, 'production_orders_disabled'
        rows = tuple(
            replace(row, state='READY' if ready else 'BLOCKED', reason='ready' if ready else reason) if row.code == 'simulation_orders' else row
            for row in view.readiness
        )
        return replace(view, readiness=rows)

    def execute(self, command):
        if command.environment is Environment.LIVE or self.bundle.launch.environment is Environment.LIVE:
            return UiReceipt(False, 'production_orders_disabled', '')
        if type(command.manual_no_admission) is not bool or command.manual_no_admission and refusal_command(command) is None:
            return UiReceipt(False, 'validation_failed', '')
        if self.service is None:
            return UiReceipt(False, self.error or 'manual_account_observation_required', '')
        if command.action is UiAction.RECONCILE:
            # The worker performs native waits. This control never falls through
            # to financial reconciliation, which cannot attest simulation funds.
            if command.expected_version != self.bundle.engine.state.version + self.bundle.version_offset:
                return UiReceipt(False, 'state_conflict', '')
            return UiReceipt(not self.error, self.error or 'ok', '')
        receipt = self.service.execute(replace(command, expected_version=command.expected_version - self.bundle.version_offset))
        confirmed = refusal_command(command)
        form = command.manual_order or command.manual_mutation if confirmed is not None else None
        result = self.service.snapshot(form.scope).last_result if form is not None and form.scope.account_ref in self.bundle.engine.gateways else None
        known = result is not None and result.outcome_known and result.scope == form.scope and result.request_id == form.request_id
        if receipt.accepted or known:
            self.last_scopes[command.account_ref] = ManualScope(
                command.context_id, command.context_epoch, command.environment, command.account_ref, command.connection_generation, command.connection_revision
            )
        return receipt

    def _materialize(self, stamp, resources):
        from quantlab.trading.application.manual_trading import ManualTradingService
        from quantlab.trading.ports.manual import ManualPriceLimit
        from .live_market import CalendarResolver
        from .provenance import compute_profile
        from .research_worker import SpawnResearchRunner

        view, selected, shared = self._accepted()
        if stamp != (view.generation, view.revision, selected, shared):
            raise DomainError('state_conflict', 'connection changed while collecting resources')
        with self.bundle.lock:
            if self.bundle.closing or self.bundle.resources_closed:
                raise DomainError('state_conflict', 'manual runtime is closing')
            retained = self.resource_store.retain(resources)
        first = resources[0]
        first_timeline = getattr(first, 'fee_timeline', None)
        if any(
            row.calendar != first.calendar
            or row.fees != first.fees
            or row.mxf_fee_per_contract != first.mxf_fee_per_contract
            or getattr(row, 'fee_timeline', None) != first_timeline
            for row in resources
        ):
            raise DomainError('capability_missing', 'one explicit calendar and fee basis required')
        accounts = {row.alias: row.native for resource in resources for row in resource.accounts}
        if set(accounts) != set(selected):
            raise DomainError('state_conflict', 'resource accounts differ from accepted selection')
        capabilities = tuple(
            replace(row, can_trade=True, short_sell=Market.INDEX_FUTURE in row.markets, day_trade=False, odd_lot=False, source=ATTEMPT_SOURCE)
            for resource in resources
            for row in resource.capabilities
        )
        markets = dict(retained.markets)
        stock = next((ref for ref in selected if markets[ref] is Market.STOCK), '')
        futures = next((ref for ref in selected if markets[ref] is Market.INDEX_FUTURE), '')
        configuration = ExecutionConfiguration(Environment.BROKER_SIMULATION, stock, futures, False, True)
        if self.adapter is not None:
            with self.port_lock:
                self.adapter.disconnect()  # Detach this consumer, never owner logout.
        adapter = ShioajiAdapter(
            shared.consumer('execution'),
            self.owner.clock,
            Environment.BROKER_SIMULATION,
            accounts,
            retained.bindings,
            capabilities,
            {ref: Decimal('60000') if markets[ref] is Market.STOCK else Decimal('40000') for ref in accounts},
            sdk_version=SDK_VERSION,
            read_only=False,
            execution_enabled=True,
            share_unit='Share',
        )
        try:
            adapter.attach_authenticated()
        except BaseException:
            adapter.disconnect()
            raise
        self.adapter, self.service = adapter, None
        self.reads, self.rounds = PositionReads(self._now, self.queries), QuoteRounds()
        self._clear_notice_facts()
        adapter.read_positions = self.reads.wanted
        self.automatic_subscription = None
        gateway = ManualExecutionGateway(adapter, self.order_fence)
        self.stream_refusals = (adapter, {})
        catalog = Catalog(tuple(row.spec for row in retained.bindings))
        engine = self.bundle.engine
        existing_engine = engine is not None
        with self.bundle.lock:
            if self.bundle.closing or self.bundle.resources_closed:
                raise DomainError('state_conflict', 'manual runtime is closing')
            if engine is None:
                journal = Ledger(self.bundle.launch.root / 'manual-trading-v2.sqlite', 'manual-sim-trading-v2', datetime.now(timezone.utc))
                try:
                    engine = TradingEngine(
                        journal,
                        self.owner.clock,
                        first.calendar,
                        catalog,
                        {ref: gateway for ref in accounts},
                        configuration=configuration,
                        fees=first.fees,
                        mxf_fee_per_contract=first.mxf_fee_per_contract,
                        fee_timeline=first_timeline,
                        fee_schedule_unreadable=bool(getattr(self.owner, 'fee_schedule_error', '')),
                        source_profile=compute_profile(),
                        research_runner=SpawnResearchRunner(),
                    )
                except BaseException:
                    journal.close()
                    adapter.disconnect()
                    raise
                self.bundle.journals = (*self.bundle.journals, journal)
        with self.bundle.lock, engine.lock:
            if self.bundle.closing or self.bundle.resources_closed:
                raise DomainError('state_conflict', 'manual runtime is closing')
            old_version = self.bundle.facade.snapshot().version + self.bundle.version_offset
            obligations = {row.account_ref for row in engine.state.manual_books}
            obligations.update(row.plan.account_ref for row in engine.state.orders)
            obligations.update(row.account_ref for row in engine.state.positions)
            if not obligations <= set(markets):
                raise DomainError('startup_workspace_incompatible', 'manual obligations lost account market facts')
            old_catalog = engine.catalog if existing_engine else None
            fees_changed = existing_engine and (engine.fees != first.fees or engine.mxf_fee_per_contract != first.mxf_fee_per_contract)
            engine.gateways = {ref: gateway for ref in set(accounts) | obligations}
            engine.manual_markets = {ref: markets[ref] for ref in engine.gateways}
            engine.configuration, engine.catalog, engine.calendar, engine.fees = configuration, catalog, first.calendar, first.fees
            engine.rollover_witnesses = ()
            engine.rollover_pending = has_calendar_mismatch(engine)
            engine.mxf_fee_per_contract = first.mxf_fee_per_contract
            engine.fee_timeline = first_timeline
            engine.fee_schedule_unreadable = bool(getattr(self.owner, 'fee_schedule_error', ''))
            if (
                fees_changed
                and not engine.storage_failed
                and not engine.state.engine_closed
                and (not engine.state.stopped or not engine.state.automatic.auto_paused)
            ):
                from quantlab.trading.application.automatic_state import pause

                engine._persist(
                    'fee_schedule_activated',
                    replace(
                        engine.state,
                        stopped=True,
                        automatic=pause(engine.state.automatic, 'reconciled_waiting_resume'),
                    ),
                )
            engine.automatic_capabilities = {row.account_ref: row for resource in resources for row in resource.capabilities}
            engine.automatic_entry_check = lambda: self._check_automatic_maintenance(engine)
            engine.contract_history = self.resource_store.first_observation
            from .official_daily_source import OfficialDailyStockSource
            from .stock_maintenance import official_expiry_dates

            engine.official_expiries = official_expiry_dates()
            engine.daily_signal_source = OfficialDailyStockSource(self.bundle.kline_store, self.owner.clock)
            engine.daily_signal_cached_only = True
            engine.daily_signal_data_views = {}
            if self.bundle.research_strategies is not None and configuration.environment is Environment.BROKER_SIMULATION:
                engine.research_model_source = self.bundle.research_strategies
            if not existing_engine:
                # A newly created engine treats retained non-stock contracts as unverified until a resource vouches for them.
                engine.unverified_automatic_margins = frozenset(
                    binding.spec.instrument_id for binding in retained.bindings if binding.spec.market is not Market.STOCK
                )
            _update_automatic_margin_sources(engine, resources)
            if self.bundle.automatic_runtime is not None:
                engine.automatic_observation_validator = self.bundle.automatic_runtime.validate_observation
                engine.automatic_entry_validator = self.bundle.automatic_runtime.validate_entry
                engine.automatic_submission_guard = self.bundle.automatic_runtime.submission_guard
                engine.automatic_owner_stamp = self.bundle.automatic_runtime.owner_stamp
            adapter.session_resolver = CalendarResolver(engine)
            adapter.quote_version = 'v1'
            if adapter.tick_stream is not None:
                adapter.tick_stream.resolver = adapter.session_resolver
            adapter.account_sequences.update({row.account_ref: row.sequence for row in engine.state.cursors if row.account_ref in accounts})
            for order in engine.state.orders:
                # An unknown submission keeps its placeholder so a later observation can still find it.
                reference = order.broker_ref or (PENDING_PREFIX + order.order_id if order.status is OrderStatus.UNKNOWN else '')
                if reference:
                    adapter.orders[order.order_id] = BrokerOrder(
                        order.order_id, order.plan, order.filled, order.average_price, order.status, reference, self.owner.clock.now()
                    )
            limits = tuple(
                ManualPriceLimit(row.instrument_id, row.lower, row.upper, row.observed_at, row.source) for resource in resources for row in resource.limits
            )
            engine.quotes.clear()  # No price survives replacement of its authenticated source.
            self.stamp = stamp
            self.protective_stamp = None
            service = ManualTradingService(
                engine, validate_scope=self.validate_scope, limits=limits, cost_source=first.fee_source, margin_source=first.margin_source
            )
            if (
                existing_engine
                and not _same_catalog(old_catalog, catalog)
                and not engine.storage_failed
                and not engine.state.engine_closed
                and not engine.state.automatic.auto_paused
            ):
                from quantlab.trading.application.automatic import pause_automatic

                pause_automatic(engine, 'manual_restarted')
            obs_at = max(binding.spec.effective_at for binding in retained.bindings)
            if not self._observed_bases or self._observed_bases[-1] != (obs_at, first.calendar):
                self._observed_bases = [*self._observed_bases[-63:], (obs_at, first.calendar)]
            self.bundle.version_offset = max(self.bundle.version_offset, old_version + 1 - engine.state.version)
            self.bundle.engine, self.bundle.facade = engine, LocalFacade(engine)
            self.service, self.adapter = service, adapter
        self.rollover.reset()

    def _resources(self, selected):
        try:
            if (
                self.owner.resource_factory is None
                and self.bundle.engine is not None
                and any(row.parameters is not None for row in self.bundle.engine.state.strategies)
            ):
                from .sinopac_resources import generated_resources

                future_accounts = {
                    row.form.account_ref for row in self.bundle.engine.state.strategies if row.parameters is not None and row.form.market is Market.INDEX_FUTURE
                }
                return tuple(generated_resources(self.owner, ref, include_next=ref in future_accounts) for ref in selected)
            return tuple(self.owner.resources(ref) for ref in selected)
        except DomainError:
            raise
        except Exception:
            # The injected resource port crosses SDK/public-source IO. Raw
            # provider diagnostics must not become a UI or wire payload.
            raise DomainError('instrument_unresolved', 'broker resource observation unavailable') from None

    def _renew_facts(self, stamp, resources):
        from quantlab.trading.ports.manual import ManualPriceLimit

        engine = self.bundle.engine
        first_timeline = getattr(resources[0], 'fee_timeline', None)
        if any(getattr(resource, 'fee_timeline', None) != first_timeline for resource in resources):
            raise DomainError('capability_missing', 'one explicit calendar and fee basis required')
        bindings = {row.spec.instrument_id: row for resource in resources for row in resource.bindings}
        changed = any(
            resource.calendar != engine.calendar or resource.fees != engine.fees or resource.mxf_fee_per_contract != engine.mxf_fee_per_contract
            for resource in resources
        )
        for key, row in bindings.items():
            old = self.adapter.bindings.get(key)
            if old is None or row.sdk_code != old.sdk_code or replace(row.spec, effective_at=old.spec.effective_at) != old.spec:
                changed = True
                break
            grid = replace(row.stock_grid, as_of=old.stock_grid.as_of) if row.stock_grid is not None and old.stock_grid is not None else row.stock_grid
            if grid != old.stock_grid:
                changed = True
                break
        if changed:
            self._materialize(stamp, resources)
            return
        current, selected, shared = self._accepted()
        if stamp != (current.generation, current.revision, selected, shared):
            raise DomainError('state_conflict', 'resource renewal belongs to an obsolete session')
        with engine.lock:
            engine.fee_timeline = first_timeline
            engine.fee_schedule_unreadable = bool(getattr(self.owner, 'fee_schedule_error', ''))
            _update_automatic_margin_sources(engine, resources)
            for resource in resources:
                for row in resource.capabilities:
                    self.adapter.capabilities[row.account_ref] = replace(
                        row, can_trade=True, short_sell=Market.INDEX_FUTURE in row.markets, day_trade=False, odd_lot=False, source=ATTEMPT_SOURCE
                    )
                    engine.automatic_capabilities[row.account_ref] = row
                for row in resource.bindings:
                    self.adapter.bindings[row.spec.instrument_id] = replace(row, spec=engine.catalog.resolve(row.spec.instrument_id))
                for row in resource.limits:
                    self.service.limits[row.instrument_id] = ManualPriceLimit(row.instrument_id, row.lower, row.upper, row.observed_at, row.source)

    def _failed(self, code, *, validated_stamp=None):
        self.protective_stamp = None
        self.error = code
        self.facts_awake.set()
        engine = self.bundle.engine
        if engine is not None:
            proven = getattr(engine, 'manual_protective_observations', {}) if validated_stamp is not None else {}
            self.reads.doubt(ref for ref in tuple(engine.gateways) if ref not in proven)
        with self.bundle.lock:
            if self.service is not None and not self.bundle.closing:
                engine = self.bundle.engine
                if validated_stamp is not None and self.service.protective_batch_failed and engine is self.service.engine:
                    with engine.lock, self.owner.lock:
                        current = self.owner.snapshot()
                        if (
                            self.bundle.sinopac_connection is self.owner
                            and current.phase == 'CONNECTED'
                            and self.owner.query_ready
                            and validated_stamp == self.stamp == (current.generation, current.revision, tuple(sorted(self.owner.selected)), self.owner.shared)
                            and engine.manual_protective_observations
                        ):
                            self.protective_stamp = validated_stamp
                            return
                try:
                    self.service.adopt(())
                except DomainError:
                    pass  # The service durably latches the unknown observation.

    def _quote_refused(self, instrument_id, error):
        """Without a quote nothing is entered or stopped, so the reason belongs in the log. A closed session is no fault."""
        key = f'{instrument_id} {error.code}'
        if error.code != 'session_closed' and monotonic() - self.logged.get(key, float('-inf')) >= _REPEATED_REFUSAL_LOG_SECONDS:
            self.logged[key] = monotonic()
            logger.warning('Quote refused: %s %s (%s)', instrument_id, error.code, error.detail)  # the detail is never vendor text

    def _warn(self, key, message, *values):
        if monotonic() - self.logged.get(key, float('-inf')) >= _REPEATED_REFUSAL_LOG_SECONDS:
            self.logged[key] = monotonic()
            logger.warning(message, *values)

    def quote_bytes_ahead(self, now):
        return engine_bytes_ahead(now, *self.quote_load)

    def wake_facts(self):
        """A command of the user needs account facts of now. Out of the watch they may be resting: ask for them and wait a moment."""
        if self.adapter is not None:
            self.reads.wanted_until = self.owner.clock.now() + WANTED
            self.facts_awake.wait(_WAKE_SECONDS)

    def _begin_round(self, engine, instruments):
        """Called under the engine lock. What the account queries and the quotes of this round are decided from."""
        state, local, held = engine.state, {}, set()
        for ref in engine.gateways:
            working = tuple((row.order_id, row.status, row.filled) for row in state.orders if row.plan.account_ref == ref and row.status in ACTIVE)
            lots = tuple((row.lot_id, row.quantity) for row in state.positions if row.account_ref == ref and row.quantity)
            local[ref] = sum(row.plan.account_ref == ref for row in state.orders), working, lots
        held.update(row.plan.instrument_id for row in state.orders if row.status in ACTIVE)
        held.update(row.instrument_id for row in state.positions if row.quantity)
        futures = frozenset(ref for ref in engine.gateways if engine.manual_markets.get(ref) is not Market.STOCK)
        self.reads.begin(local, futures, held=bool(held))
        self.quote_load = len(instruments), len(held)
        if self.reads.pace is None and watched(self.owner.clock.now()):
            self._warn('account queries', 'Futures account queries of today are nearly used up (%s left): no new positions', self.reads.queries.left())
        return frozenset(held)

    @staticmethod
    def _stream_priority(engine, instruments, held):
        # At most the front and next eligible contract for each active near-month
        # rule; neither an unrelated future nor a disabled strategy gets priority.
        active = set()
        roots = set()
        for row in engine.state.strategies:
            if row.state != 'ACTIVE':
                continue
            active.update((row.form.instrument_id, row.form.roll_contract_id))
            if row.parameters is not None and row.parameters.instrument_rule in ('MXF_NEAR', 'TMF_NEAR'):
                roots.add(row.parameters.instrument_rule[:3])
        for root in roots:
            candidates = (
                spec
                for spec in engine.catalog.instruments
                if spec.market is Market.INDEX_FUTURE
                and spec.expiry is not None
                and spec.expiry >= engine.state.trading_day
                and (product := index_future_product(spec)) is not None
                and product.root == root
            )
            active.update(spec.instrument_id for spec in sorted(candidates, key=lambda spec: (spec.expiry, spec.instrument_id))[:2])
        available = set(instruments)
        return tuple(sorted(held - available)) + tuple(sorted(instruments, key=lambda code: 0 if code in held else 1 if code in active else 2))

    def pump_quotes(self, engine):
        """The coordinator reads only this connection's latest quotes, before checking exits.

        No account query, subscription or snapshot here. Missing/invalid market
        data explicitly withdraws prior prices; an unhealthy observation remains
        market-only and cannot authorize an order.
        """
        if engine.configuration.environment is not Environment.BROKER_SIMULATION:
            return
        with self.bundle.lock, engine.lock, self.owner.lock:
            if engine is not self.bundle.engine or self.bundle.manual_runtime is not self:
                return
            adapter, stamp = self.adapter, self.stamp
            if adapter is None or stamp is None or not adapter.connected or stamp != self._live_connected_stamp():
                engine.quotes.clear()
                return
            instruments = tuple(row.instrument_id for row in engine.catalog.instruments)
            notice_before = self.notice_facts
            try:
                self._pump_quotes_locked(engine, adapter, stamp, instruments)
            except DomainError as error:
                # An engine refusal used to pass through refresh's failure
                # path. The coordinator must not merely continue with earlier
                # admission authority. Halt through the same existing service
                # while these reentrant locks still exclude all commands.
                self._coordinator_quote_fault = object()
                self._failed(error.code)
                self._record_notice_error(error.code, expected_stamp=stamp, expected_facts=notice_before)
                self._warn(error.code, 'Broker facts refused: %s', error.code)
                raise

    def notice_book_activity(self, engine, stamp, instrument_ids):
        """Non-executable evidence of current market book activity for notices.

        Like the rest of the reader, never take an engine/owner lock or query
        the SDK. The same published owner and live adapter must surround the
        short quote-cache read; no seed, price or observation is refreshed.
        """
        adapter, service = self.adapter, self.service
        if (
            service is None
            or engine is not service.engine
            or engine is not self.bundle.engine
            or engine.configuration.environment is not Environment.BROKER_SIMULATION
            or self.stamp is None
            or stamp != self.stamp
            or stamp != self._live_connected_stamp()
            or adapter is None
            or not adapter.connected
        ):
            return {}
        read_activity = getattr(adapter, 'quote_book_activity', None)
        rows = read_activity(instrument_ids) if callable(read_activity) else {}
        if (
            not isinstance(rows, dict)
            or service is not self.service
            or adapter is not self.adapter
            or not adapter.connected
            or engine is not self.bundle.engine
            or stamp != self.stamp
            or stamp != self._live_connected_stamp()
        ):
            return {}
        return rows

    def _note_older_trade(self, adapter, stamp, code, prior, answer, older_at):
        """The original deduplicated stale-source diagnostic, not a refusal.

        An older native trade can be dropped by QuoteJoin before reaching
        engine.quote. Only an actual rejected trade in this same physical
        source/session can replace the old diagnostic from snapshot polling.
        """
        if not (
            isinstance(older_at, datetime)
            and older_at.utcoffset() is not None
            and isinstance(prior, Quote)
            and isinstance(answer, Quote)
            and prior.instrument_id == answer.instrument_id == code
            and prior.source == answer.source == 'SHIOAJI'
            and prior.quality == answer.quality == 'VERIFIED'
            and older_at < prior.source_at <= answer.source_at
            and adapter is self.adapter
            and adapter.connected
            and stamp == self.stamp == self._live_connected_stamp()
            and adapter.session_resolver is not None
        ):
            return
        try:
            resolver, now = adapter.session_resolver, self._now()
            session = prior.trade_date, prior.session
            if (
                prior.received_at > now
                or session != (answer.trade_date, answer.session)
                or resolver.session_at(code, older_at) != session
                or resolver.session_at(code, now) != session
            ):
                return
        except DomainError:
            return
        if adapter is self.adapter and adapter.connected and stamp == self.stamp == self._live_connected_stamp():
            self._quote_refused(code, DomainError('stale_quote', 'older than the quote before it'))

    def _pump_quotes_locked(self, engine, adapter, stamp, instruments, *, market_only=False, deadline=None):
        source, rejected = self.stream_refusals
        failures = frozenset(rejected) if source is adapter else frozenset()
        try:
            answers = adapter.stream_quotes(instruments)
        except DomainError:
            engine.quotes.clear()  # no trustworthy result from this batch
            raise
        # Diagnostics may be unavailable independently of the executable
        # result. An error here cannot defer or authorize execution.
        try:
            older_trades = adapter.drain_quote_older_trades(instruments)
            if not isinstance(older_trades, dict):
                older_trades = {}
        except Exception:
            older_trades = {}
        refusals = {}
        for code in instruments:
            if deadline is not None and monotonic() >= deadline:
                raise DomainError('manual_account_observation_required', 'bounded manual observation deadline')
            if not adapter.connected:
                engine.quotes.clear()
                return
            answer = rejected[code] if code in failures else answers.get(code)
            if answer is None or isinstance(answer, DomainError):
                engine.quotes.pop(code, None)
                if isinstance(answer, DomainError):
                    refusals[code] = LIMIT_LOCKED if isinstance(answer, OneSidedQuote) else answer.code
                    self._quote_refused(code, answer)
                continue
            prior = engine.quotes.get(code)
            if code in older_trades:
                try:
                    self._note_older_trade(adapter, stamp, code, prior, answer, older_trades[code])
                except Exception:
                    pass  # Non-executable diagnostic failures never delay normal protection.
            if prior == answer:
                continue  # neither a new decision nor a new timestamp
            if prior is not None and answer.source_at < prior.source_at:
                self._quote_refused(code, DomainError('stale_quote', 'older than the quote before it'))
                continue
            if deadline is not None and monotonic() >= deadline:
                raise DomainError('manual_account_observation_required', 'bounded manual observation deadline')
            try:
                if market_only or self.error:
                    engine.remember_quote(answer)
                else:
                    engine.quote(answer)
            except DomainError:
                # Do not leave a prior (or partially accepted) price for the
                # instrument whose engine ingestion was refused.
                engine.quotes.pop(code, None)
                raise
        prior = self.notice_facts
        if prior.stamp != stamp or prior.quote_refusals != refusals or prior.subscription_failures != failures:
            self._publish_notice_facts(stamp, quote_refusals=refusals, subscription_failures=failures)

    def _running(self, adapter, instrument_id):
        """Its session is running, about to open or just over, by the calendar that decides whether a quote is accepted."""
        now = self.owner.clock.now()
        if adapter.session_resolver is None:
            return True  # the adapter itself refuses the quote and says why
        for moment in (now, now + _AROUND_SESSION, now - _AROUND_SESSION):
            try:
                adapter.session_resolver.session_at(instrument_id, moment)
                return True
            except DomainError:
                continue
        return False

    def _ask_quotes(self, adapter, instruments, held, refusals=None):
        """At most one query a round. An answer without any row is no error of the broker, so it is written down here."""
        asked, alone = self.rounds.choose(instruments, held, lambda key: self._running(adapter, key), self.owner.clock.now())
        if not asked:
            return ()
        try:
            # A single retry must prove the contract code just like a joint answer.
            answers = adapter.latest_many(asked)
        except DomainError as error:
            answers = dict.fromkeys(asked, error)
        else:
            if adapter.quotes_empty:
                self._warn('no quotes', 'Quotes: an empty answer for %s contracts; the daily market-data allowance may be used up', len(asked))
        if not alone:
            self.rounds.answered(answers)
        quotes = []
        for instrument_id, answer in answers.items():
            if isinstance(answer, DomainError):
                if refusals is not None:
                    refusals[instrument_id] = LIMIT_LOCKED if isinstance(answer, OneSidedQuote) else answer.code
                self._quote_refused(instrument_id, answer)
            else:
                if refusals is not None:
                    refusals.pop(instrument_id, None)
                if answer is not None:
                    quotes.append(answer)
        return quotes

    def _clear_notice_facts(self):
        with self._notice_lock:
            facts = _NoticeFacts(error=self.error)
            self.notice_facts = facts
            self.quote_refusals = {}
            self.observed = facts.observed
            self.unrecognized = facts.unrecognized

    def _publish_notice_facts(
        self, stamp, *, observed=None, quote_refusals=None, unrecognized=None, error=None, adopted_as_of=None, subscription_failures=None
    ):
        """Called only under bundle/engine/owner locks after deadline and owner/selection re-verification."""
        with self._notice_lock:
            prior = self.notice_facts
            same = prior.stamp == stamp
            next_observed = prior.observed if observed is None and same else () if observed is None else observed
            next_refusals = (
                prior.quote_refusals
                if quote_refusals is None and same
                else _EMPTY_REFUSALS
                if quote_refusals is None
                else MappingProxyType(dict(quote_refusals))
            )
            next_unrecognized = prior.unrecognized if unrecognized is None and same else False if unrecognized is None else unrecognized
            next_error = prior.error if error is None and same else '' if error is None else error
            next_adopted = (
                prior.adopted_as_of if adopted_as_of is None and same else _EMPTY_ADOPTED if adopted_as_of is None else MappingProxyType(dict(adopted_as_of))
            )
            next_failures = (prior.subscription_failures if same else frozenset()) if subscription_failures is None else subscription_failures
            # A cache-only quote update must not veto an in-flight real account
            # error. Any *account* publication, even of equal facts, gets a new fence.
            market_only = same and observed is unrecognized is error is adopted_as_of is None
            fence = prior.account_publication if market_only else object()
            facts = _NoticeFacts(stamp, next_observed, next_refusals, next_unrecognized, next_error, next_adopted, next_failures, fence)
            self.notice_facts = facts
            self.quote_refusals = dict(next_refusals)
            self.observed = next_observed
            self.unrecognized = next_unrecognized

    def _live_connected_stamp(self):
        """Read the owner's already-published immutable view coherently without locks or maintenance I/O."""
        owner = self.owner
        for _ in range(3):
            if self.bundle.closing or getattr(self.bundle, 'resources_closed', False) or self.bundle.sinopac_connection is not owner:
                return None
            if getattr(owner, 'closed', False):
                return None
            view = getattr(owner, '_view', None)
            if view is None:
                return None
            raw_selected = getattr(owner, 'selected', None)
            selected = None if raw_selected is None else tuple(sorted(raw_selected))
            session = getattr(owner, 'session', None)
            shared = getattr(owner, 'shared', None)
            connected = bool(session.connected) if session is not None else False
            callback_errors = bool(shared.callback_errors) if shared is not None else False
            cur_selected = getattr(owner, 'selected', None)
            cur_session = getattr(owner, 'session', None)
            cur_shared = getattr(owner, 'shared', None)
            if (
                not self.bundle.closing
                and not getattr(self.bundle, 'resources_closed', False)
                and self.bundle.sinopac_connection is owner
                and not getattr(owner, 'closed', False)
                and getattr(owner, '_view', None) is view
                and (None if cur_selected is None else tuple(sorted(cur_selected))) == selected
                and cur_session is session
                and cur_shared is shared
                and (bool(cur_session.connected) if cur_session is not None else False) == connected
                and (bool(cur_shared.callback_errors) if cur_shared is not None else False) == callback_errors
            ):
                if view.phase != 'CONNECTED' or not connected or callback_errors or selected is None:
                    return None
                return (view.generation, view.revision, selected, shared)
        return None

    def _record_notice_error(self, code, *, expected_stamp=None, expected_facts=None):
        """Record a transient error on already-validated notice_facts for the current owner only.

        Never acquires bundle.lock or owner.lock and never calls owner.snapshot() / maintenance I/O,
        keeping STOP admission independent of slow owner I/O while preventing stale errors from
        overwriting newer publications or new owner generations.
        """
        if self.notice_facts.stamp is None:
            return
        with self._notice_lock:
            prior = self.notice_facts
            if prior.stamp is None or prior.stamp != self.stamp:
                return
            if expected_facts is not None and prior.account_publication is not expected_facts.account_publication:
                return
            if expected_stamp is not None and prior.stamp != expected_stamp:
                return
            if self._live_connected_stamp() != prior.stamp:
                return
            updated = replace(prior, error=code, adopted_as_of=_EMPTY_ADOPTED, account_publication=object())
            if self._live_connected_stamp() != prior.stamp:
                return
            self.notice_facts = updated

    def query_failed(self):
        """An unexpected fault proves nothing about the account: halt until a later refresh succeeds."""
        prior_facts = self.notice_facts
        self._failed('operation_failed')
        self._record_notice_error('operation_failed', expected_facts=prior_facts)

    def refresh(self):
        if not self.refresh_lock.acquire(blocking=False):
            return
        initial_facts = self.notice_facts
        stamp = None
        validated_stamp = None
        failed = False
        post_lock_discarded = False
        published_error = False
        try:
            deadline = monotonic() + 8.0
            view, selected, shared = self._accepted()
            stamp = view.generation, view.revision, selected, shared
            if stamp != self.stamp:
                self._materialize(stamp, self._resources(selected))
            elif (
                any(row.expires_at <= self.owner.clock.now() for row in self.adapter.capabilities.values())
                or (
                    self.bundle.engine is not None
                    and getattr(self.owner, 'fee_timeline', _NO_TIMELINE) is not _NO_TIMELINE
                    and self.bundle.engine.fee_timeline != self.owner.fee_timeline
                )
                or (
                    self.owner.resource_factory is None
                    and any(row.parameters is not None and row.form.market is Market.INDEX_FUTURE for row in self.bundle.engine.state.strategies)
                    and _needs_next_future(self.bundle.engine.catalog.instruments)
                )
            ):
                self._renew_facts(stamp, self._resources(selected))
            self.rollover.sync()
            engine, adapter, service = self.bundle.engine, self.adapter, self.service
            with engine.lock:
                engine.fee_schedule_unreadable = bool(getattr(self.owner, 'fee_schedule_error', ''))
                cursors = {row.account_ref: row.sequence for row in engine.state.cursors}
                instruments = tuple(row.instrument_id for row in engine.catalog.instruments)
                observed_version = engine.state.version
                quote_fault = self._coordinator_quote_fault
                automatic_futures = (
                    tuple(spec.instrument_id for spec in engine.catalog.instruments if spec.market is Market.INDEX_FUTURE)
                    if any(row.parameters is not None and row.form.market is Market.INDEX_FUTURE for row in engine.state.strategies)
                    else ()
                )
                held = self._begin_round(engine, instruments)
                priority = self._stream_priority(engine, instruments, held)
                accounts = tuple(engine.gateways)
            # Every wait below runs outside the writer and composition locks.
            observations = []
            observation_error = None
            rejected = adapter.sync_quote_streams(priority, protected=held)
            self.stream_refusals = (adapter, rejected)
            if monotonic() >= deadline:
                raise DomainError('manual_account_observation_required', 'bounded manual observation deadline')
            adapter.bootstrap_quotes(tuple(code for code in priority if code not in rejected), deadline=deadline)
            if automatic_futures and self.automatic_subscription != automatic_futures:
                # Bar acquisition is independent of the account observation.
                # Never roll back a protected tick lease for an unrelated failure.
                active = set(self.automatic_subscription or ())
                for key in priority:
                    if key not in automatic_futures or key in active or key in rejected:
                        continue
                    if monotonic() >= deadline:
                        raise DomainError('manual_account_observation_required', 'bounded manual observation deadline')
                    try:
                        if not adapter.subscribe((key,)).active:
                            raise DomainError('market_data_not_connected')
                    except DomainError as error:
                        self._warn(('bars', key), 'Minute stream refused for %s (%s)', key, error.code)
                        self.bundle.automatic_runtime.market_gap()
                    else:
                        active.add(key)
                self.automatic_subscription = tuple(key for key in automatic_futures if key in active)
            projection = _ObservationRound(
                adapter,
                self.order_fence,
                current=lambda: self.adapter is adapter and self._live_connected_stamp() == stamp,
                deadline=deadline,
            )
            try:
                for ref in accounts:
                    if monotonic() >= deadline:
                        raise DomainError('manual_account_observation_required', 'bounded manual observation deadline')
                    observations.append(projection.reader.observe_manual(ref, cursors.get(ref, 0)))
            except DomainError as error:
                observation_error = error
            finally:
                # The actual read was spent; even on timeout or discard its failure
                # must not resurrect an earlier position cache.
                projection.invalidate_failed_positions()
            current, current_selected, current_shared = self._accepted()
            if stamp != (current.generation, current.revision, current_selected, current_shared):
                raise DomainError('state_conflict', 'observation belongs to an obsolete owner')
            if monotonic() >= deadline:
                raise DomainError('manual_account_observation_required', 'bounded manual observation deadline')
            if projection.obsolete or quote_fault is not self._coordinator_quote_fault:
                return  # A new command, connection or writer refusal superseded this read.
            if observation_error is not None:
                with self.bundle.lock:
                    if self.bundle.closing:
                        return
                # Fail closed outside the bundle/engine/owner locks before touching market-only quote caches.
                self._failed(observation_error.code)
                failed = True
                if monotonic() < deadline:
                    with self.bundle.lock, engine.lock, self.owner.lock:
                        if self.bundle.closing:
                            return
                        if monotonic() >= deadline:
                            post_lock_discarded = True
                            raise observation_error
                        current, current_selected, current_shared = self._accepted()
                        if (
                            self.bundle.engine is not engine
                            or self.bundle.sinopac_connection is not self.owner
                            or service is not self.service
                            or adapter is not self.adapter
                            or stamp != (current.generation, current.revision, current_selected, current_shared)
                        ):
                            post_lock_discarded = True
                            raise DomainError('state_conflict')
                        try:
                            self._pump_quotes_locked(engine, adapter, stamp, instruments, market_only=True, deadline=deadline)
                        except DomainError:
                            if monotonic() >= deadline:
                                post_lock_discarded = True
                            raise
                        if monotonic() >= deadline:
                            post_lock_discarded = True
                            raise observation_error
                        self._publish_notice_facts(
                            stamp,
                            unrecognized=observation_error.detail == UNRESOLVED_POSITION,
                            error=observation_error.code,
                            adopted_as_of=_EMPTY_ADOPTED,
                        )
                        published_error = True
                else:
                    post_lock_discarded = True
                raise observation_error
            with self.bundle.lock, engine.lock, self.owner.lock:
                if self.bundle.closing:
                    return
                if monotonic() >= deadline:
                    post_lock_discarded = True
                    raise DomainError('manual_account_observation_required', 'bounded manual observation deadline')
                current, current_selected, current_shared = self._accepted()
                if (
                    self.bundle.engine is not engine
                    or self.bundle.sinopac_connection is not self.owner
                    or service is not self.service
                    or adapter is not self.adapter
                    or stamp != (current.generation, current.revision, current_selected, current_shared)
                ):
                    post_lock_discarded = True
                    raise DomainError('state_conflict')
                if engine.state.version != observed_version or quote_fault is not self._coordinator_quote_fault:
                    engine.manual_protective_observations = {}
                    return  # A command committed after collection began; refresh again.
                if not projection.publish():
                    engine.manual_protective_observations = {}
                    return  # A gateway write or correction mapping superseded this batch.
                try:
                    self._pump_quotes_locked(engine, adapter, stamp, instruments, deadline=deadline)
                except DomainError:
                    if monotonic() >= deadline:
                        post_lock_discarded = True
                    raise
                if monotonic() >= deadline:
                    post_lock_discarded = True
                    raise DomainError('manual_account_observation_required', 'bounded manual observation deadline')
                now = self.owner.clock.now()
                if any((now - row.as_of).total_seconds() > _USABLE_SECONDS for row in observations):
                    # Nothing has changed since and the next read is not due. The engine keeps what it adopted last, and every
                    # rule that needs facts of now refuses it for its age. An error stays until the next read clears it.
                    self._publish_notice_facts(
                        stamp,
                        observed=tuple(observations),
                        unrecognized=False,
                    )
                    self.facts_awake.clear()
                    return
                self.facts_awake.set()
                try:
                    service.adopt(tuple(observations))
                except DomainError as adopt_error:
                    self._publish_notice_facts(
                        stamp,
                        observed=tuple(observations),
                        unrecognized=False,
                        error=adopt_error.code,
                        adopted_as_of=_EMPTY_ADOPTED,
                    )
                    published_error = True
                    if service.protective_batch_failed:
                        validated_stamp = stamp
                    raise
                self._publish_notice_facts(
                    stamp,
                    observed=tuple(observations),
                    unrecognized=False,
                    error='',
                    adopted_as_of={ref: row.as_of for ref, row in engine.manual_observations.items()},
                )
                # Complete the healthy publication in the same writer turn.
                # A subsequent coordinator refusal must not be cleared here.
                self.protective_stamp = None
                self.error = ''
                self.reads.settled()
            self.rollover.sync()
        except DomainError as error:
            if monotonic() - self.logged.get(error.code, float('-inf')) >= _REPEATED_REFUSAL_LOG_SECONDS:  # this runs twice a second
                self.logged[error.code] = monotonic()
                # The detail of the other codes may name an account.
                logger.warning('Broker facts refused: %s %s', error.code, error.detail if error.code == 'classification_unavailable' else '')
            if not failed:
                self._failed(error.code, validated_stamp=validated_stamp)
            if not published_error and not post_lock_discarded and error.code != 'state_conflict':
                self._record_notice_error(error.code, expected_stamp=stamp, expected_facts=initial_facts)
        except (OSError, sqlite3.Error):
            self._failed('journal_failed')
            self._record_notice_error('journal_failed', expected_stamp=stamp, expected_facts=initial_facts)
        finally:
            self.refresh_lock.release()
