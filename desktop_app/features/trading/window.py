"""Six workspaces backed exclusively by typed Application commands/read models."""

from dataclasses import replace
from decimal import Decimal, InvalidOperation
from functools import partial
from itertools import count
import logging
from queue import Empty, SimpleQueue
from threading import Event, Thread

from PySide6.QtCore import QObject, QTime, QTimer, Qt, Signal
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtWidgets import QApplication, QComboBox, QFileDialog, QInputDialog, QLabel, QMainWindow, QMessageBox, QVBoxLayout

from desktop_app.strings.catalog import ui_text
from quantlab.trading.application.notice_contracts import copy_response_provenance, response_provenance
from quantlab.trading.application.contracts import (
    BrokerSettings,
    ContextNavigationPort,
    ContextNavigationRequest,
    SettingsForm,
    StrategyForm,
    TradingFacade,
    UiAction,
    UiCommand,
    UiReceipt,
    UiState,
)
from quantlab.trading.domain.models import Environment

from desktop_app.features.trading.alert_panel import format_alert_batch
from desktop_app.features.trading.conclusion import engine_status
from desktop_app.features.trading.labels import policy_label, state_label
from desktop_app.features.trading.widgets import fit_available_screen, label, selected_id
from desktop_app.features.trading.rendering import render_tables
from desktop_app.features.trading.workspaces import build
from desktop_app.features.trading.wizard import StrategyWizard, value_index
from desktop_app.features.trading.research_model_dialog import ResearchModelDialog
from desktop_app.features.trading.research_model_view import is_research_model_view, research_model_simulation_tooltip
from desktop_app.features.trading.context_header import install_context_header, refresh_context_header
from desktop_app.features.trading.notice_ui import NoticeDesk
from desktop_app.features.trading.notification_settings import add_notification_settings
from desktop_app.features.trading.trading_page import LIVE_ORDER_ACTIONS, position_quantity, refresh_trading_environment
from desktop_app.features.trading.shell_parts import CloseEngineState, STOP_TITLES, StopTitle, build_close_prompt, close_state_counts
from desktop_app.features.trading.manual_intents import MANUAL_ACTIONS
from desktop_app.features.trading.minute_research_feedback import minute_capable
from desktop_app.features.trading.auto_connect import AutoConnect
from desktop_app.features.trading.auto_preflight import AutoPreflight
from desktop_app.features.trading.sinopac_panel_text import phase_text, reason_text
from desktop_app.features.trading.sinopac_ui import CONNECTION_ACTIONS, complete_connection, connection_line, render_connection

_ENGINE_LOST = 'engine_lost'  # owns the feedback line that says the engine does not answer, until it answers again

# Worker threads run on plain Python daemon threads and post results into a queue drained on the GUI thread.
# No QThread or cross-thread Qt signal exists, so an accepted close while a status read waits on an unresponsive
# engine exits cleanly without Qt aborting on a still-running QThread.
_LIVE_OPERATIONS: dict[int, '_Operation'] = {}
_OPERATION_RESULTS: SimpleQueue = SimpleQueue()
_OPERATION_TOKENS = count(1)
_OPERATION_PUMP: dict[str, object] = {'armed': False, 'app': None}


def _arm_operation_pump() -> None:
    app = id(QApplication.instance())
    if _OPERATION_PUMP['app'] != app:
        _OPERATION_PUMP.update(armed=False, app=app)
    if not _OPERATION_PUMP['armed'] and _LIVE_OPERATIONS:
        _OPERATION_PUMP['armed'] = True
        QTimer.singleShot(8, _drain_operations)


def _drain_operations() -> None:
    _OPERATION_PUMP['armed'] = False
    while True:
        try:
            token, ok, command, payload = _OPERATION_RESULTS.get_nowait()
        except Empty:
            break
        operation = _LIVE_OPERATIONS.pop(token, None)
        if operation is not None:
            operation._deliver(ok, command, payload)
    if _LIVE_OPERATIONS:
        _arm_operation_pump()


def _cancel_operation_tokens(tokens: set[int]) -> None:
    for token in tuple(tokens):
        _LIVE_OPERATIONS.pop(token, None)
    tokens.clear()


class _Operation(QObject):
    completed = Signal(object, object)
    failed = Signal(str)
    finished = Signal()

    def __init__(self, facade: TradingFacade, command: UiCommand | None, parent, *, refresh_before: bool = False):
        super().__init__(parent)
        self.facade = facade
        self.command = self.pressed = command  # the first may be stamped anew before it is sent; the second owns the line
        self.refresh_before = refresh_before
        self.quiet = False
        self.stop_title: StopTitle | None = None  # names a stop, a cancel or a close, whose failure stays on screen
        self.source: str = ''  # lock-free originating book engine captured when the command was pressed
        self.origin_run: str = ''  # lock-free originating authenticated run observed on NoticeDesk when pressed
        self.origin_context: tuple[str, int] | None = None  # originating (context_id, context_epoch) when pressed
        self.origin_seq: int | None = None  # causal run sequence observed on TradingWindow when pressed
        self._token: int | None = None
        self._live_tokens: set[int] | None = None
        self._done = Event()
        self._running = False
        self._finished = False
        self._cancelled = False

    def start(self, live_tokens: set[int] | None = None) -> None:
        self._token = next(_OPERATION_TOKENS)
        self._live_tokens = live_tokens
        self._running = True
        self._finished = False
        self._cancelled = False
        self._done.clear()
        _LIVE_OPERATIONS[self._token] = self
        if live_tokens is not None:
            live_tokens.add(self._token)
        _arm_operation_pump()
        Thread(
            target=self._run_worker,
            args=(self._token, self.facade, self.command, self.refresh_before, self._done),
            name='markauto-trading-op',
            daemon=True,
        ).start()

    def cancel(self) -> None:
        self._cancelled = True
        if self._token is not None:
            _LIVE_OPERATIONS.pop(self._token, None)
            if self._live_tokens is not None:
                self._live_tokens.discard(self._token)
        self._running = False

    def isRunning(self) -> bool:
        return self._running

    def isFinished(self) -> bool:
        return self._finished

    def isInterruptionRequested(self) -> bool:
        return self._cancelled

    def wait(self, msecs: int = -1) -> bool:
        timeout = None if msecs < 0 else max(0.0, msecs / 1000.0)
        done = self._done.wait(timeout)
        if done and self._token in _LIVE_OPERATIONS:
            QTimer.singleShot(0, _drain_operations)
        return done

    def _deliver(self, ok: bool, command: UiCommand | None, payload) -> None:
        if self._live_tokens is not None and self._token is not None:
            self._live_tokens.discard(self._token)
        self.command = command
        self._running = False
        self._finished = True
        if ok:
            state, receipt = payload
            self.completed.emit(state, receipt)
        else:
            self.failed.emit(payload)
        self.finished.emit()

    @staticmethod
    def _run_worker(token: int, facade: TradingFacade, command: UiCommand | None, refresh_before: bool, done: Event) -> None:
        try:
            observed = None
            if refresh_before and command is not None:
                observed = facade.snapshot()
                command = replace(command, expected_version=observed.version)
            if observed is not None and command.action is UiAction.SWITCH_CONTEXT and isinstance(facade, ContextNavigationPort):
                receipt = facade.navigate_context(
                    ContextNavigationRequest(observed.context_id, command.context_epoch, command.context_id, command.environment, command.account_ref)
                )
            elif command is not None and command.action in (UiAction.CREATE_STRATEGY, UiAction.CREATE_TYPED_STRATEGY, UiAction.REVISE_STRATEGY):
                command, receipt = _Operation._save_draft(facade, command)
            else:
                receipt = facade.execute(command) if command is not None else None
            state = facade.snapshot()
        except Exception as error:
            # Only a fixed code or the exception's class name leaves the worker: never the message, which may be private.
            code = ''.join(char for char in str(getattr(error, 'code', '') or '') if char.isalnum() or char in '_.')[:64]
            _OPERATION_RESULTS.put((token, False, command, code or type(error).__name__))
        else:
            _OPERATION_RESULTS.put((token, True, command, (state, receipt)))
        finally:
            done.set()

    @staticmethod
    def _save_draft(facade: TradingFacade, command: UiCommand) -> tuple[UiCommand, UiReceipt]:
        # A draft is metadata, never deployment or an order. Retain its exact
        # immutable form/context; only an explicit CAS refusal permits one retry.
        stamped = command
        for attempt in range(2):
            current = facade.snapshot()
            if (
                command.strategy is None
                or current.environment is not command.strategy.environment
                or (command.context_id and current.context_id != command.context_id)
                or (command.context_epoch is not None and current.context_epoch != command.context_epoch)
            ):
                return stamped, UiReceipt(False, 'state_conflict', '')
            stamped = replace(command, expected_version=current.version)
            receipt = facade.execute(stamped)
            if receipt.accepted or receipt.code != 'state_conflict' or receipt.reference or attempt:
                return stamped, receipt
            after = facade.snapshot()
            if after.version == stamped.expected_version:
                return stamped, receipt
        return stamped, receipt


