import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from libs.agent_image_timing import AgentImageClock


class AgentImageTimingTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / 'tasks.sqlite3'
        self.reconnect()
        self.addCleanup(lambda: self.queue.db.close())
        self.queue.db.executescript("""
            CREATE TABLE task_timing(job TEXT PRIMARY KEY, elapsed REAL NOT NULL,
              submitted_elapsed REAL NOT NULL, submitted_images INTEGER NOT NULL);
            CREATE TABLE task_box_timing(job TEXT PRIMARY KEY, elapsed REAL NOT NULL,
              submitted_elapsed REAL NOT NULL, submitted_boxes INTEGER NOT NULL,
              box_timing_offset REAL NOT NULL);
        """)
        self.time = 100.0

    def reconnect(self):
        if getattr(self, 'queue', None):
            self.queue.db.close()
        db = sqlite3.connect(self.path)
        db.row_factory = sqlite3.Row
        self.queue = SimpleNamespace(db=db)

    def clock(self, job='job'):
        return AgentImageClock(self.queue, job, now=lambda: self.time)

    def test_reissued_image_and_duplicate_submission_do_not_restart_or_recount(self):
        clock = self.clock()
        self.assertIsNone(clock.average)
        clock.issue('first')
        self.time += 12
        self.assertIsNone(clock.average)
        clock.issue('first')
        self.time += 8
        self.assertTrue(clock.record_submission('first'))
        self.assertEqual((1, 20, 20), (clock.submitted_images, clock.submitted_elapsed, clock.average))
        self.time += 100
        self.assertFalse(clock.issue('first'))
        self.assertFalse(clock.record_submission('first'))
        self.reconnect()
        clock = self.clock()
        self.assertFalse(clock.issue('first'))
        self.assertFalse(clock.record_submission('first'))
        self.assertEqual(20, clock.average)

    def test_pause_and_reopen_preserve_active_progress_but_not_the_gap(self):
        clock = self.clock()
        clock.issue('frame')
        self.time += 5
        clock.pause()
        self.time += 1000
        self.reconnect()
        clock = self.clock()
        self.assertIsNone(clock.average)
        clock.issue('frame')
        self.time += 3
        clock.pause()
        self.time += 2000
        clock.issue('frame')
        self.time += 4
        self.assertTrue(clock.record_submission('frame'))
        self.assertEqual(12, clock.average)
        self.assertEqual(1, clock.submitted_images)
        self.assertIsNone(self.queue.db.execute('SELECT token FROM task_image_timing').fetchone())

    def test_skipped_or_unissued_frames_never_contribute(self):
        clock = self.clock()
        clock.issue('skipped')
        self.time += 3
        clock.pause()
        self.time += 500
        clock.issue('accepted')
        self.time += 11
        self.assertFalse(clock.record_submission('skipped'))
        self.assertFalse(clock.record_submission('handled-by-human'))
        self.assertTrue(clock.record_submission('accepted'))
        self.assertEqual(11, clock.average)
        self.assertEqual(1, clock.submitted_images)
        # Time waiting for a new image or for a manual editor isn't counted.
        self.time += 500
        clock.pause()
        clock.issue('following')
        self.time += 9
        self.assertTrue(clock.record_submission('following'))
        self.assertEqual((2, 20, 10), (clock.submitted_images, clock.submitted_elapsed, clock.average))

    def test_keeps_recorded_legacy_image_samples_not_estimated_box_times(self):
        with self.queue.db:
            self.queue.db.execute('INSERT INTO task_timing VALUES(?, ?, ?, ?)', ('old', 80.0, 60.0, 3))
            self.queue.db.execute('INSERT INTO task_box_timing VALUES(?, ?, ?, ?, ?)', ('old', 100.0, 20.0, 2, 80.0))
        clock = self.clock('old')
        self.assertEqual((3, 60, 20), (clock.submitted_images, clock.submitted_elapsed, clock.average))
        clock.issue('new')
        self.time += 12
        clock.record_submission('new')
        self.reconnect()
        clock = self.clock('old')
        self.assertEqual((4, 72, 18), (clock.submitted_images, clock.submitted_elapsed, clock.average))
        self.assertIsNone(self.clock('unrelated').average)
        self.assertEqual((100, 20, 2, 80), tuple(self.queue.db.execute(
            'SELECT elapsed, submitted_elapsed, submitted_boxes, box_timing_offset FROM task_box_timing').fetchone()))

    def test_failed_timing_checkpoint_is_retryable_and_never_propagates(self):
        clock = self.clock()
        self.queue.db.executescript("""
            CREATE TRIGGER reject_timing_insert BEFORE INSERT ON task_image_timing_receipt
            BEGIN SELECT RAISE(ABORT, 'temporary timing failure'); END;
        """)
        clock.issue('frame')
        self.time += 7
        with self.assertLogs('libs.agent_image_timing', 'WARNING'):
            self.assertTrue(clock.record_submission('frame'))
        self.assertEqual((1, 7), (clock.submitted_images, clock.average))
        self.assertFalse(clock.record_submission('frame'))
        self.queue.db.execute('DROP TRIGGER reject_timing_insert')
        clock.pause()
        self.reconnect()
        self.assertEqual(7, self.clock().average)

    def test_lazy_schema_failure_still_measures_in_memory(self):
        db = self.queue.db
        denied = True

        def deny_schema(action, one, *_):
            if denied and action == sqlite3.SQLITE_CREATE_TABLE and one == 'task_image_timing':
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        db.set_authorizer(deny_schema)
        with self.assertLogs('libs.agent_image_timing', 'WARNING'):
            clock = self.clock()
        self.assertTrue(clock.issue('frame'))
        self.time += 6
        self.assertTrue(clock.record_submission('frame'))
        self.assertEqual(6, clock.average)
        denied = False
        clock.pause()
        self.reconnect()
        self.assertEqual(6, self.clock().average)
