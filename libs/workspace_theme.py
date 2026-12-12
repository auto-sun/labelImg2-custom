"""Visual tokens shared by the two workspaces. Never change stored class colours."""
from PyQt5.QtCore import QPointF, QRect, QRectF, QSize, Qt
from PyQt5.QtWidgets import QStyle, QStyledItemDelegate
from PyQt5.QtGui import QColor, QFont, QPainter, QPainterPath, QPen

from .lib import generateColorByText

THEMES = {
    'light': dict(CANVAS='#232428', SIDEBAR='#F7F7F5', SURFACE='#FFFFFF',
                  HOVER='#EFEFEC', SELECTED='#E6F2F0', TEXT='#1C1B1A',
                  MUTED='#6B6966', DIVIDER='#E5E3DF', ACCENT='#0F766E',
                  ON_ACCENT='#FFFFFF', ON_CANVAS='#FFFFFF', SHADOW='#1C1B1A'),
    'dark': dict(CANVAS='#17181A', SIDEBAR='#1F2023', SURFACE='#26272B',
                 HOVER='#2E2F34', SELECTED='#123B36', TEXT='#E8E6E3',
                 MUTED='#9B9894', DIVIDER='#333438', ACCENT='#2DD4BF',
                 ON_ACCENT='#17181A', ON_CANVAS='#E8E6E3', SHADOW='#17181A'),
}
# Painters keep the same mapping across a live switch, including hidden task pages.
colors = THEMES['light'].copy()
DEFAULT_OPACITY = 85
label_opacity = DEFAULT_OPACITY / 100


def set_opacity(percent):
    global label_opacity
    label_opacity = max(0, min(100, percent)) / 100


def ui_font(size=13, numbers=False):
    font = QFont('Consolas' if numbers else 'Microsoft YaHei UI')
    font.setPixelSize(size)
    return font


def translucent(color, opacity):
    result = QColor(color)
    result.setAlphaF(opacity)
    return result


def class_color(label):
    return generateColorByText(label) if label else QColor(colors['ON_CANVAS'])


def outline_color(label, active=False):
    return translucent(class_color(label), 1 if active else max(.30, label_opacity))


def draw_shadow(painter, rect):
    # One soft, offset shadow; the source image itself stays unfiltered.
    painter.fillRect(rect.translated(0, 4).adjusted(-4, 0, 4, 0),
                     translucent(colors['SHADOW'], .24))


def draw_check(painter, x, y, color):
    painter.save()
    painter.setRenderHint(QPainter.Antialiasing)
    painter.setPen(QPen(QColor(color), 1.5, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
    path = QPainterPath(QPointF(x-4, y))
    path.lineTo(x-1, y+3)
    path.lineTo(x+4, y-3)
    painter.drawPath(path)
    painter.restore()


def draw_chip(painter, rect, text, color, active=False):
    painter.save()
    painter.setRenderHint(QPainter.Antialiasing)
    painter.setPen(Qt.NoPen)
    painter.setBrush(translucent(colors['CANVAS'], 1 if active else label_opacity))
    painter.drawRoundedRect(rect, 4, 4)
    painter.setBrush(translucent(color, 1))
    painter.drawEllipse(QPointF(rect.left()+8, rect.center().y()), 3, 3)
    painter.setPen(QColor(colors['ON_CANVAS']))
    painter.drawText(rect.adjusted(16, 0, -8, 0), Qt.AlignVCenter | Qt.AlignLeft | Qt.TextSingleLine, text)
    painter.restore()


class WorkspaceRows(QStyledItemDelegate):
    """Visual rows. The original models retain their paths, counts and status roles."""
    def __init__(self, view, kind='files'):
        super().__init__(view)
        self.view, self.kind = view, kind
        view.setMouseTracking(True)
        view.setItemDelegateForColumn(0, self)

    def sizeHint(self, option, index):
        return QSize(120, 28)

    def paint(self, painter, option, index):
        painter.save()
        painter.setRenderHint(QPainter.Antialiasing)
        selected = bool(option.state & QStyle.State_Selected)
        current = index == self.view.currentIndex() and self.kind != 'labels'
        hover = option.state & QStyle.State_MouseOver
        rect = option.rect
        painter.fillRect(rect, QColor(colors['SELECTED' if current or selected else 'HOVER' if hover else 'SURFACE']))
        if current:
            painter.fillRect(QRect(rect.left(), rect.top(), 2, rect.height()), QColor(colors['ACCENT']))
        body = rect.adjusted(12, 0, -12, 0)
        text, count, check = index.data() or '', '', False
        muted = False
        if self.kind == 'files':
            model = index.model()
            text, _, suffix = text.rpartition(' [')
            count = suffix.rstrip(']')
            check = count not in ('0', '…')
            muted = model.isAgentLocked(index)
            if model.isConfirmed(index):
                text = '✓✓  ' + text
            elif model.isFlagged(index):
                text = '⚑  ' + text
        elif self.kind == 'labels':
            if index.data(Qt.ToolTipRole):
                text, _, count = text.rpartition(' (')
                count = count.rstrip(')')
                painter.setPen(Qt.NoPen)
                painter.setBrush(class_color(text))
                painter.drawEllipse(QPointF(body.left()+4, body.center().y()), 4, 4)
                body.adjust(16, 0, 0, 0)
            else:
                muted = True
        else:
            check = index.data(Qt.UserRole) in ('annotated', 'empty')
            if index.data(Qt.UserRole) == 'annotated':
                text = text.partition(' · ')[-1]
        if count:
            painter.setFont(ui_font(numbers=True))
            painter.setPen(QColor(colors['MUTED']))
            painter.drawText(body, Qt.AlignVCenter | Qt.AlignRight, count)
            body.adjust(0, 0, -max(24, painter.fontMetrics().horizontalAdvance(count))-8, 0)
        if check:
            draw_check(painter, body.right()-8, body.center().y(), translucent(colors['MUTED'], .64))
            body.adjust(0, 0, -24, 0)
        painter.setFont(ui_font())
        painter.setPen(QColor(colors['ACCENT' if selected or current else 'MUTED' if muted else 'TEXT']))
        painter.drawText(body, Qt.AlignLeft | Qt.AlignVCenter,
                         painter.fontMetrics().elidedText(text, self.view.textElideMode(), max(0, body.width())))
        painter.restore()
