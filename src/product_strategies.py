"""Effective-dated store/SKU stocking targets and immutable revisions."""
from collections import Counter, defaultdict
from contextlib import closing
from datetime import date, timedelta
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

from admission import date_value
from preissue import decimal, scalar
from purchase_io import code
from runtime_support import checkpoint
from work_repository import Conflict, dumps, loads, now, read_connection, today
from workbench_writer import transaction

TABLE = 'product_holding_policies'
FIELDS = ('name', 'store', 'sku', 'product', 'unit', 'minimum', 'start', 'end', 'reason', 'enabled')
STATES = ('生效中', '待生效', '即将到期', '已到期', '已停用')
SCHEMA = (
    f'''CREATE TABLE IF NOT EXISTS {TABLE}(
        id TEXT PRIMARY KEY, store TEXT NOT NULL, sku TEXT NOT NULL, enabled INTEGER NOT NULL,
        starts TEXT NOT NULL, ends TEXT, revision INTEGER NOT NULL, payload TEXT NOT NULL)''',
    f'CREATE INDEX IF NOT EXISTS product_holding_scope ON {TABLE}(store, sku, enabled, starts, ends)',
    '''CREATE TABLE IF NOT EXISTS product_holding_versions(
        id TEXT NOT NULL, revision INTEGER NOT NULL, payload TEXT NOT NULL, PRIMARY KEY(id, revision))''',
)


def text(value):
    return str(value or '').strip()


def end_date(value):
    raw = date_value(value)
    return date.fromisoformat(raw).isoformat() if raw else None


def status(policy, day):
    if not policy['enabled']:
        return '已停用'
    if policy['start'] > day:
        return '待生效'
    if policy['end'] and policy['end'] < day:
        return '已到期'
    return '生效中'


def expiring(policy, day):
    return bool(status(policy, day) == '生效中' and policy['end']
                and (date.fromisoformat(policy['end']) - date.fromisoformat(day)).days <= 14)


def overlap(first, second):
    return (first['store'] == second['store'] and first['sku'] == second['sku']
            and max(first['start'], second['start']) <= min(first['end'] or '9999-12-31', second['end'] or '9999-12-31'))


def read(db, stores=None, day=None):
    if stores is not None and not stores:
        return []
    if not db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name=?", (TABLE,)).fetchone():
        return []
    predicates, args = [], []
    if stores is not None:
        predicates.append('store IN (SELECT value FROM json_each(?))')
        args.append(dumps(list(stores)))
    if day is not None:
        predicates.append('enabled=1 AND starts<=? AND (ends IS NULL OR ends>=?)')
        args.extend((day, day))
    where = ' WHERE ' + ' AND '.join(predicates) if predicates else ''
    return [loads(payload) for payload, in db.execute(
        f'SELECT payload FROM {TABLE}{where} ORDER BY store, sku, starts, id', args)]


def grouped(policies):
    pairs = defaultdict(list)
    for row in policies:
        pairs[row['store'], row['sku']].append(row)
    return pairs


def active_max(rows, day):
    applicable = [row for row in rows if status(row, day) == '生效中']
    if len({row['unit'] for row in applicable}) > 1:
        return '单位待核'
    return max((row['minimum'] for row in applicable), default=None)


def effective_rows(policies, day):
    return [(store, sku, active_max(rows, day), rows)
            for (store, sku), rows in grouped(row for row in policies if status(row, day) == '生效中').items()]


def attach(db, jobs, day):
    """Read one set of revisions for the whole run inside its read transaction."""
    day = end_date(day)
    if not day:
        raise ValueError('缺少商品经营策略的作业日期')
    for settings in jobs.values():
        settings.pop('product_holding', None)
    for (store, sku), rows in grouped(read(db, jobs, day)).items():
        frozen = jobs[store].setdefault('product_holding', {'schema': 1, 'day': day, 'items': {}})
        frozen['items'][sku] = rows


