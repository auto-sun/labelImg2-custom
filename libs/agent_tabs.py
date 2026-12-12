"""Embedded task pages; the task manager decides how to handle close requests."""
from collections import Counter
from os.path import basename
import re

from PyQt5.QtCore import QRect, QSize, Qt, pyqtSignal
from PyQt5.QtGui import QColor, QKeySequence, QPainter
from PyQt5.QtWidgets import (
    QAbstractScrollArea, QButtonGroup, QCheckBox, QDialog, QDialogButtonBox, QFormLayout,
    QHBoxLayout, QLabel, QLineEdit, QListWidget, QListWidgetItem, QMenu,
    QPlainTextEdit, QProgressBar, QPushButton, QRadioButton, QShortcut, QSizePolicy,
    QSplitter, QStackedWidget, QTabBar, QToolButton, QVBoxLayout, QWidget,
)

from .agent_review import AgentReviewEditor
from .agent_image_picker import TaskImagePicker
from .agent_window import AgentPreview, task_timing_text, update_rework_stats_label, format_duration
from .workspace_icons import bind_icon
from .workspace_theme import colors, WorkspaceRows, ui_font


TASK_TYPE = {'annotation': 'Annotate images', 'rework': 'Edit existing labels'}
TASK_STATE = {
    'queued': 'Waiting to be claimed', 'running': 'Agent task in progress',
    'stopped': 'Task stopped', 'paused': 'Task paused', 'complete': 'Task complete',
}
OPEN_TASK_STATES = frozenset(('queued', 'running', 'paused'))
FRAME_STATE = {
    'annotated': 'Saved', 'empty': 'Empty annotation', 'review': 'Needs review',
    'skipped': 'Skipped',
}


WORKSPACE_STYLE = """
QWidget#agentTabStrip, QWidget#embeddedTaskPage, QWidget#taskHeader, QTabBar#agentTaskTabs {{
    color: {TEXT}; background: {SURFACE}; border: none;
}}
QTabBar#agentTaskTabs::tab {{
    color: {MUTED}; background: transparent; padding: 4px 12px; min-height: 24px;
    border: none; border-bottom: 2px solid transparent;
}}
QTabBar#agentTaskTabs::tab:hover {{ background: {HOVER}; }}
QTabBar#agentTaskTabs::tab:selected {{ color: {ACCENT}; border-bottom: 2px solid {ACCENT}; }}
QToolButton#agentTabClose:hover, QToolButton#agentTabCommand:hover {{ background: {HOVER}; }}
QToolButton#agentTabCommand, QToolButton#agentTabClose {{ border: none; background: transparent; }}
QWidget#taskSidebar, QSplitter::handle {{ background: {SIDEBAR}; }}
QLabel#taskDockHeader, QLabel#createTaskDescription, QLabel#taskStatusBadge {{
    color: {MUTED}; font: 11px "Microsoft YaHei UI";
}}
QLabel#taskStatusBadge {{ background: {SIDEBAR}; padding: 4px 8px; border-radius: 4px; }}
QWidget#embeddedTaskPage QPushButton#taskPrimary {{ background: {ACCENT}; color: {ON_ACCENT}; }}
QWidget#embeddedTaskPage QPushButton:disabled {{ background: {HOVER}; color: {MUTED}; }}
"""


def plain_label(text=''):
    label = QLabel(text)
    label.setTextFormat(Qt.PlainText)
    return label


class _MetricRows(QLabel):
    """Use the existing localized, accessible label as the source of each row."""
    def __init__(self):
        super().__init__()
        self.setTextFormat(Qt.PlainText)
        self.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)

    def _rows(self):
        return re.split(r'\n| · ', self.text()) if self.text() else []

    def sizeHint(self):
        return QSize(240, len(self._rows()) * (self.fontMetrics().height()+4))

    def minimumSizeHint(self):
        return QSize(0, self.sizeHint().height())

    def paintEvent(self, event):
        rows = self._rows()
        if not rows:
            return
        painter = QPainter(self)
        height = self.height() // len(rows)
        for i, line in enumerate(rows):
            rect = QRect(0, i*height, self.width(), height)
            number = re.search(r'\d|—', line)
            if number:
                value = line[number.start():]
                line = line[:number.start()].rstrip(' :：')
                painter.setFont(ui_font(numbers=True))
                painter.setPen(QColor(colors['TEXT']))
                painter.drawText(rect, Qt.AlignRight | Qt.AlignVCenter, value)
                rect.adjust(0, 0, -painter.fontMetrics().horizontalAdvance(value)-8, 0)
            painter.setFont(ui_font())
            painter.setPen(QColor(colors['MUTED']))
            painter.drawText(rect, Qt.AlignLeft | Qt.AlignVCenter,
                             painter.fontMetrics().elidedText(line, Qt.ElideRight, max(0,rect.width())))


def task_picker_hint(tr):
    hint = plain_label(tr('Click to check or uncheck · Drag to select · Shift: select a range'))
    hint.setWordWrap(True)
    return hint


