"""Generated resource provenance and exact common-window coverage, no SDK."""

from datetime import date, datetime, timezone
from decimal import Decimal
from hashlib import sha256
from types import SimpleNamespace
import unittest

from quantlab.trading.adapters.shioaji.account_discovery import discover_accounts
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


if __name__ == '__main__':
    unittest.main()
