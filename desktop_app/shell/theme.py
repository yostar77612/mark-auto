"""Application QSS and presentation tokens; widgets select styles via properties."""

from decimal import Decimal, InvalidOperation

from PySide6.QtCore import QSignalBlocker, Qt
from PySide6.QtGui import QBrush, QColor
from PySide6.QtWidgets import QApplication, QWidget, QComboBox, QLabel, QTableWidget
from desktop_app.strings.catalog import ui_text

MINIMUM_WINDOW_SIZE = (1280, 720)

COLORS = {
    'background': '#101720',
    'navigation_background': '#12243b',
    'input_background': '#172230',
    'button_hover': '#1b4f9b',
    'table_alternate': '#1d2b3c',
    'notification_info': '#213b50',
    'muted_background': '#243448',
    'market_button': '#24384c',
    'primary': '#2563ba',
    'market_selection': '#285f89',
    'navigation_selection': '#2865c4',
    'table_grid': '#354459',
    'tab_selection': '#366487',
    'input_border': '#43566c',
    'notification_error': '#502b30',
    'market_button_border': '#506a82',
    'button_border': '#526b87',
    'market_fall': '#76d6b0',
    'focus_border': '#7cb9ed',
    'success': '#82c9ae',
    'danger_background': '#842e38',
    'disabled_text': '#9aabbc',
    'neutral': '#a9c8ee',
    'hint_text': '#aebed0',
    'text': '#dbe4ef',
    'danger_border': '#e06670',
    'header_text': '#e0e8f3',
    'navigation_text': '#e3edf9',
    'market_warning': '#e8c37a',
    'market_input_text': '#e8edf4',
    'notification_text': '#e8f1ff',
    'market_button_text': '#eaf0f7',
    'warning': '#f1b65c',
    'market_rise': '#f58b8b',
    'danger': '#ff8282',
}
FONT_SIZES = {'body': 14, 'hint': 12, 'page_title': 22, 'market_title': 20}
NUMERIC_FONT_FAMILY = 'Microsoft JhengHei UI'
SPACING = {'label': 3, 'input': 7, 'button_vertical': 9, 'button_horizontal': 14}
STATUS_COLORS = {state: COLORS[state] for state in ('success', 'warning', 'danger', 'neutral')}

# Keep the legacy dark tokens immutable: external presentation contracts use COLORS.
LIGHT_COLORS = {
    **COLORS,
    **dict.fromkeys(('background', 'navigation_background'), '#f5f7fb'),
    **dict.fromkeys(('input_background', 'table_alternate'), '#ffffff'),
    **dict.fromkeys(('muted_background', 'notification_info', 'notification_error', 'market_button'), '#e1e8f1'),
    **dict.fromkeys(('text', 'header_text', 'navigation_text', 'market_input_text', 'notification_text', 'market_button_text'), '#172b45'),
    **dict.fromkeys(('hint_text', 'disabled_text'), '#425671'),
    'button_hover': '#d4e2f4',
    'market_selection': '#b6cdec',
    'tab_selection': '#b6cdec',
    'success': '#136347',
    'danger': '#ac2436',
    'neutral': '#244f88',
    'warning': '#765000',
    'market_warning': '#765000',
    'market_rise': '#a52636',
    'market_fall': '#146448',
}
THEMES = {'dark': COLORS, 'light': LIGHT_COLORS}
THEME_KEY = 'appearance.theme'
CONVENTION_KEY = 'appearance.rise_fall'
DEFAULT_THEME = 'dark'
DEFAULT_CONVENTION = 'red_up'
CONVENTIONS = ('red_up', 'green_up')
FINANCIAL_FIELDS = frozenset(('change', 'change_pct', 'return', 'net_pnl', 'gross_pnl', 'realized_gross_pnl', 'unrealized_pnl'))
SIGN_ROLE = int(Qt.ItemDataRole.UserRole) + 41

CHART_COLORS = {
    'dark': dict(
        background='#101722',
        grid='#293547',
        text='#d7e1ee',
        flat='#b5c2d3',
        muted='#8290a3',
        reference='#ffcc80',
        signal='#e4b9ff',
        fill='#ffdb7b',
        crosshair='#a5b6cc',
        overlay=('#f8cd68', '#6aa9ff', '#bd9bff', '#64d9df', '#f099d1'),
    ),
    'light': dict(
        background='#f5f7fb',
        grid='#b8c5d6',
        text='#172b45',
        flat='#425671',
        muted='#536079',
        reference='#765000',
        signal='#793c99',
        fill='#765000',
        crosshair='#425671',
        overlay=('#765000', '#175dab', '#793c99', '#11666b', '#943f78'),
    ),
}


