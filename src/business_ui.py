"""Reusable read-only business grids and cancellable background operations."""
import time
from PySide6.QtCore import Qt,QAbstractTableModel,QModelIndex,QTimer,Slot,QEventLoop
from PySide6.QtWidgets import QDialog,QVBoxLayout,QHBoxLayout,QTableView,QLineEdit,QProgressBar,QAbstractItemView
from ui_controls import label,button
from ui_tasks import Worker
from runtime_support import Cancelled

class GridModel(QAbstractTableModel):
    def __init__(self,headers,rows=(),parent=None):super().__init__(parent);self.headers=headers;self.replace(rows)
    def replace(self,rows):
        rows=list(rows)
        tokens=[' '.join(str(v) for v in r).lower() for r in rows]
        if getattr(self,'refine',None):
            indices=self.refine(rows,self.matching(tokens,self.query))
        else:
            indices=list(range(len(rows)))
        self.beginResetModel()
        self.rows,self.tokens,self.indices=rows,tokens,indices
        self.endResetModel()
    @staticmethod
    def matching(tokens,text):
        terms=text.lower().split()
        return [i for i,t in enumerate(tokens) if all(term in t for term in terms)]
    def filter(self,text):
        indices=self.matching(self.tokens,text)
        if getattr(self,'refine',None):
            indices=self.refine(self.rows,indices)
        self.beginResetModel()
        self.query,self.indices=text,indices
        self.endResetModel()
    def rowCount(self,parent=QModelIndex()):return 0 if parent.isValid() else len(self.indices)
    def columnCount(self,parent=QModelIndex()):return 0 if parent.isValid() else len(self.headers)
    def data(self,index,role=Qt.ItemDataRole.DisplayRole):
        if index.isValid() and role in (Qt.ItemDataRole.DisplayRole,Qt.ItemDataRole.ToolTipRole):
            v=self.rows[self.indices[index.row()]][index.column()];return '未确认' if v is None else str(v)
    def headerData(self,i,orientation,role=Qt.ItemDataRole.DisplayRole):
        if role==Qt.ItemDataRole.DisplayRole:return self.headers[i] if orientation==Qt.Orientation.Horizontal else self.indices[i]+1

def grid(parent,headers,rows=(), *, preferred_widths=(), model_class=GridModel):
    model=model_class(headers,rows,parent);table=QTableView(parent);table.setModel(model);table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers);table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
    for i in range(len(headers)):table.setColumnWidth(i,200 if i else 240)
    from table_readability import install
    install(table, preferred_widths=preferred_widths)
    return table,model

