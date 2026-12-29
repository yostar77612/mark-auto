"""A push-capable native boundary for the existing allowance fixture. No broker or cache writes."""

from collections import Counter
from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace

from test_manual_trading import ManualSDK
from test_trading_sdk_facade import QuoteType, QuoteVersion
from tests.market_time_fixtures import wall_clock


def configure_allowance_sdk(test):
    """Equip only this isolated native stub; every original ready() must really complete physical subscriptions."""
    case = test.case
    test.assertIs(type(case.native), ManualSDK)
    module = test.bundle.sinopac_connection.shared.facade._module
    test.assertIsInstance(module, SimpleNamespace)
    module.QuoteType, module.QuoteVersion = QuoteType, QuoteVersion
    ready = case.ready

    def checked_ready():
        ready()
        audit = case.native._seen
        # Verify native RPCs and registration, not just that the Python fixture exposes the two enums.
        physical = [(row[1][0].code, row[2]['quote_type'], row[2]['version']) for row in audit if row[0] == 'subscribe']
        test.assertCountEqual(
            physical, [(row.sdk_code, topic, QuoteVersion.v1) for row in case.resources.bindings for topic in (QuoteType.Tick, QuoteType.BidAsk)]
        )
        for name in ('set_on_tick_fop_v1_callback', 'set_on_bidask_fop_v1_callback'):
            installed = [row[1][0] for row in audit if row[0] == name]
            test.assertEqual(len(installed), 1)
            test.assertTrue(callable(installed[0]))
        first = [row[1][0] for row in audit if row[0] == 'snapshots']
        test.assertEqual(len(first), 1)
        test.assertCountEqual((item.code for item in first[0]), (row.sdk_code for row in case.resources.bindings))

    case.ready = checked_ready


class AllowanceMarket:
    def __init__(self, test, *, bootstrap=None):
        self.test = test
        case = test.case
        self.native, self.clock = case.native, case.clock
        test.assertIs(type(self.native), ManualSDK)
        self.ids = {binding.sdk_code: binding.spec.instrument_id for binding in case.resources.bindings}
        self.prices = {code: 25000 + 10 * i for i, code in enumerate(self.ids)}
        self.callbacks, self.active, self.acquisitions = {}, set(), Counter()
        self.deliveries, self.snapshots = Counter(), []
        record, answer = self.native._record, self.native.snapshots

        def audited(name, *args, **kwargs):
            value = record(name, *args, **kwargs)
            if name in ('set_on_tick_fop_v1_callback', 'set_on_bidask_fop_v1_callback'):
                self.callbacks['tick' if 'on_tick_' in name else 'bid_ask'] = args[0]
            elif name in ('subscribe', 'unsubscribe'):
                (contract,) = args
                test.assertIs(kwargs['version'], QuoteVersion.v1)
                topic = kwargs['quote_type'].value
                key = (contract.code, topic)
                if name == 'subscribe':
                    test.assertNotIn(key, self.active)
                    self.active.add(key)
                    self.acquisitions[key] += 1
                else:
                    test.assertIn(key, self.active)
                    self.active.remove(key)
            return value

        def snapshots(contracts, **kwargs):
            items = tuple(contracts)
            self.snapshots.append((self.clock.now(), tuple(item.code for item in items)))
            rows = answer(items, **kwargs)
            return rows if bootstrap is None else bootstrap(rows)

        self.native._record, self.native.snapshots = audited, snapshots
        case.ready()
        self.assert_leases()
        test.assertEqual(len(self.snapshots), 1, 'one physical bootstrap request for the whole set')
        test.assertCountEqual(self.snapshots[0][1], self.ids)
        test.assertEqual(test.asked('snapshots'), 1)

    def assert_leases(self):
        expected = {(code, topic) for code in self.ids for topic in ('tick', 'bid_ask')}
        self.test.assertEqual(self.active, expected)
        self.test.assertEqual(self.acquisitions, Counter({key: 1 for key in expected}))

    def assert_no_poll(self):
        # Do not use the fixture's generic audit list here: the accounting tests intentionally clear it.
        self.test.assertEqual(len(self.snapshots), 1, 'ordinary rounds must not issue a native snapshot')
        self.assert_leases()

    def send(self, code, topic, *, payload_code=True, source=None, price=None):
        """Send a raw V1 message through the actual registered SDK dispatch multiplexer."""
        self.test.assertIn((code, topic), self.active)
        source = self.clock.now() if source is None else source
        price = self.prices[code] if price is None else price
        fields = {'datetime': wall_clock(source), 'simtrade': False}
        if payload_code is not None:
            fields['code'] = code if payload_code is True else payload_code
        if topic == 'tick':
            fields.update(close=price, volume=1)
        elif topic == 'bid_ask':
            fields.update(bid_price=[price - 1], ask_price=[price], bid_volume=[3], ask_volume=[4])
        else:
            raise AssertionError(topic)
        self.callbacks[topic]('TAIFEX', SimpleNamespace(**fields))
        self.deliveries[(code, topic)] += 1

    def pair(self, code, **fields):
        for topic in ('tick', 'bid_ask'):
            self.send(code, topic, **fields)

    def assert_mark(self, code, *, source=None, received=None, price=None):
        test = self.test
        key = self.ids[code]
        test.assertIn(key, test.bundle.engine.quotes)
        q = test.bundle.engine.quotes[key]
        price = Decimal(self.prices[code] if price is None else price)
        source = self.clock.now() if source is None else source
        received = source if received is None else received
        test.assertEqual((q.instrument_id, q.source_at, q.received_at, q.bid, q.ask, q.last), (key, source, received, price - 1, price, price))
        test.assertEqual((q.source, q.quality), ('SHIOAJI', 'VERIFIED'))
        return q

    def round(self, codes=(), *, step=0.5, after=None):
        self.clock.value += timedelta(seconds=step)
        for code in codes:
            self.pair(code)
        if after is not None:
            after()
        self.test.bundle.poll_ports()
