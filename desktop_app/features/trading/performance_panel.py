"""The curves of the performance page: period, source and strategy, the chart and its figures in words. Read only.

The records are asked for when the page opens and when a choice changes, never by the clock of the window.
"""

from datetime import date, datetime, time
import logging
from zoneinfo import ZoneInfo

from PySide6.QtCore import QSignalBlocker, QSize, Qt, QTimer
from PySide6.QtGui import QPainter
from PySide6.QtWidgets import QButtonGroup, QComboBox, QHBoxLayout, QLabel, QPushButton, QVBoxLayout, QWidget

from desktop_app.features.trading.flow_layout import FlowLayout
from desktop_app.features.trading.market_watch import PendingRequests, _Result, start_request
from desktop_app.features.trading.page_help import HelpText
from desktop_app.features.trading.performance_chart import PerformanceChart, money
from desktop_app.features.trading.performance_names import StrategyNames
from desktop_app.features.trading.performance_series import PERIODS, Curves, Line, build_curves
from desktop_app.features.trading.widgets import button
from desktop_app.strings.catalog import ui_text
from quantlab.trading.application.notice_contracts import SOURCES, NoticeQuery
from quantlab.trading.domain.models import Environment

logger = logging.getLogger(__name__)
_TAIPEI = ZoneInfo('Asia/Taipei')
_TIMEOUT_MS = 15_000  # the connection itself gives up after ten seconds
DAY_CLOSE = time(13, 45)  # of the futures day session, the later one; a test compares it with the engine's
CLOSE_DUE = time(
    14, 30
)  # when the engine writes the summary even if the minutes are incomplete; closing points may still arrive later (compared with SUMMARY_AT)
_STATES = ('WAITING', 'UNSAVED', 'STOPPED', 'OFFLINE')
_ANSWERING = ('RECORDING', 'UNSAVED', 'STOPPED')  # their records are what there is; of the others nothing is known


def _date(day) -> str:
    return day.strftime('%Y/%m/%d')


def _sentence(name: str) -> QLabel:
    """No accessible name of its own: a screen reader reads what the label says."""
    widget = QLabel()
    widget.setObjectName(name)
    widget.setTextFormat(Qt.TextFormat.PlainText)
    widget.setWordWrap(True)
    widget.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
    return widget


class _Choice(QComboBox):
    """The wheel scrolls the page unless the list has the focus, which it does not get from the wheel."""

    def __init__(self):
        super().__init__()
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)

    def wheelEvent(self, event):
        if self.hasFocus():
            super().wheelEvent(event)
        else:
            event.ignore()


