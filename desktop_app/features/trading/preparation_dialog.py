"""Opens the preparation of today's automatic trading (M12-D). The overview only calls this one function.

The dialog shows what the engine found and sends what the owner pressed. The engine proves everything again by itself.
It is not modal: the button that stops all new entries stays within reach.
"""

from dataclasses import replace
from threading import Thread

from PySide6.QtCore import QTimer, Qt
from PySide6.QtWidgets import QDialog, QFormLayout, QGroupBox, QHBoxLayout, QLabel, QScrollArea, QVBoxLayout, QWidget

from desktop_app.features.trading.trading_page import position_time
from desktop_app.features.trading.widgets import button, fit_available_screen
from desktop_app.strings.catalog import ui_text
from quantlab.trading.application.contracts import PreparationConfirm, UiAction, UiCommand
from quantlab.trading.domain.models import Environment, Market

ITEMS = {
    'automatic': 'prepare.item.automatic',
    'connection': 'prepare.item.connection',
    'account': 'prepare.item.account',
    'permission': 'prepare.item.permission',
    'market': 'prepare.item.market',
    'service': 'prepare.item.service',
    'reconciliation': 'prepare.item.reconciliation',
    'settings': 'prepare.item.settings',
    'today': 'prepare.item.today',
    'orders': 'prepare.item.orders',
    'loss': 'prepare.item.loss',
    'baseline': 'prepare.item.baseline',
    'strategy': 'prepare.item.strategy',
    'evidence': 'prepare.item.evidence',
    'state': 'prepare.item.state',
    'manual': 'prepare.item.manual',
}
LOCKS = {
    'account_daily_loss_limit': 'prepare.lock.account_daily_loss_limit',
    'research_model_daily_loss_limit': 'prepare.lock.research_model_daily_loss_limit',
}
WORKING = {
    UiAction.PREPARE_AUTOMATIC: 'prepare.checking',
    UiAction.CONFIRM_AUTOMATIC: 'prepare.confirming',
    UiAction.CLEAR_STATE_CONFLICT: 'prepare.clearing',
}


# The facade answers a lost connection and a time-out with these: the engine may have done it all the same.
UNCERTAIN = ('outcome_unknown', 'operation_failed')


class _Request:
    """One command on a thread of its own, which touches no widget. The dialog looks for the answer.

    A daemon: a window that is closed meanwhile neither waits for the answer nor destroys a thread that still runs.
    """

    def __init__(self, facade, command):
        self.facade, self.command, self.receipt = facade, command, None
        self.thread = Thread(target=self._run, name='markauto-preparation', daemon=True)

    def _run(self) -> None:
        try:
            # The token names what the owner saw, so the version may be the newest one: the engine writes several events a minute.
            command = replace(self.command, expected_version=self.facade.snapshot().version)
            self.receipt = self.facade.execute(command)
        except Exception:
            self.receipt = None  # no answer; the dialog says that the outcome is not known


def open_preparation(window) -> None:
    dialog = window.findChild(PreparationDialog)
    if dialog is None:
        dialog = PreparationDialog(window)
    dialog.show()
    fit_available_screen(dialog)
    dialog.raise_()
    dialog.activateWindow()
    dialog.prepare()


def _plain(name: str, text: str = '') -> QLabel:
    widget = QLabel(text)
    widget.setObjectName(name)
    widget.setTextFormat(Qt.TextFormat.PlainText)
    widget.setWordWrap(True)
    widget.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
    return widget


