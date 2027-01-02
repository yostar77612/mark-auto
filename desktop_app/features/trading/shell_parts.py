"""Shared parts of the trading window (UX-2): status badge, conclusion bar, selected-row actions and feedback line.

Widgets only; they are told what to show and are styled by theme.py through object names and properties.
"""

from dataclasses import dataclass

from PySide6.QtCore import QEvent, QSize, Qt, Signal
from PySide6.QtGui import QPainter
from PySide6.QtWidgets import QFrame, QHBoxLayout, QLabel, QSizePolicy, QToolButton, QVBoxLayout, QWidget

from desktop_app.features.trading.flow_layout import FlowLayout
from desktop_app.features.trading.labels import state_label
from desktop_app.features.trading.widgets import button
from desktop_app.strings.catalog import ui_text
from quantlab.trading.application.contracts import UiAction, UiState
from quantlab.trading.domain.models import Environment

STOP_TITLES = {
    UiAction.STOP_NEW: 'ux2.unconfirmed.stop',
    UiAction.CANCEL_ENTRIES: 'ux2.unconfirmed.cancel_entries',
    UiAction.FLATTEN: 'ux2.unconfirmed.flatten',
}
_ENVIRONMENTS = {Environment.LOCAL: 'v2.local', Environment.BROKER_SIMULATION: 'v2.broker_sim', Environment.LIVE: 'v2.live'}
_TERMINAL_ORDER_STATES = frozenset(('FILLED', 'CANCELED', 'REJECTED'))


@dataclass(frozen=True)
class CloseEngineState:
    """Observed ownership and exposure of one engine evaluated on window close."""

    environment: Environment
    will_stop: bool
    engine_state: str
    positions: int | None
    open_orders: int | None
    reachable: bool = True
    verified: bool = True
    exited: bool = False
    displayed: bool = False
    identity: tuple[str, object | None] | None = None

    @property
    def counts(self) -> tuple[int | None, int | None]:
        return (self.positions, self.open_orders) if self.reachable and self.verified and not self.exited else (None, None)


def close_state_counts(state: UiState, *, reachable: bool = True) -> tuple[bool, int | None, int | None]:
    """Return (verified, positions, open_orders); unknown facts are always None, never 0."""
    if not reachable:
        return False, None, None
    verified = (
        bool(state.financial_facts_verified) and not state.reconciliation and (state.environment is Environment.LOCAL or bool(state.reconciliation_verified))
    )
    if not verified:
        return False, None, None
    positions = sum(1 for item in state.positions if item.quantity)
    open_orders = sum(1 for item in state.orders if item.state not in _TERMINAL_ORDER_STATES)
    return True, positions, open_orders


def _close_count_text(value: int | None) -> str:
    return ui_text('v2.close_count_unknown') if value is None else ui_text('v2.close_count_unit').format(value)


def _sum_optional(values) -> int | None:
    total = 0
    for value in values:
        if value is None:
            return None
        total += value
    return total


def _close_engine_row(environment: Environment, positions: int | None, orders: int | None) -> str:
    return ui_text('v2.close_engine_row').format(ui_text(_ENVIRONMENTS[environment]), _close_count_text(positions), _close_count_text(orders))


def _close_engine_totals(entries: list[CloseEngineState] | tuple[CloseEngineState, ...]) -> tuple[int | None, int | None]:
    return _sum_optional(item.counts[0] for item in entries), _sum_optional(item.counts[1] for item in entries)


def _owned_close_lines(owned: tuple[CloseEngineState, ...]) -> list[str]:
    grouped: dict[tuple[Environment, bool], list[CloseEngineState]] = {}
    for entry in owned:
        grouped.setdefault((entry.environment, entry.exited), []).append(entry)
    lines = []
    for (environment, exited), items in grouped.items():
        row = _close_engine_row(environment, *_close_engine_totals(items))
        lines.append(ui_text('v2.close_exited_row').format(row) if exited else row)
    if len(owned) > 1:
        positions, orders = _close_engine_totals(owned)
        lines.append(ui_text('v2.close_engine_total').format(_close_count_text(positions), _close_count_text(orders)))
    if any(not item.reachable and not item.exited for item in owned):
        lines.append(ui_text('v2.close_unreachable_note'))
    if any(item.reachable and not item.verified for item in owned):
        lines.append(ui_text('v2.close_unverified_note'))
    return lines


