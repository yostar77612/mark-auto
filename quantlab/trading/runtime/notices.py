"""Give the notices their store and their state, and say when nobody keeps them any more (M12-B).

Nothing here holds the program. The one side that looks into it is ``notice_reader``, and it stays with the thread of the
server; what reaches this module are values. The tests prove that along the imports and along the objects.
"""

from time import monotonic
from typing import Protocol

from quantlab.trading.adapters.storage.notice_store import NoticeStore
from quantlab.trading.application.notice_center import NoticeCenter
from quantlab.trading.application.notice_contracts import NoticeBoard, NoticeQuery
from quantlab.trading.domain.validation import DomainError
from .sinopac_calendar import built_in_calendar

SILENT_SECONDS = 30.0  # without a finished look for so long nobody is watching
_WAITING = {
    'not_connected',
    'market_data_not_connected',  # no session yet
    'session_closed',  # after hours and holidays
    'daily_data_preparing',
    'daily_baseline_required',
    'account_daily_baseline_required',
}
STAGES = {
    'market poll': 'MARKET',
    'alert scan': 'ALERTS',
    'trading cycle': 'TRADING',
    'broker query': 'BROKER_QUERY',
    'journal heartbeat': 'HEARTBEAT',
    'daily backup': 'BACKUP',
    'request': 'REQUEST',
    'notice watch': 'NOTICES',
}


class LoopFaults:
    """What the background loops of the engine met. Each writes its own stage; the notice thread reads.

    They run twice a second and the notices look less often, so an exception is counted until it was seen.
    """

    def __init__(self) -> None:
        self.counts: dict[str, int] = dict.fromkeys(STAGES.values(), 0)
        self.failing: dict[str, bool] = {}  # no entry: nothing is known yet
        self.trading_since: float | None = None
        self.stalled = False  # a ledger found its lease expired: the computer slept or the engine stood still
        self.threads: tuple = ()  # (stage, thread) of the loops, once they run

    def begin_cycle(self) -> None:
        if self.trading_since is None:
            self.trading_since = monotonic()

    def failed(self, stage: str, error: Exception) -> None:
        name = STAGES.get(stage)
        if name is None:
            return
        if isinstance(error, DomainError) and (name == 'BROKER_QUERY' or name == 'TRADING' and error.code in _WAITING):
            self.passed(stage)
            return
        self.stalled = self.stalled or isinstance(error, DomainError) and error.code == 'ownership_conflict'
        self.failing[name] = True
        if name == 'TRADING' or not isinstance(error, DomainError):
            self.counts[name] += 1

    def passed(self, stage: str) -> None:
        if stage == 'trading cycle':
            self.trading_since = None
        self.failing[STAGES[stage]] = False

    def trading_interrupted(self) -> bool:
        since = self.trading_since
        return since is not None and monotonic() - since >= 10


class Reader(Protocol):
    def look(self, center: NoticeCenter) -> None: ...


class NoticeRuntime:
    def __init__(self, center: NoticeCenter):
        self.center = center
        self._since = monotonic()
        self._looked = False

    def turn(self, reader: Reader) -> None:
        """One look at the program, on the notice thread; whatever it raises is caught and logged by the loop there."""
        reader.look(self.center)
        self._since, self._looked = monotonic(), True

    def view(self, query: NoticeQuery) -> NoticeBoard:
        """Called on a request thread: it answers also when the notice thread is gone or hangs."""
        if monotonic() - self._since > SILENT_SECONDS:
            return self.center.board(query, 'STOPPED', 'notice_thread_stopped')
        return self.center.board(query, 'RECORDING' if self._looked else 'WAITING')

    def close(self) -> None:
        self.center.store.close()


def attach_notices(bundle) -> NoticeRuntime:
    bundle.loop_faults = LoopFaults()
    store = NoticeStore(bundle.launch.root / 'market' / 'notices.sqlite3')
    bundle.notices = NoticeRuntime(NoticeCenter(store, tuple(built_in_calendar().days)))
    return bundle.notices
