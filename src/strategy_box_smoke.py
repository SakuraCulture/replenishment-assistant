"""Isolated Windows regressions entered from the existing strategy QA launcher."""
from PySide6.QtTest import QTest
from PySide6.QtCore import Qt
from strategy_cycle_smoke import (Driver, WAREHOUSES, stores, prepare_inputs, catalog_sample, TAB,
                                  calculate_store, ADD, read_connection, load_job)
from product_strategies import attach
from strategy_job import pair_of
from contextlib import closing


def seed(win,day,ui):
    from priority_list import catalog_profile
    stores(win,3)
    names={f'QA{i:02}':f'门店{i}' for i in range(1,4)}
    SD,HB='山东仓','河北仓'
    goods=[dict(wh=SD,unit='个',price='2',sale='3',step=12,box=24,
                sales=[[4,28,120,0,0]]*3) for _ in range(2)]
    catalogs={wh:catalog_sample(wh,day,[dict(g,wh=wh,step=n) for g,n in zip(goods,steps)])
              for wh,steps in [(SD,[12,6]),(HB,[1,6])]}
    for data in catalogs.values():
        win.catalog_repository.save(data)
        win.current_warehouse_adopted(data)
    loaded,settings=prepare_inputs(goods,names,catalogs,day)
    for r,meta in loaded['normalized']:
        wh=SD if r['B']=='QA01' else HB
        r.update(AU=wh,O=catalogs[wh]['items'][r['E']]['出库箱规'])
        meta.update(product_revision=catalogs[wh]['revision'],routing={'assigned':wh})
    win.profile=catalog_profile(catalogs)
    win.loaded=loaded
    win.input_dirty=False
    win.results={s:calculate_store(loaded,s,settings,win.profile) for s in names}
    ui.click(win.navigation.buttons['parameters'],'补货策略中心')
    page=win.configuration_scenes['parameters']
    ui.click(page.tabs.controls[TAB],'商品经营策略')
    m=page.tabs.views[TAB]
    ui.wait(lambda:m.ready and m.manager.data and len(m.manager.data.products)==2 and len(m.stores)==3,'隔离门店和双仓档已加载')
    return m,settings


def start(win,repo,day,root,modal,check,wait,shot,report,mode):
    win.showMaximized()
    QTest.qWait(120)
    ui=Driver(root,report,modal,check,wait,shot)
    m,settings=seed(win,day,ui)
    if mode=='routes':
        routes(ui,win,m,day)
        ui.finish()
        return
    if mode!='box':
        from strategy_plan_smoke import plans
        plans(ui,win,m,settings,repo,day,mode)
        ui.finish()
        return
    pairs={('QA01','000001'),('QA01','000002'),('QA02','000002')}
    def select(x):
        table=x.picker.table
        for i in range(table.rowCount()):
            if table.item(i,0).data(Qt.ItemDataRole.UserRole) in ('QA01','QA02'):
                table.setCurrentCell(i,0)
                QTest.keyClick(table,Qt.Key.Key_Space)
        ui.enter(x,'确认选择')
    def products(x):
        b=x.browser
        ui.wait(lambda:not b.query_pending and len(b.keys)==2,'商品目录已就绪')
        def pick(q):
            q.fields['outbound_mode'].setCurrentText('箱规品（整数大于1）')
            ui.shot('01-选择实际出库条件',q)
            ui.enter(q,'应用筛选')
        modal(lambda:ui.click(b.filters.extra),'商品目录 · 详细筛选',pick)
        ui.wait(lambda:b.spec.outbound_mode=='箱规品' and not b.query_pending,'独立出库条件')
        ui.enter(x,'勾选筛选')
        ui.typed(b.filters.search,'000001','切换检索')
        ui.wait(lambda:not b.query_pending and len(b.in_scope)==1,'筛选外一款')
        check(len(b.checked)==2 and len(b.choice_specs)==2,'切换条件未丢失先前勾选依据')
        ui.click(x.choose)
    def begin(d):
        ui.typed(d.who,'QA110','填写经办人')
        ui.typed(d.reason,'limit','经营原因')
        ui.modal(lambda:ui.click(d.store_btn),'选择门店',select)
        ui.wait(lambda:not d.resolving and len(d.j.stores)==2,'两店已接入',4)
        ui.modal(lambda:ui.click(d.product_btn),'sharedProductPicker',products)
        ui.wait(lambda:not d.resolving and len(d.j.active)==3,'两店两款精确选中三组',6)
        check({pair_of(d.j.row(n)) for n in d.j.active}==pairs,'甲C甲D乙D，不含乙C')
        ui.modal(lambda:ui.click(d.product_btn),'sharedProductPicker',lambda dialog:ui.enter(dialog,'取消'))
        ui.modal(lambda:ui.click(d.range_detail),'本次未进入配置的店品 · 重新选品后重新核对',
                 lambda v:(ui.shot('02-未进入范围',v),ui.enter(v,'返回')))
        ui.typed(d.hi,'1','严格上限1件')
        ui.click(d.apply)
        ui.ready(d,'保存前核对',36)
        ui.all_written(d)
        ui.shot('03-只改三组',d)
        ui.click(d.quit_btn)
    ui.modal(lambda:ui.click(m.action_btn[ADD]),'strategyConfiguration',begin)
    check(not repo.list(),'返回仅存草稿')
    def resume(d):
        ui.wait(lambda:bool(d.j.active) and d.save.isEnabled(),'草稿重新核实',20)
        check({pair_of(d.j.row(n)) for n in d.j.active}==pairs and len(d.j.specs)==2,'重开保留范围和条件')
        def confirm(x):
            ui.shot('04-保存核对',x)
            ui.click(x.save)
        ui.modal(lambda:ui.click(d.save),'productStrategyPreview',confirm)
        check(d.closed,'提交后自动返回')
    ui.modal(lambda:ui.modal(lambda:ui.click(m.reopen),'strategyResume',lambda v:ui.click(v.resume)),'strategyConfiguration',resume)
    ui.wait(lambda:m.ready and len(m.records)==3,'回读三组')
    saved=repo.list()
    report['saved']=saved
    check({pair_of(r) for r in saved}==pairs and len(saved)==3 and all(r['maximum']==1 for r in saved),'正式保存三组，范围外未落库')
    jobs={s:settings.copy() for s in win.results}
    with closing(read_connection(repo.path)) as db:
        attach(db,jobs,day)
    win.results={s:calculate_store(win.loaded,s,jobs[s],win.profile) for s in jobs}
    def inspect(v):
        ui.shot('05-实际候选对照',v)
        check(len(v.results)==3 and all('正上限不足一箱' in r['flags'] for r in v.results.values()),'三组正上限风险')
        r=v.results['QA01','000001']
        report['risk']={k:str(v) for k,v in r.items()}
        check(r['state']=='未超上限' and r['after']==0 and r['before']>0 and r['reduction']==r['before'],'库存达标与真实减量分别判断')
        ui.enter(v,'返回')
    ui.modal(lambda:ui.click(m.box_review),'boxReview',inspect)
    ui.finish()


