"""An engine fault on the real window: it writes no event, so only the facts of the state can tell (M12-D)."""

from dataclasses import replace
import unittest
from unittest.mock import patch

from PySide6.QtWidgets import QLabel, QToolButton

from desktop_app.features.trading import conclusion, labels
from desktop_app.features.trading.manual_presenter import reason_text, reasons_text
from desktop_app.strings.catalog import ui_text
from quantlab.trading.application.contracts import AutomaticView, ManualTradingView
from quantlab.trading.application.errors import ERROR_TABLE
from quantlab.trading.domain.models import Environment
from tests import test_ux2_conclusion as facts
from tests import test_ux2_shell as shell

FAULT = ERROR_TABLE['engine_fault']
FAULT_FACTS = dict(
    engine_state='STOPPED',
    reconciliation_verified=False,
    issues=(FAULT.explanation,),
    automatic=AutomaticView('PAUSED_WAITING_RESUME', ('engine_fault',)),
)


class FaultOnTheWindowTests(unittest.TestCase):
    setUpClass = classmethod(shell.ShellTests.setUpClass.__func__)
    setUp, tearDown = shell.ShellTests.setUp, shell.ShellTests.tearDown
    drain, apply = shell.ShellTests.drain, shell.ShellTests.apply
    ready, widget = shell.ShellTests.ready, shell.ShellTests.widget

    def fault(self, **changes):
        """The next reading of the same ledger version, as the engine derives it."""
        state = self.window.state
        positions = tuple(replace(row, protection='UNPROTECTED') for row in state.positions)
        self.facade.state = replace(state, positions=positions, **{**FAULT_FACTS, **changes})
        self.window.apply_state(self.facade.state)
        self.app.processEvents()

    def protection(self):
        table = self.window.positions
        column = next(index for index in range(table.columnCount()) if table.horizontalHeaderItem(index).text() == ui_text('m2t.protection'))
        return [table.item(row, column).text() for row in range(table.rowCount())]

    def pending(self):
        details = self.window.dashboard.issue_details
        return [details.item(index).text() for index in range(details.count())]

    def test_a_fault_at_the_same_version_reaches_every_place_and_names_the_restart(self):
        for name, extra in (('alone', {}), ('with a new quote', dict(market_revision=99))):
            with self.subTest(name):
                self.ready(positions=(facts.position(),), market_revision=1)
                light = self.window.dashboard.lights['engine']
                self.assertEqual((light.property('level'), self.protection()), ('live', [ui_text('v2.protect_day')]))
                self.assertEqual(self.pending(), [])

                self.fault(**extra)

                self.assertEqual(light.property('level'), 'red')
                self.assertEqual(light.text(), '引擎故障，全部停止')
                self.assertIn('引擎 故障，全部停止', self.window.context.text())
                everything = light.text() + self.window.context.text() + self.window.dashboard.red_summary.text()
                self.assertNotIn(ui_text('v2.engine_stopped'), everything, 'that would mean that the exits go on')
                self.assertEqual(self.protection(), ['目前沒有保護'])
                bar = self.window.overview_conclusion
                self.assertEqual((bar.kind(), bar.sentence.text()), ('emergency', FAULT.explanation))
                self.assertTrue(bar.prepare.isHidden(), 'the preparation would only answer with the same fault')
                self.assertEqual(self.pending()[0], FAULT.explanation + '\n' + ui_text('ux2.next_step').format(FAULT.action))
                self.assertFalse([text for text in self.pending() if ui_text('ux2.item.stopped_prepare') in text])
                self.assertEqual(self.widget('trading_compact_context', QToolButton).text(), ui_text('ux2.badge.pending').format(len(self.pending())))
                header = self.window.automatic_controls.header.text()
                self.assertEqual(header, '引擎故障，全部停止')
                self.assertNotIn(ui_text('u4.paused'), self.widget('trading_automatic_status', QLabel).text())
                self.assertIn(FAULT.explanation, self.window.notice.text())
                self.assertIn('STOPPED', self.window.diagnostics.text())

    def test_each_fact_alone_is_drawn_at_the_same_version(self):
        for name, change, seen in (
            ('engine', dict(engine_state='STOPPED'), lambda: self.window.dashboard.lights['engine'].property('level') == 'red'),
            ('reconciliation', dict(reconciliation_verified=False), lambda: self.window.dashboard.lights['reconciliation'].property('level') == 'red'),
            ('issues', dict(issues=('一件事',)), lambda: self.window.dashboard.issue_details.property('overviewLevel') == 'red'),
            ('protection', dict(positions=(facts.position(protection='UNPROTECTED'),)), lambda: self.protection() == ['目前沒有保護']),
        ):
            for revision in (1, 2):
                with self.subTest(name, revision=revision):
                    state = self.ready(positions=(facts.position(),), market_revision=1)
                    self.assertFalse(seen())
                    self.window.apply_state(replace(state, market_revision=revision, **change))
                    self.assertTrue(seen())

    def test_the_same_reading_again_draws_nothing_again(self):
        """The state is read every second; drawing all of it each time would take the scroll position and the selection away."""
        state = self.ready(positions=(facts.position(),), market_revision=1)
        with patch.object(self.window.dashboard, 'render') as drawn, patch('desktop_app.features.trading.window.render_tables') as tables:
            for revision in (1, 1, 2, 3):
                self.window.apply_state(replace(state, market_revision=revision))
            self.assertEqual((drawn.call_count, tables.call_count), (0, 0))
            self.window.apply_state(replace(state, market_revision=3, **FAULT_FACTS))
            self.assertEqual((drawn.call_count, tables.call_count), (1, 1))

    def test_a_protection_of_a_later_version_is_not_shown_as_a_code_in_the_table(self):
        with self.assertLogs(labels.__name__, 'WARNING'):
            self.ready(positions=(facts.position(protection='PROTECTION_FROM_LATER'),))
        self.assertEqual(self.protection(), [ui_text('ux2.unknown_state')])

    def test_the_status_line_drops_the_advice_of_the_older_reasons(self):
        self.ready()
        reasons = ('engine_fault', 'research_model_daily_loss_limit', 'daily_baseline_required')
        self.fault(automatic=AutomaticView('PAUSED_WAITING_RESUME', reasons))
        for text in (self.window.automatic_controls.header.toolTip(), self.widget('trading_automatic_status', QLabel).text()):
            self.assertIn(FAULT.action, text)
            self.assertNotIn('保護', text)

    def test_the_local_light_names_the_fault_too(self):
        self.ready(environment=Environment.LOCAL)
        self.fault()
        self.assertEqual(self.window.dashboard.lights['engine'].text(), '引擎故障，全部停止')
        self.assertIn('故障', self.window.automatic_controls.header.text())

    def test_the_fault_leaves_the_screen_with_a_restarted_engine(self):
        self.ready(positions=(facts.position(),))
        self.fault()
        self.ready(positions=(facts.position(),))
        self.assertEqual((self.window.overview_conclusion.kind(), self.protection()), ('ready', [ui_text('v2.protect_day')]))


