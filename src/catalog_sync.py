"""Host orchestration and recoverable adoption; no browser selectors or model rules."""
from __future__ import annotations
from contextlib import closing, nullcontext
import hashlib
import json
from pathlib import Path
import sqlite3
import time
import uuid
import catalog_sync_validation as validation
import warehouse_catalog as wc
import work_repository as wr
from runtime_support import checkpoint, Cancelled, CommitProgress
from catalog_write_lock import acquire
from workbench_writer import transaction


class SyncProgress(str):
    def __new__(cls,message,data):
        obj=super().__new__(cls,message);obj.business_event=data;return obj


def stock_observation(dbpath,warehouse,*,connection=None):
    import jst_orders as jst
    with (nullcontext(connection) if connection else closing(sqlite3.connect(dbpath))) as db:
        if connection is None:db.execute("BEGIN")
        state=jst.state(db,warehouse)
        included=[r[0] for r in db.execute('SELECT gid FROM jst_locks WHERE warehouse=? AND locked=1 ORDER BY rowid',(warehouse,))] if jst.exists(db) else []
    return {'warehouse':warehouse,'state':list(state) if state else None,'included':included,'observed_at':wr.now()}


class Adoptions:
    def __init__(self,folder,dbpath,state_root,*,state_reader=None):
        self.folder=Path(folder);self.path=Path(dbpath);self.state_root=Path(state_root).resolve();self.catalogs=wc.Repository(folder)
        self.state_reader=state_reader
    def connect(self,timeout=5):
        return sqlite3.connect(self.path,timeout=timeout)
    def ensure(self,progress=lambda _:None):
        import storage_chunks
        storage_chunks.backup_before_write(self.path,progress)
        with transaction(self.path) as db:
            db.execute('CREATE TABLE IF NOT EXISTS catalog_sync_applies(id TEXT PRIMARY KEY,batch_id TEXT NOT NULL,item_id TEXT NOT NULL,warehouse TEXT NOT NULL,purpose TEXT NOT NULL,state TEXT NOT NULL,old_digest TEXT,new_digest TEXT,source_sha TEXT NOT NULL,payload TEXT NOT NULL,updated TEXT NOT NULL)')
    def get(self,ident,timeout=5):
        with closing(self.connect(timeout)) as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE name='catalog_sync_applies'").fetchone():return None
            db.row_factory=sqlite3.Row;r=db.execute('SELECT * FROM catalog_sync_applies WHERE id=?',(ident,)).fetchone()
            return dict(r) if r else None
    def mark(self,ident,state,*,deadline=None):
        with transaction(self.path,timeout=.05 if deadline is not None else .1,deadline=deadline) as db:
            db.execute('UPDATE catalog_sync_applies SET state=?,updated=? WHERE id=?',(state,wr.now(),ident))
    def recover(self,progress=lambda _:None,cancel=None,*,warehouses=None):
        with closing(self.connect()) as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE name='catalog_sync_applies'").fetchone():return []
            db.row_factory=sqlite3.Row;rows=[dict(r) for r in db.execute("SELECT * FROM catalog_sync_applies WHERE state='APPLYING' AND new_digest IS NOT NULL")]
        results=[]
        for row in rows:
            if warehouses and row['warehouse'] not in warehouses:continue
            with acquire(self.folder,row['warehouse'],cancel):
                current=self.catalogs.current_digest(row['warehouse'])
                state='APPLIED' if current==row['new_digest'] else 'READY' if current==row['old_digest'] else 'CONFLICT'
                self.mark(row['id'],state);results.append({'id':row['id'],'state':state,'warehouse':row['warehouse']})
        return results
    def apply(self,batch,item,progress=lambda _:None,cancel=None,*,publish_analysis=False):
        checkpoint(cancel)
        if batch.get('purpose')=='stockout_analysis' and not publish_analysis:
            raise ValueError('分析资料须从本次采集入口发布')
        from catalog_binding_guard import adoption_guard
        with adoption_guard(self.state_root,batch,item,cancel,state_reader=self.state_reader):
            pass
        return self._apply(batch,item,progress,cancel)
    def _apply(self,batch,item,progress=lambda _:None,cancel=None):
        checkpoint(cancel)
        purpose=batch.get('purpose')
        if purpose not in ('default_catalog','allocation_baseline','stockout_analysis'):
            raise ValueError('未知资料采用用途')
        receipt=item.get('receipt');account=item['account'];warehouse=account['warehouse'];native=item.get('native') or {}
        if not receipt or receipt['warehouse']!=warehouse or native.get('sha256')!=receipt['source_sha256']:
            raise ValueError('下载、校验与仓绑定不一致')
        if (native.get('scope',{}).get('coid'),native.get('scope',{}).get('uid'))!=(account['expectedCoid'],account['expectedUid']):
            raise ValueError('原任务账号与仓绑定不符')
        root=(self.state_root/'downloads'/batch['id']/item['id']).resolve()
        for name in ('source','candidate'):
            if not Path(receipt[name]).resolve().is_relative_to(root):raise ValueError('采集文件不在原任务目录，未采用')
        ident=hashlib.sha256((batch['id']+':'+item['id']+':'+batch['purpose']+':'+receipt['source_sha256']).encode()).hexdigest()
        prior=self.get(ident)
        if prior and prior['state']=='APPLIED':
            from catalog_binding_guard import adoption_guard
            with adoption_guard(self.state_root,batch,item,cancel,state_reader=self.state_reader):
                return json.loads(prior['payload'])['ack']
        data=validation.candidate(receipt)
        warning=wc.stock_publication_warning(data,cancel)
        if purpose=='stockout_analysis':
            warning=warning or wc.execution_warning(data)
            if warning:return {'warehouse':warehouse,'skipped_reason':warning}
        if warning:raise ValueError(f"{warehouse} · {Path(receipt['source']).name}：{warning}")
        self.ensure(progress);checkpoint(cancel)
        from source_archive import capture
        capture(self.path,data['source_path'],data['source_sha256'],progress,cancel)
        expected=item['expected_catalog_digest']
        old,old_digest,_=self.catalogs._current(warehouse)
        ack={'apply_id':ident,'warehouse':warehouse,'source_sha256':data['source_sha256'],'revision':data['revision'],'purpose':purpose,'adopted_at':wr.now()}
        from catalog_binding_guard import adoption_guard
        with self.catalogs.prepare_publication(data,old,cancel) as (staged_digest,publish):
            with adoption_guard(self.state_root,batch,item,cancel,state_reader=self.state_reader), acquire(self.folder,warehouse,cancel,timeout=0):
                prior=self.get(ident,timeout=.05);current=self.catalogs.current_digest(warehouse)
                if prior and prior['state']=='APPLIED':return json.loads(prior['payload'])['ack']
                if prior and prior['new_digest'] is not None and current==prior['new_digest']:
                    self.mark(ident,'APPLIED',deadline=time.monotonic()+.1);return json.loads(prior['payload'])['ack']
                if current!=expected or current!=old_digest:
                    raise wr.Conflict('采集期间'+warehouse+'资料已被其他窗口更新，文件已留存但未采用')
                same_evidence=old and old.get('source_observation')==data.get('source_observation')
                new_digest=staged_digest
                if (old and not str(current).startswith('legacy:') and old.get('source_sha256')==data['source_sha256']
                        and old['revision']==data['revision'] and same_evidence):
                    ack.update(revision=old['revision'],unchanged=True);new_digest=current
                if prior and prior['new_digest'] is not None and (prior['new_digest']!=new_digest or prior['old_digest']!=expected):
                    raise wr.Conflict('原采用意图与当前校验候选不一致，请核对原记录')
                payload={'ack':ack,'receipt':receipt,'account':account,'native_task_id':native.get('nativeTaskRef')}
                with transaction(self.path,cancel,timeout=.05,deadline=time.monotonic()+.1) as db:
                    if purpose=='allocation_baseline':
                        observed=item.get('observation')
                        if not observed or observed.get('warehouse')!=warehouse:
                            raise ValueError('缺少原查询前的分配依据，请重新获取')
                        actual=stock_observation(self.path,warehouse,connection=db)
                        if any(actual[key]!=observed.get(key) for key in ('state','included')):
                            raise wr.Conflict('采集期间锁单、分配或库存已变化，未采用新资料；请重新获取')
                    checkpoint(cancel)
                    db.execute('INSERT INTO catalog_sync_applies VALUES(?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET state=excluded.state,old_digest=excluded.old_digest,new_digest=excluded.new_digest,payload=excluded.payload,updated=excluded.updated',
                               (ident,batch['id'],item['id'],warehouse,purpose,'APPLYING',expected,new_digest,data['source_sha256'],json.dumps(payload,ensure_ascii=False),wr.now()))
                checkpoint(cancel);progress(warehouse+'正在发布当前仓资料')
                if not ack.get('unchanged'):
                    progress(CommitProgress(True))
                    try:publish()
                    finally:progress(CommitProgress(False))
                self.mark(ident,'APPLIED',deadline=time.monotonic()+.1)
        return ack


