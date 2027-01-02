"""M15-B tests for damaged-schedule exits, rate-switch with open positions, midnight boundary, and _renew_facts."""

from dataclasses import replace
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal as D
import json
import unittest

from quantlab.trading.application import automatic, daily_closes, daily_execution
from quantlab.trading.application.account_risk import account_net_mark
from quantlab.trading.application.daily_state import append_batch, create_intent
from quantlab.trading.application.contracts import SettingsForm, StrategyForm, UiAction, UiCommand
from quantlab.trading.application.manual_contracts import ManualBookForm, ManualOrderForm
from quantlab.trading.application.performance import liquidation_value, unrealized_liquidation
from quantlab.trading.application.registry import initialize
from quantlab.trading.application.sessions import fee_fingerprint, synchronize_session
from quantlab.trading.application.workflows import run_research, total_mark
from quantlab.trading.domain.auto_cycle import EvaluationCursor
from quantlab.trading.domain.automatic_calendar import TAIPEI, calendar_for_instrument
from quantlab.trading.domain.costs import FeeSchedule
from quantlab.trading.domain.live_bars import LiveBar
from quantlab.trading.domain.models import Environment, HoldingKind, Market, Quote, Side
from quantlab.trading.domain.strategy import CompletedBar, StrategyParameters
from quantlab.trading.domain.validation import DomainError
from quantlab.trading.runtime.notice_reader import NoticeReader
from quantlab.trading.runtime.stock_maintenance import LedgerFeeProbe, StockMaintenanceSettings
from test_m15b_fee_lifecycle import FeeHarness, taipei

SIM = Environment.BROKER_SIMULATION
UTC = timezone.utc


def _synthetic_5m_bars(start_day: date, *, count: int = 80, base_price: D = D('19980')) -> tuple[CompletedBar, ...]:
    """Completed 5-minute bars strictly before start_day for local strategy research."""
    bars = []
    origin = datetime.combine(start_day - timedelta(days=5), time(9, 0), tzinfo=TAIPEI).astimezone(UTC)
    for i in range(count):
        opened = origin + timedelta(minutes=6 * i)
        ended = opened + timedelta(minutes=5)
        # Oscillating series across 19980..20090 so MA_CROSS and structured rules produce valid trades.
        price = base_price + D((i % 12) * 10)
        bars.append(CompletedBar(opened, ended, ended, price, price + D('5'), 10, high=price + D('5'), low=price))
    return tuple(bars)


def _setup_futures_book(h: FeeHarness, capital: D = D('95000')) -> None:
    """Allocate 95,000 TWD to futures so TMF margin (50,000) + diagnostic sim test (35,050) fit cleanly."""
    r_set = h.bundle.execute(UiCommand(UiAction.SAVE_SETTINGS, h.bundle.snapshot().version, settings=SettingsForm(D('5000'), capital, D('0.02'))))
    assert r_set.accepted, r_set
    sc = h.scope()
    r_book = h.bundle.execute(
        UiCommand(
            UiAction.ENABLE_MANUAL_BOOK,
            h.bundle.snapshot().version,
            environment=SIM,
            account_ref=h.alias,
            context_id='sinopac-simulation',
            context_epoch=0,
            connection_generation=sc.connection_generation,
            connection_revision=sc.connection_revision,
            manual_book=ManualBookForm(sc, capital, True),
        )
    )
    assert r_book.accepted, r_book


def _deploy_researched_tmf_strategy(
    h: FeeHarness,
    *,
    name: str = 'TMF Auto',
    kind: HoldingKind = HoldingKind.INTRADAY,
    min_days: int = 0,
    max_days: int = 0,
    interval: str = '5m',
    allocation: D = D('60000'),
    structured: bool = False,
) -> str:
    draft_json = ''
    rule_kind = 'MA_CROSS'
    if structured:
        rule_kind = 'STRUCTURED_JSON'
        draft_json = json.dumps(
            {
                'schema_version': 2,
                'strategy_id': 'draft-tmf',
                'version': 1,
                'market': 'INDEX_FUTURE',
                'holding_policy': {
                    'kind': kind.value,
                    'min_days': min_days,
                    'max_days': max_days,
                    'night_enabled': False,
                    'expiry_action': 'EXIT',
                },
                'bar_interval': interval,
                'direction': 'LONG_ONLY',
                'entry': [{'field': 'close', 'operator': 'GT', 'value': '20050'}],
                'exit': [{'field': 'close', 'operator': 'LT', 'value': '20000'}],
                'cost_version': h.engine.fees.version,
                'risk_ref': h.engine.risk().policy.version,
            }
        )
    form = StrategyForm(
        name,
        Market.INDEX_FUTURE,
        kind,
        min_days,
        max_days,
        Side.BUY,
        h.spec.instrument_id,
        h.alias,
        SIM,
        allocation,
        D('0.02'),
        rule_kind,
        draft_json=draft_json,
    )
    params = StrategyParameters(interval, D('0.004'), allocation, contracts=1, instrument_rule='TMF_NEAR')
    sr = h.bundle.execute(UiCommand(UiAction.CREATE_TYPED_STRATEGY, h.bundle.snapshot().version, strategy=form, strategy_parameters=params))
    assert sr.accepted, sr
    ref = sr.reference
    bars = _synthetic_5m_bars(h.engine.state.trading_day)
    with h.engine.lock:
        h.engine.history[h.spec.instrument_id] = bars
        h.engine.validate_strategy(ref)
        # Use local synthetic research runner directly so strategy gets real cost-bound evidence.
        h.engine.research_runner = None
        run_research(h.engine, ref, bars)
        h.engine.deploy(ref)
    return ref


