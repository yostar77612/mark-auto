"""Modeless owner review of an engine-owned ledger correction; there is no order action here."""

from datetime import UTC, datetime
from decimal import Decimal, DecimalException, localcontext
from math import ceil
from ntpath import basename
from threading import Thread
from time import monotonic

from PySide6.QtCore import QTimer, Qt
from PySide6.QtWidgets import QCheckBox, QDialog, QHBoxLayout, QLabel, QLineEdit, QRadioButton, QScrollArea, QVBoxLayout, QWidget

from desktop_app.features.trading.ledger_correction_entry import scope, selection
from desktop_app.features.trading.preparation_dialog import open_preparation
from desktop_app.features.trading.widgets import button, fit_available_screen
from desktop_app.strings.catalog import ui_text
from quantlab.trading.application.contracts import UiAction, UiCommand
from quantlab.trading.application.ledger_correction_contracts import CorrectionForm
from quantlab.trading.application.notice_contracts import reduction
from quantlab.trading.domain.models import Side
from quantlab.trading.domain.validation import DomainError, decimal_value

SURVEY, CONFIRM = UiAction.SURVEY_LEDGER_CORRECTION, UiAction.CONFIRM_LEDGER_CORRECTION


def _line(name):
    label = QLabel()
    label.setObjectName(name)
    label.setTextFormat(Qt.TextFormat.PlainText)
    label.setWordWrap(True)
    label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
    return label


def _price(view, text):
    try:
        price = Decimal(text.strip())
        decimal_value(price, 'price', positive=True)
        with localcontext() as context:
            context.prec = 100
            tick = next((b.tick for b in view.price_bands if b.lower <= price and (b.upper is None or price < b.upper)), view.tick_size)
            return price if not price % tick else None
    except (DomainError, DecimalException):
        return None


def _gross(view, price):
    with localcontext() as context:
        context.prec = 100
        values = {lot.lot_id: lot for lot in view.lots}
        trades = [(values[row.lot_id], row.filled, row.average_price) for row in view.claims if row.filled]
        if not view.claims:
            trades = [(lot, lot.quantity, price) for lot in view.lots]
        return sum((value - lot.entry_price) * quantity * lot.multiplier * (1 if lot.direction is Side.BUY else -1) for lot, quantity, value in trades)


def _preview_matches(state, instrument, view):
    if (
        not view
        or not isinstance(view.token, str)
        or len(view.token) != 32
        or any(c not in '0123456789abcdef' for c in view.token)
        or view.instrument_id != instrument
        or not reduction(view.ledger_quantity, view.broker_quantity)
        or not view.lots
    ):
        return False
    lots = [lot for lot in state.positions if lot.account_ref == state.account_ref and lot.instrument_id == instrument and lot.quantity]
    by_id = {lot.lot_id: lot for lot in lots}
    preview_ids = [row.lot_id for row in view.lots]
    if len(preview_ids) != len(set(preview_ids)) or set(preview_ids) != set(by_id):
        return False
    if any(row.direction is not by_id[row.lot_id].direction or not 0 < row.quantity <= by_id[row.lot_id].quantity for row in view.lots):
        return False
    difference = abs(view.ledger_quantity - view.broker_quantity)
    return (
        sum(lot.quantity * (1 if lot.direction is Side.BUY else -1) for lot in lots) == view.ledger_quantity
        and sum(row.quantity for row in view.lots) == difference
        and all(claim.lot_id in by_id and 0 <= claim.filled <= claim.quantity and (claim.filled == 0 or claim.average_price > 0) for claim in view.claims)
        and (not view.claims or all(sum(claim.filled for claim in view.claims if claim.lot_id == lot.lot_id) == lot.quantity for lot in view.lots))
        and view.read_started_at <= view.confirm_after < view.expires_at
    )


class _ReadOrConfirm:
    """Keep the exact version and scope shown to the owner. Never ask for a fresher version as a substitute."""

    def __init__(self, facade, command):
        self.facade, self.command, self.receipt = facade, command, None
        self.thread = Thread(target=self._run, name='markauto-ledger-correction', daemon=True)

    def _run(self):
        try:
            self.receipt = self.facade.execute(self.command)
        except Exception:
            self.receipt = None  # an unanswered write is uncertain; never retry it


def open_correction(window):
    dialog = window.findChild(CorrectionDialog)
    if dialog is None:
        dialog = CorrectionDialog(window)
    was_open = dialog.isVisible()
    dialog.show()
    fit_available_screen(dialog)
    dialog.raise_()
    dialog.activateWindow()
    if not was_open and dialog.request is None:
        dialog.survey()


