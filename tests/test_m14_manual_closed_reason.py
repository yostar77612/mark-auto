"""M14: exact denial-only reason scope when an executable quote has been removed.

Existing full-day owner-close IDs/assertions are untouched. These independent
additive controls use the existing offline manual core and explicit synthetic
calendar windows, never the real SDK or a fabricated executable close price.
"""

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from zoneinfo import ZoneInfo

import test_manual_trading as fixtures
from quantlab.trading.application.contracts import UiAction
from quantlab.trading.application.manual_book import request_for
from quantlab.trading.application.manual_contracts import ManualOrderForm
from quantlab.trading.domain.calendar import TradingCalendar, TradingSession
from quantlab.trading.domain.models import Environment, Side
from quantlab.trading.domain.validation import DomainError


D = Decimal
TAIPEI = ZoneInfo('Asia/Taipei')
US = timedelta(microseconds=1)
SECOND = timedelta(seconds=1)


def calendar(*sessions):
    return TradingCalendar('m14-private-reason-test', 'v1', 'EXPLICIT_SYNTHETIC_TEST_ONLY', tuple(sessions))


class KnownClosedMissingPriceTests(unittest.TestCase):
    def setUp(self):
        self.case = fixtures.ManualCoreTests()
        self.case.setUp()
        self.case.confirm_test()
        self.engine = self.case.engine
        self.service = self.case.service
        self.clock = self.case.clock
        self.native = self.case.native
        self.key = self.case.spec.instrument_id

    def form(self, suffix='preview'):
        return ManualOrderForm(self.case.scope, 'm14-' + suffix, self.key, Side.BUY, 1, D('25000'), D('24950'))

    def day(self, opened=None, closed=None, *, trade_date=None):
        now = self.clock.now().astimezone(TAIPEI)
        return TradingSession(
            now.date() if trade_date is None else trade_date,
            now - timedelta(hours=1) if opened is None else opened,
            now - US if closed is None else closed,
        )

    def missing(self):
        self.engine.quotes.pop(self.key, None)
        self.assertNotIn(self.key, self.engine.quotes)

    def no_send_snapshot(self):
        return (
            tuple(row[0] for row in self.native._seen),
            self.native.financial_queries,
            tuple((trade.order.id, trade.status.status, trade.status.deal_quantity) for trade in self.native.trades),
            self.engine.state.orders,
            self.engine.state.positions,
            self.engine.state.costs,
            self.engine.state.realized_pnl,
            dict(self.engine.quotes),
            dict(self.engine.manual_observations),
        )

    def denied(self, action, code, *, command=None, **kwargs):
        before = self.no_send_snapshot()
        previews = dict(self.service.previews)
        command = self.case.command(action, **kwargs) if command is None else command
        receipt = self.service.execute(command)
        self.assertEqual((receipt.accepted, receipt.code), (False, code))
        self.assertEqual(self.no_send_snapshot(), before)
        self.assertEqual(self.service.previews, previews)
        return receipt

    def test_only_positive_same_day_after_close_and_no_active_session(self):
        now = self.clock.now().astimezone(TAIPEI)
        previous = now - timedelta(days=1)
        following = now + timedelta(days=1)
        closed = self.day(closed=now - 2 * SECOND)
        active_night = TradingSession(following.date(), now - SECOND, now + SECOND, 'NIGHT')
        cases = (
            ('covered-closed', calendar(closed), 'session_closed'),
            ('close-inclusive', calendar(self.day(closed=now)), 'stale_quote'),
            ('one-microsecond-after-close', calendar(self.day()), 'session_closed'),
            ('open-inclusive', calendar(self.day(opened=now, closed=now + SECOND)), 'stale_quote'),
            ('in-window', calendar(self.day(closed=now + SECOND)), 'stale_quote'),
            ('pre-open', calendar(self.day(opened=now + SECOND, closed=now + 2 * SECOND)), 'stale_quote'),
            ('active-night', calendar(closed, active_night), 'stale_quote'),
            ('night-only', calendar(active_night), 'stale_quote'),
            (
                'uncovered-between',
                calendar(TradingSession(previous.date(), previous - SECOND, previous), TradingSession(following.date(), following - SECOND, following)),
                'stale_quote',
            ),
            ('outside-coverage', calendar(TradingSession(previous.date(), previous - SECOND, previous)), 'stale_quote'),
            ('row-wrong-civil-date', calendar(TradingSession(now.date(), previous - SECOND, previous)), 'stale_quote'),
            ('crossing-civil-date', calendar(TradingSession(now.date(), previous, now - SECOND)), 'stale_quote'),
        )
        self.missing()
        for name, current, want in cases:
            with self.subTest(name=name):
                self.engine.calendar = current
                self.denied(UiAction.PREVIEW_MANUAL, want, manual_order=self.form(name))

    def test_missing_price_proof_does_not_trust_unverified_calendar_or_lookup_failure(self):
        current = calendar(self.day())
        self.engine.calendar = SimpleNamespace(
            day_session=current.day_session,
            session_at=current.session_at,
        )
        self.missing()
        self.denied(UiAction.PREVIEW_MANUAL, 'stale_quote', manual_order=self.form('unverified'))
        self.engine.calendar = current
        for method, exc in (
            ('day_session', DomainError('calendar_missing')),
            ('day_session', DomainError('session_closed')),
            ('day_session', RuntimeError('synthetic calendar lookup failure')),
            ('session_at', DomainError('calendar_missing')),
            ('session_at', RuntimeError('synthetic calendar lookup failure')),
        ):
            with self.subTest(method=method, code=str(exc)):
                with patch.object(TradingCalendar, method, side_effect=exc):
                    self.denied(UiAction.PREVIEW_MANUAL, 'stale_quote', manual_order=self.form('lookup-failure'))

    def test_reason_only_clock_requires_aware_taipei_civil_day(self):
        # Direct pure reason classification probes for clocks which the earlier
        # account freshness guard ordinarily rejects before _prepare is reached.
        # No ManualOrderForm is authorized or submitted here.
        original = self.clock.value
        self.missing()
        before = self.no_send_snapshot()
        try:
            local = datetime(2026, 10, 23, 0, 5, tzinfo=TAIPEI)
            self.clock.value = local.astimezone(timezone.utc)
            self.assertNotEqual(self.clock.value.date(), local.date())
            self.engine.calendar = calendar(TradingSession(local.date(), local - timedelta(minutes=5), local - US))
            self.assertEqual(self.service._missing_quote_error().code, 'session_closed')
            self.clock.value = local.replace(tzinfo=None)
            self.assertEqual(self.service._missing_quote_error().code, 'stale_quote')
            self.clock.value = original
            with patch('quantlab.trading.application.manual_trading.ZoneInfo', side_effect=RuntimeError('timezone unavailable')):
                self.assertEqual(self.service._missing_quote_error().code, 'stale_quote')
        finally:
            self.clock.value = original
        self.assertEqual(self.no_send_snapshot(), before)

    def test_earlier_scope_freshness_reconciliation_book_and_catalog_keep_precedence(self):
        self.engine.calendar = calendar(self.day())
        self.missing()
        form = self.form()
        state = self.engine.state
        observations = self.engine.manual_observations
        try:
            self.engine.manual_observations = {}
            self.denied(UiAction.PREVIEW_MANUAL, 'manual_account_observation_required', manual_order=form)
            self.engine.manual_observations = observations
            self.engine.state = replace(state, reconciled=False)
            self.denied(UiAction.PREVIEW_MANUAL, 'reconciliation_required', manual_order=form)
            self.engine.state = replace(state, manual_books=())
            self.denied(UiAction.PREVIEW_MANUAL, 'manual_book_not_enabled', manual_order=form)
            self.engine.state = state
            self.denied(UiAction.PREVIEW_MANUAL, 'instrument_unresolved', manual_order=replace(form, instrument_id='TMF:unknown'))
            command = self.case.command(UiAction.PREVIEW_MANUAL, manual_order=form)
            self.denied(UiAction.PREVIEW_MANUAL, 'state_conflict', command=replace(command, expected_version=command.expected_version + 1))
            self.denied(UiAction.PREVIEW_MANUAL, 'production_orders_disabled', command=replace(command, environment=Environment.LIVE))
            self.engine.state = replace(state, engine_closed=True)
            self.denied(UiAction.PREVIEW_MANUAL, 'state_conflict', manual_order=form)
            self.engine.state = state
            self.engine.storage_failed = True
            self.denied(UiAction.PREVIEW_MANUAL, 'journal_failed', manual_order=form)
        finally:
            self.engine.storage_failed = False
            self.engine.state = state
            self.engine.manual_observations = observations

    def test_present_quote_uses_unchanged_path_without_missing_reason_probe(self):
        before = self.no_send_snapshot()
        with patch.object(self.service, '_missing_quote_error', wraps=self.service._missing_quote_error) as probe:
            self.case.normal('m14-present-positive')
            probe.assert_not_called()
            self.assertEqual(self.no_send_snapshot(), before)
            self.engine.calendar = calendar(self.day())
            self.denied(UiAction.PREVIEW_MANUAL, 'session_closed', manual_order=self.form('present-closed'))
            probe.assert_not_called()
        self.assertIn(self.key, self.engine.quotes)

    def close_near_preview(self):
        # Preserve the existing fixture's explicit day set and all other days;
        # only today has a short synthetic window to exercise an unexpired preview.
        now = self.clock.now()
        close = now + SECOND
        day = now.astimezone(TAIPEI).date()
        current = self.engine.calendar
        self.engine.calendar = replace(
            current,
            sessions=tuple(replace(row, closes_at=close) if row.trade_date == day and row.kind == 'DAY' else row for row in current.sessions),
        )
        return close

    def test_confirmed_unexpired_preview_still_denied_without_admission_or_resend(self):
        close = self.close_near_preview()
        form, preview = self.case.normal('m14-confirmed-closed')
        self.clock.value = close + US
        self.assertLess(self.clock.now(), preview.expires_at)
        self.missing()
        prior = len(self.engine.state.manual_requests)
        self.denied(UiAction.SUBMIT_MANUAL, 'session_closed', manual_order=form)
        saved = request_for(self.engine, form.request_id)
        self.assertEqual((saved.status, saved.outcome_known, saved.reason), ('REJECTED', True, 'session_closed'))
        self.assertFalse(saved.order_id)
        self.assertEqual(len(self.engine.state.manual_requests), prior + 1)
        events = tuple(self.case.journal.events)
        self.denied(UiAction.SUBMIT_MANUAL, 'session_closed', manual_order=form)
        self.assertEqual(request_for(self.engine, form.request_id), saved)
        self.assertEqual(tuple(self.case.journal.events), events)
        self.denied(UiAction.SUBMIT_MANUAL, 'state_conflict', manual_order=replace(form, limit_price=D('24999')))
        self.assertEqual(request_for(self.engine, form.request_id), saved)

    def test_expired_preview_keeps_prior_state_conflict_before_closed_missing_price(self):
        self.close_near_preview()
        form, preview = self.case.normal('m14-confirmed-expired')
        self.clock.value = preview.expires_at
        self.missing()
        self.denied(UiAction.SUBMIT_MANUAL, 'state_conflict', manual_order=form)
        self.assertEqual(request_for(self.engine, form.request_id).reason, 'state_conflict')

    def test_unexpired_preview_in_current_session_keeps_stale_quote(self):
        form, _ = self.case.normal('m14-confirmed-open')
        self.missing()
        self.denied(UiAction.SUBMIT_MANUAL, 'stale_quote', manual_order=form)
        self.assertEqual(request_for(self.engine, form.request_id).reason, 'stale_quote')

    def test_flatten_keeps_early_owned_lot_missing_quote_refusal(self):
        form, _ = self.case.normal('m14-existing-manual-lot')
        self.assertTrue(self.service.execute(self.case.command(UiAction.SUBMIT_MANUAL, manual_order=form)).accepted)
        self.native.fill(self.native.trades[-1], 1, D('25000'))
        self.case.observe()
        lot = self.engine.state.positions[-1]
        self.engine.calendar = calendar(self.day())
        self.missing()
        with patch.object(self.service, '_missing_quote_error', wraps=self.service._missing_quote_error) as probe:
            self.denied(UiAction.FLATTEN, 'stale_quote', target_id=lot.lot_id)
            self.denied(UiAction.FLATTEN, 'exit_unavailable', target_id='wrong-lot')
            self.denied(UiAction.FLATTEN, 'manual_confirmation_required', target_id=lot.lot_id, manual_book=None)
            probe.assert_not_called()


class EarlyDiagnosticMissingPriceTest(unittest.TestCase):
    def test_diagnostic_without_order_form_keeps_own_missing_price_refusal(self):
        case = fixtures.ManualCoreTests()
        case.setUp()
        case.enable()  # not yet passed: reach the original diagnostic quote check
        now = case.clock.now().astimezone(TAIPEI)
        case.engine.calendar = calendar(TradingSession(now.date(), now - SECOND, now - US))
        case.engine.quotes.pop(case.spec.instrument_id)
        before = tuple(row[0] for row in case.native._seen), case.engine.state.orders, case.engine.state.positions
        with patch.object(case.service, '_missing_quote_error', wraps=case.service._missing_quote_error) as probe:
            receipt = case.service.execute(case.command(UiAction.TEST_SIM_ORDER))
            self.assertEqual((receipt.accepted, receipt.code), (False, 'instrument_unresolved'))
            probe.assert_not_called()
        after = tuple(row[0] for row in case.native._seen), case.engine.state.orders, case.engine.state.positions
        self.assertEqual(after, before)
