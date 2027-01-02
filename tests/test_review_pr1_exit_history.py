"""PR 1 supplementary acceptance tests for exit history restart durability and owner exit cancel guard (rows X-1, X-2, X-5..X-9)."""

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D
from hashlib import sha256
import json
from pathlib import Path
import shutil
import sqlite3
import unittest
from unittest.mock import patch
import zlib

from test_review_pr1_s1 import ReviewSimHarness

from quantlab.trading.adapters.storage.ledger import COMPRESSED, COMPRESS_FROM_BYTES, Ledger
from quantlab.trading.application import codec, engine as engine_mod, exit_history as exit_history_mod
from quantlab.trading.application.codec import _encode, dumps, loads
from quantlab.trading.application.contracts import UiAction
from quantlab.trading.application.engine import TradingEngine
from quantlab.trading.application.exit_history import ExitHistory
from quantlab.trading.application.manual_contracts import ManualOrderForm
from quantlab.trading.application.state import AppState
from quantlab.trading.domain.automatic_calendar import calendar_for_instrument
from quantlab.trading.domain.models import OrderStatus, Side
from quantlab.trading.domain.validation import DomainError


def _pack_fast(payload: str):
    raw = payload.encode('utf-8')
    return COMPRESSED + zlib.compress(raw, 1) if len(raw) >= COMPRESS_FROM_BYTES else payload


def seed_synthetic_orders(ledger_path: Path, base_state: AppState, count: int, *, start_index: int = 1, include_forced_exit: bool = False) -> AppState:
    """Append `count` valid hash-chained `submission_receipt` events to a closed SQLite Ledger."""
    entry = next(order for order in base_state.orders if not order.plan.reduce_only and order.filled)
    encoded = _encode(base_state)
    encoded['fields']['events'] = '__EVENTS_SLOT__'
    encoded['fields']['orders'] = '__ORDERS_SLOT__'
    encoded['fields']['version'] = '__VERSION_SLOT__'
    template = json.dumps(encoded, ensure_ascii=True, sort_keys=True, separators=(',', ':'), allow_nan=False)
    p_before_events, rest = template.split('"__EVENTS_SLOT__"', 1)
    p_before_orders, rest = rest.split('"__ORDERS_SLOT__"', 1)
    p_before_version, p_after_version = rest.split('"__VERSION_SLOT__"', 1)

    events_ring = [json.dumps(kind, ensure_ascii=True) for kind in base_state.events]
    orders_parts = [dumps(order) for order in base_state.orders]
    receipt_json = json.dumps('submission_receipt', ensure_ascii=True)

    conn = sqlite3.connect(ledger_path, isolation_level=None)
    try:
        tip = conn.execute('SELECT seq, digest FROM events ORDER BY seq DESC LIMIT 1').fetchone()
        seq, previous = tip if tip else (0, '0' * 64)
        conn.execute('BEGIN IMMEDIATE')
        last_payload = ''
        for offset in range(count):
            idx = start_index + offset
            if include_forced_exit and offset == 0:
                forced_plan = replace(entry.plan, reduce_only=True, side=Side.SELL, exit_lot_id='prior-lot')
                copy = replace(entry, order_id=f'{idx:032x}', key='forced-exit:prior-lot:1', plan=forced_plan, costs=D('0'))
            else:
                copy = replace(entry, order_id=f'{idx:032x}', key=f'synth:{idx}', costs=D('0'))
            orders_parts.append(dumps(copy))
            events_ring = [*events_ring[-199:], receipt_json]
            seq += 1
            events_str = '{"@":"tuple","value":[' + ','.join(events_ring) + ']}'
            orders_str = '{"@":"tuple","value":[' + ','.join(orders_parts) + ']}'
            payload = f'{p_before_events}{events_str}{p_before_orders}{orders_str}{p_before_version}{seq}{p_after_version}'
            digest = sha256(f'{seq}\nsubmission_receipt\n{previous}\n{payload}'.encode()).hexdigest()
            conn.execute('INSERT INTO events VALUES(?,?,?,?,?)', (seq, 'submission_receipt', _pack_fast(payload), previous, digest))
            previous = digest
            last_payload = payload
        conn.commit()
    finally:
        conn.close()
    restored = loads(last_payload)
    assert isinstance(restored, AppState) and restored.version == seq and len(restored.orders) == len(base_state.orders) + count
    return restored


