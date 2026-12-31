"""Freeze confirmed payment facts for AX procurement. Never writes lifecycle or model tables."""
import copy
import hashlib
from contextlib import closing, nullcontext
from decimal import Decimal

import order_lifecycle as lifecycle
from order_keys import document_version
import purchases
from purchase_io import code, number
from runtime_support import checkpoint
from aoxiang_jobs import encoded
from aoxiang_purchase_pricing import POLICY, priced_row
from aoxiang_payment_preflight import (PaymentPreparationError, preflight_payment, payment_authorization,
                                       require_payment, require_selected_payment)


def fingerprint(plan):
    return hashlib.sha256(encoded({k: v for k, v in plan.items() if k != 'fingerprint'}).encode()).hexdigest()


def freeze_payment(path, head, configuration, suppliers, *, expected_payment=None, cancel=None):
    checkpoint(cancel)
    if not configuration.get('configured') or not configuration.get('enabled'):
        raise ValueError('请先核验翱象商家与门店')
    if head['revision'] != head['current_revision']:
        raise ValueError('只能以当前有效签发对应的已确认付款单生成采购文件')
    targets = [v for v in configuration['targets'] if v['buyerWarehouseCode'] == head['store']]
    if len(targets) != 1:
        raise ValueError('付款单门店编码未对应唯一已核验翱象门店，不按名称猜测')
    supplier = suppliers.get(head['warehouse'])
    if not isinstance(supplier, str) or not supplier or supplier != supplier.strip():
        raise ValueError('缺少本仓供应商编码或编码含首尾空格')
    code(supplier)
    from work_repository import read_connection
    with closing(read_connection(path,timeout=10)) as db:
        db.execute('BEGIN')
        purchases.validate_head(db, head)
        payment = lifecycle.current(db, head, 'payment')
        authorization = payment_authorization(db, head, payment)
        require_payment(head, payment, require_quantity=True, cancel=cancel)
        require_selected_payment(head, payment, expected_payment, authorization)
        rows, omitted = [], []
        seen = set()
        for index, row in enumerate(payment['payload']['rows']):
            checkpoint(cancel)
            if row.get('quantity_origin') == 'missing':
                continue
            sku = code(row['sku'])
            if sku in seen:
                raise ValueError('已确认付款快照存在重复商品编码：' + sku)
            seen.add(sku)
            qty = number(row['base_quantity'])
            amount = number(row['amount'], optional=True)
            if Decimal(qty) == 0:
                if amount is not None and Decimal(amount) != 0:
                    raise ValueError('付款数量为0但金额不为0，采购依据待核：' + sku)
                omitted.append({'index': index, 'sku': sku, 'quantity': qty, 'amount': amount, 'reason': row.get('quantity_origin')})
                continue
            if amount is None:
                raise ValueError('正数付款数量缺少商品金额，不能改用最新价格：' + sku)
            if row.get('currency', '') not in ('', 'CNY', '人民币', 'RMB'):
                raise ValueError('采购模板按元计价，付款币种需核对，不自动换汇：' + sku)
            rows.append({'index': index, 'sku': sku, 'name': row.get('name') or '', 'quantity': qty,
                         **priced_row(qty, amount), 'currency': row.get('currency', ''),
                         'source_quantity': row.get('quantity'), 'source_unit': row.get('unit'),
                         'source_factor': row.get('factor'), 'document_number': row.get('document_number'),
                         'sources': copy.deepcopy(row.get('sources', []))})
        if not rows:
            raise ValueError('此付款单没有正数付款数量，无需创建采购单')
        plan = {'schema': 1, 'operation': 'aoxiang.purchase.prepare',
                'head': {k: copy.deepcopy(head[k]) for k in ['oid', 'day', 'store', 'name', 'warehouse', 'number',
                          'revision', 'current_revision', 'digest', 'visibility_token']},
                'account_binding': copy.deepcopy(configuration['account_binding']),
                'store_mapping_version': configuration['store_mapping_version'],
                'platform_store': copy.deepcopy(targets[0]), 'supplier_code': supplier,
                'payment': payment, 'rows': rows, 'omitted': omitted,
                'total_quantity': str(sum((Decimal(r['quantity']) for r in rows), Decimal(0))),
                'total_amount': str(sum((Decimal(r['amount']) for r in rows), Decimal(0))),
                'quantity_basis': 'confirmed_base_quantity_no_additional_conversion',
                'price_basis': POLICY,
                'payment_total_amount': str(sum((Decimal(r['payment_amount']) for r in rows), Decimal(0))),
                'rounding_delta': str(sum((Decimal(r['rounding_delta']) for r in rows), Decimal(0))),
                'create_external_order': False, 'post_creation_state': '待提交'}
        from special_native import merge_purchase
        merge_purchase(db,plan)
        from store_consumables import require_document
        require_document(db, head, (row['sku'] for row in plan['rows']))
    if authorization is not None:
        plan['cancellation_review'] = authorization
    plan['fingerprint'] = fingerprint(plan)
    return plan


