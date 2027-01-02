"""Official daily stock research covers the sessions from the latest ex-date on.

The research window starts at the first observation of the contract and keeps growing, while the official events carry
reference price ratios only. A position held across an ex-date therefore has no known result. Real stack on the offline
SDK of the rollover rehearsal with synthetic official-shaped documents; no broker, download or owner credential.
"""

from datetime import date, timedelta
from decimal import Decimal
from hashlib import sha256
import json
import unittest

from quantlab.trading.application.codec import loads
from quantlab.trading.application.contracts import StrategyForm, UiAction
from quantlab.trading.application.daily_signal_data import official_daily_result
from quantlab.trading.application.daily_signal_projection import prepare_daily_projection
from quantlab.trading.application.stock_history import StockHistorySync
from quantlab.trading.domain.models import HoldingKind, Market, Side
from quantlab.trading.domain.strategy import StrategyParameters
from quantlab.trading.ports.stock_history import OfficialPayload
from quantlab.trading.adapters.official.stock_data import daily_url
from quantlab.trading.runtime.sinopac_calendar import built_in_calendar
from test_m15b_roll_b1 import D, SIM, RolloverRehearsal, rehearsal, stock_page
from tools.import_official_daily import OfficialDailyImportSource, daily_events_url

STOCK = 'TWSE:2330'
FIRST = date(2027, 1, 4)
TODAY = date(2027, 1, 20)
# Twelve official sessions lie between FIRST and TODAY.
EARLIER_EX_DATE, LATEST_EX_DATE = date(2027, 1, 6), date(2027, 1, 11)
DAILY_FIELDS = ['日期', '成交股數', '成交金額', '開盤價', '最高價', '最低價', '收盤價', '漲跌價差', '成交筆數']
EVENT_FIELDS = ['資料日期', '股票代號', '股票名稱', '除權息前收盤價', '除權息參考價', '權值+息值', '權/息']


def sessions(first: date, before: date) -> tuple[date, ...]:
    return tuple(day for day in built_in_calendar().days if first <= day < before)


def _payload(url: str, body: dict) -> OfficialPayload:
    raw = json.dumps(body, ensure_ascii=False).encode()
    return OfficialPayload(url, sha256(raw).hexdigest(), raw)


def publish(app: RolloverRehearsal, days: tuple[date, ...], ex_dates: tuple[date, ...] = ()) -> None:
    """Import a flat price of 100 for the days; every ex-date leaves the reference price a little below it."""
    payloads = []
    for month in sorted({day.replace(day=1) for day in days}):
        rows = [
            [f'{day.year - 1911:03d}/{day.month:02d}/{day.day:02d}', '1,000', '100,000', '100', '100', '100', '100', '0', '1']
            for day in days
            if day.replace(day=1) == month
        ]
        payloads.append(_payload(daily_url(STOCK, month), {'stat': 'OK', 'title': '2330', 'fields': DAILY_FIELDS, 'data': rows}))
    first, end = days[0], days[-1] + timedelta(days=1)
    events = [[f'{day.year - 1911}年{day.month:02d}月{day.day:02d}日', '2330', 'fixture', '100', '95', '5', '息'] for day in ex_dates]
    body = {'stat': 'OK', 'strDate': first.strftime('%Y%m%d'), 'endDate': days[-1].strftime('%Y%m%d'), 'fields': EVENT_FIELDS, 'data': events}
    payloads.append(_payload(daily_events_url(first, end), body))
    store = app.bundle.kline_store
    store.daily.arrival_clock = app.clock.now
    StockHistorySync(store, OfficialDailyImportSource(tuple(payloads))).refresh(
        STOCK, first, end, today=app.clock.now().astimezone(rehearsal.TAIPEI).date(), consent=True
    )


