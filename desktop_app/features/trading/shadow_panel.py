"""執行對照 of one research strategy: what the shadow record saw against what the model computes. Display and export only.

A refresh keeps the selected row, the scroll positions and the focus: rows are rewritten in place.
"""

import csv
from io import StringIO

from PySide6.QtCore import QIODevice, QSaveFile, Qt
from PySide6.QtGui import QColor
from PySide6.QtWidgets import QFileDialog, QHBoxLayout, QHeaderView, QLabel, QPushButton, QSizePolicy, QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget

from desktop_app.features.trading.market_watch import PendingRequests, _Result, start_request
from desktop_app.features.trading.widgets import measured_once
from desktop_app.strings.catalog import ui_text
from quantlab.trading.application.shadow_contracts import ShadowQuery

# The judgement thresholds of the specification: a starting point, not a statistical guarantee.
OBSERVED_DAYS_NEEDED = 20
CLOSED_TRADES_NEEDED = 60
_VISIBLE_ROWS = 6
_OPEN_MINUTE = 8 * 60 + 45
_COLUMNS = ('col_date', 'col_result', 'col_side', 'col_model', 'col_shadow', 'col_gap', 'col_delay', 'col_leg', 'col_reason')
_MINUTE_COLUMNS = ('col_minute', 'col_live', 'col_stored', 'col_note')
_REASONS = (
    'market_data_not_connected',
    'subscription_limit_reached',
    'market_data_subscription_failed',
    'shadow_late_start',
    'shadow_minute_incomplete',
    'shadow_minutes_missing',
    'shadow_not_running',
    'shadow_queue_overflow',
    'shadow_history_pending',
    'research_model_data_insufficient',
    'shadow_store_damaged',
    'journal_failed',
    'kline_store_unavailable',
    'kline_store_checking',
    'shadow_failed',
)
# The exit reasons and legs of the models, with the words the research tab already uses.
_EXIT_KEYS = {
    'rule_exit': 'research_strat.reason_rule_exit',
    'max_hold': 'research_strat.reason_max_hold',
    'stop': 'research_strat.reason_stop',
    'stop_gap': 'research_strat.reason_stop_gap',
    'settlement_forced_close': 'research_strat.reason_settlement_forced_close',
    'skipped_session_exit': 'research_strat.reason_skipped_session_exit',
    'time_exit': 'research_strat.ds18_reason_time_exit',
    'forced_close': 'research_strat.ds18_reason_forced_close',
}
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


def _known(keys: dict, value: str) -> str:
    key = keys.get(value)
    return ui_text(key) if key else value


def reason_text(code: str) -> str:
    return ui_text('shadow.reason_' + code) if code in _REASONS else code


def _side_text(side: int) -> str:
    return ui_text('research_strat.dir_long' if side > 0 else 'research_strat.dir_short') if side else ui_text('shadow.none')


def _clock(minute: int | None) -> str:
    if minute is None:
        return ''
    total = _OPEN_MINUTE + minute
    return f'{total // 60:02d}:{total % 60:02d}'


def _number(value, spec: str = ',.0f') -> str:
    return ui_text('shadow.none') if value is None else format(value, spec)


def _signed(value) -> str:
    return ui_text('shadow.none') if value is None else f'{value:+,.0f}' if value else '0'


def _result_text(result: str) -> str:
    return ui_text('shadow.result_' + result.lower())


def _fill(minute: int | None, price) -> str:
    return ui_text('shadow.none') if price is None else ui_text('shadow.fill').format(_clock(minute), _number(price))


def _pair(entry: str, leave: str) -> str:
    return ui_text('shadow.side_pair').format(entry, leave)


def _identity(row) -> tuple:
    return row.trade_date, row.leg, row.side


def _day_of(row):
    """The day whose minutes explain the row: the exit's, when the two entries agree."""
    if row.exit_date is None or row.model_entry_minute != row.shadow_entry_minute:
        return row.trade_date
    return row.exit_date


