from dataclasses import replace
from datetime import timedelta

from desktop_app.features.trading.notice_feed import what_text
from quantlab.trading.application.codec import MAX_BYTES
from quantlab.trading.application.facade import LocalFacade
from quantlab.trading.domain.notices import CLEAR_FOR, REPEAT_EVERY
from quantlab.trading.runtime.build import create_engine
from tests import test_m12_notice_reader as reader


class LedgerTests(reader.Program):
    def setUp(self):
        super().setUp()
        self.engine = self.bundle.engine = create_engine(self.root / 'local')
        self.addCleanup(self.engine.journal.close)
        self.addCleanup(self.engine.simulation.ledger.close)
        self.facade = LocalFacade(self.engine)

    def check_levels(self, by_count):
        for percent, level in ((29, None), (49, None), (50, 'WARNING'), (75, 'URGENT')):
            if by_count:
                self.engine.state = replace(self.engine.state, event_ids=('a',) * (percent * 100))
            else:
                self.engine.snapshot_bytes = MAX_BYTES * percent // 100 + 1
            self.assertEqual(self.facade.snapshot().ledger_percent, percent)
            self.look()
            notice = self.shown().get('LEDGER_USAGE')
            if level is None:
                self.assertIsNone(notice)
                continue
            self.assertEqual(notice.level, level)
            if level == 'URGENT':
                self.assertIn('只停新倉，出場不受影響', what_text(notice))
            self.now += REPEAT_EVERY + timedelta(seconds=1)
            self.look()
            self.assertEqual(self.shown()['LEDGER_USAGE'].notified_at, notice.notified_at)

    def test_bytes(self):
        self.check_levels(False)

    def test_count(self):
        self.check_levels(True)

    def test_unopened_ledger_neither_clears_nor_realerts(self):
        self.engine.snapshot_bytes = MAX_BYTES // 2
        self.look()
        notice = self.shown()['LEDGER_USAGE']
        self.bundle.engine = None
        self.look()
        self.now += CLEAR_FOR
        self.look()
        disconnected = self.shown()['LEDGER_USAGE']
        self.bundle.engine = self.engine
        self.look()
        self.assertEqual((disconnected.ended_at, self.shown()['LEDGER_USAGE'].notified_at), (None, notice.notified_at))

    def test_estimate_uses_last_twenty_completed_sessions(self):
        from tests import test_trading_application as local

        case = local.ApplicationLifecycleTests()
        case.engine, case.facade = self.engine, self.facade
        self.engine.research_runner = None
        case.command(local.UiAction.RECONCILE)
        case.command(local.UiAction.RESUME)
        case.submit(case.deploy())
        self.engine.snapshot_bytes = MAX_BYTES // 2
        self.assertIsNone(self.facade.snapshot().ledger_days)
        state = self.engine.state
        order = state.orders[0]
        days = [day for day in self.engine.calendar.days if day < state.trading_day]

        def placed(index):
            at = self.engine.calendar.day_session(days[index]).opens_at
            return replace(order, order_id=str(index), plan=replace(order.plan, decision_at=at, deadline=at + timedelta(seconds=30)))

        self.engine.state = replace(state, orders=(placed(-21), placed(-20), placed(-1), order))
        # Four orders used 50%. Two in the last 20 sessions leave 20 days to the 75% cutoff.
        self.assertEqual(self.facade.snapshot().ledger_days, 20)

    def test_settings_show_usage_orders_and_days(self):
        from tests import test_trading_ui as ui

        ui.TradingUiTests.setUpClass()
        case = ui.TradingUiTests()
        case.setUp()
        self.addCleanup(case.tearDown)
        window = case.window
        state = replace(window.state, ledger_percent=50, version=window.state.version + 1)
        window.apply_state(state)
        window.settings_tabs.open('backup')
        self.assertIn('50%', window.ledger_usage.text())
        self.assertIn(f'委託 {len(state.orders)} 筆', window.ledger_usage.text())
        self.assertIn('無法估計', window.ledger_usage.text())
        window.apply_state(replace(state, version=state.version + 1, ledger_days=20))
        self.assertIn('20 個交易日', window.ledger_usage.text())
