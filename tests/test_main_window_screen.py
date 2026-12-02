"""Main-window startup placement and display-change regressions."""

import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from PyQt5.QtCore import QEvent, QItemSelectionModel, QObject, QPoint, QPointF, QRect, QSize, Qt
from PyQt5.QtGui import QImage, QRegion
from PyQt5.QtTest import QSignalSpy, QTest
from PyQt5.QtWidgets import QApplication

import labelImg
from libs.constants import SETTING_WIN_POSE, SETTING_WIN_SIZE
from libs.main_window_display import configure_application_display, primary_startup_geometry
from libs.shape import Shape


class StartupGeometryTests(unittest.TestCase):
    def test_saved_secondary_position_cannot_move_startup_off_primary(self):
        primary = QRect(0, 0, 1920, 1032)
        result = primary_startup_geometry(primary, QSize(1100, 680), QPoint(-2300, -200))
        self.assertTrue(primary.contains(result))
        self.assertEqual(QSize(1100, 680), result.size())
        self.assertLessEqual((result.center() - primary.center()).manhattanLength(), 30)

    def test_saved_primary_size_and_position_are_retained(self):
        work_area = QRect(40, 35, 1600, 850)
        saved = QRect(140, 87, 1200, 690)
        self.assertEqual(saved, primary_startup_geometry(
            work_area, saved.size(), saved.topLeft()))

    def test_oversized_or_invalid_settings_fit_smaller_primary_screen(self):
        work_area = QRect(30, 36, 720, 504)
        for size, position in ((QSize(2600, 1550), QPoint(695, 470)),
                               ('bad size', 'bad position')):
            with self.subTest(size=size, position=position):
                result = primary_startup_geometry(work_area, size, position)
                self.assertTrue(result.isValid())
                self.assertTrue(work_area.contains(result), result)


class _MemorySettings:
    def __init__(self, data):
        self.data = dict(data)

    def load(self):
        return True

    def save(self):
        return True

    def get(self, key, default=None):
        return self.data.get(key, default)

    def __getitem__(self, key):
        return self.data[key]

    def __setitem__(self, key, value):
        self.data[key] = value


class _PaintCoverage(QObject):
    def __init__(self, widget):
        super().__init__(widget)
        self.region = QRegion()
        widget.installEventFilter(self)

    def eventFilter(self, source, event):
        if event.type() == QEvent.Paint:
            self.region |= event.region()
        return False

    def covers(self, widget):
        return QRegion(widget.rect()).subtracted(self.region).isEmpty()


class _WindowFixture:
    @classmethod
    def setUpClass(cls):
        app = QApplication.instance()
        if app is None:
            configure_application_display()
            app = QApplication([])
        cls.app = app

    def create_window(self, position=QPoint(-2400, -270), size=QSize(1040, 650)):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        folder = Path(temp.name)
        classes = folder / 'classes.txt'
        classes.write_text('person\n', encoding='utf-8')
        png = QImage(320, 240, QImage.Format_RGB32)
        png.fill(Qt.white)
        path = str(folder / 'sample.png')
        self.assertTrue(png.save(path))
        settings = _MemorySettings({
            SETTING_WIN_POSE: position, SETTING_WIN_SIZE: size,
            'showReleaseTours': False, 'autoCheckUpdates': False,
        })
        with patch.object(labelImg, 'Settings', return_value=settings):
            window = labelImg.MainWindow(defaultPrefdefClassFile=str(classes),
                                         defaultSaveDir=str(folder))
        self.addCleanup(window.close)
        window.setAttribute(Qt.WA_ShowWithoutActivating)
        window.show()
        self.assertTrue(window.loadFile(path))
        if not window.fileModel.rowCount():
            window.fileModel.setStringList([path], scanAnnotations=False)
        index = window.fileModel.index(0)
        with window.restoringFileRow():
            window.filesm.setCurrentIndex(index, QItemSelectionModel.ClearAndSelect)
        self.box = Shape(label='person')
        for x, y in ((32, 24), (128, 24), (128, 96), (32, 96)):
            self.box.addPoint(QPointF(x, y))
        self.box.close()
        window.canvas.loadShapes([self.box])
        window.addLabel(self.box)
        window.canvas.selectShape(self.box)
        window.setZoom(117)
        self.app.processEvents()
        return window, path

    def assert_window_state_unchanged(self, window, path):
        self.assertEqual(path, window.filePath)
        self.assertEqual(0, window.filesm.currentIndex().row())
        self.assertEqual(117, window.zoomWidget.value())
        self.assertEqual(window.MANUAL_ZOOM, window.zoomMode)
        self.assertIs(self.box, window.canvas.selectedShape)
        for control in (window.editButton, window.classFileButton,
                        window.labelShortcutSettingsButton):
            self.assertTrue(control.isVisible(), control.objectName())
        controls = (window.editButton, window.classFileButton,
                    window.labelShortcutSettingsButton)
        common = controls[0].parentWidget()
        positions = [QRect(control.mapTo(common, QPoint()), control.size())
                     for control in controls]
        for i, rect in enumerate(positions):
            for other in positions[i + 1:]:
                self.assertFalse(rect.intersects(other), (rect, other))


