"""Regressions for re-opening the same warehouse order after a platform cancellation."""
from contextlib import closing
from decimal import Decimal
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import aoxiang_rebuild_guard as guard
from aoxiang_receipt_scope import saved_observations
from daily_batch import project_purchase_progress
from fulfillment_data import document_facts, fulfillment_summary
from fulfillment_detail import receipt_comparison, receipt_explanation
import order_tracking_refs as tracking
import supply_statistics as supply


class RetryMessage(unittest.TestCase):
    def test_memory_wait_starts_only_when_the_last_active_store_finishes(self):
        from ui_tasks import CalculationProgress
        p=CalculationProgress(3)
        assert not p.update('A','计算中','')[0]
        held,text=p.update('B','排队中','提交余量 1,054 MiB')
        self.assertFalse(held)
        self.assertIn('计算中 1 家',text)
        self.assertIn('B 等待内存',text)
        held,text=p.update('A','已完成','')
        self.assertTrue(held)
        self.assertIn('已完成 1/3 家',text)
        self.assertIn('1,054 MiB',text)
        held,text=p.update('B','计算中','')
        self.assertFalse(held)
        self.assertNotIn('等待',text)
        p.update('B','计算失败','')
        p.update('C','排队中','提交余量不足')
        held,text=p.update('C','已停止','')
        self.assertFalse(held)
        self.assertEqual(text,'已完成 1/3 家 · 计算失败 1 家 · 已停止 1 家')

    def test_persisted_write_retry_has_the_same_deadline_as_the_operator_sees(self):
        from datetime import datetime
        from unittest.mock import Mock
        from scheduled_execution import Runner
        repo=Mock()
        repo.get.return_value={'automatic_retry':1}
        repo.clock.return_value=datetime.fromisoformat('2026-12-13T23:59:57+08:00')
        worker=Runner(repo,None,'.')
        worker.rid,worker.epoch='original',4
        worker.defer('请稍后重试',code='WAIT_WRITE_LOCK')
        repo.change.assert_called_once()
        args,fields=repo.change.call_args
        self.assertEqual((args,fields['epoch'],fields['state'],fields['automatic_retry']),(('original',),4,'WAITING',2))
        self.assertEqual(fields['next_check'],'2026-12-14T00:00:07+08:00')
        self.assertIn('12-14 00:00:07 起自动复查',fields['message'])
        self.assertNotIn('请稍后重试',fields['message'])
        worker.defer('继续核对原受理任务',code='TASK_PENDING')
        self.assertEqual(repo.change.call_args.kwargs['message'],'继续核对原受理任务')


