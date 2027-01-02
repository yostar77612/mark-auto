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

from quantlab.trading.application.ledger_correction_notice import observed_reductions
from quantlab.trading.application.execution import is_program_exit
from quantlab.trading.application.notice_contracts import read_reduction, scope_tag
from quantlab.trading.application.manual_book import MANUAL_PREFIX, lot_sellable_day
from quantlab.trading.application.notice_center import Close, Fill, NoticeCenter, ShadowDay, shadow_day
from quantlab.trading.application.notice_contracts import ClosingPoint
from quantlab.trading.application.performance import liquidation_value
from quantlab.trading.application.shadow_contracts import SHADOW_STRATEGIES, ShadowQuery
from quantlab.trading.application.shadow_record import compose_view
from quantlab.trading.domain.auto_cycle import QUOTE_VALID_FOR, quote_usable
from quantlab.trading.domain.automatic_calendar import calendar_for_instrument
from quantlab.trading.domain.models import Environment, OrderStatus, Side
from quantlab.trading.domain.notices import DOWN, LATE_REPORT, LIMIT_LOCKED, NO, QUOTES, UNKNOWN, UP, YES, Snapshot, Strategy
from quantlab.trading.domain.research_strategies import TAIPEI
from quantlab.trading.domain.shadow_events import session_end, session_open, strategy_version
from . import notice_exits

logger = logging.getLogger(__name__)

