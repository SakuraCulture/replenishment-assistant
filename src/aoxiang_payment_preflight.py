"""Read-only local payment eligibility before browser work; never confirms facts."""
import sqlite3
from decimal import Decimal
from contextlib import closing
from pathlib import Path

import order_lifecycle as lifecycle
import purchases
from runtime_support import checkpoint
from lifecycle_rules import basis_token as _token
from purchase_io import code, number


class PaymentPreparationError(ValueError):
    def __init__(self, code, message, details):
        super().__init__(message)
        self.code, self.details = code, details


def provided_rows(payment):
    # Comparison-only rows are produced from the upstream order, not the payment source.
    return (row for row in payment['payload']['rows'] if row.get('quantity_origin') != 'missing')


def payment_row_status(payment, cancel=None):
    """Status of the saved actual payment rows, independent of demand comparisons."""
    audit = payment.get('payment_projection') or {}
    if audit.get('held'):
        return 'PAYMENT_PENDING', audit['reason']
    positive = False
    seen = set()
    for row in provided_rows(payment):
        checkpoint(cancel)
        sku = row.get('sku', '')
        if row.get('quantity_origin') == 'blank' or row.get('base_quantity') in (None, ''):
            return 'PAYMENT_PENDING', f'付款明细商品 {sku} 的实付数量待核，请重新核对付款单。'
        try:
            sku = code(sku)
            quantity = Decimal(number(row['base_quantity']))
            amount = number(row.get('amount'), optional=True)
        except ValueError as exc:
            return 'PAYMENT_PENDING', f'付款明细商品 {sku}：{exc}'
        if sku in seen:
            return 'PAYMENT_PENDING', f'付款明细有重复商品编码 {sku}，请核对本次付款单。'
        seen.add(sku)
        if not quantity and amount is not None and Decimal(amount) != 0:
            return 'PAYMENT_PENDING', f'商品 {sku} 的付款数量为0但金额不为0，请核对本次付款单。'
        if quantity:
            if amount is None:
                return 'PAYMENT_PENDING', f'商品 {sku} 缺少实付金额，请核对本次付款单。'
            if row.get('currency', '') not in ('', 'CNY', '人民币', 'RMB'):
                return 'PAYMENT_PENDING', f'商品 {sku} 的实付币种待核，采购模板按人民币计价。'
            positive = True
    if not positive:
        return 'PAYMENT_ZERO_QUANTITY', '正式付款数量为零，无需生成采购预览。'
    return '', ''


def require_payment(head, payment, *, flow_version=None, require_quantity=False, cancel=None):
    identity = {k: head[k] for k in ('oid', 'revision', 'warehouse', 'number')}
    details = {'head': identity, 'payment': _token(payment), 'flow_version': flow_version}
    prefix = head['number'] + '：'
    if not payment:
        raise PaymentPreparationError('PAYMENT_MISSING', prefix + '尚无已确认付款单，请从付款核对导入并确认本单。', details)
    problem, message = payment_row_status(payment, cancel)
    if problem and (problem != 'PAYMENT_ZERO_QUANTITY' or require_quantity):
        raise PaymentPreparationError(problem, prefix + message, details)
    return payment


def payment_authorization(db, head, payment):
    from jst_cancellation import payment_state
    reason, evidence = payment_state(db,head,payment)
    if reason:
        raise PaymentPreparationError('PAYMENT_CANCEL_REVIEW', head['number']+'：'+reason,
                                      {'payment':_token(payment)})
    return evidence


def require_selected_payment(head, payment, expected, authorization=None):
    token = _token(payment)
    if expected is not None and (any(token[k] != expected.get(k) for k in ('version','digest')) or
                                 ('cancellation_review' in expected and expected['cancellation_review'] != authorization)):
        raise PaymentPreparationError(
            'PAYMENT_SELECTION_CHANGED', head['number'] + '：已选付款版本已变化，请刷新并重新选择采购范围。',
            {'expected': expected, 'current': token})


def preflight_payment(path, head, *, expected=None, require_quantity=False, cancel=None, db=None):
    """Read current local facts only; a success is not a durable upload permit."""
    checkpoint(cancel)
    if db is None:
        # mode=ro also prevents a wrong/missing path from creating a fresh DB.
        uri = Path(path).resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=10)) as connection:
            connection.execute("BEGIN")
            return preflight_payment(path, head, expected=expected, require_quantity=require_quantity,
                                     cancel=cancel, db=connection)
    if head["revision"] != head["current_revision"]:
        raise ValueError("只能以当前有效签发对应的已确认付款单生成采购文件")
    purchases.validate_head(db, head)
    flow_version = 2 if lifecycle.flow.required(db, head) else 1
    payment = lifecycle.current(db, head, 'payment')
    authorization = payment_authorization(db, head, payment)
    require_payment(head, payment, flow_version=flow_version, require_quantity=require_quantity, cancel=cancel)
    require_selected_payment(head, payment, expected, authorization)
    checkpoint(cancel)
    token = _token(payment)
    if authorization is not None:
        token['cancellation_review'] = authorization
    return {"head": {k: head[k] for k in ("oid", "revision", "warehouse", "number")},
            "payment": token, "flow_version": flow_version}