class Receipts(unittest.TestCase):
    def test_differences_keep_distinct_skus_and_unknown_quantities(self):
        from fulfillment_data import receipt_breakdown
        products={sku:dict(quantity='10') for sku in ('B','A','C','D','E')}
        rows=[dict(sku=sku,base_quantity=q)for sku,q in [('A','8'),('B','12'),('C','0'),('D',None),('F','1')]]
        details=[]
        out=receipt_breakdown(products,rows,details=details)
        delta={r['sku']:r['difference']for r in details}
        self.assertEqual(delta,{'A':-2,'B':2,'C':-10,'D':None,'E':None,'F':1})
        self.assertEqual((out['short'],out['extra'],out['pending']),('12','3',2))

    def test_only_current_receipt_details_are_reopened(self):
        import test_lifecycle
        import order_lifecycle as lifecycle
        from fulfillment_data import receipt_difference_rows
        from order_amendments import correction_options
        import work_repository as wr
        obj=test_lifecycle.LifecycleTests()
        obj.setUp()
        self.addCleanup(obj.tearDown)
        obj.h=next(h for h in obj.heads if h['warehouse']=='河北仓')
        for stage in ('return','operations','payment','receipt'):
            obj.save(stage,[{'供货仓':'河北仓','商品编码':'0001'}])
        view=lifecycle.tracking_snapshot(obj.path,obj.h,fulfillment=True)
        head=dict(obj.h,fulfilment_facts=view['fulfillment_facts'])
        doc=head['fulfilment_facts']['receipt']
        self.assertEqual(receipt_difference_rows(obj.path,head),[])
        doc['version']-=1
        with self.assertRaises(wr.Conflict):
            receipt_difference_rows(obj.path,head)
        stages=correction_options(obj.path,obj.h,dict(receipt=1,payment=1,operations=1,**{'return':1}))
        self.assertEqual([x['stage']for x in stages if not x['reason']],['receipt','payment'])
        stale=correction_options(obj.path,obj.h,{'receipt':2})
        self.assertIn('版本已变',stale[0]['reason'])

    def order(self, quantities, *, native=True):
        raw=[{'sku':key, 'base_quantity':q, 'amount':q,
              'adapter':'aoxiang_actual_receipt' if native else 'manual',
              'aoxiang_receipt':{'order_id':'PO-1'}} for key,q in quantities.items()]
        basis=dict(ready=True,stage='payment',products={'A':{'quantity':'10'},'B':{'quantity':'10'}})
        receipt=document_facts(dict(version=1,payload=dict(rows=raw,raw_rows=raw,basis=basis,schema=2)),'receipt',None)
        return dict(status='已结束',store='T',health={'receipt':True},present={'receipt':True},next=None,
                    fulfilment_facts={'receipt':receipt,'purchase':receipt.get('purchase')})

    def test_equal_totals_do_not_hide_opposite_differences(self):
        row=self.order(dict(A=8,B=12))
        self.assertEqual(receipt_comparison(row),(2,1))
        self.assertEqual(receipt_explanation(row),'对照采购 · 少收 1 款 2 件 · 多收 1 款 2 件')
        stats=fulfillment_summary([row,self.order(dict(A=11,B=11))],'receipt')
        self.assertEqual(stats['receipt_short'],'2')
        self.assertEqual(stats['counts']['changes'],2)
        self.assertEqual(stats['counts']['done'],2)

    def test_partial_unknowns_are_not_zero(self):
        for raw in (dict(A=10),dict(A=10,B=''),dict(A=10,B=None),dict(A=10,B='NaN')):
            order=self.order(raw)
            self.assertEqual(receipt_comparison(order),(None,None))
            self.assertEqual(receipt_explanation(order),'对照采购 · 1 款数量待核')
            self.assertIsNone(fulfillment_summary([order],'receipt')['receipt_short'])
        confirmed=self.order(dict(A=0,B=10))
        self.assertEqual(receipt_comparison(confirmed),(10,Decimal('.5')))
        self.assertEqual(receipt_explanation(self.order(dict(A=10,B=10))),'对照采购 · 逐款数量相符')

    def test_manual_payment_does_not_imply_a_po(self):
        order=self.order(dict(A=8,B=12),native=False)
        self.assertEqual(receipt_comparison(order),(None,None))
        self.assertIn('对照付款',receipt_explanation(order))

    def test_complete_document_note_shows_the_actual_result_only(self):
        from fulfillment_detail import receipt_note
        from lifecycle_stages import DOCUMENTS_COMPLETE_NOTE
        for received, expected in ((dict(A=10,B=10),'逐款数量相符'),
                                   (dict(A=10,B=8),'少收 1 款 2 件'),
                                   (dict(A=10),'1 款数量待核')):
            row=self.order(received,native=False)
            self.assertEqual(receipt_note(row,receipt_explanation(row),DOCUMENTS_COMPLETE_NOTE),
                             '单据已齐 · 对照付款 · '+expected)
        self.assertIn('数量尚未核实',receipt_note(row,'',DOCUMENTS_COMPLETE_NOTE))
        self.assertEqual(receipt_note(row,'需复核','原单有退款记录'),'需复核\n原单有退款记录')

    def test_superseded_po_is_searchable_but_not_current(self):
        old=dict(number='PO-OLD',purchase_id='old',status='已作废',state='SUPERSEDED',receipt_state='VOIDED',
                 payment_version=1,payment_digest='P')
        new=dict(old,number='PO-NEW',purchase_id='new',status='待提交',state='BOUND',receipt_state='IDLE')
        row=dict(oid='O',number='BH',name='测试',day='2026-12-13',store='T',warehouse='河北仓',health={},
                 platform_tracking=dict(payment_basis=(1,'P'),jst_numbers=[],receipt_saved=False))
        with patch.object(tracking,'registrations',return_value={}), patch.object(
                tracking,'read_purchases',return_value=({'BH':[old,new]},False)):
            with closing(sqlite3.connect(':memory:')) as db:
                tracking.attach(None,db,[row])
        t=row['platform_tracking']
        self.assertEqual(t['ax_numbers'],['PO-NEW'])
        self.assertEqual(t['receipt_binding'],dict(purchase_id='new',orderId='PO-NEW'))
        self.assertTrue(tracking.matches(row,['po-old']))
        self.assertNotIn('作废',t['receipt_status'])
        self.assertIn('PO-OLD',t['detail'])

    def test_replaced_schedule_never_takes_focus_from_a_new_po(self):
        from aoxiang_receipt_scope import tracking_observations
        head=dict(oid='O',revision=2,warehouse='河北仓')
        key=('O',2,'河北仓')
        new=dict(purchase_id='new',orderId='PO-NEW')
        row=dict(head,platform_tracking=dict(receipt_binding=new))
        with tempfile.TemporaryDirectory() as temp:
            folder=Path(temp)/'aoxiang'
            folder.mkdir()
            path=folder.parent/'host.sqlite'
            with closing(sqlite3.connect(folder/'workflows.sqlite3')) as db:
                db.execute('CREATE TABLE ax_schedules(payload TEXT)')
                def add(task,po,review=True):
                    db.execute('INSERT INTO ax_schedules VALUES(?)',(json.dumps(
                        dict(local_head=head,id=task,order_id=po,payment_review=review,
                             summary={'status':'已作废' if review else '部分入库'})),))
                    db.commit()
                add('old','PO-OLD')
                add('new','PO-OLD')
                add('old','PO-NEW')
                self.assertEqual(tracking_observations(path,[row]),{})
                add('new','PO-NEW',False)
                actual=tracking_observations(path,[row])[key]
                self.assertEqual((actual['purchase_id'],actual['orderId'],actual['status']),('new','PO-NEW','部分入库'))
                self.assertFalse(actual['payment_review'])
                row['platform_tracking']['receipt_binding']=None
                self.assertEqual(tracking_observations(path,[row]),{})

    def test_no_automatic_selection_for_two_current_pos(self):
        p=dict(number='PO-A',purchase_id='a',status='待提交',state='BOUND',receipt_state='IDLE',
               payment_version=1,payment_digest='P')
        row=dict(oid='O',number='BH',warehouse='河北仓',health={},
                 platform_tracking=dict(payment_basis=(1,'P'),jst_numbers=[],receipt_saved=False))
        with patch.object(tracking,'registrations',return_value={}), patch.object(
                tracking,'read_purchases',return_value=({'BH':[p,dict(p,number='PO-B',purchase_id='b')]},False)):
            with closing(sqlite3.connect(':memory:')) as db:
                tracking.attach(None,db,[row])
        self.assertIsNone(row['platform_tracking']['receipt_binding'])
        self.assertFalse(row['platform_tracking']['linked_purchase'])
        self.assertTrue(row['receipt_progress']['review'])
        self.assertIsNone(row['receipt_progress']['received'])

    def test_old_payment_requires_review_before_receipt_even_with_current_po(self):
        row=dict(warehouse='山东仓',health={'payment':True},present={'payment':True},next='receipt',
                 platform_tracking={'linked_purchase':True},cancelled_payment_hold='付款重核')
        project_purchase_progress(None,[row],None)
        self.assertEqual(row['next'],'payment')
        self.assertIn('保留已关联',row['note'])
        row['present']['receipt']=True
        row['next']=None
        project_purchase_progress(None,[row],None)
        self.assertIsNone(row['next'])


