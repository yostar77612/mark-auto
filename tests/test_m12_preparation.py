"""M12-D: the owner's preparation, its confirmation, the loss locks of earlier days and the false state_conflict.

The native SDK is an offline double. Only its fake orders are counted; nothing here can reach a broker.
"""

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
import sqlite3
import tempfile
from threading import Event, RLock, Thread, current_thread
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import test_ds18_engine as ds18
import test_m2_daily_runtime as daily
import test_manual_runtime_integration as built
from test_trading_adapters import MutableClock, instrument
from test_trading_application import failing_append
from quantlab.trading.adapters.storage.ledger import Ledger
from quantlab.trading.application import automatic, preparation
from quantlab.trading.application.automatic_state import EvaluationStatus
from quantlab.trading.application.codec import dumps, loads
from quantlab.trading.application.context import Catalog, ExecutionConfiguration
from quantlab.trading.application.contracts import UiAction, UiCommand
from quantlab.trading.application.engine import TradingEngine
from quantlab.trading.application.errors import ERROR_TABLE
from quantlab.trading.application.events import reconcile
from quantlab.trading.application.facade import LocalFacade
from quantlab.trading.application.preparation_contracts import PreparationConfirm, PreparationItem
from quantlab.trading.application.sessions import synchronize_session
from quantlab.trading.application.workflows import run_research
from quantlab.trading.domain.auto_cycle import EvaluationCursor
from quantlab.trading.domain.models import Environment, Market, OrderStatus, PositionLot
from quantlab.trading.domain.validation import DomainError
from quantlab.trading.runtime.bootstrap import RuntimeBundle, build_runtime
from quantlab.trading.runtime.build import synthetic_calendar
from quantlab.trading.runtime.config import RuntimeLaunch
from quantlab.trading.runtime.protocol import Operation

D = Decimal
SIM = Environment.BROKER_SIMULATION
ACCOUNT, MODEL = 'account_daily_loss_limit', 'research_model_daily_loss_limit'


class PreparedDay:
    """A strategy book one day after a loss lock, through the public host command route."""

    def __init__(self, add_cleanup, *, lock=ACCOUNT):
        self.fixture = daily.native.DailyNativeFixture(add_cleanup)
        self.bundle = daily.public_bundle(self.fixture)
        self.engine = self.fixture.engine
        fixture = self.fixture
        fixture.deploy()
        self.record = daily.DailyRuntimeTests.deploy_future_with_normal_five_minute_exit(self)
        fixture.start()
        if lock:
            self.latch(lock)
        if not lock:
            automatic.pause_automatic(self.engine, 'program_restarted')
        fixture.close()
        fixture.close_other_accounts()
        fixture.refresh(fixture.next_session().opens_at + timedelta(minutes=1))
        self.bundle.pump()

    def latch(self, code, dated=True):
        state = self.engine.state
        day = state.trading_day
        changes = dict(stopped=True, issues=tuple(sorted({*state.issues, code})))
        if dated and code == ACCOUNT:
            changes['account_daily_locks'] = (*state.account_daily_locks, (self.fixture.account_ref, day))
        if dated and code == MODEL:
            changes['automatic'] = replace(state.automatic, research_model_daily_locks=(day,))
        self.engine._persist('fixture_loss', replace(state, **changes))
        automatic.pause_automatic(self.engine, code)

    def persist(self, **changes):
        self.engine._persist('fixture_fact', replace(self.engine.state, **changes))

    def send(self, action, form=None, **changes):
        command = UiCommand(action, self.engine.state.version + self.bundle.version_offset, environment=SIM, preparation=form)
        return self.bundle.execute(replace(command, **changes))

    def prepare(self):
        receipt = self.send(UiAction.PREPARE_AUTOMATIC)
        assert receipt.accepted, receipt
        return receipt.preparation

    def confirm(self, view, confirmed=True):
        return self.send(UiAction.CONFIRM_AUTOMATIC, PreparationConfirm(view.token, confirmed))

    def kinds(self):
        return [event.kind for event in self.engine.journal.replay()]


def words(code):
    return ERROR_TABLE[code].explanation + ERROR_TABLE[code].action


def failed(view):
    return {row.key: row.code for row in view.items if row.state != 'PASS'}


