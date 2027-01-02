"""The rules of the notices on the desktop (M12-B), without Qt: their words, their order, when Windows is to be told
and when the engine counts as silent.

Nothing here can reach a broker: it only reads ``NoticeView`` values.
"""

from dataclasses import dataclass, replace
from datetime import datetime, timedelta
import logging
import re
from zoneinfo import ZoneInfo

from desktop_app.features.trading.shadow_panel import reason_text
from desktop_app.strings.catalog import ui_text
from quantlab.trading.application.notice_contracts import read_reduction
from quantlab.trading.application.notice_contracts import NoticeView
from quantlab.trading.domain.models import Environment

logger = logging.getLogger(__name__)
TAIPEI = ZoneInfo('Asia/Taipei')
URGENT, WARNING, INFO = 'URGENT', 'WARNING', 'INFO'
_RANK = {URGENT: 0, WARNING: 1, INFO: 2}
SILENT_SECONDS = 15.0
REPEAT_EVERY = timedelta(minutes=10)
MERGE_ABOVE = 3  # more than so many waiting for Windows are told as one
# Notices told this long before the desktop started still count as new: the engine starts a moment before the window.
START_GRACE = timedelta(seconds=15)
ENGINE_SILENT = 'ENGINE_SILENT'
NOTICES_STOPPED = 'NOTICES_STOPPED'  # the engine answers, and says that nobody keeps the notices
READS_REFUSED = 'READS_REFUSED'  # it answers, and refuses every read because the account or the connection keeps changing
HALTED_STATES = ('STOPPED', 'OFFLINE')
WATCHING_STATES = ('RECORDING', 'UNSAVED')  # WAITING decides nothing
_OWN = 'desktop:'  # the identities of what the desktop says itself
OWN_CODES = (ENGINE_SILENT, NOTICES_STOPPED, READS_REFUSED)
_OWN_WORDS = {NOTICES_STOPPED: 'notice.state.stopped', READS_REFUSED: 'noticeui.reads_refused'}

