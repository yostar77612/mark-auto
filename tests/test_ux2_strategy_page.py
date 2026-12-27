"""UX-2 section 7: the actions of the selected strategy, over every state, environment and engine condition."""

from dataclasses import replace
from decimal import Decimal
import unittest
from unittest.mock import patch

from PySide6.QtCore import Qt
from PySide6.QtGui import QFont, QFontInfo
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from desktop_app.features.trading.wizard import StrategyWizard
from desktop_app.strings.catalog import ui_text
from quantlab.trading.application.context import Catalog
from quantlab.trading.application.contracts import StrategyForm, UiAction
from quantlab.trading.application.state import StrategyRecord
from quantlab.trading.domain.models import Environment, HoldingKind, HoldingPolicy, Market, Side
from tests import test_m2_preflight_runtime as runtime
from tests import test_trading_ui as support
from tests.test_research_model_strategy_ui import _model_strategy

LOCAL, SIMULATED, LIVE = Environment.LOCAL, Environment.BROKER_SIMULATION, Environment.LIVE
ACTIVATE, DISABLE = 'deploy_button', 'disable_strategy_button'
MORE_DISABLE = 'more_disable_strategy_button'
# Not running, yet still part of the opening checks: disabling stays possible, under "more".
STILL_CHECKED = ('DRAFT', 'RULE_VALID', 'RESEARCHED')
LONG_NAME = '台積電波段策略' * 12
OVERFLOW_CANDIDATES = (
    LONG_NAME,
    '台積電波段策略' * 14,
    'W' * 100,
    'M' * 100,
    '@' * 100,
)
SUPPORTED_SIZES = ((1366, 768), (1920, 1080), (910, 512), (600, 500))


