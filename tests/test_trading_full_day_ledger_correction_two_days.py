"""Actual offline runtime and owner commands, including preparation and two daily seals. No API calls leave fake broker."""

import time, unittest
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal as D
from types import SimpleNamespace as NS
from quantlab.trading.application.contracts import UiAction as A
from quantlab.trading.application.ledger_correction_contracts import CorrectionForm
from quantlab.trading.application.preparation_contracts import PreparationConfirm
from quantlab.trading.domain.models import HoldingPolicy, PositionLot, OrderStatus, OrderPlan, Reservation, Side, Quote
from quantlab.trading.domain.live_bars import LiveBar
from quantlab.trading.application.daily_closes import observe_daily_closes, daily_close_evidence, _changed, _account_calendar
from quantlab.trading.application.state import LocalOrder
import full_day_rehearsal as rh
from ledger_correction_rehearsal_support import pipe


class DailyVenue(rh.Rehearsal):
    def query(self):
        owner = self.bundle.sinopac_connection
        if not getattr(owner, '_review_daily_resources', False):
            owner._review_daily_resources = True
            original = owner.resource_factory

            def resources(session, ref):
                facts = original(session, ref)
                stamp = self.clock.now()
                day = stamp.astimezone(rh.TAIPEI).date()
                # The offline venue supplies genuinely new daily facts; no app permission/conflict fields are assigned.
                i = (day - rh.YESTERDAY).days
                limit = rh.ContractPriceLimits(self.spec.instrument_id, D(18000 + i), D(22000 + i), stamp)
                return replace(
                    facts,
                    limits=(limit,),
                    capabilities=tuple(replace(cap, checked_at=stamp, expires_at=stamp + timedelta(hours=8)) for cap in facts.capabilities),
                )

            owner.resource_factory = resources
        super().query()