def load_appearance(store):
    """Read presentation preferences without repairing or overwriting corrupt stores."""
    try:
        values = store.load() if store is not None else {}
    except (OSError, ValueError, RuntimeError):
        values = {}
    if not isinstance(values, dict):
        values = {}
    theme, convention = values.get(THEME_KEY), values.get(CONVENTION_KEY)
    return (
        theme if isinstance(theme, str) and theme in THEMES else DEFAULT_THEME,
        convention if isinstance(convention, str) and convention in CONVENTIONS else DEFAULT_CONVENTION,
    )


def appearance(widget):
    """Resolve preferences through ancestry, including not-yet-mounted children."""
    while widget is not None:
        if widget.property('appearanceTheme'):
            return widget.property('appearanceTheme'), widget.property('appearanceConvention') or DEFAULT_CONVENTION
        widget = widget.parentWidget()
    return DEFAULT_THEME, DEFAULT_CONVENTION


def theme_colors(widget):
    return THEMES[appearance(widget)[0]]


def up_down_colors(convention=DEFAULT_CONVENTION, *, theme=DEFAULT_THEME, context='chart'):
    """One convention source for candles, financial cells and labels (up, down)."""
    if convention not in CONVENTIONS:
        raise ValueError('Unknown rise/fall convention')
    palette = THEMES[theme]
    # The bright pair needs a dark background: on the light one its green reaches a contrast of 1.9 only.
    chart = ('#ff6575', '#35cf9b') if theme == 'dark' else (palette['market_rise'], palette['market_fall'])
    pairs = {'chart': chart, 'market': (palette['market_rise'], palette['market_fall']), 'status': (palette['danger'], palette['success'])}
    pair = pairs[context]
    return pair if convention == 'red_up' else pair[::-1]


def rise_fall_colors(widget):
    """The candle colours of the theme and convention the widget lives in, for everything drawn beside the candles."""
    theme, convention = appearance(widget)
    return up_down_colors(convention, theme=theme)


def chart_color(widget, key):
    return CHART_COLORS[appearance(widget)[0]][key]


def chart_legend(widget):
    if appearance(widget)[1] == 'red_up':
        return ui_text('charts.paint_event.legend')
    return ui_text('appearance.legend.green_up')


def financial_sign(value):
    try:
        number = Decimal(str(value))
        return (1 if number > 0 else -1 if number < 0 else 0) if number.is_finite() else 0
    except (InvalidOperation, ValueError):
        return 0


def set_financial_label(label, value):
    sign = financial_sign(value)
    label.setProperty('financialSign', sign)
    _refresh_financial_label(label)


def _refresh_financial_label(label):
    sign = label.property('financialSign')
    theme, convention = appearance(label)
    pair = up_down_colors(convention, theme=theme, context='status')
    parent = label.parentWidget()
    while parent is not None:
        if parent.objectName() == 'market_dashboard':
            # Market QSS already swaps its semantic rise/fall tokens.
            pair = up_down_colors(theme=theme, context='status')
            break
        parent = parent.parentWidget()
    color = pair[0 if sign > 0 else 1]
    set_status(label, ('danger' if color == THEMES[theme]['danger'] else 'success') if sign else 'neutral')


def set_financial_item(table, item, value):
    item.setData(SIGN_ROLE, financial_sign(value))
    _refresh_financial_item(table, item)


def align_table_item(item, *, numeric=False):
    """Style cells and headers without touching display or sorting roles."""
    item.setTextAlignment((Qt.AlignmentFlag.AlignRight if numeric else Qt.AlignmentFlag.AlignLeft) | Qt.AlignmentFlag.AlignVCenter)
    if numeric:
        font = item.font()
        font.setFamily(NUMERIC_FONT_FAMILY)
        font.setStyleHint(font.StyleHint.Monospace)
        font.setFixedPitch(True)
        item.setFont(font)


def _refresh_financial_item(table, item):
    sign = item.data(SIGN_ROLE)
    theme, convention = appearance(table)
    pair = up_down_colors(convention, theme=theme, context='market')
    item.setForeground(QColor(pair[0 if sign > 0 else 1] if sign else THEMES[theme]['text']))


def install_appearance_controls(parent, layout, store):
    """Settings advanced controls, applied immediately to their owning window."""
    theme, convention = load_appearance(store)
    parent.setProperty('appearanceTheme', theme)
    parent.setProperty('appearanceConvention', convention)
    controls = []
    for name, title, choices, selected in (
        ('appearance_theme', ui_text('appearance.theme'), (('dark', ui_text('appearance.dark')), ('light', ui_text('appearance.light'))), theme),
        (
            'appearance_convention',
            ui_text('appearance.convention'),
            (('red_up', ui_text('appearance.red_up')), ('green_up', ui_text('appearance.green_up'))),
            convention,
        ),
    ):
        combo = QComboBox(parent)
        combo.setObjectName(name)
        combo.setAccessibleName(title)
        combo.setToolTip(title)
        for key, text in choices:
            combo.addItem(text, key)
        combo.setCurrentIndex(combo.findData(selected))
        label = QLabel(title, parent)
        label.setBuddy(combo)
        layout.addWidget(label)
        layout.addWidget(combo)
        controls.append(combo)

    def changed():
        theme, convention = (control.currentData() for control in controls)
        if store is not None:
            values = store.load()
            values.update({THEME_KEY: theme, CONVENTION_KEY: convention})
            store.save(values)
        window = parent.window()
        owner = parent
        while owner is not None:
            if owner is window or owner.property('appearanceTheme'):
                owner.setProperty('appearanceTheme', theme)
                owner.setProperty('appearanceConvention', convention)
                if owner is not parent and owner is not window:
                    owner.setStyleSheet(build_app_stylesheet(theme, convention))
            owner = owner.parentWidget()
        apply_theme(window)

    for control in controls:
        control.currentIndexChanged.connect(changed)
    return controls


