"""Strategy management and research navigation over the existing command port."""

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import QLabel

from desktop_app.features.trading.labels import policy_label
from desktop_app.features.trading.research_model_view import (
    is_research_model_view,
    research_model_activate_summary,
    research_model_decision_text,
    research_model_simulation_tooltip,
)
from desktop_app.features.trading.strategy_actions import DISABLE_UNDER_MORE, KNOWN_STATES
from desktop_app.features.trading.widgets import selected_id
from desktop_app.features.trading.wizard import stock_sale_summary, value_index
from desktop_app.features.trading.strategy_explain import explain_prompt
from desktop_app.features.trading.strategy_research_feedback import StrategyResearchFeedback, research_summary_text
from desktop_app.strings.catalog import ui_text
from quantlab.trading.application.contracts import UiAction
from quantlab.trading.domain.models import Environment


def recent_signal_text(code):
    return ui_text('u3.entry_signal') if code == 'ENTRY' else ui_text('u3.no_signal') if not code else ui_text('watch.unknown')


_MODEL_INFORMATIONAL_CODES = frozenset(
    {
        'research_model_data_missing',
        'strategy_settlement_day',
        'research_model_size_zero',
        'research_model_margin_insufficient',
        'research_model_session_incomplete',
    }
)


def strategy_block_reason(strategy, error_texts):
    if strategy.expiry_conflict is not None:
        broker, official = strategy.expiry_conflict
        return ui_text('m2.maintenance.expiry_mismatch').format(strategy.resolved_instrument_id, broker.isoformat(), official.isoformat())
    if strategy.entry_block_code and not (is_research_model_view(strategy) and strategy.entry_block_code in _MODEL_INFORMATIONAL_CODES):
        return ' '.join(error_texts[strategy.entry_block_code]) if strategy.entry_block_code in error_texts else ui_text('u3.research_needed')
    if strategy.state not in ('RESEARCHED', 'DISABLED', 'ACTIVE') or strategy.evidence in (
        '',
        'NONE',
        'UNRESEARCHED',
        error_texts.get('strategy_evidence_stale', ('', ''))[0],
    ):
        return ui_text('u3.research_needed')
    return ''


