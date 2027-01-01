"""The Sinopac panel split over two settings tabs, each with its own save and its own unsaved draft.

Fees and connection are one settings record with one command. A save therefore takes the fields of its own tab and
the accepted values of the other one, so an unsaved draft on the other tab is neither written nor lost.
"""

from dataclasses import replace
from datetime import date
from decimal import Decimal, InvalidOperation

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import QWidget

from desktop_app.features.trading.broker_panel import BrokerPanel
from desktop_app.features.trading.sinopac_panel_text import current_fees_text, pending_fees_text, phase_text, reason_text
from desktop_app.features.trading.widgets import button
from desktop_app.strings.catalog import ui_text
from quantlab.trading.application.contracts import UiAction
from quantlab.trading.domain.models import Environment
from quantlab.trading.domain.validation import DomainError

_INVALID = (DomainError, InvalidOperation, ValueError)
_FEES = ('fee_discount', 'minimum_fee', 'tmf_fee_per_contract', 'mxf_fee_per_contract')


def _fees_of(settings):
    return {name: getattr(settings, name) for name in _FEES}


def _differs(draft, saved) -> bool:
    try:
        return draft() != saved
    except _INVALID:
        return True


class SettingsBrokerPanel(BrokerPanel):
    draft_changed = Signal()
    _fee_dirty = False
    _fee_failure = ''
    _pending_kept = False

    def _certificate_fields(self):
        super()._certificate_fields()
        self.certificate_group.setAccessibleName(self.certificate_group.title())

    def _fee_fields(self):
        super()._fee_fields()
        self.fee_inputs = (self.fee_discount, self.minimum_fee, self.tmf_fee, self.mxf_fee)
        for widget in self.fee_inputs:
            widget.textEdited.disconnect(self._changed)
            widget.textEdited.connect(self._fee_changed)
        # A tab of its own: no longer folded away under "advanced", and the first field gets a visible name too.
        group = self.fee_group
        group.setCheckable(False)
        group.setTitle(ui_text('ux2.settings.fees_group'))
        for child in group.findChildren(QWidget, options=Qt.FindChildOption.FindDirectChildrenOnly):
            child.show()
        layout = group.layout()
        self.fee_current = self._label('')
        self.fee_current.setObjectName('sinopac_fee_current')
        self.fee_pending = self._label('')
        self.fee_pending.setObjectName('sinopac_fee_pending')
        self.fee_change_note = self._label(ui_text('ux2.settings.fees_changed_today'))
        self.fee_change_note.setObjectName('sinopac_fee_change_note')
        self.fee_change_note.hide()
        layout.insertWidget(0, self._label(self.fee_discount.accessibleName()))
        layout.insertWidget(0, self.fee_change_note)
        self.fee_cancel = button('ux2.settings.fees_cancel', 'sinopac_cancel_fee')
        self.fee_cancel.clicked.connect(self._cancel_pending_fees)
        self.fee_cancel.hide()
        layout.insertWidget(0, self.fee_cancel)
        layout.insertWidget(0, self.fee_pending)
        layout.insertWidget(0, self.fee_current)
        self.fee_research_note = self._label(ui_text('ux2.settings.fees_research_note'))
        self.fee_research_note.setObjectName('sinopac_fee_research_note')
        layout.addWidget(self.fee_research_note)
        self.fee_status = self._label('')
        self.fee_status.setObjectName('sinopac_fee_status')
        layout.addWidget(self.fee_status)
        self.fee_save = button('ux2.settings.save_fees', 'sinopac_save_fee')
        self.fee_save.clicked.connect(self._save_fees)
        layout.addWidget(self.fee_save)

    @property
    def dirty(self):
        return super().dirty or self._fee_dirty

    def connection_draft(self):
        """The fields of the connection tab, with the accepted fees."""
        text = self.key_expiry.text().strip()
        expires_on = date.fromisoformat(text) if text else None
        if expires_on is not None and expires_on.isoformat() != text:
            raise ValueError('ISO expiry date required')
        return replace(
            self.view.settings,
            environment=Environment(self.environment.currentData()),
            key_ref=self.key_ref.text().strip(),
            certificate_path=self.certificate_path.text().strip(),
            certificate_secret_ref=self.certificate_secret_ref.text().strip(),
            api_key_expires_on=expires_on,
        )

    def fee_draft(self):
        """The fields of the fee tab, with the accepted connection."""
        texts = (widget.text().strip() for widget in self.fee_inputs)
        return replace(self.view.settings, **{name: Decimal(text) for name, text in zip(_FEES, texts)})

    def _fee_target(self, view=None):
        current = self.view if view is None else view
        pending = current.pending_fees
        if pending is None:
            return current.settings
        return replace(
            current.settings,
            fee_discount=pending.fee_discount,
            minimum_fee=pending.minimum_fee,
            tmf_fee_per_contract=pending.tmf_fee_per_contract,
            mxf_fee_per_contract=pending.mxf_fee_per_contract,
        )

    def connection_unsaved(self) -> bool:
        return (self._connection_dirty or self._certificate_dirty) and _differs(self.connection_draft, self.view.settings)

    def fees_unsaved(self) -> bool:
        return self._fee_dirty and _differs(self.fee_draft, self._fee_target())

    def _settle(self, saved, fee_saved=None):
        """A draft that equals what was accepted is no longer a draft."""
        if not _differs(lambda: replace(self.connection_draft(), **_fees_of(saved)), saved):
            self._connection_dirty = self._certificate_dirty = False
        target = saved if fee_saved is None else fee_saved
        if not _differs(lambda: replace(target, **_fees_of(self.fee_draft())), target):
            self._fee_dirty = False

    def apply(self, view):
        if view.revision > self.view.revision or view.pending_fees != self.view.pending_fees:
            self._settle(view.settings, self._fee_target(view))
        if view.pending_fees is None:
            self._pending_kept = False
        drafts = [(widget.text(), widget.cursorPosition()) for widget in self.fee_inputs] if self._fee_dirty else None
        super().apply(view)
        if drafts is None:
            # The base panel leaves the fees alone while the connection has a draft; here they have their own.
            drafts = [(str(value), None) for value in _fees_of(self._fee_target(self.view)).values()]
        for widget, (text, cursor) in zip(self.fee_inputs, drafts):
            if widget.text() != text:
                widget.setText(text)
                if cursor is not None:
                    widget.setCursorPosition(cursor)

    def _fee_changed(self):
        if not self._loading:
            self._fee_dirty, self._fee_failure, self._failure, self._pending_kept = True, '', '', False
            self._enabled()

    def _emit(self, signal, draft) -> bool:
        try:
            settings = draft()
        except _INVALID:
            return False
        signal.emit(settings, self.view.revision, self.view.generation)
        return True

    def _save(self):
        if not self._emit(self.save_connect_requested, self.connection_draft):
            self._failure = ui_text('m2.connection.invalid')
            self._enabled()

    def _activate_certificate(self):
        if not self._emit(self.certificate_requested, self.connection_draft):
            self._failure = ui_text('m2.connection.invalid')
            self._enabled()

    def _save_fees(self):
        self._pending_kept = False
        self._fee_failure = '' if self._emit(self.save_connect_requested, self.fee_draft) else ui_text('m2.connection.invalid')
        self._enabled()

    def _cancel_pending_fees(self):
        self._fee_failure = ''
        self._pending_kept = False
        self.cancel_pending_fees_requested.emit(self.view.settings, self.view.revision, self.view.generation)

    def complete(self, command, receipt):
        if not receipt.accepted:
            self._failure = reason_text(receipt.code)
        elif command.cancel_pending_fees:
            self._fee_dirty, self._fee_failure, self._pending_kept = False, '', False
            for widget, value in zip(self.fee_inputs, _fees_of(self._fee_target(self.view)).values()):
                if widget.text() != str(value):
                    widget.setText(str(value))
        elif command.sinopac_settings is not None:
            fee_target = self._fee_target(self.view)
            if command.sinopac_settings == self.view.settings or _fees_of(command.sinopac_settings) == _fees_of(fee_target):
                self._settle(self.view.settings, fee_target)
            if (
                self.view.pending_fees is not None
                and _fees_of(command.sinopac_settings) == _fees_of(self.view.settings)
                and _fees_of(self.view.settings) != _fees_of(fee_target)
                and self._fee_dirty
                and not _differs(lambda: replace(command.sinopac_settings, **_fees_of(self.fee_draft())), command.sinopac_settings)
            ):
                self._fee_dirty = False
                self._pending_kept = True
                for widget, value in zip(self.fee_inputs, _fees_of(fee_target).values()):
                    if widget.text() != str(value):
                        widget.setText(str(value))
        self._update_accounts()
        self._enabled()

    def _fee_lines(self) -> str:
        """What the fee tab has to say about its save: a connection command answers there as much as on its own tab."""
        if self._busy:
            return ui_text('m2.connection.busy')
        lines = []
        state = phase_text(self.view) if self._available else ''
        failure = self._fee_failure or self._failure
        if failure and failure not in state:
            lines.append(failure)
        if self._pending_kept and self.view.pending_fees is not None:
            lines.append(ui_text('ux2.settings.fees_pending_kept'))
        if self.fees_unsaved():
            lines.append(ui_text('ux2.settings.fees_unsaved'))
        if state:
            lines.append(ui_text('ux2.settings.connection_now').format(state))
        return '\n'.join(lines)

    def _enabled(self):
        super()._enabled()
        busy = self._busy or self.view.phase in ('CONNECTING', 'DISCONNECTING')
        self.fee_current.setText(current_fees_text(self.view))
        self.fee_pending.setText(pending_fees_text(self.view))
        self.fee_change_note.setVisible(self.view.fee_changed_today)
        has_pending = self.view.pending_fees is not None
        self.fee_cancel.setVisible(has_pending)
        self.fee_cancel.setEnabled(has_pending and not busy and self._available)
        self.fee_save.setEnabled(not busy)
        self.fee_save.setToolTip(ui_text('m2.connection.busy') if busy else ui_text('ux2.settings.fees_hint'))
        self.fee_status.setText(self._fee_lines())
        self.draft_notice.setVisible(self._connection_dirty or self._certificate_dirty)
        self.draft_changed.emit()


