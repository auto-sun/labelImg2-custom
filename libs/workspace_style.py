"""Workspace-only chrome. Actions, item models and shortcuts remain owned by the app."""
from pathlib import Path

from PyQt5.QtCore import QEvent, QPointF, QSize, Qt, QTimer
from PyQt5.QtGui import QColor, QCursor, QPalette
from PyQt5.QtWidgets import (QAction, QApplication, QGridLayout, QLabel, QProgressBar, QSizePolicy,
                             QToolButton, QWidget, QWidgetAction)

from .fileView import CFileItemEditDelegate
from .workspace_icons import bind_icon
from .workspace_theme import colors, THEMES, WorkspaceRows, ui_font


_IMG = (Path(__file__).resolve().parent.parent / 'img').as_posix()
_WORKSPACE = """
QMainWindow, QMenuBar, QMenu, QStatusBar {{ background: {SURFACE}; color: {TEXT}; border: none; }}
QMainWindow::separator {{ background: {SIDEBAR}; width: 4px; height: 4px; }}
QMainWindow::separator:hover, QMenuBar::item:selected, QMenu::item:selected {{ background: {HOVER}; color: {TEXT}; }}
QMenuBar::item {{ padding: 4px 8px; border-radius: 6px; }}
QToolBar {{
    background: {SURFACE}; border: none; border-bottom: 1px solid {DIVIDER};
    padding: 4px 8px; spacing: 4px;
}}
QToolBar::separator {{ background: transparent; width: 8px; height: 8px; }}
QToolBar::handle {{ image: none; width: 0; }}
QToolBar QToolButton, QDockWidget QToolButton, QWidget#agentTabStrip QToolButton,
QWidget#embeddedTaskPage QToolButton, QWidget#embeddedTaskPage QPushButton, QWidget#agentTabStrip QPushButton {{
    color: {TEXT}; background: transparent; padding: 4px; border: none; border-radius: 6px;
}}
QToolBar QToolButton {{ min-width: 24px; min-height: 24px; max-width: 24px; max-height: 24px; }}
QToolBar QToolButton:hover, QDockWidget QToolButton:hover, QWidget#agentTabStrip QToolButton:hover,
QWidget#embeddedTaskPage QToolButton:hover, QWidget#embeddedTaskPage QPushButton:hover,
QWidget#agentTabStrip QPushButton:hover {{ background: {HOVER}; }}
QToolBar QToolButton:checked, QDockWidget QToolButton:checked, QWidget#embeddedTaskPage QPushButton:checked {{
    background: {SELECTED}; color: {ACCENT};
}}
QDockWidget {{ border: none; font: 11px "Microsoft YaHei UI"; color: {MUTED}; }}
QDockWidget::title {{ background: {SIDEBAR}; text-align: left; padding: 4px 12px; border: none; }}
QDockWidget {{ float-icon: url("{ARROW}-float.svg"); }}
QTreeView#boxLabelTree::branch:has-children:closed {{ image: url("{ARROW}-right.svg"); }}
QTreeView#boxLabelTree::branch:has-children:open {{ image: url("{ARROW}-down.svg"); }}
QWidget#dockBody, QWidget#taskSidebar {{ background: {SIDEBAR}; color: {TEXT}; font: 13px "Microsoft YaHei UI"; }}
QDockWidget QToolButton, QWidget#embeddedTaskPage QPushButton, QWidget#agentTabStrip QPushButton {{
    background: {SURFACE}; padding: 4px 8px; min-height: 16px;
}}
QDockWidget QCheckBox, QDockWidget QLabel {{ color: {TEXT}; background: transparent; }}
QDockWidget QGroupBox {{
    border: 0; margin: 0; padding-top: 16px; background: transparent;
    color: {MUTED}; font: 11px "Microsoft YaHei UI";
}}
QDockWidget QGroupBox::title {{ subcontrol-origin: margin; subcontrol-position: top left; padding: 0; }}
QDockWidget QAbstractItemView, QListWidget#taskFiles, QListWidget#taskLabels {{
    border: none; border-radius: 8px; color: {TEXT}; background: {SURFACE};
    selection-background-color: {SELECTED}; selection-color: {ACCENT}; outline: none;
}}
QDockWidget QHeaderView, QDockWidget QHeaderView::section {{
    background: {SURFACE}; color: {MUTED}; border: none; font: 11px "Microsoft YaHei UI"; padding: 4px;
}}
QToolBar QAbstractSpinBox, QToolBar QComboBox, QDockWidget QComboBox,
QDockWidget QLineEdit, QWidget#embeddedTaskPage QComboBox {{
    background: {SIDEBAR}; color: {TEXT}; border: none; padding: 0 8px; border-radius: 6px;
}}
QDockWidget QComboBox, QDockWidget QLineEdit {{ background: {SURFACE}; min-height: 28px; }}
QDockWidget QComboBox::drop-down, QToolBar QComboBox::drop-down, QWidget#embeddedTaskPage QComboBox::drop-down {{
    width: 16px; border: none;
}}
QToolBar QDoubleSpinBox::up-button, QToolBar QDoubleSpinBox::down-button {{ width: 16px; border: none; }}
QToolBar QDoubleSpinBox::up-arrow {{ image: url("{ARROW}-up.svg"); width: 12px; height: 12px; }}
QToolBar QDoubleSpinBox::down-arrow, QToolBar QComboBox::down-arrow, QDockWidget QComboBox::down-arrow,
QWidget#embeddedTaskPage QComboBox::down-arrow {{
    image: url("{ARROW}-down.svg"); width: 12px; height: 12px;
}}
QToolButton::menu-indicator {{ image: none; width: 0; height: 0; }}
QToolButton#taskMenu {{ padding-right: 16px; }}
QToolButton#taskMenu::menu-indicator {{
    image: url("{ARROW}-down.svg"); width: 12px; height: 12px;
    subcontrol-position: right center; subcontrol-origin: padding;
}}
QProgressBar#coverage, QProgressBar#taskProgress {{
    background: {HOVER}; border: none; height: 4px;
}}
QProgressBar#coverage::chunk, QProgressBar#taskProgress::chunk {{ background: {ACCENT}; }}
QStatusBar, QStatusBar QLabel {{ font: 11px "Microsoft YaHei UI"; color: {MUTED}; }}
QStatusBar::item {{ border: none; }}
QStatusBar QLabel {{ padding: 0 8px; }}
QScrollBar {{ background: transparent; border: none; }}
QScrollBar:vertical {{ width: 8px; }}
QScrollBar:horizontal {{ height: 8px; }}
QScrollBar::handle {{ background: {MUTED}; border-radius: 4px; min-width: 24px; min-height: 24px; }}
QScrollBar::add-line, QScrollBar::sub-line {{ width: 0; height: 0; }}
QScrollBar::add-page, QScrollBar::sub-page {{ background: none; }}
QMenu {{ padding: 4px; }}
QMenu::separator {{ background: {DIVIDER}; height: 1px; margin: 4px 8px; }}
QMenu::right-arrow {{ image: url("{ARROW}-right.svg"); width: 12px; height: 12px; }}
QToolTip {{ background: {SURFACE}; color: {TEXT}; border: 1px solid {DIVIDER}; padding: 4px 8px; }}
QMenu::item {{ padding: 4px 24px; border-radius: 4px; }}
QMenu::item:checked {{ background: {SELECTED}; color: {ACCENT}; }}
QMenu::item:disabled, QToolBar QAbstractSpinBox:disabled, QToolBar QComboBox:disabled {{ color: {MUTED}; }}
QWidget#opacityRow {{ background: {SURFACE}; }}
QWidget#opacityRow QLabel {{ color: {TEXT}; background: transparent; }}
QSlider#opacitySlider::groove:horizontal {{ height: 4px; border-radius: 2px; background: {DIVIDER}; }}
QSlider#opacitySlider::sub-page:horizontal {{ background: {ACCENT}; border-radius: 2px; }}
QSlider#opacitySlider::handle:horizontal {{ background: {ACCENT}; width: 12px; margin: -4px 0; border-radius: 6px; }}
QWidget#embeddedTaskPage QLabel {{ color: {TEXT}; }}
QComboBox QAbstractItemView {{ background: {SURFACE}; color: {TEXT};
    selection-background-color: {SELECTED}; selection-color: {ACCENT}; }}
"""


