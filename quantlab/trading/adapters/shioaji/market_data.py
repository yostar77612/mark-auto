"""Bounded history, reference-counted subscriptions and explicit session mapping."""

from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Protocol

from quantlab.trading.domain.models import InstrumentSpec, Quote
from quantlab.trading.domain.ticks import Tick
from quantlab.trading.domain.validation import DomainError, aware
from quantlab.trading.ports.contracts import DataBatch, SubscriptionReceipt
from quantlab.trading.ports.interfaces import Clock
from .mapping import history_from_sdk
from .sdk import InstrumentBinding, SDKClient, TradeDateResolver, query_error, sdk_decimal, sdk_time, sdk_value
from .tick_stream import MAX_CLOCK_BEHIND, ShioajiTickStream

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

    def resolve(self, instrument_id: str) -> InstrumentSpec: ...


def history(context: MarketDataContext, instrument_id: str, start: datetime, end: datetime) -> DataBatch:
    aware(start)
    aware(end)
    if not context.connected or end <= start or end - start > timedelta(days=30):
        raise DomainError('validation_failed', 'connected history range must be within 30 days')
    context.resolve(instrument_id)
    try:
        raw = context.client.kbars(
            contract=context.client.contracts.get(context.bindings[instrument_id].sdk_code), start=start.date().isoformat(), end=end.date().isoformat()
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


def latest(context: MarketDataContext, instrument_id: str) -> Quote | None:
    if not context.connected:
        raise DomainError('capability_missing', 'disconnected quote')
    context.resolve(instrument_id)
    try:
        rows = context.client.snapshots([context.client.contracts.get(context.bindings[instrument_id].sdk_code)])
    except Exception as exc:
        raise query_error(exc, 'quote query failed') from None
    if not rows:
        return None
    if len(rows) != 1:
        raise DomainError('reconciliation_required', 'quote count')
    raw = rows[0]
    source_at = sdk_time(sdk_value(raw, 'ts'))
    if context.session_resolver is None:
        raise DomainError('calendar_missing', 'explicit trade-date/session mapping required')
    trade_date, session = context.session_resolver.session_at(instrument_id, source_at)
    now = context.clock.now()
    waited = context.waiting_quotes.pop(instrument_id, None)
    # A snapshot ahead of the clock says that the clock is behind, see MAX_CLOCK_BEHIND. It waits for a later round.
    ahead = timedelta(0) < source_at - now <= MAX_CLOCK_BEHIND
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


ONE_SIDED = 'quote without a bid or without an ask'  # a contract locked at its limit: nobody buys, or nobody sells


def _prices(raw: object) -> tuple[Decimal, Decimal, Decimal]:
    bid = sdk_decimal(sdk_value(raw, 'buy_price'), 'bid')
    ask = sdk_decimal(sdk_value(raw, 'sell_price'), 'ask')
    last = sdk_decimal(sdk_value(raw, 'close'), 'last')
    if last > 0 and min(bid, ask) == 0 < max(bid, ask):
        raise DomainError('validation_failed', ONE_SIDED)  # the quote would refuse it with the same code; this says why
    return bid, ask, last
