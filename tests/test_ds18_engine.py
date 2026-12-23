"""M9-B engine tests: DS18 strategy record, research, 1m intraday execution, risk isolation, safety, roll, codec."""

from __future__ import annotations

from contextlib import nullcontext
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import unittest
from unittest.mock import patch

from test_trading_application import failing_append
import test_research_model_strategies as m8a
from quantlab.trading.application import automatic, daily_execution
from quantlab.trading.application.account_risk import observe_account_limits
from quantlab.trading.application.automatic_state import (
    INTRADAY_RETENTION_DAYS,
    AutomaticState,
    IntradayModelDecision,
    record_intraday_afternoon,
    record_intraday_decision,
)
from quantlab.trading.application.codec import dumps, loads
from quantlab.trading.application.context import Catalog
from quantlab.trading.application.engine import TradingEngine
from quantlab.trading.application.manual_book import manual_daily_pnl
from quantlab.trading.application.preflight import engine_preflight_facts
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
    ds18_signal,
    ds18_stop_price,
    run_ds18,
)
from quantlab.trading.domain.live_bars import LiveBar
from quantlab.trading.domain.models import AccountSnapshot, Environment, HoldingKind, Market, OrderPlan, OrderStatus, Side
from quantlab.trading.domain.research_strategies import NORMAL_MINUTES, TAIPEI
from quantlab.trading.domain.strategy import StrategyParameters
from quantlab.trading.domain.validation import DomainError
from quantlab.trading.ports.contracts import RemoteSnapshot
from quantlab.trading.ports.manual import UnmappedBrokerOrder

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

    def _open_afternoon_short(self):
        fx, rec, today = self._setup_active_ds18(allocation=D('1000000'), contracts=5)
        inst = fx.front_spec.instrument_id
        fx.set_time(datetime(today.year, today.month, today.day, 11, 16, tzinfo=TAIPEI).astimezone(UTC), price=D('19955'))
        automatic.on_completed_bars(fx.engine, tuple(_ds18_day_bars(inst, today, up_to_min=150, morning_long=False, afternoon_short=True)))
        entry = _ds18_orders(fx, rec, reduce_only=False)[0]
        _fill_order(fx, entry.order_id, entry.plan.quantity, D('19955'))
        due = datetime(today.year, today.month, today.day, 13, 35, tzinfo=TAIPEI).astimezone(UTC)
        fx.set_time(due - timedelta(seconds=30), price=D('19950'))
        return fx, rec, next(lot for lot in fx.engine.state.positions if lot.quantity), due

    def _open_morning_long(self):
        fx, rec, today = self._setup_active_ds18(allocation=D('1000000'), contracts=5)
        inst = fx.front_spec.instrument_id
        fx.set_time(datetime(today.year, today.month, today.day, 9, 31, tzinfo=TAIPEI).astimezone(UTC), price=D('20120'))
        automatic.on_completed_bars(fx.engine, tuple(_ds18_day_bars(inst, today, up_to_min=45, morning_long=True)))
        entry = _ds18_orders(fx, rec, reduce_only=False)[0]
        _fill_order(fx, entry.order_id, entry.plan.quantity, D('20121'))
        fx.set_time(datetime(today.year, today.month, today.day, 9, 32, tzinfo=TAIPEI).astimezone(UTC), price=D('20130'))
        due = datetime(today.year, today.month, today.day, 13, 35, tzinfo=TAIPEI).astimezone(UTC)
        return fx, rec, next(lot for lot in fx.engine.state.positions if lot.quantity), due

    def test_forced_exit_without_any_quote_is_a_known_miss_that_retries_inside_the_window(self):
        fx, rec, lot, due = self._open_morning_long()
        fx.set_time(due + timedelta(seconds=5), price=D('20140'))
        del fx.engine.quotes[lot.instrument_id]
        with self.assertRaises(DomainError) as refused:
            fx.engine.exit_lot(lot.lot_id, protective=True)
        self.assertEqual(refused.exception.code, 'stale_quote')

        automatic.pump_automatic(fx.engine)

        attempt = fx.engine.state.automatic.forced_attempts[0]
        self.assertEqual((attempt.attempt, attempt.status, attempt.order_id), (1, OrderStatus.REJECTED, ''))
        self.assertIn('stale_quote', fx.engine.state.automatic.reasons)
        self.assertFalse(fx.engine.storage_failed)
        self.assertEqual(_ds18_orders(fx, rec, reduce_only=True), [])

        # A quote returned, but the existing 30 second retry spacing still applies.
        fx.set_time(due + timedelta(seconds=20), price=D('20140'))
        automatic.pump_automatic(fx.engine)
        self.assertEqual(_ds18_orders(fx, rec, reduce_only=True), [])
        fx.set_time(due + timedelta(seconds=40), price=D('20140'))
        automatic.pump_automatic(fx.engine)
        exits = _ds18_orders(fx, rec, reduce_only=True)
        self.assertEqual([(row.plan.exit_lot_id, row.plan.quantity) for row in exits], [(lot.lot_id, lot.quantity)])
        self.assertEqual(fx.engine.state.automatic.forced_attempts[0].attempt, 2)

    def _working_entry_at_the_forced_exit(self, filled):
        """An entry that still works at the broker when the forced exit is due, with this many contracts filled.

        Its bar is the last one evaluated, so an unknown result of the entry also reaches the evaluation.
        """
        fx, rec, today = self._setup_active_ds18(allocation=D('1000000'), contracts=5)
        fx.set_time(datetime(today.year, today.month, today.day, 11, 16, tzinfo=TAIPEI).astimezone(UTC), price=D('19955'))
        bars = _ds18_day_bars(fx.front_spec.instrument_id, today, up_to_min=150, morning_long=False, afternoon_short=True)
        automatic.on_completed_bars(fx.engine, tuple(bars))
        entry = _ds18_orders(fx, rec, reduce_only=False)[0]
        self.assertGreater(entry.plan.quantity, 2)
        if filled:
            _fill_order(fx, entry.order_id, filled, D('19955'))
        due = datetime(today.year, today.month, today.day, 13, 35, tzinfo=TAIPEI).astimezone(UTC)
        fx.set_time(due - timedelta(seconds=30), price=D('19950'))
        return fx, rec, entry, due

    def _cancels(self, fx, order):
        return [row for row in fx.case.native._seen if row[0] == 'cancel_order' and getattr(row[1][0].order, 'id', None) == order.broker_ref]

    def _pump_at(self, fx, moment, **options):
        fx.set_time(moment, price=D('19940'), **options)
        automatic.pump_automatic(fx.engine)

    def test_an_unfilled_entry_is_cancelled_once_when_the_forced_exit_is_due(self):
        fx, rec, entry, due = self._working_entry_at_the_forced_exit(0)
        automatic.pump_automatic(fx.engine)
        self.assertEqual(self._cancels(fx, entry), [], 'before that moment a working entry is left alone')
        for seconds in (1, 5, 40):
            self._pump_at(fx, due + timedelta(seconds=seconds))
        self.assertEqual(len(self._cancels(fx, entry)), 1)
        self.assertEqual(_ds18_orders(fx, rec, reduce_only=True), [])

    def test_the_rest_of_an_entry_is_cancelled_only_after_its_position_is_closed(self):
        """An unconfirmed cancel on the contract refuses every exit of it, so the exits come first."""
        fx, rec, entry, due = self._working_entry_at_the_forced_exit(1)
        for seconds in (1, 5, 32, 34, 36):
            self._pump_at(fx, due + timedelta(seconds=seconds))
        exits = _ds18_orders(fx, rec, reduce_only=True)
        self.assertGreater(len(exits), 1, 'an exit that does not fill is replaced')
        self.assertEqual(self._cancels(fx, entry), [])
        working = next(row for row in reversed(exits) if row.status is OrderStatus.ACCEPTED)
        _fill_order(fx, working.order_id, 1, D('19941'))
        self._pump_at(fx, due + timedelta(seconds=40))
        self.assertEqual(len(self._cancels(fx, entry)), 1)

    def test_a_position_that_cannot_be_closed_in_time_no_longer_holds_the_cancel_back(self):
        fx, rec, entry, due = self._working_entry_at_the_forced_exit(1)
        self._pump_at(fx, due + timedelta(seconds=1))
        self._pump_at(fx, due + timedelta(minutes=8, seconds=1))  # after the last moment for another exit
        self.assertEqual(len(self._cancels(fx, entry)), 1)

    def test_nothing_is_cancelled_after_the_close(self):
        fx, rec, entry, due = self._working_entry_at_the_forced_exit(0)
        self._pump_at(fx, due + timedelta(minutes=10, seconds=1))
        self.assertEqual(self._cancels(fx, entry), [])

    def test_an_unanswered_cancel_that_crossed_a_fill_still_lets_the_position_be_closed(self):
        for restarted in (False, True):  # after a restart nothing but the orders tells what was cancelled
            with self.subTest(restarted=restarted):
                fx, rec, entry, due = self._working_entry_at_the_forced_exit(1)
                self._pump_at(fx, due + timedelta(seconds=1))
                _fill_order(fx, _ds18_orders(fx, rec, reduce_only=True)[0].order_id, 1, D('19941'))
                native, record = fx.case.native, fx.case.native.cancel_order

                def crossed(trade, **options):
                    record(trade, **options)
                    native.fill(trade, trade.order.quantity, D('19955'))
                    raise TimeoutError('no answer')

                with patch.object(native, 'cancel_order', crossed):
                    self._pump_at(fx, due + timedelta(seconds=3))
                if restarted:
                    _reopen_engine(fx)
                    self.assertEqual(fx.engine.entry_cancels, {})
                    fx.set_time(due + timedelta(seconds=4), price=D('19940'), adopt=False)
                automatic.pump_automatic(fx.engine)  # another round before the next report of the broker
                self.assertTrue(fx.engine.state.automatic.auto_paused)
                self.assertIn('entry_cancel_unknown', fx.engine.state.automatic.reasons)
                self.assertNotIn('order_result_unknown', fx.engine.state.automatic.reasons, 'that reason stands for an exit nobody may repeat')
                self.assertNotIn('outcome_unknown', fx.engine.state.automatic.reasons)
                for seconds in (10, 34, 40):
                    self._pump_at(fx, due + timedelta(seconds=seconds))
                late = _ds18_orders(fx, rec, reduce_only=True)
                self.assertEqual([row.plan.quantity for row in late], [1, entry.plan.quantity - 1])
                _fill_order(fx, late[-1].order_id, entry.plan.quantity - 1, D('19941'))
                self._pump_at(fx, due + timedelta(seconds=50))
                self.assertEqual(sum(lot.quantity for lot in fx.engine.state.positions), 0)

    def test_only_an_intraday_position_of_the_same_contract_holds_the_cancel_back(self):
        for changed, asked in ((None, False), ('policy', True), ('contract', True)):
            with self.subTest(changed=changed):
                fx, rec, entry, due = self._working_entry_at_the_forced_exit(1)
                self.assertEqual(len(fx.engine.state.positions), 1)
                lot = fx.engine.state.positions[0]
                if changed == 'policy':
                    lot = replace(lot, policy=replace(lot.policy, kind=HoldingKind.CUSTOM))
                elif changed == 'contract':
                    lot = replace(lot, instrument_id='TMF:209912')
                with fx.engine.lock:
                    fx.engine._persist('fixture_other_position', replace(fx.engine.state, positions=(lot,)))
                fx.set_time(due + timedelta(seconds=1), price=D('19940'), adopt=False)
                with patch.object(automatic, '_cancel_exit') as cancel:
                    automatic._cancel_late_entries(fx.engine)
                self.assertEqual([call.args[1].order_id for call in cancel.call_args_list], [entry.order_id] if asked else [])

    def test_a_refused_cancel_does_not_keep_the_next_entry_from_being_cancelled(self):
        fx, rec, entry, due = self._working_entry_at_the_forced_exit(0)
        with fx.engine.lock:
            fx.engine._persist(
                'fixture_second_entry', replace(fx.engine.state, orders=(replace(entry, order_id='first', key='first'), *fx.engine.state.orders))
            )
        fx.set_time(due + timedelta(seconds=1), price=D('19940'), adopt=False)
        asked = []

        def refused(engine, order):
            asked.append(order.order_id)
            raise DomainError('capability_missing')

        with patch.object(automatic, '_cancel_exit', refused):
            automatic._cancel_late_entries(fx.engine)
        self.assertEqual(asked, ['first', entry.order_id])

    def test_a_refused_cancel_pauses_and_is_tried_again_after_the_retry_interval(self):
        fx, rec, entry, due = self._working_entry_at_the_forced_exit(0)
        gateway, asked = fx.engine.gateways[entry.plan.account_ref], []

        def refuse(order_id):
            asked.append((fx.engine.clock.now() - due).total_seconds())
            raise DomainError('capability_missing', 'nothing was sent')

        with patch.object(type(gateway), 'cancel', lambda self, order_id: refuse(order_id)):
            for seconds in (1, 3, 20, 32, 34):
                self._pump_at(fx, due + timedelta(seconds=seconds))
        self.assertEqual(asked, [1.0, 32.0])
        self.assertIn('capability_missing', fx.engine.state.automatic.reasons)
        self.assertEqual(next(row.status for row in fx.engine.state.orders if row.order_id == entry.order_id), OrderStatus.ACCEPTED)
        self.assertFalse(fx.engine.storage_failed)

    def test_an_order_of_a_contract_that_left_the_catalogue_neither_pauses_nor_keeps_others_from_being_cancelled(self):
        fx, rec, entry, due = self._working_entry_at_the_forced_exit(0)
        fx.set_time(due - timedelta(seconds=5), price=D('19940'))  # the last report before the unknown order appears
        gone = replace(entry, order_id='gone', key='gone', plan=replace(entry.plan, plan_id='gone', instrument_id='TMF:209912'))
        with fx.engine.lock:
            fx.engine._persist('fixture_unknown_contract', replace(fx.engine.state, orders=(gone, *fx.engine.state.orders)))
        automatic.pump_automatic(fx.engine)
        self.assertFalse(fx.engine.state.automatic.auto_paused)
        self._pump_at(fx, due + timedelta(seconds=1), adopt=False)
        self.assertEqual(len(self._cancels(fx, entry)), 1)

    def test_a_failed_journal_write_during_the_cancel_is_not_swallowed(self):
        fx, rec, entry, due = self._working_entry_at_the_forced_exit(0)
        fx.set_time(due + timedelta(seconds=1), price=D('19940'))

        def failing(engine, order):
            engine.storage_failed = True
            raise DomainError('journal_failed')

        with patch.object(automatic, '_cancel_exit', failing), self.assertRaises(DomainError) as failed:
            automatic.pump_automatic(fx.engine)
        self.assertEqual(failed.exception.code, 'journal_failed')

    def test_a_position_the_recorded_fills_do_not_explain_gets_no_second_forced_exit(self):
        for later_fill, held in ((0, 1), (1, 2)):  # nothing explains the position, or only a part of it
            with self.subTest(later_fill=later_fill, held=held):
                fx, rec, entry, due = self._working_entry_at_the_forced_exit(1)
                self._pump_at(fx, due + timedelta(seconds=1))
                _fill_order(fx, _ds18_orders(fx, rec, reduce_only=True)[0].order_id, 1, D('19941'))
                if later_fill:
                    _fill_order(fx, entry.order_id, 1 + later_fill, D('19955'))
                fx.set_time(due + timedelta(seconds=3), price=D('19940'))
                with fx.engine.lock:
                    lots = tuple(
                        replace(lot, quantity=held, sellable_quantity=held) if lot.lot_id == entry.order_id else lot for lot in fx.engine.state.positions
                    )
                    fx.engine._persist('fixture_unexplained_quantity', replace(fx.engine.state, positions=lots))
                self._pump_at(fx, due + timedelta(seconds=40), adopt=False)
                self.assertEqual(len(_ds18_orders(fx, rec, reduce_only=True)), 1)
                attempt = fx.engine.state.automatic.forced_attempts[0]
                self.assertEqual((attempt.attempt, attempt.status), (1, OrderStatus.FILLED), 'not even claimed; the submission check would refuse it as well')

    def test_an_entry_fill_after_the_forced_exit_is_closed_as_well(self):
        fx, rec, entry, due = self._working_entry_at_the_forced_exit(1)
        fx.set_time(due + timedelta(seconds=1), price=D('19940'))
        automatic.pump_automatic(fx.engine)
        first = _ds18_orders(fx, rec, reduce_only=True)
        self.assertEqual([row.plan.quantity for row in first], [1])
        _fill_order(fx, first[0].order_id, 1, D('19941'))
        fx.set_time(due + timedelta(seconds=3), price=D('19940'))
        automatic.pump_automatic(fx.engine)
        self.assertEqual(len(_ds18_orders(fx, rec, reduce_only=True)), 1, 'nothing is held, so nothing more is sent')
        _fill_order(fx, entry.order_id, 2, D('19955'))  # the second contract of the entry crossed the cancel on its way
        for seconds, sent in ((5, 1), (29, 1), (32, 2), (35, 2)):
            with self.subTest(seconds=seconds):
                fx.set_time(due + timedelta(seconds=seconds), price=D('19940'))
                automatic.pump_automatic(fx.engine)
                self.assertEqual(len(_ds18_orders(fx, rec, reduce_only=True)), sent)
        late = _ds18_orders(fx, rec, reduce_only=True)[-1]
        self.assertEqual((late.plan.exit_lot_id, late.plan.quantity, late.plan.side), (entry.order_id, 1, Side.BUY))
        _fill_order(fx, late.order_id, 1, D('19941'))
        fx.set_time(due + timedelta(seconds=70), price=D('19940'))
        automatic.pump_automatic(fx.engine)
        self.assertEqual(sum(lot.quantity for lot in fx.engine.state.positions), 0)
        self.assertEqual(len(_ds18_orders(fx, rec, reduce_only=True)), 2)