def open_engine_on_path(path: Path, template_engine: TradingEngine, *, clock, ownership_clock=None, lease_seconds: int = 30, baseline: bool = False):
    ledger = Ledger(path, 'review-pr1-test', datetime.now(timezone.utc), lease_seconds=lease_seconds)
    owner_clock = ownership_clock or (lambda: datetime.now(timezone.utc))
    try:
        if baseline:
            with patch.object(ExitHistory, 'restore', lambda _self, journal: journal.replay_ends()):
                engine = TradingEngine(
                    ledger,
                    clock,
                    template_engine.calendar,
                    template_engine.catalog,
                    template_engine.gateways,
                    configuration=template_engine.configuration,
                    ownership_clock=owner_clock,
                    fees=template_engine.fees,
                    source_profile=template_engine.profile,
                    historical_bars=dict(template_engine.history),
                )
        else:
            engine = TradingEngine(
                ledger,
                clock,
                template_engine.calendar,
                template_engine.catalog,
                template_engine.gateways,
                configuration=template_engine.configuration,
                ownership_clock=owner_clock,
                fees=template_engine.fees,
                source_profile=template_engine.profile,
                historical_bars=dict(template_engine.history),
            )
    except BaseException:
        ledger.close()
        raise
    return ledger, engine


class ExitHistoryAcceptanceTests(ReviewSimHarness):
    """Acceptance rows X-1, X-2, X-5, X-6, X-7, X-8, and X-9."""

    def _pump_at(self, moment, *, bid='24975', ask=None, tolerate_error: bool = False):
        b = D(bid)
        a = b + D('1') if ask is None else D(ask)
        self.step_time(moment, bid=b, ask=a, last=b, tolerate_error=tolerate_error)
        self.pump()

    def _append_unrelated_events(self, count: int = 205):
        before = self.engine.state.version
        for _ in range(count):
            self.engine._persist('filler', self.engine.state)
        self.assertGreater(self.engine.state.version - before, len(self.engine.state.events))

    def _session_time(self, hour: int, minute: int, second: int = 0):
        session = calendar_for_instrument(self.engine.calendar, self.case.spec).day_session(self.engine.state.trading_day)
        return session.opens_at.replace(hour=hour, minute=minute, second=second)

    def test_x1_restart_past_200_events_preserves_two_cancels_count_and_interval(self):
        self.setup_sim(futures_capital=D('95000'), use_ledger=True)
        _, lot = self.open_and_fill(contracts=1, stop_fraction=D('.001'))
        start = self._session_time(9, 5)
        self._pump_at(start, bid='24975')
        self.assertEqual(len(self.exit_orders(lot.lot_id)), 1)

        # Cancel twice before restart with unconfirmed cancel mode.
        self.case.native.cancel_mode = 'Submitted'
        before = self.cancels()
        self._pump_at(start + timedelta(seconds=30), bid='24950')
        self._pump_at(start + timedelta(seconds=60), bid='24950')
        self.assertEqual(self.cancels() - before, 2)

        # Push exit_cancel_pending markers past the 200-event ring buffer and restart.
        self._append_unrelated_events(205)
        self.assertFalse(any(kind.startswith('exit_cancel_pending:') for kind in self.engine.state.events))
        self.clock.value = start + timedelta(seconds=75)
        self.restart_engine(reconcile=True)

        # Interval from the 2nd cancel (+60s) must hold: no cancel at +80s or +89s; 3rd cancel at +90s.
        self._pump_at(start + timedelta(seconds=80), bid='24950')
        self._pump_at(start + timedelta(seconds=89), bid='24950')
        self.assertEqual(self.cancels() - before, 2)
        self._pump_at(start + timedelta(seconds=90), bid='24950')
        self.assertEqual(self.cancels() - before, 3)

        # Complete cancels #4..#10 (7 more -> 10 total including the 2 before restart).
        for sec in range(120, 301, 30):
            self._pump_at(start + timedelta(seconds=sec), bid='24950')
        self.assertEqual(self.cancels() - before, 10)

        # Count was NOT reset on restart: 11th cancel must wait 5 minutes (+600s), not +330s.
        for sec in (330, 450, 599):
            self._pump_at(start + timedelta(seconds=sec), bid='24950')
        self.assertEqual(self.cancels() - before, 10)
        self._pump_at(start + timedelta(seconds=600), bid='24950')
        self.assertEqual(self.cancels() - before, 11)
        self.assertEqual(len(self.exit_orders(lot.lot_id)), 1)
        self.assertLessEqual(self.max_working_exits, 1)

    def _run_x2_scenario(self, *, restart: bool):
        self.setUp()
        self.setup_sim(futures_capital=D('95000'), use_ledger=True)
        _, lot = self.open_and_fill(intraday=True, contracts=1)
        t0 = self._session_time(13, 35)
        self.case.native.place_mode = 'PendingSubmit'
        self._pump_at(t0, bid='24999')
        first = self.exit_orders(lot.lot_id)[-1]
        self.assertEqual(first.status, OrderStatus.SUBMITTING)
        self.assertTrue(first.broker_ref)

        # Expire into UNKNOWN past 10s.
        self._pump_at(t0 + timedelta(seconds=11), bid='24999', tolerate_error=True)
        self.assertEqual(self.exit_orders(lot.lot_id)[-1].status, OrderStatus.UNKNOWN)
        self.assertIn('order_result_unknown', self.engine.state.automatic.reasons)

        if restart:
            self._append_unrelated_events(205)
            self.clock.value = t0 + timedelta(seconds=12)
            self.restart_engine(reconcile=False)

        # Broker confirms Submitted via healthy account query without manual reconcile.
        self.case.native.trades[-1].status.status = 'Submitted'
        self.case.native.place_mode = 'Submitted'
        self._pump_at(t0 + timedelta(seconds=13), bid='24999', tolerate_error=True)
        self.assertEqual(self.exit_orders(lot.lot_id)[-1].status, OrderStatus.ACCEPTED)

        # At +31s cancel, at +32s resend #2 automatically.
        self._pump_at(t0 + timedelta(seconds=31), bid='24995', tolerate_error=True)
        self.assertEqual(self.exit_orders(lot.lot_id)[-1].status, OrderStatus.CANCEL_PENDING)
        self._pump_at(t0 + timedelta(seconds=32), bid='24995', tolerate_error=True)
        exits = self.exit_orders(lot.lot_id)
        self.assertEqual(len(exits), 2)
        self.assertEqual(exits[-1].status, OrderStatus.ACCEPTED)

        # Fill #2 -> flat.
        self.case.native.fill(self.case.native.trades[-1], 1, D('24995'))
        self._pump_at(t0 + timedelta(seconds=34), bid='24995', tolerate_error=True)
        return {
            'exit_count': len(self.exit_orders(lot.lot_id)),
            'statuses': tuple(o.status for o in self.exit_orders(lot.lot_id)),
            'final_qty': sum(p.quantity for p in self.engine.state.positions),
            'broker_positions': self.case.native.list_positions(account=self.case.native.account),
            'max_working': self.max_working_exits,
        }

    def test_x2_forced_exit_numbered_unknown_restart_matches_before_restart(self):
        before_restart = self._run_x2_scenario(restart=False)
        after_restart = self._run_x2_scenario(restart=True)
        self.assertEqual(after_restart, before_restart)
        self.assertEqual(after_restart['exit_count'], 2)
        self.assertEqual(after_restart['statuses'], (OrderStatus.CANCELED, OrderStatus.FILLED))
        self.assertEqual(after_restart['final_qty'], 0)
        self.assertEqual(after_restart['broker_positions'], [])
        self.assertLessEqual(after_restart['max_working'], 1)

    def _count_startup_decodes(self, ledger_path: Path, *, baseline: bool) -> int:
        real_loads = codec.loads
        count = 0

        def counted_loads(text):
            nonlocal count
            count += 1
            return real_loads(text)

        copy_path = self.root / f'x5-{"base" if baseline else "cand"}-{ledger_path.stem}.sqlite'
        shutil.copy2(ledger_path, copy_path)
        patches = [
            patch.object(codec, 'loads', counted_loads),
            patch.object(engine_mod, 'loads', counted_loads),
        ]
        if hasattr(exit_history_mod, 'loads'):
            patches.append(patch.object(exit_history_mod, 'loads', counted_loads))
        for p in patches:
            p.start()
        try:
            ledger, _ = open_engine_on_path(copy_path, self.engine, clock=self.clock, baseline=baseline)
            ledger.close()
        finally:
            for p in reversed(patches):
                p.stop()
        return count

    def test_x5_startup_snapshot_decode_count_independent_of_order_count(self):
        self.setup_sim(futures_capital=D('95000'), use_ledger=True)
        _, lot = self.open_and_fill(intraday=True, contracts=1)
        t0 = self._session_time(13, 35)
        self._pump_at(t0, bid='24999')
        self.case.native.fill(self.case.native.trades[-1], 1, D('24999'))
        self._pump_at(t0 + timedelta(seconds=2), bid='24999')

        base_state = self.engine.state
        small_path = self.root / 'x5-small.sqlite'
        large_path = self.root / 'x5-large.sqlite'
        self._ledger.backup(small_path)
        shutil.copy2(small_path, large_path)
        seed_synthetic_orders(small_path, base_state, 20)
        seed_synthetic_orders(large_path, base_state, 120)

        base_small = self._count_startup_decodes(small_path, baseline=True)
        cand_small = self._count_startup_decodes(small_path, baseline=False)
        base_large = self._count_startup_decodes(large_path, baseline=True)
        cand_large = self._count_startup_decodes(large_path, baseline=False)

        self.assertEqual(cand_small, base_small, (cand_small, base_small))
        self.assertEqual(cand_large, base_large, (cand_large, base_large))
        self.assertEqual(cand_small, cand_large, (cand_small, cand_large))

    def _rewrite_old_ledger(self, ledger_path: Path, *, inject_undecodable: bool) -> None:
        """Rewrite a ledger to pre-fix form: plain 'submission_receipt' (no new marker), valid hash chain."""
        from quantlab.trading.adapters.storage.ledger import unpack

        conn = sqlite3.connect(ledger_path, isolation_level=None)
        try:
            rows = conn.execute('SELECT seq, kind, payload FROM events ORDER BY seq').fetchall()
            rebuilt: list[tuple[str, str]] = []
            injected = False
            for _seq, kind, stored in rows:
                payload = unpack(stored)
                new_kind = 'submission_receipt' if kind.startswith('submission_receipt:') else kind
                rebuilt.append((new_kind, payload))
                if inject_undecodable and not injected and new_kind == 'submission_receipt' and 'forced-exit:' in payload:
                    injected = True
                    rebuilt.append(('submission_receipt', '{"@":"legacy.removed.SnapshotV0","forced-exit:":"old-format"}'))
                    rebuilt.append(('exit_cancel_pending:malformed-no-timestamp', '{"@":"legacy.removed.SnapshotV0"}'))
                    rebuilt.append(('submission_receipt:forced_exit:malformed-no-ref', '{"@":"legacy.removed.SnapshotV0"}'))
            # Update final snapshot's version so TradingEngine.__init__ accepts the rewritten sequence length.
            final_kind, final_payload = rebuilt[-1]
            final_state = loads(final_payload)
            assert isinstance(final_state, AppState)
            rebuilt[-1] = (final_kind, dumps(replace(final_state, version=len(rebuilt))))

            conn.execute('BEGIN IMMEDIATE')
            conn.execute('DELETE FROM events')
            previous = '0' * 64
            for seq, (kind, payload) in enumerate(rebuilt, 1):
                digest = sha256(f'{seq}\n{kind}\n{previous}\n{payload}'.encode()).hexdigest()
                conn.execute('INSERT INTO events VALUES(?,?,?,?,?)', (seq, kind, _pack_fast(payload), previous, digest))
                previous = digest
            conn.commit()
        finally:
            conn.close()

    def test_x6_old_ledger_without_marker_and_undecodable_intermediate_opens_without_auto_resend(self):
        for inject_undecodable in (True, False):
            with self.subTest(inject_undecodable=inject_undecodable):
                self.setUp()
                self.setup_sim(futures_capital=D('95000'), use_ledger=True)
                _, lot = self.open_and_fill(intraday=True, contracts=1)
                t0 = self._session_time(13, 35)
                self.case.native.place_mode = 'PendingSubmit'
                self._pump_at(t0, bid='24999')
                self._pump_at(t0 + timedelta(seconds=11), bid='24999', tolerate_error=True)
                self.assertEqual(self.exit_orders(lot.lot_id)[-1].status, OrderStatus.UNKNOWN)

                old_path = self.root / f'x6-old-{int(inject_undecodable)}.sqlite'
                self._ledger.backup(old_path)
                self._rewrite_old_ledger(old_path, inject_undecodable=inject_undecodable)

                # Reopen old ledger on fresh Ledger + TradingEngine: must open cleanly!
                self._ledger = Ledger(old_path, 'review-pr1-test', datetime.now(timezone.utc))
                self.addCleanup(self._ledger.close)
                self.clock.value = t0 + timedelta(seconds=12)
                self.restart_engine(reconcile=False)

                # Even when broker confirms Submitted via healthy query, old ledger has no submit-time marker -> MUST NOT auto-resend.
                self.case.native.trades[-1].status.status = 'Submitted'
                self.case.native.place_mode = 'Submitted'
                cancels_before = self.cancels()
                for sec in (13, 31, 32, 62, 63):
                    self._pump_at(t0 + timedelta(seconds=sec), bid='24995', tolerate_error=True)
                self.assertEqual(len(self.exit_orders(lot.lot_id)), 1)
                self.assertEqual(self.cancels(), cancels_before)
                self.assertEqual(sum(p.quantity for p in self.engine.state.positions), 1)

    def test_x7_mid_ledger_tampering_rejected_like_baseline(self):
        self.setup_sim(futures_capital=D('95000'), use_ledger=True)
        _, lot = self.open_and_fill(intraday=True, contracts=1)
        t0 = self._session_time(13, 35)
        self._pump_at(t0, bid='24999')
        self._pump_at(t0 + timedelta(seconds=30), bid='24995')
        self._pump_at(t0 + timedelta(seconds=31), bid='24995')
        self.assertGreaterEqual(self.engine.state.version, 8)
        src_path = self.root / 'x7-src.sqlite'
        mid_seq = self.engine.state.version // 2
        self._ledger.backup(src_path)

        for mode in ('payload', 'kind', 'digest'):
            with self.subTest(mode=mode):
                tampered = self.root / f'x7-{mode}.sqlite'
                shutil.copy2(src_path, tampered)
                conn = sqlite3.connect(tampered, isolation_level=None)
                try:
                    conn.execute('BEGIN IMMEDIATE')
                    if mode == 'payload':
                        conn.execute('UPDATE events SET payload=? WHERE seq=?', ('{"tampered":true}', mid_seq))
                    elif mode == 'kind':
                        conn.execute('UPDATE events SET kind=? WHERE seq=?', ('submission_receipt:forced_exit:forged:ref', mid_seq))
                    else:
                        old_digest = conn.execute('SELECT digest FROM events WHERE seq=?', (mid_seq,)).fetchone()[0]
                        bad = ('0' if old_digest[0] != '0' else '1') + old_digest[1:]
                        conn.execute('UPDATE events SET digest=? WHERE seq=?', (bad, mid_seq))
                    conn.commit()
                finally:
                    conn.close()

                base_copy = self.root / f'x7-{mode}-base.sqlite'
                cand_copy = self.root / f'x7-{mode}-cand.sqlite'
                shutil.copy2(tampered, base_copy)
                shutil.copy2(tampered, cand_copy)

                with self.assertRaises(DomainError) as base_err:
                    open_engine_on_path(base_copy, self.engine, clock=self.clock, baseline=True)
                with self.assertRaises(DomainError) as cand_err:
                    open_engine_on_path(cand_copy, self.engine, clock=self.clock, baseline=False)
                self.assertEqual(base_err.exception.code, 'journal_failed')
                self.assertEqual(cand_err.exception.code, base_err.exception.code)

    def test_x8_steady_state_40_rounds_working_and_closed_exits_zero_history_reads(self):
        self.setup_sim(futures_capital=D('95000'), use_ledger=True)
        # Lot A: open, stop triggers, fills -> closed exit.
        _, lot_a = self.open_and_fill(contracts=1, stop_fraction=D('.001'), minute=1)
        t_close = self._session_time(9, 5)
        self._pump_at(t_close, bid='24975')
        self.case.native.fill(self.case.native.trades[-1], 1, D('24975'))
        self._pump_at(t_close + timedelta(seconds=2), bid='24975')
        self.assertEqual(sum(p.quantity for p in self.engine.state.positions), 0)

        # Lot B: same strategy opens a fresh lot and leaves an active working exit order.
        self.step_time(self._session_time(9, 10), bid=D('24999'), ask=D('25000'), last=D('25000'))
        self.pump((self.bar(),))
        self.case.native.fill(self.case.native.trades[-1], 1, D('25000'))
        self.refresh()
        lot_b = next(p for p in self.engine.state.positions if p.quantity > 0)
        t_work = self._session_time(9, 15)
        self._pump_at(t_work, bid='24975')
        self.assertEqual(self.exit_orders(lot_b.lot_id)[-1].status, OrderStatus.ACCEPTED)

        # Push events past 200 and restart so startup builds the index once.
        self._append_unrelated_events(205)
        self.clock.value = t_work + timedelta(seconds=5)
        self.restart_engine(reconcile=True)

        # 40 steady-state rounds with both a working exit (Lot B) and a closed exit (Lot A): 0 ledger history reads.
        with (
            patch.object(self._ledger, 'replay', wraps=self._ledger.replay) as replay,
            patch.object(self._ledger, '_verified', wraps=self._ledger._verified) as verified,
            patch.object(self._ledger, 'replay_ends', wraps=self._ledger.replay_ends) as replay_ends,
        ):
            for idx in range(1, 41):
                self._pump_at(t_work + timedelta(seconds=5 + idx * 5), bid='24975')
        self.assertEqual((replay.call_count, verified.call_count, replay_ends.call_count), (0, 0, 0))
        self.assertEqual(len(self.broker_working_exits(lot_b.lot_id)), 1)
        self.assertEqual(self.exit_orders(lot_a.lot_id)[-1].status, OrderStatus.FILLED)
        self.assertLessEqual(self.max_working_exits, 1)

    def test_x9_forced_window_owner_exit_cancel_partial_fill_waits_for_newer_query(self):
        for side in (Side.BUY, Side.SELL):
            with self.subTest(side=side.value):
                self.setUp()
                self.setup_sim(futures_capital=D('95000'), use_ledger=True)
                _, lot = self.open_and_fill(intraday=True, side=side, contracts=4, stop_fraction=D('.001'))
                self.assertEqual((lot.direction, lot.quantity), (side, 4))

                # Owner submits a manual exit order for all 4 contracts during the manual session (before 13:30).
                t_submit = self._session_time(13, 25, 0)
                self.step_time(t_submit, bid=D('24999'), ask=D('25000'), last=D('25000'))
                exit_side = Side.SELL if side is Side.BUY else Side.BUY
                quote = self.engine.quotes[lot.instrument_id]
                owner_price = quote.bid if exit_side is Side.SELL else quote.ask
                form = ManualOrderForm(
                    self.case.scope,
                    f'owner-exit-{side.value.lower()}',
                    lot.instrument_id,
                    exit_side,
                    lot.quantity,
                    owner_price,
                    owner_price,
                    exit_lot_id=lot.lot_id,
                )
                preview = self.case.service.execute(self.case.command(UiAction.PREVIEW_MANUAL, manual_order=form))
                self.assertTrue(preview.accepted, preview)
                submit = self.case.service.execute(
                    self.case.command(UiAction.SUBMIT_MANUAL, manual_order=replace(form, confirmed=True, preview_id=preview.reference))
                )
                self.assertTrue(submit.accepted, submit)
                self.refresh()
                owner_exit = self.exit_orders(lot.lot_id)[-1]
                owner_trade = self.case.native.trades[-1]
                self.assertEqual(owner_exit.status, OrderStatus.ACCEPTED)
                self.assertIn('owner_closed_position', self.engine.state.automatic.reasons)

                # Forced window at 13:35:00 cancels the owner's exit order.
                t_force = self._session_time(13, 35, 0)
                self._pump_at(t_force, bid='24999')
                self.assertEqual(self.exit_orders(lot.lot_id)[-1].status, OrderStatus.CANCEL_PENDING)
                self.assertEqual(self.engine.state.automatic.forced_attempts, ())

                # Cancel crosses a partial fill of 1 of 4 contracts at the broker.
                self.case.native.fill(owner_trade, 1, owner_price)
                owner_trade.status.status = 'Cancelled'

                # Before any account query refreshes, local state is still CANCEL_PENDING -> 0 orders sent.
                before = self.placed()
                self.pump()
                self.assertEqual(self.placed(), before)

                # Apply the fill+cancel via refresh, then simulate cached observations that are NOT a newer confirming query:
                # (1) older than cancel timestamp, (2) missing the canceled owner order, (3) stale ACCEPTED status.
                self.step_time(t_force + timedelta(seconds=1), bid=D('24999'), ask=D('25000'), last=D('25000'))
                self.assertEqual(self.exit_orders(lot.lot_id)[-1].status, OrderStatus.CANCELED)
                self.assertEqual(self.exit_orders(lot.lot_id)[-1].filled, 1)
                confirmed_obs = self.engine.manual_observations[lot.account_ref]

                stale_observations = (
                    replace(confirmed_obs, as_of=t_force - timedelta(seconds=1)),
                    replace(confirmed_obs, orders=tuple(row for row in confirmed_obs.orders if row.local_order_id != owner_exit.order_id)),
                    replace(
                        confirmed_obs,
                        orders=tuple(
                            replace(row, status=OrderStatus.ACCEPTED, cumulative_quantity=0) if row.local_order_id == owner_exit.order_id else row
                            for row in confirmed_obs.orders
                        ),
                    ),
                )
                for bad_obs in stale_observations:
                    self.engine.manual_observations[lot.account_ref] = bad_obs
                    self.engine.manual_protective_observations[lot.account_ref] = bad_obs
                    self.pump()
                    self.assertEqual(self.placed(), before)
                    self.assertEqual(self.engine.state.automatic.forced_attempts, ())

                # Newer account query confirms the canceled owner order (filled=1) and remaining position (3).
                self._pump_at(t_force + timedelta(seconds=2), bid='24999')
                self.assertEqual(self.placed(), before + 1)
                new_exit = self.exit_orders(lot.lot_id)[-1]
                self.assertEqual((new_exit.plan.side, new_exit.plan.quantity), (exit_side, 3))
                self.assertTrue(new_exit.key.startswith('forced-exit:'))

                # Fill remaining 3 contracts -> total 4 closed, flat, never opposite side.
                self.case.native.fill(self.case.native.trades[-1], 3, owner_price)
                self._pump_at(t_force + timedelta(seconds=3), bid='24999')
                self.assertEqual(sum(o.filled for o in self.exit_orders(lot.lot_id)), 4)
                self.assertEqual(sum(p.quantity for p in self.engine.state.positions), 0)
                self.assertEqual(self.case.native.list_positions(account=self.case.native.account), [])
                self.assertLessEqual(self.max_working_exits, 1)
                self.assertLessEqual(self.max_broker_working_exits, 1)


if __name__ == '__main__':
    unittest.main()
