"""Watch-only subscriptions and durable chart queries, independent of execution."""

from collections import deque
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import date, datetime, time, timedelta, timezone
import logging
from threading import Lock, RLock
from time import monotonic
from typing import Callable, Iterator, Protocol
from zoneinfo import ZoneInfo

from quantlab.trading.domain.freshness import LiveMarketSettings
from quantlab.trading.domain.live_bars import LiveBar, MinuteState, TickUpdate, aggregate_bars, compose_minute, finalize_minute
from quantlab.trading.domain.ticks import Tick
from quantlab.trading.domain.validation import DomainError
from quantlab.trading.domain.futures_hours import DAY_CLOSE, NIGHT_OPEN, next_trade_day
from quantlab.trading.domain.watch import FIXED_INDICES, FUTURE_NAMES, WatchInstrument, WatchKind
from quantlab.trading.ports.history import HistoryUsage, KlineStorePort, MarketSessionPort, StoreUnavailable
from quantlab.trading.ports.tick_stream import TickLoss
from .contracts import MarketSeriesPage, MarketSeriesQuery, MarketWatchView, OverviewMarketSummary
from .history_sync import AFTER_CLOSE, HistorySync, HistorySyncState
from .market_terminal_views import watch_view
from .order_book_contracts import OrderBookView, TapeEntry
from .research_strategy_contracts import REFETCH_PRIORITY

logger = logging.getLogger(__name__)

_UNREADABLE_STORE = ('kline_store_checking', 'kline_store_unavailable')
_STORE_RETRY_SECONDS = 10.0
_TAIPEI = ZoneInfo('Asia/Taipei')
TAPE_LIMIT = 200
_CHART_DAY_START = time(8)  # between the night session and the day sessions
# The chart refuses more than 100,000 bars, and every refresh costs the window some 5 ms per 1,000. This is a whole year of
# a stock and about 60 trade dates of a future with its night session.
CHART_BAR_LIMIT = 70_000
# A trade is stamped by the exchange and takes 10 to 30 ms to arrive, and the clock of this computer may be fast besides.
# The round closes a minute of the shadow record only this long after its end. A trade of the next minute closes it at once,
# so a decision never waits for the margin while there are trades to see. The minutes of the user are closed as ever.
_OBSERVED_MARGIN = timedelta(seconds=2)
_RENEW_FROM, _RENEW_UNTIL = time(8), time(8, 45)  # between the night session and the day session
_KEEP_EVERY = timedelta(minutes=1)  # between attempts to subscribe for the record what the broker refused
# Daily and weekly charts show every stored trade date this far back; minute charts keep the history lookback.
DAY_CHART_LOOKBACK_DAYS = 3660
# The summed days kept for the most recently charted instruments (about a thousand small bars each).
_DAY_CACHE_INSTRUMENTS = 4
_BACKGROUND_LOOKBACK_DAYS = 365
_BACKGROUND_PRIORITY = 50
_BACKGROUND_AFTER_CLOSE = time(13, 50)


def _week_bars(days: tuple[LiveBar, ...], now: datetime) -> tuple[LiveBar, ...]:
    """Daily bars as Monday-to-Sunday weeks; a week is closed once the next week has begun, or on its own weekend."""
    local = now.astimezone(_TAIPEI)
    this_week = local.date() - timedelta(days=local.weekday())
    weeks: dict[date, list[LiveBar]] = {}
    for bar in days:
        weeks.setdefault(bar.trade_date - timedelta(days=bar.trade_date.weekday()), []).append(bar)
    return tuple(
        result
        for monday, members in weeks.items()
        for result in aggregate_bars(tuple(members), '1w', now=now, trade_date_closed=monday < this_week or monday == this_week and local.weekday() >= 5)
    )


@dataclass(frozen=True)
class MarketTerminalStatus:
    connected: bool
    subscription_count: int
    subscription_limit: int
    temporary_id: str
    usage: HistoryUsage | None
    history_state: HistorySyncState
    warning_code: str = ''


def _merged_loss(stretches: tuple[tuple[datetime, datetime], ...], first: datetime, last: datetime) -> tuple[tuple[datetime, datetime], ...]:
    """No trade that was lost comes in the round, or even in the minute, of one that was not.

    Losses within a minute of each other are one stretch, or a clock that is behind for hours would leave thousands.
    A single wrong stamp far ahead stays one of its own, and spoils nothing between now and then.
    """
    near, apart = timedelta(minutes=1), []
    for stretch in stretches:
        if first <= stretch[1] + near and last >= stretch[0] - near:
            first, last = min(first, stretch[0]), max(last, stretch[1])
        else:
            apart.append(stretch)
    return (*apart, (first, last))


def _reference_period(moment: datetime) -> tuple[date, bool]:
    """Which reference price of a future the broker gives at that moment: that of the trade date of the next trade, and
    whether it was asked between the day session and the night session, when the broker may still have to set it.

    Only compared with itself, so a holiday that is not known does no harm."""
    local = moment.astimezone(_TAIPEI)
    day = next_trade_day(local.date() if local.time() >= DAY_CLOSE else local.date() - timedelta(days=1), ())
    return day, DAY_CLOSE <= local.time() < NIGHT_OPEN


def _trade(tick: Tick) -> tuple:
    """A trade whatever time it was received at, which is set only when the clock lets it through."""
    return tick.source_at, tick.price, tick.volume, tick.side


class ObservingSessionPort(MarketSessionPort, Protocol):
    """What the record needs of the session besides: its subscription passes to the user and gives way to him."""

    def hand_over(self, instrument_id: str) -> tuple[tuple[Tick, ...], TickLoss | None]: ...
    def forget(self, instrument_id: str) -> None: ...
    def renew(self, instrument: WatchInstrument) -> None: ...


