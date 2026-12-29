"""Exercise quote pair rotation on real SharedSDKSession + ShioajiAdapter using a synthetic 105-contract venue."""

from collections import Counter
from dataclasses import replace
from types import SimpleNamespace as NS
import unittest
from unittest.mock import patch

import full_day_rehearsal as rh
from m14_stream_fake import PushBroker
from quantlab.trading.adapters.shioaji import InstrumentBinding, SDK_VERSION, ShioajiAdapter
from quantlab.trading.adapters.shioaji import shared_session
from quantlab.trading.domain.calendar import TradingSession
from quantlab.trading.domain.models import Quote
from quantlab.trading.domain.validation import DomainError
from quantlab.trading.runtime.live_market import CalendarResolver
from quantlab.trading.adapters.shioaji.stock_grid import StockGridEvidence, TWD_ETF_BANDS, TWD_ETF_RULE
from test_trading_adapters import capability, instrument
from test_trading_sdk_facade import contract


def venue(case, count, *, with_stock=False, declared_night=False):
    clock = rh.Clock(rh.taipei(rh.TODAY, 10))
    spec = rh.rehearsal_spec()
    broker = PushBroker(spec, clock)
    contracts, details, bindings = {}, {}, []
    for i in range(count):
        code, iid = f'X{i:03}L6', f'SYM:{i:03}:202611'
        contracts[code] = NS(**(vars(broker.item) | {'code': code}))
        details[code] = NS(**(vars(broker.info) | {'code': code}))
        bindings.append(InstrumentBinding(replace(spec, instrument_id=iid), code))
    if with_stock:
        code = '0050'
        item = contract(code)
        contracts[code] = item
        details[code] = NS(**vars(item), currency='TWD', unit=1000.0, trading_suspended=False)
        stock = replace(instrument(), price_bands=TWD_ETF_BANDS, tick_rule_id=TWD_ETF_RULE)
        evidence = StockGridEvidence(
            code, 'TSE', 'TWD_ETF', 'TW0000050004', 'CEOGEU', 'https://isin.twse.com.tw/isin/e_C_public.jsp?strMode=2', '2026-10-23', 'a' * 64, clock.now()
        )
        bindings.append(InstrumentBinding(stock, code, evidence))
    broker._contracts = NS(get=lambda code: contracts[code], info=lambda contract: details[contract.code])
    module = NS(__version__='1.7.9', Unit=rh.Unit, QuoteType=rh.QuoteType, QuoteVersion=rh.QuoteVersion, Order=lambda **fields: NS(**fields))
    owner = rh.SharedSDKSession(rh.ShioajiSDKFacade(broker, module, environment=rh.SIM))
    case.addCleanup(owner.close)
    owner.login(api_key='offline-fixture', secret_key='offline-fixture')
    ref = 'test-future'
    config = replace(capability(rh.SIM), account_ref=ref)
    catalog = rh.Catalog(tuple(binding.spec for binding in bindings))
    base = rh.built_in_calendar()
    if declared_night:
        next_day = next(day for day in base.days if day > rh.TODAY)
        night = TradingSession(next_day, rh.taipei(rh.TODAY, 15), rh.taipei(rh.TODAY, 23), 'NIGHT')
        base = replace(base, source='synthetic-explicit-night-session', sessions=tuple(sorted((*base.sessions, night), key=lambda s: s.opens_at)))
    calendar = CalendarResolver(NS(catalog=catalog, calendar=base, state=NS(manual_books=(), strategies=())))
    adapter = ShioajiAdapter(
        owner.consumer('execution'),
        clock,
        rh.SIM,
        {ref: broker.account},
        tuple(bindings),
        (config,),
        {ref: rh.D(40000)},
        sdk_version=SDK_VERSION,
        session_resolver=calendar,
        quote_version='v1',
    )
    adapter.attach_authenticated()
    return broker, owner, adapter, tuple(b.spec.instrument_id for b in bindings), tuple(contracts)


