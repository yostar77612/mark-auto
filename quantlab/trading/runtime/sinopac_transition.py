"""Owned SDK transitions run outside UI/book locks; late candidates clean up."""

from time import monotonic
from zoneinfo import ZoneInfo

from quantlab.trading.adapters.shioaji.account_discovery import discover_accounts
from quantlab.trading.adapters.shioaji.market_session import MarketSession
from quantlab.trading.adapters.shioaji.shared_session import SharedSDKSession
from quantlab.trading.adapters.shioaji.sdk_facade import ShioajiSDKFacade
from quantlab.trading.adapters.shioaji.sdk_loader import SdkUnavailable
from quantlab.trading.application.contracts import UiAction
from quantlab.trading.application.sinopac_contracts import SinopacAccountView, SinopacReadiness
from quantlab.trading.domain.account_quota import MAX_SIM_FUTURES_ACCOUNTS
from quantlab.trading.domain.models import Environment, Market
from quantlab.trading.domain.validation import DomainError
from .sinopac_calendar import built_in_calendar


def readiness(owner):
    connected = owner.session is not None and owner.session.connected
    selected = tuple(account for account in owner.accounts if account.alias in owner.selected)
    over_capacity = selection_over_capacity(owner, owner.selected)
    account_reason = (
        'not_connected'
        if not connected
        else 'accounts_unavailable'
        if not owner.accounts
        else 'account_query_capacity'
        if over_capacity
        else 'ready'
        if owner.query_ready and selected
        else 'accounts_not_selected'
        if not selected
        else 'account_query_failed'
    )
    sim_reason = (
        'production_orders_disabled'
        if owner.configuration.environment is Environment.LIVE
        else 'accounts_not_selected'
        if not selected
        else 'account_query_capacity'
        if connected and over_capacity
        else 'account_not_signed'
        if any(account.signed is False for account in selected)
        else 'account_sign_unknown'
        if any(account.signed is None for account in selected)
        else 'account_query_failed'
        if not owner.query_ready
        else 'implementation_pending'
    )
    if owner.shared is not None and owner.shared.callback_errors:
        return (
            SinopacReadiness('market', 'UNKNOWN', 'callback_failed'),
            SinopacReadiness('accounts', 'UNKNOWN', 'callback_failed'),
            SinopacReadiness('simulation_orders', 'BLOCKED', 'callback_failed'),
            SinopacReadiness('production_orders', 'BLOCKED', 'production_orders_disabled'),
        )
    return (
        SinopacReadiness('market', 'READY' if connected else 'BLOCKED', 'ready' if connected else 'not_connected'),
        SinopacReadiness('accounts', 'READY' if account_reason == 'ready' else 'BLOCKED', account_reason),
        SinopacReadiness('simulation_orders', 'BLOCKED', sim_reason),
        SinopacReadiness('production_orders', 'BLOCKED', 'production_orders_disabled'),
    )


def account_views(owner):
    return tuple(
        SinopacAccountView(
            account.alias,
            account.label,
            account.market,
            account.signed,
            account.alias in owner.selected,
            True,
            'account_not_signed' if account.signed is False else 'account_sign_unknown' if account.signed is None else '',
        )
        for account in owner.accounts
    )


def dispose(owner):
    shared, session = owner.shared, owner.session
    try:
        owner.on_disconnected()
        if session is not None:
            session.disconnect()
    finally:
        if shared is not None:
            try:
                shared.close()
            except Exception:
                owner.cleanup_unconfirmed = True
                raise DomainError('outcome_unknown', 'native logout unconfirmed') from None
        owner.shared = owner.session = None
        owner.query_ready = False
        owner._resources.clear()


def selection_over_capacity(owner, aliases) -> bool:
    if owner.configuration.environment is not Environment.BROKER_SIMULATION or not isinstance(aliases, (tuple, list, set, frozenset)):
        return False
    futures = sum(account.alias in aliases and account.market is Market.INDEX_FUTURE for account in owner.accounts)
    return futures > MAX_SIM_FUTURES_ACCOUNTS


def select_accounts(owner, aliases, ticket):
    owner.preferences.check_selection(aliases)
    if type(aliases) is not tuple or len(set(aliases)) != len(aliases) or not set(aliases) <= {account.alias for account in owner.accounts}:
        raise DomainError('validation_failed', 'explicit discovered account selection required')
    if selection_over_capacity(owner, aliases):
        raise DomainError('account_query_capacity', 'selected futures accounts cannot be observed within the daily allowance')
    for account in owner.accounts:
        if account.alias in aliases:
            if monotonic() >= owner.deadline:
                raise DomainError('outcome_unknown', 'account query deadline')
            owner.on_account_query(account.market)
            owner.shared.facade.list_positions(account=account.native, unit='Common')
    with owner.lock:
        if owner.closed or ticket != owner.ticket or monotonic() >= owner.deadline:
            raise DomainError('outcome_unknown', 'late account selection')
        owner.preferences.save(owner.configuration, aliases)
        owner.selected = aliases
        owner.query_ready = bool(aliases)
        owner._resources.clear()


def accept_candidate(owner, candidate, market, accounts, ticket):
    with owner.lock:
        if owner.closed or ticket != owner.ticket or monotonic() >= owner.deadline:
            raise DomainError('outcome_unknown', 'late connection candidate')
        owner.shared, owner.session, owner.accounts = candidate, market, accounts
        owner.selected = tuple(alias for alias in owner.selected if alias in {account.alias for account in accounts})
        selected = owner.selected
        over_capacity = selection_over_capacity(owner, selected)
        if over_capacity:
            owner.query_ready = False
    if selected and not over_capacity:
        select_accounts(owner, selected, ticket)
    owner.preferences.save_accounts(accounts, owner.configuration.environment)
    owner.preferences.save(owner.configuration, selected)
    owner.on_connected(market)
    with owner.lock:
        if owner.closed or ticket != owner.ticket or monotonic() >= owner.deadline:
            raise DomainError('outcome_unknown', 'connection superseded')
        owner.publish(
            phase='CONNECTED',
            accounts=account_views(owner),
            readiness=readiness(owner),
            error_code='account_query_capacity' if over_capacity else '',
        )


