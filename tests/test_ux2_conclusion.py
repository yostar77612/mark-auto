"""UX-2 AC2: the overview's one-sentence answer, its priority, and when it must not say that trading is possible."""

import ast
from dataclasses import replace
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path
import unittest

from desktop_app.features.trading import conclusion
from desktop_app.strings.catalog import ui_text
from quantlab.trading.application.contracts import (
    AutomaticView,
    DailyIntentView,
    EvaluationStatus,
    MarketHealthView,
    OrderView,
    OverviewMarketSummary,
    PositionView,
    ReconciliationView,
    UiState,
)
from quantlab.trading.application.errors import ERROR_TABLE
from quantlab.trading.application.preflight import PreflightCheck, PreflightView
from quantlab.trading.application.sinopac_contracts import SinopacConnectionView
from quantlab.trading.domain.auto_cycle import EvaluationCursor
from quantlab.trading.domain.models import Environment, QuantityUnit, Side

TEXTS = {code: (text.explanation, text.action) for code, text in ERROR_TABLE.items()}
DAY = date(2026, 12, 23)
AT = datetime(2026, 12, 23, 0, 40, tzinfo=timezone.utc)
ACCOUNT = 'sinopac-****4321'
PAUSED = AutomaticView('PAUSED_WAITING_RESUME', ('program_restarted',))


def checks(**failed):
    keys = ('connection', 'account', 'permission', 'ca', 'market', 'service', 'reconciliation')
    return tuple(
        PreflightCheck(key, 'NOT_REQUIRED') if key == 'ca' else PreflightCheck(key, 'FAIL', failed[key]) if key in failed else PreflightCheck(key, 'PASS')
        for key in keys
    )


def preflight(blocked=False, **failed):
    return PreflightView(ACCOUNT, DAY, AT, checks(**failed), blocked)


def state(**changes):
    base = UiState(
        Environment.BROKER_SIMULATION,
        ACCOUNT,
        'RUNNING',
        'SWING:3-5',
        Decimal('100000'),
        Decimal('1250'),
        Decimal('1800'),
        'FRESH',
        5,
        DAY.isoformat(),
        False,
        reconciliation_verified=True,
        market_connection='CONNECTED',
        sinopac_connection=SinopacConnectionView(phase='CONNECTED'),
        automatic=AutomaticView('RUNNING', ()),
    )
    return replace(base, **changes)


def position(**changes):
    base = PositionView(
        'lot-1', 'TWSE:2330', 's1', 1, 'SWING:3-5', 1000, QuantityUnit.SHARE, 1000, '2026-12-22', 1, '2026-12-25', 'LOCAL_DAY_ONLY', '', 'MANAGED'
    )
    return replace(base, **changes)


def intent(phase, action='EXIT', lot='lot-1'):
    return DailyIntentView('s1', 1, 'TWSE:2330', action, lot, AT, AT, DAY.isoformat(), AT, AT, phase)


def answer(value=None, *, reachable=True, checklist=..., texts=TEXTS):
    value = state() if value is None else value
    return conclusion.conclude(value, reachable=reachable, preflight=preflight() if checklist is ... else checklist, texts=texts)