class Task(QDialog):
    def __init__(self,parent,fn,args,title,cancellable=True,*,on_business_event=None):
        super().__init__(parent);self.setWindowTitle(title);self.resize(610,190);self.complete=False;self._completed=False;self.result=None;self.error=None;self.started=time.monotonic();self.cancellable=cancellable
        v=QVBoxLayout(self);self.note=label('准备中…');v.addWidget(self.note);self.bar=QProgressBar();self.bar.setRange(0,0);v.addWidget(self.bar);self.health=label('');v.addWidget(self.health);self.cancel_btn=button('取消当前任务' if cancellable else '正在提交，暂不能取消',self.reject);self.cancel_btn.setEnabled(cancellable);v.addWidget(self.cancel_btn)
        self.pending_rows=None
        self.worker=Worker(fn,args,self);self.worker.status.connect(self.display_report);self.worker.row_progress.connect(self.stage_rows);self.worker.success.connect(self.success);self.worker.failed.connect(self.failed);self.worker.cancelled.connect(lambda:self.failed(Cancelled('已取消')));self.worker.finished.connect(self.finish)
        self.worker.commit_state.connect(self.commit_state)
        self.on_business_event=on_business_event
        if on_business_event is not None:self.worker.business_event.connect(self.deliver_business_event)
        from work_progress import Pulse
        from work_feedback import process_note,event
        self.note.setText(title+' · 正在准备')
        self.pulse=Pulse(self.started)
        self.pulse.enter('run',self.started)
        self.worker.status.connect(lambda text:process_note(self.pulse,text,time.monotonic()),Qt.ConnectionType.QueuedConnection)
        self.worker.activity.connect(lambda data:event(self.pulse,data,time.monotonic()),Qt.ConnectionType.QueuedConnection)
        self.clock=QTimer(self);self.clock.setInterval(500);self.clock.timeout.connect(self.refresh_health)
        self.clock.start()
        self.refresh_health()

    def refresh_health(self):
        wait='前台办理，请保持窗口打开' if self.cancellable else '正在提交，暂勿关闭'
        if self.worker.cancel.is_set():
            wait='已请求停止，正在等待安全结束'
        self.health.setText(' · '.join(filter(None,(wait,self.pulse.count_text(),
                            self.pulse.timing(time.monotonic(),alive=self.worker.isRunning())))))
    @Slot(object)
    def deliver_business_event(self,event):self.on_business_event(event)
    @Slot(int,int)
    def stage_rows(self,n,total):
        # Worker.report queues row_progress immediately before its status.
        # Paint the label, footer and bar together when that status arrives.
        self.pending_rows=(n,total)
    @Slot(str)
    def display_report(self,text):
        self.note.setText(text)
        rows,self.pending_rows=self.pending_rows,None
        if rows is not None:self.count(*rows)
    def count(self,n,total):
        from work_feedback import count_local
        count_local(self.pulse,n,total,time.monotonic())
        if total and not self.pulse.origins.get('typed'):
            self.refresh_health()
        self.bar.setRange(0,max(total,1) if total else 0);self.bar.setValue(n)
    def commit_state(self,active):
        self.cancellable=not active;self.cancel_btn.setEnabled(not active and not self.worker.cancel.is_set());self.cancel_btn.setText('正在提交，暂不能取消' if active else '取消当前任务')
    def success(self,result):self.result=result
    def failed(self,message):self.error=message if isinstance(message,Exception) else RuntimeError(message)
    def finish(self):self.complete=True;self._completed=True;self.clock.stop();self.accept()
    def reject(self):
        if self.complete:super().reject()
        elif self.cancellable:self.worker.cancel.set();self.cancel_btn.setEnabled(False);self.note.setText('正在取消，当前安全阶段结束后退出…')
    def keyPressEvent(self,event):
        if event.key()==Qt.Key.Key_Escape and not self.complete:
            self.refresh_health()
            return
        super().keyPressEvent(event)
    def closeEvent(self,event):
        if self.complete:event.accept()
        else:self.refresh_health();event.ignore()

def run(parent,fn,args,title,cancellable=True,*,on_business_event=None,outcome=None):
    host=parent
    while host is not None and not hasattr(host,'work_repository'):host=host.parentWidget()
    if getattr(parent, 'parallel_workflow', False):
        owner = getattr(parent, 'host', host)
        if center := getattr(owner, 'production_tasks', None):
            return wait_for_work(center,parent,fn,args,title,cancellable,on_business_event,outcome)
    task=Task(parent,fn,args,title,cancellable,on_business_event=on_business_event);previous=getattr(host,'_large_io_dialog',None) if host else None
    if host:host._large_io_dialog=task
    try:
        task.worker.start();task.exec();task.worker.wait();result,error=task.result,task.error
    finally:
        if host:host._large_io_dialog=previous
        task.deleteLater()
    if host and host.closing:QTimer.singleShot(0,host.close)
    if error:raise error
    return result


def wait_for_work(center, parent, fn, args, title, cancellable, on_business_event, outcome):
    """Keep a legacy *scoped* editor's result flow without an application-modal wait."""
    state = {}
    loop = QEventLoop()

    def failed(error):
        state['error'] = error

    def finished(item):
        if item.state == 'CANCELLED':
            state['cancelled'] = True
        loop.quit()

    item = center.submit(fn, args, title, scope=getattr(parent,'task_scope',''),
                         route=getattr(parent,'return_task',None),
                         resources=getattr(parent,'task_resources',()),
                         success=lambda result:state.update(result=result), failed=failed, finished=finished,
                         business_event=on_business_event, cancellable=cancellable, outcome=outcome)
    if item is None:
        raise Cancelled('应用正在安全关闭')
    from work_feedback_ui import inline
    inline(parent,item)
    progress_view = getattr(parent, 'show_task_progress', None)
    if progress_view and getattr(item, 'worker', None) is not None:
        item.worker.status.connect(progress_view)
    protect_editor = getattr(parent, "protect_editor_while_waiting", False) and parent.isEnabled()
    if protect_editor:
        parent.setEnabled(False)
    try:
        loop.exec()
    finally:
        if protect_editor:
            parent.setEnabled(True)
    if state.get('cancelled'):
        raise Cancelled('已停止后续动作')
    if 'error' in state:
        raise RuntimeError(state['error'])
    return state.get('result')
