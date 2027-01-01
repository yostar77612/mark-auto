"""Date/cost preferences without broker secrets; offline maintenance composition."""

from dataclasses import dataclass, replace
from datetime import date
from decimal import Decimal
from hashlib import sha256
import json
from pathlib import Path
from threading import Lock, RLock

from quantlab.taifex_expiries import load_expiries
from quantlab.trading.application.broker_settings import _secret_reference
from quantlab.trading.application.fee_timeline import FeeTimeline, FeeTimelineEntry
from quantlab.trading.application.sessions import fee_fingerprint
from quantlab.trading.application.sinopac_contracts import PendingFeeView
from quantlab.trading.domain.costs import DEFAULT_MXF_FEE_PER_CONTRACT, FeeSchedule
from quantlab.trading.domain.maintenance import ExpiryCoverage, key_expiry_status, maintenance_check
from quantlab.trading.domain.validation import DomainError, decimal_value, identity, trading_date
from .sinopac_settings import EngineSettingsFile

_GENESIS_HASH = '0' * 64
_EARLIEST_DAY = date(2000, 1, 1)
_SET_KEYS = frozenset(
    (
        'seq',
        'action',
        'effective_day',
        'recorded_day',
        'discount',
        'minimum_fee',
        'tmf_fee_per_contract',
        'slippage_ticks',
        'mxf_fee_per_contract',
        'fee_version',
        'fee_fingerprint',
        'prev_hash',
        'row_hash',
    )
)
_CANCEL_KEYS = frozenset(('seq', 'action', 'effective_day', 'recorded_day', 'cancels_seq', 'prev_hash', 'row_hash'))
_PATH_LOCKS_GUARD = Lock()
_PATH_LOCKS: dict[str, RLock] = {}


def _path_lock(path: Path) -> RLock:
    key = str(path.resolve())
    with _PATH_LOCKS_GUARD:
        lock = _PATH_LOCKS.get(key)
        if lock is None:
            lock = RLock()
            _PATH_LOCKS[key] = lock
        return lock


@dataclass(frozen=True)
class StockMaintenanceSettings:
    discount: Decimal = Decimal('1')
    minimum_fee: Decimal = Decimal('20')
    tmf_fee_per_contract: Decimal = Decimal('30')
    slippage_ticks: int = 1
    mxf_fee_per_contract: Decimal = DEFAULT_MXF_FEE_PER_CONTRACT

    def __post_init__(self) -> None:
        decimal_value(self.mxf_fee_per_contract, 'MXF fee', nonnegative=True)

    def fees(self, *, stock_kind='STOCK', day_trade=False):
        # MXF per-contract fee is stored independently and excluded from FeeSchedule identity
        # (version/fingerprint/wire) so existing TMF/stock strategies and daily baselines stay unchanged.
        return FeeSchedule.taiwan(
            discount=self.discount,
            minimum_fee=self.minimum_fee,
            futures_fee_per_contract=self.tmf_fee_per_contract,
            slippage_ticks=self.slippage_ticks,
            stock_kind=stock_kind,
            day_trade=day_trade,
        )


@dataclass(frozen=True)
class LedgerFeeProbe:
    """Immutable ledger facts gathered outside maintenance file I/O."""

    loaded: bool
    has_activity: bool
    trading_day: date | None = None
    sealed_fingerprints: tuple[tuple[date, str], ...] = ()
    earliest_activity_day: date | None = None


@dataclass(frozen=True)
class FeeScheduleSnapshot:
    active: StockMaintenanceSettings
    pending: PendingFeeView | None = None
    timeline: FeeTimeline | None = None
    error_code: str = ''
    rate_changed_today: bool = False
    has_persisted_costs: bool = False


