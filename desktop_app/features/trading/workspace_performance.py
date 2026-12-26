"""Performance page composition."""

from decimal import Decimal, InvalidOperation

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QHBoxLayout, QHeaderView, QStyledItemDelegate

from desktop_app.features.trading.page_help import HelpText
from desktop_app.features.trading.performance_panel import PerformancePanel
from desktop_app.features.trading.trading_page_widgets import PositionColumns
from desktop_app.features.trading.widgets import label, table
from desktop_app.features.trading.workspace_parts import button_grid, new_page
from desktop_app.strings.catalog import ui_text


PERFORMANCE_NUMBERS = (4, 5, 6, 7, 8, 9, 12)
_MONEY = (4, 5, 6, 7, 8)


class _MoneyDelegate(QStyledItemDelegate):
    """Thousands separators on the screen only: the cell keeps the figure of the engine as it is."""

    def displayText(self, value, locale):
        try:
            return f'{Decimal(value):,}'
        except InvalidOperation:  # the words for an unknown figure
            return value


def filter_performance_rows(self) -> None:
    """The table shows the strategy of the filter; without one row left it says so instead of looking empty."""
    chosen = self.performance_panel.strategy_id()
    visible = 0
    for index, row in enumerate(self.state.performance):
        hidden = chosen not in ('', row.strategy_id)
        self.performance.setRowHidden(index, hidden)
        visible += not hidden
    selected = self.performance.currentRow()
    if selected >= 0 and self.performance.isRowHidden(selected):
        self.performance.clearSelection()
        self.performance.setCurrentCell(-1, -1)
    self.performance_empty.setText(ui_text('ux2.performance.table_filtered' if self.state.performance else 'performance.empty'))
    self.performance_empty.setVisible(not visible)


def performance_page(self) -> None:
    layout = new_page(self, 'performance')
    layout.addWidget(
        HelpText(
            ui_text('m2t.performance_hint'),
            ui_text('v2.performance_hint') + '\n\n' + ui_text('v2.performance_valuation_hint'),
            'performance_explanation',
        )
    )
    self.performance_panel = PerformancePanel(self.facade, self._trading_days, lambda: filter_performance_rows(self))
    layout.addWidget(self.performance_panel)
    heading = QHBoxLayout()
    self.performance_title = label('v2.performance_rows')
    self.performance_title.setObjectName('performance_title')
    heading.addWidget(self.performance_title, 1)
    layout.addLayout(heading)
    self.performance = table(
        (
            'v2.strategy_version',
            'v2.market',
            'v2.policy',
            'v2.environment',
            'v2.net_pnl',
            'v2.unrealized',
            'v2.costs',
            'v2.attributed_pnl',
            'v2.drawdown_recorded',
            'v2.held_days',
            'v2.drawdown_coverage',
            'v2.drawdown_as_of',
            'ux2.performance.trades',
        ),
        'performance_rows',
    )
    self.performance.horizontalHeaderItem(7).setToolTip(ui_text('v2.attributed_pnl_hint'))
    self.performance.horizontalHeaderItem(8).setToolTip(
        ui_text('v2.drawdown') + '\n' + ui_text('v2.performance_valuation_hint') + '\n' + ui_text('ux2.performance.drawdown_hint')
    )
    self.performance.horizontalHeaderItem(7).setText(ui_text('m2t.adjusted_pnl'))
    self.performance.horizontalHeaderItem(8).setText(ui_text('m2t.recorded_drawdown'))
    self.performance.horizontalHeaderItem(12).setToolTip(ui_text('ux2.performance.trades_hint'))
    header = self.performance.horizontalHeader()
    header.setStretchLastSection(False)
    header.setMinimumSectionSize(90)
    header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)  # the names get the room the figures leave
    self.performance.setTextElideMode(Qt.TextElideMode.ElideMiddle)  # the end of a name tells two of them apart
    self.performance.setTabKeyNavigation(False)  # Tab leaves the table; the arrows move in it
    money = _MoneyDelegate(self.performance)
    for column in _MONEY:
        self.performance.setItemDelegateForColumn(column, money)
    self.performance_columns = PositionColumns(
        self.performance,
        heading,
        self._performance_columns,
        self._save_performance_columns,
        self._feedback,
        defaults=(0, 4, 5, 6, 8, 12),
        name='performance_columns',
        hint=ui_text('ux2.performance.columns_hint'),
    )
    self.performance_empty = label('performance.empty')
    self.performance_empty.setObjectName('performance_empty')
    self.performance_empty.hide()
    layout.addWidget(self.performance_empty)
    layout.addWidget(self.performance)
    button_grid(
        self,
        layout,
        (
            ('v2.legacy_backtest', 'legacy_backtest_button', lambda: self.legacy_requested.emit('backtest')),
            ('v2.legacy_compare', 'legacy_compare_button', lambda: self.legacy_requested.emit('compare')),
        ),
    )
    layout.addStretch()
