from dataclasses import replace
from decimal import Decimal as D
import unittest

import test_official_daily_research as daily
from quantlab.trading.application.research import research
from quantlab.trading.domain.models import Side


class ReviewFindings(unittest.TestCase):
    def test_scheduled_exit_with_intraday_stop_cannot_reenter_at_open(self):
        c = daily.OfficialDailyResearchTests()
        c.setUp()
        spec = c.engine.catalog.instruments[1]
        record = replace(c.record, form=replace(c.record.form, market=spec.market, instrument_id=spec.instrument_id, direction=Side.SELL))
        bars = list(c.raw)
        bars[11] = replace(bars[11], high=D(111))
        result = research(record, spec, c.calendar, tuple(bars), c.engine.fees)
        self.assertEqual(result.stop_count, 1)
        self.assertEqual([(t.entry_index, t.exit_index) for t in result.trades], [(1, 11), (12, 22), (22, 32)])

    def test_split_and_dividend_preserve_full_range(self):
        from types import SimpleNamespace
        from unittest.mock import Mock, patch
        from quantlab.trading.runtime import build

        c = daily.OfficialDailyResearchTests()
        c.setUp()
        bar = replace(c.raw[0], open=D(100), close=D(104), high=D(110), low=D(94))
        action = SimpleNamespace(effective_at=bar.opened_at, cash_per_old_unit=D(2), quantity_ratio=D(2))
        job = SimpleNamespace(status='APPLIED', instrument_id=c.spec.instrument_id, old_spec=c.spec, new_spec=c.spec, action=action)
        engine = Mock(calendar=c.calendar, catalog=type(c.engine.catalog)((c.spec,)))
        engine.state.trading_day = c.days[0]
        engine.state.corporate_actions = (job,)
        engine.quote_count = 0
        with patch.object(build, 'synthetic_history', return_value={c.spec.instrument_id: (bar,)}):
            build.SimulationControl(c.engine.clock, {}, None).rebuild_history(engine)
        adjusted = engine.history[c.spec.instrument_id][0]
        self.assertEqual((adjusted.open, adjusted.high, adjusted.low, adjusted.close), (49, 54, 46, 51))

    def test_restart_note_and_action_match_strategy_state(self):
        import test_m2_strategy_management as management
        from desktop_app.features.trading.strategy_research_feedback import research_summary_text

        c = management.StrategyManagementTests()
        c.setUp()
        ref = c.deploy()
        record = c.engine.strategy(ref)
        c.engine.research_stop_counts.clear()
        for state in ('ACTIVE', 'DISABLED', 'RETIRED', 'RESEARCHED', 'RULE_VALID'):
            with self.subTest(state=state):
                c.engine.state = replace(c.engine.state, strategies=(replace(record, state=state),))
                text = research_summary_text(c.facade.snapshot().strategies[0])
                self.assertEqual('請重新執行研究' in text, state in ('RULE_VALID', 'RESEARCHED'))
                self.assertIn('以 1 張／1 口計算', text)

    def test_pending_stop_only_for_blocked_protection(self):
        import test_review_pr6_display as display

        c = display.Display()
        c.setUpClass()
        c.setUp()
        self.addCleanup(c.doCleanups)
        c.fill()
        state = c.case.facade.snapshot()
        lot = state.positions[0]
        for protection, quantity in (('UNPROTECTED', 0), ('LOCAL_DAY_ONLY', lot.quantity), ('EXIT_BLOCKED', 0)):
            with self.subTest(protection=protection):
                item = replace(lot, protection=protection, sellable_quantity=quantity)
                table = c.window(replace(state, positions=(item,))).positions
                text = ' '.join(table.item(0, i).text() for i in range(table.columnCount()))
                self.assertIn('可賣日 2026-10-27', text)
                self.assertEqual('停損尚未生效' in text, protection == 'EXIT_BLOCKED')

    def test_blocked_sale_toasts_once_without_simultaneous_exit_advice(self):
        import test_m12_notices as notices
        from desktop_app.features.trading.notice_feed import ToastRules, entry_text

        folder = notices.Folder()
        folder.setUp()
        self.addCleanup(folder.doCleanups)
        rules = ToastRules(notices.at())
        exits = (('TWSE:2330 2026-10-27', 'EXIT_UNSENT'),)
        now = folder.run_from(notices.at(), 20, exits=exits)
        rows = folder.shown('EXIT_UNSENT')
        (first,) = rules.take(rows)
        self.assertIn('未到可賣日 2026-10-27', first.body)
        with self.subTest('advice'):
            self.assertNotIn('程式可能同時送單', entry_text(rows[0]))
            self.assertNotIn('程式可能同時送單', first.body)
        folder.run_from(now, 1200, step=10, exits=exits)
        self.assertEqual(rules.take(folder.shown('EXIT_UNSENT')), ())

    def test_intraday_lot_requires_confirmation_and_current_capability(self):
        import test_review_pr6_display as display
        from quantlab.trading.application.manual_book import lot_sellable_day
        from quantlab.trading.domain.models import HoldingKind, HoldingPolicy

        c = display.Display()
        c.setUp()
        c.fill()
        engine = c.engine
        lot = replace(engine.state.positions[0], policy=HoldingPolicy(HoldingKind.INTRADAY, 0, 0))
        record = engine.state.strategies[0]
        confirmed = replace(record.parameters, stock_intraday_enabled=True, stock_intraday_confirmed=True)
        broker = c.case.broker
        for parameters, capable, expected in (
            (None, True, '2026-10-27'),
            (replace(confirmed, stock_intraday_confirmed=False), True, '2026-10-27'),
            (confirmed, False, '2026-10-27'),
            (confirmed, True, ''),
        ):
            with self.subTest(parameters=parameters, capable=capable):
                broker.capabilities = replace(broker.capabilities, day_trade=capable)
                state = replace(engine.state, strategies=(replace(record, policy=lot.policy, parameters=parameters),), positions=(lot,))
                self.assertEqual(lot_sellable_day(engine, state, lot), expected)

    def test_unconfirmed_intraday_activation_shows_sale_rule(self):
        from unittest.mock import patch
        import test_review_pr6_display as display
        from quantlab.trading.domain.models import HoldingKind

        c = display.Display()
        c.setUpClass()
        c.setUp()
        self.addCleanup(c.doCleanups)
        c.case.research(c.case.create())
        state = c.case.facade.snapshot()
        s = state.strategies[0]
        for params in (None, replace(s.parameters, stock_intraday_enabled=True, stock_intraday_confirmed=False)):
            with self.subTest(parameters=params):
                strategy = replace(s, holding_kind=HoldingKind.INTRADAY, parameters=params, max_days=0)
                w = c.window(replace(state, strategies=(strategy,)))
                with patch.object(w, '_confirm', return_value=False) as confirm:
                    w.deploy_selected()
                self.assertIn('可賣日', confirm.call_args.args[0])
