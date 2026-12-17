"""Daily acceptance with an independent detached strategy calculation. No live adapters."""
from contextlib import contextmanager
from time import perf_counter
from types import SimpleNamespace
from unittest.mock import patch
from threading import get_ident
from hashlib import sha256

from app_defaults import WAREHOUSES
from daily_continuity_smoke import require
from engine import config
from priority_list import catalog_profile
from product_catalog import Catalog
from product_strategies import Repository
from scheduled_snapshots import Reference,Results,Rows
from strategy_impact_smoke import load,write
from strategy_job import Job,ADD
from strategy_trial_queue import Trial
from work_admission import shared


def launch(walk):
    root=walk.root.parents[1]/'freeze03'
    fixed=load(root/'manifest.json')
    plan=load(root/'plan.json')
    require(fixed['plan_sha']==sha256((root/'plan.json').read_bytes()).hexdigest(),'原样本不可用')
    # These store codes are disjoint from the QA87 daily branch. No committed rules needed.
    shops=list(plan['shops'])[1:33]
    require(len(shops)==32 and not set(shops)&{o['store'] for o in walk.orders.values()},'两批必须独立')
    day=plan['day']
    cats={wh:load(root/f'catalog{i}.json') for i,wh in enumerate(WAREHOUSES)}
    catalog=Catalog(cats,{},day,None)
    profile=catalog_profile(cats)
    def source(s,kind):
        name=kind+':'+s
        return Reference(root/s/'scheduled.sqlite3',plan['run'],name,fixed['stores'][s]['digests'][name])
    daily=Results({s:source(s,'result') for s in shops},{s:load(root/s/'header.json') for s in shops})
    names={s:plan['shops'][s]['name'] for s in shops}
    data=dict(normalized=Rows(('normalized',),{s:(source(s,'input'),plan['rows']) for s in shops}),
              config=config(),stores=names,hashes={},
              import_audit=dict(files=[dict(verified_stores={s:{'days':[day]} for s in shops})]))
    job=Job(ADD,day,operator='隔离测算',reason='并发核对',name='独立精算')
    job.seed([((s,k),None) for s in shops for k in plan['shops'][s]['codes']],{})
    job.edit(dict.fromkeys(job.active,dict(minimum=18,maximum=24)))
    args=(job,tuple(sorted(job.active)),Repository(walk.path),{s:dict(name=n) for s,n in names.items()},
          catalog,daily,data,profile,(),{})
    task=Trial(args,None)
    task.launch()
    walk.wait(lambda:task.finished.is_set() or task.stats.get('counts',{}).get('running',0)>=2,
              '并发样本已经取得试算许可',400)
    require(not task.finished.is_set(),task.error or task.stats)
    return task,fixed


def exercise(walk,stack):
    from contextlib import closing
    import sqlite3
    import jst_orders
    parallel=walk.scenario=='strategy-parallel'
    journal=walk.result['work_admission']=[]
    spans=walk.result['operations']={}
    original=shared.priority
    @contextmanager
    def observed():
        with original():
            v=dict(stage=walk.stage,thread=get_ident(),start=perf_counter(),reserved=shared.reserved())
            journal.append(v)
            try:
                yield
            finally:
                v.update(stop=perf_counter(),after=shared.reserved())
    stack.enter_context(patch.object(shared,'priority',observed))
    stack.enter_context(patch('catalog_session_ui.manager',lambda *_: SimpleNamespace(session=walk.jst)))
    task=None
    try:
        if parallel:
            task,fixed=launch(walk)
            spans.update(trial_id=task.uid,trial_start=task.started,initial=task.stats)
        spans['start']=perf_counter()
        walk.sign()
        spans['signed']=perf_counter()
        walk.feedback(walk.n)
        spans['allocated']=perf_counter()
        button=walk.bridge.next_scope
        walk.wait(lambda:button.isEnabled() and button.isVisible() and '核对并下单' in button.text(),
                  '待聚水潭授权，未再操作',180)
        spans['ready']=perf_counter()
        with closing(sqlite3.connect(walk.path.resolve().as_uri()+'?mode=ro',uri=True)) as db:
            columns={t:db.execute('SELECT COUNT(*) FROM '+t).fetchone()[0] for t in
                    ('normal_orders','normal_revisions','warehouse_execution_heads','jst_generations','jst_reservations')}
            ids=[r[0] for r in db.execute('SELECT gid FROM jst_generations')]
        lines=[]
        for gid in ids:
            rec=jst_orders.get(walk.path,gid)
            brief=rec['summary']
            lines.append(dict(gid=gid,qty=str(brief['quantity']),number=rec.get('number'),summary=brief))
        write(walk.root/'allocation-check.json',dict(counts=columns,lines=lines))
        walk.mark('实配仓单数与本轮范围相同且没有上传动作',
                  len(ids)==walk.n and columns['normal_revisions']==walk.sample['stores'] and not walk.jst.orders,
                  actual=columns,uploads=len(walk.jst.orders))
        require(sum(int(r['qty']) for r in lines)==sum(x['allocated'] for x in walk.orders.values()),lines)
        if task:
            spans['after_allocation']=task.stats
            walk.wait(task.finished.is_set,'策略试算安全完成',600)
            require(task.answer and not task.error,task.error)
            answer=task.answer
            proof=answer['audit']
            spans['trial_end']=perf_counter()
            spans['timeline']=task.timeline
            spans['done']=len(answer['complete'])
            write(walk.root/'concurrent-per-shop.json',proof)
            require(not answer['model_errors'] and len(answer['complete'])==32,answer['model_errors'])
            for s,entry in proof.items():
                require(len(entry['calls'])==2,s)
                for j,key in enumerate(('base','new')):
                    for wh in WAREHOUSES:
                        require(entry['ledger'][j][wh]['signature']==fixed['stores'][s]['warehouses'][key][wh]['signature'],s)
            walk.mark('正式作业与精算存在重叠，试算32店原拟逐仓相符且提交后资源已释放',
                      bool(any(r['reserved'] for r in journal)) and not shared.reserved(),
                      periods=len(journal),peak=max(r['reserved'] for r in journal))
        walk.shot(walk.win,'流程停在下单前')
    finally:
        if task and not task.finished.is_set():
            task.pause.set()
            walk.wait(task.finished.is_set,'隔离验收等待已派门店收尾',180)
        spans['admissions']=list(shared.history)
        spans['writes']=list(shared.writes)
