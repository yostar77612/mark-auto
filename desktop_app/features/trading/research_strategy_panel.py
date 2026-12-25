"""Read-only research-strategy tab beside the quote tabs: shows ES10/ES18 next-open suggestions only."""

from decimal import ROUND_HALF_UP, Decimal
from types import SimpleNamespace

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from desktop_app.features.trading.market_terminal_rows import price_number
from desktop_app.features.trading.market_watch import PendingRequests, _Result, request_error_text, start_request
from desktop_app.features.trading.shadow_panel import ShadowPanel
from desktop_app.strings.catalog import ui_text
from quantlab.trading.application.research_strategy_contracts import ResearchStrategyQuery

REFRESH_MS = 60_000
_MIN_VISIBLE_ROWS = 6
_FUTURE = SimpleNamespace(exchange='TAIFEX')  # integral index-point ticks for TMF
_STRATEGIES = (
    ('ES10', 'research_strategy_es10', 'research_strat.btn_es10'),
    ('ES18', 'research_strategy_es18', 'research_strat.btn_es18'),
    ('DS18', 'research_strategy_ds18', 'research_strat.btn_ds18'),
)
_COLUMNS = (
    'research_strat.col_entry_date',
    'research_strat.col_exit_date',
    'research_strat.col_side',
    'research_strat.col_leg',
    'research_strat.col_points',
    'research_strat.col_reason',
)
_DS18_COLUMNS = (
    'research_strat.ds18_col_date',
    'research_strat.ds18_col_leg',
    'research_strat.ds18_col_entry',
    'research_strat.ds18_col_exit',
    'research_strat.col_reason',
    'research_strat.ds18_col_pnl',
)
_LEG_KEYS = {
    'leg1': 'research_strat.leg1',
    'leg2': 'research_strat.leg2',
    'leg3': 'research_strat.leg3',
    'leg4': 'research_strat.leg4',
    'leg5': 'research_strat.leg5',
    'ds18_morn_L': 'research_strat.ds18_leg_morn_l',
    'ds18_morn_S': 'research_strat.ds18_leg_morn_s',
    'ds18_aft_S': 'research_strat.ds18_leg_aft_s',
}
_REASON_KEYS = {
    'rule_exit': 'research_strat.reason_rule_exit',
    'max_hold': 'research_strat.reason_max_hold',
    'stop': 'research_strat.reason_stop',
    'stop_gap': 'research_strat.reason_stop_gap',
    'settlement_forced_close': 'research_strat.reason_settlement_forced_close',
    'skipped_session_exit': 'research_strat.reason_skipped_session_exit',
    'time_exit': 'research_strat.ds18_reason_time_exit',
    'forced_close': 'research_strat.ds18_reason_forced_close',
    'forced_close_tail_missing': 'research_strat.ds18_reason_forced_tail',
}
_DS18_TODAY_STATUS_KEYS = {
    'in_progress': 'research_strat.ds18_today_in_progress',
    'awaiting_close_delay': 'research_strat.ds18_today_awaiting',
    'incomplete': 'research_strat.ds18_today_incomplete',
}


def _leg_text(leg: str) -> str:
    key = _LEG_KEYS.get(leg)
    return ui_text(key) if key is not None else leg


def _reason_text(reason: str) -> str:
    key = _REASON_KEYS.get(reason)
    return ui_text(key) if key is not None else reason


def _side_action_text(side: int) -> str:
    return ui_text('research_strat.dir_long' if side > 0 else 'research_strat.dir_short')


def _side_position_text(side: int) -> str:
    return ui_text('research_strat.pos_long' if side > 0 else 'research_strat.pos_short')


def _money_text(value) -> str:
    return ui_text('watch.unknown') if value is None else f'{value:,.0f}'


def _points_text(value, signed: bool = False) -> str:
    if value is None:
        return ui_text('watch.unknown')
    rounded = int(Decimal(value).to_integral_value(rounding=ROUND_HALF_UP))
    if signed and rounded > 0:
        return f'+{rounded:,}'
    return f'{rounded:,}'


