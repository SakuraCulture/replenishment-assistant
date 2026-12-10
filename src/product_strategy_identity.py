"""Exact SKU identity and optional inventory unit labels."""
import re

WAREHOUSE_UNIT_FIELDS = ('库存单位', '基础单位', '商品单位')
SKU_UNIT = 'SKU单位'
UNNAMED_UNITS = frozenset(('', '-', '--', '—', '/', '未知', '未提供', '未标注', '待核', SKU_UNIT))


def unit_name(value):
    name = str(value or '').strip()
    return '' if name in UNNAMED_UNITS else name


def unit_names(values):
    return {name for value in values if (name := unit_name(value))}


def unit_label(names):
    return '单位待核' if len(names) > 1 else next(iter(names), SKU_UNIT)


def row_units(row):
    identity = (row.get('_meta') or {}).get('product_identity') or {}
    return unit_names((row.get('G'), identity.get('unit')))


def codes(value):
    if not isinstance(value, str) and value is not None:
        from input_adapter import identifier
        exact, error = identifier(value)
        return {exact} if not error and exact else set()
    return {part.strip() for part in re.split(r'[,，;；\n]', str(value or '')) if part.strip()}


def warehouse_refs(row):
    barcodes = sorted(codes(row.get('商品条码')) | codes(row.get('条码')))
    unit = next((name for field in WAREHOUSE_UNIT_FIELDS if (name := unit_name(row.get(field)))), '')
    return {**({'barcodes': barcodes} if barcodes else {}), **({'unit': unit} if unit else {})}