class SubscriptionRotationTests(unittest.TestCase):
    def test_a9_bound_shared_native_capacity_keep_obligations_and_add_before_release(self):
        b, owner, a, ids, codes = venue(self, 105)
        # The channel is genuinely leased by the terminal too. Rotation must neither double-bill nor drop its interest.
        terminal = owner.consumer('terminal-capacity-check')
        now = [500.0]
        with patch.object(shared_session, 'monotonic', lambda: now[0]):
            terminal.market_subscribe(b._contracts.get(codes[0]))
            # No genuine market time is advanced: this clock is only the rate-limiter's elapsed time.
            for _ in range(7):
                limit = len(b.subscription_events)
                errors = a.sync_quote_streams(ids, frozenset(ids[:2]))
                self.assertLessEqual(len(b.subscription_events) - limit, 50)
                self.assertLessEqual(b.max_active, 200)
                now[0] += 5.001
            self.assertTrue(errors, 'more than 100 simultaneous two-sided pairs must not all fit')
            for code in codes[:2]:
                self.assertTrue({(code, 'tick'), (code, 'bid_ask')} <= b.active)
            self.assertEqual(Counter(b.subscription_events)[('add', (codes[0], 'tick'))], 1)

            # A new protected month joins; previous position and working-order contracts remain protected.
            old = frozenset(ids[:2])
            new = ids[-1]
            old_keys = {(code, topic) for code in codes[:2] for topic in ('tick', 'bid_ask')}
            cut = len(b.subscription_events)
            a.sync_quote_streams((new, *ids[:-1]), old | {new})
            events = b.subscription_events[cut:]
            for topic in ('tick', 'bid_ask'):
                self.assertIn(('add', (codes[-1], topic)), events)
            removals = [index for index, (op, _) in enumerate(events) if op == 'remove']
            self.assertTrue(removals, events)
            self.assertLess(events.index(('add', (codes[-1], 'bid_ask'))), removals[0])
            self.assertFalse(any(op == 'remove' and key in old_keys for op, key in events))
            self.assertLessEqual(b.max_active, 200)
            self.assertTrue(old_keys <= b.active)

            # Rotate after the first position closes. The terminal still owns its native tick.
            now[0] += 5.001
            a.sync_quote_streams((ids[1], new), frozenset((ids[1], new)))
            self.assertIn((codes[0], 'tick'), b.active)
            for code in (codes[1], codes[-1]):
                self.assertTrue({(code, 'tick'), (code, 'bid_ask')} <= b.active)
        self.assertEqual((b.logins, len(b.polls), b.requests, b.net()), (1, 0, 0, 0))

    def test_a9_partial_replacement_is_not_a_quote_and_the_prior_position_remains_deliverable(self):
        b, _, a, ids, codes = venue(self, 3)
        self.assertFalse(a.sync_quote_streams(ids[:2], frozenset(ids[:1])))
        original = b.subscribe

        def refuse(contract, *, quote_type, version):
            if contract.code == codes[-1] and quote_type is rh.QuoteType.BidAsk:
                raise RuntimeError('scripted offline subscription refusal')
            return original(contract, quote_type=quote_type, version=version)

        with patch.object(b, 'subscribe', new=refuse):
            errors = a.sync_quote_streams((ids[-1], ids[0]), frozenset(ids[:1]))
        self.assertIn(ids[-1], errors)
        self.assertTrue({(codes[0], 'tick'), (codes[0], 'bid_ask')} <= b.active)
        for kind in ('tick_fop', 'bidask_fop'):
            self.assertTrue(b.push(kind, b.raw(kind, code=codes[0])))
        rows = a.stream_quotes((ids[0], ids[-1]))
        self.assertIsInstance(rows[ids[0]], Quote)
        self.assertIsInstance(rows[ids[-1]], DomainError)
        self.assertEqual((b.logins, len(b.polls), b.requests, b.net()), (1, 0, 0, 0))


if __name__ == '__main__':
    unittest.main()
