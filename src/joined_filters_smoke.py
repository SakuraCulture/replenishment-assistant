"""Windows Qt event regression on isolated sample sets. Never run on a normal user profile."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import sys
import time
import traceback

from PySide6.QtCore import Qt,QPoint,QTimer,QEventLoop
from PySide6.QtWidgets import (QApplication,QAbstractButton,QScrollArea,QListWidget,QMessageBox,
                               QDialog,QWidget,QMenu,QLineEdit,QInputDialog)
from PySide6.QtTest import QTest
from shiboken6 import isValid
from version_info import diagnostic


def sha(path):
    with Path(path).open('rb') as fp:
        return hashlib.file_digest(fp,'sha256').hexdigest()


def dump(path,data):
    path.write_text(json.dumps(data,ensure_ascii=False,indent=2,default=str),'utf-8')


def pause(ms=22):
    loop=QEventLoop()
    QTimer.singleShot(ms,loop.quit)
    loop.exec()


def find(scope,name,typ=QAbstractButton,*,text=False):
    hits=[b for b in scope.findChildren(typ) if b.isVisible() and
          (b.text().replace('&','').strip()==name if text else b.objectName()==name)]
    if len(hits)!=1:raise AssertionError(f'当前页 {name} 匹配 {len(hits)} 个')
    return hits[0]


def show_target(widget):
    p=widget.parentWidget()
    while p:
        if isinstance(p,QScrollArea):p.ensureWidgetVisible(widget,6,6)
        p=p.parentWidget()


def click(widget,pos=None):
    show_target(widget)
    pause(12)
    if not widget.isVisible() or not widget.isEnabled():raise AssertionError(
        '目标不可操作 '+widget.objectName()+' · '+(widget.text() if hasattr(widget,'text') else ''))
    pos=pos if pos is not None else widget.rect().center()
    if not widget.visibleRegion().contains(pos):
        raise AssertionError('目标被遮挡 '+widget.objectName()+' '+str(pos))
    QTest.mouseClick(widget,Qt.LeftButton,Qt.NoModifier,pos)
    pause(30)


def pick(widget,key):
    at=widget.findData(key)
    if at<0:raise AssertionError('没有候选项 '+str(key))
    if at==widget.currentIndex():return
    show_target(widget)
    widget.setFocus()
    QTest.keyClick(widget,Qt.Key_Home)
    for _ in range(at):QTest.keyClick(widget,Qt.Key_Down)
    pause()
    if widget.currentData()!=key:raise AssertionError('下拉项未切换 '+str(key))


def enter(widget,text):
    click(widget)
    QTest.keyClick(widget,Qt.Key_A,Qt.ControlModifier)
    if text:
        # Use an input-method commit for non-ASCII names. Do not touch the user's clipboard.
        from PySide6.QtGui import QInputMethodEvent
        event=QInputMethodEvent()
        event.setCommitString(str(text))
        QApplication.sendEvent(widget,event)
    else:QTest.keyClick(widget,Qt.Key_Backspace)
    pause()


def choose(listing,key,*,check=False):
    def value(it):return it.text() if check else it.data(Qt.UserRole)
    item=next((listing.item(i) for i in range(listing.count()) if value(listing.item(i))==key
               and not listing.item(i).isHidden()),None)
    if item is None:raise AssertionError('候选值不可见 '+key)
    listing.scrollToItem(item)
    show_target(listing)
    pause()
    rect=listing.visualItemRect(item)
    if check:
        listing.setCurrentItem(item)
        listing.setFocus()
        QTest.keyClick(listing,Qt.Key_Space)
        pause()
    else:click(listing.viewport(),rect.center())


def field(bar,k,*,destination=None,alias=None):
    if destination is None:click(bar.add)
    else:click(find(bar.panel,'addRule_'+destination.uid))
    panel=bar.panel
    if alias:
        enter(find(panel,'joinedFieldSearch',QLineEdit),alias)
    choose(find(panel,'joinedFields',QListWidget),k)
    if panel.mode!='value' or panel.spec.key!=k:raise AssertionError('未进入字段 '+k)
    return panel


def values(panel,op,args=()):
    pick(panel.op,op)
    if panel.listing.isVisible():
        for key in set(args)^panel.chosen:
            enter(panel.lookup,key)
            choose(panel.listing,key,check=True)
        enter(panel.lookup,'')
        if panel.chosen!=set(args):raise AssertionError('勾选值不正确 '+str(panel.chosen))
    elif panel.paste.isVisible():
        enter(panel.paste,'\n'.join(args))
    elif panel.entry.isVisible():
        enter(panel.entry,args[0] if args else '')
        if panel.upper.isVisible():enter(panel.upper,args[1] if len(args)>1 else '')
    return panel


def apply(bar,k,op,*args,stage=False,**kw):
    editor=values(field(bar,k,**kw),op,args)
    click(find(editor,'joinedStage') if stage else editor.apply_button)
    if not stage and editor.isVisible():
        raise AssertionError('条件未生效 '+editor.feedback.text())


class Run:
    def __init__(self,app,win,root,mode):
        self.win=win
        self.app=app
        self.root=root
        self.mode=mode
        self.errors=[]
        self.t0=time.monotonic()
        self.report={**diagnostic(),'mode':mode, 'passed':False,'method':'Windows QtTest · 原业务工作台、键鼠事件、隔离合成资料',
                     'frozen':bool(getattr(sys,'frozen',False)), 'windows':str(sys.getwindowsversion()),
                     'exe':sys.executable,'sha256':sha(sys.executable),'pid':os.getpid(),
                     'checks':[],'images':[], 'actions':[], 'entry':'补货助手 / '+mode}
        self.log('启动')
        self.last=time.monotonic()
        self.beats=[]
        self.timer=QTimer(win)
        self.timer.setInterval(25)
        self.timer.timeout.connect(self.beat)
        self.timer.start()

    def beat(self):
        now=time.monotonic()
        self.beats.append([round(now-self.t0,4),round((now-self.last)*1000,2)])
        self.last=now

    def layout(self,label,table,buttons):
        w=table.window()
        vp=table.viewport()
        cols=table.horizontalHeader()
        rows=table.verticalHeader()
        width=vp.width()
        height=vp.height()
        def count(header,n):
            return sum(1 for i in range(header.count()) if not header.isSectionHidden(i)
                       and 0<=header.sectionViewportPosition(i)<=n-header.sectionSize(i))
        def button_state(b):
            return dict(visible=b.isVisibleTo(w),width=b.width(),height=b.height(),
                 enabled=b.isEnabled(),center_accessible=b.visibleRegion().contains(b.rect().center()))
        report=dict(label=label,logical=[w.width(),w.height()],dpr=w.devicePixelRatioF(),table=[width,height],
                    whole_rows=count(rows,height),whole_columns=count(cols,width),
                    controls={name:button_state(btn) for name,btn in buttons.items()})
        self.report.setdefault('geometry',[]).append(report)
        self.log('布局 '+str(report))

    def log(self,text):
        event=[round(time.monotonic()-self.t0,3),text]
        self.report['actions'].append(event)
        with open(self.root/'progress.jsonl','a',encoding='utf8') as f:
            f.write(json.dumps(event,ensure_ascii=False)+'\n')

    def check(self,name,expected,actual):
        if isinstance(actual,set):actual=sorted(actual)
        if isinstance(expected,set):expected=sorted(expected)
        self.report['checks'].append(dict(name=name,expected=expected,actual=actual,passed=expected==actual))
        self.log(name+' '+str(actual)[:150])
        if expected!=actual:raise AssertionError(f'{name}：预期 {str(expected)[:800]} 实测 {str(actual)[:800]}')
        if self.errors:raise AssertionError(str(self.errors))

    def wait(self,fn,label,seconds=35):
        until=time.monotonic()+seconds
        while not fn() and not self.errors and time.monotonic()<until:pause(25)
        if not fn() or self.errors:raise AssertionError('未完成 '+label+str(self.errors))

    def shot(self,name,widget=None):
        pause(88)
        widget=widget or self.win
        file=name+'.png'
        pic=widget.grab()
        if not pic.save(str(self.root/file)):raise IOError('截图保存失败')
        self.report['images'].append(dict(path=file,logical=[widget.width(),widget.height()],
                                        pixels=[pic.width(),pic.height()],scale=widget.devicePixelRatioF()))
        self.log(file)

    def nav(self,key):
        self.log('左侧菜单 '+key)
        click(self.win.navigation.buttons[key])
        pause(100)

    def modal(self,launch,handle,*,match=lambda d:True,seconds=35):
        state=[]
        end=time.monotonic()+seconds
        def inspect():
            dialog=QApplication.activeModalWidget()
            if dialog and match(dialog):
                try:
                    state.append(handle(dialog))
                except BaseException:
                    self.errors.append(traceback.format_exc())
                    self.shot('模态失败',dialog)
                    dialog.reject()
            elif time.monotonic()<end:
                QTimer.singleShot(50,self.win,inspect)
            else:
                self.errors.append('弹窗超时')
                if dialog:dialog.reject()
        QTimer.singleShot(40,self.win,inspect)
        launch()
        if not state:self.wait(lambda:state,'进入业务弹窗',seconds)
        if self.errors:raise RuntimeError(str(self.errors))
        return state[0]

    def start(self):
        from joined_filters_cases import operate
        fault_handler=sys.excepthook
        def problem(*exc):
            self.errors.append(''.join(traceback.format_exception(*exc)))
            self.log(self.errors[-1])
        sys.excepthook=problem
        try:
            self.win.showMaximized()
            pause(320)
            if os.getenv('FILTER_TEST_SIZE'):
                w,h=map(int,os.environ['FILTER_TEST_SIZE'].split('x'))
                self.win.showNormal()
                self.win.resize(w,h)
                pause(350)
            self.report['display']={'screen':str(self.win.screen().geometry()),
                'available':str(self.win.screen().availableGeometry()),'dpr':self.win.devicePixelRatioF(),
                'logical':[self.win.width(),self.win.height()],'dpi':self.win.screen().logicalDotsPerInch()}
            self.log(str(self.report['display']))
            operate(self)
            pause(150)
            if self.errors:raise RuntimeError(str(self.errors))
            self.report['passed']=True
        except Exception:
            self.report['error']=traceback.format_exc()
            self.log(self.report['error'])
            self.shot('失败现场',self.app.activeModalWidget() or self.win)
        finally:
            self.timer.stop()
            self.report['exceptions']=self.errors
            self.report['elapsed_s']=round(time.monotonic()-self.t0,3)
            self.report['max_event_interval_ms']=max((t[1] for t in self.beats),default=0)
            dump(self.root/'event_intervals.json',self.beats)
            dump(self.root/'report.json',self.report)
            sys.excepthook=fault_handler
            self.win.job_dirty=False
            self.win._discard_close=True
            self.win.close()
            QTimer.singleShot(650,lambda:self.app.exit(0 if self.report['passed'] else 1))


def start_smoke(app,win,args):
    root=Path(args[0]).resolve()
    if (Path(app.data_root).resolve()!=root/'settings'
            or win.work_repository.path.resolve()!=root/'settings/workbench.sqlite3'
            or Path(os.environ['LOCALAPPDATA']).resolve()!=root/'local'
            or json.loads((root/'synthetic.json').read_text('utf8'))!={'synthetic':True,'live_platform':False}
            or os.getenv('FILTER_TEST_NONCE')!=root.name):
        raise ValueError('组合筛选仅接受独立验收目录')
    app.setQuitOnLastWindowClosed(False)
    win.filter_acceptance=Run(app,win,root,args[1])
    QTimer.singleShot(480,win.filter_acceptance.start)