_PANEL_QSS = """
QWidget[themePart="panelCard"] { border:1px solid @table_grid@; border-radius:6px; }
QWidget[themePart="panelTitleBar"] { background:@background@; color:@text@; border:0; border-left:3px solid @focus_border@; }
QToolButton[themePart="panelTitleBar"]::menu-button { background:@background@; border:0; width:14px; }
QGroupBox[themePart="panelTitle"] { background:@background@; color:@text@; border:0; margin:0; padding:0; font-weight:600; }
QGroupBox[themePart="panelTitle"]::title { subcontrol-origin:margin; subcontrol-position:center left; padding:0; }
"""

_MARKET_QSS = """
QWidget#market_dashboard { background:@background@; color:@text@; }
QWidget#market_dashboard QWidget { background:@background@; color:@text@; }
QWidget#market_dashboard QLabel { color:@text@; }
QWidget#market_dashboard QLineEdit, QWidget#market_dashboard QComboBox, QWidget#market_dashboard QSpinBox, QWidget#market_dashboard QDoubleSpinBox, QWidget#market_dashboard QListWidget, QWidget#market_dashboard QTableWidget { background:@input_background@; color:@market_input_text@; border:1px solid @input_border@; border-radius:3px; padding:4px; selection-background-color:@market_selection@; }
QWidget#market_dashboard QPushButton { background:@market_button@; color:@market_button_text@; padding:6px 9px; border:1px solid @market_button_border@; border-radius:4px; }
QWidget#market_dashboard QToolButton:focus, QWidget#market_dashboard QPushButton:focus, QWidget#market_dashboard QComboBox:focus, QWidget#market_dashboard QLineEdit:focus { border:2px solid @focus_border@; }
QWidget#market_dashboard QCheckBox { color:@header_text@; }
QWidget#market_dashboard QHeaderView::section { background:@muted_background@; color:@header_text@; padding:5px; border:0; }
QWidget#market_dashboard QTabBar::tab { background:@muted_background@; color:@header_text@; padding:7px; }
QWidget#market_dashboard QTabBar::tab:selected { background:@tab_selection@; }
QWidget#market_dashboard QLabel#market_title { font-size:@font_market_title@px; font-weight:700; }
QWidget#market_dashboard QLabel#market_message { color:@market_warning@; }
QWidget#market_dashboard QLabel[status="success"] { color:@market_fall@; }
QWidget#market_dashboard QLabel[status="danger"] { color:@market_rise@; }
QWidget#market_dashboard QLabel[status="neutral"] { color:@text@; }
""" + _PANEL_QSS.replace('QWidget[', 'QWidget#market_dashboard QWidget[').replace('QGroupBox[', 'QWidget#market_dashboard QGroupBox[')

