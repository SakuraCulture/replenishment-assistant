"""Read, review and publish the ordered store lists used by replenishment plans."""
from collections import defaultdict
from pathlib import Path

from openpyxl import load_workbook

import json
import plan_parameters as local
import parameter_maintenance as pm
import import_templates
import parameter_presets as presets
import parameter_schema
import replenishment_plans as plans
from runtime_support import checkpoint
from store_parameter_import import code_value, digest, number


KIND = 'replenishment_plans'
_, SHEET, REQUIRED, OPTIONAL = import_templates.TEMPLATES[KIND]
FOLLOW = '跟随门店默认'
FIXED = '原有固定配置（兼容保留）'


def _text(value):
    return '' if value is None else str(value).strip()


FORMAT='本计划调整 V1（项数）'
DETAIL='本计划调整 V1'
DETAIL_FIELDS=['计划名称','门店编码','仓或分类','字段','设置方式','数值','字段路径']


def _details(book, fields):
    if (DETAIL in book.sheetnames) != (FORMAT in fields):
        raise ValueError('计划调整标记和明细页须同时存在，请重新完整导出')
    if DETAIL not in book.sheetnames:return {}
    sheet=book[DETAIL]
    sheet.reset_dimensions()
    rows=iter(sheet.iter_rows())
    if [_text(c.value) for c in next(rows,())]!=DETAIL_FIELDS:
        raise ValueError('本计划调整明细表头或格式版本有误')
    groups=defaultdict(list)
    for index,cells in enumerate(rows,2):
        try:
            if not any(c.value is not None for c in cells):continue
            if any(c.data_type in ('e','f') for c in cells):raise ValueError('请粘贴为值')
            plan,code,scope,label,mode,val,raw=[c.value for c in cells]
            if type(code)!=str:raise ValueError('门店编码必须是文本')
            f=json.loads(raw)
            change={'path':f,'op':mode}
            if val is not None:change['value']=val
            local.paths({local.KEY:{'schema':1,'changes':[change]}})
            if label!=pm.title(tuple(f)) or scope!=('通用' if len(f)==2 else f[1]):
                raise ValueError('仓、分类或字段与路径不符')
            groups[(_text(plan),code)].append(change)
        except (TypeError,ValueError,KeyError) as exc:
            raise ValueError(f'计划调整明细第 {index} 行 · {exc}') from exc
    return groups


def read(paths, progress=lambda _: None, cancel=None):
    groups, sources = {}, {}
    for path in dict.fromkeys(Path(p).resolve() for p in paths):
        checkpoint(cancel)
        progress('读取补货计划 ' + path.name)
        checksum = digest(path)
        book = load_workbook(path, read_only=True, data_only=False, keep_links=False)
        try:
            if SHEET not in book.sheetnames:
                raise ValueError(f'{path.name} 缺少「{SHEET}」工作表，请使用补货计划模板')
            sheet = book[SHEET]
            sheet.reset_dimensions()
            iterator = iter(sheet.iter_rows())
            headers = [_text(cell.value) for cell in next(iterator, ())]
            fields = [header for header in headers if header]
            unknown = set(fields) - set(REQUIRED + OPTIONAL) - {FORMAT}
            details=_details(book,fields)
            if unknown:
                raise ValueError(f'{path.name} 有无法导入的列 {"、".join(sorted(unknown))}')
            if len(fields) != len(set(fields)) or any(h not in fields for h in REQUIRED):
                raise ValueError(f'{path.name} 的计划表头重复或缺少必填列（{"、".join(REQUIRED)}）')
            for row_number, cells in enumerate(iterator, 2):
                checkpoint(cancel)
                if all(cell.value in (None, '') for cell in cells):
                    continue
                source = f'{path.name} / 第{row_number}行'
                try:
                    if any(cell.data_type in ('f', 'e') for cell in cells):
                        raise ValueError('请粘贴为值，计划表不能使用公式或 Excel 错误值')
                    if any(cell.value not in (None, '') and (i >= len(headers) or not headers[i])
                           for i, cell in enumerate(cells)):
                        raise ValueError('数据列缺少表头')
                    row = {h: cells[i].value for i, h in enumerate(headers) if h and i < len(cells)}
                    plan_name = _text(row.get('计划名称'))
                    if not plan_name:
                        raise ValueError('请填写计划名称')
                    index = headers.index('门店编码')
                    if index >= len(cells):
                        raise ValueError('请填写门店编码')
                    store = code_value(cells[index])
                    order = _text(row.get('顺序'))
                    order = number(order) if order else None
                    if order is not None and (order < 1 or order != int(order)):
                        raise ValueError('顺序须为正整数')
                    specific = {}
                    if FORMAT in fields:
                        values=details.pop((plan_name,store),[])
                        if type(row.get(FORMAT))!=int or row[FORMAT]!=len(values):
                            raise ValueError('调整明细项数或门店编码不符')
                        if values:
                            specific[local.KEY]={'schema':1,'changes':values}
                            specific=local.set_fields(specific,{})
                    groups.setdefault(plan_name, []).append({**specific,
                        'code': store, 'name': _text(row.get('门店名称')), 'order': order,
                        'preset': _text(row.get('参数预案')), 'note': _text(row.get('计划备注')),
                        'source': source,
                    })
                except ValueError as exc:
                    raise ValueError(f'{source}：{exc}') from exc
            if details:raise ValueError('调整明细没有对应的计划和门店 '+str(next(iter(details))))
        finally:
            book.close()
        if digest(path) != checksum:
            raise ValueError(f'{path.name} 在读取中发生变化，请保存后重试')
        sources[str(path)] = checksum
    if not groups:
        raise ValueError('计划表没有填写门店名单')
    return {'groups': groups, 'sources': sources}