def _cells(row) -> tuple[str, ...]:
    later = row.exit_date is not None and row.exit_date != row.trade_date
    date_text = row.trade_date.isoformat() + (' → ' + row.exit_date.strftime('%m-%d') if later else '')
    gap = ui_text('shadow.none') if row.price_gap_points is None else ui_text('shadow.gap').format(_signed(row.price_gap_points), _signed(row.price_gap_twd))
    return (
        date_text,
        _result_text(row.result),
        _side_text(row.side),
        _pair(_fill(row.model_entry_minute, row.model_entry_price), _fill(row.model_exit_minute, row.model_exit_price)),
        _pair(_fill(row.shadow_entry_minute, row.shadow_entry_price), _fill(row.shadow_exit_minute, row.shadow_exit_price)),
        gap,
        _pair(_number(row.entry_delay_seconds, '.1f'), _number(row.exit_delay_seconds, '.1f')),
        _known(_LEG_KEYS, row.leg),
        _known(_EXIT_KEYS, row.reason) if row.reason else ui_text('shadow.none'),
    )


_CSV_COLUMNS = (
    ('shadow.col_date', lambda row: row.trade_date.isoformat()),
    ('shadow.col_result', lambda row: _result_text(row.result)),
    ('shadow.col_side', lambda row: _side_text(row.side)),
    ('shadow.csv_leg', lambda row: _known(_LEG_KEYS, row.leg)),
    ('shadow.col_reason', lambda row: _known(_EXIT_KEYS, row.reason)),
    ('shadow.csv_quantity', lambda row: row.quantity),
    ('shadow.csv_model_entry_time', lambda row: _clock(row.model_entry_minute)),
    ('shadow.csv_model_entry_price', lambda row: row.model_entry_price),
    ('shadow.csv_exit_date', lambda row: row.exit_date),
    ('shadow.csv_model_exit_time', lambda row: _clock(row.model_exit_minute)),
    ('shadow.csv_model_exit_price', lambda row: row.model_exit_price),
    ('shadow.csv_model_pnl', lambda row: row.model_net_pnl),
    ('shadow.csv_shadow_entry_time', lambda row: _clock(row.shadow_entry_minute)),
    ('shadow.csv_shadow_entry_price', lambda row: row.shadow_entry_price),
    ('shadow.csv_shadow_exit_time', lambda row: _clock(row.shadow_exit_minute)),
    ('shadow.csv_shadow_exit_price', lambda row: row.shadow_exit_price),
    ('shadow.csv_shadow_pnl', lambda row: row.shadow_net_pnl),
    ('shadow.csv_gap_points', lambda row: row.price_gap_points),
    ('shadow.csv_gap_money', lambda row: row.price_gap_twd),
    ('shadow.csv_entry_delay', lambda row: row.entry_delay_seconds),
    ('shadow.csv_exit_delay', lambda row: row.exit_delay_seconds),
)


def csv_text(view) -> str:
    """Every comparison the view carries, the days not compared yet first. A spreadsheet reads it as UTF-8."""
    out = StringIO()
    writer = csv.writer(out, lineterminator='\r\n')
    writer.writerow([*(ui_text(key) for key, _ in _CSV_COLUMNS), ui_text('shadow.csv_version')])
    for row in (*view.today, *view.comparisons):
        writer.writerow(['' if (value := read(row)) is None else value for _, read in _CSV_COLUMNS] + [view.version])
    return '\ufeff' + out.getvalue()


def write_file(path: str, text: str) -> bool:
    """All of the file or none of it."""
    file = QSaveFile(path)
    if not file.open(QIODevice.OpenModeFlag.WriteOnly):
        return False
    file.write(text.encode('utf-8'))
    return file.commit()


