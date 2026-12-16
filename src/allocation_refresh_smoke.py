"""Window-level checks, reachable only in the isolated daily continuity fixture."""
from contextlib import closing
from types import SimpleNamespace
import sqlite3
import time
import traceback
from unittest.mock import patch

from PySide6.QtCore import QObject, QEvent, QPoint, Qt, QTimer
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QToolButton, QPushButton

from daily_continuity_smoke import require, stamp, visible
from daily_safety_smoke import click_at, counts, pick


def current(a):
    with closing(sqlite3.connect(a.path.resolve().as_uri()+'?mode=ro', uri=True)) as db:
        return {w:g for w,g in db.execute('SELECT warehouse,gid FROM jst_active')}


def tasks(a):
    return [i for i in a.center.items if i.key and i.key[0]=='jst-prepare']


def quiet(p):
    return not (p.reading or p.updates.in_flight or p.updates.pending or p.worker or p.reviewing)


def observe(a, editor):
    """Open the actual list before confirming the modeless allocation."""
    a.press(a.desk.nav['jst'])
    p = a.desk.current
    a.wait(lambda:p.data and len(p.records)==2 and quiet(p), '确认前查看两张待分配单', 15)
    require(p.table.topLevelItemCount()==1, p.count)
    t = p.table
    rect = t.visualItemRect(t.topLevelItem(0))
    click_at(a, t.viewport(), QPoint(rect.left()+9,rect.center().y()), '勾选两张待分配单')
    a.mark('保存前两张已勾选',len(p.chosen)==2 and not any(r['gid'] for r in p.records),
           rows=[(r['head']['number'],r['state']) for r in p.records], selection=sorted(p.chosen))
    a.shot(a.win,'分配保存前')
    a.observed = a.result['warehouse_events'] = []
    a.center.allocation_committed.connect(lambda event,owner:a.observed.append(
        dict(at=stamp(),event=event,from_here=owner is p)))
    editor.raise_()


def exercise(a, stack):
    a.sign()
    stack.enter_context(patch('catalog_session_ui.manager',lambda *_:SimpleNamespace(session=a.jst)))
    a.feedback(a.n)
    a.wait(lambda:tasks(a) and a.idle(), '制表结果返回', 25)
    if a.scenario=='warehouse-tasks':
        return scoped(a)
    p = a.desk.current
    a.stage = '库存分配自动更新'
    a.wait(lambda:quiet(p) and all(r['state']=='ready' for r in p.records),
           '原页主动收到两仓分配结果', 7)
    saved = current(a)
    a.mark('两仓提交后按原勾选更新，未等周期检查',
           len(a.observed)==2 and len(p.chosen)==2 and
           {r['event']['warehouse']:r['event']['gid'] for r in a.observed}==saved
           and {r['head']['warehouse']:r['gid'] for r in p.records}==saved,
           saved=saved, selected=sorted(p.chosen), timer_left=p.timer.remainingTime())
    a.shot(a.win, '两仓已分配并显示制表原因')
    notice = p.sheet_notice
    a.mark('两仓缺配送信息，原位显示原因，保留分配且未预览',
           notice.isVisible() and len(notice.shown)==2 and '买家' in notice.note.text()
           and '手机' in tasks(a)[0].message and counts(a)=={'sync.start':2},
           task=tasks(a)[0].message, banner=notice.note.text(), calls=counts(a))
    if a.scenario=='allocation-version':
        return other_connection(a,p,saved)
    return interactive(a,p,saved,stack)


def popup(a, control, handle):
    def act():
        d = a.app.activeModalWidget()
        try:
            if d is None:
                raise AssertionError('弹窗未出现')
            handle(d)
        except BaseException:
            a.modal_error = traceback.format_exc()
            if d is not None:
                d.reject()
    QTimer.singleShot(350, act)
    a.press(control)


def menu_action(a, page, title, name):
    tool = next(b for b in page.findChildren(QToolButton) if b.text()==title and b.isVisible())
    menu = tool.menu()
    def pick_action():
        try:
            act = next(k for k in menu.actions() if k.text()==name)
            require(act.isEnabled(), name)
            click_at(a, menu, menu.actionGeometry(act).center(), name)
        except BaseException:
            a.modal_error = traceback.format_exc()
            menu.hide()
    QTimer.singleShot(230, pick_action)
    click_at(a, tool, tool.rect().center(), title)


