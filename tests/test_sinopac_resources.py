"""Generated resource provenance and exact common-window coverage, no SDK."""

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from hashlib import sha256
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from quantlab.trading.adapters.shioaji.account_discovery import discover_accounts
from quantlab.trading.adapters.shioaji.stock_grid import StockGridEvidence, validate_stock_grid
from quantlab.trading.application.sinopac_contracts import SinopacConnectionSettings
from quantlab.trading.domain.models import Environment, QuantityUnit
from quantlab.trading.domain.validation import DomainError
from quantlab.trading.runtime.sinopac_calendar import built_in_calendar, DATES_SHA256
from quantlab.trading.runtime.sinopac_resources import generated_resources


class GeneratedResourcesTests(unittest.TestCase):
    def test_calendar_is_exact_242_dates_a_year_and_half_open_shared_window(self):
        calendar = built_in_calendar()
        self.assertEqual(
            DATES_SHA256,
            {
                2026: 'd3c732424aec69876919d1ead875db629ccc10348d146414014ba1727811c96c',
                2027: '91eedd2531c1d5456417e466849beb3b6f40240504f189bfb4e37ba4d9f98b5e',
            },
        )
        self.assertEqual({day.year for day in calendar.days}, set(DATES_SHA256))
        for year, digest in DATES_SHA256.items():
            days = [day.isoformat() for day in calendar.days if day.year == year]
            self.assertEqual(len(days), 242)
            self.assertEqual(sha256(('\n'.join(days) + '\n').encode()).hexdigest(), digest)
        for closed in ((1, 1), (2, 2), (2, 3), (2, 10), (3, 1), (4, 30), (9, 15), (10, 25), (12, 24), (12, 31)):
            self.assertNotIn(date(2027, *closed), calendar.days)
        self.assertEqual([day for day in calendar.days if day.year == 2027][::241], [date(2027, 1, 4), date(2027, 12, 30)])
        self.assertEqual(calendar.session_at(datetime(2027, 1, 4, 1, tzinfo=timezone.utc)).trade_date, date(2027, 1, 4))
        self.assertEqual(calendar.calendar_id, 'm2-manual-common-day-2026', 'open books and orders name this identity')
        self.assertNotIn(date(2026, 7, 10), calendar.days)
        self.assertNotIn(date(2026, 2, 13), calendar.days)
        self.assertIn(date(2026, 2, 23), calendar.days)
        self.assertEqual(calendar.session_at(datetime(2026, 11, 2, 1, tzinfo=timezone.utc)).kind, 'DAY')
        for stamp in (datetime(2026, 11, 2, 5, 30, tzinfo=timezone.utc), datetime(2028, 1, 3, 1, tzinfo=timezone.utc)):
            with self.assertRaises(DomainError):
                calendar.session_at(stamp)

    def test_actual_tmf_month_limits_and_exchange_margin_not_broker_funds(self):
        now = datetime(2026, 11, 1, tzinfo=timezone.utc)
        raw_account = SimpleNamespace(account_type='F', broker_id='F002000', account_id='1234567', signed=True)
        accounts = discover_accounts([raw_account], Environment.BROKER_SIMULATION, alias_key=b'fake-account-alias-key-for-tests!')
        actual = SimpleNamespace(code='TMFK6', security_type='FUT', exchange='TAIFEX', region='TW', target_code=None)
        info = SimpleNamespace(
            **vars(actual),
            root='TMF',
            delivery_month='202611',
            delivery_date=date(2026, 11, 18),
            multiplier=10,
            tick_basis='fixed',
            tick_rule=None,
            tick=1,
            limit_up=33000,
            limit_down=27000,
        )
        facade = SimpleNamespace(execution_contracts=lambda kind: [actual], contracts=SimpleNamespace(get=lambda code: actual, info=lambda item: info))
        owner = SimpleNamespace(
            accounts=accounts,
            configuration=SinopacConnectionSettings(),
            shared=SimpleNamespace(facade=facade),
            clock=SimpleNamespace(now=lambda: now),
            query_ready=True,
            classifications={},
        )
        resources = generated_resources(owner, accounts[0].alias)
        spec = resources.catalog.instruments[0]
        self.assertEqual(spec.delivery_month, '202611')
        self.assertEqual(spec.unit, QuantityUnit.CONTRACT)
        self.assertEqual(spec.multiplier, Decimal('10'))
        self.assertEqual(spec.margin, Decimal('35050'))
        self.assertIn('exchange', resources.margin_source)
        self.assertEqual(resources.limits[0].upper, Decimal('33000'))
        self.assertEqual(resources.limits[0].observed_at, now)
        self.assertFalse(resources.capabilities[0].can_trade)
        self.assertFalse(hasattr(resources, 'cash'))
        info.limit_up = None
        missing = generated_resources(owner, accounts[0].alias)
        self.assertEqual(missing.limits, ())


