"""Frozen local cases for the joined filter workspaces."""
from __future__ import annotations

import time
from PySide6.QtCore import Qt, QTimer, QPoint
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QDialog, QMenu, QListWidget, QLineEdit, QAbstractButton, QToolButton, QPushButton
from joined_filters_smoke import pause, click, choose, field, values, apply, enter, find, dump, pick


NAMES=('苹果汽水','奶油饼干','柠檬红茶','燕麦片','年糕','水果糖','锅巴','矿泉水','橙汁','混合坚果')
TAGS=('饮料,节庆','节庆','饮料','','节庆',None,'','饮料','饮料,节庆,新品','节庆,新品')
PAIRS=('饮料','节庆')


def catalog_seed(run,total=10):
    from product_strategies_smoke import example,stores,WAREHOUSES
    from warehouse_catalog import revision
    win=run.win
    stores(win,3)
    for wh in WAREHOUSES:
        value=example(wh,win.job_day,total)
        for i,(sku,item) in enumerate(value['items'].items(),1):
            item['商品条码']=str(6900000000000000000+i)
            item['商品单位']='瓶'
            if i<=10:
                item['商品名称']=NAMES[i-1]
                if TAGS[i-1] is None:item.pop('商品标签',None)
                else:item['商品标签']=TAGS[i-1]
            elif i==11:
                item['商品名称']='严禁跨仓拼接'
                item['商品标签']='饮料' if wh=='山东仓' else '节庆'
                item['基本售价']=8 if wh=='山东仓' else 3
            else:
                item['商品名称']=f'验收商品 {sku}'
                item['商品标签']='节庆,饮料' if i<=222 else '常规'
        value['revision']=revision(value['items'])
        win.catalog_repository.save(value)
        win.current_warehouse_adopted(value)
        run.log(f'{wh} {len(value["items"])} 款 {value["revision"]}')
    run.report['sample']=f'双仓各 {total} 款 · 商品编码保留六位 · 19 位条码'
    run.nav('product-catalog')
    browser=win.configuration_scenes['product-catalog'].browser
    run.wait(lambda:not browser.query_pending and len(browser.keys)==total,'读取两仓本机资料',120)
    return browser


def settled(run,bar):
    run.wait(lambda:not bar.session.pending,'等待最后一笔查询')
    if bar.session.error:raise AssertionError(bar.session.error)
    pause(55)


def catalog(run):
    b=catalog_seed(run)
    bar=b.joined
    run.report['entry']='基础管理 → 商品目录 → 添加筛选 / 组合筛选 / 表头'
    def verify(label,items,pending=()):
        settled(run,bar)
        run.wait(lambda:not b.query_pending,'商品查完')
        run.check(label,sorted(items),sorted(int(s) for s in b.keys))
        observed=bar.session.result
        run.check(label+' · 待核',sorted(pending),sorted(int(s) for s in observed.pending) if observed else [])
    run.shot('01-目录初始')
    run.check('目录两仓去重',10,len(b.keys))
    p=field(bar,'tags')
    values(p,'any',PAIRS)
    run.shot('02-勾选标签')
    click(p.apply_button)
    verify('F02 任一',[1,2,3,5,8,9,10],[6])
    run.shot('03-包含任一')
    apply(bar,'tags','all',*PAIRS)
    verify('F02 全部',[1,9],[6])
    run.shot('04-同时包含')
    apply(bar,'tags','exact',*PAIRS)
    verify('F04 恰好',[1],[6])
    apply(bar,'tags','exclude',*PAIRS)
    verify('F03 均不含',[4,7],[6])
    apply(bar,'tags','empty')
    verify('F03 明确无标签',[4,7],[6])
    apply(bar,'tags','missing')
    verify('F03 标签待核',[6])
    run.shot('05-仅待核')
    click(bar.clear_button)
    verify('F15 清除',range(1,11))
    apply(bar,'sku','in','000009','000001','000009',alias='货号')
    verify('F05 前导零去重',[1,9])
    apply(bar,'barcode','in','6900000000000000009','6900000000000000009')
    verify('F05 长条码精准',[9])
    run.shot('06-全等编码与长条码')
    click(bar.logic)
    verify('外层任一',[1,9])
    if bar.undo.isVisible():
        click(bar.undo)
        verify('撤销关系',[9])
    click(bar.clear_button)
    verify('清空编码',range(1,11))
    apply(bar,'name','some','苹果 饼干')
    verify('F05 多词任一',[1,2])
    apply(bar,'name','words','苹果 汽水')
    verify('F05 多词全含',[1])
    apply(bar,'name','phrase','奶油饼干')
    verify('F05 短语',[2])
    p=values(field(bar,'price'),'between',['8','3'])
    click(p.apply_button)
    run.check('F10 非法区间保留原集',[2],[int(k) for k in b.keys])
    run.check('非法输入未关闭',True,p.isVisible())
    run.shot('07-区间纠错')
    click(p.fold)
    run.check('收起保留草稿',True,bar.session.draft is not None)
    click(bar.builder)
    run.check('重开保留输入',['8','3'],[p.entry.text(),p.upper.text()])
    QTest.keyClick(p.upper,Qt.Key_Escape)
    pause(65)
    run.check('F15 Esc 取消',False,p.isVisible())
    run.check('取消保留正式条件',[2],[int(k) for k in b.keys])
    click(bar.clear_button)
    verify('再次清空',range(1,11))
    run.shot('08-已还原')


def consecutive_tags(run):
    """Click the original checkbox centres, not auto-relocated list items."""
    browser=catalog_seed(run,11)
    bar=browser.joined
    run.report['entry']='基础管理 → 商品目录 → 商品标签 → 连续勾选 → 切换关系 → 应用、撤销与清除'
    run.report['sample']='11 款两仓，06 缺标签，11 河北节庆、山东饮料'
    quick=next((b for b in bar.quick if b.key=='tags' and b.isVisible()),None)
    if quick:click(quick)
    else:field(bar,'tags')
    editor=bar.panel
    pause(330)
    viewport=editor.listing.viewport()
    def points():
        result={}
        for i in range(editor.listing.count()):
            item=editor.listing.item(i)
            point=editor.listing.visualItemRect(item).center()
            point.setX(10)
            loc=viewport.mapTo(run.win,point)
            result[item.text()]=[loc.x(),loc.y()]
        return result
    base=points()
    def log(label,expected):
        rows=[editor.listing.item(i) for i in range(editor.listing.count())]
        checked=sorted(it.text() for it in rows if it.checkState()==Qt.Checked)
        xy=points()
        record=dict(step=label,centres=xy,checked=checked,relation=editor.op.currentText(),
                    summary=bar.full_summary,legend=editor.legend.text(),feedback=editor.feedback.text(),
                    visible=len(browser.keys),panel=list(editor.geometry().getRect()),strip=bar.height())
        run.report.setdefault('tag_steps',[]).append(record)
        run.log(str(record))
        run.shot(label)
        run.check(label+' · 选项原位',base,xy)
        run.check(label+' · 实际勾选',sorted(expected),checked)
        run.check(label+' · 预览不改单',11,len(browser.keys))
    def tap(key):
        pos=viewport.mapFrom(run.win,QPoint(*base[key]))
        if (not viewport.visibleRegion().contains(pos)
                or run.win.childAt(QPoint(*base[key])) is not viewport):
            raise AssertionError('原候选位置被遮挡 '+key+' '+str(pos))
        QTest.mouseClick(viewport,Qt.LeftButton,Qt.NoModifier,pos)
        pause(32)
    log('01-展开',[])
    tap('节庆')
    log('02-首次',['节庆'])
    run.check('首次修改显示草稿',True,'草稿' in bar.full_summary)
    tap('饮料')
    pause(325)
    log('03-连续点',PAIRS)
    pick(editor.op,'all')
    pause(300)
    log('04-包含全部',PAIRS)
    tap('节庆')
    log('05-取消一项',['饮料'])
    tap('饮料')
    pause(300)
    log('06-全部取消',[])
    tap('节庆')
    tap('饮料')
    pick(editor.op,'any')
    pause(300)
    log('07-任一',PAIRS)
    run.layout('标签候选',bar.table,{'应用':editor.apply_button,'取消':editor.cancel_button})
    def result(label,keys,unknown):
        settled(run,bar)
        run.wait(lambda:not browser.query_pending,'等商品目录载入')
        got=bar.session.result
        run.check(label+' · 商品键',list(keys),sorted(int(k) for k in browser.keys))
        run.check(label+' · 待核',unknown,sorted(int(k) for k in got.pending) if got else [])
        run.shot(label)
    either=[1,2,3,5,8,9,10,11]
    click(editor.apply_button)
    result('08-应用任一',either,[6])
    panel=field(bar,'tags')
    pick(panel.op,'all')
    run.check('修改关系保留两值与原摘要',True,panel.chosen==set(PAIRS) and '包含任一' in bar.full_summary)
    click(panel.apply_button)
    result('09-应用全部',[1,9],[6])
    if bar.undo.isVisible():click(bar.undo)
    else:
        click(bar.views if bar.views.isVisible() else bar.more)
        menu('撤销上次条件')
    result('10-撤销关系',either,[6])
    click(bar.clear_button)
    result('11-清除',range(1,12),[])


def operate(run):
    if run.mode=='volume':
        from joined_volume_smoke import exercise
        return exercise(run)
    if run.mode=='taps':return consecutive_tags(run)
    if run.mode=='catalog':return catalog(run)
    if run.mode=='cross':return project_case(run)
    if run.mode=='daily':return daily(run)
    if run.mode=='strategy':return strategy(run)
    if run.mode=='all6':return strategy(run)
    if run.mode=='ledger':return ledger(run)
    if run.mode=='policy':return policy(run)
    if run.mode=='late':return late(run)
    if run.mode=='orders':return orders(run)
    if run.mode in ('analytics','analytics_missing'):return analytics(run)
    if run.mode=='stock':return stock(run)
    if run.mode=='stores':return stores_admission(run)
    if run.mode in ('journey','scheduled'):
        from joined_filters_route import journey
        return journey(run)
    if run.mode=='whole':return whole(run)
    if run.mode=='activity':return activity(run)
    from joined_more_cases import other
    return other(run)


