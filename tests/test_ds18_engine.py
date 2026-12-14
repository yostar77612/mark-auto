"""M9-B engine tests: DS18 strategy record, research, 1m intraday execution, risk isolation, safety, roll, codec."""

from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import unittest

import test_research_model_strategies as m8a
from quantlab.trading.application import automatic, daily_execution
from quantlab.trading.application.account_risk import observe_account_limits
from quantlab.trading.application.automatic_state import AutomaticState, IntradayModelDecision
from quantlab.trading.application.codec import dumps, loads
from quantlab.trading.application.context import Catalog
from quantlab.trading.application.manual_book import manual_daily_pnl
from quantlab.trading.application.reconciliation_views import differences
from quantlab.trading.application.research import ResearchResult
from quantlab.trading.application.research_model_execution import (
    RESEARCH_MODEL_EVIDENCE,
    evaluate_intraday_research_model,
    observe_models,
    observe_research_model_limits,
)
from quantlab.trading.application.views import snapshot as build_snapshot
from quantlab.trading.application.workflows import run_research
from quantlab.trading.domain.intraday_models import (
    DEFAULT_RISK_FRACTION as DS18_RISK,
    IntradayBar,
    IntradaySession,
    ds18_contracts_for,
    ds18_stop_price,
    run_ds18,
)
from quantlab.trading.domain.live_bars import LiveBar
from quantlab.trading.domain.models import AccountSnapshot, Environment, HoldingKind, Market, OrderPlan, Side
from quantlab.trading.domain.research_strategies import NORMAL_MINUTES, TAIPEI
from quantlab.trading.domain.strategy import StrategyParameters
from quantlab.trading.domain.validation import DomainError
from quantlab.trading.ports.contracts import RemoteSnapshot

D = Decimal
UTC = timezone.utc
SIM = Environment.BROKER_SIMULATION


def _ds18_form(
    fx: m8a._ModelFixture,
    *,
    name: str = 'DS18 微台當沖',
    holding_kind: HoldingKind = HoldingKind.INTRADAY,
    min_days: int = 0,
    max_days: int = 0,
    allocation: Decimal = D('1000000'),
    risk_fraction: Decimal = D('0.02'),
    instrument_id: str | None = None,
    environment: Environment = SIM,
    account_ref: str = 'future-alias',
    market: Market = Market.INDEX_FUTURE,
):
    return fx.make_form(
        name=name,
        market=market,
        holding_kind=holding_kind,
        min_days=min_days,
        max_days=max_days,
        allocation=allocation,
        risk_fraction=risk_fraction,
        instrument_id=instrument_id,
        environment=environment,
        account_ref=account_ref,
    )


def _ds18_params(*, contracts: int = 5, bar_interval: str = '1m', instrument_rule: str = 'TMF_NEAR', model: str = 'DS18'):
    return StrategyParameters(bar_interval, D('0.01'), D('1000000'), contracts=contracts, instrument_rule=instrument_rule, research_model=model)


def _live_bar(instrument_id: str, day: date, minute_idx: int, o: int | Decimal, h: int | Decimal, lo: int | Decimal, c: int | Decimal) -> LiveBar:
    start = datetime(day.year, day.month, day.day, 8, 45, tzinfo=TAIPEI).astimezone(UTC) + timedelta(minutes=minute_idx)
    return LiveBar(instrument_id, start, start + timedelta(minutes=1), day, 'DAY', D(str(o)), D(str(h)), D(str(lo)), D(str(c)), 10, True)


