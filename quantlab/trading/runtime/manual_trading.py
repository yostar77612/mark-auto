"""One manual SIM engine on the authenticated owner; no strategy scheduling.

Only the query worker discovers resources and collects native observations.
Snapshots and command scope validation never query the SDK or broker finances.
"""

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from functools import cached_property
import logging
from threading import Event, Lock
from time import monotonic
import sqlite3
from zoneinfo import ZoneInfo

from quantlab.trading.adapters.shioaji.gateway import PENDING_PREFIX, ShioajiAdapter
from quantlab.trading.adapters.shioaji.sdk import SDK_VERSION
from quantlab.trading.adapters.storage.ledger import Ledger
from quantlab.trading.adapters.storage.market_traffic_store import AccountQueryStore
from quantlab.trading.application.account_queries import WANTED, AccountQueries, PositionReads
from quantlab.trading.application.context import Catalog, ExecutionConfiguration
from quantlab.trading.application.contracts import UiAction, UiReceipt
from quantlab.trading.application.engine import TradingEngine
from quantlab.trading.application.facade import LocalFacade
from quantlab.trading.application.manual_contracts import ManualScope, ManualTradingView
from quantlab.trading.application.manual_routing import refusal_command
from quantlab.trading.application.quote_rounds import QuoteRounds
from quantlab.trading.application.state import ACTIVE
from quantlab.trading.domain.account_quota import watched
from quantlab.trading.domain.market_quota import engine_bytes_ahead
from quantlab.trading.domain.models import Environment, Market, OrderStatus
from quantlab.trading.domain.strategy import index_future_product
from quantlab.trading.domain.validation import DomainError
from quantlab.trading.ports.contracts import BrokerOrder
from .manual_resources import ManualResourceStore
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


class ManualExecutionGateway:
    """Serialize adapter cache mutation; financial observations stay unavailable."""

    def __init__(self, adapter, lock):
        self.adapter, self.lock = adapter, lock

    def inspect(self, account_ref):
        return self.adapter.inspect(account_ref)

    def submit(self, plan, local_order_id):
        with self.lock:
            return self.adapter.submit(plan, local_order_id)

    def cancel(self, local_order_id):
        with self.lock:
            return self.adapter.cancel(local_order_id)

    def amend(self, local_order_id, price, quantity=None):
        with self.lock:
            return self.adapter.amend(local_order_id, price, quantity)

    def adopt_order(self, local_order_id, broker_order_ref):
        with self.lock:
            self.adapter.adopt_order(local_order_id, broker_order_ref)

    def release_unsent(self, local_order_id):
        with self.lock:
            self.adapter.release_unsent(local_order_id)

    def snapshot(self, account_ref):
        raise DomainError('manual_account_observation_required', 'simulation financial facts remain unavailable')

    def refresh(self, account_ref):
        raise DomainError('manual_account_observation_required', 'use account-scoped manual observations')

    def events(self, account_ref, after_sequence=0):
        raise DomainError('manual_account_observation_required', 'use the complete manual observation batch')

    def disconnect(self):
        with self.lock:
            self.adapter.disconnect()


