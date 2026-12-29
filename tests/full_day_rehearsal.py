"""Rehearse whole day sessions on the real engine threads, with a fake clock, fake quotes and a fake broker.

Real: RuntimeBundle, AutomaticRuntime, ManualRuntime, TradingEngine, its SQLite ledger and K-line store, the SDK facade and
adapter, and the three loop functions of runtime/server.py, each on a thread of its own. Fake: the clock, the native SDK,
the market-data session and the history the research evidence is made from. Unchanged files are read from
disk once (see UnchangedFilesReadOnce).

A round of a loop runs only when the rehearsal grants it (see Gate), and granting waits until it is over, so nothing here
sleeps or guesses how long something takes. What counts is what reached the fake broker and what the ledger holds.
Not a test module: tests/test_trading_full_day_*.py use it.
"""

from collections import deque
from copy import deepcopy
from dataclasses import replace
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from functools import lru_cache
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Condition, Thread
from time import time as epoch_seconds
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import test_manual_trading as manual_fixtures
import test_research_model_strategies as model_fixtures
from m14_original_market import NativeEvents
from test_ds18_engine import InjectedCrash, _synthetic_ds18_history
from test_trading_adapters import instrument
from test_trading_sdk_facade import QuoteType, QuoteVersion, Unit

from quantlab.research_core.adapters.settings_store import SettingsStore
from quantlab.trading.adapters.shioaji.account_discovery import discover_accounts
from quantlab.trading.adapters.shioaji.sdk import InstrumentBinding
from quantlab.trading.adapters.shioaji.sdk_facade import ShioajiSDKFacade
from quantlab.trading.adapters.shioaji.shared_session import SharedSDKSession
from quantlab.trading.adapters.storage.ledger import Ledger
from quantlab.trading.application.codec import dumps, loads
from quantlab.trading.application.context import Catalog
from quantlab.trading.application.contracts import StrategyForm, UiAction, UiCommand
from quantlab.trading.application.manual_contracts import ManualBookForm, ManualOrderForm
from quantlab.trading.application.research_strategy_board import ResearchStrategyBoard
from quantlab.trading.application.sinopac_contracts import SinopacAccountView
from quantlab.trading.application.workflows import run_research
from quantlab.trading.domain.costs import FeeSchedule
from quantlab.trading.domain.intraday_models import IntradayBar, IntradaySession, run_ds18
from quantlab.trading.domain.models import CapabilitySnapshot, Environment, HoldingKind, Market, Side
from quantlab.trading.domain.research_strategies import TAIPEI
from quantlab.trading.domain.strategy import StrategyParameters
from quantlab.trading.domain.ticks import Tick
from quantlab.trading.runtime import server, sinopac_settings, stock_maintenance
from quantlab.trading.runtime.bootstrap import build_runtime
from quantlab.trading.runtime.config import RuntimeLaunch
from quantlab.trading.runtime.protocol import Operation, Request
from quantlab.trading.runtime.sinopac_calendar import built_in_calendar
from quantlab.trading.runtime.sinopac_resources import ContractPriceLimits, SinopacResources
from tests.market_time_fixtures import wall_ns

D = Decimal
UTC = timezone.utc
SIM = Environment.BROKER_SIMULATION

YESTERDAY, TODAY = date(2026, 10, 22), date(2026, 10, 23)
SETTLEMENT_DAY = date(2026, 11, 18)  # the official last trading day of the 202611 contract
CODE = 'TMFL6'
MINUTES = 300  # 08:45 to 13:45
ROUND_DEADLINE = 60  # real seconds: a loop that does not finish a round is stuck, not slow
WATCH = 25  # points


def taipei(day: date, hour: int, minute: int = 0, second: int = 0) -> datetime:
    return datetime.combine(day, time(hour, minute, second), tzinfo=TAIPEI).astimezone(UTC)


def minute_start(day: date, index: int) -> datetime:
    return taipei(day, 8, 45) + timedelta(minutes=index)


