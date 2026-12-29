"""Join independent V1 trade and book callbacks without consuming the bar stream."""

from collections import Counter
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from threading import Lock

from quantlab.trading.domain.auto_cycle import QUOTE_VALID_FOR
from quantlab.trading.domain.models import Market, Quote
from quantlab.trading.domain.validation import DomainError, decimal_value, trading_date
from quantlab.trading.ports.interfaces import Clock
from .market_data import OneSidedQuote
from .sdk import InstrumentBinding, TradeDateResolver, market_time, sdk_decimal, sdk_text, sdk_value
from .tick_stream import MAX_CLOCK_BEHIND


@dataclass(frozen=True)
class _Update:
    at: datetime
    received: datetime
    prices: tuple[Decimal, ...]


@dataclass
class _Side:
    ready: _Update | None = None
    waiting: _Update | None = None
    newest: _Update | None = None
    # Keep source ordering independently from the deliverable rows. An invalid
    # payload clears prices, not the fact that these timestamps were accepted.
    high_water: datetime | None = None

    def advance(self, now: datetime) -> None:
        # Keep the first held update as well as the newest. Replacing the first on
        # every tick would starve a busy instrument on a slightly slow clock.
        if self.newest and self.newest.at <= now:
            self.ready, self.waiting = self.newest, None
        elif self.waiting and self.waiting.at <= now:
            self.ready, self.waiting = self.waiting, self.newest

    def put(self, update: _Update) -> None:
        self.advance(update.received)
        self.newest = update
        self.high_water = update.at
        if update.at <= update.received:
            self.ready, self.waiting = update, None
        elif self.waiting is None:
            self.waiting = update


@dataclass
class _Pair:
    trade: _Side = field(default_factory=_Side)
    book: _Side = field(default_factory=_Side)
    seen: bool = False
    barrier: datetime | None = None
    invalidations: int = 0
    floor: datetime | None = None
    strict_floor: bool = True
    # confirmed is historical for same-epoch ordering; acknowledged is the
    # current physical pair. A discarded slot keeps history but not the ACK.
    confirmed: bool = False
    acknowledged: bool = False
    older_trade_at: datetime | None = None

    def predates_confirmation(self, at: datetime) -> bool:
        return self.floor is not None and (at < self.floor or self.strict_floor and at == self.floor)


def _source_time(raw: object) -> datetime:
    stamp = sdk_value(raw, 'datetime')
    if not isinstance(stamp, datetime):
        raise ValueError('invalid callback time')
    return market_time(stamp)


def _prices(raw: object, trade: bool) -> tuple[Decimal, ...]:
    if trade:
        last = sdk_decimal(sdk_value(raw, 'close'), 'last')
        volume = sdk_value(raw, 'volume')
        if last <= 0 or type(volume) is not int or volume <= 0:
            raise ValueError('invalid trade')
        return (last,)
    bid, ask = sdk_value(raw, 'bid_price'), sdk_value(raw, 'ask_price')
    if not all(isinstance(levels, (list, tuple)) and levels for levels in (bid, ask)):
        raise ValueError('missing levels')
    buy, sell = sdk_decimal(bid[0], 'bid'), sdk_decimal(ask[0], 'ask')
    if min(buy, sell) < 0 or buy == sell == 0 or buy > sell > 0:
        raise ValueError('invalid spread')
    return buy, sell


