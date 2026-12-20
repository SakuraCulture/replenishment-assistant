"""Additional Windows checks using the isolated daily continuity fixture only."""
import time
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import patch

from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QAbstractButton

from daily_continuity_smoke import require, stamp, visible


def click_at(a, control, pos, text):
    top = control.window()
    pt = control.mapTo(top, pos)
    hit = top.childAt(pt)
    require(control.isVisible() and control.isEnabled() and
            (hit is control or (hit and control.isAncestorOf(hit)) or
             (top is control and hit is None and control.rect().contains(pt))), text)
    row = dict(index=len(a.ledger)+1, stage=a.stage, action=text, window=top.windowTitle(),
               x=pt.x(), y=pt.y(), trigger=False, at=stamp(), business=False, exception=False)
    a.ledger.append(row)
    a.log(text)
    if getattr(a,'paint_trace',None):
        a.paint_trace.begin(control,row,pos)
    begin = time.perf_counter()
    QTest.mouseClick(control, Qt.MouseButton.LeftButton, pos=pos)
    row.update(trigger=True, elapsed_ms=round((time.perf_counter()-begin)*1000, 2))
    a.pump(60)


def pick(a, table, row, label, column=0):
    index = table.model().index(row, column)
    table.scrollTo(index)
    a.pump()
    rect = table.visualRect(index).intersected(table.viewport().rect())
    require(rect.isValid(), label)
    def evidence():
        i=table.model().index(row,column)
        return dict(row=row,column=column,current=table.currentIndex()==i,
                    selected=table.selectionModel().isSelected(i),checked=str(i.data(Qt.CheckStateRole)),
                    display=str(i.data(Qt.DisplayRole))[:88])
    before=evidence()
    n=len(a.ledger)
    click_at(a, table.viewport(), rect.center(), label)
    after=evidence()
    a.ledger[n].update(cell_before=before,cell_after=after,
                       already_active=before==after and before['current'] and before['selected'])


def navigate(a, key):
    bar = a.win.navigation
    button = bar.buttons[key]
    bar.scroll.ensureWidgetVisible(button)
    a.pump()
    a.press(button)


def handoff(a):
    w = a.win
    a.stage = '准备历史定时作业'
    past = a.schedule(sorted((a.root/'sample/sales').glob('*.xlsx')), previous=True)
    a.sign()
    footer = w.signing_footer
    signed = footer.receipt['id']
    keys = {(x['oid'], x['warehouse']) for x in footer.successful_heads()}
    today = w.job_day
    a.mark('本日签发有两张回执且业务日不同', len(keys)==2 and past['day']!=today,
           today=today, earlier=past['day'], receipt=signed, heads=sorted(keys))
    a.stage = '定时工作台接手历史'
    navigate(a, 'timed')
    timed = a.wait(lambda:w.timed_workbench.window, '定时工作台', 10)
    tabs = timed.tabs.tabBar()
    click_at(a, tabs, tabs.tabRect(2).center(), '全部运行')
    a.wait(lambda:any(row[4]==past['id'] for row in timed.collect_rows), '找到原运行', 15)
    idx = next(i for i,r in enumerate(timed.collect_rows) if r[4]==past['id'])
    pick(a,timed.collect_runs,idx,'选历史定时批次')
    a.shot(timed,'原任务')
    a.press(visible(timed,'打开原工作页'))
    d = a.wait(lambda:w.scheduled.dialog, '历史任务详情', 10)
    a.wait(lambda:d.selected() and d.selected()['id']==past['id'], '定位原运行', 12)
    a.shot(d,'核对已完成门店')
    a.press(d.run_actions['核对已完成门店'])
    a.wait(lambda:w.job_day==past['day'] and not d.isVisible(), '读取历史批次', 20)
    if timed.isVisible():
        QTest.keyClick(timed, Qt.Key.Key_Escape)
    a.pump(180)
    a.shot(w, '历史批次')
    flags = {key:dict(visible=b.isVisible(), enabled=b.isEnabled())
             for key,b in [('回传',footer.import_returns),('进度',footer.followup),
                           ('导出',footer.results),('文件夹',footer.folder)]}
    a.mark('历史批次只读，无当日回执及可操作的错误入口', w.readonly and
           w.scheduled_source_run==past['id'] and not footer.receipt and
           all(not f['enabled'] for f in flags.values()), controls=flags, day=w.job_day,
           readonly=bool(w.readonly), run=w.scheduled_source_run, footer=footer.summary.text())
    a.stage = '重开今天已签发草稿'
    navigate(a,'home')
    a.press(w.home_console.resume_btn)
    a.wait(lambda:w.job_day==today and not w.worker, '恢复今日草稿', 20)
    a.pump(300)
    a.shot(w,'今日草稿')
    current = {(x['oid'], x['warehouse']) for x in footer.successful_heads()}
    a.mark('恢复原回执、仓单范围及已签状态，无虚假未保存', not w.readonly and not w.job_dirty
           and current==keys and footer.receipt['id']==signed and footer.followup.isVisible()
           and all(w.production.fully_signed(c) for c in w.results), heads=sorted(current),
           dirty=bool(w.job_dirty), signed=list(w.production.signed),
           receipt=(footer.receipt or {}).get('id'), status=w.status.text())
    navigate(a,'home')
    a.pump(600)
    titles = [d.title for d in a.board.decisions.values()]
    a.shot(w, '首页已签状态')
    a.mark('首页没有重复审核', '补货结果待审核' not in titles, decisions=titles)
    a.press(w.home_console.resume_btn)
    a.wait(lambda:footer.followup.isVisible(), '原回传进度入口', 15)
    a.press(footer.followup)
    a.wait(lambda:a.desk.stage=='return' and a.desk.current.table.isEnabled() and
           len(a.desk.current.records)==2, '按本批两仓定位', 12)
    actual = sorted((x['oid'], x['warehouse']) for x in a.desk.current.fixed_scope)
    a.mark('原进度只跟原仓单', actual==sorted(keys), actual=actual)
    a.shot(w, '原签发回传进度')


