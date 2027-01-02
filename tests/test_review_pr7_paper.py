"""Cold replay acceptance using the synthetic paper journal only."""

from contextlib import closing
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import itertools
import json
from pathlib import Path
import sqlite3
from statistics import median
import time
import unittest
from unittest.mock import patch

from quantlab import paper
from quantlab.core import canonical_json, content_hash
from tests import test_paper, test_t11_part_c


INSERT_EVENT = 'INSERT INTO journal(identity,operation,payload,state_hash) VALUES (?,?,?,?)'


def trading_events():
    """A synthetic session with orders, partial executions and FIFO closes."""
    start = datetime(2026, 10, 9, 1, tzinfo=timezone.utc)
    contracts = (test_paper.CID, 'TAIFEX:TX:202610', 'TAIFEX:MTX:202610')
    yield 'initialize', dict(account_id='synthetic', cash='100000')
    for cycle in itertools.count():
        now = (start + timedelta(seconds=25 * cycle)).isoformat().replace('+00:00', 'Z')
        for side, suffix in (('buy', 'open'), ('sell', 'close'), ('buy', 'cancel')):
            if suffix == 'cancel' and cycle % 4:
                continue
            oid = f'order-{cycle:04d}-{suffix}'
            price = '20000' if side == 'buy' else '20005'
            intent = dict(
                client_order_id=oid,
                strategy_hash='synthetic',
                contract_id=contracts[cycle % len(contracts)],
                side=side,
                quantity=3,
                order_type='limit',
                limit_price=price,
                created_at=now,
            )
            yield 'intent', dict(intent=intent, now=now, window_seconds=60, quote=dict(price=price), trade_date='2026-10-09')
            yield 'ack', dict(order_id=oid)
            sequence = 1
            if suffix == 'cancel':
                yield 'cancel_request', dict(order_id=oid, now=now)
                yield 'event', dict(order_id=oid, event_id=f'{oid}-cancel', sequence=sequence, timestamp=now, type='cancel')
                continue
            if suffix == 'open' and cycle % 5 == 0:
                yield 'amend', dict(order_id=oid, price='20001', amend_key=f'{oid}-amend', now=now, window_seconds=60)
                yield 'event', dict(order_id=oid, event_id=f'{oid}-amend', sequence=sequence, timestamp=now, type='amend')
                sequence += 1
            quantities = ((2, 1) if side == 'buy' else (1, 2)) if cycle % 3 == 0 else (3,)
            for fill_sequence, quantity in enumerate(quantities, sequence):
                fill_id = f'{oid}-fill-{fill_sequence}'
                yield (
                    'event',
                    dict(
                        order_id=oid,
                        event_id=fill_id,
                        sequence=fill_sequence,
                        timestamp=now,
                        type='fill',
                        fill_id=fill_id,
                        quantity=quantity,
                        price=price,
                        multiplier='10',
                        commission='10',
                        tax='4',
                    ),
                )
        if cycle % 16 == 0:
            for operation in ('kill', 'manual_order_lock'):
                yield operation, dict(active=True)
                yield operation, dict(active=False)


