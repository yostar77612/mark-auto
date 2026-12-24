"""A whole trading day against a broker with one daily allowance, driving the real round, history and budget code."""

from bisect import bisect_right
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from random import Random

from quantlab.trading.application.history_sync import HistorySync
from quantlab.trading.application.market_traffic import TrafficBudget
from quantlab.trading.application.sector_service import SectorService, in_session
from quantlab.trading.application.stock_screener import SCREENER_PRIORITY
from quantlab.trading.domain.live_bars import LiveBar
from quantlab.trading.domain.market_quota import queries_counted
from quantlab.trading.domain.sector import QuoteRow
from quantlab.trading.domain.watch import WatchInstrument, WatchKind
from quantlab.trading.ports.history import HistoryUsage

TAIPEI = timezone(timedelta(hours=8))
LIMIT = 500_000_000
STOCKS = 1998
MIDNIGHT = datetime(2026, 12, 24, tzinfo=TAIPEI)  # a Thursday
BAR_BYTES = 120


def at(hour, minute=0, second=0):
    return MIDNIGHT + timedelta(hours=hour, minutes=minute, seconds=second)


def stock(code):
    return WatchInstrument(f'TWSE:{code}', WatchKind.STOCK, 'TSE', code, 'N' + code, '24')


@dataclass(frozen=True)
class Case:
    name: str
    row_bytes: int = 500
    limit: int = LIMIT
    downloads: int = 0  # surging stocks at 09:10, a year each
    charts: int = 0  # year charts opened one a minute from 09:30
    lag_minutes: int = 0
    unreadable: float = 0.0
    stuck: bool = False
    used_before: float = 0.0  # share spent by something else at 08:01


@dataclass
class Outcome:
    minutes: int
    last_round: str
    paces: tuple
    longest_gap: int
    shortest_gap: int
    used_at_close: float
    lowest_left: float
    closing: bool
    today_after_close: bool
    downloads_left: int
    charts_done: int
    queries: int
    empties: int
    followed_complete: bool


class Broker:
    def __init__(self, clock, case):
        self.clock, self.case, self.connected, self.random = clock, case, True, Random(7)
        self.used, self.today, self.empties, self.queries = case.limit, None, 0, 0
        self.times, self.figures = [at(0)], [case.limit]  # yesterday's allowance is gone
        self.rounds, self.history_calls, self.lowest = [], [], case.limit

    def _roll(self):
        if self.today is None and self.clock() >= at(8):
            self.today, self.used = True, 0
            self._note()

    def _note(self):
        self.times.append(self.clock())
        self.figures.append(self.used)

    def usage(self):
        self._roll()
        if self.case.stuck:
            return HistoryUsage(0, self.case.limit)
        if self.random.random() < self.case.unreadable:
            return None
        seen = bisect_right(self.times, self.clock() - timedelta(minutes=self.case.lag_minutes))
        return HistoryUsage(self.figures[max(0, seen - 1)], self.case.limit)

    def spend(self, size):
        self._roll()
        if self.used >= self.case.limit:
            self.empties += 1
            return False
        self.used += size
        if self.today:
            self.lowest = min(self.lowest, self.case.limit - self.used)
        self._note()
        return True

    def snapshots(self, instruments):
        if not self.spend(len(instruments) * self.case.row_bytes):
            return ()
        now = self.clock()
        self.rounds.append(now)
        return tuple(QuoteRow(code, Decimal(100), Decimal(1), '', 1000, 100, Decimal(1), now) for code in ('1000', '1001'))

    def history(self, instrument, start, end):
        self.queries += queries_counted(self.clock())
        count = max(1, int((end - start) / timedelta(days=7) * 5 * 270))
        if not self.spend(count * BAR_BYTES):
            return ()
        self.history_calls.append((self.clock(), instrument.code, end))
        price = Decimal(100)
        return (LiveBar(instrument.instrument_id, start, start + timedelta(minutes=1), start.date(), 'DAY', price, price, price, price, 1, final=True),) * count


class Coverage:
    """The part of the K-line store that the download worker needs."""

    warning_code, revision = '', 0

    def __init__(self):
        self.covered, self.counts = {}, {}

    def queried_bars(self, day):
        return self.counts.get(day, 0)

    def record_queried_bars(self, day, count):
        self.counts[day] = self.counts.get(day, 0) + count

    def upsert(self, bars, *, source=''):
        return None

    def mark_coverage(self, instrument_id, start, end):
        self.covered.setdefault(instrument_id, []).append((start, end))

    def missing_ranges(self, instrument_id, start, end):
        missing = []
        for first, last in sorted(self.covered.get(instrument_id, ())):
            if first > start:
                missing.append((start, min(first, end)))
            start = max(start, last)
            if start >= end:
                break
        return tuple(item for item in (*missing, (start, end)) if item[0] < item[1])


