"""執行對照 of one research strategy: what the shadow record saw against what the model computes. Display and export only.

A refresh keeps the selected row, the scroll positions and the focus: rows are rewritten in place.
"""

import csv
from io import StringIO
import logging

from PySide6.QtCore import QIODevice, QSaveFile, Qt, Signal
from PySide6.QtGui import QColor
from PySide6.QtWidgets import QFileDialog, QHBoxLayout, QHeaderView, QLabel, QSizePolicy, QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget

from desktop_app.features.trading.market_watch import PendingRequests, _Result, request_error_text, start_request
from desktop_app.features.trading.page_help import HelpText
from desktop_app.features.trading.trading_page_widgets import EmptyTableState
from desktop_app.features.trading.widgets import button, measured_once
from desktop_app.strings.catalog import ui_text
from quantlab.trading.application.shadow_contracts import ShadowQuery
from quantlab.trading.domain.models import Environment, Market

logger = logging.getLogger(__name__)
# The judgement thresholds of the specification: a starting point, not a statistical guarantee.
OBSERVED_DAYS_NEEDED = 20
CLOSED_TRADES_NEEDED = 60
_VISIBLE_ROWS = 4  # of two lines each: the header stays in sight in the smallest window
_OPEN_MINUTE = 8 * 60 + 45
# Four columns of two lines fit the narrow column of the market page; everything else of a trade is in its details.
_COLUMNS = ('col_day', 'col_seen', 'col_gap', 'col_outcome')
_GAP_COLUMN = _COLUMNS.index('col_gap')
_NUMBER_COLUMNS = (_COLUMNS.index('col_seen'), _GAP_COLUMN)
_OUTCOME_COLUMN = _COLUMNS.index('col_outcome')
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
    'shadow_previous_day_missing',
    'shadow_history_incomplete',
    'shadow_previous_day_incomplete',
    'shadow_history_changed',
    'shadow_clock_behind',
    'shadow_store_damaged',
    'journal_failed',
    'kline_store_unavailable',
    'kline_store_checking',
    'shadow_failed',
    'settlement_days_unavailable',
)
_NOT_CONNECTED = 'market_data_not_connected'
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
# The words of the table where the usual ones do not fit on one line; the details and the export keep the usual ones.
_SHORT_EXIT_KEYS = _EXIT_KEYS | {
    'rule_exit': 'shadow.short_rule_exit',
    'settlement_forced_close': 'shadow.short_settlement',
    'skipped_session_exit': 'shadow.short_skipped',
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


def _unknown(code: str, words: str = 'shadow.unknown') -> str:
    logger.warning('shadow record code without words: %s', code)
    return ui_text(words)


def _known(keys: dict, value: str, unknown: str = 'shadow.unknown') -> str:
    """'' stays '': a trade that has not left has no reason yet."""
    key = keys.get(value)
    return ui_text(key) if key else _unknown(value, unknown) if value else ''


def _exit_reason(reason: str, words: dict = _EXIT_KEYS) -> str:
    return _known(words, reason, 'shadow.unknown_reason')


def reason_text(code: str) -> str:
    return ui_text('shadow.reason_' + code) if code in _REASONS else _unknown(code)


def _date(day) -> str:
    return day.strftime('%Y/%m/%d')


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
    if value is None:
        return ui_text('shadow.none')
    return f'{value:+,.0f}' if round(value) else '0'


def _gap_text(value, unit: str, spec: str = ',.0f') -> str:
    """In words, not by a sign: a positive gap is a worse price, the opposite of a profit."""
    if value is None:
        return ui_text('shadow.none')
    amount = format(abs(value), spec)
    text = ui_text(unit).format(amount)
    if not float(amount.replace(',', '')):
        return text
    return ui_text('shadow.worse' if value > 0 else 'shadow.better').format(text)


def _result_text(result: str) -> str:
    return ui_text('shadow.result_' + result.lower())


def _fill(minute: int | None, price) -> str:
    return ui_text('shadow.none') if price is None else ui_text('shadow.fill').format(_clock(minute), _number(price))


def _bar_text(values: tuple) -> str:
    """Open and high above low and close."""
    if not values:
        return ui_text('shadow.none')
    texts = [_number(value) for value in values]
    return '/'.join(texts[:2]) + '\n' + '/'.join(texts[2:])


def _identity(row) -> tuple:
    return row.trade_date, row.leg, row.side


def _day_of(row):
    """The day whose minutes explain the row: the exit's, when the two entries agree."""
    if row.exit_date is None or row.model_entry_minute != row.shadow_entry_minute:
        return row.trade_date
    return row.exit_date


def _outcome(row, words: dict) -> str:
    return _result_text(row.result) + '\n' + (_exit_reason(row.reason, words) or ui_text('shadow.none'))


def _cells(row) -> tuple[str, ...]:
    gap = ui_text('shadow.none')
    if row.price_gap_points is not None:
        gap = _gap_text(row.price_gap_points, 'shadow.points_value') + '\n' + _gap_text(row.price_gap_twd, 'shadow.money_value')
    return (
        row.trade_date.strftime('%m/%d') + '\n' + _side_text(row.side),
        _fill(row.shadow_entry_minute, row.shadow_entry_price) + '\n' + _fill(row.shadow_exit_minute, row.shadow_exit_price),
        gap,
        _outcome(row, _SHORT_EXIT_KEYS),
    )


def _detail_text(row) -> str:
    """Everything of one trade that the table has no room for."""
    day = _date(row.trade_date)
    if row.exit_date is not None and row.exit_date != row.trade_date:
        day += ' → ' + _date(row.exit_date)
    return ui_text('shadow.detail').format(
        day,
        _side_text(row.side),
        _known(_LEG_KEYS, row.leg),
        _fill(row.model_entry_minute, row.model_entry_price),
        _fill(row.model_exit_minute, row.model_exit_price),
        _fill(row.shadow_entry_minute, row.shadow_entry_price),
        _fill(row.shadow_exit_minute, row.shadow_exit_price),
        _number(row.entry_delay_seconds, '.1f'),
        _number(row.exit_delay_seconds, '.1f'),
        _gap_text(row.price_gap_points, 'shadow.points_value'),
        _gap_text(row.price_gap_twd, 'shadow.money_value'),
        _exit_reason(row.reason) or ui_text('shadow.none'),
    )


_CSV_COLUMNS = (
    ('shadow.col_date', lambda row: row.trade_date.isoformat()),
    ('shadow.col_result', lambda row: _result_text(row.result)),
    ('shadow.col_side', lambda row: _side_text(row.side)),
    ('shadow.csv_leg', lambda row: _known(_LEG_KEYS, row.leg)),
    ('shadow.col_reason', lambda row: _exit_reason(row.reason)),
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
    ('shadow.csv_gap_points', lambda row: row.price_gap_points),  # positive: worse, as the header says
    ('shadow.csv_gap_money', lambda row: row.price_gap_twd),
    ('shadow.csv_entry_delay', lambda row: row.entry_delay_seconds),
    ('shadow.csv_exit_delay', lambda row: row.exit_delay_seconds),
)


def _offline(view) -> bool:
    """The answer of a program that keeps no record because no quotes are connected; not a record that cannot be read."""
    return not view.version and view.state == 'OFFLINE'


def _cell_text(value):
    """A spreadsheet runs a text that starts like a formula; numbers stay numbers."""
    if value is None:
        return ''
    return "'" + value if isinstance(value, str) and value.startswith(('=', '+', '-', '@', '\t', '\r')) else value


def csv_text(view) -> str:
    """Every comparison the view carries, the days not compared yet first. A spreadsheet reads it as UTF-8."""
    out = StringIO()
    writer = csv.writer(out, lineterminator='\r\n')
    writer.writerow([*(ui_text(key) for key, _ in _CSV_COLUMNS), ui_text('shadow.csv_version')])
    for row in (*view.today, *view.comparisons):
        writer.writerow([_cell_text(value) for value in (*(read(row) for _, read in _CSV_COLUMNS), view.version)])
    return '\ufeff' + out.getvalue()


def write_file(path: str, text: str) -> bool:
    """All of the file or none of it."""
    file = QSaveFile(path)
    if not file.open(QIODevice.OpenModeFlag.WriteOnly):
        return False
    file.write(text.encode('utf-8'))
    return file.commit()


class ShadowPanel(QWidget):
    settings_requested = Signal()  # the window decides how its settings are opened

    def __init__(self, host, parent=None):
        super().__init__(parent)
        self.host = host
        self.strategy_id = 'ES10'
        self.selected = None  # the identity of the selected row and the day whose minutes it asks for
        self.view = None  # the last view that was read
        self._failed = False  # the newest read gave nothing
        self._requests, self._serial, self._inflight, self._again = PendingRequests(), 0, False, False
        self.destroyed.connect(self._requests.cancel)
        self.setObjectName('shadow_panel')
        self.setAccessibleName(ui_text('shadow.panel_name'))

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(4)
        title = self._label('shadow_title')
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
            label = self._label(name)
            setattr(self, attribute, label)
            layout.addWidget(label)
        self.note = HelpText(ui_text('shadow.note_short'), ui_text('shadow.note'), 'shadow_note')  # next to the prices it speaks of
        layout.addWidget(self.note)
        self.table = self._table('shadow_trades', 'shadow.table_name', _COLUMNS)
        self.empty = EmptyTableState(self.table, '', lambda: self.settings_requested.emit())
        self.empty.next.setText(ui_text('shadow.open_settings'))
        self.empty.next.setAccessibleName(ui_text('shadow.open_settings'))
        self.table.itemSelectionChanged.connect(self._selected_row)
        layout.addWidget(self.table)
        self.detail = self._label('shadow_detail')
        layout.addWidget(self.detail)
        self.minutes_title = self._label('shadow_minutes_title')
        layout.addWidget(self.minutes_title)
        self.minutes = self._table('shadow_minutes', 'shadow.minutes_name', _MINUTE_COLUMNS)
        layout.addWidget(self.minutes)
        buttons = QHBoxLayout()
        self.export = button('shadow.export', 'shadow_export')
        self.export.clicked.connect(self.export_csv)
        buttons.addWidget(self.export)
        self.export_status = self._label('shadow_export_status')
        buttons.addWidget(self.export_status, 1)
        layout.addLayout(buttons)
        self.choose_path = lambda default: QFileDialog.getSaveFileName(self, ui_text('shadow.export_title'), default, ui_text('shadow.export_filter'))[0]
        self._clear()

    @staticmethod
    def _label(name: str) -> QLabel:
        """No accessible name of its own: a screen reader reads what the label says."""
        label = QLabel()
        label.setObjectName(name)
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
        table.setTabKeyNavigation(False)  # Tab leaves the table; the arrows move in it
        header = table.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(len(columns) - 1, QHeaderView.ResizeMode.Stretch)  # the words wrap in what is left
        header.setMinimumSectionSize(36)
        table.verticalHeader().hide()
        table.verticalHeader().setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        table.setMinimumWidth(220)
        line = table.fontMetrics().height()
        table.setMinimumHeight((_VISIBLE_ROWS + 1) * (2 * line + 8))  # the rows and the header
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
                    self._unread()
                    self.state_line.setText(request_error_text(error, 'shadow.load_failed'))
            if self._again:
                self._again = False
                self.refresh()

        self._submit(ShadowQuery(self.strategy_id, self.selected[1] if self.selected else None), completed)

    def _selected_row(self) -> None:
        items = self.table.selectedItems()
        chosen = None
        if items and self.view is not None:
            row = self._rows()[items[0].row()]
            chosen = _identity(row), _day_of(row)
        if chosen != self.selected:
            self.selected, self._failed = chosen, False  # the read that follows answers for this row
            self._render_detail()
            self._render_minutes()
            self.refresh()

    def export_csv(self) -> None:
        strategy_id = self.strategy_id
        path = self.choose_path(f'shadow_{strategy_id}.csv')
        if not path:
            return

        def completed(value, error):
            text = self._exported(path, value, error)
            if strategy_id == self.strategy_id:  # not under the figures of another strategy
                self.export_status.setText(text)

        self._submit(ShadowQuery(strategy_id, all_rows=True), completed)

    @staticmethod
    def _exported(path: str, value, error) -> str:
        """Nothing is written over an earlier file unless there is something to write."""
        if error is not None or not value.version:
            return ui_text('shadow.export_offline' if error is None and _offline(value) else 'shadow.export_unread')
        if not (value.today or value.comparisons):
            return ui_text('shadow.export_empty')
        if not write_file(path, csv_text(value)):
            return ui_text('shadow.export_failed')
        return ui_text('shadow.export_done').format(len(value.today) + len(value.comparisons))

    # ---- Display.

    def _rows(self) -> tuple:
        return (*self.view.today, *self.view.comparisons) if self.view is not None else ()

    def _clear(self) -> None:
        self._failed = False
        for label in (self.state_line, self.summary, self.threshold, self.simulated, self.export_status, self.detail):
            label.setText('')
        self.detail.setVisible(False)
        self.table.setRowCount(0)
        self.export.setEnabled(False)
        self._render_empty()
        self._render_minutes()

    def _unread(self, code: str = '', offline: bool = False) -> None:
        """The record gave nothing. What was read before stays as it was; without that there are no figures, not zeros."""
        self._failed = True
        text = ui_text('shadow.state_line').format(ui_text('shadow.state_offline')) if offline else ui_text('shadow.load_failed')
        self.state_line.setText(text + ' · ' + reason_text(code) if code else text)
        if self.view is None:
            self.summary.setText(ui_text('shadow.none'))
        self._render_empty(offline or code == _NOT_CONNECTED)  # also after an answer without rows, which says nothing of now
        self._render_minutes()

    def _render_empty(self, offline: bool = False) -> None:
        """Where the rows would be: why there are none and what to do about it."""
        if self.view is None and not self._failed:
            text = 'shadow.loading'
        else:
            text = 'shadow.empty_offline' if offline else 'shadow.empty_failed' if self._failed else 'shadow.empty'
        self.empty.reason.setText(ui_text(text))
        self.empty.reason.setAccessibleName(ui_text(text))
        self.empty.next.setVisible(offline)
        self.empty.setVisible(not self.table.rowCount())
        for label in (self.threshold, self.simulated):
            label.setVisible(bool(label.text()))  # nothing read: no gap where the lines would be

    def _simulated_text(self, simulated: str) -> str:
        if simulated != 'UNSUPPORTED':
            return ui_text('shadow.simulated_' + simulated.lower())
        state = self.host.state
        if state.environment is Environment.BROKER_SIMULATION and not state.accounts:
            return ui_text('shadow.simulated_accounts_unread')  # an empty list says nothing about the accounts there are
        has_futures = any(account.market is Market.INDEX_FUTURE and account.environment is Environment.BROKER_SIMULATION for account in state.accounts)
        # The accounts listed are the ones the user has chosen; there may well be a futures account besides them.
        if state.environment is Environment.BROKER_SIMULATION and not has_futures:
            return ui_text('shadow.simulated_not_chosen')
        return ui_text('shadow.simulated_unsupported')

    def render_view(self, view) -> None:
        if view.strategy_id != self.strategy_id:
            return
        if not view.version:  # the answer of a record that could not be read
            self._unread(view.code, _offline(view))
            return
        self.view, self._failed = view, False
        state = ui_text('shadow.state_' + view.state.lower())
        if view.code:
            state += ' · ' + reason_text(view.code)
        self.state_line.setText(ui_text('shadow.state_line').format(state))
        rate = ui_text('shadow.none') if view.match_rate is None else f'{view.match_rate * 100:.0f}%'
        both = view.model_net_pnl is not None and view.shadow_net_pnl is not None
        self.summary.setText(
            ui_text('shadow.summary').format(
                view.observed_days,
                view.unobserved_days,
                view.trade_count,
                rate,
                _gap_text(view.mean_price_gap, 'shadow.points_value', '.1f'),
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
        self.simulated.setText(self._simulated_text(view.simulated))
        rows = self._rows()
        self.export.setEnabled(bool(rows))
        asked = self.selected
        self._render_rows(rows)
        self._render_empty(view.state == 'OFFLINE' or view.code == _NOT_CONNECTED)
        self._render_detail()
        self._render_minutes()
        if asked is not None and self.selected is not None and self.selected != asked:
            self.refresh()  # the trade left on another day: the minutes of that day are the ones to show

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
                    item.setToolTip(_outcome(row, _EXIT_KEYS) if column == _OUTCOME_COLUMN else text)
                    colour = (up if gap < 0 else down) if column == _GAP_COLUMN and gap else ''  # a better price as a profit
                    item.setData(Qt.ItemDataRole.ForegroundRole, QColor(colour) if colour else None)
                    if column in _NUMBER_COLUMNS:
                        item.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
                if self.selected is not None and _identity(row) == self.selected[0]:
                    chosen = index
                    self.selected = _identity(row), _day_of(row)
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

    def _render_detail(self) -> None:
        row = next((row for row in self._rows() if self.selected and _identity(row) == self.selected[0]), None)
        self.detail.setText('' if row is None else _detail_text(row))
        self.detail.setVisible(row is not None)

    def _minutes_heading(self, day, differences: tuple) -> str:
        if day is None:
            return ui_text('shadow.hint') if self.table.rowCount() else ''  # without rows the table itself says why
        if self.view.differences_date != day:
            return ui_text('shadow.minutes_unread' if self._failed else 'shadow.minutes_loading').format(_date(day))
        return ui_text('shadow.minutes_title' if differences else 'shadow.minutes_same').format(_date(day))

    def _render_minutes(self) -> None:
        day = self.selected[1] if self.selected else None
        differences = self.view.differences if self.view is not None and self.view.differences_date == day else ()
        self.minutes_title.setText(self._minutes_heading(day, differences))
        self.minutes_title.setVisible(bool(self.minutes_title.text()))
        # Shown for as long as a row is chosen, so that choosing another does not move the page.
        self.minutes.setVisible(day is not None)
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
                prices = [_bar_text(values) for values in (row.live, row.stored)]
                for column, text in enumerate((_clock(row.minute), *prices, ui_text(note))):
                    item = QTableWidgetItem(text)
                    item.setToolTip(text)
                    if column in (1, 2):
                        item.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
                    self.minutes.setItem(index, column, item)
        self.minutes.verticalScrollBar().setValue(scrolled)
