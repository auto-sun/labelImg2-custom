"""Durable, skip-existing annotation jobs. No GUI or transport dependencies."""
import hashlib
import json
import math
import os
import sqlite3
import tempfile
import uuid
from collections import Counter
from time import monotonic
from xml.etree import ElementTree

from .annotation_patch import merge_xml, merge_yolo, patch_xml, patch_yolo
from .pascal_voc_io import PascalVocReader, PascalVocWriter
from .yolo_obb_io import YoloReader, save_yolo_annotations


def canonical(path):
    return os.path.normcase(os.path.realpath(os.path.abspath(path)))


def inside(path, root):
    if os.path.commonpath([canonical(path), canonical(root)]) != canonical(root):
        raise ValueError('Path outside the authorized project')
    return path


def project_image_name(path, root):
    """Return an MCP image name, handling Windows path aliases without I/O in the common case.

    Keep the project's displayed subdirectory names when both paths use
    the same spelling. If they do not (e.g. RUNNER~1 vs runneradmin),
    resolve both before attempting to compute the relative name again.
    This is for display/lookup; callers still use inside() for file access.
    """
    def relative(candidate, start):
        try:
            name = os.path.relpath(candidate, start)
        except ValueError:
            return None
        if name in (os.curdir, os.pardir) or name.startswith(os.pardir + os.sep):
            return None
        return name

    name = relative(path, root)
    if name is None:
        name = relative(os.path.realpath(path), os.path.realpath(root))
    if name is None:
        raise ValueError('Image is not relative to the project')
    return name.replace(os.sep, '/')


def stamp(path):
    stat = os.stat(path)
    return '%s:%s:%s' % (stat.st_ino, stat.st_size, stat.st_mtime_ns)


def digest(path):
    with open(path, 'rb') as stream:
        return hashlib.sha256(stream.read()).hexdigest()


def exists_label(base):
    return any(os.path.lexists(base + ext) for ext in ('.xml', '.txt'))


def resolve_class(box, classes, allowed):
    """Names refer to the whole preset, never to the filtered allowed list."""
    cid = box.get('class_id')
    if 'class_name' in box:
        name = box['class_name']
        if not isinstance(name, str) or not name.strip() or classes.count(name) != 1:
            raise ValueError('class_name must match exactly one project class (case sensitive)')
        index = classes.index(name)
        if 'class_id' in box and (type(cid) is not int or cid != index):
            raise ValueError('class_name and class_id disagree; check the current project classes')
        cid = index
    if type(cid) is not int or not 0 <= cid < len(classes) or classes[cid] not in allowed:
        raise ValueError('class_id outside task class list')
    return cid


def box_geometry(box, width, height, classes, allowed, fmt):
    """Validate one box for both the live overlay and the output writer."""
    if not isinstance(box, dict) or set(box) - {'class_id','class_name','cx','cy','w','h','angle_deg'}:
        raise ValueError('Invalid box fields')
    cid = resolve_class(box, classes, allowed)
    values = [box.get(k) for k in ('cx','cy','w','h')] + [box.get('angle_deg', 0)]
    if any(type(v) not in (int, float) or not math.isfinite(v) for v in values):
        raise ValueError('Box geometry must contain finite numbers')
    cx, cy, w, h, degrees = values
    if min(w, h) <= 0 or (fmt == 'yolo' and degrees != 0):
        raise ValueError('Invalid size or rotated box in horizontal YOLO format')
    angle = math.radians(degrees % 360)
    c, s = math.cos(angle), math.sin(angle)
    points = [(cx+c*x-s*y, cy+s*x+c*y) for x,y in
              ((-w/2,-h/2),(w/2,-h/2),(w/2,h/2),(-w/2,h/2))]
    if any(not (-1e-7 <= x <= width+1e-7 and -1e-7 <= y <= height+1e-7)
           for x,y in points):
        raise ValueError('Box exceeds image bounds; correct it before resubmitting')
    label = classes[cid]
    if fmt == 'xml' and not angle:
        x0, y0 = map(round, points[0])
        x1, y1 = map(round, points[2])
        if x1 <= x0 or y1 <= y0:
            raise ValueError('Box is too small for integer XML bounds')
    return label, points, angle


