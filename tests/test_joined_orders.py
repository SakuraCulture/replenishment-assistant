"""Warehouse-level expressions over active, signed heads only."""
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from test_lifecycle_filter_explanation import seed
import daily_batch
import work_repository as wr
import joined_orders
from joined_filter import Plan,Rule,Group,pack


class OrderTests(TestCase):
    def request(self,tree,**kwargs):
        return dict(stage_view='operations',stage_filter='本环节全部',explain_filters=True,
                    _fulfillment=True,_joined_filter=pack(tree),_joined_day=wr.today(),
                    **{'from':wr.today(),'to':wr.today()},**kwargs)

    def test_before_paging(self):
        with TemporaryDirectory() as root:
            path=Path(root)
            work,repo=seed(path,65)
            tree=Group((Rule('warehouse','in',('河北仓',)),Rule('shop','out',('S015',))))
            data=daily_batch.read(work.path,path/'index.sqlite3',self.request(tree,page=1))
            self.assertEqual(data['count'],63)
            self.assertEqual(len(data['records']),13)
            self.assertNotIn(('synthetic-015','河北仓'),data['matched_keys'])
            self.assertEqual(data['joined_stats'],dict(total=64,pending=[]))
            self.assertEqual(data['filter_explanation']['excluded_count'],2)
            self.assertNotIn(('synthetic-064','河北仓'),data['matched_keys'])

    def test_warehouse_item_snapshot(self):
        with TemporaryDirectory() as root:
            path=Path(root)
            work,repo=seed(path,5)
            tree=Group((Rule('warehouse','in',('河北仓',)),Rule('item_sku','in',('0001',))),scope='item')
            import pickle
            events=[]
            def receive(p):
                events.append(pickle.loads(pickle.dumps(p)))
            data=daily_batch.read(work.path,path/'index.sqlite3',self.request(tree),progress=receive)
            self.assertEqual(data['count'],4)
            self.assertTrue(all(isinstance(m,dict) and 0<=m['done']<=m['total'] for m in events))
            self.assertEqual(events[-1],dict(text='查原签发明细',done=4,total=4))
            tree=Group((Rule('item_sku','in',('1',)),))
            data=daily_batch.read(work.path,path/'index.sqlite3',self.request(tree))
            self.assertFalse(data['records'])

    def test_scope_intersection(self):
        rows=[dict(oid=str(i),store=str(i),warehouse=w,status='待核' if (i<12)==(w=='山东仓') else '正常')
              for i in range(24) for w in ('河北仓','山东仓')]
        tree=Group((Rule('warehouse','in',('山东仓',)),Rule('status','in',('待核',))))
        hit,stats,miss=joined_orders.match(None,rows,self.request(tree),None,None)
        self.assertEqual((len(hit),stats['total'],len(miss)),(12,48,36))
        self.assertEqual([int(h['oid']) for h in hit],list(range(12)))

    def test_matching_line(self):
        rules=(Rule('item_must','yes'),Rule('item_out','yes'))
        facts=[dict(item_must=True,item_out=False),dict(item_out=True,item_must=False)]
        for scope,expected in [('item',False),('each',True)]:
            plan=Plan(joined_orders.fields(None),Group(rules,scope=scope),as_of=wr.today(),scopes=joined_orders.SCOPES)
            self.assertIs(plan.related(facts),expected)

class FulfillmentTests(TestCase):
    @classmethod
    def setUpClass(cls):
        from PySide6.QtWidgets import QApplication
        cls.app=QApplication.instance() or QApplication([])

    def test_grid_keeps_identity_and_legacy_scope(self):
        from PySide6.QtWidgets import QWidget,QVBoxLayout
        from business_ui import grid
        from joined_filter_ui import business_grid
        host=QWidget(); self.addCleanup(host.deleteLater)
        layout=QVBoxLayout(host)
        table,model=grid(host,['商品编码','数量'],[('001',0),('002',2),('003',None)])
        layout.addWidget(table)
        bind=business_grid('test.order_rows',host,layout,table)
        model.filter('00')
        amount=bind.active.fields[1].key
        bind.active.apply(Group((Rule(amount,'eq',('0',)),)))
        self.assertEqual(model.indices,[0])
        self.assertEqual(bind.active.session.result.pending,(2,))
        model.replace([('003',None),('004',0),('005',3),('AB',0)])
        self.assertEqual(model.indices,[1])
        self.assertEqual(model.index(0,0).data(),'004')
        bind.active.clear()
        self.assertEqual(model.indices,[0,1,2])
        self.assertEqual(len(model.rows),4)

    def test_queue_no_selection_after_filter_cannot_implicitly_recover_or_upload(self):
        import test_aoxiang_workflow_ui as ui
        from unittest.mock import patch
        fixture=ui.WorkflowUiTests();fixture.setUpClass();fixture.setUp()
        self.addCleanup(fixture.tearDown)
        job=fixture.prepared(1)
        queue=ui.QueueDialog(fixture.host,fixture.m,job['id'])
        queue.timer.stop()
        self.addCleanup(queue.accept)
        queue.set_batch_checks(True)
        self.assertEqual(queue.checked_uploads(),[0])
        field=next(f for f in queue.joined.fields if f.title=='补货单号')
        with patch.object(fixture.m.store,'recover_original') as recover:
            queue.joined.apply(Group((Rule(field.key,'in',('BH-2',)),)))
            self.assertFalse(queue.checked_uploads())
            self.assertFalse(queue.upload_btn.isEnabled())
            queue.recover_original()
            recover.assert_not_called()
            queue.joined.clear()
        self.assertEqual(queue.checked_uploads(),[0])
        self.assertEqual(len(fixture.m.store.list()),1)

    def test_jst_intersection_controls(self):
        import test_jst_fulfillment_ui as ui
        from jst_auto_order_store import list_orders
        from unittest.mock import patch
        fixture=ui.FulfillmentUI();fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        base,=list_orders(fixture.fixture.path)
        rows=[dict(base,online=f'BH{i:024X}',number=f'BH-TEST-{i}',warehouse=wh)
              for i,wh in enumerate(['河北仓','山东仓','河北仓'])]
        with patch('jst_auto_order_ui.list_orders',return_value=rows):
            dialog=ui.Orders(fixture.host,fixture.host)
            self.addCleanup(dialog.deleteLater)
            dialog.status_filter.setCurrentIndex(0)
            dialog.select(True)
            fields={f.title:f.key for f in dialog.joined.fields}
            dialog.joined.apply(Group((Rule(fields['仓'],'in',('河北仓',)),Rule(fields['线上单号'],'in',(rows[2]['online'],)))))
            self.assertEqual(dialog.selected(),[rows[2]])
            self.assertEqual(len(dialog.selected(visible_only=False)),3)
            dialog.reload()
            self.assertEqual(dialog.selected(),[rows[2]])
            dialog.joined.clear()
            self.assertEqual(dialog.selected(),rows)
