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
from xml.etree import ElementTree

os.environ.setdefault('QT_QPA_PLATFORM','offscreen')
from PyQt5.QtCore import QEvent, QItemSelectionModel, QPoint, QPointF, Qt
from PyQt5.QtGui import QImage, QMouseEvent
from PyQt5.QtTest import QTest
from PyQt5.QtWidgets import QApplication, QMessageBox
import labelImg
from libs.agent_tasks import AgentQueue, AgentTaskClock, digest, project_image_name
from libs.pascal_voc_io import PascalVocReader
from libs.ui_geometry import screen_work_areas
from test_delete_image import MemorySettings


class ProjectImageNameTests(unittest.TestCase):
    def test_mixed_short_and_long_roots_preserve_relative_case_and_folders(self):
        absolute = os.path.abspath(os.sep)
        root = os.path.join(absolute,'Users','runneradmin','images')
        short = os.path.join(absolute,'Users','RUNNER~1','images','nested','Photo.JPG')
        normalized = os.path.join(root,'nested','Photo.JPG')
        with patch('libs.agent_tasks.os.path.realpath',
                   side_effect=lambda p:normalized if p==short else p):
            self.assertEqual('nested/Photo.JPG',project_image_name(short,root))

    def test_outside_image_never_gets_a_parent_relative_name(self):
        root = os.path.abspath('project/images')
        other = os.path.abspath('project/private/Photo.JPG')
        with self.assertRaisesRegex(ValueError,'relative to the project'):
            project_image_name(other,root)


class AgentTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app=QApplication.instance() or QApplication([])

    def setUp(self):
        t=tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        root=Path(t.name)
        self.images=root/'images'
        self.labels=root/'labels'
        self.images.mkdir()
        self.labels.mkdir()
        for i in range(4):
            im=QImage(100,80,QImage.Format_RGB32)
            im.fill(Qt.white)
            self.assertTrue(im.save(str(self.images/('%d.png'%i))))
        preset=root/'class.txt'
        preset.write_text('apple\npipe_row\n',encoding='utf8')
        with patch.object(labelImg,'Settings',MemorySettings):
            self.w=labelImg.MainWindow(defaultPrefdefClassFile=str(preset))
        self.addCleanup(self.w.close)
        self.w.importDirImages(str(self.images),annotationDir=str(self.labels))
        self.w.annotationScanTimer.stop()
        self.w.annotationFormat='yolo_obb'
        self.s=self.w.agentSession
        self.addCleanup(self.discard_review)
        self.db=str(root/'test.sqlite3')
        self.s.queue=AgentQueue(self.db,self.s.context())
        self.box=dict(class_id=1,cx=55,cy=40,w=30,h=10,angle_deg=30)

    def call(self,name,**args):
        return json.loads(self.s.dispatch(name,args)[0]['text'])

    def start(self,**kw):
        return self.call('start_task',instructions='Only pipes',classes=['pipe_row'],**kw)

    def preview(self, info, slot, box):
        return self.call('preview_box', box_id=slot, box=box,
                         **{k:info[k] for k in ('task_id','image_token','image_revision')})

    def test_live_overlay_paints_prior_to_submit_and_is_never_an_annotation(self):
        self.w.show()
        a=self.start(count=2)
        canvas=self.s.monitor.preview
        self.app.processEvents()
        before=canvas.grab().toImage()
        self.assertEqual(1,self.preview(a,1,self.box)['preview_count'])
        self.app.processEvents()
        self.assertNotEqual(before, canvas.grab().toImage())
        self.assertAlmostEqual(55.0,sum(x for x,y in canvas.boxes[1][1])/4)
        self.assertEqual(1,self.preview(a,1,dict(self.box,cx=40))['preview_count'])
        self.assertAlmostEqual(40.0,sum(x for x,y in canvas.boxes[1][1])/4)
        self.assertEqual(2,self.preview(a,2,dict(self.box,cx=70))['preview_count'])
        self.assertFalse(self.w.canvas.shapes)
        self.assertFalse(self.w.dirty)
        self.assertEqual('2.png',Path(self.w.filePath).name)
        self.assertFalse(list(self.labels.iterdir()))
        with self.assertRaises(ValueError):
            self.preview(a,2,dict(self.box,class_id=0))
        # Only the final supplied list may be written, not the two draft boxes.
        b=self.submit(a,'annotated',boxes=[self.box])
        self.assertEqual(1,len((self.labels/'0.txt').read_text().splitlines()))
        self.assertFalse(canvas.boxes)
        with self.assertRaises(ValueError):
            self.preview(a,1,self.box)
        self.preview(b,1,self.box)
        self.s.stop()
        self.assertFalse(canvas.boxes)
        self.assertFalse((self.labels/'1.txt').exists())

    def test_review_discards_overlay_and_late_preview_does_not_advance(self):
        a=self.start(count=2)
        self.preview(a,1,self.box)
        b=self.submit(a,'review',reason='ambiguous')
        self.assertFalse(self.s.monitor.preview.boxes)
        self.assertFalse((self.labels/'0.txt').exists())
        with self.assertRaises(ValueError):
            self.preview(a,2,self.box)
        self.assertEqual('2.png',Path(self.w.filePath).name)
        self.submit(b,'empty')
        with self.assertRaises(ValueError):
            self.preview(b,1,self.box)
        self.assertEqual(b'',(self.labels/'1.txt').read_bytes())

    def test_manual_switch_and_dirty_edit_do_not_interrupt_preview(self):
        a=self.start(count=2)
        self.preview(a,1,self.box)
        self.assertTrue(self.w.openNextImg())
        self.w.dirty=True
        self.assertEqual('3.png',Path(self.w.filePath).name)
        self.assertEqual(1,self.preview(a,1,self.box)['preview_count'])
        self.assertEqual('3.png',Path(self.w.filePath).name)
        self.w.dirty=False
        a=self.call('start_task',resume_task_id=a['task_id'])
        self.preview(a,1,self.box)
        self.call('start_task',resume_task_id=a['task_id'])
        self.assertFalse(self.s.monitor.preview.boxes)
        self.assertFalse(list(self.labels.iterdir()))

    def submit(self,info,outcome,**kw):
        return self.call('submit_and_next',outcome=outcome,
                         **{k:info[k] for k in ('task_id','image_token','image_revision')},**kw)

    def edit(self, info, mode, boxes, **kw):
        return self.call('edit_labels_and_next', mode=mode, boxes=boxes,
                         **{k:info[k] for k in ('task_id','image_token','image_revision')}, **kw)

    def stage_rework(self, *indices):
        self.s.stage_selection([str(self.images / ('%d.png' % i)) for i in indices],
                               rework=True)
        return self.start(use_staged=True)

    def test_append_rework_keeps_original_obb_lines_and_counts_only_new_boxes_for_timing(self):
        path = self.labels / '0.txt'
        old = (b'\xef\xbb\xbf# old annotation\r\n'
               b'0  0.123456789 0.1 0.5 0.1 0.5 0.61 0.15 0.6  \r\n'
               b'1 0.2 0.2 0.4 0.2 0.4 0.4 0.2 0.4')
        path.write_bytes(old)
        (self.labels / '1.txt').write_bytes(b'')
        first = self.stage_rework(0, 1)
        self.assertEqual(['apple', 'pipe_row'],
                         [box['label'] for box in first['previous_annotations']])
        second = self.edit(first, 'append', [self.box])
        self.assertEqual('1.png', second['image'])
        new = path.read_bytes()
        self.assertTrue(new.startswith(old + b'\r\n1 '))
        self.assertEqual(4, len(new.splitlines()))
        self.assertEqual(3, self.w.fileModel.annotationCount(self.w.fileModel.index(0)))
        self.assertEqual(1, self.s.task_clock.snapshot()[2])
        backup = Path(self.s.queue.backup_root) / first['task_id'] / '0.txt.bak'
        self.assertEqual(old, backup.read_bytes())
        self.assertEqual(second['image_token'], self.edit(first, 'append', [self.box])['image_token'])
        self.assertEqual(new, path.read_bytes())
        self.submit(second, 'empty')

    def test_replace_yolo_classes_keeps_other_rows_and_rejects_wrong_format(self):
        self.w.annotationFormat = 'yolo'
        self.s.queue = AgentQueue(self.db, self.s.context())
        path = self.labels / '0.txt'
        kept = b'0  0.4123456789 0.50 0.20 0.30\n'
        path.write_bytes(b'1 .4 .4 .2 .2\n' + kept + b'1 .6 .6 .2 .2\n')
        bad = self.labels / '1.txt'
        wrong_format = b'0 .1 .1 .5 .1 .5 .5 .1 .5\n'
        bad.write_bytes(wrong_format)
        first = self.stage_rework(0, 1)
        second = self.edit(first, 'replace_classes', [dict(self.box, angle_deg=0)], class_ids=[1])
        self.assertEqual(kept + b'1 0.55 0.5 0.3 0.125\n', path.read_bytes())
        with self.assertRaisesRegex(ValueError, 'format differs'):
            self.edit(second, 'append', [dict(self.box, angle_deg=0)])
        self.assertEqual(wrong_format, bad.read_bytes())

    def test_replace_xml_class_can_relabel_and_keeps_other_objects_and_metadata(self):
        self.w.annotationFormat = 'xml'
        self.s.queue = AgentQueue(self.db, self.s.context())
        path = self.labels / '0.xml'
        old = (b'<annotation verified="yes"><filename>0.png</filename>'
               b'<size><width>100</width><height>80</height><depth>3</depth></size>'
               b'<source><database>My source</database></source>'
               b'<object custom="keep"><name>apple</name><difficult>1</difficult>'
               b'<extra>keep  both spaces</extra><robndbox><cx>30.123456789</cx><cy>20</cy>'
               b'<w>8</w><h>10</h><angle>0.135792468</angle></robndbox></object>'
               b'<object><name>pipe_row</name><bndbox><xmin>20</xmin><ymin>20</ymin>'
               b'<xmax>30</xmax><ymax>30</ymax></bndbox></object></annotation>')
        path.write_bytes(old)
        self.s.stage_selection([str(self.images / '0.png')], rework=True)
        first = self.call('start_task', use_staged=True, instructions='Replace pipes with apples')
        done = self.edit(first, 'replace_classes', [dict(self.box, class_id=0)], class_ids=[1])
        self.assertTrue(done['complete'])
        root = ElementTree.parse(path).getroot()
        self.assertEqual('yes', root.get('verified'))
        self.assertEqual('My source', root.findtext('source/database'))
        retained, added = root.findall('object')
        self.assertEqual(ElementTree.tostring(ElementTree.fromstring(old).find('object')),
                         ElementTree.tostring(retained))
        self.assertEqual('apple', added.findtext('name'))
        self.assertAlmostEqual(0.5235987756, float(added.findtext('robndbox/angle')))
        self.assertEqual(old, (Path(self.s.queue.backup_root) / first['task_id'] / '0.xml.bak').read_bytes())

    def test_partial_rework_requires_guard_revision_and_allowed_classes(self):
        first = self.start(count=1)
        with self.assertRaisesRegex(ValueError, 'authorized rework'):
            self.edit(first, 'append', [self.box])
        self.assertFalse(list(self.labels.iterdir()))
        self.submit(first, 'annotated', boxes=[self.box])
        path = self.labels / '0.txt'
        old = path.read_bytes()
        first = self.stage_rework(0)
        with self.assertRaisesRegex(ValueError, 'revision changed'):
            self.edit(dict(first, image_revision='stale'), 'append', [self.box])
        for ids in ([], [0], [True], [1, 1], [{}]):
            with self.subTest(ids=ids), self.assertRaisesRegex(ValueError, 'distinct class_ids'):
                self.edit(first, 'replace_classes', [self.box], class_ids=ids)
        with self.assertRaisesRegex(ValueError, 'append does not accept'):
            self.edit(first, 'append', [self.box], class_ids=[1])
        self.assertEqual(old, path.read_bytes())
        changed = old + b'\n'
        path.write_bytes(changed)
        with self.assertRaisesRegex(ValueError, 'label.*changed'):
            self.edit(first, 'append', [self.box])
        self.assertEqual(changed, path.read_bytes())
        self.assertFalse(Path(self.s.queue.backup_root).exists())

    def test_append_without_new_boxes_is_a_noop_and_can_be_reworked_again(self):
        first = self.start(count=1)
        self.submit(first, 'annotated', boxes=[self.box])
        path = self.labels / '0.txt'
        old, mtime = path.read_bytes(), path.stat().st_mtime_ns
        first = self.stage_rework(0)
        self.assertTrue(self.edit(first, 'append', [])['complete'])
        self.assertEqual((old, mtime), (path.read_bytes(), path.stat().st_mtime_ns))
        self.assertFalse(Path(self.s.queue.backup_root).exists())
        again = self.call('request_rework', task_id=first['task_id'], instructions='Remove pipes')
        done = self.edit(again, 'replace_classes', [], class_ids=[1])
        self.assertEqual(1, done['empty'])
        self.assertEqual(b'', path.read_bytes())

    def test_rework_whole_batch_starts_without_a_popup_and_backs_up_only_agent_outputs(self):
        first = self.start(count=4)
        second = self.submit(first, 'annotated', boxes=[self.box])
        third = self.submit(second, 'annotated', boxes=[self.box])
        old_first = (self.labels / '0.txt').read_bytes()
        manual_edit = b'0 0.1 0.1 0.4 0.1 0.4 0.5 0.1 0.5\n'
        (self.labels / '1.txt').write_bytes(manual_edit)
        # A human label that appears on a previously pending frame is not in scope.
        (self.labels / '3.txt').write_bytes(manual_edit)
        with patch.object(QMessageBox, 'exec_', side_effect=AssertionError('Unexpected approval')):
            replacement = self.call('request_rework', task_id=first['task_id'], scope='all',
                                    instructions='Use the corrected class and tighten the boxes.',
                                    classes=['apple'])
        self.assertEqual(replacement['task_id'], replacement['rework_id'])
        self.assertEqual(first['task_id'], replacement['source_task_id'])
        self.assertEqual(4, self.call('task_status')['total'])
        self.assertEqual(old_first, (self.labels / '0.txt').read_bytes())
        self.assertFalse(Path(self.s.queue.backup_root).exists())
        self.assertEqual(replacement, self.call('start_rework', rework_id=replacement['rework_id']))
        self.assertNotEqual(first['task_id'], replacement['task_id'])
        self.assertEqual('0.png', replacement['image'])
        self.assertEqual(1, replacement['previous_annotations'][0]['class_id'])
        self.assertEqual(4, len(replacement['previous_annotations'][0]['corners']))
        with self.assertRaisesRegex(ValueError, 'inactive'):
            self.submit(third, 'annotated', boxes=[self.box])
        fixed = dict(self.box, class_id=0, cx=48)
        self.assertEqual(1, self.preview(replacement, 1, fixed)['preview_count'])
        with patch.object(self.s.queue, 'backup_label', side_effect=OSError('no space')):
            with self.assertRaises(OSError):
                self.submit(replacement, 'annotated', boxes=[fixed])
        self.assertEqual(old_first, (self.labels / '0.txt').read_bytes())
        next_frame = self.submit(replacement, 'annotated', boxes=[fixed])
        self.assertEqual('2.png', next_frame['image'])
        new_label = (self.labels / '0.txt').read_bytes()
        self.assertNotEqual(old_first, new_label)
        self.assertEqual(b'0', new_label.split()[0])
        self.assertAlmostEqual(.48, sum(map(float, new_label.split()[1::2])) / 4)
        backup = Path(self.s.queue.backup_root) / replacement['task_id'] / '0.txt.bak'
        self.assertEqual(old_first, backup.read_bytes())
        self.assertEqual(manual_edit, (self.labels / '1.txt').read_bytes())
        done = self.submit(next_frame, 'empty')
        self.assertTrue(done['complete'])
        self.assertEqual(['1.png'], done['protected_images'])
        self.assertEqual(2, done['skipped'])
        self.assertEqual(manual_edit, (self.labels / '3.txt').read_bytes())

    def test_manually_selected_existing_labels_can_be_reworked_but_review_preserves_original(self):
        old = b'1 0.2 0.2 0.5 0.2 0.5 0.5 0.2 0.5\n'
        for i in (0, 1, 2):
            (self.labels / ('%d.txt' % i)).write_bytes(old)
        self.s.stage_selection([str(self.images / '0.png'), str(self.images / '1.png')],
                               rework=True)
        self.assertEqual('rework', self.call('task_status')['staged_mode'])
        with patch.object(QMessageBox, 'exec_', side_effect=AssertionError('Unexpected approval')):
            first = self.start(use_staged=True)
        self.assertEqual('0.png', first['image'])
        self.assertFalse(hasattr(self.s.monitor, 'rework_button'))
        self.assertEqual(old, (self.labels / '0.txt').read_bytes())
        second = self.submit(first, 'annotated', boxes=[dict(self.box, cx=65)])
        self.assertEqual('1.png', second['image'])
        done = self.submit(second, 'review', reason='新规则下位置无法确认')
        self.assertTrue(done['complete'])
        backups = Path(self.s.queue.backup_root) / first['task_id']
        self.assertEqual(old, (backups / '0.txt.bak').read_bytes())
        self.assertFalse((backups / '1.txt.bak').exists())
        self.assertEqual(old, (self.labels / '1.txt').read_bytes())
        self.assertEqual(old, (self.labels / '2.txt').read_bytes())

    def test_stopped_rework_does_not_restart_and_an_external_change_is_protected(self):
        old = b'1 0.2 0.2 0.5 0.2 0.5 0.5 0.2 0.5\n'
        target = self.labels / '0.txt'
        target.write_bytes(old)
        path = str(self.images / '0.png')
        self.s.stage_selection([path], rework=True)
        first = self.start(use_staged=True)
        self.s.stop_task()
        with self.assertRaisesRegex(ValueError, 'not active'):
            self.call('start_rework', rework_id=first['rework_id'])
        with self.assertRaisesRegex(ValueError, 'inactive'):
            self.submit(first, 'annotated', boxes=[self.box])
        self.assertEqual(old, target.read_bytes())

        self.s.stage_selection([path], rework=True)
        target.write_bytes(b'')
        done = self.start(use_staged=True)
        self.assertTrue(done['complete'])
        self.assertEqual(['0.png'], done['protected_images'])
        self.assertEqual(b'', target.read_bytes())
        self.assertFalse(Path(self.s.queue.backup_root).exists())

    def click_task_image(self, seq):
        files = self.s.monitor.files
        item = files.item(seq)
        files.scrollToItem(item)
        self.app.processEvents()
        QTest.mouseClick(files.viewport(), Qt.LeftButton,
                         pos=files.visualItemRect(item).center())
        self.app.processEvents()

    def discard_review(self):
        with patch.object(QMessageBox, 'question', return_value=QMessageBox.Discard):
            self.s.monitor.closeReview()

    def test_review_completed_box_in_task_window_while_agent_keeps_working(self):
        first = self.start(count=3)
        second = self.submit(first, 'annotated', boxes=[self.box])
        monitor = self.s.monitor
        self.click_task_image(1)
        self.assertIsNone(monitor.review.doc)
        self.click_task_image(0)
        editor = monitor.review
        self.assertIs(editor, monitor.views.currentWidget())
        self.assertEqual('0.png', Path(editor.doc.path).name)
        self.assertEqual('3.png', Path(self.w.filePath).name)
        self.assertFalse(self.w.canvas.shapes)
        self.assertEqual('pipe_row', editor.canvas.shapes[0].label)

        editor.canvas.selectShape(editor.canvas.shapes[0])
        editor.classes.setCurrentText('apple')
        editor.rename_button.click()
        self.assertTrue(editor.dirty)
        self.assertEqual('apple', editor.canvas.shapes[0].label)
        self.assertEqual(b'1', (self.labels / '0.txt').read_bytes().split()[0])

        self.preview(second, 1, self.box)
        self.assertEqual(1, len(monitor.preview.boxes))
        third = self.submit(second, 'annotated', boxes=[self.box])
        self.assertEqual('2.png', third['image'])
        self.assertEqual(0, monitor.files.currentRow())
        self.assertIs(editor, monitor.views.currentWidget())
        self.assertTrue(editor.dirty)
        self.assertTrue(editor.save())
        saved = (self.labels / '0.txt').read_bytes()
        self.assertEqual(b'0', saved.split()[0])
        self.assertEqual(9, len(saved.split()))
        self.submit(first, 'annotated', boxes=[self.box])
        self.assertEqual(saved, (self.labels / '0.txt').read_bytes())

        monitor.review.live_button.click()
        self.assertIs(monitor.preview, monitor.views.currentWidget())
        self.assertEqual(third['task_id'], self.s.active)
        self.assertEqual('3.png', Path(self.w.filePath).name)
        self.preview(third, 1, self.box)
        self.assertTrue(self.submit(third, 'empty')['complete'])

    def test_review_draft_survives_task_completion_and_checks_external_changes(self):
        first = self.start(count=2)
        second = self.submit(first, 'annotated', boxes=[self.box])
        self.click_task_image(0)
        monitor = self.s.monitor
        editor = monitor.review
        editor.canvas.selectShape(editor.canvas.shapes[0])
        editor.delete_button.click()
        self.assertTrue(editor.dirty)
        self.assertTrue(self.submit(second, 'empty')['complete'])
        self.assertIs(editor, monitor.views.currentWidget())
        self.assertTrue(editor.dirty)
        self.assertTrue(self.w.fileModel.isAgentLockedPath(str(self.images / '0.png')))
        self.assertFalse(self.w.fileModel.isAgentLockedPath(str(self.images / '1.png')))

        with patch.object(QMessageBox, 'question', return_value=QMessageBox.Cancel):
            self.click_task_image(1)
            self.assertEqual(0, monitor.files.currentRow())
            self.assertIs(editor, monitor.views.currentWidget())
        path = self.labels / '0.txt'
        path.write_bytes(b'')
        self.assertFalse(editor.save())
        self.assertEqual(b'', path.read_bytes())
        self.assertTrue(editor.dirty)
        with patch.object(QMessageBox, 'question', return_value=QMessageBox.Discard):
            self.assertTrue(monitor.closeReview())
        self.assertFalse(self.w.fileModel.isAgentLockedPath(str(self.images / '0.png')))

    def test_task_review_can_add_box_to_uncertain_frame_in_original_xml_format(self):
        self.s.queue.db.close()
        self.w.annotationFormat = 'xml'
        self.s.queue = AgentQueue(self.db, self.s.context())
        first = self.start(count=2)
        second = self.submit(first, 'review', reason='occlusion')
        self.click_task_image(0)
        editor = self.s.monitor.review
        self.assertEqual('0.png', Path(editor.doc.path).name)
        self.assertFalse(editor.canvas.shapes)
        self.assertFalse((self.labels / '0.xml').exists())
        editor.classes.setCurrentText('pipe_row')
        canvas = editor.canvas
        editor.draw_button.click()
        start, end = (((point + canvas.offsetToCenter()) * canvas.scale).toPoint()
                      for point in (QPointF(20, 20), QPointF(60, 55)))
        QTest.mousePress(canvas, Qt.LeftButton, pos=start)
        QApplication.sendEvent(canvas, QMouseEvent(
            QEvent.MouseMove, QPointF(end), Qt.NoButton, Qt.LeftButton, Qt.NoModifier))
        QTest.mouseRelease(canvas, Qt.LeftButton, pos=end)
        self.assertEqual(1, len(canvas.shapes))
        self.assertTrue(editor.save())
        written = PascalVocReader(str(self.labels / '0.xml'), strict=True)
        self.assertEqual('pipe_row', written.getShapes()[0][0])
        self.assertEqual(1, self.w.fileModel.annotationCount(self.w.fileModel.index(0)))
        self.assertEqual(second['task_id'], self.s.active)
        self.assertEqual('2.png', Path(self.w.filePath).name)
        self.assertFalse((self.labels / '0.txt').exists())

    def test_review_refuses_a_completed_image_already_open_on_main_canvas(self):
        first = self.start(count=1)
        self.assertTrue(self.submit(first, 'annotated', boxes=[self.box])['complete'])
        self.w.filesm.setCurrentIndex(self.w.fileModel.index(0),
                                      QItemSelectionModel.ClearAndSelect)
        self.assertEqual('0.png', Path(self.w.filePath).name)
        self.click_task_image(0)
        self.assertIsNone(self.s.monitor.review.doc)
        self.assertTrue(self.s.monitor.review_hint.isVisible())
        self.assertEqual('pipe_row', self.w.canvas.shapes[0].label)

    def test_resuming_same_task_keeps_review_and_resumes_from_next_frame(self):
        first = self.start(count=2)
        self.submit(first, 'annotated', boxes=[self.box])
        self.click_task_image(0)
        editor = self.s.monitor.review
        editor.canvas.selectShape(editor.canvas.shapes[0])
        editor.delete_boxes()
        self.s.stop_task()
        next_frame = self.call('start_task', resume_task_id=first['task_id'])
        self.assertEqual('1.png', next_frame['image'])
        self.assertEqual('0.png', Path(editor.doc.path).name)
        self.assertTrue(editor.dirty)
        self.assertIs(editor, self.s.monitor.views.currentWidget())

    def test_mouse_frame_selection_and_right_click_stages_all_rows(self):
        self.w.resize(1000,800)
        self.w.show()
        self.app.processEvents()
        view=self.w.fileListView
        first=view.visualRect(self.w.fileModel.index(1)).center()
        last=view.visualRect(self.w.fileModel.index(3)).center()
        QTest.mousePress(view.viewport(),Qt.LeftButton,Qt.NoModifier,first)
        QTest.mouseMove(view.viewport(),last)
        QTest.mouseRelease(view.viewport(),Qt.LeftButton,Qt.NoModifier,last)
        self.assertEqual([1,2,3],sorted(i.row() for i in self.w.filesm.selectedIndexes()))
        QTest.mousePress(view.viewport(),Qt.RightButton,Qt.NoModifier,last)
        self.assertEqual([1,2,3],sorted(i.row() for i in self.w.filesm.selectedIndexes()))
        def choose(*_):
            actions = self.w.fileListContextMenu.actions()
            next(action for action in actions if action.objectName() == 'newAgentTask').trigger()
        with (patch.object(self.w.fileListContextMenu,'exec_',side_effect=choose),
              patch.object(self.s.managed, 'show_create', side_effect=self.s.stage_selection) as create):
            self.w.showFileListContextMenu(last)
        create.assert_called_once_with([str(self.images / ('%d.png' % i)) for i in (1,2,3)])
        self.assertEqual(3,self.call('task_status')['staged_count'])
        self.assertEqual('0.png',Path(self.w.filePath).name)
        for row in (1,2,3):
            self.assertFalse(self.w.fileModel.index(row).flags() & Qt.ItemIsSelectable)
        self.assertFalse(self.w.openNextImg())
        a=self.start(use_staged=True)
        self.assertEqual('1.png',a['image'])
        self.s.monitor.hide()
        b=self.submit(a,'empty')
        self.assertFalse(self.s.monitor.isVisible())
        self.assertEqual('2.png',b['image'])
        self.s.stop_task()
        self.assertTrue(self.w.openNextImg())
        self.assertTrue((self.labels/'1.txt').exists())
        self.assertFalse((self.labels/'2.txt').exists())
        with self.assertRaises(ValueError):
            self.submit(b,'empty')

    def test_legacy_labeled_image_reports_no_normal_add_but_stages_rework(self):
        path = self.labels / '1.txt'
        path.write_bytes(b'')  # An empty label file is still an existing label.
        index = self.w.fileModel.index(1)
        image = str(self.images / '1.png')

        with patch.object(QMessageBox, 'warning') as warning:
            self.s.stage_selection([image])
        warning.assert_called_once()
        self.assertEqual(self.s.tr_ui(
            'No images added. To edit existing labels, choose “Stage for rework” from the image menu.'),
            warning.call_args.args[2])
        self.assertFalse(self.s.monitor.isVisible())
        self.assertEqual('Waiting for a task', self.s.window_state)
        self.assertEqual(0, self.call('task_status')['staged_count'])
        self.assertFalse(self.w.fileModel.isAgentLocked(index))

        self.s.stage_selection([image], rework=True)
        self.assertEqual(1, self.call('task_status')['staged_count'])
        self.assertEqual('rework', self.call('task_status')['staged_mode'])
        self.assertEqual('1.png', self.s.monitor.files.item(0).text())
        self.assertTrue(self.w.fileModel.isAgentLocked(index))
        first = self.start(use_staged=True)
        self.assertEqual('1.png', first['image'])
        self.assertEqual([], first['previous_annotations'])
        self.assertEqual(b'', path.read_bytes())

    def test_mixed_normal_selection_reports_only_actually_staged_images(self):
        (self.labels / '0.txt').write_bytes(b'')
        with patch.object(self.w, 'status') as status:
            self.s.stage_selection([str(self.images / '0.png'), str(self.images / '1.png')])
        self.assertEqual(1, self.call('task_status')['staged_count'])
        self.assertEqual('1', self.s.window_progress)
        self.assertEqual(1, self.s.monitor.files.count())
        self.assertEqual('1.png', self.s.monitor.files.item(0).text())
        self.assertFalse(self.w.fileModel.isAgentLocked(self.w.fileModel.index(0)))
        status.assert_any_call(self.s.tr_ui('Added {added} image(s); skipped {skipped} for this task mode.')
                               .format(added=1, skipped=1))

    def test_candidate_filters_no_locks_and_cannot_open_external_paths(self):
        (self.labels/'1.txt').write_bytes(b'')
        self.assertEqual(['0.png','2.png'],[r['image'] for r in self.call(
            'list_images',unlabeled_only=True,limit=2)['images']])
        with self.assertRaises(ValueError):
            self.call('inspect_image',image='../test.sqlite3')
        with self.assertRaises(ValueError):
            self.start(images=['0.png','../x.png'])
        self.assertFalse(self.s.has_reservations)
        self.assertTrue(self.w.fileModel.index(0).flags() & Qt.ItemIsSelectable)
        a=self.start(images=['2.png','2.png','1.png','3.png'])
        self.assertFalse(self.w.loadFile(str(self.images/'2.png')))
        self.assertEqual('0.png',Path(self.w.filePath).name)
        self.w.dirty=True
        b=self.submit(a,'annotated',boxes=[self.box])
        self.assertEqual('3.png',b['image'])
        self.assertTrue(self.w.dirty)
        self.w.dirty=False
        done=self.submit(b,'empty')
        self.assertEqual((3,1,1),(done['total'],done['skipped'],done['annotated']))
        self.assertTrue(self.w.fileModel.index(2).flags() & Qt.ItemIsSelectable)
        self.assertEqual(1,self.w.fileModel.annotationCount(self.w.fileModel.index(2)))

    @unittest.skipUnless(os.name=='nt','Windows short path aliases only')
    def test_windows_short_image_root_through_listing_task_and_review(self):
        import ctypes
        buffer=ctypes.create_unicode_buffer(32768)
        if not ctypes.windll.kernel32.GetShortPathNameW(str(self.images),buffer,len(buffer)):
            self.skipTest('Windows could not supply a short path for this test volume')
        short=buffer.value
        if os.path.normcase(short)==os.path.normcase(os.path.realpath(self.images)):
            self.skipTest('8.3 aliases are not enabled for this temporary directory')
        self.s.stop()
        self.w.importDirImages(short,annotationDir=str(self.labels))
        self.w.annotationScanTimer.stop()
        self.s.queue=AgentQueue(self.db,self.s.context())
        items=self.call('list_images')['images']
        self.assertEqual(['0.png','1.png','2.png','3.png'],[p['image'] for p in items])
        first=self.start(images=['2.png'])
        self.assertEqual('2.png',first['image'])
        done=self.submit(first,'review',reason='ambiguous')
        self.assertTrue(done['complete'])
        self.assertEqual([{'image':'2.png','reason':'ambiguous'}],done['review'])

    def test_one_dirty_manual_image_cannot_be_reserved(self):
        self.w.dirty=True
        try:
            with self.assertRaisesRegex(ValueError,'manual edit'):
                self.start(images=['0.png','2.png'])
            self.assertFalse(self.s.has_reservations)
            self.assertEqual('0.png',Path(self.w.filePath).name)
        finally:
            self.w.dirty=False

    def test_task_window_recovers_after_minimize_without_resetting_the_task(self):
        self.w.show()
        current=self.start(images=['2.png','3.png'])
        monitor=self.s.monitor
        self.preview(current,1,self.box)
        self.app.processEvents()
        monitor.resize(4484,519)
        monitor.move(3360,1413)
        monitor.showMinimized()
        self.app.processEvents()
        self.s.show_monitor()
        self.app.processEvents()
        self.assertTrue(monitor.isVisible())
        self.assertFalse(monitor.isMinimized())
        self.assertTrue(any(area.contains(monitor.frameGeometry()) for area in screen_work_areas()),
                        monitor.frameGeometry())
        self.assertEqual(1,len(monitor.preview.boxes))
        self.assertEqual(current['task_id'],self.s.active)
        self.assertTrue(self.w.fileModel.isAgentLocked(self.w.fileModel.index(2)))
        nxt=self.submit(current,'annotated',boxes=[self.box])
        self.assertEqual('3.png',nxt['image'])
        self.assertEqual('0.png',Path(self.w.filePath).name)

    def test_late_off_screen_move_recovers_without_reopening_window(self):
        self.w.show()
        current = self.start(images=['2.png', '3.png'])
        monitor = self.s.monitor
        self.preview(current, 1, self.box)
        QTest.qWait(180)  # Let the initial show/restore checks finish first.
        monitor.move(3606, 907)
        self.assertFalse(any(area.intersects(monitor.frameGeometry())
                             for area in screen_work_areas()))
        deadline = time.monotonic() + 1.5
        while not any(area.contains(monitor.frameGeometry()) for area in screen_work_areas()):
            self.assertLess(time.monotonic(), deadline, monitor.frameGeometry())
            QTest.qWait(30)
        self.assertEqual(current['task_id'], self.s.active)
        self.assertEqual(1, len(monitor.preview.boxes))
        monitor.collapseAnimated()
        self.assertFalse(monitor.isVisible())
        self.assertFalse(monitor._placement_timer.isActive())
        self.assertFalse(monitor._placement_watch.isActive())
        self.assertEqual(current['task_id'], self.s.active)

    def test_squashed_visible_monitor_recovers_without_resetting_the_task(self):
        self.w.show()
        current = self.start(images=['2.png', '3.png'])
        monitor = self.s.monitor
        self.preview(current, 1, self.box)
        monitor.move(40, 30)
        monitor.resize(640, 380)
        QTest.qWait(180)
        normal_size = monitor.frameGeometry().size()
        monitor.resize(1934, 283)
        self.assertNotEqual(normal_size, monitor.frameGeometry().size())
        deadline = time.monotonic() + 1.5
        while monitor.frameGeometry().size() != normal_size:
            self.assertLess(time.monotonic(), deadline, monitor.frameGeometry())
            QTest.qWait(30)
        self.assertEqual(current['task_id'], self.s.active)
        self.assertEqual(1, len(monitor.preview.boxes))
        self.assertEqual('3.png', self.submit(current, 'annotated', boxes=[self.box])['image'])

    def test_batch_skip_existing_mark_review_empty_and_retry(self):
        old=self.labels/'0.xml'
        old.write_bytes(b'<keep/>')
        first=self.start(all_remaining=True)
        self.assertEqual('1.png',first['image'])
        nxt=self.submit(first,'annotated',boxes=[self.box])
        path=self.labels/'1.txt'
        original=path.read_bytes()
        self.assertEqual(9,len(original.split()))
        self.assertEqual(b'1',original.split()[0])
        self.assertEqual(nxt,self.submit(first,'annotated',boxes=[self.box]))
        last=self.submit(nxt,'review',reason='occlusion')
        done=self.submit(last,'empty')
        self.assertTrue(done['complete'])
        self.assertEqual(done,self.submit(last,'empty'))
        self.assertEqual(1,done['skipped'])
        self.assertEqual('2.png',done['review'][0]['image'])
        self.assertTrue(self.w.fileModel.isFlagged(self.w.fileModel.index(2)))
        self.assertFalse((self.labels/'2.txt').exists())
        self.assertEqual(b'',(self.labels/'3.txt').read_bytes())
        self.assertEqual(b'<keep/>',old.read_bytes())
        self.assertEqual(original,path.read_bytes())

    def test_timing_counts_submitted_boxes_across_stop_and_resume(self):
        now = [100.0]
        self.s.task_clock = AgentTaskClock(now=lambda: now[0])
        (self.labels/'0.txt').write_bytes(b'')
        self.w.show()
        first = self.start(images=['0.png', '2.png', '3.png', '1.png'])
        self.assertEqual('2.png', first['image'])
        self.assertIsNone(self.s.task_clock.average)
        self.assertIn('—', self.s.monitor.timing.text())

        self.s.monitor.collapseAnimated()
        self.assertTrue(self.s.timing_timer.isActive())
        now[0] += 12.6
        self.s.show_monitor()
        self.assertIn('00:00:12', self.s.monitor.timing.text())
        self.preview(first, 1, self.box)
        self.assertIsNone(self.s.task_clock.average)
        boxes = [self.box, dict(self.box, cx=25)]
        next_image = self.submit(first, 'annotated', boxes=boxes)
        self.assertEqual('3.png', next_image['image'])
        self.assertIn(self.s.tr_ui('Average per box: {time}').format(time='00:00:06.3'),
                      self.s.monitor.timing.text())
        now[0] += 4.4
        self.assertEqual(next_image, self.submit(first, 'annotated', boxes=boxes))
        self.assertAlmostEqual(6.3, self.s.task_clock.average)

        self.s.stop()
        self.assertFalse(self.s.timing_timer.isActive())
        elapsed, submitted, count, offset = self.s.task_clock.snapshot()
        self.assertAlmostEqual(17.0, elapsed)
        self.assertAlmostEqual(12.6, submitted)
        self.assertEqual((2, 0.0), (count, offset))
        now[0] += 1000
        self.s.task_clock = AgentTaskClock(now=lambda: now[0])
        self.s.queue = AgentQueue(self.db, self.s.context())
        resumed = self.call('start_task', resume_task_id=first['task_id'])
        self.assertEqual('3.png', resumed['image'])
        self.assertEqual(17.0, self.s.task_clock.elapsed)
        now[0] += 3
        review = self.submit(resumed, 'empty')
        self.assertEqual('1.png', review['image'])
        self.assertEqual(10.0, self.s.task_clock.average)
        now[0] += 4
        result = self.submit(review, 'review', reason='uncertain')
        self.assertTrue(result['complete'])
        self.assertEqual(1, result['skipped'])
        self.assertFalse(self.s.timing_timer.isActive())
        self.assertEqual((24.0, 24.0, 2, 0.0), self.s.queue.load_timing(first['task_id']))
        now[0] += 10
        self.s.refresh_timing()
        self.assertIn('00:00:24', self.s.monitor.timing.text())
        self.assertIn('00:00:12.0', self.s.monitor.timing.text())

        self.start(images=['1.png'])
        self.assertEqual(AgentTaskClock.EMPTY_TIMING, self.s.task_clock.snapshot())
        self.assertIn('—', self.s.monitor.timing.text())

    def test_legacy_time_is_kept_without_treating_completed_images_as_boxes(self):
        now = [100.0]
        self.s.task_clock = AgentTaskClock(now=lambda: now[0])
        entries = self.s.entries([str(self.images / name) for name in ('0.png', '1.png')])
        job = self.s.queue.create(entries, 'Continue using the existing rules.', ['pipe_row'])
        with self.s.queue.db:
            self.s.queue.db.execute('INSERT INTO task_timing VALUES(?,?,?,?)',
                                    (job, 45.0, 40.0, 3))
        first = self.call('start_task', resume_task_id=job)
        self.assertEqual(45.0, self.s.task_clock.elapsed)
        self.assertIsNone(self.s.task_clock.average)
        now[0] += 8
        self.submit(first, 'annotated', boxes=[self.box, dict(self.box, cx=25)])
        self.assertEqual(4.0, self.s.task_clock.average)
        self.s.stop()

        now[0] += 300
        self.s.task_clock = AgentTaskClock(now=lambda: now[0])
        self.s.queue = AgentQueue(self.db, self.s.context())
        second = self.call('start_task', resume_task_id=job)
        self.assertEqual('1.png', second['image'])
        self.assertEqual(53.0, self.s.task_clock.elapsed)
        now[0] += 7
        boxes = [dict(self.box, cx=x) for x in (20, 50, 80)]
        result = self.submit(second, 'annotated', boxes=boxes)
        self.assertTrue(result['complete'])
        self.assertEqual(3.0, self.s.task_clock.average)
        self.assertEqual((60.0, 15.0, 5, 45.0), self.s.queue.load_timing(job))

    def test_stop_resume_stale_rejections_and_existing_file_race(self):
        a=self.start(count=2)
        for box in (dict(self.box,class_id=0),dict(self.box,cx=-1),dict(self.box,w=0)):
            with self.assertRaises(ValueError):
                self.submit(a,'annotated',boxes=[box])
        self.s.stop()
        with self.assertRaises(ValueError):
            self.submit(a,'empty')
        self.s.queue=AgentQueue(self.db,self.s.context())
        self.assertEqual(a['task_id'],self.call('task_status')['task_id'])
        new_a=self.call('start_task',resume_task_id=a['task_id'])
        with self.assertRaises(ValueError):
            self.submit(a,'empty')
        path=self.labels/'0.txt'
        path.write_bytes(b'')
        with self.assertRaises(ValueError):
            self.submit(new_a,'empty')
        b=self.call('start_task',resume_task_id=a['task_id'])
        self.assertEqual('1.png',b['image'])
        original_stamp=b['image_revision']
        img=self.images/'1.png'
        os.utime(img,ns=(img.stat().st_atime_ns,img.stat().st_mtime_ns+2_000_000_000))
        with self.assertRaises(ValueError):
            self.submit(b,'empty')
        b2=self.call('start_task',resume_task_id=a['task_id'])
        self.assertNotEqual(original_stamp,b2['image_revision'])
        with self.assertRaises(ValueError):
            self.submit(b,'empty')
        self.assertTrue(self.submit(b2,'empty')['complete'])

    def test_xml_roundtrip_and_durable_write_recovery(self):
        self.s.stop()
        self.w.annotationFormat='xml'
        self.s.queue=AgentQueue(self.db,self.s.context())
        a=self.start(count=1)
        q=self.s.queue
        with patch.object(q,'finish',side_effect=OSError('simulated crash after atomic install')):
            with self.assertRaises(OSError):
                self.submit(a,'annotated',boxes=[self.box])
        path=self.labels/'0.xml'
        before=digest(path)
        self.s.stop()
        self.s.queue=AgentQueue(self.db,self.s.context())
        done=self.call('start_task',resume_task_id=a['task_id'])
        self.assertEqual(1,done['annotated'])
        self.assertEqual(before,digest(path))
        shape=PascalVocReader(str(path)).getShapes()[0]
        self.assertEqual('pipe_row',shape[0])
        self.assertAlmostEqual(0.5236,shape[6],places=4)

    def test_yolo_uses_original_pixel_dimensions_not_preview_and_stays_in_range(self):
        im=QImage(2048,1024,QImage.Format_RGB32)
        im.fill(Qt.white)
        self.assertTrue(im.save(str(self.images/'0.png')))
        self.s.stop()
        self.w.annotationFormat='yolo'
        self.s.queue=AgentQueue(self.db,self.s.context())
        a=self.start(count=1)
        self.assertEqual((2048,1024,1600,800),
                         tuple(a[k] for k in ('width','height','preview_width','preview_height')))
        with self.assertRaises(ValueError):
            self.submit(a,'annotated',boxes=[self.box])  # no rotated box in ordinary YOLO
        box=dict(class_id=1,cx=1024,cy=512,w=512,h=256)
        self.submit(a,'annotated',boxes=[box])
        self.assertEqual(['1','0.5','0.5','0.25','0.25'],
                         (self.labels/'0.txt').read_text().split())
        self.assertFalse((self.labels/'1.txt').exists())

    def test_output_root_and_project_class_table_locked(self):
        with patch.object(self.w,'annotationBasePathForImage',return_value=str(self.images/'unsafe')):
            with self.assertRaisesRegex(ValueError,'outside'):
                self.start(count=1)
        a=self.start(count=1)
        self.w.predefinedClasses=('pipe_row','apple')
        with self.assertRaisesRegex(ValueError,'changed'):
            self.submit(a,'empty')
        self.assertFalse(list(self.labels.iterdir()))

    def test_stdio_client_to_live_gui(self):
        self.s.stop()
        self.addCleanup(self.s.stop)
        # Keep both data and pipe separate from real user sessions.
        with patch.dict(os.environ,{'LOCALAPPDATA':os.path.dirname(self.db),
                                    'USERPROFILE':os.path.dirname(self.db)}):
            self.s.enable(self.s.context())
            exe=os.environ.get('LABELIMG2_TEST_MCP_EXE')
            cmd=[exe] if exe else [sys.executable,str(Path(labelImg.__file__).parent/'labelimg_mcp.py')]
            proc=subprocess.Popen(cmd,
                                  stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.PIPE)
            errors=[]
            def client():
                counter=0
                def rpc(method,params):
                    nonlocal counter
                    counter+=1
                    request=dict(jsonrpc='2.0',id=counter,method=method,params=params)
                    proc.stdin.write((json.dumps(request)+'\n').encode())
                    proc.stdin.flush()
                    response=json.loads(proc.stdout.readline())
                    self.assertEqual(counter,response['id'])
                    result=response['result']
                    self.assertNotIn('isError',result,result)
                    return result
                def tool(name,**args):
                    return rpc('tools/call',{'name':name,'arguments':args})['content']
                try:
                    rpc('initialize',{'protocolVersion':'2025-11-25'})
                    proc.stdin.write(b'{"jsonrpc":"2.0","method":"notifications/initialized"}\n')
                    self.assertEqual({'start_task','task_status','submit_and_next','preview_box',
                                      'list_images','inspect_image','request_rework','start_rework',
                                      'edit_labels_and_next','patch_labels_and_next',
                                      'list_tasks','claim_task','current_task_image'},
                                     {t['name'] for t in rpc('tools/list',{})['tools']})
                    page=json.loads(tool('list_images',limit=2,unlabeled_only=True)[0]['text'])
                    names=[item['image'] for item in page['images']]
                    self.assertEqual('image',tool('inspect_image',image=names[0])[1]['type'])
                    blocks=tool('start_task',images=names,instructions='QA')
                    for idx in range(2):
                        self.assertEqual('image',blocks[1]['type'])
                        meta=json.loads(blocks[0]['text'])
                        self.assertEqual('%d.png'%idx,meta['image'])
                        ids={k:meta[k] for k in ('task_id','image_revision','image_token')}
                        ack=json.loads(tool('preview_box',**ids,box_id=1,box=self.box)[0]['text'])
                        self.assertEqual(1,ack['preview_count'])
                        self.assertFalse(ack['saved'])
                        blocks=tool('submit_and_next',**ids,outcome='annotated',boxes=[self.box])
                    self.assertTrue(json.loads(blocks[0]['text'])['complete'])
                    self.assertEqual(2,json.loads(tool('task_status')[0]['text'])['annotated'])
                    rework=tool('request_rework',task_id=ids['task_id'],images=names,
                                instructions='Add a missed box, then correct a class on the next image')
                    meta=json.loads(rework[0]['text'])
                    self.assertEqual(1,len(meta['previous_annotations']))
                    ids={k:meta[k] for k in ('task_id','image_revision','image_token')}
                    edited=tool('edit_labels_and_next',**ids,mode='append',boxes=[dict(self.box,cx=70)])
                    next_image=json.loads(edited[0]['text'])
                    self.assertEqual(names[1],next_image['image'])
                    next_ids={k:next_image[k] for k in ('task_id','image_revision','image_token')}
                    box_id=next_image['previous_annotations'][0]['box_id']
                    corrected=tool('patch_labels_and_next',**next_ids,operations=[
                        dict(op='update',box_id=box_id,class_id=0)])
                    done=json.loads(corrected[0]['text'])
                    self.assertTrue(done['complete'])
                    self.assertEqual(dict(modified=1,added=1,deleted=0,unclassified_images=0),
                                     done['rework_stats'])
                    self.assertEqual(2,len((self.labels/'0.txt').read_bytes().splitlines()))
                    self.assertTrue((self.labels/'1.txt').read_bytes().startswith(b'0 '))
                except Exception as exc:
                    errors.append(exc)
                finally:
                    proc.stdin.close()
            worker=threading.Thread(target=client,daemon=True)
            worker.start()
            deadline=time.monotonic()+15
            while worker.is_alive() and time.monotonic()<deadline:
                self.app.processEvents()
                time.sleep(.005)
            if worker.is_alive():
                proc.kill()
                worker.join(4)
                self.fail('MCP roundtrip timed out')
            self.assertEqual(0,proc.wait(timeout=8))
            proc.stdout.close()
            proc.stderr.close()
            if errors:
                raise errors[0]
            self.assertEqual(2,len(list(self.labels.glob('*.txt'))))
