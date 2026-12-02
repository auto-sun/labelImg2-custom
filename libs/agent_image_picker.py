"""Virtualized, checkable project file picker for agent tasks."""

from PyQt5.QtCore import QAbstractListModel, QEvent, QModelIndex, QPoint, QRect, Qt, QTimer, pyqtSignal
from PyQt5.QtGui import QKeySequence
from PyQt5.QtWidgets import (QAbstractItemView, QApplication, QCheckBox, QListView,
                             QRubberBand, QVBoxLayout, QWidget)


class _TaskImageModel(QAbstractListModel):
    changed = pyqtSignal()

    def __init__(self, paths, selected_paths, disabled_reasons, parent):
        super().__init__(parent)
        self.paths = tuple(dict.fromkeys(paths))
        self.rows = {path: index for index, path in enumerate(self.paths)}
        self.all_rows = set(range(len(self.paths)))
        self.disabled = self._reason_rows(disabled_reasons)
        self.eligible = self.all_rows.difference(self.disabled)
        self.requested = self._path_rows(selected_paths)
        self.checked = self.requested & self.eligible

    def _path_rows(self, paths):
        return {self.rows[path] for path in paths if path in self.rows}

    def _reason_rows(self, reasons):
        return {self.rows[path]: reason for path, reason in (reasons or {}).items()
                if path in self.rows}

    def rowCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.paths)

    def data(self, index, role=Qt.DisplayRole):
        row = index.row()
        if not index.isValid() or not 0 <= row < len(self.paths):
            return None
        path = self.paths[row]
        if role in (Qt.DisplayRole, Qt.UserRole, Qt.AccessibleTextRole):
            return path
        if role == Qt.CheckStateRole:
            return Qt.Checked if row in self.checked else Qt.Unchecked
        if role in (Qt.ToolTipRole, Qt.AccessibleDescriptionRole):
            reason = self.disabled.get(row)
            return path + '\n' + reason if reason else path
        return None

    def flags(self, index):
        if not index.isValid():
            return Qt.NoItemFlags
        if index.row() in self.disabled:
            return Qt.ItemIsUserCheckable
        return Qt.ItemIsEnabled | Qt.ItemIsSelectable | Qt.ItemIsUserCheckable

    def setData(self, index, value, role=Qt.EditRole):
        if role != Qt.CheckStateRole or not index.isValid() or index.row() not in self.eligible:
            return False
        row = index.row()
        requested = self.requested | {row} if value == Qt.Checked else self.requested - {row}
        self._set_requested(requested)
        return True

    def _set_requested(self, requested):
        self.requested = requested
        checked = requested & self.eligible
        changed = checked ^ self.checked
        self.checked = checked
        if changed:
            self.dataChanged.emit(self.index(min(changed)), self.index(max(changed)), [Qt.CheckStateRole])
            self.changed.emit()

    def set_eligible_checks(self, checked):
        self._set_requested((self.requested - self.eligible) | (checked & self.eligible))

    def set_checked_paths(self, selected_paths):
        self._set_requested(self._path_rows(selected_paths))

    def set_disabled_reasons(self, reasons):
        disabled = self._reason_rows(reasons)
        if self.disabled == disabled:
            return
        self.disabled = disabled
        self.eligible = self.all_rows.difference(disabled)
        self.checked = self.requested & self.eligible
        if self.paths:
            self.dataChanged.emit(self.index(0), self.index(len(self.paths) - 1), [])
        self.changed.emit()


class _SelectAllCheckBox(QCheckBox):
    def nextCheckState(self):
        # A partially checked list becomes fully checked when clicked.
        self.setCheckState(Qt.Unchecked if self.checkState() == Qt.Checked else Qt.Checked)


