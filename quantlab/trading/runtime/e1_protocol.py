"""Versioned, prospective single-candidate E1 contract, owned by the host.

A fresh registry or a source label is never proof that historical data was unseen.
Only a plan committed before every planned observation can be evaluated here.
"""

from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo
import hashlib
from pathlib import Path
import re

from quantlab.configuration import config_from_json
from quantlab.core import BacktestConfig, canonical_json, content_hash, to_dict, validate_contract
from quantlab.data import SessionCalendar
from quantlab.strict_json import loads
from quantlab.trading.domain.validation import DomainError, identity
from quantlab.trading.domain.automatic_calendar import TMF_OPEN, TMF_CLOSE, TMF_EXPIRY_CLOSE
from quantlab.trading.runtime.v1_signal_source import canonical_spec_json, spec_fingerprint, validated_spec
from quantlab.value_bounds import _bounded_value

PROTOCOL = 'm3-prospective-e1-v1'
SOURCE_URL = 'https://openapi.taifex.com.tw/v1/DailyMarketReportFut'
# Minute plans read the official per-trading-date tick archives that this page links.
TICK_SOURCE_URL = 'https://www.taifex.com.tw/cht/3/futPrevious30DaysSalesData'
INTERVAL_MINUTES = {'1m': 1, '5m': 5}
POLICY = {
    'version': 'm3-e1-policy-v4',
    'candidate_count': 1,
    'selection': 'frozen_before_first_observation',
    'returns': 'net_daily_returns_including_flat_days',
    'session_scope': 'TMF_official_full_day_only',
    'warmup': 'independent_flat_start_no_earlier_data',
    'bootstrap_draws': 5000,
    'bootstrap_seed': 20261021,
    'alpha': '0.05',
    'inference': 'all_of_student_t_iid_bootstrap_newey_west_t_circular_block_bootstrap',
    'required_verdict': 'statistical_edge',
    # About six months of TMF full-day sessions, so one regime cannot carry the verdict alone.
    'minimum_observations': 120,
    'minimum_closed_trades': 30,
    'regime_check': 'both_chronological_halves_compound_positive',
    'holdout_scope': 'product_all_delivery_months',
    # The interval of the data is the interval that may later be traded: '1d' qualifies no
    # execution interval, '1m' and '5m' qualify only themselves (candidate_intake).
    'dataset_intervals': ['1d', '1m', '5m'],
    'minute_data': 'official_ticks_day_session_complete_grid_never_filled_expiry_day_excluded',
    'max_minute_sessions': 260,
    'max_capture_sessions': 8,
    'max_bars': 10000,
    'max_runtime_seconds': 900,
    'worker_memory_mb': 512,
    'max_ipc_bytes': 16384,
}
SOURCE_FILES = (
    'core.py',
    'research.py',
    'backtest.py',
    'strategies.py',
    'data.py',
    'downloads.py',
    'significance.py',
    'verdict.py',
    'trading/domain/automatic_calendar.py',
    'trading/domain/signal_strategy.py',
    'trading/domain/validation.py',
    'trading/domain/promotion.py',
    'trading/domain/models.py',
    'configuration.py',
    'strict_json.py',
    'value_bounds.py',
    'windows_paths.py',
    'trading/runtime/v1_signal_source.py',
    'trading/runtime/e1_protocol.py',
    'trading/runtime/e1_store.py',
    'trading/runtime/e1_source.py',
    'trading/runtime/e1_qualification.py',
    'trading/runtime/e1_reader.py',
)
PLAN_KEYS = {
    'protocol',
    'created_at',
    'workspace',
    'registry',
    'campaign_ref',
    'contract_id',
    'spec_json',
    'candidate_fingerprint',
    'strategy_hash',
    'calendar',
    'config',
    'source_digest',
    'source_url',
    'dataset_family',
    'dataset_interval',
    'evidence_mode',
    'policy',
}


def refuse():
    raise DomainError('candidate_unavailable')


