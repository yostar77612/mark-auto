"""Authenticated fake owner -> real bundle/codec/dispatch/core, no subprocess.

The fixture supplies accepted owner state; login/navigation transitions have
their own real-boundary tests. Every native API below is an offline double.
"""

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
import sqlite3
from multiprocessing import Pipe
from multiprocessing.connection import answer_challenge, deliver_challenge
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import uuid4

from quantlab.trading.adapters.shioaji.account_discovery import discover_accounts
from quantlab.trading.adapters.shioaji.sdk import InstrumentBinding
from quantlab.trading.adapters.shioaji.sdk_facade import ShioajiSDKFacade
from quantlab.trading.adapters.shioaji.shared_session import SharedSDKSession
from quantlab.trading.application.codec import dumps, loads
from quantlab.trading.application.context import Catalog
from quantlab.trading.application.contracts import UiAction, UiCommand, UiReceipt
from quantlab.trading.application.manual_contracts import ManualBookForm, ManualOrderForm, ManualMutationForm
from quantlab.trading.domain.costs import FeeSchedule
from quantlab.trading.domain.models import CapabilitySnapshot, Environment, Market, Side
from quantlab.trading.domain.validation import DomainError
from quantlab.trading.runtime.bootstrap import build_runtime
from quantlab.trading.runtime.build import synthetic_calendar
from quantlab.trading.runtime.config import RuntimeLaunch
from quantlab.trading.runtime.protocol import Operation, Request
from quantlab.trading.runtime.server import _BoundedAuthentication, _coordinate, _dispatch, _FailureLog, _Handlers, _heartbeat, _poll_broker
from quantlab.trading.runtime.sinopac_resources import ContractPriceLimits, SinopacResources
import test_manual_trading as fixtures
from test_trading_adapters import MutableClock, instrument
from test_trading_sdk_facade import Unit
from tests.market_time_fixtures import wall_ns

D = Decimal


class Rounds:
    """A stop event that lets a worker loop run a fixed number of rounds, with one action before each."""

    def __init__(self, *actions):
        self.actions = list(actions)

    def wait(self, _seconds):
        if not self.actions:
            return True
        self.actions.pop(0)()
        return False


