"""Offline same-DAY baseline comparison. Never authorizes recovery or orders."""
from datetime import date

from quantlab.trading.domain.calendar import TradingCalendar
from quantlab.trading.domain.models import Market
from quantlab.trading.domain.validation import DomainError
from quantlab.trading.runtime import roll_calendar_evidence as roll


def same_day_additions(baseline, current, history, baseline_calendar):
    """Only for two independently witnessed cuts on the very same trade date.

    Require complete order, position and closing-quote history for that date.
    Never relabel either input as the preceding trading day. Run off engine/GUI.
    """
    if (type(baseline) is not roll.CatalogueCut or type(current) is not roll.CatalogueCut
            or type(history) is not roll.HistoryCut or type(baseline_calendar) is not tuple
            or len(baseline_calendar) != 2 or not all(type(x) is str and x for x in baseline_calendar)):
        return None
    if not all(roll._valid_scope(x.scope) for x in (baseline, current, history)):
        return None
    scope = baseline.scope
    if scope.market is Market.STOCK or scope != current.scope or scope != history.scope:
        return None
    day = baseline.trade_date
    if (not all(type(d) is date for d in (day, current.trade_date, history.through))
            or day != current.trade_date or day != history.through):
        return None
    left, right = baseline.base, current.base
    if type(left) is not TradingCalendar or type(right) is not TradingCalendar:
        return None
    try:
        if (roll._ids(left) != roll._ids(right) or left.source != right.source
                or roll._sessions(left) != roll._sessions(right)):
            return None
        dates = tuple(sorted({s.trade_date for s in left.sessions if s.kind == 'DAY'}))
        if day not in dates:
            return None
        before, after = roll._index(baseline.bindings), roll._index(current.bindings)
        if before is None or after is None:
            return None
        added = roll._added_months(before, after, history, day, day, dates)
        if not added:
            return None
        previous = roll._projection(left, baseline.bindings, scope.market)
        reduced = roll._projection(right, tuple(after[k] for k in before), scope.market)
        full = roll._projection(right, current.bindings, scope.market)
        if (roll._ids(previous) != baseline_calendar or roll._ids(reduced) != baseline_calendar
                or roll._ids(full) == baseline_calendar):
            return None
        if not (roll._day_hours(previous, day) == roll._day_hours(reduced, day) == roll._day_hours(full, day)):
            return None
    except (DomainError, ValueError, TypeError, AttributeError, KeyError, OverflowError, StopIteration):
        return None
    return added