def apply_theme(window, scheme):
    """Recolour existing chrome only; don't recreate actions, models or timers."""
    from .canvas import Canvas
    colors.update(THEMES[scheme])
    palette = QPalette()
    for role, key in (
            (QPalette.Window, 'SIDEBAR'), (QPalette.Button, 'SURFACE'),
            (QPalette.Base, 'SURFACE'), (QPalette.AlternateBase, 'HOVER'),
            (QPalette.ToolTipBase, 'SURFACE'), (QPalette.ToolTipText, 'TEXT'),
            (QPalette.Highlight, 'SELECTED'), (QPalette.HighlightedText, 'ACCENT'),
            (QPalette.Mid, 'DIVIDER'), (QPalette.PlaceholderText, 'MUTED'),
            (QPalette.Link, 'ACCENT')):
        palette.setColor(role, QColor(colors[key]))
    for role in (QPalette.WindowText, QPalette.ButtonText, QPalette.Text):
        palette.setColor(role, QColor(colors['TEXT']))
        palette.setColor(QPalette.Disabled, role, QColor(colors['MUTED']))
    if QApplication.palette() != palette:
        QApplication.setPalette(palette)
    arrow = _IMG + ('/workspace-dark' if scheme == 'dark' else '/workspace')
    window.setStyleSheet(_WORKSPACE.format(ARROW=arrow, **colors))
    window.agentSession.managed.tabs.applyTheme()
    window.scrollArea.setStyleSheet('QScrollArea {{ background: {CANVAS}; border: none; }}'.format(**colors))
    for target in window.findChildren((QAction, QToolButton)):
        name = target.property('workspaceIcon')
        if name:
            bind_icon(target, name)
    for canvas in window.findChildren(Canvas):
        canvas.refreshBackground()
    window.update()