def exercise(a, stack):
    if a.scenario=='handoff':
        return handoff(a)
    a.sign()
    stack.enter_context(patch('catalog_session_ui.manager', lambda *_:SimpleNamespace(session=a.jst)))
    if a.scenario in ('zero-rows', 'no-demand'):
        return zero_rows(a)
    if a.scenario=='large-return':
        a.jst.trial_product = {
            item['warehouse']:(sku,float(value['price']))
            for item in a.orders.values() for sku,value in item['feedback'].items() if value['confirmed']}
    a.feedback(a.n)
    if a.scenario=='large-return':
        return
    a.next_action('聚水潭下单','核对并下单',80)
    if a.scenario in ('merge-wait','mixed-payment'):
        return merge(a,stack)
    a.submit(a.n)
    return payment(a)


def zero_rows(a):
    import openpyxl
    for index, path in enumerate(a.selection):
        book = openpyxl.load_workbook(path)
        try:
            sheet = book['中心仓动销补货清单']
            row = 2
            if a.scenario == 'zero-rows':
                row, = [i for i in (2,3) if str(sheet.cell(i,5).value).startswith('88')]
            sheet.cell(row,17).value = 0 if index==0 else None
            book.save(path)
        finally:
            book.close()
    a.result['zero_checks'] = {}
    a.feedback(a.n)


def verify_zeros(a, d, name):
    rows = d.stats_model.rows
    counts = [sum(int(row[i]) for row in rows) for i in range(2,7)]
    a.mark(name+'两张原单，明确零、空白各一行，无清单外确认', len(rows)==2 and
           counts==[4 if a.scenario=='zero-rows' else 2,1,1,0,0] and not d.extra_ack.isVisible(), rows=rows,
           visible=d.extra_ack.isVisible(), counts=counts)
    a.result['zero_checks'][name] = counts


def select_warehouse(a, d, wh):
    from PySide6.QtCore import QPoint
    for i, row in enumerate(d.records):
        item = d.table.item(i,0)
        if (item.checkState() == Qt.CheckState.Checked) != (row['warehouse']==wh):
            d.table.scrollToItem(item)
            a.pump()
            rect = d.table.visualItemRect(item)
            pt = QPoint(rect.left()+9, rect.center().y())
            click_at(a,d.table.viewport(),pt,'调整勾选 · '+row['warehouse'])
    a.mark('只勾选'+wh, [r['warehouse'] for r in d.selected()]==[wh])


def counts(a):
    from collections import Counter
    return dict(Counter(row[0] for row in a.jst.calls))


