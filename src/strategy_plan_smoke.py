"""Isolated operator path from the real management tab, without a platform connection."""
from contextlib import closing
from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication,QMessageBox
from PySide6.QtTest import QTest
from work_repository import read_connection
from product_strategies import attach
from batch_service import calculate_store
import strategy_plan as p

X,Y=('QA01','000001'),('QA02','000001')


def plans(ui,win,m,settings,repo,day,mode):
    alerts=ui.report['alerts']=[]
    guard=QTimer()
    def on_alert():
        w=QApplication.activeModalWidget()
        if isinstance(w,QMessageBox):
            alerts.append(w.text())
            w.reject()
    guard.timeout.connect(on_alert)
    guard.start(100)
    ui.report['actions']=[]
    def calculate(date=day):
        jobs={s:settings.copy() for s in win.results}
        with closing(read_connection(repo.path)) as db:
            attach(db,jobs,date)
        return {s:calculate_store(win.loaded,s,jobs[s],win.profile) for s in jobs}
    def active():
        return {(x['store'],x['sku']):x for x in repo.list(None,day)}
    def change(op,select,fill,key,verify=None,commit=True):
        saved=[]
        def action(h):
            if select=='pick':
                def stores(x):
                    ui.click(x.picker.all_matches)
                    ui.enter(x,'确认选择')
                def goods(x):
                    ui.wait(lambda:not x.browser.query_pending and len(x.browser.keys)==2,'读取两个商品')
                    ui.enter(x,'勾选筛选')
                    ui.click(x.choose)
                ui.modal(lambda:ui.modal(lambda:ui.enter(h,'选门店与商品'),'选择门店',stores),'sharedProductPicker',goods)
                ui.check(len(h.marked)==6,'3 店 2 款完整范围')
            else:
                if select:
                    for pair in select:ui.tick(h.table,h.visible.index(pair))
                else:ui.enter(h,'勾选筛选结果')
            if key=='02':
                ui.enter(h,'同款其他店')
                ui.check(len(h.visible)==3,'按商品反查三店')
                ui.enter(h,'本店其他商品')
                ui.check(len(h.visible)==2,'按店反查两款')
                ui.enter(h,'重置范围')
                ui.typed(h.find,'QA01','保留筛选外勾选')
                ui.check(len(h.marked)==2 and len(h.selected())==1,'筛选外已勾项不带入')
                ui.shot('02a-查找店品',h)
            def review(v):
                v.op.setCurrentText(op)
                ui.typed(v.who,'QA112','经办人')
                ui.typed(v.why,'qa'+key,'原因')
                fill(v)
                ui.click(v.check)
                ui.check(bool(v.review) and not alerts,'成功预览 '+key+str(alerts))
                ui.report['actions'].append(dict(op=op,key=key,counts=v.summary.text(),rows=[
                    tuple(str(x) for x in v.values(pair)) for pair in v.keys]))
                ui.shot(key+'-'+op,v)
                if verify:verify(v)
                if commit:
                    ui.check(v.confirm.isEnabled(),'允许确认 '+key+str([r['problem'] for r in v.review['rows'].values()]))
                    ui.click(v.confirm)
                    ui.check(bool(getattr(v,'receipt',None)) and not alerts,'回执 '+key+str(alerts))
                    saved.append(v.receipt)
                else:v.reject()
            ui.modal(lambda:ui.click(h.next),'planProposal',review)
            if not commit:ui.enter(h,'返回')
        ui.modal(lambda:ui.click(m.plans),'planHub',action)
        if commit:
            ui.wait(lambda:m.browsable and m.ready and any(r.get('confirmation')==saved[0]['id'] for r in m.records),
                    '保存后有效页重新就绪 '+key,18)
            ui.check(len(saved[0]['changed'])>0,'有效提交 '+key)
    def first(v):
        ui.typed(v.name,'Base','常态名称')
        v.mode.setCurrentText('售罄再补')
    change(p.NEW,'pick',first,'01')
    ui.check(len(active())==6 and active()[X]['maximum']==12 and active()[Y]['maximum']==1,'同款按仓出库 12 和 1')
    ui.shot('01a-保存回读',win)
    win.results=calculate()
    row=win.results[X[0]]['rows'][0]
    ui.check(row.get('_strategy_origin',{}).get('group')=='Base' and
             row['_product_limit']['candidate']==12,'正式日常按箱裁剪并可追溯 '+str(row.get('_strategy_origin')))
    if mode=='festival':
        festival(ui,win,m,repo,day,change,calculate,active)
    else:
        change(p.EDIT,[X,Y],lambda v:ui.typed(v.hi,'36','独立上限'),'02')
        ui.check(active()[X]['maximum']==36 and active()[Y]['maximum']==1,'独立上限只改本店')
        def revise(v):
            v.dest.setCurrentIndex(1)
            ui.typed(v.lo,'2','常态下限')
            ui.typed(v.hi,'24','常态上限')
        change(p.REVISE,None,revise,'03')
        ui.check(active()[X]['minimum']==2 and active()[X]['maximum']==36 and active()[Y]['maximum']==24,'一侧跟随一侧独立')
        change(p.FOLLOW,[X],lambda v:ui.click(v.follow[1]),'04')
        ui.check(active()[X]['maximum']==24 and not active()[X]['managed']['own'],'恢复跟随 V2')
        def transfer(v):
            ui.typed(v.name,'New','新常态')
            v.mode.setCurrentText('提前补一箱')
            ui.typed(v.lo,'2','剩余触发量')
            ui.click(v.adopt)
        change(p.NEW,[X],transfer,'05')
        current=active()
        ui.check(len(current)==6 and current[X]['minimum']==3 and current[X]['maximum']==14 and current[Y]['name']=='Base','转移后仅一项常态，其他店保留')
        ui.check(len(repo.list())>6 and len(p.history(repo,''))==5,'历史记录及回执可查')
    guard.stop()
