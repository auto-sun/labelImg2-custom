"""Durable ownership and cross-task reservations for the local GUI's agent jobs."""

import json
import sqlite3
from contextlib import closing, contextmanager
from os.path import commonpath
from pathlib import Path
from uuid import uuid4

from .agent_tasks import canonical


class TaskRegistry:
    """Manage task metadata without duplicating the annotation queue/writer.

    Frame state remains authoritative for progress. Reservations are persisted
    by deriving the live image/label locks from the job and its pending frames,
    so a crash cannot leave a lock on a completed frame.
    """

    def __init__(self, queue):
        self.queue = queue
        self.db = queue.db
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS managed_agent_task(
                job TEXT PRIMARY KEY REFERENCES job(id) ON DELETE CASCADE,
                name TEXT NOT NULL,
                kind TEXT NOT NULL CHECK(kind IN ('annotation','rework')),
                state TEXT NOT NULL CHECK(state IN ('queued','running','paused','stopped','complete')),
                owner TEXT,
                worker TEXT NOT NULL DEFAULT '',
                CHECK((state='running') = (owner IS NOT NULL))
            );
            CREATE UNIQUE INDEX IF NOT EXISTS managed_agent_task_owner
                ON managed_agent_task(owner) WHERE state='running';
            CREATE TABLE IF NOT EXISTS managed_agent_resource(
                job TEXT NOT NULL,
                seq INTEGER NOT NULL,
                image_key TEXT NOT NULL,
                base_key TEXT NOT NULL,
                PRIMARY KEY(job, seq),
                UNIQUE(job, image_key),
                UNIQUE(job, base_key),
                FOREIGN KEY(job,seq) REFERENCES frame(job,seq) ON DELETE CASCADE
            );
            CREATE INDEX IF NOT EXISTS managed_agent_resource_image
                ON managed_agent_resource(image_key);
            CREATE INDEX IF NOT EXISTS managed_agent_resource_base
                ON managed_agent_resource(base_key);
        """)

    _META = """
        SELECT t.job AS task_id, t.name, t.kind, t.state, t.owner, t.worker
        FROM managed_agent_task AS t JOIN job AS j ON j.id=t.job
        WHERE j.context=?
    """
    _PENDING_RESERVATIONS = """
        SELECT f.job AS task_id, t.name, t.kind, t.state, f.image, f.base,
               f.state AS frame_state, j.context AS task_context
        FROM managed_agent_task AS t
        JOIN job AS j ON j.id=t.job
        JOIN frame AS f ON f.job=t.job
        WHERE t.state IN ('queued','running','paused') AND f.state IN ('pending','writing')
    """
    _RESERVATION_ORDER = ' ORDER BY j.rowid, f.seq'

    @classmethod
    def draft_snapshot(cls, ctx, *, db=None, path=None):
        """Read task names and existing reservations without enabling MCP."""
        tasks, reservations = cls.ui_snapshot(ctx, db=db, path=path)
        for reservation in reservations:
            del reservation['kind']
        return len(tasks), reservations

    @classmethod
    def ui_snapshot(cls, ctx, *, db=None, path=None):
        """Read saved tasks and blockers without creating or updating a database."""
        if db is not None:
            return cls._read_ui_snapshot(db, ctx)
        if path is None or not Path(path).is_file():
            return [], []
        uri = Path(path).resolve().as_uri() + '?mode=ro'
        with closing(sqlite3.connect(uri, uri=True, timeout=0.2)) as conn:
            conn.execute('BEGIN')  # Show a consistent view if another process writes.
            return cls._read_ui_snapshot(conn, ctx)

    @classmethod
    def _read_ui_snapshot(cls, db, ctx):
        context_key = json.dumps(ctx, ensure_ascii=False, sort_keys=True)
        with closing(db.cursor()) as cursor:
            cursor.row_factory = sqlite3.Row
            if cursor.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='managed_agent_task'"
            ).fetchone() is None:
                return [], []  # A database created before task tabs.
            tasks = [dict(row) for row in cursor.execute(cls._META + ' ORDER BY j.rowid',
                                                        (context_key,))]
            rows = cursor.execute(cls._PENDING_RESERVATIONS + cls._RESERVATION_ORDER)
            reservations = []
            for row in rows:
                reservation = dict(row)
                reservation['same_context'] = reservation.pop('task_context') == context_key
                reservations.append(reservation)
            return tasks, reservations

    @contextmanager
    def _write_lock(self):
        # Lock before reading any ownership/availability state. Transactions
        # may span multiple clients to the same SQLite file.
        with self.db:
            self.db.execute('BEGIN IMMEDIATE')
            yield

    def get(self, job):
        """Return internal metadata in this authorized project; owner is private."""
        row = self.db.execute(self._META + ' AND t.job=?', (self.queue.context_key, job)).fetchone()
        return dict(row) if row is not None else None

    def list(self):
        rows = self.db.execute(self._META + ' ORDER BY j.rowid', (self.queue.context_key,))
        return [dict(row) for row in rows]

    def _require(self, job):
        task = self.get(job)
        if task is None:
            raise ValueError('Managed task not found in this project')
        return task

    def _check_conflicts(self, job):
        # Query both resource keys separately so SQLite can use their indexes.
        # The database can retain multiple contexts for the same physical
        # project; do not allow different formats/presets to bypass these locks.
        for key in ('image_key', 'base_key'):
            conflict = self.db.execute(f"""
                SELECT 1
                FROM managed_agent_resource AS candidate
                JOIN frame AS f ON f.job=candidate.job AND f.seq=candidate.seq
                JOIN managed_agent_resource AS existing ON existing.{key}=candidate.{key}
                JOIN frame AS other ON other.job=existing.job AND other.seq=existing.seq
                JOIN managed_agent_task AS t ON t.job=existing.job
                WHERE candidate.job=? AND existing.job<>candidate.job
                  AND f.state IN ('pending','writing')
                  AND other.state IN ('pending','writing')
                  AND t.state IN ('queued','running','paused')
                LIMIT 1
            """, (job,)).fetchone()
            if conflict:
                raise ValueError('An image or label destination is already reserved by another task')

    def create(self, name, kind, entries, rules, allowed, guards=None, *, source_job=None,
               transfers=None):
        if not isinstance(name, str) or not 1 <= len(name.strip()) <= 80 or not name.isprintable():
            raise ValueError('Task name must be a nonempty, single line up to 80 characters')
        if kind not in ('annotation', 'rework'):
            raise ValueError('Invalid task type')
        entries = list(entries)
        if not entries:
            raise ValueError('Select at least one image for this task.')
        guards = self._validate_guards(kind, entries, guards, source_job=source_job)
        resources = self._resources(entries)
        transfers = {} if transfers is None else dict(transfers)
        if (not transfers.keys() <= {image for image, _ in entries}
                or any(not isinstance(old_job, str) or not old_job for old_job in transfers.values())):
            raise ValueError('Reassign only selected images from an identified task.')

        def attach(job):
            # AgentQueue has already acquired SQLite's write lock with the
            # job insert. Nothing below can race a claim or be committed on
            # its own if there is an error creating the replacement task.
            if transfers:
                self._transfer_pending_frames(entries, resources, transfers)
            self.db.executemany('INSERT INTO managed_agent_resource VALUES (?,?,?,?)',
                                ((job, *resource) for resource in resources))
            self._check_conflicts(job)
            self.db.execute("""INSERT INTO managed_agent_task(job,name,kind,state)
                               VALUES (?,?,?,'queued')""", (job, name.strip(), kind))

        # Queue inserts and managed reservations share the queue's existing
        # SQLite transaction. If the reservation fails there is no orphan job.
        return self.queue.create(entries, rules, allowed, source_job=source_job, guards=guards,
                                 before_commit=attach)

    def _transfer_pending_frames(self, entries, resources, transfers):
        source_jobs = set()
        for (_, image_key, base_key), (image, _) in zip(resources, entries):
            old_job = transfers.get(image)
            if old_job is None:
                continue
            old = self.db.execute("""
                SELECT f.seq, f.image, f.base
                FROM managed_agent_resource AS r JOIN frame AS f ON f.job=r.job AND f.seq=r.seq
                JOIN job AS j ON j.id=f.job JOIN managed_agent_task AS t ON t.job=f.job
                WHERE r.job=? AND j.context=? AND r.image_key=? AND r.base_key=?
                  AND t.state='queued' AND f.state='pending'
            """, (old_job, self.queue.context_key, image_key, base_key)).fetchone()
            if old is None or (canonical(old['image']), canonical(old['base'])) != (image_key, base_key):
                raise ValueError('The queued image is no longer available for reassignment.')
            self.db.execute("""
                UPDATE frame SET state='skipped', reason='Reassigned by user' WHERE job=? AND seq=?
            """, (old_job, old['seq']))
            source_jobs.add(old_job)
        for old_job in source_jobs:
            if self.queue.head(old_job) is None:
                # Preserve the task and its frames as history, but leave no
                # empty claimable task or resources in the old queue.
                self.db.execute("""
                    UPDATE managed_agent_task SET state='stopped' WHERE job=? AND state='queued'
                """, (old_job,))

    @staticmethod
    def _validate_guards(kind, entries, guards, *, source_job=None):
        if kind == 'rework':
            guards = list(guards) if guards is not None else []
            if len(guards) != len(entries) or any(
                    not guard or len(guard) != 2 or any(not isinstance(v, str) or not v for v in guard)
                    for guard in guards):
                raise ValueError('Rework requires a protected existing label for every image')
        elif guards is not None or source_job is not None:
            raise ValueError('New annotation tasks cannot use rework permission')
        return guards

    def _resources(self, entries, start=0):
        image_root, label_root = (canonical(self.queue.ctx[name]) for name in ('images', 'labels'))
        rows = [(seq, canonical(image), canonical(base))
                for seq, (image, base) in enumerate(entries, start)]
        if any(commonpath([image, image_root]) != image_root or
               commonpath([base, label_root]) != label_root for _, image, base in rows):
            raise ValueError('Path outside the authorized project')
        if len({r[1] for r in rows}) != len(rows) or len({r[2] for r in rows}) != len(rows):
            raise ValueError('Images or label destinations are duplicated in this task')
        return rows

    def append(self, job, entries, guards=None):
        """Append protected frames atomically without changing the task's active lease."""
        entries = list(entries)
        if not entries:
            raise ValueError('Select at least one image for this task.')
        with self._write_lock():
            task = self._require(job)
            if task['state'] not in ('queued', 'running', 'paused'):
                raise ValueError('Images can only be added to queued, running, or paused tasks.')
            guards = self._validate_guards(task['kind'], entries, guards)
            start = self.db.execute('SELECT COALESCE(MAX(seq) + 1, 0) FROM frame WHERE job=?',
                                    (job,)).fetchone()[0]
            resources = self._resources(entries, start)
            existing_images, existing_bases = set(), set()
            for img, base in self.db.execute(
                    'SELECT image_key,base_key FROM managed_agent_resource WHERE job=?', (job,)):
                existing_images.add(img)
                existing_bases.add(base)
            if any(image in existing_images or base in existing_bases for _, image, base in resources):
                raise ValueError('Images or label destinations are already in this task.')
            self.db.executemany('INSERT INTO frame(job,seq,image,base,token) VALUES(?,?,?,?,?)',
                                ((job, seq, image, base, uuid4().hex)
                                 for seq, (image, base) in enumerate(entries, start)))
            if guards is not None:
                self.db.executemany('INSERT INTO rework_frame VALUES(?,?,?,?)',
                                    ((job, seq, *guard) for seq, guard in enumerate(guards, start)))
            self.db.executemany('INSERT INTO managed_agent_resource VALUES (?,?,?,?)',
                                ((job, *row) for row in resources))
            self._check_conflicts(job)
        return len(entries)

    def owned(self, owner):
        if not owner:
            return None
        row = self.db.execute(self._META + " AND t.state='running' AND t.owner=?",
                              (self.queue.context_key, owner)).fetchone()
        return dict(row) if row is not None else None

    def require_claim(self, job, owner):
        task = self._require(job)
        if not owner or task['state'] != 'running' or task['owner'] != owner:
            raise ValueError('This agent does not own the running task')
        return task

    def claim(self, job, owner, worker=''):
        if not isinstance(owner, str) or not 1 <= len(owner) <= 128 or not owner.isprintable() or not owner.strip():
            raise ValueError('An identified bridge must claim this task')
        if not isinstance(worker, str) or len(worker) > 80 or (worker and not worker.isprintable()):
            raise ValueError('Agent name must be a single line up to 80 characters')
        with self._write_lock():
            task = self._require(job)
            if task['state'] == 'running' and task['owner'] == owner:
                return task  # Retry after an acknowledgement was lost.
            if task['state'] != 'queued':
                raise ValueError('Task is not waiting to be claimed')
            if self.db.execute("""SELECT 1 FROM managed_agent_task
                                 WHERE owner=? AND state='running'""", (owner,)).fetchone():
                raise ValueError('This agent already owns a running task')
            self._check_conflicts(job)
            self.db.execute("""UPDATE managed_agent_task SET state='running',owner=?,worker=?
                               WHERE job=?""", (owner, worker.strip(), job))
            return self._require(job)

    def _transition(self, job, destination, *, allowed, keep_worker=False):
        with self._write_lock():
            task = self._require(job)
            if task['state'] == destination:
                return task
            if task['state'] not in allowed:
                raise ValueError(f"Cannot move a {task['state']} task to {destination}")
            pending = self.queue.head(job) is not None
            if destination == 'complete' and pending:
                raise ValueError('Task still has unprocessed images')
            if destination == 'queued':
                if not pending:
                    raise ValueError('Task has no remaining images to reopen')
                self._check_conflicts(job)
            self.db.execute("""UPDATE managed_agent_task SET state=?,owner=NULL,worker=?
                               WHERE job=?""",
                            (destination, task['worker'] if keep_worker else '', job))
            return self._require(job)

    def stop(self, job):
        return self._transition(job, 'stopped', allowed=('queued', 'running', 'paused'), keep_worker=True)

    def delete_tasks(self, job_ids, *, stopped_only=False):
        """Forget explicitly selected task records; leave annotation files and backups intact."""
        with self._write_lock():
            return self._delete_task_rows(self.db, self.queue.context_key, job_ids,
                                          stopped_only=stopped_only)

    @classmethod
    def delete_saved_stopped(cls, ctx, path, job_ids):
        """Remove stopped records without opening the agent service or creating a database."""
        database = Path(path)
        if not database.is_file():
            raise ValueError('Managed task not found in this project')
        uri = database.resolve().as_uri() + '?mode=rw'
        with closing(sqlite3.connect(uri, uri=True, timeout=0.2)) as db, db:
            db.execute('BEGIN IMMEDIATE')
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='managed_agent_task'"
                          ).fetchone() is None:
                raise ValueError('Managed task not found in this project')
            key = json.dumps(ctx, ensure_ascii=False, sort_keys=True)
            return cls._delete_task_rows(db, key, job_ids, stopped_only=True)

    @staticmethod
    def _delete_task_rows(db, context_key, job_ids, *, stopped_only):
        if isinstance(job_ids, (str, bytes)):
            raise ValueError('Managed task not found in this project')
        jobs = tuple(job_ids)
        if any(not isinstance(job, str) or not job for job in jobs):
            raise ValueError('Managed task not found in this project')
        jobs = list(dict.fromkeys(jobs))
        for job in jobs:
            task = db.execute("""
                SELECT t.state FROM managed_agent_task AS t JOIN job AS j ON j.id=t.job
                WHERE j.context=? AND t.job=?
            """, (context_key, job)).fetchone()
            if task is None:
                raise ValueError('Managed task not found in this project')
            if stopped_only and task[0] != 'stopped':
                raise ValueError('Only stopped tasks can be deleted here.')
            if db.execute("SELECT 1 FROM frame WHERE job=? AND state='writing' LIMIT 1", (job,)).fetchone():
                raise ValueError('A task has an unfinished label write. Recover the task before deleting it.')

        # The connection does not depend on FK enforcement. Delete children
        # first, all in the same transaction as the ownership/reservation row.
        # source_job on other rework tasks is historical provenance, not ownership.
        params = [(job,) for job in jobs]
        for table in ('task_changes', 'task_rework_frame_stats', 'task_image_timing_receipt', 'task_image_timing'):
            # Offline cleanup may open an older database which has not yet
            # run this version's optional metrics migrations.
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone():
                db.executemany(f'DELETE FROM {table} WHERE job=?', params)
        for table in ('managed_agent_resource', 'rework_frame', 'rework_job', 'task_timing',
                      'task_box_timing', 'frame', 'managed_agent_task'):
            db.executemany(f'DELETE FROM {table} WHERE job=?', params)
        db.executemany('DELETE FROM job WHERE id=?', params)
        return jobs

    def reopen(self, job):
        return self._transition(job, 'queued', allowed=('paused', 'stopped'))

    def complete(self, job, *, manual=False):
        allowed = ('queued', 'paused', 'stopped') if manual else ('running',)
        return self._transition(job, 'complete', allowed=allowed, keep_worker=True)

    def pause(self, job):
        return self._transition(job, 'paused', allowed=('running',), keep_worker=True)

    def pause_all(self, *, all_contexts=False):
        """Suspend abandoned leases, preserving progress and pending reservations."""
        suffix = '' if all_contexts else ' AND job IN (SELECT id FROM job WHERE context=?)'
        with self._write_lock():
            cursor = self.db.execute(
                "UPDATE managed_agent_task SET state='paused',owner=NULL WHERE state='running'" + suffix,
                () if all_contexts else (self.queue.context_key,))
            return cursor.rowcount

    def reserved(self, *, all_contexts=False):
        """Return task ID -> {original image path: original label base}, pending only."""
        suffix = '' if all_contexts else ' AND j.context=?'
        rows = self.db.execute(self._PENDING_RESERVATIONS + suffix + self._RESERVATION_ORDER,
                               () if all_contexts else (self.queue.context_key,))
        result = {}
        for row in rows:
            result.setdefault(row['task_id'], {})[row['image']] = row['base']
        return result
