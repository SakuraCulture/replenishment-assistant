"""Daily stock is shared only by the orders of one explicit frozen batch."""
import unittest
import threading
from unittest.mock import patch
from contextlib import closing
import sqlite3,copy
import work_repository as wr
import jst_orders as orders, jst_batches as batches, operations_flow as ops
import daily_order_rounds as rounds, operations_rework as rework, order_lifecycle as lifecycle
import test_lifecycle,normal_orders as no
from test_jst import catalog

def create(qa, old=120, demands=(60,60), step=12):
    f=test_lifecycle.LifecycleTests(); f.setUp(); qa.addCleanup(f.tearDown)
    wh=f.h['warehouse']
    assert wh=='河北仓'
    original=f.h
    def add(shop,qty):
        head=original
        if shop!='T':
            oid='oid-'+shop
            p=copy.deepcopy(f.payload);p['result'].update(store=shop,store_name='隔离'+shop)
            with closing(sqlite3.connect(f.path)) as db,db:
                db.execute('INSERT INTO normal_orders VALUES(?,?,?,?,?,?)',(wr.today(),shop,'normal_model',oid,'BH-'+shop+'-ZC',1))
                db.execute('INSERT INTO normal_revisions VALUES(?,?,?,?,?)',(oid,1,no.fingerprint(p['result']),wr.now(),no.encode(p,db)))
            head=next(x for x in lifecycle.current_targets(f.path)if x['store']==shop and x['warehouse']==wh)
        with closing(sqlite3.connect(f.path)) as db,db:
            rounds.schema(db);ops.schema(db)
            db.execute('INSERT INTO lifecycle_routes VALUES(?,?,2)',(head['oid'],head['revision']))
        f.h=head
        f.save('return',[{'门店编码':shop,'门店确认数量':qty}])
        ops.adopt(f.path,[head]);f.h=original
        return head
    add('T',old)
    first=batches.execute(f.path,batches.preview_new(f.path,[original],{wh:catalog(stock=old,step=step)}))
    assert len(first['generated'])==1,first
    new=[add('F'+str(ix),qty)for ix,qty in enumerate(demands,1)]
    return f,first,new

def change(f,qty=60):
    plan=f.plan(f.scan('operations',[{'门店确认数量':qty}]))
    lifecycle.commit(f.path,rework.impact(f.path,plan))

def fresh(f,new,stock=120,step=12):
    return batches.preview_new(f.path,new,{'河北仓':catalog(stock=stock,step=step)},manual_order=True)

def amounts(plan):
    return [(r['before'],r['quantity'],r['after'])for p in plan['payload']['plans']for r in p['rows'] if r['sku']=='0001']


