"""One authenticated native owner with detachable consumers.

Native callback setters are installed once; subscribing to the same quote from
the terminal and a trading view retains one remote subscription. A consumer's
logout only releases its leases. Only the owner can log out the native client.
"""

from __future__ import annotations

import logging
from collections import deque
from dataclasses import dataclass, field
from math import isfinite
from threading import Lock, RLock
from time import monotonic
from typing import Callable

from quantlab.trading.domain.models import Environment
from quantlab.trading.domain.validation import DomainError, identity
from .sdk import sdk_text, sdk_value
from .sdk_facade import ShioajiSDKFacade, _contract_identity

logger = logging.getLogger(__name__)

_TOTAL_LIMIT = 200
# Leave room for 68 execution tick/book pairs even when the market UI and
# scanners arrive first. The terminal's own 20-slot watch limit still applies.
_AUXILIARY_LIMIT = 64
_ENGINE_CONSUMERS = frozenset(('execution', 'engine'))
_QUOTE_HISTORY_LIMIT = 16384


def _start_expired(now: float, completed: float) -> bool:
    """Exact five-second boundary for the accepted monotonic values."""
    if type(now) is type(completed):
        delta = now - completed
        # Integer subtraction is exact. A float result strictly to either
        # side of 5 has the same ordering as its exact represented difference.
        # At equality, however, rounding may have reached 5 one instant early.
        if type(now) is int or delta != 5:
            return delta >= 5
    # Also compare mixed int/float exactly: converting the integer operand
    # to a binary64 value before subtraction could lose whole seconds.
    current_num, current_den = now.as_integer_ratio()
    completed_num, completed_den = completed.as_integer_ratio()
    return current_num * completed_den >= (completed_num + 5 * completed_den) * current_den


def _quote_identity(key: tuple) -> tuple | None:
    # The wire code, not optional Contract V2 metadata, identifies the event
    # stream. Be conservative across old/aliased market-watch objects.
    return key[1:4] if key[0] == 'quote' else None


@dataclass
class _Lease:
    release: Callable[[], object]
    started_by: _QuoteEndpoint
    holders: set[_QuoteEndpoint] = field(default_factory=set)
    # Empty holders means the native result is unknown. Retain the slot and
    # the identity of the initiating view until a release succeeds.
    uncertain: _QuoteEndpoint | None = None

    def uses_auxiliary(self) -> bool:
        return any(view._name not in _ENGINE_CONSUMERS for view in self.holders) or (
            self.uncertain is not None and self.uncertain._name not in _ENGINE_CONSUMERS
        )


