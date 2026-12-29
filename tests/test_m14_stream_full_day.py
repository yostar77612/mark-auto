"""M14-A venue-to-engine acceptance; fixtures push through registered native callbacks only."""

from contextlib import ExitStack
from dataclasses import astuple
from datetime import time
from hashlib import sha256
import json
import unittest
from unittest.mock import patch

import full_day_rehearsal as rh
from m14_stream_fake import StreamDay, installed


DAY = rh.TODAY
EXPECTED = [(46, 'Buy', 4, 20121), (141, 'Sell', 4, 20119), (151, 'Sell', 4, 19954), (200, 'Buy', 4, 20155)]


def wire(rows):
    return b''.join((json.dumps(row, ensure_ascii=True, separators=(',', ':'), default=str) + '\n').encode('ascii') for row in rows)


def same_market_day(case):
    """Keep native snapshots and streaming trade records tied to the same exchange events."""
    ordinary_tick = StreamDay.tick

    def timestamped_tick(app, price):
        now = app.clock.now()
        if not app.broker.offline and time(8, 45) <= now.astimezone(rh.TAIPEI).time() < time(13, 45):
            # The tape, not the subsequent snapshot request, decides the last trade time.
            app.broker.last_trade = now
        return ordinary_tick(app, price)

    # This scoped fake retains the actual production SDK/clock/decision paths;
    # it changes only the synthetic snapshot input when no exchange trade is delivered.
    with patch.object(StreamDay, 'tick', new=timestamped_tick):
        return record_day(case)


def record_day(case):
    """Observe the full fields of every finalized native futures bar, all DS18 signal updates and venue economics."""
    app, path = installed(case), rh.day_path()
    auto = app.bundle.automatic_runtime
    enqueue = auto._enqueue
    update_strategy = app.engine.update_strategy
    bars, signals = [], []

    def capture(batch):
        rows = tuple(batch)
        bars.extend(astuple(bar) for bar in rows if bar.trade_date == DAY and bar.instrument_id == app.spec.instrument_id)
        return enqueue(rows)

    def strategy(record, reason):
        if reason == 'strategy_signal_evaluated':
            signals.append((app.clock.now().isoformat(), record.version, record.recent_signal))
        return update_strategy(record, reason)

    before = len(app.broker.polls)
    with ExitStack() as scope:
        scope.enter_context(patch.object(auto, '_enqueue', new=capture))
        scope.enter_context(patch.object(app.engine, 'update_strategy', new=strategy))
        app.open_running(DAY, path)
        app.run(DAY, path, 1, 290)
        case.assertFalse(app.automatic().auto_paused, app.automatic().reasons)
        app.run(DAY, path, 290, rh.MINUTES)
        case.assertEqual(app.automatic().reasons, ('intraday_force_exit',))
        app.close_of_day(DAY)  # observe the final minute without delivering a fictitious closing trade
    case.assertEqual(app.orders(), EXPECTED)
    case.assertEqual(rh.model_orders(DAY, path), EXPECTED)
    case.assertEqual(app.broker.requests, 1 + len(EXPECTED))
    case.assertEqual(app.broker.logins, 1)
    case.assertEqual(app.broker.net(), 0)
    state = app.engine.state
    case.assertFalse([p for p in state.positions if p.quantity])
    orders = [o for o in state.orders if o.plan.strategy_id.startswith('strategy-')]
    case.assertEqual([o.status.value for o in orders], ['FILLED'] * len(EXPECTED))
    economics = {
        'orders': app.orders(),
        'fills': [(o.status.value, o.filled, str(o.average_price), str(o.costs)) for o in orders],
        'pnl': [str(state.daily_pnl), str(state.realized_pnl), str(state.costs)],
        'lots': [(p.instrument_id, p.direction.value, p.quantity, str(p.entry_price), str(p.realized_pnl)) for p in state.positions],
    }
    decisions = [
        (d.version, d.instrument_id, d.trade_date, d.bar_end, d.side, d.leg, d.stop_price, d.max_hold_bars) for d in app.automatic().intraday_decisions
    ]
    case.assertEqual(len(decisions), 2)
    signals.extend(('durable_decision', *row) for row in decisions)
    return app, before, wire(bars), wire(signals), wire([economics])


class FullDayStreamTests(unittest.TestCase):
    def test_a1_a8_same_day_orders_bars_signals_and_no_periodic_snapshots(self):
        app, bootstrap, bars, signals, economics = same_market_day(self)
        self.assertGreaterEqual(app.broker.deliveries['tick_fop'], 1100)
        self.assertGreaterEqual(app.broker.deliveries['bidask_fop'], 1100)
        self.assertLessEqual(sum(len(rows) for _, rows in app.broker.polls), 1)
        self.assertEqual(len(app.broker.polls) - bootstrap, 0)
        for label, observed, expected in (
            ('final 1m bars', bars, BAR_ORACLE),
            ('DS18 signal updates', signals, SIGNAL_ORACLE),
            ('fills/position/fees/P&L', economics, ECONOMIC_ORACLE),
        ):
            with self.subTest(label=label):
                self.assertTrue(observed)
                self.assertEqual((len(observed.splitlines()), sha256(observed).hexdigest()), expected)
        with self.subTest(label='13:45:03 pinned same-market post-close reason'):
            self.assertEqual(app.broker.last_trade, rh.taipei(DAY, 13, 44, 45))
            # Original d2b18c45, replayed with these physical tape timestamps,
            # refused market evidence before service hours with this exact tuple.
            self.assertEqual(app.automatic().reasons, ('intraday_force_exit', 'preflight_market'))


# Written only from a guarded run of the pinned pre-stream source, never fitted to candidate output.
BAR_ORACLE = (300, '2a951b6e16a508c87e813aa077bd0e921cf1b1b49271c9b781243544245bd295')
SIGNAL_ORACLE = (5, 'c4a88c533aeda9ef3418656f8b4a3e3042f59544a4743ed04f53f1442ef83e75')
ECONOMIC_ORACLE = (1, 'fea0f5124b2702d7a7bce1174c6a5cdbad61ee83d49b8a747953441edfbe532a')


if __name__ == '__main__':
    unittest.main()
