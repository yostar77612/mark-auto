"""M12-A composition: the subscription that gives way, the feed nothing else hears, the thread, and no path to an order."""

import ast
from datetime import datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
import tempfile
from time import perf_counter
from types import SimpleNamespace
import unittest

from test_shadow_events import NORMAL_DAY, ds18_day
from test_shadow_record import ticks_of
from quantlab.trading.adapters.storage.kline_store import KlineStore
from quantlab.trading.application.codec import dumps, loads
from quantlab.trading.application.history_sync import HistorySync
from quantlab.trading.application.market_terminal_service import MarketTerminalService
from quantlab.trading.application.shadow_contracts import ShadowComparison, ShadowMinuteDifference, ShadowQuery, ShadowView
from quantlab.trading.domain import shadow_events as rules
from quantlab.trading.domain.freshness import LiveMarketSettings
from quantlab.trading.domain.research_strategies import TAIPEI
from quantlab.trading.domain.validation import DomainError
from quantlab.trading.domain.watch import FIXED_INDICES, WatchInstrument, WatchKind, watch_future
from quantlab.trading.ports.history import HistoryUsage
from quantlab.trading.runtime.protocol import Response
from quantlab.trading.runtime.shadow import attach_shadow

ROOT = Path(__file__).resolve().parents[1]
FUTURE = watch_future('TMFR1')
STOCKS = tuple(WatchInstrument(f'TWSE:{code}', WatchKind.STOCK, 'TSE', code, code) for code in ('2330', '2317', '2454', '2881'))


class Session:
    def __init__(self):
        self.connected = False
        self.subscribed, self.unsubscribed, self.pending, self.refuse = {}, [], [], ''

    def subscribe(self, item):
        if self.refuse and item.instrument_id == FUTURE.instrument_id:
            raise DomainError(self.refuse)
        self.subscribed[item.instrument_id] = item

    def unsubscribe(self, key):
        self.unsubscribed.append(key)
        self.subscribed.pop(key, None)

    def drain_ticks(self, limit):
        ticks, self.pending = tuple(self.pending[:limit]), self.pending[limit:]
        return ticks

    def drain_tick_losses(self):
        return ()

    def usage(self):
        return HistoryUsage(0, 100)

    def quote_details(self, instrument_id):
        return {}

    def subscribe_bidask(self, item):
        pass

    def unsubscribe_bidask(self, key):
        pass

    def bidask(self, instrument_id):
        return None

    def history(self, item, start, end):
        return ()