class StrategyActionTests(unittest.TestCase):
    setUpClass = classmethod(support.TradingUiTests.setUpClass.__func__)
    tearDown = support.TradingUiTests.tearDown
    drain = support.TradingUiTests.drain

    def setUp(self):
        support.TradingUiTests.setUp(self)
        self.window.resize(1366, 768)
        self.window.navigation.setCurrentRow(1)
        self.app.processEvents()
        self.bar = self.window.strategy_actions

    def apply(self, **values):
        state = replace(self.window.state, version=self.window.state.version + 1, **values)
        self.facade.state = state
        self.window.apply_state(state)
        self.app.processEvents()

    def select(self, environment=LOCAL, **changes):
        strategy = replace(support.state_fixture().strategies[0], allocation=Decimal('60000'), environment=environment, **changes)
        self.apply(environment=environment, strategies=(strategy,), positions=())
        self.window.strategies.selectRow(0)
        self.app.processEvents()
        return strategy

    def shown(self, name):
        return getattr(self.window, name).isVisibleTo(self.window)

    def enabled(self, name):
        return getattr(self.window, name).isEnabled()

    def reason(self):
        return self.bar.reason.text() if self.bar.reason is not None and self.bar.reason.isVisibleTo(self.window) else ''

    def click(self, control):
        self.assertTrue(control.isVisibleTo(self.window) and control.isEnabled(), control.objectName())
        QTest.mouseClick(control, Qt.MouseButton.LeftButton)
        self.drain()

    def unreachable(self):
        self.facade.failure = True
        self.window.refresh()
        self.drain()
        self.window.strategy_controls.follow_engine()
        self.app.processEvents()

    def test_without_a_selection_only_the_two_ways_to_create_are_offered(self):
        for environment in (LOCAL, SIMULATED, LIVE):
            with self.subTest(environment=environment.value):
                self.apply(environment=environment)
                self.window.strategies.clearSelection()
                self.app.processEvents()
                self.assertFalse(self.bar.isVisibleTo(self.window))
                for name in (ACTIVATE, DISABLE, 'go_strategy_research', 'version_button', 'clone_strategy_button', 'delete_strategy_button', 'strategy_step'):
                    self.assertFalse(self.shown(name), name)
                self.assertTrue(self.shown('new_strategy_button'))
                self.assertEqual(self.window.research_model_create.isEnabled(), environment is SIMULATED)

    def test_every_state_shows_one_of_activate_and_disable_and_says_why_it_cannot_run(self):
        research = ui_text('u3.research_needed')
        live = ui_text('m2t.orders_disabled')
        unknown = ui_text('ux2.strategy.unknown_state')
        cannot = lambda why: ui_text('ux2.strategy.cannot_activate').format(why)
        # state, evidence, environment -> control shown, enabled, the words under the controls
        table = (
            ('DRAFT', 'NONE', LOCAL, ACTIVATE, False, cannot(research)),
            ('RULE_VALID', '', LOCAL, ACTIVATE, False, cannot(research)),
            ('RULE_VALID', 'UNRESEARCHED', SIMULATED, ACTIVATE, False, cannot(research)),
            ('RESEARCHED', 'fixture', LOCAL, ACTIVATE, True, ''),
            ('RESEARCHED', 'fixture', SIMULATED, ACTIVATE, True, ''),
            ('RESEARCHED', 'fixture', LIVE, ACTIVATE, False, cannot(live)),
            ('RESEARCHED', '', LOCAL, ACTIVATE, False, cannot(research)),
            ('DISABLED', 'fixture', SIMULATED, ACTIVATE, True, ''),
            ('RETIRED', 'fixture', LOCAL, ACTIVATE, False, cannot(research)),
            ('ACTIVE', 'fixture', LOCAL, DISABLE, True, ''),
            ('ACTIVE', 'fixture', SIMULATED, DISABLE, True, ''),
            ('ACTIVE', 'fixture', LIVE, DISABLE, True, ''),
            ('', 'fixture', LOCAL, DISABLE, True, unknown),
            ('BRAND_NEW', 'fixture', SIMULATED, DISABLE, True, unknown),
        )
        for state, evidence, environment, control, enabled, reason in table:
            with self.subTest(state=state, evidence=evidence, environment=environment.value):
                self.select(environment, state=state, evidence=evidence)
                other = DISABLE if control == ACTIVATE else ACTIVATE
                self.assertEqual((self.shown(control), self.shown(other)), (True, False))
                self.assertEqual((self.enabled(control), self.reason()), (enabled, reason))
                self.assertEqual(self.shown('strategy_step'), False)  # under "more"
                if state in ('', 'BRAND_NEW'):
                    self.assertFalse(self.enabled(ACTIVATE))
                self.assertTrue(self.enabled('go_strategy_research'))
                self.assertFalse(self.shown(MORE_DISABLE))  # folded
                self.click(self.bar.more)
                self.assertEqual(self.shown(MORE_DISABLE), state in STILL_CHECKED)
                if state in STILL_CHECKED:
                    self.assertTrue(self.enabled(MORE_DISABLE))
                self.click(self.bar.more)

    def test_more_holds_the_rest_and_the_step_only_in_the_local_simulation(self):
        for environment in (LOCAL, SIMULATED, LIVE):
            with self.subTest(environment=environment.value):
                self.window.strategies.clearSelection()
                self.select(environment)
                names = (MORE_DISABLE, 'version_button', 'clone_strategy_button', 'delete_strategy_button')
                self.assertEqual([self.shown(name) for name in (*names, 'strategy_step')], [False] * 5)
                self.click(self.bar.more)
                self.assertEqual([self.shown(name) for name in names], [True] * 4)
                self.assertEqual(self.shown('strategy_step'), environment is LOCAL)
                self.assertEqual(self.bar.more.text(), ui_text('ux2.strategy.less'))
                self.click(self.bar.more)
                self.assertFalse(self.shown('delete_strategy_button'))

    def test_a_research_model_outside_the_broker_simulation_and_a_filled_version_say_why(self):
        for environment in (LOCAL, LIVE):
            with self.subTest(environment=environment.value):
                self.window.strategies.clearSelection()
                row = _model_strategy(environment=environment, state='RESEARCHED')
                self.apply(environment=environment, strategies=(row,), positions=())
                self.window.strategies.selectRow(0)
                self.app.processEvents()
                self.click(self.bar.more)
                why = self.window.version_button.toolTip()
                self.assertTrue(why)
                self.assertFalse(self.enabled('version_button'))
                self.assertIn(ui_text('ux2.strategy.cannot_revise').format(why), self.reason())
                self.assertFalse(self.enabled(ACTIVATE))
        self.window.strategies.clearSelection()
        self.apply(environment=LOCAL, strategies=support.state_fixture().strategies, positions=support.state_fixture().positions)
        self.window.strategies.selectRow(0)
        self.app.processEvents()
        self.assertFalse(self.enabled('delete_strategy_button'))
        self.assertNotIn(ui_text('ux2.strategy.cannot_delete'), self.reason())  # not until "more" shows the button
        self.click(self.bar.more)
        self.assertIn(ui_text('ux2.strategy.cannot_delete'), self.reason())

    def test_whatever_disabling_would_change_in_the_opening_checks_has_a_disable_that_can_be_pressed(self):
        fixture = runtime.RuntimePreflightTests('test_client_command_cannot_supply_preflight_facts')
        fixture.setUp()
        unquoted = replace(fixture.stock, instrument_id='TWSE:2454')
        fixture.engine.catalog = Catalog((fixture.stock, fixture.future, unquoted))
        form = StrategyForm(
            'x', Market.STOCK, HoldingKind.SWING, 3, 5, Side.BUY, 'TWSE:2454', 'stock', SIMULATED, Decimal('60000'), Decimal('0.02'), 'MA_CROSS', ''
        )
        policy = HoldingPolicy(HoldingKind.SWING, 3, 5)
        running = StrategyRecord('s0', 1, replace(form, instrument_id=fixture.stock.instrument_id), policy, state='ACTIVE')

        def passes(state):
            # The engine's own opening check, with a quote for the running strategy only.
            rows = (running, StrategyRecord('s1', 1, form, policy, state=state))
            fixture.engine.state = replace(fixture.engine.state, strategies=rows)
            return runtime.sinopac_preflight_facts(fixture.bundle, 'stock').realtime

        states = ('DRAFT', 'RULE_VALID', 'RESEARCHED', 'ACTIVE', 'DISABLED', 'RETIRED', '', 'BRAND_NEW')
        affected = [state for state in states if passes(state) != passes('DISABLED')]
        self.assertEqual(affected, ['DRAFT', 'RULE_VALID', 'RESEARCHED', 'ACTIVE', '', 'BRAND_NEW'])  # the fixture proves something
        for state in affected:
            for readable in (True, False):
                with self.subTest(state=state, readable=readable):
                    self.facade.failure = False
                    self.window.refresh()
                    self.drain()
                    self.window.strategies.clearSelection()
                    self.select(state=state, evidence='fixture')
                    if not readable:
                        self.unreachable()
                    name = DISABLE
                    if not self.shown(name):
                        self.click(self.bar.more)
                        name = MORE_DISABLE
                    sent = len(self.facade.commands)
                    with patch.object(self.window, '_confirm', return_value=True):
                        self.click(getattr(self.window, name))
                    self.assertEqual([command.action for command in self.facade.commands[sent:]], [UiAction.DISABLE_STRATEGY])

    def test_a_filled_version_says_that_disabling_is_left_only_where_it_is(self):
        kept = ui_text('ux2.strategy.kept')
        only_disable = ui_text('ux2.strategy.cannot_delete')
        for state, words in (('DRAFT', only_disable), ('ACTIVE', only_disable), ('DISABLED', kept), ('RETIRED', kept)):
            with self.subTest(state=state):
                self.window.strategies.clearSelection()
                strategy = replace(support.state_fixture().strategies[0], state=state)
                self.apply(strategies=(strategy,), positions=support.state_fixture().positions)
                self.window.strategies.selectRow(0)
                self.app.processEvents()
                self.click(self.bar.more)
                self.assertIn(words, self.reason())
                self.assertNotIn(kept if words == only_disable else only_disable, self.reason())

    def test_a_selection_that_changes_while_the_question_is_open_sends_nothing(self):
        first = replace(support.state_fixture().strategies[0], allocation=Decimal('60000'))
        for name, state in ((ACTIVATE, 'RESEARCHED'), (DISABLE, 'ACTIVE'), (MORE_DISABLE, 'RESEARCHED'), ('delete_strategy_button', 'RESEARCHED')):
            with self.subTest(control=name):
                self.window.strategies.clearSelection()
                self.apply(strategies=(replace(first, state=state), replace(first, strategy_id='strategy-2', state=state)), positions=())
                self.window.strategies.selectRow(0)
                self.app.processEvents()
                if not self.shown(name):
                    self.click(self.bar.more)
                sent = len(self.facade.commands)
                with patch.object(self.window, '_confirm', side_effect=lambda _text: self.window.strategies.selectRow(1) or True):
                    self.click(getattr(self.window, name))
                self.assertEqual((self.facade.commands[sent:], self.window.notice.text().split(' / ')[0]), ([], ui_text('v2.state_conflict')))

    def test_an_unreadable_engine_leaves_only_what_stops_or_navigates(self):
        for state, control in (('RESEARCHED', ACTIVATE), ('ACTIVE', DISABLE)):
            with self.subTest(state=state):
                self.facade.failure = False
                self.window.refresh()
                self.drain()
                self.window.strategies.clearSelection()
                self.select(state=state)
                self.unreachable()
                self.assertIn(ui_text('ux2.strategy.unreachable'), self.reason())
                self.assertEqual(self.enabled(control), control == DISABLE)
                self.assertTrue(self.enabled('go_strategy_research'))
                for name in ('version_button', 'clone_strategy_button', 'delete_strategy_button', 'strategy_step', ACTIVATE):
                    self.assertFalse(self.enabled(name), name)
                self.facade.failure = False
                self.window.refresh()
                self.drain()
                self.window.strategy_controls.follow_engine()
                self.assertEqual(self.reason(), '')
                self.assertTrue(self.enabled(control) and self.enabled('clone_strategy_button') and self.enabled('strategy_step'))

    def test_every_control_does_its_work_when_clicked(self):
        confirmed = patch.object(self.window, '_confirm', return_value=True)
        for name, state, action in (
            (ACTIVATE, 'RESEARCHED', UiAction.DEPLOY),
            (DISABLE, 'ACTIVE', UiAction.DISABLE_STRATEGY),
            ('clone_strategy_button', 'RESEARCHED', UiAction.CLONE_STRATEGY),
            ('delete_strategy_button', 'RESEARCHED', UiAction.DELETE_STRATEGY),
            ('strategy_step', 'RESEARCHED', UiAction.STEP),
        ):
            with self.subTest(control=name), confirmed:
                self.window.strategies.clearSelection()
                self.select(state=state)
                if not self.shown(name):
                    self.click(self.bar.more)
                self.click(getattr(self.window, name))
                self.assertEqual(self.facade.commands[-1].action, action)
        with patch.object(StrategyWizard, 'exec', return_value=0) as wizard:
            self.window.strategies.clearSelection()
            self.select()
            self.click(self.bar.more)
            self.click(self.window.version_button)
            self.click(self.window.new_strategy_button)
        self.assertEqual(wizard.call_count, 2)
        sent = len(self.facade.commands)
        self.click(self.window.go_strategy_research)
        self.assertEqual((self.window.strategy_tabs.currentIndex(), len(self.facade.commands)), (1, sent))
        self.assertIs(self.window.focusWidget(), self.window.research_button)

    def test_the_keyboard_reaches_the_controls_in_reading_order(self):
        self.select(state='RESEARCHED')
        self.click(self.bar.more)
        window = self.window
        chain = [
            window.new_strategy_button,
            window.deploy_button,
            window.go_strategy_research,
            self.bar.more,
            window.more_disable_strategy_button,
            window.version_button,
            window.clone_strategy_button,
            window.strategy_step,
            window.delete_strategy_button,
            window.strategies,
        ]
        chain[0].setFocus()
        reached = [window.focusWidget()]
        for _ in range(len(chain) - 1):
            QTest.keyClick(window.focusWidget(), Qt.Key.Key_Tab)
            reached.append(window.focusWidget())
        self.assertEqual([widget.objectName() for widget in reached], [widget.objectName() for widget in chain])
        QTest.keyClick(window.strategies, Qt.Key.Key_Tab)  # the table does not keep Tab to itself
        self.assertIsNot(window.focusWidget(), window.strategies)
        for widget in chain:
            self.assertTrue(widget.accessibleName(), widget.objectName())

    def test_polling_keeps_the_selection_the_focus_the_open_row_and_the_scroll(self):
        rows = tuple(replace(support.state_fixture().strategies[0], strategy_id=f's{index}', name=f'策略 {index}') for index in range(40))
        self.apply(strategies=rows, positions=())
        self.window.strategies.selectRow(25)
        self.app.processEvents()
        self.click(self.bar.more)
        self.window.clone_strategy_button.setFocus()
        scrolled = self.window.strategies.verticalScrollBar().value()
        page = self.window.pages.widget(1).verticalScrollBar().value()
        for revision in (1, 2):
            self.apply(quote_revision=revision)
            self.apply(strategies=tuple(replace(row, today_pnl=Decimal(revision)) for row in rows))
            self.window.strategy_controls.follow_engine()
        self.assertEqual(self.window.strategies.currentRow(), 25)
        self.assertIs(self.window.focusWidget(), self.window.clone_strategy_button)
        self.assertTrue(self.shown('clone_strategy_button'))
        self.assertEqual((self.window.strategies.verticalScrollBar().value(), self.window.pages.widget(1).verticalScrollBar().value()), (scrolled, page))
        self.window.strategies.selectRow(26)
        self.app.processEvents()
        self.assertFalse(self.shown('clone_strategy_button'))  # another strategy starts folded

    def test_the_name_takes_the_room_left_over_and_a_long_one_is_cut_with_its_whole_text_in_the_tooltip(self):
        table = self.window.strategies
        header = table.horizontalHeader()
        metrics = table.fontMetrics()
        overflow_name = max(OVERFLOW_CANDIDATES, key=metrics.horizontalAdvance)
        self.assertTrue(0 < len(overflow_name) <= 100)
        self.select(name=overflow_name)
        self.window.resize(1920, 1080)
        QApplication.processEvents()
        original_font = table.font()
        stressed_applied = False
        try:
            if table.fontMetrics().horizontalAdvance(overflow_name) <= header.sectionSize(0):
                # Test-only measured font stress when compact headless fonts cannot overflow 1920px within <=100 chars.
                base_px = original_font.pixelSize() if original_font.pixelSize() > 0 else max(1, QFontInfo(original_font).pixelSize())
                for step in range(1, 25):
                    stressed = QFont(original_font)
                    stressed.setPixelSize(base_px + step)
                    table.setFont(stressed)
                    stressed_applied = True
                    self.window.strategy_fit.fit()
                    QApplication.processEvents()
                    if table.fontMetrics().horizontalAdvance(overflow_name) > header.sectionSize(0):
                        break
            for width, height in SUPPORTED_SIZES:
                with self.subTest(size=(width, height)):
                    self.window.resize(width, height)
                    QApplication.processEvents()
                    self.assertEqual(table.horizontalScrollBar().maximum(), 0)
                    self.assertEqual(self.window.pages.widget(1).horizontalScrollBar().maximum(), 0)
                    visible = [column for column in range(table.columnCount()) if not table.isColumnHidden(column)]
                    self.assertEqual(sum(header.sectionSize(column) for column in visible), table.viewport().width())
                    self.assertGreaterEqual(header.sectionSize(0), min(180, table.viewport().width() // 3))
                    if width >= 1366:  # the others are whole and no wider than they need: every spare pixel is the name's
                        for column in visible[1:]:
                            needed = max(header.sectionSizeHint(column), table.sizeHintForColumn(column) + 8)
                            self.assertEqual(header.sectionSize(column), needed, column)
                    item = table.item(0, 0)
                    self.assertEqual(item.toolTip(), overflow_name)
                    self.assertGreater(table.fontMetrics().horizontalAdvance(overflow_name), header.sectionSize(0))
            self.assertEqual(table.textElideMode(), Qt.TextElideMode.ElideRight)
        finally:
            if stressed_applied:
                table.setFont(original_font)
                self.window.strategy_fit.fit()
                QApplication.processEvents()

    def test_default_cjk_name_geometry_and_full_tooltip_hold_at_every_supported_size(self):
        self.select(name=LONG_NAME)
        table = self.window.strategies
        header = table.horizontalHeader()
        for width, height in SUPPORTED_SIZES:
            with self.subTest(size=(width, height)):
                self.window.resize(width, height)
                QApplication.processEvents()
                self.assertEqual(table.horizontalScrollBar().maximum(), 0)
                self.assertEqual(self.window.pages.widget(1).horizontalScrollBar().maximum(), 0)
                visible = [column for column in range(table.columnCount()) if not table.isColumnHidden(column)]
                self.assertEqual(sum(header.sectionSize(column) for column in visible), table.viewport().width())
                self.assertGreaterEqual(header.sectionSize(0), min(180, table.viewport().width() // 3))
                if width >= 1366:
                    for column in visible[1:]:
                        needed = max(header.sectionSizeHint(column), table.sizeHintForColumn(column) + 8)
                        self.assertEqual(header.sectionSize(column), needed, column)
                item = table.item(0, 0)
                self.assertEqual(item.text(), LONG_NAME)
                self.assertEqual(item.toolTip(), LONG_NAME)
        self.assertEqual(table.textElideMode(), Qt.TextElideMode.ElideRight)

    def test_choosing_columns_fits_them_again(self):
        table = self.window.strategies
        self.select()
        for column, action in self.window.strategy_columns.actions.items():
            if column and not action.isChecked():
                action.trigger()
        self.app.processEvents()
        header = table.horizontalHeader()
        self.assertEqual(sum(header.sectionSize(column) for column in range(table.columnCount())), table.viewport().width())
        self.assertEqual(table.horizontalScrollBar().maximum(), 0)


if __name__ == '__main__':
    unittest.main()