def minute_index(moment: datetime) -> int:
    local = moment.astimezone(TAIPEI)
    return local.hour * 60 + local.minute - (8 * 60 + 45)


class Clock:
    def __init__(self, value: datetime):
        self.value = value

    def now(self) -> datetime:
        return self.value


# ---------------------------------------------------------------- the price path


def day_path() -> tuple[tuple[int, int, int, int], ...]:
    """(open, high, low, close) of every minute of one DS18 day with two trades.

    Minute 45 triggers the morning long, which is closed by its 95 bar limit at minute 141. Minute 150 triggers the
    afternoon short, whose stop is touched at minute 200. Each open is one point inside the model's slipped fill price,
    so a limit order at the quoted bid or ask of that moment is exactly the model's price.
    """
    path = []
    for index in range(MINUTES):
        if index < 45:
            path.append((20000, 20010, 19990, 20000))
        elif index == 45:
            path.append((20105, 20125, 20105, 20120))
        elif index < 142:
            path.append((20120, 20130, 20110, 20120))
        elif index < 200:
            path.append((19955, 19965, 19945, 19955))
        elif index == 200:
            path.append((20100, 20154, 20100, 20150))
        else:
            path.append((20150, 20160, 20140, 20150))
    return tuple(path)


def model_day(day: date, path, *, settlement: bool = False) -> tuple:
    """What the research model itself does with exactly these minutes."""
    minutes = 285 if settlement else MINUTES
    bars = tuple(IntradayBar(index, *(D(value) for value in path[index])) for index in range(minutes))
    return run_ds18((IntradaySession(day, settlement, minutes, bars),), capital=D('1000000')).trades


# ---------------------------------------------------------------- the fake broker


