"""Owner intent and server preview only. Neither contains executable broker operations."""

from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal

from quantlab.trading.domain.models import PriceBand, Side
from quantlab.trading.domain.validation import DomainError, decimal_value, identity


@dataclass(frozen=True)
class CorrectionForm:
    instrument_id: str
    token: str = ''
    lot_ids: tuple[str, ...] = ()
    price: Decimal | None = None
    source: str = ''
    confirmed: bool = False

    def __post_init__(self):
        identity(self.instrument_id)
        if type(self.token) is not str or (self.token and (len(self.token) != 32 or any(c not in '0123456789abcdef' for c in self.token))):
            raise DomainError('validation_failed', 'invalid correction survey token')
        if type(self.lot_ids) is not tuple or len(self.lot_ids) > 1000 or type(self.confirmed) is not bool:
            raise DomainError('validation_failed', 'invalid correction selection')
        for lot_id in self.lot_ids:
            identity(lot_id)
        if len(set(self.lot_ids)) != len(self.lot_ids) or type(self.source) is not str or self.source not in ('', 'declared', 'estimated'):
            raise DomainError('validation_failed', 'invalid correction lot or price source')
        if self.price is not None:
            decimal_value(self.price, 'owner price', positive=True)


@dataclass(frozen=True)
class CorrectionLotView:
    lot_id: str
    quantity: int
    direction: Side
    entry_price: Decimal
    multiplier: Decimal


@dataclass(frozen=True)
class CorrectionClaimView:
    lot_id: str
    broker_ref: str
    quantity: int
    filled: int
    average_price: Decimal
    limit_price: Decimal


@dataclass(frozen=True)
class CorrectionView:
    token: str
    instrument_id: str
    ledger_quantity: int
    broker_quantity: int
    lots: tuple[CorrectionLotView, ...]
    claims: tuple[CorrectionClaimView, ...]
    recent_quote: Decimal | None
    baseline_reason: str
    earliest_recovery: date | None
    tick_size: Decimal
    price_bands: tuple[PriceBand, ...]
    read_started_at: datetime
    confirm_after: datetime
    expires_at: datetime
