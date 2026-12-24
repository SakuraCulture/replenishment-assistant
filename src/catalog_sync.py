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


class CatalogSuperseded(wr.Conflict):
    # Only a stale compare-and-swap may be reported as superseded.
    pass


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
    def ensure(self,progress=lambda _:None,*,cancel=None):
        import storage_chunks
        storage_chunks.backup_before_write(self.path,progress,cancel=cancel)
        with transaction(self.path,cancel,operation='catalog_sync.ensure',
                         progress=lambda _: progress('正在准备仓资料采用记录，等待资料库空闲，不重复导出')) as db:
            db.execute('CREATE TABLE IF NOT EXISTS catalog_sync_applies(id TEXT PRIMARY KEY,batch_id TEXT NOT NULL,item_id TEXT NOT NULL,warehouse TEXT NOT NULL,purpose TEXT NOT NULL,state TEXT NOT NULL,old_digest TEXT,new_digest TEXT,source_sha TEXT NOT NULL,payload TEXT NOT NULL,updated TEXT NOT NULL)')
    def get(self,ident,timeout=5):
        with closing(self.connect(timeout)) as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE name='catalog_sync_applies'").fetchone():return None
            db.row_factory=sqlite3.Row;r=db.execute('SELECT * FROM catalog_sync_applies WHERE id=?',(ident,)).fetchone()
            return dict(r) if r else None
    def mark(self,ident,state,*,deadline=None,publication=None):
        with transaction(self.path,timeout=.05 if deadline is not None else .1,deadline=deadline) as db:
            if state=='APPLIED':
                from operating_data.inventory import apply
                apply(db,ident,publication)
            db.execute("UPDATE catalog_sync_applies SET state=?,updated=? WHERE id=? AND state<>'APPLIED'",
                       (state,wr.now(),ident))
    def recover(self,progress=lambda _:None,cancel=None,*,warehouses=None):
        with closing(self.connect()) as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE name='catalog_sync_applies'").fetchone():return []
            db.row_factory=sqlite3.Row;rows=[dict(r) for r in db.execute("SELECT * FROM catalog_sync_applies WHERE state='APPLYING' AND new_digest IS NOT NULL")]
        results=[]
        for row in rows:
            if warehouses and row['warehouse'] not in warehouses:continue
            from operating_data.inventory import recover
            publication=recover(self.path,row)
            with acquire(self.folder,row['warehouse'],cancel):
                current=self.catalogs.current_digest(row['warehouse'])
                state='APPLIED' if current==row['new_digest'] else 'READY' if current==row['old_digest'] else 'CONFLICT'
                self.mark(row['id'],state,publication=publication)
                results.append({'id':row['id'],'state':state,'warehouse':row['warehouse']})
            if publication and state=='APPLIED':
                publication.acknowledge()
        return results
    def apply(self,batch,item,progress=lambda _:None,cancel=None,*,publish_analysis=False,on_prepared=None,publication_digest=...):
        checkpoint(cancel)
        if batch.get('purpose')=='stockout_analysis' and not publish_analysis:
            raise ValueError('分析资料须从本次采集入口发布')
        # Never rewrite the signed batch member to carry the observation-time fence.
        expected=item.get('expected_catalog_digest')
        if publish_analysis and batch.get('purpose')=='stockout_analysis':
            observed=item.get('observation') or {}
            if 'items' in batch and [i for i in batch['items'] if i['id']==item['id']]!=[item]:
                raise ValueError('缺货分析仓回执与原任务项不一致，未发布')
            expected=observed.get('current_catalog_digest',expected)
            if publication_digest is not ... and ('current_catalog_digest' not in observed or publication_digest!=expected):
                raise ValueError('缺货分析发布依据与仓查询时版本不一致')
        elif publication_digest is not ...:
            raise ValueError('仅缺货分析可使用查询时仓版本')
        elif 'expected_catalog_digest' not in item:
            raise ValueError('原仓任务缺少版本保护依据')
        from catalog_binding_guard import adoption_guard
        with adoption_guard(self.state_root,batch,item,cancel,state_reader=self.state_reader):
            pass
        return self._apply(batch,item,progress,cancel,expected=expected,on_prepared=on_prepared)
    def _apply(self,batch,item,progress=lambda _:None,cancel=None,*,expected,on_prepared=None):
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
            from operating_data.inventory import check_applied
            ack=check_applied(self.path,prior)
            with adoption_guard(self.state_root,batch,item,cancel,state_reader=self.state_reader):
                return ack
        from operating_data.warehouses import candidate
        data=candidate(self.path.parent,batch,item,progress,cancel)
        warning=wc.stock_publication_warning(data,cancel)
        if purpose=='stockout_analysis':
            warning=warning or wc.execution_warning(data)
            if warning:return {'warehouse':warehouse,'skipped_reason':warning}
        if warning:raise ValueError(f"{warehouse} · {Path(receipt['source']).name}：{warning}")
        self.ensure(progress,cancel=cancel);checkpoint(cancel)
        from operating_data.warehouses import retain
        retain(self.path,data,progress,cancel)
        old,old_digest,_=self.catalogs._current(warehouse)
        ack={'apply_id':ident,'warehouse':warehouse,'source_sha256':data['source_sha256'],'revision':data['revision'],'purpose':purpose,'adopted_at':wr.now()}
        from catalog_binding_guard import adoption_guard
        from operating_data.inventory import adopting,manifest
        with (adopting(self.path,ident,data,progress,cancel) as publication,
              self.catalogs.prepare_publication(data,old,cancel) as (staged_digest,publish)):
            if on_prepared is not None:
                on_prepared()
            with adoption_guard(self.state_root,batch,item,cancel,state_reader=self.state_reader), acquire(self.folder,warehouse,cancel,timeout=0):
                prior=self.get(ident,timeout=.05);current=self.catalogs.current_digest(warehouse)
                if prior and json.loads(prior['payload']).get('operating',[])!=manifest(publication):
                    raise wr.Conflict('原仓发布的版本采用依据变化，请恢复原记录')
                if prior and prior['state']=='APPLIED':return json.loads(prior['payload'])['ack']
                if prior and prior['new_digest'] is not None and current==prior['new_digest']:
                    self.mark(ident,'APPLIED',deadline=time.monotonic()+.1,publication=publication);return json.loads(prior['payload'])['ack']
                if current!=expected or current!=old_digest:
                    raise CatalogSuperseded('采集期间'+warehouse+'资料已被其他窗口更新，文件已留存但未采用')
                same_evidence=old and old.get('source_observation')==data.get('source_observation')
                new_digest=staged_digest
                if (old and not str(current).startswith('legacy:') and old.get('source_sha256')==data['source_sha256']
                        and old['revision']==data['revision'] and same_evidence and old.get('operating')==data.get('operating')):
                    ack.update(revision=old['revision'],unchanged=True);new_digest=current
                if prior and prior['new_digest'] is not None and (prior['new_digest']!=new_digest or prior['old_digest']!=expected):
                    raise wr.Conflict('原采用意图与当前校验候选不一致，请核对原记录')
                payload={'ack':ack,'receipt':receipt,'account':account,'native_task_id':native.get('nativeTaskRef')}
                if batch.get('allocationPreview') is True:
                    payload['allocation_preview']=True
                if publication:
                    payload['operating']=manifest(publication)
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
                self.mark(ident,'APPLIED',deadline=time.monotonic()+.1,publication=publication)
        return ack


