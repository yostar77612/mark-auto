"""Look at the running program for the notices (M12-B): read, never write, never wait for a trading lock.

The state of the engine is one immutable value and everything else asked here is one attribute, so no lock is needed: a
trading round, however long it takes, neither waits for this nor is waited for. The conditions are the ones the engine itself
goes by. Where it keeps no answer the snapshot says so.

One part that cannot be read leaves the others readable, and the notices say that something is not being watched.
"""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
import logging

from quantlab.trading.application.manual_book import MANUAL_PREFIX
from quantlab.trading.application.notice_center import Close, Fill, NoticeCenter, ShadowDay, shadow_day
from quantlab.trading.application.notice_contracts import ClosingPoint
from quantlab.trading.application.performance import liquidation_value
from quantlab.trading.application.shadow_contracts import SHADOW_STRATEGIES, ShadowQuery
from quantlab.trading.application.shadow_record import compose_view
from quantlab.trading.application.state import ACTIVE
from quantlab.trading.domain.auto_cycle import force_exit_window, position_overdue
from quantlab.trading.domain.automatic_calendar import calendar_for_instrument
from quantlab.trading.domain.models import Environment, OrderStatus, Side
from quantlab.trading.domain.notices import DOWN, NO, UNKNOWN, UP, YES, Snapshot, Strategy
from quantlab.trading.domain.research_strategies import TAIPEI
from quantlab.trading.domain.shadow_events import session_end, session_open, strategy_version

logger = logging.getLogger(__name__)

# What stops automatic trading in the course of an ordinary day: a restart, the owner's stop, the reconciliation before he
# resumes, the forced exit at the end of the day.
ROUTINE = frozenset(('program_restarted', 'reconciled_waiting_resume', 'automatic_paused', 'intraday_force_exit', 'daily_waiting_session'))
OBSERVED_SECONDS = 30  # as every check of an account observation in this program
QUOTE_SECONDS = 30  # as the protective stop asks for
BOOT_SECONDS = 300.0  # a program started with a position in its book and never connected is not merely starting
_SHADOW_EVERY = 10.0
_CLOSES_EVERY = 30.0
_DAYS_EVERY = 30.0
_DATES_EVERY = 60.0
_IN_DOUBT = frozenset((OrderStatus.UNKNOWN, OrderStatus.SUBMITTING))
_ZERO = Decimal('0')


@dataclass(frozen=True)
class _Worth:
    """The local simulation's own books of the day it is in; that day ends when the owner advances it."""

    day: date
    points: dict[str, ClosingPoint]