class PublicTwoDayTests(unittest.TestCase):
    def test_seal_prepare_resume_close_and_prepare_again(self):
        case = self
        today = rh.TODAY
        before = rh.YESTERDAY
        a = DailyVenue(case, root=rh.temporary_root(case), now=rh.taipei(before, 10), notices=False)
        a.start()
        a.tick(20000)
        a.query()
        a.enable_book()
        a.diagnostic()
        a.deploy_ds18()
        e = a.engine
        spec = a.spec
        inst = spec.instrument_id
        acct = a.alias
        qty = 4
        entry_px = D(20000)
        policy = HoldingPolicy()
        ts = rh.taipei(before, 10, 10)
        a.clock.value = ts
        plan = OrderPlan(
            'review-origin',
            acct,
            rh.SIM,
            inst,
            'review-held-stocklike',
            1,
            Side.BUY,
            qty,
            spec.unit,
            entry_px,
            D(19800),
            False,
            ts,
            ts + timedelta(seconds=10),
            e.state.version,
        )
        ent = LocalOrder(
            'review-entry',
            'seeded-real-price',
            'seeded',
            plan,
            policy,
            Reservation('review-entry', acct, inst, spec.underlying, D(0), D(99999), qty, OrderStatus.FILLED),
            OrderStatus.FILLED,
            broker_ref='old-entry-208',
            filled=qty,
            average_price=entry_px,
        )
        lot = PositionLot(ent.order_id, acct, inst, plan.strategy_id, 1, policy, qty, entry_px, before, qty)
        # Authentic economic preimage plus persistent fake venue net, before sealing. Synthetic seed has no broker money.
        orig = NS(
            contract=a.broker.item,
            order=NS(id=ent.broker_ref, account=a.broker.account, action='Buy', quantity=qty, price=20000, price_type='LMT', octype='New'),
            status=NS(
                id=ent.broker_ref,
                status='Filled',
                deals=[NS(seq='b8-entry', quantity=qty, price=20000, datetime=ts + timedelta(seconds=1))],
                deal_quantity=qty,
                order_quantity=qty,
                cancel_quantity=0,
                modified_price=None,
                order_datetime=ts,
            ),
        )
        a.broker.trades.append(orig)
        e._persist('fixture_prior_entry', replace(e.state, positions=(*e.state.positions, lot), orders=(*e.state.orders, ent), stopped=True))
        # Call the normal manual runtime restore on boot so its ownership mapping is not faked.
        a.restart(rh.taipei(before, 10, 11))
        e = a.engine
        a.query()

        def seal(day):
            cal = _account_calendar(e, acct)
            sess = cal.day_session(day)
            a.clock.value = sess.closes_at
            a.tick(20000)
            a.query()
            e.quotes[inst] = Quote(inst, D(19999), D(20001), D(20000), sess.closes_at, sess.closes_at, day, source='SHIOAJI')
            bar = LiveBar(inst, sess.opens_at, sess.closes_at, day, 'DAY', D(20000), D(20000), D(20000), D(20000), 30, final=True)
            observe_daily_closes(e, (bar,))
            close = next((x for x in e.state.daily_account_closes if x.trade_date == day), None)
            assert close is not None and not close.invalidated and not _changed(e, close), (
                day,
                e.state.issues,
                e.manual_observations,
                e.state.daily_closing_quotes,
            )
            print('genuine close', day, close.net_pnl, close.consumed_on, flush=True)
            return close

        prior = seal(before)
        assert prior.consumed_on is None
        # Old order no longer listed, broker is actually flat (case B). No new venue mutation; only test-double source rolls.
        retired = {id(row) for row in a.broker.trades}
        a.broker.elsewhere = -a.broker.net()
        basic = a.broker.list_trades
        a.broker.list_trades = lambda: [row for row in basic() if id(row) not in retired]
        a.clock.value = rh.taipei(today, 9, 30)
        a.tick(20000)
        a.query()
        a.trade()
        a.query()
        e = a.engine
        assert (e.state.trading_day, a.broker.net()) == (today, 0)
        assert daily_close_evidence(e, today).account_previous_close == ((acct, prior.net_pnl),)
        assert next(x for x in e.state.daily_account_closes if x.trade_date == before).consumed_on is None

        def action(action, **fields):
            result = pipe(a, a.command(action, **fields))
            print(action.value, result.accepted, result.code, result.message, flush=True)
            return result

        def counters():
            return tuple(sum(z[0] == n for z in a.broker._seen) for n in ('place_order', 'cancel_order', 'update_order'))

        was = counters()
        cut = e.state.version
        v = action(A.SURVEY_LEDGER_CORRECTION, correction=CorrectionForm(inst))
        assert v.accepted, v
        time.sleep(10.08)
        a.clock.value += timedelta(seconds=11)
        r = action(A.CONFIRM_LEDGER_CORRECTION, correction=CorrectionForm(inst, v.correction.token, (lot.lot_id,), entry_px, 'estimated', True))
        assert r.accepted, r
        assert (
            counters() == was
            and len(e.journal.replay()) == cut + 1
            and e.state.positions[-1].quantity == 0
            and e.state.stopped
            and e.state.automatic.auto_paused
        )
        assert (
            next(x for x in e.state.daily_account_closes if x.trade_date == before).consumed_on,
            e.state.automatic_daily_evidence.account_previous_close,
        ) == (today, ((acct, prior.net_pnl),))
        assert not e.state.account_daily_locks and 'daily_close_unverified' not in e.state.issues

        def prepare_confirm():
            a.query()
            view = action(A.PREPARE_AUTOMATIC)
            assert view.accepted
            p = view.preparation
            print('prepare issues:', [(i.key, i.code, i.state) for i in p.items if i.state != 'PASS'], e.state.issues, flush=True)
            if not p.ready and {(i.key, i.code) for i in p.items if i.state != 'PASS'} == {('permission', 'preflight_permission')}:
                print('ordinary diagnostic required after synthetic fresh login; fake check separate from correction', flush=True)
                a.morning()
                a.diagnostic()
                p = action(A.PREPARE_AUTOMATIC).preparation
            assert p.ready, [(i.key, i.code, i.state) for i in p.items if i.state != 'PASS']
            result = action(A.CONFIRM_AUTOMATIC, preparation=PreparationConfirm(p.token, True))
            assert result.accepted, result
            assert not e.state.automatic.auto_paused and 'daily_close_unverified' not in e.state.issues

        # Correction intentionally used the stale quote; only now, at the
        # existing 09:30:11, emit the known traded price and registered book.
        a.native_market_tick(20000)
        prepare_confirm()
        actual = seal(today)
        assert actual.consumed_on is None and not actual.invalidated
        nextday = e.calendar.advance(today, 1)
        a.clock.value = rh.taipei(nextday, 9, 30)
        a.tick(20000)
        a.query()
        a.trade()
        a.query()
        assert daily_close_evidence(e, nextday).account_previous_close == ((acct, actual.net_pnl),)
        prepare_confirm()
        print(
            'B8 COMPLETE',
            before,
            today,
            nextday,
            'native baseline',
            was,
            'now',
            counters(),
            'correction count',
            sum(x.kind == 'owner_ledger_correction' for x in e.journal.replay()),
        )