class ShadowPanel(QWidget):
    def __init__(self, host, parent=None):
        super().__init__(parent)
        self.host = host
        self.strategy_id = 'ES10'
        self.selected = None  # the identity of the selected row and the day whose minutes it asks for
        self.view = None
        self._requests, self._serial, self._inflight, self._again = PendingRequests(), 0, False, False
        self.destroyed.connect(self._requests.cancel)
        self.setObjectName('shadow_panel')
        self.setAccessibleName(ui_text('shadow.panel_name'))

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(4)
        title = self._label('shadow_title', 'shadow.title')
        title.setText(ui_text('shadow.title'))
        bold = title.font()
        bold.setBold(True)
        title.setFont(bold)
        layout.addWidget(title)
        for name, attribute in (
            ('shadow_state', 'state_line'),
            ('shadow_summary', 'summary'),
            ('shadow_threshold', 'threshold'),
            ('shadow_simulated', 'simulated'),
        ):
            label = self._label(name, 'shadow.panel_name')
            setattr(self, attribute, label)
            layout.addWidget(label)
        self.table = self._table('shadow_trades', 'shadow.table_name', _COLUMNS)
        self.table.itemSelectionChanged.connect(self._selected_row)
        layout.addWidget(self.table)
        buttons = QHBoxLayout()
        self.export = QPushButton(ui_text('shadow.export'))
        self.export.setObjectName('shadow_export')
        self.export.setAccessibleName(ui_text('shadow.export'))
        self.export.clicked.connect(self.export_csv)
        buttons.addWidget(self.export)
        self.export_status = self._label('shadow_export_status', 'shadow.export')
        buttons.addWidget(self.export_status, 1)
        layout.addLayout(buttons)
        self.minutes_title = self._label('shadow_minutes_title', 'shadow.minutes_name')
        layout.addWidget(self.minutes_title)
        self.minutes = self._table('shadow_minutes', 'shadow.minutes_name', _MINUTE_COLUMNS)
        layout.addWidget(self.minutes)
        self.note = self._label('shadow_note', 'shadow.panel_name')
        self.note.setText(ui_text('shadow.note'))
        layout.addWidget(self.note)
        self.choose_path = lambda default: QFileDialog.getSaveFileName(self, ui_text('shadow.export_title'), default, ui_text('shadow.export_filter'))[0]
        self._clear()

    @staticmethod
    def _label(name: str, access_key: str) -> QLabel:
        label = QLabel()
        label.setObjectName(name)
        label.setAccessibleName(ui_text(access_key))
        label.setTextFormat(Qt.TextFormat.PlainText)
        label.setWordWrap(True)
        label.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Minimum)
        return label

    @staticmethod
    def _table(name: str, access_key: str, columns: tuple[str, ...]) -> QTableWidget:
        table = QTableWidget(0, len(columns))
        table.setObjectName(name)
        table.setAccessibleName(ui_text(access_key))
        table.setHorizontalHeaderLabels([ui_text('shadow.' + key) for key in columns])
        table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        table.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
        table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        table.verticalHeader().hide()
        table.setMinimumWidth(220)
        row = max(table.verticalHeader().defaultSectionSize(), table.fontMetrics().height())
        table.setMinimumHeight((_VISIBLE_ROWS + 2) * row)  # the header and a horizontal scroll bar beside the rows
        return table

    # ---- Requests.

    def set_strategy(self, strategy_id: str) -> None:
        if strategy_id == self.strategy_id:
            return
        self.strategy_id = strategy_id
        self.selected = self.view = None
        self._serial += 1  # an answer for the other strategy is stale
        self._clear()
        if self.isVisible():
            self.refresh()

    def _submit(self, query: ShadowQuery, completed) -> None:
        def finish(value, error):
            self._requests.discard(result)
            completed(value, error)

        result = _Result(finish)
        self._requests.add(result)
        start_request(lambda: self.host.facade.shadow_record(query), result)

    def refresh(self) -> None:
        if self._inflight:
            self._again = True
            return
        self._inflight = True
        self._serial += 1
        serial = self._serial

        def completed(value, error):
            self._inflight = False
            if serial == self._serial:
                if error is None:
                    self.render_view(value)
                else:
                    self.state_line.setText(ui_text('shadow.load_failed'))
            if self._again:
                self._again = False
                self.refresh()

        self._submit(ShadowQuery(self.strategy_id, self.selected[1] if self.selected else None), completed)

    def _selected_row(self) -> None:
        items = self.table.selectedItems()
        chosen = None
        if items and self.view is not None:
            row = (*self.view.today, *self.view.comparisons)[items[0].row()]
            chosen = _identity(row), _day_of(row)
        if chosen != self.selected:
            self.selected = chosen
            self._render_minutes()
            self.refresh()

    def export_csv(self) -> None:
        strategy_id = self.strategy_id
        path = self.choose_path(f'shadow_{strategy_id}.csv')
        if not path:
            return

        def completed(value, error):
            if error is None and write_file(path, csv_text(value)):
                self.export_status.setText(ui_text('shadow.export_done').format(len(value.today) + len(value.comparisons)))
            else:
                self.export_status.setText(ui_text('shadow.export_failed'))

        self._submit(ShadowQuery(strategy_id, all_rows=True), completed)

    # ---- Display.

    def _clear(self) -> None:
        for label in (self.state_line, self.summary, self.threshold, self.simulated, self.export_status):
            label.setText('')
        self.table.setRowCount(0)
        self.export.setEnabled(False)
        self._render_minutes()

    def render_view(self, view) -> None:
        if view.strategy_id != self.strategy_id:
            return
        self.view = view
        state = ui_text('shadow.state_' + view.state.lower())
        if view.code:
            state += ' · ' + reason_text(view.code)
        self.state_line.setText(ui_text('shadow.state_line').format(state))
        rate = ui_text('shadow.none') if view.match_rate is None else f'{view.match_rate * 100:.0f}%'
        gap = ui_text('shadow.none') if view.mean_price_gap is None else ui_text('shadow.points_value').format(f'{view.mean_price_gap:+.1f}')
        both = view.model_net_pnl is not None and view.shadow_net_pnl is not None
        self.summary.setText(
            ui_text('shadow.summary').format(
                view.observed_days,
                view.unobserved_days,
                view.trade_count,
                rate,
                gap,
                _signed(view.model_net_pnl),
                _signed(view.shadow_net_pnl),
                _signed(view.shadow_net_pnl - view.model_net_pnl) if both else ui_text('shadow.none'),
            )
        )
        days = (
            ui_text('shadow.days_short').format(view.observed_days, OBSERVED_DAYS_NEEDED)
            if view.observed_days < OBSERVED_DAYS_NEEDED
            else ui_text('shadow.days_enough').format(view.observed_days)
        )
        trades = (
            ui_text('shadow.trades_short').format(view.trade_count, CLOSED_TRADES_NEEDED)
            if view.trade_count < CLOSED_TRADES_NEEDED
            else ui_text('shadow.trades_enough').format(view.trade_count)
        )
        self.threshold.setText(days + '\n' + trades)
        self.simulated.setText(ui_text('shadow.simulated_' + view.simulated.lower()))
        rows = (*view.today, *view.comparisons)
        self.export.setEnabled(bool(rows))
        self._render_rows(rows)
        self._render_minutes()

    def _render_rows(self, rows) -> None:
        table = self.table
        across, down_by = table.horizontalScrollBar().value(), table.verticalScrollBar().value()
        up, down = self.host.colours(self.host)
        table.blockSignals(True)  # rewriting the rows is not a choice of the user
        with measured_once(table):
            table.setRowCount(len(rows))
            chosen = None
            for index, row in enumerate(rows):
                gap = row.price_gap_points
                for column, text in enumerate(_cells(row)):
                    item = table.item(index, column)
                    if item is None:
                        item = QTableWidgetItem()
                        table.setItem(index, column, item)
                    item.setText(text)
                    item.setToolTip(text)
                    colour = (up if gap < 0 else down) if column == 5 and gap else ''
                    item.setData(Qt.ItemDataRole.ForegroundRole, QColor(colour) if colour else None)
                if self.selected is not None and _identity(row) == self.selected[0]:
                    chosen = index
        if chosen is None:
            self.selected = None
            table.clearSelection()
            table.setCurrentItem(None)
        elif not table.item(chosen, 0).isSelected():
            table.selectRow(chosen)
        table.blockSignals(False)
        table.horizontalScrollBar().setValue(across)
        table.verticalScrollBar().setValue(down_by)
        table.viewport().update()

    def _render_minutes(self) -> None:
        day = self.selected[1] if self.selected else None
        differences = self.view.differences if self.view is not None and self.view.differences_date == day else ()
        if day is None:
            self.minutes_title.setText(ui_text('shadow.hint') if self.table.rowCount() else ui_text('shadow.empty'))
        elif differences:
            self.minutes_title.setText(ui_text('shadow.minutes_title').format(day.isoformat()))
        else:
            self.minutes_title.setText(ui_text('shadow.minutes_same').format(day.isoformat()))
        self.minutes.setVisible(bool(differences))
        scrolled = self.minutes.verticalScrollBar().value()
        with measured_once(self.minutes):
            self.minutes.setRowCount(len(differences))
            for index, row in enumerate(differences):
                if row.incomplete:
                    note = 'shadow.minute_incomplete'
                elif not row.live:
                    note = 'shadow.minute_missing_live'
                elif not row.stored:
                    note = 'shadow.minute_missing_stored'
                else:
                    note = 'shadow.minute_differs'
                prices = ['/'.join(_number(value) for value in values) if values else ui_text('shadow.none') for values in (row.live, row.stored)]
                for column, text in enumerate((_clock(row.minute), *prices, ui_text(note))):
                    self.minutes.setItem(index, column, QTableWidgetItem(text))
        self.minutes.verticalScrollBar().setValue(scrolled)
