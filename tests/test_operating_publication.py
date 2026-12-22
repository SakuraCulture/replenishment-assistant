from contextlib import closing
import copy
import sqlite3
from unittest.mock import patch

from operating_data import bindings,publication
from operating_data.audit import ReviewRequired
from test_operating_store import Fixture


class Commit(Fixture):
    def setUp(self):
        super().setUp()
        self.c.configure(self.a,{'daily':True},actor='QA',reason='demo')
        self.ref=self.c.capture(self.v,self.p)
        choice=dict(ref=self.ref,use='daily',mode='active')
        record={'operating':choice,'path':str(self.p),'verified_stores':{self.a.scope:{'rows':3}}}
        self.input={'intake':{'files':[record],'hashes':{str(self.p):self.v.source_sha}}}
        self.job={'results':{self.a.scope:{'import_audit':self.input['intake']}}}
        self.proof=publication.evidence(self.input)
        self.path=self.root/'workbench.sqlite3'

    def mark(self,oid='oid'):
        return publication.signing(self.path,self.v.day,self.proof,self.job,
              [dict(store=self.a.scope,revision=1,digest='digest',oid=oid)],
              {self.a.scope:{'河北仓':1,'山东仓':1}},True,None,'payload',lambda _:None,None)

    def test_retry_before_and_after_commit(self):
        first=self.mark()
        with closing(sqlite3.connect(self.path)) as db:
            db.execute('BEGIN IMMEDIATE')
            db.execute('INSERT INTO old_orders VALUES(1)')
            first.attach(db)
            db.rollback()
        self.assertEqual(3,len(bindings.pending(self.c)))
        second=self.mark('new')
        self.assertEqual([i.id for i,_ in first.entries],[i.id for i,_ in second.entries])
        with closing(sqlite3.connect(self.path)) as db,db:
            db.execute('INSERT INTO old_orders VALUES(1)')
            second.attach(db)
        with patch('operating_data.bindings.reconcile',side_effect=OSError('interrupt')):
            second.acknowledge()
        self.assertEqual(3,len(bindings.pending(self.c)))
        second.acknowledge()
        self.assertFalse(bindings.pending(self.c))
        with closing(sqlite3.connect(self.path)) as db:
            db.execute('BEGIN IMMEDIATE')
            with self.assertRaises(ReviewRequired):
                second.attach(db)
            self.assertEqual(1,db.execute('SELECT count(*) FROM old_orders').fetchone()[0])
            self.assertEqual(3,db.execute('SELECT count(*) FROM odc_receipts').fetchone()[0])
        for i,op in second.entries:
            self.assertEqual(i,publication.verify_receipt(self.path,i.id,deep=True))

    def test_closure_and_lost_audit_are_not_silent_fallback(self):
        saved=copy.deepcopy(self.job)
        self.job['results'][self.a.scope].clear()
        with self.assertRaises(ReviewRequired):
            self.mark()
        self.job=saved
        self.c.configure(self.a,{'daily':False},actor='QA',reason='test')
        with self.assertRaises(ReviewRequired):
            self.mark()
        self.assertTrue(self.c.verify(self.ref,self.a)['rows'])

    def test_crossed_sources_and_digest_blocked(self):
        r=self.input['intake']
        r['hashes'][str(self.p)]='f'*64
        with self.assertRaises(ReviewRequired):
            publication.evidence(self.input)
        r['hashes'][str(self.p)]=self.v.source_sha
        r['files'][0]['verified_stores']={'other':{'rows':3}}
        with self.assertRaises(ReviewRequired):
            publication.evidence(self.input)
