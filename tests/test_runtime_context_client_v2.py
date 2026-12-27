"""Qt -> authenticated IPC -> real core with synthetic fault ports only.

These cases exercise the standard configuration/client path. They do not log
in to an SDK, resolve credentials, submit orders or establish broker readiness.
"""

from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, replace
from hashlib import sha256
import json
import multiprocessing
from multiprocessing import AuthenticationError
import os
from pathlib import Path
import tempfile
from threading import Event, Lock, Thread
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from PySide6.QtCore import QCoreApplication, QEvent, QTimer
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication
from shiboken6 import isValid

from desktop_app.strings.catalog import ui_text
from desktop_app.features.trading import TradingWindow
from desktop_app.features.trading.wizard import StrategyWizard
from quantlab.trading.application.contextnavigation import CompositeFacade
from quantlab.trading.application.contracts import AccountView, UiAction, UiCommand, UiReceipt, UiState
from quantlab.trading.domain.models import Environment, HoldingKind, Market
from quantlab.trading.domain.validation import DomainError
from quantlab.trading.runtime.config import RuntimeLaunch, load_profile
from quantlab.trading.runtime import context_client
from quantlab.trading.runtime.context_client import ContextIpcFacade, RuntimeContextManager, ensure_engine
from quantlab.trading.runtime.ipc import IpcFacade, Session, read_session
from test_trading_runtime_context import close_owned_test_context, close_owned_test_process, profile_fixture, serve_fixture
from tools.owned_trading_engine import OwnedEngineProcesses
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from tempfile import TemporaryDirectory
from quantlab.trading.adapters.storage.sector_store import SectorGroupStore
from quantlab.trading.application.codec import dumps, loads
from quantlab.trading.adapters.storage.sector_minute_store import SectorMinuteStore
from quantlab.trading.application.sector_contracts import (
    HistoryRow,
    SectorBoardView,
    SectorGroupsCommand,
    SectorGroupsView,
    SectorHistoryQuery,
    SectorQuery,
)
from quantlab.trading.application.sector_minutes import sector_history
from quantlab.trading.application.sector_group_editor import SectorGroupEditor
from quantlab.trading.application.sector_service import SectorService
from quantlab.trading.application.screener_board import ScreenerBoard
from quantlab.trading.application.screener_contracts import ScreenerQuery, ScreenerView
from quantlab.trading.application.research_strategy_contracts import (
    ResearchStrategyQuery,
    ResearchStrategyRow,
    ResearchStrategyView,
    ResearchTradeView,
)
from quantlab.trading.application.stock_screener import StockScreener
from quantlab.trading.domain.screener import ScreenerParams
from quantlab.trading.domain.sector import QuoteRow
from quantlab.trading.domain.watch import WatchInstrument, WatchKind
from quantlab.trading.runtime.market_terminal_settings import MarketTerminalSettings
from quantlab.trading.domain.sector_alerts import MinuteStat, SectorAlertParams
from quantlab.trading.runtime.protocol import Operation, Request, Response
from quantlab.trading.runtime.sector_settings import SectorAlertSettings
from quantlab.trading.runtime.server import _dispatch


WORKSPACE = Path(__file__).resolve().parents[1]


class OwnedContextCleanupTests(unittest.TestCase):
    def test_explicit_version_refusal_requires_fresh_snapshot_before_new_request(self):
        client = Mock()
        client.snapshot.side_effect = [SimpleNamespace(engine_state='STOPPED', version=4), SimpleNamespace(engine_state='STOPPED', version=5)]
        client.execute.side_effect = [UiReceipt(False, 'state_conflict', ''), UiReceipt(True, 'completed', '')]
        close_owned_test_context(client)
        self.assertEqual(
            client.method_calls,
            [
                unittest.mock.call.snapshot(),
                unittest.mock.call.execute(UiCommand(UiAction.SHUTDOWN_ENGINE, 4)),
                unittest.mock.call.snapshot(),
                unittest.mock.call.execute(UiCommand(UiAction.SHUTDOWN_ENGINE, 5)),
            ],
        )

    def test_unknown_or_other_refusal_is_not_replayed(self):
        for failure in ('outcome_unknown', 'journal_failed', 'capability_missing'):
            with self.subTest(failure=failure):
                client = Mock()
                client.snapshot.return_value = SimpleNamespace(engine_state='STOPPED', version=4)
                client.execute.return_value = UiReceipt(False, failure, '')
                with self.assertRaises(DomainError) as raised:
                    close_owned_test_context(client)
                self.assertEqual(raised.exception.code, failure)
                client.execute.assert_called_once()
        client = Mock()
        client.snapshot.return_value = SimpleNamespace(engine_state='STOPPED', version=4)
        client.execute.side_effect = EOFError('unknown transport outcome')
        with self.assertRaises(EOFError):
            close_owned_test_context(client)
        client.execute.assert_called_once()

    def test_repeated_conflict_remains_failure_with_bounded_requests(self):
        client = Mock()
        client.snapshot.return_value = SimpleNamespace(engine_state='STOPPED', version=4)
        client.execute.return_value = UiReceipt(False, 'state_conflict', '')
        with self.assertRaises(DomainError) as raised:
            close_owned_test_context(client)
        self.assertEqual(raised.exception.code, 'state_conflict')
        self.assertEqual(client.execute.call_count, 3)