def _ds18_day_bars(instrument_id: str, day: date, *, up_to_min: int, morning_long: bool = True, afternoon_short: bool = False) -> list[LiveBar]:
    """Generate synthetic 1m LiveBars on ``day`` triggering DS18 morning or afternoon leg."""
    bars: list[LiveBar] = []
    for m in range(up_to_min + 1):
        if m < 45:
            bars.append(_live_bar(instrument_id, day, m, 20000, 20010, 19990, 20000))
        elif m == 45 and morning_long:
            bars.append(_live_bar(instrument_id, day, 45, 20110, 20125, 20105, 20120))
        elif m >= 150 and afternoon_short:
            bars.append(_live_bar(instrument_id, day, m, 19955, 19965, 19945, 19955))
        elif morning_long:
            bars.append(_live_bar(instrument_id, day, m, 20120, 20130, 20110, 20120))
        else:
            bars.append(_live_bar(instrument_id, day, m, 20000, 20010, 19990, 20000))
    return bars


def _synthetic_ds18_history(end_day: date, *, total_days: int = 125) -> list[LiveBar]:
    """Build >=120 days of TAIFEX:TMFR1 1m bars with clear morning signals on every 5th day."""
    days = m8a._weekdays_ending(end_day, total_days)
    all_bars: list[LiveBar] = []
    for idx, day in enumerate(days):
        trigger = idx % 5 == 0
        all_bars.extend(_ds18_day_bars('TAIFEX:TMFR1', day, up_to_min=NORMAL_MINUTES - 1, morning_long=trigger))
    return all_bars


def _ds18_orders(fx: m8a._ModelFixture, rec, *, reduce_only: bool | None = None):
    return [
        o
        for o in fx.engine.state.orders
        if (o.plan.strategy_id, o.plan.strategy_version) == (rec.strategy_id, rec.version) and (reduce_only is None or o.plan.reduce_only is reduce_only)
    ]


def _fill_order(fx: m8a._ModelFixture, order_id: str, quantity: int, price: Decimal):
    local = next(o for o in fx.engine.state.orders if o.order_id == order_id)
    trade = next((t for t in reversed(fx.case.native.trades) if getattr(t.order, 'id', None) == local.broker_ref), fx.case.native.trades[-1])
    fx.case.native.fill(trade, quantity, price)


def _deploy_ds18(fx: m8a._ModelFixture, *, allocation: Decimal = D('1000000'), contracts: int = 5):
    today = fx.engine.state.trading_day
    fx.install_board(_synthetic_ds18_history(today, total_days=125))
    ref = fx.engine.create_strategy(_ds18_form(fx, allocation=allocation), _ds18_params(contracts=contracts))
    with fx.engine.lock:
        fx.engine.validate_strategy(ref)
        run_research(fx.engine, ref, ())
        fx.engine.deploy(ref)
    return fx.engine.strategy(ref)


