"""A whole trading day against a broker with one daily allowance, driving the real round, history and budget code."""

from bisect import bisect_right
from dataclasses import dataclass
from datetime import datetime, time, timedelta, timezone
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


DAYS = (0, 1, 4)  # Thursday, Friday, Monday


def at(hour, minute=0, second=0, day=0):
    return MIDNIGHT + timedelta(days=day, hours=hour, minutes=minute, seconds=second)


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
    others: tuple = ()  # (hour, minute, share of the limit) spent by another program
    wrong: tuple = ()  # (hour, minute, share): what the reading claims during that one minute
    late_reset: int = 0  # seconds after 08:00
    restarts: tuple = ()  # (hour, minute, second)
    days: int = 1
    events_on: int = 0  # the day (0, 1, 2) of others, wrong and restarts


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
    readings: int


class Broker:
    def __init__(self, clock, case):
        self.clock, self.case, self.connected, self.random = clock, case, True, Random(7)
        self.used, self.reset, self.empties, self.queries, self.readings = case.limit, -1, 0, [0, 0, 0], 0
        self.times, self.figures = [at(0)], [case.limit]  # the allowance of the day before is gone
        self.rounds, self.history_calls, self.lowest = [], [], [case.limit] * 3
        self.bad = {at(hour, minute, day=DAYS[case.events_on]): int(share * case.limit) for hour, minute, share in case.wrong}

    def day(self):
        return max((index for index, day in enumerate(DAYS) if self.clock() >= at(8, day=day)), default=0)

    def _roll(self):
        index = max((index for index, day in enumerate(DAYS) if self.clock() >= at(8, 0, self.case.late_reset, day)), default=-1)
        if index != self.reset:
            self.reset, self.used = index, 0
            self.times.append(at(8, 0, self.case.late_reset, DAYS[index]))
            self.figures.append(0)

    def _note(self):
        self.times.append(self.clock())
        self.figures.append(self.used)

    def usage(self):
        self._roll()
        self.readings += 1
        if self.case.stuck:
            return HistoryUsage(0, self.case.limit)
        if self.random.random() < self.case.unreadable:
            return None
        wrong = self.bad.get(self.clock().replace(second=0, microsecond=0))
        if wrong is not None:
            return HistoryUsage(wrong, self.case.limit)
        seen = bisect_right(self.times, self.clock() - timedelta(minutes=self.case.lag_minutes))
        return HistoryUsage(self.figures[max(0, seen - 1)], self.case.limit)

    def spend(self, size):
        self._roll()
        if self.used >= self.case.limit:
            self.empties += 1
            return False
        self.used += size
        if self.reset >= 0 and self.reset == self.day():
            self.lowest[self.reset] = min(self.lowest[self.reset], self.case.limit - self.used)
        self._note()
        return True

    def snapshots(self, instruments):
        if not self.spend(len(instruments) * self.case.row_bytes):
            return ()
        now = self.clock()
        self.rounds.append(now)
        return tuple(QuoteRow(code, Decimal(100), Decimal(1), '', 1000, 100, Decimal(1), now) for code in ('1000', '1001'))

    def history(self, instrument, start, end):
        self.queries[self.day()] += queries_counted(self.clock())
        count = max(1, int((end - start) / timedelta(days=7) * 5 * 270))
        if not self.spend(count * BAR_BYTES):
            return ()
        self.history_calls.append((self.clock(), instrument.code, end))
        price = Decimal(100)
        return (LiveBar(instrument.instrument_id, start, start + timedelta(minutes=1), start.date(), 'DAY', price, price, price, price, 1, final=True),) * count


class DictStore:
    """The tally file."""

    def __init__(self):
        self.body = {}

    def load(self):
        return dict(self.body)

    def save(self, body):
        self.body = dict(body)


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


class App:
    """One start of the program; the K-line store and the tally file outlive it."""

    def __init__(self, clock, broker, coverage, tally, followed):
        stocks = tuple(stock(str(1000 + index)) for index in range(STOCKS))
        self.service = SectorService(lambda: stocks, broker, clock, concepts=lambda: ())
        self.budget = TrafficBudget(clock, lambda: STOCKS, tally)
        self.service.usage, self.service.traffic = broker.usage, self.budget
        self.sync = HistorySync(coverage, broker, now=clock, clock=lambda: clock().timestamp(), wait=lambda seconds: None, autostart=False)
        self.sync.budget = self.budget
        for index, item in enumerate(followed):
            self.sync.request(item, clock() - timedelta(days=2), clock(), index)
        self.next_look, self.background_day = clock(), None

    def step(self, now, followed, future):
        self.sync.resume_if_new_day()
        self.sync.after_close(followed)
        local = now.astimezone(TAIPEI)
        if local.weekday() < 5 and local.time() >= time(13, 46) and self.background_day != local.date():
            self.background_day = local.date()  # as MarketTerminalService does for the strategy futures
            start = local.replace(hour=8, minute=45, second=0)
            self.sync.request(future, start, start + timedelta(hours=5), 50, force=True)
        while self.sync.run_next():
            pass
        if now < self.next_look:
            return False
        looked = self.service.round_in() <= 0 and self.service.due()
        if looked:
            self.service.refresh()
        self.next_look = now + timedelta(seconds=max(1, self.service.round_in() or 10))
        return looked


