"""Explicit-account Shioaji composition. Read-only and disconnected by default."""

from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Callable

from quantlab.trading.domain.arithmetic import decimal_operation
from quantlab.trading.domain.execution_policy import orders_enabled
from quantlab.trading.domain.freshness import LiveMarketSettings
from quantlab.trading.domain.models import AccountSnapshot, CapabilitySnapshot, Environment, InstrumentSpec, Market, OrderPlan, OrderStatus, Quote
from quantlab.trading.domain.validation import DomainError, identity, integer
from quantlab.trading.domain.ticks import Tick
from quantlab.trading.ports.contracts import (
    BrokerOrder,
    BrokerPosition,
    CommandReceipt,
    ConnectionState,
    DataBatch,
    OrderEvent,
    RemoteSnapshot,
    SettlementItem,
    SubmissionReceipt,
    SubscriptionReceipt,
)
from quantlab.trading.ports.interfaces import Clock
from quantlab.trading.ports.tick_stream import TickLoss
from quantlab.trading.ports.manual import ManualAccountObservation, UnmappedBrokerOrder
from . import market_data
from .execution_stream import ExecutionStream, Result, unavailable
from .sdk_facade import ShioajiSDKFacade
from .shared_session import SharedFacadeView
from .tick_stream import ShioajiTickStream, watch_tick
from .stock_grid import validate_stock_grid
from .mapping import account_from_sdk, order_from_sdk, position_from_sdk, sdk_order_fields, settlement_from_sdk, stock_sdk_quantity
from .sdk import (
    SDK_VERSION,
    InstrumentBinding,
    SDKClient,
    SecretResolver,
    TradeDateResolver,
    query_error,
    sdk_decimal,
    sdk_price,
    sdk_text,
    sdk_value,
)


PENDING_PREFIX = 'pending-'


def _pending_fills(report, quantity: int):
    if report.status is OrderStatus.SUBMITTING and report.cumulative_quantity:
        status = OrderStatus.FILLED if report.cumulative_quantity == quantity else OrderStatus.PARTIALLY_FILLED
        return replace(report, status=status)
    return report


def order_tag(local_order_id: str) -> str:
    """Short SDK custom_field that lets an unknown submission be found again."""
    return local_order_id[:6]


UNRESOLVED_POSITION = 'external position has unresolved instrument'


