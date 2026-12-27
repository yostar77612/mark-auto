"""Account reads with a deliberately observation-only client."""

from dataclasses import replace
from types import SimpleNamespace as NS
from unittest import TestCase

from quantlab.trading.domain.validation import DomainError
from quantlab.trading.runtime.ledger_correction_reader import read_account
from tests.test_trading_ledger_correction_evidence import AT, ENTRY, INS, SIM, snapshot


class ReaderTests(TestCase):
    def setUp(self):
        self.calls = []
        self.state = NS(environment=SIM, account_ref='sim-A', orders=(), positions=(), cursors=())
        self.reservations = []
        self.physical = ('F', 'synthetic', 'A')
        self.health = NS(state='Healthy', reasons=[])
        self.deal = NS(seq='deal1', quantity=2, price=105, datetime=AT)
        self.raw = NS(id='order1', account=self.physical, action='Sell', octype='Cover', price_type='MKT', price=0, quantity=2)
        self.status = NS(
            id='order1', modified_price=None, status='Filled', deals=[self.deal], order_datetime=ENTRY, order_quantity=2, deal_quantity=2, cancel_quantity=0
        )
        self.trades = [NS(order=self.raw, status=self.status, contract=NS(code='X', security_type='FUT'))]
        self.positions = [NS(code='X', quantity=2, direction='Buy', price=100)]
        client = NS(
            update_status=lambda account: self.calls.append(('refresh', account)),
            list_trades=lambda: self.calls.append('orders') or self.trades,
            trade_cache_health=lambda account: self.health,
            list_positions=lambda account, unit: self.calls.append(('positions', account, unit)) or self.positions,
        )
        self.adapter = NS(
            environment=SIM,
            _account=lambda ref: self.physical,
            _account_identity=lambda a: a,
            client=client,
            clock=NS(now=lambda: AT),
            bindings={'X': NS(spec=INS, sdk_code='X')},
            share_unit='Share',
            event_log=[],
            orders={},
        )

    def read(self):
        return read_account(self.adapter, self.state, 'sim-A', INS.instrument_id, reserve_position=lambda: self.reservations.append(len(self.calls))).receipt

    def test_two_real_refreshes_preserve_market_fill_and_identity(self):
        first, second = self.read(), self.read()
        self.assertNotEqual(first.read_id, second.read_id)
        self.assertEqual(self.calls, [('refresh', self.physical), 'orders', ('positions', self.physical, 'Share')] * 2)
        self.assertEqual(self.reservations, [2, 5])
        expected = snapshot(2, refs=('order1',))
        self.assertEqual(first.observation, replace(expected, positions=(replace(expected.positions[0], source='EXTERNAL'),)))
        self.assertEqual(first.external, second.external)
        self.assertEqual(first.external[0].deals[0].price, 105)
        self.assertEqual(first.external[0].order_price, 0)

    def test_unproven_data_is_refused(self):
        for obj, key, bad in (
            (self.deal, 'datetime', AT.replace(tzinfo=None)),
            (self.health, 'reasons', ['gap']),
            (self.status, 'status', 'PartFilled'),
            (self.status, 'id', 'other'),
            (self.status, 'cancel_quantity', 1),
            (self.raw, 'price_type', 'LMT'),
            (self.raw, 'octype', 'New'),
            (self.adapter, 'environment', None),
            (self.adapter, 'bindings', {}),
        ):
            with self.subTest(key=key):
                old = getattr(obj, key)
                setattr(obj, key, bad)
                with self.assertRaises(DomainError):
                    self.read()
                setattr(obj, key, old)
        self.trades *= 2
        with self.assertRaises(DomainError):
            self.read()