class _ObservedFeed:
    """The minutes of the observed instrument, built for its reader alone.

    Nothing of them reaches the bar store, the retained live bars or any other state the screen, the alerts and the
    automatic trading read: those are what they would be with nobody observing, whoever else asks for the instrument.
    """

    def __init__(self) -> None:
        self.minute: MinuteState | None = None
        self.complete: tuple[LiveBar, ...] = ()  # the last finished ones
        self.since: datetime | None = None  # the session has delivered without a break from here on
        self.lost: tuple[tuple[datetime, datetime], ...] = ()
        self.doubt = False  # the minute of the next trade may miss some

    def interrupt(self) -> None:
        if self.minute is not None:
            self.minute = replace(self.minute, bar=replace(self.minute.bar, incomplete=True))

    def restart(self, now: datetime) -> None:
        self.interrupt()
        self.since = now

    def lose(self, first: datetime, last: datetime) -> None:
        self.lost = _merged_loss(self.lost, first, last)
        if self.minute is not None and first < self.minute.bar.end and last >= self.minute.bar.start:
            self.interrupt()

    def late(self, tick: Tick) -> bool:
        """Whether the trade belongs to a minute that is over already, which therefore lacks it."""
        if self.minute is None:
            return False
        start, bar = tick.source_at.replace(second=0, microsecond=0), self.minute.bar
        return start < bar.start or start == bar.start and bar.final

    def take(self, tick: Tick, behind: timedelta) -> TickUpdate:
        start = tick.source_at.replace(second=0, microsecond=0)
        self.lost = tuple(stretch for stretch in self.lost if stretch[1] >= start)
        incomplete = self.doubt or any(first < start + timedelta(minutes=1) for first, _ in self.lost) or start < self.since + behind
        self.doubt = False
        update = compose_minute(self.minute, tick, incomplete=incomplete)
        self.minute = update.state
        self.keep(update.finalized)
        return update

    def keep(self, bars: tuple[LiveBar, ...]) -> None:
        self.complete = (*self.complete, *(bar for bar in bars if not bar.incomplete))[-2:]

    def finalize(self, now: datetime) -> LiveBar | None:
        """The minute the clock has just closed, if any: one whose last trades have had the time to arrive."""
        if self.minute is None:
            return None
        final = finalize_minute(self.minute, now=now - _OBSERVED_MARGIN)
        if not final.bar.final or self.minute.bar.final:
            return None
        self.minute = final
        self.keep((final.bar,))
        return final.bar


def _newest(bars: tuple[LiveBar, ...]) -> tuple[LiveBar, ...]:
    """What a chart can show, from the start of a trade date: cut anywhere else it would move with every new minute."""
    first = max(0, len(bars) - CHART_BAR_LIMIT)
    while 0 < first < len(bars) and bars[first].trade_date == bars[first - 1].trade_date:
        first += 1
    return bars[first:]


