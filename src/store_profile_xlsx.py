"""Profile maintenance workbook and static store-scope exports."""
from collections import Counter
from contextlib import closing
from datetime import datetime
from pathlib import Path
from uuid import uuid4

import openpyxl

from export_files import publish_new
from purchase_io import code as store_code
from runtime_support import checkpoint
from store_profiles import FIELDS, WORKBOOK_FIELDS, missing, quota, text
from work_repository import now
from xlsx_exports import stream_book, write_table


PROFILE_SHEET = '门店档案'
CODE, TEMPLATE, TEMPLATE_ID, TEMPLATE_VERSION = '门店编码', '参考门店模板', '模板编号', '引用模板版本'
CLEAR = '【清空】'
COLUMNS = tuple((heading, key) for key, heading in WORKBOOK_FIELDS.items() if key != 'template')
HEADERS = (CODE, *(heading for heading, _ in COLUMNS), TEMPLATE, TEMPLATE_ID, TEMPLATE_VERSION)
EVIDENCE = ('模板参考SKU数', '档案状态', '缺失字段', '档案版本', '生效时间', '维护人员', '更新时间')


def _link(cells, code, snapshot):
    if CLEAR in (cells.get(TEMPLATE), cells.get(TEMPLATE_ID)):
        return None
    ident = text(cells.get(TEMPLATE_ID))
    name = text(cells.get(TEMPLATE))
    current = snapshot['templates']
    if ident:
        choice = current.get(ident)
    elif name:
        choice = next((item for item in current.values()
                       if item['name'].casefold() == name.casefold()), None)
    else:
        previous = snapshot['profiles'].get(code, {}).get('template')
        choice = current.get(previous['id']) if previous else None
    if not choice:
        raise ValueError('请填写已有模板名称或模板编号')
    version = quota(cells.get(TEMPLATE_VERSION))
    version = choice['revision'] if version is None else version
    found = snapshot['template_versions'].get((choice['id'], version))
    if not found or name and name.casefold() != found['name'].casefold():
        raise ValueError('模板名称、编号或版本不匹配')
    return {'id': choice['id'], 'revision': version}


def read_edits(path, snapshot, progress=lambda _: None, cancel=None):
    edits, errors = [], []
    codes = Counter()
    with closing(openpyxl.load_workbook(path, read_only=True, keep_links=False)) as book:
        if PROFILE_SHEET not in book:
            raise ValueError(f'请使用「{PROFILE_SHEET}」工作表')
        sheet = book[PROFILE_SHEET]
        sheet.reset_dimensions()
        rows = sheet.iter_rows()
        headers = [str(cell.value).strip() for cell in next(rows, ())]
        known = [item for item in headers if item in HEADERS]
        if CODE not in known or len(known) < 2 or len(known) != len(set(known)):
            raise ValueError('表头要有唯一的门店编码和可维护字段')
        indexes = [(pos, name) for pos, name in enumerate(headers) if name in known]
        for number, row in enumerate(rows, 2):
            checkpoint(cancel)
            fields = {name: row[pos] for pos, name in indexes if pos < len(row)}
            values = {name: cell.value for name, cell in fields.items()
                      if cell.value is not None and (not isinstance(cell.value, str) or cell.value.strip())}
            if not values:
                continue
            code = ''
            try:
                code = store_code(values.get(CODE))
                codes[code] += 1
                if any(fields[name].data_type == 'f' for name in values):
                    raise ValueError('档案字段请填写值')
                if any(fields[name].data_type == 'e' for name in values):
                    raise ValueError('档案字段包含 Excel 错误值')
                patch = {}
                for heading, key in COLUMNS:
                    if heading not in values:
                        continue
                    value = values[heading]
                    if value == CLEAR:
                        patch[key] = None
                    elif key == 'opened' and isinstance(value, datetime):
                        patch[key] = value.date().isoformat()
                    else:
                        patch[key] = value
                if any(name in values for name in (TEMPLATE, TEMPLATE_ID, TEMPLATE_VERSION)):
                    patch['template'] = _link(values, code, snapshot)
                edits.append({'code': code, 'values': patch, 'row': number})
            except ValueError as exc:
                errors.append({'code': code, 'row': number, 'reason': str(exc)})
    unique = []
    for edit in edits:
        if codes[edit['code']] == 1:
            unique.append(edit)
        else:
            errors.append({'row': edit['row'], 'code': edit['code'],
                           'reason': '门店编码在原表重复'})
    return unique, sorted(errors, key=lambda item: item['row'])


def _fields(profile):
    link = profile['template'] or {}
    return [profile['code'], *(profile[key] for _, key in COLUMNS),
            link.get('name'), link.get('id'), link.get('revision'), link.get('reference'),
            '待完善' if missing(profile) else '档案完整',
            '、'.join(FIELDS[k] for k in missing(profile)), profile['revision'],
            profile['effective'], profile['operator'], profile['saved']]


def write(path, profiles, filters=None, progress=lambda _: None, cancel=None):
    """Save a maintenance workbook or an exact static scope and its filter evidence."""
    target = Path(path).resolve()
    if target.suffix.lower() != '.xlsx' or target.exists():
        raise ValueError('请选择一个尚不存在的 .xlsx 文件')
    checkpoint(cancel)
    temp = target.with_name('.门店-' + uuid4().hex + '.xlsx')
    try:
        with stream_book() as book:
            if filters is None:
                write_table(book, PROFILE_SHEET, HEADERS+EVIDENCE, map(_fields, profiles),
                            style='single', cancel=cancel, row_count=len(profiles))
                write_table(book, '填写说明', ('项目', '规则'), (
                    ('门店编码', '使用原门店编码。建议保留文本格式。'),
                    ('空白', '沿用当前字段值。'),
                    ('清空', f'填写 {CLEAR}。模板名称或编号列填写该标记会取消模板引用。'),
                    ('模板', '填写已启用的模板名称或模板编号。可填写引用版本。'),
                    ('目标 SKU 数', '使用非负整数。空白与 0 分开保存。'),
                    ('开业日期', '使用 YYYY-MM-DD 或 Excel 日期单元格。'),
                    ('经营状态', '筹备中、营业中、暂停营业、已闭店。'),
                ))
            else:
                write_table(book, '门店清单', HEADERS+EVIDENCE, map(_fields, profiles),
                            style='single', cancel=cancel, row_count=len(profiles))
                evidence = [('导出时间', now()), ('命中门店数量', len(profiles)),
                            ('名单口径', '筛选时点的静态门店清单')]
                evidence.extend(filters or [('筛选条件', '全部门店')])
                write_table(book, '筛选依据', ('项目', '值'), evidence)
            progress('正在保存 Excel')
            book.save(temp)
        checkpoint(cancel)
        publish_new(temp, target)
    finally:
        temp.unlink(missing_ok=True)
    return str(target)