def scoped(a):
    from fulfillment_data import GROUPS
    from jst_auto_order_ui import Orders
    from jst_ui import GenerationDialog
    a.stage='付款采购按勾选查单'
    info = tasks(a)[0]
    a.mark('两店三仓单，甲店两仓缺店铺对应，乙店已有任务',
           info.state=='PARTIAL' and '店铺名称' in info.message
           and counts(a).get('order.preview')==1, presentation=info.message,calls=counts(a))
    a.press(a.desk.nav['payment'])
    page = a.desk.current
    b = page.layout_bridge
    a.wait(lambda:page.table.isEnabled(), '进入付款与采购', 12)
    idx = next(i for i,g in enumerate(GROUPS['payment']) if g[0]=='all')
    pick(a,b.groups,idx,'本环节全部')
    a.wait(lambda:page.table.isEnabled() and len(page.records)==3,'看到两店共三张待下单仓单',12)
    a.shot(a.win, '两店三张仓单')
    for code, n in [('QA87001',2),('QA87002',1)]:
        if a.desk.current is not page:
            a.press(a.desk.nav['payment'])
            a.wait(lambda:page.table.isEnabled(),'返回付款与采购',12)
            pick(a,b.groups,idx,'本环节全部')
        a.wait(lambda:page.table.isEnabled(), '可按门店筛选', 10)
        if page.checked:
            a.press(b.buttons['清空勾选'])
        page.search.setFocus()
        page.search.selectAll()
        QTest.keyClicks(page.search,code)
        QTest.keyClick(page.search,Qt.Key.Key_Return)
        a.wait(lambda:page.table.isEnabled() and len(page.records)==n and
               all(h['store']==code for h in page.records), '门店筛选 '+code,10)
        a.press(b.select_all)
        a.wait(lambda:page.table.isEnabled() and len(page.action_heads())==n, '勾选本店仓单',10)
        a.shot(a.win,'本店所选'+code)
        menu_action(a,page,'环节工具','自动下单任务')
        d = a.wait(lambda:a.view(Orders),'查所选仓单的自动下单任务',8)
        a.shot(d,'限定任务'+code)
        a.mark('仅看勾选仓单，无记录不回退到全店 '+code,
               not d.selected() and len(d.warehouse_scope)==n and
               (not d.records and '暂无下单任务' in d.scope_hint.text() if n==2 else
                len(d.records)==1 and d.records[0]['store']==code),
               rows=[r['number'] for r in d.records], instructions=d.scope_hint.text())
        a.press(d.close_btn)
        i = next(i for i,h in enumerate(page.records) if h['warehouse']=='河北仓')
        pick(a,page.table,i,'点河北仓单',1)
        h=page.records[i]
        a.mark('操作当前行，保留多选的区别 '+code, b.head['number']==h['number']
               and h['status']=='待下单', number=h['number'], gid=h.get('gid'), status=h['status'])
        before = counts(a)
        a.press(b.next_btn)
        a.wait(lambda:a.desk.stage=='jst' and a.desk.current.data and not a.desk.current.reading,
               '进入已分配下单环节',8)
        p=a.desk.current
        if n==2:
            a.wait(lambda:a.idle() and p.sheet_notice.isVisible(), '当前仓单制表原因',10)
            a.shot(a.win,'处理本单直达河北制表')
            a.mark('待下单不重开库存分配，只处理河北单',
                   len(p.records)==len(p.chosen)==1 and p.records[0]['gid']==h['gid'] and
                   not a.view(GenerationDialog) and '店铺名称' in p.sheet_notice.note.text()
                   and counts(a)==before, task=tasks(a)[0].message, calls=counts(a))
        else:
            d=a.wait(lambda:a.view(Orders), '已有任务直达原号',10)
            a.shot(d,'处理本单直达已有任务')
            a.mark('已有任务只打开原号，不重新预览或提交',
                   len(d.records)==1 and d.records[0]['number']==h['number'] and counts(a)==before,
                   online=d.records[0]['online'], calls=counts(a))
            a.press(d.close_btn)


class EnabledChanges(QObject):
    def __init__(self, page, report):
        super().__init__(page)
        self.events = report
        self.targets = {page.desk_layout.platform_btn:'准备平台预览', page.prepare_btn:'计算库存分配',
                        page.desk_layout.inspect_btn:'操作范围',page.reallocate_btn:'重新分配'}
        for control in self.targets:
            control.installEventFilter(self)

    def eventFilter(self, obj, event):
        if event.type()==QEvent.Type.EnabledChange:
            self.events.append((stamp(),self.targets[obj],obj.isEnabled()))
        return False


