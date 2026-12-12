"""User appearance preferences and native Windows title-bar integration."""
import ctypes
import sys

from PyQt5.QtCore import QEvent, QObject, Qt, QTimer
from PyQt5.QtWidgets import (QActionGroup, QApplication, QHBoxLayout, QLabel,
                             QSlider, QWidget, QWidgetAction)

from .workspace_theme import colors, DEFAULT_OPACITY, set_opacity, ui_font


def system_scheme():
    if sys.platform == 'win32':
        import winreg
        try:
            path = r'Software\Microsoft\Windows\CurrentVersion\Themes\Personalize'
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, path) as key:
                value, _ = winreg.QueryValueEx(key, 'AppsUseLightTheme')
                return 'dark' if value == 0 else 'light'
        except OSError:
            pass
    return 'light'


def native_caption(widget):
    if sys.platform != 'win32' or sys.getwindowsversion().build < 22000:
        return
    try:
        hwnd = ctypes.c_void_p(int(widget.winId()))
        set_attribute = ctypes.windll.dwmapi.DwmSetWindowAttribute
        for attribute, key in ((35, 'SIDEBAR'), (36, 'TEXT')):
            # Windows COLORREF is 0x00BBGGRR, unlike Qt's 0xAARRGGBB.
            rgb = bytes.fromhex(colors[key][1:])
            value = ctypes.c_uint32(int.from_bytes(rgb, 'little'))
            if set_attribute(hwnd, attribute, ctypes.byref(value), ctypes.sizeof(value)):
                return
    except (AttributeError, OSError, RuntimeError, ctypes.ArgumentError):
        pass


class Appearance(QObject):
    def __init__(self, window, apply_theme):
        super().__init__(window)
        self.window = window
        self.settings = window.settings
        self.apply_theme = apply_theme
        self.scheme = None
        self.menu = window.menus.settings.addMenu('Appearance')
        self.group = QActionGroup(self.menu)
        for key, text in (('light', 'Light'), ('dark', 'Dark'), ('system', 'Follow system')):
            action = self.menu.addAction(text)
            action.setCheckable(True)
            action.setData(key)
            self.group.addAction(action)
        self.group.triggered.connect(lambda action: self.choose(action.data()))
        self.menu.addSeparator()
        self._slider()
        window.languageManager.applyWidget(window.menus.settings)
        self.monitor = QTimer(self, interval=1500)
        self.monitor.timeout.connect(self.refresh)
        # Do not run Python for every Qt event (including teardown of other
        # windows). Only watch this workspace and its transient native windows.
        window.installEventFilter(self)
        if sys.platform == 'win32':
            QApplication.instance().focusWindowChanged.connect(self._focus_window)
        self.choose(self.settings.get('workspaceTheme', 'light'), save=False)

    def choose(self, mode, save=True):
        self.mode = mode if mode in ('light', 'dark', 'system') else 'light'
        for action in self.group.actions():
            action.setChecked(action.data() == self.mode)
        if self.mode == 'system' and sys.platform == 'win32':
            self.monitor.start()
        else:
            self.monitor.stop()
        self.refresh()
        if save:
            self.settings['workspaceTheme'] = self.mode
            self.settings.save()

    def refresh(self):
        scheme = system_scheme() if self.mode == 'system' else self.mode
        if scheme == self.scheme:
            return
        self.scheme = scheme
        self.apply_theme(self.window, scheme)
        for widget in QApplication.topLevelWidgets():
            if widget.isVisible() and self._has_caption(widget):
                native_caption(widget)

    def _has_caption(self, widget):
        return (isinstance(widget, QWidget) and widget.isWindow()
                and widget.windowType() in (Qt.Window, Qt.Dialog, Qt.Tool)
                and not widget.windowFlags() & Qt.FramelessWindowHint
                and (widget is self.window or self.window.isAncestorOf(widget)))

    def eventFilter(self, obj, event):
        if event.type() == QEvent.Show:
            native_caption(obj)
        return False

    def _focus_window(self, handle):
        if handle is None or handle.type() not in (Qt.Dialog, Qt.Window, Qt.Tool):
            return
        owner = handle.transientParent()
        if owner is not None and owner == self.window.windowHandle():
            native_caption(handle)

    def _slider(self):
        row = QWidget()
        row.setObjectName('opacityRow')
        layout = QHBoxLayout(row)
        layout.setContentsMargins(12, 8, 12, 8)
        layout.setSpacing(8)
        label = QLabel('Label opacity')
        self.slider = QSlider(Qt.Horizontal)
        self.slider.setObjectName('opacitySlider')
        self.slider.setMinimumWidth(112)
        label.setBuddy(self.slider)
        self.value = QLabel()
        self.value.setFont(ui_font(numbers=True))
        self.value.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        self.value.setFixedWidth(self.value.fontMetrics().horizontalAdvance('100%')+4)
        for widget in (label, self.slider, self.value):
            layout.addWidget(widget)
        action = QWidgetAction(self.menu)
        action.setDefaultWidget(row)
        self.menu.addAction(action)
        self.slider.setRange(0, 100)
        saved = self.settings.get('labelOpacity', DEFAULT_OPACITY)
        self.slider.setValue(saved if type(saved) is int and 0 <= saved <= 100 else DEFAULT_OPACITY)
        self._opacity(self.slider.value(), save=False)
        self.slider.valueChanged.connect(self._opacity)
        self.slider.sliderReleased.connect(self.settings.save)

    def _opacity(self, percent, save=True):
        from .canvas import Canvas
        from .agent_window import AgentPreview
        set_opacity(percent)
        self.value.setText(f'{percent}%')
        if save:
            self.settings['labelOpacity'] = percent
            if not self.slider.isSliderDown():
                self.settings.save()
            for view in self.window.findChildren((Canvas, AgentPreview)):
                view.update()
