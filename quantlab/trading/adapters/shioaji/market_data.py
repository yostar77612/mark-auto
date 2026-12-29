"""Bounded history, reference-counted subscriptions and explicit session mapping."""

from dataclasses import replace
from datetime import datetime, timedelta
import logging
from typing import Protocol

from quantlab.trading.domain.models import InstrumentSpec, Quote
from quantlab.trading.domain.ticks import Tick
from quantlab.trading.domain.validation import DomainError, aware, decimal_value, trading_date
from quantlab.trading.ports.contracts import DataBatch, SubscriptionReceipt
from quantlab.trading.ports.interfaces import Clock
from .mapping import history_from_sdk
from .sdk import TAIPEI, InstrumentBinding, SDKClient, TradeDateResolver, market_time, query_error, sdk_decimal, sdk_value
from .tick_stream import MAX_CLOCK_BEHIND, ShioajiTickStream

logger = logging.getLogger(__name__)
# Beyond this the encoding of the time or a clock may be wrong; a quote is refused as stale long before.
_HOURS_BEHIND = timedelta(hours=2)
_WAITED_QUOTE = timedelta(seconds=10)  # rounds follow each other within a second or two


class MarketDataContext(Protocol):
    connected: bool
    client: SDKClient
    clock: Clock
    bindings: dict[str, InstrumentBinding]
    subscriptions: dict[str, tuple[str, ...]]
    subscribed_at: dict[str, datetime]
    subscription_counter: int
    subscription_limit: int
    session_resolver: TradeDateResolver | None
    quote_version: object
    tick_stream: ShioajiTickStream | None
    waiting_quotes: dict[str, Quote]
    quote_times: dict[str, str]
    quotes_empty: bool

    def resolve(self, instrument_id: str) -> InstrumentSpec: ...


def history(context: MarketDataContext, instrument_id: str, start: datetime, end: datetime) -> DataBatch:
    aware(start)
    aware(end)
    if not context.connected or end <= start or end - start > timedelta(days=30):
        raise DomainError('validation_failed', 'connected history range must be within 30 days')
    context.resolve(instrument_id)
    try:
        raw = context.client.kbars(
            contract=context.client.contracts.get(context.bindings[instrument_id].sdk_code),
            start=start.astimezone(TAIPEI).date().isoformat(),
            end=end.astimezone(TAIPEI).date().isoformat(),
        )
    except Exception as exc:
        raise query_error(exc, 'history query failed') from None
    bars = tuple(bar for bar in history_from_sdk(raw, context.bindings[instrument_id]) if start <= bar.start and bar.available_at <= end)
    return DataBatch(instrument_id, bars, 'SHIOAJI', bool(bars), '' if bars else 'no_data')


def subscribe(context: MarketDataContext, instrument_ids: tuple[str, ...]) -> SubscriptionReceipt:
    limit = context.subscription_limit
    if not context.connected or type(instrument_ids) is not tuple or not 1 <= len(instrument_ids) <= limit or len(set(instrument_ids)) != len(instrument_ids):
        raise DomainError('capability_missing', 'subscription configuration/capacity')
    if context.quote_version is None:
        raise DomainError('capability_missing', 'explicit pinned SDK quote version required')
    active = {instrument_id for group in context.subscriptions.values() for instrument_id in group}
    if len(active | set(instrument_ids)) > limit or len(context.subscriptions) >= limit:
        raise DomainError('capability_missing', 'total subscription capacity')
    subscribed: list[object] = []
    try:
        if context.tick_stream is not None:
            context.tick_stream.start()
            context.tick_stream.set_active(active | set(instrument_ids))
        for instrument_id in instrument_ids:
            context.resolve(instrument_id)
            if instrument_id not in active:
                contract = context.client.contracts.get(context.bindings[instrument_id].sdk_code)
                context.client.subscribe(contract, quote_type='tick', version=context.quote_version)
                subscribed.append(contract)
    except Exception:
        if context.tick_stream is not None:
            context.tick_stream.set_active(active)
        for contract in subscribed:
            context.client.unsubscribe(contract, quote_type='tick', version=context.quote_version)
        raise DomainError('capability_missing', 'subscription failed; partial subscriptions removed') from None
    now = context.clock.now()  # after the SDK calls: a trade before their return may be missing
    context.subscribed_at.update({instrument_id: now for instrument_id in instrument_ids if instrument_id not in active})
    # The trading loop reads both without a lock, so the start is written before the group becomes visible.
    context.subscription_counter += 1
    subscription_id = f'shioaji-sub-{context.subscription_counter}'
    context.subscriptions[subscription_id] = instrument_ids
    return SubscriptionReceipt(subscription_id, instrument_ids, True, now)