# Exact canonical lowercase key tables matching desktop_app/strings/m12_notices.py; domain codes stay unchanged.
_WHAT_KEYS = {
    'EXIT_UNSENT': 'notice.what.exit_unsent',
    'EXIT_REJECTED': 'notice.what.exit_rejected',
    'EXIT_UNKNOWN': 'notice.what.exit_unknown',
    'EXIT_OVERDUE': 'notice.what.exit_overdue',
    'ORDER_UNKNOWN': 'notice.what.order_unknown',
    'LEDGER_FAILED': 'notice.what.ledger_failed',
    'ENGINE_FAULT': 'notice.what.engine_fault',
    'ENGINE_STALLED': 'notice.what.engine_stalled',
    'ENGINE_RECOVERED': 'notice.what.engine_recovered',
    'BROKER_DISCONNECTED': 'notice.what.broker_disconnected',
    'RECONCILE_INTERRUPTED': 'notice.what.reconcile_interrupted',
    'MARKET_INTERRUPTED': 'notice.what.market_interrupted',
    'AUTOMATIC_PAUSED': 'notice.what.automatic_paused',
    'STRATEGY_DISABLED': 'notice.what.strategy_disabled',
    'STRATEGY_EVIDENCE_EXPIRED': 'notice.what.strategy_evidence_expired',
    'SHADOW_STOPPED': 'notice.what.shadow_stopped',
    'LEDGER_USAGE': 'notice.what.ledger_usage',
    'BACKUP_FAILED': 'notice.what.backup_failed',
    'BACKGROUND_FAULT': 'notice.what.background_fault',
    'SHADOW_ENTRY': 'notice.what.shadow_entry',
    'SHADOW_EXIT': 'notice.what.shadow_exit',
    'SIMULATED_ENTRY': 'notice.what.simulated_entry',
    'SIMULATED_EXIT': 'notice.what.simulated_exit',
    'SUMMARY_READY': 'notice.what.summary_ready',
    'SUMMARY_PARTIAL': 'notice.what.summary_partial',
    'UNOBSERVED_SESSIONS': 'notice.what.unobserved_sessions',
    'ENGINE_SILENT': 'notice.what.engine_silent',
    'QUOTE_INTERRUPTED': 'notice.what.quote_interrupted',
    'QUOTE_UNTRADED': 'notice.what.quote_untraded',
    'EXIT_UNFILLED': 'notice.what.exit_unfilled',
    'EXIT_PARTLY_FILLED': 'notice.what.exit_partly_filled',
    'EXIT_LEFT_OPEN': 'notice.what.exit_left_open',
    'POSITION_MISMATCH': 'notice.what.position_mismatch',
    'QUOTE_LIMIT_LOCKED': 'notice.what.quote_limit_locked',
    'POSITION_UNRECOGNIZED': 'notice.what.position_unrecognized',
}
_ACTION_KEYS = {
    'CLOSE_AT_BROKER': 'notice.action.close_at_broker',
    'CHECK_BROKER_ORDER': 'notice.action.check_broker_order',
    'RESTART_AND_RECONCILE': 'notice.action.restart_and_reconcile',
    'RECONNECT_BROKER': 'notice.action.reconnect_broker',
    'CHECK_BROKER_POSITION': 'notice.action.check_broker_position',
    'CHECK_CONNECTION': 'notice.action.check_connection',
    'PREPARE_AND_RESUME': 'notice.action.prepare_and_resume',
    'CHECK_STRATEGY': 'notice.action.check_strategy',
    'RERUN_RESEARCH': 'notice.action.rerun_research',
    'CHECK_LEDGER': 'notice.action.check_ledger',
    'CHECK_DISK': 'notice.action.check_disk',
    'RESTART_WHEN_FLAT': 'notice.action.restart_when_flat',
    'READ_SUMMARY': 'notice.action.read_summary',
    'NOTHING': 'notice.action.nothing',
    'WATCH_PRICE': 'notice.action.watch_price',
    'CHECK_EXIT_ORDER': 'notice.action.check_exit_order',
    'CHECK_REJECTED_EXIT': 'notice.action.check_rejected_exit',
    'WATCH_NEXT_SESSION': 'notice.action.watch_next_session',
}
_LEVEL_KEYS = {
    'URGENT': 'notice.level.urgent',
    'WARNING': 'notice.level.warning',
    'INFO': 'notice.level.info',
}
_POSITION_KEYS = {
    'YES': 'notice.position.yes',
    'NO': 'notice.position.no',
    'UNKNOWN': 'notice.position.unknown',
}
_STATE_KEYS = {
    'WAITING': 'notice.state.waiting',
    'RECORDING': 'notice.state.recording',
    'UNSAVED': 'notice.state.unsaved',
    'STOPPED': 'notice.state.stopped',
    'OFFLINE': 'notice.state.offline',
}
_REASON_KEYS = {
    'journal_failed': 'notice.reason.journal_failed',
    'notice_store_damaged': 'notice.reason.notice_store_damaged',
    'notice_thread_stopped': 'notice.reason.notice_thread_stopped',
}
_TASK_KEYS = {
    'MARKET': 'notice.task.market',
    'ALERTS': 'notice.task.alerts',
    'TRADING': 'notice.task.trading',
    'BROKER_QUERY': 'notice.task.broker_query',
    'HEARTBEAT': 'notice.task.heartbeat',
    'REQUEST': 'notice.task.request',
    'NOTICES': 'notice.task.notices',
}
_PREFIX_KEYS = {
    'notice.what.': _WHAT_KEYS,
    'notice.action.': _ACTION_KEYS,
    'notice.level.': _LEVEL_KEYS,
    'notice.position.': _POSITION_KEYS,
    'notice.state.': _STATE_KEYS,
    'notice.reason.': _REASON_KEYS,
    'notice.task.': _TASK_KEYS,
}

# The page that shows what an action is about (the row of the navigation); NOTHING has none. Opening it is all that happens.
ACTION_PAGES = {
    'CLOSE_AT_BROKER': 3,
    'CHECK_BROKER_ORDER': 3,
    'CHECK_BROKER_POSITION': 3,
    'CHECK_EXIT_ORDER': 3,
    'CHECK_REJECTED_EXIT': 3,
    'WATCH_NEXT_SESSION': 3,
    'WATCH_PRICE': 3,
    'RESTART_AND_RECONCILE': 3,
    'RESTART_WHEN_FLAT': 3,
    'RECONNECT_BROKER': 5,
    'CHECK_CONNECTION': 5,
    'CHECK_LEDGER': 5,
    'CHECK_DISK': 5,
    'PREPARE_AND_RESUME': 0,
    'CHECK_STRATEGY': 1,
    'RERUN_RESEARCH': 1,
    'READ_SUMMARY': 0,
}
_EXCHANGES = ('TWSE', 'TPEX', 'TAIFEX')


