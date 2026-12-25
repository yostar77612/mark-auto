"""Market-wide snapshot rounds: batch contracts (<=500 per call), normalise rows, never expose vendor text."""

import logging
from decimal import Decimal
from typing import Callable

from quantlab.trading.domain.sector import QuoteRow
from quantlab.trading.domain.validation import DomainError, decimal_value, integer
from quantlab.trading.domain.watch import WatchInstrument
from .sdk import market_time, sdk_decimal, sdk_text, sdk_value

logger = logging.getLogger(__name__)
BATCH = 500
FULL_ENOUGH = 50  # a batch this large always has quotes; an empty answer means that the daily traffic ran out
_LIMITS = {'LimitUp': 'UP', 'LimitDown': 'DOWN'}


def _optional_price(raw: object, name: str) -> Decimal | None:
    """open/high/low feed only the screener: a missing, zero or malformed value is unknown, never a dropped row."""
    try:
        return decimal_value(sdk_decimal(getattr(raw, name, None), 'snapshot ' + name), name, positive=True)
    except (DomainError, ArithmeticError):
        return None


def _optional_lots(raw: object, name: str) -> int | None:
    value = getattr(raw, name, None)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        return integer(int(value), name)  # NaN and infinity raise here; the bounds are QuoteRow's own
    except (DomainError, ValueError, OverflowError):
        return None


def normalise_snapshot(raw: object) -> QuoteRow | None:
    """One SDK snapshot -> QuoteRow; rows without a positive price (never traded, halted) are dropped."""
    price = sdk_decimal(sdk_value(raw, 'close'), 'snapshot price')
    if price <= 0:
        return None
    ratio = sdk_value(raw, 'volume_ratio')
    return QuoteRow(
        sdk_text(sdk_value(raw, 'code')),
        price,
        sdk_decimal(sdk_value(raw, 'change_rate'), 'snapshot change'),
        _LIMITS.get(sdk_text(sdk_value(raw, 'change_type')), ''),
        int(sdk_value(raw, 'total_volume')),
        int(sdk_value(raw, 'total_amount')),
        sdk_decimal(ratio, 'snapshot volume ratio') if ratio is not None and Decimal(str(ratio)) >= 0 else None,
        market_time(sdk_value(raw, 'ts')),
        _optional_price(raw, 'open'),
        _optional_price(raw, 'high'),
        _optional_price(raw, 'low'),
        _optional_lots(raw, 'yesterday_volume'),
    )


class ShioajiSnapshotSource:
    """Snapshot rounds over the read-only market session; contract objects are resolved once and cached."""

    def __init__(self, session, before_query: Callable[[], None] = lambda: None) -> None:
        self.session, self.before_query = session, before_query
        self._contracts: dict[str, object] = {}
        self._facade = None

    def _contract(self, facade, instrument: WatchInstrument):
        if facade is not self._facade:
            self._facade, self._contracts = facade, {}
        contract = self._contracts.get(instrument.code)
        if contract is None:
            contract = facade.market_contract(instrument.code)
            self._contracts[instrument.code] = contract
        return contract

    def snapshots(self, instruments: tuple[WatchInstrument, ...]) -> tuple[QuoteRow, ...]:
        facade = self.session.facade
        if not self.session.connected or facade is None:
            raise DomainError('market_data_not_connected')
        rows, skipped = [], 0
        try:
            contracts = [self._contract(facade, instrument) for instrument in instruments]
            for start in range(0, len(contracts), BATCH):
                batch = contracts[start : start + BATCH]
                self.before_query()
                answer = facade.snapshots(batch)
                if not answer and len(batch) >= FULL_ENOUGH:
                    raise DomainError('market_data_snapshot_empty')
                for raw in answer:
                    try:
                        row = normalise_snapshot(raw)
                    except (DomainError, ValueError, TypeError, ArithmeticError):
                        # One malformed row must not discard the other ~1,900 stocks of the round.
                        skipped += 1
                        continue
                    if row is not None:
                        rows.append(row)
        except DomainError as error:
            logger.error('Shioaji snapshot round failed (%s)', error.code)
            raise DomainError(error.code if error.code == 'market_data_snapshot_empty' else 'market_data_snapshot_failed') from None
        except Exception:
            logger.error('Shioaji snapshot round failed')
            raise DomainError('market_data_snapshot_failed') from None
        if skipped:
            logger.error('Shioaji snapshot round skipped %d malformed rows', skipped)
        if not rows and skipped:
            raise DomainError('market_data_snapshot_failed')
        return tuple(rows)