def discard_candidate(owner, candidate, market, authenticated=True):
    if owner.shared is candidate:
        try:
            owner.on_disconnected()
        except Exception:
            pass
        owner.shared = owner.session = None
    try:
        if market is not None:
            market.disconnect()
    except Exception:
        pass
    finally:
        try:
            candidate.close()
        except Exception:
            # A login that never succeeded holds no session, so a refused logout is nothing to confirm. Marking it
            # would hide the real login failure behind a logout error that blocks every later attempt until restart.
            if authenticated:
                owner.cleanup_unconfirmed = True
    with owner.lock:
        owner.publish(readiness=readiness(owner))


def connect_candidate(owner, ticket):
    dispose(owner)  # An unconfirmed old logout must stop a new login.
    try:
        status = owner.maintenance.key_status(owner.configuration.key_ref, owner.clock.now().astimezone(ZoneInfo('Asia/Taipei')).date())
    except DomainError as error:
        if error.code not in ('settings_unavailable', 'validation_failed'):
            raise
    else:
        if status.state == 'EXPIRED':
            raise DomainError('api_key_expired')
    facade = owner.factory(owner.configuration.environment)
    if not isinstance(facade, ShioajiSDKFacade) or facade.environment is not owner.configuration.environment:
        raise DomainError('capability_missing', 'factory broker environment mismatch')
    candidate, market = SharedSDKSession(facade), None
    authenticated = False
    try:
        try:
            credentials = owner.secrets.broker_credentials(owner.configuration.key_ref)
        except DomainError:
            raise DomainError('credential_unavailable') from None
        try:
            candidate.login(api_key=credentials.api_key, secret_key=credentials.secret_key)
            authenticated = True
        finally:
            del credentials
        accounts = discover_accounts(facade.list_accounts(), owner.configuration.environment, alias_key=owner.preferences.alias_key)
        market = MarketSession(owner.settings, owner.secrets, facade._module, owner.clock, owner.directory, trading_days=built_in_calendar().days)
        market.attach_authenticated(candidate.consumer('terminal'))
        accept_candidate(owner, candidate, market, accounts, ticket)
    except Exception as error:
        discard_candidate(owner, candidate, market, authenticated or facade.login_reached_broker)
        if authenticated and not (
            isinstance(error, DomainError)
            and error.code in ('api_key_expired', 'reconciliation_required')
            or isinstance(error, SdkUnavailable)
            or type(error).__name__ in ('AuthError', 'ShioajiPermissionError')
        ):
            raise DomainError('broker_initialization_failed') from None
        raise


def transition(owner, command, ticket):
    try:
        if command.action is UiAction.SAVE_AND_CONNECT_SINOPAC:
            connect_candidate(owner, ticket)
        elif command.action is UiAction.DISCONNECT_SINOPAC:
            dispose(owner)
            with owner.lock:
                owner.publish(phase='DISCONNECTED', readiness=readiness(owner), error_code='')
        elif command.action is UiAction.SELECT_SINOPAC_ACCOUNTS:
            select_accounts(owner, command.sinopac_accounts, ticket)
            with owner.lock:
                owner.publish(accounts=account_views(owner), readiness=readiness(owner), error_code='')
        else:
            from .sinopac_certificate import activate_certificate

            activate_certificate(owner, command.sinopac_settings, ticket)
    except Exception as error:
        public = (
            'logout_unconfirmed'
            if owner.cleanup_unconfirmed
            else 'api_key_expired'
            if isinstance(error, DomainError) and error.code == 'api_key_expired'
            else 'market_sdk_missing'
            if isinstance(error, SdkUnavailable)
            else 'broker_permission_missing'
            if type(error).__name__ in ('AuthError', 'ShioajiPermissionError')
            else 'reconciliation_required'
            if isinstance(error, DomainError) and error.code == 'reconciliation_required'
            else 'credential_unavailable'
            if isinstance(error, DomainError) and error.code == 'credential_unavailable'
            else 'broker_initialization_failed'
            if isinstance(error, DomainError) and error.code == 'broker_initialization_failed'
            else 'account_query_capacity'
            if isinstance(error, DomainError) and error.code == 'account_query_capacity'
            else 'account_query_failed'
            if command.action is UiAction.SELECT_SINOPAC_ACCOUNTS
            else 'certificate_failed'
            if command.action is UiAction.ACTIVATE_SINOPAC_CA
            else 'broker_login_failed'
        )
        with owner.lock:
            if ticket == owner.ticket:
                if command.action is not UiAction.ACTIVATE_SINOPAC_CA and not (
                    command.action is UiAction.SELECT_SINOPAC_ACCOUNTS and public == 'account_query_capacity'
                ):
                    owner.query_ready = False
                owner.publish(
                    phase='DISCONNECTED' if command.action in (UiAction.SAVE_AND_CONNECT_SINOPAC, UiAction.DISCONNECT_SINOPAC) else owner._view.phase,
                    error_code=public,
                    certificate_status='FAILED' if command.action is UiAction.ACTIVATE_SINOPAC_CA else owner._view.certificate_status,
                    readiness=readiness(owner),
                )
    finally:
        if owner.closed and owner.shared is not None:
            try:
                dispose(owner)
            except Exception:
                owner.cleanup_unconfirmed = True
        owner.done.set()
