import os
import unittest

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from PyQt5.QtCore import QEvent, QItemSelectionModel, QPoint, QPointF, Qt
from PyQt5.QtGui import QMouseEvent
from PyQt5.QtTest import QTest
from PyQt5.QtWidgets import QAbstractItemView, QApplication

from libs.fileView import CFileView


class FileViewDragScrollTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.view = CFileView()
        self.addCleanup(self.view.deleteLater)
        self.addCleanup(self.view.close)
        self.view.resize(320, 160)
        self.view.setVerticalScrollMode(QAbstractItemView.ScrollPerItem)
        self.paths = ['image_%03d.png' % row for row in range(140)]
        self.view.model().setStringList(self.paths, scanAnnotations=False)
        self.view.show()
        self.app.processEvents()
        self.viewport = self.view.viewport()
        self.bar = self.view.verticalScrollBar()

    def move_with_left_button(self, point, modifiers=Qt.NoModifier):
        # Offscreen QTest.mouseMove may not report that the button is held.
        move = QMouseEvent(QEvent.MouseMove, QPointF(point),
                           QPointF(self.viewport.mapToGlobal(point)),
                           Qt.NoButton, Qt.LeftButton, modifiers)
        self.app.sendEvent(self.viewport, move)

    def row_at_edge(self, downward):
        height = self.viewport.height()
        rows = range(height - 1, -1, -1) if downward else range(height)
        for y in rows:
            index = self.view.indexAt(QPoint(self.viewport.width() // 2, y))
            if index.isValid():
                return index.row()
        self.fail('No visible rows in the file list')

    def selected(self):
        return {index.row() for index in self.view.selectionModel().selectedRows()}

    def wait_for_edge_row(self, previous, downward):
        # Demand actual viewport movement before release, not just a repaint
        # or a selected range that grows only after mouse release.
        for _ in range(20):
            QTest.qWait(35)
            current = self.row_at_edge(downward)
            if (current > previous if downward else current < previous):
                return current
        self.fail('The file list did not continue scrolling while holding the drag at its edge')

    def assert_drag_has_stopped(self, previous_selection):
        released_value = self.bar.value()
        QTest.qWait(130)
        self.assertEqual(released_value, self.bar.value())
        self.assertEqual(previous_selection, self.selected())

    def test_drag_below_viewport_scrolls_down_and_preserves_original_anchor(self):
        model = self.view.model()
        anchor = 1
        skipped = 3
        model.setAgentLockedPaths([self.paths[skipped]], 'Occupied')
        start = self.view.visualRect(model.index(anchor)).center()
        edge = QPoint(self.viewport.width() // 2 + 30, self.viewport.height() + 3)
        initial_last = self.row_at_edge(downward=True)
        initial_value = self.bar.value()
        QTest.mousePress(self.viewport, Qt.LeftButton, Qt.NoModifier, start)
        self.move_with_left_button(edge)
        after_first_tick = self.wait_for_edge_row(initial_last, downward=True)
        bottom = self.wait_for_edge_row(after_first_tick, downward=True)
        self.assertGreater(self.bar.value(), initial_value)

        expected = set(range(anchor, bottom + 1)) - {skipped}
        self.assertEqual(expected, self.selected())
        QTest.mouseRelease(self.viewport, Qt.LeftButton, Qt.NoModifier, edge)
        self.assertEqual(expected, self.selected())
        self.assert_drag_has_stopped(expected)

    def test_ctrl_drag_at_top_scrolls_up_and_keeps_prior_selection(self):
        model = self.view.model()
        anchor = 70
        keep = 110
        self.view.scrollTo(model.index(anchor), QAbstractItemView.PositionAtCenter)
        self.app.processEvents()
        self.view.selectionModel().select(model.index(keep), QItemSelectionModel.Select)
        self.assertEqual({keep}, self.selected())
        start = self.view.visualRect(model.index(anchor)).center()
        edge = QPoint(self.viewport.width() // 2 + 30, 1)
        initial_first = self.row_at_edge(downward=False)
        initial_value = self.bar.value()
        QTest.mousePress(self.viewport, Qt.LeftButton, Qt.ControlModifier, start)
        self.move_with_left_button(edge, Qt.ControlModifier)
        after_first_tick = self.wait_for_edge_row(initial_first, downward=False)
        top = self.wait_for_edge_row(after_first_tick, downward=False)
        self.assertLess(self.bar.value(), initial_value)

        expected = set(range(top, anchor + 1)) | {keep}
        self.assertEqual(expected, self.selected())
        QTest.mouseRelease(self.viewport, Qt.LeftButton, Qt.ControlModifier, edge)
        self.assertEqual(expected, self.selected())
        self.assert_drag_has_stopped(expected)

    def test_pressing_at_edge_without_drag_does_not_scroll(self):
        point = QPoint(self.viewport.width() // 2, self.viewport.height() - 4)
        initial_value = self.bar.value()
        QTest.mousePress(self.viewport, Qt.LeftButton, Qt.NoModifier, point)
        QTest.qWait(130)
        self.assertEqual(initial_value, self.bar.value())
        QTest.mouseRelease(self.viewport, Qt.LeftButton, Qt.NoModifier, point)
        # Qt may scroll once to make a partially visible clicked row fully
        # visible. What must not occur here is continuous edge scrolling.
        self.assert_drag_has_stopped(self.selected())
