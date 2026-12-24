"""Trading page composition."""

from desktop_app.features.trading.manual_actions import ManualActions
from desktop_app.features.trading.page_help import HelpText
from desktop_app.features.trading.trading_page import (
    configure_trading_actions,
    configure_trading_positions,
    confirm_trading_action,
    install_trading_environment,
)
from desktop_app.features.trading.trading_page_widgets import EmptyTableState, PositionColumns
from desktop_app.features.trading.widgets import label, table
from desktop_app.features.trading.workspace_parts import button_grid, new_page
from desktop_app.strings.catalog import ui_text
from quantlab.trading.application.contracts import UiAction


def trading_page(self) -> None:
    layout = new_page(self, 'trading')
    install_trading_environment(self, layout, self.pages.widget(3).widget())
    layout.addWidget(HelpText(ui_text('m2t.trading_hint'), ui_text('v2.control_hint'), 'trading_control'))
    button_grid(
        self,
        layout,
        (
            ('v2.stop_new', 'stop_button', lambda: confirm_trading_action(self, UiAction.STOP_NEW)),
            ('v2.cancel_entries', 'cancel_entries_button', lambda: confirm_trading_action(self, UiAction.CANCEL_ENTRIES)),
            ('v2.resume', 'resume_button', lambda: self.manual_controls.resume()),
            ('v2.reconcile', 'reconcile_button', lambda: self.command(UiAction.RECONCILE)),
            ('v2.flatten', 'flatten_button', self.flatten_selected),
            ('v2.transfer', 'transfer_button', self.transfer_selected),
        ),
    )
    configure_trading_actions(self)
    layout.addWidget(label('v2.positions'))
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
    self.position_columns = PositionColumns(self.positions, self.page_headers['trading'], self._position_columns, self._save_position_columns, self._feedback)
    layout.addWidget(self.positions)
    self.positions_empty = EmptyTableState(self.positions, ui_text('m2t.empty_positions'), lambda: self.manual_controls.next_step())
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
    self.manual_controls = ManualActions(self, layout)
    _reconciliation_panel(self, layout)
    layout.addStretch()


def _reconciliation_panel(self, layout) -> None:
    layout.addWidget(label('v2.reconciliation_title'))
    layout.addWidget(HelpText(ui_text('m2t.reconciliation_hint'), ui_text('v2.reconciliation_hint'), 'trading_reconciliation'))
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
    self.reconciliation.itemSelectionChanged.connect(lambda: self.positions.clearSelection() if self.reconciliation.selectedItems() else None)
    self.positions.itemSelectionChanged.connect(lambda: self.reconciliation.clearSelection() if self.positions.selectedItems() else None)
    layout.addWidget(self.reconciliation)
