"""Controller through typed wire, scoped fake native reads, real SQLite, and real projection.

No broker account, network, credentials, market connection or execution-capable client.
The monotonic/market clocks are injected together so boundary cases need no sleeping.
"""

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Lock, RLock, Thread
from types import MethodType, SimpleNamespace as NS
from unittest import TestCase
from unittest.mock import patch

from quantlab.trading.adapters.storage.ledger import Ledger
from quantlab.trading.application.codec import dumps, loads
from quantlab.trading.application.concurrency import WriterLock
from quantlab.trading.application.context import ExecutionConfiguration
from quantlab.trading.application.contracts import UiAction, UiCommand
from quantlab.trading.application.daily_closes import _financial_fingerprint
from quantlab.trading.application.daily_retention import order_digest
from quantlab.trading.application.engine import TradingEngine
from quantlab.trading.application.ledger_correction_contracts import CorrectionForm
from quantlab.trading.domain.automatic_calendar import automatic_day_calendar
from quantlab.trading.domain.models import Environment, Market
from quantlab.trading.domain.validation import DomainError
from quantlab.trading.runtime import ledger_correction as controller
from quantlab.trading.runtime import ledger_correction_reader as reader
from quantlab.trading.runtime.bootstrap import RuntimeBundle
from quantlab.trading.runtime.manual_trading import ManualRuntime
from quantlab.trading.runtime.protocol import Operation, Request
from quantlab.trading.runtime.server import _dispatch, _share
from tests import test_trading_ledger_correction_state as fixtures
from tests.test_trading_ledger_correction_evidence import AT, SIM


class _Client:
    def __init__(self):
        self.calls, self.rows, self.trades, self.forbidden = [], [], [], []

    def update_status(self, *, account):
        self.calls.append(('orders', account))

    def list_trades(self):
        self.calls.append(('trades',))
        return tuple(self.trades)

    def trade_cache_health(self, *, account):
        return NS(state='Healthy', reasons=())

    def list_positions(self, *, account, unit):
        self.calls.append(('positions', account, unit))
        return tuple(self.rows)

    def __getattr__(self, name):
        self.forbidden.append(name)
        raise AssertionError('no execution or other native capability in this fixture')