class Ds18StrategyRecordAndResearchTests(unittest.TestCase):
    def test_plan2_ds18_record_table_and_es_regression(self):
        fx = m8a._ModelFixture(self.addCleanup)
        # Valid DS18 creation.
        ref = fx.engine.create_strategy(_ds18_form(fx), _ds18_params())
        rec = fx.engine.strategy(ref)
        self.assertEqual(rec.parameters.research_model, 'DS18')
        self.assertEqual(rec.policy.kind, HoldingKind.INTRADAY)
        self.assertEqual((rec.policy.min_days, rec.policy.max_days), (0, 0))
        self.assertEqual(rec.parameters.bar_interval, '1m')
        self.assertEqual(rec.parameters.instrument_rule, 'TMF_NEAR')
        self.assertEqual(rec.form.risk_fraction, D('0.02'))

        # Invalid DS18 combinations must be rejected.
        for label, form, params, expected_code in (
            ('wrong_holding_kind', _ds18_form(fx, holding_kind=HoldingKind.CUSTOM, max_days=5), _ds18_params(), 'strategy_parameters_invalid'),
            ('wrong_interval', _ds18_form(fx), _ds18_params(bar_interval='5m'), 'strategy_parameters_invalid'),
            ('wrong_rule', _ds18_form(fx), _ds18_params(instrument_rule='EXACT'), 'strategy_parameters_invalid'),
            ('wrong_risk_3pct', _ds18_form(fx, risk_fraction=D('0.03')), _ds18_params(), 'risk_rejected'),
            ('alloc_too_low', _ds18_form(fx, allocation=D('499999')), _ds18_params(), 'risk_rejected'),
            ('alloc_too_high', _ds18_form(fx, allocation=D('10000001')), _ds18_params(), 'risk_rejected'),
            (
                'non_tmf_stock',
                _ds18_form(fx, market=Market.STOCK, instrument_id=fx.stock_spec.instrument_id),
                _ds18_params(),
                'strategy_instrument_restricted',
            ),
            # ES10 regression: ES10 rejects INTRADAY / 1m / 0.02.
            ('es10_rejects_ds18_risk', fx.make_form(risk_fraction=D('0.02')), fx.make_params(model='ES10'), 'risk_rejected'),
            ('es10_rejects_intraday', _ds18_form(fx, risk_fraction=D('0.03')), fx.make_params(model='ES10', bar_interval='1m'), 'strategy_parameters_invalid'),
        ):
            with self.subTest(case=label):
                with self.assertRaises(DomainError) as ctx:
                    fx.engine.create_strategy(form, params)
                self.assertEqual(ctx.exception.code, expected_code)

    def test_plan3_ds18_in_app_research_matches_run_ds18_and_survives_roll(self):
        fx = m8a._ModelFixture(self.addCleanup)
        today = fx.engine.state.trading_day
        bars = _synthetic_ds18_history(today, total_days=125)
        board = fx.install_board(bars)
        ref = fx.engine.create_strategy(_ds18_form(fx, allocation=D('1000000')), _ds18_params(contracts=5))
        with fx.engine.lock:
            fx.engine.validate_strategy(ref)
            run_research(fx.engine, ref, ())

        rec = fx.engine.strategy(ref)
        self.assertEqual(rec.state, 'RESEARCHED')
        self.assertEqual(rec.evidence, RESEARCH_MODEL_EVIDENCE)
        res = loads(rec.research_blob)
        self.assertIsInstance(res, ResearchResult)
        self.assertTrue(res.data_period)

        # Compare ResearchResult directly against run_ds18 on the exact same kept sessions.
        snap = board.load_sessions(now=fx.clock.now())
        intraday_sessions = tuple(
            IntradaySession(
                s.trade_date,
                s.settlement,
                s.expected,
                tuple(IntradayBar(m.index, m.open, m.high, m.low, m.close) for m in s.minutes),
            )
            for s in snap.sessions.sessions
        )
        direct = run_ds18(intraday_sessions, capital=D('1000000'))
        self.assertEqual(len(res.trades), len(direct.trades))
        self.assertGreater(len(res.trades), 0)
        self.assertEqual(res.net_pnl, direct.net_pnl)
        self.assertEqual(res.drawdown, direct.max_drawdown)

        # Contract roll & restart: drop front contract, replace with rolled contracts and fresh effective_at -> deploy succeeds!
        later = replace(fx.next_spec, effective_at=fx.clock.now() + timedelta(days=5))
        far_expiry = date(later.expiry.year + (1 if later.expiry.month == 12 else 0), 1 if later.expiry.month == 12 else later.expiry.month + 1, 18)
        far_month = f'{far_expiry.year:04d}{far_expiry.month:02d}'
        far = replace(later, instrument_id=f'TAIFEX:TMF:{far_month}', expiry=far_expiry, delivery_month=far_month)
        fx.engine.catalog = Catalog((later, far, fx.stock_spec))
        fx.engine.deploy(ref)
        self.assertEqual(fx.engine.strategy(ref).state, 'ACTIVE')
        # _assert_entry_window also survives roll without instrument_unresolved.
        automatic._assert_entry_window(fx.engine)

    def test_plan3_research_rejects_insufficient_data_and_missing_source(self):
        fx = m8a._ModelFixture(self.addCleanup)
        today = fx.engine.state.trading_day
        ref = fx.engine.create_strategy(_ds18_form(fx), _ds18_params())
        with fx.engine.lock:
            fx.engine.validate_strategy(ref)
        # Missing source.
        fx.engine.research_model_source = None
        with self.assertRaises(DomainError) as ctx_missing:
            with fx.engine.lock:
                run_research(fx.engine, ref, ())
        self.assertEqual(ctx_missing.exception.code, 'research_model_source_unavailable')

        # Fewer than 120 sessions.
        fx.install_board(_synthetic_ds18_history(today, total_days=40))
        with self.assertRaises(DomainError) as ctx_short:
            with fx.engine.lock:
                run_research(fx.engine, ref, ())
        self.assertEqual(ctx_short.exception.code, 'research_model_data_insufficient')


