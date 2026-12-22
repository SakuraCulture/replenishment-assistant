"""Frozen authority, gap-aware replay and warehouse-local ordering."""
import copy
import sqlite3
import unittest
from contextlib import closing,contextmanager
from unittest.mock import patch

import test_jst as fixture
import jst_batches as b
import jst_orders as orders
import work_repository as wr
import normal_orders
import purchases
import warehouse_catalog
from allocation_dependencies import Holds,exclude_connected,ref


class Confirmation(unittest.TestCase):
    def setUp(self):
        self.f=fixture.Service()
        self.f.setUp()
        self.addCleanup(self.f.tearDown)
        self.path=self.f.path
        self.f.f.save('return',[{'门店确认数量':8}])
        self.head=self.f.h

    def add(self,store,**items):
        oid='oid-'+store
        p=copy.deepcopy(self.f.f.payload)
        r=p['result']
        r.update(store=store,store_name=store+'店',rows=[{**r['rows'][0],'E':k} for k in items])
        with closing(sqlite3.connect(self.path)) as db,db:
            db.execute('INSERT INTO normal_orders VALUES(?,?,?,?,?,?)',(wr.today(),store,'normal_model',oid,'BH-'+store+'-ZC',1))
            db.execute('INSERT INTO normal_revisions VALUES(?,?,?,?,?)',(oid,1,normal_orders.fingerprint(r),wr.now(),normal_orders.encode(p,db)))
        h=next(h for h in purchases.targets(self.path) if h['store']==store and h['warehouse']=='河北仓')
        with patch.object(self.f.f,'h',h):
            self.f.f.save('return',[{'门店编码':store,'商品编码':k,'门店确认数量':v} for k,v in items.items()])
        return h

    def plan(self,*others):
        c=fixture.catalog(stock=10)
        for sku in ('0002','0003','0004'):
            c['items'][sku]={**c['items']['0001'],'商品编码':sku}
        c['revision']=warehouse_catalog.revision(c['items'])
        return b.preview_new(self.path,[self.head,*others],{'河北仓':c},True)

    def counts(self):
        with closing(sqlite3.connect(self.path)) as db:
            return tuple(db.execute('SELECT count(*) FROM '+t).fetchone()[0]
                         for t in ('jst_generations','jst_reservations','jst_steps'))+(
                db.execute("SELECT count(*) FROM jst_events WHERE action='生成聚水潭订单'").fetchone()[0],)

    def test_queue_keeps_digest_at_click_and_applies_only_existing_preview_authority(self):
        plan=self.plan()
        shown=plan['digest']
        values=plan['payload']
        approved=b.confirmation.with_preview(plan)
        with patch.object(b,'execute',return_value='receipt') as execute:
            self.assertEqual('receipt',b.execute_guided(self.path,values,shown,False))
        self.assertEqual((self.path,approved,False),execute.call_args.args[:3])
        self.assertNotIn('prepare_local_preview',values)
        prior=self.counts()
        values['plans'][0]['summary']['amount']='0.01'
        plan['digest']=orders.digest(values)
        with self.assertRaises(wr.Conflict):
            b.execute_guided(self.path,values,shown,True)
        self.assertEqual(prior,self.counts())

    def test_resume_with_independent_later_success_and_two_links(self):
        plan=self.plan(self.add('B',**{'0001':6,'0002':3}),self.add('C',**{'0002':4,'0003':3}),
                       self.add('D',**{'0003':7}),self.add('E',**{'0004':7}))
        expected=plan['payload']['plans']
        self.assertEqual([p['rows'][0]['quantity'] for p in expected],['8','2','4','7','7'])
        original=orders.put_generation
        def fail(db,p):
            if p['position']==1:raise sqlite3.OperationalError('database is locked')
            original(db,p)
        with patch.object(orders,'put_generation',fail):
            receipt=b.execute(self.path,plan)
        self.assertEqual(receipt['generated'],[expected[-1]['gid']],receipt['errors'])
        self.assertEqual(len(receipt['errors']),4)
        self.assertEqual(b.drain(self.path),[])
        self.assertEqual(self.counts(),(1,1,1,1))
        with patch('time.time',return_value=receipt['retry_at']+.1),patch.object(b,'preview_existing',side_effect=AssertionError):
            result,=b.drain(self.path)
        self.assertEqual(result.get('generated'),[p['gid'] for p in expected],result)
        self.assertEqual(self.counts(),(5,7,5,5))
        self.assertEqual(b.listing(self.path)[0]['status'],'complete')
        self.assertEqual(b.drain(self.path),[])
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM jst_runs').fetchone()[0],1)
            self.assertEqual({k:q for k,q in db.execute('SELECT sku,sum(CAST(quantity AS INT)) FROM jst_reservations GROUP BY sku')},
                             {'0001':10,'0002':7,'0003':10,'0004':7})

    def test_after_commit_error_reads_original_receipt(self):
        plan=self.plan()
        original=orders.transaction
        @contextmanager
        def lost(*a,**k):
            with original(*a,**k) as db:yield db
            if k.get('operation')=='jst.allocation':
                raise OSError('connection dropped after commit')
        with patch.object(orders,'transaction',lost):
            result=b.execute(self.path,plan)
        self.assertEqual(result['recovered_operations'],[plan['payload']['plans'][0]['operation']])
        self.assertEqual(result['errors'],[])
        self.assertEqual(self.counts(),(1,1,1,1))
        self.assertEqual(b.execute(self.path,plan)['generated'],result['generated'])
        self.assertEqual(self.counts(),(1,1,1,1))

    def test_restart_never_consumes_legacy_or_unapproved_run(self):
        plan=self.plan()
        b.register(self.path,plan)
        with closing(sqlite3.connect(self.path)) as db,db:
            row=orders.decode(db.execute('SELECT payload,digest FROM jst_batches').fetchone())
            del row['authorization']
            db.execute('UPDATE jst_batches SET payload=?,digest=?',(wr.dumps(row),orders.digest(row)))
        r,=b.drain(self.path)
        self.assertIn('未留存完整授权',r['error'])
        self.assertEqual(self.counts(),(0,0,0,0))
        self.assertEqual(b.listing(self.path)[0]['status'],'paused')

    def test_restart_protects_changed_local_catalog(self):
        plan=self.plan()
        b.register(self.path,plan)
        self.f.refresh(9999)
        r,=b.drain(self.path)
        self.assertIn('仓资料标签依据已更新',r['errors'][0]['error'])
        self.assertEqual(self.counts(),(0,0,0,0))
        self.assertEqual(b.listing(self.path)[0]['status'],'paused')

    def test_restart_uses_frozen_plan_after_unrelated_refresh(self):
        plan=self.plan()
        b.register(self.path,plan)
        orders.commit_refresh(self.path,orders.prepare_refresh(self.path,'山东仓',catalog=fixture.catalog('山东仓',9999)))
        with patch.object(b,'preview_existing',side_effect=AssertionError):
            result,=b.drain(self.path)
        p=plan['payload']['plans'][0]
        self.assertEqual(result.get('generated'),[p['gid']],result)
        self.assertEqual(orders.get(self.path,p['gid']),p)
        self.assertEqual(self.counts(),(1,1,1,1))

    def test_damaged_reservation_not_treated_as_receipt(self):
        plan=self.plan()
        self.assertFalse(b.execute(self.path,plan)['errors'])
        with closing(sqlite3.connect(self.path)) as db,db:
            db.execute("UPDATE jst_reservations SET quantity='7'")
        result=b.execute(self.path,plan)
        self.assertFalse(result['generated'])
        self.assertIn('回执与占用',result['errors'][0]['error'])
        self.assertEqual(self.counts(),(1,1,1,1))

    def test_skip_unsafe_component_keeps_positions_stock_and_amounts(self):
        plan=self.plan(self.add('B',**{'0001':6,'0002':3}),self.add('C',**{'0002':4}),self.add('D',**{'0004':9}))
        plans=plan['payload']['plans']
        kept=copy.deepcopy(plans[-1])
        exclude_connected(plan,{ref(plans[2]):'待核'})
        self.assertEqual(plan['payload']['plans'],[kept])
        self.assertEqual([s['head']['store'] for s in plan['payload']['skipped']],['T','B','C'])
        self.assertEqual(b.execute(self.path,plan)['generated'],[kept['gid']])
        self.assertEqual(self.counts(),(1,1,1,1))

    def test_unknown_material_and_cross_stock_never_allow_bypass(self):
        plan=self.plan(self.add('B',**{'0002':6}))
        first,second=plan['payload']['plans']
        for bad in ({'old':'old'}, {'rows':[]}, {'rows':[{'sku':None}]},{'material_cross':{'sku':'x'}},
                    {'reserve_other_orders':True},{'manual_correction':True}):
            held=Holds()
            held.add({**first,**bad})
            self.assertTrue(held.covers(second))
            self.assertFalse(held.covers({**second,'head':dict(second['head'],warehouse='山东仓')}))

    def test_discard_drafts_only_in_explicit_deletion_scope(self):
        import zlib
        with closing(sqlite3.connect(self.path)) as db,db:
            db.execute('CREATE TABLE jst_preview_drafts(scope TEXT PRIMARY KEY,batch_id TEXT UNIQUE,day TEXT,snapshot BLOB)')
            for i,hs in enumerate((['a河北仓','a山东仓'],['a山东仓'],['b山东仓'])):
                records=[dict(oid=h[0],warehouse=h[1:]) for h in hs]
                db.execute('INSERT INTO jst_preview_drafts VALUES(?,?,?,?)',
                           (i,i,wr.today(),zlib.compress(wr.dumps(dict(heads=records)).encode())))
            b.deleting_orders(db,[('a','河北仓')])
            self.assertEqual(db.execute('SELECT scope FROM jst_preview_drafts ORDER BY scope').fetchall(),[('1',),('2',)])
            b.deleting_orders(db,[('b',None)])
            self.assertEqual(db.execute('SELECT scope FROM jst_preview_drafts').fetchall(),[('1',)])

    def test_control_switch_failure_preserves_original_run_after_partial_commit(self):
        import threading
        old=self.plan(self.add('B',**{'0002':6}))
        one,two=old['payload']['plans']
        ready=b.register(self.path,old)
        stop=threading.Event()
        def progress(value):
            if getattr(value,'business_event',None):
                stop.set()
        part=orders.commit(self.path,ready,progress=progress,cancel=stop)
        self.assertEqual(part['generated'],[one['gid']])
        other=b.preview_new(self.path,[self.add('C',**{'0001':4})],{'河北仓':fixture.catalog()})
        with patch.object(b,'activate',side_effect=OSError('switch failed')),self.assertRaises(OSError):
            b.execute(self.path,other)
        result,=b.drain(self.path)
        self.assertEqual(result.get('generated'),[one['gid'],two['gid']],result)
        self.assertEqual(self.counts(),(2,2,2,2))
        self.assertEqual(orders.get(self.path,one['gid']),one)
        with closing(sqlite3.connect(self.path)) as db:
            from allocation_confirmation import latest_intent,check_saved
            header=b.context(db,old['payload']['batch_id'])
            persisted,runid=latest_intent(db,header)
            self.assertEqual(runid,old['payload']['runid'])
            self.assertTrue(all(check_saved(db,p,runid) for p in persisted.values()))
        self.assertFalse(b.drain(self.path))
