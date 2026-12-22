"""Offline, opt-in regression through the normal strategy workbench and confirmation windows."""
from collections import Counter
from pathlib import Path
from time import monotonic as clock
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from strategy_cycle_smoke import Driver
from product_strategy_ui import TAB
from strategy_job import ADD,ADJUST,UPSERT,LAYER
from strategy_adjustment import MODIFY,CREATE,SKIP,CHECK
import json

def exercise(app,win,root,mode,report,modal,check,wait,shot):
    ui=Driver(root,report,modal,check,wait,shot)
    try:
        win.showMaximized()
        QTest.qWait(100)
        ui.click(win.navigation.buttons['parameters'],'补货策略中心')
        scene=win.configuration_scenes['parameters'].tabs
        t=clock()
        ui.click(scene.controls[TAB],'商品经营策略')
        m=scene.views[TAB]
        ui.wait(lambda:m.browsable and m.toolbar.isEnabled(),'策略可办理',90)
        report['first']=round(clock()-t,3)
        report['size']=len(m.lookup)
        ui.shot('策略可操作',win)
        ui.wait(lambda:m.ready and m.manager.data,'库存就绪',200)
        report['stock']=round(clock()-t,3)
        if mode=='stock':
            return coverage(ui,m,scene,win,report)
        if mode in ('done','recall'):
            def read(w):
                ui.wait(lambda:'已核对版本' in w.summary.original,'原回执及版本可查')
                report['recovered']=w.summary.original
                ui.shot('原回执',w)
                ui.click(w.back)
            ui.modal(lambda:ui.click(m.last_adjustment),'adjustmentHistory',read)
            if mode=='recall':return
        if mode=='done':
            ui.shot('重开管理',win)
            check('(0)' in m.reopen.text(),'没有多余草稿')
            return
        if mode.startswith('manual'):
            return manual(ui,m,report,mode)
        def resume(w):
            ui.shot('未完成作业',w)
            check('9374dd19' in w.scope.text(),'已定位原作业')
            ui.click(w.resume)
        def edit(d):
            try:adjust(ui,d,report,mode)
            except BaseException:
                ui.shot('现场',d)
                raise
        ui.modal(lambda:ui.modal(lambda:ui.click(m.reopen),'strategyResume',resume),'strategyConfiguration',edit)
        ui.wait(lambda:m.ready,'返回管理页',90)
        report['receipt']=m.receipt
        ui.shot('返回管理',win)
    finally:ui.finish()

def adjust(ui,d,report,mode):
    ui.typed(d.who,'qa109','经办人')
    if d.j.day!=__import__('work_repository').today():ui.click(d.recalc)
    r=ui.ready(d,'分类完成',75)
    report['summary']=json.loads(json.dumps(r['summary'],default=str))
    report.update(groups=r.get('operation_counts'),warnings=Counter(r['issues'].values()).most_common(8),
                  lines=len(r['keys']),shops=len(d.j.stores),products=len(d.j.skus),status=d.note.original)
    ui.shot('分类',d)
    def check_groups(want):
        got=tuple(report['groups'].get(k,0) for k in (MODIFY,CREATE,SKIP,CHECK))
        ui.check(got==want,str((got,want,report['warnings'])))
    if mode=='A':check_groups((180,0,13500,0))
    if mode.startswith('B') and mode not in ('Brest','Blast','Bview'):check_groups((180,10,13488,2))
    if mode=='Brest':check_groups((0,10,0,2))
    if mode=='Blast':check_groups((0,6,0,2))
    if mode in ('Bview','view'):
        ui.click(d.quit_btn)
        return
    if mode=='Brest':
        ui.click(d.class_buttons[CREATE]);ui.wait(lambda:len(d.filtered)==10,'筛选新增')
        ui.click(d.cancel_marks)
        for i in range(4):ui.tick(d.table,i)
        ui.shot('仅勾选四组',d)
    if mode=='Blast':
        ui.click(d.class_buttons[CHECK]);ui.wait(lambda:len(d.filtered)==2,'待核')
        ui.typed(d.lo,'0','修正负数')
        ui.click(d.apply)
        ui.wait(lambda:d.review and d.review['operation_counts'].get(CREATE)==8,'修正后8条待新增')
        ui.shot('修正后',d)
    if mode not in ('A','Bonly','Ball','Brest','Blast'):
        return extra(ui,d,report,mode)
    save(ui,d,report,mode,mode in ('Ball','Brest','Blast'),mode=='Brest')

