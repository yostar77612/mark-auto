"""The five tabs of the settings page: which of them hold unsaved changes, and what asks before they are left."""

from PySide6.QtCore import QEvent, QObject, Qt, QTimer
from PySide6.QtWidgets import QLayout, QTabWidget, QVBoxLayout, QWidget

from desktop_app.strings.catalog import ui_text

KEYS = ('connection', 'account', 'fees', 'notifications', 'backup')


def _reading_order(layout, owner):
    """The Tab stops under a layout of `owner`, in the order the layout places them on screen.

    Never through QLayout.itemAt(): PySide keeps the wrapper of every item it returns, and once Qt deletes the item (an
    account box goes away on disconnect) that wrapper points at freed memory. The same as layout_entries() in
    desktop_app/components/layout_items.py, which this package may not import (tools/check_trading_architecture.py).
    """
    direct = Qt.FindChildOption.FindDirectChildrenOnly
    entries = [*owner.findChildren(QWidget, options=direct), *layout.findChildren(QLayout, options=direct)]
    placed = sorted(((layout.indexOf(entry), position, entry) for position, entry in enumerate(entries)), key=lambda row: row[:2])
    for index, _, entry in placed:
        if index < 0:
            continue
        if isinstance(entry, QLayout):
            yield from _reading_order(entry, owner)
            continue
        if entry.focusPolicy() & Qt.FocusPolicy.TabFocus:
            yield entry
        if entry.layout() is not None:
            yield from _reading_order(entry.layout(), entry)


def open_settings(window, key: str) -> None:
    """Show one settings tab: what every "go to settings" control should call."""
    window.settings_tabs.open(key)