class PreparationTests(unittest.TestCase):
    def day(self, **options):
        self.host = PreparedDay(self.addCleanup, **options)
        self.engine, self.fixture = self.host.engine, self.host.fixture
        return self.host

    def manual_lot(self):
        record = self.engine.state.strategies[0]
        spec = self.fixture.spec
        return PositionLot('manual-lot', 'account', spec.instrument_id, 'manual', 1, record.policy, 1000, D('20'), self.engine.state.trading_day, 0)

    def assert_not_resumed(self, *, released=False):
        state = self.engine.state
        self.assertTrue(state.stopped and state.automatic.auto_paused)
        self.assertEqual('earlier_loss_locks_released' in self.host.kinds(), released)

    def test_a_confirmed_preparation_releases_yesterdays_lock_and_the_strategy_really_enters_and_exits(self):
        for code in (ACCOUNT, MODEL):
            with self.subTest(code=code):
                host = self.day(lock=code)
                self.assertFalse(host.send(UiAction.AUTO_RESUME).accepted, 'without the release the day can never be resumed')
                placed = self.fixture.placed()
                view = host.prepare()
                self.assertEqual((view.ready, failed(view), view.old_loss_locks), (True, {}, (code,)))
                self.assert_not_resumed()
                self.assertIn(code, self.engine.state.issues)
                locks = self.engine.state.account_daily_locks, self.engine.state.automatic.research_model_daily_locks

                receipt = host.confirm(view)

                self.assertTrue(receipt.accepted, receipt)
                state = self.engine.state
                self.assertFalse(state.stopped or state.automatic.auto_paused)
                self.assertNotIn(code, state.issues)
                self.assertEqual((state.account_daily_locks, state.automatic.research_model_daily_locks), locks, 'the dated record stays')
                self.assertEqual({row.account_ref for row in state.preflight if row.trade_date == state.trading_day}, set(self.engine.gateways))
                self.assertFalse(any(day == state.trading_day for _, day in state.preflight_blocks))
                kinds = host.kinds()
                self.assertLess(kinds.index('earlier_loss_locks_released'), len(kinds) - 1 - kinds[::-1].index('automatic_resumed_explicitly'))
                self.assertEqual(self.fixture.placed(), placed, 'the confirmation itself sends nothing')
                self.enter_and_exit(placed)

    def enter_and_exit(self, placed):
        fixture, spec = self.fixture, self.fixture.case.spec
        day = self.engine.state.trading_day
        for price, end, count in ((D('25000'), (9, 10), 1), (D('24998'), (9, 15), 2)):
            at = fixture.session(day, spec).opens_at.replace(hour=end[0], minute=end[1])
            fixture.refresh(at, futures_price=price)
            bars = tuple(row for row in fixture.minutes(day=day, spec=spec, price=price) if at - timedelta(minutes=5) <= row.start < at)
            daily.DailyRuntimeTests.deliver(self, bars)
            self.assertEqual(fixture.placed(), placed + count, self.engine.state.automatic)
            fixture.case.native.fill(fixture.case.native.trades[-1], 1, price)
            fixture.adopt(at + timedelta(seconds=1))
        self.assertEqual([row.plan.reduce_only for row in self.engine.state.orders[-2:]], [False, True])
        self.assertFalse(any(row.quantity for row in self.engine.state.positions))

    @property
    def bundle(self):
        return self.host.bundle

    def test_condition_1_a_lock_of_today_or_without_a_provable_day_is_never_released(self):
        host = self.day(lock='')
        clean = self.engine.state
        for name, dated, code in (
            ('today', True, None),
            ('today without a date', False, 'loss_lock_undated'),
            ('left without a date', False, 'loss_lock_undated'),
        ):
            for lock in (ACCOUNT, MODEL):
                with self.subTest(name, lock=lock):
                    self.engine._persist('fixture_back', replace(clean, version=self.engine.state.version))
                    if name == 'left without a date':
                        host.persist(issues=tuple(sorted({*clean.issues, lock})))
                    else:
                        host.latch(lock, dated)
                    view = host.prepare()
                    self.assertEqual((view.ready, view.old_loss_locks), (False, ()))
                    self.assertEqual(failed(view)['loss'], code or lock)
                    self.assertEqual(host.confirm(view).code, code or lock)
                    self.assertIn(lock, self.engine.state.issues)
                    self.assert_not_resumed()

    def test_condition_1_the_platform_lock_of_today_blocks_and_one_of_yesterday_does_not(self):
        host = self.day()
        day = self.engine.state.trading_day
        host.persist(daily_locks=(day - timedelta(days=1),))
        self.assertTrue(host.prepare().ready)
        host.persist(daily_locks=(day,))
        view = host.prepare()
        self.assertEqual(failed(view)['loss'], ACCOUNT)
        self.assertFalse(host.confirm(view).accepted)
        self.assert_not_resumed()

    def test_the_confirmation_reconciles_again_and_looks_again_after_it(self):
        host = self.day()
        reconcile_now = automatic.reconcile_automatic

        def refuses(engine, **values):
            raise DomainError('reconciliation_required')

        def finds_a_change(engine, **values):
            reconcile_now(engine, **values)
            host.persist(account_daily_locks=(*engine.state.account_daily_locks, ('stock-alias', engine.state.trading_day - timedelta(days=9))))

        for found, code in ((refuses, 'reconciliation_required'), (finds_a_change, 'preparation_changed')):
            with self.subTest(code):
                view = host.prepare()
                self.assertTrue(view.ready)
                with patch.object(automatic, 'reconcile_automatic', found):
                    self.assertEqual(host.confirm(view).code, code)
                self.assert_not_resumed()

    def test_an_unreadable_settings_file_is_an_item_of_its_own(self):
        host = self.day(lock='')
        host.bundle.sinopac_connection.settings_error = 'settings_unavailable'
        view = host.prepare()
        self.assertEqual(failed(view), {'settings': 'settings_unavailable'})
        self.assertEqual(host.confirm(view).code, 'settings_unavailable')

    def test_a_manual_stop_is_named_and_only_the_owner_removes_it(self):
        host = self.day(lock='')
        self.assertTrue(host.prepare().ready)
        books = self.engine.state.manual_books
        halted = tuple(replace(row, halted=True, reasons=('risk_rejected',)) for row in books)
        for name, change, code in (
            ('stopped', dict(manual_stopped=True), 'manual_stop_active'),
            ('halted', dict(manual_books=halted), 'manual_book_halted'),
            ('both', dict(manual_stopped=True, manual_books=halted), 'manual_stop_active'),
        ):
            with self.subTest(name):
                host.persist(manual_stopped=False, manual_books=books)
                host.persist(**change)
                view = host.prepare()
                self.assertEqual(failed(view), {'manual': code})
                self.assertEqual(host.confirm(view).code, code)
                named = next(row.account_ref for row in view.items if row.key == 'manual')
                self.assertEqual(named, '' if name == 'stopped' else books[0].account_ref, 'one of two books is halted, so it has a name')
                for key, value in change.items():
                    self.assertEqual(getattr(self.engine.state, key), value)
        minutes = tuple(row for row in self.engine.state.strategies if row.parameters.bar_interval != '1d')
        host.persist(strategies=minutes, manual_stopped=False)
        self.assertNotIn('manual', failed(host.prepare()), 'a halted manual book does not end a run on minutes')
        host.persist(manual_stopped=True)
        self.assertEqual(failed(host.prepare()), {'manual': 'manual_stop_active'})
        self.assertNotIn('日線', words('manual_stop_active'), 'the stop also holds back a book with minute strategies only')
        for word in ('重新啟動', '重新登入', '日線'):
            self.assertIn(word, ERROR_TABLE['manual_book_halted'].explanation)
        for code in ('manual_stop_active', 'manual_book_halted', 'manual_stop_position'):
            self.assertIn('恢復人工新單', ERROR_TABLE[code].action)
        self.assertNotIn('停止所有新倉', ERROR_TABLE['preparation_already_running'].action)

    def test_a_halted_book_with_a_manual_position_asks_for_the_position_first(self):
        """The resume of a book is refused while it holds one, so pressing it cannot be the first step."""
        self.day(lock='')
        state = self.engine.state
        first, second = state.manual_books
        held = replace(self.manual_lot(), account_ref=first.account_ref, strategy_id=first.book_id)
        halted = tuple(replace(row, halted=True, reasons=('manual_restarted',)) for row in state.manual_books)
        minutes = tuple(row for row in state.strategies if row.parameters.bar_interval != '1d')
        both = (held, replace(held, lot_id='other', account_ref=second.account_ref, strategy_id=second.book_id))
        for name, change, code, account in (
            ('halted', dict(manual_books=halted, positions=(held,)), 'manual_stop_position', first.account_ref),
            ('sold', dict(manual_books=halted, positions=(replace(held, quantity=0),)), 'manual_book_halted', first.account_ref),
            ('stopped, the other book is free', dict(manual_stopped=True, strategies=minutes, positions=(held,)), 'manual_stop_active', ''),
            ('stopped, no book is free', dict(manual_stopped=True, strategies=minutes, positions=both), 'manual_stop_position', first.account_ref),
        ):
            with self.subTest(name):
                self.engine.state = replace(state, **change)
                item = preparation._manual_stop(self.engine)
                self.assertEqual((item.code, item.account_ref), (code, account))

    def test_the_permission_waits_for_the_connection_and_the_account_and_does_not_ask_for_a_test_order(self):
        host = self.day(lock='')
        base = self.fixture.base
        good = base.owner_view
        unsigned = tuple(replace(row, signed=False) for row in good.accounts)
        unknown = tuple(replace(row, signed=None) for row in good.accounts)
        lot = replace(self.manual_lot(), account_ref='stock-alias')
        for held in ((), (lot,)):
            self.engine.state = replace(self.engine.state, positions=held)
            for name, view in (
                ('disconnected', replace(good, phase='DISCONNECTED')),
                ('unsigned', replace(good, accounts=unsigned)),
                ('unknown', replace(good, accounts=unknown)),
            ):
                with self.subTest(name, held=bool(held)):
                    base.owner_view = view
                    items = {row.key: row for row in preparation.survey(self.engine, host.bundle.automatic_runtime._owner_facts()).items}
                    self.assertEqual(items['permission'].code, 'preflight_permission_waiting')
        self.assertNotIn('測試', words('preflight_permission_waiting'))
        nobody = preparation.OwnerFacts('', 'capability_missing', ())
        items = {row.key: row for row in preparation.survey(self.engine, nobody).items}
        self.assertEqual(items['permission'].code, 'preflight_permission_waiting')

    def test_with_several_accounts_the_failing_one_is_named(self):
        host = self.day(lock='')
        base = self.fixture.base
        accounts = tuple(replace(row, signed=False) if row.alias == 'stock-alias' else row for row in base.owner_view.accounts)
        base.owner_view = replace(base.owner_view, accounts=accounts)
        rows = {row.key: row for row in host.prepare().items}
        self.assertEqual((rows['account'].state, rows['account'].account_ref), ('FAIL', 'stock-alias'))
        self.assertEqual(rows['service'].account_ref, '')

    def test_an_owner_that_left_reads_as_a_connection_and_not_as_a_conflict(self):
        host = self.day(lock='')
        host.bundle.manual_runtime.stamp = ('former', *host.bundle.manual_runtime.stamp[1:])
        self.assertEqual(failed(host.prepare())['connection'], 'preflight_connection')

    def test_the_digest_covers_the_facts_behind_the_decision(self):
        self.day()
        owner = preparation.OwnerFacts('stamp', '', ())
        state = self.engine.state
        digest = lambda: preparation._facts_digest(self.engine, owner, ())
        before, order = digest(), state.orders[-1]
        for name, change in {
            'day': dict(trading_day=state.trading_day + timedelta(days=1)),
            'order': dict(orders=(*state.orders[:-1], replace(order, filled=order.filled + 1))),
            'status': dict(orders=(*state.orders[:-1], replace(order, status=OrderStatus.UNKNOWN))),
            'issues': dict(issues=(*state.issues, 'x')),
            'strategy': dict(strategies=state.strategies[:-1]),
        }.items():
            with self.subTest(name):
                self.engine.state = replace(state, **change)
                self.assertNotEqual(digest(), before)
        self.engine.state = state
        self.assertEqual(digest(), before)

        def of(account):
            return preparation._facts_digest(self.engine, owner, (PreparationItem('account', 'FAIL', 'preflight_account', account),))

        self.assertNotEqual(of('stock-alias'), of('future-alias'), 'the same failure of another account is another situation')

    def test_condition_1_an_earlier_and_a_present_lock_together_stay(self):
        host = self.day()
        host.persist(account_daily_locks=(*self.engine.state.account_daily_locks, ('future-alias', self.engine.state.trading_day)))
        view = host.prepare()
        self.assertEqual(view.old_loss_locks, ())
        self.assertEqual(host.confirm(view).code, ACCOUNT)
        self.assertIn(ACCOUNT, self.engine.state.issues)

    def test_condition_1_a_lock_dated_after_the_ledger_day_stays(self):
        host = self.day()
        host.persist(account_daily_locks=(('future-alias', self.engine.state.trading_day + timedelta(days=3)),))
        self.assertEqual(host.prepare().old_loss_locks, ())

    def test_condition_2_every_unresolved_outcome_blocks_the_release(self):
        host = self.day()
        order = self.engine.state.orders[-1]
        cursor = EvaluationCursor('s', 1, order.plan.instrument_id, '5m', self.fixture.clock.now())
        changes = {
            'an order': dict(orders=(*self.engine.state.orders[:-1], replace(order, status=OrderStatus.UNKNOWN))),
            'a request': dict(manual_requests=tuple(replace(row, outcome_known=False) for row in self.engine.state.manual_requests)),
            'an evaluation': dict(automatic=replace(self.engine.state.automatic, evaluations=(EvaluationStatus(cursor, cursor.bar_end, phase='INTERRUPTED'),))),
        }
        for name, change in changes.items():
            with self.subTest(name):
                before = self.engine.state
                host.persist(**change)
                view = host.prepare()
                self.assertEqual(failed(view)['orders'], 'order_result_unknown')
                self.assertFalse(host.confirm(view).accepted)
                self.assert_not_resumed()
                self.engine._persist('fixture_back', replace(before, version=self.engine.state.version))

    def test_condition_2_without_todays_reconciliation_nothing_is_released(self):
        host = self.day()
        rows = self.engine.manual_observations
        for name, spoil in (
            ('missing', lambda: setattr(self.engine, 'manual_observations', {})),
            ('stale', lambda: setattr(self.engine, 'manual_observations', {k: replace(v, as_of=v.as_of - timedelta(seconds=31)) for k, v in rows.items()})),
            ('not agreeing', lambda: host.persist(reconciled=False)),
        ):
            with self.subTest(name):
                good = host.prepare()
                self.assertTrue(good.ready)
                spoil()
                self.assertFalse(host.confirm(good).accepted)
                self.assert_not_resumed()
                view = host.prepare()
                self.assertIn('reconciliation', failed(view))
                self.assertFalse(host.confirm(view).accepted)
                self.assert_not_resumed()
                self.engine.manual_observations = rows
                host.persist(reconciled=True)

    def test_condition_3_a_failing_check_of_any_account_blocks_and_never_locks_the_day(self):
        host = self.day()
        base, key = self.fixture.base, self.engine.clock.now()
        fresh = dict(self.engine.quotes)
        for name, spoil, item, code in (
            ('disconnected', lambda: setattr(base, 'owner_view', replace(base.owner_view, phase='DISCONNECTED')), 'connection', 'preflight_connection'),
            ('market', lambda: self.engine.quotes.clear(), 'market', 'preflight_market'),
            ('closed', lambda: setattr(self.fixture.clock, 'value', key.replace(hour=23)), 'service', 'preflight_service'),
        ):
            with self.subTest(name):
                view, owner_view = host.prepare(), base.owner_view
                self.assertTrue(view.ready, failed(view))
                spoil()
                self.assertFalse(host.confirm(view).accepted)
                after = host.prepare()
                self.assertEqual(failed(after)[item], code)
                self.assertFalse(host.confirm(after).accepted)
                self.assert_not_resumed()
                self.assertFalse(any(day == self.engine.state.trading_day for _, day in self.engine.state.preflight_blocks))
                self.assertFalse(any(row.trade_date == self.engine.state.trading_day for row in self.engine.state.preflight))
                base.owner_view, self.fixture.clock.value = owner_view, key
                self.engine.quotes.update(fresh)

    def test_condition_3_a_day_already_locked_by_a_failed_check_stays_locked(self):
        host = self.day()
        host.persist(preflight_blocks=((self.fixture.account_ref, self.engine.state.trading_day),))
        view = host.prepare()
        self.assertEqual(failed(view), {'today': 'preflight_blocked'})
        self.assertEqual(host.confirm(view).code, 'preflight_blocked')
        self.assert_not_resumed()

    def test_condition_4_only_an_explicit_confirmation_of_what_was_shown_counts_and_only_once(self):
        host = self.day()
        view = host.prepare()
        self.assertEqual(host.confirm(view, confirmed=False).code, 'preparation_confirmation_required')
        self.assert_not_resumed()
        self.assertEqual(host.confirm(view).code, 'preparation_required', 'a refused confirmation needs a new look')
        host.prepare()
        self.assertEqual(host.send(UiAction.CONFIRM_AUTOMATIC).code, 'preparation_confirmation_required')
        view = host.prepare()
        self.assertEqual(host.send(UiAction.CONFIRM_AUTOMATIC, PreparationConfirm('another.token', True)).code, 'preparation_required')
        with self.assertRaises(DomainError):
            PreparationConfirm(view.token, 1)
        self.host.bundle.automatic_runtime.prepared = ''  # a new process
        self.assertEqual(host.confirm(view).code, 'preparation_required')
        self.assert_not_resumed()
        self.assertEqual(host.send(UiAction.CONFIRM_AUTOMATIC, PreparationConfirm(host.prepare().token, True), expected_version=1).code, 'state_conflict')

    def test_anything_that_changed_since_the_look_is_refused(self):
        host = self.day()
        state = self.engine.state
        for name, change in {
            'stop': dict(manual_stopped=not state.manual_stopped),
            'strategy': dict(strategies=tuple(replace(row, evidence_hash='b' * 64) for row in state.strategies)),
            'pause': dict(automatic=replace(state.automatic, reasons=(*state.automatic.reasons, 'x'))),
            'lock': dict(account_daily_locks=(*state.account_daily_locks, ('stock-alias', state.trading_day - timedelta(days=9)))),
        }.items():
            with self.subTest(name):
                view = host.prepare()
                self.assertTrue(view.ready)
                host.persist(**change)
                # A record whose evidence no longer matches is named by the item itself, like a manual stop.
                named = {'stop': 'manual_stop_active', 'strategy': 'daily_signal_basis_mismatch'}
                self.assertEqual(host.confirm(view).code, named.get(name, 'preparation_changed'))
                self.assert_not_resumed()
                self.engine._persist('fixture_back', replace(state, version=self.engine.state.version))

    def test_another_connection_generation_after_the_look_is_refused(self):
        host = self.day()
        view, base, manual = host.prepare(), self.fixture.base, host.bundle.manual_runtime
        base.owner_view = replace(base.owner_view, revision=base.owner_view.revision + 1)
        manual.stamp = (base.owner_view.generation, base.owner_view.revision, *manual.stamp[2:])
        self.assertEqual(host.confirm(view).code, 'preparation_changed')
        self.assert_not_resumed()
        self.assertTrue(host.confirm(host.prepare()).accepted)

    def test_a_failure_after_the_release_leaves_it_released_and_stopped(self):
        for name in ('resume', 'storage'):
            with self.subTest(name):
                host = self.day()
                view = host.prepare()
                if name == 'resume':
                    guard = patch.object(automatic, 'resume_automatic', side_effect=DomainError('risk_rejected'))
                else:
                    guard = failing_append(self.engine, 'automatic_resumed_explicitly')
                with guard:
                    self.assertFalse(host.confirm(view).accepted)
                self.assert_not_resumed(released=True)
                last = loads(self.engine.journal.replay()[-1].payload)
                self.assertTrue(last.stopped and last.automatic.auto_paused)
                self.assertNotIn(ACCOUNT, last.issues)

    def test_a_release_that_cannot_be_written_releases_nothing(self):
        host = self.day()
        view = host.prepare()
        with failing_append(self.engine, 'earlier_loss_locks_released'):
            self.assertFalse(host.confirm(view).accepted)
        self.assertIn(ACCOUNT, loads(self.engine.journal.replay()[-1].payload).issues)
        self.assertTrue(self.engine.storage_failed)
        self.assertEqual(host.send(UiAction.PREPARE_AUTOMATIC).code, 'engine_fault')

    def test_a_running_day_whose_ledger_failed_is_not_reported_as_healthy(self):
        host = self.day(lock='')
        self.assertTrue(host.confirm(host.prepare()).accepted)
        self.engine.storage_failed = True
        self.assertEqual(host.send(UiAction.PREPARE_AUTOMATIC).code, 'engine_fault')

    def test_a_new_loss_of_today_found_by_the_resume_locks_again(self):
        host = self.day()
        view = host.prepare()

        def loss(engine):
            host.latch(MODEL)

        with patch.object(automatic, 'observe_research_model_limits', loss):
            self.assertFalse(host.confirm(view).accepted)
        self.assertTrue(self.engine.state.stopped and self.engine.state.automatic.auto_paused)
        self.assertEqual(failed(host.prepare())['loss'], MODEL)

    def test_the_released_day_survives_a_restart_and_still_waits_for_the_owner(self):
        host = self.day()
        self.assertTrue(host.confirm(host.prepare()).accepted)
        engine = ds18._reopen_engine(
            SimpleNamespace(engine=self.engine, clock=self.fixture.clock, base=self.fixture.base, bundle=host.bundle, case=self.fixture.case)
        )
        self.assertTrue(engine.state.stopped and engine.state.automatic.auto_paused)
        self.assertNotIn(ACCOUNT, engine.state.issues)
        self.assertTrue(engine.state.account_daily_locks)

    def test_preparing_permits_nothing_records_no_check_and_never_stops_a_running_day(self):
        host = self.day(lock='')
        before, placed = self.engine.state, self.fixture.placed()
        for _ in range(3):
            view = host.prepare()
        after = self.engine.state
        self.assertTrue(after.stopped and after.automatic.auto_paused)
        self.assertEqual((after.preflight, after.preflight_blocks), (before.preflight, before.preflight_blocks))
        self.assertTrue(host.confirm(view).accepted)
        version = self.engine.state.version
        view = host.prepare()
        self.assertEqual(failed(view)['automatic'], 'preparation_already_running')
        self.assertEqual(self.engine.state.version, version, 'a running day is only looked at')
        self.assertFalse(self.engine.state.automatic.auto_paused)
        self.assertEqual(self.fixture.placed(), placed)

    def test_a_ready_answer_means_the_resume_works_and_every_reason_has_a_text(self):
        host = self.day(lock='')
        self.assertTrue(host.prepare().ready)
        host.persist(strategies=tuple(replace(row, state='RULE_VALID') for row in self.engine.state.strategies))
        self.assertEqual(failed(host.prepare()), {'strategy': 'preparation_no_strategy'})
        host.persist(account_daily_baselines=(), daily_account_closes=(), daily_closing_quotes=())
        missing = failed(host.prepare())
        self.assertIn('baseline', missing)
        self.assertNotIn('today', missing)
        host.bundle.sinopac_connection.settings_error = 'settings_unavailable'
        host.persist(issues=(*self.engine.state.issues, 'outcome_unknown', 'risk_rejected', 'state_conflict'))
        view = host.prepare()
        self.assertEqual({row.code for row in view.items if row.key == 'state'}, {'outcome_unknown', 'risk_rejected', 'state_conflict_latched'})
        for code in (*failed(view).values(), view.conflict_code):
            self.assertIn(code, ERROR_TABLE)
        self.assertEqual((view.conflict, view.conflict_code), ('BLOCKED', 'state_conflict_has_history'))

    def test_the_confirmation_holds_the_writer_so_a_stop_comes_before_or_after_it(self):
        host = self.day()
        view, entered, stopped = host.prepare(), Event(), []
        resume = automatic.resume_automatic

        def slow(engine):
            entered.set()
            stopper.join(0.3)
            self.assertFalse(stopped)
            resume(engine)

        def stop():
            entered.wait(5)
            with self.engine.lock:
                automatic.pause_automatic(self.engine, 'automatic_paused')
                stopped.append(True)

        stopper = Thread(target=stop)
        stopper.start()
        with patch.object(automatic, 'resume_automatic', slow):
            self.assertTrue(host.confirm(view).accepted)
        stopper.join(5)
        self.assertTrue(stopped and self.engine.state.stopped and self.engine.state.automatic.auto_paused)


