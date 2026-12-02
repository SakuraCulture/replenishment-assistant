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
from PySide6.QtWidgets import QDialog, QLineEdit, QMessageBox

import aoxiang_directory
from aoxiang_purchase_ui import PurchaseDialog
from aoxiang_receipt_ui import ReceiptDialog
from history_ui import ArchiveDialog
from lifecycle_batch_ui import BatchImport
from lifecycle_home_ui import StageDialog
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
        self.dialog(page.table.cellWidget(row,1).click,ArchiveDialog,opened)

    def enter_stage(self,stage,action):
        overview=self.win.followup
        card=overview.cards['待收货' if stage=='receipt' else '待付款']
        def run(dialog):
            page=dialog.panel
            self.wait(lambda:getattr(page,'applied_request',None) is not None,stage)
            action(page)
        self.dialog(card.click,StageDialog,run)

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
            self.wait(lambda:dialog.current and dialog.current['state']=='SYNCED' and not dialog.worker,'实收入账')
            self.shot(dialog,'同一采购已同步')
        self.open_details(page,lambda d:self.dialog(d.ax_receipt.click,ReceiptDialog,operation))
        self.verify_receipt()
        actions=[a for a,_ in self.ax.calls]
        assert actions.count('receipt.synced')==1
        if self.phase=='auto':
            assert actions.count('receipt.start')==1

    def manual(self,page):
        self.choose(page,[self.wh])
        def import_receipt(dialog):
            dialog.add_paths([str(self.root/'实际收货.xlsx')])
            assert dialog.read_ready and not dialog.issues,dialog.issues
            dialog.preview_btn.click()
            assert dialog.pages.currentIndex()==1,dialog.note.text()
            plan,=dialog.plan['plans']
            assert plan['payload']['aoxiang_manual_receipt']['order_id']==self.data['po']
            assert not plan['payload']['pending']
            dialog.review.complete.setChecked(True)
            dialog.review.extra_ack.setChecked(True)
            self.shot(dialog,'核对原采购手工实收')
            dialog.review.save.click()
            assert dialog.receipt and dialog.receipt[0]['version']==1,dialog.receipt
        self.dialog(button(page,'导入门店实际收货单').click,BatchImport,import_receipt)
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

    def native(self,page):
        self.choose(page,[self.wh])
        def observe(message):
            assert 'V002' in message.text() and '一致' in message.text()
            self.shot(message,'聚水潭识别已有实付')
            message.accept()
        self.dialog(button(page,'核对聚水潭付款资料').click,'已核对原单付款',observe)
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
    class Native:
        def __init__(self,*_): pass
        def action(self,action,order):
            case.jst_calls.append(action)
            assert action=='payment_detail' and order['online']==data['online']
            return {**data['native'],'binding':order['proof']['binding'],'online':order['online'],'internal':order['internal']}
    lease=SimpleNamespace(acquire=lambda:SimpleNamespace(start=lambda:None,close=lambda **_:True))
    def run():
        error=None
        try:
            with patch.object(ComponentDialog,'init_client',lambda dialog,host,_:init(dialog,host,lambda *_:case.ax)), \
                 patch.object(catalog_session_ui,'manager',lambda _:SimpleNamespace(session=lease)), \
                 patch.object(jst_fulfillment,'Browser',Native):
                button(win,'订单跟踪').click()
                win.followup.start.setText(case.head['day'])
                win.followup.end.setText(case.head['day'])
                win.followup.query()
                if phase in ('binding','native'):
                    case.enter_stage('payment',getattr(case,phase))
                else:
                    case.enter_stage('receipt',case.manual if phase=='manual' else case.receipt)
            assert all(a not in ('purchase.start','purchase.upload','purchase.reserve') for a,_ in case.ax.calls)
        except BaseException:
            error=traceback.format_exc()
        aoxiang_directory.atomic_json(root/(phase+'-report.json'),{
            'passed':error is None,'error':error,'version':diagnostic(),'frozen_exe':bool(getattr(sys,'frozen',False)),
            'shots':case.shots,'steps':case.steps,'actual':case.actual,'ax_calls':case.ax.calls,
            'jst_calls':case.jst_calls,'live_platform':False})
        win.job_dirty=False
        win._discard_close=True
        if error:app.exit(1)
        else:win.close()
    QTimer.singleShot(0,run)
