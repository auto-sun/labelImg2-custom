"""Feedback only: geometry is sampled in image units; cursors use screen units."""
import math
from functools import lru_cache

from PyQt5.QtCore import QPointF, Qt
from PyQt5.QtGui import QColor, QCursor, QPainter, QPainterPath, QPen, QPixmap

from .workspace_theme import THEMES


@lru_cache(maxsize=2)
def small_cursor(panning=False):
    pixmap = QPixmap(20, 20)
    pixmap.fill(Qt.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.Antialiasing)
    # A two-tone silhouette stays legible over both light and dark photographs.
    dark = QColor(THEMES['light']['TEXT'])
    light = QColor(THEMES['light']['SURFACE'])
    path = QPainterPath()
    if panning:
        path.moveTo(5, 16)
        path.lineTo(2, 10)
        path.cubicTo(1, 7, 4, 7, 5, 9)
        path.lineTo(5, 6)
        path.cubicTo(5, 3, 8, 3, 8, 6)
        path.cubicTo(8, 2, 11, 2, 11, 5)
        path.cubicTo(12, 3, 14, 4, 14, 6)
        path.cubicTo(16, 5, 18, 6, 17, 10)
        path.lineTo(16, 14)
        path.lineTo(14, 17)
        path.lineTo(6, 17)
        path.closeSubpath()
        painter.setPen(QPen(dark, 1.5))
        painter.setBrush(light)
        painter.drawPath(path)
    else:
        for x, y, dx, dy in ((10, 2, 0, 1), (10, 18, 0, -1), (2, 10, 1, 0), (18, 10, -1, 0)):
            path.moveTo(10, 10)
            path.lineTo(x, y)
            path.moveTo(x + 3*(dx+dy), y + 3*(dy-dx))
            path.lineTo(x, y)
            path.lineTo(x + 3*(dx-dy), y + 3*(dy+dx))
        for color, width in ((light, 3.5), (dark, 1.5)):
            painter.setPen(QPen(color, width, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
            painter.drawPath(path)
    painter.end()
    return QCursor(pixmap, 10, 10)


def direction(vector):
    angle = math.atan2(vector.y(), vector.x())
    sector = math.floor(angle * 4 / math.pi + .5) % 4
    return (Qt.SizeHorCursor, Qt.SizeFDiagCursor, Qt.SizeVerCursor, Qt.SizeBDiagCursor)[sector]


def corner_cursor(points, index):
    # Bisect unit edges so a wide rectangle still gets a diagonal at its corner.
    corner = points[index]
    vector = QPointF()
    for neighbor in (points[index - 1], points[(index + 1) % len(points)]):
        side = neighbor - corner
        vector += side / max(.0001, math.hypot(side.x(), side.y()))
    return direction(vector)


def edge_cursor(points, pos, scale):
    limit = (4 / max(scale, .01)) ** 2
    cursor = None
    for index, end in enumerate(points):
        start = points[index-1]
        side = end - start
        length_sq = QPointF.dotProduct(side, side)
        if not length_sq:
            continue
        offset = pos - start
        t = QPointF.dotProduct(offset, side) / length_sq
        if 0 <= t <= 1:
            delta = offset - side * t
            distance = QPointF.dotProduct(delta, delta)
            if distance <= limit:
                limit = distance
                cursor = direction(QPointF(-side.y(), side.x()))
    return cursor
