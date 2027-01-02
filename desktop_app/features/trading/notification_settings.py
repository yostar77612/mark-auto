"""The setting of the notices (M12-B): whether Windows is told as well. The list in the program always shows everything.

The settings page calls ``add_notification_settings`` with a layout of its own.
"""

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QCheckBox, QGroupBox, QLabel, QLayout, QVBoxLayout

from desktop_app.strings.catalog import ui_text


def _line(name: str, text: str = '') -> QLabel:
    widget = QLabel(text)
    widget.setObjectName(name)
    widget.setTextFormat(Qt.TextFormat.PlainText)
    widget.setWordWrap(True)
    widget.setAccessibleName(text)
    return widget


class NotificationSettings(QGroupBox):
    def __init__(self, desk, parent=None):
        super().__init__(ui_text('noticeui.setting_title'), parent)
        self.setObjectName('notification_settings')
        self.desk = desk
        self._result = ''
        layout = QVBoxLayout(self)
        self.windows = QCheckBox(ui_text('noticeui.setting_windows'))
        self.windows.setObjectName('notice_windows_enabled')
        self.windows.setAccessibleName(ui_text('noticeui.setting_windows'))
        self.windows.setChecked(desk.windows_enabled)
        self.windows.toggled.connect(self._toggled)
        layout.addWidget(self.windows)
        self.alert_windows = QCheckBox(ui_text('noticeui.setting_alert_windows'))
        self.alert_windows.setObjectName('notice_alert_windows_enabled')
        self.alert_windows.setAccessibleName(ui_text('noticeui.setting_alert_windows'))
        self.alert_windows.setChecked(desk.alert_windows_enabled)
        self.alert_windows.toggled.connect(self._alert_toggled)
        layout.addWidget(self.alert_windows)
        layout.addWidget(_line('notice_setting_hint', ui_text('noticeui.setting_hint')))
        self.status = _line('notice_setting_status')
        layout.addWidget(self.status)
        self.refresh()

    def _toggled(self, checked: bool) -> None:
        self._result = self.desk.set_windows_enabled(checked)
        self.refresh()

    def _alert_toggled(self, checked: bool) -> None:
        self._result = self.desk.set_alert_windows_enabled(checked)
        self.refresh()

    def refresh(self) -> None:
        lines = [ui_text('noticeui.setting_' + self._result)] if self._result else []
        if self.desk.send_failed:
            lines.append(ui_text('noticeui.send_failed'))
        text = '\n'.join(lines)
        self.status.setText(text)
        self.status.setAccessibleName(text)
        self.status.setVisible(bool(text))

    def showEvent(self, event) -> None:
        self.refresh()  # a notification may have failed since the page was last open
        super().showEvent(event)


def add_notification_settings(window, layout: QLayout) -> NotificationSettings:
    section = NotificationSettings(window.notice_desk)
    layout.addWidget(section)
    return section