def _reopen_engine(fx):
    """A new engine on the ledger of the old one, with nothing carried over in memory but the ports."""
    old = fx.engine
    engine = TradingEngine(
        old.journal,
        fx.clock,
        old.calendar,
        old.catalog,
        old.gateways,
        configuration=old.configuration,
        fees=old.fees,
        source_profile=old.profile,
    )
    for name in (
        'manual_markets',
        'automatic_observation_validator',
        'automatic_entry_validator',
        'automatic_submission_guard',
        'automatic_owner_stamp',
        'automatic_entry_check',
        'research_model_source',
    ):
        setattr(engine, name, getattr(old, name))
    fx.engine = fx.base.engine = fx.bundle.engine = fx.case.service.engine = engine
    return engine


class InjectedCrash(BaseException):
    """Process death right after a durable append."""


class CrashAfterForceClaim:
    def __init__(self, journal):
        self.journal, self.crashed = journal, False

    def append(self, kind, payload, now, *, expected_sequence):
        event = self.journal.append(kind, payload, now, expected_sequence=expected_sequence)
        if kind == 'automatic_force_claimed' and not self.crashed:
            self.crashed = True
            raise InjectedCrash()
        return event

    def replay(self):
        return self.journal.replay()

    def replay_ends(self):
        return self.journal.replay_ends()

    def heartbeat(self, now):
        return self.journal.heartbeat(now)


