"""Performance page composition."""

from desktop_app.features.trading.page_help import HelpText
from desktop_app.features.trading.widgets import label, table
from desktop_app.features.trading.workspace_parts import button_grid, new_page
from desktop_app.strings.catalog import ui_text


def performance_page(self) -> None:
    layout = new_page(self, 'performance')
    layout.addWidget(
        HelpText(
            ui_text('m2t.performance_hint'),
            ui_text('v2.performance_hint') + '\n\n' + ui_text('v2.performance_valuation_hint'),
            'performance_explanation',
        )
    )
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
        ),
        'performance_rows',
    )
    self.performance.horizontalHeaderItem(7).setToolTip(ui_text('v2.attributed_pnl_hint'))
    self.performance.horizontalHeaderItem(8).setToolTip(ui_text('v2.drawdown') + '\n' + ui_text('v2.performance_valuation_hint'))
    self.performance.horizontalHeaderItem(7).setText(ui_text('m2t.adjusted_pnl'))
    self.performance.horizontalHeaderItem(8).setText(ui_text('m2t.recorded_drawdown'))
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
