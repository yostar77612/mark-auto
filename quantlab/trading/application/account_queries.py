"""The daily count of the futures account queries, and when the positions of an account are read again."""

from collections import deque
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timedelta
from threading import RLock
from typing import Callable
from zoneinfo import ZoneInfo

from quantlab.trading.domain.account_quota import SLOWEST, WATCH, left, read_pace
from quantlab.trading.domain.market_quota import traffic_day
from quantlab.trading.domain.validation import DomainError
from .market_traffic import MemoryTally, TallyStorePort, _turned

_TAIPEI = ZoneInfo('Asia/Taipei')
WANTED = timedelta(minutes=5)
_BURST = 25
_WINDOW = timedelta(seconds=5)


@dataclass(frozen=True)
class AccountQueryTally:
    today: str = ''  # calendar date
    asked_today: int = 0
    traffic_day: str = ''  # turns at 08:00
    asked_since_reset: int = 0


class AccountQueries:
    def __init__(self, now: Callable[[], datetime], store: TallyStorePort = MemoryTally()):
        self.now, self.store = now, store
        self.lock = RLock()
        self.tally = AccountQueryTally(**store.load())
        self.recent: deque[datetime] = deque()

    def _current(self) -> AccountQueryTally:
        now, tally = self.now(), self.tally
        today, reset = now.astimezone(_TAIPEI).date(), traffic_day(now)
        if _turned(tally.today, today):
            tally = replace(tally, today=today.isoformat(), asked_today=0)
        if _turned(tally.traffic_day, reset):
            tally = replace(tally, traffic_day=reset.isoformat(), asked_since_reset=0)
        self.tally = tally
        return tally

    def count(self) -> None:
        """Call before the query: one that fails or never returns counts at the broker as well."""
        with self.lock:
            other = AccountQueryTally(**self.store.load())  # the engine of the other environment counts in the same file
            if (other.today, other.asked_today) > (self.tally.today, self.tally.asked_today):
                self.tally = replace(self.tally, today=other.today, asked_today=other.asked_today)
            if (other.traffic_day, other.asked_since_reset) > (self.tally.traffic_day, self.tally.asked_since_reset):
                self.tally = replace(self.tally, traffic_day=other.traffic_day, asked_since_reset=other.asked_since_reset)
            tally = self._current()
            if left(tally.asked_today, tally.asked_since_reset) <= 0:
                raise DomainError('rate_limited', 'the daily futures account query allowance is used up')
            self.tally = replace(tally, asked_today=tally.asked_today + 1, asked_since_reset=tally.asked_since_reset + 1)
            self.store.save(asdict(self.tally))

    def reserve(self, *, futures: bool) -> None:
        """Reserve a query before calling the broker, including calls that subsequently fail."""
        with self.lock:
            now = self.now()
            while self.recent and now - self.recent[0] >= _WINDOW:
                self.recent.popleft()
            if len(self.recent) >= _BURST:
                raise DomainError('rate_limited', 'the five-second account query allowance is used up')
            if futures:
                self.count()
            self.recent.append(max(now, self.recent[-1]) if self.recent else now)

    def left(self) -> int:
        with self.lock:
            tally = self._current()
            return left(tally.asked_today, tally.asked_since_reset)

    def pace(self, *, held: bool, wanted: bool, accounts: int) -> int | None:
        with self.lock:
            tally = self._current()
            return read_pace(self.now(), tally.asked_today, tally.asked_since_reset, held=held, wanted=wanted, accounts=accounts)


class PositionReads:
    """The orders are looked at in every round; the positions only when they may have changed or their last read is due.

    At once: the first read, any change of an order, a fill or a position on either side, and after a refused round. A read
    that keeps being refused is repeated in every round for five seconds, then ever more slowly, never faster than the
    allowance lasts. The age of the facts is the age of the positions, so nothing downstream takes an old read for a new one.
    """

    def __init__(self, now: Callable[[], datetime], queries: AccountQueries):
        self.now, self.queries = now, queries
        self.wanted_until: datetime | None = None
        self.pace: int | None = WATCH
        self.known: dict[str, object] = {}  # the orders and lots on both sides at the last read
        self.tried: dict[str, datetime] = {}
        self.doubted: dict[str, datetime | None] = {}  # since the first read after the doubt arose
        self.local: dict[str, object] = {}
        self.futures: frozenset[str] = frozenset()

    def begin(self, local: dict[str, object], futures: frozenset[str], *, held: bool) -> None:
        self.local, self.futures = local, futures
        wanted = self.wanted_until is not None and self.now() <= self.wanted_until
        self.pace = self.queries.pace(held=held, wanted=wanted, accounts=max(1, len(futures)))

    def doubt(self, accounts) -> None:
        for account in accounts:
            self.doubted.setdefault(account, None)

    def settled(self) -> None:
        self.doubted.clear()

    def _due(self, account: str, read_at: datetime | None, facts: object, now: datetime) -> bool:
        tried = self.tried.get(account)
        if tried is None or now < tried or facts != self.known.get(account):
            return True
        if account in self.doubted or read_at is None:
            since = self.doubted.setdefault(account, None)
            if since is None:
                self.doubted[account] = since = now
            lasting = (now - since).total_seconds()
            wait = 0 if lasting < 5 else 2 if lasting < 30 else max(WATCH, self.pace or SLOWEST)
            return (now - tried).total_seconds() >= wait
        return self.pace is not None and (now < read_at or (now - read_at).total_seconds() >= self.pace)

    def wanted(self, account: str, read_at: datetime | None, remote: object) -> bool:
        """Whether to read the positions now; counts the read. Raises when there is nothing to go by without one."""
        now, facts = self.now(), (self.local.get(account), remote)
        changed = facts != self.known.get(account)
        if self._due(account, read_at, facts, now):
            futures = account in self.futures
            if not futures or self.queries.left() > 0:
                self.queries.reserve(futures=futures)
                self.known[account], self.tried[account] = facts, now
                return True
            if changed or read_at is None:
                raise DomainError('manual_account_observation_required', 'the account queries of this day are used up')
        elif read_at is None:
            raise DomainError('manual_account_observation_required', 'the last position query failed; the next one waits')
        return False
