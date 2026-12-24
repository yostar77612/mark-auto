"""How the broker's daily market-data traffic is shared out. Pure rules; no clock, no broker.

Snapshots, ticks and K-line queries share one daily allowance of 500 MB, 2 GB or 10 GB that returns at 08:00 of a trading
day; beyond it the broker answers with empty lists instead of an error (https://sinotrade.github.io/zh/tutor/limit/).
Shares that must stay unused, largest claim last:

    10 %  every K-line query stops here (HistorySettings.quota_reserve_ratio)
    20 %  optional downloads (the stock screener's) stop here, so the day's own bars can still be fetched after the close
    30 %  market-wide snapshots stop here while the session is open
"""

from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

_TAIPEI = ZoneInfo('Asia/Taipei')
SESSION_START, SESSION_END = time(8, 55), time(13, 35)
RESET = time(8)
SMALLEST_LIMIT = 500_000_000
# Measured 2026-12-24: 612 rounds of 1,998 stocks and no K-line query used up the day's allowance, some 430 bytes a stock.
SNAPSHOT_ROW_BYTES = 450
HISTORY_RESERVE, DOWNLOAD_RESERVE, SNAPSHOT_RESERVE = 10, 20, 30  # percent of the limit
# Divisors of a minute, so slowed rounds fall on the same second of every minute and the per-minute amounts stay comparable.
PACES = (5, 6, 10, 12, 15, 20, 30, 60)
SLOWEST = PACES[-1]
MARGIN_SECONDS = 600  # plan for a session this much longer, so an estimate slightly off cannot cost the last minutes


def traffic_day(now: datetime) -> date:
    """The day an allowance belongs to: it turns at 08:00, not at midnight."""
    return (now.astimezone(_TAIPEI) - timedelta(hours=RESET.hour)).date()


def next_reset(now: datetime) -> datetime:
    """The next weekday 08:00. An exchange holiday is not known here; the allowance then returns a day later."""
    day = traffic_day(now) + timedelta(days=1)
    while day.weekday() >= 5:
        day += timedelta(days=1)
    return datetime.combine(day, RESET, _TAIPEI)


def in_session(now: datetime) -> bool:
    local = now.astimezone(_TAIPEI)
    return local.weekday() < 5 and SESSION_START <= local.time() <= SESSION_END


def session_seconds_left(now: datetime) -> int:
    """Seconds of today's session that today's allowance still has to serve; before 08:00 it is yesterday's allowance."""
    local = now.astimezone(_TAIPEI)
    if local.weekday() >= 5 or not RESET <= local.time() <= SESSION_END:
        return 0
    start = max(local, datetime.combine(local.date(), SESSION_START, _TAIPEI))
    return int((datetime.combine(local.date(), SESSION_END, _TAIPEI) - start).total_seconds())


def _spare(used: int, limit: int, reserve: int) -> int:
    return limit - used - limit * reserve // 100


def snapshot_pace(used: int, limit: int, stocks: int, now: datetime, wanted: int) -> int | None:
    """Seconds between two rounds, never faster than the user's `wanted`; None when a round must not be asked for.

    The pace is the nearest one at or below what the remaining session needs, so the busy opening is served faster and the
    rounds slow down to one a minute later in the day."""
    cost = max(1, stocks * SNAPSHOT_ROW_BYTES)
    if not in_session(now):
        return wanted if _spare(used, limit, HISTORY_RESERVE) >= cost else None  # single rounds: a first load, the close
    spare = _spare(used, limit, SNAPSHOT_RESERVE)
    if spare < cost:
        return None
    needed = (session_seconds_left(now) + MARGIN_SECONDS) * cost / spare
    if needed <= wanted:
        return wanted
    return max(wanted, *(pace for pace in PACES if pace <= max(needed, PACES[0])))


def downloads_allowed(used: int, limit: int, stocks: int, now: datetime) -> bool:
    """Optional downloads may use only what the rest of the session does not need at the slowest pace."""
    left = session_seconds_left(now)
    if not left:
        return _spare(used, limit, DOWNLOAD_RESERVE) > 0
    return _spare(used, limit, SNAPSHOT_RESERVE) > (left + MARGIN_SECONDS) * stocks * SNAPSHOT_ROW_BYTES // SLOWEST
