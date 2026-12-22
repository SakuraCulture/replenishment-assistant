"""Opt-in Windows Qt UI regression with synthetic, isolated daily drafts only."""
from collections import Counter
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch
import os
import sys
import time
import traceback

from PySide6.QtCore import Qt,QEventLoop,QTimer
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QAbstractButton, QDialog, QMessageBox, QListWidget
from store_resume_evidence import save, snapshot

TT = 'TT001'
NEW = 'D03_新资料.xlsx'
LEFT = Qt.MouseButton.LeftButton


class Driver:
    def __init__(self, app, win, args):
        from version_info import diagnostic
        self.app,self.h = app,win
        root = Path(args[0]).resolve()
        self.root = root
        settings = root/'settings'
        if (root.parent.name != 'store-resume-runs' or settings != app.data_root.resolve()
                or Path(os.environ['REPLENISHMENT_DATA_DIR']).resolve()!=settings
                or win.work_repository.path.resolve()!=settings/'workbench.sqlite3'
                or (root/'synthetic.txt').read_text('utf-8')!='R100-OFFLINE-SYNTHETIC'):
            raise ValueError('Restricted to explicitly prepared isolated synthetic workspaces')
        self.case = args[1]
        if not self.case.isalnum():
            raise ValueError('Unknown smoke case')
        self.source = root/'input'
        self.out = root/self.case
        self.out.mkdir(exist_ok=False)
        self.t = time.monotonic()
        self.report = dict(version=diagnostic(), frozen=bool(getattr(sys,'frozen',False)),
                           language='Windows Qt · 合成快照，文件框提供冻结原件路径，业务按钮使用真实信号',
                           platform=app.platformName(), window=win.windowTitle(), case=self.case,
                           events=[],checks=[],reads=[],batches=[],shots=[],passed=False)
        self.v = win.daily_desk.prepare
        self.error = None
        self.next_modal = None
        self.last_modal = None
        self.timer = QTimer()
        self.timer.timeout.connect(self.modal)
        self.timer.setInterval(90)
        self.patches = ExitStack()

    @property
    def u(self):
        return self.h.production.updates

    def clock(self):
        return round(time.monotonic()-self.t, 3)

    def event(self, action, **d):
        self.report['events'].append(dict(t=self.clock(),action=action,**d))
        save(self.out/'run.json',self.report)

    def require(self, ok, item, **d):
        self.report['checks'].append(dict(t=self.clock(),item=item,ok=bool(ok),**d))
        if not ok:
            raise AssertionError((item,d))

    def pump(self, ms=60):
        loop=QEventLoop()
        QTimer.singleShot(ms,loop.quit)
        loop.exec()
        if self.error:
            raise RuntimeError(self.error)

    def wait(self, fn, seconds=35):
        end=time.monotonic()+seconds
        while not fn():
            if time.monotonic()>end:
                raise TimeoutError((self.h.status.text(),self.u.note,self.v.summary,self.next_modal))
            self.pump(30)

    def shot(self,name,widget=None):
        path=self.out/(name+'.png')
        if not (widget or self.h).grab().save(str(path)):
            raise RuntimeError(str(path))
        self.report['shots'].append(path.name)

    def modal(self):
        dialog=self.app.activeModalWidget()
        if not dialog or dialog is self.h or not dialog.isVisible():
            self.last_modal=None
            return
        key=(dialog.objectName(),dialog.windowTitle())
        if self.last_modal!=key:
            self.last_modal=key
            self.first_seen=time.monotonic()
            return
        if time.monotonic()-self.first_seen < .14:
            return
        title=dialog.windowTitle()
        if title in ('读取作业','核对保存','保存作业','核对导出','导出确认单','准备完整签发草稿') and time.monotonic()-self.first_seen<45:
            return
        if not isinstance(dialog,QDialog) or title.startswith(('正在','请稍候')):
            return
        visible=[b for b in dialog.findChildren(QAbstractButton) if b.isVisible() and b.isEnabled()]
        labels=[b.text().replace('&','') for b in visible]
        try:
            if self.error:
                dialog.reject()
                return
            if dialog.objectName()=='operatingSelection' and self.case.startswith('odc'):
                self.click(visible[labels.index('选中筛选结果')])
                self.shot('02-本店本次原任务',dialog)
                return self.click(next(x for x in dialog.findChildren(QAbstractButton)
                                       if x.text()=='更新所选门店'))
            if dialog.objectName()=='guidedSigningReview' and self.case=='issue':
                if dialog.refreshing or dialog.preview is None:
                    if time.monotonic()-self.first_seen<25:
                        return
                    raise RuntimeError(dialog.summary.text())
                folder=self.out/'本地签发'
                folder.mkdir(exist_ok=False)
                dialog.destination.setText(str(folder))
                selected=dialog.warehouses()
                self.require(list(selected)==[TT] and len(selected[TT])==1 and
                             dialog.preview[1] and dialog.destination.text()==str(folder),
                             '实际签发预览仅含塔谈一个仓，输出位于本次隔离目录',selected=selected)
                self.shot('06-塔谈单店签发预览',dialog)
                return self.click(dialog.ok)
            name=str(len(self.report['shots'])+1).zfill(2)+'-弹窗'
            self.shot(name,dialog)
            self.event('查看弹窗',title=title,options=labels)
            if title.startswith('作业记录 ·'):
                return self.click(visible[labels.index('继续今日草稿')])
            if '重新计算与最终调整' in title:
                return self.click(dialog.button(QMessageBox.StandardButton.Ok))
            if title=='检查未通过 · 原资料保留':
                return self.click(visible[labels.index('重新检查')])
            if dialog.objectName()=='storeOriginalChoice':
                box=dialog.findChild(QListWidget)
                items=[box.item(i) for i in range(box.count())]
                self.require(len(items)==2,'显示两份同店原件')
                chosen=next(i for i in items if NEW in i.text())
                QTest.mouseClick(box.viewport(),LEFT,pos=box.visualItemRect(chosen).center())
                self.shot('选定一份同店原件',dialog)
                return self.click(next(b for b in dialog.findChildren(QAbstractButton) if b.text()=='采用选中原件'))
            if dialog.objectName()=='storeRecalculation':
                from PySide6.QtWidgets import QLabel
                delta=dialog.findChild(QLabel,'storeNetChange')
                if TT in self.u.comparisons:
                    self.require(delta is not None,'重算后显示净变化')
                    text=' '.join(v.text() for v in dialog.findChildren(QLabel))
                    self.require(delta.isVisible() and '+13 件 · +37.00 元' in delta.text() and
                                 '仅金额变化 0 款' in text, '差异弹窗将净变化与仅金额变化款数分开', net=delta.text())
                target=self.next_modal or '返回'
                self.next_modal=None
                return self.click(visible[labels.index(target)])
            if '商品决策' in title:
                self.report['decision']=title
                return dialog.reject()
            if '保存' in title or '覆盖' in title or '核对今日' in title:
                if self.next_modal == 'save':
                    if isinstance(dialog,QMessageBox):
                        b=dialog.button(QMessageBox.StandardButton.Yes)
                        if b:return self.click(b)
                    return self.click(next(b for b in visible if b.text().startswith(('确认保存','确认覆盖','保存本次','确认更新','覆盖当天记录'))))
            if time.monotonic()-self.first_seen<1.2 and ('读取' in title or not labels):
                return
            raise RuntimeError((title,labels))
        except BaseException:
            self.error=traceback.format_exc()
            dialog.reject()

    def click(self,b):
        if not b or not b.isVisible() or not b.isEnabled():
            raise AssertionError(('按钮不可用', b.text() if b else None,self.h.status.text(),self.u.note))
        self.event('点击',button=b.text(),page=self.h.pages.currentIndex())
        QTest.mouseClick(b,LEFT)
        if self.error:
            raise RuntimeError(self.error)

    def nav(self,key):
        self.click(self.h.navigation.buttons[key])
        self.pump(230)

    def restore(self):
        self.nav('daily')
        self.click(self.h.history_btn)
        self.pump(360)
        if self.h.pages.currentIndex()!=0:
            self.click(self.h.nav[0])
            self.pump(240)
        from datetime import date
        if self.h.readonly or self.h.job_day!=date.today().isoformat():
            raise AssertionError(('需使用测试当天同模型草稿',self.h.job_day))
        self.event('打开今日草稿', day=self.h.job_day, summary=self.v.summary, counts=self.v.counts)

    def select(self,code,more=False):
        from PySide6.QtWidgets import QAbstractItemView
        v=self.v.grid
        i=next(i for i in range(v.proxy.rowCount()) if v.key(v.proxy.index(i,0))==code)
        item=v.proxy.index(i,0)
        v.scrollTo(item,QAbstractItemView.ScrollHint.PositionAtCenter)
        self.pump(110)
        flag=Qt.KeyboardModifier.ControlModifier if more else Qt.KeyboardModifier.NoModifier
        QTest.mouseClick(v.viewport(),LEFT,flag,v.visualRect(item).center())
        self.pump(150)
        self.event('选择行', code=code, selected=self.v.selection(),action_text=self.v.row_btn.text(),
                   scope=self.v.range.text())
        if code not in self.v.selection():
            raise AssertionError((code,self.v.selection()))

    def settled(self):
        h=self.h
        self.wait(lambda: not h.worker and not self.u.busy and not h.auto_check.isActive())
        self.pump(370)
        self.wait(lambda: not h.worker and not self.u.busy)
        # A follow-up calculation can start during the previous paint. Require its
        # own UI acknowledgement, not just the worker's completion flag.
        self.wait(lambda:not h.daily_desk.refresh_timer.isActive() and not h.worker, 3)
        self.event('本步结束', note=self.u.note, status=h.status.text(), counts=self.v.counts,
                   summary=self.v.summary, tasks=[[i.id,i.state,i.message] for i in h.production_tasks.items[:3]],
                   states=dict(Counter(v['state'] for v in h.states.values())))

    def files(self,*paths,add=False,finish=True):
        originals=[str((self.source/p).resolve()) for p in paths]
        if not all(Path(p).exists() for p in originals):
            raise AssertionError(originals)
        self.event('模拟系统文件框返回',paths=originals)
        with patch('work_feedback_ui.choose_workbooks',return_value=originals):
            self.click(self.v.add_button if add else self.v.replace_button)
        if finish:self.settled()

    def observe(self,tag):
        result=snapshot(self.h)
        save(self.out/(tag+'.json'),result)
        return result

    def watch_work(self):
        import batch_service,store_inputs
        calculate=batch_service.run
        check=store_inputs.checked_files
        def jobs(loaded,batch,*args,**kw):
            self.report['batches'].append(dict(start=self.clock(),codes=list(batch)))
            try:return calculate(loaded,batch,*args,**kw)
            finally:self.report['batches'][-1]['finished']=self.clock()
        def files(paths,*args,**kw):
            self.report['reads'].append(list(paths))
            yield from check(paths,*args,**kw)
        self.patches.enter_context(patch.object(batch_service,'run',jobs))
        self.patches.enter_context(patch.object(store_inputs,'checked_files',files))

    def run(self):
        h=self.h
        self.app.setQuitOnLastWindowClosed(False)
        self.timer.start()
        self.event('隔离回放已启动')
        try:
            h.jst_generator.timer.stop()
            h.aoxiang_workflows.timer.stop()
            h.scheduled.timer.stop()
            self.wait(lambda:not h.scheduled.reader)
            h.resize(1450,900)
            self.watch_work()
            self.pump(260)
            from store_resume_cases import exercise
            exercise(self)
            if self.error:raise RuntimeError(self.error)
            self.report['passed']=True
        except BaseException:
            self.report['failure']=traceback.format_exc()
            self.shot('异常现场')
        finally:
            self.timer.stop()
            self.patches.close()
            self.event('结束')
            h.job_dirty=False
            h._discard_close=True
            h.close()
            QTimer.singleShot(250,lambda:self.app.exit(0 if self.report['passed'] else 1))


def start_smoke(app,win,args):
    driver=Driver(app,win,args)
    win._store_smoke=driver
    QTimer.singleShot(450,driver.run)
