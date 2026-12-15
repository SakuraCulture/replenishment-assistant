"""Isolated desktop inventory exercise. Only native platform I/O is synthetic."""
from contextlib import closing
from types import SimpleNamespace
from pathlib import Path
from unittest.mock import patch
import json
import sqlite3
import subprocess
import sys
import threading
import time

import openpyxl

from aoxiang_directory import atomic_json
from catalog_sync_client import Client
from catalog_sync_session import SessionOwner
from jst_one_click_fixture import SKUS
import warehouse_catalog as wc


class StockClient(Client):
    def start(self):
        jst,ax = self.roots
        if getattr(sys,'frozen',False):
            from catalog_sync_bundle import verify_component
            verify_component(jst,ax)
        validator = [sys.executable]
        if not getattr(sys,'frozen',False):
            validator.append(str(Path(__file__).parent/'app.py'))
        self.started = True
        self.process = subprocess.Popen([ax/'runtime/node.exe',jst/'src/stock-smoke.mjs',*validator,'--catalog-validate'],
                 cwd=self.folder.parent,stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.PIPE,
                 creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
        self.reader = threading.Thread(target=self._read,daemon=True)
        self.diagnostics = threading.Thread(target=self._stderr,daemon=True)
        self.reader.start()
        self.diagnostics.start()
        if not self.ready.wait(15) or self.error:
            raise RuntimeError(str(self.error)+self.stderr.decode('utf8','replace')[-900:])
        return self.request('capabilities')


def inject_receipt_fault(w,stack):
    """Isolated smoke only. Hold a real lock after host publication, or lose the reply."""
    from catalog_sync_client import ComponentError
    request=StockClient.request
    steps=w.result['adoption_ack']=[]
    pending={}
    def submit(client,action,**kwargs):
        if action=='sync.status' and pending and pending.get('batch')==kwargs.get('batch_id'):
            reply=request(client,action,**kwargs)
            it=next(i for b in reply['batches'] for i in b['items'] if i['id']==pending['item'])
            steps.append(dict(at=time.time(),action='read',saved=it.get('adoption'),stage=it['stage']))
            pending.clear()
            return reply
        if action!='sync.acknowledge_adoption' or kwargs['receipt']['warehouse']!='山东仓':
            return request(client,action,**kwargs)
        receipt=kwargs['receipt']
        first=not steps
        row=dict(action='ack',at=time.time(),id=receipt['apply_id'],sha=receipt['source_sha256'],
                 batch=kwargs['batch_id'],item=kwargs['item_id'])
        steps.append(row)
        with closing(sqlite3.connect(w.path.as_uri()+'?mode=ro',uri=True)) as db:
            row['before']=db.execute('SELECT state FROM catalog_sync_applies WHERE id=?',
                                     (receipt['apply_id'],)).fetchone()[0]
        if first and w.scenario=='stock-ack-busy':
            ready=threading.Event()
            def hold():
                with closing(sqlite3.connect(client.folder/'binding-change.lock.sqlite',timeout=3)) as db:
                    db.execute('BEGIN IMMEDIATE')
                    ready.set()
                    time.sleep(.44)
                    db.rollback()
            thread=threading.Thread(target=hold)
            thread.start()
            stack.callback(thread.join)
            assert ready.wait(4)
        try:
            answer=request(client,action,**kwargs)
            if w.scenario=='stock-ack-lost' and not any(s.get('result')=='RESPONSE_UNKNOWN' for s in steps):
                raise ComponentError('RESPONSE_UNKNOWN','隔离故障：原回执已登记，但回复中断')
            row['result']='saved'
            return answer
        except ComponentError as exc:
            row['result']=exc.code
            pending.update(batch=row['batch'],item=row['item'])
            raise
    stack.enter_context(patch.object(StockClient,'request',submit))


def verify_receipt_fault(w,job):
    trace=w.result['adoption_ack']
    calls=[x for x in trace if x['action']=='ack']
    reads=[x for x in trace if x['action']=='read']
    w.mark('本地已生效，沿同一采用号与原文件核对回执',
           all((x['before'],x['id'],x['sha'],x['batch'],x['item'])==
               ('APPLIED',job['ack']['apply_id'],job['sha'],job['batch'],job['item']) for x in calls)
           and len(reads)>0,trace=trace)
    if w.scenario=='stock-ack-busy':
        w.mark('回执锁等待后先查后补，实际采用一次',
               len(calls)>1 and all(x['result']=='ADOPTION_BUSY' for x in calls[:-1])
               and calls[-1]['result']=='saved' and len(reads)==len(calls)-1
               and all(not r['saved'] for r in reads) and len(trace)==2*len(reads)+1
               and all(t['action']==('ack' if i%2==0 else 'read') for i,t in enumerate(trace)))
    else:
        w.mark('回执回复丢失，读回已登记，无第二次登记',
               len(calls)==len(reads)>0 and calls[-1]['result']=='RESPONSE_UNKNOWN'
               and all(x['result']=='ADOPTION_BUSY' for x in calls[:-1])
               and all(not r['saved'] for r in reads[:-1])
               and reads[-1]['saved']==job['ack'])


def prepare(w,stack):
    """Called only after daily_continuity_fixture.validate checked the QA marker, paths and shops."""
    accounts = []
    rows = {}
    for a in w.jst.accounts:
        wh = a['warehouse']
        accounts.append({**a,'id':'sd' if wh=='山东仓' else 'hb'})
        book = openpyxl.Workbook()
        book.active.append(wc.REQUIRED+['商品标签','商品名称'])
        sku, price = getattr(w.jst,'trial_product',{}).get(wh,(SKUS[wh],2))
        products = getattr(w.jst,'catalog_items',{}).get(wh) or {sku:price}
        for sku,price in products.items():
            book.active.append([sku,'测试',float(price),1,'启用',w.jst.stock[wh],'','合成商品'])
        book.save(w.root/(wh+'.xlsx'))
        book.close()
        rows[wh] = len(products)
    atomic_json(w.root/'qa-stock.json',dict(accounts=accounts,rows=rows))
    resources = SimpleNamespace(warehouse_slots=lambda:2)
    session = SessionOwner(w.root/'qa-stock-node',factory=StockClient,resources=resources)
    def finish():
        for _ in range(8):
            if session.close():
                break
    stack.callback(finish)
    stack.enter_context(patch('catalog_session_ui.manager',lambda *_: SimpleNamespace(session=session)))
    if w.scenario in ('stock-ack-busy','stock-ack-lost'):
        inject_receipt_fault(w,stack)
    if w.scenario=='stock-adopt':
        import catalog_sync as sync
        apply = sync.adopt_allocation_stock
        attempts = w.result['adoption_wait']=[]
        def conflict(adoptions,batch,item,progress,cancel,*,client):
            def lock():
                with closing(sqlite3.connect(adoptions.state_root/'binding-change.lock.sqlite',timeout=2)) as db:
                    db.execute('BEGIN IMMEDIATE')
                    acquired.set()
                    time.sleep(.9)
                    db.rollback()
            def observe(event):
                if '库存已下载，等待资料库' in str(event):
                    attempts.append(dict(at=time.time(),wh=item['account']['warehouse'],sha=item['receipt']['source_sha256']))
                progress(event)
            if item['account']['warehouse']=='山东仓':
                acquired=threading.Event()
                thread=threading.Thread(target=lock)
                thread.start()
                assert acquired.wait(4)
                stack.callback(thread.join)
            return apply(adoptions,batch,item,observe,cancel,client=client)
        stack.enter_context(patch.object(sync,'adopt_allocation_stock',conflict))


def preview(w,d):
    sd,hb='山东仓','河北仓'
    faulty = w.scenario in ('stock-timeout','stock-login','stock-unknown','stock-limit')
    warehouses = {p['head']['warehouse'] for p in d.plan['payload']['plans']}
    w.mark('已就绪仓可确认，异常单仍在原范围',
           warehouses==({hb} if faulty else {sd,hb}) and set(d.stock_failures)==({sd} if faulty else set()),
           summary=d.summary.text(),status=d.status.text(),failed=d.stock_failures,
           selected=[p['head']['number'] for p in d.plan['payload']['plans']])
    if w.scenario=='stock-login':
        w.mark('本仓登录入口','登录' in d.status.text() and d.stock_records_btn.isVisible())
        (w.root/'login-ready').write_text('test','utf8')
        w.press(d.preview_btn)
        w.wait(lambda:d.generate_btn.isEnabled() and not d.previewing,'原采集继续')
        w.mark('只重试待刷新仓，成功仓沿用',not d.stock_failures and len(d.plan['payload']['plans'])==w.n)
        w.shot(d,'登录恢复')
    data=json.loads((w.root/'qa-stock-node/jobs.json').read_text('utf8'))
    events=w.result['stock_events']=[json.loads(s) for s in (w.root/'stock-events.jsonl').read_text('utf8').splitlines()]
    jobs=w.result['stock_jobs']={}
    for batch in data['batches'].values():
        for item in batch['items']:
            wh=item['account']['warehouse']
            assert wh not in jobs
            jobs[wh]=dict(batch=batch['id'],item=item['id'],stage=item['stage'],failure=item.get('error'),
                          task=(item.get('native') or {}).get('nativeTaskRef'),recovery=item.get('recovery',[]),
                          sha=(item.get('native') or {}).get('sha256'),ack=item.get('adoption'))
    def n(wh,kind):
        return sum(r['wh']==wh and r['kind']==kind for r in events)
    def actions(wh):
        return [r['action'] for r in jobs[wh]['recovery']]
    for wh in (sd,hb):
        dispatched=not(wh==sd and w.scenario=='stock-timeout')
        ok=wh==hb or not d.stock_failures
        w.mark(wh+' 只派发已核实的一次导出',
               n(wh,'dispatch')==int(dispatched) and n(wh,'adopted')==int(ok)
               and all(r['task']==jobs[wh]['task'] for r in events if r['wh']==wh and r['task']),
               queries=n(wh,'query'),dispatches=n(wh,'dispatch'),lookups=n(wh,'lookup'),
               downloads=n(wh,'download'),adoptions=n(wh,'adopted'),job=jobs[wh])
        if ok:
            with closing(sqlite3.connect(w.path)) as db:
                rows=db.execute('SELECT id,source_sha,state FROM catalog_sync_applies WHERE batch_id=?',
                                (jobs[wh]['batch'],)).fetchall()
            w.mark('按原文件和采用编号核回'+wh,rows==[(jobs[wh]['ack']['apply_id'],jobs[wh]['sha'],'APPLIED')],rows=rows)
    if w.scenario in ('stock-ack-busy','stock-ack-lost'):
        verify_receipt_fault(w,jobs[sd])
        w.mark('两仓原文件各下载一次，全部原仓单进入同一预览',
               len(d.plan['payload']['plans'])==w.n and all(n(wh,'download')==1 for wh in (sd,hb)))
    if w.scenario=='stock-loc':
        w.mark('山东先重进再重连，河北只重连本仓',actions(sd)==['reenter','reconnect'] and
               actions(hb)==['reconnect'] and n(sd,'query')==3 and n(hb,'query')==2)
    elif w.scenario=='stock-line':
        w.mark('山东单独重连，河北不重入',actions(sd)==['reconnect'] and actions(hb)==[])
    elif w.scenario in ('stock-line-hb','stock-ack-busy'):
        w.mark('河北单独重连，山东不重入',actions(hb)==['reconnect'] and actions(sd)==[]
               and n(sd,'query')==1 and n(hb,'query')==2)
    elif w.scenario=='stock-timeout':
        w.mark('仅补查一次，未派发',n(sd,'query')==2 and '未派发' in d.status.text())
    elif w.scenario=='stock-unknown':
        w.mark('原任务待核不重发','待核原导出' in d.status.text() and jobs[sd]['stage']=='SUBMISSION_UNKNOWN'
               and n(sd,'lookup')==0 and d.stock_records_btn.isVisible())
    elif w.scenario=='stock-transfer':
        w.mark('两仓均核回原任务，无新增导出',all(n(wh,'lookup')==1 for wh in (sd,hb)))
    elif w.scenario=='stock-limit':
        w.mark('同一原任务有限续取',n(sd,'lookup')==4 and n(sd,'download')==0 and '76001' in d.status.text())
    elif w.scenario=='stock-adopt':
        w.mark('采用时真锁等待并核回同一文件',any(r['sha']==jobs[sd]['sha'] for r in w.result['adoption_wait']))
    w.mark('未确认分配，无对外下单',not w.jst.orders and not w.ax.state.get('uploads'))
