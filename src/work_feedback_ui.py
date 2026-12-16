"""Visible, non-owning views over Center, the AX queue and allocation recovery.

The single repaint timer has no path to the network, repository or dispatcher.
Only a deliberate action invokes a pre-existing route.
"""
from collections import OrderedDict
from contextlib import contextmanager
from functools import partial
import logging
import time

from PySide6.QtCore import QTimer,Qt
from PySide6.QtWidgets import (QWidget,QDialog,QVBoxLayout,QHBoxLayout,QLabel,
                               QPushButton,QComboBox,QPlainTextEdit,QSizePolicy,QMessageBox)
from PySide6.QtGui import QKeySequence,QShortcut

from production_tasks import Item,ACTIVE
from work_feedback import accept_job,ax_facts,event,process_note
from work_progress import Pulse,duration,clock_text


AWAY='可以离开当前页面，任务将在后台继续，请保持补货助手运行'
FRONT='正在前台办理，请保持窗口打开，需停止时使用下方按钮'
HELD='正在提交，请等待写入结果，暂勿关闭软件'
REVIEW='等待经办人确认，离开不会视为同意'
PAID_DELAY='实付已保存，采购预览待恢复，无需再确认付款'


def clean(value):
    return ' '.join(str(value or '').split())


def checking(host,scope, *, detail='正在核对范围，尚未提交 · 请勿重复操作'):
    """Synchronous acknowledgement before lookup. Does not claim a queued job."""
    strip=getattr(host,'work_strip',None)
    if strip is None or not strip.isEnabled() or getattr(host,'closing',False):
        return
    strip.title.display(scope)
    strip.timing.display(detail)
    strip.original.setEnabled(False)
    strip.show()
    if strip.parentWidget().layout():
        strip.parentWidget().layout().activate()
    strip.repaint()
    # A modal confirmation may open without any worker being dispatched.
    if not strip.later.isActive():
        strip.later.start(1600)


@contextmanager
def foreground_check(host,prompt, **kwargs):
    """Show the pending check before resolving references, without dispatching work."""
    strip=getattr(host,'work_strip',None)
    checking(host,prompt,**kwargs)
    try:
        yield
    finally:
        # A real job may have progressed during the nested event loop. Render
        # from current facts instead of restoring the text we saw on entry.
        if strip is not None and not getattr(host,'closing',False) and strip.title.whole==prompt:
            strip.render()


def choose_workbooks(parent, title, file_filter, *, host=None):
    """Acknowledge the click before Windows constructs the picker. No task exists yet."""
    from PySide6.QtWidgets import QFileDialog
    if host is None:
        host=parent.window()
    with foreground_check(host,'正在打开文件选择窗口 · '+title,detail='请选择文件，取消将保留原范围 · 尚未导入'):
        files,_=QFileDialog.getOpenFileNames(parent,title,'',file_filter)
        return files


def paid_retry(item):
    return bool(item.key and isinstance(item.key,tuple) and item.key[0]=='paid-preview'
                and item.state=='FAILED' and item.recover)


def guide(item,now):
    p=item.pulse
    if paid_retry(item):
        return f'{item.scope} · 可切页，点「仅重试预览」继续原批'
    if item.state in ACTIVE:
        if p.mode=='stop':
            return '正在安全停止，已保存或已发送的动作保留'
        if item.committing:
            return HELD
        return AWAY
    if ax:=p.origins.get('ax'):
        return ax['next']
    if item.state=='REVIEW':
        return REVIEW
    if item.state in ('PARTIAL','FAILED'):
        return '已完成项保留，请回原作业处理未完成项'
    if item.state in ('PAUSED','CANCELLED'):
        return '停止后续动作，已提交结果保留'
    return ''


def ready_to_return(item):
    return callable(item.route) or paid_retry(item)


def endpoint(item):
    if paid_retry(item):
        return '仅重试预览'
    if item.state in ACTIVE:
        return '查看原作业'
    return '回原作业'


def is_running(item):
    if item.worker is not None:
        try:
            return item.worker.isRunning()
        except (RuntimeError,AttributeError):
            return None
    return False


def heading(item):
    p=item.pulse
    if paid_retry(item):
        return PAID_DELAY
    if item.state not in ACTIVE:
        return clean(item.title)+'　'+clean(item.message)
    status={'queue':'排队中','resource':'等资源','recover':'自动恢复','platform':'等平台','stop':'停止中'}.get(p.mode,'已接手')
    lead=f'{item.title} · {status}'
    detail=p.count_text() or item.scope
    message=clean(p.reason or item.message)
    if message and message not in ('准备执行','等待调度') and message not in detail:
        detail=clean(detail)+'　'+message
    return lead+('　'+clean(detail) if detail else '')


