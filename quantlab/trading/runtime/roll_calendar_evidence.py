"""Pure rollover evidence comparison. No account operations or recovery authority.

Input cuts must come from the verified, complete, same-ledger history; this
module does not attest their origin, collect them, or synthesize missing cuts.
It answers one narrower question than validating a close/baseline.
"""

from dataclasses import dataclass, replace
from datetime import date

from quantlab.product_keys import MONTH_CODES
from quantlab.trading.adapters.shioaji.sdk import InstrumentBinding
from quantlab.trading.domain.automatic_calendar import automatic_day_calendar
from quantlab.trading.domain.calendar import TradingCalendar
from quantlab.trading.domain.models import Environment, InstrumentSpec, Market
from quantlab.trading.domain.stock_future_research import third_wednesday
from quantlab.trading.domain.strategy import index_future_product, is_index_future_contract
from quantlab.trading.domain.validation import DomainError
from .stock_maintenance import official_expiry_dates


@dataclass(frozen=True)
class Scope:
    environment: Environment
    ledger_id: str
    account_set: tuple[str, ...]
    market: Market | None  # None means the ledger-wide DAY envelope.


@dataclass(frozen=True)
class CatalogueCut:
    scope: Scope
    trade_date: date
    base: TradingCalendar
    bindings: tuple[InstrumentBinding, ...]  # complete, not account-filtered


Month = tuple[str, str, str]  # exchange, root, YYYYMM (not a display alias)


@dataclass(frozen=True)
class HistoryCut:
    scope: Scope
    through: date  # complete through the entire sealed trade date (inclusive)
    orders: frozenset[Month] | None
    positions: frozenset[Month] | None
    closing_quotes: frozenset[Month] | None


def _month(binding):
    spec = binding.spec
    product = index_future_product(spec)
    month = spec.delivery_month
    if (
        product is None
        or month is None
        or spec.expiry is None
        or spec.expiry.strftime('%Y%m') != month
        or not spec.instrument_id.endswith(month)
        or spec.multiplier != product.multiplier
        or spec.lot_size != 1
        or binding.stock_grid is not None
    ):
        return None
    return product.exchange, product.root, month


def _index(rows):
    if type(rows) is not tuple or not 0 < len(rows) <= 500:
        return None
    if any(type(r) is not InstrumentBinding or type(r.spec) is not InstrumentSpec for r in rows):
        return None
    by_id = {r.spec.instrument_id: r for r in rows}
    physical = [_month(r) for r in rows if r.spec.market is Market.INDEX_FUTURE]
    if len(by_id) != len(rows) or len({r.sdk_code for r in rows}) != len(rows) or None in physical or len(set(physical)) != len(physical):
        return None
    return by_id


def _same_binding(old, new):
    # Same stable economic terms, physical code and grid. Ignore only the spec
    # observation timestamp and the three daily-page provenance fields on the grid.
    if old.sdk_code != new.sdk_code or replace(new.spec, effective_at=old.spec.effective_at) != old.spec:
        return False
    if old.stock_grid is None or new.stock_grid is None:
        return old.stock_grid is new.stock_grid
    return (
        replace(
            new.stock_grid,
            as_of=old.stock_grid.as_of,
            source_version=old.stock_grid.source_version,
            source_sha256=old.stock_grid.source_sha256,
        )
        == old.stock_grid
    )


def _sessions(calendar):
    return tuple((s.trade_date, s.kind, s.opens_at.isoformat(), s.closes_at.isoformat()) for s in calendar.sessions)


def _day_hours(calendar, day):
    s = calendar.day_session(day)
    return s.trade_date, s.kind, s.opens_at.isoformat(), s.closes_at.isoformat()


def _ids(calendar):
    return calendar.calendar_id, calendar.version


def _projection(base, rows, market):
    selected = tuple(
        r.spec for r in rows if (market is None or r.spec.market is market) and (r.spec.market is Market.STOCK or is_index_future_contract(r.spec))
    )
    return automatic_day_calendar(base, selected)


def _valid_scope(s):
    return (
        type(s) is Scope
        and s.environment is Environment.BROKER_SIMULATION
        and type(s.ledger_id) is str
        and bool(s.ledger_id.strip())
        and type(s.account_set) is tuple
        and 0 < len(s.account_set) <= 100
        and all(type(x) is str and x.strip() for x in s.account_set)
        and tuple(sorted(set(s.account_set))) == s.account_set
        and (s.market is None or s.market is Market.INDEX_FUTURE or s.market is Market.STOCK)
    )