class RehearsalBroker(manual_fixtures.ManualSDK):
    """Keeps its orders and positions across application restarts, like the broker does."""

    def __init__(self, spec, clock: Clock):
        super().__init__(spec)
        self.clock = clock
        self.price = 20000
        self.quotes_down = self.offline = False
        self.quote_fault: BaseException | None = None  # raised instead of a snapshot while everything else answers
        self.last_trade: datetime | None = None  # explicit last trade override in the quoted venue scenarios
        # The initial venue state has a known last trade only when the scenario
        # starts during the ordinary day session. Subsequent quote reads never
        # mint a new exchange timestamp on their own.
        initial = clock.now()
        local = initial.astimezone(TAIPEI)
        self.execution_last_trade = initial if local.weekday() < 5 and time(8, 45) <= local.time() <= time(13, 45) else None
        self.hold = False  # accepted orders rest at the broker without a fill
        self.fill_quantity: int | None = None  # no order fills further than this
        self.elsewhere = 0  # contracts the position was changed by outside this application, without an order to show for it
        self.arrived: list[tuple[datetime, str, int, Decimal, SimpleNamespace]] = []  # every order the application got to it
        self.requests = 0  # every order the application sent, held or not
        self.lose_request: BaseException | None = None  # raised instead of the broker ever receiving the order
        self.callbacks: dict[str, object] = {}
        self.execution_topics = set()
        self.original_market = NativeEvents(self, clock, self.callbacks, self.execution_topics)
        self.before_reply = None  # raised after the order is at the broker and before the application hears of it

    def set_on_tick_fop_v1_callback(self, callback, bind=False):
        self.callbacks['fop'] = callback

    def set_on_tick_stk_v1_callback(self, callback, bind=False):
        self.callbacks['stk'] = callback

    def set_on_bidask_fop_v1_callback(self, callback, bind=False):
        assert bind is False
        self.callbacks['bidask_fop'] = callback

    def set_on_bidask_stk_v1_callback(self, callback, bind=False):
        assert bind is False
        self.callbacks['bidask_stk'] = callback

    def logout(self):
        super().logout()
        self.execution_topics.clear()
        self.callbacks.clear()

    def set_session_down_callback(self, callback):
        self.callbacks['down'] = callback

    def _reachable(self):
        if self.offline:
            raise ConnectionError('rehearsal: the broker is unreachable')

    def subscribe(self, contract, *, quote_type, version):
        self._reachable()
        self._record('subscribe', contract.code, quote_type, version)
        key = (contract.code, quote_type.value)
        assert key not in self.execution_topics
        self.execution_topics.add(key)
        self.original_market.acquired[key] += 1

    def unsubscribe(self, contract, *, quote_type, version):
        self._record('unsubscribe', contract.code, quote_type, version)
        self.execution_topics.discard((contract.code, quote_type.value))

    def snapshots(self, contracts, timeout=30000, cb=None):
        self._reachable()
        if self.quote_fault is not None:
            raise self.quote_fault
        if self.quotes_down:
            return []
        traded = self.last_trade or self.execution_last_trade
        if traded is None:
            return []
        stamp = wall_ns(traded)
        return [SimpleNamespace(code=item.code, ts=stamp, buy_price=self.price - 1, sell_price=self.price + 1, close=self.price) for item in contracts]

    def place_order(self, contract, order, timeout=30000, cb=None):
        self._reachable()
        self.requests += 1
        if self.lose_request is not None:
            fault, self.lose_request = self.lose_request, None
            raise fault
        held = len(self.trades)
        try:
            trade = super().place_order(contract, order, timeout=timeout, cb=cb)
        finally:  # an order without a reply is at the broker all the same
            if len(self.trades) > held:
                self.arrived.append((self.clock.now(), order.action, order.quantity, D(str(order.price)), self.trades[-1]))
        if self.before_reply is not None:
            fault, self.before_reply = self.before_reply, None
            raise fault
        return trade

    def list_trades(self):
        self._reachable()
        return super().list_trades()

    def net(self) -> int:
        return self.elsewhere + sum(trade.status.deal_quantity * (1 if trade.order.action == 'Buy' else -1) for trade in self.trades)

    def order_from_elsewhere(self, action: str, quantity: int):
        """An order the owner placed with another program: the broker lists it, the application never sent it."""
        order = SimpleNamespace(**vars(self.trades[-1].order))
        order.action, order.quantity = action, quantity
        return manual_fixtures.ManualSDK.place_order(self, self.item, order)

    def list_positions(self, account=None, unit=None, timeout=30000, cb=None):
        self._reachable()
        self._record('list_positions', account=account, unit=unit, timeout=timeout)
        net, average = self.elsewhere, 0.0
        for trade in self.trades:
            quantity = trade.status.deal_quantity * (1 if trade.order.action == 'Buy' else -1)
            if quantity and (net == 0 or (net > 0) == (quantity > 0)):
                average = (average * abs(net) + trade.order.price * abs(quantity)) / (abs(net) + abs(quantity))
            net += quantity
        if not net:
            return []
        return [SimpleNamespace(code=CODE, direction='Buy' if net > 0 else 'Sell', quantity=abs(net), price=average)]

    def fill_working(self):
        for trade in self.trades:
            if trade.status.status == 'Submitted' and not self.hold:
                quantity = min(trade.order.quantity, self.fill_quantity or trade.order.quantity)
                self.fill(trade, quantity, D(str(trade.order.price)))


class DisplayFeed:
    """The market-data session behind the screen: it feeds the charts and the alerts, not the orders."""

    tick_stream = None

    def __init__(self):
        self.connected = True
        self.trading = False  # charts and alerts cost most of a round; a scenario about them turns the trades on
        self.ticks: deque[Tick] = deque()
        self.subscribed: set[str] = set()
        self.subscriptions: dict[str, object] = {}  # what the bridge renews before the open
        self.fault: BaseException | None = None

    def subscribe(self, instrument):
        self.subscribed.add(instrument.instrument_id)

    def unsubscribe(self, instrument_id):
        self.subscribed.discard(instrument_id)

    def renew(self, instrument):
        self.subscribe(instrument)

    def forget(self, instrument_id):
        self.unsubscribe(instrument_id)

    def drain_ticks(self, limit):
        if self.fault is not None:
            raise self.fault
        return tuple(self.ticks.popleft() for _ in range(min(limit, len(self.ticks)))) if self.connected else ()

    def drain_tick_losses(self):
        return ()

    def history(self, instrument, start, end):
        return ()

    def usage(self):
        return None

    def quote_details(self, instrument_id):
        return {}

    def subscribe_bidask(self, instrument):
        pass

    def unsubscribe_bidask(self, instrument_id):
        pass

    def bidask(self, instrument_id):
        return None

    def disconnect(self):
        self.connected = False