def detail_text(item,now):
    p=item.pulse
    times=p.times(now)
    def at(t):
        return clock_text(time.time()-(now-t)) if t is not None else '暂无记录'
    lines=[item.title+'　'+item.status(),item.scope,clean(item.message),p.count_text(),*p.detail,
           p.reason,guide(item,now),p.timing(now,alive=is_running(item)),
           '排队 '+duration(times['queue'])+'　执行 '+duration(times['run'])+
           '　等待资源 '+duration(times['resource'])+'　等待平台 '+duration(times['platform'])+
           '　恢复 '+duration(times['recover']),
           '最近业务进展 '+at(p.advanced_at)+'　最近查回 '+at(p.queried_at)+'　最近任务信号 '+at(p.response_at),
           '作业编号 '+item.id]
    return '\n'.join(dict.fromkeys(clean(s) for s in lines if s))


class Line(QLabel):
    """Stable geometry: arbitrary-length business text cannot widen the window."""
    def __init__(self):
        super().__init__()
        self.setTextFormat(Qt.TextFormat.PlainText)
        self.setSizePolicy(QSizePolicy.Policy.Ignored,QSizePolicy.Policy.Fixed)
        self.setMinimumWidth(0)
        self.whole=''

    def display(self,value):
        self.whole=clean(value)
        self.setAccessibleName(self.whole)
        self.paint_text()

    def paint_text(self):
        short=self.fontMetrics().elidedText(self.whole,Qt.TextElideMode.ElideRight,max(8,self.contentsRect().width()-2))
        if short!=self.text():
            self.setText(short)

    def resizeEvent(self,e):
        super().resizeEvent(e)
        self.paint_text()


class Details(QDialog):
    def __init__(self,strip):
        super().__init__(strip.host)
        self.strip=strip
        self.setWindowTitle('作业进度与下一步')
        self.resize(780,405)
        box=QVBoxLayout(self)
        self.combo=QComboBox()
        self.combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.combo.setMinimumContentsLength(14)
        box.addWidget(self.combo)
        self.body=QPlainTextEdit()
        self.body.setReadOnly(True)
        box.addWidget(self.body,1)
        row=QHBoxLayout()
        self.route=QPushButton()
        self.route.clicked.connect(self.open_original)
        row.addWidget(self.route)
        row.addStretch()
        self.hide_button=QPushButton('收起')
        self.hide_button.clicked.connect(self.hide)
        row.addWidget(self.hide_button)
        box.addLayout(row)
        self.combo.currentIndexChanged.connect(self.render)

    def choose(self,selected):
        self.combo.blockSignals(True)
        self.combo.clear()
        for item in reversed(tuple(self.strip.entries.values())):
            self.combo.addItem(f'{item.title} · {item.scope} · {item.status()} · {item.id[-8:]}',item.id)
        self.combo.setCurrentIndex(max(0,self.combo.findData(selected)))
        self.combo.blockSignals(False)
        self.render()
        self.show()
        self.raise_()

    def render(self):
        item=self.strip.entries.get(self.combo.currentData())
        self.route.setEnabled(bool(item and ready_to_return(item)))
        self.route.setText(endpoint(item) if item else '回原作业')
        text=detail_text(item,time.monotonic()) if item else '本页不再保留该历史任务，请在订单跟踪按仓单核对。'
        if text!=self.body.toPlainText() and not self.body.textCursor().hasSelection():
            top=self.body.verticalScrollBar().value()
            self.body.setPlainText(text)
            self.body.verticalScrollBar().setValue(top)

    def open_original(self):
        item=self.strip.entries.get(self.combo.currentData())
        if item:
            self.hide()
            self.strip.open_original(item)


