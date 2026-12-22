"""Isolated click-path and transactional controls for the lifecycle workbench."""
from contextlib import closing
from datetime import date,timedelta
from decimal import Decimal
from hashlib import sha256
from time import perf_counter
from copy import deepcopy
import csv
import json

from PySide6.QtCore import Qt,QTimer
from PySide6.QtWidgets import QApplication,QMessageBox,QLineEdit
from PySide6.QtTest import QTest
from openpyxl import load_workbook,Workbook
from work_repository import read_connection
import product_strategies as rules
import strategy_lifecycle as life
import strategy_job as jobs
import strategy_plan as plan

X,Y,Z=('QA01','000001'),('QA02','000001'),('QA03','000001')
U,V,W=('QA01','000002'),('QA02','000002'),('QA03','000002')
NONE=Qt.KeyboardModifier.NoModifier


def verify(ui,win,m,settings,repo,day,mode,root):
    alerts=ui.report['alerts']=[]
    results=ui.report['operations']=[]
    tomorrow=rules.after_end(day)
    previous=(date.fromisoformat(day)-timedelta(days=1)).isoformat()
    samples=m.manager.data.validation(['000001','000002'])
    approval=ui.report['sample_units']={k:p['unit'] for k,p in samples.items()}
    shops=dict(m.stores)
    facts={pair:dict(step=Decimal(12 if pair==X else 1),wh='山东仓' if pair==X else '河北仓',
                     price=Decimal(3),position=Decimal(0),unit=approval[pair[1]],version='fixture')
           for pair in (X,Y,Z,U,V,W)}
    guard=QTimer()
    def popup():
        dialog=QApplication.activeModalWidget()
        if isinstance(dialog,QMessageBox):
            alerts.append(dialog.text())
            dialog.reject()
    guard.timeout.connect(popup)
    guard.start(65)
    check=ui.check
    def add(pairs,**kw):
        args=dict(name='基础',reason='本地留样',maximum=12,minimum=3)
        args.update(kw)
        proposal=repo.preview([dict(args,store=s,sku=k) for s,k in pairs],shops,samples)
        assert not proposal['notices'],proposal['notices']
        return repo.save(proposal,shops,samples,'QA')
    def group(pairs,op=plan.NEW,draft_only=False,**kw):
        if op==plan.NEW:kw.setdefault('terms',plan.preset('售罄再补'))
        opts=dict(op=op,reason='独立校验',**kw)
        proposal=plan.preview(rules.grouped(repo.list()),pairs,opts,facts,day,samples)
        assert len(plan.pending(proposal))==len(pairs),proposal['rows']
        if draft_only:
            plan.retain(repo,proposal,'',{},'QA',{},lambda _:None,None)
            return proposal
        return plan.save(repo,proposal,facts,'QA')
    def active(date=day):return {life.pair(r):r for r in repo.list(day=date)}
    def back():return life.library(repo,'回收站')
    def ready(refresh=True):
        if refresh:m.reload()
        ui.wait(lambda:m.browsable and m.ready,'工作台策略和库存就绪',90)
    def choose(pairs):
        ui.enter(m,'取消勾选')
        for pair in pairs:ui.tick(m.table,m.table.rows.identities.index(pair))
    def field(ctrl,index):
        assert ctrl.isVisible(),ctrl.currentText()
        ctrl.setCurrentIndex(index)
        ui.event(ctrl.currentText(),'选择')
        assert ctrl.currentIndex()==index and index>=0
    def act(d,key,*,pre=None,post=None,save=True,quick=False,export=None,counts=None,repeat=False):
        if not d.who.text():ui.typed(d.who,'QA113','经办人')
        if pre:pre(d)
        if not quick:
            ui.click(d.check)
            check(d.result is not None and not alerts,key+' 界面预览完成 '+str(alerts))
            r=d.result
            actual=(r['count'],r['skipped'])
            if counts:check(counts==actual,key+f' 预览可办理/跳过 {actual} '+str([v['issue'] for v in r['rows'][:2]]))
            if post:post(d)
            if export:write(d.download,export)
            for c in (d.release,d.partial,d.expanded):
                if c.isVisible():
                    check(not d.submit.isEnabled(),'必要确认前禁止提交 '+key)
                    ui.click(c)
        ui.shot(key,d)
        if not save:
            ui.enter(d,'取消')
            return
        if repeat:
            QTimer.singleShot(1,lambda:QTest.mouseClick(d.submit,Qt.MouseButton.LeftButton))
        ui.click(d.submit)
        check(d.receipt and not alerts,key+' 确认回执 '+str(alerts))
        rec=d.receipt
        results.append({k:rec[k] for k in ('id','at','count','summary','skipped','action')})
        check(rec==life.receipt(repo,rec['id']),key+' 同一回执回读一致')
    def remove(key,via=False,**kw):
        def inside(h):
            ui.modal(lambda:ui.click(h.delete_btn if via else m.remove_btn),'lifeReview',lambda d:act(d,key,**kw))
            if via and not kw.get('save',True):ui.enter(h,'返回')
        if via:
            ui.modal(lambda:ui.click(m.plans),'planHub',inside)
        else:inside(None)
        if kw.get('save',True):ready(False)
    def write(btn,filename):
        target=root/(filename+'.xlsx')
        def file(d):
            d.setDirectory(str(root))
            field=d.findChild(QLineEdit,'fileNameEdit')
            field.setText(str(target))
            assert field.text()==str(target)
            ui.event('选择文件 '+target.name,'文件框')
            d.accept()
        ui.modal(lambda:ui.click(btn),'导出核对明细',file)
        wb=load_workbook(target,read_only=True)
        try:
            rows=list(wb.active.values)
            check(len(rows)>=2,'导出回读 '+filename+' '+str(len(rows)-1)+' 行')
            ui.report[filename]=len(rows)-1
        finally:wb.close()
    def library(index,key,*,find='',mark=True,export=None,**kw):
        def inside(a):
            field(a.page,index)
            if find:
                ui.typed(a.search,find,'按原标识检索')
                ui.wait(lambda:not a.wait.isActive(),'等候筛选')
            if mark:ui.click(a.mark)
            if export:write(next(v for v in a.findChildren(type(a.open)) if v.text()=='导出筛选结果'),export)
            ui.shot(key+'-记录',a)
            if index==3:
                def view(q):
                    ui.shot(key+'-办理范围',q)
                    ui.enter(q,'返回')
                detail=life.receipt(repo,a.records[a.table.current()][1])
                ui.modal(lambda:ui.click(a.open),'已办理 · '+detail['action'],view)
                ui.enter(a,'返回')
                return
            ui.modal(lambda:ui.click(a.open),'lifeReview',lambda d:act(d,key,**kw))
            if not kw.get('save',True):ui.enter(a,'返回')
        ui.modal(lambda:ui.click(m.recycle),'lifeLibrary',inside)
        if index!=3 and kw.get('save',True):ready(False)
    def scope(d,name):
        field(d.scope,2)
        field(d.whole,d.whole.findData(name))
    def tick_all():
        ui.enter(m,'勾选筛选结果')
    if mode=='life':
        seed=add([X,Y])
        add([Z],minimum=0,maximum=0)
        add([U],name='保留',minimum=1,maximum=18)
        ref=add([U],name='加严',minimum=3,maximum=10)[0]
        add([V],enabled=False)
        add([W],start=previous,end=previous)
        ready()
        before=repo.list()
        ui.shot('01-正常工作台',win)
        choose([X])
        remove('02-取消',save=False,counts=(1,0))
        check(before==repo.list(),'取消无业务写入')
        remove('03-单项轻确认',quick=True,repeat=True)
        check(len(back())==1 and X not in m.effective and X not in m.data and len(m.effective)==3,'移除达成与当前范围，重复点击仅一次')
        library(0,'04-回收站恢复',find=seed[0]['id'],export='回收站',counts=(1,0))
        check(len(back())==0 and len(m.effective)==4 and active()[X]['revision']==3,'恢复创建新修订')
        choose([U])
        ui.typed(m.search,ref['id'],'仅筛选同店品其中一条')
        ui.wait(lambda:len(m.lookup)==1,'按原策略身份筛选')
        remove('05-同店品筛选保护',counts=(1,0),save=False,
               post=lambda d:check(d.result['rows'][0]['ids']==ref['id'],'只带入检索匹配的身份'))
        ui.typed(m.search,'','清除原身份条件')
        ui.wait(lambda:len(m.lookup)==4,'回到四组')
        remove('05-只删一条',pre=lambda d:field(d.single,d.single.findData(ref['id'])),counts=(1,0),
               post=lambda d:check(d.result['rows'][0]['after']=='1 / 18','正确保留另一条约束'),export='策略影响预览')
        check(len(repo.list(['QA01'],day,sku='000002'))==1,'未删除其他条')
        choose([Z])
        remove('06-解除停补',post=lambda d:check(d.release.isVisible(),'解除停补专门确认'))
        ui.click(m.tabs[1])
        ready(False)
        for key in (V,W):
            r=next(r for r in m.records if life.pair(r)==key)
            ui.tick(m.table,m.table.rows.identities.index((r['id'],r['revision'])))
        remove('07-停用与已过期',counts=(2,0))
        check({life.pair(r) for r in back()}=={U,V,W,Z},'停用、已到期与曾停补可查')
        library(3,'08-操作回执',find=results[-1]['id'],mark=False)
        ui.click(m.tabs[0])
        ready(False)
        choose([Y])
        remove('09-删除旧规则')
        add([Y],maximum=44)
        ready()
        library(0,'10-冲突默认保留',find=seed[1]['id'],counts=(0,1),save=False)
        check(active()[Y]['maximum']==44,'未确认不改新版')
        library(0,'11-替换新规则',find=seed[1]['id'],pre=lambda d:ui.click(d.replace),counts=(1,0))
        check(active()[Y]['id']==seed[1]['id'] and active()[Y]['maximum']==12,'确认替换后唯一执行原目标')
    elif mode=='lifegroup':
        gid=group([X,Y],label='常态甲')['action']['gid']
        dest=group([Z],label='常态乙')['action']['gid']
        group([X],plan.EDIT,terms={plan.LOW:plan.quantity(2),plan.HIGH:plan.quantity(18)})
        group([Y],plan.SEASON,label='未来',start=tomorrow,end=rules.after_end(tomorrow),terms={plan.HIGH:plan.quantity(30)})
        ready()
        choose([X])
        remove('01-仅撤下限独立',via=True,pre=lambda d:field(d.method,2),counts=(1,0))
        check(active()[X]['managed']['own']=={plan.HIGH:plan.quantity(18)},'仅删除独立下限，另一侧保留')
        choose([Y])
        remove('02-只结束未来',pre=lambda d:(field(d.method,3),field(d.events,1)),counts=(1,0))
        check(not active()[Y]['managed']['events'],'只结束临时，常态在')
        group([Y],plan.SEASON,label='旺季',start=day,end=tomorrow,terms={plan.HIGH:plan.quantity(30)})
        ready()
        choose([X])
        remove('03-整项待核',pre=lambda d:scope(d,gid),counts=(0,2),save=False)
        def move(d):
            scope(d,gid)
            field(d.target,d.target.findData(dest))
            field(d.own,2)
            field(d.related,2)
        remove('04-整项转入',via=True,pre=move,counts=(2,0))
        current=active()
        check({r['managed']['gid'] for r in current.values()}=={dest} and
              current[X]['managed']['own'][plan.HIGH][0]==18 and current[Y]['managed']['events'],'仅一项常态，独立与临时明确保留')
        library(2,'05-撤销整项转移',mark=False,find=results[-1]['id'],pre=lambda d:field(d.related,2),counts=(2,0))
        check(active()[X]['managed']['gid']==gid and active()[Y]['managed']['gid']==gid,'整项转移按原批次撤销')
        choose([Y])
        remove('06-整项退出',via=True,pre=lambda d:(scope(d,gid),field(d.own,1),field(d.related,1)),counts=(2,0))
        check(set(active())==set(active(rules.after_end(tomorrow)))=={Z},'整项已退出，临时结束后不复生')
        library(0,'07-恢复整项',pre=lambda d:field(d.related,2),counts=(2,0))
        check(len(active())==3 and len(back())==0,'批量恢复后单一归属')
        choose([Y])
        remove('08-退出并移交',pre=lambda d:field(d.related,1))
        group([Y],plan.JOIN,gid=dest,adopt=True)
        ready()
        replacement=active()[Y]
        check(replacement['managed']['gid']==dest and replacement['id']!=back()[0]['id'],
              '原常态甲已退，乙的新身份已正式保存')
        def fight(d):
            r=d.result['rows'][0]
            check('已有现行安排' in r['issue'] and replacement['id'][:8] in r['competing'],
                  '恢复待核明确展示当前归属编号')
        library(0,'09-新归属保留',counts=(0,1),post=fight,save=False)
        check(active()[Y]==replacement,'未确认时保持常态乙')
        library(0,'10-新归属确认转回',pre=lambda d:(ui.click(d.replace),field(d.related,1)),counts=(1,0))
        check(len(repo.list(day=day))==3 and active()[Y]['managed']['gid']==gid and
              {r['id'] for r in back()}=={replacement['id']},'新归属确认转回不会双重执行')
    elif mode=='lifepatch':
        first=add([X,Y])
        ready()
        choose([X])
        remove('01-只清上限',pre=lambda d:(field(d.method,1),field(d.side,1)),counts=(1,0))
        check(active()[X]['maximum'] is None and active()[X]['minimum']==3,'只清上限不移除下限')
        library(2,'02-撤销清除',mark=False,find=results[-1]['id'],counts=(1,0))
        check(active()[X]['maximum']==12 and active()[X]['revision']==3,'撤销清除按原值')
        proposal=repo.preview([dict(id=first[1]['id'],expected=1,enabled=False)],shops,samples)
        repo.save(proposal,shops,samples,'QA-disabled')
        ready()
        check(Y not in active() and len(back())==0,'停用并非删除')
        library(2,'03-撤销批量停用',mark=False,find='QA-disabled',counts=(1,0))
        check(active()[Y]['maximum']==12 and active()[Y]['revision']==3,'按原凭据恢复停用')
        aid=group([U],label='移交原归属')['action']['gid']
        bid=group([V],label='移交目标')['action']['gid']
        moving=group([U],plan.JOIN,gid=bid,adopt=True,keep=True)
        ready()
        check(active()[U]['managed']['gid']==bid,'原按策略管理完成成员转移')
        library(2,'04-撤销原工作台转移',mark=False,find=moving['id'],counts=(1,0))
        check(active()[U]['managed']['gid']==aid and active()[V]['managed']['gid']==bid and
              len(repo.list(day=day))==4,'恢复原归属及其他成员不变')
    elif mode=='lifebatch':
        add([X,Y,Z])
        add([X],name='另一条',minimum=1,maximum=16)
        add([X],name='未来独立',start=tomorrow,minimum=2,maximum=15)
        add([V,W],name='独立范围')
        ready()
        choose([X])
        def expand(d):
            field(d.scope,1)
            field(d.related,1)
        remove('01-指定店品全部约束',pre=expand,counts=(1,0),
               post=lambda d:check(d.result['changed']==3,'列明未来等三条'))
        check(len(back())==3 and X not in active(tomorrow),'原重叠与未来三条都退出')
        choose([Y,Z])
        ui.typed(m.search,Y[0],'重筛后仅一家')
        ui.wait(lambda:len(m.lookup)==2,'过滤后仅两款')
        remove('02-仅办筛选内',counts=(1,0))
        check(Y not in active() and Z in active() and V in active(),'筛选外勾选未误删')
        ui.typed(m.search,'','重置搜索')
        ui.wait(lambda:len(m.lookup)==3,'三组保留')
        choose([Z,V,W])
        def parallel(d):
            ui.typed(d.who,'QA113','并发窗口甲')
            ui.click(d.check)
            original=active()[Z]
            view=repo.preview([dict(id=original['id'],expected=original['revision'],maximum=28)],shops,samples)
            repo.save(view,shops,samples,'另一窗口')
            ui.click(d.submit)
            check(not d.receipt and len(alerts)==1 and '发生变化' in alerts[0],'二次写入检测到版本变化')
            ui.report['fault']=alerts.pop()
            ui.enter(d,'取消')
        ui.modal(lambda:ui.click(m.remove_btn),'lifeReview',parallel)
        check(len(active())==3 and active()[Z]['maximum']==28,'后续修改保留，整批写入零')
        ready()
        if not m.ticked:choose([Z,V,W])
        def interrupt(d):
            from unittest.mock import patch
            old=rules.write_version
            def midway(db,p):
                old(db,p)
                if p['store']=='QA03':raise OSError('隔离注入-中途失败')
            ui.click(d.check)
            with patch.object(rules,'write_version',midway):ui.click(d.submit)
            check(not d.receipt and len(alerts)==1 and '中途失败' in alerts[0] and len(active())==3,'写中断后全部回滚')
            ui.report['rollback']=alerts.pop()
            ui.shot('03-中断保留原预览',d)
            actual=life.commit
            def lost(*a,**kw):
                actual(*a,**kw)
                raise OSError('提交成功后丢失回执')
            with patch.object(life,'commit',lost):ui.click(d.submit)
            check(d.receipt and d.receipt['count']==3 and not alerts,'回执中断按原编号读回')
            ui.report['recovered']=d.receipt['id']
        ui.modal(lambda:ui.click(m.remove_btn),'lifeReview',interrupt)
        ready(False)
        check(not active() and len(back())==7,'重查回执后共7条退出，无遗漏无重复')
    elif mode=='lifescale':
        shops.update({f'L{i:03d}':dict(name=f'隔离店{i}') for i in range(40)})
        samples.update({f'P{i:04d}':dict(name=f'档案缺失{i}',unit='瓶') for i in range(250)})
        pairs=[(s,k) for s in shops if s.startswith('L') for k in samples if k.startswith('P')]
        check(len(pairs)==10000,'40 店 × 250 款')
        add(pairs)
        ready()
        ui.shot('01-一万组',win)
        tick_all()
        check(len(m.ticked)==10000,'全选跨页全部一万组')
        ui.typed(m.search,'L000','筛选一家')
        ui.wait(lambda:len(m.lookup)==250,'一家250组')
        ui.click(m.pages.forward)
        check(m.table.rows.page==2,'第二页仍是相同勾选')
        ui.shot('02-跨页保留',win)
        def verify_scale(d):
            check(all(r['qty'] is None and r['value'] is None for r in d.result['rows']),'缺档仅影响估算，不能报零')
        remove('03-跨页提交250',counts=(250,0),post=verify_scale)
        check({life.pair(r) for r in back()}==set(pairs[:250]),'精确250组，筛选外不写')
        ui.typed(m.search,'','清除检索')
        ui.wait(lambda:len(m.lookup)==9750,'保留9750')
        tick_all()
        remove('04-其余9750',counts=(9750,0),post=verify_scale)
        check(len(repo.list())==0 and {life.pair(r) for r in back()}==set(pairs),'一万组退尽，逐组身份相符')
    elif mode=='lifedate':
        import store_parameter_import as spi
        import replenishment_plans,scheduled_execution,policy_progress
        from app_defaults import WAREHOUSES
        from new_product_sources import DYNAMIC
        from result_semantics import order_quantity
        from batch_service import calculate_store
        s,k=X
        group([X],label='日期核对')
        store=spi.base()
        store['ui'].update(mode=1,primary='山东仓',secondary='河北仓')
        win.work_repository.save_stores({s:store})
        config=replenishment_plans.Repository(repo.path).save(dict(name='QA113',stores=[dict(code=s,name='义堂店（验收）')],
                                  config=store['preset']['config'],parameter_fields=[]))
        schedule=dict(plan_id=config['id'],new_product_modes={w:DYNAMIC for w in WAREHOUSES},workers=1)
        log=ui.report['scheduled']=[]
        def measure(task):
            result=calculate_store(deepcopy(win.loaded),s,task,win.profile)
            return order_quantity(next(r for r in result['rows'] if r['E']==k))
        def read(at,present):
            jobs={s:dict(settings)}
            policy_progress.attach(repo.path,jobs,at)
            baseline=scheduled_execution.freeze(repo.path.parent,schedule,at)['jobs'][s]
            check(baseline.get('product_holding')==jobs[s].get('product_holding') and
                  bool(baseline.get('product_holding'))==present,'手动与定时冻结一致 '+at+' 有效='+str(present))
            one,two=measure(jobs[s]),measure(baseline)
            check(one==two and (one==12 if present else one>12),'手动、定时实算 '+str((one,two)))
            log.append((at,present,one,two))
            return deepcopy(baseline)
        frozen=read(day,True)
        fp=plan.stamp(frozen)
        ready()
        choose([X])
        remove('01-预约次日退出',pre=lambda d:field(d.when,1),counts=(1,0))
        read(day,True)
        read(tomorrow,False)
        read(rules.after_end(tomorrow),False)
        library(1,'02-取消预约',counts=(1,0))
        read(tomorrow,True)
        choose([X])
        remove('03-再次预约',pre=lambda d:field(d.when,1),counts=(1,0))
        check(measure(frozen)==12 and plan.stamp(frozen)==fp,'已冻结作业未追改')
        m.date.setDate(m.date.date().addDays(1))
        ready(False)
        check(len(m.effective)==0 and not m.data,'次日有效范围和达成分母均退出')
        ui.shot('04-次日分母',win)
    elif mode=='lifedraft':
        from PySide6.QtWidgets import QInputDialog
        drafts=[jobs.Job(jobs.ADD,reason='草稿'+str(i)) for i in range(3)]
        for d in drafts:d.disk=jobs.save_job(repo,d)
        done=group([Y],label='有回执',draft_only=True)
        plan.save(repo,done,facts,'QA')
        pending=group([X],label='未提交',draft_only=True)
        def confirm(d):
            assert isinstance(d,QInputDialog)
            d.setTextValue('QA113')
            ui.shot('清理确认-'+str(len(ui.log)),d)
            ui.event('确认清理')
            d.accept()
        def job_list(q):
            ui.enter(q,'勾选全部页')
            ui.shot('01-未提交草稿',q)
            ui.modal(lambda:ui.click(q.clear_many),'仅清理未提交草稿',confirm)
        ui.modal(lambda:ui.click(m.reopen),'strategyResume',job_list)
        check(not jobs.drafts(repo),'三份未提交草稿已清理')
        try:jobs.save_job(repo,drafts[-1])
        except rules.Conflict:check(True,'旧编辑窗口不能复活已清理草稿')
        else:raise AssertionError('草稿复活')
        ready()
        def hub(h):
            def log(q):
                ui.tick(q.table,0)
                ui.tick(q.table,1)
                ui.shot('02-正式回执与预览同选',q)
                ui.modal(lambda:ui.click(q.drop),'仅清理未提交草稿',confirm)
            ui.modal(lambda:ui.enter(h,'草稿与回执'),'归属草稿与回执',log)
            ui.shot('03-引用保护',h)
            ui.enter(h,'返回')
        ui.modal(lambda:ui.click(m.plans),'planHub',hub)
        check([r[0] for r in plan.history(repo,'')]==[done['uid']],'正式回执与原稿保留，未提交预览删除')
        try:plan.save(repo,pending,facts,'QA')
        except rules.Conflict:check(True,'已删预览不能绕过版本确认')
        else:raise AssertionError('误用原预览')
        check(set(active())=={Y},'除已提交记录外无写入')
    elif mode=='liferestart':
        # A new isolated process with an exact copy of the previous working DB.
        expected=json.loads((root/'expected.json').read_text(encoding='utf8'))
        check(expected['mode']=='life' and expected['passed'],'复用上次完整窗口作业的同库副本')
        ready()
        check(set(m.effective)=={X,Y,U} and len(back())==5,'新进程当前范围3组，回收站5条')
        checks=life.library(repo,'操作回执')
        check({r[1] for r in checks}=={o['id'] for o in expected['operations']},'重启后完整保留原回执')
        for o in expected['operations']:
            detail=life.receipt(repo,o['id'])
            check(all(detail[k]==v for k,v in o.items()),'重启回读 '+o['id'])
        library(3,'01-重启回读原凭据',mark=False,find=checks[0][1])
        library(0,'02-重启查看未恢复',find='QA03',counts=(2,0),save=False)
        check(set(m.effective)=={X,Y,U} and len(back())==5,'未确认恢复不改正式状态')
        retired_ids={r['id'] for r in back()}
        def only_z(x):
            table=x.picker.table
            for i in range(table.rowCount()):
                if table.item(i,0).data(Qt.ItemDataRole.UserRole)==Z[0]:
                    table.setCurrentCell(i,0)
                    QTest.keyClick(table,Qt.Key.Key_Space)
            ui.enter(x,'确认选择')
        def product(x):
            b=x.browser
            ui.wait(lambda:not b.query_pending and len(b.keys)==2,'重新配置时目录就绪')
            ui.typed(b.filters.search,Z[1],'仅检索已退的原停补商品')
            ui.wait(lambda:not b.query_pending and len(b.in_scope)==1,'仅一款')
            ui.enter(x,'勾选筛选')
            ui.click(x.choose)
        def create(d):
            ui.typed(d.who,'QA113','重启后经办')
            ui.typed(d.reason,'new','重建原因')
            field(d.intent,d.intent.findText(jobs.CREATE_ONLY))
            ui.modal(lambda:ui.click(d.store_btn),'选择门店',only_z)
            ui.wait(lambda:not d.resolving and len(d.j.stores)==1,'仅一店')
            ui.modal(lambda:ui.click(d.product_btn),'sharedProductPicker',product)
            ui.wait(lambda:not d.resolving and len(d.j.active)==1,'新建一组')
            check({life.pair(d.j.row(n)) for n in d.j.active}=={Z},'仅新建原退出组合')
            ui.typed(d.hi,'16','新上限')
            if not d.simple:ui.click(d.apply)
            outcome=ui.ready(d,'重建核对',36)
            check(outcome.get('operation_counts',{}).get('新增')==1,'只新增一条，不更新原身份')
            ui.shot('03-重启仅新增',d)
            def submit(v):
                ui.shot('04-仅新增提交',v)
                ui.click(v.save)
            ui.modal(lambda:ui.click(d.save),'productStrategyPreview',submit)
            check(d.closed,'新建后正常返回')
        ui.modal(lambda:ui.click(m.action_btn[jobs.ADD]),'strategyConfiguration',create)
        ready(False)
        check(active()[Z]['id'] not in retired_ids and active()[Z]['revision']==1 and active()[Z]['maximum']==16
              and len(back())==5,'仅新增取得新身份，不复活旧停补记录')
    elif mode=='lifeexcel':
        from product_strategies_io import SHEET,export
        from strategy_import_files import SIMPLE
        from strategy_import_smoke import Route,TITLE
        from strategy_import import receipts
        import strategy_import as imp
        path=root/'in'
        path.mkdir()
        original=add([X,Y])
        ready()
        export(path/'old.xlsx','all',original,day)
        stale=jobs.Job(jobs.ADD)
        stale.seed([(X,None)],m.ledger,records=True)
        stale.reason='之前的作业'
        stale.disk=jobs.save_job(repo,stale)
        choose([X])
        remove('01-退出原身份')
        stale=jobs.load_job(repo,stale.uid)
        try:stale.request(next(iter(stale.active)),{})
        except ValueError:check(True,'旧新增草稿不能替代已退出策略')
        else:raise AssertionError('旧稿可提交')
        def file(tag,entries):
            wb=Workbook()
            sheet=wb.active
            sheet.title=SHEET
            sheet.append(SIMPLE)
            for s,k,low,high in entries:sheet.append((s,k,low,high,None,None,'复核'))
            wb.save(path/(tag+'.xlsx'))
            wb.close()
        file('create',[(*X,2,19)])
        file('mix',[(*X,3,22),(*Y,4,18),(*Z,2,24)])
        def stage(name,mode,expected,save=True):
            cache={}
            test=Route(QApplication.instance(),win,root,name,cache,ui.modal,ui.wait,ui.shot)
            test.m=m
            def enter(d):
                test.enter(d,name,mode)
                check(d.step==3 and d.review is not None,d.message.text())
                actual=dict(d.review['counts'])
                test.image(d,'核对')
                check(actual==expected,'原表 '+name+' '+str(actual))
                if save:test.save(d,repeat=True)
                else:ui.click(d.exit_btn)
            try:test.open(enter)
            finally:
                test.tick.stop()
                ui.report['import_'+name]=dict(actions=test.events,clicks=test.clicks)
        stage('old',0,{'待处理':1,'无变化':1},False)
        check(len(repo.list())==1,'旧版本表未复活退出项')
        stage('create',1,{'新增':1})
        new=active()[X]
        check(new['id']!=original[0]['id'] and new['revision']==1,'仅新增取得新身份')
        stage('old',0,{'待处理':1,'无变化':1},False)
        old_job=imp.begin(path/'old.xlsx',dict(mode=imp.AUTO,scope='',reason='隔离'),lambda _:None,None)
        imp.recheck(old_job,repo,None)
        ref=next(n for n,x in old_job.rows.items() if x['id']==original[0]['id'])
        imp.correct(old_job,{ref:{'_release':True}},'移除旧引用')
        detail={}
        imp.evaluate(old_job,old_job.active,repo,m.manager.data,shops,None,detail)
        check(detail['ledger'][ref]['group']=='原策略已退出' and active()[X]['maximum']==19,
              '旧导出解除引用仍不可覆盖重建身份')
        stage('mix',0,{'新增':1,'更新':2})
        token=receipts(repo)[0]
        ui.report['batch']=token
        check(active()[X]['maximum']==22 and active()[Y]['maximum']==18,'混合批次写入')
        newer=repo.preview([dict(id=new['id'],expected=2,maximum=32)],shops,samples)
        repo.save(newer,shops,samples,'另一个经办人')
        ready()
        library(2,'02-撤销混合导入',mark=False,find=token,counts=(2,1))
        actual=active()
        check(actual[X]['maximum']==32 and actual[Y]['maximum']==12 and Z not in actual,
              '保留后改32，还原修改12，仅撤销新增')
        library(2,'03-重复撤销拦截',mark=False,find=token,counts=(0,3),save=False)
        replay=imp.begin(path/'mix.xlsx',dict(mode=imp.AUTO,scope='',reason='重放'),lambda _:None,None)
        imp.recheck(replay,repo,None)
        detail={}
        imp.evaluate(replay,replay.active,repo,m.manager.data,shops,None,detail)
        check(any(r['group']=='原策略已退出' and life.pair(r)==Z for r in detail['ledger'].values()),
              '原批次撤销后重导同一原件，原新增行不能自动复活')
        with closing(read_connection(repo.path)) as db:
            count=db.execute('SELECT count(*) FROM source_files').fetchone()[0]
            check(count>=2,'导入原件全部保留 '+str(count))
    else:raise ValueError(mode)
    check(not alerts,'无意外弹窗 '+str(alerts))
    guard.stop()
    with (root/'原始版本流水.csv').open('w',newline='',encoding='utf-8-sig') as fp,closing(read_connection(repo.path)) as db:
        w=csv.writer(fp)
        w.writerow(['门店','商品','身份','版本','批号','动作','下限','上限','生效','截止','退出','当前归属','SHA256'])
        if rules.exists(db):
            for raw, in db.execute('SELECT payload FROM product_holding_versions ORDER BY id,revision'):
                p=rules.loads(raw)
                w.writerow([*life.pair(p),p['id'],p['revision'],p.get('life_batch'),p['action'],p['minimum'],p['maximum'],
                            p['start'],p['end'],p.get('retirement',{}).get('on'),p.get('managed',{}).get('gid'),
                            sha256(raw.encode()).hexdigest()])
    ui.report['final']={'visible':len(repo.list()),'active':len(repo.list(day=day)),'retired':len(back())}
    ui.shot('终态-'+mode,win)
