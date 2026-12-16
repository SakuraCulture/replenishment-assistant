"""History readers do not replace purchasing authority, or erase a genuine discrepancy."""
import copy
import json
import sys
import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'src'))
import receipt_continuity as rc
import receipt_progress as rp
from aoxiang_workflows import Workflows
from aoxiang_receipts import require_saved_reader
from aoxiang_receipt_scope import latest
from fulfillment_data import display_group
from test_aoxiang_workflows import record


class ReceiptContinuity(unittest.TestCase):
    def setUp(self):
        self.root=tempfile.TemporaryDirectory()
        self.addCleanup(self.root.cleanup)
        self.store=Workflows(Path(self.root.name),clock=lambda:1000)

    def test_ledger_only_failure_gets_a_dispatchable_one_off_projection_and_respects_pause(self):
        self.store.business_path=self.store.folder/'orders.sqlite'
        self.store.configure_schedules([record(2)],30,False)
        err={'code':'PURCHASE_CONFIGURATION_CHANGED','message':'翱象账号或门店配置变化，请重新核对采购预览'}
        records={r['id']:dict(id=r['id'],basis=r['basis'],scope=r['binding'],state='NEEDS_REVIEW',
                               error=err,sequence=10) for r in map(record,[1,2,3,4])}
        missing=[dict(id=k,basis=v['basis'],order_id=v['scope']['orderId'],last_error=err,
                      last_state=v['state'],component_only=True) for k,v in records.items()]
        states={k:dict(eligible=k!='p3',head=v['basis'],payment_review=k=='p4') for k,v in records.items()}
        paused=self.store.schedule('p2')
        with patch('aoxiang_receipt_scope.assess',return_value=states), \
             patch('aoxiang_receipt_scope.historic_read_failures',return_value=missing), \
             patch('aoxiang_receipt_scope.restorable_payment_receipts',return_value=records):
            job,=self.store.recover_receipt_backlog()
            self.assertEqual([(x['key'],x['receipt_since']) for x in job['items']],[('p1',10)])
            self.assertEqual(self.store.recover_receipt_backlog(),[])
            monitor=self.store.schedule('p1')
            self.assertIsNotNone(monitor)
            self.assertEqual((monitor['basis'],monitor['order_id'],monitor['last_error']),
                             (records['p1']['basis'],'PO1',err))
            self.assertTrue(monitor['needs_review'])
            self.assertFalse(monitor['enabled'] or monitor.get('updated_at'))
            self.assertEqual(self.store.schedule('p2'),paused)
            self.assertIsNone(self.store.schedule('p3'))
            self.assertIsNone(self.store.schedule('p4'))
            with patch('aoxiang_order_guard.deleted_orders',return_value={}):
                self.store.observe_schedule('p1',dict(records['p1'],state='IDLE',error=None))
            monitor=self.store.schedule('p1')
            self.assertFalse(monitor['needs_review'] or monitor['last_error'] or monitor['enabled'])

    def test_selected_repeat_reuses_the_original_job_and_does_not_hide_another_store(self):
        a=self.store.continue_receipts([record(1)])
        b=self.store.continue_receipts([record(1)])
        self.assertEqual(a['id'],b['id'])
        c=self.store.continue_receipts([record(1),record(2)])
        self.assertEqual(set(c['matched_batches']),{a['id'],c['id']})
        self.assertEqual([i['purchase_id'] for i in c['items']],['p2'])
        self.assertEqual(len(self.store.list()),2)
        with self.assertRaises(ValueError):
            self.store.continue_receipts([{**record(1),'binding':{'orderId':'DIFFERENT'}}])
        with self.assertRaises(ValueError):self.store.continue_receipts([record(2),record(2)])

    def test_crash_yields_but_a_human_stop_is_not_undone_by_restart(self):
        job=self.store.receipt([record(1),record(2)])
        self.store.claim(job['id'])
        self.store.update(job['id'],position=0,changes={'state':'RUNNING','receipt_since':10})
        self.store.recover()
        recovered=self.store.get(job['id'])
        self.assertEqual((recovered['state'],recovered['items'][0]['state']),('YIELDED','PENDING'))
        self.assertEqual(recovered['items'][0]['receipt_since'],10)
        self.store.claim(job['id'])
        self.store.request_receipt_stop(job['id'])
        self.store.recover()
        self.assertEqual(self.store.get(job['id'])['state'],'PAUSED')
        self.assertIsNone(self.store.next_queued())
        resumed=self.store.continue_receipts([record(2)])
        self.assertEqual(resumed['id'],job['id'])
        self.assertEqual(resumed['dispatch_keys'],['p2'])
        self.assertFalse(resumed['stop_requested'])

    def test_a_terminal_main_order_allows_its_pending_detail_but_not_new_periodic_queries(self):
        r=latest(record(1),{'state':'NEEDS_REVIEW','terminal':True,'activeRunId':'R1','sequence':12})
        self.assertTrue(r['final_only'])
        with self.assertRaises(ValueError):self.store.configure_schedules([r],30,True)
        self.assertEqual(self.store.continue_receipts([r])['items'][0]['receipt_since'],12)
        for state in ('VOIDED','VOIDED_REVIEW','SYNCED'):
            closed=latest(record(2),{'state':state,'terminal':True,'sequence':14})
            with self.assertRaises(ValueError):self.store.continue_receipts([closed])

    def test_retry_budget_and_platform_ticket_safety(self):
        item={}
        for secs in (3,12):
            item['receipt_retry']=rc.retry(item,{'code':'IDENTITY_RESPONSE_TIMEOUT'},100)
            self.assertEqual(item['receipt_retry']['at'],100+secs)
        self.assertIsNone(rc.retry(item,{'code':'IDENTITY_RESPONSE_TIMEOUT'},100))
        for code in ['ACCESS_DENIED','PURCHASE_SUPPLIER_CHANGED','PURCHASE_MERCHANT_CHANGED','SUBMISSION_UNKNOWN','RECEIPT_UNIT_CHANGED']:
            self.assertIsNone(rc.retry({},dict(code=code),1))
        for seconds in (3,8,20,45,90,180,300,300):
            r=rc.retry(item,dict(code='TASK_PENDING',details={'taskId':'T','runId':'R','sourceId':'D16'}),123)
            self.assertEqual((r['task'],r['run'],r['source'],r['at']),('T','R','D16',123+seconds))
            item['receipt_retry']=r

    def test_one_stage_per_original_po_problem(self):
        base={'next':'receipt','health':{'payment':True},'present':{'payment':True},'status':'待收货',
              'platform_tracking':{'linked_purchase':'PO1','receipt_needs_review':True}}
        for code,key in [('PURCHASE_CONFIGURATION_CHANGED','po_config'),('TASK_PENDING','po_platform'),
                         ('IDENTITY_RESPONSE_TIMEOUT','po_sync'),('ACCESS_DENIED','po_access'),
                         ('PURCHASE_HISTORY_SCOPE','po_scope'),('RECEIPT_NUMBER_UNKNOWN','po_diff')]:
            row=copy.deepcopy(base)
            p=row['receipt_progress']=rp.sync_failure({'po':'PO1','reason':'','review':False},{'code':code})
            self.assertTrue(display_group(row,None,'attention'))
            self.assertFalse(display_group(row,'payment','attention'))
            self.assertTrue(display_group(row,'receipt','attention'))
            self.assertTrue(display_group(row,'receipt',key),code)
            self.assertNotIn('重新核对采购预览',rc.guidance(row,p))
        for msg in ('翱象身份、门店绑定或供应商配置已变化，请重新核对','翱象账号或门店配置变化，请重新核对采购预览'):
            err={'code':'BUSINESS_REVIEW','message':msg}
            self.assertEqual(rc.reason(err),'po_config')
            self.assertNotIn('采购预览',rc.describe(err))
        for code,owner in [('TASK_PENDING','external'),('IDENTITY_RESPONSE_TIMEOUT','system')]:
            status=rc.mark_activity({},dict(state='PENDING',receipt_retry={'at':500,'code':code}),'QUEUED')
            self.assertEqual(status['sync_owner'],owner)
            row['platform_tracking']['receipt_owner']=owner
            self.assertTrue(display_group(row,'receipt',owner))
            self.assertFalse(display_group(row,'receipt','human'))

    def test_paid_history_with_closed_shortage_belongs_to_receiving_only(self):
        from fulfillment_data import fulfillment_summary
        row={'next':None,'store':'S','status':'已结束','health':{'payment':True,'receipt':True},
             'present':{'payment':True,'receipt':True},'platform_tracking':{'linked_purchase':'PO1'},
             'receipt_progress':{'po':'PO1','short':True,'extra':True,'review':True}}
        self.assertTrue(display_group(row,None,'human'))
        self.assertTrue(display_group(row,'receipt','human'))
        self.assertFalse(display_group(row,'payment','human'))
        self.assertTrue(display_group(row,'payment','complete'))
        summary=fulfillment_summary([row],'payment')
        self.assertEqual(summary['counts']['human'],0)
        self.assertIn('需我处理 0',summary['pipeline'])
        row['execution_conflict']='原执行待核'
        self.assertTrue(display_group(row,'payment','human'))
        self.assertTrue(display_group(row,'payment','attention'))

    def test_saved_manifest_recheck_uses_the_active_account_but_not_a_new_po(self):
        class Client:
            order='PO1'
            def request(self,action,**data):
                if action!='receipt.check_reader':raise AssertionError(action)
                return {'id':'P','orderId':self.order,'reader':{'accountId':'B','merchantCode':'M'},'sha256':'stable'}
        c=Client()
        config={'receipt_reader_check':True,'account_binding':{'account_id':'B','merchant_code':'M'}}
        rec={'id':'P','scope':{'orderId':'PO1'},'manifest':{'sha256':'stable'}}
        require_saved_reader(c,rec,config)
        c.order='foreign'
        with self.assertRaises(ValueError):require_saved_reader(c,rec,config)


if __name__=='__main__':unittest.main()