# What stops automatic trading in the course of an ordinary day: a restart, the owner's stop, the reconciliation before he
# resumes, the forced exit at the end of the day.
ROUTINE = frozenset(('program_restarted', 'reconciled_waiting_resume', 'automatic_paused', 'intraday_force_exit', 'daily_waiting_session'))
OBSERVED_SECONDS = 30  # as every check of an account observation in this program
BOOT_SECONDS = 300.0  # a program that has a position and has not connected or reconciled by then is not merely starting
_SHADOW_EVERY = 10.0
_CLOSES_EVERY = 30.0
_DAYS_EVERY = 30.0
_DATES_EVERY = 60.0
_IN_DOUBT = frozenset((OrderStatus.UNKNOWN, OrderStatus.SUBMITTING))
_OPEN = _IN_DOUBT | {OrderStatus.ACCEPTED, OrderStatus.PARTIALLY_FILLED, OrderStatus.CANCEL_PENDING}
_OPENING = timedelta(minutes=5)  # a contract may well wait so long for its first trade
_UNFILLED = frozenset((notice_exits.UNFILLED, notice_exits.PARTLY, notice_exits.LEFT_OPEN))  # as far as the broker has told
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
        self._last_pause = None
        self._now: datetime | None = None
        self._broker_ready = self._market_ready = False
        self._market_lost = False  # its connection, since the indices were last judged
        self._observed: dict[str, datetime] = {}
        self._broker_since: datetime | None = None  # the connection there is now
        self._broker_stamp: object = None
        self._unreconciled: datetime | None = None  # since when a connected broker has not answered once
        self._watch = notice_exits.ExitWatch(bundle.kline_store, lambda: self._settlements or frozenset())
        self._books: dict[tuple[str, str], tuple[int, int, datetime]] = {}  # (account, instrument) -> what the ledger holds, held before, and since when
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
        pause = getattr(engine, 'recovered_pause', None)
        if pause and pause != self._last_pause:
            subject = ' – '.join(at.astimezone(TAIPEI).strftime('%Y-%m-%d %H:%M:%S') for at in pause)
            fills += (Fill(f'recovered:{pause[1].isoformat()}', 'ENGINE_RECOVERED', subject),)
        closes, revoked = (), ()
        if state is not None and self._is_due('closes', _CLOSES_EVERY) or state is not None and state.environment is Environment.LOCAL:
            closes = self._part('closes', lambda: self._closes(engine, state), ())
            revoked = self._part('revoked closes', lambda: self._revoked(state), ())
        center.turn(facts, fills, closes, revoked)
        self._last_pause = pause
        if self._is_due('days', _DAYS_EVERY):
            for day, late in center.due_days(now):
                rows = self._part('shadow day', lambda day=day, late=late: self._day(day, late), None)
                if rows is not None:
                    center.add_day(day, rows, now, late=late, deployed=self._deployed(state))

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
        bundle, remembered = self.bundle, center.position
        lock = self._part('engine', lambda: self._lock(engine, state), None)
        broker, broker_code = self._part('broker', lambda: self._broker(state, remembered), ('', ''))
        automatic, automatic_code = self._part('automatic trading', lambda: self._automatic(state, lock), ('', ''))
        shadow, shadow_code = self._part('shadow record', self._shadow_state, ('', ''))
        reconciliation = self._part('reconciliation', lambda: self._reconciliation(engine, state, broker), '')
        book = {}
        if state is not None:
            exits, sending, known = self._part('exits', lambda: self._exits(engine, state, reconciliation == UP), (None, (), True))
            entries, on_the_way = self._part('orders', lambda: self._entries(state), (None, ()))
            book = dict(
                ledger_percent=self._part('ledger usage', lambda: int(engine.ledger_usage * 100), None),
                exits=exits,
                exits_known=known,
                unknown_orders=entries,
                sending=(*sending, *on_the_way),
                mismatched=self._part('positions of the broker', lambda: self._mismatched(engine, state), None) if broker == UP else None,
                unrecognized=self._part('positions of the broker', self._unrecognized, None) if broker == UP else None,
                ended=self._part('sessions', lambda: self._ended(engine, state), ()),
                **(self._part('quotes', lambda: self._quotes(engine, state), {}) if reconciliation == UP else {}),
                subscription_failures=self._part('subscriptions of held contracts', lambda: self._subscription_failures(state), frozenset()),
                strategies=self._part('strategies', lambda: self._strategies(state), None),
                resumed_at=state.automatic.resumed_at,
            )
        values = dict(
            in_session=self._part('session', lambda: self._in_session(now, center.trading_days), None),
            # Before the ledger is open the book is as the last run left it, or not known at all.
            position=self._part('position', lambda: self._position(state), UNKNOWN) if state is not None else NO if remembered == NO else UNKNOWN,
            book=state is not None or remembered is not None,
            lock=lock,
            broker=broker,
            broker_code=broker_code,
            reconciliation=reconciliation,
            market=self._part('market', self._market, ''),
            automatic=automatic,
            automatic_code=automatic_code,
            shadow=shadow,
            shadow_code=shadow_code,
            backup={True: DOWN, False: UP}.get(bundle.loop_faults.failing.get('BACKUP'), ''),
            market_connected=bool(self._part('market', lambda: bundle.market_terminal.session.connected, False)),
            settlements=self._settlements,
        )
        return Snapshot(now, faulted=self._faulted(), **book, **values)  # last: it also tells what could not be read

    def _in_session(self, now: datetime, trading_days: tuple[date, ...]) -> bool | None:
        day = now.astimezone(TAIPEI).date()
        if self._settlements is None or not trading_days[0] <= day <= trading_days[-1]:
            return None
        return day in trading_days and session_open(day) <= now < session_end(day, day in self._settlements)

    def _faulted(self) -> tuple[str, ...]:
        faults = self.bundle.loop_faults
        stages = ['TRADING'] if faults.trading_interrupted() else []
        for stage, count in faults.counts.items():
            if stage == 'BACKUP':
                continue  # a failed copy has its own notice
            if count != self._counts.get(stage, 0) or count and faults.failing.get(stage) and stage != 'REQUEST':
                # A short retry interrupts recovery but cannot start a notice.
                if stage not in stages:
                    stages.append('TRADING_RETRY' if stage == 'TRADING' else stage)
            self._counts[stage] = count
        stages += [stage for stage, thread in faults.threads if not thread.is_alive()]
        if self._unread:  # also since the last look: some parts are read after this
            stages.append('NOTICES')
        self._unread = False
        return tuple(dict.fromkeys(stages))

    # ---- The engine.

    @staticmethod
    def _position(state) -> str:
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
    def _entries(state) -> tuple[tuple[str, ...], tuple[tuple[str, str], ...]]:
        """Entries and non-program orders use the general order warning."""
        orders = [(order.plan.instrument_id, order.status) for order in state.orders if not is_program_exit(state, order)]
        intents = [(row.instrument_id, row.phase) for row in state.automatic.daily.intents if row.action == 'ENTRY']
        unknown = [key for key, status in orders if status is OrderStatus.UNKNOWN] + [key for key, phase in intents if phase == 'UNKNOWN']
        sending = [key for key, status in orders if status is OrderStatus.SUBMITTING] + [key for key, phase in intents if phase == 'CLAIMED']
        return tuple(dict.fromkeys(unknown)), tuple((key, 'ORDER_UNKNOWN') for key in dict.fromkeys(sending))

    def _exits(self, engine, state, answering: bool = True) -> tuple[tuple[tuple[str, str], ...], tuple[tuple[str, str], ...], bool]:
        """(instrument, code) of every exit that is due and in doubt, those on their way, and whether all positions could be judged.

        ``answering``: the broker tells its orders. What it does not tell may have been filled meanwhile."""
        exits = [order for order in state.orders if is_program_exit(state, order)]
        observations = self._observed_rows(self.bundle.manual_runtime) or ()
        found = [(order.plan.instrument_id, notice_exits.IN_DOUBT) for order in exits if order.status is OrderStatus.UNKNOWN]
        sending = [(order.plan.instrument_id, notice_exits.IN_DOUBT) for order in exits if order.status is OrderStatus.SUBMITTING]
        known = True
        for lot in state.positions:
            if lot.quantity and lot.origin == 'MANAGED' and not lot.strategy_id.startswith(MANUAL_PREFIX):
                code = self._part('exits', lambda lot=lot: self._watch.of(engine, state, lot, observations), None)
                known = known and code is not None
                if code == notice_exits.SENDING:
                    sending.append((lot.instrument_id, notice_exits.IN_DOUBT))
                elif code in _UNFILLED and not answering:
                    known = False
                elif code == notice_exits.REJECTED:
                    found.append((f'{lot.instrument_id} {lot.quantity}', code))
                elif code:
                    left = notice_exits.remaining(state, lot) if code in _UNFILLED or code == notice_exits.OVERDUE else ''
                    if code == notice_exits.UNSENT and not lot.sellable_quantity:
                        day = lot_sellable_day(engine, state, lot)
                        if day > state.trading_day.isoformat():
                            left = day
                    found.append((f'{lot.instrument_id} {left}'.rstrip(), code))
        return tuple(dict.fromkeys(found)), tuple(dict.fromkeys(sending)), known

    @staticmethod
    def _stamp_of(view, selected, shared):
        generation = getattr(view, 'generation', None)
        revision = getattr(view, 'revision', None)
        if generation is None and revision is None and selected is None and shared is None:
            return None
        return generation, revision, selected if selected is not None else (), shared

    def _observed_rows(self, runtime):
        facts = getattr(runtime, 'notice_facts', None)
        if facts is not None:
            return facts.observed if facts.stamp == self._broker_stamp else None
        return getattr(runtime, 'observed', ())

    def _refusals(self, runtime):
        facts = getattr(runtime, 'notice_facts', None)
        if facts is not None:
            return facts.quote_refusals if facts.stamp == self._broker_stamp else None
        return getattr(runtime, 'quote_refusals', {})

    def _mismatched(self, engine, state) -> tuple[tuple[str, bool], ...] | None:
        """Instruments of which the broker holds more than the ledger can explain, or the opposite; None while it has not answered.

        The engine takes no such answer over: it sends nothing any more, and its ledger may well say that there is no position.
        A smaller, verified observation has a scope-bound advisory of its own. False beside an instrument: the
        order that is still working there, or a recent fill, would explain it, so its report may only be late."""
        if state.environment is not Environment.BROKER_SIMULATION or self.bundle.manual_runtime is None:
            return None
        runtime = self.bundle.manual_runtime
        publication = getattr(runtime, 'notice_facts', None)
        raw_rows = self._observed_rows(runtime)
        if raw_rows is None:
            return None
        now, since, found = engine.clock.now(), self._broker_since, {}
        rows = [row for row in raw_rows if row.as_of >= since]
        rows = [row for row in rows if timedelta(0) <= now - row.as_of <= timedelta(seconds=OBSERVED_SECONDS)]
        for row in rows:
            for position in row.positions:
                key = row.account_ref, position.instrument_id
                held = sum(
                    lot.quantity * (1 if lot.direction is Side.BUY else -1)
                    for lot in state.positions
                    if lot.quantity and (lot.account_ref, lot.instrument_id) == key
                )
                before, moved = self._booked(key, held, now)
                low = high = held
                working = [held, before] if now - moved <= LATE_REPORT else [held]
                for order in state.orders:
                    if (order.plan.account_ref, order.plan.instrument_id) != key or order.status not in _OPEN:
                        continue
                    left = (order.plan.quantity - order.filled) * (1 if order.plan.side is Side.BUY else -1)
                    if order.status in _IN_DOUBT:  # its unknown result has a notice of its own
                        low, high = min(low, low + left), max(high, high + left)
                    working.append(held + left)
                if position.quantity > max(high, 0) or position.quantity < min(low, 0):
                    late = min(low, *working) <= position.quantity <= max(high, *working)
                    found[position.instrument_id] = found.get(position.instrument_id, False) or not late
        for subject in self._reduced(engine, rows, state, now, runtime, publication, raw_rows):
            found[subject] = True
        return tuple(found.items()) if found or {row.account_ref for row in rows} >= set(engine.gateways) else None

    def _reduced(self, engine, rows, state, now, runtime, facts, raw_rows):
        """An omitted instrument is zero only in a complete healthy observation of this selected account."""
        stamp = self._broker_stamp
        live = getattr(runtime, '_live_connected_stamp', None)
        if (
            not stamp
            or facts is None
            or facts is not getattr(runtime, 'notice_facts', None)
            or facts.observed is not raw_rows
            or facts.stamp != stamp
            or facts.stamp[3] is not stamp[3]
            or not callable(live)
            or getattr(facts, 'unrecognized', True)
            or getattr(facts, 'error', None) not in ('', 'reconciliation_required')
        ):
            return ()
        account = state.account_ref
        current = live()
        if current != stamp or current[3] is not stamp[3] or account not in stamp[2]:
            return ()
        view = runtime.owner._view
        if view is None or (view.generation, view.revision) != stamp[:2]:
            return ()
        reductions = observed_reductions(state, rows, account, scope_tag(account, stamp[0], stamp[1]), engine.catalog, now, accounts=view.accounts)
        found = []
        for subject, _ in reductions:
            instrument, _, held, broker = read_reduction(subject)
            before, moved = self._booked((account, instrument), held, now)
            if not (now - moved <= LATE_REPORT and before == broker):
                found.append(subject)
        current = live()
        return tuple(found) if current == stamp and current[3] is stamp[3] and runtime.notice_facts is facts and self.bundle.manual_runtime is runtime else ()

    def _booked(self, key: tuple[str, str], held: int, now: datetime) -> tuple[int, datetime]:
        """What the ledger held of it before it last changed, and when it did."""
        last, before, moved = self._books.get(key, (held, held, now - 2 * LATE_REPORT))
        if held != last:
            before, moved = last, now
        self._books[key] = held, before, moved
        return before, moved

    def _unrecognized(self) -> bool | None:
        runtime = self.bundle.manual_runtime
        if runtime is None:
            return None
        facts = getattr(runtime, 'notice_facts', None)
        if facts is not None:
            if facts.stamp != self._broker_stamp:
                return None
            unrecognized = facts.unrecognized
            error = facts.error
        else:
            unrecognized = runtime.unrecognized
            error = runtime.error
        if error and not unrecognized and error != 'reconciliation_required':
            return None  # another trouble hides it
        return unrecognized

    @staticmethod
    def _held(engine, state) -> list[tuple]:
        """(instrument, its specification, its day session, whether the program guards a stop of it) of the open positions."""
        found = {}
        for lot in state.positions if state.environment is Environment.BROKER_SIMULATION else ():
            if lot.quantity:
                found[lot.instrument_id] = found.get(lot.instrument_id, False) or not lot.strategy_id.startswith(MANUAL_PREFIX)
        specs = {instrument_id: engine.catalog.resolve(instrument_id) for instrument_id in found}
        return [(key, spec, calendar_for_instrument(engine.calendar, spec).day_session(state.trading_day), found[key]) for key, spec in specs.items()]

    def _ended(self, engine, state) -> tuple[tuple[str, str, datetime], ...]:
        """The stocks close before the futures, so each position goes by its own session."""
        now, found = engine.clock.now(), []
        for instrument_id, _spec, session, _guarded in self._held(engine, state):
            if now >= session.closes_at:
                found += [(code, instrument_id, session.closes_at) for code in QUOTES]
            elif now >= session.opens_at:
                found.append((notice_exits.LEFT_OPEN, instrument_id, session.opens_at))
        return tuple(found)

    def _subscription_failures(self, state):
        if state.environment is not Environment.BROKER_SIMULATION or self._broker_stamp is None:
            return frozenset()
        facts = getattr(self.bundle.manual_runtime, 'notice_facts', None)
        if facts is None or facts.stamp != self._broker_stamp:
            return frozenset()
        refused = getattr(facts, 'subscription_failures', frozenset())
        return frozenset(lot.instrument_id for lot in state.positions if lot.quantity and lot.instrument_id in refused)

    def _quotes(self, engine, state) -> dict:
        """Open positions whose quote no stop can be judged by, while their market is open, and why.

        An old trade with a regularly refreshed, validated current-session book
        is not evidence of an interrupted feed. The receipt of the executable
        quote is deliberately the earlier of the two receipts and stays old.
        Use independent, notice-only book activity to distinguish this case;
        no activity is not proof of quiet and grants no trading permission."""
        if state.environment is not Environment.BROKER_SIMULATION:
            return {}
        now, interrupted, locked, untraded, unjudged = engine.clock.now(), [], [], [], set()
        runtime = self.bundle.manual_runtime
        refusals = self._refusals(runtime)
        if refusals is None:
            return {}
        held = self._held(engine, state)
        read_activity = getattr(runtime, 'notice_book_activity', None)
        activity = read_activity(engine, self._broker_stamp, tuple(row[0] for row in held)) if callable(read_activity) else {}
        if not isinstance(activity, dict):
            activity = {}
        for instrument_id, spec, session, guarded in held:
            if not session.opens_at + QUOTE_VALID_FOR < now < session.closes_at:
                unjudged.update((code, instrument_id) for code in QUOTES)
                continue
            quote, refusal = engine.quotes.get(instrument_id), refusals.get(instrument_id)
            if quote_usable(quote, now):
                continue
            closing = now >= notice_exits.trading_until(spec, session)
            trades = session.opens_at + _OPENING <= now and not closing
            if refusal == LIMIT_LOCKED and not closing:
                locked.append((instrument_id, guarded))
            else:
                received = activity.get(instrument_id)
                recent_book = isinstance(received, datetime) and received.utcoffset() is not None and timedelta(0) <= now - received <= QUOTE_VALID_FOR
                # At opening and during the closing auction the first joined
                # quote may not yet exist. This is unjudged, not proof of quiet.
                auction_unknown = not trades and (refusal in ('validation_failed', LIMIT_LOCKED, 'session_closed') or (quote is None and refusal is None))
                if not recent_book and not auction_unknown:
                    interrupted.append((instrument_id, guarded))
                elif not trades:
                    unjudged.add(('QUOTE_UNTRADED', instrument_id))
                elif guarded:
                    untraded.append(instrument_id)
        return dict(quotes=tuple(interrupted), locked=tuple(locked), untraded=tuple(untraded), unjudged=frozenset(unjudged))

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
        if state is not None and state.environment is not Environment.BROKER_SIMULATION:
            return '', ''  # the local simulation has no broker to lose
        owner = view = selected = session = shared = None
        connected = callback_errors = False
        coherent = False
        for _ in range(3):
            owner = self.bundle.sinopac_connection
            if owner is None:
                return '', ''  # the local simulation has no broker to lose
            view = owner._view  # snapshot() would take the owner's lock and may write settings
            raw_selected = getattr(owner, 'selected', None)
            selected = None if raw_selected is None else tuple(sorted(raw_selected))
            session = owner.session
            shared = owner.shared
            connected = bool(session.connected) if session is not None else False
            callback_errors = bool(shared.callback_errors) if shared is not None else False
            cur_selected = getattr(owner, 'selected', None)
            cur_session = owner.session
            cur_shared = owner.shared
            if (
                self.bundle.sinopac_connection is owner
                and owner._view is view
                and (None if cur_selected is None else tuple(sorted(cur_selected))) == selected
                and cur_session is session
                and cur_shared is shared
                and (bool(cur_session.connected) if cur_session is not None else False) == connected
                and (bool(cur_shared.callback_errors) if cur_shared is not None else False) == callback_errors
            ):
                coherent = True
                break
        if not coherent:
            self._broker_since = None
            self._broker_stamp = None
            self._observed = {}
            self._unreconciled = None
            if state is None and remembered in (None, NO):
                return '', ''
            waited = (self._now - self._started).total_seconds() >= BOOT_SECONDS
            return (DOWN, '') if self._broker_ready or waited else ('', '')
        if view.phase == 'CONNECTED' and connected and not callback_errors:
            stamp = self._stamp_of(view, selected, shared)
            if not self._broker_ready or self._broker_since is None or stamp != self._broker_stamp:
                self._broker_since = self._now
                self._broker_stamp = stamp
                self._observed = {}
                self._unreconciled = None
            self._broker_ready = True
            return UP, ''
        self._broker_since = None
        self._broker_stamp = None
        self._observed = {}
        self._unreconciled = None
        if state is None and remembered in (None, NO):
            return '', ''  # there is no position of the program that anybody knows of
        waited = (self._now - self._started).total_seconds() >= BOOT_SECONDS
        return (DOWN, view.error_code) if self._broker_ready or waited else ('', '')

    def _reconciliation(self, engine, state, broker: str) -> str:
        if state is None or state.environment is not Environment.BROKER_SIMULATION or self.bundle.manual_runtime is None:
            return ''
        accounts = {lot.account_ref for lot in state.positions if lot.quantity} or set(engine.gateways)
        if not accounts or broker != UP:
            self._unreconciled = None
            self._observed = {}  # what a former connection said is no answer of the next one
            return ''
        facts = getattr(self.bundle.manual_runtime, 'notice_facts', None)
        since = self._broker_since
        if facts is not None:
            if facts.stamp != self._broker_stamp:
                self._unreconciled = self._unreconciled or self._now
                return DOWN if (self._now - self._unreconciled).total_seconds() >= BOOT_SECONDS else ''
            for reference, as_of in facts.adopted_as_of.items():
                if as_of >= since:
                    self._observed[reference] = as_of
        else:
            for reference, row in tuple(getattr(engine, 'manual_observations', {}).items()):
                if row.as_of >= since:
                    self._observed[reference] = row.as_of
        if not accounts <= self._observed.keys():
            # Not once since the program started or connected: it may still be on its way, but not for ever.
            self._unreconciled = self._unreconciled or self._now
            return DOWN if (self._now - self._unreconciled).total_seconds() >= BOOT_SECONDS else ''
        oldest = min(self._observed[reference] for reference in accounts)
        return UP if (engine.clock.now() - oldest).total_seconds() <= OBSERVED_SECONDS else DOWN

    def _market(self) -> str:
        market = self.bundle.market_terminal
        if not market.session.connected:
            self._market_lost = self._market_ready
            return DOWN if self._market_ready else ''
        self._market_ready = True
        freshness = market.index_freshness()
        if freshness == 'CLOSED' and self._market_lost:
            return UP  # the indices closed meanwhile; the connection, which is what was lost, is there again
        if freshness in ('LIVE', 'DELAYED', 'STOPPED'):
            self._market_lost = False
        return {'STOPPED': DOWN, 'LIVE': UP, 'DELAYED': UP}.get(freshness, '')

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
        from quantlab.trading.application.fee_timeline import effective_costs_for_day

        day_fees, day_mxf = effective_costs_for_day(engine, state.trading_day)
        unrealized = _ZERO
        for lot in lots:
            if lot.quantity:
                quote = quote_of(lot)
                if quote is None:
                    return None
                spec = engine.catalog.resolve(lot.instrument_id)
                unrealized += liquidation_value(spec, lot, quote, day_fees, mxf_fee_per_contract=day_mxf)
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
