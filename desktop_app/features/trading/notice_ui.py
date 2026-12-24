"""The notices on the desktop (M12-B): reading them off the screen thread, the list, the top bar badge and Windows.

Read only. Everything here asks ``facade.notices``; what a notice says to do is words, or the opening of a page.
"""

from collections import deque
from datetime import datetime, timezone
import logging
from time import monotonic

from PySide6.QtCore import QPoint, Qt, QTimer
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QDialog,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QListView,
    QSizePolicy,
    QStyle,
    QSystemTrayIcon,
    QVBoxLayout,
    QWidget,
)

from desktop_app.features.trading.market_watch import PendingRequests, _Result, start_request
from desktop_app.features.trading.notice_feed import (
    ACTION_PAGES,
    TAIPEI,
    EngineWatch,
    Toast,
    ToastRules,
    active_counts,
    entry_text,
    moment,
    ordered,
    spans_text,
    words,
)
from desktop_app.features.trading.shell_parts import StatusBadge
from desktop_app.features.trading.widgets import button, fit_available_screen
from desktop_app.strings.catalog import ui_text
from quantlab.trading.application.contracts import UiAction
from quantlab.trading.application.notice_contracts import NoticeQuery, NoticeView

logger = logging.getLogger(__name__)
CURRENT_SECONDS = 3.0
SUMMARY_SECONDS = 30.0
HISTORY_SECONDS = 30.0
TOAST_GAP_SECONDS = 5.0  # Windows shows one at a time
_OFF = 'off'  # the saved preference is a list, as every value of the presentation preferences
_CHANGES_ENGINE = (UiAction.SWITCH_CONTEXT, UiAction.ADD_CONTEXT, UiAction.SHUTDOWN_ENGINE)


class WindowsToaster:
    """Windows notifications through the system tray of Qt. The tray icon appears with the first one."""

    def __init__(self, window, clicked):
        self.window, self.clicked, self.tray = window, clicked, None

    def send(self, toast: Toast) -> bool:
        if not (QSystemTrayIcon.isSystemTrayAvailable() and QSystemTrayIcon.supportsMessages()):
            return False
        if self.tray is None:
            icon = self.window.windowIcon()
            if icon.isNull():  # without an icon Windows shows nothing
                icon = self.window.style().standardIcon(QStyle.StandardPixmap.SP_ComputerIcon)
            self.tray = QSystemTrayIcon(icon, self.window)
            self.tray.setToolTip('MarkAuto')
            self.tray.messageClicked.connect(lambda: self.clicked())
            self.tray.activated.connect(lambda _reason: self.clicked())
            self.tray.show()
        if not self.tray.isVisible():
            return False
        kind = QSystemTrayIcon.MessageIcon.Critical if toast.urgent else QSystemTrayIcon.MessageIcon.Warning
        self.tray.showMessage(toast.title, toast.body, kind, 10_000)
        return True

    def close(self) -> None:
        if self.tray is not None:
            self.tray.hide()


def _text_line(name: str) -> QLabel:
    widget = QLabel()
    widget.setObjectName(name)
    widget.setTextFormat(Qt.TextFormat.PlainText)
    widget.setWordWrap(True)
    widget.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse | Qt.TextInteractionFlag.TextSelectableByKeyboard)
    return widget


def _say(widget: QLabel, text: str) -> None:
    if widget.text() != text:
        widget.setText(text)
        widget.setAccessibleName(text)
    widget.setVisible(bool(text))


