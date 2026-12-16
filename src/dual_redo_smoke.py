"""Drive the production workbench in a synthetic, offline two-platform run."""
from contextlib import closing,contextmanager
import json
import os
from pathlib import Path
import sqlite3
import sys
from time import monotonic
import traceback
from types import SimpleNamespace
from unittest.mock import patch

from PySide6.QtCore import QTimer,Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QLabel,QMessageBox,QTableView

from aoxiang_directory import atomic_json
from aoxiang_ui_common import ComponentDialog
from aoxiang_workflow_ui import QueueDialog,ReceiptSelection
import catalog_session_ui
from dual_redo_fixture import ControlledAx
from jst_auto_order_ui import Orders
import jst_cancellation
import jst_order_store
from order_redo_smoke import Exercise,button,load
import work_repository as wr


class Dual(Exercise):
    def view(self,kind,identity=None):
        def find():
            return next((d for d in self.win.production_tasks.views.values()
                         if isinstance(d,kind) and d.isVisible() and (identity is None or d.id==identity)),None)
        self.wait(find,kind.__name__)
        return find()

    def wait(self,predicate,label):
        end=monotonic()+30
        while not predicate():
            QMessage=self.app.activeModalWidget()
            if isinstance(QMessage,QMessageBox):
                self.shot(QMessage,'待处理')
                raise AssertionError(QMessage.windowTitle()+' '+QMessage.text())
            if monotonic()>end:
                self.shot(self.app.activeWindow() or self.win,'超时')
                raise AssertionError(label+' · '+self.manager.message)
            QTest.qWait(50)

    def snapshots(self):
        with closing(sqlite3.connect(self.ax.ledger.as_uri()+'?mode=ro',uri=True)) as db:
            return [json.loads(v[0]) for v in db.execute('SELECT payload FROM purchase_creates ORDER BY rowid')]

    def queue(self,batch):
        button(self.win.home_console,'查看翱象批次作业').click()
        dlg=self.view(QueueDialog)
        pos=dlg.jobs.findData(batch)
        assert pos>=0,(batch,dlg.jobs.count())
        dlg.jobs.setCurrentIndex(pos)
        self.wait(lambda:dlg.current and dlg.id==batch,'原上传批次')
        assert len(dlg.current['items'])==1 and dlg.current['items'][0]['key']==self.heads[self.wh]['number']
        self.shot(dlg,'原批次')
        return dlg

    def step(self,stage):
        self.win.show_section(3)
        self.win.fulfillment.nav[stage].click()
        page=self.win.fulfillment.current
        if stage=='jst':
            self.wait(lambda:page.data is not None and not page.reading,'分配仓单')
        else:
            self.wait(lambda:getattr(page,'applied_request',None) is not None and page.table.isEnabled(),'履约仓单')
        def scope():
            return [r.get('head',r) for r in page.records]
        self.details['initial_list']=[(h['number'],h.get('status'),h.get('note')) for h in scope()]
        target=self.heads[self.wh]['number']
        if not any(h['number']==target for h in scope()):
            self.win.fulfillment.open_handoff(stage,[self.heads[self.wh]])
            self.wait(lambda:page.table.isEnabled() and not getattr(page,'reading',False),'原仓单')
        assert any(h['number']==target for h in scope()),(stage,self.details)
        self.shot(self.win,'工作台'+stage)
        return page

    def void(self):
        queue=self.queue(self.data['upload'])
        queue.select_all_btn.click()
        button(queue,'本批收货同步').click()
        select=self.view(ReceiptSelection)
        self.wait(lambda:not select.worker and select.records,'已关联采购')
        button(select,'勾选当前筛选').click()
        record,=select.selected()
        assert record['binding']['orderId']==self.data['old_po']
        self.shot(select,'原采购仅查一单')
        select.now_btn.click()
        def complete():
            return any(r['kind']=='receipt' and r['state'].startswith('COMPLETED') for r in self.manager.store.list())
        self.wait(lambda:complete() and not self.manager.worker,'核对原采购并等待本轮结束')
        with closing(sqlite3.connect(self.ax.ledger.as_uri()+'?mode=ro',uri=True)) as db:
            observed=json.loads(db.execute('SELECT payload FROM purchase_receipts WHERE id=?',(record['id'],)).fetchone()[0])
        self.details['observation']=observed
        held=self.data['scenario'] in ('partial','legacy')
        assert observed['state']==('VOIDED_REVIEW' if held else 'VOIDED'),observed
        queue.refresh()
        self.details['after_sync']=[queue.summary.text(),queue.table.item(0,4).text(),queue.table.item(0,7).text()]
        assert '作废' in queue.table.item(0,4).text() and '已关联采购0单' in queue.summary.text(), self.details['after_sync']
        assert ('收货待核' if held else '更新所选采购预览') in ''.join(self.details['after_sync'])
        assert queue.row_hint.isVisible() and queue.table.item(0,7).text() in queue.row_hint.text()
        assert ('暂不能重建' if held else '更新所选采购预览') in queue.row_hint.text()
        assert queue.rebuild_btn.isEnabled() and not queue.note.text().startswith('VOIDED')
        if self.data['scenario']!='legacy':
            assert queue.table.item(0,5).text()==str(self.data['quantity'][self.wh])
            assert queue.table.item(0,9).text()==self.data['old_preview']['intent']['totalAmount']
        self.details['visible_action']=queue.row_hint.text()
        self.shot(queue,'核对作废后')
        self.steps.append('按原采购号核对 '+self.data['old_po']+' · '+observed['state'])
        queue.reject()

    def cancel(self,reject=False):
        page=self.step('jst')
        page.auto_tasks_btn.click()
        dlg=self.view(Orders)
        self.task_selection(dlg,self.original['online'])
        assert dlg.redo_btn.isEnabled()
        self.shot(dlg,'聚水潭只选本仓')
        def handle(msg):
            assert isinstance(msg,QMessageBox)
            self.shot(msg,'本仓重做核对')
            self.details['jst_confirmation']=msg.text()
            assert self.data['old_po'] in msg.text(),msg.text()
            if reject:
                assert '入库' in msg.text()
                msg.accept()
            else:
                assert self.original['internal'] in msg.text()
                assert msg.defaultButton()==msg.button(QMessageBox.StandardButton.Cancel)
                assert msg.escapeButton()==msg.defaultButton()
                assert msg.defaultButton().text()=='暂不重做'
                assert msg.button(QMessageBox.StandardButton.Yes).text()=='登记本仓后继号'
                msg.button(QMessageBox.StandardButton.Yes).click()
        self.dialog(dlg.redo_btn.trigger,'取消重做未完成' if reject else '确认沿原仓单重做',handle)
        if reject:
            with closing(wr.read_connection(self.path)) as db:
                assert not (jst_cancellation.read(db,self.heads[self.wh]) or {}).get('successor')
            dlg.reject()
            self.steps.append('既有入库证据阻止登记后继')
            self.check_blocked_payment()
        else:
            self.wait(lambda:not page.reading and page.one_click_btn.isEnabled(),'原仓单待重做')
            assert self.redo_case()['successor']
            assert len(page.chosen)==1
            self.shot(self.win,'仅原仓重做')
            self.steps.append('核实旧单取消，只释放本仓并登记唯一后继')

    def check_blocked_payment(self):
        page=self.step('payment')
        self.choose(page,[self.wh])
        row,=page.action_heads()
        warning=jst_cancellation.purchase_warning(row['platform_tracking'])
        assert self.data['old_po'] in warning and '暂不能重建' in warning, row.get('note')
        assert row['note'].startswith(warning) and row.get('cancelled_payment_hold'),row['note']
        def inspect(dialog):
            text='\n'.join(w.text() for w in dialog.findChildren(QLabel) if w.isVisible())
            assert warning in text and '尚未登记后继单' in text,text
            assert '当前执行' not in text and self.original['internal'] in text,text
            self.details['payment_warning']=text
            self.shot(dialog,'取消后核款与收货风险')
            button(dialog,'关闭').click()
        self.dialog(page.layout_bridge.primary[1].click,'原单取消付款重核',inspect)
        self.steps.append('付款页和核款窗口均提示作废采购待核，未登记后继，不保存核款')

    def jst_order(self):
        self.jst.drop_import_response=self.phase=='allocate'
        if self.phase=='recover':
            # The durable immediate reader is already scheduled on reopening.
            # A second confirmation is neither necessary nor safe here.
            online=self.redo_case()['successor']
            self.win.show_section(3)
            self.wait(lambda:self.task(online)['stage']=='IMPORTED' and not self.jst.running,'按原号自动找回后继单')
            assert sum(c[0]=='order.lookup' for c in self.jst.calls)==1,self.jst.calls
            self.step('payment')
        else:
            self.one_click(self.step('jst'),recovery=False)
        new=self.task(self.redo_case()['successor'])
        self.details['jst_stage']=new['stage']
        assert new['stage']==('IMPORT_UNKNOWN' if self.phase=='allocate' else 'IMPORTED'),new['stage']
        assert sum(c[0]=='order.import' for c in self.jst.calls)==int(self.phase=='allocate')
        self.steps.append('只按原号查回' if self.phase=='recover' else '导入成功后注入断线')

    def review(self):
        page=self.step('payment')
        self.choose(page,[self.wh])
        row,=page.action_heads()
        assert row.get('cancelled_payment_hold') and row['next']=='payment',self.details
        assert page.layout_bridge.primary[1].text()=='原单取消付款重核' and page.layout_bridge.primary[1].isVisible()
        self.shot(self.win,'已付重核入口')
        self.review_payment(page)
        self.wait(lambda:page.table.isEnabled(),'重核完成')
        self.shot(self.win,'重核后')
        with closing(wr.read_connection(self.path)) as db:
            review=jst_cancellation.latest_review(db,self.original['online'])
            assert review and review['execution_online']==self.redo_case()['successor']
        self.steps.append('隔离凭据沿用原款，不重复付款')

    def original_batch(self):
        page=self.step('payment')
        self.choose(page,[self.wh])
        item,=page.action_heads()
        self.details['purchase_route']=[item.get('purchase_history'),item['note']]
        assert item.get('purchase_history',{}).get('batch')==self.data['upload'],self.details
        self.shot(self.win,'按仓单定位作废的原采购')
        action=page.layout_bridge.primary[0]
        assert action.isVisible() and action.isEnabled() and action.text()=='查看原上传批次'
        action.click()
        dlg=self.view(QueueDialog)
        assert dlg.id==self.data['upload']
        return dlg

    @contextmanager
    def scanning(self):
        from threading import Event
        release=Event()
        scan=self.manager.scan_queue
        def delayed(progress):
            release.wait(8)
            return scan(progress)
        self.wait(lambda:not self.manager.queue_reader and not self.manager.worker,'原本地队列空闲')
        with patch.object(self.manager,'scan_queue',delayed):
            self.manager.tick()
        assert self.manager.queue_reader
        try:yield
        finally:release.set()

    def cancel_wait(self):
        dlg=self.original_batch()
        uid=self.data['upload']
        ids={job['id'] for job in self.manager.store.list()}
        assert len(ids)>1
        result=self.details['cancel_wait']=[]
        for action in ('清空后重新勾选','切换批次再返回','关闭窗口'):
            dlg.select_all_btn.click()
            assert dlg.checked_rows()==[0] and dlg.rebuild_btn.isEnabled()
            with self.scanning():
                self.confirmation(dlg.rebuild_btn.click,'核对原采购并更新预览',self.data['old_po'])
                assert dlg.pending_rebuild and not dlg.rebuild_btn.isEnabled()
                self.shot(dlg,'等待中-'+action)
                if action=='关闭窗口':
                    dlg.reject()
                elif action=='清空后重新勾选':
                    dlg.clear_checks_btn.click()
                    dlg.select_all_btn.click()
                else:
                    dlg.jobs.setCurrentIndex(next(i for i in range(dlg.jobs.count()) if dlg.jobs.itemData(i)!=uid))
                    dlg.jobs.setCurrentIndex(dlg.jobs.findData(uid))
                assert dlg.pending_rebuild is None
            self.wait(lambda:not self.manager.queue_reader,'检查安全结束')
            QTest.qWait(180)
            assert ids=={job['id'] for job in self.manager.store.list()}
            assert not self.manager.store.get(uid)['items'][0].get('rebuild_to')
            assert not any(a in ('purchase.reserve','purchase.rebuild','purchase.submit') for a,_ in self.ax.calls)
            result.append(dict(action=action,batches=sorted(ids),successor=None))
            self.steps.append(action+'后未建预览，未上传')

    def queue_lock_probe(self, dlg):
        """Contend on the actual queue once. Only the production timer can resume it."""
        manager=self.manager
        store=manager.store
        recover=store.recover
        probe=self.details['queue_lock']={'period_ms':manager.timer.interval(),'attempts':[]}
        begin=monotonic()
        def elapsed():return round((monotonic()-begin)*1000)
        def contested(*,timeout):
            probe['attempts'].append(elapsed())
            if len(probe['attempts'])>1:
                return recover(timeout=timeout)
            with closing(sqlite3.connect(store.path,timeout=3)) as blocker:
                blocker.execute('BEGIN EXCLUSIVE')
                row,=blocker.execute("SELECT id FROM ax_workflows WHERE state='QUEUED'").fetchall()
                probe['queued']=row[0]
                try:
                    recover(timeout=timeout)
                except sqlite3.OperationalError as exc:
                    probe['code']=exc.sqlite_errorcode
                    raise
                finally:
                    blocker.rollback()
                    probe['release_ms']=elapsed()
        def watch():
            if manager.busy and 'busy_ms' not in probe:
                probe.update(busy_ms=elapsed(),message=manager.message)
        # Hold a real background scan across confirmation, then contend on the
        # next scheduler read. Neither pause issues a second confirmation.
        self.wait(lambda:not manager.queue_reader and not manager.worker,'原本地队列空闲')
        manager.changed.connect(watch)
        try:
            with patch.object(store,'recover',contested):
                with self.scanning():
                    self.confirmation(dlg.rebuild_btn.click,'核对原采购并更新预览',self.data['old_po'])
                    probe['waiting']=dlg.note.text()
                    assert dlg.pending_rebuild and not dlg.rebuild_btn.isEnabled() and dlg.id==self.data['upload']
                    self.shot(dlg,'等后台检查自动继续')
                self.wait(lambda:dlg.pending_rebuild is None,'后台读完自动更新已确认的预览')
                assert dlg.id!=self.data['upload'],(dlg.note.text(),getattr(dlg,'blocked_reason',''))
                self.wait(lambda:len(probe['attempts'])>=2 and not manager.busy,'释放锁后自动恢复原任务')
        finally:
            manager.changed.disconnect(watch)
        assert probe.get('code')==sqlite3.SQLITE_BUSY and 'busy_ms' in probe,probe
        assert probe['queued']==dlg.id and manager.timer.isActive(),probe
        assert not any(action=='purchase.submit' for action,_ in self.ax.calls)
        self.steps.append('队列独占锁解除后原预览自动继续，未点重试')

    def resume_preview(self):
        original=self.manager.store.get(self.data['upload'])
        preview=original['items'][0]['rebuild_to']
        assert self.manager.store.get(preview)['state'] in ('QUEUED','RUNNING','READY')
        self.details['original_preview']=preview
        dlg=self.queue(preview)
        self.wait(lambda:dlg.current and dlg.current['state']=='READY' and not self.manager.worker,'已排队预览自动恢复')
        assert dlg.id==preview and not any(action=='purchase.submit' for action,_ in self.ax.calls)
        self.steps.append('重启后同一预览自动就绪，确认前没有上传')
        dlg.select_all_btn.click()
        self.confirm_preview(dlg)
        dlg.reject()

    def rebuild(self,blocked=False):
        dlg=(self.queue(self.data['upload']) if self.phase=='prepay' or self.data['scenario']=='jst'
             else self.original_batch())
        dlg.select_all_btn.click()
        assert dlg.checked_rows()==[0]
        if self.phase=='rebuild' and self.data.get('queue_lock_probe'):
            self.queue_lock_probe(dlg)
        else:
            self.confirmation(dlg.rebuild_btn.click,'核对原采购并更新预览',self.data['old_po'])
            self.wait(lambda:dlg.pending_rebuild is None,'后台安全检查完成')
        if blocked:
            msg=dlg.note.text()
            assert dlg.id==self.data['upload'] and not self.manager.store.get(dlg.id)['items'][0].get('rebuild_to'),msg
            dlg.refresh()
            assert self.data['old_po'] in msg and dlg.note.text()==msg,msg
            if self.phase=='prepay':assert '付款' in msg,msg
            self.shot(dlg,'重建被拒')
            self.details['reason']=msg
            self.steps.append('保留原采购，无新任务')
        else:
            assert dlg.id!=self.data['upload'],dlg.note.text()
            self.confirm_preview(dlg)
        dlg.reject()

    def confirm_preview(self,dlg):
        self.wait(lambda:dlg.current and dlg.current['state']=='READY' and not self.manager.worker,'新采购预览')
        dlg.refresh()
        self.shot(dlg,'逐款确认新预览')
        self.details['preview']=dlg.id
        assert dlg.upload_btn.isEnabled() and len(dlg.checked_uploads())==1
        dlg.upload_btn.click()
        dlg.upload_btn.click()
        expected='PAUSED' if self.ax.phase=='ax-drop' else 'COMPLETED'
        self.wait(lambda:dlg.current and dlg.current['kind']=='upload' and dlg.current['state'].startswith(expected) and not self.manager.worker,'后继上传')
        dlg.refresh()
        self.shot(dlg,'确认后')
        self.details['new_upload']=dlg.id
        self.details['upload_result']=dlg.current['items'][0]['state']
        if self.ax.phase in ('ax-unknown','ax-late'):
            old,new=self.snapshots()
            assert not new.get('binding') and not new.get('receipt')
            assert self.details['upload_result'] in ('FAILED','REVIEW'),self.details['upload_result']
            if self.ax.phase=='ax-late':
                assert not new['uploadAttempted'] and len(old['additionalTaskIds'])==1
                assert old['binding']['orderId']==self.data['old_po']
            else:
                assert new['uploadAttempted'] and new['state']=='NEEDS_REVIEW'
            self.details['hold_text']=dlg.table.item(0,7).text()
        elif self.ax.phase=='ax-drop':
            new=self.snapshots()[-1]
            assert new['state']=='ACCEPTED' and '待核' in dlg.table.item(0,4).text()
            self.details['accepted_task']=new['receipt']['taskId']
        else:assert self.details['upload_result']=='BOUND'
        self.steps.append('确认新预览后重复点击上传')

    def recheck(self):
        before=self.snapshots()
        preview=self.manager.store.get(self.data['upload'])['items'][0]['rebuild_to']
        upload=self.manager.store.original_upload(preview,self.heads[self.wh]['number'])
        dlg=self.queue(upload)
        step=dlg.table.cellWidget(0,8)
        assert step and step.isEnabled() and '核对' in step.text()
        step.click()
        self.wait(lambda:any(a[0]=='purchase.status' for a in self.ax.calls) and not self.manager.worker,'原任务只读查询')
        dlg.refresh()
        self.details['hold_text']=dlg.table.item(0,7).text()
        self.shot(dlg,'保留待核并禁止重传')
        if self.data['scenario']=='late':
            assert '本轮未上传' in self.details['hold_text'],self.details
        else:
            assert '可能已建单' in self.details['hold_text'],self.details
        assert self.snapshots()==before
        assert not any(a[0] in ('purchase.submit','purchase.rebuild','purchase.reserve') for a in self.ax.calls)
        assert dlg.current['items'][0]['state'] in ('FAILED','REVIEW')
        self.steps.append('重启后逐项查原任务，未重传，待核不计成功')
        dlg.reject()

    def resume_upload(self):
        active=self.snapshots()[-1]
        assert active['state']=='ACCEPTED'
        preview=self.manager.store.get(self.data['upload'])['items'][0]['rebuild_to']
        upload=self.manager.store.original_upload(preview,self.heads[self.wh]['number'])
        dlg=self.queue(upload)
        assert dlg.table.item(0,4).text()=='上传结果待核'
        action=dlg.table.cellWidget(0,8)
        assert action.isEnabled() and action.text()=='继续核对原任务'
        self.shot(dlg,'断线重启沿原任务')
        action.click()
        self.wait(lambda:dlg.current and dlg.current['items'][0]['state']=='BOUND' and not self.manager.worker,'原受理号核对')
        self.shot(dlg,'成功查回原受理号')
        final=self.snapshots()[-1]
        assert final['id']==active['id'] and active['receipt']==final['receipt']
        assert all(a[0] not in ('purchase.submit','purchase.rebuild','purchase.reserve') for a in self.ax.calls)
        self.details['verified_task']=active['receipt']['taskId']
        self.steps.append('沿原受理号查回，未重传')
        dlg.reject()

    def verify(self):
        old,new=self.snapshots()
        assert old['state']=='SUPERSEDED' and old['id']==new['rebuildOf']
        assert old['binding']['orderId']==self.data['old_po']
        dlg=self.queue(self.data['upload'])
        preview=self.manager.store.get(self.data['upload'])['items'][0]['rebuild_to']
        dlg.table.cellWidget(0,8).click()
        dlg.reject()
        dlg=self.view(QueueDialog,preview)
        assert not dlg.upload_btn.isEnabled()
        self.shot(dlg,'后继预览不可再上传')
        upload=self.manager.store.original_upload(preview,self.heads[self.wh]['number'])
        dlg.table.cellWidget(0,8).click()
        dlg.reject()
        dlg=self.view(QueueDialog,upload)
        self.shot(dlg,'核对后继采购单号')
        dlg.reject()
        page=self.step('receipt')
        self.shot(self.win,'后继收货依据')
        head=next(h for h in page.records if h['warehouse']==self.wh)
        self.details['receipt_status']=head.get('platform_tracking')
        assert new['state']=='BOUND' and new['binding']['orderId']!=self.data['old_po']
        tracking=head['platform_tracking']
        assert tracking['linked_purchase'] and tracking['ax_numbers']==[new['binding']['orderId']]
        assert tracking['ax_history']==[self.data['old_po']] and '作废' not in tracking['receipt_status']
        # Verify the actual navigation, not just the purchase number painted in the list.
        from aoxiang_receipt_ui import ReceiptDialog
        page.table.setCurrentCell(page.records.index(head),1)
        sections=page.layout_bridge.sections
        if sections.panes['right'].isHidden():
            sections.buttons['right'].click()
        action=page.layout_bridge.next_btn
        self.wait(lambda:action.isEnabled() and action.isVisible(),'展开业务摘要')
        assert action.text()=='查看原采购与收货',action.text()
        action.click()
        receipt=self.view(ReceiptDialog)
        self.wait(lambda:not receipt.worker and (receipt.current or receipt.records),'收货窗口读取后继采购')
        self.shot(receipt,'打开后继采购明细')
        self.details['receipt_detail']=dict(focus=receipt.focus,selected=receipt.orders.currentData(),
            number=receipt.orders.currentText(),text=receipt.summary.text())
        assert receipt.current and receipt.focus==receipt.orders.currentData()==receipt.current['id']==new['id'],self.details['receipt_detail']
        assert receipt.current['scope']['orderId']==new['binding']['orderId']
        assert new['binding']['orderId'] in receipt.summary.text()
        receipt.close()
        self.wait(lambda:not any(v is receipt for v in self.win.production_tasks.views.values()),'关闭收货明细')
        self.steps.append('重开后旧记录仍在，打开收货明细已选中后继采购')

    def run(self):
        fault={'late':'ax-late','unknown':'ax-unknown','disconnect':'ax-drop'}.get(self.data['scenario'])
        phase=fault if self.phase=='resume-preview' and fault else self.phase
        self.ax=ControlledAx(self.root,self.data,self.component,phase)
        assert self.manager.timer.isActive()
        self.details['queue_timer_ms']=self.manager.timer.interval()
        if self.phase=='void': self.void()
        elif self.phase in ('cancel','reject'): self.cancel(self.phase=='reject')
        elif self.phase in ('allocate','recover'): self.jst_order()
        elif self.phase=='review': self.review()
        elif self.phase in ('guard','prepay','rebuild','ax-drop','ax-unknown','ax-late'): self.rebuild(self.phase in ('guard','prepay'))
        elif self.phase=='resume-preview': self.resume_preview()
        elif self.phase=='cancel-wait': self.cancel_wait()
        elif self.phase=='recheck': self.recheck()
        elif self.phase=='ax-resume': self.resume_upload()
        elif self.phase=='verify': self.verify()
        else: raise ValueError(self.phase)

    def rows(self):
        records=self.snapshots()
        self.ax.state['records']={r['id']:{**r,'basis':r['intent']['basis']} for r in records}
        self.ax.state['uploads']=[r['id'] for r in records if r.get('uploadAttempted')]
        self.details['ax_ledger']=[{k:r.get(k) for k in ('id','state','receipt','binding','rebuildOf','successorId')} for r in records]
        return self.warehouse_rows()


