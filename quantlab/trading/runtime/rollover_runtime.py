"""Off-lock rollover witness computation using the accepted frozen comparators.

Reads the retained manual-resources journal on a separate read-only SQLite
connection, extracts same-ledger history cuts, runs rollover_additions and
same_day_additions outside bundle.lock and engine.lock, and publishes witnesses
only if catalogue, ledger closes, baseline evidence and stamp still match.
"""

from contextlib import closing
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from hashlib import sha256
import logging
from pathlib import Path
import sqlite3
from threading import Condition, Lock, Thread, current_thread
import zlib

from quantlab.trading.adapters.shioaji.sdk import InstrumentBinding
from quantlab.trading.adapters.storage.ledger import unpack
from quantlab.trading.application.codec import loads
from quantlab.trading.application.daily_closes import SOURCE_ID
from quantlab.trading.application.rollover_witness import RolloverKind, RolloverWitness, engine_ledger_id, judging_calendar
from quantlab.trading.domain.automatic_calendar import TAIPEI, automatic_day_calendar
from quantlab.trading.domain.calendar import TradingCalendar
from quantlab.trading.domain.models import Environment, Market
from quantlab.trading.domain.strategy import is_index_future_contract
from quantlab.trading.domain.validation import DomainError

from .manual_resources import ManualResourceState
from . import roll_calendar_evidence as roll
from .same_day_roll import same_day_additions


logger = logging.getLogger(__name__)
_RETRY_AFTER = timedelta(seconds=30)


@dataclass(frozen=True)
class _Snapshot:
    engine: object
    stamp: object
    ledger_id: str
    trading_day: date
    base_calendar: TradingCalendar
    catalog: object
    current_bindings: tuple[InstrumentBinding, ...]
    gateways: tuple[str, ...]
    manual_markets: tuple[tuple[str, Market], ...]
    closes: tuple
    evidence: object
    legacy_evidence: object
    orders: tuple
    positions: tuple
    manual_requests: tuple
    closing_quotes: tuple
    journal_path: Path
    input_key: tuple
    base_key: tuple
    observed_bases: tuple[tuple[datetime, TradingCalendar], ...] = ()


def has_calendar_mismatch(engine) -> bool:
    """Fast lock-safe check: True iff a prior futures close or today's baseline mismatches current calendars."""
    if engine is None or engine.storage_failed or engine.state.engine_closed:
        return False
    if engine.configuration.environment is not Environment.BROKER_SIMULATION:
        return False
    gateways = tuple(sorted(engine.gateways))
    markets = getattr(engine, 'manual_markets', {})
    if not gateways or any(ref not in markets for ref in gateways):
        return False
    supported = tuple(spec for spec in engine.catalog.instruments if spec.market is Market.STOCK or is_index_future_contract(spec))
    if not supported:
        return False
    try:
        envelope_cal = automatic_day_calendar(engine.calendar, supported)
    except DomainError:
        return False
    state = engine.state
    day = state.trading_day
    if day not in envelope_cal.days:
        return False
    index = envelope_cal.index(day)
    if index > 0:
        previous_day = envelope_cal.days[index - 1]
        fut_specs = tuple(spec for spec in supported if spec.market is Market.INDEX_FUTURE)
        fut_cal = automatic_day_calendar(engine.calendar, fut_specs) if fut_specs else None
        if fut_cal is not None:
            for row in state.daily_account_closes:
                if (
                    row.trade_date == previous_day
                    and not row.invalidated
                    and row.source_id == SOURCE_ID
                    and markets.get(row.account_ref) is Market.INDEX_FUTURE
                    and (row.calendar_id, row.calendar_version) != (fut_cal.calendar_id, fut_cal.version)
                ):
                    return True
    for evidence in (state.automatic_daily_evidence, state.daily_baseline_evidence):
        if (
            evidence is not None
            and evidence.trade_date == day
            and (evidence.calendar_id, evidence.calendar_version) != (envelope_cal.calendar_id, envelope_cal.version)
        ):
            return True
    return False


