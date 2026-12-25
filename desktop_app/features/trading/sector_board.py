"""Sector board tab: ranking, members and a stock detail. Reads views only; no trading, no market math."""

from dataclasses import replace
from decimal import Decimal
from time import monotonic
from zoneinfo import ZoneInfo

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QColor, QPalette
from PySide6.QtWidgets import (
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QMenu,
    QPushButton,
    QSizePolicy,
    QSplitter,
    QTableWidget,
    QVBoxLayout,
    QWidget,
)

from desktop_app.features.trading.market_terminal_rows import state_label
from desktop_app.features.trading.market_terminal_widgets import QuoteItem
from desktop_app.features.trading.market_quota_notice import board_tip, traffic_text
from desktop_app.features.trading.market_watch import PendingRequests, _Result, request_error_text, start_request
from desktop_app.features.trading.market_watch_rows import series_bars
from desktop_app.features.trading.order_book_panel import OrderBookPanel
from desktop_app.features.trading.widgets import measured_once
from desktop_app.features.trading.series_reader import SERIES_RESYNC_SECONDS, SERIES_TAIL_BARS as SERIES_TAIL_BARS, read_series as _detail_series
from desktop_app.strings.catalog import ui_text
from quantlab.trading.application.sector_contracts import SectorGroupsCommand, SectorQuery

_TAIPEI = ZoneInfo('Asia/Taipei')
REFRESH_MS = 2000
FLASH_TINT, LIGHT_TINT = 96, 32  # opacity of 255: the table shows through, so the text stays readable on a light and on a dark one
FILTERS = (('all', 'sector.filter_all'), ('INDUSTRY', 'sector.filter_industry'), ('CONCEPT', 'sector.filter_concept'))
PERIODS = (
    ('1m', 'terminal.period_1m'),
    ('5m', 'terminal.period_5m'),
    ('15m', 'terminal.period_15m'),
    ('1d', 'terminal.period_1d'),
    ('1w', 'terminal.period_1w'),
)
RANK_COLUMNS = ('group', 'kind', 'pct', 'breadth', 'limit_up', 'amount', 'share', 'share_vs', 'count')
MEMBER_COLUMNS = ('code', 'name', 'price', 'change', 'ratio', 'amount', 'side')


def percent_text(value, signed=True):
    return ui_text('sector.no_value') if value is None else format(value, '+.2f' if signed else '.2f') + '%'


def amount_text(value):
    return ui_text('sector.amount_eok').format(format(Decimal(value) / Decimal(10**8), '.1f'))


def alert_text(alert):
    """Same wording as the alert log entry for the same event."""
    eok = Decimal(10**8)
    when = alert.at.astimezone(_TAIPEI).strftime('%H:%M')
    if alert.kind == 'FLOW':
        word = ui_text('alert.sector_flow_buy') if alert.direction == 'UP' else ui_text('alert.sector_flow_sell')
        return ui_text('alert.event.sector_flow').format(
            when,
            alert.group_name,
            '',
            word,
            alert.baseline,
            f'{Decimal(alert.amount) / eok:.1f}',
            f'{Decimal(alert.detail) / eok:.1f}',
            alert.monitored,
            alert.members,
        )
    words = {'UP': ui_text('alert.sector_dir_up'), 'DOWN': ui_text('alert.sector_dir_down'), 'NEUTRAL': ''}
    return ui_text('sector.alert_burst_text').format(
        when, alert.group_name, words[alert.direction], f'{Decimal(alert.amount) / eok:.1f}', f'{Decimal(alert.baseline) / eok:.1f}', f'{alert.ratio:.1f}'
    )


def share_versus(share, baseline):
    """Today's cumulative share as a multiple of the same-time average of earlier days: (text, sort value, colour, tip)."""
    if share is None or baseline is None:
        return ui_text('sector.no_value'), None, None, None
    ratio = (share * 10000 / baseline.share_bps).quantize(Decimal('0.1'))
    if baseline.days >= 5:
        return ui_text('sector.share_vs_value').format(ratio), ratio, None, None
    return ui_text('sector.share_vs_partial').format(ratio, baseline.days), ratio, None, None


