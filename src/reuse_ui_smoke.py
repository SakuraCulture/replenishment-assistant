"""UI acceptance for the validated synthetic, offline daily workbench."""
import time
import traceback

from PySide6.QtCore import Qt,QTimer
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QAbstractButton,QCheckBox,QLineEdit,QMessageBox,QMenu
from daily_continuity_smoke import require,visible


def press(a,d,text,decision=False):
    widget=visible(d,text) or next((b for b in d.findChildren(QAbstractButton)
        if b.isEnabled() and b.isVisible() and b.accessibleName()==text),None)
    require(widget,(text,d.windowTitle(),[b.text() for b in d.findChildren(QAbstractButton) if b.isVisible()][:20]))
    a.press(widget,decision=decision,name=text)


def modal(a,op,visit,match=None,*,menu=False,timeout=90):
    parent=a.app.activeModalWidget()
    started=time.monotonic()
    result=[]
    def poll():
        if result:return
        d=a.app.activePopupWidget() if menu else a.app.activeModalWidget()
        if d is None or d is parent or not d.isVisible() or (match and not match(d)):
            if time.monotonic()-started<timeout:
                QTimer.singleShot(60,poll)
                return
            a.modal_error='未见预期窗口 '+str(d.windowTitle() if d else '')
            if d and d!=parent:d.close()
            return
        try:
            a.last_modal=d
            result.append(True)
            visit(d)
        except BaseException:
            a.modal_error=traceback.format_exc()
            d.close()
    QTimer.singleShot(90,poll)
    op()
    if a.modal_error:raise AssertionError(a.modal_error)
    if not result:a.wait(lambda:result,'等待目标弹窗',timeout+1)
    require(result,'操作没有弹出预期窗口')


def modes(a,manual,scheduled):
    def controls(d):
        require(d.objectName()=='preparationControls',d.windowTitle())
        boxes=d.findChildren(QCheckBox)
        require(len(boxes)==2,'准备方式')
        for b,flag in zip(boxes,(manual,scheduled)):
            if b.isChecked()!=flag:a.press(b)
            require(b.isChecked()==flag,b.text())
        QTest.keyClicks(d.findChild(QLineEdit,'prepActor'),'qa128')
        a.shot(d,'准备方式')
        press(a,d,'保存准备方式',True)
    def choose(d):
        require(isinstance(d,QMenu),'文件操作')
        act=next(t for t in d.actions() if t.text()=='多店准备方式')
        point=d.actionGeometry(act).center()
        a.mark('菜单选择',act.isEnabled() and d.rect().contains(point),item=act.text())
        modal(a,lambda:QTest.mouseClick(d,Qt.MouseButton.LeftButton,pos=point),controls)
    modal(a,lambda:press(a,a.win,'文件操作'),choose,menu=True)
    from prep_policy import read
    state=read(a.path)
    a.mark('按入口保存并回读',state[1:3]==(manual,scheduled),state=state)


def authorize(a,d,features):
    for key in features:
        if key not in d.boxes:continue
        box=d.boxes[key]
        if not box.isChecked():a.press(box)
        require(box.isChecked(),key)
    require(not d.boxes['retire'].isChecked(),'保留原件')
    QTest.keyClicks(d.actor,'qa128')
    QTest.keyClicks(d.reason,'offline-identity-check')
    a.shot(d,'按用途选择')
    press(a,d,'确认设置',True)


def activate(a):
    from operating_data.store import Center
    root=a.path.parent
    center=Center(root)
    with center.reader() as db:
        empty=all(not db.execute('SELECT 1 FROM '+table+' LIMIT 1').fetchone()
                  for table in ('dataset','intake_event','policy','partition'))
    a.mark('无配置旧版首次启动只建空索引',empty)
    def show():press(a,a.win,'经营资料复用')
    def review(dialog):
        a.mark('尚未许可前不能采用',not dialog.take.isEnabled())
        press(a,dialog,'返回')
    modal(a,show,review,lambda d:d.objectName()=='reusableSources')
    a.mark('查看后不作自动授权',not a.win.loaded and not a.win.results)
    def desk(d):
        require(not d.create_btn.isVisible(),'本机索引已初始化')
        a.shot(d,'仅空索引')
        require(not d.versions,'启动不作批量处理')
        bar=d.tabs.tabBar()
        require(bar.tabText(1)=='历史回补与来源设置','来源设置页签')
        QTest.mouseClick(bar,Qt.MouseButton.LeftButton,pos=bar.tabRect(1).center())
        require(d.tabs.currentIndex()==1,'进入历史回补与来源设置')
        a.shot(d,'历史回补与来源设置')
        press(a,d,'读取本机采集账本')
        a.shot(d,'原采集记录')
        require(d.sources,'本机采集记录')
        press(a,d,'选中筛选结果')
        modal(a,lambda:press(a,d,'设置选中范围'),
              lambda p:authorize(a,p,('capture','backfill','history','daily','update','scheduled')))
        press(a,d,'选中筛选结果')
        press(a,d,'按原号回补或继续',True)
        a.mark('回补已完成',bool(d.versions),note=d.note.text(),versions=[x['id'] for x in d.versions])
        a.shot(d,'回补结果')
        press(a,d,'关闭')
    def manage(dialog):
        modal(a,lambda:press(a,dialog,'资料设置与回补'),desk,
              lambda d:d.windowTitle()=='统一经营数据中心',timeout=240)
        inspect(a,dialog,adopt=True)
    modal(a,show,manage,lambda d:d.objectName()=='reusableSources',timeout=240)


