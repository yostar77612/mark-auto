"""Execution quotes on a separate consumer of the existing broker-simulation login.

Only the query worker mutates subscriptions or checks the initial snapshot. SDK
callbacks only enter QuoteJoin. The engine reads immutable published leases;
neither the callback nor the reader waits on native subscription/query I/O.
"""

from dataclasses import dataclass, field
from datetime import datetime
import logging
from math import isfinite
from time import monotonic
from typing import Callable

from quantlab.trading.domain.models import Market, Quote
from quantlab.trading.domain.validation import DomainError
from . import market_data
from .quote_join import QuoteJoin
from .sdk import sdk_text, sdk_value
from .sdk_facade import _contract_identity
from .shared_session import ExecutionQuoteView, _TOTAL_LIMIT
from .tick_stream import MAX_CLOCK_BEHIND


logger = logging.getLogger(__name__)
_TOPICS = ('tick', 'bid_ask')
Result = Quote | DomainError | None


@dataclass(eq=False)
class _PairLease:
    contract: object
    topics: set[str] = field(default_factory=set)


def unavailable() -> DomainError:
    return DomainError('market_data_not_connected', 'execution quote stream unavailable')


class ExecutionStream:
    def __init__(self, context: market_data.MarketDataContext, view: ExecutionQuoteView, down: Callable[..., None]):
        self.context, self.view, self.down = context, view, down
        self.join = QuoteJoin(context.clock, context.bindings, context.session_resolver)
        self.closed = False
        self._registered = False
        self._leases: dict[str, _PairLease] = {}  # slow worker only, includes partial acquisitions
        self._published: dict[str, _PairLease] = {}  # replace the mapping; never mutate in place
        self._failures: dict[str, DomainError] = {}
        self._claimed: set[str] = set()
        self._bootstrap_errors: dict[_PairLease, DomainError] = {}  # a snapshot never establishes a trade

    def invalidate(self) -> None:
        """Session-down callback: fence existing and in-flight results without native calls."""
        self.closed = True
        self.join.reset()

    def _alive(self) -> bool:
        return not self.closed and self.context.connected and self.view.attached

    def _start(self) -> None:
        if not self._alive():
            raise unavailable()
        if not self._registered:
            self.view.set_session_down_callback(self.down)
            for kind in ('tick_stk', 'tick_fop', 'bidask_stk', 'bidask_fop'):
                getattr(self.view, 'set_on_' + kind + '_v1_callback')(self.join.receiver(kind))
            self._registered = True

    def _acquire(self, key: str) -> None:
        if not self._alive():
            raise unavailable()
        lease = self._leases.get(key)
        if lease is None:
            spec = self.context.resolve(key)
            contract = self.context.client.contracts.get(self.context.bindings[key].sdk_code)
            if sdk_text(sdk_value(contract, 'security_type')) != ('STK' if spec.market is Market.STOCK else 'FUT'):
                raise DomainError('instrument_unresolved', 'quote contract family mismatch')
            lease = self._leases[key] = _PairLease(contract)
        # Neither a stale pre-subscription watch event nor data delivered while
        # the pair was unconfirmed can supply one half of the newly accepted pair.
        self.join.discard(key)
        proved_initial = self.view.claim_initial_quote_pair(lease.contract)
        for topic in _TOPICS:
            if topic not in lease.topics:
                self.view.subscribe(lease.contract, quote_type=topic, version='v1')
                lease.topics.add(topic)
        if not self._alive():
            raise unavailable()
        # Confirmation is the generation boundary. The shared native
        # dispatcher may deliver pre-ACK data to the current Python callback.
        # Fence both the exchange timestamp and the old in-flight join slot
        # before making a pair visible to the reader.
        strict = not proved_initial or self.view.has_retired_quote(lease.contract)
        floor = self.context.clock.now()
        if strict:
            floor += MAX_CLOCK_BEHIND
        self.join.confirm(key, floor, strict=strict)
        # Reacquisition after an unconfirmed release may reuse the controller's
        # lease record. Each confirmed publication must nevertheless have a new
        # identity, fencing readers already holding the old publication.
        confirmed = self._leases[key] = _PairLease(lease.contract, set(lease.topics))
        self._published = {**self._published, key: confirmed}

    def _drop(self, key: str) -> None:
        lease = self._leases[key]
        self._published = {k: v for k, v in self._published.items() if k != key}
        self.join.discard(key)
        if lease in self._bootstrap_errors:
            self._bootstrap_errors = {k: v for k, v in self._bootstrap_errors.items() if k is not lease}
        # An unconfirmed native acquisition/release stays charged centrally.
        # Explicitly ask for cleanup of both topics, even after a partial failure.
        for topic in _TOPICS:
            # Losing the release ACK does not preserve proof of ownership:
            # physical unsubscription may already have happened. Acquiring
            # again must call the shared uncertainty-aware lease manager.
            lease.topics.discard(topic)
            self.view.unsubscribe(lease.contract, quote_type=topic, version='v1')
        del self._leases[key]

    def sync(self, ordered: tuple[str, ...], protected: frozenset[str]) -> dict[str, DomainError]:
        self._start()
        self.view.flush_callback_errors()
        errors = self.join.drain_errors()
        if errors:
            logger.warning('Execution quote callbacks: %s', errors)
        wanted = tuple(dict.fromkeys((*sorted(protected.difference(ordered)), *(k for k in ordered if k in protected), *ordered)))
        priority = {key: i for i, key in enumerate(wanted)}
        failures: dict[str, DomainError] = {}
        throttled = False
        for key in wanted:
            if key in self._published:
                continue
            try:
                if throttled:
                    raise DomainError('rate_limited')
                # Keep room for add-before-remove rollover. At the watermark a
                # higher priority pair may borrow those two slots, then retire
                # the lowest unprotected holder. Never evict on refusal.
                victim = None
                if self.view.subscription_count >= _TOTAL_LIMIT - len(_TOPICS):
                    lower = (k for k in self._leases if k not in protected and priority.get(k, len(wanted)) > priority[key])
                    victim = max(lower, key=lambda k: priority.get(k, len(wanted)), default=None)
                    if victim is None and key not in protected:
                        raise DomainError('subscription_limit_reached')
                self._acquire(key)
                if victim is not None:
                    self._retire(victim, failures)
            except DomainError as exc:
                failures[key] = exc
                if exc.code == 'rate_limited':
                    throttled = True
            except Exception:
                failures[key] = unavailable()
        # Retain the old set during a failed rollover; do not tear it down first.
        if not failures:
            for key in self._leases.keys() - priority.keys():
                self._retire(key, failures)
        if not self._alive():
            failures.update(dict.fromkeys(wanted, unavailable()))
        self._failures = failures
        return dict(failures)

    def _retire(self, key: str, failures: dict[str, DomainError]) -> None:
        try:
            self._drop(key)
        except Exception:
            failures[key] = DomainError('market_data_not_connected', 'quote release unconfirmed')

    def latest(self, ordered: tuple[str, ...]) -> dict[str, Result]:
        if not self._alive():
            return dict.fromkeys(ordered, unavailable())
        result = {}
        published, errors = self._published, self._bootstrap_errors
        for key in ordered:
            lease = published.get(key)
            if lease is None:
                result[key] = self._failures.get(key) or unavailable()
                continue
            quote = self.join.latest(key)
            if quote is None and not self.join.seen(key):
                quote = errors.get(lease)
                if quote is not None and self.join.seen(key):
                    quote = self.join.latest(key)  # a push superseded the diagnostic during the read
            result[key] = quote
        if not self._alive():
            return dict.fromkeys(ordered, unavailable())
        current = self._published
        if current is not published:
            for key in result:
                if current.get(key) is not published.get(key):
                    result[key] = unavailable()
        return result

    def drain_older_trades(self, ordered: tuple[str, ...]) -> dict[str, datetime]:
        """Off-callback diagnostic evidence, unrelated to pricing or refusal state."""
        if not self._alive():
            return {}
        published = self._published
        evidence = self.join.drain_older_trades(tuple(key for key in ordered if key in published))
        if not self._alive():
            return {}
        current = self._published
        return {key: source_at for key, source_at in evidence.items() if key in published and current.get(key) is published[key]}

    def book_activity(self, ordered: tuple[str, ...]) -> dict[str, datetime]:
        """Notice-only receipt evidence, never a usable execution price.

        No bootstrap result can stand for a book callback. The notice reader
        interprets the receipt age independently of Quote freshness.
        """
        if not self._alive():
            return {}
        published = self._published
        result = {}
        for key in ordered:
            if key not in published:
                continue
            received = self.join.notice_book_received(key)
            if received is not None:
                result[key] = received
        if not self._alive():
            return {}
        current = self._published
        return {key: received for key, received in result.items() if current.get(key) is published.get(key)}

    def bootstrap(self, ordered: tuple[str, ...], deadline: float | None) -> dict[str, Result]:
        now = monotonic()
        if deadline is not None and not isfinite(deadline):
            return {}
        end = now + 8 if deadline is None else min(deadline, now + 8)
        if now >= end or not self._alive():
            return {}
        pending = {}
        for key in ordered:
            lease = self._published.get(key)
            if lease is not None and key not in self._claimed:
                self._claimed.add(key)
                code, market, exchange = _contract_identity(lease.contract)
                if self.view.claim_bootstrap(f'{market}/{exchange}/{code}') and not self.join.seen(key):
                    pending[key] = lease
        if not pending or monotonic() >= end or not self._alive():
            return {}
        try:
            # A native RPC confirms a snapshot was obtained, not the time of its last regular execution.
            # Preserve its diagnostics and allowance without supplying either stream half or a pricing floor.
            rows = market_data.latest_many(self.context, tuple(pending), warn_empty=True, diagnostic_only=True)
        except DomainError as exc:
            rows = dict.fromkeys(pending, exc)
        except Exception:
            rows = dict.fromkeys(pending, unavailable())
        errors = dict(self._bootstrap_errors)
        for key, lease in pending.items():
            result = rows.get(key)
            if isinstance(result, DomainError) and self._published.get(key) is lease and not self.join.seen(key):
                errors[lease] = result
        # One publication, never a slow partial batch. A late/failed attempt
        # has spent its allowance, and a subsequent pump cannot resurrect it.
        if self._alive() and monotonic() < end:
            self._bootstrap_errors = errors
        return self.latest(tuple(pending))