_QSS = """
QMainWindow, QScrollArea, QStackedWidget { background: @background@; }
QWidget { background: @background@; font-family: "Microsoft JhengHei UI", "Noto Sans CJK TC", sans-serif; font-size: @font_body@px; color: @text@; }
QScrollArea { border: none; }
QWidget#app_header { border-bottom: 1px solid @table_grid@; padding-bottom: 6px; }
QLabel#header_live_disabled { color: @hint_text@; border:0; padding:2px 6px; font-weight:600; }
QLabel#header_job_state, QLabel#status { color: @hint_text@; }
QFrame[designCard="true"] { background: @input_background@; border: 1px solid @table_grid@; border-radius: 10px; }
QFrame[designCard="true"] QLabel { background: transparent; }
QLabel[designHeading="true"] { font-size: 17px; font-weight: 600; }
QToolButton[designDisclosure="true"] { color: @hint_text@; border: none; padding: 8px 0; }
QToolButton:focus, QPushButton:focus, QComboBox:focus, QLineEdit:focus { border: 2px solid @focus_border@; }
QGroupBox { border: 1px solid @table_grid@; border-radius: 8px; margin-top: 14px; padding: 14px; }
QGroupBox::title { subcontrol-origin: margin; left: 14px; padding: 0 5px; }
QLabel { padding: @space_label@px 0; }
QWidget[resultCard="true"] { background: @input_background@; border: 1px solid @input_border@; border-radius: 6px; }
QLabel[kpiValue="true"] { font-size: 18px; font-weight: bold; }
QListWidget { background: @navigation_background@; color: @navigation_text@; border: none; border-radius: 9px; padding: 9px; outline:0; }
QListWidget:focus { border:1px solid @focus_border@; }
QListWidget::item:focus { outline:0; border:0; }
QListWidget::item { padding: 12px 8px; border-radius: 5px; }
QListWidget::item:selected { background: @navigation_selection@; color: white; }
QPushButton { background: transparent; color: @text@; border: 1px solid @button_border@; border-radius: 6px; padding: @space_button_vertical@px @space_button_horizontal@px; min-height: 20px; }
QPushButton[role="primary"] { background: @primary@; color: white; border: 1px solid @primary@; }
QPushButton[role="taskChoice"]:checked { background:@tab_selection@; color:@text@; border:0; border-bottom:3px solid @focus_border@; }
QPushButton[themePart="strategyTab"] { border:0; border-radius:0; border-bottom:3px solid transparent; background:transparent; }
QPushButton[themePart="strategyTab"]:checked { background:@tab_selection@; color:@text@; border-bottom:3px solid @focus_border@; }
QPushButton[role="danger"] { background: @danger_background@; color: white; border: 1px solid @danger_border@; }
QLabel[prerequisite="true"] { color: @hint_text@; font-size: @font_hint@px; }
QPushButton:hover { background: @button_hover@; }
QPushButton:disabled { background: @muted_background@; color: @disabled_text@; }
QToolButton[themePart="helpButton"] { background: @background@; color: @text@; border: 1px solid @button_border@; border-radius: 4px; padding: 2px 6px; width: 16px; }
QToolButton[themePart="helpButton"]:hover { background: @button_hover@; }
QToolButton[themePart="helpButton"]:focus { border-color: @focus_border@; }
QLineEdit, QPlainTextEdit, QComboBox, QSpinBox { background: @input_background@; border: 1px solid @input_border@; border-radius: 5px; padding: @space_input@px; selection-background-color: @primary@; }
QCheckBox { padding: 7px 0; }
QScrollBar:vertical { background: @input_background@; width: 12px; margin: 0; border: 0; }
QScrollBar:horizontal { background: @input_background@; height: 12px; margin: 0; border: 0; }
QScrollBar::handle:vertical { background: @button_border@; min-height: 28px; border-radius: 4px; margin: 2px; }
QScrollBar::handle:horizontal { background: @button_border@; min-width: 28px; border-radius: 4px; margin: 2px; }
QScrollBar::handle:hover { background: @hint_text@; }
QScrollBar::add-line, QScrollBar::sub-line { width: 0; height: 0; }
QScrollBar::add-page, QScrollBar::sub-page { background: transparent; }
QCheckBox::indicator { width: 15px; height: 15px; border: 1px solid @input_border@; border-radius: 3px; background: @input_background@; }
QCheckBox::indicator:checked { background: @primary@; border-color: @focus_border@; }
QToolButton { border: 1px solid @table_grid@; border-radius: 5px; padding: 5px 8px; }
QTableWidget { background:@input_background@; alternate-background-color:@table_alternate@; gridline-color:@table_grid@; selection-background-color:@market_selection@; selection-color:@text@; }
QHeaderView::section { background:@muted_background@; color:@header_text@; padding:6px; border:0; }
QTabWidget::pane { background:@background@; border:1px solid @table_grid@; }
QTabBar::tab { background:@muted_background@; color:@header_text@; padding:7px 12px; border:1px solid @table_grid@; }
QTabBar::tab:selected { background:@tab_selection@; color:@header_text@; }
QTabBar::tab:hover { background:@button_hover@; }
QTabBar::tab:disabled { color:@disabled_text@; }
QProgressBar { border: 1px solid @input_border@; border-radius: 4px; background: @input_background@; text-align: center; }
QProgressBar::chunk { background: @primary@; }


QPushButton[role="secondary"] { background: transparent; color: @text@; border: 1px solid @button_border@; }
QPushButton[role="secondary"]:hover { background: @button_hover@; }
QPushButton[role="secondary"]:disabled { background: @muted_background@; color: @disabled_text@; }
QPushButton[themePart="strategyTab"] { border:0; border-radius:0; border-bottom:3px solid transparent; background:transparent; }
QPushButton[themePart="strategyTab"]:checked { background:@tab_selection@; color:@text@; border-bottom:3px solid @focus_border@; }
QPushButton[role="onboardingChip"], QPushButton#onboarding_dismiss { padding:2px 8px; min-height:20px; }
QPushButton[role="onboardingChip"][state="done"] { color:@success@; border-color:@success@; }
QPushButton[role="onboardingChip"][state="pending"] { color:@text@; border-color:@button_border@; }
QPushButton[role="onboardingChip"][state="progress"] { color:@warning@; border-color:@warning@; }
QPushButton[role="onboardingChip"][current="true"] { border-bottom:3px solid @focus_border@; }
QWidget[role="asyncStatus"][state="error"] QLabel { color:@danger@; }
QWidget[role="asyncStatus"][state="stale"] QLabel { color:@warning@; }
QWidget[role="asyncStatus"][state="loading"] QLabel { color:@hint_text@; }
QLabel[themePart="pageTitle"] { font-size:@font_page_title@px; font-weight:600; }
QLabel[status="success"] { color:@success@; }
QLabel[status="warning"] { color:@warning@; }
QLabel[status="danger"] { color:@danger@; }
QLabel[status="neutral"] { color:@neutral@; }
QLabel#local_notification[status="neutral"] { background:@notification_info@; color:@notification_text@; padding:10px; border-radius:6px; }
QLabel#local_notification[status="danger"] { background:@notification_error@; color:@notification_text@; padding:10px; border-radius:6px; }
QWidget[feedback="true"] { border:2px solid @success@; }
"""


