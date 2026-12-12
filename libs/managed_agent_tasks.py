"""Independent task tabs over the same project-scoped annotation writer."""
import json
import math
import os
import sqlite3
import uuid
import time
from collections import Counter
from dataclasses import dataclass, field

from PyQt5 import sip
from PyQt5.QtCore import QEvent, QLockFile, QObject, Qt, QTimer
from PyQt5.QtGui import QImageReader
from PyQt5.QtWidgets import QAction, QApplication, QDialog, QMessageBox, QToolBar, QSystemTrayIcon, QStyle

from .agent_review import ReviewDocument
from .agent_compare import ChangeDialog, export_report
from .agent_mcp import SUBMISSION_TOOLS
from .agent_image_timing import AgentImageClock
from .agent_tabs import (AddAgentTaskImagesDialog, CreateAgentTaskDialog, OPEN_TASK_STATES,
                         TASK_STATE, TaskTabPage, TaskTabWorkspace)
from .agent_task_registry import TaskRegistry
from .agent_tasks import AgentTaskClock, box_geometry, canonical, digest, exists_label, inside, stamp
from .pascal_voc_io import PascalVocReader
from .yolo_obb_io import YoloReader


@dataclass
class TaskRun:
    page: TaskTabPage
    clock: AgentTaskClock = field(default_factory=AgentTaskClock)
    image_clock: AgentImageClock = None
    issued: tuple = None
    rendered: int = 0
    owner: str = None
    last_response: float = 0
    delayed: bool = False

    def responded(self):
        self.last_response = time.time()


