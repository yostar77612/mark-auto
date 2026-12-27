"""Real Windows authenticated local pipes, two genuine timed offline SDK reads, and disposable SQLite.
No network, actual credentials, live broker, real order, or product mock. The fake SDK counts its own calls.
The fake venue may report old orders and positions, never a real financial account.
"""

from tempfile import TemporaryDirectory
import time, sqlite3
from uuid import uuid4
from datetime import timedelta, datetime, timezone
from dataclasses import replace
from decimal import Decimal as D
from types import SimpleNamespace as NS
from multiprocessing import Pipe
from multiprocessing.connection import answer_challenge, deliver_challenge
from unittest.mock import patch
import test_manual_runtime_integration as fixtures
from quantlab.trading.application.codec import loads, dumps
from quantlab.trading.domain.models import Environment, HoldingPolicy, PositionLot, OrderStatus, OrderPlan, Reservation, Side, Quote
from quantlab.trading.application.state import LocalOrder
from quantlab.trading.application.contracts import UiAction as A
from quantlab.trading.application.ledger_correction_contracts import CorrectionForm
from quantlab.trading.runtime.protocol import Request, Operation
from quantlab.trading.runtime.server import _Handlers, _BoundedAuthentication
from contextlib import closing


def pipe(c, cmd, outer_account=None, outer_env=None):
    key = b'synthetic-test-pipe-challenge-m13b'
    handlers = _Handlers(c.bundle, key)
    server, client = Pipe(duplex=True)
    try:
        handlers.start(server)
        auth = _BoundedAuthentication(client)
        answer_challenge(auth, key)
        deliver_challenge(auth, key)
        req = Request(
            uuid4().hex,
            outer_env or Environment.BROKER_SIMULATION,
            outer_account or c.alias,
            datetime.now(timezone.utc) + timedelta(seconds=10),
            Operation.COMMAND,
            cmd,
        )
        client.send_bytes(dumps(req).encode())
        assert client.poll(4), 'no authenticated reply'
        result = loads(client.recv_bytes().decode())
        assert result.request_id == req.request_id
        if result.receipt is None:
            assert (outer_account is not None or outer_env is not None) and result.code in (
                'state_conflict',
                'validation_failed',
                'environment_mismatch',
                'production_orders_disabled',
                'capability_missing',
            ), result
            return NS(accepted=False, code=result.code, message='authenticated transport refused')
        return result.receipt
    finally:
        client.close()
        handlers.join()
        server.close()
        assert not handlers.threads


def show(label, x):
    print(label, x.accepted, x.code, 'note=', ascii(getattr(x, 'message', '')), flush=True)
    return x