class ManualRuntimeIntegrationTests(unittest.TestCase):
    sdk_class = fixtures.ManualSDK

    def setUp(self):
        self.temp = TemporaryDirectory(dir=Path.cwd())
        self.addCleanup(self.temp.cleanup)
        self.clock = MutableClock()
        self.spec = replace(instrument(Market.INDEX_FUTURE), instrument_id='TMF:202611', underlying='TMF', margin=D('35050'))
        self.native = self.sdk_class(self.spec)
        module = SimpleNamespace(__version__='1.7.9', Unit=Unit, Order=lambda **kwargs: SimpleNamespace(**kwargs))
        self.bundle = build_runtime(
            RuntimeLaunch(Path(self.temp.name), Environment.BROKER_SIMULATION, account_ref='sinopac-pending', sinopac=True), sinopac_clock=self.clock
        )
        self.addCleanup(self.bundle.close)
        owner = self.bundle.sinopac_connection
        self.assertIs(owner.clock, self.clock)
        owner.shared = SharedSDKSession(ShioajiSDKFacade(self.native, module, environment=Environment.BROKER_SIMULATION))
        owner.shared.login(api_key='offline-fixture', secret_key='offline-fixture')
        owner.accounts = discover_accounts(self.native._accounts, Environment.BROKER_SIMULATION, alias_key=owner.preferences.alias_key)
        self.alias = next(row.alias for row in owner.accounts if row.market is Market.INDEX_FUTURE)
        owner.selected = tuple(row.alias for row in owner.accounts)
        owner.preferences.save_accounts(owner.accounts, Environment.BROKER_SIMULATION)
        owner.session = SimpleNamespace(
            connected=True,
            disconnect=lambda: None,
            drain_tick_losses=lambda: (),
            drain_ticks=lambda limit: (),
            usage=lambda: None,
            quote_details=lambda instrument_id: {},
        )
        owner.query_ready = True
        owner.publish(environment=Environment.BROKER_SIMULATION, generation='fake-login-a', phase='CONNECTED')
        capability = CapabilitySnapshot(
            self.alias,
            Environment.BROKER_SIMULATION,
            frozenset((Market.INDEX_FUTURE,)),
            False,
            False,
            False,
            True,
            False,
            'authenticated-account-query-readonly',
            self.clock.now(),
            self.clock.now() + timedelta(minutes=5),
            'fake-query-v1',
        )
        self.resources = SinopacResources(
            Catalog((self.spec,)),
            (InstrumentBinding(self.spec, 'TMFL6'),),
            synthetic_calendar(),
            FeeSchedule(version='fake-explicit-costs'),
            tuple(row for row in owner.accounts if row.alias == self.alias),
            (capability,),
            (ContractPriceLimits(self.spec.instrument_id, D('22500'), D('27500'), self.clock.now()),),
        )
        owner.resource_factory = lambda _owner, _alias: self.resources
        record = self.native._record

        def audited(name, *args, **kwargs):
            if name in ('list_accounts', 'update_status', 'list_trades', 'list_positions', 'trade_cache_health', 'snapshots'):
                engine = self.bundle.engine
                self.assertFalse(engine is not None and getattr(engine.lock._local, 'depth', 0), name + ' held writer')
            return record(name, *args, **kwargs)

        self.native._record = audited

        def snapshots(contracts, timeout=30000, cb=None):
            self.native._record('snapshots', contracts, timeout=timeout)
            return [
                SimpleNamespace(
                    code=item.code,
                    ts=wall_ns(self.clock.now()),
                    buy_price=19.99 if item.code == '0050' else 24999,
                    sell_price=20 if item.code == '0050' else 25000,
                    close=20 if item.code == '0050' else 25000,
                )
                for item in contracts
            ]

        self.native.snapshots = snapshots

    def request(self, operation, command=None, account=None):
        value = Request(
            uuid4().hex, Environment.BROKER_SIMULATION, account or self.alias, datetime.now(timezone.utc) + timedelta(seconds=10), operation, command
        )
        return loads(dumps(_dispatch(self.bundle, loads(dumps(value)))))

    def state(self):
        return self.request(Operation.SNAPSHOT).state

    def command(self, action, **fields):
        state = self.state()
        scope = state.manual.scope
        return UiCommand(
            action,
            state.version,
            environment=scope.environment,
            account_ref=scope.account_ref,
            context_id=scope.context_id,
            context_epoch=scope.context_epoch,
            connection_generation=scope.connection_generation,
            connection_revision=scope.connection_revision,
            **fields,
        )

    def ready(self):
        self.assertIsNone(self.bundle.engine)
        self.bundle.poll_ports()
        self.assertEqual(self.bundle.manual_runtime.error, '')
        self.assertTrue(all(row.allocation == 0 for row in self.state().accounts))
        scope = self.state().manual.scope
        receipt = self.request(Operation.COMMAND, self.command(UiAction.ENABLE_MANUAL_BOOK, manual_book=ManualBookForm(scope, D('40000'), True))).receipt
        self.assertTrue(receipt.accepted, receipt)
        self.assertEqual(next(row.allocation for row in self.state().accounts if row.account_ref == self.alias), D('40000'))

    def test_actual_dispatch_diagnostic_canceled_then_normal_order_and_no_financial_projection(self):
        self.ready()
        prepared = self.request(Operation.COMMAND, self.command(UiAction.TEST_SIM_ORDER))
        self.assertTrue(prepared.receipt.accepted, prepared.receipt)
        preview = prepared.state.manual.preview
        self.assertIsNotNone(preview)
        form = ManualOrderForm(
            preview.scope,
            preview.request_id,
            preview.instrument_id,
            preview.side,
            preview.quantity,
            preview.limit_price,
            preview.stop_price,
            preview.purpose,
            True,
            preview.preview_id,
        )
        receipt = self.request(Operation.COMMAND, self.command(UiAction.TEST_SIM_ORDER, manual_order=form)).receipt
        self.assertTrue(receipt.accepted, receipt)
        self.bundle.poll_ports()
        self.assertEqual(self.state().manual.test_status, 'PASSED')
        self.assertTrue(self.state().manual.can_submit)
        scope = self.state().manual.scope
        order = ManualOrderForm(scope, 'normal-request', self.spec.instrument_id, Side.BUY, 1, D('25000'), D('24950'))
        prepared = self.request(Operation.COMMAND, self.command(UiAction.PREVIEW_MANUAL, manual_order=order))
        self.assertTrue(prepared.receipt.accepted, prepared.receipt)
        order = replace(order, confirmed=True, preview_id=prepared.state.manual.preview.preview_id)
        command = self.command(UiAction.SUBMIT_MANUAL, manual_order=order)
        result = self.request(Operation.COMMAND, command)
        self.assertTrue(result.receipt.accepted, result.receipt)
        before = len([row for row in self.native._seen if row[0] == 'place_order'])
        self.assertTrue(self.request(Operation.COMMAND, command).receipt.accepted)
        self.assertEqual(len([row for row in self.native._seen if row[0] == 'place_order']), before)
        state = self.state()
        self.assertFalse(state.financial_facts_verified)
        self.assertIsNone(state.daily_pnl)
        self.assertIsNone(state.remaining_risk)
        self.assertEqual(self.native.financial_queries, 0)
        self.assertEqual(len([row for row in self.native._seen if row[0] == 'login']), 1)

    def _rotate_key_in_second_connection(self):
        from quantlab.trading.runtime.sinopac_aliases import KEY_FILE
        from quantlab.trading.runtime.sinopac_connection import SinopacConnection

        root = self.bundle.launch.root
        cached_selection = self.bundle.sinopac_connection.selected
        (root / KEY_FILE).unlink()
        peer = SinopacConnection(root, factory=lambda environment: self.fail('peer must not log in'), secrets=SimpleNamespace(), clock=self.clock)
        self.addCleanup(peer.close)
        self.assertEqual(peer.selected, ())
        self.assertEqual(self.bundle.sinopac_connection.selected, cached_selection)
        before = len(self.native._seen)
        self.bundle.poll_ports()
        self.assertIsNone(self.bundle.engine)
        self.assertEqual(self.bundle.manual_runtime.error, 'reconciliation_required')
        self.assertEqual(len(self.native._seen), before)

    def test_a_refused_quote_keeps_the_facts_of_the_broker_and_logs_its_reason_once(self):
        self.ready()
        before = self.bundle.engine.quotes[self.spec.instrument_id]
        good = self.native.snapshots
        self.native.snapshots = lambda contracts, **_: [
            SimpleNamespace(code=item.code, ts=wall_ns(self.clock.now()), buy_price=24999, sell_price=0, close=25000) for item in contracts
        ]
        with self.assertLogs('quantlab.trading.runtime.manual_trading', 'WARNING') as logs:
            for _ in range(3):
                self.clock.value += timedelta(seconds=2)  # a contract without a position is asked for every two seconds
                self.bundle.poll_ports()
        (line,) = (line for line in logs.output if self.spec.instrument_id in line)  # some cases hold a stock as well
        self.assertIn(f'Quote refused: {self.spec.instrument_id} validation_failed (ask)', line)
        self.assertEqual(self.bundle.manual_runtime.error, '')
        self.assertEqual(self.bundle.engine.quotes[self.spec.instrument_id], before)  # it ages and is refused as stale
        self.native.snapshots = good

    def test_an_older_snapshot_is_skipped_and_neither_halts_nor_renews_the_newer_quote(self):
        self.ready()
        self.clock.value += timedelta(seconds=5)  # the session of the fixture opens at its first moment
        self.bundle.poll_ports()
        key, engine, good, start = self.spec.instrument_id, self.bundle.engine, self.native.snapshots, self.clock.now()
        before, version = engine.quotes[key], engine.state.version
        self.assertEqual(before.source_at, start)
        # The broker answers with the trade of half a second before it, for longer than a quote may be used.
        self.native.snapshots = lambda contracts, **_: [
            SimpleNamespace(code=item.code, ts=wall_ns(start - timedelta(milliseconds=500)), buy_price=24000, sell_price=24001, close=24000)
            for item in contracts
        ]
        with self.assertLogs('quantlab.trading.runtime.manual_trading', 'WARNING') as logs:
            for _ in range(5):
                self.clock.value += timedelta(seconds=8)
                self.bundle.poll_ports()
        self.assertEqual(self.bundle.manual_runtime.error, '')
        self.assertTrue(engine.state.reconciled)
        self.assertFalse(any(row.halted for row in engine.state.manual_books))
        self.assertEqual(engine.state.version, version)
        self.assertEqual(engine.quotes[key], before)  # source and receipt are 40 seconds old: refused by the 30 second rule
        self.assertEqual(len([line for line in logs.output if f'{key} stale_quote (older than the quote before it)' in line]), 1)
        self.native.snapshots = good
        self.clock.value += timedelta(seconds=2)
        self.bundle.poll_ports()
        self.assertEqual(engine.quotes[key].source_at, self.clock.now())
        moment = self.clock.now()
        self.clock.value += timedelta(seconds=2)
        self.native.snapshots = lambda contracts, **_: [
            SimpleNamespace(code=item.code, ts=wall_ns(moment), buy_price=24500, sell_price=24501, close=24500) for item in contracts
        ]
        self.bundle.poll_ports()
        self.assertEqual((engine.quotes[key].source_at, engine.quotes[key].last), (moment, D('24500')))  # the same time is not older

    def test_only_the_older_time_is_skipped_any_other_refusal_of_the_engine_still_halts(self):
        self.ready()
        self.clock.value += timedelta(seconds=2)
        with patch.object(self.bundle.engine, 'quote', side_effect=DomainError('stale_quote', 'another source')):
            self.bundle.poll_ports()
        self.assertEqual(self.bundle.manual_runtime.error, 'stale_quote')
        self.assertTrue(all(row.halted for row in self.bundle.engine.state.manual_books))

    def test_a_round_asks_once_for_all_instruments_and_a_failure_keeps_the_facts_of_the_broker(self):
        items = {'TMFL6': self.native.item}
        specs, bindings = [self.spec], list(self.resources.bindings)
        for index, code in enumerate(('TMFA7', 'TMFB7', 'TMFC7', 'TMFD7')):
            items[code] = SimpleNamespace(**{**vars(self.native.info), 'code': code})
            specs.append(replace(self.spec, instrument_id=f'TMF:OTHER{index}'))
            bindings.append(InstrumentBinding(specs[-1], code))
        self.native._contracts = SimpleNamespace(get=lambda code: items[code], info=lambda item: self.native.info if item.code == 'TMFL6' else item)
        self.resources = replace(self.resources, catalog=Catalog(tuple(specs)), bindings=tuple(bindings))
        self.ready()
        self.native._seen.clear()
        for _ in range(3):
            self.clock.value += timedelta(seconds=2)
            self.bundle.poll_ports()
        asked = [row for row in self.native._seen if row[0] == 'snapshots']
        self.assertEqual(len(asked), 3)
        self.assertEqual({key: quote.source_at for key, quote in self.bundle.engine.quotes.items()}, {spec.instrument_id: self.clock.now() for spec in specs})
        before = dict(self.bundle.engine.quotes)
        with (
            patch.object(self.native, 'snapshots', side_effect=TimeoutError('private')) as failed,
            self.assertLogs('quantlab.trading.runtime.manual_trading', 'WARNING') as logs,
        ):
            self.clock.value += timedelta(seconds=2)
            self.bundle.poll_ports()
        self.assertEqual((failed.call_count, len(logs.output), self.bundle.manual_runtime.error), (1, 5, ''))
        self.assertEqual(self.bundle.engine.quotes, before)

    def test_cached_aliases_cannot_materialize_after_key_loss_on_valid_empty_ledger(self):
        from quantlab.trading.adapters.storage.ledger import Ledger

        root = self.bundle.launch.root
        journal = Ledger(root / 'manual-trading-v2.sqlite', 'manual-sim-trading-v2', datetime.now(timezone.utc))
        self.assertEqual(journal.replay(), ())
        journal.close()
        self._rotate_key_in_second_connection()

    def test_cached_aliases_cannot_materialize_after_key_loss_without_ledger(self):
        self.assertFalse((self.bundle.launch.root / 'manual-trading-v2.sqlite').exists())
        self._rotate_key_in_second_connection()
        self.assertFalse((self.bundle.launch.root / 'manual-trading-v2.sqlite').exists())

    def test_cached_ready_runtime_rejects_admission_after_alias_key_loss(self):
        from quantlab.trading.runtime.sinopac_aliases import KEY_FILE

        self.ready()
        command = self.command(UiAction.TEST_SIM_ORDER)
        original = self.bundle.engine.state
        before = len(self.native._seen)
        (self.bundle.launch.root / KEY_FILE).unlink()
        result = self.request(Operation.COMMAND, command)
        self.assertFalse(result.receipt.accepted)
        self.assertEqual(result.receipt.code, 'reconciliation_required')
        view = self.state().manual
        self.assertIn('reconciliation_required', view.reasons)
        self.assertFalse(view.can_submit)
        self.assertFalse(view.can_prepare)
        self.assertEqual(self.bundle.engine.state, original)
        self.assertEqual(len(self.native._seen), before)

    def test_alias_key_loss_with_pending_order_cannot_admit_new_account_scope(self):
        from quantlab.trading.runtime.sinopac_aliases import KEY_FILE
        from quantlab.trading.runtime.sinopac_transition import select_accounts

        self.test_actual_dispatch_diagnostic_canceled_then_normal_order_and_no_financial_projection()
        owner = self.bundle.sinopac_connection
        original_orders = self.bundle.engine.state.orders
        self.assertTrue(original_orders)
        self.assertTrue(any(row.plan.account_ref == self.alias for row in original_orders))
        journal_path = self.bundle.launch.root / 'manual-trading-v2.sqlite'
        self.assertTrue(journal_path.exists())
        stale_command = self.command(UiAction.TEST_SIM_ORDER)
        before = len(self.native._seen)
        (self.bundle.launch.root / KEY_FILE).unlink()
        configuration, selected = owner.preferences.load()
        self.assertEqual(selected, ())
        self.assertEqual(owner.preferences.known_accounts(), ())
        accounts = discover_accounts(self.native._accounts, Environment.BROKER_SIMULATION, alias_key=owner.preferences.alias_key)
        owner.accounts, owner.selected = accounts, selected
        with self.assertRaises(DomainError) as error:
            select_accounts(owner, (accounts[0].alias,), owner.ticket)
        self.assertEqual(error.exception.code, 'reconciliation_required')
        self.assertEqual(len(self.native._seen), before)
        self.assertEqual(self.bundle.engine.state.orders, original_orders)
        self.assertEqual(owner.selected, ())
        with self.assertRaises(DomainError) as refused:
            self.request(Operation.COMMAND, stale_command)
        self.assertEqual(refused.exception.code, 'capability_missing')
        self.assertEqual(len(self.native._seen), before)

    def test_materialization_without_confirmation_cannot_submit_and_pump_never_auto_cycles(self):
        self.bundle.poll_ports()
        self.assertTrue(self.state().manual.can_prepare)
        self.assertFalse(self.state().manual.can_submit)
        self.assertFalse(self.request(Operation.COMMAND, self.command(UiAction.TEST_SIM_ORDER)).receipt.accepted)
        with patch('quantlab.trading.application.coordinator.run_cycle', side_effect=AssertionError('automatic cycle')):
            self.bundle.pump()
        self.assertFalse(any(row[0] == 'place_order' for row in self.native._seen))

    def test_query_failure_clears_fresh_observation_and_old_scope_rejected_after_relogin(self):
        self.ready()
        scope = self.state().manual.scope
        self.native._failure['list_positions'] = RuntimeError('private-native-detail')
        self.clock.value += timedelta(seconds=15)  # nothing happened, so this is when the positions are read again
        self.bundle.poll_ports()
        self.assertFalse(self.bundle.engine.state.reconciled)
        self.assertEqual(self.bundle.engine.manual_observations, {})
        self.assertTrue(self.state().manual.halted)
        self.assertNotIn('private-native-detail', dumps(self.state()))
        self.bundle.sinopac_connection.publish(generation='fake-login-b')
        command = UiCommand(
            UiAction.TEST_SIM_ORDER,
            self.state().version,
            environment=scope.environment,
            account_ref=scope.account_ref,
            context_id=scope.context_id,
            context_epoch=scope.context_epoch,
            connection_generation=scope.connection_generation,
            connection_revision=scope.connection_revision,
        )
        self.assertFalse(self.request(Operation.COMMAND, command).receipt.accepted)
        self.assertFalse(any(row[0] == 'place_order' for row in self.native._seen))

    def test_resource_completion_after_owned_close_cannot_open_a_manual_ledger(self):
        def delayed_resource(owner, alias):
            self.bundle.close()
            return self.resources

        self.bundle.sinopac_connection.resource_factory = delayed_resource
        self.bundle.poll_ports()
        self.assertIsNone(self.bundle.engine)
        self.assertIsNone(self.bundle.manual_runtime.resource_store.journal)
        self.assertFalse((self.bundle.launch.root / 'manual-trading-v2.sqlite').exists())
        self.assertEqual(len([row for row in self.native._seen if row[0] == 'logout']), 1)
        self.assertFalse(any(row[0] == 'place_order' for row in self.native._seen))

    def test_envelope_alias_and_form_scope_mismatch_rejected_before_native_sink(self):
        self.ready()
        scope = self.state().manual.scope
        command = replace(self.command(UiAction.TEST_SIM_ORDER), account_ref='foreign-alias')
        with self.assertRaises(DomainError):
            self.request(Operation.COMMAND, command)
        mutation = ManualMutationForm(replace(scope, context_epoch=9), 'wrong-scope', 'unknown-order', confirmed=True)
        self.assertFalse(self.request(Operation.COMMAND, self.command(UiAction.CANCEL_MANUAL, manual_mutation=mutation)).receipt.accepted)
        self.assertFalse(any(row[0] in ('place_order', 'cancel_order') for row in self.native._seen))

    def test_bare_stop_reconcile_and_cancel_all_stay_controls_bare_resume_is_rejected(self):
        self.ready()
        for action in (UiAction.STOP_NEW, UiAction.RECONCILE, UiAction.CANCEL_ENTRIES):
            receipt = self.request(Operation.COMMAND, UiCommand(action, self.state().version)).receipt
            self.assertTrue(receipt.accepted, receipt)
        self.assertTrue(self.state().manual.halted)
        with self.assertRaises(DomainError):
            self.request(Operation.COMMAND, UiCommand(UiAction.RESUME, self.state().version))
        self.assertEqual(self.native.financial_queries, 0)
        self.assertFalse(any(row[0] == 'place_order' for row in self.native._seen))

    def test_batch_observed_before_concurrent_stop_is_discarded_without_reviving_book(self):
        self.ready()
        original = self.native.list_positions

        def positions(*args, **kwargs):
            receipt = self.bundle.execute(UiCommand(UiAction.STOP_NEW, self.state().version))
            self.assertTrue(receipt.accepted, receipt)
            return original(*args, **kwargs)

        self.native.list_positions = positions
        self.clock.value += timedelta(seconds=15)
        with patch.object(self.bundle.manual_runtime.service, 'adopt', wraps=self.bundle.manual_runtime.service.adopt) as adopt:
            self.bundle.poll_ports()
            adopt.assert_not_called()
        self.assertTrue(self.state().manual.halted)
        self.assertFalse(any(row[0] == 'place_order' for row in self.native._seen))

    def test_a_broken_kline_store_hides_neither_the_book_nor_the_receipt_of_a_stop(self):
        self.ready()
        self.bundle.market_terminal.active = True
        self.bundle.kline_store._check_error = DomainError('kline_store_unavailable', 'fixture')
        self.addCleanup(setattr, self.bundle.kline_store, '_check_error', None)
        state = self.state()
        self.assertEqual(next(row.allocation for row in state.accounts if row.account_ref == self.alias), D('40000'))
        self.assertEqual({view.health.history_error for view in state.market_watch}, {'kline_store_unavailable'})
        response = self.request(Operation.COMMAND, self.command(UiAction.STOP_NEW))
        self.assertTrue(response.receipt.accepted, response.receipt)
        self.assertTrue(self.bundle.engine.state.stopped)

    def test_an_unexpected_fault_is_answered_and_a_command_is_never_called_a_plain_failure(self):
        key = b'offline-owned-manual-pipe-auth-key'
        for operation, command, fault, code in (
            (Operation.SNAPSHOT, None, KeyError('private detail'), 'operation_failed'),
            (Operation.SNAPSHOT, None, OSError('private detail'), 'operation_failed'),
            (Operation.COMMAND, UiCommand(UiAction.STOP_NEW, 0), KeyError('private detail'), 'outcome_unknown'),
            (Operation.COMMAND, UiCommand(UiAction.STOP_NEW, 0), OSError('private detail'), 'outcome_unknown'),
        ):
            with self.subTest(operation=operation, fault=fault):
                handlers = _Handlers(self.bundle, key)
                server, client = Pipe(duplex=True)
                self.addCleanup(server.close)
                self.addCleanup(client.close)
                request = Request(
                    uuid4().hex,
                    Environment.BROKER_SIMULATION,
                    self.alias,
                    datetime.now(timezone.utc) + timedelta(seconds=10),
                    operation,
                    command,
                )
                with (
                    patch('quantlab.trading.runtime.server._dispatch', side_effect=fault),
                    self.assertLogs('quantlab.trading.runtime.server', 'ERROR') as logs,
                ):
                    handlers.start(server)
                    authentication = _BoundedAuthentication(client)
                    answer_challenge(authentication, key)
                    deliver_challenge(authentication, key)
                    client.send_bytes(dumps(request).encode('utf-8'))
                    self.assertTrue(client.poll(2), 'owned authenticated response deadline')
                    response = loads(client.recv_bytes().decode('utf-8'))
                    handlers.join()
                self.assertEqual((response.request_id, response.code, response.receipt), (request.request_id, code, None))
                self.assertIn(type(fault).__name__, logs.output[0])
                self.assertNotIn('private detail', logs.output[0])

    def test_an_executed_command_keeps_its_receipt_when_the_state_cannot_be_composed(self):
        self.ready()
        command = self.command(UiAction.STOP_NEW)
        for fault in (DomainError('official_stock_invalid'), OSError('disk'), KeyError('defect')):
            with self.subTest(fault=fault):
                request = Request(
                    uuid4().hex, Environment.BROKER_SIMULATION, self.alias, datetime.now(timezone.utc) + timedelta(seconds=10), Operation.COMMAND, command
                )
                sent = []
                connection = SimpleNamespace(
                    poll=lambda seconds: True, recv_bytes=lambda limit, body=dumps(request): body.encode('utf-8'), send_bytes=sent.append
                )
                receipt = UiReceipt(True, 'ok', '')
                with (
                    patch.object(self.bundle, 'execute', return_value=receipt),
                    patch.object(self.bundle, 'snapshot', side_effect=fault),
                    self.assertLogs('quantlab.trading.runtime.server', 'ERROR'),
                ):
                    _Handlers(self.bundle, b'unused')._request(connection)
                response = loads(sent[0].decode('utf-8'))
                self.assertEqual((response.request_id, response.code, response.receipt, response.state), (request.request_id, '', receipt, None))

    def test_a_command_refused_for_another_account_keeps_its_receipt_too(self):
        self.ready()
        command = replace(self.command(UiAction.STOP_NEW), account_ref='another-account')
        request = Request(
            uuid4().hex, Environment.BROKER_SIMULATION, self.alias, datetime.now(timezone.utc) + timedelta(seconds=10), Operation.COMMAND, command
        )
        sent, receipt = [], UiReceipt(False, 'state_conflict', '')
        connection = SimpleNamespace(poll=lambda seconds: True, recv_bytes=lambda limit: dumps(request).encode('utf-8'), send_bytes=sent.append)
        with (
            patch.object(self.bundle.manual_runtime, 'handles', return_value=True),
            patch('quantlab.trading.runtime.server.refusal_command', return_value=command),
            patch.object(self.bundle, 'execute', return_value=receipt),
            patch.object(self.bundle, 'snapshot', side_effect=OSError('disk')),
            self.assertLogs('quantlab.trading.runtime.server', 'ERROR'),
        ):
            _Handlers(self.bundle, b'unused')._request(connection)
        self.assertEqual(loads(sent[0].decode('utf-8')).receipt, receipt)

    def test_an_executed_command_keeps_its_receipt_when_the_state_cannot_be_sent(self):
        self.ready()
        request = Request(
            uuid4().hex,
            Environment.BROKER_SIMULATION,
            self.alias,
            datetime.now(timezone.utc) + timedelta(seconds=10),
            Operation.COMMAND,
            self.command(UiAction.STOP_NEW),
        )
        sent, receipt = [], UiReceipt(True, 'ok', '')
        connection = SimpleNamespace(poll=lambda seconds: True, recv_bytes=lambda limit: dumps(request).encode('utf-8'), send_bytes=sent.append)
        too_large = replace(self.bundle.snapshot(self.alias), issues=tuple('issue' for _ in range(10001)))
        with (
            patch.object(self.bundle, 'execute', return_value=receipt),
            patch.object(self.bundle, 'snapshot', return_value=too_large),
            self.assertLogs('quantlab.trading.runtime.server', 'ERROR'),
        ):
            _Handlers(self.bundle, b'unused')._request(connection)
        response = loads(sent[0].decode('utf-8'))
        self.assertEqual((response.request_id, response.code, response.receipt, response.state), (request.request_id, '', receipt, None))

    def test_refused_requests_and_probes_are_not_logged_as_faults(self):
        def broken(limit):
            raise EOFError

        expired = Request(uuid4().hex, Environment.BROKER_SIMULATION, self.alias, datetime.now(timezone.utc) - timedelta(seconds=10), Operation.SNAPSHOT)
        for receive in (lambda limit: dumps(expired).encode('utf-8'), lambda limit: b'probe', broken):
            sent = []
            with self.assertNoLogs('quantlab.trading.runtime.server'):
                _Handlers(self.bundle, b'unused')._request(SimpleNamespace(poll=lambda seconds: True, recv_bytes=receive, send_bytes=sent.append))
            self.assertTrue(loads(sent[0].decode('utf-8')).code)

    def test_a_logged_fault_names_the_innermost_place(self):
        def deep(level):
            if not level:
                raise ValueError('fixture')
            deep(level - 1)

        with self.assertLogs('quantlab.trading.runtime.server', 'ERROR') as logs:
            try:
                deep(9)
            except ValueError as error:
                _FailureLog('fixture').record(error)
        self.assertIn(f'at {Path(__file__).name}:{deep.__code__.co_firstlineno + 2} < ', logs.output[0])

    def test_authenticated_pipe_uses_real_handler_and_releases_owned_connection(self):
        self.ready()
        key = b'offline-owned-manual-pipe-auth-key'
        handlers = _Handlers(self.bundle, key)
        server, client = Pipe(duplex=True)
        try:
            handlers.start(server)
            authentication = _BoundedAuthentication(client)
            answer_challenge(authentication, key)
            deliver_challenge(authentication, key)
            command = self.command(UiAction.TEST_SIM_ORDER)
            request = Request(
                uuid4().hex, Environment.BROKER_SIMULATION, self.alias, datetime.now(timezone.utc) + timedelta(seconds=10), Operation.COMMAND, command
            )
            client.send_bytes(dumps(request).encode('utf-8'))
            self.assertTrue(client.poll(2), 'owned authenticated response deadline')
            response = loads(client.recv_bytes().decode('utf-8'))
            self.assertEqual(response.request_id, request.request_id)
            self.assertTrue(response.receipt.accepted, response)
            self.assertIsNotNone(response.state.manual.preview)
            self.assertFalse(any(row[0] == 'place_order' for row in self.native._seen))
        finally:
            client.close()
            handlers.join()
            server.close()
        self.assertFalse(handlers.threads)