class CorrectionDialog(QDialog):
    def __init__(self, window, *, now=None, clock=monotonic):
        super().__init__(window)
        self.window_, self.now, self.clock = window, now or (lambda: datetime.now(UTC)), clock
        self.request = self.view = self.bound = None
        self.instrument = ''
        self.deadline = 0.0
        self.abandoned = False
        self.setWindowTitle(ui_text('m13b.title'))
        self.setObjectName('ledger_correction_dialog')
        self.resize(640, 550)
        root = QVBoxLayout(self)
        self.context = _line('correction_scope')
        root.addWidget(self.context)
        self.area = QScrollArea()
        self.area.setWidgetResizable(True)
        content = QWidget()
        form = QVBoxLayout(content)
        self.quantities = _line('correction_quantities')
        self.evidence = _line('correction_evidence')
        for label in (self.quantities, self.evidence):
            form.addWidget(label)
        self.owner = QWidget()
        price_layout = QVBoxLayout(self.owner)
        price_layout.setContentsMargins(0, 0, 0, 0)
        caption = _line('correction_price_caption')
        caption.setText(ui_text('m13b.price'))
        self.price = QLineEdit()
        self.price.setObjectName('correction_price')
        self.price.setAccessibleName(caption.text())
        self.price.setMaxLength(60)
        caption.setBuddy(self.price)
        self.declared, self.estimated = QRadioButton(ui_text('m13b.declared')), QRadioButton(ui_text('m13b.estimated'))
        self.declared.setObjectName('correction_declared')
        self.estimated.setObjectName('correction_estimated')
        for widget in (caption, self.price, self.declared, self.estimated):
            price_layout.addWidget(widget)
        form.addWidget(self.owner)
        self.estimate = _line('correction_estimate')
        self.after = _line('correction_after')
        self.status = _line('correction_status')
        self.review = QCheckBox(ui_text('m13b.owner_review'))
        self.review.setObjectName('correction_reviewed')
        for widget in (self.estimate, self.after, self.review, self.status):
            form.addWidget(widget)
        form.addStretch()
        self.area.setWidget(content)
        root.addWidget(self.area, 1)
        buttons = QHBoxLayout()
        self.again = button('prepare.again', 'correction_again')
        self.prepare = button('prepare.title', 'correction_prepare')
        self.close_button = button('prepare.close', 'correction_close')
        self.confirm_button = button('m13b.confirm', 'correction_confirm', role='danger')
        for widget in (self.again, self.prepare, self.close_button, self.confirm_button):
            widget.setAutoDefault(False)
            buttons.addWidget(widget)
        root.addLayout(buttons)
        self.close_button.setDefault(True)
        self.close_button.clicked.connect(self.close)
        self.again.clicked.connect(self.survey)
        self.prepare.clicked.connect(self._prepare)
        self.confirm_button.clicked.connect(self.confirm)
        self.review.toggled.connect(self._render)
        self.price.textChanged.connect(self._changed)
        self.declared.toggled.connect(self._changed)
        self.estimated.toggled.connect(self._changed)
        self.finished.connect(self._closed)
        self.timer = QTimer(self)
        self.timer.setInterval(200)
        self.timer.timeout.connect(self._poll)
        self.note = ''
        self.done_ok = self.needs_restart = False
        self._render()

    def _closed(self, *_):
        self.abandoned = True
        self.view = None
        if self.request is None:
            self.timer.stop()

    def _prepare(self):
        if self.done_ok and not self.needs_restart and self.bound[:-1] == scope(self.window_.state)[:-1]:
            self.close()
            open_preparation(self.window_)

    def _changed(self, *_):
        self.review.setChecked(False)
        self._render()

    def _same(self, preview=None):
        state = self.window_.state
        return self.bound == scope(state) and self.instrument == selection(self.window_, state, self.now(), preview=preview or self.view)[0]

    def survey(self):
        if self.request is not None:
            return
        state = self.window_.state
        instrument, reason = selection(self.window_, state, self.now())
        self.view = None
        self.done_ok = self.needs_restart = self.abandoned = False
        self.bound, self.instrument = scope(state), instrument
        self.note = reason
        self.price.clear()
        for choice in (self.declared, self.estimated):
            choice.setAutoExclusive(False)
            choice.setChecked(False)
            choice.setAutoExclusive(True)
        self.review.setChecked(False)
        if not instrument:
            self._render()
            return
        self.deadline = self.clock() + 30
        self._send(SURVEY, CorrectionForm(instrument), 'm13b.waiting')

    def _owner_form(self):
        view = self.view
        if view is None or not self._same() or not self.review.isChecked() or not self._in_window():
            return None
        price, source = None, ''
        if not view.claims:
            price = _price(view, self.price.text())
            source = 'declared' if self.declared.isChecked() else 'estimated' if self.estimated.isChecked() else ''
            if price is None or not source:
                return None
        return CorrectionForm(self.instrument, view.token, tuple(row.lot_id for row in view.lots), price, source, True)

    def _in_window(self):
        return self.view.confirm_after <= self.now() <= self.view.expires_at and self.clock() < self.deadline

    def confirm(self):
        if self.request is None and (form := self._owner_form()) is not None:
            self.view = None
            self._send(CONFIRM, form, 'm13b.checking')

    def _send(self, action, form, key):
        account, context, epoch, environment, generation, revision, version = self.bound
        command = UiCommand(
            action,
            version,
            environment=environment,
            account_ref=account,
            context_id=context,
            context_epoch=epoch,
            connection_generation=generation,
            connection_revision=revision,
            correction=form,
        )
        self.request = _ReadOrConfirm(self.window_.facade, command)
        self.note = ui_text(key)
        self._render()
        self.request.thread.start()
        self.timer.start()

    def _poll(self):
        request = self.request
        if request is not None and not request.thread.is_alive():
            self.request = None
            receipt, survey = request.receipt, request.command.action is SURVEY
            if self.bound[:-1] != scope(self.window_.state)[:-1] or self.abandoned:
                self.note = ui_text('m13b.expired' if survey else 'm13b.uncertain')
            elif receipt is None or receipt.code in ('operation_failed', 'outcome_unknown'):
                self.note = ui_text('m13b.failed' if survey else 'm13b.uncertain')
            elif not receipt.accepted:
                self.note = ui_text('m13b.rate' if receipt.code == 'rate_limited' else 'm13b.failed')
                texts = (receipt.message,) if receipt.message else self.window_.strategy_error_texts.get(receipt.code, ())
                if texts:
                    self.note += '\n' + ' '.join(texts)
            elif survey:
                view = receipt.correction
                if _preview_matches(self.window_.state, self.instrument, view) and self._same(view) and self.now() <= view.expires_at:
                    self.view, self.note = view, ''
                else:
                    self.note = ui_text('m13b.expired')
            else:
                name = basename(receipt.reference)
                self.done_ok = bool(name)
                self.needs_restart = bool(name and receipt.message)
                if name:
                    self.note = '\n'.join(filter(None, (ui_text('m13b.success').format(name), receipt.message, ui_text('m13b.next'))))
                else:
                    self.note = ui_text('m13b.uncertain')
        if self.view is not None and (not self._same() or self.now() > self.view.expires_at or self.clock() >= self.deadline):
            self.view, self.note = None, ui_text('m13b.expired')
        self._render()
        if self.request is None and self.view is None:
            self.timer.stop()

    def _render(self, *_):
        view = self.view
        self.context.setText(ui_text('m13b.scope').format(self.bound[0], self.instrument) if self.bound and self.instrument else '')
        identifiers = []
        if view:
            self.quantities.setText(
                '\n'.join(
                    (
                        ui_text('m13b.ledger').format(view.ledger_quantity),
                        ui_text('m13b.broker').format(view.broker_quantity),
                        ui_text('m13b.difference').format(abs(view.ledger_quantity - view.broker_quantity)),
                    )
                )
            )
            identifiers.append(ui_text('m13b.observed' if view.claims else 'm13b.unobserved'))
            for row in view.lots:
                identifiers.append(ui_text('m13b.lot').format(row.lot_id, row.quantity, row.entry_price))
            for row in view.claims:
                identifiers.append(
                    ui_text('m13b.claim').format(row.broker_ref, row.lot_id, row.quantity, row.filled, row.average_price, row.limit_price)
                    if row.filled
                    else ui_text('m13b.cancelled').format(row.broker_ref, row.lot_id)
                )
        self.quantities.setVisible(bool(view))
        self.evidence.setText('\n'.join(identifiers))
        self.evidence.setVisible(bool(view))
        self.owner.setVisible(bool(view and not view.claims))
        self.estimate.setVisible(bool(view))
        self.review.setVisible(bool(view))
        note = self.note
        after = ui_text('m13b.after')
        if view:
            price = None if view.claims else _price(view, self.price.text())
            estimate = ui_text('m13b.no_estimate') if price is None and not view.claims else ui_text('m13b.estimate').format(format(_gross(view, price), '+,f'))
            if price is not None and view.recent_quote and abs(price - view.recent_quote) > view.recent_quote * Decimal('0.10'):
                estimate += '\n' + ui_text('m13b.off_quote').format(view.recent_quote)
            self.estimate.setText(estimate)
            if view.baseline_reason:
                after += (
                    '\n'
                    + ui_text('m13b.baseline')
                    + (ui_text('m13b.earliest').format(view.earliest_recovery.isoformat()) if view.earliest_recovery else ui_text('m13b.unknown_day'))
                )
            seconds = ceil((view.confirm_after - self.now()).total_seconds())
            if seconds > 0:
                note = ui_text('m13b.wait_seconds').format(seconds)
            elif not view.claims and (price is None or not (self.declared.isChecked() or self.estimated.isChecked())):
                note = ui_text('m13b.price_hint')
        self.after.setText(after)
        self.status.setText(note)
        self.status.setVisible(bool(note))
        self.again.setVisible(not self.done_ok)
        self.again.setEnabled(self.request is None)
        self.prepare.setVisible(self.done_ok and not self.needs_restart)
        self.confirm_button.setVisible(not self.done_ok)
        self.confirm_button.setEnabled(self.request is None and self._owner_form() is not None)
