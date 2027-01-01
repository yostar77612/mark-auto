"""Literal UI vocabulary for redacted connection DTOs; vendor text stays out."""

from desktop_app.strings.catalog import ui_text
from quantlab.trading.application.market_settings import market_connection_guidance
from quantlab.trading.domain.models import Environment, Market


def reason_text(code):
    return {
        '': '',
        'ready': '',
        'not_connected': ui_text('m2.connection.connect_first'),
        'implementation_pending': ui_text('m2.connection.execution_pending'),
        'production_orders_disabled': ui_text('m2.connection.production_disabled'),
        'not_selected': ui_text('m2.connection.not_selected'),
        'accounts_not_selected': ui_text('m2.connection.not_selected'),
        'unsigned': ui_text('m2.connection.agreement_required'),
        'account_not_signed': ui_text('m2.connection.agreement_required'),
        'account_sign_unknown': ui_text('m2.connection.sign_unknown'),
        'account_query_unavailable': ui_text('m2.connection.account_unavailable'),
        'account_query_failed': ui_text('m2.connection.account_unavailable'),
        'account_query_capacity': ui_text('m2.connection.account_query_capacity'),
        'accounts_unavailable': ui_text('m2.connection.account_unavailable'),
        'callback_failed': ui_text('m2.connection.outcome_unknown'),
        'permission_denied': ui_text('m2.connection.permission_denied'),
        'broker_permission_missing': ui_text('m2.connection.permission_denied'),
        'api_key_expired': ui_text('m2.maintenance.expired'),
        'broker_login_failed': ui_text('m2.connection.login_failed'),
        'credential_unavailable': ui_text('m2.connection.credential_unavailable'),
        'broker_initialization_failed': ui_text('connection.failure.initialization'),
        'market_sdk_missing': market_connection_guidance('market_sdk_missing'),
        'connection_timeout': ui_text('m2.connection.timeout'),
        'session_lost': ui_text('m2.connection.session_lost'),
        'settings_unavailable': ui_text('m2.connection.settings_unavailable'),
        'logout_unconfirmed': ui_text('m2.connection.logout_unconfirmed'),
        'certificate_not_configured': ui_text('m2.connection.ca_not_configured'),
        'certificate_failed': ui_text('m2.connection.certificate_failed'),
        'outcome_unknown': ui_text('m2.connection.outcome_unknown'),
        'calendar_unavailable': ui_text('m2.connection.calendar_unavailable'),
        'state_conflict': ui_text('m2.connection.state_conflict'),
        'operation_failed': ui_text('m2.connection.operation_failed'),
        'journal_failed': ui_text('m2.connection.journal_failed'),
        'manual_book_not_enabled': ui_text('m2m.need_book'),
        'manual_allocation_exceeds_settings': ui_text('m2m.allocation_exceeds_settings'),
        'manual_restarted': ui_text('m2m.restarted'),
        'manual_day_baseline_required': ui_text('m2m.need_day_baseline'),
        'manual_unprotected_position': ui_text('m2m.unprotected'),
        'manual_test_required': ui_text('m2m.need_test'),
        'manual_futures_test_required': ui_text('m2m.need_futures_test'),
        'manual_account_observation_required': ui_text('m2m.need_observation'),
        'reconciliation_required': ui_text('m2m.need_observation'),
        'risk_rejected': ui_text('m2m.risk_rejected'),
        'risk_resized': ui_text('m2m.risk_resized'),
        'insufficient_funds': ui_text('m2m.insufficient_funds'),
        'instrument_unresolved': ui_text('m2m.instrument_unknown'),
        'classification_unavailable': ui_text('m2m.instrument_unknown'),
        'calendar_missing': ui_text('m2m.calendar_missing'),
        'stale_quote': ui_text('m2m.stale_quote'),
        'session_closed': ui_text('m2m.session_closed'),
        'capability_missing': ui_text('m2m.not_ready'),
        'fee_schedule_invalid': ui_text('ux2.settings.fee_schedule_invalid'),
        'fee_schedule_unverified': ui_text('ux2.settings.fee_schedule_unverified'),
        'fee_calendar_coverage_missing': ui_text('ux2.settings.fee_calendar_coverage_missing'),
        'fee_no_pending_change': ui_text('ux2.settings.fee_no_pending_change'),
    }.get(code, ui_text('m2.connection.operation_failed'))


