"""Original-PO read recovery. No purchase submission or new scheduler."""
import time

PLATFORM = frozenset({'TASK_PENDING', 'PURCHASE_TASK_PENDING'})
TECHNICAL = frozenset({
    'IDENTITY_RESPONSE_TIMEOUT', 'PURCHASE_QUERY_TIMEOUT', 'TASK_LIST_TIMEOUT',
    'PURCHASE_RESPONSE_TIMEOUT', 'PURCHASE_VERIFY_TIMEOUT', 'TASK_NOT_FOUND',
    'CONNECTION_LOST', 'CONNECTION_NOT_ESTABLISHED', 'BROWSER_DISCONNECTED',
    'COMPONENT_EXITED', 'COMPONENT_DISCONNECTED', 'WORKER_RESPONSE_UNKNOWN','READ_WORKER_TIMEOUT',
    'DOWNLOAD_TIMEOUT', 'PURCHASE_DOWNLOAD_HTTP', 'DOWNLOAD_FAILED',
    'SAVE_BLOCKED', 'LOCAL_DB_BUSY', 'PROCESS_INTERRUPTED', 'RECEIPT_BUSY',
})
PERMISSION = frozenset({
    'PURCHASE_ACCESS_REQUIRED', 'PURCHASE_NOT_VISIBLE', 'RECEIPT_ORDER_NOT_FOUND',
    'FORBIDDEN', 'ACCESS_DENIED', 'PERMISSION_DENIED', 'NO_PERMISSION', 'WAIT_LOGIN',
    'LOGIN_REQUIRED', 'WRONG_IDENTITY', 'TARGET_UNVERIFIED', 'PURCHASE_STORE_NOT_FOUND',
})
IDENTITY = frozenset({
    'PURCHASE_MERCHANT_CHANGED', 'PURCHASE_HISTORY_SCOPE', 'RECEIPT_SCOPE',
    'RECEIPT_RUN_CONFLICT', 'RECEIPT_BINDING_CHANGED', 'PURCHASE_SUPPLIER_CHANGED',
    'PURCHASE_QUERY_CHANGED', 'PURCHASE_TASK_SCOPE', 'PURCHASE_SOURCE_CONFLICT',
})
CONFIG = 'PURCHASE_CONFIGURATION_CHANGED'
FILTERS = (('po_config','历史配置变化'), ('po_sync','连接或查询异常'),
           ('po_platform','等待平台原任务'), ('po_access','登录或权限不足'),
           ('po_scope','采购身份待核'), ('po_diff','数量、金额或单位差异'))


def configuration_change(error):
    error=error or {}
    return (error.get('code')==CONFIG or error.get('message') in (
        '翱象身份、门店绑定或供应商配置已变化，请重新核对',
        '翱象账号或门店配置变化，请重新核对采购预览',
        '翱象账号或门店配置变化，请重新核对采购预览。'))


def reason(error):
    code=(error or {}).get('code','')
    if code in PLATFORM:return 'po_platform'
    if configuration_change(error):return 'po_config'
    if code in TECHNICAL:return 'po_sync'
    if code in PERMISSION:return 'po_access'
    if code in IDENTITY:return 'po_scope'
    return ''


def describe(error):
    code=(error or {}).get('code')
    text=str((error or {}).get('message') or '请核对原采购凭据')
    if configuration_change(error):
        return '历史登录或目录版本变化，沿原采购重新核对身份，无需重新采购'
    if code in PLATFORM:
        return '平台原导出仍在处理，保留原任务号'
    if code in PERMISSION:
        return '请核对原单是否可见，切换到有该门店权限的翱象账号后继续原任务'
    if code in ('IDENTITY_RESPONSE_TIMEOUT','PURCHASE_VERIFY_TIMEOUT'):
        return '翱象身份查询超时，保留原采购和已受理任务'
    return text


def retry(item,error,now):
    """Pending exports stay attached. Limit transient retries per incident."""
    code=error['code']
    if code not in TECHNICAL|PLATFORM:return None
    prior=item.get('receipt_retry') or {}
    details=error.get('details') or {}
    task=details.get('taskId') or prior.get('task')
    waiting=code in PLATFORM
    count=prior.get('checks',0) if task==prior.get('task') else 0
    failures=prior.get('failures',0)
    if not waiting and failures>=2:return None
    delay=(3,8,20,45,90,180,300)[min(6,count)] if waiting else (3,12)[failures]
    return dict(at=now+delay,code=code,failures=0 if waiting else failures+1,
                checks=count+int(waiting),task=task,run=details.get('runId') or prior.get('run'),
                source=details.get('sourceId') or prior.get('source'),
                first=prior.get('first',now))


def due_message(items,at):
    pending=[i for i in items if i['state']=='PENDING']
    completed=sum(i['state'] in ('OBSERVED','SYNCED','VOIDED') for i in items)
    return (f'已核对 {completed}/{len(items)} 张，等待原任务 {len(pending)} 张，'
            f'下次检查 {time.strftime("%H:%M:%S", time.localtime(at))}。'
            '可以离开当前页面，任务将在后台继续，请保持补货助手运行。')


def mark_activity(value, item, state):
    mode=item.get('receipt_retry') or {}
    code=mode.get('code') or (item.get('error') or {}).get('code')
    if state not in ('QUEUED','RUNNING','YIELDED') or item['state'] not in ('RUNNING','PENDING'):
        return value
    return dict(value, sync_owner='external' if code in PLATFORM else 'system',
                sync_action=('等待平台原任务' if code in PLATFORM else '正在沿原任务恢复' if mode else
                             '正在核对原采购' if item['state']=='RUNNING' else '原单核对已排队'),
                sync_due=mode.get('at'), sync_code=code or '')


def guidance(head,progress):
    """Summarise an existing association. Secondary issues never start new actions."""
    t=head.get('platform_tracking') or {}
    if not t.get('linked_purchase') or not progress:return ''
    lines=[]
    if head.get('execution_conflict'):lines.append('原执行待核，先核对原单')
    if head.get('cancelled_payment_hold'):lines.append('原单已取消，先核对原款')
    if t.get('purchase_basis_changed'):lines.append('付款依据有变化，沿原采购核对差额')
    if progress.get('sync_action'):
        action=progress['sync_action']
        if progress.get('sync_due'):
            at=progress['sync_due']
            action+=('，最早复查 '+time.strftime('%H:%M:%S',time.localtime(at))
                     if at>time.time() else '，按队列接续')
        lines.append('收货核对 · '+action+'。可离开本页，请保持助手运行')
    elif progress.get('sync_filter')=='po_access' or progress.get('sync_code')=='PURCHASE_MERCHANT_CHANGED':
        lines.append('收货核对 · 请切换到原商家有权限的账号，再同步原采购')
    elif progress.get('sync_filter') in ('po_sync','po_config','po_platform'):
        lines.append('收货核对 · 请在收货核对页勾选仓单，批量同步原采购')
    elif progress.get('review') or progress.get('extra') or progress.get('short'):
        lines.append('收货核对 · 查看原采购和逐款差异')
    elif head.get('next')=='receipt':
        lines.append('收货核对 · 等待到货，沿原采购同步')
    if progress.get('reason'):lines.append(progress['reason'])
    if lines and progress.get('po'):lines.insert(0,'已关联 '+progress['po']+'，无需重新采购')
    return '\n'.join(dict.fromkeys(lines))
