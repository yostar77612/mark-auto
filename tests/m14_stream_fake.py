"""A push-capable venue for offline full-day rehearsals; never imports the native SDK."""

from collections import Counter, deque
from datetime import time
from threading import Event
from time import perf_counter_ns
from types import SimpleNamespace

import full_day_rehearsal as rh
from tests.market_time_fixtures import wall_clock


class PushBroker(rh.RehearsalBroker):
    """Actual native-facing setters/subscriptions, bid/ask and trades with independently controlled delivery."""

    def __init__(self, spec, clock):
        super().__init__(spec, clock)
        self.active = set()
        self.subscription_events = []
        self.max_active = 0
        self.polls = []
        self.submits = []
        self.deliveries = Counter()
        self.pending = deque()
        self.stopped_streams = set()
        self.block_accounts = False
        self.account_entered = Event()
        self.account_release = Event()

    def set_on_bidask_stk_v1_callback(self, callback, bind=False):
        assert bind is False
        self.callbacks['bidask_stk'] = callback

    def set_on_bidask_fop_v1_callback(self, callback, bind=False):
        assert bind is False
        self.callbacks['bidask_fop'] = callback

    def set_event_callback(self, callback):
        self.callbacks['event'] = callback

    def event(self, *args):
        self.callbacks['event'](*args)

    def subscribe(self, contract, *, quote_type, version):
        super().subscribe(contract, quote_type=quote_type, version=version)
        key = (contract.code, quote_type.value)
        self.subscription_events.append(('add', key))
        if key in self.active or len(self.active) >= 200:
            raise AssertionError(('duplicate or oversized native subscription', key, len(self.active)))
        self.active.add(key)
        self.max_active = max(self.max_active, len(self.active))

    def unsubscribe(self, contract, *, quote_type, version):
        super().unsubscribe(contract, quote_type=quote_type, version=version)
        key = (contract.code, quote_type.value)
        self.subscription_events.append(('remove', key))
        self.active.remove(key)

    def snapshots(self, contracts, timeout=30000, cb=None):
        rows = tuple(contracts)
        self.polls.append((self.clock.now(), tuple(row.code for row in rows)))
        return super().snapshots(rows, timeout=timeout, cb=cb)

    def place_order(self, contract, order, timeout=30000, cb=None):
        self.submits.append((perf_counter_ns(), contract.code, order.action, order.quantity))
        return super().place_order(contract, order, timeout=timeout, cb=cb)

    def list_positions(self, account=None, unit=None, timeout=30000, cb=None):
        if self.block_accounts:
            self.account_entered.set()
            if not self.account_release.wait(15):
                raise AssertionError('the rehearsal did not release the blocked account request')
        return super().list_positions(account, unit, timeout, cb)

    @property
    def logins(self):
        return sum(row[0] == 'login' for row in self._seen)

    def raw(self, kind, *, code=rh.CODE, at=None, price=None, **fields):
        group, asset = kind.split('_')
        price = self.price if price is None else price
        common = dict(code=code, datetime=wall_clock(at or self.clock.now()), simtrade=False)
        if asset == 'stk':
            common.update(suspend=False, intraday_odd=False)
        if group == 'tick':
            common.update(close=str(price), volume=1)
        elif group == 'bidask':
            common.update(bid_price=[str(price - 1)], ask_price=[str(price + 1)], bid_volume=[10], ask_volume=[10])
        else:
            raise AssertionError(kind)
        return SimpleNamespace(**(common | fields))

    def push(self, kind, raw, *, signature=2, late=False):
        """An ordinary venue cannot emit an unsubscribed stream. late=True models already in-flight messages only."""
        group, asset = kind.split('_')
        if self.offline or kind in self.stopped_streams:
            return False
        if not late and (raw.code, 'tick' if group == 'tick' else 'bid_ask') not in self.active:
            return False
        name = asset if group == 'tick' else kind
        callback = self.callbacks.get(name)
        if callback is None:
            return False
        exchange = 'TAIFEX' if asset == 'fop' else 'TSE'
        args = {1: (raw,), 2: (exchange, raw)}[signature]
        self.deliveries[kind] += 1
        callback(*args)
        return True

    def delay(self, kind, raw, **options):
        self.pending.append((kind, raw, options))

    def release(self, *, newest=False):
        kind, row, options = self.pending.pop() if newest else self.pending.popleft()
        return self.push(kind, row, **options)


class StreamDay(rh.Rehearsal):
    """No decisions are substituted: only the native venue and externally generated market messages change."""

    def __init__(self, case, *, root, now, notices=False):
        super().__init__(case, root=root, now=now, notices=notices)
        self.broker = PushBroker(self.spec, self.clock)

    def tick(self, price):
        broker = self.broker
        broker.price = price
        if broker.offline:
            return
        now = self.clock.now()
        trial = now.astimezone(rh.TAIPEI).time() < time(8, 45)
        for kind in ('bidask_fop', 'tick_fop'):
            broker.push(kind, broker.raw(kind, price=price, simtrade=trial))
        if self.feed.trading and self.feed.connected and now.astimezone(rh.TAIPEI).time() >= time(9):
            day = now.astimezone(rh.TAIPEI).date()
            self.feed.ticks.extend(rh.Tick(shown, rh.D(price), 1, now, now, day, source='SHIOAJI') for shown in sorted(self.feed.subscribed))


def installed(case, *, notices=False):
    day = rh.YESTERDAY
    app = StreamDay(case, root=rh.temporary_root(case), now=rh.taipei(day, 10), notices=notices)
    app.start()
    app.tick(20000)
    app.query()
    app.enable_book()
    app.diagnostic()
    app.deploy_ds18()
    app.close_of_day(day)
    return app