def _open_managed_position(h: FeeHarness, strategy_ref: str, *, entry_price: D = D('20000'), stop_price: D = D('19800')):
    """Submit and fill a real managed entry through the fake SDK so broker and ledger positions match."""
    sid, ver_text = strategy_ref.split(':')
    ver = int(ver_text)
    h.sdk.price = int(entry_price)
    h.refresh()
    record = h.engine.strategy(strategy_ref)
    now = h.clock.now()
    from quantlab.trading.domain.models import OrderPlan

    plan = OrderPlan(
        f'entry-{sid}-{len(h.engine.state.orders) + 1}',
        h.alias,
        SIM,
        h.spec.instrument_id,
        sid,
        ver,
        Side.BUY,
        1,
        h.spec.unit,
        entry_price,
        stop_price,
        False,
        now,
        now + timedelta(seconds=30),
        h.engine.state.version,
    )
    with h.engine.lock:
        h.engine.submit(plan, record.policy, f'auto:{sid}:{ver}:{h.spec.instrument_id}:{record.parameters.bar_interval}:{now.isoformat()}')
    h.sdk.fill_all(entry_price)
    h.clock.value += timedelta(seconds=2)
    h.refresh()
    lot = next(row for row in h.engine.state.positions if row.quantity > 0 and row.strategy_id == sid)
    return lot