def probe_engine_ledger(engine, root: Path) -> LedgerFeeProbe:
    """Read in-memory ledger status under engine.lock without touching maintenance files."""
    if engine is not None:
        with engine.lock:
            if getattr(engine, 'storage_failed', False):
                return LedgerFeeProbe(loaded=False, has_activity=True)
            state = engine.state
            seals = tuple((row.trade_date, row.fee_fingerprint) for row in (*state.daily_account_closes, *state.daily_close_archives))
            has_activity = bool(
                state.manual_books or state.orders or state.positions or state.daily_account_closes or state.daily_close_archives or state.daily_closing_quotes
            )
            activity_days = [
                *(row.opening_day for row in state.manual_books),
                *(row.entry_trade_date for row in state.positions),
                *(day for day, _ in seals),
            ]
            earliest = min(activity_days) if activity_days else state.trading_day
            return LedgerFeeProbe(
                loaded=True,
                has_activity=has_activity,
                trading_day=state.trading_day,
                sealed_fingerprints=seals,
                earliest_activity_day=earliest,
            )
    try:
        exists = (root / 'manual-trading-v2.sqlite').exists() or (root / 'broker-trading-v2.sqlite').exists()
    except OSError:
        return LedgerFeeProbe(loaded=False, has_activity=True)
    if exists:
        return LedgerFeeProbe(loaded=False, has_activity=True)
    return LedgerFeeProbe(loaded=True, has_activity=False)


def official_expiries(path=None) -> ExpiryCoverage | None:
    """Every month TAIFEX has settled or scheduled; None when the data cannot be read."""
    try:
        data = load_expiries() if path is None else load_expiries(path)
        rows = (*data['expiries'], *data['scheduled_expiries'])
        return ExpiryCoverage(data['data_version'], tuple(sorted((row['contract_month'], date.fromisoformat(row['expiry_date'])) for row in rows)))
    except (OSError, ValueError, TypeError):
        return None


def official_expiry_dates() -> dict[str, date]:
    """Last trading day by contract month. Unreadable data gives none: the coverage check already stops every futures entry then."""
    coverage = official_expiries()
    return dict(coverage.months) if coverage is not None else {}


def _iso_date(raw) -> date:
    if type(raw) is not str:
        raise ValueError('date string required')
    parsed = date.fromisoformat(raw)
    if parsed.isoformat() != raw:
        raise ValueError('canonical ISO date required')
    return parsed


def _row_hash(payload: dict) -> str:
    return sha256(json.dumps(payload, sort_keys=True, separators=(',', ':'), ensure_ascii=True).encode()).hexdigest()


def _version_row(settings: StockMaintenanceSettings) -> dict:
    return {
        'discount': str(settings.discount),
        'minimum_fee': str(settings.minimum_fee),
        'tmf_fee_per_contract': str(settings.tmf_fee_per_contract),
        'slippage_ticks': settings.slippage_ticks,
    }


def _cost_inputs_row(settings: StockMaintenanceSettings) -> dict:
    raw = _version_row(settings)
    if settings.mxf_fee_per_contract != DEFAULT_MXF_FEE_PER_CONTRACT:
        raw['mxf_fee_per_contract'] = str(settings.mxf_fee_per_contract)
    return raw


def _settings_from_entry(entry: FeeTimelineEntry) -> StockMaintenanceSettings:
    return StockMaintenanceSettings(
        discount=entry.discount,
        minimum_fee=entry.minimum_fee,
        tmf_fee_per_contract=entry.tmf_fee_per_contract,
        slippage_ticks=entry.slippage_ticks,
        mxf_fee_per_contract=entry.mxf_fee_per_contract,
    )


def _pending_view(entry: FeeTimelineEntry | None) -> PendingFeeView | None:
    if entry is None:
        return None
    return PendingFeeView(
        effective_day=entry.effective_day,
        fee_discount=entry.discount,
        minimum_fee=entry.minimum_fee,
        tmf_fee_per_contract=entry.tmf_fee_per_contract,
        mxf_fee_per_contract=entry.mxf_fee_per_contract,
        fee_version=entry.fee_version,
    )


def _make_set_row(seq: int, effective_day: date, recorded_day: date, settings: StockMaintenanceSettings, prev_hash: str) -> dict:
    fees = settings.fees()
    payload = {
        'seq': seq,
        'action': 'SET',
        'effective_day': effective_day.isoformat(),
        'recorded_day': recorded_day.isoformat(),
        'discount': str(settings.discount),
        'minimum_fee': str(settings.minimum_fee),
        'tmf_fee_per_contract': str(settings.tmf_fee_per_contract),
        'slippage_ticks': settings.slippage_ticks,
        'mxf_fee_per_contract': str(settings.mxf_fee_per_contract),
        'fee_version': fees.version,
        'fee_fingerprint': fee_fingerprint(fees),
        'prev_hash': prev_hash,
    }
    payload['row_hash'] = _row_hash(payload)
    return payload