class TaskTabWorkspace(QWidget):
    newRequested = pyqtSignal()
    menuRequested = pyqtSignal()
    opened = pyqtSignal(str)
    closeRequested = pyqtSignal(str)
    clearStoppedRequested = pyqtSignal()
    closed = pyqtSignal(str)
    activeChanged = pyqtSignal(str)

    def applyTheme(self):
        self.setStyleSheet(WORKSPACE_STYLE.format(**colors))

    def __init__(self, window, main_workspace, docks, tr):
        # A QMainWindow owns its current central widget: take it rather than
        # replacing it in place (which schedules deletion of the main canvas).
        if window.centralWidget() is main_workspace:
            window.takeCentralWidget()
        super().__init__(window)
        self.tr_ui = tr
        self.main_workspace = main_workspace
        self._docks = tuple(docks)
        self._dock_visibility = ()
        self._dock_sizes = ()
        self._active_task = ''
        self._pages = {}
        self._menu_entries = []
        self.applyTheme()
        self.tabbar = QTabBar()
        self.tabbar.setObjectName('agentTaskTabs')
        self.tabbar.setDrawBase(False)
        self.tabbar.setExpanding(False)
        self.tabbar.setElideMode(Qt.ElideRight)
        self.tabbar.setUsesScrollButtons(True)
        self.tabbar.addTab('')
        self.tabbar.setTabData(0, '')
        self.tabbar.currentChanged.connect(self._apply_selection)
        self.tabbar.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.new_button = QToolButton()
        self.new_button.setObjectName('agentTabCommand')
        bind_icon(self.new_button, 'plus')
        self.new_button.setIconSize(QSize(16, 16))
        self.new_button.setFixedSize(32, 32)
        self.new_button.clicked.connect(self.newRequested)
        self.task_menu_button = QToolButton()
        self.task_menu_button.setObjectName('taskMenu')
        self.task_menu_button.setPopupMode(QToolButton.InstantPopup)
        self.task_menu = QMenu(self.task_menu_button)
        self.task_menu_button.setMenu(self.task_menu)
        self.task_menu.aboutToShow.connect(self._update_menu)
        head = QWidget()
        head.setObjectName('agentTabStrip')
        tools = QHBoxLayout(head)
        self.commands = tools
        tools.setContentsMargins(8, 0, 8, 0)
        tools.setSpacing(4)
        tools.addWidget(self.tabbar, 1)
        tools.addWidget(self.new_button)
        tools.addWidget(self.task_menu_button)
        self.stack = QStackedWidget()
        self.stack.addWidget(main_workspace)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        layout.addWidget(head)
        layout.addWidget(self.stack, 1)
        self.translate()
        self.setTaskMenu([])

    @property
    def activeTask(self):
        return self._active_task

    def translate(self):
        self.tabbar.setTabText(0, self.tr_ui('Main workspace'))
        text = self.tr_ui('New agent task')
        self.new_button.setToolTip(text)
        self.new_button.setAccessibleName(text)
        self._update_menu_title()
        for index in range(1, self.tabbar.count()):
            button = self.tabbar.tabButton(index, QTabBar.RightSide)
            if button:
                self._set_close_name(index, button)

    def _set_close_name(self, index, button):
        text = self.tr_ui('Close and delete task: {task}').format(task=self.tabbar.tabToolTip(index))
        button.setToolTip(text)
        button.setAccessibleName(text)

    def _index(self, task_id):
        return next((i for i in range(1, self.tabbar.count())
                     if self.tabbar.tabData(i) == task_id), -1)

    def _apply_selection(self, index):
        task_id = self.tabbar.tabData(index) if index > 0 else ''
        if task_id and task_id not in self._pages:
            # Restored headers are cheap; only opening one builds its file list
            # and reads a preview. Do not switch the main view if it no longer exists.
            self.opened.emit(task_id)
            if task_id not in self._pages and self.tabbar.currentIndex() == index:
                self.tabbar.setCurrentIndex(max(0, self._index(self._active_task)))
            return
        if not self._active_task and task_id:
            self._dock_visibility = tuple(not dock.isHidden() for dock in self._docks)
            self._dock_sizes = tuple(dock.size() for dock in self._docks)
            for dock in self._docks:
                dock.hide()
        elif self._active_task and not task_id:
            for dock, was_visible in zip(self._docks, self._dock_visibility):
                dock.setVisible(was_visible)
            attached = [(dock, size) for dock, size in zip(self._docks, self._dock_sizes)
                        if not dock.isHidden() and not dock.isFloating()]
            if attached:
                docks, sizes = zip(*attached)
                self.window().resizeDocks(docks, [size.width() for size in sizes], Qt.Horizontal)
                self.window().resizeDocks(docks, [size.height() for size in sizes], Qt.Vertical)
            self._dock_visibility = ()
            self._dock_sizes = ()
        self.stack.setCurrentWidget(self._pages.get(task_id, self.main_workspace))
        if self._active_task != task_id:
            self._active_task = task_id
            self.activeChanged.emit(task_id)

    def addTaskTab(self, task_id, title):
        index = self._index(task_id)
        if index < 0:
            index = self.tabbar.addTab('')
            self.tabbar.setTabData(index, task_id)
            button = QToolButton(self.tabbar)
            button.setObjectName('agentTabClose')
            bind_icon(button, 'close')
            button.setIconSize(QSize(16, 16))
            button.setFixedSize(24, 24)
            button.setFocusPolicy(Qt.StrongFocus)
            button.clicked.connect(lambda _checked=False: self.closeRequested.emit(task_id))
            self.tabbar.setTabButton(index, QTabBar.RightSide, button)
        self.tabbar.setTabText(index, title.replace('&', '&&'))
        self.tabbar.setTabToolTip(index, title)
        self._set_close_name(index, self.tabbar.tabButton(index, QTabBar.RightSide))
        return index

    def showTask(self, task_id, title, page, activate=True):
        if task_id not in self._pages:
            self._pages[task_id] = page
            self.stack.addWidget(page)
        elif page is not self._pages[task_id]:
            raise ValueError('Task already has a different tab page')
        index = self.addTaskTab(task_id, title)
        if activate:
            if self.tabbar.currentIndex() == index:
                self._apply_selection(index)
            else:
                self.tabbar.setCurrentIndex(index)

    def hideTask(self, task_id):
        index = self._index(task_id)
        if index < 0:
            return
        if self._active_task == task_id:
            self.showMain()
        self.tabbar.removeTab(index)
        self.closed.emit(task_id)

    def removeTask(self, task_id):
        self.hideTask(task_id)
        page = self._pages.pop(task_id, None)
        if page is not None:
            self.stack.removeWidget(page)
            page.deleteLater()
        return page

    def showMain(self):
        self.tabbar.setCurrentIndex(0)

    def clearTasks(self):
        self.showMain()
        while self.tabbar.count() > 1:
            self.tabbar.removeTab(self.tabbar.count() - 1)
        for page in self._pages.values():
            self.stack.removeWidget(page)
            page.deleteLater()
        self._pages.clear()
        self.setTaskMenu([])

    def setTaskMenu(self, entries):
        self._menu_entries = list(entries)
        for meta in self._menu_entries:
            self.setTaskState(meta)
        self._update_menu_title()

    def setTaskState(self, meta, delayed=False):
        index = self._index(meta['task_id'])
        if index < 1:
            return
        state = 'delayed' if delayed else meta['state']
        symbol = {'running': '▶', 'paused': 'Ⅱ', 'complete': '✓',
                  'delayed': '!', 'stopped': '■'}.get(state, '○')
        self.tabbar.setTabText(index, symbol + ' ' + meta['name'].replace('&', '&&'))
        self.tabbar.setTabToolTip(index, meta['name'] + ' · ' +
                                  self.tr_ui(TASK_STATE.get(state, 'No recent response')))

    def _update_menu_title(self):
        count = sum(entry['state'] in OPEN_TASK_STATES for entry in self._menu_entries)
        title = self.tr_ui('Task list')
        self.task_menu_button.setText(f'{title} ({count})' if count else title)

    def _update_menu(self):
        self.menuRequested.emit()
        self.task_menu.clear()
        if not self._menu_entries:
            self.task_menu.addAction(self.tr_ui('No saved tasks for this project')).setEnabled(False)
            return
        for entry in sorted(self._menu_entries, key=lambda item: item['state'] not in OPEN_TASK_STATES):
            task_id = entry['task_id']
            kind = self.tr_ui(TASK_TYPE.get(entry.get('kind'), 'Agent task'))
            state = self.tr_ui(TASK_STATE.get(entry.get('state'), 'Agent task'))
            name = entry['name'].replace('&', '&&')
            text = f'{name}  ·  {kind}  ·  {state}'
            if entry.get('other_context'):
                text += '  ·  ' + self.tr_ui('Different project settings')
            action = self.task_menu.addAction(text)
            if entry.get('other_context'):
                action.setEnabled(False)
            else:
                action.triggered.connect(lambda _checked=False, key=task_id: self.opened.emit(key))
        if any(entry['state'] == 'stopped' and not entry.get('other_context')
               for entry in self._menu_entries):
            self.task_menu.addSeparator()
            self.task_menu.addAction(self.tr_ui('Delete stopped tasks…'),
                                     lambda _checked=False: self.clearStoppedRequested.emit())