def merge(a, stack):
    from jst_auto_order_ui import Orders
    original = a.jst.order
    blocked = [True]

    def respond(action,spec,args):
        answer = original(action, spec, args)
        if action=='order.import':
            key = args['online']
            record = a.jst.orders[key]
            return {'dispatched': True, 'receipt': dict(
                online=key, binding=record['binding'], success_count=1, fail_count=0,
                text='成功条数：1，失败条数：0', observed_at=datetime.now(timezone.utc).isoformat(timespec='milliseconds').replace('+00:00','Z'))}
        if (action=='order.lookup' and answer.get('found') and blocked[0]
                and answer['binding']['warehouse']=='山东仓'):
            return dict(answer, status='exception', native_status='异常', exception_kind='waiting_merge',
                        buyer_check='unavailable', contact_ok=False)
        return answer

    stack.enter_context(patch.object(a.jst, 'order', respond))
    d = a.wait(lambda:a.view(Orders),'聚水潭授权',15)
    a.wait(lambda:not d.busy and d.buttons['submit'].isEnabled(),'核对后可授权',20)
    a.shot(d,'双仓授权')
    a.press(d.buttons['submit'],decision=True)
    a.wait(lambda:not d.busy and len(a.jst.orders)==2, '两仓首次提交完成', 25)
    a.pump(250)
    a.shot(d,'山东异常河北正常')
    rows = {r['warehouse']:r for r in d.records}
    sd,hb = rows['山东仓'], rows['河北仓']
    key = sd['online']
    internal = a.jst.orders[key]['internal']
    hint = d.exception_hint.text()
    a.mark('山东异常未绑，原号、内部号、企业、原因和下一步均可见', not sd['internal']
           and d.exception_hint.isVisible() and all(word and word in hint for word in (
               '等待订单合并','已受理','山东仓',sd['company'],sd['shop'],key,internal,'订单 → 订单',d.buttons['recover'].text())),
           stage=sd['stage'], hint=hint, calls=counts(a))
    a.mark('同店河北仓可独立办理实付，山东不进入', hb['internal']==a.jst.orders[hb['online']]['internal']
           and set(d.payment_ready)=={hb['online']}, hb=hb['internal'], ready=sorted(d.payment_ready))
    select_warehouse(a,d,'山东仓')
    a.mark('等待合并只能核对原号，不可重复制表提交', d.buttons['recover'].isEnabled()
           and not any(d.buttons[x].isEnabled() for x in ('submit','preview')))
    before = counts(a)
    a.press(d.buttons['recover'])
    a.wait(lambda:not d.busy and counts(a)['order.lookup']>before['order.lookup'], '异常时查原单', 20)
    a.shot(d,'原单复查仍待核')
    a.mark('异常持续时只续查', d.exception_hint.isVisible() and counts(a)['order.import']==2
           and counts(a)['order.preview']==before['order.preview'], before=before, after=counts(a))
    if a.scenario=='mixed-payment':
        QTest.keyClick(d,Qt.Key.Key_Escape)
        a.wait(lambda:not a.view(Orders),'保留原单待核并回到履约',10)
        a.jst.orders[hb['online']]['native_status']='发货中(打单拣货)'
        mixed(a, hb)
        return lookup(a, key, internal, hb)
    blocked[0] = False
    a.press(d.buttons['recover'])
    a.wait(lambda:not a.view(Orders),'原异常解除后核准并自动返回',20)
    from jst_auto_order_store import list_orders
    actual = {x['online']: x['internal'] for x in list_orders(a.path)}
    a.mark('平台恢复后原号和原明细核准，全程各导入一次，无审核', actual=={
        online:r['internal'] for online,r in a.jst.orders.items()} and counts(a)['order.import']==2
        and not counts(a).get('order.audit'), actual=actual,calls=counts(a))
    a.shot(a.win, '原单恢复后')
    old_task(a)