def _date_text(value) -> str:
    return ui_text('watch.unknown') if value is None else value.isoformat()


def _minute_hhmm(minute_idx: int) -> str:
    total = 8 * 60 + 45 + minute_idx
    return f'{total // 60:02d}:{total % 60:02d}'


def _pct_text(value, *, signed: bool = False) -> str:
    if value is None:
        return ui_text('watch.unknown')
    rounded = Decimal(value).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
    if rounded == 0:
        return '0%'
    if signed and rounded > 0:
        return f'+{rounded:.2f}%'
    return f'{rounded:.2f}%'


def _win_rate_text(win_count: int, trade_count: int) -> str:
    if trade_count <= 0:
        return ui_text('watch.unknown')
    rate = (Decimal(win_count) * Decimal('100') / Decimal(trade_count)).quantize(Decimal('0.1'), rounding=ROUND_HALF_UP)
    return f'{rate:.1f}%'


class ResearchStrategyPanel(QWidget):
    """Display-only panel for ES10/ES18 daily research models; never touches any order path."""

    def __init__(self, host, parent=None):
        super().__init__(parent)
        self.host = host
        self.strategy_id = 'ES10'
        self.tab_label = ui_text('research_strat.tab_label')
        self._last_view = None
        self._requests, self._inflight, self._again, self._serial = PendingRequests(), 0, False, 0
        self.destroyed.connect(self._requests.cancel)
        self.setObjectName('terminal_research_strategy_panel')
        self.setAccessibleName(ui_text('research_strat.panel_name'))

        root = QVBoxLayout(self)
        root.setContentsMargins(2, 2, 2, 2)
        root.setSpacing(4)

        controls = QHBoxLayout()
        controls.setContentsMargins(0, 0, 0, 0)
        self.strategy_buttons: dict[str, QPushButton] = {}
        for sid, obj_name, text_key in _STRATEGIES:
            btn = QPushButton(ui_text(text_key))
            btn.setObjectName(obj_name)
            btn.setAccessibleName(ui_text(text_key))
            btn.setCheckable(True)
            btn.clicked.connect(lambda checked=False, selected=sid: self.set_strategy(selected))
            self.strategy_buttons[sid] = btn
            controls.addWidget(btn)
        controls.addStretch()
        root.addLayout(controls)

        self.scroll = QScrollArea(self)
        self.scroll.setObjectName('research_scroll')
        self.scroll.setAccessibleName(ui_text('research_strat.scroll_name'))
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)

        self._content = QWidget()
        self._content.setObjectName('research_scroll_content')
        self._content.setAccessibleName(ui_text('research_strat.scroll_name'))
        content = QVBoxLayout(self._content)
        content.setContentsMargins(0, 0, 0, 0)
        content.setSpacing(4)

        self.info = self._label('research_info', 'research_strat.info_name')
        content.addWidget(self.info)

        self.action = self._label('research_action', 'research_strat.action_name')
        bold = self.action.font()
        bold.setBold(True)
        self.action.setFont(bold)
        content.addWidget(self.action)

        self.position = self._label('research_position', 'research_strat.position_name')
        content.addWidget(self.position)

        self.summary = self._label('research_summary', 'research_strat.summary_name')
        content.addWidget(self.summary)

        self.table = QTableWidget(0, len(_COLUMNS))
        self.table.setObjectName('research_strategy_trades')
        self.table.setAccessibleName(ui_text('research_strat.table_name'))
        self.table.setHorizontalHeaderLabels([ui_text(key) for key in _COLUMNS])
        self.table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.table.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self.table.horizontalHeader().setMinimumSectionSize(36)
        self.table.verticalHeader().hide()
        self.table.setMinimumWidth(220)
        self.table.setMinimumHeight(self._table_min_height(self.table))
        content.addWidget(self.table, 1)

        self.shadow = ShadowPanel(host)
        content.addWidget(self.shadow)

        self.note = self._label('research_note', 'research_strat.note_name')
        self.note.setText(ui_text('research_strat.note'))
        content.addWidget(self.note)

        self.scroll.setWidget(self._content)
        root.addWidget(self.scroll, 1)

        self.timer = QTimer(self)
        self.timer.setInterval(REFRESH_MS)
        self.timer.timeout.connect(self.refresh)
        self._sync_buttons()

    @staticmethod
    def _table_min_height(table: QTableWidget) -> int:
        row_height = max(table.verticalHeader().defaultSectionSize(), table.fontMetrics().height())
        header_height = max(table.horizontalHeader().sizeHint().height(), table.horizontalHeader().minimumHeight(), row_height)
        return header_height + _MIN_VISIBLE_ROWS * row_height + table.frameWidth() * 2

    @staticmethod
    def _label(obj_name: str, access_key: str) -> QLabel:
        label = QLabel()
        label.setObjectName(obj_name)
        label.setAccessibleName(ui_text(access_key))
        label.setTextFormat(Qt.TextFormat.PlainText)
        label.setWordWrap(True)
        label.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Minimum)
        return label

    def _sync_buttons(self) -> None:
        for sid, btn in self.strategy_buttons.items():
            btn.setChecked(sid == self.strategy_id)

    def set_strategy(self, strategy_id: str) -> None:
        if strategy_id not in self.strategy_buttons:
            return
        self.strategy_id = strategy_id
        self._sync_buttons()
        self._sync_strategy_chrome()
        self.shadow.set_strategy(strategy_id)
        if self._last_view is not None:
            self.render_view(self._last_view)

    def _sync_strategy_chrome(self) -> None:
        is_ds18 = self.strategy_id == 'DS18'
        columns = _DS18_COLUMNS if is_ds18 else _COLUMNS
        self.table.setHorizontalHeaderLabels([ui_text(key) for key in columns])
        self.note.setText(ui_text('research_strat.ds18_note' if is_ds18 else 'research_strat.note'))
        self.action.setAccessibleName(ui_text('research_strat.ds18_action_name' if is_ds18 else 'research_strat.action_name'))
        self.position.setAccessibleName(ui_text('research_strat.ds18_position_name' if is_ds18 else 'research_strat.position_name'))
        self.summary.setAccessibleName(ui_text('research_strat.ds18_summary_name' if is_ds18 else 'research_strat.summary_name'))
        self.table.setAccessibleName(ui_text('research_strat.ds18_table_name' if is_ds18 else 'research_strat.table_name'))

    def _submit(self, operation, completed) -> None:
        def finish(value, error):
            self._requests.discard(result)
            completed(value, error)

        result = _Result(finish)
        self._requests.add(result)
        start_request(operation, result)

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self.timer.start()
        self.refresh()

    def hideEvent(self, event) -> None:
        super().hideEvent(event)
        self.timer.stop()

    def refresh(self) -> None:
        self.shadow.refresh()
        if self._inflight:
            self._again = True
            return
        self._inflight += 1
        self._serial += 1
        serial = self._serial

        def completed(value, error):
            self._inflight -= 1
            if error is not None:
                self.info.setText(request_error_text(error, 'research_strat.load_failed'))
            elif serial == self._serial:
                self.render_view(value)
            if self._again and not self._inflight:
                self._again = False
                self.refresh()

        self._submit(lambda: self.host.facade.research_strategies(ResearchStrategyQuery()), completed)

    def _clear_detail(self) -> None:
        self.action.clear()
        self.position.clear()
        self.summary.clear()
        self.table.setRowCount(0)

    def render_view(self, view) -> None:
        self._last_view = view
        self._sync_strategy_chrome()
        if self.strategy_id == 'DS18':
            self._render_ds18(view)
            return
        self._render_info(view)
        if view.state != 'READY':
            self._clear_detail()
            return
        row = next((item for item in view.rows if item.strategy_id == self.strategy_id), None)
        if row is None:
            self._clear_detail()
            return
        self.action.setText(self._format_action(row, session_in_progress=view.session_in_progress))
        self.position.setText(self._format_position(row))
        self.summary.setText(ui_text('research_strat.summary').format(row.trade_count, row.win_count, _points_text(row.net_points, signed=True)))
        self._render_trades(row.trades)

    def _render_ds18(self, view) -> None:
        ds18 = getattr(view, 'ds18', None)
        if ds18 is None:
            state = 'OFFLINE' if view.state == 'OFFLINE' else 'EMPTY'
            parts = [ui_text('research_strat.state_offline' if state == 'OFFLINE' else 'research_strat.ds18_state_empty')]
            if view.code:
                parts.append(ui_text('research_strat.reason').format(view.code))
            self.info.setText(' · '.join(parts))
            self._clear_detail()
            return
        parts = []
        if ds18.state == 'READY':
            parts.append(ui_text('research_strat.ds18_info_ready').format(_date_text(ds18.latest_date), ds18.trading_days))
        elif ds18.state == 'OFFLINE':
            parts.append(ui_text('research_strat.state_offline'))
        else:
            parts.append(ui_text('research_strat.ds18_state_empty'))
        status_key = _DS18_TODAY_STATUS_KEYS.get(ds18.today_status)
        if status_key is not None:
            parts.append(ui_text(status_key))
        if ds18.stale:
            parts.append(ui_text('research_strat.info_stale'))
        if ds18.code:
            parts.append(ui_text('research_strat.reason').format(ds18.code))
        self.info.setText(' · '.join(parts))
        if ds18.state != 'READY':
            self._clear_detail()
            return
        if not ds18.latest_trades:
            self.action.setText(ui_text('research_strat.ds18_latest_none').format(_date_text(ds18.latest_date)))
        else:
            briefs = [
                ui_text('research_strat.ds18_trade_brief').format(
                    _leg_text(t.leg),
                    _minute_hhmm(t.entry_minute),
                    price_number(t.entry_price, _FUTURE),
                    price_number(t.stop_price, _FUTURE),
                    _minute_hhmm(t.exit_minute),
                    price_number(t.exit_price, _FUTURE),
                    _reason_text(t.reason),
                    _points_text(t.net_pnl, signed=True),
                )
                for t in ds18.latest_trades
            ]
            self.action.setText(
                ui_text('research_strat.ds18_latest_trades').format(_date_text(ds18.latest_date), ui_text('research_strat.ds18_trade_sep').join(briefs))
            )
        self.position.setText(
            ui_text('research_strat.ds18_forward_line1').format(
                _date_text(ds18.forward_start),
                ds18.trading_days,
                ds18.trade_count,
                _win_rate_text(ds18.win_count, ds18.trade_count),
                _points_text(ds18.net_pnl, signed=True),
                _pct_text(ds18.return_pct, signed=True),
            )
        )
        worst_text = (
            ui_text('watch.unknown')
            if ds18.worst_trade is None
            else ui_text('research_strat.ds18_worst_val').format(_points_text(ds18.worst_trade, signed=True))
        )
        self.summary.setText(
            ui_text('research_strat.ds18_forward_line2').format(
                _money_text(ds18.max_drawdown),
                _pct_text(ds18.max_drawdown_pct, signed=False),
                worst_text,
                _date_text(ds18.last_updated),
            )
        )
        self._render_ds18_trades(ds18.trades)

    def _render_ds18_trades(self, trades) -> None:
        ordered = tuple(reversed(trades))
        self.table.setRowCount(len(ordered))
        up, down = self.host.colours(self.host)
        for row_idx, trade in enumerate(ordered):
            pnl_text = _points_text(trade.net_pnl, signed=True)
            colour = up if trade.net_pnl > 0 else down if trade.net_pnl < 0 else ''
            entry_cell = ui_text('research_strat.ds18_time_price').format(_minute_hhmm(trade.entry_minute), price_number(trade.entry_price, _FUTURE))
            exit_cell = ui_text('research_strat.ds18_time_price').format(_minute_hhmm(trade.exit_minute), price_number(trade.exit_price, _FUTURE))
            cells = (
                (trade.trade_date.isoformat(), ''),
                (_leg_text(trade.leg), ''),
                (entry_cell, ''),
                (exit_cell, ''),
                (_reason_text(trade.reason), ''),
                (pnl_text, colour),
            )
            for col_idx, (text, cell_colour) in enumerate(cells):
                item = QTableWidgetItem(text)
                item.setToolTip(text)
                if cell_colour:
                    item.setForeground(QColor(cell_colour))
                if col_idx == 5:
                    item.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
                self.table.setItem(row_idx, col_idx, item)

    def _render_info(self, view) -> None:
        parts = []
        if view.state == 'READY':
            parts.append(ui_text('research_strat.info_ready').format(_date_text(view.data_date), view.sessions))
            if view.next_settlement is not None:
                parts.append(ui_text('research_strat.info_settlement').format(view.next_settlement.isoformat()))
        elif view.state == 'ACCUMULATING':
            parts.append(ui_text('research_strat.state_accumulating').format(view.sessions, view.progress_needed))
        elif view.state == 'OFFLINE':
            parts.append(ui_text('research_strat.state_offline'))
        else:
            parts.append(ui_text('research_strat.state_empty'))
        if view.stale:
            parts.append(ui_text('research_strat.info_stale'))
        if view.code:
            parts.append(ui_text('research_strat.reason').format(view.code))
        self.info.setText(' · '.join(parts))

    @staticmethod
    def _format_action(row, *, session_in_progress: bool = False) -> str:
        prefix = ui_text('research_strat.when_today' if session_in_progress else 'research_strat.when_next')
        if row.action == 'ENTER':
            if row.contracts == 0:
                needed = ui_text('watch.unknown') if row.capital_per_contract is None else str(int(row.capital_per_contract // 10_000))
                body = ui_text('research_strat.action_enter_none').format(
                    _side_action_text(row.side),
                    _money_text(row.risk_per_contract),
                    needed,
                    _points_text(row.stop_points),
                    _leg_text(row.leg),
                )
            else:
                body = ui_text('research_strat.action_enter').format(
                    _side_action_text(row.side),
                    row.contracts,
                    _points_text(row.stop_points),
                    _money_text(row.risk_per_contract),
                    _leg_text(row.leg),
                )
        elif row.action == 'EXIT':
            body = ui_text('research_strat.action_exit').format(_side_position_text(row.side), _reason_text(row.action_reason))
        elif row.action == 'HOLD':
            body = ui_text('research_strat.action_hold').format(
                _side_position_text(row.side),
                row.position_sessions,
                row.position_max_sessions,
                price_number(row.position_stop, _FUTURE),
            )
        else:
            body = ui_text('research_strat.action_none')
        return prefix + body

    @staticmethod
    def _format_position(row) -> str:
        if row.position_side == 0:
            return ui_text('research_strat.position_flat')
        return ui_text('research_strat.position_open').format(
            _side_position_text(row.position_side),
            _date_text(row.position_entry_date),
            price_number(row.position_entry_price, _FUTURE),
            price_number(row.position_stop, _FUTURE),
        )

    def _render_trades(self, trades) -> None:
        ordered = tuple(reversed(trades))
        self.table.setRowCount(len(ordered))
        up, down = self.host.colours(self.host)
        for row_idx, trade in enumerate(ordered):
            points_text = _points_text(trade.points, signed=True)
            colour = up if trade.points > 0 else down if trade.points < 0 else ''
            cells = (
                (trade.entry_date.isoformat(), ''),
                (trade.exit_date.isoformat(), ''),
                (_side_action_text(trade.side), ''),
                (_leg_text(trade.leg), ''),
                (points_text, colour),
                (_reason_text(trade.reason), ''),
            )
            for col_idx, (text, cell_colour) in enumerate(cells):
                item = QTableWidgetItem(text)
                item.setToolTip(text)
                if cell_colour:
                    item.setForeground(QColor(cell_colour))
                if col_idx == 4:
                    item.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
                self.table.setItem(row_idx, col_idx, item)