def menu(*names):
    def current():return QApplication.activePopupWidget()
    for title in names:
        pause(55)
        menu=current()
        if not isinstance(menu,QMenu):raise AssertionError(f'没有打开菜单 {title}')
        act=next((a for a in menu.actions() if a.text().replace('&','')==title),None)
        if not act or not act.isEnabled():raise AssertionError('菜单不可用 '+title)
        if act.menu():
            menu.setActiveAction(act)
            QTest.keyClick(menu,Qt.Key_Right)
            pause(120)
        else:click(menu,menu.actionGeometry(act).center())


def node_action(editor,index,*path):
    nodes=[b for b in editor.body.findChildren(QAbstractButton,'joinedNodeMenu') if b.isVisible()]
    click(nodes[index])
    menu(*path)


def project_case(run):
    browser=catalog_seed(run,11)
    bar=browser.joined
    run.report['entry']='商品目录 → 快速字段 / 表头 → 组合筛选 → 作用范围、个人视图'
    run.report['sample']='11 款 · 000011 山东饮料售价 8、河北节庆售价 3'
    def verify(label,expected):
        settled(run,bar)
        run.wait(lambda:not browser.query_pending,'等待目录分仓核对')
        run.check(label,sorted(expected),sorted(int(s) for s in browser.keys))
    enter(browser.filters.search,'000011')
    run.wait(lambda:len(browser.keys)==1 and not browser.query_pending,'固定范围到跨仓反例')
    click(find(browser,'columnFilter_name',QToolButton))
    run.check('表头进入商品名称','name',bar.panel.spec.key)
    click(bar.panel.cancel_button)
    apply(bar,'tags','any','饮料')
    verify('标签单项',[11])
    apply(bar,'price','le','5')
    verify('F12 禁止拼接',[])
    run.shot('11-同仓不命中')
    click(bar.builder)
    panel=bar.panel
    node_action(panel,0,'作用范围','分别存在')
    run.shot('12-分别存在')
    click(panel.apply_button)
    verify('F12 明确分别存在',[11])
    click(bar.builder)
    node_action(panel,0,'作用范围','两仓各自满足')
    click(panel.apply_button)
    verify('F12 两仓不同时满足',[])
    click(bar.clear_button)
    verify('清除保留关键字',[11])
    apply(bar,'sku','in','000011','000009')
    verify('视图原范围',[11])
    def save(d):
        assert d.windowTitle()=='保存组合筛选'
        enter(d.findChild(QLineEdit),'QA-1109')
        click(next(b for b in d.findChildren(QPushButton) if b.isVisible() and b.isDefault()))
    def launch():
        click(bar.views if bar.views.isVisible() else bar.more)
        menu('将当前组合另存为视图…')
    run.modal(launch,save)
    run.check('U09 视图已经保存','QA-1109',bar.pref.get('direct'))
    click(bar.clear_button)
    verify('清空条件仍保留外层限制',[11])
    enter(browser.filters.search,'000009')
    run.wait(lambda:browser.keys==['000009'] and not browser.query_pending,'切换目录固定范围')
    if bar.direct.isVisible():
        click(bar.direct)
    else:
        click(bar.views if bar.views.isVisible() else bar.more)
        menu('★ QA-1109')
    verify('F14 恢复视图按当前范围',[9])
    run.shot('13-恢复视图')
    run.check('视图不恢复勾选',0,len(browser.checked))
    click(bar.clear_button)
    verify('关键字不被清除',[9])
    enter(browser.filters.search,'')
    run.wait(lambda:len(browser.keys)==11 and not browser.query_pending,'恢复全部')
    run.check('U03 前置排序',True,browser.board.table.horizontalHeader().isSortIndicatorShown())
    table=browser.board.table
    table.setCurrentIndex(table.model().index(1,browser.board.first_data_column))
    table.setFocus()
    QTest.keyClick(table,Qt.Key_Down,Qt.AltModifier)
    pause()
    run.check('U13 键盘打开表头',True,panel.isVisible() and panel.mode=='value')
    QTest.keyClick(QApplication.focusWidget(),Qt.Key_Escape)
    pause()
    run.check('U13 取消返回表格',True,table.hasFocus())
    run.shot('14-键盘还原')


def seed_daily(win,n=10):
    import admission, result_semantics as sem

    s='QA01'
    context=admission.snapshot(win.work_repository.path,s)
    rows=[]
    a=[(0,0,1,2),(0,5,0,7),(2,0,1,2),(4,0,0,6),(-2,1,0,None),(0,None,1,5),
       (0,0,0,None),(6,3,0,9),(0,None,1,1),(4,2,1,2)]
    for i in range(1,n+1):
        stock,arrive,must,depth=a[(i-1)%10]
        code=f'{i:06d}'
        row=dict(B=s,E=code,D=NAMES[(i-1)%10]+(' '+code if n>10 else ''),F=str(6900000000000000000+i),
              AU='山东仓' if (i-1)%10+1 in (1,3,4,6,9) else '河北仓',G='包',BD=1,V=2,S='启用',
              H=1,I=7,J=30,K=stock,L=arrive,N=0,U='快销',_category='饮品',AN=1,AM=1,AG=depth,AH=0,
              BH=10,BN=10,AS=1,BV=2,_source='资料匹配',_meta={'blocking':[],'notes':[],
              'product_tags_known':True},_audit={},_preview=False,_candidate_qty=1,_candidate_amount=2,
              _must_sell=bool(must))
        row['_meta']['admission']=admission.check(context,row['E'],row['_meta'])
        rows.append(row)
    win.results={s:{'rows':rows,'store':s,'store_name':'组合验收店','config':{'parameters':{'cap_days':21}},
                 'budget':{'enabled':False},'summary':sem.summarize(rows),
                 'sources':{'fixture':'synthetic'},'effective_settings':{'admission':context}}}
    win.states={s:{'state':'已完成','name':'组合验收店','error':None}}
    win.preissue_drafts={}
    win.input_dirty=False
    return s


def prepare_daily(run,n=10):
    import os
    from preissue_ui import FinalListDialog
    win=run.win
    s=seed_daily(win,n)
    run.nav('daily')
    run.report['entry']='日常补货 → 商品决策工作台 · 日常补货审核 → 全部商品'
    run.report['sample']=f'{n} 行冻结结果 · 建议各 1 件单价 2 元 · 目标深度按原保护天数 · 06、09 在途未留存'
    win.refresh_tables()
    win.update_controls()
    click(win.nav[3])
    page=win.daily_desk.review
    run.wait(lambda:page.table.rowCount()==1,'审核页门店')
    select_cell(win.fixed_overview.view,win.fixed_overview.view.model().index(0,0))
    run.wait(page.open_store.isEnabled,'审核门店按钮')
    if page.open_store.isVisible():
        click(page.open_store)
    else:
        view=win.fixed_overview.view
        point=view.visualRect(view.model().index(0,0)).center()
        click(view.viewport(),point)
        QTest.mouseDClick(view.viewport(),Qt.LeftButton,Qt.NoModifier,point)
    def editor():
        return next((d for d in QApplication.topLevelWidgets() if isinstance(d,FinalListDialog) and d.isVisible()),None)
    run.wait(editor,'进入日常审核',100)
    dialog=editor()
    pause(260)
    click(dialog.review_buttons['all'])
    if os.getenv('FILTER_TEST_SIZE'):
        dialog.showNormal()
        dialog.resize(*map(int,os.environ['FILTER_TEST_SIZE'].split('x')))
        pause(240)
    return dialog


def daily(run):
    import copy
    d=prepare_daily(run)
    bar=d.joined
    original=copy.deepcopy(run.win.results)
    def proof():
        return [[d.model.key(i),d.model.qty(i),str(d.model.column_value(i,11)),d.model.risk_text(i)] for i in range(10)]
    initial=proof()
    dump(run.root/'初始量额风险.json',initial)
    def verify(name,expected,pending=()):
        pause(65)
        run.check(name,sorted(expected),sorted(int(k[1]) for k in d.shown()))
        run.check(name+' · 待核',sorted(pending),sorted(int(k[1]) for k in bar.session.result.pending)
                  if bar.session.result else [])
    run.shot('21-初始',d)
    verify('初始',range(1,11))
    click(d.select_btn)
    run.check('暂存勾选',10,len(d.model.checked))
    apply(bar,'available','le','0')
    apply(bar,'inbound','eq','0')
    verify('F06 交集',[1,7],[6,9])
    run.shot('22-交集',d)
    click(bar.logic)
    verify('F06 并集',[1,2,3,4,5,6,7,9])
    run.shot('23-并集',d)
    click(bar.undo)
    verify('F06 撤销',[1,7],[6,9])
    click(bar.clear_button)
    apply(bar,'available','between','-2','0')
    verify('F10 负数和零',[1,2,5,6,7,9])
    click(bar.clear_button)
    click(bar.builder)
    p=bar.panel
    click(find(p,'groupMode_'+p.tree.uid))
    click(find(p,'addGroup_'+p.tree.uid))
    apply(bar,'available','le','0',stage=True,destination=p.tree.items[0])
    apply(bar,'inbound','eq','0',stage=True,destination=p.tree.items[0])
    click(find(p,'addGroup_'+p.tree.uid))
    apply(bar,'must','in','必采',stage=True,destination=p.tree.items[1])
    apply(bar,'target_depth','lt','3',stage=True,destination=p.tree.items[1])
    run.shot('24-两组',d)
    click(p.apply_button)
    verify('F07 F11 两组或',[1,3,7,9,10],[6])
    click(bar.logic)
    verify('F07 两组和',[1],[9])
    click(bar.logic)
    apply(bar,'warehouse','in','山东仓')
    verify('F08 加仓后全组求交',[1,3,9],[6])
    run.shot('25-山东整组',d)
    click(bar.builder)
    node_action(p,2,'复制')
    click(p.apply_button)
    verify('F09 复制条件组去重',[1,3,9],[6])
    click(bar.undo)
    verify('F09 撤销复制',[1,3,9],[6])
    click(bar.clear_button)
    verify('恢复全量',range(1,11))
    run.check('勾选保留',10,len(d.model.checked))
    if not d.left.isVisible():click(d.left_toggle)
    click(d.quick_list.items['out'])
    if d.width()<1170 and d.left.isVisible():click(d.left_toggle)
    verify('左侧当前缺货',[1,2,5,6,7,9])
    apply(bar,'inbound','gt','0')
    verify('左侧与数值条件',[2,5],[6,9])
    run.shot('26-快捷与普通条件',d)
    after=proof()
    dump(run.root/'筛选后量额风险.json',after)
    run.check('F23 逐键数量金额风险一致',True,initial==after)
    run.check('F23 原计算结果一致',True,original==run.win.results)
    run.check('F23 无业务改动',False,bool(d.dirty))
    run.check('F23 缺在途两款保留原阻断',['000006','000009'],[x[0][1] for x in after if x[1]==0])
    run.check('F23 八款有效签发',[8,16.0],[sum(x[1] for x in after),sum(float(x[2]) for x in after)])
    d.reject()