# ---------------------------------------------------------------- the engine threads


class Gate:
    """The stop event of one engine loop, so that the loop runs exactly the rounds the rehearsal grants."""

    def __init__(self, name: str, loop, bundle):
        self.name = name
        self.changed = Condition()
        self.granted = self.started = self.finished = 0
        self.stopped = self.dead = False
        self.death: BaseException | None = None
        self.thread = Thread(target=self._run, args=(loop, bundle), name='rehearsal-' + name, daemon=True)
        self.thread.start()

    def _run(self, loop, bundle):
        try:
            loop(bundle, self)
        except BaseException as error:  # the rehearsal reports it; a silently dead thread must fail the test
            self.death = error
        finally:
            with self.changed:
                self.dead = True
                self.changed.notify_all()

    def wait(self, _seconds) -> bool:
        with self.changed:
            self.finished = self.started
            self.changed.notify_all()
            self.changed.wait_for(lambda: self.stopped or self.granted > self.started)
            if self.stopped:
                return True
            self.started += 1
            return False

    @property
    def killed(self) -> bool:
        return isinstance(self.death, InjectedCrash)

    def round(self):
        with self.changed:
            if self.dead:
                raise AssertionError(f'the {self.name} thread has died: {self.death!r}')
            self.granted += 1
            target = self.granted
            self.changed.notify_all()
            if not self.changed.wait_for(lambda: self.dead or self.finished >= target, ROUND_DEADLINE):
                raise AssertionError(f'the {self.name} round did not finish')
            if self.dead and not self.killed:
                raise AssertionError(f'the {self.name} thread has died: {self.death!r}')

    def stop(self):
        with self.changed:
            self.stopped = True
            self.changed.notify_all()
        self.thread.join(ROUND_DEADLINE)
        if self.thread.is_alive():
            raise AssertionError(f'the {self.name} thread did not stop')


# ---------------------------------------------------------------- one computer, several application runs


@lru_cache(maxsize=None)
def research_board(day: date) -> ResearchStrategyBoard:
    """The deployment evidence of ``day``. It only depends on the synthetic history, so the rehearsals share it."""
    history = model_fixtures._FakeKlineStore(_synthetic_ds18_history(day, total_days=125))
    return ResearchStrategyBoard(history, frozenset, lambda: taipei(day, 10))


def rehearsal_spec():
    return replace(instrument(Market.INDEX_FUTURE), instrument_id='TMF:202611', underlying='TMF', margin=D('35050'))


class UnchangedFilesReadOnce:
    """Every round opens the same files again: the settings, the key behind the account aliases and the expiry table that
    ships with the application. On Windows that was most of a rehearsed day. Only the application writes them here, so
    between two writes the answer is kept in memory; who reads them and what is done with them stays as it is."""

    def __init__(self, case):
        held, read, write = {}, SettingsStore.load, SettingsStore.save
        alias_key, expiries = sinopac_settings.workspace_alias_key, stock_maintenance.load_expiries
        keys, table = {}, []
        self.held, self.keys = held, keys

        def load(store):
            if store.path not in held:
                held[store.path] = json.dumps(read(store))
            return json.loads(held[store.path])

        def save(store, settings):
            try:
                write(store, settings)
            finally:
                held.pop(store.path, None)

        def key(root):
            if root not in keys:
                keys[root] = alias_key(root)
            return keys[root]

        def shipped_expiries():
            if not table:
                table.append(expiries())
            return deepcopy(table[0])

        for target, name, replacement in (
            (SettingsStore, 'load', load),
            (SettingsStore, 'save', save),
            (sinopac_settings, 'workspace_alias_key', key),
            (stock_maintenance, 'load_expiries', shipped_expiries),
        ):
            patcher = patch.object(target, name, replacement)
            patcher.start()
            case.addCleanup(patcher.stop)

    def forget(self):
        """A new process reads its own files again: a key or a setting that changed meanwhile is seen."""
        self.held.clear()
        self.keys.clear()