class StrategyControls:
    def __init__(self, window, layout, research_layout):
        self.window = window
        self.filled_versions = set()
        self.details = QLabel()
        self.details.setObjectName('strategy_selection_details')
        self.details.setTextFormat(Qt.TextFormat.PlainText)
        self.details.setWordWrap(True)
        layout.addWidget(self.details)
        self.research_details = QLabel()
        self.research_details.setObjectName('strategy_research_details')
        self.research_details.setTextFormat(Qt.TextFormat.PlainText)
        self.research_details.setWordWrap(True)
        research_layout.insertWidget(0, self.research_details)
        self.research_feedback = StrategyResearchFeedback(window, research_layout) if window.research_status_factory is not None else None
        window.strategies.itemSelectionChanged.connect(lambda: self.render(window.state))
        window.version_button.setText(ui_text('u3.revise'))
        window.version_button.setAccessibleName(ui_text('u3.revise'))
        window.new_strategy_button.setProperty('role', 'primary')
        window.deploy_button.setText(ui_text('u3.activate'))
        window.deploy_button.setAccessibleName(ui_text('u3.activate'))
        # A failed reading of the engine repaints no page, so the actions watch for it.
        self.reachable = True
        self.watch = QTimer(window)
        self.watch.setInterval(500)
        self.watch.timeout.connect(self.follow_engine)
        self.watch.start()

    def follow_engine(self):
        if self.window._engine_reachable != self.reachable:
            self.render(self.window.state)

    def selected(self, state=None):
        state = state or self.window.state
        identity = selected_id(self.window.strategies)
        return next((item for item in state.strategies if f'{item.strategy_id}:{item.version}' == identity), None)

    def ask_ai(self):
        """Open the assistant; with a strategy selected, prefill (never send) a question about it."""
        strategy = self.selected()
        if strategy is None:
            self.window.legacy_requested.emit('assistant')
        else:
            self.window.assistant_prompt_requested.emit(explain_prompt(self.window.state, strategy))

    @staticmethod
    def stamp(state):
        return state.context_id, state.context_epoch, state.environment, state.account_ref, state.version

    def render(self, state):
        if self.research_feedback is not None:
            self.research_feedback.render(state)
        sim_only = state.environment is Environment.BROKER_SIMULATION
        self.window.research_model_create.setEnabled(sim_only)
        self.window.research_model_create.setToolTip('' if sim_only else research_model_simulation_tooltip(self.window.strategy_error_texts))
        strategy = self.selected(state)
        is_model = is_research_model_view(strategy)
        if strategy is None:
            self.details.setText(ui_text('v2.select_strategy'))
            self.research_details.setText(ui_text('v2.select_strategy'))
        else:
            reason = strategy_block_reason(strategy, self.window.strategy_error_texts)
            signal_text = research_model_decision_text(strategy, state) if is_model else recent_signal_text(strategy.recent_signal)
            extra_reason = '' if (is_model and reason == signal_text) else reason
            self.details.setText(
                ui_text('u3.selection_details').format(strategy.name, strategy.version, self.window._environment_label(strategy.environment), signal_text)
                + ('\n' + extra_reason if extra_reason else '')
            )
            model_summary = research_summary_text(strategy)
            self.research_details.setText(self.details.text() + ('\n' + model_summary if model_summary else '') + '\n' + ui_text('u3.research_scope'))
        # Nothing that relies on what the list shows may start while the engine cannot be read; disabling stays possible.
        self.reachable = self.window._engine_reachable
        known = strategy is None or strategy.state in KNOWN_STATES
        current = strategy is not None and self.reachable
        for control in (self.window.version_button, self.window.clone_strategy_button):
            control.setEnabled(current)
        self.window.disable_strategy_button.setEnabled(strategy is not None)
        self.window.more_disable_strategy_button.setEnabled(strategy is not None)
        self.window.version_button.setToolTip(research_model_simulation_tooltip(self.window.strategy_error_texts) if is_model and not sim_only else '')
        if is_model and not sim_only:
            self.window.version_button.setEnabled(False)
        has_fills = strategy is not None and (
            (state.context_id, selected_id(self.window.strategies)) in self.filled_versions
            or any((item.strategy_id, item.strategy_version) == (strategy.strategy_id, strategy.version) for item in state.positions)
        )
        self.window.delete_strategy_button.setEnabled(current and not has_fills)
        self.window.delete_strategy_button.setToolTip(ui_text('u3.delete_warning'))
        deploy_reason = (
            ui_text('m2t.orders_disabled')
            if state.environment is Environment.LIVE
            else research_model_simulation_tooltip(self.window.strategy_error_texts)
            if is_model and not sim_only
            else strategy_block_reason(strategy, self.window.strategy_error_texts)
            if strategy
            else ui_text('v2.select_strategy')
        )
        self.window.deploy_button.setEnabled(
            current
            and known
            and state.environment is not Environment.LIVE
            and (not is_model or sim_only)
            and not strategy_block_reason(strategy, self.window.strategy_error_texts)
        )
        self.window.deploy_button.setToolTip(deploy_reason)
        self.window.go_strategy_research.setEnabled(strategy is not None)
        self.window.strategy_step.setEnabled(state.environment is Environment.LOCAL and self.reachable)
        self.show_actions(strategy, deploy_reason, has_fills)
        self.window.strategy_fit.fit()

    def show_actions(self, strategy, deploy_reason, has_fills):
        """Which of activate and disable is shown, and in words why anything shown cannot run."""
        bar = self.window.strategy_actions
        if strategy is None:
            bar.show_strategy('', '', disable=False, under_more=False, reasons=(), more_reasons=())
            return
        known = strategy.state in KNOWN_STATES
        disable = strategy.state == 'ACTIVE' or not known
        reasons, more_reasons = [], []
        if not self.reachable:
            reasons.append(ui_text('ux2.strategy.unreachable'))
        if not known:
            reasons.append(ui_text('ux2.strategy.unknown_state'))
        elif not disable and self.reachable and not self.window.deploy_button.isEnabled():
            reasons.append(ui_text('ux2.strategy.cannot_activate').format(deploy_reason))
        if self.window.version_button.toolTip():
            more_reasons.append(ui_text('ux2.strategy.cannot_revise').format(self.window.version_button.toolTip()))
        if has_fills:
            # Disabled and retired versions have nothing left to disable.
            more_reasons.append(ui_text('ux2.strategy.kept' if strategy.state in ('DISABLED', 'RETIRED') else 'ux2.strategy.cannot_delete'))
        caption = ui_text('ux2.selection.strategy').format(strategy.name, strategy.version)
        bar.show_strategy(
            f'{strategy.strategy_id}:{strategy.version}',
            caption,
            disable=disable,
            under_more=strategy.state in DISABLE_UNDER_MORE,
            reasons=tuple(reasons),
            more_reasons=tuple(more_reasons),
        )

    def research(self):
        self.window.strategy_tabs.setCurrentIndex(1)
        self.window.research_button.setFocus()

    def manage(self, action):
        strategy = self.selected()
        if strategy is None:
            self.window._feedback(ui_text('v2.select_strategy'))
            return
        identity = f'{strategy.strategy_id}:{strategy.version}'
        if action is UiAction.CLONE_STRATEGY:
            self.window.command(action, identity)
            return
        state = self.window.state
        stamp = self.stamp(state)
        text = ui_text('u3.disable_warning') if action is UiAction.DISABLE_STRATEGY else ui_text('u3.delete_warning')
        text = ui_text('m2m.confirm_scope').format(strategy.account_ref, strategy.name + '\n' + text)
        if not self.window._confirm(text):
            return
        if self.stamp(self.window.state) != stamp or selected_id(self.window.strategies) != identity:
            self.window._feedback(ui_text('v2.state_conflict'))
            return
        self.window.command(action, identity)

    def activate(self):
        strategy = self.selected()
        if strategy is None:
            self.window._feedback(ui_text('v2.select_strategy'))
            return
        if self.window.state.environment is Environment.LIVE:
            self.window._feedback(ui_text('m2t.orders_disabled'))
            return
        if is_research_model_view(strategy) and self.window.state.environment is not Environment.BROKER_SIMULATION:
            self.window._feedback(research_model_simulation_tooltip(self.window.strategy_error_texts))
            return
        if strategy.allocation <= 0:
            self.window._feedback(ui_text('v2.strategy_config_missing'))
            return
        reason = strategy_block_reason(strategy, self.window.strategy_error_texts)
        if reason:
            self.window._feedback(reason)
            return
        state = self.window.state
        stamp, identity = self.stamp(state), f'{strategy.strategy_id}:{strategy.version}'
        if is_research_model_view(strategy):
            text = research_model_activate_summary(strategy)
        else:
            text = ui_text('v2.deploy_summary').format(
                strategy.name,
                strategy.version,
                self.window._environment_label(strategy.environment),
                strategy.account_ref,
                strategy.instrument_id,
                policy_label(strategy.policy_label),
                strategy.allocation,
                strategy.risk_fraction * 100,
            )
            text += '\n' + ui_text('v2.expiry_summary').format(
                ui_text('v2.expiry_roll' if strategy.expiry_action == 'ROLL' else 'v2.expiry_exit'), strategy.roll_contract_id or ui_text('v2.no_roll_target')
            )
            params = strategy.parameters
            text += stock_sale_summary(
                state,
                strategy.market,
                strategy.holding_kind,
                strategy.max_days,
                params is not None and params.stock_intraday_enabled and params.stock_intraday_confirmed,
            )
        if not self.window._confirm(text):
            return
        if self.stamp(self.window.state) != stamp or selected_id(self.window.strategies) != identity:
            self.window._feedback(ui_text('v2.state_conflict'))
            return
        self.window.command(UiAction.DEPLOY, identity)

    def received(self, command, state, receipt):
        if command is not None and command.action is UiAction.DELETE_STRATEGY and receipt is not None and receipt.code == 'strategy_has_fills':
            self.filled_versions.add((state.context_id, command.target_id))
            self.render(self.window.state)

    def restore(self, wizard, strategy):
        wizard.policy.setCurrentIndex(wizard.policy.findData(strategy.holding_kind))
        if strategy.parameters is not None:
            parameters = strategy.parameters
            from PySide6.QtCore import QSignalBlocker

            with QSignalBlocker(wizard.options.stock_intraday):
                wizard.options.stock_intraday.setChecked(parameters.stock_intraday_enabled)
            wizard.options.stock_confirmed = parameters.stock_intraday_confirmed
            wizard.options.refresh_markets()
            wizard.options.interval.setCurrentIndex(wizard.options.interval.findData(parameters.bar_interval))
            wizard.options.stop.setText(str(parameters.stop_fraction * 100))
            wizard.options.entry_amount.setText(str(parameters.entry_amount))
            wizard.options.contracts.setValue(parameters.contracts)
            wizard.options.instrument_rule.setCurrentIndex(wizard.options.instrument_rule.findData(parameters.instrument_rule))
        wizard.market.setCurrentIndex(wizard.market.findData(strategy.market))
        wizard.instrument.setCurrentIndex(wizard.instrument.findData(strategy.resolved_instrument_id or strategy.instrument_id))
        wizard.account.setCurrentIndex(wizard.account.findData(strategy.account_ref))
        minimum, maximum = strategy.policy_label.split(':')[1].split('-')
        wizard.minimum.setValue(int(minimum))
        wizard.maximum.setValue(int(maximum))
        wizard.name.setText(strategy.name)
        wizard.allocation.setText(str(strategy.allocation))
        wizard.saved_risk = strategy.risk_fraction
        wizard.risk.setCurrentIndex(value_index(wizard.risk, strategy.risk_fraction))
        wizard.expiry_action.setCurrentIndex(wizard.expiry_action.findData(strategy.expiry_action))
        if strategy.expiry_action == 'ROLL':
            wizard.roll_contract.setCurrentIndex(wizard.roll_contract.findData(strategy.roll_contract_id))
        # The View does not include the original direction/rule form. Ask for
        # explicit choices in the wizard instead of silently changing either.
        wizard.direction.setCurrentIndex(-1)
        wizard.rules.setCurrentIndex(-1)
        wizard.error.setText(ui_text('u3.revision_review'))
