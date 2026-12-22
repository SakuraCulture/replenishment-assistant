"""Uncapped accepted imports over one serial, shared browser transport."""
from aoxiang_client import ComponentError
from aoxiang_directory import Directory
from aoxiang_purchase_tasks import validate_for_upload
from aoxiang_order_guard import require_orders
from aoxiang_workflow_runner import SESSION_ERRORS, item_error
from runtime_support import checkpoint,Cancelled
from deletion_barrier import SourceDeleted
from aoxiang_purchase_messages import (observation, import_failure, import_failure_message,
                                       database_busy_error, verification_retryable, template_refresh_needed)

# Delayed passes yield the shared browser and preserve the same batch and receipt.
RETRY_DELAYS = {'prepare': (2, 5, 15), 'verify': (3, 10, 30, 60, 120, 240)}


def original_observation(item, record):
    previous = item.get('purchase_observation') or {}
    if record.get('id') != item['package']['id'] or (
            previous.get('taskId') and previous['taskId'] != record.get('taskId')) or (
            previous.get('uploadAttempted') and not record.get('uploadAttempted')):
        raise ComponentError('PURCHASE_SOURCE_CONFLICT', '组件回执与原采购任务不一致，原记录保留')
    return observation(record)


def original_units(path, item, record):
    """Units from the exact signed source, using the original stock-unit scope."""
    from lifecycle_facts import full_head

    head = item['head']
    basis = record.get('basis') or {}
    for field, frozen in [('oid', 'oid'), ('number', 'number'), ('warehouse', 'warehouse'),
                          ('store', 'store'), ('revision', 'revision'), ('digest', 'signedDigest')]:
        if head[field] != basis.get(frozen):
            raise ComponentError('PURCHASE_SOURCE_CONFLICT', '原仓单与采购任务的签发身份不一致：'+field)
    import hashlib
    import json
    from pathlib import Path

    package = item['package']
    payload = Path(package['package_file']).read_bytes()
    if hashlib.sha256(payload).hexdigest() != package['package_sha256']:
        raise ComponentError('PURCHASE_SOURCE_CONFLICT', '原上传任务文件摘要不符')
    intent = json.loads(payload)
    if intent['id'] != package['id'] or intent['basis'] != basis:
        raise ComponentError('PURCHASE_SOURCE_CONFLICT', '原上传任务文件与组件记录身份不一致')
    products = full_head(path, head)['products']
    skus = {row['sku'] for row in intent['rows']}
    return {sku: unit for sku, row in products.items()
            if sku in skus and isinstance(unit := row.get('unit'), str) and unit.strip()}


def retry_plan(previous, mode, now):
    previous = previous or {}
    attempts = previous.get('attempt', 0) if previous.get('mode') == mode else 0
    delays = RETRY_DELAYS[mode]
    if attempts < len(delays):
        return {'mode': mode, 'attempt': attempts + 1, 'at': now + delays[attempts]}
    return None