class _TaskImageView(QListView):
    def __init__(self, model, parent):
        super().__init__(parent)
        self.setModel(model)
        self.setSelectionMode(QAbstractItemView.SingleSelection)
        self.setVerticalScrollMode(QAbstractItemView.ScrollPerPixel)
        self.setUniformItemSizes(True)
        self.setTextElideMode(Qt.ElideMiddle)
        self.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self._anchor = -1
        self._shift_base = None
        self._press = None
        self._press_row = -1
        self._press_y = 0
        self._pointer = None
        self._dragging = False
        self._band = QRubberBand(QRubberBand.Rectangle, self.viewport())
        self._band.setAttribute(Qt.WA_TransparentForMouseEvents)
        self._autoscroll = QTimer(self, interval=35)
        self._autoscroll.timeout.connect(self._scroll_drag)
        self.verticalScrollBar().valueChanged.connect(self._paint_band)

    def focus_row(self, row):
        if row in self.model().eligible:
            index = self.model().index(row)
            self.setCurrentIndex(index)
            self.scrollTo(index, QAbstractItemView.PositionAtCenter)
            self._anchor = row

    def reset_range(self):
        self._shift_base = None
        if self.currentIndex().row() in self.model().eligible:
            self._anchor = self.currentIndex().row()

    def _change_selection(self, row, modifiers):
        model = self.model()
        if row not in model.eligible:
            return
        if modifiers & Qt.ShiftModifier:
            if self._anchor not in model.eligible:
                self._anchor = row
            if self._shift_base is None:
                self._shift_base = model.checked.copy()
            first, last = sorted((self._anchor, row))
            selected = self._shift_base | set(range(first, last + 1))
        else:
            self._anchor = row
            self._shift_base = None
            selected = model.checked ^ {row}
        self.setCurrentIndex(model.index(row))
        model.set_eligible_checks(selected)

    def mousePressEvent(self, event):
        if event.button() != Qt.LeftButton:
            super().mousePressEvent(event)
            return
        self._finish_drag()
        self._press = self._pointer = QPoint(event.pos())
        self._press_row = self.indexAt(self._press).row()
        self._press_y = self._press.y() + self.verticalScrollBar().value()
        self.setFocus(Qt.MouseFocusReason)
        event.accept()

    def mouseMoveEvent(self, event):
        if self._press is None:
            super().mouseMoveEvent(event)
            return
        self._pointer = QPoint(event.pos())
        if self._is_drag(self._pointer):
            self._dragging = True
            self._paint_band()
            if not self._autoscroll.isActive():
                self._autoscroll.start()
        event.accept()

    def mouseReleaseEvent(self, event):
        if event.button() != Qt.LeftButton or self._press is None:
            super().mouseReleaseEvent(event)
            return
        end = event.pos()
        if self._is_drag(end):
            self._add_dragged_rows(end)
        else:
            self._change_selection(self._press_row, event.modifiers())
        self._finish_drag()
        event.accept()

    def _is_drag(self, end):
        return self._dragging or (end - self._press).manhattanLength() >= QApplication.startDragDistance()

    def _vertical_span(self, end):
        viewport_last = max(0, self.viewport().height() - 1)
        start = self._press_y - self.verticalScrollBar().value()
        return sorted((start, max(0, min(end.y(), viewport_last))))

    def _paint_band(self, *_):
        if not self._dragging:
            return
        top, bottom = self._vertical_span(self._pointer)
        # This is a one-column list; highlight the entire affected rows
        # even when the mouse is dragged straight up or down.
        rect = self.viewport().rect()
        band = QRect(rect.left(), top, rect.width(), bottom - top + 1)
        self._band.setGeometry(band.intersected(rect))
        self._band.show()

    def _add_dragged_rows(self, end):
        model = self.model()
        first_item = self.visualRect(model.index(0))
        if not first_item.isValid():
            return
        top, bottom = self._vertical_span(end)
        # Rows are uniform and contiguous. Derive both indices in constant
        # time, including the part of the band already scrolled off-screen.
        first = max(0, (top - first_item.top()) // first_item.height())
        last = min(model.rowCount() - 1, (bottom - first_item.top()) // first_item.height())
        if first <= last:
            model.set_eligible_checks(model.checked | set(range(first, last + 1)))
            current = self.indexAt(QPoint(self.viewport().rect().center().x(),
                                           max(0, min(end.y(), self.viewport().height() - 1))))
            if current.row() in model.eligible:
                self.setCurrentIndex(current)
            self.reset_range()

    def _scroll_drag(self):
        if not self._dragging:
            return
        edge = min(20, self.viewport().height() // 3)
        y = self._pointer.y()
        bar = self.verticalScrollBar()
        if y < edge:
            bar.setValue(bar.value() - min(48, edge - y))
        elif y >= self.viewport().height() - edge:
            bar.setValue(bar.value() + min(48, y - self.viewport().height() + edge + 1))

    def _finish_drag(self):
        self._press = self._pointer = None
        self._dragging = False
        self._autoscroll.stop()
        self._band.hide()

    def viewportEvent(self, event):
        if event.type() == QEvent.UngrabMouse and getattr(self, '_press', None) is not None:
            self._finish_drag()
        return super().viewportEvent(event)

    def hideEvent(self, event):
        self._finish_drag()
        super().hideEvent(event)

    def keyPressEvent(self, event):
        if event.matches(QKeySequence.SelectAll):
            self.model().set_eligible_checks(self.model().eligible)
            self.reset_range()
            event.accept()
            return
        if event.key() == Qt.Key_Space and self.currentIndex().isValid():
            self._change_selection(self.currentIndex().row(), event.modifiers())
            event.accept()
            return
        old_row = self.currentIndex().row()
        super().keyPressEvent(event)
        row = self.currentIndex().row()
        if row != old_row:
            if event.modifiers() & Qt.ShiftModifier:
                if self._anchor < 0:
                    self._anchor = old_row
                self._change_selection(row, event.modifiers())
            else:
                # Arrow keys can browse without changing the checked rows.
                self.reset_range()


class TaskImagePicker(QWidget):
    selectionChanged = pyqtSignal()

    def __init__(self, paths, selected_paths=(), *, disabled_reasons=None, focus_path=None,
                 tr=lambda text: text, parent=None):
        super().__init__(parent)
        self._model = _TaskImageModel(paths, selected_paths, disabled_reasons, self)
        self.view = _TaskImageView(self._model, self)
        self.view.setObjectName('taskFiles')
        self.view.setAccessibleName(tr('Task images'))
        self.select_all = _SelectAllCheckBox(tr('Select all'), self)
        self.select_all.setTristate(True)
        self.select_all.clicked.connect(self._toggle_all)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self.select_all, alignment=Qt.AlignLeft)
        layout.addWidget(self.view, 1)
        self._model.changed.connect(self._sync)
        self._sync()
        self.focus_path(focus_path)

    def focus_path(self, path):
        row = self._model.rows.get(path, -1)
        if row not in self._model.eligible:
            row = min(self._model.checked or self._model.eligible, default=-1)
        self.view.focus_row(row)

    def _sync(self):
        count = self.checked_count()
        total = self.eligible_count()
        self.select_all.setEnabled(bool(total))
        self.select_all.setCheckState(Qt.Unchecked if not count else
                                      Qt.Checked if count == total else Qt.PartiallyChecked)
        self.selectionChanged.emit()

    def _toggle_all(self, checked):
        self._model.set_eligible_checks(self._model.eligible if checked else set())
        self.view.reset_range()

    def checked_count(self):
        return len(self._model.checked)

    def eligible_count(self):
        return len(self._model.eligible)

    def checked_paths(self):
        return [self._model.paths[row] for row in sorted(self._model.checked)]

    def set_checked_paths(self, paths):
        self._model.set_checked_paths(paths)
        self.view.reset_range()

    def set_disabled_reasons(self, mapping):
        old = self.view.currentIndex().data(Qt.UserRole)
        self._model.set_disabled_reasons(mapping)
        self.focus_path(old)
        self.view.reset_range()
