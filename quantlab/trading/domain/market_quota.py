"""How the broker's daily market-data allowance is shared out. Pure rules; no clock, no broker.

The broker's published limits (https://sinotrade.github.io/zh/tutor/limit/, read 2026-12-24):
- snapshots, ticks and K-line queries share 500 MB, 2 GB or 10 GB a day, returned at 08:00 of a trading day; beyond it
  they answer with empty lists instead of an error;
- those queries together: at most 50 in ten seconds; K-line queries during the session: at most 270 (the page names neither
  the hours nor the period; a weekday from 08:30 to 13:45 is assumed). The quotes of the trading engine take up to 21 of
  the 50, one query a round of at least half a second, and never wait; everything else shares QUERIES_PER_TEN_SECONDS;
- snapshots must not be polled as a live quote source while the market is open. The market-wide round is therefore never
  asked for more often than once a minute, whatever the allowance.

Shares of the daily allowance that a purpose must leave unused, in percent:
    10  any K-line query (also HistorySettings.quota_reserve_ratio)
    11  a market-wide round in session; the pace is planned to end at 13
    15  older history of a chart, so the day's own bars of the watchlist and the strategy futures fit after the close
    20  optional downloads (the stock screener's); early in the session more, falling towards the close
"""

from datetime import date, datetime, time, timedelta
from enum import Enum
from zoneinfo import ZoneInfo

_TAIPEI = ZoneInfo('Asia/Taipei')
SESSION_START, SESSION_END = time(8, 55), time(13, 35)
COUNTED_START, COUNTED_END = time(8, 30), time(13, 45)
RESET = time(8)
SMALLEST_LIMIT = 500_000_000
# Measured 2026-12-24: 612 rounds of 1,998 stocks and no K-line query used up the day's allowance, some 430 bytes a stock.
SNAPSHOT_ROW_BYTES = 450
DEAREST_ROW_BYTES = 2 * SNAPSHOT_ROW_BYTES  # growth of the reading beyond this comes from something else than our rounds
# The trading engine asks in every round of half a second for what it holds, every two seconds for its other contracts, and
# out of the day sessions hardly at all (application/quote_rounds.py). Two held contracts are assumed at least.
ENGINE_START, ENGINE_END = time(8, 40), time(13, 50)
ENGINE_HELD, ENGINE_CONTRACTS = 2, 5
KLINE_BAR_BYTES = 120  # some 65 stock years of 1-minute bars fill 500 MB
PACES = (60, 120, 180, 300, 600)
FASTEST = PACES[0]
QUERIES_PER_TEN_SECONDS = 28
KBARS_PER_SESSION = 260  # of the broker's 270; the rest is left to the trading connection


class Purpose(Enum):
    """Whose K-line query it is, most important first."""

    TODAY = 'TODAY'  # the last days of anything the user follows or a strategy trades
    OLDER = 'OLDER'  # the years behind a chart
    OPTIONAL = 'OPTIONAL'  # downloads nobody is looking at


_RESERVE = {Purpose.TODAY: 10, Purpose.OLDER: 15, Purpose.OPTIONAL: 20}
_QUERIES = {Purpose.TODAY: KBARS_PER_SESSION, Purpose.OLDER: 230, Purpose.OPTIONAL: 130}
ROUND_RESERVE, PLANNED_RESERVE, SINGLE_ROUND_RESERVE = 11, 13, 2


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


def engine_bytes_ahead(now: datetime, contracts: int, held: int) -> int:
    """What the quotes of the trading engine will still take of this allowance; it returns before the next session."""
    local = now.astimezone(_TAIPEI)
    if local.weekday() >= 5 or not RESET <= local.time() < ENGINE_END:
        return 0
    start = max(local, datetime.combine(local.date(), ENGINE_START, _TAIPEI))
    seconds = int((datetime.combine(local.date(), ENGINE_END, _TAIPEI) - start).total_seconds())
    held = max(held, ENGINE_HELD)
    return seconds * (4 * held + max(contracts, ENGINE_CONTRACTS) - held) // 2 * SNAPSHOT_ROW_BYTES


def queries_counted(now: datetime) -> bool:
    """Inside the hours for which the broker limits the number of K-line queries."""
    local = now.astimezone(_TAIPEI)
    return local.weekday() < 5 and COUNTED_START <= local.time() <= COUNTED_END


def _spare(used: int, limit: int, reserve: int) -> int:
    return limit - used - limit * reserve // 100


def round_pace(used: int, limit: int, cost: int, now: datetime, current: int = FASTEST) -> int | None:
    """Seconds between two market-wide rounds of `cost` bytes; None when not even one more may be asked for.

    The fastest pace that lasts until the close. Going faster than `current` needs five percent to spare, so the pace does
    not flip back and forth."""
    if not in_session(now):
        return FASTEST if _spare(used, limit, SINGLE_ROUND_RESERVE) >= cost else None  # one round: a first load, the close
    if _spare(used, limit, ROUND_RESERVE) < cost:
        return None
    left, spare = session_seconds_left(now), _spare(used, limit, PLANNED_RESERVE)
    for pace in PACES:
        need = (left // pace + 1) * cost
        if (need * 105 // 100 if pace < current else need) <= spare:
            return pace
    return PACES[-1]


def bytes_allowed(purpose: Purpose, used: int, limit: int, cost: int, now: datetime) -> bool:
    left = session_seconds_left(now)
    if purpose is not Purpose.OPTIONAL or not left:
        return _spare(used, limit, _RESERVE[purpose]) > 0
    session = (SESSION_END.hour * 60 + SESSION_END.minute - SESSION_START.hour * 60 - SESSION_START.minute) * 60
    reserve = _RESERVE[purpose] + 10 * left // session
    return _spare(used, limit, reserve) > (left // FASTEST + 1) * cost


def queries_allowed(purpose: Purpose, asked: int) -> bool:
    return asked < _QUERIES[purpose]