def _ordered_rows(name, rows):
    seen = set()
    for row in rows:
        if row['code'] in seen:
            raise ValueError(f"{row['source']}：计划「{name}」内门店编码重复 {row['code']}")
        seen.add(row['code'])
    orders = [row['order'] for row in rows]
    if all(order is None for order in orders):
        return rows
    if None in orders or len(orders) != len(set(orders)):
        raise ValueError(f'计划「{name}」的顺序须全部留空，或逐行填写不同的正整数')
    return sorted(rows, key=lambda row: row['order'])


def _store(row, known, prior, choices, mode):
    code = row['code']
    known_name = known.get(code) or prior.get('name')
    if not known_name or known_name == code:
        known_name = row['name'] or known_name
    if not known_name:
        raise ValueError(f'{code} 未在门店目录登记，请核对编码并填写门店名称')
    if row['name'] and row['name'] != known_name:
        raise ValueError(f'{code} 的门店名称与登记不符，当前为「{known_name}」')
    value = {**prior, 'code': code, 'name': known_name}
    if local.KEY in row:
        if mode!=presets.MODE:raise ValueError('请先转换为逐店计划')
        value[local.KEY]=row[local.KEY]
    choice = row['preset']
    if mode != presets.MODE:
        if choice:
            raise ValueError('该计划仍使用旧参数模式，请先在界面转换为逐店选择参数')
        return value
    if not choice:
        value.setdefault('preset_id', None)
    elif choice == FOLLOW:
        value['preset_id'] = None
    elif choice == FIXED and prior.get('preset_id') == 'standard':
        value['preset_id'] = 'standard'
    else:
        ids = choices.get(choice, ())
        if len(ids) != 1:
            reason = '存在重名' if ids else '未找到或已经停用'
            raise ValueError(f'参数预案「{choice}」{reason}，请核对后再导入')
        value['preset_id'] = ids[0]
    return value


def _choice_label(item, active):
    key = item.get('preset_id')
    if key == 'standard':
        return FIXED
    if key:
        return active.get(key, {}).get('name') or '原预案待核对'
    return FOLLOW


