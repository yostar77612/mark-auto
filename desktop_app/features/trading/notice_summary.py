"""The daily summary on the overview (M12-B). Display only.

What needs the owner comes first. A value nobody observed reads as unknown, never as zero or as nothing.
"""

from collections import Counter
from datetime import date

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import QComboBox, QGroupBox, QHBoxLayout, QHeaderView, QLabel, QSizePolicy, QTableWidget, QVBoxLayout, QWidget

from desktop_app.features.trading.notice_feed import TAIPEI, action_text, moment, spans_text, subject_text, words
from desktop_app.features.trading.widgets import rows
from desktop_app.strings.catalog import ui_text
from quantlab.trading.application.notice_contracts import DailySummaryView

_MODEL_STRATEGIES = ('DS18', 'ES10', 'ES18')
_FAULTS_SHOWN = 8
_DIFFERENCES_SHOWN = 12
_COLUMNS = ('noticeui.col_strategy', 'noticeui.col_model', 'noticeui.col_shadow', 'noticeui.col_simulated')


def money_text(value) -> str:
    if value is None:
        return ui_text('watch.unknown')
    return ui_text('shadow.money_value').format(f'{value:+,.0f}' if round(value) else '0')


def strategy_name(strategy_id: str, names: dict[str, str]) -> str:
    if strategy_id in _MODEL_STRATEGIES:
        return strategy_id
    return names.get(strategy_id) or ui_text('noticeui.strategy_other')


def tomorrow_text(summary: DailySummaryView) -> str:
    actions = tuple(code for code in summary.tomorrow if code != 'NOTHING')
    if actions:
        return '\n'.join('• ' + action_text(code) for code in actions)
    # A summary made up on a later day lists nothing: that is not the same as nothing to do.
    same_day = summary.created_at.astimezone(TAIPEI).date() == summary.trade_date
    return ui_text('noticeui.tomorrow_none' if same_day else 'noticeui.tomorrow_unknown')


def _listed(lines: list[str], shown: int) -> list[str]:
    if len(lines) <= shown:
        return lines
    return [*lines[:shown], ui_text('noticeui.more').format(len(lines) - shown)]


def differences_text(summary: DailySummaryView, names: dict[str, str]) -> str:
    lines = []
    for (strategy_id, result), count in Counter(summary.differences).items():
        line = ui_text('noticeui.head').format(strategy_name(strategy_id, names), words('shadow.result_', result.lower(), 'watch.unknown'))
        lines.append(line + (f' ×{count}' if count > 1 else ''))
    lines = _listed(lines, _DIFFERENCES_SHOWN)
    if not summary.complete:
        lines.append(ui_text('noticeui.differences_unknown'))
    return '\n'.join(lines) if lines else ui_text('noticeui.no_differences')


def faults_text(summary: DailySummaryView, unsure: bool) -> str:
    lines = []
    for fault in summary.faults:
        what = words('notice.what.', fault.code)
        subject = subject_text(fault.code, fault.subject)
        if subject:
            what += ' ' + ui_text('noticeui.line_subject').format(subject)
        if fault.seconds is None:
            lasted = ui_text('noticeui.unresolved' if fault.unresolved else 'noticeui.not_ended')
        else:
            lasted = ui_text('noticeui.minutes').format(fault.seconds // 60) if fault.seconds >= 60 else ui_text('noticeui.under_minute')
            if fault.unresolved:
                lasted = ui_text('noticeui.head').format(lasted, ui_text('noticeui.unresolved'))
        lines.append(ui_text('noticeui.head').format(ui_text('noticeui.duration').format(moment(fault.started_at), lasted), what))
    lines = _listed(lines, _FAULTS_SHOWN)
    if unsure:
        lines.append(ui_text('noticeui.faults_unsure'))
    return '\n'.join(lines) if lines else ui_text('noticeui.no_faults')


def _paragraph(name: str, level: str = '') -> QLabel:
    widget = QLabel()
    widget.setObjectName(name)
    widget.setTextFormat(Qt.TextFormat.PlainText)
    widget.setWordWrap(True)
    widget.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse | Qt.TextInteractionFlag.TextSelectableByKeyboard)
    if level:
        widget.setProperty('noticeLevel', level)
    return widget


def _say(widget: QLabel, heading: str, body: str) -> None:
    text = ui_text(heading) + '\n' + body
    if widget.text() != text:
        widget.setText(text)
        widget.setAccessibleName(text)


