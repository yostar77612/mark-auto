"""PR 8 acceptance tests for M6: price alerts visible on all pages with independent Windows toasts."""

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from PySide6.QtCore import QCoreApplication, QEvent, QPoint, QRect
from PySide6.QtWidgets import QApplication, QCheckBox, QWidget

from desktop_app.features.trading import TradingWindow
from desktop_app.features.trading.alert_panel import AlertPanel
from desktop_app.features.trading.market_alerts_ui import AlertPanelController
from desktop_app.features.trading.notice_feed import Toast
from desktop_app.shell.theme import _apply_trading_page_theme
from quantlab.trading.application.alert_contracts import AlertSnapshot
from quantlab.trading.application.contracts import UiAction
from quantlab.trading.domain.alerts import AlertEvent, AlertKind
from tests import test_trading_ui as support
from tests.test_alert_rules import NOW
from tests.test_market_alerts_ui import Backend, DeferredSubmit
import trading_runtime


class FakeToaster:
    def __init__(self):
        self.sent: list[Toast] = []
        self.closed = False

    def send(self, toast: Toast) -> bool:
        self.sent.append(toast)
        return True

    def close(self) -> None:
        self.closed = True


class _AlertStore:
    warning = ''

    def __init__(self, events=()):
        self.rules = ()
        self.events = tuple(events)

    def clear_events(self):
        self.events = ()


def _make_event(event_id: str, instrument_id: str = 'TWSE:2330', price: str = '600', *, offset_seconds: int = 0) -> AlertEvent:
    return AlertEvent(
        event_id,
        'rule-' + event_id,
        AlertKind.PRICE_CROSS,
        instrument_id,
        NOW + timedelta(seconds=offset_seconds),
        Decimal(price),
        'alert.event.price_cross',
        (price, 'UP'),
    )