def run_flow(c, mode):
    c.setUp()
    c.ready()
    engine = c.bundle.engine
    j = engine.journal
    secondary = mode.startswith('nonprimary')
    if secondary:
        from quantlab.trading.application.contracts import UiCommand
        from quantlab.trading.application.manual_contracts import ManualBookForm
        from quantlab.trading.application.manual_book import ManualReceivable, ManualAcquisition

        snap = c.request(Operation.SNAPSHOT, account=c.stock_alias).state
        sc = snap.manual.scope
        form = ManualBookForm(sc, D(60000), True)
        cmd = UiCommand(
            A.ENABLE_MANUAL_BOOK,
            snap.version,
            environment=sc.environment,
            account_ref=sc.account_ref,
            context_id=sc.context_id,
            context_epoch=sc.context_epoch,
            connection_generation=sc.connection_generation,
            connection_revision=sc.connection_revision,
            manual_book=form,
        )
        opened = c.request(Operation.COMMAND, cmd, account=c.stock_alias).receipt
        assert opened.accepted, opened
        assert engine.state.account_ref == c.stock_alias != c.alias, (engine.state.account_ref, c.stock_alias, c.alias)
    now = c.clock.now()
    spec = c.spec
    qty = 4
    entry_px = D(25000)
    beforeday = engine.calendar.days[engine.calendar.index(engine.state.trading_day) - 1]
    ts = engine.calendar.day_session(beforeday).opens_at + timedelta(minutes=2)
    manual = mode.startswith('manual_')
    if manual:
        beforeday = engine.state.trading_day
        ts = now - timedelta(minutes=3)
        book = engine.state.manual_books[0]
        assert book.opening_day == beforeday and not engine.state.strategies and not engine.state.account_risk_limits
    policy = HoldingPolicy()
    plan = OrderPlan(
        'review-enter',
        c.alias,
        Environment.BROKER_SIMULATION,
        spec.instrument_id,
        book.book_id if manual else 'review-strategy',
        4,
        Side.BUY,
        qty,
        spec.unit,
        entry_px,
        D(24850),
        False,
        ts,
        ts + timedelta(seconds=20),
        engine.state.version,
    )
    entry = LocalOrder(
        'review-entry',
        'fake-old-entry',
        'review-hash',
        plan,
        policy,
        Reservation('review-entry', c.alias, spec.instrument_id, spec.underlying, D(0), D(80000), qty, OrderStatus.FILLED),
        OrderStatus.FILLED,
        broker_ref='retired-fake-ref',
        filled=qty,
        average_price=entry_px,
    )
    lot = PositionLot(entry.order_id, c.alias, spec.instrument_id, plan.strategy_id, plan.strategy_version, policy, qty, entry_px, beforeday, qty)
    engine._persist(
        'fixture_economic_entry', replace(engine.state, orders=(entry,), positions=(lot,), stopped=True, reconciled=False, daily_baseline_required=True)
    )
    if secondary:
        marker = next(x for x in engine.catalog.instruments if x.instrument_id != c.spec.instrument_id)
        stockplan = replace(
            plan,
            plan_id='other-enter',
            account_ref=c.stock_alias,
            instrument_id=marker.instrument_id,
            unit=marker.unit,
            quantity=1000,
            limit_price=D(20),
            stop_price=D(18),
            strategy_id='distinct-owner',
        )
        stockorder = replace(
            entry,
            order_id='foreign-history',
            key='stock-history',
            plan=stockplan,
            broker_ref='outside-sell',
            average_price=D(20),
            filled=1000,
            released_quantity=1000,
            reservation=replace(
                entry.reservation, reservation_id='foreign-reservation', account_ref=c.stock_alias, instrument_id=marker.instrument_id, quantity=0, risk=D(0)
            ),
        )
        otherlot = replace(
            lot,
            lot_id=stockorder.order_id,
            account_ref=c.stock_alias,
            instrument_id=marker.instrument_id,
            strategy_id=stockplan.strategy_id,
            quantity=0,
            sellable_quantity=0,
            entry_price=D(20),
            realized_pnl=D('51'),
        )
        stockreceipt = ManualReceivable(c.stock_alias, 'settles-later', D('216'), engine.calendar.advance(engine.state.trading_day, 2))
        acquisition = ManualAcquisition(otherlot.lot_id, 'retained-source', 1000, engine.calendar.advance(engine.state.trading_day, 2))
        engine._persist(
            'fixture_independent_stock_history',
            replace(
                engine.state,
                orders=(*engine.state.orders, stockorder),
                positions=(*engine.state.positions, otherlot),
                manual_receivables=(stockreceipt,),
                manual_acquisitions=(acquisition,),
            ),
        )

        def alien(s):
            return dumps(
                (
                    s.account_ref,
                    tuple(o for o in s.orders if o.plan.account_ref == c.stock_alias),
                    tuple(x for x in s.positions if x.account_ref == c.stock_alias),
                    tuple(x for x in s.manual_books if x.account_ref == c.stock_alias),
                    s.manual_receivables,
                    s.manual_acquisitions,
                )
            )

        stable = alien(engine.state)
    # Original seed is an owned terminal fake futures lot; no venue mutation was made to create it.
    c.clock.value += timedelta(seconds=20)
    now = c.clock.now()
    engine.quotes[spec.instrument_id] = Quote(spec.instrument_id, D(24999), D(25001), entry_px, now, now, engine.state.trading_day)
    multi = mode.startswith('multi_')
    if multi:
        h1 = replace(entry, plan=replace(entry.plan, quantity=2), filled=2, reservation=replace(entry.reservation, quantity=2))
        h2 = replace(
            h1,
            order_id='review-entry-two',
            key='review-second',
            broker_ref='fixture-second-ref',
            plan=replace(h1.plan, plan_id='review-two', strategy_id='different-owner'),
            reservation=replace(h1.reservation, reservation_id='review-entry-two'),
        )
        l1 = replace(lot, quantity=2, sellable_quantity=2)
        l2 = replace(l1, lot_id=h2.order_id, strategy_id=h2.plan.strategy_id)
        engine._persist('fixture_two_different_lots', replace(engine.state, orders=(h1, h2), positions=(l1, l2)))
    if mode == 'unknown_local':
        engine._persist('fixture_unknown_local', replace(engine.state, orders=(replace(entry, status=OrderStatus.UNKNOWN),)))
    observed = mode in ('observed', 'observed_cancel', 'mapfailure', 'reboot', 'multi_span', 'nonprimary_observed')
    net = NS(value=2 if mode in ('partial', 'observed_cancel', 'multi_partial') else -2 if mode == 'reverse' else 6 if mode == 'larger' else 0)
    if observed:
        account = c.native.account

        def report(ref, side, quantity, filled, submitted, px, fill_px):
            order = NS(
                id=ref,
                account=account,
                action=side,
                quantity=quantity,
                order_type='ROD',
                octype='New' if side == 'Buy' else 'Cover',
                price_type='LMT' if side == 'Buy' or not filled else 'MKT',
                price=float(px),
            )
            deals = [NS(seq='real-deal-' + ref, quantity=filled, price=float(fill_px), datetime=submitted + timedelta(seconds=1))] if filled else []
            status = NS(
                id=ref,
                modified_price=None,
                status='Filled' if quantity == filled else 'Cancelled',
                deal_quantity=filled,
                order_quantity=quantity,
                cancel_quantity=quantity - filled,
                deals=deals,
                order_datetime=submitted,
            )
            return NS(status=status, order=order, contract=NS(code='TMFL6', security_type='FUT'))

        c.native.trades = [
            report(entry.broker_ref, 'Buy', 4, 4, ts, 25000, 25000),
            report('outside-sell', 'Sell', 4 - net.value, 4 - net.value, now - timedelta(seconds=6), 0, 24999),
        ]
        if secondary:
            unrelated = report('outside-sell', 'Sell', 1, 1, now - timedelta(seconds=9), 0, 21)
            unrelated.order.account = c.native.stock_account
            unrelated.contract = NS(code='0050', security_type='STK')
            c.native.trades.append(unrelated)
        if mode == 'multi_span':
            c.native.trades = [
                report(h1.broker_ref, 'Buy', 2, 2, ts, 25000, 25000),
                report(h2.broker_ref, 'Buy', 2, 2, ts + timedelta(seconds=7), 25000, 25000),
                c.native.trades[-1],
            ]
        if mode == 'observed_cancel':
            c.native.trades.append(report('outside-cancel', 'Sell', 1, 0, now - timedelta(seconds=4), 25002, 0))

    def positions(account=None, unit=None, timeout=30000, cb=None):
        c.native._record('list_positions', account=account, unit=unit, timeout=timeout)
        if mode == 'unknown_contract':
            return [NS(code='not-in-resources', direction='Buy', quantity=1, price=float(entry_px))]
        return [NS(code='TMFL6', direction='Buy' if net.value > 0 else 'Sell', quantity=abs(net.value), price=float(entry_px))] if net.value else []

    c.native.list_positions = positions
    seen = lambda: [row[0] for row in c.native._seen]
    cut = engine.state.version
    old = j.replay()[-1].digest
    start = len(seen())
    survey_cmd = c.command(A.SURVEY_LEDGER_CORRECTION, correction=CorrectionForm(spec.instrument_id))
    if mode in ('envelope_inner_account', 'envelope_inner_env'):
        inner = (
            replace(survey_cmd, account_ref='wrong-synthetic-ref') if mode == 'envelope_inner_account' else replace(survey_cmd, environment=Environment.LOCAL)
        )
        response = show('mismatched command', pipe(c, inner, outer_account=c.alias, outer_env=Environment.BROKER_SIMULATION))
        assert not response.accepted and j.replay()[-1].digest == old and not seen()[start:]
        return
    if mode in ('envelope_account', 'envelope_environment'):
        view = show(
            'tampered envelope',
            pipe(
                c,
                survey_cmd,
                outer_account='different-synthetic-account' if mode == 'envelope_account' else None,
                outer_env=Environment.LOCAL if mode == 'envelope_environment' else None,
            ),
        )
        assert not view.accepted and j.replay()[-1].digest == old and seen()[start:] == [], (view, seen()[start:])
        print('tampered authenticated envelope refused before native read/write')
        return
    view = show('survey', pipe(c, survey_cmd))
    if mode in ('multi_partial', 'multi_span', 'larger', 'reverse', 'unknown_contract', 'unknown_local'):
        assert (
            not view.accepted
            and view.code == 'reconciliation_required'
            and j.replay()[-1].digest == old
            and not any(row.kind == 'owner_ledger_correction' for row in j.replay())
        )
        assert not [n for n in seen()[start:] if n in ('place_order', 'cancel_order', 'update_order')]
        print('negative survey unchanged', mode, view.code)
        return
    assert view.accepted, view
    v = view.correction
    assert v.ledger_quantity == 4 and v.broker_quantity == net.value and bool(v.claims) == observed and len(v.lots) == (2 if multi else 1)
    assert j.replay()[-1].digest == old
    cap = engine.risk().policy.total_budget * engine.state.settings.daily_loss_fraction
    px = D(24999)
    if mode == 'manual_loss':
        px = entry_px - ((cap / (qty * spec.multiplier)).to_integral_value() + 12)
    if mode == 'manual_normal':
        px = entry_px
    form = CorrectionForm(spec.instrument_id, v.token, tuple(row.lot_id for row in v.lots), None if observed else px, '' if observed else 'declared', True)
    if mode in ('no_owner', 'expired', 'quick'):
        if mode == 'no_owner':
            form = replace(form, confirmed=False)
        if mode == 'expired':
            c.clock.value += timedelta(seconds=33)
        res = show('early', pipe(c, c.command(A.CONFIRM_LEDGER_CORRECTION, correction=form)))
        assert not res.accepted and res.code == ('validation_failed' if mode == 'no_owner' else 'reconciliation_required') and j.replay()[-1].digest == old
        print('zero writes on actual early confirm; reader activity', seen()[start:])
        return
    time.sleep(10.08)
    c.clock.value += timedelta(seconds=11)
    if mode == 'stale':
        engine._persist('fixture_ledger_owner_transfer', replace(engine.state, positions=(replace(lot, strategy_version=777),)))
        expected = j.replay()[-1].digest
    elif mode == 'changed':
        net.value = 1
        expected = old
    elif mode == 'backup_error':
        backups = j.path.parent / 'backups'
        assert not backups.exists()
        backups.write_bytes(b'synthetic IO failure')
        expected = old
    else:
        expected = None
    cmd = c.command(A.CONFIRM_LEDGER_CORRECTION, correction=form)
    if mode == 'mapfailure':

        class Unpublished(dict):
            def update(self, *_, **__):
                raise RuntimeError('synthetic broker-map publication failure')

        c.bundle.manual_runtime.adapter.orders = Unpublished(c.bundle.manual_runtime.adapter.orders)
    res = show('confirm', pipe(c, cmd))
    mut = [n for n in seen()[start:] if n in ('place_order', 'cancel_order', 'update_order')]
    assert not mut
    recs = j.replay()
    changes = [r for r in recs if r.kind == 'owner_ledger_correction']
    if expected:
        assert (
            not res.accepted
            and res.code == ('journal_failed' if mode == 'backup_error' else 'reconciliation_required')
            and j.replay()[-1].digest == expected
            and not changes
            and engine.state.positions[0].quantity == 4
        )
    else:
        assert res.accepted, res
        if multi:
            assert all(x.quantity == 0 for x in engine.state.positions) and {row.plan.exit_lot_id for row in engine.state.orders if row.plan.reduce_only} == {
                l1.lot_id,
                l2.lot_id,
            }
        assert len(recs) == cut + 1 and len(changes) == 1 and changes[0].previous_hash == old
        assert engine.state.stopped and engine.state.automatic.auto_paused and engine.state.positions[0].quantity == net.value
        if mode == 'partial':
            curr = next(x for x in engine.state.orders if x.order_id == lot.lot_id)
            assert curr.reservation.quantity == 2 and curr.released_quantity == 2 and curr.plan.stop_price == entry.plan.stop_price
            assert (
                curr.reservation.risk
                == engine.fees.loss_at_stop(spec, lot.entry_price, entry.plan.stop_price, 2, lot.direction, mxf_fee_per_contract=engine.mxf_fee_per_contract)
                > 0
            )
        new = [row for row in engine.state.orders if row.key.startswith('owner-correction:')]
        assert len(new) == (len(v.claims) if observed else len(v.lots)) and sum(row.filled for row in new) == 4 - net.value
        assert all(row.key.startswith('owner-correction:observed:' if observed else 'owner-correction:declared:') for row in new)
        assert {row.broker_ref for row in new} == ({'outside-sell', 'outside-cancel'} if mode == 'observed_cancel' else {'outside-sell'} if observed else {''})
        if observed:
            if mode == 'mapfailure':
                assert res.message and all(r.order_id not in c.bundle.manual_runtime.adapter.orders for r in new)
            else:
                assert all(c.bundle.manual_runtime.adapter.orders[r.order_id].broker_order_ref == r.broker_ref for r in new)
            assert all(r.plan.limit_price == D(24999) and r.average_price == D(24999) for r in new if r.filled)

        if manual:
            state = engine.state
            afterbook = next(b for b in state.manual_books if b.book_id == book.book_id)
            exitorder = new[-1]
            truepnl = (px - entry_px) * qty * spec.multiplier - exitorder.costs
            assert state.positions[0].realized_pnl == truepnl and (-truepnl >= cap) == (mode == 'manual_loss')
            assert (state.trading_day in state.daily_locks) == (mode == 'manual_loss') and ('risk_rejected' in afterbook.reasons) == (mode == 'manual_loss')
            if mode == 'manual_loss':
                assert afterbook.halted
            assert state.daily_baseline_required and not state.account_daily_locks
            print(
                'manual-only independent account budget',
                cap,
                'actual realized',
                truepnl,
                'global locks',
                state.daily_locks,
                'book',
                afterbook.halted,
                afterbook.reasons,
                flush=True,
            )
        backup = j.path.parent / 'backups' / res.reference
        assert backup.is_file()
        with closing(sqlite3.connect(backup.as_uri() + '?immutable=1&mode=ro', uri=True)) as db:
            assert db.execute('select seq,digest from events order by seq desc limit 1').fetchone() == (cut, old) and db.execute(
                'pragma integrity_check'
            ).fetchall() == [('ok',)]
        before = j.replay()[-1].digest
        dup = show('repeat', pipe(c, c.command(A.CONFIRM_LEDGER_CORRECTION, correction=form)))
        assert not dup.accepted and dup.code == 'reconciliation_required' and j.replay()[-1].digest == before
    counts = {n: seen()[start:].count(n) for n in ('update_status', 'list_trades', 'list_positions', 'place_order', 'cancel_order', 'update_order')}
    assert counts['place_order'] == counts['cancel_order'] == counts['update_order'] == 0
    if mode not in ('stale',):
        assert counts['list_positions'] == 2, counts
    if secondary:
        assert alien(engine.state) == stable and engine.state.account_ref == c.stock_alias
        account_reads = [r[2].get('account') for r in c.native._seen[start:] if r[0] in ('update_status', 'list_positions') and 'account' in r[2]]
        assert account_reads and all(a is c.native.account for a in account_reads), (
            len(account_reads),
            [getattr(x, 'account_type', None) for x in account_reads],
        )
        print(
            'selected futures; actual primary stock preserved, including colliding foreign ref and receivable/acquisition; only selected-account native reads',
            len(account_reads),
            flush=True,
        )
    if mode in ('reboot', 'mapfailure'):
        # Two clean logical Windows bundle restarts on the same private database and independent fake venue.
        # Restore mappings only via the unchanged production bootstrap, never assigning them in this witness.
        tot = len(c.native.trades)
        safe_counts = lambda: tuple(seen().count(n) for n in ('place_order', 'cancel_order', 'update_order'))
        for offset in (timedelta(minutes=1), timedelta(days=3)):
            oldb = c.bundle
            ld = oldb.launch
            oldb.close()
            c.clock.value += offset
            b = c.bundle = fixtures.build_runtime(ld, sinopac_clock=c.clock)
            c.addCleanup(b.close)
            owner = b.sinopac_connection
            module = NS(__version__='1.7.9', Unit=fixtures.Unit, Order=lambda **x: NS(**x))
            owner.shared = fixtures.SharedSDKSession(fixtures.ShioajiSDKFacade(c.native, module, environment=Environment.BROKER_SIMULATION))
            owner.shared.login(api_key='offline-fixture', secret_key='offline-fixture')
            owner.accounts = fixtures.discover_accounts(c.native._accounts, Environment.BROKER_SIMULATION, alias_key=owner.preferences.alias_key)
            owner.selected = tuple(r.alias for r in owner.accounts)
            owner.preferences.save_accounts(owner.accounts, Environment.BROKER_SIMULATION)
            owner.session = NS(
                connected=True,
                disconnect=lambda: None,
                drain_tick_losses=lambda: (),
                drain_ticks=lambda limit: (),
                usage=lambda: None,
                quote_details=lambda _: {},
            )
            owner.query_ready = True
            owner.publish(environment=Environment.BROKER_SIMULATION, generation='review-new-login-' + uuid4().hex[:5], phase='CONNECTED')
            at = c.clock.now()
            owner.resource_factory = lambda *_, at=at: replace(
                c.resources,
                capabilities=tuple(replace(x, checked_at=at, expires_at=at + timedelta(minutes=5)) for x in c.resources.capabilities),
                limits=tuple(replace(x, observed_at=at) for x in c.resources.limits),
            )
            sc = safe_counts()
            b.poll_ports()
            b.poll_ports()
            eng = b.engine
            assert eng is not None, (b.manual_runtime.error, eng)
            read = eng.journal.replay()
            assert sum(x.kind == 'owner_ledger_correction' for x in read) == 1
            mapped = {row.order_id: row.broker_ref for row in eng.state.orders if row.key.startswith('owner-correction:')}
            assert len(mapped) == len(new) and all(b.manual_runtime.adapter.orders[k].broker_order_ref == v for k, v in mapped.items()), mapped
            assert eng.state.positions[0].quantity == 0 and not b.manual_runtime.error, (b.manual_runtime.error, eng.state.issues)
            assert safe_counts() == sc and len(c.native.trades) == tot
            print('real reboot', at, 'restored', mapped, 'normal observations', b.manual_runtime.error, 'ledger', eng.state.version, flush=True)


def exercise(case, mode):
    # The original fixtures explicitly allocate a data dir under cwd. Rebind the fixture's TEMP choice,
    # not the global current directory or any product API setting; this is safe for concurrent test workers.
    owned = fixtures.ManualAggregateRuntimeTests() if mode.startswith('nonprimary') else fixtures.ManualRuntimeIntegrationTests()
    temp = TemporaryDirectory()
    case.addCleanup(temp.cleanup)

    def isolated_temporary_directory(*args, **kwargs):
        return TemporaryDirectory(*args, **{**kwargs, 'dir': temp.name})

    with patch.object(fixtures, 'TemporaryDirectory', isolated_temporary_directory):
        try:
            run_flow(owned, mode)
        finally:
            owned.doCleanups()
