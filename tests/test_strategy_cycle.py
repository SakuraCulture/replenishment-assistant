"""Decision loop invariants which are difficult to reproduce with a single desktop."""
from contextlib import closing
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

import product_strategies as rules
import strategy_job as job
import work_repository as wr
from product_strategy_batch import Scope
from strategy_analysis import input_signatures, run_review, analyze, total
from strategy_projection import applies, transition
from workbench_writer import transaction


class Catalog:
    signatures=None
    def validation(self, keys):
        return {k: {'name': k+'样品', 'unit': '件'} for k in keys}


class DecisionCycleTests(TestCase):
    def setUp(self):
        tmp=TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo=rules.Repository(wr.Repository(Path(tmp.name)).path)
        self.shops={'A':{},'B':{},'C':{}}

    def build(self,items=2):
        j=job.Job(job.ADD,reason='陈列',operator='甲')
        j.resize(Scope(tuple(self.shops),tuple(str(i).zfill(3) for i in range(items))),{})
        j.edit(dict.fromkeys(j.active,{'minimum':'7'}))
        return j

    def report(self,j,keys):
        return run_review(j,tuple(sorted(keys)),self.repo,self.shops,Catalog(),{},None,None,('scope',),{},None)

    def commit(self,j,r):
        with patch('product_strategy_ui.roster',return_value=self.shops):
            return job.commit(j,r,self.repo,None,self.shops,j.operator,lambda _:None,None)

    def blocks(self,j):
        with closing(wr.read_connection(self.repo.path)) as db:
            return {(k,i):(h,r) for k,i,h,r in db.execute(
                f'SELECT section,part,digest,rowid FROM {job.BLOCKS} WHERE job=?',(j.uid,))}

    def test_prior_inline_draft_and_explicit_scope(self):
        j=self.build()
        j.only_marked=True
        j.marks=(1,2)
        j.query='B'
        data=j.state()
        data.pop('context')
        with transaction(self.repo.path,operation='product_strategy.draft') as db:
            job.persist(db,j,job.pack(data))
        other=job.load_job(self.repo,j.uid)
        self.assertEqual(other.context,{})
        self.assertEqual(other.marks,(1,2))
        self.assertEqual(other.pending(),j.active)
        self.assertEqual(other.query,'B')
        self.assertEqual(other.edits,j.edits)

    def test_legacy_drill_restores_local_undo_from_disk_and_ignores_outside(self):
        for axis,key in ((0,'A'),(1,'000')):
            j=self.build()
            j.drill=(axis,key)
            data=j.state()
            data.pop('context')
            with transaction(self.repo.path,operation='product_strategy.draft') as db:
                job.persist(db,j,job.pack(data))
            copy=job.load_job(self.repo,j.uid)
            before=copy.restored_baseline()
            match={n for n in j.active if job.pair_of(j.row(n))[axis]==key}
            self.assertEqual(set(before),match)
            n=min(match)
            copy.edit({n:{'minimum':'3'}})
            with self.assertRaises(ValueError):
                copy.undo_local([n,min(j.active-match)],before)
            self.assertEqual(copy.row(n)['minimum'],'3')
            copy.undo_local([n],before)
            self.assertEqual(copy.edits,j.edits)
            copy.active.difference_update(match)
            self.assertFalse(copy.restored_baseline())

    def test_local_undo_preserves_prior_excel_correction_and_identity(self):
        j=self.build()
        j.source={'file':{'name':'隔离.xlsx'},'content':b'original'}
        j.kind='Excel'
        j.edit({1:{'operation':'新增'}},'原位修正')
        seed=j.local_baseline([1])
        j.edit({1:{'minimum':'12'}})
        j.undo_local([1],seed)
        self.assertEqual(j.edits[1],{'operation':'新增','minimum':'7'})
        self.assertEqual(j.trail[-1][2:],('撤销局部调整',j.edits[1]))
        self.assertEqual(j.source['content'],b'original')

    def test_segmented_autosave_reuses_unmodified_blocks_with_recovery_context(self):
        j=self.build(500)
        j.drill=(0,'A')
        j.context={'locations':{'1':{'position':{'y':42}}},'local_seed':{'1':[{'minimum':'7'},False]}}
        j.marks=(1,503)
        j.disk=job.save_job(self.repo,j)
        before=self.blocks(j)
        j.edit({1:{'minimum':'9'}})
        j.disk=job.save_job(self.repo,j)
        after=self.blocks(j)
        self.assertEqual({key for key,b in before.items() if after.get(key)!=b},{('edits',0)})
        loaded=job.load_job(self.repo,j.uid)
        self.assertEqual(loaded.drill,j.drill)
        self.assertEqual(loaded.marks,j.marks)
        self.assertEqual(loaded.context,j.context)
        self.assertEqual(loaded.restored_baseline()[1][0],{'minimum':'7'})
        self.assertEqual(len(loaded.restored_baseline()),500)
        self.assertEqual(loaded.edits,j.edits)
        self.assertEqual(len(loaded.pending()),1500)
        self.assertEqual(self.repo.list(),[])
        job.abandon(self.repo,loaded)
        self.assertFalse(self.blocks(j))
        self.assertFalse(job.drafts(self.repo))

    def test_missing_draft_section_never_opens_partial_job(self):
        j=self.build(340)
        j.disk=job.save_job(self.repo,j)
        with transaction(self.repo.path,operation='product_strategy.draft') as db:
            db.execute(f'DELETE FROM {job.BLOCKS} WHERE job=? AND section=? AND part=0',(j.uid,'rows'))
        with self.assertRaises(wr.Conflict):
            job.load_job(self.repo,j.uid)
        self.assertEqual(self.repo.list(),[])

    def test_view_switch_reuses_disk_segments_and_checks_stale_writer(self):
        j=self.build(400)
        j.disk=job.save_job(self.repo,j)
        written=job.view_stamp(j)
        blocks=self.blocks(j)
        losing=j.snapshot()
        j.context={'view':2,'locations':{'2':{'query':'商品','position':{'y':5}}}}
        j.query='商品'
        j.operator='乙'
        with patch('strategy_job.encode_draft',side_effect=AssertionError('不应重写数量分段')):
            j.disk=job.save_job(self.repo,j,written=written)
            with self.assertRaises(wr.Conflict):
                job.save_job(self.repo,losing,written=written)
        self.assertEqual(blocks,self.blocks(j))
        restored=job.load_job(self.repo,j.uid)
        self.assertEqual((restored.context,restored.operator,restored.edits),(j.context,'乙',j.edits))
        j.marks=(456,)
        j.disk=job.save_job(self.repo,j,written=written)
        self.assertEqual(job.load_job(self.repo,j.uid).marks,j.marks)
        written=job.view_stamp(j)
        j.edit({456:{'minimum':'11'}})
        j.disk=job.save_job(self.repo,j,written=written)
        self.assertEqual(job.load_job(self.repo,j.uid).row(456)['minimum'],'11')

    def test_indirect_and_target_are_distinct_from_costs(self):
        first=analyze(((None,None),(5,10)),dict(position=Decimal(3),price=Decimal(2),
                      sale=Decimal(3),wh='山东仓'),(Decimal(0),Decimal(6)))
        second=analyze(((None,None),(None,None)),dict(position=Decimal(0),price=Decimal(2),
                      sale=Decimal(3),wh='山东仓'),(Decimal(6),Decimal(0)))
        first['changed']=True
        second['indirect']=True
        a=total([first,second])
        self.assertEqual((a['changed'],a['indirect'],a['count']),(1,1,2))
        self.assertEqual((a['target'],a['target_known'],a['ceiling']),(15,1,30))
        self.assertEqual((a['gap_cost'],a['cost'],a['saving'],a['net']),(4,12,12,0))

    def test_second_autosave_fails_after_first_window_wins(self):
        j=self.build(340)
        j.disk=job.save_job(self.repo,j)
        other=job.load_job(self.repo,j.uid)
        j.edit({6:{'minimum':'13'}})
        j.disk=job.save_job(self.repo,j)
        other.edit({6:{'minimum':'99'}})
        with self.assertRaises(wr.Conflict):
            job.save_job(self.repo,other)
        with self.assertRaises(wr.Conflict):
            job.abandon(self.repo,other)
        self.assertEqual(job.load_job(self.repo,j.uid).row(6)['minimum'],'13')

    def test_partial_submit_trims_blocks_and_context_without_losing_unsubmitted_edits(self):
        j=self.build(201)
        j.marks=(1,3,5)
        j.drill=(0,'B')
        j.context={'locations':{'2':{'query':'C'}}}
        j.disk=job.save_job(self.repo,j)
        old=j.snapshot()
        subset=set(j.marks)
        saved,remaining=self.commit(j,self.report(j,subset))
        self.assertEqual(len(saved),3)
        self.assertTrue(remaining)
        self.assertFalse(self.blocks(j))
        other=job.load_job(self.repo,j.uid)
        self.assertEqual(other.pending(),j.active-subset)
        self.assertFalse(other.marks or other.drill or other.context)
        self.assertEqual(other.uid,j.uid)
        with self.assertRaises(wr.Conflict):
            job.save_job(self.repo,old)
        other.edit({2:{'maximum':'21'}})
        other.disk=job.save_job(self.repo,other)
        self.assertEqual(job.load_job(self.repo,j.uid).row(2)['maximum'],'21')

    def test_late_draft_writer_cannot_recreate_closed_submission(self):
        j=self.build()
        stale=j.snapshot()
        self.commit(j,self.report(j,j.active))
        self.assertFalse(job.drafts(self.repo))
        with self.assertRaises(wr.Conflict):
            job.save_job(self.repo,stale)
        self.assertEqual(len(self.repo.list()),6)
        self.assertFalse(job.drafts(self.repo))

    def test_bad_subset_identity_refused_before_writing_anything(self):
        j=self.build()
        r=self.report(j,(1,2,3,4))
        r['keys']=(2,3,4,5)
        with self.assertRaises(wr.Conflict):
            self.commit(j,r)
        self.assertFalse(self.repo.list())

    def test_hidden_mark_does_not_change_pending_or_allow_outside_write(self):
        j=self.build()
        j.query='B'
        j.drill=(0,'A')
        j.marks=(1,5)
        self.assertEqual(j.pending(),set(range(1,7)))
        j.active-={5,6}
        self.assertEqual(j.pending(),{1,2,3,4})
        self.assertEqual(j.pending(outside=True),{5,6})
        with self.assertRaises(ValueError):
            j.edit({1:{'minimum':99},6:{'minimum':99}})
        self.assertEqual(j.row(1)['minimum'],'7')

    def test_signatures_track_inventory_sales_and_budget_even_without_replacing_host(self):
        result={'rows':[dict(B='A',E='1',K=-3,L=1,J=6)],'effective_settings':{'budget':100}}
        inventory={'A':result}
        loaded={'normalized':[({'B':'A','K':-3},{})]}
        f=lambda:input_signatures(['A'],inventory,loaded,None)['A']
        values=[f()]
        for key in ('K','L','J'):
            result['rows'][0][key]+=1
            values.append(f())
        result['effective_settings']['budget']+=1
        values.append(f())
        loaded['normalized'][0][0]['K']=1
        values.append(f())
        self.assertEqual(len(set(values)),6)

    def test_unknown_price_and_unknown_inventory_are_never_zero_or_added_to_gross(self):
        fact={'position':Decimal(-1),'price':Decimal('2.50'),'wh':'山东仓','month':Decimal(6)}
        terms=((None,None),(3,None))
        one=analyze(terms,fact,(Decimal(0),Decimal(6)))
        two=analyze(terms,dict(fact,price=None),(Decimal(6),Decimal(0)))
        three=analyze(terms,dict(fact,position=None),(Decimal(6),Decimal(0)))
        a=total([one,two,three])
        self.assertEqual((a['count'],a['gap_known'],a['cost_known'],a['waiting']),(3,2,1,2))
        self.assertEqual((a['gap'],a['cost'],a['net']),(6,15,15))
        self.assertIsNone(three['gap'])
        self.assertIsNone(two['saving'])
        self.assertIn('不比较缺值',transition(total([one]),a))
        self.assertFalse(applies(two,0,1,None,Decimal(1)))
        self.assertFalse(applies(three,0,3,None,Decimal(0)))
        self.assertTrue(applies(one,1,2,Decimal(6),Decimal(6)))
        self.assertTrue(applies(one,2,3,Decimal(-2),Decimal(-1)))
