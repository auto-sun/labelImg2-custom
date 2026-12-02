"""Native workspace chrome inspired by the approved task-tab prototype."""
from PyQt5.QtCore import QEvent, QSize, Qt
from PyQt5.QtGui import QBrush, QColor, QPalette, QPen
from PyQt5.QtWidgets import QGridLayout, QSizePolicy, QStyle, QWidget

from .fileView import CFileItemEditDelegate


_SELECTION = QColor('#deebfa')
_SELECT_BORDER = QColor('#6090bc')
_ANNOTATED = QColor('#f2f4f7')

_TOOLBAR = """
    QToolBar {
        background: #f2f3f5;
        border: 0;
        border-bottom: 1px solid #d7dce2;
        padding: 1px 3px;
        spacing: 2px;
    }
    QToolBar::separator { width: 1px; margin: 4px; background: #d7dce2; }
    QToolBar QToolButton { min-height: 22px; padding: 2px; }
    QToolBar QToolButton:hover { background: #e2edf8; border-radius: 2px; }
    QToolBar QToolButton:checked { background: #dceaf8; border-radius: 2px; }
"""

_DOCK = """
    QDockWidget::title {
        background: #eef1f4;
        color: #364453;
        text-align: left;
        padding: 4px 6px;
    }
"""

_DOCK_BUTTON = """
    QToolButton {
        min-height: 18px;
        padding: 2px 5px;
        border: 1px solid #d5dce4;
        border-radius: 3px;
        background: #fafbfc;
    }
    QToolButton:hover { background: #eef5fc; border-color: #b9cde2; }
    QToolButton:focus { border-color: #7da1c6; }
    QToolButton:pressed, QToolButton:checked { background: #ddebf9; }
"""


class _FilePaletteDelegate(CFileItemEditDelegate):
    """Restyle neutral rows without touching file states or model roles."""

    def initStyleOption(self, option, index):
        super().initStyleOption(option, index)
        if option.backgroundBrush.color() == QColor(Qt.lightGray):
            option.backgroundBrush = QBrush(_ANNOTATED)

    def paint(self, painter, option, index):
        super().paint(painter, option, index)
        model = index.model()
        if (option.state & QStyle.State_Selected
                and not model.isAgentLocked(index)
                and not model.isConfirmed(index) and not model.isFlagged(index)):
            painter.save()
            painter.setPen(QPen(_SELECT_BORDER))
            painter.drawRect(option.rect.adjusted(1, 1, -1, -1))
            painter.restore()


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
        available=max(170,self.width())
        row=column=used=0
        slots=[]
        for button in self._controls:
            width=min(available,button.sizeHint().width())
            if not self._compact and used and used+width>available:
                row+=1
                column=used=0
            slots.append((row,column,width))
            column+=1
            used+=width+self._grid.spacing()
        slots=tuple(slots)
        if slots==self._slots:
            return
        self._slots=slots
        for button in self._controls:
            self._grid.removeWidget(button)
        for column in range(len(self._controls)):
            width = self._controls[column].sizeHint().width() if self._compact and column != 1 else 0
            self._grid.setColumnMinimumWidth(column,width)
        for button,(row,column,_) in zip(self._controls,slots):
            self._grid.addWidget(button,row,column)
        # Widths are used only for deciding when to wrap. Let the Qt grid
        # shrink, rather than reporting every button width to QDockWidget.
        self.updateGeometry()


def _set_selection_palette(view):
    palette = view.palette()
    for group in (QPalette.Active, QPalette.Inactive):
        palette.setColor(group, QPalette.Base, QColor('#fcfdfe'))
        palette.setColor(group, QPalette.AlternateBase, QColor('#f0f3f7'))
        palette.setColor(group, QPalette.Highlight, _SELECTION)
        palette.setColor(group, QPalette.HighlightedText, QColor('#24354a'))
    view.setPalette(palette)


def apply_workspace_style(window):
    """Adjust local Qt widgets only; keep native window and menu appearance."""
    if getattr(window, '_workspace_style_applied', False):
        return
    if window.palette().color(QPalette.Window).lightness() < 128:
        return  # Follow the platform palette when the application is dark.

    for toolbar in (window.tools, window.editTools):
        toolbar.setIconSize(QSize(20, 20))
        toolbar.setStyleSheet(_TOOLBAR)
    for widget in (window.autoAnnotationConfidenceSpinBox, window.boxTypeComboBox,
                   window.zoomWidget):
        widget.setMinimumHeight(max(26, widget.minimumHeight()))

    for dock in (window.dock, window.filedock):
        dock.setStyleSheet(_DOCK)
        dock.widget().layout().setContentsMargins(4, 4, 4, 4)
        dock.widget().layout().setSpacing(4)

    controls = (window.editButton, window.classFileButton,
                window.labelShortcutSettingsButton)
    dock_layout = window.dock.widget().layout()
    for button in controls:
        dock_layout.removeWidget(button)
        button.setIconSize(QSize(14, 14))
        button.setStyleSheet(_DOCK_BUTTON)
    control_row = _ButtonRow(window.dock.widget(), controls)
    window.dockControlRow = control_row
    control_row.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
    dock_layout.insertWidget(0, control_row)

    for view in (window.labelList, window.fileListView):
        _set_selection_palette(view)
    window.fileListView.setItemDelegateForColumn(
        0, _FilePaletteDelegate(window.fileListView))
    window.labelList.header().setStyleSheet("""
        QHeaderView::section {
            background: #f3f5f7;
            color: #3c4956;
            border: 0;
            border-right: 1px solid #e0e5eb;
            border-bottom: 1px solid #d5dce3;
            padding: 4px 6px;
        }
    """)
    window.labelStatisticsGroup.setStyleSheet("""
        QGroupBox {
            background: #f7f8fa;
            border: 1px solid #dce2e8;
            border-radius: 2px;
            margin-top: 0.7em;
        }
        QGroupBox::title {
            subcontrol-origin: margin;
            subcontrol-position: top left;
            left: 6px;
            padding: 0 4px;
            color: #3c4956;
        }
    """)
    window._workspace_style_applied = True