class EvidenceTests(unittest.TestCase):
    """The preparation makes the check that the first entry makes, and says so before the owner resumes."""

    day = PreparationTests.day
    bundle = PreparationTests.bundle
    FUTURE = 'mixed-open-future v1'

    def outdate_the_future(self):
        """The research of the future stops matching and nothing else changes: closes, and the research of the stock, stay good."""
        rows = self.engine.state.strategies
        research = replace(loads(rows[-1].research_blob), fingerprint='f' * 64)
        self.host.persist(strategies=(*rows[:-1], replace(rows[-1], research_blob=dumps(research))))

    def bar(self, end, price):
        fixture, spec = self.fixture, self.fixture.case.spec
        day = self.engine.state.trading_day
        at = fixture.session(day, spec).opens_at.replace(hour=end[0], minute=end[1])
        fixture.refresh(at, futures_price=price)
        bars = tuple(row for row in fixture.minutes(day=day, spec=spec, price=price) if at - timedelta(minutes=5) <= row.start < at)
        daily.DailyRuntimeTests.deliver(self, bars)
        return at

    def evidence(self, view):
        return [(row.subject, row.state, row.code) for row in view.items if row.key == 'evidence']

    def test_research_the_entry_would_refuse_is_not_reported_as_ready(self):
        host = self.day(lock='')
        self.assertEqual(self.evidence(host.prepare()), [('', 'PASS', '')])
        self.outdate_the_future()

        view = host.prepare()

        self.assertEqual(self.evidence(view), [(self.FUTURE, 'FAIL', 'strategy_evidence_stale')])
        self.assertFalse(view.ready)
        receipt = host.confirm(view)
        self.assertEqual((receipt.accepted, receipt.code), (False, 'strategy_evidence_stale'))
        self.assertTrue(self.engine.state.automatic.auto_paused)
        # What it foretells: resumed all the same, the first entry pauses the whole run on this very reason.
        self.assertTrue(host.send(UiAction.AUTO_RESUME).accepted)
        placed = self.fixture.placed()
        self.bar((9, 10), D('25000'))
        self.assertEqual(self.fixture.placed(), placed)
        self.assertTrue(self.engine.state.automatic.auto_paused)
        self.assertIn('strategy_evidence_stale', self.engine.state.automatic.reasons)

    def test_a_changed_term_of_a_contract_is_named(self):
        host = self.day(lock='')
        future = self.fixture.case.spec.instrument_id
        self.engine.catalog = Catalog(
            tuple(replace(row, tick_size=row.tick_size * 2) if row.instrument_id == future else row for row in self.engine.catalog.instruments)
        )
        self.assertEqual(self.evidence(host.prepare()), [(self.FUTURE, 'FAIL', 'strategy_evidence_stale')])

    def test_the_named_remedies_clear_it(self):
        for remedy in ('disable', 'research again'):
            with self.subTest(remedy):
                host = self.day(lock='')
                self.outdate_the_future()
                future = self.engine.state.strategies[-1]
                reference = f'{future.strategy_id}:{future.version}'
                with self.engine.lock:
                    if remedy == 'disable':
                        self.engine.disable_strategy(reference)
                    else:
                        self.engine.validate_strategy(reference)
                        run_research(self.engine, reference, self.engine.history[self.fixture.case.spec.instrument_id])
                        self.engine.deploy(reference)
                view = host.prepare()
                self.assertEqual(self.evidence(view), [('', 'PASS', '')])
                self.assertTrue(view.ready, failed(view))

    def test_a_held_lot_is_warned_about_and_its_exit_still_goes_out(self):
        host = self.day(lock='')
        self.assertTrue(host.confirm(host.prepare()).accepted)
        placed, native = self.fixture.placed(), self.fixture.case.native
        at = self.bar((9, 10), D('25000'))
        native.fill(native.trades[-1], 1, D('25000'))
        self.fixture.adopt(at + timedelta(seconds=1))
        self.assertTrue(any(row.quantity for row in self.engine.state.positions))
        self.outdate_the_future()
        automatic.pause_automatic(self.engine, 'program_restarted')

        view = host.prepare()

        self.assertEqual(self.evidence(view), [(self.FUTURE, 'WARN', 'strategy_evidence_stale')])
        self.assertTrue(view.ready, failed(view))
        self.assertTrue(host.confirm(view).accepted)
        self.bar((9, 15), D('24998'))
        self.assertEqual(self.fixture.placed(), placed + 2)
        self.assertTrue(self.engine.state.orders[-1].plan.reduce_only)

    def test_the_official_history_is_read_ahead_of_the_locks(self):
        """The cache that an entry reads from is emptied by every minute bar, so the check takes what was just read."""
        host = self.day(lock='')
        source = self.engine.daily_signal_source
        history = source.history
        self.engine.daily_signal_cached_only = True
        readings = []

        def reading(instrument_id, calendar, *, through, start=None):
            readings.append(instrument_id)
            if len(readings) == 1:
                raise DomainError('daily_signal_source_unverified', 'official cache changed while verifying history')
            # The engine goes on writing while the history is read; the command is still the one that was current.
            host.persist()
            return history(instrument_id, calendar, through=through, start=start)

        with patch.object(source, 'cached_history', Mock(return_value=None)), patch.object(source, 'history', reading):
            view = host.prepare()
            self.assertEqual(len(readings), 2)
            self.assertEqual(self.evidence(view), [('', 'PASS', '')])
            self.assertTrue(view.ready, failed(view))
            self.assertTrue(host.confirm(view).accepted)
            self.assertFalse(self.engine.state.automatic.auto_paused)

    def test_a_history_that_cannot_be_read_names_why_and_is_not_ready(self):
        host = self.day(lock='')
        self.engine.daily_signal_cached_only = True
        broken = DomainError('daily_signal_source_unverified', 'fixture')
        with (
            patch.object(self.engine.daily_signal_source, 'cached_history', Mock(return_value=None)),
            patch.object(self.engine.daily_signal_source, 'history', Mock(side_effect=broken)),
        ):
            view = host.prepare()
        self.assertEqual(self.evidence(view), [('daily-next-session-native v1', 'UNKNOWN', 'daily_signal_source_unverified')])
        self.assertFalse(view.ready)
        stale = host.send(UiAction.PREPARE_AUTOMATIC, expected_version=0)
        self.assertEqual((stale.accepted, stale.code), (False, 'state_conflict'))