class Ds18UnsentForcedExitTests(unittest.TestCase):
    """A forced exit claimed in the ledger whose order was never written must not strand the position."""

    def setUp(self):
        self.crash_and_restart(Ds18IntradayExecutionTests._open_morning_long)

    def crash_and_restart(self, open_lot):
        cycle = Ds18IntradayExecutionTests()
        self.addCleanup(cycle.doCleanups)
        self.fx, self.rec, self.lot, self.due = open_lot(cycle)
        old = self.fx.engine
        old.journal = CrashAfterForceClaim(old.journal)
        self.fx.set_time(self.due + timedelta(seconds=5), price=D('20140'))
        with self.assertRaises(InjectedCrash):
            automatic.pump_automatic(old)
        fx = self.fx
        self.engine = _reopen_engine(fx)
        self.placed = fx.base.placed()
        fx.set_time(self.due + timedelta(seconds=40), price=D('20140'))

    def attempt(self):
        return self.engine.state.automatic.forced_attempts[0]

    def observe(self, **changes):
        self.engine.manual_observations = {
            reference: replace(row, **{name: change(getattr(row, name)) for name, change in changes.items()})
            for reference, row in self.engine.manual_observations.items()
        }

    def unexplained_exit(self):
        """A broker order on the closing side that the ledger cannot explain."""
        known = self.engine.manual_observations[self.lot.account_ref].orders[-1]
        plan = replace(known.plan, side=Side.SELL if self.lot.direction is Side.BUY else Side.BUY)
        return replace(known, local_order_id='broker-only', broker_order_ref='broker-only-ref', plan=plan, status=OrderStatus.CANCELED, cumulative_quantity=0)

    def test_reconcile_proves_the_exit_was_never_sent_and_the_normal_window_sends_it_once(self):
        self.assertEqual((self.attempt().status, self.attempt().order_id), (OrderStatus.UNKNOWN, ''))
        automatic.pump_automatic(self.engine)
        self.assertEqual(self.attempt().status, OrderStatus.UNKNOWN)
        self.assertEqual(self.fx.base.placed(), self.placed)

        automatic.reconcile_automatic(self.engine)

        self.assertEqual((self.attempt().attempt, self.attempt().status, self.attempt().order_id), (1, OrderStatus.REJECTED, ''))
        self.assertEqual(self.fx.base.placed(), self.placed)
        self.assertTrue(self.engine.state.automatic.auto_paused)
        automatic.pump_automatic(self.engine)
        automatic.pump_automatic(self.engine)
        exits = _ds18_orders(self.fx, self.rec, reduce_only=True)
        self.assertEqual([(row.plan.exit_lot_id, row.plan.quantity) for row in exits], [(self.lot.lot_id, self.lot.quantity)])
        self.assertEqual(self.fx.base.placed(), self.placed + 1)
        self.assertEqual(self.attempt().attempt, 2)

    def test_released_claim_still_obeys_the_retry_cutoff(self):
        self.fx.set_time(self.due + timedelta(minutes=8, seconds=1), price=D('20140'))
        automatic.reconcile_automatic(self.engine)
        self.assertEqual(self.attempt().status, OrderStatus.REJECTED)
        automatic.pump_automatic(self.engine)
        self.assertEqual(self.fx.base.placed(), self.placed)
        self.assertEqual(self.attempt().attempt, 1)

    def test_any_unconfirmed_broker_fact_keeps_the_claim_unknown_and_sends_nothing(self):
        observations = self.engine.manual_observations
        cases = {
            'the broker list no longer covers the session of the claim': dict(
                orders=lambda rows: tuple(row for row in rows if row.local_order_id != self.lot.lot_id)
            ),
            'an unexplained order on the closing side': dict(orders=lambda rows: (*rows, self.unexplained_exit())),
            'fewer contracts held than the ledger': dict(
                positions=lambda rows: tuple(replace(row, quantity=row.quantity - 1, sellable_quantity=row.quantity - 1) for row in rows)
            ),
            'no position at the broker': dict(positions=lambda rows: ()),
            'an observation older than the claim': dict(as_of=lambda moment: self.attempt().attempted_at),
        }
        for reason, changes in cases.items():
            with self.subTest(reason=reason):
                self.engine.manual_observations = observations
                self.fx.clock.value = self.attempt().attempted_at + timedelta(seconds=29) if 'as_of' in changes else self.due + timedelta(seconds=40)
                self.observe(**changes)
                with self.assertRaises(DomainError) as refused:
                    automatic.reconcile_automatic(self.engine)
                self.assertEqual(refused.exception.code, 'order_result_unknown')
                self.assertEqual(self.attempt().status, OrderStatus.UNKNOWN)
                automatic.pump_automatic(self.engine)
                self.assertEqual(self.fx.base.placed(), self.placed)
                with self.assertRaises(DomainError):
                    automatic.resume_automatic(self.engine)

    def test_incomplete_reconciliation_refuses_before_any_conclusion(self):
        observations, state = self.engine.manual_observations, self.engine.state
        unmapped = UnmappedBrokerOrder('broker-only-ref', ())
        for reason, prepare in {
            'stale': lambda: self.observe(as_of=lambda moment: moment - timedelta(seconds=31)),
            'unmapped': lambda: self.observe(unmapped=lambda rows: (unmapped,)),
            'missing': lambda: setattr(self.engine, 'manual_observations', {}),
            'unreconciled': lambda: self.engine._persist('fixture', replace(self.engine.state, reconciled=False)),
            'issue': lambda: self.engine._persist('fixture', replace(self.engine.state, issues=('state_conflict',))),
        }.items():
            with self.subTest(reason=reason):
                self.engine.manual_observations = observations
                self.engine._persist('fixture', replace(state, version=self.engine.state.version))
                prepare()
                with self.assertRaises(DomainError):
                    automatic.reconcile_automatic(self.engine)
                self.assertEqual(self.attempt().status, OrderStatus.UNKNOWN)
                self.assertEqual(self.fx.base.placed(), self.placed)

    def test_a_truncated_journal_or_a_proof_slower_than_the_observation_is_no_proof(self):
        journal, replay = self.engine.journal, self.engine.journal.replay

        def slow():
            self.fx.clock.value += timedelta(seconds=31)
            return replay()

        for reason, read, code in (('truncated', lambda: replay()[1:], 'order_result_unknown'), ('slow', slow, 'manual_account_observation_required')):
            with self.subTest(reason=reason), patch.object(journal, 'replay', read):
                with self.assertRaises(DomainError) as refused:
                    automatic.reconcile_automatic(self.engine)
                self.assertEqual(refused.exception.code, code)
                self.assertEqual(self.attempt().status, OrderStatus.UNKNOWN)
                self.assertEqual(self.fx.base.placed(), self.placed)

    def test_an_order_anywhere_in_the_journal_history_keeps_the_claim_unknown(self):
        entry = next(row for row in self.engine.state.orders if row.order_id == self.lot.lot_id)
        sent = replace(entry, order_id='lost-exit', key=self.attempt().key)
        state = self.engine.state
        self.engine._persist('fixture_order', replace(state, orders=(*state.orders, sent)))
        self.engine._persist('fixture_removed', replace(self.engine.state, orders=state.orders))
        with self.assertRaises(DomainError):
            automatic.reconcile_automatic(self.engine)
        self.assertEqual(self.attempt().status, OrderStatus.UNKNOWN)
        self.assertEqual(self.fx.base.placed(), self.placed)

    def test_a_latched_loss_day_still_settles_the_claim_and_sends_the_exit(self):
        """A losing day is exactly when the position must not stay overnight; only new risk stays forbidden."""
        for latch, code in (
            (dict(daily_locks=(self.engine.state.trading_day,)), 'risk_rejected'),
            (dict(issues=('account_daily_loss_limit',)), 'reconciliation_required'),
        ):
            with self.subTest(latch=latch):
                self.crash_and_restart(Ds18IntradayExecutionTests._open_morning_long)
                self.engine._persist('fixture_latch', replace(self.engine.state, **latch))
                with self.assertRaises(DomainError) as refused:
                    automatic.reconcile_automatic(self.engine)
                self.assertEqual(refused.exception.code, code)
                self.assertEqual(self.attempt().status, OrderStatus.REJECTED)
                automatic.pump_automatic(self.engine)
                self.assertEqual(self.fx.base.placed(), self.placed + 1)

    def test_a_short_position_is_closed_by_one_buy_and_an_unexplained_buy_keeps_it_unknown(self):
        self.crash_and_restart(Ds18IntradayExecutionTests._open_afternoon_short)
        self.assertIs(self.lot.direction, Side.SELL)
        observations = self.engine.manual_observations
        self.observe(orders=lambda rows: (*rows, self.unexplained_exit()))
        with self.assertRaises(DomainError):
            automatic.reconcile_automatic(self.engine)
        self.assertEqual(self.attempt().status, OrderStatus.UNKNOWN)
        self.engine.manual_observations = observations
        automatic.reconcile_automatic(self.engine)
        automatic.pump_automatic(self.engine)
        exits = _ds18_orders(self.fx, self.rec, reduce_only=True)
        self.assertEqual([(row.plan.side, row.plan.quantity) for row in exits], [(Side.BUY, self.lot.quantity)])

    def test_the_current_owner_and_ledger_lease_are_required_to_settle(self):
        guard, fence = self.engine.automatic_submission_guard, self.engine.fence

        def refuse(*args, **kwargs):
            raise DomainError('state_conflict')

        for name, replacement, code in (
            ('automatic_submission_guard', refuse, 'state_conflict'),
            ('automatic_submission_guard', None, 'capability_missing'),
            ('fence', refuse, 'state_conflict'),
        ):
            with self.subTest(name=name, replacement=replacement):
                setattr(self.engine, name, replacement)
                with self.assertRaises(DomainError) as refused:
                    automatic.reconcile_automatic(self.engine)
                self.assertEqual(refused.exception.code, code)
                self.assertEqual(self.attempt().status, OrderStatus.UNKNOWN)
                self.engine.automatic_submission_guard, self.engine.fence = guard, fence

    def test_an_unknown_outcome_issue_stays_until_the_claim_itself_is_settled(self):
        self.engine._persist('fixture', replace(self.engine.state, issues=('outcome_unknown',)))
        guard, self.engine.automatic_submission_guard = self.engine.automatic_submission_guard, None
        with self.assertRaises(DomainError):
            automatic.reconcile_automatic(self.engine)
        self.assertIn('outcome_unknown', self.engine.state.issues)
        self.engine.automatic_submission_guard = guard
        automatic.reconcile_automatic(self.engine)
        self.assertNotIn('outcome_unknown', self.engine.state.issues)
        self.assertEqual(self.attempt().status, OrderStatus.REJECTED)

    def test_a_restart_that_valued_the_position_before_its_first_quote_can_still_reconcile_and_resume(self):
        quotes = dict(self.engine.quotes)
        self.engine.quotes.clear()
        automatic.pump_automatic(self.engine)
        self.assertIn('stale_quote', self.engine.state.issues)
        with self.assertRaises(DomainError):
            automatic.reconcile_automatic(self.engine)
        self.assertIn('stale_quote', self.engine.state.issues)
        self.engine.quotes.update(quotes)
        automatic.reconcile_automatic(self.engine)
        self.assertNotIn('stale_quote', self.engine.state.issues)
        self.assertTrue(self.engine.state.stopped)
        self.assertEqual(self.attempt().status, OrderStatus.REJECTED)
        automatic.resume_automatic(self.engine)
        self.assertFalse(self.engine.state.automatic.auto_paused)


