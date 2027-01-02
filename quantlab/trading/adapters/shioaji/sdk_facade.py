"""Explicit boundary for the pinned Shioaji 1.7.9 Python surface.

Evidence: the hash-verified 1.7.9 wheel's _core.pyi and __init__.py, and
https://sinotrade.github.io/tutor/contract/ (Contract V2 get/info).
The wheel exports Unit/QuoteType/QuoteVersion at the module top level. Its
quote proxy is deprecated; subscriptions use the documented top-level API.

Construction performs no SDK import, client construction, login, credential
lookup, query or callback registration. Inject an already explicitly created
client and the same pinned module. SDK objects stay within this adapter.

Only methods with a documented timeout parameter receive one. These are SDK
request budgets, not a promise of hard cancellation. Contracts get/info are
lazy and have no documented timeout argument; neither do login/logout, account
listing, subscriptions, CA activation and callback registration.
"""

from functools import cache
import logging
import os
from typing import Callable, cast

from .sdk import SDK_VERSION, sdk_decimal, sdk_text, sdk_value
from quantlab.trading.domain.models import Environment, PriceBand, validate_price_bands
from quantlab.trading.domain.execution_policy import orders_enabled
from quantlab.trading.domain.validation import DomainError, identity


@cache
def _log_pipe():
    pipe = os.environ.pop('MARKAUTO_LOG_PIPE', None)
    if pipe is None:
        return None
    if os.name == 'nt':
        import msvcrt

        return msvcrt.open_osfhandle(int(pipe), os.O_WRONLY | os.O_BINARY)
    return int(pipe)


def _register_log_values(*values):
    try:
        fd = _log_pipe()
        if fd is not None:
            os.write(fd, b''.join(v.encode() + b'\n' for v in values if isinstance(v, str) and v))
    except (ValueError, OSError):
        logging.getLogger(__name__).warning('Engine log registration unavailable')


def _budget(value: int) -> int:
    if type(value) is not int or not 1 <= value <= 30000:
        raise DomainError('validation_failed', 'explicit SDK timeout must be 1..30000 milliseconds')
    return value


def _callable(owner: object, name: str) -> Callable[..., object]:
    method = getattr(owner, name, None)
    if not callable(method):
        raise DomainError('capability_missing', 'pinned SDK method unavailable')
    return cast(Callable[..., object], method)


def _rows(value: object) -> list[object]:
    if not isinstance(value, (list, tuple)):
        raise DomainError('reconciliation_required', 'SDK collection result is not a sequence')
    return list(value)


def _account_rows(value: object) -> list[object]:
    accounts = _rows(value)
    for account in accounts:
        _register_log_values(getattr(account, 'person_id', None), getattr(account, 'account_id', None))
    return accounts


def _contract_identity(contract: object) -> tuple[str, str, str]:
    code = sdk_text(sdk_value(contract, 'code'))
    identity(code)
    security = sdk_text(sdk_value(contract, 'security_type'))
    exchange = sdk_text(sdk_value(contract, 'exchange'))
    region = sdk_text(sdk_value(contract, 'region'))
    if security not in ('STK', 'FUT') or region != 'TW':
        raise DomainError('instrument_unresolved', 'only explicit Taiwan stock/futures contracts are enabled')
    if security == 'STK' and exchange not in ('TSE', 'OTC') or security == 'FUT' and exchange != 'TAIFEX':
        raise DomainError('instrument_unresolved', 'contract exchange does not match its type')
    target = getattr(contract, 'target_code', None)
    if code.endswith(('R1', 'R2')) or target not in (None, '', code):
        raise DomainError('instrument_unresolved', 'continuous or redirected contract is not executable')
    return code, security, exchange


