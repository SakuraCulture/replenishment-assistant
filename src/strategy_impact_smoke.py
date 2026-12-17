"""Offline strategy UI probes. The normal workbench is driven only under the synthetic guard."""
from decimal import Decimal as D
from hashlib import sha256
import json
from pathlib import Path
from time import perf_counter as clock

from PySide6.QtCore import Qt
from PySide6.QtTest import QTest

from app_defaults import WAREHOUSES
from engine import config
from priority_list import catalog_profile
from product_strategies_smoke import stores
from product_strategy_ui import TAB
from scheduled_snapshots import Reference,Results,Rows
from strategy_cycle_smoke import Driver,plain,trace
from strategy_job import ADD,Job,save_job,drafts
from strategy_trial_store import folder
from work_memory import snapshot


def load(file):
    return json.loads(file.read_text('utf8'))


def write(path,v):
    path.write_text(json.dumps(v,ensure_ascii=False,indent=1,default=str),'utf8')


def material(win,repo,day,ui,n, *,already=False):
    """Pin one original run and its independent, read-only store ledgers."""
    root=ui.root.parents[1]/'freeze03'
    batch=load(root/'manifest.json')
    plan=load(root/'plan.json')
    assert batch['plan_sha']==sha256((root/'plan.json').read_bytes()).hexdigest()
    ui.check(plan['day']==day,'样本与工作台业务日一致')
    ui.report['sample']=dict(sha=batch['plan_sha'],day=day,original=batch['source'],shops=n)
    labels=list(plan['shops'])[:n]
    if not already:
        stores(win,n)
    win.showMaximized()
    catalogs={}
    for i,w in enumerate(WAREHOUSES):
        data=load(root/f'catalog{i}.json')
        assert data['warehouse']==w and data['revision']==plan['meta'][w]['revision']
        catalogs[w]=data
        if not already:
            win.catalog_repository.save(data)
            win.current_warehouse_adopted(data)
    names={s:plan['shops'][s]['name'] for s in labels}
    def ref(s,kind):
        key=kind+':'+s
        return Reference(root/s/'scheduled.sqlite3',plan['run'],key,batch['stores'][s]['digests'][key])
    win.loaded=dict(normalized=Rows(('normalized',),{s:(ref(s,'input'),plan['rows']) for s in labels}),
                    stores=names,config=config(),hashes={},
                    import_audit={'files':[{'verified_stores':{s:{'days':[day]} for s in names}}]})
    win.profile=catalog_profile(catalogs)
    observed=ui.report['daily_reads']=[]
    class ObservedResults(Results):
        def __getitem__(self,key):
            if len(observed)<4:
                import traceback
                observed.append([key,traceback.format_stack(limit=6)])
            return super().__getitem__(key)
    win.results=ObservedResults({s:ref(s,'result') for s in labels},{s:load(root/s/'header.json') for s in labels})
    win.input_dirty=False
    if not already:
        assert not repo.list() and not drafts(repo)
        from product_strategy_ui import roster
        from product_strategies import grouped
        current=roster(repo.path)
        evidence={'000001':dict(name='样品 001（件）',unit='件',issue='',unit_evidence={
            w:c['revision'] for w,c in catalogs.items()})}
        original=repo.preview([dict(store='QA01',sku='000001',minimum=6,reason='原有陈列',name='原下限')],current,evidence,day)
        repo.save(original,current,evidence,'隔离原样本')
        j=Job(ADD,day,operator='隔离核对',reason='经营备货',name='实机测算')
        j.seed([((s,k),None) for s in labels for k in plan['shops'][s]['codes']],grouped(repo.list()))
        j.excluded=n*600-len(j.active)
        save_job(repo,j)
    ui.click(win.navigation.buttons['parameters'],'补货策略中心')
    page=win.configuration_scenes['parameters']
    ui.click(page.tabs.controls[TAB],'商品经营策略')
    m=page.tabs.views[TAB]
    ui.wait(lambda:m.ready and m.manager.data and len(m.manager.data.products)==20000 and len(m.stores)==max(3,n) and set(names)<=m.stores.keys(),
            '门店和双仓档案就绪',90)
    return m,batch['stores']


def reopen(ui,m,check):
    def choose(p):
        ui.report['open_start']=clock()
        ui.click(p.resume)
    ui.modal(lambda:ui.modal(lambda:ui.click(m.reopen),'strategyResume',choose),'strategyConfiguration',check)


def apply_all(ui,d,goal=18,upper=24,tag='first'):
    ui.typed(d.lo,str(goal),'批设下限')
    ui.typed(d.hi,str(upper),'批设上限')
    t=clock()
    ui.click(d.apply)
    assert d.changes()==d.j.active
    elapsed=ui.report.setdefault('bulk',{})
    v=elapsed[tag]=dict(groups=len(d.changes()),applied=clock()-t)
    ui.wait(lambda:d.validated or d.fin.original.startswith('计算失败'),'全范围规则已核对',60)
    v['rules']=clock()-t
    assert d.validated and not d.issues,d.note.original
    trace(ui.root,'规则返还 '+str(v))
    r=ui.ready(d,'库存保障 '+tag,600)
    v.update(quick=clock()-t,summary=plain(r['summary']),coverage=plain(r['coverage']))
    trace(ui.root,'库存返还 '+str(v['quick']))
    ui.all_written(d)
    v['draft_confirmed']=clock()-t
    return r


