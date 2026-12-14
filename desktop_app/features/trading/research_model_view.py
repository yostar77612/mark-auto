"""Pure presentation helpers for M8-B research-model strategies (ES10/ES18); no I/O or engine access."""

from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

from desktop_app.strings.catalog import ui_text
from quantlab.trading.application.contracts import StrategyView, UiState

_EXIT_REASON_KEYS = {
    'rule_exit': 'research_model.exit_rule_exit',
    'max_hold': 'research_model.exit_max_hold',
    'model_flat': 'research_model.exit_model_flat',
}


def research_model_id(strategy: StrategyView | None) -> str:
    if strategy is None or strategy.parameters is None:
        return ''
    return getattr(strategy.parameters, 'research_model', '') or ''


def is_research_model_view(strategy: StrategyView | None) -> bool:
    return bool(research_model_id(strategy))


def research_model_record_text(model_id: str) -> str:
    return ui_text('research_model.record_es18' if model_id == 'ES18' else 'research_model.record_es10')


def research_model_description(model_id: str) -> str:
    desc = ui_text('research_model.model_es18_desc' if model_id == 'ES18' else 'research_model.model_es10_desc')
    return ui_text('research_model.model_desc_with_record').format(desc, research_model_record_text(model_id))


def research_model_default_name(model_id: str) -> str:
    return ui_text('research_model.default_name_es18' if model_id == 'ES18' else 'research_model.default_name_es10')


def research_model_instrument_label() -> str:
    return ui_text('research_model.instrument_label')


def research_model_policy_label(strategy: StrategyView) -> str:
    return ui_text('research_model.policy_label').format(research_model_id(strategy))


def research_model_simulation_tooltip(error_texts: dict | None = None) -> str:
    if error_texts and 'research_model_simulation_only' in error_texts:
        return ' '.join(error_texts['research_model_simulation_only'])
    return ui_text('research_model.simulation_only_hint')


def _format_int(value: Decimal) -> str:
    rounded = value.quantize(Decimal('1'), rounding=ROUND_HALF_UP)
    if rounded == 0:
        return '0'
    return f'-{abs(rounded):,}' if rounded < 0 else f'{rounded:,}'


def _format_signed_money(text: str) -> str:
    try:
        value = Decimal(text).quantize(Decimal('1'), rounding=ROUND_HALF_UP)
    except InvalidOperation:
        return text
    if value > 0:
        return f'+{value:,}'
    if value < 0:
        return f'-{abs(value):,}'
    return '0'


def _format_unsigned_money(text: str) -> str:
    try:
        value = abs(Decimal(text).quantize(Decimal('1'), rounding=ROUND_HALF_UP))
    except InvalidOperation:
        return text
    return f'{value:,}'


def _latest_intent(strategy: StrategyView, state: UiState | None):
    if state is None:
        return None
    key = (strategy.strategy_id, strategy.version)
    return next((row for row in reversed(state.automatic.daily_intents) if (row.strategy_id, row.version) == key), None)


def _reference_price(strategy: StrategyView, state: UiState | None) -> Decimal | None:
    if state is None:
        return None
    target_id = strategy.resolved_instrument_id or strategy.instrument_id
    market = next((m for m in state.markets if m.instrument_id == target_id and m.price is not None), None)
    return market.price if market is not None else None


def research_model_reason_text(code: str) -> str:
    if code == 'research_model_data_missing':
        return ui_text('research_model.reason_data_missing')
    if code == 'strategy_settlement_day':
        return ui_text('research_model.reason_settlement_day')
    if code == 'research_model_size_zero':
        return ui_text('research_model.reason_size_zero')
    return ''


def research_model_decision_text(strategy: StrategyView, state: UiState | None = None) -> str:
    """Plain-Chinese summary of the model's latest decision or non-action reason."""
    if strategy.state != 'ACTIVE':
        return ui_text('u3.no_signal')
    reason = research_model_reason_text(strategy.model_notice_code)
    if reason:
        return reason
    intent = _latest_intent(strategy, state)
    if intent is not None and intent.code == 'research_model_size_zero':
        return ui_text('research_model.reason_size_zero')
    signal = strategy.recent_signal or ''
    reason = research_model_reason_text(signal)
    if reason:
        return reason
    if signal in ('ENTER:BUY', 'ENTER:SELL'):
        is_buy = signal == 'ENTER:BUY'
        direction = ui_text('research_model.dir_long' if is_buy else 'research_model.dir_short')
        stop_pts = intent.stop_points if intent is not None and intent.action == 'ENTRY' and intent.stop_points is not None else None
        if stop_pts is not None:
            ref_price = _reference_price(strategy, state)
            if ref_price is not None:
                est_stop = ref_price - stop_pts if is_buy else ref_price + stop_pts
                return ui_text('research_model.decision_enter_stop_price').format(direction, _format_int(est_stop))
            return ui_text('research_model.decision_enter_stop_pts').format(direction, _format_int(stop_pts))
        return ui_text('research_model.decision_enter').format(direction)
    if signal == 'HOLD':
        return ui_text('research_model.decision_hold')
    if signal.startswith('EXIT:'):
        raw_reason = signal.split(':', 1)[1]
        label_key = _EXIT_REASON_KEYS.get(raw_reason)
        reason_label = ui_text(label_key) if label_key else raw_reason
        return ui_text('research_model.decision_exit').format(reason_label)
    if signal == 'NONE':
        return ui_text('research_model.decision_none')
    return ui_text('u3.no_signal')


def research_model_activate_summary(strategy: StrategyView) -> str:
    model_id = research_model_id(strategy)
    contracts = strategy.parameters.contracts if strategy.parameters is not None else 1
    return ui_text('research_model.activate_confirm').format(
        model_id,
        strategy.name,
        strategy.version,
        strategy.account_ref,
        _format_int(strategy.allocation),
        contracts,
        research_model_record_text(model_id),
    )


def research_model_research_summary_lines(strategy: StrategyView) -> str:
    """Format persisted research stats + frozen model record sentence for the Research tab."""
    model_id = research_model_id(strategy)
    lines: list[str] = []
    if strategy.research_summary:
        parts = strategy.research_summary.split('|')
        if len(parts) == 4:
            trades, net_pnl, drawdown, period = parts
            lines.append(
                ui_text('research_model.research_result').format(
                    trades,
                    _format_signed_money(net_pnl),
                    _format_unsigned_money(drawdown),
                    period or ui_text('watch.unknown'),
                )
            )
    if model_id:
        lines.append(ui_text('research_model.research_record_line').format(research_model_record_text(model_id)))
    return '\n'.join(lines)