def realistic_events(*, restart_per_order=False, orders_per_day=None):
    """Realistic writer shape: content-hashed order ids, full quotes, optional restarts and day rollovers."""
    start = datetime(2026, 10, 9, 1, tzinfo=timezone.utc)
    strategy_hash = content_hash('synthetic')
    yield 'initialize', dict(account_id='synthetic', cash='100000000')
    for index in itertools.count():
        if orders_per_day is None:
            now = (start + timedelta(seconds=60 * index)).isoformat().replace('+00:00', 'Z')
            trade_date = '2026-10-09'
            session_open = '2026-10-09T00:45:00Z'
            session_end = '2026-10-09T05:00:00Z'
            slot = index
            price = '20000'
        else:
            day, slot = divmod(index, orders_per_day)
            day_start = start + timedelta(days=day)
            trade_date = day_start.date().isoformat()
            session_open = (day_start - timedelta(minutes=15)).isoformat().replace('+00:00', 'Z')
            session_end = (day_start + timedelta(hours=4)).isoformat().replace('+00:00', 'Z')
            now = (day_start + timedelta(seconds=61 * slot)).isoformat().replace('+00:00', 'Z')
            price = '20000' if index % 2 == 0 else '20010'
        oid = content_hash(['binding', index, 0])
        side = 'buy' if index % 2 == 0 else 'sell'
        if restart_per_order:
            yield 'restart', {}
            if orders_per_day is not None:
                yield 'reconcile', {'order_statuses': {}}
        if orders_per_day is not None and slot == 0:
            reference = (
                dict(price='20000', known_at=(day_start - timedelta(hours=1)).isoformat().replace('+00:00', 'Z'), version='synthetic')
                if index % 2 == 1
                else None
            )
            yield (
                'daily_baseline',
                dict(
                    trade_date=trade_date,
                    equity=str(100000000 - 14 * index),
                    reference=reference,
                    now=now,
                    method='pinned_opening_reference' if reference else 'flat_opening_cash',
                ),
            )
        intent = dict(
            client_order_id=oid,
            strategy_hash=strategy_hash,
            contract_id=test_paper.CID,
            side=side,
            quantity=1,
            order_type='market',
            created_at=now,
        )
        quote = dict(
            account_id='synthetic',
            contract_id=test_paper.CID,
            timestamp=now,
            price=price,
            trade_date=trade_date,
            session_open=session_open,
            session_end=session_end,
            margin_per_contract='10000',
        )
        yield (
            'intent',
            dict(
                intent=intent,
                trade_date=trade_date,
                session_open=session_open,
                session_end=session_end,
                quote=quote,
                now=now,
                window_seconds=60,
            ),
        )
        yield 'ack', dict(order_id=oid)
        fill_id = oid + ':fill'
        yield (
            'event',
            dict(
                order_id=oid,
                event_id=fill_id,
                fill_id=fill_id,
                sequence=1,
                timestamp=now,
                type='fill',
                quantity=1,
                price=price,
                multiplier='10',
                commission='10',
                tax='4',
            ),
        )


def reference_replay(records):
    """The original replay loop, including a full copy and hash for each row."""
    state = paper._initial()
    for _, operation, payload, expected in records:
        state = paper._reduce(state, operation, json.loads(payload))
        if content_hash(state) != expected:
            raise paper.JournalConflict('journal replay checksum mismatch')
    return state


