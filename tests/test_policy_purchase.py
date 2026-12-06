"""Policy completion uses the verified PO, independent of warehouse receipt facts."""
import json
import sqlite3
import unittest
from contextlib import closing
from pathlib import Path

import order_lifecycle as lc
import policy_progress as pp
from policy_purchase import DONE,REVIEW
from test_aoxiang_purchase import PurchaseFixture


class PolicyPurchase(PurchaseFixture,unittest.TestCase):
    def setUp(self):
        super().setUp()
        plan=self.paid()
        h=plan['head']
        self.head=h
        basis={k:h[k] for k in ('number','oid','revision','warehouse','store')}
        basis.update(signedDigest=h['digest'],visibilityToken=h['visibility_token'],
                     paymentVersion=plan['payment']['version'],paymentDigest=plan['payment']['digest'])
        self.record={'intent':dict(basis=basis,rows=plan['rows']),
                     'binding':dict(orderId='PO1',status='待提交',verifiedAt=pp.plans.now(),
                                    method='known_import_task_and_exact_native_rows')}
        self.file=Path(self.f.path).parent/'aoxiang/component-state/state.sqlite'
        self.file.parent.mkdir(parents=True,exist_ok=True)
        with closing(sqlite3.connect(self.file)) as ax,ax:
            ax.execute('CREATE TABLE purchase_creates(id TEXT PRIMARY KEY, state TEXT, platform_order TEXT, payload TEXT)')
            ax.execute('CREATE TABLE purchase_receipts(id TEXT PRIMARY KEY, payload TEXT)')

    def stage(self,state='BOUND',po='PO1',key='ax'):
        with closing(sqlite3.connect(self.file)) as ax,ax:
            ax.execute('INSERT OR REPLACE INTO purchase_creates VALUES(?,?,?,?)',(key,state,po,json.dumps(self.record)))
        with pp.plans.connection(self.f.path) as db:
            return pp.stages(db,self.head)

    def test_accepted_is_not_bound_and_receipt_does_not_change_credit(self):
        self.assertNotEqual(self.stage('ACCEPTED',None)[0],DONE)
        self.assertEqual(self.stage(),(DONE,{'0001':'7'}))
        self.f.save('receipt',[{'收货单号':'PO1','实际收货数量':1}])
        self.assertEqual(self.stage(),(DONE,{'0001':'7'}))
        with pp.plans.connection(self.f.path) as db:
            self.assertEqual(lc.current(db,self.head,'receipt')['payload']['rows'][0]['base_quantity'],'1')

    def test_manual_rows_override_initial_upload_and_void_invalidates(self):
        self.record['binding'].update(method='operator_confirmed_exact_native_rows',
            manualRevision={'rows':[{'sku':'0001','quantity':'4'}]})
        self.assertEqual(self.stage(),(DONE,{'0001':'4'}))
        with closing(sqlite3.connect(self.file)) as ax,ax:
            ax.execute("INSERT INTO purchase_receipts VALUES('ax',?)",(json.dumps({'state':'VOIDED_REVIEW'}),))
        self.assertEqual(self.stage(),(REVIEW,{}))

    def test_incomplete_or_conflicting_binding(self):
        self.assertEqual(self.stage(po='PO2')[0],REVIEW)
        self.assertEqual(self.stage('NEEDS_REVIEW')[0],REVIEW)
        self.assertEqual(self.stage()[0],DONE)
        self.assertEqual(self.stage(key='duplicate')[0],REVIEW)

    def test_old_revision_and_foreign_scope_are_not_counted(self):
        b=self.record['intent']['basis']
        for key in ('oid','revision','store','warehouse','signedDigest','number'):
            before=b[key]
            b[key]='different'
            self.assertNotEqual(self.stage()[0],DONE)
            b[key]=before
        b['paymentDigest']='different'
        self.assertEqual(self.stage()[0],REVIEW)

    def test_missing_and_duplicate_po_data_never_zero(self):
        for rows in ([],[{'sku':'0001','quantity':None}],[{'sku':'0001','quantity':'2'}]*2):
            self.record['intent']['rows']=rows
            self.assertEqual(self.stage(),(REVIEW,{}))