class ManagedAgentTasks(QObject):
    """GUI-thread manager; operations serialize writes, not model inference."""

    def __init__(self, session):
        super().__init__(session)
        self.s = session
        self.w = session.w
        self.registry = None
        self.runs = {}
        self.reserved = {}
        self._canonical_paths = {}
        self._locked_images = set()
        self._locked_bases = set()
        self._main_shortcuts = []
        self._main_toolbars = []
        self._filter_active = False
        self.tabs = TaskTabWorkspace(self.w, self.w.workspace,
                                     (self.w.dock, self.w.filedock), session.tr_ui)
        self.w.setCentralWidget(self.tabs)
        self.tabs.newRequested.connect(self.show_create)
        self.tabs.menuRequested.connect(self.refresh_menu)
        self.tabs.opened.connect(self.open_task)
        self.tabs.closeRequested.connect(self.confirm_close_task)
        self.tabs.clearStoppedRequested.connect(self.confirm_clear_stopped)
        self.tabs.activeChanged.connect(self.switch_shortcuts)
        self.w.fileModel.modelReset.connect(self.refresh_menu)
        self.tick = QTimer(self, interval=1000, timerType=Qt.CoarseTimer)
        self.tick.timeout.connect(self.refresh_clocks)
        self.tray = None
        self._warned_jobs = set()

    def notify_completed(self, name):
        message = self.s.tr_ui('Task complete')
        self.w.statusBar().showMessage(f'{name} · {message}', 10000)
        if (os.name != 'nt' or QApplication.platformName() != 'windows'
                or not QSystemTrayIcon.isSystemTrayAvailable() or not QSystemTrayIcon.supportsMessages()):
            return
        if self.tray is None:
            icon = self.w.windowIcon()
            if icon.isNull():
                icon = self.w.style().standardIcon(QStyle.SP_MessageBoxInformation)
            self.tray = QSystemTrayIcon(icon, self)
            self.tray_timer = QTimer(self, interval=30000, singleShot=True)
            self.tray_timer.timeout.connect(self.tray.hide)
        self.tray.show()
        self.tray.showMessage('LabelImg2 · ' + message, name, QSystemTrayIcon.Information, 8000)
        self.tray_timer.start()

    def switch_shortcuts(self, job):
        if job and not self._filter_active:
            QApplication.instance().installEventFilter(self)
            self._filter_active = True
            # Remove the main actions' competing sequences while the embedded
            # editor has focus; otherwise Qt reports an ambiguous Ctrl+S.
            for action in self.w.findChildren(QAction, options=Qt.FindDirectChildrenOnly):
                sequences=action.shortcuts()
                if sequences:
                    self._main_shortcuts.append((action,sequences))
                    action.setShortcuts([])
            if not self._main_toolbars:
                for toolbar in self.w.findChildren(QToolBar):
                    self._main_toolbars.append((toolbar,toolbar.isEnabled()))
                    toolbar.setEnabled(False)
        elif not job and self._filter_active:
            QApplication.instance().removeEventFilter(self)
            self._filter_active = False
            for action,sequences in self._main_shortcuts:
                if not sip.isdeleted(action):
                    action.setShortcuts(sequences)
            self._main_shortcuts.clear()
            for toolbar,was_enabled in self._main_toolbars:
                if not sip.isdeleted(toolbar):
                    toolbar.setEnabled(was_enabled)
            self._main_toolbars.clear()
        if job in self.runs:
            self.runs[job].page.focusActiveView()

    def eventFilter(self, watched, event):
        if (event.type() == QEvent.Shortcut and self.tabs.activeTask and
                isinstance(watched, QAction) and watched.parent() is self.w):
            event.accept()
            return True
        return super().eventFilter(watched, event)

    def attach(self):
        queue = self.s.queue
        if queue is not None and (self.registry is None or self.registry.queue is not queue):
            self.registry = TaskRegistry(queue)
            self.registry.pause_all(all_contexts=True)
            self.reindex()
            for task in self.refresh_menu():
                if not task.get('other_context') and task['state'] in OPEN_TASK_STATES:
                    self.tabs.addTaskTab(task['task_id'], task['name'])
                    self.tabs.setTaskState(task)
            self.tick.start()
        return self.registry

    def close_reviews(self):
        for job, run in self.runs.items():
            if run.page.review.doc is not None:
                if run.page.review.dirty:
                    self.tabs.showTask(job, self.registry.get(job)['name'], run.page)
                if not run.page.closeReview():
                    return False
        return True

    def detach(self):
        self.tick.stop()
        if self.registry is not None:
            for job, run in self.runs.items():
                self.pause_clock(job, run)
                if self.tabs.stack.indexOf(run.page)<0:
                    run.page.deleteLater()
            self.registry.pause_all()
        self.tabs.clearTasks()
        self.registry = None
        self.runs.clear()
        self._canonical_paths.clear()
        self.reserved.clear()
        self._locked_images.clear()
        self._locked_bases.clear()

    def translate(self):
        self.tabs.translate()
        for run in self.runs.values():
            run.page.translate(self.s.tr_ui)

    def refresh_menu(self):
        items = []
        if self.w.fileModel.rowCount():
            try:
                ctx = self.s.context()
                db = self.s.queue.db if self.s.queue is not None else None
                items, reservations = TaskRegistry.ui_snapshot(ctx, db=db, path=self.s.task_database_path())
                items.extend(self._other_context_blockers(reservations))
                if db is None:
                    interrupted = {item['task_id'] for item in items if item['state'] == 'running'}
                    if interrupted - self._warned_jobs:
                        lock = QLockFile(os.path.join(os.path.dirname(self.s.task_database_path()), 'agent.lock'))
                        lock.setStaleLockTime(0)
                        if lock.tryLock(0):
                            lock.unlock()
                            self._warned_jobs.update(interrupted)
                            QTimer.singleShot(200, self.warn_interrupted)
            except (ValueError, OSError, sqlite3.Error):
                # A project may be only partially configured, or a different
                # process may briefly hold the database. Refresh on menu open.
                pass
        self.tabs.setTaskMenu(items)
        return items

    def warn_interrupted(self):
        if self.s.queue is None and self.w.isVisible():
            self.w.statusBar().showMessage(self.s.tr_ui(
                'Interrupted tasks detected. Open Task list to resume or stop and release images.'), 30000)

    def _other_context_blockers(self, reservations):
        foreign = [row for row in reservations if not row['same_context']]
        if not foreign:
            return []
        images = self.w.fileModel.stringList()
        image_keys = {self._canonical(path) for path in images}
        base_keys = {self._canonical(self.w.annotationBasePathForImage(path)) for path in images}
        blockers = {}
        for row in foreign:
            if (self._canonical(row['image']) in image_keys or self._canonical(row['base']) in base_keys):
                fields = {key: row[key] for key in ('task_id', 'name', 'kind', 'state')}
                blockers[row['task_id']] = dict(fields, other_context=True)
        return list(blockers.values())

    def _canonical(self, path):
        if path not in self._canonical_paths:
            self._canonical_paths[path] = canonical(path)
        return self._canonical_paths[path]

    def reindex(self):
        self.reserved = self.registry.reserved(all_contexts=True) if self.registry is not None else {}
        self._locked_images = {self._canonical(path) for batch in self.reserved.values()
                               for path in batch}
        self._locked_bases = {self._canonical(base) for batch in self.reserved.values()
                              for base in batch.values()}

    def reservations_changed(self, *, relocate=False):
        self.reindex()
        self.s.sync_reservations(relocate=relocate)

    def locked_paths(self):
        paths = {path for batch in self.reserved.values() for path in batch}
        paths.update(run.page.review.doc.path for run in self.runs.values()
                     if run.page.review.doc is not None)
        return paths

    def locked(self, path=None, base=None, *, pending_only=False):
        if (path and canonical(path) in self._locked_images or
                base and canonical(base) in self._locked_bases):
            return True
        if pending_only:
            return False
        return self._review_locked(path, base)

    def _review_locked(self, path, base):
        for run in self.runs.values():
            doc = run.page.review.doc
            if doc is not None and (path and canonical(path) == canonical(doc.path) or
                                    base and canonical(base) == canonical(os.path.splitext(doc.target)[0])):
                return True
        return False

    def _reserved_by_other_task(self, job, path, base):
        path_key, base_key = self._canonical(path), self._canonical(base)
        return any(self._canonical(image) == path_key or self._canonical(target) == base_key
                   for owner, batch in self.reserved.items() if owner != job
                   for image, target in batch.items())

    def legacy_conflict(self, path, base):
        paths = self.s.claimed | set(self.s.staged)
        legacy_review = self.s.monitor.review.doc
        if legacy_review is not None:
            paths = paths | {legacy_review.path}
        image_key, base_key = canonical(path), canonical(base)
        return any(image_key == self._canonical(value) or
                   base_key == canonical(self.w.annotationBasePathForImage(value)) for value in paths)

    def warn(self, error):
        QMessageBox.warning(self.w, self.s.tr_ui('Agent Task Window'), self.s.tr_ui(str(error)))

    def _draft_snapshot(self, context):
        # Building an unconfirmed task never starts the agent service; if
        # it is off, inspect persisted ownership through a read-only handle.
        if self.s.queue is not None:
            return TaskRegistry.ui_snapshot(context, db=self.s.queue.db)
        return TaskRegistry.ui_snapshot(context, path=self.s.task_database_path())

    def show_create(self, paths=None):
        if not self.w.fileModel.rowCount():
            self.warn('Select images in the file list first.')
            return
        try:
            context = self.s.context()
            if self.s.queue is not None:
                self._validate_context()
            tasks, reservations = self._draft_snapshot(context)
            if paths is None:
                indexes = sorted(self.w.selectedAvailableFileIndexes(), key=lambda index: index.row())
                paths = ([index.data(Qt.EditRole) for index in indexes]
                         if indexes else [self.w.filePath] if self.w.filePath and
                         not getattr(self.w.fileListView, 'filtered', False) else [])
                if not paths and getattr(self.w.fileListView, 'filtered', False):
                    self.warn('Select images in the file list first.')
                    return
            paths = tuple(paths)
            catalog, disabled, transferable = self._picker_catalog(
                context=context, reservations=reservations, transfer_selection=paths)
            reverse = {path: name for name, path in catalog.items()}
            focus = reverse.get(self.w.filePath)
            selected = [reverse[p] for p in paths if p in reverse]
            template = self.s.tr_ui('Agent Task {number}')
            used_names = {task['name'] for task in tasks}
            number = len(tasks) + 1
            while template.format(number=number) in used_names:
                number += 1
            name = template.format(number=number)
            dialog = CreateAgentTaskDialog(self.w, self.s.tr_ui, name, catalog,
                                           disabled_by_mode=disabled,
                                           selected_paths=selected, focus_path=focus,
                                           transferable_by_mode=transferable)
            try:
                if dialog.exec_() != QDialog.Accepted:
                    return
                choices = dialog.values()
            finally:
                dialog.deleteLater()
            if self.s.context() != context:
                raise ValueError('Project, class preset or output format changed. Re-enable MCP for this project.')
            choices['paths'] = [catalog[name] for name in choices['paths']]
            if choices.get('transfers'):
                choices['transfers'] = {catalog[name]: job for name, job in choices['transfers'].items()}
            if not choices['paths']:
                return
            if self.s.queue is None:
                # The service restores older reservations on enable. Protect
                # unsaved work on the current image before that can relocate
                # the main canvas, even if the draft picked another image.
                pending_paths = list(choices['paths'])
                current = self.w.filePath
                if current:
                    current_image = canonical(current)
                    current_base = canonical(self.w.annotationBasePathForImage(current))
                    _, latest = self._draft_snapshot(context)
                    if any(canonical(entry['image']) == current_image or
                           canonical(entry['base']) == current_base for entry in latest):
                        pending_paths.append(current)
                self.s.check_reservation(pending_paths, allow_managed=True)
                self.s.toggle(True)
                if self.s.queue is None:
                    return
            self.create(**choices)
        except (ValueError, OSError, sqlite3.Error) as error:
            self.warn(error)

    def _picker_catalog(self, job=None, *, context=None, reservations=None, transfer_selection=()):
        """Display the whole main list, including ineligible rows with a reason.

        Snapshot directory entries once per label folder so opening the dialog
        does not stat two sidecars per row. Submission rechecks authoritatively.
        """
        catalog = self.s.catalog()
        if context is None:
            context = self.s.queue.ctx
        if reservations is None:
            _, reservations = self._draft_snapshot(context)
        norm = lambda p: os.path.normcase(os.path.abspath(p))
        images = self.w.fileModel.stringList()
        stems = Counter(norm(os.path.splitext(p)[0]) for p in images)
        bases = {p: self.w.annotationBasePathForImage(p) for p in images}
        base_counts = Counter(map(norm, bases.values()))
        busy = self.s.claimed | set(self.s.staged) | self.locked_paths()
        legacy_doc = self.s.monitor.review.doc
        if legacy_doc is not None:
            busy.add(legacy_doc.path)
        busy_images = {norm(p) for p in busy} | self._locked_images
        busy_bases = {norm(self.w.annotationBasePathForImage(p)) for p in busy} | self._locked_bases
        task_by_image = {norm(entry['image']): entry for entry in reservations}
        task_by_base = {norm(entry['base']): entry for entry in reservations}
        selected_for_transfer = {norm(path) for path in transfer_selection if path}
        if legacy_doc is not None:
            busy_bases.add(norm(os.path.splitext(legacy_doc.target)[0]))
        for run in self.runs.values():
            doc = run.page.review.doc
            if doc is not None:
                busy_bases.add(norm(os.path.splitext(doc.target)[0]))
        already = {norm(r['image']) for r in self.s.queue.frames(job)} if job is not None else set()
        expected = '.xml' if context['format'] == 'xml' else '.txt'
        other = '.txt' if expected == '.xml' else '.xml'
        cache = {}
        disabled = {'annotation': {}, 'rework': {}}
        transferable = {'annotation': {}, 'rework': {}}
        tr = self.s.tr_ui
        for name, path in catalog.items():
            base = bases[path]
            image_key, base_key = norm(path), norm(base)
            reservation = task_by_image.get(image_key) or task_by_base.get(base_key)
            duplicate = stems[norm(os.path.splitext(path)[0])] > 1 or base_counts[base_key] > 1
            can_transfer = (
                reservation is not None and image_key in selected_for_transfer and not duplicate
                and reservation['state'] == 'queued' and reservation['frame_state'] == 'pending'
                and reservation['same_context']
                and norm(reservation['image']) == image_key and norm(reservation['base']) == base_key
                and not self.legacy_conflict(path, base) and not self._review_locked(path, base))
            if image_key in already:
                reason = tr('Already in this task')
            elif reservation:
                reason = tr('Reserved by {task} · {state}').format(
                    task=reservation['name'],
                    state=tr(TASK_STATE.get(reservation['state'], 'Agent task')))
                if not reservation['same_context']:
                    reason += ' · ' + tr('Different project settings')
            elif image_key in busy_images or base_key in busy_bases:
                reason = tr('Reserved for agent task')
            elif duplicate:
                reason = tr('Images share a label destination')
            else:
                reason = None
            if reason:
                for mapping in disabled.values():
                    mapping[name] = reason
                if not can_transfer or image_key in already:
                    continue
            folder, stem = os.path.split(base)
            if folder not in cache:
                try:
                    with os.scandir(folder) as listing:
                        cache[folder] = {os.path.normcase(entry.name): entry for entry in listing}
                except OSError:
                    cache[folder] = {}
            items = cache[folder]
            target = items.get(os.path.normcase(stem + expected))
            alternate = items.get(os.path.normcase(stem + other))
            if can_transfer:
                transfer = {key: reservation[key] for key in ('task_id', 'name')}
                if target is None and alternate is None:
                    transferable['annotation'][name] = transfer
                elif target is not None and alternate is None and not target.is_symlink() and target.is_file():
                    transferable['rework'][name] = transfer
                continue
            if target is not None or alternate is not None:
                disabled['annotation'][name] = tr('Image already has labels')
            if target is None or alternate is not None or target.is_symlink() or not target.is_file():
                disabled['rework'][name] = tr('No single label in the current format')
        return catalog, disabled, transferable

    def show_append(self, job):
        try:
            self._validate_context()
            meta = self.registry.get(job)
            if not meta or meta['state'] not in ('queued', 'running', 'paused'):
                return
            catalog, disabled, _ = self._picker_catalog(job)
            focus = next((n for n, p in catalog.items() if p == self.w.filePath), None)
            dialog = AddAgentTaskImagesDialog(
                self.w, self.s.tr_ui, meta['name'], catalog, disabled[meta['kind']], focus_path=focus)
            try:
                if dialog.exec_() != QDialog.Accepted:
                    return
                paths = [catalog[name] for name in dialog.picker.checked_paths()]
            finally:
                dialog.deleteLater()
            count = self.append(job, paths)
            self.w.status(self.s.tr_ui('Added {count} image(s) to the task').format(count=count))
        except (ValueError, OSError, sqlite3.Error) as error:
            self.warn(error)

    def _validate_context(self):
        if self.s.queue is None or self.s.context() != self.s.queue.ctx:
            raise ValueError('Project, class preset or output format changed. Re-enable MCP for this project.')

    def create(self, name, kind, paths, instructions='', *, show=True, transfers=None):
        self._validate_context()
        if not paths:
            raise ValueError('Select at least one image for this task.')
        registry = self.attach()
        q = self.s.queue
        transfers = dict(transfers or {})
        if set(transfers) - set(paths):
            raise ValueError('Only checked images can be transferred.')
        entries, guards = [], [] if kind == 'rework' else None
        for path, base in self.s.entries(paths):
            if (self.legacy_conflict(path, base)
                    or (self._review_locked(path, base) if path in transfers else self.locked(path, base))):
                raise ValueError('An image or its annotation is already reserved by another task.')
            if kind == 'rework':
                guard = q.manual_rework_guard(path, base)
                if guard is None:
                    if transfers:
                        raise ValueError('Label availability changed. Reopen the task picker.')
                    continue
                guards.append(guard)
            elif exists_label(base):
                if transfers:
                    raise ValueError('Label availability changed. Reopen the task picker.')
                continue
            if transfers and not os.path.isfile(path):
                raise ValueError('The selected image is no longer in the project')
            entries.append((path, base))
        if not entries:
            raise ValueError('No unambiguous existing labels in the project format.' if kind == 'rework'
                             else 'No unlabeled images are available for this task.')
        self.s.check_reservation([path for path, _ in entries], allow_managed=True)
        if not instructions.strip():
            instructions = self.s.tr_ui('Revise existing labels' if kind == 'rework' else 'Annotate unlabeled images')
        job = registry.create(name, kind, entries, instructions, list(q.ctx['classes']),
                              guards=guards, transfers=transfers)
        self.reservations_changed(relocate=True)
        self.refresh_menu()
        for old_job in set(transfers.values()):
            run = self.runs.get(old_job)
            if run is not None:
                run.page.updateRows(q.frames(old_job), None, self.s.tr_ui)
                self.render_status(old_job, run)
        if show:
            self.open_task(job)
        skipped = len(paths)-len(entries)
        if skipped:
            self.w.status(self.s.tr_ui('Added {added} image(s); skipped {skipped} for this task mode.')
                          .format(added=len(entries), skipped=skipped))
        return job

    def append(self, job, paths):
        """Reserve more images for an existing task without issuing a new receipt."""
        self._validate_context()
        registry = self.attach()
        q = self.s.queue
        meta = registry.get(job)
        if meta is None:
            raise ValueError('Managed task not found in this project')
        if meta['state'] not in ('queued', 'running', 'paused'):
            raise ValueError('Images can only be added to queued, running, or paused tasks.')
        paths = list(paths)
        if len(paths) != len(set(paths)):
            raise ValueError('Images or label destinations are duplicated in this task')
        entries = self.s.entries(paths)
        guards = [] if meta['kind'] == 'rework' else None
        member_images = {self._canonical(row['image']) for row in q.frames(job)}
        for path, base in entries:
            if self._canonical(path) in member_images:
                raise ValueError('Images or label destinations are already in this task.')
            if self.locked(path, base) or self.legacy_conflict(path, base):
                raise ValueError('An image or its annotation is already reserved by another task.')
            if not os.path.isfile(path):
                raise ValueError('The selected image is no longer in the project')
            if guards is not None:
                guard = q.manual_rework_guard(path, base)
                if guard is None:
                    raise ValueError('No unambiguous existing labels in the project format.')
                guards.append(guard)
            elif exists_label(base):
                raise ValueError('Image already has labels')
        self.s.check_reservation((path for path, _ in entries), allow_managed=True)
        count = registry.append(job, entries, guards)
        self.reservations_changed(relocate=True)
        self.refresh_menu()
        if job in self.runs:
            run = self.runs[job]
            run.page.appendFiles(self.s.relative(path) for path, _ in entries)
            self.render_status(job, run)
        return count

    def _runtime(self, job):
        if job not in self.runs:
            q = self.s.queue
            page = TaskTabPage(self.tabs)
            page.preview.throttle = True
            if hasattr(self.w, 'operationKeys'):
                self.w.operationKeys.apply_to(page)
            run = TaskRun(page, image_clock=AgentImageClock(q, job))
            self.runs[job] = run
            page.setFiles(self.s.relative(row['image']) for row in q.frames(job))
            page.browseRequested.connect(lambda seq, pin: self.browse_frame(job, seq, pin=pin))
            page.reviewRequested.connect(lambda seq: self.review_frame(job, seq))
            page.editRequested.connect(lambda seq, draw: self.edit_frame(job, seq, draw))
            page.reviewClosed.connect(lambda: self.s.sync_reservations(relocate=False))
            page.review.saved.connect(lambda path, count: self.review_saved(job, path, count))
            page.stopRequested.connect(lambda: self.confirm_stop(job))
            page.reopenRequested.connect(lambda: self.reopen_task(job))
            page.appendRequested.connect(lambda: self.show_append(job))
            page.compare_action.triggered.connect(lambda: ChangeDialog(self, job).exec_())
            page.report_action.triggered.connect(lambda: export_report(self, job))
            run.clock.start(job, q.load_timing(job))
            run.clock.pause()
            head = q.head(job)
            self.render(job, run, end=head['seq'] if head else None)
        return self.runs[job]

    def open_task(self, job):
        if self.s.queue is None:
            self.s.toggle(True)
            if self.s.queue is None:  # Permissions declined; keep the saved task discoverable.
                self.refresh_menu()
                return
        registry = self.attach()
        meta = registry.get(job) if registry is not None else None
        if meta is None:
            return
        run = self._runtime(job)
        self.tabs.showTask(job, meta['name'], run.page)
        self.render_status(job, run)
        run.page.focusActiveView()

    def render_status(self, job, run):
        meta = self.registry.get(job)
        run.page.setStatus(meta, self.summary(meta, details=False), self.s.tr_ui)
        run.page.setTiming(run.clock.elapsed, run.clock.average, self.s.tr_ui,
                           average_image=run.image_clock.average)
        run.page.openDefaultPreview()
        self.update_activity(run, force=True)

    def update_activity(self, run, force=False):
        meta = run.page._status_meta
        if not meta:
            return
        delayed = bool(meta['state'] == 'running' and run.issued and run.last_response
                       and time.time() - run.last_response > 180)
        if delayed != run.delayed or force:
            self.tabs.setTaskState(meta, delayed)
            run.delayed = delayed
        if force or run.page.isVisible():
            last = time.strftime('%H:%M:%S', time.localtime(run.last_response)) if run.last_response else ''
            run.page.setActivity(last, delayed)

    def render(self, job, run, current=None, end=None):
        end = (current if current is not None else 2147483647) if end is None else end
        run.page.updateRows(self.s.queue.frames(job,run.rendered,end), current, self.s.tr_ui)
        run.rendered = end
        self.render_status(job, run)

    def refresh_clocks(self):
        for run in self.runs.values():
            self.update_activity(run)
            if not run.page.isVisible():
                continue
            run.page.setTiming(run.clock.elapsed, run.clock.average, self.s.tr_ui,
                               average_image=run.image_clock.average)

    def save_clock(self, job, run):
        try:
            self.s.queue.save_timing(job, run.clock.snapshot())
        except sqlite3.Error:
            # A display statistic must not interrupt annotation writes.
            pass

    def pause_clock(self, job, run):
        run.clock.pause()
        run.image_clock.pause()
        self.save_clock(job, run)

    def stop_task(self, job):
        try:
            meta = self.registry.get(job)
            if meta is None:
                raise ValueError('Managed task not found in this project')
            run = self.runs.get(job)
            review_row = None
            if run is not None and run.page.review.doc is not None:
                review_row = run.page._review_row
                if not run.page.closeReview():
                    return False
            # The agent can finish while the confirmation or the review's
            # save prompt is visible. Do not turn a completed task into a stop.
            latest = self.registry.get(job)
            if latest is None:
                raise ValueError('Managed task not found in this project')
            if latest['state'] != 'complete':
                self.registry.stop(job)
            if run is not None:
                self.pause_clock(job, run)
                run.issued = None
                run.owner = None
            self.reservations_changed()
            self.refresh_menu()
            if run is not None:
                run.page.preview.setImage()
                run.page.updateRows((), None, self.s.tr_ui)
                if review_row is not None:
                    self.browse_frame(job, review_row)
                self.render_status(job, run)
            return True
        except (ValueError, sqlite3.Error) as error:
            self.warn(error)
            return False

    def confirm_stop(self, job):
        meta=self.registry.get(job)
        if meta and QMessageBox.question(
                self.w, self.s.tr_ui('Stop this task'), '%s\n%s?' % (meta['name'], self.s.tr_ui('Stop this task')),
                QMessageBox.Yes|QMessageBox.No, QMessageBox.No)==QMessageBox.Yes:
            self.stop_task(job)

    def confirm_close_task(self, job):
        if self.registry is None:
            return
        try:
            self._validate_context()
            context = self.s.queue.ctx
            meta = self.registry.get(job)
            if meta is None:
                raise ValueError('Managed task not found in this project')
            tr = self.s.tr_ui
            message = tr('Stop and delete this task? Its remaining images will be available in the main file list.'
                         if meta['state'] in OPEN_TASK_STATES else 'Permanently delete this task record?')
            keep_files = tr('Images, saved labels and backups will be kept.')
            if QMessageBox.question(self.w, tr('Delete task'), f"{meta['name']}\n\n{message}\n{keep_files}",
                                    QMessageBox.Yes | QMessageBox.No, QMessageBox.No) == QMessageBox.Yes:
                self._delete_tasks(context, [job])
        except (OSError, ValueError, sqlite3.Error) as error:
            self.warn(error)

    def confirm_clear_stopped(self):
        try:
            context = self.s.context()
            if self.s.queue is not None:
                self._validate_context()
            tasks, _ = self._draft_snapshot(context)
            jobs = [task['task_id'] for task in tasks if task['state'] == 'stopped']
            if not jobs:
                self.refresh_menu()
                return
            tr = self.s.tr_ui
            message = tr('Permanently delete {count} stopped task(s) from this project?').format(count=len(jobs))
            keep_files = tr('Images, saved labels and backups will be kept.')
            if QMessageBox.question(self.w, tr('Delete stopped tasks…'), f'{message}\n\n{keep_files}',
                                    QMessageBox.Yes | QMessageBox.No, QMessageBox.No) == QMessageBox.Yes:
                deleted = self._delete_tasks(context, jobs, stopped_only=True)
                if deleted:
                    self.w.status(tr('Deleted {count} task(s)').format(count=len(deleted)))
        except (OSError, ValueError, sqlite3.Error) as error:
            self.warn(error)

    def _delete_tasks(self, context, jobs, *, stopped_only=False):
        # Ask about unsaved review edits before changing the queue. Do not clear
        # any reviews until deletion succeeds: Cancel leaves their pages open.
        for job in jobs:
            run = self.runs.get(job)
            if run is not None and not run.page.review.can_leave():
                return ()
        if self.s.context() != context:
            raise ValueError('Project, class preset or output format changed. Re-enable MCP for this project.')
        if self.registry is not None:
            self._validate_context()
            deleted = self.registry.delete_tasks(jobs, stopped_only=stopped_only)
        elif stopped_only:
            # Use the same database lock as AgentSession.enable, without
            # creating a listener or granting an agent access to the project.
            path = self.s.task_database_path()
            lock = QLockFile(os.path.join(os.path.dirname(path), 'agent.lock'))
            lock.setStaleLockTime(0)
            if not lock.tryLock(0):
                raise ValueError('Another LabelImg2 window is already sharing a project.')
            try:
                deleted = TaskRegistry.delete_saved_stopped(context, path, jobs)
            finally:
                lock.unlock()
        else:
            raise ValueError('Managed task not found in this project')
        for job in deleted:
            run = self.runs.pop(job, None)
            page = self.tabs.removeTask(job)
            if run is not None and run.page is not page:
                run.page.deleteLater()
        self.reservations_changed()
        self.refresh_menu()
        return deleted

    def reopen_task(self, job):
        try:
            self._validate_context()
            pending = [r for r in self.s.queue.frames(job) if r['state'] in ('pending','writing')]
            if any(self.legacy_conflict(r['image'],r['base']) for r in pending):
                raise ValueError('An image or its annotation is already reserved by another task.')
            for batch in self.runs.values():
                doc=batch.page.review.doc
                if doc and any(canonical(doc.path)==canonical(r['image']) or
                               canonical(os.path.splitext(doc.target)[0])==canonical(r['base']) for r in pending):
                    raise ValueError('An image or its annotation is already reserved by another task.')
            self.s.check_reservation([r['image'] for r in pending], allow_managed=True)
            self.registry.reopen(job)
            self.reservations_changed(relocate=True)
            self.refresh_menu()
            self.render_status(job, self._runtime(job))
        except (ValueError, OSError, sqlite3.Error) as error:
            self.warn(error)

    def disconnect(self, owner):
        if not owner or self.registry is None:
            return
        meta = self.registry.owned(owner)
        if not meta:
            return
        job = meta['task_id']
        self.registry.pause(job)
        if job in self.runs:
            run = self.runs[job]
            self.pause_clock(job, run)
            run.issued = None
            run.owner = None
            run.page.preview.setImage()
            self.render_status(job, run)
        self.reservations_changed()
        self.refresh_menu()

    def browse_frame(self, job, seq, *, pin=True, check_review=True):
        """Open any task frame read-only, without changing ownership or issuing a receipt."""
        q = self.s.queue
        run = self.runs.get(job)
        if q is None or run is None:
            return
        row = next(iter(q.frames(job, seq, seq + 1)), None)
        if row is None or (check_review and not run.page.review.can_leave()):
            return
        try:
            image_reader = QImageReader(inside(row['image'], q.ctx['images']))
            image_reader.setAutoTransform(True)
            image = image_reader.read()
            if image.isNull():
                raise ValueError(image_reader.errorString())
        except (OSError, ValueError) as error:
            run.page.review_hint.setText(self.s.tr_ui('Could not open review: {error}').format(error=error))
            run.page.review_hint.show()
            return
        width, height = image.width(), image.height()
        if max(width, height) > 1600:
            image = image.scaled(1600, 1600, Qt.KeepAspectRatio, Qt.SmoothTransformation)
        boxes = []
        label_error = None
        try:
            target = q.target(row)
            if os.path.isfile(target):
                if q.ctx['format'] == 'xml':
                    reader = PascalVocReader(target, strict=True)
                    if reader.getSize()[:2] != (width, height):
                        raise ValueError('XML image dimensions do not match the image.')
                else:
                    reader = YoloReader(target, width, height, q.ctx['classes'])
                    if reader.annotation_format and reader.annotation_format != q.ctx['format']:
                        raise ValueError('The label format has changed.')
                boxes = [(label, points) for label, points, *_ in reader.getShapes()
                         if all(math.isfinite(value) for point in points for value in point)]
        except Exception as error:
            # A missing or malformed label must not prevent browsing the image.
            label_error = error
        run.page.showReadOnly(seq, image, boxes, (width, height), pin=pin)
        if label_error is not None:
            run.page.review_hint.setText(self.s.tr_ui('Could not open review: {error}').format(error=label_error))
            run.page.review_hint.show()

    def edit_frame(self, job, seq, draw=False):
        if not self.review_frame(job, seq, fallback=False):
            return False
        editor = self.runs[job].page.review
        if draw:
            editor.start_draw()
        else:
            editor.canvas.setFocus(Qt.OtherFocusReason)
        return True

    def review_frame(self, job, seq, *, fallback=True):
        q = self.s.queue
        if q is None or self.registry is None or self.registry.get(job) is None:
            return False
        run = self._runtime(job)
        if run.page.review.doc is not None and run.page._review_row == seq:
            return True
        if not run.page.review.can_leave():
            return False
        # The save/discard question can process an agent request before it
        # returns. Resolve the new row and check its current ownership now.
        row = next(iter(q.frames(job, seq, seq + 1)), None)
        if row is None:
            return False
        path, base = row['image'], row['base']
        current = self.w.filePath
        try:
            self._validate_context()
            if row['state'] == 'writing' or (run.issued is not None and run.issued[0] == row['token']):
                raise ValueError('The agent is working on this image. Choose another image to edit.')
            if current and (canonical(current)==canonical(path) or
                            canonical(self.w.annotationBasePathForImage(current))==canonical(base)):
                raise ValueError('This image is open in the main window. Switch that image first.')
            if self.s.row_for(path)<0 or canonical(self.w.annotationBasePathForImage(path))!=canonical(base):
                raise ValueError('The image or label folder is no longer part of this project.')
            if (self._review_locked(path, base) or self._reserved_by_other_task(job, path, base)
                    or self.legacy_conflict(path, base)):
                raise ValueError('An image or its annotation is already reserved by another task.')
            before_replace = None
            if self.registry.get(job)['kind'] == 'rework':
                # Keep each subsequent human correction separate from the
                # immutable before/after pair written by the agent.
                def before_replace(target):
                    backup = row if row['state'] == 'pending' else dict(job=job + '-manual-' + uuid.uuid4().hex)
                    q.backup_label(backup, target, digest(target))
                    doc.before_replace = None
            doc = ReviewDocument(row, q.ctx, q.target(row), before_replace=before_replace)
        except Exception as error:
            if fallback:
                self.browse_frame(job, seq, check_review=False)
            run.page.review_hint.setText(self.s.tr_ui('Could not open review: {error}').format(
                error=self.s.tr_ui(str(error))))
            run.page.review_hint.show()
            return False
        classes = [name for name in self.w.labelSelectionOrder() if name in doc.classes]
        run.page.showReview(seq, doc, classes, self.w.labelShortcutMappings)
        self.s.sync_reservations(relocate=False)
        return True

    def review_saved(self, job, path, count):
        self.s.review_saved(path, count)
        run = self.runs.get(job)
        q = self.s.queue
        if run is None or q is None or run.page._review_row is None:
            return
        seq = run.page._review_row
        try:
            row = next(iter(q.frames(job, seq, seq + 1)), None)
            if row is None or row['image'] != path or row['state'] != 'pending':
                return
            q.finish(row, 'annotated' if count else 'empty', 'Saved manually in task page')
            meta = self.registry.get(job)
            if meta and meta['state'] in ('queued', 'paused', 'stopped') and q.head(job) is None:
                self.registry.complete(job, manual=True)
                self.notify_completed(meta['name'])
            changed = q.frames(job, seq, seq + 1)
            run.page.updateRows(changed, run.page._active_row, self.s.tr_ui)
            self.reservations_changed()
            self.render_status(job, run)
            self.refresh_menu()
        except (ValueError, sqlite3.Error) as error:
            self.warn(error)

    def summary(self, meta, owner=None, details=True):
        q = self.s.queue
        job = meta['task_id']
        result = q.summary(job, details=details)
        result.update(name=meta['name'], kind=meta['kind'], state=meta['state'],
                      worker=meta['worker'], owned=bool(owner and owner==meta['owner']),
                      active=meta['state']=='running', complete=meta['state']=='complete')
        if meta['kind'] == 'rework':
            result['rework_stats'] = q.rework_stats(job)
            result['unchanged'] = q.db.execute("""SELECT COUNT(*) FROM task_rework_frame_stats
                JOIN frame USING(job,seq) WHERE job=? AND modified=0 AND added=0 AND deleted=0
                AND state IN ('annotated','empty')""", (job,)).fetchone()[0]
        return result

    def list_tasks(self, owner):
        items=[]
        for meta in self.registry.list():
            item=self.summary(meta,owner,details=False)
            for key in ('review','protected_images'):
                item.pop(key,None)
            items.append(item)
        return self.s.content({'tasks':items})

    def claim(self, args, owner):
        if not owner:
            raise ValueError('Reconnect the current LabelImg2 MCP bridge to claim a task.')
        if self.s.active and self.s.legacy_owner==owner:
            raise ValueError('This agent already owns a running task')
        registry = self.registry
        job = args['task_id']
        meta = registry.get(job)
        if meta is None:
            raise ValueError('Use an exact task ID from list_tasks.')
        q = self.s.queue
        if meta['state']=='queued':
            config = q.job(job)
            rules = args.get('instructions', config['rules'])
            allowed = args.get('classes',json.loads(config['allowed']))
            pending = [r for r in q.frames(job) if r['state'] in ('pending','writing')]
            self.s.check_reservation([r['image'] for r in pending], allow_managed=True)
            q.validate_task(pending, rules, allowed)
        claimed = registry.claim(job,owner,args.get('worker_name','MCP'))
        if meta['state']=='queued':
            with q.db:
                q.db.execute('UPDATE job SET rules=?,allowed=? WHERE id=?',(rules,json.dumps(allowed),job))
        run = self._runtime(job)
        run.owner=owner
        run.responded()
        run.clock.start(job,q.load_timing(job))
        self.refresh_menu()
        return self.deliver(claimed, run)

    def dispatch(self, name, args, owner):
        job, token = args['task_id'], args.get('image_token')
        q = self.s.queue
        meta = self.registry.get(job)
        if meta is None:
            raise ValueError('Use an exact task ID from list_tasks.')
        existing=self.runs.get(job)
        if (name in SUBMISSION_TOOLS and meta['state']=='complete'
                and owner and existing and existing.owner==owner):
            # A lost acknowledgement of the last write is read-only on retry.
            if q.db.execute('SELECT 1 FROM frame WHERE job=? AND token=?',(job,token)).fetchone():
                return self.s.content(self.summary(meta,owner))
        self.registry.require_claim(job,owner)
        run = self._runtime(job)
        run.responded()
        if name=='current_task_image':
            return self.deliver(meta,run)
        row = q.db.execute('SELECT * FROM frame WHERE job=? AND token=?',(job,token)).fetchone()
        if row is None:
            raise ValueError('Wrong image token')
        if row['state'] not in ('pending','writing'):
            if name=='preview_box':
                raise ValueError('This image has already been processed')
            return self.deliver(meta,run)
        if self._review_locked(row['image'], row['base']):
            raise ValueError('This image is being edited manually. Wait for that edit to finish.')
        if (not run.issued or run.issued!=(token,args['image_revision'],row['stamp'])
                or self.s.row_for(row['image'])<0 or
                canonical(self.w.annotationBasePathForImage(row['image']))!=canonical(row['base'])):
            raise ValueError('Image, label destination or revision changed; recover current_task_image.')
        allowed = json.loads(q.job(job)['allowed'])
        if name=='preview_box':
            slot = args['box_id']
            if not 1<=slot<=2000:
                raise ValueError('box_id must be 1..2000')
            if (row['state']!='pending' or stamp(inside(row['image'],q.ctx['images']))!=row['stamp']
                    or not q.label_writable(row)):
                raise ValueError('Image or label changed; recover current_task_image.')
            label, points, _ = box_geometry(args['box'],row['w'],row['h'],q.ctx['classes'],allowed,q.ctx['format'])
            return self.s.content(dict(box_id=slot,preview_count=run.page.preview.showBox(slot,label,points),saved=False))
        boxes=args.get('boxes',[])
        if name=='patch_labels_and_next':
            count = q.submit_patch(job, token, args['operations'])
            saved = count is not None
        elif name=='edit_labels_and_next':
            count=q.submit_edit(job,token,args['mode'],boxes,args.get('class_ids'),args.get('class_names'))
            saved=count is not None
        elif name=='submit_and_next':
            saved=q.submit(job,token,args['outcome'],boxes,args.get('reason',''))
            count=len(boxes)
        else:
            raise ValueError('Unsupported managed task operation')
        if saved:
            units = len(boxes)
            if name == 'patch_labels_and_next':
                units = sum((q.rework_frame_stats(job, row['seq']) or {}).values())
            run.clock.record_submission(units)
            run.image_clock.record_submission(token)
            self.save_clock(job,run)
        run.page.preview.clearBoxes()
        run.issued=None
        index=self.s.row_for(row['image'])
        if args.get('outcome')=='review':
            self.s.mark_review(index)
        elif saved:
            self.w.fileModel.updateAnnotationCount(index,row['image'],count)
            self.w.fileModel.labelsChanged.emit()
            self.w.updateLabelStatistics()
        self.reservations_changed()
        return self.deliver(meta,run)

    def deliver(self, meta, run):
        q = self.s.queue
        job = meta['task_id']
        previous_head = q.head(job)
        row = q.next(job, blocked=lambda frame: self._review_locked(frame['image'], frame['base']))
        if previous_head is not None and (row is None or row['seq']!=previous_head['seq']):
            self.reservations_changed()
        if row is None:
            run.image_clock.pause()
            run.issued=None
            run.page.preview.setImage()
            head=q.head(job)
            if head is not None:
                self.render(job,run,end=head['seq'])
                result = dict(task_id=job, continuation_required=True)
                if self._review_locked(head['image'], head['base']):
                    result.update(manual_edit=True, message='This image is being edited manually. Wait for that edit to finish.')
                return self.s.content(result)
            self.registry.complete(job)
            self.notify_completed(meta['name'])
            self.pause_clock(job,run)
            self.render(job,run)
            self.reservations_changed()
            self.refresh_menu()
            return self.s.content(self.summary(self.registry.get(job),meta['owner']))
        path=row['image']
        if (self.s.row_for(path)<0 or canonical(self.w.annotationBasePathForImage(path))!=canonical(row['base'])):
            raise ValueError('Image list or label destination changed. Restore the project before continuing.')
        try:
            image,encoded,(width,height),signature=self.s.read_image(path)
        except ValueError as error:
            if str(error)!='Unreadable candidate image':
                raise
            q.finish(row,'review','unreadable image')
            run.image_clock.pause()
            self.s.mark_review(self.s.row_for(path))
            run.issued=None
            run.page.preview.setImage()
            self.render(job,run,end=row['seq']+1)
            self.reservations_changed()
            return self.s.content(dict(task_id=job,continuation_required=True))
        same=run.issued and run.issued[0]==row['token'] and run.issued[2]==signature
        revision=run.issued[1] if same else uuid.uuid4().hex
        if not same:
            run.page.preview.setImage(image,(width,height))
        self.render(job,run,current=row['seq'])
        q.issue(row,width,height,signature)
        run.issued=(row['token'],revision,signature)
        config=q.job(job)
        info=dict(task_id=job,image_token=row['token'],image_revision=revision,
                  name=meta['name'],kind=meta['kind'],image=self.s.relative(path),width=width,height=height,
                  preview_width=image.width(),preview_height=image.height(),
                  coordinates='original oriented pixels, x right, y down, clockwise degrees',
                  format=q.ctx['format'],classes=q.ctx['classes'],allowed=json.loads(config['allowed']),
                  instructions=config['rules'],remaining=q.summary(job,details=False)['remaining'])
        info.update(q.previous_annotations(row,width,height))
        if meta['kind']=='rework':
            info.update(rework_id=job, label_submission=(
                'Use patch_labels_and_next for individual changes, using box_id from previous_annotations. '
                'Send operations=[] for a checked, unchanged image.'))
        run.image_clock.issue(row['token'])
        return self.s.content(info,encoded)