def adopt_allocation_stock(adoptions,batch,item,progress,cancel):
    """Retry only local adoption, on the original validated download and apply ID."""
    from sqlite_write import CommitBusy, is_busy
    from catalog_binding_guard import BindingBusy
    from catalog_write_lock import FileLockBusy
    delay = .15
    deadline = time.monotonic() + 10
    while True:
        checkpoint(cancel)
        try:
            return adoptions.apply(batch,item,progress,cancel)
        except (sqlite3.OperationalError, CommitBusy, ValueError, FileLockBusy) as exc:
            if not (isinstance(exc,(CommitBusy,BindingBusy,FileLockBusy))
                    or isinstance(exc.__cause__,FileLockBusy)
                    or isinstance(exc,sqlite3.OperationalError) and is_busy(exc)):
                raise
            if time.monotonic()+delay>deadline:
                raise
            progress(item['account']['warehouse']+'库存已下载，等待资料库空闲后核对原文件，不重复导出')
            if cancel is None:
                time.sleep(delay)
            else:
                cancel.wait(delay)
            delay = min(.8,delay*2)


def run_sync(client,folder,dbpath,warehouses,purpose='default_catalog',resume=None,progress=lambda _:None,cancel=None,*,allocation_preview=False):
    """One worker coordinates Node, pre-query observation and local adoption."""
    scope=warehouses if allocation_preview else getattr(client,'scope',None)
    adoptions=Adoptions(folder,dbpath,client.folder,state_reader=lambda bid:client.request('sync.status',batch_id=bid));adoptions.recover(progress,cancel,warehouses=scope)
    if not client.running:client.start()
    if resume:
        recovery = {'recover_only':True} if resume.get('recover_only') else {}
        if allocation_preview:
            recovery['allocation_preview']=True
            recovery['purpose']=purpose
            for key in ('native_task_ref','recovery_remaining','recovery_until'):
                if key in resume:
                    recovery[key]=resume[key]
        action='sync.retry_unsubmitted' if allocation_preview and resume.get('unsubmitted') else 'sync.resume'
        result=client.request(action,batch_id=resume['batch_id'],item_ids=resume['item_ids'],**recovery)
        bid=result['batch_id']
        if recovery and bid != resume['batch_id']:
            raise ValueError('原报表批次已变化，请核对原任务。')
    else:
        items=[{'warehouse':wh,'expected_catalog_digest':adoptions.catalogs.current_digest(wh)} for wh in warehouses]
        observation={'independent_observation':True} if purpose=='default_catalog' else {}
        if allocation_preview:
            observation['allocation_preview'] = True
        result=client.request('sync.start',operation_id=uuid.uuid4().hex,purpose=purpose,items=items,**observation);bid=result['batch_id']
        if result.get('resumed'):
            progress(warehouses[0]+'正在继续原库存采集 '+str(result.get('native_task_ref') or bid))
    sent_stop=False;adoption_errors={};observations=set();last=None
    while True:
        if cancel is not None and cancel.is_set() and not sent_stop:
            client.request('sync.stop',batch_id=bid);sent_stop=True
        state=client.request('sync.status',batch_id=bid);batch=state['batches'][0]
        if allocation_preview:
            matching=[i for i in batch['items'] if i['account']['warehouse'] in scope]
            if (batch.get('purpose')!=purpose or len(matching)!=1 or
                    resume and (matching[0]['id'] not in resume['item_ids'] or
                        resume.get('native_task_ref') and resume['native_task_ref']!=(matching[0].get('native') or {}).get('nativeTaskRef'))):
                raise ValueError('仓库存采集依据与原任务不一致，未采用。请核对仓资料采集记录')
            if batch.get('state')=='STOPPED' or matching[0].get('stopped'):
                sent_stop=True
        for item in batch['items']:
            if item.get('retirement') or scope and item['account']['warehouse'] not in scope:continue
            if item['stage']=='WAIT_HOST' and not item.get('observation') and not sent_stop:
                token=item['observationRequest']
                if token not in observations:
                    obs=stock_observation(dbpath,item['account']['warehouse']);client.request('sync.provide_observation',batch_id=bid,item_id=item['id'],token=token,observation=obs);observations.add(token)
            if item.get('receipt') and not item.get('adoption') and item['id'] not in adoption_errors and not sent_stop:
                try:
                    ack=(adopt_allocation_stock(adoptions,batch,item,progress,cancel)
                         if allocation_preview else adoptions.apply(batch,item,progress,cancel))
                    client.request('sync.acknowledge_adoption',batch_id=bid,item_id=item['id'],receipt=ack)
                    catalog=adoptions.catalogs.snapshots((ack['warehouse'],))[0].get(ack['warehouse'])
                    progress(SyncProgress(ack['warehouse']+'资料已采用',{'kind':'adopted','ack':ack,'catalog':catalog}))
                except Cancelled:
                    sent_stop=True;client.request('sync.stop',batch_id=bid)
                except Exception as exc:
                    adoption_errors[item['id']]=str(exc)
                    client.request('sync.record_adoption_error',batch_id=bid,item_id=item['id'],message=str(exc))
        signature=json.dumps({'batch':batch,'active':state['active'],'errors':adoption_errors},ensure_ascii=False,sort_keys=True)
        if signature!=last:
            active=state['active'] if isinstance(state['active'],dict) else {}
            description=(active.get('phase') or {}) if isinstance(active.get('phase'),dict) else active
            text=description.get('message') or '正在处理仓商品资料'
            progress(SyncProgress(text if state['running'] else '本轮采集结束',{'kind':'status','state':state,'adoption_errors':dict(adoption_errors)}));last=signature
        if not state['running']:
            final=client.request('sync.status',batch_id=bid)['batches'][0]
            return {'batch':final,'adoption_errors':adoption_errors,'stopped':sent_stop,'adopted':sum(bool(i.get('adoption')) for i in final['items'])}
        time.sleep(.15)
