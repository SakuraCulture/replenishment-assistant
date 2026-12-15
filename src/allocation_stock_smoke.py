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
    if w.scenario=='stock-adopt':
        import catalog_sync as sync
        apply = sync.adopt_allocation_stock
        attempts = w.result['adoption_wait']=[]
        def conflict(adoptions,batch,item,progress,cancel):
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
            return apply(adoptions,batch,item,observe,cancel)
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
    if w.scenario=='stock-loc':
        w.mark('山东先重进再重连，河北只重连本仓',actions(sd)==['reenter','reconnect'] and
               actions(hb)==['reconnect'] and n(sd,'query')==3 and n(hb,'query')==2)
    elif w.scenario=='stock-line':
        w.mark('山东单独重连，河北不重入',actions(sd)==['reconnect'] and actions(hb)==[])
    elif w.scenario=='stock-line-hb':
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
