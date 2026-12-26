"""Excel maintenance using explicit strategy IDs and the existing source archive."""
from contextlib import closing
from datetime import datetime, date
import re
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from uuid import uuid4

import openpyxl

from export_files import publish_new
from preissue import decimal
from product_strategies import status, text
from runtime_support import checkpoint
from xlsx_exports import stream_book, write_table

SHEET = '商品经营策略'
COLUMNS = (
    ('门店编码', 'store'), ('商品编码', 'sku'), ('商品名称', 'product'),
    ('最低持有量', 'minimum'), ('生效日期', 'start'), ('失效日期', 'end'),
    ('经营原因', 'reason'), ('库存单位', 'unit'), ('策略名称', 'name'),
    ('策略编号', 'id'), ('版本', 'revision'), ('操作', 'operation'), ('最高持有量', 'maximum'),
)
REQUIRED = {'门店编码', '商品编码'}
LONG = '长期有效'


class DateError(ValueError):
    def __init__(self, field, message):
        self.field=field
        super().__init__(field+' · '+message)


def import_day(value, field):
    """Interpret date-only cells and naive midnight timestamps from older drafts."""
    if value in (None,''):
        return None
    raw=value.isoformat() if isinstance(value,(datetime,date)) else str(value).strip()
    if field=='失效日期' and raw==LONG:
        return None
    parts=re.fullmatch(r'([0-9]{4}-[0-9]{2}-[0-9]{2})(?:[T ](.*))?',raw)
    if parts:
        try:
            result=date.fromisoformat(parts[1]).isoformat()
        except ValueError:
            pass
        else:
            if parts[2] is not None and not re.fullmatch(r'00:00(?::00(?:[.]0+)?)?',parts[2]):
                raise DateError(field,'含非零时刻、时区或无效时间，请明确业务日期后填写 YYYY-MM-DD')
            return result
    raise DateError(field,'无效日期，请填写真实存在的 YYYY-MM-DD 日期')


def maintenance(values, number):
    # Shared parser for the legacy scanner and corrected draft rows.
    values = dict(values)
    ident = text(values.pop('id', ''))
    operation = text(values.pop('operation', ''))
    revision = values.pop('revision', None)
    if operation not in ('', '新增', '修改', '启用', '停用'):
        raise ValueError('操作列仅接受新增、修改、启用、停用或留空')
    if not ident and (revision is not None or operation in ('启用','停用')):
        raise ValueError('启用或停用已有策略须填写原策略编号及版本')
    if ident and operation == '新增':
        raise ValueError('明确新增时请将策略编号和版本留空')
    if ident:
        version = decimal(revision, '版本')
        if version <= 0 or version != int(version):
            raise ValueError('版本须为有效正整数')
        values.update(id=ident, expected=int(version))
    elif operation != '新增':
        values['import_match'] = operation or '自动'
    for side in ('minimum','maximum'):
        if values.get(side) == '清除':
            values[side] = None
    if 'start' in values:
        values['start'] = import_day(values['start'],'生效日期')
    if 'end' in values:
        values['end'] = import_day(values['end'],'失效日期')
    if values.get('start') and values.get('end') and values['start']>values['end']:
        raise DateError('生效日期、失效日期','失效日期早于生效日期，请核对先后顺序')
    if operation in ('启用', '停用'):
        values['enabled'] = operation == '启用'
    return {'line': number, **values}