def prepare_one(request, current, stores, products):
    before = None
    if ident := request.get('id'):
        before = current.get(ident)
        if before is None or before['revision'] != request.get('expected'):
            raise ValueError('策略版本已变化，请刷新后重新预览')
    values = {**(before or {}), **{field: request[field] for field in FIELDS if field in request}}
    normalized = {key: text(values.get(key)) for key in ('name', 'reason')}
    if any(not v or len(v) > n for v, n in zip(normalized.values(), (100, 200))):
        raise ValueError('请填写策略名称（1～100 字）及经营原因（1～200 字）')
    normalized.update(store=code(values.get('store')), sku=code(values.get('sku')))
    normalized['enabled'] = values.get('enabled', True)
    if type(normalized['enabled']) is not bool:
        raise ValueError('启用状态无效')
    normalized.update(start=end_date(values.get('start')), end=end_date(values.get('end')))
    if not normalized['start'] or normalized['end'] and normalized['end'] < normalized['start']:
        raise ValueError('请填写有效的起止业务日期，截止日期需等于或晚于生效日期')
    amount = decimal(values.get('minimum'), '最低持有量')
    if amount < 0 or amount > 2**53-1:
        raise ValueError('最低持有量须为可精确记录的非负库存数量')
    normalized['minimum'] = scalar(amount)
    if before and any(normalized[key] != before[key] for key in ('store', 'sku')):
        raise ValueError('已保存的门店和商品身份固定，可复制策略后重新选定')
    store, sku = normalized['store'], normalized['sku']
    # An obsolete SKU can always be stopped, even after its catalog entry disappears.
    disabling = before and not normalized['enabled'] and all(
        normalized[key] == before[key] for key in ('name', 'reason', 'start', 'end', 'minimum'))
    if store not in stores and not disabling:
        raise ValueError('门店身份无效 · '+store)
    product = products.get(sku, {})
    if (not product or product.get('issue')) and not disabling:
        raise ValueError('商品身份待核 · '+sku+' · '+product.get('issue', '现有商品资料无此编码'))
    if disabling:
        normalized.update(product=before['product'], unit=before['unit'])
    else:
        unit = text(values.get('unit')) or product.get('unit', '')
        if not unit or len(unit) > 24:
            raise ValueError('库存单位待核 · '+sku+'，请按实际库存单位填写')
        known_unit = product.get('unit')
        if known_unit and known_unit != unit:
            raise ValueError('库存单位与商品资料不一致 · '+sku+' · 当前 '+known_unit)
        normalized.update(product=product.get('name') or sku, unit=unit)
    return before, normalized


def transitions(before, after, day):
    """Compare the effective floor on every affected date boundary."""
    dates = {day}
    for row in (*before, *after):
        if row['enabled']:
            dates.add(row['start'])
            if row['end'] and row['end'] < '9999-12-31':
                dates.add((date.fromisoformat(row['end']) + timedelta(days=1)).isoformat())
    changes = []
    for moment in sorted(dates):
        old, new = active_max(before, moment), active_max(after, moment)
        if old != new:
            changes.append((moment, old, new))
    return changes


def prepare(policies, requests, stores, products, day):
    current = {row['id']: row for row in policies}
    by_pair = grouped(policies)
    notices, revisions, touched, changes = [], [], set(), []
    identifiers = Counter(req.get('id') for req in requests if req.get('id'))
    keys = Counter()
    for index, request in enumerate(requests, 1):
        line = request.get('line', index)
        try:
            before, value = prepare_one(request, current, stores, products)
            identity = (value['store'], value['sku'], value['name'].casefold(), value['start'], value['end'], value['enabled'])
            keys[identity] += 1
            revisions.append((line, before, value, identity))
        except (TypeError, ValueError, OverflowError) as exc:
            notices.append({'line': line, 'store': text(request.get('store')), 'sku': text(request.get('sku')), 'reason': str(exc)})
    for line, before, value, identity in revisions:
        pair = value['store'], value['sku']
        duplicate = (identifiers[before['id']] > 1 if before else keys[identity] > 1)
        already = not before and any(
            all(old[key] == value[key] for key in FIELDS) for old in by_pair.get(pair, ()))
        if duplicate or already:
            notices.append({'line': line, 'store': pair[0], 'sku': pair[1],
                            'reason': '同一策略重复填写' if duplicate else '相同策略已保存，请从原策略进入编辑'})
            continue
        touched.add(pair)
        if before is None or any(before[key] != value[key] for key in FIELDS):
            changes.append({'line': line, 'before': before, 'values': value})
    after = {key: list(by_pair[key]) for key in touched}
    for change in changes:
        value, before = change['values'], change['before']
        rows = after[value['store'], value['sku']]
        if before:
            rows.remove(before)
        rows.append(value)
    rows = []
    for store, sku in sorted(touched):
        pair = store, sku
        old, new = by_pair[pair], after[pair]
        modified = [value for value in new if value not in old]
        conflicts = []
        for value in modified:
            if value['enabled']:
                conflicts.extend(other for other in new if other is not value and other['enabled'] and overlap(value, other))
        cited = {d.get('id') or (d['name'], d['start'], d['end']): d for d in conflicts}
        rows.append({'store': store, 'sku': sku, 'existing': old, 'overlap': list(cited.values()),
                     'before': active_max(old, day), 'after': active_max(new, day),
                     'effective_changes': transitions(old, new, day)})
    return {'day': day, 'requests': requests, 'notices': notices, 'changes': changes, 'pairs': rows}