class _TaskPreview(AgentPreview):
    labelsChanged = pyqtSignal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.empty_text = ''

    def paintEvent(self, event):
        if self.image is not None:
            super().paintEvent(event)
            return
        painter = QPainter(self)
        painter.fillRect(self.rect(), QColor(colors['CANVAS']))
        painter.setPen(QColor(colors['ON_CANVAS']))
        painter.drawText(self.rect().adjusted(16, 12, -16, -12),
                         Qt.AlignCenter | Qt.TextWordWrap, self.empty_text)

    def clearBoxes(self):
        super().clearBoxes()
        self.labelsChanged.emit()

    def showBox(self, slot, label, points):
        count = super().showBox(slot, label, points)
        if self.isVisible() or count == 1 or not getattr(self, 'throttle', False):
            self.labelsChanged.emit()
        return count

    def showEvent(self, event):
        super().showEvent(event)
        self.labelsChanged.emit()


class _TaskReviewEditor(AgentReviewEditor):
    TASK_SHORTCUTS = True
    labelsChanged = pyqtSignal()

    def update_controls(self):
        super().update_controls()
        self.labelsChanged.emit()


class TaskTabPage(QWidget):
    reviewRequested = pyqtSignal(int)
    editRequested = pyqtSignal(int, bool)
    browseRequested = pyqtSignal(int, bool)
    reviewClosed = pyqtSignal()
    stopRequested = pyqtSignal()
    reopenRequested = pyqtSignal()
    appendRequested = pyqtSignal()
    REVIEWABLE_STATES = frozenset(('annotated', 'empty', 'review'))

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName('embeddedTaskPage')
        self.tr_ui = lambda key: key
        self._paths = []
        self._review_row = None
        self._browse_row = None
        self._browse_pinned = False
        self._active_row = None
        self._status_meta = {}
        self._status_summary = {}
        self._timing_values = (0, None, None)
        self._label_signature = None
        self._translated_frame_text = None
        self.title = plain_label()
        self.title.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.title.setMinimumWidth(120)
        self.title.setWordWrap(True)
        self.badge = plain_label()
        self.badge.setObjectName('taskStatusBadge')
        self.progress = QProgressBar()
        self.progress.setObjectName('taskProgress')
        self.progress.setTextVisible(False)
        self.progress.setFixedHeight(4)
        self.stop = QPushButton()
        self.stop.setAutoDefault(False)
        self.stop.clicked.connect(self.stopRequested)
        self.reopen = QPushButton()
        self.reopen.setAutoDefault(False)
        self.reopen.clicked.connect(self.reopenRequested)
        self.append_button = QPushButton()
        self.append_button.setAutoDefault(False)
        self.append_button.clicked.connect(self.appendRequested)
        self.edit_image_button = QPushButton()
        self.edit_image_button.setObjectName('taskPrimary')
        self.edit_image_button.setAutoDefault(False)
        self.edit_image_button.clicked.connect(lambda: self.edit_current())
        header = QWidget()
        header.setObjectName('taskHeader')
        controls = QHBoxLayout(header)
        controls.setContentsMargins(16, 4, 12, 8)
        controls.setSpacing(8)
        controls.addWidget(self.title, 1)
        controls.addWidget(self.badge)
        controls.addWidget(self.edit_image_button)
        controls.addWidget(self.append_button)
        controls.addWidget(self.stop)
        controls.addWidget(self.reopen)
        self.preview = _TaskPreview()
        self.browser = QWidget()
        self.browse = _TaskPreview()
        self.browse_title = plain_label()
        self.browse_title.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.browse_title.setWordWrap(True)
        self.browse_live = QPushButton()
        self.browse_live.setAutoDefault(False)
        self.browse_live.clicked.connect(self.closeReview)
        browse_controls = QHBoxLayout()
        browse_controls.addWidget(self.browse_title, 1)
        browse_controls.addWidget(self.browse_live)
        browse_layout = QVBoxLayout(self.browser)
        browse_layout.setContentsMargins(0, 0, 0, 0)
        browse_layout.addLayout(browse_controls)
        browse_layout.addWidget(self.browse, 1)
        self.review = _TaskReviewEditor()
        self.review.save_button.setObjectName('taskPrimary')
        self.review.scroll.setFrameShape(self.review.scroll.NoFrame)
        self.review.returnToLive.connect(self.closeReview)
        self.views = QStackedWidget()
        self.views.addWidget(self.preview)
        self.views.addWidget(self.browser)
        self.views.addWidget(self.review)
        self.review_hint = plain_label()
        self.review_hint.setWordWrap(True)
        self.review_hint.hide()
        self.files = QListWidget()
        self.files.setObjectName('taskFiles')
        self.files.setUniformItemSizes(True)
        self.files.setSelectionMode(QListWidget.SingleSelection)
        self.files.setSizeAdjustPolicy(QAbstractScrollArea.AdjustIgnored)
        self.files.setTextElideMode(Qt.ElideMiddle)
        self.files.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.files.itemClicked.connect(self.requestReview)
        self.files.itemActivated.connect(self.requestReview)
        self.labels = QListWidget()
        self.labels.setObjectName('taskLabels')
        self.labels.setUniformItemSizes(True)
        self.labels.setSelectionMode(QListWidget.NoSelection)
        self.labels.setTextElideMode(Qt.ElideRight)
        self.labels.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.label_heading = plain_label()
        self.file_heading = plain_label()
        self.stat_heading = plain_label()
        for heading in (self.label_heading, self.stat_heading, self.file_heading):
            heading.setObjectName('taskDockHeader')
        self.timing = _MetricRows()
        self.stats = _MetricRows()
        self.activity = _MetricRows()
        self.rework_stats = _MetricRows()
        self.rework_stats.hide()
        self.more = QToolButton()
        self.more.setText('⋯')
        self.more.setPopupMode(QToolButton.InstantPopup)
        menu = QMenu(self.more)
        self.compare_action = menu.addAction('Compare changes')
        self.report_action = menu.addAction('Export report')
        self.more.setMenu(menu)
        controls.addWidget(self.more)
        self.prev_image_button = QToolButton()
        self.next_image_button = QToolButton()
        bind_icon(self.prev_image_button, 'prev')
        bind_icon(self.next_image_button, 'next')
        self.prev_image_button.clicked.connect(lambda: self.navigate(-1))
        self.next_image_button.clicked.connect(lambda: self.navigate(1))
        file_controls = QHBoxLayout()
        file_controls.addWidget(self.file_heading, 1)
        file_controls.addWidget(self.prev_image_button)
        file_controls.addWidget(self.next_image_button)
        sidebar = QWidget()
        sidebar.setObjectName('taskSidebar')
        sidebar.setMinimumWidth(208)
        WorkspaceRows(self.labels, 'labels')
        WorkspaceRows(self.files, 'taskFiles')
        panel = QVBoxLayout(sidebar)
        panel.setContentsMargins(12, 8, 12, 8)
        panel.setSpacing(8)
        panel.addWidget(self.label_heading)
        panel.addWidget(self.labels, 5)
        panel.addWidget(self.stat_heading)
        panel.addWidget(self.stats)
        panel.addWidget(self.progress)
        panel.addWidget(self.timing)
        panel.addWidget(self.activity)
        panel.addWidget(self.rework_stats)
        panel.addLayout(file_controls)
        panel.addWidget(self.files, 4)
        split = QSplitter(Qt.Horizontal)
        split.setChildrenCollapsible(False)
        split.addWidget(self.views)
        split.addWidget(sidebar)
        split.setStretchFactor(0, 3)
        split.setStretchFactor(1, 1)
        split.setHandleWidth(4)
        split.setSizes([760, 288])
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        layout.addWidget(header)
        layout.addWidget(self.review_hint)
        layout.addWidget(split, 1)
        self.preview.labelsChanged.connect(self._update_labels)
        self.browse.labelsChanged.connect(self._update_labels)
        self.review.labelsChanged.connect(self._update_labels)
        self.views.currentChanged.connect(self._update_labels)
        # Keep letter navigation out of the category selector, where A/D
        # are valid initials. Canvas arrows already nudge a selected box.
        read_only = (self.preview, self.browse, self.files, self.labels, self)
        for widget in read_only:
            widget.setFocusPolicy(Qt.StrongFocus)
            for key, fn in (('Up', lambda: self.navigate(-1)),
                            ('Down', lambda: self.navigate(1)),
                            ('E', lambda: self.edit_current(draw=True))):
                self._bind_key(widget, key, fn, repeat=key != 'E')
        for widget in read_only + (self.review.canvas,):
            self._bind_key(widget, 'A', lambda: self.navigate(-1))
            self._bind_key(widget, 'D', lambda: self.navigate(1))
        self.review.canvas.imageNavigationRequested.connect(self.navigate)
        self._update_navigation()

    @staticmethod
    def _bind_key(widget, key, fn, *, repeat=True):
        shortcut = QShortcut(QKeySequence(key), widget)
        shortcut.setProperty('operationKey', key)
        shortcut.setContext(Qt.WidgetShortcut)
        shortcut.setAutoRepeat(repeat)
        shortcut.activated.connect(fn)

    def displayed_row(self):
        if self._review_row is not None:
            return self._review_row
        return self._browse_row if self._browse_row is not None else self._active_row

    def edit_current(self, *, draw=False):
        row = self.displayed_row()
        if row is not None:
            self.editRequested.emit(row, draw)

    def navigate(self, offset):
        shown = self.displayed_row()
        row = 0 if shown is None else shown + offset
        item = self.files.item(row) if 0 <= row < self.files.count() else None
        if item is None:
            return
        if self._review_row is not None and row != self._active_row:
            self.reviewRequested.emit(row)
            self._select_displayed_row()
        else:
            self.requestReview(item)
        actual = self.files.currentItem()
        if actual is not None:
            self.files.scrollToItem(actual)
        self.focusActiveView()

    def focusActiveView(self):
        current = self.views.currentWidget()
        if current is self.review:
            self.review.canvas.setFocus(Qt.OtherFocusReason)
        elif current is self.browser:
            self.browse.setFocus(Qt.OtherFocusReason)
        else:
            self.preview.setFocus(Qt.OtherFocusReason)

    def _update_navigation(self):
        row = self.displayed_row()
        self.edit_image_button.setEnabled(row is not None and self._review_row is None)
        self.prev_image_button.setEnabled(row is not None and row > 0)
        self.next_image_button.setEnabled((row if row is not None else -1) + 1 < len(self._paths))

    def _update_labels(self, *_):
        # Review may be open while the agent produces a new live preview.
        if self.views.currentWidget() is self.review:
            counts = Counter(shape.label for shape in self.review.canvas.shapes)
        else:
            source = self.browse if self.views.currentWidget() is self.browser else self.preview
            counts = Counter(label for label, _ in source.boxes.values())
        empty_text = self.tr_ui('No boxes to preview yet') if not counts else None
        signature = (tuple(counts.items()), empty_text)
        if signature == self._label_signature:
            return
        self._label_signature = signature
        self.labels.clear()
        if empty_text is not None:
            item = QListWidgetItem(empty_text, self.labels)
            item.setForeground(QColor(colors['MUTED']))
        for label, count in counts.items():
            item = QListWidgetItem(f'{label} ({count})', self.labels)
            item.setToolTip(label)

    def setFiles(self, relative_paths):
        names = list(relative_paths)
        if names == self._paths:
            return
        self._paths = []
        self.files.clear()
        self.appendFiles(names)
        self._active_row = None
        self.preview.setImage()

    def appendFiles(self, relative_paths):
        names = list(relative_paths)
        start = len(self._paths)
        self._paths.extend(names)
        self.files.addItems(names)
        for row in range(start, len(self._paths)):
            self._paint_frame(row, self.files.item(row), 'pending', self.tr_ui)
        self._update_navigation()

    def updateRows(self, frames, active_seq, tr):
        old_row = self._active_row
        if old_row is not None and old_row != active_seq:
            old_item = self.files.item(old_row)
            if old_item is not None and old_item.data(Qt.UserRole) not in FRAME_STATE:
                self._paint_frame(old_row, old_item, old_item.data(Qt.UserRole), tr)
        for frame in frames:
            row = frame['seq']
            item = self.files.item(row)
            if item is not None:
                self._paint_frame(row, item, frame['state'], tr)
        self._active_row = active_seq
        self._update_navigation()
        item = self.files.item(active_seq) if active_seq is not None else None
        self.browse_live.setVisible(item is not None and self.preview.image is not None)
        if item is not None:
            item.setText('▶ ' + self._paths[active_seq])
            if self._browse_row is not None and not self._browse_pinned:
                self.closeReview()
        if self.views.currentWidget() is self.preview and old_row != active_seq:
            self._select_displayed_row()
            if item is not None:
                self.review_hint.hide()
                self.files.scrollToItem(item, QListWidget.PositionAtCenter)

    def _paint_frame(self, row, item, state, tr):
        status = FRAME_STATE.get(state)
        item.setText((tr(status) + ' · ' if status else '') + self._paths[row])
        item.setData(Qt.UserRole, state)
        if state in self.REVIEWABLE_STATES:
            item.setToolTip(self._paths[row] + '\n' + tr('Open in task window to review'))
        else:
            item.setToolTip(self._paths[row])

    def requestReview(self, item):
        row = self.files.row(item)
        if row == self._active_row and self.preview.image is not None:
            self.closeReview()
        elif item.data(Qt.UserRole) in self.REVIEWABLE_STATES:
            self.reviewRequested.emit(row)
        else:
            self.browseRequested.emit(row, True)
        self._select_displayed_row()

    def _select_displayed_row(self):
        row = self.displayed_row()
        self.files.setCurrentRow(row if row is not None else -1)
        self._update_navigation()

    def openDefaultPreview(self):
        if (self._paths and self._review_row is None and self._browse_row is None
                and self._active_row is None and self.review_hint.isHidden()):
            self.browseRequested.emit(0, False)

    def showReadOnly(self, row, image, boxes=(), size=None, *, pin=True):
        self.review_hint.hide()
        had_editor = self.review.doc is not None
        if had_editor:
            self.review.clear()
            self._review_row = None
        self._browse_row = row
        self._browse_pinned = pin
        self.browse_title.setText(self._paths[row])
        self.browse.setImage(image, size or (image.width(), image.height()))
        self.browse.boxes.update(enumerate(boxes, 1))
        self.browse.update()
        self.browse_live.setVisible(self._active_row is not None and self.preview.image is not None)
        self.views.setCurrentWidget(self.browser)
        self._select_displayed_row()
        self._update_labels()
        if had_editor:
            self.reviewClosed.emit()

    def showReview(self, row, doc, classes, shortcuts):
        self.review_hint.hide()
        self._browse_row = None
        self._browse_pinned = False
        self.browse.setImage()
        self._review_row = row
        self.views.setCurrentWidget(self.review)
        self.review.set_document(doc, self._paths[row], classes, shortcuts)
        self._select_displayed_row()
        self._update_labels()

    def closeReview(self):
        had_editor = self.review.doc is not None
        if had_editor and not self.review.can_leave():
            return False
        if not had_editor and self._browse_row is None:
            return True
        self.views.setCurrentWidget(self.preview)
        if had_editor:
            self.review.clear()
        self.browse.setImage()
        self.review_hint.hide()
        self._review_row = None
        self._browse_row = None
        self._browse_pinned = False
        self._select_displayed_row()
        if self._active_row is not None:
            self.files.scrollToItem(self.files.item(self._active_row), QListWidget.PositionAtCenter)
        if had_editor:
            self.reviewClosed.emit()
        return True

    def setTiming(self, elapsed, average, tr, *, average_image=None):
        self._timing_values = elapsed, average, average_image
        text = task_timing_text(elapsed, average, average_image, tr)
        if self.timing.text() != text:
            self.timing.setText(text)

    def setActivity(self, last, delayed):
        tr = self.tr_ui
        summary = self._status_summary
        left = summary.get('remaining', 0)
        avg = self._timing_values[2]
        eta = format_duration(avg * left) if avg is not None and left else '—'
        status = tr('Remaining: {n} · ETA: {eta}').format(n=left, eta=eta)
        if last:
            status += '\n' + tr('Last response: {time}').format(time=last)
        self.activity.setText(status)
        if self._status_meta.get('state') == 'running':
            self.badge.setText(tr('No recent response' if delayed else TASK_STATE['running']))

    def setStatus(self, metadata, summary, tr):
        self.tr_ui = tr
        self._status_meta = dict(metadata)
        self._status_summary = dict(summary)
        state = metadata['state']
        total = summary.get('total', len(self._paths))
        done = total - summary.get('remaining', total)
        kind = tr(TASK_TYPE.get(metadata.get('kind'), 'Agent task'))
        worker = metadata.get('worker') or metadata.get('worker_name')
        title = [kind, f'{done}/{total}']
        if worker:
            title.append(str(worker))
        self.title.setText('  ·  '.join(title))
        self.badge.setText(tr(TASK_STATE.get(state, 'Agent task')))
        self.preview.empty_text = self.badge.text()
        if self.preview.image is None:
            self.preview.update()
        if self.badge.property('state') != state:
            self.badge.setProperty('state', state)
            self.badge.style().unpolish(self.badge)
            self.badge.style().polish(self.badge)
        self.progress.setRange(0, max(total, 1))
        self.progress.setValue(max(0, done))
        self.stop.setText(tr('Stop this task'))
        self.more.setToolTip(tr('Compare changes') + ' / ' + tr('Export report'))
        self.compare_action.setText(tr('Compare changes'))
        self.report_action.setText(tr('Export report'))
        self.stop.setEnabled(state in ('queued', 'running', 'paused'))
        self.append_button.setText(tr('Add images'))
        self.append_button.setEnabled(state in ('queued', 'running', 'paused'))
        self.edit_image_button.setText(tr('Edit this image'))
        self.edit_image_button.setToolTip(tr('Edit this image (E to draw)'))
        self.prev_image_button.setToolTip(tr('Open Prev (A / Up Arrow)'))
        self.next_image_button.setToolTip(tr('Open Next (D / Down Arrow)'))
        self.browse_live.setText(tr('Back to live preview'))
        self.reopen.setText(tr('Make available to claim'))
        self.reopen.setVisible(state in ('stopped', 'paused') and done < total)
        self.label_heading.setText(tr('Box Labels'))
        self.file_heading.setText(tr('Task files'))
        self.stat_heading.setText(tr('Label Statistics'))
        self.stats.setText(tr('Images processed: {done}/{total}').format(done=done, total=total))
        detail = tr('Needs review') + ': ' + str(summary.get('review_count', 0))
        if metadata.get('kind') == 'rework':
            detail += ' · ' + tr('Checked unchanged') + ': ' + str(summary.get('unchanged', 0))
        self.stats.setText(self.stats.text() + ' · ' + detail)
        rework_stats = (summary.get('rework_stats') or {}) if metadata.get('kind') == 'rework' else None
        update_rework_stats_label(self.rework_stats, rework_stats, tr)
        self.review.translate(tr)
        self._update_labels()

    def translate(self, tr):
        self._label_signature = None
        if self._status_meta:
            self.setStatus(self._status_meta, self._status_summary, tr)
        elapsed, average_box, average_image = self._timing_values
        self.setTiming(elapsed, average_box, tr, average_image=average_image)
        known_text = tuple(tr(key) for key in FRAME_STATE.values())
        if self._translated_frame_text != known_text:
            self._translated_frame_text = known_text
            for row in range(self.files.count()):
                item = self.files.item(row)
                state = item.data(Qt.UserRole)
                if state in FRAME_STATE:
                    self._paint_frame(row, item, state, tr)


