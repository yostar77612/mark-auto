"""Research keeps the history of a broker contract the application saw before it was restarted.

The broker resource reader stamps ``effective_at`` with the time of the read, so the applicability of research data
must come from the earliest retained observation, not from the latest read. Real ``generated_resources`` on the
offline SDK of the rollover rehearsal; no broker, ledger or credential of the owner is involved.
"""

from dataclasses import replace
from datetime import date
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest

from quantlab.trading.adapters.shioaji.sdk import InstrumentBinding
from quantlab.trading.application.contracts import StrategyForm, UiAction
from quantlab.trading.application.registry import initialize
from quantlab.trading.domain.automatic_calendar import TAIPEI, calendar_for_instrument
from quantlab.trading.domain.models import HoldingKind, Market, Side
from quantlab.trading.domain.strategy import StrategyParameters
from quantlab.trading.domain.validation import DomainError
from quantlab.trading.runtime.build import synthetic_catalog
from quantlab.trading.runtime.manual_resources import ManualResourceStore
from test_m15b_roll_b1 import D, SIM, RolloverRehearsal, _make_minute_bars, rehearsal

FIRST = date(2027, 1, 4)
LATER = date(2027, 1, 8)
# The first login is at 09:00 of FIRST: after the futures open (08:45), exactly at the stock open.
BETWEEN = (date(2027, 1, 5), date(2027, 1, 6), date(2027, 1, 7))


class ContractHistoryAfterRestartTests(unittest.TestCase):
    def test_minute_research_uses_the_sessions_since_the_contract_was_first_seen(self):
        app = RolloverRehearsal(self, start_day=FIRST, include_next=False, mxf=False)
        app.setup_day0(deploy=False)
        form = StrategyForm(
            'history-fut-5m',
            Market.INDEX_FUTURE,
            HoldingKind.INTRADAY,
            0,
            0,
            Side.BUY,
            'TMF:202701',
            app.fut_alias,
            SIM,
            D('90000'),
            D('.02'),
            'BUY_AND_HOLD',
        )
        reference = app.engine.create_strategy(form, StrategyParameters('5m', D('.001'), D('90000'), instrument_rule='EXACT'))
        first_read = app.engine.catalog.resolve('TMF:202701')

        app.restart(rehearsal.taipei(LATER, 9, 5))
        spec = app.engine.catalog.resolve('TMF:202701')
        self.assertGreater(spec.effective_at, first_read.effective_at)
        calendar = calendar_for_instrument(app.engine.calendar, spec)
        for day in BETWEEN:
            app.bundle.kline_store.upsert(_make_minute_bars('TMF:202701', calendar.day_session(day), D('29000')))
        app.accepted(UiAction.VALIDATE, target_id=reference)

        receipt = app.do(UiAction.RESEARCH_MINUTES, target_id=reference)

        self.assertTrue(receipt.accepted, receipt)
        self.assertEqual(receipt.reference.split('|')[:3], ['2027-01-05', '2027-01-07', '5m'])
        # The second run reopens the receipt store, which checks the first receipt again.
        self.assertTrue(app.do(UiAction.RESEARCH_MINUTES, target_id=reference).accepted)

    def test_official_daily_research_asks_for_the_sessions_since_the_contract_was_first_seen(self):
        app = RolloverRehearsal(self, start_day=FIRST, with_stock=True, include_next=False, mxf=False)
        app.setup_day0(deploy=False)
        form = StrategyForm(
            'history-stock-1d',
            Market.STOCK,
            HoldingKind.SWING,
            1,
            5,
            Side.BUY,
            'TWSE:2330',
            app.stock_alias,
            SIM,
            D('10000'),
            D('.02'),
            'BUY_AND_HOLD',
        )
        reference = app.engine.create_strategy(form, StrategyParameters('1d', D('.02'), D('10000')))

        app.restart(rehearsal.taipei(LATER, 9, 5))
        source = RecordingDailySource()
        app.engine.daily_signal_source = source
        app.accepted(UiAction.VALIDATE, target_id=reference)
        app.do(UiAction.RESEARCH, target_id=reference)

        self.assertEqual(source.requests, [('TWSE:2330', FIRST, date(2027, 1, 7))])


class FirstObservationTests(unittest.TestCase):
    """Only an unbroken run of the same contract terms counts as history."""

    def setUp(self):
        initialize()
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.spec = replace(synthetic_catalog().instruments[1], effective_at=rehearsal.taipei(FIRST, 9))

    def store(self):
        bundle = SimpleNamespace(launch=SimpleNamespace(root=self.root), journals=())
        store = ManualResourceStore(bundle)
        self.addCleanup(self.close, store)
        return store

    @staticmethod
    def close(store):
        for journal in store.bundle.journals:
            journal.close()
        store.bundle.journals = ()

    def read(self, store, day: date, *, code: str = 'TMFA7', **terms):
        spec = replace(self.spec, effective_at=rehearsal.taipei(day, 9), **terms)
        account = SimpleNamespace(alias='masked-futures', market=Market.INDEX_FUTURE)
        store.retain((SimpleNamespace(accounts=(account,), bindings=(InstrumentBinding(spec, code),)),))
        return spec

    def first_day(self, store, spec):
        return store.first_observation(spec).spec.effective_at.astimezone(TAIPEI).date()

    def test_later_reads_and_a_reopened_journal_keep_the_earliest_read(self):
        store = self.store()
        self.read(store, FIRST)
        self.assertEqual(self.first_day(store, self.read(store, LATER)), FIRST)
        self.close(store)
        reopened = self.store()
        self.assertEqual(self.first_day(reopened, self.read(reopened, date(2027, 1, 11))), FIRST)

    def test_changed_terms_start_again_and_a_change_back_does_not_restore_old_history(self):
        store = self.store()
        original = self.read(store, FIRST)
        changed = self.read(store, BETWEEN[0], tick_size=self.spec.tick_size * 2)
        self.assertEqual(self.first_day(store, changed), BETWEEN[0])
        self.assertIsNone(store.first_observation(original))
        self.assertEqual(self.first_day(store, self.read(store, LATER)), LATER)
        self.close(store)
        reopened = self.store()
        self.assertEqual(self.first_day(reopened, self.read(reopened, date(2027, 1, 11))), LATER)

    def test_another_broker_code_starts_again(self):
        store = self.store()
        self.read(store, FIRST)
        self.assertEqual(self.first_day(store, self.read(store, LATER, code='TMFA8')), LATER)

    def test_a_read_made_while_the_clock_was_behind_does_not_add_history(self):
        store = self.store()
        self.read(store, FIRST)
        self.read(store, date(2026, 1, 5))
        self.assertEqual(self.first_day(store, self.read(store, LATER)), FIRST)

    def test_an_unseen_contract_has_no_history(self):
        store = self.store()
        self.read(store, FIRST)
        self.assertIsNone(store.first_observation(replace(self.spec, instrument_id='TMF:202702')))


class RecordingDailySource:
    """Stands where the official daily source stands and stops research after noting the window it asked for."""

    def __init__(self):
        self.requests = []

    def history(self, instrument_id, calendar, *, through, start):
        self.requests.append((instrument_id, start, through))
        raise DomainError('daily_signal_not_available', 'no rows in this fixture')


if __name__ == '__main__':
    unittest.main()
