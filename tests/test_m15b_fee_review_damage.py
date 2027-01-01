"""Second batch: damaged record behaviour (entries, shown reason) and a deferred seal while the record is lost."""

from datetime import timedelta
from decimal import Decimal as D
import unittest

from quantlab.trading.domain.automatic_calendar import calendar_for_instrument
from quantlab.trading.application.contracts import UiAction, UiCommand
from quantlab.trading.application.daily_closes import observe_daily_closes
from quantlab.trading.application.registry import initialize
from quantlab.trading.domain.live_bars import LiveBar
from quantlab.trading.domain.models import HoldingKind
from test_m15b_fee_lifecycle import FeeHarness, taipei
from test_m15b_fee_protection import SIM, _damage_schedule, _deploy_researched_tmf_strategy, _enable_and_resume_automatic, _setup_futures_book
from test_m15b_fee_review_clock import MON, TUE, show


class R2Attack2(unittest.TestCase):
    def setUp(self):
        initialize()

    def test_b1_resume_while_damaged_shows_reason(self):
        h = FeeHarness(self, taipei(MON, 9, 30))
        _setup_futures_book(h)
        self.assertTrue(h.save_fees(tmf=28).accepted)
        _deploy_researched_tmf_strategy(h, name='Held', kind=HoldingKind.CUSTOM, min_days=0, max_days=5)
        _enable_and_resume_automatic(h)
        _damage_schedule(h)
        h.refresh()
        h.bundle.pump()
        state = h.bundle.snapshot(h.alias)
        print('B1 before stop', 'paused', h.engine.state.automatic.auto_paused, 'reasons', state.automatic.reasons)
        stop = h.bundle.execute(UiCommand(UiAction.STOP_NEW, state.version, environment=SIM, account_ref=h.alias))
        state = h.bundle.snapshot(h.alias)
        resume = h.bundle.execute(UiCommand(UiAction.AUTO_RESUME, state.version, environment=SIM, account_ref=h.alias))
        h.bundle.pump()
        h.refresh()
        h.bundle.pump()
        state = h.bundle.snapshot(h.alias)
        print(
            'B1 stop',
            stop.accepted,
            stop.code,
            'resume',
            resume.accepted,
            resume.code,
            'paused',
            h.engine.state.automatic.auto_paused,
            'reasons',
            state.automatic.reasons,
        )
        self.assertIn('fee_schedule_invalid', state.automatic.reasons)

    def test_b2_close_captured_but_not_sealed_then_record_lost_after_activation(self):
        h = FeeHarness(self, taipei(MON, 10, 0))
        h.enable_book_and_strategy()
        self.assertTrue(h.save_fees(tmf=20).accepted)
        session = calendar_for_instrument(h.calendar, h.spec).day_session(MON)
        h.clock.value = session.closes_at - timedelta(seconds=2)
        h.sdk.price = 20000
        h.refresh()
        h.clock.value = session.closes_at
        h.sdk.emit_quote(20000)
        h.bundle.manual_runtime.pump_quotes(h.engine)
        bar = LiveBar(h.spec.instrument_id, session.opens_at, session.closes_at, MON, 'DAY', D(20000), D(20000), D(20000), D(20000), 10, final=True)
        observe_daily_closes(h.engine, (bar,))
        print('B2 quotes', len(h.engine.state.daily_closing_quotes), 'closes', len(h.engine.state.daily_account_closes))
        h.clock.value = taipei(TUE, 9, 30)
        h.refresh()
        show('B2 Tuesday before damage', h)
        _damage_schedule(h)
        h.refresh()
        h.refresh()
        try:
            observe_daily_closes(h.engine, ())
        except Exception as error:
            print('B2 observe raised', getattr(error, 'code', repr(error)))
        show('B2 after observe while damaged', h)
        self.assertNotIn('daily_close_unverified', h.engine.state.issues)


if __name__ == '__main__':
    unittest.main()
