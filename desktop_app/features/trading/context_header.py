"""The top bar (UX-2 section 2), its detail dialog, and what on screen follows every reading of the state."""

from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QDialog, QLabel, QScrollArea, QVBoxLayout, QWidget

from desktop_app.features.trading import preparation_dialog
from desktop_app.features.trading.conclusion import Conclusion, conclude, connection_badge
from desktop_app.features.trading.settings_tabs import open_settings
from desktop_app.features.trading.shell_parts import StatusBadge
from desktop_app.strings.catalog import ui_text
from quantlab.trading.domain.models import Environment

_ACTION_CAPTIONS = {'positions': 'ux2.action.positions', 'pending': 'ux2.action.pending', 'prepare': 'ux2.action.prepare'}


def install_context_header(window):
    window.context_details = QDialog(window)
    window.context_details.setObjectName('trading_context_details')
    window.context_details.setWindowTitle(ui_text('m1u.header_details'))
    window.context_details.resize(720, 320)
    content = QWidget()
    details = QVBoxLayout(content)
    scroll = QScrollArea()  # a long list of open items stays reachable
    scroll.setWidgetResizable(True)
    scroll.setWidget(content)
    QVBoxLayout(window.context_details).addWidget(scroll)
    window.context_pending = QLabel()
    window.context_pending.setObjectName('context_pending')
    window.context_pending.setTextFormat(Qt.TextFormat.PlainText)
    window.context_pending.setWordWrap(True)
    for widget in (window.context, window.summary, window.context_pending, window.notice):
        details.addWidget(widget)
    window.environment_badge = StatusBadge('header_environment_badge', window.context_details.show)
    window.connection_badge = StatusBadge('header_connection_badge', lambda: open_settings(window, 'connection'))
    window.pnl_badge = StatusBadge('header_pnl_badge', lambda: window.navigation.setCurrentRow(4))
    window.compact_context = StatusBadge('trading_compact_context', window.context_details.show)
    badges = (window.environment_badge, window.connection_badge, window.pnl_badge, window.compact_context)
    bar = window.top_bar.layout()
    for index, badge in enumerate(badges):
        bar.insertWidget(index, badge)
    controls = window.automatic_controls
    # The stretch keeps the last controls against the right edge, so what appears before them never moves "stop all".
    at = bar.indexOf(controls.header_resume)
    bar.insertStretch(at, 1)
    bar.insertWidget(at + 1, window.research_job)
    bar.insertWidget(at + 2, window.cancel_research_button)
    order = (*badges, window.cancel_research_button, controls.header_resume, controls.stop)
    for first, second in zip(order, order[1:]):
        QWidget.setTabOrder(first, second)
    window.overview_conclusion.requested.connect(lambda action: open_conclusion_action(window, action))


def open_conclusion_action(window, action: str) -> None:
    if action == 'prepare':
        preparation_dialog.open_preparation(window)
        return
    page, target = (3, window.positions) if action == 'positions' else (0, window.issue_details)
    window.navigation.setCurrentRow(page)
    window.pages.widget(page).ensureWidgetVisible(target)
    target.setFocus()


def current_conclusion(window, state) -> Conclusion:
    preflight, previewing = window.automatic_controls.checklist(state)
    desk = getattr(window, 'notice_desk', None)
    return conclude(
        state,
        reachable=window._engine_reachable,
        preflight=preflight,
        texts=window.strategy_error_texts,
        now=datetime.now(timezone.utc),
        previewing=previewing,
        notices=desk.notices() if desk is not None else (),
    )


def refresh_context_header(window, state):
    result = current_conclusion(window, state)
    count = len(result.items)
    known = state.financial_facts_verified
    pnl = f'{state.daily_pnl:,.2f} TWD' if known and state.daily_pnl is not None else ui_text('watch.unknown')
    risk = f'{state.remaining_risk:,.2f} TWD' if known and state.remaining_risk is not None else ui_text('watch.unknown')
    today = datetime.now(timezone.utc).astimezone(ZoneInfo('Asia/Taipei')).strftime('%m/%d')
    simulated = state.trading_day[-5:].replace('-', '/') or ui_text('v2.context_unknown_day')
    dates = ui_text('m2t.local_dates').format(today, simulated) if state.environment is Environment.LOCAL else ui_text('m2t.today').format(today)
    environment = window._environment_label(state.environment)
    live = state.environment is Environment.LIVE
    window.environment_badge.show_status(  # the bar has to hold everything at the narrowest supported width
        ui_text('ux2.badge.live') if live else environment, ui_text('ux2.name.environment').format(environment), 'danger' if live else 'neutral'
    )
    connection, tone = connection_badge(state, window._engine_reachable)
    window.connection_badge.show_status(connection, ui_text('ux2.name.connection').format(connection), tone)
    if known and state.daily_pnl is not None:
        amount = f'{state.daily_pnl:+,.2f}' if state.daily_pnl > 0 else f'{state.daily_pnl:,.2f}'
        window.pnl_badge.show_status(ui_text('ux2.badge.pnl').format(amount), ui_text('ux2.name.pnl').format(amount))
    else:
        window.pnl_badge.show_status(ui_text('ux2.badge.pnl_unknown'), ui_text('ux2.badge.pnl_unknown'), 'warning')
    window.compact_context.show_status(ui_text('ux2.badge.pending').format(count), ui_text('ux2.name.pending').format(count), 'warning' if count else 'neutral')
    window.context_pending.setText('\n\n'.join(item.text for item in result.items))
    window.context_pending.setVisible(bool(result.items))
    # The bar keeps only what must always be visible; the dates, P&L and risk live in the tooltip and the details dialog.
    full = ui_text('m2t.header').format(environment, dates, pnl, risk, count)
    details = [full, window.summary.text(), window.notice.text(), state.account_ref]
    if state.environment is Environment.LOCAL:
        details.append(ui_text('m1u.header').format(environment, simulated, pnl, risk, count))
    window.compact_context.setToolTip('\n'.join(details))
    badge_details = '\n'.join((dates, state.account_ref))
    window.environment_badge.setToolTip(badge_details)
    window.environment_badge.setWhatsThis(badge_details)
    window.dashboard.show_pending(result.items)
    caption = ui_text(_ACTION_CAPTIONS[result.action]) if result.action else ''
    window.overview_conclusion.show_conclusion(result.kind, result.text, result.action, caption, prepare=result.prepare)
