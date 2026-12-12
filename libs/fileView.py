# -*- coding: utf-8 -*-
from __future__ import absolute_import

import os
import re
import sys
from PyQt5.QtGui import *
from PyQt5.QtCore import *
from PyQt5.QtWidgets import *
from .constants import FORMAT_PASCALVOC
from .pascal_voc_io import PascalVocReader, XML_EXT
from .yolo_obb_io import YOLO_EXT, count_yolo_objects
from .shortcut_input import disable_ime_for_shortcuts

_NATURAL_TOKEN_RE = re.compile(r'(\d+)')
PENDING_ANNOTATION_COUNT = -1

def natural_path_key(path):
    """Sort text alphabetically and every digit run by integer value."""
    normalized = str(path).replace('\\', '/').casefold()
    tokens = []
    for token in _NATURAL_TOKEN_RE.split(normalized):
        if not token:
            continue
        if token.isdigit():
            tokens.append((0, int(token), len(token)))
        else:
            tokens.append((1, token))
    return tuple(tokens)


class CFileListModel(QStringListModel):
    agentLocksChanged = pyqtSignal()
    labelsChanged = pyqtSignal()

    def reorder(self, paths):
        records = dict(zip(self.stringList(), self.dispList))
        self.dispList = [records[p] for p in paths]
        super().setStringList(paths)

    def __init__(self, parent = None):
        super(CFileListModel, self).__init__(parent)
        
        self.dispList = []
        self._totalAnnotationCount = 0
        self._flaggedPaths = set()
        self._agentLocked = set()
        self._agentLockText = ''

    def setAgentLockedPaths(self, paths, tooltip):
        locked = {self._pathKey(p) for p in paths}
        if locked == self._agentLocked and tooltip == self._agentLockText:
            return
        locksChanged = locked != self._agentLocked
        self._agentLocked = locked
        self._agentLockText = tooltip
        if self.rowCount():
            self.dataChanged.emit(self.index(0),self.index(self.rowCount()-1),
                                  [Qt.DisplayRole,Qt.ForegroundRole,Qt.BackgroundRole,Qt.ToolTipRole])
        if locksChanged:
            self.agentLocksChanged.emit()

    def isAgentLockedPath(self,path):
        return bool(path) and bool(self._agentLocked) and self._pathKey(path) in self._agentLocked

    def isAgentLocked(self,index):
        return index.isValid() and self.isAgentLockedPath(super().data(index,Qt.EditRole))

    def hasAgentLocks(self):
        return bool(self._agentLocked)

    def flags(self,index):
        flags=super().flags(index)
        if self.isAgentLocked(index):
            return flags & ~(Qt.ItemIsSelectable | Qt.ItemIsEnabled)
        return flags

    @staticmethod
    def _pathKey(path):
        """Return a stable key for keeping per-image UI state on refresh."""
        return os.path.normcase(os.path.abspath(str(path)))
    
    def parseOne(self, s, openedDir=None, defaultSaveDir=None,
                 annotationFormat=FORMAT_PASCALVOC):
        if callable(getattr(self, 'annotationPathResolver', None)):
            annotationBasePath = self.annotationPathResolver(s)
        elif openedDir is not None and defaultSaveDir is not None:
            relname = os.path.relpath(s, openedDir)
            relname = os.path.splitext(relname)[0]
            annotationBasePath = os.path.join(defaultSaveDir, relname)
        else:
            annotationBasePath = os.path.splitext(s)[0]
        xmlPath = annotationBasePath + XML_EXT
        yoloPath = annotationBasePath + YOLO_EXT
        candidates = ((xmlPath, 'xml'), (yoloPath, 'txt'))
        if annotationFormat != FORMAT_PASCALVOC:
            candidates = tuple(reversed(candidates))

        for annotationPath, kind in candidates:
            if not os.path.isfile(annotationPath):
                continue
            try:
                if kind == 'xml':
                    count = len(PascalVocReader(annotationPath).getShapes())
                else:
                    count = count_yolo_objects(annotationPath)
            # A malformed annotation must not crash the recursive file-list
            # scan. Loading the image later shows the detailed parser error.
            except Exception:
                count = None
            return [os.path.split(s)[1], count, False]

        return [os.path.split(s)[1], None, False]

    def setStringList(self, strings, openedDir=None, defaultSaveDir=None,
                      annotationFormat=FORMAT_PASCALVOC,
                      scanAnnotations=True):
        # Rebuilding the list is necessary after model annotation and format
        # conversion so counts stay current. Preserve both ordinary saves
        # and explicit confirmations for images still in the list.
        savedByPath = {}
        for path, info in zip(self.stringList(), self.dispList):
            saved = info[2]
            confirmed = len(info) > 3 and info[3]
            if saved or confirmed:
                savedByPath[self._pathKey(path)] = saved, confirmed

        self.dispList = []

        for s in strings:
            if scanAnnotations:
                info = self.parseOne(
                    s, openedDir, defaultSaveDir, annotationFormat)
            else:
                # Display the image immediately. Annotation counts are filled
                # by the background scanner so large projects never block the
                # GUI while every XML/TXT is opened.
                info = [os.path.split(s)[1],
                        PENDING_ANNOTATION_COUNT, False]
            info[2], confirmed = savedByPath.get(self._pathKey(s), (False, False))
            info.append(confirmed)
            self.dispList.append(info)

        self._totalAnnotationCount = sum(
            info[1] for info in self.dispList
            if isinstance(info[1], int) and info[1] > 0)
        return super(CFileListModel, self).setStringList(strings)

    def updateAnnotationCount(self, row, imagePath, count):
        """Apply one background scan result without marking it verified."""
        if row < 0 or row >= len(self.dispList):
            return False
        index = self.index(row)
        modelPath = self.data(index, Qt.EditRole)
        if self._pathKey(modelPath) != self._pathKey(imagePath):
            return False
        info = self.dispList[row]
        oldCount = info[1] if isinstance(info[1], int) else 0
        newCount = count if isinstance(count, int) else None
        self._totalAnnotationCount -= max(0, oldCount)
        self._totalAnnotationCount += max(0, newCount or 0)
        info[1] = newCount
        self.dispList[row] = info
        self.dataChanged.emit(
            index, index, [Qt.DisplayRole, Qt.BackgroundRole])
        return True

    def resetAnnotationCounts(self):
        """Clear cached counts without rebuilding a large QStringListModel."""
        for info in self.dispList:
            info[1] = PENDING_ANNOTATION_COUNT
        self._totalAnnotationCount = 0
        if self.rowCount():
            self.dataChanged.emit(
                self.index(0), self.index(self.rowCount() - 1),
                [Qt.DisplayRole, Qt.BackgroundRole])

    def annotationCount(self, index):
        """Return the cached object count for one image, or zero."""
        row = index.row() if index is not None else -1
        if row < 0 or row >= len(self.dispList):
            return 0
        count = self.dispList[row][1]
        return count if isinstance(count, int) and count > 0 else 0

    def totalAnnotationCount(self):
        """Return the total number of valid boxes cached by the file list."""
        return self._totalAnnotationCount

    def setFlaggedPaths(self, paths):
        """Restore review marks by full path so sorting and refresh keep them."""
        self._flaggedPaths = {
            self._pathKey(path) for path in paths if isinstance(path, str)}
        if self.rowCount():
            self.labelsChanged.emit()
            self.dataChanged.emit(
                self.index(0), self.index(self.rowCount() - 1),
                [Qt.BackgroundRole, Qt.ToolTipRole])

    def flaggedPaths(self):
        return sorted(self._flaggedPaths)

    def isConfirmed(self, index):
        if not index.isValid() or not 0 <= index.row() < len(self.dispList):
            return False
        return bool(self.dispList[index.row()][3])

    def setConfirmed(self, index, confirmed):
        if not index.isValid() or not 0 <= index.row() < len(self.dispList):
            return False
        confirmed = bool(confirmed)
        info = self.dispList[index.row()]
        if info[3] != confirmed:
            info[3] = confirmed
            self.dataChanged.emit(index, index, [Qt.BackgroundRole])
        return True

    def isFlagged(self, index):
        if index is None or not index.isValid():
            return False
        return self._pathKey(self.data(index, Qt.EditRole)) in self._flaggedPaths

    def setFlagged(self, index, flagged):
        if index is None or not index.isValid():
            return False
        key = self._pathKey(self.data(index, Qt.EditRole))
        if flagged:
            self._flaggedPaths.add(key)
        else:
            self._flaggedPaths.discard(key)
        self.labelsChanged.emit()
        self.dataChanged.emit(
            index, index, [Qt.BackgroundRole, Qt.ToolTipRole])
        return True

    def data(self, index, role):
        if not index.isValid() or not 0 <= index.row() < len(self.dispList):
            return None
        item = self.dispList[index.row()]
        pathname, count = item[0], item[1]
        locked = role in (Qt.DisplayRole,Qt.ToolTipRole,Qt.BackgroundRole) and self.isAgentLocked(index)
        if role == Qt.DisplayRole:
            if count == PENDING_ANNOTATION_COUNT:
                res_str = '%s […]' % (pathname,)
            elif count is None:
                res_str = '%s [0]' % (pathname,)
            else:
                if count == 0:
                    res_str = '%s [BG]' % (pathname,)
                else:
                    res_str = '%s [%d]' % (pathname, count)
            return ('[MCP] ' if locked else '') + res_str
        elif role == Qt.ToolTipRole:
            path = super(CFileListModel, self).data(index, Qt.EditRole)
            if locked:
                return self._agentLockText + '\n' + path
            return (u'待确认标签\n%s' % path
                    if self.isFlagged(index) else path)
        elif role == Qt.BackgroundRole:
            if locked:
                return QBrush(QColor(218,218,218))
            if self.isConfirmed(index):
                return QBrush(Qt.green)
            if self.isFlagged(index):
                return QBrush(QColor(255, 210, 210))
            if item[1] is None: # or item[1] == 0:
                brush = QBrush(Qt.transparent)
            else:
                brush = QBrush(Qt.lightGray)
            if item[2]:
                brush = QBrush(Qt.green)
            return brush
        else:
            return super(CFileListModel, self).data(index, role)

    def setData(self, index, value, role = None):

        if index.row() < 0:
            return super(CFileListModel, self).setData(index, value, role)

        if role == Qt.BackgroundRole:
            if index.row() < len(self.dispList):
                info = self.dispList[index.row()]
                oldCount = info[1] if isinstance(info[1], int) else 0
                newCount = value if isinstance(value, int) else 0
                self._totalAnnotationCount -= max(0, oldCount)
                self._totalAnnotationCount += max(0, newCount)
                info[1] = value
                info[2] = True
                self.dispList[index.row()] = info
                self.dataChanged.emit(index, index, [Qt.DisplayRole, Qt.BackgroundRole])
                self.labelsChanged.emit()
                return True

        return super(CFileListModel, self).setData(index, value, role)