class ShioajiAdapter:
    def __init__(
        self,
        client: SDKClient,
        clock: Clock,
        environment: Environment,
        accounts: dict[str, object],
        bindings: tuple[InstrumentBinding, ...],
        capabilities: tuple[CapabilitySnapshot, ...],
        allocations: dict[str, Decimal],
        *,
        sdk_version: str,
        secret_resolver: SecretResolver | None = None,
        read_only: bool = True,
        execution_enabled: bool = False,
        share_unit: object = 'Share',
        session_resolver: TradeDateResolver | None = None,
        quote_version: object = None,
        market_settings: LiveMarketSettings = LiveMarketSettings(),
    ) -> None:
        if sdk_version != SDK_VERSION or environment not in (Environment.BROKER_SIMULATION, Environment.LIVE):
            raise DomainError('capability_missing', 'unsupported SDK/environment')
        if type(read_only) is not bool or type(execution_enabled) is not bool:
            raise DomainError('validation_failed', 'execution flags')
        self.client, self.clock, self.environment = client, clock, environment
        self.accounts, self.allocations = dict(accounts), dict(allocations)
        self.bindings = {item.spec.instrument_id: item for item in bindings}
        self.capabilities = {item.account_ref: item for item in capabilities}
        self.secret_resolver = secret_resolver
        self.read_only, self.execution_enabled, self.share_unit = read_only, execution_enabled, share_unit
        self.session_resolver = session_resolver
        self.quote_version = quote_version
        self._execution_stream: ExecutionStream | None = None
        # The execution runtime may value positions before its first query round.
        # Do not let that early read issue an implicit snapshot.
        self._stream_requested = environment is Environment.BROKER_SIMULATION and isinstance(client, SharedFacadeView) and not read_only
        self.connected = False
        self.disconnected_at: datetime | None = None
        self.subscription_limit = market_settings.subscription_limit
        self.trades: dict[str, object] = {}
        self.orders: dict[str, BrokerOrder] = {}
        self.sequence = 0
        self.account_sequences: dict[str, int] = {account_ref: 0 for account_ref in self.accounts}
        self.event_log: list[OrderEvent] = []
        self.subscriptions: dict[str, tuple[str, ...]] = {}
        self.subscribed_at: dict[str, datetime] = {}
        self.subscription_counter = 0
        self.waiting_quotes: dict[str, Quote] = {}
        self.quote_times: dict[str, str] = {}
        self.quotes_empty = False  # the last quote query brought no row at all
        self.positions_read: dict[str, tuple[tuple[BrokerPosition, ...], datetime]] = {}  # by account, with the time of the read
        self.read_positions: Callable[[str, datetime | None, object], bool] = lambda *facts: True
        # Legacy injected account-only clients keep their original surface.
        # The pinned facade is the explicit capability for SDK tick callbacks.
        self.tick_stream = (
            ShioajiTickStream(
                client, clock, bindings, session_resolver, lambda: self.connected, market_settings, self._session_down, tick_normalizer=watch_tick
            )
            if isinstance(client, ShioajiSDKFacade)
            else None
        )
        if self._stream_requested and self.tick_stream is not None:
            self.tick_stream.defer_diagnostics = True
        if set(self.accounts) != set(self.allocations) or set(self.accounts) != set(self.capabilities):
            raise DomainError('validation_failed', 'explicit account configuration incomplete')
        for account_ref, capability in self.capabilities.items():
            identity(account_ref)
            if capability.environment is not environment:
                raise DomainError('capability_missing', 'capability environment mismatch')

    @staticmethod
    def _account_identity(account: object) -> tuple[str, str, str]:
        return tuple(sdk_text(sdk_value(account, name)) for name in ('account_type', 'broker_id', 'account_id'))

    def connect(self, secret_ref: str, environment: Environment) -> ConnectionState:
        if environment is not self.environment or self.secret_resolver is None:
            raise DomainError('capability_missing', 'explicit secret reference/environment required')
        identity(secret_ref)
        try:
            credentials = self.secret_resolver.broker_credentials(secret_ref)
            logged_in = self.client.login(api_key=credentials.api_key, secret_key=credentials.secret_key, subscribe_trade=True)
            actual = {self._account_identity(account) for account in logged_in}
            if any(self._account_identity(account) not in actual for account in self.accounts.values()):
                self.client.logout()
                raise DomainError('capability_missing', 'configured account not returned by login')
        except DomainError:
            raise
        except Exception:
            raise DomainError('capability_missing', 'broker connection failed; inspect sanitized diagnostics') from None
        self.connected = True
        return ConnectionState(environment, True, tuple(self.accounts), self.clock.now())

    def attach_authenticated(self) -> ConnectionState:
        """Adopt an explicitly injected session after checking its actual accounts."""
        try:
            actual = {self._account_identity(account) for account in self.client.list_accounts()}
        except Exception:
            raise DomainError('capability_missing', 'account query unavailable') from None
        if any(self._account_identity(account) not in actual for account in self.accounts.values()):
            raise DomainError('capability_missing', 'account session mismatch')
        self.connected = True
        return ConnectionState(self.environment, True, tuple(self.accounts), self.clock.now())

    def activate_certificate(self, secret_ref: str) -> bool:
        if self.secret_resolver is None or not self.connected:
            raise DomainError('capability_missing', 'certificate reference/session required')
        identity(secret_ref)
        credentials = self.secret_resolver.certificate_credentials(secret_ref)
        try:
            activated = self.client.activate_ca(ca_path=credentials.ca_path, ca_passwd=credentials.ca_password, person_id=credentials.person_id)
        except Exception:
            raise DomainError('capability_missing', 'certificate activation failed') from None
        if activated is not True:
            raise DomainError('capability_missing', 'certificate activation not confirmed')
        return True

    def disconnect(self) -> None:
        if self._execution_stream is not None:
            self._session_down()  # fence the fast-path cache before slow native detach
        try:
            if self.client.logout() is False:
                raise DomainError('outcome_unknown', 'broker logout unconfirmed')
        finally:
            self._session_down()

    def _session_down(self, *args: object) -> None:
        """Record SDK session loss without logging in or scheduling recovery."""
        if self.connected:
            self.disconnected_at = self.clock.now()
        self.connected = False
        if self._execution_stream is not None and not self._execution_stream.closed:
            self._execution_stream.invalidate()

    def _account(self, account_ref: str) -> object:
        if not self.connected or account_ref not in self.accounts:
            raise DomainError('capability_missing', 'disconnected or unknown explicit account')
        capability = self.capabilities[account_ref]
        if not capability.can_query or capability.expires_at <= self.clock.now():
            raise DomainError('capability_missing', 'query capability missing/expired')
        return self.accounts[account_ref]

    def inspect(self, account_ref: str) -> CapabilitySnapshot:
        self._account(account_ref)
        evidence = self.capabilities[account_ref]
        signed = getattr(self.accounts[account_ref], 'signed', False) is True
        enabled = orders_enabled(self.environment) and not self.read_only and self.execution_enabled and signed
        if self.environment is Environment.LIVE:
            enabled = enabled and evidence.ca_ready
        return replace(evidence, can_trade=evidence.can_trade and enabled)

    def resolve(self, instrument_id: str) -> InstrumentSpec:
        if instrument_id not in self.bindings:
            raise DomainError('instrument_unresolved', 'explicit real-month binding required')
        binding = self.bindings[instrument_id]
        try:
            contract = self.client.contracts.get(binding.sdk_code)
            info = self.client.contracts.info(contract)
        except Exception:
            raise DomainError('instrument_unresolved', 'broker contract query failed') from None
        if sdk_text(sdk_value(contract, 'code')) != binding.sdk_code:
            raise DomainError('instrument_unresolved', 'broker returned different contract')
        spec = binding.spec
        if spec.market is not Market.STOCK:
            if sdk_text(sdk_value(info, 'delivery_month')) != spec.delivery_month or sdk_value(info, 'delivery_date') != spec.expiry:
                raise DomainError('instrument_unresolved', 'delivery month/expiry evidence changed')
            if sdk_decimal(sdk_value(info, 'multiplier'), 'multiplier') != spec.multiplier:
                raise DomainError('instrument_unresolved', 'contract specification changed')
            basis = sdk_text(sdk_value(info, 'tick_basis'))
            rule = sdk_value(info, 'tick_rule')
            if basis == 'fixed':
                if rule is not None or spec.price_bands or sdk_decimal(sdk_value(info, 'tick'), 'tick') != spec.tick_size:
                    raise DomainError('instrument_unresolved', 'fixed tick evidence changed')
            elif basis == 'price':
                if sdk_text(rule) != spec.tick_rule_id or not spec.price_bands:
                    raise DomainError('instrument_unresolved', 'explicit price-band profile required')
                if self.client.contracts.tick_bands(info) != spec.price_bands:
                    raise DomainError('instrument_unresolved', 'authoritative price bands changed')
            else:
                raise DomainError('instrument_unresolved', 'unsupported or unknown tick basis')
        else:
            validate_stock_grid(spec, binding.sdk_code, sdk_text(sdk_value(contract, 'exchange')), binding.stock_grid, self.clock.now())
            if (
                sdk_text(sdk_value(info, 'currency')) != 'TWD'
                or sdk_decimal(sdk_value(info, 'unit'), 'stock lot') != spec.lot_size
                or getattr(info, 'trading_suspended', True) is not False
            ):
                raise DomainError('instrument_unresolved', 'stock currency, lot or trading suspension unknown')
        return spec

    def settlements(self, account_ref: str) -> tuple[SettlementItem, ...]:
        account = self._account(account_ref)
        if self._account_identity(account)[0] != 'S':
            return ()
        try:
            raw = self.client.settlements(account=account)
        except Exception as exc:
            raise query_error(exc, 'settlement query unavailable') from None
        return tuple(settlement_from_sdk(item, account_ref) for item in raw)

    @decimal_operation
    def snapshot(self, account_ref: str) -> AccountSnapshot:
        account = self._account(account_ref)
        futures = self._account_identity(account)[0] == 'F'
        try:
            balance = self.client.margin(account=account) if futures else self.client.account_balance(account=account)
            limits = balance if futures else self.client.trading_limits(account=account)
        except Exception as exc:
            raise query_error(exc, 'account query unavailable') from None
        reserved = sum((max(Decimal('0'), item.amount) for item in self.settlements(account_ref)), Decimal('0'))
        snapshot = account_from_sdk(
            balance, limits, account_ref, self.environment, self.allocations[account_ref], reserved, self.clock.now(), self.sequence, futures=futures
        )
        if futures:
            return snapshot
        holdings = self.list(account_ref)
        equity = snapshot.settled_cash
        for position in holdings:
            quote = self.latest(position.instrument_id)
            if quote is None or not 0 <= (self.clock.now() - quote.source_at).total_seconds() <= 30:
                raise DomainError('stale_quote', 'securities equity requires fresh valuation')
            equity += position.quantity * quote.last
        return replace(snapshot, equity=equity)

    def list(self, account_ref: str, *, manual: bool = False) -> tuple[BrokerPosition, ...]:
        account = self._account(account_ref)
        try:
            raw_positions = self.client.list_positions(account=account, unit=self.share_unit)
        except Exception as exc:
            raise query_error(exc, 'position query unavailable') from None
        result = []
        for raw in raw_positions:
            code = sdk_text(sdk_value(raw, 'code'))
            matches = [binding for binding in self.bindings.values() if binding.sdk_code == code]
            if len(matches) != 1:
                raise DomainError('reconciliation_required', UNRESOLVED_POSITION)
            binding = matches[0]
            sellable = None
            if binding.spec.market is Market.STOCK:
                # Yesterday inventory is a conservative bound, not proof that
                # reserved, pledged or already pending sells are available.
                sellable = 0
            position = position_from_sdk(raw, account_ref, binding, sellable)
            if manual and binding.spec.market is Market.STOCK:
                if (
                    sdk_text(sdk_value(raw, 'cond')) != 'Cash'
                    or sdk_text(sdk_value(raw, 'direction')) != 'Buy'
                    or any(sdk_decimal(sdk_value(raw, field), field) != 0 for field in ('margin_purchase_amount', 'collateral', 'short_sale_margin'))
                ):
                    raise DomainError('reconciliation_required', 'manual stock scope requires observed unfinanced cash-long inventory')
                position = replace(position, source='SHIOAJI_OBSERVED_UNFINANCED_CASH_LONG')
            result.append(position)
        return tuple(result)

    def _execution(self, plan: OrderPlan) -> object:
        if not orders_enabled(self.environment):
            raise DomainError('production_orders_disabled')
        account = self._account(plan.account_ref)
        capability = self.inspect(plan.account_ref)
        if plan.environment is not self.environment or not capability.can_trade or plan.deadline <= self.clock.now():
            raise DomainError('capability_missing', 'execution disabled, expired, or wrong environment')
        spec = self.resolve(plan.instrument_id)
        if spec.market not in capability.markets:
            raise DomainError('capability_missing', 'market capability missing')
        expected_type = 'S' if spec.market is Market.STOCK else 'F'
        if self._account_identity(account)[0] != expected_type:
            raise DomainError('capability_missing', 'market and explicit broker account type mismatch')
        return account

    def submit(self, plan: OrderPlan, local_order_id: str) -> SubmissionReceipt:
        """DomainError means nothing was sent; any uncertainty after the SDK call is an UNKNOWN receipt."""
        identity(local_order_id)
        account = self._execution(plan)
        if local_order_id in self.orders:
            raise DomainError('state_conflict', 'adapter must not resubmit an existing local command')
        binding = self.bindings[plan.instrument_id]
        fields = sdk_order_fields(plan, binding, account, odd_lot=self.capabilities[plan.account_ref].odd_lot)
        fields['custom_field'] = order_tag(local_order_id)
        try:
            order = self.client.Order(**fields)
        except Exception:
            raise DomainError('validation_failed', 'broker order construction rejected') from None
        contract = self.client.contracts.get(binding.sdk_code)
        pending = BrokerOrder(local_order_id, plan, 0, Decimal('0'), OrderStatus.UNKNOWN, PENDING_PREFIX + local_order_id, self.clock.now())
        self.orders[local_order_id] = pending
        try:
            trade = self.client.place_order(contract, order)
        except DomainError:
            # The facade refuses before it reaches the native SDK.
            del self.orders[local_order_id]
            raise
        except Exception:
            return SubmissionReceipt(local_order_id, None, OrderStatus.UNKNOWN, self.clock.now(), False, 'outcome_unknown')
        try:
            normalized = order_from_sdk(trade, local_order_id, plan, binding, self.clock.now())
            if normalized.status is OrderStatus.SUBMITTING and not normalized.broker_order_ref.strip():
                return SubmissionReceipt(local_order_id, None, OrderStatus.UNKNOWN, self.clock.now(), False, 'outcome_unknown')
            # Keep the receipt pending until the engine applies the execution economics.
            observed = _pending_fills(normalized, plan.quantity)
            self.trades[local_order_id], self.orders[local_order_id] = trade, observed
            # The receipt already records an accepted exit. Only entries need a reservation update.
            if not plan.reduce_only or observed.status is not OrderStatus.ACCEPTED or observed.cumulative_quantity:
                self._record(observed)
        except Exception:
            return SubmissionReceipt(local_order_id, None, OrderStatus.UNKNOWN, self.clock.now(), False, 'outcome_unknown')
        return SubmissionReceipt(local_order_id, normalized.broker_order_ref, normalized.status, self.clock.now())

    def adopt_order(self, local_order_id: str, broker_order_ref: str) -> None:
        """Bind an observed broker order to an unknown local intent. Never sends anything."""
        pending = self.orders.get(local_order_id)
        if pending is None or pending.broker_order_ref != PENDING_PREFIX + local_order_id:
            raise DomainError('state_conflict', 'only an unknown local submission can adopt a broker order')
        self.orders[local_order_id] = replace(pending, broker_order_ref=broker_order_ref)

    def release_unsent(self, local_order_id: str) -> None:
        """Forget an unknown submission the owner declared never sent. Never sends anything."""
        self.orders.pop(local_order_id, None)

    def _economics_match(self, pending: BrokerOrder, trade: object) -> bool:
        binding = self.bindings[pending.plan.instrument_id]
        raw_order = sdk_value(trade, 'order')
        quantity, _ = stock_sdk_quantity(pending.plan, binding, odd_lot=self.capabilities[pending.plan.account_ref].odd_lot)
        return (
            sdk_text(sdk_value(sdk_value(trade, 'contract'), 'code')) == binding.sdk_code
            and sdk_text(sdk_value(raw_order, 'action')) == ('Buy' if pending.plan.side.value == 'BUY' else 'Sell')
            and sdk_value(raw_order, 'quantity') == quantity
            and sdk_decimal(sdk_value(raw_order, 'price'), 'order price') == pending.plan.limit_price
        )

    def _unknown_submissions(self, account_ref: str) -> tuple[BrokerOrder, ...]:
        return tuple(
            order for order in self.orders.values() if order.plan.account_ref == account_ref and order.broker_order_ref == PENDING_PREFIX + order.local_order_id
        )

    @decimal_operation
    def _record(self, order: BrokerOrder, previous: BrokerOrder | None = None) -> None:
        if order.status is OrderStatus.SUBMITTING:
            return
        old_quantity = previous.cumulative_quantity if previous else 0
        old_average = previous.average_price if previous else Decimal('0')
        delta = order.cumulative_quantity - old_quantity
        price = (order.average_price * order.cumulative_quantity - old_average * old_quantity) / delta if delta else Decimal('0')
        self.sequence += 1
        account_ref = order.plan.account_ref
        self.account_sequences[account_ref] += 1
        sequence = self.account_sequences[account_ref]
        event = OrderEvent(
            f'shioaji-{account_ref}-{order.broker_order_ref}-{sequence}',
            order.local_order_id,
            order.broker_order_ref,
            order.status,
            order.cumulative_quantity,
            delta,
            price,
            self.clock.now(),
            sequence,
            'SHIOAJI_QUERY',
        )
        self.event_log.append(event)

    @decimal_operation
    def _change(self, local_order_id: str, price: Decimal | None, quantity: int | None) -> CommandReceipt:
        if local_order_id not in self.trades:
            raise DomainError('reconciliation_required', 'unknown trade cannot cancel/amend blindly')
        previous = self.orders[local_order_id]
        # A later risk-reducing mutation has its own admission deadline. The
        # original entry intent's 30-second TTL does not expire an open order.
        now = self.clock.now()
        self._execution(replace(previous.plan, decision_at=now, deadline=now + timedelta(seconds=30)))
        if previous.status not in (OrderStatus.ACCEPTED, OrderStatus.PARTIALLY_FILLED):
            raise DomainError('state_conflict', 'order not active')
        status, unknown = previous.status, False
        try:
            if price is None:
                self.client.cancel_order(self.trades[local_order_id])
                status = OrderStatus.CANCEL_PENDING
            else:
                spec = self.bindings[previous.plan.instrument_id].spec
                spec.validate_price(price)
                amount = previous.plan.quantity if quantity is None else quantity
                if type(amount) is not int or not previous.cumulative_quantity < amount <= previous.plan.quantity:
                    raise DomainError('validation_failed', 'only reducing amendment supported')
                changed_plan = replace(previous.plan, quantity=amount, limit_price=price)
                if quantity is None:
                    self.client.update_order(self.trades[local_order_id], price=sdk_price(price))
                else:
                    sdk_quantity, _ = stock_sdk_quantity(
                        changed_plan, self.bindings[spec.instrument_id], odd_lot=self.capabilities[changed_plan.account_ref].odd_lot
                    )
                    self.client.update_order(self.trades[local_order_id], price=sdk_price(price), qty=sdk_quantity)
        except DomainError:
            raise
        except Exception:
            unknown = True
        # An unknown amendment leaves the order itself working; only an unknown cancel makes the order state unknown.
        if unknown and price is None:
            status = OrderStatus.UNKNOWN
        # Neither SDK command return implies a terminal exchange result.
        self.orders[local_order_id] = replace(previous, status=status, updated_at=self.clock.now())
        return CommandReceipt(
            f'change-{local_order_id}-{self.sequence}',
            True,
            OrderStatus.UNKNOWN if unknown else status,
            local_order_id,
            self.clock.now(),
            'outcome_unknown' if unknown else '',
        )

    def cancel(self, local_order_id: str) -> CommandReceipt:
        return self._change(local_order_id, None, None)

    def amend(self, local_order_id: str, price: Decimal, quantity: int | None = None) -> CommandReceipt:
        return self._change(local_order_id, price, quantity)

    def _refresh_orders(self, account_ref: str, *, require_healthy: bool = False) -> tuple[tuple[BrokerOrder, ...], tuple[UnmappedBrokerOrder, ...]]:
        account = self._account(account_ref)
        try:
            updated = self.client.update_status(account=account)
            trades = self.client.list_trades()
            if require_healthy:
                health = self.client.trade_cache_health(account=account)
                reasons = sdk_value(health, 'reasons')
                if updated is not None or sdk_text(sdk_value(health, 'state')) != 'Healthy' or not isinstance(reasons, (list, tuple)) or reasons:
                    raise DomainError('reconciliation_required', 'broker order cache is not healthy')
        except Exception as exc:
            raise query_error(exc, 'order query unavailable; no retry submission') from None
        expected = self._account_identity(account)
        observed, unmapped = [], []
        for trade in trades:
            raw_order = sdk_value(trade, 'order')
            if self._account_identity(sdk_value(raw_order, 'account')) != expected:
                continue
            raw_id = str(sdk_value(raw_order, 'id'))
            matches = [order for order in self.orders.values() if order.broker_order_ref == raw_id]
            if len(matches) > 1:
                raise DomainError('reconciliation_required', 'ambiguous broker order reference')
            if not matches:
                # The manual book finds a submission of unknown outcome again by its own tag plus identical economics.
                # The generic refresh keeps quarantining every unmapped broker order.
                candidates = [order for order in self._unknown_submissions(account_ref) if self._economics_match(order, trade)]
                tagged = [order for order in candidates if require_healthy and getattr(raw_order, 'custom_field', '') == order_tag(order.local_order_id)]
                if len(tagged) != 1:
                    unmapped.append(UnmappedBrokerOrder(raw_id, tuple(order.local_order_id for order in candidates)))
                    continue
                matches = [replace(tagged[0], broker_order_ref=raw_id)]
                self.orders[tagged[0].local_order_id] = matches[0]
            previous = matches[0]
            if require_healthy:
                binding = self.bindings[previous.plan.instrument_id]
                expected_quantity, _ = stock_sdk_quantity(previous.plan, binding, odd_lot=self.capabilities[account_ref].odd_lot)
                expected_side = 'Buy' if previous.plan.side.value == 'BUY' else 'Sell'
                if (
                    type(sdk_value(raw_order, 'quantity')) is not int
                    or sdk_value(raw_order, 'quantity') != expected_quantity
                    or sdk_text(sdk_value(raw_order, 'action')) != expected_side
                ):
                    raise DomainError('reconciliation_required', 'owned broker order economics changed outside this intent')
            normalized = order_from_sdk(trade, previous.local_order_id, previous.plan, self.bindings[previous.plan.instrument_id], self.clock.now())
            normalized = _pending_fills(normalized, previous.plan.quantity)
            if normalized.status is OrderStatus.SUBMITTING and previous.status is not OrderStatus.SUBMITTING:
                normalized = replace(normalized, status=OrderStatus.UNKNOWN)
            if normalized.cumulative_quantity < previous.cumulative_quantity:
                raise DomainError('reconciliation_required', 'broker cumulative fill regressed')
            if (normalized.status, normalized.cumulative_quantity) != (previous.status, previous.cumulative_quantity):
                self._record(normalized, previous)
            self.trades[previous.local_order_id], self.orders[previous.local_order_id] = trade, normalized
            observed.append(normalized)
        return tuple(observed), tuple(unmapped)

    def refresh(self, account_ref: str) -> RemoteSnapshot:
        _, unmapped = self._refresh_orders(account_ref)
        if unmapped:
            raise DomainError('reconciliation_required', 'unmapped external/unknown broker order requires explicit adoption')
        orders = tuple(order for order in self.orders.values() if order.plan.account_ref == account_ref)
        return RemoteSnapshot(self.snapshot(account_ref), orders, self.list(account_ref), self.account_sequences[account_ref], self.clock.now())

    def observe_manual(self, account_ref: str, after_sequence: int = 0) -> ManualAccountObservation:
        """Completed scoped refresh + healthy cache + independent positions.

        No account_balance, trading_limits or margin values are fabricated or
        requested here. A missing working order remains missing for the caller.
        read_positions gets the time of the last read and the present orders. When
        it declines, the last positions stand and the observation is as old as they.
        """
        integer(after_sequence, 'event cursor')
        orders, unmapped = self._refresh_orders(account_ref, require_healthy=True)
        kept = self.positions_read.get(account_ref)
        remote = tuple((order.local_order_id, order.status, order.cumulative_quantity) for order in orders), unmapped
        if self.read_positions(account_ref, kept[1] if kept else None, remote) or kept is None:
            self.positions_read.pop(account_ref, None)  # a failed query leaves nothing to go by
            kept = self.positions_read[account_ref] = self.list(account_ref, manual=True), self.clock.now()
        positions, as_of = kept
        events = self._events_after(account_ref, after_sequence)
        amended = []
        for order in orders:
            trade = self.trades[order.local_order_id]
            raw = sdk_value(sdk_value(trade, 'status'), 'modified_price')
            if raw is None or sdk_decimal(raw, 'modified price') == 0:
                raw = sdk_value(sdk_value(trade, 'order'), 'price')
            if raw is not None:
                price = sdk_decimal(raw, 'observed modified price')
                if price > 0:
                    amended.append((order.local_order_id, price))
        return ManualAccountObservation(account_ref, self.environment, orders, positions, events, as_of, amended_prices=tuple(amended), unmapped=unmapped)

    def events(self, account_ref: str, after_sequence: int = 0) -> tuple[OrderEvent, ...]:
        integer(after_sequence, 'event cursor')
        self.refresh(account_ref)
        return self._events_after(account_ref, after_sequence)

    def _events_after(self, account_ref: str, after_sequence: int) -> tuple[OrderEvent, ...]:
        events = []
        for event in self.event_log:
            if event.sequence <= after_sequence:
                continue
            order = self.orders.get(event.local_order_id)
            if order is None or order.plan.account_ref != account_ref:
                continue
            # Preserve sequence numbers already allocated by the old writer.
            event = _pending_fills(event, order.plan.quantity)
            if event.status is OrderStatus.SUBMITTING:
                event = replace(event, status=OrderStatus.UNKNOWN)
            events.append(event)
        return tuple(events)

    def history(self, instrument_id: str, start: datetime, end: datetime) -> DataBatch:
        return market_data.history(self, instrument_id, start, end)

    def subscribe(self, instrument_ids: tuple[str, ...]) -> SubscriptionReceipt:
        return market_data.subscribe(self, instrument_ids)

    def unsubscribe(self, subscription_id: str) -> None:
        market_data.unsubscribe(self, subscription_id)

    def sync_quote_streams(self, ordered_ids: tuple[str, ...], protected: frozenset[str] = frozenset()) -> dict[str, DomainError]:
        """Slow query worker only. Never replace the independent bar subscription."""
        if self.environment is not Environment.BROKER_SIMULATION:
            return dict.fromkeys((*ordered_ids, *protected), unavailable())
        self._stream_requested = True
        try:
            if self._execution_stream is None:
                if not self.connected or self.quote_version != 'v1' or self.session_resolver is None or not isinstance(self.client, SharedFacadeView):
                    raise unavailable()
                self._execution_stream = ExecutionStream(self, self.client.execution_quote_view(), self._session_down)
            if self.tick_stream is not None:
                self.tick_stream.defer_diagnostics = True
                self.tick_stream.flush_diagnostics()
            return self._execution_stream.sync(ordered_ids, protected)
        except DomainError as exc:
            return dict.fromkeys((*ordered_ids, *protected), exc)
        except Exception:
            return dict.fromkeys((*ordered_ids, *protected), unavailable())

    def stream_quotes(self, ordered_ids: tuple[str, ...]) -> dict[str, Result]:
        """Fast path: no SDK operations, account query lock or bar deque reads."""
        return self._execution_stream.latest(ordered_ids) if self._execution_stream is not None else dict.fromkeys(ordered_ids, unavailable())

    def drain_quote_older_trades(self, ordered_ids: tuple[str, ...]) -> dict[str, datetime]:
        """Known regular older trades, for a bounded worker log only."""
        if self.environment is not Environment.BROKER_SIMULATION or self._execution_stream is None:
            return {}
        return self._execution_stream.drain_older_trades(ordered_ids)

    def quote_book_activity(self, ordered_ids: tuple[str, ...]) -> dict[str, datetime]:
        """Cache-only notice evidence; never refreshes an executable Quote."""
        if self.environment is not Environment.BROKER_SIMULATION or self._execution_stream is None:
            return {}
        return self._execution_stream.book_activity(ordered_ids)

    def bootstrap_quotes(self, ordered_ids: tuple[str, ...], *, deadline: float | None = None) -> dict[str, Result]:
        return self._execution_stream.bootstrap(ordered_ids, deadline) if self._execution_stream is not None else {}

    def latest(self, instrument_id: str) -> Quote | None:
        if self._stream_requested:
            value = self.stream_quotes((instrument_id,))[instrument_id]
            if isinstance(value, DomainError):
                raise value
            return value
        return market_data.latest(self, instrument_id)

    def latest_many(self, instrument_ids: tuple[str, ...]) -> dict[str, Quote | DomainError | None]:
        return self.stream_quotes(instrument_ids) if self._stream_requested else market_data.latest_many(self, instrument_ids)

    def drain_ticks(self, max_items: int) -> tuple[Tick, ...]:
        return market_data.drain_ticks(self, max_items)

    def drain_tick_losses(self) -> tuple[TickLoss, ...]:
        return self.tick_stream.drain_tick_losses() if self.tick_stream is not None else ()
