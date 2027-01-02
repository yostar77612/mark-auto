"""Fenced execution orchestration independent of Qt, SQLite and vendor SDK."""

from collections import deque
from contextlib import nullcontext
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from hashlib import sha256
import logging
from typing import Callable

from .codec import MAX_BYTES, MAX_ITEMS, dumps, loads
from .context import AccountGateway, Catalog, ExecutionConfiguration, LocalSimulationControl, ResearchRunner
from .concurrency import WriterLock
from .contracts import StrategyForm
from .broker_settings import ReferenceInspector
from .automatic_state import restart as restart_automatic_state
from .provenance import ProducerProfile
from .execution import ExecutionService
from .exit_history import ExitHistory
from .fee_timeline import FeeTimeline
from .live_market import LiveMarketService
from .performance import seed_track
from .registry import initialize
from .state import ACTIVE, AppState, StrategyRecord
from quantlab.trading.domain.calendar import TradingCalendar
from quantlab.trading.domain.arithmetic import decimal_operation
from quantlab.trading.domain.costs import DEFAULT_MXF_FEE_PER_CONTRACT, FeeSchedule
from quantlab.trading.domain.models import Environment, HoldingKind, HoldingPolicy, Market, OrderPlan, OrderStatus, Quote, Reservation, Side
from quantlab.trading.domain.policies import ExitCoordinator, check_entry_eligibility, holding_window
from quantlab.trading.domain.risk import RiskPolicy, RiskService
from quantlab.trading.domain.validation import DomainError, decimal_value
from quantlab.trading.domain.execution_policy import orders_enabled
from quantlab.trading.domain.strategy import (
    CompletedBar,
    StrategyParameters,
    is_research_model_parameters,
    research_model_spec,
)
from quantlab.trading.ports.interfaces import Clock
from quantlab.trading.ports.contracts import RemoteSnapshot
from quantlab.trading.ports.storage import Journal, LeaseExpired
from quantlab.trading.ports.daily_signals import OfficialDailySignalSource

ZERO = Decimal('0')
logger = logging.getLogger(__name__)

# History in AppState only grows, and a snapshot above MAX_BYTES cannot be journaled, not even the receipt of an order
# that was already sent. Measured growth per exit with its broker events is 2.4 KB, or 4.2 KB for a manual one, so
# stopping new entries at three quarters leaves 1 MiB for at least 240 exits. The worst case, a forced exit canceled and
# sent again every 30 seconds until its cutoff, takes 17 orders per position.
SNAPSHOT_WARNING_BYTES = MAX_BYTES // 2
SNAPSHOT_ENTRY_LIMIT_BYTES = MAX_BYTES * 3 // 4


