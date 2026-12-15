"""Paint-time evidence limited to the isolated daily GUI exercise."""
from time import perf_counter,monotonic,time
import re

from PySide6.QtCore import QObject,QEvent,Qt
from PySide6.QtWidgets import QLabel,QProgressBar,QAbstractButton,QDialog,QMenu,QAbstractItemView


class Evidence(QObject):
    def __init__(self,w):
        super().__init__(w.win)
        self.w=w
        self.request=None
        self.output=w.result['progress_observations']=[]
        self.errors=w.result['paint_trace_errors']=[]
        self.captured={}
        self.active=True
        self.screen_capture=False
        w.app.installEventFilter(self)

    def review(self,widget):
        if isinstance(widget,QDialog) and widget.isWindow():
            return widget.windowTitle().strip()
        if isinstance(widget,QLabel):
            return widget.text().strip()[:225]
        if isinstance(widget,QAbstractButton):
            return (widget.text().strip(),widget.isChecked())
        return ''

    def begin(self,control,row,point=None):
        before={}
        self.target_cell=None
        if point is not None and isinstance(control.parentWidget(),QAbstractItemView):
            view=control.parentWidget()
            index=view.indexAt(point)
            if index.isValid() and view.viewport() is control:
                self.target_cell=view,point,self.cell_state(view,index)
        for top in self.w.app.topLevelWidgets():
            if top.isVisible():
                before[top]=self.review(top)
                for kind in (QLabel,QAbstractButton):
                    for widget in top.findChildren(kind):
                        if widget.isVisible():
                            before[widget]=self.review(widget)
        self.request=control,row,before,perf_counter()

    @staticmethod
    def cell_state(view,index):
        return index.row(),index.column(),view.currentIndex()==index,index.data(Qt.CheckStateRole)

    def eventFilter(self,widget,e):
        if self.request is None or self.screen_capture:
            return False
        try:
            if e.type()==QEvent.Type.Paint:
                self.observe(widget)
            elif e.type()==QEvent.Type.Hide and isinstance(widget,QDialog):
                btn,row,_,at=self.request
                if row['action'] in ('收起','保持运行','关闭','稍后处理','取消','OK','确定') and btn.window() is widget:
                    row.update(feedback_ms=round(1000*(perf_counter()-at),2),feedback_type='Hide',
                               feedback_window=row['window'],feedback_name='',feedback_text='已收起 '+row['window'])
                    self.request=None
        except RuntimeError as error:
            if len(self.errors)<3:
                self.errors.append(str(error))
        return False

    def observe(self,widget):
        control,row,before,at=self.request
        if self.target_cell and widget is control and widget.isVisible():
            view,point,previous=self.target_cell
            index=view.indexAt(point)
            if index.isValid() and self.cell_state(view,index)!=previous:
                row.update(feedback_ms=round(1000*(perf_counter()-at),2),feedback_type='Selection',
                           feedback_window=view.window().windowTitle(),feedback_name=view.objectName(),
                           feedback_text='点选或勾选变化 '+str(self.cell_state(view,index)))
                self.request=None
            return
        if isinstance(widget,QMenu) and isinstance(control,QAbstractButton) and widget.isVisible() and (
                getattr(control,'menu',lambda:None)() is widget):
            row.update(feedback_ms=round(1000*(perf_counter()-at),2),feedback_type='Menu',
                       feedback_window=row['window'],feedback_name=widget.objectName(),
                       feedback_text='菜单已展开 '+row['action'])
            self.request=None
            return
        if not isinstance(widget,(QDialog,QLabel,QAbstractButton)) or not widget.isVisible():
            return
        now=perf_counter()
        visible=self.review(widget)
        if not visible or visible==before.get(widget):
            return
        top=widget.window()
        modal=self.w.app.activeModalWidget()
        if modal and top!=modal:
            return
        if isinstance(widget,QAbstractButton):
            if widget!=control:
                return
            visible=visible[0]+(' · 勾选' if visible[1] else ' · 未勾选') if widget.isCheckable() else visible[0]
        if not visible or visible in ('…','—','-','0','1','2','3','4','5','6') or len(visible)<2:
            return
        if isinstance(widget,QLabel):
            if re.match('^(已用|可切页|可收起|可以离开|前台办理|最近更新|距离下次|执行详情$|本批进度  ·  按本次签发|选择一项任务|查询仓单$|正在核对范围，尚未提交)',visible):
                return
            if re.match('^[0-9, /.:¥+-]+$',visible) or not re.search('[一-龥]',visible):
                return
        # GUI paint events, not the worker's callback duration, gray state or a tooltip.
        row.update(feedback_ms=round(1000*(now-at),2),feedback_type=type(widget).__name__,
                   feedback_window=top.windowTitle(),feedback_name=widget.objectName(),feedback_text=visible)
        self.request=None

    def sample(self):
        if not self.active:
            return
        strip=self.w.win.work_strip
        now=monotonic()
        for ident,item in tuple(strip.entries.items()):
            p=item.pulse
            if not p:
                continue
            last=self.captured.get(ident)
            quiet=next((sec for sec in (120,60,30,15,3,1) if p.quiet(now)>=sec),0)
            token=(item.state,p.mode,p.current,p.total,p.summary,quiet,p.reason[:100],p.serial)
            if last==token:
                continue
            self.captured[ident]=token
            shown=strip.target==ident and strip.isVisible()
            facts=p.origins.get('ax') or {}
            self.output.append(dict(id=ident,at=time(),stage=p.stage,state=item.state,mode=p.mode,
                scope=item.scope,title=item.title,message=item.message[:280],summary=p.count_text(),
                total=p.total,current=p.current,serial=p.serial,quiet=round(p.quiet(now),3),
                elapsed=round((p.ended if p.ended is not None else now)-p.created,3),
                last_queried=p.queried_at,last_response=p.response_at,last_business=p.advanced_at,
                times=dict(p.times(now)),next_check=p.next_check,estimate=p.estimate(now),
                detail=p.detail,by_wh=facts.get('by_wh'),groups=facts.get('groups'),
                displayed=strip.title.text() if shown else None,clock=strip.timing.text() if shown else None,
                can_return=strip.original.isEnabled() if shown else None))

    def end(self):
        self.sample()
        self.active=False
        self.w.app.removeEventFilter(self)
        self.request=None
        strip=self.w.win.work_strip
        self.w.result['forecast_history']=[
            dict(stage=i.pulse.stage,scope=i.scope,pool=i.pulse.pool,total=i.pulse.total,rows=i.pulse.rows,
                 current=k,low=lo,high=hi,actual=i.pulse.ended-at if i.pulse.ended is not None else None)
            for i in strip.entries.values() for k,at,lo,hi in i.pulse.forecasts]


