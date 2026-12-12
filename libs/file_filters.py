"""File filters never remove project rows or reassign an agent receipt."""
import json
import os
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

from PyQt5.QtCore import QItemSelection, QItemSelectionModel, Qt, QTimer
from PyQt5.QtWidgets import (QComboBox, QHBoxLayout, QLineEdit, QMenu, QSizePolicy,
                             QToolButton, QWidget, QWidgetAction)

from .annotation_paths import annotation_base
from .pascal_voc_io import PascalVocReader
from .yolo_obb_io import _iter_records

STATES = ('All images', 'Unlabeled', 'Labeled', 'Empty annotation', 'Marked',
          'Needs review', 'Changed by agent', 'Invalid labels')
SORT = ('File name ↑', 'File name ↓', 'Box count ↓', 'Box count ↑', 'Modified ↓', 'Modified ↑')


def inspect(path, ctx, bindings, stems):
    classes = ctx['classes']
    names = set()
    count, mtime = None, 0
    bad = False
    try:
        base = annotation_base(path, ctx['images'], ctx['labels'], bindings, stems)
        xml, txt = base + '.xml', base + '.txt'
        if os.path.isfile(xml):
            mtime = os.stat(xml).st_mtime_ns
            reader = PascalVocReader(xml, strict=True)
            shapes = reader.getShapes()
            count = len(shapes)
            width, height = reader.getSize()[:2]
            bad = os.path.exists(txt) or min(width, height) <= 0
            for name, points, *_ in shapes:
                names.add(name)
                bad |= name not in classes or any(not (0 <= x <= width and 0 <= y <= height) for x, y in points)
        elif os.path.isfile(txt):
            count = 0
            mtime = os.stat(txt).st_mtime_ns
            for _, cid, coords in _iter_records(txt):
                count += 1
                names.add(classes[cid])
                if len(coords) == 4:
                    x, y, w, h = coords
                    bad |= min(w, h) <= 0
                    coords = [x-w/2, y-h/2, x+w/2, y+h/2]
                bad |= any(not -1e-6 <= v <= 1.000001 for v in coords)
        else:
            mtime = os.stat(path).st_mtime_ns
    except Exception:
        bad = True
    return count, mtime, names, bad


def task_sets(ctx, db_path):
    review, edited = set(), set()
    if not Path(db_path).is_file():
        return review, edited
    try:
        with closing(sqlite3.connect(Path(db_path).as_uri() + '?mode=ro', uri=True, timeout=.25)) as conn:
            key = json.dumps(ctx, ensure_ascii=False, sort_keys=True)
            review.update(r[0] for r in conn.execute("""SELECT f.image FROM frame f JOIN job j ON f.job=j.id
                          WHERE j.context=? AND f.state='review'""", (key,)))
            edited.update(r[0] for r in conn.execute("""SELECT f.image FROM task_changes c JOIN frame f
                          USING(job,seq) JOIN job j ON f.job=j.id WHERE j.context=? AND c.restored=0
                          AND f.state IN ('annotated','empty')""", (key,)))
    except (sqlite3.Error, ValueError):
        pass
    return review, edited


def scan(paths, ctx, bindings, stems, db_path, cancelled):
    rows = {}
    for path in paths:
        if cancelled():
            return None
        rows[path] = inspect(path, ctx, bindings, stems)
    return rows, task_sets(ctx, db_path)


