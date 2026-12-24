"""Settings page composition."""

from decimal import Decimal

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QComboBox, QFormLayout, QGroupBox, QLabel, QLineEdit, QVBoxLayout, QWidget

from desktop_app.features.trading.flow_layout import FlowLayout
from desktop_app.features.trading.page_help import HelpText
from desktop_app.features.trading.settings_broker_panel import install_split_panel
from desktop_app.features.trading.settings_tabs import SettingsTabs
from desktop_app.features.trading.widgets import button, combo, label, table
from desktop_app.features.trading.workspace_parts import button_grid, new_page
from desktop_app.strings.catalog import ui_text
from quantlab.trading.domain.models import Environment


def _connection_tab(self, layout) -> None:
    install_split_panel(self, layout)
    chatgpt = QGroupBox(ui_text('ux2.chatgpt'))
    chatgpt_layout = FlowLayout()
    self.chatgpt_button = button('redesign.header.connection', 'unified_chatgpt_connection')
    chatgpt_layout.addWidget(self.chatgpt_button)
    chatgpt.setLayout(chatgpt_layout)
    layout.addWidget(chatgpt)


def _account_tab(self, layout) -> None:
    self.environment = combo((('v2.local', Environment.LOCAL), ('v2.broker_sim', Environment.BROKER_SIMULATION), ('v2.live', Environment.LIVE)), 'environment')
    self.account = QComboBox()
    self.account.setObjectName('account_context')
    self.account.setAccessibleName(ui_text('v2.account'))
    form = QFormLayout()
    form.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapLongRows)
    form.addRow(ui_text('v2.environment'), self.environment)
    form.addRow(ui_text('v2.account'), self.account)
    layout.addLayout(form)
    self.environment.currentIndexChanged.connect(self._environment_selected)
    self.account.currentIndexChanged.connect(self._switch_context)
    layout.addWidget(
        HelpText(
            ui_text('m2.connection.context_hint'),
            ui_text('m2.connection.context_help') + '\n\n' + ui_text('v2.external_hint'),
            'settings_context',
        )
    )
    self.accounts = table(('v2.account', 'v2.environment', 'v2.market', 'v2.allocation', 'v2.availability'), 'accounts')
    self.advanced = QGroupBox(ui_text('v2.advanced'))
    self.advanced.setAccessibleName(ui_text('v2.advanced'))
    self.advanced.setCheckable(True)
    self.advanced.setChecked(False)
    advanced_layout = QVBoxLayout(self.advanced)
    self.advanced_content = QWidget()
    fields = QFormLayout(self.advanced_content)
    fields.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapLongRows)
    self.accounts.setTabKeyNavigation(False)  # Tab leaves the table; the arrow keys move between its cells
    fields.addRow(self.accounts)
    self.add_context_button = button('m2.connection.legacy_import', 'add_context_button')
    self.add_context_button.clicked.connect(self.add_context)
    fields.addRow(self.add_context_button)
    self.stock_budget = QLineEdit()
    self.futures_budget = QLineEdit()
    self.setting_risk = combo((('v2.risk_2', Decimal('0.02')), ('v2.risk_3', Decimal('0.03'))), 'risk')
    for widget, name in ((self.stock_budget, 'stock_budget'), (self.futures_budget, 'futures_budget')):
        widget.setObjectName(name)
        widget.setAccessibleName(ui_text('v2.' + name))
        widget.textEdited.connect(self._dirty_settings)
        fields.addRow(ui_text('v2.' + name), widget)
    self.setting_risk.currentIndexChanged.connect(self._dirty_settings)
    fields.addRow(ui_text('v2.risk'), self.setting_risk)
    fields.addRow(HelpText(ui_text('m2t.settings_hint'), ui_text('v2.settings_hint'), 'settings_limits'))
    save = button('v2.save_settings', 'save_settings_button')
    save.clicked.connect(self.save_settings)
    fields.addRow(save)
    self.diagnostics = QLabel()
    self.diagnostics.setTextFormat(Qt.TextFormat.PlainText)
    self.diagnostics.setWordWrap(True)
    fields.addRow(self.diagnostics)
    advanced_layout.addWidget(self.advanced_content)
    self.advanced_content.setVisible(False)
    self.advanced.toggled.connect(self.advanced_content.setVisible)
    layout.addWidget(self.advanced)


def _notification_tab(self, layout) -> None:
    layout.addWidget(label('ux2.settings.notifications_empty'))
    # Where the notification settings of M12-B go; empty until then, so nothing here looks adjustable.
    container = QWidget()
    container.setObjectName('settings_notification_container')
    self.notification_settings_layout = QVBoxLayout(container)
    self.notification_settings_layout.setContentsMargins(0, 0, 0, 0)
    layout.addWidget(container)


def _backup_tab(self, layout) -> None:
    layout.addWidget(label('ux2.settings.backup_hint'))
    button_grid(self, layout, (('v2.legacy_recovery', 'legacy_recovery_button', lambda: self.legacy_requested.emit('settings')),))
    program = QGroupBox(ui_text('ux2.settings.program'))
    button_grid(
        self,
        QVBoxLayout(program),
        (('v2.close_engine', 'shutdown_button', self.shutdown_engine), ('v2.close_ui', 'close_ui_button', self.close)),
    )
    layout.addWidget(program)


def settings_page(self) -> None:
    layout = new_page(self, 'settings')
    tabs = self.settings_tabs = SettingsTabs(self)
    layout.addWidget(tabs.widget)
    _connection_tab(self, tabs.layouts['connection'])
    _account_tab(self, tabs.layouts['account'])
    tabs.layouts['fees'].addWidget(label('ux2.settings.fees_hint'))
    tabs.layouts['fees'].addWidget(self.broker_panel.fee_group)  # moved out of the connection panel
    _notification_tab(self, tabs.layouts['notifications'])
    _backup_tab(self, tabs.layouts['backup'])
    for tab_layout in tabs.layouts.values():
        tab_layout.addStretch()
    layout.addStretch()
    self.broker_panel.draft_changed.connect(tabs.refresh)
    for field in (self.stock_budget, self.futures_budget):
        field.textEdited.connect(tabs.refresh)
    self.setting_risk.currentIndexChanged.connect(tabs.refresh)
    account_risk_added = []

    def place_account_risk(_row):
        # AccountRiskControls puts its group on the page after this builder; the first navigation comes right after it.
        controls = getattr(self, 'account_risk_controls', None)
        if controls is None or account_risk_added:
            return
        account_risk_added.append(True)
        content = self.pages.widget(tabs.page_index).widget()
        groups = content.findChildren(QGroupBox, options=Qt.FindChildOption.FindDirectChildrenOnly)
        tabs.adopt(next(group for group in groups if group.isAncestorOf(controls.account)), 2)  # below the account and its note
        for signal in (controls.daily.textEdited, controls.order.textEdited, controls.positions.valueChanged):
            signal.connect(tabs.refresh)

    self.navigation.currentRowChanged.connect(place_account_risk)
