"""The Windows picker can be slow to open. A cancelled pick has no side effects."""
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from PySide6.QtCore import QEvent, QObject
from PySide6.QtWidgets import QApplication, QVBoxLayout, QWidget

from business_scenes import SigningFooter
from finance_payments_ui import intake
from ui_controls import SalesFiles
from work_feedback_ui import WorkStrip


class PaintLog(QObject):
    def __init__(self, parent):
        super().__init__(parent)
        self.painted = []

    def eventFilter(self, target, event):
        if event.type() == QEvent.Type.Paint:
            self.painted.append(target.text())
        return False


class DailyFileFeedback(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.host = h = QWidget()
        self.addCleanup(h.close)
        h.resize(860, 545)
        h.production_tasks = Mock()
        h.closing = False
        h.sales = SalesFiles()
        h.work_strip = WorkStrip(h)
        layout = QVBoxLayout(h)
        layout.addWidget(h.sales)
        layout.addWidget(h.work_strip)
        self.capture = PaintLog(h)
        h.work_strip.title.installEventFilter(self.capture)
        h.show()
        self.app.processEvents()

    def check_cancel(self, call, label):
        before = []
        def pick(*args):
            # Synchronous snapshot BEFORE the Windows shell starts its modal loop.
            before.extend(self.capture.painted)
            return [], ''
        with patch('PySide6.QtWidgets.QFileDialog.getOpenFileNames', side_effect=pick) as picker:
            call()
        picker.assert_called_once()
        self.assertTrue(any('正在打开' in msg and label in msg for msg in before), before)
        self.assertTrue(self.host.work_strip.isHidden())
        self.assertFalse(self.host.work_strip.entries)
        self.host.production_tasks.submit.assert_not_called()

    def test_cancel_does_not_lose_selection_or_mark_files_changed(self):
        sales = self.host.sales
        sales.add_paths(['one.xlsx', 'two.xlsx'])
        sales.list.setCurrentRow(1)
        old = list(sales.paths)
        changed = Mock()
        sales.changed.connect(changed)
        with patch('PySide6.QtWidgets.QFileDialog.getOpenFileNames', return_value=([], '')):
            sales.choose()
        changed.assert_not_called()
        self.assertEqual(sales.paths, old)
        self.assertEqual(sales.list.currentRow(), 1)

    def test_sales_feedback_precedes_picker(self):
        self.check_cancel(self.host.sales.choose, '补货')

    def test_return_feedback_precedes_picker(self):
        footer = SimpleNamespace(host=self.host, current_heads=lambda: [{'oid':'a'}], _scope='batch')
        self.check_cancel(lambda: SigningFooter.import_signed_returns(footer), '回传')

    def test_finance_feedback_precedes_picker(self):
        page = QWidget(self.host)
        page.host = self.host
        page.checked = False
        page.action_heads = lambda: []
        self.check_cancel(lambda: intake(page), '付款')

    def test_later_work_feedback_kept_when_picker_returns(self):
        from work_feedback_ui import checking
        def callback(*args):
            checking(self.host, '原采购任务状态已更新')
            return [], ''
        with patch('PySide6.QtWidgets.QFileDialog.getOpenFileNames', side_effect=callback):
            self.host.sales.choose()
        self.assertEqual(self.host.work_strip.title.whole, '原采购任务状态已更新')

    def test_picker_exception_leaves_prior_selection_and_no_phantom_job(self):
        with patch('PySide6.QtWidgets.QFileDialog.getOpenFileNames', side_effect=OSError('不可用')):
            with self.assertRaisesRegex(OSError,'不可用'):
                self.host.sales.choose()
        self.assertTrue(self.host.work_strip.isHidden())
        self.assertFalse(self.host.work_strip.entries)