def install_split_panel(window, layout):
    """The same wiring as `sinopac_ui.install_panel`, around the split panel."""
    panel = window.broker_panel = SettingsBrokerPanel(confirm=lambda value: window._confirm(value))
    panel.save_connect_requested.connect(
        lambda settings, revision, generation: window.command(
            UiAction.SAVE_AND_CONNECT_SINOPAC, sinopac_settings=settings, connection_revision=revision, connection_generation=generation
        )
    )
    panel.cancel_pending_fees_requested.connect(
        lambda settings, revision, generation: window.command(
            UiAction.SAVE_AND_CONNECT_SINOPAC,
            sinopac_settings=settings,
            connection_revision=revision,
            connection_generation=generation,
            cancel_pending_fees=True,
        )
    )
    panel.accounts_requested.connect(
        lambda accounts, revision, generation: window.command(
            UiAction.SELECT_SINOPAC_ACCOUNTS, sinopac_accounts=accounts, connection_revision=revision, connection_generation=generation
        )
    )
    panel.certificate_requested.connect(
        lambda settings, revision, generation: window.command(
            UiAction.ACTIVATE_SINOPAC_CA, sinopac_settings=settings, connection_revision=revision, connection_generation=generation
        )
    )
    panel.disconnect_requested.connect(
        lambda revision, generation: window.command(UiAction.DISCONNECT_SINOPAC, connection_revision=revision, connection_generation=generation)
    )
    layout.addWidget(panel)
