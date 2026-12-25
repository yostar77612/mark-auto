"""Read-only terminal; application ports own subscriptions, history, and prices."""

from dataclasses import replace
from time import monotonic
from PySide6.QtCore import Qt, QEvent
from PySide6.QtGui import QColor
from PySide6.QtWidgets import QWidget, QMenu, QDialog, QVBoxLayout, QLabel
from desktop_app.strings.catalog import ui_text
from desktop_app.features.trading.market_watch import PendingRequests, _Result, start_request
from desktop_app.features.trading.market_watch_rows import series_bars
from desktop_app.features.trading.market_terminal_rows import number, price_number, state_label, diagnostic_text, source_text, _change_direction
from desktop_app.features.trading.market_terminal_widgets import identify, build_terminal, render_quote_table, render_status, render_chart
from desktop_app.features.trading.series_reader import SERIES_RESYNC_SECONDS, read_latest, read_series
from quantlab.trading.application.contracts import MarketWatchView, UiCommand, UiAction
from quantlab.trading.domain.watch import FIXED_INDICES, WatchKind
from quantlab.trading.domain.validation import DomainError


class MarketTerminalWidget(QWidget):
    def __init__(self, facade, chart, state, parent=None, *, layout_store, index_chart, panel_factory, alerts_panel=None, colours=None, style_terminal=None):
        super().__init__(parent)
        self.facade, self.chart, self.index_chart, self.state = facade, chart, index_chart, state
        self.colours = colours or (lambda widget: ('#c62828', '#16803c'))
        self.style_terminal = style_terminal
        self.current_instrument = FIXED_INDICES[0].instrument_id
        self.period, self.periods, self._requests = '1m', {}, PendingRequests()
        self.destroyed.connect(self._requests.cancel)
        self._generation, self._series_loading, self._pending, self._busy = 0, False, False, False
        self._selecting, self._selection_pending, self._ready, self._started = False, False, False, False
        self._pending_retry = False
        self._book_loading, self._directory_loading, self._series_conflict = False, False, False
        self._directory, self._history_only, self._terminal_status = tuple(FIXED_INDICES), False, None
        self._sorts, self._last_series, self._occurred_at = {}, None, None
        # The last page per (instrument, period), so switching back paints at once while the refresh runs.
        self._series_cache = {}
        # What the next refresh may build on: (instrument, period, generation, page, monotonic time of its last whole read).
        # The page holds every bar read so far. It is dropped on any error and never matches another selection.
        self._series_read = None
        self._last_warning = ''
        self.latest_alert = ''
        identify(self, 'market_terminal', ui_text('terminal.title'))
        build_terminal(self, layout_store, alerts_panel, panel_factory)
        self.render(state)
        self._started = True
        self.refresh_directory(initial=True)

    def _submit(self, operation, completed, *, quiet=False):
        def finish(value, error):
            self._requests.discard(result)
            if error is not None and not quiet:
                self.show_message(ui_text('watch.request_error'))
            completed(value, error)

        result = _Result(finish)
        self._requests.add(result)
        start_request(operation, result)

    def refresh_directory(self, *, initial=False):
        generation = self._generation
        self._directory_loading = True

        def fetch():
            return self.facade.symbol_directory(), self.facade.market_preferences(), self.facade.market_status()

        def completed(value, error):
            self._directory_loading = False
            if error is None:
                items, selected, self._terminal_status = value
                self._directory = tuple({item.instrument_id: item for item in (*FIXED_INDICES, *items)}.values())
                self._ready = True
                if initial and generation == self._generation:
                    self.select_instrument(selected or self.current_instrument)
                else:
                    self.render(self.state)

        self._submit(fetch, completed)

    def set_latest_alert(self, text: str) -> None:
        self.latest_alert = text
        self._render_status()

    def _view(self, key):
        return next((item for item in self.state.market_watch if item.instrument_id == key), MarketWatchView(instrument_id=key))

    def _market_environment(self):
        settings = self.state.market_data_settings
        return settings.environment if settings.enabled else self.state.environment

    def render(self, state):
        was_connected = self.state.market_connection == 'CONNECTED'
        self.state = state
        directory = {item.instrument_id: item for item in self._directory}
        render_quote_table(self, self.table, [directory[key] for key in state.watchlist if key in directory])
        render_quote_table(self, self.index_table, FIXED_INDICES)
        render_quote_table(self, self.future_table, [item for item in self._directory if item.kind is WatchKind.FUTURE])
        view = self._view(self.current_instrument)
        instrument = directory.get(self.current_instrument)
        name = instrument.code + ' ' + instrument.name if instrument is not None else self.current_instrument
        freshness = ui_text('connection.failure.history_only') if self._history_only else state_label(view.health.freshness)
        self.title.setText(
            ' '.join(
                (
                    name,
                    price_number(view.price if view.health.freshness != 'UNKNOWN' else None, instrument, view.price_tick),
                    number(view.change, signed=True),
                    number(view.change_percent, signed=True, percent=True),
                )
            )
        )
        self.freshness.setText(ui_text('terminal.state_dot') + ' ' + freshness)
        self.freshness.setProperty('terminalFreshness', view.health.freshness)
        self.title.setProperty('terminalDirection', _change_direction(view.change))
        self.toggle_watch.setText(ui_text('terminal.remove_watch') if self.current_instrument in state.watchlist else ui_text('terminal.add_watch'))
        self.toggle_watch.setAccessibleName(self.toggle_watch.text())
        self.toggle_watch.setEnabled(self.current_instrument not in {item.instrument_id for item in FIXED_INDICES})
        self.search.offline.setVisible(state.market_connection != 'CONNECTED')
        index = self._view(FIXED_INDICES[0].instrument_id)
        self.index_title.setText(
            ' '.join(
                (ui_text('terminal.taiex'), number(index.price), number(index.change, signed=True), number(index.change_percent, signed=True, percent=True))
            )
        )
        self.index_title.setProperty('terminalDirection', _change_direction(index.change))
        self.history_error.setText(ui_text('watch.history_error').format(view.health.history_error) if view.health.history_error else '')
        self.retry.setVisible(bool(view.health.history_error))
        self._render_status()
        if self.style_terminal is not None:
            self.style_terminal(self)
        if state.market_connection == 'CONNECTED' and not was_connected:
            self.refresh_directory(initial=not self._ready)
        elif not self._ready and self._started and not self._directory_loading:
            self.refresh_directory(initial=True)  # without it the page never starts
        if self._ready and not self._series_loading and not self._selecting:
            self.load_series()
        self.load_order_book()

    def load_order_book(self):
        if self._book_loading or self._selecting or not self._ready:
            return
        if self.state.market_connection != 'CONNECTED':
            self.order_book.clear(ui_text('orderbook.offline'))
            return
        self._book_loading = True
        key = self.current_instrument

        def completed(value, error):
            self._book_loading = False
            if error is None and key == self.current_instrument:
                self.order_book.render_view(value, *self.colours(self))

        self._submit(lambda: self.facade.order_book(key), completed, quiet=True)

    def sort_quotes(self, table, column):
        previous = self._sorts.get(table)
        order = Qt.SortOrder.DescendingOrder if previous == (column, Qt.SortOrder.AscendingOrder) else Qt.SortOrder.AscendingOrder
        self._sorts[table] = column, order
        table.horizontalHeader().setSortIndicatorShown(True)
        table.sortItems(column, order)

    def _colour(self, view):
        up, down = self.colours(self)
        return QColor(
            up if view.change is not None and view.change > 0 else down if view.change is not None and view.change < 0 else self.palette().text().color()
        )

    def _render_status(self):
        render_status(self)

    def select_instrument(self, instrument_id, occurred_at=None):
        changed = self.current_instrument != instrument_id or self.period != self.periods.get(instrument_id, '1m')
        self.current_instrument = instrument_id
        self.period = self.periods.get(instrument_id, '1m')
        self._generation += 1
        self._occurred_at = occurred_at
        if self._selecting:
            self._selection_pending = True
            return
        self._selecting = True
        if changed:
            cached = self._series_cache.get((instrument_id, self.period))
            if cached is not None:
                render_chart(self, cached)
            else:
                self.chart.set_series(())
                self._last_series = None
        self.render(self.state)
        key, period, generation = self.current_instrument, self.period, self._generation

        def operation():
            failure = ''
            try:
                accepted = self.facade.select_market_instrument(key, period)
            except DomainError as error:
                if error.code != 'market_data_subscription_failed':
                    raise
                accepted, failure = False, error.code
            return accepted, self.facade.snapshot(), self.facade.market_status(), failure

        def completed(value, error):
            self._selecting = False
            if self._selection_pending:
                self._selection_pending = False
                self.select_instrument(self.current_instrument, self._occurred_at)
                return
            if error is None and generation == self._generation:
                accepted, state, self._terminal_status, failure = value
                self._history_only = accepted is False and self._terminal_status.connected
                self.render(state)
                if failure:
                    self.show_message(ui_text('connection.failure.subscription') if self._terminal_status.connected else ui_text('watch.disconnected'))

        self._submit(operation, completed)

    def select_period(self, period):
        self.periods[self.current_instrument] = period
        self.period = period
        cached = self._series_cache.get((self.current_instrument, period))
        if cached is not None:
            render_chart(self, cached)
        self.select_instrument(self.current_instrument)

    def load_series(self, *, retry=False):
        if self._selecting or not self._ready:
            return
        if self._series_loading:
            self._pending = True
            self._pending_retry = self._pending_retry or retry
            return
        self._series_loading = True
        key, period, generation = self.current_instrument, self.period, self._generation
        for name, item in self.period_buttons.items():
            item.setChecked(name == period)
        if self._last_warning != 'market_clock_behind':  # it stays, instead of changing the height of the chart twice a reading
            self.history_error.setText(ui_text('terminal.history_loading'))

        # Reuse the previous read only for this very selection, within the resync bound, and never for the retry button.
        previous = self._series_read
        fresh = not retry and previous is not None and previous[:3] == (key, period, generation) and monotonic() - previous[4] < SERIES_RESYNC_SECONDS
        reuse = (previous[3], previous[3].bars) if fresh else None

        def fetch():
            page, bars, whole = read_series(self.facade, key, period, reuse, retry_history=retry, pinned_tail=True)
            index = read_latest(self.facade, FIXED_INDICES[0].instrument_id, '1m')  # only the newest trade date is drawn
            return replace(page, bars=bars, offset=0), index, self.facade.market_status(), whole

        def completed(value, error):
            self._series_loading = False
            conflict = getattr(error, 'code', '') == 'state_conflict' and not self._series_conflict
            self._series_conflict = conflict
            if conflict:  # its pages belong to an engine or a snapshot left meanwhile: read the whole again, once
                self._series_read = None
                self._pending, self._pending_retry = True, self._pending_retry or retry
            elif error is None and generation == self._generation:
                page, index, self._terminal_status, whole = value
                self._series_read = (key, period, generation, page, monotonic() if whole else previous[4])
                render_chart(self, page)
                self._focus_event()
                latest = index.bars[-1].trade_date if index.bars else None
                self.index_chart.set_series(
                    series_bars(replace(index, bars=tuple(bar for bar in index.bars if bar.trade_date == latest))),
                    source_label=source_text(self._market_environment()),
                    status_label=state_label(self._view(index.instrument_id).health.freshness),
                )
                history = self._terminal_status.history_state
                error_code = dict(history.history_error).get(key, '') or self._view(key).health.history_error
                self.history_error.setText(
                    ui_text('watch.history_error').format(error_code) if error_code else ui_text('terminal.history_loading') if history.running == key else ''
                )
                self.retry.setVisible(bool(error_code))
                self._render_status()
            elif error is not None:
                self._series_read = None
                self.show_message(ui_text('watch.request_error'))
                self.history_error.setText(
                    ui_text('terminal.cache_checking') if getattr(error, 'code', '') == 'kline_store_checking' else ui_text('watch.request_error')
                )
                self.retry.show()
            elif generation != self._generation:
                self._series_read = None
                self._pending = True
            if self._pending:
                self._pending = False
                pending_retry, self._pending_retry = self._pending_retry, False
                self.load_series(retry=pending_retry)

        self._submit(fetch, completed, quiet=True)

    def _focus_event(self):
        if self._occurred_at is None:
            return
        for index, bar in enumerate(self.chart.bars):
            if bar.start <= self._occurred_at < bar.end:
                self.chart._start = max(0, index - self.chart._count // 2)
                self.chart.crosshair_index = index
                self.chart.update()
                break
        self._occurred_at = None

    def toggle_current_watch(self):
        key = self.current_instrument
        watches = self.state.watchlist
        if key in watches:
            self._save_watchlist(tuple(item for item in watches if item != key))
        else:
            limit = self.state.market_health.subscription_limit - 2
            if len(watches) >= limit:
                self.show_message(ui_text('terminal.watch_full').format(limit))
                return
            self._save_watchlist((*watches, key))

    def add_watch(self, instrument_id):
        """Add one instrument to the watchlist (used by the sector board's member menu)."""
        watches = self.state.watchlist
        if instrument_id in watches or instrument_id in {item.instrument_id for item in FIXED_INDICES}:
            return
        limit = self.state.market_health.subscription_limit - 2
        if len(watches) >= limit:
            self.show_message(ui_text('terminal.watch_full').format(limit))
            return
        self._save_watchlist((*watches, instrument_id))

    def _save_watchlist(self, watches):
        if self._busy:
            return
        self._busy = True
        command = UiCommand(
            UiAction.SAVE_SETTINGS, self.state.version, watchlist=watches, context_id=self.state.context_id, context_epoch=self.state.context_epoch
        )

        def operation():
            receipt = self.facade.execute(command)
            return receipt, self.facade.snapshot() if receipt.accepted else None

        def completed(value, error):
            self._busy = False
            if error is None:
                receipt, state = value
                if state is not None:
                    self.render(state)
                    self.select_instrument(self.current_instrument)
                else:
                    self.show_message(receipt.message)

        self._submit(operation, completed)

    def _context_menu(self, point):
        item = self.table.itemAt(point)
        if item is None:
            return
        key = self.table.item(item.row(), 0).data(Qt.ItemDataRole.UserRole)
        menu = QMenu(self)
        menu.addAction(ui_text('terminal.remove_watch'), lambda: self._save_watchlist(tuple(value for value in self.state.watchlist if value != key)))
        for step, text in ((-1, ui_text('terminal.up')), (1, ui_text('terminal.down'))):
            menu.addAction(text, lambda checked=False, selected=step: self._move_watch(key, selected))
        menu.exec(self.table.viewport().mapToGlobal(point))

    def _move_watch(self, key, step):
        watches = list(self.state.watchlist)
        index = watches.index(key)
        watches.insert(max(0, min(len(watches) - 1, index + step)), watches.pop(index))
        self._save_watchlist(tuple(watches))

    def show_message(self, text):
        self.message.setText(text)
        self.message_timer.start()

    def show_diagnostics(self):
        dialog = QDialog(self)
        dialog.setWindowTitle(ui_text('terminal.diagnostics'))
        layout = QVBoxLayout(dialog)
        detail = QLabel(diagnostic_text(self._view(self.current_instrument), self._market_environment()))
        detail.setTextFormat(Qt.TextFormat.PlainText)
        detail.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        layout.addWidget(detail)
        dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        dialog.show()

    def eventFilter(self, watched, event):
        if watched is self.index_chart and event.type() == QEvent.Type.MouseButtonRelease:
            self.select_instrument(FIXED_INDICES[0].instrument_id)
        return super().eventFilter(watched, event)