def words(prefix: str, code: str, unknown: str = 'noticeui.unknown_code') -> str:
    """The text of ``prefix.code``; a code this version does not know reads as unknown, never as normal."""
    table = _PREFIX_KEYS.get(prefix)
    key = table.get(code) if table is not None else prefix + code
    if key is None:
        logger.warning('notice code without words: %s%s', prefix, code)
        return ui_text(unknown)
    try:
        return ui_text(key)
    except KeyError:
        logger.warning('notice code without words: %s%s', prefix, code)
        return ui_text(unknown)


def _blocked_day(notice: NoticeView) -> str:
    if notice.code == 'EXIT_UNSENT':
        day = notice.subject.partition(' ')[2]
        if re.fullmatch(r'[0-9]{4}-[0-9]{2}-[0-9]{2}', day):
            return day
    return ''


def what_text(notice: NoticeView) -> str:
    if notice.code == 'LEDGER_USAGE' and notice.level == URGENT:
        return ui_text('notice.what.ledger_limit')
    if day := _blocked_day(notice):
        return ui_text('m4.blocked').format(day)
    if notice.code == 'POSITION_MISMATCH' and read_reduction(notice.subject):
        return ui_text('m13b.notice_what')
    if notice.code in _OWN_WORDS:
        return ui_text(_OWN_WORDS[notice.code])
    return words('notice.what.', notice.code)


def position_text(notice: NoticeView) -> str:
    return words('notice.position.', notice.position, 'notice.position.unknown')


def action_text(code: str) -> str:
    return words('notice.action.', code)


def _notice_action(notice: NoticeView) -> str:
    if _blocked_day(notice):
        return ui_text('m4.sale')
    if notice.code == 'POSITION_MISMATCH' and read_reduction(notice.subject):
        return ui_text('m13b.notice_action')
    return action_text(notice.action_code)


def level_text(level: str) -> str:
    return words('notice.level.', level, 'watch.unknown')


def moment(value: datetime) -> str:
    return value.astimezone(TAIPEI).strftime('%m/%d %H:%M')


def spans_text(spans: tuple[tuple[datetime, datetime], ...], shown: int = 4) -> str:
    """'12/24 08:45–09:10'; a long list says how much more there is."""
    texts = [f'{moment(start)}–{end.astimezone(TAIPEI):%H:%M}' for start, end in spans[-shown:]]
    if len(spans) > shown:
        texts.insert(0, ui_text('noticeui.more').format(len(spans) - shown))
    return ', '.join(texts)


def _instrument(token: str) -> str:
    exchange, separator, rest = token.partition(':')
    return rest.replace(':', ' ') if separator and exchange in _EXCHANGES else token


def subject_text(code: str, subject: str) -> str:
    if not subject:
        return ''
    if code == 'POSITION_MISMATCH' and (reduced := read_reduction(subject)):
        return _instrument(reduced[0])
    if code == 'BACKGROUND_FAULT':
        return words('notice.task.', subject)
    if code.startswith('SUMMARY_'):
        return subject.replace('-', '/')
    return ' '.join(_instrument(token) for token in subject.split(' '))


def reason_of(notice: NoticeView) -> str:
    """The sentence of the engine, the words of the shadow record for its codes, or unknown; '' when there is no reason."""
    if not notice.detail_code:
        return ''
    if notice.detail:
        return notice.detail
    return reason_text(notice.detail_code) if notice.code == 'SHADOW_STOPPED' else ui_text('shadow.unknown_reason')


def state_of(notice: NoticeView) -> str:
    if notice.unresolved:
        return ui_text('noticeui.unresolved')
    if notice.superseded:  # one of the desktop is only ever given up, never renamed
        return ui_text('noticeui.untracked' if notice.notice_id.startswith(_OWN) else 'noticeui.replaced')
    if notice.ended_at is None:
        return ui_text('noticeui.active')
    return ui_text('noticeui.once' if _is_event(notice) else 'noticeui.ended')


def _is_event(notice: NoticeView) -> bool:
    return notice.level == INFO


def _action_key(notice: NoticeView) -> str:
    if notice.unresolved:  # nobody saw it recover: still something to do, not advice of the past
        return 'noticeui.line_action_unresolved'
    return 'noticeui.line_action_then' if notice.ended_at is not None and not _is_event(notice) else 'noticeui.line_action'


