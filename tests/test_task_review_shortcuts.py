"""Embedded review shortcuts do not require a running agent connection."""
import os
import unittest
from types import SimpleNamespace

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
from PyQt5.QtCore import QPointF, Qt
from PyQt5.QtGui import QImage
from PyQt5.QtTest import QTest
from PyQt5.QtWidgets import QApplication

from libs.agent_review import AgentReviewEditor
from libs.constants import FORMAT_PASCALVOC, FORMAT_YOLO
from libs.shape import Shape


class EmbeddedReview(AgentReviewEditor):
    TASK_SHORTCUTS = True


class TaskReviewShortcutTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.editor = EmbeddedReview()
        self.editor.resize(780, 520)
        self.editor.show()
        self.editor.activateWindow()
        self.addCleanup(self.editor.deleteLater)
        self.addCleanup(self.editor.close)

    def load(self, fmt=FORMAT_PASCALVOC, mappings=()):
        image = QImage(95, 75, QImage.Format_RGB32)
        image.fill(Qt.white)
        shape = Shape('apple')
        shape.points = [QPointF(x, y) for x, y in ((12, 13), (32, 13), (32, 35), (12, 35))]
        shape.close()
        self.editor.set_document(SimpleNamespace(image=image, shapes=[shape], fmt=fmt),
                                 'image.png', ('apple', '果腐病', '干枯症'), mappings)
        self.app.processEvents()
        return shape

    def test_e_uses_selected_type_and_plain_yolo_disallows_obb(self):
        self.load()
        e = self.editor
        QTest.keyClick(e.canvas, Qt.Key_E)
        self.assertTrue(e.canvas.drawing())
        self.assertTrue(e.canvas.canDrawRotatedRect)
        QTest.keyClick(e.canvas, Qt.Key_E)
        self.assertFalse(e.canvas.drawing())
        e.box_type.setCurrentIndex(0)
        e.box_type.activated[int].emit(0)
        QTest.keyClick(e.canvas, Qt.Key_E)
        self.assertTrue(e.canvas.drawing())
        self.assertFalse(e.canvas.canDrawRotatedRect)

        self.load(FORMAT_YOLO)
        self.assertFalse(e.box_type.isEnabled())
        self.assertTrue(e.start_draw(rotated=True))
        self.assertFalse(e.canvas.canDrawRotatedRect)

    def test_tab_and_pinyin_choose_without_relabeling_until_confirmation(self):
        shape = self.load()
        e = self.editor
        e.canvas.selectShape(shape)
        QTest.keyClick(e.canvas, Qt.Key_Tab)
        self.assertIs(e.classes, self.app.focusWidget())
        QTest.keyClick(e.classes, Qt.Key_G)
        self.assertEqual('果腐病', e.classes.currentText())
        QTest.keyClick(e.classes, Qt.Key_G)
        self.assertEqual('干枯症', e.classes.currentText())
        self.assertEqual('apple', shape.label)
        self.assertFalse(e.dirty)
        QTest.keyClick(e.classes, Qt.Key_Return)
        self.assertEqual('干枯症', shape.label)
        self.assertTrue(e.dirty)
        self.assertIs(e.canvas, self.app.focusWidget())

    def test_configured_canvas_shortcut_starts_draw_and_duplicate_supports_undo(self):
        shape = self.load(mappings=({'shortcut': 'G', 'label': '果腐病'},))
        e = self.editor
        QTest.keyClick(e.canvas, Qt.Key_G)
        self.assertTrue(e.canvas.drawing())
        self.assertEqual('果腐病', e.classes.currentText())
        QTest.keyClick(e.canvas, Qt.Key_E)
        self.assertFalse(e.canvas.drawing())
        e.canvas.selectShape(shape)
        QTest.keyClick(e.canvas, Qt.Key_D, Qt.ControlModifier)
        self.assertEqual(2, len(e.canvas.shapes))
        self.assertTrue(e.dirty)
        QTest.keyClick(e.canvas, Qt.Key_Z, Qt.ControlModifier)
        self.assertEqual(1, len(e.canvas.shapes))
        self.assertFalse(e.dirty)