class Repository:
    def __init__(self, path):
        self.path = Path(path)

    def list(self, stores=None, day=None):
        with closing(read_connection(self.path)) as db:
            return read(db, stores, day)

    def history(self, ident):
        with closing(read_connection(self.path)) as db:
            if not db.execute("SELECT 1 FROM sqlite_schema WHERE name='product_holding_versions'").fetchone():
                return []
            return [loads(payload) for payload, in db.execute(
                'SELECT payload FROM product_holding_versions WHERE id=? ORDER BY revision DESC', (ident,))]

    def preview(self, requests, stores, products, day=None):
        return prepare(self.list(), requests, stores, products, day or today())

    def save(self, proposal, stores, products, operator, source=None, progress=lambda _: None, cancel=None):
        operator = text(operator)
        if not operator or len(operator) > 60:
            raise ValueError('请填写维护人员（1～60 字）')
        if proposal['notices']:
            raise ValueError('存在待修正的导入或维护记录，请先核对')
        if not proposal['changes']:
            return []
        stamp = now()
        with transaction(self.path, cancel, operation='product_holding.save', progress=progress) as db:
            latest = prepare(read(db), proposal['requests'], stores, products, proposal['day'])
            if latest != proposal:
                raise Conflict('策略或重叠范围在预览后已变化，请重新核对')
            for statement in SCHEMA:
                db.execute(statement)
            source_info = None
            if source:
                raw, source_info = source['content'], source['file']
                if sha256(raw).hexdigest() != source_info['sha']:
                    raise ValueError('批量导入原件校验失败')
                db.execute('''CREATE TABLE IF NOT EXISTS source_files(
                    sha TEXT PRIMARY KEY,name TEXT NOT NULL,saved TEXT NOT NULL,content BLOB NOT NULL)''')
                db.execute('INSERT OR IGNORE INTO source_files VALUES(?,?,?,?)',
                           (source_info['sha'], source_info['name'], stamp, raw))
            saved = []
            for change in latest['changes']:
                checkpoint(cancel)
                before, values = change['before'], change['values']
                ident = before['id'] if before else uuid4().hex
                revision = before['revision'] + 1 if before else 1
                action = ('停用' if before['enabled'] and not values['enabled'] else '恢复'
                          if not before['enabled'] and values['enabled'] else '编辑') if before else '新建'
                entry = {**values, 'id': ident, 'revision': revision, 'created': before['created'] if before else stamp,
                         'saved': stamp, 'operator': operator, 'action': action}
                if source_info:
                    entry['source'] = {**source_info, 'line': change['line']}
                payload = dumps(entry)
                db.execute('INSERT INTO product_holding_versions VALUES(?,?,?)', (ident, revision, payload))
                db.execute(f'''INSERT INTO {TABLE} VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET
                            enabled=excluded.enabled, starts=excluded.starts, ends=excluded.ends,
                            revision=excluded.revision, payload=excluded.payload''',
                           (ident, entry['store'], entry['sku'], entry['enabled'], entry['start'],
                            entry['end'], revision, payload))
                saved.append(entry)
            return saved