def entry_text(notice: NoticeView, *, unwatched: str = '') -> str:
    """One entry of the list: what happened, the position, what to do, when. ``unwatched``: the words for why nobody looks at it."""
    lines = [
        ui_text('noticeui.head').format(level_text(notice.level), unwatched or state_of(notice)),
        ui_text('noticeui.line_what').format(what_text(notice)),
        ui_text('noticeui.line_position').format(position_text(notice)),
        ui_text(_action_key(notice)).format(_notice_action(notice)),
    ]
    if _is_event(notice):
        lines.append(ui_text('noticeui.line_at').format(moment(notice.started_at)))
    elif notice.unresolved and notice.ended_at is not None:
        lines.append(ui_text('noticeui.line_time_unresolved').format(moment(notice.started_at), moment(notice.ended_at)))
    else:
        if unwatched or notice.superseded and notice.notice_id.startswith(_OWN):
            end = ui_text('watch.unknown')
        else:
            end = ui_text('noticeui.not_ended') if notice.ended_at is None else moment(notice.ended_at)
        lines.append(ui_text('noticeui.line_time').format(moment(notice.started_at), end))
    subject = subject_text(notice.code, notice.subject)
    if subject:
        lines.append(ui_text('noticeui.line_subject').format(subject))
    reason = reason_of(notice)
    if reason:
        lines.append(ui_text('noticeui.line_reason').format(reason))
    return '\n'.join(lines)


def ordered(*groups: tuple[NoticeView, ...]) -> tuple[NoticeView, ...]:
    """What lasts first, the urgent ones before the others, then what is over; the newest first. A later group wins."""
    rows = {row.notice_id: row for group in groups for row in group}.values()
    newest = sorted(rows, key=lambda row: row.started_at, reverse=True)
    return tuple(sorted(newest, key=lambda row: (0, _RANK.get(row.level, 1)) if row.ended_at is None else (1, 0)))


def active_counts(notices: tuple[NoticeView, ...]) -> tuple[int, int]:
    """(urgent, warning) among those that last."""
    levels = [row.level for row in notices if row.ended_at is None]
    return levels.count(URGENT), levels.count(WARNING)


@dataclass(frozen=True)
class Toast:
    title: str
    body: str
    urgent: bool
    notice_id: str = ''
    recovered: bool = False


def _toast(notice: NoticeView, recovered: bool) -> Toast:
    """Three short sentences from fixed texts only: no subject and no detail ever leaves the program."""
    if recovered:
        lines = [ui_text('notice.recovered').format(what_text(notice))]
        if notice.notice_id.startswith(_OWN):
            lines.append(ui_text('noticeui.silent_over'))
        return Toast(ui_text('noticeui.toast_title').format(ui_text('noticeui.ended')), '\n'.join(lines), False, notice.notice_id, True)
    what = what_text(notice)
    if notice.level == URGENT and notice.code == 'BACKGROUND_FAULT' and notice.subject == 'TRADING':
        what = ' '.join((ui_text('notice.task.trading'), what))
    lines = (what, position_text(notice), _notice_action(notice))
    return Toast(ui_text('noticeui.toast_title').format(level_text(notice.level)), '\n'.join(lines), notice.level == URGENT, notice.notice_id)


class ToastRules:
    """What Windows is to be told: urgent and warning ones, each telling once, and once that it is over.

    Whatever was told before the desktop started is remembered without telling it again.
    """

    def __init__(self, started: datetime):
        self._since = started - START_GRACE
        self._told: set[tuple[str, datetime]] = set()
        self._over: set[str] = set()

    def take(self, notices: tuple[NoticeView, ...]) -> tuple[Toast, ...]:
        due = []
        for notice in notices:
            if notice.level == INFO or notice.superseded or notice.unresolved:
                continue
            recovered = notice.ended_at is not None
            if recovered:
                if notice.notice_id in self._over:
                    continue
                self._over.add(notice.notice_id)
                at = notice.ended_at
            else:
                key = (notice.notice_id, notice.notified_at)
                if key in self._told:
                    continue
                self._told.add(key)
                at = notice.notified_at
            if at >= self._since:
                due.append((recovered, _RANK.get(notice.level, 1), notice.started_at, _toast(notice, recovered)))
        return tuple(row[-1] for row in sorted(due, key=lambda row: row[:3]))


