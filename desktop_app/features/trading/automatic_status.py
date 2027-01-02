"""Automatic execution facts and explicit reconcile-then-resume controls."""

from dataclasses import replace
from time import monotonic

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QFormLayout, QGroupBox, QHBoxLayout, QLabel, QVBoxLayout, QWidget

from desktop_app.features.trading.auto_preflight import REFRESH_SECONDS
from desktop_app.features.trading.conclusion import automatic_status, automatic_text, engine_status, faulted, next_action_text, shown_reasons
from desktop_app.features.trading.flow_layout import FlowLayout
from desktop_app.features.trading.labels import state_label
from desktop_app.features.trading.shell_parts import WholeOrNothingLabel
from desktop_app.features.trading.trading_page import confirm_trading_action, order_trading_focus, position_time
from desktop_app.features.trading.trading_page_state import engine_warning, explain, short_warning, stop_warning
from desktop_app.features.trading.widgets import button
from desktop_app.features.trading.daily_execution import DailyExecution
from desktop_app.strings.catalog import ui_text
from quantlab.trading.application.contracts import UiAction
from quantlab.trading.domain.models import Environment

_PASSING_ANSWER_SECONDS = 10.0
_KNOWN_STATES = ('RUNNING', 'WAITING_SESSION', 'PAUSED_WAITING_RESUME')
_PREVIEW_SECONDS = 3 * REFRESH_SECONDS  # two renewals may be missed (typing pauses them) before a preview expires


def error_next(code, window):
    return ' '.join(window.strategy_error_texts.get(code, (ui_text('watch.unknown'), ui_text('u4.reconcile_first'))))


def plain_label(name):
    widget = QLabel()
    widget.setObjectName(name)
    widget.setTextFormat(Qt.TextFormat.PlainText)
    widget.setWordWrap(True)
    return widget


