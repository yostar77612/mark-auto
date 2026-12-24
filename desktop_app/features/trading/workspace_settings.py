"""Settings page composition."""

from decimal import Decimal

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QComboBox, QFormLayout, QGroupBox, QLabel, QLineEdit, QVBoxLayout, QWidget

from desktop_app.features.trading.flow_layout import FlowLayout
from desktop_app.features.trading.page_help import HelpText
from desktop_app.features.trading.sinopac_ui import install_panel
from desktop_app.features.trading.widgets import button, combo, table
from desktop_app.features.trading.workspace_parts import button_grid, new_page
from desktop_app.strings.catalog import ui_text
from quantlab.trading.domain.models import Environment


def settings_page(self) -> None:
    layout = new_page(self, 'settings')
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
    install_panel(self, layout)
    chatgpt = QGroupBox(ui_text('ux2.chatgpt'))
    chatgpt_layout = FlowLayout()
    self.chatgpt_button = button('redesign.header.connection', 'unified_chatgpt_connection')
    chatgpt_layout.addWidget(self.chatgpt_button)
    chatgpt.setLayout(chatgpt_layout)
    layout.addWidget(chatgpt)
    self.advanced = QGroupBox(ui_text('v2.advanced'))
    self.advanced.setCheckable(True)
    self.advanced.setChecked(False)
    advanced_layout = QVBoxLayout(self.advanced)
    self.advanced_content = QWidget()
    fields = QFormLayout(self.advanced_content)
    fields.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapLongRows)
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
    button_grid(
        self,
        layout,
        (
            ('v2.legacy_recovery', 'legacy_recovery_button', lambda: self.legacy_requested.emit('settings')),
            ('v2.close_engine', 'shutdown_button', self.shutdown_engine),
            ('v2.close_ui', 'close_ui_button', self.close),
        ),
    )
    layout.addStretch()
