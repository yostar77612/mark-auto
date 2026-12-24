"""Sector ranking from market-wide snapshot rounds; read-only, fail-closed on stale or missing data."""

from collections import deque
import logging
from datetime import date, datetime, timedelta
from decimal import Decimal
from threading import RLock
from typing import Callable
from zoneinfo import ZoneInfo

from quantlab.trading.domain.concept_groups import BUILTIN_GROUPS, ConceptGroup
from quantlab.trading.domain.industry_names import industry_name
from quantlab.trading.domain.market_quota import SESSION_END, SESSION_START, SMALLEST_LIMIT, SNAPSHOT_ROW_BYTES
from quantlab.trading.domain.market_quota import in_session as in_session, next_reset, snapshot_pace, traffic_day
from quantlab.trading.domain.sector_alerts import SectorAlert
from quantlab.trading.domain.sector import QuoteRow, SectorGroup, SectorStat, compute_stats, eligible_stock, sort_stats
from quantlab.trading.domain.validation import DomainError
from quantlab.trading.domain.watch import WatchInstrument, WatchKind
from quantlab.trading.ports.history import HistoryUsage
from quantlab.trading.ports.sector import SnapshotSourcePort
from .sector_contracts import MemberView, MonitorCount, SectorBoardView, ShareBaseline

_TAIPEI = ZoneInfo('Asia/Taipei')
logger = logging.getLogger(__name__)
STALE_SECONDS = 30
# Extra seconds before the next try after 1, 2, ... failures in a row (the poller's own interval comes on top at first).
SESSION_BACKOFF = (0, 20, 40, 50)
CLOSED_BACKOFF = (0, 20, 40, 80, 160)  # then nothing until the market or the traffic allowance returns
QUOTA_RECHECK = timedelta(minutes=10)
_GRID_SECOND = 40  # slowed rounds end well inside their own minute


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
        self._known_usage: tuple[date, HistoryUsage] | None = None
        self._spent = 0  # estimated bytes of the rounds since the usage was last readable
        self._pace: int | None = None
        self._pace_key: tuple[date, int] | None = None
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

    def next_wait(self, elapsed: float) -> float:
        """Seconds until the poller looks again. A slowed pace keeps to fixed seconds of the minute, so no minute is skipped."""
        with self.lock:
            now, pace = self.now(), self._pace
        if pace is None or pace <= self.interval_seconds or not in_session(now):
            return max(0.5, self.interval_seconds - elapsed)
        return max(0.5, pace - (now.timestamp() - _GRID_SECOND) % pace)

    def _current_usage(self, now: datetime) -> HistoryUsage:
        """The broker's figure; while it cannot be read, the last one (or an empty smallest tier) plus our own rounds."""
        day, usage = traffic_day(now), self.usage()
        with self.lock:
            if usage is not None:
                self._known_usage, self._spent = (day, usage), 0
                return usage
            if self._known_usage is None or self._known_usage[0] != day:
                limit = SMALLEST_LIMIT if self._known_usage is None else self._known_usage[1].limit_bytes
                self._known_usage, self._spent = (day, HistoryUsage(0, limit)), 0
            known = self._known_usage[1]
            return HistoryUsage(known.used_bytes + self._spent, known.limit_bytes)

    def _budgeted(self, stocks: int, now: datetime) -> bool:
        """Choose the pace that lasts until the close, or put the rounds off when the allowance is needed elsewhere."""
        usage = self._current_usage(now)
        pace = snapshot_pace(usage.used_bytes, usage.limit_bytes, stocks, now, self.interval_seconds)
        key = now.astimezone(_TAIPEI).date(), self.interval_seconds
        with self.lock:
            if pace is not None and self._pace is not None and self._pace_key == key and in_session(now):
                pace = max(pace, self._pace)  # slow down only: the shown pace must not flip back and forth all day
            self._pace, self._pace_key = pace, key
            if pace is None:
                self._notice = 'QUOTA_PAUSED'
                self._retry_at = now + QUOTA_RECHECK if in_session(now) else _next_opportunity(now)
            elif not self._failed:
                self._notice = 'QUOTA_SLOWED' if pace > self.interval_seconds else ''
        return pace is not None

    def _round_failed(self, now: datetime, notice: str) -> None:
        during = in_session(now)
        self._failures = self._failures + 1 if self._failed_in_session == during else 1
        self._failed_in_session, self._notice = during, notice
        if during:
            self._retry_at = now + timedelta(seconds=SESSION_BACKOFF[min(self._failures, len(SESSION_BACKOFF)) - 1])
        elif self._failures <= len(CLOSED_BACKOFF):
            self._retry_at = now + timedelta(seconds=CLOSED_BACKOFF[self._failures - 1])
        else:
            self._retry_at = _next_opportunity(now)

    def traffic_notice(self) -> tuple[str, datetime | None]:
        """Why the quotes are slower, paused or old, and when the allowance returns; empty when nothing is wrong."""
        with self.lock:
            now = self.now()
            if not self._notice or (self._rows and not in_session(now)):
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
        if not self._budgeted(len(stocks), now):
            return
        try:
            rows = {row.code: row for row in self.source.snapshots(stocks)}
            notice = '' if rows else 'NO_DATA'
        except DomainError as error:
            rows, notice = {}, 'NO_DATA' if error.code == 'market_data_snapshot_empty' else ''
        with self.lock:
            self._spent += len(stocks) * SNAPSHOT_ROW_BYTES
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
            self._notice = 'QUOTA_SLOWED' if self._pace is not None and self._pace > self.interval_seconds else ''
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
            self._failures, self._retry_at, self._notice, self._pace = 0, None, '', None

    def _state(self, now: datetime) -> str:
        if not self.source.connected:
            return 'OFFLINE'
        if self._fetched_at is None:
            return 'EMPTY'
        if not in_session(now) or not self._data_is_today:
            return 'CLOSED'
        return 'STALE' if (now - self._fetched_at).total_seconds() > max(STALE_SECONDS, self._shown_pace() + 20) else 'LIVE'

    def _shown_pace(self) -> int:
        return max(self.interval_seconds, self._pace or 0)

    def board(self, group_id: str = '', sort_key: str = 'equal_pct') -> SectorBoardView:
        with self.lock:
            now = self.now()
            state = self._state(now)
            notice, resume_at = self.traffic_notice()
            if state in ('OFFLINE', 'EMPTY'):
                return SectorBoardView(state, interval_seconds=self.interval_seconds, failed=self._failed, notice=notice, resume_at=resume_at)
            selected = group_id if group_id in self._groups else ''
            monitored, counts = self.monitor_info()
            return SectorBoardView(
                state,
                max((row.at for row in self._rows.values()), default=None),
                int((now - self._fetched_at).total_seconds()),
                self._shown_pace(),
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