class LeaseClock:
    """The ledgers lease their writer for 30 seconds of the computer's clock, so a run that the machine held up that long
    failed although nothing was wrong. Here the rehearsal counts the time of the lease itself: every cycle is two seconds of
    it, and the heartbeat loop gets a round every fifth cycle. The ledger checks expiry as always and the 30 seconds are
    unchanged; only "now" differs. A writer that nothing renews still runs out (see the threads scenarios)."""

    def __init__(self, case):
        self.seconds = epoch_seconds()
        checked = Ledger._epoch

        def epoch(now):
            checked(now)  # a naive clock is still refused
            return self.seconds

        patcher = patch.object(Ledger, '_epoch', staticmethod(epoch))
        patcher.start()
        case.addCleanup(patcher.stop)


class Rehearsal:
    """One data directory and one broker; the application on top of them is started and stopped as often as needed."""

    def __init__(self, case, *, root: Path, now: datetime, notices: bool = False):
        self.case, self.root = case, root
        self.notices = notices  # the notice thread looks once after every cycle
        self.clock = Clock(now)
        self.spec = rehearsal_spec()
        self.broker = RehearsalBroker(self.spec, self.clock)
        self.files = UnchangedFilesReadOnce(case)
        self.lease = LeaseClock(case)
        self.bundle = self.feed = self.gates = None
        self.seen_price = 20000
        self.unbeaten = 0

    # -------------------------------------------------- start and stop

    def start(self):
        """The application as the owner opens it: ledgers from disk, a fresh login, and the three loops."""
        self.files.forget()
        self.original_market = self.broker.original_market
        module = SimpleNamespace(__version__='1.7.9', Unit=Unit, Order=lambda **fields: SimpleNamespace(**fields), QuoteType=QuoteType)
        module.QuoteVersion = QuoteVersion
        launch = RuntimeLaunch(self.root, SIM, account_ref='sinopac-pending', sinopac=True)
        self.bundle = bundle = build_runtime(launch, sinopac_clock=self.clock)
        self.case.addCleanup(self.close)
        bundle.market_terminal.now = bundle.market_history.now = self.clock.now  # both default to the computer's clock
        owner = bundle.sinopac_connection
        owner.shared = SharedSDKSession(ShioajiSDKFacade(self.broker, module, environment=SIM))
        owner.shared.login(api_key='offline-fixture', secret_key='offline-fixture')
        owner.accounts = discover_accounts(self.broker._accounts, SIM, alias_key=owner.preferences.alias_key)
        self.alias = next(row.alias for row in owner.accounts if row.market is Market.INDEX_FUTURE)
        owner.selected = (self.alias,)
        owner.preferences.save_accounts(owner.accounts, SIM)
        self.feed = owner.session = DisplayFeed()
        owner.maintenance.set_key_expiry(owner.configuration.key_ref, date(2027, 10, 1))  # the owner typed it in settings
        owner.query_ready = True
        generation = 'rehearsal-' + uuid4().hex[:12]
        owner.publish(environment=SIM, generation=generation, phase='CONNECTED')
        owner.publish(accounts=(SinopacAccountView(self.alias, '***fixture', Market.INDEX_FUTURE, True, True),))
        now = self.clock.now()
        capability = CapabilitySnapshot(
            self.alias,
            SIM,
            frozenset((Market.INDEX_FUTURE,)),
            False,
            False,
            False,
            True,
            False,
            'authenticated-account-query-readonly',
            now,
            now + timedelta(days=60),
            'rehearsal-v1',
        )
        resources = SinopacResources(
            Catalog((self.spec,)),
            (InstrumentBinding(self.spec, CODE),),
            built_in_calendar(),
            FeeSchedule(version='fake-explicit-costs'),
            tuple(row for row in owner.accounts if row.alias == self.alias),
            (capability,),
            (ContractPriceLimits(self.spec.instrument_id, D('18000'), D('22000'), now),),
        )
        owner.resource_factory = lambda _owner, _alias: resources
        bundle.market_terminal.connected()
        self.gates = {
            'query': Gate('broker query', server._poll_broker, bundle),
            'trade': Gate('coordinator', server._coordinate, bundle),
            'beat': Gate('heartbeat', server._heartbeat, bundle),
        }
        if self.notices:
            self.gates['notices'] = Gate('notices', server._watch_notices, bundle)
        self.query()
        self._follow_the_fake_clock()
        self.trade_and_fill()  # the first round moves the ledger to today
        self.query()

    def _follow_the_fake_clock(self):
        """The tick stream measures a slow computer clock against the time that passes; here the fake clock is that time."""
        stream = self.bundle.manual_runtime.adapter.tick_stream
        began, started = stream.elapsed(), self.clock.now()
        stream.elapsed = lambda: began + (self.clock.now() - started).total_seconds()

    def close(self):
        if self.bundle is None:
            return
        bundle, self.bundle = self.bundle, None
        for gate in self.gates.values():
            gate.stop()
        bundle.close()

    def restart(self, at: datetime):
        """Closed and opened again on the same ledgers, against the same broker. After a kill, closing adds nothing."""
        self.close()
        self.clock.value = at
        self.start()

    # -------------------------------------------------- one round of a loop

    def _round(self, name: str):
        """One pass of a loop. A killed process runs none of them while the clock and the market go on."""
        if not any(gate.killed for gate in self.gates.values()):
            self.gates[name].round()

    def query(self):
        self._round('query')

    def trade(self):
        self._round('trade')

    def beat(self):
        self._round('beat')

    def trade_and_fill(self):
        """One decision round; what it sent is filled and reported back in a second one."""
        placed = len(self.broker.arrived)
        self.trade()
        if len(self.broker.arrived) != placed:
            self.broker.fill_working()
            self.query()
            self.trade()

    def cycle(self):
        """Fresh broker facts, a decision on them, then the fills and the reports of what was sent."""
        self.lease.seconds += 2
        self.unbeaten += 1
        if self.unbeaten >= 5:
            self.unbeaten = 0
            self.beat()
        self.query()
        self.trade_and_fill()
        self.look()

    def look(self):
        if self.notices:
            self._round('notices')

    # -------------------------------------------------- the market

    def native_market_tick(self, price: int):
        """An explicit simulated trade and book. No event is created by an account query."""
        self.broker.price = price
        now = self.clock.now()
        if self.broker.offline:
            return
        trial = now.astimezone(TAIPEI).time() < time(8, 45)
        if not trial and now.astimezone(TAIPEI).time() <= time(13, 45) and price > 0:
            self.broker.execution_last_trade = now
        # Preserve original K-line delivery even when the old price query was
        # unavailable. The simulated execution book is the unavailable lane.
        # An intentionally removed callback is separate from a failed assertion.
        market = self.original_market
        if not self.broker.quotes_down and self.broker.quote_fault is None and (CODE, 'bid_ask') in market.active:
            market.emit(CODE, 'bid_ask', now, bid=price - 1, ask=price + 1, trial=trial)
        if 'fop' in self.broker.callbacks:
            market.emit(CODE, 'tick', now, price=price, trial=trial)

    def tick(self, price: int):
        self.native_market_tick(price)
        if self.broker.offline:
            return
        now = self.clock.now()
        if self.feed.trading and self.feed.connected and now.astimezone(TAIPEI).time() >= time(9):  # the indices on screen open at 09:00
            day = now.astimezone(TAIPEI).date()
            self.feed.ticks.extend(Tick(shown, D(price), 1, now, now, day, source='SHIOAJI') for shown in sorted(self.feed.subscribed))

    def minute(self, day: date, index: int, ohlc):
        """The four trades of one minute.

        The loops get a round when the minute opens and, while a position is open, at every trade that moved the price by
        more than WATCH points since the last round. Nothing can be decided in between: stops and signals of the paths
        used here are far larger than that.
        """
        for offset, price in zip((0, 15, 30, 45), ohlc):
            self.clock.value = max(self.clock.value, minute_start(day, index) + timedelta(seconds=offset))
            self.tick(price)
            if offset == 0 or (self.broker.net() and abs(price - self.seen_price) > WATCH):
                self.seen_price = price
                self.cycle()

    def run(self, day: date, path, first: int, last: int, before=None):
        """Minutes ``first`` to ``last`` - 1; ``before(index)`` sets up what goes wrong at that minute."""
        for index in range(first, last):
            if before is not None:
                before(index)
            self.minute(day, index, path[index])

    def silence(self, day: date, first: int, last: int):
        """No trade and no quote reaches the application from minute ``first`` to ``last``.

        The loops get one round every quarter of an hour; without data there is nothing for the others to do. The quotes
        stay away until the scenario turns them on again.
        """
        self.broker.quotes_down = True
        for index in range(first, last, 15):
            self.clock.value = minute_start(day, index)
            self.cycle()

    def close_of_day(self, day: date):
        """The application is still open when the market closes at 13:45; the owner shuts it down some time later."""
        for second in (0, 3):
            self.clock.value = taipei(day, 13, 45, second)
            self.cycle()

    # -------------------------------------------------- the owner's morning

    def before_open(self, day: date):
        """08:30 of ``day``: the exchange only sends trial matches, the loops already run."""
        self.clock.value = taipei(day, 8, 30)
        self.tick(20000)
        self.query()
        self.trade_and_fill()
        self.query()

    def open_running(self, day: date, path):
        """The application stayed open since the last close: at 08:45 the owner reconciles, releases the book and resumes."""
        self.before_open(day)
        self.minute(day, 0, path[0])
        self.morning()
        self.resume()

    def morning(self):
        """What the owner does every morning before anything else: reconcile, then release the book."""
        self.query()
        self.accepted(UiAction.AUTO_RECONCILE)
        self.resume_manual()

    def open_after_restart(self, day: date, path) -> int:
        """The application was started before the open. A new login needs the one-lot test order, which the
        application only accepts from 09:00; the minute after which automatic execution runs is returned."""
        self.before_open(day)
        self.run(day, path, 0, 16)
        self.morning()
        self.diagnostic()
        self.resume()
        return 16

    # -------------------------------------------------- the owner

    def request(self, operation, command=None):
        value = Request(uuid4().hex, SIM, self.alias, datetime.now(UTC) + timedelta(seconds=20), operation, command)
        return loads(dumps(server._dispatch(self.bundle, loads(dumps(value)))))

    def state(self):
        return self.request(Operation.SNAPSHOT).state

    @property
    def engine(self):
        return self.bundle.engine

    def command(self, action, **fields):
        state = self.state()
        scope = state.manual.scope
        return UiCommand(
            action,
            state.version,
            environment=scope.environment,
            account_ref=scope.account_ref,
            context_id=scope.context_id,
            context_epoch=scope.context_epoch,
            connection_generation=scope.connection_generation,
            connection_revision=scope.connection_revision,
            **fields,
        )

    def do(self, action, **fields):
        return self.request(Operation.COMMAND, self.command(action, **fields)).receipt

    def accepted(self, action, **fields):
        receipt = self.do(action, **fields)
        self.case.assertTrue(receipt.accepted, (action, receipt))
        return receipt

    def enable_book(self, capital=D('40000')):
        scope = self.state().manual.scope
        self.accepted(UiAction.ENABLE_MANUAL_BOOK, manual_book=ManualBookForm(scope, capital, True))

    def resume_manual(self):
        """A new day or a restart leaves the book stopped until the owner releases it."""
        self.query()
        scope = self.state().manual.scope
        capital = self.engine.state.manual_books[0].capital
        self.accepted(UiAction.RESUME, manual_book=ManualBookForm(scope, capital, True))

    def diagnostic(self):
        """The order that proves the key may trade; every new login needs it again."""
        receipt = self.test_order()
        self.case.assertTrue(receipt.accepted, receipt)
        self.query()
        self.case.assertEqual(self.state().manual.test_status, 'PASSED')

    def test_order(self):
        """Preview and confirm the one-lot test order; the answer to the confirmation."""
        self.query()
        response = self.request(Operation.COMMAND, self.command(UiAction.TEST_SIM_ORDER))
        self.case.assertTrue(response.receipt.accepted, response.receipt)
        preview = response.state.manual.preview
        form = ManualOrderForm(
            preview.scope,
            preview.request_id,
            preview.instrument_id,
            preview.side,
            preview.quantity,
            preview.limit_price,
            preview.stop_price,
            preview.purpose,
            True,
            preview.preview_id,
        )
        return self.do(UiAction.TEST_SIM_ORDER, manual_order=form)

    def deploy_ds18(self):
        engine = self.engine
        engine.research_model_source = research_board(engine.state.trading_day)
        form = StrategyForm(
            'DS18 rehearsal',
            Market.INDEX_FUTURE,
            HoldingKind.INTRADAY,
            0,
            0,
            Side.BUY,
            self.spec.instrument_id,
            self.alias,
            SIM,
            D('1000000'),
            D('0.02'),
            'RESEARCH_MODEL',
            expiry_action='EXIT',
        )
        parameters = StrategyParameters('1m', D('0.01'), D('1000000'), contracts=5, instrument_rule='TMF_NEAR', research_model='DS18')
        reference = engine.create_strategy(form, parameters)
        with engine.lock:
            engine.validate_strategy(reference)
            run_research(engine, reference, ())
            engine.deploy(reference)
        engine.research_model_source = self.bundle.research_strategies

    def automatic(self):
        return self.engine.state.automatic

    def resume(self):
        self.query()
        self.accepted(UiAction.CHECK_PREFLIGHT)
        self.accepted(UiAction.AUTO_RESUME)

    # -------------------------------------------------- what counts

    def orders(self):
        """What reached the broker and was not cancelled (the one-lot test orders are): (minute, action, quantity, price)."""
        return [
            (minute_index(when), action, quantity, int(price))
            for when, action, quantity, price, trade in self.broker.arrived
            if trade.status.status != 'Cancelled'
        ]


