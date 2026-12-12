"""Bounded background reads. Workers never touch a widget or a QPixmap."""
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from functools import partial
import os

from PyQt5.QtCore import QEventLoop, QTimer
from PyQt5.QtGui import QImageReader

from .agent_tasks import stamp
from .annotation_paths import annotation_base
from .annotation_scan import AnnotationScanner
from .fileView import natural_path_key


def discover(root, extensions):
    images = [os.path.abspath(os.path.join(folder, name))
              for folder, _, files in os.walk(root) for name in files
              if name.lower().endswith(extensions)]
    counts = Counter(os.path.normcase(os.path.splitext(os.path.basename(p))[0]) for p in images)
    images.sort(key=lambda path: natural_path_key(os.path.relpath(path, root)))
    return images, {stem for stem, count in counts.items() if count == 1}


def scan_images(folder):
    extensions = tuple('.' + bytes(fmt).decode('ascii').lower()
                       for fmt in QImageReader.supportedImageFormats())
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(discover, folder, extensions)
        # Preserve the synchronous project-change boundary, while still
        # processing paint, MCP and timer events during slow directory I/O.
        loop, poll = QEventLoop(), QTimer()
        poll.timeout.connect(lambda: loop.quit() if future.done() else None)
        poll.start(12)
        if not future.done():
            loop.exec_(QEventLoop.ExcludeUserInputEvents)
        poll.stop()
        return future.result()


def decode(path, signature):
    reader = QImageReader(path)
    reader.setAutoTransform(True)
    size = reader.size()
    if not size.isValid() or size.width() * size.height() * 4 > 24 * 1024**2:
        return
    image = reader.read()
    if not image.isNull() and image.sizeInBytes() <= 24 * 1024**2 and stamp(path) == signature:
        return image


class ProjectReads:
    def __init__(self):
        self.pool = ThreadPoolExecutor(max_workers=2)
        self.cache = {}
        self.batch = None

    def prefetch(self, paths):
        for path in list(self.cache):
            if path not in paths:
                self.cache.pop(path)[1].cancel()
        for path in paths:
            if path not in self.cache:
                try:
                    version = stamp(path)
                    self.cache[path] = (version, self.pool.submit(decode, path, version))
                except OSError:
                    pass

    def take(self, path):
        entry = self.cache.pop(path, None)
        if entry:
            version, future = entry
            try:
                if future.done() and not future.cancelled() and stamp(path) == version:
                    return future.result()
                future.cancel()
            except (OSError, RuntimeError):
                return None

    def reset(self):
        self.prefetch([])
        if self.batch:
            self.batch.cancel()
            self.batch = None

    @staticmethod
    def scanner(w):
        resolver = partial(annotation_base, opened=w.dirname, labels=w.defaultSaveDir,
                           bindings=dict(w.annotationBindings), unique_stems=w.uniqueImageStems)
        return AnnotationScanner(w.dirname, w.defaultSaveDir, w.annotationFormat, pathResolver=resolver)

    def scan_more(self, scanner, items):
        def work():
            results = []
            for row, path in items:
                try:
                    results.append((row, path, scanner.inspectImage(path)))
                except OSError as error:
                    scanner.inspection['errors'].append((path, str(error)))
                    results.append((row, path, None))
            return results
        self.batch = self.pool.submit(work)