def utc_now():
    return datetime.now(timezone.utc)


def timestamp(value):
    if type(value) is not str or len(value) > 40:
        refuse()
    try:
        result = datetime.fromisoformat(value.replace('Z', '+00:00'))
    except ValueError:
        refuse()
    if result.utcoffset() is None or result.utcoffset().total_seconds() != 0:
        refuse()
    return result


def text_time(value):
    if not isinstance(value, datetime) or value.utcoffset() is None or value.utcoffset().total_seconds() != 0:
        refuse()
    return value.isoformat().replace('+00:00', 'Z')


def coverage_time(value):
    return value.strftime('%Y-%m-%dT%H:%M:%S.%fZ')


def is_hash(value):
    return type(value) is str and re.fullmatch('[a-f0-9]{64}', value) is not None


def source_digest():
    root = Path(__file__).resolve().parents[2]
    return content_hash({name: hashlib.sha256((root / name).read_bytes()).hexdigest() for name in SOURCE_FILES})


def calendar_for(plan):
    value = plan['calendar']
    if type(value) is not dict or set(value) != {'version', 'sessions'} or type(value['sessions']) is not list:
        refuse()
    # Structure only: store paths (load, cancel, mark failed) must still read plans frozen
    # under an older, shorter minimum. The current minimum belongs to validate_plan.
    if not 1 <= len(value['sessions']) <= POLICY['max_bars']:
        refuse()
    calendar = SessionCalendar(value['sessions'], version=value['version'])
    # Exact contract-specific sessions avoid shadowing or inferred holidays/expiry.
    for row in calendar.sessions:
        if row.get('contract_id') != plan['contract_id'] or row.get('closed', False) or row['session'] != 'day':
            refuse()
    if len({(row['trade_date'], row['session']) for row in calendar.sessions}) != len(calendar.sessions):
        refuse()
    return calendar


def source_url_for(interval):
    return SOURCE_URL if interval == '1d' else TICK_SOURCE_URL


def expected_bars(plan, calendar):
    """Bars a complete capture holds: one per daily session, else one per interval step."""
    if plan['dataset_interval'] == '1d':
        return len(calendar.sessions)
    width = timedelta(minutes=INTERVAL_MINUTES[plan['dataset_interval']])
    return sum(int((row['end'] - row['open']) / width) for row in calendar.sessions)


def _validate_minute_window(plan, calendar, config, expiry):
    """Minute evidence replays one continuous series: refuse windows the engine cannot score.

    Every session must accept the closing tick; a daily or roll settlement needs prices that
    cannot exist before the window; the expiry day closes early and the engine refuses an
    open position there without a final settlement, so it never enters a minute window.
    """
    if (
        len(calendar.sessions) > POLICY['max_minute_sessions']
        or any(row.get('include_end') is not True or row['trade_date'] >= expiry for row in calendar.sessions)
        or config.settlement_mode != 'unsettled_pnl'
        or config.settlement_events
        or config.roll_events
    ):
        refuse()


