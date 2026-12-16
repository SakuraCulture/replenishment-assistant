"""Read-only projection of a *verified* native purchase. No host or platform writes."""
from decimal import Decimal, InvalidOperation


EXACT = ('known_import_task_and_exact_native_rows', 'operator_confirmed_exact_native_rows')
RETIRED = ('已取消', '已作废', '已关闭', '已终止')


def number(value):
    try:
        v = Decimal(str(value))
        return v if v.is_finite() and v >= 0 else None
    except (InvalidOperation, ValueError, TypeError):
        return None


def items(rows, quantity, amount):
    result = {}
    for row in rows or ():
        sku = row.get('sku')
        n, value = number(row.get('quantity')), number(row.get('amount'))
        if not sku or sku in result or n is None or value is None:
            return {}
        result[sku] = dict(quantity=str(n), amount=str(value), name=row.get('name') or '',
                           unit=row.get('unit') or '')
    if (sum(Decimal(r['quantity']) for r in result.values()) != number(quantity) or
            sum(Decimal(r['amount']) for r in result.values()) != number(amount)):
        return {}
    return result


def native(intent, binding):
    # A list-page proof checks the PO and totals, not its SKU split. An exact
    # native-row binding already verified *each* item against this immutable set.
    if binding.get('method') not in EXACT or binding.get('unitDifferences'):
        return {}
    p = binding.get('manualRevision') or intent
    if p.get('unverifiedUnits'):
        return {}
    return items(p.get('rows'), p.get('totalQuantity'), p.get('totalAmount'))


def active(purchases):
    return [p for p in purchases if p['state'] == 'BOUND' and p.get('number')
            and p.get('status') not in RETIRED and p.get('receipt_state') not in ('VOIDED', 'VOIDED_REVIEW')]


def index(entries, details):
    """Keep SKU maps once per order, outside the per-SKU reference hash."""
    allowed = {}
    for entry in entries:
        current = active(entry['references']['purchases'])
        if len(current) == 1:
            po = current[0]
            lines = details.get(po['purchase_id'])
            if lines:
                allowed[entry['order']] = lines
    return allowed


HEADERS = ['有效分配数量','聚水潭实际商品金额','确认实付数量','实付差异','核实采购数量','核实采购金额','正式实收入库额']


def cells(row):
    purchase = row.get('actual_purchase', {})
    return [row['quantities'].get('allocation') if row['valid'].get('allocation') else None,
            row.get('actual_order_amount') if row.get('actual_order_amount') is not None else '未留存',
            row.get('paid_quantity'), row.get('paid_difference'), number(purchase.get('quantity')),
            number(purchase.get('amount')), row.get('archive_receipt_amount')]
