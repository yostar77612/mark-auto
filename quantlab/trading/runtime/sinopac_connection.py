"""Explicit, generation-bound unified broker connection; startup is inert."""

from contextlib import suppress
from dataclasses import replace
from functools import lru_cache
from threading import Event, RLock, Thread
from time import monotonic
from uuid import uuid4
from zoneinfo import ZoneInfo

from quantlab.trading.adapters.shioaji.symbol_directory import SymbolDirectory
from quantlab.trading.application.contracts import UiAction, UiReceipt
from quantlab.trading.application.market_settings import MarketDataSettings
from quantlab.trading.application.sinopac_contracts import SinopacAccountView, SinopacConnectionView
from quantlab.trading.domain.models import Environment, Market
from quantlab.trading.domain.validation import DomainError
from .sinopac_settings import MirroredFeePreferences, SinopacSettingsStore
from .sinopac_calendar import built_in_calendar
from .sinopac_transition import transition

SINOPAC_ACTIONS = frozenset((UiAction.SAVE_AND_CONNECT_SINOPAC, UiAction.SELECT_SINOPAC_ACCOUNTS, UiAction.ACTIVATE_SINOPAC_CA, UiAction.DISCONNECT_SINOPAC))


@lru_cache(maxsize=1)
def _maintenance_fallback_calendar(factory):
    """Memoize only immutable bundled sessions; replacement factories reverify."""
    return factory()


def default_factory(environment):
    from .broker import ShioajiClientFactory
    from quantlab.trading.adapters.shioaji.sdk_loader import load_pinned_sdk

    return ShioajiClientFactory(load_pinned_sdk()).create(environment)