def interactive(a, p, saved, stack):
    from jst_auto_order_ui import Profiles
    from jst_order_dialogs import JobDetails
    import jst_auto_order
    btn = p.desk_layout.platform_btn
    meter = a.result['refresh'] = dict(requests=[],buttons=[],resets=[])
    listener = EnabledChanges(p, meter['buttons'])
    p.table.model().modelReset.connect(lambda:meter['resets'].append(stamp()))
    request = p.reader.request
    def monitor(req,done,*args):
        entry = dict(start=stamp(),probe=req.get('_if_current'))
        meter['requests'].append(entry)
        def receive(data):
            entry.update(end=stamp(),version_only=data is None)
            done(data)
        return request(req,receive,*args)
    stack.enter_context(patch.object(p.reader,'request',monitor))
    a.stage='空闲观察'
    a.shot(a.win,'空闲开始')
    begin=time.monotonic()
    a.wait(lambda:time.monotonic()-begin>16.4 and quiet(p), '跨五个原刷新周期及一次新版本检查',22)
    a.mark('无变化只查版本，不重画，不锁按钮', all(x.isEnabled() for x in listener.targets)
           and not meter['buttons'] and not meter['resets'] and meter['requests']
           and all(r.get('version_only') for r in meter['requests']),
           seconds=round(time.monotonic()-begin,2), queries=len(meter['requests']),
           resets=len(meter['resets']), toggles=len(meter['buttons']))
    a.shot(a.win,'空闲结束')
    a.stage='慢读途中重复点击'
    def slow_read(req, done, *args):
        def later(data):
            QTimer.singleShot(1600,p,lambda:done(data))
        return monitor(req,later,*args)
    prepare = jst_auto_order.prepare
    def slow_write(*args, **kwargs):
        time.sleep(.55)
        return prepare(*args, **kwargs)
    before = len(tasks(a))
    with patch.object(p.reader,'request',slow_read),patch.object(jst_auto_order,'prepare',slow_write):
        a.press(p.refresh_btn)
        a.wait(lambda:p.updates.in_flight, '保留一笔未送达的读取回执',4)
        click=a.ledger[-1]
        a.mark('手动刷新有即时反馈，不闪动清单',p.refresh_btn.text()=='刷新中'
               and click.get('feedback_text')=='刷新中' and click['feedback_ms']<=300,action=click)
        a.shot(a.win,'静默读取期间可操作')
        a.mark('读取中仍可办单',btn.isEnabled() and not p.reading and len(p.chosen)==2)
        a.press(btn)
        a.mark('制表期间只锁冲突操作',not btn.isEnabled() and p.desk_layout.inspect_btn.isEnabled())
        # A disabled button must ignore a second physical click. Do not
        # record this as a successful invocation in the action ledger.
        QTest.mouseClick(btn,Qt.MouseButton.LeftButton,pos=btn.rect().center())
        a.mark('重复点击未触发第二项作业',len(tasks(a))==before+1, enabled=btn.isEnabled())
        a.wait(lambda:a.idle() and quiet(p),'慢读结束及制表回执',12)
        a.mark('刷新完成，已恢复按钮文字',p.refresh_btn.text()=='刷新')
    a.mark('两次点击只新增一次制表，未向平台发出订单',
           len(tasks(a))==before+1 and btn.isEnabled() and len(p.chosen)==2 and
           counts(a)=={'sync.start':2}, before=before,after=len(tasks(a)),calls=counts(a))
    a.stage='制表原位修复'
    def details(d):
        require(isinstance(d,JobDetails),type(d))
        a.shot(d,'制表原因逐仓明细')
        a.mark('两仓单号及原因均可查看', d.model.rowCount()==2 and '买家' in d.reason.toPlainText(),
               rows=[(d.model.index(i,0).data(),d.model.index(i,1).data()) for i in range(2)])
        a.press(d.close_btn)
    popup(a,p.sheet_notice.details,details)
    filled = []
    def fill(d):
        require(isinstance(d,Profiles),type(d))
        code, wh = d.key()
        require(code=='QA87001' and wh not in filled,(code,wh))
        for k,v in dict(buyer='00012345',recipient='Sample',phone='01234567890',
                        province='SD',city='JN',district='LX',address='Sample1').items():
            d.fields[k].selectAll()
            QTest.keyClicks(d.fields[k],v)
        a.press(visible(d,'保存本仓收货资料'))
        a.mark(wh+'已补齐资料','已保存' in d.status.text(),message=d.status.text())
        a.shot(d,'补齐'+wh+'下单资料')
        filled.append(wh)
        a.press(visible(d,'关闭') or next(b for b in d.findChildren(QPushButton) if b.toolTip()=='关闭'))
    for n in (1,2):
        popup(a,p.sheet_notice.profile,fill)
        a.wait(lambda:btn.isEnabled() and quiet(p),'资料保存后保留原勾选',10)
        if n==2:
            a.press(p.sheet_notice.pick)
            a.mark('只勾选剩余待核仓单', len(p.chosen)==1 and next(iter(p.chosen))[1]==filled[-1])
        before = len(tasks(a))
        a.press(btn)
        a.wait(lambda:len(tasks(a))>before and a.idle() and quiet(p),'按原分配重新准备',20)
        a.shot(a.win,'补齐第'+str(n)+'仓')
        a.mark('补齐后每仓仅预览一次 '+str(n),
               counts(a)=={'sync.start':2, 'order.preview':n} and len(p.sheet_notice.shown)==2-n
               and current(a)==saved and not a.jst.orders, saved=current(a),calls=counts(a),
               reason=tasks(a)[0].message)