def inspect(a,d,*,adopt=False):
    require(d.objectName()=='reusableSources',d.windowTitle())
    model=d.table.model()
    total=model.rowCount()
    require(total==a.sample['stores'] or a.win.loaded,('资料范围',total))
    def capture(name):
        a.shot(d,name)
        a.mark(name,text=d.title.text(),scope=d.scope_note.text(),chosen=[r['scope'] for r in d.chosen()],
               actions={k.text():k.isEnabled() for k in [d.take,d.missing,d.update_stores]},
               affected=d.impacted,changed=d.changed,rows=d.rows)
    capture('资料与状态')
    press(a,d,'勾选筛选内')
    if total>1:
        QTest.keyClicks(d.query,'QA87001')
        require(model.rowCount()==len(d.chosen())==1,'过滤可见行')
        capture('筛选外保留')
        QTest.keyClick(d.query,Qt.Key.Key_A,Qt.KeyboardModifier.ControlModifier)
        QTest.keyClick(d.query,Qt.Key.Key_Backspace)
        require(model.rowCount()==len(d.chosen())==total,'清除后恢复')
    d.table.setFocus()
    QTest.keyClick(d.table,Qt.Key.Key_End,Qt.KeyboardModifier.ControlModifier)
    before=d.table.currentIndex().row()
    for _ in range(2):
        press(a,d,'刷新列表')
        require(len(d.chosen())==total and d.table.currentIndex().row()==before,'刷新后定位与选择')
    capture('本地刷新')
    if adopt:
        a.result['source_start_ns']=time.perf_counter_ns()
        a.press(d.take,decision=True)
    else:press(a,d,'返回')


def run(a,stack):
    from operating_data.store import Center
    flag=a.spec['source_exercise']
    a.stage='核对经营资料'
    root=a.path.parent
    a.press(a.wait(lambda:visible(a.win,'开始日常补货'),'开始补货'))
    a.wait(lambda:visible(a.win,'文件操作'),'文件操作')
    a.shot(a.win,'日常准备')
    if flag=='continue':
        from prep_fault_smoke import resume
        return resume(a)
    if flag in ('off-manual','off-schedule','turn-on'):
        modes(a,flag!='off-manual',flag!='off-schedule')
        return
    def show(take):
        modal(a,lambda:press(a,a.win,'经营资料复用'),lambda d:inspect(a,d,adopt=take),
              lambda d:d.objectName()=='reusableSources')
    if flag in ('disable-reuse','resume-reuse'):
        from reuse_recovery_smoke import fallback
        return fallback(a,flag=='disable-reuse')
    if flag=='adopt-guard':
        from reuse_recovery_smoke import verify_before_compute
        return verify_before_compute(a,show)
    if flag in ('mixed','revoke','mirror','mirror-diff','damaged','invalid'):
        from reuse_conflict_smoke import run as conflict
        return conflict(a,stack,flag)
    if flag in ('shared','shared-new'):
        from reuse_shared_smoke import exercise as shared
        return shared(a,show,flag=='shared-new')
    if flag in ('auto-new','auto-original','auto-ready'):
        from reuse_request_smoke import automatic
        return automatic(a,stack,flag)
    if flag in ('refresh','fill'):
        from reuse_request_smoke import exercise
        return exercise(a,stack,show,fill=flag=='fill')
    if flag=='activate':activate(a)
    elif flag in ('view','read','restart'):
        require(Center.optional(root),'未启用中心')
        show(flag!='view')
        if flag=='view':
            a.mark('仅查看未采用',not a.win.loaded and not a.win.results)
            return
    else:
        raise ValueError('未知隔离场景')
    a.wait(lambda:not a.win.worker and a.win.loaded,'按原号读取')
    a.result['adopted_ns']=time.perf_counter_ns()
    reports=a.win.loaded['intake']['files']
    a.mark('正式读取完成',len(reports)==a.sample['stores'] and all(
        r.get('operating',{}).get('mode')=='active' for r in reports),reports=reports)
    a.shot(a.win,'已采用待计算')
    a.wait(lambda:visible(a.win,'经营资料复用'),'采用完成恢复操作',45)
    show(False)
    a.mark('采用不发起计算',not a.win.results)
