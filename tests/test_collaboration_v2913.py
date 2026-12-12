"""Desktop workflow regressions on isolated, synthetic label projects."""
import os
import time
import unittest
from unittest.mock import patch

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
from PyQt5.QtCore import Qt, QPointF, QRect, QRectF
from PyQt5.QtGui import QKeySequence
from PyQt5.QtTest import QTest
from PyQt5.QtWidgets import QMessageBox
import test_managed_agent_tasks as fixtures
from libs.agent_compare import ChangeDialog
from libs.agent_changes import restore, load_changes
from libs.label_layout import LabelLayout
from libs.main_window_display import primary_startup_geometry
from libs.agent_tasks import resolve_class
from libs.edit_memory import EditMemory


class CollaborationTests(unittest.TestCase):
    setUpClass = classmethod(fixtures.ManagedAgentTests.setUpClass.__func__)
    setUp = fixtures.ManagedAgentTests.setUp
    image = fixtures.ManagedAgentTests.image
    label = fixtures.ManagedAgentTests.label
    call = fixtures.ManagedAgentTests.call
    make = fixtures.ManagedAgentTests.make
    credentials = staticmethod(fixtures.ManagedAgentTests.credentials)
    ORIGINAL = fixtures.ManagedAgentTests.ORIGINAL
    OWNER_A = fixtures.ManagedAgentTests.OWNER_A

    def test_exact_name_preview_patch_restore_and_protection(self):
        self.label(2).write_bytes(self.ORIGINAL)
        self.label(3).write_bytes(self.ORIGINAL)
        job = self.make('names', 'rework', 2, 3)
        frame = self.call('claim_task', self.OWNER_A, task_id=job)
        op = dict(op='update', box_id=1, class_name='pipe_row')
        for invalid in (dict(op, class_name='Pipe_Row'), dict(op, class_id=0)):
            with self.assertRaises(ValueError):
                self.call('patch_labels_and_next', self.OWNER_A, operations=[invalid], **self.credentials(frame))
        self.assertEqual(self.ORIGINAL, self.label(2).read_bytes())
        box = dict(class_name='pipe_row', cx=30, cy=20, w=10, h=12)
        self.call('preview_box', self.OWNER_A, box_id=1, box=box, **self.credentials(frame))
        with patch.object(self.hub, 'notify_completed') as alert:
            for i in (2, 3):
                frame = self.call('patch_labels_and_next', self.OWNER_A, operations=[op], **self.credentials(frame))
                self.assertEqual(b'1'+self.ORIGINAL[1:], self.label(i).read_bytes())
            alert.assert_called_once()
        q = self.session.queue
        dlg = ChangeDialog(self.hub, job)
        self.assertEqual(2, len(dlg.rows))
        self.assertEqual(['apple','pipe_row'], [p.boxes[1][0] for p in dlg.previews])
        self.label(3).write_bytes(b'')
        with self.assertRaises(ValueError):
            restore(q, job, 1, dlg.blocked)
        with self.assertRaises(ValueError):
            restore(q, job, 0, lambda *_: True)
        self.assertEqual(1, restore(q, job, 0, dlg.blocked))
        self.assertEqual(self.ORIGINAL, self.label(2).read_bytes())
        self.assertTrue(load_changes(q, job)[0]['restored'])
        self.assertEqual(b'', self.label(3).read_bytes())
        dlg.close()

    def test_name_ambiguity_and_permissions(self):
        for names, allowed in ((['hat', 'hat'], ['hat']), (['hat'], [])):
            with self.assertRaises(ValueError):
                resolve_class(dict(class_name='hat'), names, allowed)

    def test_new_label_rollback_archives_and_does_not_remove_image(self):
        job = self.make('new', 'annotation', 3)
        frame = self.call('claim_task', self.OWNER_A, task_id=job)
        box = dict(class_name='pipe_row', cx=30, cy=20, w=10, h=12)
        self.call('submit_and_next', self.OWNER_A, boxes=[box], outcome='annotated', **self.credentials(frame))
        self.assertTrue(self.label(3).read_bytes().startswith(b'1 '))
        restore(self.session.queue, job, 0, lambda *_: False)
        self.assertTrue(os.path.isfile(self.image(3)))
        self.assertFalse(self.label(3).exists())
        self.assertEqual(1,len(list(self.labels.glob('*.bak'))))

    def test_dpi_and_overlap(self):
        for width, height, ratio in ((1920,1080,2),(2560,1440,1.5),(3840,2160,2),(1366,768,1.25)):
            area = QRect(-int(width/ratio), 60, int(width/ratio), int(height/ratio))
            self.assertTrue(area.contains(primary_startup_geometry(area)))
            layout = LabelLayout(QRectF(area))
            cells = [layout.place(QPointF(area.right(),60), 105, 18) for _ in range(7)]
            for i, cell in enumerate(cells):
                self.assertTrue(QRectF(area).contains(cell))
                self.assertFalse(any(cell.intersects(r) for r in cells[:i]))


    def test_undo_isolated_per_image_and_external_edit(self):
        w = self.window
        self.label(1).write_bytes(self.ORIGINAL)
        w.loadFile(self.image(1))
        w.canvas.selectShape(w.canvas.shapes[0])
        w.deleteSelectedShape()
        self.assertTrue(w.saveFile())
        w.loadFile(self.image(2))
        self.assertFalse(w.undoLastOperation())
        w.loadFile(self.image(1))
        self.assertTrue(w.undoLastOperation())
        self.assertEqual(['apple'], [s.label for s in w.canvas.shapes])
        self.assertTrue(w.saveFile())
        w.canvas.selectShape(w.canvas.shapes[0])
        w.deleteSelectedShape()
        self.assertTrue(w.saveFile())
        w.loadFile(self.image(2))
        self.label(1).write_bytes(b'1'+self.ORIGINAL[1:])
        w.loadFile(self.image(1))
        self.assertFalse(w.undoLastOperation())
        self.assertEqual('pipe_row', w.canvas.shapes[0].label)

    def test_draft_requires_matching_revision_and_no_active_editor(self):
        w = self.window
        self.label(1).write_bytes(self.ORIGINAL)
        w.loadFile(self.image(1))
        current = w.editRevision()
        draft = w.editMemory
        draft.write(w.canvas.shapes)
        self.assertTrue(os.path.isfile(draft.path))
        recovered = EditMemory(w, lambda: None, 'main')
        self.addCleanup(recovered.clear_draft)
        recovered.enter(current)
        with patch.object(QMessageBox, 'question', return_value=QMessageBox.Yes) as ask:
            self.assertIsNone(recovered.recover(w, str))
            # The previous process is gone, but its atomic draft survived.
            draft.lock.unlock()
            draft.lock = None
            self.label(1).write_bytes(b'1' + self.ORIGINAL[1:])
            recovered.enter(w.editRevision())
            self.assertIsNone(recovered.recover(w, str))
            ask.assert_not_called()
            self.assertEqual(b'1' + self.ORIGINAL[1:], self.label(1).read_bytes())
            recovered.enter(current)
            shapes, background = recovered.recover(w, str)
            ask.assert_called_once()
            self.assertFalse(background)
            self.assertEqual(['apple'], [s.label for s in shapes])
            self.assertEqual(w.canvas.shapes[0].points, shapes[0].points)
            self.assertEqual(b'1' + self.ORIGINAL[1:], self.label(1).read_bytes())

    def test_activity_warning_is_not_a_stop(self):
        job = self.make('delay', 'annotation', 1)
        self.call('claim_task', self.OWNER_A, task_id=job)
        run = self.hub.runs[job]
        run.last_response = time.time()-200
        self.hub.refresh_clocks()
        self.assertTrue(run.delayed)
        self.assertEqual('running', self.hub.registry.get(job)['state'])
        self.call('current_task_image', self.OWNER_A, task_id=job)
        self.assertFalse(run.delayed)


    def test_filter_and_select_only_visible_unlocked(self):
        w = self.window
        f = w.fileFilters
        self.label(0).write_bytes(self.ORIGINAL)
        self.label(1).write_bytes(self.ORIGINAL*2)
        self.label(2).write_bytes(b'1'+self.ORIGINAL[1:])
        self.label(3).write_bytes(b'')
        self.label(4).write_bytes(b'bad')
        f.invalidate()
        f.sort.setCurrentIndex(2)
        for _ in range(70):
            if f.records:
                break
            QTest.qWait(15)
        self.assertTrue(f.records)
        self.assertEqual(self.image(1), w.fileModel.stringList()[0])
        def visible():
            f.apply()
            return [path for i,path in enumerate(w.fileModel.stringList()) if not w.fileListView.isRowHidden(i)]
        for i, expected in ((1,[5]),(3,[3]),(7,[4])):
            f.state.setCurrentIndex(i)
            self.assertEqual(visible(), [self.image(j) for j in expected])
        f.state.setCurrentIndex(0)
        f.include.setCurrentIndex(1)
        f.exclude.setCurrentIndex(2)
        self.assertEqual(visible(), [self.image(1), self.image(0)])
        w.fileModel.setAgentLockedPaths([self.image(1)], 'busy')
        with patch.object(self.hub, 'show_create') as create:
            f.create_task()
            create.assert_called_once_with([self.image(0)])
        f.reset()
        self.assertEqual(6, len(visible()))
        self.assertEqual(self.image(0), w.fileModel.stringList()[0])

    def test_key_conflicts_and_task_rebinding(self):
        keys = self.window.operationKeys
        change = {key:'F9' for key, val in keys.defaults.items() if val == 'E'}
        self.assertTrue(change)
        with self.assertRaises(ValueError):
            keys.load(dict(change, R='F9'), persist=True)
        keys.load(change, persist=True)
        self.assertEqual('F9', self.window.actions.drawSelectedBox.shortcut().toString())
        job = self.make('custom keys', 'annotation', 1)
        editor = self.hub.runs[job].page.review
        from PyQt5.QtWidgets import QShortcut
        self.assertTrue(any(s.key() == QKeySequence('F9') for s in editor.canvas.findChildren(QShortcut)))
        self.assertEqual(self.window.settings.get('operationKeys'), keys.bindings)

    def test_large_annotation_batch(self):
        w = self.window
        for n in range(6, 156):
            with open(self.image(n), 'wb') as stream:
                stream.write(b'stub')
            self.label(n).write_bytes(self.ORIGINAL)
        files = w.scanAllImages(str(self.images))
        w.fileModel.setStringList(files, scanAnnotations=False)
        w.startAnnotationScan(files)
        for _ in range(300):
            if not w.annotationScanTimer.isActive():
                break
            QTest.qWait(10)
        self.assertEqual(156, w.annotationScanDone)
        self.assertEqual(150, w.fileModel.totalAnnotationCount())
