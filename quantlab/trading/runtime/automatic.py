"""Queue completed market bars and bind automatic controls to current owner facts."""

from collections import deque
from contextlib import contextmanager, nullcontext
from dataclasses import replace
from datetime import timedelta, timezone
from functools import partial
from threading import Lock
from hashlib import sha256
from pathlib import Path
import sqlite3

from quantlab.trading.adapters.storage.ledger import Ledger
from quantlab.trading.application.contracts import UiAction, UiCommand, UiReceipt
from quantlab.trading.application.codec import dumps
from quantlab.trading.domain.automatic_calendar import calendar_for_instrument
from quantlab.trading.domain.live_bars import LiveBar, compose_minute, finalize_minute
from quantlab.trading.domain.models import Environment, Market
from quantlab.trading.domain.strategy import is_index_future_contract
from quantlab.trading.domain.validation import DomainError
from quantlab.trading.ports.manual import ManualAccountObservation
from .daily_source_cache import DailySources, read_evidence_histories
from .preflight import sinopac_preflight_facts

MAX_QUEUED_BATCHES = 4096
MAX_BATCH_BARS = 4096
PREPARATION_ACTIONS = frozenset((UiAction.PREPARE_AUTOMATIC, UiAction.CONFIRM_AUTOMATIC, UiAction.CLEAR_STATE_CONFLICT))
AUTOMATIC_ACTIONS = frozenset((UiAction.AUTO_RESUME, UiAction.AUTO_RECONCILE, UiAction.DECLARE_DAILY_NOT_SENT)) | PREPARATION_ACTIONS


def _facts_reason(facts):
    for key, code in (
        ('connected', 'preflight_connection'),
        ('account_ready', 'preflight_account'),
        ('permission_ready', 'preflight_permission'),
        ('realtime', 'preflight_market'),
        ('service_open', 'preflight_service'),
        ('reconciled', 'preflight_reconciliation'),
    ):
        if getattr(facts, key) is not True:
            return code
    return ''


def back_up_ledger(journal: Ledger, now) -> str:
    """A copy beside the daily ones. It gets its name only after it was opened again and every event of it was verified."""
    source: Path = journal.path
    target = source.parent / 'backups' / f'{source.stem}-before-conflict-clear-{now.astimezone(timezone.utc):%Y%m%dT%H%M%S%f}{source.suffix}'
    partial = target.with_name(target.name + '.partial')
    try:
        target.parent.mkdir(exist_ok=True)
        journal.backup(partial)
        copy = Ledger(partial, 'conflict-clear-check', now)
        try:
            same = copy.replay() == journal.replay()
        finally:
            copy.close()
        if not same:
            raise DomainError('journal_failed', 'the copy differs from the ledger')
        partial.rename(target)  # never over an existing file
    except (OSError, sqlite3.Error, DomainError) as error:
        for leftover in target.parent.glob(partial.name + '*'):  # with the write-ahead files beside it
            try:
                leftover.unlink()
            except OSError:
                pass  # its name says that it is no copy
        raise DomainError('state_conflict_backup_failed') from error
    return target.name