def old_task(a):
    from allocation_visit import AllocationVisit
    a.stage='重看后台旧分配'
    control = a.win.browser_status.background
    a.press(control)
    page = a.wait(lambda:a.center.window, '后台作业中心',10)
    a.pump(200)
    checks = [(i.title, i.state) for i in page.rows if isinstance(i.route,AllocationVisit)
              or i.key and i.key[0]=='jst-order-preview']
    i = next(n for n,t in enumerate(page.rows) if isinstance(t.route,AllocationVisit))
    a.mark('已保存分配和已提交下单预览退出待人工', len(checks)>=2 and
           all(state=='COMPLETE' for _,state in checks), jobs=checks)
    pick(a,page.table,i,'定位原分配记录')
    a.shot(page,'后台作业原记录')
    before = counts(a)
    size = len(page.rows)

    def inspect():
        dialog = a.app.activeModalWidget()
        if not dialog or not dialog.windowTitle().startswith('聚水潭分配依据') or seen:
            return
        seen.append(True)
        try:
            from PySide6.QtWidgets import QPlainTextEdit, QComboBox
            evidence = next(b for b in dialog.findChildren(QPlainTextEdit)
                            if b.accessibleName()=='原分配对应的平台单据')
            choices = next(b for b in dialog.findChildren(QComboBox) if b.isVisible())
            a.shot(dialog,'只读分配依据')
            links = [evidence.toPlainText()]
            QTest.keyClick(choices, Qt.Key.Key_Down)
            a.pump()
            links.append(evidence.toPlainText())
            a.shot(dialog,'另一仓原单')
            a.mark('切仓显示各自的原线上号与对应内部号', evidence.isReadOnly()
                   and len(set(links))==2 and all(sum(k in line and row['internal'] in line
                   for line in links)==1 for k,row in a.jst.orders.items()), records=links)
            controls = [b.text() or b.accessibleName() for b in dialog.findChildren(QAbstractButton)
                        if b.isVisible() and b.isEnabled()]
            a.mark('原分配只有查看和下载，没有刷新与重新确认', not any(
                s in c for c in controls for s in ('确认生成','刷新库存','预览库存分配')),
                available=controls)
            a.press(next(b for b in dialog.findChildren(QAbstractButton)
                         if b.accessibleName()=='关闭' and b.isVisible()))
        except BaseException:
            import traceback
            a.modal_error = traceback.format_exc()
            dialog.reject()

    from PySide6.QtCore import QTimer
    seen = []
    timer = QTimer(page)
    timer.timeout.connect(inspect)
    timer.start(90)
    try:
        a.press(page.open_btn)
        a.wait(lambda:seen,'原作业打开当时依据',10)
    finally:
        timer.stop()
    a.pump(300)
    a.mark('重看原分配新增导出、导入、后台任务均为零',
           before==counts(a) and size==len(a.center.items), before=before,
           after=counts(a), before_items=size,after_items=len(a.center.items))


def no_demand(a):
    a.wait(lambda:a.stage_count('return')==2, '原回传保存完成', 15)
    a.pump(1200)
    a.shot(a.win,'零需求回传后')
    text = a.win.status.text()
    a.mark('明确零和空白两张均为本轮无需求，不下发、不触发库存导出',
           '2 张仓单本轮无需求' in text and not a.bridge.quick_issue.isVisible() and not a.jst.calls,
           message=text, records=[(x.get('status'),x.get('next')) for x in a.page.records],
           guidance=a.desk.guidance.text(), calls=counts(a))


