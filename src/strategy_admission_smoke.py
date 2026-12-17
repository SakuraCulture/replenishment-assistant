"""Normal UI with controlled machine/SQLite failures. Never edits a non-test database."""
from contextlib import ExitStack
from threading import Event
from time import perf_counter as clock
from unittest.mock import patch

from PySide6.QtTest import QTest

import batch_service
import product_strategies as rules
import strategy_trial_worker
from app_defaults import WAREHOUSES
from priority_list import catalog_profile
from product_strategies_smoke import stores
from product_strategy_ui import TAB
from strategy_cycle_smoke import prepare_inputs, catalog_sample, Driver
from strategy_impact_smoke import reopen, measure, apply_all, write
from strategy_trial_store import record, folder
from strategy_job import ADD, Job, save_job, drafts
from work_admission import shared, MIB, GIB
from workbench_writer import transaction


def prepare(win,repo,day,ui,n,*,restored=False):
    goods=[dict(wh=WAREHOUSES[i%2],unit='个',price='2',sale='3',step=6,box=12,
                sales=[[0,0,1,1,0]]*6) for i in range(4)]
    catalogs={w:catalog_sample(w,day,goods) for w in WAREHOUSES}
    if n==7:
        from warehouse_catalog import revision
        for cat in catalogs.values():
            for i,v in enumerate(cat['items'].values(),2):
                v['_row']=i
            cat['revision']=revision(cat['items'])
    if not restored:
        stores(win,n)
        for wh,c in catalogs.items():
            win.catalog_repository.save(c)
            win.current_warehouse_adopted(c)
    names={f'QA{i:02}':f'门店 {i:02}（验收）' for i in range(1,n+1)}
    loaded,settings=prepare_inputs(goods,names,catalogs,day)
    profile=catalog_profile(catalogs)
    settings['budget']=36
    win.profile=profile
    win.loaded=loaded
    win.input_dirty=False
    win.results={s:batch_service.calculate_store(loaded,s,settings,profile) for s in names}
    assert not repo.list()
    j=Job(ADD,day,operator='QA',reason='隔离验证',name='按店精算')
    j.seed([((s,k),None) for s in names for k in ('000001','000002')],{})
    if not restored:
        save_job(repo,j)
    win.showMaximized()
    ui.click(win.navigation.buttons['parameters'],'补货策略中心')
    ui.click(win.configuration_scenes['parameters'].tabs.controls[TAB],'商品经营策略')
    m=win.configuration_scenes['parameters'].tabs.views[TAB]
    ui.wait(lambda:m.ready and m.manager.data and len(m.manager.data.products)==4 and len(m.stores)==n,
            '准备店铺、商品及独立草稿',65)
    return m


def isolate(win,ui,d):
    shops=list(win.results)
    broken=shops[:6]
    step=shops[6:8]
    crash=shops[8:10]
    good=shops[10:]
    missing={s:win.results.pop(s) for s in broken}
    saved={s:win.results[s]['rows'][0]['BD'] for s in step}
    for s in step:
        win.results[s]['rows'][0]['BD']=None
    original=strategy_trial_worker.calculate_store
    def fail(part,s,*args):
        if s in crash:
            raise ValueError(s+' 合成的独立模型故障')
        return original(part,s,*args)
    ui.report['injected']=dict(missing=broken,step=step,crash=crash)
    apply_all(ui,d,12,24)
    with patch.object(strategy_trial_worker,'calculate_store',fail):
        r=measure(ui,d,'failure')
    ui.check(set(r['complete'])==set(good) and set(r['model_errors'])==set(broken+step+crash),
             '120 店中完成 110 店，余下 6 缺资料，2 步长待核，2 计算失败，互斥无漏')
    ui.shot('隔离-01-完成110店',d)
    after=measure(ui,d,'retry')
    assert set(after['complete'])==set(good+crash)
    assert all(after['audit'][s]['mode']=='reused' for s in good)
    win.results.update(missing)
    for s in step:
        win.results[s]['rows'][0]['BD']=saved[s]
    ui.click(d.recalc)
    ui.ready(d,'补资料重新核对')
    ready=measure(ui,d,'repair')
    ui.check(len(ready['complete'])==120 and all(ready['audit'][s]['mode']=='reused' for s in good+crash),
             '完成店保留，补齐资料后只办理余下门店')
    ui.shot('隔离-02-全部完成',d)
    d.table.scrollTo(d.table.rows.index(0,7))
    prior=d.j.rev
    ui.direct(d.table,0,7,11)
    ui.wait(lambda:d.j.rev==prior+1,'上限修改完成',5)
    bad=ui.ready(d,'单店配置冲突')
    assert len(bad['blocked'])==1 and len(bad['complete'])==119,(bad['blocked'],len(bad['complete']),d.fin.original)
    assert not d.save.isEnabled()
    bad=measure(ui,d,'conflict')
    ui.check(len(bad['complete'])==119 and set(bad['model_errors'])==bad['blocked'],
             '单店规则冲突，其他 119 店复用，禁止整批带错提交')


