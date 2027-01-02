"""The notices on the desktop (M12-B): reading them off the screen thread, the list, the top bar badge and Windows.

Read only. Everything here asks ``facade.notices``; what a notice says to do is words, or the opening of a page.
"""

from dataclasses import dataclass, replace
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

from desktop_app.features.trading.context_header import refresh_context_header
from desktop_app.features.trading.market_watch import PendingRequests, _Result, start_request
from desktop_app.features.trading.notice_feed import (
    ACTION_PAGES,
    ENGINE_SILENT,
    HALTED_STATES,
    NOTICES_STOPPED,
    READS_REFUSED,
    TAIPEI,
    URGENT,
    WARNING,
    WATCHING_STATES,
    EngineWatch,
    HaltWatch,
    Toast,
    ToastQueue,
    ToastRules,
    action_text,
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
from quantlab.trading.application.notice_contracts import NoticeQuery, NoticeView, response_provenance

logger = logging.getLogger(__name__)
CURRENT_SECONDS = 3.0
SUMMARY_SECONDS = 30.0
HISTORY_SECONDS = 30.0
TOAST_GAP_SECONDS = 5.0  # Windows shows one at a time
_OFF = 'off'  # the saved preference is a list, as every value of the presentation preferences
# The longest a change of account can take while it still works: 180 s until an engine has started, and up to about 130 s
# for the snapshots and the change it waits for, of 10 s each. After that, waiting for it explains no silence.
CHANGE_SECONDS = 300.0
_CHANGES_ENGINE = (UiAction.SWITCH_CONTEXT, UiAction.ADD_CONTEXT, UiAction.SHUTDOWN_ENGINE)
_CHANGES_BOOK = (*_CHANGES_ENGINE, UiAction.SAVE_AND_CONNECT_SINOPAC, UiAction.SELECT_SINOPAC_ACCOUNTS, UiAction.DISCONNECT_SINOPAC)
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

    def show_notices(self, notices: tuple[NoticeView, ...], unwatched: dict[str, str], advice=None) -> None:
        """``unwatched``: the words of why nobody looks at them, by identity."""

        def describe(notice):
            text = entry_text(notice, unwatched=unwatched.get(notice.notice_id, ''))
            return advice(notice, text) if advice and notice.notice_id not in unwatched else text

        identities = [row.notice_id for row in notices]
        if identities == self.identities():
            for index, notice in enumerate(notices):
                text = describe(notice)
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
            self._write(item, describe(notice))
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


@dataclass(frozen=True)
class _Left:
    """What was known of an engine when another one took its place."""

    book: tuple  # what was on screen then
    run: str
    rows: tuple[NoticeView, ...]  # going on, as far as was known
    gone: tuple[NoticeView, ...]  # no longer listed then already
    observed_run: str = ''


class NoticeDesk:
    """One per window. A timer asks the engine; the window may be minimized, the notices still go out."""

    def __init__(
        self,
        window,
        *,
        windows_notices=None,
        save_windows_notices=None,
        alert_windows_notices=None,
        save_alert_windows_notices=None,
        clock=monotonic,
        now=lambda: datetime.now(timezone.utc),
    ):
        self.window, self.clock, self.now = window, clock, now
        self.supported = all(callable(getattr(window.facade, name, None)) for name in ('notices', 'notice_source', 'book_source'))
        self.windows_enabled = _OFF not in (windows_notices or ())
        self._save = save_windows_notices
        self.alert_windows_enabled = _OFF not in (alert_windows_notices or ())
        self._save_alert = save_alert_windows_notices
        self.send_failed = False
        self.watch = EngineWatch()
        self.halt = HaltWatch()
        # The badge counts what the watched engine says is going on. The rest is apart, until its engine is read again or the owner has seen it.
        self._lasting: dict[str, NoticeView] = {}  # the urgent and warning ones the watched engine last listed as going on
        self._returned: dict[str, NoticeView] = {}  # of the engine that is watched again, until its first answer
        self._left: dict[str, _Left] = {}  # by engine
        self._gone: dict[str, NoticeView] = {}  # what the watched engine stopped listing without having ended it
        self._acknowledged: set[str] = set()
        self.rules = ToastRules(now())
        self.toaster = WindowsToaster(window, self.open)
        self._queue = ToastQueue()
        self._next_toast = 0.0
        self._requests = PendingRequests()
        self._generation = 0
        # Which engine is watched is what the facade says, never a guess from the account or the connection on screen.
        self._engine, self._run = self._source(), ''  # and the start of it that answered last
        self._observed_run = ''  # latest authenticated run observed for self._engine (any board state)
        self._book = self._book_key()  # what was on screen at the last tick
        self._change: tuple | None = None  # the change of engine under way, and since when
        self._closed_engine: tuple[str, str] | None = None  # exact (engine, run) closed by an accepted shutdown
        self._stopped = False
        self._busy: dict[str, str] = {}  # the kind on its way, by engine: never more than one request at a time to an engine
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
        if self.supported:
            self.timer.start()

    def _forget(self) -> None:
        """Everything read of one engine; another one starts from nothing known."""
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

    def _source(self) -> str:
        if not self.supported:
            return ''
        available = getattr(self.window.facade, 'notice_read_available', None)
        if callable(available) and not available():
            return ''
        source = getattr(self.window.facade, 'notice_source', None)
        value = source() if callable(source) else ''
        return value if type(value) is str and value.strip() else ''

    _unconfirmed_screen = None

    def _screen_engine(self) -> str:
        """Identity of the engine whose book is on screen, or '' when it cannot be confirmed."""
        state = self.window.state
        if state is self._unconfirmed_screen:
            return ''
        self._unconfirmed_screen = None
        if not self.supported:
            return ''
        book_source = getattr(self.window.facade, 'book_source', None)
        value = book_source(state.context_id, state.context_epoch) if callable(book_source) else ''
        return value if type(value) is str and value.strip() else ''

    def _seen_own(self, notice: NoticeView | None) -> None:
        if notice is not None:
            self._acknowledged.discard(notice.notice_id)

    def _book_key(self) -> tuple:
        state = self.window.state
        return state.context_id, state.environment, state.account_ref

    def _watch_other(self, engine: str) -> None:
        """Another engine answers from now on. What was going on at the one that is left is not over; it is only out of sight."""
        own = (self.watch.release(), self.halt.release())
        going = {row.notice_id: row for row in (*self._returned.values(), *self._lasting.values(), *own) if row is not None}
        if self._engine:
            self._left[self._engine] = _Left(self._book, self._run, tuple(going.values()), tuple(self._gone.values()), self._observed_run or self._run)
        self._generation += 1
        self._asked = ''  # the notices first
        self._forget()
        known = (self._left.pop(engine, None) if engine else None) or _Left((), '', (), ())
        self._engine, self._run = engine, known.run
        self._observed_run = known.observed_run or known.run
        self._closed_engine = None
        self._lasting, self._returned, self._gone = {}, {}, {row.notice_id: row for row in known.gone}
        for row in known.rows:
            if row.code == NOTICES_STOPPED:  # one of the desktop is over as soon as that engine is well again
                self.halt.resume(row)
            elif row.code in (ENGINE_SILENT, READS_REFUSED):
                self.watch.resume(row)
            else:
                self._returned[row.notice_id] = row

    def _record_run(self, board) -> None:
        if board is not None and board.engine == self._engine and board.run:
            self._observed_run = board.run

    def observed_run(self, engine: str = '') -> str:
        """Latest authenticated run token already observed for ``engine`` (no I/O, no lock)."""
        if not self.supported:
            return ''
        target = engine or self._engine
        if not target:
            return ''
        if target == self._engine:
            return self._observed_run or self._run
        known = self._left.get(target)
        return (known.observed_run or known.run) if known is not None else ''

    def _current_runs(self) -> tuple[str, str]:
        """Return (desk_run, shown_run) already known for self._engine without I/O."""
        desk_run = self._observed_run or self._run
        shown_engine, shown_run = response_provenance(self.window.state)
        if shown_engine != self._engine:
            shown_run = ''
        return desk_run, shown_run

    # ---- The window tells.

    def command_answered(self, action, receipt, *, source: str | None = None, run: str | None = None, state=None) -> None:
        if receipt is None or not receipt.accepted or action not in _CHANGES_ENGINE:
            return
        desk_run, shown_run = self._current_runs()
        if action is UiAction.SHUTDOWN_ENGINE:
            if self.supported:
                if not self._engine:
                    return
                if source is not None and (not source or source != self._engine):
                    return
                if run is not None:
                    # Never treat two empty unknowns as the same authenticated run.
                    if not run:
                        return
                    if (desk_run and run != desk_run) or (shown_run and run != shown_run):
                        return
            if state is not None and (
                state.engine_state != 'CLOSED' or (state.context_id, state.context_epoch) != (self.window.state.context_id, self.window.state.context_epoch)
            ):
                return
            closed_run = run if run is not None else (shown_run or desk_run)
            self._closed_engine = (self._engine, closed_run)
            return
        if self.supported and run and ((desk_run and run != desk_run) or (shown_run and run != shown_run)):
            return
        self._closed_engine = None

    def stop(self) -> None:
        """The program is closing: an engine that goes away now is no news."""
        self._stopped = True
        self.timer.stop()
        self._requests.cancel()
        self._queue.clear()
        self.toaster.close()
        self.dialog.close()

    def engine_closed(self) -> bool:
        desk_run, shown_run = self._current_runs()
        if self._closed_engine is not None:
            closed_engine, closed_run = self._closed_engine
            if closed_engine == self._engine:
                if closed_run:
                    if (not desk_run or desk_run == closed_run) and (not shown_run or shown_run == closed_run):
                        return True
                elif not desk_run and not shown_run:
                    return True
        if self.window.state.engine_state != 'CLOSED':
            return False
        if not self.supported:
            return True
        if not (bool(self._engine) and self._engine == self._screen_engine()):
            return False
        origin = getattr(self.window, '_closed_state_origin', None)
        if origin is None:
            return not desk_run and not shown_run
        origin_engine, origin_run = origin
        if origin_engine != self._engine:
            return False
        if origin_run:
            return (not desk_run or desk_run == origin_run) and (not shown_run or shown_run == origin_run)
        return not desk_run and not shown_run

    def _changing(self) -> UiAction | None:
        """The change of engine the owner asked for, as long as it may still be working on it."""
        operation = self.window._operation
        if operation is not None and operation.command is not None and operation.command.action in _CHANGES_BOOK:
            # A completed command can precede the first snapshot of the new book.
            self._unconfirmed_screen = self.window.state
        if operation is None or operation.command is None or operation.command.action not in _CHANGES_ENGINE:
            self._change = None
            return None
        if self._change is None or self._change[0] is not operation:
            self._change = operation, self.clock()
        return operation.command.action if self.clock() - self._change[1] < CHANGE_SECONDS else None

    # ---- Reading.

    def tick(self) -> None:
        if self._stopped:
            return
        now, wall = self.clock(), self.now()
        engine = self._source()
        if engine != self._engine:
            self._watch_other(engine)
        self._book = self._book_key()
        changing = self._changing()
        if self.engine_closed():
            self.watch.closed(wall)
            self.halt.closed(wall)
        elif changing is UiAction.SHUTDOWN_ENGINE:
            self.watch.pause()
        elif self.supported and self._engine:
            if changing is not None:  # the engine still selected goes on telling; only its silence means nothing now
                self.watch.pause()
            if self._engine in self._busy:
                self.watch.asked(now)
            self.watch.check(now, wall)
            if self.watch.still_silent(now):
                self._seen_own(self.watch.notice)
            self.halt.repeat(wall)
            self._read_due(now)
        self._announce(now)
        self.render()

    def _read_due(self, now: float) -> None:
        if not self._engine or self._source() != self._engine or self._engine in self._busy:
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
        kind, generation, facade, engine = query.kind, self._generation, self.window.facade, self._engine
        self._busy[engine] = self._asked = kind

        def completed(value, error):
            self._requests.discard(result)
            del self._busy[engine]
            if generation != self._generation or self._source() != self._engine:  # of the engine that was left
                return
            another = error is None and value.engine != self._engine  # asked while the selection went there and back
            if another or self._changing() is UiAction.SHUTDOWN_ENGINE:  # an engine that closes down is not halted
                self._next[kind] = 0.0
                return
            if getattr(error, 'code', '') == 'state_conflict':
                self._next[kind] = self.clock()  # at the next tick, after what has waited longer
                self.watch.refused(self.clock(), self.now(), notices=kind == 'CURRENT')
                self._seen_own(self.watch.notice)
                return
            if error is not None:
                logger.warning('notices not read (%s, %s)', kind, type(error).__name__)
            if kind != 'CURRENT' and self.watch.waiting:
                if error is None:
                    self.watch.alive(self.now())
                else:
                    self.watch.failed()
                    self._seen_own(self.watch.notice)
                self._announce(self.clock())
            done(value, error)
            if not self._stopped and not self.engine_closed():
                self._read_due(self.clock())

        result = _Result(completed)
        self._requests.add(result)
        start_request(lambda: facade.notices(query), result)

    def _current_read(self, board, error) -> None:
        if error is not None:
            self.failed = True
            self.watch.failed()
            self._seen_own(self.watch.notice)
        else:
            self._record_run(board)
            self.board, self.failed, self.read_at = board, False, self.now()
            self.watch.answered(self.read_at)
            if not self.engine_closed():
                same = bool(board.engine) and board.engine == self._screen_engine()
                position = position_of(self.window.state, self.window._engine_reachable, same_engine=same)
                self.halt.check(board.state, board.code, position, self.read_at)
                if board.state in HALTED_STATES:
                    self._seen_own(self.halt.notice)
                self._follow(board)
        self._announce(self.clock())
        self.render()

    def _follow(self, board) -> None:
        """What the watched engine says is going on."""
        present = {row.notice_id for row in board.notices}
        going = {row.notice_id: row for row in board.notices if row.ended_at is None and row.level in (URGENT, WARNING)}
        self._acknowledged -= going.keys()  # what the owner has seen of it is no longer the last word
        for key in present:
            self._gone.pop(key, None)
            self._returned.pop(key, None)
        missing = {key: row for key, row in self._lasting.items() if key not in present}
        if board.state in WATCHING_STATES:  # it keeps the notices now, so what it does not list is not going on
            if board.run != self._run:  # started again meanwhile: it may just not know of them any more
                self._gone.update(self._returned)
            self._returned, self._run = {}, board.run
            self._gone.update(missing)  # it did not say that they recovered
            missing = {}
        self._lasting = missing | going

    def _history_read(self, board, error) -> None:
        self.history_failed = error is not None
        if error is None:
            self._record_run(board)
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
            self._record_run(board)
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
        """The urgent ones nobody watches any more and the owner has not seen: of an account that was left, and those of the
        account on screen whose engine was replaced or no longer lists them."""
        book, left, gone = self._book_key(), {}, dict(self._gone)
        for engine in self._left.values():
            (gone if engine.book == book else left).update((row.notice_id, row) for row in engine.rows)
            gone.update((row.notice_id, row) for row in engine.gone)
        rows = ((row for row in left.values() if row.notice_id not in gone), gone.values())
        return tuple(tuple(row for row in part if row.level == URGENT and row.notice_id not in self._acknowledged) for part in rows)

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
        notices = self.notices()
        toasts = self.rules.take(notices)
        if not self.windows_enabled:
            self._queue.clear()
            return
        self._queue.update(notices, toasts)
        if self._queue and now >= self._next_toast:
            self._next_toast = now + TOAST_GAP_SECONDS
            self._send(self._queue.take())

    def _exit_advice(self, notice, text):
        if (
            notice.code not in ('EXIT_UNFILLED', 'EXIT_PARTLY_FILLED', 'EXIT_UNSENT', 'EXIT_OVERDUE')
            or notice.ended_at is not None
            or notice.position != 'YES'
            or notice.action_code not in ('CHECK_EXIT_ORDER', 'CLOSE_AT_BROKER')
            or not self.board
            or self.board.state != 'RECORDING'
            or notice not in self.board.notices
            or self._trouble(('', ''), False)
            or not self._engine
            or self._screen_engine() != self._engine
        ):
            return text
        from desktop_app.features.trading.manual_intents import scope_matches
        from desktop_app.features.trading.manual_presenter import strategy_for, working_exit

        state = self.window.state
        manual, connection = state.manual, state.sinopac_connection
        if (
            not scope_matches(state, manual.scope)
            or not self.window._engine_reachable
            or 'engine_fault' in state.automatic.reasons
            or not state.reconciliation_verified
            or connection.environment is not state.environment
            or connection.phase != 'CONNECTED'
            or connection.error_code
            or not manual.confirmed
            or manual.capital is None
            or not manual.can_mutate
            or manual.pending
            or (manual.scope.connection_generation, manual.scope.connection_revision) != (connection.generation, connection.revision)
        ):
            return text

        # The engine-wide subject identifies an instrument, not an account or lot.
        # Never infer ownership from just the lots that could be closed here.
        instrument_id, _, remaining = notice.subject.partition(' ')
        lots = [lot for lot in state.positions if lot.instrument_id == instrument_id and lot.quantity > 0]
        if len(lots) != 1:
            return text
        lot = lots[0]
        if lot.account_ref != state.account_ref or lot.strategy_id == manual.book_id or not strategy_for(state, lot):
            return text
        if remaining:
            quantity, slash, total = remaining.partition('/')
            if quantity != str(lot.quantity) or not slash or not total.isascii() or not total.isdigit() or int(total) <= lot.quantity:
                return text
        instruments = [item for item in manual.instruments if item.instrument_id == instrument_id]
        if len(instruments) != 1:
            return text
        instrument = instruments[0]
        if (
            not instrument.tradable
            or instrument.bid is None
            or instrument.ask is None
            or not 0 < instrument.bid <= instrument.ask
            or instrument.quote_at is None
            or instrument.quote_at.utcoffset() is None
            or not 0 <= (self.now() - instrument.quote_at).total_seconds() <= 30
        ):
            return text
        order, reason = working_exit(state, lot)
        if order or (not reason and 0 < lot.quantity <= lot.sellable_quantity):
            fallback = action_text(notice.action_code)
            return text.replace(fallback, ui_text('m13.notice_exit') + fallback, 1)
        return text

    def _send(self, toast: Toast) -> None:
        if not toast.recovered:
            notice = next((row for row in self.notices() if row.notice_id == toast.notice_id), None)
            if notice:
                toast = replace(toast, body=self._exit_advice(notice, toast.body))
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

    def set_alert_windows_enabled(self, enabled: bool) -> str:
        """'' when saved, 'session' when there is nowhere to save it, 'failed' when saving failed."""
        self.alert_windows_enabled = enabled
        if self._save_alert is None:
            return 'session'
        try:
            self._save_alert([] if enabled else [_OFF])
        except (OSError, ValueError) as error:
            logger.error('alert notification setting not saved (%s)', type(error).__name__)
            return 'failed'
        return ''

    def send_alert_toasts(self, messages: tuple[str, ...]) -> None:
        """Send price-alert Windows notifications through the existing tray toaster without touching feedback_bar."""
        if not self.alert_windows_enabled or self._stopped:
            return
        title = ui_text('alert.toast_title')
        for message in messages:
            if not message:
                continue
            try:
                sent = self.toaster.send(Toast(title, message, urgent=False))
            except Exception as error:
                logger.error('Windows alert notification failed (%s)', type(error).__name__)
                sent = False
            if not sent:
                logger.warning('Windows alert notification not delivered')

    # ---- The screen.

    def render(self) -> None:
        notices = self.notices()
        self._render_entries(notices)
        if self.dialog.isVisible():
            self._render_dialog(notices)
        self._render_summary()
        if getattr(self.window, 'overview_conclusion', None) is not None:
            refresh_context_header(self.window, self.window.state)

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
        dialog.list.show_notices(shown, self._out_of_sight(), self._exit_advice)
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
