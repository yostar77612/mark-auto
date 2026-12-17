"""One explicit, versioned cost and slippage authority for all local markets.

Defaults are deliberately named local assumptions, not current broker quotations.
Deployment outside local simulation must use independently verified schedules.
"""

from dataclasses import dataclass
from decimal import ROUND_CEILING, Decimal
from hashlib import sha256
import json
import re

from .arithmetic import decimal_operation
from .models import InstrumentSpec, Market, Side
from .validation import DomainError, decimal_value, identity, integer


ZERO = Decimal('0')
DEFAULT_MXF_FEE_PER_CONTRACT = Decimal('40')


def _future_product_root(spec: InstrumentSpec) -> str:
    if spec.market is Market.INDEX_FUTURE:
        match = re.fullmatch(r'(?:TAIFEX:)?([A-Z]+):?[0-9]{6}', spec.instrument_id)
        if match is not None:
            return match.group(1)
    return spec.underlying


@dataclass(frozen=True)
class FeeSchedule:
    version: str = 'local-demo-cost-v1'
    buy_rate: Decimal = Decimal('0.001425')
    sell_rate: Decimal = Decimal('0.001425')
    sell_tax_rate: Decimal = Decimal('0.003')
    minimum_fee: Decimal = Decimal('20')
    futures_fee_per_contract: Decimal = Decimal('30')
    futures_tax_rate: Decimal = Decimal('0.00002')
    slippage_ticks: int = 1

    def __post_init__(self) -> None:
        identity(self.version)
        for name in ('buy_rate', 'sell_rate', 'sell_tax_rate', 'minimum_fee', 'futures_fee_per_contract', 'futures_tax_rate'):
            decimal_value(getattr(self, name), name, nonnegative=True)
        integer(self.slippage_ticks, 'slippage_ticks')

    @classmethod
    @decimal_operation
    def taiwan(
        cls,
        *,
        discount: Decimal = Decimal('1'),
        minimum_fee: Decimal = Decimal('20'),
        futures_fee_per_contract: Decimal = Decimal('30'),
        slippage_ticks: int = 1,
        stock_kind: str = 'STOCK',
        day_trade: bool = False,
    ) -> 'FeeSchedule':
        """An explicit instrument/tax treatment, shared by every consumer.

        The caller must attest day-trade eligibility; this never guesses ETF
        status from a ticker. Old instances and their serialized fields retain
        their exact meaning. A changed setting creates a new immutable version.
        """
        decimal_value(discount, 'fee discount', positive=True)
        if discount > 1 or stock_kind not in ('STOCK', 'ETF') or type(day_trade) is not bool:
            raise DomainError('validation_failed', 'Taiwan cost treatment')
        tax = Decimal('0.001') if stock_kind == 'ETF' else Decimal('0.0015') if day_trade else Decimal('0.003')
        rate = Decimal('0.001425') * discount
        material = (str(rate), str(tax), str(minimum_fee), str(futures_fee_per_contract), '0.00002', slippage_ticks, stock_kind, day_trade)
        version = 'tw-cost-v2-' + sha256(json.dumps(material, separators=(',', ':')).encode()).hexdigest()
        return cls(version, rate, rate, tax, minimum_fee, futures_fee_per_contract, Decimal('0.00002'), slippage_ticks)

    def futures_fee_for(self, spec: InstrumentSpec, *, mxf_fee_per_contract: Decimal | None = None) -> Decimal:
        """Per-contract fee for a futures instrument.

        MXF per-contract fee is intentionally kept outside FeeSchedule identity
        (version/fingerprint/wire) so existing TMF/stock strategies and daily
        baselines remain unchanged. M11-B binds mxf_fee_per_contract into
        DS18-MXF research evidence fingerprint material so fee changes require
        re-researching DS18-MXF.
        """
        if mxf_fee_per_contract is not None:
            decimal_value(mxf_fee_per_contract, 'MXF fee', nonnegative=True)
        if _future_product_root(spec) == 'MXF':
            return DEFAULT_MXF_FEE_PER_CONTRACT if mxf_fee_per_contract is None else mxf_fee_per_contract
        return self.futures_fee_per_contract

    @decimal_operation
    def transaction(
        self,
        spec: InstrumentSpec,
        side: Side,
        price: Decimal,
        quantity: int,
        *,
        mxf_fee_per_contract: Decimal | None = None,
    ) -> Decimal:
        if not isinstance(spec, InstrumentSpec) or not isinstance(side, Side):
            raise DomainError('validation_failed', 'cost instrument/side')
        decimal_value(price, 'price', positive=True)
        integer(quantity, 'quantity')
        if not quantity:
            return ZERO
        notional = price * spec.multiplier * quantity
        if spec.market is Market.STOCK:
            fee = max(self.minimum_fee, notional * (self.buy_rate if side is Side.BUY else self.sell_rate))
            tax = notional * self.sell_tax_rate if side is Side.SELL else ZERO
        else:
            fee = self.futures_fee_for(spec, mxf_fee_per_contract=mxf_fee_per_contract) * quantity
            tax = notional * self.futures_tax_rate
        return (fee + tax).quantize(Decimal('1'), rounding=ROUND_CEILING)

    @decimal_operation
    def round_trip(
        self,
        spec: InstrumentSpec,
        entry: Decimal,
        stop: Decimal,
        quantity: int,
        side: Side = Side.BUY,
        *,
        mxf_fee_per_contract: Decimal | None = None,
    ) -> Decimal:
        exit_side = Side.SELL if side is Side.BUY else Side.BUY
        return self.transaction(spec, side, entry, quantity, mxf_fee_per_contract=mxf_fee_per_contract) + self.transaction(
            spec, exit_side, stop, quantity, mxf_fee_per_contract=mxf_fee_per_contract
        )

    @decimal_operation
    def incremental_transaction(
        self,
        spec: InstrumentSpec,
        side: Side,
        average_price: Decimal,
        cumulative_quantity: int,
        previous_fee: Decimal,
        *,
        mxf_fee_per_contract: Decimal | None = None,
    ) -> Decimal:
        """Local per-order minimum-fee assumption, not broker-verified billing.

        Charge only the increase of the cumulative order fee so a partial fill
        does not repeatedly consume the order minimum. VWAP and cumulative
        quantity must describe this exact order; previously billed fees never
        become a cash refund merely because a later estimate is lower.
        """
        decimal_value(previous_fee, 'previous billed fee', nonnegative=True)
        total = self.transaction(spec, side, average_price, cumulative_quantity, mxf_fee_per_contract=mxf_fee_per_contract)
        return max(ZERO, total - previous_fee)

    @decimal_operation
    def slippage(self, spec: InstrumentSpec, quantity: int, legs: int = 2, *, prices: tuple[Decimal, ...] = ()) -> Decimal:
        integer(quantity, 'quantity')
        integer(legs, 'legs')
        if type(prices) is not tuple or prices and len(prices) != legs:
            raise DomainError('validation_failed', 'slippage leg price context')
        for price in prices:
            decimal_value(price, 'slippage reference', positive=True)
        if prices:
            distance = sum((spec.slippage_distance(price, self.slippage_ticks) for price in prices), ZERO)
        else:
            # Historical fixed-price callers retain exactly their old result.
            # Missing band price context uses the global largest tick plus one
            # outward-grid allowance for an unknown off-grid VWAP basis. It
            # never substitutes a smaller first-band scalar. This is a local
            # conservative cost bound, not a broker execution guarantee.
            ticks = self.slippage_ticks + (1 if spec.price_bands and self.slippage_ticks else 0)
            distance = max((band.tick for band in spec.price_bands), default=spec.tick_size) * ticks * legs
        return distance * spec.multiplier * quantity

    @decimal_operation
    def loss_at_stop(
        self,
        spec: InstrumentSpec,
        entry: Decimal,
        stop: Decimal,
        quantity: int,
        side: Side = Side.BUY,
        *,
        mxf_fee_per_contract: Decimal | None = None,
    ) -> Decimal:
        return (
            abs(entry - stop) * spec.multiplier * quantity
            + self.round_trip(spec, entry, stop, quantity, side, mxf_fee_per_contract=mxf_fee_per_contract)
            + self.slippage(spec, quantity, prices=(entry, stop))
        )

    def unit_risk(
        self,
        spec: InstrumentSpec,
        entry: Decimal,
        stop: Decimal,
        side: Side = Side.BUY,
        *,
        mxf_fee_per_contract: Decimal | None = None,
    ) -> Decimal:
        return self.loss_at_stop(spec, entry, stop, 1, side, mxf_fee_per_contract=mxf_fee_per_contract)

    @decimal_operation
    def entry_cash(
        self,
        spec: InstrumentSpec,
        price: Decimal,
        quantity: int,
        side: Side = Side.BUY,
        *,
        mxf_fee_per_contract: Decimal | None = None,
    ) -> Decimal:
        principal = price * quantity if spec.market is Market.STOCK else (spec.margin or ZERO) * quantity
        return (
            principal
            + self.transaction(spec, side, price, quantity, mxf_fee_per_contract=mxf_fee_per_contract)
            + self.slippage(spec, quantity, prices=(price, price))
        )
