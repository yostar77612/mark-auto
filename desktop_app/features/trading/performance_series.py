"""The recorded closes as curves (UX-2 section 5); no Qt.

A curve belongs to one source and one version. Nothing is added up, joined, interpolated or carried back: a trading day
without a recorded close stays empty and breaks the line, also after the last close.

The drawdown of a close is its distance from the highest recorded close of the version so far, which is never below the
zero the version began with. A period only crops what is shown, so changing it never changes a figure of a day.
"""

from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal

PERIODS = ('7d', '30d', 'year', 'all')
MAX_LINES = 6  # more cannot be told apart; the others are reached with the filter
_WEEKEND = 5
_ZERO = Decimal('0')


@dataclass(frozen=True)
class Point:
    day: date
    equity: Decimal
    drawdown: Decimal


@dataclass(frozen=True)
class Line:
    strategy_id: str
    version: str
    look: int  # the same whatever the filter and the period show
    recorded: int  # all closes of the version, also outside the period
    points: tuple[Point, ...]  # inside the period
    missing: tuple[date, ...]  # trading days inside the period and between two recorded closes that have none
    segments: tuple[tuple[Point, ...], ...]  # the points without a missing day between them
    after: tuple[date, ...] = ()  # all finished trading days since the last close, also outside the period; none for a replaced version
    pending_today: bool = False  # today's session ended, its close may still be written, and this version has none yet

    @property
    def max_drawdown(self) -> Decimal | None:
        return max((point.drawdown for point in self.points), default=None)


@dataclass(frozen=True)
class Curves:
    lines: tuple[Line, ...] = ()
    slots: tuple[date, ...] = ()  # the shared time axis: trading days, missing ones included
    hidden: int = 0  # versions left out because there are too many
    verified: bool = True  # False: holidays are not known for a part of the axis, so weekdays stand in for trading days


def _trading_days(first: date, last: date, calendar: tuple[date, ...]) -> tuple[tuple[date, ...], bool]:
    """Outside the verified calendar every weekday counts, and the answer says so."""
    known = frozenset(calendar)
    days, verified = [], True
    for offset in range((last - first).days + 1):
        day = first + timedelta(days=offset)
        covered = bool(calendar) and calendar[0] <= day <= calendar[-1]
        if day in known or not covered and day.weekday() < _WEEKEND:
            days.append(day)
            verified = verified and covered
    return tuple(days), verified


def _start(period: str, end: date) -> date:
    return {'7d': end - timedelta(days=6), '30d': end - timedelta(days=29), 'year': date(end.year, 1, 1), 'all': date.min}[period]


def _version_order(key: tuple[str, str]) -> tuple:
    strategy_id, version = key
    return strategy_id, not version.isdigit(), int(version) if version.isdigit() else 0, version


def _points(rows: list) -> tuple[Point, ...]:
    peak, points = _ZERO, []
    for row in sorted(rows, key=lambda row: row.trade_date):
        peak = max(peak, row.equity)
        points.append(Point(row.trade_date, row.equity, peak - row.equity))
    return tuple(points)


def _segments(points: tuple[Point, ...], missing: tuple[date, ...]) -> tuple[tuple[Point, ...], ...]:
    parts: list[list[Point]] = []
    for point in points:
        if parts and not any(parts[-1][-1].day < day < point.day for day in missing):
            parts[-1].append(point)
        else:
            parts.append([point])
    return tuple(map(tuple, parts))


def _replaced(key: tuple[str, str], histories: dict) -> bool:
    """Another version of the strategy has the newer closes, or a higher version closed on the same last day."""
    last = histories[key][-1].day
    return any(
        other[0] == key[0] and (points[-1].day > last or points[-1].day == last and key[1].isdigit() and other[1].isdigit() and int(other[1]) > int(key[1]))
        for other, points in histories.items()
    )


def build_curves(
    closes,
    source: str,
    strategy_id: str,
    period: str,
    today: date,
    calendar: tuple[date, ...],
    *,
    today_closed: bool = False,
    today_pending: bool = False,
    local_day: date | None = None,
) -> Curves:
    """``strategy_id`` '' takes every strategy; ``today_closed``: today's close is already due; ``today_pending``: session ended, close still being gathered.

    The local simulation has days of its own: every weekday, and ``local_day`` is the one it is in, when that is known."""
    recorded: dict[tuple[str, str], list] = {}
    for row in closes:
        if row.source == source:
            recorded.setdefault((row.strategy_id, row.version), []).append(row)
    looks = {key: index for index, key in enumerate(sorted(recorded, key=_version_order))}
    wanted = [key for key in looks if strategy_id in ('', key[0])]
    if not wanted:
        return Curves()
    histories = {key: _points(recorded[key]) for key in wanted}
    shown = sorted(sorted(wanted, key=lambda key: histories[key][-1].day, reverse=True)[:MAX_LINES], key=looks.get)

    local = source == 'LOCAL'
    newest = max(row.trade_date for rows in recorded.values() for row in rows)
    end = max(newest, local_day or newest) if local else max(today, newest)
    running = local_day if local else None if today_closed else today  # it has no close yet, and that is no gap
    start = _start(period, end)
    first = min(max(start, histories[key][0].day) for key in shown)
    days, verified = _trading_days(min(first, *(histories[key][-1].day for key in shown)), end, () if local else calendar)
    finished = tuple(day for day in days if day != running)

    lines = []
    for key in shown:
        history = histories[key]
        points = tuple(point for point in history if point.day >= start)
        closed = {point.day for point in history}
        missing = tuple(day for day in days if first <= day and history[0].day < day < history[-1].day and day not in closed)
        replaced = _replaced(key, histories)
        after = () if replaced else tuple(day for day in finished if day > history[-1].day)
        pending = not local and today_pending and not today_closed and not replaced and today in days and today > history[-1].day
        lines.append(Line(*key, looks[key], len(history), points, missing, _segments(points, missing), after, pending))
    drawn = {point.day for line in lines for point in line.points}
    slots = tuple(sorted(drawn | {day for day in finished if day >= first})) if drawn else ()
    return Curves(tuple(lines), slots, len(wanted) - len(shown), verified or local)