class SettingsTabs(QObject):
    """Drafts stay in their fields whichever tab or page is shown; leaving them only asks first.

    `window.pages` must already hold the settings page as its last page.
    """

    KEYS = KEYS

    def __init__(self, window):
        super().__init__(window)
        self.window = window
        self.page_index = window.pages.count() - 1
        self.widget = QTabWidget()
        self.widget.setObjectName('settings_tabs')
        self.widget.setAccessibleName(ui_text('ux2.settings.tabs'))
        self.layouts, self.contents = {}, []
        for key in KEYS:
            page, content = QWidget(), QWidget()
            page.setObjectName('settings_tab_' + key)
            holder = QVBoxLayout(page)
            holder.setContentsMargins(0, 0, 0, 0)
            holder.addWidget(content)
            self.contents.append(content)
            self.layouts[key] = QVBoxLayout(content)
            self.widget.addTab(page, ui_text('ux2.settings.tab.' + key))
        self._tab, self._page = 0, window.pages.currentIndex()
        self._chain = []
        self._quiet = self._asking = self._shown = False
        self._fit()
        self.widget.currentChanged.connect(self._tab_changed)
        window.pages.currentChanged.connect(self._page_changed)
        window.installEventFilter(self)
        # A save is accepted long after its button was pressed, so the marks are also re-read on a timer.
        self.timer = QTimer(self)
        self.timer.setInterval(500)
        self.timer.timeout.connect(self.refresh)
        self.timer.start()

    def _account_risk_unsaved(self) -> bool:
        controls, state = self.window.account_risk_controls, self.window.state
        current = (state.context_id, state.context_epoch, state.environment)
        saved = {
            item.account_ref: (str(item.limits.daily_loss_fraction * 100), str(item.limits.max_order_notional), item.limits.max_positions)
            for item in state.account_risks
        }
        return any(key[:3] == current and key[3] in saved and values != saved[key[3]] for key, values in controls.drafts.items())

    def _budget_unsaved(self) -> bool:
        window = self.window
        saved, risk = window.state.settings, window.setting_risk.currentData()
        return window._settings_dirty and (
            window.stock_budget.text() != str(saved.stock_allocation)
            or window.futures_budget.text() != str(saved.futures_allocation)
            or (risk is not None and risk != saved.risk_fraction)
        )

    def unsaved(self) -> tuple[str, ...]:
        panel = self.window.broker_panel
        found = {
            'connection': panel.connection_unsaved(),
            'account': self._budget_unsaved() or self._account_risk_unsaved(),
            'fees': panel.fees_unsaved(),
        }
        return tuple(key for key in KEYS if found.get(key))

    def refresh(self) -> None:
        if not hasattr(self.window, 'account_risk_controls'):
            return  # still being built
        unsaved = self.unsaved()
        for index, key in enumerate(KEYS):
            name = ui_text('ux2.settings.tab.' + key)
            text = ui_text('ux2.settings.unsaved_tab').format(name) if key in unsaved else name
            if self.widget.tabText(index) != text:
                self.widget.setTabText(index, text)
        self._order_focus()

    def _order_focus(self) -> None:
        """Fields made or moved after the page was built would otherwise be reached out of turn."""
        chain = [self.widget.tabBar(), *(widget for content in self.contents for widget in _reading_order(content.layout(), content))]
        if chain != self._chain:
            self._chain = chain
            for first, second in zip(chain, chain[1:]):
                QWidget.setTabOrder(first, second)

    def adopt(self, group: QWidget, position: int) -> None:
        """Take over a settings group that another module placed on the page."""
        self.layouts['account'].insertWidget(position, group)
        self.refresh()

    def select(self, key: str) -> None:
        """Preselect a tab for a page that is about to be shown: nothing is being left."""
        self._quiet = True
        self.widget.setCurrentIndex(KEYS.index(key))
        self._quiet = False

    def open(self, key: str) -> None:
        if self.window.pages.currentIndex() == self.page_index:
            self.widget.setCurrentIndex(KEYS.index(key))
        else:
            self.select(key)
        self._show_page()

    def _show_page(self) -> None:
        self.window.navigation.setCurrentRow(self.page_index)
        self.window.pages.setCurrentIndex(self.page_index)

    def _fit(self) -> None:
        """Only the shown tab decides how tall the page is; a short tab must not scroll as far as the longest one.

        A stack measures the height for a width over all of its pages, so the content of the others is hidden.
        """
        for index, content in enumerate(self.contents):
            content.setVisible(index == self.widget.currentIndex())
        self.widget.updateGeometry()

    def _names(self, keys) -> str:
        return ui_text('ux2.settings.separator').join(ui_text('ux2.settings.tab.' + key) for key in keys)

    def _tab_changed(self, index: int) -> None:
        previous, self._tab = self._tab, index
        self._fit()
        if self._quiet or self.window.pages.currentIndex() != self.page_index or KEYS[previous] not in self.unsaved():
            return
        if not self.window._confirm(ui_text('ux2.settings.leave').format(self._names((KEYS[previous],)))):
            self.select(KEYS[previous])

    def _arrived(self) -> None:
        self._shown = self.window.pages.currentIndex() == self.page_index

    def _page_changed(self, index: int) -> None:
        previous, self._page = self._page, index
        shown, self._shown = self._shown, False
        if index == self.page_index:
            # A route to a research view passes through this page within one call; that is not a visit.
            QTimer.singleShot(0, self, self._arrived)
        elif previous == self.page_index and shown and not self._asking and self.unsaved():
            # After the click that switched pages is over, so that it cannot switch again behind the question.
            QTimer.singleShot(0, self, self._confirm_leaving)

    def _confirm_leaving(self) -> None:
        unsaved = self.unsaved()
        if self.window.pages.currentIndex() == self.page_index or not unsaved:
            return
        self._asking = True
        leave = self.window._confirm(ui_text('ux2.settings.leave').format(self._names(unsaved)))
        self._asking = False
        if not leave:
            self._show_page()

    def eventFilter(self, watched, event) -> bool:
        window = self.window
        if event.type() == QEvent.Type.Close and not window.property('allow_close_for_tests'):
            if window._closing_window or window._close_accepted:
                event.ignore()
                return True
            # A running blocking command already refuses the close by itself.
            if not window._close_blocked() and (unsaved := self.unsaved()):
                if not window._confirm_during_close(ui_text('ux2.settings.leave_close').format(self._names(unsaved))):
                    event.ignore()
                    return True
        return False
