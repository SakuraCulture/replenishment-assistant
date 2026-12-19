from contextlib import closing
import sqlite3

from operating_data import compatibility as compat
from operating_data.audit import ReviewRequired
from operating_data.bridge import selected
from operating_data.publication import Publication
from operating_data.readers import _scope
from test_operating_store import Fixture,event


class Reopen(Fixture):
    def setUp(self):
        super().setUp()
        self.path=self.root/'workbench.sqlite3'
        self.c.configure(self.a,{'capture':True,'history':True,'daily':True},actor='test',reason='offline')
        self.ref=self.c.capture(self.v,self.p)
        self.choice={'mode':'active','use':'daily','ref':self.ref}

    def test_only_previously_committed_claims_continue(self):
        expected=compat.status(self.c)
        self.assertEqual((False,None),expected)
        mark=Publication(self.path)
        mark.reserve('draft:'+self.v.day,'r1',self.a.scope,1,[self.choice])
        rev=compat.switch(self.c,expected,True,'QA','演练')
        with self.assertRaises(ReviewRequired):
            compat.switch(self.c,expected,False,'QA','并发操作')
        with self.assertRaises(ReviewRequired):
            self.c.configure(self.a,{'history':False},actor='QA',reason='停用')
        self.assertEqual({'history','compatibility'},self.c.features(self.a))
        self.assertIsNone(selected(self.c,self.v,self.p,'daily'))
        with self.assertRaises(ReviewRequired):
            _scope(self.choice,self.root,'ax')
        with closing(sqlite3.connect(self.path)) as db,db:
            db.execute('BEGIN IMMEDIATE')
            mark.attach(db)
        with self.assertRaises(ReviewRequired):
            _scope(self.choice,self.root,'ax')
        mark.acknowledge()
        self.assertEqual(self.v,_scope(self.choice,self.root,'ax')[-1])
        Publication(self.path).check([self.choice])
        self.assertIsNone(selected(self.c,self.v,self.p,'daily'))
        other=self.c.capture(event(self.p,'unadopted'),self.p)
        with self.assertRaises(ReviewRequired):
            Publication(self.path).check([dict(self.choice,ref=other)])
        with self.assertRaises(ReviewRequired):
            Publication(self.path).check([dict(self.choice,use='update')])
        with closing(sqlite3.connect(self.path)) as db,db:
            db.execute('DELETE FROM odc_receipts')
        with self.assertRaises(ReviewRequired):
            _scope(self.choice,self.root,'ax')
        compat.switch(self.c,(True,rev),False,'QA','核实')
        self.assertEqual({'capture','history','daily'},self.c.features(self.a))

    def test_damaged_mode_does_not_autoresume(self):
        compat.switch(self.c,compat.status(self.c),True,'QA','演练')
        with self.c.writer('qa') as db:
            db.execute('UPDATE fallback_log SET active=0')
        with self.assertRaises(ReviewRequired):
            self.c.features(self.a)
