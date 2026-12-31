"""Independent store profiles and reference templates stored by existing store code."""
import copy
import uuid
from collections import Counter
from contextlib import closing
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path

import aoxiang_directory
from purchase_io import code as store_code
from store_defaults import decode as decode_store_defaults
from work_repository import Conflict, dumps, loads, now, read_connection
from workbench_writer import transaction


FIELDS = {
    'name': '门店名称',
    'province': '实际经营省份',
    'city': '实际经营城市',
    'district': '实际经营区县',
    'store_type': '门店类型',
    'template': '参考门店模板',
    'target': '单店目标SKU数',
    'status': '经营状态',
    'opened': '开业日期',
}
WORKBOOK_FIELDS = FIELDS.copy()
TARGETS = {'target': ('目标SKU', 'reference', '款'),
           'funds_target': ('库存资金目标', 'funds_reference', '元'),
           'stockout_target': ('目标缺货率', 'stockout_reference', '%'),
           'turnover_target': ('目标周转天数', 'turnover_reference', '天')}
TARGET_LABELS = {k: (FIELDS[k] if k in FIELDS else title) for k, (title, _, _) in TARGETS.items()}
FIELDS.update(TARGET_LABELS)
FIELDS['target_basis'] = '经营目标来源'
TEMPLATE_FIELDS = {'name': '模板名称', 'store_type': '适用门店类型',
                   'reference': '参考SKU数', 'funds_reference': '参考库存资金（元）',
                   'stockout_reference': '参考缺货率（%）', 'turnover_reference': '参考周转天数',
                   'notes': '模板说明', 'enabled': '启用状态'}
REQUIRED = ('name', 'province', 'city', 'store_type', 'template', 'target', 'status')
STATUSES = ('筹备中', '营业中', '暂停营业', '已闭店')
SCHEMA = (
    '''CREATE TABLE IF NOT EXISTS store_profiles(
       code TEXT PRIMARY KEY, revision INTEGER NOT NULL, payload TEXT NOT NULL)''',
    '''CREATE TABLE IF NOT EXISTS store_profile_versions(
       code TEXT NOT NULL, revision INTEGER NOT NULL, payload TEXT NOT NULL,
       PRIMARY KEY(code, revision))''',
    '''CREATE TABLE IF NOT EXISTS store_reference_templates(
       id TEXT PRIMARY KEY, revision INTEGER NOT NULL, payload TEXT NOT NULL)''',
    '''CREATE TABLE IF NOT EXISTS store_reference_template_versions(
       id TEXT NOT NULL, revision INTEGER NOT NULL, payload TEXT NOT NULL,
       PRIMARY KEY(id, revision))''',
)


def text(value):
    if value is None:
        return ''
    if not isinstance(value, str):
        raise ValueError('须填写文本')
    return value.strip()


def quota(value):
    if value is None or value == '':
        return None
    try:
        result = Decimal(str(value).strip())
    except InvalidOperation as exc:
        raise ValueError('SKU 数须为非负整数') from exc
    if not result.is_finite() or result < 0 or result != result.to_integral_value():
        raise ValueError('SKU 数须为非负整数')
    if result > 999_999_999_999_999:
        raise ValueError('SKU 数超过可准确导出到 Excel 的整数范围')
    return int(result)


def target_value(key, value):
    if key == 'target':
        return quota(value)
    if value is None or value == '':
        return None
    title = TARGETS[key][0]
    try:
        result = Decimal(str(value).strip())
    except InvalidOperation as exc:
        raise ValueError(f'{title}须为非负数') from exc
    limit = 100 if key == 'stockout_target' else Decimal('9999999999999.99')
    if not result.is_finite() or result < 0 or result > limit:
        raise ValueError(f'{title}须在 0 到 {limit} 之间')
    if result != round(result, 2):
        raise ValueError(f'{title}最多保留两位小数')
    return format(result.normalize(), 'f') if result else '0'


def target_origins(record):
    return record.get('target_basis') or {}


def template_adoption(snapshot, link, fields=TARGETS):
    if not link:
        raise ValueError('请先选择经营参考模板')
    version = snapshot['template_versions'].get((link['id'], link['revision']))
    if version is None or not snapshot['templates'].get(link['id'], {}).get('enabled'):
        raise ValueError('请选择已启用的模板及有效版本')
    values = {key: version.get(TARGETS[key][1]) for key in fields}
    return {key: value for key, value in values.items() if value is not None}


def open_date(value):
    value = text(value)
    if not value:
        return ''
    try:
        result = date.fromisoformat(value).isoformat()
        if result != value:
            raise ValueError(value)
    except ValueError as exc:
        raise ValueError('开业日期请使用 YYYY-MM-DD') from exc
    return result


