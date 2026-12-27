"""Offline measured account observations across the runtime, notices, desktop text and wire."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace as NS
import unittest

from desktop_app.features.trading.notice_feed import ToastRules, action_text, entry_text, subject_text, what_text
from desktop_app.strings.catalog import ui_text
from quantlab.trading.application import codec, registry
from quantlab.trading.application.notice_contracts import read_reduction, reduction_subject, scope_tag
from quantlab.trading.application.manual_contracts import ManualTradingView
from quantlab.trading.application.notice_center import NoticeCenter, _group_correction_advice, _view
from quantlab.trading.application.sinopac_contracts import SinopacAccountView, SinopacConnectionView
from quantlab.trading.domain.models import Environment, Market, QuantityUnit, Side
from quantlab.trading.domain.notices import Notice, Snapshot, judge
from quantlab.trading.ports.contracts import BrokerPosition
from quantlab.trading.ports.manual import ManualAccountObservation
from quantlab.trading.runtime.manual_trading import ManualRuntime, _NoticeFacts
from quantlab.trading.runtime.notice_reader import NoticeReader

ACCOUNT, INSTRUMENT = 'sim-account', 'TAIFEX:TMF:209903'
SIM = Environment.BROKER_SIMULATION
PREOPEN = datetime(2099, 3, 18, 0, 20, tzinfo=UTC)  # 08:20 Taipei
UNIT = QuantityUnit.CONTRACT


class CacheAndNoticeTests(unittest.TestCase):
    def setUp(self):
        self.now = PREOPEN
        account = SinopacAccountView(ACCOUNT, '***123', Market.INDEX_FUTURE, True, True)
        view = SinopacConnectionView(generation='fixture-generation', revision=6, phase='CONNECTED', environment=SIM, accounts=(account,))
        self.owner = owner = NS(
            _view=view,
            session=NS(connected=True),
            shared=NS(callback_errors=False),
            clock=NS(now=lambda: self.now),
            selected=(ACCOUNT,),
            query_ready=True,
            accounts=(account,),
            configuration=NS(environment=SIM),
            snapshot=lambda: view,
        )
        self.engine = engine = NS(
            gateways=(ACCOUNT,), clock=owner.clock, storage_failed=False, catalog=NS(resolve=lambda symbol: NS(unit=UNIT, market=Market.INDEX_FUTURE))
        )
        self.lot = NS(lot_id='one', account_ref=ACCOUNT, instrument_id=INSTRUMENT, direction=Side.BUY, quantity=4, origin='MANAGED')
        engine.state = NS(environment=SIM, account_ref=ACCOUNT, positions=(self.lot,), orders=())
        bundle = NS(kline_store=None, closing=False, resources_closed=False, engine=engine, sinopac_connection=owner, launch=NS(environment=SIM))
        self.runtime = runtime = ManualRuntime.__new__(ManualRuntime)
        runtime.bundle, runtime.owner, runtime.last_scopes = bundle, owner, {}
        runtime.error = 'reconciliation_required'
        runtime.service = NS(snapshot=lambda scope: ManualTradingView(scope=scope, can_mutate=True))
        bundle.manual_runtime = runtime
        self.stamp = (view.generation, view.revision, (ACCOUNT,), owner.shared)
        runtime.stamp = self.stamp
        self.tag = scope_tag(ACCOUNT, view.generation, view.revision)
        self.reader = NoticeReader(bundle)
        self.reader._broker_stamp, self.reader._broker_since = self.stamp, self.now - timedelta(seconds=40)
        self.observe(2)

    def observe(self, actual=None, *, age=0, source='SHIOAJI_SCOPED_REFRESH_HEALTHY'):
        positions = () if actual is None else (BrokerPosition(ACCOUNT, INSTRUMENT, actual, abs(actual), UNIT, Decimal(90)),)
        self.observation = ManualAccountObservation(ACCOUNT, SIM, (), positions, (), self.now - timedelta(seconds=age), source)
        self.runtime.notice_facts = _NoticeFacts(stamp=self.stamp, observed=(self.observation,), error='reconciliation_required')

    def mismatches(self):
        return self.reader._mismatched(self.engine, self.engine.state)

    def test_preopen_current_cache_is_scoped_fresh_and_cannot_unblock_other_actions(self):
        self.assertFalse(any(row.code == 'POSITION_MISMATCH' for row in judge(Snapshot(self.now, in_session=False, mismatched=self.mismatches())).raised))
        projection = self.runtime.snapshot(ACCOUNT)
        self.assertEqual(projection.correction_reductions, ((reduction_subject(INSTRUMENT, self.tag, 4, 2), self.now),))
        self.assertFalse(projection.can_submit or projection.can_mutate or projection.can_test)
        self.assertIn('reconciliation_required', projection.reasons)
        self.assertEqual(self.runtime.snapshot('other').correction_reductions, ())
        for actual, age, source in [
            (5, 0, self.observation.source),
            (-2, 0, self.observation.source),
            (2, 31, self.observation.source),
            (0, -1, self.observation.source),
            (2, 0, 'INCOMPLETE'),
        ]:
            self.observe(actual, age=age, source=source)
            self.assertEqual(self.runtime.snapshot(ACCOUNT).correction_reductions, ())
        self.observe(None)
        self.assertEqual(self.runtime.snapshot(ACCOUNT).correction_reductions, ((reduction_subject(INSTRUMENT, self.tag, 4, 0), self.now),))
        self.owner.shared = NS(callback_errors=False, new_owner=True)
        self.assertEqual(self.runtime.snapshot(ACCOUNT).correction_reductions, ())

    def test_scoped_fresh_observation_to_notice_view_to_owner_no_duplicate_close_suggestion(self):
        self.observe(None)
        measured = self.mismatches()
        self.assertEqual(measured, ((reduction_subject(INSTRUMENT, self.tag, 4, 0), True),))
        raised = [row for row in judge(Snapshot(self.now, in_session=True, mismatched=measured)).raised if row.code == 'POSITION_MISMATCH']
        self.assertEqual(len(raised), 1)
        subject = raised[0].subject
        self.assertNotIn(ACCOUNT, subject)
        self.assertEqual(read_reduction(subject), (INSTRUMENT, self.tag, 4, 0))
        notice = Notice('fake-id', 'POSITION_MISMATCH', subject, 'URGENT', 'YES', '', self.now, self.now)
        view = _view(notice)
        self.assertEqual(view.action_code, 'CHECK_BROKER_POSITION')
        self.assertEqual(what_text(view), ui_text('m13b.notice_what'))
        self.assertIn(ui_text('m13b.notice_action'), entry_text(view))
        self.assertNotIn(self.tag, entry_text(view))
        self.assertNotIn(action_text('CLOSE_AT_BROKER'), entry_text(view))
        self.assertIn(ui_text('m13b.notice_action'), ToastRules(self.now).take((view,))[0].body)
        center = NoticeCenter.__new__(NoticeCenter)
        center._episodes = NS(active={'fake': notice})
        self.assertEqual(center._tomorrow(self.now.date(), self.now, False), ('CHECK_BROKER_POSITION',))
        for actual in (5, -2):
            self.observe(actual)
            self.assertEqual(self.mismatches(), ((INSTRUMENT, True),))
            old = replace(notice, subject=INSTRUMENT)
            legacy = _view(old)
            self.assertEqual(what_text(legacy), ui_text('notice.what.position_mismatch'))
            self.assertIn(action_text('CLOSE_AT_BROKER'), entry_text(legacy))
            self.assertEqual(subject_text(legacy.code, legacy.subject), 'TMF 209903')
            center._episodes.active = {'fake': old}
            self.assertEqual(center._tomorrow(self.now.date(), self.now, False), ('CLOSE_AT_BROKER',))

    def test_no_new_notice_from_incomplete_stale_or_other_connection_read(self):
        self.observe(2, age=31)
        self.assertIsNone(self.mismatches())
        self.observe(None, source='UNKNOWN')
        self.assertEqual(self.mismatches(), ())
        self.observe(None)
        self.runtime.notice_facts = replace(self.runtime.notice_facts, unrecognized=True)
        self.assertEqual(self.mismatches(), ())
        self.runtime.notice_facts = replace(self.runtime.notice_facts, stamp=('other', 6, (ACCOUNT,), self.owner.shared))
        self.assertIsNone(self.mismatches())

    def test_short_partial_direction_and_typed_wire_round_trip_without_changing_legacy_default(self):
        registry.initialize()
        self.lot.direction = Side.SELL
        self.observe(-2)
        result = self.runtime.snapshot(ACCOUNT)
        encoded = codec.dumps(result)
        self.assertEqual(codec.loads(encoded), result)
        self.assertEqual(result.correction_reductions[0][0], reduction_subject(INSTRUMENT, self.tag, -4, -2))
        self.assertNotIn('correction_reductions', codec.dumps(ManualTradingView()))
        self.assertEqual(codec.loads(codec.dumps(ManualTradingView())), ManualTradingView())


class ConcurrentNoticeTests(unittest.TestCase):
    def test_only_correction_advice_beside_an_urgent_interruption_is_supplementary(self):
        subject = reduction_subject(INSTRUMENT, scope_tag(ACCOUNT, 'test', 1), 4, 0)
        facts = Snapshot(PREOPEN, in_session=True, position='YES', mismatched=((subject, True), ('other', True)))
        alone = judge(facts)
        self.assertEqual(_group_correction_advice(alone), alone)
        together = judge(replace(facts, reconciliation='DOWN'))
        rows = {(row.code, row.subject): row.level for row in _group_correction_advice(together).raised}
        self.assertEqual(rows['RECONCILE_INTERRUPTED', ''], 'URGENT')
        self.assertEqual(rows['POSITION_MISMATCH', subject], 'WARNING')
        self.assertEqual(rows['POSITION_MISMATCH', 'other'], 'URGENT')