class _UnreadableJournal(Exception):
    pass


def _read_resource_journal(path: Path) -> tuple[ManualResourceState, ...] | None:
    """Verify the entire append-only resource journal on an independent read-only connection."""
    if not path.is_absolute() or path.is_symlink() or not path.is_file():
        return None
    try:
        with closing(sqlite3.connect(str(path), timeout=2)) as conn:
            conn.execute('PRAGMA query_only=ON')
            found = conn.execute('SELECT schema_version FROM metadata').fetchall()
            if found not in ([(2,)], [(3,)]):
                return None
            rows = conn.execute('SELECT seq,kind,payload,previous_hash,digest FROM events ORDER BY seq').fetchall()
    except (sqlite3.Error, OSError) as error:
        raise _UnreadableJournal from error
    if not rows:
        return None
    states = []
    sequence, previous = 0, '0' * 64
    for seq, kind, raw_payload, prev_hash, digest in rows:
        sequence += 1
        try:
            payload = unpack(raw_payload)
        except (ValueError, zlib.error):
            return None
        expected = sha256(f'{seq}\n{kind}\n{previous}\n{payload}'.encode()).hexdigest()
        if seq != sequence or prev_hash != previous or digest != expected or kind != 'manual_resources_observed':
            return None
        try:
            value = loads(payload)
        except DomainError:
            return None
        if not isinstance(value, ManualResourceState):
            return None
        states.append(value)
        previous = digest
    return tuple(states)


def _state_time(state: ManualResourceState) -> datetime:
    return max(binding.spec.effective_at for binding in state.bindings)


def _base_for(snap: _Snapshot, moment: datetime) -> TradingCalendar:
    """Use an in-memory observed base <= moment when available in this process, else current base."""
    matched = [cal for obs_at, cal in snap.observed_bases if obs_at <= moment]
    return matched[-1] if matched else snap.base_calendar


def _on_or_before(moment: datetime, through: date, base_calendar: TradingCalendar) -> bool:
    if moment.astimezone(TAIPEI).date() <= through:
        return True
    for session in base_calendar.sessions:
        if session.opens_at <= moment <= session.closes_at and session.trade_date <= through:
            return True
    return False


def _resolve_month(instrument_id: str, bindings_by_id: dict[str, InstrumentBinding]):
    """Return (True, month_or_None) for supported future/stock, or (False, None) if unresolvable."""
    binding = bindings_by_id.get(instrument_id)
    if binding is None:
        return False, None
    if binding.spec.market is Market.STOCK:
        return True, None
    month = roll._month(binding)
    if month is None:
        return False, None
    return True, month


