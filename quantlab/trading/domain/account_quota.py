"""How often the futures account may be asked about. Pure rules; no clock, no broker.

The broker's published limits (https://sinotrade.github.io/zh/tutor/limit/, read 2026-12-26):
- list_positions, margin, account_balance, list_profit_loss, list_profit_loss_detail, list_settlements: 25 in five seconds;
- all account queries about futures together: 3,000 a day. The page names no such limit for securities, and it does not say
  when that day turns, so both midnight and 08:00 (the reset of the market-data traffic) are counted;
- beyond a limit the service stops for a minute; repeatedly beyond it the ID is suspended;
- update_status belongs to the orders (250 in ten seconds) and does not count here.

An order is sent only on account facts of at most 30 seconds (that rule is not touched), and only in the day sessions, which
lie within the watch from 08:00 to 14:00. Reading the positions every 15 seconds there takes 1,440 queries and once a minute
in the other 18 hours 1,080: 2,520 a day, held or not. EVENTS is kept for the reads that follow an order, a fill or a doubt.
Outside the watch the facts are older than 30 seconds half of the time: then nothing new is admitted, and nothing could be.
"""

from datetime import datetime, time
from zoneinfo import ZoneInfo

_TAIPEI = ZoneInfo('Asia/Taipei')
WATCH_START, WATCH_END = time(8), time(14)
BUSY_WATCH_START, BUSY_WATCH_END = time(8, 40), time(13, 50)
PER_DAY = 3000
BURST_LIMIT, BURST_SECONDS = 25, 5
MAX_SIM_FUTURES_ACCOUNTS = 4  # five continuously observed accounts need the entire daily allowance just in the day session
MOST = PER_DAY - 50  # the rest is left to the connection and to what was asked before a crash
EVENTS = 300
WATCH, SPARING, REST, SLOWEST = 15, 25, 60, 300  # seconds between two reads; SPARING still keeps the facts within 30
BUSY_WATCH = 27


def watched(now: datetime, accounts: int = 1) -> bool:
    local = now.astimezone(_TAIPEI)
    start, end = (BUSY_WATCH_START, BUSY_WATCH_END) if accounts >= 4 else (WATCH_START, WATCH_END)
    return local.weekday() < 5 and start <= local.time() < end


def watch_seconds_left(now: datetime, accounts: int = 1) -> int:
    """What is still to come of the watch of this calendar day."""
    local = now.astimezone(_TAIPEI)
    start, end = (BUSY_WATCH_START, BUSY_WATCH_END) if accounts >= 4 else (WATCH_START, WATCH_END)
    if local.weekday() >= 5 or local.time() >= end:
        return 0
    begins = max(local, datetime.combine(local.date(), start, _TAIPEI))
    return int((datetime.combine(local.date(), end, _TAIPEI) - begins).total_seconds())


def left(asked_today: int, asked_since_reset: int) -> int:
    return MOST - max(asked_today, asked_since_reset)


def _spare(now: datetime, asked_today: int, asked_since_reset: int, pace: int, accounts: int) -> int:
    """What is left once the rest of the watch has been served at `pace`. Before 08:00 the other count starts anew first."""
    needed = accounts * (watch_seconds_left(now, accounts) // pace)
    before_reset = now.astimezone(_TAIPEI).time() < WATCH_START
    return min(MOST - asked_today - needed, MOST - asked_since_reset - (0 if before_reset else needed))


def read_pace(now: datetime, asked_today: int, asked_since_reset: int, *, held: bool, wanted: bool = False, accounts: int = 1) -> int | None:
    """Seconds between two reads of the positions while nothing happens; None when no more may be spent on waiting.

    held: a position is open or an order is working. Its watch is served to the last query; without one the watch stops
    first, which leaves new positions refused for want of fresh facts. wanted: the user is giving commands."""
    if left(asked_today, asked_since_reset) <= 0:
        return None
    ample = _spare(now, asked_today, asked_since_reset, WATCH, accounts) >= EVENTS
    sparing = BUSY_WATCH if accounts >= 4 else SPARING
    if watched(now, accounts):
        if ample:
            return WATCH
        return sparing if held or _spare(now, asked_today, asked_since_reset, sparing, accounts) >= EVENTS // 3 else None
    if ample:
        return SPARING if wanted else REST
    return SLOWEST * accounts if _spare(now, asked_today, asked_since_reset, sparing, accounts) >= EVENTS // 3 else None
