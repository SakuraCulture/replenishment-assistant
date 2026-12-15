"""Additional native checks for non-issuing workspaces."""
from __future__ import annotations
from contextlib import closing
from unittest.mock import patch
import json
from PySide6.QtWidgets import QDialog, QFileDialog, QMessageBox, QAbstractButton, QLineEdit
from PySide6.QtCore import Qt, QTimer
from PySide6.QtTest import QTest
from joined_filters_smoke import pause, click, choose, field, values, apply, enter, find, dump, pick
from joined_filters_cases import select_cell,show_tab,settled,about_menu,signed_cases,order_listing,signed_proof,catalog_seed
from joined_fields import column_key


def other(run):
    actions={'material':material,'prepared':prepared}
    actions.update(archive=archive,inbox=inbox)
    actions.update(editing=editing,paged=editing)
    actions.update(controls=controls)
    actions.update(preferences=preferences)
    actions.update(nesting=nesting,oldviews=oldviews)
    actions.update(timing=timing)
    actions.update(parameters=parameters)
    actions.update(opening=opening)
    actions.update(policydesk=policydesk)
    actions.update(jobs=jobs,compare=compare)
    actions.update(legacyfair=legacy,legacyscope=legacy,corrections=corrections)
    actions.update(dashboard=dashboard,structure=structure)
    actions.update(reopen=reopen)
    actions.update(journal=journal)
    if run.mode not in actions:raise ValueError(run.mode)
    return actions[run.mode](run)


def material(run):
    from material_ui import MaterialDesk,RequestEditor
    import material_requests,material_orders
    from product_strategies_smoke import example,stores,WAREHOUSES
    from warehouse_catalog import revision
    from store_parameter_import import base
    win=run.win
    run.report['entry']='物料订单 → 物料目录 → 为选中商品登记需求 → 门店需求与分配'
    run.report['sample']='三店，4款门店耗材+1停用+1非耗材；存量申请3笔×2款，查看时保留全部申请'
    stores(win,3)
    win.work_repository.save_stores({f'QA{i:02}':base() for i in range(1,4)})
    for wh in WAREHOUSES:
        v=example(wh,win.job_day,6)
        for i,item in enumerate(v['items'].values(),1):
            if i<6:item['分类']='门店耗材'
            if i==5:item['商品状态']='禁用'
            item['可用数']=i*10
        v['revision']=revision(v['items'])
        win.catalog_repository.save(v)
        win.current_warehouse_adopted(v)
    with closing(win.work_repository.connect()) as db,db:
        for i in (1,2,3):
            material_requests.save(db,f'QA{i:02}',WAREHOUSES[0],[{'sku':f'{k:06}','quantity':i*k} for k in (1,2)])
    def business():
        with closing(win.work_repository.connect()) as db:return material_requests.read(db)
    before=business()
    def openit(d):
        run.check('P09 仅当前仓可用耗材',4,d.catalog_model.rowCount())
        b=d.joined_catalog.active
        apply(b,'stock','ge','30')
        run.check('P09 仅仓存30及40',['000003','000004'],sorted(d.catalog_model.rows[i][0] for i in d.catalog_model.indices))
        select_cell(d.catalog_table,d.catalog_model.index(0,0))
        expected=d.catalog_model.rows[d.catalog_model.indices[0]][0]
        run.shot('01-物料目录',d)
        def edit(q):
            run.check('P09 预填按原码',expected,q.lines.item(0,0).text())
            apply(q.stores.joined,'code','in','QA01','QA02')
            run.check('P09 只显示两店',{'QA01','QA02'},set(q.stores.visible))
            click(q.stores.search)
            enter(q.stores.search,'QA01')
            QTest.keyClick(q.stores.search,Qt.Key_Return)
            pause()
            run.check('P09 明确勾选',{'QA01'},set(q.stores.checked))
            enter(q.stores.search,'')
            apply(q.stores.joined,'code','in','QA03')
            run.check('P09 筛选外保留门店',[['QA01'],['QA03']],[list(q.stores.checked),q.stores.visible])
            apply(q.products.joined,'code','in','000001','000006')
            run.check('P09 不含非耗材',['000001'],q.products.visible)
            run.shot('02-登记需求仅预览',q)
            QTest.keyClick(q,Qt.Key_Escape)
        run.modal(lambda:click(find(d,'为选中商品登记需求',text=True)),edit,match=lambda q:isinstance(q,RequestEditor))
        show_tab(d.tabs,1)
        click(find(d,'勾选有剩余需求',text=True))
        original=list(d.store_order)
        apply(d.joined_lines,'qty','gt','3')
        run.check('P09 6中仅4、6件可见',2,sum(not d.lines.isRowHidden(i) for i in range(d.lines.rowCount())))
        run.check('P09 留存全部6行和提交顺序',[True,original],['勾选 6 行（筛选外 4）' in d.note.text(),d.store_order])
        run.shot('03-已勾6筛选外4',d)
        QTest.keyClick(d,Qt.Key_Escape)
    run.modal(lambda:run.nav('material'),openit,match=lambda d:isinstance(d,MaterialDesk))
    run.check('P09 原物料申请未变',True,before==business())
    run.check('P09 未触发分配',0,len(material_orders.pending(win.work_repository.path)))


def prepared(run):
    import replenishment_plans
    from replenishment_plan_ui import Editor
    win=run.win
    run.report.update(entry='补货计划库 → 已存方案及门店范围 → 日常补货 → 准备数据 → 门店与参数',
                      sample='10 店15行，河北主仓、山东从仓，早晚两个方案，筛选只定位')
    repo=replenishment_plans.Repository(win.work_repository.path)
    old,=repo.list()
    repo.save(dict(name='晚班',stores=old['stores'][:2],config=old['config'],parameter_fields=[]))
    plans=repo.list()
    def inspect(d):
        run.check('P10 两计划',2,len(d.board.model.keys))
        apply(d.joined,column_key('门店数'),'ge','5')
        run.check('P10 保留早班',['隔离早班'],[d.plans[k]['name'] for k in d.board.model.keys])
        run.shot('01-只查早班')
        t=d.board.table
        select_cell(t,t.model().index(0,0))
        def members(q):
            apply(q.joined_members.active,'sequence','le','3')
            run.check('P10 只查前三店',3,q.members.model().rowCount())
            run.shot('02-逐店参数选择',q)
            QTest.keyClick(q,Qt.Key_Escape)
        run.modal(lambda:click(find(d,'查看逐店参数选择',text=True)),members,match=lambda w:hasattr(w,'joined_members'))
        def editor(q):
            apply(q.joined,column_key('门店编码'),'in','QA87001','QA87003')
            visible=[q.stores.item(i) for i in range(q.stores.count()) if not q.stores.item(i).isHidden()]
            checked=[q.stores.item(i) for i in range(q.stores.count()) if q.stores.item(i).checkState()==Qt.Checked]
            run.check('P10 计划仍有10店',[2,10],[len(visible),len(checked)])
            run.shot('02-原计划范围',q)
            QTest.keyClick(q,Qt.Key_Escape)
        run.modal(lambda:click(d.edit),editor,match=lambda q:isinstance(q,Editor))
    run.nav('plans')
    inspect(win.configuration_scenes['plans'].tabs.views['补货计划'])
    run.check('P10 两个方案冻结值不变',True,repo.list()==plans)
    run.nav('daily')
    prep=win.daily_desk.prepare
    files=sorted(map(str,(run.root/'sample/sales').glob('*.xlsx')))
    with patch.object(QFileDialog,'getOpenFileNames',return_value=(files,'Excel')):
        click(prep.add_button)
        run.wait(lambda:not win.worker and len(win.store_widgets)==10,'导入建议10店')
    pause(420)
    run.shot('03-建议10店')
    old=list(win.selected_codes())
    run.check('P02 导入10店',10,len(old))
    apply(prep.joined,'code','in','QA87001','QA87002')
    run.check('P02 显示2店',2,prep.grid.proxy.rowCount())
    apply(prep.joined,'rows','gt','1')
    run.check('P02 缩到1店',1,prep.grid.proxy.rowCount())
    click(prep.joined.logic)
    run.check('P02 两条件任一',6,prep.grid.proxy.rowCount())
    run.shot('04-准备页任一')
    click(win.next_btn)
    p=win.daily_desk.stores
    run.wait(p.joined.isVisible,'进入门店与参数')
    apply(p.joined,'rows','eq','2')
    run.check('P02 可见五店原十店保持',[5,old],[win.store_table.proxy.rowCount(),list(win.selected_codes())])
    run.shot('05-筛选不改变计算对象')
    click(p.joined.clear_button)
    run.check('P02 还原十店',[10,old],[win.store_table.proxy.rowCount(),list(win.selected_codes())])
    run.check('P10 未生成新定时作业',True,not win.scheduled.repo.list()['total'])