def payment(a):
    from fulfillment_data import GROUPS
    from lifecycle_ui import Review
    nav = a.desk.nav
    a.stage='付款采购子筛选'
    a.wait(lambda:a.desk.current.table.isEnabled(), '下单后状态刷新', 20)
    a.press(nav['payment'])
    p = a.desk.current
    a.wait(lambda:p.table.isEnabled() and len(p.records)==2,'进入付款页',15)
    bridge = p.layout_bridge
    a.shot(a.win,'付款待办')
    row = next(i for i,group in enumerate(GROUPS['payment']) if group[0]=='purchase_review')
    pick(a,bridge.groups,row,'主动选择采购待授权或复核')
    a.wait(lambda:p.table.isEnabled() and p.count==0,'保留主动筛选',12)
    a.mark('用户主动查询空分组时不擅自改筛选', bridge.group_key()=='purchase_review',
           caption=bridge.groups.currentItem().text())
    a.shot(a.win,'保留手动筛选')
    a.press(nav['jst'])
    stock = a.desk.current
    a.wait(lambda:stock.data is not None and not stock.worker,'从分配看付款待办',15)
    a.shot(a.win,'分配页导航')
    a.mark('分配页显示付款采购待办两张', nav['payment'].text().split()[-1]=='2',
           badge=nav['payment'].text())
    a.press(nav['payment'])
    a.wait(lambda:p.table.isEnabled() and p.count==2 and len(p.records)==2,
           '切回付款自动显示有待办的分组',15)
    a.mark('旧采购空分组不再隐藏实付待办',bridge.group_key() in ('confirmation','pending'),
           selected=bridge.groups.currentItem().text(), rows=p.count, badge=nav['payment'].text())
    a.press(bridge.select_all)
    a.wait(lambda:len(p.checked)==2,'勾选两仓',10)
    a.shot(a.win,'重进后实付')
    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import QToolButton
    control, = (button for button in p.findChildren(QToolButton)
                if button.text() == '环节工具' and button.isVisible())
    menu = control.menu()
    def choose_payment():
        try:
            action, = (item for item in menu.actions() if item.text() == '核对聚水潭付款资料')
            require(action.isVisible() and action.isEnabled(), '原单核对不可用')
            a.shot(menu, '付款环节工具')
            click_at(a, menu, menu.actionGeometry(action).center(), action.text())
        except BaseException:
            import traceback
            a.modal_error = traceback.format_exc()
            menu.close()
    QTimer.singleShot(150, control, choose_payment)
    click_at(a, control, control.rect().center(), control.text())
    d = a.wait(lambda:a.view(Review), '实付资料就绪后自动打开', 15)
    a.shot(d,'实付必须人工确认')
    a.mark('两仓原单已带入，未勾选且不能保存', not d.complete.isChecked() and
           not d.save.isEnabled() and len(d.model.rows)==2 and not d.payment_differences,
           total=d.payment_total.text(), count=len(d.model.rows), save=d.save.isEnabled())
    from decimal import Decimal
    expected = sorted([[r['warehouse'], str(r['allocated']), str(r['allocated']), '0',
                        f"{Decimal(r['amount']):.2f}", '0.00', r['sku'], f"{Decimal(r['amount']):.2f}"]
                       for r in a.orders.values()])

    def compare(label):
        actual = sorted([[d.model.data(d.model.index(i, column)) for column in (1, 3, 4, 5, 6, 7, 8, 9)]
                         for i in range(d.model.rowCount())])
        a.mark(label, d.model.columnCount() == 16 and all(len(row) == 16 for row in d.model.rows)
               and actual == expected and not d.save.isEnabled() and not d.complete.isChecked(),
               expected=expected, actual=actual, columns=d.model.headers)
    compare('初次打开逐仓核对实配与付款')
    require(d.category.isVisible() and d.category.isEnabled(), '付款差异筛选不可操作')
    d.category.setFocus()
    QTest.keyClick(d.category, Qt.Key.Key_End)
    a.pump()
    a.mark('两仓均相符时差异为空', d.category.currentText() == '实配与付款差异'
           and d.model.rowCount() == 0, group=d.category.currentText())
    a.shot(d,'实配与付款差异')
    QTest.keyClick(d.category, Qt.Key.Key_Home)
    a.pump()
    require(d.category.currentText() == '全部', '未回到付款全范围')
    compare('从差异返回全部两仓金额未变')
    a.shot(d,'返回全部仍需确认')
    a.press(visible(d,'取消'))
    a.pump(250)
    a.mark('关闭核对没有实际付款或外部采购', a.stage_count('payment')==0 and
           not a.ax.calls, saved=a.stage_count('payment'), ax_calls=a.ax.calls)


