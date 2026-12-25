"""The daily count of the futures account queries, and when the positions of an account are read again."""

from dataclasses import asdict, dataclass, replace
from datetime import datetime, timedelta
from threading import RLock
from typing import Callable
from zoneinfo import ZoneInfo

from quantlab.trading.domain.account_quota import BURST_LIMIT, BURST_SECONDS, REST, SLOWEST, SPARING, WATCH, left, read_pace, watched
from quantlab.trading.domain.market_quota import traffic_day
from quantlab.trading.domain.validation import DomainError
from .market_traffic import MemoryTally, TallyStorePort, _turned

_TAIPEI = ZoneInfo('Asia/Taipei')
WANTED = timedelta(minutes=5)


@dataclass(frozen=True)
class AccountQueryTally:
    today: str = ''  # calendar date
    asked_today: int = 0
    traffic_day: str = ''  # turns at 08:00
    asked_since_reset: int = 0
    recent: tuple[float, ...] = ()  # reconnects keep the short limit too


class AccountQueries:
    def __init__(self, now: Callable[[], datetime], store: TallyStorePort = MemoryTally()):
        self.now, self.store = now, store
        self.lock = RLock()
        self.tally = self._load()

    def _load(self) -> AccountQueryTally:
        body = self.store.load()
        body['recent'] = tuple(body.get('recent', ()))
        return AccountQueryTally(**body)

    def _current(self) -> AccountQueryTally:
        now, tally = self.now(), self.tally
        today, reset = now.astimezone(_TAIPEI).date(), traffic_day(now)
        if _turned(tally.today, today):
            tally = replace(tally, today=today.isoformat(), asked_today=0)
        if _turned(tally.traffic_day, reset):
            tally = replace(tally, traffic_day=reset.isoformat(), asked_since_reset=0)
        self.tally = tally
        return tally

    def _combined(self) -> AccountQueryTally:
        other = self._load()  # the engine of the other environment counts in the same file
        tally = self.tally
        if (other.today, other.asked_today) > (tally.today, tally.asked_today):
            tally = replace(tally, today=other.today, asked_today=other.asked_today)
        if (other.traffic_day, other.asked_since_reset) > (tally.traffic_day, tally.asked_since_reset):
            tally = replace(tally, traffic_day=other.traffic_day, asked_since_reset=other.asked_since_reset)
        self.tally = replace(tally, recent=max((tally.recent, other.recent), key=lambda rows: (rows[-1:], len(rows))))
        return self._current()

    def _save(self, tally: AccountQueryTally, *, futures: bool) -> None:
        if futures:
            if left(tally.asked_today, tally.asked_since_reset) <= 0:
                raise DomainError('rate_limited', 'the daily futures account query allowance is used up')
            tally = replace(tally, asked_today=tally.asked_today + 1, asked_since_reset=tally.asked_since_reset + 1)
        self.tally = tally
        self.store.save(asdict(tally))

    def count(self) -> None:
        """Account for a known futures read without observing its burst timestamp."""
        with self.lock:
            self._save(self._combined(), futures=True)

    def reserve(self, *, futures: bool) -> None:
        """Reserve a query before calling the broker, including calls that subsequently fail."""
        with self.lock:
            tally = self._combined()
            now = self.now().timestamp()
            recent = tuple(asked for asked in tally.recent if now - asked < BURST_SECONDS)
            if len(recent) >= BURST_LIMIT:
                raise DomainError('rate_limited', 'the five-second account query allowance is used up')
            asked = max(now, recent[-1]) if recent else now
            self._save(replace(tally, recent=(*recent, asked)), futures=futures)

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
        self.stock_pace = WATCH
        self.known: dict[str, object] = {}  # the orders and lots on both sides at the last read
        self.tried: dict[str, datetime] = {}
        self.doubted: dict[str, datetime | None] = {}  # since the first read after the doubt arose
        self.local: dict[str, object] = {}
        self.futures: frozenset[str] = frozenset()

    def begin(self, local: dict[str, object], futures: frozenset[str], *, held: bool) -> None:
        self.local, self.futures = local, futures
        now = self.now()
        wanted = self.wanted_until is not None and now <= self.wanted_until
        self.pace = self.queries.pace(held=held, wanted=wanted, accounts=max(1, len(futures)))
        self.stock_pace = WATCH if watched(now) else SPARING if wanted else REST

    def doubt(self, accounts) -> None:
        for account in accounts:
            self.doubted.setdefault(account, None)

    def settled(self) -> None:
        self.doubted.clear()

    def _due(self, account: str, read_at: datetime | None, facts: object, now: datetime) -> bool:
        tried = self.tried.get(account)
        if tried is None or now < tried or facts != self.known.get(account):
            return True
        pace = self.pace if account in self.futures else self.stock_pace
        if account in self.doubted or read_at is None:
            since = self.doubted.setdefault(account, None)
            if since is None:
                self.doubted[account] = since = now
            lasting = (now - since).total_seconds()
            wait = 0 if lasting < 5 else 2 if lasting < 30 else max(WATCH, pace or SLOWEST)
            return (now - tried).total_seconds() >= wait
        return pace is not None and (now < read_at or (now - read_at).total_seconds() >= pace)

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
