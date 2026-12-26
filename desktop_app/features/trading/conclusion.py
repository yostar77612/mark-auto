"""The overview's one-sentence answer and the to-do list behind it (UX-2 section 3); no Qt.

Only facts the engine reports are read, and the answer says that trading is possible only when each of them proves
itself normal. Anything stale, unknown, unchecked or new to this version becomes an item.
"""

from dataclasses import dataclass
from datetime import datetime
import logging
from zoneinfo import ZoneInfo

from desktop_app.features.trading.labels import STATE_KEYS
from desktop_app.features.trading.market_judgement import MarketJudgement, judge_market
from desktop_app.features.trading.reconciliation_rows import reconciliation_cells
from desktop_app.strings.catalog import ui_text
from quantlab.trading.domain.models import Environment

logger = logging.getLogger(__name__)

_ENGINE_STATES = ('RUNNING', 'STOPPED', 'WAITING_RECONCILIATION', 'CLOSED', 'CONNECTING', 'DISCONNECTED', 'CONNECTED')
_CONNECTION_KEYS = {
    'CONNECTED': 'dashboard.status.connected',
    'DISCONNECTED': 'dashboard.status.disconnected',
    'CONNECTING': 'dashboard.status.connecting',
    'DISCONNECTING': 'ux2.connection.disconnecting',
    'UNKNOWN': 'ux2.unknown_state',
}
_AUTOMATIC_KEYS = {'PAUSED_WAITING_RESUME': 'u4.paused', 'WAITING_SESSION': 'u4.waiting_session', 'RUNNING': 'u4.running'}
_SHORT_AUTOMATIC_KEYS = {'PAUSED_WAITING_RESUME': 'ux2.short.paused', 'WAITING_SESSION': 'ux2.short.waiting', 'RUNNING': 'ux2.short.running'}
_CHECK_KEYS = {
    'connection': 'u4.check_connection',
    'account': 'u4.check_account',
    'permission': 'u4.check_permission',
    'ca': 'u4.check_ca',
    'market': 'u4.check_market',
    'service': 'u4.check_service',
    'reconciliation': 'u4.check_reconciliation',
}
ENGINE_FAULT = 'engine_fault'  # derived by the engine in every environment
_URGENT_ISSUES = ('journal_failed', 'exit_unavailable')
_UNKNOWN_RESULTS = ('outcome_unknown', 'order_result_unknown', 'entry_cancel_unknown')  # one fact, listed once
_UNSENT_EXIT_PHASES = ('EXPIRED', 'INVALIDATED', 'KNOWN_NO_ORDER')
_SESSION_CHECKS = ('market', 'service')  # they cannot pass while the market is closed
_MONITOR_IMPACT = {
    'ENGINE_SILENT': 'notice.what.engine_silent',
    'NOTICES_STOPPED': 'notice.state.stopped',
    'READS_REFUSED': 'noticeui.reads_refused',
}
_MONITOR_NEXT = {
    'RESTART_AND_RECONCILE': 'notice.action.restart_and_reconcile',
    'RESTART_WHEN_FLAT': 'notice.action.restart_when_flat',
    'CHECK_BROKER_POSITION': 'notice.action.check_broker_position',
}
_logged: set[tuple[str, str]] = set()  # the screen is redrawn every second; each unknown code is logged once


@dataclass(frozen=True)
class PendingItem:
    impact: str
    next_step: str = ''

    @property
    def text(self) -> str:
        return self.impact + '\n' + ui_text('ux2.next_step').format(self.next_step) if self.next_step else self.impact


@dataclass(frozen=True)
class Conclusion:
    kind: str  # 'emergency', 'pending', 'paused', 'closed' or 'ready', the first that holds
    text: str
    action: str = ''  # '', 'positions', 'pending' or 'prepare'
    items: tuple[PendingItem, ...] = ()
    prepare: bool = False  # the preparation of the day applies: the broker-simulation engine is paused


def state_text(code: str) -> str:
    """A state code in Chinese; a code this version does not know reads as unknown and is logged."""
    if code in STATE_KEYS:
        return ui_text(STATE_KEYS[code])
    return _unknown(code)