class QuoteJoin:
    """Each binding owns a slot. Replacing it fences even a callback still decoding its code."""

    def __init__(self, clock: Clock, bindings: Iterable[InstrumentBinding] | Mapping[str, InstrumentBinding], session_resolver: TradeDateResolver | None):
        self.clock = clock
        self.resolver = session_resolver
        self._lock = Lock()
        self._epoch = object()
        self._errors: Counter[str] = Counter()
        self._codes: dict[tuple[str, str], str] = {}
        self._pairs: dict[str, _Pair] = {}
        for binding in bindings.values() if isinstance(bindings, Mapping) else bindings:
            key = ('stk' if binding.spec.market is Market.STOCK else 'fop', binding.sdk_code)
            instrument_id = binding.spec.instrument_id
            if key in self._codes or instrument_id in self._pairs:
                raise DomainError('instrument_unresolved', 'ambiguous quote binding')
            self._codes[key] = instrument_id
            self._pairs[instrument_id] = _Pair()

    def reset(self) -> None:
        with self._lock:
            self._epoch = object()
            self._pairs = {key: _Pair() for key in self._pairs}

    def discard(self, instrument_id: str) -> None:
        with self._lock:
            if instrument_id in self._pairs:
                previous = self._pairs[instrument_id]
                self._pairs = {
                    **self._pairs,
                    instrument_id: _Pair(
                        trade=_Side(high_water=previous.trade.high_water),
                        book=_Side(high_water=previous.book.high_water),
                        barrier=previous.barrier,
                        floor=previous.floor,
                        strict_floor=previous.strict_floor,
                        confirmed=previous.confirmed,
                    ),
                }

    def confirm(self, instrument_id: str, floor: datetime | None, *, strict: bool = True) -> None:
        """Fence both halves after subscription acknowledgement.

        The caller supplies the source-time cutoff, including allowed clock
        uncertainty on reacquire. This is a conservative time fence, not proof
        that the SDK attaches a connection id. Only a proven first physical
        lease may allow equality or omit the cutoff.
        """
        if floor is not None and (not isinstance(floor, datetime) or floor.utcoffset() is None):
            raise DomainError('validation_failed', 'quote confirmation time')
        with self._lock:
            previous = self._pairs.get(instrument_id)
            if previous is None:
                return
            # A same-epoch confirmation cannot erase trusted source ordering
            # or a halt, even if the computer clock has moved backwards. Only
            # the explicitly proven first physical subscription can forget
            # its unconfirmed rows and allow equality with its own ACK.
            if previous.confirmed:
                strict = True
            if strict and floor is None:
                raise DomainError('validation_failed', 'ambiguous quote confirmation time')
            if previous.floor is not None:
                floor = max(previous.floor, floor) if floor is not None else previous.floor
            self._pairs = {
                **self._pairs,
                instrument_id: _Pair(
                    trade=_Side(high_water=previous.trade.high_water if strict else None),
                    book=_Side(high_water=previous.book.high_water if strict else None),
                    barrier=previous.barrier if strict else None,
                    floor=floor,
                    strict_floor=strict,
                    confirmed=True,
                    acknowledged=True,
                ),
            }

    def seen(self, instrument_id: str) -> bool:
        with self._lock:
            return instrument_id in self._pairs and self._pairs[instrument_id].seen

    def drain_older_trades(self, instrument_ids: Iterable[str]) -> dict[str, datetime]:
        """Drain bounded passive diagnostics for current acknowledged slots.

        A timestamp only records a genuine rejected older trade; it is not
        a price, an execution refusal, or proof of any quote's freshness.
        """
        requested = tuple(dict.fromkeys(instrument_ids))
        result = {}
        with self._lock:
            for key in requested:
                pair = self._pairs.get(key)
                if pair is not None and pair.acknowledged and pair.older_trade_at is not None:
                    result[key] = pair.older_trade_at
                    pair.older_trade_at = None
        return result

    def drain_errors(self) -> dict[str, int]:
        with self._lock:
            errors, self._errors = self._errors, Counter()
        return dict(errors)

    def receiver(self, kind: str) -> Callable[..., None]:
        """Create a callback for this connection only (native V1 or exchange + V1)."""
        with self._lock:
            epoch = self._epoch

        def callback(*args: object) -> None:
            if len(args) in (1, 2):
                self._receive(kind, args[-1], epoch)
            else:
                with self._lock:
                    if epoch is self._epoch:
                        self._errors['invalid_callback'] += 1

        return callback

    def receive(self, kind: str, raw: object) -> None:
        """Accept data from a caller which already fences its connection."""
        self._receive(kind, raw, None)

    def _receive(self, kind: str, raw: object, epoch: object | None) -> None:
        with self._lock:
            if epoch is not None and epoch is not self._epoch:
                return
            slots = self._pairs
        pair = None
        at = None
        try:
            now = self.clock.now()
            channel, family = kind.split('_')
            instrument_id = self._codes.get((family, sdk_text(sdk_value(raw, 'code'))))
            if instrument_id is None or channel not in ('tick', 'bidask'):
                with self._lock:
                    self._errors['unknown_code'] += 1
                return
            pair = slots[instrument_id]
            with self._lock:
                if self._pairs.get(instrument_id) is not pair:
                    return
                pair.seen = True
                serial = pair.invalidations
            if pair.floor is not None:
                # Old native deliveries must not affect the new slot, even
                # with an invalid/suspended payload. An unparseable time alone
                # cannot establish provenance; normal fail-closed handling
                # below still applies unless this row is deliberately ignored.
                try:
                    at = _source_time(raw)
                except Exception:
                    pass
                if at is not None and pair.predates_confirmation(at):
                    return
            suspended = False
            if family == 'stk':
                suspended = sdk_value(raw, 'suspend')
                if suspended is not True and suspended is not False:
                    raise ValueError('invalid suspend flag')
            # A halt is authoritative even if this row is a trial or odd lot;
            # such a row supplies no prices but must revoke regular quotes.
            if not suspended:
                trial = sdk_value(raw, 'simtrade')
                if trial is True:
                    return
                if trial is not False:
                    raise ValueError('invalid trial flag')
                if family == 'stk':
                    odd = sdk_value(raw, 'intraday_odd')
                    if odd is True:
                        return
                    if odd is not False:
                        raise ValueError('invalid lot flag')
            if at is None:
                at = _source_time(raw)
            if pair.predates_confirmation(at):
                return
            if at - now > MAX_CLOCK_BEHIND:
                self._invalidate(pair, None, 'clock_behind')
                return
            if suspended:
                self._invalidate(pair, at, 'suspended')
                return
            trade = channel == 'tick'
            update = _Update(at, now, _prices(raw, trade))
            with self._lock:
                if self._pairs[instrument_id] is not pair or pair.invalidations != serial:
                    return
                if pair.barrier is not None and at <= pair.barrier:
                    return
                side = pair.trade if trade else pair.book
                if side.high_water is None or at > side.high_water:
                    side.put(update)
                    return
                # Equal timestamps and out-of-order books are not the
                # former "older trade than prior quote" diagnostic.
                if not trade or at == side.high_water:
                    return
            # Only the rejected older trade takes this diagnostic path.
            # Validate its numeric bounds outside the callback lock.
            try:
                self._record_older_trade(instrument_id, pair, serial, update)
            except Exception:
                pass  # Passive diagnostics must never revoke executable prices.
        except Exception:
            self._invalidate(pair, at, 'invalid_callback')

    def _record_older_trade(self, instrument_id: str, pair: _Pair, serial: int, update: _Update) -> None:
        try:
            decimal_value(update.prices[0], 'last', positive=True)
        except DomainError:
            return
        # No log I/O, no calendar or engine lock, no price state mutation.
        # Require an actually ready preceding pair, never held future data,
        # an unconfirmed slot, or a revoked/halted price.
        with self._lock:
            if self._pairs.get(instrument_id) is not pair or not pair.acknowledged or pair.invalidations != serial:
                return
            trade, book = pair.trade.ready, pair.book.ready
            if trade is None or book is None or update.at >= trade.at:
                return
            if max(trade.at, trade.received, book.at, book.received) > update.received or min(trade.received, book.received) < trade.at:
                return
            if min(book.prices) <= 0:
                return
            if pair.older_trade_at is None or update.at < pair.older_trade_at:
                pair.older_trade_at = update.at

    def _invalidate(self, pair: _Pair | None, at: datetime | None, reason: str) -> None:
        with self._lock:
            self._errors[reason] += 1
            if pair is None:
                return
            pair.invalidations += 1
            pair.older_trade_at = None
            if at is not None and (pair.barrier is None or at > pair.barrier):
                pair.barrier = at
            # Fence ready values too: a later but not-yet-deliverable value
            # cannot make a pre-suspension ready value safe.
            for side in (pair.trade, pair.book):
                for name in ('ready', 'waiting', 'newest'):
                    row = getattr(side, name)
                    if at is None or row is not None and row.at <= at:
                        setattr(side, name, None)

    def _ready(self, instrument_id: str) -> tuple[_Update | None, _Update | None]:
        now = self.clock.now()
        with self._lock:
            pair = self._pairs.get(instrument_id)
            if pair is None:
                return None, None
            pair.trade.advance(now)
            pair.book.advance(now)
            return pair.trade.ready, pair.book.ready

    def times(self, instrument_id: str) -> tuple[datetime | None, datetime | None]:
        trade, book = self._ready(instrument_id)
        return trade.at if trade else None, book.at if book else None

    def received(self, instrument_id: str) -> datetime | None:
        return max((row.received for row in self._ready(instrument_id) if row), default=None)

    def notice_book_received(self, instrument_id: str) -> datetime | None:
        """Actual book receipt for quiet-vs-interruption notices only.

        Neither a fresh book nor this timestamp proves the trade feed is
        healthy. In particular, never turn it into an execution quote or
        replace the honest earlier-of-both receipt of an existing quote.
        No first trade, ambiguous source/receipt/session, an unconfirmed
        subscription, or a new pending row all mean no notice evidence.
        Both book timestamps must satisfy the existing quote age limit;
        the consumer also checks receipt age when using this observation.
        """
        now = self.clock.now()
        with self._lock:
            pair = self._pairs.get(instrument_id)
            if pair is None or not pair.acknowledged:
                return None
            # Inspect the newest rows without moving either mailbox. If one
            # is still held for clock catch-up, no health claim is made.
            trade, book = pair.trade.newest, pair.book.newest
            serial = pair.invalidations
            resolver = self.resolver
        if trade is None or book is None or resolver is None:
            return None
        try:
            stamps = (trade.at, book.at, trade.received, book.received)
            if max(stamps) > now or min(trade.received, book.received) < trade.at or book.received < book.at:
                return None
            if now - book.at > QUOTE_VALID_FOR or now - book.received > QUOTE_VALID_FOR:
                return None
            bid, ask = book.prices
            decimal_value(bid, 'bid', positive=True)
            decimal_value(ask, 'ask', positive=True)
            decimal_value(trade.prices[0], 'last', positive=True)
            if bid > ask:
                return None
            date, session = resolver.session_at(instrument_id, now)
            trading_date(date)
            if session not in ('DAY', 'NIGHT') or any(resolver.session_at(instrument_id, stamp) != (date, session) for stamp in set(stamps)):
                return None
            checked_at = self.clock.now()
            if checked_at < now or checked_at - book.at > QUOTE_VALID_FOR or checked_at - book.received > QUOTE_VALID_FOR:
                return None
            # No engine lock and no callbacks or logging during calendar
            # resolution. Reject if a halt, new pending row, or resubscription
            # changed this evidence while the reader was outside the lock.
            with self._lock:
                if (
                    self._pairs.get(instrument_id) is pair
                    and pair.acknowledged
                    and pair.invalidations == serial
                    and pair.trade.newest is trade
                    and pair.book.newest is book
                    and self.resolver is resolver
                ):
                    return book.received
        except Exception:
            # A health observation is never authority for a valid Quote.
            # Genuine execution/SDK failures retain their ordinary counters.
            return None
        return None

    def latest(self, instrument_id: str) -> Quote | OneSidedQuote | None:
        trade, book = self._ready(instrument_id)
        if trade is None or book is None or self.resolver is None:
            return None
        # A held update cannot be delivered before its source time. Do not
        # re-date it to the time of this read. An earlier book receipt must
        # wait for a new book if it predates the trade (Quote invariant).
        received = min(trade.received, book.received)
        now = self.clock.now()
        # When the book is at least as new as the trade, the existing trade
        # expiry already blocks execution. Keep that original quote for diagnostics.
        older_book = book.at < trade.at
        if older_book and now - book.at > QUOTE_VALID_FOR:
            return None
        if received < trade.at or max(trade.at, book.at, trade.received, book.received) > now:
            return None
        try:
            date, session = self.resolver.session_at(instrument_id, trade.at)
            if self.resolver.session_at(instrument_id, book.at) != (date, session) or self.resolver.session_at(instrument_id, now) != (date, session):
                return None
            bid, ask = book.prices
            if not bid or not ask:
                result = OneSidedQuote('validation_failed', 'ask' if bid else 'bid')
            else:
                result = Quote(instrument_id, bid, ask, trade.prices[0], trade.at, received, date, session, source='SHIOAJI')
            checked = self.clock.now()
            if checked < now or (older_book and checked - book.at > QUOTE_VALID_FOR):
                return None
            # Session resolution runs outside the callback lock. A reset,
            # suspension or replacement during that lookup invalidates its result.
            with self._lock:
                pair = self._pairs.get(instrument_id)
                return result if pair and pair.trade.ready is trade and pair.book.ready is book else None
        except Exception as error:
            # Legitimate session closure is an ordinary refusal, not a
            # callback failure. Keep returning no quote without flooding the
            # polling log at night, on holidays or across session boundaries.
            if not isinstance(error, DomainError) or error.code != 'session_closed':
                with self._lock:
                    self._errors['invalid_session'] += 1
            return None