class DailySummaryPanel(QGroupBox):
    date_chosen = Signal(object)  # a date, or None to follow the newest one again

    def __init__(self, parent=None):
        super().__init__(ui_text('noticeui.summary_title'), parent)
        self.setObjectName('overview_daily_summary')
        self.setAccessibleName(ui_text('noticeui.summary_title'))
        layout = QVBoxLayout(self)
        picker = QHBoxLayout()
        self.date_caption = QLabel(ui_text('noticeui.summary_date'))
        self.dates = QComboBox()
        self.dates.setObjectName('daily_summary_date')
        self.dates.setAccessibleName(ui_text('noticeui.summary_date'))
        self.dates.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToContents)
        self.date_caption.setBuddy(self.dates)
        picker.addWidget(self.date_caption)
        picker.addWidget(self.dates)
        picker.addStretch(1)
        layout.addLayout(picker)
        self.note = _paragraph('daily_summary_note', 'warning')
        layout.addWidget(self.note)
        self.body = QWidget()
        content = QVBoxLayout(self.body)
        content.setContentsMargins(0, 0, 0, 0)
        self.tomorrow = _paragraph('daily_summary_tomorrow')
        content.addWidget(self.tomorrow)
        self.table = self._table()
        content.addWidget(self.table)
        self.no_strategies = _paragraph('daily_summary_no_strategies', 'warning')
        self.no_strategies.setText(ui_text('noticeui.no_strategies'))
        content.addWidget(self.no_strategies)
        self.differences = _paragraph('daily_summary_differences')
        self.faults = _paragraph('daily_summary_faults')
        self.unobserved = _paragraph('daily_summary_unobserved')
        for widget in (self.differences, self.faults, self.unobserved):
            content.addWidget(widget)
        layout.addWidget(self.body)
        self.dates.currentIndexChanged.connect(self._chosen)
        self.hide()

    @staticmethod
    def _table() -> QTableWidget:
        table = QTableWidget(0, len(_COLUMNS))
        table.setObjectName('daily_summary_strategies')
        table.setAccessibleName(ui_text('noticeui.summary_title'))
        table.setHorizontalHeaderLabels([ui_text(key) for key in _COLUMNS])
        table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        table.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
        table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        table.setTabKeyNavigation(False)
        table.verticalHeader().setVisible(False)
        table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        table.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        table.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        return table

    def _chosen(self, index: int) -> None:
        if index >= 0:
            self.date_chosen.emit(None if index == 0 else self.dates.itemData(index))

    def _show_dates(self, dates: tuple[date, ...], shown: date | None) -> None:
        self.dates.blockSignals(True)
        if tuple(self.dates.itemData(index) for index in range(self.dates.count())) != dates:
            self.dates.clear()
            for day in dates:
                self.dates.addItem(day.strftime('%Y/%m/%d'), day)
        if shown in dates and dates.index(shown) != self.dates.currentIndex():
            self.dates.setCurrentIndex(dates.index(shown))
        self.dates.blockSignals(False)
        self.date_caption.setVisible(bool(dates))
        self.dates.setVisible(bool(dates))

    def show_summary(
        self,
        dates: tuple[date, ...],
        summary: DailySummaryView | None,
        *,
        shown: date | None,
        trouble: str,
        old: bool,
        loading: bool,
        preparing: bool,
        today: date,
        names: dict[str, str],
    ) -> None:
        """``shown``: the day the owner looks at, and ``summary`` is of no other. ``trouble``: why it cannot be read as
        complete; ``old``: what is shown was read before that. Only without trouble may it say that there is none."""
        self._show_dates(dates, shown)
        lines = []
        if trouble:
            doubt = 'noticeui.summary_stale' if old else 'noticeui.summary_doubt'
            lines.append(ui_text(doubt if summary is not None else 'noticeui.summary_failed'))
            lines.append(ui_text('noticeui.line_reason').format(trouble))
        elif loading:
            lines.append(ui_text('noticeui.summary_loading'))
        elif summary is None:
            lines.append(ui_text('noticeui.summary_preparing' if preparing else 'noticeui.summary_none'))
        if summary is not None and not summary.complete:
            lines.append(ui_text('noticeui.summary_incomplete'))
        note = '\n'.join(lines)
        if self.note.text() != note:
            self.note.setText(note)
            self.note.setAccessibleName(note)
        self.note.setVisible(bool(note))
        self.body.setVisible(summary is not None)
        if summary is not None:
            self._show_body(summary, bool(trouble), today, names)

    def _show_body(self, summary: DailySummaryView, unsure: bool, today: date, names: dict[str, str]) -> None:
        _say(self.tomorrow, 'noticeui.tomorrow' if summary.trade_date == today else 'noticeui.tomorrow_then', tomorrow_text(summary))
        values = tuple(
            (
                row.strategy_id,
                (
                    strategy_name(row.strategy_id, names),
                    money_text(row.model_net_pnl),
                    money_text(row.shadow_net_pnl),
                    money_text(row.simulated_net_pnl),
                ),
            )
            for row in summary.strategies
        )
        rows(self.table, values)
        for row in range(self.table.rowCount()):
            for column in range(1, len(_COLUMNS)):
                self.table.item(row, column).setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self.table.setVisible(bool(values))
        self.no_strategies.setVisible(not values)
        self.fit_table()
        _say(self.differences, 'noticeui.differences', differences_text(summary, names))
        _say(self.faults, 'noticeui.faults', faults_text(summary, unsure))
        gaps = spans_text(summary.unobserved) if summary.unobserved else ui_text('noticeui.unobserved_none')
        _say(self.unobserved, 'noticeui.unobserved_title', gaps)

    def fit_table(self) -> None:
        """Every strategy in sight: the page scrolls, not the table."""
        self.table.resizeRowsToContents()
        height = self.table.horizontalHeader().sizeHint().height() + 2 * self.table.frameWidth()
        height += sum(self.table.rowHeight(row) for row in range(self.table.rowCount()))
        if self.table.height() != height or self.table.maximumHeight() != height:
            self.table.setFixedHeight(height)