class _ReceiptChanged(ValueError):
    """A different or indeterminate scope must never be patched using an old item."""


def _receipt_present(client,batch,item,ack):
    """Only the live, unchanged collection can receive the original local receipt."""
    rows=client.request('sync.status',batch_id=batch['id'],timeout=2)['batches']
    found=[b for b in rows if b['id']==batch['id'] and b.get('purpose')==batch['purpose']]
    if (len(found)!=1 or any(found[0].get(k)!=batch.get(k)
                              for k in ('operation_id','fingerprint','allocationPreview'))):
        raise _ReceiptChanged('库存采集范围已变化，请核对原批次。')
    current=found[0]
    items=[v for v in current['items'] if v['id']==item['id']]
    if len(items)!=1:
        raise _ReceiptChanged('原仓资料采集记录已变化，请核对。')
    now=items[0]
    if (now.get('retirement') or now.get('account')!=item['account']
            or now.get('receipt')!=item['receipt']
            or now.get('native')!=item.get('native')
            or now.get('expected_catalog_digest')!=item.get('expected_catalog_digest')
            or ack['warehouse']!=item['account']['warehouse'] or ack['source_sha256']!=item['receipt']['source_sha256']
            or ack['purpose']!=batch['purpose']):
        raise _ReceiptChanged('仓、账号、原任务或库存原件已变化，请核对采集记录。')
    if current.get('state')=='STOPPED' or now.get('stopped'):
        raise Cancelled('已停止，库存记录保留')
    if now.get('adoption') is not None:
        if now['adoption']!=ack:
            raise _ReceiptChanged('仓资料已有不同的采用回执，请核对原采集。')
        return True
    if now.get('stage')!='READY_TO_ADOPT':
        raise _ReceiptChanged('原任务采用状态不明，请核对原回执。')
    return False