class FaultWordsTests(unittest.TestCase):
    def test_the_local_engine_does_not_send_anybody_to_a_broker(self):
        result = facts.answer(facts.state(environment=Environment.LOCAL, **FAULT_FACTS))
        self.assertEqual((result.kind, result.text, result.items[0].impact), ('pending', FAULT.explanation, FAULT.explanation))
        self.assertNotIn('券商', ''.join(item.text for item in result.items))
        self.assertIn('重新啟動', result.items[0].next_step)

    def test_other_open_facts_stay_listed_after_the_fault(self):
        lost = facts.state(**{**FAULT_FACTS, 'market_connection': 'DISCONNECTED'})
        result = facts.answer(lost)
        self.assertEqual((result.kind, result.action, result.prepare), ('pending', 'pending', False))
        self.assertEqual(result.items[0].impact, FAULT.explanation)
        self.assertIn(ui_text('ux2.item.market'), [item.impact for item in result.items])

    def test_no_other_item_contradicts_the_fault(self):
        """Whatever else was open: nothing after the first item may promise an exit or ask for a step before the restart."""
        others = tuple(text.explanation for code, text in ERROR_TABLE.items() if code != 'engine_fault')
        held = (facts.position(),)
        result = facts.answer(facts.state(**{**FAULT_FACTS, 'issues': (*others, FAULT.explanation), 'positions': held, 'market_connection': 'DISCONNECTED'}))
        self.assertEqual((result.items[0].impact, result.items[0].next_step), (FAULT.explanation, FAULT.action))
        self.assertGreater(len(result.items), 100)
        self.assertEqual({item.next_step for item in result.items[1:]}, {''})
        for item in result.items[1:]:
            for promise in ('獨立核對', '照常', '保護性出場'):
                self.assertNotIn(promise, item.text)

    def test_the_status_line_calls_only_a_fault_a_fault(self):
        self.assertEqual(conclusion.automatic_status(facts.PAUSED), (ui_text('u4.paused'), ui_text('ux2.short.paused')))
        self.assertEqual(conclusion.automatic_status(FAULT_FACTS['automatic']), ('引擎故障，全部停止', '故障'))

    def test_the_manual_page_names_the_fault_and_nothing_that_cannot_help(self):
        self.assertNotEqual(reason_text('engine_fault'), ui_text('m2m.not_ready'))
        self.assertIn('重新啟動', reason_text('engine_fault'))
        view = ManualTradingView(reasons=('engine_fault', 'manual_test_required', 'risk_rejected'))
        self.assertEqual(reasons_text(view), reason_text('engine_fault'))
        self.assertIn(reason_text('risk_rejected'), reasons_text(replace(view, reasons=('manual_test_required', 'risk_rejected'))))

    def test_every_protection_the_engine_reports_has_words_and_an_unknown_one_is_logged(self):
        for code in ('UNPROTECTED', 'LOCAL_DAY_ONLY', 'EXIT_BLOCKED', 'PROTECTED_WHEN_ENGINE_RUNNING'):
            with self.subTest(code):
                self.assertFalse(labels.protection_label(code).isascii())
                self.assertNotEqual(labels.protection_label(code), ui_text('ux2.unknown_state'))
        with self.assertLogs(labels.__name__, 'WARNING') as logged:
            for _ in range(3):
                self.assertEqual(labels.protection_label('A_NEW_PROTECTION'), ui_text('ux2.unknown_state'))
        self.assertEqual(len(logged.output), 1)
        self.assertIn('A_NEW_PROTECTION', logged.output[0])


if __name__ == '__main__':
    unittest.main()
