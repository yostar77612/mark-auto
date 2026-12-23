"""Watch-only subscriptions and durable chart queries, independent of execution."""

from collections import deque
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import date, datetime, time, timedelta, timezone
import logging
from threading import RLock
from time import monotonic
from typing import Callable, Iterator
from zoneinfo import ZoneInfo

from quantlab.trading.domain.freshness import LiveMarketSettings
from quantlab.trading.domain.live_bars import LiveBar, MinuteState, aggregate_bars, compose_minute, finalize_minute
from quantlab.trading.domain.ticks import Tick
from quantlab.trading.domain.validation import DomainError
from quantlab.trading.domain.futures_hours import DAY_CLOSE
from quantlab.trading.domain.watch import FIXED_INDICES, FUTURE_NAMES, WatchInstrument, WatchKind
from quantlab.trading.ports.history import HistoryUsage, KlineStorePort, MarketSessionPort, StoreUnavailable
from quantlab.trading.ports.tick_stream import TickLoss
from .contracts import MarketSeriesPage, MarketSeriesQuery, MarketWatchView, OverviewMarketSummary
from .history_sync import AFTER_CLOSE, HistorySync, HistorySyncState
from .market_terminal_views import watch_view
from .order_book_contracts import OrderBookView, TapeEntry

logger = logging.getLogger(__name__)

