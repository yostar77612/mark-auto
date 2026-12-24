"""UX-2 AC3 on the trading page: every control sends what it sent before the redesign, after the same questions.

Recorded against the page before the redesign (commit 2709d335) and unchanged since. It uses only names that exist there,
presses each control with the mouse, and lists the commands and the confirmation texts literally.
"""

from dataclasses import replace
from decimal import Decimal
import unittest
from unittest.mock import patch

from PySide6.QtCore import QCoreApplication, QEvent, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QComboBox, QDialog, QInputDialog, QPushButton

from desktop_app.features.trading import TradingWindow
from desktop_app.strings.catalog import ui_text
from quantlab.trading.application.contracts import AccountView, AutomaticView, UiAction, UiCommand
from quantlab.trading.application.errors import ERROR_TABLE
from quantlab.trading.domain.models import Environment, Market
from tests import test_m2_manual_ui as manual_support
from tests import test_trading_ui as support

LOCAL, SIM, LIVE = Environment.LOCAL, Environment.BROKER_SIMULATION, Environment.LIVE
NAMES = {LOCAL: '本機模擬', SIM: '券商模擬', LIVE: '正式環境（預設停用）'}
STOP = '停止建立新部位，撤銷未成交進場委託；保留既有部位的保護性退出。'
LIVE_STOP = '只更新本機的停止新倉狀態；正式環境不會送出撤單或下單指令。'
CANCEL = '撤銷尚未成交的進場委託；不撤銷保護既有部位的退出委託。'
FAULT = dict(
    engine_state='STOPPED',
    reconciliation_verified=False,
    issues=(ERROR_TABLE['engine_fault'].explanation,),
    automatic=AutomaticView('PAUSED_WAITING_RESUME', ('engine_fault',)),
)
CONDITIONS = ('normal', 'fault', 'unreachable')


def question(environment, account, caption, detail):
    return f'確認在{NAMES[environment]}的帳戶{account}執行「{caption}」？\n{detail}'


class TradingPageCase(unittest.TestCase):
    """The real window on its trading page, with an offline facade."""

    setUpClass = classmethod(support.TradingUiTests.setUpClass.__func__)
    drain, tearDown = support.TradingUiTests.drain, support.TradingUiTests.tearDown

    def setUp(self):
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        self.facade = manual_support.ManualFacade()
        self.window = TradingWindow(self.facade, self.facade.state)
        self.window.poll.stop()
        self.window.setProperty('allow_close_for_tests', True)
        self.window.strategy_error_texts = {code: (text.explanation, text.action) for code, text in ERROR_TABLE.items()}
        self.window.navigation.setCurrentRow(3)
        self.window.resize(1366, 768)
        self.window.show()
        self.app.processEvents()

    def apply(self, **values):
        self.facade.state = replace(self.facade.state, version=self.facade.state.version + 1, **values)
        self.window.apply_state(self.facade.state)
        self.app.processEvents()
        return self.facade.state

    def enter(self, environment, condition='normal', **values):
        """One environment in one condition, holding one position and one order of the account."""
        state = self.facade.state
        account = {LOCAL: 'local-stock', SIM: 'sim-stock', LIVE: 'live-stock'}[environment]
        position = replace(state.positions[0], account_ref=account, sellable_quantity=1000, strategy_id='manual-1' if environment is SIM else 'strategy-1')
        facts = dict(environment=environment, account_ref=account, positions=(position,), orders=(replace(state.orders[0], account_ref=account),))
        facts.update(engine_state='RUNNING', reconciliation_verified=True, issues=(), automatic=AutomaticView('RUNNING', ()))
        if condition == 'fault':
            facts.update(FAULT)
        facts.update(values)
        self.apply(**facts)
        self.window.refresh()  # an answer: whatever was unreachable before is over
        self.drain()
        self.assertTrue(self.window._engine_reachable)
        if condition == 'unreachable':
            self.facade.failure = True
            self.window.refresh()
            self.drain()
            self.facade.failure = False
            self.assertFalse(self.window._engine_reachable)

    def control(self, name):
        found = self.window.findChild(QPushButton, name)
        self.assertIsNotNone(found, name)
        return found

    def click(self, name, confirm=True):
        """The commands and the questions one press with the mouse leads to."""
        control = self.control(name)
        self.window.pages.widget(3).ensureWidgetVisible(control)
        self.app.processEvents()
        self.assertTrue(control.isVisible(), name + ' cannot be reached')
        sent, asked = len(self.facade.commands), []
        with patch.object(self.window, '_confirm', side_effect=lambda text: asked.append(text) or confirm):
            QTest.mouseClick(control, Qt.MouseButton.LeftButton)
            self.drain()
        return tuple(self.facade.commands[sent:]), tuple(asked)

    def pick(self, table, row=0):
        """Select a row with the mouse, as it is on the screen."""
        self.window.pages.widget(3).ensureWidgetVisible(table)
        cell = table.item(row, 0)
        table.scrollToItem(cell)
        self.app.processEvents()
        QTest.mouseClick(table.viewport(), Qt.MouseButton.LeftButton, pos=table.visualItemRect(cell).center())
        self.app.processEvents()

    def command(self, action, target='', **fields):
        return UiCommand(action, self.window.state.version, target, context_id='sim-book', **fields)