class DailyBatchBalance(unittest.TestCase):
    def test_two_new_snapshots_use_full_available_and_do_not_release_old(self):
        f, first, heads = create(self)
        before = fresh(f, heads)
        ref = [('120','60','60'),('60','60','0')]
        self.assertEqual(amounts(before), ref)
        change(f)
        after = fresh(f, heads)
        with patch.object(wr,'today',return_value='2026-12-30'):
            later = fresh(f, heads)
        self.assertEqual(amounts(after), ref)
        self.assertEqual(amounts(later), ref)
        self.assertNotEqual(after['payload']['states'], later['payload']['states'])
        self.assertEqual(amounts(fresh(f,heads,30)), [('30','30','0'), ('0','0','0')])
        # Confirm a preview created before the old order's handoff changed.
        result = batches.execute(f.path, before)
        self.assertFalse(result['errors'])
        self.assertEqual(len(result['generated']),2)
        replay = batches.execute(f.path,before)
        self.assertEqual(replay['generated'],result['generated'])
        with closing(sqlite3.connect(f.path)) as db:
            self.assertEqual(batches.reservations(db,result['batch_id'],'河北仓'),{'0001':120})
            self.assertEqual(batches.reservations(db,first['batch_id'],'河北仓'),{'0001':120})
            self.assertTrue(rounds.hold(db,first['generated'][0]))
            self.assertEqual(db.execute('SELECT count(*) FROM jst_steps').fetchone()[0],3)

    def test_continue_and_correct_keep_frozen_balance(self):
        f,first,heads=create(self)
        change(f)
        plan=fresh(f,heads,90)
        stop=threading.Event()
        def progress(x):
            if getattr(x,'business_event',None):
                stop.set()
        saved=batches.execute(f.path,plan,progress=progress,cancel=stop)
        self.assertTrue(saved['cancelled'])
        self.assertEqual(len(saved['generated']),1)
        bid=saved['batch_id']
        pending=batches.preview_existing(f.path,bid)
        self.assertEqual(amounts(pending),[('30','30','0')])
        with closing(sqlite3.connect(f.path)) as db,db:
            db.execute('BEGIN IMMEDIATE')
            rounds.protect_stock(db,f.h,'再次更正原需求')
        cont=batches.execute(f.path,pending)
        self.assertEqual(len(cont['generated']),1)
        redo=batches.preview_existing(f.path,bid,[heads[0]],correction=True)
        self.assertEqual(amounts(redo),[('60','60','0')])
        b=batches.execute(f.path,redo)
        self.assertFalse(b['errors'])
        with closing(sqlite3.connect(f.path)) as db:
            self.assertEqual(batches.reservations(db,bid,'河北仓'),{'0001':90})
            self.assertEqual(batches.reservations(db,first['batch_id'],'河北仓'),{'0001':120})
            self.assertEqual(orders.active(db,heads[1]),cont['generated'][0])

    def test_old_affected_preview_needs_review_original_receipts_still_work(self):
        f,first,heads=create(self)
        change(f)
        plan=fresh(f,heads)
        for p in plan['payload']['plans']:
            p['held_others']={'0001':'120'}
        plan['digest']=orders.digest(plan['payload'])
        with patch('operating_data.inventory.batch',side_effect=AssertionError('must not reserve')):
            with self.assertRaisesRegex(wr.Conflict,'旧预览.*重新预览'):
                batches.register(f.path,plan)
        # Simulate a persisted, previously authorized grant from the old writer.
        with patch.object(orders,'require_batch_balance',return_value=None):
            batches.register(f.path,plan)
        bid=plan['payload']['batch_id']
        with self.assertRaisesRegex(wr.Conflict,'重新预览'):
            batches.continue_batch(f.path,bid)
        result=batches.drain(f.path)
        self.assertIn('重新预览',result[0]['error'])
        with closing(sqlite3.connect(f.path)) as db:
            self.assertFalse(batches.reservations(db,bid,'河北仓'))
            self.assertEqual(batches.reservations(db,first['batch_id'],'河北仓'),{'0001':120})
        reviewed=batches.preview_existing(f.path,bid)
        self.assertEqual(amounts(reviewed),[('120','60','60'),('60','60','0')])
        saved=batches.execute(f.path,reviewed)
        self.assertEqual(len(saved['generated']),2)
        self.assertFalse(saved['errors'])
        # On resuming a paused batch, activation increments the epoch. A
        # repeated click still carries the original preview, not that epoch.
        repeat=batches.execute(f.path,reviewed)
        self.assertEqual(repeat['generated'],saved['generated'])
        self.assertFalse(repeat['errors'])
        self.assertEqual(batches.continue_batch(f.path,bid)['generated'],saved['generated'])
        altered=copy.deepcopy(reviewed)
        altered['payload']['plans'][0]['rows'][0]['quantity']='1'
        altered['digest']=orders.digest(altered['payload'])
        with self.assertRaisesRegex(wr.Conflict,'回执|确认依据'):
            batches.execute(f.path,altered)
        with closing(sqlite3.connect(f.path)) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM jst_steps').fetchone()[0],3)
            self.assertEqual(batches.reservations(db,bid,'河北仓'),{'0001':120})
            self.assertEqual(batches.reservations(db,first['batch_id'],'河北仓'),{'0001':120})

    def test_old_empty_field_survives_unrelated_change_and_recovery(self):
        f,first,heads=create(self)
        plan=fresh(f,heads)
        for p in plan['payload']['plans']:
            p['held_others']={}
        plan['digest']=orders.digest(plan['payload'])
        batches.register(f.path,plan)
        change(f)
        done,=batches.drain(f.path)
        self.assertEqual(len(done['generated']),2)
        self.assertFalse(done['errors'])
        self.assertFalse(batches.drain(f.path))
        with closing(sqlite3.connect(f.path)) as db:
            self.assertTrue(rounds.hold(db,first['generated'][0]))
            self.assertEqual(batches.reservations(db,done['batch_id'],'河北仓'),{'0001':120})
