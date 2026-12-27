"""Feature partitions in original registration order."""

from .m2_maintenance import ENTRIES as _part_m2_maintenance
from .m12_notices import ENTRIES as _part_m12_notices
from .m12_notice_ui import ENTRIES as _part_m12_notice_ui
from .m12_shadow import ENTRIES as _part_m12_shadow
from .m12_recovery import ENTRIES as _part_m12_recovery
from .ux2_shell import ENTRIES as _part_ux2_shell
from .ux2_pages import ENTRIES as _part_ux2_pages
from .engine_busy import ENTRIES as _part_engine_busy
from .market_quota import ENTRIES as _part_market_quota
from .ux2_trading import ENTRIES as _part_ux2_trading
from .ux2_settings import ENTRIES as _part_ux2_settings
from .ux2_performance import ENTRIES as _part_ux2_performance
from .alerts import ENTRIES as _part_alerts
from .m2_trading import ENTRIES as _part_m2_trading
from .sinopac_connection import ENTRIES as _part_sinopac_connection
from .m2_manual import ENTRIES as _part_m2_manual
from .account_readiness import ENTRIES as _part_account_readiness
from .manual_review import ENTRIES as _part_manual_review
from .strategy_management import ENTRIES as _part_strategy_management
from .automatic_risk import ENTRIES as _part_automatic_risk
from .strategy_market_empty import ENTRIES as _part_strategy_market_empty
from .connection_failures import ENTRIES as _part_connection_failures
from .strategy_research_feedback import ENTRIES as _part_strategy_research_feedback
from .assistant import ENTRIES as _part_assistant
from .terminal import ENTRIES as _part_terminal
from .marketdata import ENTRIES as _part_marketdata
from .m1_ui import ENTRIES as _part_m1_ui
from .popout import ENTRIES as _part_popout
from .replay import ENTRIES as _part_replay
from .tooltip import ENTRIES as _part_tooltip
from .expiry import ENTRIES as _part_expiry
from .market import ENTRIES as _part_market
from .results import ENTRIES as _part_results
from .strategy import ENTRIES as _part_strategy
from .ui.shell import ENTRIES as _part_ui_shell
from .ui.strategy import ENTRIES as _part_ui_strategy
from .ui.assistant import ENTRIES as _part_ui_assistant
from .ui.data import ENTRIES as _part_ui_data
from .ui.analysis import ENTRIES as _part_ui_analysis
from .ui.market import ENTRIES as _part_ui_market
from .ui.walk_forward import ENTRIES as _part_ui_walk_forward
from .ui.backtest import ENTRIES as _part_ui_backtest
from .ui.results import ENTRIES as _part_ui_results
from .ui.paper import ENTRIES as _part_ui_paper
from .ui.settings import ENTRIES as _part_ui_settings
from .presentation import ENTRIES as _part_presentation
from .ui.polish import ENTRIES as _part_ui_polish
from .forms import ENTRIES as _part_forms
from .chatgpt_ui import ENTRIES as _part_chatgpt_ui
from .walk_forward import ENTRIES as _part_walk_forward
from .charts import ENTRIES as _part_charts
from .desktop import ENTRIES as _part_desktop
from .automatic_backup import ENTRIES as _part_automatic_backup
from .wf import ENTRIES as _part_wf
from .compare import ENTRIES as _part_compare
from .timeinput import ENTRIES as _part_timeinput
from .onboarding import ENTRIES as _part_onboarding
from .import_strings import ENTRIES as _part_import_strings
from .help import ENTRIES as _part_help
from .settings import ENTRIES as _part_settings
from .logs import ENTRIES as _part_logs
from .keyboard import ENTRIES as _part_keyboard
from .access import ENTRIES as _part_access
from .worker import ENTRIES as _part_worker
from .maintenance import ENTRIES as _part_maintenance
from .outcome import ENTRIES as _part_outcome
from .job import ENTRIES as _part_job
from .paper import ENTRIES as _part_paper
from .diagnostics import ENTRIES as _part_diagnostics
from .orders import ENTRIES as _part_orders
from .connection_test import ENTRIES as _part_connection_test
from .appearance import ENTRIES as _part_appearance
from .privacy import ENTRIES as _part_privacy
from .header import ENTRIES as _part_header
from .async_strings import ENTRIES as _part_async_strings
from .panel import ENTRIES as _part_panel
from .tables import ENTRIES as _part_tables
from .manifest import ENTRIES as _part_manifest
from .workspace import ENTRIES as _part_workspace
from .palette import ENTRIES as _part_palette
from .notifications import ENTRIES as _part_notifications
from .data import ENTRIES as _part_data
from .backup_inspection import ENTRIES as _part_backup_inspection
from .backtest import ENTRIES as _part_backtest
from .errors import ENTRIES as _part_errors
from .quick_start import ENTRIES as _part_quick_start
from .capital import ENTRIES as _part_capital
from .idea import ENTRIES as _part_idea
from .trade_structure import ENTRIES as _part_trade_structure
from .chatgpt_reconciliation import ENTRIES as _part_chatgpt_reconciliation
from .chatgpt_reconciliation_k2 import ENTRIES as _part_chatgpt_reconciliation_k2
from .redesign import ENTRIES as _part_redesign
from .download_import import ENTRIES as _part_download_import
from .v2 import ENTRIES as _part_v2
from .unified import ENTRIES as _part_unified
from .watch import ENTRIES as _part_watch
from .dashboard import ENTRIES as _part_dashboard