def engine_text(code: str) -> str:
    if code not in _ENGINE_STATES:
        return _unknown(code, 'engine')
    return ui_text('dashboard.status.connected') if code == 'CONNECTED' else state_text(code)


def engine_status(state) -> str:
    """The state of the engine. STOPPED otherwise means that new entries are stopped and exits go on; after a fault nothing does."""
    return ui_text('prepare.fault_engine') if faulted(state.automatic) else engine_text(state.engine_state)


def faulted(automatic) -> bool:
    return ENGINE_FAULT in automatic.reasons


def shown_reasons(automatic) -> tuple[str, ...]:
    """The next steps of older reasons speak of exits and resumes that no longer happen after a fault."""
    return (ENGINE_FAULT,) if faulted(automatic) else automatic.reasons


def automatic_text(code: str) -> str:
    return ui_text(_AUTOMATIC_KEYS[code]) if code in _AUTOMATIC_KEYS else _unknown(code, 'automatic')


def short_automatic_text(code: str) -> str:
    """For a bar without room for the whole status; a code this version does not know is still unknown."""
    return ui_text(_SHORT_AUTOMATIC_KEYS[code]) if code in _SHORT_AUTOMATIC_KEYS else automatic_text(code)


def automatic_status(automatic) -> tuple[str, str]:
    """(text, short text). The state after a fault is a pause too, but one that no resume can end."""
    if faulted(automatic):
        return ui_text('prepare.fault_status'), ui_text('prepare.fault_short')
    return automatic_text(automatic.state), short_automatic_text(automatic.state)


def connection_text(code: str) -> str:
    return ui_text(_CONNECTION_KEYS[code]) if code in _CONNECTION_KEYS else _unknown(code, 'connection')


def _unknown(code: str, kind: str = 'state') -> str:
    if (kind, code) not in _logged:
        _logged.add((kind, code))
        logger.warning('Unknown %s code %r shown as unknown', kind, code)
    return ui_text('ux2.unknown_state')


def connection_badge(state, reachable: bool) -> tuple[str, str]:
    """(text, tone) of the connection badge."""
    if not reachable:
        return ui_text('ux2.connection.unreachable'), 'danger'
    if state.environment is Environment.LOCAL:
        return ui_text('ux2.connection.local'), 'neutral'
    tones = {'CONNECTED': 'success', 'CONNECTING': 'warning', 'DISCONNECTING': 'warning'}
    phase = state.sinopac_connection.phase
    if phase != 'CONNECTED':
        return connection_text(phase), tones.get(phase, 'danger')
    market = state.market_connection
    if market != 'CONNECTED':
        return ui_text('ux2.connection.market').format(connection_text(market)), tones.get(market, 'danger')
    return connection_text(phase), 'success'


def next_action_text(state) -> str:
    """The next saved daily signal, or else the next intraday evaluation."""
    moment = None
    if state.environment is Environment.BROKER_SIMULATION:  # the automatic state of another environment is stale
        moment = state.automatic.next_session_at
        if moment is None and state.automatic.evaluations:
            moment = max(state.automatic.evaluations, key=lambda row: row.evaluated_at).next_evaluation_at
    return _moment_text(moment)


def _moment_text(moment) -> str:
    return moment.astimezone(ZoneInfo('Asia/Taipei')).strftime('%m/%d %H:%M') if moment is not None else ui_text('watch.unknown')


