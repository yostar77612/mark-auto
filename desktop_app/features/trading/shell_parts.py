"""Shared parts of the trading window (UX-2): status badge, conclusion bar, selected-row actions and feedback line.

Widgets only; they are told what to show and are styled by theme.py through object names and properties.
"""

from PySide6.QtCore import QSize, Qt, Signal
from PySide6.QtWidgets import QFrame, QHBoxLayout, QLabel, QToolButton, QVBoxLayout, QWidget

from desktop_app.features.trading.flow_layout import FlowLayout
from desktop_app.features.trading.widgets import button
from desktop_app.strings.catalog import ui_text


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
    """A line that gives up its room when a bar is too narrow, and is then left out instead of being cut off."""

    def minimumSizeHint(self):
        return QSize(0, super().minimumSizeHint().height())

    def paintEvent(self, event):
        if self.width() >= self.sizeHint().width():
            super().paintEvent(event)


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
    """One sentence and at most one button; the sentence carries the meaning, the colour only repeats it."""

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

    def kind(self) -> str:
        return self.property('conclusionKind')

    def show_conclusion(self, kind: str, text: str, action: str = '', caption: str = '') -> None:
        self.sentence.setText(text)
        self.sentence.setAccessibleName(text)
        self.setAccessibleName(text)
        _restyle(self, 'conclusionKind', kind)
        self.button.setProperty('actionKey', action)
        if action:
            self.button.setText(caption)
            self.button.setAccessibleName(caption)
        self.button.setVisible(bool(action))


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
        self.hide()

    def add_action(self, control: QWidget) -> None:
        self._actions.addWidget(control)

    def show_selection(self, label: str) -> None:
        self.caption.setText(ui_text('ux2.selection.count').format(label) if label else '')
        self.setAccessibleName(self.caption.text())
        self.setVisible(bool(label))


class FeedbackBar(QFrame):
    """The answer of the last command, on whichever page is open."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName('trading_feedback_bar')
        layout = QHBoxLayout(self)
        layout.setContentsMargins(10, 4, 6, 4)
        self.message = _sentence('trading_feedback')
        layout.addWidget(self.message, 1)
        close = QToolButton()
        close.setObjectName('trading_feedback_close')
        close.setText('×')
        close.setAccessibleName(ui_text('ux2.feedback.close'))
        close.setToolTip(ui_text('ux2.feedback.close'))
        close.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        close.clicked.connect(self.hide)
        layout.addWidget(close)
        self.hide()

    def show_message(self, text: str) -> None:
        self.message.setText(text)
        self.message.setAccessibleName(text)
        self.setVisible(bool(text))
