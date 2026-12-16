"""No browser. Verify the read projection independently from the formal intake."""
import copy
import unittest
from decimal import Decimal

import receipt_progress as rp
from receipt_projection import enrich, split
from aoxiang_receipts import validate_observation


class Observations(unittest.TestCase):
    def setUp(self):
        self.lines=[dict(sku=k,unit='件',quantity=str(q),amount=str(q*5)) for k,q in [('100',600),('200',400)]]
        basis=dict(oid='o',number='n',warehouse='河北仓',store='A',revision=2,signedDigest='v')
        self.i=dict(id='buy',identity={'accountId':'a'},basis=basis,supplierCode='SUP',rows=self.lines,
                    totalQuantity='1000',totalAmount='5000')
        self.r=dict(id='buy',scope=dict(orderId='PO',store='A',supplier='SUP'),state='IDLE')
        self.b=dict(orderId='PO',method='known_import_task_and_exact_native_rows',status='待提交')

    def observe(self,a,b,closed=False):
        fields=dict(orderId='PO',store='A',supplier='SUP',status='已完成' if closed else '部分入库' if a or b else '待签收')
        def delivery(x):
            return dict(receivedQuantity=str(x),receivedAmount=str(5*x)) if x is not None else {}
        main=dict(**fields,skuCount=2,quantity='1000',amount='5000',**delivery(a+b if None not in (a,b) else None))
        return dict(schema=1,operation='purchase.receipt.observation',orderId='PO',purchaseId='buy',
             identity=self.i['identity'],basis=self.i['basis'],supplierCode='SUP',observedAt='2026-12-15T00:00:00Z',
             quantityBasis='native_actual_inventory_quantity_no_conversion',terminal=closed,eligible=closed,
             main=main,rows=[dict(**fields,**item,_sourceRow=i,**delivery(q))
                             for i,(item,q) in enumerate(zip(self.lines,(a,b)),2)],
             files=[dict(source=k) for k in ('D16','D17')],issues=[])

    def project(self,o=None):
        return rp.project(self.i,self.b,self.r,o)

    def test_native_proof_unit_issue_blocks_mixed_quantity_even_if_intent_lacks_units(self):
        data=self.observe(600,400,True)
        for line in self.lines:
            del line['unit']  # Older intents keep the verified units only in PO evidence.
        data['rows'][0]['unit']='箱'
        data.update(issues=[dict(code='RECEIPT_UNIT_CHANGED',sku='100',message='入库与采购单位不一致')],eligible=False)
        p=self.project(data)
        self.assertTrue(p['review'] and p['quantity_conflict'])
        self.assertEqual((p['quantity'],p['received'],p['percent'],p['remaining'],p['shortage']),
                         ('1000',None,None,None,None))
        self.assertFalse(p['final'] or p['full'])
        self.assertEqual(p['pending'],1)
        self.assertIsNone(p['lines'][0]['received'])
        self.assertIsNone(p['lines'][0]['difference'])
        self.assertIn('单位',p['lines'][0]['reason'])
        self.assertEqual(p['lines'][1]['received'],'400')
        self.assertEqual(rp.fields(p,str)['receipt_rate'],'待核')
        self.assertEqual(rp.summary([dict(receipt_progress=p)])['known'],0)

    def test_pay_change_keeps_quantity_and_all_visible_projections_flag_the_one_po(self):
        from fulfillment_data import display_group
        value=self.project(self.observe(350,250))
        head=dict(oid='o',number='n',warehouse='河北仓',
                  platform_tracking=dict(payment_basis=(2,'new')),health=dict(payment=True,receipt=False))
        ref=dict(purchase_id='buy',state='BOUND',number='PO',payment_version=1,payment_digest='old')
        enrich(None,[head],{'n':[ref]},{'buy':value})
        p=rp.view(head)
        self.assertEqual((p['quantity'],p['received'],p['percent']),('1000','600','60'))
        self.assertIn('付款',rp.fields(p,str)['receipt_state'])
        self.assertTrue(display_group(head,'receipt','receipt_review'))
        self.assertTrue(display_group(head,'receipt','partial'))
        self.assertFalse(value['review'])
        head['platform_tracking']['payment_basis']=(1,'old')
        enrich(None,[head],{'n':[ref]},{'buy':value})
        self.assertFalse(display_group(head,'receipt','receipt_review'))
        self.assertNotIn('付款',rp.fields(rp.view(head),str)['receipt_state'])

    def test_receipt_review_must_correspond_to_this_purchase_approval_and_payment(self):
        from unittest.mock import patch
        value=self.project(self.observe(600,400,True))
        value.update(observation_sha='proof')
        head=dict(oid='o',number='n',warehouse='河北仓',
                  platform_tracking=dict(payment_basis=(2,'new')),health=dict(payment=True,receipt=True))
        ref=dict(purchase_id='buy',state='BOUND',number='PO',payment_version=1,payment_digest='old')
        review=dict(original={'version':1,'digest':'old'},current={'version':2,'digest':'new'},
                    order_id='PO',purchase_id='buy',observation_sha='proof',reviewer='QA',basis='核对差额')
        for change in ({},{'current':{'version':3,'digest':'newer'}},{'original':{'version':1,'digest':'other'}},
                       {'order_id':'old-po'},{'observation_sha':'other'},{'purchase_id':'another'},{'reviewer':''}):
            with self.subTest(change=change),patch('lifecycle_facts.current',return_value={
                    'payload':{'aoxiang_payment_review':{**review,**change}}}):
                enrich(None,[head],{'n':[ref]},{'buy':value})
                self.assertEqual(rp.view(head)['review'],bool(change))
        self.assertFalse(value['review'])

    def test_export_and_detail_require_the_visible_payment_and_receipt(self):
        from unittest.mock import patch
        from receipt_projection import _require_current
        import sqlite3
        from contextlib import closing
        head={'number':'n','oid':'o','warehouse':'河北仓','revision':2,
              'platform_tracking':dict(payment_basis=(2,'now'),receipt_basis=(None,None))}
        with closing(sqlite3.connect(':memory:')) as db,patch('warehouse_execution.validate_visibility') as guard:
            db.execute('CREATE TABLE lifecycle_versions (oid,revision,warehouse,stage,version,digest)')
            db.execute("INSERT INTO lifecycle_versions VALUES ('o',2,'河北仓','payment',2,'now')")
            db.execute("INSERT INTO lifecycle_versions VALUES ('o',2,'山东仓','receipt',1,'elsewhere')")
            db.execute("INSERT INTO lifecycle_versions VALUES ('o',1,'河北仓','receipt',1,'retired')")
            _require_current(db,head)
            guard.assert_called_once_with(db,head)
            db.execute("INSERT INTO lifecycle_versions VALUES ('o',2,'河北仓','receipt',1,'settled')")
            with self.assertRaisesRegex(ValueError,'刷新'):
                _require_current(db,head)
            head['platform_tracking']['receipt_basis']=(1,'settled')
            _require_current(db,head)
            db.execute("INSERT INTO lifecycle_versions VALUES ('o',2,'河北仓','payment',3,'new')")
            with self.assertRaisesRegex(ValueError,'刷新'):
                _require_current(db,head)

    def test_primary_row_proof_required_without_observation(self):
        p=self.project()
        self.assertEqual(p['quantity'],'1000')
        self.assertIsNone(p['received'])
        self.b.pop('method')
        self.assertIsNone(self.project()['quantity'])
        self.assertEqual(self.project(self.observe(0,0))['quantity'],'1000')

    def test_primary_partial_and_final_are_independent(self):
        for a,b,done,q,left,short,over,percent in [
            (0,0,False,0,1000,None,0,0),(350,250,False,600,400,None,0,60),
            (800,0,False,800,400,None,200,80),(550,400,True,950,0,50,0,95),
            (600,400,True,1000,0,0,0,100),(750,350,True,1100,0,50,150,110)]:
            o=self.observe(a,b,done)
            old=copy.deepcopy(o)
            p=self.project(o)
            actual=[p[name] for name in ('received','remaining','shortage','over','percent','amount')]
            self.assertEqual(actual,[str(v) if v is not None else None for v in (q,left,short,over,percent,q*5)])
            self.assertEqual(o,old)
            if not done:
                with self.assertRaises(ValueError):
                    validate_observation(o,self.i)
            self.assertEqual(p['final'],done)

    def test_unknown_and_incomplete_are_not_zero(self):
        p=self.project(self.observe(None,None))
        self.assertIsNone(p['received'])
        self.assertFalse(p['missing'])
        self.assertEqual(p['pending'],2)
        p=self.project(self.observe(20,None))
        self.assertEqual(p['known_received'],'20')
        self.assertEqual(p['known_amount'],'100')
        self.assertIsNone(p['remaining'])
        self.assertTrue(p['review'])
        self.assertIn('1 款待核',rp.fields(p,str)['receipt_qty'])
        self.assertIsNone(p['percent'])
        x=self.observe(20,None)
        x['main'].update(receivedQuantity=25)
        p=self.project(x)
        self.assertEqual(p['received'],'25')
        self.assertIsNone(p['remaining'])

    def test_wrong_or_insufficient_evidence_never_final(self):
        o=self.observe(550,400,True)
        for edit in (lambda x:x['main'].update(receivedQuantity=999),
                     lambda x:x['main'].update(receivedAmount=0),
                     lambda x:x['rows'][0].update(orderId='PO-old'),
                     lambda x:x['rows'][0].update(unit='箱'),lambda x:x['rows'][0].update(sku='500'),
                     lambda x:x.update(files=[]),lambda x:x.update(eligible=False),
                     lambda x:x['rows'].pop(),lambda x:x.update(basis={**x['basis'],'revision':1})):
            v=copy.deepcopy(o)
            edit(v)
            p=self.project(v)
            self.assertFalse(p['final'],p)
            self.assertTrue(p['review'],p)
            self.assertIsNone(p['shortage'])

    def test_wrong_claimed_supplier_or_po(self):
        self.r['scope']['orderId']='OLD'
        p=self.project(self.observe(400,200))
        self.assertTrue(p['review'])
        self.assertIsNone(p['received'])
        self.assertIsNone(p['percent'])

    def test_disconnect_keeps_credible_record(self):
        o=self.observe(400,200)
        self.r.update(error={'message':'查询超时'},state='NEEDS_REVIEW')
        p=self.project(o)
        self.assertTrue(p['review'] and p['stale'])
        self.assertEqual(p['observed_at'],o['observedAt'])
        self.assertEqual(p['received'],'600')
        self.assertIn('滞后',p['reason'])
        self.assertTrue(rp.fields(p,str)['receipt_state'].startswith('可能滞后'))
        no_observation=rp.fields(self.project(),str)
        self.assertTrue(no_observation['receipt_state'].startswith('同步失败'))
        self.assertNotEqual(no_observation['receipt_qty'],'0')

    def test_cancelled_and_voided_not_projected(self):
        for name in ('已取消','已作废','已关闭','已终止'):
            self.b['status']=name
            p=self.project(self.observe(400,200))
            self.assertIsNone(p['quantity'])
            self.assertIsNone(p['percent'])

    def archived(self):
        receipt=dict(receipt_order_id='PO',purchase=dict(quantity='1000'),quantity='950',
                     value='4750',receipt_breakdown=dict(short='50',extra='0',pending=0))
        return dict(oid='o',warehouse='河北仓',number='n',health={'receipt':True},
                    fulfilment_facts={'receipt':receipt},platform_tracking={'ax_numbers':['PO']})

    def test_archived_receipt_cannot_override_current_conflict(self):
        h=self.archived()
        self.assertEqual(rp.view(h)['shortage'],'50')
        for status in ('版本待核','单位待核','归属待核','关联待核','原采购已失效','资料待核'):
            with self.subTest(status=status):
                h['receipt_progress']=rp.empty('PO',status,'原关联不能证明当前进度')
                self.assertEqual(rp.view(h)['status'],status)
                self.assertIsNone(rp.view(h)['percent'])
                self.assertEqual(rp.summary([h])['known'],0)
                self.assertEqual(h['fulfilment_facts']['receipt']['quantity'],'950')

    def test_retirement_does_not_resurrect_archived_numbers_without_successor(self):
        for state,status in [('BOUND',s) for s in rp.RETIRED]+[('SUPERSEDED','已完成')]:
            with self.subTest(state=state,status=status):
                h=self.archived()
                link=dict(number='PO',state=state,status=status,purchase_id='old')
                enrich(None,[h],{'n':[link]},dict(old=self.project(self.observe(550,400,True))))
                display=rp.view(h)
                self.assertIsNone(display['quantity'])
                self.assertIsNone(display['received'])
                self.assertTrue(display['review'])
                self.assertFalse(display['final'])
                self.assertEqual(h['fulfilment_facts']['receipt']['quantity'],'950')

    def test_failed_host_query_matches_one_purchase_and_observation_only(self):
        from receipt_projection import _token, schedule_warning
        o=self.observe(400,200)
        value=dict(self.project(o),purchase_id='buy',basis_token=_token(self.i['basis']),run_id='run')
        schedule=dict(id='buy',order_id='PO',basis=self.i['basis'],last_state='IDLE',
                      summary=dict(runId='run',observedAt=o['observedAt']),
                      last_error=dict(code='BROWSER_DISCONNECTED',message='原单连接断开'))
        failure=schedule_warning(value,schedule)
        self.assertTrue(failure['stale'] and failure['review'])
        self.assertEqual((failure['received'],failure['observed_at']),('600',o['observedAt']))
        self.assertFalse(value['stale'])
        for change in ({'id':'other'},{'order_id':'X'},{'basis':dict(self.i['basis'],revision=1)},
                       {'retired':True},{'summary':dict(schedule['summary'],runId='earlier')},
                       {'summary':dict(schedule['summary'],observedAt='earlier')},{'last_error':None}):
            self.assertFalse(schedule_warning(value,{**schedule,**change})['stale'])

    def test_warehouse_is_part_of_identity(self):
        heads=[dict(oid='o',warehouse=w,number=w) for w in ('河北仓','山东仓')]
        links={w:[dict(purchase_id=w,number=w,state='BOUND')] for w in ('河北仓','山东仓')}
        obs={h['number']:{**self.project(self.observe(100*k,20)),'po':h['number']} for k,h in enumerate(heads)}
        enrich(None,heads,links,obs)
        self.assertEqual([h['receipt_progress']['received'] for h in heads],['20','120'])
        self.assertEqual(rp.summary(heads)['rate'],'7')

    def group(self):
        keys=[dict(oid=f'o{n}',gid=f'g{n}',online=f'on{n}',payment=3,internal=f'i{n}') for n in (1,2)]
        grouped=[dict(**self.lines[0],unit_price='5',sources=[dict(**k,quantity='300',sku='100') for k in keys]),
                 dict(**self.lines[1],unit_price='5',sources=[dict(**keys[0],quantity='400',sku='200')])]
        return dict(id='f',inputs=keys,rows=grouped)

    def test_split_must_not_revive_conflicting_totals_or_reopen_closed_po(self):
        for metric,field in [('receivedQuantity','received'),('receivedAmount','amount')]:
            with self.subTest(metric=metric):
                observation=self.observe(600,200)
                observation['main'][metric]='1'
                pieces=split(self.project(observation),self.group())
                for p in pieces.values():
                    self.assertTrue(p['review'])
                    self.assertIsNone(p[field])
                    if field=='received':
                        self.assertIsNone(p['percent'])
                        self.assertIsNone(p['remaining'])
        for changes in (dict(eligible=False),dict(files=[])):
            with self.subTest(changes=changes):
                observation={**self.observe(600,200,True),**changes}
                for p in split(self.project(observation),self.group()).values():
                    self.assertFalse(p['partial'])
                    self.assertFalse(p['full'])
                    self.assertIsNone(p['shortage'])
                    self.assertIsNone(p['remaining'])
                    self.assertIn('待核',p['status'])

    def test_grouped_partial_same_sku_never_distributed_by_ratio(self):
        frozen=self.group()
        grouped=frozen['rows']
        pieces=split(self.project(self.observe(400,200)),frozen)
        self.assertEqual([p['quantity'] for p in pieces.values()],['700','300'])
        self.assertTrue(all(v['received'] is None and v['review'] for v in pieces.values()))
        pieces=split(self.project(self.observe(600,200,True)),frozen)
        self.assertEqual([p['shortage'] for p in pieces.values()],['200','0'])
        self.assertEqual(sum(Decimal(p['amount']) for p in pieces.values()),4000)
        grouped[0]['sources'][0]['payment']=4
        with self.assertRaises(ValueError):
            split(self.project(self.observe(600,400,True)),frozen)