class StuckExitTests(unittest.TestCase):
    """The claim of a forced exit whose order was never written, prepared through the application."""

    def setUp(self):
        self.case = ds18.Ds18UnsentForcedExitTests()
        self.addCleanup(self.case.doCleanups)
        self.case.setUp()
        self.engine = self.case.engine
        self.owner = preparation.OwnerFacts('stamp', '', ())

    def look(self):
        return preparation.prepare(self.engine, lambda: self.owner).stuck_exits

    def test_a_proven_unsent_exit_is_settled_and_shown_with_its_evidence(self):
        placed = self.case.fx.base.placed()
        (row,) = self.look()
        self.assertEqual((row.instrument_id, row.trade_date), (self.case.lot.instrument_id, self.engine.state.trading_day))
        self.assertEqual((row.ledger_code, row.broker_code, row.settled_by_reconciliation), ('exit_never_journaled', 'exit_broker_no_order', True))
        self.assertIs(self.case.attempt().status, OrderStatus.REJECTED)
        self.assertEqual(self.case.fx.base.placed(), placed)
        self.assertEqual(self.look(), ())

    def test_any_doubt_keeps_it_unknown_and_names_the_side_that_doubts(self):
        observations = self.engine.manual_observations
        for code, changes in {
            'exit_broker_history_missing': dict(orders=lambda rows: tuple(row for row in rows if row.local_order_id != self.case.lot.lot_id)),
            'exit_broker_order_found': dict(orders=lambda rows: (*rows, self.case.unexplained_exit())),
            'exit_broker_position_differs': dict(positions=lambda rows: ()),
            'exit_broker_unverified': dict(as_of=lambda moment: moment - timedelta(seconds=31)),
        }.items():
            with self.subTest(code=code):
                self.engine.manual_observations = observations
                self.case.observe(**changes)
                view = preparation.prepare(self.engine, lambda: self.owner)
                (row,) = view.stuck_exits
                self.assertEqual((row.ledger_code, row.broker_code, row.settled_by_reconciliation), ('exit_never_journaled', code, False))
                self.assertFalse(view.ready)
                self.assertEqual(failed(view)['orders'], 'order_result_unknown')
                self.assertIs(self.case.attempt().status, OrderStatus.UNKNOWN)
                for text in (row.ledger_code, row.broker_code):
                    self.assertIn(text, ERROR_TABLE)

    def test_the_long_ledger_is_read_once_and_the_digest_covers_the_position(self):
        journal = self.engine.journal
        with patch.object(journal, 'replay', side_effect=journal.replay) as read:
            self.case.observe(positions=lambda rows: ())
            (row,) = self.look()
        self.assertEqual((read.call_count, row.ledger_code), (1, 'exit_never_journaled'))
        self.assertIs(self.engine.journal, journal)
        state = self.engine.state
        before = preparation._facts_digest(self.engine, self.owner, ())
        self.engine.state = replace(state, positions=tuple(replace(lot, quantity=lot.quantity + 1) for lot in state.positions))
        self.assertNotEqual(preparation._facts_digest(self.engine, self.owner, ()), before)

    def test_a_heartbeat_that_fails_meanwhile_is_a_fault_of_the_ledger_and_not_of_the_control_record(self):
        """The heartbeat of the program runs on its own thread and knows the ledger of the engine by its identity."""
        bundle, journal = self.case.fx.bundle, self.engine.journal
        host = SimpleNamespace(
            lock=RLock(), journals=(journal,), engine=self.engine, launch=bundle.launch, control_failed=False, _control_failure=Mock(name='control_failure')
        )
        beating, replay = [], journal.replay

        def slow():
            if not beating:
                beating.append(Thread(target=RuntimeBundle.heartbeat, args=(host,)))
                beating[0].start()
                beating[0].join(0.3)  # it waits for the writer, or has gone wrong already
            return replay()

        beat = journal.heartbeat

        def lost(now):
            if current_thread() is beating[0]:
                raise DomainError('ownership_conflict')
            return beat(now)

        with patch.object(journal, 'replay', slow), patch.object(journal, 'heartbeat', lost):
            with self.engine.lock:  # as the runtime holds it
                self.look()
            beating[0].join(5)
        self.assertFalse(beating[0].is_alive())
        host._control_failure.assert_not_called()
        self.assertTrue(self.engine.storage_failed)

    def test_events_appended_between_the_two_uses_are_read_as_well(self):
        """The valuation after a restart is written before the proof; an older reading would prove nothing."""
        state = self.engine.state
        self.engine._persist('fixture_restart', replace(state, issues=(*state.issues, 'stale_quote')))
        (row,) = self.look()
        self.assertEqual((row.ledger_code, row.settled_by_reconciliation), ('exit_never_journaled', True))

    def test_a_recorded_order_and_an_unverified_ledger_are_told_apart(self):
        entry = next(row for row in self.engine.state.orders if row.order_id == self.case.lot.lot_id)
        state = self.engine.state
        with patch.object(self.engine.journal, 'replay', return_value=()):
            self.assertEqual(self.look()[0].ledger_code, 'exit_ledger_unverified')
        sent = replace(entry, order_id='sent-exit', key=self.case.attempt().key, status=OrderStatus.UNKNOWN)
        self.engine._persist('fixture_order', replace(state, version=self.engine.state.version, orders=(*state.orders, sent)))
        self.assertEqual(self.look()[0].ledger_code, 'exit_order_recorded')