def _external_close_prompt(entry: CloseEngineState) -> tuple[str, bool]:
    env_label = ui_text(_ENVIRONMENTS[entry.environment])
    positions, orders = entry.counts
    if not entry.reachable:
        return ui_text('v2.close_unknown').format(env_label, state_label(entry.engine_state)), True
    if entry.engine_state == 'CLOSED':
        if positions is None or orders is None:
            return ui_text('v2.close_closed_unverified').format(env_label), True
        return ui_text('v2.close_already_stopped').format(state_label(entry.engine_state), positions), False
    if positions is None or orders is None:
        return ui_text('v2.close_unverified').format(env_label), True
    return (
        ui_text('v2.close_summary').format(env_label, state_label(entry.engine_state), _close_count_text(positions), _close_count_text(orders)),
        False,
    )


def _external_close_line(entry: CloseEngineState) -> str:
    if not entry.reachable:
        key = 'v2.close_external_unreachable'
    elif entry.engine_state == 'CLOSED':
        key = 'v2.close_external_closed'
    else:
        key = 'v2.close_external_running'
    return ui_text(key).format(_close_engine_row(entry.environment, *entry.counts))


def build_close_prompt(entries: tuple[CloseEngineState, ...], current_state: UiState, *, reachable: bool) -> tuple[str, bool]:
    """Build (dialog_text, is_warning) from actual close ownership across all engines."""
    owned = tuple(entry for entry in entries if entry.will_stop or entry.exited)
    external = next((entry for entry in entries if not entry.will_stop and not entry.exited), None)
    if external is None and not any(entry.displayed for entry in owned):
        verified, positions, orders = close_state_counts(current_state, reachable=reachable)
        external = CloseEngineState(current_state.environment, False, current_state.engine_state, positions, orders, reachable, verified)
    if not owned and external is not None:
        return _external_close_prompt(external)

    details = _owned_close_lines(owned)
    if external is not None:
        details.extend(('', _external_close_line(external)))
    if not any(item.will_stop for item in owned):
        return ui_text('v2.close_exited_warning').format('\n'.join(details)), True
    warning = any(value != 0 for item in owned for value in item.counts) or (external is not None and None in external.counts)
    key = 'v2.close_stop_warning' if warning else 'v2.close_stop_empty'
    return ui_text(key).format('\n'.join(details)), warning


def _restyle(widget: QWidget, name: str, value) -> None:
    if widget.property(name) != value:
        widget.setProperty(name, value)
        widget.style().unpolish(widget)
        widget.style().polish(widget)


def _sentence(name: str) -> QLabel:
    widget = QLabel()
    widget.setObjectName(name)
    widget.setTextFormat(Qt.TextFormat.PlainText)
    widget.setWordWrap(True)
    return widget


class WholeOrNothingLabel(QLabel):
    """A line that gives up its room when a bar is too narrow: it then shows its short form, or nothing, never a part.

    With `keep_short` the room of the short form is never given up. `text()` stays the whole line.
    """

    def __init__(self, text: str = '', *, keep_short: bool = False):
        super().__init__(text)
        self._short, self._keep_short = '', keep_short

    def set_short(self, text: str) -> None:
        if text != self._short:
            self._short = text
            self.updateGeometry()
            self.update()

    def _short_width(self) -> int:
        metrics = self.fontMetrics()
        return self.sizeHint().width() - metrics.horizontalAdvance(self.text()) + metrics.horizontalAdvance(self._short)

    def shown_text(self) -> str:
        if self.width() >= self.sizeHint().width():
            return self.text()
        return self._short if self._short and self.width() >= self._short_width() else ''

    def minimumSizeHint(self):
        kept = min(self._short_width(), self.sizeHint().width()) if self._keep_short and self._short else 0
        return QSize(kept, super().minimumSizeHint().height())

    def paintEvent(self, event):
        shown = self.shown_text()
        if shown == self.text():
            super().paintEvent(event)
        elif shown:
            painter = QPainter(self)
            self.drawFrame(painter)
            self.style().drawItemText(painter, self.contentsRect(), int(self.alignment()), self.palette(), self.isEnabled(), shown, self.foregroundRole())


class StatusBadge(QToolButton):
    """One short clickable fact of the top bar."""

    def __init__(self, name: str, on_click, parent=None):
        super().__init__(parent)
        self.setObjectName(name)
        self.setProperty('shellBadge', True)
        self.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextOnly)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setMaximumHeight(36)
        self.setMinimumHeight(32)
        self.clicked.connect(lambda: on_click())

    def show_status(self, text: str, accessible: str, tone: str = 'neutral') -> None:
        self.setText(text)
        self.setAccessibleName(accessible)
        _restyle(self, 'tone', tone)