class EngineWorkerLoopTests(unittest.TestCase):
    """The engine's worker loops outlive any fault, and every fault reaches the log and the screen."""

    def setUp(self):
        self.case = ManualRuntimeIntegrationTests()
        self.addCleanup(self.case.doCleanups)
        self.case.setUp()
        self.case.ready()
        self.bundle = self.case.bundle
        self.manual = self.bundle.manual_runtime

    def test_an_unexpected_query_fault_is_shown_halts_the_book_and_recovers_without_a_restart(self):
        adapter, observe = self.manual.adapter, self.manual.adapter.observe_manual
        seen = []

        def fail():
            adapter.observe_manual = lambda *args: (_ for _ in ()).throw(ValueError('private broker detail'))

        def inspect_then_repair():
            state = self.case.state()
            seen.append((self.manual.error, state.manual.halted, 'operation_failed' in state.manual.reasons, state.manual.can_submit))
            seen.append((self.bundle.engine.state.reconciled, self.bundle.engine.manual_observations, self.bundle.engine.storage_failed))
            adapter.observe_manual = observe

        with self.assertLogs('quantlab.trading.runtime.server', 'ERROR') as logs:
            _poll_broker(self.bundle, Rounds(fail, lambda: None, inspect_then_repair))

        self.assertEqual(seen, [('operation_failed', True, True, False), (False, {}, False)])
        self.assertEqual(self.manual.error, '')
        self.assertTrue(self.bundle.engine.state.reconciled)
        self.assertEqual(len(logs.output), 1, 'the same fault must not fill the log on every round')
        self.assertIn('ValueError', logs.output[0])
        self.assertNotIn('private broker detail', logs.output[0])

    def test_a_damaged_settings_file_no_longer_ends_the_query_worker(self):
        owner = self.bundle.sinopac_connection
        for store, meanwhile in ((owner.maintenance.store, ('', True)), (owner.preferences.store, ('settings_unavailable', False))):
            with self.subTest(store.path.name):
                original = store.path.read_bytes() if store.path.exists() else None

                def damage(path=store.path):
                    path.write_text('{', encoding='utf-8')

                def repair(path=store.path, content=original):
                    path.write_bytes(content) if content is not None else path.unlink()

                seen = []
                look = lambda: seen.append((self.manual.error, self.bundle.engine.state.reconciled))
                _poll_broker(self.bundle, Rounds(damage, look, repair, look))
                self.assertEqual(seen[0], meanwhile, 'account facts need the account file only')
                self.assertEqual((self.manual.error, self.bundle.engine.state.reconciled), ('', True))

    def coordinate(self, *, market=None, alerts=None, trading=None, rounds=3):
        """Run real coordinator rounds with a fault in one stage; return what each trading round saw."""
        automatic, seen = self.bundle.automatic_runtime, []
        automatic.gap = False

        def raising(fault):
            def call():
                raise fault()

            return call

        def pump():
            seen.append(automatic.gap)
            automatic.gap = False
            if trading is not None:
                raise trading()

        with (
            patch.object(self.bundle.market_terminal, 'poll', raising(market) if market is not None else self.bundle.market_terminal.poll),
            patch.object(self.bundle.alerts, 'poll', raising(alerts) if alerts is not None else self.bundle.alerts.poll),
            patch.object(automatic, 'pump', pump),
        ):
            _coordinate(self.bundle, Rounds(*[lambda: None] * rounds))
        return seen

    def test_a_market_fault_is_a_visible_gap_but_never_stops_or_latches_trading(self):
        for fault, expected in (
            (lambda: ValueError('private market detail'), 'operation_failed'),
            (lambda: sqlite3.OperationalError('database is locked'), 'operation_failed'),
            (lambda: DomainError('kline_store_unavailable'), 'kline_store_unavailable'),
        ):
            with self.subTest(fault=fault()), self.assertLogs('quantlab.trading.runtime.server', 'ERROR') as logs:
                self.assertEqual(self.coordinate(market=fault), [True, True, True])
                self.assertFalse(self.bundle.engine.storage_failed)
                self.assertEqual({view.health.history_error for view in self.bundle.market_terminal.views()}, {expected})
                self.assertEqual(len(logs.output), 1)
                self.assertNotIn('private market detail', logs.output[0])
        self.assertEqual(self.coordinate(), [False, False, False])
        self.assertEqual({view.health.history_error for view in self.bundle.market_terminal.views()}, {''})

    def test_an_alert_fault_is_shown_without_a_market_gap_and_trading_continues(self):
        with self.assertLogs('quantlab.trading.runtime.server', 'ERROR') as logs:
            self.assertEqual(self.coordinate(alerts=lambda: ValueError('fixture')), [False, False, False])
        self.assertIn('alert scan', logs.output[0])
        self.assertFalse(self.bundle.engine.storage_failed)
        self.assertEqual(self.bundle.alerts.service.warning, 'alert.scanner_gap')

    def test_a_trading_fault_still_latches_the_journal_and_a_typed_issue_does_not(self):
        self.assertEqual(self.coordinate(trading=lambda: DomainError('risk_rejected')), [False, False, False])
        self.assertFalse(self.bundle.engine.storage_failed)
        with self.assertLogs('quantlab.trading.runtime.server', 'ERROR') as logs:
            self.assertEqual(self.coordinate(trading=lambda: ValueError('fixture')), [False])
        self.assertTrue(self.bundle.engine.storage_failed)
        self.assertIn('trading cycle', logs.output[0])

    def test_a_gap_that_cannot_be_applied_stops_trading_instead_of_being_ignored(self):
        with (
            patch.object(self.bundle.market_terminal, 'poll_failed', side_effect=RuntimeError('fixture')),
            self.assertLogs('quantlab.trading.runtime.server', 'ERROR'),
        ):
            self.assertEqual(self.coordinate(market=lambda: ValueError('fixture')), [])
        self.assertTrue(self.bundle.engine.storage_failed)

    def test_nothing_is_polled_for_display_while_the_engine_is_closing(self):
        self.bundle.closing = True
        self.addCleanup(setattr, self.bundle, 'closing', False)
        with (
            patch.object(self.bundle.market_terminal, 'poll', side_effect=AssertionError('closing')),
            patch.object(self.bundle.alerts, 'poll', side_effect=AssertionError('closing')),
        ):
            self.bundle.poll_market()
            self.bundle.poll_alerts()

    def test_a_heartbeat_fault_latches_the_journal_and_is_logged_wherever_it_is_caught(self):
        for target, name in ((self.bundle, 'heartbeat'), (self.bundle.engine, 'fence')):
            with self.subTest(target=name):
                self.bundle.engine.storage_failed = False
                with (
                    patch.object(target, name, side_effect=OSError('private path')),
                    self.assertLogs('quantlab.trading.runtime.server', 'ERROR') as logs,
                ):
                    _heartbeat(self.bundle, Rounds(lambda: None, lambda: None))
                self.assertTrue(self.bundle.engine.storage_failed)
                self.assertEqual(len(logs.output), 1)
                self.assertNotIn('private path', logs.output[0])
        self.bundle.engine.storage_failed = False

    def test_two_alternating_faults_are_logged_once_each(self):
        faults = _FailureLog('stage')
        with self.assertLogs('quantlab.trading.runtime.server', 'ERROR') as logs:
            for _ in range(50):
                for error in (ValueError('a'), KeyError('b')):
                    try:
                        raise error
                    except (ValueError, KeyError) as caught:
                        faults.record(caught.with_traceback(None))
        self.assertEqual(len(logs.output), 2)