def prepare(data, snapshot, names):
    by_name, choices = defaultdict(list), defaultdict(list)
    active = presets.visible(snapshot)
    for value in snapshot['plans']:
        by_name[_text(value['name'])].append(value)
    for item in active.values():
        choices[item['name']].append(item['id'])

    edits, review, unchanged = [], [], 0
    for name, group in data['groups'].items():
        matches = by_name.get(name, ())
        if len(matches) > 1:
            raise ValueError(f'已有多份同名补货计划「{name}」，请在计划库更名后再导入')
        old = matches[0] if matches else None
        base = old or {'name': name, 'parameter_mode': presets.MODE, 'config': parameter_schema.standard()}
        before = {item['code']: (i, item) for i, item in enumerate(base.get('stores', []), 1)}
        note = {r['note'] for r in group if r['note']}
        if len(note) > 1:
            raise ValueError(f'计划「{name}」有不同的备注，请核对同一计划的备注')
        stores = []
        for row in _ordered_rows(name, group):
            try:
                prior = before.get(row['code'], (None, {}))[1]
                stores.append(_store(row, names, prior, choices, base.get('parameter_mode')))
            except ValueError as exc:
                raise ValueError(f"{row['source']}：{exc}") from exc
        value = {**base, 'stores': stores, 'note': next(iter(note), base.get('note', ''))}
        plans.validate(value)
        if any(i.get(local.KEY) for i in stores):
            local.validate_sources(snapshot,value,snapshot['mapping'])
        if old and stores == old['stores'] and value['note'] == old.get('note', ''):
            unchanged += 1
            continue
        edits.append((value, old))
        previous_note = base.get('note', '')
        note_change = (f'{previous_note} → {value["note"]}' if old and previous_note != value['note']
                       else value['note'])
        review.append([name, '更新计划' if old else '新建计划', '', f'{len(before)} → {len(stores)} 家', '', note_change])
        retained = {item['code'] for item in stores}
        for index, store in enumerate(stores, 1):
            old_index, old_store = before.get(store['code'], ('', {}))
            params = _choice_label(store, active)
            previous = _choice_label(old_store, active)
            if old_store and previous != params:
                params = f'{previous} → {params}'
            if local.KEY in store:
                params+=' · '+(local.describe(old_store) or '随来源')+' → '+local.describe(store)
            action = '保留'
            if not old_store:
                action = '加入'
            elif old_index != index or old_store != store:
                action = '调整'
            review.append([name, action, old_index, index,
                           f"{store['name']} · {store['code']}",
                           params if base.get('parameter_mode') == presets.MODE else '沿用旧计划参数'])
        for code, (index, item) in before.items():
            if code not in retained:
                review.append([name, '移出', index, '', f"{item['name']} · {code}",local.describe(item)])
    return {'edits': edits, 'rows': review, 'unchanged': unchanged}


def save(path, data, prepared, snapshot, progress=lambda _: None, cancel=None):
    for source, expected in data['sources'].items():
        checkpoint(cancel)
        if digest(source) != expected:
            raise ValueError(f'{Path(source).name} 在预览后发生变化，请重新导入')
    checkpoint(cancel)
    progress('保存已核对的补货计划')
    return plans.Repository(path).save_batch(prepared['edits'], expected_snapshot=snapshot,
                                             progress=progress, cancel=cancel)


def export(path, snapshot, progress=lambda _: None, cancel=None):
    active = presets.visible(snapshot)
    plan_names = set()
    preset_counts = defaultdict(int)
    for preset in active.values():
        preset_counts[preset['name']] += 1
    values = []
    for plan in snapshot['plans']:
        checkpoint(cancel)
        name = plan['name']
        if _text(name) in plan_names:
            raise ValueError(f'存在同名补货计划「{name}」，请更名后再导出可回导的计划表')
        plan_names.add(_text(name))
        for order, store in enumerate(plan['stores'], 1):
            choice = ''
            if plan.get('parameter_mode') == presets.MODE:
                key = store.get('preset_id')
                choice = _choice_label(store, active)
                if key not in (None, 'standard') and (key not in active or preset_counts[choice] != 1):
                    raise ValueError(f"计划「{name}」的门店 {store['code']} 选择的参数预案待核对")
            values.append([name, store['code'], store['name'], order, choice, plan.get('note', '') if order == 1 else ''])
    if not values:
        raise ValueError('暂无可导出的补货计划')
    progress('写入补货计划表')
    book = import_templates.make_workbook(KIND, blank_rows=len(values))
    sheet = book[SHEET]
    settings={(p['name'],s['code']):s for p in snapshot['plans'] for s in p['stores'] if s.get(local.KEY)}
    if settings:
        sheet.cell(1,7,FORMAT)
        sheet.column_dimensions['G'].width=28
        detail=book.create_sheet(DETAIL)
        detail.append(DETAIL_FIELDS)
        for col,width in zip('ABCDEFG',[22,20,16,36,14,14,55]):detail.column_dimensions[col].width=width
        for row in values:
            item=settings.get((row[0],row[1]),{})
            changes=item.get(local.KEY,{}).get('changes',[])
            row.append(len(changes))
            for change in changes:
                f=change['path']
                detail.append([row[0],row[1],f[1] if len(f)==3 else '通用',pm.title(tuple(f)),
                               change['op'],change.get('value'),json.dumps(f,ensure_ascii=False)])
                for cell in detail[detail.max_row]:
                    if type(cell.value)==str:cell.data_type='s'
    for row_index, row in enumerate(values, 2):
        for column, value in enumerate(row, 1):
            cell = sheet.cell(row_index, column, value)
            if isinstance(value, str):
                cell.data_type = 's'
    return import_templates.save_workbook(book, path)