# Trading window only (UX-2): appended for that window, so the shared application stylesheet stays as it was.
_SHELL_QSS = """
QWidget#trading_top_bar QPushButton { padding: 5px 8px; }
QToolButton[shellBadge="true"] { background:@input_background@; color:@text@; border:1px solid @button_border@; border-radius:6px; padding:4px 5px; }
QToolButton[shellBadge="true"][tone="success"] { color:@success@; border-color:@success@; }
QToolButton[shellBadge="true"][tone="warning"] { color:@warning@; border-color:@warning@; }
QToolButton[shellBadge="true"][tone="danger"] { color:@danger@; border-color:@danger@; }
QToolButton[shellBadge="true"]:focus { border:2px solid @focus_border@; }
QFrame#overview_conclusion { background:@input_background@; border:2px solid @button_border@; border-radius:8px; }
QFrame#overview_conclusion[conclusionKind="emergency"] { border:3px solid @danger@; }
QFrame#overview_conclusion[conclusionKind="pending"], QFrame#overview_conclusion[conclusionKind="paused"] { border-color:@warning@; }
QFrame#overview_conclusion[conclusionKind="ready"] { border-color:@success@; }
QFrame#overview_conclusion QLabel { background:transparent; border:0; font-size:18px; font-weight:600; }
QListWidget#pending_issue_details { border:1px solid @button_border@; }
QListWidget#pending_issue_details[overviewLevel="red"] { border:2px solid @danger@; }
QFrame#trading_feedback_bar { background:@notification_info@; border-radius:6px; }
QFrame#trading_feedback_bar QLabel { background:transparent; color:@notification_text@; }
QFrame#trading_feedback_bar QToolButton { background:transparent; color:@notification_text@; border:0; padding:2px 8px; }
QFrame#trading_feedback_bar QToolButton:focus { border:2px solid @focus_border@; }
QFrame#trading_alert_banner { background:@notification_info@; border:1px solid @focus_border@; border-radius:6px; }
QFrame#trading_alert_banner QLabel { background:transparent; color:@notification_text@; }
QFrame#trading_alert_banner QToolButton { background:transparent; color:@notification_text@; border:0; padding:2px 8px; }
QFrame#trading_alert_banner QToolButton:focus { border:2px solid @focus_border@; }
QLabel#trading_environment_notice[engineWarning="true"] { background:@notification_error@; color:@danger@; border:2px solid @danger@; }
QListWidget#notice_list { background:@input_background@; color:@text@; border:1px solid @button_border@; padding:4px; }
QListWidget#notice_list:focus { border:1px solid @focus_border@; }
QListWidget#notice_list::item { padding:6px 8px; border-radius:0; border-bottom:1px solid @table_grid@; }
QListWidget#notice_list::item:selected { background:@market_selection@; color:@text@; }
QLabel#notice_problems, QLabel#daily_summary_note, QLabel#daily_summary_no_strategies { color:@warning@; font-weight:600; }
QLabel#notice_state[doubtful="true"] { color:@warning@; font-weight:600; }
QListWidget#notice_left_list { background:@input_background@; color:@text@; border:1px solid @warning@; padding:4px; }
QListWidget#notice_left_list:focus { border:1px solid @focus_border@; }
QListWidget#notice_left_list::item { padding:6px 8px; border-radius:0; border-bottom:1px solid @table_grid@; }
QLabel#notice_left_title { color:@warning@; font-weight:600; }
"""