def archive(run):
    from history_ui import ArchiveDialog
    w=run.win
    before=signed_cases(run,4)
    run.report['entry']='决策复查 → 原仓单 → 双击 → 签发明细 → 订单总览 → 签发明细'
    run.nav('decisions')
    run.wait(lambda:not w.archive_query_pending and len(w.archive_orders)>0,'归档可见')
    run.check('P19 原签发仓单',8,len(w.archive_orders))
    bar=w.archive_joined
    apply(bar,'warehouse','in','山东仓')
    run.check('P19 山东4仓单',4,len(w.archive_orders))
    click(find(w,'勾选全部查询结果',text=True))
    run.check('P19 勾选4单',4,len(w.archive_checked))
    apply(bar,'store','in','QA01')
    run.check('P19 只看1张保留4张且隐藏勾选不允许维护',[1,4,False],[len(w.archive_orders),len(w.archive_checked),w.trash_btn.isEnabled()])
    run.shot('01-归档1张另3张仍勾选')
    def inspect(d):
        show_tab(d.tabs,1)
        run.wait(lambda:d.selected and len(d.signed.model.rows)>0,'等待原签发版本')
        page=d.signed
        run.check('P19 原单身份与行数',['QA01','山东仓',1,12],
                  [d.selected['store'],d.selected['warehouse'],d.selected['revision'],page.model.rowCount()])
        apply(page.joined,'sku','in','000001','000002','000003','000004')
        run.check('P19 只看原单4款',4,page.model.rowCount())
        apply(page.joined,'stock','eq','0')
        run.check('P19 原库存为0的两款',2,page.model.rowCount())
        run.shot('02-原单商品',d)
        show_tab(d.tabs,0)
        show_tab(d.tabs,1)
        run.check('P19 返回仍筛两款',2,page.model.rowCount())
        click(page.joined.clear_button)
        run.check('P19 无重算还原12款',12,page.model.rowCount())
        run.shot('03-还原全单',d)
        QTest.keyClick(d,Qt.Key_Escape)
    view=w.archive_table
    pos=view.visualItemRect(view.item(0,2)).center()
    click(view.viewport(),pos)
    run.modal(lambda:QTest.mouseDClick(view.viewport(),Qt.LeftButton,Qt.NoModifier,pos),inspect,match=lambda d:isinstance(d,ArchiveDialog))
    click(bar.clear_button)
    run.check('P19 还原全表，勾选未变',[8,4],[len(w.archive_orders),len(w.archive_checked)])
    run.shot('04-返回原勾选')
    after=signed_proof(run)
    dump(run.root/'全程指纹.json',dict(before=before,after=after))
    run.check('P19 原仓单及后续业务数据未变',True,before==after)


def inbox(run):
    import work_repository
    before=signed_cases(run,4)
    w=run.win
    run.report['entry']='首页总览 → 刷新待办 → 定位门店和供货仓 → 查看或导入回传'
    run.nav('home')
    b=w.home_console.decisions
    click(find(b,'刷新待办',text=True))
    run.wait(lambda:any(d.key[0]=='allocation' for d in b.decisions.values()),'读取本批待办',12)
    def types():return sorted(str(d.key[0]) for d in b.filtered)
    run.log('原卡片 '+repr([(d.key[0],d.filter_members) for d in b.decisions.values()]))
    initial=types()
    run.shot('01-本批待办')
    apply(b.joined,'code','in','QA01')
    apply(b.joined,'warehouse','in','山东仓')
    apply(b.joined,'day','eq',work_repository.today())
    run.check('P01 只命中QA01山东仓所在分配卡片',['allocation'],types())
    run.shot('02-同单按仓店定位')
    apply(b.joined,'warehouse','in','河北仓')
    run.check('P01 卡片内不同仓单不串配',['return-wait'],types())
    click(b.filters['等外部'])
    run.shot('03-等待门店回传')
    click(b.joined.clear_button)
    run.check('P01 还原卡片',initial,types())
    apply(b.joined,'code','in','QA01')
    from PySide6.QtWidgets import QLabel
    run.check('P01 卡片命中与接手范围明示',True,any('符合 1/4' in l.text() for l in b.findChildren(QLabel) if l.isVisible()))
    click(find(b,'查看或导入回传',text=True))
    p=w.fulfillment.current
    run.wait(lambda:p.stage=='return' and not p.reader.active and not p.reader.pending and p.table.isEnabled(),'接手原批次',15)
    run.check('P01 接手按明示的原批4张，范围未变',{('QA01','河北仓'),('QA02','河北仓'),('QA03','山东仓'),('QA04','山东仓')},
              {(r['store'],r['warehouse']) for r in p.records})
    run.shot('04-待核对原批次')
    after=signed_proof(run)
    dump(run.root/'接手前后原业务数据.json',dict(before=before,after=after))
    run.check('P01 仅定位未写业务单据',True,before==after)
    # Keep the four-item reception open while another fifty stores arrive.
    from joined_filters_cases import menu
    from PySide6.QtWidgets import QPushButton
    scope={(r['store'],r['warehouse']) for r in p.records}
    baseline=signed_cases(run,54,extend_from=4)
    run.report['sample']='原批4店双仓，接手4张后再入50店双仓，跨页共54张待回传'
    run.check('F14 接手原批为固定范围',4,len(p.fixed_scope or ()))
    def ready(page):
        settled(run,page.joined)
        run.wait(lambda:not page.reader.active and not page.reader.pending and page.table.isEnabled(),'固定范围读取',15)
        pause(100)
    bar=p.joined
    apply(bar,'warehouse','in','山东仓')
    ready(p)
    apply(bar,'item_must','yes')
    ready(p)
    click(bar.logic)
    ready(p)
    run.check('F14 任一分支包含其他批次时只返回原批',scope,{(r['store'],r['warehouse']) for r in p.records})
    def save(dialog):
        enter(dialog.findChild(QLineEdit),'双仓门店定界')
        click(next(x for x in dialog.findChildren(QPushButton) if x.isVisible() and x.isDefault()))
    def launch():
        click(bar.views if bar.views.isVisible() else bar.more)
        menu('将当前组合另存为视图…')
    run.modal(launch,save)
    click(bar.clear_button)
    ready(p)
    if bar.direct.isVisible():click(bar.direct)
    else:
        click(bar.views if bar.views.isVisible() else bar.more)
        menu('★ 双仓门店定界')
    ready(p)
    run.check('F14 切换个人视图不扩大原批',[4,'or',sorted(scope)],
              [p.count,bar.plan.tree.mode,sorted((r['store'],r['warehouse']) for r in p.records)])
    run.shot('05-个人视图仍只限原四单')
    click(bar.clear_button)
    ready(p)
    run.nav('home')
    click(find(b,'刷新待办',text=True))
    run.wait(lambda:any(d.key[0]=='return-wait' and len(d.filter_members)==54 for d in b.decisions.values()),
             '等待54张待办',15)
    if b.joined.plan:click(b.joined.clear_button)
    pause(220)
    click(find(b,'查看或导入回传',text=True))
    p=w.fulfillment.current
    ready(p)
    run.check('P01 新批次完整接手54张',[54,50,0],[p.count,len(p.records),p.page])
    pane=p.layout_bridge
    if bar.direct.isVisible():click(bar.direct)
    else:
        click(bar.views if bar.views.isVisible() else bar.more)
        menu('★ 双仓门店定界')
    ready(p)
    run.check('F14 同一任一视图在扩大后的合法批次命中54张',[54,'or'],[p.count,bar.plan.tree.mode])
    run.shot('05b-同一视图切换新批54张')
    click(bar.clear_button)
    ready(p)
    click(pane.buttons['清空勾选'])
    click(pane.buttons['勾选本页'])
    first={(r['store'],r['warehouse']) for r in p.records}
    run.check('P01 第一页50张',50,len(first))
    click(pane.next_page)
    ready(p)
    run.check('P01 第二页4张',[1,4],[p.page,len(p.records)])
    click(pane.buttons['勾选本页'])
    chosen={(r['store'],r['warehouse']) for r in p.action_heads()}
    expected=scope|{(f'QA{i:02d}','河北仓' if i<=29 else '山东仓') for i in range(5,55)}
    run.check('P01 跨页操作对象逐键核对',expected,chosen)
    run.check('P01 跨页勾选不重叠',4,len(chosen-first))
    run.shot('06-跨页54张操作范围')
    click(p.primary_actions[0])
    from lifecycle_batch_ui import BatchImport
    snapshots=lambda:[v for v in w.production_tasks.views.values() if isinstance(v,BatchImport) and v.isVisible()]
    run.wait(snapshots,'打开跨页回传导入')
    form,=snapshots()
    run.shot('07-接手回传导入时范围',form)
    run.check('P01 接手回传入口54张未漂移',expected,{(r['store'],r['warehouse']) for r in form.scope})
    form.reject()
    pause(120)
    run.check('P01 跨页取消后无业务写入',True,baseline==signed_proof(run))



def editing(run):
    from joined_filters_cases import timed, prepare_daily
    n=1000 if run.mode=='editing' else 20000
    d=timed(run,'进入审核到首屏',lambda:prepare_daily(run,n))
    try:
        editing_rows(run,d,n)
    finally:
        if d.isVisible() and d.dirty:
            run.modal(d.close,lambda box:click(box.button(QMessageBox.StandardButton.Yes)),
                      match=lambda box:isinstance(box,QMessageBox) and box.windowTitle()=='放弃本次编辑？')
        elif d.isVisible(): d.close()


