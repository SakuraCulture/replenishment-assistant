"""Isolated Windows acceptance using the retained warehouse order and purchase."""
from contextlib import closing
import json
import os
from pathlib import Path
import subprocess
import sys
import traceback
from types import SimpleNamespace
from unittest.mock import patch

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QDialog, QLineEdit, QMessageBox, QComboBox, QToolButton

import aoxiang_directory
from aoxiang_purchase_ui import PurchaseDialog
from aoxiang_receipt_ui import ReceiptDialog
from history_ui import ArchiveDialog
from lifecycle_batch_ui import BatchImport
from order_redo_platform_fixture import Ax, load
from order_redo_smoke import Exercise, button
import order_lifecycle as lifecycle
import purchases
import work_repository as wr


class Platform(Ax):
    def check_host(self, token):
        script = """import fs from 'node:fs';
import {requireHostFacts} from './src/purchase-host-guard.mjs';
requireHostFacts(JSON.parse(fs.readFileSync(process.argv[1],'utf8')),process.argv[2]);
"""
        args = [str(self.component/'runtime/node.exe'),'--input-type=module','-e',script,
                self.data['intent_file'],token]
        subprocess.run(args,cwd=self.component,env={**os.environ,'REPLENISHMENT_BUSINESS_DB':str(self.db)},
                       check=True,timeout=25,creationflags=subprocess.CREATE_NO_WINDOW)

    def request(self, action, **values):
        if not action.startswith('binding.'):
            if action == 'receipt.start':
                self.state['receipts'][values['purchase_id']]['state'] = 'READY'
            return super().request(action,**values)
        key = values['purchase_id']
        record = self.state['records'][key]
        self.calls.append([action,key])
        if action == 'binding.start':
            request = values['binding_request']
            self.check_host(request['host_facts'])
            assert request['order_id'] == self.data['po']
            file = self.root/'binding-proof.json'
            aoxiang_directory.atomic_json(file,{'request':request,'evidence':{'rows':record['intent']['rows']}})
            record['bindingProposal'] = {'id':'isolated-binding','state':'READY','request':request,
                'manifest':{'file':str(file),'sha256':aoxiang_directory.file_hash(file)},
                'summary':{'status':'待提交','rows':1,'quantity':'7','amount':'12.25','differences':0}}
            record['sequence'] += 1
        proposal = record['bindingProposal']
        if action in ('binding.start','binding.status'):
            return {'purchase_id':key,'sequence':record['sequence'],'proposal':proposal,'active':False}
        assert action == 'binding.confirm'
        assert values['host_facts'] == proposal['request']['host_facts']
        self.check_host(values['host_facts'])
        assert (values['sequence'],values['manifest_sha256']) == (record['sequence'],proposal['manifest']['sha256'])
        record.update(state='BOUND',binding={'orderId':self.data['po'],'status':'待提交'},sequence=record['sequence']+1)
        proposal['state'] = 'CONFIRMED'
        self.persist(record)
        return record


