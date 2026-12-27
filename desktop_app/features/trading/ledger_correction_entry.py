"""Gate only the read-only survey. A position row, or a generic warning, is not evidence of a reduction."""

from datetime import UTC, datetime

from desktop_app.features.trading.conclusion import faulted
from desktop_app.features.trading.widgets import selected_id
from desktop_app.strings.catalog import ui_text
from quantlab.trading.application.notice_contracts import read_reduction, reduction, scope_tag
from quantlab.trading.domain.models import Environment, Side


def scope(state):
    connection = state.sinopac_connection
    return state.account_ref, state.context_id, state.context_epoch, state.environment, connection.generation, connection.revision, state.version


def _fresh(at, now):
    return isinstance(at, datetime) and at.utcoffset() is not None and 0 <= (now - at).total_seconds() <= 30


def _stamp(value):
    try:
        return datetime.fromisoformat(value)
    except (ValueError, TypeError):
        return None


def _observed(state, instrument, now, preview):
    # A pre-existing reconciliation row has no connection generation. It may contradict a
    # scoped observation, but must never enable a correction by itself after a reconnect.
    rows = [row for row in state.reconciliation if row.account_ref == state.account_ref and row.kind == 'POSITION' and row.instrument_id == instrument]
    if len(rows) > 1:
        return None
    scoped = []
    tag = scope_tag(state.account_ref, state.sinopac_connection.generation, state.sinopac_connection.revision)
    if type(state.manual.correction_reductions) is not tuple:
        return None
    for item in state.manual.correction_reductions:
        if not isinstance(item, tuple) or len(item) != 2:
            return None
        subject, stamp = item
        decoded = read_reduction(subject)
        if _fresh(stamp, now) and decoded and decoded[:2] == (instrument, tag):
            scoped.append(decoded[2:])
    if preview is not None and preview.instrument_id == instrument:
        # The authenticated survey outlives the cached evidence that enabled its button.
        scoped.append((preview.ledger_quantity, preview.broker_quantity))
    if not scoped:
        return None
    if rows and _fresh(_stamp(rows[0].as_of), now):
        scoped.append((rows[0].local_quantity, rows[0].broker_quantity))
    return scoped[0] if all(value == scoped[0] for value in scoped) else None


def selection(window, state, now=None, *, preview=None):
    """Return (instrument, disabled reason). Check the page again on every press, not just on its last paint."""
    if state.environment is not Environment.BROKER_SIMULATION:
        return '', ui_text('m13b.simulation_only')
    link = state.sinopac_connection
    if (
        not window._engine_reachable
        or faulted(state.automatic)
        or state.engine_state == 'CLOSED'
        or not state.context_id
        or state.context_epoch < 0
        or not state.account_ref
        or not link.generation
        or link.environment is not state.environment
        or link.phase != 'CONNECTED'
        or link.error_code
        or not any(account.alias == state.account_ref and account.selected and account.signed is True for account in link.accounts)
    ):
        return '', ui_text('m13b.need_connection')
    if state.automatic.state != 'PAUSED_WAITING_RESUME':
        return '', ui_text('m13b.need_pause')
    selected = selected_id(window.positions)
    chosen = [lot for lot in state.positions if lot.lot_id == selected and lot.account_ref == state.account_ref and lot.source == 'MANAGED']
    if len(chosen) != 1:
        return '', ui_text('m13b.need_selection')
    instrument = chosen[0].instrument_id
    lots = [lot for lot in state.positions if lot.instrument_id == instrument and lot.account_ref == state.account_ref and lot.quantity]
    if not lots or any(lot.direction is not chosen[0].direction or lot.source != 'MANAGED' for lot in lots):
        return '', ui_text('m13b.need_difference')
    actual = _observed(state, instrument, now or datetime.now(UTC), preview)
    local = sum(lot.quantity for lot in lots) * (1 if chosen[0].direction is Side.BUY else -1)
    if actual and actual[0] == local and reduction(*actual) and (len(lots) == 1 or actual[1] == 0):
        return instrument, ''
    return '', ui_text('m13b.need_difference')


def render_entry(window, state):
    instrument, reason = selection(window, state)
    widget = window.ledger_correction_entry
    widget.setEnabled(bool(instrument))
    hint = reason or ui_text('m13b.entry_hint')
    widget.setToolTip(hint)
    widget.setAccessibleDescription(hint)
    window.ledger_correction_reason.setText(reason)
    window.ledger_correction_reason.setVisible(bool(reason))