class ConclusionBar(QFrame):
    """One sentence with its button, and the preparation of the day beside it whenever that applies as well.

    The sentence carries the meaning, the colour only repeats it.
    """

    requested = Signal(str)

    def __init__(self, name: str, parent=None):
        super().__init__(parent)
        self.setObjectName(name)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(14, 8, 14, 8)
        self.sentence = _sentence(name + '_sentence')
        layout.addWidget(self.sentence, 1)
        self.button = button('ux2.action.pending', name + '_action')
        self.button.clicked.connect(lambda: self.requested.emit(self.button.property('actionKey')))
        self.button.hide()
        layout.addWidget(self.button)
        self.prepare = button('ux2.action.prepare', name + '_prepare')
        self.prepare.clicked.connect(lambda: self.requested.emit('prepare'))
        self.prepare.hide()
        layout.addWidget(self.prepare)

    def kind(self) -> str:
        return self.property('conclusionKind')

    def show_conclusion(self, kind: str, text: str, action: str = '', caption: str = '', prepare: bool = False) -> None:
        self.sentence.setText(text)
        self.sentence.setAccessibleName(text)
        self.setAccessibleName(text)
        _restyle(self, 'conclusionKind', kind)
        self.button.setProperty('actionKey', action)
        if action:
            self.button.setText(caption)
            self.button.setAccessibleName(caption)
        self.button.setVisible(bool(action))
        self.prepare.setVisible(prepare and action != 'prepare')


class SelectionActionBar(QWidget):
    """The actions that need a selected row, above its table; hidden while nothing is selected."""

    def __init__(self, name: str, parent=None):
        super().__init__(parent)
        self.setObjectName(name)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        self.caption = _sentence(name + '_caption')
        layout.addWidget(self.caption)
        self._actions = FlowLayout()
        layout.addLayout(self._actions)
        self.reason = None
        self.hide()

    def add_action(self, control: QWidget) -> None:
        self._actions.addWidget(control)

    def add_below(self, control: QWidget) -> None:
        self.layout().addWidget(control)

    def show_reason(self, text: str) -> None:
        """Why some of the actions cannot run, in words under them."""
        if self.reason is None:
            self.reason = _sentence(self.objectName() + '_reason')
            self.add_below(self.reason)
        self.reason.setText(text)
        self.reason.setAccessibleName(text)
        self.reason.setVisible(bool(text))

    def show_selection(self, label: str) -> None:
        self.caption.setText(ui_text('ux2.selection.count').format(label) if label else '')
        self.setAccessibleName(self.caption.text())
        self.setVisible(bool(label))


@dataclass(frozen=True)
class StopTitle:
    """Names a stop, a cancel or a close by the facts that were on screen when it was pressed.

    `lot_id` tells two positions of one instrument apart and is never shown; `detail` is what the user knows them by,
    and `row` where it stood in the table. `crowded` says that the instrument alone did not name the position, and
    `twin` that not even the detail did.
    """

    action: UiAction
    environment: Environment
    account_ref: str
    lot_id: str = ''
    instrument_id: str = ''
    detail: str = ''
    row: int = 0
    crowded: bool = False
    twin: bool = False

    @property
    def key(self) -> tuple:
        return self.action, self.environment, self.account_ref, self.lot_id

    def alike(self, other: 'StopTitle') -> bool:
        """Two different things that would read the same without the detail."""
        return self.key != other.key and (*self.key[:3], self.instrument_id) == (*other.key[:3], other.instrument_id)

    def text(self, *, with_environment: bool, others: list['StopTitle']) -> str:
        """`others` are the names in sight; one that reads like this one calls for the detail, also when it came later."""
        rivals = [other for other in others if self.alike(other)]
        name = self.detail if self.detail and (self.crowded or rivals) else self.instrument_id
        if self.row and (self.twin or any(other.detail == self.detail for other in rivals)):
            name = ui_text('ux2.unconfirmed.row').format(name, self.row)
        account = self.account_ref
        if with_environment:
            account = ui_text('ux2.unconfirmed.environment').format(account, ui_text(_ENVIRONMENTS[self.environment]))
        return ui_text(STOP_TITLES[self.action]).format(account, name)


