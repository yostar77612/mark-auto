"""Confirmed manual intents sent through the existing asynchronous UI port."""

from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from uuid import uuid4

from PySide6.QtWidgets import QHBoxLayout, QInputDialog

from desktop_app.features.trading.manual_form import ManualForm
from desktop_app.features.trading.manual_exit_preview import ManualExitPreview
from desktop_app.features.trading.manual_recovery import ManualRecovery, RESOLUTION_ACTIONS
from desktop_app.features.trading.manual_intents import ManualIntents, scope_matches
from desktop_app.features.trading.manual_presenter import preview_text, render_manual
from desktop_app.features.trading.trading_page_state import TradingPageState
from desktop_app.features.trading.widgets import button, selected_id
from desktop_app.strings.catalog import ui_text
from quantlab.trading.application.contracts import UiAction
from quantlab.trading.application.contracts import ManualBookForm, ManualMutationForm, ManualOrderForm, ManualPurpose
from quantlab.trading.domain.models import Environment, Market, Side
from quantlab.trading.domain.validation import DomainError


class ManualActions:
    def __init__(self, window, layout, position_bar, order_bar):
        self.window = window
        self.form = ManualForm(window)
        self.intents = ManualIntents()
        self.exit_preview = ManualExitPreview(self)
        self.scope, self.instruments = None, ()
        self._reviewed_inputs = None
        layout.addWidget(self.form)
        self.cancel = button('m2m.cancel', 'manual_cancel', role='danger')
        self.amend = button('m2m.amend', 'manual_amend')
        order_bar.add_action(self.cancel)
        order_bar.add_action(self.amend)
        self.page_state = TradingPageState(self, position_bar, order_bar)
        row = QHBoxLayout()
        self.recovery = ManualRecovery(self, row)
        row.addStretch()
        layout.addLayout(row)
        self.form.prepare.clicked.connect(self._prepare)
        self.form.preview_button.clicked.connect(self._preview)
        self.form.submit.clicked.connect(self._submit)
        self.form.test_order.clicked.connect(self._test)
        self.form.positions_button.clicked.connect(lambda: window.navigation.setCurrentRow(3))
        self.form.connect_button.clicked.connect(lambda: window.settings_tabs.open('connection'))
        self.cancel.clicked.connect(lambda: self._mutate(False))
        self.amend.clicked.connect(lambda: self._mutate(True))
        self.form.instrument.currentIndexChanged.connect(self._changed)
        self.form.side.currentIndexChanged.connect(self._changed)
        self.form.quantity.valueChanged.connect(self._changed)
        self.form.price.textEdited.connect(self._changed)
        self.form.stop.textEdited.connect(self._changed)
        window.orders.itemSelectionChanged.connect(lambda: self.render(window.state))
        window.positions.itemSelectionChanged.connect(lambda: self.render(window.state))

    def busy(self):
        return self.window._operation is not None or self.window._priority_operation is not None

    def command_running(self):
        """A user command is in flight. The one-second background refresh (no command) and the checklist previewing itself are not."""
        return any(
            item is not None and item.command is not None and not getattr(item, 'quiet', False)
            for item in (self.window._operation, self.window._priority_operation)
        )

    def refuse_while_busy(self, stop_title=None):
        """Say that a press during the reading of the state, or during another command, was not sent and never will be on its own."""
        if self.busy():
            self.window._refuse(ui_text('ux2.not_sent_stop' if self.window._priority_operation is not None else 'ux2.not_sent'), stop_title)
        return self.busy()

    def matches(self, state):
        return self.window._engine_reachable and scope_matches(state, state.manual.scope)

    def next_step(self):
        state = self.window.state
        if state.environment is Environment.LOCAL:
            self.window.navigation.setCurrentRow(1)
        elif self.matches(state):
            self.window.navigation.setCurrentRow(3)
            target = self.form.instrument if state.manual.confirmed else self.form.capital
            self.window.pages.widget(3).ensureWidgetVisible(target)
            target.setFocus()
        else:
            self.window.settings_tabs.open('connection')

    def unresolved(self, state):
        return self.intents.unresolved(state)

    def invalidate(self):
        self.intents.preview_id, self.intents.preview_request, self.intents.review_version = '', '', None
        self._reviewed_inputs = None

    def _inputs(self):
        form = self.form
        return form.instrument.currentData(), form.side.currentData(), form.quantity.value(), form.price.text(), form.stop.text()

    def _changed(self):
        self.invalidate()
        self.render(self.window.state)

    def refresh_controls(self, state):
        self.recovery.render(state)
        render_manual(self, state)
        self.page_state.render(state)

    def render(self, state):
        self.refresh_controls(state)
        self.exit_preview.render(state)

    def preview(self, state):
        preview = state.manual.preview
        if (
            preview is not None
            and self.matches(state)
            and preview.scope == state.manual.scope
            and (preview.preview_id, preview.request_id, state.version) == (self.intents.preview_id, self.intents.preview_request, self.intents.review_version)
        ):
            if preview.expires_at.tzinfo is not None and preview.expires_at > datetime.now(timezone.utc):
                return preview
        return None

    def received(self, command, state, receipt):
        self.recovery.received(command, receipt)
        if self.exit_preview.received(command, state, receipt):
            return
        if command is not None and command.action is UiAction.PREVIEW_MANUAL and self._inputs() != self._reviewed_inputs:
            return
        self.intents.received(command, state, receipt)

    def selected_order(self):
        identity = selected_id(self.window.orders)
        state = self.window.state
        return next(
            (
                order
                for order in state.orders
                if order.order_id == identity and identity in state.manual.manual_order_ids and order.account_ref == state.account_ref
            ),
            None,
        )

    def _ready(self, capability, stop_title=None):
        state = self.window.state
        return self.matches(state) and not self.unresolved(state) and getattr(state.manual, capability) and not self.refuse_while_busy(stop_title)

    def _still_ready(self, capability):
        """After the confirmation: what was confirmed and is not sent any more has to be said."""
        ready = self._ready(capability)
        if not ready and not self.busy():
            self.window._feedback(ui_text('v2.state_conflict'))
        return ready

    def _confirm(self, text, stop_title=None):
        state = self.window.state
        stamp = (state.version, state.manual.scope)
        if not self.window._confirm(ui_text('m2m.confirm_scope').format(state.account_ref, text)):
            return False
        current = self.window.state
        if stamp != (current.version, current.manual.scope) or not self.matches(current):
            self.window._feedback(ui_text('v2.state_conflict'), stop_title=stop_title)
            return False
        return True

    def _send(self, action, *, order=None, book=None, mutation=None, target_id='', stop_title=None):
        state = self.window.state
        scope = state.manual.scope
        self.window.command(
            action,
            target_id,
            environment=scope.environment,
            account_ref=scope.account_ref,
            manual_order=order,
            manual_book=book,
            manual_mutation=mutation,
            connection_generation=scope.connection_generation,
            connection_revision=scope.connection_revision,
            stop_title=stop_title,
        )
        # Only retain intents actually handed to this window's worker.
        operation = self.window._operation
        if operation is not None and operation.command is not None and operation.command.action is action:
            intent = mutation or order
            if intent is not None and intent.confirmed and action not in RESOLUTION_ACTIONS:
                self.intents.pending[intent.request_id] = intent.scope
        self.render(state)

    def _prepare(self):
        if not self._ready('can_prepare') or self.window.state.manual.confirmed:
            return
        try:
            book = ManualBookForm(self.window.state.manual.scope, Decimal(self.form.capital.text()), True)
        except (InvalidOperation, DomainError):
            self.window._feedback(ui_text('m2m.invalid'))
            return
        if self._confirm(ui_text('m2m.confirm_book').format(book.capital)) and self._still_ready('can_prepare'):
            self._send(UiAction.ENABLE_MANUAL_BOOK, book=book)

    def _preview(self):
        if not self._ready('can_preview'):
            return
        state = self.window.state
        instrument = next((item for item in state.manual.instruments if item.instrument_id == self.form.instrument.currentData()), None)
        if instrument is None or not instrument.tradable:
            return
        if instrument.market is Market.STOCK and self.form.side.currentData() == Side.SELL:
            self.window._feedback(ui_text('m2m.stock_exit_hint'))
            return
        try:
            order = self.form.order(state.manual.scope, instrument, str(uuid4()))
        except (InvalidOperation, DomainError):
            self.window._feedback(ui_text('m2m.invalid'))
            return
        self.invalidate()
        self._reviewed_inputs = self._inputs()
        self._send(UiAction.PREVIEW_MANUAL, order=order)

    def _test(self):
        if self._ready('can_test'):
            self.invalidate()
            self._send(UiAction.TEST_SIM_ORDER)

    def _submit(self):
        state = self.window.state
        preview = self.preview(state)
        if preview is None or not preview.allowed:
            return
        diagnostic = preview.purpose is ManualPurpose.DIAGNOSTIC_TMF
        capability = 'can_test' if diagnostic else 'can_submit'
        if not self._ready(capability):
            return
        text = preview_text(preview) + '\n' + (ui_text('m2m.test_warning') if diagnostic else ui_text('m2m.submit_warning'))
        if not self._confirm(text) or not self._still_ready(capability):
            return
        if self.preview(self.window.state) != preview:
            self.window._feedback(ui_text('v2.state_conflict'))
            return
        order = ManualOrderForm(
            preview.scope,
            preview.request_id,
            preview.instrument_id,
            preview.side,
            preview.quantity,
            preview.limit_price,
            preview.stop_price,
            preview.purpose,
            True,
            preview.preview_id,
        )
        self.invalidate()
        self._send(UiAction.TEST_SIM_ORDER if diagnostic else UiAction.SUBMIT_MANUAL, order=order)

    def _mutate(self, amend):
        if not self._ready('can_mutate'):
            return
        order = self.selected_order()
        if order is None:
            return
        state = self.window.state
        stamp = (state.version, state.manual.scope, order.order_id)
        price = None
        if amend:
            text, accepted = QInputDialog.getText(self.window, ui_text('m2m.amend'), ui_text('m2m.amend_hint'))
            if not accepted:
                return
            try:
                price = Decimal(text)
                if not price.is_finite() or price <= 0:
                    raise InvalidOperation
            except InvalidOperation:
                self.window._feedback(ui_text('m2m.invalid'))
                return
        current = self.window.state
        selected = self.selected_order()
        if selected is None or stamp != (current.version, current.manual.scope, selected.order_id):
            self.window._feedback(ui_text('v2.state_conflict'))
            return
        text = (ui_text('m2m.confirm_amend') if amend else ui_text('m2m.confirm_cancel')).format(order.instrument_id, order.order_id, price)
        if self._confirm(text) and self._still_ready('can_mutate'):
            if self.selected_order() != order:
                self.window._feedback(ui_text('v2.state_conflict'))
                return
            mutation = ManualMutationForm(state.manual.scope, str(uuid4()), order.order_id, price=price, confirmed=True)
            self._send(UiAction.AMEND_MANUAL if amend else UiAction.CANCEL_MANUAL, mutation=mutation)

    def resume(self):
        state = self.window.state
        if state.environment is not Environment.BROKER_SIMULATION:
            self.window.command(UiAction.RESUME)
            return
        if self._can_resume(state) and not self.refuse_while_busy():
            book = ManualBookForm(state.manual.scope, state.manual.capital, True)
            if not self._confirm(ui_text('m2m.resume_warning')):
                return
            current = self.window.state
            if self.refuse_while_busy():
                return
            if not self._can_resume(current) or current.manual.capital != book.capital:
                self.window._feedback(ui_text('v2.state_conflict'))
                return
            self._send(UiAction.RESUME, book=book)

    def _can_resume(self, state):
        manual = state.manual
        return self.matches(state) and not self.unresolved(state) and manual.confirmed and manual.halted and manual.capital is not None

    def flatten(self, position, summary):
        self.exit_preview.start(position)
