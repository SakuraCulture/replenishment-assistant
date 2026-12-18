from contextlib import closing
from dataclasses import replace
import sqlite3

from test_operating_store import Fixture,ReviewRequired
from operating_data import bindings as b


class Binding(Fixture):
    def setUp(self):
        super().setUp()
        self.ref=self.c.capture(self.v,self.p)
        self.path=self.root/'workbench.sqlite3'
        self.args=(self.c,'job','r1','daily','store:1')

    def test_commit_before_ack_and_no_replay(self):
        item=b.reserve(*self.args,{'limit':100},[self.ref])
        self.assertIsNone(b.reconcile(self.c,item.id))
        self.assertEqual(1,len(b.pending(self.c)))
        with closing(sqlite3.connect(self.path)) as db:
            with self.assertRaises(RuntimeError):
                with db:
                    db.execute('INSERT INTO old_orders VALUES(1)')
                    b.attach(db,item,'op')
                    raise RuntimeError()
            self.assertIsNone(b.reconcile(self.c,item.id))
            with db:
                db.execute('INSERT INTO old_orders VALUES(1)')
                b.attach(db,item,'op')
            self.assertEqual('op',b.reconcile(self.c,item.id))
            self.assertFalse(b.pending(self.c))
            with self.assertRaises(ReviewRequired):
                with db:
                    db.execute('INSERT INTO old_orders VALUES(2)')
                    b.attach(db,item,'op')
            self.assertEqual([(1,)],db.execute('SELECT * FROM old_orders').fetchall())
            self.assertEqual('op',b.reconcile(self.c,item.id))
            with db:
                db.execute('DELETE FROM odc_receipts')
            self.assertRaises(ReviewRequired,b.reconcile,self.c,item.id)

    def test_mixed_latest_and_stale_receipt(self):
        item=b.reserve(*self.args,{},[self.ref])
        new=self.c.capture(replace(self.v,operation='new'),self.p)
        self.assertRaises(ReviewRequired,b.reserve,*self.args,{},[new])
        self.assertRaises(ReviewRequired,b.reserve,*self.args,{'a':1},[self.ref])
        self.assertEqual(item,b.reserve(*self.args,{},[self.ref]))
        self.assertEqual([self.ref],b.load(self.c,item.id).refs)
        with self.c.writer('fixture') as db:
            db.execute('DELETE FROM ref')
        self.assertRaises(ReviewRequired,b.load,self.c,item.id)
