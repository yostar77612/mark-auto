"""Prepare immutable official snapshots and the daily models without holding runtime ownership locks.

Both read the K-line store, which a chart, a download or an import may keep busy for seconds. The trading round waits only
a moment for them; exits and stops go on, and the daily decisions follow in the round that finds everything prepared.
"""

from collections.abc import Callable
from dataclasses import dataclass
import logging
from time import monotonic

from quantlab.trading.application.codec import loads
from quantlab.trading.application.daily_execution import records
from quantlab.trading.application.daily_signal_data import official_daily_cursor, uses_official_daily
from quantlab.trading.application.daily_signal_projection import prepare_daily_projection
from quantlab.trading.application.research import ResearchResult
from quantlab.trading.application.research_model_execution import ModelEvaluations, evaluate_models, is_research_model_record
from quantlab.trading.domain.automatic_calendar import calendar_for_instrument
from quantlab.trading.domain.models import Environment
from quantlab.trading.domain.validation import DomainError
from .daily_automatic import _open

logger = logging.getLogger(__name__)
_WAIT_SECONDS = 0.15  # keep the combined market and daily-source waits within the protective exit budget
_USABLE_SECONDS = 60.0  # after it began a preparation is no longer decided on, but made again
_TELL_SECONDS = 10.0  # reading and computing everything anew takes about three
PREPARING = 'daily_data_preparing'


def _requests(engine):
    requests = set()
    for record in records(engine):
        if not uses_official_daily(record):
            continue
        calendar = calendar_for_instrument(engine.calendar, engine.catalog.resolve(record.form.instrument_id))
        result = loads(record.research_blob) if record.research_blob else None
        if not isinstance(result, ResearchResult) or result.daily_basis is None:
            continue
        basis = result.daily_basis
        cursor = official_daily_cursor(engine, record, record.form.instrument_id, calendar)
        pending = tuple(
            row
            for row in engine.state.automatic.daily.intents
            if (row.cursor.strategy_id, row.cursor.version) == (record.strategy_id, record.version)
            and row.phase in ('READY', 'CLAIMED')
            and row.not_before <= engine.clock.now() < row.deadline
        )
        owned = any(lot.quantity and (lot.strategy_id, lot.strategy_version) == (record.strategy_id, record.version) for lot in engine.state.positions)
        if cursor is not None and (record.state == 'ACTIVE' or owned):
            day = next(row.trade_date for row in calendar.sessions if row.kind == 'DAY' and row.closes_at == cursor.bar_end)
            requests.add((record.form.instrument_id, calendar, day, basis.start, basis))
            requests.add((record.form.instrument_id, calendar, basis.end, basis.start, basis))
        for intent in pending:
            day = next((row.trade_date for row in calendar.sessions if row.kind == 'DAY' and row.closes_at == intent.cursor.bar_end), None)
            if day is not None:
                requests.add((intent.instrument_id, calendar, day, basis.start, basis))
        if pending:
            requests.add((record.form.instrument_id, calendar, basis.end, basis.start, basis))
    return requests


def _model_requests(engine):
    source = getattr(engine, 'research_model_source', None)
    if source is None:
        return None, ()
    if not engine.state.automatic.daily.authorized_run or _open(engine):
        return None, ()  # the models are asked only while the markets are closed
    now = engine.clock.now()
    items = set()
    for record in records(engine):
        if not is_research_model_record(record):
            continue
        owned = any(
            lot.quantity and lot.origin == 'MANAGED' and (lot.strategy_id, lot.strategy_version) == (record.strategy_id, record.version)
            for lot in engine.state.positions
        )
        if record.state == 'ACTIVE' or owned:
            items.add((record.parameters.research_model, record.form.allocation, record.form.risk_fraction, now))
    return source, tuple(items)


@dataclass(frozen=True)
class _Needs:
    """What the daily decisions of a round would read. Nothing of it is read here."""

    source: object
    requests: frozenset
    model_source: object
    models: frozenset
    today: object
    now: object

    def met_by(self, other: '_Needs') -> bool:
        return (not self.requests or self.source is other.source and self.requests <= other.requests) and (
            not self.models or self.model_source is other.model_source and self.models <= other.models and self.today == other.today
        )


@dataclass(frozen=True)
class Prepared:
    needs: _Needs
    models: ModelEvaluations | DomainError | None


def _applies(bundle, engine) -> bool:
    return bundle.launch.environment is Environment.BROKER_SIMULATION and getattr(engine, 'daily_signal_cached_only', False)


def _ended(bundle, engine) -> bool:
    return bundle.engine is not engine or bundle.closing or bundle.resources_closed or bundle.control_failed


def _needs(bundle, engine) -> _Needs | None:
    with bundle.lock, engine.lock:
        if _ended(bundle, engine):
            return None
        source, requests, model_source, items = engine.daily_signal_source, (), None, ()
        if not engine.state.automatic.auto_paused:
            try:
                model_source, items = _model_requests(engine)
            except DomainError:
                pass  # the round meets the same error under its locks and answers for it
            if source is not None:
                try:
                    requests = _requests(engine)
                except DomainError:
                    requests = ()
        return _Needs(
            source,
            frozenset(requests),
            model_source,
            frozenset(row[:3] for row in items),
            engine.state.trading_day if items else None,
            items[0][3] if items else None,
        )


def _prepare_models(needs: _Needs) -> ModelEvaluations | DomainError | None:
    if not needs.models:
        return None
    keys = tuple(sorted(needs.models))
    try:
        return evaluate_models(needs.model_source, keys, needs.today, needs.now)
    except DomainError:
        pass
    try:
        return evaluate_models(needs.model_source, keys, needs.today, needs.now, again=True)
    except DomainError as error:
        return error


