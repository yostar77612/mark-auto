"""The overview's one-sentence answer and the to-do list behind it (UX-2 section 3); no Qt.

Only facts the engine reports are read. Anything stale, unknown or unchecked becomes an item, so the answer says
that trading is possible only when every fact it needs is there.
"""

from dataclasses import dataclass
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
_URGENT_ISSUES = ('journal_failed', 'outcome_unknown', 'exit_unavailable')
_UNSENT_EXIT_PHASES = ('EXPIRED', 'INVALIDATED', 'KNOWN_NO_ORDER')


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


def state_text(code: str) -> str:
    """A state code in Chinese; a code this version does not know reads as unknown and is logged."""
    if code in STATE_KEYS:
        return ui_text(STATE_KEYS[code])
    return _unknown(code)


def engine_text(code: str) -> str:
    if code not in _ENGINE_STATES:
        return _unknown(code)
    return ui_text('dashboard.status.connected') if code == 'CONNECTED' else state_text(code)


def automatic_text(code: str) -> str:
    return ui_text(_AUTOMATIC_KEYS[code]) if code in _AUTOMATIC_KEYS else _unknown(code)


def connection_text(code: str) -> str:
    return ui_text(_CONNECTION_KEYS[code]) if code in _CONNECTION_KEYS else _unknown(code)


def _unknown(code: str) -> str:
    logger.warning('Unknown state code %r shown as unknown', code)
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


def conclude(state, *, reachable: bool, preflight, texts) -> Conclusion:
    """`preflight` is today's checklist from the engine (recorded or a current preview), None when there is none.

    `texts` maps an engine code to its (explanation, next step).
    """
    urgent = _urgent_items(state, texts)
    items = _engine_items(state, reachable, texts)
    paused = state.environment is Environment.BROKER_SIMULATION and state.automatic.state == 'PAUSED_WAITING_RESUME'
    pause = (PendingItem(_paused_text(state, texts), ui_text('ux2.item.paused_next')),) if paused else ()
    if urgent is not None:
        return Conclusion('emergency', ui_text('ux2.conclusion.emergency'), 'positions', _distinct(urgent + items) + pause)
    if items:
        return _pending(items + pause)
    if paused:
        return Conclusion('paused', pause[0].impact, 'prepare', pause)  # listed with its next step
    if _closed(state):
        moment = state.automatic.next_session_at if state.environment is Environment.BROKER_SIMULATION else None
        return Conclusion('closed', ui_text('ux2.conclusion.closed').format(_moment_text(moment)))
    blockers = _blocking_items(state, preflight, texts)
    return _pending(blockers) if blockers else Conclusion('ready', ui_text('ux2.conclusion.ready'))


def _pending(items: tuple[PendingItem, ...]) -> Conclusion:
    return Conclusion('pending', ui_text('ux2.conclusion.pending').format(len(items)), 'pending', items)


def _distinct(items: tuple[PendingItem, ...]) -> tuple[PendingItem, ...]:
    return tuple(dict.fromkeys(items))


def _paused_text(state, texts) -> str:
    reasons = state.automatic.reasons
    if reasons and reasons[0] in texts:
        reason = texts[reasons[0]][0]
    else:
        reason = _unknown(reasons[0] if reasons else '')
    return ui_text('ux2.conclusion.paused').format(reason)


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
    if (
        'order_result_unknown' in reasons
        or 'entry_cancel_unknown' in reasons
        or any(row.action == 'EXIT' and row.phase == 'UNKNOWN' for row in intents)
        or any(row.state == 'UNKNOWN' for row in state.orders)
    ):
        items.append(PendingItem(ui_text('ux2.item.result_unknown'), ui_text('ux2.item.result_unknown_next')))
    # The local engine has no broker book: its unfinished reconciliation is an ordinary open item, not an interrupted one.
    if not state.reconciliation_verified and state.environment is not Environment.LOCAL:
        items.append(PendingItem(ui_text('ux2.item.unreconciled'), ui_text('ux2.item.reconcile_next')))
    urgent = {texts[code][0] for code in _URGENT_ISSUES if code in texts}
    return tuple(items) if items or urgent.intersection(state.issues) else None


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
    items.extend(PendingItem(issue, actions.get(issue, '')) for issue in state.issues)
    for row in state.reconciliation:
        cells = reconciliation_cells(row)
        items.append(PendingItem(ui_text('v2.reconciliation_overview').format(*cells[:2], *cells[3:6]), ui_text('ux2.item.reconciliation_next')))
    return tuple(items)


def _closed(state) -> bool:
    if state.environment is Environment.BROKER_SIMULATION and state.automatic.state == 'WAITING_SESSION':
        return True
    health = state.market_health.instruments
    return bool(health) and all(row.freshness == 'CLOSED' for row in health)


def _blocking_items(state, preflight, texts) -> tuple[PendingItem, ...]:
    """Why trading cannot be confirmed although nothing else is open."""
    items = []

    def add(impact, next_key):
        items.append(PendingItem(impact, ui_text(next_key)))

    if state.environment is Environment.LIVE:
        add(ui_text('ux2.item.live'), 'ux2.item.live_next')
    if not state.account_ref:
        add(ui_text('ux2.item.no_account'), 'ux2.item.no_account_next')
    if not state.reconciliation_verified:
        add(ui_text('ux2.item.unreconciled'), 'ux2.item.reconcile_next')
    elif not state.financial_facts_verified:
        add(ui_text('ux2.item.unverified'), 'ux2.item.reconcile_next')
    if state.engine_state == 'STOPPED':
        add(ui_text('ux2.item.stopped'), 'ux2.item.stopped_next')
    elif state.engine_state != 'RUNNING' and (state.reconciliation_verified or state.engine_state != 'WAITING_RECONCILIATION'):
        add(ui_text('ux2.item.not_running').format(engine_text(state.engine_state)), 'ux2.item.not_running_next')
    elif state.environment is Environment.BROKER_SIMULATION and state.automatic.state != 'RUNNING':
        add(ui_text('ux2.item.not_running').format(_unknown(state.automatic.state)), 'ux2.item.not_running_next')
    connected = state.environment is Environment.LOCAL or state.market_connection == 'CONNECTED'  # the local engine needs no broker
    if not connected or any(row.freshness == 'STOPPED' for row in state.market_health.instruments):
        add(ui_text('ux2.item.market'), 'ux2.item.market_next')
    return tuple(items) + _checklist_items(state, preflight, texts)


def _checklist_items(state, preflight, texts) -> tuple[PendingItem, ...]:
    if preflight is None or not preflight.checks or preflight.account_ref != state.account_ref or preflight.trade_date.isoformat() != state.trading_day:
        return (PendingItem(ui_text('ux2.item.preflight_missing'), ui_text('ux2.item.preflight_missing_next')),)
    failed = tuple(
        PendingItem(
            ui_text('ux2.item.preflight_failed').format(ui_text(_CHECK_KEYS[row.key]) if row.key in _CHECK_KEYS else _unknown(row.key)),
            ' '.join(texts.get(row.code, (ui_text('ux2.unknown_state'),))),
        )
        for row in preflight.checks
        if row.state not in ('PASS', 'NOT_REQUIRED')
    )
    if preflight.blocked_today:
        return failed + (PendingItem(ui_text('ux2.item.blocked_today'), ui_text('ux2.item.blocked_today_next')),)
    return failed