def _build_history_cut(scope: roll.Scope, through: date, snap: _Snapshot, bindings_by_id: dict[str, InstrumentBinding]):
    accounts = frozenset(scope.account_set)
    order_months, position_months, quote_months = set(), set(), set()
    orders_by_id = {order.order_id: order for order in snap.orders}
    for order in snap.orders:
        if order.plan.account_ref not in accounts:
            continue
        if (order.fill_count_day is not None and order.fill_count_day <= through) or _on_or_before(order.plan.decision_at, through, snap.base_calendar):
            ok, month = _resolve_month(order.plan.instrument_id, bindings_by_id)
            if not ok:
                return None
            if month is not None:
                order_months.add(month)
    for request in snap.manual_requests:
        if request.scope.account_ref not in accounts:
            continue
        if request.plan is not None:
            if _on_or_before(request.plan.decision_at, through, snap.base_calendar):
                ok, month = _resolve_month(request.plan.instrument_id, bindings_by_id)
                if not ok:
                    return None
                if month is not None:
                    order_months.add(month)
        elif request.order_id:
            linked = orders_by_id.get(request.order_id)
            if linked is None:
                return None
            if (linked.fill_count_day is not None and linked.fill_count_day <= through) or _on_or_before(linked.plan.decision_at, through, snap.base_calendar):
                ok, month = _resolve_month(linked.plan.instrument_id, bindings_by_id)
                if not ok:
                    return None
                if month is not None:
                    order_months.add(month)
    for lot in snap.positions:
        if lot.account_ref not in accounts:
            continue
        if lot.holding_origin <= through or lot.entry_trade_date <= through:
            ok, month = _resolve_month(lot.instrument_id, bindings_by_id)
            if not ok:
                return None
            if month is not None:
                position_months.add(month)
    for row in snap.closing_quotes:
        if row.account_ref not in accounts or row.trade_date > through:
            continue
        if row.quote.instrument_id != row.bar.instrument_id:
            return None
        ok, month = _resolve_month(row.quote.instrument_id, bindings_by_id)
        if not ok:
            return None
        if month is not None:
            quote_months.add(month)
    for close in snap.closes:
        if close.account_ref not in accounts or close.trade_date > through:
            continue
        for inst_id in close.closing_quote_refs:
            ok, month = _resolve_month(inst_id, bindings_by_id)
            if not ok:
                return None
            if month is not None:
                quote_months.add(month)
        for row in close.closing_quotes:
            ok, month = _resolve_month(row.quote.instrument_id, bindings_by_id)
            if not ok:
                return None
            if month is not None:
                quote_months.add(month)
    return roll.HistoryCut(scope, through, frozenset(order_months), frozenset(position_months), frozenset(quote_months))


def _first_seen_time(states: tuple[ManualResourceState, ...], instrument_id: str) -> datetime | None:
    for state in states:
        if any(binding.spec.instrument_id == instrument_id for binding in state.bindings):
            return _state_time(state)
    return None


def _traded_before_listing(snap: _Snapshot, states: tuple[ManualResourceState, ...], added: tuple[str, ...]) -> bool:
    """Reject a same-day fallback if any added contract had ledger activity before it joined."""
    today = snap.trading_day
    first_seen = {inst_id: _first_seen_time(states, inst_id) for inst_id in added}
    if any(stamp is None for stamp in first_seen.values()):
        return True
    added_set = frozenset(added)
    for order in snap.orders:
        inst = order.plan.instrument_id
        if inst in added_set and order.plan.decision_at < first_seen[inst]:
            return True
    for request in snap.manual_requests:
        if request.plan is not None and request.plan.instrument_id in added_set and request.plan.decision_at < first_seen[request.plan.instrument_id]:
            return True
    for row in snap.closing_quotes:
        if row.quote.instrument_id in added_set and row.trade_date == today and row.quote.source_at < first_seen[row.quote.instrument_id]:
            return True
    for lot in snap.positions:
        if lot.instrument_id in added_set and lot.holding_origin < today:
            return True
    return False


