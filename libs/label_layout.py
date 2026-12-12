"""Label-only layout in painter coordinates; the annotation geometry never moves."""
from PyQt5.QtCore import QPointF, QRectF, Qt
from PyQt5.QtGui import QFontMetricsF, QPen
from .workspace_theme import draw_chip


class LabelLayout:
    def __init__(self, area, transform=None):
        # Use logical screen units for both collision tests and rendering.
        # The device pixel ratio belongs to Qt, not to the image zoom.
        self.transform = transform
        self.area = transform.mapRect(area) if transform is not None else area
        self.occupied = {}
        self.step = None
        self.pending = []
        self.active = set()

    def place(self, anchor, width, height):
        a = self.area
        if self.step is None:
            self.step = max(.01, height)
        x = max(a.left(), min(anchor.x(), a.right()-width))
        y = max(a.top(), min(anchor.y()-height, a.bottom()-height))
        best, cost = None, float('inf')
        for offset in (0, 1, -1, 2, -2, 3, -3, 4, -4, 5, -5):
            top = y + offset * height
            if offset and (top < a.top() or top + height > a.bottom()):
                continue
            row = int((top-a.top()) // self.step)
            nearby = [r for j in range(row-1, row+2) for r in self.occupied.get(j, ())]
            for dx in (0, width, -width, 2*width, -2*width):
                left = x + dx
                if dx and (left < a.left() or left + width > a.right()):
                    continue
                rect = QRectF(left, top, width, height)
                penalty = abs(offset) + abs(dx) / height
                if penalty >= cost:
                    continue
                for other in nearby:
                    if other.intersects(rect):
                        overlap = other.intersected(rect)
                        penalty += 100 + overlap.width() * overlap.height()
                        if penalty >= cost:
                            break
                if penalty < cost:
                    best, cost = rect, penalty
            if cost <= 1:
                break
        row = int((best.top()-a.top()) // self.step)
        self.occupied.setdefault(row, []).append(best)
        return best

    def add(self, painter, anchor, text, active=False):
        if self.transform is not None:
            anchor = self.transform.map(anchor)
        font = painter.font()
        metrics = QFontMetricsF(font, painter.device())
        height = metrics.height() + 4
        width = max(1, int(self.area.width()-24))
        text = metrics.elidedText(text, Qt.ElideRight, width)
        if not text or height > self.area.height():
            return
        rect = self.place(anchor, metrics.horizontalAdvance(text)+24, height)
        if active:
            self.active.add(len(self.pending))
        self.pending.append((anchor, rect, text, font, painter.pen().color()))

    def paint(self, painter):
        painter.save()
        if self.transform is not None:
            painter.resetTransform()
        for anchor, rect, text, font, color in self.pending:
            if (rect.bottomLeft() - anchor).manhattanLength() > rect.height()*1.2:
                painter.setPen(QPen(color, 0))
                painter.drawLine(anchor, QPointF(max(rect.left(), min(anchor.x(), rect.right())),
                                                  max(rect.top(), min(anchor.y(), rect.bottom()))))
        for i, (_, rect, text, font, color) in enumerate(self.pending):
            painter.setFont(font)
            draw_chip(painter, rect, text, color, i in self.active)
        painter.restore()
