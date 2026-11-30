"""Editable copy of a finished MCP frame; separate from both live canvases."""
import math
import os
import tempfile

from PyQt5.QtCore import QEvent, QPointF, Qt, QTimer, pyqtSignal
from PyQt5.QtGui import QImageReader, QKeySequence, QPixmap
from PyQt5.QtWidgets import (QHBoxLayout, QLabel, QMessageBox, QPushButton,
                             QScrollArea, QShortcut, QSizePolicy, QVBoxLayout, QWidget)

from .agent_tasks import inside, stamp
from .annotation_converter import _shape_tuple_to_dict
from .canvas import Canvas
from .constants import FORMAT_PASCALVOC, FORMAT_YOLO
from .labelFile import LabelFile
from .labelView import CCommonOrderComboBox
from .lib import generateColorByText
from .pascal_voc_io import PascalVocReader
from .shape import Shape
from .yolo_obb_io import YoloReader, save_yolo_annotations


class ReviewDocument:
    def __init__(self, frame, ctx, target):
        self.path = inside(frame['image'], ctx['images'])
        self.target = inside(target, ctx['labels'])
        self.ctx = ctx
        self.fmt = ctx['format']
        self.classes = tuple(ctx['classes'])
        self.image_stamp = stamp(self.path)
        self.target_stamp = stamp(self.target) if os.path.lexists(self.target) else None
        self.verified = False
        image_reader = QImageReader(self.path)
        image_reader.setAutoTransform(True)
        self.image = image_reader.read()
        if self.image.isNull():
            raise ValueError(image_reader.errorString())

        raw = []
        if self.target_stamp is not None:
            if self.fmt == FORMAT_PASCALVOC:
                reader = PascalVocReader(self.target, strict=True)
                if reader.getSize()[:2] != (self.image.width(), self.image.height()):
                    raise ValueError('XML image dimensions do not match the image.')
                self.verified = reader.verified
            else:
                reader = YoloReader(self.target, self.image.width(),
                                    self.image.height(), self.classes)
                if reader.annotation_format and reader.annotation_format != self.fmt:
                    raise ValueError('The label format has changed.')
            raw = reader.getShapes()
        self.check_unchanged()
        self.width, self.height = self.image.width(), self.image.height()
        self.shapes = []
        for entry in raw:
            data = _shape_tuple_to_dict(entry)
            if any(not math.isfinite(n) for point in data['points'] for n in point):
                raise ValueError('The label has non-finite coordinates.')
            shape = Shape(data['label'], difficult=data['difficult'],
                          paintLabel=True, extra_label=data['extra_text'])
            shape.line_color = shape.fill_color = generateColorByText(shape.label)
            shape.points = [QPointF(x, y) for x, y in data['points']]
            shape.isRotated = data['isRotated']
            shape.direction = data['direction']
            shape.close()
            self.shapes.append(shape)

    def check_unchanged(self):
        image = inside(self.path, self.ctx['images'])
        target = inside(self.target, self.ctx['labels'])
        base, ext = os.path.splitext(target)
        alternate = base + ('.txt' if ext.lower() == '.xml' else '.xml')
        if (stamp(image) != self.image_stamp or os.path.lexists(alternate) or
                (stamp(target) if os.path.lexists(target) else None) != self.target_stamp):
            raise ValueError('The image or annotation has changed outside the review window.')
        if self.ctx.get('preset_revision') and stamp(self.ctx['preset']) != self.ctx['preset_revision']:
            raise ValueError('The project class preset has changed.')

    def save(self, shapes):
        self.check_unchanged()
        folder = os.path.dirname(self.target)
        os.makedirs(folder, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=folder, prefix='.labelimg-review-')
        os.close(fd)
        try:
            data = [dict(label=s.label, points=[(p.x(), p.y()) for p in s.points],
                         difficult=s.difficult, center=s.center, direction=s.direction,
                         isRotated=s.isRotated, extra_text=s.extra_label) for s in shapes]
            if self.fmt == FORMAT_PASCALVOC:
                voc = LabelFile()
                voc.verified = self.verified
                voc.savePascalVocFormat(tmp, data, self.path, None)
            else:
                save_yolo_annotations(tmp, data, self.width, self.height,
                                      self.classes, self.fmt)
            self.check_unchanged()
            if self.target_stamp is not None:
                os.replace(tmp, self.target)
            elif os.name == 'nt':
                os.rename(tmp, self.target)  # Do not replace a newly appeared label.
            else:
                os.link(tmp, self.target)
            self.target_stamp = stamp(self.target)
        finally:
            if os.path.exists(tmp):
                os.remove(tmp)


