"""Create or revise an ES10/ES18 research-model strategy (broker simulation only)."""

from datetime import date, timedelta
from decimal import Decimal, InvalidOperation

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QLabel,
    QLineEdit,
    QSpinBox,
    QVBoxLayout,
)

from desktop_app.features.trading.labels import state_label
from desktop_app.features.trading.research_model_view import (
    research_model_default_name,
    research_model_description,
    research_model_id,
)
from desktop_app.strings.catalog import ui_text
from quantlab.trading.application.contracts import StrategyForm, StrategyParameters, StrategyView, UiState
from quantlab.trading.domain.models import Environment, HoldingKind, Market, Side
from quantlab.trading.domain.validation import DomainError

MIN_ALLOCATION = Decimal('500000')
DS18_MXF_MIN_ALLOCATION = Decimal('300000')
MAX_ALLOCATION = Decimal('10000000')
DEFAULT_ALLOCATION = Decimal('2000000')
DS18_DEFAULT_ALLOCATION = Decimal('1000000')
DS18_MXF_DEFAULT_ALLOCATION = Decimal('300000')
MIN_CONTRACTS = 1
MAX_CONTRACTS = 5
DEFAULT_CONTRACTS = 2
DS18_DEFAULT_CONTRACTS = 5
DS18_MXF_FIXED_CONTRACTS = 1
RISK_FRACTION = Decimal('0.03')
DS18_RISK_FRACTION = Decimal('0.02')
DS18_MXF_RISK_FRACTION = Decimal('0.03')
FIXED_STOP_FRACTION = Decimal('0.02')
DS18_FIXED_STOP_FRACTION = Decimal('0.01')


def _parse_iso_date(text: str) -> date | None:
    if not text:
        return None
    try:
        return date.fromisoformat(text)
    except ValueError:
        return None


def _previous_weekday(day: date) -> date:
    previous = day - timedelta(days=1)
    while previous.weekday() >= 5:
        previous -= timedelta(days=1)
    return previous


def _near_future_instrument(state: UiState, revision: StrategyView | None, root: str = 'TMF') -> str:
    """Resolve an unexpired near-month futures contract from UiState without inventing IDs.

    UiState does not carry a TradingCalendar, so create mode filters out contracts with
    expiry_day <= trading_day and applies weekday T-1 roll matching domain resolve_near;
    the engine re-resolves authoritatively with resolve_near during validation, research,
    and execution. Revision mode prefers revision.resolved_instrument_id first.
    """
    if revision is not None and revision.resolved_instrument_id:
        return revision.resolved_instrument_id
    today = _parse_iso_date(state.trading_day)
    future_markets = [m for m in state.markets if m.market is Market.INDEX_FUTURE and (m.underlying == root or root in m.instrument_id)]
    if future_markets:
        candidates: list[tuple[str, str, str, date | None]] = []
        for market in future_markets:
            expiry = _parse_iso_date(market.expiry_day)
            if today is not None and expiry is not None and expiry <= today:
                continue
            candidates.append((market.expiry_day or '9999-99-99', market.delivery_month or '999999', market.instrument_id, expiry))
        if not candidates:
            return ''
        candidates.sort()
        front_expiry = candidates[0][3]
        if today is not None and front_expiry is not None and today >= _previous_weekday(front_expiry):
            return candidates[1][2] if len(candidates) >= 2 else ''
        return candidates[0][2]
    products = sorted(p.instrument_id for p in state.strategy_products if p.market is Market.INDEX_FUTURE and root in p.instrument_id)
    if products:
        return products[0]
    if revision is not None:
        return revision.instrument_id
    return ''


def _near_tmf_instrument(state: UiState, revision: StrategyView | None) -> str:
    return _near_future_instrument(state, revision, 'TMF')


def _parse_allocation(text: str, *, min_allocation: Decimal = MIN_ALLOCATION) -> Decimal:
    cleaned = text.replace(',', '').strip()
    if not cleaned:
        raise ValueError('empty allocation')
    value = Decimal(cleaned)
    if not value.is_finite() or value < min_allocation or value > MAX_ALLOCATION:
        raise ValueError('allocation out of range')
    return value


