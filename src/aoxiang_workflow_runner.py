"""Serial batch orchestration over the existing component protocol and business services."""
import json
import time
from pathlib import Path

from runtime_support import Cancelled, checkpoint
from aoxiang_client import ComponentError
from aoxiang_directory import Directory, atomic_json
from aoxiang_purchase_tasks import prepare, validate_for_upload
from aoxiang_purchase import preflight_payment
from aoxiang_receipts import ReceiptPaymentReview, existing_receipt, synchronize, verify_acknowledgement
from aoxiang_workflows import DONE_ITEM
import receipt_continuity as continuity
from sqlite_write import CommitBusy, is_busy

RETRYABLE = {'TASK_PENDING', 'PURCHASE_DOWNLOAD_HTTP', 'DOWNLOAD_FAILED', 'DOWNLOAD_TIMEOUT', 'TASK_NOT_FOUND', 'SAVE_BLOCKED'}
# Only queries of the already bound PO may continue on the existing schedule.
# Identity conflicts, changed orders and ambiguous uploads still require review.
RECEIPT_READ_BACKOFF = continuity.PLATFORM | continuity.TECHNICAL
SESSION_ERRORS = {'COMPONENT_EXITED', 'COMPONENT_DISCONNECTED', 'PROTOCOL_FRAME', 'FRAME_TOO_LARGE', 'DISPATCH_UNKNOWN', 'RESPONSE_UNKNOWN', 'WORKER_RESPONSE_UNKNOWN','BROWSER_DISCONNECTED','READ_WORKER_TIMEOUT', 'WRONG_IDENTITY', 'CONNECTION_NOT_ESTABLISHED', 'LOGIN_REQUIRED'}


def package_ref(p):
    return {k: p[k] for k in ('id', 'package_file', 'package_sha256', 'plan_file', 'plan_sha256')}


def item_error(exc):
    code = 'LOCAL_DB_BUSY' if isinstance(exc, CommitBusy) or is_busy(exc) else getattr(exc, 'code', 'BUSINESS_REVIEW')
    error = {'code': code, 'message': str(exc)}
    if getattr(exc, 'details', None):error['details'] = exc.details
    return error


def query_note(action,record,active):
    """One response describes a single platform request, never a batch result."""
    if active:
        stage=str(record.get('stage') or '').strip()
        if stage and not stage.isascii():
            return stage
        return {'template.status':'正在获取本批采购模板',
                'receipt.status':'正在核对本张采购的入库记录',
                'purchase.status':'正在查回原采购任务，不重复上传'}.get(action,'正在核对原平台任务')
    # The local transaction may still fail. Only report an outcome through
    # the batch facts after the corresponding item has been recorded.
    return {'VOIDED':'本张采购已作废，正在核对本机收货记录',
            'VOIDED_REVIEW':'本张采购作废依据待核，暂勿重建',
            'NEEDS_REVIEW':'正在核对本张采购的待核原因'}.get(record.get('state'))


