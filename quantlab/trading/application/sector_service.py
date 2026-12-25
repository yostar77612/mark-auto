"""Sector ranking from market-wide snapshot rounds; read-only, fail-closed on stale or missing data."""

from collections import deque
import logging
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from threading import RLock
from typing import Callable
from zoneinfo import ZoneInfo

from quantlab.trading.domain.concept_groups import BUILTIN_GROUPS, ConceptGroup
from quantlab.trading.domain.industry_names import industry_name
from quantlab.trading.domain.market_quota import FASTEST, SESSION_END, SESSION_START, next_reset
from quantlab.trading.domain.market_quota import in_session as in_session
from quantlab.trading.domain.sector_alerts import SectorAlert
from quantlab.trading.domain.sector import QuoteRow, SectorGroup, SectorStat, compute_stats, eligible_stock, sort_stats
from quantlab.trading.domain.validation import DomainError
from quantlab.trading.domain.watch import WatchInstrument, WatchKind
from quantlab.trading.ports.history import HistoryUsage
from quantlab.trading.ports.sector import SnapshotSourcePort
from .market_traffic import TrafficBudget
from .sector_contracts import MemberView, MonitorCount, SectorBoardView, ShareBaseline

_TAIPEI = ZoneInfo('Asia/Taipei')
logger = logging.getLogger(__name__)
STALE_SECONDS = FASTEST + 30
FAILED_STALE_SECONDS = 30
CLOSED_BACKOFF = (0, 20, 60, 120)  # seconds before the next try after 1, 2, ... failures in a row outside the session
RETRY = timedelta(minutes=5)
EMPTY_TRIES = 3  # so many empty answers in a row mean that the allowance is gone, whatever the usage reading says
QUOTA_RECHECK = timedelta(minutes=10)
HOLIDAY_KNOWN, HOLIDAY_RECHECK = time(9, 5), timedelta(minutes=15)
# Rounds in session start between these seconds of a minute, so every minute has its own and all are about equally long.
_ROUND_SECOND, _ROUND_SECOND_LAST = 40, 55
_SHIFT = 25  # at most so many seconds later than the pace asks for, or the board would call its own quotes late


def _quotes_are_from_today(rows: dict[str, QuoteRow], fetched: datetime) -> bool:
    """In session, at least one quote must carry today's (Taipei) date; outside it nothing is judged."""
    if not in_session(fetched):
        return True
    today = fetched.astimezone(_TAIPEI).date()
    # any(), not max(): one stray future-dated row must not switch a whole trading day off.
    return any(row.at.astimezone(_TAIPEI).date() == today for row in rows.values())


def _next_opportunity(now: datetime) -> datetime:
    """When an answer can differ from the last one: the traffic reset (a little later, it may lag) or the session."""
    local = now.astimezone(_TAIPEI)
    start = datetime.combine(local.date(), SESSION_START, _TAIPEI)
    reset = next_reset(now) + timedelta(seconds=30)
    return min(start, reset) if local.weekday() < 5 and local < start else reset


def industry_groups(stocks: tuple[WatchInstrument, ...]) -> tuple[SectorGroup, ...]:
    by_category: dict[str, list[str]] = {}
    for item in stocks:
        if item.category:
            by_category.setdefault(item.category, []).append(item.code)
    return tuple(SectorGroup('industry.' + code, industry_name(code), 'INDUSTRY', tuple(codes)) for code, codes in sorted(by_category.items()))