class AccountCommandTests(TradingPageCase):
    def test_stop_and_cancel_entries_in_every_environment_and_condition(self):
        for environment in (LOCAL, SIM, LIVE):
            for condition in CONDITIONS:
                with self.subTest(environment=environment.value, condition=condition):
                    self.enter(environment, condition)
                    account = self.window.state.account_ref
                    caption, detail = ('停止新倉', LIVE_STOP) if environment is LIVE else ('停止新倉並撤進場單', STOP)
                    for name in ('stop_button', 'persistent_stop_all'):
                        sent = self.click(name)
                        self.assertEqual(sent, ((self.command(UiAction.STOP_NEW),), (question(environment, account, caption, detail),)))
                        self.enter(environment, condition)
                    self.assertEqual(self.click('stop_button', confirm=False)[0], ())
                    self.enter(environment, condition)
                    if environment is LIVE:
                        self.assertEqual(self.click('cancel_entries_button'), ((), ()))
                        continue
                    asked = (question(environment, account, '只撤銷進場單', CANCEL),)
                    self.assertEqual(self.click('cancel_entries_button'), ((self.command(UiAction.CANCEL_ENTRIES),), asked))
                    self.assertEqual(self.click('cancel_entries_button', confirm=False), ((), asked))

    def test_reconcile_sends_at_once_in_every_environment_and_condition(self):
        for environment in (LOCAL, SIM, LIVE):
            for condition in CONDITIONS:
                with self.subTest(environment=environment.value, condition=condition):
                    self.enter(environment, condition)
                    self.assertEqual(self.click('reconcile_button'), ((self.command(UiAction.RECONCILE),), ()))

    def test_resume_of_new_entries(self):
        for condition in CONDITIONS:
            with self.subTest(environment='LOCAL', condition=condition):
                self.enter(LOCAL, condition)
                self.assertEqual(self.click('resume_button'), ((self.command(UiAction.RESUME),), ()))
            with self.subTest(environment='LIVE', condition=condition):
                self.enter(LIVE, condition)
                self.assertEqual(self.click('resume_button'), ((), ()))
        manual = replace(self.facade.state.manual, halted=True)
        self.enter(SIM, manual=manual)
        warning = ('永豐模擬環境／帳戶 sim-stock\n\n確認恢復此帳戶的人工新單？系統會重新檢查對帳、當日基準與風險；既有損失與未知委託不會清除。',)
        self.assertEqual(self.click('resume_button', confirm=False), ((), warning))
        (sent,), asked = self.click('resume_button')
        self.assertEqual((sent.action, sent.manual_book.capital, sent.manual_book.confirmed, asked), (UiAction.RESUME, Decimal('60000'), True, warning))
        self.assertEqual((sent.manual_book.scope, sent.account_ref), (manual.scope, 'sim-stock'))
        self.enter(SIM, 'unreachable', manual=manual)
        self.assertEqual(self.click('resume_button'), ((), ()))

    def test_automatic_reconcile_then_resume(self):
        self.enter(SIM, automatic=AutomaticView('PAUSED_WAITING_RESUME', ('program_restarted',)))
        self.assertEqual(self.click('trading_auto_resume'), ((), ()))
        self.assertEqual(self.click('trading_auto_reconcile'), ((self.command(UiAction.AUTO_RECONCILE),), ()))
        asked = (ui_text('u4.resume_confirm'),)
        self.assertEqual(self.click('trading_auto_resume', confirm=False), ((), asked))
        self.assertEqual(self.click('trading_auto_resume'), ((self.command(UiAction.AUTO_RESUME),), asked))
        self.assertEqual(self.click('trading_auto_resume'), ((), ()), 'a new reconciliation is needed for each resume')

    def test_the_environment_selector_asks_and_sends_the_same(self):
        accounts = (*self.facade.state.accounts, AccountView('sim-stock', SIM, Market.STOCK, Decimal('1'), 'EXTERNAL_REQUIRED'))
        self.enter(LOCAL, accounts=accounts)
        selector = self.window.trading_environment
        asked = []
        for answer, expected in (
            (False, ()),
            (True, (self.command(UiAction.SWITCH_CONTEXT, environment=SIM, account_ref='sim-stock'),)),
        ):
            before = len(self.facade.commands)
            with patch.object(self.window, '_confirm', side_effect=lambda text, answer=answer: asked.append(text) or answer):
                selector.setCurrentIndex(selector.findData(SIM))
                self.drain()
            sent = tuple(replace(command, context_id='sim-book') for command in self.facade.commands[before:])
            self.assertEqual(sent, expected)
            self.assertEqual(selector.currentData(), LOCAL, 'the accepted environment stays shown')
        self.assertEqual(asked, [ui_text('v2.context_background_book').format('本機模擬', 'local-stock', 1)] * 2)