def conclude(state, *, reachable: bool, preflight, texts, now: datetime, previewing: bool = False, notices: tuple = ()) -> Conclusion:
    """`preflight` is today's checklist from the engine (recorded, or a current preview when `previewing`), None when
    there is none. `texts` maps an engine code to its (explanation, next step). `now` tells the session of each
    instrument that trades, and a next session that lies ahead from one that has passed.
    """
    if faulted(state.automatic):
        return _faulted(state, reachable, texts, now)
    broker = state.environment is Environment.BROKER_SIMULATION  # the automatic state of another environment is stale
    paused = broker and state.automatic.state == 'PAUSED_WAITING_RESUME'
    waiting = broker and state.automatic.state == 'WAITING_SESSION'
    next_session = state.automatic.next_session_at if broker else None
    ahead = next_session if next_session is not None and next_session > now else None
    market = judge_market(state, now, waiting and ahead is not None)
    closed = market.closed

    urgent = _urgent_items(state, texts)
    items = (
        _engine_items(state, reachable, texts)
        + _notice_items(notices)
        + _result_items(state, texts)
        + _blocking_items(state, texts, paused=paused, waiting=waiting and not closed)
        + _market_items(state, texts, market)
        + _checklist_items(state, preflight, texts, closed=closed, previewing=previewing)
    )
    pause = (PendingItem(_paused_text(state, texts), ui_text('ux2.item.paused_next')),) if paused else ()
    if urgent is not None:
        everything = _distinct(urgent + items + pause)
        return Conclusion('emergency', ui_text('ux2.conclusion.emergency'), 'positions', everything, paused)
    if items:
        everything = _distinct(items + pause)
        return Conclusion('pending', ui_text('ux2.conclusion.pending').format(len(everything)), 'pending', everything, paused)
    if paused:
        return Conclusion('paused', pause[0].impact, 'prepare', pause, paused)  # listed with its next step
    if closed:
        return Conclusion('closed', ui_text('ux2.conclusion.closed').format(_moment_text(ahead)))
    return Conclusion('ready', ui_text('ux2.conclusion.ready'))


def _faulted(state, reachable: bool, texts, now: datetime) -> Conclusion:
    """Nothing is sent any more until a restart, not even an exit. Whatever asks to reconcile, prepare or resume cannot help."""
    explanation, action = texts.get(ENGINE_FAULT) or (_unknown(ENGINE_FAULT, 'pause'), '')
    if state.environment is Environment.LOCAL:  # there is no broker to look at
        action = ui_text('prepare.fault_local_next')
    others = _engine_items(state, reachable, texts) + _result_items(state, texts) + _market_items(state, texts, judge_market(state, now, False))
    # What else is open is still said, but not its next step: those speak of protective exits and of resuming, and neither happens now.
    items = _distinct((PendingItem(explanation, action), *(PendingItem(item.impact) for item in others if item.impact != explanation)))
    if any(row.quantity for row in state.positions):
        return Conclusion('emergency', explanation, 'positions', items)
    return Conclusion('pending', explanation, 'pending', items)


def _distinct(items: tuple[PendingItem, ...]) -> tuple[PendingItem, ...]:
    return tuple(dict.fromkeys(items))


def _paused_text(state, texts) -> str:
    reasons = state.automatic.reasons
    listed = set(state.issues)
    reason = next((code for code in reasons if code not in _UNKNOWN_RESULTS and not (code in texts and texts[code][0] in listed)), None)
    if reason is None:  # no reason given is unknown; one that already has its own item is not said again
        return ui_text('ux2.item.paused') if reasons else ui_text('ux2.conclusion.paused').format(_unknown('', 'pause'))
    explanation = texts[reason][0] if reason in texts else _unknown(reason, 'pause')
    return ui_text('ux2.conclusion.paused').format(explanation)


def _urgent_items(state, texts) -> tuple[PendingItem, ...] | None:
    """None when nothing held needs immediate work; otherwise the facts that do (engine issues are listed anyway)."""
    held = {row.lot_id for row in state.positions if row.quantity}
    if not held:
        return None
    items = []
    automatic = state.automatic if state.environment is Environment.BROKER_SIMULATION else None
    reasons = automatic.reasons if automatic is not None else ()
    intents = automatic.daily_intents if automatic is not None else ()
    if 'automatic_overdue_position' in reasons or _exit_unsent(intents, held):
        items.append(PendingItem(ui_text('ux2.item.exit_unsent'), ui_text('ux2.item.exit_unsent_next')))
    items.extend(_result_items(state, texts))
    # The local engine has no broker book: its unfinished reconciliation is an ordinary open item, not an interrupted one.
    if not state.reconciliation_verified and state.environment is not Environment.LOCAL:
        paused = automatic is not None and automatic.state == 'PAUSED_WAITING_RESUME'
        items.append(PendingItem(ui_text('ux2.item.unreconciled'), _reconcile_next(paused)))
    urgent = {texts[code][0] for code in _URGENT_ISSUES if code in texts}
    return tuple(items) if items or urgent.intersection(state.issues) else None


