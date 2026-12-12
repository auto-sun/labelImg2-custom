"""Exercise independent task tabs through the GUI-thread MCP dispatcher."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

os.environ.setdefault('QT_QPA_PLATFORM','offscreen')
from PyQt5.QtCore import Qt
from PyQt5.QtGui import QImage
from PyQt5.QtTest import QTest
from PyQt5.QtWidgets import QApplication, QMessageBox, QTabBar

import labelImg
from libs.agent_image_timing import AgentImageClock
from libs.agent_tabs import AddAgentTaskImagesDialog, CreateAgentTaskDialog
from libs.agent_tasks import AgentQueue
from test_delete_image import MemorySettings


class ManagedAgentTests(unittest.TestCase):
    OWNER_A = 'a'*32
    OWNER_B = 'b'*32
    OWNER_C = 'c'*32
    ORIGINAL = b'0 0.1 0.1 0.3 0.1 0.3 0.3 0.1 0.3\n'
    BOX = dict(class_id=1,cx=60,cy=40,w=20,h=12,angle_deg=15)

    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.images = self.root/'images'
        self.labels = self.root/'labels'
        self.images.mkdir()
        self.labels.mkdir()
        for index in range(6):
            image = QImage(100,80,QImage.Format_RGB32)
            image.fill(Qt.white)
            self.assertTrue(image.save(self.image(index)))
        preset = self.root/'classes.txt'
        preset.write_text('apple\npipe_row\n',encoding='utf8')
        with patch.object(labelImg,'Settings',MemorySettings):
            self.window = labelImg.MainWindow(defaultPrefdefClassFile=str(preset))
        self.addCleanup(self.window.close)
        self.window.importDirImages(str(self.images),annotationDir=str(self.labels))
        self.window.annotationScanTimer.stop()
        self.window.annotationFormat = 'yolo_obb'
        self.session = self.window.agentSession
        self.hub = self.session.managed
        self.database = str(self.root/'tasks.sqlite3')
        self.session.queue = AgentQueue(self.database,self.session.context())

    def image(self,index):
        return str(self.images/f'{index}.png')

    def label(self,index):
        return self.labels/f'{index}.txt'

    def call(self,name,owner=None,**args):
        return json.loads(self.session.dispatch(name,args,owner)[0]['text'])

    def make(self,name,kind,*indices,show=True):
        return self.hub.create(name,kind,[self.image(i) for i in indices],show=show)

    def task_close_button(self, job):
        tabbar = self.hub.tabs.tabbar
        index = next(i for i in range(1, tabbar.count()) if tabbar.tabData(i) == job)
        return tabbar.tabButton(index, QTabBar.RightSide)

    @staticmethod
    def credentials(frame):
        return {key:frame[key] for key in ('task_id','image_token','image_revision')}

    def test_single_box_patch_stats_and_image_average_survive_a_submission_retry(self):
        self.label(2).write_bytes(self.ORIGINAL + b'0 0.4 0.1 0.6 0.1 0.6 0.3 0.4 0.3\n')
        self.label(3).write_bytes(self.ORIGINAL)
        clock = [100.0]
        with patch('libs.managed_agent_tasks.AgentImageClock',
                   side_effect=lambda q, job: AgentImageClock(q, job, now=lambda: clock[0])):
            job = self.make('Precise patch', 'rework', 2, 3)
        run = self.hub.runs[job]
        first = self.call('claim_task', self.OWNER_A, task_id=job)
        self.assertEqual([1, 2], [b['box_id'] for b in first['previous_annotations']])
        ops = [{'op': 'update', 'box_id': 1, 'class_id': 1},
               {'op': 'delete', 'box_id': 2}, {'op': 'add', 'box': self.BOX}]
        clock[0] += 14
        second = self.call('patch_labels_and_next', self.OWNER_A, operations=ops,
                           **self.credentials(first))
        self.assertEqual('3.png', second['image'])
        self.assertAlmostEqual(14, run.image_clock.average)
        first_save = self.label(2).read_bytes()
        clock[0] += 3
        retry = self.call('patch_labels_and_next', self.OWNER_A, operations=ops,
                          **self.credentials(first))
        self.assertEqual(second['image_revision'], retry['image_revision'])
        self.assertEqual(first_save, self.label(2).read_bytes())
        self.assertEqual(1, run.image_clock.submitted_images)
        clock[0] += 3
        done = self.call('patch_labels_and_next', self.OWNER_A, operations=[],
                         **self.credentials(second))
        self.assertTrue(done['complete'])
        self.assertEqual(self.ORIGINAL, self.label(3).read_bytes())
        self.assertEqual(dict(modified=1, added=1, deleted=1, unclassified_images=0), done['rework_stats'])
        self.assertAlmostEqual(10, run.image_clock.average)
        self.assertIn('00:00:10.0', run.page.timing.text())

    def test_annotation_average_counts_review_and_empty_but_excludes_manual_wait(self):
        clock = [100.0]
        with patch('libs.managed_agent_tasks.AgentImageClock',
                   side_effect=lambda q, job: AgentImageClock(q, job, now=lambda: clock[0])):
            job = self.make('Average annotation time', 'annotation', 2, 3)
        run = self.hub.runs[job]
        first = self.call('claim_task', self.OWNER_A, task_id=job)
        self.assertTrue(self.hub.review_frame(job, 1))
        clock[0] += 4
        pending = self.call('submit_and_next', self.OWNER_A, outcome='review', reason='uncertain',
                            **self.credentials(first))
        self.assertTrue(pending['manual_edit'])
        self.assertAlmostEqual(4, run.image_clock.average)
        clock[0] += 120
        self.assertTrue(run.page.closeReview())
        second = self.call('current_task_image', self.OWNER_A, task_id=job)
        clock[0] += 10
        done = self.call('submit_and_next', self.OWNER_A, outcome='empty', **self.credentials(second))
        self.assertTrue(done['complete'])
        self.assertNotIn('rework_stats', done)
        self.assertAlmostEqual(7, run.image_clock.average)
        self.assertIn('00:00:07.0', run.page.timing.text())

    def test_tabs_keep_the_main_dock_compact_and_restore_its_size(self):
        self.window.resize(1280,800)
        self.window.show()
        self.app.processEvents()
        self.assertLess(self.window.dock.width(),self.window.width()//2)
        self.window.resizeDocks((self.window.dock,self.window.filedock),(314,314),Qt.Horizontal)
        self.app.processEvents()
        initial=self.window.dock.width()
        self.make('Annotation task','annotation',4,5)
        self.assertTrue(self.window.dock.isHidden())
        self.hub.tabs.showMain()
        self.app.processEvents()
        self.assertFalse(self.window.dock.isHidden())
        self.assertAlmostEqual(initial,self.window.dock.width(),delta=12)

    def test_top_plus_and_append_dialog_share_the_full_project_catalog(self):
        self.label(0).write_bytes(self.ORIGINAL)
        self.label(2).write_bytes(self.ORIGINAL)
        self.label(3).write_bytes(self.ORIGINAL)
        original = self.window.filePath
        self.assertEqual(self.image(0), original)

        def create_dialog(dialog):
            self.assertEqual(6, dialog.picker.view.model().rowCount())
            self.assertEqual('rework', dialog.kind)
            self.assertEqual(['0.png'], dialog.picker.checked_paths())
            dialog.picker.set_checked_paths(['2.png'])
            return dialog.Accepted

        with patch.object(CreateAgentTaskDialog, 'exec_', create_dialog):
            self.hub.tabs.newRequested.emit()
        job = self.hub.tabs.activeTask
        page = self.hub.runs[job].page
        self.assertEqual(1, page.files.count())
        self.assertFalse(self.window.fileModel.isAgentLockedPath(original))

        def append_dialog(dialog):
            self.assertEqual(6, dialog.picker.view.model().rowCount())
            dialog.picker.set_checked_paths(['2.png', '3.png', '5.png'])
            # 2.png is already in the task, 5.png has no existing label.
            self.assertEqual(['3.png'], dialog.picker.checked_paths())
            return dialog.Accepted

        with patch.object(AddAgentTaskImagesDialog, 'exec_', append_dialog):
            page.appendRequested.emit()
        self.assertEqual(['2.png', '3.png'], [self.session.relative(r['image'])
                                            for r in self.session.queue.frames(job)])
        self.assertEqual(2, page.files.count())
        self.assertTrue(self.window.fileModel.isAgentLockedPath(self.image(3)))

    def test_append_to_running_task_preserves_inflight_receipt(self):
        job = self.make('Extend this task', 'annotation', 2, 3)
        current = self.call('claim_task', self.OWNER_A, task_id=job)
        page = self.hub.runs[job].page
        page.requestReview(page.files.item(1))
        self.assertEqual(1, self.hub.append(job, [self.image(4)]))
        self.assertEqual(3, page.files.count())
        self.assertIs(page.browser, page.views.currentWidget())
        self.assertEqual(1, page.files.currentRow())
        self.assertEqual(current['image_revision'], self.hub.runs[job].issued[1])
        next_image = self.call('submit_and_next', self.OWNER_A, outcome='empty',
                               **self.credentials(current))
        last = self.call('submit_and_next', self.OWNER_A, outcome='empty',
                         **self.credentials(next_image))
        self.assertEqual(('3.png', '4.png'), (next_image['image'], last['image']))

    def test_stopping_while_browsing_releases_current_and_pending_images_only_for_that_task(self):
        first = self.make('Stop while browsing', 'annotation', 2, 3)
        other = self.make('Keep working', 'annotation', 4, 5)
        live = self.call('claim_task', self.OWNER_A, task_id=first)
        self.call('claim_task', self.OWNER_B, task_id=other)
        self.hub.open_task(first)
        page = self.hub.runs[first].page
        self.window.show()
        self.app.processEvents()
        QTest.mouseClick(page.files.viewport(), Qt.LeftButton,
                         pos=page.files.visualItemRect(page.files.item(1)).center())
        self.assertIs(page.browser, page.views.currentWidget())
        self.assertTrue(self.window.fileModel.isAgentLockedPath(self.image(2)))
        with patch.object(QMessageBox, 'question', return_value=QMessageBox.Yes):
            QTest.mouseClick(page.stop, Qt.LeftButton)
        self.assertEqual('stopped', self.hub.registry.get(first)['state'])
        self.assertIs(page.browser, page.views.currentWidget())
        self.assertEqual(1, page.files.currentRow())
        self.hub.tabs.showMain()
        self.app.processEvents()
        for index in (2, 3):
            row = self.session.row_for(self.image(index))
            model_index = self.window.fileModel.index(row)
            self.assertTrue(self.window.fileModel.flags(model_index) & Qt.ItemIsEnabled)
        self.window.loadFile(self.image(2))
        self.assertEqual(self.image(2), self.window.filePath)
        self.assertTrue(self.window.fileModel.isAgentLockedPath(self.image(4)))
        with self.assertRaises(ValueError):
            self.call('submit_and_next', self.OWNER_A, outcome='empty', **self.credentials(live))

    def test_stopping_from_editable_review_releases_both_review_and_live_reservations(self):
        job = self.make('Stop during review', 'annotation', 2, 3)
        current = self.call('claim_task', self.OWNER_A, task_id=job)
        self.call('submit_and_next', self.OWNER_A, outcome='annotated',
                  boxes=[self.BOX], **self.credentials(current))
        page = self.hub.runs[job].page
        page.requestReview(page.files.item(0))
        self.assertIsNotNone(page.review.doc)
        self.assertTrue(self.window.fileModel.isAgentLockedPath(self.image(2)))
        self.assertTrue(self.window.fileModel.isAgentLockedPath(self.image(3)))
        # A pending manual edit must never be discarded by stopping the worker.
        with patch.object(page.review, 'can_leave', return_value=False):
            self.assertFalse(self.hub.stop_task(job))
        self.assertEqual('running', self.hub.registry.get(job)['state'])
        self.assertTrue(self.hub.stop_task(job))
        self.assertIsNone(page.review.doc)
        self.assertIs(page.browser, page.views.currentWidget())
        for index in (2, 3):
            self.assertFalse(self.window.fileModel.isAgentLockedPath(self.image(index)))

    def test_close_tab_confirmation_deletes_only_this_task_and_preserves_saved_labels(self):
        job = self.make('Delete by cross button', 'annotation', 1, 2, 3)
        other = self.make('Keep running', 'annotation', 4, 5)
        first = self.call('claim_task', self.OWNER_A, task_id=job)
        live = self.call('submit_and_next', self.OWNER_A, outcome='annotated',
                         boxes=[self.BOX], **self.credentials(first))
        concurrent = self.call('claim_task', self.OWNER_B, task_id=other)
        saved = self.label(1).read_bytes()
        self.hub.open_task(job)
        page = self.hub.runs[job].page
        page.requestReview(page.files.item(2))
        self.assertIs(page.browser, page.views.currentWidget())
        button = self.task_close_button(job)

        with patch.object(QMessageBox, 'question', return_value=QMessageBox.No) as ask:
            button.click()
        ask.assert_called_once()
        _, _, prompt, choices, default = ask.call_args.args
        self.assertIn('Delete by cross button', prompt)
        self.assertEqual(QMessageBox.Yes | QMessageBox.No, choices)
        self.assertEqual(QMessageBox.No, default)
        self.assertEqual(job, self.hub.tabs.activeTask)
        self.assertEqual('running', self.hub.registry.get(job)['state'])
        self.assertEqual(live['image_revision'], self.hub.runs[job].issued[1])
        for index in (2, 3, 4, 5):
            self.assertTrue(self.window.fileModel.isAgentLockedPath(self.image(index)))

        with patch.object(QMessageBox, 'question', return_value=QMessageBox.Yes) as ask:
            button.click()
        ask.assert_called_once()
        self.assertNotIn(job, [self.hub.tabs.tabbar.tabData(i)
                               for i in range(self.hub.tabs.tabbar.count())])
        self.assertEqual('', self.hub.tabs.activeTask)
        self.assertIsNone(self.hub.registry.get(job))
        self.assertNotIn(job, self.hub.runs)
        self.assertIsNotNone(self.hub.registry.get(other))
        self.hub.tabs.task_menu.aboutToShow.emit()
        self.assertFalse(any('Delete by cross button' in item.text()
                             for item in self.hub.tabs.task_menu.actions()))
        for index in (2, 3):
            model_index = self.window.fileModel.index(self.session.row_for(self.image(index)))
            self.assertTrue(self.window.fileModel.flags(model_index) & Qt.ItemIsSelectable)
            self.assertFalse(self.label(index).exists())
        for index in (4, 5):
            self.assertTrue(self.window.fileModel.isAgentLockedPath(self.image(index)))
        self.assertEqual(saved, self.label(1).read_bytes())
        with self.assertRaises(ValueError):
            self.call('submit_and_next', self.OWNER_A, outcome='empty', **self.credentials(live))
        following = self.call('submit_and_next', self.OWNER_B, outcome='empty',
                              **self.credentials(concurrent))
        self.assertEqual('5.png', following['image'])

    def test_canceling_unsaved_review_vetoes_confirmed_task_tab_close(self):
        job = self.make('Review before closing', 'annotation', 2, 3)
        current = self.call('claim_task', self.OWNER_A, task_id=job)
        self.call('submit_and_next', self.OWNER_A, outcome='annotated',
                  boxes=[self.BOX], **self.credentials(current))
        page = self.hub.runs[job].page
        page.requestReview(page.files.item(0))
        doc = page.review.doc
        self.assertIsNotNone(doc)
        button = self.task_close_button(job)

        with patch.object(QMessageBox, 'question', return_value=QMessageBox.Yes) as ask:
            with patch.object(page.review, 'can_leave', return_value=False) as leave:
                button.click()
        ask.assert_called_once()
        leave.assert_called_once()
        self.assertEqual(job, self.hub.tabs.activeTask)
        self.assertIs(doc, page.review.doc)
        self.assertEqual('running', self.hub.registry.get(job)['state'])
        for index in (2, 3):
            self.assertTrue(self.window.fileModel.isAgentLockedPath(self.image(index)))

        with patch.object(QMessageBox, 'question', return_value=QMessageBox.Yes):
            button.click()
        self.assertIsNone(self.hub.registry.get(job))
        self.assertNotIn(job, self.hub.runs)
        self.assertTrue(self.label(2).exists())
        for index in (2, 3):
            self.assertFalse(self.window.fileModel.isAgentLockedPath(self.image(index)))

    def test_close_tab_keeps_label_if_worker_finishes_while_prompt_is_open(self):
        job = self.make('Finish during confirmation', 'annotation', 2)
        current = self.call('claim_task', self.OWNER_A, task_id=job)

        def finish_then_close(*args, **kwargs):
            result = self.call('submit_and_next', self.OWNER_A, outcome='annotated',
                               boxes=[self.BOX], **self.credentials(current))
            self.assertTrue(result['complete'])
            return QMessageBox.Yes

        with patch.object(QMessageBox, 'question', side_effect=finish_then_close) as ask:
            self.task_close_button(job).click()
        ask.assert_called_once()
        self.assertEqual('', self.hub.tabs.activeTask)
        self.assertEqual(1, self.hub.tabs.tabbar.count())
        self.assertIsNone(self.hub.registry.get(job))
        self.assertTrue(self.label(2).exists())
        self.assertFalse(self.window.fileModel.isAgentLockedPath(self.image(2)))

    def test_close_tab_for_stopped_and_completed_tasks_also_asks_before_deleting(self):
        for index, state in ((2, 'stopped'), (3, 'complete')):
            with self.subTest(state=state):
                job = self.make(f'Already {state}', 'annotation', index)
                if state == 'stopped':
                    self.assertTrue(self.hub.stop_task(job))
                else:
                    frame = self.call('claim_task', self.OWNER_A, task_id=job)
                    self.call('submit_and_next', self.OWNER_A, outcome='annotated',
                              boxes=[self.BOX], **self.credentials(frame))
                self.assertEqual(state, self.hub.registry.get(job)['state'])
                button = self.task_close_button(job)
                with patch.object(QMessageBox, 'question', return_value=QMessageBox.No) as ask:
                    button.click()
                ask.assert_called_once()
                self.assertEqual(state, self.hub.registry.get(job)['state'])
                with patch.object(QMessageBox, 'question', return_value=QMessageBox.Yes) as ask:
                    button.click()
                ask.assert_called_once()
                self.assertIsNone(self.hub.registry.get(job))
                self.assertEqual(1, self.hub.tabs.tabbar.count())
        self.assertTrue(self.label(3).exists())

    def test_two_task_tabs_have_independent_workers_preview_and_label_writes(self):
        self.label(2).write_bytes(self.ORIGINAL)
        self.label(3).write_bytes(self.ORIGINAL)
        rework = self.make('Fix existing boxes','rework',2,3)
        annotate = self.make('Label new images','annotation',4,5)
        a = self.call('claim_task',self.OWNER_A,task_id=rework,worker_name='worker A')
        b = self.call('claim_task',self.OWNER_B,task_id=annotate,worker_name='worker B')
        self.assertEqual(('2.png','4.png'),(a['image'],b['image']))
        self.assertEqual(1,len(a['previous_annotations']))
        self.assertNotIn('previous_annotations',b)
        with self.assertRaises(ValueError):
            self.call('claim_task',self.OWNER_B,task_id=rework)
        with self.assertRaises(ValueError):
            self.call('current_task_image',self.OWNER_A,task_id=annotate)
        with self.assertRaises(ValueError):
            self.call('submit_and_next',self.OWNER_A,outcome='empty',**self.credentials(b))
        self.assertFalse(self.label(4).exists())

        self.call('preview_box',self.OWNER_A,box_id=1,box=self.BOX,**self.credentials(a))
        self.call('preview_box',self.OWNER_B,box_id=2,box=dict(self.BOX,cx=40),**self.credentials(b))
        pa = self.hub.runs[rework].page
        pb = self.hub.runs[annotate].page
        self.assertEqual({1},set(pa.preview.boxes))
        self.assertEqual({2},set(pb.preview.boxes))
        self.assertEqual((2,2),(pa.files.count(),pb.files.count()))
        for i in (2,3,4,5):
            self.assertTrue(self.window.fileModel.isAgentLockedPath(self.image(i)))
        self.assertFalse(self.window.fileModel.isAgentLockedPath(self.image(0)))
        self.assertEqual(self.image(0),self.window.filePath)

        # Closing and reopening a tab must not stop or reset its runtime.
        self.hub.tabs.hideTask(annotate)
        self.assertEqual('running',self.call('task_status',task_id=annotate)['state'])
        self.hub.open_task(annotate)
        self.assertIs(pb,self.hub.runs[annotate].page)
        self.assertEqual({2},set(pb.preview.boxes))

        a2 = self.call('edit_labels_and_next',self.OWNER_A,mode='append',boxes=[self.BOX],
                       **self.credentials(a))
        b2 = self.call('submit_and_next',self.OWNER_B,outcome='annotated',boxes=[self.BOX],
                       **self.credentials(b))
        self.assertEqual(('3.png','5.png'),(a2['image'],b2['image']))
        self.assertEqual(2,len(self.label(2).read_bytes().splitlines()))
        self.assertEqual(self.ORIGINAL,self.label(3).read_bytes())
        self.assertEqual(1,len(self.label(4).read_bytes().splitlines()))
        self.assertFalse(self.label(5).exists())
        self.assertEqual(2,self.window.fileModel.annotationCount(self.window.fileModel.index(2)))
        self.assertEqual(1,self.window.fileModel.annotationCount(self.window.fileModel.index(4)))

        with patch.object(QMessageBox,'question',return_value=QMessageBox.Yes):
            pa.stopRequested.emit()
        self.assertEqual('stopped',self.call('task_status',task_id=rework)['state'])
        self.assertFalse(self.window.fileModel.isAgentLockedPath(self.image(3)))
        self.assertTrue(self.window.fileModel.isAgentLockedPath(self.image(5)))
        self.assertEqual('running',self.call('task_status',task_id=annotate)['state'])
        with self.assertRaises(ValueError):
            self.call('edit_labels_and_next',self.OWNER_A,mode='append',boxes=[self.BOX],
                      **self.credentials(a2))
        done = self.call('submit_and_next',self.OWNER_B,outcome='empty',**self.credentials(b2))
        self.assertTrue(done['complete'])
        self.assertFalse(self.window.fileModel.isAgentLockedPath(self.image(5)))
        self.assertTrue(self.call('submit_and_next',self.OWNER_B,outcome='empty',
                                  **self.credentials(b2))['complete'])
        with self.assertRaises(ValueError):
            self.call('submit_and_next',self.OWNER_A,outcome='empty',**self.credentials(b2))

    def test_path_and_output_alias_conflicts_do_not_create_extra_jobs(self):
        alternate = self.image(5)
        existing = self.image(4)
        original_resolver = self.window.annotationBasePathForImage
        with patch.object(self.window,'annotationBasePathForImage',
                          side_effect=lambda path:original_resolver(existing if path==alternate else path)):
            job = self.make('Own output','annotation',4,show=False)
            with self.assertRaisesRegex(ValueError,'reserved'):
                self.make('Duplicate image','annotation',4,show=False)
            with self.assertRaisesRegex(ValueError,'reserved'):
                self.make('Duplicate output','annotation',5,show=False)
            listed = self.call('list_tasks')['tasks']
            self.assertEqual([job],[row['task_id'] for row in listed])
            self.assertNotIn('owner',listed[0])

    def test_disconnect_holds_unfinished_images_and_resume_rotates_revision(self):
        job = self.make('Resume example','annotation',4,5)
        before = self.call('claim_task',self.OWNER_A,task_id=job)
        old = self.call('submit_and_next',self.OWNER_A,outcome='empty',**self.credentials(before))
        self.call('_disconnect_managed_worker',self.OWNER_A)
        paused = self.call('task_status',task_id=job)
        self.assertEqual(('paused',1),(paused['state'],paused['remaining']))
        self.assertTrue(self.window.fileModel.isAgentLockedPath(self.image(5)))
        with self.assertRaises(ValueError):
            self.call('claim_task',self.OWNER_B,task_id=job)
        self.hub.runs[job].page.reopenRequested.emit()
        fresh = self.call('claim_task',self.OWNER_B,task_id=job)
        self.assertEqual('5.png',fresh['image'])
        self.assertNotEqual(old['image_revision'],fresh['image_revision'])
        with self.assertRaises(ValueError):
            self.call('submit_and_next',self.OWNER_A,outcome='empty',**self.credentials(fresh))
        with self.assertRaises(ValueError):
            self.call('submit_and_next',self.OWNER_B,outcome='empty',**self.credentials(old))
        self.assertTrue(self.call('submit_and_next',self.OWNER_B,outcome='empty',
                                  **self.credentials(fresh))['complete'])

    def test_human_edit_after_rework_issued_is_never_overwritten(self):
        self.label(2).write_bytes(self.ORIGINAL)
        job = self.make('Do not replace changed label','rework',2)
        first = self.call('claim_task',self.OWNER_A,task_id=job)
        changed = self.ORIGINAL + b'1 0.4 0.4 0.6 0.4 0.6 0.6 0.4 0.6\n'
        self.label(2).write_bytes(changed)
        with self.assertRaises(ValueError):
            self.call('edit_labels_and_next',self.OWNER_A,mode='append',boxes=[self.BOX],
                      **self.credentials(first))
        self.assertEqual(changed,self.label(2).read_bytes())
        after = self.call('current_task_image',self.OWNER_A,task_id=job)
        self.assertTrue(after['complete'])
        self.assertEqual(1,after['skipped'])

    def test_queued_and_paused_progress_survives_project_reconnect(self):
        job = self.make('Durable managed queue','annotation',3,4)
        other = self.make('Still waiting','annotation',5)
        first = self.call('claim_task',self.OWNER_A,task_id=job)
        self.call('submit_and_next',self.OWNER_A,outcome='empty',**self.credentials(first))
        self.session.stop()
        self.session.queue = AgentQueue(self.database,self.session.context())
        status = {item['task_id']:item for item in self.call('list_tasks')['tasks']}
        self.assertEqual(('paused',1),(status[job]['state'],status[job]['remaining']))
        self.assertEqual('queued',status[other]['state'])
        self.hub.open_task(job)
        self.assertEqual(job,self.hub.tabs.activeTask)
        self.assertIn('3.png',self.hub.runs[job].page.files.item(0).text())
        self.hub.reopen_task(job)
        next_frame = self.call('claim_task',self.OWNER_C,task_id=job)
        self.assertEqual('4.png',next_frame['image'])
        self.assertTrue(self.label(3).exists())

    def test_review_draft_survives_a_hidden_tab_and_keyboard_save_is_scoped(self):
        self.window.resize(1024,768)
        self.window.show()
        self.app.processEvents()
        original_shortcuts = self.window.actions.save.shortcuts()
        self.assertTrue(original_shortcuts)
        job = self.make('Review an earlier image','annotation',2,3)
        first = self.call('claim_task',self.OWNER_A,task_id=job)
        next_frame = self.call('submit_and_next',self.OWNER_A,outcome='annotated',boxes=[self.BOX],
                               **self.credentials(first))
        self.hub.review_frame(job,0)
        run = self.hub.runs[job]
        editor = run.page.review
        self.assertEqual(self.image(2),editor.doc.path)
        editor.canvas.selectShape(editor.canvas.shapes[0])
        editor.delete_boxes()
        self.assertTrue(editor.dirty)
        self.addCleanup(setattr,editor,'saved_state',editor.signature(editor.canvas.shapes))
        self.hub.tabs.hideTask(job)
        self.assertEqual(original_shortcuts,self.window.actions.save.shortcuts())
        self.assertTrue(editor.dirty)
        self.hub.open_task(job)
        self.assertFalse(self.window.actions.save.shortcuts())
        editor.canvas.setFocus(Qt.OtherFocusReason)
        self.app.processEvents()
        QTest.keyClick(editor.canvas,Qt.Key_S,Qt.ControlModifier)
        self.assertFalse(editor.dirty)
        self.assertEqual(b'',self.label(2).read_bytes())
        self.assertEqual(self.image(0),self.window.filePath)
        self.assertFalse(self.label(0).exists())
        self.assertTrue(self.call('submit_and_next',self.OWNER_A,outcome='empty',
                                  **self.credentials(next_frame))['complete'])

    def test_separate_stdio_bridges_keep_ownership_and_pause_on_eof(self):
        self.session.stop()
        env = {**os.environ,'LOCALAPPDATA':str(self.root),'USERPROFILE':str(self.root),
               'HOME':str(self.root)}
        with patch.dict(os.environ,env,clear=True):
            self.session.enable(self.session.context())
            first = self.make('Worker one','annotation',2,3,show=False)
            second = self.make('Worker two','annotation',4,5,show=False)
            executable = os.environ.get('LABELIMG2_TEST_MCP_EXE')
            command = [executable] if executable else [
                sys.executable,str(Path(labelImg.__file__).parent/'labelimg_mcp.py')]
            processes = [subprocess.Popen(command,stdin=subprocess.PIPE,stdout=subprocess.PIPE,
                                          stderr=subprocess.DEVNULL,
                                          creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
                         for _ in range(2)]
            errors = []

            def rpc(process,index,name,**args):
                request = dict(jsonrpc='2.0',id=index,method='tools/call',
                               params=dict(name=name,arguments=args))
                process.stdin.write((json.dumps(request)+'\n').encode())
                process.stdin.flush()
                response = json.loads(process.stdout.readline())
                self.assertEqual(index,response['id'])
                return response['result']

            def decoded(result):
                self.assertNotIn('isError',result,result)
                return json.loads(result['content'][0]['text'])

            def client():
                try:
                    a,b = processes
                    one = decoded(rpc(a,1,'claim_task',task_id=first))
                    two = decoded(rpc(b,1,'claim_task',task_id=second))
                    self.assertEqual(('2.png','4.png'),(one['image'],two['image']))
                    self.assertTrue(rpc(b,2,'current_task_image',task_id=first)['isError'])
                    a.stdin.close()
                    self.assertEqual(0,a.wait(timeout=4))
                    continued = decoded(rpc(b,3,'submit_and_next',outcome='empty',
                                            **self.credentials(two)))
                    self.assertEqual('5.png',continued['image'])
                    self.assertEqual('paused',decoded(rpc(b,4,'task_status',task_id=first))['state'])
                except Exception as error:
                    errors.append(error)
                finally:
                    for process in processes:
                        if not process.stdin.closed:
                            process.stdin.close()
                    for process in processes:
                        process.wait(timeout=4)

            thread = threading.Thread(target=client,daemon=True)
            thread.start()
            deadline = time.monotonic()+16
            try:
                while thread.is_alive() and time.monotonic()<deadline:
                    self.app.processEvents()
                    time.sleep(.005)
                if thread.is_alive():
                    self.fail('Concurrent MCP roundtrip timed out')
                if errors:
                    raise errors[0]
                self.assertEqual(b'',self.label(4).read_bytes())
                self.assertFalse(self.label(2).exists())
            finally:
                for process in processes:
                    if process.poll() is None:
                        process.kill()
                        process.wait(timeout=4)
                thread.join(4)
                for process in processes:
                    process.stdout.close()
                    if not process.stdin.closed:
                        process.stdin.close()

    def test_queued_and_future_images_preview_saved_labels_without_claiming(self):
        self.label(2).write_bytes(self.ORIGINAL)
        self.label(3).write_bytes(self.ORIGINAL)
        job = self.make('Review existing boxes', 'rework', 2, 3)
        self.window.show()
        self.app.processEvents()
        page = self.hub.runs[job].page
        self.assertEqual('queued', self.hub.registry.get(job)['state'])
        self.assertIs(page.browser, page.views.currentWidget())
        self.assertFalse(page.browse.image.isNull())
        self.assertEqual('2.png', page.browse_title.text())
        self.assertEqual('apple (1)', page.labels.item(0).text())
        self.assertIsNone(page.review.doc)
        self.assertIsNone(self.hub.runs[job].issued)
        self.assertEqual('pending', self.session.queue.head(job)['state'])

        current = self.call('claim_task', self.OWNER_A, task_id=job)
        self.assertIs(page.preview, page.views.currentWidget())
        rect = page.files.visualItemRect(page.files.item(1))
        QTest.mouseClick(page.files.viewport(), Qt.LeftButton, pos=rect.center())
        self.assertEqual('3.png', page.browse_title.text())
        self.assertIs(page.browser, page.views.currentWidget())
        self.assertIsNone(page.review.doc)
        self.assertEqual('apple (1)', page.labels.item(0).text())
        self.call('preview_box', self.OWNER_A, box_id=2, box=self.BOX,
                  **self.credentials(current))
        self.assertEqual('apple (1)', page.labels.item(0).text())
        self.assertIn(2, page.preview.boxes)
        self.assertEqual(current['image_revision'], self.hub.runs[job].issued[1])
        self.assertEqual(self.ORIGINAL, self.label(3).read_bytes())

        self.call('edit_labels_and_next', self.OWNER_A, mode='append', boxes=[self.BOX],
                  **self.credentials(current))
        self.hub.tabs.showMain()
        self.window.loadFile(self.image(2))
        self.hub.open_task(job)
        page.requestReview(page.files.item(0))
        # A completed image already being edited in the main window remains viewable here.
        self.assertEqual(self.image(2), self.window.filePath)
        self.assertIs(page.browser, page.views.currentWidget())
        self.assertIsNone(page.review.doc)
        self.assertEqual('2.png', page.browse_title.text())
        self.assertEqual(2, len(page.browse.boxes))
