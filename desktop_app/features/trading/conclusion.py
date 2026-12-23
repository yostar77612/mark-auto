"""The overview's one-sentence answer and the to-do list behind it (UX-2 section 3); no Qt.

Only facts the engine reports are read, and the answer says that trading is possible only when each of them proves
itself normal. Anything stale, unknown, unchecked or new to this version becomes an item.
"""

from dataclasses import dataclass
from datetime import datetime
import logging
from zoneinfo import ZoneInfo

from desktop_app.features.trading.labels import STATE_KEYS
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
_CHECK_KEYS = {
    'connection': 'u4.check_connection',
    'account': 'u4.check_account',
    'permission': 'u4.check_permission',
    'ca': 'u4.check_ca',
    'market': 'u4.check_market',
    'service': 'u4.check_service',
    'reconciliation': 'u4.check_reconciliation',
}
_URGENT_ISSUES = ('journal_failed', 'exit_unavailable')
_UNKNOWN_RESULTS = ('outcome_unknown', 'order_result_unknown', 'entry_cancel_unknown')  # one fact, listed once
_UNSENT_EXIT_PHASES = ('EXPIRED', 'INVALIDATED', 'KNOWN_NO_ORDER')
_STOPPED_STRATEGIES = ('DELETED', 'RETIRED', 'DISABLED')  # the ones the engine's own pre-open check leaves out
_IN_SESSION = ('LIVE', 'DELAYED', 'STOPPED')  # CLOSED is outside the session; UNKNOWN says neither
_SESSION_CHECKS = ('market', 'service')  # they cannot pass while the market is closed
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


def automatic_text(code: str) -> str:
    return ui_text(_AUTOMATIC_KEYS[code]) if code in _AUTOMATIC_KEYS else _unknown(code, 'automatic')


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


def conclude(state, *, reachable: bool, preflight, texts, now: datetime, previewing: bool = False) -> Conclusion:
    """`preflight` is today's checklist from the engine (recorded, or a current preview when `previewing`), None when
    there is none. `texts` maps an engine code to its (explanation, next step). `now` only tells a next session that
    lies ahead from one that has passed.
    """
    broker = state.environment is Environment.BROKER_SIMULATION  # the automatic state of another environment is stale
    paused = broker and state.automatic.state == 'PAUSED_WAITING_RESUME'
    waiting = broker and state.automatic.state == 'WAITING_SESSION'
    next_session = state.automatic.next_session_at if broker else None
    ahead = next_session if next_session is not None and next_session > now else None
    closed = _closed(state, waiting and ahead is not None)

    urgent = _urgent_items(state, texts)
    items = (
        _engine_items(state, reachable, texts)
        + _result_items(state, texts)
        + _blocking_items(state, texts, paused=paused, waiting=waiting and not closed)
        + _market_items(state, texts, closed)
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


def _relevant(state) -> set[str]:
    """The instruments that trade: those of strategies still in use, and those held."""
    strategies = {row.resolved_instrument_id or row.instrument_id for row in state.strategies if row.state not in _STOPPED_STRATEGIES}
    return strategies | {row.instrument_id for row in state.positions if row.quantity}


def _judged_health(state):
    """(rows, only_trading): the health rows of the trading instruments, or all rows when none of them is listed."""
    relevant = _relevant(state)
    rows = tuple(row for row in state.market_health.instruments if row.instrument_id in relevant)
    return (rows, True) if rows else (state.market_health.instruments, False)


def _closed(state, session_ahead: bool) -> bool:
    """Outside the trading session: the calendar says so for every judged row, or a waiting run names a later one."""
    rows, _ = _judged_health(state)
    if any(row.freshness in _IN_SESSION for row in rows):
        return False
    return session_ahead or (bool(rows) and all(row.freshness == 'CLOSED' for row in rows))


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


def _market_items(state, texts, closed: bool) -> tuple[PendingItem, ...]:
    """Connection, data source and freshness. A closed market explains old quotes, never a lost connection or an error."""
    items = []

    def add(impact, next_key):
        items.append(PendingItem(impact, ui_text(next_key)))

    if state.environment is not Environment.LOCAL:  # the local engine needs no broker and keeps no feed
        if state.sinopac_connection.phase != 'CONNECTED':
            add(ui_text('ux2.item.broker'), 'ux2.item.market_next')
        if state.market_connection != 'CONNECTED':
            add(ui_text('ux2.item.market'), 'ux2.item.market_next')
        if state.market_data_error:
            code = state.market_data_error
            explanation = texts[code][0] if code in texts else _unknown(code, 'market data')
            add(ui_text('ux2.item.market_error').format(explanation), 'ux2.item.market_next')
        rows, only_trading = _judged_health(state)
        if any(row.history_error for row in rows):
            add(ui_text('ux2.item.history_error'), 'ux2.item.history_next')
        if any(row.freshness == 'STOPPED' for row in state.market_health.instruments):
            add(ui_text('ux2.item.market'), 'ux2.item.market_next')
        # A trading instrument that is not watched is judged by the engine's quote of it (below): the feed only has to run.
        normal = all(row.freshness in ('LIVE', 'CLOSED') for row in rows)  # one of two markets may be closed
        watched_only = bool(_relevant(state)) and not only_trading
        proven = any(row.freshness == 'LIVE' for row in rows) and (watched_only or normal)
        if not closed and not proven:
            add(ui_text('ux2.item.market_unproven'), 'ux2.item.market_unproven_next')
    if not closed and not _quotes_fresh(state):
        add(ui_text('ux2.item.quote_stale'), 'ux2.item.quote_local_next' if state.environment is Environment.LOCAL else 'ux2.item.quote_next')
    return tuple(items)


def _quotes_fresh(state) -> bool:
    """The engine's own judgement: of each trading instrument where it lists them, else of everything it quotes."""
    availability = {row.instrument_id: row.availability for row in state.markets}
    relevant = _relevant(state)
    if relevant and relevant <= availability.keys():
        return all(availability[instrument] == 'FRESH' for instrument in relevant)
    return state.quote_status == 'FRESH'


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