def _make_cancel_row(seq: int, effective_day: date, recorded_day: date, cancels_seq: int, prev_hash: str) -> dict:
    payload = {
        'seq': seq,
        'action': 'CANCEL',
        'effective_day': effective_day.isoformat(),
        'recorded_day': recorded_day.isoformat(),
        'cancels_seq': cancels_seq,
        'prev_hash': prev_hash,
    }
    payload['row_hash'] = _row_hash(payload)
    return payload


def _parse_cost_inputs(body: dict) -> tuple[StockMaintenanceSettings, bool]:
    raw = body.get('cost_inputs_v1')
    if raw is None:
        return StockMaintenanceSettings(), False
    try:
        if type(raw) is not dict:
            raise ValueError('schema')
        legacy_keys = {'discount', 'minimum_fee', 'tmf_fee_per_contract', 'slippage_ticks'}
        current_keys = legacy_keys | {'mxf_fee_per_contract'}
        if set(raw) not in (legacy_keys, current_keys):
            raise ValueError('schema')
        if type(raw['slippage_ticks']) is not int:
            raise ValueError('slippage')
        mxf_fee = Decimal(raw['mxf_fee_per_contract']) if 'mxf_fee_per_contract' in raw else DEFAULT_MXF_FEE_PER_CONTRACT
        settings = StockMaintenanceSettings(
            Decimal(raw['discount']), Decimal(raw['minimum_fee']), Decimal(raw['tmf_fee_per_contract']), raw['slippage_ticks'], mxf_fee
        )
        settings.fees()
        return settings, True
    except (ValueError, TypeError, ArithmeticError, DomainError):
        raise DomainError('validation_failed', 'cost settings invalid; original preserved') from None


def _parse_schedule(body: dict, base_settings: StockMaintenanceSettings, has_inputs: bool) -> tuple[FeeTimeline | None, str, list[dict]]:
    """Validate append-only hash-chained schedule; never guess when missing or damaged."""
    has_schedule = 'cost_schedule_v1' in body
    has_head = 'cost_schedule_head_v1' in body
    marker = body.get('cost_schedule_marker_v1')
    if marker is not None and marker is not True:
        return None, 'fee_schedule_invalid', []
    if not has_schedule and not has_head:
        # Both gone after a schedule once existed is damage, not an old settings file.
        return None, 'fee_schedule_invalid' if marker else '', []
    if not has_schedule or not has_head:
        return None, 'fee_schedule_invalid', []
    raw_rows = body.get('cost_schedule_v1')
    head = body.get('cost_schedule_head_v1')
    saved_versions = body.get('cost_versions_v1')
    if type(raw_rows) is not list or not raw_rows or type(head) is not str or len(head) != 64 or type(saved_versions) is not dict or not has_inputs:
        return None, 'fee_schedule_invalid', []
    entries: list[FeeTimelineEntry] = []
    prev_hash = _GENESIS_HASH
    try:
        for row in raw_rows:
            if type(row) is not dict:
                raise ValueError('row dict')
            action = row.get('action')
            if action == 'SET':
                if set(row) != _SET_KEYS or type(row['slippage_ticks']) is not int:
                    raise ValueError('set schema')
            elif action == 'CANCEL':
                if set(row) != _CANCEL_KEYS or type(row['cancels_seq']) is not int:
                    raise ValueError('cancel schema')
            else:
                raise ValueError('action')
            if type(row['seq']) is not int or row['prev_hash'] != prev_hash or type(row['row_hash']) is not str:
                raise ValueError('chain')
            without_hash = {key: value for key, value in row.items() if key != 'row_hash'}
            if row['row_hash'] != _row_hash(without_hash):
                raise ValueError('row hash')
            prev_hash = row['row_hash']
            effective_day = _iso_date(row['effective_day'])
            recorded_day = _iso_date(row['recorded_day'])
            if action == 'SET':
                entry = FeeTimelineEntry(
                    seq=row['seq'],
                    action='SET',
                    effective_day=effective_day,
                    recorded_day=recorded_day,
                    discount=Decimal(row['discount']),
                    minimum_fee=Decimal(row['minimum_fee']),
                    tmf_fee_per_contract=Decimal(row['tmf_fee_per_contract']),
                    slippage_ticks=row['slippage_ticks'],
                    mxf_fee_per_contract=Decimal(row['mxf_fee_per_contract']),
                    fee_version=row['fee_version'],
                    fee_fingerprint=row['fee_fingerprint'],
                )
                expected_version = _version_row(_settings_from_entry(entry))
                if saved_versions.get(entry.fee_version) != expected_version:
                    raise ValueError('version history mismatch')
            else:
                entry = FeeTimelineEntry(
                    seq=row['seq'],
                    action='CANCEL',
                    effective_day=effective_day,
                    recorded_day=recorded_day,
                    cancels_seq=row['cancels_seq'],
                )
            entries.append(entry)
        if prev_hash != head:
            raise ValueError('head mismatch')
        timeline = FeeTimeline(tuple(entries))
        last_recorded = timeline.entries[-1].recorded_day
        expected_active = timeline.entry_for(last_recorded)
        if expected_active is None or _settings_from_entry(expected_active) != base_settings:
            raise ValueError('active inputs mismatch')
        return timeline, '', list(raw_rows)
    except (ValueError, TypeError, ArithmeticError, DomainError):
        return None, 'fee_schedule_invalid', []