def phase_text(view):
    text = {
        'DISCONNECTED': ui_text('m2.connection.disconnected'),
        'CONNECTING': ui_text('m2.connection.pending'),
        'CONNECTED': ui_text('m2.connection.connected'),
        'DISCONNECTING': ui_text('m2.connection.disconnecting'),
    }[view.phase]
    if view.environment is not None:
        text += ' · ' + (ui_text('v2.broker_sim') if view.environment is Environment.BROKER_SIMULATION else ui_text('v2.live'))
    return text + (' · ' + reason_text(view.error_code) if view.error_code else '')


def code_hint(code):
    """The public reason code for the hover text; an unknown, possibly vendor, value is never shown."""
    known = code == 'operation_failed' or reason_text(code) != ui_text('m2.connection.operation_failed')
    return ui_text('v2.failure_code').format(code) if code and known else ''


def certificate_text(status):
    return {
        'NOT_REQUIRED': ui_text('m2.connection.ca_not_required'),
        'NOT_CONFIGURED': ui_text('m2.connection.ca_not_configured'),
        'ACTIVATING': ui_text('m2.connection.ca_activating'),
        'READY': ui_text('m2.connection.ca_ready'),
        'FAILED': ui_text('m2.connection.ca_failed'),
        'UNKNOWN': ui_text('m2.connection.unknown'),
    }[status]


def readiness_text(item, *, reachable=True):
    caption = {
        'market': ui_text('m2.connection.market'),
        'accounts': ui_text('m2.connection.account_query'),
        'simulation_orders': ui_text('m2.connection.simulation'),
        'production_orders': ui_text('m2.connection.production'),
    }[item.code]
    state = item.state if reachable or item.code == 'production_orders' else 'UNKNOWN'
    status = {
        'READY': ui_text('m2.connection.ready'),
        'BLOCKED': ui_text('m2.connection.blocked'),
        'UNKNOWN': ui_text('m2.connection.unknown'),
        'NOT_REQUIRED': ui_text('m2.connection.not_required'),
    }[state]
    reason = item.reason if reachable or item.code == 'production_orders' else 'outcome_unknown'
    if item.code == 'production_orders':
        state, reason = 'BLOCKED', 'production_orders_disabled'
        status = ui_text('m2.connection.blocked')
    return ui_text('m2.connection.readiness_text').format(caption, status, reason_text(reason)).rstrip(' ·')


def account_text(item):
    market = ui_text('m2.connection.stock') if item.market is Market.STOCK else ui_text('m2.connection.futures')
    signed = (
        ui_text('m2.connection.signed')
        if item.signed is True
        else ui_text('m2.connection.unsigned')
        if item.signed is False
        else ui_text('m2.connection.signed_unknown')
    )
    return ui_text('m2.connection.account_text').format(market, item.label, signed)


def expiry_text(view):
    if view.api_key_remaining_days is None:
        return ui_text('m2.maintenance.expiry_unknown')
    if view.api_key_expiry_state == 'EXPIRED':
        return ui_text('m2.maintenance.expired')
    if view.api_key_expiry_state == 'DUE':
        return ui_text('m2.maintenance.expiry_due').format(view.api_key_remaining_days)
    return ui_text('m2.maintenance.expiry_days').format(view.api_key_remaining_days)


def maintenance_text(view, *, reachable=True):
    check = view.pre_open
    if not reachable or check is None:
        return ui_text('m2.maintenance.unknown')
    rows = [
        ui_text('m2.maintenance.checklist'),
        expiry_text(view),
        ui_text('m2.maintenance.calendar_days').format(check.future_trading_days, check.calendar_version),
    ]
    if 'calendar_coverage_missing' in check.issues:
        rows.append(ui_text('m2.maintenance.calendar_missing'))
    if 'expiry_coverage_missing' in check.issues:
        rows.append(ui_text('m2.maintenance.expiries_missing'))
    if 'calendar_annual_update_due' in check.reminders:
        rows.append(ui_text('m2.maintenance.annual_reminder'))
    if check.can_open_new:
        rows.append(ui_text('m2.maintenance.ready'))
    return '\n'.join(rows)


def current_fees_text(view):
    settings = view.settings
    return ui_text('ux2.settings.fees_current').format(
        settings.fee_discount,
        settings.minimum_fee,
        settings.tmf_fee_per_contract,
        settings.mxf_fee_per_contract,
    )


def pending_fees_text(view):
    pending = view.pending_fees
    if pending is not None:
        return ui_text('ux2.settings.fees_pending').format(
            pending.effective_day.isoformat(),
            pending.fee_discount,
            pending.minimum_fee,
            pending.tmf_fee_per_contract,
            pending.mxf_fee_per_contract,
        )
    if view.fee_schedule_error:
        return reason_text(view.fee_schedule_error)
    return ui_text('ux2.settings.fees_no_pending')
