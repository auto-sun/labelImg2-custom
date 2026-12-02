import os
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from libs.agent_task_registry import TaskRegistry
from libs.agent_tasks import AgentQueue


class TaskRegistryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.images = root / 'images'
        self.images.mkdir()
        self.labels = root / 'labels'
        self.labels.mkdir()
        self.db_path = str(root / 'jobs.sqlite')
        self.context = {
            'images': str(self.images),
            'labels': str(self.labels),
            'classes': ['object'],
            'format': 'yolo_obb',
        }
        self.queue = AgentQueue(self.db_path, self.context)
        self.addCleanup(self.queue.db.close)
        self.registry = TaskRegistry(self.queue)

    def pair(self, name, base=None):
        return str(self.images / (name + '.png')), str(self.labels / (base or name))

    def create(self, name, entries, registry=None, *, guards=None, transfers=None):
        registry = registry or self.registry
        return registry.create(name, 'rework' if guards else 'annotation', entries, 'Annotate objects',
                               ['object'], guards=guards, transfers=transfers)

    def test_two_jobs_can_be_claimed_independently_and_claim_retry_is_idempotent(self):
        first_img = self.pair('one')
        second_img = self.pair('two')
        Path(first_img[0]).write_bytes(b'fake image only used for stamp')
        Path(first_img[1] + '.txt').write_bytes(b'')
        guard = self.queue.manual_rework_guard(*first_img)
        first = self.create('First', [first_img], guards=[guard])
        second = self.create('Second', [second_img])
        a = self.registry.claim(first, 'bridge-a', 'Agent A')
        self.assertEqual(a, self.registry.claim(first, 'bridge-a', 'New display name ignored'))
        with self.assertRaisesRegex(ValueError, 'waiting to be claimed'):
            self.registry.claim(first, 'bridge-b', 'Agent B')
        with self.assertRaisesRegex(ValueError, 'already owns'):
            self.registry.claim(second, 'bridge-a', 'Agent A')
        b = self.registry.claim(second, 'bridge-b', 'Agent B')
        self.assertEqual((a['kind'], b['kind']), ('rework', 'annotation'))
        self.assertEqual((a['state'], b['state']), ('running', 'running'))
        self.assertEqual({first: dict([first_img]), second: dict([second_img])}, self.registry.reserved())
        self.assertEqual(first, self.registry.owned('bridge-a')['task_id'])
        self.assertEqual(second, self.registry.require_claim(second, 'bridge-b')['task_id'])
        with self.assertRaisesRegex(ValueError, 'does not own'):
            self.registry.require_claim(second, 'bridge-a')
        self.registry.stop(first)
        self.assertEqual([second], list(self.registry.reserved()))
        self.assertEqual('running', self.registry.get(second)['state'])
        self.assertEqual(b'', Path(first_img[1] + '.txt').read_bytes())

    def test_same_image_or_label_base_cannot_be_reserved_twice_and_job_inserts_roll_back(self):
        first_pair = self.pair('one', 'output')
        first = self.create('First', [first_pair])
        same_image = (os.path.join(str(self.images), 'nested', '..', 'one.png'), str(self.labels / 'other'))
        for pair in (same_image, self.pair('two', 'output')):
            with self.assertRaisesRegex(ValueError, 'already reserved'):
                self.create('Conflict', [pair])
        self.assertEqual(1, self.queue.db.execute('SELECT COUNT(*) FROM job').fetchone()[0])
        self.assertEqual(1, self.queue.db.execute('SELECT COUNT(*) FROM frame').fetchone()[0])
        self.assertEqual(1, len(self.registry.list()))
        self.assertEqual({first: dict([first_pair])}, self.registry.reserved())
        self.assertEqual([], list(self.labels.iterdir()))

    def test_stopped_job_must_reacquire_resources_and_never_steals_alias(self):
        pair = self.pair('one', 'output')
        first = self.create('First', [pair])
        self.registry.stop(first)
        second = self.create('Second', [self.pair('two', 'output')])
        with self.assertRaisesRegex(ValueError, 'already reserved'):
            self.registry.reopen(first)
        self.assertEqual('stopped', self.registry.get(first)['state'])
        self.registry.stop(second)
        self.assertEqual('queued', self.registry.reopen(first)['state'])

    def test_delete_running_rework_releases_lease_and_keeps_all_files(self):
        pair, other_pair = self.pair('one'), self.pair('other')
        image = Path(pair[0])
        label = Path(pair[1] + '.txt')
        image.write_bytes(b'image fixture')
        label.write_bytes(b'original label fixture')
        guard = self.queue.manual_rework_guard(*pair)
        job = self.create('Delete this rework', [pair], guards=[guard])
        other = self.create('Other task', [other_pair])
        self.registry.claim(job, 'delete-worker')
        self.registry.claim(other, 'other-worker')
        self.queue.backup_label(self.queue.head(job), str(label), guard[0])
        backup = next(Path(self.queue.backup_root).rglob('*.bak'))
        # Keep a separate rework that references this job as provenance only.
        separate = self.queue.create([pair], 'Revise existing annotations', ['object'],
                                     source_job=job, guards=[guard])
        self.queue.save_timing(job, (10.0, 5.0, 3, 0.0))
        with self.queue.db:
            self.queue.db.execute('INSERT INTO task_timing VALUES(?,?,?,?)', (job, 10.0, 5.0, 1))
        before = {path: (path.read_bytes(), path.stat().st_mtime_ns)
                  for path in (image, label, backup)}

        self.assertEqual([job], self.registry.delete_tasks([job]))

        self.assertIsNone(self.registry.get(job))
        self.assertIsNone(self.registry.owned('delete-worker'))
        self.assertEqual({other: dict([other_pair])}, self.registry.reserved(all_contexts=True))
        self.assertEqual('running', self.registry.get(other)['state'])
        self.assertEqual(job, self.queue.summary(separate)['source_task_id'])
        self.assertEqual(guard, tuple(self.queue.rework_guard(self.queue.head(separate))))
        for table in ('managed_agent_resource', 'rework_frame', 'rework_job', 'task_timing',
                      'task_box_timing', 'frame', 'managed_agent_task', 'job'):
            key = 'id' if table == 'job' else 'job'
            self.assertIsNone(self.queue.db.execute(
                f'SELECT 1 FROM {table} WHERE {key}=?', (job,)).fetchone(), table)
        for path, state in before.items():
            self.assertEqual(state, (path.read_bytes(), path.stat().st_mtime_ns))
        self.assertTrue(self.create('Reserve the released image', [pair]))

    def test_batch_delete_rolls_back_for_foreign_writing_or_nonstopped_rows(self):
        stopped = self.create('Stopped task', [self.pair('stopped')])
        active = self.create('Other active task', [self.pair('active')])
        self.registry.stop(stopped)
        self.registry.claim(active, 'active-worker')
        other_context = dict(self.context, format='xml')
        other_queue = AgentQueue(self.db_path, other_context)
        self.addCleanup(other_queue.db.close)
        other_registry = TaskRegistry(other_queue)
        foreign = self.create('Different project settings', [self.pair('foreign')], other_registry)
        other_registry.stop(foreign)

        with self.assertRaisesRegex(ValueError, 'not found in this project'):
            self.registry.delete_tasks([stopped, foreign])
        with self.assertRaisesRegex(ValueError, 'Only stopped tasks'):
            TaskRegistry.delete_saved_stopped(self.context, self.db_path, [stopped, active])
        with self.queue.db:
            self.queue.db.execute("UPDATE frame SET state='writing' WHERE job=?", (active,))
        with self.assertRaisesRegex(ValueError, 'unfinished label write'):
            self.registry.delete_tasks([stopped, active])
        self.assertEqual('stopped', self.registry.get(stopped)['state'])
        self.assertEqual('running', self.registry.get(active)['state'])
        self.assertEqual('stopped', other_registry.get(foreign)['state'])

        self.assertEqual([stopped], TaskRegistry.delete_saved_stopped(self.context, self.db_path, [stopped]))
        self.assertIsNone(self.registry.get(stopped))
        self.assertEqual('running', self.registry.get(active)['state'])
        self.assertEqual('stopped', other_registry.get(foreign)['state'])

    def test_delete_missing_database_or_legacy_job_does_not_create_task_tables(self):
        missing = Path(self.db_path).parent / 'missing.sqlite'
        with self.assertRaisesRegex(ValueError, 'not found in this project'):
            TaskRegistry.delete_saved_stopped(self.context, missing, ['missing'])
        self.assertFalse(missing.exists())

        legacy_path = Path(self.db_path).parent / '历史 # db.sqlite'
        queue = AgentQueue(str(legacy_path), self.context)
        self.addCleanup(queue.db.close)
        job = queue.create([self.pair('legacy')], 'Legacy task', ['object'])
        with self.assertRaisesRegex(ValueError, 'not found in this project'):
            TaskRegistry.delete_saved_stopped(self.context, legacy_path, [job])
        self.assertEqual(job, queue.latest())
        self.assertIsNone(queue.db.execute(
            "SELECT 1 FROM sqlite_master WHERE name='managed_agent_task'").fetchone())

    def test_append_preserves_lease_and_order_and_rolls_back_resource_conflicts(self):
        original = self.pair('original')
        free = self.pair('free')
        alias = self.pair('alias', 'occupied')
        job = self.create('Extensible', [original])
        other = self.create('Other task', [self.pair('other', 'occupied')])
        self.registry.claim(job, 'bridge-a')
        head = dict(self.queue.head(job))
        for entries in ([free, alias], [free, original], [free, free]):
            with self.assertRaises(ValueError):
                self.registry.append(job, entries)
            self.assertEqual([original], [(r['image'], r['base']) for r in self.queue.frames(job)])
            self.assertEqual({job: dict([original]), other: dict([self.pair('other', 'occupied')])},
                             self.registry.reserved())
        self.assertEqual(2, self.registry.append(job, [free, self.pair('last')]))
        self.assertEqual(head, dict(self.queue.head(job)))
        self.assertEqual('bridge-a', self.registry.get(job)['owner'])
        self.assertEqual(['original.png', 'free.png', 'last.png'],
                         [os.path.basename(r['image']) for r in self.queue.frames(job)])
        self.registry.pause(job)
        self.assertEqual(1, self.registry.append(job, [self.pair('paused append')]))
        self.registry.stop(job)
        with self.assertRaisesRegex(ValueError, 'queued, running, or paused'):
            self.registry.append(job, [self.pair('stopped append')])
        self.assertEqual({other: dict([self.pair('other', 'occupied')])}, self.registry.reserved())

    def test_rework_append_requires_and_stores_each_label_guard(self):
        def labeled(name):
            pair = self.pair(name)
            Path(pair[0]).write_bytes(b'image')
            Path(pair[1]+'.txt').write_bytes(b'')
            return pair

        original, extra = map(labeled, ('one', 'two'))
        job = self.create('Rework', [original], guards=[self.queue.manual_rework_guard(*original)])
        with self.assertRaisesRegex(ValueError, 'protected existing label'):
            self.registry.append(job, [extra])
        self.assertEqual(1, self.queue.summary(job)['total'])
        guard = self.queue.manual_rework_guard(*extra)
        self.assertEqual(1, self.registry.append(job, [extra], guards=[guard]))
        frame = next(self.queue.frames(job, 1, 2))
        self.assertEqual(guard, tuple(self.queue.rework_guard(frame)))

    def test_pause_on_disconnect_persists_and_requires_user_reopen(self):
        pair = self.pair('one')
        other = self.pair('two')
        job = self.create('First', [pair, other])
        self.registry.claim(job, 'bridge-a', 'Agent A')
        self.queue.finish(self.queue.head(job), 'review', 'manual review')
        self.assertEqual({job: dict([other])}, self.registry.reserved())
        queue2 = AgentQueue(self.db_path, self.context)
        self.addCleanup(queue2.db.close)
        resumed = TaskRegistry(queue2)
        self.assertEqual(1, resumed.pause_all())
        self.assertEqual('paused', resumed.get(job)['state'])
        self.assertEqual({job: dict([other])}, resumed.reserved())
        with self.assertRaisesRegex(ValueError, 'waiting to be claimed'):
            resumed.claim(job, 'bridge-b', 'Agent B')
        with self.assertRaisesRegex(ValueError, 'already reserved'):
            self.create('Other', [other], resumed)
        resumed.reopen(job)
        resumed.claim(job, 'bridge-b', 'Agent B')
        self.assertEqual('paused', resumed.pause(job)['state'])
        resumed.reopen(job)
        resumed.claim(job, 'bridge-b', 'Agent B')
        with self.assertRaisesRegex(ValueError, 'unprocessed'):
            resumed.complete(job)
        queue2.finish(queue2.head(job), 'review')
        finished = resumed.complete(job)
        self.assertEqual(('complete', None, 'Agent B'),
                         (finished['state'], finished['owner'], finished['worker']))
        self.assertEqual({}, resumed.reserved())

    def test_same_destination_conflicts_across_project_contexts_but_lists_do_not_leak(self):
        first = self.create('First', [self.pair('one', 'output')])
        queue2 = AgentQueue(self.db_path, dict(self.context, format='xml'))
        self.addCleanup(queue2.db.close)
        other = TaskRegistry(queue2)
        self.assertEqual([], other.list())
        self.assertIsNone(other.get(first))
        self.assertEqual({}, other.reserved())
        self.assertEqual({first: dict([self.pair('one', 'output')])}, other.reserved(all_contexts=True))
        with self.assertRaisesRegex(ValueError, 'already reserved'):
            self.create('Conflict', [self.pair('two', 'output')], other)

    def test_draft_snapshot_does_not_create_missing_db_or_migrate_legacy_db(self):
        root = Path(self.db_path).parent
        missing = root / 'missing' / 'tasks.sqlite3'
        self.assertEqual((0, []), TaskRegistry.draft_snapshot(self.context, path=missing))
        self.assertFalse(missing.parent.exists())
        legacy_path = root / '历史 # task.sqlite'
        legacy = AgentQueue(str(legacy_path), self.context)
        self.addCleanup(legacy.db.close)
        self.assertEqual((0, []), TaskRegistry.draft_snapshot(self.context, path=legacy_path))
        self.assertIsNone(legacy.db.execute(
            "SELECT 1 FROM sqlite_master WHERE name='managed_agent_task'").fetchone())

    def test_draft_snapshot_reads_existing_locks_without_changing_owner_or_state(self):
        existing = self.pair('existing')
        already_done = self.pair('done')
        job = self.create('Existing task', [existing, already_done])
        self.registry.claim(job, 'bridge-a')
        self.queue.finish(next(self.queue.frames(job, 1, 2)), 'review')
        with self.queue.db:
            self.queue.db.execute("UPDATE frame SET state='writing' WHERE job=? AND seq=0", (job,))
        stopped = self.create('Stopped task', [self.pair('stopped')])
        self.registry.stop(stopped)

        other_context = dict(self.context, format='xml')
        queue2 = AgentQueue(self.db_path, other_context)
        self.addCleanup(queue2.db.close)
        other_registry = TaskRegistry(queue2)
        other = self.pair('other')
        other_task = self.create('Task from other format', [other], other_registry)
        other_registry.claim(other_task, 'bridge-b')
        other_registry.pause(other_task)

        expected = [
            dict(task_id=job, name='Existing task', state='running', image=existing[0],
                 base=existing[1], same_context=True, frame_state='writing'),
            dict(task_id=other_task, name='Task from other format', state='paused', image=other[0],
                 base=other[1], same_context=False, frame_state='pending'),
        ]
        changes = self.queue.db.total_changes, queue2.db.total_changes
        before = Path(self.db_path).read_bytes()
        self.assertEqual((2, expected), TaskRegistry.draft_snapshot(self.context, db=self.queue.db))
        self.assertEqual((2, expected), TaskRegistry.draft_snapshot(self.context, path=self.db_path))
        self.assertEqual((1, [dict(row, same_context=not row['same_context']) for row in expected]),
                         TaskRegistry.draft_snapshot(other_context, path=self.db_path))
        self.assertEqual(changes, (self.queue.db.total_changes, queue2.db.total_changes))
        self.assertEqual(before, Path(self.db_path).read_bytes())
        self.assertEqual('bridge-a', self.registry.get(job)['owner'])

    def test_explicit_reassignment_can_create_seven_images_from_four_queued_and_three_free(self):
        selected = [self.pair(str(index)) for index in range(7)]
        old_job = self.create('Old', selected[:4])
        with self.assertRaisesRegex(ValueError, 'already reserved'):
            self.create('Attempt without confirmation', selected)
        new_job = self.create('New', selected, transfers=dict.fromkeys(
            (image for image, _ in selected[:4]), old_job))
        self.assertEqual({new_job: dict(selected)}, self.registry.reserved())
        self.assertEqual('stopped', self.registry.get(old_job)['state'])
        self.assertEqual([('skipped', 'Reassigned by user')] * 4,
                         [(f['state'], f['reason']) for f in self.queue.frames(old_job)])
        self.assertEqual(selected, [(f['image'], f['base']) for f in self.queue.frames(new_job)])
        with self.assertRaisesRegex(ValueError, 'no remaining'):
            self.registry.reopen(old_job)
        self.assertEqual([], list(self.labels.iterdir()))

    def test_partial_reassignment_preserves_unselected_frames_and_other_tasks(self):
        remaining, moved, unrelated = [self.pair(name) for name in ('keep', 'move', 'another')]
        old_job = self.create('Old', [moved, remaining])
        other = self.create('Another task', [unrelated])
        new_job = self.create('New', [moved], transfers={moved[0]: old_job})
        self.assertEqual('queued', self.registry.get(old_job)['state'])
        self.assertEqual('queued', self.registry.get(other)['state'])
        self.assertEqual({old_job: dict([remaining]), other: dict([unrelated]), new_job: dict([moved])},
                         self.registry.reserved())
        self.assertEqual('running', self.registry.claim(old_job, 'bridge-a')['state'])
        self.assertEqual(remaining[0], self.queue.head(old_job)['image'])

    def test_reassignment_rolls_back_if_any_conflict_remains(self):
        movable, occupied = [self.pair(name) for name in ('move', 'other')]
        old_job = self.create('Old', [movable])
        other = self.create('Unrelated', [occupied])
        with self.assertRaisesRegex(ValueError, 'already reserved'):
            self.create('New', [movable, occupied], transfers={movable[0]: old_job})
        self.assertEqual({old_job: dict([movable]), other: dict([occupied])}, self.registry.reserved())
        self.assertEqual('queued', self.registry.get(old_job)['state'])
        self.assertEqual('pending', self.queue.head(old_job)['state'])
        self.assertEqual(2, self.queue.db.execute('SELECT COUNT(*) FROM job').fetchone()[0])

    def test_reassignment_rejects_stale_source_wrong_destination_and_unselected_rows(self):
        pair = self.pair('move')
        old_job = self.create('Old', [pair])
        with self.assertRaisesRegex(ValueError, 'only selected'):
            self.create('New', [self.pair('new')], transfers={pair[0]: old_job})
        with self.assertRaisesRegex(ValueError, 'no longer available'):
            self.create('New', [self.pair('move', 'wrong destination')], transfers={pair[0]: old_job})
        self.assertEqual({old_job: dict([pair])}, self.registry.reserved())

        other_queue = AgentQueue(self.db_path, dict(self.context, format='xml'))
        self.addCleanup(other_queue.db.close)
        other_registry = TaskRegistry(other_queue)
        with self.assertRaisesRegex(ValueError, 'no longer available'):
            self.create('New', [pair], other_registry, transfers={pair[0]: old_job})
        self.assertEqual([], other_registry.list())

        def check():
            with self.assertRaisesRegex(ValueError, 'no longer available'):
                self.create('New', [pair], transfers={pair[0]: old_job})
            self.assertEqual({old_job: dict([pair])}, self.registry.reserved())
            self.assertEqual(1, self.queue.db.execute('SELECT COUNT(*) FROM frame').fetchone()[0])

        self.registry.claim(old_job, 'bridge-a')
        check()
        self.registry.pause(old_job)
        check()
        self.registry.reopen(old_job)
        with self.queue.db:
            self.queue.db.execute("UPDATE frame SET state='writing' WHERE job=?", (old_job,))
        check()

    def test_reassignment_keeps_rework_annotations_and_requires_new_guards(self):
        pair = self.pair('move')
        Path(pair[0]).write_bytes(b'image placeholder')
        label = Path(pair[1]+'.txt')
        label.write_bytes(b'original labels')
        guard = self.queue.manual_rework_guard(*pair)
        original = self.create('Old', [pair], guards=[guard])
        new = self.create('New', [pair], guards=[guard], transfers={pair[0]: original})
        self.assertEqual('stopped', self.registry.get(original)['state'])
        self.assertEqual(guard, tuple(self.queue.rework_guard(self.queue.head(new))))
        self.assertEqual(b'original labels', label.read_bytes())

    def test_simultaneous_connections_cannot_stage_or_claim_the_same_work(self):
        def race(operation):
            gate = threading.Barrier(2)

            def compete(i):
                queue = AgentQueue(self.db_path, self.context)
                try:
                    registry = TaskRegistry(queue)
                    gate.wait(timeout=5)
                    return operation(registry, i)
                except ValueError:
                    return None
                finally:
                    queue.db.close()

            with ThreadPoolExecutor(max_workers=2) as executor:
                return list(executor.map(compete, range(2)))

        created = race(lambda registry, i: self.create(str(i), [self.pair('one')], registry))
        [job] = [value for value in created if value]
        self.assertEqual(1, len(self.registry.list()))
        claims = race(lambda registry, i: registry.claim(job, f'bridge-{i}', str(i)))
        [winner] = [value for value in claims if value]
        self.assertEqual(winner, self.registry.get(job))


if __name__ == '__main__':
    unittest.main()