class Ds18IntradayExecutionTests(unittest.TestCase):
    def _setup_active_ds18(self, *, allocation: Decimal = D('1000000'), contracts: int = 5):
        fx = m8a._ModelFixture(self.addCleanup)
        today = fx.engine.state.trading_day
        t0 = datetime(today.year, today.month, today.day, 9, 25, tzinfo=TAIPEI).astimezone(UTC)
        fx.set_time(t0, price=D('20120'))
        rec = _deploy_ds18(fx, allocation=allocation, contracts=contracts)
        automatic.resume_automatic(fx.engine)
        return fx, rec, today

    def test_plan4_morning_entry_verified_direction_idempotency_and_95_bar_exit(self):
        fx, rec, today = self._setup_active_ds18(allocation=D('1000000'), contracts=5)
        inst = fx.front_spec.instrument_id

        # Deliver bars 0..45 at 09:31 Taipei (bar 45 just completed -> triggers morning LONG!).
        bars_45 = _ds18_day_bars(inst, today, up_to_min=45, morning_long=True)
        t_entry = datetime(today.year, today.month, today.day, 9, 31, tzinfo=TAIPEI).astimezone(UTC)
        fx.set_time(t_entry, price=D('20120'), spread=D('1'))
        automatic.on_completed_bars(fx.engine, tuple(bars_45))

        # Entry submitted with exact direction BUY, ask price 20121, stop = floor(20121 - 200) = 19921, 1% risk qty.
        orders = [o for o in fx.engine.state.orders if (o.plan.strategy_id, o.plan.strategy_version) == (rec.strategy_id, rec.version)]
        self.assertEqual(len(orders), 1)
        entry_order = orders[0]
        expected_stop = ds18_stop_price(D('20121'), D('200'), 1)
        expected_qty = min(ds18_contracts_for(D('1000000'), D('20121'), expected_stop, 1, risk_fraction=DS18_RISK), 5)
        self.assertEqual(entry_order.plan.side, Side.BUY)
        self.assertEqual(entry_order.plan.limit_price, D('20121'))
        self.assertEqual(entry_order.plan.stop_price, expected_stop)
        self.assertEqual(entry_order.plan.quantity, expected_qty)
        self.assertFalse(entry_order.plan.reduce_only)
        # Durable verified IntradayModelDecision persisted.
        self.assertEqual(len(fx.engine.state.automatic.intraday_decisions), 1)
        self.assertEqual(fx.engine.state.automatic.intraday_decisions[0].side, 'BUY')
        self.assertEqual(fx.engine.state.automatic.intraday_decisions[0].leg, 'ds18_morn_L')
        self.assertEqual(fx.engine.state.automatic.intraday_decisions[0].max_hold_bars, 95)

        # Idempotency: re-delivering the exact same bar 45 does NOT submit a second order.
        automatic.on_completed_bars(fx.engine, (bars_45[-1],))
        self.assertEqual(len(_ds18_orders(fx, rec, reduce_only=False)), 1)

        # Forged direct submit without matching persisted IntradayModelDecision (or wrong direction) is rejected.
        forged_plan = OrderPlan(
            'forged-ds18',
            rec.form.account_ref,
            SIM,
            inst,
            rec.strategy_id,
            rec.version,
            Side.SELL,
            1,
            fx.front_spec.unit,
            D('20120'),
            D('20320'),
            False,
            fx.clock.now(),
            fx.clock.now() + timedelta(seconds=30),
            fx.engine.state.version,
        )
        with self.assertRaises(DomainError) as ctx_forged:
            fx.engine.submit(forged_plan, rec.policy, 'forged-key-without-decision')
        self.assertEqual(ctx_forged.exception.code, 'risk_rejected')

        # Fill the entry order so a managed lot is open.
        _fill_order(fx, entry_order.order_id, entry_order.plan.quantity, D('20121'))
        fx.set_time(t_entry + timedelta(seconds=5), price=D('20130'))
        self.assertTrue(any(lot.quantity and lot.lot_id == entry_order.order_id for lot in fx.engine.state.positions))

        # Deliver 94 completed bars (minutes 46..139) -> still open (no time_exit yet!).
        bars_139 = _ds18_day_bars(inst, today, up_to_min=139, morning_long=True)[46:]
        t_139 = datetime(today.year, today.month, today.day, 11, 5, tzinfo=TAIPEI).astimezone(UTC)
        fx.set_time(t_139, price=D('20140'))
        automatic.on_completed_bars(fx.engine, tuple(bars_139))
        exits_before = _ds18_orders(fx, rec, reduce_only=True)
        self.assertEqual(len(exits_before), 0)

        # Deliver the 95th completed bar (minute 140) -> triggers 95-bar time exit!
        bar_140 = _live_bar(inst, today, 140, 20140, 20150, 20130, 20145)
        t_140 = datetime(today.year, today.month, today.day, 11, 6, tzinfo=TAIPEI).astimezone(UTC)
        fx.set_time(t_140, price=D('20145'))
        automatic.on_completed_bars(fx.engine, (bar_140,))
        exits_after = [o for o in _ds18_orders(fx, rec, reduce_only=True) if o.plan.exit_lot_id == entry_order.order_id]
        self.assertEqual(len(exits_after), 1)
        self.assertEqual(exits_after[0].plan.side, Side.SELL)

    def test_plan4_size_zero_does_not_submit_or_pause(self):
        # 500,000 capital -> 1% budget = 5,000. Wide bar range (half_range=300 -> med=600 -> stop_dist=6000 -> loss ~60,000 > 5,000 -> qty=0).
        fx, rec, today = self._setup_active_ds18(allocation=D('500000'), contracts=5)
        inst = fx.front_spec.instrument_id
        wide_bars = [_live_bar(inst, today, m, 20000, 20300, 19700, 20000) for m in range(45)]
        wide_bars.append(_live_bar(inst, today, 45, 23400, 23500, 23300, 23450))
        t_45 = datetime(today.year, today.month, today.day, 9, 31, tzinfo=TAIPEI).astimezone(UTC)
        fx.set_time(t_45, price=D('23450'))
        automatic.on_completed_bars(fx.engine, tuple(wide_bars))

        self.assertEqual(_ds18_orders(fx, rec), [])
        self.assertFalse(fx.engine.state.automatic.auto_paused)
        self.assertFalse(fx.engine.state.stopped)
        self.assertEqual(fx.engine.strategy(f'{rec.strategy_id}:{rec.version}').recent_signal, 'research_model_size_zero')

    def test_plan4_afternoon_once_per_day_persists_across_restart(self):
        fx, rec, today = self._setup_active_ds18(allocation=D('1000000'), contracts=5)
        inst = fx.front_spec.instrument_id
        # Bars 0..150 trigger afternoon short at minute 150 (no morning signal).
        bars_150 = _ds18_day_bars(inst, today, up_to_min=150, morning_long=False, afternoon_short=True)
        t_150 = datetime(today.year, today.month, today.day, 11, 16, tzinfo=TAIPEI).astimezone(UTC)
        fx.set_time(t_150, price=D('19955'))
        automatic.on_completed_bars(fx.engine, tuple(bars_150))

        entries = _ds18_orders(fx, rec, reduce_only=False)
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0].plan.side, Side.SELL)
        self.assertIn((rec.strategy_id, rec.version, today), fx.engine.state.automatic.intraday_afternoon_days)

        # Simulate exit + restart (persist & reload AutomaticState through codec/restart, then resume).
        entry = entries[0]
        _fill_order(fx, entry.order_id, entry.plan.quantity, D('19955'))
        fx.set_time(t_150 + timedelta(seconds=5), price=D('19955'))
        exit_id = fx.engine.exit_lot(entry.order_id, protective=True, key='manual-sim-exit')
        _fill_order(fx, exit_id, entry.plan.quantity, D('19950'))
        fx.set_time(t_150 + timedelta(seconds=10), price=D('19950'))

        # Simulate restart: round-trip AutomaticState through codec + claims.restart + resume.
        from quantlab.trading.application import automatic_state as claims

        reloaded_auto = loads(dumps(claims.restart(fx.engine.state.automatic)))
        self.assertIn((rec.strategy_id, rec.version, today), reloaded_auto.intraday_afternoon_days)
        with fx.engine.lock:
            fx.engine._persist('sim_restart', replace(fx.engine.state, automatic=reloaded_auto))
        t_152 = datetime(today.year, today.month, today.day, 11, 17, tzinfo=TAIPEI).astimezone(UTC)
        fx.set_time(t_152, price=D('19945'))
        automatic.resume_automatic(fx.engine)

        # Deliver another qualifying afternoon bar (minute 152) after restart -> MUST NOT enter a second time!
        bar_152 = _live_bar(inst, today, 152, 19945, 19955, 19935, 19945)
        t_153 = datetime(today.year, today.month, today.day, 11, 18, tzinfo=TAIPEI).astimezone(UTC)
        fx.set_time(t_153, price=D('19945'))
        automatic.on_completed_bars(fx.engine, (bar_152,))
        self.assertEqual(len(_ds18_orders(fx, rec, reduce_only=False)), 1)

    def test_plan4_forced_close_at_1335_and_no_entry_after_1335_and_settlement_day(self):
        fx, rec, today = self._setup_active_ds18(allocation=D('1000000'), contracts=5)
        inst = fx.front_spec.instrument_id

        # 1. Enter afternoon short at 11:16, fill it, then advance to 13:35 -> pump_automatic forces exit!
        bars_150 = _ds18_day_bars(inst, today, up_to_min=150, morning_long=False, afternoon_short=True)
        t_150 = datetime(today.year, today.month, today.day, 11, 16, tzinfo=TAIPEI).astimezone(UTC)
        fx.set_time(t_150, price=D('19955'))
        automatic.on_completed_bars(fx.engine, tuple(bars_150))
        entry = _ds18_orders(fx, rec, reduce_only=False)[0]
        _fill_order(fx, entry.order_id, entry.plan.quantity, D('19955'))
        t_1335 = datetime(today.year, today.month, today.day, 13, 35, tzinfo=TAIPEI).astimezone(UTC)
        fx.set_time(t_1335, price=D('19940'))
        automatic.pump_automatic(fx.engine)
        forced = [o for o in _ds18_orders(fx, rec, reduce_only=True) if o.plan.exit_lot_id == entry.order_id]
        self.assertEqual(len(forced), 1)
        self.assertTrue(fx.engine.state.automatic.auto_paused)

        # 2. At >= 13:35, _assert_entry_window blocks new entries.
        with self.assertRaises(DomainError) as ctx_late:
            automatic._assert_entry_window(fx.engine)
        self.assertEqual(ctx_late.exception.code, 'intraday_force_exit')

        # 3. Settlement day: DS18 skips entry, records strategy_settlement_day, does NOT pause automatic.
        fx2 = m8a._ModelFixture(self.addCleanup)
        settle_day = fx2.engine.state.trading_day
        expiring_front = replace(fx2.front_spec, expiry=settle_day, delivery_month=f'{settle_day.year:04d}{settle_day.month:02d}')
        fx2.engine.catalog = Catalog((expiring_front, fx2.next_spec, fx2.stock_spec))
        t_settle = datetime(settle_day.year, settle_day.month, settle_day.day, 9, 25, tzinfo=TAIPEI).astimezone(UTC)
        fx2.set_time(t_settle, price=D('20120'))
        rec2 = _deploy_ds18(fx2)
        automatic.resume_automatic(fx2.engine)
        bars_s = _ds18_day_bars(expiring_front.instrument_id, settle_day, up_to_min=45, morning_long=True)
        fx2.set_time(datetime(settle_day.year, settle_day.month, settle_day.day, 9, 31, tzinfo=TAIPEI).astimezone(UTC), price=D('20120'))
        automatic.on_completed_bars(fx2.engine, tuple(bars_s))
        self.assertEqual(_ds18_orders(fx2, rec2), [])
        self.assertFalse(fx2.engine.state.automatic.auto_paused)
        snap = build_snapshot(fx2.engine)
        view = next(s for s in snap.strategies if (s.strategy_id, s.version) == (rec2.strategy_id, rec2.version))
        self.assertEqual(view.model_notice_code, 'strategy_settlement_day')
        self.assertEqual(view.entry_block_code, '')

        # Next trading day after settlement clears yesterday's settlement notice back to waiting.
        next_day = next(s.trade_date for s in fx2.engine.calendar.sessions if s.kind == 'DAY' and s.trade_date > settle_day)
        with fx2.engine.lock:
            fx2.engine._persist('next_day_after_settle', replace(fx2.engine.state, trading_day=next_day))
        next_snap = build_snapshot(fx2.engine)
        next_view = next(s for s in next_snap.strategies if (s.strategy_id, s.version) == (rec2.strategy_id, rec2.version))
        self.assertEqual(next_view.model_notice_code, '')
        self.assertEqual(next_view.recent_signal, '')
        with fx2.engine.lock:
            fx2.engine._persist('restore_settle_day', replace(fx2.engine.state, trading_day=settle_day))

        # DS18 is never included in observe_models or daily_execution.records.
        self.assertEqual(daily_execution.records(fx2.engine), ())
        observe_models(fx2.engine)
        self.assertEqual(fx2.engine.state.automatic.daily.intents, ())


