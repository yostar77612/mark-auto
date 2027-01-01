"""Generated typed resource bundle; broker finances are never synthesized.

The initial executable catalogue is ordinary cash security 2330 and the nearest
actual TMF contract. Other M1 watch symbols remain searchable/displayable. Fees
are explicit estimates; TMF margin is an exchange reference, not broker funds.
"""

from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from quantlab.trading.adapters.shioaji.sdk import InstrumentBinding, sdk_decimal, sdk_text, sdk_value
from quantlab.trading.adapters.shioaji.account_discovery import DiscoveredAccount
from quantlab.trading.adapters.shioaji.stock_grid import CLASSIFICATIONS
from quantlab.trading.application.context import Catalog
from quantlab.trading.application.research import BROKER_GENERATED_SPEC_VERSION
from quantlab.trading.application.fee_timeline import FeeTimeline
from quantlab.trading.domain.costs import DEFAULT_MXF_FEE_PER_CONTRACT, FeeSchedule
from quantlab.trading.domain.calendar import TradingCalendar
from quantlab.trading.domain.models import CapabilitySnapshot, InstrumentSpec, Market, QuantityUnit
from quantlab.trading.domain.strategy import INDEX_FUTURE_PRODUCTS
from quantlab.trading.domain.validation import DomainError
from .sinopac_calendar import built_in_calendar, CALENDAR_ID
from .sinopac_classification import load_classification


@dataclass(frozen=True)
class ContractPriceLimits:
    instrument_id: str
    lower: Decimal
    upper: Decimal
    observed_at: datetime
    source: str = 'shioaji-1.7.9-ContractV2-info-daily-limits'


@dataclass(frozen=True)
class SinopacResources:
    catalog: Catalog
    bindings: tuple[InstrumentBinding, ...]
    calendar: TradingCalendar
    fees: FeeSchedule
    accounts: tuple[DiscoveredAccount, ...]
    capabilities: tuple[CapabilitySnapshot, ...]
    limits: tuple[ContractPriceLimits, ...]
    margin_source: str = 'exchange-TAIFEX-TMF-initial-35050-TWD-20260812-observed-20261101'
    fee_source: str = 'application-fee-estimate-v1-not-broker-billing'
    mxf_fee_per_contract: Decimal = DEFAULT_MXF_FEE_PER_CONTRACT
    fee_timeline: FeeTimeline | None = None


def _classification(known, code, exchange, now):
    """The announcement is made once a day, while the broker facts beside it are renewed every five minutes.

    One reading serves its day. It also serves while the site cannot be read, as long as validate_stock_grid accepts it
    (seven days): a running engine must not lose its protective exits to a public web page. An announcement that contradicts
    the approved classes ends the older reading for good.
    """
    key, taipei = (code, exchange), ZoneInfo('Asia/Taipei')
    last = known.get(key)
    if last is not None and not timedelta(0) <= now - last.as_of <= timedelta(days=7):  # also one made before the clock was put back
        last = None
    if last is not None and last.as_of.astimezone(taipei).date() == now.astimezone(taipei).date():
        return last
    try:
        known[key] = load_classification(code, exchange, now)
    except DomainError as error:
        if error.code != 'classification_unavailable':
            known.pop(key, None)
            raise
        if last is None:
            raise
        return last
    return known[key]


def _stock_binding(facade, now, known):
    base = facade.contracts.get('2330')
    info = facade.contracts.info(base)
    exchange = sdk_text(sdk_value(base, 'exchange'))
    if exchange not in ('TSE', 'OTC') or sdk_text(sdk_value(info, 'currency')) != 'TWD' or getattr(info, 'trading_suspended', None) is not False:
        raise DomainError('instrument_unresolved', 'stock currency/exchange/trading status unavailable')
    evidence = _classification(known, '2330', exchange, now)
    _, rule, bands = CLASSIFICATIONS[evidence.product_class]
    lot = sdk_decimal(sdk_value(info, 'unit'), 'stock lot')
    if lot <= 0 or lot != lot.to_integral_value():
        raise DomainError('instrument_unresolved', 'stock lot size unavailable')
    spec = InstrumentSpec(
        'TWSE:2330' if exchange == 'TSE' else 'TPEX:2330',
        Market.STOCK,
        'TWD',
        QuantityUnit.SHARE,
        int(lot),
        Decimal(1),
        bands[0].tick,
        '2330',
        BROKER_GENERATED_SPEC_VERSION,
        'shioaji-ContractV2-and-public-ISIN',
        now,
        exchange=exchange,
        tick_rule_id=rule,
        calendar_id=CALENDAR_ID,
        price_bands=bands,
    )
    return InstrumentBinding(spec, '2330', evidence), info


