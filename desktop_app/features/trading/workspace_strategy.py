"""Strategy page composition."""

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QTabWidget, QVBoxLayout, QWidget

from desktop_app.features.trading.flow_layout import FlowLayout
from desktop_app.features.trading.strategy_actions import NameColumnFirst, StrategyActions
from desktop_app.features.trading.strategy_controls import StrategyControls
from desktop_app.features.trading.trading_page_widgets import EmptyTableState, PositionColumns
from desktop_app.features.trading.widgets import button, label, table
from desktop_app.features.trading.workspace_parts import button_grid, new_page
from desktop_app.strings.catalog import ui_text
from quantlab.trading.application.contracts import UiAction


def _strategy_buttons(self, layout, definitions: tuple[tuple[str, str, object], ...]) -> None:
    """One prominent create button and the research-model one; the actions on a strategy appear with a selection.

    The labels are long (up to nine characters) and the page can be as narrow as ~390 px, so both rows wrap
    instead of squeezing: every label stays readable at any width.
    """
    widgets = {}
    for key, name, callback in definitions:
        widget = button(key, name)
        widget.clicked.connect(callback)
        widgets[name] = widget
        setattr(self, name, widget)
    create_bar = FlowLayout()
    create_bar.addWidget(self.new_strategy_button)
    create_bar.addWidget(self.research_model_create)
    layout.addLayout(create_bar)
    self.strategy_actions = StrategyActions(widgets)
    layout.addWidget(self.strategy_actions)


def strategy_page(self) -> None:
    layout = new_page(self, 'strategy')
    self.strategy_tabs = QTabWidget()
    self.strategy_tabs.setObjectName('strategy_tabs')
    self.strategy_tabs.setAccessibleName(ui_text('v2.strategies'))
    listing, research = QWidget(), QWidget()
    listing_layout, research_layout = QVBoxLayout(listing), QVBoxLayout(research)
    _strategy_buttons(
        self,
        listing_layout,
        (
            ('v2.new_strategy', 'new_strategy_button', self.new_strategy),
            ('research_model.create_button', 'research_model_create', self.new_research_model_strategy),
            ('v2.new_version', 'version_button', self.new_version),
            ('v2.deploy', 'deploy_button', self.deploy_selected),
            ('u3.clone', 'clone_strategy_button', lambda: self.strategy_controls.manage(UiAction.CLONE_STRATEGY)),
            ('u3.disable', 'disable_strategy_button', lambda: self.strategy_controls.manage(UiAction.DISABLE_STRATEGY)),
            ('u3.disable', 'more_disable_strategy_button', lambda: self.strategy_controls.manage(UiAction.DISABLE_STRATEGY)),
            ('u3.delete', 'delete_strategy_button', lambda: self.strategy_controls.manage(UiAction.DELETE_STRATEGY)),
            ('u3.go_research', 'go_strategy_research', lambda: self.strategy_controls.research()),
            ('v2.local_step', 'strategy_step', lambda: self.command(UiAction.STEP)),
        ),
    )
    for name in ('disable_strategy_button', 'more_disable_strategy_button', 'delete_strategy_button'):
        getattr(self, name).setProperty('role', 'danger')
    listing_layout.addWidget(label('v2.version_hint'))
    self.strategies = table(
        (
            'v2.name',
            'v2.version',
            'v2.market',
            'v2.instrument',
            'v2.policy',
            'v2.state',
            'v2.account',
            'v2.evidence',
            'v2.environment',
            'dashboard.today.net_pnl',
            'u3.recent_signal',
        ),
        'strategies',
    )
    self.strategy_fit = NameColumnFirst(self.strategies)
    self.strategies.setWordWrap(False)
    self.strategies.setTabKeyNavigation(False)  # Tab leaves the table; the arrow keys move between its cells
    self.strategies.setTextElideMode(Qt.TextElideMode.ElideRight)
    self.strategy_columns = PositionColumns(
        self.strategies,
        self.page_headers['strategy'],
        self._strategy_columns,
        self._save_strategy_columns,
        self._feedback,
        defaults=(0, 3, 4, 5, 8, 9),
        name='strategy_columns',
    )
    for action in self.strategy_columns.actions.values():
        action.triggered.connect(lambda _checked=False: self.strategy_fit.fit())
    listing_layout.addWidget(self.strategies)
    self.strategies_empty = EmptyTableState(self.strategies, ui_text('m2t.empty_strategy_reason'), self.new_strategy)
    self.strategies_empty.next.setText(ui_text('v2.new_strategy'))
    self.strategies_empty.next.setAccessibleName(ui_text('v2.new_strategy'))
    button_grid(
        self,
        research_layout,
        (
            ('v2.validate', 'validate_button', lambda: self._strategy_action(UiAction.VALIDATE)),
            ('v2.research', 'research_button', lambda: self._strategy_action(UiAction.RESEARCH)),
            ('v2.legacy_research', 'legacy_research_button', lambda: self.legacy_requested.emit('strategy')),
            ('unified.page.assistant', 'ai_assistant_button', lambda: self.strategy_controls.ask_ai()),
        ),
    )
    self.strategy_controls = StrategyControls(self, listing_layout, research_layout)
    listing_layout.addStretch()
    research_layout.addStretch()
    self.strategy_tabs.addTab(listing, ui_text('v2.strategies'))
    self.strategy_tabs.addTab(research, ui_text('v2.research'))
    from desktop_app.features.trading.auto_strategy_rows import SHOW_AI_STRATEGY, AutoStrategiesWidget

    self.auto_strategies = AutoStrategiesWidget(self)
    auto_tab = self.strategy_tabs.addTab(self.auto_strategies, ui_text('m3.overview_card'))
    self.strategy_tabs.setTabVisible(auto_tab, SHOW_AI_STRATEGY)
    layout.addWidget(self.strategy_tabs)
    chain = (self.new_strategy_button, self.research_model_create, *self.strategy_actions.tab_chain(), self.strategies)
    for first, second in zip(chain, chain[1:]):
        QWidget.setTabOrder(first, second)
