import os
import unittest

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from PyQt5.QtCore import QEvent, QPoint, QPointF, Qt
from PyQt5.QtGui import QMouseEvent
from PyQt5.QtTest import QTest
from PyQt5.QtWidgets import QApplication, QRubberBand, QStyle, QStyleOptionViewItem

from libs.agent_image_picker import TaskImagePicker


class TaskImagePickerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def _move_while_pressed(self, viewport, point):
        # Offscreen QTest.mouseMove may not deliver a held button.
        move = QMouseEvent(QEvent.MouseMove, QPointF(point),
                           QPointF(viewport.mapToGlobal(point)),
                           Qt.NoButton, Qt.LeftButton, Qt.NoModifier)
        self.app.sendEvent(viewport, move)

    def test_mouse_click_toggles_one_row_shift_adds_range_and_select_all(self):
        names = ['image%d.png' % index for index in range(7)]
        widget = TaskImagePicker(names, [names[1]], focus_path=names[1],
                                 disabled_reasons={names[2]: 'Occupied'})
        widget.resize(420, 300)
        widget.show()
        self.app.processEvents()
        self.addCleanup(widget.close)
        view = widget.view
        model = view.model()
        self.assertEqual(1, view.currentIndex().row())
        self.assertEqual(Qt.PartiallyChecked, widget.select_all.checkState())

        def choose(row, modifiers=Qt.NoModifier, *, checkbox=False):
            rect = view.visualRect(model.index(row))
            if checkbox:
                option = QStyleOptionViewItem(view.viewOptions())
                option.rect = rect
                option.features |= QStyleOptionViewItem.HasCheckIndicator
                rect = view.style().subElementRect(QStyle.SE_ItemViewItemCheckIndicator,
                                                   option, view)
                self.assertTrue(rect.isValid())
            QTest.mouseClick(view.viewport(), Qt.LeftButton, modifiers, rect.center())

        choose(4)
        self.assertEqual([names[1], names[4]], widget.checked_paths())
        choose(1, Qt.ControlModifier)
        self.assertEqual([names[4]], widget.checked_paths())
        choose(0, Qt.ControlModifier, checkbox=True)
        self.assertEqual([names[0], names[4]], widget.checked_paths())
        choose(4, checkbox=True)
        self.assertEqual([names[0]], widget.checked_paths())
        choose(2)
        choose(2, Qt.ControlModifier, checkbox=True)
        self.assertEqual([names[0]], widget.checked_paths())
        self.assertIn('Occupied', model.index(2).data(Qt.ToolTipRole))

        choose(5)
        choose(3, Qt.ShiftModifier)
        self.assertEqual([names[0], names[3], names[4], names[5]], widget.checked_paths())
        choose(1)
        choose(3, Qt.ControlModifier | Qt.ShiftModifier)
        self.assertEqual([names[0], names[1], names[3], names[4], names[5]],
                         widget.checked_paths())
        QTest.mouseClick(widget.select_all, Qt.LeftButton)
        self.assertEqual([path for path in names if path != names[2]], widget.checked_paths())
        QTest.mouseClick(widget.select_all, Qt.LeftButton)
        self.assertEqual([], widget.checked_paths())

    def test_drag_adds_images_from_row_or_empty_area_without_toggling_start(self):
        names = ['image%d.png' % index for index in range(8)]
        widget = TaskImagePicker(names, [names[1], names[7]], focus_path=names[1],
                                 disabled_reasons={names[2]: 'Occupied'})
        widget.resize(420, 340)
        widget.show()
        self.app.processEvents()
        self.addCleanup(widget.close)
        view = widget.view
        viewport = view.viewport()
        model = view.model()

        def row_point(row, x):
            rect = view.visualRect(model.index(row))
            point = QPoint(x, rect.center().y())
            self.assertTrue(rect.contains(point), rect)
            return point

        def drag(start, end):
            QTest.mousePress(viewport, Qt.LeftButton, Qt.NoModifier, start)
            self._move_while_pressed(viewport, end)
            band = viewport.findChild(QRubberBand)
            self.assertIsNotNone(band)
            self.assertTrue(band.isVisible())
            QTest.mouseRelease(viewport, Qt.LeftButton, Qt.NoModifier, end)
            self.assertFalse(band.isVisible())

        start, end = row_point(1, 24), row_point(5, 140)
        drag(start, end)
        expected = [names[i] for i in (1, 3, 4, 5, 7)]
        self.assertEqual(expected, widget.checked_paths())
        drag(end, start)
        self.assertEqual(expected, widget.checked_paths())

        blank = QPoint(24, viewport.height() - 8)
        self.assertFalse(view.indexAt(blank).isValid())
        drag(blank, row_point(6, 140))
        self.assertEqual([names[i] for i in (1, 3, 4, 5, 6, 7)], widget.checked_paths())

    def test_drag_at_bottom_scrolls_and_preserves_original_anchor(self):
        names = ['image%d.png' % index for index in range(100)]
        widget = TaskImagePicker(names, [names[0]], focus_path=names[0],
                                 disabled_reasons={names[3]: 'Occupied'})
        widget.resize(420, 180)
        widget.show()
        self.app.processEvents()
        self.addCleanup(widget.close)
        view = widget.view
        bar = view.verticalScrollBar()
        viewport = view.viewport()
        edge = QPoint(140, viewport.height() - 2)
        initial_bottom_row = view.indexAt(edge).row()
        initial_scroll = bar.value()
        self.assertGreater(initial_bottom_row, 2)
        origin = view.visualRect(view.model().index(1)).center()

        QTest.mousePress(viewport, Qt.LeftButton, Qt.NoModifier, origin)
        self._move_while_pressed(viewport, edge)
        # The number of scrolling timer ticks is platform-dependent.
        for _ in range(10):
            QTest.qWait(40)
            if view.indexAt(edge).row() > initial_bottom_row:
                break
        bottom_row = view.indexAt(edge).row()
        self.assertGreater(bar.value(), initial_scroll)
        self.assertGreater(bottom_row, initial_bottom_row)
        QTest.mouseRelease(viewport, Qt.LeftButton, Qt.NoModifier, edge)
        self.assertEqual([path for i, path in enumerate(names[:bottom_row + 1]) if i != 3],
                         widget.checked_paths())
        final_scroll = bar.value()
        QTest.qWait(100)
        self.assertEqual(final_scroll, bar.value())

    def test_large_catalog_retains_order_and_only_checks_eligible_rows(self):
        names = ['folder/image%d.png' % index for index in range(13001)]
        widget = TaskImagePicker(names, [names[-1]], focus_path=names[-1],
                                 disabled_reasons={names[2]: 'Occupied'})
        self.addCleanup(widget.close)
        self.assertEqual(13001, widget.view.model().rowCount())
        self.assertEqual([names[-1]], widget.checked_paths())
        widget.select_all.click()
        self.assertEqual(13000, widget.checked_count())
        self.assertEqual(names[3], widget.checked_paths()[2])
        self.assertEqual(names[-1], widget.checked_paths()[-1])