class TradingEngine:
    def __init__(
        self,
        journal: Journal,
        clock: Clock,
        calendar: TradingCalendar,
        catalog: Catalog,
        gateways: dict[str, AccountGateway],
        *,
        simulation: LocalSimulationControl | None = None,
        ownership_clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
        configuration: ExecutionConfiguration | None = None,
        reference_inspector: ReferenceInspector | None = None,
        source_profile: ProducerProfile | None = None,
        research_runner: ResearchRunner | None = None,
        fees: FeeSchedule | None = None,
        historical_bars: dict[str, tuple[CompletedBar, ...]] | None = None,
        live_market: LiveMarketService | None = None,
        automatic_entry_check: Callable[[], None] | None = None,
        daily_signal_source: OfficialDailySignalSource | None = None,
        mxf_fee_per_contract: Decimal = DEFAULT_MXF_FEE_PER_CONTRACT,
        fee_timeline: FeeTimeline | None = None,
        fee_schedule_unreadable: bool = False,
    ):
        initialize()
        self.journal, self.clock, self.calendar, self.catalog = journal, clock, calendar, catalog
        self.gateways, self.simulation, self.ownership_clock = gateways, simulation, ownership_clock
        self.configuration = configuration or ExecutionConfiguration()
        self.live_market = live_market
        self.automatic_entry_check = automatic_entry_check
        self.official_expiries: dict[str, date] = {}  # last trading day by contract month, as TAIFEX settled or scheduled it
        self.daily_signal_source = daily_signal_source
        self.daily_signal_cached_only = False
        self.research_model_source = None
        self.auto_runtime = None
        self.entry_cancels: dict[str, datetime] = {}  # when a late intraday entry was last asked to be cancelled
        if historical_bars is not None and (type(historical_bars) is not dict or len(historical_bars) > len(catalog.instruments)):
            raise DomainError('validation_failed', 'bounded typed market history mapping required')
        self.history: dict[str, tuple[CompletedBar, ...]] = {}
        for instrument_id, series in (historical_bars or {}).items():
            catalog.resolve(instrument_id)
            if type(series) is not tuple or len(series) > 10000 or any(not isinstance(bar, CompletedBar) for bar in series):
                raise DomainError('validation_failed', 'bounded immutable completed-bar series required')
            if tuple(bar.opened_at for bar in series) != tuple(sorted(set(bar.opened_at for bar in series))):
                raise DomainError('validation_failed', 'market history must have unique chronological bar identities')
            self.history[instrument_id] = series
        self.reference_inspector = reference_inspector
        self.profile = source_profile
        self.research_runner = research_runner
        self.lock = WriterLock()
        self.quotes: dict[str, Quote] = {}
        self.quote_count = 0
        # Read-only polling may return the same immutable cached report many
        # times. A successful unchanged observation must not rewrite the book.
        self.confirmed_observations: tuple[tuple[tuple[str, RemoteSnapshot], ...], int, int] | None = None
        self.recent_quote_sequences: dict[str, int] = {}
        self.latencies: deque[float] = deque(maxlen=10000)
        self.storage_failed = False
        self.lease_expired = False
        self.recovered_pause = None
        self.snapshot_bytes = 0
        self.fees = fees if fees is not None else FeeSchedule()
        decimal_value(mxf_fee_per_contract, 'MXF fee', nonnegative=True)
        self.mxf_fee_per_contract = mxf_fee_per_contract
        if fee_timeline is not None and not isinstance(fee_timeline, FeeTimeline):
            raise DomainError('validation_failed', 'typed fee timeline required')
        self.fee_timeline = fee_timeline
        self.fee_schedule_unreadable = fee_schedule_unreadable
        self.explicit_cost_schedule = fees is not None
        self.state = AppState(
            trading_day=clock.now().date(),
            environment=self.configuration.environment,
            account_ref=self.configuration.stock_account_ref or self.configuration.futures_account_ref,
        )
        self._restore()

    def _restore(self) -> None:
        # The journal still verifies the sequence and hash chain of every event. Each event is a full state snapshot and
        # only the last one is restored, so keeping them all wastes seconds and memory on a long journal. The first and
        # the last event get the full state checks below.
        self.exit_history = ExitHistory()
        events = self.exit_history.restore(self.journal) if self.configuration.environment is Environment.BROKER_SIMULATION else self.journal.replay_ends()
        for event in events:
            restored = loads(event.payload)
            if not isinstance(restored, AppState) or restored.version != event.sequence:
                raise DomainError('journal_failed', 'state event sequence mismatch')
            if restored.environment is not self.configuration.environment:
                raise DomainError('startup_workspace_incompatible', 'execution environments cannot share a ledger')
            self.state = restored
        overrides = {s.instrument_id: s for s in self.state.instrument_overrides}
        if overrides:
            self.catalog = Catalog(tuple(overrides.get(s.instrument_id, s) for s in self.catalog.instruments))
        # No outbox item is ever automatically resubmitted on restart/restore.
        pending = tuple(replace(o, status=OrderStatus.UNKNOWN) if o.status is OrderStatus.SUBMITTING else o for o in self.state.orders)
        from .research import ResearchResult

        strategies = []
        for record in self.state.strategies:
            result = loads(record.research_blob) if record.research_blob else None
            stale = isinstance(result, ResearchResult) and self.profile is not None and result.source_digest != self.profile.source_digest
            if stale and record.state in ('ACTIVE', 'RESEARCHED'):
                record = replace(record, state='RULE_VALID', evidence='SOURCE_PROFILE_CHANGED')
            strategies.append(record)
        from .daily_retention import compact_daily_projection

        from .auto_strategy_service import restarted_auto_records

        restarted = replace(
            self.state,
            orders=pending,
            strategies=tuple(strategies),
            stopped=True,
            reconciled=False,
            engine_closed=False,
            automatic=restart_automatic_state(self.state.automatic),
            auto_strategies=restarted_auto_records(self.state.auto_strategies, self.configuration.environment),
        )
        self._persist('startup_reconciliation_required', compact_daily_projection(self, restarted))
        from .sessions import synchronize_session

        synchronize_session(self)

    def renew_writer(self) -> None:
        """Only the heartbeat may restart the book. Never continue an interrupted command."""
        if self.lease_expired:
            self._recover_writer()
            return
        try:
            self.fence()
        except LeaseExpired:
            self._recover_writer()

    def _recover_writer(self) -> None:
        pause = self.journal.reacquire(self.ownership_clock())
        self.confirmed_observations = None
        self.manual_observations = {}
        self.manual_protective_observations = {}
        self._restore()
        from .manual_trading import restart_manual_books

        restart_manual_books(self)
        self.lease_expired = False
        self.storage_failed = False
        self.recovered_pause = pause

    def auto_service(self):
        """Fresh M3 lifecycle projection using this engine's single durable writer."""
        from .auto_strategy_service import promotion_service

        return promotion_service(self)

    def execute_auto_strategy(self, command) -> str:
        from .auto_strategy_service import execute_auto_strategy

        return execute_auto_strategy(self, command)

    def _persist(self, kind: str, proposed: AppState) -> None:
        history = getattr(self, 'exit_history', None)
        if history is not None and proposed.environment is Environment.BROKER_SIMULATION and proposed.orders is not self.state.orders:
            # Keep the first UNKNOWN since reconciliation in the same durable append as the state change.
            unknown = [o.order_id for o in proposed.orders if o.status is OrderStatus.UNKNOWN and o.order_id not in history.unknown]
            if unknown:
                kind = ':'.join(('unknown_orders', kind, *unknown))
        value = replace(proposed, version=self.state.version + 1, events=(*self.state.events[-199:], kind))
        try:
            payload = dumps(value)
            event = self.journal.append(kind, payload, self.ownership_clock(), expected_sequence=self.state.version)
        except Exception as exc:
            self.lease_expired = isinstance(exc, LeaseExpired) and (not self.storage_failed or self.lease_expired)
            self.storage_failed = True
            self.state = replace(self.state, stopped=True, reconciled=False, issues=tuple(sorted(set((*self.state.issues, 'journal_failed')))))
            if isinstance(exc, DomainError):
                raise
            raise DomainError('journal_failed', 'durable append failed') from None
        if event.sequence != value.version:
            raise DomainError('journal_failed', 'journal sequence mismatch')
        self.state = value
        if history is not None:
            history.record(kind)
        previous, self.snapshot_bytes = self.snapshot_bytes, len(payload)  # dumps() is pure ASCII: characters are bytes
        for limit in (SNAPSHOT_WARNING_BYTES, SNAPSHOT_ENTRY_LIMIT_BYTES):
            if previous < limit <= self.snapshot_bytes:
                logger.warning('State snapshot is %d of at most %d bytes; new entries stop at %d', self.snapshot_bytes, MAX_BYTES, SNAPSHOT_ENTRY_LIMIT_BYTES)

    @property
    def _snapshot_items(self) -> int:
        return max(len(self.state.event_ids), len(self.state.event_hashes), len(self.state.orders), len(self.state.manual_requests))

    @property
    def ledger_usage(self) -> Decimal:
        return max(Decimal(self.snapshot_bytes) / MAX_BYTES, Decimal(self._snapshot_items) / MAX_ITEMS)

    @property
    def journal_nearly_full(self) -> bool:
        """The remaining snapshot space is kept for exits, cancels, receipts and reconciliation.

        Automatic entries are skipped, not refused: a refusal pauses the run, and with it every other strategy's exit.
        """
        return self.snapshot_bytes >= SNAPSHOT_ENTRY_LIMIT_BYTES or self._snapshot_items >= MAX_ITEMS * 3 // 4

    def assert_journal_room(self, added: int = 0) -> None:
        if self.journal_nearly_full or self.snapshot_bytes + added >= SNAPSHOT_ENTRY_LIMIT_BYTES:
            raise DomainError('journal_failed', 'remaining snapshot space is kept for exits')

    def fence(self) -> None:
        if self.storage_failed:
            raise DomainError('journal_failed')
        try:
            self.journal.heartbeat(self.ownership_clock())
        except Exception as exc:
            self.lease_expired = isinstance(exc, LeaseExpired)
            self.storage_failed = True
            code = exc.code if isinstance(exc, DomainError) and not self.lease_expired else 'journal_failed'
            self.state = replace(self.state, stopped=True, reconciled=False, issues=tuple(sorted(set((*self.state.issues, code)))))
            if isinstance(exc, DomainError):
                raise
            raise DomainError('journal_failed', 'writer health unavailable') from None

    def account(self, account_ref: str):
        if self.configuration.environment is Environment.BROKER_SIMULATION and any(book.account_ref == account_ref for book in self.state.manual_books):
            from .automatic_capacity import automatic_capacity

            return automatic_capacity(self, account_ref)
        snapshot = self.gateways[account_ref].snapshot(account_ref)
        settings = self.state.settings
        allocated = settings.stock_allocation if account_ref == self.configuration.stock_account_ref else settings.futures_allocation
        return replace(snapshot, version=self.state.version, allocated_cash=min(snapshot.allocated_cash, allocated))

    def assert_execution_allowed(self) -> None:
        config = self.configuration
        if not orders_enabled(config.environment):
            raise DomainError('production_orders_disabled')
        if config.environment is not Environment.LOCAL and not self.explicit_cost_schedule:
            raise DomainError('capability_missing', 'explicit verified cost schedule required outside local simulation')
        if (
            config.read_only
            or config.environment is Environment.BROKER_SIMULATION
            and not config.broker_simulation_enabled
            or config.environment is Environment.LIVE
            and not config.live_execution_enabled
        ):
            raise DomainError('capability_missing', 'execution remains disabled in this environment')

    def reservations(self) -> tuple[Reservation, ...]:
        from .reservations import current_reservations

        return current_reservations(self)

    def risk(self) -> RiskService:
        settings = self.state.settings
        return RiskService(
            RiskPolicy(trade_fraction=settings.risk_fraction, daily_fraction=settings.daily_loss_fraction),
            self.fees,
            mxf_fee_per_contract=self.mxf_fee_per_contract,
        )

    def _remember_quote(self, quote: Quote) -> None:
        self.catalog.resolve(quote.instrument_id)
        prior = self.quotes.get(quote.instrument_id)
        if prior and (quote.source_at < prior.source_at or quote.sequence is not None and prior.sequence is not None and quote.sequence <= prior.sequence):
            raise DomainError('stale_quote', 'nonmonotone quote')
        self.quotes[quote.instrument_id] = quote
        self.quote_count += 1

    def remember_quote(self, quote: Quote) -> None:
        """Record verified market data without synchronizing a session or requesting an exit."""
        with self.lock:
            self._remember_quote(quote)

    def quote(self, quote: Quote) -> None:
        with self.lock:
            from .sessions import synchronize_session

            synchronize_session(self)
            self._remember_quote(quote)
            if not self.state.engine_closed and not self.storage_failed:
                for lot in tuple(self.state.positions):
                    if not lot.quantity or lot.instrument_id != quote.instrument_id:
                        continue
                    entry = next(o for o in self.state.orders if o.order_id == lot.lot_id)
                    from .manual_book import MANUAL_PREFIX

                    if entry.plan.strategy_id.startswith(MANUAL_PREFIX):
                        continue  # Manual stop_price is a risk estimate, not an automatic stop.
                    if self.configuration.environment is Environment.BROKER_SIMULATION and any(
                        row.parameters is not None and (row.strategy_id, row.version) == (lot.strategy_id, lot.strategy_version)
                        for row in self.state.strategies
                    ):
                        continue  # One automatic coordinator owns protective/forced-exit attempts.
                    stop_price = dict(self.state.protection_stops).get(lot.lot_id, entry.plan.stop_price)
                    triggered = quote.last <= stop_price if lot.direction is Side.BUY else quote.last >= stop_price
                    if triggered:
                        try:
                            self.exit_lot(lot.lot_id, protective=True)
                        except DomainError as exc:
                            if self.storage_failed:
                                raise
                            if exc.code not in self.state.issues:
                                self._persist(
                                    'quote_protection_requires_attention',
                                    replace(self.state, stopped=True, issues=tuple(sorted(set((*self.state.issues, exc.code))))),
                                )

    @decimal_operation
    def create_strategy(self, form: StrategyForm, parameters: StrategyParameters | None = None) -> str:
        self.assert_journal_room()
        if parameters is not None and not isinstance(parameters, StrategyParameters):
            raise DomainError('strategy_parameters_invalid', 'typed execution parameters required')
        if (
            not isinstance(form, StrategyForm)
            or type(form.name) is not str
            or type(form.instrument_id) is not str
            or type(form.parent_strategy_id) is not str
            or type(form.rule_kind) is not str
        ):
            raise DomainError('validation_failed', 'typed strategy form required')
        if (
            not isinstance(form.market, Market)
            or not isinstance(form.holding_kind, HoldingKind)
            or not isinstance(form.direction, Side)
            or type(form.new_entries_only) is not bool
        ):
            raise DomainError('validation_failed', 'strategy enum/bool types')
        decimal_value(form.allocation, 'strategy allocation', positive=True)
        decimal_value(form.risk_fraction, 'strategy risk', positive=True)
        spec = self.catalog.resolve(form.instrument_id)
        is_model = form.rule_kind == 'RESEARCH_MODEL' or is_research_model_parameters(parameters)
        if is_model:
            if form.environment is not Environment.BROKER_SIMULATION or self.configuration.environment is not Environment.BROKER_SIMULATION:
                raise DomainError('research_model_simulation_only', 'research models are restricted to broker simulation')
            if form.rule_kind != 'RESEARCH_MODEL' or not is_research_model_parameters(parameters):
                raise DomainError('strategy_parameters_invalid', 'research model form and parameters must match')
            if form.direction is not Side.BUY or form.expiry_action != 'EXIT':
                raise DomainError('strategy_parameters_invalid', 'research model direction/expiry policy invalid')
        if form.market is not spec.market or form.environment is not self.configuration.environment or form.account_ref not in self.gateways:
            raise DomainError('capability_missing', 'local context required')
        if (
            not form.name.strip()
            or len(form.name) > 100
            or form.rule_kind not in ('MA_CROSS', 'BREAKOUT', 'BUY_AND_HOLD', 'STRUCTURED_JSON', 'RESEARCH_MODEL')
            or not form.new_entries_only
        ):
            raise DomainError('validation_failed', 'strategy form')
        if is_model:
            model_spec = research_model_spec(parameters.research_model)
            if form.risk_fraction != model_spec.risk_fraction or not model_spec.min_allocation <= form.allocation <= model_spec.max_allocation:
                raise DomainError('risk_rejected', 'research model allocation/risk')
        elif form.risk_fraction not in (Decimal('0.02'), Decimal('0.03')) or not ZERO < form.allocation <= Decimal('100000'):
            raise DomainError('risk_rejected', 'strategy allocation/risk')
        policy = HoldingPolicy(form.holding_kind, form.min_days, form.max_days, expiry_action=form.expiry_action)
        if parameters is not None:
            from quantlab.trading.domain.strategy import validate_strategy_parameters

            validate_strategy_parameters(policy.kind, spec, parameters, policy=policy)
        if spec.market is Market.STOCK and form.expiry_action != 'EXIT':
            raise DomainError('validation_failed', 'cash stocks do not roll expiry contracts')
        if form.expiry_action == 'ROLL':
            successor = next(
                (s for s in self.state.strategies if s.strategy_id == form.parent_strategy_id and s.form.roll_contract_id == spec.instrument_id), None
            )
            if form.roll_contract_id:
                target = self.catalog.resolve(form.roll_contract_id)
                if (
                    target.market is not spec.market
                    or target.underlying != spec.underlying
                    or target.expiry is None
                    or spec.expiry is None
                    or target.expiry <= spec.expiry
                ):
                    raise DomainError('instrument_unresolved', 'explicit later same-underlying contract required')
            elif successor is None:
                raise DomainError('instrument_unresolved', 'explicit next contract required for initial roll policy')
        holding_window(policy, self.state.trading_day, self.calendar)
        parent = next((s for s in self.state.strategies if s.strategy_id == form.parent_strategy_id), None)
        if form.parent_strategy_id and parent is None:
            raise DomainError('validation_failed', 'unknown strategy parent')
        strategy_id = parent.strategy_id if parent else 'strategy-' + str(len(self.state.strategies) + 1)
        version = max((s.version for s in self.state.strategies if s.strategy_id == strategy_id), default=0) + 1
        definition, draft_hash = None, ''
        if form.rule_kind == 'STRUCTURED_JSON':
            from quantlab.trading.domain.strategy import parse_strategy

            definition = parse_strategy(form.draft_json)
            expected_direction = 'LONG_ONLY' if form.direction is Side.BUY else 'SHORT_ONLY'
            if (
                definition.market is not form.market
                or definition.policy != policy
                or definition.direction != expected_direction
                or definition.bar_interval != (parameters.bar_interval if parameters else '1d')
            ):
                raise DomainError('validation_failed', 'draft does not match explicit market, policy, direction or supported interval')
            if definition.cost_version != self.fees.version or definition.risk_ref != self.risk().policy.version:
                raise DomainError('validation_failed', 'draft cost/risk references must match authoritative versions')
            draft_hash = sha256(form.draft_json.encode()).hexdigest()
            definition = replace(definition, strategy_id=strategy_id, version=version)
            form = replace(form, draft_json='')
        record = StrategyRecord(strategy_id, version, form, policy, definition=definition, draft_hash=draft_hash, parameters=parameters)
        initial_track = seed_track(strategy_id, version, self.clock.now(), self.state.trading_day)
        baselines = self.state.account_daily_baselines
        if parameters is not None:
            from .account_risk import seed_account_baseline

            rows = {(row.account_ref, row.trade_date): row for row in baselines}
            for account_ref in {form.account_ref, *(book.account_ref for book in self.state.manual_books)}:
                rows.update(((row.account_ref, row.trade_date), row) for row in seed_account_baseline(self, account_ref))
            baselines = tuple(rows[key] for key in sorted(rows))
        self._persist(
            'strategy_version_created',
            replace(
                self.state,
                strategies=(*self.state.strategies, record),
                performance_tracks=(*self.state.performance_tracks, initial_track),
                account_daily_baselines=baselines,
            ),
        )
        return f'{strategy_id}:{version}'

    def strategy(self, reference: str) -> StrategyRecord:
        result = next((s for s in reversed(self.state.strategies) if reference in (s.strategy_id, f'{s.strategy_id}:{s.version}')), None)
        if result is None:
            raise DomainError('validation_failed', 'unknown strategy')
        return result

    def update_strategy(self, record: StrategyRecord, kind: str) -> None:
        records = tuple(record if (s.strategy_id, s.version) == (record.strategy_id, record.version) else s for s in self.state.strategies)
        self._persist(kind, replace(self.state, strategies=records))

    def validate_strategy(self, reference: str) -> None:
        strategy = self.strategy(reference)
        if is_research_model_parameters(strategy.parameters):
            from .research_model_execution import resolve_research_model_spec

            spec = resolve_research_model_spec(self, strategy, allow_settlement_day=True)
        else:
            spec = self.catalog.resolve(strategy.form.instrument_id)
        capability = self._strategy_capability(strategy)
        if spec.market is Market.STOCK and strategy.policy.kind is HoldingKind.INTRADAY and not capability.day_trade:
            raise DomainError('intraday_eligibility_missing')
        check_entry_eligibility(spec, strategy.policy, capability, strategy.form.direction, self.clock.now())
        self.update_strategy(replace(strategy, state='RULE_VALID'), 'strategy_rules_validated')

    def _strategy_capability(self, strategy: StrategyRecord):
        capability = self.gateways[strategy.form.account_ref].inspect(strategy.form.account_ref)
        parameters = strategy.parameters
        if (
            self.configuration.environment is Environment.BROKER_SIMULATION
            and strategy.form.market is Market.STOCK
            and strategy.policy.kind is HoldingKind.INTRADAY
            and parameters is not None
            and parameters.stock_intraday_enabled
            and parameters.stock_intraday_confirmed
        ):
            actual = getattr(self, 'automatic_capabilities', {}).get(strategy.form.account_ref)
            if actual is not None and actual.checked_at <= self.clock.now() < actual.expires_at:
                capability = replace(capability, day_trade=actual.day_trade)
        return capability

    def _strategy_calendar(self, strategy: StrategyRecord | None, instrument_id: str):
        if self.configuration.environment is Environment.BROKER_SIMULATION and strategy is not None and strategy.parameters is not None:
            from quantlab.trading.domain.automatic_calendar import calendar_for_instrument

            return calendar_for_instrument(self.calendar, self.catalog.resolve(instrument_id))
        return self.calendar

    def _strategy_spec(self, spec, strategy: StrategyRecord):
        from quantlab.trading.domain.strategy import effective_strategy_spec

        if strategy.parameters is None:
            return spec
        if spec.instrument_id in getattr(self, 'unverified_automatic_margins', ()):
            spec = replace(spec, margin=None)
        return effective_strategy_spec(spec)

    def _assert_strategy_evidence(self, strategy: StrategyRecord, *, history=None) -> None:
        """history: official daily history verified just before. Only the preparation passes it; orders read their own."""
        from .research import ResearchResult, research_fingerprint

        evidence = loads(strategy.research_blob) if strategy.research_blob else None
        if isinstance(evidence, ResearchResult):
            extra_material: tuple[object, ...] = ()
            if is_research_model_parameters(strategy.parameters):
                from .research_model_execution import research_model_evidence_materials, research_model_fingerprint_extra

                evidence_spec, evidence_calendar = research_model_evidence_materials(self, strategy)
                extra_material = research_model_fingerprint_extra(strategy, self.mxf_fee_per_contract)
            else:
                if evidence.producer == 'markauto-trading-v2-training-1':
                    raise DomainError('strategy_evidence_stale', 'daily research version changed')
                evidence_spec = self._strategy_spec(self.catalog.resolve(strategy.form.instrument_id), strategy)
                evidence_calendar = self._strategy_calendar(strategy, strategy.form.instrument_id)
            expected = research_fingerprint(
                strategy, evidence_spec, evidence_calendar, self.fees, evidence.dataset_id, self.profile, extra_material=extra_material
            )
        else:
            expected = ''
        if (
            not isinstance(evidence, ResearchResult)
            or self.profile is None
            or evidence.fingerprint != expected
            or evidence.source_digest != self.profile.source_digest
        ):
            raise DomainError('strategy_evidence_stale', 'current rules, costs, instrument, calendar or producer do not match research')
        from .daily_signal_data import official_daily_result

        official_daily_result(self, strategy, evidence, history=history)

    def deploy(self, reference: str) -> None:
        strategy = self.strategy(reference)
        is_model = is_research_model_parameters(strategy.parameters)
        if is_model and (strategy.form.environment is not Environment.BROKER_SIMULATION or self.configuration.environment is not Environment.BROKER_SIMULATION):
            raise DomainError('research_model_simulation_only', 'research models are restricted to broker simulation')
        if strategy.state not in ('RESEARCHED', 'DISABLED') or not strategy.evidence_hash:
            raise DomainError('risk_rejected', 'research evidence required for local deployment')
        self._assert_strategy_evidence(strategy)
        if strategy.parameters is not None:
            from quantlab.trading.domain.strategy import validate_strategy_parameters

            if is_model:
                from .research_model_execution import resolve_research_model_spec

                deploy_spec = resolve_research_model_spec(self, strategy, allow_settlement_day=True)
            else:
                deploy_spec = self.catalog.resolve(strategy.form.instrument_id)
            validate_strategy_parameters(strategy.policy.kind, deploy_spec, strategy.parameters, policy=strategy.policy)
        active_cash = sum(
            (
                s.form.allocation
                for s in self.state.strategies
                if s.state == 'ACTIVE'
                and s.form.account_ref == strategy.form.account_ref
                and s.strategy_id != strategy.strategy_id
                and not is_research_model_parameters(s.parameters)
            ),
            ZERO,
        )
        m2_account = any(s.parameters is not None and s.form.account_ref == strategy.form.account_ref for s in self.state.strategies)
        if not is_model and m2_account and active_cash + strategy.form.allocation > self.account(strategy.form.account_ref).allocated_cash:
            raise DomainError('strategy_allocation_exceeded')
        self.validate_strategy(reference)
        near_rule = (
            strategy.parameters.instrument_rule if strategy.parameters is not None and strategy.parameters.instrument_rule in ('TMF_NEAR', 'MXF_NEAR') else ''
        )
        for existing in self.state.strategies:
            existing_is_model = is_research_model_parameters(existing.parameters)
            existing_near = (
                existing.parameters.instrument_rule
                if existing.parameters is not None and existing.parameters.instrument_rule in ('TMF_NEAR', 'MXF_NEAR')
                else ''
            )
            model_near_conflict = (is_model and existing_is_model) or (bool(near_rule) and existing_near == near_rule and (is_model or existing_is_model))
            if (
                existing.state == 'ACTIVE'
                and existing.form.account_ref == strategy.form.account_ref
                and (existing.form.instrument_id == strategy.form.instrument_id or model_near_conflict)
            ):
                if existing.strategy_id != strategy.strategy_id:
                    raise DomainError('state_conflict', 'one active strategy per account and instrument')
                self.update_strategy(replace(existing, state='RETIRED'), 'prior_deployment_retired')
        strategy = replace(strategy, state='ACTIVE')
        self.update_strategy(strategy, 'local_deployment_activated')

    def disable_strategy(self, reference: str) -> None:
        record = self.strategy(reference)
        # Disabling affects new decisions only; existing lots retain their policy.
        self.update_strategy(replace(record, state='DISABLED'), 'strategy_disabled')

    def clone_strategy(self, reference: str, form: StrategyForm | None = None, parameters: StrategyParameters | None = None) -> str:
        record = self.strategy(reference)
        if form is not None and not isinstance(form, StrategyForm):
            raise DomainError('validation_failed', 'typed strategy revision form required')
        source = form or record.form
        if form is not None and parameters is None and record.parameters is not None:
            raise DomainError('strategy_parameters_invalid', 'revisions require complete execution parameters')
        if record.definition is not None and source.rule_kind == 'STRUCTURED_JSON' and not source.draft_json:
            import json

            definition = record.definition
            source = replace(
                source,
                draft_json=json.dumps(
                    {
                        'schema_version': definition.schema_version,
                        'strategy_id': definition.strategy_id,
                        'version': definition.version,
                        'market': source.market.value,
                        'holding_policy': {
                            'kind': source.holding_kind.value,
                            'min_days': source.min_days,
                            'max_days': source.max_days,
                            'night_enabled': False,
                            'expiry_action': source.expiry_action,
                        },
                        'bar_interval': parameters.bar_interval if parameters is not None else definition.bar_interval,
                        'direction': 'LONG_ONLY' if source.direction is Side.BUY else 'SHORT_ONLY',
                        'entry': [{'field': r.field, 'operator': r.operator, 'value': str(r.value)} for r in definition.entry],
                        'exit': [{'field': r.field, 'operator': r.operator, 'value': str(r.value)} for r in definition.exit],
                        'cost_version': self.fees.version,
                        'risk_ref': self.risk().policy.version,
                    }
                ),
            )
        if form is None and is_research_model_parameters(record.parameters):
            from .research_model_execution import resolve_research_model_spec

            source = replace(source, instrument_id=resolve_research_model_spec(self, record, allow_settlement_day=True).instrument_id)
        return self.create_strategy(replace(source, parent_strategy_id=record.strategy_id), parameters if form else record.parameters)

    def delete_strategy(self, reference: str) -> None:
        record = self.strategy(reference)
        scope = record.strategy_id, record.version
        if any((o.plan.strategy_id, o.plan.strategy_version) == scope and o.filled for o in self.state.orders) or any(
            (p.strategy_id, p.strategy_version) == scope for p in self.state.positions
        ):
            raise DomainError('strategy_has_fills')
        if any((o.plan.strategy_id, o.plan.strategy_version) == scope and o.status in ACTIVE for o in self.state.orders):
            raise DomainError('state_conflict', 'cancel pending entries before deleting')
        # A tombstone preserves the monotone version identity and audit trail.
        self.update_strategy(replace(record, state='DELETED'), 'strategy_deleted')

    @decimal_operation
    def submit(self, plan: OrderPlan, policy: HoldingPolicy, key: str) -> str:
        with self.lock:
            self.assert_execution_allowed()
            spec = self.catalog.resolve(plan.instrument_id)
            quote = self.quotes.get(plan.instrument_id)
            if quote is None:
                raise DomainError('stale_quote', 'no verified quote')
            gateway = self.gateways.get(plan.account_ref)
            if gateway is None or plan.environment is not self.configuration.environment:
                raise DomainError('capability_missing', 'execution environment not enabled')
            strategy = next((s for s in self.state.strategies if (s.strategy_id, s.version) == (plan.strategy_id, plan.strategy_version)), None)
            is_model = strategy is not None and is_research_model_parameters(strategy.parameters)
            if is_model and self.configuration.environment is not Environment.BROKER_SIMULATION:
                raise DomainError('production_orders_disabled' if self.configuration.environment is Environment.LIVE else 'research_model_simulation_only')
            automatic = self.configuration.environment is Environment.BROKER_SIMULATION and strategy is not None and strategy.parameters is not None
            session = self._strategy_calendar(strategy, plan.instrument_id).session_at(self.clock.now(), allow_night=policy.night_enabled)
            if quote.trade_date != session.trade_date or quote.session != session.kind:
                raise DomainError('session_closed', 'quote/calendar session mismatch')
            # Exact retries precede state-version checks; remote UNKNOWN is never resubmitted.
            digest = sha256(dumps(plan).encode()).hexdigest()
            prior = next((o for o in self.state.orders if o.key == key), None)
            if prior:
                if prior.request_hash != digest:
                    raise DomainError('state_conflict', 'idempotency content conflict')
                return prior.order_id
            if plan.state_version != self.state.version:
                raise DomainError('state_conflict', 'order was prepared against another state')
            if not plan.reduce_only:
                self.assert_journal_room()
            from .sessions import synchronize_session, assert_daily_baseline
            from .manual_book import manual_plan_request, manual_risk_context

            manual_request = manual_plan_request(self, plan, key)
            synchronize_session(self)
            if not plan.reduce_only and manual_request is None:
                if self.configuration.environment is not Environment.LOCAL:
                    self.assert_automatic_maintenance()
                if self.expiry_conflict(plan.instrument_id) is not None:
                    raise DomainError('contract_expiry_mismatch')
            if not plan.reduce_only and manual_request is None and not automatic:
                assert_daily_baseline(self)
            from .scope import refresh_scope

            if manual_request is None and not automatic:
                refresh_scope(self, plan)
            plan = replace(plan, state_version=self.state.version)
            if not plan.reduce_only and manual_request is None and not automatic:
                from .workflows import mark_risk, total_mark

                actual_pnl = total_mark(self) - self.state.daily_baseline_pnl
                if actual_pnl != self.state.daily_pnl:
                    mark_risk(self)
                if self.state.trading_day in self.state.daily_locks:
                    raise DomainError('risk_rejected', 'daily loss stop remains latched')
                # Internal valuation may append a derived mark, but the caller's
                # expected state was checked before it. Rebind only that version;
                # original intent hash remains the retry identity.
                plan = replace(plan, state_version=self.state.version)
            strategy_instrument = strategy.form.instrument_id if strategy is not None else ''
            if strategy is not None and strategy.parameters is not None and not plan.reduce_only:
                from quantlab.trading.domain.strategy import resolve_near, resolve_tmf_near

                parameters = strategy.parameters
                if parameters.instrument_rule == 'TMF_NEAR':
                    strategy_instrument = resolve_tmf_near(self.catalog.instruments, self.calendar, self.state.trading_day).instrument_id
                elif parameters.instrument_rule == 'MXF_NEAR':
                    strategy_instrument = resolve_near(self.catalog.instruments, self.calendar, self.state.trading_day, 'MXF').instrument_id
                if spec.expiry == self.state.trading_day:
                    raise DomainError('strategy_settlement_day')
                spec = self._strategy_spec(spec, strategy)
                mxf_fee = self.mxf_fee_per_contract
                if spec.market is Market.STOCK:
                    if (
                        plan.quantity % 1000
                        or self.fees.entry_cash(spec, plan.limit_price, plan.quantity, plan.side, mxf_fee_per_contract=mxf_fee) > parameters.entry_amount
                    ):
                        raise DomainError('strategy_size_insufficient', 'whole stock lots within the per-entry amount required')
                elif is_model:
                    model_spec = research_model_spec(parameters.research_model)
                    if model_spec.fixed_contracts is not None:
                        if plan.quantity != model_spec.fixed_contracts:
                            raise DomainError('strategy_size_insufficient', 'fixed contract count required for research model')
                    elif not 1 <= plan.quantity <= parameters.contracts:
                        raise DomainError('strategy_size_insufficient', 'research model contract count exceeds configured limit')
                elif plan.quantity != parameters.contracts:
                    raise DomainError('strategy_size_insufficient', 'frozen contract count required')
            direction_ok = True
            if not plan.reduce_only and manual_request is None:
                if is_model:
                    if strategy.parameters.bar_interval == '1m':
                        intraday_decision = next(
                            (
                                row
                                for row in self.state.automatic.intraday_decisions
                                if row.key == key
                                and (row.strategy_id, row.version) == (plan.strategy_id, plan.strategy_version)
                                and row.instrument_id == plan.instrument_id
                                and row.trade_date == self.state.trading_day
                            ),
                            None,
                        )
                        direction_ok = intraday_decision is not None and intraday_decision.side == plan.side.value
                    else:
                        claimed_intent = next((row for row in self.state.automatic.daily.intents if row.key == key and row.phase == 'CLAIMED'), None)
                        direction_ok = claimed_intent is not None and claimed_intent.action == 'ENTRY' and claimed_intent.side == plan.side.value
                else:
                    direction_ok = strategy is not None and strategy.form.direction is plan.side
            if (
                not plan.reduce_only
                and manual_request is None
                and (
                    strategy is None
                    or strategy.state != 'ACTIVE'
                    or strategy_instrument != plan.instrument_id
                    or not direction_ok
                    or strategy.form.account_ref != plan.account_ref
                )
            ):
                raise DomainError('risk_rejected', 'active matching deployment required')
            if not plan.reduce_only and strategy is not None and strategy.parameters is not None:
                self._assert_strategy_evidence(strategy)
            if not plan.reduce_only and any(
                lot.quantity and lot.account_ref == plan.account_ref and lot.instrument_id == plan.instrument_id and lot.direction is not plan.side
                for lot in self.state.positions
            ):
                raise DomainError('risk_rejected', 'opposing entry cannot silently net an existing policy-owned lot')
            if not plan.reduce_only and (
                any(job.status != 'APPLIED' for job in self.state.corporate_actions) or any(job.status == 'FROZEN' for job in self.state.rolls)
            ):
                raise DomainError('reconciliation_required', 'durable lifecycle work remains unresolved')
            manual_allocations, manual_pnl = (), ZERO
            if automatic:
                from .automatic_capacity import automatic_risk_context

                account, manual_allocations, capability, manual_pnl = automatic_risk_context(self, plan, strategy)
                capability = self._strategy_capability(strategy)
            elif manual_request is None:
                account = self.account(plan.account_ref)
                capability = gateway.inspect(plan.account_ref)
            else:
                account, manual_allocations, capability, manual_pnl = manual_risk_context(self, manual_request, plan)
            if not plan.reduce_only:
                from .account_risk import account_entry_rejection, halt_account_risk, m2_account_refs, observe_account_limits
                from .preflight import assert_preflight

                if is_model:
                    # Research model risk unit has its own 10% daily loss lock; keep platform limits isolated.
                    from .research_model_execution import observe_research_model_limits, research_model_daily_pnl

                    observe_research_model_limits(self)
                    if self.state.trading_day in self.state.automatic.research_model_daily_locks:
                        raise DomainError('research_model_daily_loss_limit')
                    research_model_daily_pnl(self)  # Commitment admission never accepts unverified ES marks.
                else:
                    observe_account_limits(self)
                    code = account_entry_rejection(self, plan, allocated_cash=account.allocated_cash)
                    if code:
                        halt_account_risk(self, plan, code)
                        raise DomainError(code)
                if manual_request is None and plan.account_ref in m2_account_refs(self):
                    try:
                        assert_preflight(self, plan.account_ref)
                    except DomainError:
                        halt_account_risk(self, plan, 'preflight_blocked')
                        raise
            risk = self.risk()
            strategy_cash_limit = None
            if strategy is not None:
                mxf_fee = self.mxf_fee_per_contract
                if is_model:
                    # Research models use an isolated RiskPolicy scaled to their simulation research capital.
                    from .research_model_execution import research_model_risk_policy

                    risk = RiskService(research_model_risk_policy(strategy), self.fees, mxf_fee_per_contract=mxf_fee)
                else:
                    risk = RiskService(
                        replace(risk.policy, trade_fraction=min(risk.policy.trade_fraction, strategy.form.risk_fraction)),
                        self.fees,
                        mxf_fee_per_contract=mxf_fee,
                    )
                pending_cash = sum(
                    (
                        r.cash
                        for r in self.reservations()
                        if any(o.order_id == r.reservation_id and o.plan.strategy_id == strategy.strategy_id for o in self.state.orders)
                    ),
                    ZERO,
                )
                owned_cash = ZERO
                for lot in self.state.positions:
                    if lot.strategy_id == strategy.strategy_id and lot.quantity:
                        instrument = self.catalog.resolve(lot.instrument_id)
                        if strategy.parameters is not None:
                            instrument = self._strategy_spec(instrument, strategy)
                        owned_cash += lot.entry_price * lot.quantity if instrument.market.value == 'STOCK' else (instrument.margin or ZERO) * lot.quantity
                strategy_cash_limit = max(ZERO, strategy.form.allocation - owned_cash - pending_cash)
                if strategy.parameters is not None and not plan.reduce_only:
                    strategy_pnl = sum((track.equity for track in self.state.performance_tracks if track.strategy_id == strategy.strategy_id), ZERO)
                    strategy_cash_limit = max(ZERO, strategy.form.allocation + min(ZERO, strategy_pnl) - owned_cash - pending_cash)
                    owned_risk = sum(
                        (
                            r.risk
                            for r in self.reservations()
                            if any(o.order_id == r.reservation_id and o.plan.strategy_id == strategy.strategy_id for o in self.state.orders)
                        ),
                        ZERO,
                    )
                    trade_risk_fraction = (
                        research_model_spec(strategy.parameters.research_model).effective_trade_risk_fraction if is_model else strategy.form.risk_fraction
                    )
                    if (
                        owned_risk + self.fees.loss_at_stop(spec, plan.limit_price, plan.stop_price, plan.quantity, plan.side, mxf_fee_per_contract=mxf_fee)
                        > strategy.form.allocation * trade_risk_fraction
                    ):
                        raise DomainError('risk_rejected', 'isolated strategy risk budget exceeded')
            all_reservations = self.reservations()
            es_order_ids = {
                o.order_id
                for o in self.state.orders
                if any(
                    is_research_model_parameters(s.parameters) and (s.strategy_id, s.version) == (o.plan.strategy_id, o.plan.strategy_version)
                    for s in self.state.strategies
                )
            }
            scoped_reservations = tuple(r for r in all_reservations if (r.reservation_id in es_order_ids) == is_model)
            decision = risk.preview(
                plan,
                spec,
                quote,
                account,
                capability,
                now=self.clock.now(),
                reservations=scoped_reservations,
                daily_pnl=manual_pnl if manual_request or automatic else self.state.daily_pnl,
                daily_locked=(
                    self.state.trading_day in self.state.automatic.research_model_daily_locks if is_model else self.state.trading_day in self.state.daily_locks
                ),
                allocations=manual_allocations
                if manual_request or automatic
                else (account,)
                if plan.reduce_only
                else tuple(self.account(a) for a in self.gateways),
                policy=policy,
                strategy_cash_limit=strategy_cash_limit,
            )
            if not decision.allowed or decision.quantity != plan.quantity:
                raise DomainError(decision.code, 'commit requires a legal sized plan')
            if plan.reduce_only:
                self._check_exit(plan)
            reservation = Reservation(
                plan.plan_id,
                plan.account_ref,
                plan.instrument_id,
                spec.underlying,
                decision.cash_required,
                decision.risk_required,
                plan.quantity,
                OrderStatus.RESERVED,
            )
            execution = ExecutionService(
                gateway, self._persist, self.fence, self.clock.now, self.simulation.persist_remote if self.simulation else lambda: None
            )
            submission = nullcontext()
            if automatic:
                guard = getattr(self, 'automatic_submission_guard', None)
                if not callable(guard):
                    raise DomainError('capability_missing', 'current owner submission boundary required')
                submission = guard(plan.account_ref, reduce_only=plan.reduce_only)
            with submission:
                if (
                    automatic
                    and self.configuration.environment is Environment.BROKER_SIMULATION
                    and (strategy.parameters.bar_interval == '1d' and not plan.reduce_only or any(row.key == key for row in self.state.automatic.daily.intents))
                ):
                    from .daily_execution import assert_daily_dispatch

                    assert_daily_dispatch(self, plan, key)
                return execution.commit(self.state, plan, policy, reservation, key, lambda: self.fence(), request_hash=digest)

    def assert_automatic_maintenance(self) -> None:
        if self.automatic_entry_check is None:
            raise DomainError('calendar_coverage_missing', 'automatic entry maintenance has not been configured')
        self.automatic_entry_check()

    def expiry_conflict(self, instrument_id: str) -> tuple[date, date] | None:
        """The last trading day of the broker and of TAIFEX when they differ; automatic entries of that contract stop, exits do not."""
        spec = next((row for row in self.catalog.instruments if row.instrument_id == instrument_id), None)
        official = self.official_expiries.get(spec.delivery_month or '') if spec is not None else None
        return None if official is None or spec.expiry is None or official == spec.expiry else (spec.expiry, official)

    def require_quote(self, instrument_id: str) -> Quote:
        """A feed that has not delivered yet refuses the decision; it is not a programming error."""
        quote = self.quotes.get(instrument_id)
        if quote is None:
            raise DomainError('stale_quote', 'no verified quote')
        return quote

    def _check_exit(self, plan: OrderPlan) -> None:
        if any(row.account_ref == plan.account_ref and row.instrument_id == plan.instrument_id for row in self.state.reconciliation):
            raise DomainError('reconciliation_required', 'position/order direction or quantity requires explicit reconciliation')
        lot = next((p for p in self.state.positions if p.lot_id == plan.exit_lot_id), None)
        if lot is None or lot.account_ref != plan.account_ref or lot.instrument_id != plan.instrument_id or lot.quantity < plan.quantity:
            raise DomainError('risk_rejected', 'owned exit lot required')
        if plan.side is lot.direction:
            raise DomainError('risk_rejected', 'exit must reduce direction')
        pending = sum(o.plan.quantity - o.filled for o in self.state.orders if o.plan.exit_lot_id == lot.lot_id and o.status in ACTIVE)
        strategy = next((s for s in self.state.strategies if (s.strategy_id, s.version) == (lot.strategy_id, lot.strategy_version)), None)
        result = ExitCoordinator().plan(
            lot,
            self.catalog.resolve(lot.instrument_id),
            self._strategy_capability(strategy) if strategy is not None else self.gateways[lot.account_ref].inspect(lot.account_ref),
            self._strategy_calendar(strategy, lot.instrument_id),
            self.state.trading_day,
            now=self.clock.now(),
            pending_exit_quantity=pending,
            protective=True,
        )
        if result.blocked or result.quantity < plan.quantity:
            raise DomainError(result.reason, 'exit is not executable')

    def exit_lot(self, lot_id: str, *, protective: bool = False, key: str = '') -> str | None:
        if not orders_enabled(self.configuration.environment):
            raise DomainError('production_orders_disabled')
        if key:
            previous = next((order for order in self.state.orders if order.key == key), None)
            if previous is not None:
                if previous.plan.exit_lot_id != lot_id or not previous.plan.reduce_only:
                    raise DomainError('state_conflict', 'forced exit key belongs to another intent')
                return previous.order_id
        lot = next((p for p in self.state.positions if p.lot_id == lot_id), None)
        if lot is None or not lot.quantity:
            return None
        pending = sum(o.plan.quantity - o.filled for o in self.state.orders if o.plan.exit_lot_id == lot_id and o.status in ACTIVE)
        strategy = next((s for s in self.state.strategies if (s.strategy_id, s.version) == (lot.strategy_id, lot.strategy_version)), None)
        result = ExitCoordinator().plan(
            lot,
            self.catalog.resolve(lot.instrument_id),
            self._strategy_capability(strategy) if strategy is not None else self.gateways[lot.account_ref].inspect(lot.account_ref),
            self._strategy_calendar(strategy, lot.instrument_id),
            self.state.trading_day,
            now=self.clock.now(),
            pending_exit_quantity=pending,
            protective=protective,
        )
        if result.blocked:
            if result.requires_attention and result.reason not in self.state.issues:
                self._persist('exit_blocked', replace(self.state, stopped=True, issues=tuple(sorted(set((*self.state.issues, result.reason))))))
            return None
        quote = self.require_quote(lot.instrument_id)
        side = Side.SELL if lot.direction is Side.BUY else Side.BUY
        price = quote.bid if side is Side.SELL else quote.ask
        plan = OrderPlan(
            'exit-' + str(self.state.version),
            lot.account_ref,
            self.configuration.environment,
            lot.instrument_id,
            lot.strategy_id,
            lot.strategy_version,
            side,
            result.quantity,
            self.catalog.resolve(lot.instrument_id).unit,
            price,
            price,
            True,
            self.clock.now(),
            self.clock.now() + timedelta(seconds=30),
            self.state.version,
            lot_id,
        )
        return self.submit(plan, lot.policy, key or f'exit:{lot_id}:{self.state.version}')