class ToastQueue:
    """What Windows is still to be told, once for each notice. It shows one at a time, so many at once become one:
    the newest of the most pressing in full and the number of the others. All of them stay in the list of the program."""

    def __init__(self) -> None:
        self._waiting: dict[str, Toast] = {}

    def __len__(self) -> int:
        return len(self._waiting)

    def clear(self) -> None:
        self._waiting.clear()

    def update(self, notices: tuple[NoticeView, ...], toasts: tuple[Toast, ...]) -> None:
        for notice in notices:  # what is over is no longer told as going on
            waiting = self._waiting.get(notice.notice_id)
            if waiting is not None and not waiting.recovered and notice.ended_at is not None and not notice.unresolved:
                del self._waiting[notice.notice_id]
        self._waiting.update((toast.notice_id, toast) for toast in toasts)

    def take(self) -> Toast:
        waiting = list(self._waiting.values())
        if len(waiting) <= MERGE_ABOVE:
            toast = next((row for row in waiting if row.urgent), waiting[0])
            del self._waiting[toast.notice_id]
            return toast
        self.clear()
        chief = max(enumerate(waiting), key=lambda row: (row[1].urgent, not row[1].recovered, row[0]))[1]
        others = [row for row in waiting if row is not chief]
        urgent, recovered = sum(row.urgent for row in others), sum(row.recovered for row in others)
        lines = [chief.body, ui_text('noticeui.toast_more').format(urgent, len(others) - urgent - recovered, recovered)]
        if any(row.recovered and row.notice_id.startswith(_OWN) for row in others):
            lines.append(ui_text('noticeui.silent_over'))
        return replace(chief, body='\n'.join(lines))


def _only_account(state) -> bool:
    """Whether the state on screen names one account alone for this engine."""
    account = state.account_ref
    if not account or {row.account_ref for row in state.accounts} != {account}:
        return False
    if state.contexts:
        option = next((item for item in state.contexts if item.context_id == state.context_id), None)
        if option is None or set(option.account_refs) != {account}:
            return False
    connection = state.sinopac_connection.accounts
    if state.environment is not Environment.LOCAL and not connection:
        return False
    return not connection or {row.alias for row in connection} == {account}


def position_of(state, reachable: bool, *, same_engine: bool = False) -> str:
    """Whether a position is at stake, from the state on screen: YES, NO, or UNKNOWN.

    YES or NO only when the account on screen belongs to the answering engine; NO also requires its sole account to be verified flat.
    """
    if not reachable or not same_engine:
        return 'UNKNOWN'
    if any(lot.quantity for lot in state.positions):
        return 'YES'
    if not _only_account(state):
        return 'UNKNOWN'
    broker = state.environment is not Environment.LOCAL  # the local engine has no broker book to reconcile
    doubtful = not state.financial_facts_verified or state.reconciliation or broker and not state.reconciliation_verified
    return 'UNKNOWN' if doubtful or any(row.state == 'UNKNOWN' for row in state.orders) else 'NO'


class OwnNotice:
    """A notice the desktop makes itself: the one that lasts, and those that are over."""

    def __init__(self) -> None:
        self.notice: NoticeView | None = None
        self.over: list[NoticeView] = []

    def _end(self, wall: datetime, *, superseded: bool) -> None:
        if self.notice is not None:
            self.over.append(replace(self.notice, ended_at=wall, superseded=superseded))
            self.notice = None

    def release(self) -> NoticeView | None:
        """Hand over what lasts, without ending it: the owner looks at another engine."""
        notice, self.notice = self.notice, None
        return notice

    def resume(self, notice: NoticeView | None) -> None:
        self.notice = notice

    def repeat(self, wall: datetime) -> None:
        """An urgent one that lasts is told again every ten minutes, as the engine does with its own."""
        if self.notice is not None and self.notice.level == URGENT and wall - self.notice.notified_at >= REPEAT_EVERY:
            self.notice = replace(self.notice, notified_at=wall)

    def notices(self) -> tuple[NoticeView, ...]:
        return (*self.over, *((self.notice,) if self.notice is not None else ()))