def scan(path, progress=lambda _: None, cancel=None, *, capture=False):
    path = Path(path)
    if path.suffix.lower() != '.xlsx':
        raise ValueError('请选择 .xlsx 维护文件')
    raw = path.read_bytes()
    source = {'file': {'name': path.name, 'sha': sha256(raw).hexdigest()}, 'content': raw}
    requests, notices = [], []
    progress('读取商品经营策略维护表')
    with closing(openpyxl.load_workbook(BytesIO(raw), read_only=True, data_only=False, keep_links=False)) as book:
        if SHEET not in book:
            raise ValueError('请选择使用「'+SHEET+'」表头的维护文件')
        sheet = book[SHEET]
        sheet.reset_dimensions()
        rows = sheet.iter_rows()
        headings = [text(c.value) for c in next(rows, ())]
        recognized = {**dict(COLUMNS), '上限执行方式':'upper_mode', '截止日期':'end'}
        keys = [recognized[title] for title in headings if title in recognized]
        required = {recognized[title] for title in REQUIRED}
        if len(keys) != len(set(keys)) or not required <= set(keys):
            raise ValueError('维护表缺少必填列或表头重复，请下载维护模板')
        for number, row in enumerate(rows, 2):
            checkpoint(cancel)
            cells = {title: cell for title, cell in zip(headings, row)
                     if title in recognized and (cell.value == 0 or text(cell.value))}
            if not any(cell.value == 0 or text(cell.value) for cell in row):
                continue
            values = {recognized[title]: cell.value for title, cell in cells.items()}
            if capture:
                faults = [recognized[title] for title, c in cells.items() if c.data_type in ('f', 'e')]
                requests.append((number, values, faults))
                continue
            try:
                if any(c.data_type in ('f', 'e') for c in cells.values()):
                    raise ValueError('维护字段请填写实际值')
                requests.append(maintenance(values, number))
            except (ValueError, OverflowError) as exc:
                notices.append({'line': number, 'store': text(values.get('store')), 'sku': text(values.get('sku')),
                                'reason': str(exc)})
    return requests, notices, source


def row_of(policy, day):
    keys = ('store', 'sku', 'product', 'minimum', 'start', 'end', 'reason', 'unit', 'name', 'id', 'revision')
    return [*(policy.get(key) if key != 'end' else policy[key] or LONG for key in keys),
            '启用' if policy['enabled'] else '停用', policy.get('maximum'), ('临时·' if policy.get('temporary') else '')+status(policy, day),
            policy['operator'], policy['created'], policy['saved'],policy.get('upper_mode')]


def export(path, mode, rows, day, progress=lambda _: None, cancel=None):
    target = Path(path).resolve()
    if target.suffix.lower() != '.xlsx' or target.exists():
        raise ValueError('请选择尚未存在的 .xlsx 文件')
    temp = target.with_name('.商品策略-' + uuid4().hex + '.xlsx')
    try:
        with stream_book() as book:
            if mode == 'template':
                write_table(book, SHEET, tuple(title for title, _ in COLUMNS), ())
                write_table(book, '填写说明', ('字段', '规则'), (
                    ('目标口径', '上下限使用该 SKU 的库存数量口径。最小出库单位由实际供货仓规则决定。'),
                    ('新建', '使用已有门店编码和商品编码。库存上下限至少填写一侧，经营原因必填，空白生效日使用当前业务日期。编码列使用文本格式。'),
                    ('库存单位', '单位名称可以留空。若填写，应与已有资料中的库存单位一致。'),
                    ('有效期', '使用 YYYY-MM-DD，失效日包含当天。新建留空失效日表示长期有效。'),
                    ('更新', '优先使用策略编号及版本。留空编号可匹配唯一长期策略（或明确的起止区间），多条命中需核对。空白保留原值。数值 0 按实际记录，最高持有量为 0 时停止新增自动补货。'),
                    ('明确新增', '操作列填写「新增」可创建新的策略。预览会展示与旧记录的重叠。'),
                    ('清除限制', '需要清除的数量列填写「清除」。两侧同时清除时在两列分别填写。'),
                    ('改为长期', '在失效日期列填写「长期有效」。'),
                    ('停用 / 恢复', '保留策略编号和版本，在操作列填写「停用」或「启用」。'),
                    ('预览', '同店同商品有效下限取最大值，有效上限取最小值。重叠期间存在上下限冲突时阻止保存。'),
                ))
            elif mode == 'effective':
                write_table(book, '有效上下限', ('业务日期','门店','门店编码','商品编码','商品名称',
                            '有效最低持有量','有效最高持有量','库存单位','命中策略及版本'), rows, cancel=cancel, row_count=len(rows))
            elif mode == 'errors':
                write_table(book, '失败记录', ('原表行','门店编码','商品编码','待处理原因'),
                            ((x['line'], x['store'], x['sku'], x['reason']) for x in rows), cancel=cancel, row_count=len(rows))
            else:
                write_table(book, SHEET, (*[title for title, _ in COLUMNS], '状态', '维护人', '创建时间', '更新时间', '上限执行方式'),
                            (row_of(x, day) for x in rows), cancel=cancel, row_count=len(rows))
            progress('保存商品经营策略 Excel')
            book.save(temp)
        checkpoint(cancel)
        publish_new(temp, target)
    finally:
        temp.unlink(missing_ok=True)
    return str(target)