def start_smoke(app,win,args):
    root=Path(args[0]).resolve()
    phase=args[1]
    data=load(root/'synthetic.json')
    if (data.get('case')!='daily-dual-redo' or data.get('synthetic') is not True or data.get('live_platform') is not False
            or Path(os.environ.get('REPLENISHMENT_DATA_DIR','')).resolve()!=root/'settings'
            or Path(os.environ.get('LOCALAPPDATA','')).resolve()!=root/'test-appdata'
            or win.work_repository.path.resolve()!=root/'settings/workbench.sqlite3'
            or not (root/'laboratory/ready').is_file() or {h['store'] for h in data['heads'].values()}!={'T'}):
        raise ValueError('验收仅允许在专用隔离资料目录执行')
    win.jst_generator.stopped=True
    win.browser_status.paused=True
    win.browser_status.initial.stop()
    # Keep the actual two-second purchase queue timer, including its busy retry.
    for job in (win.jst_generator,win.browser_status,win.jst_fulfillment_runner,win.scheduled):
        job.timer.stop()
    from version_info import diagnostic
    x=Dual(app,win,root,data,phase)
    assert set(x.heads)=={'山东仓','河北仓'} and all(h['oid']==data['oid'] and h['store']=='T' for h in x.heads.values())
    factory=lambda *_:x.ax
    x.manager.client_factory=factory
    original=ComponentDialog.init_client
    def isolated(dialog,host,client_factory,**options):
        return original(dialog,host,factory,**options)
    def run():
        result=dict(passed=False,frozen_exe=bool(getattr(sys,'frozen',False)),build=diagnostic(),
                    scenario=data['scenario'],warehouse=x.wh,phase=phase,synthetic=True,live_platform=False,
                    steps=x.steps,shots=x.shots,jst_calls=x.jst.calls,details=x.details)
        try:
            with patch.object(catalog_session_ui,'manager',lambda _:SimpleNamespace(session=x.jst)), \
                    patch.object(ComponentDialog,'init_client',isolated):
                x.run()
                result['orders']=x.rows()
            result['passed']=True
        except BaseException:
            result['error']=traceback.format_exc()
        finally:
            result['ax_calls']=x.ax.calls
            atomic_json(root/(phase+'-report.json'),result)
        win.job_dirty=False
        win._discard_close=True
        if result['passed']:win.close()
        else:app.exit(1)
    QTimer.singleShot(0,run)
