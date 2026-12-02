"""Primary-screen startup and mixed-DPI client surface recovery."""

import sys

from PyQt5.QtCore import QCoreApplication, QEvent, QObject, QPoint, QRect, QSize, Qt, QTimer, pyqtSignal
from PyQt5.QtGui import QGuiApplication
from PyQt5.QtWidgets import QWidget


def configure_application_display():
    """Configure Qt before constructing QApplication (source and packaged)."""
    if QCoreApplication.instance() is not None:
        return
    QCoreApplication.setAttribute(Qt.AA_EnableHighDpiScaling, True)
    QCoreApplication.setAttribute(Qt.AA_UseHighDpiPixmaps, True)
    if sys.platform == 'win32':
        # Shortcut-only controls still need their own HWND for Windows IME
        # handling. Qt 5 must not promote the unrelated siblings: multiple
        # native chrome surfaces can leave 1x pixels over 2x after a DPI move.
        QCoreApplication.setAttribute(Qt.AA_DontCreateNativeWidgetSiblings, True)


def primary_startup_geometry(available, saved_size=None, saved_position=None):
    """Return a client size/frame position that fits on the primary display."""
    if not available.isValid():
        available = QRect(0, 0, 1024, 768)
    # QWidget.move() places the outer frame; resize() sizes the client. Leave
    # room on the right and bottom for the non-client Windows frame and title.
    safe = available.adjusted(8, 8, -16, -44)
    if not safe.isValid():
        safe = available
    preferred = QSize(min(1200, int(available.width() * .86)),
                      min(820, int(available.height() * .85)))
    size = saved_size if isinstance(saved_size, QSize) and not saved_size.isEmpty() else preferred
    minimum = QSize(760, 520).boundedTo(safe.size())
    size = size.expandedTo(minimum).boundedTo(safe.size())
    frame = QRect(saved_position if isinstance(saved_position, QPoint) else safe.topLeft(), size)
    if not isinstance(saved_position, QPoint) or not safe.contains(frame):
        frame.moveCenter(safe.center())
    return frame


def place_on_primary(window, saved_size=None, saved_position=None):
    screen = QGuiApplication.primaryScreen()
    geometry = primary_startup_geometry(
        screen.availableGeometry() if screen else QRect(), saved_size, saved_position)
    window.resize(geometry.size())
    window.move(geometry.topLeft())


class MainWindowDisplayGuard(QObject):
    """Repair the existing widget tree after a window is moved between DPIs.

    A screen switch can precede the final client resize and DPI/layout events.
    Repaint the whole client when those events settle, not on every drag step.
    """

    refreshed = pyqtSignal()

    def __init__(self, window, refresh_layout):
        super().__init__(window)
        self._window = window
        self._refresh_layout = refresh_layout
        self._handle = None
        self._screen = None
        self._timer = QTimer(self, singleShot=True, interval=100, timerType=Qt.PreciseTimer)
        self._timer.timeout.connect(self._refresh)
        window.installEventFilter(self)

    def eventFilter(self, watched, event):
        if watched is self._window:
            kind = event.type()
            if kind == QEvent.Show:
                self._bind_window()
                self.schedule()
            elif kind == QEvent.WinIdChange:
                self._bind_window()
            elif kind == QEvent.WindowStateChange:
                self.schedule()
            elif kind == QEvent.Resize and self._timer.isActive():
                # WM_DPICHANGED can result in an additional native resize.
                self.schedule()
        return super().eventFilter(watched, event)

    def _bind_window(self):
        handle = self._window.windowHandle()
        if handle is self._handle:
            return
        if self._handle is not None:
            try:
                self._handle.screenChanged.disconnect(self._screen_changed)
            except (TypeError, RuntimeError):
                pass
        self._handle = handle
        if handle is not None:
            handle.screenChanged.connect(self._screen_changed)
        self._screen_changed(handle.screen() if handle is not None else None)

    def _screen_changed(self, screen):
        if screen is not self._screen:
            if self._screen is not None:
                try:
                    self._screen.logicalDotsPerInchChanged.disconnect(self.schedule)
                    self._screen.geometryChanged.disconnect(self.schedule)
                except (TypeError, RuntimeError):
                    pass
            self._screen = screen
            if screen is not None:
                screen.logicalDotsPerInchChanged.connect(self.schedule)
                screen.geometryChanged.connect(self.schedule)
        self.schedule()

    def schedule(self, *_):
        self._timer.start()

    def _refresh(self):
        window = self._window
        if not window.isVisible() or window.isMinimized():
            return
        # Limit this to this native client surface. A floating dock or dialog
        # can be on a different screen and should not be laid out by us.
        children = [child for child in window.findChildren(QWidget)
                    if child.window() is window and child.isVisibleTo(window)]
        layouts = [widget.layout() for widget in reversed(children) if widget.layout() is not None]
        root = window.layout()
        for layout in layouts:
            layout.invalidate()
        if root is not None:
            root.invalidate()
        self._refresh_layout()
        if root is not None:
            root.activate()
        for layout in reversed(layouts):
            layout.activate()
        # Mark opaque children and scroll-area viewports as dirty too: a
        # parent-only update can leave the old pixels in Qt's backing store.
        for child in children:
            child.update()
        window.update(window.rect())
        self.refreshed.emit()
