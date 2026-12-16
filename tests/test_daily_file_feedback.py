"""The Windows picker can be slow to open. A cancelled pick has no side effects."""
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from PySide6.QtCore import QEvent, QObject
from PySide6.QtWidgets import QApplication, QLabel, QVBoxLayout, QWidget

from business_scenes import SigningFooter
from finance_payments_ui import intake
from fulfillment_desk import FulfillmentDesk
from fulfillment_layout import OrderLayout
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

    def navigation(self):
        guide = QLabel('总览 · 确认前请核对')
        guide.setAccessibleName('原范围')
        self.host.layout().addWidget(guide)
        log = PaintLog(guide)
        guide.installEventFilter(log)
        self.app.processEvents()
        desk = SimpleNamespace(
            host=self.host, guidance=guide, stage=None, current=object(),
            pages={}, switch=Mock(), get_page=Mock(),
        )
        desk.opening = lambda title: FulfillmentDesk.opening(desk, title)
        return desk, log

    def test_stage_navigation_paints_before_lazy_page_and_keeps_new_guide(self):
        desk, log = self.navigation()
        def resolve(stage):
            self.assertIn('正在打开付款／采购', log.painted[-1])
            self.assertEqual(log.painted[-1], desk.guidance.accessibleName())
            desk.guidance.setText('付款／采购 · 请核对实际付款凭据')
            desk.guidance.setAccessibleName('新范围')
        desk.switch.side_effect = resolve
        FulfillmentDesk.navigate(desk, 'payment')
        desk.switch.assert_called_once_with('payment')
        self.assertIn('实际付款凭据', desk.guidance.text())
        self.assertEqual(desk.guidance.accessibleName(), '新范围')
        self.host.production_tasks.submit.assert_not_called()

    def test_failed_navigation_and_separate_dialog_restore_original_guide(self):
        desk, log = self.navigation()
        desk.switch.side_effect = RuntimeError('读取失败')
        with self.assertRaisesRegex(RuntimeError, '读取失败'):
            FulfillmentDesk.navigate(desk, 'receipt')
        self.assertIn('正在打开收货核对', log.painted[-1])
        self.assertEqual(desk.guidance.text(), '总览 · 确认前请核对')
        self.assertEqual(desk.guidance.accessibleName(), '原范围')
        FulfillmentDesk.open_auto_tasks(desk)
        self.assertIn('正在打开自动下单任务', log.painted[-1])
        desk.get_page.return_value.auto_tasks.assert_called_once_with(source=desk.current)
        self.assertEqual(desk.guidance.text(), '总览 · 确认前请核对')
        self.assertEqual(desk.guidance.accessibleName(), '原范围')

    def test_no_misleading_open_during_review_or_close_or_same_stage(self):
        desk, log = self.navigation()
        log.painted.clear()
        FulfillmentDesk.navigate(desk, None)
        desk.current = desk.pages['jst'] = SimpleNamespace(reviewing=True)
        FulfillmentDesk.navigate(desk, 'payment')
        desk.current.reviewing = False
        desk.host.closing = True
        FulfillmentDesk.navigate(desk, 'receipt')
        FulfillmentDesk.open_auto_tasks(desk)
        desk.switch.assert_not_called()
        desk.get_page.assert_not_called()
        self.assertFalse(log.painted)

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

    def batch(self, action, expected, allowed):
        page = QWidget(self.host)
        page.host = self.host
        self.host.home_console = Mock()
        def check_scope():
            # The acknowledgement must already have been painted even if
            # reading the current cross-page selection now blocks.
            self.assertTrue(any(expected in text for text in self.capture.painted), self.capture.painted)
            self.assertFalse(self.host.work_strip.entries)
            return allowed
        return SimpleNamespace(page=page, batch_action_matches=check_scope,
                               next_scope=SimpleNamespace(text=lambda:action),
                               continuation_refs={('A','SD')}, next_decision=('pay-batch',('K',)),
                               returns_to_issue=({'oid':'A','warehouse':'SD'},))

    def test_initial_issue_checks_before_review_and_refuses_changed_scope(self):
        view = self.batch('', '正在核对 1 张回传仓单', False)
        with patch('operations_ui.adopt') as adopt:
            OrderLayout.review_returns(view)
            adopt.assert_not_called()
            self.assertTrue(self.host.work_strip.isHidden())
            self.capture.painted.clear()
            view = self.batch('', '正在核对 1 张回传仓单', True)
            OrderLayout.review_returns(view)
            adopt.assert_called_once_with(view.page,self.host,view.returns_to_issue,initial_returns=True)
        self.assertTrue(self.host.work_strip.isHidden())
        self.host.production_tasks.submit.assert_not_called()

    def test_payment_handoff_paints_before_resolution_and_native_picker(self):
        view = self.batch('批量导入财务付款单 1 张', '文件选择前，正在核对仓单', True)
        route = self.host.home_console.decisions.open
        route.side_effect = lambda key: intake(view.page, requested=view.returns_to_issue)
        self.check_cancel(lambda:OrderLayout.follow_handoff(view), '财务付款单')
        route.assert_called_once_with(view.next_decision)

    def test_retained_payment_never_promises_a_picker_or_reopens_invalid_scope(self):
        view = self.batch('核对并确认付款 1 张', '正在核对本批范围', False)
        OrderLayout.follow_handoff(view)
        self.host.home_console.decisions.open.assert_not_called()
        self.assertFalse(any('文件选择' in text for text in self.capture.painted))
        self.assertTrue(self.host.work_strip.isHidden())
        self.host.production_tasks.submit.assert_not_called()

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
