"""The strategy list's row actions, and the column widths that give the name the room left over."""

from PySide6.QtCore import QEvent, QObject
from PySide6.QtWidgets import QHeaderView, QWidget

from desktop_app.features.trading.flow_layout import FlowLayout
from desktop_app.features.trading.shell_parts import SelectionActionBar
from desktop_app.features.trading.widgets import button
from desktop_app.strings.catalog import ui_text

# Every state the engine gives a listed strategy. Anything else is unknown and must not be offered for activation.
KNOWN_STATES = ('DRAFT', 'RULE_VALID', 'RESEARCHED', 'ACTIVE', 'DISABLED', 'RETIRED')
# Not running, yet the opening checks still want a quote for them: activation stays in front, disabling is under "more".
DISABLE_UNDER_MORE = ('DRAFT', 'RULE_VALID', 'RESEARCHED')
_PRIMARY = ('deploy_button', 'disable_strategy_button', 'go_strategy_research')
_MORE = ('more_disable_strategy_button', 'version_button', 'clone_strategy_button', 'strategy_step', 'delete_strategy_button')


class StrategyActions(SelectionActionBar):
    """Above the table, for the selected strategy: activate or disable, research, and the rest under "more"."""

    def __init__(self, buttons: dict):
        super().__init__('strategy_actions')
        self.buttons = buttons
        self.selected = ''
        for name in _PRIMARY:
            self.add_action(buttons[name])
        self.more = button('ux2.strategy.more', 'strategy_more')
        self.more.setCheckable(True)
        self.add_action(self.more)
        self.more_row = QWidget()
        self.more_row.setObjectName('strategy_more_actions')
        more_layout = FlowLayout(self.more_row)
        more_layout.setContentsMargins(0, 0, 0, 0)
        for name in _MORE:
            more_layout.addWidget(buttons[name])
        self.add_below(self.more_row)
        self.more_row.hide()
        self.more.toggled.connect(self._unfold)

    def tab_chain(self) -> tuple[QWidget, ...]:
        """The controls in the order they are read."""
        return (*(self.buttons[name] for name in _PRIMARY), self.more, *(self.buttons[name] for name in _MORE))

    def _unfold(self, shown: bool) -> None:
        caption = ui_text('ux2.strategy.less' if shown else 'ux2.strategy.more')
        self.more.setText(caption)
        self.more.setAccessibleName(caption)
        self.more_row.setVisible(shown)
        self._show_reasons()

    def show_strategy(self, identity: str, caption: str, *, disable: bool, under_more: bool, reasons: tuple, more_reasons: tuple) -> None:
        """`reasons` explain the controls in view; `more_reasons` the ones under "more"."""
        if identity != self.selected:
            self.selected = identity
            self.more.setChecked(False)
        self.buttons['deploy_button'].setVisible(not disable)
        self.buttons['disable_strategy_button'].setVisible(disable)
        self.buttons['more_disable_strategy_button'].setVisible(under_more)
        self._reasons = reasons, more_reasons
        self._show_reasons()
        self.show_selection(caption)

    def _show_reasons(self) -> None:
        reasons, more_reasons = getattr(self, '_reasons', ((), ()))
        self.show_reason('\n'.join(reasons + (more_reasons if self.more.isChecked() else ())))


def _cap_widest(wanted: list[int], room: int) -> list[int]:
    """Fit the widths into `room` by cutting the widest columns to a common width; the narrow ones stay whole."""
    left, count = room, len(wanted)
    for value in sorted(wanted):
        if value * count > left:
            return [min(width, left // count) for width in wanted]
        left, count = left - value, count - 1
    return wanted


class NameColumnFirst(QObject):
    """Every other column takes what its contents need and the name the rest, never with a sideways scroll bar."""

    NAME_MINIMUM = 180

    def __init__(self, table):
        super().__init__(table)
        self.table = table
        header = table.horizontalHeader()
        header.setStretchLastSection(False)
        header.setSectionResizeMode(QHeaderView.ResizeMode.Fixed)
        header.setMinimumSectionSize(40)
        for column in range(table.columnCount()):
            item = table.horizontalHeaderItem(column)
            item.setToolTip(item.text())
        table.viewport().installEventFilter(self)

    def eventFilter(self, watched, event) -> bool:
        if event.type() in (QEvent.Type.Resize, QEvent.Type.Show):
            self.fit()
        return False

    def fit(self) -> None:
        table, header = self.table, self.table.horizontalHeader()
        others = [column for column in range(1, table.columnCount()) if not table.isColumnHidden(column)]
        wanted = [max(header.sectionSizeHint(column), table.sizeHintForColumn(column) + 8) for column in others]
        width = table.viewport().width()
        name = min(self.NAME_MINIMUM, width // 3)  # a very narrow window leaves the others some room too
        wanted = _cap_widest(wanted, width - name)
        for column, value in zip(others, wanted):
            header.resizeSection(column, value)
        header.resizeSection(0, max(name, width - sum(wanted)))