class AgentReviewEditor(QWidget):
    saved = pyqtSignal(str, int)
    returnToLive = pyqtSignal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.doc = None
        self.history = []
        self.pending = None
        self.saved_state = ()
        self.manual_zoom = False
        self.tr_ui = lambda key: key
        self.heading = QLabel()
        self.heading.setTextFormat(Qt.PlainText)
        self.heading.setWordWrap(True)
        self.heading.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.notice = QLabel()
        self.notice.setTextFormat(Qt.PlainText)
        self.notice.setWordWrap(True)
        self.notice.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.notice.hide()
        self.classes = CCommonOrderComboBox(self)
        self.classes.setMinimumWidth(100)
        self.classes.setSizeAdjustPolicy(self.classes.AdjustToMinimumContentsLengthWithIcon)
        self.classes.setMinimumContentsLength(8)
        self.draw_button = QPushButton()
        self.draw_button.setCheckable(True)
        self.rename_button = QPushButton()
        self.delete_button = QPushButton()
        self.undo_button = QPushButton()
        self.save_button = QPushButton()
        self.live_button = QPushButton()
        self.canvas = Canvas()
        self.scroll = QScrollArea()
        self.scroll.setWidget(self.canvas)
        self.scroll.setWidgetResizable(True)
        self.scroll.viewport().installEventFilter(self)
        self.canvas.shapeChangeStarted.connect(self.begin)
        self.canvas.shapeChangeFinished.connect(self.finish)
        self.canvas.selectionChanged.connect(self.selection_changed)
        self.canvas.shapeClassEditRequested.connect(lambda _: self.classes.setFocus())
        self.canvas.shapeCopied.connect(self.copied_boxes)
        self.canvas.newShape.connect(self.new_box)
        self.canvas.cancelDraw.connect(self.cancel_draw)
        self.canvas.zoomRequest.connect(self.zoom)
        self.canvas.panRequest.connect(self.pan)
        self.draw_button.clicked.connect(self.draw)
        self.rename_button.clicked.connect(self.rename)
        self.delete_button.clicked.connect(self.delete_boxes)
        self.undo_button.clicked.connect(self.undo)
        self.save_button.clicked.connect(self.save)
        self.live_button.clicked.connect(self.returnToLive)
        for keys, fn, scope in (('Delete', self.delete_boxes, self.canvas),
                                ('Ctrl+S', self.save, self), ('Ctrl+Z', self.undo, self),
                                ('E', self.toggle_draw, self.canvas),
                                ('Return', self.rename, self.classes)):
            shortcut = QShortcut(QKeySequence(keys), scope)
            shortcut.setContext(Qt.WidgetWithChildrenShortcut if scope is self
                                else Qt.WidgetShortcut)
            shortcut.activated.connect(fn)
        self.draw_button.setFocusPolicy(Qt.NoFocus)
        self.rename_button.setFocusPolicy(Qt.NoFocus)
        self.delete_button.setFocusPolicy(Qt.NoFocus)
        self.undo_button.setFocusPolicy(Qt.NoFocus)
        top = QHBoxLayout()
        top.addWidget(self.classes, 1)
        for button in (self.draw_button, self.rename_button, self.delete_button):
            top.addWidget(button)
        for button in (self.draw_button, self.rename_button, self.delete_button,
                       self.undo_button, self.save_button, self.live_button):
            button.setAutoDefault(False)
        bottom = QHBoxLayout()
        bottom.addWidget(self.live_button)
        bottom.addStretch()
        bottom.addWidget(self.undo_button)
        bottom.addWidget(self.save_button)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self.heading)
        layout.addLayout(top)
        layout.addWidget(self.scroll, 1)
        layout.addWidget(self.notice)
        layout.addLayout(bottom)

    def translate(self, tr):
        self.tr_ui = tr
        for button, key in ((self.draw_button, 'Draw box'),
                            (self.rename_button, 'Change box class'),
                            (self.delete_button, 'Delete'),
                            (self.undo_button, 'Undo'),
                            (self.save_button, 'Save'),
                            (self.live_button, 'Back to live preview')):
            button.setText(tr(key))

    def set_document(self, doc, name, classes, shortcuts):
        self.doc = doc
        self.history.clear()
        self.pending = None
        self.manual_zoom = False
        self.heading.setText(self.tr_ui('Reviewing: {image}').format(image=name))
        self.notice.hide()
        self.classes.clear()
        self.classes.addItems(list(classes))
        self.classes.setShortcutMappings(shortcuts)
        self.canvas.loadPixmap(QPixmap.fromImage(doc.image))
        doc.image = None
        self.canvas.loadShapes(doc.shapes)
        self.cancel_draw()
        self.saved_state = self.signature(self.canvas.shapes)
        self.update_controls()
        self.canvas.setFocus(Qt.OtherFocusReason)
        self.fit()
        QTimer.singleShot(0, self.fit)

    def eventFilter(self, obj, event):
        if obj is self.scroll.viewport() and event.type() == QEvent.Resize:
            QTimer.singleShot(0, self.fit)
        return super().eventFilter(obj, event)

    def fit(self):
        pixmap = self.canvas.pixmap
        if self.doc is not None and not self.manual_zoom and not pixmap.isNull():
            area = self.scroll.viewport()
            self.set_scale(min(max(1, area.width() - 20) / pixmap.width(),
                               max(1, area.height() - 20) / pixmap.height()))

    def set_scale(self, scale):
        self.canvas.scale = max(0.001, scale)
        self.canvas.adjustSize()
        self.canvas.update()

    def zoom(self, delta):
        self.manual_zoom = True
        self.set_scale(max(0.01, min(8.0, self.canvas.scale + delta / 1500)))

    def pan(self, dx, dy):
        for bar, delta in ((self.scroll.horizontalScrollBar(), dx),
                           (self.scroll.verticalScrollBar(), dy)):
            bar.setValue(bar.value() + delta)

    @staticmethod
    def signature(shapes):
        return tuple((s.label, tuple((p.x(), p.y()) for p in s.points),
                      s.direction, s.isRotated) for s in shapes)

    @property
    def dirty(self):
        return self.doc is not None and self.signature(self.canvas.shapes) != self.saved_state

    def begin(self):
        if self.pending is None and self.doc is not None:
            self.pending = [shape.copy() for shape in self.canvas.shapes]

    def finish(self):
        if self.pending is not None:
            if self.signature(self.pending) != self.signature(self.canvas.shapes):
                self.history.append(self.pending)
                del self.history[:-20]
            self.pending = None
        self.update_controls()

    def update_controls(self):
        selected = bool(self.canvas.selectedShapes)
        self.rename_button.setEnabled(selected)
        self.delete_button.setEnabled(selected)
        self.undo_button.setEnabled(bool(self.history))
        self.save_button.setEnabled(self.dirty)

    def selection_changed(self):
        shape = self.canvas.selectedShape
        if shape and self.classes.findText(shape.label) >= 0:
            self.classes.setCurrentText(shape.label)
        self.update_controls()

    def toggle_draw(self):
        self.draw(not self.draw_button.isChecked())

    def draw(self, checked):
        if self.doc is None:
            return
        if not checked:
            self.cancel_draw()
            return
        self.draw_button.setChecked(True)
        self.canvas.canDrawRotatedRect = self.doc.fmt != FORMAT_YOLO
        self.canvas.setEditing(Canvas.CREATE)
        self.canvas.setFocus(Qt.OtherFocusReason)

    def cancel_draw(self):
        self.draw_button.setChecked(False)
        self.canvas.current = None
        self.canvas.setEditing(Canvas.EDIT)

    def new_box(self, _):
        name = self.classes.currentText()
        color = generateColorByText(name)
        shape = self.canvas.setLastLabel(name, color, color)
        shape.paintLabel = True
        self.cancel_draw()
        self.canvas.selectShape(shape)

    def copied_boxes(self, copies):
        for shape in copies:
            shape.paintLabel = True
        self.update_controls()

    def rename(self):
        self.begin()
        for shape in self.canvas.selectedShapes:
            shape.label = self.classes.currentText()
            shape.line_color = shape.fill_color = generateColorByText(shape.label)
        self.canvas.update()
        self.finish()

    def delete_boxes(self):
        self.begin()
        self.canvas.deleteSelected()
        self.finish()

    def undo(self):
        if self.history:
            self.cancel_draw()
            self.canvas.deSelectShape()
            shapes = self.history.pop()
            for shape in shapes:
                shape.selected = False
                shape.paintLabel = True
            self.canvas.loadShapes(shapes)
            self.update_controls()

    def save(self):
        if not self.dirty:
            return True
        try:
            self.doc.save(self.canvas.shapes)
        except Exception as error:
            self.notice.setText(self.tr_ui('Could not save review: {error}').format(error=error))
            self.notice.show()
            return False
        self.saved_state = self.signature(self.canvas.shapes)
        self.update_controls()
        self.notice.setText(self.tr_ui('Review saved'))
        self.notice.show()
        self.saved.emit(self.doc.path, len(self.canvas.shapes))
        return True

    def can_leave(self):
        if not self.dirty:
            return True
        choice = QMessageBox.question(
            self, self.tr_ui('Review image'),
            self.tr_ui('Save your corrections before leaving this image?'),
            QMessageBox.Save | QMessageBox.Discard | QMessageBox.Cancel, QMessageBox.Save)
        return choice == QMessageBox.Discard or (choice == QMessageBox.Save and self.save())

    def clear(self):
        self.cancel_draw()
        self.doc = self.pending = None
        self.canvas.loadPixmap(QPixmap())
        self.history.clear()