class AutomaticRuntime:
    """Market callbacks hold only the queue lock; engine work follows terminal.poll."""

    def __init__(self, bundle):
        self.bundle = bundle
        self.queue_lock = Lock()
        self.queue = deque()
        self.overflow = False
        self.gap = False
        self.terminal = None
        self.future_stamp = None
        self.future_minutes = {}
        self.future_losses = {}
        self.future_since = None
        self.delivered, self.delivered_for = {}, None  # what the display has handed over already, by instrument
        self.undecided = None  # (receiver, the last bar of each contract) while the facts of the morning are not there yet
        self.sources = DailySources(bundle)
        self.prepared = ''  # the token of the last preparation of this process; a confirmation uses it up

    def owner_stamp(self):
        """Bind a run to the authenticated owner; closed-market quotes are irrelevant."""
        bundle = self.bundle
        engine, owner, manual = bundle.engine, bundle.sinopac_connection, bundle.manual_runtime
        if bundle.launch.environment is not Environment.BROKER_SIMULATION:
            raise DomainError('production_orders_disabled' if bundle.launch.environment is Environment.LIVE else 'capability_missing')
        if engine is None or owner is None or manual is None or manual.owner is not owner:
            raise DomainError('capability_missing')
        with engine.lock, owner.lock:
            view = owner.snapshot()
            selected = tuple(sorted(owner.selected))
            if (
                bundle.closing
                or bundle.resources_closed
                or bundle.control_failed
                or bundle.engine is not engine
                or bundle.sinopac_connection is not owner
                or bundle.manual_runtime is not manual
                or view.phase != 'CONNECTED'
                or view.environment is not Environment.BROKER_SIMULATION
                or not owner.query_ready
                or owner.shared is None
                or owner.shared.callback_errors
                or manual.error
                or manual.stamp != (view.generation, view.revision, selected, owner.shared)
                or any(not any(account.alias == ref and account.signed is True for account in view.accounts) for ref in selected)
            ):
                raise DomainError('state_conflict', 'automatic run owner changed or became unavailable')
            return sha256(dumps((view.environment, view.generation, view.revision, selected)).encode()).hexdigest()

    def attach_terminal(self):
        terminal = self.bundle.market_terminal
        if terminal is None or terminal is self.terminal:
            return
        old_tick, old_bars = terminal.on_tick, terminal.on_bars

        def on_tick(tick, bars):
            old_tick(tick, bars)
            self._enqueue(self._undelivered(bars))

        def on_bars(instrument_id, bars, now, trade_date):
            old_bars(instrument_id, bars, now, trade_date)
            self._enqueue(self._undelivered(bars))

        terminal.on_tick, terminal.on_bars = on_tick, on_bars
        self.terminal = terminal

    def _undelivered(self, bars):
        """The minutes of this call that were not queued before. The display repeats all it retains, weeks of it, with each trade.

        It repeats the same objects; a minute with other content is another object and passes, so that it conflicts as ever.
        A new connection and lost batches start over. Only what the engine can take now counts as handed over: without a strategy,
        without the contract in its catalogue or before the ledger has reached that day the minutes come again with a later trade.
        """
        bundle, manual = self.bundle, self.bundle.manual_runtime
        engine = bundle.engine
        if not bars or engine is None or not any(row.parameters is not None for row in engine.state.strategies):
            return ()
        receiver = engine, bundle.sinopac_connection, manual.stamp if manual is not None else None
        with self.queue_lock:
            former = self.delivered_for
            if former is None or former[0] is not receiver[0] or former[1] is not receiver[1] or former[2] != receiver[2]:
                self.delivered, self.delivered_for = {}, receiver
            instrument_id = bars[0].instrument_id  # one instrument in each call
            seen = self.delivered.get(instrument_id, {})
            day = engine.state.trading_day
            fresh = [bar for bar in bars if id(bar) not in seen and isinstance(bar, LiveBar) and bar.final and not bar.incomplete and bar.trade_date == day]
            if not fresh or not any(spec.instrument_id == instrument_id for spec in engine.catalog.instruments):
                return ()
            # Keeping the objects keeps their identities from being used again.
            kept = {id(bar): bar for bar in bars if id(bar) in seen}
            kept.update((id(bar), bar) for bar in fresh)
            self.delivered[instrument_id] = kept
        return tuple(fresh)

    def _deliver_again(self):
        with self.queue_lock:
            self.delivered = {}

    def _still_undecided(self, receiver, trading_day):
        """The bars earlier rounds could not decide on, for the same engine and connection and for this day only."""
        waiting, self.undecided = self.undecided, None
        if waiting is None:
            return {}
        former, bars = waiting
        if former[0] is not receiver[0] or former[1] is not receiver[1] or former[2] != receiver[2]:
            return {}
        return {key: bar for key, bar in bars.items() if bar.trade_date == trading_day}

    def _keep_for_later(self, batches, undecided, receiver):
        """This round decides on nothing: its bars are the first of the next one."""
        with self.queue_lock:
            if not self.overflow:
                self.queue.extendleft(reversed(batches))
        self.undecided = (receiver, undecided) if undecided else None

    def _enqueue(self, bars):
        completed = tuple(bar for bar in bars if isinstance(bar, LiveBar) and bar.final and not bar.incomplete)
        if not completed:
            return
        bundle = self.bundle
        manual = bundle.manual_runtime
        batch = bundle.engine, bundle.sinopac_connection, manual.stamp if manual is not None else None, completed
        with self.queue_lock:
            if len(self.queue) >= MAX_QUEUED_BATCHES or len(completed) > MAX_BATCH_BARS:
                self.overflow = True
                self.queue.clear()
                return
            if not self.overflow:
                self.queue.append(batch)

    def market_gap(self):
        """The display poll failed: the next pump pauses entries. Queued bars are complete and stay, because the
        futures stream delivers each minute once and a later resume must not find a hole."""
        with self.queue_lock:
            self.gap = True

    def handles(self, command):
        return isinstance(command, UiCommand) and command.action in AUTOMATIC_ACTIONS

    def pump_futures(self, adapter):
        """Drain only execution-consumer TMF ticks; never query or subscribe here."""
        bundle, engine, manual = self.bundle, self.bundle.engine, self.bundle.manual_runtime
        if bundle.launch.environment is not Environment.BROKER_SIMULATION or engine is None or manual is None or adapter is None:
            return
        with bundle.lock, engine.lock:
            if (
                bundle.engine is not engine
                or bundle.manual_runtime is not manual
                or manual.adapter is not adapter
                or bundle.closing
                or bundle.resources_closed
                or bundle.control_failed
                or not any(row.parameters is not None for row in engine.state.strategies)
            ):
                return
            stream = adapter.tick_stream
            if stream is None or not adapter.connected or adapter.environment is not Environment.BROKER_SIMULATION:
                return
            selected = {
                key
                for group in adapter.subscriptions.values()
                for key in group
                if key in adapter.bindings and is_index_future_contract(adapter.bindings[key].spec)
            }
            if not selected:
                return
            stamp = adapter, engine, manual.stamp
            if self.future_stamp is None or self.future_stamp[0] is not adapter or self.future_stamp[1] is not engine or self.future_stamp[2] != manual.stamp:
                # What was consumed of the current minute under the former stamp is gone. A new adapter has its own start.
                self.future_since = engine.clock.now() if self.future_stamp is not None and self.future_stamp[0] is adapter else None
                self.future_stamp, self.future_minutes, self.future_losses = stamp, {}, {}
            self.future_minutes = {key: state for key, state in self.future_minutes.items() if key in selected}
            self.future_losses = {key: loss for key, loss in self.future_losses.items() if key in selected}
            for loss in stream.drain_tick_losses():
                if loss.instrument_id not in selected:
                    continue
                previous = self.future_losses.get(loss.instrument_id)
                first = min(previous[0], loss.first_source_at) if previous else loss.first_source_at
                last = max(previous[1], loss.last_source_at) if previous else loss.last_source_at
                self.future_losses[loss.instrument_id] = first, last
                state = self.future_minutes.get(loss.instrument_id)
                if state is not None and first < state.bar.end and last >= state.bar.start:
                    self.future_minutes[loss.instrument_id] = replace(state, bar=replace(state.bar, incomplete=True))
                with self.queue_lock:
                    self.overflow = True
                    self.queue.clear()
            for tick in stream.drain_ticks(stream.limit):
                if tick.instrument_id not in selected:
                    continue
                start = tick.source_at.replace(second=0, microsecond=0)
                loss = self.future_losses.get(tick.instrument_id)
                incomplete = (
                    start < adapter.subscribed_at[tick.instrument_id] + stream.lag(tick.instrument_id)
                    or (self.future_since is not None and start < self.future_since + stream.lag(tick.instrument_id))
                    or (loss is not None and loss[0] < start + timedelta(minutes=1) and loss[1] >= start)
                )
                update = compose_minute(self.future_minutes.get(tick.instrument_id), tick, incomplete=incomplete)
                self.future_minutes[tick.instrument_id] = update.state
                self._enqueue(update.finalized)
                if loss is not None and start > loss[1]:
                    self.future_losses.pop(tick.instrument_id)
            for key, state in tuple(self.future_minutes.items()):
                final = finalize_minute(state, now=engine.clock.now())
                if final.bar.final and not state.bar.final:
                    self.future_minutes[key] = final
                    self._enqueue((final.bar,))

    def validate_observation(self, account_ref, row):
        """Accept only the worker's current immutable cache, never query broker facts."""
        bundle = self.bundle
        owner, manual, engine = bundle.sinopac_connection, bundle.manual_runtime, bundle.engine
        if bundle.launch.environment is not Environment.BROKER_SIMULATION:
            raise DomainError('production_orders_disabled' if bundle.launch.environment is Environment.LIVE else 'manual_account_observation_required')
        if owner is None or manual is None or engine is None or manual.owner is not owner:
            raise DomainError('manual_account_observation_required')
        # submit already holds engine.lock; never acquire the outer bundle lock here.
        with engine.lock, owner.lock:
            if bundle.engine is not engine or bundle.sinopac_connection is not owner or bundle.manual_runtime is not manual:
                raise DomainError('state_conflict')
            view = owner.snapshot()
            selected, shared = tuple(sorted(owner.selected)), owner.shared
            owner.preferences.check_selection(selected)
            protective = getattr(engine, 'manual_protective_observations', {}).get(account_ref) is row and row is not None
            if (
                view.phase != 'CONNECTED'
                or view.environment is not Environment.BROKER_SIMULATION
                or not owner.query_ready
                or shared is None
                or shared.callback_errors
                or bundle.closing
                or bundle.resources_closed
                or manual.error
                and (not protective or getattr(manual, 'protective_stamp', None) != manual.stamp)
            ):
                raise DomainError('manual_account_observation_required')
            if manual.stamp != (view.generation, view.revision, selected, shared) or account_ref not in selected:
                raise DomainError('state_conflict')
            account = next((account for account in view.accounts if account.alias == account_ref), None)
            if account is None or account.signed is not True:
                raise DomainError('account_not_signed' if account is not None and account.signed is False else 'account_sign_unknown')
            if (
                not isinstance(row, ManualAccountObservation)
                or row.account_ref != account_ref
                or row.environment is not Environment.BROKER_SIMULATION
                or row.source != 'SHIOAJI_SCOPED_REFRESH_HEALTHY'
                or engine.manual_observations.get(account_ref) is not row
                and not protective
                or not 0 <= (engine.clock.now() - row.as_of).total_seconds() <= 30
            ):
                raise DomainError('manual_account_observation_required')
        return True

    @contextmanager
    def submission_guard(self, account_ref, *, reduce_only=False):
        """Hold current owner epoch across the existing bounded execution call."""
        bundle = self.bundle
        engine, owner, manual = bundle.engine, bundle.sinopac_connection, bundle.manual_runtime
        if bundle.launch.environment is not Environment.BROKER_SIMULATION:
            raise DomainError('production_orders_disabled' if bundle.launch.environment is Environment.LIVE else 'capability_missing')
        if engine is None or owner is None or manual is None:
            raise DomainError('capability_missing')
        with engine.lock, owner.lock:
            if (
                bundle.engine is not engine
                or bundle.sinopac_connection is not owner
                or bundle.manual_runtime is not manual
                or bundle.closing
                or bundle.resources_closed
                or bundle.control_failed
            ):
                raise DomainError('state_conflict')
            view = owner.snapshot()
            stamp = view.environment, view.generation, view.revision, tuple(sorted(owner.selected)), owner.shared
            if reduce_only:
                row = engine.manual_observations.get(account_ref) or getattr(engine, 'manual_protective_observations', {}).get(account_ref)
                self.validate_observation(account_ref, row)
            else:
                self.validate_entry(account_ref)
            current = owner.snapshot()
            if (
                bundle.engine is not engine
                or bundle.sinopac_connection is not owner
                or bundle.manual_runtime is not manual
                or stamp != (current.environment, current.generation, current.revision, tuple(sorted(owner.selected)), owner.shared)
            ):
                raise DomainError('state_conflict')
            yield

    def validate_entry(self, account_ref):
        """Final cache-only admission for new risk; a prior preflight PASS is insufficient."""
        bundle = self.bundle
        engine, owner, manual = bundle.engine, bundle.sinopac_connection, bundle.manual_runtime
        if bundle.launch.environment is not Environment.BROKER_SIMULATION:
            raise DomainError('production_orders_disabled' if bundle.launch.environment is Environment.LIVE else 'capability_missing')
        if engine is None or owner is None or manual is None:
            raise DomainError('capability_missing')
        # Called by submit under engine.lock; never invert through bundle.lock.
        with engine.lock, owner.lock:
            if (
                bundle.closing
                or bundle.resources_closed
                or bundle.control_failed
                or bundle.engine is not engine
                or bundle.sinopac_connection is not owner
                or bundle.manual_runtime is not manual
                or manual.owner is not owner
            ):
                raise DomainError('state_conflict')
            view = owner.snapshot()
            stamp = view.environment, view.generation, view.revision, tuple(sorted(owner.selected)), owner.shared
            facts = sinopac_preflight_facts(bundle, account_ref)
            current = owner.snapshot()
            if (
                bundle.closing
                or bundle.resources_closed
                or bundle.control_failed
                or bundle.engine is not engine
                or bundle.sinopac_connection is not owner
                or bundle.manual_runtime is not manual
                or stamp != (current.environment, current.generation, current.revision, tuple(sorted(owner.selected)), owner.shared)
            ):
                raise DomainError('state_conflict')
            reason = _facts_reason(facts)
            if reason:
                raise DomainError(reason)
        return True

    def _health_reason(self, engine):
        for reference in sorted({row.form.account_ref for row in engine.state.strategies if row.parameters is not None}):
            reason = _facts_reason(sinopac_preflight_facts(self.bundle, reference))
            if reason:
                return reason
        return ''

    def _owner_facts(self, read_ahead=()):
        """Cached facts of every account. An owner that is not available is an answer here, not a fault."""
        from quantlab.trading.application.preparation import OwnerFacts

        engine = self.bundle.engine
        settings_error = self.bundle.sinopac_connection.settings_error
        rows = []
        try:
            for reference in sorted(engine.gateways):
                rows.append((reference, sinopac_preflight_facts(self.bundle, reference)))
            return OwnerFacts(self.owner_stamp(), '', tuple(rows), settings_error, read_ahead)
        except DomainError as error:
            return OwnerFacts('', error.code, tuple(rows), settings_error, read_ahead)

    def _preparation(self, engine, command, read_ahead):
        """Runs with the composition, engine and owner locks held, so nothing changes between the checks and the resume."""
        from quantlab.trading.application import preparation

        read = partial(self._owner_facts, read_ahead)
        if command.action is UiAction.PREPARE_AUTOMATIC:
            self.prepared = ''
            view = preparation.prepare(engine, read)
            self.prepared = view.token
            return UiReceipt(True, 'completed', '', preparation=view)
        prepared, self.prepared = self.prepared, ''
        if not prepared or command.preparation is not None and command.preparation.token != prepared:
            raise DomainError('preparation_required')
        if command.action is UiAction.CONFIRM_AUTOMATIC:
            preparation.confirm(engine, command.preparation, read)
            return UiReceipt(True, 'completed', '')
        copy = preparation.clear_conflict(engine, command.preparation, lambda: back_up_ledger(engine.journal, engine.ownership_clock()))
        return UiReceipt(True, 'completed', '', copy)

    def execute(self, command):
        from quantlab.trading.application import automatic

        bundle = self.bundle
        if (
            not self.handles(command)
            or type(command.action) is not UiAction
            or type(command.expected_version) is not int
            or type(command.account_ref) is not str
            or type(command.manual_no_admission) is not bool
            or command.manual_no_admission
        ):
            return UiReceipt(False, 'validation_failed', '')
        if command.environment is Environment.LIVE or bundle.launch.environment is Environment.LIVE:
            return UiReceipt(False, 'production_orders_disabled', '')
        if bundle.launch.environment is Environment.LOCAL:
            return UiReceipt(False, 'capability_missing', '')
        if command.environment is not None and command.environment is not bundle.launch.environment:
            return UiReceipt(False, 'state_conflict', '')
        engine, owner, offset = bundle.engine, bundle.sinopac_connection, bundle.version_offset
        if engine is None:  # the refresh of the broker facts knows why it did not start
            manual = bundle.manual_runtime
            return UiReceipt(False, manual is not None and manual.error or 'capability_missing', '')
        try:
            # The official daily history takes seconds to read, so it is read before any lock. The engine writes events
            # meanwhile: a command that was current when it arrived is not refused for that.
            arrived, read_ahead = None, ()
            if command.action in (UiAction.PREPARE_AUTOMATIC, UiAction.CONFIRM_AUTOMATIC):
                arrived = engine.state.version + offset
                read_ahead = read_evidence_histories(bundle, engine)
            with bundle.lock, engine.lock, owner.lock if owner is not None else nullcontext():
                if (
                    bundle.closing
                    or bundle.resources_closed
                    or bundle.control_failed
                    or bundle.engine is not engine
                    or bundle.sinopac_connection is not owner
                    or bundle.version_offset != offset
                    or command.expected_version not in (arrived, engine.state.version + offset)
                    or command.account_ref
                    and command.account_ref not in engine.gateways
                ):
                    raise DomainError('state_conflict')
                if engine.storage_failed:
                    raise DomainError('engine_fault')  # only a restart helps; every other answer would name a remedy that cannot work
                if command.action in PREPARATION_ACTIONS:
                    return self._preparation(engine, command, read_ahead)
                resolved_reference = ''
                if command.action is UiAction.DECLARE_DAILY_NOT_SENT:
                    from quantlab.trading.application.daily_resolution import declare_daily_not_sent

                    resolved_reference = declare_daily_not_sent(engine, command.daily_not_sent, account_ref=command.account_ref)
                elif command.action is UiAction.AUTO_RESUME:
                    reason = self._health_reason(engine) or owner.settings_error
                    if reason:
                        automatic.pause_automatic(engine, reason)
                        raise DomainError(reason)
                    from quantlab.trading.application.daily_execution import records

                    if records(engine):
                        from quantlab.trading.application.preflight import record_preflight

                        for reference in sorted(engine.gateways):
                            if not any(row.account_ref == reference and row.trade_date == engine.state.trading_day for row in engine.state.preflight):
                                record_preflight(engine, reference, sinopac_preflight_facts(bundle, reference))
                    automatic.resume_automatic(engine)
                else:
                    automatic.reconcile_automatic(engine)
            return UiReceipt(True, 'daily_declared_not_sent' if command.action is UiAction.DECLARE_DAILY_NOT_SENT else 'completed', '', resolved_reference)
        except DomainError as error:
            return UiReceipt(False, error.code, '')

    @staticmethod
    def _market_closed(engine):
        """Any tradable market is past its close. The minutes of the others still count towards their own close."""
        try:
            day, now = engine.state.trading_day, engine.clock.now()
            specs = tuple(row for row in engine.catalog.instruments if row.market is Market.STOCK or is_index_future_contract(row))
            return any(calendar_for_instrument(engine.calendar, row).day_session(day).closes_at <= now for row in specs)
        except DomainError:
            return False  # no verified session: there is no close to observe

    def _observe_closes(self, engine):
        """The closes of a book whose strategies all run on minutes. Books with a daily strategy are routed before this.

        Once in a round and after the exits: the writer is held meanwhile, and one market is still open when the other closes.
        """
        from quantlab.trading.application.daily_execution import observe_closes

        if not engine.state.manual_books or not self._market_closed(engine):
            return
        observations = getattr(engine, 'manual_observations', {})
        now = engine.clock.now()
        if set(observations) != set(engine.gateways) or any(not 0 <= (now - row.as_of).total_seconds() <= 30 for row in observations.values()):
            return
        try:
            observe_closes(engine, ())  # the bars of this round are remembered already
        except DomainError:
            if engine.storage_failed:
                raise
            # Nothing is sealed without its proof. The next reconciliation names what is missing, and new risk waits for it.

    def pump(self):
        from quantlab.trading.application import automatic

        with self.queue_lock:
            batches, overflow, gap = tuple(self.queue), self.overflow, self.gap
            self.queue.clear()
            self.overflow = self.gap = False
        bundle = self.bundle
        engine, owner = bundle.engine, bundle.sinopac_connection
        if engine is None or not any(row.parameters is not None for row in engine.state.strategies):
            return
        if bundle.closing or bundle.resources_closed or bundle.control_failed or engine.state.engine_closed or engine.storage_failed:
            return
        prepared = self.sources.prepare(engine)  # may wait for the K-line store, so before any lock and only for a moment
        with bundle.lock, engine.lock, owner.lock if owner is not None else nullcontext():
            if bundle.engine is not engine or bundle.sinopac_connection is not owner:
                return
            if bundle.launch.environment in (Environment.LOCAL, Environment.LIVE):
                return
            manual = bundle.manual_runtime
            stamp = manual.stamp if manual is not None else None
            undecided = self._still_undecided((engine, owner, stamp), engine.state.trading_day)  # kept on only below, by a waiting run
            if overflow or any(old_engine is not engine or old_owner is not owner or old_stamp != stamp for old_engine, old_owner, old_stamp, _ in batches):
                self._deliver_again()  # these batches are gone
                automatic.pause_automatic(engine, 'automatic_market_gap')
                automatic.pump_automatic(engine)
                return
            if gap:
                automatic.pause_automatic(engine, 'automatic_market_gap')
                for _, _, _, bars in batches:
                    automatic.on_completed_bars(engine, bars)  # paused: remembers the bars, evaluates nothing
                automatic.pump_automatic(engine)
                return
            from quantlab.trading.application.daily_execution import records

            has_daily = bool(records(engine))
            if has_daily and not self.sources.ready(engine, prepared):
                from .daily_automatic import route_daily

                self._keep_for_later(batches, undecided, (engine, owner, stamp))
                route_daily(self, engine, (), ready=False)
                self.sources.tell(engine)
                automatic.pump_automatic(engine)
                return
            # The first minutes of the day arrive while the owner still prepares it. They are complete and come only once, so
            # they are kept whatever the health check says; only a resumed run decides on them, and only from then on.
            for _, _, _, bars in batches:
                automatic.remember_bars(engine, bars)
            if has_daily:
                from .daily_automatic import route_daily

                if route_daily(self, engine, batches, models=prepared.models if prepared is not None else None):
                    if undecided:
                        automatic.on_completed_bars(engine, tuple(undecided.values()))
                    for _, _, _, bars in batches:
                        automatic.on_completed_bars(engine, bars)
                elif not engine.state.automatic.auto_paused:
                    # The engine remembers every minute. One bar of a contract is enough to ask it again in the first round that
                    # is ready; its producer may deliver it only once, and the signal is over when the next bar has ended.
                    undecided.update((bar.instrument_id, bar) for _, _, _, bars in batches for bar in bars)
                    self.undecided = ((engine, owner, stamp), undecided) if undecided else None
                automatic.pump_automatic(engine)
                return
            try:
                reason = self._health_reason(engine)
                fee_error = getattr(self.bundle.sinopac_connection, 'fee_schedule_error', '')
                engine.fee_schedule_unreadable = bool(fee_error)
                engine.transient_automatic_reason = owner.settings_error or fee_error  # shown; a pause would hold back the exits a rule decides
                daily = engine.state.automatic.daily
                if not reason and daily.authorized_run and daily.owner_stamp != self.owner_stamp():
                    raise DomainError('state_conflict', 'automatic run belongs to a different authenticated owner')
            except DomainError as error:
                reason = error.code
            if reason:
                automatic.pause_automatic(engine, reason)
            if not reason and bundle.launch.environment is Environment.BROKER_SIMULATION:
                for _, _, _, bars in batches:
                    automatic.on_completed_bars(engine, bars)
            automatic.pump_automatic(engine)
            self._observe_closes(engine)