def _prepare(needs: _Needs, ended: Callable[[], bool]) -> Prepared | None:
    # Reacquisition and final owner checks happen in AutomaticRuntime.pump. Any
    # intervening store revision makes the locked cached-only read fail closed.
    source = needs.source
    for instrument_id, calendar, through, start, basis in needs.requests:
        if ended():
            return None
        try:
            history = source.cached_history(instrument_id, calendar, through=through, start=start)
            if history is None:
                history = source.history(instrument_id, calendar, through=through, start=start)
            prepare_daily_projection(history, calendar, basis, through)
        except DomainError:
            continue
    return None if ended() else Prepared(needs, _prepare_models(needs))


def prepare_daily_sources(bundle, engine) -> Prepared | None:
    """All of it at once, however long it takes."""
    needs = _needs(bundle, engine) if _applies(bundle, engine) else None
    return None if needs is None else _prepare(needs, lambda: _ended(bundle, engine))


def _read_evidence_history(source, instrument_id, calendar, basis):
    """The verified history with its projection prepared, or the code of why there is none."""
    code = ''
    for _ in range(2):  # a bar written while the store is being read fails that one reading
        try:
            history = source.history(instrument_id, calendar, through=basis.end, start=basis.start)
            prepare_daily_projection(history, calendar, basis, basis.end)
            return history
        except DomainError as error:
            code = error.code
            if code not in ('daily_signal_source_unverified', 'official_stock_invalid'):
                break
    return code


def read_evidence_histories(bundle, engine) -> tuple:
    """Read ahead of the locks what the evidence check of the owner's preparation reads, by (strategy_id, version).

    The loop above reads nothing for a paused run. The result goes to the check as it is: the store's cache of it does not
    survive the next minute bar.
    """
    if not _applies(bundle, engine):
        return ()
    wanted = []
    with bundle.lock, engine.lock:
        source = engine.daily_signal_source
        if source is None or _ended(bundle, engine):
            return ()
        for record in engine.state.strategies:
            if record.state != 'ACTIVE' or not uses_official_daily(record):
                continue
            try:
                result = loads(record.research_blob) if record.research_blob else None
                if isinstance(result, ResearchResult) and result.daily_basis is not None:
                    calendar = engine._strategy_calendar(record, record.form.instrument_id)
                    wanted.append(((record.strategy_id, record.version), record.form.instrument_id, calendar, result.daily_basis))
            except DomainError:
                continue  # the check under the locks meets the same and answers for it
    return tuple((identity, _read_evidence_history(source, *rest)) for identity, *rest in wanted)


class DailySources:
    """The preparation beside the trading loop. Only the trading loop calls it, and one preparation runs at a time."""

    def __init__(self, bundle):
        self.bundle, self.beside = bundle, None
        self._made = None  # (engine, when it began, what came out), left there by the thread that prepares
        self._waiting_since, self._told = None, False

    def _take(self, engine, needs: _Needs) -> Prepared | None:
        made, self._made = self._made, None
        if made is None or made[0] is not engine:
            return None
        _, began, outcome = made
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome if monotonic() - began <= _USABLE_SECONDS and self._meets(outcome, needs) else None

    def prepare(self, engine) -> Prepared | None:
        """Before any lock is taken. What an earlier round did not wait for is used as soon as it is there."""
        bundle = self.bundle
        needs = _needs(bundle, engine) if _applies(bundle, engine) else None
        if needs is None or not (needs.requests or needs.models):
            return None
        if (prepared := self._take(engine, needs)) is not None:
            return prepared

        def work() -> None:
            began = monotonic()
            try:
                outcome = _prepare(needs, lambda: _ended(bundle, engine))
            except BaseException as error:  # a fault, raised in the round that takes it
                outcome = error
            if not _ended(bundle, engine):
                self._made = engine, began, outcome

        if self.beside is None:
            from .bootstrap import Beside

            self.beside = Beside('markauto-daily-sources')
        try:
            done = self.beside.run(work, _WAIT_SECONDS)
        except RuntimeError:  # no thread to be had: the exits go on without
            return None
        return None if done is None else self._take(engine, needs)

    def ready(self, engine, prepared: Prepared | None) -> bool:
        """With the locks of the round in hand: whether all it would read now was prepared."""
        if _applies(self.bundle, engine):
            needs = _needs(self.bundle, engine)
            if needs is None:
                return False
            if (needs.requests or needs.models) and not self._meets(prepared, needs):
                return False
        self._waiting_since, self._told = None, False
        return True

    @staticmethod
    def _meets(prepared: Prepared | None, needs: _Needs) -> bool:
        if prepared is None or not needs.met_by(prepared.needs):
            return False
        if not needs.models or isinstance(prepared.models, DomainError):
            return True
        return prepared.models is not None and prepared.models.usable(needs.models, needs.today, needs.now, needs.model_source)

    def tell(self, engine) -> None:
        """A round without its preparation is nothing special; many in a row are shown, as the daily signals wait for it."""
        now = monotonic()
        if self._waiting_since is None:
            self._waiting_since = now
        if now - self._waiting_since < _TELL_SECONDS:
            return
        engine.transient_automatic_reason = engine.transient_automatic_reason or PREPARING
        if not self._told:
            self._told = True
            logger.warning('daily signals wait: their data is not prepared after %d s', now - self._waiting_since)
