"""Market page composition."""

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QLayout, QTabWidget, QVBoxLayout, QWidget

from desktop_app.features.trading.widgets import button, label, table
from desktop_app.features.trading.workspace_parts import button_grid, new_page
from desktop_app.strings.catalog import ui_text


def market_page(self) -> None:
    if self.market_watch is not None and self.market_watch.objectName() == 'market_terminal':
        content = QWidget()
        content.setObjectName('market_workspace')
        content.setAccessibleName(ui_text('terminal.title'))
        layout = QVBoxLayout(content)
        layout.setContentsMargins(0, 0, 0, 0)
        if self.sector_board is not None:
            self.market_tabs = QTabWidget()
            self.market_tabs.setObjectName('market_tabs')
            self.market_tabs.setAccessibleName(ui_text('terminal.title'))
            self.market_tabs.addTab(self.market_watch, ui_text('sector.tab_watch'))
            self.market_tabs.addTab(self.sector_board, ui_text('sector.tab_board'))
            layout.addWidget(self.market_tabs, 1)
        else:
            layout.addWidget(self.market_watch, 1)
        self.pages.addWidget(content)
        self.market_watch.research.shadow.settings_requested.connect(lambda: self.settings_tabs.open('connection'))
        # Retain the historical table/route API for the host's general renderer.
        self.market_refresh_button = button('v2.refresh_market', 'market_refresh_button')
        self.market_refresh_button.clicked.connect(self.refresh)
        self.market_archive = button('v2.markets', 'market_archive')
        self.market_archive.setCheckable(True)
        self.market_archive_content = QWidget(content)
        self.market_archive_content.hide()
        self.markets = table(('v2.instrument', 'v2.market', 'v2.unit', 'v2.price', 'v2.quote_time', 'v2.availability', 'v2.source'), 'markets')
        self.markets.setParent(self.market_archive_content)
        return
    layout = new_page(self, 'market')
    layout.setSizeConstraint(QLayout.SizeConstraint.SetMinimumSize)
    layout.addWidget(label('v2.market_data_hint'))
    self.market_refresh_button = button('v2.refresh_market', 'market_refresh_button')
    self.market_refresh_button.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
    self.market_refresh_button.setToolTip(ui_text('v2.refresh_market_hint'))
    self.market_refresh_button.clicked.connect(self.refresh)
    layout.addWidget(self.market_refresh_button)
    if self.market_watch is not None:
        layout.addWidget(self.market_watch, 1)
    self.market_archive = button('v2.markets', 'market_archive')
    self.market_archive.setCheckable(True)
    self.market_archive.setChecked(False)
    self.market_archive_content = QWidget()
    self.market_archive_content.setObjectName('market_archive_content')
    self.market_archive_content.setAccessibleName(ui_text('v2.markets'))
    archive = QVBoxLayout(self.market_archive_content)
    self.markets = table(('v2.instrument', 'v2.market', 'v2.unit', 'v2.price', 'v2.quote_time', 'v2.availability', 'v2.source'), 'markets')
    archive.addWidget(self.markets)
    button_grid(
        self,
        archive,
        (
            ('v2.legacy_import', 'legacy_import_button', lambda: self.legacy_requested.emit('data')),
            ('v2.legacy_market', 'legacy_market_button', lambda: self.legacy_requested.emit('market')),
        ),
    )
    self.market_archive_content.setVisible(False)
    self.market_archive.toggled.connect(self.market_archive_content.setVisible)
    layout.addWidget(self.market_archive)
    layout.addWidget(self.market_archive_content)
    layout.addStretch()
