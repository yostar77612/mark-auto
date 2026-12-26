"""UX-2 AC2: the overview's one-sentence answer, its priority, and when it must not say that trading is possible."""

import ast
from dataclasses import replace
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path
import unittest
from unittest.mock import patch

from desktop_app.features.trading import conclusion
from desktop_app.strings.catalog import ui_text
from quantlab.trading.application.contracts import (
    AutomaticView,
    DailyIntentView,
    EvaluationStatus,
    MarketHealthView,
    MarketView,
    OrderView,
    OverviewMarketSummary,
    PositionView,
    ReconciliationView,
    StrategyView,
    UiState,
)
from quantlab.trading.application.errors import ERROR_TABLE
from quantlab.trading.application.preflight import PreflightCheck, PreflightView
from quantlab.trading.application.sinopac_contracts import SinopacConnectionView
from quantlab.trading.domain.auto_cycle import EvaluationCursor
from quantlab.trading.domain.models import Environment, HoldingKind, Market, QuantityUnit, Side

TEXTS = {code: (text.explanation, text.action) for code, text in ERROR_TABLE.items()}
DAY = date(2026, 12, 23)
AT = datetime(2026, 12, 23, 2, 0, tzinfo=timezone.utc)  # 10:00 in Taipei: every product is in its session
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
        market_health=OverviewMarketSummary((MarketHealthView('TWSE:2330', 'LIVE'),)),
    )
    return replace(base, **changes)


def position(**changes):
    base = PositionView(
        'lot-1', 'TWSE:2330', 's1', 1, 'SWING:3-5', 1000, QuantityUnit.SHARE, 1000, '2026-12-22', 1, '2026-12-25', 'LOCAL_DAY_ONLY', '', 'MANAGED'
    )
    return replace(base, **changes)


def intent(phase, action='EXIT', lot='lot-1'):
    return DailyIntentView('s1', 1, 'TWSE:2330', action, lot, AT, AT, DAY.isoformat(), AT, AT, phase)


def answer(value=None, *, reachable=True, checklist=..., texts=TEXTS, previewing=False, now=AT):
    value = state() if value is None else value
    checklist = preflight() if checklist is ... else checklist
    return conclusion.conclude(value, reachable=reachable, preflight=checklist, texts=texts, now=now, previewing=previewing)


def health(*rows, **errors):
    return OverviewMarketSummary(tuple(MarketHealthView(name, freshness, errors.get('history', '')) for name, freshness in rows))


def strategy(instrument='TWSE:2330', stage='ACTIVE'):
    return StrategyView('s1', 'S', 1, Market.STOCK, instrument, HoldingKind.SWING, 'SWING:3-5', stage, ACCOUNT, Environment.BROKER_SIMULATION, 'e')


def quoted(instrument, availability):
    return MarketView(instrument, Market.STOCK, QuantityUnit.SHARE, None, '', availability, 'SHIOAJI')


def impacts(result):
    return [item.impact for item in result.items]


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
        self.assertEqual((result.kind, result.action, len(result.items)), ('pending', 'pending', 4))
        self.assertEqual(result.items[3].impact, ui_text('ux2.item.unreconciled'))
        self.assertEqual(result.items[0].text, issue.explanation + '\n' + ui_text('ux2.next_step').format(issue.action))
        self.assertEqual(result.items[1].text, 'a text nobody knows')
        self.assertIn('TWSE:2330', result.items[2].impact)
        self.assertEqual(result.items[2].next_step, ui_text('ux2.item.reconciliation_next'))

    def test_paused_says_why_and_offers_the_preparation(self):
        result = answer(state(automatic=PAUSED))
        self.assertEqual((result.kind, result.action, len(result.items)), ('paused', 'prepare', 1))
        self.assertEqual((result.items[0].impact, result.items[0].next_step), (result.text, ui_text('ux2.item.paused_next')))
        self.assertEqual(result.text, ui_text('ux2.conclusion.paused').format(ERROR_TABLE['program_restarted'].explanation))
        restarted = state(automatic=PAUSED, reconciliation_verified=False, engine_state='WAITING_RECONCILIATION')
        result = answer(restarted, checklist=None)
        self.assertEqual((result.kind, len(result.items), result.prepare), ('pending', 3, True))
        self.assertEqual(result.items[0].next_step, ui_text('ux2.item.stopped_prepare'))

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
        shut = OverviewMarketSummary((MarketHealthView('TWSE:2330', 'CLOSED'),))
        result = answer(state(automatic=waiting, market_health=shut), checklist=preflight(service='preflight_service'))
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