class FileFilters(QWidget):
    def __init__(self, w):
        super().__init__(w)
        self.w = w
        self.generation = 0
        self.pool = ThreadPoolExecutor(max_workers=1)
        self.future = None
        self.order = []
        self.resetting = False
        self.records = {}
        self.review, self.changed = set(), set()
        self.search = QLineEdit()
        self.search.setClearButtonEnabled(True)
        self.search.setMinimumWidth(32)
        self.search.installEventFilter(self)
        self.state = self.combo(STATES)
        self.sort = self.combo(SORT)
        self.options = QToolButton()
        self.options.setPopupMode(QToolButton.InstantPopup)
        self.menu = QMenu(self.options)
        self.options.setMenu(self.menu)
        self.include, self.exclude = self.combo(()), self.combo(())
        for box in (self.include, self.exclude):
            item = QWidgetAction(self.menu)
            item.setDefaultWidget(box)
            self.menu.addAction(item)
            box.setMinimumWidth(180)
        self.create = self.menu.addAction('', self.create_task)
        self.clear = self.menu.addAction('', self.reset)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(3)
        for control in (self.search, self.state, self.sort, self.options):
            layout.addWidget(control, 1 if control is not self.options else 0)
        self.defer = QTimer(self, interval=130, singleShot=True)
        self.defer.timeout.connect(self.apply)
        self.poll = QTimer(self, interval=60)
        self.poll.timeout.connect(self.receive)
        self.search.textChanged.connect(lambda: self.defer.start())
        for box in (self.state, self.sort, self.include, self.exclude):
            box.currentIndexChanged.connect(self.apply)
        w.fileModel.modelReset.connect(self.rebuild)
        self.rebuild()


    def eventFilter(self, obj, event):
        from PyQt5.QtCore import QEvent
        if obj is self.search and event.type() == QEvent.ShortcutOverride:
            event.accept()
            return True
        return super().eventFilter(obj, event)

    @staticmethod
    def combo(keys):
        box = QComboBox()
        box.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        box.addItems(keys)
        return box

    def translate(self):
        tr = self.w.agentSession.tr_ui
        self.search.setPlaceholderText(tr('Search files'))
        for box, keys in ((self.state, STATES), (self.sort, SORT)):
            for i, key in enumerate(keys):
                box.setItemText(i, tr(key))
        self.create.setText(tr('Select results and create task'))
        self.clear.setText(tr('Reset filters'))
        for box, title in ((self.include, 'Contains'), (self.exclude, 'Excludes')):
            current = box.currentData()
            box.blockSignals(True)
            box.clear()
            box.addItem(tr(title) + '…', None)
            for name in self.w.predefinedClasses:
                box.addItem(tr(title) + ': ' + name, name)
            box.setCurrentIndex(max(0, box.findData(current)))
            box.blockSignals(False)
        self.apply()

    def reset(self):
        self.search.clear()
        for box in (self.state, self.include, self.exclude, self.sort):
            box.setCurrentIndex(0)
        self.apply()

    def rebuild(self):
        if self.resetting:
            return
        from .fileView import natural_path_key
        paths = self.w.fileModel.stringList()
        self.order = (sorted(paths, key=natural_path_key) if self.sort.currentIndex() else paths)
        self.invalidate()

    def invalidate(self, *_):
        self.create.setEnabled(False)
        self.records = {}
        self.generation += 1
        self.future = None
        self.poll.stop()
        if self.order or getattr(self.w.fileListView, 'filtered', False):
            self.defer.start()

    def receive(self):
        if not self.future or not self.future.done():
            return
        self.poll.stop()
        result = self.future.result()
        self.future = None
        if result:
            self.records, (self.review, self.changed) = result
            self.apply()

    def apply(self, *_):
        w = self.w
        if not hasattr(w, 'agentSession') or self.resetting:
            return
        state, sort = self.state.currentIndex(), self.sort.currentIndex()
        include, exclude = self.include.currentData(), self.exclude.currentData()
        text = self.search.text().strip().casefold()
        paths = w.fileModel.stringList()
        if not (state or sort or text or include or exclude or getattr(w.fileListView, 'filtered', False)) and paths == self.order:
            self.options.setText(f'{len(paths)} ▾')
            self.create.setEnabled(bool(paths))
            return
        needs = bool(sort >= 2 or state not in (0, 4) or include or exclude)
        if needs and paths and not self.records:
            self.create.setEnabled(False)
            self.options.setText('…')
            if not self.future:
                try:
                    ctx = w.agentSession.context()
                except ValueError:
                    ctx = dict(classes=list(w.predefinedClasses), labels=w.defaultSaveDir, images=w.dirname)
                generation = self.generation
                database = w.agentSession.task_database_path()
                if w.agentSession.queue is not None:
                    database = w.agentSession.queue.db.execute('PRAGMA database_list').fetchone()[2]
                self.future = self.pool.submit(scan, paths, ctx, dict(w.annotationBindings),
                    w.uniqueImageStems, database,
                    lambda: self.generation != generation)
                self.poll.start()
            return
        if w.fileListView._dragAnchor is not None or w._fileSelectionMenuOpen:
            self.defer.start()
            return
        desired = list(self.order)
        if set(desired) != set(paths):
            self.order = desired = list(paths)
        if sort == 1:
            desired.reverse()
        elif sort >= 2:
            def order_key(p):
                value = self.records.get(p, (None, 0))[int(sort >= 4)]
                return value if value is not None else -1
            desired.sort(key=order_key, reverse=sort % 2 == 0)
        selected = {i.data(Qt.EditRole) for i in w.filesm.selectedIndexes()}
        reordered = desired != paths
        if reordered:
            self.resetting = True
            try:
                with w.restoringFileRow():
                    w.fileModel.reorder(desired)
                    if w.filePath in desired:
                        idx = w.fileModel.index(desired.index(w.filePath))
                        w.filesm.setCurrentIndex(idx, QItemSelectionModel.NoUpdate)
                        w.statFile.setText(f'{idx.row()+1}/{len(desired)}')
                    if w.annotationScanIterator is not None and w.annotationScanMode == 'images':
                        w.startAnnotationScan(desired, w.annotationScanShowWarnings)
            finally:
                self.resetting = False
        n = 0
        selection = QItemSelection()
        view = w.fileListView
        view.setUpdatesEnabled(False)
        try:
            for row, path in enumerate(desired):
                idx = w.fileModel.index(row)
                count, _, names, bad = self.records.get(path, (None, 0, (), False))
                ok = (True, count is None and not bad, bool(count), count == 0 and not bad,
                      w.fileModel.isFlagged(idx), path in self.review, path in self.changed, bad)[state]
                visible = (ok and (not include or include in names) and (not exclude or exclude not in names)
                           and text in os.path.basename(path).casefold())
                if view.isRowHidden(row) == visible:
                    view.setRowHidden(row, not visible)
                if visible:
                    n += 1
                    if path in selected and not w.fileModel.isAgentLocked(idx):
                        selection.select(idx, idx)
            if reordered or len(selection) != len(selected):
                w.filesm.select(selection, QItemSelectionModel.ClearAndSelect)
        finally:
            view.setUpdatesEnabled(True)
        view.filtered = n != len(desired)
        self.options.setText(('● ' if include or exclude else '') + f'{n} ▾')
        self.create.setEnabled(n > 0)

    def create_task(self):
        w = self.w
        self.apply()
        if not self.create.isEnabled():
            return
        w.fileListView.selectRowsBetween(0, w.fileModel.rowCount()-1)
        indexes = sorted(w.selectedAvailableFileIndexes(), key=lambda i: i.row())
        if indexes:
            w.agentSession.managed.show_create([i.data(Qt.EditRole) for i in indexes])
