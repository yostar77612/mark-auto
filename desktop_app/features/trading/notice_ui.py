"""The notices on the desktop (M12-B): reading them off the screen thread, the list, the top bar badge and Windows.

Read only. Everything here asks ``facade.notices``; what a notice says to do is words, or the opening of a page.
"""

from collections import deque
from datetime import datetime, timezone
import logging
from time import monotonic

from PySide6.QtCore import QPoint, Qt, QTimer, Signal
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
    NOTICES_STOPPED,
    OWN_CODES,
    TAIPEI,
    URGENT,
    WARNING,
    WATCHING_STATES,
    EngineWatch,
    HaltWatch,
    Toast,
    ToastRules,
    active_counts,
    entry_text,
    moment,
    ordered,
    position_of,
    spans_text,
    what_text,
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
_TRUSTED_STATES = ('RECORDING', 'WAITING')  # any other state may be incomplete: never "there is nothing"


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


def _joined(*parts: str) -> str:
    text = ''
    for part in parts:
        text = ui_text('noticeui.head').format(text, part) if text and part else text or part
    return text


class NoticeList(QListWidget):
    """The notices, rewritten in place: the selection, the place in the list and the focus stay."""

    def __init__(self, name: str = 'notice_list', parent=None):
        super().__init__(parent)
        self.setObjectName(name)
        self.setAccessibleName(ui_text('noticeui.list'))
        self.setWordWrap(True)
        self.setTextElideMode(Qt.TextElideMode.ElideNone)
        self.setResizeMode(QListView.ResizeMode.Adjust)
        self.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)

    def identities(self) -> list[str]:
        return [self.item(row).data(Qt.ItemDataRole.UserRole) for row in range(self.count())]

    def chosen(self) -> str:
        items = self.selectedItems()
        return items[0].data(Qt.ItemDataRole.UserRole) if items else ''

    def show_notices(self, notices: tuple[NoticeView, ...], unwatched: dict[str, str]) -> None:
        """``unwatched``: the words of why nobody looks at them, by identity."""
        identities = [row.notice_id for row in notices]
        if identities == self.identities():
            for index, notice in enumerate(notices):
                text = entry_text(notice, unwatched=unwatched.get(notice.notice_id, ''))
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
            self._write(item, entry_text(notice, unwatched=unwatched.get(notice.notice_id, '')))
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