def save(ui,d,report,mode,add=False,marked=False,cancel=False,intercept=None,blocked=False):
    def preview(w):
        ui.shot('最终确认',w)
        report['confirmRows']=w.tabs.widget(0).rows.rowCount()
        if mode=='Ball':ui.check(report['confirmRows']==190,'合计190行')
        if intercept:intercept(w)
        if cancel:w.reject()
        else:
            ui.click(w.save)
            if mode=='Bdouble' and not intercept:
                ui.event('快速再次点确认')
                QTest.mouseClick(w.save,Qt.MouseButton.LeftButton)
    def consent(w):
        ui.check(not w.include.isChecked(),'新增默认关闭')
        ui.shot('默认未选新增',w)
        if add:
            from PySide6.QtCore import QPoint
            ui.event('明确同意新增及期限')
            QTest.mouseClick(w.include,Qt.MouseButton.LeftButton,Qt.KeyboardModifier.NoModifier,QPoint(8,w.include.height()//2))
            ui.check(w.include.isChecked(),'明确选择新增')
            ui.shot('确认期限',w)
        ui.click(w.next)
    def open_dialog():
        ui.click(d.save_marked if marked else d.save)
    ask=(d.review['operation_counts'].get(CREATE) and (not marked or add))
    ui.modal((lambda:ui.modal(open_dialog,'strategyAddConsent',consent)) if ask else open_dialog,'productStrategyPreview',preview)
    if not cancel and not blocked:ui.check(d.closed,'提交后原窗口已返回 '+d.note.original)


def coverage(ui,m,scene,win,report):
    import gzip,csv
    from strategy_attainment import metrics
    m1=metrics(m.stock['rows'])
    report['metrics']=json.loads(json.dumps(m1,default=str))
    ui.shot('全量核对',win)
    ui.check(len(m.lookup)==161640 and m1['known']==2238 and m1['pending']==159402,str(m1))
    columns='store sku low high available transit position gap over state issue proof'.split()
    with gzip.open(ui.root/'stock.csv.gz','wt',encoding='utf-8-sig',newline='') as f:
        writer=csv.writer(f)
        writer.writerow(columns)
        for v in m.stock['rows']:writer.writerow([v.get(k) for k in columns])
    ui.click(scene.controls['门店策略'],'切换门店策略')
    QTest.qWait(250)
    t=clock()
    ui.click(scene.controls[TAB],'回到商品经营策略')
    ui.wait(lambda:m.browsable and m.toolbar.isEnabled(),'回到策略')
    report['return']=round(clock()-t,3)
    ui.wait(lambda:m.ready,'二次库存核对',160)
    report['returnStock']=round(clock()-t,3)
    ui.check(metrics(m.stock['rows'])==m1,'重复查看结果一致')
    ui.shot('重复进入',win)


def combo(ui,box,index,caption):
    ui.click(box,'打开 '+caption)
    view=box.view()
    ui.check(view.isVisible(),caption)
    QTest.keyClick(view,Qt.Key.Key_Home)
    for n in range(index):QTest.keyClick(view,Qt.Key.Key_Down)
    QTest.keyClick(view,Qt.Key.Key_Return)
    ui.check(box.currentIndex()==index,caption)

def manual(ui,m,report,mode):
    from strategy_job import CREATE_ONLY,EDIT_ONLY,TEMP,CLEAR,STOP,RESUME
    key=m.table.rows.key_at(0)
    first=m.lookup[key][0]
    report['before']=[first['id'],first['revision'],first['minimum'],first['maximum']]
    def perform(intent,num,op,kind=ADD,keep=False,selected=None):
        k=key if selected is None else selected
        if k not in m.ticked:ui.tick(m.table,m.table.rows.identities.index(k))
        def work(d):
            if kind==ADD:
                ui.check(d.intent.currentText()==UPSERT and d.j.intent==UPSERT,'默认新增或更新')
                if intent!=UPSERT:combo(ui,d.intent,d.intent.findText(intent),intent)
            ui.typed(d.who,'qa109','经办人')
            if kind in (ADD,TEMP):
                ui.typed(d.reason,'offline scope','原因')
                if kind==TEMP:
                    from datetime import date,timedelta
                    ui.typed(d.start,d.j.day,'临时开始')
                    ui.typed(d.end,(date.fromisoformat(d.j.day)+timedelta(days=2)).isoformat(),'临时截止')
                ui.typed(d.lo,num,'下限')
                if not d.simple:ui.click(d.apply)
            elif kind==CLEAR:ui.click(d.lower)
            r=ui.ready(d,op)
            ui.shot('办理-'+op,d)
            report.setdefault('manual',[]).append([intent,op,r.get('operation_counts'),list(r['issues'].values())])
            if kind==ADD:ui.check(r.get('operation_counts',{}).get(op)==1,str(report['manual'][-1]))
            if keep:
                ui.check(not d.save.isEnabled(),'不写入 '+op)
                ui.click(d.quit_btn)
            else:
                ui.check(d.save.isEnabled(),d.note.original)
                ui.modal(lambda:ui.click(d.save),'productStrategyPreview',lambda w:(ui.shot('核对-'+op,w),ui.click(w.save)))
                ui.check(d.closed,d.note.original)
        ui.modal(lambda:ui.click(m.action_btn[kind]),'strategyConfiguration',work)
        ui.wait(lambda:m.ready,'返回 '+op,75)
    if mode=='manualAdjacent':
        perform('原记录','','停用',STOP)
        ui.click(m.tabs[1]);ui.wait(lambda:m.showing==1 and m.ready,'全部记录')
        combo(ui,m.group,m.group.findText('已停用'),'已停用')
        ui.wait(lambda:len(m.lookup)==1,'仅停用项')
        perform('原记录','','恢复',RESUME,selected=next(iter(m.lookup)))
        ui.click(m.tabs[0]);ui.wait(lambda:m.ready and m.showing==0,'返回有效策略')
        if key not in m.lookup:combo(ui,m.group,0,'全部')
        ui.wait(lambda:key in m.lookup,'恢复后有效')
        ui.check(m.lookup[key][0]['revision']==3,'原版本恢复')
        perform('临时','6','临时调整',TEMP)
        ui.check(len(m.lookup[key])==2,'保留原规则并增加临时记录')
        return
    if mode=='manualClear':
        perform('原记录','','清除限制',CLEAR)
        return
    perform(UPSERT,'3','更新')
    ui.check(m.lookup[key][0]['id']==first['id'] and m.lookup[key][0]['revision']==2,'唯一匹配只升一版')
    perform(UPSERT,'3','无变化',keep=True)
    perform(CREATE_ONLY,'8','跳过',keep=True)
    perform(LAYER,'4','叠加')
    ui.check(len(m.lookup[key])==2 and m.data[key]['new']==(4,None),'明确叠加，下限取大')
    perform(UPSERT,'7','待核',keep=True)
    ui.check(len(m.lookup[key])==2,'多条未覆盖')
    ui.shot('独立两条',m.host)


def extra(ui,d,report,mode):
    groups=report['groups']
    counts=tuple(groups.get(k,0) for k in (MODIFY,CREATE,SKIP,CHECK))
    expected={'Czero':(0,3,0,0),'Cskip':(0,0,5,0),'Csides':(6,0,1,0),'Cname':(1,0,0,0),
          'Cdate':(1,0,0,0),'Cmatch':(2,0,0,5),'Cend':(1,0,0,1),'Cstale':(1,0,0,3),
          'Cbad':(1,1,0,8),'Cday':(1,1,0,0)}
    if mode in expected:
        ui.check(counts==expected[mode],str((mode,counts,report['warnings'])))
        if mode=='Czero':
            save(ui,d,report,mode,True,cancel=True)
            ui.check(not d.closed,'取消返回原作业')
            ui.shot('取消确认后',d)
        if mode=='Cbad':
            ui.click(d.class_buttons[CHECK])
            ui.wait(lambda:len(d.filtered)==8,'只看待核')
            ui.shot('异常明细',d)
            ui.click(d.class_buttons[MODIFY])
            ui.click(d.measure)
            ui.wait(lambda:not d.trial_active,'精算结束或缺资料待核',100)
            ui.shot('资料不足',d)
        if mode=='Cday':
            ui.click(d.cancel_marks);ui.tick(d.table,0)
            ui.click(d.undo_btn)
            ui.wait(lambda:len(d.changes())==1,'撤销一条后仍保留其他输入')
            ui.shot('局部撤销',d);ui.click(d.quit_btn)
            return
        save(ui,d,report,mode,mode in ('Czero','Cbad'))
    elif mode=='Bfilter':
        ui.click(d.cancel_marks)
        ui.tick(d.table,0);ui.click(d.pages.forward);ui.tick(d.table,1)
        ui.click(d.pages.back)
        ui.check(len(d.marked)==2,'保留跨页勾选')
        ui.shot('跨页选择',d)
        ui.click(d.cancel_marks)
        ui.check(not d.save_marked.isEnabled() and not d.marked,'无选择时仅勾选不可用')
        ui.click(d.class_buttons[MODIFY]);ui.click(d.check_results)
        ui.check(len(d.marked)==180,'选择180')
        ui.click(d.class_buttons[CREATE])
        ui.shot('隐藏勾选',d)
        ui.check(not d.save_marked.isVisible() and len(d.marked)==180,'不可保存筛选外勾选')
        ui.tab(d,1);ui.tab(d,0)
        ui.click(d.class_buttons[MODIFY])
        ui.check(len(d.marked)==180 and len(d.filtered)==180,'往返后选择不变')
        save(ui,d,report,mode,marked=True)
    elif mode in ('Bpre','Bpost'):
        import strategy_job,strategy_configure,time
        from unittest.mock import patch
        module,field=(strategy_job,'persist') if mode=='Bpre' else (strategy_configure,'commit')
        original=getattr(module,field)
        def hold(*args,**kwargs):
            if mode=='Bpre' and (not args[0].in_transaction or
                    args[0].execute('SELECT count(*) FROM product_holding_versions').fetchone()[0]<370):
                return original(*args,**kwargs)
            if mode=='Bpost':original(*args,**kwargs)
            (ui.root/'boundary.json').write_text(json.dumps(dict(point=mode,
                    versions=args[0].execute('SELECT count(*) FROM product_holding_versions').fetchone()[0] if mode=='Bpre' else None,
                    token=args[1]['token'] if mode=='Bpost' else None)),encoding='utf8')
            time.sleep(35)
            raise RuntimeError('隔离故障点未收到外部控制')
        with patch.object(module,field,hold):
            save(ui,d,report,mode,True)
    elif mode=='Cother':
        def interfere(w):
            (ui.root/'preview.flag').write_text('ready')
            ui.wait(lambda:(ui.root/'changed.flag').exists(),'模拟同店另一策略更新',10)
        save(ui,d,report,mode,True,intercept=interfere,blocked=True)
        ui.check(not d.closed,'变更后未提交')
        ui.shot('并发拦截',d)
        ui.ready(d,'重新核对')
        save(ui,d,report,mode,True)
    elif mode in ('Cdouble','Bdouble'):
        def second(preview):
            m=d.owner
            def visit(another):
                ui.typed(another.who,'qa109','另一窗口经办人')
                ui.ready(another,'第二窗口')
                save(ui,another,report,mode,True)
            ui.modal(lambda:ui.modal(lambda:m.reopen.click(),'strategyResume',lambda r:ui.click(r.resume)),
                     'strategyConfiguration',visit)
        save(ui,d,report,mode,True,intercept=second,blocked=True)
        ui.check(not d.closed,'第二窗口抢先写入后原确认被拦截')
        ui.shot('双窗口复核',d)
        d.done(0)
    else:raise ValueError('未知场景')
