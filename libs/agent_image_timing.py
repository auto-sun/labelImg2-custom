"""Independent, receipt-based elapsed time for images processed by an agent."""
import logging
import math
import sqlite3
from time import monotonic


LOG = logging.getLogger(__name__)


class AgentImageClock:
    """Measure from issue to accepted submission, excluding inactive periods.

    Only the paused portion of an in-progress frame is persisted; we never
    use wall-clock timestamps. Successfully submitted frame tokens are stored
    separately so retries cannot count a second sample, including after a
    restart. These statistics must never block the annotation workflow.
    """

    def __init__(self, queue, job, now=monotonic):
        self.job = job
        self._db = queue.db
        self._now = now
        self._token = None
        self._partial = 0.0
        self._started = None
        self._legacy_count = 0
        self._legacy_elapsed = 0.0
        self._receipts = set()
        self._stored_elapsed = 0.0
        self._pending = {}
        self._loaded = False
        self._warned = False
        self._restore()

    @property
    def submitted_images(self):
        return self._legacy_count + len(self._receipts) + len(self._pending)

    @property
    def submitted_elapsed(self):
        return self._legacy_elapsed + self._stored_elapsed + sum(self._pending.values())

    @property
    def average(self):
        return self.submitted_elapsed / self.submitted_images if self.submitted_images else None

    def issue(self, token):
        if not isinstance(token, str) or not token:
            return False
        self._restore()
        if token in self._receipts or token in self._pending:
            return False
        changed = token != self._token
        clear_checkpoint = changed and (self._partial or self._warned)
        if changed:
            self._token = token
            self._partial = 0.0
            self._started = None
        if self._started is None:
            self._started = self._now()
        if self._loaded and (clear_checkpoint or self._pending):
            self._checkpoint()
        return True

    def pause(self):
        if self._started is not None:
            self._partial = self._active_elapsed()
            self._started = None
            self._checkpoint()
        elif self._pending or self._warned:
            self._checkpoint()

    def record_submission(self, token):
        self._restore()
        if (token != self._token or token is None
                or token in self._receipts or token in self._pending):
            return False
        self._pending[token] = self._active_elapsed()
        self._token = self._started = None
        self._partial = 0.0
        if self._loaded:
            self._checkpoint()
        return True

    def _active_elapsed(self):
        if self._started is None:
            return self._partial
        return self._partial + max(0.0, self._now() - self._started)

    def _restore(self):
        if self._loaded:
            return True
        try:
            self._db.execute("""CREATE TABLE IF NOT EXISTS task_image_timing(
                job TEXT PRIMARY KEY, token TEXT NOT NULL, elapsed REAL NOT NULL)""")
            self._db.execute("""CREATE TABLE IF NOT EXISTS task_image_timing_receipt(
                job TEXT NOT NULL, token TEXT NOT NULL, elapsed REAL NOT NULL,
                PRIMARY KEY(job, token))""")
            legacy = self._db.execute("""SELECT submitted_elapsed, submitted_images
                FROM task_timing WHERE job=?""", (self.job,)).fetchone()
            receipts = dict(self._db.execute("""SELECT token, elapsed
                FROM task_image_timing_receipt WHERE job=?""", (self.job,)))
            checkpoint = self._db.execute("""SELECT token, elapsed FROM task_image_timing
                WHERE job=?""", (self.job,)).fetchone()
        except sqlite3.Error:
            self._report_database_error()
            return False
        if legacy is not None:
            elapsed, count = legacy
            if (type(count) is int and count > 0 and isinstance(elapsed, (int, float))
                    and math.isfinite(elapsed) and elapsed >= 0):
                self._legacy_elapsed, self._legacy_count = elapsed, count
        self._receipts = set(receipts)
        self._stored_elapsed = sum(receipts.values())
        for token in self._pending.keys() & self._receipts:
            del self._pending[token]
        if checkpoint is not None:
            token, elapsed = checkpoint
            if token not in self._receipts:
                if token in self._pending:
                    # A DB error during initialization may have left a valid
                    # completed sample in memory before we found this partial.
                    self._pending[token] += elapsed
                elif self._token is None and not self._pending:
                    self._token, self._partial = token, elapsed
                elif self._token == token:
                    self._partial += elapsed
        self._loaded = True
        return True

    def _checkpoint(self):
        if not self._restore():
            return
        stored = {}
        try:
            # Savepoint keeps this display-only bookkeeping from committing
            # an unrelated transaction on the queue's connection.
            self._db.execute('SAVEPOINT labelimg_image_timing')
            try:
                for token, elapsed in self._pending.items():
                    self._db.execute("""INSERT OR IGNORE INTO task_image_timing_receipt
                        (job, token, elapsed) VALUES (?, ?, ?)""", (self.job, token, elapsed))
                    stored[token] = self._db.execute("""SELECT elapsed FROM task_image_timing_receipt
                        WHERE job=? AND token=?""", (self.job, token)).fetchone()[0]
                if self._token is not None and self._partial:
                    self._db.execute("""INSERT INTO task_image_timing(job, token, elapsed) VALUES (?, ?, ?)
                        ON CONFLICT(job) DO UPDATE SET token=excluded.token, elapsed=excluded.elapsed""",
                        (self.job, self._token, self._partial))
                else:
                    self._db.execute('DELETE FROM task_image_timing WHERE job=?', (self.job,))
                self._db.execute('RELEASE labelimg_image_timing')
            except sqlite3.Error:
                self._db.execute('ROLLBACK TO labelimg_image_timing')
                self._db.execute('RELEASE labelimg_image_timing')
                raise
        except sqlite3.Error:
            self._report_database_error()
            return
        for token, elapsed in stored.items():
            if token not in self._receipts:
                self._receipts.add(token)
                self._stored_elapsed += elapsed
            del self._pending[token]
        self._warned = False

    def _report_database_error(self):
        if not self._warned:
            LOG.warning('Unable to persist per-image agent timing; keeping in-memory timing', exc_info=True)
        self._warned = True
