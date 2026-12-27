"""Integrity of the actual import/save transaction with and without an original v2 draft."""
from contextlib import closing
from unittest import TestCase
from unittest.mock import patch

import test_strategy_import as fixture
import strategy_store_scope as scope
import strategy_import as flow
import strategy_job as jobs
from strategy_analysis import check_rules
from work_repository import read_connection, Conflict


class ByStore(TestCase):
    def setUp(self):
        f = self.f = fixture.GuidedImportTests()
        f.setUp()
        self.addCleanup(f.doCleanups)
        f.shops.update({'002':dict(name='乙'),'003':dict(name='丙')})
        f.goods['033']=dict(name='二',unit='件')
        self.rows=[['001',f.sku,5],['002',f.sku,2],['002','033',3,1],['004',f.sku,1],['003','033',3]]
        f.j=f.read(self.rows)

    def review(self, split=False, save=True):
        f=self.f
        j=f.j
        flow.recheck(j,f.repo,None)
        review=check_rules(j,tuple(sorted(j.active)),f.repo,f.shops,f.cat,{},None,None,
                           normal_stores=split)
        if save:
            j.disk=jobs.save_job(f.repo,j)
        return review

    def reopen(self):
        f=self.f
        f.j=jobs.load_job(f.repo,f.j.uid)
        return f.j

    def test_remaining_and_rounds(self):
        f=self.f
        full=self.review()
        self.assertEqual(set(full['issues']),{4,5})
        with self.assertRaises(Conflict):
            f.save(full)
        self.assertEqual(f.repo.list(),[])
        chosen=self.review(True)
        self.assertEqual(chosen['keys'],(2,6))
        self.assertEqual(chosen['division']['held'],['002','004'])
        self.assertEqual(chosen['division']['delayed'],1)
        saved=f.save(chosen)
        self.assertEqual(len(saved),2)
        self.assertEqual(f.save(chosen),saved)
        self.assertEqual(len(f.repo.list()),2)
        self.assertEqual(len(jobs.drafts(f.repo)),1)
        with closing(read_connection(f.repo.path)) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM '+jobs.TABLE).fetchone()[0],0)
        j=self.reopen()
        first_token=chosen['token']
        self.assertEqual(j.active,{3,4,5})
        self.assertEqual(len(j.rows),5)
        self.assertEqual(set(j.stores),{'002','004'})
        self.assertEqual(j.form['rounds'][0]['token'],first_token)
        self.assertEqual(sorted(flow.receipts(f.repo,first_token)[-1]['store_scope']['left']),[3,4,5])
        flow.correct(j,{4:dict(minimum=1)},'纠正')
        second=self.review(True)
        self.assertEqual(second['keys'],(3,4))
        self.assertEqual(len(f.save(second)),2)
        self.assertEqual(self.reopen().active,{5})
        f.shops['004']=dict(name='丁')
        last=self.review()
        self.assertEqual(last['keys'],(5,))
        self.assertEqual(len(f.save(last)),1)
        self.assertFalse(jobs.drafts(f.repo))
        self.assertEqual(len(f.repo.list()),5)
        self.assertTrue(all(p['revision']==1 for p in f.repo.list()))
        self.assertEqual(len(flow.receipts(f.repo,last['token'])[-1]['store_scope']['rounds']),3)
        f.j=f.read(self.rows)
        with self.assertRaisesRegex(Conflict,'原表已办理'):
            self.review()

    def test_reimport_and_dual_window(self):
        f=self.f
        rep=self.review(True)
        stale=f.j.snapshot()
        f.save(rep)
        with self.assertRaises(Conflict):
            jobs.save_job(f.repo,stale)
        new=self.reopen()
        f.j=f.read(self.rows)
        with self.assertRaisesRegex(Conflict,'未完成作业'):
            self.review()
        f.j=new
        with self.assertRaises((Conflict,ValueError)):
            flow.correct(new,{5:dict(store='001')},'改为已提交门店')
        original=new.snapshot()
        self.review()
        with self.assertRaises(Conflict):
            jobs.save_job(f.repo,original)
        self.assertEqual(len(f.repo.list()),2)

    def test_reject_tampered_scopes(self):
        f=self.f
        review=self.review(True)
        review['division']['remaining'].pop(5)
        with self.assertRaises(Conflict):
            f.save(review)
        with self.assertRaises(Conflict):
            j=f.j.snapshot()
            j.active={2,6}
            flow.recheck(j,f.repo,None)
        f.j.source['content']+=b'!'
        with self.assertRaises(Conflict):
            self.review(True)
        self.assertEqual(f.repo.list(),[])

    def test_rollback_before_receipt(self):
        f=self.f
        rep=self.review(True)
        advance=scope.advance
        def fault(*a):
            advance(*a)
            raise RuntimeError('before commit')
        with patch.object(scope,'advance',side_effect=fault):
            with self.assertRaisesRegex(RuntimeError,'before commit'):
                f.save(rep)
        self.assertEqual(len(f.repo.list()),0)
        self.assertEqual(self.reopen().active,{2,3,4,5,6})
        self.assertFalse(flow.receipts(f.repo,rep['token']))
        with patch.object(f.repo,'save',wraps=f.repo.save) as save:
            original=save._mock_wraps
            def late(*args,**kwargs):
                original(*args,**kwargs)
                raise RuntimeError('lost receipt')
            save.side_effect=late
            self.assertEqual(len(f.save(rep)),2)
        self.assertEqual(self.reopen().active,{3,4,5})

    def test_unknown_ownership_prevents_split(self):
        f=self.f
        f.j=f.read([*self.rows,[None,f.sku,4]])
        with self.assertRaisesRegex(Conflict,'门店编码'):
            self.review(True)
        self.assertEqual(f.repo.list(),[])

    def test_store_identity_blocks_only_that_store(self):
        f=self.f
        f.shops['001']['identity_error']='身份不符'
        f.shops['003']['outside']=True
        self.assertEqual(set(self.review()['issues']),{2,4,5,6})
        with self.assertRaises(Conflict):
            self.review(True)
        self.assertFalse(f.repo.list())