class NoticeReader:
    def __init__(self, bundle) -> None:
        self.bundle = bundle
        self._started: datetime | None = None  # the first look
        self._now: datetime | None = None
        self._broker_ready = self._market_ready = False
        self._observed: dict[str, datetime] = {}
        self._counts: dict[str, int] = {}
        self._due: dict[str, datetime] = {}  # when each was last asked
        self._settlements: frozenset[date] | None = None
        self._shadow_fills: tuple[Fill, ...] = ()
        self._local: _Worth | None = None
        self._unread = False
        self._logged: set[tuple[str, str]] = set()

    # ---- One look.

    def look(self, center: NoticeCenter) -> None:
        bundle = self.bundle
        if bundle.closing:
            return
        engine = bundle.engine
        state = engine.state if engine is not None else None
        self._now = now = bundle.market_terminal.now()
        self._started = self._started or now
        if self._is_due('dates', _DATES_EVERY):
            self._settlements = self._part('settlement days', lambda: frozenset(bundle.research_strategies.settlement_days()), self._settlements)
        facts = self._snapshot(center, engine, state, now)
        fills = self._part('fills', lambda: self._simulated_fills(state, now), ()) + self._shadow(now)
        closes, revoked = (), ()
        if state is not None and self._is_due('closes', _CLOSES_EVERY) or state is not None and state.environment is Environment.LOCAL:
            closes = self._part('closes', lambda: self._closes(engine, state), ())
            revoked = self._part('revoked closes', lambda: self._revoked(state), ())
        center.turn(facts, fills, closes, revoked)
        if self._is_due('days', _DAYS_EVERY):
            for day, late in center.due_days(now):
                rows = self._part('shadow day', lambda day=day, late=late: self._day(day, late), None)
                if rows is not None:
                    simulated = self._part('closes', lambda: self._broker_closes(engine, state), ()) if state is not None else ()
                    center.add_day(day, rows, now, late=late, simulated=simulated, deployed=self._deployed(state))

    def _is_due(self, name: str, seconds: float) -> bool:
        last = self._due.get(name)
        if last is not None and timedelta(0) <= self._now - last < timedelta(seconds=seconds):
            return False
        self._due[name] = self._now
        return True

    def _part(self, name: str, read: Callable, missing):
        try:
            return read()
        except Exception as error:  # one part of the program that does not answer must not hide what the others say
            self._unread = True
            if (name, type(error).__name__) not in self._logged:
                self._logged.add((name, type(error).__name__))
                logger.error('notices cannot read the %s (%s)', name, type(error).__name__)
            return missing

    def _snapshot(self, center: NoticeCenter, engine, state, now: datetime) -> Snapshot:
        bundle = self.bundle
        position = self._part('position', lambda: self._position(state), UNKNOWN)
        lock = self._part('engine', lambda: self._lock(engine, state), None)
        broker, broker_code = self._part('broker', lambda: self._broker(state, center.position), ('', ''))
        market = self._part('market', self._market, '')
        automatic, automatic_code = self._part('automatic trading', lambda: self._automatic(state, lock), ('', ''))
        shadow, shadow_code = self._part('shadow record', self._shadow_state, ('', ''))
        values = dict(
            in_session=self._part('session', lambda: self._in_session(now, center.trading_days), None),
            position=position,
            lock=lock,
            exits=self._part('exits', lambda: self._exits(engine, state), None) if state is not None else None,
            unknown_orders=self._part('orders', lambda: self._unknown_orders(state), None) if state is not None else None,
            broker=broker,
            broker_code=broker_code,
            reconciliation=self._part('reconciliation', lambda: self._reconciliation(engine, state), ''),
            market=market,
            automatic=automatic,
            automatic_code=automatic_code,
            strategies=self._part('strategies', lambda: self._strategies(state), None) if state is not None else None,
            shadow=shadow,
            shadow_code=shadow_code,
            backup={True: DOWN, False: UP}.get(bundle.loop_faults.failing.get('BACKUP'), ''),
            market_connected=bool(self._part('market', lambda: bundle.market_terminal.session.connected, False)),
            settlements=self._settlements,
        )
        return Snapshot(now, faulted=self._faulted(), **values)  # last: it also tells what could not be read

    def _in_session(self, now: datetime, trading_days: tuple[date, ...]) -> bool | None:
        day = now.astimezone(TAIPEI).date()
        if self._settlements is None or not trading_days[0] <= day <= trading_days[-1]:
            return None
        return day in trading_days and session_open(day) <= now < session_end(day, day in self._settlements)

    def _faulted(self) -> tuple[str, ...]:
        faults = self.bundle.loop_faults
        stages = []
        for stage, count in faults.counts.items():
            if stage == 'BACKUP':
                continue  # a failed copy has its own notice
            if count != self._counts.get(stage, 0) or count and faults.failing.get(stage) and stage != 'REQUEST':
                stages.append(stage)
            self._counts[stage] = count
        stages += [stage for stage, thread in faults.threads if not thread.is_alive()]
        if self._unread:  # also since the last look: some parts are read after this
            stages.append('NOTICES')
        self._unread = False
        return tuple(dict.fromkeys(stages))

    # ---- The engine.

    @staticmethod
    def _position(state) -> str:
        if state is None:
            return UNKNOWN
        if any(lot.quantity for lot in state.positions):
            return YES
        return UNKNOWN if state.reconciliation or any(order.status in _IN_DOUBT for order in state.orders) else NO

    def _lock(self, engine, state) -> str | None:
        bundle, faults = self.bundle, self.bundle.loop_faults
        dead = any(stage == 'TRADING' and not thread.is_alive() for stage, thread in faults.threads)
        failed = engine.storage_failed if engine is not None else getattr(bundle.facade, 'storage_failed', False)
        if not (failed or bundle.control_failed or dead):
            return '' if state is not None else None
        if faults.stalled or state is not None and 'ownership_conflict' in state.issues:
            return 'STALLED'
        return 'LEDGER' if bundle.control_failed or state is not None and 'journal_failed' in state.issues else 'FAULT'

    @staticmethod
    def _unknown_orders(state) -> tuple[str, ...]:
        orders = [order.plan.instrument_id for order in state.orders if order.status is OrderStatus.UNKNOWN and not order.plan.reduce_only]
        entries = [row.instrument_id for row in state.automatic.daily.intents if row.phase == 'UNKNOWN' and row.action == 'ENTRY']
        return tuple(dict.fromkeys((*orders, *entries)))

    def _exits(self, engine, state) -> tuple[tuple[str, str], ...]:
        """The exits that are due and were not sent, whose result is unknown, or that did not close the position."""
        now, found = engine.clock.now(), []
        found += [(order.plan.instrument_id, 'EXIT_UNKNOWN') for order in state.orders if order.plan.reduce_only and order.status is OrderStatus.UNKNOWN]
        attempts = {row.lot_id: row for row in state.automatic.forced_attempts}
        intents = {row.lot_id: row for row in state.automatic.daily.intents if row.action == 'EXIT'}  # the last one of each lot
        for lot in state.positions:
            if not lot.quantity or lot.origin != 'MANAGED' or lot.strategy_id.startswith(MANUAL_PREFIX):
                continue
            attempt, intent, instrument = attempts.get(lot.lot_id), intents.get(lot.lot_id), lot.instrument_id
            if attempt is not None and attempt.status in _IN_DOUBT or intent is not None and intent.phase in ('UNKNOWN', 'CLAIMED'):
                found.append((instrument, 'EXIT_UNKNOWN'))
                continue
            working = any(order.plan.exit_lot_id == lot.lot_id and order.status in ACTIVE for order in state.orders)
            window = self._window(engine, state, lot)
            if working:
                if window is not None and position_overdue(window, now, lot.quantity):
                    found.append((instrument, 'EXIT_OVERDUE'))
                continue
            missed = intent is not None and (
                intent.phase in ('EXPIRED', 'INVALIDATED', 'KNOWN_NO_ORDER') or intent.phase == 'READY' and now >= intent.not_before
            )
            if missed or window is not None and now >= window.due_at or self._stop_reached(engine, state, lot, now):
                found.append((instrument, 'EXIT_UNSENT'))
        return tuple(dict.fromkeys(found))

    @staticmethod
    def _window(engine, state, lot):
        typed = any((row.strategy_id, row.version) == (lot.strategy_id, lot.strategy_version) and row.parameters is not None for row in state.strategies)
        if not typed or state.environment is not Environment.BROKER_SIMULATION:
            return None
        spec = engine.catalog.resolve(lot.instrument_id)
        return force_exit_window(lot.policy.kind, spec.market, calendar_for_instrument(engine.calendar, spec).day_session(lot.holding_origin))

    @staticmethod
    def _stop_reached(engine, state, lot, now: datetime) -> bool:
        quote = engine.quotes.get(lot.instrument_id)
        entry = next((order for order in state.orders if order.order_id == lot.lot_id), None)
        if quote is None or entry is None or not 0 <= (now - quote.source_at).total_seconds() <= QUOTE_SECONDS:
            return False
        stop = dict(state.protection_stops).get(lot.lot_id, entry.plan.stop_price)
        return quote.last <= stop if lot.direction is Side.BUY else quote.last >= stop

    @staticmethod
    def _automatic(state, lock: str | None) -> tuple[str, str]:
        if state is None or lock or not any(row.parameters is not None for row in state.strategies):
            return '', ''  # after a fault the lock has its own notice
        if not state.automatic.auto_paused:
            return 'RUNNING', ''
        reasons = [code for code in state.automatic.reasons if code not in ROUTINE]
        return ('HALTED', reasons[0]) if reasons else ('PAUSED', '')

    @staticmethod
    def _strategies(state) -> tuple[Strategy, ...]:
        return tuple(
            Strategy(row.strategy_id, row.version, row.form.name, row.state, row.state == 'RULE_VALID' and row.evidence == 'SOURCE_PROFILE_CHANGED')
            for row in state.strategies
        )

    @staticmethod
    def _deployed(state) -> bool:
        return state is not None and any(row.parameters is not None and row.state == 'ACTIVE' for row in state.strategies)

    # ---- The connections.

    def _broker(self, state, remembered: str) -> tuple[str, str]:
        owner = self.bundle.sinopac_connection
        if owner is None:
            return '', ''
        view, session, shared = owner._view, owner.session, owner.shared  # snapshot() would take the owner's lock and may write settings
        if view.phase == 'CONNECTED' and session is not None and session.connected and not (shared is not None and shared.callback_errors):
            self._broker_ready = True
            return UP, ''
        if self._broker_ready:
            return DOWN, view.error_code
        waited = state is None and remembered == YES and (self._now - self._started).total_seconds() >= BOOT_SECONDS
        return (DOWN, view.error_code) if waited else ('', '')

    def _reconciliation(self, engine, state) -> str:
        if state is None or state.environment is not Environment.BROKER_SIMULATION or self.bundle.manual_runtime is None:
            return ''
        for reference, row in tuple(getattr(engine, 'manual_observations', {}).items()):
            self._observed[reference] = row.as_of
        accounts = {lot.account_ref for lot in state.positions if lot.quantity} or set(engine.gateways)
        if not accounts or not accounts <= self._observed.keys():
            return ''  # not reconciled once since the start
        oldest = min(self._observed[reference] for reference in accounts)
        return UP if (engine.clock.now() - oldest).total_seconds() <= OBSERVED_SECONDS else DOWN

    def _market(self) -> str:
        market = self.bundle.market_terminal
        if not market.session.connected:
            return DOWN if self._market_ready else ''
        self._market_ready = True
        return {'STOPPED': DOWN, 'LIVE': UP, 'DELAYED': UP}.get(market.index_freshness(), '')

    # ---- The shadow record.

    def _shadow_state(self) -> tuple[str, str]:
        shadow = self.bundle.shadow
        if shadow is None:
            return '', ''
        if not shadow.alive:
            return DOWN, 'shadow_failed'
        state, code = shadow.recorder.status('DS18')
        return (DOWN, code) if state == 'STOPPED' else (UP, '')

    def _shadow(self, now: datetime) -> tuple[Fill, ...]:
        if self.bundle.shadow is not None and self._is_due('shadow', _SHADOW_EVERY):
            self._shadow_fills = self._part('shadow record', lambda: self._decisions(now.astimezone(TAIPEI).date()), self._shadow_fills)
        return self._shadow_fills

    def _decisions(self, day: date) -> tuple[Fill, ...]:
        store = self.bundle.shadow.recorder.store
        rows = [row for strategy_id in SHADOW_STRATEGIES for row in store.decisions(strategy_id, strategy_version(strategy_id), day)]
        return tuple(
            Fill(
                f'shadow:{row.strategy_id}:{row.version}:{day}:{row.decision_minute}:{row.event.action}:{row.event.leg}',
                'SHADOW_ENTRY' if row.event.action == 'ENTER' else 'SHADOW_EXIT',
                row.strategy_id,
                row.received_at,
            )
            for row in rows
        )

    def _day(self, day: date, late: bool) -> tuple[ShadowDay, ...] | None:
        """None while the day has to wait for its stored minutes."""
        shadow = self.bundle.shadow
        if shadow is None:
            return tuple(ShadowDay(strategy_id, False) for strategy_id in SHADOW_STRATEGIES) if late else None
        store = shadow.recorder.store
        judged = {strategy_id: store.days(strategy_id, strategy_version(strategy_id)).get(day) for strategy_id in SHADOW_STRATEGIES}
        if not late and None in judged.values():
            return None
        minutes = store.history_minutes(day)
        last = minutes[max(minutes)][3] if minutes else None
        return tuple(
            shadow_day(compose_view(store, ShadowQuery(strategy_id, all_rows=True), '', '', None), status, last, day) for strategy_id, status in judged.items()
        )

    # ---- Simulated orders.

    @staticmethod
    def _simulated_fills(state, now: datetime) -> tuple[Fill, ...]:
        if state is None or state.environment is Environment.LIVE:
            return ()
        today = now.astimezone(TAIPEI).date()
        names = {(row.strategy_id, row.version): row.form.name for row in state.strategies}
        return tuple(
            Fill(
                'fill:' + order.order_id,
                'SIMULATED_EXIT' if order.plan.reduce_only else 'SIMULATED_ENTRY',
                ' '.join(part for part in (names.get((order.plan.strategy_id, order.plan.strategy_version), ''), order.plan.instrument_id) if part),
            )
            for order in state.orders
            if order.filled and order.plan.decision_at.astimezone(TAIPEI).date() == today
        )

    def _closes(self, engine, state) -> tuple[Close, ...]:
        if state.environment is Environment.LOCAL:
            return self._local_closes(engine, state)
        return self._broker_closes(engine, state)

    @staticmethod
    def _point(engine, state, record, source: str, quote_of: Callable) -> ClosingPoint | None:
        """The books of one version, valued as the engine values them; None without a price for an open position."""
        key = record.strategy_id, record.version
        lots = [lot for lot in state.positions if (lot.strategy_id, lot.strategy_version) == key]
        orders = [order for order in state.orders if (order.plan.strategy_id, order.plan.strategy_version) == key]
        track = next((row for row in state.performance_tracks if (row.strategy_id, row.version) == key), None)
        realized = sum((lot.realized_pnl for lot in lots), _ZERO) - sum((order.costs for order in orders if not order.plan.reduce_only), _ZERO)
        unrealized = _ZERO
        for lot in lots:
            if lot.quantity:
                quote = quote_of(lot)
                if quote is None:
                    return None
                spec = engine.catalog.resolve(lot.instrument_id)
                unrealized += liquidation_value(spec, lot, quote, engine.fees, mxf_fee_per_contract=engine.mxf_fee_per_contract)
        equity = realized + unrealized + (track.cashflow_adjustment if track is not None else _ZERO)
        realized += track.realized_adjustment if track is not None else _ZERO
        costs = sum((order.costs for order in orders), _ZERO)
        return ClosingPoint(state.trading_day, source, record.strategy_id, str(record.version), realized, equity - realized, costs, equity)

    def _broker_closes(self, engine, state) -> tuple[Close, ...]:
        """Only of a day whose close the engine has sealed for the account: every order was settled and the broker had been asked
        after the close. An open position needs the closing quote sealed with it."""
        result = []
        day = state.trading_day
        for close in state.daily_account_closes:
            if close.trade_date != day or close.invalidated:
                continue
            marks = {row.quote.instrument_id: row.quote for row in state.daily_closing_quotes if (row.account_ref, row.trade_date) == (close.account_ref, day)}
            for record in state.strategies:
                if record.parameters is None or record.form.account_ref != close.account_ref or record.state in ('DRAFT', 'RULE_VALID', 'RESEARCHED'):
                    continue
                key = record.strategy_id, record.version
                if any((order.plan.strategy_id, order.plan.strategy_version) == key and order.plan.decision_at > close.as_of for order in state.orders):
                    continue  # traded again since: these are no longer the books of that close
                point = self._point(engine, state, record, 'BROKER_SIMULATION', lambda lot, marks=marks: marks.get(lot.instrument_id))
                if point is not None:
                    track = next((row for row in state.performance_tracks if (row.strategy_id, row.version) == key), None)
                    began = track is not None and track.history_complete and track.first_at.astimezone(TAIPEI).date() == day
                    result.append(Close(point, record.parameters.research_model or '', began))
        return tuple(result)

    @staticmethod
    def _revoked(state) -> tuple[tuple[str, str, str, str], ...]:
        """The engine found that a sealed close no longer agrees with its ledger."""
        return tuple(
            (close.trade_date.isoformat(), 'BROKER_SIMULATION', record.strategy_id, str(record.version))
            for close in (*state.daily_account_closes, *state.daily_close_archives)
            if close.invalidated
            for record in state.strategies
            if record.form.account_ref == close.account_ref
        )

    def _local_closes(self, engine, state) -> tuple[Close, ...]:
        """The local simulation has no closing time: a day ends when the owner advances it, and the engine then writes down what
        each version was worth. The point is what was last seen of that day, when it is worth exactly that."""
        former, points = self._local, {}
        for record in state.strategies:
            if record.state not in ('DRAFT', 'DELETED'):
                point = self._point(engine, state, record, 'LOCAL', lambda lot: engine.quotes.get(lot.instrument_id))
                if point is not None:
                    points[f'{record.strategy_id}:{record.version}'] = point
        self._local = _Worth(state.trading_day, points)
        if former is None or former.day == state.trading_day or engine.calendar.advance(former.day, 1) != state.trading_day:
            return ()
        baselines = {f'{row.strategy_id}:{row.version}': row.daily_baseline for row in state.performance_tracks if row.trade_date == state.trading_day}
        return tuple(Close(point) for key, point in former.points.items() if baselines.get(key) == point.equity)