def mixed(a,hb):
    from PySide6.QtCore import QTimer
    from lifecycle_ui import Review
    nav = a.desk.nav
    a.stage='一仓待核另一仓实付'
    a.wait(lambda:a.desk.current.table.isEnabled(), '回到本批', 15)
    a.press(nav['jst'])
    stock = a.desk.current
    a.wait(lambda:stock.data is not None and not stock.worker,'分配页刷新',15)
    a.shot(a.win,'异步下单回到分配')
    values = [nav[k].text() for k in ('jst','payment')]
    a.mark('山东原单待核、河北待付款，导航各一单', all(v.split()[-1]=='1' for v in values),
           badges=values)
    a.press(nav['payment'])
    p = a.desk.current
    a.wait(lambda:p.table.isEnabled() and len(p.records)==1,'付款页仅一个待办',15)
    bridge = p.layout_bridge
    a.shot(a.win,'本单实付入口')
    pick(a,p.table,0,'点河北原单',1)
    a.wait(lambda:bridge.next_btn.isVisible() and bridge.next_btn.isEnabled(),'处理本单可用',4)
    a.press(bridge.next_btn)

    def verify(label):
        d = a.wait(lambda:a.view(Review), label, 12)
        a.shot(d,label)
        keys = next(key for key,v in a.center.views.items() if v is d)
        a.mark(label+'只带入河北原单且需本人确认', keys[1]==(hb['online'],)
               and not d.complete.isChecked() and not d.save.isEnabled() and len(d.model.rows)==1,
               keys=keys, rows=len(d.model.rows), total=d.payment_total.text())
        a.press(visible(d,'取消'))
        a.pump(200)
    verify('处理本单直达实付核对')
    control = visible(p,'作业')
    menu = control.menu()
    def choose():
        try:
            item = next(x for x in menu.actions() if x.text()=='履约后台任务')
            click_at(a,menu,menu.actionGeometry(item).center(),item.text())
        except BaseException:
            import traceback
            a.modal_error = traceback.format_exc()
            menu.close()
    QTimer.singleShot(150,control,choose)
    click_at(a,control,control.rect().center(),'作业')
    dialog = a.desk.task_dialog
    a.wait(lambda:dialog.isVisible(),'进入履约后台任务',6)
    a.shot(dialog,'回读入口')
    a.press(visible(dialog,'核对回读付款资料'))
    verify('核对回读付款资料直达实付核对')
    a.mark('反复核对无重下单，无实付记录，无新采购',
           counts(a)['order.import']==2 and a.stage_count('payment')==0 and not a.ax.calls,
           calls=counts(a), saved=a.stage_count('payment'), ax_calls=a.ax.calls)


def lookup(a, sd, observed, hb):
    a.stage = '按聚水潭原号查仓单'
    before = counts(a)
    a.press(a.desk.nav['history'])
    page = a.desk.current
    a.wait(lambda:page.table.isEnabled(), '历史页初次就绪', 15)
    bridge = page.layout_bridge
    group = next(i for i in range(bridge.groups.count())
                 if bridge.groups.item(i).text().startswith('全部历史订单'))
    pick(a,bridge.groups,group,'全部历史订单')
    a.wait(lambda:page.table.isEnabled() and len(page.records)==2, '两仓都在查询范围', 15)
    for key, wh, label in [(sd,'山东仓','线上单号'),(hb['online'],'河北仓','线上单号'),
                            (observed,'山东仓','待核，未关联'),(hb['internal'],'河北仓','内部单号')]:
        click_at(a,page.search,page.search.rect().center(),'查询'+wh+label)
        QTest.keyClick(page.search,Qt.Key.Key_A,Qt.KeyboardModifier.ControlModifier)
        QTest.keyClicks(page.search,key)
        QTest.keyClick(page.search,Qt.Key.Key_Return)
        a.wait(lambda:page.table.isEnabled() and len(page.records)==1 and
               page.records[0]['warehouse']==wh and key in bridge.detail.reason.text(),
               '按原号命中'+wh, 12)
        record=page.records[0]
        a.shot(a.win,wh+label)
        a.mark(wh+label+'只定位该仓，不改变关联', label in bridge.detail.reason.text()
               and (wh!='山东仓' or not record['platform_tracking']['jst_numbers']),
               query=key, number=record['number'], hint=bridge.detail.reason.text())
    a.mark('查单不提交、不变更付款或采购', before==counts(a) and
           not a.stage_count('payment') and not a.ax.calls, before=before, after=counts(a))


def fill_from_trial(a, files):
    """Keep the isolated shop and receipt. Reapply the trial quantities by warehouse and SKU."""
    from decimal import Decimal
    import openpyxl
    seen = set()
    for file in files:
        book = openpyxl.load_workbook(file)
        sheet = book['中心仓动销补货清单']
        key = str(sheet.cell(2,2).value)+'|'+str(sheet.cell(2,19).value)
        expected = a.orders[key]['feedback']
        rows = set()
        total = Decimal(0)
        for i in range(2,sheet.max_row+1):
            sku = str(sheet.cell(i,5).value)
            require(sku in expected and sku not in rows, (key,sku))
            rows.add(sku)
            price = Decimal(expected[sku]['price'])
            require(Decimal(str(sheet.cell(i,16).value))==price, (key,sku,price))
            qty = expected[sku]['requested']
            sheet.cell(i,17).value = qty
            total += price * (qty or 0)
        a.mark('按仓按商品复用原回传数量和单价', rows==expected.keys() and key not in seen,
               store=key, lines=len(rows), amount=str(total))
        book.save(a.returns/file.name)
        book.close()
        seen.add(key)
    require(seen==a.orders.keys(),seen)
    a.selection = [str(p) for p in sorted(a.returns.glob('*.xlsx'))]
    a.result['operation_review'] = {}


