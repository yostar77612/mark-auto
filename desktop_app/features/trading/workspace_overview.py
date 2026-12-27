"""Overview page composition."""

from desktop_app.features.trading.dashboard import DashboardWidget
from desktop_app.features.trading.notice_summary import DailySummaryPanel
from desktop_app.features.trading.page_help import HelpText
from desktop_app.features.trading.shell_parts import ConclusionBar
from desktop_app.features.trading.trading_page import confirm_trading_action
from desktop_app.features.trading.widgets import button
from desktop_app.features.trading.workspace_parts import button_grid, new_page
from desktop_app.strings.catalog import ui_text
from quantlab.trading.application.contracts import UiAction


def overview_page(self) -> None:
    layout = new_page(self, 'overview')
    self.notice_entry = button('notice.title', 'overview_notices')  # the list of notices; notice_ui answers it
    self.page_headers['overview'].addWidget(self.notice_entry)
    self.overview_conclusion = ConclusionBar('overview_conclusion')  # built first: it is read and tabbed to first
    layout.addWidget(self.overview_conclusion)
    self.dashboard = DashboardWidget(lambda action: confirm_trading_action(self, action))
    self.dashboard.strategy_setup.clicked.connect(lambda: (self.navigation.setCurrentRow(1), self.new_strategy()))
    layout.addWidget(self.dashboard.pending_section)
    self.daily_summary = DailySummaryPanel()  # notice_ui fills it; hidden until the engine was asked for it
    layout.addWidget(self.daily_summary)
    layout.addWidget(self.dashboard)
    self.overview_status = self.dashboard.status
    self.overview_deployments = self.dashboard.strategy_summary
    self.issue_details = self.dashboard.issue_details
    self.events = self.dashboard.events
    self.overview_stop = self.dashboard.operation_buttons[UiAction.STOP_NEW]
    self.overview_cancel_entries = self.dashboard.operation_buttons[UiAction.CANCEL_ENTRIES]
    self.overview_reconcile = self.dashboard.operation_buttons[UiAction.RECONCILE]
    layout.addWidget(HelpText(ui_text('m2t.overview_hint'), ui_text('v2.start_hint'), 'overview_start'))
    button_grid(
        self,
        layout,
        (
            ('v2.new_strategy', 'overview_new_strategy', lambda: (self.navigation.setCurrentRow(1), self.new_strategy())),
            ('v2.local_step', 'overview_step', lambda: self.command(UiAction.STEP)),
        ),
    )
    layout.addStretch()