class _FileRows(WorkspaceRows, CFileItemEditDelegate):
    """Use the new row paint but keep CFileItemEditDelegate's read-only editor."""


class _ButtonRow(QWidget):
    """Keep dock controls on one line if they fit and wrap in narrow docks."""

    def __init__(self, parent, controls):
        super().__init__(parent)
        self._controls = controls
        self._normal_styles = tuple(button.toolButtonStyle() for button in controls)
        self._compact = False
        self._slots = ()
        self._grid = QGridLayout(self)
        self._grid.setContentsMargins(0, 0, 0, 0)
        self._grid.setSpacing(4)
        for button in controls:
            policy=button.sizePolicy()
            policy.setHorizontalPolicy(QSizePolicy.Ignored)
            button.setSizePolicy(policy)
        self._arrange()

    def minimumSizeHint(self):
        return QSize(170,self._grid.minimumSize().height())

    def sizeHint(self):
        return QSize(288,self._grid.sizeHint().height())

    def setCompact(self, compact):
        if compact == self._compact:
            return
        self._compact = compact
        self._slots = ()
        for column, (button, style) in enumerate(zip(self._controls, self._normal_styles)):
            # Keep the current class file identifiable; the other actions
            # retain their tooltip and accessible action text as icon buttons.
            button.setToolButtonStyle(Qt.ToolButtonIconOnly if compact and column != 1 else style)
            self._grid.setColumnStretch(column, int(compact and column == 1))
        self._arrange()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._arrange()

    def event(self, event):
        if event.type()==QEvent.LayoutRequest and hasattr(self,'_grid'):
            self._arrange()
        return super().event(event)

    def _arrange(self):
        widths = [button.sizeHint().width() for button in self._controls]
        wrap = not self._compact and sum(widths) + 2*self._grid.spacing() > self.width()
        slots = ((0, 0, 1), (1, 0, 2), (0, 1, 1)) if wrap else (
            (0, 0, 1), (0, 1, 1), (0, 2, 1))
        if slots==self._slots:
            return
        self._slots=slots
        for button in self._controls:
            self._grid.removeWidget(button)
        for column in range(len(self._controls)):
            width = self._controls[column].sizeHint().width() if self._compact and column != 1 else 0
            self._grid.setColumnMinimumWidth(column,width)
        for button, (row, column, span) in zip(self._controls, slots):
            self._grid.addWidget(button, row, column, 1, span)
        # Widths are used only for deciding when to wrap. Let the Qt grid
        # shrink, rather than reporting every button width to QDockWidget.
        self.updateGeometry()