class SelectedRowCommandTests(TradingPageCase):
    def test_flatten_on_the_local_engine(self):
        for condition in CONDITIONS:
            with self.subTest(condition=condition):
                self.enter(LOCAL, condition)
                self.pick(self.window.positions)
                asked = (
                    '帳戶：local-stock\n商品：TWSE:2330\n持倉：1000 股\n目前可退出：1000\n來源：系統已接管部位\n\n'
                    '僅請求所選已接管部位的合法退出量，不會自動賣出外部持股。當日新買現股可能無法退出。\n持倉方向：做多／買進',
                )
                self.assertEqual(self.click('flatten_button', confirm=False), ((), asked))
                self.assertEqual(self.click('flatten_button'), ((self.command(UiAction.FLATTEN, 'lot-1'),), asked))

    def test_flatten_in_the_broker_simulation_previews_asks_and_submits_that_preview(self):
        self.enter(SIM)
        self.pick(self.window.positions)
        (preview,), asked = self.click('flatten_button', confirm=False)
        self.assertIs(preview.action, UiAction.PREVIEW_MANUAL)
        self.assertEqual(len(asked), 1)
        for part in ('永豐模擬環境／帳戶 sim-stock\n\n平倉預覽：TWSE:2330 · 賣出 · 1 張 · 限價 40\n買一 40／賣一 41；', ui_text('u2.exit_warning')):
            self.assertIn(part, asked[0])
        (preview, submit), asked = self.click('flatten_button')
        self.assertEqual((preview.action, submit.action, len(asked)), (UiAction.PREVIEW_MANUAL, UiAction.SUBMIT_MANUAL, 1))
        first, second = preview.manual_order, submit.manual_order
        self.assertEqual((first.exit_lot_id, first.quantity, first.limit_price, first.confirmed), ('lot-1', 1000, Decimal('40'), False))
        self.assertEqual(second, replace(first, confirmed=True, preview_id='preview-receipt'))
        for command in (preview, submit):
            self.assertEqual((command.account_ref, command.environment, command.connection_revision, command.context_epoch), ('sim-stock', SIM, 2, 1))
        for condition in ('fault', 'unreachable'):
            manual = self.facade.state.manual
            if condition == 'fault':
                manual = replace(manual, can_mutate=False, can_submit=False, can_preview=False, can_test=False, reasons=('engine_fault',))
            self.enter(SIM, condition, manual=manual)
            self.pick(self.window.positions)
            self.assertEqual(self.click('flatten_button'), ((), ()), condition)
        self.enter(LIVE)
        self.pick(self.window.positions)
        self.assertEqual(self.click('flatten_button'), ((), ()))

    def test_transfer_previews_the_destination_in_every_environment_and_condition(self):
        for environment in (LOCAL, SIM, LIVE):
            for condition in CONDITIONS:
                with self.subTest(environment=environment.value, condition=condition):
                    self.enter(environment, condition)
                    self.pick(self.window.positions)
                    for answer in (QDialog.DialogCode.Rejected, QDialog.DialogCode.Accepted):
                        shown = []

                        def decide(dialog, answer=answer, shown=shown):
                            choice = dialog.findChild(QComboBox)
                            shown.append((dialog.windowTitle(), [choice.itemText(index) for index in range(choice.count())]))
                            return answer

                        with patch.object(QDialog, 'exec', decide):
                            sent, asked = self.click('transfer_button')
                        self.assertEqual((asked, shown), ((), [('預覽部位移交', ['Local strategy · v1 · 持有 3 至 5 個交易日（第 3 至 5 個交易日）'])]))
                        accepted = answer is QDialog.DialogCode.Accepted
                        self.assertEqual(sent, (self.command(UiAction.TRANSFER, 'lot-1', destination_strategy_id='strategy-1:1'),) if accepted else ())

    def test_cancel_and_amend_of_the_selected_manual_order(self):
        self.enter(SIM)
        self.pick(self.window.orders)
        asked = ('永豐模擬環境／帳戶 sim-stock\n\n取消 TWSE:2330 的委託 owned-order？已成交部分無法取消。',)
        self.assertEqual(self.click('manual_cancel', confirm=False), ((), asked))
        (sent,), questions = self.click('manual_cancel')
        self.assertEqual(
            (sent.action, sent.manual_mutation.order_id, sent.manual_mutation.price, questions), (UiAction.CANCEL_MANUAL, 'owned-order', None, asked)
        )
        self.assertTrue(sent.manual_mutation.confirmed)
        with patch.object(QInputDialog, 'getText', return_value=('', False)):
            self.assertEqual(self.click('manual_amend'), ((), ()))
        with patch.object(QInputDialog, 'getText', return_value=('41', True)) as typed:
            (sent,), questions = self.click('manual_amend')
        self.assertEqual(typed.call_args.args[1:], ('修改選取限價', '輸入新的限價；目前僅支援改價，數量維持不變。'))
        self.assertEqual(questions, ('永豐模擬環境／帳戶 sim-stock\n\n將 TWSE:2330 的委託 owned-order 改為限價 41？數量維持不變，仍須通過風險檢查。',))
        self.assertEqual((sent.action, sent.manual_mutation.order_id, sent.manual_mutation.price), (UiAction.AMEND_MANUAL, 'owned-order', Decimal('41')))
        for environment, condition in ((SIM, 'unreachable'), (LOCAL, 'normal'), (LIVE, 'normal')):
            self.enter(environment, condition)
            self.pick(self.window.orders)
            for name in ('manual_cancel', 'manual_amend'):
                self.assertEqual(self.click(name), ((), ()), (environment, condition, name))

    def test_nothing_or_a_broker_difference_selected_sends_nothing(self):
        self.enter(LOCAL)
        with patch.object(self.window, '_confirm') as confirm, patch.object(QDialog, 'exec') as dialog:
            self.window.flatten_selected()
            self.assertEqual(self.window.notice.text(), ui_text('v2.select_position'))
            self.window.transfer_selected()
        self.assertEqual((confirm.call_count, dialog.call_count, self.facade.commands), (0, 0, []))


if __name__ == '__main__':
    unittest.main()
