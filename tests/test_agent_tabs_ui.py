import os
import unittest

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from PyQt5.QtCore import Qt
from PyQt5.QtGui import QImage
from PyQt5.QtWidgets import QApplication, QDockWidget, QLabel, QMainWindow, QTabBar

from libs.agent_tabs import CreateAgentTaskDialog, TaskTabPage, TaskTabWorkspace
from libs.i18n import LANGUAGES, translate


class AgentTabUITest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.window = QMainWindow()
        self.main = QLabel('Canvas')
        self.window.setCentralWidget(self.main)
        self.label_dock = QDockWidget('Labels', self.window)
        self.file_dock = QDockWidget('Files', self.window)
        for dock in (self.label_dock, self.file_dock):
            dock.setWidget(QLabel('Dock'))
            self.window.addDockWidget(Qt.RightDockWidgetArea, dock)
        self.file_dock.hide()
        self.workspace = TaskTabWorkspace(
            self.window, self.main, (self.label_dock, self.file_dock), lambda text: text)
        self.window.setCentralWidget(self.workspace)
        self.window.show()
        self.addCleanup(self.window.close)

    def test_tab_close_button_requests_permission_to_hide_the_page(self):
        first = TaskTabPage()
        second = TaskTabPage()
        first.preview.showBox(1, 'person', ((0, 0), (2, 0), (2, 2), (0, 2)))
        stopped = []
        first.stopRequested.connect(lambda: stopped.append(True))
        self.workspace.showTask('one', 'Task 1', first)
        self.workspace.showTask('two', 'Task 2', second)
        self.assertTrue(self.label_dock.isHidden())
        self.assertTrue(self.file_dock.isHidden())
        self.assertEqual('two', self.workspace.activeTask)
        self.workspace.hideTask('one')
        self.assertEqual('two', self.workspace.activeTask)
        self.assertEqual(2, self.workspace.tabbar.count())
        self.workspace.showTask('one', 'Task 1', first)
        self.assertEqual(1, len(first.preview.boxes))
        index = self.workspace.tabbar.currentIndex()
        close = self.workspace.tabbar.tabButton(index, QTabBar.RightSide)
        self.assertFalse(close.icon().isNull())
        requested = []
        self.workspace.closeRequested.connect(requested.append)
        close.click()
        self.assertEqual(['one'], requested)
        self.assertEqual('one', self.workspace.activeTask)
        self.workspace.closeRequested.connect(self.workspace.hideTask)
        close.click()
        self.assertEqual('', self.workspace.activeTask)
        self.assertEqual([], stopped)
        self.assertIs(self.main, self.workspace.stack.currentWidget())
        self.assertFalse(self.label_dock.isHidden())
        self.assertTrue(self.file_dock.isHidden())

    def test_create_dialog_switches_eligible_images(self):
        first, second, third = 'new-item.png', 'existing.png', 'second-new.png'
        dialog = CreateAgentTaskDialog(
            self.window, lambda text: text, 'Task 3', [first, second, third],
            disabled_by_mode={'annotation': {second: 'Has label'},
                              'rework': {first: 'No label', third: 'No label'}},
            selected_paths=[first], focus_path=first)
        self.assertEqual({'name': 'Task 3', 'kind': 'annotation', 'instructions': '', 'paths': [first]},
                         dialog.values())
        self.assertEqual(3, dialog.picker.view.model().rowCount())
        self.assertTrue(dialog.create_button.isEnabled())
        dialog.rework.setChecked(True)
        self.assertEqual('rework', dialog.values()['kind'])
        self.assertFalse(dialog.create_button.isEnabled())
        dialog.picker.select_all.click()
        self.assertEqual([second], dialog.values()['paths'])
        dialog.picker.select_all.click()
        self.assertFalse(dialog.create_button.isEnabled())

    def test_task_page_has_separate_preview_labels_and_completed_rows(self):
        page = TaskTabPage()
        page.setFiles(['a.png', 'b.png'])
        tr = lambda text: text
        page.setStatus(dict(state='running', kind='annotation'),
                       dict(total=2, remaining=1), tr)
        page.preview.showBox(1, 'person', ((0, 0), (2, 0), (2, 2), (0, 2)))
        self.assertEqual('person (1)', page.labels.item(0).text())
        page.updateRows([dict(seq=0, state='annotated'), dict(seq=1, state='pending')], 1, tr)
        self.assertTrue(page.files.item(0).flags() & Qt.ItemIsSelectable)
        self.assertTrue(page.files.item(1).flags() & Qt.ItemIsSelectable)
        self.assertTrue(page.files.item(1).text().startswith('▶ '))
        page.setStatus(dict(state='stopped', kind='annotation'),
                       dict(total=2, remaining=1), tr)
        self.assertFalse(page.stop.isEnabled())
        self.assertFalse(page.reopen.isHidden())

        page.translate(lambda key: translate(key, 'zh'))
        self.assertEqual('已保存 · a.png', page.files.item(0).text())
        self.assertEqual('已停止', page.badge.text())
        for language in LANGUAGES:
            label = translate('Images processed: {done}/{total}', language).format(done=1, total=2)
            self.assertIn('1/2', label)

    def test_default_browse_yields_to_live_but_a_clicked_frame_stays_pinned(self):
        page = TaskTabPage()
        self.workspace.showTask('one', 'Task 1', page)
        page.setFiles(['first.png', 'second.png'])
        tr = lambda text: text
        image = QImage(20, 20, QImage.Format_RGB32)
        thumb = QImage(40, 10, QImage.Format_RGB32)
        points = ((0, 0), (2, 0), (2, 2), (0, 2))
        page.browseRequested.connect(lambda row, pin: page.showReadOnly(
            row, thumb, [('saved', points)] if row == 0 else [], pin=pin))
        page.setStatus(dict(state='queued', kind='annotation'), dict(total=2, remaining=2),
                       lambda key: translate(key, 'zh'))
        self.assertEqual('当前没有预览标签', page.labels.item(0).text())
        page.setStatus(dict(state='queued', kind='annotation'), dict(total=2, remaining=2), tr)
        page.openDefaultPreview()
        self.assertEqual(0, page.files.currentRow())
        self.assertIs(thumb, page.browse.image)
        self.assertEqual('saved (1)', page.labels.item(0).text())
        self.assertTrue(page.browse_live.isHidden())
        page.preview.setImage(image, (20, 20))
        page.updateRows([], 0, tr)
        self.assertIs(page.preview, page.views.currentWidget())
        page.requestReview(page.files.item(1))
        self.assertIs(page.browser, page.views.currentWidget())
        self.assertEqual(1, page.files.currentRow())
        self.assertFalse(page.browse_live.isHidden())
        page.appendFiles(['third.png'])
        page.preview.showBox(1, 'live', points)
        page.updateRows([dict(seq=1, state='annotated')], 2, tr)
        self.assertEqual(1, page.files.currentRow())
        self.assertEqual('No boxes to preview yet', page.labels.item(0).text())
        page.browse_live.click()
        self.assertEqual(2, page.files.currentRow())
        self.assertEqual('live (1)', page.labels.item(0).text())