class SharedSDKSession:
    def __init__(self, facade: ShioajiSDKFacade):
        self.facade = facade
        self._lock, self._operations = RLock(), Lock()
        # Native subscribe/callback registration has no vendor timeout. Never
        # make a protective order wait behind it. Detach revokes first under
        # _operations, then drains in-flight stream work under _subscriptions.
        self._subscriptions = Lock()
        self._consumers: dict[str, _QuoteEndpoint] = {}
        self._callbacks: dict[str, dict[str, Callable]] = {}
        self._installed: set[str] = set()
        self._leases: dict[tuple, _Lease] = {}
        self._bootstrap_codes: set[str] = set()
        self._pair_claims: set[tuple] = set()
        self._retired_quotes: set[tuple] = set()
        self._history_overflow = False
        # One owner-wide ledger of native-acquire completion upper bounds.
        # _subscriptions serializes this ledger and the sole pending attempt.
        self._starts: deque[float] = deque()
        self._start_pending = False
        self._start_clock_failed = False
        self._last_start_clock: float | None = None
        self._logged_errors = 0
        self._authenticated = False
        self._closed = False
        self.logout_confirmed = False
        self.callback_errors = 0
        self.last_callback_error = ''

    def login(self, *, api_key: str, secret_key: str) -> list[object]:
        with self._operations:
            if self._authenticated or self._closed:
                raise DomainError('capability_missing', 'session owner cannot log in twice')
            accounts = self.facade.login(api_key=api_key, secret_key=secret_key, subscribe_trade=True)
            self._authenticated = True
            return accounts

    def consumer(self, name: str) -> 'SharedFacadeView':
        identity(name)
        with self._lock:
            if self._closed or not self._authenticated or name in self._consumers:
                raise DomainError('capability_missing', 'authenticated unique session consumer required')
            view = SharedFacadeView(self, name)
            self._consumers[name] = view
            return view

    def execution_quote_view(self, parent: SharedFacadeView) -> ExecutionQuoteView:
        with self._lock:
            self._active(parent)
            if self.facade.environment is not Environment.BROKER_SIMULATION or parent._name != 'execution':
                raise DomainError('capability_missing', 'authenticated simulation execution view required')
            current = self._consumers.get('engine')
            if current is None:
                child = ExecutionQuoteView(self, parent)
                self._consumers['engine'] = child
                return child
            if isinstance(current, ExecutionQuoteView) and current._parent is parent:
                return current
            raise DomainError('capability_missing', 'engine subscription consumer is already in use')

    def callback(self, name: str, consumer: _QuoteEndpoint, callback: Callable, bind: bool | None) -> None:
        if not callable(callback) or bind not in (None, False):
            raise DomainError('validation_failed', 'unbound shared callback required')
        with self._subscriptions:
            with self._lock:
                self._active(consumer)
                install = name not in self._installed
            if install:
                self.facade._callback(name, lambda *args: self._dispatch(name, args), bind=bind)
            with self._lock:
                self._installed.add(name)
                self._active(consumer)
                self._callbacks.setdefault(name, {})[consumer._name] = callback

    def _dispatch(self, name: str, args: tuple) -> None:
        with self._lock:
            callbacks = tuple(self._callbacks.get(name, {}).values())
        for callback in callbacks:
            try:
                callback(*args)
            except Exception as error:
                # Do not leak native payloads or stop another consumer's delivery. Only the callback name and the
                # exception class are kept, so the engine log shows which handler failed without vendor text.
                with self._lock:
                    self.callback_errors += 1
                    self.last_callback_error = name + ':' + type(error).__name__

    def flush_callback_errors(self) -> None:
        """Report losses from the polling thread, never from SDK delivery."""
        with self._lock:
            count = self.callback_errors - self._logged_errors
            self._logged_errors = self.callback_errors
        if count:
            logger.error('Shared SDK callback failures: %d', count)

    @property
    def subscription_count(self) -> int:
        with self._lock:
            return len(self._leases)

    def claim_bootstrap(self, code: str) -> bool:
        """Consume the one snapshot allowance before I/O, even if the query fails."""
        identity(code)
        with self._lock:
            if self._closed or not self._authenticated or code in self._bootstrap_codes:
                return False
            self._bootstrap_codes.add(code)
            return True

    def _remember_history(self, history: set[tuple], quote: tuple) -> None:
        if self._history_overflow or quote in history:
            return
        if len(self._pair_claims) + len(self._retired_quotes) >= _QUOTE_HISTORY_LIMIT:
            # Bound per-login memory: never issue another first-emitter claim
            # once exact history can no longer be retained.
            self._history_overflow = True
            return
        history.add(quote)

    def _retired_or_uncertain(self, quote: tuple) -> bool:
        return (
            self._history_overflow
            or quote in self._retired_quotes
            or any(_quote_identity(key) == quote and not lease.holders for key, lease in self._leases.items())
        )

    def _mark_retired(self, key: tuple) -> None:
        quote = _quote_identity(key)
        if quote is not None:
            with self._lock:
                self._remember_history(self._retired_quotes, quote)

    def _check_capacity(self, consumer: _QuoteEndpoint, lease: _Lease | None) -> None:
        if self.facade.environment is not Environment.BROKER_SIMULATION:
            return
        if lease is None and len(self._leases) >= _TOTAL_LIMIT:
            raise DomainError('subscription_limit_reached')
        if consumer._name not in _ENGINE_CONSUMERS and not (lease and lease.uses_auxiliary()):
            if sum(item.uses_auxiliary() for item in self._leases.values()) >= _AUXILIARY_LIMIT:
                raise DomainError('subscription_limit_reached')

    def _start_clock(self) -> float:
        # A broken/unknown monotonic clock must never age out prior charges.
        # This terminal state lasts for the actual owner lifetime.
        try:
            now = monotonic()
            if type(now) not in (int, float) or not isfinite(now) or now < 0 or self._last_start_clock is not None and now < self._last_start_clock:
                raise DomainError('rate_limited', 'subscription pacing clock unavailable')
        except BaseException:
            self._start_clock_failed = True
            raise
        return now

    def _reserve_start(self) -> None:
        # _subscriptions is held continuously from admission to settlement.
        # Expire only observed completion upper bounds, not reservations:
        # a descheduled caller may enter the SDK long after its reservation.
        # Keep one pending charge until that boundary resolves. Never sleep.
        if self._start_clock_failed or self._start_pending:
            raise DomainError('rate_limited')
        now = self._start_clock()
        self._last_start_clock = now
        try:
            while self._starts and _start_expired(now, self._starts[0]):
                self._starts.popleft()
        except BaseException:
            self._start_clock_failed = True
            raise
        if len(self._starts) >= 50:
            raise DomainError('rate_limited')
        self._start_pending = True

    def _settle_start(self) -> None:
        if self._start_clock_failed or not self._start_pending:
            self._start_clock_failed = True
            raise DomainError('rate_limited', 'subscription pacing charge unavailable')
        # Sample only after this call returns/raises or is irrevocably
        # abandoned before entry. The upper bound conservatively spends the
        # charge for another five seconds even on failure. A failed sample
        # leaves the charge pending and blocks every later physical acquire.
        try:
            now = self._start_clock()
            self._starts.append(now)
        except BaseException:
            self._start_clock_failed = True
            raise
        self._last_start_clock = now
        self._start_pending = False

    def _settle_failed_start(self) -> None:
        try:
            self._settle_start()
        except BaseException:
            # Preserve the primary native/local error. The secondary pacing
            # failure is terminal and the pending charge stays spent/held.
            self._start_clock_failed = True

    def _active(self, consumer: _QuoteEndpoint) -> None:
        if self._closed or self._consumers.get(consumer._name) is not consumer:
            raise DomainError('market_data_not_connected')

    def _release_remote(self, key: tuple, lease: _Lease) -> None:
        # Called under _subscriptions, never under the callback or order lock. A timeout
        # may mean the remote still has the subscription: keep it counted.
        self._mark_retired(key)
        if lease.release() is False:
            raise DomainError('market_data_not_connected', 'subscription release unconfirmed')
        with self._lock:
            self._leases.pop(key)

    def lease(self, consumer: _QuoteEndpoint, key: tuple, prepare: Callable[[], tuple[Callable, Callable]], remove: bool) -> None:
        # The subscription lock serializes native changes. No SDK call takes the
        # callback lock; duplicates cost neither a slot nor a rate token.
        with self._subscriptions:
            with self._lock:
                self._active(consumer)
                lease = self._leases.get(key)
                if remove:
                    if lease is None or consumer not in lease.holders and lease.uncertain is not consumer:
                        return
                    lease.holders.discard(consumer)
                    if lease.holders:
                        return
                    lease.uncertain = consumer
                elif lease is not None and lease.holders:
                    if consumer not in lease.holders:
                        self._check_capacity(consumer, lease)
                        lease.holders.add(consumer)
                    return
            if lease is not None:
                # Previous native acquire/release may have partially succeeded.
                # Even a different acquiring view must confirm release before
                # reusing it. Unrelated unsubscribes above are a no-op.
                self._release_remote(key, lease)
            if remove:
                return
            # A locally refused SDK enum, contract or absent native method
            # cannot have started a subscription. Resolve both native calls
            # before inserting or charging a slot; all failures thereafter
            # retain an uncertain lease until a native release is confirmed.
            acquire, release = prepare()
            with self._lock:
                self._active(consumer)
                self._check_capacity(consumer, None)
                # Every existing shared-owner physical acquire uses this
                # single cadence ledger, including already permitted readonly
                # market consumers. No new environment authority is granted.
                self._reserve_start()
                try:
                    lease = _Lease(release, started_by=consumer, uncertain=consumer)
                    self._leases[key] = lease
                except BaseException:
                    # Admission was spent even if this local attempt could
                    # never enter the SDK; do not refund on abandonment.
                    self._settle_failed_start()
                    raise
            try:
                try:
                    if acquire() is False:
                        raise DomainError('market_data_not_connected', 'subscription acquisition unconfirmed')
                except BaseException:
                    self._settle_failed_start()
                    raise
                self._settle_start()
                with self._lock:
                    # Detach/close can already have revoked us during acquire.
                    # Leave the uncertain slot for the queued native teardown.
                    self._active(consumer)
                    lease.uncertain = None
                    lease.holders.add(consumer)
            except BaseException:
                self._mark_retired(key)
                raise

    def detach(self, consumer: _QuoteEndpoint) -> None:
        with self._operations:
            with self._lock:
                if self._consumers.get(consumer._name) is not consumer:
                    return
                child = self._consumers.get('engine')
                views = {consumer}
                if isinstance(child, ExecutionQuoteView) and child._parent is consumer:
                    views.add(child)
                for view in views:
                    self._consumers.pop(view._name)
                    for callbacks in self._callbacks.values():
                        callbacks.pop(view._name, None)
        # Never wait for native release or an already running subscription
        # while holding the gate required by still-authorized protective orders.
        with self._subscriptions:
            with self._lock:
                releases = []
                for key, lease in self._leases.items():
                    removed = lease.holders.intersection(views)
                    if not removed and lease.uncertain not in views:
                        continue
                    lease.holders.difference_update(views)
                    if not lease.holders:
                        if removed:
                            lease.uncertain = next(iter(removed))
                        releases.append((key, lease))
            failed = False
            for key, lease in releases:
                try:
                    self._release_remote(key, lease)
                except Exception:
                    failed = True
            if failed:
                raise DomainError('market_data_not_connected', 'subscription release unconfirmed')

    def close(self) -> None:
        with self._operations:
            with self._lock:
                if self._closed:
                    if not self.logout_confirmed:
                        raise DomainError('outcome_unknown', 'session logout remains unconfirmed')
                    return
                self._closed = True
                self._callbacks.clear()
                self._consumers.clear()
        # Already revoked: no further financial or stream starts are authorized.
        # Drain pre-existing native work before mandatory logout.
        with self._subscriptions:
            with self._lock:
                releases = list(self._leases.items())
            try:
                for key, lease in releases:
                    try:
                        self._release_remote(key, lease)
                    except Exception:
                        pass  # Native logout remains mandatory after release failure.
            finally:
                if self.facade.logout() is False:
                    raise DomainError('market_data_not_connected', 'session logout unconfirmed')
                with self._lock:
                    self._leases.clear()
                    self.logout_confirmed = True
        self.flush_callback_errors()