def _enable_and_resume_automatic(h: FeeHarness, *, price: D = D('20000'), capital: D = D('95000')):
    """Resume halted book if needed, pass sim test, record preflight and resume automatic execution."""
    h.sdk.price = int(price)
    h.refresh()
    synchronize_session(h.engine)
    view = h.bundle.snapshot(h.alias).manual
    if view.halted:
        sc = view.scope
        res = h.bundle.execute(
            UiCommand(
                UiAction.RESUME,
                h.bundle.snapshot().version,
                environment=SIM,
                account_ref=h.alias,
                context_id='sinopac-simulation',
                context_epoch=0,
                connection_generation=sc.connection_generation,
                connection_revision=sc.connection_revision,
                manual_book=ManualBookForm(sc, capital, True),
            )
        )
        assert res.accepted, res
        h.refresh()
        view = h.bundle.snapshot(h.alias).manual
    if view.test_status != 'PASSED':
        sc = view.scope
        prep = h.bundle.execute(
            UiCommand(
                UiAction.TEST_SIM_ORDER,
                h.bundle.snapshot().version,
                environment=SIM,
                account_ref=h.alias,
                context_id='sinopac-simulation',
                context_epoch=0,
                connection_generation=sc.connection_generation,
                connection_revision=sc.connection_revision,
            )
        )
        assert prep.accepted, prep
        preview = h.bundle.snapshot(h.alias).manual.preview
        test_form = ManualOrderForm(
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
        h._submit_manual_order(UiAction.TEST_SIM_ORDER, test_form)
        h.clock.value += timedelta(seconds=2)
        h.refresh()
    from quantlab.trading.application.preflight import record_preflight
    from quantlab.trading.runtime.preflight import sinopac_preflight_facts

    facts = sinopac_preflight_facts(h.bundle, h.alias)
    with h.engine.lock:
        record_preflight(h.engine, h.alias, facts)
    r = h.bundle.execute(UiCommand(UiAction.AUTO_RECONCILE, h.bundle.snapshot().version, environment=SIM, account_ref=h.alias))
    assert r.accepted, r
    r2 = h.bundle.execute(UiCommand(UiAction.AUTO_RESUME, h.bundle.snapshot().version, environment=SIM, account_ref=h.alias))
    assert r2.accepted, r2


def _damage_schedule(h: FeeHarness) -> None:
    store = h.bundle.sinopac_connection.maintenance.store
    body = store.load()
    body['cost_schedule_v1'][0]['row_hash'] = '0' * 64
    store.save(body)


def _minute_bars_for_exit(h: FeeHarness, end: datetime, *, low_close: D = D('19900')) -> tuple[LiveBar, ...]:
    """Five consecutive 1m bars forming one completed 5m bucket whose close drops below the 5-bar MA."""
    day = h.engine.state.trading_day
    start = end - timedelta(minutes=5)
    return tuple(
        LiveBar(
            h.spec.instrument_id,
            start + timedelta(minutes=i),
            start + timedelta(minutes=i + 1),
            day,
            'DAY',
            low_close,
            low_close,
            low_close,
            low_close,
            10,
            final=True,
        )
        for i in range(5)
    )


class M15bFeeProtectionAndBoundaryTests(unittest.TestCase):
    def setUp(self):
        initialize()

    def test_point3_damaged_schedule_runs_stop_forced_and_strategy_exits_while_entries_wait(self):
        day1 = date(2026, 11, 2)

        # 3A-1: Stop exit runs under damaged schedule; new automatic entry waits and reason is shown.
        h = FeeHarness(self, taipei(day1, 9, 30))
        _setup_futures_book(h)
        # Seed a valid schedule so we can damage it cleanly.
        self.assertTrue(h.save_fees(tmf=28).accepted)
        ref = _deploy_researched_tmf_strategy(h, name='Stop Strategy', kind=HoldingKind.CUSTOM, min_days=0, max_days=5)
        _enable_and_resume_automatic(h)
        lot = _open_managed_position(h, ref, entry_price=D('20000'), stop_price=D('19950'))

        _damage_schedule(h)
        view = h.bundle.sinopac_connection.snapshot()
        self.assertEqual(view.fee_schedule_error, 'fee_schedule_invalid')
        self.assertEqual(h.bundle.sinopac_connection.settings_error, '')

        # Pump once before stop triggers: reason is shown, NOT auto_paused, new entry check refused; exits can be resumed.
        h.bundle.pump()
        state = h.bundle.snapshot(h.alias)
        self.assertFalse(h.engine.state.automatic.auto_paused)
        self.assertIn('fee_schedule_invalid', state.automatic.reasons)
        prep = h.bundle.execute(UiCommand(UiAction.PREPARE_AUTOMATIC, state.version, environment=SIM))
        self.assertTrue(prep.accepted, prep)
        self.assertNotIn('settings', [item.key for item in prep.preparation.items])  # not a settings error: nothing blocks resuming
        with self.assertRaises(DomainError) as entry_refused:
            h.engine.assert_automatic_maintenance()
        self.assertEqual(entry_refused.exception.code, 'fee_schedule_invalid')

        # Drop price below stop -> protective stop exit MUST run!
        before_orders = len(h.sdk.trades)
        h.sdk.price = 19940
        h.clock.value += timedelta(seconds=5)
        h.refresh()
        h.bundle.pump()
        self.assertEqual(len(h.sdk.trades), before_orders + 1)
        self.assertTrue(h.engine.state.orders[-1].plan.reduce_only)
        self.assertEqual(h.engine.state.orders[-1].plan.exit_lot_id, lot.lot_id)

        # 3A-2: Forced intraday exit runs under damaged schedule.
        h2 = FeeHarness(self, taipei(day1, 9, 30))
        _setup_futures_book(h2)
        self.assertTrue(h2.save_fees(tmf=28).accepted)
        ref2 = _deploy_researched_tmf_strategy(h2, name='Forced Exit Strategy', kind=HoldingKind.INTRADAY)
        _enable_and_resume_automatic(h2)
        lot2 = _open_managed_position(h2, ref2, entry_price=D('20000'), stop_price=D('19950'))
        _damage_schedule(h2)
        h2.bundle.sinopac_connection.snapshot()
        before2 = len(h2.sdk.trades)
        # Enter intraday force-exit window (13:35 Taipei for TMF).
        h2.clock.value = taipei(day1, 13, 35)
        h2.sdk.price = 20000
        h2.refresh()
        h2.bundle.pump()
        self.assertEqual(len(h2.sdk.trades), before2 + 1)
        self.assertTrue(h2.engine.state.orders[-1].plan.reduce_only)
        self.assertEqual(h2.engine.state.orders[-1].plan.exit_lot_id, lot2.lot_id)

        # 3A-3: Strategy exit (minute-bar signal) runs while new entry on the same strategy waits!
        h3 = FeeHarness(self, taipei(day1, 9, 30))
        _setup_futures_book(h3)
        self.assertTrue(h3.save_fees(tmf=28).accepted)
        ref3 = _deploy_researched_tmf_strategy(h3, name='Signal Strategy', kind=HoldingKind.CUSTOM, min_days=0, max_days=5, structured=True)
        _enable_and_resume_automatic(h3)
        lot3 = _open_managed_position(h3, ref3, entry_price=D('20000'), stop_price=D('19950'))
        # Seed recent high 5m bars so a drop to 19980 triggers MA_CROSS exit without hitting stop 19950.
        session = calendar_for_instrument(h3.calendar, h3.spec).day_session(day1)
        high_bars = tuple(
            CompletedBar(
                session.opens_at + timedelta(minutes=5 * i),
                session.opens_at + timedelta(minutes=5 * (i + 1)),
                session.opens_at + timedelta(minutes=5 * (i + 1)),
                D('20100'),
                D('20100'),
                10,
            )
            for i in range(10)
        )
        with h3.engine.lock:
            h3.engine.history[h3.spec.instrument_id] = high_bars

        _damage_schedule(h3)
        h3.bundle.sinopac_connection.snapshot()
        h3.clock.value = session.opens_at + timedelta(minutes=55)
        h3.sdk.price = 19980
        h3.refresh()
        before3 = len(h3.sdk.trades)
        bars_exit = _minute_bars_for_exit(h3, h3.clock.now(), low_close=D('19980'))
        automatic.on_completed_bars(h3.engine, bars_exit)
        self.assertEqual(len(h3.sdk.trades), before3 + 1)
        exit_order = h3.engine.state.orders[-1]
        self.assertTrue(exit_order.plan.reduce_only)
        self.assertEqual(exit_order.plan.exit_lot_id, lot3.lot_id)
        self.assertFalse(h3.engine.state.automatic.auto_paused)

        # Fill the exit so the strategy is flat, then feed an upward bar -> new entry MUST wait, MUST NOT pause!
        h3.sdk.fill_all(D('19980'))
        h3.clock.value = session.opens_at + timedelta(minutes=60)
        h3.sdk.price = 20500
        h3.refresh()
        before_entry = len(h3.sdk.trades)
        bars_entry = _minute_bars_for_exit(h3, h3.clock.now(), low_close=D('20500'))
        automatic.on_completed_bars(h3.engine, bars_entry)
        self.assertEqual(len(h3.sdk.trades), before_entry)
        self.assertFalse(h3.engine.state.automatic.auto_paused)
        h3.bundle.pump()
        self.assertIn('fee_schedule_invalid', h3.bundle.snapshot(h3.alias).automatic.reasons)
        # The owner can still resume while damaged, so exits keep running; entries go on waiting.
        res = h3.bundle.execute(UiCommand(UiAction.AUTO_RESUME, h3.bundle.snapshot().version, environment=SIM, account_ref=h3.alias))
        self.assertTrue(res.accepted, res)

        # 3A-4: Daily strategy EXIT intent dispatches while daily ENTRY intent stays READY under damaged schedule.
        day2 = date(2026, 11, 3)
        h4 = FeeHarness(self, taipei(day1, 9, 30))
        _setup_futures_book(h4)
        self.assertTrue(h4.save_fees(tmf=28).accepted)
        ref_d = _deploy_researched_tmf_strategy(h4, name='Daily Strategy', kind=HoldingKind.CUSTOM, min_days=0, max_days=5, interval='1d')
        _enable_and_resume_automatic(h4)
        cal4 = calendar_for_instrument(h4.calendar, h4.spec)
        prior_day = next(row for row in reversed(cal4.sessions) if row.kind == 'DAY' and row.trade_date < day1)
        rec_d = h4.engine.strategy(ref_d)
        open_intent = create_intent(
            EvaluationCursor(rec_d.strategy_id, rec_d.version, h4.spec.instrument_id, '1d', prior_day.closes_at),
            h4.alias,
            'ENTRY',
            h4.spec.instrument_id,
            '',
            rec_d.evidence_hash,
            cal4,
            prior_day.closes_at + timedelta(minutes=5),
        )
        with h4.engine.lock:
            daily_open = append_batch(h4.engine.state.automatic.daily, (open_intent,))
            h4.engine._persist(
                'test_daily_open_seeded',
                replace(h4.engine.state, automatic=replace(h4.engine.state.automatic, daily=replace(daily_open, waiting_session=False))),
            )
        daily_execution.dispatch_daily(h4.engine)
        h4.sdk.fill_all(D('20000'))
        h4.clock.value += timedelta(seconds=2)
        h4.refresh()
        lot4 = next(row for row in h4.engine.state.positions if row.quantity > 0 and row.strategy_id == rec_d.strategy_id)

        # Cancel pending fee so Day 2 keeps the same active fee (evidence stays fresh) and test damaged schedule on Day 2.
        self.assertTrue(h4.cancel_pending().accepted)
        h4.seal_day(day1, price=D('20000'))
        h4.confirm_next_day(day2, price=D('20000'))
        _enable_and_resume_automatic(h4, price=D('20000'))
        day1_session = cal4.day_session(day1)
        entry_intent = create_intent(
            EvaluationCursor(rec_d.strategy_id, rec_d.version, h4.spec.instrument_id, '1d', day1_session.closes_at),
            h4.alias,
            'ENTRY',
            h4.spec.instrument_id,
            '',
            rec_d.evidence_hash,
            cal4,
            day1_session.closes_at + timedelta(minutes=5),
        )
        exit_intent = create_intent(
            EvaluationCursor(rec_d.strategy_id, rec_d.version, h4.spec.instrument_id, '1d', day1_session.closes_at),
            h4.alias,
            'EXIT',
            h4.spec.instrument_id,
            lot4.lot_id,
            rec_d.evidence_hash,
            cal4,
            day1_session.closes_at + timedelta(minutes=5),
        )
        with h4.engine.lock:
            daily = append_batch(h4.engine.state.automatic.daily, (entry_intent, exit_intent))
            h4.engine._persist(
                'test_daily_intents_seeded',
                replace(h4.engine.state, automatic=replace(h4.engine.state.automatic, daily=replace(daily, waiting_session=False))),
            )
        _damage_schedule(h4)
        h4.bundle.sinopac_connection.snapshot()
        h4.clock.value += timedelta(seconds=5)
        h4.sdk.price = 20050
        h4.refresh()
        before4 = len(h4.sdk.trades)
        daily_execution.dispatch_daily(h4.engine)
        self.assertEqual(len(h4.sdk.trades), before4 + 1)
        self.assertTrue(h4.engine.state.orders[-1].plan.reduce_only)
        self.assertEqual(h4.engine.state.orders[-1].plan.exit_lot_id, lot4.lot_id)
        self.assertFalse(h4.engine.state.automatic.auto_paused)
        by_key = {row.key: row for row in h4.engine.state.automatic.daily.intents}
        self.assertEqual(by_key[entry_intent.key].phase, 'READY')
        self.assertEqual(by_key[exit_intent.key].phase, 'DISPATCHED')

    def test_point3_rate_switch_with_open_position_preserves_exits_and_blocks_stale_entries(self):
        day1 = date(2026, 11, 2)
        day2 = date(2026, 11, 3)

        h = FeeHarness(self, taipei(day1, 9, 30))
        _setup_futures_book(h)
        ref = _deploy_researched_tmf_strategy(h, name='Overnight Swing', kind=HoldingKind.CUSTOM, min_days=0, max_days=5, structured=True)
        _enable_and_resume_automatic(h)
        lot = _open_managed_position(h, ref, entry_price=D('20000'), stop_price=D('19950'))

        # Schedule rate change TMF 30 -> 22 for Day 2, seal Day 1 with 30.
        self.assertTrue(h.save_fees(tmf=22).accepted)
        h.seal_day(day1, price=D('20000'))

        # Day 2 morning: rate switches to 22 with open position -> engine stops/pauses for owner to resume!
        h.clock.value = taipei(day2, 9, 5)
        h.sdk.price = 20000
        h.refresh()
        self.assertEqual(h.engine.fees.futures_fee_per_contract, D('22'))
        self.assertTrue(h.engine.state.stopped)
        self.assertTrue(h.engine.state.automatic.auto_paused)
        self.assertIn('reconciled_waiting_resume', h.bundle.snapshot(h.alias).automatic.reasons)

        # Confirm Day 1 baseline (verified with old rate 30) and resume on Day 2 with the open position!
        h.confirm_next_day(day2, price=D('20000'))
        _enable_and_resume_automatic(h, price=D('20000'))
        self.assertFalse(h.engine.state.automatic.auto_paused)

        # 1) Strategy signal exit on the open position MUST STILL RUN (not blocked by stale fee evidence)!
        session2 = calendar_for_instrument(h.calendar, h.spec).day_session(day2)
        high_bars = tuple(
            CompletedBar(
                session2.opens_at + timedelta(minutes=5 * i),
                session2.opens_at + timedelta(minutes=5 * (i + 1)),
                session2.opens_at + timedelta(minutes=5 * (i + 1)),
                D('20100'),
                D('20100'),
                10,
            )
            for i in range(10)
        )
        with h.engine.lock:
            h.engine.history[h.spec.instrument_id] = high_bars
        h.clock.value = session2.opens_at + timedelta(minutes=55)
        h.sdk.price = 19980  # above stop 19950, below 5-bar MA 20100 -> strategy signal exit!
        h.refresh()
        before_exit = len(h.sdk.trades)
        bars_exit = _minute_bars_for_exit(h, h.clock.now(), low_close=D('19980'))
        automatic.on_completed_bars(h.engine, bars_exit)
        self.assertEqual(len(h.sdk.trades), before_exit + 1)
        self.assertTrue(h.engine.state.orders[-1].plan.reduce_only)
        self.assertEqual(h.engine.state.orders[-1].plan.exit_lot_id, lot.lot_id)

        # 2) Fill exit so position is flat: strategy researched under Day 1 fee (30) now has STALE evidence
        #    under Day 2 fee (22), so any new automatic entry MUST be refused with strategy_evidence_stale!
        h.sdk.fill_all(D('19980'))
        h.clock.value += timedelta(seconds=5)
        h.refresh()
        rec = h.engine.strategy(ref)
        now = h.clock.now()
        from quantlab.trading.domain.models import OrderPlan

        stale_entry = OrderPlan(
            'stale-entry-day2',
            h.alias,
            SIM,
            h.spec.instrument_id,
            rec.strategy_id,
            rec.version,
            Side.BUY,
            1,
            h.spec.unit,
            D('20000'),
            D('19950'),
            False,
            now,
            now + timedelta(seconds=30),
            h.engine.state.version,
        )
        with self.assertRaises(DomainError) as stale_err:
            with h.engine.lock:
                h.engine.submit(stale_entry, rec.policy, 'stale-entry-day2')
        self.assertEqual(stale_err.exception.code, 'strategy_evidence_stale')

        # 3) Confirm protective stop exit right at the moment the rate switches (before owner resumes)!
        h2 = FeeHarness(self, taipei(day1, 9, 30))
        _setup_futures_book(h2)
        ref_stop = _deploy_researched_tmf_strategy(h2, name='Switch Stop', kind=HoldingKind.CUSTOM, min_days=0, max_days=5)
        _enable_and_resume_automatic(h2)
        lot_stop = _open_managed_position(h2, ref_stop, entry_price=D('20000'), stop_price=D('19950'))
        self.assertTrue(h2.save_fees(tmf=22).accepted)
        h2.seal_day(day1, price=D('20000'))
        h2.clock.value = taipei(day2, 9, 15)
        h2.sdk.price = 19940  # breaches stop right when rate switches while paused!
        h2.refresh()
        self.assertEqual(h2.engine.fees.futures_fee_per_contract, D('22'))
        self.assertTrue(h2.engine.state.automatic.auto_paused)
        before_stop = len(h2.sdk.trades)
        h2.bundle.pump()
        self.assertEqual(len(h2.sdk.trades), before_stop + 1)
        self.assertTrue(h2.engine.state.orders[-1].plan.reduce_only)
        self.assertEqual(h2.engine.state.orders[-1].plan.exit_lot_id, lot_stop.lot_id)

        # 4) Confirm forced exit (max_days reached) right at the moment the rate switches (before owner resumes)!
        h3 = FeeHarness(self, taipei(day1, 9, 30))
        _setup_futures_book(h3)
        ref_force = _deploy_researched_tmf_strategy(h3, name='Switch Forced', kind=HoldingKind.CUSTOM, min_days=0, max_days=1)
        _enable_and_resume_automatic(h3)
        lot_force = _open_managed_position(h3, ref_force, entry_price=D('20000'), stop_price=D('19950'))
        self.assertTrue(h3.save_fees(tmf=22).accepted)
        h3.seal_day(day1, price=D('20000'))
        h3.clock.value = taipei(day2, 13, 35)
        h3.sdk.price = 20000
        h3.refresh()
        self.assertEqual(h3.engine.fees.futures_fee_per_contract, D('22'))
        self.assertTrue(h3.engine.state.automatic.auto_paused)
        before_force = len(h3.sdk.trades)
        h3.bundle.pump()
        self.assertEqual(len(h3.sdk.trades), before_force + 1)
        self.assertTrue(h3.engine.state.orders[-1].plan.reduce_only)
        self.assertEqual(h3.engine.state.orders[-1].plan.exit_lot_id, lot_force.lot_id)

    def test_point4_midnight_civil_switch_keeps_old_day_valuation_close_and_protective_exit(self):
        day1 = date(2026, 11, 2)
        day2 = date(2026, 11, 3)

        h = FeeHarness(self, taipei(day1, 9, 30))
        _setup_futures_book(h)
        ref = _deploy_researched_tmf_strategy(h, name='Midnight Hold', kind=HoldingKind.CUSTOM, min_days=0, max_days=5)
        _enable_and_resume_automatic(h)
        lot = _open_managed_position(h, ref, entry_price=D('20000'), stop_price=D('19950'))

        # Capture ClosingQuote at Day 1 close while holding back post-close observation so Day 1 seals AFTER midnight.
        session1 = calendar_for_instrument(h.calendar, h.spec).day_session(day1)
        h.sdk.price = 20010
        h.clock.value = session1.closes_at
        h.refresh()
        bar1 = LiveBar(h.spec.instrument_id, session1.opens_at, session1.closes_at, day1, 'DAY', D('20010'), D('20010'), D('20010'), D('20010'), 10, final=True)
        with h.engine.lock:
            obs = h.engine.manual_observations[h.alias]
            h.engine.manual_observations[h.alias] = replace(obs, as_of=session1.closes_at - timedelta(seconds=10))
        daily_closes.observe_daily_closes(h.engine, (bar1,))
        self.assertEqual(len(h.engine.state.daily_closing_quotes), 1)
        self.assertEqual(len(h.engine.state.daily_account_closes), 0)

        # Schedule Day 2 fee TMF 30 -> 15 on Day 1 evening.
        h.clock.value = taipei(day1, 15, 0)
        self.assertTrue(h.save_fees(tmf=15).accepted)

        old_fees = FeeSchedule.taiwan(futures_fee_per_contract=D('30'))
        new_fees = FeeSchedule.taiwan(futures_fee_per_contract=D('15'))

        # Cross midnight to Day 2 00:05 Taipei: civil date is Day 2, but Day 2 session hasn't opened -> ledger day is STILL Day 1!
        h.clock.value = taipei(day2, 0, 5)
        h.sdk.price = 20010
        service_before = h.bundle.manual_runtime.service
        h.refresh()
        self.assertIsNot(h.bundle.manual_runtime.service, service_before)
        self.assertEqual(h.engine.fees, new_fees)
        self.assertEqual(h.engine.state.trading_day, day1)

        # 1) Day's result BEFORE new session opens MUST still use Day 1's OLD rate (TMF=30), not Day 2's new rate (TMF=15)!
        #    Verify live unrealized valuation, account_net_mark, total_mark, AND NoticeReader._point before Day 2 opens.
        q = Quote(
            h.spec.instrument_id,
            D('20009'),
            D('20011'),
            D('20010'),
            h.clock.now(),
            h.clock.now(),
            day1,
            'NIGHT',
            source='LOCAL_SIMULATED',
            quality='VERIFIED',
        )
        h.engine.remember_quote(q)
        expected_old_liq = liquidation_value(h.spec, lot, q, old_fees)
        wrong_new_liq = liquidation_value(h.spec, lot, q, new_fees)
        self.assertNotEqual(expected_old_liq, wrong_new_liq)
        self.assertEqual(unrealized_liquidation(h.engine, lot), expected_old_liq)
        entry_cost = next(o.costs for o in h.engine.state.orders if o.order_id == lot.lot_id)
        self.assertEqual(account_net_mark(h.engine, h.alias), lot.realized_pnl + expected_old_liq - entry_cost)
        self.assertEqual(total_mark(h.engine), h.engine.state.realized_pnl + expected_old_liq)
        notice_point = NoticeReader._point(h.engine, h.engine.state, h.engine.strategy(ref), 'BROKER_SIMULATION', lambda _lot: q)
        self.assertIsNotNone(notice_point)
        self.assertEqual(notice_point.unrealized, expected_old_liq)
        self.assertEqual(notice_point.equity, lot.realized_pnl + expected_old_liq - entry_cost)

        # 2) Close sealed after midnight MUST use Day 1's OLD rate (TMF=30)!
        daily_closes.observe_daily_closes(h.engine, ())
        self.assertEqual(len(h.engine.state.daily_account_closes), 1)
        close1 = h.engine.state.daily_account_closes[0]
        self.assertEqual(close1.trade_date, day1)
        self.assertEqual(close1.fee_fingerprint, fee_fingerprint(old_fees))
        mark_quote = h.engine.state.daily_closing_quotes[0].quote
        expected_close_pnl = lot.realized_pnl + liquidation_value(h.spec, lot, mark_quote, old_fees) - entry_cost
        self.assertEqual(close1.net_pnl, expected_close_pnl)

        # 3) Once Day 2 session opens (trading_day advances to Day 2), valuation switches to Day 2's NEW rate (TMF=15),
        #    AND the midnight rebuild never lost the open lot or its protective stop exit!
        h.clock.value = taipei(day2, 9, 5)
        h.sdk.price = 20010
        h.refresh()
        synchronize_session(h.engine)
        self.assertEqual(h.engine.state.trading_day, day2)
        q2 = h.engine.quotes[h.spec.instrument_id]
        self.assertEqual(unrealized_liquidation(h.engine, lot), liquidation_value(h.spec, lot, q2, new_fees))

        # Breach protective stop after midnight rebuild (while still paused!) -> protective stop exit MUST fire!
        before_stop = len(h.sdk.trades)
        h.sdk.price = 19940
        h.clock.value += timedelta(seconds=5)
        h.refresh()
        h.bundle.pump()
        self.assertEqual(len(h.sdk.trades), before_stop + 1)
        self.assertTrue(h.engine.state.orders[-1].plan.reduce_only)
        self.assertEqual(h.engine.state.orders[-1].plan.exit_lot_id, lot.lot_id)

    def test_point5_timeline_only_change_updates_in_place_without_rebuild_or_pause(self):
        day1 = date(2026, 11, 2)
        day2 = date(2026, 11, 3)

        h = FeeHarness(self, taipei(day1, 9, 30))
        h.enable_book_and_strategy()
        # Leave engine actively running (stopped=False, auto_paused=False) to verify no spurious pause!
        with h.engine.lock:
            h.engine._persist(
                'test_running_state',
                replace(h.engine.state, stopped=False, automatic=replace(h.engine.state.automatic, auto_paused=False, reasons=())),
            )

        manual = h.bundle.manual_runtime
        owner = h.bundle.sinopac_connection
        service_before = manual.service
        adapter_before = manual.adapter
        timeline_before = h.engine.fee_timeline

        # 5A: Pending added -> owner.snapshot() updates pending/timeline WITHOUT bumping revision;
        #     refresh() hits _renew_facts and updates engine.fee_timeline under engine.lock
        #     WITHOUT rebuilding service/adapter and WITHOUT stopping or pausing trading!
        owner.maintenance.save_maintenance(
            key_ref=owner.configuration.key_ref,
            expires_on=owner.configuration.api_key_expires_on,
            settings=StockMaintenanceSettings(tmf_fee_per_contract=D('24')),
            today=day1,
            calendar=h.calendar,
            ledger_probe=LedgerFeeProbe(loaded=True, has_activity=True, trading_day=day1),
        )
        owner.snapshot()
        h.refresh()
        self.assertIs(manual.service, service_before)
        self.assertIs(manual.adapter, adapter_before)
        self.assertIsNot(h.engine.fee_timeline, timeline_before)
        self.assertEqual(h.engine.fee_timeline.pending_after(day1).tmf_fee_per_contract, D('24'))
        self.assertFalse(h.engine.state.stopped)
        self.assertFalse(h.engine.state.automatic.auto_paused)

        # Cancel pending via real UI cancel command -> STILL updates in place via _renew_facts, NO rebuild, NO pause!
        self.assertTrue(h.cancel_pending().accepted)
        h.refresh()
        self.assertIs(manual.service, service_before)
        self.assertIs(manual.adapter, adapter_before)
        self.assertIsNone(h.engine.fee_timeline.pending_after(day1))
        self.assertFalse(h.engine.state.stopped)
        self.assertFalse(h.engine.state.automatic.auto_paused)

        # 5B: Even if _materialize itself runs for a timeline-only change (same active fees),
        #     _materialize MUST NOT emit fee_schedule_activated or set auto_paused!
        owner.maintenance.save_maintenance(
            key_ref=owner.configuration.key_ref,
            expires_on=owner.configuration.api_key_expires_on,
            settings=StockMaintenanceSettings(tmf_fee_per_contract=D('22')),
            today=day1,
            calendar=h.calendar,
            ledger_probe=LedgerFeeProbe(loaded=True, has_activity=True, trading_day=day1),
        )
        owner.snapshot()
        view, selected, shared = manual._accepted()
        stamp = (view.generation, view.revision, selected, shared)
        manual._materialize(stamp, manual._resources(selected))
        self.assertEqual(h.engine.fees.futures_fee_per_contract, D('30'))
        self.assertEqual(h.engine.fee_timeline.pending_after(day1).tmf_fee_per_contract, D('22'))
        self.assertFalse(h.engine.state.automatic.auto_paused)
        self.assertNotIn('fee_schedule_activated', h.engine.state.events)

        # Reset running state and advance to Day 2 -> active fees REALLY change (30 -> 22) -> rebuilds & pauses!
        with h.engine.lock:
            h.engine._persist(
                'test_running_before_day2',
                replace(h.engine.state, stopped=False, automatic=replace(h.engine.state.automatic, auto_paused=False, reasons=())),
            )
        service_day1 = manual.service
        h.clock.value = taipei(day2, 9, 5)
        h.refresh()
        self.assertIsNot(manual.service, service_day1)
        self.assertEqual(h.engine.fees.futures_fee_per_contract, D('22'))
        self.assertTrue(h.engine.state.stopped)
        self.assertTrue(h.engine.state.automatic.auto_paused)
        self.assertIn('fee_schedule_activated', h.engine.state.events)


if __name__ == '__main__':
    unittest.main()
