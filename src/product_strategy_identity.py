"""Exact product codes for existing store and warehouse data."""
from collections import defaultdict
import re

def codes(value):
    if not isinstance(value, str) and value is not None:
        from input_adapter import identifier
        exact, error = identifier(value)
        return {exact} if not error and exact else set()
    return {part.strip() for part in re.split(r'[,，;；\n]', str(value or '')) if part.strip()}


def warehouse_refs(row):
    barcodes = sorted(codes(row.get('商品条码')) | codes(row.get('条码')))
    unit = str(row.get('库存单位') or row.get('基础单位') or row.get('商品单位') or '').strip()
    return {**({'barcodes': barcodes} if barcodes else {}), **({'unit': unit} if unit else {})}


def conflicts(loaded, store, wanted, route=None):
    """Use observations from this input only; barcode matches never merge codes."""
    if not wanted:
        return {}
    refs = defaultdict(dict)
    barcodes = defaultdict(set)
    for wh, pairs in (loaded.get('warehouse_rows') or {'资料': loaded['normalized']}).items():
        if route and wh not in (route.get('primary'), route.get('secondary')):
            continue
        for row, meta in pairs:
            if row['B'] != store:
                continue
            sku = row['E']
            catalog = meta.get('product_identity', {})
            for barcode in codes(row.get('F')) | set(catalog.get('barcodes', ())):
                barcodes[barcode].add(sku)
            if sku in wanted and catalog and row.get('_source') == '资料匹配':
                refs[sku][wh] = catalog
    issues = {}
    for skus in barcodes.values():
        if len(skus) > 1:
            issues.update(dict.fromkeys(skus & wanted, '同一条码对应多个商品编码，跨仓身份待核'))
    for sku, related in refs.items():
        units = {v['unit'] for v in related.values() if v.get('unit')}
        distinct = [set(v['barcodes']) for v in related.values() if v.get('barcodes')]
        if len(units) > 1 or len(distinct) > 1 and not set.intersection(*distinct):
            issues[sku] = '同一商品编码的仓资料库存单位或条码冲突，跨仓身份待核'
    return issues