class Terminal(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.root = Path(self.folder.name)
        self.store = KlineStore(self.root / 'klines.sqlite3')
        self.session = Session()
        self.clock = rules.session_open(NORMAL_DAY) - timedelta(minutes=15)
        self.history = HistorySync(self.store, self.session, now=lambda: self.clock, autostart=False)
        self.closers = []

    def tearDown(self):
        for close in self.closers:
            close()
        self.history.close()
        self.store.close()
        self.folder.cleanup()

    def service(self, *, limit=20, watchlist=(), selected='INDEX:IX0001'):
        return MarketTerminalService(
            self.store,
            self.history,
            self.session,
            lambda: (*FIXED_INDICES, FUTURE, *STOCKS),
            now=lambda: self.clock,
            watchlist=watchlist,
            selected=selected,
            settings=LiveMarketSettings(subscription_limit=limit),
        )

    def connect(self, service):
        self.session.connected = True
        service.connected()


class SubscriptionTests(Terminal):
    def test_it_is_subscribed_last_and_stays_through_selections_and_the_watchlist(self):
        service = self.service(watchlist=(STOCKS[0].instrument_id,))
        service.observe(FUTURE)
        self.assertEqual(service.observed_code, 'market_data_not_connected')
        self.connect(service)
        self.assertEqual(list(self.session.subscribed)[-1], FUTURE.instrument_id)
        self.assertEqual(service.observed_code, '')
        service.select(FUTURE.instrument_id)
        service.select(STOCKS[1].instrument_id)  # leaving it must not unsubscribe what the shadow uses
        service.set_watchlist((STOCKS[0].instrument_id, FUTURE.instrument_id))
        service.set_watchlist((STOCKS[0].instrument_id,))  # nor removing it from the watched
        self.assertIn(FUTURE.instrument_id, self.session.subscribed)
        self.assertNotIn(FUTURE.instrument_id, self.session.unsubscribed)

    def test_the_user_viewing_it_first_keeps_it_when_leaving(self):
        service = self.service()
        self.connect(service)
        service.select(FUTURE.instrument_id)
        service.observe(FUTURE)
        service.select(STOCKS[0].instrument_id)
        self.assertIn(FUTURE.instrument_id, self.session.subscribed)

    def test_no_free_slot_is_unobserved_and_the_watched_come_first(self):
        indices = len(FIXED_INDICES)
        service = self.service(limit=indices + 1, watchlist=(STOCKS[0].instrument_id,), selected=STOCKS[0].instrument_id)
        service.observe(FUTURE)
        self.connect(service)
        self.assertEqual(service.observed_code, 'subscription_limit_reached')
        self.assertNotIn(FUTURE.instrument_id, self.session.subscribed)

    def test_the_shadow_slot_is_given_up_to_the_user_and_taken_back(self):
        indices = len(FIXED_INDICES)
        service = self.service(limit=indices + 1)
        service.observe(FUTURE)
        self.connect(service)
        self.assertEqual(service.observed_code, '')
        service.set_watchlist((STOCKS[0].instrument_id,))
        self.assertIn(STOCKS[0].instrument_id, self.session.subscribed)
        self.assertNotIn(FUTURE.instrument_id, self.session.subscribed)
        self.assertEqual(service.observed_code, 'subscription_limit_reached')
        service.set_watchlist(())
        self.assertIn(FUTURE.instrument_id, self.session.subscribed)
        self.assertEqual(service.observed_code, '')

    def test_the_five_levels_of_the_selected_stock_take_the_shadow_slot(self):
        service = self.service(limit=len(FIXED_INDICES) + 2)
        service.observe(FUTURE)
        self.connect(service)
        service.select(STOCKS[0].instrument_id)
        self.assertNotIn(FUTURE.instrument_id, self.session.subscribed)
        self.assertEqual(service.observed_code, 'subscription_limit_reached')
        self.assertFalse(service.order_book(STOCKS[0].instrument_id).bidask_limited)
        self.assertEqual(service._bidask_id, STOCKS[0].instrument_id)

    def test_a_refused_subscription_names_its_reason(self):
        service = self.service()
        self.session.refuse = 'market_data_subscription_failed'
        service.observe(FUTURE)
        with self.assertLogs(level='WARNING'):
            self.connect(service)
        self.assertEqual(service.observed_code, 'market_data_subscription_failed')

    def test_nothing_else_hears_of_it_unless_the_user_asks_for_it(self):
        service = self.service()
        others, shadow = [], []
        service.on_tick = lambda tick, bars: others.append(tick.instrument_id)
        service.on_bars = lambda key, bars, now, day: others.append(key)
        service.on_observed_tick = lambda tick, bars: shadow.append(bars)
        service.observe(FUTURE)
        self.connect(service)
        _, bars = ds18_day('normal')
        for row in bars[:4]:
            for tick, _ in ticks_of(row):
                self.clock = tick.received_at
                self.session.pending = [tick]
                service.poll()
        self.assertEqual(others, [])
        self.assertEqual(len(shadow), 16)
        self.assertLessEqual(len(shadow[-1]), 3)  # the last finished minutes and the forming one, not the month kept
        service.select(FUTURE.instrument_id)
        self.clock += timedelta(minutes=1)
        service.poll()
        for tick, _ in ticks_of(bars[5]):
            self.clock = tick.received_at
            self.session.pending = [tick]
            service.poll()
        self.assertEqual(set(others), {FUTURE.instrument_id})

    def test_it_is_not_in_the_watched_stocks_after_close_reads(self):
        service = self.service()
        service.observe(FUTURE)
        self.connect(service)
        asked = []
        self.history.after_close = lambda instruments, *rest, **named: asked.extend(item.instrument_id for item in instruments)
        self.clock = datetime.combine(NORMAL_DAY, time(15, 0), TAIPEI)
        service.poll()
        self.assertNotIn(FUTURE.instrument_id, asked)


class RuntimeTests(Terminal):
    def bundle(self, service):
        connection = SimpleNamespace(on_disconnected=lambda: None)
        return SimpleNamespace(
            market_terminal=service,
            market_connection=connection,
            market_history=self.history,
            research_strategies=SimpleNamespace(settlement_days=lambda: frozenset()),
            kline_store=self.store,
            launch=SimpleNamespace(root=self.root),
            shadow=None,
        )

    def test_the_market_feed_reaches_the_record(self):
        service = self.service()
        bundle = self.bundle(service)
        shadow = attach_shadow(bundle, autostart=False)
        self.closers.append(shadow.close)
        self.assertIs(bundle.shadow, shadow)
        self.connect(service)
        self.assertIn(FUTURE.instrument_id, self.session.subscribed)
        _, bars = ds18_day('normal')
        self.clock = bars[0].start
        for row in bars[:3]:
            for tick, _ in ticks_of(row):
                self.clock = tick.received_at
                self.session.pending = [tick]
                service.poll()
                while not shadow.recorder.queue.empty():
                    shadow.turn()
        path = self.root / 'market' / 'shadow_record.sqlite3'
        self.assertTrue(path.exists())
        self.assertEqual(sorted(shadow.recorder.store.minutes(NORMAL_DAY)), [0, 1])
        bundle.market_connection.on_disconnected()
        shadow.turn()
        self.assertEqual(shadow.view(ShadowQuery('DS18')).code, 'market_data_not_connected')

    def test_the_thread_works_and_closes_within_two_seconds(self):
        service = self.service()
        bundle = self.bundle(service)
        shadow = attach_shadow(bundle)
        self.connect(service)
        tick, forming = next(ticks_of(ds18_day('normal')[1][0]))
        self.clock = tick.received_at
        shadow.recorder.offer_tick(tick, (forming,))
        deadline = perf_counter() + 5
        while not shadow.recorder.queue.empty() and perf_counter() < deadline:
            pass
        started = perf_counter()
        shadow.close()
        self.assertLess(perf_counter() - started, 2)
        self.assertFalse(shadow._thread.is_alive())

    def test_the_screen_gets_every_field_over_the_wire(self):
        row = ShadowComparison(
            NORMAL_DAY, 'PRICE', 1, leg='ds18_morn_L', exit_date=NORMAL_DAY, quantity=1, price_gap_points=Decimal('2'), price_gap_twd=Decimal('100')
        )
        view = ShadowView(
            'DS18',
            'RECORDING',
            comparisons=(row,),
            today=(row,),
            version='D-0043.abcd1234',
            differences=(ShadowMinuteDifference(3, (), (Decimal('1'),) * 4),),
            differences_date=NORMAL_DAY,
        )
        query = ShadowQuery('DS18', NORMAL_DAY, all_rows=True)
        response = loads(dumps(Response('request', shadow=view)))
        self.assertEqual(response.shadow, view)
        self.assertEqual(loads(dumps(query)), query)

    def test_attaching_writes_nothing(self):
        shadow = attach_shadow(self.bundle(self.service()), autostart=False)
        self.closers.append(shadow.close)
        view = shadow.view(ShadowQuery('ES10'))
        self.assertEqual((view.state, view.observed_days, view.shadow_net_pnl), ('OFFLINE', 0, None))
        self.assertFalse((self.root / 'market' / 'shadow_record.sqlite3').exists())


def _file(name: str) -> Path | None:
    base = ROOT.joinpath(*name.split('.'))
    for path in (base.with_suffix('.py'), base / '__init__.py'):
        if path.is_file():
            return path
    return None


def _imports(name: str):
    path = _file(name)
    package = name if path.name == '__init__.py' else name.rpartition('.')[0]
    for node in ast.walk(ast.parse(path.read_text(encoding='utf-8'))):  # also the imports inside functions
        if isinstance(node, ast.Import):
            yield from (alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            parts = package.split('.')[: len(package.split('.')) - node.level + 1] if node.level else []
            base = '.'.join(parts + ([node.module] if node.module else []))
            yield base
            yield from (f'{base}.{alias.name}' for alias in node.names)


def import_graph(*starts: str) -> set[str]:
    seen, todo = set(starts), list(starts)
    while todo:
        name = todo.pop()
        parents = ['.'.join(name.split('.')[:count]) for count in range(1, len(name.split('.')))]
        for other in (*_imports(name), *parents):
            if other.split('.')[0] in ('quantlab', 'desktop_app') and other not in seen and _file(other):
                seen.add(other)
                todo.append(other)
    return seen


class NoOrderPathTests(unittest.TestCase):
    """AC6, along the imports: nothing the shadow record loads can create, submit or cancel an order."""

    MODULES = (
        'quantlab.trading.domain.shadow_events',
        'quantlab.trading.application.shadow_contracts',
        'quantlab.trading.application.shadow_record',
        'quantlab.trading.adapters.storage.shadow_store',
        'quantlab.trading.runtime.shadow',
    )
    # Everything the record may load. A new name here has to be shown to order nothing before it is added.
    ALLOWED = {
        'quantlab',
        'quantlab.build_info',
        'quantlab.trading',
        'quantlab.trading.adapters',
        'quantlab.trading.adapters.storage',
        'quantlab.trading.application',
        'quantlab.trading.application.research_strategy_board',
        'quantlab.trading.application.research_strategy_contracts',
        'quantlab.trading.domain',
        'quantlab.trading.domain.intraday_models',
        'quantlab.trading.domain.live_bars',
        'quantlab.trading.domain.research_strategies',
        'quantlab.trading.domain.ticks',
        'quantlab.trading.domain.validation',
        'quantlab.trading.domain.watch',
        'quantlab.trading.runtime',
        *MODULES,
    }

    def test_the_import_graph_holds_only_modules_without_an_order_path(self):
        graph = import_graph(*self.MODULES)
        self.assertIn('quantlab.trading.domain.intraday_models', graph)  # the walk really follows the imports
        self.assertEqual(graph - self.ALLOWED, set())

    def test_the_walk_would_find_an_order_path(self):
        found = import_graph('quantlab.trading.runtime.automatic')
        self.assertIn('quantlab.trading.application.automatic', found)

    def test_only_read_only_parts_of_the_program_are_handed_to_it(self):
        tree = ast.parse((ROOT / 'quantlab/trading/runtime/shadow.py').read_text(encoding='utf-8'))
        used = {node.attr for node in ast.walk(tree) if isinstance(node, ast.Attribute) and getattr(node.value, 'id', '') == 'bundle'}
        self.assertEqual(used, {'market_terminal', 'market_connection', 'market_history', 'research_strategies', 'kline_store', 'launch', 'shadow'})
        names = {
            node.attr for module in self.MODULES for node in ast.walk(ast.parse(_file(module).read_text(encoding='utf-8'))) if isinstance(node, ast.Attribute)
        }
        words = {part for name in names for part in name.lower().split('_')}
        self.assertEqual(words & {'submit', 'order', 'orders', 'cancel', 'gateway', 'engine', 'facade', 'broker'}, set())


if __name__ == '__main__':
    unittest.main()
