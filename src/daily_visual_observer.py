"""Manual desktop acceptance inside the signed-off synthetic smoke transport.

No QTest, button calls, dialog answers, file-picker replacement or state advances.
Only the marked isolated test site can use this observer. Machine actions are
the production workers and the ordinary user-facing commands.
"""
from time import monotonic, time
from types import SimpleNamespace
from contextlib import ExitStack
from unittest.mock import patch
from threading import Lock
import os
import traceback

from PySide6.QtCore import QObject, QTimer, QEvent
from PySide6.QtWidgets import QAbstractButton, QFileDialog
from aoxiang_directory import atomic_json


class Observer(QObject):
    def __init__(self,w):
        super().__init__(w.win)
        self.w=w
        self.snap=None
        self.last_view=None
        self.stack=ExitStack()
        self.due=0
        self.finance=Lock()
        self.access=None

    def install(self):
        w=self.w
        assert w.n==60 and w.phase=='exercise' and w.sample['stores']==40
        assert w.root.parent.name=='qa-data' and w.scenario=='visual-desk'
        assert (w.root/'synthetic.json').exists() and (w.root/'settings').resolve()==w.path.resolve().parent
        assert all((w.root/p).resolve().parent==w.root for p in ('settings','signatures','returns','exercise-screens'))
        w.win.setWindowTitle(w.win.windowTitle()+' · 60张隔离体验 · '+w.root.name)
        self.stack.enter_context(patch('catalog_session_ui.manager',lambda *_:SimpleNamespace(session=w.jst)))
        w.timer.stop()
        self.refresh=QTimer(self)
        self.refresh.setInterval(125)
        self.refresh.timeout.connect(self.sample)
        self.refresh.start()
        w.app.installEventFilter(self)
        w.app.aboutToQuit.connect(self.finish)
        w.result['window_access']=[]
        w.result['observation']=dict(mode='原生窗口交互，仅模拟外部数据，不自动操作',pid=os.getpid())
        self.persist('visual-in-progress.json')

    def eventFilter(self,obj,event):
        if not isinstance(obj,QAbstractButton) or not obj.isVisible() or event.type()!=QEvent.MouseButtonPress:
            return False
        top=obj.window()
        if isinstance(top,QFileDialog) or not obj.isEnabled():return False
        try:
            w=self.w
            caption=obj.text().replace('&','').strip() or obj.accessibleName() or obj.toolTip()
            event_row=dict(index=len(w.ledger)+1,at=time(),window=top.windowTitle(),action=caption[:96])
            w.ledger.append(event_row)
            self.snap=None
            w.shot(top,'点击前')
            w.paint_trace.begin(obj,event_row)
        except Exception:
            self.w.result['observer_error']=traceback.format_exc()
        return False

    def access_sample(self):
        """Observe modal work and available actions without clicking or running a worker."""
        from production_tasks import ACTIVE
        w=self.w
        strip=w.win.work_strip
        modal=w.app.activeModalWidget()
        at=time()
        jobs=sorted((str(key),item.title,bool(item.committing))
                    for key,item in strip.entries.items() if item.state in ACTIVE)
        dialog=modal.windowTitle() if modal else ''
        picker=isinstance(modal,QFileDialog)
        actions=[]
        if modal and not picker:
            actions=[btn.text()[:64] for btn in modal.findChildren(QAbstractButton)
                     if btn.isVisible() and btn.isEnabled() and btn.text().strip()][:15]
        current=(len(w.ledger),dialog,picker,actions,jobs)
        spans=w.result['window_access']
        if self.access!=current:
            self.access=current
            spans.append(dict(at=at,until=at,click=len(w.ledger),modal=dialog,picker=picker,
                              actions=actions,jobs=jobs,samples=1,max_gap_ms=0))
        else:
            rec=spans[-1]
            rec['max_gap_ms']=max(rec['max_gap_ms'],round((at-rec['until'])*1000,2))
            rec['until']=at
            rec['samples']+=1

    def sample(self):
        w=self.w
        try:
            w.paint_trace.sample()
            self.access_sample()
            t=monotonic()
            dlg=w.app.activeModalWidget() or w.app.activeWindow()
            if dlg and dlg.isVisible() and not isinstance(dlg,QFileDialog):
                key=(dlg.windowTitle(),len(w.ledger))
                if key!=self.last_view:
                    self.last_view=key
                    self.snap=t+.65
                elif self.snap and t>=self.snap:
                    self.snap=None
                    w.shot(dlg,'操作后')
            if t>self.due:
                self.due=t+5
                self.persist('visual-in-progress.json')
        except Exception:
            w.result['observer_error']=traceback.format_exc()

    def persist(self,name):
        atomic_json(self.w.root/name,self.w.result)

    def finish(self):
        w=self.w
        self.refresh.stop()
        w.app.removeEventFilter(self)
        self.stack.close()
        w.result['closed_at']=time()
        try:
            w.paint_trace.end()
        finally:
            self.persist('exercise-result.json')


def install(w):
    w.observer=Observer(w)
    w.observer.install()
