"""Read-only paired task snapshots; rollback stays local, never exposed to MCP."""
import json
import os
from collections import Counter

from PyQt5.QtCore import Qt, QSaveFile, QIODevice
from PyQt5.QtGui import QImageReader
from PyQt5.QtWidgets import (QDialog, QFileDialog, QHBoxLayout, QLabel, QListWidget,
                             QMessageBox, QPushButton, QVBoxLayout)

from .agent_changes import load_changes, read_boxes, restore, snapshots
from .agent_tasks import canonical, inside, project_image_name, stamp
from .agent_window import AgentPreview


def export_report(manager, job):
    tr = manager.s.tr_ui
    q = manager.s.queue
    path, _ = QFileDialog.getSaveFileName(manager.w, tr('Export report'), 'task-report.json', 'JSON (*.json)')
    if not path or manager.s.queue is not q:
        return
    try:
        run = manager.runs[job]
        doc = manager.summary(manager.registry.get(job))
        doc.update(seconds=run.clock.elapsed, seconds_per_image=run.image_clock.average,
                   seconds_per_box=run.clock.average, files=[
                       dict(image=project_image_name(r['image'], q.ctx['images']),
                            state=r['state'], reason=r['reason']) for r in q.frames(job)])
        doc['changes'] = []
        for row in load_changes(q, job):
            snap = snapshots(q, job, row['seq'])
            doc['changes'].append(dict(
                image=project_image_name(row['image'], q.ctx['images']),
                restored=bool(row['restored']),
                before=read_boxes(snap['before_data'], q.ctx, row['w'], row['h']),
                after=read_boxes(snap['after_data'], q.ctx, row['w'], row['h'])))
        data = json.dumps(doc, ensure_ascii=False, indent=2).encode('utf-8')
        file = QSaveFile(path if path.lower().endswith('.json') else path + '.json')
        if not file.open(QIODevice.WriteOnly) or file.write(data) != len(data) or not file.commit():
            raise OSError(file.errorString())
    except Exception as exc:
        manager.warn(exc)


class ChangeDialog(QDialog):
    def __init__(self, manager, job):
        super().__init__(manager.w)
        self.manager, self.job, self.q = manager, job, manager.s.queue
        self.tr_ui = tr = manager.s.tr_ui
        self.setWindowTitle(tr('Compare changes'))
        self.resize(1120, 620)
        layout = QVBoxLayout(self)
        panel = QHBoxLayout()
        layout.addLayout(panel, 1)
        self.files = QListWidget()
        self.files.setMaximumWidth(225)
        panel.addWidget(self.files)
        self.previews = []
        for title in ('Before', 'After'):
            column = QVBoxLayout()
            column.addWidget(QLabel(tr(title)))
            preview = AgentPreview()
            self.previews.append(preview)
            column.addWidget(preview, 1)
            panel.addLayout(column, 1)
        self.status = QLabel()
        self.status.setTextFormat(Qt.PlainText)
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        buttons = QHBoxLayout()
        self.one = QPushButton(tr('Restore this image'))
        self.all = QPushButton(tr('Restore this batch'))
        self.one.clicked.connect(lambda: self.rollback(False))
        self.all.clicked.connect(lambda: self.rollback(True))
        buttons.addStretch()
        buttons.addWidget(self.one)
        buttons.addWidget(self.all)
        layout.addLayout(buttons)
        self.files.currentRowChanged.connect(self.display)
        self.refresh(manager.runs[job].page.displayed_row())

    def refresh(self, preferred):
        self.files.clear()
        self.rows = load_changes(self.q, self.job)
        selected = 0
        for i, row in enumerate(self.rows):
            prefix = '↶  ' if row['restored'] else ''
            self.files.addItem(prefix + project_image_name(row['image'], self.q.ctx['images']))
            if row['seq'] == preferred:
                selected = i
        self.all.setEnabled(any(not r['restored'] for r in self.rows))
        self.one.setEnabled(False)
        if self.rows:
            self.files.setCurrentRow(selected)
        else:
            self.status.setText(self.tr_ui('No saved changes to compare'))

    def display(self, index):
        if index < 0:
            return
        self.one.setEnabled(False)
        for preview in self.previews:
            preview.setImage()
        row = self.rows[index]
        try:
            image_path = inside(row['image'], self.q.ctx['images'])
            if stamp(image_path) != row['stamp']:
                raise ValueError('Image changed')
            reader = QImageReader(image_path)
            reader.setAutoTransform(True)
            image = reader.read()
            if image.isNull():
                raise ValueError(reader.errorString())
            record = snapshots(self.q, self.job, row['seq'])
            diff = []
            for preview, key in zip(self.previews, ('before_data', 'after_data')):
                boxes = read_boxes(record[key], self.q.ctx, row['w'], row['h'])
                preview.setImage(image, (row['w'], row['h']))
                diff.append(Counter((name, tuple(map(tuple, pts))) for name, pts in boxes))
                preview.boxes = dict(enumerate(boxes, 1))
                preview.update()
            lines = []
            for sign, changes in (('−', diff[0]-diff[1]), ('+', diff[1]-diff[0])):
                lines.extend('%s %s ×%d' % (sign, name, n)
                             for name, n in Counter(k[0] for k in changes.elements()).items())
            self.status.setText(('↶  ' if row['restored'] else '') + '    '.join(lines))
            self.one.setEnabled(not row['restored'])
        except Exception as exc:
            self.status.setText(str(exc))


    def blocked(self, path, base):
        m = self.manager
        current = m.w.filePath
        return (m.s.queue is not self.q or m.s.row_for(path) < 0 or
                canonical(m.w.annotationBasePathForImage(path)) != canonical(base) or
                (current and (canonical(current) == canonical(path) or
                              canonical(m.w.annotationBasePathForImage(current)) == canonical(base))) or
                m.locked(path, base) or m.legacy_conflict(path, base))

    def rollback(self, batch):
        tr = self.tr_ui
        manager = self.manager
        selected = self.rows[self.files.currentRow()]
        targets = [r for r in (self.rows if batch else [selected]) if not r['restored']]
        prompt = tr('Restore {n} labels? New labels will be archived. Changed or busy images will be skipped.').format(n=len(targets))
        if QMessageBox.question(self, self.windowTitle(), prompt, QMessageBox.Yes | QMessageBox.No,
                                QMessageBox.No) != QMessageBox.Yes:
            return
        if manager.s.queue is not self.q or self.job not in manager.runs:
            return self.reject()
        page = manager.runs[self.job].page
        shown = page.displayed_row()
        if not page.review.dirty and any(r['seq'] == page._review_row for r in targets):
            page.closeReview()
        skipped, done = [], []
        for row in targets:
            try:
                manager._validate_context()
                count = restore(self.q, self.job, row['seq'], self.blocked)
            except Exception as error:
                skipped.append(f"{row['image']}: {error}")
                continue
            manager.s.review_saved(row['image'], count)
            done.append(row['seq'])
        if shown in done:
            manager.browse_frame(self.job, shown)
        self.refresh(selected['seq'])
        message = QMessageBox(self)
        message.setText(tr('Restored: {done} · Skipped: {skip}').format(done=len(done), skip=len(skipped)))
        if skipped:
            message.setDetailedText('\n'.join(skipped))
        message.exec_()