class EngineWatch(OwnNotice):
    """The notice the desktop makes itself when the engine does not answer for ``SILENT_SECONDS``, or refuses every read so long.

    Times of waiting are monotonic seconds; the notice carries the clock of the computer.
    """

    def __init__(self) -> None:
        super().__init__()
        self._since: float | None = None  # when the first request left of those not answered yet
        self._on_the_way = False  # a request has left and is not answered
        self._failures = 0
        self._unread = False  # a request failed: only the notices themselves, once read, make up for that
        self._refused: tuple[float, float] | None = None  # the first and the last refusal of an unbroken row

    @property
    def waiting(self) -> bool:
        return self._on_the_way

    def asked(self, now: float) -> None:
        self._on_the_way = True
        if self._since is None:
            self._since = now

    def failed(self) -> None:
        self._on_the_way = False
        self._failures += 1
        self._unread = True

    def release(self) -> NoticeView | None:
        self.pause()
        self._unread = False
        return super().release()

    def _heard(self) -> None:
        self._since, self._on_the_way = None, False
        self._failures = 0

    def pause(self) -> None:
        """A change the owner asked for is under way (another account, closing the engine): waiting means nothing."""
        self._heard()
        self._refused = None

    def answered(self, wall: datetime) -> None:
        """The notices themselves were read."""
        self.pause()
        self._unread = False
        self._end(wall, superseded=False)

    def alive(self, wall: datetime) -> None:
        """It answered something else: not silent, and the notices are as unread as before."""
        if self._unread:  # the time since they were last read goes on
            self._on_the_way = False
            return
        self._heard()
        if self.notice is not None and self.notice.code == ENGINE_SILENT:
            self._end(wall, superseded=False)

    def refused(self, now: float, wall: datetime, *, notices: bool = True) -> None:
        """``state_conflict``: an answer, but not the notices. Now and then it is ordinary; without end nobody watches."""
        if self._unread and not notices:
            self._on_the_way = False
            return
        self._unread = False
        self._heard()
        first, last = self._refused or (now, now)
        if now - last > SILENT_SECONDS:  # nothing was asked in between: the computer slept
            first = now
        self._refused = first, now
        if self.notice is None and now - first > SILENT_SECONDS:
            self._begin(READS_REFUSED, 'CHECK_BROKER_POSITION', wall - timedelta(seconds=now - first), wall)

    def closed(self, wall: datetime) -> None:
        """The owner closed the engine: what was said about its silence is over, and nothing recovered."""
        self.pause()
        self._end(wall, superseded=True)

    def still_silent(self, now: float) -> bool:
        """Whether a resumed silence notice has again gone unanswered for ``SILENT_SECONDS``."""
        return self.notice is not None and self._since is not None and now - self._since >= SILENT_SECONDS

    def check(self, now: float, wall: datetime) -> None:
        if self.notice is not None:
            self.repeat(wall)
            return
        waited = 0.0 if self._since is None else now - self._since
        # A single failure long ago is not enough: the computer may just have slept before the next request left.
        if waited >= SILENT_SECONDS and (self._on_the_way or self._failures >= 2):
            self._begin(ENGINE_SILENT, 'RESTART_AND_RECONCILE', wall - timedelta(seconds=waited), wall)

    def _begin(self, code: str, action: str, started: datetime, wall: datetime) -> None:
        self.notice = NoticeView(f'{_OWN}{code}:{started.isoformat()}', URGENT, code, started, wall, position='UNKNOWN', action_code=action)


class HaltWatch(OwnNotice):
    """The notice that nobody watches any more, while the engine says so. Urgent unless surely nothing is held."""

    def check(self, state: str, code: str, position: str, wall: datetime) -> None:
        if state in WATCHING_STATES:
            self._end(wall, superseded=False)
        if state not in HALTED_STATES:
            return
        level = WARNING if position == 'NO' else URGENT
        action = 'RESTART_WHEN_FLAT' if level == WARNING else 'RESTART_AND_RECONCILE'
        reason = words('notice.reason.', code, 'shadow.unknown_reason') if code else words('notice.state.', state)
        if self.notice is None:
            identity = f'{_OWN}{NOTICES_STOPPED}:{wall.isoformat()}'
            self.notice = NoticeView(identity, level, NOTICES_STOPPED, wall, wall, None, position, action, '', code or state, reason)
        elif level == URGENT and self.notice.level != URGENT:  # something is at stake now: told again
            self.notice = replace(self.notice, level=URGENT, position=position, action_code=action, notified_at=wall)
        elif self.notice.level == URGENT and self.notice.position == 'UNKNOWN' and position == 'YES':
            self.notice = replace(self.notice, position=position)

    def closed(self, wall: datetime) -> None:
        self._end(wall, superseded=True)