class SectorService:
    def __init__(
        self,
        directory: Callable[[], tuple[WatchInstrument, ...]],
        source: SnapshotSourcePort,
        now: Callable[[], datetime],
        *,
        concepts: Callable[[], tuple[ConceptGroup, ...]] = lambda: BUILTIN_GROUPS,
        interval_seconds: int = 10,
    ):
        self.directory, self.source, self.now, self.concepts = directory, source, now, concepts
        self.interval_seconds = interval_seconds
        self.lock = RLock()
        self._rows: dict[str, QuoteRow] = {}
        self._stats: tuple[SectorStat, ...] = ()
        self._groups: dict[str, SectorGroup] = {}
        self._fetched_at: datetime | None = None
        self._failed = False
        self._first_limit_up: dict[str, datetime] = {}
        self._limit_day: date | None = None
        self._data_is_today = True
        self._generation = 0
        self.usage: Callable[[], HistoryUsage | None] = lambda: None
        self.traffic = TrafficBudget(lambda: self.now(), lambda: len(self.stocks()))
        self._pace: int | None = FASTEST  # None while the rounds are paused
        # A clock that nobody can set, given by the runtime: putting the wall clock forward must not shorten the minute.
        self.clock: Callable[[], float] | None = None
        self._asked_clock = float('-inf')
        self._notice = ''
        self._failures, self._failed_in_session = 0, False
        self._retry_at: datetime | None = None
        self._closing_day: date | None = None
        self._failed_closing = False  # the failed round was the extra after-close one, so its retry is too
        # True while on_round runs for the one extra after-close round (see due): the sector hooks skip it.
        self.after_close_round = False
        self._alerts: deque[SectorAlert] = deque(maxlen=200)
        self.on_round: Callable[[datetime, tuple[SectorStat, ...]], tuple[SectorAlert, ...]] = lambda now, stats: ()
        self.on_alert: Callable[[SectorAlert], None] = lambda alert: None
        self.monitor_info: Callable[[], tuple[tuple[str, ...], tuple[tuple[str, int, int], ...]]] = lambda: ((), ())
        self.side_ratio: Callable[[str], Decimal | None] = lambda code: None
        self.share_baselines: Callable[[], tuple[ShareBaseline, ...]] = lambda: ()

    def stocks(self) -> tuple[WatchInstrument, ...]:
        return tuple(item for item in self.directory() if item.kind is WatchKind.STOCK and eligible_stock(item.code))

    def groups(self) -> tuple[SectorGroup, ...]:
        concept = tuple(SectorGroup(group.id, group.name, 'CONCEPT', group.codes) for group in self.concepts())
        return (*industry_groups(self.stocks()), *concept)

    def _closing_due(self, now: datetime) -> bool:
        """One weekday round after the session ends, so the stock screener judges the final day totals."""
        local = now.astimezone(_TAIPEI)
        return local.weekday() < 5 and local.time() > SESSION_END and self._closing_day != local.date()

    def due(self) -> bool:
        """One round when nothing is loaded yet or after a failure; rounds continue in session and once after close."""
        if not self.source.connected:
            return False
        with self.lock:
            now = self.now()
            if self._retry_at is not None and now < self._retry_at:
                return False
            return not self._rows or self._failed or in_session(now) or self._closing_due(now)

    def round_in(self) -> float:
        """Seconds until the next round may be asked for in session, at a fixed second of the minute; 0 when nothing forbids it.

        Holds across a reconnect and a restart: the broker's rule against polling does not start anew with either."""
        with self.lock:
            now = self.now()
            if not in_session(now):
                return 0
            earliest = self.traffic.last_round() + (self._pace or FASTEST)
            late = (earliest - _ROUND_SECOND) % 60  # a slow timer moves the rounds a little, never closer together
            start = earliest if late < _ROUND_SECOND_LAST - _ROUND_SECOND else earliest + min(60 - late, _SHIFT)
            held = 0 if self.clock is None else self._asked_clock + FASTEST - self.clock()
            return max(0, start - now.timestamp(), held)

    def _budgeted(self, now: datetime) -> bool:
        """Choose the pace that lasts until the close, or put the round off when the allowance is needed elsewhere."""
        self.traffic.observe(self.usage())
        pace = self.traffic.round_pace()
        with self.lock:
            self._pace = pace
            if pace is None:
                self._notice = 'QUOTA_PAUSED'
                close = datetime.combine(now.astimezone(_TAIPEI).date(), SESSION_END, _TAIPEI) + timedelta(seconds=1)
                self._retry_at = min(now + QUOTA_RECHECK, close) if in_session(now) else _next_opportunity(now)
                return False
            self.traffic.asked_for_round()
            if self.clock is not None:
                self._asked_clock = self.clock()
            return True

    def _round_failed(self, now: datetime, notice: str) -> None:
        """In session the next minute tries again. Outside it a few quick tries, then every five minutes, so the closing
        round is made up for; only empty answers wait for the next day's allowance."""
        during = in_session(now)
        self._failures = self._failures + 1 if self._failed_in_session == during else 1
        self._failed_in_session, self._notice = during, notice
        gone = notice == 'NO_DATA' and self._failures >= EMPTY_TRIES
        if during:
            self._retry_at = now + RETRY if gone else None
        elif gone:
            self._retry_at = _next_opportunity(now)
        elif self._failures <= len(CLOSED_BACKOFF):
            self._retry_at = now + timedelta(seconds=CLOSED_BACKOFF[self._failures - 1])
        else:
            self._retry_at = now + RETRY

    def traffic_notice(self) -> tuple[str, datetime | None]:
        """Why the quotes are slower, paused or old, and when the allowance returns; empty when nothing is wrong."""
        with self.lock:
            now = self.now()
            wanted = in_session(now) or not self._rows or self._failed or self._closing_due(now)
            if not self._notice or not self._data_is_today or not wanted:
                return '', None
            return self._notice, next_reset(now) if self._notice == 'QUOTA_PAUSED' else None

    def status(self) -> str:
        """OFFLINE, EMPTY, CLOSED, STALE or LIVE, the same state the board shows."""
        with self.lock:
            return self._state(self.now())

    def quotes(self) -> dict[str, QuoteRow]:
        """The last accepted round, copied so callers can work outside the lock."""
        with self.lock:
            return dict(self._rows)

    def refresh(self) -> None:
        stocks = self.stocks()
        if not stocks:
            return
        with self.lock:
            generation = self._generation
            now = self.now()
            extra_closing = bool(self._rows) and not in_session(now) and self._closing_due(now) and (not self._failed or self._failed_closing)
        if not self._budgeted(now):
            return
        try:
            rows = {row.code: row for row in self.source.snapshots(stocks)}
            notice = '' if rows else 'NO_DATA'
        except DomainError as error:
            rows, notice = {}, 'NO_DATA' if error.code == 'market_data_snapshot_empty' else ''
        if notice != 'NO_DATA':
            self.traffic.spent(rows=len(stocks), answered=bool(rows))
        with self.lock:
            if not rows:
                # An empty market does not exist: beyond the daily traffic the broker answers with empty lists. The last
                # round stays on screen, ages, and nothing reaches the minutes, the screener or the alerts.
                if generation == self._generation:
                    self._failed, self._failed_closing = True, extra_closing
                    self._round_failed(now, notice)
                return
        groups = self.groups()
        with self.lock:
            if generation != self._generation:
                return
            self._failed = self._failed_closing = False
            self._failures, self._retry_at = 0, None
            self._notice = 'QUOTA_SLOWED' if self._pace is not None and self._pace > FASTEST else ''
            self._rows, self._fetched_at = rows, self.now()
            if self._closing_due(self._fetched_at):
                self._closing_day = self._fetched_at.astimezone(_TAIPEI).date()
            self.after_close_round = extra_closing
            self._groups = {group.id: group for group in groups}
            self._stats = compute_stats(groups, rows)
            self._track_limit_up(rows)
            fetched, stats = self._fetched_at, self._stats
            self._data_is_today = _quotes_are_from_today(rows, fetched)
            from_today = self._data_is_today
            if not from_today and fetched.astimezone(_TAIPEI).time() >= HOLIDAY_KNOWN:
                self._retry_at = now + HOLIDAY_RECHECK
        if not from_today:
            # A weekday holiday (no calendar here): the exchange is closed and every snapshot still carries the last
            # trading day's closing totals. Storing them under today's date would pollute the 5-day baseline and
            # replay, and judging them could raise alerts and subscribe ticks for a market that is not trading.
            return
        # Hooks run outside the lock: they write to disk, may subscribe to ticks and may call back into the service.
        alerts = self.on_round(fetched, stats)
        with self.lock:
            self._alerts.extend(alerts)
        for alert in alerts:
            try:
                self.on_alert(alert)
            except Exception:
                logger.error('sector alert delivery failed')

    def _track_limit_up(self, rows: dict[str, QuoteRow]) -> None:
        latest = max((row.at for row in rows.values()), default=None)
        today = self.now().astimezone(_TAIPEI).date()
        # A stray future timestamp must not move the day; in session only today's rows can set a leader time.
        day = min(latest.astimezone(_TAIPEI).date(), today) if latest is not None else None
        if in_session(self.now()) and day != today:
            day = None
        if day != self._limit_day:
            self._first_limit_up, self._limit_day = {}, day
        for code, row in rows.items():
            if row.limit == 'UP' and row.at.astimezone(_TAIPEI).date() == day:
                self._first_limit_up.setdefault(code, row.at)
            else:
                self._first_limit_up.pop(code, None)

    def recompute(self) -> None:
        """Re-rank the last snapshot with the current group list, e.g. right after the user edits a group."""
        groups = self.groups()
        with self.lock:
            if self._rows:
                self._groups = {group.id: group for group in groups}
                self._stats = compute_stats(groups, self._rows)

    def candidates(self, group_id: str) -> tuple[tuple[WatchInstrument, int], ...]:
        """Members of a group that have a quote, with their turnover, for choosing what to subscribe."""
        with self.lock:
            group = self._groups.get(group_id)
            if group is None:
                return ()
            rows = self._rows
            codes = [code for code in dict.fromkeys(group.codes) if code in rows]
        stocks = {item.code: item for item in self.stocks()}
        return tuple((stocks[code], rows[code].total_amount) for code in codes if code in stocks)

    def group_name(self, group_id: str) -> str:
        group = self._groups.get(group_id)
        return group.name if group is not None else group_id

    def disconnected(self) -> None:
        with self.lock:
            self._generation += 1
            self._rows, self._stats, self._groups, self._fetched_at = {}, (), {}, None
            self._first_limit_up, self._limit_day, self._failed, self._failed_closing = {}, None, False, False
            self._data_is_today = True
            self._failures, self._retry_at, self._notice = 0, None, ''

    def _state(self, now: datetime) -> str:
        if not self.source.connected:
            return 'OFFLINE'
        if self._fetched_at is None:
            return 'EMPTY'
        if not in_session(now) or not self._data_is_today:
            return 'CLOSED'
        limit = FAILED_STALE_SECONDS if self._failed else (self._pace or FASTEST) + STALE_SECONDS - FASTEST
        return 'STALE' if (now - self._fetched_at).total_seconds() > limit else 'LIVE'

    def board(self, group_id: str = '', sort_key: str = 'equal_pct') -> SectorBoardView:
        with self.lock:
            now = self.now()
            state = self._state(now)
            notice, resume_at = self.traffic_notice()
            if state in ('OFFLINE', 'EMPTY'):
                return SectorBoardView(state, interval_seconds=self._pace or FASTEST, failed=self._failed, notice=notice, resume_at=resume_at)
            selected = group_id if group_id in self._groups else ''
            monitored, counts = self.monitor_info()
            return SectorBoardView(
                state,
                max((row.at for row in self._rows.values()), default=None),
                int((now - self._fetched_at).total_seconds()),
                self._pace or FASTEST,
                sum(1 for code in self._rows if eligible_stock(code)),
                sort_stats(self._stats, sort_key),
                selected,
                self._members(selected) if selected else (),
                self._failed,
                tuple(reversed(self._alerts)),
                monitored,
                tuple(MonitorCount(*item) for item in counts),
                self.share_baselines(),
                notice,
                resume_at,
            )

    def _members(self, group_id: str) -> tuple[MemberView, ...]:
        stocks = {item.code: item for item in self.stocks()}
        codes = [code for code in dict.fromkeys(self._groups[group_id].codes) if code in self._rows]
        limit_up = {code: self._first_limit_up[code] for code in codes if code in self._first_limit_up}
        leader = min(limit_up, key=limit_up.get) if limit_up else ''
        members = [
            MemberView(
                stocks[code].instrument_id if code in stocks else code,
                code,
                stocks[code].name if code in stocks else code,
                self._rows[code].price,
                self._rows[code].change_pct,
                self._rows[code].volume_ratio,
                self._rows[code].total_amount,
                self._rows[code].limit,
                limit_up.get(code),
                code == leader,
                self.side_ratio(code),
            )
            for code in codes
        ]
        return tuple(sorted(members, key=lambda member: member.change_pct, reverse=True))