def unsubscribe(context: MarketDataContext, subscription_id: str) -> None:
    own = context.subscriptions.get(subscription_id, ())
    other = {instrument_id for key, group in context.subscriptions.items() if key != subscription_id for instrument_id in group}
    for instrument_id in own:
        if instrument_id not in other:
            context.client.unsubscribe(context.client.contracts.get(context.bindings[instrument_id].sdk_code), quote_type='tick', version=context.quote_version)
    # Keep receipt until every unsubscription succeeded, so a failure is visible.
    context.subscriptions.pop(subscription_id, None)
    if context.tick_stream is not None:
        context.tick_stream.set_active({key for group in context.subscriptions.values() for key in group})


def drain_ticks(context: MarketDataContext, max_items: int) -> tuple[Tick, ...]:
    return context.tick_stream.drain_ticks(max_items) if context.connected and context.tick_stream is not None else ()


def _report_quote_time(context: MarketDataContext, instrument_id: str, source_at: datetime, now: datetime, *, timestamp_kind: str = 'trade') -> None:
    """Say which way a quote time is off, once per change. Every quote was refused for weeks and nothing told the reason.

    It never corrects a time: a wrong guess would make a trade of 8 hours ago look like one of now. Outside the session
    'behind' is normal, the last trade is an old one.
    """
    ahead = source_at - now
    reason = 'quote_time_ahead' if ahead > MAX_CLOCK_BEHIND else 'quote_time_behind' if -ahead > _HOURS_BEHIND else 'quote_time_current'
    if reason == context.quote_times.get(instrument_id, 'quote_time_current'):
        return
    context.quote_times[instrument_id] = reason
    logger.warning(
        'Quote time of %s: %s, %.2f h from now (%s %s, this computer %s)',
        instrument_id,
        reason,
        ahead.total_seconds() / 3600,
        timestamp_kind,
        source_at.astimezone(TAIPEI).isoformat(timespec='seconds'),
        now.astimezone(TAIPEI).isoformat(timespec='seconds'),
    )


def latest(context: MarketDataContext, instrument_id: str) -> Quote | None:
    if not context.connected:
        raise DomainError('capability_missing', 'disconnected quote')
    context.resolve(instrument_id)
    try:
        rows = context.client.snapshots([context.client.contracts.get(context.bindings[instrument_id].sdk_code)])
    except Exception as exc:
        raise query_error(exc, 'quote query failed') from None
    context.quotes_empty = not rows
    if not rows:
        return None
    if len(rows) != 1:
        raise DomainError('reconciliation_required', 'quote count')
    return _quote_from_row(context, instrument_id, rows[0])


def latest_many(
    context: MarketDataContext, instrument_ids: tuple[str, ...], *, warn_empty: bool = False, diagnostic_only: bool = False
) -> dict[str, Quote | DomainError | None]:
    """One query for all of them: the broker limits the queries per ten seconds, not the contracts (up to 500) of one.

    An instrument whose contract or row is refused gets the error in place of a quote; the others keep theirs. The broker
    does not promise the order of the rows, so a row counts only for the contract code it names. No rows at all is no quote.
    """
    if not context.connected:
        raise DomainError('capability_missing', 'disconnected quote')
    results: dict[str, Quote | DomainError | None] = {}
    contracts: dict[str, object] = {}
    for instrument_id in instrument_ids:
        try:
            context.resolve(instrument_id)
            code = context.bindings[instrument_id].sdk_code
            try:
                contracts[code] = context.client.contracts.get(code)
            except Exception as exc:
                raise query_error(exc, 'quote query failed') from None
            results[instrument_id] = None
        except DomainError as error:
            results[instrument_id] = error
    asked = tuple(instrument_id for instrument_id in instrument_ids if results[instrument_id] is None)
    if not asked:
        return results
    try:
        rows = context.client.snapshots(list(contracts.values()))
    except Exception as exc:
        failure = query_error(exc, 'quote query failed')
        return {**results, **dict.fromkeys(asked, failure)}
    context.quotes_empty = not rows
    if not rows:
        # Execution subscription bootstrap has no periodic quote round to
        # report this allowance symptom. Report an actual empty native batch,
        # not a quiet stream, refused contract or failed RPC. Count only the
        # contracts that were sent, and never expose SDK payloads.
        if warn_empty:
            logger.warning('Quotes: an empty answer for %s contracts; the daily market-data allowance may be used up', len(contracts))
        return results
    named: dict[str, list[object]] = {}
    for raw in rows:
        code = getattr(raw, 'code', None)
        if isinstance(code, str):
            named.setdefault(code, []).append(raw)
    for instrument_id in asked:
        found = named.get(context.bindings[instrument_id].sdk_code, [])
        try:
            if len(found) != 1:
                raise DomainError('reconciliation_required', 'quote count' if found else 'quote missing')
            if diagnostic_only:
                _check_snapshot_row(context, instrument_id, found[0])
            else:
                results[instrument_id] = _quote_from_row(context, instrument_id, found[0])
        except DomainError as error:
            results[instrument_id] = error
    return results