class ConclusionTests(unittest.TestCase):
    def test_the_module_has_no_qt(self):
        tree = ast.parse(Path(conclusion.__file__).read_text(encoding='utf-8'))
        imported = [node.module or '' for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)]
        imported += [name.name for node in ast.walk(tree) if isinstance(node, ast.Import) for name in node.names]
        self.assertFalse([name for name in imported if 'PySide' in name or 'widgets' in name], imported)

    def test_ready_needs_every_fact_from_the_engine(self):
        result = answer()
        self.assertEqual((result.kind, result.text, result.action, result.items), ('ready', ui_text('ux2.conclusion.ready'), '', ()))

    def test_stale_unknown_unreconciled_or_unchecked_is_never_ready(self):
        live = OverviewMarketSummary((MarketHealthView('TWSE:2330', 'STOPPED'),))
        cases = {
            'engine unreachable': {'reachable': False},
            'preflight not run or expired': {'checklist': None},
            'preflight without checks': {'checklist': PreflightView(ACCOUNT, DAY, AT, (), False)},
            'preflight of another day': {'value': state(trading_day='2026-12-24')},
            'preflight of another account': {'value': state(account_ref='sinopac-****9999')},
            'a failed check': {'checklist': preflight(market='preflight_market')},
            'an unknown check': {'checklist': PreflightView(ACCOUNT, DAY, AT, (PreflightCheck('market', 'UNKNOWN', 'preflight_market'),), False)},
            'the day is blocked': {'checklist': preflight(blocked=True)},
            'not reconciled': {'value': state(reconciliation_verified=False)},
            'broker facts unverified': {'value': state(financial_facts_verified=False)},
            'no account': {'value': state(account_ref='')},
            'engine stopped': {'value': state(engine_state='STOPPED')},
            'engine waiting reconciliation': {'value': state(engine_state='WAITING_RECONCILIATION')},
            'engine closed': {'value': state(engine_state='CLOSED')},
            'unknown engine state': {'value': state(engine_state='SOMETHING_NEW')},
            'unknown automatic state': {'value': state(automatic=AutomaticView('SOMETHING_NEW', ()))},
            'market disconnected': {'value': state(market_connection='DISCONNECTED')},
            'market unknown': {'value': state(market_connection='UNKNOWN')},
            'a stopped feed': {'value': state(market_health=live)},
            'live environment': {'value': state(environment=Environment.LIVE)},
        }
        for name, case in cases.items():
            with self.subTest(case=name):
                result = answer(case.get('value'), reachable=case.get('reachable', True), checklist=case.get('checklist', ...))
                self.assertEqual(result.kind, 'pending')
                self.assertNotIn(ui_text('ux2.conclusion.ready'), result.text)
                self.assertTrue(result.items, 'the sentence counts something that is listed')
                self.assertEqual(result.text, ui_text('ux2.conclusion.pending').format(len(result.items)))
                self.assertTrue(all(item.impact and item.next_step for item in result.items), result.items)

    def test_open_issues_and_reconciliation_differences_are_the_items_with_their_next_step(self):
        issue = ERROR_TABLE['risk_rejected']
        difference = ReconciliationView(ACCOUNT, 'TWSE:2330', 1000, 0, 0, QuantityUnit.SHARE, 'MISMATCH', '')
        result = answer(state(issues=(issue.explanation, 'a text nobody knows'), reconciliation=(difference,), reconciliation_verified=False))
        self.assertEqual((result.kind, result.action, len(result.items)), ('pending', 'pending', 3))
        self.assertEqual(result.items[0].text, issue.explanation + '\n' + ui_text('ux2.next_step').format(issue.action))
        self.assertEqual(result.items[1].text, 'a text nobody knows')
        self.assertIn('TWSE:2330', result.items[2].impact)
        self.assertEqual(result.items[2].next_step, ui_text('ux2.item.reconciliation_next'))

    def test_paused_says_why_and_offers_the_preparation(self):
        paused = state(automatic=PAUSED, reconciliation_verified=False, engine_state='WAITING_RECONCILIATION')
        result = answer(paused, checklist=None)
        self.assertEqual((result.kind, result.action, len(result.items)), ('paused', 'prepare', 1))
        self.assertEqual((result.items[0].impact, result.items[0].next_step), (result.text, ui_text('ux2.item.paused_next')))
        self.assertEqual(result.text, ui_text('ux2.conclusion.paused').format(ERROR_TABLE['program_restarted'].explanation))

    def test_pending_items_come_before_the_pause_and_still_name_it(self):
        result = answer(state(automatic=PAUSED, issues=(ERROR_TABLE['risk_rejected'].explanation,)))
        self.assertEqual((result.kind, len(result.items)), ('pending', 2))
        self.assertIn(ERROR_TABLE['program_restarted'].explanation, result.items[-1].impact)

    def test_the_local_engine_needs_no_broker_and_its_reconciliation_is_not_an_emergency(self):
        local = state(environment=Environment.LOCAL, market_connection='UNKNOWN')
        self.assertEqual(answer(local).kind, 'ready')
        unreconciled = answer(replace(local, positions=(position(),), reconciliation_verified=False))
        self.assertEqual((unreconciled.kind, len(unreconciled.items)), ('pending', 1))

    def test_the_pause_of_the_broker_engine_is_stale_on_the_local_engine(self):
        result = answer(state(environment=Environment.LOCAL, automatic=PAUSED))
        self.assertEqual(result.kind, 'ready')

    def test_an_unknown_pause_code_reads_as_unknown_and_is_logged(self):
        with self.assertLogs(conclusion.__name__, 'WARNING') as logged:
            result = answer(state(automatic=AutomaticView('PAUSED_WAITING_RESUME', ('brand_new_code',))))
        self.assertEqual(result.text, ui_text('ux2.conclusion.paused').format(ui_text('ux2.unknown_state')))
        self.assertIn('brand_new_code', logged.output[0])

    def test_closed_names_the_next_session_in_taipei_time(self):
        waiting = AutomaticView('WAITING_SESSION', ('daily_waiting_session',), next_session_at=datetime(2026, 12, 24, 1, 0, tzinfo=timezone.utc))
        result = answer(state(automatic=waiting), checklist=preflight(service='preflight_service'))
        self.assertEqual((result.kind, result.action, result.items), ('closed', '', ()))
        self.assertEqual(result.text, ui_text('ux2.conclusion.closed').format('12/24 09:00'))
        closed = OverviewMarketSummary((MarketHealthView('TWSE:2330', 'CLOSED'),))
        result = answer(state(market_health=closed), checklist=None)
        self.assertEqual((result.kind, result.text), ('closed', ui_text('ux2.conclusion.closed').format(ui_text('watch.unknown'))))

    def test_one_open_market_is_not_closed(self):
        mixed = OverviewMarketSummary((MarketHealthView('TWSE:2330', 'CLOSED'), MarketHealthView('TAIFEX:TMF', 'LIVE')))
        self.assertEqual(answer(state(market_health=mixed)).kind, 'ready')

    def test_emergency_facts_need_a_held_position_and_come_first(self):
        unknown = OrderView('o1', 'TWSE:2330', Side.SELL, 1000, 0, QuantityUnit.SHARE, 'UNKNOWN', True)
        cases = {
            'overdue exit': {'automatic': AutomaticView('PAUSED_WAITING_RESUME', ('automatic_overdue_position',))},
            'expired exit': {'automatic': AutomaticView('RUNNING', (), daily_intents=(intent('EXPIRED'),))},
            'invalidated exit': {'automatic': AutomaticView('RUNNING', (), daily_intents=(intent('INVALIDATED'),))},
            'exit not possible': {'issues': (ERROR_TABLE['exit_unavailable'].explanation,)},
            'unknown order': {'orders': (unknown,)},
            'unknown outcome': {'issues': (ERROR_TABLE['outcome_unknown'].explanation,)},
            'unknown forced exit': {'automatic': AutomaticView('PAUSED_WAITING_RESUME', ('order_result_unknown',))},
            'unknown entry cancel': {'automatic': AutomaticView('PAUSED_WAITING_RESUME', ('entry_cancel_unknown',))},
            'unknown exit intent': {'automatic': AutomaticView('RUNNING', (), daily_intents=(intent('UNKNOWN'),))},
            'journal write failed': {'issues': (ERROR_TABLE['journal_failed'].explanation,)},
            'reconciliation interrupted': {'reconciliation_verified': False},
        }
        for name, changes in cases.items():
            with self.subTest(case=name):
                result = answer(state(positions=(position(),), **changes))
                self.assertEqual((result.kind, result.text, result.action), ('emergency', ui_text('ux2.conclusion.emergency'), 'positions'))
                self.assertTrue(result.items)
                without = answer(state(**changes))
                self.assertNotEqual(without.kind, 'emergency', 'nothing is held')
                closed = answer(state(positions=(position(quantity=0),), **changes))
                self.assertNotEqual(closed.kind, 'emergency', 'the lot is closed')

    def test_a_held_position_alone_is_not_an_emergency(self):
        later = (intent('EXPIRED'), replace(intent('READY'), bar_end=datetime(2026, 12, 24, 5, 30, tzinfo=timezone.utc)))
        for name, changes in {
            'normal': {},
            'bought today, not yet sellable': {'positions': (position(sellable_quantity=0, protection='EXIT_BLOCKED'),)},
            'a newer exit replaced the expired one': {'automatic': AutomaticView('RUNNING', (), daily_intents=later)},
            'an expired entry': {'automatic': AutomaticView('RUNNING', (), daily_intents=(intent('EXPIRED', 'ENTRY', ''),))},
        }.items():
            with self.subTest(case=name):
                value = state(positions=(position(),))
                self.assertEqual(answer(replace(value, **changes)).kind, 'ready')

    def test_an_emergency_outranks_open_items_and_the_pause(self):
        value = state(
            positions=(position(),),
            issues=(ERROR_TABLE['risk_rejected'].explanation,),
            automatic=AutomaticView('PAUSED_WAITING_RESUME', ('automatic_overdue_position',)),
        )
        result = answer(value)
        self.assertEqual(result.kind, 'emergency')
        self.assertGreaterEqual(len(result.items), 3)  # the unsent exit, the issue and the pause
        self.assertEqual(len({item.impact for item in result.items}), len(result.items))