class Ds18RiskIsolationSafetyAndCodecTests(unittest.TestCase):
    def test_too_little_journal_space_skips_the_entry_and_a_failed_write_does_not(self):
        for name, crowd in (
            ('already full', lambda engine: patch.object(type(engine), 'journal_nearly_full', True)),
            ('used up by this entry', lambda engine: patch.object(engine, 'assert_journal_room', side_effect=DomainError('journal_failed'))),
            ('failed write', lambda engine: failing_append(engine, 'order_submitting')),
        ):
            with self.subTest(name):
                fx = m8a._ModelFixture(self.addCleanup)
                today = fx.engine.state.trading_day
                fx.set_time(datetime(today.year, today.month, today.day, 9, 25, tzinfo=TAIPEI).astimezone(UTC), price=D('20120'))
                rec = _deploy_ds18(fx, allocation=D('1000000'), contracts=5)
                automatic.resume_automatic(fx.engine)
                bars = _ds18_day_bars(fx.front_spec.instrument_id, today, up_to_min=45, morning_long=True)
                fx.set_time(datetime(today.year, today.month, today.day, 9, 31, tzinfo=TAIPEI).astimezone(UTC), price=D('20120'))
                failed = name == 'failed write'
                with crowd(fx.engine), self.assertRaises(DomainError) if failed else nullcontext():
                    automatic.on_completed_bars(fx.engine, tuple(bars))
                self.assertEqual(_ds18_orders(fx, rec, reduce_only=False), [])
                self.assertFalse(fx.engine.state.automatic.auto_paused)
                self.assertEqual((fx.engine.storage_failed, fx.engine.state.stopped), (failed, failed))
                if name == 'already full':
                    self.assertEqual(fx.engine.state.automatic.intraday_decisions, (), 'not even a decision is written')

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


