"""Bounded command envelopes shared by the engine and its UI client."""

from dataclasses import dataclass
from datetime import datetime
from enum import Enum

from quantlab.trading.application.auto_strategy_views import CandidateSummaryView
from quantlab.trading.application.codec import register
from quantlab.trading.application.contracts import MarketSeriesPage, MarketSeriesQuery, UiCommand, UiReceipt, UiState
from quantlab.trading.application.context import QuoteBatch
from quantlab.trading.application.market_terminal_service import MarketTerminalStatus
from quantlab.trading.application.history_sync import HistorySyncState
from quantlab.trading.application.order_book_contracts import OrderBookView, TapeEntry
from quantlab.trading.application.sector_contracts import (
    GroupEditView,
    MemberView,
    MonitorCount,
    HistoryRow,
    ShareBaseline,
    SectorBoardView,
    SectorHistoryQuery,
    SectorHistoryView,
    SectorGroupsCommand,
    SectorGroupsView,
    SectorQuery,
)
from quantlab.trading.application.screener_contracts import DownloadedRowView, ScreenerQuery, ScreenerRowView, ScreenerView
from quantlab.trading.application.research_strategy_contracts import (
    Ds18ForwardView,
    Ds18TradeView,
    ResearchStrategyQuery,
    ResearchStrategyRow,
    ResearchStrategyView,
    ResearchTradeView,
)
from quantlab.trading.application.notice_contracts import (
    ClosingPoint,
    DailySummaryView,
    NoticeBoard,
    NoticeQuery,
    NoticeView,
    SummaryFault,
    SummaryStrategy,
)
from quantlab.trading.application.ledger_correction_contracts import CorrectionClaimView, CorrectionForm, CorrectionLotView, CorrectionView
from quantlab.trading.domain.models import PriceBand
from quantlab.trading.application.preparation_contracts import PreparationConfirm, PreparationItem, PreparationView, StuckExitView
from quantlab.trading.application.shadow_contracts import ShadowComparison, ShadowMinuteDifference, ShadowQuery, ShadowView
from quantlab.trading.domain.screener import ScreenerParams
from quantlab.trading.domain.sector import SectorStat
from quantlab.trading.domain.sector_alerts import SectorAlert, SectorAlertParams
from quantlab.trading.domain.bidask import BidAskSnapshot
from quantlab.trading.application.alert_contracts import AlertCommand, AlertSnapshot
from quantlab.trading.ports.history import HistoryUsage
from quantlab.trading.domain.watch import WatchInstrument, WatchKind
from quantlab.trading.domain.models import Environment
from quantlab.trading.domain.validation import DomainError, aware, identity


class Operation(str, Enum):
    LIST_CANDIDATES = 'list_candidates'
    BUILD_AUTO_STRATEGY = 'build_auto_strategy'
    AUTO_STRATEGY_COMMAND = 'auto_strategy_command'
    SNAPSHOT = 'SNAPSHOT'
    COMMAND = 'COMMAND'
    QUOTES = 'QUOTES'
    METRICS = 'METRICS'
    MARKET_SERIES = 'MARKET_SERIES'
    SYMBOL_DIRECTORY = 'SYMBOL_DIRECTORY'
    MARKET_SELECT = 'MARKET_SELECT'
    MARKET_STATUS = 'MARKET_STATUS'
    MARKET_PREFERENCES = 'MARKET_PREFERENCES'
    ALERTS = 'ALERTS'
    ORDER_BOOK = 'ORDER_BOOK'
    SECTOR_BOARD = 'SECTOR_BOARD'
    SECTOR_GROUPS = 'SECTOR_GROUPS'
    SECTOR_SETTINGS = 'SECTOR_SETTINGS'
    SECTOR_HISTORY = 'SECTOR_HISTORY'
    SCREENER = 'SCREENER'
    SCREENER_SETTINGS = 'SCREENER_SETTINGS'
    RESEARCH_STRATEGIES = 'RESEARCH_STRATEGIES'
    SHADOW_RECORD = 'SHADOW_RECORD'
    NOTICES = 'NOTICES'