def _reconcile_next(paused: bool) -> str:
    return ui_text('ux2.item.stopped_prepare' if paused else 'ux2.item.reconcile_next')


def _result_items(state, texts) -> tuple[PendingItem, ...]:
    """An order whose outcome nobody knows, however many of the engine's facts say so."""
    automatic = state.automatic if state.environment is Environment.BROKER_SIMULATION else None
    explanations = {texts[code][0] for code in _UNKNOWN_RESULTS if code in texts}
    unknown = (
        explanations.intersection(state.issues)
        or any(row.state == 'UNKNOWN' for row in state.orders)
        or (automatic is not None and set(automatic.reasons).intersection(_UNKNOWN_RESULTS))
        or (automatic is not None and any(row.action == 'EXIT' and row.phase == 'UNKNOWN' for row in automatic.daily_intents))
    )
    return (PendingItem(ui_text('ux2.item.result_unknown'), ui_text('ux2.item.result_unknown_next')),) if unknown else ()


def _exit_unsent(intents, held) -> bool:
    latest = {}
    for row in sorted(intents, key=lambda row: row.bar_end):
        if row.action == 'EXIT' and row.lot_id in held:
            latest[row.lot_id] = row.phase
    return any(phase in _UNSENT_EXIT_PHASES for phase in latest.values())


def _notice_items(notices) -> tuple[PendingItem, ...]:
    """Active notice-monitor silence, halt or refusal: readiness is unproven while nobody is watching."""
    items = []
    for row in notices:
        if getattr(row, 'ended_at', None) is not None:
            continue
        impact_key = _MONITOR_IMPACT.get(getattr(row, 'code', ''))
        if impact_key is None:
            continue
        next_key = _MONITOR_NEXT.get(getattr(row, 'action_code', ''))
        items.append(PendingItem(ui_text(impact_key), ui_text(next_key) if next_key else ui_text('ux2.item.stale_next')))
    return tuple(items)


def _engine_items(state, reachable: bool, texts) -> tuple[PendingItem, ...]:
    """What the engine itself lists as open, and that it is not answering."""
    items = [] if reachable else [PendingItem(ui_text('ux2.item.stale'), ui_text('ux2.item.stale_next'))]
    actions = {explanation: action for explanation, action in texts.values()}  # the issues arrive as their explanations
    listed_as_result = {texts[code][0] for code in _UNKNOWN_RESULTS if code in texts}
    items.extend(PendingItem(issue, actions.get(issue, '')) for issue in state.issues if issue not in listed_as_result)
    for row in state.reconciliation:
        cells = reconciliation_cells(row)
        items.append(PendingItem(ui_text('v2.reconciliation_overview').format(*cells[:2], *cells[3:6]), ui_text('ux2.item.reconciliation_next')))
    return tuple(items)


def _blocking_items(state, texts, *, paused: bool, waiting: bool) -> tuple[PendingItem, ...]:
    """Why the engine or the account cannot be called ready."""
    items = []

    def add(impact, next_key):
        items.append(PendingItem(impact, ui_text(next_key)))

    if state.environment is Environment.LIVE:
        add(ui_text('ux2.item.live'), 'ux2.item.live_next')
    if not state.account_ref:
        add(ui_text('ux2.item.no_account'), 'ux2.item.no_account_next')
    if not state.reconciliation_verified:
        items.append(PendingItem(ui_text('ux2.item.unreconciled'), _reconcile_next(paused)))
    elif not state.financial_facts_verified:
        items.append(PendingItem(ui_text('ux2.item.unverified'), _reconcile_next(paused)))
    if state.engine_state == 'STOPPED':
        add(ui_text('ux2.item.stopped'), 'ux2.item.stopped_prepare' if paused else 'ux2.item.stopped_next')
    elif state.engine_state != 'RUNNING' and (state.reconciliation_verified or state.engine_state != 'WAITING_RECONCILIATION'):
        add(ui_text('ux2.item.not_running').format(engine_text(state.engine_state)), 'ux2.item.not_running_next')
    if state.environment is Environment.BROKER_SIMULATION and not paused:
        items.extend(_automatic_items(state, texts))
    if waiting:
        add(ui_text('ux2.item.waiting'), 'ux2.item.waiting_next')
    return tuple(items)