def validate_original_context(db, plan, configuration, suppliers, *, cancel=None, historical=False):
    checkpoint(cancel)
    if fingerprint(plan) != plan['fingerprint']:
        raise ValueError('采购预览内容变化，请重新生成')
    if historical:
        # The immutable plan identifies the order. The current login is only
        # the reader. Its global catalogue and today's supplier are not facts
        # about an order that was already placed.
        current = configuration.get('account_binding') or {}
        original = plan.get('account_binding') or {}
        store = plan['head']['store']
        if not (configuration.get('enabled') or configuration.get('history_reader_verified')) or not current.get('account_id'):
            raise ValueError('请切换到有原采购单查询权限的翱象账号，保留原任务')
        if not original.get('merchant_code') or current.get('merchant_code') != original['merchant_code']:
            raise ValueError('当前翱象业务主体与原采购单不同，请切换到原商家有权限的账号')
        if (not store or (plan.get('platform_store') or {}).get('buyerWarehouseCode') != store
                or not plan.get('supplier_code') or
                sum(t.get('buyerWarehouseCode') == store for t in configuration.get('targets', ())) > 1):
            raise ValueError('原采购门店编码或供应商依据缺失、冲突，请核对原单')
    elif (not configuration.get('enabled') or configuration['account_binding'] != plan['account_binding']
            or configuration['store_mapping_version'] != plan['store_mapping_version']
            or suppliers.get(plan['head']['warehouse']) != plan['supplier_code']):
        raise ValueError('翱象身份、门店绑定或供应商配置已变化，请重新核对')
    purchases.validate_head(db, plan['head'])


def validate_basis(path, plan, configuration, suppliers, *, cancel=None, _db=None, for_binding=False):
    with (closing(purchases.connect(path)) if _db is None else nullcontext(_db)) as db:
        if _db is None:db.execute('BEGIN')
        validate_original_context(db, plan, configuration, suppliers, cancel=cancel, historical=for_binding)
        if not for_binding:
            from store_consumables import require_document
            require_document(db, plan['head'], (row['sku'] for row in plan['rows']))
        if plan.get('opening_group') and not for_binding:
            from special_native import validate_group
            g=plan['opening_group']
            validate_group(db,plan,g['id'],g['sha'])
        current = lifecycle.current(db, plan['head'], 'payment')
        if not for_binding and payment_authorization(db,plan['head'],current) != plan.get('cancellation_review'):
            raise ValueError('原单取消后的付款核对依据已变化，请重新生成采购预览')
        if not current or document_version(current) != document_version(plan['payment']):
            raise ValueError('付款单已更新，请重新预览，不能上传旧付款数量')
        require_payment(plan['head'], current, require_quantity=True, cancel=cancel)
    return True
