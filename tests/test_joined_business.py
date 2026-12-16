from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from PySide6.QtWidgets import QApplication, QLineEdit, QWidget, QVBoxLayout, QTableView
from PySide6.QtCore import QItemSelectionModel

from joined_filter import Rule, Group, Field
from joined_filter_ui import bind_cells
from strategy_tables import Rows


class BusinessScopes(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app=QApplication.instance() or QApplication([])

    def setUp(self):
        self.dir=TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.parent=QWidget()
        self.parent.host=self.parent
        self.parent.path=Path(self.dir.name)/'synthetic.sqlite'
        self.parent.actor=QLineEdit('验收')
        self.addCleanup(self.parent.deleteLater)

    def test_targets_keep_all_adopted(self):
        from policy_workbench_editor import PolicyWorkbenchEditor
        from daily_plan_editor import KINDS,cells
        catalog=SimpleNamespace(stores={},products={},restricted=set())
        with patch('policy_workbench_editor.revision.load_draft',return_value=('local',None)):
            form=PolicyWorkbenchEditor(self.parent,catalog)
        data=[]
        keys=[]
        for i in range(20000):
            s='S%03d'%(i//500)
            k='0%05d'%i
            keys.append((s,k))
            qty='5' if i<213 else '1' if i<19900 else '0'
            item=dict(store=s,sku=k,target=qty,goal_type=KINDS[0],store_name='仓店'+s,name='饮品'+k,
                      id=str(i),auto_warehouse=True,source_row=i+2)
            form.review_rows.append(((s,k),item,''))
            data.append([True,*cells(item,'已核'),None,None,'待计算',None])
        form.target_model.reset(data)
        desk=form.targets
        desk.refresh()
        self.assertEqual(desk.proxy.rowCount(),20000)
        flags=QItemSelectionModel.SelectionFlag
        for i in (0,1,2,3,4,214,215,216):
            index=desk.proxy.mapFromSource(form.target_model.index(i,1))
            desk.view.selectionModel().select(index,flags.Select|flags.Rows)
        marks=form.batch_marks
        marks.mark()
        self.assertEqual(len(marks.keys),8)
        desk.joined.apply(Group((Rule('target','eq',('5',)),)))
        self.assertEqual(desk.proxy.allowed,set(range(213)))
        self.assertEqual(marks.indices(True),list(range(5)))
        self.assertEqual(marks.indices(False),list(range(5))+[214,215,216])
        self.assertEqual(marks.positive,19900)
        output=form.prepared_lines()[0]
        self.assertEqual([(row['store'],row['sku']) for row in output],keys[:19900])
        marks.clear()
        desk.joined.clear()
        self.assertEqual(desk.proxy.rowCount(),20000)
        self.assertEqual(form.prepared_lines()[0],output)

    def test_management_full_set_before_page(self):
        layout=QVBoxLayout(self.parent)
        view=QTableView()
        model=Rows(view)
        view.setModel(model)
        expected=list(range(19787,20000))
        checked=set()
        def cells(n): return (str(n).zfill(6),5 if n>=19787 else 1)
        def update():
            rows=bar.match_cells(range(20000),cells,lambda k:k,offset=1)
            model.replace(['编码','数量'],sorted(rows,reverse=True),cells,checked)
        bar=bind_cells('test.strategy',self.parent,layout,view,['编码','数量'],update,
                       offset=1,mapping={2:Field('amount','数量','number')})
        bar.apply(Group((Rule('amount','eq',('5',)),)))
        self.assertEqual(model.identities,expected[::-1])
        checked.update(model.identities)
        self.assertEqual((model.rowCount(),len(checked)),(200,213))
        model.show_page(2)
        self.assertEqual((model.rowCount(),model.key_at(12)),(13,19787))
        bar.clear()
        self.assertEqual(len(model.identities),20000)
        self.assertEqual(checked,set(expected))