class ResearchModelDialog(QDialog):
    """Typed dialog for creating or revising an ES10/ES18 research-model strategy."""

    def __init__(self, state: UiState, parent=None, *, revision: StrategyView | None = None):
        super().__init__(parent)
        self.state = state
        self.revision = revision
        self.accepted_form: StrategyForm | None = None
        self.accepted_parameters: StrategyParameters | None = None
        self._last_default_contracts = DEFAULT_CONTRACTS
        self.setObjectName('research_model_dialog')
        self.setWindowTitle(ui_text('research_model.revise_title' if revision is not None else 'research_model.dialog_title'))
        self.setMinimumWidth(460)
        self._build_ui()
        self._populate()
        self._bind()

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        if self.revision is not None:
            self.revise_hint = QLabel(ui_text('research_model.revise_hint'))
            self.revise_hint.setObjectName('research_model_revise_hint')
            self.revise_hint.setTextFormat(Qt.TextFormat.PlainText)
            self.revise_hint.setWordWrap(True)
            layout.addWidget(self.revise_hint)
        form = QFormLayout()
        form.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapLongRows)

        self.model = QComboBox()
        self.model.setObjectName('research_model_choice')
        self.model.setAccessibleName(ui_text('research_model.field_model'))
        self.model.addItem(ui_text('research_model.model_es10_label'), 'ES10')
        self.model.addItem(ui_text('research_model.model_es18_label'), 'ES18')
        self.model.addItem(ui_text('research_model.model_ds18_label'), 'DS18')

        self.description = QLabel()
        self.description.setObjectName('research_model_description')
        self.description.setTextFormat(Qt.TextFormat.PlainText)
        self.description.setWordWrap(True)

        self.product_label = QLabel(ui_text('research_model.field_product'))
        self.product_label.setObjectName('research_model_product_label')
        self.product_label.setTextFormat(Qt.TextFormat.PlainText)
        self.product = QComboBox()
        self.product.setObjectName('research_model_product')
        self.product.setAccessibleName(ui_text('research_model.field_product'))
        self.product.addItem(ui_text('research_model.product_tmf'), 'TMF')
        self.product.addItem(ui_text('research_model.product_mxf'), 'MXF')

        self.account = QComboBox()
        self.account.setObjectName('research_model_account')
        self.account.setAccessibleName(ui_text('research_model.field_account'))

        self.allocation = QLineEdit(f'{DEFAULT_ALLOCATION:,.0f}')
        self.allocation.setObjectName('research_model_allocation')
        self.allocation.setAccessibleName(ui_text('research_model.field_allocation'))

        self.allocation_hint = QLabel(ui_text('research_model.allocation_hint'))
        self.allocation_hint.setObjectName('research_model_allocation_hint')
        self.allocation_hint.setTextFormat(Qt.TextFormat.PlainText)
        self.allocation_hint.setWordWrap(True)

        self.contracts = QSpinBox()
        self.contracts.setObjectName('research_model_contracts')
        self.contracts.setAccessibleName(ui_text('research_model.field_contracts'))
        self.contracts.setRange(MIN_CONTRACTS, MAX_CONTRACTS)
        self.contracts.setValue(DEFAULT_CONTRACTS)

        self.contracts_hint = QLabel(ui_text('research_model.contracts_hint'))
        self.contracts_hint.setObjectName('research_model_contracts_hint')
        self.contracts_hint.setTextFormat(Qt.TextFormat.PlainText)
        self.contracts_hint.setWordWrap(True)

        self.name = QLineEdit(research_model_default_name('ES10'))
        self.name.setObjectName('research_model_name')
        self.name.setAccessibleName(ui_text('research_model.field_name'))

        form.addRow(ui_text('research_model.field_model'), self.model)
        form.addRow('', self.description)
        form.addRow(self.product_label, self.product)
        form.addRow(ui_text('research_model.field_account'), self.account)
        form.addRow(ui_text('research_model.field_allocation'), self.allocation)
        form.addRow('', self.allocation_hint)
        form.addRow(ui_text('research_model.field_contracts'), self.contracts)
        form.addRow('', self.contracts_hint)
        form.addRow(ui_text('research_model.field_name'), self.name)
        layout.addLayout(form)

        self.error = QLabel()
        self.error.setObjectName('research_model_error')
        self.error.setTextFormat(Qt.TextFormat.PlainText)
        self.error.setWordWrap(True)
        layout.addWidget(self.error)

        self.buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        ok_label = ui_text('research_model.submit_revise' if self.revision is not None else 'research_model.submit_create')
        self.buttons.button(QDialogButtonBox.StandardButton.Ok).setText(ok_label)
        self.buttons.button(QDialogButtonBox.StandardButton.Ok).setAccessibleName(ok_label)
        self.buttons.button(QDialogButtonBox.StandardButton.Cancel).setText(ui_text('v2.cancel'))
        self.buttons.accepted.connect(self.accept)
        self.buttons.rejected.connect(self.reject)
        layout.addWidget(self.buttons)

    def _populate(self) -> None:
        self.account.clear()
        for account in self.state.accounts:
            if account.environment is self.state.environment and account.market is Market.INDEX_FUTURE:
                self.account.addItem(account.account_ref + ' · ' + state_label(account.readiness), account.account_ref)
                if account.account_ref == self.state.account_ref:
                    self.account.setCurrentIndex(self.account.count() - 1)
        if self.revision is not None:
            model_id = research_model_id(self.revision) or 'ES10'
            base_model = 'DS18' if model_id == 'DS18_MXF' else model_id
            product_code = 'MXF' if model_id == 'DS18_MXF' else 'TMF'
            self.model.setCurrentIndex(max(0, self.model.findData(base_model)))
            self.product.setCurrentIndex(max(0, self.product.findData(product_code)))
            idx = self.account.findData(self.revision.account_ref)
            if idx >= 0:
                self.account.setCurrentIndex(idx)
            elif self.revision.account_ref:
                self.account.addItem(self.revision.account_ref, self.revision.account_ref)
                self.account.setCurrentIndex(self.account.count() - 1)
            self.allocation.setText(f'{self.revision.allocation:,.0f}')
            if self.revision.parameters is not None:
                self.contracts.setValue(self.revision.parameters.contracts)
            self.name.setText(self.revision.name)
            # Revision mode opens ONLY allocation (and max contracts when not fixed).
            self.model.setEnabled(False)
            self.product.setEnabled(False)
            self.account.setEnabled(False)
            self.name.setEnabled(False)
            if model_id == 'DS18_MXF':
                self.revise_hint.setText(ui_text('research_model.revise_hint_ds18_mxf'))
        self._refresh_model_copy()

    def _bind(self) -> None:
        self.model.currentIndexChanged.connect(self._on_model_changed)
        self.product.currentIndexChanged.connect(self._on_model_changed)
        self.allocation.editingFinished.connect(self._format_allocation)

    def _effective_model_id(self) -> str:
        base = self.model.currentData() or 'ES10'
        if base == 'DS18' and self.product.currentData() == 'MXF':
            return 'DS18_MXF'
        return base

    def _refresh_model_copy(self) -> None:
        base_model = self.model.currentData() or 'ES10'
        show_product = base_model == 'DS18'
        self.product_label.setVisible(show_product)
        self.product.setVisible(show_product)
        model_id = self._effective_model_id()
        self.description.setText(research_model_description(model_id))
        if model_id == 'DS18_MXF':
            self.allocation_hint.setText(ui_text('research_model.allocation_hint_ds18_mxf'))
            self.contracts_hint.setText(ui_text('research_model.contracts_hint_ds18_mxf'))
            self.contracts.setValue(DS18_MXF_FIXED_CONTRACTS)
            self.contracts.setEnabled(False)
        else:
            self.allocation_hint.setText(ui_text('research_model.allocation_hint_ds18' if model_id == 'DS18' else 'research_model.allocation_hint'))
            self.contracts_hint.setText(ui_text('research_model.contracts_hint_ds18' if model_id == 'DS18' else 'research_model.contracts_hint'))
            self.contracts.setEnabled(True)

    def _on_model_changed(self) -> None:
        if (self.model.currentData() or 'ES10') != 'DS18' and self.product.currentData() != 'TMF':
            self.product.blockSignals(True)
            self.product.setCurrentIndex(max(0, self.product.findData('TMF')))
            self.product.blockSignals(False)
        model_id = self._effective_model_id()
        self._refresh_model_copy()
        if self.revision is None:
            defaults = {
                research_model_default_name('ES10'),
                research_model_default_name('ES18'),
                research_model_default_name('DS18'),
                research_model_default_name('DS18_MXF'),
                '',
            }
            if self.name.text().strip() in defaults:
                self.name.setText(research_model_default_name(model_id))
            default_allocs = {
                f'{DEFAULT_ALLOCATION:,.0f}',
                f'{DS18_DEFAULT_ALLOCATION:,.0f}',
                f'{DS18_MXF_DEFAULT_ALLOCATION:,.0f}',
                str(DEFAULT_ALLOCATION),
                str(DS18_DEFAULT_ALLOCATION),
                str(DS18_MXF_DEFAULT_ALLOCATION),
            }
            if self.allocation.text().strip() in default_allocs:
                target_alloc = DS18_MXF_DEFAULT_ALLOCATION if model_id == 'DS18_MXF' else DS18_DEFAULT_ALLOCATION if model_id == 'DS18' else DEFAULT_ALLOCATION
                self.allocation.setText(f'{target_alloc:,.0f}')
            target_contracts = DS18_MXF_FIXED_CONTRACTS if model_id == 'DS18_MXF' else DS18_DEFAULT_CONTRACTS if model_id == 'DS18' else DEFAULT_CONTRACTS
            if self.contracts.value() == self._last_default_contracts or model_id == 'DS18_MXF':
                self.contracts.setValue(target_contracts)
            self._last_default_contracts = target_contracts

    def _format_allocation(self) -> None:
        min_alloc = DS18_MXF_MIN_ALLOCATION if self._effective_model_id() == 'DS18_MXF' else MIN_ALLOCATION
        try:
            value = _parse_allocation(self.allocation.text(), min_allocation=min_alloc)
        except (InvalidOperation, ValueError):
            return
        self.allocation.setText(f'{value:,.0f}')

    def build_payload(self) -> tuple[StrategyForm, StrategyParameters]:
        if self.state.environment is not Environment.BROKER_SIMULATION:
            raise ValueError(ui_text('research_model.simulation_only_hint'))
        account_ref = self.account.currentData()
        if not account_ref:
            raise ValueError(ui_text('research_model.no_futures_account'))
        model_id = self._effective_model_id()
        is_mxf = model_id == 'DS18_MXF'
        is_ds18 = model_id in ('DS18', 'DS18_MXF')
        root = 'MXF' if is_mxf else 'TMF'
        instrument_id = _near_future_instrument(self.state, self.revision, root)
        if not instrument_id:
            raise ValueError(ui_text('research_model.no_mxf_contract' if is_mxf else 'research_model.no_tmf_contract'))
        min_alloc = DS18_MXF_MIN_ALLOCATION if is_mxf else MIN_ALLOCATION
        try:
            allocation = _parse_allocation(self.allocation.text(), min_allocation=min_alloc)
        except (InvalidOperation, ValueError) as exc:
            raise ValueError(ui_text('research_model.invalid_allocation_ds18_mxf' if is_mxf else 'research_model.invalid_allocation')) from exc
        contracts = DS18_MXF_FIXED_CONTRACTS if is_mxf else self.contracts.value()
        if not MIN_CONTRACTS <= contracts <= MAX_CONTRACTS:
            raise ValueError(ui_text('research_model.invalid_contracts'))
        name = self.name.text().strip()
        if not name:
            raise ValueError(ui_text('research_model.invalid_name'))
        risk_fraction = DS18_MXF_RISK_FRACTION if is_mxf else DS18_RISK_FRACTION if is_ds18 else RISK_FRACTION
        form = StrategyForm(
            name,
            Market.INDEX_FUTURE,
            HoldingKind.INTRADAY if is_ds18 else HoldingKind.CUSTOM,
            0,
            0 if is_ds18 else 5,
            Side.BUY,
            instrument_id,
            account_ref,
            self.state.environment,
            allocation,
            risk_fraction,
            'RESEARCH_MODEL',
            self.revision.strategy_id if self.revision is not None else '',
            expiry_action='EXIT',
            roll_contract_id='',
        )
        parameters = StrategyParameters(
            '1m' if is_ds18 else '1d',
            DS18_FIXED_STOP_FRACTION if is_ds18 else FIXED_STOP_FRACTION,
            allocation,
            contracts=contracts,
            stock_intraday_enabled=False,
            stock_intraday_confirmed=False,
            instrument_rule='MXF_NEAR' if is_mxf else 'TMF_NEAR',
            research_model=model_id,
        )
        return form, parameters

    def accept(self) -> None:
        try:
            self.accepted_form, self.accepted_parameters = self.build_payload()
        except (DomainError, InvalidOperation, ValueError) as exc:
            self.error.setText(str(exc) or ui_text('v2.form_invalid'))
            return
        self.error.setText('')
        super().accept()