def run_verification(runner, job):
    """Only look up the listed original purchases. No upload path in this pass."""
    store, client, id = runner.store, runner.client, job['id']
    while True:
        checkpoint(runner.cancel)
        current = store.get(id)
        queue = current.get('verification_queue', [])
        if not queue:
            return store.finish_upload(id, runner.execution_token, 'COMPLETED', verification=True)
        due = {i['item_id']: (i.get('verification_retry') or {}).get('at', 0)
               for i in current['items'] if i['item_id'] in queue}
        key = next((k for k in queue if due.get(k, 0) <= store.clock()), None)
        if key is None:
            return store.finish_upload(id, runner.execution_token, 'QUEUED', verification=True)
        item = next((i for i in current['items'] if i['item_id'] == key), None)
        changes = {}
        retry = None
        if item:
            try:
                require_orders(runner.business_path, [item])
                pid = item['package']['id']
                record = client.request('purchase.status', purchase_id=pid)
                changes['purchase_observation'] = original_observation(item,record)
                if not record.get('taskId') and record['state'] != 'BOUND':
                    # Checking a failed preflight is read-only. Don't lose the
                    # reason or prompt another status query when there was no upload.
                    if (record['state']=='FAILED_PRECHECK' and
                            template_refresh_needed({**item, **changes, 'error':record.get('error')})):
                        raise ComponentError('PURCHASE_TEMPLATE_STALE', '采购模板已变化，本次未上传。请更新采购预览。')
                    if (record.get('uploadAttempted') is False and
                            (item.get('error') or {}).get('code')=='PURCHASE_ORIGINAL_UNRESOLVED'):
                        raise ComponentError('PURCHASE_ORIGINAL_UNRESOLVED','原采购仍有待核事项，本轮未上传')
                    raise ComponentError('SUBMISSION_UNKNOWN', '原上传缺少可核实的唯一任务号；保留待核')
                units = original_units(runner.business_path, item, record)
                runner.progress(item['head']['number']+' · 核对原采购结果')
                client.request('purchase.verify', purchase_id=pid, original_units=units)
                record = runner.wait_status('purchase.status', 'purchase_id', pid,
                                            cancel_action='purchase.pause')
                changes['purchase_observation'] = original_observation({**item,**changes},record)
                error = record.get('verificationError') or record.get('error')
                if record['state'] != 'BOUND' or error:
                    error = error or {}
                    raise ComponentError(error.get('code', 'PURCHASE_NEEDS_REVIEW'),
                                         error.get('message', '原采购结果尚未核实'), error.get('details'))
                require_orders(runner.business_path, [item])
                changes.update(state='BOUND', result={'binding': record['binding']}, error=None)
            except Cancelled:
                raise
            except Exception as exc:
                # Preserve an earlier verified association and expose the new
                # query failure independently. A failed query proves no void.
                error = item_error(exc)
                observed = changes.get('purchase_observation') or item.get('purchase_observation') or {}
                if known_receipt(observed) and error['code'] in ('WRONG_IDENTITY','PURCHASE_ACCESS_REQUIRED') and runner.refresh_reader(error):
                    retry = retry_plan(item.get('verification_retry'), 'verify', store.clock())
                if (database_busy_error(error) or (known_receipt(observed) and verification_retryable(error))) and not import_failure(observed):
                    retry = retry_plan(item.get('verification_retry'), 'verify', store.clock())
                changes.update(error=error)
                if not retry and item['state']!='BOUND':
                    changes['state'] = 'REVIEW'
        store.settle_verification(id, key, runner.execution_token, changes, retry=retry)


def retry_time(item):
    return (item.get('purchase_retry') or {}).get('at', 0)


def known_receipt(record):
    return record.get('uploadAttempted') and record.get('taskId') and not record.get('additionalTaskIds')


