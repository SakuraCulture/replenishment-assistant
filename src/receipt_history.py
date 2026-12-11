"""Read the original PO receipt after a newer payment supersedes its execution basis."""
from daily_order_rounds import current as published
import lifecycle_store as store


def retained(db, head, payment):
    if not payment:
        return None
    receipt_head = published(db, head, 'receipt')
    if not receipt_head or receipt_head['revision'] != head['revision'] or not receipt_head['floor']:
        return None
    payment_head = published(db, head, 'payment')
    if not payment_head or (payment_head['revision'], payment_head['version'], payment_head['ref']) != (
            head['revision'], payment['version'], payment['digest']):
        return None
    row = store.version_row(db, head, 'receipt')
    if not row or row[0] > receipt_head['floor']:
        return None
    allocation = store.allocation_round(db, head, 'receipt')
    if allocation and row[0] <= allocation[2]:
        return None

    document = store.decode(row)
    payload = document['payload']
    basis = payload.get('basis', {})
    original = basis.get('dependencies', {}).get('payment')
    if (payload.get('pending') or not basis.get('payment_only') or not basis.get('ready')
            or basis.get('signed_digest') != head['digest']
            or not original or not 0 < original['version'] < payment['version']):
        return None
    paid = store.version_row(db, head, 'payment', original['version'])
    if not paid or paid[2] != original['digest']:
        return None

    rows = payload.get('raw_rows', ())
    manual = payload.get('aoxiang_manual_receipt')
    native = rows[0].get('aoxiang_receipt') if rows else None
    purchase = manual or native or {}
    number = purchase.get('order_id')
    purchase_id = purchase.get('purchase_id')
    if not number or not purchase_id or not rows:
        return None
    if any(row.get('document_number') != number for row in rows):
        return None
    if not manual and any(row.get('adapter') != 'aoxiang_actual_receipt' or row.get('aoxiang_receipt') != native
                          for row in rows):
        return None
    reference = {
        'version': document['version'], 'number': number, 'purchase_id': purchase_id,
        'payment_version': original['version'], 'current_payment_version': payment['version'],
    }
    return document, reference


def note(reference):
    return (f"原采购 {reference['number']} · 实收 V{reference['version']:03d} 已归档，"
            f"付款 V{reference['current_payment_version']:03d} 待与原采购核对")