class _QuoteEndpoint:
    """Lease and callback operations shared by full and quote-only consumers."""

    _quote_types = ('tick', 'bid_ask', 'quote')

    def __init__(self, owner: SharedSDKSession, name: str):
        self._owner, self._name = owner, name

    @property
    def subscription_count(self) -> int:
        return self._owner.subscription_count

    @property
    def attached(self) -> bool:
        with self._owner._lock:
            return not self._owner._closed and self._owner._consumers.get(self._name) is self

    def claim_bootstrap(self, code: str) -> bool:
        with self._owner._lock:
            if self._owner._consumers.get(self._name) is not self:
                return False
            return self._owner.claim_bootstrap(code)

    def flush_callback_errors(self) -> None:
        self._owner.flush_callback_errors()

    def logout(self) -> None:
        self._owner.detach(self)

    def _callback(self, name, callback, *, bind=None) -> None:
        self._owner.callback(name, self, callback, bind)

    def subscribe(self, contract, *, quote_type, version) -> None:
        self._quote(contract, quote_type, version, False)

    def unsubscribe(self, contract, *, quote_type, version) -> None:
        self._quote(contract, quote_type, version, True)

    def _quote(self, contract, quote_type, version, remove, *, market=False) -> None:
        kind = sdk_text(quote_type)
        if kind == 'bidask':
            kind = 'bid_ask'
        if not market:
            # Validate even when a market watch already owns the native lease.
            _contract_identity(contract)
            if kind not in self._quote_types or sdk_text(version) != 'v1':
                raise DomainError('validation_failed', 'unsupported SDK quote subscription')
        security, exchange, code = (sdk_text(sdk_value(contract, field)) for field in ('security_type', 'exchange', 'code'))
        region = getattr(contract, 'region', None)
        target = getattr(contract, 'target_code', None)
        key = (
            'quote',
            security,
            exchange,
            code,
            None if region is None else sdk_text(region),
            code if target in (None, '') else sdk_text(target),
            kind,
            sdk_text(version),
        )
        parent = self._owner.facade

        def prepare():
            fields = parent._quote_arguments(contract, kind, version, market=market)
            return parent._prepare_subscription('subscribe', 'unsubscribe', contract, fields)

        self._owner.lease(self, key, prepare, remove)


