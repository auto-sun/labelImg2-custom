"""Durable agent tasks must remain discoverable wherever they reserve images."""
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
from PyQt5.QtCore import QLockFile, Qt
from PyQt5.QtGui import QImage
from PyQt5.QtWidgets import QApplication, QMessageBox, QTabBar

import labelImg
from libs.agent_task_registry import TaskRegistry
from libs.agent_tasks import AgentQueue
from test_delete_image import MemorySettings


class ManagedTaskVisibilityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.images, self.labels = self.root / 'images', self.root / 'labels'
        self.images.mkdir()
        self.labels.mkdir()
        self.database = self.root / 'LabelImg2Custom' / 'agent' / 'tasks.sqlite3'
        self.start_patch(patch.dict(os.environ, {'LOCALAPPDATA': str(self.root)}))
        self.start_patch(patch('libs.agent_session.endpoint', return_value='LabelImg2Test-' + uuid4().hex))
        for number in range(5):
            image = QImage(80, 64, QImage.Format_RGB32)
            image.fill(Qt.white)
            self.assertTrue(image.save(self.image(number)))
        preset = self.root / 'classes.txt'
        preset.write_text('apple\n', encoding='utf8')
        with patch.object(labelImg, 'Settings', MemorySettings):
            self.window = labelImg.MainWindow(defaultPrefdefClassFile=str(preset))
        self.addCleanup(self.window.close)
        self.addCleanup(self.window.setClean)
        self.open_project()
        self.session = self.window.agentSession
        self.start_patch(patch.object(self.session, 'task_database_path', return_value=str(self.database)))
        self.hub = self.session.managed

    def start_patch(self, patcher):
        value = patcher.start()
        self.addCleanup(patcher.stop)
        return value

    def open_project(self):
        self.window.importDirImages(str(self.images), annotationDir=str(self.labels))
        self.window.annotationScanTimer.stop()

    def image(self, number):
        return str(self.images / f'{number}.png')

    def add_task(self, name, numbers, *, context=None, state='queued'):
        queue = AgentQueue(str(self.database), context or self.session.context())
        try:
            registry = TaskRegistry(queue)
            entries = [(self.image(number), self.window.annotationBasePathForImage(self.image(number)))
                       for number in numbers]
            job = registry.create(name, 'annotation', entries, 'Annotate', ['apple'])
            if state == 'paused':
                registry.claim(job, 'offline-test-worker')
                registry.pause(job)
            elif state == 'stopped':
                registry.stop(job)
            return job
        finally:
            queue.db.close()

    def menu_items(self):
        self.hub.tabs.task_menu.aboutToShow.emit()
        return [item for item in self.hub.tabs.task_menu.actions() if not item.isSeparator()]

    def stopped_cleanup_action(self):
        label = self.session.tr_ui('Delete stopped tasks…')
        action, = [item for item in self.menu_items() if item.text() == label]
        self.assertTrue(action.isEnabled())
        return action

    def test_existing_queue_is_listed_on_project_open_without_turning_on_mcp(self):
        self.add_task('Saved queue', (1, 2))
        before = self.database.read_bytes()
        with patch.object(self.session, 'toggle') as toggle:
            self.open_project()
            self.assertTrue(self.hub.tabs.task_menu_button.isEnabled())
            self.assertTrue(self.hub.tabs.task_menu_button.text().endswith('(1)'))
            match, = [entry for entry in self.menu_items() if 'Saved queue' in entry.text()]
            self.assertTrue(match.isEnabled())
        toggle.assert_not_called()
        self.assertEqual(before, self.database.read_bytes())
        self.assertIsNone(self.session.queue)
        self.assertIsNone(self.hub.registry)
        self.assertFalse(self.session.action.isChecked())
        self.assertFalse(self.session.server.isListening())
        self.assertEqual(1, self.hub.tabs.tabbar.count())
        self.assertEqual(self.image(0), self.window.filePath)
        self.assertFalse(self.window.fileModel.isAgentLockedPath(self.image(1)))

    def test_opening_saved_task_does_not_discard_unsaved_main_image(self):
        self.add_task('Saved queue', (0,))
        before = self.database.read_bytes()
        self.window.dirty = True
        match, = [action for action in self.menu_items() if 'Saved queue' in action.text()]
        with patch.object(QMessageBox, 'question', return_value=QMessageBox.Yes):
            with patch.object(QMessageBox, 'warning') as warning:
                match.trigger()
        warning.assert_called_once()
        self.assertIn('Finish and save the manual edit', warning.call_args.args[2])
        self.assertEqual(self.image(0), self.window.filePath)
        self.assertTrue(self.window.dirty)
        self.assertFalse(self.session.server.isListening())
        self.assertIsNone(self.session.queue)
        self.assertFalse(self.window.fileModel.isAgentLockedPath(self.image(0)))
        self.assertEqual(before, self.database.read_bytes())

    def test_reconnect_restores_pending_tabs_lazily_and_stop_releases_them(self):
        queued = self.add_task('Saved queue', (1, 2))
        paused = self.add_task('Paused task', (3,), state='paused')
        old = self.add_task('Stopped task', (4,), state='stopped')
        self.session.enable(self.session.context())

        tabs = self.hub.tabs
        displayed = {tabs.tabbar.tabData(index): index for index in range(1, tabs.tabbar.count())}
        self.assertEqual({queued, paused}, set(displayed))
        self.assertNotIn(old, displayed)
        self.assertEqual(0, tabs.tabbar.currentIndex())
        self.assertEqual({}, self.hub.runs)
        self.assertEqual(self.image(0), self.window.filePath)
        self.assertTrue(self.window.fileModel.isAgentLockedPath(self.image(1)))
        self.assertFalse(self.window.fileModel.isAgentLockedPath(self.image(4)))

        tabs.tabbar.setCurrentIndex(displayed[queued])
        self.assertEqual(queued, tabs.activeTask)
        self.assertEqual({queued}, set(self.hub.runs))
        self.assertEqual(2, self.hub.runs[queued].page.files.count())
        tabs.hideTask(queued)
        self.assertEqual(0, tabs.tabbar.currentIndex())
        self.assertTrue(self.window.fileModel.isAgentLockedPath(self.image(1)))
        next(action for action in self.menu_items() if 'Saved queue' in action.text()).trigger()
        self.assertEqual(queued, tabs.activeTask)

        self.assertTrue(self.hub.stop_task(queued))
        self.assertFalse(self.window.fileModel.isAgentLockedPath(self.image(1)))
        self.assertFalse(self.window.fileModel.isAgentLockedPath(self.image(2)))
        self.assertTrue(self.window.fileModel.isAgentLockedPath(self.image(3)))
        self.assertEqual('stopped', self.hub.registry.get(queued)['state'])
        self.assertEqual([], list(self.labels.iterdir()))

        self.session.stop()
        self.assertTrue(tabs.task_menu_button.isEnabled())
        self.assertTrue(any('Paused task' in action.text() for action in self.menu_items()))
        self.assertFalse(self.window.fileModel.isAgentLockedPath(self.image(3)))

    def test_close_restored_tab_deletes_queue_without_opening_a_runtime(self):
        queued = self.add_task('Saved queue', (1, 2))
        paused = self.add_task('Paused task', (3,), state='paused')
        self.session.enable(self.session.context())
        tabs = self.hub.tabs
        index = next(i for i in range(1, tabs.tabbar.count()) if tabs.tabbar.tabData(i) == queued)
        button = tabs.tabbar.tabButton(index, QTabBar.RightSide)

        with patch.object(QMessageBox, 'question', return_value=QMessageBox.No) as ask:
            button.click()
        ask.assert_called_once()
        self.assertEqual(queued, tabs.tabbar.tabData(index))
        self.assertEqual('queued', self.hub.registry.get(queued)['state'])
        self.assertEqual({}, self.hub.runs)
        self.assertTrue(self.window.fileModel.isAgentLockedPath(self.image(1)))

        with patch.object(QMessageBox, 'question', return_value=QMessageBox.Yes) as ask:
            button.click()
        ask.assert_called_once()
        self.assertEqual(0, tabs.tabbar.currentIndex())
        self.assertEqual(2, tabs.tabbar.count())
        self.assertEqual(paused, tabs.tabbar.tabData(1))
        self.assertEqual({}, self.hub.runs)
        self.assertIsNone(self.hub.registry.get(queued))
        self.assertFalse(self.window.fileModel.isAgentLockedPath(self.image(1)))
        self.assertFalse(self.window.fileModel.isAgentLockedPath(self.image(2)))
        self.assertTrue(self.window.fileModel.isAgentLockedPath(self.image(3)))
        self.assertEqual([], list(self.labels.iterdir()))

    def test_offline_menu_cleanup_deletes_only_stopped_tasks_in_current_context(self):
        context = self.session.context()
        previous = dict(context, preset_revision='other preset revision')
        first = self.add_task('Old stopped one', (1,), state='stopped')
        second = self.add_task('Old stopped two', (2,), state='stopped')
        queued = self.add_task('Queued task stays', (3,))
        paused = self.add_task('Paused task stays', (4,), state='paused')
        unrelated = self.add_task('Other configuration stays', (1,), context=previous, state='stopped')
        image_before = Path(self.image(1)).read_bytes()
        sidecar = Path(self.window.annotationBasePathForImage(self.image(1)) + '.xml')
        sidecar.write_bytes(b'Stored annotation bytes')
        before = self.database.read_bytes()
        original, _ = TaskRegistry.ui_snapshot(context, path=self.database)
        self.assertEqual({first, second, queued, paused}, {item['task_id'] for item in original})

        with patch.object(self.session, 'toggle') as toggle:
            with patch.object(QMessageBox, 'question', return_value=QMessageBox.No) as ask:
                self.stopped_cleanup_action().trigger()
            ask.assert_called_once()
            self.assertEqual(QMessageBox.No, ask.call_args.args[-1])
            self.assertEqual(before, self.database.read_bytes())
            with patch.object(QMessageBox, 'question', return_value=QMessageBox.Yes) as ask:
                self.stopped_cleanup_action().trigger()
            ask.assert_called_once()
        toggle.assert_not_called()
        visible, _ = TaskRegistry.ui_snapshot(context, path=self.database)
        self.assertEqual({queued, paused}, {item['task_id'] for item in visible})
        foreign, _ = TaskRegistry.ui_snapshot(previous, path=self.database)
        self.assertEqual([unrelated], [item['task_id'] for item in foreign])
        self.assertIsNone(self.session.queue)
        self.assertFalse(self.session.server.isListening())
        self.assertFalse(self.session.action.isChecked())
        self.assertEqual(image_before, Path(self.image(1)).read_bytes())
        self.assertEqual(b'Stored annotation bytes', sidecar.read_bytes())

    def test_offline_cleanup_leaves_the_database_alone_when_another_session_owns_it(self):
        self.add_task('Stopped task', (1,), state='stopped')
        before = self.database.read_bytes()
        lock = QLockFile(str(self.database.parent / 'agent.lock'))
        self.assertTrue(lock.tryLock(0))
        self.addCleanup(lock.unlock)
        with patch.object(QMessageBox, 'question', return_value=QMessageBox.Yes):
            with patch.object(QMessageBox, 'warning') as warning:
                self.stopped_cleanup_action().trigger()
        warning.assert_called_once()
        self.assertEqual(before, self.database.read_bytes())
        self.assertIsNone(self.session.queue)

    def test_cross_context_blocker_is_named_but_cannot_be_opened_or_claimed(self):
        previous = dict(self.session.context(), preset_revision='prior revision')
        old = self.add_task('Prior preset task', (1,), context=previous)
        current = self.add_task('Current preset task', (2,))
        self.session.enable(self.session.context())

        self.assertTrue(self.window.fileModel.isAgentLockedPath(self.image(1)))
        match, = [action for action in self.menu_items() if 'Prior preset task' in action.text()]
        self.assertFalse(match.isEnabled())
        self.assertNotIn(old, [self.hub.tabs.tabbar.tabData(index)
                               for index in range(self.hub.tabs.tabbar.count())])
        result, = self.session.dispatch('list_tasks', {}, owner='test-agent')
        self.assertEqual([current], [task['task_id'] for task in json.loads(result['text'])['tasks']])
        self.assertEqual([], list(self.labels.iterdir()))
