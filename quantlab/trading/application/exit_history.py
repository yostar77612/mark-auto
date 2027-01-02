"""Runtime indexes built solely from durable journal event kinds."""

from datetime import datetime

from quantlab.trading.ports.storage import Journal, StoredEvent

EXIT_CANCEL_PREFIX = 'exit_cancel_pending:'
FORCED_EXIT_RECEIPT_PREFIX = 'submission_receipt:forced_exit:'


def exit_cancel_kind(order_id: str, when: datetime) -> str:
    return f'{EXIT_CANCEL_PREFIX}{order_id}:{when.isoformat()}'


def forced_exit_receipt_kind(order_id: str, broker_ref: str) -> str:
    return f'{FORCED_EXIT_RECEIPT_PREFIX}{order_id}:{broker_ref}'


class ExitHistory:
    def __init__(self) -> None:
        self.cancels: dict[str, tuple[int, datetime]] = {}
        self._pending_cancel: tuple[str, tuple[int, datetime] | None] | None = None
        self.unknown: set[str] = set()
        self.numbered: dict[str, str] = {}

    def record(self, kind: str) -> None:
        # The single writer records a failed send immediately after cancel_pending.
        pending, self._pending_cancel = self._pending_cancel, None
        if kind == 'cancel_not_sent' and pending:
            order_id, previous = pending
            if previous is None:
                del self.cancels[order_id]
            else:
                self.cancels[order_id] = previous
        elif kind == 'automatic_reconciled':
            self.unknown.clear()
        elif kind.startswith('unknown_orders:'):
            self.unknown.update(kind.split(':')[2:])
        elif kind.startswith(EXIT_CANCEL_PREFIX):
            order_id, sep, stamp = kind[len(EXIT_CANCEL_PREFIX) :].partition(':')
            if not order_id or not sep:
                return
            try:
                when = datetime.fromisoformat(stamp)
            except ValueError:
                return
            if when.utcoffset() is None:
                return
            previous = self.cancels.get(order_id)
            self._pending_cancel = order_id, previous
            count, latest = previous or (0, when)
            self.cancels[order_id] = (count + 1, max(latest, when))
        elif kind.startswith(FORCED_EXIT_RECEIPT_PREFIX):
            order_id, sep, broker_ref = kind[len(FORCED_EXIT_RECEIPT_PREFIX) :].partition(':')
            if order_id and sep and broker_ref:
                self.numbered[order_id] = broker_ref

    def restore(self, journal: Journal) -> tuple[StoredEvent, ...]:
        """Index event kinds in one verified pass and return endpoints for snapshot restore."""
        # Ledger._verified proves the full sequence and hash chain while streaming. Other Journal
        # implementations may expose only replay (or a single seed snapshot in tests).
        read = getattr(journal, '_verified', None) or getattr(journal, 'replay', journal.replay_ends)
        first = last = None
        for event in read():
            self.record(event.kind)
            if first is None:
                first = event
            else:
                last = event
        return () if first is None else (first,) if last is None else (first, last)