def pressure(win,ui,d):
    samples=dict(physical_available_bytes=12*GIB,commit_total_bytes=12*GIB,commit_limit_bytes=25*GIB)
    original=strategy_trial_worker.calculate_store
    ui.report['pressure']=[]
    def step(name,start,change,reason):
        ui.typed(d.lo,str(start),'下限')
        ui.click(d.apply)
        ui.ready(d,name+' 先核对')
        ui.all_written(d)
        running=Event()
        proceed=Event()
        calls=[]
        def keep(part,s,*args):
            calls.append(s)
            if len(calls)==1:
                running.set()
                if not proceed.wait(20):
                    raise ValueError('受控等待超时')
            return original(part,s,*args)
        with patch.object(strategy_trial_worker,'calculate_store',keep):
            ui.click(d.measure,name+' · 先派发一店')
            ui.wait(running.is_set,'第一家已受理')
            trial=d.trial
            with ExitStack() as hold:
                try:
                    change(hold)
                finally:
                    proceed.set()
                ui.wait(lambda:reason in trial.stats.get('wait','') and trial.stats['done']==1,
                        name+' · 压力中已算结果可交付，其余店待资源',16)
                ui.wait(lambda:reason in d.fin.original,'可见等待原因')
                ui.shot('调度-'+name,d)
                before=trial.stats
                assert len(set(calls))==1
                if name=='小事务慢提交':
                    # Three quick writes, each held for less than 150 ms.
                    for i in range(3):
                        with transaction(win.work_repository.path) as db:
                            db.execute('UPDATE qa_trial_control SET v=v+1')
            ui.wait(lambda:not d.trial_active,name+' · 原任务恢复',25)
            result=d.review
            n=2 if start==7 else 1
            ui.check(len(result['complete'])==3 and all(calls.count(s)==n for s in result['complete'])
                    and trial.generation==record(folder(d.owner.repo),d.j.uid)['generation']
                    and not shared.reserved(),name+' 压力解除仅原任务继续，无漏店或重复派发')
            ui.report['pressure'].append(dict(name=name,checkpoint=before,id=trial.generation,
                  calls=calls,timeline=d.trial_history,writes=list(shared.writes)))
            write(ui.root/'pressure.json',ui.report['pressure'])
    with patch.object(shared,'provider',lambda:dict(samples)):
        step('物理不足',7,lambda stack:stack.enter_context(patch.dict(samples,physical_available_bytes=GIB)),'物理内存')
        step('提交不足',8,lambda stack:stack.enter_context(patch.dict(samples,commit_total_bytes=25*GIB)),'提交余量')
        step('待写量高',9,lambda stack:stack.enter_context(shared.payload(179*MIB)),'待写资料')
        def slow(_):
            import time
            for i in range(3):
                with transaction(win.work_repository.path) as db:
                    db.execute('CREATE TABLE IF NOT EXISTS qa_trial_control(v INTEGER)')
                    db.execute('INSERT INTO qa_trial_control VALUES(1)')
                    time.sleep(.41)
            assert max(r[1] for r in list(shared.writes)[-3:])<2
            assert min(r[-1] for r in list(shared.writes)[-3:])>=.35
        step('小事务慢提交',10,slow,'提交压力')
        step('正式作业优先',11,lambda stack:stack.enter_context(shared.priority()),'正式作业')


def start(win,repo,day,root,modal,check,wait,shot,report,mode):
    ui=Driver(root,report,modal,check,wait,shot)
    many=mode=='impactisolate'
    m=prepare(win,repo,day,ui,120 if many else 3)
    def visit(d):
        (isolate if many else pressure)(win,ui,d)
        ui.all_written(d)
        ui.click(d.quit_btn)
    try:
        reopen(ui,m,visit)
        ui.check(not repo.list() and len(drafts(repo))==1,'只有隔离草稿，未保存正式规则')
    finally:
        ui.finish()