class ConflictTests(unittest.TestCase):
    """The false date rollback, in the real host with its real ledger file."""

    def setUp(self):
        self.host = built.ManualRuntimeIntegrationTests()
        self.addCleanup(self.host.doCleanups)
        self.host.setUp()
        self.bundle, self.clock = self.host.bundle, self.host.clock

    def open(self, *, flag=True):
        self.bundle.poll_ports()
        self.engine = self.bundle.engine
        self.assertIsNotNone(self.engine)
        if flag:
            self.persist(issues=tuple(sorted({*self.engine.state.issues, 'state_conflict'})))
            self.bundle.poll_ports()

    def persist(self, **changes):
        self.engine._persist('fixture_fact', replace(self.engine.state, **changes))

    def send(self, action, form=None):
        state = self.host.state()
        command = UiCommand(action, state.version, environment=SIM, preparation=form)
        return self.host.request(Operation.COMMAND, command).receipt

    def look(self):
        receipt = self.send(UiAction.PREPARE_AUTOMATIC)
        self.assertTrue(receipt.accepted, receipt)
        return receipt.preparation

    def clear(self, view, confirmed=True):
        return self.send(UiAction.CLEAR_STATE_CONFLICT, PreparationConfirm(view.token, confirmed))

    def backups(self):
        folder = self.bundle.launch.root / 'backups'
        return sorted(folder.iterdir()) if folder.exists() else []

    def test_the_owner_clears_one_code_with_one_event_after_a_verified_copy(self):
        self.open()
        self.persist(issues=(*self.engine.state.issues, 'risk_rejected'))
        view = self.look()
        self.assertEqual((view.conflict, view.conflict_code, view.ready), ('CLEARABLE', 'state_conflict_latched', False))
        before, events = self.engine.state, self.engine.journal.replay()

        receipt = self.clear(view)

        self.assertTrue(receipt.accepted, receipt)
        after = self.engine.journal.replay()
        self.assertEqual(after[:-1], events)
        self.assertEqual(after[-1].kind, 'state_conflict_cleared_by_owner')
        expected = replace(before, issues=tuple(code for code in before.issues if code != 'state_conflict'))
        self.assertIn('risk_rejected', expected.issues)
        self.assertEqual(replace(self.engine.state, version=before.version, events=before.events), expected)
        (copy,) = self.backups()
        self.assertEqual(copy.name, receipt.reference)
        ledger = Ledger(copy, 'test', datetime.now(timezone.utc))
        self.assertEqual(ledger.replay(), events)
        ledger.close()
        self.assertEqual(self.look().conflict, 'NONE')

    def test_it_needs_the_owners_confirmation_of_this_look(self):
        self.open()
        view = self.look()
        self.assertEqual(self.clear(view, confirmed=False).code, 'preparation_confirmation_required')
        self.assertEqual(self.clear(view).code, 'preparation_required')
        self.look()
        self.assertEqual(self.send(UiAction.CLEAR_STATE_CONFLICT).code, 'preparation_confirmation_required')
        self.look()
        self.assertEqual(self.send(UiAction.CLEAR_STATE_CONFLICT, PreparationConfirm('x.y', True)).code, 'preparation_required')
        view = self.look()
        self.assertFalse(self.send(UiAction.CONFIRM_AUTOMATIC, PreparationConfirm(view.token, True)).accepted)
        self.assertIn('state_conflict', self.engine.state.issues)
        self.assertEqual(self.backups(), [])

    def test_nothing_else_ever_removes_it(self):
        self.open()
        for _ in range(3):
            self.bundle.poll_ports()
            self.bundle.pump()
            view = self.look()
            self.send(UiAction.CONFIRM_AUTOMATIC, PreparationConfirm(view.token, True))
            for action in (UiAction.AUTO_RECONCILE, UiAction.AUTO_RESUME, UiAction.RECONCILE, UiAction.RESUME, UiAction.STOP_NEW):
                self.host.request(Operation.COMMAND, self.host.command(action))
            self.clock.value += timedelta(days=1)
        self.assertIn('state_conflict', self.engine.state.issues)
        self.assertNotIn('state_conflict_cleared_by_owner', [row.kind for row in self.engine.journal.replay()])
        root, clock = self.bundle.launch.root, self.clock
        old = self.engine
        self.bundle.close()
        journal = Ledger(root / 'manual-trading-v2.sqlite', 'manual-sim-trading-v2', datetime.now(timezone.utc))
        engine = TradingEngine(journal, clock, old.calendar, old.catalog, old.gateways, configuration=old.configuration, fees=old.fees)
        self.assertIn('state_conflict', engine.state.issues)
        journal.close()

    def test_a_trace_in_any_single_event_of_the_history_keeps_it(self):
        self.open()
        state = self.engine.state
        self.host_ready = built.ManualRuntimeIntegrationTests()
        self.addCleanup(self.host_ready.doCleanups)
        self.host_ready.setUp()
        self.host_ready.ready()
        book = self.host_ready.bundle.engine.state.manual_books[0]
        cursor = EvaluationCursor('s', 1, 'TMF:202611', '5m', self.clock.now())
        traces = {
            'book': dict(manual_books=(book,)),
            'claim': dict(automatic=replace(state.automatic, evaluations=(EvaluationStatus(cursor, cursor.bar_end),))),
            'resumed': dict(automatic=replace(state.automatic, resumed_at=self.clock.now())),
            'event': dict(event_ids=('a:b',)),
            'cost': dict(costs=D('1')),
        }
        for name, trace in traces.items():
            with self.subTest(name):
                fresh = ConflictTests()
                self.addCleanup(fresh.doCleanups)
                fresh.setUp()
                fresh.open()
                clean = fresh.engine.state
                fresh.persist(**trace)
                fresh.persist(**{key: getattr(clean, key) for key in trace})
                self.assertFalse(preparation._acted(fresh.engine.state))
                view = fresh.look()
                self.assertEqual((view.conflict, view.conflict_code), ('BLOCKED', 'state_conflict_has_history'))
                self.assertEqual(fresh.clear(view).code, 'state_conflict_has_history')
                self.assertIn('state_conflict', fresh.engine.state.issues)
                self.assertEqual(fresh.backups(), [])

    def test_orders_positions_and_every_other_sign_of_action_count(self):
        from quantlab.trading.application.state import AppState, EventCursor

        self.assertFalse(preparation._acted(AppState()))
        row, day = (object(),), AppState().trading_day
        for name in (
            *('orders', 'positions', 'manual_books', 'manual_requests', 'manual_receivables', 'manual_acquisitions', 'corporate_actions', 'rolls'),
            *('protection_stops', 'reconciliation', 'event_ids', 'event_hashes', 'daily_locks', 'account_daily_locks'),
        ):
            with self.subTest(name):
                self.assertTrue(preparation._acted(replace(AppState(), **{name: row})))
        for name, value in (('last_remote_sequence', 1), ('realized_pnl', D('1')), ('costs', D('1')), ('cursors', (EventCursor('a', 1),))):
            with self.subTest(name):
                self.assertTrue(preparation._acted(replace(AppState(), **{name: value})))
        claims = AppState().automatic
        for name in ('evaluations', 'forced_attempts', 'intraday_decisions', 'intraday_afternoon_days', 'research_model_daily_locks'):
            with self.subTest(name):
                self.assertTrue(preparation._acted(replace(AppState(), automatic=replace(claims, **{name: (day,)}))))
        for change in (dict(intents=row), dict(authorized_run='run')):
            with self.subTest(change=change):
                self.assertTrue(preparation._acted(replace(AppState(), automatic=replace(claims, daily=replace(claims.daily, **change)))))

    def test_a_history_that_cannot_be_read_completely_keeps_it(self):
        self.open()
        replay = self.engine.journal.replay

        def rewritten(**changes):
            first, *others = replay()
            return (replace(first, payload=dumps(replace(loads(first.payload), **changes))), *others)

        for name, read in (
            ('empty', lambda: ()),
            ('cut', lambda: replay()[:-1]),
            ('hole', lambda: (*replay()[:1], *replay()[2:])),
            ('foreign', lambda: (replace(replay()[0], payload=dumps(())), *replay()[1:])),
            ('environment', lambda: rewritten(environment=Environment.LIVE)),
            ('version', lambda: rewritten(version=9)),
            ('damaged', lambda: (_ for _ in ()).throw(DomainError('journal_failed'))),
        ):
            with self.subTest(name), patch.object(self.engine.journal, 'replay', read):
                self.assertEqual(preparation.assess_conflict(self.engine), ('BLOCKED', 'state_conflict_unproven'))

    def test_a_failed_or_differing_copy_clears_nothing(self):
        self.open()
        journal = self.engine.journal
        backup = journal.backup

        def differing(path):
            backup(path)
            other = sqlite3.connect(path)
            other.execute('DELETE FROM events WHERE seq=(SELECT MAX(seq) FROM events)')
            other.commit()
            other.close()

        def damaged(path):
            backup(path)
            other = sqlite3.connect(path)
            other.execute("UPDATE events SET digest='0' WHERE seq=1")
            other.commit()
            other.close()

        def full(_path):
            raise OSError('disk full')

        def locked(path):
            backup(path)
            raise sqlite3.OperationalError('database is locked')

        for fault in (differing, damaged, full, locked):
            with self.subTest(fault.__name__):
                view, version = self.look(), self.engine.state.version
                with patch.object(journal, 'backup', fault):
                    self.assertEqual(self.clear(view).code, 'state_conflict_backup_failed')
                self.assertEqual(self.engine.state.version, version)
                self.assertIn('state_conflict', self.engine.state.issues)
                self.assertEqual(self.backups(), [], 'an unverified copy is taken away again')

    def test_a_ledger_day_ahead_of_the_calendar_is_a_real_rollback_and_stays(self):
        self.open()
        self.clock.value -= timedelta(days=2)
        synchronize_session(self.engine)
        self.assertEqual(preparation.assess_conflict(self.engine), ('BLOCKED', 'state_conflict_day_ahead'))

    def test_a_failed_ledger_a_forbidden_engine_or_another_token_clears_nothing(self):
        self.open()
        view, version = self.look(), self.engine.state.version
        copies = []

        def clear(token=view.token):
            with self.assertRaises(DomainError) as refused:
                preparation.clear_conflict(self.engine, PreparationConfirm(token, True), lambda: copies.append(1))
            return refused.exception.code

        first, second = view.token.split('.')
        self.assertEqual(clear(first + '.' + 'f' * 64), 'preparation_changed')
        self.engine.storage_failed = True
        self.assertEqual(clear(), 'journal_failed')
        self.engine.storage_failed = False
        with patch.object(self.engine, 'assert_execution_allowed', side_effect=DomainError('production_orders_disabled')):
            self.assertEqual(clear(), 'production_orders_disabled')
        self.assertEqual((copies, self.engine.state.version), ([], version))
        self.assertEqual(preparation.clear_conflict(self.engine, PreparationConfirm('0' * 64 + '.' + second, True), lambda: 'copy'), 'copy')

    def test_a_failed_append_removes_nothing(self):
        self.open()
        view = self.look()
        with failing_append(self.engine, 'state_conflict_cleared_by_owner'):
            self.assertFalse(self.clear(view).accepted)
        self.assertIn('state_conflict', loads(self.engine.journal.replay()[-1].payload).issues)