def run_upload(runner, job):
    store, client = runner.store, runner.client
    scope = job.get('dispatch_keys')

    def eligible(item):
        return scope is None or item['key'] in scope

    def items_in_scope():
        return [item for item in store.get(job['id'])['items'] if eligible(item)]

    def update(item, **changes):
        basis = item.get('head') or item.get('basis') or {}
        return store.update(job['id'], item_id=item['item_id'], oid=basis.get('oid'),
                            execution_token=runner.execution_token, changes=changes)

    def fail(item, error, mode=None):
        code = error['code']
        if code in SESSION_ERRORS and mode!='verify':
            update(item, error=error)
            raise ComponentError(code, error['message'], error.get('details'))
        if mode:
            retry = retry_plan(item.get('purchase_retry'), mode, store.clock())
            if retry:
                store.record_purchase_wait(job['id'], item['item_id'], runner.execution_token, error, retry)
                return
            if code == 'TASK_PENDING':
                error = {**error, 'code': 'IMPORT_TASK_WAIT_EXPIRED',
                         'message': '本轮自动核对已到上限，保留原受理号供继续核对'}
        store.record_purchase_wait(job['id'], item['item_id'], runner.execution_token, error, None)

    def settle(item, record, observed):
        if record['state'] == 'BOUND':
            result = {'binding': record['binding']}
            if record.get('uploadWarning'):
                result['uploadWarning'] = record['uploadWarning']
            update(item, state='BOUND', result=result, purchase_observation=observed, error=None, purchase_retry=None)
            return True
        if record['state'] == 'MANUAL_HANDOFF' or record.get('manualHandoff'):
            update(item, state='REVIEW', purchase_observation=observed, purchase_retry=None,
                   error={'code': 'PURCHASE_MANUAL_HANDOFF', 'message': '本单转人工处理，按原任务核对已有采购单'})
            return True
        if final := import_failure(observed):
            error = record.get('error') or {'code': final['errorCode'], 'message': import_failure_message(final)}
            update(item, state='REVIEW', purchase_observation=observed, error=error, purchase_retry=None)
            return True
        return False

    def remember(item, record):
        observed = original_observation(item, record)
        if observed != item.get('purchase_observation'):
            update(item, purchase_observation=observed)
            item['purchase_observation'] = observed
        return observed

    def status(item):
        record = client.request('purchase.status', purchase_id=item['package']['id'])
        from work_progress import report
        report('query')
        return record, remember(item, record)

    def wait_for_action(item):
        record = runner.wait_status('purchase.status', 'purchase_id', item['package']['id'],
                                    cancel_action='purchase.pause', notify=lambda record: remember(item, record))
        return record, item['purchase_observation']

    def forget(item):
        basis = item.get('head') or item.get('basis') or {}
        store.forget_missing(job['id'], item['item_id'], basis.get('oid'), runner.execution_token, runner.business_path)

    def submit(item):
        invoked = False
        original_checked = False
        try:
            require_orders(runner.business_path, [item])
            record, observed = status(item)
            if settle(item, record, observed):
                return
            if record['state'] == 'SUPERSEDED':
                raise ComponentError('PURCHASE_SUPERSEDED', '原任务已重建，请打开后继任务')
            if record.get('additionalTaskIds'):
                raise ComponentError('MULTIPLE_IMPORT_TASKS', '原导入任务不唯一，请核对原采购记录')
            if known_receipt(record):
                update(item, state='ACCEPTED', submission_started=True, error=None, purchase_retry=None)
                return
            if record.get('taskId'):
                raise ComponentError('PURCHASE_RECEIPT_CONFLICT', '原采购已有受理记录，上传标记不一致')
            if record['uploadAttempted']:
                raise ComponentError('SUBMISSION_UNKNOWN', '原上传结果未知，请继续核对原任务')
            if item.get('submission_unresolved'):
                raise ComponentError('SUBMISSION_UNKNOWN', '上次提交应答中断，未查到原受理号，请核对原采购单')
            if record.get('active'):
                # A previous command is still settling. Do not start another upload.
                fail(item, {'code': 'TASK_PENDING', 'message': '等待原采购动作安全结束'}, 'verify')
                return
            configuration = client.request('configuration')
            suppliers = Directory(store.folder).suppliers()
            package = item['package']
            validate_for_upload(runner.business_path, package, configuration, suppliers, cancel=runner.cancel)
            update(item, submission_started=True)
            checkpoint(runner.cancel)
            invoked = True
            try:
                client.request('purchase.submit', purchase_id=package['id'])
            except ComponentError as exc:
                if exc.code not in ('RESPONSE_UNKNOWN','DISPATCH_UNKNOWN','WORKER_RESPONSE_UNKNOWN',
                                    'COMPONENT_DISCONNECTED','COMPONENT_EXITED','BROWSER_DISCONNECTED'):
                    raise
                # A lost reply is not permission to submit again. A durable
                # task ID allows the read-only verification pass to continue.
                update(item, submission_unresolved=True)
                checkpoint(runner.cancel)
                record, observed = status(item)
                original_checked = True
                if settle(item, record, observed):
                    return
                if not known_receipt(record):
                    if record.get('uploadAttempted') or record.get('taskId'):
                        fail(item, {'code':'SUBMISSION_UNKNOWN',
                                    'message':'原采购已尝试上传，尚未查到唯一受理号。请核对原任务，其他仓单继续。'})
                        return
                    raise
                update(item, state='ACCEPTED', error=None, purchase_retry=None)
                return
            record, observed = wait_for_action(item)
            if settle(item, record, observed):
                return
            if known_receipt(record):
                update(item, state='ACCEPTED', error=None, purchase_retry=None)
                return
            error = record.get('error') or {
                'code': 'SUBMISSION_UNKNOWN', 'message': '上传未取得唯一回执；本单待核，其他订单继续'}
            # This durable component state is reached while the import fence is
            # still closed. The next pass must also pass a fresh host authorization.
            retry = (record['state'] == 'FAILED_PRECHECK' and not record['uploadAttempted']
                     and not record.get('taskId') and not record.get('additionalTaskIds')
                     and database_busy_error(error))
            if retry:
                fail(item, error, 'prepare')
                return
            raise ComponentError(error['code'], error['message'], error.get('details'))
        except SourceDeleted:
            forget(item)
        except Cancelled:
            raise
        except Exception as exc:
            error = item_error(exc)
            retry = None
            if not original_checked and (invoked or item.get('submission_unresolved')) and error['code'] in (
                    'COMPONENT_EXITED','COMPONENT_DISCONNECTED','DISPATCH_UNKNOWN','RESPONSE_UNKNOWN',
                    'BROWSER_DISCONNECTED','WORKER_RESPONSE_UNKNOWN','READ_WORKER_TIMEOUT'):
                # Lost host reply. Pin this item to original-status queries even across a restart.
                update(item, submission_unresolved=True)
                retry='verify'
            elif database_busy_error(error):
                observed = item.get('purchase_observation') or {}
                scheduled = (item.get('purchase_retry') or {}).get('mode')
                previously_invoked = item.get('submission_started') and scheduled != 'prepare'
                retry = 'verify' if invoked or previously_invoked or observed.get('uploadAttempted') or observed.get('taskId') else 'prepare'
            fail(item, error, retry)

    def verify(item):
        try:
            require_orders(runner.business_path, [item])
            record, observed = status(item)
            if record.get('active'):
                record, observed = wait_for_action(item)
            if settle(item, record, observed):
                return
            if not known_receipt(record):
                raise ComponentError('SUBMISSION_UNKNOWN', '原上传缺少唯一受理回执；采购结果待核')
            checkpoint(runner.cancel)
            client.request('purchase.start', purchase_id=item['package']['id'], expected_task_id=record['taskId'])
            record, observed = wait_for_action(item)
            if settle(item, record, observed):
                return
            task_error = record.get('error') or {'code': 'PURCHASE_NEEDS_REVIEW', 'message': '原采购结果待核'}
            raise ComponentError(task_error['code'], task_error['message'], task_error.get('details'))
        except SourceDeleted:
            forget(item)
        except Cancelled:
            raise
        except Exception as exc:
            error = item_error(exc)
            observed = item.get('purchase_observation') or {}
            if known_receipt(observed) and error['code'] in ('WRONG_IDENTITY','PURCHASE_ACCESS_REQUIRED') and runner.refresh_reader(error):
                error={'code':'BROWSER_DISCONNECTED','message':'已重新核验登录，仅查原受理任务'}
            retry = (database_busy_error(error) or
                     (known_receipt(observed) or item.get('submission_unresolved')) and verification_retryable(error))
            fail(item, error, 'verify' if retry else None)

    try:
        # Interrupted submissions are checked against the component's durable
        # identity before any subsequent action, even after an upgrade.
        for item in items_in_scope():
            if item['state'] == 'RUNNING':
                update(item, state='PENDING')
        for item in items_in_scope():
            checkpoint(runner.cancel)
            if (item['state'] == 'PENDING' and retry_time(item) <= store.clock()
                    and (item.get('purchase_retry') or {}).get('mode') != 'verify'):
                submit(item)
        # All eligible submissions run before verification. No local limit on
        # the number of imports the platform may be processing.
        for item in items_in_scope():
            checkpoint(runner.cancel)
            if item['state'] in ('PENDING', 'ACCEPTED') and retry_time(item) <= store.clock():
                if item['state'] == 'ACCEPTED' or (item.get('purchase_retry') or {}).get('mode') == 'verify':
                    verify(item)
    except SourceDeleted:
        return None

    checkpoint(runner.cancel)
    current = store.get(job['id'])
    remaining = [item for item in current['items'] if item['state'] in ('PENDING', 'ACCEPTED')]
    if scheduled := [retry_time(item) for item in remaining if eligible(item)]:
        due = min(scheduled)
        return store.finish_upload(job['id'], runner.execution_token, 'QUEUED', next_poll_at=due,
                                   message='原采购任务等待自动续跑，其他可执行作业可先运行')
    state = ('PAUSED' if remaining else 'COMPLETED_WITH_ERRORS'
             if any(i['state'] in ('FAILED', 'REVIEW') for i in current['items']) else 'COMPLETED')
    return store.finish_upload(job['id'], runner.execution_token, state)