def _record_version(versions: dict, settings: StockMaintenanceSettings) -> FeeSchedule:
    fees = settings.fees()
    row = _version_row(settings)
    if fees.version in versions and versions[fees.version] != row:
        raise DomainError('validation_failed', 'cost identity conflict')
    versions[fees.version] = row
    return fees


class StockMaintenanceStore:
    def __init__(self, root):
        self.root = Path(root)
        self.store = EngineSettingsFile(self.root / 'stock_maintenance.json')
        self._lock = _path_lock(self.store.path)

    def schedule_state(self, as_of: date | None = None, *, schedule_expected: bool = False) -> FeeScheduleSnapshot:
        """Read current active/pending fee state and immutable timeline without mutating disk."""
        if as_of is not None:
            trading_date(as_of)
        try:
            with self._lock:
                body = self.store.load()
            base_settings, has_inputs = _parse_cost_inputs(body)
        except DomainError as error:
            if error.code in ('settings_unavailable', 'validation_failed'):
                return FeeScheduleSnapshot(
                    active=StockMaintenanceSettings(),
                    pending=None,
                    timeline=None,
                    error_code='fee_schedule_invalid',
                    rate_changed_today=False,
                    has_persisted_costs=False,
                )
            raise
        if type(body.get('cost_versions_v1', {})) is not dict:
            return FeeScheduleSnapshot(
                active=base_settings,
                pending=None,
                timeline=None,
                error_code='fee_schedule_invalid',
                rate_changed_today=False,
                has_persisted_costs=has_inputs,
            )
        timeline, error_code, _ = _parse_schedule(body, base_settings, has_inputs)
        if not error_code and timeline is None and schedule_expected:
            error_code = 'fee_schedule_invalid'
        if error_code:
            return FeeScheduleSnapshot(
                active=base_settings,
                pending=None,
                timeline=None,
                error_code=error_code,
                rate_changed_today=False,
                has_persisted_costs=has_inputs,
            )
        if timeline is None or as_of is None:
            return FeeScheduleSnapshot(
                active=base_settings,
                pending=None,
                timeline=timeline,
                error_code='',
                rate_changed_today=False,
                has_persisted_costs=has_inputs,
            )
        as_of = max(as_of, timeline.entries[-1].recorded_day)  # a clock set back does not undo a save
        active_entry = timeline.entry_for(as_of)
        active = _settings_from_entry(active_entry) if active_entry is not None else base_settings
        pending = _pending_view(timeline.pending_after(as_of))
        return FeeScheduleSnapshot(
            active=active,
            pending=pending,
            timeline=timeline,
            error_code='',
            rate_changed_today=timeline.rate_changed_on(as_of),
            has_persisted_costs=True,
        )

    def load(self, *, as_of: date | None = None, schedule_expected: bool = False) -> StockMaintenanceSettings:
        state = self.schedule_state(as_of, schedule_expected=schedule_expected)
        if state.error_code:
            raise DomainError(state.error_code, 'fee schedule invalid; original preserved')
        return state.active

    def save(self, settings: StockMaintenanceSettings) -> FeeSchedule:
        """Direct cost write used by offline setup/tests; never overwrites a damaged schedule."""
        fees = settings.fees()
        with self._lock:
            body = self.store.load()
            base_settings, has_inputs = _parse_cost_inputs(body)
            _, error_code, _ = _parse_schedule(body, base_settings, has_inputs)
            if error_code:
                raise DomainError(error_code, 'fee schedule invalid; original preserved')
            saved_versions = body.get('cost_versions_v1', {})
            if type(saved_versions) is not dict:
                raise DomainError('validation_failed', 'cost history invalid; original preserved')
            versions = dict(saved_versions)
            _record_version(versions, settings)
            body['cost_inputs_v1'] = _cost_inputs_row(settings)
            body['cost_versions_v1'] = versions
            self.store.save(body)
            return fees

    def save_maintenance(
        self,
        *,
        key_ref: str,
        expires_on: date | None,
        settings: StockMaintenanceSettings,
        today: date,
        calendar,
        ledger_probe: LedgerFeeProbe,
        current: StockMaintenanceSettings | None = None,
        schedule_expected: bool = False,
        keep_expiry: bool = False,
    ) -> FeeScheduleSnapshot:
        """Atomically save key expiry and scheduled (or immediate) fee change in one replace."""
        identity(key_ref, 'key reference')
        if not _secret_reference(key_ref, 'broker'):
            raise DomainError('validation_failed', 'broker key reference required')
        if expires_on is not None and type(expires_on) is not date:
            raise DomainError('validation_failed', 'expiry date required')
        trading_date(today)
        settings.fees()
        with self._lock:
            body = self.store.load()
            saved_dates = body.get('key_expiry_dates_v1', {})
            if type(saved_dates) is not dict:
                raise DomainError('validation_failed', 'expiry settings invalid; original preserved')
            saved_versions = body.get('cost_versions_v1', {})
            try:
                base_settings, has_inputs = _parse_cost_inputs(body)
                if type(saved_versions) is not dict:
                    raise DomainError('validation_failed', 'cost history invalid; original preserved')
            except DomainError:
                if schedule_expected or any(key in body for key in ('cost_schedule_v1', 'cost_schedule_head_v1', 'cost_schedule_marker_v1')):
                    raise DomainError('fee_schedule_invalid', 'fee schedule invalid; original preserved') from None
                raise
            timeline, error_code, raw_rows = _parse_schedule(body, base_settings, has_inputs)
            if not error_code and timeline is None and schedule_expected:
                error_code = 'fee_schedule_invalid'
            shown = base_settings if current is None else current
            if error_code:
                # Only an expiry edit on an existing file may proceed without a verified schedule.
                if settings != shown or not self.store.path.exists():
                    raise DomainError(error_code, 'fee schedule invalid; original preserved')
                dates = dict(saved_dates)
                if not keep_expiry:
                    dates[key_ref] = expires_on.isoformat() if expires_on else None
                self.store.save({**body, 'key_expiry_dates_v1': dates})
                return FeeScheduleSnapshot(active=shown, error_code=error_code, has_persisted_costs=has_inputs)

            dates = dict(saved_dates)
            if not keep_expiry:
                dates[key_ref] = expires_on.isoformat() if expires_on else None
            versions = dict(saved_versions)

            clock_back = False
            if timeline is not None:
                floor = timeline.entries[-1].recorded_day
                clock_back, today = today < floor, max(today, floor)
                active_entry = timeline.entry_for(today)
                if active_entry is None:
                    raise DomainError('fee_schedule_invalid', 'no active fee entry for today')
                current_active = _settings_from_entry(active_entry)
                current_pending = timeline.pending_after(today)
            else:
                current_active = replace(base_settings, discount=shown.discount)
                current_pending = None

            fees_unchanged = settings == current_active or (current_pending is not None and settings == _settings_from_entry(current_pending))
            if not fees_unchanged:
                if clock_back:
                    raise DomainError('fee_schedule_invalid', 'clock precedes recorded fee schedule')
                immediate = ledger_probe.loaded and not ledger_probe.has_activity
                next_rows = list(raw_rows)
                prev_hash = next_rows[-1]['row_hash'] if next_rows else _GENESIS_HASH

                def next_trading_day() -> date:
                    anchor = max(today, ledger_probe.trading_day) if ledger_probe.trading_day is not None else today
                    target = next((day for day in calendar.days if day > anchor), None)
                    if target is None:
                        raise DomainError('fee_calendar_coverage_missing', 'no verified next trading day in calendar')
                    if current_pending is not None and target < current_pending.effective_day:
                        target = current_pending.effective_day
                    return target

                if timeline is not None:
                    effective_day = today if (immediate and current_pending is None) else next_trading_day()
                    _record_version(versions, settings)
                    row = _make_set_row(len(next_rows) + 1, effective_day, today, settings, prev_hash)
                    next_rows.append(row)
                elif immediate:
                    _record_version(versions, settings)
                    row = _make_set_row(1, today, today, settings, _GENESIS_HASH)
                    next_rows.append(row)
                else:
                    current_fees = current_active.fees()
                    current_fp = fee_fingerprint(current_fees)
                    if any(fp != current_fp for _, fp in ledger_probe.sealed_fingerprints):
                        raise DomainError('fee_schedule_unverified', 'existing close does not match current fees')
                    multi_history = len(saved_versions) > 1 or (len(saved_versions) == 1 and current_fees.version not in saved_versions)
                    if multi_history and ledger_probe.loaded and not ledger_probe.sealed_fingerprints:
                        raise DomainError('fee_schedule_unverified', 'cost history has multiple versions without schedule or matching seals')
                    if not ledger_probe.loaded:
                        row1_day = _EARLIEST_DAY
                    elif ledger_probe.sealed_fingerprints:
                        row1_day = min(day for day, _ in ledger_probe.sealed_fingerprints)
                    else:
                        candidates = tuple(d for d in (today, ledger_probe.trading_day, ledger_probe.earliest_activity_day) if d is not None)
                        row1_day = min(candidates) if candidates else today
                    if row1_day > today:
                        raise DomainError('fee_schedule_unverified', 'sealed trade date is ahead of clock')
                    effective_day = next_trading_day()
                    _record_version(versions, current_active)
                    _record_version(versions, settings)
                    row1 = _make_set_row(1, row1_day, today, current_active, _GENESIS_HASH)
                    row2 = _make_set_row(2, effective_day, today, settings, row1['row_hash'])
                    next_rows.extend((row1, row2))

                candidate_body = dict(body)
                candidate_body['key_expiry_dates_v1'] = dates
                candidate_body['cost_versions_v1'] = versions
                candidate_body['cost_schedule_v1'] = next_rows
                candidate_body['cost_schedule_head_v1'] = next_rows[-1]['row_hash']
                candidate_body['cost_schedule_marker_v1'] = True
                # Validate candidate schedule before computing cost_inputs_v1 and persisting.
                provisional_inputs = _cost_inputs_row(settings if immediate and current_pending is None else current_active)
                candidate_body['cost_inputs_v1'] = provisional_inputs
                new_base, _ = _parse_cost_inputs(candidate_body)
                new_timeline, new_error, _ = _parse_schedule(candidate_body, new_base, True)
                if new_error or new_timeline is None:
                    raise DomainError('fee_schedule_invalid', 'generated fee schedule failed verification')
                self.store.save(candidate_body)
                active_now = new_timeline.entry_for(today)
                return FeeScheduleSnapshot(
                    active=_settings_from_entry(active_now),
                    pending=_pending_view(new_timeline.pending_after(today)),
                    timeline=new_timeline,
                    error_code='',
                    rate_changed_today=new_timeline.rate_changed_on(today),
                    has_persisted_costs=True,
                )

            # An expiry-only edit preserves any pending fee change.
            body = dict(body)
            body['key_expiry_dates_v1'] = dates
            if timeline is None:
                _record_version(versions, settings)
                body['cost_inputs_v1'] = _cost_inputs_row(settings)
                body['cost_versions_v1'] = versions
            self.store.save(body)
            return FeeScheduleSnapshot(
                active=current_active,
                pending=_pending_view(current_pending),
                timeline=timeline,
                error_code='',
                rate_changed_today=timeline.rate_changed_on(today) if timeline is not None else False,
                has_persisted_costs=has_inputs,
            )

    def cancel_pending_fee(self, *, today: date, schedule_expected: bool = False) -> FeeScheduleSnapshot:
        """Append a CANCEL row before the pending fee takes effect; one atomic replace."""
        trading_date(today)
        with self._lock:
            try:
                body = self.store.load()
                base_settings, has_inputs = _parse_cost_inputs(body)
            except DomainError as error:
                if error.code in ('settings_unavailable', 'validation_failed'):
                    raise DomainError('fee_schedule_invalid', 'fee schedule invalid; original preserved') from None
                raise
            if type(body.get('cost_versions_v1', {})) is not dict:
                raise DomainError('fee_schedule_invalid', 'fee schedule invalid; original preserved')
            timeline, error_code, raw_rows = _parse_schedule(body, base_settings, has_inputs)
            if not error_code and timeline is None and schedule_expected:
                error_code = 'fee_schedule_invalid'
            if error_code:
                raise DomainError(error_code, 'fee schedule invalid; original preserved')
            if timeline is None:
                raise DomainError('fee_no_pending_change', 'no pending fee change to cancel')
            if today < timeline.entries[-1].recorded_day:
                raise DomainError('fee_schedule_invalid', 'clock precedes recorded fee schedule')
            pending = timeline.pending_after(today)
            if pending is None:
                raise DomainError('fee_no_pending_change', 'no pending fee change to cancel')
            active_now = timeline.entry_for(today)
            if active_now is None:
                raise DomainError('fee_schedule_invalid', 'no active fee entry for today')
            next_rows = list(raw_rows)
            cancel_row = _make_cancel_row(len(next_rows) + 1, pending.effective_day, today, pending.seq, next_rows[-1]['row_hash'])
            next_rows.append(cancel_row)
            candidate_body = dict(body)
            candidate_body['cost_schedule_v1'] = next_rows
            candidate_body['cost_schedule_head_v1'] = cancel_row['row_hash']
            candidate_body['cost_schedule_marker_v1'] = True
            candidate_body['cost_inputs_v1'] = _cost_inputs_row(_settings_from_entry(active_now))
            new_base, _ = _parse_cost_inputs(candidate_body)
            new_timeline, new_error, _ = _parse_schedule(candidate_body, new_base, True)
            if new_error or new_timeline is None:
                raise DomainError('fee_schedule_invalid', 'cancelled fee schedule failed verification')
            self.store.save(candidate_body)
            return FeeScheduleSnapshot(
                active=_settings_from_entry(active_now),
                pending=None,
                timeline=new_timeline,
                error_code='',
                rate_changed_today=new_timeline.rate_changed_on(today),
                has_persisted_costs=True,
            )

    def key_expiry(self, key_ref: str) -> date | None:
        identity(key_ref, 'key reference')
        if not _secret_reference(key_ref, 'broker'):
            raise DomainError('validation_failed', 'broker key reference required')
        with self._lock:
            dates = self.store.load().get('key_expiry_dates_v1', {})
        if type(dates) is not dict:
            raise DomainError('validation_failed', 'expiry settings invalid; original preserved')
        value = dates.get(key_ref)
        try:
            return date.fromisoformat(value) if value is not None else None
        except (ValueError, TypeError):
            raise DomainError('validation_failed', 'expiry date invalid; original preserved') from None

    def set_key_expiry(self, key_ref: str, expires_on: date | None) -> None:
        identity(key_ref, 'key reference')
        if not _secret_reference(key_ref, 'broker'):
            raise DomainError('validation_failed', 'broker key reference required')
        if expires_on is not None and type(expires_on) is not date:
            raise DomainError('validation_failed', 'expiry date required')
        with self._lock:
            body = self.store.load()
            saved_dates = body.get('key_expiry_dates_v1', {})
            if type(saved_dates) is not dict:
                raise DomainError('validation_failed', 'expiry settings invalid; original preserved')
            dates = dict(saved_dates)
            dates[key_ref] = expires_on.isoformat() if expires_on else None
            body['key_expiry_dates_v1'] = dates
            self.store.save(body)

    def key_status(self, key_ref, today):
        return key_expiry_status(self.key_expiry(key_ref), today)

    def pre_open(self, calendar, today, key_ref, *, expiries_path=None, futures_required=True):
        return maintenance_check(
            calendar, today, expires_on=self.key_expiry(key_ref), expiries=official_expiries(expiries_path), futures_required=futures_required
        )
