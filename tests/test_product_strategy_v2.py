"""Safety invariants shared by the manual and workbook entry points."""
from contextlib import closing
from datetime import date,timedelta
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from openpyxl import Workbook
import work_repository as wr
import product_strategies as rules
import strategy_job as job
from product_catalog import Query
from product_strategy_batch import Scope
from strategy_analysis import run_review,analyze,total


class Catalog:
    signatures=None
    def validation(self,keys):
        return {k:{'name':k+'商品','unit':'包'} for k in keys}


class StrategyJobs(TestCase):
    def setUp(self):
        tmp=TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name)
        self.repo=rules.Repository(wr.Repository(self.root).path)
        self.shops={'A':{},'B':{},'C':{}}
        self.d=wr.today()
        self.j=job.Job(job.ADD,reason='陈列',operator='测试')
        self.j.resize(Scope(tuple(self.shops),('01','02')),{})

    def check_job(self,j=None,keys=None):
        j=j or self.j
        ids=tuple(sorted(j.active if keys is None else keys))
        return run_review(j,ids,self.repo,self.shops,Catalog(),{},None,None,('unit',),{},None)

    def save(self,j,r):
        with patch('product_strategy_ui.roster',return_value=self.shops):
            return job.commit(j,r,self.repo,None,self.shops,j.operator,lambda _:None,None)

    def test_partial_discard_and_outside_are_separate(self):
        j=self.j
        j.edit(dict.fromkeys(j.active,{'minimum':12}))
        j.resize(Scope(('A','B'),j.skus),{})
        r=self.check_job()
        actual,kept=self.save(j,r)
        self.assertTrue(kept)
        self.assertEqual(len(actual),4)
        other=job.load_job(self.repo,j.uid)
        self.assertEqual(set(other.active),set())
        self.assertEqual({v['store'] for v in other.rows.values()},{'C'})
        job.abandon(self.repo,other)
        self.assertEqual(len(self.repo.list()),4)

    def test_reopen_filter_targets_price_spec_and_period(self):
        j=self.j
        j.kind=job.TEMP
        j.query='A'
        j.marks=(1,)
        j.only_marked=True
        j.specs={'01':Query(tags=frozenset({'茶'}),price=(Decimal('3.50'),None))}
        j.start=j.end=self.d
        j.edit({1:{'maximum':'0'},2:{'minimum':'12'}})
        j.undo([2])
        job.save_job(self.repo,j)
        restored=job.load_job(self.repo,j.uid)
        for k in ('start','end','kind','edits','withdrawn','operator','query','marks','only_marked','specs'):
            self.assertEqual(getattr(j,k),getattr(restored,k))
        self.assertEqual(self.repo.list(),[])

    def test_same_job_simultaneous_windows_roll_back_entire_formal_write(self):
        j=self.j
        j.edit(dict.fromkeys(j.active,{'minimum':2}))
        j.disk=job.save_job(self.repo,j)
        second=job.load_job(self.repo,j.uid)
        r=self.check_job()
        second.edit({1:{'minimum':42}})
        job.save_job(self.repo,second)
        with self.assertRaisesRegex(wr.Conflict,'草稿'):
            self.save(j,r)
        self.assertFalse(self.repo.list())
        self.assertEqual(job.load_job(self.repo,j.uid).row(1)['minimum'],42)

    def test_overlay_change_between_review_and_commit(self):
        self.j.edit(dict.fromkeys(self.j.active,{'minimum':5}))
        r=self.check_job()
        other=self.j.snapshot()
        other.uid='other'
        other.edit({1:{'minimum':30}})
        self.save(other,self.check_job(other,[1]))
        with self.assertRaises(wr.Conflict):
            self.save(self.j,r)
        self.assertEqual(len(self.repo.list()),1)

    def test_changed_draft_cannot_replay_previous_review(self):
        self.j.edit({1:{'minimum':7}})
        r=self.check_job(keys=[1])
        self.j.undo([1])
        with self.assertRaises(wr.Conflict):
            self.save(self.j,r)
        self.assertEqual(self.repo.list(),[])

    def test_expired_restore_is_not_renewal(self):
        day=(date.fromisoformat(self.d)-timedelta(days=1)).isoformat()
        prior=dict(id='abc',revision=1,store='A',sku='01',enabled=False,start=day,end=day)
        j=job.Job(job.RESUME)
        j.resize(Scope(('A',),('01',)),{('A','01'):[prior]})
        with self.assertRaisesRegex(ValueError,'到期'):
            j.request(1,j.basis)

    def test_check_duplicate_and_conflict_after_repair(self):
        w=Workbook()
        sheet=w.active
        sheet.title='商品经营策略'
        sheet.append(['门店编码','商品编码','操作','最低持有量','最高持有量','经营原因'])
        for sku,hi in [('01',12),('01',12),('02',0)]:
            sheet.append(['A',sku,'启用',8,hi,'经营'])
        path=self.root/'v1.xlsx'
        w.save(path)
        j=job.sheet_job(path,self.repo,self.d)
        self.assertEqual(self.check_job(j)['groups'],{'缺少原策略或版本':{2,3,4}})
        j.edit(dict.fromkeys(j.active,{'operation':'新增'}))
        self.assertEqual(self.check_job(j)['groups'],{'重复记录':{2,3},'上下限冲突':{4}})
        job.save_job(self.repo,j)
        self.assertEqual(job.load_job(self.repo,j.uid).source['content'],path.read_bytes())

    def test_disjoint_pairs_do_not_expand(self):
        j=job.Job(job.ADD)
        j.seed([(('A','01'),None),(('B','02'),None)],{})
        self.assertEqual({job.pair_of(j.row(n)) for n in j.active},{('A','01'),('B','02')})

    def test_negative_position_and_missing_price(self):
        facts={'position':Decimal(-3),'wh':'河北仓','sale':Decimal(7)}
        r=analyze(((None,None),(12,None)),facts,(Decimal(3),Decimal(6)))
        self.assertEqual(r['gap'],12)
        self.assertIsNone(r['gap_cost'])
        self.assertIsNone(r['cost'])
        self.assertEqual(r['target'],84)
        self.assertIsNone(total([r])['cost'])
        self.assertIsNone(analyze(((None,None),(12,None)),{})['gap'])

    def test_no_spurious_revision_and_clear_is_not_zero(self):
        j=self.j
        j.edit({1:{'maximum':0}})
        self.save(j,self.check_job(j,[1]))
        stored=self.repo.list()
        q=job.Job(job.ADJUST,operator='测试')
        q.resize(Scope(('A',),('01',)),rules.grouped(stored))
        q.edit({1:{'maximum':0}})
        self.assertFalse(self.check_job(q)['proposal']['changes'])
        q.edit({1:{'maximum':None}})
        self.save(q,self.check_job(q))
        self.assertIsNone(self.repo.list()[0]['maximum'])
        self.assertEqual(len(self.repo.history(stored[0]['id'])),2)