class ManualRuntime:
    def __init__(self, bundle):
        self.bundle, self.owner = bundle, bundle.sinopac_connection
        self.service = self.adapter = self.stamp = None
        self.error = 'not_connected'
        self.logged: dict[str, float] = {}  # when each code was last written to the log
        self.protective_stamp = None
        self.last_scopes = {}
        self.refresh_lock = Lock()
        self.port_lock = Lock()
        self.automatic_subscription = None
        self.resource_store = ManualResourceStore(bundle)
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
            self.owner.maintenance.pre_open(
                engine.calendar,
                self.owner.clock.now().astimezone(ZoneInfo('Asia/Taipei')).date(),
                self.owner.configuration.key_ref,
                futures_required=any(market is Market.INDEX_FUTURE for market in engine.manual_markets.values()),
            ).require_automatic_entry()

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
        if any(row.calendar != first.calendar or row.fees != first.fees for row in resources):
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
        adapter.read_positions = self.reads.wanted
        self.automatic_subscription = None
        gateway = ManualExecutionGateway(adapter, self.port_lock)
        catalog = Catalog(tuple(row.spec for row in retained.bindings))
        engine = self.bundle.engine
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
            engine.gateways = {ref: gateway for ref in set(accounts) | obligations}
            engine.manual_markets = {ref: markets[ref] for ref in engine.gateways}
            engine.configuration, engine.catalog, engine.calendar, engine.fees = configuration, catalog, first.calendar, first.fees
            engine.mxf_fee_per_contract = first.mxf_fee_per_contract
            engine.automatic_capabilities = {row.account_ref: row for resource in resources for row in resource.capabilities}
            engine.automatic_entry_check = lambda: self._check_automatic_maintenance(engine)
            from .official_daily_source import OfficialDailyStockSource
            from .stock_maintenance import official_expiry_dates

            engine.official_expiries = official_expiry_dates()
            engine.daily_signal_source = OfficialDailyStockSource(self.bundle.kline_store, self.owner.clock)
            engine.daily_signal_cached_only = True
            engine.daily_signal_data_views = {}
            if self.bundle.research_strategies is not None and configuration.environment is Environment.BROKER_SIMULATION:
                engine.research_model_source = self.bundle.research_strategies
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
            self.stamp = stamp
            self.protective_stamp = None
            service = ManualTradingService(
                engine, validate_scope=self.validate_scope, limits=limits, cost_source=first.fee_source, margin_source=first.margin_source
            )
            self.bundle.version_offset = max(self.bundle.version_offset, old_version + 1 - engine.state.version)
            self.bundle.engine, self.bundle.facade = engine, LocalFacade(engine)
            self.service, self.adapter = service, adapter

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

    def _ask_quotes(self, adapter, instruments, held):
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
                self._quote_refused(instrument_id, answer)
            elif answer is not None:
                quotes.append(answer)
        return quotes

    def query_failed(self):
        """An unexpected fault proves nothing about the account: halt until a later refresh succeeds."""
        self._failed('operation_failed')

    def refresh(self):
        if not self.refresh_lock.acquire(blocking=False):
            return
        validated_stamp = None
        failed = False
        try:
            deadline = monotonic() + 8.0
            view, selected, shared = self._accepted()
            stamp = view.generation, view.revision, selected, shared
            if stamp != self.stamp:
                self._materialize(stamp, self._resources(selected))
            elif any(row.expires_at <= self.owner.clock.now() for row in self.adapter.capabilities.values()) or (
                self.owner.resource_factory is None
                and any(row.parameters is not None and row.form.market is Market.INDEX_FUTURE for row in self.bundle.engine.state.strategies)
                and _needs_next_future(self.bundle.engine.catalog.instruments)
            ):
                self._renew_facts(stamp, self._resources(selected))
            engine, adapter, service = self.bundle.engine, self.adapter, self.service
            with engine.lock:
                cursors = {row.account_ref: row.sequence for row in engine.state.cursors}
                instruments = tuple(row.instrument_id for row in engine.catalog.instruments)
                observed_version = engine.state.version
                automatic_futures = (
                    tuple(spec.instrument_id for spec in engine.catalog.instruments if spec.market is Market.INDEX_FUTURE)
                    if any(row.parameters is not None and row.form.market is Market.INDEX_FUTURE for row in engine.state.strategies)
                    else ()
                )
                held = self._begin_round(engine, instruments)
            # Every wait below runs outside the writer and composition locks.
            observations = []
            observation_error = None
            with self.port_lock:
                if automatic_futures and self.automatic_subscription != automatic_futures:
                    receipt = adapter.subscribe(automatic_futures)
                    if not receipt.active:
                        raise DomainError('market_data_not_connected')
                    self.automatic_subscription = automatic_futures
                try:
                    for ref in engine.gateways:
                        if monotonic() >= deadline:
                            raise DomainError('manual_account_observation_required', 'bounded manual observation deadline')
                        observations.append(adapter.observe_manual(ref, cursors.get(ref, 0)))
                except DomainError as error:
                    observation_error = error
                if monotonic() >= deadline:
                    raise DomainError('manual_account_observation_required', 'bounded manual observation deadline')
                quotes = self._ask_quotes(adapter, instruments, held)
            current, current_selected, current_shared = self._accepted()
            if stamp != (current.generation, current.revision, current_selected, current_shared):
                raise DomainError('state_conflict', 'observation belongs to an obsolete owner')
            if monotonic() >= deadline:
                raise DomainError('manual_account_observation_required', 'bounded manual observation deadline')
            if observation_error is not None:
                with self.bundle.lock:
                    if self.bundle.closing:
                        return
                # Fail closed outside the bundle/engine/owner locks before touching market-only quote caches.
                self._failed(observation_error.code)
                failed = True
                if quotes and monotonic() < deadline:
                    with self.bundle.lock, engine.lock, self.owner.lock:
                        if self.bundle.closing:
                            return
                        if monotonic() >= deadline:
                            raise observation_error
                        current, current_selected, current_shared = self._accepted()
                        if (
                            self.bundle.engine is not engine
                            or self.bundle.sinopac_connection is not self.owner
                            or service is not self.service
                            or adapter is not self.adapter
                            or stamp != (current.generation, current.revision, current_selected, current_shared)
                        ):
                            raise DomainError('state_conflict')
                        for quote in quotes:
                            if monotonic() >= deadline:
                                raise observation_error
                            prior = engine.quotes.get(quote.instrument_id)
                            if prior is not None and quote.source_at < prior.source_at:
                                # The newer one stays with its own times and ages as before. Any other refusal still halts.
                                self._quote_refused(quote.instrument_id, DomainError('stale_quote', 'older than the quote before it'))
                            elif prior != quote:
                                if monotonic() >= deadline:
                                    raise observation_error
                                engine.remember_quote(quote)
                raise observation_error
            with self.bundle.lock, engine.lock, self.owner.lock:
                if self.bundle.closing:
                    return
                if monotonic() >= deadline:
                    raise DomainError('manual_account_observation_required', 'bounded manual observation deadline')
                current, current_selected, current_shared = self._accepted()
                if (
                    self.bundle.engine is not engine
                    or self.bundle.sinopac_connection is not self.owner
                    or service is not self.service
                    or adapter is not self.adapter
                    or stamp != (current.generation, current.revision, current_selected, current_shared)
                ):
                    raise DomainError('state_conflict')
                if engine.state.version != observed_version:
                    engine.manual_protective_observations = {}
                    return  # A command committed after collection began; refresh again.
                for quote in quotes:
                    if monotonic() >= deadline:
                        raise DomainError('manual_account_observation_required', 'bounded manual observation deadline')
                    prior = engine.quotes.get(quote.instrument_id)
                    if prior is not None and quote.source_at < prior.source_at:
                        # The newer one stays with its own times and ages as before. Any other refusal still halts.
                        self._quote_refused(quote.instrument_id, DomainError('stale_quote', 'older than the quote before it'))
                    elif prior != quote:
                        if monotonic() >= deadline:
                            raise DomainError('manual_account_observation_required', 'bounded manual observation deadline')
                        engine.quote(quote)
                now = self.owner.clock.now()
                if any((now - row.as_of).total_seconds() > _USABLE_SECONDS for row in observations):
                    # Nothing has changed since and the next read is not due. The engine keeps what it adopted last, and every
                    # rule that needs facts of now refuses it for its age. An error stays until the next read clears it.
                    self.facts_awake.clear()
                    return
                self.facts_awake.set()
                try:
                    service.adopt(tuple(observations))
                except DomainError:
                    if service.protective_batch_failed:
                        validated_stamp = stamp
                    raise
            self.protective_stamp = None
            self.error = ''
            self.reads.settled()
        except DomainError as error:
            if monotonic() - self.logged.get(error.code, float('-inf')) >= _REPEATED_REFUSAL_LOG_SECONDS:  # this runs twice a second
                self.logged[error.code] = monotonic()
                # The detail of the other codes may name an account.
                logger.warning('Broker facts refused: %s %s', error.code, error.detail if error.code == 'classification_unavailable' else '')
            if not failed:
                self._failed(error.code, validated_stamp=validated_stamp)
        except (OSError, sqlite3.Error):
            self._failed('journal_failed')
        finally:
            self.refresh_lock.release()