class MainWindowRefreshTests(_WindowFixture, unittest.TestCase):
    def test_refresh_repaints_chrome_without_leaving_image_or_moving_window(self):
        window, path = self.create_window()
        # Let the initial show/screen notifications finish before measuring a burst.
        QTest.qWait(400)
        previous = window.frameGeometry()
        toolbar = _PaintCoverage(window.tools)
        sidebar = _PaintCoverage(window.classFileButton)
        files = _PaintCoverage(window.fileListView.viewport())
        refreshed = QSignalSpy(window.displayGuard.refreshed)
        for _ in range(5):
            window.displayGuard.schedule()
        self.assertTrue(refreshed.wait(2500))
        QTest.qWait(350)
        self.assertLessEqual(len(refreshed), 2, 'screen events should be coalesced')
        self.assertTrue(toolbar.covers(window.tools))
        self.assertTrue(sidebar.covers(window.classFileButton))
        self.assertTrue(files.covers(window.fileListView.viewport()))
        self.assertEqual(previous, window.frameGeometry())
        self.assert_window_state_unchanged(window, path)


@unittest.skipUnless(os.environ['QT_QPA_PLATFORM'] == 'windows', 'requires a native Windows desktop')
class NativeMainWindowScreenTests(_WindowFixture, unittest.TestCase):
    def test_startup_goes_to_primary_and_move_round_trip_refreshes_at_each_scale(self):
        primary = self.app.primaryScreen()
        secondary = next((screen for screen in self.app.screens()
                          if screen.devicePixelRatio() != primary.devicePixelRatio()), None)
        if secondary is None:
            self.skipTest('requires two monitors with different DPI scales')
        window, path = self.create_window(secondary.availableGeometry().topLeft() + QPoint(80, 80))
        QTest.qWait(400)
        self.assertIs(primary, window.windowHandle().screen())
        self.assertTrue(primary.availableGeometry().contains(window.frameGeometry()))

        for target in (secondary, primary):
            with self.subTest(screen=target.name(), scale=target.devicePixelRatio()):
                refreshed = QSignalSpy(window.displayGuard.refreshed)
                screen_changed = QSignalSpy(window.windowHandle().screenChanged)
                area = target.availableGeometry()
                window.move(area.center() - QPoint(window.width() // 2, window.height() // 2))
                for _ in range(25):
                    if (window.windowHandle().screen() is target
                            and len(screen_changed) and len(refreshed)):
                        break
                    QTest.qWait(100)
                self.assertIs(target, window.windowHandle().screen())
                self.assertEqual(target.devicePixelRatio(), window.windowHandle().devicePixelRatio())
                self.assertTrue(len(screen_changed), 'did not cross a real screen boundary')
                self.assertTrue(len(refreshed), 'screen transfer did not refresh the window')
                self.assert_window_state_unchanged(window, path)

                window.showMaximized()
                QTest.qWait(250)
                self.assertTrue(window.isMaximized())
                self.assertIs(target, window.windowHandle().screen())
                restored = QSignalSpy(window.displayGuard.refreshed)
                window.showNormal()
                self.assertTrue(restored.wait(2500), 'restoring normal layout did not repaint')
                self.assertFalse(window.isMaximized())
                self.assertIs(target, window.windowHandle().screen())
                self.assert_window_state_unchanged(window, path)
