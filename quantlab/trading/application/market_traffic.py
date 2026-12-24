"""One tally of the daily market-data allowance for the market-wide rounds and the K-line queries."""

from dataclasses import asdict, dataclass, replace
from datetime import datetime, timedelta
from threading import RLock
from typing import Callable, Protocol
from zoneinfo import ZoneInfo

from quantlab.trading.domain.market_quota import (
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
READING_DELAY = timedelta(minutes=45)  # a changed pace shows in a late reading only after this long
MEASURED_ROUNDS = 5  # two usage readings this many rounds apart tell what a row really costs


@dataclass(frozen=True)
class TrafficTally:
    """What this workspace asked for on one traffic day; kept on disk so that a restart does not start from nothing."""

    day: str = ''
    anchor: int = 0  # the broker's figure when it was first readable
    rows: int = 0
    bars: int = 0
    session: str = ''  # calendar date of the counted K-line queries
    queries: int = 0


class TallyStorePort(Protocol):
    def load(self) -> dict: ...
    def save(self, body: dict) -> None: ...


class MemoryTally:
    def load(self) -> dict:
        return {}

    def save(self, body: dict) -> None:
        return None


class TrafficBudget:
    """Never trusts a single source: the usage reading may be missing, late or stuck, and our own tally misses other programs.

    The larger of the two counts. The cost of a snapshot row is measured from the growth of the reading and never taken for
    less than the known figure."""

    def __init__(self, now: Callable[[], datetime], stocks: Callable[[], int], store: TallyStorePort = MemoryTally()):
        self.now, self.stocks, self.store = now, stocks, store
        self.lock = RLock()
        self.tally = TrafficTally(**store.load())
        self.limit = SMALLEST_LIMIT
        self.row_bytes = SNAPSHOT_ROW_BYTES
        self.answered_at: datetime | None = None  # the last query that returned data
        self._reading: int | None = None
        self._base: tuple[int, int, int] | None = None
        self._pace = FASTEST
        self._measure_from: datetime | None = None

    def _roll(self) -> None:
        now = self.now()
        if self.tally.day != traffic_day(now).isoformat():
            self.tally = replace(self.tally, day=traffic_day(now).isoformat(), anchor=0, rows=0, bars=0)
            self._reading, self._base, self._pace = None, None, FASTEST
        if self.tally.session != now.astimezone(_TAIPEI).date().isoformat():
            self.tally = replace(self.tally, session=now.astimezone(_TAIPEI).date().isoformat(), queries=0)

    def _change(self, **values: int) -> None:
        self.tally = replace(self.tally, **values)
        self.store.save(asdict(self.tally))

    def observe(self, usage: HistoryUsage | None) -> None:
        if usage is None:
            return
        with self.lock:
            self._roll()
            self.limit, used, tally = usage.limit_bytes, usage.used_bytes, self.tally
            if self._reading is None and not (tally.rows or tally.bars):
                self._change(anchor=used)
            elif self._reading is not None and used < self._reading:  # the reset at 08:00 reached the reading late
                self._change(anchor=min(tally.anchor, used))
                self._base = None
            elif self._reading is not None and used > self._reading:
                self._measure(used)
            self._reading = used

    def _measure(self, used: int) -> None:
        """Compare readings only where they move: a late reading then cancels out."""
        if self._measure_from is not None and self.now() < self._measure_from:
            return
        if self._base is None:
            self._base = used, self.tally.rows, self.tally.bars
            return
        first, rows, bars = self._base
        rows, bars = self.tally.rows - rows, self.tally.bars - bars
        if rows >= MEASURED_ROUNDS * max(1, self.stocks()):
            self.row_bytes = max(SNAPSHOT_ROW_BYTES, (used - first - bars * KLINE_BAR_BYTES) // rows)

    def used(self) -> int:
        with self.lock:
            self._roll()
            own = self.tally.anchor + self.tally.rows * self.row_bytes + self.tally.bars * KLINE_BAR_BYTES
            return max(own, self._reading or 0)

    def round_pace(self) -> int | None:
        with self.lock:
            pace = round_pace(self.used(), self.limit, self.stocks() * self.row_bytes, self.now(), self._pace)
            if pace is not None and pace != self._pace:
                self._pace, self._base, self._measure_from = pace, None, self.now() + READING_DELAY
            return pace

    def allows(self, purpose: Purpose) -> bool:
        with self.lock:
            used, now = self.used(), self.now()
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
            self._change(rows=self.tally.rows + rows, bars=self.tally.bars + bars)
            if answered:
                self.answered_at = self.now()