def strategy_driver(run):
    from strategy_cycle_smoke import Driver
    return Driver(run.root,run.report,
        lambda launch,key,handle:run.modal(launch,handle,match=lambda d:d.objectName()==key or d.windowTitle()==key),
        lambda ok,msg:run.check(msg,True,bool(ok)),run.wait,run.shot)


def strategy(run):
    from strategy_cycle_smoke import ADD, pair_of, boundary_inputs, plain
    run.report['entry']='补货策略中心 → 商品经营策略 → 新建 → 按店、按款、明细 → 批量设置 → 核对保存'
    ui=strategy_driver(run)
    m=boundary_inputs(run.win,run.win.job_day,'guardrails',ui)
    all_keys={(s,k) for s in ('QA01','QA02','QA03') for k in ('000001','000002')}
    marked={('QA01','000002'),('QA02','000001'),('QA02','000002'),('QA03','000001')}
    subset={k for k in marked if k[0]!='QA03'}
    saving=marked if run.mode=='strategy' else all_keys
    expected=[(*k,15 if k in subset else 12) for k in sorted(saving)]
    def edit(d):
        ui.typed(d.who,'QA94','输入经办人')
        ui.typed(d.reason,'FILTER','经营原因')
        ui.choose_all(d,3,2)
        ui.typed(d.lo,'12','初始下限')
        ui.click(d.apply)
        r=ui.ready(d,'三店两款完整影响')
        rev=d.j.rev
        run.report['original']=plain(r['summary'])
        for i,label,k,key,total in [(1,'门店','code','QA02',1),(2,'按款','code','000001',1),(3,'店品','sku','000002',3)]:
            ui.tab(d,i)
            pause(120)
            bar=d.joined.active
            apply(bar,k,'in',key)
            run.check('U07 经营影响 · '+label,total,len(d.matrix.rows.identities))
            run.check('U07 '+label+'筛选不改变总测算',True,d.j.rev==rev and d.review==r)
            run.shot('0'+str(i)+'-经营影响'+label,d)
        ui.tab(d,1)
        pause(80)
        run.check('F20 切回门店仍为 QA02',['QA02'],list(d.matrix.rows.identities))
        bar=d.joined.active
        apply(bar,'cost','ge','24')
        click(bar.logic)
        run.check('U07 三店金额各为24，全局72',3,len(d.matrix.rows.identities))
        ui.header(d.matrix,'预计增购金额')
        select_cell(d.matrix,d.matrix.model().index(1,0))
        pause(80)
        loc=d.matrix.position()
        run.check('F20 选择非首行',True,loc['key']!=d.matrix.rows.identities[0])
        ui.click(d.adjust)
        run.wait(lambda:bool(d.drill),'下钻')
        run.check('F20 下钻仅该店2款',2,len(d.filtered))
        run.shot('04-按店下钻',d)
        ui.click(d.return_summary)
        pause(100)
        run.check('F20 资金返回保留排序、页码与原店',loc,d.matrix.position())
        run.check('F20 资金返回保留或组合',True,d.joined.active is bar and bar.plan.tree.mode=='or')
        run.check('F20 返回不重算、原稿保留',True,d.j.rev==rev and d.review==r)
        run.shot('04b-恢复原店与排序',d)
        ui.tab(d,0)
        pause(100)
        run.check('F20 恢复配置范围',6,len(d.filtered))
        for i,k in enumerate(d.table.rows.identities):
            if pair_of(d.j.row(k)) in marked:ui.tick(d.table,i)
        apply(d.joined.active,'store','in','QA01','QA02')
        run.check('F16 U08 全部/筛到/已勾/可改',[6,4,4,3],
                  [len(d.changes()),len(d.filtered),len(d.marked),len(d.targets())])
        run.check('F16 隐藏勾选受保护',subset,{pair_of(d.j.row(k)) for k in d.targets()})
        ui.typed(d.lo,'15','统一下限15')
        run.shot('05-只设置3组',d)
        ui.click(d.apply)
        ui.ready(d,'只改命中勾选')
        run.check('F16 逐行核下限',[(*k,15 if k in subset else 12) for k in sorted(all_keys)],
                  sorted([(*pair_of(d.j.row(k)),int(d.j.row(k)['minimum'])) for k in d.j.active]))
        run.shot('06-保存已勾或全部',d)
        def submit(x):
            run.check('F16 确认页冻结',len(saving),x.tabs.widget(0).rows.rowCount())
            ui.typed(x.find,'QA02','核对仅查看第二店')
            run.check('核对局部两行',2,x.tabs.widget(0).rows.rowCount())
            from joined_fields import column_key
            apply(x.joined.active,column_key('商品编码'),'in','000002')
            run.check('核对组合仅一行',1,x.tabs.widget(0).rows.rowCount())
            show_tab(x.tabs,1)
            run.check('资金影响仍为3店',3,x.tabs.widget(1).rows.rowCount())
            show_tab(x.tabs,0)
            run.check('恢复后仍仅一行',1,x.tabs.widget(0).rows.rowCount())
            run.shot('07-局部核对',x)
            ui.click(x.save)
        ui.modal(lambda:ui.click(d.save_marked if run.mode=='strategy' else d.save),'productStrategyPreview',submit)
        run.check('F16 保存完成',True,d.closed)
    ui.modal(lambda:ui.click(m.action_btn[ADD]),'strategyConfiguration',edit)
    run.wait(lambda:m.ready and len(m.records)==len(saving),'保存回执')
    run.check('F16 逐键核对本次保存',expected,sorted([(*pair_of(row),int(row['minimum'])) for row in m.repo.list()]))
    run.shot('08-正式范围与回执',m)
    ui.heartbeat.stop()


def about_menu(run,button,title):
    clicked=[]
    def use():
        try:
            menu(title)
            clicked.append(title)
        except BaseException:
            import traceback
            run.errors.append(traceback.format_exc())
            w=QApplication.activePopupWidget()
            if w:w.close()
    QTimer.singleShot(110,run.win,use)
    click(button)
    run.wait(lambda:clicked,title)


def timed(run,name,op):
    i=len(run.beats)
    stamp=time.perf_counter()
    result=op()
    elapsed=round((time.perf_counter()-stamp)*1000,1)
    pause(60)
    entry={'name':name,'elapsed_ms':elapsed,'max_tick_ms':max([0]+[v for _,v in run.beats[i:]])}
    run.report.setdefault('timings_ms',[]).append(entry)
    run.log(str(entry))
    return result