def _previous_day_witnesses(
    snap: _Snapshot,
    states: tuple[ManualResourceState, ...],
    previous_day: date,
    envelope_cal: TradingCalendar,
    account_cals: dict[str, TradingCalendar],
    markets: dict[str, Market],
) -> tuple[RolloverWitness, ...]:
    prev_closes = {
        row.account_ref: row
        for row in snap.closes
        if row.trade_date == previous_day and not row.invalidated and row.source_id == SOURCE_ID
    }
    if set(prev_closes) != set(snap.gateways):
        return ()
    mismatched_futures = []
    for ref in snap.gateways:
        close = prev_closes[ref]
        cal = account_cals.get(ref)
        if cal is None:
            return ()
        if (close.calendar_id, close.calendar_version) != (cal.calendar_id, cal.version):
            if markets.get(ref) is not Market.INDEX_FUTURE:
                return ()
            mismatched_futures.append(ref)
    if not mismatched_futures:
        return ()
    account_witnesses = []
    for ref in mismatched_futures:
        close = prev_closes[ref]
        candidates = [state for state in states if _state_time(state) <= close.captured_at]
        if not candidates:
            return ()
        old_state = candidates[-1]
        old_base = _base_for(snap, close.captured_at)
        bindings_by_id = {b.spec.instrument_id: b for b in old_state.bindings}
        bindings_by_id.update((b.spec.instrument_id, b) for b in snap.current_bindings)
        scope = roll.Scope(Environment.BROKER_SIMULATION, snap.ledger_id, (ref,), Market.INDEX_FUTURE)
        history = _build_history_cut(scope, previous_day, snap, bindings_by_id)
        if history is None:
            return ()
        old_cut = roll.CatalogueCut(scope, previous_day, old_base, old_state.bindings)
        now_cut = roll.CatalogueCut(scope, snap.trading_day, snap.base_calendar, snap.current_bindings)
        added = roll.rollover_additions(old_cut, now_cut, history, (close.calendar_id, close.calendar_version))
        if not added:
            return ()
        account_witnesses.append(
            RolloverWitness(snap.ledger_id, ref, close.calendar_id, close.calendar_version, previous_day, snap.trading_day, RolloverKind.PREVIOUS_DAY, added)
        )
    env_captured = max(prev_closes[ref].captured_at for ref in snap.gateways)
    env_candidates = [state for state in states if _state_time(state) <= env_captured]
    if not env_candidates:
        return ()
    old_env = env_candidates[-1]
    old_env_base = _base_for(snap, env_captured)
    try:
        for ref in snap.gateways:
            expected_cal = roll._projection(old_env_base, old_env.bindings, markets[ref])
            if roll._ids(expected_cal) != (prev_closes[ref].calendar_id, prev_closes[ref].calendar_version):
                return ()
        sealed_env = roll._ids(roll._projection(old_env_base, old_env.bindings, None))
    except DomainError:
        return ()
    env_bindings = {b.spec.instrument_id: b for b in old_env.bindings}
    env_bindings.update((b.spec.instrument_id, b) for b in snap.current_bindings)
    env_scope = roll.Scope(Environment.BROKER_SIMULATION, snap.ledger_id, snap.gateways, None)
    env_history = _build_history_cut(env_scope, previous_day, snap, env_bindings)
    if env_history is None:
        return ()
    old_env_cut = roll.CatalogueCut(env_scope, previous_day, old_env_base, old_env.bindings)
    now_env_cut = roll.CatalogueCut(env_scope, snap.trading_day, snap.base_calendar, snap.current_bindings)
    added_env = roll.rollover_additions(old_env_cut, now_env_cut, env_history, sealed_env)
    if not added_env or any(w.added_instrument_ids != added_env for w in account_witnesses):
        return ()
    if sealed_env == (envelope_cal.calendar_id, envelope_cal.version):
        return ()
    env_witness = RolloverWitness(
        snap.ledger_id, None, sealed_env[0], sealed_env[1], previous_day, snap.trading_day, RolloverKind.PREVIOUS_DAY, added_env
    )
    return (*account_witnesses, env_witness)