class ConflictCauseTests(unittest.TestCase):
    OPEN = datetime(2026, 10, 23, 1, tzinfo=timezone.utc)  # 09:00 in Taipei, a Friday

    def engine(self, at, journal=None):
        from test_live_order_guard import GuardJournal

        self.clock = MutableClock()
        self.clock.value = at
        self.journal = journal or GuardJournal()
        gateway = SimpleNamespace()
        return TradingEngine(
            self.journal,
            self.clock,
            synthetic_calendar(),
            Catalog((instrument(Market.INDEX_FUTURE),)),
            {'future': gateway},
            configuration=ExecutionConfiguration(SIM, '', 'future', False, True),
            ownership_clock=self.clock.now,
        )

    def test_a_ledger_made_before_the_opening_or_on_a_weekend_is_not_flagged(self):
        thursday = (self.OPEN - timedelta(days=1)).date()
        for at, day in (
            (self.OPEN - timedelta(hours=1), thursday),
            (self.OPEN + timedelta(days=1), self.OPEN.date()),
            (self.OPEN + timedelta(hours=1), self.OPEN.date()),
        ):
            with self.subTest(at=at):
                engine = self.engine(at)
                self.assertNotIn('state_conflict', engine.state.issues)
                self.assertEqual(engine.state.trading_day, day)
                self.clock.value = at + timedelta(days=7)
                synchronize_session(engine)
                self.assertNotIn('state_conflict', engine.state.issues)

    def test_a_crash_right_after_the_first_event_does_not_flag_it_either(self):
        self.engine(self.OPEN - timedelta(hours=1))
        self.journal.events = self.journal.events[:1]
        self.assertNotIn('state_conflict', self.engine(self.OPEN - timedelta(minutes=30), self.journal).state.issues)

    def test_a_clock_that_really_went_back_is_still_flagged_even_on_an_empty_ledger(self):
        for restart in (False, True):
            with self.subTest(restart=restart):
                engine = self.engine(self.OPEN + timedelta(hours=1))
                day, back = engine.state.trading_day, self.OPEN - timedelta(days=1)
                if restart:
                    engine = self.engine(back, self.journal)
                else:
                    self.clock.value = back
                    synchronize_session(engine)
                self.assertIn('state_conflict', engine.state.issues)
                self.assertEqual(engine.state.trading_day, day)

    def test_a_ledger_whose_older_events_left_the_kept_list_is_not_taken_for_a_new_one(self):
        engine = self.engine(self.OPEN + timedelta(hours=1))
        engine.state = replace(engine.state, events=('startup_reconciliation_required',) * 199, version=400)
        self.journal.events = [None] * 400
        self.clock.value = self.OPEN - timedelta(days=1)
        synchronize_session(engine)
        self.assertIn('state_conflict', engine.state.issues)

    def test_the_account_reconciliation_of_other_hosts_does_not_drop_the_flag(self):
        import test_trading_broker_sessions as sessions

        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name)
        (root / 't').mkdir()  # that fixture works in the folder t two levels above its own file
        case = sessions.BrokerSessionLifecycleTests()
        with patch.object(sessions, '__file__', str(root / 'repository' / 'tests' / 'module.py')):
            case.setUp()
        self.addCleanup(case.tearDown)
        case.engine._persist('fixture', replace(case.engine.state, issues=(*case.engine.state.issues, 'state_conflict')))
        reconcile(case.engine)
        self.assertIn('state_conflict', case.engine.state.issues)