def _performance_qss(theme: str, window: str) -> str:
    """The chart of the performance page takes the colours of the other charts through its Qt properties."""
    colours = CHART_COLORS[theme]
    lines = ''.join(f' qproperty-line{index}:{value};' for index, value in enumerate(colours['overlay'], 1))
    checked = THEMES[theme]
    return (
        f"{window} QWidget#performance_chart {{ qproperty-gridColour:{colours['grid']}; qproperty-textColour:{colours['text']};"
        f" qproperty-mutedColour:{colours['muted']};{lines} }}\n"
        f'{window} QPushButton[periodChoice="true"]:checked {{ background:{checked["tab_selection"]}; color:{checked["header_text"]};'
        f' border:2px solid {checked["neutral"]}; font-weight:600; }}\n'
    )


# Light is also what the window wears before the appearance of the user is known.
_SHELL_QSS += _performance_qss('light', 'QMainWindow#multi_market_window')
_SHELL_QSS += _performance_qss('dark', 'QMainWindow#multi_market_window[appearanceTheme="dark"]')


def _expand(template, theme=DEFAULT_THEME, convention=DEFAULT_CONVENTION):
    result = template
    palette = dict(THEMES[theme])
    palette['market_rise'], palette['market_fall'] = up_down_colors(convention, theme=theme, context='market')
    for name, value in palette.items():
        result = result.replace('@' + name + '@', value)
    for name, value in FONT_SIZES.items():
        result = result.replace('@font_' + name + '@', str(value))
    for name, value in SPACING.items():
        result = result.replace('@space_' + name + '@', str(value))
    return result


def build_app_stylesheet(theme=DEFAULT_THEME, convention=DEFAULT_CONVENTION):
    """Return the application styles (market dashboard styles are widget-scoped)."""
    return _expand(_QSS + _PANEL_QSS, theme, convention)


def build_market_stylesheet(theme=DEFAULT_THEME, convention=DEFAULT_CONVENTION):
    """Return the standalone-capable dark market dashboard styles."""
    return _expand(_MARKET_QSS, theme, convention)


def apply_market_theme(widget):
    """Scope the market dashboard styles to its own widget (preserves standalone look)."""
    widget.setStyleSheet(build_market_stylesheet(*appearance(widget)))


def scale_window_fonts(window, factor):
    """Emulate a larger logical UI font, including the theme's explicit pixel fonts.

    Scoped to one window; never restyle the QApplication or change raster DPI.
    """
    # Regex is needed only by the diagnostic font-scaling helper.
    import re

    def scaled(stylesheet):
        return re.sub(r'font-size:\s*(\d+)px', lambda match: 'font-size:' + str(round(int(match[1]) * factor)) + 'px', stylesheet)

    window.setStyleSheet(scaled(build_app_stylesheet(*appearance(window))))
    window.market.setStyleSheet(scaled(build_market_stylesheet(*appearance(window))))


def apply_theme(target=None):
    """Apply the application theme to `target` (a window: scoped like the former window QSS,
    so independently hosted top-level widgets are unaffected) or, with no widget, to the
    QApplication."""
    if isinstance(target, QWidget) and not target.property('appearanceTheme'):
        theme, convention = load_appearance(getattr(target, 'settings', None))
        target.setProperty('appearanceTheme', theme)
        target.setProperty('appearanceConvention', convention)
    stylesheet = build_app_stylesheet(*(appearance(target) if isinstance(target, QWidget) else (DEFAULT_THEME, DEFAULT_CONVENTION)))
    if isinstance(target, QWidget) and target.objectName() == 'multi_market_window':
        stylesheet += _expand(_SHELL_QSS, *appearance(target))
    if isinstance(target, QWidget):
        if target.styleSheet() != stylesheet:
            target.setStyleSheet(stylesheet)
        for widget in [target] + target.findChildren(QWidget):
            if widget.property('themePart') in ('panelCard', 'panelTitleBar', 'panelTitle'):
                set_theme_property(widget, 'themePart', widget.property('themePart'))
            if widget.objectName() == 'market_dashboard':
                apply_market_theme(widget)
            if widget.objectName() == 'market_terminal':
                _apply_terminal_theme(widget)
            if widget.objectName() == 'sector_board':
                _recolour_cells(widget, widget.colours(widget))
            if isinstance(widget, QLabel) and widget.property('financialSign') is not None:
                _refresh_financial_label(widget)
            if isinstance(widget, QTableWidget):
                for row in range(widget.rowCount()):
                    for column in range(widget.columnCount()):
                        item = widget.item(row, column)
                        if item is not None and item.data(SIGN_ROLE) is not None:
                            _refresh_financial_item(widget, item)
            widget.update()
        return
    app = target or QApplication.instance()
    if app is None:
        raise RuntimeError('A QApplication is required')
    if app.styleSheet() != stylesheet:
        app.setStyleSheet(stylesheet)


def set_theme_property(widget, name, value):
    """Refresh Qt's cached property selectors after a presentation change."""
    widget.setProperty(name, value)
    widget.style().unpolish(widget)
    widget.style().polish(widget)
    widget.update()


