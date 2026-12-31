"""Offline acceptance at the actual maintenance, history and recovery widgets.

Opt-in only. Do not connect a transport. Fixtures and process interruption
are normally owned by an external controller. The separate retention exercise
only handles files it creates inside its own fresh fixture. No restore switch.
"""
from __future__ import annotations

from contextlib import ExitStack
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import time
import traceback
from unittest.mock import patch

from PySide6.QtCore import Qt,QTimer
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QAbstractButton,QDialog,QFileDialog,QLineEdit,QMessageBox

from version_info import diagnostic


def require(value,text):
    if not value:
        raise AssertionError(text)
    return value


def save(path,value):
    with path.open('x',encoding='utf8') as fp:
        json.dump(value,fp,ensure_ascii=False,indent=1,default=str)


def validate(args):
    folder,mode=args
    root=Path(folder).absolute()
    require(root==root.resolve(strict=True) and re.fullmatch('[a-z0-9-]{1,64}',mode),'独立的合成目录和场次')
    for name,sub in (('REPLENISHMENT_DATA_DIR','settings'),('LOCALAPPDATA','local'),('APPDATA','roaming'),
                     ('TEMP','temp'),('USERPROFILE','user')):
        path=Path(os.environ[name])
        require(path==root/sub and path.resolve()==path,'隔离目录不符 '+sub)
    flags=json.loads((root/'synthetic.json').read_text('utf8'))
    require(flags.get('live_platform') is False and flags.get('synthetic') is True
            and flags.get('center_fixture')=='ax-jst-offline-v1','仅允许离线合成夹具')
    require(not any((root/'settings'/p).exists() for p in
            ('aoxiang/component-state/config','jst_catalog_sync/accounts.json','profiles')),'不得配置平台')
    require((root/'settings/workbench.sqlite3').is_file() and not (root/(mode+'-result.json')).exists(),
            '未冻结主库或已有本次结果')
    return root,mode