def run_day(case):
    now = [at(7, 39)]
    broker = Broker(lambda: now[0], case)
    stocks = tuple(stock(str(1000 + index)) for index in range(STOCKS))
    budget = TrafficBudget(lambda: now[0], lambda: STOCKS)
    service = SectorService(lambda: stocks, broker, lambda: now[0], concepts=lambda: ())
    service.usage, service.traffic = broker.usage, budget
    sync = HistorySync(Coverage(), broker, now=lambda: now[0], clock=lambda: now[0].timestamp(), wait=lambda seconds: None, autostart=False)
    sync.budget = budget
    followed = tuple(stock(str(5000 + index)) for index in range(5))  # two indices, the watchlist, the strategy futures
    for index, item in enumerate(followed):
        sync.request(item, now[0] - timedelta(days=2), now[0], index)
    downloads = tuple(stock(str(6000 + index)) for index in range(case.downloads))
    charts = tuple(stock(str(7000 + index)) for index in range(case.charts))
    pending, paces, next_look, opened, used_at_close, before = bool(downloads), [], now[0], 0, None, case.used_before
    while now[0] < at(24 + 7, 30):
        if before and now[0] >= at(8, 1):
            broker.spend(int(case.limit * before))
            before = 0
        sync.resume_if_new_day()
        if pending and now[0] >= at(9, 10):
            pending = False
            for item in downloads:
                sync.request(item, now[0] - timedelta(days=365), at(-11), SCREENER_PRIORITY)
        if opened < len(charts) and now[0] >= at(9, 30 + opened):
            sync.request(charts[opened], now[0] - timedelta(days=365), now[0], 0)
            opened += 1
        sync.after_close(followed)
        while sync.run_next():
            pass
        if now[0] >= next_look:
            if service.round_in() <= 0 and service.due():
                service.refresh()
                shown = service._pace if in_session(now[0]) else None
                if in_session(now[0]) and (not paces or paces[-1][1] != shown):
                    paces.append((now[0].strftime('%H:%M'), shown))
            next_look = now[0] + timedelta(seconds=max(1, service.round_in() or 10))
        if in_session(now[0]):
            used_at_close = broker.used
        now[0] += timedelta(seconds=1 if in_session(now[0]) else 10)
    session = [moment for moment in broker.rounds if in_session(moment)]
    gaps = [int((second - first).total_seconds()) for first, second in zip(session, session[1:])]
    done = {item.code for item in charts if not sync.store.missing_ranges(item.instrument_id, at(-24 * 300), at(9))}
    return Outcome(
        minutes=len({moment.replace(second=0) for moment in session}),
        last_round=session[-1].strftime('%H:%M'),
        paces=tuple(paces),
        longest_gap=max(gaps),
        shortest_gap=min(gaps),
        used_at_close=used_at_close / case.limit,
        lowest_left=broker.lowest / case.limit,
        closing=any(at(13, 35) < moment < at(13, 50) for moment in broker.rounds),
        today_after_close={code for moment, code, _ in broker.history_calls if moment >= at(13, 35) and code.startswith('50')}
        == {item.code for item in followed},
        downloads_left=sum(sync.is_backfilling(item.instrument_id) for item in downloads),
        charts_done=len(done),
        queries=broker.queries,
        empties=broker.empties,
        followed_complete=not any(sync.store.missing_ranges(item.instrument_id, at(-24), at(7, 39)) for item in followed),
    )


CASES = (
    Case('500 B a row'),
    Case('600 B a row', row_bytes=600),
    Case('900 B a row', row_bytes=900),
    Case('15 downloads', downloads=15),
    Case('reading 5 min late', lag_minutes=5),
    Case('reading 30 min late', lag_minutes=30),
    Case('reading 30 min late, 900 B', lag_minutes=30, row_bytes=900),
    Case('30 % unreadable', unreadable=0.3),
    Case('reading stuck at 0', stuck=True),
    Case('40 % used before the open', used_before=0.4),
    Case('12 year charts', charts=12),
    Case('20 year charts', charts=20),
    Case('2 GB', limit=2_000_000_000, downloads=15),
)


if __name__ == '__main__':
    for item in CASES:
        print(item.name, run_day(item), sep='\n   ')