def adopt_allocation_stock(adoptions,batch,item,progress,cancel,*,client):
    """One local retry window for publication and its separate, idempotent receipt."""
    from sqlite_write import CommitBusy, is_busy
    from catalog_binding_guard import BindingBusy
    from catalog_write_lock import FileLockBusy
    from catalog_sync_client import ComponentError
    from work_progress import report
    delay = .15
    deadline = time.monotonic() + 10
    warehouse = item['account']['warehouse']
    ack = None
    turn = 0

    def prepared():
        # Validation, archive and staging can each wait for a reader. Do not
        # charge the initial preparation to publication. Once a busy retry has
        # begun (even before staging), never renew the shared receipt deadline.
        nonlocal deadline
        if not turn:
            deadline = time.monotonic() + 10

    while True:
        checkpoint(cancel)
        try:
            if ack is not None:
                if _receipt_present(client,batch,item,ack):
                    return ack
                checkpoint(cancel)
                if time.monotonic() >= deadline:
                    raise _ReceiptChanged('本地库存已采用，原采集回执仍待核对。请在仓资料采集记录继续。')
            else:
                ack = adoptions.apply(batch,item,progress,cancel,on_prepared=prepared)
            # The component checks the live binding under its own write gate.
            # A conflicting warehouse can hold that gate just after apply().
            client.request('sync.acknowledge_adoption',batch_id=batch['id'],item_id=item['id'],receipt=ack,
                           timeout=3)
            return ack
        except (sqlite3.OperationalError, CommitBusy, ValueError, FileLockBusy, ComponentError) as exc:
            if isinstance(exc,ComponentError):
                if ack is None or exc.code not in ('ADOPTION_BUSY','RESPONSE_UNKNOWN'):
                    raise
            elif ack is not None or not (isinstance(exc,(CommitBusy,BindingBusy,FileLockBusy))
                    or isinstance(exc.__cause__,FileLockBusy)
                    or isinstance(exc,sqlite3.OperationalError) and is_busy(exc)):
                raise
            if time.monotonic()+delay>deadline:
                if isinstance(exc,ComponentError) and exc.code=='RESPONSE_UNKNOWN':
                    # One final read is safe. Never turn a lost reply into a failed record.
                    if _receipt_present(client,batch,item,ack):
                        return ack
                    raise _ReceiptChanged('本地库存已采用，原回执待核对。请在仓资料采集记录继续。') from exc
                raise
            turn+=1
            reason=('库存已下载，等待资料库空闲后核对原文件，不重复导出' if ack is None else
                    '本地库存已采用，等待核对原回执，不重复采用')
            message=f'{reason} · 恢复第 {turn} 次，{delay:g} 秒后核对'
            report('stock',warehouse=warehouse,state='retry',text=message,next_check=time.time()+delay)
            progress(warehouse+message)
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
                ack=None
                try:
                    if allocation_preview:
                        ack=adopt_allocation_stock(adoptions,batch,item,progress,cancel,client=client)
                    else:
                        ack=adoptions.apply(batch,item,progress,cancel)
                        client.request('sync.acknowledge_adoption',batch_id=bid,item_id=item['id'],receipt=ack)
                    catalog=adoptions.catalogs.snapshots((ack['warehouse'],))[0].get(ack['warehouse'])
                    progress(SyncProgress(ack['warehouse']+'资料已采用',{'kind':'adopted','ack':ack,'catalog':catalog}))
                except Cancelled:
                    sent_stop=True;client.request('sync.stop',batch_id=bid)
                except Exception as exc:
                    if allocation_preview:
                        from catalog_sync_client import ComponentError
                        # Do not write an error over another binding or a possibly saved receipt.
                        if (ack is not None or isinstance(exc,_ReceiptChanged)
                                or isinstance(exc,ComponentError) and exc.code!='ADOPTION_BUSY'):
                            raise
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