def ledger(run):
    from product_strategy_ui import TAB
    from unittest.mock import patch
    from PySide6.QtWidgets import QFileDialog
    from openpyxl import load_workbook
    run.report['entry']='补货策略中心 → 商品经营策略 → 有效策略 → 商品编码表头排序 → 勾选筛选结果 → 导出当前范围'
    run.report['injection']='从已核对的隔离策略回执复制20,000组；文件保存窗口仅固定目标路径'
    ui=strategy_driver(run)
    run.nav('parameters')
    page=run.win.configuration_scenes['parameters'].tabs
    def load():
        click(page.controls[TAB])
        m=page.views[TAB]
        run.wait(lambda:m.ready,'全量策略就绪',60)
        return m
    m=timed(run,'20,000 载入首屏',load)
    rows=m.table.rows
    run.check('F18 初始总数/页数/首屏',[20000,100,200],[len(rows.identities),rows.pages,rows.rowCount()])
    run.shot('01-两万组',m)
    bar=m.joined.active
    key=lambda t:next(f.key for f in bar.fields if f.title==t)
    panel=field(bar,key('门店编码'))
    timed(run,'F26 录入门店编码',lambda:values(panel,'in',('QA01','QA02')))
    timed(run,'F26 2万行筛到1000',lambda:click(panel.apply_button))
    run.check('F18 完整1000组',1000,len(m.lookup))
    panel=values(field(bar,key('门店编码')),'in',('QA01',))
    timed(run,'F26 收到单店500',lambda:click(panel.apply_button))
    expected=[('QA01',str(i).zfill(6)) for i in range(1,214)]
    panel=field(bar,key('商品编码'))
    timed(run,'F26 粘贴213个商品编码',lambda:values(panel,'in',tuple(k for s,k in expected)))
    timed(run,'F26 完整筛选213',lambda:click(panel.apply_button))
    run.check('F18 213组/2页/200+13',[213,2,200],[len(rows.identities),rows.pages,rows.rowCount()])
    def order():
        ui.header(m.table,'商品编码')
        ui.header(m.table,'商品编码')
    timed(run,'F26 两次全局排序',order)
    run.check('F18 逐键全局倒序',True,rows.identities==expected[::-1])
    timed(run,'F26 勾选完整筛选',lambda:click(find(m,'勾选筛选结果',text=True)))
    run.check('F18 跨页勾选213',True,m.ticked==set(expected))
    click(m.pages.forward)
    run.check('F18 末页',[2,13,expected[0]],[rows.page,rows.rowCount(),rows.key_at(12)])
    run.shot('02-筛选213末页13',m)
    target=run.root/'筛选213组.xlsx'
    with patch.object(QFileDialog,'getSaveFileName',return_value=(str(target),'Excel')):
        timed(run,'F26 Excel导出',lambda:about_menu(run,m.export_btn,'导出当前范围'))
    wb=load_workbook(target,read_only=True,data_only=True)
    try:actual=[(s,k) for s,k,*_ in wb['商品经营策略'].iter_rows(min_row=2,values_only=True)]
    finally:wb.close()
    dump(run.root/'213组逐键对照.json',dict(expected=expected,sorted=rows.identities,checked=sorted(m.ticked),exported=actual))
    run.check('F18 导出逐键一致',[213,True],[len(actual),sorted(actual)==expected])
    run.shot('03-导出核对',m)
    timed(run,'F26 清除筛选',lambda:click(bar.clear_button))
    run.check('F18 清除后勾选不变',[20000,213,True],[len(m.lookup),len(m.ticked),m.ticked==set(expected)])
    ui.heartbeat.stop()


def select_cell(view,index,*,ctrl=False,shift=False):
    view.scrollTo(index)
    pause(30)
    pt=view.visualRect(index).center()
    v=view.viewport()
    if not v.visibleRegion().contains(pt):raise AssertionError('单元格被遮挡 '+str(pt))
    QTest.mouseClick(v,Qt.LeftButton,Qt.ControlModifier if ctrl else Qt.ShiftModifier if shift else Qt.NoModifier,pt)
    pause(34)