@dataclass(frozen=True)
class Request:
    request_id: str
    environment: Environment
    account_ref: str
    deadline: datetime
    operation: Operation
    command: UiCommand | None = None
    quotes: QuoteBatch | None = None
    schema_version: int = 2
    series: MarketSeriesQuery | None = None
    alert: AlertCommand | None = None
    sector: SectorQuery | None = None
    sector_groups: SectorGroupsCommand | None = None
    sector_params: SectorAlertParams | None = None
    sector_history: SectorHistoryQuery | None = None
    screener: ScreenerQuery | None = None
    screener_params: ScreenerParams | None = None
    research_strategy: ResearchStrategyQuery | None = None
    shadow: ShadowQuery | None = None
    notices: NoticeQuery | None = None

    def __post_init__(self) -> None:
        identity(self.request_id)
        identity(self.account_ref)
        aware(self.deadline)
        if self.schema_version != 2 or not isinstance(self.environment, Environment) or not isinstance(self.operation, Operation):
            raise DomainError('validation_failed', 'protocol version/types')
        if self.operation in (Operation.COMMAND, Operation.BUILD_AUTO_STRATEGY, Operation.AUTO_STRATEGY_COMMAND) and not isinstance(self.command, UiCommand):
            raise DomainError('validation_failed', 'missing command')
        if self.operation is Operation.QUOTES and not isinstance(self.quotes, QuoteBatch):
            raise DomainError('validation_failed', 'missing quote batch')
        if self.operation in (Operation.MARKET_SERIES, Operation.MARKET_SELECT, Operation.ORDER_BOOK) and not isinstance(self.series, MarketSeriesQuery):
            raise DomainError('validation_failed', 'missing series query')
        if self.operation is Operation.ALERTS and not isinstance(self.alert, AlertCommand):
            raise DomainError('validation_failed', 'missing alert command')
        if self.operation is Operation.SECTOR_BOARD and not isinstance(self.sector, SectorQuery):
            raise DomainError('validation_failed', 'missing sector query')
        if self.operation is Operation.SECTOR_GROUPS and not isinstance(self.sector_groups, SectorGroupsCommand):
            raise DomainError('validation_failed', 'missing sector group command')
        if self.operation is Operation.SECTOR_HISTORY and not isinstance(self.sector_history, SectorHistoryQuery):
            raise DomainError('validation_failed', 'missing sector history query')
        if self.operation is Operation.SCREENER and not isinstance(self.screener, ScreenerQuery):
            raise DomainError('validation_failed', 'missing screener query')
        if self.operation is Operation.RESEARCH_STRATEGIES and not isinstance(self.research_strategy, ResearchStrategyQuery):
            raise DomainError('validation_failed', 'missing research strategy query')
        if self.operation is Operation.SHADOW_RECORD and not isinstance(self.shadow, ShadowQuery):
            raise DomainError('validation_failed', 'missing shadow query')
        if self.operation is Operation.NOTICES and not isinstance(self.notices, NoticeQuery):
            raise DomainError('validation_failed', 'missing notice query')


@dataclass(frozen=True)
class Metrics:
    quote_count: int
    quote_keys: int
    recent_latency_count: int
    process_id: int
    subscription_count: int = 0
    active_strategy_count: int = 0
    candidate_count: int = 0


@dataclass(frozen=True)
class Response:
    request_id: str
    state: UiState | None = None
    receipt: UiReceipt | None = None
    metrics: Metrics | None = None
    code: str = ''
    series: MarketSeriesPage | None = None
    instruments: tuple[WatchInstrument, ...] = ()
    market_status: MarketTerminalStatus | None = None
    market_selected: str = ''
    alerts: AlertSnapshot | None = None
    order_book: OrderBookView | None = None
    sector: SectorBoardView | None = None
    sector_groups: SectorGroupsView | None = None
    sector_params: SectorAlertParams | None = None
    candidates: tuple[CandidateSummaryView, ...] = ()
    sector_history: SectorHistoryView | None = None
    screener: ScreenerView | None = None
    screener_params: ScreenerParams | None = None
    research_strategy: ResearchStrategyView | None = None
    shadow: ShadowView | None = None
    notices: NoticeBoard | None = None


register(Operation, Request, Response, Metrics, QuoteBatch)
register(WatchInstrument, WatchKind, HistoryUsage, HistorySyncState, MarketTerminalStatus)
register(OrderBookView, TapeEntry, BidAskSnapshot)
register(SectorQuery, SectorBoardView, MemberView, SectorStat)
register(SectorGroupsCommand, SectorGroupsView, GroupEditView, SectorAlert, SectorAlertParams, MonitorCount, ShareBaseline)
register(SectorHistoryQuery, SectorHistoryView, HistoryRow)
register(ScreenerQuery, ScreenerView, ScreenerRowView, DownloadedRowView, ScreenerParams)
register(ShadowQuery, ShadowView, ShadowComparison, ShadowMinuteDifference)
register(NoticeQuery, NoticeBoard, NoticeView, DailySummaryView, SummaryStrategy, SummaryFault, ClosingPoint)
register(CorrectionForm, CorrectionView, CorrectionLotView, CorrectionClaimView, PriceBand)
register(PreparationConfirm, PreparationView, PreparationItem, StuckExitView)
register(ResearchStrategyQuery, ResearchStrategyView, ResearchStrategyRow, ResearchTradeView, Ds18ForwardView, Ds18TradeView)