def missing(profile):
    return tuple(key for key in REQUIRED if
                 profile.get(key) is None or profile[key] == '')


def _records(db, tables, table, key):
    if table not in tables:
        return {}
    return {identity: loads(payload) for identity, payload in
            db.execute(f'SELECT {key},payload FROM {table} ORDER BY {key}')}


def _plan_names(db, tables):
    result = {}
    plans = _records(db, tables, 'replenishment_plans', 'id')
    for plan in plans.values():
        for member in plan['stores']:
            result.setdefault(member['code'], []).append((plan['name'], member['name']))
    return result, plans


def _pending(directory, profiles, configs, plans, linked):
    result = []
    for code in sorted((configs.keys() | plans.keys() | profiles.keys() | linked.keys()) - directory.keys()):
        names = [name for _, name in plans.get(code, ()) if name]
        if code in profiles:
            names.append(profiles[code]['name'])
        if code in configs:
            names.append((configs[code] or {}).get('name', ''))
        result.append({'code': code, 'names': sorted({name for name in names if name}),
                       'archived': code in profiles,
                       'configured': code in configs, 'sources':list(linked.get(code, ())),
                       'plans': sorted({plan for plan, _ in plans.get(code, ())})})
    return result


def template_reference(template):
    return {key: template.get(key) for key in ('id', 'revision', 'name', 'store_type',
                                                   *(ref for _, ref, _ in TARGETS.values()))}


def _value(key, value, snapshot, before):
    if key == 'template':
        if value is None:
            return None
        link = (value['id'], value['revision'])
        if not isinstance(link[0], str) or type(link[1]) is not int or link[1] < 1:
            raise ValueError('模板引用或版本无效')
        if before and before['template'] and link == (
                before['template']['id'], before['template']['revision']):
            return before['template']
        version = snapshot['template_versions'].get(link)
        current = snapshot['templates'].get(link[0])
        if version is None or not current or not current['enabled']:
            raise ValueError('模板或指定版本不可用')
        return template_reference(version)
    if key in TARGETS:
        return target_value(key, value)
    if key == 'opened':
        return open_date(value)
    value = text(value)
    if key == 'status' and value and value not in STATUSES:
        raise ValueError('请选择有效的经营状态')
    return value


def prepare(snapshot, edits, *, mode='edit'):
    """Build exact row diffs and isolate invalid edits by store."""
    codes = Counter(row['code'] for row in edits)
    pending = {row['code']: row for row in snapshot['pending']}
    changes, errors = [], []
    for edit in edits:
        code = edit['code']
        before = snapshot['profiles'].get(code)
        try:
            state = snapshot.get('association', {})
            reason = state.get('blocked') or state.get('errors',{}).get(code)
            if reason:
                raise ValueError(reason)
            if store_code(code) != code or code != code.strip() or codes[code] > 1:
                raise ValueError('门店编码无效或重复')
            if mode == 'initialize' and before is not None:
                continue
            if mode == 'create' and before is not None:
                raise ValueError('该编码已建档，请编辑原档案')
            if mode == 'create' and code in pending:
                raise ValueError('请从目录外待核门店确认补档')
            if mode == 'initialize' and code not in snapshot['directory']:
                raise ValueError('原目录编码已变化')
            if mode == 'confirm' and (code not in pending or before):
                raise ValueError('该门店已补档或待核来源已变化，请刷新')
            if not before and mode not in ('create', 'confirm') and code not in snapshot['directory']:
                raise ValueError('请先在待核清单确认补档，或新增已有编码的门店')
            initial = {'name': snapshot['directory'].get(code, ''), 'template': None,
                       'target_basis': None, **dict.fromkeys(TARGETS)}
            if not before:
                for key in ('province', 'city', 'district'):
                    initial[key] = snapshot.get('directory_items', {}).get(code, {}).get(key, '')
            values = {key: (before.get(key, initial.get(key, '')) if before else initial.get(key, ''))
                      for key in FIELDS}
            for key, val in edit['values'].items():
                if key not in FIELDS or key == 'target_basis':
                    raise ValueError(f'未知档案字段 {key}')
                try:
                    values[key] = _value(key, val, snapshot, before)
                except ValueError as exc:
                    raise ValueError(f'{FIELDS[key]} · {exc}') from exc
            if not values['name']:
                raise ValueError('门店名称不能为空')
            adoption = edit.get('adopt') or {}
            origins = dict(target_origins(before or {}))
            for key in TARGETS:
                if key in adoption:
                    link = adoption[key]
                    adopted = template_adoption(snapshot, link, (key,))
                    if key not in adopted or values[key] != adopted[key]:
                        raise ValueError(f'{FIELDS[key]}与此次采用的模板版本不一致')
                    template = snapshot['template_versions'][(link['id'], link['revision'])]
                    origins[key] = {**link, 'name': template['name']}
                elif not before or before.get(key) != values[key]:
                    if values[key] is None:
                        origins.pop(key, None)
                    else:
                        origins[key] = {'kind': 'Excel 导入' if edit.get('row') else '档案设置'}
            values['target_basis'] = origins or None
            different = {key: (before and before.get(key), val) for key, val in values.items()
                         if not before or before.get(key) != val}
            if different:
                changes.append({'code': code, 'row': edit.get('row'), 'before': before,
                                'values': values, 'difference': different})
        except (ValueError, TypeError, KeyError) as exc:
            errors.append({'code': code, 'row': edit.get('row'), 'reason': str(exc)})
    return {'mode': mode, 'edits': copy.deepcopy(edits), 'changes': changes, 'errors': errors}