def policy(run):
    from openpyxl import Workbook
    from unittest.mock import patch
    from PySide6.QtWidgets import QFileDialog
    from product_strategies_smoke import example,stores,WAREHOUSES
    from policy_workbench_editor import PolicyWorkbenchEditor
    from joined_filters_smoke import sha
    win=run.win
    run.report['entry']='政策订单 → 新建政策 → 导入逐店目标 → 生成逐店计划 → 勾选高亮供批改 → 预览发布范围'
    run.report['injection']='隔离40店500款。仅指定文件选择路径；不确认发布'
    stores(win,40)
    for wh in WAREHOUSES:
        data=example(wh,win.job_day,500)
        win.catalog_repository.save(data)
        win.current_warehouse_adopted(data)
    wb=Workbook(write_only=True)
    ws=wb.create_sheet('逐店目标')
    ws.append(['门店编码','商品编码','目标类型','目标数量','供货仓'])
    items=[]
    for i in range(20000):
        pair=('QA%02d'%(1+i//500),'%06d'%(1+i%500))
        q=5 if i<5 or 8<=i<216 else 1 if i<19900 else 0
        row=(*pair,'持有下限' if i%2 else '新增数量',q,WAREHOUSES[i%2])
        items.append(row)
        ws.append(row)
    path=run.root/'四十店逐店目标.xlsx'
    wb.save(path)
    run.report['fixture_sha256']=sha(path)
    run.nav('policy')
    m=win.policy_workspace
    run.wait(lambda:m.new_button.isEnabled(),'新建政策可用')
    run.shot('01-政策入口')
    click(m.new_button)
    def source():return next((w for w in QApplication.topLevelWidgets() if w.isVisible() and isinstance(w,PolicyWorkbenchEditor)),None)
    run.wait(source,'经营目标配置',20)
    d=source()
    enter(d.name,'筛选范围验收')
    imp=find(d,'导入／模板',text=True)
    def review(x):
        run.check('F17 40店×500款',20000,x.table.rowCount())
        run.shot('02-导入范围',x)
        click(find(x,'加入所选行',text=True))
    with patch.object(QFileDialog,'getOpenFileName',return_value=(str(path),'Excel')):
        timed(run,'F26 逐店目标导入与核对',lambda:run.modal(lambda:about_menu(run,imp,'导入逐店目标'),
              review,match=lambda x:x.windowTitle()=='核对导入范围',seconds=120))
    run.check('F17 已导入目标',20000,len(d.details))
    timed(run,'F26 生成计划到首屏',lambda:click(d.forward))
    run.check('进入逐店计划',1,d.pages.currentIndex())
    desk=d.targets
    run.wait(lambda:desk.proxy.rowCount()==20000,'生成两万组',55)
    run.shot('03-全部配置',d)
    def spot(i):return desk.proxy.mapFromSource(d.target_model.index(i,4))
    for i in range(8):select_cell(desk.view,spot(i),ctrl=i>0)
    click(find(d,'markForBatch'))
    marks=d.batch_marks
    run.check('F17 批改勾选',8,len(marks.keys))
    bar=desk.joined
    panel=values(field(bar,'target'),'eq',('5',))
    timed(run,'F26 两万组查目标数',lambda:click(panel.apply_button))
    run.wait(lambda:len(marks.inside)==5,'筛选内勾选')
    run.check('F17 仅改/已勾/筛到/发布',[5,8,213,19900],
              [len(marks.inside),len(marks.keys),desk.proxy.rowCount(),marks.positive])
    run.check('F17 批改筛选内逐键',{r[:2] for r in items[:5]},marks.inside)
    run.check('F17 批改所有勾选逐键',{r[:2] for r in items[:8]},marks.keys)
    run.check('F17 筛选逐键',True,desk.proxy.allowed=={i for i,r in enumerate(items) if r[3]==5})
    run.shot('04-筛选命中和可改同屏',d)
    click(find(d,'清空批改勾选',text=True))
    run.check('F17 清空批改勾选不改采用',[0,19900],[len(marks.keys),marks.positive])
    timed(run,'F26 完整发布预览',lambda:click(d.forward))
    run.check('F17 进入发布预览',2,d.pages.currentIndex())
    run.shot('05-完整发布范围',d)
    expected=sorted(items[:19900])
    actual=sorted((r['store'],r['sku'],r['goal_type'],int(r['target']),r['warehouse']) for r in d.draft['lines'])
    import csv
    with (run.root/'政策逐键对照.csv').open('w',encoding='utf-8-sig',newline='') as stream:
        w=csv.writer(stream)
        w.writerow(['门店','编码','目标','数量','仓','预览门店','预览编码','预览目标','预览数量','预览仓','相等'])
        for a,b in zip(expected,actual):w.writerow([*a,*b,a==b])
    run.check('F17 预览所有正量逐键逐仓无变化',[19900,True],[len(actual),actual==expected])
    run.check('F17 人工发布前停止',True,d.forward.isEnabled())
    d.reject()


def neutral_colors(run):
    """Application-only monochrome palette, leaving Windows and other apps untouched."""
    import re
    from PySide6.QtGui import QColor,QPalette
    app=QApplication.instance()
    palette=app.palette()
    def gray(c):
        g=round(.21*c.red()+.72*c.green()+.07*c.blue())
        return QColor(g,g,g,c.alpha())
    for group in (QPalette.Active,QPalette.Inactive,QPalette.Disabled):
        for role in QPalette.ColorRole:
            if role not in (QPalette.NoRole,QPalette.NColorRoles):
                palette.setColor(group,role,gray(palette.color(group,role)))
    app.setPalette(palette)
    pattern=r'#[0-9a-fA-F]{6}(?![0-9a-fA-F])'
    def muted(css):
        return re.sub(pattern,lambda m:gray(QColor(m.group())).name(),css)
    original=app.styleSheet()
    app.setStyleSheet(muted(original))
    changed=0
    for widget in app.allWidgets():
        css=widget.styleSheet()
        if css and css!=muted(css):
            widget.setStyleSheet(muted(css))
            changed+=1
    pause(80)
    run.report['weak_color']=dict(app_palette=True,styles=changed,app_css_changed=original!=app.styleSheet())
    run.check('U13 验收进程弱化配色',True,changed>0 or original!=app.styleSheet())


def late(run):
    import product_catalog_ui
    from threading import Event
    from unittest.mock import patch
    b=catalog_seed(run)
    bar=b.joined
    page=run.win.configuration_scenes['product-catalog']
    run.report.update(entry='商品目录 → 标签筛选 → 切页 → 返回查询 → 失败摘要重试',
                      injection='仅延迟第一笔本地读取，成功后令下一笔读取抛出一次异常；未改结果或碰触外部连接')
    def current():return sorted(int(k) for k in b.keys)
    import joined_fields
    original=product_catalog_ui.catalog_search
    compute=joined_fields.catalog_result
    start,returned,release=Event(),Event(),Event()
    calls=[]
    def read(*a,**kw):
        primary=not calls
        calls.append('reader')
        rows=compute(*a,**kw)
        if primary:
            start.set()
            release.wait(38)
            returned.set()
        return rows
    before=[]
    b.loader.ready.connect(lambda v,e:before.append(str(e)))
    with patch.object(joined_fields,'catalog_result',read):
        try:
            apply(bar,'tags','all',*PAIRS)
            run.wait(start.is_set,'旧条件读取滞留')
            run.check('F22 旧查询等待时保持10款、禁导出',[10,False],[len(b.keys),page.export_button.isEnabled()])
            run.shot('01-查询中仍显示上次')
            run.nav('stores')
            run.check('U10 可切到门店档案',False,b.isVisible())
            run.nav('product-catalog')
            apply(bar,'tags','exact',*PAIRS)
            settled(run,bar)
            run.check('F22 新查询先完成',[1],current())
            replies=len(before)
            release.set()
            run.wait(returned.is_set,'旧查询延迟返回')
            pause(580)
            run.check('F22 作废查询不发有效回执',[replies,[1]],[len(before),current()])
            run.shot('02-迟到不覆盖')
        finally:release.set()
    faults=[]
    def fail_once(*a,**kw):
        if not faults:
            faults.append(1)
            raise RuntimeError('隔离样本本地读取超时')
        return original(*a,**kw)
    with patch.object(product_catalog_ui,'catalog_search',fail_once):
        apply(bar,'tags','any',*PAIRS)
        run.wait(lambda:bar.session.error,'出现查询失败')
        run.check('F22 失败保留1款并拦截导出',[[1],False,True],[current(),page.export_button.isEnabled(),'查询失败' in b.result_note.original])
        neutral_colors(run)
        run.check('U13 弱色下失败有文字说明且导出禁用',True,'查询失败' in b.result_note.original and not page.export_button.isEnabled())
        run.shot('03-失败保留一款')
        about_menu(run,bar.summary,'重试上次查询')
        settled(run,bar)
        run.check('U10 原处重试只恢复成功结果',[[1,2,3,5,8,9,10],True,''],[current(),page.export_button.isEnabled(),bar.session.error])
        run.check('F22 仅一次读取异常',1,len(faults))
        run.shot('04-原处重试')
    run.report.update(delivered=before,delayed_selections=len(calls))
    start.clear()
    release.clear()
    returned.clear()
    calls.clear()
    with patch.object(joined_fields,'catalog_result',read):
        try:
            apply(bar,'tags','all',*PAIRS)
            run.wait(start.is_set,'取消前读取已开始')
            run.check('U10 可取消未完成的本地查询','取消查询',bar.undo.text())
            click(bar.undo)
            settled(run,bar)
            run.check('U10 恢复上次条件',[1,2,3,5,8,9,10],current())
            release.set()
            run.wait(returned.is_set,'已取消的任务返回')
            pause(480)
            run.check('U10 取消后迟到不覆盖',[1,2,3,5,8,9,10],current())
            run.check('U10 可继续导出',True,page.export_button.isEnabled())
            run.shot('05-取消后仍保留上次结果')
        finally:release.set()


def frozen_book(path,headers,rows):
    from openpyxl import Workbook
    wb=Workbook()
    ws=wb.active
    ws.title='原资料'
    ws.append(headers)
    for row in rows:ws.append(row)
    wb.save(path)
    wb.close()
    return path


def signed_cases(run,n=24,*,extend_from=0):
    from contextlib import closing
    import engine,model,work_repository as wr,normal_orders as no,order_lifecycle as life
    import result_semantics as sem
    work=run.win.work_repository
    repo=no.Repository(work)
    day=wr.today()
    catalogs={}
    if run.mode in ('analytics','dashboard','structure'):
        import source_archive
        from joined_filters_smoke import sha
        for wh in ('河北仓','山东仓'):
            path=frozen_book(run.root/(wh+'签发时.xlsx'),['商品编码','商品状态','虚拟分类'],
                             [(f'{i:06}','启用','') for i in range(1,25)])
            digest=sha(path)
            source_archive.capture(work.path,path,digest)
            catalogs[wh]={'source_sha256':digest,'sheet':'原资料','revision':digest,'items':{}}
    run.log('隔离签发快照 '+day)
    with closing(work.connect()) as db,db:
        life.schema(db)
        if extend_from:
            assert run.mode=='inbox' and extend_from==4 and n==54
            assert db.execute('SELECT COUNT(*) FROM normal_orders').fetchone()[0]==extend_from
            assert {r[0] for r in db.execute("SELECT oid FROM normal_orders")}=={f'joined-{i:03d}' for i in range(4)}
        else:
            if db.execute('SELECT COUNT(*) FROM normal_orders').fetchone()[0]:raise ValueError('仅允许空库')
            db.execute('INSERT INTO normal_work_revisions VALUES(?,?,?)',('frozen',day,no.encode({'catalogs':catalogs},db)))
        for i in range(extend_from,n):
            store='QA%02d'%(i+1)
            oid='joined-%03d'%i
            rows=[]
            for j,wh in enumerate(('山东仓','河北仓')):
                for k in range(12):
                    idx=12*j+k+1
                    source=dict(A='试用门店'+store,B=store,D='验收商品'+str(idx),E=f'{idx:06}',F=f'6000000{idx:06}',G='瓶',
                               H=1.71,I=14.,J=38.,K=0. if k%2==0 else 2.,L=0.,N=None,O=1.,V=6.8,S='启用',
                               AB=.2,AC=.4,AD=.3,AG=8.,AH=4.,AI=15.,AJ=5.)
                    row=model.calculate(source)
                    meta=dict(match='商品编码精确匹配',blocking=[],export_status='正常',export_row=len(rows)+2)
                    row.update(AU=wh,_source='资料匹配',_meta=meta,_candidate_qty=row['AS'],
                               _candidate_amount=row['BV'],_must_sell=bool(k%2),_category='饮品')
                    rows.append(row)
                # In the first half only Shandong has a returned document. Reverse for the rest.
                if (i<(n+extend_from)//2)==(j==0):
                    doc={'schema':1,'files':[],'rows':[{'sku':v['E'],'name':v['D'],'base_quantity':'5'} for v in rows[-12:]]}
                    db.execute('INSERT INTO lifecycle_versions VALUES(?,?,?,?,?,?,?,?)',
                               (oid,1,wh,'return',1,wr.now(),life.fingerprint(doc),wr.dumps(doc)))
            result=dict(store=store,store_name='试用门店'+store,rows=rows,summary=sem.summarize(rows),config=engine.config(),
                        warehouses=engine.DEFAULT_WAREHOUSES,enabled=True,budget={'enabled':False},sources={})
            payload=dict(schema=1,result=result,work_revision='frozen',new_focus=None)
            db.execute('INSERT INTO normal_orders VALUES(?,?,?,?,?,?)',(day,store,'normal_model',oid,'BH-'+store+'-ZC',1))
            db.execute('INSERT INTO normal_revisions VALUES(?,?,?,?,?)',(oid,1,no.fingerprint(result),wr.now(),no.encode(payload,db)))
    run.win.tracking_stale=True
    run.report['sample']=f'{n} 店双仓，单仓12款；前半山东已回传，后半河北已回传。缺货与必卖互异'
    return signed_proof(run)


def signed_proof(run):
    from contextlib import closing
    import hashlib
    dbpath=run.win.work_repository.path
    from work_repository import read_connection
    result={}
    with closing(read_connection(dbpath)) as db:
        for name, in db.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"):
            if name in {'normal_orders','normal_revisions','lifecycle_versions','normal_work_revisions'} or name.startswith(('jst_','purchase_','payment_','aoxiang_','warehouse_execut','receipt_')):
                hh=hashlib.sha256()
                n=0
                for row in db.execute('SELECT * FROM "'+name.replace('"','""')+'"'):
                    hh.update(repr(tuple(row)).encode())
                    n+=1
                result[name]=dict(rows=n,digest=hh.hexdigest())
    return result


def order_listing(run):
    run.nav('tracking')
    page=run.win.followup
    def ready():return not page.reader.active and not page.reader.pending and getattr(page,'applied_request',None) is not None
    run.wait(ready,'读取订单跟踪')
    run.log('仓单数 '+str(page.count)+'； '+page.note.text())
    run.shot('01-仓单全景')
    return page


def orders(run):
    run.report['entry']='订单跟踪 → 全部订单 → 供货仓、当前进度、仓单明细 → 同一款与分别存在'
    original=signed_cases(run)
    page=order_listing(run)
    run.check('F01 原仓单数量',48,page.count)
    bar=page.joined
    def pairs():return {(h['store'],h['warehouse']) for h in page.records}
    all_pairs={(f'QA{i+1:02}',wh) for i in range(24) for wh in ('山东仓','河北仓')}
    has={(s,w) for s,w in all_pairs if (int(s[-2:])<=12)==(w=='山东仓')}
    run.check('原仓单逐键',all_pairs,pairs())
    by_key={(h['store'],h['warehouse']):h['status'] for h in page.records}
    dump(run.root/'原仓单.json',[[*k,v] for k,v in sorted(by_key.items())])
    s1=by_key['QA01','山东仓']
    s2=by_key['QA01','河北仓']
    run.log('已回传 '+s1+' 未回传 '+s2)
    run.check('F08 两种进度互异',True,s1!=s2)
    def verify(label,expect):
        settled(run,bar)
        run.check(label,expect,pairs())
        run.check(label+' 数目',len(expect),page.count)
    apply(bar,'warehouse','in','山东仓','河北仓')
    verify('F01 两仓任一',all_pairs)
    apply(bar,'status','in',s1)
    verify('F01 另加进度',has)
    run.shot('02-多仓与进度')
    click(bar.clear_button)
    verify('恢复48',all_pairs)
    click(bar.builder)
    p=bar.panel
    click(find(p,'groupMode_'+p.tree.uid))
    for idx,(w,status) in enumerate([('山东仓',s1),('河北仓',s2)]):
        click(find(p,'addGroup_'+p.tree.uid))
        apply(bar,'warehouse','in',w,stage=True,destination=p.tree.items[idx])
        apply(bar,'status','in',status,stage=True,destination=p.tree.items[idx])
    run.shot('03-两种仓与进度配对')
    click(p.apply_button)
    paired={k for k in all_pairs if int(k[0][-2:])<=12}
    verify('F08 商品仓进度不串配',paired)
    run.shot('04-两组24张')
    click(bar.clear_button)
    verify('清除后恢复48',all_pairs)
    apply(bar,'item_must','yes')
    verify('F13 每张均有必卖',all_pairs)
    apply(bar,'item_out','yes')
    verify('F13 没有同一款既缺货又必卖',set())
    run.shot('05-同一款不命中')
    click(bar.builder)
    node_action(p,0,'作用范围','分别存在')
    run.shot('06-切换分别存在')
    click(p.apply_button)
    verify('F13 每单分别有两款',all_pairs)
    run.shot('07-每仓单仅1条')
    end=signed_proof(run)
    dump(run.root/'仓单与平台记录指纹.json',dict(before=original,after=end))
    run.check('F23 签发及后续记录未改',True,original==end)


def show_tab(tabs,index):
    tab=tabs.tabBar()
    click(tab,tab.tabRect(index).center())
    if tabs.currentIndex()!=index:raise AssertionError('页签切换失败 '+str(index))


def analytics(run):
    from openpyxl import load_workbook
    from joined_filters_smoke import sha
    run.report['entry']='经营分析与报表 → 订单经营分析 → 商品明细 → 再筛门店 / 门店分仓 → 订单经营细则分析'
    proof=signed_cases(run,4)
    run.nav('analytics')
    page=run.win.analytics
    run.shot('01-报表入口')
    def ready():
        run.wait(lambda:not page.worker,'经营分析回执',50)
        pause(100)
        run.wait(lambda:not page.worker,'经营分析渲染')
        if not page.task_succeeded:raise AssertionError(page.note.text()+page.note.toolTip())
    def rows(title,n,m):
        ready()
        run.check(title,[n,m],[len(page.report['heads']),len(page.report['rows'])])
    run.wait(lambda:not page.worker,'分析入口')
    click(page.query_btn)
    rows('原仓单与商品明细',8,96)
    snapshot={(r['order'],r['sku']):r['quantities']['signed'] for r in page.report['rows']}
    run.check('仓单商品唯一',96,len(snapshot))
    chosen=[f'{i:06}' for i in (1,2,3,13,14,15)]
    keys=sorted((k,v) for k,v in snapshot.items() if k[1] in chosen)
    bar=page.joined
    apply(bar,'sku','in',*chosen)
    rows('F19 6款命中8仓单24行',8,24)
    run.shot('02-按商品重算汇总')
    click(bar.builder)
    p=bar.panel
    node_action(p,1,'复制')
    click(find(p,'groupMode_'+p.tree.uid))
    click(p.apply_button)
    rows('F19 交叉重复组去重',8,24)
    level=page.criteria.level
    pick(level,'store')
    totals=page.stage_index['QA01',]['ALL']
    signed=totals.quantity[1]
    if run.mode=='analytics_missing':
        run.check('F19 无历史仓档不伪造纳入数量',None,signed)
        run.check('缺准入证据单列待核',24,sum(r['scope']=='待核' for r in page.report['rows']))
        run.shot('03-无仓档全部准入待核')
        return
    run.check('F19 合计只按选中款次',sum(v for k,v in keys)//4,signed)
    apply(page.criteria.summary,'quantity_signed','ge',str(signed))
    rows('F19 门店签发量达标8张',8,24)
    run.shot('03-整店阈值')
    click(page.criteria.summary.clear_button)
    ready()
    pick(level,'warehouse')
    apply(page.criteria.summary,'quantity_signed','ge',str(signed))
    rows('F19 同阈值改为分仓0张',0,0)
    run.shot('04-分仓未达')
    click(page.criteria.summary.clear_button)
    rows('F19 清除合计恢复原明细',8,24)
    show_tab(page.tabs,3)
    ready()
    run.shot('05-命中商品')
    run.check('F19 展开商品明细24款次',24,page.tables['detail'].model().rowCount())
    pick(page.export_kind,'analysis_detail')
    timed(run,'F19 明细导出',lambda:(click(page.export_btn),ready()))
    run.log(page.note.text())
    files=list((run.root/'exports').glob('*.xlsx'))
    run.check('导出1份',1,len(files))
    run.report['excel_sha256']=sha(files[0])
    wb=load_workbook(files[0],read_only=True,data_only=True)
    try:
        records=list(wb['SKU完整明细'].values)
        dump(run.root/'导出范围.json',dict(heads=records[6],rows=records[7:]))
        actual=sorted(((r[0],r[2]),r[6]) for r in records[7:] if r[0])
    finally:wb.close()
    run.check('F19 筛选导出逐单逐SKU及签发量',keys,actual)
    run.shot('06-导出成功')
    # In the report the original order is reachable from a store via its
    # warehouse. Test the whole navigation chain without changing quantities.
    show_tab(page.tabs,0)
    pick(page.metric_choice,'value')
    ready()
    original=[r['store'] for r in page.display_items]
    focus=original[2]
    def drill(key,pos):
        table=page.tables[key]
        from joined_filters_smoke import show_target
        show_target(table)
        pause(100)
        idx=table.model().index(pos,0)
        select_cell(table,idx)
        QTest.mouseDClick(table.viewport(),Qt.LeftButton,Qt.NoModifier,table.visualRect(idx).center())
        pause(120)
        ready()
    drill('store',2)
    run.check('F20 非首行门店进入两仓',[focus,focus],[r['store'] for r in page.display_items])
    run.shot('07-从门店货值进入分仓')
    wh=page.display_items[1]['warehouse']
    drill('warehouse',1)
    run.check('F20 分仓只对应原仓单',[(focus,wh)],[(r['store'],r['warehouse']) for r in page.display_items])
    ref=page.display_items[0]['order']
    drill('order',0)
    run.check('F20 进入原单只含命中商品',sorted(k for k,v in keys if k[0]==ref),
              sorted((r['order'],r['sku']) for r in page.visible_rows()))
    run.shot('08-原单与命中款')
    click(find(page,'← 返回全部',text=True))
    ready()
    run.check('F20 返回仍为原组合和相同顺序',['or',original,'store'],[bar.plan.tree.mode,[r['store'] for r in page.display_items],page.key()])
    run.check('F20 返回后回到原门店行',2,page.tables['store'].currentIndex().row())
    table=page.tables['store']
    run.check('F20 原门店仍在实际可见区域',True,
              table.viewport().visibleRegion().contains(table.visualRect(table.currentIndex()).center()))
    run.check('F20 返回后保留勾选的原仓单',[ref],sorted(page.selected))
    run.shot('09-返回原门店位置')
    run.check('F23 报表查询与导出不改签发',True,proof==signed_proof(run))


def seed_reports(run):
    from stockout_repository import Repository
    from stockout_facts import load_catalog,load_store
    from stockout_common import today
    import warehouse_stockout
    from warehouse_stockout_worker import execute
    from threading import Event
    root=run.root
    folder=run.win.repository.folder
    if root/'settings'!=folder:raise AssertionError('仅允许隔离目录')
    r=Repository(folder);r.initialize()
    r.save_settings({'stores':[{'code':'S','name':'门店S'}],
        'routes':{'S':{'primary':'山东仓','secondary':None}},'profile':None})
    source=frozen_book(root/'商品.xlsx',['商品编码','商品状态','可用数','分类','供应商名称','虚拟分类'],
        [['001','启用',3,'饮品','甲',''],['002','启用',2,'食品','乙','夏季；低温'],['003','启用',4,'饮品','乙','淘便考核']])
    catalog=load_catalog(r,source,'山东仓')
    sheet=frozen_book(root/'门店.xlsx',['仓库/门店编码','商品编码','商品名称','月销','可用库存','在途库存'],
        [['S',sku,sku,m,k,6] for sku,m,k in [('001',2,0),('002',2,6),('003',1,0)]])
    task=r.new_run(day=today())
    r.change(task['id'],catalogs={'山东仓':catalog})
    load_store(r,task['id'],'S',sheet,observed=today()+'T08:00:00+08:00')
    r.publish(task['id'])
    headers=['商品编码','商品名称','可用数','商品状态','虚拟分类','商品标签','分类','供应商编码','供应商名称']
    rows=[['001','零库存',0,'启用','','','饮料','S1','供货一'],['002','负库存',-3,'启用','','','饮料','S1','供货一'],
          ['003','有库存',4,'启用','','','食品','S2','供货二'],['004','淘汰',0,'启用','其他淘汰系列','','食品','S2','供货二'],
          ['005','禁用',0,'禁用','','','食品','S2','供货二'],['006','日配',-1,'启用','','冷链；日配','食品','S2','供货二'],
          ['007','非日配',2,'启用','','非日配','饮料','S1','供货一'],['008','日配专区',3,'启用','','日配专区','饮料','S1','供货一']]
    wr=warehouse_stockout.Repository(folder);wr.initialize()
    def blocked(*a,**kw):raise RuntimeError('禁止平台动作')
    for w,items in [('山东仓',rows),('河北仓',[['001','同码河北',10,'启用','','','饮料','S3','供货三']])]:
        doc=frozen_book(root/(w+'.xlsx'),headers,items)
        execute(wr,'ingest',{'path':str(doc),'warehouse':w},Event(),lambda _:None,blocked)


def stock(run):
    from PySide6.QtWidgets import QMessageBox,QFileDialog
    from unittest.mock import patch
    from openpyxl import load_workbook
    run.report.update(entry='缺货率治理 → 门店缺货 / 大仓缺货 → 商品与待核 → 导出',injection='本机原件3店品日、9仓品日，指定导出位置')
    seed_reports(run)
    run.nav('stockout')
    hub=run.win.stockout_hub.page
    def stable(owner):
        pause(130)
        run.wait(lambda:owner.page is not None and not owner.worker and
                 not owner.queued and not owner.page.joined_report.waiting,'缺货率查询结果',60)
        if owner.page.joined_report.failed:raise AssertionError(owner.page.last_error)
    def switch(index,stage):
        import shiboken6
        from PySide6.QtWidgets import QWidget
        from joined_filters_smoke import show_target
        prior=hub.entry.children[hub.current].page
        click(hub.tabs,hub.tabs.tabRect(index).center())
        owner=run.win.warehouse_stockout if index else run.win.stockout
        run.check(stage+' 退出页立即隐藏',True,
                  not shiboken6.isValid(prior) or prior.isHidden())
        stable(owner)
        page=owner.page
        visible=[p for p in hub.findChildren(QWidget)
                 if hasattr(p,'joined_report') and p.isVisible()]
        run.check(stage+' 仅本子页可见',[1,True,1],[len(visible),visible==[page],hub.body.count()])
        run.check(stage+' 无重复采集入口',[1,1,1],
                  [sum(b.isVisible() and b.text()==s for b in hub.findChildren(QPushButton))
                   for s in ('按所选范围采集','安全暂停','每日计划')])
        if index:
            run.check(stage+' 仓标记与导入入口',[0,True,False],
                      [sum(b.isVisible() for b in page.warehouses.values()),page.import_btn.isVisible(),page.schedule_btn.isVisible()])
        for widget,name in ((page.joined.add,'添加筛选'),(page.total,'本页分母'),(page.tabs.tabBar(),'页签'),
                            (page.page_note,'本页翻页') if index else (page.export_btn,'导出')):
            show_target(widget);pause(45)
            point=widget.mapTo(hub,widget.rect().center())
            target=hub.childAt(point)
            run.check(stage+' 无遮挡 '+name,True,
                      widget.isVisible() and (target==widget or target is not None and widget.isAncestorOf(target)))
        show_target(page.joined);pause(35)
        return page
    def export(owner,name,expected,wh=False):
        d=owner.page
        target=run.root/(name+'.xlsx')
        def options(w):
            if not w.details.isChecked():click(w.details,QPoint(10,w.details.height()//2))
            run.shot(name+'-范围',w)
            click(find(w,'选择保存位置',text=True))
        def activate():
            run.modal(lambda:click(d.export_btn),options,match=lambda w:hasattr(w,'listing') and hasattr(w,'details'))
        with patch.object(QFileDialog,'getSaveFileName',return_value=(str(target),'Excel')):
            if wh:
                def exported(msg):
                    run.shot(name+'-导出回执',msg)
                    click(msg.buttons()[0])
                run.modal(activate,exported,match=lambda w:isinstance(w,QMessageBox) and '导出完成' in w.windowTitle())
            else:activate()
            stable(owner)
        wb=load_workbook(target,read_only=True,data_only=True)
        try:
            result={sheet.title:[list(r) for r in sheet.values] for sheet in wb}
            dump(run.root/(name+'-读回.json'),result)
            actual=sorted(r[r.index(k)] for title,rows in result.items() if '明细' in title for r in rows
                          for k in ('001','002','003','004','005','006','007','008') if k in r)
            run.check(name+' 商品明细编码',expected,actual)
            evidence=str(result.get('口径与覆盖',[]))
            run.check(name+' 统计口径明确',True,'组合筛选' in evidence and ('S1' if wh else '001') in evidence)
        finally:wb.close()
    owner=run.win.stockout
    stable(owner)
    d=owner.page
    run.log(d.total.text())
    run.shot('01-门店初始')
    show_tab(d.tabs,2)
    stable(owner)
    apply(d.joined,'sku','in','001','003')
    stable(owner)
    apply(d.joined,'stock','eq','0')
    stable(owner)
    run.log(d.total.text())
    stats=d.joined.session.result
    run.check('P16 仅组合筛选时无额外全量说明','',d.filter_note.text())
    run.check('P16 剔除前两款命中',[3,2,0],[stats.total,len(stats.hits),len(stats.pending)])
    run.check('P16 剔除考核后仅一款计入',[True,True],['缺货 1 / 有销 1' in d.total.text(),'剔除有销 1' in d.total.text()])
    run.check('P16 明细款',['001'],[r['sku'] for r in d.detail_rows])
    run.shot('02-店品日分母')
    export(owner,'03-门店缺货率',['001','003'])
    store_filter=d.joined_report.options()
    d=switch(1,'P17 门店切大仓')
    owner=run.win.warehouse_stockout
    run.check('P17 未沿用门店条件',{},d.joined_report.options())
    run.log(d.total.text())
    run.shot('04-大仓全量')
    show_tab(d.tabs,2)
    stable(owner)
    apply(d.joined,'supplier_code','in','S1')
    stable(owner)
    apply(d.joined,'stock','le','0')
    stable(owner)
    run.log(d.total.text())
    stats=d.joined.session.result
    run.check('P17 仅组合筛选时无额外全量说明','',d.filter_note.text())
    run.check('P17 按仓按供应商命中两款',[9,2,0],[stats.total,len(stats.hits),len(stats.pending)])
    run.check('P17 未挪用门店分母',True,'缺货 2 / 剩余支数 2' in d.total.text())
    run.check('P17 明细款',['001','002'],sorted(d.tables[2].item(i,2).text() for i in range(d.tables[2].rowCount())))
    run.shot('05-仓品日分母')
    export(owner,'06-大仓缺货率',['001','002'],True)
    wh_filter=d.joined_report.options()
    for repeat in (1,2):
        s=switch(0,f'P16 返回门店 {repeat}')
        run.check(f'P16 门店独立条件与结果 {repeat}',[2,store_filter,['001']],
                  [s.tabs.currentIndex(),s.joined_report.options(),[r['sku'] for r in s.detail_rows]])
        run.shot('06-切回门店-'+str(repeat))
        d=switch(1,f'P17 再进大仓 {repeat}')
        run.check(f'P17 大仓独立条件与结果 {repeat}',[2,wh_filter,['001','002']],
                  [d.tabs.currentIndex(),d.joined_report.options(),sorted(d.tables[2].item(i,2).text() for i in range(d.tables[2].rowCount()))])
        run.shot('06-切回大仓-'+str(repeat))
    click(d.joined.clear_button)
    stable(owner)
    apply(d.joined,'product_tags','all','冷链','日配')
    stable(owner)
    run.check('P17 日配整行剔除',[True,True],['缺货 0 / 剩余支数 0' in d.total.text(),'剔除 1' in d.total.text()])
    run.shot('07-标签交集不撤销剔除')
    click(d.clear_btn)
    stable(owner)
    enter(d.search,'零库存 负库存')
    for mode,expected in [('phrase',0),('some',2),('words',0)]:
        if mode!='phrase':pick(d.search_mode,mode)
        click(d.query_btn)
        stable(owner)
        run.check('P17 关键词 '+d.search_mode.currentText(),expected,d.tables[2].rowCount())
        run.shot('08-关键词-'+mode)


def stores_admission(run):
    from product_strategies_smoke import stores
    from unittest.mock import patch
    from PySide6.QtWidgets import QFileDialog
    from openpyxl import load_workbook
    from joined_fields import column_key
    import admission
    win=run.win
    run.report.update(entry='门店档案 → 导出名单 → 新建档案 → 从已有目录建档 → 商品准入管理 → 门店拒收清单',
                      injection='隔离4店及本地拒收样本，文件选择窗口固定到验收目录')
    stores(win,4)
    vals={'QA01':{'refusals':{'001':{'name':'饼干','reason':'本店滞销','active':True},'002':{'name':'香草饼干','reason':'临时拒收','active':True},'003':{'name':'水果','reason':'已解除','active':False}}},
          'QA02':{'refusals':{'001':{'name':'饼干','reason':'临时拒收','active':True}}}}
    path=win.work_repository.path
    admission.save(path,vals,{s:{} for s in vals})
    saved=lambda:{s:admission.snapshot(path,s)['record'] for s in vals}
    original=saved()
    run.nav('stores')
    page=win.store_profile_scene
    run.wait(lambda:len(page.visible)==4,'4店已载入')
    bar=page.joined
    run.shot('01-门店档案')
    apply(bar,'missing','all','单店目标SKU数','参考门店模板')
    run.check('P20 两个档案缺失字段同时命中',['QA01','QA02','QA03','QA04'],sorted(r['code'] for r in page.visible))
    with patch('product_strategies.Repository.active_stores',side_effect=ValueError('模拟读取策略失败')):
        apply(bar,'strategy','in','未配置')
    run.check('U10 门店查策略失败保留原结果且不可导出',[4,False,True],
              [len(page.visible),page.export_button.isEnabled(),'读取策略失败' in bar.session.error])
    run.shot('01a-策略查询失败禁止导出')
    about_menu(run,bar.summary,'重试上次查询')
    run.check('P20 只读核实四店未配置商品策略',[4,True,''],[len(page.visible),page.export_button.isEnabled(),bar.session.error])
    apply(bar,'member_plans','empty')
    run.check('P20 本地计划明确空集可单独筛选',4,len(page.visible))
    run.shot('01b-三组未配置条件')
    click(bar.clear_button)
    apply(bar,'city','in','临沂市')
    run.check('P20 城市按店',['QA01','QA02'],sorted(r['code'] for r in page.visible))
    chooser=find(page.board,'选择',text=True)
    about_menu(run,chooser,'勾选全部筛选结果')
    run.check('P20 勾选两店',{'QA01','QA02'},page.model.checked)
    apply(bar,'city','in','日照市')
    apply(bar,'store_type','in','MINI')
    run.check('P20 门店命中1、筛选外选中2',[['QA03'],['QA01','QA02']],
              [[r['code'] for r in page.visible],sorted(page.model.checked)])
    run.shot('02-筛选与已选')
    def export(name,expected):
        path=run.root/(name+'.xlsx')
        with patch.object(QFileDialog,'getSaveFileName',return_value=(str(path),'Excel')):click(page.export_button)
        wb=load_workbook(path,data_only=True,read_only=True)
        try:
            rows={s.title:list(s.values) for s in wb}
            dump(run.root/(name+'.json'),rows)
            run.check(name+'逐键',expected,sorted({v for sheet in rows.values() for row in sheet for v in row if v in vals or v in ('QA03','QA04')}))
        finally:wb.close()
        return rows
    export('03-导出已选',['QA01','QA02'])
    about_menu(run,chooser,'清空勾选')
    output=export('04-导出筛选',['QA03'])
    run.check('P20 门店Excel注明组合范围',True,'组合筛选' in str(output))
    click(bar.clear_button)
    def new(editor):
        def directory(d):
            apply(d.joined,column_key('门店编码'),'in','QA02','QA03')
            run.check('P20 建档目录',['QA02','QA03'],sorted(r[1] for r in d.rows))
            run.shot('05-从目录选择',d)
            click(find(d,'取消',text=True))
        run.modal(lambda:click(find(editor,'从已有目录建档',text=True)),directory,
                  match=lambda w:w.objectName()=='storeDirectoryPicker')
        editor.reject()
    run.modal(lambda:click(find(page,'新建档案',text=True)),new,match=lambda w:hasattr(w,'method'))
    run.nav('admission')
    tabs=win.configuration_scenes['admission'].tabs
    click(tabs.controls['门店拒收清单'])
    ref=tabs.views['门店拒收清单']
    run.wait(lambda:bool(ref.data),'商品准入拒收')
    run.check('P23 默认有效拒收',3,len(ref.filtered))
    apply(ref.joined,column_key('门店编码'),'in','QA01')
    apply(ref.joined,column_key('商品编码'),'in','001','003')
    run.check('P23 交集排除已解除',[('QA01','001')],[(r[0],r[2]) for r in ref.filtered])
    run.shot('06-交集保留有效状态')
    click(ref.joined.logic)
    run.check('P23 并集去重仍排除解除',3,len(ref.filtered))
    run.check('P23 不改准入事实',True,original==saved())
    run.shot('07-拒收并集')


def whole(run):
    from unittest.mock import patch
    from PySide6.QtWidgets import QFileDialog
    from lifecycle_batch_ui import BatchImport
    import normal_orders, normal_exports, work_repository
    from joined_fields import column_key
    import openpyxl
    before=signed_cases(run,2)
    run.report['entry']='订单跟踪 → 门店回传 → 勾选原仓单 → 导入门店回传单 → 仅查询3款'
    run.report['injection']='制备原签发单，门店回传静态填写，模拟文件选择。最后取消，不保存。'
    source=normal_orders.Repository(run.win.work_repository).get(work_repository.today(),'QA01')
    f=run.root/'QA01-HB.xlsx'
    normal_exports.export(source,f,warehouse='河北仓')
    wb=openpyxl.load_workbook(f)
    s=wb['中心仓动销补货清单']
    run.check('单仓原始行数',12,s.max_row-1)
    for i in range(2,s.max_row+1):s.cell(i,17).value=3
    wb.save(f)
    wb.close()
    order_listing(run)
    desk=run.win.fulfillment
    click(desk.nav['return'])
    p=desk.current
    def idle():return not p.reader.active and not p.reader.pending and getattr(p,'applied_request',None) is not None
    run.wait(idle,'门店回传列表')
    bar=p.joined
    apply(bar,'shop','in','QA01')
    settled(run,bar)
    apply(bar,'warehouse','in','河北仓')
    settled(run,bar)
    run.check('选中原仓单',[('QA01','河北仓')],[(r['store'],r['warehouse']) for r in p.records])
    click(p.layout_bridge.buttons['勾选本页'])
    run.shot('02-按店仓定位')
    with patch.object(QFileDialog,'getOpenFileNames',return_value=([str(f)],'Excel')):
        click(p.primary_actions[0])
        def opened():
            return next((q for q in run.app.topLevelWidgets() if q.isVisible() and isinstance(q,BatchImport)),None)
        run.wait(opened,'回传导入')
        d=opened()
        pause(150)
        if not d.read_ready:click(find(d,'选择文件',text=True))
        run.wait(lambda:not d.busy and d.read_ready,'回传识别')
        pause(350)
        if d.pages.currentIndex()==0:click(d.preview_btn)
        run.wait(lambda:d.pages.currentIndex()==1,'整单核对')
    from copy import deepcopy
    original=deepcopy(d.plan)
    v=d.review
    run.check('回传列表原单',12,v.model.rowCount())
    run.shot('03-整单12款',d)
    items={f'{i:06}' for i in (13,16,24)}
    apply(v.joined_goods.active,column_key('商品编码'),'in',*sorted(items))
    run.check('U08 仅看3款',items,{v.model.rows[i][2] for i in v.model.indices})
    run.check('U08 正式单据仍为1张12款',[1,12,True],[v.review_count,len(d.plan['plans'][0]['payload']['rows']),original==d.plan])
    run.shot('04-筛选3款未拆单',d)
    run.check('U08 视图份数与商品行数明确',True,'3 / 12' in v.view_scope.text())
    click(find(v,'返回文件范围',text=True))
    pause(220)
    apply(d.joined_files,'lines','gt','12')
    run.check('U08 源文件筛选无命中保留已纳入项',True,'含筛选外 1 项' in d.preview_btn.text())
    run.shot('05-原文件核对范围',d)
    click(find(d,'取消',text=True))
    pause(180)
    end=signed_proof(run)
    dump(run.root/'回传前后.json',dict(before=before,after=end))
    run.check('回传取消后原业务数据不变',before,end)



def activity(run):
    from joined_fields import column_key
    from warehouse_new_ui import NewWarehouseProducts
    from holiday_scene_ui import SceneDialog
    catalog_seed(run,11)
    for k,wh in [('QA01','河北仓'),('QA02','山东仓')]:
        run.win.catalog_repository.save_route(k,{'primary':wh,'secondary':None})
    run.report['entry']='日常补货 → 准备数据 → 45天新品 / 节假日与活动 → 选门店 → 按标签选商品 → 已设店品'
    run.report['sample']='QA01 河北、QA02 山东；11 款两仓，11 号河北节庆、山东饮料，06 标签未知，幅度 30%'
    run.nav('daily')
    run.shot('01-准备数据')
    def recent(d):
        original={r[0] for r in d.groups['新品']}
        run.check('P05 冻结动态新品',11,len(original))
        apply(d.joined,'age','eq','0')
        run.check('P05 入库当天',11,d.table.rowCount())
        apply(d.joined,column_key('SKU'),'in','000001','000011')
        run.check('P05 筛两款不改导出全仓11款',[2,11],[d.table.rowCount(),len(d.groups['新品'])])
        run.shot('02-新品按仓',d)
        from PySide6.QtWidgets import QMessageBox
        from unittest.mock import patch
        import openpyxl
        path=run.root/'全仓新品.xlsx'
        with patch('export_locations.save_file',return_value=(str(path),'Excel')):
            run.modal(lambda:click(d.export_button),lambda w:click(w.buttons()[0]),match=lambda w:isinstance(w,QMessageBox))
        book=openpyxl.load_workbook(path,read_only=True)
        try:
            run.check('P05 全仓新品导出逐键',original,{row[0] for row in book.active.iter_rows(min_row=2,values_only=True)})
        finally:book.close()
        QTest.keyClick(d,Qt.Key_Escape)
    b=find(run.win,'45天新品',text=True)
    run.modal(lambda:about_menu(run,b,'山东仓'),recent,match=lambda d:isinstance(d,NewWarehouseProducts))
    def inspect(d):
        apply(d.shops.joined,column_key('编码'),'in','QA01','QA02')
        click(d.shops.all_matches)
        run.check('活动门店原勾选',{'QA01','QA02'},set(d.shops.checked))
        show_tab(d.tabs,1)
        bar=d.skus.joined
        apply(bar,column_key('商品标签'),'all','饮料','节庆')
        run.check('P06 不拼接跨仓标签',{'000001','000009'},set(d.skus.matches))
        run.check('P06 同仓未知保留待核',['000006'],list(bar.session.result.pending))
        run.shot('03-同仓双标签',d)
        apply(bar,column_key('商品标签'),'any','饮料')
        click(d.skus.all_matches)
        products={'000001','000003','000008','000009','000011'}
        run.check('P06 候选5款',products,set(d.skus.checked))
        click(d.pct)
        QTest.keyClick(d.pct,Qt.Key_A,Qt.ControlModifier)
        QTest.keyClicks(d.pct,'30')
        QTest.keyClick(d.pct,Qt.Key_Tab)
        run.shot('04-店品候选',d)
        click(find(d,'批量应用到勾选店品',text=True))
        expected={(s,k) for s in ('QA01','QA02') for k in products}-{('QA01','000011')}
        run.check('P06 逐店复核河北 11 不在范围',expected,set(d.lines))
        run.check('P06 候选10设置9跳过1',True,all(x in d.status.text() for x in ('10 个店品','设置 9 行','跳过 1 行')))
        apply(d.target_query,column_key('SKU'),'in','000011')
        run.check('P06 已设店品只看1保留9',[1,9],
                  [sum(not d.targets.isRowHidden(i) for i in range(d.targets.rowCount())),len(d.lines)])
        run.shot('05-实际供货仓复核',d)
        QTest.keyClick(d,Qt.Key_Escape)
    run.modal(lambda:click(run.win.scene_btn),inspect,match=lambda d:isinstance(d,SceneDialog))