class Ds18RiskIsolationSafetyAndCodecTests(unittest.TestCase):
    def test_plan5_risk_isolation_10pct_lock_and_reconciliation(self):
        fx = m8a._ModelFixture(self.addCleanup)
        today = fx.engine.state.trading_day
        fx.set_time(datetime(today.year, today.month, today.day, 9, 25, tzinfo=TAIPEI).astimezone(UTC), price=D('20120'))
        rec = _deploy_ds18(fx, allocation=D('1000000'), contracts=5)
        automatic.resume_automatic(fx.engine)

        # Enter morning long and fill at 20121.
        inst = fx.front_spec.instrument_id
        bars_45 = _ds18_day_bars(inst, today, up_to_min=45, morning_long=True)
        t_45 = datetime(today.year, today.month, today.day, 9, 31, tzinfo=TAIPEI).astimezone(UTC)
        fx.set_time(t_45, price=D('20120'))
        automatic.on_completed_bars(fx.engine, tuple(bars_45))
        entry = _ds18_orders(fx, rec, reduce_only=False)[0]
        _fill_order(fx, entry.order_id, entry.plan.quantity, D('20121'))

        # Drop price by 500 points (~20,000 TWD loss on 4 contracts -> exceeds 10% of 100k platform cap, below 10% of 1M DS18 cap).
        fx.set_time(t_45 + timedelta(minutes=1), price=D('19621'))
        observe_account_limits(fx.engine)
        self.assertNotIn(today, fx.engine.state.daily_locks)
        self.assertEqual(manual_daily_pnl(fx.engine, fx.engine.state.manual_books[0]), D('0'))
        self.assertNotIn(today, fx.engine.state.automatic.research_model_daily_locks)

        # Reconciliation includes DS18 managed lot: remote flat vs local open lot reports difference!
        remote_flat = RemoteSnapshot(
            AccountSnapshot(rec.form.account_ref, SIM, D('1000000'), D('1000000'), D('1000000'), D('1000000'), D('0'), D('0'), fx.clock.now(), 1),
            (),
            (),
            1,
            fx.clock.now(),
        )
        diffs = differences(fx.engine.state, remote_flat)
        self.assertTrue(any(d.instrument_id == inst for d in diffs))

        # Severe drop -> loss >= 10% of 1,000,000 (100,000 TWD) -> latches research_model_daily_loss_limit and pauses automatic!
        fx.set_time(t_45 + timedelta(minutes=2), price=D('17000'))
        observe_research_model_limits(fx.engine)
        self.assertIn(today, fx.engine.state.automatic.research_model_daily_locks)
        self.assertTrue(fx.engine.state.automatic.auto_paused)
        self.assertIn('research_model_daily_loss_limit', fx.engine.state.issues)
        # Platform daily_locks STILL untouched!
        self.assertNotIn(today, fx.engine.state.daily_locks)

    def test_plan6_local_live_rejection_mutual_exclusion_and_codec_wire_stability(self):
        fx = m8a._ModelFixture(self.addCleanup)
        today = fx.engine.state.trading_day
        fx.install_board(_synthetic_ds18_history(today, total_days=125))

        # ES10 & DS18 cannot both be ACTIVE on the same account.
        es_rec = fx.deploy_model(model='ES10')
        ds_ref = fx.engine.create_strategy(_ds18_form(fx), _ds18_params())
        with fx.engine.lock:
            fx.engine.validate_strategy(ds_ref)
            run_research(fx.engine, ds_ref, ())
        with self.assertRaises(DomainError) as ctx_excl:
            fx.engine.deploy(ds_ref)
        self.assertEqual(ctx_excl.exception.code, 'state_conflict')
        self.assertEqual(fx.engine.strategy(f'{es_rec.strategy_id}:{es_rec.version}').state, 'ACTIVE')

        # LOCAL and LIVE reject DS18 creation & intraday evaluation.
        for env, expected in ((Environment.LOCAL, 'research_model_simulation_only'), (Environment.LIVE, 'research_model_simulation_only')):
            with self.subTest(env=env):
                with self.assertRaises(DomainError) as ctx:
                    fx.engine.create_strategy(_ds18_form(fx, environment=env), _ds18_params())
                self.assertEqual(ctx.exception.code, expected)
        ds_rec = fx.engine.strategy(ds_ref)
        for env, expected in ((Environment.LOCAL, 'research_model_simulation_only'), (Environment.LIVE, 'production_orders_disabled')):
            orig_cfg = fx.engine.configuration
            try:
                fx.engine.configuration = replace(orig_cfg, environment=env)
                with self.assertRaises(DomainError) as ctx:
                    evaluate_intraday_research_model(fx.engine, ds_rec, (), {}, (), False)
                self.assertEqual(ctx.exception.code, expected)
            finally:
                fx.engine.configuration = orig_cfg

        # Codec default omission: default AutomaticState omits new intraday fields from wire bytes.
        default_auto = AutomaticState()
        wire_default = dumps(default_auto)
        self.assertNotIn('"intraday_decisions"', wire_default)
        self.assertNotIn('"intraday_afternoon_days"', wire_default)
        self.assertEqual(loads(wire_default), default_auto)

        # Populated AutomaticState round-trips losslessly.
        dec = IntradayModelDecision(
            'auto:s:1:TMF:1m:t',
            's',
            1,
            fx.front_spec.instrument_id,
            today,
            datetime(today.year, today.month, today.day, 9, 31, tzinfo=TAIPEI).astimezone(UTC),
            'BUY',
            'ds18_morn_L',
            D('19921'),
            95,
        )
        pop_auto = AutomaticState(intraday_decisions=(dec,), intraday_afternoon_days=(('s', 1, today),))
        self.assertEqual(loads(dumps(pop_auto)), pop_auto)


if __name__ == '__main__':
    unittest.main()
