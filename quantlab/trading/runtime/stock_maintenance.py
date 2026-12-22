"""Date/cost preferences without broker secrets; offline maintenance composition."""

from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from quantlab.taifex_expiries import load_expiries
from quantlab.trading.application.broker_settings import _secret_reference
from quantlab.trading.domain.costs import DEFAULT_MXF_FEE_PER_CONTRACT, FeeSchedule
from quantlab.trading.domain.maintenance import ExpiryCoverage, key_expiry_status, maintenance_check
from quantlab.trading.domain.validation import DomainError, decimal_value, identity
from .sinopac_settings import EngineSettingsFile


@dataclass(frozen=True)
class StockMaintenanceSettings:
    discount: Decimal = Decimal('1')
    minimum_fee: Decimal = Decimal('20')
    tmf_fee_per_contract: Decimal = Decimal('30')
    slippage_ticks: int = 1
    mxf_fee_per_contract: Decimal = DEFAULT_MXF_FEE_PER_CONTRACT

    def __post_init__(self) -> None:
        decimal_value(self.mxf_fee_per_contract, 'MXF fee', nonnegative=True)

    def fees(self, *, stock_kind='STOCK', day_trade=False):
        # MXF per-contract fee is stored independently and excluded from FeeSchedule identity
        # (version/fingerprint/wire) so existing TMF/stock strategies and daily baselines stay unchanged.
        return FeeSchedule.taiwan(
            discount=self.discount,
            minimum_fee=self.minimum_fee,
            futures_fee_per_contract=self.tmf_fee_per_contract,
            slippage_ticks=self.slippage_ticks,
            stock_kind=stock_kind,
            day_trade=day_trade,
        )


def official_expiries(path=None) -> ExpiryCoverage | None:
    """Every month TAIFEX has settled or scheduled; None when the data cannot be read."""
    try:
        data = load_expiries() if path is None else load_expiries(path)
        rows = (*data['expiries'], *data['scheduled_expiries'])
        return ExpiryCoverage(data['data_version'], tuple(sorted((row['contract_month'], date.fromisoformat(row['expiry_date'])) for row in rows)))
    except (OSError, ValueError, TypeError):
        return None


def official_expiry_dates() -> dict[str, date]:
    """Last trading day by contract month. Unreadable data gives none: the coverage check already stops every futures entry then."""
    coverage = official_expiries()
    return dict(coverage.months) if coverage is not None else {}


class StockMaintenanceStore:
    def __init__(self, root):
        self.store = EngineSettingsFile(root / 'stock_maintenance.json')

    def load(self) -> StockMaintenanceSettings:
        raw = self.store.load().get('cost_inputs_v1')
        if raw is None:
            return StockMaintenanceSettings()
        try:
            legacy_keys = {'discount', 'minimum_fee', 'tmf_fee_per_contract', 'slippage_ticks'}
            current_keys = legacy_keys | {'mxf_fee_per_contract'}
            if set(raw) not in (legacy_keys, current_keys):
                raise ValueError('schema')
            mxf_fee = Decimal(raw['mxf_fee_per_contract']) if 'mxf_fee_per_contract' in raw else DEFAULT_MXF_FEE_PER_CONTRACT
            settings = StockMaintenanceSettings(
                Decimal(raw['discount']), Decimal(raw['minimum_fee']), Decimal(raw['tmf_fee_per_contract']), raw['slippage_ticks'], mxf_fee
            )
            settings.fees()
            return settings
        except (ValueError, TypeError, ArithmeticError):
            raise DomainError('validation_failed', 'cost settings invalid; original preserved') from None

    def save(self, settings: StockMaintenanceSettings) -> FeeSchedule:
        fees = settings.fees()
        body = self.store.load()
        version_row = {
            'discount': str(settings.discount),
            'minimum_fee': str(settings.minimum_fee),
            'tmf_fee_per_contract': str(settings.tmf_fee_per_contract),
            'slippage_ticks': settings.slippage_ticks,
        }
        raw = dict(version_row)
        if settings.mxf_fee_per_contract != DEFAULT_MXF_FEE_PER_CONTRACT:
            raw['mxf_fee_per_contract'] = str(settings.mxf_fee_per_contract)
        body['cost_inputs_v1'] = raw
        # Append-only historical cost snapshots: research evidence is never rewritten.
        saved_versions = body.get('cost_versions_v1', {})
        if type(saved_versions) is not dict:
            raise DomainError('validation_failed', 'cost history invalid; original preserved')
        versions = dict(saved_versions)
        if fees.version in versions and versions[fees.version] != version_row:
            raise DomainError('validation_failed', 'cost identity conflict')
        versions[fees.version] = version_row
        body['cost_versions_v1'] = versions
        self.store.save(body)
        return fees

    def key_expiry(self, key_ref: str) -> date | None:
        identity(key_ref, 'key reference')
        if not _secret_reference(key_ref, 'broker'):
            raise DomainError('validation_failed', 'broker key reference required')
        dates = self.store.load().get('key_expiry_dates_v1', {})
        if type(dates) is not dict:
            raise DomainError('validation_failed', 'expiry settings invalid; original preserved')
        value = dates.get(key_ref)
        try:
            return date.fromisoformat(value) if value is not None else None
        except (ValueError, TypeError):
            raise DomainError('validation_failed', 'expiry date invalid; original preserved') from None

    def set_key_expiry(self, key_ref: str, expires_on: date | None) -> None:
        identity(key_ref, 'key reference')
        if not _secret_reference(key_ref, 'broker'):
            raise DomainError('validation_failed', 'broker key reference required')
        if expires_on is not None and type(expires_on) is not date:
            raise DomainError('validation_failed', 'expiry date required')
        body = self.store.load()
        saved_dates = body.get('key_expiry_dates_v1', {})
        if type(saved_dates) is not dict:
            raise DomainError('validation_failed', 'expiry settings invalid; original preserved')
        dates = dict(saved_dates)
        dates[key_ref] = expires_on.isoformat() if expires_on else None
        body['key_expiry_dates_v1'] = dates
        self.store.save(body)

    def key_status(self, key_ref, today):
        return key_expiry_status(self.key_expiry(key_ref), today)

    def pre_open(self, calendar, today, key_ref, *, expiries_path=None, futures_required=True):
        return maintenance_check(
            calendar, today, expires_on=self.key_expiry(key_ref), expiries=official_expiries(expiries_path), futures_required=futures_required
        )