class RuntimeContextRegistryTests(unittest.TestCase):
    def setUp(self):
        (WORKSPACE / 't').mkdir(exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(prefix='context-registry-', dir=WORKSPACE / 't')
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()

    def test_profile_registration_and_saved_selection_are_metadata_only(self):
        profile = profile_fixture(self.root / 'bundle', Environment.BROKER_SIMULATION)
        with patch('quantlab.trading.runtime.broker.ShioajiClientFactory.create', side_effect=AssertionError('no implicit SDK')):
            manager = RuntimeContextManager(self.root / 'base')
            added = manager.register_profile(str(profile), Environment.BROKER_SIMULATION)
            self.assertEqual(manager.selected_context, 'local')
            self.assertFalse((manager.base_root / 'context-engines' / added.context_id).exists())
            manager.persist_selection(added.context_id, 'test-stock')
            restored = RuntimeContextManager(manager.base_root)
            self.assertEqual((restored.selected_context, restored.selected_account), (added.context_id, 'test-stock'))
            self.assertEqual(restored.list_contexts(), manager.list_contexts())

    def test_changed_registry_cannot_be_overwritten_by_stale_navigation(self):
        manager = RuntimeContextManager(self.root / 'base')
        manager.persist_selection('local', 'local-stock')
        stale = RuntimeContextManager(manager.base_root)
        manager.persist_selection('local', 'local-futures')
        with self.assertRaises(DomainError) as raised:
            stale.persist_selection('local', 'local-stock')
        self.assertEqual(raised.exception.code, 'state_conflict')
        self.assertEqual(RuntimeContextManager(manager.base_root).selected_account, 'local-futures')

    def test_remembered_account_that_no_longer_exists_starts_on_the_local_engine(self):
        manager = RuntimeContextManager(self.root / 'base')
        manager.persist_selection('local', 'local-stock')
        body = json.loads(manager.registry_path.read_text(encoding='utf-8'))
        body['selected_account'] = 'sinopac-removed-alias'
        manager.registry_path.write_text(json.dumps(body), encoding='utf-8')
        restored = RuntimeContextManager(manager.base_root)
        self.assertEqual((restored.selected_context, restored.selected_account), ('local', 'local-stock'))

    def test_invalid_selected_profile_stays_explicitly_unavailable_without_local_fallback(self):
        profile = profile_fixture(self.root / 'bundle', Environment.LIVE)
        manager = RuntimeContextManager(self.root / 'base')
        option = manager.register_profile(str(profile), Environment.LIVE)
        manager.persist_selection(option.context_id, 'test-stock')
        profile.unlink()
        restored = RuntimeContextManager(manager.base_root)
        self.assertEqual(restored.selected_context, option.context_id)
        selected = next(item for item in restored.list_contexts() if item.context_id == option.context_id)
        self.assertEqual(selected.status, 'UNAVAILABLE')
        with patch('quantlab.trading.runtime.context_client.ensure_engine', side_effect=AssertionError('must not launch a fallback')):
            with self.assertRaises(DomainError):
                restored.open_context(option.context_id, 'test-stock')
        self.assertEqual(restored.selected_context, option.context_id)

    def test_changed_profile_cannot_relabel_a_running_context_or_overwrite_registry(self):
        profile = profile_fixture(self.root / 'bundle', Environment.BROKER_SIMULATION)
        manager = RuntimeContextManager(self.root / 'base')
        manager.register_profile(str(profile), Environment.BROKER_SIMULATION)
        before = manager.registry_path.read_bytes()
        options = manager.list_contexts()
        profile.write_bytes(profile.read_bytes() + b' ')
        with (
            patch('quantlab.trading.runtime.context_client.read_session', return_value=SimpleNamespace(process_id=1234)),
            patch('quantlab.trading.runtime.context_client._alive', return_value=True),
            self.assertRaises(DomainError) as raised,
        ):
            manager.register_profile(str(profile), Environment.BROKER_SIMULATION)
        self.assertEqual(raised.exception.code, 'startup_workspace_busy')
        self.assertEqual(manager.registry_path.read_bytes(), before)
        self.assertEqual(manager.list_contexts(), options)


class RuntimeContextClientTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        (WORKSPACE / 't').mkdir(exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(prefix='context-client-', dir=WORKSPACE / 't')
        self.addCleanup(self.temp.cleanup)
        self.enterContext(OwnedEngineProcesses())
        self.root = Path(self.temp.name).resolve()
        self.processes = []
        self.launches = []
        self.window = None

    def tearDown(self):
        if self.window is not None:
            self.drain()
            self.window.setProperty('allow_close_for_tests', True)
            self.window.close()
            self.window.deleteLater()
            QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
            self.assertFalse(isValid(self.window))
            self.app.processEvents()

    def drain(self):
        # Starting a new owned host waits while it runs (context_client._STARTUP_SECONDS);
        # ordinary UI operations retain the production IPC 10s deadline.
        deadline = time.monotonic() + 16
        while (self.window._operation is not None or self.window._priority_operation is not None) and time.monotonic() < deadline:
            self.app.processEvents()
            QTest.qWait(5)
        self.assertIsNone(self.window._operation, self.window.notice.text())
        self.assertIsNone(self.window._priority_operation, self.window.notice.text())
        self.app.processEvents()

    def start_synthetic_host(self, environment, *, failure=False):
        folder = self.root / environment.value.lower()
        profile = profile_fixture(folder / 'bundle', environment)
        launch = RuntimeLaunch(folder / 'engine', environment, profile, 'test-stock')
        process = multiprocessing.get_context('spawn').Process(target=serve_fixture, args=(launch.root, environment, profile, failure))
        self.addCleanup(close_owned_test_process, process, ContextIpcFacade(launch))
        process.start()
        self.processes.append(process)
        self.launches.append(launch)
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            if process.exitcode is not None:
                self.fail(f'owned synthetic IPC host exited {process.exitcode}')
            try:
                if read_session(launch.root).process_id == process.pid:
                    ContextIpcFacade(launch, load_profile(profile).source_sha256).snapshot()
                    return launch
            except (OSError, EOFError):
                pass
            time.sleep(0.02)
        self.fail('owned synthetic IPC host did not publish a usable session')

    def manager_with(self, *launches):
        local = RuntimeLaunch(self.root / 'local')
        self.launches.append(local)
        path = self.root / 'contexts.json'
        entries = [('local', '', local)] + [(launch.environment.value.lower(), launch.environment.value, launch) for launch in launches]
        path.write_text(
            json.dumps(
                {
                    'schema_version': 1,
                    'selected_context': 'local',
                    'selected_account': 'local-stock',
                    'contexts': [
                        {
                            'context_id': key,
                            'label': label,
                            'root': str(launch.root),
                            'environment': launch.environment.value,
                            'account_ref': launch.account_ref,
                            'profile_path': str(launch.profile_path) if launch.profile_path else None,
                        }
                        for key, label, launch in entries
                    ],
                }
            ),
            encoding='utf-8',
        )
        return RuntimeContextManager(local.root, path)

    def show_manager(self, manager):
        current = manager.open_context(manager.selected_context, manager.selected_account)
        client = CompositeFacade(manager, manager.selected_context, current)
        self.window = TradingWindow(client, client.snapshot())
        self.window.poll.stop()
        self.window.show()
        self.app.processEvents()
        return client

    def choose_environment(self, environment):
        with patch.object(self.window, '_confirm', return_value=True):
            self.window.environment.setCurrentIndex(self.window.environment.findData(environment))
        self.drain()

    def create_draft_in_visible_wizard(self, name, *, one_day=False):
        errors = []

        def accept_active():
            wizard = self.app.activeModalWidget()
            try:
                self.assertIsInstance(wizard, StrategyWizard)
                self.assertIs(wizard.parentWidget(), self.window)
                wizard.name.setText(name)
                if one_day:
                    wizard.policy.setCurrentIndex(wizard.policy.findData(HoldingKind.CUSTOM))
                    wizard.minimum.setValue(1)
                    wizard.maximum.setValue(1)
                    wizard.options.stop.setText('3')
                wizard.accept()
                self.assertEqual(wizard.result(), StrategyWizard.DialogCode.Accepted)
            except BaseException as exc:
                errors.append(exc)
                if isinstance(wizard, StrategyWizard):
                    wizard.reject()

        def open_modal():
            QTimer.singleShot(0, accept_active)
            try:
                self.window.new_strategy()
            except BaseException as exc:
                errors.append(exc)
            finally:
                self.app.exit(0)

        QTimer.singleShot(0, open_modal)
        self.app.exec()
        if errors:
            raise errors[0]
        self.drain()
        self.assertIn(name, [item.name for item in self.window.state.strategies], self.window.notice.text())

    def wait_for_connected_core(self):
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            self.window.refresh()
            self.drain()
            if self.window.state.engine_state != 'CONNECTING':
                break
            QTest.qWait(10)
        self.assertNotIn(self.window.state.engine_state, ('CONNECTING', 'DISCONNECTED'), self.window.notice.text())
        self.assertTrue(self.window.state.markets, 'actual injected core must supply the read model')

    def test_three_environments_use_real_ipc_and_never_mix_books_or_implicitly_connect(self):
        broker = self.start_synthetic_host(Environment.BROKER_SIMULATION)
        live = self.start_synthetic_host(Environment.LIVE)
        manager = self.manager_with(broker, live)
        client = self.show_manager(manager)
        self.create_draft_in_visible_wizard('LOCAL_ONLY_DRAFT')
        local_version = self.window.state.version
        self.choose_environment(Environment.BROKER_SIMULATION)
        self.assertEqual(self.window.state.environment, Environment.BROKER_SIMULATION)
        self.assertEqual(self.window.state.account_ref, 'test-stock')
        self.assertEqual(self.window.state.strategies, ())
        self.assertEqual(self.window.state.engine_state, 'DISCONNECTED')
        self.assertFalse((broker.root / 'fault-port.jsonl').exists(), 'opening a mode must not connect even its fake factory')
        self.assertIsNone(self.window.state.daily_pnl)
        self.assertFalse(self.window.state.financial_facts_verified)
        self.assertIn(ui_text('m2t.facts_pending'), self.window.overview_status.text())
        self.assertEqual(self.window.dashboard.data_help.details.text(), ui_text('v2.context_facts_pending'))
        self.assertEqual(self.window.dashboard.data_help.button.accessibleDescription(), ui_text('v2.context_facts_pending'))
        self.assertIn('尚未核對', self.window.summary.text())
        with patch.object(self.window, '_confirm', return_value=True):
            self.window.command(UiAction.CONNECT_READ_ONLY)
        self.drain()
        self.assertNotEqual(self.window.notice.text(), ui_text('v2.completed'))
        self.wait_for_connected_core()
        self.create_draft_in_visible_wizard('BROKER_LABELLED_SYNTHETIC_DRAFT', one_day=True)
        self.assertEqual(self.window.state.strategies[0].environment, Environment.BROKER_SIMULATION)
        self.choose_environment(Environment.LIVE)
        self.assertEqual(self.window.state.strategies, ())
        self.assertFalse((live.root / 'fault-port.jsonl').exists())
        self.assertFalse(self.window.state.financial_facts_verified)
        self.choose_environment(Environment.LOCAL)
        self.assertEqual([s.name for s in self.window.state.strategies], ['LOCAL_ONLY_DRAFT'])
        self.assertGreaterEqual(self.window.state.version, local_version)
        restored = RuntimeContextManager(manager.base_root, manager.registry_path)
        self.assertEqual((restored.selected_context, restored.selected_account), ('local', 'local-stock'))
        self.assertEqual(client.snapshot().environment, Environment.LOCAL)
        trace = (broker.root / 'fault-port.jsonl').read_text(encoding='utf-8')
        self.assertIn('events_fault', trace)
        self.assertNotIn('FORBIDDEN_SUBMIT', trace)
        self.assertNotIn('FORBIDDEN_CANCEL', trace)

    def test_owned_cleanup_handles_real_ipc_version_change_without_bypassing_cas(self):
        manager = self.manager_with()
        client = manager.open_context('local', 'local-stock')
        original_execute = client.execute
        receipts = []

        def advance_once(command):
            if not receipts:
                stopped = original_execute(UiCommand(UiAction.STOP_NEW, command.expected_version))
                self.assertTrue(stopped.accepted)
            receipt = original_execute(command)
            receipts.append(receipt)
            return receipt

        with patch.object(client, 'execute', side_effect=advance_once):
            close_owned_test_context(client)
        self.assertEqual([(r.accepted, r.code) for r in receipts], [(False, 'state_conflict'), (True, 'completed')])

    def test_wrong_running_identity_is_not_relaunched_or_silently_local(self):
        launch = self.start_synthetic_host(Environment.BROKER_SIMULATION)
        session = read_session(launch.root)
        wrong = replace(launch, environment=Environment.LIVE)
        with patch('quantlab.trading.runtime.context_client.subprocess.Popen', side_effect=AssertionError('must retain running host')):
            with self.assertRaises(DomainError):
                ensure_engine(launch.root, launch=wrong, configuration_id=load_profile(launch.profile_path).source_sha256)
        self.assertEqual(read_session(launch.root).process_id, session.process_id)
        self.assertEqual(ContextIpcFacade(launch).snapshot().environment, Environment.BROKER_SIMULATION)

    def test_standard_disconnected_launch_without_profile_keeps_financial_facts_unknown(self):
        manager = self.manager_with()
        context_id = manager.configure_launch(Environment.LIVE, 'explicit-pending-account', None)
        pending = RuntimeLaunch(manager.base_root / 'context-engines' / context_id, Environment.LIVE, account_ref='explicit-pending-account')
        self.launches.append(pending)
        self.show_manager(manager)
        self.choose_environment(Environment.LIVE)
        state = self.window.state
        self.assertEqual((state.context_id, state.account_ref, state.environment), (context_id, pending.account_ref, Environment.LIVE))
        self.assertEqual(state.engine_state, 'DISCONNECTED')
        self.assertEqual(state.accounts, ())
        self.assertIsNone(state.daily_pnl)
        self.assertIsNone(state.remaining_risk)
        self.assertFalse(state.financial_facts_verified)
        self.assertEqual(state.configuration_id, 'UNCONFIGURED:LIVE:explicit-pending-account')
        self.assertEqual(state.quote_status, 'NO_DATA')
        self.assertEqual(self.window.overview_status.text(), ui_text('m2t.facts_pending'))
        self.assertIn('空表不代表沒有持倉', self.window.dashboard.data_help.details.text())
        self.assertEqual(self.window.dashboard.data_help.button.accessibleDescription(), ui_text('v2.context_facts_pending'))
        self.window.command(UiAction.CHECK_READINESS)
        self.drain()
        self.assertIsNotNone(self.window.state.broker_readiness)
        self.assertFalse(self.window.state.broker_readiness.external_verified)
        self.assertEqual(self.window.state.positions, ())
        self.assertFalse((pending.root / 'engine-v2.sqlite').exists(), 'metadata readiness must not fabricate a trading engine')

    def test_failed_profile_target_retains_current_data_and_selector(self):
        launch = self.start_synthetic_host(Environment.BROKER_SIMULATION)
        manager = self.manager_with(launch)
        self.show_manager(manager)
        self.create_draft_in_visible_wizard('RETAINED_LOCAL_DRAFT')
        before = self.window.state
        # A changed pinned profile is a configuration mismatch, not permission
        # to replace the existing engine or erase the selected local book.
        launch.profile_path.write_bytes(launch.profile_path.read_bytes() + b' ')
        newer = RuntimeContextManager(manager.base_root, manager.registry_path)
        self.window.facade = CompositeFacade(newer, 'local', newer.open_context('local', 'local-stock'))
        self.window.apply_state(self.window.facade.snapshot())
        self.choose_environment(Environment.BROKER_SIMULATION)
        self.assertEqual(self.window.state.context_id, 'local')
        self.assertEqual(self.window.state.strategies, before.strategies)
        self.assertEqual(self.window.environment.currentData(), Environment.LOCAL)
        self.assertEqual(tuple(self.window.account.currentData()), ('local', 'local-stock'))
        self.assertIn(ui_text('v2.local'), self.window.notice.text())
        self.assertEqual(newer.selected_context, 'local')


# The installed 0.4.0 showed 'sector data read failed' on every refresh: ContextIpcFacade.request did not accept the
# sector keywords, and the sector widget tests used fake facades, so no test crossed this boundary.
class Offline:
    connected = False

    def snapshots(self, instruments):
        return ()


class SectorTransportTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.launch = RuntimeLaunch(root, Environment.BROKER_SIMULATION, account_ref='sinopac-pending', sinopac=True)
        service = SectorService(lambda: (), Offline(), lambda: datetime.now(timezone.utc))
        store = SectorGroupStore(root / 'sector_groups.json')
        self.bundle = SimpleNamespace(
            launch=self.launch,
            account_refs=('sinopac-pending',),
            sector=service,
            sector_groups=SectorGroupEditor(store, lambda: (), service.recompute),
            sector_settings=SectorAlertSettings(root / 'settings.json'),
        )
        self.minutes = SectorMinuteStore((root / 'market' / 'sector_minutes.sqlite3').resolve())
        self.addCleanup(self.minutes.close)
        self.bundle.sector_history = lambda query: sector_history(self.minutes, query, lambda group_id: group_id.upper())
        self.client = ContextIpcFacade(self.launch)

    def call(self, method, *args):
        with patch('quantlab.trading.runtime.ipc.read_session') as session, patch('quantlab.trading.runtime.ipc.Client') as connection:
            session.return_value.key = b'test'
            wire = connection.return_value.__enter__.return_value
            wire.poll.return_value = True

            def reply(_):
                request = loads(wire.send_bytes.call_args.args[0].decode('utf-8'))
                return dumps(replace(_dispatch(self.bundle, request), request_id=request.request_id)).encode('utf-8')

            wire.recv_bytes.side_effect = reply
            result = getattr(self.client, method)(*args)
            return result, loads(wire.send_bytes.call_args.args[0].decode('utf-8'))

    def test_board_goes_through_the_context_facade_and_the_dispatcher(self):
        view, sent = self.call('sector_board', SectorQuery(''))
        self.assertIsInstance(view, SectorBoardView)
        self.assertEqual((view.state, sent.operation, sent.sector), ('OFFLINE', Operation.SECTOR_BOARD, SectorQuery('')))

    def test_group_list_goes_through_the_context_facade_and_the_dispatcher(self):
        view, sent = self.call('sector_groups', SectorGroupsCommand())
        self.assertIsInstance(view, SectorGroupsView)
        self.assertEqual(sent.operation, Operation.SECTOR_GROUPS)

    def test_history_goes_through_the_context_facade_and_the_dispatcher(self):
        minute = datetime(2026, 11, 12, 10, 5, tzinfo=timezone(timedelta(hours=8)))
        self.minutes.append((MinuteStat(minute, 'g1', 7, 70, 120, -35, 4000, 1, 0, 5, True),), minute.date())
        days, sent = self.call('sector_history', SectorHistoryQuery())
        self.assertEqual((days.days, sent.operation, sent.sector_history), (('2026-11-12',), Operation.SECTOR_HISTORY, SectorHistoryQuery()))
        view, sent = self.call('sector_history', SectorHistoryQuery('2026-11-12', '10:05'))
        self.assertEqual((view.trade_date, view.minutes, view.minute), ('2026-11-12', ('10:05',), '10:05'))
        self.assertEqual(view.rows, (HistoryRow('g1', 'G1', -35, 120, 4000, 1, 7, 5, True),))
        self.assertEqual(sent.sector_history, SectorHistoryQuery('2026-11-12', '10:05'))

    def test_settings_read_and_save_go_through_the_context_facade_and_the_dispatcher(self):
        params, sent = self.call('sector_settings')
        self.assertEqual((params, sent.operation, sent.sector_params), (SectorAlertParams(), Operation.SECTOR_SETTINGS, None))
        saved, sent = self.call('sector_settings', params)
        self.assertEqual((saved, sent.sector_params), (params, params))


# The same lesson for the screener: the desktop only ever reaches the engine through ContextIpcFacade, so the query and the
# thresholds must arrive intact at the dispatcher and come back as typed views.
class ScreenerTransportTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.launch = RuntimeLaunch(root, Environment.BROKER_SIMULATION, account_ref='sinopac-pending', sinopac=True)
        taipei = timezone(timedelta(hours=8))
        now = datetime(2026, 11, 9, 10, 0, tzinfo=taipei)
        stocks = (WatchInstrument('TWSE:1234', WatchKind.STOCK, 'TSE', '1234', '甲', '24'),)
        self.requests = []
        history = SimpleNamespace(
            request=lambda instrument, start, end, priority=0: self.requests.append((instrument.code, priority)),
            is_backfilling=lambda instrument_id: False,
            state=lambda: SimpleNamespace(history_error=()),
        )
        store = SimpleNamespace(instrument_ids=lambda: (), minute_extent=lambda instrument_id: None, missing_ranges=lambda instrument_id, start, end: ())
        self.preferences = MarketTerminalSettings(root / 'settings.json')
        screener = StockScreener(lambda: self.preferences.screener, lambda: stocks, history, lambda *args: None)
        row = QuoteRow('1234', Decimal(110), Decimal(10), '', 2000, 40_000_000, Decimal(4), now, Decimal(100), Decimal('110.5'), Decimal(99))
        screener.on_round(now, {'1234': row})
        board = ScreenerBoard(lambda: 'LIVE', lambda: now, lambda: stocks, screener, store, history, lambda: self.preferences.screener)
        self.bundle = SimpleNamespace(launch=self.launch, account_refs=('sinopac-pending',), screener_board=board, market_preferences=self.preferences)
        self.client = ContextIpcFacade(self.launch)

    def call(self, method, *args):
        with patch('quantlab.trading.runtime.ipc.read_session') as session, patch('quantlab.trading.runtime.ipc.Client') as connection:
            session.return_value.key = b'test'
            wire = connection.return_value.__enter__.return_value
            wire.poll.return_value = True

            def reply(_):
                request = loads(wire.send_bytes.call_args.args[0].decode('utf-8'))
                return dumps(replace(_dispatch(self.bundle, request), request_id=request.request_id)).encode('utf-8')

            wire.recv_bytes.side_effect = reply
            result = getattr(self.client, method)(*args)
            return result, loads(wire.send_bytes.call_args.args[0].decode('utf-8'))

    def test_the_list_query_pattern_and_download_id_reach_the_dispatcher_and_the_view_comes_back_typed(self):
        view, sent = self.call('screener', ScreenerQuery('SURGE', 'RED'))
        self.assertIsInstance(view, ScreenerView)
        self.assertEqual((sent.operation, sent.screener), (Operation.SCREENER, ScreenerQuery('SURGE', 'RED')))
        self.assertEqual(([row.code for row in view.rows], view.rows[0].label, view.state, view.min_volume_lots), (['1234'], 'SURGE_RED', 'LIVE', 500))
        black, _ = self.call('screener', ScreenerQuery('SURGE', 'BLACK'))
        self.assertEqual(black.rows, ())

    def test_a_download_id_queues_the_download_in_the_engine(self):
        self.requests.clear()
        _, sent = self.call('screener', ScreenerQuery('DOWNLOADED', download_id='TWSE:1234'))
        self.assertEqual(sent.screener, ScreenerQuery('DOWNLOADED', 'ALL', 'TWSE:1234'))
        self.assertEqual(self.requests, [('1234', 10_000)])

    def test_the_other_lists_cross_the_wire_too(self):
        for list_id, state in (('BREAKOUT', 'ACCUMULATING'), ('DOWNLOADED', 'LIVE')):
            view, sent = self.call('screener', ScreenerQuery(list_id))
            self.assertEqual((view.list_id, view.state, sent.screener.list_id), (list_id, state, list_id))

    def test_settings_read_and_save_go_through_the_facade_and_persist_in_settings_json(self):
        params, sent = self.call('screener_settings')
        self.assertEqual((params, sent.operation, sent.screener_params), (ScreenerParams(), Operation.SCREENER_SETTINGS, None))
        changed = replace(params, surge_ratio=Decimal(4), quiet_amount=80_000_000, download_black=True)
        saved, sent = self.call('screener_settings', changed)
        self.assertEqual((saved, sent.screener_params), (changed, changed))
        self.assertEqual(MarketTerminalSettings(Path(self.temp.name) / 'settings.json').screener, changed)  # a restart keeps it
        self.assertEqual(self.preferences.screener, changed)  # and the running screener reads it on its next round


class ResearchStrategyTransportTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.launch = RuntimeLaunch(root, Environment.BROKER_SIMULATION, account_ref='sinopac-pending', sinopac=True)
        trade = ResearchTradeView('leg1', 1, date(2026, 5, 4), Decimal('20000'), date(2026, 5, 6), Decimal('20120'), Decimal('120'), 'rule_exit')
        row10 = ResearchStrategyRow(
            'ES10', 'ENTER', 1, 'leg1', '', Decimal('210.5'), Decimal('3500'), 8, trades=(trade,), trade_count=1, win_count=1, net_points=Decimal('120')
        )
        row18 = ResearchStrategyRow('ES18', 'NONE')
        self.expected = ResearchStrategyView(
            'TAIFEX:TMFR1',
            'READY',
            data_date=date(2026, 5, 6),
            last_close=Decimal('20180'),
            first_date=date(2025, 5, 6),
            sessions=240,
            next_settlement=date(2026, 5, 20),
            rows=(row10, row18),
        )
        self.seen = []
        board = SimpleNamespace(view=lambda query: (self.seen.append(query), self.expected)[1])
        self.bundle = SimpleNamespace(launch=self.launch, account_refs=('sinopac-pending',), research_strategies=board)
        self.client = ContextIpcFacade(self.launch)

    def call(self, query):
        with patch('quantlab.trading.runtime.ipc.read_session') as session, patch('quantlab.trading.runtime.ipc.Client') as connection:
            session.return_value.key = b'test'
            wire = connection.return_value.__enter__.return_value
            wire.poll.return_value = True

            def reply(_):
                request = loads(wire.send_bytes.call_args.args[0].decode('utf-8'))
                return dumps(replace(_dispatch(self.bundle, request), request_id=request.request_id)).encode('utf-8')

            wire.recv_bytes.side_effect = reply
            result = self.client.research_strategies(query)
            return result, loads(wire.send_bytes.call_args.args[0].decode('utf-8'))

    def test_query_reaches_dispatcher_and_nested_view_comes_back_typed(self):
        query = ResearchStrategyQuery('TAIFEX:TMFR1')
        view, sent = self.call(query)
        self.assertEqual((sent.operation, sent.research_strategy), (Operation.RESEARCH_STRATEGIES, query))
        self.assertEqual(self.seen, [query])
        self.assertEqual(view, self.expected)
        self.assertIsInstance(view.rows[0], ResearchStrategyRow)
        self.assertIsInstance(view.rows[0].trades[0], ResearchTradeView)

    def test_missing_board_on_bundle_returns_offline_view(self):
        self.bundle.research_strategies = None
        view, sent = self.call(ResearchStrategyQuery('TAIFEX:TXFR1'))
        self.assertEqual(sent.operation, Operation.RESEARCH_STRATEGIES)
        self.assertEqual((view.instrument_id, view.state, view.rows), ('TAIFEX:TXFR1', 'OFFLINE', ()))


@dataclass(frozen=True)
class _FakeUiState:
    engine_state: str
    environment: Environment = Environment.LOCAL
    account_ref: str = 'local-stock'
    configuration_id: str = 'cfg-local'
    context_id: str = 'local'
    version: int = 1
    accounts: tuple[AccountView, ...] = (
        AccountView('local-stock', Environment.LOCAL, Market.STOCK, Decimal('60000'), 'READY'),
        AccountView('local-futures', Environment.LOCAL, Market.INDEX_FUTURE, Decimal('40000'), 'READY'),
    )
    financial_facts_verified: bool = True


class ContextIpcClosedCacheTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.launch = RuntimeLaunch(Path(self.temp.name).resolve() / 'local', Environment.LOCAL, account_ref='local-stock')
        self.root_key = self.launch.root.resolve()
        self.addCleanup(self._cleanup_root)

    def _cleanup_root(self):
        with context_client._STATE_LOCK:
            context_client._CLOSED.pop(self.root_key, None)
            context_client._CLOSED_IDENTITY.pop(self.root_key, None)
            context_client._STARTED.pop(self.root_key, None)
            context_client._CLOSE_EPOCH.pop(self.root_key, None)
            context_client._LAUNCH_EPOCH.pop(self.root_key, None)
            context_client._OBSERVED_LIVE.pop(self.root_key, None)

    def _session(self, pid: int) -> Session:
        return _make_session(self.root_key, pid, f'closed-cache-{pid}')

    def record_shutdown(self, facade, closed_state, *, pid=4100, drop_session=False):
        session = self._session(pid)
        current_session = [session]
        sent_request_id = ['']

        def fake_read_session(_path):
            if current_session[0] is None:
                raise FileNotFoundError('session removed')
            return current_session[0]

        class _Wire:
            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return False

            def send_bytes(self, raw):
                sent_request_id[0] = loads(raw.decode('utf-8')).request_id

            def poll(self, timeout):
                if timeout != 10:
                    raise AssertionError(f'unexpected timeout {timeout!r}')
                return True

            def recv_bytes(self, _max_bytes):
                if drop_session:
                    current_session[0] = None
                return b'authenticated-closed-reply'

        def fake_client(address, *, family=None, authkey=None):
            if (address, family, authkey) != (session.address, session.family, session.key):
                raise AuthenticationError('session auth mismatch')
            return _Wire()

        def fake_loads(_raw):
            return Response(sent_request_id[0], state=closed_state, receipt=UiReceipt(True, 'completed', ''))

        with (
            patch('quantlab.trading.runtime.ipc.read_session', side_effect=fake_read_session),
            patch('quantlab.trading.runtime.context_client.read_session', side_effect=fake_read_session),
            patch('quantlab.trading.runtime.ipc.Client', side_effect=fake_client),
            patch('quantlab.trading.runtime.ipc.loads', side_effect=fake_loads),
        ):
            receipt = facade.execute(UiCommand(UiAction.SHUTDOWN_ENGINE, 1))
        self.assertTrue(receipt.accepted)
        self.assertIsNone(facade.closed_state)
        return receipt

    def test_authenticated_shutdown_cached_by_pid_and_falls_back_when_dead_or_missing(self):
        facade1 = ContextIpcFacade(self.launch, 'cfg-local')
        facade2 = ContextIpcFacade(self.launch, 'cfg-local')
        closed = _FakeUiState('CLOSED', version=4)
        self.record_shutdown(facade1, closed, pid=4100, drop_session=True)
        self.assertEqual(context_client._CLOSED.get(self.root_key), (closed, 4100))

        with (
            patch('quantlab.trading.runtime.context_client.read_session', side_effect=FileNotFoundError('missing')),
            patch('quantlab.trading.runtime.context_client._alive', return_value=False),
            patch.object(IpcFacade, 'snapshot', side_effect=OSError('closed')) as snap,
        ):
            self.assertEqual(facade2.snapshot(), closed)
            self.assertEqual(facade1.snapshot(), closed)
            self.assertEqual(snap.call_count, 2)

        with (
            patch('quantlab.trading.runtime.context_client.read_session', return_value=self._session(4100)),
            patch('quantlab.trading.runtime.context_client._alive', return_value=False),
            patch.object(IpcFacade, 'snapshot', side_effect=EOFError('eof')) as snap,
        ):
            self.assertEqual(facade2.snapshot(), closed)
            self.assertEqual(facade1.snapshot(), closed)
            self.assertEqual(snap.call_count, 2)

    def test_same_live_pid_refuses_fallback_and_preserves_cache_until_dead(self):
        facade1 = ContextIpcFacade(self.launch, 'cfg-local')
        facade2 = ContextIpcFacade(self.launch, 'cfg-local')
        closed = _FakeUiState('CLOSED', version=4)
        self.record_shutdown(facade1, closed, pid=4100)

        for error in (OSError('busy'), EOFError('partial')):
            with (
                patch('quantlab.trading.runtime.context_client.read_session', return_value=self._session(4100)),
                patch('quantlab.trading.runtime.context_client._alive', return_value=True),
                patch.object(IpcFacade, 'snapshot', side_effect=error) as snap,
            ):
                with self.assertRaises(type(error)):
                    facade2.snapshot()
                with self.assertRaises(type(error)):
                    facade1.snapshot()
                self.assertEqual(snap.call_count, 2)
            self.assertEqual(context_client._CLOSED.get(self.root_key), (closed, 4100))

        with (
            patch('quantlab.trading.runtime.context_client.read_session', return_value=self._session(4100)),
            patch('quantlab.trading.runtime.context_client._alive', return_value=False),
            patch.object(IpcFacade, 'snapshot', side_effect=OSError('closed')) as snap,
        ):
            self.assertEqual(facade2.snapshot(), closed)
            self.assertEqual(facade1.snapshot(), closed)
            self.assertEqual(snap.call_count, 2)

    def test_new_session_pid_rejects_and_discards_prior_closure(self):
        facade1 = ContextIpcFacade(self.launch, 'cfg-local')
        facade2 = ContextIpcFacade(self.launch, 'cfg-local')
        closed = _FakeUiState('CLOSED', version=4)
        self.record_shutdown(facade1, closed, pid=4100)

        with (
            patch('quantlab.trading.runtime.context_client.read_session', return_value=self._session(4200)),
            patch('quantlab.trading.runtime.context_client._alive', return_value=True),
            patch.object(IpcFacade, 'snapshot', side_effect=EOFError('restart read failure')) as snap,
        ):
            with self.assertRaises(EOFError):
                facade2.snapshot()
            snap.assert_called_once()
        self.assertNotIn(self.root_key, context_client._CLOSED)

        with (
            patch('quantlab.trading.runtime.context_client.read_session', side_effect=FileNotFoundError('missing')),
            patch('quantlab.trading.runtime.context_client._alive', return_value=False),
            patch.object(IpcFacade, 'snapshot', side_effect=OSError('down')) as snap,
        ):
            with self.assertRaises(OSError):
                facade1.snapshot()
            with self.assertRaises(OSError):
                facade2.snapshot()
            self.assertEqual(snap.call_count, 2)

    def test_successful_open_snapshot_invalidates_prior_closure_across_facades(self):
        for seen_by in ('second_facade', 'original_facade'):
            with self.subTest(seen_by=seen_by):
                context_client._CLOSED.pop(self.root_key, None)
                facade1 = ContextIpcFacade(self.launch, 'cfg-local')
                facade2 = ContextIpcFacade(self.launch, 'cfg-local')
                closed = _FakeUiState('CLOSED', version=4)
                opened = _FakeUiState('STOPPED', version=1)
                self.record_shutdown(facade1, closed, pid=4100)

                probe = facade2 if seen_by == 'second_facade' else facade1
                with patch.object(IpcFacade, 'snapshot', return_value=opened) as snap:
                    self.assertEqual(probe.snapshot(), opened)
                    snap.assert_called_once()
                self.assertNotIn(self.root_key, context_client._CLOSED)

                with (
                    patch('quantlab.trading.runtime.context_client.read_session', side_effect=FileNotFoundError('missing')),
                    patch('quantlab.trading.runtime.context_client._alive', return_value=False),
                    patch.object(IpcFacade, 'snapshot', side_effect=OSError('read failed after restart')) as snap,
                ):
                    with self.assertRaises(OSError):
                        facade2.snapshot()
                    with self.assertRaises(OSError):
                        facade1.snapshot()
                    self.assertEqual(snap.call_count, 2)

    def test_live_started_process_and_configuration_mismatch_reject_fallback(self):
        facade1 = ContextIpcFacade(self.launch, 'cfg-local')
        facade2 = ContextIpcFacade(self.launch, 'cfg-local')
        closed = _FakeUiState('CLOSED', version=4)
        self.record_shutdown(facade1, closed, pid=4100)

        fake_proc = Mock(pid=7777)
        fake_proc.poll.return_value = None
        with (
            patch.dict(context_client._STARTED, {self.root_key: fake_proc}),
            patch('quantlab.trading.runtime.context_client.read_session', side_effect=FileNotFoundError('missing')),
            patch('quantlab.trading.runtime.context_client._alive', side_effect=lambda pid: pid == 7777),
            patch.object(IpcFacade, 'snapshot', side_effect=OSError('starting')) as snap,
        ):
            with self.assertRaises(OSError):
                facade2.snapshot()
            with self.assertRaises(OSError):
                facade1.snapshot()
            self.assertEqual(snap.call_count, 2)

        mismatched = (
            ('configuration_id', ContextIpcFacade(self.launch, 'cfg-other')),
            ('environment', ContextIpcFacade(replace(self.launch, environment=Environment.BROKER_SIMULATION, account_ref='sinopac-test'), 'cfg-local')),
        )
        for label, other in mismatched:
            with self.subTest(mismatch=label):
                self.record_shutdown(facade1, closed, pid=4100)
                with (
                    patch('quantlab.trading.runtime.context_client.read_session', side_effect=FileNotFoundError('missing')),
                    patch('quantlab.trading.runtime.context_client._alive', return_value=False),
                    patch.object(IpcFacade, 'snapshot', side_effect=OSError('down')) as snap,
                ):
                    with self.assertRaises((OSError, DomainError)):
                        other.snapshot()
                    snap.assert_called_once()


def _make_ui_state(
    engine_state: str = 'STOPPED',
    *,
    environment: Environment = Environment.LOCAL,
    account_ref: str = 'local-stock',
    configuration_id: str = 'cfg-local',
    context_id: str = 'local',
    version: int = 1,
    accounts: tuple[AccountView, ...] | None = None,
) -> UiState:
    if accounts is None:
        if environment is Environment.LOCAL:
            accounts = (
                AccountView('local-stock', Environment.LOCAL, Market.STOCK, Decimal('60000'), 'READY'),
                AccountView('local-futures', Environment.LOCAL, Market.INDEX_FUTURE, Decimal('40000'), 'READY'),
            )
        else:
            accounts = (AccountView(account_ref, environment, Market.STOCK, Decimal('60000'), 'READY'),)
    return UiState(
        environment=environment,
        account_ref=account_ref,
        engine_state=engine_state,
        policy_label='local',
        allocated_cash=Decimal('100000'),
        daily_pnl=Decimal('0'),
        remaining_risk=Decimal('2000'),
        quote_status='LIVE',
        version=version,
        trading_day='2026-10-27',
        synthetic_data=True,
        accounts=accounts,
        context_id=context_id,
        configuration_id=configuration_id,
    )


def _make_session(root: Path, pid: int, tag: str, *, family: str | None = None, address: str | None = None) -> Session:
    actual_family = family or ('AF_PIPE' if os.name == 'nt' else 'AF_UNIX')
    if address is not None:
        actual_address = address
    elif actual_family == 'AF_PIPE':
        actual_address = f'\\\\.\\pipe\\markauto-v2-{tag}'
    else:
        actual_address = str(root / f'engine-{tag}.sock')
    key = sha256(f'auth-{tag}-{pid}'.encode('utf-8')).digest()
    return Session(actual_address, actual_family, key, pid)


@dataclass
class _MockEngine:
    tag: str
    session: Session
    state: UiState
    listening: bool = True
    market_selected: str = 'TWSE:2330'


class _MockAuthenticatedConnection:
    def __init__(self, bus: '_AuthenticatedMockBus', engine: _MockEngine):
        self._bus = bus
        self._engine = engine
        self._request: Request | None = None

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def send_bytes(self, payload: bytes) -> None:
        decoded = loads(payload.decode('utf-8'))
        if not isinstance(decoded, Request):
            raise AssertionError(f'expected typed Request, got {type(decoded)!r}')
        self._request = decoded

    def poll(self, timeout: float) -> bool:
        if timeout != 10:
            raise AssertionError(f'expected 10s local IPC poll deadline, got {timeout!r}')
        return True

    def recv_bytes(self, _maxlength: int) -> bytes:
        assert self._request is not None
        request = self._request
        hook = self._bus.before_reply
        if hook is not None:
            hook(self._engine, request)
        with self._bus.lock:
            action = request.command.action if request.command is not None else None
            self._bus.request_log.append((self._engine.tag, request.operation, action))
            if request.operation is Operation.SNAPSHOT:
                response = Response(request.request_id, state=self._engine.state)
            elif request.operation is Operation.MARKET_PREFERENCES:
                response = Response(request.request_id, market_selected=self._engine.market_selected)
            elif request.operation is Operation.COMMAND and request.command is not None and request.command.action is UiAction.SHUTDOWN_ENGINE:
                closed = replace(self._engine.state, engine_state='CLOSED', version=self._engine.state.version + 1)
                self._engine.state = closed
                response = Response(request.request_id, state=closed, receipt=UiReceipt(True, 'completed', ''))
            else:
                raise AssertionError(f'unexpected operation in mock bus: {request.operation!r}')
        return dumps(response).encode('utf-8')


class _AuthenticatedMockBus:
    def __init__(self):
        self.lock = Lock()
        self.engines_by_address: dict[str, _MockEngine] = {}
        self.active_session: Session | None = None
        self.session_error: Exception | None = None
        self.alive_pids: set[int] = set()
        self.request_log: list[tuple[str, Operation, UiAction | None]] = []
        self.before_reply = None
        self.on_context_read_session = None
        self.on_ipc_read_session = None

    def start(self, engine: _MockEngine) -> _MockEngine:
        with self.lock:
            engine.listening = True
            self.engines_by_address[engine.session.address] = engine
            self.active_session = engine.session
            self.session_error = None
            if engine.session.process_id > 0:
                self.alive_pids.add(engine.session.process_id)
        return engine

    def stop(self, engine: _MockEngine, *, remove_session: bool = True) -> None:
        with self.lock:
            engine.listening = False
            self.alive_pids.discard(engine.session.process_id)
            if remove_session and self.active_session == engine.session:
                self.active_session = None

    def set_metadata_missing(self, error: Exception | None = None) -> None:
        with self.lock:
            self.active_session = None
            self.session_error = error

    def restore_metadata(self, engine: _MockEngine) -> None:
        with self.lock:
            self.active_session = engine.session
            self.session_error = None

    def _read_session(self, root: Path, hook) -> Session:
        if hook is not None:
            overridden = hook(root)
            if overridden is not None:
                return overridden
        with self.lock:
            if self.session_error is not None:
                raise self.session_error
            if self.active_session is None:
                raise FileNotFoundError(root / 'engine-session-v2.json')
            return self.active_session

    def read_session_for_context(self, root: Path) -> Session:
        return self._read_session(root, self.on_context_read_session)

    def read_session_for_ipc(self, root: Path) -> Session:
        return self._read_session(root, self.on_ipc_read_session)

    def client(self, address: str, *, family: str | None = None, authkey: bytes | None = None) -> _MockAuthenticatedConnection:
        with self.lock:
            engine = self.engines_by_address.get(address)
            if engine is None or not engine.listening:
                raise ConnectionRefusedError(f'no mock engine listening at {address}')
            if family != engine.session.family:
                raise OSError(f'endpoint family mismatch: {family!r} != {engine.session.family!r}')
            if authkey != engine.session.key:
                raise AuthenticationError('mock local IPC authkey mismatch')
        return _MockAuthenticatedConnection(self, engine)

    def alive(self, process_id: int) -> bool:
        if process_id <= 0:
            return True
        with self.lock:
            return process_id in self.alive_pids


class ContextIpcAuthenticatedRaceTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve() / 'local'
        self.root.mkdir(parents=True, exist_ok=True)
        self.launch = RuntimeLaunch(self.root, Environment.LOCAL, account_ref='local-stock')
        self.root_key = self.root.resolve()
        self._clear_root_state()
        self.addCleanup(self._clear_root_state)

    def _clear_root_state(self):
        with context_client._STATE_LOCK:
            context_client._CLOSED.pop(self.root_key, None)
            context_client._STARTED.pop(self.root_key, None)
            context_client._CLOSE_EPOCH.pop(self.root_key, None)
            context_client._LAUNCH_EPOCH.pop(self.root_key, None)
            for attr in ('_CLOSED_IDENTITY', '_OBSERVED_LIVE'):
                mapping = getattr(context_client, attr, None)
                if isinstance(mapping, dict):
                    mapping.pop(self.root_key, None)

    def _patch_bus(self, bus: _AuthenticatedMockBus):
        return (
            patch('quantlab.trading.runtime.ipc.read_session', side_effect=bus.read_session_for_ipc),
            patch('quantlab.trading.runtime.context_client.read_session', side_effect=bus.read_session_for_context),
            patch('quantlab.trading.runtime.ipc.Client', side_effect=bus.client),
            patch('quantlab.trading.runtime.context_client._alive', side_effect=bus.alive),
        )

    def _run_delayed_p_shutdown_with_external_q(self, observer_mode: str):
        bus = _AuthenticatedMockBus()
        engine_p = bus.start(_MockEngine('P', _make_session(self.root, 5101, 'p-old'), _make_ui_state('STOPPED', version=3)))
        facade1 = ContextIpcFacade(self.launch, 'cfg-local')
        facade2 = ContextIpcFacade(self.launch, 'cfg-local')
        self.assertNotIn(self.root_key, context_client._CLOSED)

        p_closed_ready = Event()
        release_p_writeback = Event()
        worker_errors: list[BaseException] = []
        orig_ipc_execute = IpcFacade.execute

        def paused_ipc_execute(target, command):
            receipt = orig_ipc_execute(target, command)
            if target is facade1 and command.action is UiAction.SHUTDOWN_ENGINE:
                self.assertIsNotNone(target.closed_state)
                self.assertEqual(target.closed_state.engine_state, 'CLOSED')
                p_closed_ready.set()
                self.assertTrue(release_p_writeback.wait(timeout=5), 'timed out waiting for release_p_writeback')
            return receipt

        p1, p2, p3, p4 = self._patch_bus(bus)
        with (
            p1,
            p2,
            p3,
            p4,
            patch.object(IpcFacade, 'execute', paused_ipc_execute),
            patch('quantlab.trading.runtime.context_client.subprocess.Popen', side_effect=AssertionError('external Q must not spawn via Popen')),
            patch('quantlab.trading.runtime.context_client._mark_launch', side_effect=AssertionError('external Q must not call _mark_launch')),
        ):

            def run_shutdown():
                try:
                    receipt = facade1.execute(UiCommand(UiAction.SHUTDOWN_ENGINE, 3))
                    self.assertTrue(receipt.accepted)
                except BaseException as exc:
                    worker_errors.append(exc)

            worker = Thread(target=run_shutdown, daemon=True)
            worker.start()
            self.assertTrue(p_closed_ready.wait(timeout=5), 'timed out waiting for P authenticated CLOSED reply')
            self.assertNotIn(self.root_key, context_client._CLOSED)

            # P exits cleanly and external Q starts on the same root without _mark_launch.
            bus.stop(engine_p, remove_session=True)
            engine_q = bus.start(_MockEngine('Q', _make_session(self.root, 5202, 'q-ext'), _make_ui_state('STOPPED', version=1)))

            if observer_mode == 'ensure_engine':
                discovered = ensure_engine(self.root, launch=self.launch, configuration_id='cfg-local')
                self.assertEqual(discovered.snapshot().engine_state, 'STOPPED')
                observer = discovered
            elif observer_mode == 'snapshot':
                self.assertEqual(facade2.snapshot().engine_state, 'STOPPED')
                observer = facade2
            elif observer_mode == 'stateless':
                self.assertEqual(facade2.market_preferences(), 'TWSE:2330')
                observer = facade2
            else:
                self.fail(f'unknown observer_mode {observer_mode}')

            # Release delayed P writeback; it must NOT recreate stale CLOSED for P.
            release_p_writeback.set()
            worker.join(timeout=5)
            self.assertFalse(worker.is_alive(), 'shutdown worker thread did not finish')
            if worker_errors:
                raise worker_errors[0]

            # Q remains alive, but session metadata temporarily fails with FileNotFoundError.
            bus.set_metadata_missing()
            for client in (facade1, facade2, observer):
                with self.assertRaises((OSError, EOFError)):
                    client.snapshot()
            self.assertNotIn(self.root_key, context_client._CLOSED)

            # Restoring metadata allows authenticated reads of Q with no re-sent shutdown command.
            bus.restore_metadata(engine_q)
            self.assertEqual(facade1.snapshot().engine_state, 'STOPPED')
            self.assertEqual(facade2.snapshot().engine_state, 'STOPPED')
            q_commands = [entry for entry in bus.request_log if entry[0] == 'Q' and entry[1] is Operation.COMMAND]
            self.assertEqual(q_commands, [])

    def test_delayed_p_shutdown_cannot_poison_external_q_discovered_by_ensure_engine_probe(self):
        self._run_delayed_p_shutdown_with_external_q('ensure_engine')

    def test_delayed_p_shutdown_cannot_poison_external_q_observed_by_snapshot(self):
        self._run_delayed_p_shutdown_with_external_q('snapshot')

    def test_delayed_p_shutdown_cannot_poison_external_q_observed_by_stateless_response(self):
        self._run_delayed_p_shutdown_with_external_q('stateless')

    def test_delayed_p_shutdown_cannot_poison_external_q_with_mismatched_context(self):
        cases = (
            (
                'environment',
                _make_ui_state('STOPPED', environment=Environment.BROKER_SIMULATION, account_ref='sim-stock', configuration_id='cfg-local'),
                'capability_missing',
            ),
            (
                'configuration_id',
                _make_ui_state('STOPPED', environment=Environment.LOCAL, account_ref='local-stock', configuration_id='cfg-other'),
                'startup_workspace_incompatible',
            ),
            (
                'account',
                _make_ui_state(
                    'STOPPED',
                    environment=Environment.LOCAL,
                    account_ref='other-account',
                    configuration_id='cfg-local',
                    accounts=(AccountView('other-account', Environment.LOCAL, Market.STOCK, Decimal('60000'), 'READY'),),
                ),
                'capability_missing',
            ),
        )
        for label, wrong_state, expected_code in cases:
            with self.subTest(mismatch=label):
                self._clear_root_state()
                bus = _AuthenticatedMockBus()
                engine_p = bus.start(_MockEngine('P', _make_session(self.root, 5101, f'p-{label}'), _make_ui_state('STOPPED', version=3)))
                facade1 = ContextIpcFacade(self.launch, 'cfg-local')
                facade2 = ContextIpcFacade(self.launch, 'cfg-local')

                p_closed_ready = Event()
                release_p_writeback = Event()
                worker_errors: list[BaseException] = []
                orig_ipc_execute = IpcFacade.execute

                def paused_ipc_execute(target, command):
                    receipt = orig_ipc_execute(target, command)
                    if target is facade1 and command.action is UiAction.SHUTDOWN_ENGINE:
                        p_closed_ready.set()
                        self.assertTrue(release_p_writeback.wait(timeout=5))
                    return receipt

                p1, p2, p3, p4 = self._patch_bus(bus)
                with p1, p2, p3, p4, patch.object(IpcFacade, 'execute', paused_ipc_execute):

                    def run_shutdown():
                        try:
                            self.assertTrue(facade1.execute(UiCommand(UiAction.SHUTDOWN_ENGINE, 3)).accepted)
                        except BaseException as exc:
                            worker_errors.append(exc)

                    worker = Thread(target=run_shutdown, daemon=True)
                    worker.start()
                    self.assertTrue(p_closed_ready.wait(timeout=5))

                    bus.stop(engine_p, remove_session=True)
                    bus.start(_MockEngine('Q', _make_session(self.root, 5202, f'q-{label}'), wrong_state))

                    with self.assertRaises(DomainError) as raised:
                        facade2.snapshot()
                    self.assertEqual(raised.exception.code, expected_code)

                    release_p_writeback.set()
                    worker.join(timeout=5)
                    self.assertFalse(worker.is_alive())
                    if worker_errors:
                        raise worker_errors[0]

                    bus.set_metadata_missing()
                    with self.assertRaises((OSError, EOFError)):
                        facade1.snapshot()
                    with self.assertRaises((OSError, EOFError)):
                        facade2.snapshot()
                    self.assertNotIn(self.root_key, context_client._CLOSED)

    def test_shutdown_binds_actual_authenticated_session_when_metadata_switches_before_request(self):
        bus = _AuthenticatedMockBus()
        engine_p = bus.start(_MockEngine('P', _make_session(self.root, 5101, 'p-pre'), _make_ui_state('STOPPED', version=3)))
        engine_q = _MockEngine('Q', _make_session(self.root, 5202, 'q-auth'), _make_ui_state('STOPPED', version=7))
        with bus.lock:
            bus.engines_by_address[engine_q.session.address] = engine_q
            bus.alive_pids.add(engine_q.session.process_id)

        # Simulate P -> Q switch between any independent context_client.read_session pre-read and the authenticated IPC request.
        def context_preread_then_switch(_root):
            with bus.lock:
                bus.active_session = engine_q.session
            return engine_p.session

        bus.on_context_read_session = context_preread_then_switch
        bus.on_ipc_read_session = lambda _root: engine_q.session

        facade1 = ContextIpcFacade(self.launch, 'cfg-local')
        facade2 = ContextIpcFacade(self.launch, 'cfg-local')

        p1, p2, p3, p4 = self._patch_bus(bus)
        with p1, p2, p3, p4:
            receipt = facade1.execute(UiCommand(UiAction.SHUTDOWN_ENGINE, 7))
            self.assertTrue(receipt.accepted)
            self.assertIsNone(facade1.closed_state)
            # Only Q received SHUTDOWN_ENGINE; cache must bind strictly to Q (5202), never P (5101).
            self.assertEqual(bus.request_log, [('Q', Operation.COMMAND, UiAction.SHUTDOWN_ENGINE)])
            cached = context_client._CLOSED.get(self.root_key)
            self.assertIsNotNone(cached)
            self.assertEqual(cached[1], 5202)
            # Secret auth keys must never be stored in cache entries.
            self.assertNotIn(engine_p.session.key.hex(), repr(cached))
            self.assertNotIn(engine_q.session.key.hex(), repr(cached))
            ident_map = getattr(context_client, '_CLOSED_IDENTITY', {})
            self.assertNotIn(engine_q.session.key.hex(), repr(ident_map))

            # Clear switch hooks and verify Q lifecycle against the cached Q identity.
            bus.on_context_read_session = None
            bus.on_ipc_read_session = None
            bus.restore_metadata(engine_q)
            engine_q.listening = False  # Q is still alive while shutting down -> must refuse fallback and keep Q cache.
            with self.assertRaises(OSError):
                facade2.snapshot()
            self.assertEqual(context_client._CLOSED.get(self.root_key)[1], 5202)

            # Once Q exits (even if Q's session file remains on disk), both facades see Q's CLOSED.
            bus.stop(engine_q, remove_session=False)
            self.assertEqual(facade1.snapshot().engine_state, 'CLOSED')
            self.assertEqual(facade2.snapshot().engine_state, 'CLOSED')
            self.assertEqual(facade2.snapshot().version, 8)

    def test_unprovable_or_unsupported_session_identity_refuses_closed_fallback(self):
        # (a) invalid/unknown PID <= 0 and (b) unsupported endpoint family/address
        bad_sessions = (
            ('zero_pid', _make_session(self.root, 0, 'bad-zero')),
            ('unsupported_inet', _make_session(self.root, 5301, 'bad-inet', family='AF_INET', address='127.0.0.1:19999')),
        )
        for label, bad_session in bad_sessions:
            with self.subTest(case=label):
                self._clear_root_state()
                bus = _AuthenticatedMockBus()
                engine = bus.start(_MockEngine('BAD', bad_session, _make_ui_state('STOPPED', version=2)))
                facade1 = ContextIpcFacade(self.launch, 'cfg-local')
                facade2 = ContextIpcFacade(self.launch, 'cfg-local')
                p1, p2, p3, p4 = self._patch_bus(bus)
                with p1, p2, p3, p4:
                    receipt = facade1.execute(UiCommand(UiAction.SHUTDOWN_ENGINE, 2))
                    self.assertTrue(receipt.accepted)
                    self.assertNotIn(self.root_key, context_client._CLOSED)
                    bus.stop(engine, remove_session=True)
                    with self.assertRaises((OSError, EOFError)):
                        facade1.snapshot()
                    with self.assertRaises((OSError, EOFError)):
                        facade2.snapshot()

        # (c) unauthenticated bypass mock that sets closed_state without running authenticated IPC
        with self.subTest(case='unauthenticated_bypass'):
            self._clear_root_state()
            facade1 = ContextIpcFacade(self.launch, 'cfg-local')
            facade2 = ContextIpcFacade(self.launch, 'cfg-local')
            closed = _make_ui_state('CLOSED', version=4)

            def fake_execute(target, _command):
                target.closed_state = closed
                return UiReceipt(True, 'completed', '')

            with (
                patch('quantlab.trading.runtime.context_client.read_session', return_value=_make_session(self.root, 5302, 'bypass')),
                patch.object(IpcFacade, 'execute', fake_execute),
            ):
                receipt = facade1.execute(UiCommand(UiAction.SHUTDOWN_ENGINE, 3))
            self.assertTrue(receipt.accepted)
            self.assertNotIn(self.root_key, context_client._CLOSED)
            with (
                patch('quantlab.trading.runtime.context_client.read_session', side_effect=FileNotFoundError('missing')),
                patch('quantlab.trading.runtime.context_client._alive', return_value=False),
                patch.object(IpcFacade, 'snapshot', side_effect=OSError('down')),
            ):
                with self.assertRaises(OSError):
                    facade2.snapshot()

    def test_same_pid_different_endpoint_distinguishes_replacement_q_from_p(self):
        # Subtest 1: delayed P writeback after Q (same PID 5101, new endpoint) observed live
        with self.subTest(case='delayed_writeback_same_pid_new_endpoint'):
            self._clear_root_state()
            bus = _AuthenticatedMockBus()
            engine_p = bus.start(_MockEngine('P', _make_session(self.root, 5101, 'pipe-p-1'), _make_ui_state('STOPPED', version=3)))
            facade1 = ContextIpcFacade(self.launch, 'cfg-local')
            facade2 = ContextIpcFacade(self.launch, 'cfg-local')

            p_closed_ready = Event()
            release_p_writeback = Event()
            worker_errors: list[BaseException] = []
            orig_ipc_execute = IpcFacade.execute

            def paused_ipc_execute(target, command):
                receipt = orig_ipc_execute(target, command)
                if target is facade1 and command.action is UiAction.SHUTDOWN_ENGINE:
                    p_closed_ready.set()
                    self.assertTrue(release_p_writeback.wait(timeout=5))
                return receipt

            p1, p2, p3, p4 = self._patch_bus(bus)
            with p1, p2, p3, p4, patch.object(IpcFacade, 'execute', paused_ipc_execute):

                def run_shutdown():
                    try:
                        self.assertTrue(facade1.execute(UiCommand(UiAction.SHUTDOWN_ENGINE, 3)).accepted)
                    except BaseException as exc:
                        worker_errors.append(exc)

                worker = Thread(target=run_shutdown, daemon=True)
                worker.start()
                self.assertTrue(p_closed_ready.wait(timeout=5))

                bus.stop(engine_p, remove_session=True)
                engine_q = bus.start(_MockEngine('Q', _make_session(self.root, 5101, 'pipe-q-2'), _make_ui_state('STOPPED', version=1)))
                self.assertEqual(facade2.snapshot().engine_state, 'STOPPED')

                release_p_writeback.set()
                worker.join(timeout=5)
                self.assertFalse(worker.is_alive())
                if worker_errors:
                    raise worker_errors[0]

                bus.set_metadata_missing()
                with self.assertRaises((OSError, EOFError)):
                    facade1.snapshot()
                with self.assertRaises((OSError, EOFError)):
                    facade2.snapshot()
                self.assertNotIn(self.root_key, context_client._CLOSED)

                bus.restore_metadata(engine_q)
                self.assertEqual(facade2.snapshot().engine_state, 'STOPPED')

        # Subtest 2: P cached CLOSED, then Q (same PID 5101, new endpoint) appears in metadata while IPC fails
        with self.subTest(case='fallback_detects_same_pid_new_endpoint'):
            self._clear_root_state()
            bus = _AuthenticatedMockBus()
            engine_p = bus.start(_MockEngine('P', _make_session(self.root, 5101, 'pipe-p-3'), _make_ui_state('STOPPED', version=3)))
            facade1 = ContextIpcFacade(self.launch, 'cfg-local')
            facade2 = ContextIpcFacade(self.launch, 'cfg-local')
            p1, p2, p3, p4 = self._patch_bus(bus)
            with p1, p2, p3, p4:
                self.assertTrue(facade1.execute(UiCommand(UiAction.SHUTDOWN_ENGINE, 3)).accepted)
                bus.stop(engine_p, remove_session=True)
                self.assertEqual(facade2.snapshot().engine_state, 'CLOSED')

                engine_q = bus.start(_MockEngine('Q', _make_session(self.root, 5101, 'pipe-q-4'), _make_ui_state('STOPPED', version=1)))
                engine_q.listening = False
                bus.alive_pids.discard(5101)  # even if PID probe says not alive, endpoint differs!
                with self.assertRaises(OSError):
                    facade2.snapshot()
                self.assertNotIn(self.root_key, context_client._CLOSED)

    def test_controls_normal_p_close_concurrent_same_p_read_alive_and_metadata_errors(self):
        # Positive control 1: normal authenticated P close with no Q -> both facades see CLOSED
        bus = _AuthenticatedMockBus()
        engine_p = bus.start(_MockEngine('P', _make_session(self.root, 5101, 'p-norm'), _make_ui_state('STOPPED', version=3)))
        facade1 = ContextIpcFacade(self.launch, 'cfg-local')
        facade2 = ContextIpcFacade(self.launch, 'cfg-local')
        p1, p2, p3, p4 = self._patch_bus(bus)
        with p1, p2, p3, p4:
            self.assertTrue(facade1.execute(UiCommand(UiAction.SHUTDOWN_ENGINE, 3)).accepted)
            # Same PID still alive -> refuses fallback, preserves cache
            engine_p.listening = False
            with self.assertRaises(OSError):
                facade1.snapshot()
            with self.assertRaises(OSError):
                facade2.snapshot()
            self.assertIn(self.root_key, context_client._CLOSED)

            # Metadata errors -> refuse fallback
            for err in (DomainError('validation_failed', 'corrupt'), ValueError('bad json'), PermissionError('locked')):
                with self.subTest(metadata_error=type(err).__name__):
                    bus.set_metadata_missing(err)
                    with self.assertRaises(type(err)):
                        facade2.snapshot()

            # P exits cleanly -> both facades see CLOSED (with dead P session on disk and after session removal)
            bus.restore_metadata(engine_p)
            bus.stop(engine_p, remove_session=False)
            self.assertEqual(facade1.snapshot().engine_state, 'CLOSED')
            self.assertEqual(facade2.snapshot().engine_state, 'CLOSED')
            bus.set_metadata_missing()
            self.assertEqual(facade1.snapshot().engine_state, 'CLOSED')
            self.assertEqual(facade2.snapshot().engine_state, 'CLOSED')

            # Unknown PID (process_id=0) in metadata -> must refuse fallback
            bus.active_session = _make_session(self.root, 0, 'unknown-pid')
            bus.session_error = None
            with self.assertRaises((OSError, EOFError)):
                facade2.snapshot()

        # Positive control 2: concurrent read to SAME P while P's shutdown is paused must NOT break normal P close
        self._clear_root_state()
        bus2 = _AuthenticatedMockBus()
        engine_p2 = bus2.start(_MockEngine('P', _make_session(self.root, 5102, 'p-same-read'), _make_ui_state('STOPPED', version=5)))
        f1 = ContextIpcFacade(self.launch, 'cfg-local')
        f2 = ContextIpcFacade(self.launch, 'cfg-local')
        p_ready = Event()
        release_p = Event()
        worker_errors: list[BaseException] = []
        orig_ipc_execute = IpcFacade.execute

        def paused_ipc_execute(target, command):
            receipt = orig_ipc_execute(target, command)
            if target is f1 and command.action is UiAction.SHUTDOWN_ENGINE:
                p_ready.set()
                self.assertTrue(release_p.wait(timeout=5))
            return receipt

        p1, p2, p3, p4 = self._patch_bus(bus2)
        with p1, p2, p3, p4, patch.object(IpcFacade, 'execute', paused_ipc_execute):

            def run_shutdown():
                try:
                    self.assertTrue(f1.execute(UiCommand(UiAction.SHUTDOWN_ENGINE, 5)).accepted)
                except BaseException as exc:
                    worker_errors.append(exc)

            worker = Thread(target=run_shutdown, daemon=True)
            worker.start()
            self.assertTrue(p_ready.wait(timeout=5))
            # A concurrent stateless request authenticated by the SAME P completes while P's writeback is paused.
            self.assertEqual(f2.market_preferences(), 'TWSE:2330')
            release_p.set()
            worker.join(timeout=5)
            self.assertFalse(worker.is_alive())
            if worker_errors:
                raise worker_errors[0]
            bus2.stop(engine_p2, remove_session=True)
            self.assertEqual(f1.snapshot().engine_state, 'CLOSED')
            self.assertEqual(f2.snapshot().engine_state, 'CLOSED')

    def test_controls_inflight_p_open_before_fresh_p_close_and_concurrent_mark_launch(self):
        # Negative control 1: in-flight P OPEN before fresh P close must NOT clear P's fresh CLOSED cache
        bus = _AuthenticatedMockBus()
        engine_p = bus.start(_MockEngine('P', _make_session(self.root, 5103, 'p-inflight'), _make_ui_state('STOPPED', version=2)))
        facade1 = ContextIpcFacade(self.launch, 'cfg-local')
        facade2 = ContextIpcFacade(self.launch, 'cfg-local')
        snap_in_flight = Event()
        release_snap = Event()
        snap_results: list[UiState] = []
        snap_errors: list[BaseException] = []
        first_snapshot = [True]

        p1, p2, p3, p4 = self._patch_bus(bus)
        with p1, p2, p3, p4:
            orig_stopped = engine_p.state

            def run_inflight_open():
                try:
                    snap_results.append(facade2.snapshot())
                except BaseException as exc:
                    snap_errors.append(exc)

            orig_ipc_request = IpcFacade.request

            def pause_after_stopped_response(target, operation, *, command=None, quotes=None, **fields):
                response = orig_ipc_request(target, operation, command=command, quotes=quotes, **fields)
                if target is facade2 and operation is Operation.SNAPSHOT and first_snapshot[0]:
                    first_snapshot[0] = False
                    self.assertEqual(response.state.engine_state, 'STOPPED')
                    snap_in_flight.set()
                    self.assertTrue(release_snap.wait(timeout=5))
                return response

            with patch.object(IpcFacade, 'request', pause_after_stopped_response):
                t = Thread(target=run_inflight_open, daemon=True)
                t.start()
                self.assertTrue(snap_in_flight.wait(timeout=5))
                self.assertTrue(facade1.execute(UiCommand(UiAction.SHUTDOWN_ENGINE, 2)).accepted)
                bus.stop(engine_p, remove_session=True)
                release_snap.set()
                t.join(timeout=5)
                self.assertFalse(t.is_alive())
                if snap_errors:
                    raise snap_errors[0]
                self.assertEqual(snap_results[0].engine_state, orig_stopped.engine_state)

            self.assertIn(self.root_key, context_client._CLOSED)
            self.assertEqual(facade1.snapshot().engine_state, 'CLOSED')
            self.assertEqual(facade2.snapshot().engine_state, 'CLOSED')

        # Negative control 2: in-process _mark_launch concurrent with paused P shutdown blocks stale P writeback
        self._clear_root_state()
        bus2 = _AuthenticatedMockBus()
        engine_p2 = bus2.start(_MockEngine('P', _make_session(self.root, 5104, 'p-mark'), _make_ui_state('STOPPED', version=2)))
        f1 = ContextIpcFacade(self.launch, 'cfg-local')
        f2 = ContextIpcFacade(self.launch, 'cfg-local')
        p_ready = Event()
        release_p = Event()
        worker_errors: list[BaseException] = []
        orig_ipc_execute = IpcFacade.execute

        def paused_ipc_execute(target, command):
            receipt = orig_ipc_execute(target, command)
            if target is f1 and command.action is UiAction.SHUTDOWN_ENGINE:
                p_ready.set()
                self.assertTrue(release_p.wait(timeout=5))
            return receipt

        p1, p2, p3, p4 = self._patch_bus(bus2)
        with p1, p2, p3, p4, patch.object(IpcFacade, 'execute', paused_ipc_execute):

            def run_shutdown():
                try:
                    self.assertTrue(f1.execute(UiCommand(UiAction.SHUTDOWN_ENGINE, 2)).accepted)
                except BaseException as exc:
                    worker_errors.append(exc)

            worker = Thread(target=run_shutdown, daemon=True)
            worker.start()
            self.assertTrue(p_ready.wait(timeout=5))
            bus2.stop(engine_p2, remove_session=True)
            context_client._mark_launch(self.root_key)
            release_p.set()
            worker.join(timeout=5)
            self.assertFalse(worker.is_alive())
            if worker_errors:
                raise worker_errors[0]
            self.assertNotIn(self.root_key, context_client._CLOSED)
            with self.assertRaises(OSError):
                f2.snapshot()

    def test_concurrent_requests_on_same_facade_do_not_pollute_session_identity(self):
        # Subtest 1: P shutdown paused on shared_facade while Q snapshot runs on the SAME facade -> P writeback rejected
        with self.subTest(case='same_facade_q_blocks_stale_p_writeback'):
            self._clear_root_state()
            bus = _AuthenticatedMockBus()
            engine_p = bus.start(_MockEngine('P', _make_session(self.root, 5105, 'p-shared'), _make_ui_state('STOPPED', version=4)))
            engine_q = _MockEngine('Q', _make_session(self.root, 5205, 'q-shared'), _make_ui_state('STOPPED', version=1))
            with bus.lock:
                bus.engines_by_address[engine_q.session.address] = engine_q
                bus.alive_pids.add(engine_q.session.process_id)
            shared_facade = ContextIpcFacade(self.launch, 'cfg-local')

            shutdown_ready = Event()
            release_shutdown = Event()
            worker_errors: list[BaseException] = []
            orig_ipc_execute = IpcFacade.execute

            def paused_ipc_execute(target, command):
                receipt = orig_ipc_execute(target, command)
                if target is shared_facade and command.action is UiAction.SHUTDOWN_ENGINE:
                    shutdown_ready.set()
                    self.assertTrue(release_shutdown.wait(timeout=5))
                return receipt

            p1, p2, p3, p4 = self._patch_bus(bus)
            with p1, p2, p3, p4, patch.object(IpcFacade, 'execute', paused_ipc_execute):

                def run_shutdown():
                    try:
                        self.assertTrue(shared_facade.execute(UiCommand(UiAction.SHUTDOWN_ENGINE, 4)).accepted)
                    except BaseException as exc:
                        worker_errors.append(exc)

                worker = Thread(target=run_shutdown, daemon=True)
                worker.start()
                self.assertTrue(shutdown_ready.wait(timeout=5))

                bus.stop(engine_p, remove_session=True)
                bus.restore_metadata(engine_q)
                self.assertEqual(shared_facade.request(Operation.SNAPSHOT).state.engine_state, 'STOPPED')

                release_shutdown.set()
                worker.join(timeout=5)
                self.assertFalse(worker.is_alive())
                if worker_errors:
                    raise worker_errors[0]

                bus.set_metadata_missing()
                with self.assertRaises((OSError, EOFError)):
                    shared_facade.snapshot()
                self.assertNotIn(self.root_key, context_client._CLOSED)

        # Subtest 2: Q shutdown paused on shared_facade while another request on the SAME facade hits Q -> identity stays Q (no pollution)
        with self.subTest(case='same_facade_concurrent_request_preserves_shutdown_owner'):
            self._clear_root_state()
            bus = _AuthenticatedMockBus()
            engine_q = bus.start(_MockEngine('Q', _make_session(self.root, 5206, 'q-own'), _make_ui_state('STOPPED', version=4)))
            shared_facade = ContextIpcFacade(self.launch, 'cfg-local')
            facade2 = ContextIpcFacade(self.launch, 'cfg-local')

            shutdown_ready = Event()
            release_shutdown = Event()
            worker_errors: list[BaseException] = []
            orig_ipc_execute = IpcFacade.execute

            def paused_ipc_execute(target, command):
                receipt = orig_ipc_execute(target, command)
                if target is shared_facade and command.action is UiAction.SHUTDOWN_ENGINE:
                    shutdown_ready.set()
                    self.assertTrue(release_shutdown.wait(timeout=5))
                return receipt

            p1, p2, p3, p4 = self._patch_bus(bus)
            with p1, p2, p3, p4, patch.object(IpcFacade, 'execute', paused_ipc_execute):

                def run_shutdown():
                    try:
                        self.assertTrue(shared_facade.execute(UiCommand(UiAction.SHUTDOWN_ENGINE, 4)).accepted)
                    except BaseException as exc:
                        worker_errors.append(exc)

                worker = Thread(target=run_shutdown, daemon=True)
                worker.start()
                self.assertTrue(shutdown_ready.wait(timeout=5))

                # Concurrent stateless request to SAME Q on the SAME facade must not wipe or corrupt Q's bound identity.
                self.assertEqual(shared_facade.market_preferences(), 'TWSE:2330')

                release_shutdown.set()
                worker.join(timeout=5)
                self.assertFalse(worker.is_alive())
                if worker_errors:
                    raise worker_errors[0]

                bus.stop(engine_q, remove_session=False)
                self.assertEqual(context_client._CLOSED.get(self.root_key)[1], 5206)
                self.assertEqual(shared_facade.snapshot().engine_state, 'CLOSED')
                self.assertEqual(facade2.snapshot().engine_state, 'CLOSED')

    def test_public_snapshot_during_pending_p_shutdown_reads_live_q_not_stale_p_closed(self):
        bus = _AuthenticatedMockBus()
        engine_p = bus.start(_MockEngine('P', _make_session(self.root, 5111, 'p-public-a'), _make_ui_state('STOPPED', version=3)))
        facade1 = ContextIpcFacade(self.launch, 'cfg-local')
        facade2 = ContextIpcFacade(self.launch, 'cfg-local')
        self.assertNotIn(self.root_key, context_client._CLOSED)

        p_closed_ready = Event()
        release_p_writeback = Event()
        worker_errors: list[BaseException] = []
        orig_ipc_execute = IpcFacade.execute

        def paused_ipc_execute(target, command):
            receipt = orig_ipc_execute(target, command)
            if target is facade1 and command.action is UiAction.SHUTDOWN_ENGINE:
                p_closed_ready.set()
                if not release_p_writeback.wait(timeout=5):
                    raise TimeoutError('framework timeout waiting for release_p_writeback')
            return receipt

        p1, p2, p3, p4 = self._patch_bus(bus)
        with (
            p1,
            p2,
            p3,
            p4,
            patch.object(IpcFacade, 'execute', paused_ipc_execute),
            patch('quantlab.trading.runtime.context_client.subprocess.Popen', side_effect=AssertionError('external Q must not spawn via Popen')),
            patch('quantlab.trading.runtime.context_client._mark_launch', side_effect=AssertionError('external Q must not call _mark_launch')),
        ):

            def run_shutdown():
                try:
                    receipt = facade1.execute(UiCommand(UiAction.SHUTDOWN_ENGINE, 3))
                    self.assertTrue(receipt.accepted)
                except BaseException as exc:
                    worker_errors.append(exc)

            worker = Thread(target=run_shutdown, daemon=True)
            worker.start()
            try:
                self.assertTrue(p_closed_ready.wait(timeout=5), 'framework timeout waiting for P shutdown reply')
                self.assertEqual(bus.request_log, [('P', Operation.COMMAND, UiAction.SHUTDOWN_ENGINE)])
                self.assertNotIn(self.root_key, context_client._CLOSED)

                bus.stop(engine_p, remove_session=True)
                engine_q = bus.start(_MockEngine('Q', _make_session(self.root, 5211, 'q-public-a'), _make_ui_state('STOPPED', version=11)))
                self.assertFalse(bus.alive(engine_p.session.process_id))
                self.assertFalse(engine_p.listening)
                self.assertTrue(bus.alive(engine_q.session.process_id))
                self.assertTrue(engine_q.listening)

                observed_q = facade2.snapshot()
                self.assertEqual(
                    (observed_q.engine_state, observed_q.version, observed_q.environment, observed_q.account_ref, observed_q.configuration_id),
                    ('STOPPED', 11, Environment.LOCAL, 'local-stock', 'cfg-local'),
                )
                self.assertEqual([entry for entry in bus.request_log if entry == ('Q', Operation.SNAPSHOT, None)], [('Q', Operation.SNAPSHOT, None)])

                self.assertTrue(worker.is_alive(), 'framework error: P shutdown worker exited before public snapshot window')
                f1_state = facade1.snapshot()
                self.assertNotEqual(
                    f1_state.engine_state,
                    'CLOSED',
                    f'stale P CLOSED false positive from facade1.snapshot() while Q is live (version={f1_state.version})',
                )
                self.assertEqual(
                    (f1_state.engine_state, f1_state.version, f1_state.environment, f1_state.account_ref, f1_state.configuration_id),
                    ('STOPPED', 11, Environment.LOCAL, 'local-stock', 'cfg-local'),
                )
                self.assertEqual(len([entry for entry in bus.request_log if entry == ('Q', Operation.SNAPSHOT, None)]), 2)

                release_p_writeback.set()
                worker.join(timeout=5)
                self.assertFalse(worker.is_alive(), 'framework timeout: shutdown worker did not finish')
                if worker_errors:
                    raise worker_errors[0]

                self.assertNotIn(self.root_key, context_client._CLOSED)
                post_f1 = facade1.snapshot()
                post_f2 = facade2.snapshot()
                self.assertEqual((post_f1.engine_state, post_f1.version), ('STOPPED', 11))
                self.assertEqual((post_f2.engine_state, post_f2.version), ('STOPPED', 11))
                self.assertEqual([entry for entry in bus.request_log if entry[0] == 'Q' and entry[1] is Operation.COMMAND], [])
            finally:
                release_p_writeback.set()
                worker.join(timeout=5)

    def test_public_snapshot_during_pending_p_shutdown_fails_closed_when_q_metadata_missing(self):
        bus = _AuthenticatedMockBus()
        engine_p = bus.start(_MockEngine('P', _make_session(self.root, 5112, 'p-public-b'), _make_ui_state('STOPPED', version=3)))
        facade1 = ContextIpcFacade(self.launch, 'cfg-local')
        facade2 = ContextIpcFacade(self.launch, 'cfg-local')
        self.assertNotIn(self.root_key, context_client._CLOSED)

        p_closed_ready = Event()
        release_p_writeback = Event()
        worker_errors: list[BaseException] = []
        orig_ipc_execute = IpcFacade.execute

        def paused_ipc_execute(target, command):
            receipt = orig_ipc_execute(target, command)
            if target is facade1 and command.action is UiAction.SHUTDOWN_ENGINE:
                p_closed_ready.set()
                if not release_p_writeback.wait(timeout=5):
                    raise TimeoutError('framework timeout waiting for release_p_writeback')
            return receipt

        p1, p2, p3, p4 = self._patch_bus(bus)
        with (
            p1,
            p2,
            p3,
            p4,
            patch.object(IpcFacade, 'execute', paused_ipc_execute),
            patch('quantlab.trading.runtime.context_client.subprocess.Popen', side_effect=AssertionError('external Q must not spawn via Popen')),
            patch('quantlab.trading.runtime.context_client._mark_launch', side_effect=AssertionError('external Q must not call _mark_launch')),
        ):

            def run_shutdown():
                try:
                    receipt = facade1.execute(UiCommand(UiAction.SHUTDOWN_ENGINE, 3))
                    self.assertTrue(receipt.accepted)
                except BaseException as exc:
                    worker_errors.append(exc)

            worker = Thread(target=run_shutdown, daemon=True)
            worker.start()
            try:
                self.assertTrue(p_closed_ready.wait(timeout=5), 'framework timeout waiting for P shutdown reply')
                self.assertEqual(bus.request_log, [('P', Operation.COMMAND, UiAction.SHUTDOWN_ENGINE)])
                self.assertNotIn(self.root_key, context_client._CLOSED)

                bus.stop(engine_p, remove_session=True)
                engine_q = bus.start(_MockEngine('Q', _make_session(self.root, 5212, 'q-public-b'), _make_ui_state('STOPPED', version=12)))
                self.assertFalse(bus.alive(engine_p.session.process_id))
                self.assertFalse(engine_p.listening)
                self.assertTrue(bus.alive(engine_q.session.process_id))
                self.assertTrue(engine_q.listening)

                observed_q = facade2.snapshot()
                self.assertEqual(
                    (observed_q.engine_state, observed_q.version, observed_q.environment, observed_q.account_ref, observed_q.configuration_id),
                    ('STOPPED', 12, Environment.LOCAL, 'local-stock', 'cfg-local'),
                )
                self.assertEqual([entry for entry in bus.request_log if entry == ('Q', Operation.SNAPSHOT, None)], [('Q', Operation.SNAPSHOT, None)])

                bus.set_metadata_missing()
                self.assertTrue(worker.is_alive(), 'framework error: P shutdown worker exited before missing-metadata window')
                for name, client in (('facade2', facade2), ('facade1', facade1)):
                    try:
                        unexpected = client.snapshot()
                    except (FileNotFoundError, OSError, EOFError):
                        pass
                    else:
                        if unexpected.engine_state == 'CLOSED':
                            self.fail(
                                f'stale P CLOSED false positive from {name}.snapshot() while Q metadata missing '
                                f'(engine_state={unexpected.engine_state!r}, version={unexpected.version!r})'
                            )
                        self.fail(
                            f'fake open state returned from {name}.snapshot() while Q metadata missing '
                            f'(engine_state={unexpected.engine_state!r}, version={unexpected.version!r})'
                        )

                bus.restore_metadata(engine_q)
                q_f1 = facade1.snapshot()
                q_f2 = facade2.snapshot()
                self.assertEqual((q_f1.engine_state, q_f1.version), ('STOPPED', 12))
                self.assertEqual((q_f2.engine_state, q_f2.version), ('STOPPED', 12))

                release_p_writeback.set()
                worker.join(timeout=5)
                self.assertFalse(worker.is_alive(), 'framework timeout: shutdown worker did not finish')
                if worker_errors:
                    raise worker_errors[0]

                self.assertNotIn(self.root_key, context_client._CLOSED)
                bus.set_metadata_missing()
                for client in (facade1, facade2):
                    with self.assertRaises((FileNotFoundError, OSError, EOFError)):
                        client.snapshot()
                bus.restore_metadata(engine_q)
                self.assertEqual((facade1.snapshot().engine_state, facade1.snapshot().version), ('STOPPED', 12))
                self.assertEqual((facade2.snapshot().engine_state, facade2.snapshot().version), ('STOPPED', 12))
                self.assertEqual([entry for entry in bus.request_log if entry[0] == 'Q' and entry[1] is Operation.COMMAND], [])
            finally:
                release_p_writeback.set()
                worker.join(timeout=5)


class NoticeProvenanceIpcTests(unittest.TestCase):
    """Real synthetic local IPC controls proving notice engine/run provenance comes only from authenticated responses."""

    @contextmanager
    def _start_server(self, folder: Path, dispatch):
        from multiprocessing.connection import Client, Listener
        from uuid import uuid4

        from quantlab.trading.runtime import server

        family = 'AF_PIPE' if os.name == 'nt' else 'AF_UNIX'
        address = '\\\\.\\pipe\\markauto-v2-' + uuid4().hex if os.name == 'nt' else str(folder / f'sock-{uuid4().hex[:8]}')
        key = os.urandom(32)
        listener = Listener(address, family=family, backlog=16)
        try:
            handlers = server._Handlers(SimpleNamespace(), key)
            closed = Event()

            def accept():
                while not closed.is_set():
                    try:
                        conn = listener.accept()
                    except (OSError, EOFError):
                        continue
                    if closed.is_set():
                        conn.close()
                        return
                    handlers.start(conn)

            acceptor = Thread(target=accept, daemon=True)
            started = False
            try:
                acceptor.start()
                started = True
                yield Session(address, family, key, os.getpid()), dispatch
            finally:
                closed.set()
                try:
                    if started or acceptor.is_alive():
                        try:
                            with Client(address, family=family):
                                pass
                        except (OSError, EOFError):
                            pass
                        acceptor.join(5)
                finally:
                    handlers.join()
        finally:
            listener.close()

    def test_base_and_nested_context_ipc_bind_run_to_authenticated_response_and_reject_stale_aba_or_unauth(self):
        from quantlab.trading.application.notice_contracts import NoticeBoard, NoticeQuery
        from quantlab.trading.runtime import ipc, server

        with tempfile.TemporaryDirectory() as folder, ExitStack() as stack:
            root = Path(folder)
            other = root / 'other'
            other.mkdir()
            entered = Event()
            release = Event()
            hold_notice = [False]

            def dispatch(_bundle, request, _executed=None):
                if request.operation is Operation.NOTICES:
                    if hold_notice[0]:
                        entered.set()
                        release.wait(5)
                    return Response(request.request_id, notices=NoticeBoard('RECORDING'))
                return Response(request.request_id, receipt=UiReceipt(True, 'completed', ''))

            session_a, _ = stack.enter_context(self._start_server(root, dispatch))
            session_b, _ = stack.enter_context(self._start_server(root, dispatch))
            stack.callback(release.set)
            same_pid_other_addr = session_b  # same os.getpid(), different endpoint address
            self.assertEqual(session_a.process_id, same_pid_other_addr.process_id)
            self.assertNotEqual(session_a.address, same_pid_other_addr.address)

            base_stock = IpcFacade(root, environment=Environment.LOCAL, account_ref='local-stock')
            base_futures = IpcFacade(root / 'other' / '..', environment=Environment.LOCAL, account_ref='local-futures')
            other_engine = IpcFacade(other, environment=Environment.LOCAL, account_ref='local-stock')
            ctx_stock = ContextIpcFacade(RuntimeLaunch(root, Environment.LOCAL, account_ref='local-stock'))
            ctx_futures = ContextIpcFacade(RuntimeLaunch(root, Environment.LOCAL, account_ref='local-futures'))

            # 1. Positive: real base IpcFacade and nested ContextIpcFacade share canonical engine token and authentic run token.
            with patch.object(server, '_dispatch', dispatch), patch.object(ipc, 'read_session', return_value=session_a):
                board_base = base_stock.notices(NoticeQuery())
                board_base2 = base_futures.notices(NoticeQuery())
                board_ctx = ctx_stock.notices(NoticeQuery())
                board_ctx2 = ctx_futures.notices(NoticeQuery())
            self.assertEqual(board_base, board_base2)
            self.assertEqual(board_base, board_ctx)
            self.assertEqual(board_ctx, board_ctx2)
            self.assertEqual(board_base.engine, base_stock.notice_source())
            self.assertEqual(board_base.engine, ctx_stock.notice_source())
            self.assertNotEqual(base_stock.notice_source(), other_engine.notice_source())
            self.assertEqual(board_base.run, ipc._run_token(ipc._session_identity(session_a)))
            for private in (folder, root.name, session_a.address, str(session_a.process_id)):
                self.assertNotIn(private, board_base.engine)
                self.assertNotIn(private, board_base.run)

            # 2. Positive: same PID with different endpoint address yields a strictly distinct run token.
            with patch.object(server, '_dispatch', dispatch), patch.object(ipc, 'read_session', return_value=same_pid_other_addr):
                board_b = ctx_stock.notices(NoticeQuery())
            self.assertEqual(board_b.engine, board_base.engine)
            self.assertNotEqual(board_b.run, board_base.run)

            # 3. Negative: unauthenticated / metadata-only mocked request without session capture fails closed.
            fake_response = Response('req-unauth', notices=NoticeBoard('RECORDING'))
            for client in (base_stock, ctx_stock):
                with (
                    patch.object(ipc, 'read_session', return_value=session_a),
                    patch.object(IpcFacade, 'request', return_value=fake_response),
                    self.assertRaises(DomainError) as unauth,
                ):
                    client.notices(NoticeQuery())
                self.assertEqual(unauth.exception.code, 'state_conflict')

            # 4. Negative: delayed replacement (same PID, different endpoint) while notice request is in-flight -> state_conflict.
            active_session = [session_a]
            hold_notice[0] = True
            entered.clear()
            release.clear()
            errors: list[BaseException] = []
            with patch.object(server, '_dispatch', dispatch), patch.object(ipc, 'read_session', side_effect=lambda _r: active_session[0]):

                def ask():
                    try:
                        ctx_stock.notices(NoticeQuery())
                    except BaseException as exc:
                        errors.append(exc)

                worker = Thread(target=ask, daemon=True)
                worker_started = False
                try:
                    worker.start()
                    worker_started = True
                    self.assertTrue(entered.wait(5))
                    active_session[0] = same_pid_other_addr
                finally:
                    release.set()
                    if worker_started or worker.is_alive():
                        worker.join(5)
            self.assertEqual(len(errors), 1)
            self.assertIsInstance(errors[0], DomainError)
            self.assertEqual(errors[0].code, 'state_conflict')

            # 5. Negative: ABA metadata race (authenticated against B while current metadata flipped back to A) -> state_conflict.
            hold_notice[0] = False
            aba_seq = iter([session_b, session_a])
            with (
                patch.object(server, '_dispatch', dispatch),
                patch.object(ipc, 'read_session', side_effect=lambda _r: next(aba_seq)),
                self.assertRaises(DomainError) as aba,
            ):
                ctx_stock.notices(NoticeQuery())
            self.assertEqual(aba.exception.code, 'state_conflict')

            # 6. Negative: missing or incompatible post-response metadata fails closed.
            bad_session = Session('invalid-relative-pipe', session_a.family, session_a.key, session_a.process_id)
            for after in (FileNotFoundError('gone'), DomainError('validation_failed', 'bad'), bad_session):
                seq = [session_a, after]

                def next_meta(_r, items=seq):
                    item = items.pop(0)
                    if isinstance(item, BaseException):
                        raise item
                    return item

                with (
                    self.subTest(after=type(after).__name__),
                    patch.object(server, '_dispatch', dispatch),
                    patch.object(ipc, 'read_session', side_effect=next_meta),
                    self.assertRaises(DomainError) as bad,
                ):
                    ctx_stock.notices(NoticeQuery())
                self.assertEqual(bad.exception.code, 'state_conflict')

    def test_authenticated_snapshot_and_execute_provenance_propagates_through_nested_context_and_composite_facade(self):
        from quantlab.trading.application.contextnavigation import CompositeFacade
        from quantlab.trading.application.contracts import ContextOption
        from quantlab.trading.runtime import ipc, server

        class _Port:
            def __init__(self, facade):
                self._facade = facade
                self._options = (ContextOption('local', '本機', Environment.LOCAL, ('local-stock', 'local-futures'), 'CONFIGURED'),)

            def list_contexts(self):
                return self._options

            def open_context(self, context_id, account_ref):
                return self._facade

            def persist_selection(self, context_id, account_ref):
                pass

            def register_profile(self, profile_ref, environment):
                raise AssertionError('unused')

        with tempfile.TemporaryDirectory() as folder, ExitStack() as stack:
            root = Path(folder)
            base_state = _make_ui_state('RUNNING', version=17)
            closed_state = replace(base_state, engine_state='CLOSED')
            state_b_raw = replace(base_state, version=1, engine_state='RUNNING')
            active = {'state': base_state}

            def dispatch(_bundle, request, _executed=None):
                if request.operation is Operation.SNAPSHOT:
                    return Response(request.request_id, state=active['state'])
                if request.operation is Operation.COMMAND and request.command is not None and request.command.action is UiAction.SHUTDOWN_ENGINE:
                    active['state'] = closed_state
                    return Response(request.request_id, receipt=UiReceipt(True, 'completed', ''), state=closed_state)
                raise AssertionError(f'unexpected operation {request.operation}')

            session_a, _ = stack.enter_context(self._start_server(root, dispatch))
            session_b, _ = stack.enter_context(self._start_server(root, dispatch))
            self.assertEqual(session_a.process_id, session_b.process_id)
            self.assertNotEqual(session_a.address, session_b.address)

            ctx_facade = ContextIpcFacade(RuntimeLaunch(root, Environment.LOCAL, account_ref='local-stock'))
            with patch.object(server, '_dispatch', dispatch), patch.object(ipc, 'read_session', return_value=session_a):
                composite = CompositeFacade(_Port(ctx_facade), 'local', ctx_facade)
                snap_a_ctx = ctx_facade.snapshot()
                snap_a_comp = composite.snapshot()
                receipt_a = composite.execute(UiCommand(UiAction.SHUTDOWN_ENGINE, 17, context_id='local', context_epoch=0))

            eng_a_ctx, run_a_ctx = ipc.response_provenance(snap_a_ctx)
            eng_a_comp, run_a_comp = ipc.response_provenance(snap_a_comp)
            eng_a_rec, run_a_rec = ipc.response_provenance(receipt_a)
            expected_run_a = ipc._run_token(ipc._session_identity(session_a))
            self.assertEqual((eng_a_ctx, run_a_ctx), (ctx_facade.notice_source(), expected_run_a))
            self.assertEqual((eng_a_comp, run_a_comp), (ctx_facade.notice_source(), expected_run_a))
            self.assertEqual((eng_a_rec, run_a_rec), (ctx_facade.notice_source(), expected_run_a))
            for private in (folder, root.name, session_a.address, str(session_a.process_id)):
                self.assertNotIn(private, eng_a_comp)
                self.assertNotIn(private, run_a_comp)

            # Reuse exact same ContextIpcFacade and CompositeFacade after same-PID endpoint replacement -> new run_B.
            active['state'] = state_b_raw
            with patch.object(server, '_dispatch', dispatch), patch.object(ipc, 'read_session', return_value=session_b):
                snap_b_comp = composite.snapshot()
            eng_b_comp, run_b_comp = ipc.response_provenance(snap_b_comp)
            expected_run_b = ipc._run_token(ipc._session_identity(session_b))
            self.assertEqual((eng_b_comp, run_b_comp), (ctx_facade.notice_source(), expected_run_b))
            self.assertNotEqual(run_b_comp, run_a_comp)
            # Earlier snap_a_comp retains its original run_A proof; never retrospectively overwritten by run_B.
            self.assertEqual(ipc.response_provenance(snap_a_comp), (ctx_facade.notice_source(), expected_run_a))

            # Unauthenticated mocked request binds NO provenance.
            with (
                patch.object(ipc, 'read_session', return_value=session_b),
                patch.object(IpcFacade, 'request', return_value=Response('unauth', state=state_b_raw)),
            ):
                unauth_snap = ctx_facade.snapshot()
            self.assertEqual(ipc.response_provenance(unauth_snap), ('', ''))

            # R7 cached CLOSED snapshot fallback (after endpoint disappears) binds NO live run provenance.
            with (
                patch.object(server, '_dispatch', dispatch),
                patch.object(ipc, 'read_session', return_value=session_a),
            ):
                active['state'] = base_state
                self.assertTrue(ctx_facade.execute(UiCommand(UiAction.SHUTDOWN_ENGINE, 17)).accepted)
            with (
                patch.object(ipc.IpcFacade, 'snapshot', side_effect=OSError('pipe gone')),
                patch.object(context_client, 'read_session', side_effect=FileNotFoundError('session gone')),
            ):
                cached_closed = ctx_facade.snapshot()
            self.assertEqual(cached_closed.engine_state, 'CLOSED')
            self.assertEqual(ipc.response_provenance(cached_closed), ('', ''))

    def test_provenance_table_is_lock_free_non_waiting_and_never_leaks_wire_or_private_fields(self):
        from dataclasses import fields
        import gc

        from quantlab.trading.application import codec, contextnavigation

        # No blocking mutex on the provenance read/bind fast path.
        self.assertFalse(hasattr(contextnavigation, '_PROVENANCE_LOCK'))

        a = _make_ui_state('RUNNING', version=1)
        b = _make_ui_state('RUNNING', version=1)
        self.assertEqual(a, b)
        self.assertIsNot(a, b)
        contextnavigation.bind_response_provenance(a, 'eng-1', 'run-a')
        contextnavigation.bind_response_provenance(b, 'eng-1', 'run-b')
        self.assertEqual(contextnavigation.response_provenance(a), ('eng-1', 'run-a'))
        self.assertEqual(contextnavigation.response_provenance(b), ('eng-1', 'run-b'))

        # Wire/schema serialization stays completely untouched with no private provenance attributes.
        dumped_state = codec.dumps(a)
        rec = UiReceipt(True, 'completed', '')
        contextnavigation.bind_response_provenance(rec, 'eng-1', 'run-a')
        dumped_receipt = codec.dumps(rec)
        for token in ('eng-1', 'run-a', 'run-b', '_PROVENANCE'):
            self.assertNotIn(token, dumped_state)
            self.assertNotIn(token, dumped_receipt)
        self.assertNotIn('run', {f.name for f in fields(UiState)})
        self.assertNotIn('run', {f.name for f in fields(UiReceipt)})

        # Concurrent multi-threaded bind/copy/read/GC completes without waiting or cross-identity corruption.
        errors: list[BaseException] = []

        def worker(tid: int) -> None:
            try:
                for idx in range(400):
                    raw = _make_ui_state('RUNNING', version=idx % 3 + 1)
                    copied = replace(raw, version=raw.version)
                    contextnavigation.bind_response_provenance(raw, 'eng-t', f'run-{tid}-{idx}')
                    contextnavigation.copy_response_provenance(raw, copied)
                    if contextnavigation.response_provenance(copied) != ('eng-t', f'run-{tid}-{idx}'):
                        raise AssertionError('provenance mismatch across replacement')
            except BaseException as exc:
                errors.append(exc)

        threads = [Thread(target=worker, args=(i,), daemon=True) for i in range(6)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(10)
        self.assertEqual(errors, [])
        del a, b, rec
        gc.collect()
        self.assertEqual(contextnavigation.response_provenance(_make_ui_state('RUNNING', version=1)), ('', ''))

    def test_public_notice_contracts_provenance_and_compatibility_aliases_share_single_lock_free_store(self):
        from dataclasses import fields

        from quantlab.trading.application import codec, contextnavigation, notice_contracts
        from quantlab.trading.runtime import ipc

        # Public notice_contracts owns the single implementation; contextnavigation and ipc expose exact aliases.
        self.assertIs(notice_contracts.bind_response_provenance, contextnavigation.bind_response_provenance)
        self.assertIs(notice_contracts.bind_response_provenance, ipc.bind_response_provenance)
        self.assertIs(notice_contracts.response_provenance, contextnavigation.response_provenance)
        self.assertIs(notice_contracts.response_provenance, ipc.response_provenance)
        self.assertIs(notice_contracts.copy_response_provenance, contextnavigation.copy_response_provenance)
        self.assertEqual(notice_contracts.bind_response_provenance.__module__, notice_contracts.__name__)
        self.assertEqual(notice_contracts.response_provenance.__module__, notice_contracts.__name__)
        self.assertEqual(notice_contracts.copy_response_provenance.__module__, notice_contracts.__name__)
        self.assertFalse(hasattr(notice_contracts, '_PROVENANCE_LOCK'))
        self.assertFalse(hasattr(contextnavigation, '_PROVENANCE_LOCK'))
        self.assertFalse(hasattr(contextnavigation, '_PROVENANCE'))

        # Binding through ipc/contextnavigation aliases is immediately visible through notice_contracts and propagates on copy.
        state = _make_ui_state('RUNNING', version=5)
        copied = replace(state, version=6)
        receipt = UiReceipt(True, 'completed', '')
        ipc.bind_response_provenance(state, 'eng-pub', 'run-pub-1')
        contextnavigation.bind_response_provenance(receipt, 'eng-pub', 'run-pub-2')
        self.assertEqual(notice_contracts.response_provenance(state), ('eng-pub', 'run-pub-1'))
        self.assertEqual(notice_contracts.response_provenance(receipt), ('eng-pub', 'run-pub-2'))
        notice_contracts.copy_response_provenance(state, copied)
        self.assertEqual(contextnavigation.response_provenance(copied), ('eng-pub', 'run-pub-1'))
        self.assertEqual(ipc.response_provenance(copied), ('eng-pub', 'run-pub-1'))

        # Wire/dataclass schemas remain untouched with no private or serialized provenance fields.
        dumped_state = codec.dumps(copied)
        dumped_receipt = codec.dumps(receipt)
        for token in ('eng-pub', 'run-pub-1', 'run-pub-2', '_PROVENANCE'):
            self.assertNotIn(token, dumped_state)
            self.assertNotIn(token, dumped_receipt)
        self.assertNotIn('run', {f.name for f in fields(UiState)})
        self.assertNotIn('run', {f.name for f in fields(UiReceipt)})


if __name__ == '__main__':
    unittest.main()
