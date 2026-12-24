"""Daily review only. Keep store-SKU exclusions in the existing final edit snapshot."""
import admission
import result_semantics as sem
from store_consumables import GROUP, is_row

MANUAL = 'batch_skip'
MEDICAL = 'medical_skip'
REFUSED = 'store_refusal'
DISABLED = 'purchase_block'
VIEWS = (MANUAL, MEDICAL, REFUSED, GROUP, DISABLED, 'excluded', 'admission')
TITLES = {MANUAL:'本批手动排除', MEDICAL:'已排除二类医疗', REFUSED:'门店拒补', DISABLED:'禁采及禁用'}


def tags(row):
    """None = missing column, empty tuple = known untagged item."""
    meta = row.get('_meta') or {}
    proof = meta.get('admission') or {}
    if not meta.get('product_tags_known', proof.get('tag_field_known', False)):
        return None
    return tuple(admission.tags(meta.get('product_tags', proof.get('tags_raw'))))


def tag_choices(row):
    values = tags(row)
    return (None,) if values is None else values or ('',)


def tag_text(values):
    return '标签资料缺失' if values is None else '、'.join(values) or '无标签'


def medical(row):
    meta = row.get('_meta') or {}
    return bool((meta.get('admission') or {}).get('requires_medical') or meta.get('medical_sources')
                or any('二类医疗' in v for v in tags(row) or ()))


def groups(row, manual):
    if is_row(row):
        return frozenset({GROUP})
    reasons = sem.exclusion_reason(row)
    if not reasons and not manual:
        return frozenset()
    result = {'excluded'}
    if manual:
        result.add(MANUAL)
    if medical(row):
        result.add(MEDICAL)
    meta = row.get('_meta') or {}
    admission_reasons = (meta.get('admission') or {}).get('reasons', ())
    if admission_reasons:
        result.add('admission')
    if any(r.startswith('门店拒收') for r in admission_reasons):
        result.add(REFUSED)
    if (str(row.get('S') or '').strip() == '禁用'
            or str(meta.get('export_status') or '').strip() in ('停采','禁采')
            or '补货建议禁采' in admission_reasons):
        result.add(DISABLED)
    return frozenset(result)


def read_sheet(path, *, progress, cancel):
    from pathlib import Path
    import input_adapter as adapter
    from runtime_support import checkpoint
    from openpyxl import load_workbook
    path = Path(path)
    checksum = adapter.digest(path)
    progress('核对本批不补清单')
    book = load_workbook(path, read_only=True, data_only=False)
    try:
        if len(book.worksheets) != 1:
            raise ValueError('请使用一张工作表，第一行填写商品编码，可选门店编码')
        rows = book.worksheets[0].iter_rows()
        header = [str(c.value or '').strip() for c in next(rows, ())]
        if header.count('商品编码') != 1 or header.count('门店编码') > 1:
            raise ValueError('首行须有唯一的商品编码列，可附门店编码列')
        has_store = '门店编码' in header
        if not has_store and any('店' in v for v in header):
            raise ValueError('检测到门店列，请用门店编码明确范围')
        def code(row, title):
            cell = row[header.index(title)]
            value, error = adapter.identifier(cell.value)
            if error or cell.data_type in ('e', 'f') or not value or value != value.strip():
                raise ValueError(f'第{line}行{title}无效，请使用文本编码')
            return value
        pairs = set()
        for line, row in enumerate(rows, 2):
            checkpoint(cancel)
            if any(c.value is not None for c in row):
                pairs.add((code(row, '门店编码') if has_store else None, code(row, '商品编码')))
        if not pairs or checksum != adapter.digest(path):
            raise ValueError('清单为空或读取过程中发生变化')
        return pairs, checksum
    finally:
        book.close()
