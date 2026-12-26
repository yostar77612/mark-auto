"""One tally of the daily market-data allowance for the market-wide rounds and the K-line queries."""

from collections import deque
from dataclasses import asdict, dataclass, replace
from datetime import date, datetime, timedelta
from threading import RLock
from typing import Callable, Protocol
from zoneinfo import ZoneInfo

from quantlab.trading.domain.market_quota import (
    DEAREST_ROW_BYTES,
    FASTEST,
    KBARS_PER_SESSION,
    KLINE_BAR_BYTES,
    SMALLEST_LIMIT,
    SNAPSHOT_ROW_BYTES,
    Purpose,
    bytes_allowed,
    queries_allowed,
    queries_counted,
    round_pace,
    traffic_day,
)
from quantlab.trading.domain.validation import DomainError
from quantlab.trading.ports.history import HistoryUsage

_TAIPEI = ZoneInfo('Asia/Taipei')
MEASURE_SPAN = timedelta(minutes=10)  # the cost of a row is the growth of the reading over about this long
MEASURED_ROUNDS = 3


@dataclass(frozen=True)
class TrafficTally:
    """What was asked for on one traffic day; kept on disk so that a restart does not start from nothing."""

    day: str = ''
    spent: int = 0  # our own estimate of the bytes of our queries
    extra: int = 0  # how much more than that the broker's figure has shown
    reading: int = 0  # the broker's last figure
    session: str = ''  # calendar date of the counted K-line queries
    queries: int = 0
    asked: float = 0.0  # when the last market-wide round was asked for (epoch seconds)


def _turned(current: str, today: date) -> bool:
    """A clock that is a day behind for a while must not empty the tally; one that was far ahead must not freeze it."""
    return not current or not date.fromisoformat(current) - timedelta(days=1) <= today <= date.fromisoformat(current)


class TallyStorePort(Protocol):
    def load(self) -> dict: ...
    def save(self, body: dict) -> None: ...


class MemoryTally:
    def load(self) -> dict:
        return {}

    def save(self, body: dict) -> None:
        return None


class TrafficBudget:
    """Used = what our own queries cost by estimate, plus whatever the broker's reading has shown on top of that.

    The reading may be missing, late, stuck or wrong for a moment, and our estimate misses other programs, so neither is
    trusted alone. The surplus only grows while the reading grows, and is taken anew when the reading falls: the reset at
    08:00 that arrived late, or one wrong figure put right. The cost of a row is what the reading grew by per row lately,
    within fixed bounds, and is used only for rows still to come."""

    def __init__(self, now: Callable[[], datetime], stocks: Callable[[], int], store: TallyStorePort = MemoryTally()):
        self.now, self.stocks, self.store = now, stocks, store
        self.lock = RLock()
        self.tally = TrafficTally(**store.load())
        self.limit = SMALLEST_LIMIT
        self.row_bytes = SNAPSHOT_ROW_BYTES
        self.answered_at: datetime | None = None  # the last query that returned data
        self.engine_ahead: Callable[[], int] = lambda: 0  # what the trading engine will still need of this day
        self._rows = self._bars = 0
        self._samples: deque[tuple[datetime, int, int, int]] = deque()  # when, reading, rows and bars asked for until then
        self._pace = FASTEST

    def reload(self) -> None:
        """Take over what another engine of the same program has asked for since; see tally_path in runtime.sector_board."""
        with self.lock:
            other = TrafficTally(**self.store.load())
            if (other.day, other.spent) > (self.tally.day, self.tally.spent):
                self.tally = replace(self.tally, day=other.day, spent=other.spent, extra=other.extra, reading=other.reading)
            if (other.session, other.queries) > (self.tally.session, self.tally.queries):
                self.tally = replace(self.tally, session=other.session, queries=other.queries)
            self.tally = replace(self.tally, asked=max(self.tally.asked, other.asked))

    def _roll(self) -> None:
        now = self.now()
        day, session = traffic_day(now), now.astimezone(_TAIPEI).date()
        if _turned(self.tally.day, day):
            self.tally = replace(self.tally, day=day.isoformat(), spent=0, extra=0, reading=0)
            self.row_bytes, self._pace = SNAPSHOT_ROW_BYTES, FASTEST
            self._samples.clear()
        if _turned(self.tally.session, session):
            self.tally = replace(self.tally, session=session.isoformat(), queries=0)

    def _change(self, **values: float) -> None:
        self.tally = replace(self.tally, **values)
        self.store.save(asdict(self.tally))

    def observe(self, usage: HistoryUsage | None) -> None:
        if usage is None:
            return
        with self.lock:
            self._roll()
            self.limit, surplus = usage.limit_bytes, max(0, usage.used_bytes - self.tally.spent)
            if usage.used_bytes >= self.tally.reading:
                surplus = max(surplus, self.tally.extra)
            self._measure(usage.used_bytes)
            if (surplus, usage.used_bytes) != (self.tally.extra, self.tally.reading):
                self._change(extra=surplus, reading=usage.used_bytes)

    def _measure(self, reading: int) -> None:
        now, samples = self.now(), self._samples
        if samples and reading == samples[-1][1]:
            return  # a reading that stands still says nothing about the cost
        samples.append((now, reading, self._rows, self._bars))
        while len(samples) > 1 and now - samples[1][0] >= MEASURE_SPAN and self._rows - samples[1][2] >= MEASURED_ROUNDS * self.stocks():
            samples.popleft()
        since, first, rows, bars = samples[0]
        rows, bars = self._rows - rows, self._bars - bars
        if rows and now - since >= MEASURE_SPAN and rows >= MEASURED_ROUNDS * self.stocks():
            cost = (reading - first - bars * KLINE_BAR_BYTES) // rows
            self.row_bytes = min(max(cost, SNAPSHOT_ROW_BYTES), DEAREST_ROW_BYTES)

    def used(self) -> int:
        with self.lock:
            self._roll()
            return self.tally.spent + self.tally.extra

    def asked_for_round(self) -> None:
        with self.lock:
            self._change(asked=self.now().timestamp())

    def last_round(self) -> float:
        """Epoch seconds of the last market-wide round. After a clock was put back it counts as asked for just now."""
        with self.lock:
            now = self.now().timestamp()
            if self.tally.asked > now:
                self._change(asked=now)
            return self.tally.asked

    def round_pace(self) -> int | None:
        with self.lock:
            pace = round_pace(self.used() + self.engine_ahead(), self.limit, self.stocks() * self.row_bytes, self.now(), self._pace)
            self._pace = pace or self._pace
            return pace

    def allows(self, purpose: Purpose) -> bool:
        with self.lock:
            used, now = self.used() + self.engine_ahead(), self.now()
            if queries_counted(now) and not queries_allowed(purpose, self.tally.queries):
                return False
            return bytes_allowed(purpose, used, self.limit, self.stocks() * self.row_bytes, now)

    def count_kbars_query(self) -> None:
        """Call before every K-line query, whoever asks; refuses the one that would come too close to the broker's limit."""
        with self.lock:
            self._roll()
            if not queries_counted(self.now()):
                return
            if self.tally.queries >= KBARS_PER_SESSION:
                raise DomainError('history_quota_low', 'K-line queries of this session are used up')
            self._change(queries=self.tally.queries + 1)

    def spent(self, *, rows: int = 0, bars: int = 0, answered: bool) -> None:
        with self.lock:
            self._roll()
            self._rows, self._bars = self._rows + rows, self._bars + bars
            self._change(spent=self.tally.spent + rows * self.row_bytes + bars * KLINE_BAR_BYTES)
            if answered:
                self.answered_at = self.now()
