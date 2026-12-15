"""Source UI composition and source-independent expectations for native Windows runs."""
import unittest
from dataclasses import replace
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication,QTableWidget,QVBoxLayout,QWidget,QLineEdit,QPushButton
from PySide6.QtTest import QTest
from joined_filter import Plan,Group,Rule,FilterError
from joined_filter_ui import FilterBar
from joined_fields import WAREHOUSE_SCOPES,catalog_result,warehouse_fields
from test_joined_filter import samples,FIELDS,MIX,FLOW,TAGS


class JoinedWidgets(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app=QApplication.instance() or QApplication([])
        if not hasattr(cls.app,'reading_settings'): cls.app.reading_settings={}

    def bar(self):
        self.root=QWidget()
        lay=QVBoxLayout(self.root)
        table=QTableWidget(10,len(FIELDS))
        table.setHorizontalHeaderLabels([f.title for f in FIELDS])
        fields=[replace(f,column=i) for i,f in enumerate(FIELDS)]
        bar=FilterBar('unittest',fields,self.root,table=table,pins=('tags','available'),
                      choices=lambda key:TAGS if key=='tags' else ())
        lay.addWidget(bar)
        lay.addWidget(table)
        bar.changed.connect(lambda:bar.accept(bar.plan.select(samples())))
        self.root.resize(980,630)
        self.root.show()
        self.addCleanup(self.root.close)
        QTest.qWait(35)
        return bar

    def test_first_draft_does_not_move_candidate_checkboxes(self):
        for w,h in [(1320,810),(918,470),(580,418)]:
            with self.subTest(width=w):
                b=self.bar()
                self.root.resize(w,h)
                b.open_field('tags')
                p=b.panel
                QTest.qWait(230)
                def centres():
                    return [p.listing.viewport().mapTo(self.root,p.listing.visualItemRect(p.listing.item(i)).center())
                            for i in range(2)]
                start=centres()
                for i in (0,1,0,1):
                    p.listing.setCurrentRow(i)
                    QTest.keyClick(p.listing,Qt.Key_Space)
                    QTest.qWait(50)
                    self.assertEqual(start,centres())
                    self.assertIn('草稿',b.full_summary)
                self.assertFalse(p.chosen)
                p.op.setCurrentIndex(p.op.findData('all'))
                QTest.qWait(285)
                self.assertEqual(start,centres())
                p.fold.click()
                QTest.qWait(50)
                b.open_tree()
                QTest.qWait(50)
                again=centres()
                p.listing.setCurrentRow(0)
                QTest.keyClick(p.listing,Qt.Key_Space)
                QTest.qWait(50)
                self.assertEqual(again,centres())
                p.cancel_button.click()
                self.assertIsNone(b.session.draft)
                self.assertFalse(b.plan)
                self.root.close()

    def test_late_reset_after_bar_disposal(self):
        import sys
        import shiboken6
        from unittest.mock import patch
        from joined_filter_ui import readonly_table
        parent=QWidget()
        layout=QVBoxLayout(parent)
        table=QTableWidget(1,1)
        bar=readonly_table('unittest.teardown',parent,layout,table,['商品'],base=lambda _:True)
        layout.addWidget(table)
        with patch.object(sys,'excepthook') as errors:
            shiboken6.delete(bar)
            table.setRowCount(0)
            table.model().modelReset.emit()
            QTest.qWait(15)
            errors.assert_not_called()
        parent.close()

    def test_header_and_combination(self):
        b=self.bar()
        h=b.heads[0].tools[7]
        h.click()
        panel=b.panel
        self.assertTrue(panel.isVisible())
        self.assertEqual(panel.spec.key,'tags')
        for i in range(2):
            panel.listing.item(i).setCheckState(Qt.CheckState.Checked)
        panel.apply_button.click()
        self.assertEqual(len(b.session.result.hits),7)
        b.open_field('tags')
        panel.op.setCurrentIndex(panel.op.findData('all'))
        panel.apply_button.click()
        self.assertEqual(b.session.result.hits,(1,9))
        b.open_tree()
        panel.fold.click()
        self.assertIsNotNone(b.session.draft)
        b.open_tree()
        panel.cancel_button.click()
        self.assertEqual(b.session.result.hits,(1,9))
        b.undo.click()
        self.assertEqual(len(b.session.result.hits),7)
        b.clear_button.click()
        self.assertFalse(b.plan)
        b.apply(MIX)
        self.assertEqual(b.session.result.hits,(1,3,7,9,10))
        b.logic.click()
        self.assertEqual(b.session.result.hits,(1,))
        b.undo.click()
        b.open_field('warehouse')
        panel.paste.setPlainText('山东仓')
        panel.apply_button.click()
        self.assertEqual(b.session.result.hits,(1,3,9))
        self.assertEqual(b.session.result.pending,(6,))

    def test_builder_and_keyboard(self):
        b=self.bar()
        b.open_tree()
        p=b.panel
        p.add_group(())
        p.value('available',None,(0,))
        p.op.setCurrentIndex(p.op.findData('le'))
        p.entry.setText('0')
        p.submit(True)
        p.value('inbound',None,(0,))
        p.entry.setText('0')
        p.submit(True)
        p.submit()
        self.assertEqual(b.session.result.hits,(1,7))
        p=b.editor()
        p.browse()
        s=p.body.findChild(QLineEdit,'joinedFieldSearch')
        s.setText('货号')
        QTest.keyClick(s,Qt.Key.Key_Return)
        self.assertEqual(p.spec.key,'sku')
        self.root.resize(500,380)
        QTest.qWait(40)
        self.assertGreaterEqual(p.width(),440)
        self.assertTrue(p.rect().contains(p.apply_button.geometry()))
        p.paste.setPlainText('09')
        p.fold.click()
        b.open_tree()
        self.assertEqual(p.paste.toPlainText(),'09')
        QTest.keyClick(p.paste,Qt.Key.Key_Escape)
        QTest.qWait(35)
        self.assertFalse(p.isVisible())
        self.assertEqual(b.session.result.hits,(1,7))

    def test_store_picker(self):
        from policy_editor_ui import Picker
        picker=Picker('门店',('门店名称','门店编码','供货仓'))
        self.addCleanup(picker.close)
        picker.set_rows([(str(i),(f'样本{i}',f'{i:04}','山东仓' if i%2==0 else '河北仓')) for i in range(105)])
        picker.select(['0','101'])
        b=picker.joined
        b.apply(Group((Rule(b.fields[-1].key,'in',('山东仓',)),)))
        self.assertEqual(len(picker.matches),53)
        self.assertEqual(set(picker.checked),{'0','101'})
        picker.turn(1)
        self.assertEqual(picker.page_keys(),['100','102','104'])
        picker.all_matches.click()
        self.assertEqual(len(picker.checked),54)
        b.clear()
        self.assertEqual(len(picker.matches),105)
        self.assertEqual(len(picker.checked),54)

    def test_product_catalog(self):
        from test_product_catalog import row,archive,HB,SD,DAY
        from product_catalog import Catalog,Query
        a=row('0011',tags='饮料',基本售价=8)
        b=row('0011',tags='节庆',基本售价=3)
        c=row('0012',tags='饮料,节庆',基本售价=3)
        d=row('0013',基本售价=3)
        d.pop('商品标签')
        catalog=Catalog({SD:archive(SD,a), HB:archive(HB,b,c,d)}, {},DAY,{})
        tag=Rule('tags','any',('饮料',))
        price=Rule('price','le',('5',))
        def run(tree,spec=Query()):
            return catalog_result(catalog,catalog.query(spec),Plan(warehouse_fields(),tree,scopes=WAREHOUSE_SCOPES),spec,'')
        r=run(Group((tag,price)))
        self.assertEqual((r.hits,r.pending),(('0012',),('0013',)))
        self.assertEqual(run(Group((tag,)),Query(price=(None,5))).hits,('0012',))
        self.assertEqual(run(Group((Group((tag,),scope=SD),Group((price,),scope=HB)))).hits,('0011',))
        self.assertEqual(run(Group((tag,),scope='both')).hits,())
        self.assertEqual(set(run(Group()).hits),set(catalog.products))