class CreateAgentTaskDialog(QDialog):
    def __init__(self, parent, tr, name, paths, *, disabled_by_mode,
                 selected_paths=(), focus_path=None, transferable_by_mode=None):
        super().__init__(parent)
        self.tr_ui = tr
        self.paths = tuple(dict.fromkeys(paths))
        self.disabled_by_mode = disabled_by_mode
        self.initial_selection = tuple(dict.fromkeys(selected_paths))
        from_file_list = set(self.initial_selection)
        self.transferable = {
            kind: {path: metadata for path, metadata in (transferable_by_mode or {}).get(kind, {}).items()
                   if path in from_file_list and path in disabled_by_mode[kind]}
            for kind in ('annotation', 'rework')
        }
        self.setWindowTitle(tr('New agent task'))
        self.resize(555, 480)
        self.name = QLineEdit(name)
        self.name.setMaxLength(80)
        self.instructions = QPlainTextEdit()
        self.instructions.setPlaceholderText(tr('Optional instructions for the agent'))
        self.instructions.setMaximumHeight(76)
        self.instructions.textChanged.connect(self._validate)
        self.name.textChanged.connect(self._validate)
        self.rework = QRadioButton(tr(TASK_TYPE['rework']))
        self.annotation = QRadioButton(tr(TASK_TYPE['annotation']))
        self.group = QButtonGroup(self)
        self.group.addButton(self.annotation)
        self.group.addButton(self.rework)
        initially_checked = self.initial_selection
        annotation_disabled = disabled_by_mode['annotation']
        rework_disabled = disabled_by_mode['rework']
        focus_selected = focus_path in initially_checked
        rework_first = ((focus_selected and focus_path in annotation_disabled and focus_path not in rework_disabled)
                        or (not any(p not in annotation_disabled for p in initially_checked)
                            and (any(p not in rework_disabled for p in initially_checked)
                                 or (len(annotation_disabled) == len(self.paths)
                                     and len(rework_disabled) < len(self.paths)))))
        self.rework.setChecked(rework_first)
        self.annotation.setChecked(not rework_first)
        self.picker = TaskImagePicker(self.paths, initially_checked,
                                      disabled_reasons=disabled_by_mode[self.kind],
                                      focus_path=focus_path, tr=tr, parent=self)
        self.picker.selectionChanged.connect(self._validate)
        self.rework.toggled.connect(self._update_mode)
        self.description = plain_label()
        self.description.setObjectName('createTaskDescription')
        self.description.setWordWrap(True)
        self.summary = plain_label()
        self.summary.setWordWrap(True)
        self.original_selection = plain_label()
        self.original_selection.setWordWrap(True)
        self.blocked_summary = plain_label()
        self.blocked_summary.setWordWrap(True)
        self.transfer_choice = QCheckBox()
        self.transfer_choice.toggled.connect(self._update_selection_options)
        self.transfer_info = plain_label()
        self.transfer_info.setWordWrap(True)
        self.buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        self.create_button = self.buttons.button(QDialogButtonBox.Ok)
        self.create_button.setText(tr('Create task'))
        self.buttons.button(QDialogButtonBox.Cancel).setText(tr('Cancel'))
        self.buttons.accepted.connect(self.accept)
        self.buttons.rejected.connect(self.reject)
        options = QHBoxLayout()
        options.addWidget(self.rework)
        options.addWidget(self.annotation)
        options.addStretch()
        form = QFormLayout()
        form.addRow(tr('Task name'), self.name)
        form.addRow(tr('Task type'), options)
        form.addRow(tr('Task instructions'), self.instructions)
        layout = QVBoxLayout(self)
        layout.addLayout(form)
        layout.addWidget(self.description)
        layout.addWidget(self.original_selection)
        layout.addWidget(self.blocked_summary)
        layout.addWidget(self.transfer_choice)
        layout.addWidget(self.transfer_info)
        layout.addWidget(task_picker_hint(tr))
        layout.addWidget(self.picker, 1)
        layout.addWidget(self.summary)
        layout.addWidget(self.buttons)
        self._update_mode()

    @property
    def kind(self):
        return 'rework' if self.rework.isChecked() else 'annotation'

    def _update_mode(self, *_):
        current = self.kind
        self.transfer_choice.blockSignals(True)
        self.transfer_choice.setChecked(False)
        self.transfer_choice.blockSignals(False)
        text = ('Edit only images with labels; original labels are backed up before changes.'
                if current == 'rework' else 'Use unlabeled images only; existing labels will not be overwritten.')
        self.description.setText(self.tr_ui(text))
        self._update_selection_options()

    def _update_selection_options(self, *_):
        tr = self.tr_ui
        moves = self.transferable[self.kind]
        reasons = dict(self.disabled_by_mode[self.kind])
        if self.transfer_choice.isChecked():
            for path in moves:
                reasons.pop(path, None)
        blocked = Counter(reasons[path] for path in self.initial_selection if path in reasons)
        blocked_count = sum(blocked.values())
        total = len(self.initial_selection)
        self.original_selection.setText(tr('File List selection: {total}; {eligible} available; {blocked} unavailable.')
                                        .format(total=total, eligible=total-blocked_count, blocked=blocked_count))
        self.original_selection.setVisible(bool(total))
        details = '；'.join(f'{reason} ×{count}' for reason, count in blocked.most_common(3))
        self.blocked_summary.setText(tr('Unavailable: {details}').format(
            details=details + (' …' if len(blocked) > 3 else '')))
        self.blocked_summary.setVisible(bool(blocked))
        self.transfer_choice.setText(tr('Move {count} image(s) from queued tasks to this task').format(count=len(moves)))
        self.transfer_choice.setVisible(bool(moves))
        task_names = tuple(dict.fromkeys(metadata['name'] for metadata in moves.values()))
        tasks = '、'.join(task_names[:4]) + (' …' if len(task_names) > 4 else '')
        self.transfer_info.setText(tr('Queued tasks: {tasks}. Only checked images move when you create the new task.')
                                   .format(tasks=tasks))
        self.transfer_info.setVisible(bool(moves))
        self.picker.set_disabled_reasons(reasons)
        self._validate()

    def _validate(self, *_):
        count = self.picker.checked_count()
        self.create_button.setEnabled(bool(self.name.text().strip() and count and
                                           len(self.instructions.toPlainText()) <= 12000))
        self.summary.setText(self.tr_ui('Selected {count} image(s)').format(count=count))

    def values(self):
        paths = self.picker.checked_paths()
        result = dict(name=self.name.text().strip(), kind=self.kind,
                      instructions=self.instructions.toPlainText().strip(), paths=paths)
        if self.transfer_choice.isChecked():
            moves = self.transferable[self.kind]
            transfers = {path: moves[path]['task_id'] for path in paths if path in moves}
            if transfers:
                result['transfers'] = transfers
        return result


class AddAgentTaskImagesDialog(QDialog):
    def __init__(self, parent, tr, name, paths, disabled_reasons, *, focus_path=None):
        super().__init__(parent)
        self.setWindowTitle(tr('Add images to task'))
        self.resize(555, 480)
        self.picker = TaskImagePicker(paths, disabled_reasons=disabled_reasons,
                                      focus_path=focus_path, tr=tr, parent=self)
        summary = plain_label()
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        add = buttons.button(QDialogButtonBox.Ok)
        add.setText(tr('Add images'))
        buttons.button(QDialogButtonBox.Cancel).setText(tr('Cancel'))
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout = QVBoxLayout(self)
        layout.addWidget(plain_label(name))
        layout.addWidget(task_picker_hint(tr))
        layout.addWidget(self.picker, 1)
        layout.addWidget(summary)
        layout.addWidget(buttons)

        def update_count():
            count = self.picker.checked_count()
            summary.setText(tr('Selected {count} image(s)').format(count=count))
            add.setEnabled(count > 0)

        self.picker.selectionChanged.connect(update_count)
        update_count()