def _future_binding(facade, now, offset=0, *, root='TMF', contracts=None):
    product = INDEX_FUTURE_PRODUCTS.get(root)
    if product is None:
        raise DomainError('instrument_unresolved', f'unsupported futures product {root}')
    candidates = []
    source = facade.execution_contracts('FUT') if contracts is None else contracts
    for base in source:
        code = sdk_text(sdk_value(base, 'code'))
        if not code.startswith(root) or code.endswith(('R1', 'R2')):
            continue
        info = facade.contracts.info(base)
        if sdk_text(sdk_value(info, 'root')) == root and sdk_value(info, 'delivery_date') >= now.astimezone(ZoneInfo('Asia/Taipei')).date():
            candidates.append((sdk_value(info, 'delivery_date'), code, info))
    if len(candidates) <= offset:
        raise DomainError('instrument_unresolved', f'actual unexpired {root} contract unavailable')
    _, code, info = sorted(candidates, key=lambda item: (item[0], item[1]))[offset]
    if sdk_text(sdk_value(info, 'exchange')) != product.exchange or sdk_decimal(sdk_value(info, 'multiplier'), f'{root} multiplier') != product.multiplier:
        raise DomainError('instrument_unresolved', f'{root} identity or multiplier mismatch')
    basis = sdk_text(sdk_value(info, 'tick_basis'))
    bands = facade.contracts.tick_bands(info) if basis == 'price' else ()
    if basis not in ('fixed', 'price') or basis == 'fixed' and sdk_value(info, 'tick_rule') is not None:
        raise DomainError('instrument_unresolved', f'{root} tick evidence unavailable')
    tick = bands[0].tick if bands else sdk_decimal(sdk_value(info, 'tick'), f'{root} tick')
    month = sdk_text(sdk_value(info, 'delivery_month'))
    spec = InstrumentSpec(
        f'{root}:{month}',
        Market.INDEX_FUTURE,
        'TWD',
        QuantityUnit.CONTRACT,
        1,
        product.multiplier,
        tick,
        root,
        BROKER_GENERATED_SPEC_VERSION,
        f'shioaji-ContractV2-{root}',
        now,
        expiry=sdk_value(info, 'delivery_date'),
        margin=product.exchange_reference_margin,
        exchange=product.exchange,
        delivery_month=month,
        tick_rule_id=sdk_text(sdk_value(info, 'tick_rule')) if bands else f'fixed-{root}-v1',
        calendar_id=CALENDAR_ID,
        price_bands=bands,
    )
    return InstrumentBinding(spec, code), info


def _optional_future_bindings(facade, now, *, root, include_next, contracts):
    """Fail-closed optional secondary futures binding (e.g. MXF) without affecting TMF."""
    try:
        pairs = (_future_binding(facade, now, 0, root=root, contracts=contracts),)
        if include_next:
            pairs = (*pairs, _future_binding(facade, now, 1, root=root, contracts=contracts))
        return pairs
    except Exception:
        return ()


def generated_resources(owner, account_ref, *, include_next=False):
    account = next((item for item in owner.accounts if item.alias == account_ref), None)
    if account is None:
        raise DomainError('capability_missing', 'discovered account required')
    now, facade = owner.clock.now(), owner.shared.facade
    if account.market is Market.STOCK:
        pairs = (_stock_binding(facade, now, owner.classifications),)
    else:
        contracts = tuple(facade.execution_contracts('FUT'))
        pairs = (_future_binding(facade, now, 0, root='TMF', contracts=contracts),)
        if include_next:
            pairs = (*pairs, _future_binding(facade, now, 1, root='TMF', contracts=contracts))
        pairs = (*pairs, *_optional_future_bindings(facade, now, root='MXF', include_next=include_next, contracts=contracts))
    fee_timeline = None
    schedule_state = getattr(getattr(owner, 'maintenance', None), 'schedule_state', None)
    if callable(schedule_state):
        try:
            today = now.astimezone(ZoneInfo('Asia/Taipei')).date()
            expected = bool(getattr(owner, 'fee_schedule_expected', False))
            try:
                fee_timeline = schedule_state(today, schedule_expected=expected).timeline
            except TypeError:
                fee_timeline = schedule_state(today).timeline
        except DomainError:
            fee_timeline = None
    discount = owner.configuration.fee_discount
    mxf_fee = owner.configuration.mxf_fee_per_contract
    fees = FeeSchedule.taiwan(
        discount=discount,
        minimum_fee=owner.configuration.minimum_fee,
        futures_fee_per_contract=owner.configuration.tmf_fee_per_contract,
    )
    limits = ()
    for current, current_info in pairs:
        lower, upper = getattr(current_info, 'limit_down', None), getattr(current_info, 'limit_up', None)
        if lower is not None and upper is not None:
            low, high = sdk_decimal(lower, 'daily lower limit'), sdk_decimal(upper, 'daily upper limit')
            if 0 < low < high:
                limits = (*limits, ContractPriceLimits(current.spec.instrument_id, low, high, now))
    capability = CapabilitySnapshot(
        account.alias,
        owner.configuration.environment,
        frozenset((account.market,)),
        False,
        False,
        False,
        owner.query_ready,
        False,
        'authenticated-account-query-readonly',
        now,
        now + timedelta(minutes=5),
        'sinopac-generated-v1',
    )
    bindings = tuple(current for current, _ in pairs)
    return SinopacResources(
        Catalog(tuple(current.spec for current in bindings)),
        bindings,
        built_in_calendar(),
        fees,
        (account,),
        (capability,),
        limits,
        mxf_fee_per_contract=mxf_fee,
        fee_timeline=fee_timeline,
    )
