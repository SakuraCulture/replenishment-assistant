"""Local purchase packages. Original payment and all replenishment tables are read-only here."""
from io_stages import timed
import copy
import json
import os
import uuid
from contextlib import closing
from decimal import Decimal
from pathlib import Path

from aoxiang_jobs import encoded
from aoxiang_directory import file_hash
from aoxiang_purchase import freeze_payment, validate_basis
from aoxiang_purchase_excel import generate
from runtime_support import checkpoint
from aoxiang_purchase_pricing import POLICY


def _write_new(path, value):
    with Path(path).open('x', encoding='utf-8', newline='\n') as stream:
        stream.write(encoded(value) + '\n')
        stream.flush()
        os.fsync(stream.fileno())


def prepared_plan(path,head,configuration,suppliers,expected_payment,cancel):
    plan = freeze_payment(path, head, configuration, suppliers, expected_payment=expected_payment, cancel=cancel)
    plan['admission']=check_admission(path,plan)
    from aoxiang_purchase import fingerprint
    plan['fingerprint']=fingerprint(plan)
    return plan


@timed
def prepare(path, head, configuration, suppliers, receipt, directory, contract_path, *,
            expected_payment=None, cancel=None, progress=lambda _: None, _prepared=None):
    import deletion_barrier
    command_id='purchase-'+uuid.uuid4().hex if _prepared is None else _prepared[0]
    if command_id!='purchase-'+uuid.UUID(command_id.removeprefix('purchase-')).hex:
        raise ValueError('本地预览编号无效')
    deletion_barrier.register_package(path,head['oid'],command_id,head.get('warehouse'))
    try:return _prepare(path,head,configuration,suppliers,receipt,directory,contract_path,command_id,
                        expected_payment=expected_payment,cancel=cancel,progress=progress,prepared=_prepared)
    finally:deletion_barrier.package_finished(path,head['oid'],command_id,head.get('warehouse'))

def _prepare(path, head, configuration, suppliers, receipt, directory, contract_path, command_id, *,
             expected_payment=None, cancel=None, progress=lambda _: None, prepared=None):
    if prepared is None:
        plan=prepared_plan(path,head,configuration,suppliers,expected_payment,cancel)
        rendered=None
    else:
        from aoxiang_payment_preflight import require_selected_payment
        ident,plan,rendered=prepared
        targets=[x for x in configuration.get('targets',[]) if x['buyerWarehouseCode']==head['store']]
        if (ident!=command_id or not configuration.get('configured') or not configuration.get('enabled')
                or configuration['account_binding']!=plan['account_binding']
                or configuration['store_mapping_version']!=plan['store_mapping_version']
                or targets!=[plan['platform_store']] or suppliers.get(head['warehouse'])!=plan['supplier_code']
                or any(head.get(k)!=value for k,value in plan['head'].items())
                or check_admission(path,plan)!=plan['admission']):
            raise ValueError('采购预制时账号、准入或原单已变化，请核对后再生成预览')
        require_selected_payment(head,plan['payment'],expected_payment,plan.get('cancellation_review'))
    target = Path(directory) / command_id
    target.mkdir(parents=True, exist_ok=False)
    marker = 'AX_CREATE:' + command_id
    note = marker + ' 本地单:' + plan['head']['number']
    generated = generate(plan, receipt, contract_path, target / '采购上传.xlsx', cancel=cancel, progress=progress, note=note,
                         **({'_rendered':rendered} if rendered is not None else {}))
    checkpoint(cancel)
    # The component keeps a separate durable intent before any upload, not just this marker.
    intent = {'schema': 1, 'operation': 'purchase.create', 'id': command_id,
              'identity': {'accountId': plan['account_binding']['account_id'], 'merchantCode': plan['account_binding']['merchant_code']},
              'mappingVersion': plan['store_mapping_version'],
              'basis': {'number': plan['head']['number'], 'warehouse': plan['head']['warehouse'], 'store': plan['head']['store'],
                        'oid':plan['head']['oid'],'revision':plan['head']['revision'],'signedDigest':plan['head']['digest'],'visibilityToken':plan['head']['visibility_token'],
                        'planFingerprint': plan['fingerprint'], 'paymentVersion': plan['payment']['version'], 'paymentDigest': plan['payment']['digest']},
              'target': copy.deepcopy(plan['platform_store']), 'supplierCode': plan['supplier_code'],
              'marker': marker, 'note': note, 'createExternalOrder': False, 'postCreationState': '待提交',
              'file': {'path': generated['file'], 'sha256': generated['sha256'], 'bytes': generated['bytes']},
              'template': {'recordFile': receipt['recordFile'], 'sha256': receipt['sha256'], 'attemptId': receipt['attemptId']},
              'rows': [{k: format(Decimal(r[k]), 'f') if k in ('quantity', 'amount') else r[k] for k in ('sku', 'name', 'quantity', 'amount')} for r in plan['rows']],
              'totalQuantity': format(Decimal(plan['total_quantity']), 'f'), 'totalAmount': format(Decimal(plan['total_amount']), 'f')}
    if plan.get('price_basis') == POLICY:
        intent.update(pricePolicy=POLICY, paymentTotalAmount=plan['payment_total_amount'], roundingDelta=plan['rounding_delta'])
        for output, row in zip(intent['rows'], plan['rows']):
            output.update(unitPrice=row['unit_price'], paymentAmount=row['payment_amount'], roundingDelta=row['rounding_delta'])
    if plan.get('opening_group'):
        intent['openingGroup']={k:plan['opening_group'][k] for k in ('id','sha','version')}
    validate_basis(path, plan, configuration, suppliers, cancel=cancel)
    _write_new(target / '付款采购依据.json', plan)
    _write_new(target / '采购文件核验.json', generated)
    _write_new(target / '采购任务.json', intent)
    return {'id': command_id, 'package_file': str((target / '采购任务.json').resolve()),
            'package_sha256': file_hash(target / '采购任务.json'), 'plan_file': str((target / '付款采购依据.json').resolve()),
            'plan_sha256': file_hash(target / '付款采购依据.json'), 'file': generated, 'intent': intent}