class ExecutionQuoteView(_QuoteEndpoint):
    """Only stream operations on the execution parent's authenticated session.

    No native client, login, order API, account query or snapshot API is
    exposed here. Bar and quote code have independent reference counts and
    callbacks even when consuming the same native contract and quote type.
    """

    _quote_types = ('tick', 'bid_ask')

    def __init__(self, owner: SharedSDKSession, parent: SharedFacadeView):
        super().__init__(owner, 'engine')
        self._parent = parent

    def claim_initial_quote_pair(self, contract: object) -> bool:
        """Once per physical code; never trust an older retired/uncertain emitter."""
        code, security, exchange = _contract_identity(contract)
        quote = (security, exchange, code)
        owner = self._owner
        with owner._lock:
            if not self.attached or quote in owner._pair_claims:
                return False
            first = not owner._retired_or_uncertain(quote) and not any(_quote_identity(key) == quote for key in owner._leases)
            owner._remember_history(owner._pair_claims, quote)
            return first and not owner._history_overflow

    def has_retired_quote(self, contract: object) -> bool:
        """Recheck history after acquiring both topics, including a race with another native emitter."""
        code, security, exchange = _contract_identity(contract)
        quote = (security, exchange, code)
        owner = self._owner
        with owner._lock:
            return (
                not self.attached
                or owner._retired_or_uncertain(quote)
                or any(_quote_identity(key) == quote and lease.started_by is not self for key, lease in owner._leases.items())
            )

    def set_on_tick_stk_v1_callback(self, callback: Callable, bind: bool = False) -> None:
        self._callback('set_on_tick_stk_v1_callback', callback, bind=bind)

    def set_on_tick_fop_v1_callback(self, callback: Callable, bind: bool = False) -> None:
        self._callback('set_on_tick_fop_v1_callback', callback, bind=bind)

    def set_on_bidask_stk_v1_callback(self, callback: Callable, bind: bool = False) -> None:
        self._callback('set_on_bidask_stk_v1_callback', callback, bind=bind)

    def set_on_bidask_fop_v1_callback(self, callback: Callable, bind: bool = False) -> None:
        self._callback('set_on_bidask_fop_v1_callback', callback, bind=bind)

    def set_session_down_callback(self, callback: Callable) -> None:
        self._callback('set_session_down_callback', callback)