class ControllerTests(TestCase):
    def setUp(self):
        self.tmp = self.enterContext(TemporaryDirectory())
        self.t = 0
        self.now = lambda: AT + timedelta(seconds=self.t)
        self.ns = lambda: 1_000_000_000 + int(self.t * 1e9)
        for module in (reader, controller):
            self.enterContext(patch.object(module, 'monotonic_ns', self.ns))
        engine = self.engine = fixtures.CorrectionStateTests().engine()
        spec = self.spec = engine.catalog.instruments[0]
        self.ref = engine.state.account_ref
        engine.lock, engine.clock, engine.ownership_clock = WriterLock(), NS(now=self.now), self.now
        engine.configuration = ExecutionConfiguration(SIM, '', self.ref, False, True)
        engine.manual_markets = {self.ref: Market.INDEX_FUTURE}
        engine.storage_failed, engine.snapshot_bytes, engine.explicit_cost_schedule = False, 0, True
        engine.journal = Ledger(Path(self.tmp).resolve() / 'fiction.sqlite', 'fiction', AT, lease_seconds=120)
        self.addCleanup(engine.journal.close)
        engine._persist = MethodType(TradingEngine._persist, engine)
        for i in range(1, engine.state.version + 1):
            engine.journal.append('fiction', dumps(replace(engine.state, version=i)), AT, expected_sequence=i - 1)
        self.before = engine.journal.replay()
        self.physical = ('F', 'fictional-firm', 'fictional-id')
        self.native = _Client()
        self.adapter = NS(
            environment=SIM,
            client=self.native,
            _account=lambda ref: self.physical,
            _account_identity=lambda a: a,
            clock=engine.clock,
            bindings={'X': NS(spec=spec, sdk_code='X')},
            share_unit='Share',
            event_log=[],
            orders={},
            connected=True,
            accounts={self.ref: self.physical},
            capabilities={self.ref: NS(odd_lot=False)},
        )
        self.owner = NS(
            lock=RLock(),
            clock=engine.clock,
            configuration=NS(environment=SIM),
            selected=(self.ref,),
            shared=NS(callback_errors=0),
            session=NS(connected=True),
            closed=False,
            query_ready=True,
            _view=NS(environment=SIM, phase='CONNECTED', generation='gen', revision=1),
            preferences=NS(check_selection=lambda selected: None),
            accounts=(NS(alias=self.ref, signed=True, market=spec.market),),
        )
        self.charges = []
        self.manual = NS(
            owner=self.owner,
            service=NS(engine=engine),
            adapter=self.adapter,
            error='reconciliation_required',
            refresh_lock=Lock(),
            port_lock=Lock(),
            reads=NS(queries=NS(reserve=lambda *, futures: self.charges.append(futures))),
        )
        self.bundle = NS(
            lock=RLock(),
            launch=NS(environment=SIM),
            engine=engine,
            manual_runtime=self.manual,
            sinopac_connection=self.owner,
            version_offset=42,
            closing=False,
            closed=False,
            resources_closed=False,
            control_failed=False,
        )
        self.manual.bundle = self.bundle
        self.manual._live_connected_stamp = MethodType(ManualRuntime._live_connected_stamp, self.manual)
        self.manual.stamp = self.manual._live_connected_stamp()
        engine.gateways = {self.ref: NS(adapter=self.adapter)}
        self.command = UiCommand(
            UiAction.SURVEY_LEDGER_CORRECTION,
            engine.state.version + 42,
            context_id='sinopac-simulation',
            context_epoch=5,
            environment=SIM,
            account_ref=self.ref,
            connection_generation='gen',
            connection_revision=1,
            correction=CorrectionForm(spec.instrument_id),
        )
        self.addCleanup(lambda: self.assertEqual(self.native.forbidden, []))

    def execute(self, command):
        return loads(dumps(RuntimeBundle.execute(self.bundle, loads(dumps(command)))))

    def preview(self):
        r = self.execute(self.command)
        self.assertTrue(r.accepted, (r.code, r.message))
        self.assertEqual(self.engine.journal.replay(), self.before)
        return r.correction

    def confirm_command(self, view):
        return replace(
            self.command,
            action=UiAction.CONFIRM_LEDGER_CORRECTION,
            correction=CorrectionForm(
                self.spec.instrument_id,
                view.token,
                tuple(row.lot_id for row in view.lots),
                None if view.claims else D(101),
                '' if view.claims else 'declared',
                True,
            ),
        )

    def raw(self, ref, *, price, quantity, submitted, external=False, filled=None):
        filled = quantity if filled is None else filled
        status = NS(
            id=ref,
            modified_price=None,
            status='Filled' if filled == quantity else 'Cancelled',
            deals=([NS(seq=ref + '.fill', quantity=filled, price=price or 101, datetime=submitted + timedelta(seconds=1))] if filled else []),
            order_datetime=submitted,
            order_quantity=quantity,
            deal_quantity=filled,
            cancel_quantity=quantity - filled,
        )
        raw = NS(
            id=ref,
            account=self.physical,
            action='Sell' if external else 'Buy',
            octype='Cover' if external else 'New',
            price_type='LMT' if price else 'MKT',
            price=price,
            quantity=quantity,
        )
        return NS(order=raw, status=status, contract=NS(code='X', security_type='FUT'))

    def test_declared_receipt_actual_reads_backup_one_event_and_no_replay(self):
        v = self.preview()
        self.assertEqual((v.ledger_quantity, v.broker_quantity, v.lots[0].quantity, v.claims, v.baseline_reason), (4, 0, 4, (), ''))
        self.assertEqual((v.confirm_after, v.expires_at), (AT + timedelta(seconds=10), AT + timedelta(seconds=30)))
        before_bytes = dumps(self.engine.state)
        self.t = 10
        c = self.confirm_command(v)
        out = self.execute(c)
        self.assertTrue(out.accepted, (out.code, out.message))
        path = Path(self.tmp) / 'backups' / out.reference
        self.assertTrue(path.is_file())
        with_backup = Ledger(path, 'standalone', self.now())
        try:
            self.assertEqual(with_backup.replay(), self.before)
            self.assertEqual(with_backup.replay()[-1].payload, before_bytes)
        finally:
            with_backup.close()
        self.assertEqual(self.charges, [True, True])
        self.assertEqual([c[0] for c in self.native.calls], ['orders', 'trades', 'positions'] * 2)
        self.assertEqual([row.kind for row in self.engine.journal.replay()[len(self.before) :]], ['owner_ledger_correction'])
        self.assertEqual(loads(self.engine.journal.replay()[-1].payload), self.engine.state)
        self.assertEqual(self.engine.state.positions[0].quantity, 0)
        self.assertTrue(self.engine.state.stopped and self.engine.state.automatic.auto_paused)
        self.assertEqual(self.engine.state.orders[-1].broker_ref, '')
        self.assertEqual(self.adapter.orders, {})
        self.assertFalse(self.execute(c).accepted)
        self.assertEqual(len(self.native.calls), 6)

    def test_observed_market_close_real_reference_published_only_after_persist(self):
        entry = self.engine.state.orders[0]
        self.native.trades.extend(
            [
                self.raw(entry.broker_ref, price=100, quantity=4, submitted=entry.plan.decision_at.replace(hour=9, minute=1)),
                self.raw('external-fixture', price=0, quantity=4, submitted=AT - timedelta(minutes=5), external=True),
            ]
        )
        v = self.preview()
        self.assertEqual([(c.broker_ref, c.average_price, c.limit_price) for c in v.claims], [('external-fixture', D(101), D(101))])
        self.t = 11
        self.assertEqual(self.adapter.orders, {})
        real_persist = self.engine._persist

        def persist(kind, state):
            self.assertEqual(self.adapter.orders, {})
            real_persist(kind, state)

        self.engine._persist = persist
        r = self.execute(self.confirm_command(v))
        self.assertTrue(r.accepted, (r.code, r.message))
        new = self.engine.state.orders[-1]
        self.assertEqual((new.broker_ref, self.adapter.orders[new.order_id].broker_order_ref), ('external-fixture', 'external-fixture'))

    def test_refused_token_version_early_late_unselected_and_unconfirmed_do_not_query(self):
        for kind in ('early', 'expired', 'token', 'epoch', 'version', 'account', 'confirmation', 'lot', 'revision', 'generation', 'mode'):
            with self.subTest(kind=kind):
                self.t = 0
                view = self.preview()
                c = self.confirm_command(view)
                self.t = {'early': 9.99, 'expired': 30.01}.get(kind, 11)
                if kind == 'token':
                    c = replace(c, correction=replace(c.correction, token='0' * 32))
                if kind == 'lot':
                    c = replace(c, correction=replace(c.correction, lot_ids=('not-selected',)))
                if kind == 'epoch':
                    c = replace(c, context_epoch=4)
                if kind == 'version':
                    c = replace(c, expected_version=100)
                if kind == 'account':
                    c = replace(c, account_ref='not-selected')
                if kind == 'confirmation':
                    c = replace(c, correction=replace(c.correction, confirmed=False))
                if kind == 'revision':
                    c = replace(c, connection_revision=2)
                if kind == 'generation':
                    c = replace(c, connection_generation='other')
                if kind == 'mode':
                    c = replace(c, environment=Environment.LIVE)
                calls = len(self.native.calls)
                self.assertFalse(self.execute(c).accepted)
                self.assertEqual(len(self.native.calls), calls)
                self.assertEqual(self.engine.journal.replay(), self.before)

    def test_simulation_writable_lease_owner_account_and_general_share(self):
        for action in (UiAction.SURVEY_LEDGER_CORRECTION, UiAction.CONFIRM_LEDGER_CORRECTION):
            self.assertEqual(_share(Request('request', SIM, self.ref, AT, Operation.COMMAND, replace(self.command, action=action))), 'command')
        for target, name, value in (
            (self.bundle.launch, 'environment', Environment.LOCAL),
            (self.bundle.launch, 'environment', Environment.LIVE),
            (self.owner.session, 'connected', False),
            (self.owner.accounts[0], 'signed', False),
            (self.engine, 'storage_failed', True),
            (self.owner.shared, 'callback_errors', 1),
            (self.bundle, 'control_failed', True),
            (self.engine, 'state', replace(self.engine.state, issues=('state_conflict',))),
            (self.engine, 'state', replace(self.engine.state, automatic=replace(self.engine.state.automatic, auto_paused=False))),
        ):
            with self.subTest(name=name, value=repr(value)[:40]), patch.object(target, name, value):
                self.assertFalse(self.execute(self.command).accepted)
        self.t = 121
        self.assertEqual(self.execute(self.command).code, 'ownership_conflict')
        self.assertEqual(self.native.calls, [])
        self.assertEqual(self.engine.journal.replay(), self.before)

    def add_selected_stock_primary(self, *, stock_prior=True):
        """Realistic global ledger: stock is primary, the selected correction is futures."""
        eng, stock, primary = self.engine, fixtures.CorrectionStateTests().engine(stock=True, seal=False), 'sim-stock-primary'
        spec = stock.catalog.instruments[0]
        lot = replace(stock.state.positions[0], lot_id='stock-lot', account_ref=primary, strategy_id='stock-strategy', quantity=1000, sellable_quantity=1000)
        entry = stock.state.orders[0]
        entry = replace(
            entry,
            order_id=lot.lot_id,
            key='stock-key',
            plan=replace(entry.plan, account_ref=primary, strategy_id=lot.strategy_id, quantity=1000),
            reservation=replace(entry.reservation, account_ref=primary, quantity=1000),
            filled=1000,
        )
        book = replace(stock.state.manual_books[0], book_id='stock-book', account_ref=primary)
        before = eng.state
        eng.configuration = ExecutionConfiguration(SIM, primary, self.ref, False, True)
        eng.catalog = replace(eng.catalog, instruments=(spec, self.spec))
        eng.manual_markets[primary] = Market.STOCK
        eng.gateways[primary] = NS(adapter=self.adapter)
        eng.quotes.update(stock.quotes)
        # The UI-selected account is never inferred from the global primary.
        whole = replace(
            before, account_ref=primary, orders=(entry, *before.orders), positions=(lot, *before.positions), manual_books=(book, *before.manual_books)
        )
        if stock_prior:
            # The independent previous stock DAY has different product hours.
            original = before.daily_account_closes[0]
            calendar = automatic_day_calendar(eng.calendar, (spec,))
            at = calendar.day_session(original.trade_date).closes_at
            valuation = NS(state=whole, catalog=eng.catalog, fees=eng.fees)
            digest, count = order_digest(valuation, primary, at)
            close = replace(
                original,
                account_ref=primary,
                as_of=at,
                captured_at=at + timedelta(seconds=10),
                net_pnl=D(321),
                ledger_fingerprint=_financial_fingerprint(valuation, primary),
                order_digest=digest,
                order_count=count,
                calendar_id=calendar.calendar_id,
                calendar_version=calendar.version,
            )
            whole = replace(whole, daily_account_closes=(*whole.daily_account_closes, close))
        eng._persist('fixture_primary_stock', whole)
        self.before = eng.journal.replay()
        self.command = replace(self.command, expected_version=eng.state.version + self.bundle.version_offset)
        self.owner.selected = (primary, self.ref)
        self.owner.accounts = (*self.owner.accounts, NS(alias=primary, signed=True, market=Market.STOCK))
        self.manual.stamp = self.manual._live_connected_stamp()
        stock_account = ('S', 'fictional-firm', 'fictional-stock')
        self.adapter.accounts[primary] = stock_account
        self.adapter._account = self.adapter.accounts.__getitem__
        self.adapter.bindings['STOCK'] = NS(spec=spec, sdk_code='STOCK')
        self.adapter.capabilities[primary] = NS(odd_lot=False)
        # The trade list contains both physical accounts. Foreign broker_ref is
        # identical to our target entry ref, but must never be adopted or remapped.
        self.native.trades.append(NS(order=NS(id=entry.broker_ref, account=stock_account), status=NS()))
        return primary, book, entry, lot

    def test_nonprimary_account_only_authenticated_target_changes_global_primary_is_preserved(self):
        primary, book, entry, lot = self.add_selected_stock_primary()
        original_wire = tuple(map(dumps, (book, entry, lot)))
        v = self.preview()
        self.assertEqual((v.lots[0].lot_id, v.ledger_quantity, v.broker_quantity), ('lot-A', 4, 0))
        self.t = 11
        r = self.execute(self.confirm_command(v))
        self.assertTrue(r.accepted, (r.code, r.message))
        after = self.engine.state
        self.assertEqual(after.account_ref, primary)
        self.assertEqual(tuple(map(dumps, (after.manual_books[0], after.orders[0], after.positions[0]))), original_wire)
        self.assertEqual((after.positions[1].quantity, after.orders[-1].plan.account_ref), (0, self.ref))
        self.assertEqual(len(self.engine.journal.replay()), len(self.before) + 1)
        self.assertTrue(all(len(call) == 1 or call[1] == self.physical for call in self.native.calls))

    def test_nonprimary_cannot_break_valid_unconsumed_seal_when_other_prior_is_missing(self):
        self.add_selected_stock_primary(stock_prior=False)
        view = self.preview()
        self.assertEqual(view.baseline_reason, 'account_daily_baseline_required')
        self.t = 11
        self.assertFalse(self.execute(self.confirm_command(view)).accepted)
        self.assertEqual(self.engine.journal.replay(), self.before)

    def test_nonprimary_access_cannot_borrow_other_market_lot_or_ambiguous_local_identity(self):
        primary, _, _, foreign = self.add_selected_stock_primary()
        for c in (replace(self.command, account_ref=primary), replace(self.command, correction=CorrectionForm(foreign.instrument_id))):
            with self.subTest(c=c):
                self.assertFalse(self.execute(c).accepted)
                self.assertFalse(self.native.calls)
        before = self.engine.state
        for dup in (
            replace(before, positions=(replace(foreign, lot_id='lot-A'), *before.positions)),
            replace(before, orders=(replace(before.orders[0], order_id='lot-A'), *before.orders)),
        ):
            with patch.object(self.engine, 'state', dup):
                self.assertFalse(self.execute(self.command).accepted)
                self.assertFalse(self.native.calls)
        self.assertEqual(self.engine.journal.replay(), self.before)

    def test_detached_valuation_holds_no_safety_locks_and_racing_facts_refuse_append(self):
        real = controller.propose_correction
        e = self.engine
        for change in ('quote', 'fees', 'calendar', 'configuration', 'owner', 'expired'):
            with self.subTest(change=change):
                self.t = 0
                view = self.preview()
                self.t = 11
                entered, release = Event(), Event()
                receipts = []

                def calculating(model, decision, proof):
                    self.assertFalse(any(hasattr(model, key) for key in ('journal', 'lock', 'adapter')))
                    self.assertFalse(hasattr(proof, 'client'))
                    self.assertIsInstance(model.gateways, tuple)
                    entered.set()
                    if not release.wait(3):
                        raise AssertionError('test failed to release detached valuation')
                    return real(model, decision, proof)

                original = (e.quotes[self.spec.instrument_id], e.fees, e.calendar, e.configuration, self.owner.query_ready)
                worker = Thread(target=lambda: receipts.append(self.execute(self.confirm_command(view))))
                with patch.object(controller, 'propose_correction', side_effect=calculating):
                    try:
                        worker.start()
                        self.assertTrue(entered.wait(2))
                        for lock in (self.bundle.lock, e.lock, self.owner.lock):
                            self.assertTrue(lock.acquire(blocking=False), 'slow valuation pinned safety lock')
                            lock.release()
                        with self.bundle.lock, e.lock, self.owner.lock:
                            if change == 'quote':
                                e.quotes[self.spec.instrument_id] = replace(original[0], last=D(105))
                            elif change == 'fees':
                                e.fees = replace(original[1])
                            elif change == 'calendar':
                                e.calendar = replace(original[2], version='changed')
                            elif change == 'configuration':
                                e.configuration = replace(original[3])
                            elif change == 'owner':
                                self.owner.query_ready = False
                            else:
                                self.t = 31
                    finally:
                        release.set()
                        worker.join(3)
                        e.quotes[self.spec.instrument_id], e.fees, e.calendar, e.configuration, self.owner.query_ready = original
                self.assertEqual(len(receipts), 1)
                self.assertFalse(receipts[0].accepted)
                self.assertEqual(e.journal.replay(), self.before)

    def test_survey_drops_busy_locks_and_never_pins_safety_behind_an_owner_or_lease(self):
        for guarded in (self.owner.lock, self.engine.lock, self.engine.journal._writing):
            with self.subTest(lock=repr(guarded)):
                entered, release, done = Event(), Event(), Event()
                out = []

                def blocking_owner():
                    with guarded:
                        entered.set()
                        release.wait(3)

                def correction():
                    try:
                        out.append(self.execute(self.command))
                    finally:
                        done.set()

                worker = Thread(target=blocking_owner)
                worker.start()
                submitter = Thread(target=correction)
                try:
                    self.assertTrue(entered.wait(1))
                    submitter.start()
                    self.assertTrue(done.wait(0.8), 'an ordinary correction waited behind a contended lock')
                    self.assertEqual(out[0].code, 'engine_busy')
                    locks = (self.bundle.lock,) if guarded is self.engine.lock else (self.bundle.lock, self.engine.lock)
                    for lock in locks:
                        self.assertTrue(lock.acquire(blocking=False), 'correction pinned a safety lock')
                        lock.release()
                    self.assertEqual(self.native.calls, [])
                finally:
                    release.set()
                    worker.join(2)
                    if submitter.ident is not None:
                        submitter.join(2)
        self.assertEqual(self.engine.journal.replay(), self.before)

    def test_authenticated_envelope_account_cannot_address_other_selected_account(self):
        self.bundle.account_refs = (self.ref, 'sim-B')
        req = Request('request', SIM, 'sim-B', datetime.now(timezone.utc) + timedelta(seconds=5), Operation.COMMAND, self.command)
        with self.assertRaisesRegex(DomainError, 'state_conflict'):
            _dispatch(self.bundle, loads(dumps(req)))
        for action in (UiAction.SUBMIT_MANUAL, UiAction.CANCEL_MANUAL, UiAction.AMEND_MANUAL, UiAction.AUTO_RESUME):
            with self.subTest(action=action):
                self.assertEqual(self.execute(replace(self.command, action=action)).code, 'validation_failed')
        self.assertEqual(self.native.calls, [])
        self.assertEqual(self.engine.journal.replay(), self.before)

    def test_backup_failure_lease_loss_changed_selection_or_evidence_never_append(self):
        backup = controller.back_up_before_correction
        for failure in ('failed', 'lease', 'selection', 'expired', 'evidence', 'callback', 'physical'):
            with self.subTest(failure=failure):
                self.t = 0
                v = self.preview()
                self.t = 10

                def after(*args, **options):
                    if failure == 'failed':
                        raise DomainError('journal_failed')
                    name = backup(*args, **options)
                    if failure == 'callback':
                        self.adapter.event_log.append(NS(local_order_id='unknown-order', sequence=99))
                    if failure == 'physical':
                        self.adapter._account = lambda ref: ('F', 'fictional-firm', 'different')

                    if failure == 'lease':
                        self.t = 121
                    if failure == 'expired':
                        self.t = 31
                    if failure == 'selection':
                        self.owner.selected = ()
                    return name

                with patch.object(controller, 'back_up_before_correction', side_effect=after) as invoked:
                    if failure == 'evidence':
                        self.native.rows = [NS(code='X', quantity=1, direction='Buy', price=100)]
                    self.assertFalse(self.execute(self.confirm_command(v)).accepted)
                    self.assertEqual(invoked.call_count, int(failure != 'evidence'))
                self.native.rows = []
                self.adapter.event_log.clear()
                self.adapter._account = lambda ref: self.physical
                self.owner.selected = (self.ref,)
                self.assertEqual(self.engine.journal.replay(), self.before)
                self.assertFalse(self.adapter.orders)
