"""Daily financial confirmation. All external order reads are fixture responses."""
from contextlib import closing
import copy
from decimal import Decimal
import sqlite3
import unittest
from unittest.mock import patch
import openpyxl

import test_jst_order_payment as pay
import test_lifecycle as legacy
import finance_payments as intake
import daily_order_rounds as rounds
import daily_batch
import daily_purchase_continuity as handoff
import order_lifecycle as lifecycle
import payment_facts as facts
from aoxiang_workflows import Workflows
from aoxiang_preview_scope import payment_heads


class Invoices(unittest.TestCase):
    def setUp(self):
        c=self.case=pay.OrderPayment()
        c.setUp()
        self.addCleanup(c.doCleanups)
        self.original=c.submit()
        self.path=c.path
        with closing(sqlite3.connect(c.path)) as db:
            rounds.schema(db)
            db.commit()
            self.head=intake.orders.read(db,c.online)['payload']['head']

    def file(self,rows,name='付款单',*,keys=None,extension='xlsx'):
        target=self.path.parent/(name+'.'+extension)
        headers=keys or ('内部订单号','商品编码','数量','商品金额','运费')
        lines=[headers]+[[self.original['internal'],*r] for r in rows]
        if extension=='xls':
            import xlwt
            book=xlwt.Workbook()
            tab=book.add_sheet('Sheet1')
            for i,r in enumerate(lines):
                for j,value in enumerate(r):
                    tab.write(i,j,value)
            book.save(str(target))
        else:
            book=openpyxl.Workbook()
            for r in lines:book.active.append(r)
            book.save(target)
            book.close()
        return target

    def read(self,rows,**kwargs):
        return intake.prepare(self.path,[self.file(rows,**kwargs)])['items']

    def commit(self,items):
        ok=intake.scope(items,complete=True,additions=True,no_fee=True,operator='测试经办')
        return intake.commit(self.path,items,ok)

    def current(self):
        with closing(sqlite3.connect(self.path)) as db:
            return lifecycle.current(db,self.head,'payment')

    def project(self):
        return next(r for r in daily_batch.project(self.path,self.path.parent/'cache.db',
            {'platform_tracking':True,'_fulfillment':True}) if r['number']==self.head['number'])

    def test_missing_blank_explicit_zero_and_unreadable_distinct(self):
        for row,why in [(['0001',None,0,2],'数量待核'),(['0001',2,None,2],'金额待核'),
                        (['0001',0,1,2],'零数量'),(['0001',-1,1,0],'负')]:
            packet=self.read([row])
            self.assertIn(why,packet[0]['issue'])
            self.assertFalse(intake.eligible(packet[0]))
            self.assertEqual(facts.status(self.project()),facts.VERIFY)
        file=self.file([['0001',12,33,2]])
        file.write_bytes(b'corrupt')
        with self.assertRaises(ValueError):intake.prepare(self.path,[file])
        self.assertIsNone(self.current())
        data=self.read([['0001',0,0,0]])
        self.assertIn('未付款',data[0]['hold'])
        self.assertEqual(len(self.commit(data)['saved']),1)
        self.assertFalse(handoff.pending(self.path))
        self.assertEqual(self.current()['payload']['rows'][0]['base_quantity'],'0')

    def test_complete_change_reopen_and_evidence(self):
        data=self.read([['9999',3,17,2]])
        self.assertTrue(data[0]['needs_extra'])
        with self.assertRaisesRegex(ValueError,'新增'):
            intake.scope(data,complete=True,additions=False,no_fee=True,operator='经办')
        with self.assertRaisesRegex(ValueError,'完整'):
            intake.scope(data,complete=False,additions=True,no_fee=True,operator='经办')
        self.assertIsNone(self.current())
        self.assertEqual(facts.status(self.project()),facts.CONFIRM)
        retained,=intake.reopen(self.path,[self.head])['items']
        self.assertEqual(data[0]['review_id'],retained['review_id'])
        result=self.commit([retained])
        self.assertEqual(len(result['saved']),1)
        d=self.current()
        self.assertFalse(d['payload']['pending'])
        self.assertEqual(d['payload']['missing'],['0001'])
        self.assertEqual(d['payload']['extra'],['9999'])
        self.assertEqual(d['payload']['finance_document']['payable'],'19.00')
        head=self.project()
        self.assertEqual(facts.status(head),facts.DIFF)
        self.assertEqual(head['status'],'待建采购')
        self.assertEqual(head['fulfilment_facts']['payment']['payable'],'19.00')
        self.assertEqual(Decimal(head['fulfilment_facts']['jst_order']['value']),35)
        self.assertFalse(facts.attention(head))
        self.assertFalse(self.commit(data)['saved'])
        self.assertEqual(self.commit(data)['recovered'],result['saved'])
        self.assertEqual(len(handoff.pending(self.path)),1)

    def test_overview_and_expanded_export_keep_omitted_and_paid_only_items(self):
        import order_analytics as analysis
        self.commit(self.read([['9999',3,17,2]]))
        day=self.head['day']
        brief=analysis.collect_overview(self.path,{'from':day,'to':day,'orders':[self.head['number']]})
        for view in [brief,analysis.collect_view(self.path,brief,'detail'),
                     analysis.collect_view(self.path,brief,'analysis_detail')]:
            by_code={r['sku']:r for r in view['rows']}
            for code,n,v in [('0001',0,0),('9999',3,17)]:
                row=by_code[code]
                self.assertEqual((n,v,'CNY'),(row['paid_quantity'],row['payment_amount'],row['payment_currency']))
        self.commit(self.read([['0001',12,33,2]],name='更正'))
        with self.assertRaisesRegex(ValueError,'重新查询'):
            analysis.collect_view(self.path,brief,'analysis_detail')

    def test_xls_reimport_and_correction_version(self):
        old=self.read([['0001',12,33,2]],extension='xls')
        self.commit(old)
        self.assertEqual(facts.status(self.project()),facts.PAID)
        same=self.read([['0001',12.0,33.0,2.0]],name='复核')
        self.assertTrue(same[0]['duplicate'])
        self.assertEqual(self.current()['version'],1)
        data=self.read([['0001',13,34,2]],name='改量')
        self.assertEqual(facts.status(self.project()),facts.CORRECT)
        self.assertIn('增量',data[0]['details'][0]['reasons'])
        self.assertIn('调价',data[0]['details'][0]['reasons'])
        self.assertEqual(self.commit(data)['saved'][0]['version'],2)
        self.assertEqual(self.current()['payload']['finance_document']['payable'],'36.00')
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM daily_finance_receipts').fetchone()[0],2)
            prior=lifecycle.current(db,self.head,'payment',1)
            self.assertEqual(len(intake.store.attachment_files(db,self.head,'payment',prior)),2)

    def test_different_order_header_and_unknown_fee(self):
        packet=self.read([['0001',12,33,None,'错误单号']],keys=(
            '内部订单号','商品编码','数量','商品金额','运费','线上订单号'))
        self.assertEqual(packet[0]['candidates'],[self.head['number']])
        self.assertFalse(intake.eligible(packet[0]))
        self.assertIsNone(self.current())
        packet=self.read([['0001',12,33,None]])
        with self.assertRaisesRegex(ValueError,'运费'):
            intake.scope(packet,complete=True,additions=False,no_fee=False,operator='经办')

    def test_lost_commit_reply_and_queue_ledger(self):
        data=self.read([['0001',12,33,2]])
        real=lifecycle.commit
        def lost(*args,**kwargs):
            real(*args,**kwargs)
            raise OSError('模拟 COMMIT 回执中断')
        with patch.object(lifecycle,'commit',side_effect=lost) as called:
            outcome=self.commit(data)
            self.assertEqual(called.call_count,1)
        self.assertEqual(len(outcome['recovered']),1)
        heads=payment_heads(outcome['recovered'])
        workflow=Workflows(self.path.parent/'aoxiang',business_path=self.path)
        transfer=handoff.reconcile(self.path,workflow,heads,lambda _:None,None)
        self.assertEqual(transfer['ready'],1)
        job,=transfer['jobs']
        self.assertEqual(handoff.pending(self.path),[])
        self.assertEqual(handoff.reconcile(self.path,workflow,heads,lambda _:None,None)['originals'],[job['id']])
        self.assertEqual(len(workflow.list()),1)
        workflow.claim(job['id'])
        workflow.recover()
        self.assertEqual(workflow.get(job['id'])['state'],'QUEUED')
        self.assertEqual(workflow.get(job['id'])['items'][0]['expected_payment'],heads[0]['preview_payment'])

    def test_new_draft_fences_previously_opened_window(self):
        old=self.read([['0001',12,33,2]])
        new=self.read([['0001',11,30,2]])
        result=self.commit(old)
        self.assertFalse(result['saved'])
        self.assertTrue(result['blocked'])
        self.assertFalse(handoff.pending(self.path))
        self.assertEqual(len(self.commit(new)['saved']),1)

    def test_legacy_evidence_projection_is_repeatable_and_conservative(self):
        t=legacy.LifecycleTests()
        t.root=self.path.parent
        t.path=self.path
        t.count=0
        t.h=self.head
        t.save('payment',[{'商品编码':'EXTRA','付款单商品数量':9}])
        first=self.current()
        self.assertEqual(first['payment_projection']['missing'],['0001'])
        self.assertTrue(first['payload']['pending'])
        self.assertIsNone(first['payload']['rows'][0]['base_quantity'])
        self.assertEqual(facts.effective_rows(first)[0]['base_quantity'],'0')
        self.assertEqual(self.project()['payment_state'],facts.DIFF)
        self.assertEqual(first,self.current())
        self.assertFalse(handoff.pending(self.path))
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("UPDATE lifecycle_events SET detail='损坏' WHERE stage='payment' AND action='确认完整单据'")
            db.commit()
        self.assertTrue(self.current()['payment_projection']['held'])
        self.assertEqual(self.project()['payment_state'],facts.VERIFY)
        self.assertEqual(self.current()['digest'],first['digest'])