def validate_plan(plan, *, workspace, registry, current_sources=True):
    if type(plan) is not dict or set(plan) != PLAN_KEYS:
        refuse()
    _bounded_value(plan, max_nodes=200000)
    if (
        plan['protocol'] != PROTOCOL
        or plan['policy'] != POLICY
        or plan['dataset_interval'] not in POLICY['dataset_intervals']
        or plan['source_url'] != source_url_for(plan['dataset_interval'])
        or plan['dataset_family'] != 'TMF'
        or plan['evidence_mode'] not in ('production', 'synthetic_validation')
        or plan['workspace'] != str(workspace)
        or plan['registry'] != str(registry)
    ):
        refuse()
    identity(plan['campaign_ref'])
    validate_contract(plan['contract_id'])
    if canonical_spec_json(plan['spec_json']) != plan['spec_json']:
        refuse()
    spec = validated_spec(plan['spec_json'])
    if (
        any(key in spec.parameters for key in ('stop_ticks', 'target_ticks'))
        or type(spec.parameters.get('quantity', 1)) is not int
        or spec.parameters.get('quantity', 1) != 1
    ):
        refuse()
    if (
        spec_fingerprint(plan['spec_json']) != plan['candidate_fingerprint']
        or content_hash(spec) != plan['strategy_hash']
        or not is_hash(plan['source_digest'])
    ):
        refuse()
    if current_sources and (plan['source_digest'] != source_digest() or plan['source_digest'] != RUNTIME_SOURCE_DIGEST):
        refuse()
    calendar = calendar_for(plan)
    # A window shorter than the verdict minimum can never qualify; freezing it would only consume the dates.
    if len(calendar.sessions) < POLICY['minimum_observations']:
        refuse()
    created = timestamp(plan['created_at'])
    if created >= min(row['open'] for row in calendar.sessions) or created > utc_now():
        refuse()
    taipei = ZoneInfo('Asia/Taipei')
    for row in calendar.sessions:
        report_date = date.fromisoformat(row['trade_date'])
        if (
            report_date <= created.astimezone(taipei).date()
            or row['open'].astimezone(taipei).date() != report_date
            or row['end'].astimezone(taipei).date() != report_date
        ):
            refuse()
    config = config_from_json(plan['config'])
    config.__post_init__()
    if canonical_json(config) != canonical_json(plan['config']):
        refuse()
    if plan['contract_id'] not in config.instrument_expiries:
        refuse()
    expiry = config.instrument_expiries[plan['contract_id']]
    for row in calendar.sessions:
        close = TMF_EXPIRY_CLOSE if row['trade_date'] == expiry else TMF_CLOSE
        if row['trade_date'] > expiry or row['open'].astimezone(taipei).time() != TMF_OPEN or row['end'].astimezone(taipei).time() != close:
            refuse()
    if plan['dataset_interval'] != '1d':
        _validate_minute_window(plan, calendar, config, expiry)
    return calendar, config


def make_plan(*, workspace, registry, campaign_ref, contract_id, signal_spec_json, calendar, config, evidence_mode, dataset_interval='1d'):
    if not isinstance(calendar, SessionCalendar) or not isinstance(config, BacktestConfig) or dataset_interval not in POLICY['dataset_intervals']:
        refuse()
    plan = {
        'protocol': PROTOCOL,
        'created_at': text_time(utc_now()),
        'workspace': str(workspace),
        'registry': str(registry),
        'campaign_ref': campaign_ref,
        'contract_id': contract_id,
        'spec_json': canonical_spec_json(signal_spec_json),
        'candidate_fingerprint': spec_fingerprint(signal_spec_json),
        'strategy_hash': content_hash(validated_spec(signal_spec_json)),
        'calendar': {'version': calendar.version, 'sessions': [to_dict(row) for row in calendar.sessions]},
        'config': to_dict(config),
        'source_digest': source_digest(),
        'source_url': source_url_for(dataset_interval),
        'dataset_family': 'TMF',
        'dataset_interval': dataset_interval,
        'evidence_mode': evidence_mode,
        'policy': dict(POLICY),
    }
    validate_plan(plan, workspace=workspace, registry=registry)
    return plan


def decode(text):
    if type(text) is not str or not 0 < len(text.encode('utf-8')) <= 2_000_000:
        refuse()
    value = loads(text)
    if canonical_json(value) != text:
        refuse()
    return value


def reservation_values(reference, plan):
    calendar = calendar_for(plan)
    return (
        content_hash(['e1-reservation', reference]),
        content_hash(['prospective-envelope', reference]),
        reference,
        reference,
        plan['workspace'],
    ), (plan['contract_id'], coverage_time(min(row['open'] for row in calendar.sessions)), coverage_time(max(row['end'] for row in calendar.sessions)))


# An in-place source update cannot relabel already imported code as a new producer.
# Restarting under a reviewed new source version still rejects old receipts.
RUNTIME_SOURCE_DIGEST = source_digest()