class StatusTextTests(unittest.TestCase):
    def test_codes_are_translated_and_unknown_ones_logged(self):
        self.assertEqual(conclusion.engine_text('CONNECTED'), ui_text('dashboard.status.connected'))
        self.assertEqual(conclusion.engine_text('RUNNING'), ui_text('v2.engine_running'))
        self.assertEqual(conclusion.connection_text('DISCONNECTING'), ui_text('ux2.connection.disconnecting'))
        for convert in (conclusion.engine_text, conclusion.connection_text):
            with self.subTest(convert=convert.__name__), self.assertLogs(conclusion.__name__, 'WARNING') as logged:
                self.assertEqual(convert('BRAND_NEW'), ui_text('ux2.unknown_state'))
            self.assertIn('BRAND_NEW', logged.output[0])

    def test_next_action_time_is_the_saved_signal_or_the_next_evaluation(self):
        at = datetime(2026, 12, 24, 1, 0, tzinfo=timezone.utc)
        later = datetime(2026, 12, 23, 1, 5, tzinfo=timezone.utc)
        evaluation = EvaluationStatus(EvaluationCursor('s', 1, 'TMF', '5m', AT), AT, later, 'COMPLETED')
        self.assertEqual(conclusion.next_action_text(state(automatic=AutomaticView('WAITING_SESSION', (), next_session_at=at))), '12/24 09:00')
        self.assertEqual(conclusion.next_action_text(state(automatic=AutomaticView('RUNNING', (), evaluations=(evaluation,)))), '12/23 09:05')
        self.assertEqual(conclusion.next_action_text(state()), ui_text('watch.unknown'))
        stale = state(environment=Environment.LOCAL, automatic=AutomaticView('WAITING_SESSION', (), next_session_at=at))
        self.assertEqual(conclusion.next_action_text(stale), ui_text('watch.unknown'))


if __name__ == '__main__':
    unittest.main()