class CancellationNotice(unittest.TestCase):
    def test_receipt_review_keeps_payment_on_its_own_warehouse(self):
        row=dict(warehouse='山东仓',health={'payment':True},present={'payment':True},next='receipt',
                 platform_tracking={'receipt_needs_review':True,'void_numbers':['PO-1','PO-1']},
                 cancelled_payment_hold='付款重核')
        other=dict(row,warehouse='河北仓',platform_tracking={'linked_purchase':True})
        project_purchase_progress(None,[row,other],None)
        self.assertEqual(row['next'],'payment')
        self.assertEqual(row['note'].count('PO-1'),1)
        for term in ('暂不能重建','退货','付款重核'):
            self.assertIn(term,row['note'])
        self.assertNotIn('PO-1',other['note'])
        self.assertIn('保留已关联',other['note'])
        row['platform_tracking']['receipt_needs_review']=False
        project_purchase_progress(None,[row],None)
        self.assertEqual(row['note'],'付款重核')

    def test_cancelled_original_is_never_shown_as_the_current_execution(self):
        from jst_cancellation_ui import _successor_label
        original={'online':'OLD','internal':'6002','stage':'CANCELLED'}
        text=_successor_label({'successor':None},original)
        self.assertIn('尚未登记后继单',text)
        self.assertNotIn('6002',text)
        for execution in (None,original):
            text=_successor_label({'successor':'NEW'},execution)
            self.assertIn('下单结果待核',text)
            self.assertNotIn('6002',text)

    def test_registered_successor_displays_actual_import_status(self):
        from jst_cancellation_ui import _successor_label
        case={'successor':'NEW'}
        order={'online':'NEW','stage':'IMPORT_UNKNOWN'}
        self.assertEqual(_successor_label(case,order),'后继聚水潭线上单号 NEW · 导入结果待核')
        order.update(stage='IMPORTED',internal='17003')
        self.assertEqual(_successor_label(case,order),'后继聚水潭内部单号 17003 · 已导入')