class _Swatch(QWidget):
    """The colour and dash of one line, beside its words."""

    def __init__(self, chart: PerformanceChart):
        super().__init__()
        self.chart, self.line = chart, None
        self.setFixedSize(QSize(34, 14))

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setPen(self.chart.pen(self.line))
        painter.drawLine(2, self.height() // 2, self.width() - 2, self.height() // 2)


class _LegendRow(QWidget):
    def __init__(self, chart: PerformanceChart):
        super().__init__()
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        self.swatch, self.words = _Swatch(chart), _sentence('performance_line')
        layout.addWidget(self.swatch)
        layout.addWidget(self.words, 1)

    def show_line(self, line: Line, text: str, tooltip: str) -> None:
        self.swatch.line = line
        self.swatch.update()
        self.words.setText(text)
        self.words.setToolTip(tooltip)


class PerformancePanel(QWidget):
    def __init__(self, facade, trading_days=(), filtered=None, parent=None):
        super().__init__(parent)
        self.facade, self.trading_days = facade, tuple(trading_days or ())
        self.filtered = filtered  # told when the strategy filter changes
        self.board = None  # the last answer
        self._read_at = None
        self._problem = ''  # why the newest query gave nothing
        self.names = StrategyNames()
        self._local_day: date | None = None
        self._known: tuple[str, ...] = ()  # strategies of the table
        self._scope = None
        self._source_chosen = False
        self._serial, self._inflight, self._again = 0, False, False
        self._requests = PendingRequests()
        self.destroyed.connect(self._requests.cancel)
        self.now = lambda: datetime.now(_TAIPEI)
        self.limit = QTimer(self)
        self.limit.setSingleShot(True)
        self.limit.setInterval(_TIMEOUT_MS)
        self.limit.timeout.connect(self._timed_out)
        self.setObjectName('performance_panel')
        self._build()
        self._render()

    # ---- Composition.

    def _build(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)
        controls = FlowLayout()
        controls.addWidget(self._period_buttons())
        self.source = self._choice(controls, 'source', self._source_picked)
        for source in SOURCES:
            self.source.addItem(ui_text('ux2.performance.source_' + source.lower()), source)
        self.strategy = self._choice(controls, 'strategy', self._strategy_picked)
        self.strategy.addItem(ui_text('ux2.performance.strategy_all'), '')
        self.reload = button('ux2.performance.reload', 'performance_reload')
        self.reload.setToolTip(ui_text('ux2.performance.reload_hint'))
        self.reload.clicked.connect(lambda: self.refresh())
        controls.addWidget(self.reload)
        layout.addLayout(controls)
        notes = QHBoxLayout()
        self.source_note = _sentence('performance_source_note')
        notes.addWidget(self.source_note, 1)
        self.reading = _sentence('performance_reading')  # beside a line that is always there, so that it moves nothing
        self.reading.setWordWrap(False)
        notes.addWidget(self.reading, 0, Qt.AlignmentFlag.AlignTop)
        layout.addLayout(notes)
        self.status = _sentence('performance_status')
        layout.addWidget(self.status)
        self.chart = PerformanceChart()
        self.chart.describe = self._day_text
        layout.addWidget(self.chart)
        self.legend = QVBoxLayout()
        self.legend.setSpacing(2)
        self.legend_rows: list[_LegendRow] = []
        layout.addLayout(self.legend)
        self.range = _sentence('performance_range')
        layout.addWidget(self.range)
        layout.addWidget(HelpText(ui_text('ux2.performance.curve_short'), ui_text('ux2.performance.curve_help'), 'performance_curve'))

    def _period_buttons(self) -> QWidget:
        box = QWidget()
        box.setAccessibleName(ui_text('ux2.performance.period'))
        layout = QHBoxLayout(box)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(2)
        self.period = 'all'
        self.periods = QButtonGroup(self)
        self.period_buttons: dict[str, QPushButton] = {}
        for period in PERIODS:
            choice = button('ux2.performance.period_' + period, 'performance_period_' + period)
            choice.setCheckable(True)
            choice.setChecked(period == self.period)
            choice.setProperty('periodChoice', True)
            choice.clicked.connect(lambda _checked=False, period=period: self._period_picked(period))
            self.periods.addButton(choice)
            self.period_buttons[period] = choice
            layout.addWidget(choice)
        return box

    def _choice(self, controls: FlowLayout, name: str, picked) -> QComboBox:
        box, combo, caption = QWidget(), _Choice(), QLabel(ui_text('ux2.performance.' + name))
        layout = QHBoxLayout(box)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(caption)
        layout.addWidget(combo)
        caption.setBuddy(combo)
        combo.setObjectName('performance_' + name)
        combo.setAccessibleName(caption.text())
        combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToContents)
        combo.setMaximumWidth(300)
        combo.setMinimumHeight(36)
        combo.activated.connect(lambda _index: picked())
        controls.addWidget(box)
        return combo

    # ---- Choices. What is known is redrawn at once, then asked for again.

    def _period_picked(self, period: str) -> None:
        self.period = period
        self._render()
        self.refresh()

    def _source_picked(self) -> None:
        self._source_chosen = True
        self._render()
        self.refresh()

    def _strategy_picked(self) -> None:
        self._render()
        if self.filtered is not None:
            self.filtered()
        self.refresh()

    def strategy_id(self) -> str:
        """'' for every strategy."""
        return self.strategy.currentData()

    def render_state(self, state) -> None:
        """Names and strategies of the engine; nothing here asks for records unless another account is shown."""
        known = tuple(dict.fromkeys(row.strategy_id for row in state.performance))
        names = StrategyNames(state.strategies, known)
        scope = state.context_epoch, state.context_id, state.environment
        local_day = date.fromisoformat(state.trading_day) if state.environment is Environment.LOCAL and state.trading_day else None
        if (names, known, scope, local_day) == (self.names, self._known, self._scope, self._local_day):
            return
        moved = self._scope is not None and scope != self._scope
        self.names, self._known, self._scope, self._local_day = names, known, scope, local_day
        if moved:
            self._abandon()
            self.board, self._problem, self._source_chosen = None, '', False
        self._render()
        if moved and self.isVisible():
            self.refresh()

    # ---- Requests.

    def showEvent(self, event) -> None:
        super().showEvent(event)
        if not event.spontaneous():  # the page was opened, not the window restored
            self.refresh()

    def refresh(self) -> None:
        if self._inflight:
            self._again = True
            return
        self._inflight = True
        self._serial += 1
        serial = self._serial

        def completed(value, error):
            self._requests.discard(result)
            if serial == self._serial:  # an answer that was given up on, or of another account, is dropped
                self.limit.stop()
                self._answered(value, error)

        result = _Result(completed)
        self._requests.add(result)
        self.limit.start()
        start_request(lambda: self.facade.notices(NoticeQuery('CLOSES')), result)
        if self.board is None:
            self._problem = ''
            self._render()
        self._render_reading()

    def _abandon(self) -> None:
        self.limit.stop()
        self._serial += 1
        self._inflight = self._again = False

    def _timed_out(self) -> None:
        self._abandon()
        self._problem = 'timeout'
        self._render()

    def _answered(self, board, error) -> None:
        self._inflight = False
        if error is None:
            self.board, self._read_at, self._problem = board, self.now(), ''
        else:
            logger.warning('the recorded closes could not be read (%s)', type(error).__name__)
            self._problem = 'failed'
        self._render()
        if self._again:
            self._again = False
            self.refresh()

    # ---- Rendering.

    def _render(self) -> None:
        closes = self.board.closes if self.board is not None else ()
        self._render_choices(closes)
        source = self.source.currentData()
        now = self.now()
        stopped = self.board is not None and self.board.state == 'STOPPED'
        self.curves = build_curves(
            closes,
            source,
            self.strategy_id(),
            self.period,
            now.date(),
            self.trading_days,
            today_closed=now.time() >= CLOSE_DUE,
            today_pending=not stopped and DAY_CLOSE <= now.time() < CLOSE_DUE,
            local_day=self._local_day,
        )
        self._render_reading()
        self.source_note.setText(ui_text('ux2.performance.note_' + source.lower()))
        self.status.setText(self._status_text())
        self.status.setVisible(bool(self.status.text()))
        message = self._message(any(row.source == source for row in closes))
        self.chart.show_curves(self.curves, message)
        self._render_legend()
        self.range.setText('' if message else self._range_text(self.curves))
        self.range.setVisible(bool(self.range.text()))

    def _render_reading(self) -> None:
        read_at = self._read_at.strftime('%m/%d %H:%M') if self.board is not None else ''
        if self._inflight:
            text = ui_text('ux2.performance.reading_kept').format(read_at) if read_at else ui_text('ux2.performance.reading')
        else:
            text = ui_text('ux2.performance.read_at').format(read_at) if read_at else ''
        self.reading.setText(text)

    def _render_choices(self, closes) -> None:
        recorded = {row.source for row in closes}
        if not self._source_chosen:
            usual = 'LOCAL' if self._scope is not None and self._scope[2] is Environment.LOCAL else 'BROKER_SIMULATION'
            preferred = next((source for source in (usual, *SOURCES) if source in recorded), usual)
            self.source.setCurrentIndex(self.source.findData(preferred))
        for index, source in enumerate(SOURCES):
            caption = ui_text('ux2.performance.source_' + source.lower())
            if self.board is not None and self.board.state in _ANSWERING and source not in recorded:
                caption = ui_text('ux2.performance.source_empty').format(caption)
            if self.source.itemText(index) != caption:
                self.source.setItemText(index, caption)
        self._render_strategies(closes)
        self.strategy.setToolTip(self.strategy.currentText() if self.strategy_id() else '')  # the closed list may cut a long name

    def _render_strategies(self, closes) -> None:
        items = [('', ui_text('ux2.performance.strategy_all'))]
        items += sorted(((key, self.names.strategy(key)) for key in {*self._known, *(row.strategy_id for row in closes)}), key=lambda item: (item[1], item[0]))
        if items != [(self.strategy.itemData(index), self.strategy.itemText(index)) for index in range(self.strategy.count())]:
            chosen = self.strategy_id()
            with QSignalBlocker(self.strategy):
                self.strategy.clear()
                for key, caption in items:
                    self.strategy.addItem(caption, key)
                    self.strategy.setItemData(self.strategy.count() - 1, caption, Qt.ItemDataRole.ToolTipRole)
                self.strategy.setCurrentIndex(max(self.strategy.findData(chosen), 0))
            if self.strategy_id() != chosen and self.filtered is not None:
                self.filtered()

    def _title(self, line: Line) -> str:
        return self.names.title(line.strategy_id, line.version)

    def _status_text(self) -> str:
        if self._problem:
            text = ui_text('ux2.performance.' + self._problem)
            return ui_text('ux2.performance.kept').format(text, self._read_at.strftime('%m/%d %H:%M')) if self.board is not None else text
        if self.board is None or self.board.state == 'RECORDING':
            return ''
        if self.board.state not in _STATES:
            logger.warning('unknown state of the recorded closes: %s', self.board.state)
            return ui_text('ux2.performance.state_unknown')
        return ui_text('ux2.performance.state_' + self.board.state.lower())

    def _message(self, recorded: bool) -> str:
        """Why no line can be drawn; '' when one can. Nothing known is never shown as nothing recorded."""
        if self.board is None:
            return ui_text('ux2.performance.unknown' if self._problem else 'ux2.performance.loading')
        lines = self.curves.lines
        if not lines:
            if recorded:
                return ui_text('ux2.performance.strategy_absent')
            return ui_text('ux2.performance.accumulating').format(0) if self.board.state in _ANSWERING else ui_text('ux2.performance.unknown')
        if max(len(line.points) for line in lines) >= 2:
            return ''
        if max(line.recorded for line in lines) < 2:
            return ui_text('ux2.performance.accumulating').format(1)
        return ui_text('ux2.performance.period_short').format(max(len(line.points) for line in lines))

    def _render_legend(self) -> None:
        lines = self.curves.lines
        while len(self.legend_rows) < len(lines):
            self.legend_rows.append(_LegendRow(self.chart))
            self.legend.addWidget(self.legend_rows[-1])
        for index, row in enumerate(self.legend_rows):
            if index < len(lines):
                line = lines[index]
                row.show_line(line, self._line_text(line), f'{line.strategy_id} · {line.version}')
            row.setVisible(index < len(lines))

    def _line_text(self, line: Line) -> str:
        late = ui_text('ux2.performance.line_late').format(len(line.after)) if line.after else ''
        pending = ui_text('ux2.performance.line_pending') if line.pending_today else ''
        tail = late + pending
        if not line.points:
            return ui_text('ux2.performance.line_outside').format(self._title(line)) + tail
        last = line.points[-1]
        words = self._title(line), _date(last.day), money(last.equity)
        if line.recorded < 2:
            return ui_text('ux2.performance.line_accumulating').format(*words, line.recorded) + tail
        # Without a gap between the closes but with days after them, 'none missing' would be untrue.
        gaps = ui_text('ux2.performance.line_gaps').format(len(line.missing)) if line.missing or not late else ''
        return ui_text('ux2.performance.line').format(*words, f'{line.max_drawdown:,.0f}', len(line.points)) + gaps + tail

    @staticmethod
    def _range_text(curves: Curves) -> str:
        parts = [ui_text('ux2.performance.range').format(_date(curves.slots[0]), _date(curves.slots[-1]), len(curves.slots))]
        if any(day in curves.slots for line in curves.lines for day in (*line.missing, *line.after)):
            parts.append(ui_text('ux2.performance.gap_note'))
        if not curves.verified:
            parts.append(ui_text('ux2.performance.no_calendar'))
        if curves.hidden:
            parts.append(ui_text('ux2.performance.hidden').format(curves.hidden))
        return ''.join(parts)

    def _day_text(self, day) -> str:
        rows = [_date(day)]
        for line in self.curves.lines:
            point = next((point for point in line.points if point.day == day), None)
            if point is not None:
                rows.append(ui_text('ux2.performance.day_value').format(self._title(line), money(point.equity), f'{point.drawdown:,.0f}'))
            elif day in line.missing:
                rows.append(ui_text('ux2.performance.day_missing').format(self._title(line)))
            elif day in line.after:
                rows.append(ui_text('ux2.performance.day_late').format(self._title(line)))
            elif line.pending_today and day == self.now().date():
                rows.append(ui_text('ux2.performance.day_pending').format(self._title(line)))
        return '\n'.join(rows)