# ---------------------------------------------------------------- a prepared installation


def temporary_root(case) -> Path:
    directory = TemporaryDirectory(ignore_cleanup_errors=True)
    case.addCleanup(directory.cleanup)  # registered before the application's own cleanup, so it runs after it
    return Path(directory.name)


def installed(case, *, on: date = YESTERDAY, notices: bool = False) -> Rehearsal:
    """During the session of ``on`` the owner enabled the book, proved the key and deployed DS18. The application stayed
    open over the 13:45 close and is still running."""
    app = Rehearsal(case, root=temporary_root(case), now=taipei(on, 10), notices=notices)
    app.start()
    app.tick(20000)
    app.query()
    app.enable_book()
    app.diagnostic()
    app.deploy_ds18()
    app.close_of_day(on)
    return app


def model_orders(day: date, path, *, settlement: bool = False) -> list:
    """The orders of the research model's trades, in the shape of Rehearsal.orders()."""
    orders = []
    for trade in model_day(day, path, settlement=settlement):
        entry, leave = ('Buy', 'Sell') if trade.side > 0 else ('Sell', 'Buy')
        orders.append((trade.entry_minute, entry, trade.quantity, int(trade.entry_fill)))
        orders.append((trade.exit_minute, leave, trade.quantity, int(trade.exit_fill)))
    return orders
