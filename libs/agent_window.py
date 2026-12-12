"""Non-modal task monitor and isolated editor for already processed frames."""
from PyQt5.QtCore import QEvent, QPointF, QRect, QRectF, QSize, Qt, QTimer, pyqtSignal
from PyQt5.QtGui import QColor, QGuiApplication, QPainter, QPen, QPolygonF
from PyQt5.QtWidgets import (QAbstractScrollArea, QHBoxLayout, QLabel, QListWidget,
                             QPushButton, QSizePolicy, QSplitter, QStackedWidget,
                             QVBoxLayout, QWidget)
from .agent_review import AgentReviewEditor
from .ui_geometry import (available_screen_geometry, reachable_window_title, recover_window_frame,
                          screen_work_areas, squashed_task_window)
from .window_motion import MotionDialog
from .label_layout import LabelLayout
from .workspace_theme import colors, outline_color, draw_shadow, ui_font
from .windows_window_placement import windows_window_placement


def format_duration(seconds, tenths=False):
    total, tenth = divmod(round(seconds * 10) if tenths else int(seconds) * 10, 10)
    hours, remainder = divmod(total, 3600)
    minutes, seconds = divmod(remainder, 60)
    text = '%02d:%02d:%02d' % (hours, minutes, seconds)
    return '%s.%d' % (text, tenth) if tenths else text


def task_timing_text(elapsed, average_box, average_image, tr, separator='\n'):
    def average_text(seconds):
        return format_duration(seconds, tenths=True) if seconds is not None else '—'

    return separator.join((
        tr('Total elapsed: {time}').format(time=format_duration(elapsed)),
        tr('Average per image: {time}').format(time=average_text(average_image)),
        tr('Average per box: {time}').format(time=average_text(average_box)),
    ))


def update_rework_stats_label(label, stats, tr, separator='\n'):
    if stats is None:
        label.hide()
        label.clear()
        label.setToolTip('')
        return
    lines = [tr(key).format(count=stats.get(field, 0)) for key, field in (
        ('Modified boxes: {count}', 'modified'),
        ('Added boxes: {count}', 'added'),
        ('Deleted boxes: {count}', 'deleted'),
    )]
    text = separator.join(lines)
    unclassified = stats.get('unclassified_images', 0)
    if unclassified:
        text += '\n' + tr('Unclassified edits: {count} image(s)').format(count=unclassified)
    if label.text() != text:
        label.setText(text)
    label.setToolTip(tr('Unclassified edits are not included in the box counts above.') if unclassified else '')
    label.show()


