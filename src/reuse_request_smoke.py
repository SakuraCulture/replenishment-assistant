"""Validated daily-continuity fixture only. Supply AX responses, never start a client."""
from datetime import datetime
from pathlib import Path
import json
import re
import shutil
import time
from unittest.mock import patch

from PySide6.QtCore import Qt
from PySide6.QtTest import QTest

from daily_continuity_smoke import visible,require
from reuse_ui_smoke import press,modal
from aoxiang_directory import file_hash


class LocalExport:
    running=True

    def __init__(self,a):
        self.root=a.path.parent
        self.source=a.root/'test-response.xlsx'
        spec=a.spec['export_check']
        self.expected=spec['code']
        require(self.expected in {r['store'] for r in a.sample['orders'].values()},'仅合成原门店')
        require(file_hash(self.source)==spec['sha'] and self.source.resolve()==self.source,'合成回执校验')
        self.config=json.loads((self.root/'aoxiang/component-state/config/portable.config.json').read_text('utf8'))
        require(self.config['tenantBinding']['merchantCode']=='QA-ODC' and all(
            re.fullmatch('QA87[0-9]{3}',x['buyerWarehouseCode']) for x in self.config['targets']),'隔离绑定')
        self.info=spec
        self.calls=a.result['offline_exports']=[]
        self.sent=[]

    def start(self):self.running=True
    def close(self,*args,**kwargs):self.running=False;return True

    def request(self,action,**kw):
        from aoxiang_jobs import Jobs,fingerprint
        start=time.perf_counter_ns()
        info=dict(action=action,ns=start)
        self.calls.append(info)
        if action=='status':
            info['id']=kw['command_id']
            return Jobs(self.root/'aoxiang/jobs.sqlite3').get(info['id'])['record']
        if action=='configuration':
            return dict(configured=True,enabled=True,login_policy='current_edge',display_name='隔离',
                        account_binding={'merchant_code':'QA-ODC','account_id':'QA-AX-A'},
                        targets=self.config['targets'],store_mapping_version=1)
        if action=='setup.check_login':return dict(state='VERIFIED')
        if action=='events':return {'events':[]}
        if action=='collection.consumer':return {}
        if action!='reserve':raise AssertionError(action)
        cmd=kw['command']
        cid=cmd['command_id']
        codes=cmd['scope']['warehouse_codes']
        self.sent.append(cid)
        info.update(id=cid,stores=codes,policy=cmd['policy'])
        require(len(self.sent)==1 and codes==[self.expected] and cmd['operation']=='replenishment.export'
                and re.fullmatch('rep-[a-f0-9]{32}',cid),'重复派发或范围超出')
        stamp=datetime.now().astimezone().isoformat(timespec='milliseconds')
        target=self.root/'aoxiang/component-state/command-files'/cid/('0-'+self.info['sha']+'.xlsx')
        require(target.resolve()==target and target.is_relative_to(self.root),'隔离原件范围')
        target.parent.mkdir()
        shutil.copyfile(self.source,target)
        res=dict(account_binding=cmd['account_binding'],acquisition_date=stamp[:10],bytes=target.stat().st_size,
                 collected_at=stamp,columns=self.info['columns'],file=str(target),reused=False,rows=self.info['rows'],
                 run_id=cid+'-run',semantic_version='1',sha256=file_hash(target),task_id=cid+'-task',warehouse_code=codes[0])
        item=dict(index=0,state='SUCCEEDED',warehouse_code=codes[0],task_id=res['task_id'],run_id=res['run_id'],result=res,error=None)
        info.update(accepted=res['task_id'],downloaded=res['sha256'],completed_ns=time.perf_counter_ns())
        return dict(record=dict(id=cid,request=cmd,fingerprint=fingerprint(cmd),state='SUCCEEDED',sequence=1,items=[item]))


