"""Session-local undo per image and guarded JSON recovery (never a label file)."""
from collections import OrderedDict
import hashlib
import json
import math
import os

from PyQt5.QtCore import QIODevice, QLockFile, QPointF, QSaveFile, QTimer
from PyQt5.QtWidgets import QMessageBox

from .agent_tasks import stamp, digest
from .shape import Shape
from .lib import generateColorByText


def revision(image, base, fmt, classes):
    def sidecar(path):
        return (stamp(path), digest(path)) if os.path.isfile(path) else None
    try:
        return (os.path.normcase(os.path.abspath(image)), stamp(image),
                os.path.normcase(os.path.abspath(base)), fmt, tuple(classes),
                sidecar(base + '.txt'), sidecar(base + '.xml'))
    except (OSError, TypeError):
        return None


class EditMemory:
    def __init__(self, parent, write, scope):
        self.history = OrderedDict()
        self.key = None
        self.path = self.lock = None
        self.scope = scope
        self.timer = QTimer(parent, interval=600, singleShot=True)
        self.timer.timeout.connect(write)

    def leave(self, stack, current):
        if self.key and self.key == current and stack:
            self.history[self.key] = list(stack)
            while len(self.history) > 24 or sum(
                    len(s['shapes'] if isinstance(s, dict) else s)
                    for group in self.history.values() for s in group) > 10000:
                self.history.popitem(last=False)
        self.key = None
        self.clear_draft()

    def enter(self, key):
        self.key = key
        return self.history.pop(key, [])

    def clear_draft(self):
        self.timer.stop()
        if self.lock:
            try:
                if os.path.isfile(self.path):
                    os.unlink(self.path)
            except OSError:
                pass
            self.lock.unlock()
        self.lock = self.path = None

    def _file(self):
        token = hashlib.sha256(json.dumps((self.key[:1], self.key[2:4], self.scope)).encode()).hexdigest()
        folder = os.path.join(os.environ.get('LOCALAPPDATA') or os.path.expanduser('~'),
                              'LabelImg2Custom', 'recovery')
        return os.path.join(folder, token + '.json')

    def schedule(self):
        if self.key and not self.timer.isActive():
            self.timer.start()

    def write(self, shapes, background=False):
        if not self.key:
            return
        try:
            if not self.lock:
                path = self._file()
                os.makedirs(os.path.dirname(path), exist_ok=True)
                lock = QLockFile(path + '.lock')
                lock.setStaleLockTime(0)
                if not lock.tryLock(0):
                    return
                self.path, self.lock = path, lock
            data = dict(key=self.key, background=background, shapes=[
                [s.label, [(p.x(), p.y()) for p in s.points], s.direction,
                 s.isRotated, s.difficult, s.extra_label] for s in shapes])
            raw = json.dumps(data, ensure_ascii=False, allow_nan=False).encode('utf-8')
            out = QSaveFile(self.path)
            if out.open(QIODevice.WriteOnly) and out.write(raw) == len(raw):
                out.commit()
        except (OSError, TypeError, ValueError):
            return

    def recover(self, parent, tr):
        if not self.key or not os.path.isfile(self._file()):
            return
        path = self._file()
        lock = QLockFile(path + '.lock')
        lock.setStaleLockTime(0)
        if not lock.tryLock(0):
            return
        try:
            with open(path, encoding='utf-8') as stream:
                doc = json.load(stream)
            if doc['key'] != json.loads(json.dumps(self.key)):
                return
            shapes = []
            for name, points, direction, rotated, difficult, extra in doc['shapes']:
                if (not isinstance(name, str) or len(points) != 4 or not math.isfinite(direction)
                        or not all(math.isfinite(x) and math.isfinite(y) for x, y in points)):
                    return
                shape = Shape(name, difficult=difficult, paintLabel=True, extra_label=extra)
                shape.line_color = shape.fill_color = generateColorByText(name)
                shape.points = [QPointF(x, y) for x, y in points]
                shape.direction, shape.isRotated = direction, rotated
                shape.close()
                shapes.append(shape)
        except (ValueError, OSError, TypeError, KeyError):
            return
        self.path, self.lock = path, lock
        original = self.key
        if QMessageBox.question(parent, 'LabelImg2', tr('Restore unsaved boxes for this image?') +
                                '\n' + os.path.basename(self.key[0]), QMessageBox.Yes | QMessageBox.No,
                                QMessageBox.Yes) == QMessageBox.Yes and self.key == original:
            return shapes, bool(doc.get('background'))
        self.clear_draft()