def set_status(widget, state):
    if state not in STATUS_COLORS:
        raise ValueError('Unknown status state: ' + str(state))
    set_theme_property(widget, 'status', state)


def status_for_color(color):
    """Bridge the existing stop_presentation colour contract without changing it."""
    return next(state for state, value in STATUS_COLORS.items() if value == color)


_TERMINAL_QSS = """
QWidget#market_terminal QPushButton[terminalPeriod="true"]:checked { background:@tab_selection@; border-color:@focus_border@; }
QWidget#market_terminal QTabWidget#terminal_quote_tabs QTabBar::tab { padding:7px 5px; }
QWidget#market_terminal QPushButton#terminal_status { text-align:left; padding-left:12px; }
QWidget#market_terminal QLabel#terminal_freshness { color:@disabled_text@; }
QWidget#market_terminal QLabel#terminal_freshness[terminalFreshness="LIVE"] { color:@success@; }
QWidget#market_terminal QLabel#terminal_freshness[terminalFreshness="DELAYED"] { color:@warning@; }
QWidget#market_terminal QLabel#terminal_chart_title[terminalDirection="UP"], QWidget#market_terminal QPushButton#terminal_index_title[terminalDirection="UP"] { color:@terminal_rise@; }
QWidget#market_terminal QLabel#terminal_chart_title[terminalDirection="DOWN"], QWidget#market_terminal QPushButton#terminal_index_title[terminalDirection="DOWN"] { color:@terminal_fall@; }
QWidget#market_terminal QLabel#terminal_chart_title[terminalDirection="FLAT"], QWidget#market_terminal QPushButton#terminal_index_title[terminalDirection="FLAT"] { color:@terminal_flat@; }
"""


def _build_terminal_stylesheet(theme, convention, colours, flat):
    """New terminal selectors stay separate from the reviewed legacy QSS bytes."""
    return (
        _expand(_TERMINAL_QSS, theme, convention)
        .replace('@terminal_rise@', QColor(colours[0]).name())
        .replace('@terminal_fall@', QColor(colours[1]).name())
        .replace('@terminal_flat@', QColor(flat).name())
    )


def _recolour_cells(widget, pair):
    """Cells keep the colour they were filled with. After a switch the old rise and fall colour give way to the new ones."""
    previous = widget.property('cellColours')
    widget.setProperty('cellColours', list(pair))
    if previous is None or tuple(previous) == tuple(pair):
        return
    swap = {QColor(old).rgb(): new for old, new in zip(previous, pair)}
    for table in widget.findChildren(QTableWidget):
        with QSignalBlocker(table.model()):  # a colour changes no width, and a fitted column would be measured with every cell
            for item in (table.item(row, column) for row in range(table.rowCount()) for column in range(table.columnCount())):
                if item is None:
                    continue
                for role in (Qt.ItemDataRole.ForegroundRole, Qt.ItemDataRole.BackgroundRole):
                    brush = item.data(role)
                    if brush is not None and brush.color().rgb() in swap:
                        colour = QColor(swap[brush.color().rgb()])
                        colour.setAlpha(brush.color().alpha())
                        item.setData(role, QBrush(colour))
        table.viewport().update()


def _apply_terminal_theme(widget):
    """Apply only the terminal's selectors and refresh changed semantic properties."""
    _recolour_cells(widget, widget.colours(widget))
    stylesheet = _build_terminal_stylesheet(*appearance(widget), widget.colours(widget), widget.palette().text().color())
    if widget.styleSheet() != stylesheet:
        widget.setStyleSheet(stylesheet)
    for target, property_name in ((widget.title, 'terminalDirection'), (widget.index_title, 'terminalDirection'), (widget.freshness, 'terminalFreshness')):
        set_theme_property(target, property_name, target.property(property_name))
    for table in (widget.table, widget.index_table, widget.future_table):
        with QSignalBlocker(table.model()):
            for row in range(table.rowCount()):
                view = widget._view(table.item(row, 0).data(Qt.ItemDataRole.UserRole))
                for column in (2, 3, 4):
                    item = table.item(row, column)
                    if item.text() != ui_text('watch.unknown'):
                        item.setForeground(widget._colour(view))
        table.viewport().update()