def _publish(db, table, history, key, identity, version, value):
    raw = dumps(value)
    inner = f'{key},revision,payload'
    db.execute(f'INSERT INTO {history}({inner}) VALUES(?,?,?)', (identity, version, raw))
    db.execute(f'''INSERT INTO {table}({inner}) VALUES(?,?,?)
                   ON CONFLICT({key}) DO UPDATE SET revision=excluded.revision,
                   payload=excluded.payload''', (identity, version, raw))


class Repository:
    def __init__(self, path):
        self.path = Path(path)

    def snapshot(self, *, linked=False):
        with closing(read_connection(self.path)) as db, db:
            db.execute('BEGIN')
            return self._snapshot(db,linked=linked)

    def _snapshot(self, db, *, linked=False):
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
        directory, directory_items, directory_file, error = {}, {}, None, ''
        try:
            directory_file = aoxiang_directory.load_for_settings(self.path.parent)
            if directory_file:
                directory_items = {item['code']: item for item in directory_file['items']}
                directory = {code: item['name'] for code, item in directory_items.items()}
            else:
                error = '尚无有效门店目录，可从「同步门店目录」导入。'
        except (ValueError, TypeError, OSError, KeyError) as exc:
            error = '门店目录待核 · ' + str(exc)
        profiles = _records(db, tables, 'store_profiles', 'code')
        templates = _records(db, tables, 'store_reference_templates', 'id')
        versions = {}
        if 'store_reference_template_versions' in tables:
            versions = {(key, revision): loads(payload) for key, revision, payload in
                        db.execute('SELECT id,revision,payload FROM store_reference_template_versions')}
        configs = {}
        if 'stores' in tables:
            configs = {code: decode_store_defaults(loads(data))
                       for code, data in db.execute('SELECT code,data FROM stores')}
        plans, plan_records = _plan_names(db, tables)
        from store_links import overview, readiness
        association = readiness(db,self.path.parent,directory_file)
        from store_history import classify
        # Include local business references even on the strategy read path; an
        # incomplete current directory is not a list of the only local stores.
        outside = (profiles.keys() | plans.keys() | configs.keys()) - directory.keys()
        linked_data = overview(db,tables) if linked or (outside and association['merchant']) else {}
        continuity = classify(db,tables,directory_file,association,profiles,configs,plans,linked_data,
                              corrupt=error.startswith('门店目录待核'))
        pending = _pending(directory, profiles, configs, plans, linked_data) if (not error or
                       (association['merchant'] and not error.startswith('门店目录待核'))) else []
        pending = [item for item in pending if not (
            item['archived'] and continuity.get(item['code'],{}).get('local'))]
        return {'directory': directory, 'directory_items': directory_items,
                'association':association, 'linked':linked_data, 'continuity':continuity,
                'directory_file': directory_file, 'directory_error': error,
                'profiles': profiles, 'templates': templates, 'template_versions': versions,
                'configs': configs, 'plans': plans, 'plan_records': plan_records, 'pending': pending}


    def initialize_plan(self):
        snapshot = self.snapshot()
        if snapshot['directory_error']:
            raise ValueError(snapshot['directory_error'])
        rows = [{'code': code, 'values': {}} for code in snapshot['directory']
                if code not in snapshot['profiles']]
        return prepare(snapshot, rows, mode='initialize')

    def commit(self, proposal, operator, *, progress=None, cancel=None):
        actor = text(operator)
        if not actor:
            raise ValueError('请填写维护人员')
        if not proposal['changes']:
            return []
        from runtime_support import checkpoint
        with transaction(self.path, cancel, operation='store_profiles.save', progress=progress) as db:
            # A historical order or policy can be the only known source for
            # this code. Verify the same source set used by the pending list.
            mode = proposal['mode']
            latest = prepare(self._snapshot(db, linked=mode in ('confirm', 'create')),
                             proposal['edits'], mode=mode)
            if latest != proposal:
                raise Conflict('档案、模板或门店来源在预览后发生变化，请重新核对')
            for sql in SCHEMA:
                db.execute(sql)
            saved = []
            stamp = now()
            for change in latest['changes']:
                checkpoint(cancel)
                code = change['code']
                revision = (change['before'] or {}).get('revision', 0) + 1
                record = {**change['values'], 'code': code, 'revision': revision,
                          'operator': actor, 'saved': stamp, 'effective': stamp,
                          'action': proposal['mode']}
                _publish(db, 'store_profiles', 'store_profile_versions',
                         'code', code, revision, record)
                saved.append(record)
        return saved

    def save_template(self, fields, operator, expected=None, *, progress=None, cancel=None):
        values = {'name': text(fields['name']), 'store_type': text(fields['store_type']),
                  'reference': quota(fields['reference']), 'notes': text(fields['notes']),
                  'enabled': fields['enabled']}
        values.update({ref: target_value(key, fields.get(ref, (expected or {}).get(ref)))
                       for key, (_, ref, _) in TARGETS.items()
                       if key != 'target'})
        actor = text(operator)
        if not values['name'] or not values['store_type'] or values['reference'] is None or not actor:
            raise ValueError('请填写模板名称、适用门店类型、参考 SKU 数及维护人员')
        if type(values['enabled']) is not bool:
            raise ValueError('请选择模板启用状态')
        with transaction(self.path, cancel, operation='store_profiles.save_template', progress=progress) as db:
            for sql in SCHEMA:
                db.execute(sql)
            current = _records(db, {'store_reference_templates'}, 'store_reference_templates', 'id')
            ident = expected['id'] if expected else uuid.uuid4().hex
            if current.get(ident) != expected:
                raise Conflict('模板已在另一操作中修改，请刷新')
            if any(t['name'].casefold() == values['name'].casefold() and tid != ident
                   for tid, t in current.items()):
                raise ValueError('该模板名称已存在')
            if expected and all(value == expected.get(key) for key, value in values.items()):
                return expected
            revision = (expected or {}).get('revision', 0) + 1
            record = {**values, 'id': ident, 'revision': revision,
                      'operator': actor, 'saved': now()}
            _publish(db, 'store_reference_templates', 'store_reference_template_versions',
                     'id', ident, revision, record)
            return record

    def history(self, identity, *, template=False):
        table = 'store_reference_template_versions' if template else 'store_profile_versions'
        key = 'id' if template else 'code'
        with closing(read_connection(self.path)) as db:
            if not db.execute('SELECT 1 FROM sqlite_schema WHERE name=?', (table,)).fetchone():
                return []
            rows = [loads(value) for value, in db.execute(
                f'SELECT payload FROM {table} WHERE {key}=? ORDER BY revision', (identity,))]
        return [{'before': rows[i-1] if i else None, 'after': row}
                for i, row in reversed(list(enumerate(rows)))]


