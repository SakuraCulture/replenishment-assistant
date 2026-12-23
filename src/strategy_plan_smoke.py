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
            ui.modal(lambda:ui.click(h.migration if key=='V2-03' else h.next),'planProposal',review)
            if not commit:ui.enter(h,'返回')
        ui.modal(lambda:ui.click(m.plans),'planHub',action)
        if commit:
            ui.wait(lambda:m.browsable and m.ready and any(saved[0]['id'] in (r.get('confirmation'),r.get('closed_by')) for r in m.records),
                    '保存后有效页重新就绪 '+key,18)
            ui.check(len(saved[0]['changed'])>0,'有效提交 '+key)
    if mode=='packv2':
        from result_semantics import order_quantity
        from pack_limits import STRICT,FLEX
        def first_flex(v):
            ui.typed(v.name,'PackV2','策略名称')
            ui.typed(v.lo,'1','下限件')
            ui.typed(v.hi,'1','上限件')
        def strict(v):
            ui.typed(v.hi,'1','独立上限')
            v.execution.setCurrentText(STRICT)
        def read(mode,q):
            win.results=calculate()
            values=[order_quantity(win.results[s]['rows'][0]) for s,k in (X,Y)]
            ui.check(active()[X]['upper_mode']==mode and values==[q,1],mode+' 两店执行 '+str(values))
        change(p.NEW,'pick',first_flex,'V2-01')
        read(FLEX,12)
        change(p.EDIT,[X],strict,'V2-02')
        read(STRICT,0)
        change(p.EDIT,[X],lambda v:ui.click(v.adopt),'V2-03')
        read(FLEX,12)
        ui.shot('V2-04-策略回读',win)
        guard.stop()
        return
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
    if mode=='links':
        joint(ui,win,m,settings,repo,day,change,calculate,active)
    elif mode=='legacybox':
        maintenance(ui,win,m,settings,repo,day,change,calculate,active)
    elif mode=='festival':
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
        change(p.EDIT,[X],lambda v:ui.typed(v.hi,'26','暂留未提交'),'05b',commit=False)
        def resume(h):
            def choose(log):
                i=next(i for i,k in enumerate(log.table.rows.identities) if not log.items[k][2])
                log.table.setCurrentIndex(log.table.rows.index(i,0))
                ui.enter(log,'打开记录')
            def verify(v):
                ui.check(v.hi.text()=='26','调整草稿重开保留上限')
                ui.click(v.check)
                ui.check(list(v.take)==[X] and v.take[X]['new']==(3,26),'草稿恢复后复核范围和新值')
                ui.shot('05c-草稿复核',v)
                ui.enter(v,'返回')
            ui.modal(lambda:ui.modal(lambda:ui.enter(h,'草稿与回执'),'归属草稿与回执',choose),'planProposal',verify)
            ui.enter(h,'返回')
        ui.modal(lambda:ui.click(m.plans),'planHub',resume)
        ui.check(active()==current,'重开草稿未提交不改原值')
        from strategy_box import diagnose
        unknown=diagnose([current[X]],day,{},None)
        ui.check(unknown['limits_pending'] and unknown['low'] is None and unknown['high'] is None and
                 'reduction' not in unknown,'缺实际仓不展示批准时的 3 和 14，不推断减量')
        ui.report['missing_route']=unknown
    guard.stop()