def measure(ui,d,title):
    start=clock()
    ui.click(d.measure,'精确测算采购影响 · '+title)
    feedback=clock()-start
    ui.wait(lambda:not d.trial_active,title+' 整店计算返回',1700)
    elapsed=clock()-start
    r=d.review
    ui.report.setdefault('measure',{})[title]=dict(seconds=elapsed,feedback=feedback,
                complete=len(r['complete']),issues=r['model_errors'],timeline=plain(d.trial_history),
                summary=plain(r['summary']),resources=snapshot())
    trace(ui.root,title+' '+str(elapsed)+' '+str(len(r['complete']))+' '+str(d.note.original))
    write(ui.root/(title+'-per-shop.json'),r.get('audit',{}))
    write(ui.root/'checkpoint.json',ui.report)
    assert r['phase']=='exact',d.note.original
    return r


def check_ledger(ui,r,expect,n):
    import csv
    out=[]
    for s in r['pairs']:
        a=r['audit'][s]
        for w in WAREHOUSES:
            for i,part in enumerate(('base','new')):
                target=expect[s]['warehouses'][part][w]
                row=a['ledger'][i][w]
                ok=all(target[k]==row[k] for k in ('rows','qty','signature','unknown'))
                ok=ok and D(target['amount'])==D(row['amount']) and D(target['purchase'])==D(a['prices'][w][i])
                out.append([s,w,part,row['rows'],row['qty'],row['amount'],a['prices'][w][i],
                            target['signature'],row['signature'],'一致' if ok else '差异'])
    with (ui.root/(ui.report['mode']+'-ledger.csv')).open('w',encoding='utf-8-sig',newline='') as stream:
        lines=csv.writer(stream)
        lines.writerow(('门店','实际仓','方案','原始行','建议量','签前货值','采购成本','旧版逐行摘要','本版逐行摘要','核对'))
        lines.writerows(out)
    ui.check(len(out)==4*n and all(x[-1]=='一致' for x in out),'逐仓核对全部源行、身份、单位、路由、步长、数量、两类金额及状态')


def start(win,repo,day,root,modal,check,wait,shot,report,mode):
    ui=Driver(root,report,modal,check,wait,shot)
    n=2 if 'pilot' in mode else 120
    continued='reopen' in mode or 'resume' in mode
    m,expected=material(win,repo,day,ui,n,already=continued or 'seeded' in mode)
    initial=repo.list()
    assert len(initial)==1 and initial[0]['minimum']==6
    if mode=='impactseed':
        ui.shot('impactseed-工作台')
        ui.finish()
        return
    def visit(d):
        report['open']=clock()-report['open_start']
        report['job']=d.j.uid
        total=sum(expected[s]['chosen'] for s in d.j.stores)
        assert len(d.j.active)==total and (n<120 or total==70000)
        if 'resume' in mode:
            from strategy_increment_smoke import resume_partial
            r=resume_partial(ui,d,mode)
        elif continued:
            r=ui.ready(d,'验证复用',320)
            report['revalidated']=clock()-report['open_start']
            report['reading']=bool(r.get('view_only'))
            if 'rewarm' in mode:
                r=measure(ui,d,'rewarm')
            assert len(r['complete'])==n,(len(r['complete']),d.note.original,list(r['coverage'].values())[:2])
            assert all(not a['calls'] for a in r['audit'].values())
        else:
            if mode in ('impactscale','impactseededscale','impactprofile'):
                cold=apply_all(ui,d,17,24,'cold')
                assert not cold.get('audit') and cold['summary']['count']==total
            r=apply_all(ui,d)
            if 'pause' in mode or 'abort' in mode:
                from strategy_increment_smoke import pause_full
                assert len(r['complete'])==35
                return pause_full(ui,d,root,abort='abort' in mode)
            ui.check(r['summary']['count']==total and not r.get('audit'),'库存测算全范围返回且未启动精算')
            ui.shot(mode+'-01-库存测算',d)
            assert not r['summary']['stock_unknown'],list(r['coverage'].values())[:1]
            qa=r['details']['QA01','000001']
            report['witness']=plain(qa)
            fields=('old_gap','gap','old_cover','cover','cover_value','gap_cost')
            ui.check(tuple(qa[k] for k in fields)==(1,13,6,18,60,39),'A 店原始缺口 1→13，保障 6→18，售价增 60，原始缺口采购成本 39')
            r=measure(ui,d,'full')
        assert len(r['complete'])==n,(list(r['model_errors'].items())[:3],d.note.original)
        check_ledger(ui,r,expected,n)
        qa=r['details']['QA01','000001']
        report['exact_witness']=plain(qa)
        ui.check((qa['original'],qa['proposed'],qa['net'])==(12,18,18),'同款整店自动量 12→18，建议采购净额增加 18')
        assert r['summary']['purchase_after']-r['summary']['purchase_before']==r['summary']['net']
        assert r['summary']['net']==r['summary']['direct_net']+r['summary']['linked_net']
        ui.shot(mode+'-02-整店建议采购',d)
        if 'increment' in mode:
            from strategy_increment_smoke import increments
            increments(ui,d,r,'short' in mode)
        ui.all_written(d)
        ui.click(d.quit_btn)
    try:
        reopen(ui,m,visit)
        report['formal_check']=dict(rules=len(repo.list()),drafts=len(drafts(repo)),overrides=list(win.results.overrides),cached=win.results.cached_key)
        ui.check(repo.list()==initial and len(drafts(repo))==1 and not win.results.overrides and not win.results.cached_key,
                 '试算未写正式策略与日常结果，仅保留一份草稿')
    finally:
        ui.finish()