class ShioajiContractStore:
    """Delegate to authoritative Contract V2; never guess a delivery month.

    Info remains the original SDK StockInfo/FuturesInfo object. Required unit,
    suspension, expiry, multiplier and tick evidence is checked by the existing
    gateway resolver against the explicit InstrumentBinding; no missing field
    is fabricated or replaced with a default specification here.
    """

    def __init__(self, client: object):
        self._client = client

    def _store(self) -> object:
        # Access stays lazy: api.contracts itself may initialize a remote view.
        store = getattr(self._client, 'contracts', None)
        if store is None:
            raise DomainError('capability_missing', 'pinned Contract V2 API unavailable')
        return store

    def get(self, code: str) -> object:
        identity(code)
        if code.endswith(('R1', 'R2')):
            raise DomainError('instrument_unresolved', 'explicit real contract code required')
        contract = _callable(self._store(), 'get')(code)
        if _contract_identity(contract)[0] != code:
            raise DomainError('instrument_unresolved', 'SDK returned another contract code')
        return contract

    def info(self, contract: object) -> object:
        expected = _contract_identity(contract)
        info = _callable(self._store(), 'info')(contract)
        if _contract_identity(info) != expected:
            raise DomainError('instrument_unresolved', 'SDK info identity does not match the requested contract')
        return info

    def tick_bands(self, info: object) -> tuple[PriceBand, ...]:
        """Normalize the documented Contract V2 min/max/tick table only."""
        _contract_identity(info)
        raw = _rows(_callable(self._store(), 'tick_bands')(info))
        if not 1 <= len(raw) <= 64:
            raise DomainError('instrument_unresolved', 'bounded complete SDK tick bands required')
        bands = []
        for row in raw:
            if type(row) is not dict or set(row) != {'min', 'max', 'tick'}:
                raise DomainError('instrument_unresolved', 'SDK tick-band shape changed')
            bands.append(
                PriceBand(
                    sdk_decimal(row['min'], 'band min'),
                    None if row['max'] is None else sdk_decimal(row['max'], 'band max'),
                    sdk_decimal(row['tick'], 'band tick'),
                )
            )
        result = tuple(bands)
        validate_price_bands(result)
        return result