class ReviewPR7PaperTests(unittest.TestCase):
    def setUp(self):
        self.fixture = test_paper.PaperTests()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()
        self.broker = self.fixture.broker

    def write_snapshot(self, path, records, state):
        with closing(sqlite3.connect(path)) as db, db:
            db.execute('CREATE TABLE journal (seq INTEGER PRIMARY KEY, identity TEXT UNIQUE, operation TEXT, payload TEXT, state_hash TEXT)')
            db.execute('CREATE TABLE materialized (id INTEGER PRIMARY KEY, state TEXT)')
            db.executemany(INSERT_EVENT, records)
            db.execute('INSERT INTO materialized VALUES (1, ?)', (canonical_json(state),))

    def test_l7_1(self):
        self.assertEqual(test_t11_part_c.paper_oracle(), test_t11_part_c.PAPER_EXPECTED)
        self.fixture.submit('buy')
        self.broker.apply_event(self.fixture.event('buy'))
        self.fixture.submit('sell', side='sell')
        self.broker.apply_event(self.fixture.event('sell', price='20005'))
        self.broker.set_manual_order_lock(True)
        self.broker.set_kill_switch(True)
        with closing(sqlite3.connect(self.fixture.path)) as db:
            records = db.execute('SELECT identity,operation,payload,state_hash FROM journal ORDER BY seq').fetchall()
        state = paper._initial()
        for count, (_, operation, payload, expected_hash) in enumerate(records, 1):
            with self.subTest(count=count, operation=operation):
                # The copy-preserving append reducer remains independently callable.
                state = paper._reduce(state, operation, json.loads(payload))
                self.assertEqual(content_hash(state), expected_hash)
                path = Path(self.fixture.tmp.name) / f'prefix-{count}.sqlite'
                self.write_snapshot(path, records[:count], state)
                self.assertEqual(paper.PaperBroker.read_snapshot(path), state)
        self.assertEqual(self.broker.snapshot(), state)
        self.assertEqual(state['positions'], {})
        self.assertEqual(len(state['fills']), 2)
        self.assertEqual(len(state['round_trips']), 1)

    def test_l7_1_differential(self):
        events = list(itertools.islice(trading_events(), 550))
        _, reserved = events[1]
        oid = '啟始-留單'
        reserve = dict(reserved, intent=dict(reserved['intent'], client_order_id=oid))
        events.insert(1, ('intent', reserve))
        obsolete = dict(reserve, intent=dict(reserve['intent'], client_order_id='0-rejected'))
        events.insert(2, ('risk_reject', dict(obsolete, reason='manual_order_lock')))
        events.insert(3, ('quarantine', dict(event_id='q', raw={'b': '紙上', 'a': [-0.0, False, None]})))
        _, first_fill = next((op, payload) for op, payload in events if op == 'event' and payload['type'] == 'fill')
        now = '2026-10-09T03:45:00Z'
        late_restart = len(events)
        day2_now = '2026-10-10T01:00:00Z'
        day3_now = '2026-10-11T01:00:00Z'
        day2_open = dict(
            intent=dict(reserved['intent'], client_order_id='day2-open', side='buy', quantity=2, created_at=day2_now),
            now=day2_now,
            window_seconds=60,
            quote=dict(price='20000'),
            trade_date='2026-10-10',
        )
        day2_close = dict(
            intent=dict(reserved['intent'], client_order_id='day2-close', side='sell', quantity=1, created_at=day2_now),
            now=day2_now,
            window_seconds=60,
            quote=dict(price='20010'),
            trade_date='2026-10-10',
        )
        day3_close = dict(
            intent=dict(reserved['intent'], client_order_id='day3-close', side='sell', quantity=1, created_at=day3_now),
            now=day3_now,
            window_seconds=60,
            quote=dict(price='20015'),
            trade_date='2026-10-11',
        )
        events.extend(
            [
                ('restart', {}),
                ('restart', {}),
                ('reconcile', {'order_statuses': {oid: 'accepted', '0-rejected': 'rejected', 'order-0000-open': 'filled'}}),
                ('restart', {}),
                ('reconcile', {'order_statuses': {}}),
                ('amend', dict(order_id=oid, price='20009', amend_key='late', now=now, window_seconds=60)),
                ('event', dict(order_id=oid, sequence=1, timestamp=now, type='amend')),
                ('event', dict(first_fill, order_id=oid, sequence=2, timestamp=now, quantity=1, price='20009')),
                ('event', dict(order_id=oid, sequence=3, timestamp=now, type='unknown')),
                ('intent', reserve),
                ('event', dict(order_id=oid, sequence=1, timestamp=now, type='ack')),
                ('amend', dict(order_id=oid, price='20009', amend_key='zero-window-1', now=now, window_seconds=0)),
                ('amend', dict(order_id=oid, price='20009', amend_key='zero-window-2', now=now, window_seconds=0)),
                ('event', dict(order_id=oid, sequence=2, timestamp=now, type='reject')),
                ('quarantine', dict(event_id='q', raw={'b': '已更新', 'a': [True, 1.25]})),
                ('quarantine', dict(event_id='0-q', raw={'note': 'prefix'})),
                ('quarantine', dict(event_id='啟始-q', raw={'note': 'unicode'})),
                ('quarantine', dict(event_id='z-q', raw={'note': 'suffix'})),
                ('quarantine', dict(event_id='0-q', raw={'note': 'prefix-updated'})),
                ('daily_baseline', dict(trade_date='2026-10-09', equity='100000', reference=None, now=now, method='flat_opening_cash')),
                ('daily_baseline', dict(trade_date='2026-10-09', equity='99000', reference=None, now=now, method='flat_opening_cash')),
                (
                    'daily_baseline',
                    dict(
                        trade_date='2026-10-10',
                        equity='99500',
                        reference=dict(price='20000', known_at='2026-10-10T00:00:00Z', version='synthetic'),
                        now=day2_now,
                        method='pinned_opening_reference',
                    ),
                ),
                ('intent', day2_open),
                ('ack', dict(order_id='day2-open')),
                (
                    'event',
                    dict(
                        first_fill,
                        order_id='day2-open',
                        event_id='day2-fill-1',
                        fill_id='day2-fill-1',
                        sequence=1,
                        timestamp=day2_now,
                        quantity=1,
                        price='20000',
                    ),
                ),
                ('daily_baseline', dict(trade_date='2026-10-10', equity='99486', reference=None, now=day2_now, method='flat_opening_cash')),
                ('intent', day2_close),
                ('ack', dict(order_id='day2-close')),
                (
                    'event',
                    dict(
                        first_fill,
                        order_id='day2-close',
                        event_id='day2-fill-2',
                        fill_id='day2-fill-2',
                        sequence=1,
                        timestamp=day2_now,
                        quantity=1,
                        price='20010',
                    ),
                ),
                ('restart', {}),
                ('reconcile', {'order_statuses': {}}),
                (
                    'daily_baseline',
                    dict(
                        trade_date='2026-10-11',
                        equity='99572',
                        reference=dict(price='20010', known_at='2026-10-11T00:00:00Z', version='synthetic'),
                        now=day3_now,
                        method='pinned_opening_reference',
                    ),
                ),
                ('intent', day3_close),
                ('ack', dict(order_id='day3-close')),
                (
                    'event',
                    dict(
                        first_fill,
                        order_id='day3-close',
                        event_id='day3-fill-1',
                        fill_id='day3-fill-1',
                        sequence=1,
                        timestamp=day3_now,
                        quantity=1,
                        price='20015',
                    ),
                ),
                # Update an earlier trade_date in daily_pnl and insert an earlier baseline key.
                (
                    'event',
                    dict(
                        first_fill,
                        order_id='day2-open',
                        event_id='day2-fill-late',
                        fill_id='day2-fill-late',
                        sequence=2,
                        timestamp=day3_now,
                        quantity=1,
                        price='20000',
                    ),
                ),
                ('daily_baseline', dict(trade_date='2026-10-08', equity='100000', reference=None, now=now, method='flat_opening_cash')),
                ('consecutive_loss_halt', {}),
                ('risk_breach', {}),
                ('reconcile_failure', {}),
            ]
        )

        records = []
        state = paper._initial()
        replay_state = deepcopy(paper._initial())
        checksum = paper._ReplayChecksum()
        for index, (operation, payload) in enumerate(events):
            raw = canonical_json(payload)
            state = paper._reduce(state, operation, json.loads(raw))
            expected_hash = content_hash(state)
            records.append((str(index), operation, raw, expected_hash))
            event = json.loads(raw)
            paper._reduce(replay_state, operation, event, replay=True)
            self.assertEqual(checksum.digest(replay_state, operation, event), expected_hash, f'step {index} {operation}')
        self.assertEqual(replay_state, state)
        for name in ('orders', 'fills', 'round_trips'):
            self.assertGreater(len(state[name]), 75)
        self.assertGreaterEqual(len(state['daily_equity_baselines']), 4)
        self.assertGreaterEqual(len(state['daily_pnl']), 3)
        self.assertGreaterEqual(len(state['quarantined']), 4)
        self.assertEqual(state['fills'][first_fill['fill_id']]['price'], '20009')
        self.assertEqual(state['orders'][oid]['status'], 'rejected')

        path = Path(self.fixture.tmp.name) / 'differential.sqlite'
        self.write_snapshot(path, records, state)
        self.assertEqual(paper.PaperBroker.read_snapshot(path), reference_replay(records))

        baseline_row = next(i for i, (_, op, _, _) in enumerate(records) if op == 'daily_baseline')
        day3_fill_row = next(i for i, (_, op, raw, _) in enumerate(records) if op == 'event' and '"day3-fill-1"' in raw)
        quarantine_row = next(i for i, (_, op, raw, _) in enumerate(records) if op == 'quarantine' and '"0-q"' in raw)
        cases = {}
        for index in (0, len(records) // 2, late_restart + 1, baseline_row, day3_fill_row, quarantine_row, len(records) - 1):
            row = records[index]
            cases[f'checksum at {index}'] = records[:index] + [(*row[:3], 'corrupt')] + records[index + 1 :]
        for label, operation, payload in (
            ('partial reconcile', 'reconcile', canonical_json({'order_statuses': {oid: 'accepted', 'missing': 'cancelled'}})),
            ('bad order key', 'risk_reject', canonical_json(dict(obsolete, intent=dict(obsolete['intent'], client_order_id=7), reason='invalid'))),
            ('bad baseline key', 'daily_baseline', json.dumps(dict(trade_date=7, equity='100000', now=day3_now))),
            ('bad baseline UTF-8', 'daily_baseline', r'{"trade_date":"2026-10-12","equity":"\ud800","now":"2026-10-12T01:00:00Z"}'),
            ('bad quarantine key', 'quarantine', json.dumps(dict(event_id=7, raw={'a': 1}))),
            ('bad quarantine nonfinite', 'quarantine', '{"event_id":"q-nan","raw":{"x":1e400}}'),
            ('bad UTF-8', 'manual_order_lock', r'{"active":"\ud800"}'),
            ('nonfinite value', 'kill', '{"active":1e400}'),
            ('unknown operation', 'unknown', '{}'),
        ):
            cases[label] = [*records, ('invalid', operation, payload, 'corrupt')]
        missing_day_intent = dict(
            intent=dict(reserved['intent'], client_order_id='no-day-order', created_at=day3_now), now=day3_now, window_seconds=60, quote=dict(price='20000')
        )
        missing_day_raw = canonical_json(missing_day_intent)
        missing_day_state = paper._reduce(state, 'intent', json.loads(missing_day_raw))
        missing_day_fill = canonical_json(
            dict(first_fill, order_id='no-day-order', event_id='no-day-fill', fill_id='no-day-fill', sequence=1, timestamp=day3_now, quantity=1, price='20000')
        )
        cases['bad daily_pnl key'] = [
            *records,
            ('no-day-intent', 'intent', missing_day_raw, content_hash(missing_day_state)),
            ('no-day-fill', 'event', missing_day_fill, 'corrupt'),
        ]

        for label, corrupted in cases.items():
            with self.subTest(label=label):
                with self.assertRaises(Exception) as baseline:
                    reference_replay(corrupted)
                path.unlink()
                self.write_snapshot(path, corrupted, state)
                with self.assertRaises(type(baseline.exception)) as current:
                    paper.PaperBroker.read_snapshot(path)
                self.assertIs(type(current.exception), type(baseline.exception))
                self.assertEqual(str(current.exception), str(baseline.exception))

    def test_l7_2(self):
        # Build stored checksums with the full canonical encoder, outside the
        # timed reads. Verify all realistic 3,000-row shapes three times each.
        shapes = (
            ('hashed_ids', False, None),
            ('hashed_ids_with_restarts', True, None),
            ('reopen_per_order_1perday', True, 1),
        )
        for label, restart_per_order, orders_per_day in shapes:
            state = paper._initial()
            records = []
            stream = realistic_events(restart_per_order=restart_per_order, orders_per_day=orders_per_day)
            for index, (operation, payload) in enumerate(itertools.islice(stream, 3000), 1):
                encoded = canonical_json(payload)
                paper._reduce(state, operation, json.loads(encoded), replay=True)
                records.append((f'{label}-{index:04d}', operation, encoded, content_hash(state)))
            expected = deepcopy(state)
            self.assertEqual(len(records), 3000)
            min_orders = 490 if orders_per_day == 1 else 700
            min_trips = 240 if orders_per_day == 1 else 350
            self.assertGreaterEqual(len(expected['orders']), min_orders)
            self.assertGreaterEqual(len(expected['fills']), min_orders)
            self.assertGreaterEqual(len(expected['round_trips']), min_trips)
            if restart_per_order:
                self.assertGreaterEqual(sum(op == 'restart' for _, op, _, _ in records), min_orders)
            if orders_per_day == 1:
                self.assertGreaterEqual(len(expected['daily_equity_baselines']), min_orders)
                self.assertGreaterEqual(len(expected['daily_pnl']), min_orders)
            order_keys = list(expected['orders'])
            self.assertNotEqual(order_keys, sorted(order_keys))

            path = Path(self.fixture.tmp.name) / f'benchmark-{label}-3000.sqlite'
            self.write_snapshot(path, records, expected)
            samples = []
            for _ in range(3):
                start = time.perf_counter()
                actual = paper.PaperBroker.read_snapshot(path)
                samples.append(time.perf_counter() - start)
                self.assertEqual(actual, expected)
            med = median(samples)
            print(
                f'L7-2 cold replay 3000 ({label}): runs={[round(s, 6) for s in samples]} median={round(med, 6)}s',
                flush=True,
            )
            with self.subTest(shape=label):
                self.assertLess(med, 3)

        self.fixture.submit()
        with patch.object(paper, 'deepcopy', wraps=deepcopy) as copies:
            paper.PaperBroker.read_snapshot(self.fixture.path)
        copies.assert_called_once()

    def test_l7_3(self):
        self.fixture.submit()
        before = self.broker.snapshot()
        invalid = {'order_statuses': {'a': 'cancelled', 'missing': 'accepted'}}
        with self.broker._transaction() as db:
            with self.assertRaisesRegex(KeyError, 'missing'):
                self.broker._append(db, before, 'reconcile', invalid, 'bad-append')
            self.assertEqual(before['orders']['a']['status'], 'accepted')
            self.assertIsNone(db.execute("SELECT seq FROM journal WHERE identity='bad-append'").fetchone())

        with closing(sqlite3.connect(self.fixture.path)) as db, db:
            db.executemany(INSERT_EVENT, [('bad-middle', 'reconcile', canonical_json(invalid), 'bad-hash'), ('suffix', 'kill', '{"active":true}', 'bad-hash')])
        with self.assertRaisesRegex(KeyError, 'missing'):
            self.broker.snapshot()
        self.assertIsNone(self.broker._verified_restore)
        with closing(sqlite3.connect(self.fixture.path)) as db, db:
            self.assertEqual(db.execute('SELECT state FROM materialized').fetchone()[0], canonical_json(before))
            db.execute("DELETE FROM journal WHERE identity IN ('bad-middle','suffix')")
        self.assertEqual(self.broker.snapshot(), before)

    def test_l7_4(self):
        self.fixture.submit()
        self.broker.apply_event(self.fixture.event())
        original = self.broker.snapshot()
        for snapshot in (paper.PaperBroker.read_snapshot(self.fixture.path), self.broker.snapshot()):
            snapshot['orders']['a']['intent']['quantity'] = 500
            snapshot['fills'].clear()
            snapshot['lots'][0]['quantity'] = 0
            self.assertEqual(self.broker.snapshot(), original)
            self.assertEqual(paper.PaperBroker.read_snapshot(self.fixture.path), original)

    def test_l7_5(self):
        result = unittest.TestResult()
        original_case = test_paper.PaperTests('test_partial_fill_cancel_race_and_replay')
        unittest.TestSuite([original_case]).run(result)
        self.assertEqual(result.testsRun, 1)
        self.assertEqual(result.skipped + result.errors + result.failures, [])