def write_boxes(path, image, width, height, classes, allowed, fmt, boxes, *, fragment=False):
    """Coordinates are original, display-oriented pixels; clockwise degrees."""
    writer = PascalVocWriter(os.path.basename(os.path.dirname(image)),
                             os.path.basename(image), [height, width, 3], localImgPath=image)
    shapes = []
    rotated_order = []
    for box in boxes:
        label, points, angle = box_geometry(box, width, height, classes, allowed, fmt)
        shapes.append(dict(label=label, points=points))
        if fmt == 'xml':
            rotated_order.append(bool(angle))
            if angle:
                writer.addRotatedBndBox(box['cx'], box['cy'], box['w'], box['h'], angle, label, False, '')
            else:
                writer.addBndBox(*map(round, points[0] + points[2]), label, False, '')
    if fmt == 'xml' and fragment:
        # A fragment only needs new objects; skip the full writer's whitespace formatting.
        root = ElementTree.Element('annotation')
        writer.appendObjects(root)
        # The exporter groups horizontal boxes before OBBs, but patch
        # fragments are addressed by the order of boxes in the request.
        horizontal = iter(root[:len(writer.boxlist)])
        rotated = iter(root[len(writer.boxlist):])
        root[:] = [next(rotated if is_rotated else horizontal) for is_rotated in rotated_order]
        ElementTree.ElementTree(root).write(path, encoding='utf-8')
    elif fmt == 'xml':
        writer.save(path)
    else:
        save_yolo_annotations(path,shapes,width,height,classes,fmt)


class AgentTaskClock:
    """Count active time and measure throughput per successfully submitted box."""

    EMPTY_TIMING = (0.0, 0.0, 0, 0.0)

    def __init__(self, now=monotonic):
        self._now = now
        self.reset()

    def reset(self):
        self.job = None
        self._started = None
        self._elapsed = self._submitted_elapsed = 0.0
        self._submitted_boxes = 0
        self._box_timing_offset = 0.0

    @property
    def running(self):
        return self._started is not None

    @property
    def elapsed(self):
        return self._elapsed + (self._now() - self._started if self.running else 0)

    @property
    def average(self):
        return (self._submitted_elapsed / self._submitted_boxes
                if self._submitted_boxes else None)

    def start(self, job, saved=EMPTY_TIMING):
        if self.job != job:
            self.job = job
            (self._elapsed, self._submitted_elapsed,
             self._submitted_boxes, self._box_timing_offset) = saved
            self._started = None
        if not self.running:
            self._started = self._now()

    def record_submission(self, box_count):
        self._submitted_elapsed = self.elapsed - self._box_timing_offset
        self._submitted_boxes += box_count

    def pause(self):
        self._elapsed = self.elapsed
        self._started = None

    def snapshot(self):
        return (self.elapsed, self._submitted_elapsed,
                self._submitted_boxes, self._box_timing_offset)


