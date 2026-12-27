"""Trading page composition."""

from PySide6.QtWidgets import QGroupBox, QHBoxLayout, QToolButton, QVBoxLayout

from desktop_app.features.trading.flow_layout import FlowLayout
from desktop_app.features.trading.ledger_correction_dialog import open_correction
from desktop_app.features.trading.manual_actions import ManualActions
from desktop_app.features.trading.page_help import HelpText
from desktop_app.features.trading.shell_parts import SelectionActionBar
from desktop_app.features.trading.trading_page import (
    configure_trading_actions,
    configure_trading_positions,
    confirm_trading_action,
    install_trading_environment,
)
from desktop_app.features.trading.trading_page_widgets import EmptyTableState, PositionColumns, keep_unselected, plain_line
from desktop_app.features.trading.widgets import button, label, table
from desktop_app.features.trading.workspace_parts import new_page
from desktop_app.strings.catalog import ui_text
from quantlab.trading.application.contracts import UiAction


_TABLE_HEIGHT = 176  # four rows: a 1366x768 screen loses some height to its task bar and title bar


def trading_page(self) -> None:
    layout = new_page(self, 'trading')
    layout.setSpacing(8)  # positions and orders share the first screen at 1366x768
    install_trading_environment(self, layout, self.pages.widget(3).widget())
    position_bar = _positions(self, layout)
    order_bar = _orders(self, layout)
    # The automatic status is inserted before this section once the other pages exist.
    self.trading_advanced = QGroupBox(ui_text('ux2.trading.advanced'))
    self.trading_advanced.setObjectName('trading_advanced')
    advanced = QVBoxLayout(self.trading_advanced)
    self.trading_control_help = HelpText(ui_text('m2t.trading_hint'), ui_text('v2.control_hint'), 'trading_control')
    advanced.addWidget(self.trading_control_help)
    _account_actions(self, advanced)
    configure_trading_actions(self)
    _reconciliation_panel(self, advanced)
    layout.addWidget(self.trading_advanced)
    self.manual_controls = ManualActions(self, advanced, position_bar, order_bar)
    layout.addStretch()


def _action(self, bar, key: str, name: str, callback) -> None:
    widget = button(key, name)
    widget.clicked.connect(callback)
    bar.addWidget(widget)
    setattr(self, name, widget)


def _account_actions(self, layout) -> None:
    """What acts on the whole account, never on a selected row."""
    row = QHBoxLayout()
    self.stop_reason, self.resume_reason = plain_line('trading_stop_reason'), plain_line('trading_resume_reason')
    for caption, reason, definitions in (
        (
            'ux2.trading.stop_group',
            self.stop_reason,
            (
                ('v2.stop_new', 'stop_button', lambda: confirm_trading_action(self, UiAction.STOP_NEW)),
                ('v2.cancel_entries', 'cancel_entries_button', lambda: confirm_trading_action(self, UiAction.CANCEL_ENTRIES)),
            ),
        ),
        (
            'ux2.trading.reconcile_group',
            self.resume_reason,
            (
                ('v2.reconcile', 'reconcile_button', lambda: self.command(UiAction.RECONCILE)),
                ('v2.resume', 'resume_button', lambda: self.manual_controls.resume()),
            ),
        ),
    ):
        group = QGroupBox(ui_text(caption))
        body = QVBoxLayout(group)
        buttons = FlowLayout()
        body.addLayout(buttons)
        for definition in definitions:
            _action(self, buttons, *definition)
        body.addWidget(reason)
        body.addStretch()
        row.addWidget(group, 1)
    layout.addLayout(row)