class Cases(Exercise):
    def __init__(self,app,win,root,data,phase):
        self.app,self.win,self.root,self.data,self.phase=app,win,root,data,phase
        self.path=win.work_repository.path
        self.wh=data['warehouse']
        self.heads={h['warehouse']:h for h in purchases.targets(self.path)}
        self.head=self.heads[self.wh]
        self.steps,self.shots,self.jst_calls=[],[],[]
        self.actual={}
        component=Path(getattr(sys,'_MEIPASS',Path(__file__).resolve().parents[1]))/'components/aoxiang'
        if not getattr(sys,'frozen',False) and os.environ.get('REPLENISHMENT_TEST_AX_COMPONENT'):
            component=Path(os.environ['REPLENISHMENT_TEST_AX_COMPONENT'])
        self.ax=Platform(root,data,component,phase)

    def open_details(self,page,action):
        row=next(i for i,h in enumerate(page.records) if h['warehouse']==self.wh)
        def opened(dialog):
            self.wait(lambda:1 in dialog.children_views,'仓单生命周期详情')
            action(dialog.children_views[1])
        page.table.setCurrentCell(row,1)
        assert page.layout_bridge.head['number']==self.head['number']
        self.dialog(page.layout_bridge.full.click,ArchiveDialog,opened)

    def enter_stage(self,stage,action):
        desk=self.win.fulfillment
        desk.nav[stage].click()
        self.wait(lambda:desk.stage==stage,stage)
        page=desk.current
        def ready():
            return page.table.isEnabled() and page.reader.active is None and page.reader.pending is None and hasattr(page,'count')
        self.wait(ready,stage)
        page.start.setText(self.head['day'])
        page.end.setText(self.head['day'])
        page.search.setText(self.head['number'])
        page.query()
        self.wait(ready,stage+'查询')
        if self.phase=='native' and page.layout_bridge.group_key()=='pending':
            # The PO is already bound, so this paid order must not be a payment todo.
            assert not page.records and page.layout_bridge.see_stage.isVisible(), page.note.text()
            self.shot(desk,'待办为空可查看已处理订单')
            page.layout_bridge.see_stage.click()
            self.wait(lambda:ready() and page.layout_bridge.group_key()=='all','查看已处理的原仓单')
            assert page.search.text()==self.head['number'] and page.start.text()==page.end.text()==self.head['day']
        if [h['number'] for h in page.records]!=[self.head['number']]:
            self.shot(desk,'查询条件与结果')
            raise AssertionError((stage,page.count,page.status.currentText(),page.current_filter(),
                                  page.start.text(),page.end.text(),page.search.text(),page.note.text(),self.head['number']))
        page.table.setCurrentCell(0,1)
        sections=page.layout_bridge.sections
        if sections.panes['right'].isHidden():
            sections.buttons['right'].click()
        self.shot(desk,'本轮'+stage+'仓单')
        action(page)

    def open_view(self,control,kind):
        assert control.isEnabled(),control.text()
        control.click()
        def visible():
            return [d for d in self.win.production_tasks.views.values() if isinstance(d,kind) and d.isVisible()]
        self.wait(visible,kind.__name__)
        view,=visible()
        return view

    def receipt(self,page):
        assert any(h['warehouse']==self.wh and h['next']=='receipt' for h in page.records)
        self.shot(page,'收货待办')
        def operation(dialog):
            self.wait(lambda:dialog.current and not dialog.worker,'原采购收货状态')
            assert dialog.current['scope']['orderId']==self.data['po']
            if self.phase=='amount':
                def approval(form):
                    reviewer,basis=form.findChildren(QLineEdit)
                    reviewer.setText('隔离核对人')
                    basis.setText('同一采购单，核对已留存的付款差额凭据')
                    self.shot(form,'原采购金额差额')
                    button(form,'确认并保存实收').click()
                self.dialog(dialog.save_btn.click,'核对原采购实收',approval)
            else:
                assert dialog.sync_btn.isEnabled()
                dialog.sync_btn.click()
                assert not dialog.sync_btn.isEnabled()
                dialog.sync_btn.click()   # an immediate duplicate cannot create a second registration
            self.wait(lambda:dialog.current and dialog.current['state']=='SYNCED' and not dialog.worker,'实收入账')
            assert not dialog.sync_btn.isEnabled() and dialog.current['id']==self.data['purchase_id']
            self.shot(dialog,'同一采购已同步')
        control=page.layout_bridge.next_btn
        assert control.text()=='查看原采购与收货' and control.isVisible(),control.text()
        view=self.open_view(control,ReceiptDialog)
        try:
            operation(view)
        finally:
            view.close()
        self.verify_receipt()
        actions=[a for a,_ in self.ax.calls]
        assert actions.count('receipt.synced')==1
        if self.phase=='auto':
            assert actions.count('receipt.start')==1

    def manual(self,page):
        self.choose(page,[self.wh])
        def import_receipt(dialog):
            dialog.add_paths([str(self.root/'实际收货.xlsx')])
            self.wait(lambda:not dialog.busy,'读取收货明细')
            assert dialog.read_ready and not dialog.issues,dialog.issues
            dialog.preview_btn.click()
            self.wait(lambda:not dialog.busy,'核对实收预览')
            assert dialog.pages.currentIndex()==1,dialog.note.text()
            plan,=dialog.plan['plans']
            assert plan['payload']['aoxiang_manual_receipt']['order_id']==self.data['po']
            assert not plan['payload']['pending']
            dialog.review.complete.setChecked(True)
            dialog.review.extra_ack.setChecked(True)
            self.shot(dialog,'核对原采购手工实收')
            dialog.review.save.click()
            self.wait(lambda:not dialog.busy,'保存实收')
            assert dialog.receipt and dialog.receipt[0]['version']==1,dialog.receipt
        import_receipt(self.open_view(page.primary_actions[0],BatchImport))
        self.verify_receipt()

    def verify_receipt(self):
        with closing(wr.read_connection(self.path)) as db:
            doc=lifecycle.current(db,self.head,'receipt')
            assert doc['version']==1 and not doc['payload']['pending']
            payment=lifecycle.current(db,self.head,'payment')
            assert payment['version']==self.data['payment_version']
            assert doc['payload']['basis']['dependencies']=={'payment':lifecycle.rules.basis_token(payment)}
            rows=doc['payload']['rows']
            assert [(r['sku'],r['base_quantity'],r['document_number']) for r in rows]==[('0001','7',self.data['po'])]
            assert not lifecycle.current(db,self.head,'return') and not lifecycle.current(db,self.head,'operations')
            assert db.execute("SELECT count(*) FROM lifecycle_versions WHERE stage='receipt'").fetchone()==(1,)
        view=lifecycle.snapshot(self.path,self.head)
        assert view['status']=='已收齐' and view['health']['receipt']
        self.actual={'purchase_id':self.data['purchase_id'],'po':self.data['po'],'sku':rows[0]['sku'],
                     'quantity':rows[0]['base_quantity'],'receipt_amount':rows[0]['amount'],
                     'payment_version':payment['version'],'receipt_version':doc['version'],'status':view['status']}
        if self.phase=='amount':
            audit=doc['payload']['aoxiang_payment_review']
            assert (audit['old_amount'],audit['new_amount'],audit['difference'])==('12.25','13.25','1.00')
            self.actual['payment_review']=audit
        self.steps.append('沿已关联原采购完成正式实收')

    def binding(self,page):
        self.choose(page,[self.wh])
        def operation(dialog):
            self.wait(lambda:dialog.current and not dialog.worker and dialog.package,'原采购任务')
            def fields(form):
                for edit,value in zip(form.findChildren(QLineEdit),(self.data['po'],'','隔离核对人','沿原采购核对')):
                    edit.setText(value)
                button(form,'开始核对').click()
            self.dialog(dialog.binding_start_btn.click,'核对已有翱象采购单',fields)
            self.wait(lambda:dialog.binding_confirm_btn.isEnabled() and not dialog.worker,'原采购关联核对')
            self.shot(dialog,'补回传前的核对')
            head=lifecycle.full_head(self.path,self.head)
            with closing(purchases.connect(self.path)) as db:
                payment=lifecycle.current(db,head,'payment')
                row={'sku':'0001','name':'隔离商品','base_quantity':'7','quantity':'7','amount':None,
                     'document_number':'OFFLINE-RETURN','currency':''}
                plan=lifecycle.make_plan(db,head,'return',[row],[])
            lifecycle.commit(self.path,{'plans':[plan],'files':[]})
            with patch.object(QMessageBox,'question',return_value=QMessageBox.StandardButton.Yes):
                dialog.binding_confirm_btn.click()
            self.wait(lambda:dialog.current and dialog.current['state']=='BOUND' and not dialog.worker,'关联原采购单')
            self.shot(dialog,'补回传后确认同一采购')
            with closing(wr.read_connection(self.path)) as db:
                assert lifecycle.current(db,head,'return')['version']==1
                assert lifecycle.current(db,head,'payment')==payment
            self.actual={'purchase_id':dialog.current['id'],'po':dialog.current['binding']['orderId'],
                         'payment_version':payment['version'],'return_version':1}
            assert self.actual['purchase_id']==self.data['purchase_id'] and self.actual['po']==self.data['po']
        self.open_details(page,lambda d:self.dialog(d.ax_purchase.click,PurchaseDialog,operation))
        self.steps.append('只补回传，原采购关联确认沿用原核对凭据')
        def check_receipt(receipt_page):
            head,=[h for h in receipt_page.records if h['warehouse']==self.wh]
            assert head['next']=='receipt' and head['status']=='待收货'
            assert self.data['po'] in head['platform_tracking']['ax_numbers'] and not head['present']['receipt']
            self.shot(receipt_page,'原采购关联即进入待收货')
        self.enter_stage('receipt',check_receipt)
        self.steps.append('确认关联后可直接进入原采购的待收货列表')

    def corrected_cancelled(self,page):
        # The fixture changes an already reviewed, cancelled JST payment from
        # v2 to v3. The v2 decision must not release a different version.
        self.choose(page,[self.wh])
        row,=page.records
        assert row.get('cancelled_payment_hold') and row['platform_tracking']['linked_purchase']
        control=page.layout_bridge.primary[1]
        assert control.text()=='原单取消付款重核' and control.isEnabled() and control.isVisible()
        def review(dialog):
            choice,=dialog.findChildren(QComboBox)
            reviewer,basis=dialog.findChildren(QLineEdit)
            choice.setCurrentIndex(choice.findData('correct'))
            reviewer.setText('隔离验收核对人')
            basis.setText('核对本轮更正付款 13.25 与原采购 12.25，保留原采购')
            self.shot(dialog,'更正后须按新付款版本重核')
            button(dialog,'保存本轮人工核对').click()
        self.dialog(control.click,'原单取消付款重核',review)
        from jst_cancellation import review_context
        with closing(wr.read_connection(self.path)) as db:
            decision=review_context(db,self.head)['review']
            assert (decision['payment_version'],decision['payment_digest'],decision['decision'])==(
                3,self.data['payment_digest'],'correct')
            assert not lifecycle.current(db,self.head,'receipt')
        self.steps.append('新付款版本重新核实，旧授权未复用，原采购保留')

    def native(self,page):
        self.choose(page,[self.wh])
        control,=(b for b in page.findChildren(QToolButton) if b.text()=='环节工具' and b.isVisible())
        menu=control.menu()
        menu.popup(control.mapToGlobal(control.rect().bottomLeft()))
        try:
            self.wait(menu.isVisible,'打开付款环节工具')
            item,=(a for a in menu.actions() if a.text()=='核对聚水潭付款资料')
            assert item.isEnabled() and item.isVisible()
            self.shot(menu,'付款环节工具')
            item.trigger()
        finally:
            menu.close()
        def completed():
            return [row for row in self.win.production_tasks.items if '核对聚水潭原单付款资料' in row.title
                    and row.state in ('COMPLETE','PARTIAL','REVIEW','FAILED')]
        self.wait(completed,'沿用原单付款')
        task,=completed()
        assert task.state=='COMPLETE' and '1 单沿用已确认事实' in task.message,(task.state,task.message)
        self.shot(page,'聚水潭识别已有实付')
        with closing(wr.read_connection(self.path)) as db:
            from jst_fulfillment_store import current
            state=current(db,self.data['online'])
            assert state['state']=='MATCHES_PAYMENT'
            payment=lifecycle.current(db,self.head,'payment')
            assert (payment['version'],payment['digest'])==(2,self.data['payment_digest'])
            assert db.execute("SELECT max(version) FROM lifecycle_versions WHERE oid=? AND warehouse=? AND stage='payment'",
                              (self.head['oid'],self.wh)).fetchone()==(2,)
        assert self.jst_calls == ['payment_detail']
        self.actual={'payment_version':payment['version'],'state':state['state'],'message':state['message']}
        self.steps.append('原单明细一致，直接识别并沿用实付 V002')


