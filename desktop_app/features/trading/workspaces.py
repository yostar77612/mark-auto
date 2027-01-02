"""Workspace composition; all actions delegate to the window command boundary."""

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QHBoxLayout, QLabel, QListWidget, QStackedWidget, QVBoxLayout, QWidget

from desktop_app.features.trading.account_risk_controls import AccountRiskControls
from desktop_app.features.trading.automatic_status import AutomaticControls
from desktop_app.features.trading.shell_parts import AlertBanner, FeedbackBar, WholeOrNothingLabel
from desktop_app.features.trading.widgets import button
from desktop_app.features.trading.workspace_market import market_page
from desktop_app.features.trading.workspace_overview import overview_page
from desktop_app.features.trading.workspace_parts import PAGE_KEYS
from desktop_app.features.trading.workspace_performance import performance_page
from desktop_app.features.trading.workspace_settings import settings_page
from desktop_app.features.trading.workspace_strategy import strategy_page
from desktop_app.features.trading.workspace_trading import trading_page
from desktop_app.strings.catalog import ui_text


def build(self) -> None:
    root = QWidget()
    outer = QVBoxLayout(root)
    outer.setContentsMargins(12, 10, 12, 10)
    self.context = QLabel()
    self.context.setTextFormat(Qt.TextFormat.PlainText)
    self.context.setObjectName('persistent_context')
    self.context.setWordWrap(True)
    self.context.setAccessibleName(ui_text('v2.persistent_context'))
    self.summary = QLabel()
    self.summary.setTextFormat(Qt.TextFormat.PlainText)
    self.summary.setWordWrap(True)
    self.summary.setObjectName('persistent_summary')
    self.notice = QLabel()
    self.notice.setTextFormat(Qt.TextFormat.PlainText)
    self.notice.setObjectName('trading_notice')
    self.notice.setWordWrap(True)
    # context, summary and notice are shown in the detail dialog that the top bar badges open.
    self.top_bar = QWidget()
    self.top_bar.setObjectName('trading_top_bar')
    self.top_bar.setMaximumHeight(48)
    header = QHBoxLayout(self.top_bar)
    header.setContentsMargins(0, 0, 0, 0)
    header.setSpacing(5)
    outer.addWidget(self.top_bar)
    self.feedback_bar = FeedbackBar(root)
    outer.addWidget(self.feedback_bar.slot)
    self.research_job = WholeOrNothingLabel()
    self.research_job.setTextFormat(Qt.TextFormat.PlainText)
    self.research_job.setObjectName('unified_research_job')
    self.research_job.setWordWrap(False)
    self.research_job.set_short(ui_text('ux2.short.research'))
    self.research_job.hide()
    self.cancel_research_button = button('unified.cancel_research', 'unified_cancel_research')
    self.cancel_research_button.setToolTip(ui_text('unified.cancel_research_hint'))
    self.cancel_research_button.setEnabled(False)
    self.cancel_research_button.hide()
    body = QHBoxLayout()
    self.navigation = QListWidget()
    self.navigation.setObjectName('trading_navigation')
    self.navigation.setAccessibleName(ui_text('v2.navigation'))
    self.navigation.setMaximumWidth(160)
    self.navigation.setMinimumWidth(105)
    self.navigation.addItems([ui_text(key) for key in PAGE_KEYS.values()])
    self.pages = QStackedWidget()
    self.pages.setObjectName('trading_workspaces')
    body.addWidget(self.navigation)
    body.addWidget(self.pages, 1)
    outer.addLayout(body, 1)
    self.alert_banner = AlertBanner(root)
    outer.addWidget(self.alert_banner)
    self.setCentralWidget(root)
    overview_page(self)
    strategy_page(self)
    market_page(self)
    trading_page(self)
    performance_page(self)
    settings_page(self)
    self.automatic_controls = AutomaticControls(self, header)
    self.account_risk_controls = AccountRiskControls(self)
    self.navigation.currentRowChanged.connect(self.pages.setCurrentIndex)
    self.navigation.itemClicked.connect(lambda item: self.pages.setCurrentIndex(self.navigation.row(item)))
    self.navigation.itemActivated.connect(lambda item: self.pages.setCurrentIndex(self.navigation.row(item)))

    def selected_workspace():
        # Accessibility selection changes do not necessarily move Qt's current
        # index. Keep the same read-only route authoritative for every input.
        selected = self.navigation.selectedItems()
        if len(selected) == 1:
            row = self.navigation.row(selected[0])
            if self.navigation.currentRow() != row:
                self.navigation.setCurrentRow(row)
            self.pages.setCurrentIndex(row)

    self.navigation.itemSelectionChanged.connect(selected_workspace)
    self.navigation.setCurrentRow(0)
    self.setStyleSheet('''
        QMainWindow {background:#f3f6fa; color:#152438;}
        QLabel {color:#152438;}
        QPushButton {padding:6px 10px; border:1px solid #b3c4d9; border-radius:5px; background:#ffffff;}
        QPushButton:hover {background:#e4efff;}
        QPushButton:focus {border:2px solid #185db8;}
        QPushButton:disabled {color:#697587; background:#eef1f5;}
        QListWidget {background:#132b48; color:#ffffff; border-radius:8px; padding:5px;}
        QListWidget::item {padding:14px 8px;}
        QListWidget::item:selected {background:#235fa8; border-radius:5px;}
        QTableWidget {background:#ffffff; alternate-background-color:#f0f5fb; gridline-color:#d9e2ee; border:1px solid #d9e2ee;}
        QHeaderView::section {background:#e5edf7; padding:7px; color:#152438;}
        QGroupBox {background:#ffffff; border:1px solid #d9e2ee; border-radius:6px; margin-top:12px; padding-top:14px;}
        QLineEdit,QComboBox,QSpinBox {padding:6px; border:1px solid #9eafc3; border-radius:4px; background:#ffffff;}
        QLabel#persistent_context {background:#132b48; color:white; padding:10px; border-radius:6px; font-weight:600;}
        QLabel#persistent_summary {padding:6px; font-weight:600;}
        QLabel#trading_notice {color:#8a3f04; padding:5px;}
    ''')
