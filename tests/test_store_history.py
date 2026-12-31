"""Partial directory, existing enterprise and the local maintenance boundary."""
from contextlib import closing
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import openpyxl

import aoxiang_directory as directory
import store_history as history
import store_links
import store_profiles as profiles
import store_reconcile as links
from store_profile_query import roster
from work_repository import Repository, Conflict, dumps


class History(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.root = Path(root.name)
        self.work = Repository(self.root)
        self.repo = profiles.Repository(self.work.path)
        self.config = self.root/'aoxiang/component-state/config/portable.config.json'
        self.sheet = self.root/'stores.xlsx'
        self.bind()
        self.sync(('C','目录店'))
        with closing(self.work.connect()) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS product_holding_policies("
                       "store TEXT,enabled INTEGER,starts TEXT,ends TEXT,payload TEXT)")
            db.execute("CREATE TABLE IF NOT EXISTS jst_auto_profiles(store TEXT, warehouse TEXT, payload TEXT)")
            for c in ('A','B','D','E'):
                db.execute("INSERT INTO product_holding_policies VALUES(?,1,'2026-01-01',NULL,'{}')",(c,))
            db.execute("INSERT INTO product_holding_policies VALUES('F',0,'2026-01-01',NULL,'{}')")
            db.execute("INSERT INTO product_holding_policies VALUES('G',1,'2001-01-01','2001-02-01','{}')")
            for c in ('A','D','E','F','G'):
                db.execute("INSERT INTO stores VALUES(?,?)",(c,dumps(dict(name=c+'店',ui=dict(primary='山东仓')))))
            db.execute("INSERT INTO jst_auto_profiles VALUES('L','河北仓','{}')")
            db.execute("INSERT INTO stores VALUES('L',?)",(dumps(dict(name='分仓店')),))

    def bind(self,enterprise='甲',targets=()):
        directory.atomic_json(self.config,dict(tenantBinding=dict(merchantCode=enterprise),targets=targets))

    def file(self,items):
        book=openpyxl.Workbook()
        book.active.append(['门店编码','门店名称'])
        for row in items:
            book.active.append(row)
        book.save(self.sheet)
        book.close()

    def sync(self,*items):
        self.file(items)
        return directory.import_for_settings(self.root,self.sheet)

    def snapshot(self):
        return self.repo.snapshot(linked=True)

    def test_earned_identity_local_only(self):
        before=self.work.stores()
        links.resume(self.root)
        snap=self.snapshot()
        self.assertEqual(set(snap['profiles']),{'A','C','D','E','L'})
        self.assertEqual({i['code'] for i in snap['pending']},{'B','F','G'})
        self.assertFalse(snap['profiles']['A']['status'])
        self.assertIsNone(snap['profiles']['A']['target'])
        self.assertEqual(self.work.stores(),before)
        self.assertTrue(roster(snap)['A']['outside'])
        self.assertFalse(history.strategy_issue(roster(snap)['A']))
        self.assertEqual(snap['directory'],{'C':'目录店'})
        with closing(self.work.connect()) as db:
            self.assertEqual(db.execute("SELECT code FROM directory_store_links_v1").fetchall(),[('C',)])
            history.require_strategy(db,['A'],roster(snap))
            with self.assertRaises(Conflict):store_links.require(db,['A'],directory=True)
            with self.assertRaises(Conflict):history.require_strategy(db,['B'])
            with self.assertRaises(Conflict):history.require_strategy(db,['F'])
        links.resume(self.root)
        self.assertEqual(self.snapshot()['profiles'],snap['profiles'])

    def test_confirmed_remove_cannot_be_revived_by_old_business(self):
        self.sync(('A','A店'))
        self.file([('C','目录店')])
        old=self.snapshot()
        with self.assertRaises(ValueError):
            directory.import_for_settings(self.root,self.sheet,mode='full')
        self.assertEqual(self.snapshot()['directory'],old['directory'])
        proof=directory.preview_for_settings(self.root,self.sheet,'full')
        self.assertEqual(proof['affected'],[('A','A店')])
        directory.import_for_settings(self.root,self.sheet,mode='full',approved=proof)
        self.assertIn('移出',history.strategy_issue(roster(self.snapshot())['A']))
        self.sync(('C','目录店'))
        with closing(self.work.connect()) as db:
            with self.assertRaises(Conflict):history.require_strategy(db,['A'])
        self.assertEqual(self.snapshot()['profiles'],old['profiles'])
        self.sync(('A','A店'))
        self.assertFalse(history.strategy_issue(roster(self.snapshot())['A']))

    def test_shrink_preview_stale_source_and_workspace(self):
        self.sync(('A','A店'),('B','B店'))
        before=self.snapshot()['directory']
        self.file([('C','目录店')])
        proof=directory.preview_for_settings(self.root,self.sheet,'full')
        self.file([('C','替换店')])
        with self.assertRaises(ValueError):
            directory.import_for_settings(self.root,self.sheet,mode='full',approved=proof)
        self.assertEqual(before,self.snapshot()['directory'])
        proof=directory.preview_for_settings(self.root,self.sheet,'full')
        self.sync(('H','H店'))
        self.file([('C','替换店')])
        with self.assertRaises(ValueError):
            directory.import_for_settings(self.root,self.sheet,mode='full',approved=proof)
        self.assertIn('H',self.snapshot()['directory'])

    def test_restore_then_corrupt(self):
        original=self.snapshot()['directory']
        self.sync(('A','A店'))
        current=self.snapshot()
        self.assertEqual(set(current['directory']),{'A','C'})
        preview=directory.preview_for_settings(self.root,None,'restore')
        self.assertEqual(preview['affected'],[('A','A店')])
        d=directory.import_for_settings(self.root,None,mode='restore',approved=preview)
        self.assertEqual(original,self.snapshot()['directory'])
        self.assertEqual(current['profiles'],self.snapshot()['profiles'])
        path=self.root/'aoxiang/sources/store-directory/history'/(d['prior_snapshot']+'.json')
        path.write_text('{}',encoding='utf8')
        with self.assertRaises(ValueError):directory.preview_for_settings(self.root,None,'restore')
        self.assertEqual(original,self.snapshot()['directory'])

    def test_explicit_business_status_not_reactivated(self):
        links.resume(self.root)
        old=roster(self.snapshot())
        edits=[dict(code=c,values=dict(status=s)) for c,s in (('A','已闭店'),('C','暂停营业'))]
        self.repo.commit(profiles.prepare(self.snapshot(),edits),'操作员')
        self.bind(targets=[dict(buyerWarehouseCode='D',enabled=False)])
        links.resume(self.root)
        snap=self.snapshot()
        for c in 'ACD':
            self.assertTrue(history.strategy_issue(roster(snap)[c]))
            with closing(self.work.connect()) as db:
                with self.assertRaises(Conflict):history.require_strategy(db,[c],old)
        self.assertEqual(snap['profiles']['A']['status'],'已闭店')
        self.assertEqual(snap['profiles']['C']['status'],'暂停营业')

    def test_conflict_unattributed_and_switched_enterprise(self):
        self.bind(targets=[dict(buyerWarehouseCode='A',mappingVerifiedAt='2026-01-01',displayName='新店'),
                           dict(buyerWarehouseCode='D',enabled=False),
                           dict(buyerWarehouseCode='B',mappingVerifiedAt='2026-01-01',displayName='乙店')])
        links.resume(self.root)
        s=self.snapshot()
        self.assertIn('B',s['profiles'])
        self.assertNotIn('A',s['profiles'])
        self.assertNotIn('D',s['profiles'])
        self.assertIn('名称',s['continuity']['A']['reason'])
        self.bind('乙')
        with self.assertRaises(Conflict):links.resume(self.root)
        with closing(self.work.connect()) as db:
            with self.assertRaises(Conflict):history.require_strategy(db,['D'])
        self.assertEqual(self.snapshot()['profiles'],s['profiles'])

    def test_unassigned_owner_cannot_adopt_another_tenant(self):
        with closing(self.work.connect()) as db,db:
            db.execute("UPDATE directory_owner_v1 SET merchant=''")
            db.execute("CREATE TABLE IF NOT EXISTS holding_life_batches(tenant TEXT)")
            db.execute("INSERT INTO holding_life_batches(tenant) VALUES('其他企业')")
        with self.assertRaises(Conflict):
            links.resume(self.root)
        with closing(self.work.connect()) as db:
            with self.assertRaises(Conflict):
                history.require_strategy(db,['A'])
            self.assertEqual(db.execute("SELECT merchant FROM directory_owner_v1").fetchone()[0],'')

    def test_prior_platform_proof_cannot_be_replaced(self):
        with closing(self.work.connect()) as db,db:
            db.execute("INSERT INTO directory_store_links_v1 VALUES('A','A店','v',?)",(dumps({'storeId':'1'}),))
        self.bind(targets=[dict(buyerWarehouseCode='A',storeId='2')])
        links.resume(self.root)
        self.assertNotIn('A',self.snapshot()['profiles'])
        with closing(self.work.connect()) as db:
            with self.assertRaises(Conflict):history.require_strategy(db,['A'])

    def test_history_rollback_resume_and_preserve_edit(self):
        before=self.snapshot()
        original=profiles._publish
        n=0
        def write(*args):
            nonlocal n
            original(*args)
            n+=1
            if n==2:raise RuntimeError('注入中断')
        with patch.object(profiles,'_publish',write), self.assertRaises(RuntimeError):
            links.resume(self.root)
        self.assertEqual(before['profiles'],self.snapshot()['profiles'])
        links.resume(self.root)
        self.repo.commit(profiles.prepare(self.snapshot(),[dict(code='A',values=dict(city='原城市'))]),'操作员')
        after=self.snapshot()['profiles']
        links.resume(self.root)
        self.assertEqual(self.snapshot()['profiles'],after)
        self.assertEqual(after['A']['city'],'原城市')

    def test_concurrent_loss_of_basis_prevents_write(self):
        links.resume(self.root)
        old=roster(self.snapshot())
        with closing(self.work.connect()) as db, db:
            db.execute("update product_holding_policies set enabled=0 where store='A'")
            with self.assertRaises(Conflict):history.require_strategy(db,['A'],old)
            history.require_strategy(db,['D'],old)
