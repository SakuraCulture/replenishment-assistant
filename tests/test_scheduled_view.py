"""Scheduled review packets still require full, original store blocks."""
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
import pickle

from test_scheduled_replenishment import fixture
from operating_data.publication import evidence
import prep_payload as pp
import deletion_barrier as fence
from prep_budget import DispatchWindow
from scheduled_snapshots import projection
from scheduled_replenishment import Repository
from work_repository import Conflict
import storage_chunks as chunks


class ActualReads(TestCase):
    def test_restrict_only_observed_small_groups_then_release_for_heavy(self):
        source=SimpleNamespace(dispatch_mode='dual',scheduled_focus=None,
                               fast={'A':12000,'B':12000,'C':12000})
        window=DispatchWindow(4,source,source.fast)
        self.assertEqual(window.lanes,4)
        pin=pp.Pinned(Path('test'),'run','A','sha',3000,None)
        window.observed('A',{'_pinned_input':pin})
        self.assertEqual(window.lanes,2)
        window.observed('B',{'_pinned_input':replace(pin,code='B',rows=3001)})
        self.assertEqual(window.lanes,4)
        window.observed('C',{'_pinned_input':replace(pin,code='C',rows=1)})
        self.assertEqual(window.lanes,4)
        self.assertEqual(source.fast['C'],12000)
        for n in (1,2):
            window=DispatchWindow(n,source,source.fast)
            window.observed('A',{'_pinned_input':pin})
            self.assertEqual(window.lanes,n)

    def test_no_assumed_count_for_ambiguous_or_shared(self):
        pin=pp.Pinned(Path('test'),'run','A','sha',10,None)
        for props in ({},{'scheduled_focus':None,'fast':{'A':100}},
                      {'scheduled_focus':None,'dispatch_mode':'original'}):
            options=dict(dispatch_mode='dual',fast={'A':100,'B':100})
            source=SimpleNamespace(**{**options,**props})
            window=DispatchWindow(4,source,['A','B'])
            window.observed('A',{'_pinned_input':pin})
            self.assertEqual(window.lanes,4)


class ResultReceipt(TestCase):
    def setUp(self):
        tmp=TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        work,plan,basis,_,_=fixture(Path(tmp.name))
        repo=self.repo=Repository(work.path)
        rid=self.rid=repo.manual(plan)['id']
        run=repo.claim(rid)
        self.day=run['day']
        epoch=self.epoch=run['epoch']
        self.focus=basis.get('new_focus')
        repo.save_value(rid,'basis',basis,epoch,initial_stores=[
            {**r,'state':'PENDING','message':''} for r in basis['plan']['stores']])
        repo.save_value(rid,'input:A',{'frozen':'original'},epoch)
        self.original=dict(store='A',rows=[],budget={},task={'pid':42},
                           summary={'amount':17.53},extra=['0019001234567890123']*3001,
                           preissue={'edits':{'item':{'warehouse':'河北仓'}},
                                     'risks':[{'warehouse':'山东仓'}]})
        self.packed=chunks.prepare(self.original,compression=1)
        self.owner=(rid,'A',repo.digests(rid)['input:A'],2)
        obj=pp.ScheduledView.project(self.original,self.owner,self.packed.digest,self.focus)
        self.view=pickle.loads(pickle.dumps(obj))

    def save(self,view):
        self.repo.save_value(self.rid,'result:A',view,self.epoch,store='A',encoded=self.packed)

    def test_save_reopen_replay(self):
        self.assertEqual(set(self.view.warehouses),{'河北仓','山东仓'})
        self.assertNotIn('extra',self.view.metadata)
        self.assertEqual(self.view.head,projection(self.original,self.focus))
        self.assertEqual(self.packed,pp.Encoded(self.view,self.packed,self.owner,self.packed.digest)
                         .checked('A',self.owner))
        self.save(self.view)
        repo=Repository(self.repo.path)
        versions=repo.digests(self.rid)
        self.save(self.view)
        self.assertEqual(versions,repo.digests(self.rid))
        self.assertEqual(versions['result:A'],self.packed.digest)
        self.assertEqual(repo.value(self.rid,'result:A'),self.original)
        record=next(r for r in repo.get(self.rid)['stores'] if r['code']=='A')
        self.assertEqual(record['review'],self.view.head)
        self.assertEqual(record['amount'],17.53)

    def test_changed_input_or_foreign_attempt(self):
        with self.assertRaises(Conflict):
            self.save(replace(self.view,identity=('other',*self.owner[1:])))
        with self.assertRaises(Conflict):
            self.save(replace(self.view,head=dict(self.view.head,budget={'amount':42})))
        with self.assertRaises(Conflict):
            self.save(replace(self.view,warehouses=()))
        with self.assertRaises(Conflict):
            self.save(replace(self.view,digest='0'*64))
        obj=pp.ScheduledView.project(self.original,(*self.owner[:2],'other',2),self.packed.digest,self.focus)
        with self.assertRaisesRegex(Conflict,'输入已变化'):
            self.save(obj)
        self.assertNotIn('result:A',self.repo.digests(self.rid))

    def test_warehouse_deletion_still_blocks_and_rolls_back(self):
        with self.repo.db(True) as db:
            fence.mark_warehouses(db,[{'day':self.day,'store':'A','oid':'A','warehouse':'山东仓'}])
        with self.assertRaisesRegex(Conflict,'仓单已删除'):
            self.save(self.view)
        self.assertNotIn('result:A',self.repo.digests(self.rid))
        self.assertEqual(self.repo.digests(self.rid)['input:A'],self.owner[2])

    def test_ax_and_jst_permissions_preserved(self):
        def ref(platform,scope):
            return dict(mode='active',use='scheduled',ref={'source_sha':'a','access':{
                'scope':scope,'platform':platform}})
        self.original.update(import_audit={'files':[dict(path='f',operating=ref('ax','A'),
            verified_stores={'A':{'rows':2}})],'hashes':{'f':'a'}},
            catalogs={'河北仓':{'operating':ref('jst','河北仓'),'items':[3]*100,'source_sha256':'a'}})
        obj=pp.ScheduledView.project(self.original,self.owner,self.packed.digest,self.focus)
        self.assertEqual(evidence(self.original),evidence(obj.metadata))
        self.assertEqual(len(evidence(obj.metadata)),2)
        self.original['import_audit']['hashes']['f']='different'
        from operating_data.audit import ReviewRequired
        with self.assertRaises(ReviewRequired):
            pp.ScheduledView.project(self.original,self.owner,self.packed.digest,self.focus)