class LeftNotices(QWidget):
    """The urgent ones nobody looks at any more, apart from the list of the engine that is watched, until the owner has seen them."""

    acknowledged = Signal(object)  # the identities on screen when he said so

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName('notice_left')
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        self.title = _text_line('notice_left_title')
        self.hint = _text_line('notice_left_hint')
        _say(self.hint, ui_text('noticeui.left_hint'))
        self.list = NoticeList('notice_left_list')
        self.list.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)  # its page would be of another account
        self.list.setMaximumHeight(150)
        self.button = button('noticeui.left_acknowledge', 'notice_left_acknowledge')
        self.button.clicked.connect(lambda: self.acknowledged.emit(tuple(self.list.identities())))
        row = QHBoxLayout()
        row.addWidget(self.hint, 1)
        row.addWidget(self.button, 0, Qt.AlignmentFlag.AlignTop)
        layout.addWidget(self.title)
        layout.addLayout(row)
        layout.addWidget(self.list)
        self.hide()

    def show_left(self, left: tuple[NoticeView, ...], gone: tuple[NoticeView, ...]) -> None:
        if left or gone:
            title = ui_text('noticeui.left_title' if left else 'noticeui.gone_title').format(len(left) + len(gone))
            _say(self.title, title)
            self.list.setAccessibleName(title)
            reasons = dict.fromkeys((row.notice_id for row in left), ui_text('noticeui.left_state'))
            reasons.update(dict.fromkeys((row.notice_id for row in gone), ui_text('noticeui.gone_state')))
            self.list.show_notices((*ordered(left), *ordered(gone)), reasons)
        self.setVisible(bool(left or gone))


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
        self.left = LeftNotices()
        self.empty = _text_line('notice_empty')
        for widget in (self.state, self.problems, self.left, self.history, self.list, self.empty):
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
        order = (self.left.button, self.left.list, self.history, self.list, self.open_page, self.close_button)
        for first, second in zip(order, order[1:]):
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
        self.halt = HaltWatch()
        # The badge counts what the watched engine says is going on. The rest is apart, until its engine is read again or the owner has seen it.
        self._lasting: dict[str, NoticeView] = {}  # the urgent and warning ones the watched engine last listed as going on
        self._returned: dict[str, NoticeView] = {}  # of the engine that is watched again, until its first answer
        self._left: dict[tuple, tuple[NoticeView, ...]] = {}  # what was going on, by the book that was left
        self._gone: dict[str, NoticeView] = {}  # what the watched engine stopped listing without having ended it
        self._acknowledged: set[str] = set()
        self.rules = ToastRules(now())
        self.toaster = WindowsToaster(window, self.open)
        self._queue: deque[Toast] = deque()
        self._next_toast = 0.0
        self._requests = PendingRequests()
        self._generation = 0
        self._context = self._context_key()
        self._book = self._shown_book = self._book_key()  # whose engine is watched, and what is on screen
        self._login = self._login_key()
        self._shut_down = False
        self._stopped = False
        self._busy: dict[tuple, str] = {}  # the kind on its way, by book: never more than one request at a time to an engine
        self._asked = ''  # the kind asked last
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
        self.dialog.left.acknowledged.connect(self.acknowledge)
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
        self.history_state = ('', '')  # state and code of the engine when it listed it
        self.summary = None
        self.summary_dates: tuple = ()
        self.summary_day = None  # the day the owner picked; None follows the newest
        self.summary_read = False
        self.summary_failed = False
        self.summary_state = ('', '')
        self._next = dict.fromkeys(('CURRENT', 'SUMMARY', 'HISTORY'), 0.0)
        self._shown_summary = None

    def _context_key(self) -> tuple:
        return (self.window.state.context_epoch, *self._book_key())

    def _book_key(self) -> tuple:
        state = self.window.state
        return state.context_id, state.environment, state.account_ref

    def _login_key(self) -> str:
        """The broker connection of what is on screen. Every account shown through one connection is answered by its one engine."""
        return self.window.state.sinopac_connection.generation

    def _change_book(self) -> None:
        """The screen shows something else. What was going on is not over; it goes out of sight only if another engine answers now."""
        self._context = self._context_key()
        self._generation += 1
        self._next, self._asked = dict.fromkeys(self._next, 0.0), ''  # the notices first
        login, book, before = self._login_key(), self._book_key(), self._shown_book
        self._shown_book = book
        if login and login == self._login:
            return
        if book != before:
            self._watch_other(book)
        self.watch.pause()
        self._forget()

    def _watch_other(self, book: tuple) -> None:
        own = (self.watch.release(), self.halt.release())
        rows = (*self._gone.values(), *self._returned.values(), *self._lasting.values(), *(row for row in own if row is not None))
        self._left[self._book] = tuple({row.notice_id: row for row in rows}.values())
        self._book, self._lasting, self._gone, self._returned = book, {}, {}, {}
        for row in self._left.pop(book, ()):
            if row.code in OWN_CODES:  # it is over as soon as that engine is well again
                (self.halt if row.code == NOTICES_STOPPED else self.watch).resume(row)
            else:
                self._returned[row.notice_id] = row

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
            self._change_book()
        if self.engine_closed():
            self.watch.closed(wall)
            self.halt.closed(wall)
        elif self._changing_engine():
            self.watch.pause()
        elif self.supported:
            if self._book in self._busy:
                self.watch.asked(now)
            self.watch.check(now, wall)
            self.halt.repeat(wall)
            self._read_due(now)
        self._login = self._login_key()
        self._announce(now)
        self.render()

    def _read_due(self, now: float) -> None:
        if self._book in self._busy:
            return
        others = ['SUMMARY'] + ['HISTORY'] * (self.dialog.isVisible() and self.dialog.history.isChecked())
        waiting = sorted((kind for kind in others if now >= self._next[kind]), key=self._next.get)
        # What is urgent comes with CURRENT, so it goes first; an engine that is slow still gets one other question in between.
        if now >= self._next['CURRENT'] and not (waiting and self._asked == 'CURRENT'):
            self._next['CURRENT'] = now + CURRENT_SECONDS
            self.watch.asked(now)
            self._fetch(NoticeQuery('CURRENT'), self._current_read)
        elif waiting and waiting[0] == 'SUMMARY':
            self._next['SUMMARY'] = now + SUMMARY_SECONDS
            wanted = self.summary_day
            self._fetch(NoticeQuery('SUMMARY', wanted), lambda board, error: self._summary_read(wanted, board, error))
        elif waiting:
            self._next['HISTORY'] = now + HISTORY_SECONDS
            self._fetch(NoticeQuery('HISTORY'), self._history_read)

    def _fetch(self, query: NoticeQuery, done) -> None:
        kind, generation, facade, book = query.kind, self._generation, self.window.facade, self._book
        self._busy[book] = self._asked = kind

        def completed(value, error):
            self._requests.discard(result)
            del self._busy[book]
            if generation != self._generation or self._context_key() != self._context:  # of the book that was left
                return
            if self._changing_engine():  # whose answer this is cannot be told
                self._next[kind] = 0.0
                return
            if getattr(error, 'code', '') == 'state_conflict':
                self._next[kind] = self.clock()  # at the next tick, after what has waited longer
                self.watch.refused(self.clock(), self.now())
                return
            if error is not None:
                logger.warning('notices not read (%s, %s)', kind, type(error).__name__)
            if kind != 'CURRENT' and self.watch.waiting:
                if error is None:
                    self.watch.alive(self.now())
                else:
                    self.watch.failed()
                self._announce(self.clock())
            done(value, error)
            if not self._stopped and not self.engine_closed() and not self._changing_engine() and self.supported:
                self._read_due(self.clock())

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
            if not self.engine_closed():
                self.halt.check(board.state, board.code, position_of(self.window.state, self.window._engine_reachable), self.read_at)
                self._follow(board.notices, board.state in WATCHING_STATES)
        self._announce(self.clock())
        self.render()

    def _follow(self, listed: tuple[NoticeView, ...], decided: bool) -> None:
        """What the watched engine says is going on. ``decided``: it keeps the notices now, so what it does not list is not going on."""
        present = {row.notice_id for row in listed}
        for key in present:
            self._gone.pop(key, None)
            self._returned.pop(key, None)
        missing = {key: row for key, row in self._lasting.items() if key not in present}
        if decided:
            self._returned = {}
            self._gone.update(missing)  # it did not say that they recovered
            missing = {}
        self._lasting = missing | {row.notice_id: row for row in listed if row.ended_at is None and row.level in (URGENT, WARNING)}

    def _history_read(self, board, error) -> None:
        self.history_failed = error is not None
        if error is None:
            self.history_state = board.state, board.code
            self.history = None if board.state == 'WAITING' else board.notices
        self.render()

    def _summary_read(self, wanted, board, error) -> None:
        if wanted != self.summary_day:  # the owner has picked another day meanwhile
            self._next['SUMMARY'] = 0.0
            return
        self.summary_read = True
        self.summary_failed = error is not None
        if error is None:
            self.summary, self.summary_dates = board.summary, board.summary_dates
            self.summary_state = board.state, board.code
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
        """What is going on and what is over as far as the engine on watch is concerned, with what the desktop says about it."""
        listed = self.board.notices if self.board is not None else ()
        return ordered(tuple(self._returned.values()), tuple(self._lasting.values()), listed, self.halt.notices(), self.watch.notices())

    def left_notices(self) -> tuple[tuple[NoticeView, ...], tuple[NoticeView, ...]]:
        """The urgent ones nobody watches any more and the owner has not seen: of the books that were left, and no longer listed."""
        left = (row for rows in self._left.values() for row in rows)
        return tuple(tuple(row for row in rows if row.level == URGENT and row.notice_id not in self._acknowledged) for rows in (left, self._gone.values()))

    def acknowledge(self, identities: tuple[str, ...]) -> None:
        self._acknowledged.update(identities)
        self.render()
        (self.dialog.list if self.dialog.list.count() else self.dialog.close_button).setFocus()  # the button is gone

    def _out_of_sight(self) -> dict[str, str]:
        listed = {row.notice_id for row in self.board.notices} if self.board is not None and not self.engine_closed() else set()
        return dict.fromkeys({*self._returned, *(key for key in self._lasting if key not in listed)}, ui_text('noticeui.unwatched'))

    def _trouble(self, read: tuple[str, str], failed: bool) -> str:
        """Why what was read (``read``: state and code) cannot be taken as complete; '' when it can."""
        if self.engine_closed():
            return ui_text('noticeui.closed')
        if self.watch.notice is not None:
            return what_text(self.watch.notice)
        if failed or self.failed:
            return ui_text('noticeui.reason_read_failed')
        current = (self.board.state, self.board.code) if self.board is not None else ('', '')
        for state, code in (read, current):
            if state and state not in _TRUSTED_STATES:
                return words('notice.reason.', code, 'shadow.unknown_reason') if code else words('notice.state.', state)
        return ''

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
        self._render_entries(notices)
        if self.dialog.isVisible():
            self._render_dialog(notices)
        self._render_summary()

    def _off(self) -> bool:
        """Nobody watches: closed by the owner, halted by the engine's own word, or no answer from it."""
        return self.supported and (self.engine_closed() or self.halt.notice is not None or self.watch.notice is not None)

    def _render_entries(self, notices: tuple[NoticeView, ...]) -> None:
        total = sum(active_counts(notices))
        entry = ui_text('noticeui.entry_count').format(total) if total else ui_text('notice.title')
        control = self.window.notice_entry
        if control.text() != entry:
            control.setText(entry)
            control.setAccessibleName(entry)
        # That nothing is watched has its own words, which no count may push aside.
        urgent, warnings = active_counts(tuple(row for row in notices if row is not self.halt.notice))
        off = ui_text('noticeui.badge_off') if self._off() else ''
        counted, name = '', ''
        if urgent or warnings:
            counted = ui_text('noticeui.badge_urgent' if urgent else 'noticeui.badge_warning').format(urgent or warnings)
            name = ui_text('noticeui.badge_name').format(urgent, warnings)
        # Said beside the counts, never among them, and only until the owner has seen it.
        left = sum(map(len, self.left_notices()))
        unwatched = ui_text('noticeui.badge_left').format(left) if left else ''
        problem = self.failed or self.send_failed or self.board is not None and self.board.state == 'UNSAVED'
        if not (off or counted or unwatched or problem):
            self.badge.hide()
            return
        halted = self.halt.notice is not None and self.halt.notice.level == URGENT
        text = _joined(off, counted, unwatched) or ui_text('noticeui.badge_problem')
        unwatched_name = ui_text('noticeui.badge_left_name').format(left) if left else ''
        self.badge.show_status(text, _joined(off, name, unwatched_name) or text, 'danger' if urgent or halted else 'warning')
        lines = (self._state_text(), unwatched_name, ui_text('noticeui.send_failed') if self.send_failed else '')
        self.badge.setToolTip('\n'.join(line for line in lines if line))
        self.badge.show()

    def _state_text(self) -> str:
        """What the list can be trusted with. Anything but a running record is said outright."""
        if not self.supported:
            return ui_text('notice.state.offline')
        if self.engine_closed():
            return ui_text('noticeui.closed')
        if self.board is None or self.failed or self.watch.notice is not None:
            text = ui_text('noticeui.unknown_yet') if self.board is None else ui_text('noticeui.stale').format(moment(self.read_at))
            return text if self.watch.notice is None else text + '\n' + what_text(self.watch.notice)
        text = words('notice.state.', self.board.state, 'noticeui.unknown_yet')
        if self.board.code:
            text += '\n' + words('notice.reason.', self.board.code, 'shadow.unknown_reason')
        if self.board.checked_at is not None:
            text += '\n' + ui_text('noticeui.checked').format(moment(self.board.checked_at))
        return text

    def _render_dialog(self, current: tuple[NoticeView, ...]) -> None:
        dialog = self.dialog
        _say(dialog.state, self._state_text())
        board = self.board
        trouble = self._trouble(('', ''), False)
        dialog.mark_state(bool(trouble) or board is None or board.state != 'RECORDING')
        problems = []
        if self.send_failed:
            problems.append(ui_text('noticeui.send_failed'))
        if board is not None and board.unobserved:
            problems.append(ui_text('noticeui.unobserved').format(spans_text(board.unobserved)))
        shown = current
        preparing = board is None or board.state == 'WAITING'
        if dialog.history.isChecked():
            shown = ordered(self.history or (), current)
            history_trouble = self._trouble(self.history_state, self.history_failed)
            if history_trouble:
                problems += [ui_text('noticeui.history_failed'), ui_text('noticeui.line_reason').format(history_trouble)]
                trouble = trouble or history_trouble
            elif self.history is None:
                problems.append(ui_text('noticeui.history_loading'))
                preparing = True
        _say(dialog.problems, '\n'.join(problems))
        dialog.left.show_left(*self.left_notices())
        dialog.list.show_notices(shown, self._out_of_sight())
        dialog.list.setVisible(bool(shown))
        empty = ''
        if not shown and trouble:
            empty = ui_text('noticeui.unreadable') + '\n' + ui_text('noticeui.line_reason').format(trouble)
        elif not shown:  # only a record that runs may say that there is nothing
            empty = ui_text('noticeui.unknown_yet' if preparing else 'noticeui.empty')
        _say(dialog.empty, empty)

    def _render_summary(self) -> None:
        if not self.summary_read and self.watch.notice is None:
            return
        # Only the numbers of the day the list of dates shows are ever on screen.
        day = self.summary_day or (self.summary_dates[0] if self.summary_dates else None)
        matches = self.summary is not None and (day is None or self.summary.trade_date == day)
        summary = self.summary if matches else None
        old = self.summary_failed or self.failed or self.watch.notice is not None or self.engine_closed()
        names = {row.strategy_id: row.name for row in self.window.state.strategies}
        shown = (
            self.summary_dates,
            summary,
            day,
            self._trouble(self.summary_state, self.summary_failed),
            old,
            self.summary is not None and not matches,
            'WAITING' in (self.summary_state[0], self.board.state if self.board is not None else ''),
            self.now().astimezone(TAIPEI).date(),
            tuple(names.items()),
        )
        if shown != self._shown_summary:
            self._shown_summary = shown
            dates, summary, picked, trouble, old, loading, preparing, today, _ = shown
            self.summary_panel.show_summary(
                dates, summary, shown=picked, trouble=trouble, old=old, loading=loading, preparing=preparing, today=today, names=names
            )
        self.summary_panel.show()

    # ---- What the owner does here: look, and go to a page.

    def open(self) -> None:
        state = self.window.windowState()
        if state & Qt.WindowState.WindowMinimized:  # as it was before: a maximized window comes back maximized
            self.window.setWindowState(state & ~Qt.WindowState.WindowMinimized | Qt.WindowState.WindowActive)
            self.window.show()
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