class RefusedEnvironmentTests(unittest.TestCase):
    def test_local_and_live_refuse_all_three_everywhere(self):
        actions = (UiAction.PREPARE_AUTOMATIC, UiAction.CONFIRM_AUTOMATIC, UiAction.CLEAR_STATE_CONFLICT)
        form = PreparationConfirm('a.b', True)
        for environment, account, sinopac, code in (
            (Environment.LOCAL, 'local-stock', False, 'capability_missing'),
            (Environment.LIVE, 'sinopac-pending', True, 'production_orders_disabled'),
            (Environment.LIVE, 'live-alias', False, 'production_orders_disabled'),
        ):
            with tempfile.TemporaryDirectory(dir=Path.cwd()) as folder:
                bundle = build_runtime(RuntimeLaunch(Path(folder), environment, account_ref=account, sinopac=sinopac))
                try:
                    for action in actions:
                        with self.subTest(environment=environment, sinopac=sinopac, action=action):
                            version = bundle.snapshot().version
                            receipt = bundle.execute(UiCommand(action, version, preparation=form))
                            self.assertEqual((receipt.accepted, receipt.code), (False, code))
                            self.assertEqual(bundle.snapshot().version, version)
                finally:
                    bundle.close()

    def test_the_plain_facade_refuses_them_too(self):
        for environment, code in ((SIM, 'capability_missing'), (Environment.LIVE, 'production_orders_disabled')):
            engine = ConflictCauseTests().engine(ConflictCauseTests.OPEN)
            engine.configuration = replace(engine.configuration, environment=environment) if environment is SIM else SimpleNamespace(environment=environment)
            for action in (UiAction.PREPARE_AUTOMATIC, UiAction.CONFIRM_AUTOMATIC, UiAction.CLEAR_STATE_CONFLICT):
                with self.subTest(environment=environment, action=action):
                    self.assertEqual(LocalFacade(engine).execute(UiCommand(action, engine.state.version)).code, code)


if __name__ == '__main__':
    unittest.main()
