"""Exercise the actual main window at representative logical client sizes."""

import os
import unittest

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from PyQt5.QtCore import QPoint, QRect, QSize, Qt
from PyQt5.QtTest import QTest

from test_main_window_screen import _WindowFixture


class DisplayLayoutSizeTests(_WindowFixture, unittest.TestCase):
    @staticmethod
    def rect_in(widget, ancestor):
        return QRect(widget.mapTo(ancestor, QPoint()), widget.size())

    def assert_widgets_fit(self, ancestor, widgets):
        rects = []
        for widget in widgets:
            self.assertTrue(widget.isVisible(), widget.objectName())
            rect = self.rect_in(widget, ancestor)
            self.assertTrue(rect.isValid(), (widget.objectName(), rect))
            self.assertTrue(ancestor.rect().contains(rect),
                            (widget.objectName(), rect, ancestor.rect()))
            for earlier in rects:
                self.assertFalse(rect.intersects(earlier), (rect, earlier))
            rects.append(rect)

    def assert_complete_workspace(self, window, path):
        self.assert_window_state_unchanged(window, path)
        self.assert_widgets_fit(window, (window.tools, window.editTools,
                                         window.centralWidget(), window.dock,
                                         window.filedock, window.statusBar()))
        self.assert_widgets_fit(window.tools, (window.autoAnnotationConfidenceSpinBox,))
        self.assert_widgets_fit(window.editTools, (window.boxTypeComboBox,
                                                   window.zoomWidget))
        self.assert_widgets_fit(window.filedock.widget(), (window.prevButton,
                                 window.nextButton, window.playButton,
                                 window.refreshButton, window.fileListView))
        self.assertGreaterEqual(window.scrollArea.viewport().width(), 300)
        self.assertGreaterEqual(window.scrollArea.viewport().height(), 250)

    def test_chrome_and_canvas_fit_common_window_widths_and_resizes(self):
        window, path = self.create_window()
        # Include representative desktop sizes and the smaller logical areas
        # a high-DPI display offers a normal, non-fullscreen application.
        sizes = ((1280, 650), (1280, 720), (1366, 768), (1536, 816),
                 (1920, 1080), (2560, 1440), (3840, 2160), (1280, 752),
                 (1024, 600), (1280, 720))
        for width, height in sizes:
            with self.subTest(width=width, height=height):
                window.resize(width, height)
                QTest.qWait(150)
                self.assertEqual(QSize(width, height), window.size())
                self.assert_complete_workspace(window, path)

    def test_compact_200_percent_desktop_keeps_both_lists_and_panels(self):
        # After taskbar and title, even 960x475 logical client can occur on
        # a 1080p desktop at 200%. Qt must not grow the window taller.
        window, path = self.create_window()
        window.resize(960, 520)
        QTest.qWait(200)
        self.assertEqual(QSize(960, 520), window.size())
        self.assertTrue(window.toolBarBreak(window.editTools))
        self.assert_complete_workspace(window, path)
        window.resize(960, 475)
        QTest.qWait(200)
        self.assertEqual(QSize(960, 475), window.size())
        self.assertEqual(Qt.ToolButtonIconOnly, window.editButton.toolButtonStyle())
        self.assert_complete_workspace(window, path)
        window.resize(1280, 720)
        QTest.qWait(200)
        # Scale simulators can report a desktop too short for the normal row,
        # even though the artificial resize can exceed the display's height.
        if window.screen().availableGeometry().height() > 550:
            self.assertEqual(Qt.ToolButtonTextBesideIcon, window.editButton.toolButtonStyle())
