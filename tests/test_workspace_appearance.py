"""Live workspace appearance: no dataset or system preference writes."""
import os
import tempfile
import unittest
from unittest.mock import patch

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
from PyQt5.QtCore import QEvent, QPoint, QPointF, QRectF, QSize, Qt
from PyQt5.QtGui import QImage, QMouseEvent, QPainter, QPixmap
from PyQt5.QtWidgets import QApplication, QSlider

import labelImg
from libs import workspace_theme as theme
from libs.canvas import Canvas
from libs.canvas_cursor import corner_cursor, edge_cursor
from libs.label_layout import LabelLayout
from libs.shape import Shape
from libs.settings import Settings


def example_box():
    shape = Shape('test', paintLabel=True)
    shape.points = [QPointF(x, y) for x, y in
                    [(30, 50), (210, 50), (210, 150), (30, 150)]]
    shape.isRotated = False
    shape.close()
    return shape


class AppearanceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.addCleanup(theme.set_opacity, round(theme.label_opacity * 100))
        self.addCleanup(theme.colors.update, theme.colors.copy())
        self.addCleanup(self.app.setPalette, self.app.palette())

    def test_live_switch_and_settings_roundtrip(self):
        with tempfile.TemporaryDirectory() as folder:
            def launch():
                settings = Settings()
                settings.path = os.path.join(folder, 'test.pkl')
                with patch.object(labelImg, 'Settings', return_value=settings):
                    return labelImg.MainWindow()

            w = launch()
            try:
                ctl = w.appearance
                self.assertEqual(85, ctl.slider.value())
                canvas = w.canvas
                actions = list(w.tools.actions())
                swatch = theme.class_color('test')
                for mode in ('dark', 'light', 'dark'):
                    next(a for a in ctl.group.actions() if a.data() == mode).trigger()
                    self.assertEqual(theme.THEMES[mode], theme.colors)
                    self.assertIn(theme.colors['CANVAS'], w.scrollArea.styleSheet())
                    self.assertIn(theme.colors['ACCENT'], w.agentSession.managed.tabs.styleSheet())
                    self.assertEqual(swatch, theme.class_color('test'))
                self.assertIs(w.canvas, canvas)
                self.assertEqual(actions, list(w.tools.actions()))
                self.assertEqual(1, len(w.findChildren(QSlider, 'opacitySlider')))
                ctl.slider.setValue(12)
                self.assertEqual('12%', ctl.value.text())
                self.assertEqual(.12, theme.label_opacity)
                with patch('libs.appearance.system_scheme', return_value='light'):
                    ctl.choose('system')
                    self.assertEqual('light', ctl.scheme)
            finally:
                w.close()
                w.deleteLater()
            with patch('libs.appearance.system_scheme', return_value='dark'):
                w = launch()
                try:
                    self.assertEqual('system', w.appearance.mode)
                    self.assertEqual('dark', w.appearance.scheme)
                    self.assertEqual(12, w.appearance.slider.value())
                    with patch('libs.appearance.system_scheme', return_value='light'):
                        w.appearance.refresh()
                        self.assertEqual('light', w.appearance.scheme)
                finally:
                    w.close()
                    w.deleteLater()

    def test_alpha_on_rendered_label_and_line(self):
        shape = example_box()
        shape.scale = 1
        for percent, selected, hovered in [(0, False, False), (85, False, False),
                                           (100, False, False), (0, True, False),
                                           (0, False, True)]:
            theme.set_opacity(percent)
            shape.selected = selected
            image = QImage(260, 200, QImage.Format_ARGB32)
            image.fill(Qt.transparent)
            painter = QPainter(image)
            layout = LabelLayout(QRectF(image.rect()))
            try:
                shape.paint(painter, layout, hovered=hovered)
                layout.paint(painter)
            finally:
                painter.end()
            chip = layout.pending[0][1]
            alpha = 255 if selected or hovered else round(255*percent/100)
            self.assertAlmostEqual(alpha, image.pixelColor(int(chip.right()-5),
                                                        int(chip.center().y())).alpha(), delta=1)
            self.assertAlmostEqual(max(alpha, 77), image.pixelColor(120, 50).alpha(), delta=1)

    def test_hover_directions_zoom_and_pan(self):
        c = Canvas()
        c.shapes = [example_box()]
        c.pixmap = QPixmap(240, 200)

        def move(x, y):
            c.mouseMoveEvent(QMouseEvent(QEvent.MouseMove, QPointF(x*c.scale, y*c.scale),
                                         Qt.NoButton, Qt.NoButton, Qt.NoModifier))
            return c.cursor()

        for zoom in (0.5, 1, 2):
            c.scale = zoom
            c.resize(int(240*zoom), int(200*zoom))
            self.assertEqual(Qt.SizeFDiagCursor, move(30, 50).shape())
            self.assertEqual(Qt.SizeBDiagCursor, move(210, 50).shape())
            self.assertEqual(Qt.SizeVerCursor, move(120, 50).shape())
            self.assertEqual(Qt.SizeHorCursor, move(210, 100).shape())
            cursor = move(120, 100)
            self.assertEqual(QSize(20, 20), cursor.pixmap().size())
            self.assertEqual(QPoint(10, 10), cursor.hotSpot())
        for event, buttons in ((QEvent.MouseButtonPress, Qt.LeftButton),
                               (QEvent.MouseButtonRelease, Qt.NoButton)):
            ev = QMouseEvent(event, QPointF(100, 80), Qt.LeftButton, buttons, Qt.AltModifier)
            if buttons:
                c.mousePressEvent(ev)
                self.assertNotEqual(cursor.pixmap().cacheKey(), c.cursor().pixmap().cacheKey())
                self.assertEqual(QSize(20, 20), c.cursor().pixmap().size())
            else:
                c.mouseReleaseEvent(ev)
                self.assertIn(c.cursor().shape(), (Qt.ArrowCursor, Qt.BitmapCursor))
        c.close()

    def test_rotated_directions(self):
        points = [QPointF(60, 0), QPointF(120, 60), QPointF(60, 120), QPointF(0, 60)]
        self.assertEqual(Qt.SizeVerCursor, corner_cursor(points, 0))
        self.assertEqual(Qt.SizeHorCursor, corner_cursor(points, 1))
        self.assertEqual(Qt.SizeBDiagCursor, edge_cursor(points, QPointF(90, 30), 1))