def editing_rows(run,d,n):
    from PySide6.QtWidgets import QApplication,QAbstractItemView
    from preissue_ui import PackInput
    from joined_filters_cases import timed
    bar,t=d.joined,d.table
    run.report['entry']+=' → 拟签发量 > 0 → 表格中部顺次编辑 → 改为 0'
    timed(run,'从添加条件到完整结果',lambda:apply(bar,'qty','gt','0'))
    run.check('F26 全量过滤后重复样本',n*8//10,d.proxy.rowCount())
    run.check('U12 组合前后业务总额相同',n*16//10,sum(float(d.model.column_value(i,11)) for i in range(n)))
    if d.display is not d.proxy:
        click(find(d,'finalNext'))
        run.check('U12 跨页',1,d.display.page)
    top=t.verticalScrollBar()
    def state():
        return dict(y=top.value(),lo=t.rowAt(3),index=t.currentIndex().row(),
                    source=d.current_product_index().row(),page=getattr(d.display,'page',0),
                    focus=type(QApplication.focusWidget()).__name__,keys=d.proxy.rowCount())
    start=t.model().rowCount()//2
    def target(row):
        idx=t.model().index(row,9)
        if not t.visualRect(idx).intersects(t.viewport().rect()):
            t.scrollTo(idx,QAbstractItemView.PositionAtCenter)
            pause(50)
        select_cell(t,idx)
        pause(50)
        return d.current_product_index().row()
    target(start)
    run.shot('01-中段',d)
    changed={}
    proof=[]
    def edit(at,value):
        src=target(at)
        before=state()
        run.log('修改前 '+str(before)+' · 活动窗口 '+str(d.isActiveWindow()))
        QTest.keyClick(t,Qt.Key_F2)
        pause(70)
        editor=next((o for o in d.findChildren(PackInput) if o.isVisible()),None)
        if not editor: raise AssertionError('未显示修改数量输入框')
        QTest.keyClick(editor,Qt.Key_A,Qt.ControlModifier)
        QTest.keyClicks(editor,str(value))
        QTest.keyClick(editor,Qt.Key_Return)
        pause(230)
        after=state()
        changed[d.model.key(src)]=value
        proof.append(dict(before=before,after=after,sku=d.model.key(src),qty=value))
        dump(run.root/'连续编辑过程.json',proof)
        run.log('修改后 '+str(after))
        run.check('U12 原商品改到正确数量 '+str(src),value,d.model.qty(src))
        run.check('U12 编辑后焦点回到表格 '+str(src),True,t.hasFocus())
        if value:
            run.check('U12 编辑定位与滚动不变 '+str(src),before,after)
    for i in range(3):
        timed(run,'第%d次改量至观察回执'%(i+1),lambda:edit(start+i,i+2))
    run.check('U12 三行三款',3,len(changed))
    run.shot('02-三行已修改',d)
    edit(start+3,0)
    run.shot('03-移出当前条件',d)
    run.check('U12 改为零只移出一款',n*8//10-1,d.proxy.rowCount())
    run.check('U12 移出有提示',True,'移出' in bar.full_summary)
    run.check('U12 未跳到无关商品',False,t.currentIndex().isValid())
    run.check('U12 移出后保持本页',proof[-1]['before']['page'],state()['page'])
    run.check('U12 无错误回顶',True,abs(proof[-1]['before']['lo']-state()['lo'])<=1)
    click(bar.clear_button)
    run.check('U12 清除后所有手动数量保留',sorted(changed.items()),sorted((d.model.key(i),d.model.qty(i)) for i in range(n) if d.model.key(i) in changed))
    run.check('U12 手动四行不影响原计算',True,all(row['AS']==1 for row in run.win.results['QA01']['rows']))
    run.shot('04-原范围恢复',d)



def controls(run):
    from PySide6.QtWidgets import QApplication,QToolButton
    from joined_filters_cases import prepare_daily, menu
    d=prepare_daily(run)
    b=d.joined
    def verify(name,expected):
        pause(75)
        run.check(name,sorted(expected),sorted(int(k[1]) for k in d.shown()))
    run.report['entry']+=' → 左侧「当前缺货」→ 顶部在途 → 可用库存表头 → 添加必采 → 键盘组合'
    run.layout('审核明细',d.table,{'添加':b.add,'组合':b.builder,'批量':d.bulk_btn,'选择':d.select_btn})
    run.shot('00-全部商品',d)
    click(d.select_btn)
    if not d.left.isVisible():click(d.left_toggle)
    click(d.quick_list.items['out'])
    if d.width()<1170 and d.left.isVisible():click(d.left_toggle)
    verify('U02 左侧一项',[1,2,5,6,7,9])
    click(find(b,'quick_inbound'))
    p=b.panel
    values(p,'eq',('0',))
    click(p.apply_button)
    verify('U03 加在途为 0',[1,7])
    header=d.table.horizontalHeader()
    before=(header.sortIndicatorSection(),header.sortIndicatorOrder())
    d.table.scrollTo(d.table.model().index(0,5))
    pause(100)
    click(find(d,'columnFilter_available',QToolButton))
    values(p,'le',('0',))
    click(p.apply_button)
    verify('U03 表头加可用不大于 0',[1,7])
    run.check('U03 表头漏斗不排序',True,before==(header.sortIndicatorSection(),header.sortIndicatorOrder()))
    apply(b,'must','in','必采')
    verify('U03 添加筛选进入同一组合',[1])
    run.check('U03 四项同时可核',{'quick.out','available','inbound','must'},set(b.plan.used))
    run.shot('01-四个入口汇合',d)
    col=5
    vp=header.viewport()
    from PySide6.QtCore import QPoint
    click(vp,QPoint(
        header.sectionViewportPosition(col)+10,vp.height()//2))
    run.check('U03 表头文字触发排序',True,before!=(header.sortIndicatorSection(),header.sortIndicatorOrder()))
    verify('U03 排序不改筛选',[1])
    click(b.logic)
    verify('U02 顶部切换任一保留原值',[1,2,3,4,5,6,7,9,10])
    click(b.undo)
    verify('U02 撤销回交集',[1])
    # Neutralise the test app's accent colours. All decisions must remain
    # visible in text, independent of selection tint or changed control colour.
    from joined_filters_cases import neutral_colors
    if not run.report.get('weak_color'):
        neutral_colors(run)
    run.check('U13 弱色下已应用和待核均有文字',True,'命中' in b.count.toolTip() and '待核' in b.count.toolTip())
    run.shot('01b-弱色下已应用与待核',d)
    # Keyboard navigation and draft cancellation.
    select_cell(d.table,d.table.model().index(0,9))
    run.log('快捷键前 · 活动窗口 '+str(d.isActiveWindow())+' · 焦点 '+type(QApplication.focusWidget()).__name__)
    QTest.keyClick(d.table,Qt.Key_F,Qt.ControlModifier|Qt.ShiftModifier)
    pause(110)
    run.check('U13 快捷键进入组合',True,p.isVisible() and p.mode=='groups')
    button=find(p,'groupMode_'+p.tree.uid)
    keys=[]
    for _ in range(24):
        focus=QApplication.focusWidget()
        keys.append(focus.objectName())
        if focus==button:break
        if not (focus==p or p.isAncestorOf(focus)):raise AssertionError('焦点离开筛选面板 '+repr(keys))
        QTest.keyClick(focus,Qt.Key_Tab)
        pause(16)
    run.check('U13 Tab 到条件关系',True,QApplication.focusWidget()==button)
    QTest.keyClick(QApplication.focusWidget(),Qt.Key_Space)
    pause(90)
    run.check('U13 键盘切换草稿关系',['or','and'],[p.tree.mode,b.plan.tree.mode])
    run.layout('编辑条件',d.table,{'应用':p.apply_button,'取消':p.cancel_button,'收起':p.fold,'关系':find(p,'groupMode_'+p.tree.uid)})
    run.check('U13 弱色下草稿与原条件有文字区分',True,'草稿' in b.full_summary)
    run.shot('02-键盘切换草稿',d)
    QTest.keyClick(QApplication.focusWidget(),Qt.Key_Escape)
    pause(80)
    run.check('U13 Esc 焦点回数量单元格',True,d.table.hasFocus() and d.table.currentIndex().column()==9)
    verify('U13 取消未改变结果',[1])
    run.check('U13 未触正式应用',False,d.dirty)
    apply(b,'qty','gt','1',stage=True)
    click(p.fold)
    click(b.views)
    menu('极简一行')
    run.check('U05 收起变换布局保留草稿',True,b.session.draft is not None and '草稿' in b.full_summary)
    click(b.builder)
    run.check('U05 继续编辑保留第五项',5,len(p.tree.items))
    click(p.cancel_button)
    verify('U05 取消保留原条件',[1])
    run.check('U05 10 款勾选完整',10,len(d.model.checked))
    click(b.clear_button)
    verify('U03 清除无残留',range(1,11))
    run.shot('03-清除保留选择',d)
    d.reject()



def preferences(run):
    from PySide6.QtWidgets import QListWidget, QPushButton
    from joined_filters_cases import menu
    from joined_filter_ui import preference
    browser=catalog_seed(run)
    b=browser.joined
    run.report['entry']='基础管理 → 商品目录 → 添加筛选（货号）→ 视图 / 整理快捷字段与列 → 个人视图'
    viewname='每日门店优先复查 · 缺货且有在途及运营关注的长名称条件组合视图'
    def verify(name,ids):
        settled(run,b)
        run.wait(lambda:not browser.query_pending,'读取目录')
        run.check(name,sorted(ids),sorted(int(key) for key in browser.keys))
    apply(b,'sku','in','000001','000009',alias='货号')
    verify('U06 别名定位编码',[1,9])
    def menu_entry(title):
        click(b.views if b.views.isVisible() else b.more)
        menu(title)
    menu_entry('整理快捷字段与列')
    p=b.panel
    def operate(key,cmd):
        v=find(p,'joinedPreferences',QListWidget)
        choose(v,key)
        click(find(p,cmd,text=True))
        pause()
    operate('sku','固定 / 取消')
    run.check('U06 固定字段',list(b.defaults)+['sku'],[q.key for q in b.quick])
    operate('sku','前移')
    run.check('U06 快捷顺序','sku',b.quick[-2].key)
    if b.hidden(b.by_key['sku']):operate('sku','显示 / 隐藏列')
    operate('sku','显示 / 隐藏列')
    run.check('U06 隐藏未丢条件',True,'隐藏列' in b.full_summary and '商品编码' in b.full_summary and 'sku' not in browser.board.visible_fields)
    run.shot('01-隐藏列仍生效')
    operate('name','显示 / 隐藏列')
    run.check('U06 固定识别列保护',True,'不能隐藏' in p.feedback.text())
    operate('sku','恢复默认快捷项')
    run.check('U06 默认快捷栏',list(b.defaults),[q.key for q in b.quick])
    click(find(p,'完成',text=True))
    verify('U06 变更布局不改命中',[1,9])
    run.shot('02-摘要保留隐藏字段')
    menu_entry('整理快捷字段与列')
    operate('sku','显示 / 隐藏列')
    click(find(p,'完成',text=True))
    run.check('U06 原字段菜单同步',True,'sku' in browser.board.visible_fields and '隐藏列' not in b.full_summary)
    header=browser.board.table.horizontalHeader()
    def order_by_name():
        column=b.by_key['name'].column
        from PySide6.QtCore import QPoint
        browser.board.table.horizontalScrollBar().setValue(0)
        pause()
        click(header.viewport(),QPoint(header.sectionViewportPosition(column)+27,header.height()//2))
        run.wait(lambda:not browser.query_pending,'表头排序回执')
    order_by_name()
    saved_sort=header.sortIndicatorOrder()
    def save(d):
        enter(d.findChild(QLineEdit),viewname)
        click(next(btn for btn in d.findChildren(QPushButton) if btn.isVisible() and btn.isDefault()))
    run.modal(lambda:menu_entry('将当前组合另存为视图…'),save)
    run.check('U09 保存后可直达',True,b.direct.isVisible() and b.direct.toolTip()==viewname)
    run.check('U09 展示名称受限',True,b.direct.width()<170)
    run.shot('03-长名称个人视图')
    click(b.clear_button)
    verify('U09 恢复全目录',range(1,11))
    order_by_name()
    run.check('U09 先反向排序',True,saved_sort!=header.sortIndicatorOrder())
    menu_entry('整理快捷字段与列')
    operate('sku','显示 / 隐藏列')
    operate('sku','固定 / 取消')
    click(find(p,'完成',text=True))
    # Replace only the synthetic source revision, not the view.
    catalog_seed(run,8)
    run.wait(lambda:not browser.query_pending and len(browser.keys)==8,'第二组仓档进入当前门店',45)
    click(b.direct)
    verify('U09 资料变更后原视图真实重查',[1])
    run.check('U09 恢复保存时的表头排序',saved_sort.name,header.sortIndicatorOrder().name)
    run.check('U09 恢复快捷字段',list(b.defaults),[q.key for q in b.quick])
    run.check('U09 恢复原商品编码列',True,'sku' in browser.board.visible_fields)
    run.shot('04-按新数据查视图')
    run.check('U15 版本隔离',False,viewname in preference(b.page,b.version+1)['views'])
    with patch('getpass.getuser',return_value='另一个隔离账号'):
        run.check('U15 用户隔离探针',False,viewname in preference(b.page,b.version)['views'])
    from copy import deepcopy
    lost=deepcopy(b.pref['views'][viewname])
    lost['tree']['items'][0]['key']='deleted_key'
    b.pref['views']['历史缺少商品编码字段']=lost
    menu_entry('历史缺少商品编码字段')
    verify('F24 U15 旧字段失效不放大',[1])
    run.check('U15 显示原因',True,'未应用' in b.full_summary)
    run.shot('05-旧字段失效提示')



def nesting(run):
    from PySide6.QtWidgets import QListWidget
    from joined_filters_cases import node_action, prepare_daily
    d=prepare_daily(run)
    b=d.joined
    run.report['entry']+=' → 组合筛选 → 同字段选位置、移组 → 整体追加供货仓'
    def verify(name,expected,pending=()):
        pause(65)
        run.check(name,sorted(expected),sorted(int(k[1]) for k in d.shown()))
        run.check(name+'待核',sorted(pending),sorted(int(k[1]) for k in b.session.result.pending))
    click(b.builder)
    p=b.panel
    click(find(p,'groupMode_'+p.tree.uid))
    click(find(p,'addGroup_'+p.tree.uid))
    click(p.apply_button)
    run.check('F24 空组不可用',True,'空组' in p.feedback.text() and p.isVisible() and not b.plan)
    apply(b,'available','le','0',stage=True,destination=p.tree.items[0])
    apply(b,'inbound','eq','0',stage=True,destination=p.tree.items[0])
    click(find(p,'addGroup_'+p.tree.uid))
    apply(b,'available','gt','0',stage=True,destination=p.tree.items[1])
    apply(b,'must','in','必采',stage=True,destination=p.tree.items[1])
    click(p.apply_button)
    verify('U04 同字段分属两组',[1,3,7,10],[6,9])
    click(b.add)
    choose(find(p,'joinedFields',QListWidget),'available')
    run.check('U04 同字段需明确位置','positions',p.mode)
    run.shot('01-同字段先定位',d)
    click(p.cancel_button)
    click(b.builder)
    node_action(p,4,'上移')
    click(p.apply_button)
    verify('F09 调序不改变结果',[1,3,7,10],[6,9])
    click(b.builder)
    node_action(p,3,'移到其他组','2')
    pause(300)
    run.shot('02-必采移到第二组',d)
    click(p.apply_button)
    verify('F09 移组改变并集',[1,3,4,8,10],[6,9])
    click(b.builder)
    node_action(p,1,'移除整组')
    click(p.apply_button)
    verify('F09 剩一个或分支',[1],[6,9])
    apply(b,'warehouse','in','河北仓')
    verify('U04 追加河北仓求整组交集',[])
    run.check('U04 外层为且，保留唯一或分支',['and','or'],[b.plan.tree.mode,b.plan.tree.items[0].mode])
    run.shot('03-合法零结果',d)
    click(b.undo)
    verify('F09 撤销后原待核恢复',[1],[6,9])
    apply(b,'warehouse','in','山东仓')
    verify('U04 追加山东仓求整组交集',[1],[6,9])
    click(b.builder)
    node_action(p,2,'移除整组')
    click(p.apply_button)
    verify('F09 递归删空组只余山东仓',[1,3,4,6,9])
    run.shot('04-删空组后余仓条件',d)
    click(b.builder)
    apply(b,'warehouse','in','河北仓',stage=True,destination=p.tree)
    pause(310)
    run.check('F24 同一行互斥预警',True,'互斥' in p.feedback.text())
    run.shot('05-互斥条件可修正',d)
    click(find(p,'groupMode_'+p.tree.uid))
    click(p.apply_button)
    verify('F24 同组改或清除冲突',range(1,11))
    run.check('F24 已无互斥',False,'互斥' in b.full_summary)
    d.reject()


def oldviews(run):
    from joined_filters_cases import prepare_daily
    d=prepare_daily(run)
    b=d.joined
    run.report['entry']+=' → 筛选条件 / 采用旧组合 → 叠加、清除、读取失效选项'
    samples={'旧多词':({'query':'苹果 汽水'},[1]),
             '旧多类目':({'business':{'categories':['饮品','零食'],'profiles':['快销']}},list(range(1,11))),
             '旧多维':({'business':{'numbers':{'price':{'op':'between','low':'1','high':'2'},'available':{'op':'le','low':'0'}},'must':'yes'}},[1,6,9]),
             '旧待核':({'business':{'numbers':{'inbound':{'op':'missing'}}}},[6,9]),
             '旧待核风险':({'mode':'资料待核','business':{'risk':'yes'}},[6,9])}
    d.layout_preferences['filters']={k:dict({'quick':'all'},**v) for k,(v,ids) in samples.items()}
    d.layout_preferences['filters'].update(旧失效={'quick':'removed-key'},过时选项={'facets':{'category':'不再提供'}})
    dump(run.root/'旧条件与独立预期.json',samples)
    def shown():return sorted(int(k[1]) for k in d.shown())
    for title,(_,ids) in samples.items():
        about_menu(run,d.condition_button,'采用 '+title)
        run.check('F21 '+title,ids,shown())
    run.shot('01-旧待核风险',d)
    apply(b,'sku','in','000001','000006',alias='货号')
    run.check('F21 旧条件继续生效',[6],shown())
    for item in ('旧失效','过时选项'):
        about_menu(run,d.condition_button,'采用 '+item)
        run.check('F21 '+item+'不扩大',[6],shown())
        run.check('F21 '+item+'显示原因',True,'未应用' in b.full_summary)
    run.shot('02-失效保留原视图',d)
    click(b.clear_button)
    run.check('F21 清掉组合仍保留旧待核',[6,9],shown())
    about_menu(run,d.condition_button,'清除全部筛选')
    run.check('F21 全部清除',list(range(1,11)),shown())
    p=field(b,'target_depth',alias='天数')
    run.check('U06 天数定位',True,p.spec.key=='target_depth')
    click(p.cancel_button)
    run.check('F21 未改签发',False,d.dirty)
    d.reject()



def timing(run):
    import hashlib
    from datetime import timedelta
    import scheduled_replenishment as sr
    from joined_filters_cases import timed
    win=run.win
    run.report.update(entry='定时工作台 → 全部运行 → 第二页 / 原运行号 → 打开原工作页 → 定时补货记录、门店明细',
                      sample='106 条已结束的隔离历史任务，各两店。最旧一条为甲店未取数，另外 105 条均为乙店未取数')
    repo=win.scheduled.repo
    repo.ensure()
    def stores(rev):
        return [dict(code='Q'+letter,name='测试门店'+letter,state=('PENDING' if (i==0)==rev else 'READY'),
                     message='本轮未取数' if (i==0)==rev else '隔离已完成') for i,letter in enumerate(('A','B'))]
    def digest():
        with repo.db() as db:
            return hashlib.sha256(repr([tuple(row) for row in db.execute('SELECT * FROM scheduled_runs ORDER BY rowid')]).encode()).hexdigest()
    fixed=repo.clock()-timedelta(days=130)
    with repo.db(True) as db:
        assert not db.execute('SELECT COUNT(*) FROM scheduled_runs').fetchone()[0]
        for i in range(106):
            r=repo._create(db,dict(name=f'历史计划{i:03}',enabled=False),f'case:{i}',fixed+timedelta(days=i),rid=f'{i+1:032x}')
            r.update(state='ENDED',stage='已结束',stores=stores(not i),viewed=True)
            repo._save(db,r,'本轮留痕')
    before=digest()
    run.nav('timed')
    run.wait(lambda:win.timed_workbench.window and win.timed_workbench.window.isVisible(),'进入定时工作台')
    d=win.timed_workbench.window
    show_tab(d.tabs,2)
    run.wait(lambda:len(d.collect_rows)==50,'初始最近50条')
    b=d.collect_filter
    def full():
        apply(b,column_key('状态'),'in',sr.STATES['ENDED'])
        settled(run,b)
    timed(run,'查全部已结束记录含完整结果',full)
    run.check('P10 先筛选后分页',[106,100],[len(d.collection_data),len(d.collect_rows)])
    run.shot('01-历史106条',d)
    click(d.collection_next)
    run.check('P10 第2页',6,len(d.collect_rows))
    run.shot('02-第2页',d)
    rid=f'{1:032x}'
    apply(b,'run_id','in',rid)
    settled(run,b)
    run.check('P10 原运行号定位',[rid],[r[4] for r in d.collect_rows])
    select_cell(d.collect_runs,d.collect_runs.model().index(0,0))
    click(find(d,'打开原工作页',text=True))
    run.wait(lambda:win.scheduled.dialog and win.scheduled.dialog.isVisible(),'打开原记录')
    q=win.scheduled.dialog
    run.wait(lambda:not q.worker and q.current==rid and q.runs.currentRow()>=0,'按原号回到记录')
    run.check('P10 不回退到第一条',rid,q.selected()['id'])
    run.shot('03-只读定位原号',q)
    enter(q.query,'')
    click(find(q,'查询',text=True))
    run.wait(lambda:not q.worker and q.total==106,'全部记录')
    apply(q.joined,'code','in','QA')
    settled(run,q.joined)
    apply(q.joined,'shop_state','in','等待')
    settled(run,q.joined)
    run.wait(lambda:not q.worker,'查询门店结束')
    run.check('P10 仅待取数的QA，禁止串店',[1,rid],[q.total,q.records[0]['id']])
    select_cell(q.runs,q.runs.model().index(0,0))
    apply(q.stores_filter,column_key('门店'),'phrase','门店B')
    run.check('P10 只看已完成门店',[1],[i for i in range(2) if not q.stores.isRowHidden(i)])
    run.shot('04-同一店同时判断',q)
    run.check('P10 筛选未重跑未改状态',before,digest())
    run.check('P10 未误选重试门店',[],sorted(q.checked_stores))
    QTest.keyClick(q,Qt.Key_Escape)
    QTest.keyClick(d,Qt.Key_Escape)



def parameters(run):
    from parameter_maintenance_ui import PatchDialog
    win=run.win
    run.report.update(entry='补货策略中心 → 门店策略 → 更多操作 / 设置所选门店补货参数 → 参数查询与取消',
                      sample='隔离 10 家店，选择最前两家，再查另一家，勾 1 项参数后切换显示范围')
    old=win.work_repository.stores()
    run.nav('parameters')
    v=win.configuration_scenes['parameters'].tabs.views['门店策略']
    run.wait(lambda:len(v.board.model.keys)==10,'门店默认参数载入')
    b=v.joined
    code=column_key('门店编码')
    apply(b,code,'in','QA87001','QA87002')
    apply(b,column_key('主仓'),'in','河北仓')
    run.check('P24 门店和主仓同时命中',['QA87001','QA87002'],sorted(v.board.model.keys))
    about_menu(run,find(v.board,'选择',text=True),'勾选筛选结果')
    apply(b,code,'in','QA87003')
    run.check('P24 已勾两店与命中1店不同',[['QA87003'],['QA87001','QA87002']],[list(v.board.model.keys),sorted(v.selected())])
    run.shot('01-门店查找与已有勾选')
    def edit(d):
        run.check('P24 按原勾选2店进入',['QA87001','QA87002'],sorted(d.configs))
        first,second=d.fields[:2]
        caption=[d.table.item(i,1).text() for i in range(2)]
        def select(name):
            apply(d.joined,column_key('参数'),'is',name)
            return [i for i in range(len(d.fields)) if not d.table.isRowHidden(i)]
        run.check('P24 只查参数一',[0],select(caption[0]))
        check=d.controls[first][0]
        from PySide6.QtCore import QPoint
        click(check,QPoint(8,check.height()//2))
        run.check('P24 只查参数二',[1],select(caption[1]))
        run.check('P24 筛外修改勾选保留',[True,False],[d.controls[f][0].isChecked() for f in [first,second]])
        run.shot('02-参数窗口仅看第二项',d)
        click(d.joined.clear_button)
        run.check('P24 恢复全量原选项不变',True,check.isChecked() and all(not d.table.isRowHidden(i) for i in range(len(d.fields))))
        click(find(d,'取消',text=True))
    def launch():about_menu(run,find(v.board,'更多操作',text=True),'设置所选门店补货参数')
    # The popup action executes a modal dialog synchronously.
    run.modal(launch,edit,match=lambda d:isinstance(d,PatchDialog))
    run.check('P24 原配置零变更',True,win.work_repository.stores()==old)
    click(find(v,'清空筛选',text=True))
    run.check('P24 清空原筛选及组合',[10,2],[len(v.board.model.keys),len(v.selected())])
    run.shot('03-取消无修改')



def opening(run):
    from PySide6.QtWidgets import QApplication
    from special_ui import Desk
    import special_plans as sp
    import hashlib
    from decimal import Decimal
    win=run.win
    path=win.work_repository.path
    raw=json.loads((run.root/'inputs/opening.json').read_bytes())
    run.report.update(entry='新店开业 → 目标与本轮分配 → 预览本轮 → 确认本轮分配 → 子单与付款',
         sample='隔离A店 1650款，前1605款可配，44款零库存、1款禁用。每包800款，只做本地分配')
    sp.set_enabled(path,'opening',True)
    key=sp.publish(path,raw,'隔离夹具')
    run.nav('opening')
    def dlg():return next((w for w in QApplication.topLevelWidgets() if isinstance(w,Desk) and w.kind=='opening' and w.isVisible()),None)
    run.wait(dlg,'新店开业窗口')
    d=dlg()
    run.check('P05 载入原单与默认首屏',[key,1650,200],[d.key(),len(d.preview_rows),len(d.page_rows)])
    b=d.preview_filters.active
    run.shot('01-开业全量',d)
    click(d.preview_next)
    run.check('P05 第201行可达','000201',d.page_rows[0]['sku'])
    apply(b,column_key('SKU'),'in','001605','001606','001650')
    run.check('P05 筛到原末页',['001605','001606','001650'],[r['sku'] for r in d.page_rows])
    run.shot('02-三款来自末页',d)
    click(d.preview_button)
    run.log(d.status.text())
    run.check('P05 开业完整预览',True,bool(d.view))
    def fingerprint():
        return hashlib.sha256(json.dumps(d.view,default=str,sort_keys=True).encode()).hexdigest()
    proof=fingerprint()
    run.check('P05 提示仍可核对',[1,0,0],[int(Decimal(r['quantity'])) for r in d.page_rows])
    apply(b,column_key('本轮'),'gt','0')
    run.check('P05 只有一款本轮有量',['001605'],[r['sku'] for r in d.page_rows])
    run.check('P05 完整预览不被缩小',proof,fingerprint())
    run.check('P05 全量三包',[800,800,5],[len(p['items']) for p in d.view['view']['packets']])
    run.shot('03-显示一款仍为三包',d)
    def confirm(q):
        run.check('P05 明示全量3包',True,'3 张仓单' in q.text())
        run.shot('04-按完整预览办理',q)
        click(q.button(QMessageBox.Yes))
    run.modal(lambda:click(d.claim_button),confirm,match=lambda q:isinstance(q,QMessageBox))
    run.wait(lambda:d.claim_worker is None,'本地分配完成',60)
    run.log(d.status.text())
    actual=sorted(x['sku'] for pack in d.packages for x in pack['items'])
    expected=[f'{i:06}' for i in range(1,1606)]
    dump(run.root/'开业逐包逐款.json',dict(packets=[(p['number'],[r['sku'] for r in p['items']]) for p in d.packages],
                                        expected=expected,actual=actual,sha=proof))
    run.check('P05 本地分配逐款无差异',True,actual==expected)
    show_tab(d.tabs,1)
    apply(d.package_filter,'count','lt','800')
    run.check('P05 子单只看尾包',[2],[i for i in range(d.orders.rowCount()) if not d.orders.isRowHidden(i)])
    select_cell(d.orders,d.orders.model().index(2,2))
    run.check('P05 选择指向原包',d.packages[-1]['number'],d.selected()['number'])
    run.shot('05-原尾包',d)
    click(d.package_filter.clear_button)
    run.check('P05 恢复三包',3,sum(not d.orders.isRowHidden(i) for i in range(d.orders.rowCount())))
    QTest.keyClick(d,Qt.Key_Escape)



def policydesk(run):
    from openpyxl import load_workbook
    from decimal import Decimal
    import special_plans as sp
    import policy_execution
    run.report.update(entry='政策订单 → 政策总览 → 政策目标（筛选及全部导出）→ 分配与差额 → 轮次与仓单 → 采购与实收',
        sample='隔离A/B两店，2×3个逐款目标，2条持有下限；先核无签发，另在只读查询入口注入三张原仓单、同一PO关联两张，第三张未关联')
    path=run.win.work_repository.path
    sp.set_enabled(path,'policy',True)
    raw=json.loads((run.root/'inputs/fair.json').read_bytes())
    lines=[dict(store=s,sku=sku,id=s+'-'+sku,target=str(q),goal_type='新增数量' if q!=19 else '持有下限')
           for s in 'AB' for sku,q in [('FAIR',10),('000001',19),('000002',9)]]
    raw.update(title='年末组装',stores=['A','B'],lines=lines,mode=sp.LINE_PLAN,execution='daily')
    key=sp.publish(path,raw,'隔离夹具')
    run.nav('policy')
    d=run.win.policy_workspace
    w=d.workspace
    def frozen():
        with sp.connection(path) as db:return sp.read(db,key)
    origin=frozen()
    run.wait(lambda:len(d.pending_rows)==1,'已载入逐店计划')
    b=d.overview_filters.active
    apply(b,column_key('门店数'),'ge','2')
    apply(b,column_key('政策 · 版本'),'words','年末')
    run.check('P07 总览同一计划',key,d.pending_rows[0][0][0])
    run.shot('01-政策总览')
    click(w.nav[1])
    run.check('P07 全版六个目标',6,len(w.visible_target_keys))
    apply(w.target_joined,'quantity','gt','10')
    run.check('P07 两个有量目标',[('A','000001'),('B','000001')],sorted(w.visible_target_keys))
    apply(w.target_joined,column_key('目标类型'),'in','持有下限')
    run.shot('02-仅看两项')
    for caption in ['导出筛选目标','导出全部目标']:
        f=run.root/(caption+'.xlsx')
        with patch.object(QFileDialog,'getSaveFileName',return_value=(str(f),'')):
            click(find(w.target_page,caption,text=True))
        run.wait(f.exists,'目标导出')
        wb=load_workbook(f,read_only=True)
        try:rows=sorted((r[2],r[4],int(r[7])) for r in list(wb.active.values)[1:])
        finally:wb.close()
        run.check('P07 '+caption,sorted((r['store'],r['sku'],int(r['target'])) for r in lines
                       if '全部' in caption or r['target']=='19'),rows)
    click(w.nav[2])
    b=d.preview_filters.active
    apply(b,column_key('还差多少'),'eq','0')
    run.check('P07 未签发的差额不按0',0,len(d.page_rows))
    run.shot('03-未计算差额')
    click(b.clear_button)
    apply(b,column_key('还差多少'),'missing')
    run.check('P07 六条待计算',6,len(d.page_rows))
    apply(b,column_key('目标量'),'le','10')
    run.check('P07 其中四条为新增',4,len(d.page_rows))
    run.shot('04-待核四条')
    orders=[dict(number='BH-QA-'+str(i),wave='第1轮',warehouse='河北仓' if i==3 else '山东仓',
            day='2026-12-14',store='A',versions={1},quantity=Decimal(i),state='待关联 PO' if i==3 else '分配完毕',
            stage='签发' if i==3 else '已关联 PO',po='' if i==3 else 'PO-QA-01',daily=True) for i in (1,2,3)]
    purchases=[dict(r,purchase=r['quantity'] if r['po'] else None,received=None,gap=None,platform='待提交' if r['po'] else '—',
                  receipt_status='待收货') for r in orders]
    with patch.object(policy_execution,'load',return_value=(orders,purchases,[])):
        click(w.nav[3])
        run.check('P07 原单三张',3,len(w.shown_orders))
        apply(w.order_joined,'quantity','ge','2')
        run.check('P07 两张原单',['BH-QA-2','BH-QA-3'],[r['number'] for r in w.shown_orders])
        run.shot('05-原仓单')
        click(w.nav[4])
        apply(w.po_joined,column_key('采购单号'),'in','PO-QA-01')
        apply(w.po_joined,'purchase','ge','1')
        click(w.po_joined.logic)
        run.check('F19 两个条件重叠仍只有两条明细',['BH-QA-1','BH-QA-2'],[r['number'] for r in w.shown_purchases])
        run.check('F19 只算一张采购单','1 张',w.purchased.values['有效关联 PO'].text())
        run.check('F19 采购共三件',True,w.purchased.values['已核采购数量'].text().strip() in ('3','3 件'))
        run.shot('06-同一PO')
        click(w.nav[1])
        run.check('P07 返回保持两项目标',2,len(w.visible_target_keys))
    run.check('P07 查阅未改原目标',True,origin==frozen())


def jobs(run):
    from production_tasks import Item
    center=run.win.production_tasks
    run.report.update(entry='底栏后台状态 → 后台作业中心 → 状态、范围、执行用时 → 清除',
                      sample='4 笔隔离任务，山东与河北各有一笔完成、一笔待核。无实际调度。')
    injected=[]
    for idx,(name,scope,state) in enumerate((('查回原单','山东仓','REVIEW'),('等待到货','河北仓','COMPLETE'),
                                        ('检查采购','山东仓','COMPLETE'),('准备补货','河北仓','REVIEW'))):
        injected.append(Item('J'+str(idx),name,scope,lambda:errors.append(idx),None,None,
                             frozenset(),0,state=state,message='隔离演练'))
    errors=[]
    center.items.extend(injected)
    try:
        click(run.win.browser_status.background)
        w=center.window
        run.wait(lambda: w and w.isVisible(),'后台作业中心')
        bar=w.joined
        def keys():return [r.id for r in w.rows if r in injected]
        select_cell(w.table,w.model.index(w.rows.index(injected[2]),0))
        run.check('P24 先选山东已完成','J2',w.item().id)
        apply(bar,'state','in','待人工处理')
        pause(430)
        run.check('P24 状态两条',['J0','J3'],keys())
        run.check('P24 原任务移出不自动选另一笔',None,w.item())
        run.check('P24 不可操作其他任务',[False]*3,[b.isEnabled() for b in (w.open_btn,w.recover_btn,w.stop_btn)])
        apply(bar,'scope','phrase','河北')
        run.check('P24 范围与状态交集',['J3'],keys())
        run.shot('01-任务过滤与选中保护',w)
        click(bar.logic)
        run.check('P24 范围与状态并集',['J0','J1','J3'],keys())
        pick(w.filter,'COMPLETE')
        run.check('P24 上方固定状态先约束',['J1'],keys())
        pick(w.filter,'')
        click(bar.clear_button)
        pause(375)
        run.check('P24 原记录回到原任务','J2',w.item().id)
        apply(bar,'duration','eq','0')
        run.check('P24 未计时不当作0秒',[],keys())
        click(bar.clear_button)
        apply(bar,'duration','missing')
        run.check('P24 未计时4条待核',['J0','J1','J2','J3'],keys())
        run.shot('02-未计时单独查',w)
        run.check('P24 未打开或重跑任务',[],errors)
        click(find(w,'收起',text=True))
    finally:
        center.items[:]=[r for r in center.items if r not in injected]


def compare(run):
    import lifecycle_comparison as service
    from openpyxl import load_workbook
    run.report['entry']='订单跟踪 → 全部订单 → 仓与异常待核 → 导出 → 导出订单级对比 → 跨页当前范围'
    before=signed_cases(run,n=4)
    p=order_listing(run)
    bar=p.joined
    center=run.win.production_tasks
    allset={(f'QA{i:02}',w) for i in range(1,5) for w in ('山东仓','河北仓')}
    original=list(p.records)
    def pairs():return {(h['store'],h['warehouse']) for h in p.records}
    def check(name,expected):
        settled(run,bar)
        run.check(name,expected,pairs())
    apply(bar,'warehouse','in','山东仓','河北仓')
    check('F01 两仓包含8单',allset)
    apply(bar,'attention','yes')
    check('F01 两仓再与异常待核求交，正常单不应误入',set())
    run.shot('02-两仓与异常待核')
    click(bar.clear_button)
    check('F01 清除恢复8单',allset)
    apply(bar,'warehouse','in','山东仓')
    target={(s,w) for s,w in allset if w=='山东仓'}
    check('P12 导出前4单',target)
    prior=service.all_heads
    records=[]
    def export(name,bad=False):
        path=run.root/'exports'/(name+'.xlsx')
        def swap(*a,**kw):
            rows=prior(*a,**kw)
            records.append([h['number'] for h in rows])
            if bad:
                rows[-1]=next(h for h in original if h['warehouse']=='河北仓')
                records.append([h['number'] for h in rows])
            return rows
        def accept(d):
            run.check(name+' 选择范围','filtered',d.scope.currentData())
            run.shot(name+'-全量范围',d)
            click(find(d,'选择保存位置并导出',text=True))
        old=set(center.items)
        with patch.object(service,'all_heads',swap), patch('export_locations.save_file',return_value=(str(path),'')):
            run.modal(lambda:about_menu(run,find(p,'导出',text=True),'导出订单级对比'),accept,
                      match=lambda d:d.objectName()=='lifecycleComparisonScope')
            def item():
                return next((r for r in center.items if r not in old and '订单级' in r.title),None)
            run.wait(lambda:item() and item().state in ('REVIEW','FAILED','COMPLETE'),'对比文件生成')
            run.log(name+' '+item().message)
            run.check(name+' 后台状态','FAILED' if bad else 'COMPLETE',item().state)
            run.check(name+' 文件存在',not bad,path.exists())
            if bad:
                run.check('P12 同数异单给出核对提示',True,'仓单' in item().message and '变化' in item().message)
                click(run.win.browser_status.background)
                w=center.window
                select_cell(w.table,w.model.index(w.rows.index(item()),0))
                run.shot('04-相同张数换单已拦截',w)
                click(find(w,'收起',text=True))
        return path
    export('03-同数换单',True)
    path=export('05-原范围导出')
    dump(run.root/'对比导出原始序列.json',records)
    wb=load_workbook(path,read_only=True,data_only=True)
    try:
        rows=[row for row in wb['订单级对比'].values if row[1] and str(row[1]).startswith('QA')]
        run.check('P12 Excel按门店仓精确一致',sorted(target), sorted((row[1],row[3]) for row in rows))
        scope=next(row[1] for row in wb['统计口径'].values if row[0]=='范围')
        run.check('P12 导出包含生效组合',True,'组合筛选' in scope and '山东仓' in scope)
    finally:
        wb.close()
    run.check('P12 签发与履约记录未变',before,signed_proof(run))


def legacy(run):
    import special_plans as sp
    import hashlib
    from policy_editor_ui import PolicyEditor
    path=run.win.work_repository.path
    sp.set_enabled(path,'policy',True)
    kind=run.mode.removeprefix('legacy')
    raw=json.loads((run.root/f'inputs/{kind}.json').read_bytes())
    raw['policy_editor']=True
    key=sp.publish(path,raw,'隔离历史样本')
    run.report.update(entry='政策订单 → 既有独立政策 → 修订政策（取消） → 分配与差额 → 计算或继续本轮',
        sample='旧版已发布独立政策 · '+raw['title']+' · 原始行见 inputs/'+kind+'.json。只查旧轮次，不发布、不分配。')
    def snapshot():
        with sp.connection(path) as db:
            return [sp.read(db,key),db.execute('SELECT count(*) FROM special_runs WHERE plan=?',(key,)).fetchone()[0]]
    before=snapshot()
    run.nav('policy')
    d=run.win.policy_workspace
    run.wait(lambda:len(d.pending_rows)==1 and d.revise_button.isEnabled(),'载入原政策')
    run.check('P08 以旧任务进入',key,d.key())
    run.shot('01-既有独立政策')
    def edit(e):
        run.check('P08 原版本编辑入口',True,isinstance(e,PolicyEditor))
        click(e.forward)
        stores=e.store_picker
        chosen=set(stores.checked)
        apply(stores.joined,column_key('门店编码'),'in','A')
        run.check('P08 旧政策选店仅看A',['A'],list(stores.matches))
        run.check('P08 原选店不被缩小',chosen,set(stores.checked))
        run.shot('02-选店定位',e)
        click(e.forward)
        goods=e.product_picker
        old=set(goods.checked)
        sku='FAIR' if kind=='fair' else 'K1'
        apply(goods.joined,column_key('编码'),'in',sku)
        run.check('P08 定位旧商品',[sku],list(goods.matches))
        run.check('P08 保留旧选品',old,set(goods.checked))
        run.shot('03-选品定位',e)
        QTest.keyClick(e,Qt.Key_Escape)
    run.modal(lambda:click(d.revise_button),edit,match=lambda x:isinstance(x,PolicyEditor))
    run.check('P08 取消不改目标与历史',before,snapshot())
    click(d.workspace.nav[2])
    run.log('计算入口 '+d.preview_button.text()+' '+d.status.text())
    click(d.preview_button)
    run.log('计算结果 '+d.status.text())
    run.check('P08 旧政策算出本轮',True,bool(d.view))
    rows=d.view['view']['rows']
    run.check('P08 原门店范围',set('ABC' if kind=='fair' else 'AB'),{row['store'] for row in rows})
    if kind=='fair':
        run.check('P08 三店库存分配规则不变',['3','2','2'],[row['quantity'] for row in rows])
    else:
        run.check('P08 仅原来两店各4款',8,len(rows))
    def stamp():
        return hashlib.sha256(json.dumps(d.view,sort_keys=True,default=str).encode()).hexdigest()
    digest=stamp()
    b=d.preview_filters.active
    run.log('核对列 '+str([(f.key,f.title) for f in b.fields]))
    run.shot('04-旧政策完整预览')
    k=next(f for f in b.fields if '门店' in f.title)
    sample=next(v for v in b.values(k.key) if 'A' in v) if k.kind=='enum' else 'A'
    apply(b,k.key,'in' if k.kind in ('code','enum') else 'phrase',sample)
    run.check('P08 按店核对仅A',{'A'},{r['store'] for r in d.page_rows})
    run.check('P08 完整预览不变',digest,stamp())
    run.shot('05-仅看A仍按原范围')
    click(b.clear_button)
    run.check('P08 清除定位',len(rows),len(d.page_rows))
    run.check('P08 无多余正式轮次',before,snapshot())


def corrections(run):
    from openpyxl import Workbook
    from product_strategies_smoke import example,stores,WAREHOUSES
    from policy_workbench_editor import PolicyWorkbenchEditor
    from PySide6.QtWidgets import QApplication
    run.report.update(entry='政策订单 → 新建政策 → 导入／模板 → 导入逐店目标 → 核对导入范围',
         sample='2店2款、目标共5行，含一条重复与一条负值。不确认发布。')
    win=run.win
    stores(win,2)
    for wh in WAREHOUSES:
        data=example(wh,win.job_day,10)
        win.catalog_repository.save(data)
        win.current_warehouse_adopted(data)
    wb=Workbook()
    ws=wb.active
    ws.append(['门店编码','商品编码','目标类型','目标数量','供货仓'])
    for i,sku,q in [(1,1,11),(2,1,12),(1,2,3),(1,2,3),(2,2,-3)]:
        ws.append([f'QA{i:02}',f'{sku:06}','新增数量',q,WAREHOUSES[0]])
    path=run.root/'待核目标.xlsx'
    wb.save(path)
    run.nav('policy')
    desk=win.policy_workspace
    run.wait(lambda:desk.new_button.isEnabled(),'新建可用')
    click(desk.new_button)
    def source():
        return next((w for w in QApplication.topLevelWidgets() if w.isVisible() and isinstance(w,PolicyWorkbenchEditor)),None)
    run.wait(source,'目标配置')
    e=source()
    enter(e.name,'导入核对实测')
    def review(q):
        bar=q.import_query
        grid=q.table
        def visible():return [i+2 for i in range(grid.rowCount()) if not grid.isRowHidden(i)]
        def checked():return [i+2 for i in range(grid.rowCount()) if grid.item(i,0).checkState()==Qt.Checked]
        run.log(str([(r['source_row'],r.get('error'),r.get('duplicate')) for r in q.rows]))
        run.check('P08 原表5行',[2,3,4,5,6],visible())
        run.check('P08 初始只选有效行',[2,3,4],checked())
        run.shot('01-旧有效与待核行',q)
        apply(bar,column_key('原因'),'phrase','重复')
        run.check('P08 重复行可定位',[5],visible())
        apply(bar,column_key('目标数量'),'gt','5')
        run.check('P08 重复与大于5',[],visible())
        click(bar.logic)
        run.check('P08 重复或大于5',[2,3,5],visible())
        run.check('P08 仍保留原选定行含筛选外第4行',[2,3,4],checked())
        run.shot('02-三行定位保留原选项',q)
        click(find(q,'加入所选行',text=True))
    with patch.object(QFileDialog,'getOpenFileName',return_value=(str(path),'Excel')):
        run.modal(lambda:about_menu(run,find(e,'导入／模板',text=True),'导入逐店目标'),
                  review,match=lambda x:x.windowTitle()=='核对导入范围')
    run.check('P08 实际三组未纳入错误行',sorted([('QA01','000001'),('QA02','000001'),('QA01','000002')]),sorted(e.details))
    run.shot('03-仅加入三组',e)
    chosen=set(e.store_picker.checked)
    def inspect_stores(dialog):
        picker=dialog.picker
        apply(picker.joined,'city','in','临沂市')
        run.check('P07 门店小窗按城市命中原两店',{'QA01','QA02'},set(picker.matches))
        apply(picker.joined,column_key('门店编码'),'in','QA01')
        run.check('P07 按门店求交', ['QA01'],picker.matches)
        click(picker.joined.logic)
        run.check('P07 改任一仍保留两店',{'QA01','QA02'},set(picker.matches))
        picker.search.setFocus()
        QTest.keyClicks(picker.search,'QA02')
        run.check('P07 关键词尚未处理时不允许勾选旧全集',False,picker.all_matches.isEnabled())
        run.wait(lambda:not picker.timer.isActive(),'门店搜索完成')
        run.check('P07 关键词不因或分支被绕开',['QA02'],picker.matches)
        run.check('P07 保留筛选外勾选',chosen,set(picker.checked))
        run.shot('04-选店条件与已选分开',dialog)
        click(find(dialog,'取消',text=True))
    run.modal(lambda:click(find(e,'选择门店',text=True)),inspect_stores,match=lambda d:d.windowTitle()=='选择门店')
    run.check('P07 取消选店不改执行门店',chosen,set(e.store_picker.checked))
    run.check('P07 取消选店仍有三条有效目标',3,len(e.details))


def dashboard(run):
    from openpyxl import load_workbook
    from workflow_analysis import NAMES
    run.report['entry']='经营分析与报表 → 全流程与漏斗率趋势 → 商品明细 → 本视角导出'
    before=signed_cases(run,n=4)
    run.nav('analytics')
    page=run.win.analytics
    flow=page.workflow
    click(page.query_btn)
    run.wait(lambda:page.report is not None and not page.worker,'经营分析完成')
    show_tab(page.tabs,page.tabs.indexOf(flow))
    run.wait(lambda:flow.report is not None and not page.worker,'趋势完成')
    show_tab(flow.visual_tabs,2)
    run.check('P18 4店各24款',96,flow.details.rowCount())
    run.shot('01-96条')
    apply(flow.joined,'warehouse','in','河北仓')
    apply(flow.joined,'sku','in','000013','000014','000003')
    def keys():
        return sorted((flow.details.item(i,1).text(),flow.details.item(i,4).text())
                        for i in range(flow.details.rowCount()))
    expected=sorted((f'QA{n:02}',f'{i:06}') for n in range(1,5) for i in (13,14))
    run.check('P18 只看河北两款8条',expected,keys())
    run.check('P18 订单4笔',True,'4单' in flow.note.text())
    run.shot('02-河北8条')
    click(find(flow,'导出本视角',text=True))
    run.wait(lambda:not page.worker,'导出趋势完成')
    run.log(page.note.text())
    f=list((run.root/'exports').glob('*.xlsx'))
    run.check('P18 文件一份',1,len(f))
    wb=load_workbook(f[0],read_only=True,data_only=True)
    try:
        run.log('导出标签 '+str(wb.sheetnames))
        row=next(r for r in wb['漏斗总览'].values if r[0]==NAMES['signed'])
        run.check('P18 漏斗汇总签发量、款数与有效行',[176,2,8],[row[1],row[2],row[4]])
    finally:wb.close()
    click(flow.joined.clear_button)
    run.check('P18 清除趋势筛选',96,flow.details.rowCount())
    run.check('P18 签发数据未改',before,signed_proof(run))


def structure(run):
    from openpyxl import load_workbook
    run.report['entry']='经营分析与报表 → 货盘结构 → 查询货盘 → 双击门店轮次 → 现货数量与商品编码 → 导出查询范围及全部商品明细'
    before=signed_cases(run,n=4)
    run.nav('analytics')
    w=run.win.inventory
    show_tab(run.win.tracking_tabs,run.win.tracking_tabs.indexOf(w))
    click(w.query_btn)
    def ready():
        run.wait(lambda:not w.worker,'货盘读取')
        run.log(w.note.text())
        if not w._success:raise AssertionError(w.note.text())
    ready()
    run.check('P18 保留四店逐轮',4,w.model.rowCount())
    run.shot('01-大盘')
    idx=w.model.index(0,0)
    v=w.table
    select_cell(v,idx)
    QTest.mouseDClick(v.viewport(),Qt.LeftButton,Qt.NoModifier,v.visualRect(idx).center())
    pause(60)
    ready()
    run.check('P18 原轮次24款',24,len(w.details))
    run.shot('02-逐轮明细')
    base=w.cards.text()
    apply(w.joined,column_key('现货数量'),'eq','0')
    run.check('P18 现货0',12,len(w.filtered))
    apply(w.joined,column_key('商品编码'),'in','000001','000002','000003')
    run.check('P18 0库存交集',['000001','000003'],sorted(r['sku'] for r in w.filtered))
    run.check('P18 大盘金额未因定位而变',base,w.cards.text())
    run.shot('03-仅看2款')
    target=run.root/'exports/全轮次.xlsx'
    with patch('export_locations.save_file',return_value=(str(target),'')):
        click(w.detail_btn)
        ready()
    wb=load_workbook(target,read_only=True,data_only=True)
    try:
        got=sorted((r[0],r[3]) for r in wb['商品与变化明细'].values if str(r[0]).startswith('QA'))
        run.check('P18 完整四轮96项逐键',sorted((f'QA{i:02}',f'{k:06}') for i in range(1,5) for k in range(1,25)),got)
    finally:wb.close()
    click(w.joined.clear_button)
    run.check('P18 清除后选中轮次24款',24,len(w.filtered))
    run.check('P18 原签发与订单未改',before,signed_proof(run))


def reopen(run):
    run.report['entry']='重新启动工作台 → 商品目录 → 上一次保存的快捷视图 → 点击恢复'
    data=json.loads((run.root/'fixture.json').read_bytes())
    run.check('U09 独立进程',True,data['parent_pid']!=run.report['pid'])
    page=catalog_seed(run,12)
    bar=page.joined
    run.check('U09 启动时无自动筛选',12,len(page.keys))
    run.check('U09 已存视图可见',True,bar.direct.isVisible())
    run.shot('01-新资料12款')
    click(bar.direct)
    settled(run,bar)
    run.wait(lambda:not page.query_pending,'当前仓档读取')
    run.check('U09 重开时重新计算',[1,9],sorted(int(key) for key in page.keys))
    run.check('U09 清单不含旧勾选',False,'checked' in bar.pref['views'][bar.pref['direct']])
    run.shot('02-上版存下的条件重新命中两款')


def journal(run):
    from openpyxl import load_workbook
    from jst_ui import Logs
    from work_repository import now
    run.report['entry']='订单跟踪 → 全部订单 → 作业 → 批次作业日志 → 条件组合与导出'
    baseline=signed_cases(run,4)
    run.report['sample']='4 店，120 条生命周期日志，每仓 60 条，20 条山东待复核、40 条山东已处理，另有 30 条河北待复核'
    items={}
    path=run.win.work_repository.path
    with closing(run.win.work_repository.connect()) as db,db:
        if db.execute('SELECT COUNT(*) FROM lifecycle_events').fetchone()[0]:raise ValueError('验收需空的日志区')
        for i in range(120):
            wh='山东仓' if i<60 else '河北仓'
            action='待复核' if (i%3==0 if i<60 else i%2==0) else '已处理'
            key=f'lifecycle_events:{i+1}'
            db.execute('INSERT INTO lifecycle_events(id,at,oid,revision,warehouse,action,detail) VALUES(?,?,?,?,?,?,?)',
                       (i+1,now(),'joined-%03d'%(i%4),1,wh,action,json.dumps({'test':str(i+1)})))
            items[key]=(f'QA{i%4+1:02}',wh,action)
    p=order_listing(run)
    def visit(d):
        run.wait(lambda:d.snapshot,'日志首次查询')
        bar=d.joined
        run.check('P11 日期内全部日志与首页',[120,0,50],[d.count,d.page,len(d.records)])
        run.shot('02-批次日志',d)
        apply(bar,'warehouse','in','山东仓')
        run.check('P11 原 60 条，第一页 50 条',[60,0,50],[d.count,d.page,len(d.records)])
        sd={k for k,v in items.items() if v[1]=='山东仓'}
        first={v['id'] for v in d.records}
        click(d.next)
        run.check('P11 跨页 50 + 10 逐键',sd,first|{v['id'] for v in d.records})
        run.check('P11 末页十条',[1,10],[d.page,len(d.records)])
        run.shot('03-末页10条',d)
        apply(bar,'action','phrase','待复核')
        need={k for k,v in items.items() if v[1]=='山东仓' and v[2]=='待复核'}
        run.check('F06 日志山东且待复核20条',need,{v['id'] for v in d.records})
        run.shot('04-交集待复核',d)
        click(bar.logic)
        hit=sd|{k for k,v in items.items() if v[2]=='待复核'}
        run.check('F06 交集改为并集90条',[90,50],[d.count,len(d.records)])
        run.shot('05-山东或待复核',d)
        file=run.root/'exports'/'批次日志.xlsx'
        with patch('export_locations.save_file',return_value=(str(file),'')):
            click(d.export_button)
        with closing(load_workbook(file,read_only=True)) as book:
            exported=list(book.active.values)[1:]
        run.check('P11 当前页50导出全量90条含重复店仓动作',sorted(items[k] for k in hit),
                  sorted((v[2],v[3],v[6]) for v in exported))
        enter(d.search,'QA01')
        run.check('P11 改关键词未查禁止沿旧名单导出',False,d.export_button.isEnabled())
        click(find(d,'查询',text=True))
        run.check('P11 关键词约束所有分支',{k for k in hit if items[k][0]=='QA01'},{v['id'] for v in d.records})
        run.shot('06-原关键词与两组',d)
        stale=run.root/'exports'/'替换日志不应导出.xlsx'
        with closing(run.win.work_repository.connect()) as db,db:
            db.execute('UPDATE lifecycle_events SET action=? WHERE id=1',('变化后',))
        notices=[]
        with patch('export_locations.save_file',return_value=(str(stale),'')),patch('jst_ui.warn',lambda _,err:notices.append(str(err))):
            click(d.export_button)
        run.check('P11 同数变化提示重查',True,any('日志已变化' in v for v in notices))
        run.check('P11 拦住旧批次导出',False,stale.exists())
        run.log('同数变化 '+str(notices))
        QTest.keyClick(d,Qt.Key.Key_Escape)
    run.modal(lambda:about_menu(run,find(p,'作业',text=True),'批次作业日志'),visit,
              match=lambda d:isinstance(d,Logs))
    run.check('F23 日志读取及导出不修改原单',baseline,signed_proof(run))
