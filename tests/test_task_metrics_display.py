"""Exercise task metric presentation without opening a project or saving labels."""
import os
import unittest

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from PyQt5.QtWidgets import QApplication, QWidget

from libs.agent_tabs import TaskTabPage
from libs.agent_window import AgentTaskWindow
from libs.i18n import LANGUAGES, translate


class TaskMetricsDisplayTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_task_page_reports_both_averages_and_rework_counts_only_for_rework(self):
        page = TaskTabPage()
        self.addCleanup(page.close)
        tr = lambda key: translate(key, 'zh')
        summary = dict(total=5, remaining=2, rework_stats=dict(modified=11, added=2, deleted=8))
        page.setTiming(37.8, 1.6, tr, average_image=8.4)
        for kind in ('annotation', 'rework'):
            with self.subTest(kind=kind):
                page.setStatus(dict(state='running', kind=kind), summary, tr)
                self.assertEqual(['总耗时：00:00:37', '平均每张图片耗时：00:00:08.4',
                                  '平均每个框耗时：00:00:01.6'], page.timing.text().splitlines())
                self.assertEqual(kind != 'rework', page.rework_stats.isHidden())
        self.assertEqual(['修改框数：11', '新增框数：2', '删除框数：8'],
                         page.rework_stats.text().splitlines())

    def test_locale_switch_preserves_timing_and_marks_unclassified_edits(self):
        page = TaskTabPage()
        self.addCleanup(page.close)
        page.setStatus(dict(state='complete', kind='rework'), dict(
            total=1, remaining=0, rework_stats=dict(added=3, unclassified_images=1)), str)
        page.setTiming(10, None, str, average_image=2)
        for language in LANGUAGES:
            with self.subTest(language=language):
                tr = lambda key: translate(key, language)
                if language != 'en':
                    self.assertNotEqual('Average per image: {time}', tr('Average per image: {time}'))
                page.translate(tr)
                self.assertIn(tr('Average per image: {time}').format(time='00:00:02.0'), page.timing.text())
                self.assertIn(tr('Average per box: {time}').format(time='—'), page.timing.text())
                self.assertIn(tr('Added boxes: {count}').format(count=3), page.rework_stats.text())
                self.assertIn(tr('Unclassified edits: {count} image(s)').format(count=1), page.rework_stats.text())
                self.assertEqual(tr('Unclassified edits are not included in the box counts above.'),
                                 page.rework_stats.toolTip())

    def test_legacy_monitor_preserves_old_timing_call_and_clears_rework_state(self):
        host = QWidget()
        self.addCleanup(host.close)
        monitor = AgentTaskWindow(host, lambda: None)
        self.addCleanup(monitor.close)
        monitor.setTiming(11.0, 1.2, str)
        self.assertIn('Average per box: 00:00:01.2', monitor.timing.text())
        self.assertIn('Average per image: —', monitor.timing.text())
        monitor.setTiming(11.0, 1.2, str, average_image=3.3)
        self.assertIn('Average per image: 00:00:03.3', monitor.timing.text())
        monitor.setReworkStats(dict(deleted=7), str)
        self.assertFalse(monitor.rework_stats.isHidden())
        self.assertIn('Deleted boxes: 7', monitor.rework_stats.text())
        monitor.setReworkStats(None, str)
        self.assertTrue(monitor.rework_stats.isHidden())
        self.assertEqual('', monitor.rework_stats.text())