class WorkStrip(QWidget):
    def __init__(self,host):
        super().__init__(host)
        self.host=host
        self.setObjectName('workStrip')
        self.setStyleSheet('#workStrip {background:#edf7f5;border-top:1px solid #add3cb;}')
        self.setMinimumWidth(0)
        self.entries=OrderedDict()
        self.target=None
        self.dialog=None
        self.needs=0
        self.unknown_needs=0
        self.title,self.timing=Line(),Line()
        self.title.setStyleSheet('color:#14463e;font-weight:600;')
        self.timing.setStyleSheet('color:#235c52;')
        box=QHBoxLayout(self)
        box.setContentsMargins(8,4,6,4)
        box.setSpacing(5)
        texts=QVBoxLayout()
        texts.setSpacing(1)
        texts.addWidget(self.title)
        texts.addWidget(self.timing)
        box.addLayout(texts,1)
        self.todo=QPushButton('首页待办')
        self.todo.clicked.connect(lambda:host.show_section(0))
        self.original=QPushButton('查看原作业')
        self.original.clicked.connect(self.open_original)
        self.more=QPushButton('进度详情')
        self.more.clicked.connect(self.details)
        self.more.setAccessibleName('进度详情 Alt+J')
        for b in (self.todo,self.original,self.more):
            b.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
            b.setStyleSheet('padding:3px 7px;min-height:22px;')
            box.addWidget(b)
        self.hide()
        self.repaint_clock=QTimer(self)
        self.repaint_clock.setInterval(500)
        self.repaint_clock.timeout.connect(self.render)
        self.later=QTimer(self)
        self.later.setSingleShot(True)
        self.later.timeout.connect(self.render)
        self.alt=QShortcut(QKeySequence('Alt+J'),host)
        self.alt.activated.connect(self.details)
        host.production_tasks.activity.connect(self.publish)

    def decisions(self,rows):
        todo=[r for r in rows if r.category=='需要我办']
        members={tuple(ref[:2]) for r in todo for ref in r.warehouse_refs}
        self.needs=len(members)
        self.unknown_needs=sum(not d.warehouse_refs for d in todo)
        if self.target:
            self.schedule()

    def schedule(self):
        if not self.later.isActive() or self.later.remainingTime()>90:
            self.later.start(90)

    def publish(self,item):
        if not item.pulse or self.host.closing:
            return
        new=item.id not in self.entries
        first=not self.target
        if new and isinstance(item.key,tuple) and item.key and item.key[0]=='paid-preview':
            for old in tuple(self.entries.values()):
                if old.key==item.key and old.id!=item.id and old.state=='FAILED':
                    self.entries.pop(old.id,None)
        self.entries[item.id]=item
        if new or paid_retry(item):
            self.entries.move_to_end(item.id)
            # Keep an unresolved paid handoff in sight until another explicit job.
            previous=self.entries.get(self.target)
            if not previous or not paid_retry(previous) or item.pulse.stage=='prepare':
                self.target=item.id
        while len(self.entries)>120:
            key=next((k for k,r in self.entries.items() if k!=self.target
                      and r.state not in ACTIVE and not paid_retry(r)),None)
            if not key:
                break
            self.entries.pop(key)
        if first or new or item.state not in ACTIVE:
            self.render()
        else:
            self.schedule()

    def render(self):
        if self.host.closing:
            self.repaint_clock.stop()
            return
        now=time.monotonic()
        if self.dialog and self.dialog.isVisible():
            self.dialog.render()
        item=self.entries.get(self.target)
        active=[r for r in self.entries.values() if r.state in ACTIVE]
        if active:
            if not self.repaint_clock.isActive():
                self.repaint_clock.start()
            if not item or (item not in active and not paid_retry(item)):
                item=active[-1]
                self.target=item.id
        else:
            self.repaint_clock.stop()
        if not item:
            self.hide()
            return
        if self.isHidden():
            self.show()
        p=item.pulse
        self.title.display(heading(item))
        how=guide(item,now)
        if self.width()<1100 and how==AWAY:
            how='可切页或收起，保持软件运行'
        clock=p.timing(now,alive=is_running(item))
        if paid_retry(item):
            clock=clock.replace('已用','上次用时',1)
        self.timing.display('　'.join(filter(None,(how,clock))))
        enabled=ready_to_return(item)
        self.original.setText(endpoint(item))
        self.original.setEnabled(enabled)
        if self.needs:
            self.todo.setText(f'待办 {self.needs} 张'+(' 等' if self.unknown_needs else ''))
        elif self.unknown_needs:
            self.todo.setText(f'待办 {self.unknown_needs} 项')
        else:
            self.todo.setText('首页待办')
        self.more.setText(f'处理中 {len(active)} 项' if active else '进度详情')

    def open_original(self,selected=None):
        item=selected if isinstance(selected,Item) else self.entries.get(self.target)
        if item and not self.host.closing:
            if paid_retry(item):
                item.recover()
            elif callable(item.route):
                item.route()

    def details(self):
        if self.dialog is None:
            self.dialog=Details(self)
        self.dialog.choose(self.target)

    def paid_failure(self,identity,size,reason,route,retry):
        ident='paid-'+identity[1]
        now=time.monotonic()
        p=Pulse(now,'prepare')
        p.finish(now,success=False)
        self.publish(Item(ident,'采购预览',f'{size} 张',route,retry,None,frozenset(),now,
                          key=identity,state='FAILED',ended=now,message=reason,pulse=p))

    def resume_allocation(self,data,worker=None):
        # A passive mirror of the current authorized batch. Empty ticks do not
        # create tasks. Incoming counts are exact, incl. verified pre-crash rows.
        if data.get('kind')!='allocation' or not data.get('batch') or self.host.closing:
            return
        ident=data['batch']
        now=time.monotonic()
        item=self.entries.get(ident)
        if not item or item.ended:
            route=partial(self.host.fulfillment.open_home,'jst',batch_id=ident)
            item=Item(ident,'库存分配恢复',f"{data['total']} 张",route,None,worker,
                      frozenset(),now,started=now,pulse=Pulse(now,'allocate'))
            item.pulse.comparable=False
        item.worker=worker
        item.state='RUNNING'
        item.message='沿原分配办理'
        event(item.pulse,data,now)
        self.publish(item)
        return item

    def allocation_result(self,r,plans=None):
        if self.host.closing or not r.get('batch_id'):
            return
        item=self.entries.get(r['batch_id'])
        if r.get('retry_at') and plans is not None:
            from work_feedback import allocation_facts
            saved={p['operation'] for p in plans if p['gid'] in r['generated'] or p['head']['number'] in r['zero']}
            data=allocation_facts(dict(plans=plans,batch_id=r['batch_id']),saved)
            item=self.resume_allocation(dict(data,kind='allocation'))
        if item is None or item.ended:
            return
        now=time.monotonic()
        item.worker=None
        if r.get('retry_at'):
            item.state='WAITING'
            item.message=r['recovery_warning']
            item.pulse.enter('recover',now,f"等待写锁，自动恢复第 {r['retry_number']} 次",next_check=r['retry_at'])
        else:
            good=len(r.get('generated',()))+len(r.get('zero',()))
            item.state=('FAILED' if r.get('error') else 'PAUSED' if r.get('cancelled') else 'PARTIAL'
                        if r.get('errors') or r.get('recovery_warning') or good!=item.pulse.total else 'COMPLETE')
            note=(r.get('error') or r.get('recovery_warning') or
                  ('需核对分配，点击回原作业' if item.state!='COMPLETE' else
                   '已交给制表和预览，尚未确认导入' if r.get('prepare_recovered') else '请到原批查看分配结果'))
            item.message=(item.pulse.count_text() if r.get('error') else f'已核实保存 {good}/{item.pulse.total} 张')+' · '+note
            item.ended=now
            item.pulse.finish(now,success=item.state=='COMPLETE')
        self.publish(item)

    def watch_ax(self,manager,worker,job):
        ident=job['id']
        now=time.monotonic()
        item=self.entries.get(ident)
        if not item or item.ended:
            facts=ax_facts(job)
            item=Item(ident,facts['title'],f"{facts['total']} 张",partial(manager.open_queue,ident,guided=True),
                      None,worker,frozenset(),now,started=now,state='RUNNING',message='',pulse=Pulse(now,job['kind']))
            accept_job(item.pulse,facts,now)
        else:
            # A resumed worker supersedes the previous attempt's wait note.
            item.message=''
        item.worker=worker
        item.state='RUNNING'
        item.pulse.enter('run',now)
        worker.activity.connect(partial(self.update_ax,item),Qt.ConnectionType.QueuedConnection)
        worker.progress.connect(partial(self.note_ax,item),Qt.ConnectionType.QueuedConnection)
        self.publish(item)

    def note_ax(self,item,message):
        if not item.ended and item.worker:
            if clean(message) and not str(message).isascii():
                process_note(item.pulse,message,time.monotonic())
                item.message=message
            else:
                item.pulse.beat(time.monotonic())
            self.schedule()

    def update_ax(self,item,data):
        if not item.ended and item.worker:
            if data['kind']=='job' and data['facts']['id']!=item.id:
                return
            event(item.pulse,data,time.monotonic())
            if data['kind']=='job' and data['facts']['state']=='RUNNING':
                if item.pulse.mode=='run' and item.pulse.reason==item.message:
                    item.pulse.reason=''
                item.message=''
            self.schedule()

    def finish_ax(self,ident,outcome):
        item=self.entries.get(ident)
        if not item or not item.worker:
            return
        now=time.monotonic()
        if outcome.get('items'):
            accept_job(item.pulse,ax_facts(outcome),now)
        f=item.pulse.origins['ax']
        item.worker=None
        item.message=f['summary']
        if outcome.get('state') in ('QUEUED','YIELDED'):
            item.state='WAITING'
            item.message=f['reason'] or '等待原任务继续'
        else:
            if not outcome:
                item.state='FAILED'
                item.message='原批结果待核，请返回原作业，不要重复上传'
            elif outcome.get('state') in ('PAUSED','CANCELLED'):
                item.state='PAUSED'
                item.message=f['summary']+' · 已停止后续动作'
            elif f['done']==f['total']:
                item.state='COMPLETE' if f['stage']!='prepare' else 'REVIEW'
            elif f['observed']==f['total']:
                item.state='REVIEW'
            else:
                item.state='PARTIAL'
            item.ended=now
            item.pulse.finish(now,success=(f['done']==f['total'] and outcome.get('state') in ('COMPLETED','READY')))
        self.publish(item)

    def exit_warning(self):
        active=[item for item in self.entries.values() if item.state in ACTIVE]
        if not active:
            return True
        box=QMessageBox(self.host)
        box.setWindowTitle('有作业尚未结束')
        box.setIcon(QMessageBox.Icon.Warning)
        box.setTextFormat(Qt.TextFormat.PlainText)
        box.setText(f'还有 {len(active)} 项办理中。退出后任务不能继续，平台连接可能需要重新许可。')
        def route(i):
            if i.committing:
                return '正在保存，建议保持运行，重开先核对是否已提交'
            if i.pulse.stage in ('upload','prepare','receipt','import','allocate','pay','stock','query'):
                return '可回原批核对，未核实的后续动作需保持运行'
            return '需保持运行，未保存部分可能需要重新办理'
        box.setInformativeText('\n'.join([heading(i)[:66]+'\n'+route(i) for i in active[-2:]]+[
            '已保存结果保留。已发送的只查原编号，重开请从首页或原批核对。',
            '待确认项保留在原环节，付款及采购确认不会自动同意。']))
        box.setDetailedText('\n'.join(heading(i)+' · '+route(i)+' · '+i.id for i in active))
        leave=box.addButton('安全停止后退出',QMessageBox.ButtonRole.DestructiveRole)
        stay=box.addButton('保持运行',QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(stay)
        box.setEscapeButton(stay)
        box.exec()
        return box.clickedButton() is leave


class Inline(Line):
    """Timer reads the already accepted item. It never refreshes a business list."""
    def __init__(self,parent):
        super().__init__()
        self.setParent(parent)
        self.setObjectName('inlineProgress')
        self.setStyleSheet('color:#07594e;background:#edf7f5;padding:2px 4px;')
        self.clock=QTimer(self)
        self.clock.setInterval(400)
        self.clock.timeout.connect(self.render)
        self.item=None

    def bind(self,item):
        self.item=item
        self.show()
        self.render()
        self.clock.start()

    def render(self):
        item=self.item
        if not item or item.ended or not item.pulse or item.state not in ACTIVE:
            self.hide()
            self.clock.stop()
            self.item=None
            return
        now=time.monotonic()
        p=item.pulse
        if item.committing:
            action='提交中，请保持软件运行'
        elif getattr(self.parentWidget(),'protect_editor_while_waiting',False):
            action='此窗口请保持打开，可切回工作台'
        else:
            action='可收起，保持补货助手运行'
        text={'queue':'排队','resource':'等待资源','platform':'等待平台','recover':'自动恢复',
              'stop':'正在停止'}.get(p.mode,item.title)
        self.display(' · '.join(filter(None,(action,text,p.timing(now,alive=is_running(item)),p.count_text()))))


def inline(parent,item):
    if not getattr(item,'pulse',None) or not isinstance(parent,QDialog):
        return
    box=parent.layout()
    if isinstance(box,QVBoxLayout):
        if not hasattr(parent,'work_feedback_meter'):
            parent.work_feedback_meter=Inline(parent)
            box.addWidget(parent.work_feedback_meter)
        parent.work_feedback_meter.bind(item)
