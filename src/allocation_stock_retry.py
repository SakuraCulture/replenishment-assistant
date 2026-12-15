"""One warehouse, one original collection. Never infer a negative acknowledgement."""
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
import threading
import time
from datetime import datetime

DELAY_SECONDS = (0, 5, 15, 45)
RECOVERY_SECONDS = 120

from runtime_support import checkpoint
from performance_log import allocation_stock

# Definite, transient failures only. Login, ownership and file identity failures
# need review. Page re-entry/reconnection is done inside the scoped Node worker.
BEFORE_SEND = {'CONTROL_NOT_READY','JST_PAGE_LOCATION','JST_CONNECTION_LOST','QUERY_TIMEOUT',
               'HOST_TIMEOUT','CONNECTION_NOT_ESTABLISHED','BROWSER_SETUP','ECONNRESET','ECONNREFUSED'}
SAME_TASK = {'DOWNLOAD_FAILED','DOWNLOAD_TIMEOUT','TASK_PENDING','JST_CONNECTION_LOST',
             'ECONNRESET','ECONNREFUSED','CONTROL_NOT_READY','JST_PAGE_LOCATION'}


def retry_intent(batch, item, stopped):
    if (stopped or item.get('stopped') or item.get('retirement') or item.get('adoption')
            or item.get('receipt') or not item.get('id') or not batch.get('id')
            or batch.get('state')=='STOPPED' or batch.get('purpose') not in ('default_catalog','allocation_baseline')):
        return
    native = item.get('native') or {}
    code = (item.get('error') or {}).get('code')
    stage = item.get('stage')
    intent = dict(batch_id=batch['id'], item_ids=[item['id']])
    if native.get('nativeTaskRef'):
        if (stage=='ACCEPTED' and native.get('stage','ACCEPTED')=='ACCEPTED'
                and code in SAME_TASK and not native.get('file')):
            return dict(intent, recover_only=True)
    elif (not item.get('recovery') and code in BEFORE_SEND and stage in ('QUEUED','INTENT_RECORDED')
          and (not native or native.get('stage')=='INTENT_RECORDED' and native.get('submissions')==0)):
        return dict(intent, unsubmitted=True)


def fetch_stock(owner, path, wh, progress, cancel, trace, *, purpose='default_catalog'):
    """One dispatch boundary. The component reports browser repairs; they use the same budget."""
    from catalog_sync_ui import collect_scoped
    from runtime_support import Cancelled
    from catalog_sync_client import ComponentError

    def read(resume):
        checkpoint(cancel)
        result = collect_scoped(owner,Path(path).parent,path,[wh],purpose,resume,
                                [wh],progress,cancel,allocation_preview=True)
        checkpoint(cancel)
        batch = result['batch']
        items = [i for i in batch['items'] if i['account']['warehouse']==wh]
        if (batch['purpose']!=purpose or len(items)!=1
                or resume and (batch.get('id')!=resume['batch_id'] or items[0].get('id')!=resume['item_ids'][0])):
            raise ValueError(f'{wh} 原库存任务范围已变化，请核对仓资料采集记录。')
        item = items[0]
        for event in item.get('recovery',[]):
            when = event.get('at')
            identity = (when,event.get('action'),event.get('step'))
            if when and identity not in seen:
                seen.add(identity)
                allocation_stock(trace, wh, event.get('action'), event.get('step'), event.get('code'))
        return result, batch, item

    started = time.time()
    seen = set()
    allocation_stock(trace, wh, 'start','QUEUED')
    try:
        result, batch, item = read(None)
        used = 0
        until = time.time()+RECOVERY_SECONDS
        before_send = False
        while intent := retry_intent(batch, item, result['stopped']):
            task = (item.get('native') or {}).get('nativeTaskRef')
            # A read before first dispatch has one retry only. Further attempts may
            # only recover the already acknowledged task (same purpose, id and account).
            if not task and before_send:
                break
            before_send |= not task
            if used == 0:
                for when, _, _ in seen:
                    try:
                        stamp = datetime.fromisoformat(when).timestamp()
                    except (TypeError, ValueError, OSError):
                        continue
                    if stamp >= started:
                        until = min(until,stamp+RECOVERY_SECONDS)
            turn = used+len(seen)
            if turn >= len(DELAY_SECONDS) or time.time()+DELAY_SECONDS[turn] >= until:
                progress(f'{wh} 自动恢复已达上限，保留原任务。请在仓资料采集记录核对')
                break
            delay = DELAY_SECONDS[turn]
            if task:
                intent.update(native_task_ref=task, recovery_remaining=len(DELAY_SECONDS)-turn-1,
                              recovery_until=int(until*1000))
            if delay:
                from work_progress import report
                text=f'恢复第 {turn+1}/{len(DELAY_SECONDS)} 轮 · {delay} 秒后核对原文件'
                report('stock',warehouse=wh,state='retry',text=text,next_check=time.time()+delay)
                progress(f'{wh} 原任务 {task} 等待恢复 · {text}，其他仓可继续')
                cancel.wait(delay) if cancel else time.sleep(delay)
                checkpoint(cancel)
                if time.time() >= until:
                    break
            used += 1
            account = item['account']
            allocation_stock(trace, wh, 'recover' if task else 'unsubmitted',
                             item.get('failurePhase') or item['stage'], item['error']['code'])
            if task:
                progress(f'{wh} 已受理 {task}，正在自动续取原文件，不新增导出')
            else:
                progress(f'{wh} 首次取数未发出导出，正在沿原采集重试一次')
            result, batch, item = read(intent)
            if item['account'] != account:
                raise ValueError(f'{wh} 原采集账号已变化，请核对仓资料采集记录。')
            if task and (item.get('native') or {}).get('nativeTaskRef')!=task:
                raise ValueError(f'{wh} 原报表 {task} 的任务标识已变化，须核对原任务。')
        return result, batch, item
    except Cancelled:
        raise
    except Exception as exc:
        allocation_stock(trace, wh, 'failed', 'CONNECTING' if isinstance(exc,ComponentError) else 'OTHER',
                         getattr(exc, 'code', 'OTHER'))
        raise



