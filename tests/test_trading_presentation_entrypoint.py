"""Offline entrypoint wiring tests for performance column preferences and bundled trading days."""

from datetime import date
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from quantlab.research_core.adapters.settings_store import SettingsStore
from quantlab.trading.adapters.storage.startup_preferences import StartupPreferences
from quantlab.trading.runtime.sinopac_calendar import built_in_calendar
import trading_runtime


class TradingPresentationEntrypointTests(unittest.TestCase):
    def test_presentation_options_persists_performance_columns_while_preserving_prior_and_unknown_preferences(self):
        with tempfile.TemporaryDirectory(prefix='p4-presentation-options-') as folder:
            root = Path(folder)
            store = SettingsStore(root / 'trading-presentation-v1.json')
            seeded = {
                'position_columns': [0, 1, 2, 4],
                'order_columns': [0, 1, 2, 3],
                'strategy_columns': [0, 1, 5],
                'unknown_future_pref': {'keep': 42, 'tags': ['a', 'b']},
            }
            store.save(seeded)

            first = trading_runtime._presentation_options(root)
            self.assertEqual(
                set(first),
                {
                    'position_columns',
                    'save_position_columns',
                    'order_columns',
                    'save_order_columns',
                    'strategy_columns',
                    'save_strategy_columns',
                    'performance_columns',
                    'save_performance_columns',
                    'windows_notices',
                    'save_windows_notices',
                    'alert_windows_notices',
                    'save_alert_windows_notices',
                },
            )
            self.assertIsNone(first['performance_columns'])
            self.assertTrue(callable(first['save_performance_columns']))
            self.assertIsNone(first['windows_notices'])
            self.assertTrue(callable(first['save_windows_notices']))
            self.assertIsNone(first['alert_windows_notices'])
            self.assertTrue(callable(first['save_alert_windows_notices']))
            self.assertEqual(first['position_columns'], seeded['position_columns'])
            self.assertEqual(first['order_columns'], seeded['order_columns'])
            self.assertEqual(first['strategy_columns'], seeded['strategy_columns'])

            first['save_performance_columns']((0, 1, 3, 6, 8))
            first['save_windows_notices'](['off'])
            first['save_alert_windows_notices'](['off'])
            saved_after_perf = store.load()
            self.assertEqual(saved_after_perf['performance_columns'], [0, 1, 3, 6, 8])
            self.assertEqual(saved_after_perf['windows_notices'], ['off'])
            self.assertEqual(saved_after_perf['position_columns'], seeded['position_columns'])
            self.assertEqual(saved_after_perf['order_columns'], seeded['order_columns'])
            self.assertEqual(saved_after_perf['strategy_columns'], seeded['strategy_columns'])
            self.assertEqual(saved_after_perf['unknown_future_pref'], seeded['unknown_future_pref'])

            reopened = trading_runtime._presentation_options(root)
            self.assertEqual(reopened['performance_columns'], [0, 1, 3, 6, 8])
            self.assertEqual(reopened['windows_notices'], ['off'])
            self.assertEqual(reopened['alert_windows_notices'], ['off'])
            reopened['save_windows_notices']([])
            reopened['save_position_columns']([0, 1])
            reopened['save_order_columns']([0, 1, 4])
            reopened['save_strategy_columns']([0, 2])
            saved_after_others = store.load()
            self.assertEqual(saved_after_others['performance_columns'], [0, 1, 3, 6, 8])
            self.assertEqual(saved_after_others['windows_notices'], [])
            self.assertEqual(saved_after_others['alert_windows_notices'], ['off'])
            self.assertEqual(saved_after_others['position_columns'], [0, 1])
            self.assertEqual(saved_after_others['order_columns'], [0, 1, 4])
            self.assertEqual(saved_after_others['strategy_columns'], [0, 2])
            self.assertEqual(saved_after_others['unknown_future_pref'], seeded['unknown_future_pref'])

            # Corrupt settings file falls back cleanly without raising and keeps all savers callable.
            (root / 'trading-presentation-v1.json').write_text('{corrupt json', encoding='utf-8')
            fallback = trading_runtime._presentation_options(root)
            self.assertIsNone(fallback['position_columns'])
            self.assertIsNone(fallback['order_columns'])
            self.assertIsNone(fallback['strategy_columns'])
            self.assertIsNone(fallback['performance_columns'])
            self.assertIsNone(fallback['windows_notices'])
            self.assertIsNone(fallback['alert_windows_notices'])
            for key in (
                'save_position_columns',
                'save_order_columns',
                'save_strategy_columns',
                'save_performance_columns',
                'save_windows_notices',
                'save_alert_windows_notices',
            ):
                self.assertTrue(callable(fallback[key]), key)

    def test_run_window_wires_performance_columns_and_bundled_trading_days_to_trading_window(self):
        class WindowConstructed(Exception):
            pass

        def drive_run_window(root: Path) -> tuple[tuple, dict, Mock, Mock]:
            captured: list[tuple[tuple, dict]] = []

            def stop_at_window(*args, **kwargs):
                captured.append((args, kwargs))
                raise WindowConstructed()

            terminal = Mock()
            board = Mock()
            with (
                patch('PySide6.QtWidgets.QApplication'),
                patch('desktop_app.components.icon.application_icon'),
                patch('quantlab.autostart.installed_autostart'),
                patch('quantlab.autostart.repair_autostart', return_value=''),
                patch.object(trading_runtime, 'RuntimeContextManager'),
                patch.object(trading_runtime, 'CompositeFacade'),
                patch('quantlab.research_core.adapters.market_layout.LayoutStore'),
                patch('desktop_app.components.charts.CandlestickChart'),
                patch('desktop_app.features.trading.market_alerts_ui.AlertPanelController'),
                patch('desktop_app.features.trading.market_terminal.MarketTerminalWidget', terminal),
                patch('desktop_app.features.trading.sector_board.SectorBoardWidget', board),
                patch('desktop_app.features.trading.TradingWindow', side_effect=stop_at_window),
                self.assertRaises(WindowConstructed),
            ):
                trading_runtime._run_window(root)
            self.assertEqual(len(captured), 1)
            return captured[0][0], captured[0][1], terminal, board

        with tempfile.TemporaryDirectory(prefix='p4-run-window-wiring-') as folder:
            root = Path(folder)
            store = SettingsStore(root / 'trading-presentation-v1.json')
            seeded = {
                'position_columns': [0, 1, 2],
                'order_columns': [0, 1, 3],
                'strategy_columns': [0, 1, 4],
                'performance_columns': [0, 1, 2, 5, 7],
                'windows_notices': ['off'],
                'unknown_pref': {'preserved': 'yes'},
            }
            store.save(seeded)

            args, kwargs, terminal, board = drive_run_window(root)
            self.assertEqual(len(args), 2)

            expected_days = built_in_calendar().days
            self.assertTrue(expected_days)
            self.assertTrue(all(isinstance(day, date) for day in expected_days))
            self.assertEqual(kwargs['trading_days'], expected_days)

            self.assertEqual(kwargs['performance_columns'], [0, 1, 2, 5, 7])
            self.assertTrue(callable(kwargs['save_performance_columns']))
            self.assertEqual(kwargs['windows_notices'], ['off'])
            self.assertTrue(callable(kwargs['save_windows_notices']))
            self.assertEqual(kwargs['position_columns'], [0, 1, 2])
            self.assertEqual(kwargs['order_columns'], [0, 1, 3])
            self.assertEqual(kwargs['strategy_columns'], [0, 1, 4])
            self.assertTrue(callable(kwargs['save_position_columns']))
            self.assertTrue(callable(kwargs['save_order_columns']))
            self.assertTrue(callable(kwargs['save_strategy_columns']))

            self.assertIs(kwargs['auto_preflight'], True)
            self.assertIs(kwargs['market_watch'], terminal.return_value)
            self.assertIs(kwargs['sector_board'], board.return_value)
            self.assertIsInstance(kwargs['startup_preferences'], StartupPreferences)
            self.assertTrue(kwargs['strategy_error_texts'])
            self.assertTrue(callable(kwargs['style_strategy_table']))
            self.assertTrue(callable(kwargs['style_automatic_controls']))
            self.assertIsNotNone(kwargs['research_status_factory'])

            # Saving via the wired callbacks persists performance_columns and windows_notices without erasing prior or unknown keys.
            kwargs['save_performance_columns']((0, 2, 4, 6))
            kwargs['save_windows_notices']([])
            after_save = store.load()
            self.assertEqual(after_save['performance_columns'], [0, 2, 4, 6])
            self.assertEqual(after_save['windows_notices'], [])
            self.assertEqual(after_save['position_columns'], [0, 1, 2])
            self.assertEqual(after_save['order_columns'], [0, 1, 3])
            self.assertEqual(after_save['strategy_columns'], [0, 1, 4])
            self.assertEqual(after_save['unknown_pref'], {'preserved': 'yes'})

            # Reopening via _run_window reflects the newly saved preferences and exact bundled calendar.
            _args2, kwargs2, _terminal2, _board2 = drive_run_window(root)
            self.assertEqual(kwargs2['performance_columns'], [0, 2, 4, 6])
            self.assertEqual(kwargs2['windows_notices'], [])
            self.assertEqual(kwargs2['trading_days'], expected_days)


if __name__ == '__main__':
    unittest.main()