class ManualAggregateRuntimeTests(ManualRuntimeIntegrationTests):
    sdk_class = fixtures.MultiAccountManualSDK

    def setUp(self):
        super().setUp()
        from test_trading_adapters import ShioajiContractTests

        stock = ShioajiContractTests()
        stock.setUp()
        binding = stock.adapter().bindings[stock.spec.instrument_id]
        owner = self.bundle.sinopac_connection
        self.stock_alias = next(row.alias for row in owner.accounts if row.market is Market.STOCK)
        resource = replace(
            self.resources,
            catalog=Catalog((binding.spec,)),
            bindings=(binding,),
            accounts=tuple(row for row in owner.accounts if row.alias == self.stock_alias),
            capabilities=(replace(self.resources.capabilities[0], account_ref=self.stock_alias, markets=frozenset((Market.STOCK,))),),
            limits=(ContractPriceLimits(binding.spec.instrument_id, D('18'), D('22'), self.clock.now()),),
        )
        owner.resource_factory = lambda _owner, alias: resource if alias == self.stock_alias else self.resources

    def test_all_aliases_share_one_engine_and_unselected_book_obligations_are_retained(self):
        self.ready()
        state = self.request(Operation.SNAPSHOT, account=self.stock_alias).state
        scope = state.manual.scope
        command = UiCommand(
            UiAction.ENABLE_MANUAL_BOOK,
            state.version,
            environment=scope.environment,
            account_ref=scope.account_ref,
            context_id=scope.context_id,
            context_epoch=scope.context_epoch,
            connection_generation=scope.connection_generation,
            connection_revision=scope.connection_revision,
            manual_book=ManualBookForm(scope, D('60000'), True),
        )
        self.assertTrue(self.request(Operation.COMMAND, command, account=self.stock_alias).receipt.accepted)
        engine = self.bundle.engine
        self.assertEqual(set(engine.gateways), {self.alias, self.stock_alias})
        self.assertEqual(len({id(gateway) for gateway in engine.gateways.values()}), 1)
        books = engine.state.manual_books
        self.assertEqual(sum(row.capital for row in books), D('100000'))
        self.assertEqual(sum(row.allocation for row in self.state().accounts), D('100000'))
        owner = self.bundle.sinopac_connection
        owner.selected = (self.alias,)
        self.bundle.poll_ports()
        self.assertIs(self.bundle.engine, engine)
        self.assertEqual({row.account_ref: row.capital for row in engine.state.manual_books}, {row.account_ref: row.capital for row in books})
        self.assertEqual(set(engine.gateways), {self.alias, self.stock_alias})
        self.assertTrue(self.state().manual.halted)
        self.assertFalse(engine.state.reconciled)
        self.assertEqual(len([row for row in self.native._seen if row[0] == 'login']), 1)


if __name__ == '__main__':
    unittest.main()