def festival(ui,win,m,repo,day,change,calculate,active):
    from datetime import date,timedelta
    from copy import deepcopy
    from PySide6.QtCore import QDate
    def plus(n):return (date.fromisoformat(day)+timedelta(days=n)).isoformat()
    def limits(results,x=X):
        v=results[x[0]]['effective_settings']['product_holding']['items'][x[1]][0]
        return [v['minimum'],v.get('maximum'),v['executing']]
    def cap(v):ui.typed(v.hi,24,'独立上限')
    change(p.EDIT,[X],cap,'06')
    def only_floor(v):
        ui.typed(v.name,'OnlyFloor','临时名称')
        ui.typed(v.lo,'36','只调下限')
    def verify_conflict(v):
        ui.check(v.omit==2 and '大于上限' in v.review['rows'][X]['problem'] and not v.confirm.isEnabled(),'仅替代下限与独立上限冲突未提交')
    change(p.SEASON,[X,Y],only_floor,'06a',verify_conflict,False)
    def seasonal(v):
        ui.typed(v.name,'Spring','临时名称')
        ui.typed(v.lo,'36','临时下限')
        ui.typed(v.hi,'48','临时上限')
        v.end.setDate(QDate.fromString(plus(2),'yyyy-MM-dd'))
    def fix(v):
        ui.check(not v.confirm.isEnabled() and v.omit==1 and X not in v.take and Y in v.take,'未决独立值未自动提交')
        v.view.setCurrentIndex(2)
        ui.check(v.table.current()==X,'按冲突定位')
        ui.typed(v.fix_high,'60','修正独立店临时上限')
        ui.enter(v,'确认替代并重核')
        ui.check(v.omit==0 and len(v.take)==2,'逐店修正，其他店保留原目标')
        ui.shot('07b-例外修正',v)
    change(p.SEASON,[X,Y],seasonal,'07',fix)
    first=calculate()
    retained=deepcopy(first)
    ui.check(limits(first)==[36,60,'Spring'] and limits(first,Y)==[36,48,'Spring'],'两店不同的替代目标')
    def conflict(v):
        ui.check(not v.take and not v.confirm.isEnabled() and '交叉' in v.review['rows'][X]['problem'],'临时日期交叉阻止')
    change(p.SEASON,[X],seasonal,'08',conflict,False)
    def revise(v):
        v.dest.setCurrentIndex(1)
        ui.typed(v.lo,'3','常态下限')
        ui.typed(v.hi,'30','常态上限')
    change(p.REVISE,None,revise,'09')
    last,restored=calculate(plus(2)),calculate(plus(3))
    ui.report['boundary']={'冻结':limits(first),'截止':limits(last),'次日甲':limits(restored),'次日乙':limits(restored,Y)}
    ui.check(limits(last)==[36,60,'Spring'] and limits(restored)==[3,24,'Base'] and
             limits(restored,Y)==[3,30,'Base'],'截止日执行临时，次日恢复 V2 和独立值')
    change(p.END,[X],lambda v:v.event.setCurrentIndex(1),'10')
    now=calculate()
    ui.check(limits(now)==[3,24,'Base'] and limits(now,Y)==[36,48,'Spring'],'仅提前结束勾选门店')
    ui.check(first==retained,'新归属未回写冻结结果')
    ui.shot('11-返回有效策略',win)



