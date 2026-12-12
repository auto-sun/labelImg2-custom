"""Single set of operation bindings shared by the main editor and task tabs."""
from PyQt5.QtCore import Qt
from PyQt5.QtGui import QKeySequence
from PyQt5.QtWidgets import (QAction, QDialog, QDialogButtonBox, QFormLayout,
                             QKeySequenceEdit, QMessageBox, QScrollArea, QShortcut,
                             QVBoxLayout, QWidget)

from .labelShortcutDialog import canonical_shortcut as keytext

CANVAS = {'Left': '←', 'Right': '→', 'Up': '↑', 'Down': '↓',
          'Z': '↶ 0.1 rad', 'X': '↶ 0.01 rad', 'C': '↷ 0.01 rad',
          'V': '↷ 0.1 rad', 'F': '↷ 90°', 'N': 'Toggle rectangles',
          'B': 'Toggle centres'}
FIXED = ('Tab', 'Shift+Tab', 'Backtab', 'Esc', 'Return', 'Enter', 'Alt+F4')


class OperationKeys:
    def __init__(self, window):
        self.w = window
        self.actions = {}
        self.defaults = {}
        for action in window.findChildren(QAction, options=Qt.FindDirectChildrenOnly):
            name = action.property('operationId')
            if not name or not (action.shortcuts() or name in (
                    'Restart Software', '选择类别文件...', '自动标注', '标注当前图', '生成空标签',
                    'User Guide', 'Create\nRectBox', 'Create\nRotatedRBox', 'Check for Updates')):
                continue
            self.actions[name] = action
            self.defaults[name] = keytext(action.shortcut())
        self.defaults.update({k: k for k in [*CANVAS, 'R', 'Ctrl+Shift+L']})
        self.bindings = dict(self.defaults)
        self.load(window.settings.get('operationKeys', {}))
        window.menus.settings.addAction('Operation shortcuts…', self.show)

    def remap(self, original):
        for name, default in self.defaults.items():
            if original == default:
                return self.bindings[name]
        return original

    def reserved(self):
        keys = {k: k for k in FIXED}
        keys.update({v: k for k, v in self.bindings.items() if v})
        return keys

    def load(self, saved, persist=False):
        chosen = dict(self.defaults)
        used = {keytext(k) for k in FIXED}
        if persist:
            used.update(keytext(r['shortcut']) for r in self.w.labelShortcutMappings)
        for name, old in self.defaults.items():
            value = keytext(saved.get(name, old)) if isinstance(saved, dict) else old
            if value and (value in used or QKeySequence(value).count() != 1):
                if persist:
                    raise ValueError(value)
                if saved:
                    return self.load({})
                raise ValueError('Conflicting default: ' + value)
            if value == 'Del' and old != 'Del':
                if persist:
                    raise ValueError(value)
                return self.load({})
            chosen[name] = value
            used.add(value)
        self.bindings = chosen
        manager = getattr(getattr(self.w, 'agentSession', None), 'managed', None)
        for name, action in self.actions.items():
            sequence = QKeySequence(chosen[name])
            if manager and manager.tabs.activeTask:
                manager._main_shortcuts = [(a, s) for a, s in manager._main_shortcuts if a is not action]
                if chosen[name]:
                    manager._main_shortcuts.append((action, [sequence]))
            else:
                action.setShortcut(sequence)
        for shortcuts, key in ((self.w.paintLabelsShortcuts, 'Ctrl+Shift+L'),
                               (self.w.toggleVisibilityShortcuts, 'R')):
            for shortcut in shortcuts:
                shortcut.setKey(QKeySequence(chosen[key]))
        self.apply_to(self.w)
        # The destructive file-list Delete is deliberately independent of
        # remapping box deletion to a frequently typed letter.
        if persist:
            self.w.settings['operationKeys'] = chosen
            self.w.settings.save()

    def apply_to(self, root):
        from .canvas import Canvas
        for canvas in root.findChildren(Canvas):
            canvas.operationKeys = {QKeySequence(self.bindings[key])[0]: QKeySequence(key)[0]
                                    for key in CANVAS if self.bindings[key]}
            canvas.operationReserved = self.reserved()
        for shortcut in root.findChildren(QShortcut):
            original = shortcut.property('operationKey')
            if original:
                shortcut.setKey(QKeySequence(self.remap(keytext(original))))

    def show(self):
        tr = self.w.agentSession.tr_ui
        dialog = QDialog(self.w)
        dialog.setWindowTitle(tr('Operation shortcuts…'))
        layout = QVBoxLayout(dialog)
        scroll, container = QScrollArea(), QWidget()
        form = QFormLayout(container)
        editors = {}
        for name, value in self.bindings.items():
            if name in self.actions:
                label = self.actions[name].text().replace('&', '').replace('\n', ' ')
            else:
                label = tr(CANVAS.get(name, 'Toggle box label visibility' if name != 'R' else 'Toggle boxes'))
            editors[name] = QKeySequenceEdit(QKeySequence(value))
            form.addRow(label, editors[name])
        scroll.setWidget(container)
        scroll.setWidgetResizable(True)
        layout.addWidget(scroll)
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel | QDialogButtonBox.RestoreDefaults)
        buttons.rejected.connect(dialog.reject)
        buttons.button(QDialogButtonBox.RestoreDefaults).clicked.connect(
            lambda: [edit.setKeySequence(QKeySequence(self.defaults[name])) for name, edit in editors.items()])
        def save():
            try:
                self.load({name: keytext(ed.keySequence()) for name, ed in editors.items()}, True)
                dialog.accept()
            except ValueError as exc:
                QMessageBox.warning(dialog, dialog.windowTitle(), tr('Shortcut conflict') + ': ' + str(exc))
        buttons.accepted.connect(save)
        layout.addWidget(buttons)
        dialog.resize(510, min(640, self.w.height()))
        dialog.exec_()