class ReviewPr8M6Tests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def _window(self, **kwargs):
        facade = support.RecordingFacade()
        window = TradingWindow(facade, facade.snapshot(), **kwargs)
        window.poll.stop()
        window.notice_desk.timer.stop()
        window.setProperty('allow_close_for_tests', True)
        toaster = FakeToaster()
        window.notice_desk.toaster = toaster
        _apply_trading_page_theme(window)
        self.addCleanup(self._cleanup_window, window)
        return window, toaster

    def _cleanup_window(self, window):
        window.poll.stop()
        window.notice_desk.stop()
        window.close()
        window.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        self.app.processEvents()

    def test_m6_1_alert_visible_on_all_six_pages(self):
        window, toaster = self._window()
        window.resize(1180, 720)
        window.show()
        self.app.processEvents()
        self.assertTrue(hasattr(window, 'show_price_alerts'))
        names = {
            'TWSE:2330': '台積電',
            'TWSE:2317': '鴻海',
            'TWSE:2454': '聯發科',
            'TWSE:2308': '台達電',
            'TWSE:2881': '富邦金',
            'TWSE:2412': '中華電',
        }
        instruments = list(names.items())
        store = _AlertStore()
        panel = AlertPanel(
            store,
            lambda: 'TWSE:2330',
            lambda *args: None,
            instrument_name=lambda key: names.get(key, key),
            notify_batch=window.show_price_alerts,
        )
        self.addCleanup(panel.deleteLater)
        for page_index, (instrument_id, display_name) in enumerate(instruments):
            window.navigation.setCurrentRow(page_index)
            self.app.processEvents()
            price = str(100 + page_index * 50)
            occurred = NOW + timedelta(seconds=page_index + 1)
            expected_time = occurred.astimezone(datetime.now(timezone(timedelta(hours=8))).tzinfo).strftime('%H:%M:%S')
            store.events = (*store.events, _make_event(f'evt-{page_index}', instrument_id, price, offset_seconds=page_index + 1))
            panel.refresh()
            self.app.processEvents()
            banner = window.findChild(QWidget, 'trading_alert_banner')
            self.assertIsNotNone(banner, f'page {page_index}')
            self.assertTrue(banner.isVisibleTo(window), f'page {page_index}')
            text = banner.message.text()
            self.assertIn(display_name, text, f'page {page_index}')
            self.assertIn(price, text, f'page {page_index}')
            self.assertIn(expected_time, text, f'page {page_index}')
        self.assertEqual(len(toaster.sent), 6)

    def test_m6_2_alert_displays_when_research_window_cannot_open(self):
        facade = support.RecordingFacade()
        backend = Backend()
        facade.alerts = backend
        submit = DeferredSubmit()
        fake_toasters: list[FakeToaster] = []

        def build_toaster(window, clicked):
            toaster = FakeToaster()
            fake_toasters.append(toaster)
            return toaster

        class StubTerminal(QWidget):
            def __init__(self, *args, **kwargs):
                super().__init__()
                self.current_instrument = 'TWSE:2330'
                self._directory = (SimpleNamespace(instrument_id='TWSE:2330', name='台積電'),)
                self.latest_alerts = []

            def _submit(self, operation, completed):
                submit(operation, completed)

            def set_latest_alert(self, text):
                self.latest_alerts.append(text)

            def select_instrument(self, *args):
                pass

            def add_watch(self, *args):
                pass

            def render(self, state):
                pass

        class StubBoard(QWidget):
            def __init__(self, *args, **kwargs):
                super().__init__()

            def select_group(self, *args):
                pass

            def render(self, state):
                pass

        class BrokenResearch:
            def __init__(self, window, session=None):
                self.session = SimpleNamespace(window=None, _released=True, request_close=lambda: True)

            def open(self, *args, **kwargs):
                raise RuntimeError('research window cannot open')

        observed = {}

        def fake_exec():
            window = next(w for w in self.app.topLevelWidgets() if isinstance(w, TradingWindow) and hasattr(w, 'alert_controller'))
            try:
                window.poll.stop()
                window.notice_desk.timer.stop()
                window.alert_controller.timer.stop()
                window.setProperty('allow_close_for_tests', True)
                # Complete initial snapshot with empty history.
                while submit.pending:
                    submit.finish()
                # Research window is unavailable (session.window is None and open fails).
                with self.assertRaises(RuntimeError):
                    window.unified_research.open()
                # Trigger a new alert while staying on overview page.
                backend.snapshot = AlertSnapshot(events=(_make_event('m6-2', 'TWSE:2330', '615'),))
                window.alert_controller.refresh()
                while submit.pending:
                    submit.finish()
                self.app.processEvents()
                banner = window.findChild(QWidget, 'trading_alert_banner')
                observed['banner_present'] = banner is not None
                observed['banner_visible'] = bool(banner is not None and banner.isVisibleTo(window))
                observed['banner_text'] = banner.message.text() if banner is not None else ''
                observed['toasts'] = [t.body for toaster in fake_toasters for t in toaster.sent]
            finally:
                window.alert_controller.stop()
                # The stub terminal and unopened market page leave these widgets parentless.
                window.alert_controller.panel.deleteLater()
                window.sector_board.deleteLater()
                window.notice_desk.stop()
                window.close()
                window.deleteLater()
                self.app.processEvents()
            return 0

        with tempfile.TemporaryDirectory(prefix='pr8-m6-2-') as folder:
            root = Path(folder)
            fake_contexts = Mock(selected_context='local', selected_account='local-stock')
            fake_contexts.open_context.return_value = facade
            with (
                patch('socket.socket', side_effect=AssertionError('network forbidden')),
                patch('quantlab.autostart.installed_autostart', return_value=None),
                patch('quantlab.autostart.repair_autostart', return_value=None),
                patch.object(trading_runtime, 'RuntimeContextManager', return_value=fake_contexts),
                patch.object(trading_runtime, 'CompositeFacade', return_value=facade),
                patch('desktop_app.features.trading.market_terminal.MarketTerminalWidget', StubTerminal),
                patch('desktop_app.features.trading.sector_board.SectorBoardWidget', StubBoard),
                patch('desktop_app.features.trading.notice_ui.WindowsToaster', side_effect=build_toaster),
                patch('desktop_app.research_session.ResearchSession', return_value=SimpleNamespace(window=None, _released=True)),
                patch('desktop_app.research_session.UnifiedResearch', BrokenResearch),
                patch.object(self.app, 'exec', side_effect=fake_exec),
            ):
                rc = trading_runtime._run_window(root, research_bootstrap=root / 'bootstrap')
        self.assertEqual(rc, 0)
        self.assertTrue(observed.get('banner_present'))
        self.assertTrue(observed.get('banner_visible'))
        self.assertIn('台積電', observed.get('banner_text', ''))
        self.assertIn('615', observed.get('banner_text', ''))
        self.assertEqual(len(observed.get('toasts', [])), 1)

    def test_two_or_three_alerts_share_one_multiline_toast(self):
        window, toaster = self._window()
        for items in (('first', 'second'), ('first', 'second', 'third')):
            toaster.sent.clear()
            window.show_price_alerts(items)
            self.assertEqual([toast.body for toast in toaster.sent], ['\n'.join(items)])

    def test_m6_3_same_second_three_all_shown_and_ten_merged_with_total(self):
        window, toaster = self._window()
        window.show()
        self.app.processEvents()
        names = {f'TWSE:230{i}': f'商品{i}' for i in range(10)}
        store = _AlertStore()
        panel = AlertPanel(
            store,
            lambda: 'TWSE:2300',
            lambda *args: None,
            instrument_name=lambda key: names.get(key, key),
            notify_batch=window.show_price_alerts,
        )
        self.addCleanup(panel.deleteLater)
        # 3 alerts in the exact same second: all 3 shown and notified.
        first_three = tuple(_make_event(f'three-{i}', f'TWSE:230{i}', str(500 + i), offset_seconds=0) for i in range(3))
        store.events = first_three
        panel.refresh()
        self.app.processEvents()
        banner = window.findChild(QWidget, 'trading_alert_banner')
        self.assertIsNotNone(banner)
        self.assertTrue(banner.isVisibleTo(window))
        for i in range(3):
            self.assertIn(f'商品{i}', banner.message.text())
            self.assertIn(str(500 + i), banner.message.text())
        self.assertEqual([toast.body for toast in toaster.sent], [banner.message.text()])
        self.assertEqual(len(toaster.sent[0].body.splitlines()), 3)
        # 10 alerts in the exact same second: merged into one notice stating total 10.
        toaster.sent.clear()
        next_ten = tuple(_make_event(f'ten-{i}', f'TWSE:230{i}', str(700 + i), offset_seconds=1) for i in range(10))
        store.events = (*store.events, *next_ten)
        panel.refresh()
        self.app.processEvents()
        merged_text = banner.message.text()
        self.assertIn('10', merged_text)
        self.assertEqual(len(toaster.sent), 1)
        self.assertIn('10', toaster.sent[0].body)

    def test_m6_4_alert_windows_toast_toggle_independent_of_urgent_warning(self):
        saved_urgent: list[list[str]] = []
        saved_alert: list[list[str]] = []
        with patch('socket.socket', side_effect=AssertionError('network forbidden')):
            window, toaster = self._window(
                windows_notices=[],
                save_windows_notices=lambda values: saved_urgent.append(list(values)),
                alert_windows_notices=[],
                save_alert_windows_notices=lambda values: saved_alert.append(list(values)),
            )
            window.show()
            self.app.processEvents()
            section = window.notification_settings
            alert_toggle = section.findChild(QCheckBox, 'notice_alert_windows_enabled')
            self.assertIsNotNone(alert_toggle)
            self.assertEqual(alert_toggle.text(), '到價警示跳 Windows 通知')
            self.assertTrue(alert_toggle.isChecked())
            self.assertTrue(section.windows.isChecked())
            # Enabled by default: sends Windows toast and shows in-app banner.
            window.show_price_alerts(('09:05:00 2330 台積電 穿越價位 600',))
            self.app.processEvents()
            self.assertEqual(len(toaster.sent), 1)
            self.assertTrue(window.alert_banner.isVisibleTo(window))
            # Turn alert toggle OFF: 0 toasts, in-app banner still shows, urgent/warning stays ON.
            alert_toggle.setChecked(False)
            self.assertEqual(saved_alert, [['off']])
            self.assertEqual(saved_urgent, [])
            self.assertTrue(section.windows.isChecked())
            self.assertTrue(window.notice_desk.windows_enabled)
            toaster.sent.clear()
            window.show_price_alerts(('09:06:00 2317 鴻海 穿越價位 180',))
            self.app.processEvents()
            self.assertEqual(len(toaster.sent), 0)
            self.assertTrue(window.alert_banner.isVisibleTo(window))
            self.assertIn('鴻海', window.alert_banner.message.text())
            # Turn urgent/warning OFF while alert toggle is ON: alert toast still fires.
            alert_toggle.setChecked(True)
            section.windows.setChecked(False)
            self.assertFalse(window.notice_desk.windows_enabled)
            toaster.sent.clear()
            window.show_price_alerts(('09:07:00 2454 聯發科 穿越價位 1200',))
            self.app.processEvents()
            self.assertEqual(len(toaster.sent), 1)

    def test_m6_5_alert_does_not_cover_or_replace_flatten_failure(self):
        window, _toaster = self._window()
        window.resize(1180, 720)
        window.show()
        self.app.processEvents()
        failure_text = '平倉委託遭拒：帳戶未就緒'
        window._feedback(failure_text, stop_title=window.stop_title(UiAction.FLATTEN, 'lot-1'))
        self.app.processEvents()
        self.assertTrue(window.feedback_bar.isVisibleTo(window))
        self.assertIn(failure_text, window.feedback_bar.message.text())
        window.show_price_alerts(('09:10:00 2330 台積電 穿越價位 620',))
        self.app.processEvents()
        self.assertTrue(window.feedback_bar.isVisibleTo(window))
        self.assertIn(failure_text, window.feedback_bar.message.text())
        banner = window.findChild(QWidget, 'trading_alert_banner')
        self.assertIsNotNone(banner)
        self.assertTrue(banner.isVisibleTo(window))
        self.assertIn('台積電', banner.message.text())
        fb_rect = QRect(window.feedback_bar.mapTo(window, QPoint(0, 0)), window.feedback_bar.size())
        banner_rect = QRect(banner.mapTo(window, QPoint(0, 0)), banner.size())
        self.assertFalse(fb_rect.intersects(banner_rect), f'overlap: {fb_rect} vs {banner_rect}')

    def test_context_change_and_reconnect_restore_without_replaying(self):
        backend, submit, batches = Backend(), DeferredSubmit(), []
        controller = AlertPanelController(
            backend,
            submit,
            lambda: 'TWSE:2330',
            lambda *args: None,
            lambda key: key,
            None,
            lambda: ('#ff0000', '#00ff00'),
            notify_batch=batches.append,
        )
        self.addCleanup(controller.panel.deleteLater)
        self.addCleanup(controller.stop)
        controller.start()
        controller.timer.stop()
        first = (_make_event('first'),)
        second = tuple(_make_event(f'other-{i}', offset_seconds=i - 100) for i in range(50))
        backend.snapshot = AlertSnapshot(events=first)
        submit.finish()
        for history in (second, first):
            backend.snapshot = AlertSnapshot(events=history)
            controller.refresh()
            submit.finish()
            self.assertEqual(controller.panel.table.rowCount(), len(history))
            self.assertEqual(batches, [])
        backend.snapshot = AlertSnapshot(events=(*first, _make_event('live')))
        controller.refresh()
        submit.finish()
        self.assertEqual([len(batch) for batch in batches], [1])

    def test_switch_from_empty_log_and_reconnect_baseline(self):
        from quantlab.trading.domain.validation import DomainError

        backend, submit, batches = Backend(), DeferredSubmit(), []
        source = 'empty'
        controller = AlertPanelController(
            backend,
            submit,
            lambda: 'TWSE:2330',
            lambda *args: None,
            lambda key: key,
            None,
            lambda: ('#ff0000', '#00ff00'),
            notify_batch=batches.append,
            source=lambda: source,
        )
        self.addCleanup(controller.panel.deleteLater)
        self.addCleanup(controller.stop)
        controller.start()
        controller.timer.stop()
        submit.finish()
        source = 'other'
        for key, error, expected in (
            ('stored', None, 0),
            ('live', None, 1),
            ('busy', 'engine_busy', 2),
            ('conflict', 'state_conflict', 3),
            ('restored', 'operation_failed', 3),
            ('new', None, 4),
        ):
            if error:
                backend.error = DomainError(error)
                controller.refresh()
                submit.finish()
                backend.error = None
            if key == 'restored':
                source = 'reconnected'
                backend.snapshot = AlertSnapshot()
            backend.snapshot = AlertSnapshot(events=(*backend.snapshot.events, _make_event(key)))
            controller.refresh()
            submit.finish()
            self.assertEqual(len(batches), expected, key)

    def test_m6_6_restart_with_fifty_historical_events_notifies_zero(self):
        window, toaster = self._window()
        window.show()
        self.app.processEvents()
        backend = Backend()
        submit = DeferredSubmit()
        historical = tuple(_make_event(f'hist-{i}', 'TWSE:2330', str(500 + i), offset_seconds=i) for i in range(50))
        backend.snapshot = AlertSnapshot(events=historical)
        controller = AlertPanelController(
            backend,
            submit,
            lambda: 'TWSE:2330',
            lambda *args: None,
            lambda key: '台積電',
            None,
            lambda: ('#ff0000', '#00ff00'),
            notify_batch=window.show_price_alerts,
        )
        self.addCleanup(controller.stop)
        self.addCleanup(controller.panel.deleteLater)
        self.addCleanup(controller.deleteLater)
        controller.start()
        controller.timer.stop()
        submit.finish()
        self.app.processEvents()
        self.assertEqual(controller.panel.table.rowCount(), 50)
        self.assertEqual(len(toaster.sent), 0)
        banner = window.findChild(QWidget, 'trading_alert_banner')
        self.assertIsNotNone(banner)
        self.assertFalse(banner.isVisibleTo(window))
        # A subsequent genuinely new event does notify once.
        backend.snapshot = replace(backend.snapshot, events=(*historical, _make_event('live-51', 'TWSE:2330', '650', offset_seconds=60)))
        controller.refresh()
        submit.finish()
        self.app.processEvents()
        self.assertEqual(len(toaster.sent), 1)
        self.assertTrue(banner.isVisibleTo(window))
        self.assertIn('650', banner.message.text())


if __name__ == '__main__':
    unittest.main()