def start_smoke(app,win,args):
    root=Path(args[0]).resolve()
    phase=args[1]
    data=load(root/'synthetic.json')
    if (not data['synthetic'] or data['live_platform'] is not False or data['mode']!=phase
            or win.work_repository.path.resolve()!=root/'settings/workbench.sqlite3'
            or Path(os.environ['LOCALAPPDATA']).resolve()!=root/'localappdata'):
        raise ValueError('验收仅允许在专用隔离资料目录执行')
    win.jst_generator.stopped=True
    win.browser_status.paused=True
    win.browser_status.initial.stop()
    win.auto_check.stop()
    for job in (win.jst_generator,win.aoxiang_workflows,win.browser_status,win.jst_fulfillment_runner,win.scheduled):
        job.timer.stop()
    from aoxiang_ui_common import ComponentDialog
    import catalog_session_ui
    import jst_fulfillment
    from version_info import diagnostic
    case=Cases(app,win,root,data,phase)
    init=ComponentDialog.init_client
    manager=win.aoxiang_workflows
    manager.client_factory=lambda *_:case.ax
    class Native:
        def __init__(self,*_): pass
        def action(self,action,order):
            case.jst_calls.append(action)
            assert action=='payment_detail' and order['online']==data['online']
            return {**data['native'],'binding':order['proof']['binding'],'online':order['online'],'internal':order['internal']}
    lease=SimpleNamespace(acquire=lambda:SimpleNamespace(start=lambda:None,close=lambda **_:True))
    errors=[]
    def report_modal():
        modal=app.activeModalWidget()
        if isinstance(modal,QMessageBox):
            errors.append((modal.windowTitle(),modal.text()))
            modal.reject()
    guard=QTimer(win)
    guard.timeout.connect(report_modal)
    def run():
        guard.start(90)
        error=None
        try:
            with patch.object(ComponentDialog,'init_client',lambda dialog,host,_,**kw:init(dialog,host,manager.client_factory,**kw)), \
                 patch.object(catalog_session_ui,'manager',lambda _:SimpleNamespace(session=lease)), \
                 patch.object(jst_fulfillment,'Browser',Native):
                win.show_section(3)
                if phase in ('binding','native'):
                    case.enter_stage('payment',getattr(case,phase))
                else:
                    if phase=='amount':
                        case.enter_stage('payment',case.corrected_cancelled)
                    case.enter_stage('receipt',case.manual if phase=='manual' else case.receipt)
            assert not errors,errors
            assert all(a not in ('purchase.start','purchase.upload','purchase.reserve') for a,_ in case.ax.calls)
        except BaseException:
            error=traceback.format_exc()+str(errors)+str([(t.title,t.state,t.message[:156]) for t in win.production_tasks.items][:3])
        aoxiang_directory.atomic_json(root/(phase+'-report.json'),{
            'passed':error is None,'error':error,'version':diagnostic(),'frozen_exe':bool(getattr(sys,'frozen',False)),
            'shots':case.shots,'steps':case.steps,'actual':case.actual,'ax_calls':case.ax.calls,
            'jst_calls':case.jst_calls,'live_platform':False})
        win.job_dirty=False
        win._discard_close=True
        if error:app.exit(1)
        else:win.close()
    QTimer.singleShot(0,run)
