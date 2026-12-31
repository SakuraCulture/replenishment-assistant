"""Windows click ledger for the daily workbench, in an explicitly empty QA site.

The operator is a Qt mouse driver. It only presses visible controls. File pickers
and network services are fixtures. Business commands and queue timers are real.
"""
from contextlib import ExitStack, closing
from datetime import datetime
import os
from pathlib import Path
import sqlite3
import sys
import threading
import time
import traceback
from types import SimpleNamespace
from unittest.mock import patch

import openpyxl
from PySide6.QtCore import QTimer, QEventLoop, QPoint, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QAbstractButton, QCheckBox, QFileDialog, QMessageBox

from aoxiang_directory import atomic_json, file_hash
from daily_continuity_fixture import Aoxiang, Jst, validate
from version_info import diagnostic


def require(ok, detail):
    if not ok:
        raise AssertionError(str(detail))


def visible(parent, text):
    return next((b for b in parent.findChildren(QAbstractButton)
                 if b.text().strip() == text and b.isEnabled() and b.isVisible()), None)


def stamp():
    return datetime.now().astimezone().isoformat(timespec='milliseconds')


class Walk:
    def __init__(self, app, win, root, phase):
        self.app, self.win, self.root, self.phase = app, win, root, phase
        self.spec, self.sample = validate(win,root,phase)
        self.scenario = self.spec['scenario']
        self.orders = self.sample['orders']
        self.path = win.work_repository.path
        self.n = len(self.orders)
        self.export = root/'signatures'
        self.returns = root/'returns'
        self.images = root/(phase+'-screens')
        self.images.mkdir()
        self.jst = Jst(root,self.scenario,self.sample['stores'],phase)
        if self.spec.get('odc',{}).get('stock'):
            self.jst.folder=root/'settings/jst_catalog_sync'
            self.jst.operating_test=self.spec['odc']
        self.ax = Aoxiang(root,self.spec,self.orders,phase)
        if 'catalog_items' in self.sample:
            self.jst.catalog_items = self.sample['catalog_items']
            self.jst.stock = dict.fromkeys(self.jst.stock,20000)
        self.manager = win.aoxiang_workflows
        self.center, self.desk, self.board = win.production_tasks, win.fulfillment, win.home_console.decisions
        self.ledger = []
        self.started = self.last_beat = time.perf_counter()
        self.waits = []
        self.beats = []
        self.shots = []
        self.stage = '启动'
        self.prefix = ''
        self.result = dict(mode=self.spec['mode'],scenario=self.scenario,phase=phase,
            build=diagnostic(),started=stamp(),platform=app.platformName(),frozen=bool(getattr(sys,'frozen',False)),
            exe=str(sys.executable),exe_sha256=file_hash(Path(sys.executable)),os_build=str(sys.getwindowsversion()),
            synthetic=True,live_platform=False,stores=self.sample['stores'],orders=self.n,
            sample_sha256=self.spec['frozen_sha256'],shots=self.shots,steps=self.ledger,waits=self.waits,
            heartbeat_ms=self.beats,slow_heartbeats=[],platform_calls=dict(jst=self.jst.calls,ax=self.ax.calls),
            checks=[],passed=False)
        from fulfillment_smoke_support import instrument
        instrument(self)
        from progress_smoke import Evidence
        self.paint_trace=Evidence(self)
        self.modal_error = None
        self.last_modal = None
        self.selection = []
        self.store_files = {}
        self.timer = QTimer(win)
        self.timer.setInterval(60)
        self.timer.timeout.connect(self.watch)
        self.advanced = 0

    def mark(self, name, ok=True, **facts):
        self.result['checks'].append(dict(name=name,ok=bool(ok),at=stamp(),**facts))
        self.log(name)
        require(ok, (name,facts))

    def log(self, text):
        with (self.root/(self.phase+'.log')).open('a',encoding='utf8') as f:
            f.write(f'{stamp()} {self.stage} {text}\n')

    def check_running(self):
        from application_runtime import ui_allowed
        if self.win.closing or not ui_allowed():
            self.result['interrupted'] = True
            raise InterruptedError('工作台已关闭，停止隔离回放')

    def pump(self, ms=20):
        self.check_running()
        loop = QEventLoop()
        QTimer.singleShot(ms,loop.quit)
        loop.exec()
        self.check_running()
        if self.modal_error:
            raise AssertionError(self.modal_error)

    def shot(self, widget, name):
        path = self.images/f'{len(self.shots)+1:02d}-{name}.png'
        self.paint_trace.screen_capture=True
        try:
            require(widget.grab().save(str(path)),path)
        finally:
            self.paint_trace.screen_capture=False
        self.shots.append(dict(file=str(path.relative_to(self.root)),at=stamp(),click=len(self.ledger)))
        return self.shots[-1]['file']

    def wait(self, fn, label, timeout=180):
        begin = time.perf_counter()
        self.log('等待 '+label)
        if self.spec.get('io_capacity') and self.sample['stores']==120:
            # Only the external observation window, never application timeouts.
            timeout *= 4
        try:
            while True:
                self.check_running()
                if self.modal_error:
                    raise AssertionError(self.modal_error)
                value = fn()
                if value:
                    return value
                if time.perf_counter()-begin > timeout:
                    raise TimeoutError(label)
                self.pump()
        finally:
            self.waits.append(dict(stage=self.stage,what=label,seconds=round(time.perf_counter()-begin,3)))

    def press(self, control, *, decision=False, name=None):
        self.check_running()
        text = name or control.text().strip() or control.toolTip()
        point = QPoint(9,control.height()//2) if isinstance(control,QCheckBox) else control.rect().center()
        require(control.isVisible() and control.isEnabled() and control.rect().contains(point),text+' 不可操作')
        top = control.window()
        pt = control.mapTo(top,point)
        hit = top.childAt(pt)
        require(hit is control or (hit is not None and control.isAncestorOf(hit)),
                (text,'按钮不可见或被遮挡',str(pt),str(hit)))
        index = len(self.ledger)+1
        row = dict(index=index,stage=self.stage,action=text,window=top.windowTitle(),x=pt.x(),y=pt.y(),
                   trigger=False,at=stamp(),business=decision,exception=bool(self.prefix))
        self.ledger.append(row)
        self.log(f'{index} {text}')
        def acted(*_):
            row['trigger'] = True
        control.clicked.connect(acted)
        self.paint_trace.begin(control,row)
        begin = time.perf_counter()
        try:
            QTest.mouseClick(control,Qt.MouseButton.LeftButton,pos=point)
        finally:
            row['elapsed_ms'] = round((time.perf_counter()-begin)*1000,2)
            try:
                control.clicked.disconnect(acted)
            except RuntimeError:
                pass
        if self.modal_error:
            raise AssertionError(self.modal_error)
        require(row['trigger'],text+' 未触发')
        self.pump(35)

    def watch(self):
        self.paint_trace.sample()
        from signing_review_ui import SigningReview
        from lifecycle_ui import Review
        now = time.perf_counter()
        self.beats.append(round((now-self.last_beat)*1000,1))
        if self.beats[-1]>=250:
            self.result['slow_heartbeats'].append(dict(stage=self.stage,ms=self.beats[-1],at=stamp()))
        self.last_beat = now
        dialog = self.app.activeModalWidget()
        if not dialog or dialog is self.last_modal:
            return
        try:
            if self.scenario=='io-repeat':
                from fulfillment_repeat_smoke import watch
                if watch(self,dialog):
                    return
            if self.spec.get('source_exercise'):
                if not self.modal_error and dialog.windowTitle()=='操作未完成':
                    if not self.spec.get('source_exercise') in ('damaged','invalid','adopt-guard'):
                        self.modal_error='未预期的失败窗口 '+getattr(dialog,'text',lambda:'' )()
                if self.modal_error:dialog.reject()
                return
            if dialog.objectName()=='reusableSources' and self.spec.get('reuse_ui'):
                self.last_modal=dialog
                import preparation_smoke
                return preparation_smoke.watch(self,dialog)
            if dialog.objectName()=='operatingSelection' and self.spec.get('odc'):
                self.last_modal=dialog
                self.press(visible(dialog,'选中筛选结果'))
                self.shot(dialog,'采用清单')
                self.press(visible(dialog,'采用所选资料'),decision=True)
                return
            if (self.scenario=='alloc-pause' and self.phase=='recover'
                    and dialog.windowTitle()=='确认生成聚水潭订单'):
                from PySide6.QtWidgets import QTableView
                self.last_modal=dialog
                model=dialog.findChild(QTableView).model()
                require(model.rowCount()==1 and model.index(0,1).data()==self.result['allocation']['plans'][1]['number'],
                        '手动继续只确认原批剩余一单')
                self.shot(dialog,'手动确认范围')
                self.press(visible(dialog,'确认生成'),decision=True)
                return
            if self.scenario in ('alloc-one','alloc-except') and dialog.windowTitle() in (
                    '确认一键分配下单','所选仓单待核','一键作业结果'):
                from allocation_scope_smoke import check_dialog
                self.last_modal=dialog
                return check_dialog(self,dialog)
            if (self.scenario.startswith('receipt-') or self.scenario=='correct-bound') and dialog.windowTitle().startswith(('逐款入库进度','导出收货进度')):
                self.last_modal=dialog
                from receipt_progress_smoke import watch
                watch(self,dialog)
                return
            if self.scenario=='work-overlap' and self.phase.startswith('heavy-'):
                from history_ui import ArchiveDialog
                if isinstance(dialog,ArchiveDialog):
                    from overlap_smoke import send
                    self.last_modal=dialog
                    return send(self,dialog)
            if isinstance(dialog,QMessageBox):
                self.last_modal = dialog
                self.shot(dialog,'待处理')
                if self.scenario=='draft-race' and self.phase in ('left','right'):
                    from confirmation_race_smoke import conflict
                    return conflict(self,dialog)
                if self.scenario in ('ux-long','ux-short') and dialog.windowTitle()=='有作业尚未结束':
                    self.mark('退出前提示仍在工作，默认保持运行',
                              dialog.defaultButton().text()=='保持运行' and '已发送的只查原编号' in dialog.informativeText(),
                              warning=dialog.text(),explanation=dialog.informativeText())
                    self.close_warning_seen=True
                    return self.press(visible(dialog,'保持运行'))
                if self.scenario=='alloc-unknown' and dialog.windowTitle()=='请核对待核商品':
                    self.result['unknown_warning']=dialog.text()
                    return self.press(dialog.button(QMessageBox.Ok))
                raise AssertionError(dialog.windowTitle()+' '+dialog.text()+' '+dialog.informativeText()+' '+dialog.detailedText())
            if isinstance(dialog,SigningReview) and not dialog.refreshing:
                self.last_modal = dialog
                require(self.stage=='准备与签发', self.stage)
                if self.scenario=='draft-race':
                    from confirmation_race_smoke import confirm
                    return confirm(self,dialog)
                self.shot(dialog,'签发核对')
                require(Path(dialog.destination.text()).resolve()==self.export,dialog.destination.text())
                require(sum(map(len,dialog.warehouses().values())) == self.n, dialog.warehouses())
                if self.scenario=='io-cut' and self.spec['io_point'].startswith('sign-'):
                    atomic_json(self.root/'pre-confirm.json',self.result)
                self.press(dialog.ok,decision=True)
            elif self.scenario=='large-return' and dialog.windowTitle()=='核对手动更正':
                from daily_safety_smoke import inspect_changes
                self.last_modal = dialog
                inspect_changes(self,dialog)
            elif isinstance(dialog,Review):
                self.last_modal = dialog
                require(self.stage=='运营签发', self.stage)
                self.shot(dialog,'运营确认')
                if self.scenario=='large-return':
                    from daily_safety_smoke import inspect_store_review
                    inspect_store_review(self,dialog)
                if self.scenario=='zero-rows':
                    from daily_safety_smoke import verify_zeros
                    verify_zeros(self,dialog,'运营')
                    self.press(visible(dialog,'取消'))
                    return
                if dialog.complete.isVisible() and not dialog.complete.isChecked():
                    self.press(dialog.complete)
                self.press(dialog.save,decision=True)
        except BaseException:
            self.modal_error = traceback.format_exc()
            dialog.reject()

    def view(self, cls):
        return next((v for v in self.center.views.values() if isinstance(v,cls) and v.isVisible()),None)

    def idle(self):
        return not (self.manager.worker or self.manager.queue_reader or any(x.worker for x in self.center.items))

    def status(self):
        return dict(home=self.win.home_tasks.note.text(),home_detail=self.win.home_tasks.note.toolTip(),
                    errors=self.win.home_console.errors, tasks=[(x.title,x.state,x.message[:200]) for x in self.center.items[:10]],
                    decisions=[(d.title,d.action,d.scope) for d in self.board.decisions.values()][:12],
                    messages=self.manager.message,views=[(type(v).__name__,v.windowTitle())
                        for v in self.app.topLevelWidgets() if v.isVisible()],
                    jobs=[(j['kind'],j['state'],len(j['items']),str(next(
                        (i.get('error') for i in j['items'] if i.get('error')),''))[:270])
                        for j in self.manager.store.list()])

    def begin(self):
        self.export.mkdir(exist_ok=True)
        self.returns.mkdir(exist_ok=True)
        w = self.win
        w.browser_status.paused = True
        w.browser_status.initial.stop()
        for job in (w.browser_status, w.jst_fulfillment_runner, w.scheduled):
            job.timer.stop()
        self.manager.client_factory = lambda *_:self.ax
        if self.spec.get('round_test') in ('timer','resume37'):
            self.result['opened_ns']=time.perf_counter_ns()
            self.schedule(sorted((self.root/'sample/sales').glob('*.xlsx')),install=True)
            w.scheduled.timer.start()
        if self.scenario.startswith('receipt-'):
            self.manager.store.clock = lambda: time.time()+self.advanced
        w.resize(1470,880)
        self.timer.start()
        self.log('就绪 '+str(self.result['build'].get('build_id')))

    def schedule(self, files, *, previous=False,install=False):
        from scheduled_smoke import SyntheticPlatforms
        mm = self.win.scheduled
        if not install:
            self.wait(lambda:not mm.reader,'定时准备')
            if 'opened_ns' in self.result:
                from scheduled_prep_smoke import exercise
                return exercise(self,mm)
        import warehouse_catalog as wc
        catalogs = wc.Repository(self.path.parent).catalogs()
        calls = self.result['schedule_reads'] = {'calls':[]}
        if self.spec.get('round_test') in ('timer','defer-one','complete-one','first-timeout','twice-timeout','lost-ack'):
            from scheduled_round_smoke import platforms
            mm.platform=platforms(self,mm,catalogs,files,calls)
        elif self.spec.get('odc',{}).get('first_intake'):
            from operating_acceptance import fresh_schedule
            mm.platform=fresh_schedule(self,mm,catalogs,files,calls)
        else:
            if self.spec.get('odc'):
                from operating_acceptance import scheduled_inputs
                catalogs,manifest=scheduled_inputs(self,catalogs)
            elif self.spec.get('observer_failure'):
                from side_capture_smoke import observe
                manifest=observe(self)
            else:
                mapping=self.spec.get('shared_mapping',{})
                manifest = {'files':[{'file':str(p),'warehouse_code':code,'sha256':file_hash(p)}
                                     for p in files for code in mapping.get(p.name,[p.stem])]}
            mm.platform = lambda cancel:SyntheticPlatforms(mm.repo,catalogs,manifest,cancel,calls)
        if install:return
        if self.spec.get('prep_probe'):
            from scheduled_prep_smoke import exercise
            return exercise(self, mm)
        if previous:
            from datetime import timedelta
            clock = mm.repo.clock
            with patch.object(mm.repo, 'clock', lambda: clock() - timedelta(days=2)):
                task = mm.repo.manual(self.spec['schedule'])
        else:
            task = mm.repo.manual(self.spec['schedule'])
        self.result['schedule_id'] = task['id']
        # begin() stops the dispatcher until the synthetic adapters are installed.
        # A cold start may still be reconciling stores. Keep the normal dispatcher
        # active after enqueue, so a deferred first poll gets its regular retry.
        if not mm.timer.isActive():
            mm.timer.start()
        mm.poll()
        def finished():
            if mm.reader or mm.worker:
                return
            r = mm.repo.get(task['id'])
            return r if r['state'] not in ('REGISTERED','QUEUED','RUNNING') else None
        run = self.wait(finished,'定时计算完成',500)
        self.mark('定时任务计算完成',run['state']=='COMPLETE',state=run['state'],message=run.get('message'))
        if self.spec.get('odc'):
            from operating_acceptance import scheduled_result
            scheduled_result(self,run)
        if previous:
            return run
        mm.timer.start()
        mm.poll()
        route = self.result['review_trace'] = []
        def sample(message=''):
            h = self.win
            route.append(dict(at=stamp(), message=message, busy=mm.busy(),
                              review_blocked=mm.review_blocked(),
                              allocation_worker=bool(h.jst_generator.worker),
                              allocating=h.jst_generator.active_work, committing=h.jst_generator.committing,
                              foreground=bool(h.worker),maintenance=h.aoxiang_workflows.maintenance_depth,
                              publisher=bool(mm.publisher), reader=bool(mm.reader),
                              lease=bool(h.catalog_sessions.session.lease),
                              scheduled=bool(mm.worker), timed=bool(h.timed_workbench.worker),
                              pending=bool(getattr(h,'_large_io_dialog',None)),
                              tasks=[(item.title,item.state) for item in self.center.items[:3]]))
        self.win.statusBar().messageChanged.connect(sample)
        sample('等待审阅入口')
        self.wait(lambda:visible(self.board,'审核本批'),'首页审核本批',25)
        sample('审阅入口可见')
        self.shot(self.win,'定时首页')
        self.result['route_started'] = stamp()
        self.press(visible(self.board,'审核本批'))
        sample('接手已点击')
        self.wait(lambda:getattr(self.win,'scheduled_source_run',None)==task['id'] and self.win.daily_desk.review.sign.isVisible()
                  and self.win.daily_desk.review.sign.isEnabled(), '接手原批次',90)
        self.win.statusBar().messageChanged.disconnect(sample)
        sample('签发可操作')
        self.shot(self.win, '定时接手')
        self.press(self.win.daily_desk.review.sign)

    def sign(self):
        w = self.win
        self.stage = '准备与签发'
        files = sorted((self.root/'sample/sales').glob('*.xlsx'))
        self.selection = list(map(str,files))
        if self.spec.get('resume_issue') and self.scenario=='work-overlap':
            self.result['route_started'] = stamp()
            self.press(self.wait(lambda:w.home_console.resume_btn if w.home_console.resume_btn.isVisible()
                                 and w.home_console.resume_btn.isEnabled() else None,'从首页续作原稿',35))
            self.wait(lambda:not w.worker and w.loaded and len(w.results)==self.sample['stores'],'恢复原结果',45)
            if not w.daily_desk.review.sign.isVisible():
                self.press(w.nav[3])
            self.shot(w,'接手旧版原结果')
            self.press(w.daily_desk.review.sign)
        elif self.spec['mode']=='scheduled':
            self.schedule(files)
        else:
            self.result['route_started'] = stamp()
            self.press(self.wait(lambda:visible(w,'开始日常补货'),'开始补货'))
            if self.spec.get('odc'):
                self.press(self.wait(lambda:visible(w,'经营资料复用' if self.spec.get('reuse_ui')
                                                     else '选择经营版本'),'原采集版本'))
            else:
                self.press(self.wait(lambda:visible(w,'添加补货文件'),'选择建议'))
            self.wait(lambda:not w.worker and w.loaded and visible(w,'获取资料并计算'),'导入建议')
            if self.spec.get('odc'):
                from operating_acceptance import verify_adoption
                verify_adoption(self)
            if getattr(self,'dimensions_report',None):
                from manual_reads import deferred
                self.dimensions_report('manual',fast=deferred(w.loaded),codes=sorted(w.loaded['stores']),
                                       files=[t['path'] for t in w.loaded['intake']['files']],
                                       duplicates=w.loaded['intake'].get('duplicates'))
            self.shot(w,'准备数据')
            if self.spec.get('manual_probe'):
                from preparation_smoke import lanes,observe
                lanes(self)
            self.press(visible(w,'获取资料并计算'))
            if self.spec.get('manual_probe'):
                observe(self)
            run = self.wait(lambda:not w.worker and visible(w,'审核本轮并签发'),'整批计算',500)
            self.shot(w,'计算完成')
            if self.spec.get('pool_probe'):
                from business_pool_smoke import review
                review(self)
            if self.scenario=='draft-race':
                self.press(w.save_job_btn)
                self.wait(lambda:not w.job_dirty and w.saved_time,'多窗核对原稿保存')
                self.shot(w,'已保存待签发草稿')
                return
            self.press(run)
        self.wait(lambda:w.signing_footer.import_returns.isVisible(),'签发落盘')
        if self.spec['mode']!='scheduled' and self.scenario in ('clean','ux-short'):
            self.mark('全范围签发后不提示再次审核计算结果',
                      '结果可审核' not in w.work_strip.title.text(),message=w.work_strip.title.text())
        self.result['sign_done'] = stamp()
        self.shot(w,'已签发')
        files = sorted(self.export.glob('*.xlsx'))
        self.mark('签发单数',len(files)==self.n,actual=len(files))
        if self.spec['mode']=='scheduled':
            run = w.scheduled.repo.get(self.result['schedule_id'])
            from scheduled_snapshots import identity_for
            self.mark('经正式签发才移出定时审核待办',run.get('signed_epoch')==run['epoch'],epoch=run['epoch'],
                      source=getattr(w,'scheduled_source_run',None),review=w.scheduled.review_epoch,
                      signed=[(k,x is identity_for(w.results,k),list(y),z) for k,(x,y,z) in w.production.signed.items()])
        if self.scenario=='work-overlap':
            return
        self.stage='模拟门店填单'
        self.result['store_started'] = stamp()
        if self.scenario=='combined':
            from combined_policy_smoke import fill
            return fill(self,files)
        if self.scenario=='large-return':
            from daily_safety_smoke import fill_from_trial
            return fill_from_trial(self, files)
        seen = set()
        for file in files:
            book = openpyxl.load_workbook(file)
            sheet = book['中心仓动销补货清单']
            code, sku = str(sheet.cell(2,2).value), str(sheet.cell(2,5).value)
            if self.scenario=='zero-rows':
                sku = min(str(sheet.cell(i,5).value) for i in (2,3))
            key = code+'|'+('河北仓' if sku.startswith('0001') else '山东仓')
            expected = self.orders[key]
            detail=expected.get('lines')
            if detail:
                require(set(detail)=={str(sheet.cell(i,5).value) for i in range(2,sheet.max_row+1)},file.name)
            else:
                require(expected['sku']==sku and sheet.max_row==(3 if self.scenario=='zero-rows' else 2),file.name)
            require(key not in seen and sheet.cell(1,17).value=='补货数量',file.name)
            seen.add(key)
            for i in range(2,sheet.max_row+1):
                sheet.cell(i,17).value=detail[str(sheet.cell(i,5).value)]['qty'] if detail else expected['requested']
            book.save(self.returns/file.name)
            self.store_files.setdefault(code, []).append(str(self.returns/file.name))
            book.close()
            if len(seen)%5==0:
                self.pump(1)
        self.selection = [str(p) for p in sorted(self.returns.glob('*.xlsx'))]
        self.mark('逐张回传样本',seen==self.orders.keys(),count=len(seen))

    def next_action(self, stage, phrase, timeout=180):
        self.stage = stage
        if self.phase=='recover':
            control = self.wait(lambda:visible(self.board,phrase),phrase,timeout)
        else:
            btn = self.bridge.next_scope
            def ready():
                if btn.isEnabled() and btn.isVisible() and phrase in btn.text() and self.page.table.isEnabled():
                    return btn
                return None
            control = self.wait(ready,phrase,timeout)
            if phrase=='查看采购预览' and self.scenario in ('clean','selection'):
                self.wait(lambda: ready() and self.page.records and all(
                    h.get('purchase_preview_ready') for h in self.page.records),
                    '采购预览就绪同步到本批清单',15)
                counts = self.bridge.report['fulfillment']['counts']
                self.mark('待授权的正常预览不报异常',counts['attention']==0,
                          exceptions=counts['attention'],count=self.page.count)
            self.mark('本批进度与办理环节一致',self.desk.stage is None
                      and self.bridge.signed_batch and stage in self.desk.guidance.text()
                      and not self.bridge.primary[0].isVisible(),
                      title=self.desk.guidance.text(), action=control.text(), stage=stage,
                      tracking=(self.bridge.report or {}).get('tracking_metrics'))
        self.shot(self.win,self.prefix+phrase)
        self.press(control)

    def feedback(self, count, second=False):
        from lifecycle_batch_ui import BatchImport
        from jst_ui import GenerationDialog
        self.stage = '门店回传'
        self.result.setdefault('feedback_started',stamp())
        if second:
            self.wait(lambda:self.page.table.isEnabled() and self.bridge.more_returns.isVisible(),
                      '继续办理另一批')
            self.press(self.bridge.more_returns)
        else:
            self.press(self.win.signing_footer.import_returns)
        self.page = self.desk.current
        self.bridge = self.page.layout_bridge
        d = self.wait(lambda:self.view(BatchImport),'打开批量回传',15)
        self.wait(lambda:not d.busy and d.pages.currentIndex()==1,'读取回传文件',300)
        self.mark('回传核对覆盖整批',len(d.plan['plans'])==count,files=len(d.plan['plans']))
        self.shot(d,'门店回传')
        if self.spec.get('review_pages') and not second:
            from daily_safety_smoke import verify_review_pages
            verify_review_pages(self, d)
        if self.scenario in ('zero-rows','no-demand'):
            from daily_safety_smoke import verify_zeros
            verify_zeros(self,d.review,'回传')
        if d.review.complete.isVisible() and not d.review.complete.isChecked():
            self.press(d.review.complete)
        self.press(d.review.save,decision=True)
        if self.scenario=='no-demand':
            from daily_safety_smoke import no_demand
            return no_demand(self)
        self.wait(lambda:self.bridge.quick_issue.isVisible() and self.bridge.quick_issue.isEnabled(),
                  '运营签发就绪',180)
        self.mark('回传后直接显示运营签发',self.desk.stage is None and
                  '运营签发' in self.desk.guidance.text(),title=self.desk.guidance.text())
        self.shot(self.win,'待运营签发')
        self.stage='运营签发'
        if self.scenario=='large-return':
            from daily_safety_smoke import adjust
            return adjust(self)
        self.press(self.bridge.quick_issue)
        if self.scenario=='zero-rows':
            self.wait(lambda:'运营' in self.result['zero_checks'],'确认运营统计',12)
            return
        if getattr(self,'on_operations',None):
            return self.on_operations(self)
        self.next_action('库存分配','库存分配')
        d = self.wait(lambda:self.view(GenerationDialog),'显示库存分配',20)
        self.wait(lambda:d.generate_btn.isEnabled(),'库存预览就绪',240)
        self.shot(d,'库存分配')
        if self.scenario.startswith('alloc-') or self.scenario in ('allocate-kill','load-kill','publish-kill'):
            from allocation_recovery_smoke import preview
            return preview(self,d)
        if self.scenario=='combined':
            from combined_policy_smoke import preview
            return preview(self,d)
        if self.scenario.startswith('stock-'):
            from allocation_stock_smoke import preview
            return preview(self,d)
        v = d.plan['payload']
        self.mark('核实分配预览全范围',len(v['plans'])==count,
                  count=len(v['plans']),failures=d.stock_failures,skipped=str(v['skipped'])[:260])
        if self.scenario in ('allocation-refresh', 'allocation-version'):
            from allocation_refresh_smoke import observe
            observe(self, d)
        self.press(d.generate_btn,decision=True)
        self.wait(lambda:not self.view(GenerationDialog),'分配完成自动返回',200)

    def submit(self, count):
        from jst_auto_order_ui import Orders
        d = self.wait(lambda:self.view(Orders),'查看聚水潭预览',30)
        self.wait(lambda:not d.busy and d.buttons['submit'].isEnabled(),'聚水潭可提交',80)
        self.mark('聚水潭授权范围',len(d.selected())==count,count=len(d.selected()))
        self.shot(d,self.prefix+'聚水潭授权')
        if self.scenario=='order-restart':
            from daily_order_checks_smoke import duplicate
            duplicate(self,d.buttons['submit'])
        else:
            self.press(d.buttons['submit'],decision=True)
        if self.scenario=='order-late':
            self.wait(lambda:not self.view(Orders) or not d.busy,'同期更正后核对原导入范围',45)
            if self.view(Orders):
                self.shot(d,'旧单回执归属')
                self.press(d.close_btn)
        self.wait(lambda:not self.view(Orders),'下单完成自动返回',300)
        self.jst.ship()

    def payment(self, count):
        from finance_payments_ui import Review
        from fulfillment_smoke_support import invoice
        from decimal import Decimal
        total=invoice(self,count)
        if self.scenario=='selection':
            self.wait(lambda:self.page.table.isEnabled() and self.page.count==self.n
                      and self.bridge.select_all.isEnabled(),'选择完整仓单范围')
            self.press(self.bridge.select_all)
            self.wait(lambda:len(self.page.checked)==self.n,'跨页勾选',35)
            self.before_selection = set(self.page.checked)
            self.mark('实付前保留原勾选',self.n>len(self.page.records),
                      count=self.n,visible=len(self.page.records))
            self.shot(self.win,'跨页勾选')
        self.next_action('实付核对','批量导入财务付款单',240)
        d = self.wait(lambda:self.view(Review),'显示实付明细',60)
        from fulfillment_smoke_support import inspect_review
        inspect_review(self,d,count,total)
        if self.scenario=='parallel' and self.ax.delayed.is_set():
            self.mark('前批仍在核对，后批已进入实付审核',not self.ax.proceed.is_set() and bool(self.manager.worker))
            if count>10:
                from concurrent_batches_smoke import exercise
                exercise(self,d,count)
            else:
                d.search.setFocus()
                QTest.keyClicks(d.search,'QA87')
            self.pump(80)
            self.shot(d,'前批等待平台后批编辑')
            def editing_state():
                return dict(visible=d.isVisible(),focus=d.search.hasFocus(),query=d.search.text(),
                            active=self.app.activeWindow()==d,checked=sorted(d.chosen),
                            row=d.grid.currentRow(),scroll=d.grid.verticalScrollBar().value(),
                            confirmed=d.complete.isChecked())
            before_edit=editing_state()
            self.ax.proceed.set()
            self.wait(lambda:len(self.ax.state['acknowledged'])==self.n-count,'前批独立完成',60)
            self.pump(600)
            self.mark('前批完成未打断后批或更改实付决定',
                      d.isVisible() and d.search.hasFocus() and d.search.text()=='QA87' and not d.complete.isChecked(),
                      active=d.windowTitle(),query=d.search.text(),first_done=len(self.ax.state['acknowledged']),
                      before_edit=before_edit,after_edit=editing_state())
            self.shot(d,'前批已完成后批仍编辑')
            QTest.keyClick(d.search,Qt.Key.Key_A,Qt.KeyboardModifier.ControlModifier)
            QTest.keyClick(d.search,Qt.Key.Key_Backspace)
        self.shot(d,self.prefix+'实付核对')
        self.press(d.complete)
        if d.extra.isVisible():
            self.mark('新增商品需单独核实',not d.save.isEnabled())
            self.press(d.extra)
        self.press(d.save,decision=True)
        self.wait(lambda:not self.view(Review),'实付保存自动返回',180)
        self.result['paid_at'] = stamp()

    def recover_one_preview(self):
        from aoxiang_workflow_ui import QueueDialog
        self.stage='翱象采购'
        def payment_versions():
            with closing(sqlite3.connect(Path(self.path).resolve().as_uri()+'?mode=ro', uri=True)) as db:
                return list(db.execute("SELECT oid,warehouse,revision,version,digest FROM lifecycle_versions WHERE stage='payment' ORDER BY oid,warehouse,revision,version"))
        def find(state):
            jobs=[x for x in self.manager.store.list() if x['kind']=='prepare']
            if len(jobs)==1 and jobs[0]['state']==state:return jobs[0]
        batch=self.wait(lambda:find('COMPLETED_WITH_ERRORS'),'实付已保存，一张预览待恢复',40)
        def open_original():
            button = self.bridge.next_scope
            self.wait(lambda: button.isVisible() and button.isEnabled() and
                      any(k in button.text() for k in ('处理原单','查看采购预览','核对原任务','查看原作业')),
                      '从当前批次查看原预览',20)
            self.shot(self.win,'实付成功单张待续')
            self.press(button)
            popup=self.wait(lambda:self.view(QueueDialog),'原位核对预览部分失败',20)
            self.wait(lambda:popup.current and popup.current['id']==batch['id'] and
                      '实付已保存' in popup.summary.text() and '采购预览 1/2' in popup.summary.text(),
                      '实付已保存并显示准确采购预览进度',10)
            return popup
        before=payment_versions()
        require(len(before)==2,before)
        [completed]=[i for i in batch['items'] if i['state']=='PREPARED']
        [broken]=[i for i in batch['items'] if i['state']=='REVIEW']
        identity=completed['package']
        proof=file_hash(identity['package_file'])
        d=open_original()
        self.shot(d,'已付预览一张待恢复')
        self.press(visible(d,'收起'))
        self.wait(lambda:not self.view(QueueDialog),'收起后重开原任务',10)
        d=open_original()
        d.table.scrollTo(d.table.model().index(broken['position'],8))
        def visible_retry():
            btn=d.table.cellWidget(broken['position'],8)
            if btn and btn.isVisible() and btn.isEnabled() and '核对原任务并继续' in btn.text():
                if d.childAt(btn.mapTo(d,btn.rect().center())) is btn:
                    return btn
        button=self.wait(visible_retry,'定位待恢复原任务按钮',10)
        self.press(button)
        ready=self.wait(lambda:find('READY'),'只续第二张失败的采购文件',40)
        self.wait(lambda:'采购预览 2/2' in d.summary.text(),'两张采购预览恢复',10)
        self.shot(d,'仅续一张已恢复')
        after=payment_versions()
        attempts=self.result['preview_attempts']
        actual=[k for _,k in attempts]
        first,failed=[i['head']['warehouse'] for i in (completed,broken)]
        self.mark('仅重制失败的一张，已付及已就绪的文件不变，未上传',
                  ready['id']==batch['id'] and before==after and proof==identity['package_sha256']
                  and file_hash(identity['package_file'])==proof and ready['items'][completed['position']]['package']==identity
                  and actual==[first,failed,failed] and not any(c[0] in ('purchase.submit','purchase.start') for c in self.ax.calls),
                  original=identity['id'],batch=batch['id'],before=before,after=after,actual=actual,sha=proof)
        self.press(visible(d,'收起'))
        self.wait(lambda:not self.view(QueueDialog),'恢复完成返回工作台',10)

    def authorize(self, count):
        from aoxiang_workflow_ui import QueueDialog
        from daily_purchase_continuity import pending
        if self.scenario=='selection':
            self.wait(lambda:self.bridge.next_scope.isVisible() and '查看采购预览' in self.bridge.next_scope.text()
                      and self.page.table.isEnabled() and len(self.page.checked)==self.n and
                      all(h.get('present',{}).get('payment') for h in self.page.checked.values()),
                      '实付后原勾选跨页更新',70)
            self.mark('勾选仍为同一批，全部已付款',set(self.page.checked)==self.before_selection,
                      checked=[(h['number'],h['status']) for h in self.page.checked.values()])
            self.shot(self.win,'实付保存后原勾选')
        self.next_action('翱象采购','查看采购预览',min(350,50+self.n*4))
        d = self.wait(lambda:self.view(QueueDialog),'查看翱象授权范围',20)
        self.wait(lambda:d.upload_btn.isEnabled(),'预览就绪',20)
        self.mark('原实付范围自动生成采购预览',len(d.checked_uploads())==count and not pending(self.path),
                  selected=len(d.checked_uploads()),batch=d.current['id'])
        self.mark('按关联采购单自动查实收提示',d.follow_receipts.isVisible() and d.follow_receipts.isChecked())
        self.shot(d,self.prefix+'翱象授权')
        if self.scenario=='ux-split':
            from progress_smoke import split_upload
            return split_upload(self,d)
        self.press(d.upload_btn,decision=True)
        self.wait(lambda:not self.view(QueueDialog),'授权后返回',40)
        self.result['authorization_done'] = stamp()

    def receipts(self, total):
        self.stage = '收货同步'
        if self.scenario.startswith('receipt-') and self.scenario not in ('receipt-wait','receipt-rollback'):
            from receipt_progress_smoke import inspect
            inspect(self)
        if self.scenario in ('receipt-wait','receipt-rollback'):
            def held():
                if not self.idle():
                    return
                rows = self.manager.store.schedules()
                if len(rows)==total and all(x.get('last_state')=='IDLE' and x['enabled']
                                           and not x['terminal'] and x['next_at']>time.time() for x in rows):
                    return rows
            rows = self.wait(held,'原采购未收货，等待下一次查询',80)
            self.mark('未到货不写入实收',not self.ax.state['acknowledged'] and not self.stage_count('receipt'),
                      waiting=[dict(id=x['id'],po=x['order_id'],next_at=x['next_at']) for x in rows])
            self.shot(self.win,'待平台实际收货')
            if self.scenario=='receipt-rollback':
                proof={x['id']:x['order_id'] for x in rows}
                self.result['pending_po']=proof
                if self.phase=='exercise':
                    self.mark('保留已关联采购单，关闭时没有实收',len(proof)==self.n and len(set(proof.values()))==self.n)
                    return
                from daily_continuity_fixture import load
                start=load(self.root/'exercise-result.json')
                self.mark('沿原采购单核实，未重做实付或提交',
                          proof==start['pending_po'] and start['exe_sha256']==self.result['exe_sha256']
                          and self.stage_count('payment')==self.n and not self.jst.calls
                          and not any(c[0] in ('purchase.start','purchase.submit') for c in self.ax.calls))
            self.ax.hold = False
            self.advanced = 3605
            self.log('隔离时钟前移 3605 秒，模拟平台出现终态凭据')
        self.wait(lambda:len(self.ax.state['acknowledged'])>=total,'按关联采购号回查实收',680)
        self.wait(self.idle,'完成同步',120)
        self.wait(lambda:sum(h['status']=='已结束' for h in (self.win.home_tasks.data or {}).get('heads',()))==total,
                  '首页已结束仓单数自动同步',35)
        self.pump(600)
        heads = (self.win.home_tasks.data or {}).get('heads',())
        self.mark('首页履约结果无需人工刷新',sum(h['status']=='已结束' for h in heads)==total,
                  statuses={h['number']:h['status'] for h in heads})
        if total==self.n and self.phase!='recover' and not hasattr(self.ax,'variants'):
            self.wait(lambda:self.page.table.isEnabled() and '本批已结束' in self.desk.guidance.text(),
                      '本批进度自动收尾',40)
            self.mark('本批已结束，无需重导或回看',not self.bridge.more_returns.isVisible()
                      and not self.bridge.next_scope.isVisible()
                      and self.bridge.report['navigation_counts']['finished']==self.n,
                      guidance=self.desk.guidance.text(),orders=self.n)
        if hasattr(self.ax,'variants'):
            from receipt_progress_smoke import check_final
            check_final(self)
        self.shot(self.win,self.prefix+'同步结果')
        self.mark('同步已核对原采购号',len(self.ax.state['acknowledged'])==total,
                  count=len(self.ax.state['acknowledged']))

    def stage_count(self, stage):
        with closing(sqlite3.connect(self.path.resolve().as_uri()+'?mode=ro',uri=True)) as db:
            return db.execute('SELECT COUNT(*) FROM lifecycle_versions WHERE stage=?',(stage,)).fetchone()[0]

    def late_reply(self):
        from aoxiang_workflow_ui import QueueDialog
        self.receipts(self.n-1)
        self.prefix = '异常恢复'
        self.next_action('翱象采购','处理原单',30)
        d = self.wait(lambda:self.view(QueueDialog),'查看未决采购',10)
        self.wait(lambda:d.current and d.recover_btn.isEnabled(),'保留未决原任务',15)
        original = d.current['id']
        seq = d.current['sequence']
        key, task = self.ax.lost
        self.shot(d,'缺少唯一任务号')
        self.press(d.recover_btn)
        self.wait(lambda:d.current and d.current['sequence']>seq and d.recover_btn.isEnabled()
                  and self.idle() and d.current['state']=='COMPLETED_WITH_ERRORS','原号仍未查到',25)
        self.mark('未取得唯一受理号仅核对原单，另一仓已完成',original==d.current['id']
                  and len(self.ax.state['acknowledged'])==self.n-1 and key not in self.ax.state['acknowledged']
                  and self.ax.calls.count(['purchase.submit',key])==1
                  and self.ax.calls.count(['purchase.start',key])==0,original=original,purchase_id=key)
        self.shot(d,'仅核对不重发')
        self.ax.publish_late_reply()
        self.press(d.recover_btn)
        self.wait(lambda:key in self.ax.state['acknowledged'],'原受理号迟到后完成',60)
        self.mark('沿原任务号处理迟到回执',self.ax.calls.count(['purchase.start',key])==1,
                  original=original,task=task)

    def fault(self, stack):
        if self.scenario=='restart':
            import lifecycle_recovery
            original = lifecycle_recovery._publish
            def before_ack(path,value):
                if value['state']=='completed' and any(x['stage']=='payment' for x in value['entries']):
                    atomic_json(self.root/'exercise-result.json',{**self.result, 'interrupted':True,
                                'interrupted_at':stamp(), 'committed':value['id']})
                    atomic_json(self.root/'ready-kill.json',{'pid':os.getpid(),'identity':value['id']})
                    threading.Event().wait(55)
                return original(path,value)
            stack.enter_context(patch.object(lifecycle_recovery,'_publish',before_ack))
        elif self.scenario in ('preview-fault','preview-ack','preview-auto'):
            import aoxiang_preview_scope
            original = aoxiang_preview_scope.enqueue
            attempts = self.result['preview_attempts'] = []
            def interrupt(*args,**kwargs):
                attempts.append(stamp())
                if (self.scenario=='preview-fault' and len(attempts)<=4 or self.scenario=='preview-auto' and len(attempts)<=2):
                    raise OSError('隔离注入，采购预览登记前暂不可用')
                reply = original(*args,**kwargs)
                if self.scenario=='preview-ack' and len(attempts)==1:
                    raise OSError('隔离注入，采购预览已登记，应答中断')
                return reply
            stack.enter_context(patch.object(aoxiang_preview_scope,'enqueue',interrupt))
        elif self.scenario=='preview-one':
            import aoxiang_purchase_tasks as tasks
            require(self.n==2 and self.sample['stores']==1, '双仓隔离预览样本')
            original = tasks.generate
            attempts = self.result['preview_attempts'] = []
            def generate(plan, *args, **kwargs):
                attempts.append([stamp(), plan['head']['warehouse']])
                if len(attempts)==2:
                    raise OSError('隔离注入，第二张采购文件暂不可写')
                return original(plan, *args, **kwargs)
            stack.enter_context(patch.object(tasks, 'generate', generate))
        elif self.scenario=='busy':
            from aoxiang_workflow_runner import Runner
            original = Runner.prepare_item
            attempts = self.result['preview_attempts'] = []
            def busy(*args,**kwargs):
                attempts.append(stamp())
                if len(attempts)==1:
                    raise sqlite3.OperationalError('database is locked')
                return original(*args,**kwargs)
            stack.enter_context(patch.object(Runner,'prepare_item',busy))

    def verify(self):
        self.result['route_finished'] = stamp()
        actual = [c for c in self.jst.calls if c[0]=='order.import']
        self.mark('两平台各提交一次',len(self.jst.orders)==self.n and
                  len(set(self.ax.state['uploads']))==len(self.ax.state['uploads'])==self.n and
                  (self.phase=='recover' or len(actual)==self.n),jst=len(actual),ax=len(self.ax.state['uploads']))
        self.mark('全部点击触发',all(x['trigger'] for x in self.ledger))
        self.mark('实付与实收按原仓单各一次',
                  self.stage_count('payment')==self.stage_count('receipt')==self.n,
                  payment=self.stage_count('payment'),receipt=self.stage_count('receipt'))
        if self.scenario in ('preview-fault','preview-ack','preview-auto','busy'):
            attempts = len(self.result['preview_attempts'])
            expected = {'preview-fault':5,'preview-auto':3,'preview-ack':1,'busy':self.n+1}[self.scenario]
            self.mark('预览中断后无重复登记',attempts==expected and
                      sum(j['kind']=='prepare' for j in self.manager.store.list())==1,attempts=attempts)
        if self.scenario=='unknown':
            self.mark('平台受理后应答中断沿原任务核对',self.ax.interrupted and
                      any(c[0]=='order.lookup' for c in self.jst.calls))
        errors = [i.title for i in self.center.items if i.state=='FAILED']
        if self.scenario in ('clean','receipt-wait','restart'):
            self.mark('后台无失败任务',not errors,failed=errors)
        if self.scenario in ('clean','receipt-wait'):
            extra=int(bool(self.spec.get('odc')) and self.spec['mode']=='manual')
            self.mark('保留七项人工决定'+('及版本选择' if extra else ''),
                      sum(c['business'] for c in self.ledger)==7+extra)
            self.mark('正常路径点击',len(self.ledger)<=(20 if self.spec['mode']=='manual' else 18)+2*extra,
                      actual=len(self.ledger))

    def walk(self, stack):
        if self.scenario=='io-cut':
            import fulfillment_cut_smoke as cuts
            if self.phase=='recover':
                return cuts.replay(self,stack)
            cuts.install(self,stack)
        if self.scenario=='io-repeat':
            from fulfillment_repeat_smoke import exercise
            return exercise(self)
        if self.spec.get('prep_fault') and self.phase=='exercise':
            from prep_fault_smoke import inject
            inject(self,stack)
        if self.spec.get('source_exercise') and self.phase=='exercise':
            from reuse_ui_smoke import run
            return run(self,stack)
        if self.spec.get('prep_probe') and self.spec['mode']=='scheduled':
            return self.schedule(sorted((self.root/'sample/sales').glob('*.xlsx')))
        if self.scenario=='work-overlap':
            if self.phase=='exercise':return self.sign()
            from overlap_smoke import exercise
            return exercise(self,stack)
        if self.scenario=='draft-race':
            from confirmation_race_smoke import exercise
            return exercise(self)
        if self.scenario in ('strategy-parallel','strategy-serial') and self.phase=='exercise':
            from strategy_daily_smoke import exercise
            return exercise(self,stack)
        if self.scenario in ('allocation-refresh', 'warehouse-tasks', 'allocation-version'):
            from allocation_refresh_smoke import exercise
            return exercise(self, stack)
        if self.scenario in ('handoff', 'merge-wait', 'zero-rows', 'payment-entry','no-demand','mixed-payment','large-return'):
            from daily_safety_smoke import exercise
            return exercise(self, stack)
        if self.phase=='exercise':
            self.sign()
        stack.enter_context(patch('catalog_session_ui.manager',lambda *_: SimpleNamespace(session=self.jst)))
        if self.scenario=='receipt-rollback' and self.phase=='recover':
            self.press(self.win.navigation.buttons['tracking'])
            self.receipts(self.n)
            self.verify()
            return
        if self.scenario=='order-restart' and self.phase=='recover':
            from daily_order_checks_smoke import resume
            return resume(self)
        if self.scenario.startswith('alloc-') or self.scenario in ('allocate-kill','load-kill','publish-kill'):
            from allocation_recovery_smoke import exercise
            return exercise(self,stack)
        if self.scenario.startswith('stock-'):
            from allocation_stock_smoke import prepare
            prepare(self,stack)
            return self.feedback(self.n)
        if self.scenario=='combined':
            self.jst.stock=self.sample['stock']
            self.jst.carton=4
            return self.feedback(self.n)
        if self.scenario=='separate-holds':
            from concurrent_batches_smoke import retained
            return retained(self)
        if self.scenario=='parallel':
            first,*rest = list(self.store_files.values())
            second=[path for files in rest for path in files]
            self.selection = first
            self.feedback(len(first))
            self.next_action('聚水潭下单','核对并下单',100)
            self.submit(len(first))
            self.payment(len(first))
            self.authorize(len(first))
            self.wait(self.ax.delayed.is_set,'前批平台受理未核对')
            self.selection = second
            self.feedback(len(second),second=True)
            self.next_action('聚水潭下单','核对并下单',100)
            self.submit(len(second))
            self.payment(len(second))
            self.authorize(len(second))
            self.receipts(self.n)
            self.verify()
            return
        incomplete = 5 if self.scenario=='partial' else 0
        first = self.n-incomplete
        if self.phase=='exercise':
            self.feedback(self.n)
            self.next_action('聚水潭下单','核对并下单',270)
            if self.scenario=='identity-reject':
                from fulfillment_smoke_support import reject_identity
                return reject_identity(self)
            self.submit(first)
            if self.scenario=='detail-retry':
                from daily_order_checks_smoke import delayed_details
                delayed_details(self)
            if self.scenario=='order-late':
                from daily_order_checks_smoke import late
                return late(self)
            self.fault(stack)
            self.payment(first)
            if self.scenario=='order-modified':
                from daily_order_checks_smoke import modified
                return modified(self)
            if self.scenario in ('correct-preview','correct-bound'):
                from finance_review_smoke import exercise
                return exercise(self)
            if self.scenario in ('finance-split','finance-scope'):
                first=self.n-2 if self.scenario=='finance-split' else 3
            if self.scenario=='preview-one':
                self.recover_one_preview()
            if self.scenario=='preview-fault':
                self.prefix = '异常'
                from progress_smoke import after_notification
                self.wait(lambda:'原批重试预览' in self.bridge.next_scope.text(),'等待平台预览本轮恢复耗尽',40)
                after_notification(self)
                self.next_action('翱象采购','原批重试预览',40)
                self.mark('仅重试采购预览，原实付完整',self.stage_count('payment')==self.n)
                self.prefix = ''
        else:
            self.mark('重启后已提交的实付仍存在',self.stage_count('payment')==self.n)
        self.authorize(first)
        if self.scenario in ('ux-long','ux-short','ux-drift'):
            from progress_smoke import long_wait
            long_wait(self)
        if self.scenario=='slow-ax':
            from fulfillment_smoke_support import verify_wait
            verify_wait(self)
        if self.scenario=='export-cut':
            from native_verification_smoke import check
            check(self)
        if self.scenario=='no-id':
            self.late_reply()
        self.receipts(first)
        if self.scenario=='receipt-rollback':
            return
        if self.scenario in ('finance-split','finance-scope'):
            self.mark('仅确认范围产生付款采购和实收',
                      self.stage_count('payment')==self.stage_count('receipt')==len(set(self.ax.state['uploads']))==
                      len(self.ax.state['uploads'])==first, paid=self.stage_count('payment'),
                      uploaded=self.ax.state['uploads'],held=self.n-first)
            return
        if incomplete:
            self.mark('正常单独立完成，失败单没有下单',
                      len(self.jst.blocked)==incomplete and not self.jst.blocked.intersection(self.jst.orders)
                      and len(self.jst.orders)==self.stage_count('receipt')==first,done=first,
                      original_failed=sorted(self.jst.blocked),completed=sorted(self.jst.orders))
            self.jst.unblock = True
            self.prefix = '异常恢复'
            self.next_action('聚水潭下单','核对原任务',30)
            self.submit(incomplete)
            self.payment(incomplete)
            self.authorize(incomplete)
            self.receipts(self.n)
        self.verify()

    def run(self):
        try:
            with ExitStack() as stack:
                stack.enter_context(patch.object(QFileDialog,'getOpenFileNames',lambda *a,**k:(self.selection,'Excel (*.xlsx)')))
                stack.enter_context(patch.object(QFileDialog,'getExistingDirectory',lambda *a,**k:str(self.export)))
                stack.enter_context(patch('export_locations.initial_directory',lambda *a,**k:str(self.export)))
                self.walk(stack)
                self.result['passed'] = True
        except BaseException:
            self.result['error'] = traceback.format_exc()
            self.log(self.result['error'])
            if self.result.get('interrupted'):
                return
            for w in self.app.topLevelWidgets():
                if w.isVisible():
                    try:
                        self.shot(w,'异常')
                    except Exception:
                        pass
        finally:
            self.ax.proceed.set()
            self.timer.stop()
            self.paint_trace.end()
            self.result['finished'] = stamp()
            try:
                self.result['status'] = self.status()
            except Exception:
                self.result['status_error'] = traceback.format_exc()
            atomic_json(self.root/(self.phase+'-result.json'),self.result)
            self.win.job_dirty = False
            self.win._discard_close = True
            if not self.result.get('interrupted'):
                self.win.close()
                QTimer.singleShot(15000, self.app, lambda:self.app.exit(1))


def start_smoke(app, win, args):
    root, phase = Path(args[0]).resolve(), args[1]
    walk = win._daily_qa = Walk(app,win,root,phase)
    walk.begin()
    if walk.scenario=='visual-desk':
        from daily_visual_observer import install
        return install(walk)
    QTimer.singleShot(10,walk.run)