def simulated_wait(w,action,key,reply,row):
    """Simulate a pending platform response only. All clocks, worker and GUI are real."""
    if action not in ('purchase.start','purchase.status'):
        return reply
    if action=='purchase.start':
        if w.scenario in ('ux-stable','ux-drift'):
            from time import sleep
            sleep(.28)
        n=len([1 for a,k in w.ax.calls if a=='purchase.start'])
        limit=w.n//2 if w.scenario=='ux-drift' else w.n
        if n==limit and w.scenario!='ux-stable' and not w.ax.delayed.is_set():
            w.test_wait_started=monotonic()
            w.pending_probe=key
            w.ax.delayed.set()
    if w.scenario=='visual-desk' and w.ax.delayed.is_set() and monotonic()-w.test_wait_started>80:
        w.ax.proceed.set()
    if w.ax.delayed.is_set() and key==w.pending_probe and not w.ax.proceed.is_set():
        row['withheld']=True
        return dict(reply,active=True,state='VERIFYING',binding=None,stage='正在等待平台核对原任务')
    return reply


def after_notification(w):
    """Wait beyond a transient toast, then re-enter the original scope."""
    start=monotonic()
    strip=w.win.work_strip
    w.wait(lambda:strip.original.isVisible() and strip.original.text()=='仅重试预览','显示原位恢复',8)
    identity=strip.target
    w.press(w.win.navigation.buttons['home'])
    w.wait(lambda:monotonic()-start>13,'观察短通知消失后的持久待办',17)
    w.mark('离开超过十二秒仍能判断上一步及待办',
           strip.isVisible() and strip.target==identity and strip.original.isEnabled() and
           '实付已保存' in strip.title.text() and '采购预览待恢复' in strip.title.text() and
           '可切页' in strip.timing.text() and '仅重试预览' in strip.timing.text() and
           strip.original.text()=='仅重试预览' and
           w.stage_count('payment')==w.n and not w.ax.state['uploads'],
           elapsed=round(monotonic()-start,2),status=strip.title.text(),note=strip.timing.text(),
           action=strip.original.text(),original=identity)
    w.shot(w.win,'通知消失后仍显示实付及仅重试预览')
    w.press(w.win.navigation.buttons['tracking'])
    w.wait(lambda:w.bridge.next_scope.isVisible() and w.bridge.next_scope.isEnabled()
           and '原批重试预览' in w.bridge.next_scope.text(),'回到原批原位重试',10)