def _positions(self, layout) -> SelectionActionBar:
    heading = QHBoxLayout()
    heading.addWidget(label('v2.positions'))
    self.ledger_correction_reason = plain_line('ledger_correction_reason')
    heading.addWidget(self.ledger_correction_reason, 1)
    self.ledger_correction_entry = QToolButton()
    self.ledger_correction_entry.setObjectName('ledger_correction_entry')
    self.ledger_correction_entry.setText(ui_text('m13b.entry'))
    self.ledger_correction_entry.setAccessibleName(ui_text('m13b.entry'))
    self.ledger_correction_entry.setEnabled(False)
    self.ledger_correction_entry.clicked.connect(lambda: open_correction(self))
    heading.addWidget(self.ledger_correction_entry)
    layout.addLayout(heading)
    self.positions = table(
        (
            'v2.instrument',
            'v2.quantity',
            'v2.sellable',
            'v2.policy',
            'v2.account',
            'v2.strategy_version',
            'v2.entry_day',
            'v2.policy_held_days',
            'v2.exit_window',
            'v2.protection',
            'v2.source',
            'v2.quote_time',
        ),
        'positions',
    )
    configure_trading_positions(self.positions)
    keep_unselected(self.positions)
    self.positions.setMaximumHeight(_TABLE_HEIGHT)
    self.position_columns = PositionColumns(self.positions, self.page_headers['trading'], self._position_columns, self._save_position_columns, self._feedback)
    layout.addWidget(self.positions)
    self.positions_empty = EmptyTableState(self.positions, ui_text('m2t.empty_positions'), lambda: self.manual_controls.next_step())
    # Below its table: it appears with a click on a row, and a row that moved away would put another one under the pointer.
    bar = SelectionActionBar('position_actions')
    layout.addWidget(bar)
    self.flatten_button, self.transfer_button = button('v2.flatten', 'flatten_button'), button('v2.transfer', 'transfer_button')
    self.flatten_button.clicked.connect(self.flatten_selected)
    self.transfer_button.clicked.connect(self.transfer_selected)
    bar.add_action(self.flatten_button)
    bar.add_action(self.transfer_button)
    return bar


def _orders(self, layout) -> SelectionActionBar:
    layout.addWidget(label('v2.orders'))
    self.orders = table(('v2.instrument', 'v2.direction', 'v2.quantity', 'v2.filled', 'v2.state', 'v2.order_scope', 'v2.account'), 'orders')
    self.order_columns = PositionColumns(
        self.orders,
        self.page_headers['trading'],
        self._order_columns,
        self._save_order_columns,
        self._feedback,
        defaults=(0, 1, 2, 3, 4, 5),
        name='order_columns',
        caption=ui_text('m2m.order_columns'),
        hint=ui_text('m2m.order_columns_hint'),
    )
    layout.addWidget(self.orders)
    self.orders_empty = EmptyTableState(self.orders, ui_text('m2t.empty_orders'), lambda: self.manual_controls.next_step())
    keep_unselected(self.orders)
    self.orders.setMaximumHeight(_TABLE_HEIGHT)
    bar = SelectionActionBar('order_actions')
    layout.addWidget(bar)
    return bar


def _reconciliation_panel(self, layout) -> None:
    layout.addWidget(label('v2.reconciliation_title'))
    self.reconciliation_help = HelpText(ui_text('m2t.reconciliation_hint'), ui_text('v2.reconciliation_hint'), 'trading_reconciliation')
    layout.addWidget(self.reconciliation_help)
    self.reconciliation_status = label('v2.reconciliation_unknown')
    self.reconciliation_status.setObjectName('reconciliation_status')
    layout.addWidget(self.reconciliation_status)
    self.reconciliation = table(
        (
            'v2.account',
            'v2.instrument',
            'v2.reconciliation_kind',
            'v2.reconciliation_local',
            'v2.reconciliation_broker',
            'v2.reconciliation_delta',
            'v2.sellable',
            'v2.reconciliation_order_ref',
            'v2.state',
            'v2.reconciliation_as_of',
        ),
        'reconciliation_differences',
    )
    keep_unselected(self.reconciliation)
    self.reconciliation.itemSelectionChanged.connect(lambda: self.positions.clearSelection() if self.reconciliation.selectedItems() else None)
    self.positions.itemSelectionChanged.connect(lambda: self.reconciliation.clearSelection() if self.positions.selectedItems() else None)
    layout.addWidget(self.reconciliation)
