import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from lxml import etree

from libs.agent_tasks import AgentQueue, stamp


class AgentBoxPatchTests(unittest.TestCase):
    BOX = dict(class_id=0, cx=45, cy=30, w=10, h=10)

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.images = self.root / 'images'
        self.labels = self.root / 'labels'
        for directory in (self.images, self.labels):
            directory.mkdir()
        self.image = self.images / 'one.png'
        self.image.write_bytes(b'one oriented image')
        self.base = self.labels / 'one'

    def prepare(self, old=None, fmt='yolo_obb', allowed=None):
        context = dict(images=str(self.images), labels=str(self.labels),
                       classes=['hat', 'person', 'vest'], format=fmt)
        self.queue = AgentQueue(str(self.root / 'state' / 'tasks.sqlite3'), context)
        self.addCleanup(self.queue.db.close)
        self.target = self.base.with_suffix('.xml' if fmt == 'xml' else '.txt')
        task_info = dict()
        if old is not None:
            self.target.write_bytes(old)
            task_info['guards'] = [self.queue.manual_rework_guard(str(self.image), str(self.base))]
        self.job = self.queue.create([(str(self.image), str(self.base))], 'Edit only specified boxes',
                                     context['classes'] if allowed is None else allowed, **task_info)
        row = self.queue.next(self.job)
        self.token = row['token']
        self.queue.issue(row, 100, 80, stamp(self.image))
        return self.queue.head(self.job)

    def patch(self, *operations):
        return self.queue.submit_patch(self.job, self.token, list(operations))

    def stats(self):
        return self.queue.rework_stats(self.job)

    def backup(self):
        return Path(self.queue.backup_root) / self.job / (self.target.name + '.bak')

    def test_yolo_class_geometry_preserved_and_mixed_operations_counted_once(self):
        old = (b'\xef\xbb\xbf# camera data\r\n  0\t0.1 0.1 0.2 0.1 0.2 0.2 0.1 0.2  \r\n'
               b'\r\n0 0.2 0.2 0.3 0.2 0.3 0.3 0.2 0.3\r\n'
               b'2 0.35 0.35 0.4 0.35 0.4 0.4 0.35 0.4\r\n')
        row = self.prepare(old)
        previous = self.queue.previous_annotations(row, 100, 80)['previous_annotations']
        self.assertEqual([1, 2, 3], [box['box_id'] for box in previous])
        operations = ({'op': 'update', 'box_id': 1, 'class_id': 1},
                      {'op': 'delete', 'box_id': 2}, {'op': 'add', 'box': self.BOX})
        self.assertEqual(self.patch(*operations), 3)
        new = self.target.read_bytes()
        self.assertTrue(new.startswith(b'\xef\xbb\xbf# camera data\r\n  1\t0.1 0.1 0.2 0.1 0.2 0.2 0.1 0.2  \r\n\r\n'))
        self.assertNotIn(b'0 0.2 0.2 0.3 0.2 0.3 0.3 0.2 0.3', new)
        self.assertIn(b'2 0.35 0.35 0.4 0.35 0.4 0.4 0.35 0.4\r\n', new)
        self.assertEqual(self.backup().read_bytes(), old)
        self.assertIsNone(self.patch(*operations))
        self.assertEqual(self.target.read_bytes(), new)
        self.assertEqual(self.stats(), dict(modified=1, added=1, deleted=1, unclassified_images=0))
        self.assertEqual(self.queue.rework_frame_stats(self.job, 0), dict(modified=1, added=1, deleted=1))

    def test_xml_full_update_preserves_associated_object_metadata(self):
        old = (b'<annotation verified="yes"><filename>one.png</filename>'
               b'<size><width>100</width><height>80</height><depth>3</depth></size>'
               b'<object extraattr="yes"><name>hat</name><difficult>1</difficult><extra>note</extra>'
               b'<bndbox custom="keep"><xmin>23</xmin><ymin>24</ymin><xmax>33</xmax>'
               b'<ymax>34</ymax></bndbox></object><object><name>vest</name><bndbox>'
               b'<xmin>10</xmin><ymin>14</ymin><xmax>15</xmax><ymax>18</ymax>'
               b'</bndbox></object></annotation>')
        self.prepare(old, fmt='xml')
        self.assertEqual(self.patch({'op': 'update', 'box_id': 1,
                                     'box': dict(self.BOX, class_id=1)}), 2)
        root = etree.fromstring(self.target.read_bytes())
        edited, unedited = root.findall('object')
        self.assertEqual(root.attrib['verified'], 'yes')
        self.assertEqual(edited.attrib['extraattr'], 'yes')
        self.assertEqual(edited.findtext('difficult'), '1')
        self.assertEqual(edited.findtext('extra'), 'note')
        self.assertEqual(edited.findtext('name'), 'person')
        self.assertEqual(edited.findtext('bndbox/xmin'), '40')
        self.assertEqual(edited.find('bndbox').attrib['custom'], 'keep')
        self.assertEqual(etree.tostring(unedited), etree.tostring(etree.fromstring(old).findall('object')[1]))
        self.assertEqual(self.backup().read_bytes(), old)
        self.assertEqual(self.stats(), dict(modified=1, added=0, deleted=0, unclassified_images=0))

    def test_reject_duplicate_unknown_out_of_scope_and_stale_targets(self):
        original = b'0 0.5 0.5 0.2 0.2\n1 0.5 0.5 0.2 0.2\n'
        self.prepare(original, fmt='yolo', allowed=['hat'])
        invalid = (
            (({'op': 'delete', 'box_id': 1}, {'op': 'delete', 'box_id': 1}), 'at most once'),
            (({'op': 'delete', 'box_id': 3},), 'outside the offered'),
            (({'op': 'delete', 'box_id': 2},), 'outside the task'),
            (({'op': 'update', 'box_id': 1, 'class_id': 1},), 'outside task class'),
            (({'op': 'delete', 'box_id': True},), 'must be an integer'),
        )
        for operations, error in invalid:
            with self.subTest(operations=operations), self.assertRaisesRegex(ValueError, error):
                self.patch(*operations)
            self.assertEqual(self.target.read_bytes(), original)
            self.assertFalse(self.backup().exists())
        self.target.write_bytes(original + b'# outside edit\n')
        with self.assertRaisesRegex(ValueError, 'changed'):
            self.patch()
        self.assertEqual(self.target.read_bytes(), original + b'# outside edit\n')

    def test_interleaved_rotated_and_horizontal_xml_boxes_keep_operation_order(self):
        old = (b'<annotation><filename>one.png</filename><size><width>100</width>'
               b'<height>80</height><depth>3</depth></size><object><name>hat</name>'
               b'<bndbox><xmin>23</xmin><ymin>24</ymin><xmax>33</xmax><ymax>34</ymax>'
               b'</bndbox></object></annotation>')
        self.prepare(old, fmt='xml')
        self.assertEqual(self.patch({'op': 'update', 'box_id': 1,
                                     'box': dict(self.BOX, class_id=1, angle_deg=15)},
                                    {'op': 'add', 'box': dict(self.BOX, class_id=2)}), 2)
        updated, added = etree.fromstring(self.target.read_bytes()).findall('object')
        self.assertEqual('person', updated.findtext('name'))
        self.assertIsNotNone(updated.find('robndbox'))
        self.assertEqual('vest', added.findtext('name'))
        self.assertIsNotNone(added.find('bndbox'))
        self.assertEqual(self.stats(), dict(modified=1, added=1, deleted=0, unclassified_images=0))

    def test_no_op_keeps_bytes_and_mtime(self):
        old = b'0.0 0.45000 0.375 0.10 0.125\r\n'
        self.prepare(old, fmt='yolo')
        old_mtime = self.target.stat().st_mtime_ns
        self.assertEqual(self.patch({'op': 'update', 'box_id': 1, 'box': self.BOX}), 1)
        self.assertEqual((self.target.read_bytes(), self.target.stat().st_mtime_ns), (old, old_mtime))
        self.assertFalse(self.backup().exists())
        self.assertEqual(self.stats(), dict(modified=0, added=0, deleted=0, unclassified_images=0))

    def test_writing_recovery_counts_successful_write_once(self):
        self.prepare(b'0 0.5 0.5 0.2 0.2\n', fmt='yolo')
        operation = {'op': 'update', 'box_id': 1, 'class_id': 1}
        with patch.object(self.queue, 'finish', side_effect=RuntimeError('Crash after write')):
            with self.assertRaisesRegex(RuntimeError, 'Crash'):
                self.patch(operation)
        self.assertEqual(self.target.read_bytes(), b'1 0.5 0.5 0.2 0.2\n')
        self.assertEqual(self.queue.head(self.job)['state'], 'writing')
        self.assertIsNone(self.queue.rework_frame_stats(self.job, 0))
        self.assertEqual(self.stats()['modified'], 0)
        self.assertIsNone(self.queue.next(self.job))
        self.assertEqual(self.stats()['modified'], 1)
        self.assertIsNone(self.patch(operation))
        self.assertEqual(self.stats()['modified'], 1)

    def test_failed_write_resets_pending_operation_stats_and_old_append_counts(self):
        old = b'0 0.5 0.5 0.2 0.2\n'
        self.prepare(old, fmt='yolo')
        with patch('libs.agent_tasks.os.replace', side_effect=OSError('Crash before save')):
            with self.assertRaisesRegex(OSError, 'Crash'):
                self.patch({'op': 'delete', 'box_id': 1})
        self.assertEqual(self.target.read_bytes(), old)
        self.assertEqual(self.queue.next(self.job)['state'], 'pending')
        self.assertIsNone(self.queue.rework_frame_stats(self.job, 0))
        self.assertEqual(self.queue.submit_edit(self.job, self.token, 'append', [self.BOX]), 2)
        self.assertEqual(self.stats(), dict(modified=0, added=1, deleted=0, unclassified_images=0))

    def test_legacy_replace_left_unclassified_instead_of_guessed(self):
        self.prepare(b'0 0.5 0.5 0.2 0.2\n', fmt='yolo')
        self.assertEqual(self.queue.submit_edit(self.job, self.token, 'replace_classes',
                                                [dict(self.BOX, class_id=1)], [0]), 1)
        self.assertEqual(self.stats(), dict(modified=0, added=0, deleted=0, unclassified_images=1))

    def test_missing_rework_guard_cannot_be_used_as_new_annotation(self):
        self.prepare()
        with self.assertRaisesRegex(ValueError, 'authorized rework'):
            self.patch({'op': 'add', 'box': self.BOX})
        self.assertFalse(os.path.exists(self.target))


if __name__ == '__main__':
    unittest.main()
