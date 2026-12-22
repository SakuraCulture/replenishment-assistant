"""The visible page has no authority over the quantities or document scope."""
import copy
import os
import unittest

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from PySide6.QtCore import QModelIndex, Qt
from PySide6.QtWidgets import QApplication, QVBoxLayout, QWidget
from PySide6.QtTest import QTest

from review_paging import Paging, review_grid


class PageTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.window = QWidget()
        layout = QVBoxLayout(self.window)
        self.rows = [[f'00{i:05}', i, None if i % 2 else 0] for i in range(613)]
        self.table, self.model = review_grid(self.window, ['编码', '数量', '上次数量'], self.rows)
        layout.addWidget(self.table)
        self.panel = Paging(self.table, self.model)
        layout.addWidget(self.panel)
        self.window.resize(760, 420)
        self.window.show()
        self.app.processEvents()

    def tearDown(self):
        self.window.close()
        self.window.deleteLater()
        self.app.processEvents()

    def test_walk_every_page_and_jump(self):
        m, p = self.model, self.panel
        self.assertEqual((m.pages, m.page, m.rowCount()), (4, 1, 200))
        self.assertFalse(p.previous.isEnabled())
        seen = []
        for page in range(1, 5):
            self.assertEqual(m.page, page)
            self.assertEqual(m.headerData(0, Qt.Orientation.Vertical), 1 + len(seen))
            self.assertEqual(m.headerData(2, Qt.Orientation.Horizontal), '上次数量')
            for row in range(m.rowCount()):
                seen.append([m.index(row, col).data() for col in range(m.columnCount())])
            if page < 4:
                QTest.mouseClick(p.next, Qt.MouseButton.LeftButton)
        self.assertFalse(p.next.isEnabled())
        self.assertEqual(m.rowCount(), 13)
        self.assertEqual(seen, [[sku, str(qty), '未确认' if saved is None else '0']
                                 for sku, qty, saved in self.rows])
        self.assertIsNone(m.index(13, 0).data())
        self.assertIsNone(m.data(QModelIndex()))
        self.assertEqual(m.rowCount(m.index(0, 0)), 0)
        p.jump.setValue(2)
        self.assertEqual(m.index(0, 1).data(), '200')
        QTest.mouseClick(p.previous, Qt.MouseButton.LeftButton)
        self.assertEqual(m.index(0, 1).data(), '0')

    def test_all_matches_and_hidden_page_selections(self):
        m, p = self.model, self.panel
        p.jump.setValue(4)
        m.select(None, '0000612')
        self.assertEqual((m.rowCount(), m.page), (1, 1))
        self.assertEqual(m.index(0, 1).data(), '612')
        self.assertTrue(p.isHidden())
        m.select(None, 'no-match')
        self.assertEqual((m.rowCount(), len(m.indices)), (0, 0))
        m.select(None, '')
        self.assertFalse(p.isHidden())
        m.refine = lambda rows, indices: [i for i in indices if rows[i][1] % 2 == 0]
        m.select(range(3, 613), '')
        self.assertEqual(len(m.indices), 305)
        m.show_page(90)
        self.assertEqual((m.page, m.rowCount(), m.index(0, 1).data()), (2, 105, '404'))
        m.filter('0000612')
        self.assertEqual((m.page, m.rowCount(), m.index(0, 1).data()), (1, 1, '612'))
        m.select([], '')
        self.assertFalse(m.rows)
        self.assertEqual(len(self.rows), 613)

    def test_duplicate_rows_and_replacing_a_shorter_source(self):
        m = self.model
        m.replace([['0007', -9, None]] * 201)
        m.show_page(2)
        self.assertEqual(len(m.indices), 201)
        self.assertEqual(m.index(0, 1).data(Qt.ItemDataRole.ToolTipRole), '-9')
        self.assertEqual(m.headerData(0, Qt.Orientation.Vertical), 201)
        m.replace([['0008', 0, 0]])
        m.select(None, '')
        self.assertEqual((m.page, m.pages, m.rowCount()), (1, 1, 1))
        self.assertEqual(m.index(0, 0).data(), '0008')

    def test_table_is_bounded_for_sixty_thousand_rows(self):
        m = self.model
        m.replace([[str(i), i, 0] for i in range(60000)])
        self.assertEqual((len(m.indices), m.pages, m.rowCount()), (60000, 300, 200))
        m.show_page(300)
        self.assertEqual(m.index(199, 1).data(), '59999')
        self.assertGreater(self.table.verticalHeader().minimumWidth(),
                           self.table.fontMetrics().horizontalAdvance('60000'))
        m.select(None, '59999')
        self.assertEqual(m.index(0, 1).data(), '59999')


class DocumentScopeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_four_documents_restricted_view_does_not_change_save_scope(self):
        from lifecycle_ui import Review
        from test_jst_payment import DirectPayment
        import jst_payment
        f = DirectPayment()
        f.setUp()
        self.addCleanup(f.tearDown)
        plan = jst_payment.prepare(f.path, f.entries)
        for i, entry in enumerate(plan['plans']):
            raw = entry['differences'][0]
            extra = []
            for n in range(251):
                row = list(raw)
                row[2:4] = [f'00{i}{n:04}', f'item-{i}-{n}']
                row[6] = 0 if n % 2 else -1
                extra.append(row)
            entry['differences'] = extra
        before = copy.deepcopy(plan)
        review = Review(None, plan)
        self.addCleanup(review.deleteLater)
        self.addCleanup(review.close)
        review.show()
        self.app.processEvents()
        m = review.model
        self.assertEqual((len(m.indices), m.pages, m.rowCount()), (1004, 6, 200))
        jump = review.goods_pages.jump
        jump.setFocus()
        jump.selectAll()
        QTest.keyClicks(jump, '6')
        QTest.keyClick(jump, Qt.Key.Key_Return)
        self.assertTrue(review.isVisible())
        self.assertEqual(m.page, 6)
        self.assertEqual(m.rowCount(), 4)
        self.assertFalse(review.save.isEnabled())
        review.search.setText('item-3-250')
        self.assertEqual(m.rowCount(), 1)
        self.assertEqual(m.index(0, 2).data(), '0030250')
        self.assertTrue(review.goods_pages.isHidden())
        review.scope_tree.setCurrentItem(review.scope_tree.topLevelItem(0).child(0).child(0))
        self.assertEqual((len(m.indices), m.page), (251, 1))
        review.category.setCurrentText('数量变化')
        self.assertEqual(len(m.indices), 126)
        self.assertIn('本批全部 4 份', review.view_scope.text())
        review.complete.setChecked(True)
        self.assertTrue(review.save.isEnabled())
        self.assertEqual(plan, before)
