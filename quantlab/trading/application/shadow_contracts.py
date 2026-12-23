"""What the shadow record shows (M12-A). Read only: nothing here can carry an order."""

from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal

from quantlab.trading.domain.validation import DomainError

SHADOW_STRATEGIES = ('DS18', 'ES10', 'ES18')


@dataclass(frozen=True)
class ShadowQuery:
    strategy_id: str = 'DS18'
    trade_date: date | None = None  # with a date: also the minutes in which the live and the stored bars differ
    all_rows: bool = False  # every comparison, for the export; otherwise the newest 20

    def __post_init__(self) -> None:
        if self.strategy_id not in SHADOW_STRATEGIES or self.trade_date is not None and type(self.trade_date) is not date or type(self.all_rows) is not bool:
            raise DomainError('validation_failed', 'shadow query')


@dataclass(frozen=True)
class ShadowComparison:
    """One trade of the model, of the shadow, or of both. Prices are index points, money is TWD.

    A shadow price is the first trade seen after the decision: no bid or ask is in it and nothing was filled at it."""

    trade_date: date  # of the entry
    result: str  # MATCH, PRICE, TIME, MISSED, EXTRA or UNOBSERVED; PENDING: a day not compared yet
    side: int = 0
    reason: str = ''
    model_entry_minute: int | None = None
    model_entry_price: Decimal | None = None
    model_exit_minute: int | None = None
    model_exit_price: Decimal | None = None
    model_net_pnl: Decimal | None = None
    shadow_entry_minute: int | None = None
    shadow_entry_price: Decimal | None = None
    shadow_exit_minute: int | None = None
    shadow_exit_price: Decimal | None = None
    shadow_net_pnl: Decimal | None = None
    entry_delay_seconds: Decimal | None = None
    exit_delay_seconds: Decimal | None = None
    leg: str = ''
    exit_date: date | None = None
    quantity: int = 0
    price_gap_points: Decimal | None = None  # both sides together; positive: the seen prices were worse than the model's
    price_gap_twd: Decimal | None = None


@dataclass(frozen=True)
class ShadowMinuteDifference:
    minute: int
    live: tuple[Decimal, ...] = ()  # open, high, low, close; empty when it was not observed
    stored: tuple[Decimal, ...] = ()
    incomplete: bool = False


@dataclass(frozen=True)
class ShadowView:
    strategy_id: str
    state: str  # RECORDING, WAITING, UNOBSERVED, STOPPED or OFFLINE
    code: str = ''  # why, a key of the error table
    observed_days: int = 0
    unobserved_days: int = 0
    trade_count: int = 0
    match_rate: Decimal | None = None
    mean_price_gap: Decimal | None = None  # points per side
    model_net_pnl: Decimal | None = None
    shadow_net_pnl: Decimal | None = None
    comparisons: tuple[ShadowComparison, ...] = ()  # the newest first
    differences: tuple[ShadowMinuteDifference, ...] = ()
    simulated: str = 'UNSUPPORTED'  # the record compares no broker orders; NO_ACCOUNT, NONE or READY once it does
    updated_at: datetime | None = None
    version: str = ''  # of the rules and parameters; a new one starts its record again
    today: tuple[ShadowComparison, ...] = ()  # decisions of days not compared yet, the newest first
    differences_date: date | None = None
