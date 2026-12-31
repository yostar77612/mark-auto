"""M15-B part 1 integration tests: B2 refusals and A1 base-calendar proofs.

Each non-rollover change alone must be refused on the real runtime stack,
keeping today's refusal reason (close_calendar_changed), sending zero orders,
and keeping automatic trading paused and stopped.
"""

from dataclasses import replace
from datetime import date, datetime, time, timedelta
from decimal import Decimal
import sqlite3
import unittest
from unittest.mock import patch

import full_day_rehearsal as rehearsal
from quantlab.trading.application.context import Catalog
from quantlab.trading.application.daily_closes import ClosingQuote, _financial_fingerprint
from quantlab.trading.application.daily_retention import order_digest
from quantlab.trading.application.manual_book import ManualRequest
from quantlab.trading.application.manual_contracts import ManualScope
from quantlab.trading.application.state import LocalOrder
from quantlab.trading.domain import automatic_calendar
from quantlab.trading.domain.automatic_calendar import TAIPEI
from quantlab.trading.domain.live_bars import LiveBar
from quantlab.trading.domain.models import (
    Environment,
    HoldingKind,
    HoldingPolicy,
    OrderPlan,
    OrderStatus,
    PositionLot,
    QuantityUnit,
    Quote,
    Reservation,
    Side,
)
from quantlab.trading.runtime.sinopac_calendar import built_in_calendar
from test_m12_preparation import failed
from test_m15b_roll_b1 import D0, D1, EXP, RolloverRehearsal, stock_page

D = Decimal
SIM = Environment.BROKER_SIMULATION