def run_days(case):
    now = [at(7, 39)]
    broker, coverage, tally = Broker(lambda: now[0], case), Coverage(), DictStore()
    followed = tuple(stock(str(5000 + index)) for index in range(5))  # two indices, the watchlist
    future = stock('5009')
    app = App(lambda: now[0], broker, coverage, tally, followed)
    events = [(at(hour, minute, day=DAYS[case.events_on]), 'others', share) for hour, minute, share in case.others]
    events += [(at(*moment, day=DAYS[case.events_on]), 'restart', 0) for moment in case.restarts]
    downloads, charts = {}, {}
    for index, day in enumerate(DAYS[: case.days]):
        downloads[index] = [stock(str(6000 + 100 * index + number)) for number in range(case.downloads)]
        charts[index] = [stock(str(7000 + 100 * index + number)) for number in range(case.charts)]
        events.append((at(9, 10, day=day), 'downloads', index))
        events += [(at(9, 30 + number, day=day), 'chart', item) for number, item in enumerate(charts[index])]
    events.sort(key=lambda event: event[0])
    paces, at_close = [[] for _ in DAYS], [0] * 3
    while now[0] < at(24 + 7, 59, day=DAYS[case.days - 1]):
        while events and events[0][0] <= now[0]:
            _, kind, value = events.pop(0)
            if kind == 'others':
                broker.spend(int(case.limit * value))
            elif kind == 'restart':
                app = App(lambda: now[0], broker, coverage, tally, followed)
            elif kind == 'chart':
                app.sync.request(value, now[0] - timedelta(days=365), now[0], 0)
            else:
                for item in downloads[value]:
                    app.sync.request(item, now[0] - timedelta(days=365), at(-11, day=DAYS[value]), SCREENER_PRIORITY)
        looked, session, day = app.step(now[0], followed, future), in_session(now[0]), broker.day()
        if session:
            at_close[day] = broker.used
            shown = app.service._pace
            if looked and (not paces[day] or paces[day][-1][1] != shown):
                paces[day].append((now[0].strftime('%H:%M'), shown))
        now[0] += timedelta(seconds=1 if session else 10 if now[0].weekday() < 5 else 60)
    return [_outcome(case, index, broker, coverage, paces[index], at_close[index], downloads[index], charts[index]) for index in range(case.days)]


def _outcome(case, index, broker, coverage, paces, used, downloads, charts):
    day = DAYS[index]
    begin, end = at(8, day=day), at(24 + 8, day=day)
    session = [moment for moment in broker.rounds if begin <= moment < end and in_session(moment)]
    gaps = [int((second - first).total_seconds()) for first, second in zip(session, session[1:])] or [0]
    evening = {code for moment, code, _ in broker.history_calls if at(13, 35, day=day) <= moment < end}

    def missing(items, until):
        return [item for item in items if coverage.missing_ranges(item.instrument_id, at(-24 * 300, day=day), until)]

    return Outcome(
        minutes=len({moment.replace(second=0, microsecond=0) for moment in session}),
        last_round=session[-1].strftime('%H:%M') if session else '',
        paces=tuple(paces),
        longest_gap=max(gaps),
        shortest_gap=min(gaps),
        used_at_close=round(used / case.limit, 3),
        lowest_left=round(broker.lowest[index] / case.limit, 3),
        closing=any(at(13, 35, day=day) < moment < at(14, day=day) for moment in broker.rounds),
        today_after_close=evening >= {'5000', '5001', '5002', '5003', '5004', '5009'},
        downloads_left=len(missing(downloads, at(-11, day=day))),
        charts_done=len(charts) - len(missing(charts, at(9, day=day))),
        queries=broker.queries[index],
        empties=broker.empties,
        readings=broker.readings,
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
    Case('40 % used before the open', others=((8, 1, 0.4),)),
    Case('12 year charts', charts=12),
    Case('20 year charts', charts=20),
    Case('2 GB', limit=2_000_000_000, downloads=15),
)
# What really happens comes together: three trading days each.
COMBINED = (
    Case('another program takes 30 % at 10:30', others=((10, 30, 0.3),), days=3),
    Case('one reading says 99 % at 09:30', wrong=((9, 30, 0.99),), days=3),
    Case('one reading says 95 % at 09:01, 30 min late', wrong=((9, 1, 0.95),), lag_minutes=30, days=3),
    Case('30 min late, 900 B, 15 downloads', lag_minutes=30, row_bytes=900, downloads=15, days=3),
    Case('30 min late, 15 downloads, 12 charts', lag_minutes=30, downloads=15, charts=12, days=3),
    Case(
        '5 min late, others 20 %, 99 % once, 10 downloads, 6 charts',
        lag_minutes=5,
        others=((11, 0, 0.2),),
        wrong=((10, 15, 0.99),),
        downloads=10,
        charts=6,
        days=3,
    ),
    Case(
        'reset 15 s late, two restarts, 10 downloads, 6 charts', late_reset=15, restarts=((9, 40, 5), (9, 40, 20), (11, 15, 0)), downloads=10, charts=6, days=3
    ),
    Case('reset 20 min late, restart after a bad reading', late_reset=1200, wrong=((9, 59, 0.99),), restarts=((10, 0, 30),), days=3),
    Case(
        'everything on the Friday',
        lag_minutes=5,
        unreadable=0.2,
        late_reset=15,
        others=((12, 0, 0.15),),
        wrong=((9, 30, 0.97),),
        restarts=((10, 40, 7),),
        downloads=15,
        charts=12,
        days=3,
        events_on=1,
    ),
    Case('one reading says 99 % at 13:25', wrong=((13, 25, 0.99),), days=3),
)


if __name__ == '__main__':
    for item in (*CASES, *COMBINED):
        print(item.name)
        for result in run_days(item):
            print('   ', result, flush=True)
