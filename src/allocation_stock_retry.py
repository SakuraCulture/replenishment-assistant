"""One warehouse, one original collection. Never infer a negative acknowledgement."""
from pathlib import Path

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
            or batch.get('purpose')!='default_catalog'):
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


def fetch_stock(owner, path, wh, progress, cancel, trace):
    from catalog_sync_ui import collect_scoped
    from runtime_support import Cancelled
    from catalog_sync_client import ComponentError

    def read(resume):
        checkpoint(cancel)
        result = collect_scoped(owner,Path(path).parent,path,[wh],'default_catalog',resume,
                                [wh],progress,cancel,allocation_preview=True)
        checkpoint(cancel)
        batch = result['batch']
        items = [i for i in batch['items'] if i['account']['warehouse']==wh]
        if (batch['purpose']!='default_catalog' or len(items)!=1
                or resume and (batch.get('id')!=resume['batch_id'] or items[0].get('id')!=resume['item_ids'][0])):
            raise ValueError(f'{wh} 原库存任务范围已变化，请核对仓资料采集记录。')
        item = items[0]
        for event in item.get('recovery',[]):
            when = event.get('at')
            if when and when not in seen:
                seen.add(when)
                allocation_stock(trace, wh, event.get('action'), event.get('step'), event.get('code'))
        return result, batch, item

    seen = set()
    allocation_stock(trace, wh, 'start','QUEUED')
    try:
        result, batch, item = read(None)
        intent = retry_intent(batch, item, result['stopped'])
        if intent:
            task = (item.get('native') or {}).get('nativeTaskRef')
            allocation_stock(trace, wh, 'recover' if task else 'unsubmitted',
                             item.get('failurePhase') or item['stage'], item['error']['code'])
            if task:
                progress(f'{wh} 已受理 {task}，正在自动续取原文件，不新增导出')
            else:
                progress(f'{wh} 首次取数未发出导出，正在沿原采集重试一次')
            result, batch, item = read(intent)
            if task and (item.get('native') or {}).get('nativeTaskRef')!=task:
                raise ValueError(f'{wh} 原报表 {task} 的任务标识已变化，须核对原任务。')
        return result, batch, item
    except Cancelled:
        raise
    except Exception as exc:
        allocation_stock(trace, wh, 'failed', 'CONNECTING' if isinstance(exc,ComponentError) else 'OTHER',
                         getattr(exc, 'code', 'OTHER'))
        raise