def routes(ui,win,m,day):
    from product_strategies_smoke import example
    from product_catalog_picker import Picker
    from product_catalog import Query, outbound_kind, Catalog
    from warehouse_catalog import revision
    from strategy_analysis import check_scope
    from strategy_job import Job
    from strategy_box import diagnose
    from decimal import Decimal
    from dataclasses import replace
    pubs={w:example(w,day,225) for w in WAREHOUSES}
    for wh,book in pubs.items():
        for i,raw in enumerate([None,1,0,-2,.5,1.5,2,12],1):
            k=f'{i:06}'
            book['items'][k]['出库箱规']=raw
            book['items'][k]['标准装箱数量']=24
        book['revision']=revision(book['items'])
    cat=Catalog(pubs,{},day,{})
    kinds=[outbound_kind(cat.products[f'{i:06}'].sites[WAREHOUSES[0]]) for i in range(1,9)]
    ui.check(kinds==['空白按1','单件','非法出库量','非法出库量','小数步长','小数步长','箱规品','箱规品'],'空白、非法、单件、小数与整数箱规分列')
    ui.report['kinds']=kinds
    def dialog(x):
        b=x.browser
        ui.wait(lambda:not b.query_pending and len(b.keys)==225,'225款就绪')
        def advanced(v):
            v.fields['outbound_mode'].setCurrentText('箱规品（整数大于1）')
            ui.enter(v,'应用筛选')
        ui.modal(lambda:ui.click(b.filters.extra),'商品目录 · 详细筛选',advanced)
        ui.wait(lambda:len(b.keys)==219 and not b.query_pending,'不混入空白、非法或小数')
        ui.enter(x,'勾选本页')
        ui.click(b.pager.next)
        ui.click(b.pager.next)
        ui.enter(x,'勾选本页')
        ui.check(len(b.checked)==119 and len(b.choice_specs)==119,'第1与第3页保留119款，不含第2页')
        ui.shot('06-跳页选择',x)
        ui.click(x.choose)
    from types import SimpleNamespace
    from PySide6.QtCore import QObject, Signal
    class Offline(QObject):
        loaded=Signal(object)
        load_error=Signal(str)
        progress=Signal(str)
        refresh_progress=Signal(str,str,str)
        data=cat
        refresh_status={}
        def actions(self):return ()
        def schedule(self,*a,**k):pass
    host=SimpleNamespace(public_products=Offline(),work_repository=m.host.work_repository)
    cat.source_errors={}
    cat.focus_error=cat.mapping_error=''
    cat.enrichment_pending=False
    picker=Picker(m,host,actual_prices=True)
    ui.modal(picker.exec,'sharedProductPicker',dialog)
    ui.check(len(picker.result_specs)==119,'确认无范围扩大')
    j=Job(ADD,day)
    j.specs={'000001':Query(outbound=(2,None))}
    j.routes={('QA01','000001'):'山东仓'}
    j.scope_revisions={'山东仓':'old'}
    current=dict(requests=[dict(store='QA01',sku='000001',line=1)],notices=[])
    check_scope(j,current,win.results,m.manager.data,None)
    ui.check(len(current['notices'])==1,'选品后版本变化禁止沿用')
    policy=dict(id='case',revision=1,enabled=True,start=day,end=None,minimum=None,maximum=1)
    fact=dict(step=Decimal(12),position=Decimal(0),before=Decimal(72),after=Decimal(0),versions=(('case',1),))
    r=diagnose([policy],day,fact,None)
    ui.check(r['reduction']==72 and r['state']=='未超上限' and r['legal']==0,'A20 72件候选受限，未超上限')
    ui.check('reduction' not in diagnose([dict(policy,revision=2)],day,fact,None),'版本不符不冒用真实减量')
    ui.check(diagnose([policy],day,dict(fact,position=None),None)['state']=='资料待核','缺在途不计为达成')
    ui.report['A20']={k:str(v) for k,v in r.items()}