def _valid_month_key(value):
    return (
        type(value) is tuple
        and len(value) == 3
        and value[0] == 'TAIFEX'
        and value[1] in ('TMF', 'MXF')
        and type(value[2]) is str
        and len(value[2]) == 6
        and value[2].isascii()
        and value[2].isdigit()
        and 1 <= int(value[2][:4])
        and 1 <= int(value[2][4:]) <= 12
    )


def _valid_added_sdk_code(code, root, month):
    return code in (f'{root}{MONTH_CODES[month[4:]]}{month[3]}', f'{root}{month}')


def _valid_added_expiry(month, expiry, day_dates, day_set, official):
    if day_dates[0] <= expiry <= day_dates[-1] and expiry not in day_set:
        return False
    expected = official.get(month)
    if expected is None:
        usual = third_wednesday(int(month[:4]), int(month[4:]))
        expected = next(day for day in day_dates if day >= usual) if day_dates[0] <= usual <= day_dates[-1] else usual
    return expiry == expected


def _added_months(before, after, history, prior, target, day_dates):
    extras = after.keys() - before.keys()
    if not extras or before.keys() - after.keys() or any(not _same_binding(b, after[k]) for k, b in before.items()):
        return None
    if any(
        type(group) is not frozenset or not all(_valid_month_key(k) for k in group) for group in (history.orders, history.positions, history.closing_quotes)
    ):
        return None
    used = history.orders | history.positions | history.closing_quotes
    old_futures = [(b, _month(b)) for b in before.values() if b.spec.market is Market.INDEX_FUTURE]
    day_set = frozenset(day_dates)
    official = official_expiry_dates()
    for k in extras:
        binding = after[k]
        value = _month(binding)
        if value is None or value in used or binding.spec.expiry <= target:
            return None
        same_root = [(b, m[2]) for b, m in old_futures if m[:2] == value[:2]]
        if not same_root or value[2] <= max(*(m for _, m in same_root), prior.strftime('%Y%m')):
            return None
        if not _valid_added_sdk_code(binding.sdk_code, value[1], value[2]):
            return None
        if not _valid_added_expiry(value[2], binding.spec.expiry, day_dates, day_set, official):
            return None
        if any(b.spec.underlying != binding.spec.underlying or b.spec.calendar_id != binding.spec.calendar_id for b, _ in same_root):
            return None
    return tuple(sorted(extras))


def rollover_additions(old, current, history, sealed_calendar):
    """Return only the added instrument IDs, or None. Never authorizes an order.

    The sealed identity is the actual persisted (id, version); the old catalogue
    and the inclusive history are separate required inputs, not guesses from it.
    Ordinary exact matches remain the caller's existing strict comparison.
    """
    if type(old) is not CatalogueCut or type(current) is not CatalogueCut or type(history) is not HistoryCut:
        return None
    if not _valid_scope(old.scope) or not _valid_scope(current.scope) or not _valid_scope(history.scope):
        return None
    if old.scope != current.scope or history.scope != old.scope:
        return None
    if any(type(x) is not date for x in (old.trade_date, current.trade_date, history.through)) or history.through != old.trade_date:
        return None
    if type(old.base) is not TradingCalendar or type(current.base) is not TradingCalendar:
        return None
    if _ids(old.base) != _ids(current.base) or old.base.source != current.base.source or _sessions(old.base) != _sessions(current.base):
        return None
    day_dates = tuple(sorted({s.trade_date for s in old.base.sessions if s.kind == 'DAY'}))
    if not day_dates:
        return None
    before, after = _index(old.bindings), _index(current.bindings)
    if before is None or after is None:
        return None
    try:
        extras = _added_months(before, after, history, old.trade_date, current.trade_date, day_dates)
        if extras is None:
            return None
        market = old.scope.market
        historical = _projection(old.base, old.bindings, market)
        reduced = _projection(current.base, tuple(after[k] for k in before), market)
        expanded = _projection(current.base, current.bindings, market)
        if historical.advance(old.trade_date, 1) != current.trade_date:
            return None
        if _ids(historical) != sealed_calendar or _ids(reduced) != sealed_calendar or _ids(expanded) == sealed_calendar:
            return None
        if any(_day_hours(historical, day) != _day_hours(reduced, day) for day in (old.trade_date, current.trade_date)):
            return None
    except DomainError:
        return None
    return extras