def _same_day_witness(
    snap: _Snapshot,
    states: tuple[ManualResourceState, ...],
    evidence,
    envelope_cal: TradingCalendar,
    prev_env_witness: RolloverWitness | None,
) -> tuple[RolloverWitness | None, bool]:
    """Return (same_day_witness, keep_prev_env_witness) for an already-committed today evidence."""
    sealed = (evidence.calendar_id, evidence.calendar_version)
    if sealed == (envelope_cal.calendar_id, envelope_cal.version):
        return None, True
    today = snap.trading_day
    today_matches = []
    prior_states = []
    for state in states:
        state_time = _state_time(state)
        state_day = state_time.astimezone(TAIPEI).date()
        if state_day < today:
            prior_states.append(state)
        elif state_day == today:
            try:
                if roll._ids(roll._projection(_base_for(snap, state_time), state.bindings, None)) == sealed:
                    today_matches.append(state)
            except DomainError:
                continue
    baseline_state = None
    if today_matches:
        baseline_state = today_matches[-1]
    elif prior_states:
        last_prior = prior_states[-1]
        today_other = [s for s in states if _state_time(s).astimezone(TAIPEI).date() == today and s.bindings != snap.current_bindings]
        try:
            if not today_other and roll._ids(roll._projection(_base_for(snap, _state_time(last_prior)), last_prior.bindings, None)) == sealed:
                baseline_state = last_prior
        except DomainError:
            baseline_state = None
    if baseline_state is not None:
        baseline_base = _base_for(snap, _state_time(baseline_state))
        bindings_by_id = {b.spec.instrument_id: b for b in baseline_state.bindings}
        bindings_by_id.update((b.spec.instrument_id, b) for b in snap.current_bindings)
        scope = roll.Scope(Environment.BROKER_SIMULATION, snap.ledger_id, snap.gateways, None)
        history = _build_history_cut(scope, today, snap, bindings_by_id)
        if history is not None:
            old_cut = roll.CatalogueCut(scope, today, baseline_base, baseline_state.bindings)
            now_cut = roll.CatalogueCut(scope, today, snap.base_calendar, snap.current_bindings)
            added = same_day_additions(old_cut, now_cut, history, sealed)
            if added:
                return RolloverWitness(snap.ledger_id, None, sealed[0], sealed[1], today, today, RolloverKind.SAME_DAY, added), True
    # same_day_additions refused. The overnight PREVIOUS_DAY envelope proof stands on its own when
    # this evidence is yesterday's close; activity on a month before it was listed still refuses.
    if (
        prev_env_witness is not None
        and (prev_env_witness.sealed_calendar_id, prev_env_witness.sealed_calendar_version) == sealed
        and prev_env_witness.sealed_day == evidence.previous_trade_date
        and not _traded_before_listing(snap, states, prev_env_witness.added_instrument_ids)
    ):
        reduced = judging_calendar(
            base_calendar=snap.base_calendar,
            catalog=snap.catalog,
            current_calendar=envelope_cal,
            sealed_calendar_id=sealed[0],
            sealed_calendar_version=sealed[1],
            sealed_day=prev_env_witness.sealed_day,
            target_day=today,
            ledger_id=snap.ledger_id,
            account_ref=None,
            market=None,
            allowed_kinds=frozenset((RolloverKind.PREVIOUS_DAY,)),
            witnesses=(prev_env_witness,),
        )
        if reduced is not None and reduced.day_session(today) == envelope_cal.day_session(today):
            return None, True
    return None, False


def compute_rollover_witnesses(snap: _Snapshot) -> tuple[RolloverWitness, ...]:
    """Pure off-lock computation of all valid witnesses for one captured snapshot."""
    states = _read_resource_journal(snap.journal_path)
    if not states:
        return ()
    markets = dict(snap.manual_markets)
    if set(markets) != set(snap.gateways):
        return ()
    supported = tuple(spec for spec in snap.catalog.instruments if spec.market is Market.STOCK or is_index_future_contract(spec))
    if not supported:
        return ()
    try:
        envelope_cal = automatic_day_calendar(snap.base_calendar, supported)
        account_cals = {}
        for ref in snap.gateways:
            market_specs = tuple(spec for spec in supported if spec.market is markets[ref])
            if not market_specs:
                return ()
            account_cals[ref] = automatic_day_calendar(snap.base_calendar, market_specs)
    except DomainError:
        return ()
    if snap.trading_day not in envelope_cal.days:
        return ()
    index = envelope_cal.index(snap.trading_day)
    previous_day = envelope_cal.days[index - 1] if index > 0 else None
    witnesses: list[RolloverWitness] = []
    prev_env_witness = None
    if previous_day is not None:
        prev_rows = _previous_day_witnesses(snap, states, previous_day, envelope_cal, account_cals, markets)
        witnesses.extend(prev_rows)
        prev_env_witness = next((row for row in prev_rows if row.account_ref is None), None)
    for evidence in (snap.evidence, snap.legacy_evidence):
        if evidence is None or evidence.trade_date != snap.trading_day:
            continue
        if (evidence.calendar_id, evidence.calendar_version) == (envelope_cal.calendar_id, envelope_cal.version):
            continue
        sd_witness, keep_prev = _same_day_witness(snap, states, evidence, envelope_cal, prev_env_witness)
        if not keep_prev and prev_env_witness is not None:
            witnesses = [row for row in witnesses if row is not prev_env_witness]
            prev_env_witness = None
        if sd_witness is not None and sd_witness not in witnesses:
            witnesses.append(sd_witness)
    return tuple(witnesses)