class SinopacConnection:
    # Defaults of the fee record for an owner that has not read any yet.
    _fee_schedule_known, _synced_fee_mirror = False, None

    def __init__(
        self,
        root,
        *,
        factory=default_factory,
        secrets=None,
        clock=None,
        timeout=8.0,
        resource_factory=None,
        environment=None,
        ledger_state_reader=None,
    ):
        from quantlab.trading.adapters.shioaji.secrets import WindowsSecretResolver
        from .market_connection import MarketClock

        if type(timeout) not in (int, float) or not 0 < timeout <= 8:
            raise DomainError('validation_failed', 'bounded connection deadline required')
        self.root, self.factory = root, factory
        self.secrets, self.clock = secrets if secrets is not None else WindowsSecretResolver(), clock or MarketClock()
        self.ledger_state_reader = ledger_state_reader
        from .stock_maintenance import StockMaintenanceStore

        self.maintenance = StockMaintenanceStore(root)
        self.settings_error = ''
        self.preferences = SinopacSettingsStore(root)
        self.configuration, self.selected = self.preferences.load()
        mirror = self.preferences.load_fee_mirror()
        self._fee_schedule_known = bool(mirror and mirror.schedule_existed)
        self._synced_fee_mirror = mirror if (mirror is not None and self.configuration.fee_discount == mirror.discount) else None
        today = self.clock.now().astimezone(ZoneInfo('Asia/Taipei')).date()
        fee_state = self.maintenance.schedule_state(today, schedule_expected=self._fee_schedule_known)
        try:
            api_key_expires_on = self.maintenance.key_expiry(self.configuration.key_ref)
        except DomainError as error:
            if error.code not in ('settings_unavailable', 'validation_failed'):
                raise
            api_key_expires_on = None
            self.settings_error = error.code
        if fee_state.timeline is not None and not fee_state.error_code:
            costs = fee_state.active
            self.configuration = replace(
                self.configuration,
                api_key_expires_on=api_key_expires_on,
                fee_discount=costs.discount,
                minimum_fee=costs.minimum_fee,
                tmf_fee_per_contract=costs.tmf_fee_per_contract,
                mxf_fee_per_contract=costs.mxf_fee_per_contract,
            )
            self.fee_timeline = fee_state.timeline
            self._fee_schedule_known = True
            self._sync_preference_fees()
        elif fee_state.error_code:
            if mirror is not None:
                self.configuration = replace(
                    self.configuration,
                    api_key_expires_on=api_key_expires_on,
                    fee_discount=mirror.discount,
                    minimum_fee=mirror.minimum_fee,
                    tmf_fee_per_contract=mirror.tmf_fee_per_contract,
                    mxf_fee_per_contract=mirror.mxf_fee_per_contract,
                )
            else:
                self.configuration = replace(self.configuration, api_key_expires_on=api_key_expires_on)
            self.fee_timeline = None
        else:
            costs = fee_state.active
            self.configuration = replace(
                self.configuration,
                api_key_expires_on=api_key_expires_on,
                fee_discount=self.configuration.fee_discount,
                minimum_fee=costs.minimum_fee,
                tmf_fee_per_contract=costs.tmf_fee_per_contract,
                mxf_fee_per_contract=costs.mxf_fee_per_contract,
            )
            self.fee_timeline = None
        if environment is not None:
            self.configuration = replace(self.configuration, environment=environment)
        self.environment = environment
        self.settings_lock = self.preferences.lock
        self.directory = SymbolDirectory(root / 'market' / 'symbol_directory.json')
        self.lock, self.done = RLock(), Event()
        self.done.set()
        self.worker = None
        self.shared = self.session = None
        self.accounts = ()
        self.query_ready = False
        self.closed, self.cleanup_unconfirmed = False, False
        self.ticket, self.deadline, self.timeout = '', 0.0, timeout
        historical = tuple(
            SinopacAccountView(row['alias'], row['label'], Market(row['market']), None, row['alias'] in self.selected, False, 'not_connected')
            for row in self.preferences.known_accounts()
        )
        self._view = SinopacConnectionView(
            settings=self.configuration,
            revision=self.preferences.advance_revision(),
            accounts=historical,
            pending_fees=fee_state.pending,
            fee_schedule_error=fee_state.error_code,
            fee_changed_today=fee_state.rate_changed_today,
        )
        self.on_connected, self.on_disconnected = lambda session: None, lambda: None
        self.on_account_query = lambda market: None  # called before each one of the connection itself
        self.resource_factory, self._resources = resource_factory, {}
        self.classifications = {}  # the last stock classification that was read, by code and exchange

    @property
    def fee_schedule_expected(self) -> bool:
        return self._fee_schedule_known

    def _current_fee_mirror(self) -> MirroredFeePreferences:
        return MirroredFeePreferences(
            discount=self.configuration.fee_discount,
            minimum_fee=self.configuration.minimum_fee,
            tmf_fee_per_contract=self.configuration.tmf_fee_per_contract,
            mxf_fee_per_contract=self.configuration.mxf_fee_per_contract,
            schedule_existed=True,
        )

    def _sync_preference_fees(self):
        """Mirror all four verified active fee values and schedule-existence flag into settings.json."""
        mirror = self._current_fee_mirror()
        if self._synced_fee_mirror == mirror:
            return
        try:
            self.preferences.save_fee_mirror(mirror)
            self._synced_fee_mirror = mirror
        except DomainError:
            pass

    @property
    def fee_schedule_error(self):
        """Shown to the owner. It holds back new entries only, so it is not a settings error."""
        return self._view.fee_schedule_error

    def _probe_ledger(self):
        from .stock_maintenance import LedgerFeeProbe, probe_engine_ledger

        reader = self.ledger_state_reader
        if callable(reader):
            try:
                probe = reader()
                if isinstance(probe, LedgerFeeProbe):
                    return probe
            except Exception:
                return LedgerFeeProbe(loaded=False, has_activity=True)
            return LedgerFeeProbe(loaded=False, has_activity=True)
        return probe_engine_ledger(None, self.root)

    @property
    def settings(self):
        return MarketDataSettings(environment=self.configuration.environment, secret_ref=self.configuration.key_ref, enabled=self._view.environment is not None)

    @property
    def status(self):
        return self.snapshot().phase

    @property
    def error(self):
        return self.snapshot().error_code

    def connection_status(self):
        return self.status

    def publish(self, **changes):
        proposed = replace(self._view, **changes)
        if proposed != self._view:
            self._view = replace(proposed, revision=self.preferences.advance_revision())

    def _publish_maintenance(self, maintenance):
        previous = self._view.pre_open
        changes = dict(api_key_remaining_days=maintenance.key.remaining_days, api_key_expiry_state=maintenance.key.state, pre_open=maintenance)
        if previous is not None:
            # Day countdown and the rolling display horizon are derived views,
            # not mutations of the authenticated owner/control context. Every
            # expiry date/state, coverage/version, issue and reminder still CASes.
            authority = replace(maintenance, key=replace(maintenance.key, remaining_days=previous.key.remaining_days), through=previous.through)
            if authority == previous:
                self._view = replace(self._view, **changes)
                return
        self.publish(**changes)

    def _refresh_fee_state(self, today):
        schedule_reader = getattr(self.maintenance, 'schedule_state', None)
        if not callable(schedule_reader):
            return None
        try:
            fee_state = schedule_reader(today, schedule_expected=self._fee_schedule_known)
        except TypeError:
            fee_state = schedule_reader(today)
        self.fee_timeline = fee_state.timeline
        if fee_state.timeline is not None and not fee_state.error_code:
            self._fee_schedule_known = True
        # A damaged or unreadable record gives no rate: the ones already in force in this process stay, nothing is switched.
        if fee_state.has_persisted_costs and not fee_state.error_code:
            updated = replace(
                self.configuration,
                fee_discount=fee_state.active.discount if fee_state.timeline is not None else self.configuration.fee_discount,
                minimum_fee=fee_state.active.minimum_fee,
                tmf_fee_per_contract=fee_state.active.tmf_fee_per_contract,
                mxf_fee_per_contract=fee_state.active.mxf_fee_per_contract,
            )
            if updated != self.configuration:
                self.configuration = updated
                self._resources.clear()
        if fee_state.timeline is not None and not fee_state.error_code:
            self._sync_preference_fees()
        if self.configuration != self._view.settings:
            self.publish(
                settings=self.configuration,
                pending_fees=fee_state.pending,
                fee_schedule_error=fee_state.error_code,
                fee_changed_today=fee_state.rate_changed_today,
            )
        elif (
            fee_state.pending != self._view.pending_fees
            or fee_state.error_code != self._view.fee_schedule_error
            or fee_state.rate_changed_today != self._view.fee_changed_today
        ):
            if fee_state.pending != self._view.pending_fees or fee_state.error_code != self._view.fee_schedule_error:
                self._resources.clear()
            self._view = replace(
                self._view,
                pending_fees=fee_state.pending,
                fee_schedule_error=fee_state.error_code,
                fee_changed_today=fee_state.rate_changed_today,
            )
        return fee_state

    def snapshot(self):
        with self.lock:
            today = self.clock.now().astimezone(ZoneInfo('Asia/Taipei')).date()
            futures_required = not self.selected or any(account.market is not Market.STOCK for account in self.accounts if account.alias in self.selected)
            try:
                self._refresh_fee_state(today)
                self._publish_maintenance(
                    self.maintenance.pre_open(
                        _maintenance_fallback_calendar(built_in_calendar), today, self.configuration.key_ref, futures_required=futures_required
                    )
                )
                self.settings_error = ''
            except DomainError as error:
                # Key dates and fees decide about new entries, which ask for them again. Exits pass through here as well,
                # so the last verified facts stay.
                self.settings_error = error.code
            if not self.closed and self.worker is not None and self.worker.is_alive() and monotonic() >= self.deadline:
                from .sinopac_transition import readiness

                self.ticket = uuid4().hex
                self.deadline = float('inf')
                self.query_ready = False
                self.publish(
                    phase='DISCONNECTED' if self._view.phase == 'CONNECTING' else self._view.phase,
                    certificate_status='UNKNOWN' if self._view.certificate_status == 'ACTIVATING' else self._view.certificate_status,
                    error_code='connection_timeout',
                    readiness=readiness(self),
                )
            if self.session is not None and not self.session.connected and self._view.phase == 'CONNECTED':
                from .sinopac_transition import readiness

                self.query_ready = False
                self.publish(phase='DISCONNECTED', error_code='session_lost', readiness=readiness(self))
            if self.shared is not None and self.shared.callback_errors:
                from .sinopac_transition import readiness

                self.query_ready = False
                self.publish(error_code='callback_failed', readiness=readiness(self))
            return self._view

    def _repair_key_expiry(self, settings):
        """An unreadable saved date is written again from the screen, as every save does; connecting never depends on it."""
        if settings.api_key_expires_on is None:
            return
        try:
            self.maintenance.key_expiry(settings.key_ref)
        except DomainError:
            with suppress(DomainError):
                self.maintenance.set_key_expiry(settings.key_ref, settings.api_key_expires_on)

    def _save_settings(self, settings, today, ledger_probe):
        from .stock_maintenance import StockMaintenanceSettings

        def costs(value):
            return StockMaintenanceSettings(
                discount=value.fee_discount,
                minimum_fee=value.minimum_fee,
                tmf_fee_per_contract=value.tmf_fee_per_contract,
                mxf_fee_per_contract=value.mxf_fee_per_contract,
            )

        shown = self._view.settings
        selected = self.selected if settings.environment is shown.environment else ()
        desired, current = costs(settings), costs(shown)
        if desired == current and settings.api_key_expires_on == shown.api_key_expires_on and settings.key_ref == shown.key_ref:
            self._repair_key_expiry(settings)
            self.preferences.save(settings, selected)
            self.configuration, self.selected = settings, selected
            return {}

        state = self.maintenance.save_maintenance(
            key_ref=settings.key_ref,
            expires_on=settings.api_key_expires_on,
            settings=desired,
            today=today,
            calendar=_maintenance_fallback_calendar(built_in_calendar),
            ledger_probe=ledger_probe,
            current=current,
            schedule_expected=self._fee_schedule_known,
            # A date field left blank as it was shown says nothing about the saved date.
            keep_expiry=settings.api_key_expires_on is None and shown.api_key_expires_on is None,
        )
        if settings.api_key_expires_on is None and shown.api_key_expires_on is None:
            with suppress(DomainError):
                settings = replace(settings, api_key_expires_on=self.maintenance.key_expiry(settings.key_ref))
        mirror = None
        if state.timeline is not None:
            active = state.active
            settings = replace(
                settings,
                fee_discount=active.discount,
                minimum_fee=active.minimum_fee,
                tmf_fee_per_contract=active.tmf_fee_per_contract,
                mxf_fee_per_contract=active.mxf_fee_per_contract,
            )
            mirror = MirroredFeePreferences(active.discount, active.minimum_fee, active.tmf_fee_per_contract, active.mxf_fee_per_contract)
        self.preferences.save(settings, selected, fee_mirror=mirror)
        if mirror is not None:
            self._synced_fee_mirror = mirror
            self._fee_schedule_known = True
        self.configuration, self.selected = settings, selected
        self.fee_timeline = state.timeline
        return dict(pending_fees=state.pending, fee_schedule_error=state.error_code, fee_changed_today=state.rate_changed_today)

    def execute(self, command):
        if type(command.cancel_pending_fees) is not bool or (command.cancel_pending_fees and command.action is not UiAction.SAVE_AND_CONNECT_SINOPAC):
            return UiReceipt(False, 'validation_failed', '')
        ledger_probe = None
        if command.action is UiAction.SAVE_AND_CONNECT_SINOPAC and not command.cancel_pending_fees:
            # Read engine ledger state before acquiring owner.lock to respect engine.lock -> owner.lock order.
            ledger_probe = self._probe_ledger()
        wait = False
        with self.lock:
            view = self.snapshot()
            if self.closed or command.action not in SINOPAC_ACTIONS:
                return UiReceipt(False, 'state_conflict', '')
            if command.connection_revision != view.revision or command.connection_generation != view.generation:
                return UiReceipt(False, 'state_conflict', '')
            if command.action is UiAction.ACTIVATE_SINOPAC_CA and self.configuration.environment is Environment.LIVE:
                return UiReceipt(False, 'production_orders_disabled', '')
            if self.worker is not None and self.worker.is_alive() or self.cleanup_unconfirmed:
                return UiReceipt(False, 'outcome_unknown' if self.cleanup_unconfirmed else 'state_conflict', '')
            if command.action is UiAction.SAVE_AND_CONNECT_SINOPAC:
                today = self.clock.now().astimezone(ZoneInfo('Asia/Taipei')).date()
                if command.cancel_pending_fees:
                    try:
                        fee_state = self.maintenance.cancel_pending_fee(today=today, schedule_expected=self._fee_schedule_known)
                    except DomainError as error:
                        return UiReceipt(False, error.code, '')
                    self.configuration = replace(
                        self.configuration,
                        fee_discount=fee_state.active.discount,
                        minimum_fee=fee_state.active.minimum_fee,
                        tmf_fee_per_contract=fee_state.active.tmf_fee_per_contract,
                        mxf_fee_per_contract=fee_state.active.mxf_fee_per_contract,
                    )
                    self.fee_timeline = fee_state.timeline
                    self._fee_schedule_known = True
                    self._resources.clear()
                    self._sync_preference_fees()
                    if self.configuration != self._view.settings:
                        self.publish(
                            settings=self.configuration,
                            pending_fees=fee_state.pending,
                            fee_schedule_error=fee_state.error_code,
                            fee_changed_today=fee_state.rate_changed_today,
                        )
                    else:
                        self._view = replace(
                            self._view,
                            settings=self.configuration,
                            pending_fees=fee_state.pending,
                            fee_schedule_error=fee_state.error_code,
                            fee_changed_today=fee_state.rate_changed_today,
                        )
                    return UiReceipt(True, 'completed', '')
                if command.sinopac_settings is None:
                    return UiReceipt(False, 'validation_failed', '')
                settings = command.sinopac_settings
                if self.environment is not None and settings.environment is not self.environment:
                    return UiReceipt(False, 'state_conflict', '')
                try:
                    changes = self._save_settings(settings, today, ledger_probe)
                except DomainError as error:
                    return UiReceipt(False, error.code, '')
                self._resources.clear()
                self.publish(
                    settings=self.configuration,
                    environment=self.configuration.environment,
                    generation=uuid4().hex,
                    phase='CONNECTING',
                    error_code='',
                    **changes,
                )
            elif command.action is UiAction.DISCONNECT_SINOPAC:
                self.publish(phase='DISCONNECTING', error_code='')
                wait = True
            elif view.phase != 'CONNECTED':
                return UiReceipt(False, 'state_conflict', '')
            if command.action is UiAction.SELECT_SINOPAC_ACCOUNTS:
                from .sinopac_transition import selection_over_capacity

                if selection_over_capacity(self, command.sinopac_accounts):
                    return UiReceipt(False, 'account_query_capacity', '')
            self.ticket, self.deadline = uuid4().hex, monotonic() + self.timeout
            self.done.clear()
            self.worker = Thread(target=transition, args=(self, command, self.ticket), name='markauto-sinopac-owner', daemon=True)
            self.worker.start()
        if wait:
            if not self.done.wait(min(self.timeout, 7.5)) or self.cleanup_unconfirmed:
                return UiReceipt(False, 'outcome_unknown', '')
            return UiReceipt(True, 'completed', '')
        return UiReceipt(True, 'connection_pending', '')

    def resources(self, account_ref):
        with self.lock:
            if self._view.phase != 'CONNECTED' or account_ref not in self.selected or self.shared is None:
                raise DomainError('capability_missing', 'selected authenticated account required')
            generation, shared = self._view.generation, self.shared
            cached = self._resources.get(account_ref)
        if cached is not None and all(capability.expires_at > self.clock.now() for capability in cached.capabilities):
            return cached
        factory = self.resource_factory
        if factory is None:
            from .sinopac_resources import generated_resources

            factory = generated_resources
        resources = factory(self, account_ref)
        with self.lock:
            if generation != self._view.generation or shared is not self.shared:
                raise DomainError('state_conflict', 'resource session changed')
            self._resources[account_ref] = resources
            return resources

    def close(self):
        with self.lock:
            if self.closed:
                return
            if self.worker is None or not self.worker.is_alive():
                from quantlab.trading.application.contracts import UiCommand

                view = self.snapshot()
                command = UiCommand(UiAction.DISCONNECT_SINOPAC, 0, connection_revision=view.revision, connection_generation=view.generation)
                self.ticket = uuid4().hex
                self.worker = Thread(target=transition, args=(self, command, self.ticket), name='markauto-sinopac-close', daemon=True)
                self.worker.start()
            self.closed = True
            self.ticket = uuid4().hex
            worker = self.worker
        worker.join(0.25)
        if worker.is_alive():
            self.cleanup_unconfirmed = True