class PreparationDialog(QDialog):
    def __init__(self, window):
        super().__init__(window)
        self.window_, self.view, self.request, self.scope = window, None, None, None
        self.note = ''  # the result of a clearing, kept above the check that follows it
        self.setObjectName('preparation_dialog')
        self.setWindowTitle(ui_text('prepare.title'))
        self.resize(640, 560)
        root = QVBoxLayout(self)
        root.addWidget(_plain('preparation_intro', ui_text('prepare.intro')))
        self.status = _plain('preparation_status')
        root.addWidget(self.status)
        content = QWidget()
        body = QVBoxLayout(content)
        self.items, self.items_layout = self._group('preparation_items', 'prepare.items', body, QFormLayout)
        self.locks, self.locks_layout = self._group('preparation_locks', 'prepare.locks', body)
        self.stuck, self.stuck_layout = self._group('preparation_stuck', 'prepare.stuck', body)
        self.conflict, conflict_layout = self._group('preparation_conflict', 'prepare.conflict', body)
        self.conflict_text = _plain('preparation_conflict_text')
        conflict_layout.addWidget(self.conflict_text)
        self.clear_button = button('prepare.conflict_clear', 'preparation_clear_conflict', role='danger')
        self.clear_button.clicked.connect(self.clear_conflict)
        conflict_layout.addWidget(self.clear_button, alignment=Qt.AlignmentFlag.AlignLeft)
        body.addStretch()
        area = QScrollArea()
        area.setWidgetResizable(True)
        area.setWidget(content)
        root.addWidget(area, 1)
        footer = QHBoxLayout()
        self.again = button('prepare.again', 'preparation_again')
        self.again.clicked.connect(self.prepare)
        close = button('prepare.close', 'preparation_close')
        close.clicked.connect(self.close)
        self.confirm_button = button('prepare.confirm', 'preparation_confirm', role='primary')
        self.confirm_button.setAutoDefault(False)
        self.confirm_button.clicked.connect(self.confirm)
        footer.addWidget(self.again)
        footer.addStretch()
        footer.addWidget(close)
        footer.addWidget(self.confirm_button)
        root.addLayout(footer)
        close.setDefault(True)
        self.answer = QTimer(self)
        self.answer.setInterval(50)
        self.answer.timeout.connect(self._look_for_answer)
        self._render()

    @staticmethod
    def _group(name, title, body, layout=QVBoxLayout):
        group = QGroupBox(ui_text(title))
        group.setObjectName(name)
        body.addWidget(group)
        return group, layout(group)

    def _current_scope(self):
        state = self.window_.state
        return state.context_id, state.context_epoch, state.environment, state.account_ref

    def _text(self, code: str) -> str:
        texts = self.window_.strategy_error_texts
        return ' '.join(texts.get(code) or texts.get('operation_failed') or (ui_text('watch.unknown'),))

    def _account(self, reference: str) -> str:
        """As the settings page calls it. The reference is all there is while the connection has not listed the accounts."""
        account = next((row for row in self.window_.state.sinopac_connection.accounts if row.alias == reference), None)
        if account is None:
            return reference
        return ui_text('m2.connection.stock' if account.market is Market.STOCK else 'm2.connection.futures') + ' ' + account.label

    def prepare(self) -> None:
        self._send(UiAction.PREPARE_AUTOMATIC)

    def confirm(self) -> None:
        if self.view is not None and self.view.ready:
            self._send(UiAction.CONFIRM_AUTOMATIC, PreparationConfirm(self.view.token, True))

    def clear_conflict(self) -> None:
        """A question of its own, with cancel as its default. It never resumes anything."""
        view = self.view
        if view is None or view.conflict != 'CLEARABLE' or not self.window_._confirm(ui_text('prepare.conflict_confirm')):
            return
        if view is self.view:
            self._send(UiAction.CLEAR_STATE_CONFLICT, PreparationConfirm(view.token, True))

    def _send(self, action: UiAction, form: PreparationConfirm | None = None) -> None:
        if self.request is not None:
            return
        scope = self._current_scope()
        if scope[2] is not Environment.BROKER_SIMULATION:
            self.view = None
            self._render(ui_text('m2t.orders_disabled' if scope[2] is Environment.LIVE else 'prepare.simulation_only'))
            return
        if form is not None and scope != self.scope:
            self.view = None
            self._render(ui_text('prepare.moved_look'))
            return
        self.scope = scope
        if action is not UiAction.PREPARE_AUTOMATIC:
            self.note = ''
        state = self.window_.state
        command = UiCommand(action, state.version, context_id=state.context_id, context_epoch=state.context_epoch if state.contexts else None, preparation=form)
        self.request = _Request(self.window_.facade, command)
        self._render(ui_text(WORKING[action]))
        self.request.thread.start()
        self.answer.start()

    def _look_for_answer(self) -> None:
        request = self.request
        if request is None or request.thread.is_alive():
            return
        self.answer.stop()
        self.request, self.view = None, None
        action, receipt = request.command.action, request.receipt
        if self.scope != self._current_scope():
            message = ui_text('prepare.moved_look' if action is UiAction.PREPARE_AUTOMATIC else 'prepare.moved')
        elif receipt is None or not receipt.accepted and receipt.code in UNCERTAIN:
            message = ui_text('prepare.unanswered')
        elif not receipt.accepted:
            message = self._text(receipt.code)
        elif action is UiAction.PREPARE_AUTOMATIC:
            self.view, message = receipt.preparation, ''
        elif action is UiAction.CONFIRM_AUTOMATIC:
            message = ui_text('prepare.resumed')
        else:
            self.note = message = ui_text('prepare.conflict_cleared').format(receipt.reference)
        self._render(message)
        if self.note and action is UiAction.CLEAR_STATE_CONFLICT:
            self.prepare()

    def _status(self, message: str) -> str:
        view = self.view
        if message or view is None:
            return message
        failed = sum(row.state not in ('PASS', 'WARN') for row in view.items)
        warned = sum(row.state == 'WARN' for row in view.items)
        if not view.ready:
            result = ui_text('prepare.not_ready').format(failed)
        else:
            result = ui_text('prepare.ready_warned').format(warned) if warned else ui_text('prepare.ready')
        return result + ' ' + ui_text('prepare.checked_at').format(position_time(view.checked_at.isoformat()))

    def _render(self, message: str = '') -> None:
        view, idle = self.view, self.request is None
        status = self._status(message)
        self.status.setText(status if not self.note or self.note == status else self.note + '\n' + status)
        for layout in (self.items_layout, self.locks_layout, self.stuck_layout):
            while layout.count():
                layout.takeAt(0).widget().deleteLater()
        items = sorted(view.items, key=lambda row: row.state == 'PASS') if view is not None else ()  # what needs work comes first
        for index, row in enumerate(items):
            text = ui_text('prepare.passed')
            if row.state != 'PASS':
                account = ui_text('prepare.account').format(self._account(row.account_ref)) if row.account_ref else ''
                subject = ui_text('prepare.strategy').format(row.subject) if row.subject else ''
                heading = {'FAIL': 'prepare.failed', 'WARN': 'prepare.warning'}.get(row.state, 'prepare.unknown')
                text = ui_text(heading) + account + subject + '\n' + self._text(row.code)
                if row.key == 'evidence':
                    remedy = {'FAIL': 'prepare.evidence_remedy', 'WARN': 'prepare.evidence_held'}.get(row.state, 'prepare.evidence_retry')
                    text += '\n' + ui_text(remedy)
                    if row.state == 'WARN' and row.code.startswith('daily_signal_'):  # the signal exit reads the same data
                        text += '\n' + ui_text('prepare.evidence_no_signal_exit')
            elif row.code:
                text = text + '\n' + self._text(row.code)
            label = _plain(f'preparation_item_{row.key}', text)
            label.setAccessibleName(ui_text(ITEMS[row.key]) + ' ' + text)
            self.items_layout.addRow(_plain(f'preparation_caption_{index}', ui_text(ITEMS[row.key])), label)
        locks = view.old_loss_locks if view is not None else ()
        for code in locks:
            self.locks_layout.addWidget(_plain('preparation_lock_' + code, ui_text(LOCKS[code])))
        if locks:
            self.locks_layout.addWidget(_plain('preparation_locks_note', ui_text('prepare.locks_note')))
        stuck = view.stuck_exits if view is not None else ()
        for index, row in enumerate(stuck):
            lines = (
                ui_text('prepare.stuck_row').format(f'{row.trade_date:%Y/%m/%d}', row.instrument_id),
                self._text(row.ledger_code),
                self._text(row.broker_code),
                ui_text('prepare.stuck_settled') if row.settled_by_reconciliation else ui_text('prepare.stuck_open'),
            )
            self.stuck_layout.addWidget(_plain(f'preparation_stuck_{index}', '\n'.join(lines)))
        conflict = view.conflict if view is not None else 'NONE'
        clearable = conflict == 'CLEARABLE'
        self.conflict_text.setText(ui_text('prepare.conflict_clearable') if clearable else self._text(view.conflict_code) if conflict == 'BLOCKED' else '')
        self.items.setVisible(view is not None)
        self.locks.setVisible(bool(locks))
        self.stuck.setVisible(bool(stuck))
        self.conflict.setVisible(conflict != 'NONE')
        self.clear_button.setVisible(clearable)
        self.clear_button.setEnabled(idle and clearable)
        self.again.setEnabled(idle)
        ready = idle and view is not None and view.ready
        self.confirm_button.setEnabled(ready)
        self.confirm_button.setToolTip('' if ready else ui_text('prepare.confirm_hint'))
