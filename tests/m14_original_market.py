"""Explicit offline execution-market publisher for the original integration fixtures.

Uses documented fake native setters and successful subscribe acknowledgements.
No engine data injection, no implicit clock-based publishing on account reads.
"""

from collections import Counter
from decimal import Decimal
from types import SimpleNamespace

from test_manual_trading import ManualSDK
from test_trading_sdk_facade import QuoteType, QuoteVersion
from tests.market_time_fixtures import wall_clock


class NativeEvents:
    """Pure fake-venue publication. The caller owns actual native acknowledgements."""

    def __init__(self, native, clock, callbacks, active):
        assert isinstance(native, ManualSDK)
        self.native, self.clock = native, clock
        self.callbacks, self.active = callbacks, active
        self.acquired = Counter()
        self.deliveries = Counter()

    def emit(self, code, topic, source, *, stock=False, price=25000, bid=24999, ask=25000, trial=False, expected=True):
        """One explicit exchange event at source, delivered at the actual fake-clock instant."""
        family = 'stk' if stock else 'fop'
        callback = self.callbacks.get(family if topic == 'tick' else 'bidask_' + family)
        if (code, topic) not in self.active or callback is None or getattr(self.native, 'offline', False):
            if expected:
                raise AssertionError((code, topic, self.active, tuple(self.callbacks)))
            return False
        raw = dict(code=code, datetime=wall_clock(source), simtrade=trial)
        if stock:
            raw.update(suspend=False, intraday_odd=False)
        if topic == 'tick':
            raw.update(close=Decimal(str(price)), volume=1)
        else:
            raw.update(bid_price=[Decimal(str(bid))], ask_price=[Decimal(str(ask))], bid_volume=[int(bool(bid))], ask_volume=[int(bool(ask))])
        callback('TSE' if stock else 'TAIFEX', SimpleNamespace(**raw))
        self.deliveries[(code, topic)] += 1
        return True

    def pair(self, code='TMFL6', *, source=None, stock=False, price=25000, bid=24999, ask=25000, trial=False, expected=True):
        source = self.clock.now() if source is None else source
        # Two independent messages; both are really delivered, not assumed to have been received.
        first = self.emit(code, 'bid_ask', source, stock=stock, bid=bid, ask=ask, trial=trial, expected=expected)
        second = self.emit(code, 'tick', source, stock=stock, price=price, trial=trial, expected=expected)
        assert not expected or first and second
        return first and second


class OriginalMarket(NativeEvents):
    """Attach audited native hooks to the original StrictSDK-derived manual fixture only."""

    def __init__(self, native, clock, module):
        assert isinstance(native, ManualSDK) and isinstance(module, SimpleNamespace)
        super().__init__(native, clock, {}, set())
        module.QuoteType, module.QuoteVersion = QuoteType, QuoteVersion
        for kind, alias in (('tick_fop', 'fop'), ('tick_stk', 'stk'), ('bidask_fop', 'bidask_fop'), ('bidask_stk', 'bidask_stk')):
            name = 'set_on_' + kind + '_v1_callback'
            setter = getattr(native, name)

            def install(callback, bind=False, *, setter=setter, alias=alias):
                assert bind is False
                setter(callback, bind=bind)
                self.callbacks[alias] = callback

            setattr(native, name, install)
        subscribe, unsubscribe, logout = native.subscribe, native.unsubscribe, native.logout

        def acquire(contract, *args, **kwargs):
            key = (contract.code, kwargs['quote_type'].value)
            assert kwargs['version'] is QuoteVersion.v1
            assert key not in self.active, key
            result = subscribe(contract, *args, **kwargs)
            self.active.add(key)
            self.acquired[key] += 1
            return result

        def release(contract, *args, **kwargs):
            key = (contract.code, kwargs['quote_type'].value)
            result = unsubscribe(contract, *args, **kwargs)
            self.active.discard(key)
            return result

        def close():
            result = logout()
            self.active.clear()
            self.callbacks.clear()
            return result

        native.subscribe, native.unsubscribe, native.logout = acquire, release, close