from .m4a_maintenance import ENTRIES as _part_m4a_maintenance

from .m3_ui import ENTRIES as _part_m3_ui

from .strategy_risk_hint import ENTRIES as _part_strategy_risk_hint

from .assistant_claude_code import ENTRIES as _part_assistant_claude_code

from .strategy_explain import ENTRIES as _part_strategy_explain

from .m2_manual_connection import ENTRIES as _part_m2_manual_connection

from .minute_research_ui import ENTRIES as _part_minute_research_ui

from .m5_sector import ENTRIES as _part_m5_sector

from .m6_screener import ENTRIES as _part_m6_screener

from .auto_connect import ENTRIES as _part_auto_connect

from .backtest_review import ENTRIES as _part_backtest_review

from .research_strategies import ENTRIES as _part_research_strategies

from .research_model_strategies import ENTRIES as _part_research_model_strategies

PARTS = (
    _part_research_model_strategies,
    _part_research_strategies,
    _part_backtest_review,
    _part_auto_connect,
    _part_m6_screener,
    _part_m5_sector,
    _part_minute_research_ui,
    _part_strategy_explain,
    _part_m2_manual_connection,
    _part_assistant_claude_code,
    _part_strategy_risk_hint,
    _part_m3_ui,
    _part_strategy_research_feedback,
    _part_connection_failures,
    _part_strategy_market_empty,
    _part_m4a_maintenance,
    _part_automatic_risk,
    _part_strategy_management,
    _part_manual_review,
    _part_account_readiness,
    _part_m2_maintenance,
    _part_m2_trading,
    _part_sinopac_connection,
    _part_m2_manual,
    _part_alerts,
    _part_terminal,
    _part_marketdata,
    _part_m1_ui,
    _part_assistant,
    _part_popout,
    _part_replay,
    _part_tooltip,
    _part_expiry,
    _part_market,
    _part_results,
    _part_strategy,
    _part_ui_shell,
    _part_ui_strategy,
    _part_ui_assistant,
    _part_ui_data,
    _part_ui_analysis,
    _part_ui_market,
    _part_ui_walk_forward,
    _part_ui_backtest,
    _part_ui_results,
    _part_ui_paper,
    _part_ui_settings,
    _part_presentation,
    _part_ui_polish,
    _part_forms,
    _part_chatgpt_ui,
    _part_walk_forward,
    _part_charts,
    _part_desktop,
    _part_automatic_backup,
    _part_wf,
    _part_compare,
    _part_timeinput,
    _part_onboarding,
    _part_import_strings,
    _part_help,
    _part_settings,
    _part_logs,
    _part_keyboard,
    _part_access,
    _part_worker,
    _part_maintenance,
    _part_outcome,
    _part_job,
    _part_paper,
    _part_diagnostics,
    _part_orders,
    _part_connection_test,
    _part_appearance,
    _part_privacy,
    _part_header,
    _part_async_strings,
    _part_panel,
    _part_tables,
    _part_manifest,
    _part_workspace,
    _part_palette,
    _part_notifications,
    _part_data,
    _part_backup_inspection,
    _part_backtest,
    _part_errors,
    _part_quick_start,
    _part_capital,
    _part_idea,
    _part_trade_structure,
    _part_chatgpt_reconciliation,
    _part_chatgpt_reconciliation_k2,
    _part_redesign,
    _part_download_import,
    _part_v2,
    _part_unified,
    _part_watch,
    _part_dashboard,
    _part_m12_shadow,
    _part_m12_notices,
    _part_m12_notice_ui,
    _part_m12_recovery,
    _part_ux2_shell,
    _part_ux2_pages,
    _part_market_quota,
    _part_ux2_trading,
    _part_ux2_settings,
    _part_engine_busy,
    _part_ux2_performance,
)