def long_wait(w):
    from aoxiang_workflow_ui import QueueDialog
    from PySide6.QtTest import QTest
    strip=w.win.work_strip
    done=(w.n//2 if w.scenario=='ux-drift' else w.n)-1
    def stuck():
        item=strip.entries.get(strip.target)
        if item:
            p=item.pulse
            if p.stage=='upload' and p.current==done and p.mode=='platform':
                return item
    w.wait(w.ax.delayed.is_set,'保留原任务，平台仍在处理',70)
    item=w.wait(stuck,'确认工作台展示等待中',15)
    p=item.pulse
    w.wait(lambda: str(done)+'/'+str(w.n) in strip.title.text(),'等待关联进度可见',6)
    f=p.origins['ax']
    start=p.advanced_at
    first=p.queried_at
    w.mark('关联进度与检查张数独立，分仓与总数一致',
           sum(f['groups'].values())==sum(sum(g.values()) for g in f['by_wh'].values())==p.total==w.n and
           all(sum(g.values()) for g in f['by_wh'].values()) and f['groups']['已关联采购']==done and
           len(set(w.ax.state['uploads']))==len(w.ax.state['uploads'])==w.n,
           groups=f['groups'],by_wh=f['by_wh'],id=item.id,title=strip.title.text(),timing=strip.timing.text())
    w.shot(w.win,'上传已受理待核原单')
    if w.scenario=='ux-drift':
        w.wait(lambda:p.quiet(monotonic())>=6,'模拟末单变慢',10)
        w.mark('突发等待撤回旧估计',bool(p.forecasts) and p.estimate(monotonic()) is None and '约剩' not in strip.timing.text(),
               timing=strip.timing.text(),title=strip.title.text(),previous=p.forecasts)
        w.shot(w.win,'速度突变')
        w.ax.proceed.set()
        return
    w.press(w.win.navigation.buttons['home'])
    w.pump(500)
    w.shot(w.win,'首页跟踪同一笔')
    if w.scenario=='ux-short':
        keyboard(w,item)
    w.press(strip.original)
    d=w.wait(lambda:w.view(QueueDialog),'首页返回采购原任务',10)
    w.wait(lambda:d.current and d.id==item.id and d.bar.value()==w.n-1,'按原编号查看已关联量',8)
    w.mark('返回既有采购，剩余一张仍查原单',d.bar.maximum()==w.n and len(d.current['items'])==w.n,
           id=d.id,progress=d.bar.format(),title=d.summary.text(),note=d.note.text())
    w.shot(d,'原批关联进度')
    d.activateWindow()
    w.pump(180)
    QTest.keyClick(d,Qt.Key.Key_H,Qt.KeyboardModifier.AltModifier)
    w.wait(lambda:not w.view(QueueDialog),'Alt+H 收起，原作业继续',6)
    w.press(strip.more)
    dlg=w.wait(lambda:strip.dialog and strip.dialog.isVisible() and strip.dialog,'展开原批进度',6)
    dlg.activateWindow()
    dlg.body.setFocus()
    w.pump(220)
    checks=[(3,'已用'),(15,'无新结果'),(30,'最近查回'),(60,'作业线程在运行'),(120,'耗时较长')]
    for sec,note in checks if w.scenario=='ux-long' else checks[:1]:
        w.wait(lambda:p.quiet(monotonic())>=sec+1.2,f'平台等待 {sec} 秒',max(sec,8)+10)
        text=dlg.body.toPlainText()
        w.mark(f'等待{sec}秒，反复查询没有伪造进展',
               p.advanced_at==start and p.queried_at>first and p.current==w.n-1 and
               dlg.combo.currentData()==item.id and note in text and '可' in text and '保持' in text and
               '约剩' not in text and dlg.focusWidget()==dlg.body,
               seconds=p.quiet(monotonic()),progress_at=p.advanced_at,query_at=p.queried_at,
               signal_at=p.response_at,details=text,strip=strip.timing.text(),current=item.id)
        w.shot(dlg,f'等原任务{sec}秒')
    w.press(dlg.hide_button)
    if w.app.platformName()=='windows':
        import ctypes
        from ctypes import wintypes
        # Exercise only the synthetic workbench's native close button and choose "stay".
        send=ctypes.windll.user32.PostMessageW
        send.argtypes=[wintypes.HWND,wintypes.UINT,wintypes.WPARAM,wintypes.LPARAM]
        send.restype=wintypes.BOOL
        w.mark('向当前隔离窗口发送退出请求',send(int(w.win.winId()),0x112,0xf060,0))
        w.wait(lambda:getattr(w,'close_warning_seen',False),'退出保护已生效',6)
        w.mark('保持运行，任务未被中止',w.win.isVisible() and w.manager.worker and not w.win.closing)
    w.press(w.win.navigation.buttons['tracking'])
    w.wait(lambda:w.desk.guidance.isVisible(),'回到订单跟踪，仍能看到本批上下文',8)
    w.ax.proceed.set()


def keyboard(w,item):
    """A small client area on the real Windows monitor; retain physical DPI evidence."""
    from PySide6.QtCore import QPoint
    from PySide6.QtTest import QTest
    strip=w.win.work_strip
    host=w.win
    old=host.size()
    dpr=host.devicePixelRatioF()
    requested=(910,508) if dpr>1.4 else (1010,570)
    host.showNormal()
    host.resize(*requested)
    host.activateWindow()
    w.pump(800)
    w.shot(host,'小窗口底栏完整显示')
    box=strip.geometry()
    items={}
    for name,child in (('progress',strip.title),('timing',strip.timing),('todo',strip.todo),('original',strip.original),('more',strip.more)):
        point=child.mapTo(host,QPoint(0,0))
        items[name]=[point.x(),point.y(),child.width(),child.height(),child.text(),
                     child.visibleRegion().boundingRect().getRect()]
    w.result['viewport']=view=dict(requested=requested,actual=host.size().toTuple(),scale=dpr,
            screen=host.screen().availableGeometry().getRect(),strip=box.getRect(),controls=items)
    strip.more.setFocus()
    QTest.keyClick(strip.more,Qt.Key.Key_Backtab,Qt.KeyboardModifier.ShiftModifier)
    w.pump(140)
    QTest.keyClick(host.focusWidget(),Qt.Key.Key_Backtab,Qt.KeyboardModifier.ShiftModifier)
    w.pump(240)
    assert strip.todo.hasFocus(),host.focusWidget()
    QTest.keyClick(strip.todo,Qt.Key.Key_J,Qt.KeyboardModifier.AltModifier)
    dlg=w.wait(lambda:strip.dialog and strip.dialog.isVisible() and strip.dialog,'Alt+J 进入本批进度',5)
    dlg.activateWindow()
    w.pump(460)
    focus=[]
    for _ in range(10):
        control=dlg.focusWidget()
        focus.append(type(control).__name__ if control else '无')
        if control==dlg.hide_button:
            break
        QTest.keyClick(control or dlg,Qt.Key.Key_Tab)
        w.pump(100)
    text=dlg.body.toPlainText()
    view.update(dialog=dlg.size().toTuple(),max_horizontal=dlg.body.horizontalScrollBar().maximum(),text=text,tab=focus)
    w.shot(dlg,'快捷键进入原任务与收起')
    w.mark('小窗口不用横向滚动，键盘可切到待办，Alt+J 查看进度及收起',
           host.width()<=requested[0] and host.height()<=requested[1]
           and all(x>=0 and y>=0 and x+b<=host.width() and y+h<=host.height() and area[2:]==(b,h)
                  for x,y,b,h,_,area in items.values())
           and dlg.width()<=requested[0] and dlg.height()<=requested[1] and not view['max_horizontal']
           and dlg.combo.currentData()==item.id and dlg.hide_button.hasFocus()
           and '11/12' in text and '已用' in text and '离开' in text,viewport=view)
    QTest.keyClick(dlg.hide_button,Qt.Key.Key_Space)
    w.wait(lambda:not dlg.isVisible(),'键盘收起，保持原作业',5)
    host.resize(old)
    host.activateWindow()
    w.pump(420)