class OlderReceipts(unittest.TestCase):
    def setUp(self):
        temporary=tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root=Path(temporary.name)
        self.folder=self.root/'aoxiang'
        self.component=self.folder/'component-state/state.sqlite'
        self.files=self.component.parent/'receipt-observations'
        self.files.mkdir(parents=True)
        self.path=self.root/'workbench.sqlite3'
        self.head=dict(oid='oid',number='BH',store='T',warehouse='河北仓')
        bound={'orderId':'PO-1','status':'待提交'}
        ident={'accountId':'A','merchantCode':'M'}
        original={'id':'p','intent':{'basis':self.head,'supplierCode':'S','identity':ident},
                  'state':'BOUND','binding':bound,'receipt':{'taskId':'task-01'},'uploadAttempted':True}
        for i,status in enumerate(('待提交','已作废'),1):
            self.save_snapshot(i,status,'0')
        scope=dict(orderId='PO-1',store='T',supplier='S',identity=ident)
        obs=dict(id='p',basis=self.head,scope=scope,state='VOIDED',terminal=True,terminalKind='VOIDED',
                 sequence=4,finalSync='NOT_DUE',summary={'status':'已作废','issueCount':0})
        with closing(sqlite3.connect(self.component)) as db,db:
            db.executescript('CREATE TABLE purchase_creates(id TEXT PRIMARY KEY,payload TEXT);'
                             'CREATE TABLE purchase_receipts(id TEXT PRIMARY KEY,payload TEXT);'
                             'CREATE TABLE purchase_receipt_events(id TEXT,sequence INTEGER,payload TEXT)')
            db.execute('INSERT INTO purchase_creates VALUES(?,?)',('p',json.dumps(original)))
            db.execute('INSERT INTO purchase_receipts VALUES(?,?)',('p',json.dumps(obs)))
            for i in (1,2):
                for n,kind in enumerate(('RUN_ATTACHED','SNAPSHOT_SAVED'),2*i-1):
                    db.execute('INSERT INTO purchase_receipt_events VALUES(?,?,?)',
                               ('p',n,json.dumps(dict(kind=kind,runId=str(i),state='VOIDED' if n==4 else 'IDLE'))))

    def save_snapshot(self,i,status,qty,order='PO-1'):
        o=dict(orderId=order,purchaseId='p',runId=str(i),main=dict(status=status),
               rows=[dict(sku='A',status=status,receivedQuantity=qty)])
        (self.files/(str(i)+'.json')).write_text(json.dumps(o),encoding='utf-8')

    def blocked(self):
        with self.assertRaisesRegex(ValueError,'入库'):
            guard.jst_redo_note(self.path,self.head)
        with self.assertRaisesRegex(ValueError,'PO-1'):
            guard.require_rebuildable(self.folder,None,{'p'},{('oid','河北仓')})
        self.assertEqual(guard.jst_redo_note(self.path,dict(self.head,warehouse='山东仓')),'')
        self.assertTrue(saved_observations(self.folder,['p'])['p']['hasReceivingEvidence'])

    def test_exact_clean_legacy_void_is_still_reusable(self):
        guard.require_rebuildable(self.folder,None,{'p'},{('oid','河北仓')})
        self.assertIn('已核实作废',guard.jst_redo_note(self.path,self.head))

    def test_child_only_proof_or_prior_partial_wins_over_blank_void(self):
        self.save_snapshot(1,'待提交','1')
        self.blocked()
        self.save_snapshot(1,'部分入库','')
        self.blocked()

    def test_foreign_incomplete_missing_or_damaged_proof_stays_held(self):
        self.save_snapshot(1,'待提交','0','PO-2')
        self.blocked()
        (self.files/'1.json').unlink()
        self.blocked()
        self.save_snapshot(1,'待提交','0')
        with closing(sqlite3.connect(self.component)) as db,db:
            db.execute('DELETE FROM purchase_receipt_events WHERE sequence=2')
        self.blocked()


class Coverage(unittest.TestCase):
    def test_admission_pending_excluded_and_allocation_unknown_are_distinct(self):
        def row(scope='纳入',d=100,a=None):
            return dict(scope=scope,valid=dict(operations=d is not None,allocation=a is not None),
                        quantities=dict(operations=d,allocation=a),price=1)
        stats=supply.summary([row(a=0),row('排除'),row('待核'),row(d=None),row(d=200,a=160),row()])
        self.assertEqual((stats['admission_pending'],stats['excluded'],stats['no_demand_basis'],stats['pending_lines']),(1,1,1,1))
        self.assertEqual(stats['quantity']['demand'],400)
        self.assertEqual(stats['quantity']['known'],300)
        self.assertEqual(stats['quantity']['met'],160)
        self.assertEqual(stats['quantity']['gap'],140)
        self.assertIn('准入待核 1 款次',supply.caption(stats,'quantity'))
        self.assertIn('分配待核 1 款次',supply.caption(stats,'quantity'))
        self.assertIn('对应需求 100 包',supply.caption(stats,'value',units=['包']))
        self.assertIn('对应需求 100（多单位）',supply.caption(stats,'quantity',units=['包','瓶']))
        self.assertNotIn('100 件',supply.caption(stats,'quantity',units=['单位未留存']))