def _tint(colour, opacity):
    tint = QColor(colour)
    tint.setAlpha(opacity)
    return tint


def clock_text(moment):
    return moment.astimezone(_TAIPEI).strftime('%H:%M:%S')


def _table(name, headers, stretch=0, name_width=112):
    table = QTableWidget(0, len(headers))
    table.setObjectName(name)
    table.setAccessibleName(name)
    table.setHorizontalHeaderLabels(headers)
    table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
    table.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
    table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
    table.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
    header = table.horizontalHeader()
    header.setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
    header.setSectionResizeMode(stretch, QHeaderView.ResizeMode.Interactive)
    header.resizeSection(stretch, name_width)
    header.setMinimumSectionSize(30)
    header.setSortIndicatorShown(True)
    table.verticalHeader().hide()
    return table


class SectorBoardWidget(QWidget):
    def __init__(self, facade, chart, parent=None, *, colours=None, style=None, open_in_watch=None, add_to_watch=None, chart_labels=None):
        super().__init__(parent)
        self.chart_labels = chart_labels or (lambda key: ('', ''))  # source and state of the trades of one instrument
        self._history_only = self._detail_failed = False
        self.facade, self.chart, self.style = facade, chart, style
        self.open_in_watch, self.add_to_watch = open_in_watch, add_to_watch
        self.colours = colours or (lambda widget: ('#c62828', '#16803c'))
        self.setObjectName('sector_board')
        self.setAccessibleName(ui_text('sector.tab_board'))
        self.filter, self.group_id, self.stock_id, self.period = 'all', '', '', '1m'
        self.rank_sort, self.member_sort = (2, Qt.SortOrder.DescendingOrder), (3, Qt.SortOrder.DescendingOrder)
        self.view = None
        self._requests, self._loading, self._detail_loading, self._selecting, self._again = PendingRequests(), False, None, False, False
        self._detail_cache = None  # (key, period, (page, bars), monotonic time of the last whole read)
        self._detail_conflict = False
        self.destroyed.connect(self._requests.cancel)
        self._wanted = ''
        self._flash, self._seen_alerts, self._alerts_primed = {}, set(), False
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        top = QHBoxLayout()
        self.filter_buttons = {}
        for key, text in FILTERS:
            item = QPushButton(ui_text(text))
            item.setObjectName('sector_filter_' + key)
            item.setAccessibleName(ui_text(text))
            item.setCheckable(True)
            item.setChecked(key == 'all')
            item.clicked.connect(lambda checked=False, selected=key: self.set_filter(selected))
            self.filter_buttons[key] = item
            top.addWidget(item)
        self.edit_button = QPushButton(ui_text('sector.edit_button'))
        self.edit_button.setObjectName('sector_edit_button')
        self.edit_button.setAccessibleName(ui_text('sector.edit_button'))
        self.edit_button.clicked.connect(lambda checked=False: self.open_editor())
        top.addWidget(self.edit_button)
        self.settings_button = QPushButton(ui_text('sector.alert_settings'))
        self.settings_button.setObjectName('sector_settings_button')
        self.settings_button.setAccessibleName(ui_text('sector.alert_settings'))
        self.settings_button.clicked.connect(lambda checked=False: self.open_settings())
        top.addWidget(self.settings_button)
        self.replay_button = QPushButton(ui_text('sector.replay_button'))
        self.replay_button.setAccessibleName(ui_text('sector.replay_button'))
        self.replay_button.setToolTip(ui_text('sector.replay_tip'))
        self.replay_button.clicked.connect(lambda checked=False: self.open_replay())
        top.addWidget(self.replay_button)
        self.status = QLabel(ui_text('sector.offline'))
        self.status.setObjectName('sector_status')
        self.status.setAccessibleName(ui_text('sector.tab_board'))
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        self.status.setWordWrap(True)  # a long line wraps beside the buttons instead of widening the page
        self.status.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.status.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        top.addWidget(self.status, 1)
        root.addLayout(top)
        splitter = QSplitter(Qt.Orientation.Horizontal)
        splitter.setChildrenCollapsible(False)
        self.rank = _table('sector_rank', [ui_text('sector.col_' + name) for name in RANK_COLUMNS])
        self.rank.setAccessibleName(ui_text('sector.rank_title'))
        self.rank.horizontalHeaderItem(RANK_COLUMNS.index('share_vs')).setToolTip(ui_text('sector.share_vs_tip'))
        self.rank.itemClicked.connect(lambda item: self.select_group(self.rank.item(item.row(), 0).data(Qt.ItemDataRole.UserRole)))
        self.rank.horizontalHeader().sectionClicked.connect(lambda column: self._sort(self.rank, 'rank_sort', column))
        self.members = _table(
            'sector_members',
            [ui_text('sector.col_' + name) for name in ('code', 'name', 'price', 'change', 'ratio', 'member_amount', 'side')],
            stretch=1,
            name_width=70,
        )
        self.members.setAccessibleName(ui_text('sector.members_title'))
        self.members.itemClicked.connect(lambda item: self.select_stock(self.members.item(item.row(), 0).data(Qt.ItemDataRole.UserRole)))
        self.members.horizontalHeader().sectionClicked.connect(lambda column: self._sort(self.members, 'member_sort', column))
        self.members.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.members.customContextMenuRequested.connect(self._member_menu)
        self.members_hint = QLabel(ui_text('sector.pick_group'))
        self.members_hint.setObjectName('sector_members_hint')
        self.members_hint.setAccessibleName(ui_text('sector.members_title'))
        self.members_hint.setWordWrap(True)
        members_box = QWidget()
        members_layout = QVBoxLayout(members_box)
        members_layout.setContentsMargins(0, 0, 0, 0)
        self.members_title = QLabel(ui_text('sector.members_title'))
        self.members_title.setObjectName('sector_members_title')
        self.members_title.setAccessibleName(ui_text('sector.members_title'))
        self.members_title.setTextFormat(Qt.TextFormat.PlainText)
        self.members_title.setWordWrap(True)
        members_layout.addWidget(self.members_title)
        members_layout.addWidget(self.members_hint)
        members_layout.addWidget(self.members, 1)
        detail = QWidget()
        detail_layout = QVBoxLayout(detail)
        detail_layout.setContentsMargins(0, 0, 0, 0)
        self.detail_title = QLabel(ui_text('sector.pick_stock'))
        self.detail_title.setObjectName('sector_detail_title')
        self.detail_title.setAccessibleName(ui_text('sector.detail_title'))
        self.detail_title.setTextFormat(Qt.TextFormat.PlainText)
        detail_layout.addWidget(self.detail_title)
        periods = QHBoxLayout()
        self.period_buttons = {}
        for key, text in PERIODS:
            item = QPushButton(ui_text(text))
            item.setObjectName('sector_period_' + key)
            item.setAccessibleName(ui_text(text))
            item.setCheckable(True)
            item.setChecked(key == self.period)
            item.clicked.connect(lambda checked=False, selected=key: self.select_period(selected))
            self.period_buttons[key] = item
            periods.addWidget(item)
        periods.addStretch()
        detail_layout.addLayout(periods)
        chart.setObjectName('sector_chart')
        chart.setAccessibleName(ui_text('sector.detail_title'))
        chart.setMinimumSize(100, 90)
        self.order_book = OrderBookPanel()
        self.order_book.clear(ui_text('sector.pick_stock'))
        column = QSplitter(Qt.Orientation.Vertical)
        column.setChildrenCollapsible(False)
        column.addWidget(chart)
        column.addWidget(self.order_book)
        column.setStretchFactor(0, 2)
        column.setStretchFactor(1, 3)
        detail_layout.addWidget(column, 1)
        for part in (self.rank, members_box, detail):
            splitter.addWidget(part)
        splitter.setSizes((580, 290, 310))
        root.addWidget(splitter, 1)
        self.alert_list = QListWidget()
        self.alert_list.setObjectName('sector_alert_list')
        self.alert_list.setAccessibleName(ui_text('sector.alerts_title'))
        self.alert_list.setMaximumHeight(140)
        self.alert_list.itemClicked.connect(lambda item: self.select_group(item.data(Qt.ItemDataRole.UserRole)))
        self.alert_list.hide()
        root.addWidget(self.alert_list)
        self.alert_bar = QPushButton(ui_text('sector.alerts_none'))
        self.alert_bar.setObjectName('sector_alert_bar')
        self.alert_bar.setAccessibleName(ui_text('sector.alerts_title'))
        self.alert_bar.setToolTip(ui_text('sector.alerts_expand'))
        self.alert_bar.clicked.connect(lambda checked=False: self.toggle_alerts())
        root.addWidget(self.alert_bar)
        self.timer = QTimer(self)
        self.timer.setInterval(REFRESH_MS)
        self.timer.timeout.connect(self.refresh)

    # --- async plumbing -------------------------------------------------
    def _submit(self, operation, completed):
        def finish(value, error):
            self._requests.discard(result)
            completed(value, error)

        result = _Result(finish)
        self._requests.add(result)
        start_request(operation, result)

    def showEvent(self, event):
        super().showEvent(event)
        self.timer.start()
        self.refresh()

    def hideEvent(self, event):
        super().hideEvent(event)
        self.timer.stop()

    # --- data -------------------------------------------------------------
    def refresh(self):
        if self._loading:
            self._again = True
            return
        self._loading = True
        group = self.group_id

        def completed(value, error):
            self._loading = False
            if error is not None:
                self.render_failure(request_error_text(error, 'sector.error'))
            elif group == self.group_id:
                self.render_board(value)
            if self._again:
                self._again = False
                self.refresh()

        self._submit(lambda: self.facade.sector_board(SectorQuery(group)), completed)
        self._refresh_detail()

    def _refresh_detail(self):
        if not self.stock_id or self._selecting or self._detail_loading == (self.stock_id, self.period):
            return
        key, period = self.stock_id, self.period
        self._detail_loading = (key, period)

        cache = self._detail_cache
        fresh = cache is not None and cache[:2] == (key, period) and monotonic() - cache[3] < SERIES_RESYNC_SECONDS
        reuse = cache[2] if fresh else None

        def fetch():
            # The market terminal's engine serves the tail only from a named snapshot, so the tail read is pinned to one.
            page, bars, whole = _detail_series(self.facade, key, period, reuse, pinned_tail=True)
            return page, bars, whole, self.facade.order_book(key)

        def completed(value, error):
            if self._detail_loading == (key, period):
                self._detail_loading = None
            conflict = getattr(error, 'code', '') == 'state_conflict' and not self._detail_conflict
            self._detail_conflict = conflict
            if conflict:  # its pages belong to an engine or a snapshot left meanwhile: read the whole again, once
                self._detail_cache = None
                self._refresh_detail()
                return
            if error is not None and key == self.stock_id:
                self._detail_cache = None
                self.order_book.clear(request_error_text(error, 'sector.error'))
                self._detail_failed = True
                self._label_chart()
            if error is None and key == self.stock_id and period == self.period:
                page, bars, whole, book = value
                self._detail_cache = (key, period, (page, bars), monotonic() if whole else cache[3])
                self._detail_failed = False
                self.chart.set_series(series_bars(replace(page, bars=bars, offset=0)))
                self._label_chart()
                self.order_book.render_view(book, *self.colours(self))

        self._submit(fetch, completed)

    # --- rendering ---------------------------------------------------------
    def _label_chart(self):
        """The state is that of the trades of this stock, never of the board; what could not be read is not called live."""
        if not self.stock_id:
            return
        source, state = self.chart_labels(self.stock_id)
        if self.view is None or self._detail_failed:
            state = state_label('UNKNOWN')
        elif self._history_only and state == state_label('UNKNOWN'):  # it may have been given a slot since
            state = ui_text('connection.failure.history_only')
        self.chart.source_label, self.chart.status_label = source, state
        self.chart.update()

    def _warn(self, on):
        """Amber status text without an inline stylesheet (theme-owned styling stays centralized)."""
        palette = self.status.palette()
        palette.setColor(QPalette.ColorRole.WindowText, QColor('#e67e22') if on else self.palette().color(QPalette.ColorRole.WindowText))
        self.status.setPalette(palette)

    def render_failure(self, text=''):
        """The engine could not be read: show that, and never keep old numbers on screen as if they were current."""
        self.view = None
        self._label_chart()
        text = text or ui_text('sector.error')
        self.status.setText(text)
        self._warn(True)
        self.rank.setRowCount(0)
        self.members.setRowCount(0)
        self.members_hint.setText(text)
        self.members_hint.show()

    def render_board(self, view):
        self.view = view
        self._label_chart()
        if view.state == 'OFFLINE':
            text, stale = ui_text('sector.offline'), False
        elif view.state == 'EMPTY':
            text, stale = ui_text('sector.empty'), False
        elif view.state == 'CLOSED':
            text, stale = ui_text('sector.closed'), False
        else:
            shown = clock_text(view.data_at) if view.data_at else ui_text('sector.no_value')
            key = 'market_quota.data_time' if view.notice == 'QUOTA_PAUSED' else 'sector.data_time'  # a paused board has no pace
            text = ui_text(key).format(shown, view.interval_seconds)
            stale = view.state == 'STALE'
            if stale:
                text += ' · ' + ui_text('sector.stale').format(view.age_seconds)
        if view.failed and not view.notice:  # the notice names the failure
            text = ui_text('sector.error') if view.state in ('OFFLINE', 'EMPTY') else text + ' · ' + ui_text('sector.refresh_failed')
        notice = traffic_text(view.notice, view.resume_at)
        if notice:
            text = notice if view.state == 'EMPTY' else text + ' · ' + notice
        self.status.setText(text)
        self.status.setToolTip(text + '\n' + board_tip(view))
        self.status.setAccessibleDescription(self.status.toolTip())
        self._warn(stale or view.failed)
        if view.state in ('OFFLINE', 'EMPTY'):
            self.rank.setRowCount(0)
            self.members.setRowCount(0)
            self.members_hint.setText(ui_text('sector.pick_group'))
            self.members_hint.show()
            return
        self._track_alerts(view)
        with measured_once(self.rank):
            self._render_rank(view)
        with measured_once(self.members):
            self._render_members(view)
        self._render_alerts(view)
        if self.style is not None:
            self.style(self)

    def _fill(self, table, rows, sort):
        column, order = sort
        known = [item for item in rows if item[1][column][1] is not None]
        unknown = [item for item in rows if item[1][column][1] is None]
        known.sort(key=lambda item: item[1][column][1], reverse=order == Qt.SortOrder.DescendingOrder)
        rows = known + unknown
        table.setSortingEnabled(False)
        table.setRowCount(len(rows))
        for row, (key, cells) in enumerate(rows):
            for column, (text, sort_value, colour, tip, *background) in enumerate(cells):
                item = QuoteItem(text, sort_value)
                item.setData(Qt.ItemDataRole.UserRole, key)
                if colour is not None:
                    item.setForeground(colour)
                if tip:
                    item.setToolTip(tip)
                if background:
                    item.setBackground(background[0])
                if column > 1:
                    item.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
                table.setItem(row, column, item)
        table.horizontalHeader().setSortIndicator(*sort)

    def _direction(self, value):
        up, down = self.colours(self)
        return QColor(up) if value is not None and value > 0 else QColor(down) if value is not None and value < 0 else None

    def _render_rank(self, view):
        rows = []
        baselines = {item.group_id: item for item in view.baselines}
        for stat in view.groups:
            if self.filter != 'all' and stat.kind != self.filter:
                continue
            breadth = Decimal(stat.up_count) / Decimal(stat.valid_count) if stat.valid_count else None
            name = (ui_text('sector.monitor_mark') + ' ' if stat.group_id in view.monitored else '') + stat.name
            name += ' · ' + ui_text('sector.few_members') if stat.valid_count and stat.valid_count < 4 else ''
            kind = ui_text('sector.kind_industry') if stat.kind == 'INDUSTRY' else ui_text('sector.kind_concept')
            rows.append(
                (
                    stat.group_id,
                    (
                        (name, stat.name, None, None),
                        (kind, stat.kind, None, None),
                        (percent_text(stat.equal_pct), stat.equal_pct, self._direction(stat.equal_pct), None),
                        (f'{stat.up_count}/{stat.valid_count}' if stat.valid_count else ui_text('sector.no_value'), breadth, None, None),
                        (str(stat.limit_up), stat.limit_up, None, None),
                        (amount_text(stat.amount), stat.amount, None, None),
                        (percent_text(stat.share * 100, signed=False) if stat.share is not None else ui_text('sector.no_value'), stat.share, None, None),
                        share_versus(stat.share, baselines.get(stat.group_id)),
                        (f'{stat.valid_count}/{stat.listed_count}', stat.valid_count, None, None),
                    ),
                )
            )
        self._fill(self.rank, rows, self.rank_sort)
        self._tint_alerted(view)
        for row in range(self.rank.rowCount()):
            if self.rank.item(row, 0).data(Qt.ItemDataRole.UserRole) == self.group_id:
                self.rank.selectRow(row)

    def _render_members(self, view):
        if not view.selected_group_id:
            self.members.setRowCount(0)
            self.members_title.setText(ui_text('sector.members_title'))
            self.members_hint.setText(ui_text('sector.pick_group'))
            self.members_hint.show()
            return
        stat = next((item for item in view.groups if item.group_id == view.selected_group_id), None)
        title = ui_text('sector.members_of').format(stat.name if stat else '')
        count = next((item for item in view.monitor_counts if item.group_id == view.selected_group_id), None)
        if count is not None:
            title += ' · ' + ui_text('sector.monitor_count').format(count.monitored, count.total)
            if count.monitored < count.total:
                title += ' · ' + ui_text('sector.monitor_limited')
        self.members_title.setText(title)
        self.members_hint.hide()
        rows = []
        for member in view.members:
            colour = self._direction(member.change_pct)
            leader = ('★' if member.is_leader else '') + member.code
            tip = ui_text('sector.leader_tip').format(clock_text(member.leader_at)) if member.is_leader and member.leader_at else None
            limit_background = (_tint(self.colours(self)[0], LIGHT_TINT),) if member.limit == 'UP' else ()
            limit_tip = ui_text('sector.limit_up_tip').format(clock_text(member.leader_at)) if member.limit == 'UP' and member.leader_at else None
            rows.append(
                (
                    member.instrument_id,
                    (
                        (leader, member.code, None, tip),
                        (member.name, member.name, None, None),
                        (format(member.price, 'f'), member.price, colour, limit_tip, *limit_background),
                        (percent_text(member.change_pct), member.change_pct, colour, None),
                        (
                            format(member.volume_ratio, '.2f') if member.volume_ratio is not None else ui_text('sector.no_value'),
                            member.volume_ratio,
                            None,
                            None,
                        ),
                        (amount_text(member.amount), member.amount, None, None),
                        (
                            f'{member.side_ratio * 100:.0f}%' if member.side_ratio is not None else ui_text('sector.no_value'),
                            member.side_ratio,
                            None,
                            None,
                        ),
                    ),
                )
            )
        self._fill(self.members, rows, self.member_sort)
        for row in range(self.members.rowCount()):
            if self.members.item(row, 0).data(Qt.ItemDataRole.UserRole) == self.stock_id:
                self.members.selectRow(row)

    # --- interaction ---------------------------------------------------------
    def _sort(self, table, attribute, column):
        previous = getattr(self, attribute)
        order = Qt.SortOrder.AscendingOrder if previous == (column, Qt.SortOrder.DescendingOrder) else Qt.SortOrder.DescendingOrder
        setattr(self, attribute, (column, order))
        if self.view is not None:
            with measured_once(table):
                self._render_rank(self.view) if table is self.rank else self._render_members(self.view)

    def _track_alerts(self, view):
        """Newly seen alerts flash their group row for 3 s, then keep a light tint until the next round."""
        now = monotonic()
        primed, self._alerts_primed = self._alerts_primed, True
        for alert in reversed(view.alerts):  # oldest first, so the newest alert of a group sets the tint
            key = (alert.at, alert.group_id, alert.kind)
            if key not in self._seen_alerts:
                self._seen_alerts.add(key)
                if primed:  # alerts that predate this window (restart, reconnect) do not flash
                    self._flash[alert.group_id] = (alert.direction, now, view.data_at)
        for group_id, (direction, seen, data_at) in tuple(self._flash.items()):
            if data_at != view.data_at and now - seen >= 3:
                del self._flash[group_id]

    def _tint_alerted(self, view):
        if not self._flash:
            return
        now = monotonic()
        up, down = self.colours(self)
        for row in range(self.rank.rowCount()):
            entry = self._flash.get(self.rank.item(row, 0).data(Qt.ItemDataRole.UserRole))
            if entry is None:
                continue
            direction, seen, _ = entry
            flashing = now - seen < 3
            tint = _tint(up if direction == 'UP' else down if direction == 'DOWN' else '#9e9e9e', FLASH_TINT if flashing else LIGHT_TINT)
            for column in range(self.rank.columnCount()):
                item = self.rank.item(row, column)
                item.setBackground(tint)
                if flashing:  # a rising figure in the rise colour would be lost on the strong tint of the same colour
                    item.setData(Qt.ItemDataRole.ForegroundRole, None)

    def _render_alerts(self, view):
        self.alert_bar.setText(alert_text(view.alerts[0]) if view.alerts else ui_text('sector.alerts_none'))
        self.alert_list.clear()
        for alert in view.alerts:
            item = QListWidgetItem(alert_text(alert))
            item.setData(Qt.ItemDataRole.UserRole, alert.group_id)
            self.alert_list.addItem(item)

    def toggle_alerts(self):
        self.alert_list.setVisible(not self.alert_list.isVisible())
        self.alert_bar.setToolTip(ui_text('sector.alerts_collapse') if self.alert_list.isVisible() else ui_text('sector.alerts_expand'))

    def open_replay(self):
        from desktop_app.features.trading.sector_replay import SectorReplayDialog

        existing = getattr(self, 'replay_dialog', None)
        if existing is not None:
            existing.raise_()
            existing.activateWindow()
            return
        dialog = SectorReplayDialog(self.facade, self._submit, self)
        dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        dialog.destroyed.connect(lambda *_: setattr(self, 'replay_dialog', None))
        self.replay_dialog = dialog
        dialog.show()

    def open_settings(self):
        from desktop_app.features.trading.sector_settings_dialog import SectorAlertSettingsDialog

        def opened(value, error):
            if error is None:
                dialog = SectorAlertSettingsDialog(self.facade, value, self._submit, self, on_saved=self.refresh)
                dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
                self.settings_dialog = dialog
                dialog.show()

        self._submit(lambda: self.facade.sector_settings(), opened)

    def _member_menu(self, point):
        item = self.members.itemAt(point)
        if item is None:
            return
        instrument_id = self.members.item(item.row(), 0).data(Qt.ItemDataRole.UserRole)
        menu = QMenu(self)
        if self.add_to_watch is not None:
            menu.addAction(ui_text('sector.menu_add_watch'), lambda: self.add_to_watch(instrument_id))
        if self.open_in_watch is not None:
            menu.addAction(ui_text('sector.menu_open_watch'), lambda: self.open_in_watch(instrument_id))
        if self.group_id and not self.group_id.startswith('industry.'):
            menu.addAction(ui_text('sector.menu_remove_member'), lambda: self.remove_member(self.group_id, instrument_id.split(':')[-1]))
        if menu.actions():
            menu.exec(self.members.viewport().mapToGlobal(point))

    def remove_member(self, group_id, code):
        facade = self.facade

        def operation():
            current = next(group for group in facade.sector_groups(SectorGroupsCommand()).groups if group.id == group_id)
            return facade.sector_groups(SectorGroupsCommand('SET_CODES', group_id, codes=tuple(value for value in current.codes if value != code)))

        self._submit(operation, lambda value, error: self.refresh())

    def open_editor(self):
        from desktop_app.features.trading.sector_editor import SectorEditor

        def operation():
            return self.facade.symbol_directory()

        def opened(value, error):
            if error is not None:
                self.status.setText(request_error_text(error, 'sector.error'))
            else:
                editor = SectorEditor(self.facade, value, self._submit, self, on_changed=self.refresh)
                editor.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
                self.editor = editor
                editor.show()

        self._submit(operation, opened)

    def set_filter(self, key):
        self.filter = key
        for name, item in self.filter_buttons.items():
            item.setChecked(name == key)
        if self.view is not None:
            self._render_rank(self.view)

    def select_group(self, group_id):
        if self.view is not None and self.filter != 'all':
            stat = next((item for item in self.view.groups if item.group_id == group_id), None)
            if stat is not None and stat.kind != self.filter:
                self.set_filter('all')  # a group hidden by the 產業/概念 filter must still be reachable from an alert
        if group_id == self.group_id:
            self._scroll_to_group()
            return
        self.group_id = group_id
        if self.view is not None:
            self._render_rank(self.view)
        self._scroll_to_group()
        self.refresh()

    def _scroll_to_group(self):
        for row in range(self.rank.rowCount()):
            if self.rank.item(row, 0).data(Qt.ItemDataRole.UserRole) == self.group_id:
                self.rank.selectRow(row)
                self.rank.scrollToItem(self.rank.item(row, 0))

    def select_period(self, period):
        self.period = period
        for name, item in self.period_buttons.items():
            item.setChecked(name == period)
        self._refresh_detail()

    def select_stock(self, instrument_id):
        if self._selecting:
            self._wanted = instrument_id
            return
        if instrument_id == self.stock_id:
            self._refresh_detail()
            return
        self.stock_id = instrument_id
        self._selecting = True
        member = next((m for m in (self.view.members if self.view else ()) if m.instrument_id == instrument_id), None)
        self.detail_title.setText(ui_text('sector.detail_of').format(member.code if member else '', member.name if member else ''))
        self.chart.set_series(())
        self.order_book.clear(ui_text('orderbook.waiting'))
        period = self.period

        def completed(value, error):
            self._selecting = False
            self._history_only, self._detail_failed = value is False, False
            wanted, self._wanted = self._wanted, ''
            if error is not None:
                self.stock_id = ''
                text = request_error_text(error, 'sector.error')
                self.detail_title.setText(text)
                self.chart.set_series(())
                self.order_book.clear(text)
            if wanted:
                self.select_stock(wanted)
            elif error is None:
                self._refresh_detail()

        self._submit(lambda: self.facade.select_market_instrument(instrument_id, period), completed)
