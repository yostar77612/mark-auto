"""Owner clicks on real widgets with a typed offline facade. No broker transport or SDK."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from time import monotonic
import unittest

from PySide6.QtCore import QCoreApplication, QEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from desktop_app.features.trading import TradingWindow
from desktop_app.features.trading.ledger_correction_dialog import CorrectionDialog
from desktop_app.features.trading.ledger_correction_entry import render_entry, selection
from desktop_app.strings.catalog import ui_text
from quantlab.trading.application.contracts import ReconciliationView, UiAction, UiReceipt
from quantlab.trading.application.ledger_correction_contracts import CorrectionClaimView, CorrectionLotView, CorrectionView
from quantlab.trading.application.notice_contracts import reduction_subject, scope_tag
from quantlab.trading.application.sinopac_contracts import SinopacAccountView
from quantlab.trading.domain.models import Environment, Market, PriceBand, QuantityUnit, Side
from tests import test_trading_ui as base

D = Decimal
SIM = Environment.BROKER_SIMULATION
ACCOUNT, SYMBOL = 'sim-stock', 'TWSE:2330'


class DeskFacade(base.RecordingFacade):
    def __init__(self, now):
        super().__init__()
        state = self.state
        lot = replace(state.positions[0], account_ref=ACCOUNT, quantity=4, sellable_quantity=4)
        link = replace(
            state.sinopac_connection,
            environment=SIM,
            generation='fixture-login',
            revision=2,
            phase='CONNECTED',
            accounts=(SinopacAccountView(ACCOUNT, '***123', Market.STOCK, True, selected=True),),
        )
        self.diff = ReconciliationView(ACCOUNT, SYMBOL, 4, 2, 2, QuantityUnit.SHARE, as_of=now.isoformat())
        self.state = replace(
            state,
            environment=SIM,
            context_id='sim-book',
            context_epoch=0,
            account_ref=ACCOUNT,
            sinopac_connection=link,
            positions=(lot,),
            reconciliation=(self.diff,),
            engine_state='WAITING_RECONCILIATION',
            manual=replace(state.manual, correction_reductions=((reduction_subject(SYMBOL, scope_tag(ACCOUNT, link.generation, link.revision), 4, 2), now),)),
        )
        self.view = CorrectionView(
            'a' * 32,
            SYMBOL,
            4,
            2,
            (CorrectionLotView(lot.lot_id, 2, Side.BUY, D(100), D(1)),),
            (),
            D(100),
            'account_daily_baseline_required',
            None,
            D('0.5'),
            (PriceBand(D(0), None, D('0.5')),),
            now,
            now + timedelta(seconds=10),
            now + timedelta(seconds=30),
        )
        self.answer = UiReceipt(True, 'ok', '', r'C:\synthetic\before-ledger-correction-backup.sqlite3')

    def execute(self, command):
        self.commands.append(command)
        if command.action is UiAction.SURVEY_LEDGER_CORRECTION:
            return UiReceipt(True, 'ok', '', correction=self.view)
        if command.action is UiAction.CONFIRM_LEDGER_CORRECTION:
            return self.answer
        raise AssertionError(f'unexpected action: {command.action}')


class CorrectionDesktopTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.start = self.now = datetime.now(UTC)
        self.facade = DeskFacade(self.start)
        self.window = TradingWindow(self.facade, self.facade.state)
        self.window.poll.stop()
        self.window.setProperty('allow_close_for_tests', True)
        self.window.navigation.setCurrentRow(3)
        self.window.show()
        self.app.processEvents()
        self.window.positions.selectRow(0)
        self.app.processEvents()

    def tearDown(self):
        self.window.close()
        self.window.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        self.app.processEvents()

    def wait(self, dialog):
        deadline = monotonic() + 3
        while dialog.request is not None and monotonic() < deadline:
            self.app.processEvents()
            QTest.qWait(5)
        self.assertIsNone(dialog.request, 'exact owner action did not answer within 3 seconds')

    def open(self):
        self.assertTrue(self.window.ledger_correction_entry.isEnabled())
        self.window.ledger_correction_entry.click()
        dialog = self.window.findChild(CorrectionDialog)
        self.assertIsNotNone(dialog)
        dialog.now = lambda: self.now
        self.wait(dialog)
        self.assertIsNotNone(dialog.view, dialog.status.text())
        return dialog

    def test_explicit_estimate_preview_timing_backup_name_and_no_orders(self):
        self.assertEqual(self.facade.commands, [])
        dialog = self.open()
        first = self.facade.commands[0]
        self.assertEqual(
            (
                first.environment,
                first.account_ref,
                first.context_id,
                first.context_epoch,
                first.connection_generation,
                first.connection_revision,
                first.expected_version,
            ),
            (SIM, ACCOUNT, 'sim-book', 0, 'fixture-login', 2, self.facade.state.version),
        )
        self.assertEqual(dialog.price.text(), '')
        self.assertFalse(dialog.declared.isChecked() or dialog.estimated.isChecked() or dialog.review.isChecked())
        self.assertIn(ui_text('m13b.ledger').format(4), dialog.quantities.text())
        self.assertIn(ui_text('m13b.broker').format(2), dialog.quantities.text())
        self.assertIn(ui_text('m13b.baseline'), dialog.after.text())
        self.assertIn(ui_text('m13b.after'), dialog.after.text())
        dialog.price.setText('120')
        dialog.estimated.click()
        dialog.review.click()
        self.assertIn(ui_text('m13b.off_quote').format(100), dialog.estimate.text())
        self.assertIn('+40', dialog.estimate.text())
        self.assertFalse(dialog.confirm_button.isEnabled())
        self.now += timedelta(seconds=11)
        dialog._poll()
        self.assertTrue(dialog.confirm_button.isEnabled())
        dialog.confirm_button.click()
        dialog.confirm()
        self.wait(dialog)
        self.assertEqual([c.action for c in self.facade.commands], [UiAction.SURVEY_LEDGER_CORRECTION, UiAction.CONFIRM_LEDGER_CORRECTION])
        self.assertEqual((self.facade.commands[1].correction.source, self.facade.commands[1].correction.price), ('estimated', D(120)))
        self.assertTrue(self.facade.commands[1].correction.confirmed)
        self.assertIn('before-ledger-correction-backup.sqlite3', dialog.status.text())
        self.assertNotIn('synthetic', dialog.status.text())
        self.assertIn(ui_text('m13b.next'), dialog.status.text())
        self.assertTrue(dialog.prepare.isVisible())

    def test_declared_and_no_default_no_invalid_price_or_stale_version(self):
        dialog = self.open()
        self.now += timedelta(seconds=11)
        for invalid in ('0', '-1', '105.25', 'inf', 'NaN', '1e9999999', 'bad', ''):
            dialog.price.setText(invalid)
            dialog.review.setChecked(True)
            dialog.confirm()
            self.assertFalse(dialog.confirm_button.isEnabled(), invalid)
        dialog.price.setText('101')
        dialog.review.click()
        self.assertFalse(dialog.confirm_button.isEnabled())
        dialog.declared.click()
        self.assertFalse(dialog.review.isChecked())
        dialog.review.click()
        self.assertTrue(dialog.confirm_button.isEnabled())
        self.assertEqual(dialog._owner_form().source, 'declared')
        self.window.state = replace(self.window.state, version=self.window.state.version + 1)
        dialog.confirm()
        dialog._poll()
        self.assertIsNone(dialog.view)
        self.assertEqual(len(self.facade.commands), 1)
        self.assertIn(ui_text('m13b.expired'), dialog.status.text())

    def test_observed_claims_not_editable_and_read_only_cancel_is_not_a_fill(self):
        self.facade.view = replace(
            self.facade.view,
            claims=(CorrectionClaimView('lot-1', 'executed', 2, 2, D('99.5'), D(0)), CorrectionClaimView('lot-1', 'cancelled', 2, 0, D(0), D(99))),
        )
        dialog = self.open()
        self.assertFalse(dialog.owner.isVisible())
        self.assertIn('executed', dialog.evidence.text())
        self.assertIn(ui_text('m13b.cancelled').format('cancelled', 'lot-1'), dialog.evidence.text())
        self.assertIn('-1.0', dialog.estimate.text())
        self.now += timedelta(seconds=11)
        dialog.review.click()
        self.facade.answer = replace(self.facade.answer, message='restart-and-reconcile-first')
        dialog.confirm_button.click()
        self.wait(dialog)
        self.assertIn('restart-and-reconcile-first', dialog.status.text())
        self.assertFalse(dialog.prepare.isVisible())
        form = self.facade.commands[-1].correction
        self.assertEqual((form.lot_ids, form.price, form.source, form.confirmed), (('lot-1',), None, '', True))

    def test_no_entry_for_stale_wrong_direction_unknown_other_scope_or_running(self):
        state = self.window.state
        self.assertEqual(selection(self.window, state, self.now)[0], SYMBOL)
        diff = self.facade.diff
        no_cache = replace(state, manual=replace(state.manual, correction_reductions=()))
        self.assertFalse(selection(self.window, no_cache, self.now)[0], 'a legacy row alone is not connection-bound')
        bad = [
            replace(state, reconciliation=(row,))
            for row in (replace(diff, broker_quantity=5), replace(diff, broker_quantity=-1), replace(diff, local_quantity=None))
        ]
        bad += [
            replace(state, environment=Environment.LIVE),
            replace(state, environment=Environment.LOCAL),
            replace(state, automatic=replace(state.automatic, state='RUNNING')),
            replace(state, positions=(replace(state.positions[0], source='EXTERNAL'),)),
            replace(state, reconciliation=(diff, diff)),
            replace(state, sinopac_connection=replace(state.sinopac_connection, phase='DISCONNECTED')),
            replace(state, sinopac_connection=replace(state.sinopac_connection, generation='replacement')),
            replace(state, account_ref='other', positions=(replace(state.positions[0], account_ref='other'),)),
        ]
        for denied in bad:
            render_entry(self.window, denied)
            self.assertFalse(self.window.ledger_correction_entry.isEnabled(), denied.environment)
            self.assertTrue(self.window.ledger_correction_entry.accessibleDescription())
        self.assertEqual(self.facade.commands, [])

    def test_fresh_scoped_cached_projection_only_and_unknown_outcome_never_retries(self):
        state = replace(self.window.state, reconciliation=())
        tag = scope_tag(ACCOUNT, 'fixture-login', 2)
        good = reduction_subject(SYMBOL, tag, 4, 2)

        def with_rows(rows):
            return replace(state, manual=replace(state.manual, correction_reductions=rows))

        self.assertEqual(selection(self.window, with_rows(((good, self.now),)), self.now)[0], SYMBOL)
        for denied in (
            ((good, self.now - timedelta(seconds=31)),),
            ((good, self.now + timedelta(seconds=1)),),
            ((reduction_subject(SYMBOL, scope_tag('other', 'fixture-login', 2), 4, 2), self.now),),
            ((reduction_subject(SYMBOL, scope_tag(ACCOUNT, 'fixture-login', 3), 4, 2), self.now),),
            ((SYMBOL, self.now),),
        ):
            self.assertFalse(selection(self.window, with_rows(denied), self.now)[0])
        self.facade.answer = UiReceipt(False, 'outcome_unknown', '')
        dialog = self.open()
        self.now += timedelta(seconds=11)
        dialog.price.setText('100')
        dialog.declared.click()
        dialog.review.click()
        dialog.confirm_button.click()
        self.wait(dialog)
        self.assertIn(ui_text('m13b.uncertain'), dialog.status.text())
        for _ in range(3):
            dialog._poll()
            dialog.confirm()
        self.assertEqual(len(self.facade.commands), 2)

    def test_token_measurement_outlives_entry_cache_but_never_a_new_conflicting_read(self):
        dialog = self.open()
        self.now += timedelta(seconds=11)
        dialog.price.setText('100')
        dialog.declared.click()
        dialog.review.click()
        state = self.window.state
        self.window.state = replace(state, reconciliation=(), manual=replace(state.manual, correction_reductions=()))
        dialog._poll()
        self.assertTrue(dialog.confirm_button.isEnabled())
        self.window.state = replace(state, reconciliation=(replace(self.facade.diff, broker_quantity=3, as_of=self.now.isoformat()),))
        dialog.confirm()
        dialog._poll()
        self.assertIsNone(dialog.view)
        self.assertEqual(len(self.facade.commands), 1)
