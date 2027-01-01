"""Control for B2 (no damage), and B2 followed by an exact repair and restart."""

from datetime import timedelta
from decimal import Decimal as D
import unittest

from quantlab.trading.application.daily_closes import observe_daily_closes
from quantlab.trading.application.registry import initialize
from quantlab.trading.domain.automatic_calendar import calendar_for_instrument
from quantlab.trading.domain.live_bars import LiveBar
from test_m15b_fee_lifecycle import FeeHarness, taipei
from test_m15b_fee_protection import _damage_schedule
from test_m15b_fee_review_clock import MON, TUE, WED, show


def captured_not_sealed(test):
    h = FeeHarness(test, taipei(MON, 10, 0))
    h.enable_book_and_strategy()
    test.assertTrue(h.save_fees(tmf=20).accepted)
    session = calendar_for_instrument(h.calendar, h.spec).day_session(MON)
    h.clock.value = session.closes_at - timedelta(seconds=2)
    h.sdk.price = 20000
    h.refresh()
    h.clock.value = session.closes_at
    h.sdk.emit_quote(20000)
    h.bundle.manual_runtime.pump_quotes(h.engine)
    bar = LiveBar(h.spec.instrument_id, session.opens_at, session.closes_at, MON, 'DAY', D(20000), D(20000), D(20000), D(20000), 10, final=True)
    observe_daily_closes(h.engine, (bar,))
    h.clock.value = taipei(TUE, 9, 30)
    h.refresh()
    return h


class R2Attack3(unittest.TestCase):
    def setUp(self):
        initialize()

    def test_c1_without_damage(self):
        h = captured_not_sealed(self)
        observe_daily_closes(h.engine, ())
        show('C1 no damage', h)
        self.assertNotIn('daily_close_unverified', h.engine.state.issues)

    def test_c2_damage_then_repair(self):
        h = captured_not_sealed(self)
        store = h.bundle.sinopac_connection.maintenance.store
        good = store.load()
        _damage_schedule(h)
        h.refresh()
        h.refresh()
        observe_daily_closes(h.engine, ())
        h.bundle.sinopac_connection.maintenance.store.save(good)
        h.clock.value = taipei(WED, 9, 30)
        h.start()
        show('C2 after repair and restart', h)
        self.assertNotIn('daily_close_unverified', h.engine.state.issues)