def automatic(a,stack,mode):
    """Start from the ordinary action. The adapter never opens a live browser."""
    from aoxiang_fetch_ui import FetchDialog
    from operating_data.scope import frozen_reports
    client=LocalExport(a)
    original=FetchDialog.__init__
    def offline(view,*args,**kw):
        kw['client_factory']=lambda *_:client
        original(view,*args,**kw)
    stack.enter_context(patch.object(FetchDialog,'__init__',offline))
    ui=a.win
    def opened():
        return next((v for v in a.app.topLevelWidgets()
                     if isinstance(v,FetchDialog) and v.isVisible()),None)
    a.mark('新开本批默认自动',ui.automatic_lanes.isChecked() and ui.concurrency.value()==4
           and not ui.concurrency.isEnabled())
    a.press(ui.aoxiang_fetch_btn)
    view=a.wait(opened,'正常取数入口')
    a.wait(lambda:view.configuration and not view.worker,'已核验范围')
    a.press(view.all_btn)
    codes=view.selected_codes()
    a.mark('沿正常取数入口未进设置',view.policy.currentData()=='reuse' and not client.sent
           and len(codes)==a.sample['stores'],codes=codes)
    a.shot(view,'今日可复用则复用')
    a.result['source_start_ns']=time.perf_counter_ns()
    a.press(view.start_btn,decision=True)
    if mode=='auto-new':
        a.wait(lambda:not view.worker and client.sent and view.current and
               view.current['id']==client.sent[0] and view.adopt_btn.isEnabled(),'采集成功',60)
        a.shot(view,'本批已取回')
        a.press(view.adopt_btn,decision=True)
    a.wait(lambda:not view.worker and not ui.worker and not ui.production.updates.busy and
           '份原采集文件已检查' in view.status.text(),'不进设置沿原任务采用',120)
    a.result['adopted_ns']=time.perf_counter_ns()
    after=frozen_reports(ui.loaded)
    a.mark('按门店核对资料版本',sorted(after)==sorted(codes) and not ui.results,
           versions=after,note=view.status.text(),selection=view.current['id'])
    a.mark('没有额外请求',len(client.sent)==int(mode=='auto-new') and
           not any(c['action']=='setup.check_login' for c in client.calls if mode!='auto-new'),
           sent=client.sent,calls=client.calls)
    a.shot(view,'已采用版本')
    a.press(view.close_btn)
    a.wait(lambda:not opened(),'取数窗口已关闭')
    a.shot(ui,'已就绪')


def exercise(a,stack,show,fill=False):
    from aoxiang_fetch_ui import FetchDialog
    from operating_data.scope import frozen_reports
    ui=a.win
    client=LocalExport(a)
    original=FetchDialog.__init__
    def offline(view,*args,**opts):
        opts['client_factory']=lambda *unused:client
        original(view,*args,**opts)
    stack.enter_context(patch.object(FetchDialog,'__init__',offline))
    def opening():
        return next((d for d in a.app.topLevelWidgets() if isinstance(d,FetchDialog) and d.isVisible()),None)
    def decision(view):
        press(a,view,'勾选筛选内')
        if not fill:QTest.keyClicks(view.query,client.expected)
        chosen=view.missing if fill else view.update_stores
        require(chosen.isEnabled() and '（1 家）' in chosen.text(),chosen.text())
        a.shot(view,'只办一家')
        a.mark('待核与筛选外不办理',rows=view.rows,action=chosen.text(),note=view.scope_note.text())
        a.press(chosen)
    before={}
    if not fill:
        show(True)
        a.wait(lambda:ui.loaded and not ui.worker and visible(ui,'经营资料复用'),'原批资料可用')
        before=frozen_reports(ui.loaded)
        require(len(before)==a.sample['stores'],'原批范围')
    modal(a,lambda:press(a,ui,'经营资料复用'),decision,lambda d:d.objectName()=='reusableSources')
    view=a.wait(opening,'翱象取数范围',12)
    a.wait(lambda:not view.worker,'取数窗口就绪',12)
    a.mark('取数前二次核实单店',view.selected_codes()==[client.expected] and not view.policy.isEnabled()
           and not view.stores.isEnabled() and not client.sent,policy=view.policy.currentData())
    a.shot(view,'取数确认')
    a.press(view.start_btn,decision=True)
    QTest.mouseClick(view.start_btn,Qt.MouseButton.LeftButton)
    a.wait(lambda:not view.worker and bool(view.reuse_job),'原任务已登记',25)
    a.mark('防止重复登记',not view.start_btn.isEnabled() and client.sent==[view.reuse_job],
           id=view.reuse_job,status=view.status.text())
    a.shot(view,'本次平台回执')
    a.press(view.adopt_btn,decision=True)
    a.wait(lambda:not view.worker and not ui.worker and not ui.production.updates.busy and
           '份原采集文件已检查' in view.status.text(),'采用后可返回',150)
    a.shot(view,'已检查待决定')
    a.press(view.close_btn)
    a.wait(lambda:not opening(),'取数窗口已关闭')
    after=frozen_reports(ui.loaded)
    diff=sorted(k for k in before.keys()|after.keys() if after.get(k)!=before.get(k))
    expected=[] if before and client.info['same'] else [client.expected]
    a.mark('原版本变化范围',diff==expected and not ui.results,before=before,after=after,
           changed=diff,expected=expected,results=list(ui.results))
    show(False)