class Ds18QaFollowupTests(unittest.TestCase):
    """M9-C follow-up tests covering QA items N1, N2, N3, N4, and N6."""

    def _setup_active_ds18(self, *, allocation: Decimal = D('1000000'), contracts: int = 5):
        fx = m8a._ModelFixture(self.addCleanup)
        today = fx.engine.state.trading_day
        t0 = datetime(today.year, today.month, today.day, 9, 25, tzinfo=TAIPEI).astimezone(UTC)
        fx.set_time(t0, price=D('20120'))
        rec = _deploy_ds18(fx, allocation=allocation, contracts=contracts)
        automatic.resume_automatic(fx.engine)
        return fx, rec, today

    def test_n1_mid_session_start_blocks_entry_full_session_enters_and_95m_fallback_exits_after_restart(self):
        # 1. Mid-session start at 10:00 (cache missing minute_idx 0): no entry even if bars from 10:00 would look like afternoon short.
        fx, rec, today = self._setup_active_ds18()
        inst = fx.front_spec.instrument_id
        mid_bars = [_live_bar(inst, today, m, 20000, 20010, 19990, 20000) for m in range(75, 150)]
        mid_bars.append(_live_bar(inst, today, 150, 19955, 19965, 19945, 19955))
        t_150 = datetime(today.year, today.month, today.day, 11, 16, tzinfo=TAIPEI).astimezone(UTC)
        fx.set_time(t_150, price=D('19955'))
        automatic.on_completed_bars(fx.engine, tuple(mid_bars))

        self.assertEqual(_ds18_orders(fx, rec), [])
        self.assertFalse(fx.engine.state.automatic.auto_paused)
        self.assertFalse(fx.engine.state.stopped)
        self.assertEqual(fx.engine.strategy(f'{rec.strategy_id}:{rec.version}').recent_signal, 'research_model_session_incomplete')
        snap = build_snapshot(fx.engine)
        view = next(s for s in snap.strategies if (s.strategy_id, s.version) == (rec.strategy_id, rec.version))
        self.assertEqual(view.model_notice_code, 'research_model_session_incomplete')
        self.assertEqual(view.entry_block_code, '')

        # 2. Full session starting from minute_idx 0 enters normally, and after mid-session restart while holding,
        #    95-minute time fallback exits the open position at 11:06 even though post-restart cache has < 95 bars.
        fx2, rec2, today2 = self._setup_active_ds18()
        inst2 = fx2.front_spec.instrument_id
        bars_45 = _ds18_day_bars(inst2, today2, up_to_min=45, morning_long=True)
        t_entry = datetime(today2.year, today2.month, today2.day, 9, 31, tzinfo=TAIPEI).astimezone(UTC)
        fx2.set_time(t_entry, price=D('20120'), spread=D('1'))
        automatic.on_completed_bars(fx2.engine, tuple(bars_45))
        entries = _ds18_orders(fx2, rec2, reduce_only=False)
        self.assertEqual(len(entries), 1)
        entry = entries[0]
        _fill_order(fx2, entry.order_id, entry.plan.quantity, D('20121'))
        fx2.set_time(t_entry + timedelta(seconds=5), price=D('20130'))

        # Simulate mid-session restart at 10:00: clear in-memory minute bar cache + restart AutomaticState + resume.
        from quantlab.trading.application import automatic_state as claims

        fx2.engine.automatic_minute_bars.clear()
        restarted = loads(dumps(claims.restart(fx2.engine.state.automatic)))
        with fx2.engine.lock:
            fx2.engine._persist('n1_sim_restart', replace(fx2.engine.state, automatic=restarted))
        t_1000 = datetime(today2.year, today2.month, today2.day, 10, 0, tzinfo=TAIPEI).astimezone(UTC)
        fx2.set_time(t_1000, price=D('20140'))
        automatic.resume_automatic(fx2.engine)

        # Deliver post-restart bars 75..139 (65 bars < 95; 94 minutes after 09:31 -> still open).
        post_bars_139 = [_live_bar(inst2, today2, m, 20140, 20150, 20130, 20140) for m in range(75, 140)]
        t_139 = datetime(today2.year, today2.month, today2.day, 11, 5, tzinfo=TAIPEI).astimezone(UTC)
        fx2.set_time(t_139, price=D('20140'))
        automatic.on_completed_bars(fx2.engine, tuple(post_bars_139))
        self.assertEqual(_ds18_orders(fx2, rec2, reduce_only=True), [])

        # Deliver bar 140 (bar.end = 11:06 == decision.bar_end 09:31 + 95 min; only 66 bars in cache!) -> exits via time fallback!
        bar_140 = _live_bar(inst2, today2, 140, 20140, 20150, 20130, 20145)
        t_140 = datetime(today2.year, today2.month, today2.day, 11, 6, tzinfo=TAIPEI).astimezone(UTC)
        fx2.set_time(t_140, price=D('20145'))
        automatic.on_completed_bars(fx2.engine, (bar_140,))
        exits = [o for o in _ds18_orders(fx2, rec2, reduce_only=True) if o.plan.exit_lot_id == entry.order_id]
        self.assertEqual(len(exits), 1)
        self.assertEqual(exits[0].plan.side, Side.SELL)

        # After closing, subsequent bars on the incomplete post-restart cache must NOT open a new afternoon position.
        _fill_order(fx2, exits[0].order_id, entry.plan.quantity, D('20145'))
        fx2.set_time(t_140 + timedelta(seconds=5), price=D('20145'))
        bar_150 = _live_bar(inst2, today2, 150, 19955, 19965, 19945, 19955)
        t_150_2 = datetime(today2.year, today2.month, today2.day, 11, 16, tzinfo=TAIPEI).astimezone(UTC)
        fx2.set_time(t_150_2, price=D('19955'))
        automatic.on_completed_bars(fx2.engine, (bar_150,))
        self.assertEqual(len(_ds18_orders(fx2, rec2, reduce_only=False)), 1)
        self.assertFalse(fx2.engine.state.automatic.auto_paused)

    def test_n2_afternoon_once_per_day_blocked_solely_by_persisted_tag_after_empty_cache_restart(self):
        fx, rec, today = self._setup_active_ds18()
        inst = fx.front_spec.instrument_id
        # Trigger first afternoon short at minute 150, fill, and exit.
        bars_150 = _ds18_day_bars(inst, today, up_to_min=150, morning_long=False, afternoon_short=True)
        t_150 = datetime(today.year, today.month, today.day, 11, 16, tzinfo=TAIPEI).astimezone(UTC)
        fx.set_time(t_150, price=D('19955'))
        automatic.on_completed_bars(fx.engine, tuple(bars_150))
        first_entries = _ds18_orders(fx, rec, reduce_only=False)
        self.assertEqual(len(first_entries), 1)
        entry = first_entries[0]
        _fill_order(fx, entry.order_id, entry.plan.quantity, D('19955'))
        fx.set_time(t_150 + timedelta(seconds=5), price=D('19955'))
        exit_id = fx.engine.exit_lot(entry.order_id, protective=True, key='n2-manual-exit')
        _fill_order(fx, exit_id, entry.plan.quantity, D('19950'))
        fx.set_time(t_150 + timedelta(seconds=10), price=D('19950'))

        # Restart with completely empty minute-bar cache; preserve AutomaticState via codec + restart.
        from quantlab.trading.application import automatic_state as claims

        fx.engine.automatic_minute_bars.clear()
        reloaded = loads(dumps(claims.restart(fx.engine.state.automatic)))
        aft_tag = (rec.strategy_id, rec.version, today)
        self.assertIn(aft_tag, reloaded.intraday_afternoon_days)
        with fx.engine.lock:
            fx.engine._persist('n2_restart', replace(fx.engine.state, automatic=reloaded))
        t_resume = datetime(today.year, today.month, today.day, 11, 17, tzinfo=TAIPEI).astimezone(UTC)
        fx.set_time(t_resume, price=D('19945'))
        automatic.resume_automatic(fx.engine)

        # Deliver every earlier minute (a hole would refuse the entry by itself) plus the FIRST qualifying afternoon bar in
        # the post-restart cache at minute 152.
        anchor_bars = [_live_bar(inst, today, m, 20000, 20010, 19990, 20000) for m in range(152)]
        bar_152 = _live_bar(inst, today, 152, 19945, 19955, 19935, 19945)
        post_bars = (*anchor_bars, bar_152)
        post_session = IntradaySession(
            today,
            False,
            NORMAL_MINUTES,
            tuple(IntradayBar(idx, b.open, b.high, b.low, b.close) for idx, b in enumerate(post_bars)),
        )
        # Verify ds18_signal alone WOULD trigger ds18_aft_S at index t=152 -> ONLY intraday_afternoon_days blocks it!
        raw_sig = ds18_signal(post_session, 152)
        self.assertIsNotNone(raw_sig)
        self.assertEqual(raw_sig.leg, 'ds18_aft_S')

        t_153 = datetime(today.year, today.month, today.day, 11, 18, tzinfo=TAIPEI).astimezone(UTC)
        fx.set_time(t_153, price=D('19945'))
        automatic.on_completed_bars(fx.engine, post_bars)
        self.assertEqual(len(_ds18_orders(fx, rec, reduce_only=False)), 1)
        self.assertNotEqual(fx.engine.strategy(f'{rec.strategy_id}:{rec.version}').recent_signal, 'research_model_session_incomplete')

        # Control proof (mutation killer): removing aft_tag from intraday_afternoon_days on the same setup WOULD submit a second entry!
        stripped = replace(
            fx.engine.state.automatic,
            intraday_afternoon_days=tuple(tag for tag in fx.engine.state.automatic.intraday_afternoon_days if tag != aft_tag),
        )
        with fx.engine.lock:
            fx.engine._persist('n2_strip_tag', replace(fx.engine.state, automatic=stripped))
        fx.engine.automatic_minute_bars.clear()
        bar_153 = _live_bar(inst, today, 153, 19940, 19950, 19930, 19940)
        t_154 = datetime(today.year, today.month, today.day, 11, 19, tzinfo=TAIPEI).astimezone(UTC)
        fx.set_time(t_154, price=D('19940'))
        quiet_152 = _live_bar(inst, today, 152, 20000, 20010, 19990, 20000)  # the model only takes the first break of an afternoon
        automatic.on_completed_bars(fx.engine, (*anchor_bars, quiet_152, bar_153))
        self.assertEqual(len(_ds18_orders(fx, rec, reduce_only=False)), 2)

    def test_n3_submit_ds18_decision_matching_rejects_wrong_side_date_version_and_accepts_exact(self):
        fx, rec, today = self._setup_active_ds18()
        inst = fx.front_spec.instrument_id
        t_now = datetime(today.year, today.month, today.day, 9, 31, tzinfo=TAIPEI).astimezone(UTC)
        fx.set_time(t_now, price=D('20120'), spread=D('1'))
        key = f'auto:{rec.strategy_id}:{rec.version}:{inst}:1m:n3'

        def _make_plan(*, side: Side = Side.BUY, price: Decimal = D('20121'), stop: Decimal = D('19921')) -> OrderPlan:
            now = fx.clock.now()
            return OrderPlan(
                f'n3-{side.value}-{fx.engine.state.version}',
                rec.form.account_ref,
                SIM,
                inst,
                rec.strategy_id,
                rec.version,
                side,
                1,
                fx.front_spec.unit,
                price,
                stop,
                False,
                now,
                now + timedelta(seconds=30),
                fx.engine.state.version,
            )

        def _set_decision(*, side: str = 'BUY', trade_date: date = today, version: int = rec.version):
            dec = IntradayModelDecision(key, rec.strategy_id, version, inst, trade_date, t_now, side, 'ds18_morn_L', D('19921'), 95)
            with fx.engine.lock:
                fx.engine._persist(
                    'n3_decision',
                    replace(fx.engine.state, automatic=replace(fx.engine.state.automatic, intraday_decisions=(dec,))),
                )

        # 1. Same key, opposite direction -> rejected.
        _set_decision(side='BUY', trade_date=today, version=rec.version)
        with self.assertRaises(DomainError) as ctx_side:
            fx.engine.submit(_make_plan(side=Side.SELL, price=D('20120'), stop=D('20320')), rec.policy, key)
        self.assertEqual(ctx_side.exception.code, 'risk_rejected')

        # 2. Same key, different trade_date -> rejected.
        _set_decision(side='BUY', trade_date=today - timedelta(days=1), version=rec.version)
        with self.assertRaises(DomainError) as ctx_date:
            fx.engine.submit(_make_plan(side=Side.BUY), rec.policy, key)
        self.assertEqual(ctx_date.exception.code, 'risk_rejected')

        # 3. Same key, different strategy version -> rejected.
        _set_decision(side='BUY', trade_date=today, version=rec.version + 1)
        with self.assertRaises(DomainError) as ctx_ver:
            fx.engine.submit(_make_plan(side=Side.BUY), rec.policy, key)
        self.assertEqual(ctx_ver.exception.code, 'risk_rejected')

        # 4. Exact matching decision (key, strategy_id, version, instrument_id, trade_date, side) -> accepted!
        _set_decision(side='BUY', trade_date=today, version=rec.version)
        order_id = fx.engine.submit(_make_plan(side=Side.BUY), rec.policy, key)
        self.assertTrue(order_id)
        self.assertEqual(len(_ds18_orders(fx, rec, reduce_only=False)), 1)

    def test_n4_intraday_history_pruned_to_last_10_trading_days_and_order_id_wire_compat(self):
        # 1. Pure retention helper keeps exactly the last 10 trading days ending on trading_day.
        days = m8a._weekdays_ending(date(2026, 11, 20), 15)
        today = days[-1]
        old_decisions = tuple(
            IntradayModelDecision(
                f'k-{i}',
                's1',
                1,
                'TAIFEX:TMF:202612',
                d,
                datetime(d.year, d.month, d.day, 9, 31, tzinfo=TAIPEI).astimezone(UTC),
                'BUY',
                'ds18_morn_L',
                D('20000'),
                95,
            )
            for i, d in enumerate(days[:-1])
        )
        old_tags = tuple(('s1', 1, d) for d in days[:-1])
        auto = AutomaticState(intraday_decisions=old_decisions, intraday_afternoon_days=old_tags)

        new_dec = IntradayModelDecision(
            'k-new',
            's1',
            1,
            'TAIFEX:TMF:202612',
            today,
            datetime(today.year, today.month, today.day, 9, 31, tzinfo=TAIPEI).astimezone(UTC),
            'BUY',
            'ds18_morn_L',
            D('20000'),
            95,
        )
        after_dec = record_intraday_decision(auto, new_dec, today, days)
        expected_days = set(days[-INTRADAY_RETENTION_DAYS:])
        self.assertEqual({row.trade_date for row in after_dec.intraday_decisions}, expected_days)
        self.assertEqual({tag[2] for tag in after_dec.intraday_afternoon_days}, expected_days - {today})

        after_aft = record_intraday_afternoon(after_dec, ('s1', 1, today), today, days)
        self.assertEqual({row.trade_date for row in after_aft.intraday_decisions}, expected_days)
        self.assertEqual({tag[2] for tag in after_aft.intraday_afternoon_days}, expected_days)

        # 2. End-to-end pruning during evaluate_intraday_research_model removes >10-day-old history when writing today's decision.
        fx, rec, eng_today = self._setup_active_ds18()
        inst = fx.front_spec.instrument_id
        stale_days = m8a._weekdays_ending(eng_today - timedelta(days=1), 13)
        seeded_decisions = tuple(
            IntradayModelDecision(
                f'old-{i}',
                rec.strategy_id,
                rec.version,
                inst,
                d,
                datetime(d.year, d.month, d.day, 9, 31, tzinfo=TAIPEI).astimezone(UTC),
                'BUY',
                'ds18_morn_L',
                D('20000'),
                95,
            )
            for i, d in enumerate(stale_days)
        )
        seeded_tags = tuple((rec.strategy_id, rec.version, d) for d in stale_days)
        with fx.engine.lock:
            fx.engine._persist(
                'seed_old_intraday',
                replace(
                    fx.engine.state,
                    automatic=replace(fx.engine.state.automatic, intraday_decisions=seeded_decisions, intraday_afternoon_days=seeded_tags),
                ),
            )
        bars_45 = _ds18_day_bars(inst, eng_today, up_to_min=45, morning_long=True)
        fx.set_time(datetime(eng_today.year, eng_today.month, eng_today.day, 9, 31, tzinfo=TAIPEI).astimezone(UTC), price=D('20120'))
        automatic.on_completed_bars(fx.engine, tuple(bars_45))
        kept_dec_days = {row.trade_date for row in fx.engine.state.automatic.intraday_decisions}
        kept_tag_days = {tag[2] for tag in fx.engine.state.automatic.intraday_afternoon_days}
        self.assertLessEqual(len(kept_dec_days), INTRADAY_RETENTION_DAYS)
        self.assertLessEqual(len(kept_tag_days), INTRADAY_RETENTION_DAYS)
        self.assertIn(eng_today, kept_dec_days)
        self.assertNotIn(stale_days[0], kept_dec_days)
        self.assertNotIn(stale_days[0], kept_tag_days)

        # 3. Wire compatibility: legacy serialized IntradayModelDecision containing order_id decodes losslessly.
        wire = dumps(new_dec)
        self.assertIn('"order_id"', wire)
        self.assertEqual(loads(wire), new_dec)

    def test_n6_es_settlement_day_preflight_succeeds_while_submit_still_rejects_new_entry(self):
        fx = m8a._ModelFixture(self.addCleanup)
        settle_day = fx.engine.state.trading_day
        expiring_front = replace(fx.front_spec, expiry=settle_day, delivery_month=f'{settle_day.year:04d}{settle_day.month:02d}')
        fx.engine.catalog = Catalog((expiring_front, fx.next_spec, fx.stock_spec))
        t_settle = datetime(settle_day.year, settle_day.month, settle_day.day, 9, 25, tzinfo=TAIPEI).astimezone(UTC)
        fx.set_time(t_settle, price=D('25000'))
        _days, bars = m8a._synthetic_entry_bars(settle_day, total_days=135)
        fx.install_board(bars)
        es_rec = fx.deploy_model(model='ES10', instrument_id=expiring_front.instrument_id)

        # 1. engine_preflight_facts does NOT raise strategy_settlement_day for ACTIVE ES10 on settlement day.
        facts = engine_preflight_facts(fx.engine, 'future-alias', quote_source='SHIOAJI')
        self.assertTrue(facts.realtime)
        self.assertTrue(facts.account_ready)

        # 2. New entry submission on settlement day is STILL rejected with strategy_settlement_day.
        now = fx.clock.now()
        entry_plan = OrderPlan(
            'es-settle-entry',
            'future-alias',
            SIM,
            expiring_front.instrument_id,
            es_rec.strategy_id,
            es_rec.version,
            Side.BUY,
            1,
            expiring_front.unit,
            D('25001'),
            D('24501'),
            False,
            now,
            now + timedelta(seconds=30),
            fx.engine.state.version,
        )
        with self.assertRaises(DomainError) as ctx_submit:
            fx.engine.submit(entry_plan, es_rec.policy, 'es-settle-entry-key')
        self.assertEqual(ctx_submit.exception.code, 'strategy_settlement_day')

    def test_b1_mid_session_gap_counts_actual_completed_bars_matching_run_ds18(self):
        # Full session starting at minute_idx 0 with a 5-minute mid-session gap (minutes 60..64 missing):
        # 95-bar hold must count actual completed bars (decision at minute 145), NOT wall-clock +95m (minute 140),
        # matching run_ds18 exactly.
        fx, rec, today = self._setup_active_ds18(allocation=D('1000000'), contracts=5)
        inst = fx.front_spec.instrument_id
        missing = {60, 61, 62, 63, 64}
        all_bars = [
            b
            for b in _ds18_day_bars(inst, today, up_to_min=146, morning_long=True)
            if ((b.start.astimezone(TAIPEI).hour * 60 + b.start.astimezone(TAIPEI).minute) - (8 * 60 + 45)) not in missing
        ]

        # 1. Ground truth from run_ds18 on the exact same session bars (minutes 0..146 excluding 60..64).
        open_mins = 8 * 60 + 45
        intraday_bars = tuple(
            IntradayBar(
                (b.start.astimezone(TAIPEI).hour * 60 + b.start.astimezone(TAIPEI).minute) - open_mins,
                b.open,
                b.high,
                b.low,
                b.close,
            )
            for b in all_bars
        )
        direct = run_ds18((IntradaySession(today, False, NORMAL_MINUTES, intraday_bars),), capital=D('1000000'))
        self.assertEqual(len(direct.trades), 1)
        self.assertEqual(direct.trades[0].reason, 'time_exit')
        # Signal bar 45 -> entry bar 46; 95 completed bars after bar 45 (excluding 60..64) ends at bar 145 -> fill on bar 146.
        self.assertEqual(direct.trades[0].exit_minute, 146)

        # 2. App engine on the exact same bars.
        def _min_idx(b: LiveBar) -> int:
            local = b.start.astimezone(TAIPEI)
            return (local.hour * 60 + local.minute) - open_mins

        bars_to_45 = [b for b in all_bars if _min_idx(b) <= 45]
        t_45 = datetime(today.year, today.month, today.day, 9, 31, tzinfo=TAIPEI).astimezone(UTC)
        fx.set_time(t_45, price=D('20120'), spread=D('1'))
        automatic.on_completed_bars(fx.engine, tuple(bars_to_45))
        entries = _ds18_orders(fx, rec, reduce_only=False)
        self.assertEqual(len(entries), 1)
        entry = entries[0]
        _fill_order(fx, entry.order_id, entry.plan.quantity, D('20121'))
        fx.set_time(t_45 + timedelta(seconds=5), price=D('20130'))

        # Deliver bars 46..140 (excluding 60..64 -> 90 completed bars, even though wall-clock elapsed == 95 min at bar 140!).
        bars_46_140 = [b for b in all_bars if 46 <= _min_idx(b) <= 140]
        self.assertEqual(len(bars_46_140), 90)
        fx.set_time(datetime(today.year, today.month, today.day, 11, 6, tzinfo=TAIPEI).astimezone(UTC), price=D('20140'))
        automatic.on_completed_bars(fx.engine, tuple(bars_46_140))
        self.assertEqual(_ds18_orders(fx, rec, reduce_only=True), [])

        # Deliver bars 141..144 (94 completed bars total) -> still open!
        bars_141_144 = [b for b in all_bars if 141 <= _min_idx(b) <= 144]
        fx.set_time(datetime(today.year, today.month, today.day, 11, 10, tzinfo=TAIPEI).astimezone(UTC), price=D('20140'))
        automatic.on_completed_bars(fx.engine, tuple(bars_141_144))
        self.assertEqual(_ds18_orders(fx, rec, reduce_only=True), [])

        # Deliver bar 145 (95th completed bar!) -> triggers max_hold exit at the exact same bar as run_ds18!
        bar_145 = next(b for b in all_bars if _min_idx(b) == 145)
        fx.set_time(datetime(today.year, today.month, today.day, 11, 11, tzinfo=TAIPEI).astimezone(UTC), price=D('20145'))
        automatic.on_completed_bars(fx.engine, (bar_145,))
        exits = [o for o in _ds18_orders(fx, rec, reduce_only=True) if o.plan.exit_lot_id == entry.order_id]
        self.assertEqual(len(exits), 1)
        self.assertEqual(exits[0].plan.side, Side.SELL)


if __name__ == '__main__':
    unittest.main()
