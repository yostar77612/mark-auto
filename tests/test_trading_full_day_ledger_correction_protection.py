"""Offline full-day simulated exchange; record genuine test-double event times at the instant they occur."""

from datetime import timedelta
from decimal import Decimal as D
from unittest.mock import patch
import time
import full_day_rehearsal as rh
import test_trading_full_day_owner_close as close
import test_trading_full_day_notice_matrix as mat
import test_trading_full_day_notices as notices
import unittest
from ledger_correction_rehearsal_support import pipe
from quantlab.trading.application.contracts import UiAction as A
from quantlab.trading.application.ledger_correction_contracts import CorrectionForm

cls = rh.RehearsalBroker
orig_place = cls.place_order
orig_fill = cls.fill
orig_cancel = cls.cancel_order


def place(self, contract, order, timeout=30000, cb=None):
    trade = orig_place(self, contract, order, timeout=timeout, cb=cb)
    trade.status.order_datetime = self.clock.now()
    trade.status.order_quantity = trade.order.quantity
    trade.status.id = trade.order.id
    trade.status.cancel_quantity = 0
    return trade


def fill(self, trade, cumulative, price):
    before = len(trade.status.deals)
    out = orig_fill(self, trade, cumulative, price)
    for row in trade.status.deals[before:]:
        row.datetime = self.clock.now()
        row.seq = trade.order.id + '-' + row.seq
    return out


def cancel(self, trade, timeout=30000, cb=None):
    out = orig_cancel(self, trade, timeout=timeout, cb=cb)
    if trade.status.status == 'Cancelled':
        trade.status.cancel_quantity = trade.order.quantity - trade.status.deal_quantity
    return out


class ActiveProtectionTests(unittest.TestCase):
    def test_existing_stop_closes_exact_remaining_two_after_public_correction(self):
        with patch.object(cls, 'place_order', place), patch.object(cls, 'fill', fill), patch.object(cls, 'cancel_order', cancel):
            c = close.OwnerCloseTests()
            try:
                c.held('stopped by the owner')
                a = c.app
                e = a.engine
                lot = c.lot()
                inst = lot.instrument_id
                assert lot.quantity == a.broker.net() == 4 and e.state.automatic.auto_paused and a.state().manual.test_status == 'PASSED'
                print(
                    'Genuine preauthorized live-to-fake owner; lot',
                    lot.strategy_id,
                    lot.quantity,
                    'clock',
                    a.clock.now(),
                    'total venue rows',
                    len(a.broker.trades),
                    flush=True,
                )
                # Real external partial disposal can legitimately leave no reported order (case B). The synthetic holding changes, not the owner's permission.
                a.broker.elsewhere = -2
                assert a.broker.net() == 2
                a.query()
                view = pipe(a, a.command(A.SURVEY_LEDGER_CORRECTION, correction=CorrectionForm(inst)))
                print('survey', view, flush=True)
                assert view.accepted
                q = view.correction
                assert (q.ledger_quantity, q.broker_quantity) == (4, 2)
                count = lambda: tuple(sum(row[0] == name for row in a.broker._seen) for name in ('place_order', 'cancel_order', 'update_order'))
                counts = count()
                time.sleep(10.08)
                a.clock.value += timedelta(seconds=11)
                receipt = pipe(a, a.command(A.CONFIRM_LEDGER_CORRECTION, correction=CorrectionForm(inst, q.token, (lot.lot_id,), D('20015'), 'declared', True)))
                print('confirmed', receipt, flush=True)
                assert receipt.accepted and count() == counts
                rem = next(r for r in e.state.positions if r.lot_id == lot.lot_id)
                assert rem.quantity == a.broker.net() == 2 and e.state.automatic.auto_paused and e.state.stopped
                entry = next(o for o in e.state.orders if o.order_id == lot.lot_id)
                stop = dict(e.state.protection_stops).get(lot.lot_id, entry.plan.stop_price)
                print('protection after correction qty', rem.quantity, 'stop', stop, flush=True)
                idx = mat.START + 2
                a.feed.trading = True
                a.broker.hold = False
                a.broker.quotes_down = False
                # Ordinary already-authenticated DS18 coordinator processes adverse exchange bars, not a direct exit/submit test call.
                for m in range(idx, idx + 5):
                    v = int(stop) - 10
                    a.minute(notices.DAY, m, (v, v + 1, v - 2, v))
                    a.query()
                    if a.broker.net() == 0:
                        break
                additions = a.broker.arrived
                fresh = [t for t in additions if t[-1].order.action == 'Sell' and t[0] > q.read_started_at]
                print('after genuine stop', a.broker.net(), [(t[0], t[1], t[2], t[-1].status.status) for t in fresh], 'issues', e.state.issues, flush=True)
                assert len(fresh) == 1 and fresh[0][2] == 2 and a.broker.net() == 0, (fresh, a.broker.net(), stop, e.state.issues)
                assert next(r for r in e.state.positions if r.lot_id == lot.lot_id).quantity == 0
                print('B4 actual typed 4 -> real ledger 2 -> normal protective fake sale exactly 2 -> 0. No other fake mutation within correction.', flush=True)
            finally:
                c.doCleanups()