def joint(ui,win,m,settings,repo,day,change,calculate,active):
    from copy import deepcopy
    from result_semantics import order_quantity,exclusion_reason
    import store_parameter_import as spi
    import replenishment_plans,scheduled_execution,policy_progress,admission
    from new_product_sources import DYNAMIC
    from app_defaults import WAREHOUSES
    from product_stock_limits import validate,limit_candidates
    from preissue_ui import FinalListDialog
    from final_list_bulk_ui import plan as bulk_plan
    from PySide6.QtWidgets import QTextBrowser

    s,k=X
    def first(result):return next(r for r in result['rows'] if r['E']==k)
    def run(raw=None,task=None,meta=None):
        data=deepcopy(win.loaded)
        data['normalized'][0][0].update(raw or {})
        data['normalized'][0][1].update(meta or {})
        profile=win.profile
        if raw and 'O' in raw:
            from warehouse_catalog import revision
            from priority_list import catalog_profile
            sources=deepcopy(win.catalog_repository.catalogs())
            updated=sources['山东仓']
            updated['items'][k]['出库箱规']=raw['O']
            updated['revision']=revision(updated['items'])
            for row,info in data['normalized']:
                if row['AU']=='山东仓':info['product_revision']=updated['revision']
            profile=catalog_profile(sources)
        return calculate_store(data,s,task or jobs[s],profile)
    def metrics(raw=None,task=None,meta=None):
        r=first(run(raw,task,meta))
        info=r['_product_limit']
        return [order_quantity(r),info['position'],info['upper'],info['legal'],r['_strategy_origin']['group'],exclusion_reason(r)]
    jobs={s:dict(settings)}
    policy_progress.attach(repo.path,jobs,day)
    signature=p.stamp(jobs)
    ui.report['daily']=metrics()
    store=spi.base()
    store['ui'].update(mode=1,primary='山东仓',secondary='河北仓')
    win.work_repository.save_stores({s:store})
    plan=replenishment_plans.Repository(repo.path).save(dict(name='QA112',stores=[dict(code=s,name='义堂店（验收）')],
                              config=store['preset']['config'],parameter_fields=[]))
    schedule=dict(plan_id=plan['id'],new_product_modes={w:DYNAMIC for w in WAREHOUSES},workers=1)
    frozen=scheduled_execution.freeze(repo.path.parent,schedule,day)
    job=frozen['jobs'][s]
    ui.check(job['product_holding']==jobs[s]['product_holding'],'定时与手动冻结版本、店品和日期一致')
    ui.report['scheduled']=metrics(task=job)
    ui.check(ui.report['daily']==ui.report['scheduled'] and ui.report['daily'][0]==12,
             '定时参数与手动同组日常得数一致 '+str(ui.report['scheduled']))
    none=dict(H=0,I=0,J=0,K=0,L=0)
    sell=[metrics(dict(none,K=a,L=b)) for a,b in ((0,0),(1,0),(0,1))]
    ui.report['sell']=sell
    ui.check([x[0] for x in sell]==[12,0,0] and sell[-1][1]==1,'售罄、剩一件、在途一件 '+str(sell))
    ui.report['repack']=metrics(dict(O=24))
    ui.check(ui.report['repack'][2:4]==[24,24],'实际仓 12 改 24，按箱随仓')
    ui.check(metrics(dict(O=1))[2]==1 and p.stamp(jobs)==signature,'切成单件，不改冻结输入')
    scene=dict(day=day,items={k:[dict(id='qa112',title='活动',version=1,start=day,end=day,basis='neutral',pct=0,minimum=80)]})
    policy=dict(kind='increment',chosen='36',used='0',mode='固定新增',warehouse='山东仓',unit='个',sku=k,
                source_row=1,plan='increment',id='x',binding=[],title='随日常',maintain=False,reached=False,pending=False)
    joint_result=run(task=dict(jobs[s],holiday_scenes=scene,daily_policies=[policy]))
    a=first(joint_result)
    ui.report['stacked']=[a['_holiday_scene']['target'],a['_daily_policy']['goal'],order_quantity(a),a['_product_limit']['upper']]
    ui.check(a['_holiday_scene']['target']>12 and a['_daily_policy']['goal']>12 and order_quantity(a)==12,
             '日常、活动、随日常政策及持有目标不叠加突破 '+str(ui.report['stacked']))
    excluded=[]
    refusal=deepcopy(job['admission'])
    refusal['record']['refusals']={k:{'active':True,'reason':'验收'}}
    for raw,meta,task in [({'S':'禁用'},{},None),({},dict(export_status='停采'),None),
                          ({},dict(category='门店耗材'),None),({},{},dict(jobs[s],admission=refusal))]:
        outcome=run(raw,task,meta)
        d=first(outcome)
        other=outcome['rows'][1]
        excluded.append([exclusion_reason(d),order_quantity(d),order_quantity(other)])
    ui.report['excluded']=excluded
    ui.check(all(text and amount==0 and other>0 for text,amount,other in excluded),'禁用、停采、耗材、拒收各自拦截 '+str(excluded))
    display=FinalListDialog(win,(s,))
    try:
        display.show()
        QTest.qWait(110)
        if not display.right_toggle.isChecked():ui.click(display.right_toggle)
        display.table.selectRow(0)
        ui.check('plan_owner' in display.joined.by_key and 'plan_execution' in display.joined.by_key,'组合筛选可查常态和当前执行')
        def inspect(dialog):
            ui.shot('12-本批冻结依据',dialog)
            ui.check('Base' in dialog.findChild(QTextBrowser).toPlainText(),'从审核核对常态与版本')
            ui.enter(dialog,'返回当前审核')
        before=display.table.currentIndex()
        ui.modal(lambda:ui.click(display.strategy_trace),'本批冻结依据 · '+s+' / '+display.model.entries[display.current_product_index().row()][1]['E'],inspect)
        ui.check(before==display.table.currentIndex(),'回到同一商品')
        outcome=bulk_plan(display.model,[0],'add_units',24,'批量增加')
        ui.check(not outcome['keys'],'批量操作不能自动产生例外')
        ui.shot('13-审核返回',display)
    finally:display.reject()
    ui.click(m.stock_bar.buttons['刷新本地显示'])
    ui.wait(lambda:m.ready,'定时预案写入后重新读取本地档案')
    def trigger(v):
        v.mode.setCurrentText('提前补一箱')
        ui.typed(v.lo,'2','剩余')
    change(p.EDIT,[X],trigger,'14')
    ui.check(metrics(task=job)[2]==12,'修订后原定时任务仍是原版')
    policy_progress.attach(repo.path,jobs,day)
    trigger_results=[metrics(dict(none,K=i)) for i in (2,3)]
    ui.report['early']=trigger_results
    ui.check([x[0] for x in trigger_results]==[12,0] and all(x[2]==14 for x in trigger_results),
             '剩2和剩3 '+str(trigger_results))
    def strict(v):
        v.lo.setText('清除')
        ui.typed(v.hi,'12','固定件数')
    change(p.EDIT,[X],strict,'15')
    policy_progress.attach(repo.path,jobs,day)
    ui.check(metrics(dict(O=24))[2:4]==[12,0] and metrics(none)[0]==0,'严格件数保持 12，零需求不主动补')
    raw=deepcopy(first(run()))
    other=deepcopy(raw)
    for wh,r,n in (('山东仓',raw,12),('河北仓',other,6)):
        r.update(AU=wh,O=n,BD=n,_candidate_qty=12,_execution_qty=12)
        r['_meta']['routing']['assigned']=wh
    result=dict(rows=[other,raw],supply_route={'primary':'山东仓','secondary':'河北仓'})
    fr=deepcopy(jobs[s]['product_holding'])
    p.resolve_batch(result,fr)
    limit_candidates(result,fr)
    ui.check(sum(r['_candidate_qty'] for r in result['rows'])==12,'双仓共用严格上限')
    fr=deepcopy(job['product_holding'])
    for r in result['rows']:r['_candidate_qty']=12
    p.resolve_batch(result,fr)
    limit_candidates(result,fr)
    ui.check(all(r['_candidate_qty']==0 and r['_product_limit']['problem'] for r in result['rows']),'不同箱规无法唯一换算不重复放行')