class AgentQueue:
    def __init__(self, db_path, context):
        os.makedirs(os.path.dirname(db_path), exist_ok=True)
        self.backup_root = os.path.abspath(os.path.join(os.path.dirname(db_path), 'rework-backups'))
        self.db = sqlite3.connect(db_path)
        self.db.row_factory = sqlite3.Row
        self.ctx = context
        self.context_key = json.dumps(context, ensure_ascii=False, sort_keys=True)
        self.db.executescript("""
          CREATE TABLE IF NOT EXISTS job(id TEXT PRIMARY KEY, context TEXT, rules TEXT, allowed TEXT);
          CREATE TABLE IF NOT EXISTS frame(job TEXT, seq INTEGER, image TEXT, base TEXT,
            token TEXT, state TEXT DEFAULT 'pending', stamp TEXT, w INTEGER, h INTEGER,
            expected TEXT, outcome TEXT, reason TEXT, PRIMARY KEY(job,seq), UNIQUE(job,token));
          CREATE INDEX IF NOT EXISTS pending_agent_frames ON frame(job,seq) WHERE state IN ('pending','writing');
          CREATE TABLE IF NOT EXISTS task_timing(job TEXT PRIMARY KEY, elapsed REAL NOT NULL,
            submitted_elapsed REAL NOT NULL, submitted_images INTEGER NOT NULL);
          CREATE TABLE IF NOT EXISTS task_box_timing(job TEXT PRIMARY KEY, elapsed REAL NOT NULL,
            submitted_elapsed REAL NOT NULL, submitted_boxes INTEGER NOT NULL,
            box_timing_offset REAL NOT NULL);
          CREATE TABLE IF NOT EXISTS rework_job(job TEXT PRIMARY KEY, source_job TEXT NOT NULL);
          CREATE TABLE IF NOT EXISTS task_changes(job TEXT NOT NULL,seq INTEGER NOT NULL,
            before_data BLOB,after_data BLOB NOT NULL,saved_stamp TEXT NOT NULL,
            restored INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(job,seq));
          CREATE TABLE IF NOT EXISTS rework_frame(job TEXT NOT NULL, seq INTEGER NOT NULL,
            digest TEXT NOT NULL, image_stamp TEXT NOT NULL, PRIMARY KEY(job,seq));
          CREATE TABLE IF NOT EXISTS task_rework_frame_stats(job TEXT NOT NULL, seq INTEGER NOT NULL,
            modified INTEGER NOT NULL, added INTEGER NOT NULL, deleted INTEGER NOT NULL,
            PRIMARY KEY(job,seq));
        """)

    def load_timing(self, job):
        row = self.db.execute(
            """SELECT elapsed, submitted_elapsed, submitted_boxes, box_timing_offset
               FROM task_box_timing WHERE job=?""",
            (job,)).fetchone()
        if row is not None:
            return tuple(row)
        legacy = self.db.execute('SELECT elapsed FROM task_timing WHERE job=?', (job,)).fetchone()
        # Old checkpoints only know the number of images, not how many
        # boxes were submitted. Keep total time, not a guessed per-box rate.
        elapsed = legacy['elapsed'] if legacy is not None else 0.0
        return elapsed, 0.0, 0, elapsed

    def save_timing(self, job, values):
        with self.db:
            self.db.execute("""INSERT INTO task_box_timing VALUES(?,?,?,?,?)
                ON CONFLICT(job) DO UPDATE SET elapsed=excluded.elapsed,
                  submitted_elapsed=excluded.submitted_elapsed,
                  submitted_boxes=excluded.submitted_boxes,
                  box_timing_offset=excluded.box_timing_offset""", (job, *values))

    def validate_task(self, entries, rules, allowed):
        if not entries or not isinstance(rules,str) or not rules.strip() or len(rules)>12000:
            raise ValueError('Supply task instructions and a nonempty range')
        classes = self.ctx['classes']
        if not isinstance(allowed,list) or not allowed or any(c not in classes for c in allowed):
            raise ValueError('Allowed classes must exactly match project classes')

    def create(self, entries, rules, allowed, source_job=None, guards=None, *, before_commit=None):
        self.validate_task(entries, rules, allowed)
        job = uuid.uuid4().hex
        with self.db:
            self.db.execute('INSERT INTO job VALUES(?,?,?,?)',
                            (job,self.context_key,rules,json.dumps(allowed)))
            self.db.executemany('INSERT INTO frame(job,seq,image,base,token) VALUES(?,?,?,?,?)',
                                ((job,i,inside(img,self.ctx['images']),inside(base,self.ctx['labels']),
                                  uuid.uuid4().hex) for i,(img,base) in enumerate(entries)))
            if guards is not None:
                self.db.execute('INSERT INTO rework_job VALUES(?,?)', (job, source_job or ''))
                self.db.executemany('INSERT INTO rework_frame VALUES(?,?,?,?)',
                                    ((job, i, *guard) for i, guard in enumerate(guards)
                                     if guard is not None))
            if before_commit is not None:
                before_commit(job)
        return job

    def job(self, job):
        row = self.db.execute('SELECT * FROM job WHERE id=? AND context=?',
                              (job,self.context_key)).fetchone()
        if row is None:
            raise ValueError('Task not found for this project, class list and format')
        return row

    def latest(self):
        row = self.db.execute('SELECT id FROM job WHERE context=? ORDER BY rowid DESC LIMIT 1',
                              (self.context_key,)).fetchone()
        return row[0] if row else None

    def head(self, job):
        return self.db.execute("SELECT * FROM frame WHERE job=? AND state IN ('pending','writing') ORDER BY seq LIMIT 1",
                               (job,)).fetchone()

    def frames(self, job, start=0, end=2147483647):
        return self.db.execute('SELECT * FROM frame WHERE job=? AND seq>=? AND seq<? ORDER BY seq',
                               (job, start, end))

    def finish(self, r, state, reason=''):
        with self.db:
            if state not in ('annotated', 'empty'):
                self.db.execute('DELETE FROM task_changes WHERE job=? AND seq=?', (r['job'], r['seq']))
                self.db.execute('DELETE FROM task_rework_frame_stats WHERE job=? AND seq=?',
                                (r['job'], r['seq']))
            self.db.execute('UPDATE frame SET state=?,reason=? WHERE job=? AND seq=?',
                            (state,reason,r['job'],r['seq']))

    def target(self,r):
        base = inside(r['base'],self.ctx['labels'])
        return inside(base + ('.xml' if self.ctx['format']=='xml' else '.txt'), self.ctx['labels'])

    def rework_guard(self, r):
        return self.db.execute('SELECT digest,image_stamp FROM rework_frame WHERE job=? AND seq=?',
                               (r['job'], r['seq'])).fetchone()

    def manual_rework_guard(self, image, base):
        """Snapshot the exact existing label explicitly staged by a human."""
        target = self.target(dict(base=base))
        alternate = base + ('.txt' if self.ctx['format'] == 'xml' else '.xml')
        if not os.path.isfile(target) or os.path.islink(target) or os.path.lexists(alternate):
            return None
        return digest(target), stamp(inside(image, self.ctx['images']))

    def label_writable(self, r, guard=None):
        if guard is None:
            guard = self.rework_guard(r)
        if guard is None:
            return not exists_label(r['base'])
        try:
            target = self.target(r)
            alternate = r['base'] + ('.txt' if self.ctx['format'] == 'xml' else '.xml')
            return (bool(guard['digest'] and guard['image_stamp']) and
                    not os.path.islink(target) and not os.path.lexists(alternate) and
                    stamp(inside(r['image'], self.ctx['images'])) == guard['image_stamp'] and
                    digest(target) == guard['digest'])
        except (ValueError, OSError):
            return False

    def previous_annotations(self, r, width, height):
        guard = self.rework_guard(r)
        if not guard:
            return {}
        if not self.label_writable(r, guard):
            raise ValueError('The previous label changed before it could be offered for rework.')
        target = self.target(r)
        try:
            if self.ctx['format'] == 'xml':
                reader = PascalVocReader(target, strict=True)
            else:
                reader = YoloReader(target, width, height, self.ctx['classes'],
                                    expected_format=self.ctx['format'])
            labels = {name: i for i, name in enumerate(self.ctx['classes'])}
            previous = [dict(box_id=index, label=label, class_id=labels.get(label), corners=points)
                        for index, (label, points, *_) in enumerate(reader.getShapes(), 1)]
            if len(previous) > 2000 or any(not math.isfinite(value)
                    for box in previous for point in box['corners'] for value in point):
                raise ValueError('Previous annotations exceed the supported limits.')
        except Exception:
            return dict(previous_annotations_unavailable=True)
        if not self.label_writable(r, guard):
            raise ValueError('The previous label changed while it was being read.')
        return dict(previous_annotations=previous)

    def backup_label(self, r, target, old_digest):
        root = inside(os.path.join(self.backup_root, r['job']), self.backup_root)
        relative = project_image_name(target, self.ctx['labels'])
        backup = inside(os.path.join(root, *relative.split('/')) + '.bak', root)
        if os.path.lexists(backup):
            if os.path.islink(backup) or digest(backup) != old_digest:
                raise ValueError('Rework backup differs from the original; no label was replaced.')
            return
        with open(target, 'rb') as stream:
            original = stream.read()
        if hashlib.sha256(original).hexdigest() != old_digest:
            raise ValueError('Original agent label changed before backup.')
        folder = os.path.dirname(backup)
        os.makedirs(folder, exist_ok=True)
        fd, temp = tempfile.mkstemp(dir=folder, prefix='.labelimg-backup-')
        try:
            with os.fdopen(fd, 'wb') as stream:
                stream.write(original)
                stream.flush()
                os.fsync(stream.fileno())
            if os.name == 'nt':
                os.rename(temp, backup)
            else:
                os.link(temp, backup)
        finally:
            if os.path.exists(temp):
                os.unlink(temp)

    def next(self, job, *, blocked=None):
        self.job(job)
        # One bounded pass; the client can continue polling large already-labelled ranges.
        for _ in range(128):
            r = self.head(job)
            if r is None or (blocked is not None and blocked(r)):
                return None
            guard = self.rework_guard(r)
            if r['state']=='writing':
                path = self.target(r)
                if os.path.isfile(path) and digest(path)==r['expected']:
                    self.finish(r,r['outcome'])
                    continue
                if self.label_writable(r, guard):
                    self.finish(r,'pending')
                    continue
            if not self.label_writable(r, guard):
                self.finish(r,'skipped','protected agent label changed' if guard else 'existing label')
            elif not os.path.isfile(inside(r['image'],self.ctx['images'])):
                self.finish(r,'review','missing image')
            else:
                return r
        return None

    def issue(self,r,w,h,revision):
        with self.db:
            self.db.execute('UPDATE frame SET stamp=?,w=?,h=? WHERE job=? AND seq=?',
                            (revision,w,h,r['job'],r['seq']))

    def submit(self,job,token,outcome,boxes,reason=''):
        if outcome not in ('annotated','empty','review') or not isinstance(boxes,list) or len(boxes)>2000:
            raise ValueError('Invalid outcome or box list (max 2000)')
        if bool(boxes) != (outcome=='annotated') or not isinstance(reason,str) or len(reason)>1000:
            raise ValueError('Only annotated accepts boxes; explicitly choose empty or review')
        if outcome=='review' and not reason.strip():
            raise ValueError('Provide a review reason')
        return self._submit(job,token,outcome,boxes,reason) is not None

    def submit_edit(self,job,token,mode,boxes,replace_ids=None,replace_names=None):
        """Keep old boxes on disk; the MCP client supplies only new boxes."""
        if not isinstance(boxes,list) or len(boxes)>2000:
            raise ValueError('Invalid box list (max 2000)')
        if replace_names is not None:
            if not isinstance(replace_names, list) or replace_ids is not None:
                raise ValueError('Provide either class_names or class_ids')
            allowed = set(json.loads(self.job(job)['allowed']))
            replace_ids = [resolve_class({'class_name': n}, self.ctx['classes'], allowed)
                           for n in replace_names]
        if mode == 'append':
            if replace_ids is not None:
                raise ValueError('append does not accept class_ids')
            replace_ids = []
        elif mode == 'replace_classes':
            classes = self.ctx['classes']
            allowed = json.loads(self.job(job)['allowed'])
            if (not isinstance(replace_ids,list) or not 1 <= len(replace_ids) <= len(classes)
                    or any(type(i) is not int or not 0 <= i < len(classes)
                           or classes[i] not in allowed for i in replace_ids)
                    or len(set(replace_ids)) != len(replace_ids)):
                raise ValueError('replace_classes requires distinct class_ids from the allowed task classes')
        else:
            raise ValueError('Invalid label edit mode')
        return self._submit(job,token,None,boxes,'',edit=set(replace_ids))

    def submit_patch(self, job, token, operations):
        """Apply explicitly classified changes to a protected label in one submission."""
        if not isinstance(operations, list) or len(operations) > 2000:
            raise ValueError('Expected an operations list containing at most 2000 changes')
        classes = self.ctx['classes']
        allowed = set(json.loads(self.job(job)['allowed']))
        boxes, targets, additions = [], {}, []
        for operation in operations:
            if not isinstance(operation, dict):
                raise ValueError('Invalid box operation')
            action = operation.get('op')
            keys = set(operation)
            if action == 'add' and keys == {'op', 'box'}:
                additions.append(len(boxes))
                boxes.append(operation['box'])
                continue
            if not ((action == 'delete' and keys == {'op', 'box_id'}) or
                    (action == 'update' and keys in ({'op', 'box_id', 'class_id'},
                                                     {'op', 'box_id', 'class_name'},
                                                     {'op', 'box_id', 'class_name', 'class_id'},
                                                     {'op', 'box_id', 'box'}))):
                raise ValueError('Invalid box operation; use add, delete or update with its required fields')
            box_id = operation['box_id']
            if type(box_id) is not int or not 1 <= box_id <= 2000:
                raise ValueError('box_id must be an integer between 1 and 2000')
            if box_id in targets:
                raise ValueError('Each existing box_id can be changed at most once per image')
            if action == 'delete':
                targets[box_id] = ('delete', None)
            elif 'class_id' in operation or 'class_name' in operation:
                targets[box_id] = ('class', resolve_class(operation, classes, allowed))
            else:
                targets[box_id] = ('box', len(boxes))
                boxes.append(operation['box'])
        return self._submit(job, token, None, boxes, '', patch=(targets, additions))

    def rework_frame_stats(self, job, seq):
        self.job(job)
        row = self.db.execute("""
            SELECT s.modified,s.added,s.deleted FROM task_rework_frame_stats s
            JOIN frame f ON f.job=s.job AND f.seq=s.seq
            WHERE s.job=? AND s.seq=? AND f.state IN ('annotated','empty')
        """, (job, seq)).fetchone()
        return dict(row) if row is not None else None

    def rework_stats(self, job):
        """Sum only finalized exact operations, separately flagging older/opaque edits."""
        self.job(job)
        row = self.db.execute("""
            SELECT COALESCE(SUM(s.modified),0) AS modified,
                   COALESCE(SUM(s.added),0) AS added, COALESCE(SUM(s.deleted),0) AS deleted,
                   COUNT(*)-COUNT(s.seq) AS unclassified_images
            FROM rework_frame r
            JOIN frame f ON f.job=r.job AND f.seq=r.seq
            LEFT JOIN task_rework_frame_stats s ON s.job=r.job AND s.seq=r.seq
            WHERE r.job=? AND f.state IN ('annotated','empty')
              AND COALESCE(f.reason,'') <> 'Saved manually in task page'
        """, (job,)).fetchone()
        return dict(row)

    def _submit(self,job,token,outcome,boxes,reason,edit=None,patch=None):
        j = self.job(job)
        r = self.db.execute('SELECT * FROM frame WHERE job=? AND token=?',(job,token)).fetchone()
        if r is None:
            raise ValueError('Image token does not belong to this task')
        if r['state'] not in ('pending','writing'):
            return None  # Lost response or duplicate submission; do not write twice.
        if self.head(job)['token']!=token or not r['stamp'] or stamp(inside(r['image'],self.ctx['images']))!=r['stamp']:
            raise ValueError('Stale or unissued image; explicitly resume the task')
        target = self.target(r)
        guard = self.rework_guard(r)
        partial = edit is not None or patch is not None
        if partial and guard is None:
            raise ValueError('Label edits require an existing label in an authorized rework task')
        if not self.label_writable(r, guard):
            raise ValueError('A label already exists or changed. Resume to skip it; never overwrite.')
        if outcome=='review':
            self.finish(r,'review',reason)
            return 0
        if patch is not None and self.previous_annotations(r, r['w'], r['h']).get('previous_annotations_unavailable'):
            raise ValueError('Existing annotations could not be read for a box patch')
        folder=os.path.dirname(target)
        os.makedirs(folder,exist_ok=True)
        fd,tmp=tempfile.mkstemp(dir=folder,prefix='.labelimg-agent-')
        os.close(fd)
        try:
            fmt, classes = self.ctx['format'], self.ctx['classes']
            count = len(boxes)
            allowed = json.loads(j['allowed'])
            write_boxes(tmp,r['image'],r['w'],r['h'],classes,allowed,fmt,boxes,fragment=partial)
            unchanged = False
            stats = None
            if partial:
                with open(target,'rb') as stream:
                    original = stream.read()
                if hashlib.sha256(original).hexdigest() != guard['digest']:
                    raise ValueError('Existing label changed while preparing the edit')
                with open(tmp,'rb') as stream:
                    new = stream.read() if boxes else b''
                if patch is not None:
                    targets, additions = patch
                    if fmt == 'xml':
                        merged, count, stats = patch_xml(original, new, classes, allowed, targets, additions)
                    else:
                        merged, count, stats = patch_yolo(original, new, fmt, classes, allowed, targets, additions)
                elif fmt == 'xml':
                    merged, kept = merge_xml(original,new,{classes[i] for i in edit})
                else:
                    merged, kept = merge_yolo(original,new,fmt,edit)
                if edit is not None:
                    count += kept
                    if not edit:
                        stats = (0, len(boxes), 0)  # An append (including no change) is unambiguous.
                outcome = 'annotated' if count else 'empty'
                unchanged = merged == original
                with open(tmp,'wb') as stream:
                    stream.write(merged)
            if stamp(r['image']) != r['stamp']:
                raise ValueError('Image changed while validating boxes')
            if guard and not unchanged:
                self.backup_label(r, target, guard['digest'])
            before = None
            if guard:
                with open(target, 'rb') as stream:
                    before = stream.read()
                if hashlib.sha256(before).hexdigest() != guard['digest']:
                    raise ValueError('Label changed while preparing history')
            with open(tmp, 'rb') as stream:
                after = stream.read()
            with self.db:
                if before != after:
                    self.db.execute("""INSERT OR REPLACE INTO task_changes
                        (job,seq,before_data,after_data,saved_stamp) VALUES(?,?,?,?,?)""",
                        (job, r['seq'], before, after, stamp(tmp)))
                self.db.execute("UPDATE frame SET state='writing',expected=?,outcome=? WHERE job=? AND token=?",
                                (digest(tmp),outcome,job,token))
                self.db.execute('DELETE FROM task_rework_frame_stats WHERE job=? AND seq=?', (job, r['seq']))
                if stats is not None:
                    self.db.execute('INSERT INTO task_rework_frame_stats VALUES(?,?,?,?,?)',
                                    (job, r['seq'], *stats))
            if not self.label_writable(r, guard):
                raise ValueError('Label appeared or changed while saving')
            if unchanged:
                pass  # Advance without touching the original file or its timestamp.
            elif guard:
                os.replace(tmp, target)  # Explicit rework, with the original backed up.
            elif os.name=='nt':
                os.rename(tmp,target)  # Windows rename refuses an existing destination.
            else:
                os.link(tmp,target)
            self.finish(r,outcome)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)
        return count

    def summary(self,job,details=True):
        self.job(job)
        counts=Counter({r[0]:r[1] for r in self.db.execute(
            'SELECT state,count(*) FROM frame WHERE job=? GROUP BY state',(job,))})
        remaining=counts['pending']+counts['writing']
        review=([{'image':project_image_name(r[0],self.ctx['images']),'reason':r[1]}
                for r in self.db.execute("SELECT image,reason FROM frame WHERE job=? AND state='review' ORDER BY seq",(job,))]
                if details or not remaining else [])
        info = dict(task_id=job,total=sum(counts.values()),annotated=counts['annotated'],
                    empty=counts['empty'],skipped=counts['skipped'],review=review,
                    review_count=counts['review'],remaining=remaining)
        rework = self.db.execute('SELECT source_job FROM rework_job WHERE job=?', (job,)).fetchone()
        if rework:
            info['rework_id'] = job
            info['source_task_id'] = rework['source_job'] or None
            if details or not remaining:
                info['protected_images'] = [
                    project_image_name(row['image'], self.ctx['images'])
                    for row in self.db.execute(
                        """SELECT image FROM frame WHERE job=? AND state='skipped'
                           AND reason='protected agent label changed' ORDER BY seq""", (job,))]
        return info