class StockClassificationTests(unittest.TestCase):
    """The broker facts expire every five minutes; the classification beside them is announced once a day."""

    def setUp(self):
        self.now = datetime(2026, 11, 2, 1, tzinfo=timezone.utc)
        raw = SimpleNamespace(account_type='S', broker_id='F002000', account_id='1234567', signed=True)
        accounts = discover_accounts([raw], Environment.BROKER_SIMULATION, alias_key=b'fake-account-alias-key-for-tests!')
        stock = self.stock = SimpleNamespace(code='2330', exchange='TSE', currency='TWD', trading_suspended=False, unit=1000, limit_down=90, limit_up=110)
        self.owner = SimpleNamespace(
            accounts=accounts,
            configuration=SinopacConnectionSettings(),
            shared=SimpleNamespace(facade=SimpleNamespace(contracts=SimpleNamespace(get=lambda code: stock, info=lambda item: stock))),
            clock=SimpleNamespace(now=lambda: self.now),
            query_ready=True,
            classifications={},
        )
        self.site = Mock(side_effect=self.published)
        patcher = patch('quantlab.trading.runtime.sinopac_resources.load_classification', self.site)
        patcher.start()
        self.addCleanup(patcher.stop)

    @staticmethod
    def published(code, exchange, now):
        source = (now + timedelta(hours=8)).date().isoformat()
        return StockGridEvidence(
            code, exchange, 'COMMON_STOCK', 'TW0002330008', 'ESVUFR', 'https://isin.twse.com.tw/isin/e_C_public.jsp?strMode=2', source, 'a' * 64, now
        )

    def renew(self, **later):
        self.now += timedelta(**later)
        binding = generated_resources(self.owner, self.owner.accounts[0].alias).bindings[0]
        validate_stock_grid(binding.spec, binding.sdk_code, 'TSE', binding.stock_grid, self.now)
        return binding.stock_grid.as_of

    def test_one_reading_serves_the_renewals_of_its_day(self):
        first = self.renew()
        for _ in range(3):
            self.assertEqual(self.renew(minutes=5), first)
        self.assertEqual(self.site.call_count, 1)
        self.assertEqual(self.renew(hours=15), self.now, 'after midnight in Taipei it is read again')
        self.assertEqual(self.site.call_count, 2)

    def test_a_site_that_cannot_be_read_does_not_take_the_exits_away(self):
        first = self.renew()
        self.site.side_effect = DomainError('classification_unavailable', 'TimeoutError')
        self.assertEqual(self.renew(days=1), first)
        self.assertEqual(self.renew(days=6), first, 'seven days is what the check of the grid accepts')
        with self.assertRaises(DomainError) as raised:
            self.renew(seconds=1)
        self.assertEqual(raised.exception.code, 'classification_unavailable')
        self.site.side_effect = self.published
        self.assertEqual(self.renew(), self.now)

    def test_a_first_reading_that_fails_and_a_contradicting_one_are_never_covered_up(self):
        self.site.side_effect = DomainError('classification_unavailable', 'TimeoutError')
        with self.assertRaises(DomainError):
            self.renew()
        self.site.side_effect = self.published
        self.renew()
        self.site.side_effect = DomainError('instrument_unresolved', 'classification row evidence')
        with self.assertRaises(DomainError) as raised:
            self.renew(days=1)
        self.assertEqual(raised.exception.code, 'instrument_unresolved')
        self.site.side_effect = DomainError('classification_unavailable', 'TimeoutError')
        for later in ({'milliseconds': 500}, {'days': 5}):  # the engine asks again twice a second
            with self.assertRaises(DomainError) as raised:
                self.renew(**later)
            self.assertEqual(raised.exception.code, 'classification_unavailable', 'the reading from before is gone')

    def test_a_reading_from_the_future_of_a_corrected_clock_is_not_used(self):
        self.renew(minutes=20)
        self.assertEqual(self.renew(minutes=-20), self.now)
        self.assertEqual(self.site.call_count, 2)
        self.renew(minutes=20)
        self.site.side_effect = DomainError('classification_unavailable', 'TimeoutError')
        with self.assertRaises(DomainError):
            self.renew(days=-1)

    def test_each_market_has_its_own_reading(self):
        self.renew()
        self.stock.exchange = 'OTC'
        with self.assertRaises(DomainError):  # the evidence below names the page of the other market
            self.renew()
        self.assertEqual([call.args[1] for call in self.site.call_args_list], ['TSE', 'OTC'])


if __name__ == '__main__':
    unittest.main()