class ProvenNormalTests(unittest.TestCase):
    """Review 1: ready only when the facts prove it; anything else is listed."""

    def assert_not_ready(self, value, **options):
        result = answer(value, **options)
        self.assertEqual(result.kind, 'pending', result)
        self.assertEqual(result.text, ui_text('ux2.conclusion.pending').format(len(result.items)))
        self.assertTrue(all(item.impact and item.next_step for item in result.items), result.items)
        return result

    def test_market_data_that_is_not_proven_live_is_never_ready(self):
        both = (strategy(), strategy('TAIFEX:TMF'))  # what does not trade is covered by test_ux2_market_judgement
        cases = {
            'no health at all': {'market_health': OverviewMarketSummary()},
            'unknown': {'market_health': health(('TWSE:2330', 'UNKNOWN'))},
            'delayed': {'market_health': health(('TWSE:2330', 'DELAYED'))},
            'live and unknown': {'strategies': both, 'market_health': health(('TWSE:2330', 'LIVE'), ('TAIFEX:TMF', 'UNKNOWN'))},
            'live and delayed': {'strategies': both, 'market_health': health(('TWSE:2330', 'LIVE'), ('TAIFEX:TMF', 'DELAYED'))},
            'closed and unknown': {'market_health': health(('TWSE:2330', 'CLOSED'), ('TAIFEX:TMF', 'UNKNOWN'))},
            'closed and delayed': {'market_health': health(('TWSE:2330', 'CLOSED'), ('TAIFEX:TMF', 'DELAYED'))},
            'quotes stale': {'strategies': both[:1], 'quote_status': 'STALE'},
            'no quotes': {'strategies': both[:1], 'quote_status': 'NO_DATA'},
            'unknown quote status': {'strategies': both[:1], 'quote_status': 'SOMETHING'},
            'source error': {'market_data_error': 'market_data_login_failed'},
            'unknown source error': {'market_data_error': 'a_brand_new_source_error'},
            'history error': {'market_health': health(('TWSE:2330', 'LIVE'), history='history_query_failed')},
            'broker says disconnected': {'sinopac_connection': SinopacConnectionView(phase='DISCONNECTED')},
            'broker still connecting': {'sinopac_connection': SinopacConnectionView(phase='CONNECTING')},
            'market says disconnected': {'market_connection': 'DISCONNECTED'},
        }
        for name, changes in cases.items():
            with self.subTest(case=name):
                self.assert_not_ready(state(**changes))

    def test_any_automatic_reason_while_running_is_never_ready(self):
        for code in (
            'kline_store_checking',
            'api_key_expired',
            'fee_schedule_expired',
            'market_data_unavailable',
            'settings_error',
            'a_reason_nobody_knows',
        ):
            with self.subTest(code=code):
                result = self.assert_not_ready(state(automatic=AutomaticView('RUNNING', (code,))))
                explanation = TEXTS[code][0] if code in TEXTS else ui_text('ux2.unknown_state')
                self.assertEqual(impacts(result), [ui_text('ux2.item.automatic').format(explanation)])

    def test_only_the_instruments_that_trade_have_to_be_live(self):
        mine = state(strategies=(strategy(),), markets=(quoted('TWSE:2330', 'FRESH'),), quote_status='STALE')
        self.assertEqual(answer(replace(mine, market_health=health(('TWSE:2330', 'LIVE'), ('TWSE:9999', 'DELAYED')))).kind, 'ready')
        self.assert_not_ready(replace(mine, market_health=health(('TWSE:2330', 'DELAYED'), ('TWSE:9999', 'LIVE'))))
        self.assert_not_ready(replace(mine, markets=(quoted('TWSE:2330', 'STALE'),)))
        self.assert_not_ready(replace(mine, markets=()))  # no per-instrument fact left: the summary says stale
        # The trading instrument is not on the watch list: the engine's own quote of it decides, the feed only has to run.
        self.assertEqual(answer(replace(mine, market_health=health(('TAIEX', 'LIVE'), ('TWSE:9999', 'DELAYED')))).kind, 'ready')
        self.assert_not_ready(replace(mine, market_health=health(('TAIEX', 'DELAYED'))))
        self.assert_not_ready(replace(mine, market_health=OverviewMarketSummary()))
        held = state(positions=(position(),), markets=(quoted('TWSE:2330', 'FRESH'),), market_health=health(('TWSE:2330', 'DELAYED'), ('TAIEX', 'LIVE')))
        self.assert_not_ready(held)
        retired = state(strategies=(strategy('TWSE:1111', 'RETIRED'),), market_health=health(('TWSE:2330', 'LIVE'), ('TWSE:1111', 'DELAYED')))
        self.assertEqual(answer(retired).kind, 'ready', 'a quiet stock that nothing trades does not count')
        self.assert_not_ready(replace(retired, strategies=(strategy('TWSE:1111'),)))

    def test_open_items_count_the_failed_checks_and_the_stop_as_well(self):
        value = state(issues=(ERROR_TABLE['risk_rejected'].explanation,), engine_state='STOPPED')
        result = self.assert_not_ready(value, checklist=preflight(permission='preflight_permission'))
        self.assertEqual(len(result.items), 3, result.items)
        self.assertIn(ui_text('ux2.item.stopped'), impacts(result))

    def test_closed_never_hides_open_items(self):
        waiting = AutomaticView('WAITING_SESSION', ('daily_waiting_session',), next_session_at=datetime(2026, 12, 24, 1, 0, tzinfo=timezone.utc))
        closed = health(('TWSE:2330', 'CLOSED'))
        after_hours = preflight(blocked=True, market='preflight_market', service='preflight_service')
        base = state(automatic=waiting, market_health=closed, quote_status='STALE')
        self.assertEqual(answer(base, checklist=after_hours, previewing=True).kind, 'closed', 'what a closed market explains')
        for name, changes in {
            'stopped': {'engine_state': 'STOPPED'},
            'unreconciled': {'reconciliation_verified': False},
            'market disconnected': {'market_connection': 'DISCONNECTED'},
            'broker disconnected': {'sinopac_connection': SinopacConnectionView(phase='DISCONNECTED')},
            'a settings problem': {'automatic': replace(waiting, reasons=('api_key_expired', 'daily_waiting_session'))},
        }.items():
            with self.subTest(case=name):
                self.assert_not_ready(replace(base, **changes), checklist=after_hours, previewing=True)
        self.assert_not_ready(base, checklist=preflight(permission='preflight_permission'), previewing=True)
        recorded = self.assert_not_ready(base, checklist=after_hours)  # the day's record really is latched
        self.assertIn(ui_text('ux2.item.blocked_today'), impacts(recorded))
        self.assertEqual(answer(replace(base, positions=(position(),), reconciliation_verified=False)).kind, 'emergency')

    def test_a_session_in_progress_waits_for_quotes_instead_of_reading_closed(self):
        past, future = datetime(2026, 12, 22, 1, 0, tzinfo=timezone.utc), datetime(2026, 12, 24, 1, 0, tzinfo=timezone.utc)
        for name, moment, rows in (
            ('quotes late', past, (('TWSE:2330', 'DELAYED'),)),
            ('quotes live', None, (('TWSE:2330', 'LIVE'),)),
            ('live before a later window', future, (('TWSE:2330', 'LIVE'),)),
            ('nothing known', None, ()),
            ('only a past time', past, ()),
        ):
            with self.subTest(case=name):
                waiting = AutomaticView('WAITING_SESSION', ('daily_waiting_session',), next_session_at=moment)
                result = self.assert_not_ready(state(automatic=waiting, market_health=health(*rows)))
                self.assertIn(ui_text('ux2.item.waiting'), impacts(result))
        waiting = AutomaticView('WAITING_SESSION', ('daily_waiting_session',), next_session_at=past)
        result = answer(state(automatic=waiting, market_health=health(('TWSE:2330', 'CLOSED'))))
        self.assertEqual((result.kind, result.text), ('closed', ui_text('ux2.conclusion.closed').format(ui_text('watch.unknown'))))

    def test_an_unknown_result_is_listed_once_and_names_a_button_that_exists(self):
        value = state(
            positions=(position(),),
            orders=(OrderView('o1', 'TWSE:2330', Side.SELL, 1000, 0, QuantityUnit.SHARE, 'UNKNOWN', True),),
            issues=(ERROR_TABLE['outcome_unknown'].explanation,),
            automatic=AutomaticView('PAUSED_WAITING_RESUME', ('order_result_unknown',)),
        )
        result = answer(value)
        self.assertEqual(result.kind, 'emergency')
        unknown = [item for item in result.items if '結果' in item.impact or '是否已被接受' in item.impact]
        self.assertEqual([item.impact for item in unknown], [ui_text('ux2.item.result_unknown')], result.items)
        self.assertIn(ui_text('v2.reconcile'), unknown[0].next_step)
        conflict = ERROR_TABLE['state_conflict'].explanation
        listed = answer(state(automatic=AutomaticView('PAUSED_WAITING_RESUME', ('state_conflict',)), issues=(conflict,)))
        self.assertEqual(impacts(listed), [conflict, ui_text('ux2.item.paused')], 'the reason is not said twice')
        flat = answer(state(issues=(ERROR_TABLE['outcome_unknown'].explanation,)))
        self.assertEqual(impacts(flat), [ui_text('ux2.item.result_unknown')])

    def test_the_preparation_is_offered_whenever_the_broker_engine_is_paused(self):
        paused = state(automatic=PAUSED, positions=(position(),), reconciliation_verified=False)
        self.assertEqual((answer(paused).kind, answer(paused).prepare), ('emergency', True))
        conflict = state(automatic=AutomaticView('PAUSED_WAITING_RESUME', ('state_conflict',)), issues=(ERROR_TABLE['state_conflict'].explanation,))
        self.assertEqual((answer(conflict).kind, answer(conflict).prepare), ('pending', True))
        self.assertTrue(answer(state(automatic=PAUSED)).prepare)
        for environment in (Environment.LOCAL, Environment.LIVE):
            with self.subTest(environment=environment.value):
                self.assertFalse(answer(replace(paused, environment=environment)).prepare)
        self.assertFalse(answer().prepare)

    def test_no_next_step_asks_to_press_the_check_that_records_the_day(self):
        for checklist in (None, preflight(market='preflight_market')):
            result = answer(checklist=checklist)
            self.assertFalse([item for item in result.items if ui_text('u4.check_now') in item.next_step], result.items)
        stopped = answer(state(automatic=PAUSED, engine_state='STOPPED'))
        self.assertIn(ui_text('ux2.action.prepare'), stopped.items[0].next_step)

    def test_a_preview_that_merely_fails_is_not_called_a_blocked_day(self):
        failing = preflight(blocked=True, market='preflight_market')
        self.assertNotIn(ui_text('ux2.item.blocked_today'), impacts(answer(checklist=failing, previewing=True)))
        self.assertIn(ui_text('ux2.item.blocked_today'), impacts(answer(checklist=failing)))
        self.assertIn(ui_text('ux2.item.blocked_today'), impacts(answer(checklist=preflight(blocked=True), previewing=True)))

    def test_unknown_codes_are_logged_once_each(self):
        odd = AutomaticView('A_STATE_SEEN_ONCE', ())
        with self.assertLogs(conclusion.__name__, 'WARNING') as logged:
            answer(state(automatic=odd))
            answer(state(automatic=odd))
            failed = PreflightView(ACCOUNT, DAY, AT, (PreflightCheck('market', 'FAIL', 'a_check_code_seen_once'),), False)
            answer(checklist=failed)
        self.assertEqual(len([line for line in logged.output if 'A_STATE_SEEN_ONCE' in line]), 1, logged.output)
        self.assertEqual(len([line for line in logged.output if 'a_check_code_seen_once' in line]), 1, logged.output)


class StatusTextTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(conclusion, '_logged', set()))  # logged once a process, whichever test came first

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


class NoticeMonitorConclusionTests(unittest.TestCase):
    """Halted, silent or refused notice monitoring must prevent false 'ready' without overriding urgent emergencies."""

    def _notice(self, code: str, action_code: str, *, ended=None, level='URGENT'):
        from quantlab.trading.application.notice_contracts import NoticeView

        return NoticeView(f'desktop:{code}:1', level, code, AT, AT, ended_at=ended, position='UNKNOWN', action_code=action_code)

    def test_silent_halted_or_refused_notice_monitor_never_says_ready_or_closed(self):
        closed_market = state(market_health=health(('TWSE:2330', 'CLOSED')))
        for code, action_code, expected_impact in (
            ('ENGINE_SILENT', 'RESTART_AND_RECONCILE', ui_text('notice.what.ENGINE_SILENT')),
            ('NOTICES_STOPPED', 'RESTART_AND_RECONCILE', ui_text('notice.state.STOPPED')),
            ('NOTICES_STOPPED', 'RESTART_WHEN_FLAT', ui_text('notice.state.STOPPED')),
            ('READS_REFUSED', 'CHECK_BROKER_POSITION', ui_text('noticeui.reads_refused')),
        ):
            active = (self._notice(code, action_code),)
            with self.subTest(code=code, action=action_code):
                ready_res = conclusion.conclude(state(), reachable=True, preflight=preflight(), texts=TEXTS, now=AT, notices=active)
                self.assertEqual((ready_res.kind, ready_res.action), ('pending', 'pending'))
                self.assertNotIn(ui_text('ux2.conclusion.ready'), ready_res.text)
                self.assertIn(expected_impact, impacts(ready_res))
                self.assertTrue(all(item.impact and item.next_step for item in ready_res.items))

                closed_res = conclusion.conclude(closed_market, reachable=True, preflight=preflight(), texts=TEXTS, now=AT, notices=active)
                self.assertEqual((closed_res.kind, closed_res.action), ('pending', 'pending'))
                self.assertIn(expected_impact, impacts(closed_res))

            ended = (self._notice(code, action_code, ended=AT),)
            recovered = conclusion.conclude(state(), reachable=True, preflight=preflight(), texts=TEXTS, now=AT, notices=ended)
            self.assertEqual(recovered.kind, 'ready')

    def test_legitimate_urgent_emergency_and_engine_fault_outrank_notice_monitor_halt(self):
        active = (self._notice('ENGINE_SILENT', 'RESTART_AND_RECONCILE'),)
        emergency_state = state(positions=(position(),), reconciliation_verified=False)
        emergency_res = conclusion.conclude(emergency_state, reachable=True, preflight=preflight(), texts=TEXTS, now=AT, notices=active)
        self.assertEqual((emergency_res.kind, emergency_res.action), ('emergency', 'positions'))
        self.assertIn(ui_text('notice.what.ENGINE_SILENT'), impacts(emergency_res))

        faulted_state = state(automatic=AutomaticView('PAUSED_WAITING_RESUME', (conclusion.ENGINE_FAULT,)))
        faulted_res = conclusion.conclude(faulted_state, reachable=True, preflight=preflight(), texts=TEXTS, now=AT, notices=active)
        self.assertEqual(faulted_res.kind, 'pending')
        self.assertEqual(faulted_res.text, ERROR_TABLE[conclusion.ENGINE_FAULT].explanation)


if __name__ == '__main__':
    unittest.main()