class TradingWindow(QMainWindow):
    legacy_requested = Signal(str)
    assistant_prompt_requested = Signal(str)
    close_ui_requested = Signal()

    def __init__(
        self,
        facade: TradingFacade,
        initial_state: UiState,
        parent=None,
        *,
        market_watch=None,
        sector_board=None,
        position_columns=None,
        save_position_columns=None,
        order_columns=None,
        save_order_columns=None,
        strategy_columns=None,
        save_strategy_columns=None,
        performance_columns=None,
        save_performance_columns=None,
        trading_days=(),
        strategy_error_texts=None,
        style_strategy_table=None,
        style_automatic_controls=None,
        research_status_factory=None,
        startup_preferences=None,
        auto_preflight=False,
        windows_notices=None,
        save_windows_notices=None,
        close_inspector=None,
        alert_windows_notices=None,
        save_alert_windows_notices=None,
    ):
        super().__init__(parent)
        self.facade = facade
        self.state = initial_state
        self.market_watch = market_watch
        self.sector_board = sector_board
        self._position_columns, self._save_position_columns = position_columns, save_position_columns
        self._order_columns, self._save_order_columns = order_columns, save_order_columns
        self._strategy_columns, self._save_strategy_columns = strategy_columns, save_strategy_columns
        self._performance_columns, self._save_performance_columns = performance_columns, save_performance_columns
        self._trading_days = trading_days
        self.strategy_error_texts = strategy_error_texts or {}
        self.style_strategy_table = style_strategy_table
        self.style_automatic_controls = style_automatic_controls
        self.research_status_factory = research_status_factory
        self._operation: _Operation | None = None
        self._priority_operation: _Operation | None = None
        self._live_ops: set[int] = set()
        self._closing_window = False
        self._close_accepted = False
        self._research_restore = None
        self.destroyed.connect(partial(_cancel_operation_tokens, self._live_ops))
        self._rendered_version: tuple[int, int, int] | None = None
        self._closed_state_origin: tuple[str, str] | None = None
        self._current_runs: dict[str, str] = {}
        self._retired_runs: dict[str, set[str]] = {}
        self._run_seq: int = 0
        self._context_rendering = False
        self._settings_dirty = False
        self._quiet_next = False  # the next command is the checklist previewing itself: no 'working' or result line
        self._engine_reachable = True
        self._not_sent = ''  # a press refused while the running command was unanswered; repeated after that answer
        self._connecting_request: UiCommand | None = None
        self._known_error = ''  # the connection error on screen when the last connection command was sent
        self._screen_hooked = False
        self._pending_wizard = None
        self.research_close_guard = None
        self._close_inspector = close_inspector
        self._next_confirm_warning = False
        self.setObjectName('multi_market_window')
        self.setWindowTitle(ui_text('v2.title'))
        font = self.font()
        font.setPointSize(max(11, font.pointSize()))
        self.setFont(font)
        self.resize(1180, 720)
        self.setMinimumSize(600, 300)
        build(self)
        install_context_header(self)
        self.feedback_bar.close_button.clicked.connect(self._show_notice)
        self.notice_desk = NoticeDesk(
            self,
            windows_notices=windows_notices,
            save_windows_notices=save_windows_notices,
            alert_windows_notices=alert_windows_notices,
            save_alert_windows_notices=save_alert_windows_notices,
        )
        self.notification_settings = add_notification_settings(self, self.notification_settings_layout)
        self.apply_state(initial_state)
        self.auto_connect = AutoConnect(startup_preferences)
        self.auto_connect.attach(self)
        # Like connect-on-startup, composed by the runtime root: explicit test windows never act on their own.
        self.auto_preflight = AutoPreflight() if auto_preflight else None
        self.poll = QTimer(self)
        self.poll.setInterval(1000)
        self.poll.timeout.connect(self._poll_tick)
        self.poll.start()
        QShortcut(QKeySequence('Ctrl+N'), self, activated=self.new_strategy)
        QShortcut(QKeySequence('F5'), self, activated=self.refresh)
        QShortcut(QKeySequence('Ctrl+1'), self, activated=lambda: self.navigation.setCurrentRow(0))
        QShortcut(QKeySequence('Ctrl+4'), self, activated=lambda: self.navigation.setCurrentRow(3))

    def showEvent(self, event) -> None:
        self._close_accepted = False
        super().showEvent(event)
        if not self._screen_hooked and self.windowHandle() is not None:
            self.windowHandle().screenChanged.connect(lambda _screen: fit_available_screen(self))
            self._screen_hooked = True
        QTimer.singleShot(0, lambda: fit_available_screen(self))

    def _dirty_settings(self) -> None:
        if not self._context_rendering:
            self._settings_dirty = True

    def _feedback(self, text: str, owner=None, stop_title: StopTitle | None = None) -> None:
        """With a `stop_title` the text says that this stop did not go through; no later line takes it away."""
        if stop_title:
            self.feedback_bar.show_failure(stop_title, text, owner)
        else:
            self.feedback_bar.show_message(text, owner)
        self.notice.setText(self.feedback_bar.message.text())

    def _show_notice(self) -> None:
        """The details repeat the feedback line; the answer of a command stays visible next to the open issues."""
        issues = self.state.issues
        issue_line = ui_text('v2.issue_summary').format(len(issues), issues[0]) if issues else ''
        self.notice.setText(' / '.join(part for part in (self.feedback_bar.message.text(), issue_line) if part) or ui_text('v2.no_issues'))

    def _refuse(self, text: str, stop_title: StopTitle | None = None) -> None:
        if not stop_title:
            self._not_sent = text
        self._feedback(text, stop_title=stop_title)

    def stop_title(self, action: UiAction, lot_id: str = '') -> StopTitle | None:
        """Names the stops of the account on screen, a close with what it closes; None for every other command.

        Taken before anything is asked or sent: the account and the position may be gone when the answer comes.
        """
        if action not in STOP_TITLES:
            return None
        title = StopTitle(action, self.state.environment, self.state.account_ref)
        if action is not UiAction.FLATTEN:
            return title
        position = next((item for item in self.state.positions if item.lot_id == lot_id), None)
        if position is None:
            return replace(title, lot_id=lot_id, instrument_id=ui_text('watch.unknown'))
        named = self._position_titles(self.state)
        own = named[self.state.positions.index(position)]
        same = [other for other in named if own.alike(other)]
        return replace(own, account_ref=title.account_ref, crowded=bool(same), twin=any(other.detail == own.detail for other in same))

    def _position_titles(self, state: UiState) -> tuple[StopTitle, ...]:
        return tuple(
            StopTitle(UiAction.FLATTEN, state.environment, item.account_ref, item.lot_id, item.instrument_id, self._position_detail(item), row)
            for row, item in enumerate(state.positions, 1)
        )

    @staticmethod
    def _position_detail(position) -> str:
        """The cells of the table of positions that tell two of one instrument apart."""
        direction = ui_text('v2.long' if position.direction.value == 'BUY' else 'v2.short')
        return ui_text('ux2.unconfirmed.position').format(
            position.instrument_id,
            f'{direction} {position_quantity(position.quantity, position.unit)}',
            f'{position.strategy_id} v{position.strategy_version}',
            position.entry_day or ui_text('watch.unknown'),
        )

    def _command_title(self, command: UiCommand) -> StopTitle | None:
        order = command.manual_order
        if order is not None and order.exit_lot_id:  # the simulation closes a position with an order
            title = self.stop_title(UiAction.FLATTEN, order.exit_lot_id)
            return replace(title, environment=order.scope.environment, account_ref=order.scope.account_ref, instrument_id=order.instrument_id)
        return self.stop_title(command.action, command.target_id)

    def show_research_activity(self, active: bool) -> None:
        self.research_job.setVisible(active)
        self.research_job.setToolTip(self.research_job.text())
        # The narrowest bar has no room for the line, but always for the button beside it.
        self.cancel_research_button.setToolTip(self.research_job.text() + '\n' + ui_text('unified.cancel_research_hint'))
        self.cancel_research_button.setVisible(active)

    def _poll_tick(self) -> None:
        if not self._closing_window and not self._close_accepted:
            self.refresh()

    def show_price_alerts(self, alerts: str | tuple[str, ...]) -> None:
        """Display triggered price alerts in the window banner and forward to Windows notices."""
        items = (alerts,) if isinstance(alerts, str) else tuple(alerts)
        items = tuple(line for line in items if line)
        if not items:
            return
        message = format_alert_batch(items) if len(items) > 3 else '\n'.join(items)
        self.alert_banner.show_alert(message)
        self.notice_desk.send_alert_toasts((message,))

    def refresh(self) -> None:
        if not (self.auto_connect.step(self) or (self.auto_preflight is not None and self.auto_preflight.step(self))):
            self._run(None)

    def command(
        self,
        action: UiAction,
        target_id: str = '',
        *,
        strategy: StrategyForm | None = None,
        settings: SettingsForm | None = None,
        environment: Environment | None = None,
        account_ref: str = '',
        destination_strategy_id: str = '',
        broker_settings: BrokerSettings | None = None,
        context_id: str | None = None,
        profile_ref: str = '',
        market_data_settings=None,
        manual_book=None,
        manual_order=None,
        manual_mutation=None,
        sinopac_settings=None,
        sinopac_accounts=None,
        connection_revision=None,
        connection_generation='',
        strategy_parameters=None,
        account_risk=None,
        auto_build=None,
        auto_strategy=None,
        cancel_pending_fees: bool = False,
        stop_title: StopTitle | None = None,
    ) -> None:
        if auto_build is not None or auto_strategy is not None:
            environment = self.state.environment
            account_ref = self.state.account_ref
        if self.state.environment is Environment.LIVE and action in LIVE_ORDER_ACTIONS:
            self._feedback(ui_text('m2t.orders_disabled'))
            return
        if action in MANUAL_ACTIONS and self.state.environment is not Environment.BROKER_SIMULATION:
            self._feedback(ui_text('m2m.simulation_only'))
            return
        self._run(
            UiCommand(
                action,
                self.state.version,
                target_id,
                strategy,
                settings,
                environment,
                account_ref,
                destination_strategy_id,
                broker_settings,
                self.state.context_id if context_id is None else context_id,
                profile_ref,
                self.state.context_epoch if self.state.contexts or action in MANUAL_ACTIONS or manual_book is not None else None,
                market_data_settings=market_data_settings,
                manual_book=manual_book,
                manual_order=manual_order,
                manual_mutation=manual_mutation,
                sinopac_settings=sinopac_settings,
                sinopac_accounts=sinopac_accounts,
                connection_revision=connection_revision,
                connection_generation=connection_generation,
                strategy_parameters=strategy_parameters,
                account_risk=account_risk,
                auto_build=auto_build,
                auto_strategy=auto_strategy,
                cancel_pending_fees=cancel_pending_fees,
            ),
            stop_title,
        )

    def _run(self, command: UiCommand | None, title: StopTitle | None = None) -> None:
        if title is None and command is not None:
            title = self._command_title(command)
        if self._priority_operation is not None:
            if command is not None:
                if command.action == UiAction.STOP_NEW:
                    self._feedback(ui_text('ux2.stop_already_sent'))
                else:
                    self._refuse(ui_text('ux2.not_sent_stop'), title)  # and never later on its own
            return
        if self._operation is not None:
            if command is not None:
                if command.action == UiAction.STOP_NEW:
                    self._priority_stop()
                else:
                    self._refuse(ui_text('ux2.not_sent'), title)
            return
        # Navigation is read-only: refresh its observation stamp while keeping
        # the selected context epoch. Actual book mutations retain the exact
        # version the user reviewed and are never silently refreshed/retried.
        operation = _Operation(self.facade, command, self, refresh_before=command is not None and command.action is UiAction.SWITCH_CONTEXT)
        self._stamp_origin(operation)
        operation.quiet, self._quiet_next = self._quiet_next, False
        self._begin_stop(operation, title)
        self._not_sent = ''
        self._operation = operation
        if command is not None and command.action in CONNECTION_ACTIONS:
            self._known_error = self.broker_panel.view.error_code
            self.broker_panel.set_busy(True)
        operation.completed.connect(self._completed)
        operation.failed.connect(self._failed)
        operation.failed.connect(self._unanswered)
        operation.finished.connect(self._finished)
        if command is not None and not operation.quiet:
            self._feedback(ui_text('v2.working'), command)
        if self.strategy_controls.research_feedback is not None:
            self.strategy_controls.research_feedback.started(command, operation)
        self.auto_strategies.started(command)
        operation.start(self._live_ops)

    def _render_connection(self, state: UiState) -> UiState:
        previous = self.state
        rendered = render_connection(self, state)
        copy_response_provenance(state, rendered)
        if self.state is not previous:
            copy_response_provenance(previous, self.state)
        return rendered

    def _shown_proof(self) -> tuple[str, str]:
        return response_provenance(self.state)

    def _stamp_origin(self, operation: _Operation) -> None:
        """Pin already-available book engine, authenticated run and context without I/O or locks."""
        book_source = getattr(self.facade, 'book_source', None)
        operation.source = book_source(self.state.context_id, self.state.context_epoch) if callable(book_source) else ''
        shown_engine, shown_run = self._shown_proof()
        desk_run = self.notice_desk.observed_run(operation.source) if operation.source else ''
        operation.origin_run = (
            (shown_run if shown_engine == operation.source and shown_run else '')
            or (self._current_runs.get(operation.source, '') if operation.source else '')
            or desk_run
        )
        operation.origin_context = (self.state.context_id, self.state.context_epoch)
        operation.origin_seq = self._run_seq

    def _retire_run(self, engine: str, run: str) -> None:
        if engine and run:
            self._retired_runs.setdefault(engine, set()).add(run)

    def _is_retired(self, engine: str, run: str) -> bool:
        return bool(engine and run and run in self._retired_runs.get(engine, ()))

    def _classify_state(
        self,
        state: UiState,
        *,
        operation: _Operation | None = None,
        receipt: UiReceipt | None = None,
        action: UiAction | None = None,
    ) -> str:
        """Classify incoming UiState as 'reject', 'successor', or 'normal'."""
        if not self.notice_desk.supported:
            return 'normal'
        state_engine, state_run = response_provenance(state)
        if not state_engine or not state_run:
            if operation is not None and action not in (UiAction.SWITCH_CONTEXT, UiAction.ADD_CONTEXT):
                origin_seq = getattr(operation, 'origin_seq', None)
                if origin_seq is not None and origin_seq < self._run_seq:
                    return 'reject'
            return 'normal'
        if self._is_retired(state_engine, state_run):
            return 'reject'
        book_source = getattr(self.facade, 'book_source', None)
        current_book = book_source(self.state.context_id, self.state.context_epoch) if callable(book_source) else ''
        same_context = (state.context_id, state.context_epoch) == (self.state.context_id, self.state.context_epoch)
        if not same_context:
            return 'normal'
        if not current_book or state_engine != current_book:
            return 'reject'
        shown_engine, shown_run = self._shown_proof()
        known_run = (shown_run if shown_engine == current_book and shown_run else '') or self._current_runs.get(current_book, '')
        if state_run == known_run:
            return 'normal'
        if state.engine_state == 'CLOSED':
            return 'reject' if known_run else 'normal'
        if operation is not None:
            origin_seq = getattr(operation, 'origin_seq', None)
            if origin_seq is not None and origin_seq < self._run_seq:
                return 'reject'
            origin_engine = getattr(operation, 'source', '')
            if origin_engine and origin_engine != current_book:
                return 'reject'
            origin_context = getattr(operation, 'origin_context', None)
            if origin_context is not None and origin_context != (self.state.context_id, self.state.context_epoch):
                return 'reject'
            if action is UiAction.SHUTDOWN_ENGINE:
                return 'reject' if known_run else 'normal'
            if action is not None and action not in (UiAction.SWITCH_CONTEXT, UiAction.ADD_CONTEXT):
                receipt_engine, receipt_run = response_provenance(receipt)
                if not receipt_engine or (receipt_engine, receipt_run) != (state_engine, state_run):
                    return 'reject'
        return 'successor'

    @staticmethod
    def _effective_run(state: UiState, receipt: UiReceipt | None, operation: _Operation | None) -> tuple[str, bool]:
        """Return (effective_run, conflict) combining pinned origin and actual authenticated response proof."""
        origin_engine = getattr(operation, 'source', '') if operation is not None else ''
        origin_run = getattr(operation, 'origin_run', '') if operation is not None else ''
        receipt_engine, receipt_run = response_provenance(receipt)
        state_engine, state_run = response_provenance(state)
        if receipt_engine and state_engine and (receipt_engine, receipt_run) != (state_engine, state_run):
            return '', True
        if origin_engine:
            if receipt_engine and receipt_engine != origin_engine:
                return '', True
            if state_engine and state_engine != origin_engine:
                return '', True
        if origin_run:
            if receipt_run and receipt_run != origin_run:
                return '', True
            if state_run and state_run != origin_run:
                return '', True
        return receipt_run or state_run or origin_run, False

    def _stale_generation(self, state: UiState, receipt: UiReceipt | None, action: UiAction | None, operation: _Operation | None) -> tuple[bool, str]:
        """Return (stale, effective_run) comparing origin and authenticated response proof to what is active."""
        if operation is None or not self.notice_desk.supported:
            return False, ''
        origin_engine = getattr(operation, 'source', None)
        origin_run = getattr(operation, 'origin_run', None)
        if origin_engine is None and origin_run is None:
            return False, ''
        origin_engine = origin_engine or ''
        origin_run = origin_run or ''
        if action in (UiAction.SWITCH_CONTEXT, UiAction.ADD_CONTEXT):
            return False, ''
        closing = action is UiAction.SHUTDOWN_ENGINE or state.engine_state == 'CLOSED'
        book_source = getattr(self.facade, 'book_source', None)
        current_book = book_source(self.state.context_id, self.state.context_epoch) if callable(book_source) else ''
        shown_engine, shown_run = self._shown_proof()
        if shown_engine != current_book:
            shown_run = ''
        known_run = shown_run or (self._current_runs.get(current_book, '') if current_book else '')
        desk_run = self.notice_desk.observed_run(current_book) if current_book else ''
        origin_seq = getattr(operation, 'origin_seq', None)
        if not closing:
            _re, receipt_run = response_provenance(receipt)
            state_engine, state_run = response_provenance(state)
            if state_engine and state_run and self._is_retired(state_engine, state_run):
                return True, ''
            result_run = receipt_run or state_run or origin_run
            if origin_seq is not None and origin_seq < self._run_seq and (not state_run or state_run != known_run):
                return True, ''
            if origin_run and result_run == origin_run and ((known_run and result_run != known_run) or (desk_run and result_run != desk_run)):
                return True, ''
            return False, result_run
        if not origin_engine or not current_book or origin_engine != current_book:
            return True, ''
        origin_context = getattr(operation, 'origin_context', None)
        if origin_context is not None and (self.state.context_id, self.state.context_epoch) != origin_context:
            return True, ''
        if (state.context_id, state.context_epoch) != (self.state.context_id, self.state.context_epoch):
            return True, ''
        effective_run, conflict = self._effective_run(state, receipt, operation)
        if conflict or not effective_run or self._is_retired(origin_engine, effective_run):
            return True, ''
        if (known_run and effective_run != known_run) or (desk_run and effective_run != desk_run):
            return True, ''
        return False, effective_run

    def _begin_stop(self, operation: _Operation, title: StopTitle | None) -> None:
        """The same thing sent again answers for itself: what became of the last one is over. A preview sends nothing yet."""
        operation.stop_title = title
        if title is not None and operation.command.action is not UiAction.PREVIEW_MANUAL:
            self.feedback_bar.failures.pop(title.key, None)

    def _completed(self, state: UiState, receipt: UiReceipt | None) -> None:
        self._result(state, receipt, self._operation)

    def _priority_stop(self) -> None:
        operation = _Operation(
            self.facade,
            UiCommand(
                UiAction.STOP_NEW, self.state.version, context_id=self.state.context_id, context_epoch=self.state.context_epoch if self.state.contexts else None
            ),
            self,
            refresh_before=True,
        )
        self._stamp_origin(operation)
        self._priority_operation = operation
        self._begin_stop(operation, self.stop_title(UiAction.STOP_NEW))
        self._not_sent = ''  # the answer of a stop speaks of the stop only
        operation.completed.connect(self._priority_completed)
        operation.failed.connect(self._priority_failed)
        operation.finished.connect(self._priority_finished)
        self._feedback(ui_text('v2.stop_in_progress'), operation.command)
        operation.start(self._live_ops)

    def _priority_completed(self, state: UiState, receipt: UiReceipt | None) -> None:
        self._result(state, receipt, self._priority_operation)

    def _priority_finished(self) -> None:
        operation = self._priority_operation
        self._priority_operation = None
        self._not_sent = ''  # what was refused because of this stop; it is over, answered or not
        if operation is not None:
            operation.deleteLater()
        self.automatic_controls.operation_finished()

    def _result(self, state: UiState, receipt: UiReceipt | None, operation: _Operation | None) -> None:
        command = operation.command if operation is not None else None
        action = command.action if command is not None else None
        own = command is not None and self.feedback_bar.owner is operation.pressed  # the line still says that this one is being worked on
        stale, effective_run = self._stale_generation(state, receipt, action, operation)
        disposition = 'reject' if stale else self._classify_state(state, operation=operation, receipt=receipt, action=action)
        if stale or disposition == 'reject':
            failed = operation.stop_title if operation is not None and receipt is not None and not receipt.accepted else None
            if failed:
                self._feedback(self._refusal(action, receipt), command, failed)
            if not own:
                return
            if receipt is not None and not operation.quiet:
                message = (receipt.message or ui_text('v2.completed')) if receipt.accepted else ('' if failed else self._refusal(action, receipt))
                self._feedback(message, command)
                self.notice.setAccessibleName(receipt.code)
                refused = '' if action is UiAction.STOP_NEW else self._not_sent
                self.feedback_bar.show_message(' '.join(part for part in (message, refused) if part), command)
            return
        state = self._render_connection(state)
        self.notice_desk.command_answered(
            action,
            receipt,
            source=getattr(operation, 'source', None) if operation is not None else None,
            run=(effective_run if action is UiAction.SHUTDOWN_ENGINE else effective_run or None) if operation is not None else None,
            state=state,
        )
        if complete_connection(self, state, receipt, action):
            if own:
                self._connection_answered(command, receipt)
            return
        self.auto_strategies.received(command, receipt)
        self.manual_controls.received(command, state, receipt)
        self.strategy_controls.received(command, state, receipt)
        self.automatic_controls.received(command, state, receipt)
        self.account_risk_controls.received(command, state, receipt)
        # Said before the age of the state is looked at: a stop that was refused is refused, however old the facts beside it.
        failed = operation.stop_title if operation is not None and receipt is not None and not receipt.accepted else None
        if failed:
            self._feedback(self._refusal(action, receipt), command, failed)
        if receipt is not None and receipt.accepted and action is UiAction.SAVE_SETTINGS:
            self._settings_dirty = False
        if disposition != 'successor' and self._stamp(state) < self._stamp(self.state):
            # What is on screen is newer and stays, but the command is answered all the same: its line would wait for ever.
            if state.context_epoch != self.state.context_epoch and not own:
                return  # the line belongs to the context on screen by now
        else:
            if self.feedback_bar.owner is _ENGINE_LOST:
                self.feedback_bar.show_message('')  # the line about the lost connection is over
            self._engine_reachable = True
            if action in (UiAction.SWITCH_CONTEXT, UiAction.ADD_CONTEXT) or disposition == 'successor':
                self._rendered_version = None
            self.apply_state(state)
            if self.state.engine_state == 'CLOSED' and effective_run and operation is not None and getattr(operation, 'source', ''):
                self._closed_state_origin = (operation.source, effective_run)
        if receipt is not None and not (operation is not None and operation.quiet):
            if receipt.accepted:
                message = receipt.message or ui_text('v2.completed')
            else:
                message = '' if failed else self._refusal(action, receipt)
            if not receipt.accepted and receipt.code == 'state_conflict':
                if action in (UiAction.CREATE_STRATEGY, UiAction.CREATE_TYPED_STRATEGY, UiAction.REVISE_STRATEGY) and self._pending_wizard is not None:
                    message += ' ' + ui_text('v2.draft_retained')
            if receipt.accepted and action in (UiAction.CREATE_STRATEGY, UiAction.CREATE_TYPED_STRATEGY, UiAction.REVISE_STRATEGY, UiAction.SWITCH_CONTEXT):
                self._clear_pending_wizard()
            if receipt.accepted and receipt.code == 'connection_pending':
                self._connecting_request = command if self.state.engine_state == 'CONNECTING' else None
                message = ui_text('v2.connection_pending' if self._connecting_request is not None else 'v2.connection_request_finished')
            if action is UiAction.SWITCH_CONTEXT and not receipt.accepted:
                message = ui_text('v2.context_switch_failed').format(self._environment_label(self.state.environment), self.state.account_ref, message)
            self._feedback(message, command)
            self.notice.setAccessibleName(receipt.code)
            automatic = action in (UiAction.AUTO_RECONCILE, UiAction.AUTO_RESUME) and self.automatic_controls.answer
            refused = '' if action is UiAction.STOP_NEW else self._not_sent  # a stop answers for itself alone
            self.feedback_bar.show_message(' '.join(part for part in (automatic or message, refused) if part), command)
            if receipt.accepted and receipt.reference:
                for row in range(self.strategies.rowCount()):
                    if self.strategies.item(row, 0).data(Qt.ItemDataRole.UserRole) == receipt.reference:
                        self.strategies.selectRow(row)
                        break

    @staticmethod
    def _refusal(action: UiAction | None, receipt: UiReceipt) -> str:
        if action in MANUAL_ACTIONS and receipt.code == 'price_deviation':
            return ui_text('u2.price_deviation')
        return receipt.message or ui_text('v2.state_conflict' if receipt.code == 'state_conflict' else 'v2.connection_failed')

    def connection_owns_line(self) -> bool:
        """An outcome of the connection may only replace a line of the connection, or none at all."""
        owner = self.feedback_bar.owner
        return not self.feedback_bar.message.text() or (isinstance(owner, UiCommand) and owner.action in CONNECTION_ACTIONS)

    def _connection_answered(self, command: UiCommand, receipt: UiReceipt | None) -> None:
        """Replaces the command's own "working" line; not called when a stop or a refused press took the line meanwhile."""
        if receipt is None:
            return
        view = self.broker_panel.view
        if receipt.accepted:
            line = ui_text('ux2.settings.fees_cancelled') if command.cancel_pending_fees else connection_line(command.action, view, self._known_error)
            self._feedback(line, command)
        else:  # final: what the connection does later is not the answer of this command
            reason = reason_text(receipt.code)
            if reason_text(view.error_code) == reason:
                view = replace(view, error_code='')  # the same thing is not said twice
            self._feedback(' '.join((reason, phase_text(view))))

    def _follow_connection(self) -> None:
        """An accepted connection command goes on in the background; its line follows it as long as it is there."""
        command = self.feedback_bar.owner
        if not isinstance(command, UiCommand) or command.action not in CONNECTION_ACTIONS or command.cancel_pending_fees:
            return
        if self._operation is not None and self._operation.command is command:
            return  # not answered yet
        words = connection_line(command.action, self.broker_panel.view, self._known_error)
        if words != self.feedback_bar.text:
            self._feedback(words, command)

    def _unanswered(self) -> None:
        """Not for the stop: a reconciliation that runs beside it is still answered."""
        if self._operation is not None:
            self.automatic_controls.failed(self._operation.command)

    def _failed(self, reason: str = '') -> None:
        operation = self._operation
        command = operation.command if operation is not None and not operation.quiet else None
        if command is not None and command.action is UiAction.BUILD_AUTO_STRATEGY:
            self.auto_strategies.failed()
        self._engine_lost(command, reason, operation.stop_title if operation is not None else None)

    def _priority_failed(self, reason: str = '') -> None:
        self._engine_lost(self._priority_operation.command, reason, self._priority_operation.stop_title)

    def _engine_lost(self, command: UiCommand | None, reason: str, stop_title: StopTitle | None = None) -> None:
        """No answer. A command that got none keeps its line when the engine is back; the line of a state read is over then."""
        reported = not self._engine_reachable
        self._engine_reachable = False
        self.broker_panel.unavailable(reason)
        if command is None:
            owner, speaks = _ENGINE_LOST, not reported  # once: what a command got as its answer meanwhile stays, and so does a closed line
        elif command.action in CONNECTION_ACTIONS:
            owner, speaks = _ENGINE_LOST, self.feedback_bar.owner is command
        else:
            owner, speaks = command, True
        if speaks:
            self._feedback(ui_text('v2.connection_failed') + (' ' + ui_text('v2.failure_code').format(reason) if reason else ''), owner, stop_title)
        refresh_context_header(self, self.state)  # nothing on screen may stay "ready" while the engine does not answer

    def _finished(self) -> None:
        operation = self._operation
        self._operation = None
        if operation is not None:
            if operation.command is not None and operation.command.action in CONNECTION_ACTIONS:
                self.broker_panel.set_busy(False)
            operation.deleteLater()
        self.manual_controls.render(self.state)
        self.automatic_controls.operation_finished()
        if operation is not None and operation.command is None and self._engine_reachable and self._operation is None and self._priority_operation is None:
            # Expose the last completed read, never an authorization or a shutdown result.
            self.shutdown_button.setWhatsThis(ui_text('screen.col_updated') + ' ' + QTime.currentTime().toString('HH:mm:ss.zzz'))

    def new_strategy(self) -> None:
        self._wizard('')

    def new_research_model_strategy(self) -> None:
        self._research_model_dialog()

    def new_version(self) -> None:
        identity = selected_id(self.strategies)
        strategy = next((item for item in self.state.strategies if f'{item.strategy_id}:{item.version}' == identity), None)
        if strategy is not None:
            if is_research_model_view(strategy):
                self._research_model_dialog(revision=strategy)
            else:
                self._wizard(strategy.strategy_id, revision=strategy)
        else:
            self._feedback(ui_text('v2.select_strategy'))

    def _research_model_dialog(self, *, revision=None) -> None:
        if self._operation is not None or self._priority_operation is not None:
            self._feedback(ui_text('v2.busy'))
            return
        if self.state.environment is not Environment.BROKER_SIMULATION:
            self._feedback(research_model_simulation_tooltip(self.strategy_error_texts))
            return
        scope = (self.state.context_id, self.state.context_epoch, self.state.environment, self.state.account_ref)
        dialog = ResearchModelDialog(self.state, self, revision=revision)
        if dialog.exec() == ResearchModelDialog.DialogCode.Accepted:
            current = (self.state.context_id, self.state.context_epoch, self.state.environment, self.state.account_ref)
            if current != scope:
                self._feedback(ui_text('v2.state_conflict'))
                dialog.deleteLater()
                return
            self.command(
                UiAction.REVISE_STRATEGY if revision else UiAction.CREATE_TYPED_STRATEGY,
                f'{revision.strategy_id}:{revision.version}' if revision else '',
                strategy=dialog.accepted_form,
                strategy_parameters=dialog.accepted_parameters,
            )
        dialog.deleteLater()

    def _wizard(self, parent_strategy_id: str, *, revision=None) -> None:
        if self._operation is not None or self._priority_operation is not None:
            self._feedback(ui_text('v2.busy'))
            return
        scope = (self.state.context_id, self.state.context_epoch, self.state.environment, self.state.account_ref)
        context = (*scope, parent_strategy_id, f'{revision.strategy_id}:{revision.version}' if revision else '')
        if self._pending_wizard is None or self._pending_wizard[0] != context:
            self._clear_pending_wizard()
            self._pending_wizard = (context, StrategyWizard(self.state, self, parent_strategy_id=parent_strategy_id))
            if revision is not None:
                self.strategy_controls.restore(self._pending_wizard[1], revision)
        wizard = self._pending_wizard[1]
        if wizard.exec() == StrategyWizard.DialogCode.Accepted:
            current = (self.state.context_id, self.state.context_epoch, self.state.environment, self.state.account_ref)
            if current != scope:
                self._feedback(ui_text('v2.state_conflict'))
                return
            self.command(
                UiAction.REVISE_STRATEGY if revision else UiAction.CREATE_TYPED_STRATEGY,
                f'{revision.strategy_id}:{revision.version}' if revision else '',
                strategy=wizard.accepted_form,
                strategy_parameters=wizard.accepted_parameters,
            )
        else:
            if wizard.open_settings_requested:
                self.navigation.setCurrentRow(5)
            self._clear_pending_wizard()

    def _clear_pending_wizard(self) -> None:
        if self._pending_wizard is not None:
            self._pending_wizard[1].deleteLater()
            self._pending_wizard = None

    def _strategy_action(self, action: UiAction) -> None:
        identity = selected_id(self.strategies)
        if identity:
            if action is UiAction.RESEARCH and minute_capable(self.strategy_controls.selected()):
                action = UiAction.RESEARCH_MINUTES
            self.command(action, identity)
        else:
            self._feedback(ui_text('v2.select_strategy'))

    def _confirm(self, text: str) -> bool:
        icon = QMessageBox.Icon.Warning if self._next_confirm_warning else QMessageBox.Icon.Question
        box = QMessageBox(icon, ui_text('v2.review_scope'), text, QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel, self)
        box.setTextFormat(Qt.TextFormat.PlainText)
        box.button(QMessageBox.StandardButton.Yes).setText(ui_text('v2.confirm'))
        box.button(QMessageBox.StandardButton.Cancel).setText(ui_text('v2.cancel'))
        box.setDefaultButton(QMessageBox.StandardButton.Cancel)
        box.setEscapeButton(QMessageBox.StandardButton.Cancel)
        text_label = box.findChild(QLabel, 'qt_msgbox_label')
        if text_label is not None:
            text_label.setWordWrap(True)
        return box.exec() == QMessageBox.StandardButton.Yes

    def deploy_selected(self) -> None:
        self.strategy_controls.activate()

    def flatten_selected(self) -> None:
        if self.reconciliation.selectedItems():
            self._feedback(ui_text('v2.reconciliation_cannot_flatten'))
            return
        identity = selected_id(self.positions)
        position = next((item for item in self.state.positions if item.lot_id == identity), None)
        if position is None:
            self._feedback(ui_text('v2.select_position'))
            return
        if not position.account_ref:
            self._feedback(ui_text('v2.position_account_missing'))
            return
        summary = ui_text('v2.flatten_summary').format(
            position.account_ref,
            position.instrument_id,
            position.quantity,
            self._unit_label(position.unit.value),
            position.sellable_quantity,
            state_label(position.source),
        )
        summary += '\n' + ui_text('v2.flatten_direction').format(ui_text('v2.long' if position.direction.value == 'BUY' else 'v2.short'))
        if self.state.environment is Environment.BROKER_SIMULATION:
            self.manual_controls.flatten(position, summary)
            return
        title = self.stop_title(UiAction.FLATTEN, identity)
        if self._confirm(summary):
            self.command(UiAction.FLATTEN, identity, stop_title=title)

    def transfer_selected(self) -> None:
        identity = selected_id(self.positions)
        if not identity:
            self._feedback(ui_text('v2.select_position'))
            return
        from PySide6.QtWidgets import QDialog, QDialogButtonBox

        dialog = QDialog(self)
        dialog.setWindowTitle(ui_text('v2.transfer'))
        layout = QVBoxLayout(dialog)
        layout.addWidget(label('v2.transfer_hint'))
        destinations = QComboBox()
        for strategy in self.state.strategies:
            destinations.addItem(f'{strategy.name} · v{strategy.version} · {policy_label(strategy.policy_label)}', f'{strategy.strategy_id}:{strategy.version}')
        layout.addWidget(destinations)
        controls = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        controls.button(QDialogButtonBox.StandardButton.Ok).setText(ui_text('v2.confirm_transfer'))
        controls.button(QDialogButtonBox.StandardButton.Cancel).setText(ui_text('v2.cancel'))
        controls.accepted.connect(dialog.accept)
        controls.rejected.connect(dialog.reject)
        layout.addWidget(controls)
        if dialog.exec() == QDialog.DialogCode.Accepted and destinations.currentData():
            self.command(UiAction.TRANSFER, identity, destination_strategy_id=destinations.currentData())

    def shutdown_engine(self) -> None:
        summary = (
            ui_text('v2.shutdown_summary').format(len(self.state.positions), len(self.state.orders))
            if self.state.financial_facts_verified
            else ui_text('v2.shutdown_unverified')
        )
        if self._confirm(summary):
            self.command(UiAction.SHUTDOWN_ENGINE)

    def save_settings(self) -> None:
        # Blank only when the saved value has no entry in the list: saving something else must not replace it.
        risk = self.setting_risk.currentData()
        risk = self.state.settings.risk_fraction if risk is None else risk
        try:
            settings = SettingsForm(Decimal(self.stock_budget.text()), Decimal(self.futures_budget.text()), risk)
            if not settings.stock_allocation.is_finite() or not settings.futures_allocation.is_finite():
                raise ValueError('nonfinite')
        except (InvalidOperation, ValueError):
            self._feedback(ui_text('v2.form_invalid'))
            return
        self.command(UiAction.SAVE_SETTINGS, settings=settings)

    def _environment_selected(self) -> None:
        if self._context_rendering:
            return
        self._populate_accounts(Environment(self.environment.currentData()))
        self._switch_context()
        refresh_trading_environment(self, self.state)

    def _populate_accounts(self, environment: Environment) -> None:
        self._context_rendering = True
        self.account.clear()
        if self.state.contexts:
            for item in self.state.contexts:
                if item.environment == environment:
                    for account_ref in item.account_refs:
                        caption = (item.label + ' · ' if item.label else '') + account_ref
                        if item.status != 'CONFIGURED':
                            caption += ' · ' + ui_text('v2.context_unavailable')
                        self.account.addItem(caption, (item.context_id, account_ref))
        else:
            for item in self.state.accounts:
                if item.environment == environment:
                    self.account.addItem(item.account_ref, item.account_ref)
        self._context_rendering = False

    def _switch_context(self) -> None:
        if not self._context_rendering and self.account.currentData():
            selected = self.account.currentData()
            environment = Environment(self.environment.currentData())
            context_id, account_ref = (selected[0], selected[1]) if self.state.contexts else ('', selected)
            if self.state.contexts and (context_id, account_ref) == (self.state.context_id, self.state.account_ref):
                return
            if self._settings_dirty or self.broker_panel.dirty:
                if not self._confirm(ui_text('m2.connection.unsaved')):
                    self._rendered_version = None
                    self.apply_state(self.state)
                    return
            if self.state.positions and not self._confirm(
                ui_text('v2.context_background_book').format(self._environment_label(self.state.environment), self.state.account_ref, len(self.state.positions))
            ):
                self._rendered_version = None
                self.apply_state(self.state)
                return
            self.command(UiAction.SWITCH_CONTEXT, environment=environment, account_ref=account_ref, context_id=context_id)
        elif not self._context_rendering:
            self._feedback(ui_text('v2.no_account'))

    def add_context(self) -> None:
        selected = Environment(self.environment.currentData())
        if selected is Environment.LOCAL:
            environments = (Environment.BROKER_SIMULATION, Environment.LIVE)
            captions = [self._environment_label(environment) for environment in environments]
            choice, accepted = QInputDialog.getItem(self, ui_text('v2.context_add_profile'), ui_text('v2.environment'), captions, 0, False)
            if not accepted:
                return
            selected = environments[captions.index(choice)]
        path, _ = QFileDialog.getOpenFileName(self, ui_text('v2.context_add_profile'), '', ui_text('v2.context_profile_filter'))
        if path:
            self.command(UiAction.ADD_CONTEXT, environment=selected, profile_ref=path)

    @staticmethod
    def _environment_label(environment: Environment) -> str:
        return ui_text({Environment.LOCAL: 'v2.local', Environment.BROKER_SIMULATION: 'v2.broker_sim', Environment.LIVE: 'v2.live'}[environment])

    @staticmethod
    def _unit_label(unit: str) -> str:
        return ui_text('v2.shares' if unit == 'SHARE' else 'v2.contracts')

    @staticmethod
    def _market_label(market) -> str:
        return ui_text({'STOCK': 'v2.stock', 'INDEX_FUTURE': 'v2.index_future', 'STOCK_FUTURE': 'v2.stock_future'}[market.value])

    def apply_state(self, state: UiState) -> None:
        disposition = self._classify_state(state)
        if disposition == 'reject':
            return
        state_engine, state_run = response_provenance(state)
        state = self._render_connection(state)
        self._follow_connection()
        if disposition != 'successor' and self._stamp(state) < self._stamp(self.state):
            return
        if disposition == 'successor' and state_engine and state_run:
            previous_run = self._current_runs.get(state_engine, '')
            shown_engine, shown_run = self._shown_proof()
            if shown_engine == state_engine and shown_run and shown_run != state_run:
                self._retire_run(state_engine, shown_run)
            if previous_run and previous_run != state_run:
                self._retire_run(state_engine, previous_run)
            self._current_runs[state_engine] = state_run
            self._run_seq += 1
            self._rendered_version = None
            self._closed_state_origin = None
        elif state_engine and state_run and not self._is_retired(state_engine, state_run):
            if state_engine not in self._current_runs:
                self._current_runs[state_engine] = state_run
                self._run_seq = max(self._run_seq, 1)
        self.manual_controls.render(state)
        self.automatic_controls.render(state)
        self.account_risk_controls.render(state)
        market_changed = state.market_revision != self.state.market_revision
        market_only = (
            self._rendered_version is not None
            and self._stamp(state) == self._stamp(self.state)
            and state.context_id == self.state.context_id
            and market_changed
        )
        if self.market_watch is not None and (market_changed or self._rendered_version != self._stamp(state)):
            self.market_watch.render(state)
        freshness_changed = (
            state.financial_facts_verified != self.state.financial_facts_verified
            or tuple((item.instrument_id, item.availability) for item in state.markets)
            != tuple((item.instrument_id, item.availability) for item in self.state.markets)
            or tuple((item.strategy_id, item.version, item.net_pnl is None, item.unrealized_pnl is None) for item in state.performance)
            != tuple((item.strategy_id, item.version, item.net_pnl is None, item.unrealized_pnl is None) for item in self.state.performance)
        )
        # An engine that stops after a fault cannot write that into its ledger, so its version and its quotes stay the same.
        facts_changed = self._engine_facts(state) != self._engine_facts(self.state)
        if market_only and not freshness_changed and not facts_changed:
            self.dashboard.render_market(state)
            self.state = state
            refresh_context_header(self, state)
            return
        changed_context = (state.context_epoch, state.context_id) != (self.state.context_epoch, self.state.context_id)
        if changed_context:
            self._settings_dirty = False
            self._feedback('')  # but a stop that failed did so in the account it names
            self._rendered_version = None
            self._connecting_request = None
            for table in (self.strategies, self.positions, self.orders, self.reconciliation):
                table.clearSelection()
                table.setCurrentCell(-1, -1)
        self.state = state
        if state.engine_state == 'CLOSED' and self.notice_desk.supported:
            book_source = getattr(self.facade, 'book_source', None)
            screen_engine = book_source(state.context_id, state.context_epoch) if callable(book_source) else ''
            state_engine, state_run = response_provenance(state)
            proven_run = (state_run if state_engine == screen_engine else '') or (self.notice_desk.observed_run(screen_engine) if screen_engine else '')
            self._closed_state_origin = (screen_engine, proven_run) if screen_engine else None
        else:
            self._closed_state_origin = None
        self.feedback_bar.follow(state.environment, self._position_titles(state))
        if self._connecting_request is not None and state.engine_state != 'CONNECTING':
            if self.feedback_bar.owner is self._connecting_request:
                self._feedback(ui_text('v2.connection_request_finished'))
            self._connecting_request = None
        account_caption = state.account_ref
        option = next((item for item in state.contexts if item.context_id == state.context_id), None)
        if option and option.label:
            account_caption = ui_text('v2.account_context_caption').format(state.account_ref, option.label)
        self.context.setText(
            ui_text('v2.context_line').format(
                self._environment_label(state.environment),
                account_caption,
                engine_status(state),
                state.trading_day or ui_text('v2.context_unknown_day'),
                policy_label(state.policy_label) if state.policy_label else ui_text('v2.context_no_policy'),
            )
        )
        if state.financial_facts_verified and state.daily_pnl is not None and state.remaining_risk is not None:
            self.summary.setText(
                ui_text('v2.summary_line').format(state.allocated_cash, state.daily_pnl, state.remaining_risk, state_label(state.quote_status))
            )
        else:
            self.summary.setText(ui_text('v2.summary_unknown_line').format(state.allocated_cash, state_label(state.quote_status)))
        self._show_notice()
        refresh_context_header(self, state)
        refresh_trading_environment(self, state)
        self.manual_controls.render(state)
        for step in (self.overview_step, self.strategy_step):
            step.setEnabled(state.environment == Environment.LOCAL)
        self.strategy_step.setVisible(state.environment == Environment.LOCAL)
        self.add_context_button.setVisible(bool(state.contexts))
        render_version = self._stamp(state)
        if self._rendered_version == render_version and not freshness_changed and not facts_changed:
            self.strategy_controls.render(state)
            return
        state_changed = facts_changed or self._rendered_version is None or self._rendered_version[:2] != render_version[:2]
        self._rendered_version = render_version
        self.auto_strategies.render(state)
        render_tables(self, state, state_changed=state_changed)
        self.strategy_controls.render(state)
        self.manual_controls.render(state)
        self.positions_empty.setVisible(not state.positions)
        self.orders_empty.setVisible(not state.orders)
        self.dashboard.render(state, state_changed=state_changed)
        if not state_changed:
            return
        self.ledger_usage.setVisible(state.ledger_percent is not None)
        if state.ledger_percent is not None:
            days = ui_text('ux2.settings.ledger_unknown') if state.ledger_days is None else ui_text('ux2.settings.ledger_days').format(state.ledger_days)
            self.ledger_usage.setText(ui_text('ux2.settings.ledger_usage').format(state.ledger_percent, len(state.orders), days))
        self.diagnostics.setText(ui_text('v2.diagnostics').format(state.version, state.engine_state) + '\n' + '\n'.join(state.events[-20:]))
        self._context_rendering = True
        self.environment.setCurrentIndex(self.environment.findData(state.environment))
        self._populate_accounts(state.environment)
        self._context_rendering = True
        wanted = (state.context_id, state.account_ref) if state.contexts else state.account_ref
        if state.contexts:
            selected = next((i for i in range(self.account.count()) if tuple(self.account.itemData(i)) == wanted), -1)
        else:
            selected = self.account.findData(wanted)
        self.account.setCurrentIndex(selected)
        if not self._settings_dirty:
            self.stock_budget.setText(str(state.settings.stock_allocation))
            self.futures_budget.setText(str(state.settings.futures_allocation))
            self.setting_risk.setCurrentIndex(value_index(self.setting_risk, state.settings.risk_fraction))
        self._context_rendering = False

    @staticmethod
    def _stamp(state: UiState) -> tuple[int, int, int]:
        return state.context_epoch, state.version, state.quote_revision

    @staticmethod
    def _engine_facts(state: UiState) -> tuple:
        """What the engine derives for the screen without an event of its own. It only decides whether to draw again."""
        protection = tuple((item.lot_id, item.protection) for item in state.positions)
        return (
            state.engine_state,
            state.reconciliation_verified,
            state.automatic.state,
            state.automatic.reasons,
            state.issues,
            protection,
            state.sinopac_connection.fee_changed_today,
        )

    def _close_prompt(self) -> tuple[tuple[CloseEngineState, ...], str, bool]:
        if callable(self._close_inspector):
            entries = self._close_inspector(self.state, self._engine_reachable)
        elif self._engine_reachable and self.state.engine_state == 'CLOSED':
            entries = ()
        else:
            verified, positions, open_orders = close_state_counts(self.state, reachable=self._engine_reachable)
            entries = (
                CloseEngineState(
                    self.state.environment,
                    will_stop=True,
                    engine_state=self.state.engine_state,
                    positions=positions,
                    open_orders=open_orders,
                    reachable=self._engine_reachable,
                    verified=verified,
                    displayed=True,
                ),
            )
        prompt, warning = build_close_prompt(entries, self.state, reachable=self._engine_reachable)
        return entries, prompt, warning

    def close(self) -> bool:
        if self._closing_window or self._close_accepted:
            return False
        return super().close()

    def _close_blocked(self) -> bool:
        operation = self._operation
        mutating = operation is not None and operation.command is not None and operation.command.action is not UiAction.PREVIEW_PREFLIGHT
        return self.auto_strategies.worker is not None or mutating or self._priority_operation is not None

    def _close_ready(self) -> bool:
        if self._close_blocked():
            self._feedback(ui_text('v2.busy'))
            return False
        return True

    def _detach_operations(self) -> None:
        _cancel_operation_tokens(self._live_ops)
        for attr in ('_operation', '_priority_operation'):
            operation = getattr(self, attr)
            if operation is not None:
                setattr(self, attr, None)
                if isinstance(operation, _Operation):
                    operation.cancel()
                    operation.deleteLater()

    def _confirm_window_close(self) -> tuple[tuple[CloseEngineState, ...], str, bool] | None:
        snapshot = self._close_prompt()
        for _ in range(3):
            _, prompt, warning = snapshot
            self._next_confirm_warning = warning
            try:
                confirmed = self._confirm(prompt)
            finally:
                self._next_confirm_warning = False
            if not confirmed or not self._close_ready():
                return None
            current = self._close_prompt()
            if current == snapshot:
                return snapshot
            snapshot = current
        self._feedback(ui_text('v2.close_changed'))
        return None

    def closeEvent(self, event) -> None:
        event.ignore()
        if self._closing_window or self._close_accepted:
            return
        poll_active = self.poll.isActive()
        self._closing_window = True
        self.poll.stop()
        try:
            if not self._close_ready():
                return
            confirmed = None
            if not self.property('allow_close_for_tests'):
                if not self.settings_tabs.confirm_close():
                    return
                confirmed = self._confirm_window_close()
                if confirmed is None:
                    return
            if self.research_close_guard is not None:
                if not self.research_close_guard() or not self._close_ready():
                    return
                if confirmed is not None and self._close_prompt() != confirmed:
                    self._feedback(ui_text('v2.close_changed'))
                    return
            self._detach_operations()
            self.notice_desk.stop()
            self.close_ui_requested.emit()
            super().closeEvent(event)
            self._close_accepted = event.isAccepted()
        except Exception as exc:
            event.ignore()
            logging.getLogger(__name__).error('Trading window close failed (%s)', type(exc).__name__)
            self._feedback(ui_text('m2.connection.operation_failed'))
        finally:
            self._closing_window = False
            if self._close_accepted:
                self.automatic_controls.asked = None
            else:
                if poll_active:
                    self.poll.start()
                if self._research_restore is not None:
                    self._research_restore()
                if self.automatic_controls.asked is not None and self._operation is None and self._priority_operation is None:
                    QTimer.singleShot(0, self, self.automatic_controls.operation_finished)