class FeedbackBar(QFrame):
    """The answer of the last command, on whichever page is open.

    It lies over `slot`, a strip one line high that the layout always keeps, instead of sitting in the layout itself:
    showing it moves nothing, and a longer message grows downwards over the page until it is closed.

    `owner` names what the line speaks of; every new line sets it. Whoever wants to update a line later, unasked, may
    do so only while the line is still its own, so a late outcome never replaces the answer of another command.

    `failures` holds what became of a stop, a cancel or a close that did not go through, by the key of its `StopTitle`.
    They stand above `text`, which is all that later lines replace, until they are closed or the same thing is sent again.
    """

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName('trading_feedback_bar')
        self.owner, self.text, self.failures = None, '', {}
        self.environment, self.positions = None, ()  # on screen: the environment, and the positions by the names they would have
        self.setAutoFillBackground(True)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(10, 2, 6, 2)
        self.message = _sentence('trading_feedback')
        layout.addWidget(self.message, 1)
        self.close_button = QToolButton()
        self.close_button.setObjectName('trading_feedback_close')
        self.close_button.setText('×')
        self.close_button.setAccessibleName(ui_text('ux2.feedback.close'))
        self.close_button.setToolTip(ui_text('ux2.feedback.close'))
        self.close_button.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.close_button.clicked.connect(self._close)
        layout.addWidget(self.close_button, 0, Qt.AlignmentFlag.AlignTop)
        self.slot = _Strip(self)
        self.hide()

    def line_height(self) -> int:
        margins = self.layout().contentsMargins()
        line = max(self.close_button.sizeHint().height(), self.message.fontMetrics().height())
        return line + margins.top() + margins.bottom() + 2 * self.frameWidth()

    def place(self) -> None:
        area = self.slot.geometry()
        self.setGeometry(area.x(), area.y(), area.width(), max(area.height(), self.heightForWidth(area.width())))
        self.raise_()

    def _close(self) -> None:
        self.failures.clear()
        self.show_message(self.text, self.owner)
        self.hide()

    def follow(self, environment: Environment, positions: tuple[StopTitle, ...]) -> None:
        if (environment, positions) != (self.environment, self.positions):
            self.environment, self.positions = environment, positions
            if self.failures:
                self.show_message(self.text, self.owner)

    def show_failure(self, title: StopTitle, text: str, owner=None) -> None:
        self.failures[title.key] = title, text
        self.show_message('', owner)

    def _failure_lines(self) -> list[str]:
        titles = [title for title, _ in self.failures.values()]
        elsewhere = any(title.environment is not self.environment for title in titles)
        others = [*titles, *self.positions]
        return [title.text(with_environment=elsewhere, others=others) + failure for title, failure in self.failures.values()]

    def show_message(self, text: str, owner=None) -> None:
        self.owner, self.text = owner, text
        # A failure stays while the account or the state of the engine changes, so it always says what failed and where.
        text = '\n'.join((*self._failure_lines(), *([text] if text else ())))
        self.message.setText(text)
        self.message.setAccessibleName(text)
        self.setVisible(bool(text))
        if text:
            self.place()

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() in (QEvent.Type.FontChange, QEvent.Type.StyleChange) and hasattr(self, 'slot'):
            self.slot.updateGeometry()


class _Strip(QWidget):
    """The room the layout keeps for the feedback line, whether or not there is one."""

    def __init__(self, bar: FeedbackBar):
        super().__init__()
        self.bar = bar
        self.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)

    def sizeHint(self):
        return QSize(0, self.bar.line_height())

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.bar.place()

    def moveEvent(self, event):
        super().moveEvent(event)
        self.bar.place()


class AlertBanner(QFrame):
    """Persistent in-window banner for triggered price alerts, physically separate from command feedback."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName('trading_alert_banner')
        self.setAutoFillBackground(True)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(10, 4, 6, 4)
        self.message = _sentence('trading_alert_message')
        layout.addWidget(self.message, 1)
        self.close_button = QToolButton()
        self.close_button.setObjectName('trading_alert_close')
        self.close_button.setText('×')
        self.close_button.setAccessibleName(ui_text('alert.banner_close'))
        self.close_button.setToolTip(ui_text('alert.banner_close'))
        self.close_button.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.close_button.clicked.connect(self.dismiss)
        layout.addWidget(self.close_button, 0, Qt.AlignmentFlag.AlignTop)
        self.hide()

    def show_alert(self, text: str) -> None:
        self.message.setText(text)
        self.message.setAccessibleName(text)
        self.setVisible(bool(text))

    def dismiss(self) -> None:
        self.message.clear()
        self.message.setAccessibleName('')
        self.hide()