class MarketTerminalService:
    def __init__(
        self,
        store: KlineStorePort,
        history: HistorySync,
        session: ObservingSessionPort,
        directory: Callable[[], tuple[WatchInstrument, ...]],
        *,
        watchlist: tuple[str, ...] = (),
        selected: str = 'INDEX:IX0001',
        save_watchlist: Callable[[tuple[str, ...]], None] = lambda value: None,
        save_selected: Callable[[str], None] = lambda value: None,
        now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
        settings: LiveMarketSettings = LiveMarketSettings(),
        warning_code: Callable[[], str] = lambda: '',
        clock_behind: Callable[[str], timedelta] = lambda instrument_id: timedelta(0),
    ):
        self.store, self.history, self.session = store, history, session
        self.directory = directory
        self.watchlist, self.selected = watchlist, selected
        self.save_watchlist, self.save_selected = save_watchlist, save_selected
        self.now, self.settings = now, settings
        self.warning_code, self.clock_behind = warning_code, clock_behind
        # Never held while the bar store is read. A finished minute is still written under it, before anyone is told of it.
        self.lock = RLock()
        self._chart_lock = Lock()  # one chart read at a time; taken before the other, and by nobody but them
        self.subscriptions: dict[str, WatchInstrument] = {}
        self.background: tuple[WatchInstrument, ...] = ()
        # One instrument received for the shadow record as well. Its slot is not among ``subscriptions``: whatever the
        # user asks for is subscribed, counted and built exactly as with nobody observing.
        self.observed: WatchInstrument | None = None
        self._observed_live = False  # the session delivers it for the record alone
        self._observed_refusal = ''
        self._observed_feed = _ObservedFeed()
        self._observed_at = datetime(1970, 1, 2, tzinfo=timezone.utc)  # when that delivery was subscribed
        self._keep_again_at = self._observed_at
        self._not_theirs: list[tuple] = []  # the trades that had arrived when the user took that delivery over
        self._observed_details: dict[str, object] | None = None  # its quote details as the user last had them
        self._background_after_close_day: date | None = None
        self.temporary_id = ''
        self.active = False
        self._has_connected = False
        self._last_connected = False
        self._await_tick: set[str] = set()
        self._gap: set[str] = set()
        # The first and the last trade of every stretch of lost ones, until a later minute begins.
        self._lost: dict[str, tuple[tuple[datetime, datetime], ...]] = {}
        self._shown_warning = ''
        self._store_retry_at = 0.0
        self._store_faults: dict[str, str] = {}
        self._stored_ids: tuple[str, ...] = ()
        self._subscribed_at: dict[str, datetime] = {}
        self.failure_code = ''
        self._failures: deque[str] = deque()  # of polls, not applied yet
        self._ticks: dict[str, Tick] = {}
        self._tape: dict[str, deque[TapeEntry]] = {}
        self._tape_totals: dict[str, list[int]] = {}
        self._tape_since: dict[str, datetime] = {}
        self._bidask_id = ''
        self._bidask_limited = False
        self._minutes: dict[str, MinuteState] = {}
        self._live: dict[str, tuple[LiveBar, ...]] = {}
        self._revision = 0
        self._pages: dict[tuple[str, str], tuple[int, tuple[LiveBar, ...]]] = {}
        self._days: dict[str, tuple[int, datetime, tuple[LiveBar, ...]]] = {}
        self.on_tick: Callable[[Tick, tuple[LiveBar, ...]], None] = lambda tick, bars: None
        self.on_bars: Callable[[str, tuple[LiveBar, ...], datetime, date], None] = lambda key, bars, now, day: None
        # The observed instrument's own feed: the last finished minutes and the forming one, and the trades that came too
        # late for their minute. The round hook runs on every poll, connected or not.
        self.on_observed_tick: Callable[[Tick, tuple[LiveBar, ...]], None] = lambda tick, bars: None
        self.on_observed_bars: Callable[[str, tuple[LiveBar, ...], datetime, date], None] = lambda key, bars, now, day: None
        self.on_observed_late: Callable[[Tick], None] = lambda tick: None
        self.on_observed_loss: Callable[[str, datetime, datetime], None] = lambda code, first, last: None
        self.on_observed_round: Callable[[], None] = lambda: None

    @contextmanager
    def store_access(self) -> Iterator[None]:
        """This service and the alerts read the bar store only in here, so that one that fails is not asked over and over.

        A store that does not answer can keep each try waiting for seconds, so after one it is left alone for a while and
        refused at once. Damaged content concerns only what was read. Writes do not come here: a refused one would lose a
        finished minute, and in WAL mode a blocked write says nothing about the reads.
        """
        if self._store_left_alone():
            raise DomainError('kline_store_unavailable', 'left alone after it did not answer')
        try:
            yield
        except (DomainError, OSError) as error:
            # 'official_stock_invalid' is how the revision, shared with the official daily data, reports a database error.
            if isinstance(error, DomainError) and error.code != 'official_stock_invalid':
                raise
            if isinstance(error, (DomainError, StoreUnavailable)):
                self._store_retry_at = monotonic() + _STORE_RETRY_SECONDS
            raise DomainError('kline_store_unavailable', 'disk') from error

    def _store_left_alone(self) -> bool:
        return monotonic() < self._store_retry_at

    def _stored_instrument_ids(self) -> tuple[str, ...]:
        """While the store is unreadable the last known names serve: the broker connection must not depend on it."""
        try:
            with self.store_access():
                self._stored_ids = self.store.instrument_ids()
        except DomainError as exc:
            if exc.code not in _UNREADABLE_STORE:
                raise
        return self._stored_ids

    def _all_instruments(self, stored: tuple[str, ...] | None = None) -> dict[str, WatchInstrument]:
        items = {item.instrument_id: item for item in (*FIXED_INDICES, *self.directory())}
        for key in self._stored_instrument_ids() if stored is None else stored:
            prefix, _, code = key.partition(':')
            exchange = {'TWSE': 'TSE', 'TPEX': 'OTC', 'INDEX': 'INDEX', 'TAIFEX': 'TAIFEX'}.get(prefix)
            if key in items or exchange is None:
                continue
            if prefix == 'TAIFEX':
                # The shared bar store also keys executable TMF contracts; only the watched continuous codes are watch items.
                if code in FUTURE_NAMES:
                    items[key] = WatchInstrument(key, WatchKind.FUTURE, exchange, code, FUTURE_NAMES[code])
            else:
                items[key] = WatchInstrument(key, WatchKind.INDEX if prefix == 'INDEX' else WatchKind.STOCK, exchange, code, code)
        return items

    def instruments(self) -> tuple[WatchInstrument, ...]:
        items = self._all_instruments()
        if self.session.connected:
            return tuple(items.values())
        cached = set(self._stored_instrument_ids())
        fixed = {item.instrument_id for item in FIXED_INDICES}
        return tuple(item for key, item in items.items() if key in cached | fixed)

    def resolve(self, instrument_id: str, stored: tuple[str, ...] | None = None) -> WatchInstrument:
        """Whoever holds the lock passes the names known to be stored; otherwise the store is asked."""
        item = self._all_instruments(stored).get(instrument_id)
        if item is None:
            raise DomainError('symbol_not_found')
        return item

    def keep_synced(self, instruments: tuple[WatchInstrument, ...]) -> None:
        """Keep K-line history synced for instruments without live quote subscriptions or watchlist entries."""
        with self.lock:
            self.background = tuple(dict.fromkeys(instruments))

    def observe(self, instrument: WatchInstrument) -> None:
        """Also receive the trades of one instrument while a slot is free.

        It ranks below everything the user asks for and gives its slot up to that. Only the sector monitor ranks below
        it: like any subscription of this service, it may take a slot from there.
        """
        with self.lock:
            self.observed = instrument
            self._sync_observed()

    @property
    def observed_code(self) -> str:
        """Why the observed instrument is not being received, or ''."""
        if self.observed is None or self.session.connected and self._observed_received():
            return ''
        return self._observed_refusal if self.session.connected and self._observed_refusal else 'market_data_not_connected'

    def _is_observed(self, instrument_id: str) -> bool:
        return self.observed is not None and self.observed.instrument_id == instrument_id

    def _observed_received(self) -> bool:
        return self._observed_live or self.observed.instrument_id in self.subscriptions

    def _sync_observed(self) -> None:
        if self.observed is None or not self.session.connected:
            return
        if self._observed_received():
            self._observed_refusal = ''
            return
        if self._slots() >= self.settings.subscription_limit:
            self._observed_refusal = 'subscription_limit_reached'
            return
        if self._observed_details is None:
            self._observed_details = self.session.quote_details(self.observed.instrument_id)
        try:
            self.session.subscribe(self.observed)
        except DomainError as error:
            if error.code != self._observed_refusal:  # it is tried again every minute
                logger.warning('shadow subscription refused (%s)', error.code)
            self._observed_refusal = error.code
            return
        self._observed_live, self._observed_refusal, self._observed_at = True, '', self.now()
        self._observed_feed.restart(self._observed_at)

    def _end_delivery(self, instrument_id: str) -> None:
        """A refused unsubscribe must neither fail what the user asked for nor keep the slot he needs for it."""
        try:
            self.session.unsubscribe(instrument_id)
        except DomainError as error:
            logger.warning('shadow unsubscribe refused (%s)', error.code)
            self.session.forget(instrument_id)

    def _release_observed(self) -> None:
        """Free the slot held only for the shadow record."""
        self._end_delivery(self.observed.instrument_id)
        self._observed_live, self._observed_refusal = False, 'subscription_limit_reached'
        self._observed_feed.interrupt()

    def _take_over_observed(self, instrument_id: str) -> None:
        """The user now subscribes the observed instrument; the record goes on with whatever delivers it.

        Until its next trade the quote row then shows the volume, the open, the high and the low of the day as of now. They are
        newer than what the user last had of it; no alert and no strategy reads the row before that trade.
        """
        now = self.now()
        if not self._observed_live:
            self._observed_feed.restart(now)
            return
        self._observed_live = False
        before, loss = self.session.hand_over(instrument_id)
        self._not_theirs = [_trade(tick) for tick in before]
        if loss is not None:
            self._observed_loss(loss)
        if not self._reference_serves(now):
            # Subscribe afresh, as for one who views it first. After the close that costs the record at most its last minute.
            self._end_delivery(instrument_id)
            self._observed_feed.restart(now)

    def _reference_serves(self, now: datetime) -> bool:
        """Whether the reference price read with the delivery of the record is what the user would get by subscribing now.

        One of an earlier trade date, or of the one whose last trade is over, is taken away by the next trade; and the broker
        sets the next one some time after the close. So it is read again, except in the day session: there a new subscription
        breaks the record of the day, which is worth it only when the price is not the one of that day for certain.
        """
        in_the_day = _RENEW_FROM <= now.astimezone(_TAIPEI).time() < DAY_CLOSE
        known = 'reference_price' in self.session.quote_details(self.observed.instrument_id)
        return in_the_day and known and _reference_period(self._observed_at) == _reference_period(now)

    def _keep_observed(self, now: datetime) -> None:
        """Subscribe for the record what it does not receive, and once a day before the open what it does.

        A program that runs through the night holds a reference price of the day before; without that renewal the first look
        of the user would have to break the record in the middle of the day. Nothing is lost when it is refused."""
        if not self._last_connected:  # a session is there before connected() gives the user his subscriptions: they come first
            return
        if self.observed is None or timedelta(0) < self._keep_again_at - now <= _KEEP_EVERY:  # further away: the clock was set back
            return
        if not self._observed_received():
            self._keep_again_at = now + _KEEP_EVERY
            self._sync_observed()
            return
        local = now.astimezone(_TAIPEI)
        eight = local.replace(hour=_RENEW_FROM.hour, minute=0, second=0, microsecond=0)
        if not self._observed_live or not _RENEW_FROM <= local.time() < _RENEW_UNTIL or self._observed_at >= eight:
            return
        self._keep_again_at = now + _KEEP_EVERY
        try:
            self.session.renew(self.observed)
        except DomainError as error:
            logger.warning('shadow renewal refused (%s)', error.code)
            self._observed_feed.restart(now)  # the delivery goes on, but not what had arrived and was not taken yet
            return
        self._observed_at = now

    def _drop(self, instrument_id: str) -> None:
        """The user no longer watches it. The observed instrument goes on being delivered, to the record alone."""
        if self._is_observed(instrument_id):
            self._observed_details = self.session.quote_details(instrument_id)
            self._observed_live, self._observed_at = True, self._subscribed_at[instrument_id]
        else:
            self.session.unsubscribe(instrument_id)
        self.subscriptions.pop(instrument_id, None)

    def _watch_details(self, instrument_id: str) -> dict[str, object]:
        """What the quote table shows of the observed instrument does not move with what only the record receives."""
        if self._observed_details is not None and self._is_observed(instrument_id) and instrument_id not in self.subscriptions:
            return self._observed_details
        return self.session.quote_details(instrument_id)

    def connected(self) -> None:
        stored = self._stored_instrument_ids()
        with self.lock:
            self.active = True
            self.subscriptions.clear()
            self._forget_delivery()  # another thread may have subscribed with the old session after it was given up
            self.temporary_id = ''
            self._tape.clear()
            self._tape_totals.clear()
            self._tape_since.clear()
            self._bidask_id = ''
            # One instrument the broker cannot subscribe must not fail the whole connection.
            for key in (*[item.instrument_id for item in FIXED_INDICES], *self.watchlist):
                self._try(self._subscribe, self.resolve(key, stored))
            main = self.resolve(self.selected, stored)
            if main.instrument_id not in self.subscriptions:
                self._try(self._temporary, main)
            self._sync_bidask()
            self._observed_refusal = ''
            if self._has_connected:
                targets = tuple({item.instrument_id: item for item in (*self.subscriptions.values(), *self.background)}.values())
                self.history.reconnected(targets)
            else:
                self.history.connected(FIXED_INDICES, tuple(self.resolve(key, stored) for key in self.watchlist), main)
                if self.background:
                    end = self.now().astimezone(timezone.utc).replace(second=0, microsecond=0)
                    start = end - timedelta(days=_BACKGROUND_LOOKBACK_DAYS)
                    for item in self.background:
                        self.history.request(item, start, end, _BACKGROUND_PRIORITY)
            self._has_connected = self._last_connected = True
            self._sync_observed()  # last: whatever the user sees comes first
            self._revision += 1

    def disconnected(self) -> None:
        with self.lock:
            self.history.disconnected()
            self._last_connected = False
            self._await_tick.update(self._ticks)
            self._interrupt_minutes()
            self.subscriptions.clear()
            self._forget_delivery()
            self.temporary_id = ''
            self._bidask_id = ''
            self._revision += 1

    def _forget_delivery(self) -> None:
        """What the record knows of a session that is over."""
        self._observed_live, self._observed_details, self._not_theirs = False, None, []
        self._observed_feed.interrupt()

    def _slots(self) -> int:
        """Tick subscriptions plus the one five-level slot, as the session counts them."""
        return len(self.subscriptions) + (1 if self._bidask_id else 0)

    def _release_bidask(self) -> None:
        if self._bidask_id:
            try:
                self.session.unsubscribe_bidask(self._bidask_id)
            except DomainError:
                pass
            self._bidask_id = ''

    def _sync_bidask(self) -> None:
        """Only the selected stock gets five levels; a failed or over-quota subscribe degrades quietly."""
        self._bidask_limited = False
        if not self.session.connected:
            self._bidask_id = ''
            return
        item = self._all_instruments(self._stored_ids).get(self.selected)  # whoever selected it has asked the store
        wanted = item.instrument_id if item is not None and item.kind is WatchKind.STOCK else ''
        if self._bidask_id != wanted:
            self._release_bidask()
        if wanted and wanted != self._bidask_id:
            if self._observed_live and self._slots() + 1 >= self.settings.subscription_limit:
                self._release_observed()
            try:
                self.session.subscribe_bidask(item)
                self._bidask_id = wanted
            except DomainError:
                self._bidask_limited = True

    def order_book(self, instrument_id: str) -> OrderBookView:
        item = self.resolve(instrument_id)
        with self.lock:
            totals = self._tape_totals.get(instrument_id, [0, 0, 0])
            return OrderBookView(
                instrument_id,
                supported=item.kind is WatchKind.STOCK,
                bidask=self.session.bidask(instrument_id) if instrument_id == self._bidask_id else None,
                bidask_limited=self._bidask_limited and instrument_id == self.selected,
                tape=tuple(reversed(self._tape.get(instrument_id, ()))),
                buy_volume=totals[0],
                sell_volume=totals[1],
                undecided_volume=totals[2],
                since=self._tape_since.get(instrument_id),
            )

    @staticmethod
    def _try(subscribe: Callable[[WatchInstrument], bool], item: WatchInstrument) -> None:
        try:
            subscribe(item)
        except DomainError as error:
            # One refused instrument must not fail the connection; log the fixed code only.
            logger.warning('market subscription refused (%s)', error.code)

    def _subscribe(self, item: WatchInstrument) -> bool:
        if item.instrument_id in self.subscriptions:
            return True
        if self._slots() >= self.settings.subscription_limit:
            return False
        if self._is_observed(item.instrument_id):
            self._take_over_observed(item.instrument_id)
        elif self._observed_live and self._slots() + 1 >= self.settings.subscription_limit:
            self._release_observed()
        self.session.subscribe(item)
        self.subscriptions[item.instrument_id] = item
        self._subscribed_at[item.instrument_id] = self.now()
        left = self._minutes.get(item.instrument_id)
        if left is not None and not left.bar.final:  # unsubscribed for a moment; perhaps no later trade reveals that some are missing
            self._minutes[item.instrument_id] = replace(left, bar=replace(left.bar, incomplete=True))
        return True

    def _temporary(self, item: WatchInstrument) -> bool:
        if item.instrument_id in self.subscriptions:
            return True
        if self._subscribe(item):
            self.temporary_id = item.instrument_id
            return True
        return False

    def select(self, instrument_id: str, period: str = '1m') -> bool:
        MarketSeriesQuery(instrument_id, period)
        item = self.resolve(instrument_id)
        with self.lock:
            if self.temporary_id and self.temporary_id != instrument_id:
                self._drop(self.temporary_id)
                self._tape.pop(self.temporary_id, None)
                self._tape_totals.pop(self.temporary_id, None)
                self._tape_since.pop(self.temporary_id, None)
                self.temporary_id = ''
            self.save_selected(instrument_id)
            self.selected = instrument_id
            if self._bidask_id and self._bidask_id != instrument_id:
                self._release_bidask()
            live = self._temporary(item) if self.session.connected else False
            self._sync_bidask()
            self._sync_observed()
            if self.session.connected:
                self.history.browse(item, period, instrument_id in self.watchlist)
            return live

    def set_watchlist(self, requested: tuple[str, ...]) -> None:
        if len(set(requested)) != len(requested) or any(key in {item.instrument_id for item in FIXED_INDICES} for key in requested):
            raise DomainError('validation_failed', 'watchlist identities')
        instruments = tuple(self.resolve(key) for key in requested)
        temporary = int(self.selected not in requested and self.selected not in {item.instrument_id for item in FIXED_INDICES})
        if len(requested) + len(FIXED_INDICES) + temporary > self.settings.subscription_limit:
            raise DomainError('subscription_limit_reached')
        with self.lock:
            self.save_watchlist(requested)
            removed = set(self.watchlist) - set(requested)
            added = set(requested) - set(self.watchlist)
            self.watchlist = requested
            for key in removed:
                self.history.watch_removed(key)
                if key == self.selected:
                    self.temporary_id = key if key in self.subscriptions else ''
                elif key in self.subscriptions:
                    self._drop(key)
            if self.temporary_id in requested:
                self.temporary_id = ''
            if self.session.connected:
                for item in instruments:
                    self._subscribe(item)
                    if item.instrument_id in added:
                        self.history.watch_added(item)
                self._sync_observed()
            self._revision += 1

    def poll(self) -> None:
        self.on_observed_round()
        with self.lock:
            self._take_failures()
        self._poll()
        if self.failure_code:
            self.failure_code = ''
            self._revision += 1
        warning = self.warning_code()
        if warning != self._shown_warning:  # an idle screen repaints only after a new revision
            self._shown_warning = warning
            self._revision += 1

    def poll_failed(self, code: str) -> None:
        """The aborted poll may have drained ticks it never applied, so neither the minutes it
        was building nor the next minute of any subscribed instrument can be called complete.

        The trading loop reports it and must not wait: if the lock is taken, the next poll applies it before it does anything."""
        self._failures.append(code)
        if self.lock.acquire(blocking=False):
            try:
                self._take_failures()
            finally:
                self.lock.release()

    def _take_failures(self) -> None:
        while self._failures:
            code = self._failures.popleft()
            if code != self.failure_code:
                self._revision += 1  # a fault that repeats twice a second must not make every chart read again
            self.failure_code = code
            self._interrupt_minutes()
            self._gap = set(self.subscriptions)
            self._observed_feed.interrupt()
            self._observed_feed.doubt = True

    def _interrupt_minutes(self) -> None:
        self._minutes = {key: replace(state, bar=replace(state.bar, incomplete=True)) for key, state in self._minutes.items()}

    def _poll(self) -> None:
        if not self.session.connected:
            if self._last_connected:
                self.disconnected()
            return
        self.history.resume_if_new_day()
        with self.lock:
            self._keep_observed(self.now())
            for loss in self.session.drain_tick_losses():
                if self._is_observed(loss.instrument_id):
                    self._observed_loss(loss)
                if loss.instrument_id in self.subscriptions:
                    self._remember_loss(loss)
            for tick in self.session.drain_ticks(self.settings.queue_limit):
                self._accept(tick, tick.instrument_id in self._gap)
            now = self.now()
            # Ticks stop at the unsubscribe, so such a minute can never be a complete bar.
            self._minutes = {key: state for key, state in self._minutes.items() if key in self.subscriptions}
            self._lost = {key: lost for key, lost in self._lost.items() if key in self.subscriptions}
            for key, state in tuple(self._minutes.items()):
                final = finalize_minute(state, now=now)
                if final.bar.final and not state.bar.final:
                    self._minutes[key] = final
                    self._retain((final.bar,))
                    self.on_bars(key, self._live.get(key, ()), now, final.bar.trade_date)
            if (finished := self._observed_feed.finalize(now)) is not None:
                self.on_observed_bars(finished.instrument_id, self._observed_feed.complete, now, finished.trade_date)
            instruments = tuple(self.subscriptions[key] for key in self.subscriptions if key != self.temporary_id)
            local = now.astimezone(_TAIPEI)
            today = local.date()
            trading_day = any(tick.trade_date == today for tick in self._ticks.values())
        if not trading_day and local.weekday() < 5 and local.time() >= AFTER_CLOSE:
            # Only the follow-up of the close asks this. While the store is left alone it waits: no market data is missing.
            if self._store_left_alone():
                return
            try:
                with self.store_access():
                    trading_day = any((last := self.store.last_bar(item.instrument_id)) is not None and last.trade_date == today for item in instruments)
            except DomainError as exc:
                if exc.code != 'kline_store_checking':
                    raise
                return
        self.history.after_close(instruments, trading_day=trading_day)
        self._after_close_background(now, trading_day)

    def _after_close_background(self, now: datetime, trading_day: bool) -> None:
        if not self.background or not trading_day:
            return
        local = now.astimezone(_TAIPEI)
        if local.weekday() >= 5 or local.time() < _BACKGROUND_AFTER_CLOSE or self._background_after_close_day == local.date():
            return
        self._background_after_close_day = local.date()
        start = datetime.combine(local.date(), time(8, 45), _TAIPEI)
        end = datetime.combine(local.date(), time(13, 46), _TAIPEI)
        for item in self.background:
            self.history.request(item, start, end, _BACKGROUND_PRIORITY, force=True)

    def download_background(self, ranges: tuple[tuple[datetime, datetime], ...]) -> bool:
        """Fetch what is not stored yet of the series kept in the background; False while nothing can be asked."""
        if not self.background or not self.session.connected:
            return False
        for item in self.background:
            for start, end in ranges:
                self.history.request(item, start, end, REFETCH_PRIORITY)
        return True

    def _remember_loss(self, loss: TickLoss) -> None:
        key, first, last = loss.instrument_id, loss.first_source_at, loss.last_source_at
        self._lost[key] = _merged_loss(self._lost.get(key, ()), first, last)
        first, last = self._lost[key][-1]
        state = self._minutes.get(key)
        if state is not None and first < state.bar.end and last >= state.bar.start:
            self._minutes[key] = replace(state, bar=replace(state.bar, incomplete=True))

    def _observed_loss(self, loss: TickLoss) -> None:
        self._observed_feed.lose(loss.first_source_at, loss.last_source_at)
        self.on_observed_loss(loss.code, loss.first_source_at, loss.last_source_at)

    def _observe(self, tick: Tick) -> None:
        """Build the observed instrument's own minute. A fault of it stays out of quotes and trading."""
        if not self._observed_received():
            return  # given up: what is still queued is not the record's
        feed = self._observed_feed
        try:
            late = feed.late(tick)
            accepted = feed.take(tick, self.clock_behind(tick.instrument_id)).accepted
        except DomainError as error:
            logger.warning('shadow minute refused (%s)', error.code)
            feed.interrupt()
            return
        if late:
            self.on_observed_late(tick)
        if accepted:
            self.on_observed_tick(tick, (*feed.complete, feed.minute.bar))

    def _sent_before_the_user_asked(self, tick: Tick) -> bool:
        """Told by the trade itself: the time it was received at is of a clock that may have been set since."""
        if (trade := _trade(tick)) not in self._not_theirs:
            return False
        self._not_theirs.remove(trade)
        return True

    def _accept(self, tick: Tick, incomplete: bool) -> None:
        if self._is_observed(tick.instrument_id):
            self._observe(tick)
            if self._sent_before_the_user_asked(tick):
                return
        if tick.instrument_id not in self.subscriptions:
            return
        self._gap.discard(tick.instrument_id)  # not before: a trade only the record gets says nothing of what the user missed
        start = tick.source_at.replace(second=0, microsecond=0)
        if tick.instrument_id in self._lost:
            lost = self._lost[tick.instrument_id] = tuple(stretch for stretch in self._lost[tick.instrument_id] if stretch[1] >= start)
            incomplete = incomplete or any(first < start + timedelta(minutes=1) for first, _ in lost)
        # The trades of this minute from before the subscription are missing, whose time is that of a clock that may be behind.
        incomplete = incomplete or start < self._subscribed_at[tick.instrument_id] + self.clock_behind(tick.instrument_id)
        update = compose_minute(self._minutes.get(tick.instrument_id), tick, incomplete=incomplete)
        self._minutes[tick.instrument_id] = update.state
        if not update.accepted:
            return
        self._await_tick.discard(tick.instrument_id)
        if not tick.instrument_id.startswith('INDEX:'):
            self._record_tape(tick)
        prior = self._ticks.get(tick.instrument_id)
        if prior is None or tick.source_at >= prior.source_at:
            self._ticks[tick.instrument_id] = tick
        self._retain(update.finalized)
        self._revision += 1
        self.on_tick(tick, (*self._live.get(tick.instrument_id, ()), update.state.bar))

    def _record_tape(self, tick: Tick) -> None:
        tape = self._tape.setdefault(tick.instrument_id, deque(maxlen=TAPE_LIMIT))
        self._tape_since.setdefault(tick.instrument_id, tick.source_at)
        totals = self._tape_totals.setdefault(tick.instrument_id, [0, 0, 0])
        totals[{'BUY': 0, 'SELL': 1}.get(tick.side, 2)] += tick.volume
        tape.append(TapeEntry(tick.source_at, tick.price, tick.volume, tick.side))

    def _retain(self, bars: tuple[LiveBar, ...]) -> None:
        for bar in bars:
            if bar.incomplete:
                continue
            try:
                self.store.upsert((bar,), source='LIVE_TICKS')
            except DomainError as exc:
                if exc.code != 'kline_store_checking':
                    raise
            retained = self._live.get(bar.instrument_id, ())
            cutoff = self.now() - timedelta(days=self.settings.buffer_trade_days)
            self._live[bar.instrument_id] = tuple(item for item in (*retained, bar) if item.start >= cutoff)
            self._revision += 1

    def series(self, query: MarketSeriesQuery) -> MarketSeriesPage:
        item = self.resolve(query.instrument_id)
        if query.retry_history and self.session.connected:
            self.history.refresh(item, query.period, item.instrument_id in self.watchlist)
        if query.limit > self.settings.series_page_limit:
            raise DomainError('validation_failed', 'series page limit')
        key = query.instrument_id, query.period
        if query.offset:
            with self.lock:
                cached = self._pages.get(key)
            if cached is None or query.market_revision != cached[0]:
                raise DomainError('state_conflict', 'chart page revision changed')
            revision, bars = cached
        else:
            with self._chart_lock:
                revision, bars = self._chart(item, query.period)
                with self.lock:
                    self._pages[key] = revision, bars
        limit = min(query.limit, self.settings.series_page_limit)
        stop = query.offset + limit
        return MarketSeriesPage(
            query.instrument_id,
            query.period,
            bars[query.offset : stop],
            offset=query.offset,
            total=len(bars),
            next_offset=stop if stop < len(bars) else None,
            market_revision=revision,
        )

    def _chart(self, item: WatchInstrument, period: str) -> tuple[int, tuple[LiveBar, ...]]:
        """The caller holds the chart lock. The lock of the service is not held while the store is read."""
        revision = self.market_revision  # taken first: a change during the read makes the next revision another one
        with self.lock:
            now = self.now()
            current = self._minutes.get(item.instrument_id)
            forming = current.bar if current is not None and not current.bar.final else None
        if period in ('1d', '1w'):
            with self.store_access():
                bars = self._day_bars(item, now, forming)
            return revision, _week_bars(bars, now) if period == '1w' else bars
        # From a morning on: a beginning that moved with the clock would make every reader begin anew each minute.
        first_day = now.astimezone(_TAIPEI).date() - timedelta(days=self.history.settings.daily_lookback_days)
        start = datetime.combine(first_day, _CHART_DAY_START, _TAIPEI).astimezone(timezone.utc)
        with self.store_access():
            persisted = self.store.read_cached(item.instrument_id, start, now)
        merged = {bar.start: bar for bar in persisted}
        if forming is not None and forming.start not in merged:
            merged[forming.start] = forming
        bars = tuple(sorted(merged.values(), key=lambda bar: bar.start))
        if period != '1m':
            bars = aggregate_bars(bars, period, now=now)
        return revision, _newest(bars)

    def _day_bars(self, item: WatchInstrument, now: datetime, forming: LiveBar | None) -> tuple[LiveBar, ...]:
        """Every stored trade date of the chart window as one bar, the forming minute folded into its trade date.

        A trade date is final once it has closed. The stored days are summed again only after the store changed or
        when a stored minute starts after the end of the previous read (the window ends at now); the start of the
        window is ten years back, so its drift between reads does not matter.
        """
        revision = self.store.revision
        cached = self._days.pop(item.instrument_id, None)
        last = self.store.last_bar(item.instrument_id) if cached is not None and cached[0] == revision else None
        if cached is None or cached[0] != revision or last is not None and last.start >= cached[1]:
            cached = revision, now, self.store.read_daily(item.instrument_id, now - timedelta(days=DAY_CHART_LOOKBACK_DAYS), now)
        if len(self._days) >= _DAY_CACHE_INSTRUMENTS:
            del self._days[next(iter(self._days))]
        self._days[item.instrument_id] = cached
        days = cached[2] if forming is None else self._with_forming(item.instrument_id, cached[2], forming)
        groups: dict[date, list[LiveBar]] = {}
        for bar in days:
            groups.setdefault(bar.trade_date, []).append(bar)
        local = now.astimezone(_TAIPEI)
        close = DAY_CLOSE if item.kind is WatchKind.FUTURE else time(13, 30)
        return tuple(
            result
            for day, members in groups.items()
            for result in aggregate_bars(tuple(members), '1d', now=now, trade_date_closed=day < local.date() or day == local.date() and local.time() >= close)
        )

    def _with_forming(self, instrument_id: str, days: tuple[LiveBar, ...], forming: LiveBar) -> tuple[LiveBar, ...]:
        """The stored days with the forming minute counted in its trade date, as aggregating its minutes would.

        A minute already stored under the same start is not counted twice. The forming minute gives the day its open
        only before the first stored minute and its close only after the last (a stale one may lie in between).
        """
        for index in range(len(days) - 1, -1, -1):
            day = days[index]
            if day.trade_date < forming.trade_date:
                break
            if day.trade_date != forming.trade_date:
                continue
            if day.start <= forming.start < day.end and self.store.read(instrument_id, forming.start, forming.end):
                return days
            first, last = forming.start < day.start, forming.start >= day.end
            folded = replace(
                day,
                start=forming.start if first else day.start,
                end=forming.end if last else day.end,
                open=forming.open if first else day.open,
                high=max(day.high, forming.high),
                low=min(day.low, forming.low),
                close=forming.close if last else day.close,
                volume=day.volume + forming.volume,
                final=False,
                incomplete=day.incomplete or forming.incomplete,
            )
            return (*days[:index], folded, *days[index + 1 :])
        return tuple(sorted((*days, forming), key=lambda bar: bar.start))

    def views(self) -> tuple[MarketWatchView, ...]:
        keys = tuple(dict.fromkeys((*[item.instrument_id for item in FIXED_INDICES], *self.watchlist, self.selected)))
        until = self.now()
        stored: dict[str, tuple[LiveBar, ...]] = {}
        faults: dict[str, str] = {}
        for key in keys:  # without the lock, which the trades wait for
            try:
                with self.store_access():
                    stored[key] = self.store.read_watched(key, until - timedelta(days=30), until, keys)
            except DomainError as exc:
                # Snapshots carry these views: a broken bar store may cost the chart, never the book or a receipt.
                if exc.code not in _UNREADABLE_STORE:
                    raise
                faults[key] = exc.code
        errors = dict(self.history.state().history_error)
        with self.lock:
            result = []
            now = self.now()
            for key in keys:
                details = self._watch_details(key)
                view = watch_view(
                    key,
                    self._ticks.get(key),
                    stored.get(key, ()),
                    now,
                    self.session.connected and key not in self._await_tick,
                    self.settings,
                    faults.get(key) or errors.get(key, '') or self.failure_code,
                    details,
                )
                if key in self._minutes and self._minutes[key].bar.incomplete:
                    view = replace(view, health=replace(view.health, incomplete=True))
                result.append(view)
            if faults != self._store_faults:
                self._store_faults = faults
                self._revision += 1  # an idle screen repaints only after a new revision
            return tuple(result)

    def index_freshness(self) -> str:
        """How fresh the newest index is, judged as in the quote table; for a reader that must not wait for the lock.

        Before the first minute of a session is over the last trade is of the day before, which says nothing."""
        found = [(tick, key) for key in (item.instrument_id for item in FIXED_INDICES) if (tick := self._ticks.get(key)) is not None]
        if not found:
            return 'UNKNOWN'
        tick, key = max(found, key=lambda row: row[0].received_at)
        now = self.now()
        health = watch_view(key, tick, (), now, self.session.connected and key not in self._await_tick, self.settings, '', {}).health
        earlier = now - timedelta(seconds=self.settings.stopped_seconds)
        opened = watch_view(key, tick, (), earlier, True, self.settings, '', {}).health.freshness != 'CLOSED'
        return health.freshness if opened or health.freshness != 'STOPPED' or tick.received_at >= earlier else 'UNKNOWN'

    def as_of_now(self, views: tuple[MarketWatchView, ...]) -> tuple[MarketWatchView, ...]:
        """Views of an earlier round. They keep their prices and times; whether those are still live is judged by the clock now.

        Waits for no lock."""
        now, connected = self.now(), self.session.connected
        judged = (  # a view says of its last trade all that the judgement needs
            watch_view(key, view if view.received_at else None, (), now, connected and key not in self._await_tick, self.settings, '', {}).health.freshness
            for key, view in ((view.instrument_id, view) for view in views)
        )
        return tuple(replace(view, health=replace(view.health, freshness=freshness)) for view, freshness in zip(views, judged, strict=True))

    @property
    def market_revision(self) -> int:
        try:
            with self.store_access():
                return self._revision + self.store.revision
        except DomainError as exc:
            if exc.code not in _UNREADABLE_STORE:
                raise
            return self._revision

    def health(self, views: tuple[MarketWatchView, ...]) -> OverviewMarketSummary:
        return OverviewMarketSummary(
            tuple(view.health for view in views),
            self._slots(),
            self.settings.subscription_limit,
            self.market_revision,
            any(view.health.freshness != 'LIVE' for view in views),
        )

    def status(self) -> MarketTerminalStatus:
        state = self.history.state()
        return MarketTerminalStatus(
            self.session.connected, self._slots(), self.settings.subscription_limit, self.temporary_id, state.usage, state, self.warning_code()
        )