def _automatic_items(state, texts) -> tuple[PendingItem, ...]:
    """A run that goes on has nothing to report; a state or a reason it does report is open."""
    items = []
    if state.automatic.state not in ('RUNNING', 'WAITING_SESSION'):
        items.append(PendingItem(ui_text('ux2.item.not_running').format(automatic_text(state.automatic.state)), ui_text('ux2.item.not_running_next')))
    for code in state.automatic.reasons:
        if code == 'daily_waiting_session' or code in _UNKNOWN_RESULTS:
            continue
        explanation, action = texts.get(code) or (_unknown(code, 'automatic reason'), '')
        items.append(PendingItem(ui_text('ux2.item.automatic').format(explanation), action or ui_text('ux2.item.automatic_next')))
    return tuple(items)


def _market_items(state, texts, market: MarketJudgement) -> tuple[PendingItem, ...]:
    """Connection, data source and freshness. A closed market explains old quotes, never a lost connection or an error."""
    items = []

    def add(impact, next_key):
        items.append(PendingItem(impact, ui_text(next_key)))

    local = state.environment is Environment.LOCAL
    if not local:  # the local engine needs no broker and keeps no feed
        if state.sinopac_connection.phase != 'CONNECTED':
            add(ui_text('ux2.item.broker'), 'ux2.item.market_next')
        if state.market_connection != 'CONNECTED':
            add(ui_text('ux2.item.market'), 'ux2.item.market_next')
        if state.market_data_error:
            code = state.market_data_error
            explanation = texts[code][0] if code in texts else _unknown(code, 'market data')
            add(ui_text('ux2.item.market_error').format(explanation), 'ux2.item.market_next')
        if market.history_error:
            add(ui_text('ux2.item.history_error'), 'ux2.item.history_next')
        if market.interrupted:
            add(ui_text('ux2.item.market'), 'ux2.item.market_next')
        if market.unproven:
            add(ui_text('ux2.item.market_unproven'), 'ux2.item.market_unproven_next')
    if market.stale:
        add(ui_text('ux2.item.quote_stale'), 'ux2.item.quote_local_next' if local else 'ux2.item.quote_next')
    return tuple(items)


def _checklist_items(state, preflight, texts, *, closed: bool, previewing: bool) -> tuple[PendingItem, ...]:
    if preflight is None or not preflight.checks or preflight.account_ref != state.account_ref or preflight.trade_date.isoformat() != state.trading_day:
        missing = PendingItem(ui_text('ux2.item.preflight_missing'), ui_text('ux2.item.preflight_missing_next'))
        return () if closed else (missing,)  # nothing to check before the next session
    open_rows = tuple(row for row in preflight.checks if row.state not in ('PASS', 'NOT_REQUIRED'))
    failed = tuple(
        PendingItem(
            ui_text('ux2.item.preflight_failed').format(ui_text(_CHECK_KEYS[row.key]) if row.key in _CHECK_KEYS else _unknown(row.key, 'check')),
            ' '.join(texts[row.code]) if row.code in texts else _unknown(row.code, 'check result'),
        )
        for row in open_rows
        if not (closed and row.key in _SESSION_CHECKS)
    )
    # A preview says "blocked" for every failing check although nothing is recorded; the day's record is what latches.
    if preflight.blocked_today and not (previewing and open_rows):
        return failed + (PendingItem(ui_text('ux2.item.blocked_today'), ui_text('ux2.item.blocked_today_next')),)
    return failed