class CFileItemEditDelegate(QStyledItemDelegate):
    def __init__(self, parent):
        super(CFileItemEditDelegate, self).__init__(parent)

    def createEditor(self, parent, option, index):
        editor = QLineEdit(parent)
        editor.setReadOnly(True)
        return editor

    def paint(self, painter, option, index):
        model = index.model()
        locked = model.isAgentLocked(index)
        confirmed = model.isConfirmed(index) and not locked
        flagged = model.isFlagged(index) and not locked and not confirmed
        if confirmed or flagged:
            # Preserve the dominant status color even on the selected row.
            option = QStyleOptionViewItem(option)
            option.palette.setColor(
                QPalette.Highlight, model.data(index, Qt.BackgroundRole).color())
            option.palette.setColor(
                QPalette.HighlightedText, QColor(Qt.black))
        super(CFileItemEditDelegate, self).paint(painter, option, index)
        if option.state & QStyle.State_Selected:
            border = (QColor('#17783a') if confirmed else
                      QColor('#96363d') if flagged else
                      option.palette.color(QPalette.Active, QPalette.Highlight))
            painter.save()
            painter.setPen(QPen(border, 2))
            painter.drawRect(option.rect.adjusted(1, 1, -1, -1))
            painter.restore()


class CFileView(QListView):
    deleteSequence = 'Del'

    def isDeleteKey(self, event):
        from PyQt5.QtGui import QKeySequence
        return self.deleteSequence and QKeySequence(int(event.modifiers()) | event.key()) == QKeySequence(self.deleteSequence)
    deleteImageRequested = pyqtSignal()

    def __init__(self, parent = None):
        super(CFileView, self).__init__(parent)
        self.rightClickSelectionInProgress = False
        self._leftPressActive = False
        self._pendingCenter = False
        self._dragOrigin = None
        self._dragAnchor = None
        self._dragAnchorOffset = 0
        self._dragPointer = None
        self._dragging = False
        self._dragSelection = None
        self._dragAdd = False
        self._band = QRubberBand(QRubberBand.Rectangle,self.viewport())
        self._band.setAttribute(Qt.WA_TransparentForMouseEvents)
        self._dragScrollTimer = QTimer(self, interval=35)
        self._dragScrollTimer.timeout.connect(self._scrollFileDrag)
        self.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.setEditTriggers(QAbstractItemView.NoEditTriggers)
        
        model = CFileListModel(self)
        self.setModel(model)
        model.modelAboutToBeReset.connect(self._finishFileDrag)
        self.verticalScrollBar().valueChanged.connect(self._trackFileDragScroll)
        disable_ime_for_shortcuts(self)

        delegate = CFileItemEditDelegate(self)
        self.setItemDelegateForColumn(0, delegate)

    def focusInEvent(self, event):
        super(CFileView, self).focusInEvent(event)
        disable_ime_for_shortcuts(self)

    def scrollContentsBy(self, dx, dy):
        super(CFileView, self).scrollContentsBy(dx, dy)
        if dx or dy:
            # Qt normally copies the cached pixels and only repaints the
            # newly exposed strip. Redraw visible rows from the model as
            # well, so a stale Windows backing store cannot show old rows
            # at positions that already hit-test to new images.
            self.viewport().update()

    def currentChanged(self, current, previous):
        super(CFileView, self).currentChanged(current, previous)
        self.viewport().update()

    def centerCurrentRow(self, index):
        # QListView finishes its click selection on release. Moving the row
        # out from under the pointer before then can select a different row.
        if self._leftPressActive:
            self._pendingCenter = True
        else:
            self.scrollTo(index, QAbstractItemView.PositionAtCenter)

    def mouseReleaseEvent(self, event):
        if event.button() != Qt.LeftButton or self._dragOrigin is None:
            super().mouseReleaseEvent(event)
            return
        index = self.indexAt(self._dragOrigin)
        self._dragScrollTimer.stop()
        dragged = self._dragging or (
            (event.pos()-self._dragOrigin).manhattanLength() >= QApplication.startDragDistance())
        modifiers=event.modifiers()
        if dragged:
            self.updateRubberSelection(event.pos())
        elif index.isValid() and index.flags() & Qt.ItemIsSelectable:
            sm=self.selectionModel()
            if modifiers & Qt.ShiftModifier and self.currentIndex().isValid():
                self.selectRowsBetween(self.currentIndex().row(),index.row(),self._dragAdd)
            elif modifiers & Qt.ControlModifier:
                sm.select(index,QItemSelectionModel.Toggle)
            else:
                sm.setCurrentIndex(index,QItemSelectionModel.ClearAndSelect)
        recenter = self._pendingCenter and not dragged
        self._finishFileDrag()
        if recenter:
            self.centerCurrentRow(self.currentIndex())
        self.setFocus(Qt.MouseFocusReason)
        event.accept()

    def selectRowsBetween(self,first,last,add=False):
        model=self.model()
        first, last = sorted((first, last))
        selection = QItemSelection()
        if not model.hasAgentLocks() and not getattr(self, 'filtered', False):
            selection.select(model.index(first), model.index(last))
        else:
            begin = None
            for row in range(first, last + 2):
                idx = model.index(row)
                selectable = row <= last and not self.isRowHidden(row) and bool(idx.flags() & Qt.ItemIsSelectable)
                if selectable and begin is None:
                    begin = idx
                elif not selectable and begin is not None:
                    selection.select(begin, model.index(row - 1))
                    begin = None
        if add and self._dragSelection is not None:
            selection.merge(self._dragSelection, QItemSelectionModel.Select)
        self.selectionModel().select(selection, QItemSelectionModel.ClearAndSelect)

    def rowAtVertical(self,pos):
        model = self.model()
        if not model.rowCount():
            return None
        viewport = self.viewport().rect()
        x = viewport.center().x()
        y = max(0, min(viewport.bottom(), pos.y()))
        index = self.indexAt(QPoint(x, y))
        if index.isValid():
            return index.row()
        last = model.index(model.rowCount() - 1)
        last_rect = self.visualRect(last)
        if last_rect.isValid() and last_rect.bottom() < y:
            return last.row()
        # Scroll-per-item can leave a blank strip below the last visible row
        # while there are still more rows below. Don't jump to the whole list.
        for distance in range(1, max(y, viewport.bottom() - y) + 1):
            for nearby in (y - distance, y + distance):
                if 0 <= nearby <= viewport.bottom():
                    index = self.indexAt(QPoint(x, nearby))
                    if index.isValid():
                        return index.row()
        return None

    def updateRubberSelection(self,pos):
        row=self.rowAtVertical(pos)
        if self._dragAnchor is not None and row is not None:
            self.selectRowsBetween(self._dragAnchor,row,self._dragAdd)
        start = QPoint(self._dragOrigin)
        if self._dragAnchor is not None:
            item = self.visualRect(self.model().index(self._dragAnchor))
            if item.isValid():
                start.setY(item.top() + self._dragAnchorOffset)
        # The anchor sticks to the starting image, even after it scrolls off-screen.
        self._band.setGeometry(QRect(start, pos).normalized().intersected(self.viewport().rect()))
        self._band.show()

    def _fileDragScrollStep(self):
        if not self._dragging or self._dragPointer is None or self._dragAnchor is None:
            return 0
        height = self.viewport().height()
        edge = min(28, height // 3)
        y = self._dragPointer.y()
        bar = self.verticalScrollBar()
        if edge and y < edge and bar.value() > bar.minimum():
            direction, depth = -1, edge - y
        elif edge and y >= height - edge and bar.value() < bar.maximum():
            direction, depth = 1, y - (height - edge) + 1
        else:
            return 0
        step = min(36, depth) if self.verticalScrollMode() == QAbstractItemView.ScrollPerPixel else (1 if depth < edge // 2 else 2)
        return direction * step

    def _scrollFileDrag(self):
        step = self._fileDragScrollStep()
        if not step:
            self._dragScrollTimer.stop()
            return
        bar = self.verticalScrollBar()
        bar.setValue(bar.value() + step)

    def _trackFileDragScroll(self, _value):
        if self._dragging and self._dragPointer is not None:
            self.updateRubberSelection(self._dragPointer)

    def _finishFileDrag(self):
        self._dragScrollTimer.stop()
        self._band.hide()
        self._dragOrigin = self._dragAnchor = self._dragPointer = self._dragSelection = None
        self._dragging = self._leftPressActive = self._pendingCenter = False

    def mouseMoveEvent(self,event):
        if self._dragOrigin is not None:
            self._dragPointer = QPoint(event.pos())
            if (self._dragging or
                    (event.pos()-self._dragOrigin).manhattanLength()>=QApplication.startDragDistance()):
                self._dragging = True
                self.updateRubberSelection(self._dragPointer)
                if self._fileDragScrollStep():
                    if not self._dragScrollTimer.isActive():
                        self._dragScrollTimer.start()
                else:
                    self._dragScrollTimer.stop()
            event.accept()
            return
        super().mouseMoveEvent(event)

    def viewportEvent(self, event):
        if event.type() == QEvent.UngrabMouse and getattr(self, '_dragOrigin', None) is not None:
            self._finishFileDrag()
        return super().viewportEvent(event)

    def hideEvent(self, event):
        self._finishFileDrag()
        super().hideEvent(event)

    def event(self, event):
        # The main window also uses Delete for removing selected boxes.  Claim
        # the shortcut only while File List itself has focus so the two
        # operations never conflict.
        if (event.type() == QEvent.ShortcutOverride and
                self.isDeleteKey(event)):
            event.accept()
            return True
        return super(CFileView, self).event(event)

    def keyPressEvent(self, event):
        if self.isDeleteKey(event) and self.currentIndex().isValid():
            event.accept()
            self.deleteImageRequested.emit()
            return
        navigationKey = event.key() in (Qt.Key_Up, Qt.Key_Down)
        super(CFileView, self).keyPressEvent(event)
        if navigationKey and self.currentIndex().isValid():
            # Loading the new image focuses the canvas; keep keyboard list
            # navigation active so repeated Up/Down presses remain usable.
            self.setFocus(Qt.ShortcutFocusReason)

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            self._finishFileDrag()
            self._leftPressActive=True
            self._dragOrigin=event.pos()
            self._dragAnchor=self.rowAtVertical(event.pos())
            if self._dragAnchor is not None:
                index = self.model().index(self._dragAnchor)
                self._dragAnchorOffset = event.pos().y() - self.visualRect(index).top()
            self._dragAdd=bool(event.modifiers() & Qt.ControlModifier)
            self._dragSelection=self.selectionModel().selection() if self._dragAdd else None
            self.setFocus(Qt.MouseFocusReason)
            event.accept()
            return
        # Loading a newly clicked image gives focus to the canvas. Restore it
        # after the synchronous selection change so a following Delete key is
        # handled by File List, as the user expects.
        self.rightClickSelectionInProgress = event.button() == Qt.RightButton
        if self.rightClickSelectionInProgress:
            index=self.indexAt(event.pos())
            if self.selectionModel().isSelected(index) or self.model().isAgentLocked(index):
                self.rightClickSelectionInProgress=False
                self.setFocus(Qt.MouseFocusReason)
                event.accept()
                return
        self._leftPressActive = event.button() == Qt.LeftButton
        self._pendingCenter = False
        try:
            super(CFileView, self).mousePressEvent(event)
        finally:
            self.rightClickSelectionInProgress = False
        self.setFocus(Qt.MouseFocusReason)