def by_warehouse(owner, warehouses, worker, progress, cancel, *, sizes=None):
    """Keep deterministic input order. Only the SessionOwner grants browser capacity."""
    from runtime_support import Cancelled, CommitProgress
    scope = list(dict.fromkeys(warehouses))
    lock, publishing = threading.RLock(), set()

    def work(wh):
        from work_progress import report as measured
        def report(event):
            with lock:
                if isinstance(event, CommitProgress):
                    if event.active:
                        publishing.add(wh)
                    else:
                        publishing.discard(wh)
                        if publishing:
                            return
                progress(event)
        checkpoint(cancel)
        try:
            measured('stock',warehouse=wh,state='checking',text='核对库存',size=(sizes or {}).get(wh))
            value=worker(wh, report)
            issue=value[1] if isinstance(value,tuple) and len(value)==2 and not value[0] else None
            measured('stock',warehouse=wh,state='review' if issue else 'adopted',
                     text=str(issue) if issue else '库存已采用',size=(sizes or {}).get(wh))
            return value, None
        except Cancelled:
            raise
        except Exception as exc:
            measured('stock',warehouse=wh,state='review',text=str(exc) or '采集待核',size=(sizes or {}).get(wh))
            return None, str(exc) or type(exc).__name__

    if len(scope)<2 or not hasattr(owner,'acquire_wait') or not getattr(owner,'resources',None):
        return {wh:work(wh) for wh in scope}
    # A waiting warehouse gives up its session between retries. SessionOwner
    # can still serialize the pair under pressure and isolates simultaneous leases.
    with ThreadPoolExecutor(max_workers=2,thread_name_prefix='allocation-stock') as pool:
        from contextvars import copy_context
        jobs = {wh:pool.submit(copy_context().run,work,wh) for wh in scope}
        return {wh:job.result() for wh,job in jobs.items()}


def refreshed_receipt(owner, path, wh, progress, cancel, trace, *, purpose='default_catalog', check=None):
    progress('从聚水潭获取'+wh+'最新可用库存')
    result, batch, item = fetch_stock(owner,path,wh,progress,cancel,trace,purpose=purpose)
    receipt = item.get('adoption') or {}
    if (not result['stopped'] and not item.get('stopped') and not item.get('retirement')
            and (not check or check(item['account']))
            and receipt.get('warehouse')==wh and receipt.get('purpose')==purpose
            and all(receipt.get(key) for key in ('apply_id','revision','source_sha256'))):
        allocation_stock(trace,wh,'adopted','APPLIED')
        return dict(receipt,verified_account={k:item['account'].get(k) for k in (
            'warehouse','expectedCompany','expectedCoid','expectedUid','bindingVersion','mappingVerified')})
    error = item.get('error') or {}
    reason = item.get('adoption_error') or result.get('adoption_errors',{}).get(item.get('id')) or error.get('message')
    if not reason:
        reason = ('采集已停止，库存刷新回执尚未取得。' if result['stopped'] else
                  '未取得本次库存刷新回执，请核对本仓连接后重新预览。')
    step = item.get('failurePhase') or item.get('stage')
    code = error.get('code') or ('ADOPTION_FAILED' if item.get('receipt') else 'OTHER')
    allocation_stock(trace, wh, 'failed', step, code)
    if task := (item.get('native') or {}).get('nativeTaskRef'):
        reason += '\n原导出任务 '+str(task)+'，请在仓资料采集记录继续原任务，不新增导出。'
    elif code=='SUBMISSION_UNKNOWN' or item.get('stage') in ('SUBMITTING','SUBMISSION_UNKNOWN'):
        reason += '。待核原导出，请在「查看仓资料采集记录」核对。未重新提交。'
    elif code=='LOGIN_REQUIRED':
        reason += '。请登录'+wh+'后继续原采集，其他仓不受影响。'
    elif (not result['stopped'] and item.get('stage') in ('QUEUED','INTENT_RECORDED')
          and not (item.get('native') or {}).get('submissions') and code in BEFORE_SEND):
        reason += '。本仓导出未派发，新增导出 0 次。请在仓资料采集记录核对原任务。'
    raise ValueError(reason)