class StockResearchAfterExDateTests(unittest.TestCase):
    def started(self, today: date, *, max_days: int, kind: HoldingKind = HoldingKind.SWING):
        app = RolloverRehearsal(self, start_day=FIRST, with_stock=True, include_next=False, mxf=False)
        app.setup_day0(deploy=False)
        form = StrategyForm(
            'ex-date-1d',
            Market.STOCK,
            kind,
            min(1, max_days),
            max_days,
            Side.BUY,
            STOCK,
            app.stock_alias,
            SIM,
            Decimal('10000'),
            D('.02'),
            'BUY_AND_HOLD',
        )
        reference = app.engine.create_strategy(form, StrategyParameters('1d', D('.02'), D('10000')))
        app.page_bytes = stock_page(today)
        app.restart(rehearsal.taipei(today, 9, 5))
        app.accepted(UiAction.VALIDATE, target_id=reference)
        return app, reference

    def test_a_held_ex_date_no_longer_refuses_and_only_the_sessions_since_it_are_researched(self):
        app, reference = self.started(TODAY, max_days=1)
        publish(app, sessions(FIRST, TODAY), (EARLIER_EX_DATE, LATEST_EX_DATE))

        receipt = app.do(UiAction.RESEARCH, target_id=reference)

        self.assertTrue(receipt.accepted, receipt)
        result = loads(app.engine.strategy(reference).research_blob)
        self.assertEqual((result.daily_basis.start, result.daily_basis.end), (LATEST_EX_DATE, date(2027, 1, 19)))
        self.assertEqual(result.observations, len(sessions(LATEST_EX_DATE, TODAY)))
        self.assertTrue(result.trades)
        # The shortened window is what every later check of the evidence reads.
        app.accepted(UiAction.DEPLOY, target_id=reference)

    def test_too_few_sessions_since_the_ex_date_say_why(self):
        app, reference = self.started(TODAY, max_days=5)
        publish(app, sessions(FIRST, TODAY), (LATEST_EX_DATE,))

        receipt = app.do(UiAction.RESEARCH, target_id=reference)

        self.assertFalse(receipt.accepted)
        self.assertEqual(receipt.code, 'stock_history_since_ex_date_short')
        self.assertEqual(app.engine.strategy(reference).state, 'RULE_VALID')

    def test_without_an_ex_date_the_window_still_starts_at_the_first_observation(self):
        app, reference = self.started(TODAY, max_days=5)
        publish(app, sessions(FIRST, TODAY))

        self.assertTrue(app.do(UiAction.RESEARCH, target_id=reference).accepted)
        self.assertEqual(loads(app.engine.strategy(reference).research_blob).daily_basis.start, FIRST)

    def test_daily_custom_zero_zero_follows_t_plus_two_sellability(self):
        app, reference = self.started(TODAY, max_days=0, kind=HoldingKind.CUSTOM)
        publish(app, sessions(FIRST, TODAY), (EARLIER_EX_DATE, LATEST_EX_DATE))

        app.accepted(UiAction.RESEARCH, target_id=reference)

        self.assertEqual(loads(app.engine.strategy(reference).research_blob).daily_basis.start, LATEST_EX_DATE)

    def test_evidence_researched_before_an_ex_date_stays_valid_after_it(self):
        app, reference = self.started(date(2027, 1, 14), max_days=1)
        publish(app, sessions(FIRST, date(2027, 1, 14)))
        app.accepted(UiAction.RESEARCH, target_id=reference)
        app.accepted(UiAction.DEPLOY, target_id=reference)

        app.clock.value = rehearsal.taipei(TODAY, 9, 5)
        publish(app, sessions(FIRST, TODAY), (date(2027, 1, 15),))

        record = app.engine.strategy(reference)
        result = loads(record.research_blob)
        calendar = app.engine._strategy_calendar(record, STOCK)
        source = app.engine.daily_signal_source
        # The runtime reads and projects the history outside the writer locks before the engine checks anything.
        for through in (result.daily_basis.end, date(2027, 1, 19)):
            history = source.history(STOCK, calendar, through=through, start=result.daily_basis.start)
            prepare_daily_projection(history, calendar, result.daily_basis, through)
        app.engine._assert_strategy_evidence(record)
        self.assertEqual([event.ex_date for event in history.events], [date(2027, 1, 15)])
        self.assertIs(official_daily_result(app.engine, record, result, history=history), history)


if __name__ == '__main__':
    unittest.main()