def _check_snapshot_row(context: MarketDataContext, instrument_id: str, raw: object) -> None:
    """Check a one-shot RPC without constructing a trade, touching the waiting slot or refreshing any quote."""
    stamp = market_time(sdk_value(raw, 'ts'))
    now = context.clock.now()
    _report_quote_time(context, instrument_id, stamp, now, timestamp_kind='snapshot')
    if stamp - now > MAX_CLOCK_BEHIND:
        raise DomainError('validation_failed', 'quote time is ahead of this computer')
    if context.session_resolver is None:
        raise DomainError('calendar_missing', 'explicit trade-date/session mapping required')
    day, session = context.session_resolver.session_at(instrument_id, stamp)
    trading_date(day)
    try:
        bid, ask, last = _prices(raw)
    except OneSidedQuote as exc:
        # A snapshot can have an empty side without proving a current limit lock.
        raise DomainError(exc.code, f'initial snapshot missing {exc.detail}; current book unknown') from None
    for name, value in (('bid', bid), ('ask', ask), ('last', last)):
        decimal_value(value, name, positive=True)
    if bid > ask or session not in ('DAY', 'NIGHT'):
        raise DomainError('validation_failed', 'quote ordering/session')


def _quote_from_row(context: MarketDataContext, instrument_id: str, raw: object) -> Quote | None:
    source_at = market_time(sdk_value(raw, 'ts'))
    now = context.clock.now()
    _report_quote_time(context, instrument_id, source_at, now)
    waited = context.waiting_quotes.pop(instrument_id, None)
    if source_at - now > MAX_CLOCK_BEHIND:  # before the session is looked up, which would call it closed
        raise DomainError('validation_failed', 'quote time is ahead of this computer')
    if context.session_resolver is None:
        raise DomainError('calendar_missing', 'explicit trade-date/session mapping required')
    trade_date, session = context.session_resolver.session_at(instrument_id, source_at)
    # A snapshot ahead of the clock says that the clock is behind, see MAX_CLOCK_BEHIND. It waits for a later round.
    ahead = source_at > now
    quote = Quote(
        instrument_id,
        *_prices(raw),
        source_at,
        source_at if ahead else now,
        trade_date,
        session,
        source='SHIOAJI',
    )
    if not ahead:
        return quote
    if waited is not None and now - waited.source_at > _WAITED_QUOTE:  # the rounds were interrupted
        waited = None
    due = waited is not None and waited.source_at <= now
    context.waiting_quotes[instrument_id] = quote if due or waited is None else waited
    return replace(waited, received_at=now) if due else None


class OneSidedQuote(DomainError):
    """No bid or no ask beside a last price: a contract locked at its limit, which nobody buys or nobody sells."""


def _prices(raw: object) -> tuple:
    """Bid, ask and last."""
    bid = sdk_decimal(sdk_value(raw, 'buy_price'), 'bid')
    ask = sdk_decimal(sdk_value(raw, 'sell_price'), 'ask')
    last = sdk_decimal(sdk_value(raw, 'close'), 'last')
    if last > 0 and min(bid, ask) == 0 < max(bid, ask):
        raise OneSidedQuote('validation_failed', 'ask' if bid else 'bid')  # exactly as the quote itself would refuse it
    return bid, ask, last