class M15bRolloverB2RefusalTests(unittest.TestCase):
    def _assert_refused(self, app: RolloverRehearsal, *, orders_since: int, expected_logins: int, min_calls: int = 1):
        view = app.prepare()
        self.assertFalse(view.ready, view)
        baseline = app.baseline_item(view)
        self.assertEqual((baseline.state, baseline.code), ('FAIL', 'close_calendar_changed'), failed(view))
        receipt = app.confirm(view)
        self.assertFalse(receipt.accepted)
        app.assert_invariants(
            orders_since=orders_since,
            expected_new_orders=0,
            expected_broker_pos={},
            expected_ledger_pos={},
            expected_logins=expected_logins,
            expected_paused=True,
            expected_stopped=True,
            min_comparator_calls=min_calls,
        )

    def test_b2_refused_calendar_version_changed_across_restart(self):
        app = RolloverRehearsal(self, with_stock=False, include_next=True, mxf=True, start_day=D0)
        app.setup_day0()
        app.seal_day(D0, fut_price=D('29000'))
        base = built_in_calendar()
        app.base_calendar_override = replace(base, version=base.version + '-v2')
        orders_mark = app.broker.requests
        app.restart(rehearsal.taipei(D1, 9, 5), wait_rollover=True, run_diagnostic=False)
        self._assert_refused(app, orders_since=orders_mark, expected_logins=2, min_calls=1)

    def test_b2_refused_holiday_removed_across_restart(self):
        app = RolloverRehearsal(self, with_stock=False, include_next=True, mxf=True, start_day=D0)
        app.setup_day0()
        app.seal_day(D0, fut_price=D('29000'))
        base = built_in_calendar()
        # Drop an unrelated future trading day (2027-06-01) as an added holiday.
        sessions = tuple(row for row in base.sessions if row.trade_date != date(2027, 6, 1))
        app.base_calendar_override = replace(base, sessions=sessions)
        orders_mark = app.broker.requests
        app.restart(rehearsal.taipei(D1, 9, 5), wait_rollover=True, run_diagnostic=False)
        self._assert_refused(app, orders_since=orders_mark, expected_logins=2, min_calls=1)

    def test_b2_refused_projected_day_hours_changed_across_restart(self):
        """A1 proof: changing projected DAY hours changes the hashed calendar version and is refused after restart."""
        app = RolloverRehearsal(self, with_stock=False, include_next=True, mxf=True, start_day=D0)
        app.setup_day0()
        app.seal_day(D0, fut_price=D('29000'))
        orders_mark = app.broker.requests
        with patch.object(automatic_calendar, 'TMF_CLOSE', time(13, 40)):
            automatic_calendar.calendar_for_instrument.cache_clear()
            automatic_calendar.automatic_day_calendar.cache_clear()
            try:
                app.restart(rehearsal.taipei(D1, 9, 5), wait_rollover=True, run_diagnostic=False)
                self._assert_refused(app, orders_since=orders_mark, expected_logins=2, min_calls=1)
            finally:
                automatic_calendar.calendar_for_instrument.cache_clear()
                automatic_calendar.automatic_day_calendar.cache_clear()

    def test_b2_refused_raw_base_hours_changed_in_process(self):
        """Raw base.sessions hours altered without bumping version is refused in-process."""
        app = RolloverRehearsal(self, with_stock=False, include_next=True, mxf=True, start_day=D0)
        app.setup_day0()
        app.seal_day(D0, fut_price=D('29000'))
        base = built_in_calendar()
        altered = tuple(
            replace(row, opens_at=row.opens_at + timedelta(minutes=1)) if row.trade_date == D1 else row
            for row in base.sessions
        )
        app.base_calendar_override = replace(base, sessions=altered)
        orders_mark = app.broker.requests
        app.advance_and_renew(rehearsal.taipei(D1, 9, 5), wait_rollover=True)
        self._assert_refused(app, orders_since=orders_mark, expected_logins=1, min_calls=1)

    def test_b2_refused_stock_facts_changed_alongside_rollover(self):
        app = RolloverRehearsal(self, with_stock=True, include_next=True, mxf=True, start_day=D0)
        app.setup_day0()
        app.seal_day(D0, stock_price=D('100'), fut_price=D('29000'))
        # Public stock page reports a changed CFI class (ETF instead of ordinary equity -> different tick table).
        app.page_bytes = stock_page(D1, cfi=b'CEOGEU')
        orders_mark = app.broker.requests
        app.advance_and_renew(rehearsal.taipei(D1, 9, 5), wait_rollover=True)
        self._assert_refused(app, orders_since=orders_mark, expected_logins=1, min_calls=1)

    def test_b2_refused_removed_contract_alongside_rollover(self):
        app = RolloverRehearsal(self, with_stock=False, include_next=True, mxf=True, start_day=D0)
        app.setup_day0()
        app.seal_day(D0, fut_price=D('29000'))
        orders_mark = app.broker.requests
        app.advance_and_renew(rehearsal.taipei(D1, 9, 5), wait_rollover=True)
        # Drop TMF:202701 from the active engine catalog & adapter bindings while TMF:202703 is present.
        with app.bundle.lock, app.engine.lock:
            kept_specs = tuple(s for s in app.engine.catalog.instruments if s.instrument_id != 'TMF:202701')
            app.engine.catalog = Catalog(kept_specs)
            app.bundle.manual_runtime.adapter.bindings.pop('TMF:202701', None)
            app.engine.rollover_witnesses = ()
            app.engine.rollover_pending = False
        app.bundle.manual_runtime.rollover.reset()
        app.bundle.manual_runtime.rollover.sync()
        app.wait_rollover()
        self._assert_refused(app, orders_since=orders_mark, expected_logins=1, min_calls=2)

    def test_b2_refused_new_month_had_order_on_sealed_day(self):
        app = RolloverRehearsal(self, with_stock=False, include_next=True, mxf=True, start_day=D0)
        app.setup_day0()
        app.seal_day(D0, fut_price=D('29000'))
        # Record a canceled/rejected order on TMF:202703 on D0 and re-pin close digests so only rollover history rejects it.
        orders_mark = app.broker.requests
        app.advance_and_renew(rehearsal.taipei(D1, 9, 5), wait_rollover=True)
        t_d0 = rehearsal.taipei(D0, 10, 0)
        plan = OrderPlan(
            'mar-d0-ord',
            app.fut_alias,
            SIM,
            'TMF:202703',
            'm15b-fut-5m',
            1,
            Side.BUY,
            1,
            QuantityUnit.CONTRACT,
            D('29000'),
            D('28900'),
            False,
            t_d0,
            t_d0 + timedelta(minutes=5),
            app.engine.state.version,
        )
        policy = HoldingPolicy(HoldingKind.CUSTOM, 0, 10)
        res = Reservation('mar-d0-ord', app.fut_alias, 'TMF:202703', 'g', D('0'), D('0'), 0, OrderStatus.CANCELED)
        order = LocalOrder('mar-d0-ord', 'mar-d0-key', '0' * 64, plan, policy, res, OrderStatus.CANCELED, fill_count_day=D0)
        with app.bundle.lock, app.engine.lock:
            state = replace(app.engine.state, orders=(*app.engine.state.orders, order))
            app.engine.state = state
            # Re-pin close financial fingerprint & order digest so _changed(engine, close) stays False.
            closes = []
            for row in app.engine.state.daily_account_closes:
                if row.account_ref == app.fut_alias and row.trade_date == D0:
                    dig, cnt = order_digest(app.engine, app.fut_alias, row.as_of)
                    row = replace(row, ledger_fingerprint=_financial_fingerprint(app.engine, app.fut_alias), order_digest=dig, order_count=cnt)
                closes.append(row)
            app.engine._persist('b2_test_mar_order_on_d0', replace(app.engine.state, daily_account_closes=tuple(closes)))
            app.engine.rollover_witnesses = ()
        app.bundle.manual_runtime.rollover.reset()
        app.bundle.manual_runtime.rollover.sync()
        app.wait_rollover()
        self._assert_refused(app, orders_since=orders_mark, expected_logins=1, min_calls=2)

    def test_b2_refused_new_month_had_manual_request_on_sealed_day(self):
        app = RolloverRehearsal(self, with_stock=False, include_next=True, mxf=True, start_day=D0)
        app.setup_day0()
        app.seal_day(D0, fut_price=D('29000'))
        orders_mark = app.broker.requests
        app.advance_and_renew(rehearsal.taipei(D1, 9, 5), wait_rollover=True)
        t_d0 = rehearsal.taipei(D0, 10, 0)
        plan = OrderPlan(
            'mar-d0-req',
            app.fut_alias,
            SIM,
            'TMF:202703',
            'm15b-fut-5m',
            1,
            Side.BUY,
            1,
            QuantityUnit.CONTRACT,
            D('29000'),
            D('28900'),
            False,
            t_d0,
            t_d0 + timedelta(minutes=5),
            app.engine.state.version,
        )
        scope = ManualScope('sinopac-simulation', 0, SIM, app.fut_alias, 'g', 1)
        req = ManualRequest(scope, 'mar-req-id', 'SUBMIT', '0' * 64, plan=plan, status='REJECTED', outcome_known=True, reason='risk_rejected')
        with app.bundle.lock, app.engine.lock:
            app.engine._persist('b2_test_mar_request_on_d0', replace(app.engine.state, manual_requests=(*app.engine.state.manual_requests, req)))
            app.engine.rollover_witnesses = ()
        app.bundle.manual_runtime.rollover.reset()
        app.bundle.manual_runtime.rollover.sync()
        app.wait_rollover()
        self._assert_refused(app, orders_since=orders_mark, expected_logins=1, min_calls=2)

    def test_b2_refused_new_month_had_position_on_sealed_day(self):
        app = RolloverRehearsal(self, with_stock=False, include_next=True, mxf=True, start_day=D0)
        app.setup_day0()
        app.seal_day(D0, fut_price=D('29000'))
        orders_mark = app.broker.requests
        app.advance_and_renew(rehearsal.taipei(D1, 9, 5), wait_rollover=True)
        lot = PositionLot(
            'mar-lot-d0',
            app.fut_alias,
            'TMF:202703',
            'm15b-fut-5m',
            1,
            HoldingPolicy(HoldingKind.CUSTOM, 0, 10),
            0,  # closed historical lot still belongs to D0 history
            D('29000'),
            D0,
            0,
            holding_origin_trade_date=D0,
        )
        with app.bundle.lock, app.engine.lock:
            app.engine.state = replace(app.engine.state, positions=(*app.engine.state.positions, lot))
            closes = tuple(
                replace(row, ledger_fingerprint=_financial_fingerprint(app.engine, app.fut_alias))
                if row.account_ref == app.fut_alias and row.trade_date == D0
                else row
                for row in app.engine.state.daily_account_closes
            )
            app.engine._persist('b2_test_mar_lot_on_d0', replace(app.engine.state, daily_account_closes=closes))
            app.engine.rollover_witnesses = ()
        app.bundle.manual_runtime.rollover.reset()
        app.bundle.manual_runtime.rollover.sync()
        app.wait_rollover()
        self._assert_refused(app, orders_since=orders_mark, expected_logins=1, min_calls=2)

    def test_b2_refused_new_month_had_closing_quote_on_sealed_day(self):
        app = RolloverRehearsal(self, with_stock=False, include_next=True, mxf=True, start_day=D0)
        app.setup_day0()
        app.seal_day(D0, fut_price=D('29000'))
        orders_mark = app.broker.requests
        app.advance_and_renew(rehearsal.taipei(D1, 9, 5), wait_rollover=True)
        close_at = datetime.combine(D0, time(13, 45), TAIPEI)
        open_at = datetime.combine(D0, time(8, 45), TAIPEI)
        quote = Quote('TMF:202703', D('28999'), D('29000'), D('29000'), close_at, close_at, D0, 'DAY', 1, 'SHIOAJI', 'VERIFIED')
        bar = LiveBar('TMF:202703', open_at, close_at, D0, 'DAY', D('29000'), D('29000'), D('29000'), D('29000'), 10, final=True)
        cq = ClosingQuote(app.fut_alias, D0, close_at, quote, bar, '0' * 64)
        with app.bundle.lock, app.engine.lock:
            app.engine._persist('b2_test_mar_quote_on_d0', replace(app.engine.state, daily_closing_quotes=(*app.engine.state.daily_closing_quotes, cq)))
            app.engine.rollover_witnesses = ()
        app.bundle.manual_runtime.rollover.reset()
        app.bundle.manual_runtime.rollover.sync()
        app.wait_rollover()
        self._assert_refused(app, orders_since=orders_mark, expected_logins=1, min_calls=2)

    def test_b2_refused_late_mxf_product_missing_at_seal(self):
        """MXF completely absent at D0 seal, then joins on D1 -> refused by comparator."""
        app = RolloverRehearsal(self, with_stock=False, include_next=True, mxf=False, start_day=D0)
        app.setup_day0()
        app.seal_day(D0, fut_price=D('29000'))
        self.assertFalse(any(s.instrument_id.startswith('MXF:') for s in app.engine.catalog.instruments))
        app.broker.mxf = True
        orders_mark = app.broker.requests
        app.advance_and_renew(rehearsal.taipei(D1, 9, 5), wait_rollover=True)
        self.assertTrue(any(s.instrument_id.startswith('MXF:') for s in app.engine.catalog.instruments))
        self._assert_refused(app, orders_since=orders_mark, expected_logins=1, min_calls=1)

    def test_b2_refused_damaged_resource_journal(self):
        app = RolloverRehearsal(self, with_stock=False, include_next=True, mxf=True, start_day=D0)
        app.setup_day0()
        app.seal_day(D0, fut_price=D('29000'))
        orders_mark = app.broker.requests
        app.advance_and_renew(rehearsal.taipei(D1, 9, 5), wait_rollover=True)
        # Corrupt the hash chain in manual-resources-v2.sqlite on disk and recompute off-lock.
        journal_path = app.root / 'manual-resources-v2.sqlite'
        with sqlite3.connect(str(journal_path)) as conn:
            conn.execute("UPDATE events SET digest = 'bad' WHERE seq = 1")
            conn.commit()
        with app.bundle.lock, app.engine.lock:
            app.engine.rollover_witnesses = ()
        app.bundle.manual_runtime.rollover.reset()
        app.bundle.manual_runtime.rollover.sync()
        app.wait_rollover()
        self._assert_refused(app, orders_since=orders_mark, expected_logins=1, min_calls=0)

    def test_b2_refused_missing_resource_journal(self):
        app = RolloverRehearsal(self, with_stock=False, include_next=True, mxf=True, start_day=D0)
        app.setup_day0()
        app.seal_day(D0, fut_price=D('29000'))
        orders_mark = app.broker.requests
        app.advance_and_renew(rehearsal.taipei(D1, 9, 5), wait_rollover=True)
        # Close the resource journal handle and remove manual-resources-v2.sqlite on disk.
        store = app.bundle.manual_runtime.resource_store
        if store.journal is not None:
            closed_journal = store.journal
            app.bundle.journals = tuple(j for j in app.bundle.journals if j is not closed_journal)
            closed_journal.close()
            store.journal = None
        for candidate in app.root.glob('manual-resources-v2.sqlite*'):
            candidate.unlink()
        with app.bundle.lock, app.engine.lock:
            app.engine.rollover_witnesses = ()
        app.bundle.manual_runtime.rollover.reset()
        app.bundle.manual_runtime.rollover.sync()
        app.wait_rollover()
        self._assert_refused(app, orders_since=orders_mark, expected_logins=1, min_calls=0)


if __name__ == '__main__':
    unittest.main()