class Driver:
    def __init__(self,app,win,root,mode):
        self.app,self.win,self.root,self.mode=app,win,root,mode
        self.out=root/(mode+'-result.json')
        self.folder=root/(mode+'-screens')
        self.folder.mkdir()
        self.failed=[]
        self.events=[]
        self.photos=[]
        self.advice=[]
        with Path(sys.executable).open('rb') as f:
            sha=hashlib.file_digest(f,'sha256').hexdigest()
        self.report=dict(synthetic=True,live_platform=False,frozen=bool(getattr(sys,'frozen',False)),
                         version=diagnostic(),exe_sha256=sha,mode=mode,started=datetime.now().astimezone(),
                         windows=str(sys.getwindowsversion()),platform=app.platformName(),
                         actions=self.events,images=self.photos,notices=self.advice,passed=False)
        self.timer=QTimer(win)
        self.timer.setInterval(60)
        self.timer.timeout.connect(self.messages)
        self.timer.start()

    def log(self,action,**data):
        rec=dict(time=time.time(),action=action,**data)
        self.events.append(rec)
        with (self.root/(self.mode+'-events.jsonl')).open('a',encoding='utf8') as f:
            f.write(json.dumps(rec,ensure_ascii=False,default=str)+'\n')

    def shot(self,win,label):
        path=self.folder/(str(len(self.photos)+1).zfill(2)+'-'+label+'.png')
        require(win.grab().save(str(path)),path)
        self.photos.append(str(path.relative_to(self.root)))
        self.log('截图',path=path.name)

    def messages(self):
        box=self.app.activeModalWidget()
        if not isinstance(box,QMessageBox):
            return
        self.advice.append([box.windowTitle(),box.text()[:460]])
        self.shot(box,'提示')
        approve=box.windowTitle() in ('建立经营资料索引','封存所选月份')
        k=QMessageBox.StandardButton.Yes if approve else QMessageBox.StandardButton.Ok
        btn=box.button(k)
        if btn:
            QTest.mouseClick(btn,Qt.MouseButton.LeftButton)
        else:
            box.reject()

    def button(self,parent,text):
        return require(next((b for b in parent.findChildren(QAbstractButton)
                    if (b.text() or b.accessibleName())==text and b.isVisible() and b.window()==parent.window()),None),text+' 不可见')

    def press(self,parent,b):
        if isinstance(b,str):
            b=self.button(parent,b)
        require(b.isVisible() and b.isEnabled(),b.text()+' 不可操作')
        self.log(b.text() or b.accessibleName(),title=b.window().windowTitle())
        pt=b.rect().center()
        if b.inherits('QCheckBox'):
            pt.setX(8)
        QTest.mouseClick(b,Qt.MouseButton.LeftButton,pos=pt)
        QTest.qWait(50)
        require(not self.failed,str(self.failed[-1:]))
        return b

    def select(self,table,index):
        pos=table.model().index(index,0)
        require(pos.isValid(),'缺少目标记录')
        table.scrollTo(pos)
        QTest.qWait(50)
        point=table.visualRect(pos).center()
        require(table.viewport().rect().contains(point),'表行不可见')
        QTest.mouseClick(table.viewport(),Qt.MouseButton.LeftButton,pos=point)
        require(table.currentIndex().row()==index,'确认当前行')
        self.log('选择表行',row=index+1)

    def tab(self,d,i):
        bar=d.tabs.tabBar()
        QTest.mouseClick(bar,Qt.MouseButton.LeftButton,pos=bar.tabRect(i).center())
        require(d.tabs.currentIndex()==i,'未选中页签')
        self.log('切页',tab=d.tabs.tabText(i))
        QTest.qWait(45)

    def modal(self,parent,b,handler):
        def visit():
            d=self.app.activeModalWidget()
            try:
                require(isinstance(d,QDialog) and d!=parent,'弹窗未打开')
                handler(d)
            except BaseException:
                self.failed.append(traceback.format_exc())
                if d:
                    self.shot(d,'弹窗异常')
            finally:
                if d and d!=parent and d.isVisible():
                    d.reject()
        QTimer.singleShot(160,visit)
        self.press(parent,b)

    def policy(self,d):
        require(d.windowTitle()=='按采集范围设置','设置来源')
        for key in ('capture','backfill','history'):
            if key in d.boxes and not d.boxes[key].isChecked():
                self.press(d,d.boxes[key])
                require(d.boxes[key].isChecked(),key)
        require(not d.boxes['retire'].isChecked(),'默认保留原件')
        d.actor.setText('隔离验收')
        d.reason.setText('只读合成资料，按原号回补')
        self.shot(d,'来源开关')
        self.press(d,'确认设置')

    def fill(self,d):
        self.tab(d,1)
        self.press(d,'读取本机采集账本')
        require(d.sources,'无本机回执')
        if self.mode=='check-replay':
            i=next(i for i,k in enumerate(d.source_model.indices) if d.sources[k].event
                   and d.sources[k].event.operation=='QA-JST-2')
            cells=d.source_model.rows[d.source_model.indices[i]]
            require(cells[2]=='冲突待核' and '摘要变化' in cells[5],'不能显示为上次成功')
            self.select(d.source_view,i)
            self.report['replayed']=cells
            self.shot(d,'重开冲突')
            return
        self.shot(d,'回补前')
        self.press(d,'选中筛选结果')
        if self.mode.startswith('create'):
            self.modal(d,'设置选中范围',self.policy)
            self.press(d,'选中筛选结果')
        self.press(d,'按原号回补或继续')
        self.log('回补响应',message=d.note.text())
        self.shot(d,'原号回补')
        require('本次核对结果' in d.note.text() or self.mode=='pause' and '检查点' in d.note.text(),'回补未核实')
        self.tab(d,0)
        self.shot(d,'版本')
        self.report['versions']=[(x['operation_id'],x['id'],x['state']) for x in d.versions]

    def details(self,d):
        require(d.sheet.count()>=1,'完整工作表')
        self.shot(d,'资料详情')
        if d.model.columnCount()>=6 and d.model.rowCount()>=47:
            self.select(d.table,42)
            d.table.scrollTo(d.table.model().index(46,5))
            self.shot(d,'同名字段')
            self.report['duplicates']=[[d.model.index(i,k).data() for k in range(6)] for i in (42,44,46)]
            d.number.setValue(4)
            self.press(d,'查看原行')
            self.shot(d,'原始行')
        if d.sheet.count()>1:
            d.sheet.setFocus()
            QTest.keyClick(d.sheet,Qt.Key.Key_Down)
            self.shot(d,'隐藏附页')
        self.press(d,'关闭')

    def choose(self,d,name):
        self.tab(d,0)
        i=next((j for j,k in enumerate(d.model.indices) if d.filtered[k]['operation_id']==name),None)
        require(i is not None,'找不到指定版本 '+name)
        self.select(d.table,i)

    def inspect(self,d):
        self.choose(d,'qa-ax-001')
        self.press(d,'核验选中版本')
        self.log('版本复核',message=d.note.text())
        self.shot(d,'版本核验')
        if self.mode.startswith('broken'):
            require('未完成' in d.note.text(),'不应通过核验')
            return
        require('核验通过' in d.note.text(),d.note.text())
        self.modal(d,'查看资料详情',self.details)
        folder=self.folder/'export'
        folder.mkdir()
        with patch.object(QFileDialog,'getExistingDirectory',return_value=str(folder)):
            for name in ('导出原件副本','导出业务复原表'):
                self.press(d,name)
                self.log('导出响应',message=d.note.text())
                self.shot(d,name)
                expect=name!='导出原件副本' or self.mode!='absent'
                require(('已生成' in d.note.text())==expect,d.note.text())
            if self.mode not in ('absent','single'):
                self.choose(d,'qa-ax-003')
                self.modal(d,'查看资料详情',self.details)
                self.press(d,'导出业务复原表')
                require('未完成' in d.note.text(),'关键值待核时禁止伪完整导出')
        self.report['exports']=[p.name for p in folder.glob('*.xlsx')]

    def archive(self,d):
        self.tab(d,d.tabs.count()-1)
        self.press(d,'检查月份与占用')
        self.report['months_before']=d.month_data
        self.shot(d,'月份与占用')
        if self.mode=='seal':
            index=next(i for i,k in enumerate(d.sizes.indices) if d.month_data[k][0]=='2025-12')
            self.select(d.months,index)
            self.press(d,'核验并封存所选月份')
            self.log('归档',message=d.note.text())
            self.press(d,'检查月份与占用')
            self.report['months_after']=d.month_data
            self.shot(d,'封存')

    def switch(self,d):
        def decision(v):
            actor,reason=v.findChildren(QLineEdit)
            actor.setText('隔离验收')
            reason.setText('保留所有增量与待核事务')
            self.shot(v,'核实切换影响')
            self.press(v,'确认'+v.windowTitle())
        text={'fallback':'进入兼容模式','resume':'退出兼容模式'}[self.mode]
        self.modal(d,text,decision)
        self.shot(d,'模式结果')
        require('已'+text in d.note.text(),d.note.text())

    def desk(self,d):
        require(d.windowTitle()=='统一经营数据中心','维护入口')
        self.shot(d,'资料中心')
        if self.mode.startswith('create'):
            self.press(d,d.create_btn)
        if self.mode=='index-lost':
            require(not d.center and not d.create_btn.isVisible() and self.advice,'缺失索引不得覆盖重建')
        elif self.mode in ('fallback','resume'):
            self.switch(d)
        elif self.mode in ('seal','months'):
            self.archive(d)
        elif self.mode.startswith(('broken','inspect','absent','single')):
            self.inspect(d)
        elif self.mode=='reconcile':
            self.tab(d,2)
            self.press(d,'查原主库回执并核对')
            self.shot(d,'采用记录')
            self.log('核对结果',message=d.note.text())
        else:
            self.fill(d)
        self.press(d,'关闭')

    def work(self):
        w=self.win
        require(w.work_repository.path==self.root/'settings/workbench.sqlite3','业务入口资料身份')
        w.browser_status.paused=True
        w.browser_status.initial.stop()
        for obj in (w.browser_status,w.jst_fulfillment_runner,w.scheduled):
            obj.timer.stop()
        w.resize(1470,880)
        self.shot(w,'工作台')
        def maintenance(v):
            self.modal(v,'统一经营数据中心',self.desk)
        b=w.navigation.buttons.get('maintenance')
        if not b or not b.isVisible():
            b='数据维护'
        self.modal(w,b,maintenance)

    def rehearse(self):
        # This is a distinct, non-synthetic exercise of an already restored
        # copy. The application always chooses the backup contents itself.
        d=self.win
        for edit,path in zip((d.source,d.pack,d.target),self.rehearsal):
            require(edit.isVisible() and edit.isEnabled(),'离线窗口位置不可用')
            QTest.mouseClick(edit,Qt.MouseButton.LeftButton,pos=edit.rect().center())
            edit.selectAll()
            edit.insert(str(path))
            require(edit.text()==str(path),'演练位置不匹配')
        self.shot(d,'已核对副本和目标')
        names=('新建完整备份','核验已有备份','恢复到独立目录','旧版接手核查')
        responses=(('备份完成 · ',),('核验通过 · ',),('恢复完成，尚未切换 · ',),
                   ('暂停旧版接手 · 备份批次 ','仅可在隔离副本试开旧版 · 备份批次 '))
        for name,prefix in zip(names,responses):
            start=time.perf_counter()
            self.press(d,name)
            duration=time.perf_counter()-start
            result=d.output.toPlainText()
            self.shot(d,name)
            self.log('离线演练回执',stage=name,seconds=duration,text=result)
            require(result.startswith(prefix),result)
        self.report['handoff']=result

    def recovering(self):
        d=self.win
        d.source.setText(str(self.root/'settings'))
        d.pack.setText(str(self.root/'cold'))
        d.target.setText(str(self.root/'recovered'))
        self.shot(d,'备份与恢复入口')
        if self.mode in ('qualify','no-handoff','stale-handoff'):
            self.press(d,'旧版接手核查')
            text=d.output.toPlainText()
            self.report['handoff']=text
            self.shot(d,'旧版接手核查结果')
            require(text.startswith('仅可在隔离副本' if self.mode=='qualify' else '暂停旧版接手 · 备份批次'),text)
            return
        if self.mode=='preview':
            def preview(v):
                self.press(v,'生成暂存清单预览')
                info=v.note.toPlainText()
                self.log('暂存件范围',note=info)
                self.shot(v,'新暂存件')
                self.report['preview']=v.documents
                require(info.startswith('可复核'),info)
                if v.documents:
                    self.select(v.table,0)
                    def cancel(item):
                        self.shot(item,'单件确认')
                        self.press(item,'保留原表')
                    self.modal(v,v.publish,cancel)
                self.press(v,'关闭')
            self.modal(d,'受管新暂存件预览',preview)
            return
        extra=self.root/'external'/'核对凭据.txt'
        if extra.exists():
            with patch.object(QFileDialog,'getOpenFileNames',return_value=([str(extra)],'')):
                self.press(d,d.extra_btn)
        checks=['备份完成','核验通过','恢复完成，尚未切换']
        actions={'backup':(0,1,2),'verify':(1,),'restore':(2,),'reject':(1,2),'invalid':(0,)}
        for n in actions[self.mode]:
            start=time.perf_counter()
            self.press(d,d.actions[n])
            seconds=time.perf_counter()-start
            text=d.output.toPlainText()
            self.shot(d,'离线作业'+str(n))
            self.log('备份或恢复响应',stage=n,seconds=seconds,text=text)
            if self.mode in ('reject','invalid'):
                require(text.startswith('未通过') and not (self.root/'recovered').exists(),text)
            else:
                require(text.startswith(checks[n]),text)

    def inject(self,stack):
        from operating_data import blocks
        from operating_data.store import Center
        from operating_data.audit import ReviewRequired
        raw=Center.capture
        mode=self.mode
        stages={'block':'after_block','month':'after_month','index':'after_publish','pause':'after_block'}
        def watch(center,event,path,*,cancel=None,probe=lambda stage,n:None,supersedes=None):
            def step(stage,n):
                probe(stage,n)
                self.log('分段进度',event=event.id,stage=stage,n=n)
                if stage!=stages.get(mode):
                    return
                if mode=='pause':
                    require(cancel is not None,'取消接口')
                    cancel.set()
                    return
                signal=self.root/(mode+'-cut.json')
                save(signal,dict(pid=os.getpid(),event=event.id,n=n,stage=stage))
                # The external tester validates PID, marker and database
                # state, then terminates only this guarded fixture process.
                from threading import Event
                Event().wait(50)
                raise TimeoutError('没有收到受控的外部故障信号')
            return raw(center,event,path,cancel=cancel,probe=step,supersedes=supersedes)
        stack.enter_context(patch.object(Center,'capture',watch))
        if mode=='validation':
            from operating_data import reference
            def stop(*args,**kwargs):
                signal=self.root/'validation-cut.json'
                save(signal,dict(pid=os.getpid(),stage='validation',sheet=args[0]))
                from threading import Event
                Event().wait(50)
                raise TimeoutError('未接到隔离校验中断信号')
            stack.enter_context(patch.object(reference,'compare_rows',stop))
        if mode=='disk':
            stack.enter_context(patch.object(blocks,'require_room',side_effect=ReviewRequired('隔离注入可用空间不足')))

    def run(self,offline):
        self.app.setQuitOnLastWindowClosed(False)
        try:
            with ExitStack() as stack:
                if offline and self.mode=='verified-copy':
                    self.rehearse()
                elif offline and self.mode=='trial-release':
                    from operating_retention_smoke import exercise
                    exercise(self)
                elif offline:
                    self.recovering()
                else:
                    self.inject(stack)
                    self.work()
            require(not self.failed,self.failed)
            self.report['passed']=True
        except BaseException:
            self.report['error']='\n'.join(self.failed[:1]+[traceback.format_exc()])[:3500]
            self.shot(self.win,'失败')
        finally:
            self.timer.stop()
            self.report['finished']=datetime.now().astimezone()
            save(self.out,self.report)
            if offline:
                self.win.close()
                code=0 if self.report['passed'] else 3
                QTimer.singleShot(0,self.app,lambda:self.app.exit(code))
            else:
                # A window close drains the normal queues and owned sessions.
                # Never stop the application loop while a helper is active.
                self.app.setQuitOnLastWindowClosed(True)
                self.win.close()
                QTimer.singleShot(20000,self.app,lambda:self.app.exit(3))


def freeze_background(win):
    # Inspect the hand-off point before timers can service a pending mock task.
    win.jst_generator.stopped=True
    win.aoxiang_workflows.stopping=True
    for owner in (win.jst_generator,win.aoxiang_workflows,win.scheduled,win.jst_fulfillment_runner):
        owner.timer.stop()
    win.jst_fulfillment_runner.immediate_timer.stop()


def start_smoke(app,win,args,*,offline=False):
    if offline and len(args)==5 and args[1]=='verified-copy':
        from operating_data.rehearsal import validate as validate_rehearsal
        root,mode,paths=validate_rehearsal(args)
        driver=Driver(app,win,root,mode)
        driver.rehearsal=paths
        driver.report.update(synthetic=False,verified_copy=True)
    else:
        root,mode=validate(args)
        require(mode!='verified-copy','恢复演练不能使用合成夹具入口')
        if not offline:
            freeze_background(win)
        driver=Driver(app,win,root,mode)
    QTimer.singleShot(550,lambda:driver.run(offline))