def inspect_changes(a,dialog):
    from decimal import Decimal
    from PySide6.QtWidgets import QTableView
    rows = dialog.findChild(QTableView).model().rows
    total = sum(Decimal(r[4]) for r in rows)
    a.mark('山东运营更正前后数量、货值及普通数字格式', len(rows)==12 and
           sum(Decimal(r[2]) for r in rows)==44 and total==Decimal('378.20')
           and all(r[3]=='0' and r[5]=='0.00' for r in rows)
           and any(r[2]=='10' for r in rows), changes=rows)
    a.shot(dialog,'山东更正差异')
    a.press(visible(dialog,'进入运营签发核对'))


def inspect_store_review(a,dialog):
    data, = dialog.stats_model.rows
    wh = '山东仓' if data[0].endswith('-SD') else '河北仓'
    expected = a.orders['QA87001|'+wh]['feedback']
    values = [int(n) for n in data[2:7]]
    counts = [len(expected),sum(v['requested']==0 for v in expected.values()),
              sum(v['requested'] is None for v in expected.values()),0,0]
    if wh=='山东仓':
        counts[1] += 12
    a.mark(wh+'运营签发核对无误报', values==counts and not dialog.extra_ack.isVisible(),
           measured=values, expected=counts, header=data)
    a.result['operation_review'][wh] = data


def adjust(a):
    from PySide6.QtWidgets import QApplication
    from order_amendments_ui import Editor
    a.press(a.desk.nav['operations'])
    p = a.desk.current
    layout = p.layout_bridge
    a.wait(lambda:p.table.isEnabled() and len(p.records)==2, '两仓运营就绪',30)
    a.shot(a.win,'本轮两仓运营')
    row = next(i for i,h in enumerate(p.records) if h['warehouse']=='山东仓')
    pick(a,p.table,row,'定位山东仓',1)
    a.press(layout.adjust_operations)
    a.wait(lambda:any(v is not None for v in getattr(a.win,'stage_product_editors',{}).values()),
           '打开山东运营商品',20)
    d = next(v for v in a.win.stage_product_editors.values() if isinstance(v,Editor))
    require(d.head['warehouse']=='山东仓', d.head['number'])
    expected = a.orders['QA87001|山东仓']['feedback']
    change = [sku for sku,v in expected.items() if v['requested'] and not v['confirmed']]
    ten, = [sku for sku in change if expected[sku]['requested']==10]
    value = d.model.data(d.model.index(d.model.codes.index(ten),d.model.quantity))
    a.mark('拟运营数显示10', value=='10', value=value)
    a.shot(d,'运营拟确认数量')
    text = '\n'.join(sku+'\t0' for sku in change)
    # No use of the real Windows clipboard on the business desktop.
    with patch.object(QApplication,'clipboard',lambda:SimpleNamespace(text=lambda:text)):
        a.press(visible(d,'粘贴表格'))
    QTest.keyClicks(d.operator,'QA')
    QTest.keyClicks(d.reason,'QA trial - 12 SKUs')
    a.shot(d,'山东调整12款')
    a.press(d.review,decision=True)
    a.wait(lambda:a.stage_count('operations')==1 and p.table.isEnabled() and
           len(p.records)==1 and p.records[0]['warehouse']=='河北仓', '山东保存，剩河北',25)
    a.shot(a.win,'河北续办')
    a.press(layout.select_all)
    adopt = layout.buttons['采用回传并运营签发']
    a.wait(lambda:adopt.isEnabled() and len(p.checked)==1,'仅采用河北原回传',10)
    a.shot(a.win,'勾选河北只办理河北')
    a.mark('勾选河北后主按钮不再指向山东', adopt.objectName()=='primary' and
           not layout.next_scope.isVisible(), primary=adopt.text(),other=layout.next_scope.text())
    a.press(adopt)
    a.wait(lambda:a.stage_count('operations')==2 and len(a.result['operation_review'])==2,
           '两仓运营分别保存',30)
    a.wait(lambda:all(x.worker is None for x in a.center.items),'自动预览结束',45)
    a.shot(a.win,'运营结束待分配')
    a.mark('两仓清单完整，无平台下单', not counts(a).get('order.import') and
           a.stage_count('payment')==0, calls=counts(a))
    a.stage='逐仓确认本轮分配'
    navigate(a,'home')
    from PySide6.QtWidgets import QFrame, QLabel
    from jst_ui import GenerationDialog

    def action(wh):
        for panel in a.board.findChildren(QFrame, 'consoleTaskCard'):
            control = visible(panel, '确认库存分配')
            if control and any(wh in label.text() for label in panel.findChildren(QLabel)):
                return control

    for n, wh in enumerate(('山东仓','河北仓'),1):
        a.wait(lambda:action(wh),'首页按仓识别'+wh,15)
        a.shot(a.win,'按仓进入'+wh)
        a.press(action(wh))
        d = a.wait(lambda:a.view(GenerationDialog),'查看'+wh+'分配',15)
        a.wait(lambda:d.generate_btn.isEnabled(),'单仓确认可用',8)
        a.shot(d,wh+'本次分配')
        plan, = d.plan['payload']['plans']
        a.mark('按仓通知仅进入'+wh,plan['head']['warehouse']==wh, number=plan['head']['number'])
        a.press(d.generate_btn,decision=True)
        a.wait(lambda:not a.view(GenerationDialog),'确认后返回',20)
        a.wait(lambda:counts(a).get('order.preview')==n and all(
            i.worker is None for i in a.center.items),'聚水潭制表完成',30)
    a.shot(a.win,'仅制表不提交')
    a.mark('两仓各制表一次，未提交订单', counts(a)=={'sync.start':2,'order.preview':2},
           calls=counts(a))