def select(profiles, filters):
    result = []
    axes = ('province', 'city', 'district', 'store_type', 'status')
    bounds = {name: (quota(filters.get(name+'_min')), quota(filters.get(name+'_max')))
              for name in ('reference', 'target')}
    if any(lo is not None and hi is not None and lo > hi for lo, hi in bounds.values()):
        raise ValueError('SKU 数区间的起点不得大于终点')
    query = filters.get('query', '').casefold()
    for row in profiles:
        absent = missing(row)
        template = row['template'] or {}
        if any(filters.get(key) and row[key] != filters[key] for key in axes):
            continue
        if filters.get('template') and template.get('id') != filters['template']:
            continue
        if filters.get('completeness') == '待完善' and not absent:
            continue
        if filters.get('completeness') == '档案完整' and absent:
            continue
        if filters.get('missing') and filters['missing'] not in absent:
            continue
        if filters.get('unset') and row['target'] is not None:
            continue
        if query and query not in (row['code']+' '+row['name']).casefold():
            continue
        amounts = {'target': row['target'], 'reference': row.get('current_template', template).get('reference')}
        if any((lo is not None and (amounts[k] is None or amounts[k] < lo)) or
               (hi is not None and (amounts[k] is None or amounts[k] > hi))
               for k, (lo, hi) in bounds.items()):
            continue
        result.append(row)
    return result
