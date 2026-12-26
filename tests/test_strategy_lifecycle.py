"""All writes in temporary copies. Exercise actual repository and writer boundaries."""
from contextlib import closing
from datetime import date,timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
import product_strategies as r
import strategy_plan as p
import strategy_job as jobs
import strategy_lifecycle as life
from strategy_attainment import bounds
import work_repository as wr

D=wr.today()
T=r.after_end(D)
X=('S','01')
Y=('Y','01')
Z=('Z','01')
products={'01':dict(name='商品',unit='瓶')}
stores={s:dict(name=s) for s,k in (X,Y,Z)}
def fact():
    return dict(step=r.decimal(12),wh='山东仓',unit='瓶',price=2.5,position=1,version='cat-v1')


class Lifecycle(TestCase):
    def setUp(self):
        home=TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.repo=r.Repository(wr.Repository(Path(home.name)).path)
        self.f={t:fact() for t in (X,Y,Z)}

    def add(self,pairs=(X,),**kw):
        values=dict(reason='测试',minimum=5,maximum=12)
        values.update(kw)
        proposal=self.repo.preview([dict(values,store=s,sku=k) for s,k in pairs],stores,products)
        return self.repo.save(proposal,stores,products,'人员')

    def view(self,rows,action=life.DELETE,**kw):
        return life.preview(self.repo,[life.pick(x) for x in rows],
            dict(action=action,actor='甲',tenant='',reason='撤销',**kw),self.f,products,stores)

    def save(self,view,**kw):
        return life.commit(self.repo,view,self.f,products,stores,**kw)

    def back(self):
        return life.library(self.repo,'回收站')

    def all(self):
        return self.repo.list()

    def active(self):
        return self.repo.list(day=D)

    def normal(self,op,pairs=(X,),**kw):
        opts=dict(op=op,reason='成立',**kw)
        ref=p.preview(r.grouped(self.all()),pairs,opts,self.f,D,products)
        self.assertTrue(len(p.pending(ref))==len(pairs),[row['problem'] for row in ref['rows'].values()])
        return p.save(self.repo,ref,self.f,'运营')

    def setup_plan(self,pairs=(X,Y),label='总部'):
        return self.normal(p.NEW,pairs,label=label,terms=p.preset('售罄再补'))

    def undo(self,batch,**kw):
        sel=life.undo_picks(self.repo,batch)
        return life.preview(self.repo,sel,dict(action=life.UNDO,actor='乙',tenant='',reason='批次有误',batch=batch,**kw),
                            self.f,products,stores)

    def test_exit_and_fresh_identity(self):
        old=self.add()[0]
        view=self.view([old])
        self.assertEqual((view['rows'][0]['qty'],view['rows'][0]['value']),(-4,'-10.00'))
        rec=self.save(view)
        self.assertEqual(rec,self.save(view))
        self.assertEqual(self.all(),[])
        self.assertFalse(self.repo.active_stores(D) or self.repo.configured(D) or self.repo.scoped_keys('sku'))
        self.assertEqual(self.repo.history(old['id'])[-1],old)
        self.assertEqual(len(self.back()),1)
        newer=self.add()[0]
        self.assertNotEqual(old['id'],newer['id'])
        self.assertEqual(self.save(view),rec)
        self.assertEqual(len(self.all()),1)
        self.assertTrue(self.repo.preview([dict(id=old['id'],expected=1,minimum=3)],stores,products)['notices'])

    def test_overlap_and_restore(self):
        one=self.add()[0]
        two=self.add(minimum=8,name='第二条',temporary=True,start=D,end=T)[0]
        view=self.view([two],related=life.DROP)
        self.assertEqual(view['rows'][0]['after'],'5 / 12')
        self.save(view)
        self.assertEqual(self.all(),[one])
        restore=self.view(self.back(),life.RESTORE)
        self.save(restore)
        self.assertEqual(len(self.all()),2)
        self.assertEqual(self.repo.history(two['id'])[0]['revision'],3)
        self.assertEqual(self.back(),[])

    def test_replace_conflict(self):
        old=self.add()[0]
        self.save(self.view([old]))
        new=self.add(maximum=44)[0]
        blocked=self.view(self.back(),life.RESTORE)
        self.assertEqual(blocked['skipped'],1)
        self.assertIn('现行',blocked['rows'][0]['issue'])
        self.save(self.view(self.back(),life.RESTORE,replace=True))
        self.assertEqual([x['id'] for x in self.active()],[old['id']])
        self.assertEqual(self.back()[0]['id'],new['id'])

    def test_disabled_and_past(self):
        past=(date.fromisoformat(D)-timedelta(days=10)).isoformat()
        self.add(start=past,end=past)
        self.add((Y,),enabled=False)
        self.save(self.view(self.all()))
        self.assertFalse(self.all())
        self.save(self.view(self.back(),life.RESTORE))
        self.assertEqual(len(self.all()),2)
        self.assertFalse(self.active())

    def test_no_evidence_is_not_exemption_for_creating(self):
        self.add()
        entries=self.all()
        with patch.object(life,'binding',return_value='changed'):
            with self.assertRaises(wr.Conflict):self.view(entries)
        review=life.preview(self.repo,[life.pick(x) for x in entries],dict(action=life.DELETE,actor='x',reason='y',tenant=''),{},{},{})
        self.assertIsNone(review['rows'][0]['qty'])
        life.commit(self.repo,review,{},{},{})
        restore=life.preview(self.repo,[life.pick(x) for x in self.back()],dict(action=life.RESTORE,actor='x',reason='y',tenant=''),{},{},{})
        self.assertFalse(restore['count'])

    def test_stop_and_only_clear_one(self):
        self.add(minimum=0,maximum=0)
        view=self.view(self.all(),life.CLEAR,side='maximum')
        self.assertTrue(view['stop'])
        with self.assertRaises(wr.Conflict):self.save(view)
        self.save(view,release=True)
        self.assertEqual(r.active_range(self.all(),D),(0,None))
        uid=next(x for x in life.library(self.repo,'批次撤销') if x[0]=='life')
        self.save(self.undo(uid[:2]))
        self.assertEqual(r.active_range(self.all(),D),(0,0))

    def test_wrong_pair_or_authorization(self):
        x=self.add()[0]
        self.assertFalse(self.view([dict(x,store='Y')])['count'])
        view=self.view([x])
        with patch.object(life,'binding',return_value='X'):
            with self.assertRaises(wr.Conflict):self.save(view)
        view['rows'][0]['changes'][0]['store']='Y'
        with self.assertRaises(wr.Conflict):self.save(view)
        self.assertEqual(self.all(),[x])

    def test_two_windows_and_rollback(self):
        saved=self.add((X,Y,Z))
        first=self.view(saved)
        second=self.view(saved)
        original=r.write_version
        def crash(db,entry):
            original(db,entry)
            if entry['store']=='Y':raise OSError('模拟中断')
        with patch.object(r,'write_version',crash):
            with self.assertRaises(OSError):self.save(first)
        self.assertEqual(saved,self.all())
        self.assertIsNone(life.receipt(self.repo,first['options']['uid']))
        self.save(first)
        with self.assertRaises(wr.Conflict):self.save(second)
        self.assertEqual(len(self.back()),3)
        self.assertEqual(life.receipt(self.repo,first['options']['uid']),self.save(first))

    def test_future_and_cancel(self):
        current=self.add()
        self.save(self.view(current,on=T))
        self.assertEqual(len(self.active()),1)
        self.assertEqual(self.repo.list(day=T),[])
        self.assertFalse(self.repo.configured(T))
        self.assertFalse(bounds(self.all(),T))
        self.assertTrue(bounds(self.all(),D))
        items=life.library(self.repo,'预约退出')
        self.assertEqual(len(items),1)
        self.assertFalse(self.back())
        frozen={X[0]:{}}
        with closing(wr.read_connection(self.repo.path)) as db:r.attach(db,frozen,T)
        self.assertEqual(frozen[X[0]],{})
        self.save(self.view(items,life.CANCEL))
        self.assertEqual(len(self.repo.list(day=T)),1)
        self.assertFalse(life.library(self.repo,'预约退出'))
        self.save(self.view(self.all(),on=T))
        with patch.object(life,'today',return_value=T):
            self.assertTrue(self.back())
            self.save(self.view(self.back(),life.RESTORE))
        self.assertEqual(self.repo.list(day=T)[0]['start'],T)

    def test_follow_transfer_undo_and_group(self):
        master=self.setup_plan()['action']['gid']
        self.normal(p.EDIT,terms={p.LOW:p.quantity(2),p.HIGH:p.quantity(18)})
        self.save(self.view(self.repo.list(['S'],D),life.FOLLOW,side=p.LOW))
        self.assertEqual(self.repo.list(['S'],D)[0]['managed']['own'],{p.HIGH:p.quantity(18)})
        target=self.setup_plan((Z,),'新组')['action']['gid']
        subset=self.repo.list(['S'],D)
        with self.assertRaises(wr.Conflict):self.view(subset,gid=master)
        source=self.repo.list(['S','Y'],D)
        self.assertEqual(self.view(source,gid=master,target=target)['skipped'],1)
        rec=self.save(self.view(source,gid=master,target=target,own='保留'))
        self.assertEqual(len(p.groups(self.all(),D)[target]['members']),3)
        self.save(self.undo(('life',rec['id'])))
        self.assertEqual(len(p.groups(self.all(),D)[master]['members']),2)
        self.save(self.view(self.repo.list(['S','Y'],D),gid=master,own='舍弃'))
        self.assertEqual(set(p.groups(self.all(),D)),{target})
        self.assertEqual(len(self.back()),2)

    def test_end_season_and_exit(self):
        self.setup_plan()
        self.normal(p.SEASON,label='节庆',start=D,end=T,terms={p.HIGH:p.quantity(36)})
        self.assertEqual(self.view(self.active())['skipped'],1)
        self.save(self.view(self.repo.list(['S'],D),life.END,event='*'))
        self.assertEqual(self.repo.list(['S'],D)[0]['managed']['events'],[])
        self.normal(p.SEASON,label='下一场',start=T,end=T,terms={p.HIGH:p.quantity(24)})
        self.save(self.view(self.repo.list(['S'],D),related=life.DROP))
        self.assertFalse(self.repo.list(['S'],r.after_end(T)))

    def test_plan_batch_rollback(self):
        a=self.setup_plan()['action']['gid']
        b=self.setup_plan((Z,),'乙')['action']['gid']
        transfer=self.normal(p.JOIN,gid=b,keep=True,adopt=True)
        self.save(self.undo(('plan',transfer['id'])))
        self.assertEqual(self.repo.list(['S'],D)[0]['managed']['gid'],a)
        self.assertEqual(len(self.active()),3)
        self.assertFalse(self.undo(('plan',transfer['id']))['count'])

    def test_revised_group_undo(self):
        a=self.setup_plan()['action']['gid']
        changed=self.normal(p.REVISE,(X,Y),gid=a,terms={p.HIGH:p.quantity(18)})
        self.save(self.undo(('plan',changed['id'])))
        self.assertEqual(p.groups(self.all(),D)[a]['version'],1)

    def test_mixed_undo(self):
        x,y=self.add((X,Y))
        proposal=self.repo.preview([dict(id=x['id'],expected=1,minimum=10),dict(id=y['id'],expected=1,enabled=False),
                                    dict(store='Z',sku='01',minimum=1,reason='错')],stores,products)
        written=self.repo.save(proposal,stores,products,'错批次')
        uid=next(t for t in life.library(self.repo,'批次撤销') if t[3]=='错批次')
        proposal=self.repo.preview([dict(id=x['id'],expected=2,maximum=40)],stores,products)
        self.repo.save(proposal,stores,products,'之后')
        undo=self.undo(uid[:2])
        self.assertEqual((undo['count'],undo['skipped']),(2,1))
        with self.assertRaises(wr.Conflict):self.save(undo)
        self.save(undo,partial=True)
        self.assertEqual([r['maximum'] for r in self.active()],[40,12])
        self.assertEqual(self.back()[0]['id'],written[2]['id'])

    def test_drafts(self):
        draft=jobs.Job(jobs.ADD)
        draft.disk=jobs.save_job(self.repo,draft)
        life.clean_drafts(self.repo,'job',{draft.uid:1},'','甲')
        self.assertFalse(jobs.drafts(self.repo))
        with self.assertRaises(wr.Conflict):jobs.save_job(self.repo,draft)
        ref=p.preview({},[X],dict(op=p.NEW,reason='未提交',label='测试',terms=p.preset('售罄再补')),self.f,D,products)
        p.retain(self.repo,ref,'',{},'甲',{},lambda _:None,None)
        rec=p.history(self.repo,'')[0]
        life.clean_drafts(self.repo,'plan',{rec[0]:rec[1]},'','甲')
        with self.assertRaises(wr.Conflict):p.save(self.repo,ref,self.f,'甲')