_UNREADABLE_STORE = ('kline_store_checking', 'kline_store_unavailable')
_STORE_RETRY_SECONDS = 10.0
_TAIPEI = ZoneInfo('Asia/Taipei')
TAPE_LIMIT = 200
_CHART_DAY_START = time(8)  # between the night session and the day sessions
# The chart refuses more than 100,000 bars, and every refresh costs the window some 5 ms per 1,000. This is a whole year of
# a stock and about 60 trade dates of a future with its night session.
CHART_BAR_LIMIT = 70_000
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
        session: MarketSessionPort,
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
        self.lock = RLock()
        self.subscriptions: dict[str, WatchInstrument] = {}
        self.background: tuple[WatchInstrument, ...] = ()
        # Received for the shadow record, which gives up its slot to anything the user asks for.
        self.observed: WatchInstrument | None = None
        self._observed_refusal = ''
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
        # The observed instrument's own feed: the last finished minutes and the forming one. While only the shadow record
        # asks for the instrument, nothing else hears of it, so alerts and automatic trading behave as without it.
        self.on_observed_tick: Callable[[Tick, tuple[LiveBar, ...]], None] = lambda tick, bars: None
        self.on_observed_bars: Callable[[str, tuple[LiveBar, ...], datetime, date], None] = lambda key, bars, now, day: None

    @contextmanager
    def store_access(self) -> Iterator[None]:
        """This service and the alerts read the bar store only in here, because they hold locks the trading loop waits for.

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

    def _all_instruments(self) -> dict[str, WatchInstrument]:
        items = {item.instrument_id: item for item in (*FIXED_INDICES, *self.directory())}
        for key in self._stored_instrument_ids():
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

    def resolve(self, instrument_id: str) -> WatchInstrument:
        item = self._all_instruments().get(instrument_id)
        if item is None:
            raise DomainError('symbol_not_found')
        return item

    def keep_synced(self, instruments: tuple[WatchInstrument, ...]) -> None:
        """Keep K-line history synced for instruments without live quote subscriptions or watchlist entries."""
        with self.lock:
            self.background = tuple(dict.fromkeys(instruments))

    def observe(self, instrument: WatchInstrument) -> None:
        """Also receive the trades of one instrument, after everything the user sees and only while a slot is free."""
        with self.lock:
            self.observed = instrument
            self._sync_observed()

    @property
    def observed_code(self) -> str:
        """Why the observed instrument is not being received, or ''."""
        if self.observed is None or self.observed.instrument_id in self.subscriptions:
            return ''
        return self._observed_refusal if self.session.connected and self._observed_refusal else 'market_data_not_connected'

    def _sync_observed(self) -> None:
        if self.observed is None or not self.session.connected:
            return
        try:
            self._observed_refusal = '' if self._subscribe(self.observed) else 'subscription_limit_reached'
        except DomainError as error:
            self._observed_refusal = error.code
            logger.warning('shadow subscription refused (%s)', error.code)

    def _release_observed(self) -> bool:
        """Free the slot held only for the shadow record; False when there is none to free."""
        key = self.observed.instrument_id if self.observed is not None else ''
        if key not in self.subscriptions or not self._shadow_only(key):
            return False
        self.session.unsubscribe(key)
        self.subscriptions.pop(key)
        self._observed_refusal = 'subscription_limit_reached'
        return True

    def connected(self) -> None:
        with self.lock:
            self.active = True
            self.subscriptions.clear()
            self.temporary_id = ''
            self._tape.clear()
            self._tape_totals.clear()
            self._tape_since.clear()
            self._bidask_id = ''
            # One instrument the broker cannot subscribe must not fail the whole connection.
            for key in (*[item.instrument_id for item in FIXED_INDICES], *self.watchlist):
                self._try(self._subscribe, self.resolve(key))
            main = self.resolve(self.selected)
            if main.instrument_id not in self.subscriptions:
                self._try(self._temporary, main)
            self._sync_bidask()
            self._observed_refusal = ''
            if self._has_connected:
                targets = tuple({item.instrument_id: item for item in (*self.subscriptions.values(), *self.background)}.values())
                self.history.reconnected(targets)
            else:
                self.history.connected(FIXED_INDICES, tuple(self.resolve(key) for key in self.watchlist), main)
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
            self.temporary_id = ''
            self._bidask_id = ''
            self._revision += 1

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
        item = self._all_instruments().get(self.selected)
        wanted = item.instrument_id if item is not None and item.kind is WatchKind.STOCK else ''
        if self._bidask_id != wanted:
            self._release_bidask()
        if wanted and wanted != self._bidask_id:
            if self._slots() >= self.settings.subscription_limit:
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

    def _is_observed(self, instrument_id: str) -> bool:
        return self.observed is not None and self.observed.instrument_id == instrument_id

    def _shadow_only(self, instrument_id: str) -> bool:
        return (
            self._is_observed(instrument_id) and instrument_id != self.selected and instrument_id != self.temporary_id and instrument_id not in self.watchlist
        )

    def _subscribe(self, item: WatchInstrument) -> bool:
        if item.instrument_id in self.subscriptions:
            return True
        if self._slots() >= self.settings.subscription_limit and (item == self.observed or not self._release_observed()):
            return False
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
                if not self._is_observed(self.temporary_id):
                    self.session.unsubscribe(self.temporary_id)
                    self.subscriptions.pop(self.temporary_id, None)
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
                elif key in self.subscriptions and not self._is_observed(key):
                    self.session.unsubscribe(key)
                    self.subscriptions.pop(key)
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
        was building nor the next minute of any subscribed instrument can be called complete."""
        with self.lock:
            if code != self.failure_code:
                self._revision += 1  # a fault that repeats twice a second must not make every chart read again
            self.failure_code = code
            self._interrupt_minutes()
            self._gap = set(self.subscriptions)

    def _interrupt_minutes(self) -> None:
        self._minutes = {key: replace(state, bar=replace(state.bar, incomplete=True)) for key, state in self._minutes.items()}

    def _poll(self) -> None:
        if not self.session.connected:
            if self._last_connected:
                self.disconnected()
            return
        with self.lock:
            self.history.resume_if_new_day()
            for loss in self.session.drain_tick_losses():
                self._remember_loss(loss)
            for tick in self.session.drain_ticks(self.settings.queue_limit):
                self._accept(tick, tick.instrument_id in self._gap)
                self._gap.discard(tick.instrument_id)
            now = self.now()
            # Ticks stop at the unsubscribe, so such a minute can never be a complete bar.
            self._minutes = {key: state for key, state in self._minutes.items() if key in self.subscriptions}
            self._lost = {key: lost for key, lost in self._lost.items() if key in self.subscriptions}
            for key, state in tuple(self._minutes.items()):
                final = finalize_minute(state, now=now)
                if final.bar.final and not state.bar.final:
                    self._minutes[key] = final
                    self._retain((final.bar,))
                    if self._is_observed(key):
                        self.on_observed_bars(key, self._live.get(key, ())[-2:], now, final.bar.trade_date)
                    if not self._shadow_only(key):
                        self.on_bars(key, self._live.get(key, ()), now, final.bar.trade_date)
            instruments = tuple(
                self.subscriptions[key]
                for key in self.subscriptions
                # One received only for the shadow record follows the background list, not the watched stocks' close.
                if key != self.temporary_id and (not self._is_observed(key) or key in self.watchlist)
            )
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

    def _remember_loss(self, loss: TickLoss) -> None:
        """No trade that was lost comes in the round, or even in the minute, of one that was not.

        Losses within a minute of each other are one stretch, or a clock that is behind for hours would leave thousands.
        A single wrong stamp far ahead stays one of its own, and spoils nothing between now and then.
        """
        key, near, apart = loss.instrument_id, timedelta(minutes=1), []
        first, last = loss.first_source_at, loss.last_source_at
        for stretch in self._lost.get(key, ()):
            if first <= stretch[1] + near and last >= stretch[0] - near:
                first, last = min(first, stretch[0]), max(last, stretch[1])
            else:
                apart.append(stretch)
        self._lost[key] = (*apart, (first, last))
        state = self._minutes.get(key)
        if state is not None and first < state.bar.end and last >= state.bar.start:
            self._minutes[key] = replace(state, bar=replace(state.bar, incomplete=True))

    def _accept(self, tick: Tick, incomplete: bool) -> None:
        if tick.instrument_id not in self.subscriptions:
            return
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
        if self._is_observed(tick.instrument_id):
            self.on_observed_tick(tick, (*self._live.get(tick.instrument_id, ())[-2:], update.state.bar))
        if not self._shadow_only(tick.instrument_id):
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
        with self.lock:
            if query.retry_history and self.session.connected:
                self.history.refresh(item, query.period, item.instrument_id in self.watchlist)
            if query.limit > self.settings.series_page_limit:
                raise DomainError('validation_failed', 'series page limit')
            key = query.instrument_id, query.period
            if query.offset:
                cached = self._pages.get(key)
                if cached is None or query.market_revision != cached[0]:
                    raise DomainError('state_conflict', 'chart page revision changed')
                revision, bars = cached
            else:
                now = self.now()
                current = self._minutes.get(query.instrument_id)
                forming = current.bar if current is not None and not current.bar.final else None
                if query.period in ('1d', '1w'):
                    with self.store_access():
                        bars = self._day_bars(item, now, forming)
                    if query.period == '1w':
                        bars = _week_bars(bars, now)
                else:
                    # From a morning on: a beginning that moved with the clock would make every reader begin anew each minute.
                    first_day = now.astimezone(_TAIPEI).date() - timedelta(days=self.history.settings.daily_lookback_days)
                    start = datetime.combine(first_day, _CHART_DAY_START, _TAIPEI).astimezone(timezone.utc)
                    with self.store_access():
                        persisted = self.store.read_cached(query.instrument_id, start, now)
                    merged = {bar.start: bar for bar in persisted}
                    if forming is not None and forming.start not in merged:
                        merged[forming.start] = forming
                    bars = tuple(sorted(merged.values(), key=lambda bar: bar.start))
                    if query.period != '1m':
                        bars = aggregate_bars(bars, query.period, now=now)
                    bars = _newest(bars)
                revision = self.market_revision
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
        with self.lock:
            history = self.history.state()
            errors = dict(history.history_error)
            keys = tuple(dict.fromkeys((*[item.instrument_id for item in FIXED_INDICES], *self.watchlist, self.selected)))
            result = []
            now = self.now()
            faults: dict[str, str] = {}
            for key in keys:
                bars = ()
                try:
                    with self.store_access():
                        bars = self.store.read_watched(key, now - timedelta(days=30), now, keys)
                except DomainError as exc:
                    # Snapshots carry these views: a broken bar store may cost the chart, never the book or a receipt.
                    if exc.code not in _UNREADABLE_STORE:
                        raise
                    faults[key] = exc.code
                details = self.session.quote_details(key)
                view = watch_view(
                    key,
                    self._ticks.get(key),
                    bars,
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