def validate_for_upload(path, package, configuration, suppliers, *, cancel=None, for_binding=False, for_manual=False):
    """Called by the host immediately before dispatch. No automatic resends on timeout."""
    checkpoint(cancel)
    for field in ('package', 'plan'):
        if file_hash(package[field + '_file']) != package[field + '_sha256']:
            raise ValueError('采购冻结依据已发生变化，请核对，不能上传')
    intent = json.loads(Path(package['package_file']).read_text(encoding='utf-8'))
    plan = json.loads(Path(package['plan_file']).read_text(encoding='utf-8'))
    if not for_binding and (plan.get('price_basis') != POLICY or intent.get('pricePolicy') != POLICY):
        raise ValueError('旧预览未按两位采购单价生成；未上传任务请取消原预览后重新生成，已上传任务只继续原任务核对')
    if intent['id'] != package['id'] or intent['basis']['planFingerprint'] != plan['fingerprint']:
        raise ValueError('采购任务和付款依据关联不符')
    if file_hash(intent['file']['path']) != intent['file']['sha256']:
        raise ValueError('采购上传文件已变化')
    def validate(db=None):
        validate_basis(path, plan, configuration, suppliers, cancel=cancel, _db=db, for_binding=for_binding)
        if for_binding:
            return None  # Admission protects new dispatch, not looking up an existing order.
        current_admission=check_admission(path,plan,db=db)
        if plan.get('admission') is not None and current_admission!=plan['admission']:
            raise ValueError('采购准入依据已变化，请重新核对采购预览；未重新上传')
        return current_admission
    if for_manual:
        from purchase_dispatch import facts, _hash
        from work_repository import read_connection
        with closing(read_connection(path)) as db:
            db.execute('BEGIN')
            if for_binding:
                from aoxiang_purchase import validate_original_context
                validate_original_context(db, plan, configuration, suppliers, cancel=cancel, historical=True)
            else:
                validate(db)
            return _hash(encoded(facts(db,intent['basis'],payment_only=True)))
    if for_binding:validate()
    else:
        from purchase_dispatch import authorize
        authorize(path,intent,validate,cancel=cancel)
    return True

def check_admission(path,plan,*,db=None):
    from admission import execution_evidence
    from store_links import require
    from work_repository import read_connection
    if db is None:
        with closing(read_connection(path)) as reader:
            require(reader,[plan['head']['store']])
    else:
        require(db,[plan['head']['store']])
    evidence=execution_evidence(path,plan['head']['store'],plan['head']['warehouse'],[r['sku'] for r in plan['rows']],db=db)
    blocked=[sku+'：'+'；'.join(a['reasons']) for sku,a in evidence['items'].items() if a['reasons']]
    if blocked:raise ValueError('采购准入未通过，原付款事实保留：\n'+'\n'.join(blocked))
    return evidence


def inspect_basis(path, package, configuration, suppliers):
    """Read-only UI assessment. Dispatch/save still repeat their original checks.

    Check the frozen business basis, not the possibly removed upload workbook.
    Call from the existing background worker, once per selected record/refresh.
    """
    try:
        if not package or not Path(path).is_file():
            raise ValueError('原采购付款依据未找到，无法确认是否仍有效')
        plan_file = Path(package['plan_file'])
        if file_hash(plan_file) != package['plan_sha256']:
            raise ValueError('原采购付款依据文件已变化，不能作为有效依据')
        plan = json.loads(plan_file.read_text(encoding='utf-8'))
        validate_basis(path, plan, configuration, suppliers)
    except ValueError as exc:
        reason = str(exc)
    except (KeyError, TypeError, OSError):
        reason = '原采购付款依据缺失、字段不完整或无法读取'
    except Exception:
        import logging
        logging.exception('读取翱象采购依据状态失败')
        reason = '当前无法完成依据核对，请保留原记录并检查日志'
    else:
        return {'valid':True, 'message':'采购依据已核对：与当前已确认付款一致（本次打开或刷新时）。'}
    return {'valid':False, 'message':'采购依据待核：'+reason+'。原采购记录保留，不会自动改量或重建；请先核对变更。'}