def other_connection(a,p,saved):
    from jst_exports import export_checked
    from jst_orders import cancel_generated
    a.stage='跨连接检查与旧勾选拦截'
    # Only a synthetic peer on the isolated copy. The window is not told of
    # these writes. It must discover the export via its ordinary version timer.
    start = time.monotonic()
    old = {r['head']['warehouse']:r['last_export'] for r in p.records}
    before = p.reader.generation
    a.shot(a.win,'异窗导出前')
    files = export_checked(a.path,[saved['河北仓']],a.root/'peer')
    require(len(files['files'])==1,files)
    def changed():
        return quiet(p) and next(r for r in p.records if r['head']['warehouse']=='河北仓')['last_export']!=old['河北仓']
    a.wait(changed, '版本变化后读到河北导出时间',21)
    now = {r['head']['warehouse']:r['last_export'] for r in p.records}
    a.shot(a.win,'异窗导出后自动更新')
    a.mark('独立连接导出只变河北时间，保留两张原勾选',
           p.reader.generation==before+1 and old['山东仓']==now['山东仓'] and
           current(a)==saved and len(p.chosen)==2 and p.desk_layout.platform_btn.isEnabled(),
           before=old, after=now, seconds=round(time.monotonic()-start,3), reads=p.reader.generation-before)
    a.press(a.desk.nav['payment'])
    token=p.reader.generation
    a.wait(lambda:a.desk.current.table.isEnabled(),'分配页后台暂停检查',8)
    a.mark('离开分配页停用检查',not p.timer.isActive() and not p.isVisible())
    export_checked(a.path,[saved['山东仓']],a.root/'peer')
    a.press(a.desk.nav['jst'])
    a.wait(lambda:quiet(p) and any(r['head']['warehouse']=='山东仓' and
           r['last_export']!=old['山东仓'] for r in p.records),'回到原页更新一次',6)
    a.pump(450)
    a.shot(a.win,'回到原页更新山东')
    a.mark('切回只发一次请求，不丢原勾选',p.reader.generation==token+1 and len(p.chosen)==2,
           reads=p.reader.generation-token,selection=sorted(p.chosen))
    # Make just one checked order stale before the next normal timer tick.
    hb=saved['河北仓']
    t=p.table
    root=t.topLevelItem(0)
    sd_item=next(root.child(i) for i in range(root.childCount()) if root.child(i).text(0).startswith('山东仓'))
    rect=t.visualItemRect(sd_item)
    click_at(a,t.viewport(),QPoint(rect.left()+9,rect.center().y()),'只保留河北勾选')
    require(len(p.chosen)==1 and next(iter(p.chosen))[1]=='河北仓',p.chosen)
    require(cancel_generated(a.path,[hb],'仅隔离回归：独立连接撤销未下单河北分配')==[hb],saved)
    require(next(r for r in p.records if r['head']['warehouse']=='河北仓')['gid']==hb, '应仍显示旧分配')
    before=len(tasks(a))
    a.shot(a.win,'旧勾选点击前')
    a.press(p.desk_layout.platform_btn)
    a.wait(lambda:a.idle() and quiet(p) and len(tasks(a))>before,'制表时重新校验',12)
    task=tasks(a)[0]
    a.mark('过期分配实时拦截，不预览、不提交、不改山东',
           task.state=='FAILED' and '已更新' in task.message and not p.chosen and
           counts(a)=={'sync.start':2} and current(a)=={'山东仓':saved['山东仓']},
           note=p.status.text(),task=task.message,saved=current(a),calls=counts(a))
    a.shot(a.win,'旧分配未发送')
