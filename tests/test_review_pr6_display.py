from dataclasses import replace
from datetime import date
from decimal import Decimal as D
import json
from unittest.mock import patch
import unittest

import test_m2_strategy_management as management
import test_m12_notice_reader as reader
import test_m12_notices as notices
import test_trading_ui as ui
from desktop_app.features.trading.notice_feed import entry_text
from desktop_app.features.trading.wizard import StrategyWizard
from quantlab.trading.application.contracts import UiAction
from quantlab.trading.application.manual_book import ManualAcquisition
from quantlab.trading.application.workflows import observe_risk
from quantlab.trading.domain.models import HoldingKind, Market, Quote


class Display(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        ui.TradingUiTests.setUpClass()

    def setUp(self):
        self.case = c = management.StrategyManagementTests()
        c.setUp()
        self.engine = c.engine

    def window(self, state):
        t = ui.TradingUiTests()
        t.setUp()
        self.addCleanup(t.tearDown)
        w = t.window
        w.apply_state(replace(state, version=100))
        w.strategies.selectRow(0)
        return w

    def test_create_activate_and_daily_summary(self):
        c = self.case
        ref = c.command(
            UiAction.CREATE_TYPED_STRATEGY,
            strategy=replace(c.form(), holding_kind=HoldingKind.CUSTOM, min_days=0, max_days=1),
            strategy_parameters=c.parameters(),
        ).reference
        c.research(ref)
        e = self.engine
        e.calendar = replace(e.calendar, sessions=tuple(s for s in e.calendar.sessions if s.trade_date != date(2026, 10, 26)))
        state = c.facade.snapshot()
        wizard = StrategyWizard(state)
        self.addCleanup(wizard.close)
        wizard._summary()
        w = self.window(state)
        with patch.object(w, '_confirm', return_value=False) as confirm:
            w.deploy_selected()
        activation = confirm.call_args.args[0]
        for text in (wizard.summary.text(), activation):
            self.assertIn('2026-10-28', text)
            self.assertIn('停損與到期出場都不會送單', text)
        self.assertIn('最長持有 1 天', activation)
        self.assertIn('最早出場日', activation)

    def test_research_panel(self):
        c = self.case
        c.research(c.create())
        w = self.window(c.facade.snapshot())
        text = w.strategy_controls.research_details.text()
        self.assertIn('停損次數', text)
        self.assertIn('以 1 張／1 口計算', text)

    def test_stops_stay_out_of_ledger_after_activation_and_fill(self):
        c = self.case
        ref = c.deploy(stop_fraction=D('.01'))
        order = c.submit(ref)
        c.broker.fill(order, 1000, D('10'), fee=D('1'))
        management.poll_events(self.engine)
        observe_risk(self.engine)
        self.assertTrue(self.engine.state.positions and self.engine.state.orders and self.engine.state.daily_pnl)
        self.assertGreater(int(c.facade.snapshot().strategies[0].research_summary), 0)
        blob = json.loads(self.engine.strategy(ref).research_blob)
        self.assertEqual(
            set(blob['fields']),
            {
                'strategy_id',
                'version',
                'dataset_id',
                'producer',
                'partition',
                'net_pnl',
                'costs',
                'drawdown',
                'trades',
                'observations',
                'fingerprint',
                'producer_profile',
                'source_digest',
            },
        )
        for event in self.engine.journal.replay():
            self.assertNotIn('stop_count', event.payload)
            self.assertNotIn('CompletedBar', event.payload)

    def test_count_and_restart_message(self):
        c = self.case
        ref = c.create(stop_fraction=D('.01'))
        c.research(ref)
        state = c.facade.snapshot()
        count = int(state.strategies[0].research_summary)
        self.assertGreater(count, 0)
        self.assertIn(f'停損次數：{count} 次', self.window(state).strategy_controls.research_details.text())
        restarted = management.StrategyManagementTests()
        with patch.object(management, 'GuardJournal', return_value=self.engine.journal):
            restarted.setUp()
        text = self.window(restarted.facade.snapshot()).strategy_controls.research_details.text()
        self.assertIn('請重新執行研究以查看停損次數', text)
        restarted.command(UiAction.RESEARCH, target_id=ref)
        self.assertEqual(restarted.facade.snapshot().strategies[0].research_summary, str(count))

    def test_zero_stops_is_a_known_count(self):
        c = self.case
        c.research(c.create(stop_fraction=D('.20')))
        text = self.window(c.facade.snapshot()).strategy_controls.research_details.text()
        self.assertIn('停損次數：0 次', text)

    def fill(self):
        c = self.case
        order = c.submit(c.deploy())
        c.broker.fill(order, 1000, D('10'), fee=D('0'))
        management.poll_events(self.engine)
        lot = self.engine.state.positions[0]
        self.engine.state = replace(
            self.engine.state,
            positions=(replace(lot, sellable_quantity=0),),
            manual_acquisitions=(ManualAcquisition(lot.lot_id, 'fill', 1000, date(2026, 10, 27)),),
        )

    def test_positions(self):
        self.fill()
        e = self.engine
        for day in (23, 26, 27):
            e.state = replace(e.state, trading_day=date(2026, 10, day))
            table = self.window(self.case.facade.snapshot()).positions
            text = ' '.join(table.item(0, i).text() for i in range(table.columnCount()))
            self.assertIn('可賣日 2026-10-27', text)
            self.assertEqual('停損尚未生效' in text, day != 27)

    def test_notice_and_no_resend(self):
        self.fill()
        e = self.engine
        day = date(2026, 10, 26)
        now = e.calendar.day_session(day).opens_at
        e.clock.value = now
        e.state = replace(e.state, trading_day=day)
        program = reader.Program()
        self.addCleanup(program.doCleanups)
        program.setUp()
        for _ in range(2):
            e.quote(Quote('TWSE:2330', D('9.90'), D('9.90'), D('9.90'), now, now, day))
        self.assertEqual(len(e.state.orders), 1)
        exits, _, known = program.reader._exits(e, e.state)
        self.assertTrue(known)
        folder = notices.Folder()
        self.addCleanup(folder.doCleanups)
        folder.setUp()
        folder.run_from(notices.at(), 60, exits=exits)
        rows = folder.shown('EXIT_UNSENT')
        self.assertEqual(len(rows), 1)
        text = entry_text(rows[0])
        self.assertIn('2026-10-27', text)
        self.assertIn('未到可賣日', text)

    def test_exempt_activation(self):
        c = self.case
        c.research(c.create())
        state = c.facade.snapshot()
        s = state.strategies[0]
        for market in (Market.STOCK, Market.INDEX_FUTURE):
            strategy = replace(
                s,
                market=market,
                holding_kind=HoldingKind.INTRADAY,
                parameters=replace(s.parameters, stock_intraday_enabled=True, stock_intraday_confirmed=True),
            )
            w = self.window(replace(state, strategies=(strategy,)))
            with patch.object(w, '_confirm', return_value=False) as confirm:
                w.deploy_selected()
            self.assertNotIn('可賣日', confirm.call_args.args[0])