def verify_review_pages(a, batch):
    """A separate offline exercise. Use the real pager and leave a narrow view selected."""
    from order_lifecycle import fingerprint
    from PySide6.QtGui import QAccessible
    review = batch.review
    model, pages = review.model, review.goods_pages
    complete = len(review.all_rows)
    before = fingerprint(batch.plan)
    require(complete > 400 and model.pages > 2 and model.page == 1, '分页样本应超过两页')
    require(len(model.indices) == complete and not review.save.isEnabled(), '核对开始时完整范围未确认')
    start = time.perf_counter()
    surface = QAccessible.queryAccessibleInterface(review.table)
    nodes = surface.childCount()
    require(0 < nodes <= (model.rowCount()+1)*(model.columnCount()+1), '明细辅助功能范围异常')
    for i in range(nodes):
        child = surface.child(i)
        if child is not None:
            child.text(QAccessible.Text.Name)
    access_ms = round((time.perf_counter()-start)*1000, 2)
    a.press(pages.next)
    require(model.page == 2 and model.index(0, 2).data() == str(review.all_rows[200][2]),
            '翻页后首行错位')
    a.shot(batch, '回传核对第二页')
    pages.jump.setFocus()
    QTest.keyClick(pages.jump, Qt.Key.Key_End, Qt.KeyboardModifier.ControlModifier)
    if model.page != model.pages:
        pages.jump.selectAll()
        QTest.keyClicks(pages.jump, str(model.pages))
        QTest.keyClick(pages.jump, Qt.Key.Key_Tab)
    a.pump(30)
    sku = str(review.all_rows[-1][2])
    require(model.page == model.pages and not pages.next.isEnabled()
            and model.index(model.rowCount()-1, 2).data() == sku, '最后一行错位')
    a.shot(batch, '回传核对末页')
    require(sku.isascii() and sku.isalnum(), '离线键盘样本编码')
    review.search.setFocus()
    QTest.keyClicks(review.search, sku)
    a.pump(35)
    a.shot(batch, '末页商品全局搜索')
    selected = len(model.indices)
    require(0 < selected < complete and model.page == 1 and any(
        str(model.rows[i][2]) == sku for i in model.indices), '全批搜索漏行')
    require(not review.save.isEnabled() and before == fingerprint(batch.plan),
            '翻页或搜索改变确认或保存范围')
    a.mark('翻页与筛选不改变回传保存范围', True, total=complete, matched=selected,
           documents=len(batch.plan['plans']), accessible=nodes, query_ms=access_ms)
