"""What the controls of the trading page say: whom they act on, why they are off, and what a fault or a silent engine means.

Nothing here decides what a control sends. A state that is not known to be normal is never described as normal.
"""

from PySide6.QtWidgets import QWidget

from desktop_app.features.trading.conclusion import faulted
from desktop_app.features.trading.labels import state_label
from desktop_app.features.trading.ledger_correction_entry import render_entry
from desktop_app.features.trading.manual_presenter import reasons_text, strategy_for, working_exit
from desktop_app.features.trading.shell_parts import SelectionActionBar
from desktop_app.features.trading.trading_page import environment_text, position_quantity, stop_hint
from desktop_app.features.trading.widgets import selected_id
from desktop_app.strings.catalog import ui_text
from quantlab.trading.domain.models import Environment


def engine_warning(window, state) -> str:
    """Why nothing on the page can be relied on; empty while the engine answers and runs without a fault."""
    if faulted(state.automatic):
        return ui_text('ux2.trading.fault_local' if state.environment is Environment.LOCAL else 'ux2.trading.fault')
    return '' if window._engine_reachable else ui_text('ux2.trading.unreachable')


def stop_warning(window, state) -> str:
    """The same for a stop button, whose usual hint promises that protective exits go on."""
    warning = engine_warning(window, state)
    if not warning:
        return ''
    if faulted(state.automatic):
        return warning + ui_text('ux2.trading.stop_fault')
    return warning + ui_text('ux2.trading.stop_unreachable_local' if state.environment is Environment.LOCAL else 'ux2.trading.stop_unreachable')


def short_warning(window, state) -> str:
    """The full text is at the top of the page."""
    if not engine_warning(window, state):
        return ''
    return ui_text('ux2.trading.fault_short' if faulted(state.automatic) else 'ux2.trading.unreachable_short')


def explain(widget: QWidget, text: str) -> None:
    """A hint for the mouse and for a screen reader alike."""
    if (widget.toolTip(), widget.accessibleDescription()) != (text, text):
        widget.setToolTip(text)
        widget.setAccessibleDescription(text)


def reconciliation_text(window, state) -> str:
    known = (
        ui_text('v2.reconciliation_count').format(len(state.reconciliation))
        if state.reconciliation
        else ui_text('v2.reconciliation_clear' if state.reconciliation_verified else 'v2.reconciliation_unknown')
    )
    if faulted(state.automatic):
        return ui_text('ux2.trading.reconciliation_fault')
    return known if window._engine_reachable else ui_text('ux2.trading.reconciliation_stale') + '\n' + known


def _only(items, name: str, identity: str):
    """The one item on the screen with this identity; two of them would leave open which is meant."""
    found = [item for item in items if identity and getattr(item, name) == identity]
    return found[0] if len(found) == 1 else None


def _manual_reason(controller, state) -> str:
    """Why no manual command of this account can be sent; empty when one can."""
    if not controller.matches(state) or not state.manual.can_mutate:
        return reasons_text(state.manual) or ui_text('m2m.not_ready')
    return ui_text('m2m.pending') if controller.unresolved(state) else ''