class ShioajiSDKFacade:
    """Small typed delegation layer; execution authorization remains in gateway.

    Query/order budgets are injectable. Defaults divide a 10-second control
    request into useful queries without turning 100ms into a broker SLA. A
    timeout on a trading command does not prove rejection or cancellation; the
    gateway/application must retain UNKNOWN exposure and reconcile it.
    """

    login_reached_broker = False

    def __init__(
        self,
        client: object,
        sdk_module: object,
        *,
        environment: Environment,
        query_timeout_ms: int = 2500,
        order_timeout_ms: int = 10000,
        history_timeout_ms: int = 15000,
    ):
        if getattr(sdk_module, '__version__', None) != SDK_VERSION:
            raise DomainError('capability_missing', 'pinned SDK version required')
        if not isinstance(environment, Environment) or environment not in (Environment.BROKER_SIMULATION, Environment.LIVE):
            raise DomainError('capability_missing', 'explicit broker environment required')
        self._environment = environment
        self._client = client
        self._module = sdk_module
        self.query_timeout_ms = _budget(query_timeout_ms)
        self.order_timeout_ms = _budget(order_timeout_ms)
        # K-line history runs on the background history worker; 2.5 s timed out for ordinary 29-day chunks (live
        # ShioajiTimeoutError, 2026-11-19), most of all during the session, so it gets its own longer budget.
        self.history_timeout_ms = _budget(history_timeout_ms)
        self.contracts = ShioajiContractStore(client)

    @property
    def environment(self) -> Environment:
        return self._environment

    def _enum(self, name: str, value: object, permitted: tuple[str, ...]) -> object:
        text = sdk_text(value)
        if text not in permitted:
            raise DomainError('validation_failed', 'unsupported SDK enum value')
        try:
            return _callable(self._module, name)(text)
        except (TypeError, ValueError):
            raise DomainError('capability_missing', 'pinned SDK enum unavailable') from None

    def _account_query(self, name: str, account: object, **kwargs: object) -> object:
        if account is None:
            raise DomainError('capability_missing', 'explicit SDK account required')
        return _callable(self._client, name)(account=account, timeout=self.query_timeout_ms, **kwargs)

    def login(self, *, api_key: str, secret_key: str, subscribe_trade: bool) -> list[object]:
        if not isinstance(api_key, str) or not api_key or not isinstance(secret_key, str) or not secret_key or type(subscribe_trade) is not bool:
            raise DomainError('capability_missing', 'explicit broker credentials and subscription choice required')
        _register_log_values(api_key, secret_key)
        result = _callable(self._client, 'login')(api_key=api_key, secret_key=secret_key, subscribe_trade=subscribe_trade)
        self.login_reached_broker = True  # the broker answered, so a session may exist even if the reply is malformed
        return _account_rows(result)

    def logout(self) -> object:
        return _callable(self._client, 'logout')()

    def market_contracts(self, security_type: str) -> list[object]:
        if security_type not in ('STK', 'IND', 'FUT'):
            raise DomainError('validation_failed', 'watch security type')
        return _rows(_callable(self.contracts._store(), 'list')(security_type))

    def execution_contracts(self, security_type: str) -> list[object]:
        if security_type not in ('STK', 'FUT'):
            raise DomainError('validation_failed', 'execution security type')
        return _rows(_callable(self.contracts._store(), 'list')(security_type))

    def market_contract(self, code: str) -> object:
        identity(code)
        return _callable(self.contracts._store(), 'get')(code)

    def market_contract_info(self, contract: object) -> object:
        return _callable(self.contracts._store(), 'info')(contract)

    def market_kbars(self, contract: object, start: str, end: str) -> object:
        return _callable(self._client, 'kbars')(contract=contract, start=start, end=end, timeout=self.history_timeout_ms)

    def _quote_arguments(self, contract: object, quote_type: str, version: object, *, market: bool = False) -> dict[str, object]:
        if market and quote_type == 'bid_ask':
            if sdk_text(sdk_value(contract, 'security_type')) != 'STK':
                raise DomainError('validation_failed', 'bidask supports stocks only')
            quote_type, allowed = 'bidask', ('bidask',)
        elif market:
            allowed = ('tick', 'quote')
        else:
            _contract_identity(contract)
            allowed = ('tick', 'bid_ask', 'quote')
        return {'quote_type': self._enum('QuoteType', quote_type, allowed), 'version': self._enum('QuoteVersion', version, ('v1',))}

    def _prepare_subscription(self, subscribe_name: str, unsubscribe_name: str, item: object, fields: dict[str, object]) -> tuple[Callable, Callable]:
        # Resolve both methods before starting a physical lease. Returning these
        # callables means enum and capability failures cannot be mistaken for
        # a remotely attempted subscription. Do not interpret vendor exceptions
        # as proof that nothing happened after either call has been entered.
        start = _callable(self._client, subscribe_name)
        _callable(self._client, unsubscribe_name)
        return lambda: start(item, **fields), lambda: _callable(self._client, unsubscribe_name)(item, **fields)

    def market_subscribe(self, contract: object, *, remove: bool = False) -> None:
        quote_type = 'quote' if sdk_text(sdk_value(contract, 'security_type')) == 'IND' else 'tick'
        fields = self._quote_arguments(contract, quote_type, 'v1', market=True)
        _callable(self._client, 'unsubscribe' if remove else 'subscribe')(contract, **fields)

    def market_subscribe_bidask(self, contract: object, *, remove: bool = False) -> None:
        fields = self._quote_arguments(contract, 'bid_ask', 'v1', market=True)
        _callable(self._client, 'unsubscribe' if remove else 'subscribe')(contract, **fields)

    def usage(self) -> object:
        return _callable(self._client, 'usage')()

    def subscribe_scanner(self, scanner: object, *, region: object, security_type: object, exchange: object) -> None:
        _callable(self._client, 'subscribe_scanner')(scanner, region=region, security_type=security_type, exchange=exchange)

    def unsubscribe_scanner(self, scanner: object, *, region: object, security_type: object, exchange: object) -> None:
        _callable(self._client, 'unsubscribe_scanner')(scanner, region=region, security_type=security_type, exchange=exchange)

    def set_on_scanner_callback(self, callback: Callable[..., None]) -> None:
        self._callback('set_on_scanner_callback', callback)

    def activate_ca(self, *, ca_path: str, ca_passwd: str, person_id: str) -> bool:
        _register_log_values(ca_passwd, person_id)
        result = _callable(self._client, 'activate_ca')(ca_path=ca_path, ca_passwd=ca_passwd, person_id=person_id)
        if type(result) is not bool:
            raise DomainError('capability_missing', 'SDK certificate activation result is not confirmed')
        return result

    def list_accounts(self) -> list[object]:
        return _account_rows(_callable(self._client, 'list_accounts')())

    def account_balance(self, *, account: object) -> object:
        return self._account_query('account_balance', account)

    def trading_limits(self, *, account: object) -> object:
        return self._account_query('trading_limits', account)

    def margin(self, *, account: object) -> object:
        return self._account_query('margin', account)

    def settlements(self, *, account: object) -> list[object]:
        return _rows(self._account_query('settlements', account))

    def list_positions(self, *, account: object, unit: object) -> list[object]:
        actual_unit = self._enum('Unit', unit, ('Common', 'Share'))
        return _rows(self._account_query('list_positions', account, unit=actual_unit))

    def kbars(self, *, contract: object, start: str, end: str) -> object:
        _contract_identity(contract)
        return _callable(self._client, 'kbars')(contract=contract, start=start, end=end, timeout=self.history_timeout_ms)

    def snapshots(self, contracts: list[object]) -> list[object]:
        if not contracts:
            raise DomainError('validation_failed', 'explicit nonempty contract snapshot request required')
        for contract in contracts:
            _contract_identity(contract)
        return _rows(_callable(self._client, 'snapshots')(contracts, timeout=self.query_timeout_ms))

    def subscribe(self, contract: object, *, quote_type: str, version: object) -> None:
        fields = self._quote_arguments(contract, quote_type, version)
        _callable(self._client, 'subscribe')(contract, **fields)

    def unsubscribe(self, contract: object, *, quote_type: str, version: object) -> None:
        fields = self._quote_arguments(contract, quote_type, version)
        _callable(self._client, 'unsubscribe')(contract, **fields)

    def Order(self, **kwargs: object) -> object:
        # SDK 1.7.9 exports Order and attaches the same constructor as api.Order.
        return _callable(self._module, 'Order')(**kwargs)

    def place_order(self, contract: object, order: object) -> object:
        if not orders_enabled(self.environment):
            raise DomainError('production_orders_disabled')
        _contract_identity(contract)
        return _callable(self._client, 'place_order')(contract, order, timeout=self.order_timeout_ms)

    def update_order(self, trade: object, *, price: float | None = None, qty: int | None = None) -> object:
        if not orders_enabled(self.environment):
            raise DomainError('production_orders_disabled')
        # Pinned 1.7.9 accepts either field independently. Omitting quantity is
        # required for a price-only amendment; it must not become a quantity edit.
        fields = {key: value for key, value in (('price', price), ('qty', qty)) if value is not None}
        if not fields:
            raise DomainError('validation_failed', 'amendment field required')
        return _callable(self._client, 'update_order')(trade, timeout=self.order_timeout_ms, **fields)

    def cancel_order(self, trade: object) -> object:
        if not orders_enabled(self.environment):
            raise DomainError('production_orders_disabled')
        return _callable(self._client, 'cancel_order')(trade, timeout=self.order_timeout_ms)

    def update_status(self, *, account: object) -> object:
        return self._account_query('update_status', account)

    def list_trades(self) -> list[object]:
        # Official list_trades is a local snapshot API without timeout argument.
        return _rows(_callable(self._client, 'list_trades')())

    def trade_cache_health(self, *, account: object) -> object:
        # Pinned 1.7.9 is account-scoped and has no timeout parameter.
        if account is None:
            raise DomainError('capability_missing', 'explicit SDK account required')
        return _callable(self._client, 'trade_cache_health')(account)

    def _callback(self, name: str, callback: Callable[..., None], *, bind: bool | None = None) -> None:
        if not callable(callback) or bind is not None and type(bind) is not bool:
            raise DomainError('validation_failed', 'explicit trusted callback required')
        kwargs = {} if bind is None else {'bind': bind}
        _callable(self._client, name)(callback, **kwargs)

    def set_on_tick_stk_v1_callback(self, callback: Callable[..., None], bind: bool = False) -> None:
        self._callback('set_on_tick_stk_v1_callback', callback, bind=bind)

    def set_on_quote_idx_v1_callback(self, callback: Callable[..., None]) -> None:
        self._callback('set_on_quote_idx_v1_callback', callback)

    def set_on_bidask_stk_v1_callback(self, callback: Callable[..., None], bind: bool = False) -> None:
        self._callback('set_on_bidask_stk_v1_callback', callback, bind=bind)

    def set_on_tick_fop_v1_callback(self, callback: Callable[..., None], bind: bool = False) -> None:
        self._callback('set_on_tick_fop_v1_callback', callback, bind=bind)

    def set_on_bidask_fop_v1_callback(self, callback: Callable[..., None], bind: bool = False) -> None:
        self._callback('set_on_bidask_fop_v1_callback', callback, bind=bind)

    def set_order_callback(self, callback: Callable[..., None]) -> None:
        self._callback('set_order_callback', callback)

    def set_event_callback(self, callback: Callable[..., None]) -> None:
        self._callback('set_event_callback', callback)

    def set_session_down_callback(self, callback: Callable[..., None]) -> None:
        self._callback('set_session_down_callback', callback)