class SharedFacadeView(_QuoteEndpoint, ShioajiSDKFacade):
    """Typed SDK facade preserving the native environment and execution guards."""

    _quote_types = ('tick', 'bid_ask', 'quote')

    def __init__(self, owner: SharedSDKSession, name: str):
        parent = owner.facade
        ShioajiSDKFacade.__init__(
            self,
            parent._client,
            parent._module,
            environment=parent.environment,
            query_timeout_ms=parent.query_timeout_ms,
            order_timeout_ms=parent.order_timeout_ms,
            history_timeout_ms=parent.history_timeout_ms,
        )
        _QuoteEndpoint.__init__(self, owner, name)

    def execution_quote_view(self) -> ExecutionQuoteView:
        return self._owner.execution_quote_view(self)

    def login(self, **kwargs) -> list[object]:
        raise DomainError('capability_missing', 'only the shared owner can log in')

    def place_order(self, contract: object, order: object) -> object:
        with self._owner._operations:
            with self._owner._lock:
                self._owner._active(self)
            return super().place_order(contract, order)

    def update_order(self, trade: object, *, price: float | None = None, qty: int | None = None) -> object:
        with self._owner._operations:
            with self._owner._lock:
                self._owner._active(self)
            return super().update_order(trade, price=price, qty=qty)

    def cancel_order(self, trade: object) -> object:
        with self._owner._operations:
            with self._owner._lock:
                self._owner._active(self)
            return super().cancel_order(trade)

    def market_subscribe_bidask(self, contract, *, remove=False) -> None:
        if sdk_text(sdk_value(contract, 'security_type')) != 'STK':
            raise DomainError('validation_failed', 'bidask supports stocks only')
        self._quote(contract, 'bid_ask', 'v1', remove, market=True)

    def market_subscribe(self, contract, *, remove=False) -> None:
        kind = 'quote' if sdk_text(sdk_value(contract, 'security_type')) == 'IND' else 'tick'
        self._quote(contract, kind, 'v1', remove, market=True)

    def subscribe_scanner(self, scanner, *, region, security_type, exchange) -> None:
        self._scanner(scanner, region, security_type, exchange, False)

    def unsubscribe_scanner(self, scanner, *, region, security_type, exchange) -> None:
        self._scanner(scanner, region, security_type, exchange, True)

    def _scanner(self, scanner, region, security_type, exchange, remove) -> None:
        parent = self._owner.facade
        key = ('scanner', sdk_text(sdk_value(scanner, 'id')), *(sdk_text(item) for item in (region, security_type, exchange)))
        self._owner.lease(
            self,
            key,
            lambda: parent._prepare_subscription(
                'subscribe_scanner', 'unsubscribe_scanner', scanner, {'region': region, 'security_type': security_type, 'exchange': exchange}
            ),
            remove,
        )