def _toolbar(window):
    groups = ((window.tools, ('image', 'folder', 'tags', 'auto', 'batch', 'verify', 'save', 'empty')),
              (window.editTools, ('rect', 'box', 'rotate', 'copy', 'delete', 'zoomIn',
                                  'zoomOut', 'actual', 'fit', 'width')))
    for bar, names in groups:
        bar.setToolButtonStyle(Qt.ToolButtonIconOnly)
        bar.setIconSize(QSize(24, 24))
        actions = (action for action in bar.actions()
                   if not action.isSeparator() and not isinstance(action, QWidgetAction))
        for action, name in zip(actions, names):
            bind_icon(action, name)
            button = bar.widgetForAction(action)
            if button:
                button.setFixedSize(32, 32)
    for widget in (window.autoAnnotationConfidenceSpinBox, window.boxTypeComboBox,
                   window.zoomWidget):
        widget.setFixedHeight(32)
    window.zoomWidget.setFont(ui_font(numbers=True))


def _statistics(window):
    box = window.labelStatisticsGroup
    layout = box.layout()
    layout.setContentsMargins(0, 4, 0, 4)
    layout.setColumnStretch(0, 1)
    for row in range(3):
        layout.itemAtPosition(row, 1).widget().setFont(ui_font(numbers=True))
    coverage = QProgressBar(box)
    coverage.setObjectName('coverage')
    coverage.setTextVisible(False)
    coverage.setFixedHeight(4)
    layout.addWidget(coverage, 3, 0, 1, 2)
    # Batch the model's per-image scan notifications. Do not read label files
    # or force a directory rescan to paint the progress bar.
    model = window.fileModel
    timer = QTimer(box, singleShot=True, interval=200)

    def refresh():
        total = len(model.dispList)
        done = sum(isinstance(row[1], int) and row[1] >= 0 for row in model.dispList)
        coverage.setRange(0, max(1, total))
        coverage.setValue(done)
        coverage.setToolTip(f'{window.agentSession.tr_ui("Labeled")}   {done} / {total}')
    timer.timeout.connect(refresh)
    for signal in (model.modelReset, model.dataChanged, model.rowsRemoved, model.rowsInserted):
        signal.connect(lambda *_: timer.start() if not timer.isActive() else None)
    refresh()


