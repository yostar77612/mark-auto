"""Wake a running fake SDK engine without restarting the process."""

from dataclasses import replace
from datetime import datetime
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, call, patch

import full_day_rehearsal as rehearsal
from desktop_app.strings.catalog import ui_text
from quantlab.trading.adapters.storage.ledger import Ledger
from quantlab.trading.application.notice_contracts import NoticeQuery
from quantlab.trading.domain.models import OrderStatus
from quantlab.trading.domain.research_strategies import TAIPEI
from quantlab.trading.domain.validation import DomainError
from quantlab.trading.runtime import server

DAY = rehearsal.TODAY


class WakeTests(TestCase):
    def setUp(self):
        app = self.app = rehearsal.installed(self, notices=True)
        path = rehearsal.day_path()
        app.open_running(DAY, path)
        app.run(DAY, path, 1, 50)
        self.engine = app.engine
        self.journal = app.engine.journal
        self.assertEqual(app.broker.net(), 4)

    def test_lease_jumps_and_protection(self):
        app, engine = self.app, self.engine
        for seconds in (31, 300, 28800):
            with self.subTest(seconds=seconds):
                generation = self.journal.fence.generation
                (expires,) = self.journal._db.execute('SELECT expires FROM owner WHERE scope=?', (self.journal.scope,)).fetchone()
                start = datetime.fromtimestamp(expires - self.journal.lease_seconds, TAIPEI).strftime('%Y-%m-%d %H:%M:%S')
                app.lease.seconds += seconds
                app.beat()
                self.assertEqual(self.journal.fence.generation, generation + 1)
                self.assertFalse(engine.storage_failed)
                self.assertTrue(engine.state.stopped)
                self.assertFalse(engine.state.reconciled)
                self.assertTrue(engine.state.automatic.auto_paused)
                self.assertFalse(engine.manual_observations)
                self.assertFalse(engine.manual_protective_observations)
                self.assertEqual(app.state().engine_state, 'WAITING_RECONCILIATION')
                app.look()
                notices = app.bundle.notices.view(NoticeQuery()).notices
                end = datetime.fromtimestamp(app.lease.seconds, TAIPEI).strftime('%Y-%m-%d %H:%M:%S')
                self.assertIn(f'{start} – {end}', [n.subject for n in notices if n.code == 'ENGINE_RECOVERED'])
        app.tick(19900)
        app.trade()
        self.assertEqual(app.broker.requests, 2)
        for index in range(51, 54):
            app.minute(DAY, index, (19900, 19910, 19890, 19900))
        self.assertEqual(app.broker.requests, 3)
        self.assertEqual(app.orders()[-1][1:3], ('Sell', 4))
        self.assertEqual(app.broker.net(), 0)
        self.assertTrue(engine.state.automatic.auto_paused)

    def test_sleep_again_during_recovery(self):
        app, engine = self.app, self.engine
        reacquire = self.journal.reacquire

        def sleep_after_reacquire(now):
            pause = reacquire(now)
            app.lease.seconds += 300
            return pause

        app.lease.seconds += 300
        with patch.object(self.journal, 'reacquire', sleep_after_reacquire):
            app.beat()
        self.assertTrue(engine.storage_failed)
        self.assertTrue(engine.lease_expired)
        app.beat()
        self.assertFalse(engine.storage_failed)
        self.assertFalse(engine.lease_expired)
        self.assertEqual(app.state().engine_state, 'WAITING_RECONCILIATION')
        self.assertEqual(app.broker.requests, 2)

    def test_forced_exit_after_fresh_query(self):
        app = self.app
        app.lease.seconds += 300
        app.beat()
        app.clock.value = rehearsal.minute_start(DAY, 290)
        app.tick(20150)
        app.trade()
        self.assertEqual(app.broker.requests, 2)
        app.query()
        self.assertTrue(self.engine.state.reconciled)
        # The refusal before the query consumed the first attempt. Keep the normal forced-exit retry interval.
        app.minute(DAY, 291, (20150, 20155, 20140, 20150))
        self.assertEqual(app.orders()[-1][1:3], ('Sell', 4))
        self.assertEqual(app.broker.requests, 3)
        self.assertTrue(self.engine.state.automatic.auto_paused)

    def test_append_detects_expiry_first(self):
        self.app.lease.seconds += 31
        with self.assertRaises(DomainError):
            self.engine._persist('late', self.engine.state)
        self.app.beat()
        self.assertFalse(self.engine.storage_failed)
        self.assertTrue(self.engine.state.stopped)

    def test_own_unpublished_outbox_is_restored_unknown(self):
        engine = self.engine
        prior = engine.state
        pending = replace(prior.orders[-1], status=OrderStatus.SUBMITTING)
        engine._persist('pending', replace(prior, orders=(*prior.orders[:-1], pending)))
        engine.state = prior
        self.app.lease.seconds += 31
        self.app.beat()
        self.assertIs(engine.state.orders[-1].status, OrderStatus.UNKNOWN)
        self.app.trade()
        self.app.beat()
        self.assertEqual(self.app.broker.requests, 2)

    def test_new_owner_fences_old_engine(self):
        self.app.lease.seconds += 31
        ledger = self.journal
        other = Ledger(ledger.path, ledger.scope, self.engine.ownership_clock())
        self.addCleanup(other.close)
        prior = other.replay_ends()
        self.app.beat()
        self.app.beat()
        self.assertTrue(self.engine.storage_failed)
        self.assertEqual(other.replay_ends(), prior)

    def test_disk_failure_stays_locked(self):
        generation = self.journal.fence.generation
        self.journal.fail_writes = True
        self.app.beat()
        self.journal.fail_writes = False
        self.app.lease.seconds += 31
        self.app.beat()
        self.assertTrue(self.engine.storage_failed)
        self.assertEqual(self.journal.fence.generation, generation)

    def test_power_conditions_and_release(self):
        engine = self.engine
        active = engine.state
        flat = replace(active, positions=(), orders=())
        idle = replace(flat, automatic=replace(flat.automatic, auto_paused=True))
        pending = replace(active.orders[-1], status=OrderStatus.UNKNOWN)
        target = SimpleNamespace(state=idle, clock=engine.clock, calendar=engine.calendar, catalog=engine.catalog)
        request = Mock(return_value=1)
        states = iter([replace(idle, positions=active.positions), idle, replace(idle, orders=(pending,)), idle, flat, None])

        def wait(seconds):
            self.assertLessEqual(seconds, 10)
            target.state = next(states)
            return target.state is None

        server._power_requests(SimpleNamespace(engine=target), SimpleNamespace(wait=wait), request)
        self.assertEqual(request.call_args_list, [call(0x80000001), call(0x80000000)] * 3)
        target.state = flat
        target.clock = SimpleNamespace(now=lambda: rehearsal.minute_start(DAY, 1))
        self.assertTrue(server._needs_power(target))
        target.clock = SimpleNamespace(now=lambda: rehearsal.taipei(DAY, 14))
        self.assertFalse(server._needs_power(target))


class HintTests(TestCase):
    def test_sleep_limits_visible(self):
        for text in ('手動睡眠', '闔上', '電池耗盡'):
            self.assertIn(text, ui_text('autostart.hint'))