class Runner:
    def __init__(self, store, client, component_root, business_path, *, cancel, progress=lambda _: None, delay=.8,
                 verification_wait=30, verification_interval=3):
        self.store, self.client = store, client
        self.component_root, self.business_path = Path(component_root), Path(business_path)
        self.cancel, self.progress, self.delay = cancel, progress, delay
        self.verification_wait, self.verification_interval = verification_wait, verification_interval
        self.login_checked = False

    def refresh_reader(self, error):
        """A changed Edge login may be adopted for an existing read only."""
        if error.get('code') not in ('WRONG_IDENTITY','PURCHASE_ACCESS_REQUIRED') or self.login_checked:
            return False
        self.login_checked = True
        from aoxiang_current_login import current_configuration
        try:
            config=current_configuration(self.client,self.progress,self.cancel,original_read=True)
            return config.get('login_policy')=='current_edge' and (config.get('enabled') or config.get('history_reader_verified'))
        except Cancelled:
            raise
        except Exception as exc:
            error.update(item_error(exc))
            return False

    def wait_status(self, action, id_field, id, *, cancel_action, notify=lambda _: None):
        from work_progress import report
        while True:
            r = self.client.request(action, **{id_field: id})
            active=bool(r.get('active',r.get('state')=='RUNNING'))
            note=query_note(action,r,active)
            report('query',wait=active,reason=note or '正在核对原任务',
                   milestone=(action,id,r['state']) if r.get('state') in ('BOUND','ACCEPTED','SYNCED','OBSERVED','READY') else None,
                   next_check=time.time()+self.delay if active and self.delay else None)
            notify(r)
            if note:
                self.progress(note)
            if not active:
                return r
            if self.cancel.wait(self.delay):
                self.client.request(cancel_action, **{id_field: id})
                raise Cancelled('已停止新动作；当前任务安全结束后保留原记录')

    def template(self, job, configuration):
        receipt=job.get('template_receipt')
        identity=(receipt or {}).get('identity') or {}
        current=configuration.get('account_binding') or {}
        if receipt and identity.get('accountId')==current.get('account_id') and identity.get('merchantCode')==current.get('merchant_code'):
            return receipt
        checkpoint(self.cancel)
        r = self.client.request('template.start')
        r = self.wait_status('template.status', 'template_id', r['id'], cancel_action='template.cancel')
        if r['state'] != 'READY':
            error = r.get('error') or {}
            raise ComponentError(error.get('code', 'TEMPLATE_FAILED'), error.get('message', '最新采购模板未验收'))
        self.store.update(job['id'], execution_token=job.get('execution_token'), template_receipt=r['receipt'])
        return r['receipt']

    def prepare_item(self, job, item, configuration, suppliers):
        p = item.get('package')
        if not p:
            template = self.template(self.store.get(job['id']),configuration)
            local=getattr(self,'local_window',None)
            prepared=local.take(item,configuration,suppliers,template) if local else None
            p = prepare(self.business_path, item['head'], configuration, suppliers, template,
                        self.store.folder / 'purchase-packages', self.component_root / 'assets/purchase-import-template-contract.json',
                        expected_payment=item.get('expected_payment'), cancel=self.cancel, progress=self.progress,
                        **({'_prepared':prepared} if prepared is not None else {}))
            del prepared
            try:atomic_json(Path(p['package_file']).parent / '本地任务索引.json', p)
            finally:
                from deletion_barrier import package_finished
                package_finished(self.business_path,item['head']['oid'],p['id'])
            summary = {'quantity': p['intent']['totalQuantity'], 'amount': p['intent']['totalAmount'],
                       'sku_count': len(p['intent']['rows']), 'supplier': p['intent']['supplierCode']}
            if p['intent'].get('pricePolicy'):
                summary.update(payment_amount=p['intent']['paymentTotalAmount'], rounding_delta=p['intent']['roundingDelta'])
            # Save exact package identity before the separate component reservation.
            self.store.update(job['id'], item_id=item['item_id'], oid=(item.get('head') or item.get('basis') or {}).get('oid'), execution_token=job.get('execution_token'), changes={'package': package_ref(p), 'summary': summary})
        checkpoint(self.cancel)
        from aoxiang_order_guard import require_orders
        require_orders(self.business_path,[item])
        rebuild=item.get('rebuild') or {}
        if rebuild.get('purchase_id'):
            if not configuration.get('purchase_rebuild'):raise ValueError('当前组件不支持采购重建，请使用完整新版程序')
            old=self.client.request('purchase.status',purchase_id=rebuild['purchase_id'])
            if rebuild.get('unsubmitted_only') and (
                    old.get('state') not in ('RESERVED','SUPERSEDED') or old.get('uploadAttempted') is not False
                    or any(old.get(k) for k in ('taskId','binding','candidateOrderId','additionalTaskIds'))):
                raise ValueError('原采购已进入上传环节或依据不明，请沿原采购任务核对。已保存的实付不受影响。')
            accepted=self.client.request('purchase.rebuild',purchase_id=rebuild['purchase_id'],sequence=old['sequence'],
                package_file=p['package_file'],package_sha256=p['package_sha256'],operation_id=rebuild['operation_id'],
                reason=('付款已更正，更新尚未上传的本单预览' if rebuild.get('unsubmitted_only') else
                        '业务确认按已核实的原采购事实重建预览'),
                **({'unsubmitted_only': True} if rebuild.get('unsubmitted_only') else {'acknowledge_uncertainty':True}))
        else:
            accepted = self.client.request('purchase.reserve', package_file=p['package_file'], package_sha256=p['package_sha256'])
        if accepted['record']['uploadAttempted']:
            raise ValueError('此预览已进入上传；请核对原采购任务，不重复列为待上传')
        return 'PREPARED', {'purchase_id': p['id']}

    def upload_item(self, item, configuration, suppliers, notify=lambda _: None):
        p = item['package']
        record = self.client.request('purchase.status', purchase_id=p['id'])
        notify(record)
        if record['state'] == 'BOUND':
            return 'BOUND', {'binding': record['binding']}
        if record.get('additionalTaskIds'):
            raise ComponentError('MULTIPLE_IMPORT_TASKS', '同一采购存在多个受理任务号，请在原采购记录核对')
        if record['uploadAttempted'] and not record.get('taskId'):
            raise ComponentError('SUBMISSION_UNKNOWN', '上传已发起，但尚未取得唯一受理回执；请核对已有平台采购单')
        if not record['uploadAttempted']:
            from aoxiang_order_guard import require_orders
            require_orders(self.business_path,[item])
            validate_for_upload(self.business_path, p, configuration, suppliers, cancel=self.cancel)
        deadline = time.monotonic() + self.verification_wait
        while True:
            checkpoint(self.cancel)
            original = {'expected_task_id':record['taskId']} if record.get('taskId') else {}
            self.client.request('purchase.start', purchase_id=p['id'], **original)
            record = self.wait_status('purchase.status', 'purchase_id', p['id'], cancel_action='purchase.pause', notify=notify)
            if record['state'] == 'BOUND':
                return 'BOUND', {'binding': record['binding']} | ({'uploadWarning': record['uploadWarning']} if record.get('uploadWarning') else {})
            error = record.get('error') or {}
            # Only poll a known accepted task. start() then takes the component's
            # observe-only branch; the durable upload flag is never reset.
            remaining = deadline - time.monotonic()
            if original and record.get('uploadAttempted') and not record.get('additionalTaskIds') and self.refresh_reader(error):
                continue
            if (record.get('taskId') and record.get('uploadAttempted') and not record.get('additionalTaskIds')
                    and error.get('code') == 'TASK_PENDING' and remaining > 0):
                self.progress('翱象已受理，等待原采购任务完成；正在继续核对…')
                if self.cancel.wait(min(self.verification_interval, remaining)):
                    raise Cancelled('已停止等待；原受理任务保留，可继续核对采购结果')
                continue
            if error.get('code')=='TASK_PENDING':
                raise ComponentError('IMPORT_TASK_WAIT_EXPIRED','自动核对窗口已结束，原受理号保留',error.get('details'))
            raise ComponentError(error.get('code', 'PURCHASE_NEEDS_REVIEW'), error.get('message', '原采购任务尚未核实成功，不能重传'), error.get('details'))

    def receipt_item(self, item, configuration, suppliers):
        from aoxiang_receipt_scope import PAYMENT_REVIEW, require,formal_receipt_exists
        initial=require(self.business_path,[item])[item['key']]
        guard_item={**item,'basis':{**item['basis'],**initial['head']}}
        id = item['purchase_id']
        current = initial
        last = None
        def observe(r, *, acknowledged=False):
            nonlocal current,last
            if r['scope']['orderId'] != item['order_id'] or r['basis'] != item['basis']:
                raise ValueError('收货任务关联变化，停止采用')
            stamp=(r.get('sequence'),r['state'],acknowledged)
            if r.get('sequence') and last==stamp:
                return
            last=stamp
            from aoxiang_receipt_scope import assess
            current=assess(self.business_path,[guard_item])[item['key']]
            if not current['eligible']:
                self.client.request('receipt.pause',purchase_id=id)
                code = 'RECEIPT_PAYMENT_REVIEW' if current.get('retain_receipt') else 'RECEIPT_SOURCE_RETIRED'
                raise ComponentError(code,current['reason']+'；已请求安全停止，原受理任务及文件保留')
            if r['state'] != 'SYNCED' or acknowledged:
                self.store.observe_schedule(id, r, acknowledgement_verified=acknowledged,
                                            error=r.get('error'), review=r['state'] in ('NEEDS_REVIEW','VOIDED_REVIEW'))
        record = self.client.request('receipt.status', purchase_id=id)
        saved_ready=record.get('state')=='READY'
        observe(record)
        # A prior pass may have ended after the component persisted a partial
        # observation but before the queue received it. Consume that result.
        if (record['state']=='IDLE' and record.get('summary') and item.get('receipt_since') is not None
                and record.get('sequence',0)>item['receipt_since'] and not record.get('active')):
            if current.get('payment_review'):
                raise ReceiptPaymentReview(PAYMENT_REVIEW)
            return 'OBSERVED',{'summary':record['summary']}
        if record['state'] not in ('READY', 'SYNCED', 'VOIDED', 'VOIDED_REVIEW'):
            checkpoint(self.cancel)
            require(self.business_path,[item])
            if not record.get('active'):
                if record.get('sequence') and item.get('item_id') and getattr(self,'receipt_job',None):
                    self.store.update(self.receipt_job,item_id=item['item_id'],oid=item['basis'].get('oid'),
                                      execution_token=self.execution_token,changes={'receipt_since':record['sequence']})
                self.client.request('receipt.start', purchase_id=id)
            record = self.wait_status('receipt.status', 'purchase_id', id, cancel_action='receipt.pause', notify=observe)
        if record['state']=='VOIDED' and formal_receipt_exists(self.business_path,item['basis']):
            record=self.client.request('receipt.host_void_conflict',purchase_id=id,reason='本机已有正式收货记录，平台现已作废；保留原实收，需人工核对后续处理')
            observe(record)
        if record['state']=='VOIDED':return 'VOIDED',{'summary':record.get('summary')}
        if record['state']=='VOIDED_REVIEW':
            issues=(record.get('summary') or {}).get('issues') or []
            raise ComponentError('RECEIPT_VOID_REVIEW',record.get('hostConflict') or '；'.join(i['message'] for i in issues) or '平台已作废，但存在实收或状态冲突；原事实保留，请核对处理')
        if record['state'] in ('READY','SYNCED'):
            index = self.store.folder / 'purchase-packages' / id / '本地任务索引.json'
            receipt = existing_receipt(self.business_path,current['head'],index,record,cancel=self.cancel)
            original = record
            if record['state'] == 'READY':
                if not receipt:
                    if not index.is_file():
                        raise ValueError('原采购付款依据未找到，最终实收保留待核')
                    package = json.loads(index.read_text(encoding='utf-8'))
                    if saved_ready:
                        from aoxiang_receipts import require_saved_reader
                        require_saved_reader(self.client,record,configuration)
                    receipt = synchronize(self.business_path, package, record['manifest'], configuration, suppliers, record=record,
                                          cancel=self.cancel, progress=self.progress)
                checkpoint(self.cancel)
                record = self.client.request('receipt.synced', purchase_id=id,
                                             manifest_sha256=record['manifest']['sha256'], receipt=receipt)
            verify_acknowledgement(record,original,receipt)
            from special_native import remember_ack
            remember_ack(self.business_path,record)
            observe(record,acknowledged=True)
            return 'SYNCED', {'receipt': record.get('hostReceipt'), 'summary': record.get('summary')}
        if record['state'] == 'IDLE':
            if current.get('payment_review'):
                raise ReceiptPaymentReview(PAYMENT_REVIEW)
            return 'OBSERVED', {'summary': record.get('summary')}
        error = record.get('error') or {}
        issues=(record.get('summary') or {}).get('issues') or [{}]
        raise ComponentError(error.get('code') or issues[0].get('code') or 'RECEIPT_NEEDS_REVIEW',
                             error.get('message') or issues[0].get('message') or '实收字段或主子状态未通过，保留原件待核',
                             error.get('details'))

    def run(self, id):
        job = self.store.claim(id)
        self.execution_token=job['execution_token']
        self.receipt_job=id if job['kind']=='receipt' else None
        try:
            if job['kind']=='prepare' and job.get('daily_preview'):
                from preview_read_scope import scope
                from local_purchase_previews import window
                with scope(self.business_path), window(self,job):
                    return self._run_claimed(id,job)
            return self._run_claimed(id,job)
        except Exception as exc:
            if (job['kind']=='prepare' and job.get('daily_preview')
                    and (is_busy(exc) or isinstance(exc,CommitBusy) or
                         getattr(exc,'code',None) in ('COMPONENT_DISCONNECTED','CONNECTION_NOT_ESTABLISHED',
                                                      'COMPONENT_EXITED','WORKER_RESPONSE_UNKNOWN','BROWSER_DISCONNECTED','READ_WORKER_TIMEOUT',
                                                      'IDENTITY_RESPONSE_TIMEOUT','SETUP_STEP_TIMEOUT'))):
                checkpoint(self.cancel)
                deferred=self.store.defer_local_preview(id,self.execution_token,
                    reason='等待翱象连接恢复' if getattr(exc,'code',None) in SESSION_ERRORS else '资料库忙')
                if deferred:
                    return deferred
            raise

    def _run_claimed(self, id, job):
        if job['kind']=='upload' and job.get('verification_only'):
            from aoxiang_upload_pipeline import run_verification
            return run_verification(self,job)
        if job['kind']=='upload' and self.client.request('configuration').get('purchase_pipeline'):
            from aoxiang_upload_pipeline import run_upload
            return run_upload(self,job)
        from deletion_barrier import SourceDeleted
        for identity in [i['item_id'] for i in job['items']]:
            try:current=self.store.get(id)
            except SourceDeleted:return None
            item=next((i for i in current['items'] if i['item_id']==identity),None)
            if item is None:continue
            def update(_identity=identity,_oid=(item.get('head') or item.get('basis') or {}).get('oid'),**kw):
                return self.store.update(id,item_id=_identity,oid=_oid,execution_token=self.execution_token,**kw)
            try:
                if item['state'] in DONE_ITEM:
                    continue
                scope=current.get('dispatch_keys')
                if scope is not None and item['key'] not in scope:continue
                if job['kind']=='receipt' and (item.get('receipt_retry') or {}).get('at',0)>self.store.clock():
                    continue
                checkpoint(self.cancel)
                position = item['position']
                if job.get('backlog_recovery'):
                    schedule=self.store.schedule(item['purchase_id'])
                    if (not schedule or schedule.get('retired') or
                            (schedule.get('automation_paused') and schedule.get('updated_at'))):
                        update(changes={'state':'SKIPPED','error':None})
                        continue
                if job.get('automatic'):
                    schedule = self.store.schedule(item['purchase_id'])
                    if not schedule or schedule.get('automation_paused'):
                        update(changes={'state': 'SKIPPED', 'error': None})
                        continue
                from aoxiang_order_guard import deleted_orders
                if job['kind']=='receipt':
                    from aoxiang_receipt_scope import assess
                    eligibility=assess(self.business_path,[item])[item['key']]
                    if not eligibility['eligible']:
                        if eligibility.get('retain_receipt'):
                            error={'code':'RECEIPT_PAYMENT_REVIEW','message':eligibility['reason']}
                            self.store.observe_schedule(item['purchase_id'],None,error=error,review=True)
                            update(changes={'state':'REVIEW','error':error})
                            continue
                        self.store.observe_schedule(item['purchase_id'],None,error={'code':'RECEIPT_SOURCE_RETIRED','message':eligibility['reason']},review=True)
                        update(changes={'state':'SKIPPED','source_retired':True,'error':{'code':'RECEIPT_SOURCE_RETIRED','message':eligibility['reason']}})
                        continue
                missing=deleted_orders(self.business_path,[item]) if job['kind']!='receipt' else {}
                if missing:
                    basis=item.get('head') or item.get('basis') or {}
                    if not self.store.forget_missing(id,identity,basis.get('oid'),self.execution_token,self.business_path):
                        update(changes={'state':'SKIPPED','error':{'code':'SOURCE_ORDER_DELETED','message':'来源不可用，未派发平台动作'}})
                    continue
                if job['kind']=='prepare' and not item.get('package'):
                    # Local ineligibility needs no browser or template. This is
                    # only a precheck: eligible items still observe the current
                    # login individually and freeze_payment checks again later.
                    try:
                        preflight_payment(self.business_path,item['head'],expected=item.get('expected_payment'),
                                          cancel=self.cancel)
                    except SourceDeleted:
                        continue
                    except Cancelled:
                        update(changes={'state':'PENDING'})
                        raise
                    except Exception as exc:
                        error=item_error(exc)
                        if job.get('daily_preview') and error['code']=='LOCAL_DB_BUSY':
                            raise
                        if error['code'] in SESSION_ERRORS:
                            update(changes={'state':'PENDING','error':error})
                            raise
                        update(changes={'state':'FAILED' if error['code'] in RETRYABLE else 'REVIEW','error':error})
                        continue
                # Read again at each dispatch: a batch never silently adopts stale host mappings.
                from aoxiang_current_login import current_configuration
                configuration = (current_configuration(self.client,self.progress,self.cancel)
                                 if job['kind']=='prepare' and not item.get('package') else self.client.request('configuration'))
                if (job['kind']=='receipt' and configuration.get('needs_store_verification')
                        and configuration.get('receipt_reader_check') and not self.login_checked):
                    self.login_checked=True
                    configuration=current_configuration(self.client,self.progress,self.cancel,original_read=True)
                suppliers = Directory(self.store.folder).suppliers()
                basis = item.get('head') or item.get('basis') or {}
                text = f"{position+1}/{len(job['items'])} · {item.get('display_name') or basis.get('name') or basis.get('number')} · {basis.get('warehouse', '')}"
                self.progress(text)
                update(changes={'state': 'RUNNING', 'error': None}, message=text)
                began=time.monotonic()
                def receipt_metrics():
                    if job['kind']!='receipt':return {}
                    return {'receipt_passes':item.get('receipt_passes',0)+1,
                            'receipt_ms':item.get('receipt_ms',0)+round((time.monotonic()-began)*1000),
                            'receipt_retry':None}
                try:
                    if job['kind'] == 'prepare':
                        state, result = self.prepare_item(job, item, configuration, suppliers)
                    elif job['kind'] == 'upload':
                        from aoxiang_purchase_messages import observation
                        update(changes={'submission_started':True})
                        state, result = self.upload_item(item, configuration, suppliers,
                            notify=lambda r,update_item=update: update_item(changes={'purchase_observation': observation(r)}))
                    else:
                        state, result = self.receipt_item(item, configuration, suppliers)
                    update(changes={'state': state, 'result': result, 'error': None,**receipt_metrics()})
                except SourceDeleted:
                    continue
                except Cancelled:
                    update(changes={'state': 'PENDING'})
                    raise
                except Exception as exc:
                    error = item_error(exc)
                    code = error['code']
                    if job['kind']=='prepare' and job.get('daily_preview') and code=='LOCAL_DB_BUSY':
                        raise
                    if job['kind'] == 'receipt':
                        if code in ('DISPATCH_UNKNOWN','RESPONSE_UNKNOWN'):
                            # Invalidate this session. The next pass must read
                            # the durable receipt before deciding what remains.
                            update(changes={**receipt_metrics(),'state':'PENDING','error':error})
                            raise
                        if self.refresh_reader(error):
                            error={'code':'CONNECTION_LOST','message':'已重新核验登录，沿原采购核对'}
                        code=error['code']
                        retry=continuity.retry(item,error,self.store.clock())
                        self.store.observe_schedule(item['purchase_id'],None,error=error,review=not retry,
                                                    exhausted=not retry and code in continuity.TECHNICAL)
                        update(changes={**receipt_metrics(),'state':'PENDING' if retry else 'REVIEW',
                                        'error':error,'receipt_retry':retry})
                        if retry and code in SESSION_ERRORS:
                            return self.store.update(id,execution_token=self.execution_token,state='QUEUED',
                                                     next_poll_at=retry['at'],message='连接恢复中，保留原采购及已受理任务')
                        continue
                    if code in SESSION_ERRORS:
                        update(changes={'state': 'PENDING', 'error': error})
                        raise
                    if (job['kind']=='prepare' and job.get('daily_preview') and code in RETRYABLE
                            and item.get('prepare_retries',0)<2 and not item.get('submission_started')
                            and not item.get('package') and not self.store.get(id)['items'][position].get('package')):
                        update(changes={'state':'PENDING','error':error,
                                        'prepare_retries':item.get('prepare_retries',0)+1})
                        continue
                    transient=code in (RECEIPT_READ_BACKOFF if job['kind']=='receipt' else RETRYABLE)
                    update(changes={'state': 'FAILED' if transient else 'REVIEW', 'error': error})
            except SourceDeleted:
                continue
        try:current = self.store.get(id)
        except SourceDeleted:return None
        if any(i['state']=='PENDING' for i in current['items']):
            scope=current.get('dispatch_keys')
            if scope is not None and not any(i['state']=='PENDING' and i['key'] in scope for i in current['items']):
                return self.store.update(id,execution_token=self.execution_token,state='PAUSED',message='勾选范围已处理；未勾选项保留，等待另行选择，不自动执行')
            if job.get('daily_preview'):
                return self.store.update(id,execution_token=self.execution_token,state='QUEUED',
                    next_poll_at=self.store.clock()+2,message='实际付款已保存，2 秒后仅重试本批未完成的采购预览')
            if job['kind']=='receipt':
                items=[i for i in current['items'] if scope is None or i['key'] in scope]
                at=min((i.get('receipt_retry') or {}).get('at',0) for i in items if i['state']=='PENDING')
                return self.store.update(id,execution_token=self.execution_token,state='QUEUED',
                                         next_poll_at=at,message=continuity.due_message(items,at))
            return self.store.update(id,execution_token=self.execution_token,state='QUEUED',message='继续处理本批执行范围中新排入的失败重跑项')
        bad = sum(i['state'] in ('FAILED', 'REVIEW') for i in current['items'])
        from aoxiang_workflow_state import summary
        final = {**current, 'state': 'COMPLETED_WITH_ERRORS' if bad else 'READY' if job['kind'] == 'prepare' else 'COMPLETED'}
        return self.store.update(id, execution_token=self.execution_token, state=final['state'], message=summary(final))
