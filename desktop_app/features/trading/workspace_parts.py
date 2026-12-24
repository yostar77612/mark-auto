"""Pieces every workspace page is built from."""

from PySide6.QtWidgets import QGridLayout, QHBoxLayout, QScrollArea, QVBoxLayout, QWidget

from desktop_app.features.trading.widgets import button, label


PAGE_KEYS = {
    'overview': 'v2.overview',
    'strategy': 'v2.strategy',
    'market': 'v2.market',
    'trading': 'v2.trading',
    'performance': 'v2.performance',
    'settings': 'v2.settings',
}


def new_page(self, name: str) -> QVBoxLayout:
    scroll = QScrollArea()
    scroll.setWidgetResizable(True)
    scroll.setObjectName(name + '_scroll')
    content = QWidget()
    content.setMinimumWidth(330)
    layout = QVBoxLayout(content)
    layout.setSpacing(12)
    title = label(PAGE_KEYS[name])
    title.setProperty('workspaceTitle', True)
    header = QHBoxLayout()
    header.addWidget(title)
    header.addStretch(1)
    if not hasattr(self, 'page_headers'):
        self.page_headers = {}
    self.page_headers[name] = header
    layout.addLayout(header)
    scroll.setWidget(content)
    self.pages.addWidget(scroll)
    return layout


def button_grid(self, layout, definitions: tuple[tuple[str, str, object], ...]) -> None:
    grid = QGridLayout()
    for index, (key, name, callback) in enumerate(definitions):
        widget = button(key, name)
        widget.clicked.connect(callback)
        grid.addWidget(widget, index // 2, index % 2)
        setattr(self, name, widget)
    layout.addLayout(grid)