def _footer(window):
    bar = window.statusBar()
    bar.setSizeGripEnabled(False)
    session = window.agentSession
    tabs = session.managed.tabs
    # Keep existing commands and their signal connections, including cancel.
    for control in (window.autoAnnotationStatus, window.autoAnnotationProgress,
                    window.autoAnnotationCancelButton, session.monitor_button,
                    session.progress, session.stop_button):
        hidden = control.isHidden()
        bar.removeWidget(control)
        tabs.commands.insertWidget(tabs.commands.count()-2, control)
        control.setVisible(not hidden)
    for label in (window.statFile, window.imageDim):
        bar.removeWidget(label)
        label.setParent(window)
        label.hide()
    task_position = QLabel()
    zoom = QLabel()
    save = QLabel()
    bar.addPermanentWidget(task_position)
    bar.addPermanentWidget(zoom)
    bar.addPermanentWidget(save)
    for label in (zoom, task_position, window.labelCoordinates):
        label.setStyleSheet('font: 11px Consolas;')
    # Show transient messages (including errors), not permanent old filenames.
    clear = QTimer(bar, interval=5000, singleShot=True)
    clear.timeout.connect(bar.clearMessage)
    bar.messageChanged.connect(lambda text: clear.start() if text else clear.stop())
    clear.start()

    def refresh():
        page = tabs.stack.currentWidget()
        in_task = bool(tabs.activeTask and hasattr(page, 'views'))
        window.labelCoordinates.setVisible(not in_task)
        task_position.setVisible(in_task)
        dirty = window.dirty
        factor = window.zoomWidget.value() if window.filePath else None
        state = 'Saved' if window.filePath else ''
        if in_task:
            view = page.views.currentWidget()
            dirty = False
            state = 'Unsaved'
            factor = None
            position = ''
            if view is page.review:
                dirty = view.save_button.isEnabled()
                state = 'Saved'
                factor = round(100 * view.canvas.scale)
                canvas = view.canvas
                if canvas.underMouse() and canvas.pixmap and canvas.scale > 0:
                    point = canvas.transformPos(QPointF(canvas.mapFromGlobal(QCursor.pos())))
                    position = 'X: %d; Y: %d' % (point.x(), point.y())
            else:
                preview = page.browse if view is page.browser else page.preview
                if preview.image is not None:
                    factor = round(100 * preview.imageScale())
                    if preview.underMouse() and factor > 0:
                        cursor = preview.mapFromGlobal(QCursor.pos())
                        ratio = preview.imageScale()
                        x = (cursor.x() - preview.width()/2) / ratio + preview.original[0]/2
                        y = (cursor.y() - preview.height()/2) / ratio + preview.original[1]/2
                        position = 'X: %d; Y: %d' % (x, y)
                else:
                    state = ''
                row = page.displayed_row()
                item = page.files.item(row) if row is not None else None
                if item and item.data(Qt.UserRole) in ('annotated', 'empty'):
                    state = 'Saved'
            task_position.setText(position)
        else:
            index = window.filesm.currentIndex()
            if index.isValid() and index.row() < len(window.fileModel.dispList):
                count = window.fileModel.dispList[index.row()][1]
                if count is None:
                    state = 'Unlabeled'
                elif count == -1:
                    state = ''
        zoom.setText(f'{factor}%' if factor is not None else '')
        save.setText(session.tr_ui('Unsaved' if dirty else state) if dirty or state else '')

    timer = QTimer(bar, interval=250)
    timer.timeout.connect(refresh)
    timer.start()
    tabs.activeChanged.connect(refresh)
    window.actions.save.changed.connect(refresh)
    window.zoomWidget.valueChanged.connect(refresh)
    refresh()


def apply_workspace_style(window):
    if getattr(window, '_workspace_style_applied', False):
        return
    window.setFont(ui_font())
    for dock in (window.dock, window.filedock):
        body = dock.widget()
        body.setObjectName('dockBody')
        body.setFont(ui_font())
        body.layout().setContentsMargins(12, 4, 12, 8)
        body.layout().setSpacing(8)
    _toolbar(window)
    for button, symbol in ((window.prevButton, 'prev'), (window.nextButton, 'next'),
                           (window.playButton, 'play'), (window.refreshButton, 'refresh')):
        bind_icon(button.defaultAction(), symbol)
        button.setIconSize(QSize(16, 16))
        button.setFixedSize(24, 24)
        button.setStyleSheet('QToolButton { padding: 4px; }')
    window.controlButtonsLayout.setSpacing(4)
    window.fileFilters.layout().setSpacing(4)
    controls = (window.editButton, window.classFileButton,
                window.labelShortcutSettingsButton)
    dock_layout = window.dock.widget().layout()
    for button, symbol in zip(controls, ('tags', 'folder', 'keyboard')):
        dock_layout.removeWidget(button)
        bind_icon(button.defaultAction() or button, symbol)
        button.setIconSize(QSize(16, 16))
    control_row = _ButtonRow(window.dock.widget(), controls)
    window.dockControlRow = control_row
    control_row.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
    dock_layout.insertWidget(0, control_row)
    window.scrollArea.setFrameShape(window.scrollArea.NoFrame)
    window.labelList.setMouseTracking(True)
    window.labelList.setAlternatingRowColors(False)
    _FileRows(window.fileListView)
    _statistics(window)
    _footer(window)
    window._workspace_style_applied = True
    from .appearance import Appearance
    window.appearance = Appearance(window, apply_theme)