class TradingPageState:
    """Owned by the manual controls, which are rendered after every reading, every selection and every answer."""

    def __init__(self, controller, position_bar: SelectionActionBar, order_bar: SelectionActionBar):
        self.controller, self.window = controller, controller.window
        self.position_bar, self.order_bar = position_bar, order_bar

    def render(self, state) -> None:
        window = self.window
        warning = engine_warning(window, state)
        render_entry(window, state)
        text = environment_text(state.environment)
        window.trading_environment_notice.setText(text + '\n' + warning if warning else text)
        notice = window.trading_environment_notice
        if bool(notice.property('engineWarning')) != bool(warning):  # not in the colour of an environment that works
            notice.setProperty('engineWarning', bool(warning))
            notice.style().unpolish(notice)
            notice.style().polish(notice)
        window.reconciliation_status.setText(reconciliation_text(window, state))
        for widget in (window.stop_button, window.overview_stop):
            explain(widget, stop_warning(window, state) or stop_hint(state.environment))
        live = state.environment is Environment.LIVE
        cancel_hint = ui_text('m2t.orders_disabled' if live else 'm2t.cancel_hint')
        for widget in (window.cancel_entries_button, window.overview_cancel_entries):
            explain(widget, warning or cancel_hint)
        for widget in (window.reconcile_button, window.overview_reconcile):
            explain(widget, warning or ui_text('m2t.reconcile_hint'))
        resume = self._resume_reason(state)
        explain(window.resume_button, resume or ui_text('m2t.resume_hint'))
        self._position(state, warning)
        self._order(state, warning)
        if self.controller.command_running():
            return  # a line that comes and goes with every press would move the page
        short = short_warning(window, state)
        self._line(window.stop_reason, short or (cancel_hint if live else ''))
        self._line(window.resume_reason, short or resume)

    @staticmethod
    def _line(widget, text: str) -> None:
        widget.setText(text)
        widget.setVisible(bool(text))

    def _resume_reason(self, state) -> str:
        """Why new entries cannot be resumed here; empty when the button works."""
        warning = engine_warning(self.window, state)
        if warning:
            return warning
        if state.environment is Environment.LIVE:
            return ui_text('m2t.orders_disabled')
        if state.environment is Environment.LOCAL:
            return ''
        if self.controller.unresolved(state):
            return ui_text('m2m.pending')
        if not self.controller.matches(state):
            return reasons_text(state.manual) or ui_text('m2m.not_ready')
        if not state.manual.confirmed or state.manual.capital is None:
            return ui_text('m2m.need_book')
        return '' if state.manual.halted else ui_text('ux2.trading.not_halted')

    def _flatten_reason(self, state, position) -> str:
        if state.environment is Environment.LIVE:
            return ui_text('m2t.orders_disabled')
        if state.environment is Environment.LOCAL:
            return ''
        if position.account_ref != state.account_ref:
            return ui_text('ux2.trading.other_account')
        reason = _manual_reason(self.controller, state)
        if reason:
            return reason
        if not state.manual.confirmed or state.manual.capital is None:
            return ui_text('m2m.need_book')
        if position.strategy_id == state.manual.book_id:
            return ''
        if not strategy_for(state, position):
            return ui_text('ux2.trading.not_manual_position')
        _, reason = working_exit(state, position)
        return reason or ('' if 0 < position.quantity <= position.sellable_quantity else ui_text('m13.unsellable'))

    def _order_reason(self, state, order) -> str:
        if state.environment is Environment.LIVE:
            return ui_text('m2t.orders_disabled')
        if state.environment is Environment.BROKER_SIMULATION and order.account_ref != state.account_ref:
            return ui_text('ux2.trading.other_account')
        if state.environment is Environment.LOCAL or order.order_id not in state.manual.manual_order_ids:
            return ui_text('ux2.trading.not_manual_order')
        return _manual_reason(self.controller, state)

    def _position(self, state, warning: str) -> None:
        window = self.window
        position = _only(state.positions, 'lot_id', selected_id(window.positions))
        if position is None:
            self._leave(self.position_bar, window.positions)
            return
        reason = self._flatten_reason(state, position)
        usual = ui_text('m2m.exit_source' if state.environment is Environment.BROKER_SIMULATION else 'm2t.flatten_hint')
        if state.environment is Environment.BROKER_SIMULATION and position.strategy_id != state.manual.book_id:
            usual = ui_text('m13.hint')
        explain(window.flatten_button, warning or reason or usual)
        explain(window.transfer_button, warning or ui_text('m2t.transfer_hint' if state.strategies else 'ux2.trading.no_destination'))
        direction = ui_text('v2.long' if position.direction.value == 'BUY' else 'v2.short')
        self.position_bar.show_selection(
            ui_text('ux2.trading.selected_position').format(
                position.instrument_id,
                f'{direction} {position_quantity(position.quantity, position.unit)}',
                position.account_ref or ui_text('watch.unknown'),
                f'{position.strategy_id} v{position.strategy_version}',
            )
        )
        if not self.controller.command_running():
            nowhere = '' if state.strategies else ui_text('ux2.trading.no_destination')
            self.position_bar.show_reason(short_warning(window, state) or reason or nowhere)

    def _order(self, state, warning: str) -> None:
        window = self.window
        order = _only(state.orders, 'order_id', selected_id(window.orders))
        if order is None:
            self._leave(self.order_bar, window.orders)
            return
        reason = self._order_reason(state, order)
        explain(self.controller.cancel, warning or reason or ui_text('ux2.trading.order_cancel_hint'))
        explain(self.controller.amend, warning or reason or ui_text('ux2.trading.order_amend_hint'))
        self.order_bar.show_selection(
            ui_text('ux2.trading.selected_order').format(
                order.instrument_id,
                ui_text('v2.long' if order.side.value == 'BUY' else 'v2.short'),
                position_quantity(order.quantity, order.unit),
                state_label(order.state),
                order.account_ref or ui_text('watch.unknown'),
            )
        )
        if not self.controller.command_running():
            self.order_bar.show_reason(short_warning(window, state) or reason)

    def _leave(self, bar: SelectionActionBar, table: QWidget) -> None:
        """The selection is gone and its actions with it; the focus stays with the table instead of falling on what comes next."""
        focused = self.window.focusWidget()
        if focused is not None and bar.isAncestorOf(focused):
            table.setFocus()
        bar.show_selection('')
