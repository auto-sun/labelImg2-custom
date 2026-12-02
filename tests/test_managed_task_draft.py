"""Regression coverage for the inert New Task draft and durable old reservations."""
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
from PyQt5.QtCore import QItemSelectionModel, Qt
from PyQt5.QtGui import QImage
from PyQt5.QtWidgets import QApplication, QMessageBox

import labelImg
from libs.agent_tabs import CreateAgentTaskDialog
from libs.agent_task_registry import TaskRegistry
from libs.agent_tasks import AgentQueue
from test_delete_image import MemorySettings


class ManagedTaskDraftTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.images, self.labels = root/'images', root/'labels'
        self.images.mkdir()
        self.labels.mkdir()
        self.database = root/'LabelImg2Custom'/'agent'/'tasks.sqlite3'
        self.isolate(patch.dict(os.environ, {'LOCALAPPDATA': str(root)}))
        self.isolate(patch('libs.agent_session.endpoint', return_value='LabelImg2Test-'+uuid4().hex))
        for number in range(8):
            image = QImage(80, 64, QImage.Format_RGB32)
            image.fill(Qt.white)
            self.assertTrue(image.save(self.image(number)))
        preset = root/'classes.txt'
        preset.write_text('apple\n', encoding='utf8')
        with patch.object(labelImg, 'Settings', MemorySettings):
            self.window = labelImg.MainWindow(defaultPrefdefClassFile=str(preset))
        self.addCleanup(self.window.close)
        self.addCleanup(self.window.setClean)
        self.window.importDirImages(str(self.images), annotationDir=str(self.labels))
        self.window.annotationScanTimer.stop()
        self.session = self.window.agentSession
        self.isolate(patch.object(self.session, 'task_database_path',
                                  return_value=str(self.database), create=True))
        self.hub = self.session.managed
        self.warning = self.isolate(patch.object(self.hub, 'warn'))

    def isolate(self, patcher):
        mocked = patcher.start()
        self.addCleanup(patcher.stop)
        return mocked

    def image(self, number):
        return str(self.images/f'{number}.png')

    def focus(self, number):
        with self.window.restoringFileRow():
            self.window.filesm.setCurrentIndex(
                self.window.fileModel.index(number), QItemSelectionModel.ClearAndSelect)
        self.window.loadFile(self.image(number))
        self.assertEqual(self.image(number), self.window.filePath)

    def previous_task(self, name, numbers, *, paused=False):
        queue = AgentQueue(str(self.database), self.session.context())
        try:
            registry = TaskRegistry(queue)
            entries = [(self.image(i), self.window.annotationBasePathForImage(self.image(i)))
                       for i in numbers]
            job = registry.create(name, 'annotation', entries, 'Annotate', ['apple'])
            if paused:
                registry.claim(job, 'prior-test-worker')
                registry.pause(job)
            return job
        finally:
            queue.db.close()

    def assert_idle_draft(self, focus):
        self.assertIsNone(self.session.queue)
        self.assertIsNone(self.hub.registry)
        self.assertFalse(self.session.action.isChecked())
        self.assertEqual(self.image(focus), self.window.filePath)
        self.assertEqual(focus, self.window.filesm.currentIndex().row())
        for number in range(8):
            self.assertFalse(self.window.fileModel.isAgentLockedPath(self.image(number)))

    def test_cancel_does_not_enable_mcp_or_create_a_database(self):
        self.assertFalse(self.database.exists())
        self.focus(2)

        def cancel(dialog):
            self.assert_idle_draft(2)
            self.assertFalse(self.database.exists())
            self.assertEqual(['2.png'], dialog.picker.checked_paths())
            self.assertEqual('annotation', dialog.kind)
            return dialog.Rejected

        with patch.object(self.session, 'toggle') as toggle:
            with patch.object(CreateAgentTaskDialog, 'exec_', cancel):
                self.hub.show_create()
        toggle.assert_not_called()
        self.assertFalse(self.database.exists())
        self.assert_idle_draft(2)
        self.warning.assert_not_called()

    def test_cancel_reads_named_reservations_without_applying_old_locks(self):
        self.previous_task('Prior queue', range(4))
        self.previous_task('Paused review batch', (4,), paused=True)
        database_before = self.database.read_bytes()
        self.focus(5)

        def cancel(dialog):
            self.assert_idle_draft(5)
            self.assertEqual(['5.png'], dialog.picker.checked_paths())
            self.assertEqual('annotation', dialog.kind)
            self.assertTrue(dialog.create_button.isEnabled())
            model = dialog.picker.view.model()
            for number in range(5):
                row = model.index(number)
                self.assertFalse(model.flags(row) & Qt.ItemIsEnabled)
                tooltip = row.data(Qt.ToolTipRole)
                name, state = ('Prior queue', 'Waiting to be claimed') if number < 4 else (
                    'Paused review batch', 'Task paused')
                self.assertIn(name, tooltip)
                self.assertIn(self.session.tr_ui(state), tooltip)
            return dialog.Rejected

        with patch.object(self.session, 'toggle') as toggle:
            with patch.object(CreateAgentTaskDialog, 'exec_', cancel):
                self.hub.show_create()
        toggle.assert_not_called()
        self.assert_idle_draft(5)
        self.assertEqual(database_before, self.database.read_bytes())
        self.warning.assert_not_called()

    def test_confirm_creates_only_the_checked_images(self):
        prior = self.previous_task('Prior queue', range(4))
        self.focus(4)
        order = []

        def accept(dialog):
            self.assert_idle_draft(4)
            self.assertEqual(['4.png'], dialog.picker.checked_paths())
            # One selected old reservation is ignored by the picker.
            dialog.picker.set_checked_paths(['1.png', '5.png'])
            self.assertEqual(['5.png'], dialog.picker.checked_paths())
            order.append('confirm')
            return dialog.Accepted

        def allow(*args, **kwargs):
            order.append('permission')
            return QMessageBox.Yes

        with patch.object(CreateAgentTaskDialog, 'exec_', accept):
            with patch.object(QMessageBox, 'question', side_effect=allow):
                self.hub.show_create()
        self.warning.assert_not_called()
        self.assertEqual(['confirm', 'permission'], order)
        job = self.hub.tabs.activeTask
        self.assertTrue(job and job != prior)
        self.assertEqual('queued', self.hub.registry.get(prior)['state'])
        self.assertEqual([self.image(5)], [r['image'] for r in self.session.queue.frames(job)])
        self.assertEqual(self.image(4), self.window.filePath)
        self.assertFalse(self.window.fileModel.isAgentLockedPath(self.image(4)))
        self.assertTrue(self.window.fileModel.isAgentLockedPath(self.image(5)))
        self.assertEqual([], list(self.labels.iterdir()))

    def test_confirm_does_not_relocate_a_dirty_old_reserved_image(self):
        self.previous_task('Prior queue', range(4))
        self.focus(0)
        self.window.dirty = True
        database_before = self.database.read_bytes()

        def accept(dialog):
            self.assert_idle_draft(0)
            self.assertEqual([], dialog.picker.checked_paths())
            dialog.picker.set_checked_paths(['4.png'])
            return dialog.Accepted

        with patch.object(self.session, 'toggle') as toggle:
            with patch.object(CreateAgentTaskDialog, 'exec_', accept):
                self.hub.show_create()
        toggle.assert_not_called()
        self.assertEqual(self.image(0), self.window.filePath)
        self.assertTrue(self.window.dirty)
        self.warning.assert_called_once()
        self.assertEqual(database_before, self.database.read_bytes())

    def test_seven_selected_explain_four_queued_and_move_them_only_after_create(self):
        original = self.previous_task('Prior queue', range(4))
        before = self.database.read_bytes()
        self.focus(6)
        with self.window.restoringFileRow():
            for number in range(7):
                self.window.filesm.select(self.window.fileModel.index(number), QItemSelectionModel.Select)

        def opt_in(dialog):
            self.assert_idle_draft(6)
            self.assertEqual(7, len(self.window.filesm.selectedIndexes()))
            self.assertEqual(['4.png', '5.png', '6.png'], dialog.picker.checked_paths())
            self.assertIn('Prior queue', dialog.blocked_summary.text())
            selection_summary = self.session.tr_ui(
                'File List selection: {total}; {eligible} available; {blocked} unavailable.')
            self.assertEqual(selection_summary.format(total=7, eligible=3, blocked=4),
                             dialog.original_selection.text())
            self.assertFalse(dialog.transfer_choice.isHidden())
            self.assertIn('4', dialog.transfer_choice.text())
            self.assertNotIn('transfers', dialog.values())
            dialog.transfer_choice.click()
            self.assertEqual([f'{n}.png' for n in range(7)], dialog.picker.checked_paths())
            self.assertEqual(selection_summary.format(total=7, eligible=7, blocked=0),
                             dialog.original_selection.text())
            self.assertEqual({f'{n}.png': original for n in range(4)}, dialog.values()['transfers'])
            self.assertEqual(before, self.database.read_bytes())

        def cancel(dialog):
            opt_in(dialog)
            return dialog.Rejected

        with patch.object(CreateAgentTaskDialog, 'exec_', cancel):
            self.hub.tabs.newRequested.emit()
        self.assertEqual(before, self.database.read_bytes())
        self.assert_idle_draft(6)

        def accept(dialog):
            opt_in(dialog)
            return dialog.Accepted

        with patch.object(CreateAgentTaskDialog, 'exec_', accept):
            with patch.object(QMessageBox, 'question', return_value=QMessageBox.Yes):
                self.hub.tabs.newRequested.emit()
        self.warning.assert_not_called()
        new = self.hub.tabs.activeTask
        self.assertTrue(new and new != original)
        self.assertEqual('stopped', self.hub.registry.get(original)['state'])
        queue = self.session.queue
        self.assertEqual(['skipped'] * 4, [row['state'] for row in queue.frames(original)])
        self.assertEqual([self.image(i) for i in range(7)], [row['image'] for row in queue.frames(new)])
        self.assertEqual([], list(self.labels.iterdir()))