class RolloverCoordinator:
    """Single background worker per ManualRuntime; never holds engine/bundle locks while comparing."""

    def __init__(self, manual):
        self.manual = manual
        self._sync_lock = Lock()
        self._lock = Lock()
        self._done = Condition(self._lock)
        self._desired: _Snapshot | None = None
        self._active_key: tuple | None = None
        self._completed_key: tuple | None = None
        self._completed_base_key: tuple | None = None
        self._thread: Thread | None = None
        self._stopped = False
        self._retry: tuple | None = None

    def reset(self) -> None:
        with self._lock:
            self._retry = None
            self._desired = None
            self._completed_key = None
            self._completed_base_key = None

    def cancel(self) -> None:
        with self._lock:
            self._stopped = True
            self._desired = None
            thread = self._thread
            self._done.notify_all()
        if thread is not None and thread.is_alive():
            thread.join(2.0)

    def wait(self, timeout: float = 10.0) -> bool:
        """Bounded wait for any in-flight computation (for deterministic test coordination)."""
        with self._lock:
            return self._done.wait_for(lambda: self._thread is None or not self._thread.is_alive(), timeout=timeout)

    def _capture(self) -> tuple[_Snapshot | None, bool]:
        """Return (snapshot_needing_check, clear_engine_flags) under a short lock."""
        manual = self.manual
        bundle = manual.bundle
        # Every round passes here: only engine.lock. Stamp, adapter and catalogue are replaced under it too, and an ordinary
        # round must not add a wait on bundle.lock.
        engine = bundle.engine
        if bundle.closing or bundle.resources_closed or engine is None:
            return None, False
        with engine.lock:
            if engine.storage_failed or engine.state.engine_closed or engine.configuration.environment is not Environment.BROKER_SIMULATION:
                return None, False
            stamp, adapter = manual.stamp, manual.adapter
            if stamp is None or adapter is None:
                return None, True
            state = engine.state
            gateways = tuple(sorted(engine.gateways))
            if not gateways:
                return None, True
            markets = tuple(sorted((ref, engine.manual_markets[ref]) for ref in gateways if ref in engine.manual_markets))
            if len(markets) != len(gateways):
                return None, True
            bindings = tuple(adapter.bindings[spec.instrument_id] for spec in engine.catalog.instruments if spec.instrument_id in adapter.bindings)
            if len(bindings) != len(engine.catalog.instruments):
                return None, True
            ledger_id = engine_ledger_id(engine)
            if not ledger_id:
                return None, True
            base_calendar = engine.calendar
            catalog = engine.catalog
            day = state.trading_day
            closes = state.daily_account_closes
            evidence = state.automatic_daily_evidence
            legacy = state.daily_baseline_evidence
            orders = state.orders
            positions = state.positions
            requests = state.manual_requests
            quotes = state.daily_closing_quotes
            existing_witnesses = getattr(engine, 'rollover_witnesses', ())
            observed_bases = tuple(getattr(manual, '_observed_bases', ()))
        # Check outside locks whether any seal or baseline actually mismatches current calendars.
        supported = tuple(spec for spec in catalog.instruments if spec.market is Market.STOCK or is_index_future_contract(spec))
        if not supported:
            return None, True
        try:
            envelope_cal = automatic_day_calendar(base_calendar, supported)
        except DomainError:
            return None, True
        if day not in envelope_cal.days:
            return None, True
        market_map = dict(markets)
        index = envelope_cal.index(day)
        previous_day = envelope_cal.days[index - 1] if index > 0 else None
        needs_check = False
        prev_close_sig = ()
        if previous_day is not None:
            prev_rows = tuple(
                row for row in closes if row.trade_date == previous_day and not row.invalidated and row.source_id == SOURCE_ID
            )
            prev_close_sig = tuple(
                sorted((row.account_ref, row.trade_date, row.calendar_id, row.calendar_version, row.captured_at, row.as_of) for row in prev_rows)
            )
            fut_specs = tuple(spec for spec in supported if spec.market is Market.INDEX_FUTURE)
            fut_cal = automatic_day_calendar(base_calendar, fut_specs) if fut_specs else None
            for row in prev_rows:
                if market_map.get(row.account_ref) is Market.INDEX_FUTURE and fut_cal is not None:
                    if (row.calendar_id, row.calendar_version) != (fut_cal.calendar_id, fut_cal.version):
                        needs_check = True
                        break
        ev_sig = None
        if evidence is not None and evidence.trade_date == day:
            ev_sig = (evidence.trade_date, evidence.previous_trade_date, evidence.calendar_id, evidence.calendar_version)
            if (evidence.calendar_id, evidence.calendar_version) != (envelope_cal.calendar_id, envelope_cal.version):
                needs_check = True
        leg_sig = None
        if legacy is not None and legacy.trade_date == day:
            leg_sig = (legacy.trade_date, legacy.previous_trade_date, legacy.calendar_id, legacy.calendar_version)
            if (legacy.calendar_id, legacy.calendar_version) != (envelope_cal.calendar_id, envelope_cal.version):
                needs_check = True
        if not needs_check:
            return None, True
        stamp_key = (stamp[0], stamp[1], stamp[2], id(stamp[3]))
        base_key = (ledger_id, stamp_key, day, base_calendar, bindings, markets, prev_close_sig)
        input_key = (*base_key, ev_sig, leg_sig)
        # If only evidence was newly committed using the already-published PREVIOUS_DAY witness,
        # keep the published witnesses without flickering pending state.
        if existing_witnesses and evidence is not None and evidence.trade_date == day:
            judged = judging_calendar(
                base_calendar=base_calendar,
                catalog=catalog,
                current_calendar=envelope_cal,
                sealed_calendar_id=evidence.calendar_id,
                sealed_calendar_version=evidence.calendar_version,
                sealed_day=evidence.previous_trade_date,
                target_day=day,
                ledger_id=ledger_id,
                account_ref=None,
                market=None,
                allowed_kinds=frozenset((RolloverKind.PREVIOUS_DAY, RolloverKind.SAME_DAY)),
                witnesses=existing_witnesses,
            )
            if judged is not None:
                with self._lock:
                    if self._completed_base_key == base_key:
                        self._completed_key = input_key
                        return None, False
        journal_path = bundle.launch.root / 'manual-resources-v2.sqlite'
        snap = _Snapshot(
            engine,
            stamp,
            ledger_id,
            day,
            base_calendar,
            catalog,
            bindings,
            gateways,
            markets,
            closes,
            evidence,
            legacy,
            orders,
            positions,
            requests,
            quotes,
            journal_path,
            input_key,
            base_key,
            observed_bases,
        )
        return snap, False

    def _clear_engine(self) -> None:
        bundle = self.manual.bundle
        current = bundle.engine
        if current is None or not (getattr(current, 'rollover_witnesses', ()) or getattr(current, 'rollover_pending', False)):
            return
        with bundle.lock:
            engine = bundle.engine
            if engine is None or bundle.closing or bundle.resources_closed:
                return
            with engine.lock:
                if getattr(engine, 'rollover_witnesses', ()) or getattr(engine, 'rollover_pending', False):
                    engine.rollover_witnesses = ()
                    engine.rollover_pending = False

    def _mark_pending(self, snap: _Snapshot) -> bool:
        bundle = self.manual.bundle
        with bundle.lock:
            engine = bundle.engine
            if bundle.closing or bundle.resources_closed or engine is not snap.engine:
                return False
            with engine.lock:
                if not self._matches_locked(snap):
                    return False
                engine.rollover_witnesses = ()
                engine.rollover_pending = True
                return True

    def _matches_locked(self, snap: _Snapshot) -> bool:
        manual = self.manual
        engine = snap.engine
        if manual.bundle.closing or manual.bundle.resources_closed or manual.bundle.engine is not engine:
            return False
        if engine.storage_failed or engine.state.engine_closed:
            return False
        if manual.stamp != snap.stamp or manual.adapter is None:
            return False
        if engine.catalog != snap.catalog or engine.calendar != snap.base_calendar or engine_ledger_id(engine) != snap.ledger_id:
            return False
        if engine.state.trading_day != snap.trading_day:
            return False
        if engine.state.daily_account_closes != snap.closes or engine.state.automatic_daily_evidence != snap.evidence or engine.state.daily_baseline_evidence != snap.legacy_evidence:
            return False
        if (
            engine.state.orders != snap.orders
            or engine.state.positions != snap.positions
            or engine.state.manual_requests != snap.manual_requests
            or engine.state.daily_closing_quotes != snap.closing_quotes
        ):
            return False
        current = tuple(manual.adapter.bindings.get(spec.instrument_id) for spec in engine.catalog.instruments)
        return current == snap.current_bindings

    def sync(self) -> None:
        """Schedule off-lock comparison only when catalogue, seal or day changed."""
        with self._sync_lock:
            snap, should_clear = self._capture()
            if snap is None:
                if should_clear:
                    with self._lock:
                        self._desired = None
                        self._completed_key = None
                        self._completed_base_key = None
                    self._clear_engine()
                return
            with self._lock:
                if self._stopped:
                    return
                if self._completed_key == snap.input_key or self._active_key == snap.input_key:
                    return
                if self._retry is not None and self._retry[0] == snap.input_key and self.manual.owner.clock.now() < self._retry[1]:
                    return
                if self._desired is not None and self._desired.input_key == snap.input_key:
                    return
            if not self._mark_pending(snap):
                return
            with self._lock:
                if self._stopped:
                    return
                self._desired = snap
                if self._thread is None or not self._thread.is_alive():
                    thread = Thread(target=self._run, name='markauto-rollover-check', daemon=True)
                    self._thread = thread
                    thread.start()

    def _run(self) -> None:
        try:
            while True:
                with self._lock:
                    if self._stopped or self._desired is None:
                        self._active_key = None
                        self._thread = None
                        self._done.notify_all()
                        return
                    snap = self._desired
                    self._desired = None
                    self._active_key = snap.input_key
                failed = False
                try:
                    witnesses = compute_rollover_witnesses(snap)
                except Exception:
                    logger.warning('Rollover comparison failed; it will be tried again', exc_info=True)
                    witnesses, failed = (), True
                published = self._publish(snap, witnesses)
                with self._lock:
                    if published and failed:  # refused for now, as without a witness; never cached as an answer
                        self._retry = (snap.input_key, self.manual.owner.clock.now() + _RETRY_AFTER)
                    elif published:
                        self._completed_key = snap.input_key
                        self._completed_base_key = snap.base_key
                    self._active_key = None
                    if self._stopped or self._desired is None:
                        self._thread = None
                        self._done.notify_all()
                        return
        finally:
            with self._lock:
                self._active_key = None
                if self._thread is current_thread():
                    self._thread = None
                self._done.notify_all()

    def _publish(self, snap: _Snapshot, witnesses: tuple[RolloverWitness, ...]) -> bool:
        bundle = self.manual.bundle
        with bundle.lock:
            engine = bundle.engine
            if bundle.closing or bundle.resources_closed or engine is not snap.engine:
                return False
            with engine.lock:
                if not self._matches_locked(snap):
                    return False
                engine.rollover_witnesses = witnesses
                engine.rollover_pending = False
                return True
