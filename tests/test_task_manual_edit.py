"""Manual editing and shortcuts on agent task tabs must not touch other work."""
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
from PyQt5.QtCore import QEvent, QPointF, Qt
from PyQt5.QtGui import QImage, QMouseEvent
from PyQt5.QtTest import QTest
from PyQt5.QtWidgets import QApplication, QMessageBox

import labelImg
from libs.agent_tasks import AgentQueue
from test_delete_image import MemorySettings


class TaskManualEditTests(unittest.TestCase):
    OWNER_A = 'a' * 32
    OWNER_B = 'b' * 32
    ORIGINAL = b'0 0.1 0.1 0.3 0.1 0.3 0.3 0.1 0.3\n'

    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.images = self.root / 'images'
        self.labels = self.root / 'labels'
        self.images.mkdir()
        self.labels.mkdir()
        for row in range(7):
            image = QImage(100, 80, QImage.Format_RGB32)
            image.fill(Qt.white)
            self.assertTrue(image.save(str(self.image(row))))
        preset = self.root / 'classes.txt'
        preset.write_text('apple\npipe_row\n', encoding='utf-8')
        with patch.dict(os.environ, {'LOCALAPPDATA': str(self.root)}):
            with patch.object(labelImg, 'Settings', MemorySettings):
                self.window = labelImg.MainWindow(defaultPrefdefClassFile=str(preset))
            self.window.importDirImages(str(self.images), annotationDir=str(self.labels))
            self.window.annotationScanTimer.stop()
        self.window.annotationFormat = 'yolo_obb'
        self.window.resize(1200, 800)
        self.window.show()
        self.app.processEvents()
        self.session = self.window.agentSession
        self.hub = self.session.managed
        self.session.queue = AgentQueue(str(self.root / 'tasks.sqlite3'), self.session.context())
        self.addCleanup(self.close_window)

    def close_window(self):
        # Test failure must not leave an interactive save dialog open.
        with patch.object(QMessageBox, 'question', return_value=QMessageBox.Discard):
            self.window.close()
        self.app.processEvents()

    def image(self, row):
        return self.images / f'{row}.png'

    def label(self, row):
        return self.labels / f'{row}.txt'

    def make(self, name, kind, *rows, show=True):
        return self.hub.create(name, kind, [str(self.image(row)) for row in rows], show=show)

    def call(self, name, owner=None, **args):
        return json.loads(self.session.dispatch(name, args, owner)[0]['text'])

    @staticmethod
    def credentials(frame):
        return {key: frame[key] for key in ('task_id', 'image_token', 'image_revision')}

    def key(self, widget, key, modifiers=Qt.NoModifier):
        widget.setFocus(Qt.OtherFocusReason)
        self.app.processEvents()
        QTest.keyClick(widget, key, modifiers)
        self.app.processEvents()

    def test_page_keyboard_browsing_draw_and_class_initial_do_not_touch_main(self):
        first = self.make('Manual labelling', 'annotation', 2, 3)
        second = self.make('Another task', 'annotation', 5, 6)
        second_page = self.hub.runs[second].page
        self.hub.open_task(first)
        page = self.hub.runs[first].page
        self.assertEqual(0, page.files.currentRow())
        self.assertEqual(0, second_page.files.currentRow())

        self.key(page.files, Qt.Key_D)
        self.assertEqual(1, page.files.currentRow())
        self.key(page.files, Qt.Key_Up)
        self.assertEqual(0, page.files.currentRow())
        self.key(page.files, Qt.Key_D)
        self.assertEqual(1, page.files.currentRow())
        self.key(page.files, Qt.Key_E)
        self.assertIs(page.review, page.views.currentWidget())
        self.assertEqual(str(self.image(3)), page.review.doc.path)
        self.assertTrue(page.review.canvas.drawing())

        self.key(page.review.classes, Qt.Key_P)
        self.assertEqual('pipe_row', page.review.classes.currentText())
        canvas = page.review.canvas
        offset = canvas.offsetToCenter()
        start = ((QPointF(25, 20) + offset) * canvas.scale).toPoint()
        end = ((QPointF(70, 55) + offset) * canvas.scale).toPoint()
        QTest.mousePress(canvas, Qt.LeftButton, Qt.NoModifier, start)
        move = QMouseEvent(QEvent.MouseMove, QPointF(end),
                           QPointF(canvas.mapToGlobal(end)), Qt.NoButton,
                           Qt.LeftButton, Qt.NoModifier)
        self.app.sendEvent(canvas, move)
        QTest.mouseRelease(canvas, Qt.LeftButton, Qt.NoModifier, end)
        self.assertEqual(['pipe_row'], [shape.label for shape in canvas.shapes])
        self.assertTrue(page.review.dirty)
        self.key(canvas, Qt.Key_S, Qt.ControlModifier)
        self.assertFalse(page.review.dirty)
        self.assertTrue(self.label(3).read_bytes().startswith(b'1 '))
        self.assertEqual(0, second_page.files.currentRow())
        self.assertEqual(str(self.image(0)), self.window.filePath)
        self.assertEqual([self.label(3)], list(self.labels.iterdir()))

    def test_future_rework_edit_blocks_only_its_frame_and_save_advances_agent(self):
        for row in (2, 3, 4):
            self.label(row).write_bytes(self.ORIGINAL)
        job = self.make('Fix existing boxes', 'rework', 2, 3, 4)
        other = self.make('Concurrent annotation', 'annotation', 5, show=False)
        first = self.call('claim_task', self.OWNER_A, task_id=job)
        concurrent = self.call('claim_task', self.OWNER_B, task_id=other)
        page = self.hub.runs[job].page

        self.assertFalse(self.hub.review_frame(job, 0))
        self.assertIsNone(page.review.doc)
        self.assertEqual(first['image_revision'], self.hub.runs[job].issued[1])
        page.requestReview(page.files.item(1))
        self.assertIs(page.browser, page.views.currentWidget())
        page.edit_image_button.click()
        self.assertEqual(str(self.image(3)), page.review.doc.path)
        page.review.canvas.selectShape(page.review.canvas.shapes[0])
        page.review.classes.setCurrentText('pipe_row')
        page.review.rename()
        self.assertTrue(page.review.dirty)
        self.assertEqual(self.ORIGINAL, self.label(3).read_bytes())

        waiting = self.call('edit_labels_and_next', self.OWNER_A, mode='append', boxes=[],
                            **self.credentials(first))
        self.assertTrue(waiting['continuation_required'])
        self.assertNotIn('image_token', waiting)
        self.assertIsNone(self.hub.runs[job].issued)
        self.assertEqual('pending', self.session.queue.frames(job, 1, 2).fetchone()['state'])
        self.assertEqual(str(self.image(3)), page.review.doc.path)
        self.assertTrue(self.call('submit_and_next', self.OWNER_B, outcome='empty',
                                  **self.credentials(concurrent))['complete'])

        self.key(page.review.canvas, Qt.Key_S, Qt.ControlModifier)
        self.assertFalse(page.review.dirty)
        self.assertEqual('annotated', self.session.queue.frames(job, 1, 2).fetchone()['state'])
        saved = self.label(3).read_bytes()
        self.assertTrue(saved.startswith(b'1 '), saved)
        backups = [p for p in Path(self.session.queue.backup_root).rglob('*') if p.is_file()]
        self.assertEqual([self.ORIGINAL], [p.read_bytes() for p in backups])
        self.assertTrue(self.window.fileModel.isAgentLockedPath(str(self.image(3))))
        self.assertTrue(page.closeReview())
        self.assertFalse(self.window.fileModel.isAgentLockedPath(str(self.image(3))))
        next_frame = self.call('current_task_image', self.OWNER_A, task_id=job)
        self.assertEqual('4.png', next_frame['image'])
        self.assertEqual(saved, self.label(3).read_bytes())
        self.assertEqual(self.ORIGINAL, self.label(2).read_bytes())

    def test_cancel_unsaved_navigation_retains_task_editor_and_original_file(self):
        self.label(2).write_bytes(self.ORIGINAL)
        self.label(3).write_bytes(self.ORIGINAL)
        job = self.make('Protect pending manual edits', 'rework', 2, 3)
        page = self.hub.runs[job].page
        self.assertTrue(self.hub.review_frame(job, 0))
        editor = page.review
        editor.canvas.selectShape(editor.canvas.shapes[0])
        editor.delete_boxes()
        self.assertTrue(editor.dirty)
        with patch.object(QMessageBox, 'question', return_value=QMessageBox.Cancel) as question:
            self.key(editor.canvas, Qt.Key_D)
        question.assert_called_once()
        self.assertIs(editor, page.views.currentWidget())
        self.assertEqual(0, page.files.currentRow())
        self.assertEqual(str(self.image(2)), editor.doc.path)
        self.assertTrue(editor.dirty)
        self.assertEqual(self.ORIGINAL, self.label(2).read_bytes())

    def test_manually_finishing_all_queued_frames_completes_the_task_without_claim(self):
        self.label(2).write_bytes(self.ORIGINAL)
        job = self.make('Human takes this rework', 'rework', 2)
        self.assertTrue(self.hub.review_frame(job, 0))
        page = self.hub.runs[job].page
        editor = page.review
        editor.canvas.selectShape(editor.canvas.shapes[0])
        editor.classes.setCurrentText('pipe_row')
        editor.rename()
        self.assertTrue(editor.save())
        saved = self.label(2).read_bytes()
        self.assertTrue(saved.startswith(b'1 '), saved)
        self.assertEqual('complete', self.hub.registry.get(job)['state'])
        task = self.call('task_status', task_id=job)
        self.assertTrue(task['complete'])
        self.assertEqual(0, task['remaining'])
        with self.assertRaises(ValueError):
            self.call('claim_task', self.OWNER_A, task_id=job)
        self.assertTrue(page.closeReview())
        self.assertFalse(self.window.fileModel.isAgentLockedPath(str(self.image(2))))
        self.assertEqual(saved, self.label(2).read_bytes())
