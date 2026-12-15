import copy
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from types import SimpleNamespace
from PySide6.QtWidgets import QApplication, QWidget
from PySide6.QtCore import Qt
from joined_filter import Group,Rule,Field,Plan
from test_preissue import row,result
import work_repository as wr


class DailyFilters(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app=QApplication.instance() or QApplication([])

    def setUp(self):
        self.temp=TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.host=h=QWidget()
        h.work_repository=wr.Repository(Path(self.temp.name))
        h.states={'S1':{'state':'已完成','name':'合成店'}}
        h.readonly=h.input_dirty=False
        h.job_day=wr.today()
        h.preissue_drafts={}
        h.results={'S1':result([dict(row(str(i),i+1,1,i+1),K=i-1,L=i%2*3) for i in range(6)])}
        self.addCleanup(h.deleteLater)

    def test_left_groups_column_and_scope(self):
        from preissue_ui import FinalListDialog
        source=copy.deepcopy(self.host.results)
        d=FinalListDialog(self.host,['S1'],group='all')
        self.addCleanup(d.deleteLater)
        model=d.model
        before=[(model.key(i),model.qty(i),model.column_value(i,11),model.risk_text(i)) for i in range(6)]
        check={model.key(i) for i in (1,3,4)}
        model.checked.update(check)
        d.joined.apply(Group((Rule('available','le',('0',)),Rule('inbound','gt',('0',)))))
        self.assertEqual(set(d.shown()),{('S1','1')})
        d.joined.change_mode()
        self.assertEqual(set(d.shown()),{('S1',i) for i in ('0','1','3','5')})
        d.joined.clear()
        d.quick_list.items['out'].click()
        self.assertEqual(set(d.shown()),{('S1','0'),('S1','1')})
        d.quick_list.items['checked'].click()
        self.assertEqual(set(d.shown()),{('S1','1')})
        d.joined.change_mode()
        self.assertEqual(set(d.shown()),{('S1','0'),('S1','1'),('S1','3'),('S1','4')})
        d.reset_filters()
        self.assertEqual(set(d.shown()),set(model.positions))
        self.assertEqual(model.checked,check)
        self.assertEqual(before,[(model.key(i),model.qty(i),model.column_value(i,11),model.risk_text(i)) for i in range(6)])
        self.assertEqual(source,self.host.results)
        d.reject()

    def test_same_scheduled_store(self):
        from joined_schedule import predicate
        hits=[];pending=[]
        p=Plan([Field('code','门店编码','code'),Field('shop_state','状态','enum')],
               Group((Rule('code','in',('001',)),Rule('shop_state','in',('需处理',)))))
        matches=predicate(p,{'ENDED':'已结束'},hits,pending)
        r=dict(day='2026-12-15',id='r',schedule={'name':'测试'},state='ENDED',stage='完成',message='',
               stores=[dict(code='001',name='甲',state='READY'),dict(code='002',name='乙',state='FAILED')])
        self.assertFalse(matches(r))
        r['stores'][0]['state']='FAILED'
        self.assertTrue(matches(r))
        self.assertEqual(hits,['r'])

    def test_scene_tags_do_not_cross_warehouses(self):
        from holiday_scene_ui import SceneDialog
        from policy_editor_ui import Picker
        from PySide6.QtWidgets import QComboBox
        from joined_fields import column_key
        d=SimpleNamespace(catalog=SimpleNamespace(products={'001':{'河北仓':{'商品标签':'节庆'},
                '山东仓':{'商品标签':'饮料'}}}),skus=Picker('商品',('名称','编码','商品标签')),tag=QComboBox())
        d.tag.addItem('全部商品标签')
        d.item_fact=lambda sku,values:SceneDialog.item_fact(d,sku,values)
        d.skus.joined_sites=lambda sku:SceneDialog.item_sites(d,sku)
        d.skus.set_rows([('001',('水','001','节庆、饮料'))])
        d.skus.joined.apply(Group((Rule(column_key('商品标签'),'all',('节庆','饮料')),)))
        self.assertFalse(d.skus.matches)
        d.catalog.products['001']['山东仓']['商品标签']='节庆，饮料'
        d.skus.rebuild()
        self.assertEqual(d.skus.matches,['001'])
        d.skus.deleteLater()