class AgentPreview(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setMinimumSize(220, 150)
        self.image = None
        self.original = (1, 1)
        self.boxes = {}
        self.setMouseTracking(True)
        self._hover_point = None

    def mouseMoveEvent(self, event):
        self._hover_point = event.localPos()
        if self.boxes:
            self.update()
        super().mouseMoveEvent(event)

    def leaveEvent(self, event):
        self._hover_point = None
        self.update()
        super().leaveEvent(event)

    def setImage(self, image=None, size=(1, 1)):
        self.image, self.original = image, size
        self.clearBoxes()

    def clearBoxes(self):
        self.boxes.clear()
        self.update()

    def showBox(self, slot, label, points):
        self.boxes[slot] = (label, points)
        self.update()
        return len(self.boxes)

    def imageScale(self):
        width, height = self.original
        return min((self.width() - 48) / width, (self.height() - 48) / height)

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.fillRect(self.rect(), QColor(colors['CANVAS']))
        if self.image is None:
            return
        painter.setRenderHints(QPainter.Antialiasing | QPainter.SmoothPixmapTransform)
        width, height = self.original
        scale = self.imageScale()
        origin = QPointF((self.width() - width * scale) / 2,
                         (self.height() - height * scale) / 2)
        target = QRectF(origin.x(), origin.y(), width * scale, height * scale)
        draw_shadow(painter, target)
        painter.drawImage(target, self.image)
        painter.setFont(ui_font())
        layout = LabelLayout(target)
        for slot, (label, points) in self.boxes.items():
            polygon = QPolygonF([origin + QPointF(x * scale, y * scale) for x, y in points])
            active = (self._hover_point is not None and
                      polygon.containsPoint(self._hover_point, Qt.OddEvenFill))
            painter.setPen(QPen(outline_color(label, active), 1.5, Qt.SolidLine))
            painter.drawPolygon(polygon)
            point = polygon.boundingRect().topLeft()
            layout.add(painter, point, '#%d %s' % (slot, label), active)
        layout.paint(painter)


class AgentTaskWindow(MotionDialog):
    _PREFERRED_SIZE = QSize(860, 530)
    REVIEWABLE_STATES = frozenset(('annotated', 'empty', 'review'))
    reviewRequested = pyqtSignal(int)
    reviewClosed = pyqtSignal()

    def __init__(self, window, stop):
        super().__init__(window, Qt.Window)
        self.setModal(False)
        self.resize(self._PREFERRED_SIZE)
        self._last_normal_size = QSize(self._PREFERRED_SIZE)
        self._placement_window = None
        self._placement_timer = QTimer(self, singleShot=True, interval=120)
        self._placement_timer.timeout.connect(self.ensureOnScreen)
        # A native DPI restore can move the frame again after Qt's last geometry
        # event. Watch only while visible so even that move gets picked up.
        self._placement_watch = QTimer(self, interval=750, timerType=Qt.CoarseTimer)
        self._placement_watch.timeout.connect(self.ensureOnScreen)
        self.title = QLabel()
        self.title.setTextFormat(Qt.PlainText)
        self.title.setWordWrap(True)
        self.title.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.timing = QLabel()
        self.timing.setTextFormat(Qt.PlainText)
        self.timing.setWordWrap(True)
        self.timing.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.rework_stats = QLabel()
        self.rework_stats.setTextFormat(Qt.PlainText)
        self.rework_stats.setWordWrap(True)
        self.rework_stats.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.rework_stats.hide()
        self.files = QListWidget()
        self.files.setUniformItemSizes(True)
        self.files.setSelectionMode(QListWidget.SingleSelection)
        self.files.setSizeAdjustPolicy(QAbstractScrollArea.AdjustIgnored)
        self.files.setTextElideMode(Qt.ElideMiddle)
        self.files.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.files.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Expanding)
        self.files.setMinimumWidth(120)
        self.files.itemClicked.connect(self.requestReview)
        self.files.itemActivated.connect(self.requestReview)
        self.preview = AgentPreview()
        self.review = AgentReviewEditor()
        self.review.returnToLive.connect(self.closeReview)
        self.views = QStackedWidget()
        self.views.addWidget(self.preview)
        self.views.addWidget(self.review)
        splitter = QSplitter()
        splitter.addWidget(self.files)
        splitter.addWidget(self.views)
        splitter.setStretchFactor(1, 1)
        splitter.setSizes([240, 620])
        self.collapse = QPushButton()
        self.collapse.setAutoDefault(False)
        self.collapse.clicked.connect(self.collapseAnimated)
        self.stop = QPushButton()
        self.stop.setAutoDefault(False)
        self.stop.clicked.connect(stop)
        controls = QHBoxLayout()
        controls.addStretch()
        controls.addWidget(self.collapse)
        controls.addWidget(self.stop)
        main = QVBoxLayout(self)
        main.addWidget(self.title)
        main.addWidget(self.timing)
        main.addWidget(self.rework_stats)
        main.addWidget(splitter, 1)
        self.review_hint = QLabel()
        self.review_hint.setTextFormat(Qt.PlainText)
        self.review_hint.setWordWrap(True)
        self.review_hint.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.review_hint.hide()
        main.addWidget(self.review_hint)
        main.addLayout(controls)
        self._paths = []
        self._review_row = None
        self._active_row = None

    def requestReview(self, item):
        if item.data(Qt.UserRole) in self.REVIEWABLE_STATES:
            self.reviewRequested.emit(self.files.row(item))
            # A save/discard prompt may have kept the earlier review open.
            self.files.setCurrentRow(
                self._review_row if self._review_row is not None else -1)

    def showReview(self, row, doc, classes, shortcuts):
        self.review_hint.hide()
        self._review_row = row
        self.views.setCurrentWidget(self.review)
        self.review.set_document(doc, self._paths[row], classes, shortcuts)

    def closeReview(self):
        if self.review.doc is None:
            return True
        if not self.review.can_leave():
            return False
        self.views.setCurrentWidget(self.preview)
        self.review.clear()
        self.review_hint.hide()
        self._review_row = None
        self.files.setCurrentRow(-1)
        if self._active_row is not None:
            self.files.scrollToItem(self.files.item(self._active_row),
                                    QListWidget.PositionAtCenter)
        self.reviewClosed.emit()
        return True

    def setTiming(self, elapsed, average, translate, *, average_image=None):
        text = task_timing_text(elapsed, average, average_image, translate, separator='   ·   ')
        if self.timing.text() != text:
            self.timing.setText(text)

    def setReworkStats(self, stats, tr):
        update_rework_stats_label(self.rework_stats, stats, tr, separator='   ·   ')

    def _prepareForRecovery(self):
        animator = self.animator()
        if animator is not None:
            animator.finish(self)
        self.setWindowOpacity(1)
        if self.isMaximized():
            self.showNormal()

    def _rememberNormalSize(self, frame, area, scale, maximized):
        if maximized or self._placement_timer.isActive() or not area.contains(frame):
            return
        # Keep a logical size, not the previous monitor's physical pixels.
        # Ignore undersized transition frames before they can replace it.
        if (frame.width() >= min(round(450 * scale), area.width() // 2)
                and frame.height() >= min(round(300 * scale), area.height() // 2)):
            self._last_normal_size = QSize(round(frame.width() / scale),
                                           round(frame.height() / scale))

    def ensureOnScreen(self):
        owner = self.parentWidget()
        if not self.isVisible() or self.isMinimized() or (owner is not None and owner.isMinimized()):
            return False
        maximized = self.isMaximized() or self.isFullScreen()
        native = windows_window_placement() if QGuiApplication.platformName() == 'windows' else None
        if native is not None and owner is not None:
            hwnd = int(self.winId())
            geometry = native.geometry(hwnd)
            if geometry is not None:
                if native.dragging():
                    return False
                maximized = maximized or geometry.maximized
                if geometry.title_reachable:
                    if not maximized and squashed_task_window(
                            geometry.frame, geometry.work_area, geometry.scale):
                        self._prepareForRecovery()
                        if native.center_on_window_screen(hwnd, hwnd, self._last_normal_size):
                            return True
                    else:
                        self._rememberNormalSize(geometry.frame, geometry.work_area,
                                                 geometry.scale, maximized)
                        return False
                else:
                    self._prepareForRecovery()
                    if native.center_on_window_screen(hwnd, int(owner.winId()), self._PREFERRED_SIZE):
                        return True

        frame = self.frameGeometry()
        areas = screen_work_areas()
        if QGuiApplication.mouseButtons() & Qt.LeftButton:
            return False
        if reachable_window_title(frame, areas):
            handle = self.windowHandle()
            screen = handle.screen() if handle is not None else None
            area = screen.availableGeometry() if screen else available_screen_geometry(self)
            if maximized or not squashed_task_window(frame, area):
                self._rememberNormalSize(frame, area, 1, maximized)
                return False
            destination = recover_window_frame(QRect(), (), area, self._last_normal_size)
        else:
            destination = recover_window_frame(frame, areas, available_screen_geometry(self))
        if destination == frame:
            return False

        self._prepareForRecovery()
        decorations = self.frameSize() - self.size()
        content = destination.size() - decorations
        self.resize(content.expandedTo(QSize(1, 1)))
        self.move(destination.topLeft())
        return True

    def present(self, interactive=False):
        was_visible = self.isVisible() and not self.isMinimized()
        animator = self.animator()
        if animator is not None:
            animator.finish(self)
        self.setAttribute(Qt.WA_ShowWithoutActivating, not interactive)
        if self.isMinimized():
            self.setWindowState(self.windowState() & ~Qt.WindowMinimized)
        self.show()
        moved = self.ensureOnScreen()
        self._schedulePlacementCheck()
        if interactive:
            self.raise_()
            self.activateWindow()
            if animator is not None and not was_visible and not moved:
                animator.play(self, self.motionAnchor, opening=True)

    def showAnimated(self):
        self.present(interactive=True)

    def _schedulePlacementCheck(self, *_):
        if self.isVisible() and not self.isMinimized():
            self._placement_timer.start()

    def showEvent(self, event):
        super().showEvent(event)
        handle = self.windowHandle()
        if handle is not None and handle is not self._placement_window:
            handle.screenChanged.connect(self._schedulePlacementCheck)
            self._placement_window = handle
        self._placement_watch.start()
        self._schedulePlacementCheck()

    def hideEvent(self, event):
        self._placement_watch.stop()
        self._placement_timer.stop()
        super().hideEvent(event)

    def moveEvent(self, event):
        super().moveEvent(event)
        self._schedulePlacementCheck()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._schedulePlacementCheck()

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() == QEvent.WindowStateChange and hasattr(self, '_placement_timer'):
            self._schedulePlacementCheck()

    def setFiles(self, relative_paths):
        self._paths = list(relative_paths)
        self.files.clear()
        self.files.addItems(self._paths)
        for row in range(self.files.count()):
            item = self.files.item(row)
            item.setFlags(item.flags() & ~Qt.ItemIsSelectable)
        self._active_row = None
        self.preview.setImage()

    def updateRows(self, frames, active_seq, translate):
        for frame in frames:
            row = frame['seq']
            item = self.files.item(row)
            if item is None:
                continue
            state = frame['state']
            status = {
                'annotated': 'Saved', 'empty': 'Empty annotation',
                'review': 'Needs review', 'skipped': 'Skipped',
            }.get(state)
            item.setText(('%s · ' % translate(status) if status else '') + self._paths[row])
            item.setData(Qt.UserRole, state)
            if state in self.REVIEWABLE_STATES:
                item.setFlags(item.flags() | Qt.ItemIsSelectable)
                item.setToolTip(self._paths[row] + '\n' + translate('Open in task window to review'))
            else:
                item.setToolTip(self._paths[row])
        self._active_row = active_seq
        if active_seq is not None:
            current = self.files.item(active_seq)
            if current is not None:
                current.setText('▶ ' + self._paths[active_seq])
                if self.review.doc is None:
                    self.files.scrollToItem(current, QListWidget.PositionAtCenter)
