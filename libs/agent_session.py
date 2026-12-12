"""GUI-thread endpoint. The user grants access to one open project, never arbitrary paths."""
import base64
from collections import Counter
import json
import logging
import os
import re
import sqlite3
import sys
import uuid
from PyQt5.QtCore import (QBuffer, QIODevice, QItemSelectionModel, QLockFile,
                          QObject, Qt, QTimer)
from PyQt5.QtGui import QImageReader
from PyQt5.QtNetwork import QLocalServer
from PyQt5.QtWidgets import QAction, QApplication, QLabel, QMessageBox, QPushButton

from .agent_mcp import SUBMISSION_TOOLS, TOOLS, endpoint
from .agent_image_timing import AgentImageClock
from .agent_review import ReviewDocument
from .agent_task_registry import TaskRegistry
from .agent_tasks import (AgentQueue, AgentTaskClock, box_geometry, canonical, exists_label, inside,
                          project_image_name, stamp)
from .agent_window import AgentTaskWindow
from .managed_agent_tasks import ManagedAgentTasks
from .window_motion import menu_rect
from .constants import SETTING_FLAGGED_IMAGES
from .i18n import translate


class AgentSession(QObject):
    def __init__(self,window):
        super().__init__(window)
        self.w=window
        self.server=QLocalServer(self)
        self.server.setSocketOptions(QLocalServer.UserAccessOption)
        self.server.newConnection.connect(self.accept)
        self.queue=None
        self.active=None
        self.legacy_owner=None
        self.issued=None
        self.busy=False
        self.clients=set()
        self.lock=None
        self.rows={}
        self.staged={}
        self.staged_rework={}
        self.claimed=set()
        self.rendered_seq=0
        self.displayed_job=None
        self.window_state='Waiting for a task'
        self.window_progress=''
        self.action=QAction('Agent access (MCP)',window)
        self.action.setCheckable(True)
        self.action.triggered.connect(self.toggle)
        config=QAction('Copy MCP configuration',window)
        config.triggered.connect(self.copy_config)
        window.menus.settings.addSeparator()
        window.menus.settings.addAction(self.action)
        window.menus.settings.addAction(config)
        self.monitor_action=QAction('Agent Task Window',window)
        self.monitor_action.triggered.connect(self.show_monitor)
        window.menus.settings.addAction(self.monitor_action)
        self.monitor=AgentTaskWindow(window,self.stop_monitor_task)
        self.monitor.reviewRequested.connect(self.review_frame)
        self.monitor.reviewClosed.connect(lambda: self.sync_reservations(relocate=False))
        self.monitor.review.saved.connect(self.review_saved)
        self.monitor.setAttribute(Qt.WA_ShowWithoutActivating,True)
        self.task_clock = AgentTaskClock()
        self.image_clock = None
        self._legacy_rework_stats = None
        self.timing_timer = QTimer(self, interval=1000, timerType=Qt.CoarseTimer)
        self.timing_timer.timeout.connect(self.refresh_timing)
        self.monitor_button=QPushButton('Agent Task Window')
        self.monitor.motionAnchor=self.monitor_button
        self.monitor_button.clicked.connect(self.show_monitor)
        self.progress=QLabel()
        self.stop_button=QPushButton('Stop MCP')
        self.stop_button.clicked.connect(lambda: self.toggle(False))
        for widget in (self.monitor_button,self.progress,self.stop_button):
            window.statusBar().addPermanentWidget(widget)
            widget.hide()
        self.managed = ManagedAgentTasks(self)

    def tr_ui(self,text):
        return translate(text,self.w.languageManager.language)

    def refresh_timing(self):
        average_image = self.image_clock.average if self.image_clock is not None else None
        self.monitor.setTiming(self.task_clock.elapsed, self.task_clock.average, self.tr_ui,
                               average_image=average_image)
        self.monitor.setReworkStats(self._legacy_rework_stats, self.tr_ui)

    def checkpoint_timing(self):
        if self.queue is not None and self.task_clock.job is not None:
            try:
                self.queue.save_timing(self.task_clock.job, self.task_clock.snapshot())
            except sqlite3.Error:
                # Display-only statistics must not prevent saving labels or stopping a task.
                logging.getLogger(__name__).warning("Unable to save agent task timing", exc_info=True)

    def pause_timing(self):
        self.timing_timer.stop()
        if self.image_clock is not None:
            self.image_clock.pause()
        if self.task_clock.running:
            self.task_clock.pause()
            self.checkpoint_timing()

    def copy_config(self):
        if getattr(sys,'frozen',False):
            command=os.path.join(os.path.dirname(sys.executable),'LabelImg2MCP.exe')
            args=[]
        else:
            command=os.path.join(os.path.dirname(sys.executable),'python.exe') if os.name=='nt' else sys.executable
            args=[os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),'labelimg_mcp.py')]
        config={'mcpServers':{'labelimg2':{'command':command,'args':args}}}
        QApplication.clipboard().setText(json.dumps(config,ensure_ascii=False,indent=2))
        self.w.status(self.tr_ui('MCP configuration copied'))

    def context(self):
        w=self.w
        if not w.dirname or not w.defaultSaveDir or not w.predefinedClasses:
            raise ValueError('Open an image folder, annotation folder and class preset first.')
        classes=list(w.predefinedClasses)
        if len(set(classes))!=len(classes):
            raise ValueError('Ambiguous duplicate entries in the class preset')
        preset=w.classFilePath or ''
        return dict(images=canonical(w.dirname),labels=canonical(w.defaultSaveDir),
                    classes=classes,format=w.annotationFormat,preset=preset,
                    preset_revision=stamp(preset) if os.path.isfile(preset) else None)

    def toggle(self,on):
        if not on:
            if not self.monitor.closeReview() or not self.managed.close_reviews():
                self.action.setChecked(self.queue is not None)
                return
            self.stop()
            return
        try:
            ctx=self.context()
            prompt=self.tr_ui('Allow the connected agent to read images and save new labels in this project? Images may be sent to its model provider.')
            if QMessageBox.question(self.w,'MCP',prompt+'\n\n'+ctx['images']+'\n'+ctx['labels'],
                                    QMessageBox.Yes|QMessageBox.No,QMessageBox.No)!=QMessageBox.Yes:
                self.stop()
                return
            self.enable(ctx)
        except Exception as exc:
            self.stop()
            QMessageBox.warning(self.w,'MCP',str(exc))

    def task_database_path(self):
        root=os.environ.get('LOCALAPPDATA') or os.path.expanduser('~/.local/share')
        return os.path.join(root,'LabelImg2Custom','agent','tasks.sqlite3')

    def enable(self,ctx):
        db_path=self.task_database_path()
        folder=os.path.dirname(db_path)
        os.makedirs(folder,exist_ok=True)
        self.lock=QLockFile(os.path.join(folder,'agent.lock'))
        self.lock.setStaleLockTime(0)
        if not self.lock.tryLock(0):
            raise ValueError('Another LabelImg2 window is already sharing a project.')
        try:
            current = self.w.filePath
            if current:
                image = canonical(current)
                base = canonical(self.w.annotationBasePathForImage(current))
                _, reservations = TaskRegistry.ui_snapshot(ctx, path=db_path)
                if any(canonical(entry['image']) == image or canonical(entry['base']) == base
                       for entry in reservations):
                    self.check_reservation([current], allow_managed=True)
        except Exception:
            self.lock.unlock()
            raise
        if not self.server.listen(endpoint()):
            self.lock.unlock()
            raise ValueError('Unable to open the local MCP endpoint.')
        self.queue=AgentQueue(db_path,ctx)
        self.managed.attach()
        self.sync_reservations(relocate=True)
        self.action.setChecked(True)
        self.progress.setText('MCP ✓')
        self.progress.show()
        self.stop_button.show()
        self.monitor_button.show()
        self.task_clock.reset()
        self.image_clock = None
        self._legacy_rework_stats = None
        self.update_monitor('Waiting for a task')

    def stop(self):
        self.managed.detach()
        self.stop_task()
        self.monitor.hide()
        self.server.close()
        for sock in list(self.clients):
            sock.abort()
        if self.queue:
            self.queue.db.close()
        if self.lock and self.lock.isLocked():
            self.lock.unlock()
        self.lock=None
        self.queue=self.active=self.issued=None
        self.rows={}
        self.action.setChecked(False)
        self.progress.hide()
        self.stop_button.hide()
        self.monitor_button.hide()
        self.managed.refresh_menu()

    def update_monitor(self,state=None,progress=None):
        if state:
            self.window_state=state
            self.window_progress=''
        if progress is not None:
            self.window_progress=progress
        progress=self.window_progress
        title=self.tr_ui('Agent Task Window')
        self.monitor.setWindowTitle(title)
        self.monitor.collapse.setText(self.tr_ui('Collapse'))
        self.monitor.stop.setText(self.tr_ui('Stop Agent Task'))
        self.monitor.stop.setEnabled(bool(self.active or self.staged))
        self.monitor.review.translate(self.tr_ui)
        self.monitor.title.setText(self.tr_ui(self.window_state)+(' · '+progress if progress else ''))
        self.monitor_button.setText(title+(' · '+progress if progress else ''))
        self.refresh_timing()

    def show_monitor(self):
        if not (self.active or self.staged) and self.managed.refresh_menu():
            self.managed.tabs.task_menu_button.showMenu()
            return
        self.update_monitor()
        if not self.monitor.isVisible():
            # Capture the entry now; the QAction sender is no longer active
            # by the time a later click closes the task window.
            if self.sender() is self.monitor_action:
                self.monitor.motionAnchor=lambda:menu_rect(self.w,self.w.menus.settings)
            else:
                self.monitor.motionAnchor=self.monitor_button
        self.monitor.showAnimated()

    @property
    def has_reservations(self):
        return bool(self.staged or self.active or self.monitor.review.doc or self.managed.locked_paths())

    def sync_reservations(self, relocate=True):
        model=self.w.fileModel
        paths=self.claimed | set(self.staged) | self.managed.locked_paths()
        review=self.monitor.review.doc
        if review is not None:
            paths.add(review.path)
        model.setAgentLockedPaths(paths,self.tr_ui('Reserved for agent task'))
        if not relocate or not model.isAgentLockedPath(self.w.filePath):
            return
        row=self.w.currentImageFileModelIndex().row()
        next_index=self.w.availableFileIndex(max(row,0),1)
        if not next_index.isValid():
            next_index=self.w.availableFileIndex(row,-1)
        with self.w.restoringFileRow():
            self.w.filesm.clear()
            self.w.filesm.setCurrentIndex(next_index,QItemSelectionModel.ClearAndSelect)
        if next_index.isValid():
            self.w.loadFile(model.data(next_index,Qt.EditRole))
            self.w.centerFileListIndex(next_index)
            self.w.statFile.setText('%d/%d' % (next_index.row()+1,model.rowCount()))
        else:
            self.w.resetState()
            self.w.canvas.setEnabled(False)
            self.w.toggleActions(False)
            self.w.statFile.clear()

    def stop_monitor_task(self):
        # A review owns its own edit reservation, separate from the active
        # agent image. Close it explicitly when the human stops the old monitor.
        if self.monitor.closeReview():
            self.stop_task()

    def stop_task(self):
        if self.active and self.queue:
            self.update_task_rows(None)
        self.pause_timing()
        had_work=bool(self.active or self.staged)
        self.active=self.issued=self.legacy_owner=None
        self.claimed.clear()
        self.staged.clear()
        self.staged_rework.clear()
        self.monitor.preview.setImage()
        self.sync_reservations(relocate=False)
        if had_work:
            self.update_monitor('Task stopped; images released')
            self.progress.setText('MCP ✓')

    def review_frame(self, seq):
        q = self.queue
        if q is None or self.displayed_job is None:
            return
        frame = next(iter(q.frames(self.displayed_job, seq, seq + 1)), None)
        if frame is None or frame['state'] not in self.monitor.REVIEWABLE_STATES:
            return
        path = frame['image']
        editor = self.monitor.review
        if editor.doc is not None and editor.doc.path == path:
            return
        try:
            target = q.target(frame)
            if (self.row_for(path) < 0 or
                    canonical(self.w.annotationBasePathForImage(path)) != canonical(frame['base'])):
                raise ValueError('The image or label folder is no longer part of this project.')
            if self.managed.locked(path, frame['base']):
                raise ValueError('An image or its annotation is already reserved by another task.')
            if (self.w.filePath and
                    (canonical(self.w.filePath) == canonical(path) or
                     canonical(self.w.annotationBasePathForImage(self.w.filePath)) ==
                     canonical(frame['base']))):
                raise ValueError(self.tr_ui('This image is open in the main window. Switch that image first.'))
            doc = ReviewDocument(frame, q.ctx, target)
        except Exception as error:
            self.monitor.review_hint.setText(
                self.tr_ui('Could not open review: {error}').format(error=error))
            self.monitor.review_hint.show()
            return
        if not editor.can_leave():
            return
        classes = [name for name in self.w.labelSelectionOrder() if name in doc.classes]
        self.monitor.showReview(seq, doc, classes, self.w.labelShortcutMappings)
        self.sync_reservations(relocate=False)

    def review_saved(self, path, count):
        row = self.row_for(path)
        if row >= 0:
            self.w.fileModel.updateAnnotationCount(row, path, count)
            self.w.fileModel.labelsChanged.emit()
            self.w.updateLabelStatistics()

    def stage_selection(self, paths, rework=False):
        try:
            if self.monitor.review.doc is not None:
                raise ValueError(self.tr_ui('Return to live preview before starting another task.'))
            if self.w.autoAnnotationThread is not None or self.active:
                raise ValueError(self.tr_ui('Finish the running task before adding another batch.'))
            if not self.queue:
                self.toggle(True)
            if not self.queue:
                return
            if self.staged and bool(self.staged_rework) != rework:
                raise ValueError(self.tr_ui('Cannot mix normal tasks and rework in the staged list.'))
            entries=self.entries(paths)
            guards={}
            if rework:
                for path, base in entries:
                    guard = self.queue.manual_rework_guard(path, base)
                    if guard is not None:
                        guards[path] = guard
                available = [(path,base) for path,base in entries if path in guards]
                if not available:
                    raise ValueError(self.tr_ui('No unambiguous existing labels in the project format.'))
            else:
                available=[(path,base) for path,base in entries if not exists_label(base)]
                if not available:
                    raise ValueError(self.tr_ui(
                        'No images added. To edit existing labels, choose “Stage for rework” from the image menu.'))
            self.check_reservation(path for path,_ in available)
            self.staged.update(available)
            self.staged_rework.update(guards)
            self.task_clock.reset()
            self.image_clock = None
            self._legacy_rework_stats = {} if rework else None
            self.displayed_job=None
            self.monitor.setFiles(self.relative(path) for path in self.staged)
            self.sync_reservations()
            self.update_monitor('Rework images staged' if rework else 'Waiting for the agent',
                                str(len(self.staged)))
            self.show_monitor()
            skipped = len(entries) - len(available)
            if skipped:
                self.w.status(self.tr_ui('Added {added} image(s); skipped {skipped} for this task mode.')
                              .format(added=len(available), skipped=skipped))
        except (ValueError,OSError) as exc:
            QMessageBox.warning(self.w,self.tr_ui('Agent Task Window'),str(exc))

    def accept(self):
        while self.server.hasPendingConnections():
            sock=self.server.nextPendingConnection()
            self.clients.add(sock)
            sock.setReadBufferSize(1024*1024+1)
            timer=QTimer(sock)
            timer.setSingleShot(True)
            timer.timeout.connect(sock.abort)
            timer.start(65000)
            sock.disconnected.connect(lambda s=sock: self.clients.discard(s))
            sock.disconnected.connect(sock.deleteLater)
            sock.readyRead.connect(lambda s=sock:self.read_request(s))
            self.read_request(sock)

    def read_request(self,sock):
        if sock.bytesAvailable()>1024*1024:
            sock.abort()
            return
        if not sock.canReadLine() or sock.property('used'):
            return
        sock.setProperty('used',True)
        try:
            packet=json.loads(bytes(sock.readLine()))
            if not isinstance(packet,list) or len(packet) not in (2,3):
                raise ValueError('Invalid MCP message')
            name,args=packet[:2]
            owner=packet[2] if len(packet)==3 else None
            if owner is not None and (not isinstance(owner,str) or not re.fullmatch(r'[0-9a-f]{32}',owner)):
                raise ValueError('Invalid MCP bridge identifier')
            if self.busy:
                raise ValueError('LabelImg2 is busy; finish the open dialog and retry')
            self.busy=True
            try:
                answer={'content':self.dispatch(name,args,owner)}
            finally:
                self.busy=False
        except Exception as exc:
            answer={'error':str(exc)}
        if sock in self.clients:
            sock.write(json.dumps(answer,ensure_ascii=True).encode()+b'\n')
            sock.disconnectFromServer()

    def row_for(self,path):
        model=self.w.fileModel
        row=self.rows.get(path,-1)
        if row<0 or model.index(row).data(Qt.EditRole)!=path:
            self.rows={p:i for i,p in enumerate(model.stringList())}
            row=self.rows.get(path,-1)
        return row

    def relative(self,path):
        return project_image_name(path,self.w.dirname)

    def catalog(self):
        images={}
        for path in self.w.fileModel.stringList():
            try:
                images[self.relative(path)]=path
            except (ValueError,OSError):
                continue
        return images

    def candidate(self,name,catalog):
        path=catalog.get(name.replace('\\','/'))
        if not path:
            raise ValueError('Use an exact project-relative image path from list_images')
        return inside(path,self.queue.ctx['images'])

    def entries(self,paths):
        # Check the image and label root, and refuse filenames that share a
        # label destination. Keep selection order and remove exact duplicates.
        all_paths=self.w.fileModel.stringList()
        known=set(all_paths)
        stems=Counter(os.path.normcase(os.path.splitext(p)[0]) for p in all_paths)
        seen_images,seen_bases=set(),set()
        result=[]
        for path in dict.fromkeys(paths):
            if path not in known:
                raise ValueError('The selected image is no longer in the project')
            image=canonical(inside(path,self.queue.ctx['images']))
            base=inside(self.w.annotationBasePathForImage(path),self.queue.ctx['labels'])
            key=canonical(base)
            if stems[os.path.normcase(os.path.splitext(path)[0])]>1 or key in seen_bases or image in seen_images:
                raise ValueError('Ambiguous image or label destination: '+self.relative(path))
            seen_images.add(image)
            seen_bases.add(key)
            result.append((path,base))
        return result

    def check_reservation(self, paths, *, allow_managed=False):
        w=self.w
        paths=list(paths)
        if w.autoAnnotationThread is not None:
            raise ValueError('Finish the local model job before starting an agent task')
        if not allow_managed and self.managed.locked_paths() and any(
                self.managed.locked(p,w.annotationBasePathForImage(p)) for p in paths):
            raise ValueError('An image or its annotation is already reserved by another task.')
        current_base=canonical(w.annotationBasePathForImage(w.filePath)) if w.filePath else None
        if current_base and any(w.fileModel._pathKey(p)==w.fileModel._pathKey(w.filePath) or
                                canonical(w.annotationBasePathForImage(p))==current_base for p in paths):
            if (w.dirty or w._labelEditorActive or w.canvas.current is not None or
                    w.playing or QApplication.mouseButtons() & Qt.LeftButton or QApplication.activeModalWidget()):
                raise ValueError('Finish and save the manual edit of the image you want to reserve')

    def list_images(self,args):
        folder=args.get('folder','').replace('\\','/').rstrip('/')
        if (folder.startswith('/') or ':' in folder or
                any(p in ('.','..','') for p in folder.split('/') if folder)):
            raise ValueError('Use a project-relative folder')
        match=args.get('contains','').casefold()
        paths=list(self.staged) if args.get('staged_only') else self.w.fileModel.stringList()
        offset=args.get('offset',0)
        limit=args.get('limit',100)
        if not 0<=offset or not 1<=limit<=200:
            raise ValueError('Invalid offset or limit (1..200)')
        items=[]
        cursor=min(offset,len(paths))
        end=min(cursor+600,len(paths))
        while cursor<end and len(items)<limit:
            path=paths[cursor]
            cursor+=1
            try:
                name=self.relative(path)
            except (ValueError,OSError):
                continue
            if folder and not name.casefold().startswith(folder.casefold()+'/'):
                continue
            if match and match not in os.path.basename(name).casefold():
                continue
            try:
                inside(path,self.queue.ctx['images'])
                base=inside(self.w.annotationBasePathForImage(path),self.queue.ctx['labels'])
            except (ValueError,OSError):
                continue
            annotated=exists_label(base)
            if annotated and args.get('unlabeled_only'):
                continue
            items.append(dict(image=name,has_label=annotated,reserved=self.w.fileModel.isAgentLockedPath(path),
                              staged=path in self.staged))
        return self.content(dict(images=items,next_offset=cursor if cursor<len(paths) else None))

    def initiate(self,args):
        q=self.queue
        resume=args.get('resume_task_id')
        if self.monitor.review.doc is not None and (not resume or resume != self.displayed_job):
            raise ValueError(self.tr_ui('Return to live preview before starting another task.'))
        if 'resume_task_id' in args:
            if not resume or len(args)!=1:
                raise ValueError('Resume with resume_task_id alone')
            if self.active and self.active!=resume:
                raise ValueError('A different task is running')
            if self.staged:
                raise ValueError('Start or clear the staged selection before resuming a saved task')
            q.job(resume)
            frames=list(q.frames(resume))
            self.entries([r['image'] for r in frames if r['state'] in ('pending','writing')])
            for r in frames:
                if (r['state'] in ('pending','writing') and
                        canonical(self.w.annotationBasePathForImage(r['image']))!=canonical(r['base'])):
                    raise ValueError('Label destination changed; restore the original project before resuming')
            claimed=set(self.claimed) if self.active else {
                r['image'] for r in frames
                if r['state'] in ('pending','writing') and q.label_writable(r)}
            self.check_reservation(claimed)
            self.active=resume
        else:
            if self.active:
                raise ValueError('A task is running. Use task_status or resume_task_id for that task')
            modes=set(args) & {'count','all_remaining','images','use_staged'}
            if len(modes)!=1:
                raise ValueError('Specify one of images, use_staged, count, or all_remaining')
            staged=args.get('use_staged') is True
            if self.staged and not staged:
                raise ValueError('Start or clear the staged selection first (use_staged:true)')
            if staged and self.staged_rework:
                return self.request_rework(args)
            if staged:
                paths=list(self.staged)
            elif 'images' in modes:
                names=args['images']
                if not 1<=len(names)<=10000 or any(not isinstance(p,str) for p in names):
                    raise ValueError('Supply 1..10000 project-relative image paths')
                catalog=self.catalog()
                paths=[self.candidate(p,catalog) for p in names]
            else:
                paths=self.w.fileModel.stringList()
                if self.w.filePath not in paths:
                    raise ValueError('Select the first image or supply an explicit list of images')
                first=paths.index(self.w.filePath)
                count=args.get('count')
                if count is not None and count<1 or 'all_remaining' in modes and args['all_remaining'] is not True:
                    raise ValueError('Supply a positive count or all_remaining:true')
                paths=paths[first:first+count if count is not None else None]
            entries=self.entries(paths)
            claimed={path for path,base in entries if not exists_label(base)}
            self.check_reservation(claimed)
            self.active=q.create(entries,args.get('instructions'),args.get('classes',q.ctx['classes']))
            frames=list(q.frames(self.active))
            self.staged.clear()
        return self.begin_active_task(frames, claimed, show=not resume)

    def begin_active_task(self, frames, claimed, show):
        self.task_clock.start(self.active, self.queue.load_timing(self.active))
        if self.image_clock is None or self.image_clock.job != self.active:
            self.image_clock = AgentImageClock(self.queue, self.active)
        self._legacy_rework_stats = None
        if not self.timing_timer.isActive():
            self.timing_timer.start()
        self.claimed=claimed
        self.issued=None
        self.rendered_seq=0
        if self.displayed_job != self.active:
            self.monitor.setFiles(self.relative(r['image']) for r in frames)
            self.displayed_job=self.active
        self.sync_reservations()
        self.update_monitor('Agent annotation in progress')
        if show and not self.monitor.isVisible():
            self.monitor.motionAnchor=self.monitor_button
            self.monitor.present()
        return self.deliver()

    def request_rework(self, args):
        if self.monitor.review.doc is not None:
            raise ValueError(self.tr_ui('Return to live preview before starting another task.'))
        q = self.queue
        source = args.get('task_id')
        manual = args.get('use_staged') is True
        if manual == bool(source):
            raise ValueError('Specify task_id or use_staged:true, not both.')
        if manual:
            if (self.active or not self.staged_rework or
                    any(key in args for key in ('scope','images'))):
                raise ValueError('Use only the images the human added to the rework list.')
            frames = [dict(image=path, base=self.staged[path]) for path in self.staged_rework]
            guards = list(self.staged_rework.values())
        else:
            if self.staged or (self.active and source != self.active):
                raise ValueError('Finish or stop the other task and clear staged images first.')
            frames, guards = self.rework_source_frames(q, source, args)
        classes = args.get('classes', q.ctx['classes'])
        entries = self.entries([r['image'] for r in frames])
        if any(canonical(base) != canonical(r['base']) for (_, base), r in zip(entries, frames)):
            raise ValueError('Label destination changed; restore the original project first.')
        claimed = {path for (path, base), guard in zip(entries, guards)
                   if guard is not None or not exists_label(base)}
        self.check_reservation(claimed)
        replacement = q.create(entries, args['instructions'], classes,
                               source_job=source, guards=guards)
        self.stop_task()
        self.active = replacement
        return self.begin_active_task(list(q.frames(replacement)), claimed, show=True)

    def rework_source_frames(self, q, source, args):
        q.job(source)
        scope = args.get('scope', 'completed')
        if scope not in ('completed','all') or ('scope' in args and 'images' in args):
            raise ValueError('Specify scope=completed, scope=all, or exact images.')
        completed = ('annotated', 'empty', 'review')
        names = args.get('images')
        if names is not None:
            if (not 1 <= len(names) <= 10000 or
                    any(type(name) is not str for name in names) or
                    len(set(names)) != len(names)):
                raise ValueError('Supply 1..10000 distinct exact paths from the original task.')
            rows = {self.relative(r['image']): r for r in q.frames(source) if r['state'] != 'skipped'}
            if any(name not in rows for name in names):
                raise ValueError('Every requested image must belong to the task and not have been skipped.')
            frames = [rows[name] for name in names]
        else:
            frames = [r for r in q.frames(source) if
                      r['state'] != 'skipped' and (scope == 'all' or r['state'] in completed)]
        guards = [(r['expected'] or '', r['stamp'] or '') if r['state'] in ('annotated','empty')
                  else None for r in frames]
        return frames, guards

    def start_rework(self, args):
        # Compatibility for clients that still call the old second tool.
        job = args['rework_id']
        if not job or job != self.active or 'rework_id' not in self.queue.summary(job, details=False):
            raise ValueError('Rework is not active. Check task_status; a stopped task must not restart automatically.')
        return self.deliver()

    def dispatch(self,name,args,owner=None):
        if name=='_disconnect_managed_worker' and owner and args=={}:
            self.managed.disconnect(owner)
            if self.active and self.legacy_owner==owner:
                self.stop_task()
            return self.content({'disconnected':True})
        if name not in TOOLS or not isinstance(args,dict):
            raise ValueError('Unsupported MCP request')
        q=self.queue
        if not q or self.context()!=q.ctx:
            raise ValueError('Project, class preset or output format changed. Re-enable MCP for this project.')
        self.check_args(name,args)
        managed=self.managed
        registry=managed.attach()
        if name=='list_tasks':
            return managed.list_tasks(owner)
        if name=='claim_task':
            return managed.claim(args,owner)
        if name=='current_task_image':
            return managed.dispatch(name,args,owner)
        meta=registry.get(args['task_id']) if args.get('task_id') else None
        if name=='task_status':
            meta=meta or (registry.owned(owner) if not args.get('task_id') else None)
            if meta:
                info=managed.summary(meta,owner)
                info.update(classes=q.ctx['classes'],format=q.ctx['format'])
                return self.content(info)
            job=args.get('task_id') or self.active or q.latest()
            info=q.summary(job) if job else {}
            if 'rework_id' in info:
                info['rework_stats'] = q.rework_stats(job)
            queued=[task for task in registry.list() if task['state']=='queued']
            ready=sum(q.summary(task['task_id'],details=False)['remaining'] for task in queued)
            info.update(classes=q.ctx['classes'],format=q.ctx['format'],active=bool(job and job==self.active),
                        staged_count=len(self.staged) if self.staged else ready,
                        staged_mode='rework' if self.staged_rework else 'annotation' if self.staged
                        else queued[0]['kind'] if len(queued)==1 else None)
            return self.content(info)
        if meta and (name == 'preview_box' or name in SUBMISSION_TOOLS):
            return managed.dispatch(name,args,owner)
        if name=='start_task' and args.get('resume_task_id') and registry.get(args['resume_task_id']):
            if len(args)!=1:
                raise ValueError('Resume with resume_task_id alone')
            return managed.dispatch('current_task_image',{'task_id':args['resume_task_id']},owner)
        if (name in ('start_task','request_rework') and args.get('use_staged') is True
                and not self.staged):
            queued=[task for task in registry.list() if task['state']=='queued']
            if name=='request_rework':
                queued=[task for task in queued if task['kind']=='rework']
            if len(queued)>1:
                raise ValueError('Several tasks are waiting. Use list_tasks and claim_task with the assigned task ID.')
            if len(queued)==1:
                if set(args)-{'use_staged','instructions','classes'}:
                    raise ValueError('Use list_tasks and claim_task to choose a managed task.')
                claim={key:args[key] for key in ('instructions','classes') if key in args}
                claim['task_id']=queued[0]['task_id']
                return managed.claim(claim,owner)
        if name=='list_images':
            return self.list_images(args)
        if name=='inspect_image':
            path=self.candidate(args['image'],self.catalog())
            image,encoded,(w,h),_=self.read_image(path)
            return self.content(dict(image=self.relative(path),width=w,height=h,
                                     preview_width=image.width(),preview_height=image.height()),encoded)
        if name=='request_rework':
            if registry.owned(owner) or (self.active and self.legacy_owner and owner!=self.legacy_owner):
                raise ValueError('This agent cannot replace another running task.')
            if meta and meta['state'] in ('queued','running','paused'):
                raise ValueError('Finish or stop the source task before starting its rework.')
            result=self.request_rework(args)
            self.legacy_owner=owner if self.active else None
            return result
        if name=='start_rework':
            if registry.get(args['rework_id']):
                return managed.dispatch('current_task_image',{'task_id':args['rework_id']},owner)
            if self.legacy_owner and owner!=self.legacy_owner:
                raise ValueError('This agent does not own the running task')
            return self.start_rework(args)
        if name=='start_task':
            if registry.owned(owner) or (self.active and self.legacy_owner and owner!=self.legacy_owner):
                raise ValueError('This agent cannot start or resume another running task.')
            result=self.initiate(args)
            self.legacy_owner=owner if self.active else None
            return result
        job=args['task_id']
        preview = name == 'preview_box'
        if not preview and job and not self.active:
            last=q.summary(job)
            if not last['remaining'] and q.db.execute('SELECT 1 FROM frame WHERE job=? AND token=?',
                    (job,args['image_token'])).fetchone():
                return self.content(dict(last,complete=True))
        if self.active!=job or not job:
            raise ValueError('Task is inactive. Check task_status and explicitly resume.')
        if self.legacy_owner and owner!=self.legacy_owner:
            raise ValueError('This agent does not own the running task')
        token=args['image_token']
        r=q.db.execute('SELECT * FROM frame WHERE job=? AND token=?',(job,token)).fetchone()
        if not r:
            raise ValueError('Wrong image token')
        if r['state'] not in ('pending','writing'):
            if preview:
                raise ValueError('This image has already been processed')
            return self.deliver()  # duplicate after a lost response
        if (not self.issued or self.issued[:3]!=(job,token,args['image_revision'])
                or self.issued[3]!=r['stamp'] or self.row_for(r['image'])<0 or
                canonical(self.w.annotationBasePathForImage(r['image']))!=canonical(r['base'])):
            raise ValueError('Image, label destination or revision changed; resume task to obtain the image again')
        if preview:
            slot = args['box_id']
            if not 1 <= slot <= 2000:
                raise ValueError('box_id must be 1..2000')
            if (r['state'] != 'pending' or stamp(inside(r['image'],q.ctx['images'])) != r['stamp']
                    or not q.label_writable(r)):
                raise ValueError('Image or label changed; resume the task')
            label, points, _ = box_geometry(args['box'], r['w'], r['h'], q.ctx['classes'],
                                            json.loads(q.job(job)['allowed']), q.ctx['format'])
            count = self.monitor.preview.showBox(slot,label,points)
            return self.content(dict(box_id=slot, preview_count=count, saved=False))
        boxes=args.get('boxes',[])
        if name == 'patch_labels_and_next':
            count = q.submit_patch(job, token, args['operations'])
            saved = count is not None
        elif name == 'edit_labels_and_next':
            count=q.submit_edit(job,token,args['mode'],boxes,args.get('class_ids'),args.get('class_names'))
            saved=count is not None
        else:
            saved=q.submit(job,token,args['outcome'],boxes,args.get('reason',''))
            count=len(boxes)
        if saved:
            units = len(boxes)
            if name == 'patch_labels_and_next':
                units = sum((q.rework_frame_stats(job, r['seq']) or {}).values())
            self.task_clock.record_submission(units)
            if self.image_clock is not None:
                self.image_clock.record_submission(token)
            self.checkpoint_timing()
        self.monitor.preview.clearBoxes()
        self.issued=None
        row=self.row_for(r['image'])
        if args.get('outcome')=='review':
            self.mark_review(row)
        elif saved:
            self.w.fileModel.updateAnnotationCount(row,r['image'],count)
            self.w.fileModel.labelsChanged.emit()
            self.w.updateLabelStatistics()
        return self.deliver()

    def mark_review(self,row):
        if row>=0:
            w=self.w
            w.fileModel.setFlagged(w.fileModel.index(row),True)
            w.settings[SETTING_FLAGGED_IMAGES]=w.fileModel.flaggedPaths()
            w.settings.save()

    @staticmethod
    def check_args(name,args):
        schema=TOOLS[name][1]
        if set(args)-schema['properties'].keys() or set(schema['required'])-args.keys():
            raise ValueError('Unknown or missing arguments')
        types={'string':str,'array':list,'integer':int,'boolean':bool,'object':dict}
        for key,value in args.items():
            definition=schema['properties'][key]
            if 'type' in definition and type(value) is not types[definition['type']]:
                raise ValueError('Invalid type for '+key)

    @staticmethod
    def content(info,image=None):
        blocks=[dict(type='text',text=json.dumps(info,ensure_ascii=False))]
        if image is not None:
            blocks.append(dict(type='image',mimeType='image/jpeg',data=image))
        return blocks

    def update_task_rows(self, active_seq, end=None):
        if end is None:
            end=active_seq if active_seq is not None else 2147483647
        rows=list(self.queue.frames(self.active,self.rendered_seq,end))
        self.monitor.updateRows(rows,active_seq,self.tr_ui)
        self.rendered_seq=end

    def read_image(self,path):
        path=inside(path,self.queue.ctx['images'])
        signature=stamp(path)
        reader=QImageReader(path)
        reader.setAutoTransform(True)
        image=reader.read()
        if image.isNull():
            raise ValueError('Unreadable candidate image')
        size=image.width(),image.height()
        if max(size)>1600:
            image=image.scaled(1600,1600,Qt.KeepAspectRatio,Qt.SmoothTransformation)
        buffer=QBuffer()
        buffer.open(QIODevice.WriteOnly)
        if not image.save(buffer,'JPEG',88) or signature!=stamp(path):
            raise ValueError('Image changed or preview encoding failed; try again')
        return image,base64.b64encode(bytes(buffer.data())).decode('ascii'),size,signature

    def deliver(self):
        q=self.queue
        job=self.active
        r=q.next(job)
        summary=q.summary(job,details=False)
        progress='%d/%d' % (summary['total']-summary['remaining'],summary['total'])
        self.progress.setText('MCP: '+progress)
        reworking='rework_id' in summary
        self._legacy_rework_stats = q.rework_stats(job) if reworking else None
        if reworking:
            summary['rework_stats'] = self._legacy_rework_stats
        self.update_monitor('Agent rework in progress' if reworking else 'Agent annotation in progress',progress)
        if r is None:
            self.pause_timing()
            if summary['remaining']:
                self.update_task_rows(None, q.head(job)['seq'])
                summary['continuation_required']=True
            else:
                summary['complete']=True
                self.update_task_rows(None)
                self.active=self.issued=self.legacy_owner=None
                self.claimed.clear()
                self.monitor.preview.setImage()
                self.sync_reservations(relocate=False)
                self.update_monitor('Agent task completed',progress)
            self.refresh_timing()
            return self.content(summary)
        path=r['image']
        row=self.row_for(path)
        if row<0 or canonical(self.w.annotationBasePathForImage(path))!=canonical(r['base']):
            raise ValueError('Image list or label destination changed. Restore the project before resuming.')
        if not self.w.fileModel.isAgentLockedPath(path):
            # A previously labeled image might have lost its sidecar after the
            # task began. Recheck it before allowing the agent to own it.
            self.check_reservation([path])
            self.claimed.add(path)
            self.sync_reservations()
        try:
            image,encoded,(width,height),signature=self.read_image(path)
        except ValueError as exc:
            if str(exc)!='Unreadable candidate image':
                raise
            q.finish(r,'review','unreadable image')
            self.mark_review(row)
            self.update_task_rows(None, r['seq']+1)
            self.pause_timing()
            self.refresh_timing()
            return self.content(dict(task_id=job,continuation_required=True))
        same_image=(self.issued and self.issued[:2]==(job,r['token']) and self.issued[3]==signature)
        previous=q.previous_annotations(r,width,height)
        revision=self.issued[2] if same_image else uuid.uuid4().hex
        if not same_image:
            self.monitor.preview.setImage(image,(width,height))
        self.update_task_rows(r['seq'])
        q.issue(r,width,height,signature)
        self.issued=(job,r['token'],revision,signature)
        if self.image_clock is not None:
            self.image_clock.issue(r['token'])
        task=q.job(job)
        info=dict(task_id=job,image_token=r['token'],image_revision=revision,
                  image=self.relative(path),width=width,height=height,
                  preview_width=image.width(),preview_height=image.height(),
                  coordinates='original oriented pixels, x right, y down, clockwise degrees',
                  live_preview='Only if the user enables live previews, call preview_box for each target. '
                               'Previews do not save boxes.',
                  format=q.ctx['format'],classes=q.ctx['classes'],allowed=json.loads(task['allowed']),
                  instructions=task['rules'],remaining=summary['remaining'])
        info.update(previous)
        if previous:
            info['label_submission'] = ('Use patch_labels_and_next for individual edits, or submit_and_next '
                                        'with all final boxes only for full replacement. Use review if unsure.')
        if reworking:
            info.update(rework_id=summary['rework_id'],source_task_id=summary['source_task_id'])
        return self.content(info,encoded)