class AutomaticControls:
    def __init__(self, window, header):
        self.window = window
        self.reconciled_scope = None
        self.summary, self.answer, self.answer_scope = '', '', None  # the general notice is in a dialog that is usually closed
        self.asked, self.answered_at = None, 0.0  # the scope a reconciliation waits for, while the window is busy
        self.preview = None  # (scope, view): the read-only checklist, shown only while the day has no recorded one
        self.preview_at = None  # when it arrived; one that nobody renewed stops counting
        self.header = WholeOrNothingLabel(keep_short=True)  # the narrowest bar shortens this line before it cuts a badge
        self.header.setObjectName('automatic_header_status')
        self.header.setTextFormat(Qt.TextFormat.PlainText)
        self.header.setMaximumWidth(300)
        self.header.setMaximumHeight(48)
        header.addWidget(self.header)
        self.header_resume = button('u4.auto_resume', 'header_auto_resume')
        self.header_resume.clicked.connect(self.resume)
        header.addWidget(self.header_resume)
        self.stop = button('u4.stop_all', 'persistent_stop_all')
        self.stop.setProperty('role', 'danger')
        self.stop.setToolTip(ui_text('u4.stop_semantics'))
        self.stop.clicked.connect(lambda: confirm_trading_action(window, UiAction.STOP_NEW))
        header.addWidget(self.stop)  # last: the right-most control of the top bar
        overview = window.pages.widget(0).widget().layout()
        cards = QGroupBox(ui_text('ux2.figures'))
        cards.setObjectName('overview_figures')
        card_layout = FlowLayout(spacing=36)
        cards.setLayout(card_layout)
        self.cards = [plain_label('overview_key_' + key) for key in ('pnl', 'strategies', 'positions', 'next_action')]
        for index in (0, 2, 1, 3):  # read as: profit, positions, strategies, next action
            self.cards[index].setWordWrap(False)
            card_layout.addWidget(self.cards[index])
        overview.insertWidget(overview.indexOf(window.overview_conclusion) + 1, cards)
        self.panels = []
        self.resume_reasons = []
        self.drawn_reachable = True  # whether the engine answered when this was last drawn
        self.daily_panels = []
        for index, name in ((0, 'overview'), (3, 'trading')):
            group = QGroupBox(ui_text('u4.automatic'))
            layout = QVBoxLayout(group)
            status, evaluations = plain_label(name + '_automatic_status'), plain_label(name + '_automatic_evaluations')
            layout.addWidget(status)
            layout.addWidget(evaluations)
            controls = QHBoxLayout()
            reconcile = button('u4.auto_reconcile', name + '_auto_reconcile')
            resume = button('u4.auto_resume', name + '_auto_resume')
            reconcile.clicked.connect(self.reconcile)
            resume.clicked.connect(self.resume)
            controls.addWidget(reconcile)
            controls.addWidget(resume)
            layout.addLayout(controls)
            reason = plain_label(name + '_auto_resume_reason')
            self.resume_reasons.append(reason)
            layout.addWidget(reason)
            daily = DailyExecution(window, name)
            layout.addWidget(daily)
            self.daily_panels.append(daily)
            if index == 0:
                # The full table belongs to the trading page; the overview says it in the conclusion line.
                overview.insertWidget(overview.count() - 1, group)
                group.hide()
            else:
                page = window.pages.widget(index).widget().layout()
                page.insertWidget(page.indexOf(window.trading_advanced), group)
            self.panels.append((status, evaluations, reconcile, resume))
        self._preflight()
        order_trading_focus(window, self)

    @staticmethod
    def scope(state):
        return state.context_id, state.context_epoch, state.environment, state.account_ref, state.trading_day

    def _preflight(self):
        group = QGroupBox(ui_text('u4.preflight'))
        group.setObjectName('overview_preflight')
        layout = self.preflight_layout = QFormLayout(group)
        head = QHBoxLayout()
        self.preflight_summary = plain_label('preflight_summary')
        head.addWidget(self.preflight_summary, 1)
        layout.addRow(head)
        self.checks = {}
        for key, caption in (
            ('connection', ui_text('u4.check_connection')),
            ('account', ui_text('u4.check_account')),
            ('permission', ui_text('u4.check_permission')),
            ('ca', ui_text('u4.check_ca')),
            ('market', ui_text('u4.check_market')),
            ('service', ui_text('u4.check_service')),
            ('reconciliation', ui_text('u4.check_reconciliation')),
        ):
            self.checks[key] = plain_label('preflight_' + key)
            layout.addRow(caption, self.checks[key])
        self.reminder = plain_label('keep_computer_on_reminder')
        self.reminder.setText(ui_text('u4.keep_on'))
        layout.addRow(self.reminder)
        self.preview_note = plain_label('preflight_preview_note')
        self.preview_note.setText(ui_text('preflight.preview_note'))
        self.preview_note.hide()
        layout.addRow(self.preview_note)
        check = button('u4.check_now', 'check_preflight')
        check.clicked.connect(self.check)
        head.addWidget(check)
        self.check_button = check
        overview = self.window.pages.widget(0).widget().layout()
        overview.insertWidget(overview.indexOf(self.window.dashboard.pending_section) + 1, group)
        QWidget.setTabOrder(self.window.issue_details, check)
        QWidget.setTabOrder(check, self.window.overview_stop)

    def check(self):
        self.window.command(UiAction.CHECK_PREFLIGHT, account_ref=self.window.state.account_ref)

    def reconcile(self):
        """The state is read every second, so the window is often busy; the request then follows instead of being dropped."""
        window = self.window
        running = window._operation.command.action if window._operation is not None and window._operation.command is not None else None
        if running is UiAction.AUTO_RECONCILE:
            return  # that one answers this press as well
        if running is UiAction.AUTO_RESUME:  # reconciling pauses again what is being resumed
            self._show_answer(self._refusal('automatic_request_not_sent'))
            return
        self.reconciled_scope = None
        self.asked = self.scope(window.state) if window._operation is not None or window._priority_operation is not None else None
        if self.asked is None:
            window.command(UiAction.AUTO_RECONCILE)
        self._show_answer(ui_text('v2.working'))

    def operation_finished(self):
        if self.drawn_reachable != self.window._engine_reachable:
            self.render(self.window.state)  # no new state arrives while the engine does not answer
        if self.window._closing_window:
            return
        asked, self.asked = self.asked, None
        if asked is None:
            return
        if asked == self.scope(self.window.state):
            self.reconcile()  # or it goes on waiting, when the other of the two operations still runs
        else:  # another account or day by now: the press is over, and what ran before it must not read as its answer
            before, refusal = self.window.feedback_bar.text, self._refusal('automatic_request_not_sent')
            self._show_answer(refusal)
            if before:
                self.window.feedback_bar.show_message(before + ' ' + refusal)

    def _refusal(self, code):
        texts = self.window.strategy_error_texts
        return ' '.join(texts.get(code) or texts.get('operation_failed', (ui_text('watch.unknown'),)))

    def _show_answer(self, text, state=None):
        self._set_answer(text)
        self.answer_scope, self.answered_at = self.scope(state or self.window.state), monotonic()
        self._show_summary()

    def _set_answer(self, text):
        """The answer is also shown on the open page; its panel may be on another one."""
        previous, self.answer = self.answer, text
        bar = self.window.feedback_bar
        if text:
            bar.show_message(text)
        elif previous and bar.text == previous:
            bar.show_message('')

    def _show_summary(self):
        for label, _, _, _ in self.panels:
            label.setText('\n'.join(part for part in (self.summary, self.answer) if part))

    def failed(self, command):
        """The engine gave no answer at all."""
        if command is not None and command.action in (UiAction.AUTO_RECONCILE, UiAction.AUTO_RESUME):
            self._show_answer(ui_text('v2.connection_failed'))

    def preview_scope(self, state):
        # The connection phase is part of it: a preview read before the connection changed describes another situation.
        return state.context_id, state.context_epoch, state.environment, state.account_ref, state.trading_day, state.sinopac_connection.phase

    def received(self, command, state, receipt):
        if command is not None and command.action is UiAction.PREVIEW_PREFLIGHT:
            fresh = receipt is not None and receipt.accepted and receipt.preflight is not None
            # A refused preview must not leave the previous answer on screen as if it were current.
            self.preview = (
                (
                    (state.context_id, state.context_epoch, state.environment, command.account_ref, state.trading_day, state.sinopac_connection.phase),
                    receipt.preflight,
                )
                if fresh
                else None
            )
            self.preview_at = monotonic() if fresh else None
        if command is not None and command.action is UiAction.AUTO_RECONCILE:
            self.reconciled_scope = self.scope(state) if receipt is not None and receipt.accepted and state.reconciliation_verified else None
        if command is not None and command.action in (UiAction.AUTO_RECONCILE, UiAction.AUTO_RESUME) and receipt is not None:
            if not receipt.accepted:
                text = self._refusal(receipt.code)
            elif command.action is UiAction.AUTO_RESUME:
                text = ''
            else:
                text = ui_text('v2.event_reconciled') if self.reconciled_scope is not None else self._refusal('manual_account_observation_required')
            self._show_answer(text, state)

    def resume(self):
        window, state = self.window, self.window.state
        if state.environment is Environment.LIVE:
            window._feedback(ui_text('m2t.orders_disabled'))
            return
        if self.reconciled_scope != self.scope(state) or not state.reconciliation_verified:
            window._feedback(ui_text('u4.reconcile_first'))
            return
        stamp = (*self.scope(state), state.version)
        if not window._confirm(ui_text('u4.resume_confirm')):
            return
        if stamp != (*self.scope(window.state), window.state.version):
            window._feedback(ui_text('v2.state_conflict'))
            return
        if window._operation is not None or window._priority_operation is not None:
            self._show_answer(self._refusal('automatic_request_not_sent'))  # and never later on its own
            return
        self.reconciled_scope = None
        window.command(UiAction.AUTO_RESUME)

    def checklist(self, state):
        """(view, previewing): today's recorded checklist, or else the current read-only preview of this situation."""
        recorded = next((item for item in state.preflight if item.account_ref == state.account_ref and item.trade_date.isoformat() == state.trading_day), None)
        if recorded is not None:
            return recorded, False
        if self.preview_at is not None and monotonic() - self.preview_at > _PREVIEW_SECONDS:
            self.preview, self.preview_at = None, None
        if self.preview is not None and self.preview[0] == self.preview_scope(state):
            return self.preview[1], True
        return None, False

    def render(self, state):
        values = (
            (
                ui_text('dashboard.today.net_pnl'),
                f'{state.daily_pnl:,.2f}' if state.financial_facts_verified and state.daily_pnl is not None else ui_text('watch.unknown'),
            ),
            (ui_text('u4.active_strategies'), str(sum(item.state == 'ACTIVE' for item in state.strategies))),
            (
                ui_text('u4.position_count'),
                str(sum(bool(item.quantity) for item in state.positions)) if state.financial_facts_verified else ui_text('watch.unknown'),
            ),
            (ui_text('ux2.figure.next_action'), next_action_text(state)),
        )
        for card, (caption, value) in zip(self.cards, values):
            card.setText(caption + '\n' + value)
            card.setAccessibleName(card.text())
        paused = state.automatic.state == 'PAUSED_WAITING_RESUME'
        if state.environment is Environment.LOCAL:
            # The automatic pause state belongs to the broker-simulation engine; its restart pause is stale on the local engine.
            short = engine_status(state)
            status = ui_text('dashboard.status.engine').format(short)
            reasons = '\n'.join(state.issues)
            explanation = state.issues[0] if state.issues else ''
        else:
            status, short = automatic_status(state.automatic)
            reasons = '\n'.join(error_next(code, self.window) for code in shown_reasons(state.automatic))
            explanation = self.window.strategy_error_texts.get(state.automatic.reasons[0], (ui_text('watch.unknown'), ''))[0] if state.automatic.reasons else ''
        self.drawn_reachable = self.window._engine_reachable
        warning = engine_warning(self.window, state)
        if warning and not faulted(state.automatic):
            status, short, explanation = ui_text('ux2.unknown_state'), ui_text('ux2.unknown_state'), warning
        # One short status in the bar; the sentence that explains it is already in the cards below and in the tooltip.
        first_line = explanation.splitlines()[0] if explanation else ''
        self.header.setText(status)
        self.header.set_short(short)
        self.header.setToolTip('\n'.join(part for part in (status, first_line, reasons) if part))
        self.header.setAccessibleName(status + ' ' + first_line + ' ' + reasons)
        self.stop.setText(ui_text('m2t.live_stop') if state.environment is Environment.LIVE else ui_text('u4.stop_all'))
        usual = ui_text('m2t.live_stop_hint' if state.environment is Environment.LIVE else 'u4.stop_semantics')
        explain(self.stop, stop_warning(self.window, state) or usual)
        evaluations = state.automatic.evaluations
        if evaluations:
            last = max(evaluations, key=lambda item: item.evaluated_at)
            result = (
                error_next(last.code, self.window)
                if last.code
                else state_label(last.order_result.value)
                if last.order_result is not None
                else ui_text('u4.no_order')
            )
            details = ui_text('u4.evaluation').format(
                position_time(last.evaluated_at.isoformat()),
                position_time(last.next_evaluation_at.isoformat()) if last.next_evaluation_at is not None else ui_text('watch.unknown'),
                result,
            )
        else:
            details = ui_text('u4.no_evaluation')
        live = state.environment is Environment.LIVE
        can_resume = not live and paused and state.reconciliation_verified and self.reconciled_scope == self.scope(state)
        resume_hint = warning or self._resume_hint(state, can_resume)
        # The AUTO_* commands exist only on the broker-simulation engine; the local engine is reconciled and resumed
        # from the strategy controls ("對帳並查看異常" / "對帳後恢復新倉"), so these buttons would only be refused there.
        broker = state.environment is not Environment.LOCAL
        self.header_resume.setVisible(broker)
        self.header_resume.setEnabled(can_resume)
        explain(self.header_resume, resume_hint)
        stale = warning if warning and not faulted(state.automatic) else ''
        self.summary = '\n'.join(part for part in (status, stale, reasons) if part)
        if self.answer_scope != self.scope(state):
            self._set_answer('')
        elif (
            self.answer in (ui_text('v2.connection_failed'), self._refusal('automatic_request_not_sent'))
            and monotonic() - self.answered_at >= _PASSING_ANSWER_SECONDS
        ):
            self._set_answer('')  # the engine is back
        elif self.answer == ui_text('v2.event_reconciled') and not state.reconciliation_verified:
            self._set_answer('')
        self._show_summary()
        open_question = paused or state.automatic.state not in _KNOWN_STATES
        for reason in self.resume_reasons:
            reason.setText(short_warning(self.window, state) or resume_hint)
            reason.setVisible(broker and (bool(warning) or live or (open_question and not can_resume)))
        for _, evaluation, reconcile, resume in self.panels:
            evaluation.setText(details)
            reconcile.setVisible(broker)
            resume.setVisible(broker)
            resume.setEnabled(can_resume)
            explain(resume, resume_hint)
            explain(reconcile, warning or ui_text('ux2.trading.auto_reconcile_hint'))
        view, previewing = self.checklist(state)
        self.preview_note.setVisible(previewing)
        rows = {item.key: item for item in view.checks} if view is not None else {}
        failed = 0
        for key, label in self.checks.items():
            row = rows.get(key)
            text = (
                ui_text('u4.not_checked')
                if row is None
                else ui_text('u4.not_required')
                if row.state == 'NOT_REQUIRED'
                else ui_text('u4.passed')
                if row.state == 'PASS'
                else error_next(row.code, self.window)
            )
            label.setText(text)
            failing = row is not None and row.state not in ('PASS', 'NOT_REQUIRED')
            self.preflight_layout.setRowVisible(label, failing)  # only what did not pass is opened up
            failed += failing
        self._summarize_checklist(view if rows else None, failed)
        self.check_button.setEnabled(bool(state.account_ref))
        for daily in self.daily_panels:
            daily.render(state)
        if self.window.style_automatic_controls is not None:
            uncertain = stale or (broker and state.automatic.state not in _KNOWN_STATES)
            # The styles know three states and paint any other one as going well.
            shown = replace(state, automatic=replace(state.automatic, state='PAUSED_WAITING_RESUME')) if uncertain else state
            self.window.style_automatic_controls(self.window, shown)

    @staticmethod
    def _resume_hint(state, can_resume):
        """Why the automatic run can or cannot be resumed now, while the engine answers and has no fault."""
        if state.environment is Environment.LIVE:
            return ui_text('m2t.orders_disabled')
        if can_resume:
            return ui_text('ux2.trading.auto_resume_ready')
        if state.automatic.state == 'PAUSED_WAITING_RESUME':
            return ui_text('u4.reconcile_first')
        if state.automatic.state == 'WAITING_SESSION':
            return ui_text('u4.daily_pending')
        if state.automatic.state == 'RUNNING':
            return ui_text('ux2.trading.auto_running')
        automatic_text(state.automatic.state)  # logs the code this version does not know
        return ui_text('ux2.trading.auto_unknown')

    def _summarize_checklist(self, view, failed):
        passed = view is not None and not failed and not view.blocked_today
        if view is None:
            text = ui_text('ux2.preflight.missing')
        elif failed:
            text = ui_text('ux2.preflight.failed').format(failed)
        else:
            text = ui_text('ux2.preflight.passed') if passed else ui_text('ux2.item.blocked_today')
        self.preflight_summary.setText(text)
        self.preflight_summary.setAccessibleName(text)
        self.preflight_summary.setToolTip(ui_text('u4.keep_on') if passed else '')
        self.reminder.setVisible(not passed)