class NoticeList(QListWidget):
    """The notices, rewritten in place: the selection, the place in the list and the focus stay."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName('notice_list')
        self.setAccessibleName(ui_text('noticeui.list'))
        self.setWordWrap(True)
        self.setTextElideMode(Qt.TextElideMode.ElideNone)
        self.setResizeMode(QListView.ResizeMode.Adjust)
        self.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)

    def _identities(self) -> list[str]:
        return [self.item(row).data(Qt.ItemDataRole.UserRole) for row in range(self.count())]

    def chosen(self) -> str:
        items = self.selectedItems()
        return items[0].data(Qt.ItemDataRole.UserRole) if items else ''

    def show_notices(self, notices: tuple[NoticeView, ...]) -> None:
        identities = [row.notice_id for row in notices]
        if identities == self._identities():
            for index, notice in enumerate(notices):
                text = entry_text(notice)
                if self.item(index).text() != text:
                    self._write(self.item(index), text)
            return
        chosen, position = self.chosen(), self.verticalScrollBar().value()
        top = self.itemAt(QPoint(4, 4))
        anchor = (top.data(Qt.ItemDataRole.UserRole), self.visualItemRect(top).top()) if top is not None and position else None
        self.blockSignals(True)
        self.clear()
        for notice in notices:
            item = QListWidgetItem()
            item.setData(Qt.ItemDataRole.UserRole, notice.notice_id)
            self._write(item, entry_text(notice))
            self.addItem(item)
        if chosen in identities:
            self.setCurrentRow(identities.index(chosen))
        self.doItemsLayout()
        if anchor is not None and anchor[0] in identities:  # what was at the top stays there
            self.scrollToItem(self.item(identities.index(anchor[0])), QAbstractItemView.ScrollHint.PositionAtTop)
            self.verticalScrollBar().setValue(self.verticalScrollBar().value() - anchor[1])
        else:
            self.verticalScrollBar().setValue(position)
        self.blockSignals(False)
        self.itemSelectionChanged.emit()

    @staticmethod
    def _write(item: QListWidgetItem, text: str) -> None:
        item.setText(text)
        item.setData(Qt.ItemDataRole.AccessibleTextRole, text)


class NoticeDialog(QDialog):
    def __init__(self, window):
        super().__init__(window)
        self.setObjectName('notice_dialog')
        self.setWindowTitle(ui_text('notice.title'))
        self.resize(760, 560)
        layout = QVBoxLayout(self)
        self.state = _text_line('notice_state')
        self.problems = _text_line('notice_problems')
        self.history = QCheckBox(ui_text('noticeui.history'))
        self.history.setObjectName('notice_history')
        self.history.setAccessibleName(ui_text('noticeui.history'))
        self.list = NoticeList()
        self.empty = _text_line('notice_empty')
        for widget in (self.state, self.problems, self.history, self.list, self.empty):
            layout.addWidget(widget, 1 if widget is self.list else 0)
        self.empty.setAlignment(Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignLeft)
        self.empty.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Expanding)  # takes the room of the hidden list
        row = QHBoxLayout()
        self.open_page = button('noticeui.open_page', 'notice_open_page')
        self.close_button = button('noticeui.close', 'notice_close')
        self.close_button.clicked.connect(self.close)
        row.addWidget(self.open_page)
        row.addStretch(1)
        row.addWidget(self.close_button)
        layout.addLayout(row)
        for first, second in zip((self.history, self.list, self.open_page), (self.list, self.open_page, self.close_button)):
            QWidget.setTabOrder(first, second)

    def mark_state(self, doubtful: bool) -> None:
        if self.state.property('doubtful') != doubtful:
            self.state.setProperty('doubtful', doubtful)
            self.state.style().unpolish(self.state)
            self.state.style().polish(self.state)


class NoticeDesk:
    """One per window. A timer asks the engine; the window may be minimized, the notices still go out."""

    def __init__(self, window, *, windows_notices=None, save_windows_notices=None, clock=monotonic, now=lambda: datetime.now(timezone.utc)):
        self.window, self.clock, self.now = window, clock, now
        self.supported = callable(getattr(window.facade, 'notices', None))
        self.windows_enabled = _OFF not in (windows_notices or ())
        self._save = save_windows_notices
        self.send_failed = False
        self.watch = EngineWatch()
        self.rules = ToastRules(now())
        self.toaster = WindowsToaster(window, self.open)
        self._queue: deque[Toast] = deque()
        self._next_toast = 0.0
        self._requests = PendingRequests()
        self._generation = 0
        self._context = self._context_key()
        self._shut_down = False
        self._stopped = False
        self._forget()
        self.dialog = NoticeDialog(window)
        self.badge = StatusBadge('header_notice_badge', self.open)
        self.badge.hide()
        bar = window.top_bar.layout()
        bar.insertWidget(bar.indexOf(window.compact_context) + 1, self.badge)
        QWidget.setTabOrder(window.compact_context, self.badge)
        QWidget.setTabOrder(self.badge, window.cancel_research_button)
        self.summary_panel = window.daily_summary
        window.notice_entry.clicked.connect(lambda: self.open())
        self.summary_panel.date_chosen.connect(self.choose_date)
        self.dialog.history.toggled.connect(self._history_toggled)
        self.dialog.list.itemSelectionChanged.connect(self._selection_changed)
        self.dialog.list.itemActivated.connect(self._activated)
        self.dialog.open_page.clicked.connect(lambda: self.open_chosen_page())
        self._selection_changed()
        self.timer = QTimer(window)
        self.timer.setInterval(1000)
        self.timer.timeout.connect(self.tick)
        self.timer.start()

    def _forget(self) -> None:
        """Everything read of one book; another one starts from nothing known."""
        self.board = None
        self.read_at: datetime | None = None
        self.failed = False
        self.history: tuple[NoticeView, ...] | None = None
        self.history_failed = False
        self.summary = None
        self.summary_dates: tuple = ()
        self.summary_day = None  # the day the owner picked; None follows the newest
        self.summary_read = False
        self.summary_failed = False
        self.summary_unsure = False
        self._busy: set[str] = set()
        self._next = dict.fromkeys(('CURRENT', 'SUMMARY', 'HISTORY'), 0.0)
        self._shown_summary = None

    def _context_key(self) -> tuple:
        return self.window.state.context_epoch, self.window.state.context_id

    # ---- The window tells.

    def command_answered(self, action, receipt) -> None:
        if receipt is None or not receipt.accepted or action not in _CHANGES_ENGINE:
            return
        self._shut_down = action is UiAction.SHUTDOWN_ENGINE

    def stop(self) -> None:
        """The program is closing: an engine that goes away now is no news."""
        self._stopped = True
        self.timer.stop()
        self._requests.cancel()
        self._queue.clear()
        self.toaster.close()
        self.dialog.close()

    def engine_closed(self) -> bool:
        return self._shut_down or self.window.state.engine_state == 'CLOSED'

    def _changing_engine(self) -> bool:
        operation = self.window._operation
        return operation is not None and operation.command is not None and operation.command.action in _CHANGES_ENGINE

    # ---- Reading.

    def tick(self) -> None:
        if self._stopped:
            return
        now, wall = self.clock(), self.now()
        if self._context_key() != self._context:
            self._context = self._context_key()
            self._generation += 1
            self.watch.pause()
            self._forget()
        if self.engine_closed():
            self.watch.closed(wall)
        elif self._changing_engine():
            self.watch.pause()
        elif self.supported:
            if 'CURRENT' in self._busy:
                self.watch.asked(now)
            self.watch.check(now, wall)
            self._read_due(now)
        self._announce(now)
        self.render()

    def _read_due(self, now: float) -> None:
        if 'CURRENT' not in self._busy and now >= self._next['CURRENT']:
            self._next['CURRENT'] = now + CURRENT_SECONDS
            self.watch.asked(now)
            self._fetch(NoticeQuery('CURRENT'), self._current_read)
        if 'SUMMARY' not in self._busy and now >= self._next['SUMMARY']:
            self._next['SUMMARY'] = now + SUMMARY_SECONDS
            wanted = self.summary_day
            self._fetch(NoticeQuery('SUMMARY', wanted), lambda board, error: self._summary_read(wanted, board, error))
        history_wanted = self.dialog.isVisible() and self.dialog.history.isChecked()
        if history_wanted and 'HISTORY' not in self._busy and now >= self._next['HISTORY']:
            self._next['HISTORY'] = now + HISTORY_SECONDS
            self._fetch(NoticeQuery('HISTORY'), self._history_read)

    def _fetch(self, query: NoticeQuery, done) -> None:
        kind, generation, facade = query.kind, self._generation, self.window.facade
        self._busy.add(kind)

        def completed(value, error):
            self._requests.discard(result)
            if generation != self._generation:  # of the book that was left
                return
            self._busy.discard(kind)
            if error is not None:
                logger.warning('notices not read (%s, %s)', kind, type(error).__name__)
            done(value, error)

        result = _Result(completed)
        self._requests.add(result)
        start_request(lambda: facade.notices(query), result)

    def _current_read(self, board, error) -> None:
        if error is not None:
            self.failed = True
            self.watch.failed()
        else:
            self.board, self.failed, self.read_at = board, False, self.now()
            self.watch.answered(self.read_at)
        self._announce(self.clock())
        self.render()

    def _history_read(self, board, error) -> None:
        self.history_failed = error is not None
        if error is None:
            self.history = board.notices
        self.render()

    def _summary_read(self, wanted, board, error) -> None:
        if wanted != self.summary_day:  # the owner has picked another day meanwhile
            self._next['SUMMARY'] = 0.0
            return
        self.summary_read = True
        self.summary_failed = error is not None
        if error is None:
            self.summary, self.summary_dates = board.summary, board.summary_dates
            self.summary_unsure = board.state != 'RECORDING'
            if wanted is not None and wanted not in board.summary_dates:  # pruned after 90 days
                self.summary_day, self._next['SUMMARY'] = None, 0.0
        self.render()

    def choose_date(self, day) -> None:
        self.summary_day, self._next['SUMMARY'] = day, 0.0
        self.render()

    def _history_toggled(self, checked: bool) -> None:
        self._next['HISTORY'] = 0.0
        self.render()

    # ---- What it means.

    def notices(self) -> tuple[NoticeView, ...]:
        """What is known now: of the engine, and what the desktop says about the engine itself."""
        return ordered(self.board.notices if self.board is not None else (), self.watch.notices())

    def _announce(self, now: float) -> None:
        toasts = self.rules.take(self.notices())
        if not self.windows_enabled:
            self._queue.clear()
            return
        if toasts:
            self._queue = deque(sorted((*self._queue, *toasts), key=lambda toast: not toast.urgent))
        if self._queue and now >= self._next_toast:
            self._next_toast = now + TOAST_GAP_SECONDS
            self._send(self._queue.popleft())

    def _send(self, toast: Toast) -> None:
        try:
            sent = self.toaster.send(toast)
        except Exception as error:  # the edge to Windows: the program goes on, and the screen says it failed
            logger.error('Windows notification failed (%s)', type(error).__name__)
            sent = False
        if not sent and not self.send_failed:
            logger.warning('Windows notification not delivered')
            self.window.feedback_bar.show_message(ui_text('noticeui.send_failed'))
        self.send_failed = not sent

    def set_windows_enabled(self, enabled: bool) -> str:
        """'' when saved, 'session' when there is nowhere to save it, 'failed' when saving failed."""
        self.windows_enabled = enabled
        if not enabled:
            self._queue.clear()
            self.send_failed = False
        if self._save is None:
            return 'session'
        try:
            self._save([] if enabled else [_OFF])
        except (OSError, ValueError) as error:
            logger.error('notification setting not saved (%s)', type(error).__name__)
            return 'failed'
        return ''

    # ---- The screen.

    def render(self) -> None:
        notices = self.notices()
        urgent, warnings = active_counts(notices)
        self._render_entries(urgent, warnings)
        if self.dialog.isVisible():
            self._render_dialog(notices)
        self._render_summary()

    def _off(self) -> bool:
        return self.engine_closed() or self.board is not None and self.board.state in ('STOPPED', 'OFFLINE')

    def _render_entries(self, urgent: int, warnings: int) -> None:
        entry = ui_text('noticeui.entry_count').format(urgent + warnings) if urgent + warnings else ui_text('notice.title')
        control = self.window.notice_entry
        if control.text() != entry:
            control.setText(entry)
            control.setAccessibleName(entry)
        problem = self.failed or self.send_failed or self.board is not None and self.board.state == 'UNSAVED'
        if urgent:
            text, tone = ui_text('noticeui.badge_urgent').format(urgent), 'danger'
        elif warnings:
            text, tone = ui_text('noticeui.badge_warning').format(warnings), 'warning'
        elif self.supported and self._off():
            text, tone = ui_text('noticeui.badge_off'), 'warning'
        elif problem:
            text, tone = ui_text('noticeui.badge_problem'), 'warning'
        else:
            self.badge.hide()
            return
        counted = urgent or warnings
        self.badge.show_status(text, ui_text('noticeui.badge_name').format(urgent, warnings) if counted else text, tone)
        self.badge.setToolTip(self._state_text() + ('\n' + ui_text('noticeui.send_failed') if self.send_failed else ''))
        self.badge.show()

    def _state_text(self) -> str:
        """What the list can be trusted with. Anything but a running record is said outright."""
        if not self.supported:
            return ui_text('notice.state.OFFLINE')
        if self.engine_closed():
            return ui_text('noticeui.closed')
        if self.board is None:
            return ui_text('noticeui.unknown_yet')
        if self.failed:
            return ui_text('noticeui.stale').format(moment(self.read_at))
        text = words('notice.state.', self.board.state, 'noticeui.unknown_yet')
        if self.board.code:
            text += '\n' + words('notice.reason.', self.board.code, 'shadow.unknown_reason')
        if self.board.checked_at is not None:
            text += '\n' + ui_text('noticeui.checked').format(moment(self.board.checked_at))
        return text

    def _trusted(self) -> bool:
        """Only then does an empty list mean that there is nothing."""
        return self.board is not None and self.board.state == 'RECORDING' and not self.failed and not self.engine_closed()

    def _render_dialog(self, current: tuple[NoticeView, ...]) -> None:
        dialog = self.dialog
        _say(dialog.state, self._state_text())
        dialog.mark_state(not self._trusted())
        problems = []
        if self.send_failed:
            problems.append(ui_text('noticeui.send_failed'))
        if self.board is not None and self.board.unobserved:
            problems.append(ui_text('noticeui.unobserved').format(spans_text(self.board.unobserved)))
        shown = current
        if dialog.history.isChecked():
            shown = ordered(self.history or (), current)
            if self.history_failed:
                problems.append(ui_text('noticeui.history_failed'))
            elif self.history is None:
                problems.append(ui_text('noticeui.history_loading'))
        _say(dialog.problems, '\n'.join(problems))
        dialog.list.show_notices(shown)
        dialog.list.setVisible(bool(shown))
        empty = '' if shown else ui_text('noticeui.empty' if self._trusted() else 'noticeui.unknown_yet')
        _say(dialog.empty, empty)

    def _render_summary(self) -> None:
        if not self.summary_read:
            return
        day = self.summary_day
        loading = day is not None and (self.summary is None or self.summary.trade_date != day)
        newest = self.summary_dates[0] if self.summary_dates else None
        summary = None if loading else self.summary
        names = {row.strategy_id: row.name for row in self.window.state.strategies}
        shown = (
            self.summary_dates,
            summary,
            day or newest,
            self.summary_failed,
            self.summary_unsure,
            loading,
            self.now().astimezone(TAIPEI).date(),
            tuple(names.items()),
        )
        if shown != self._shown_summary:
            self._shown_summary = shown
            dates, summary, picked, failed, unsure, loading, today, _ = shown
            self.summary_panel.show_summary(dates, summary, shown=picked, failed=failed, loading=loading, unsure=unsure, today=today, names=names)
        self.summary_panel.show()

    # ---- What the owner does here: look, and go to a page.

    def open(self) -> None:
        if self.window.isMinimized():
            self.window.showNormal()
        self.dialog.show()
        fit_available_screen(self.dialog)
        self.dialog.raise_()
        self.dialog.activateWindow()
        self._next['HISTORY'] = 0.0
        self.render()
        if self.dialog.list.count() and not self.dialog.list.chosen():
            self.dialog.list.setCurrentRow(0)  # the most pressing one; Enter opens its page
        self.dialog.list.setFocus()

    def _chosen(self) -> NoticeView | None:
        chosen = self.dialog.list.chosen()
        shown = ordered(self.history or (), self.notices())
        return next((row for row in shown if row.notice_id == chosen), None)

    def _selection_changed(self) -> None:
        notice = self._chosen()
        page = None if notice is None else ACTION_PAGES.get(notice.action_code)
        control = self.dialog.open_page
        control.setEnabled(page is not None)
        control.setToolTip('' if page is not None else ui_text('noticeui.open_page_pick' if notice is None else 'noticeui.open_page_none'))

    def _activated(self, item: QListWidgetItem) -> None:
        self.dialog.list.setCurrentItem(item)  # Enter on the item with the focus frame
        self.open_chosen_page()

    def open_chosen_page(self) -> None:
        notice = self._chosen()
        page = None if notice is None else ACTION_PAGES.get(notice.action_code)
        if page is None:
            return
        window = self.window
        window.navigation.setCurrentRow(page)
        window.pages.setCurrentIndex(page)  # also back from a page that lies over the workspaces
        self.dialog.close()
        if notice.action_code == 'READ_SUMMARY':
            self._open_summary(notice)

    def _open_summary(self, notice: NoticeView) -> None:
        day = next((day for day in self.summary_dates if day.isoformat() == notice.subject), None)
        if day is not None:
            self.choose_date(None if day == self.summary_dates[0] else day)
        if not self.summary_panel.isHidden():
            self.window.pages.widget(0).ensureWidgetVisible(self.summary_panel)
            self.summary_panel.dates.setFocus()