_TRADING_PAGE_QSS = '''
QMainWindow#multi_market_window QPushButton[role="primary"] { background:#185db8; color:white; border:1px solid #185db8; }
QMainWindow#multi_market_window QPushButton[role="danger"] { background:#9b1c1c; color:white; border:1px solid #9b1c1c; }
QMainWindow#multi_market_window QPushButton[role="danger"]:disabled,
QMainWindow#multi_market_window QPushButton[role="primary"]:disabled { background:#eef1f5; color:#697587; border:1px solid #b3c4d9; }
QLabel[workspaceTitle="true"] { font-size:20px; font-weight:600; }
QWidget#trading_execution_page[executionEnvironment="LOCAL"] { border:1px solid #9fb0c5; }
QWidget#trading_execution_page[executionEnvironment="BROKER_SIMULATION"] { border:1px solid #26854b; }
QWidget#trading_execution_page[executionEnvironment="LIVE"] { border:2px solid #b52c36; }
QLabel#trading_environment_notice { padding:8px; border-radius:4px; font-weight:600; }
QLabel#trading_environment_notice[executionEnvironment="LOCAL"] { background:#e5edf7; color:#31465d; }
QLabel#trading_environment_notice[executionEnvironment="BROKER_SIMULATION"] { background:#e8f5ec; color:#1b6335; }
QLabel#trading_environment_notice[executionEnvironment="LIVE"] { background:#fff0f0; color:#9c1b24; }
QToolButton[tradingHelp="true"] { border:1px solid #9eafc3; border-radius:4px; padding:3px 6px; color:#31465d; background:#ffffff; }
QToolButton[tradingHelp="true"]:focus { border:2px solid #185db8; }
QLabel#dashboard_red_summary { color:#9b1c1c; background:#fff0ef; font-weight:bold; padding:8px; }
QLabel#dashboard_issues_title { font-weight:bold; font-size:20px; color:#526071; }
QLabel#dashboard_issues_title[overviewLevel="red"] { color:#9b1c1c; }
QListWidget#pending_issue_details { border:1px solid #9fb0c5; background:#eef2f7; color:#526071; }
QListWidget#pending_issue_details[overviewLevel="red"] { border:2px solid #9b1c1c; background:#fff0ef; color:#651414; font-weight:bold; }
QWidget#overview_dashboard QLabel[level="live"] { font-weight:bold; color:#176b36; }
QWidget#overview_dashboard QLabel[level="warning"] { font-weight:bold; color:#805500; }
QWidget#overview_dashboard QLabel[level="muted"] { font-weight:bold; color:#526071; }
QWidget#overview_dashboard QLabel[level="red"] { font-weight:bold; color:#9b1c1c; }
QWidget#sinopac_connection_panel QLabel[sinopacStatus="READY"], QWidget#sinopac_connection_panel QLabel[sinopacStatus="CONNECTED"] { color:#176b36; }
QWidget#sinopac_connection_panel QLabel[sinopacStatus="CONNECTING"], QWidget#sinopac_connection_panel QLabel[sinopacStatus="DISCONNECTING"], QWidget#sinopac_connection_panel QLabel[sinopacStatus="ACTIVATING"] { color:#31465d; }
QWidget#sinopac_connection_panel QLabel[sinopacStatus="DISCONNECTED"], QWidget#sinopac_connection_panel QLabel[sinopacStatus="UNKNOWN"], QWidget#sinopac_connection_panel QLabel[sinopacStatus="NOT_REQUIRED"] { color:#526071; }
QWidget#sinopac_connection_panel QLabel[sinopacStatus="BLOCKED"], QWidget#sinopac_connection_panel QLabel[sinopacStatus="NOT_CONFIGURED"] { color:#805500; }
QWidget#sinopac_connection_panel QLabel[sinopacStatus="FAILED"] { color:#9b1c1c; }
'''


def _apply_trading_page_theme(window):
    """Composition-only scoped trading-page styles; historical builders stay exact."""
    window.setStyleSheet(window.styleSheet() + _TRADING_PAGE_QSS + _expand(_SHELL_QSS, 'light'))


def style_strategy_table(window):
    """Composition-supplied financial styling; trading views own no theme dependency."""
    for row, strategy in enumerate(window.state.strategies):
        item = window.strategies.item(row, 9)
        align_table_item(item, numeric=True)
        set_financial_item(window.strategies, item, strategy.today_pnl)
        if strategy.today_pnl is None:
            item.setForeground(QColor(theme_colors(window.strategies)['disabled_text']))
    for row, strategy in enumerate(window.state.auto_strategies):
        table = window.auto_strategies.table
        colours = theme_colors(table)
        stage, status = table.item(row, 3), table.item(row, 5)
        if stage is not None:
            stage.setForeground(QColor(colours['neutral' if strategy.stage.value == 'BACKTEST' else 'success']))
        if status is not None:
            status.setForeground(QColor(colours['warning' if strategy.run_state.value == 'PAUSED' else 'neutral']))


def style_automatic_controls(window, state):
    controls = window.automatic_controls
    status = 'warning' if state.automatic.state == 'PAUSED_WAITING_RESUME' else 'neutral' if state.automatic.state == 'WAITING_SESSION' else 'success'
    set_financial_label(controls.cards[0], state.daily_pnl if state.financial_facts_verified else None)
    set_status(controls.header, status)
    for label, _, _, _ in controls.panels:
        set_status(label, status)