def maintenance(ui,win,m,settings,repo,day,change,calculate,active):
    from openpyxl import load_workbook
    from strategy_plan_sheet import HEADER
    from PySide6.QtWidgets import QLineEdit
    def choose_file(d,path):
        d.setDirectory(str(path.parent))
        d.findChild(QLineEdit,'fileNameEdit').setText(path.name)
        ui.check(d.selectedFiles() and __import__('pathlib').Path(d.selectedFiles()[0])==path,'隔离表格路径核对')
    def adjust(h):
        ui.enter(h,'勾选筛选结果')
        file=ui.root/'本机店品独立调整.xlsx'
        def choose(d):
            choose_file(d,file)
            d.accept()
        ui.modal(lambda:ui.click(h.download),'导出独立调整表',choose)
        ui.check(file.is_file(),'导出本机清单')
        book=load_workbook(file)
        tab=book.active
        ui.check(tuple(cell.value for cell in tab[1])==HEADER and tab['B2'].value=='000001','编码保留文本')
        tab['H2']=2
        tab['I2']='箱'
        tab['J2']='sample'
        tab['E3']='stale'
        tab['H3']=3
        path=ui.root/'部分应用.xlsx'
        book.save(path)
        book.close()
        def pick(d):
            choose_file(d,path)
            d.accept()
        def review(v):
            ui.typed(v.who,'QA','经办人')
            ui.typed(v.why,'adjust','原因')
            ui.click(v.check)
            ui.check(v.review and len(v.take)==1 and v.omit==5 and not v.confirm.isEnabled(),'一组有效、一组版本错误、四组空白都要明确范围')
            ui.shot('16-原表行与部分确认',v)
            ui.click(v.partial)
            ui.click(v.confirm)
            ui.check(v.receipt['changed'][0][:2]==list(X),'仅写入原表第2行')
        ui.modal(lambda:ui.modal(lambda:ui.click(h.read),'回填调整表',pick),'planProposal',review)
    ui.modal(lambda:ui.click(m.plans),'planHub',adjust)
    ui.wait(lambda:m.ready,'回填后刷新')
    before=repo.list()
    ui.check(active()[X]['maximum']==24 and active()[X]['source']['line']==2,'原件与修正行已绑定')
    def repeat(h):
        def pick(d):
            choose_file(d,ui.root/'部分应用.xlsx')
            d.accept()
        def review(v):
            ui.typed(v.who,'QA','经办人')
            ui.typed(v.why,'repeat','原因')
            ui.click(v.check)
            ui.check(v.review and not v.take and '版本' in v.review['rows'][X]['problem'] and not v.confirm.isEnabled(),
                     '重复回填旧表不能覆盖新版本')
            ui.shot('17-重复版本保护',v)
            ui.enter(v,'返回')
        ui.modal(lambda:ui.modal(lambda:ui.click(h.read),'回填调整表',pick),'planProposal',review)
        ui.enter(h,'返回')
    ui.modal(lambda:ui.click(m.plans),'planHub',repeat)
    ui.check(before==repo.list(),'重复导入零写入')
    change(p.REMOVE,[X,Y],lambda v:None,'18')
    import product_strategies_io as excel
    from openpyxl import Workbook
    legacy_file=ui.root/'旧表件数.xlsx'
    old_book=Workbook()
    old_book.active.title=excel.SHEET
    old_book.active.append(['门店编码','商品编码','最高持有量'])
    old_book.active.append([X[0],X[1],1])
    old_book.save(legacy_file)
    old_book.close()
    req,issues,_=excel.scan(legacy_file)
    ui.check(not issues and len(req)==1 and str(req[0]['maximum'])=='1','原件数表保留上限一件')
    items=m.manager.data.validation([X[1]])
    legacy=[dict(store=s,sku=k,name='旧'+str(i),reason='历史策略',minimum=None,maximum=t,start=day)
            for i,((s,k),t) in enumerate(((X,1),(X,6),(Y,0)))]
    proposal=repo.preview(legacy,m.stores,items,day)
    ui.check(not proposal['notices'],'旧表重叠与停补原口径')
    repo.save(proposal,m.stores,items,'QA')
    win.results=calculate()
    ui.click(m.stock_bar.buttons['刷新本地显示'])
    ui.wait(lambda:m.ready,'读取历史规则')
    evidence=repo.list()
    def risk(v):
        ui.check('原规则重叠' in v.results[X]['flags'] and v.results[X]['high']==1 and
                 '主动停补' in v.results[Y]['flags'],'原重叠取最小，停补不放开')
        ui.enter(v,'勾选当前筛选')
        def handoff(h):
            ui.check(set(h.selected())=={X},'风险治理只带正上限不足一箱')
            def take(d):
                ui.typed(d.who,'QA','经办人')
                ui.typed(d.why,'explicit','接管原因')
                ui.click(d.adopt)
                ui.click(d.check)
                ui.check('重叠' in d.review['rows'][X]['problem'] and not d.confirm.isEnabled(),'须核对旧重叠')
                ui.click(d.back)
                ui.click(d.legacy)
                ui.click(d.check)
                ui.check(repo.list()==evidence and d.take[X]['new']==(None,12),'确认前旧上限 1 未变化，预览为一箱 12')
                ui.shot('19-旧策略一箱预览',d)
                ui.click(d.confirm)
            ui.modal(lambda:ui.click(h.next),'planProposal',take)
        ui.modal(lambda:ui.click(v.upgrade),'planHub',handoff)
    ui.modal(lambda:ui.click(m.box_review),'boxReview',risk)
    ui.wait(lambda:m.ready,'接管后刷新')
    ui.check(active()[X]['maximum']==12 and active()[Y]['maximum']==0 and
             not active()[Y].get('managed'),'旧上限明确接管，0 未迁移')
    ui.shot('20-旧策略核对完成',win)
