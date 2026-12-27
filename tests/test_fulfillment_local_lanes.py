"""Local rendering never freezes a right to pay, submit or change an order."""
from contextlib import closing
from pathlib import Path
import sqlite3
import unittest
from unittest.mock import patch

import aoxiang_purchase_tasks as tasks
import jst_auto_order as jst
import lifecycle_read_proofs as proofs
import local_purchase_previews as previews
import test_jst_auto_order as auto
import test_aoxiang_purchase_tasks as purchase


class LocalPreparation(unittest.TestCase):
    def test_new_work_has_to_be_unambiguous(self):
        rows=[dict(item_id=str(i),position=i,state='PENDING',
                   head=dict(oid=str(i),warehouse='河北仓'),
                   expected_payment=dict(version=1,digest='h')) for i in range(12)]
        job=dict(kind='prepare', daily_preview=True, items=rows)
        self.assertTrue(previews.new_only(job))
        for extra in [dict(dispatch_keys=[]),dict(automatic=True),dict(kind='upload'),dict(successor='other')]:
            self.assertFalse(previews.new_only({**job,**extra}))
        for extra in [dict(package={'id':'p'}),dict(head=rows[0]['head']),dict(purchase_id='old'),
                      dict(expected_payment={}),dict(error={'code':'PENDING'}),dict(attempts=1),
                      dict(rebuild={'id':'old'}),dict(submission_started=True),dict(state='PREPARED')]:
            self.assertFalse(previews.new_only(dict(job,items=rows[:-1]+[{**rows[-1],**extra}])))

    def test_payment_proofs_are_transaction_order_and_stage_specific(self):
        h=dict(oid='X',revision=2,warehouse='山东仓')
        with closing(sqlite3.connect(':memory:')) as a, closing(sqlite3.connect(':memory:')) as b:
            a.execute('BEGIN');b.execute('BEGIN')
            with proofs.payment_item(a,True):
                captured,_=proofs.payment_upstream(a,h,None,None)
                captured.update({'return':1,'operations':2,'payment':3,'jst':4})
                self.assertEqual(proofs.payment_upstream(a,h,None,None)[1],{'return':1,'operations':2})
                self.assertIsNone(proofs.payment_upstream(b,h,None,None)[1])
                self.assertIsNone(proofs.payment_upstream(a,dict(h,warehouse='河北仓'),None,None)[1])
                a.rollback()
                self.assertIsNone(proofs.payment_upstream(a,h,None,None)[1])
            self.assertEqual(proofs.payment_upstream(b,h,None,None),(None,None))

    def test_original_workbook_only_published_on_owner_after_recheck(self):
        f=auto.AutoOrders();f.setUp();self.addCleanup(f.doCleanups)
        f.configure(f.head)
        dto=jst._render_native((f.path,f.selected[0],None,None),None)
        self.assertNotIn('error',dto)
        self.assertIsNone(f.read(dto['snapshot']['online']))
        with patch.object(jst,'_shop',return_value={'name':'另一平台门店'}):
            with self.assertRaisesRegex(ValueError,'已更新'):
                jst._publish_native(f.path,f.selected[0],dto,None,lambda _:None)
        self.assertIsNone(f.read(dto['snapshot']['online']))
        key=jst._publish_native(f.path,f.selected[0],dto,None,lambda _:None)
        old=f.read(key,workbook=True)
        self.assertEqual(old['workbook'],dto['workbook'])
        self.assertEqual(jst.prepare(f.path,f.selected)['ready'],[key])
        self.assertEqual(f.read(key)['sequence'],old['sequence'])

    def _make(self):
        f=purchase.PurchaseTaskTests();f.setUp();self.addCleanup(f.tearDown)
        seed=previews.Input(str(f.f.path),0,'i',f.f.h,None,f.config,f.suppliers,f.receipt,purchase.CONTRACT)
        return f,previews.render(seed,None)

    def test_preparing_does_not_publish_or_dispatch(self):
        f,artifact=self._make()
        target=f.root/'packages'
        self.assertFalse(target.exists())
        p=tasks.prepare(f.f.path,f.f.h,f.config,f.suppliers,f.receipt,target,purchase.CONTRACT,_prepared=artifact)
        self.assertEqual(p['id'],artifact[0])
        self.assertEqual(Path(p['file']['file']).read_bytes(),artifact[2][1])
        self.assertFalse(p['intent']['createExternalOrder'])
        self.assertEqual(p['intent']['basis']['paymentDigest'],artifact[1]['payment']['digest'])

    def test_changed_template_account_and_source_do_not_publish(self):
        f,p=self._make()
        target=f.root/'packages'
        with self.assertRaisesRegex(ValueError,'账号'):
            tasks.prepare(f.f.path,f.f.h,{**f.config,'account_binding':{'account_id':'other'}},
                          f.suppliers,f.receipt,target,purchase.CONTRACT,_prepared=p)
        self.assertFalse(target.exists())
        # A failed attempt has already reserved its identity for auditing.
        with self.assertRaises(sqlite3.IntegrityError):
            tasks.prepare(f.f.path,f.f.h,f.config,f.suppliers,f.receipt,target,purchase.CONTRACT,_prepared=p)
        seed=previews.Input(str(f.f.path),0,'i',f.f.h,None,f.config,f.suppliers,f.receipt,purchase.CONTRACT)
        p=previews.render(seed,None)
        with self.assertRaisesRegex(ValueError,'预制表'):
            tasks.prepare(f.f.path,f.f.h,f.config,f.suppliers,f.receipt,target,purchase.CONTRACT,
                          _prepared=(p[0],p[1],(p[2][0],b'changed',*p[2][2:])))
        self.assertFalse(list(target.rglob('采购任务.json')))
        self.assertFalse(list(target.rglob('*.xlsx')))
