"""Effective-dated store/SKU stocking targets and immutable revisions."""
from collections import Counter, defaultdict
from contextlib import closing
from datetime import date, timedelta
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

from admission import date_value
from preissue import decimal, scalar
from product_strategy_identity import unit_name, unit_names
from purchase_io import code
from runtime_support import checkpoint
from work_repository import Conflict, dumps, loads, now, read_connection, today
from workbench_writer import transaction

TABLE = 'product_holding_policies'
import pack_limits as pack
FIELDS = ('temporary', 'upper_mode', 'name', 'store', 'sku', 'product', 'unit', 'minimum', 'maximum', 'start', 'end', 'reason', 'enabled')
STATES = ('生效中', '待生效', '即将到期', '已到期', '已停用')
SCHEMA = (
    f'''CREATE TABLE IF NOT EXISTS {TABLE}(
        id TEXT PRIMARY KEY, store TEXT NOT NULL, sku TEXT NOT NULL, enabled INTEGER NOT NULL,
        starts TEXT NOT NULL, ends TEXT, revision INTEGER NOT NULL, payload TEXT NOT NULL)''',
    f'CREATE INDEX IF NOT EXISTS product_holding_scope ON {TABLE}(store, sku, enabled, starts, ends)',
    f'CREATE INDEX IF NOT EXISTS product_holding_sku ON {TABLE}(sku, store, enabled, starts, ends)',
    '''CREATE TABLE IF NOT EXISTS product_holding_versions(
        id TEXT NOT NULL, revision INTEGER NOT NULL, payload TEXT NOT NULL, PRIMARY KEY(id, revision))''',
)


def text(value):
    return str(value or '').strip()


def end_date(value):
    raw = date_value(value)
    return date.fromisoformat(raw).isoformat() if raw else None


def retired(policy, day):
    return bool(policy.get('retirement') and policy['retirement']['on'] <= day)


def status(policy, day):
    if retired(policy, day):
        return '已删除'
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


def identify_legacy(db, entries):
    """A deadline alone does not identify temporary adjustments made before r126."""
    candidates = {p['id']:p for p in entries if p.get('end') and p.get('created')
                  and not (p.get('temporary') or p.get('closed_by') or p.get('managed'))}
    if not candidates:
        return
    from strategy_job import ARCHIVE, TEMP, unpack
    if not db.execute("SELECT 1 FROM sqlite_schema WHERE name=?", (ARCHIVE,)).fetchone():
        return
    stamps = sorted({p['created'] for p in candidates.values()})
    for stamp, blob in db.execute(f'SELECT stamp,details FROM {ARCHIVE} WHERE stamp IN (SELECT value FROM json_each(?))',
                                  (dumps(stamps),)):
        receipt = unpack(blob)
        if receipt.get('operation') == TEMP:
            for _, ident, revision, _action in receipt['saved']:
                row = candidates.get(ident)
                if row and revision == 1 and row['created'] == stamp:
                    row['temporary'] = True


def exclusive(a, b):
    # Inclusive dates, with an early exit effective at the start of its day.
    if not (a['enabled'] and b['enabled'] and has_bounds(a) and has_bounds(b) and overlap(a,b)):
        return False
    start = max(a['start'], b['start'])
    if retired(a,start) or retired(b,start):
        return False
    return bool(a.get('managed') or b.get('managed') or
                bool(a.get('temporary')) == bool(b.get('temporary')))


def guard_versions(db, ids):
    """Check final heads in the writer transaction, after all handoffs and closures."""
    if not ids:
        return
    rows = db.execute(f"""SELECT a.payload,b.payload FROM json_each(?) q
        CROSS JOIN {TABLE} a CROSS JOIN {TABLE} b
        WHERE a.id=q.value AND b.store=a.store AND b.sku=a.sku AND a.id<>b.id
        AND a.enabled=1 AND b.enabled=1 AND (a.ends IS NULL OR a.ends>=b.starts)
        AND (b.ends IS NULL OR b.ends>=a.starts)""", (dumps(ids),))
    pairs = [(loads(a),loads(b)) for a,b in rows]
    if pairs:
        heads = {p['id']:p for pair in pairs for p in pair}
        identify_legacy(db,heads.values())
        for a,b in pairs:
            if exclusive(heads[a['id']],heads[b['id']]):
                raise Conflict(f"{a['store']} / {a['sku']} 同类策略有效期重叠，请重新核对")


def exists(db):
    return bool(db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name=?", (TABLE,)).fetchone())


def read(db, stores=None, day=None, *, sku=None, requests=None, as_of=None):
    # read(day=...) freezes that business day. Maintenance sees even disabled
    # and expired rows, but a retired identity is only in history / recycle.
    moment = day or as_of or today()
    def visible(rows):
        scoped = []
        for payload, in rows:
            policy = loads(payload)
            if not retired(policy, moment):
                if not day and policy.get('end'):
                    scoped.append(policy)
                yield policy
        identify_legacy(db, scoped)
    if (stores is not None and not stores) or not exists(db):
        return []
    predicates, args = [], []
    if stores is not None:
        predicates.append('store IN (SELECT value FROM json_each(?))')
        args.append(dumps(list(stores)))
    if sku is not None:
        predicates.append('sku=?')
        args.append(sku)
    if day is not None:
        predicates.append('enabled=1 AND starts<=? AND (ends IS NULL OR ends>=?)')
        args.extend((day, day))
    if requests is not None:
        ids = {text(r.get('id')) for r in requests if r.get('id')}
        pairs = set()
        for request in requests:
            try:
                pairs.add((code(request.get('store')), code(request.get('sku'))))
            except ValueError:
                pass
        rows = db.execute(f'''
            SELECT p.payload FROM json_each(?) AS pair CROSS JOIN {TABLE} AS p
            WHERE p.store=json_extract(pair.value,'$[0]') AND p.sku=json_extract(pair.value,'$[1]')
            UNION
            SELECT p.payload FROM json_each(?) AS wanted CROSS JOIN {TABLE} AS original
            JOIN {TABLE} AS p ON p.store=original.store AND p.sku=original.sku
            WHERE original.id=wanted.value
        ''', (dumps(sorted(pairs)), dumps(sorted(ids))))
        return sorted(visible(rows),
                      key=lambda p: (p['store'], p['sku'], p['start'], p['id']))
    where = ' WHERE ' + ' AND '.join(predicates) if predicates else ''
    return list(visible(db.execute(
        f'SELECT payload FROM {TABLE}{where} ORDER BY store, sku, starts, id', args)))


def grouped(policies):
    pairs = defaultdict(list)
    for row in policies:
        pairs[row['store'], row['sku']].append(row)
    return pairs


def has_bounds(row):
    return row.get('minimum') is not None or row.get('maximum') is not None


def range_for(entries):
    lower = max((row['minimum'] for row in entries if row.get('minimum') is not None), default=None)
    upper = min((row['maximum'] for row in entries if row.get('maximum') is not None), default=None)
    return lower, upper


def active_range(rows, day):
    entries = [row for row in rows if has_bounds(row) and status(row, day) == '生效中']
    return range_for(entries)


def active_max(rows, day):
    applicable = [row for row in rows if has_bounds(row) and status(row, day) == '生效中']
    if len(unit_names(row.get('unit') for row in applicable)) > 1:
        return '单位待核'
    return range_for(applicable)[0]


def conflicted(lower, upper):
    return lower is not None and upper is not None and lower > upper


def nature(lower, upper):
    if conflicted(lower, upper):
        return '策略冲突'
    if upper == 0:
        return '停止新增补货'
    if lower is not None and upper is not None:
        return '固定目标' if lower == upper else '区间控制'
    if upper is not None:
        return '库存限制'
    return '库存保障' if lower is not None else '模型自主'


def range_text(lower, upper):
    show = lambda value: '未设置' if value is None else str(value)
    return f'{show(lower)} / {show(upper)}'


def effective_rows(policies, day):
    active = (row for row in policies if has_bounds(row) and status(row, day) == '生效中')
    return [(store, sku, active_range(rows, day), rows) for (store, sku), rows in grouped(active).items()]


def synopsis(frozen, result=None):
    items = (frozen or {}).get('items', {})
    records = [p for entries in items.values() for p in entries]
    result = result or {}
    pending = set(result.get('product_holding_identity', {}))
    pending.update(result.get('product_holding', {}).get('unmatched', {}))
    counts = Counter()
    for sku, rules in items.items():
        low, high = range_for(rules)
        counts.update({'floor':low is not None, 'ceiling':high is not None,
                       'interval':low is not None and high is not None, 'stop':high==0,
                       'conflict':conflicted(low,high)})
        if len(unit_names(p.get('unit') for p in rules if has_bounds(p))) > 1 or conflicted(low,high):
            pending.add(sku)
    for row in result.get('rows', ()):
        audit = row.get('_product_holding') or {}
        cap = row.get('_product_limit') or {}
        if cap.get('problem') or '待核' in audit.get('reason', '') or '库存单位' in audit.get('reason', ''):
            pending.add(row['E'])
    return {'stores': int(bool(records)), 'rules':len(records), 'products':len(items), **counts,
            'skus':sorted(items), 'waiting':len(pending), 'versions':sorted({p['revision'] for p in records})}


def attach(db, jobs, day):
    """Read one set of revisions for the whole run inside its read transaction."""
    from store_links import require
    require(db, jobs)
    day = end_date(day)
    if not day:
        raise ValueError('缺少商品经营策略的作业日期')
    for settings in jobs.values():
        settings.pop('product_holding', None)
    for (store, sku), rows in grouped(p for p in read(db, jobs, day) if has_bounds(p)).items():
        frozen = jobs[store].setdefault('product_holding', {'schema': 1, 'pack_rule':pack.VERSION, 'day': day, 'items': {}})
        if any(p.get('merchant') for p in rows) and 'merchant' not in frozen:
            from strategy_attainment import local_identity
            file=next((r[2] for r in db.execute('PRAGMA database_list') if r[1]=='main'),'')
            frozen['merchant']=local_identity(Path(file))[0] if file else ''
        frozen['items'][sku] = rows


def prepare_one(request, current, stores, products, day):
    before = None
    if ident := request.get('id'):
        before = current.get(ident)
        if before is None or before['revision'] != request.get('expected'):
            raise ValueError('策略版本已变化，请刷新后重新预览')
        if before.get('retirement'):
            raise ValueError('此策略已预约退出，请先到删除与撤销中核对预约')
    values = {**(before or {}), **{field: request[field] for field in FIELDS if field in request}}
    normalized = {key: text(values.get(key)) for key in ('name', 'reason')}
    normalized.update(store=code(values.get('store')), sku=code(values.get('sku')))
    if not normalized['name']:
        normalized['name'] = ('指定商品库存上下限 · '+normalized['sku'])[:100]
    if not normalized['reason'] or len(normalized['reason']) > 200 or len(normalized['name']) > 100:
        raise ValueError('请填写经营原因（1～200 字）；策略名称可留空，最多 100 字')
    normalized['enabled'] = values.get('enabled', True)
    if type(normalized['enabled']) is not bool:
        raise ValueError('启用状态无效')
    normalized.update(start=end_date(values.get('start')) or (day if before is None else before['start']),
                      end=end_date(values.get('end')))
    if not normalized['start'] or normalized['end'] and normalized['end'] < normalized['start']:
        raise ValueError('请填写有效的起止业务日期，截止日期需等于或晚于生效日期')
    for key, title in (('minimum','最低持有量'), ('maximum','最高持有量')):
        raw = values.get(key)
        amount = None if raw is None else decimal(raw, title)
        if amount is not None and (amount < 0 or amount > 2**53-1):
            raise ValueError(title+'须为可精确记录的非负库存数量')
        normalized[key] = None if amount is None else scalar(amount)
    if 'temporary' in request and (request['temporary'] is not True or before and not before.get('temporary')):
        raise ValueError('不能更改策略类型，请单独办理临时调整')
    if values.get('temporary'):
        if not normalized['end'] or not values.get('start'):
            raise ValueError('临时调整须指定起止日期')
        normalized['temporary'] = True
    if values.get('upper_mode') is not None:
        normalized['upper_mode']=pack.mode(values['upper_mode'])
    if before is None and not has_bounds(normalized):
        raise ValueError('请至少设置一侧库存限制')
    if before and any(normalized[key] != before[key] for key in ('store', 'sku')):
        raise ValueError('已保存的门店和商品身份固定，可复制策略后重新选定')
    store, sku = normalized['store'], normalized['sku']
    if isinstance(stores,dict) and isinstance(stores.get(store), dict) and stores[store].get('identity_error'):
        raise ValueError('门店身份冲突 · '+store+' · '+stores[store]['identity_error'])
    # An obsolete SKU can always be stopped, even after its catalog entry disappears.
    disabling = before and not normalized['enabled'] and all(
        normalized[key] == before.get(key) for key in ('name', 'reason', 'start', 'end', 'minimum', 'maximum'))
    if not disabling and isinstance(stores,dict):
        from store_history import strategy_issue
        if reason := strategy_issue(stores.get(store)):
            raise ValueError('门店身份待核 · '+store+' · '+reason)
    if store not in stores and not disabling:
        raise ValueError('门店身份无效 · '+store)
    product = products.get(sku, {})
    if (not product or product.get('issue')) and not disabling:
        raise ValueError('商品身份待核 · '+sku+' · '+product.get('issue', '现有商品资料无此编码'))
    if disabling:
        normalized.update(product=before['product'], unit=before['unit'])
    else:
        known_unit = unit_name(product.get('unit'))
        saved_unit = unit_name((before or {}).get('unit'))
        requested_unit = unit_name(values.get('unit'))
        if known_unit and saved_unit and known_unit != saved_unit:
            raise ValueError('库存单位已变化 · '+sku+'，请停用原策略并按核对后的单位新建')
        unit = known_unit or saved_unit or requested_unit
        if requested_unit and requested_unit != unit:
            raise ValueError('库存单位与已留存资料不一致 · '+sku+' · 当前 '+unit)
        if len(unit) > 24:
            raise ValueError('库存单位名称最多 24 字 · '+sku)
        normalized.update(product=product.get('name') or sku, unit=unit)
    return before, normalized


def after_end(day):
    if day and day < '9999-12-31':
        return (date.fromisoformat(day) + timedelta(days=1)).isoformat()
    return None


def boundaries(rows):
    for row in rows:
        if row['enabled'] and has_bounds(row):
            yield row['start']
            if until := after_end(row['end']):
                yield until


def transitions(before, after, day):
    changes = []
    for moment in sorted({day, *boundaries(before), *boundaries(after)}):
        old, new = active_range(before, moment), active_range(after, moment)
        if old != new:
            changes.append((moment, old, new))
    return changes


def conflicts_in(rows, edited=()):
    active = [row for row in rows if row['enabled'] and has_bounds(row)]
    edited = set(edited)
    dates = sorted(set(boundaries(active)))
    conflicts = []
    for i, day in enumerate(dates):
        members = [row for row in active if status(row, day) == '生效中']
        lower, upper = range_for(members)
        if not conflicted(lower, upper) or (edited and not any(id(row) in edited for row in members)):
            continue
        end = (date.fromisoformat(dates[i+1]) - timedelta(days=1)).isoformat() if i+1 < len(dates) else None
        sources = [row for row in members if row.get('minimum')==lower or row.get('maximum')==upper]
        conflicts.append({'start':day, 'end':end, 'lower':lower, 'upper':upper, 'sources':sources})
    return conflicts


def pair_version(rows):
    return tuple(sorted((p['id'], p['revision']) for p in rows))


def maintenance_request(request, by_pair, day):
    # Match existing intervals only when the Excel operation allows it.
    if not request.get('import_match') and 'pair_version' not in request:
        return request
    pair = code(request.get('store')), code(request.get('sku'))
    previous = [p for p in by_pair.get(pair, ()) if not p.get('closed_by')]
    if 'pair_version' in request and request['pair_version'] != pair_version(by_pair.get(pair, ())):
        raise ValueError('本组合已有变更，请刷新后重新核对')
    if request.get('import_match') == '批量停用':
        raise ValueError('批量停用需匹配一条当前有效策略；请到单店或单商品视图核对具体策略版本')
    if not request.get('import_match') or request.get('id'):
        return request
    if not request.get('end') and (not request.get('start') or request['start'] <= day):
        matches = [p for p in previous if p['enabled'] and p['start'] <= day and not p['end']]
        if not matches and any(status(p, day) == '生效中' for p in previous):
            raise ValueError('已有生效的临时或重叠策略，请填写编号版本，或明确选择新增')
    else:
        interval = request.get('start') or day, request.get('end')
        matches = [p for p in previous if p['enabled'] and not p.get('temporary') and (p['start'], p['end']) == interval]
    if len(matches) > 1:
        raise ValueError('同一组合匹配多条已有策略，请填写明确的策略编号和版本')
    if not matches and request.get('import_match') == '修改':
        raise ValueError('未匹配可修改的策略，请填写原策略编号和版本')
    if matches:
        old = matches[0]
        return {**request, 'id':old['id'], 'expected':old['revision']}
    return request


def prepare(policies, requests, stores, products, day, *, cancel=None):
    current = {row['id']: row for row in policies}
    by_pair = grouped(policies)
    notices, revisions, touched, changes = [], [], set(), []
    identifiers, keys = Counter(), Counter()
    for index, request in enumerate(requests, 1):
        if not index%512:
            checkpoint(cancel)
        line = request.get('line', index)
        try:
            request = maintenance_request(request, by_pair, day)
            before, value = prepare_one(request, current, stores, products, day)
            if before and (before.get('managed') or before.get('closed_by')) or any(
                    x.get('managed') and x['enabled'] and overlap(value,x)
                    for x in by_pair.get((value['store'],value['sku']),())):
                raise ValueError('已纳入常态或已交接的历史记录，请到「按策略管理」核对，不能叠加覆盖')
            if before:
                identifiers[before['id']] += 1
            identity = (value['store'], value['sku'], value['name'].casefold(), value['start'], value['end'],
                        value['enabled'], value['minimum'], value['maximum'], value.get('temporary'))
            keys[identity] += 1
            revisions.append((line, before, value, identity))
        except (TypeError, ValueError, OverflowError) as exc:
            notices.append({'line': line, 'store': text(request.get('store')), 'sku': text(request.get('sku')), 'reason': str(exc)})
    for line, before, value, identity in revisions:
        pair = value['store'], value['sku']
        duplicate = (identifiers[before['id']] > 1 if before else keys[identity] > 1)
        already = not before and any(
            all(old.get(key) == value.get(key) for key in FIELDS) for old in by_pair.get(pair, ()))
        if duplicate or already:
            notices.append({'line': line, 'store': pair[0], 'sku': pair[1],
                            'reason': '同一策略重复填写' if duplicate else '相同策略已保存，请从原策略进入编辑'})
            continue
        touched.add(pair)
        if before is None or any(before.get(key) != value.get(key) for key in FIELDS):
            changes.append({'line': line, 'before': before, 'values': value})
    after = {key: list(by_pair[key]) for key in touched}
    for change in changes:
        value, before = change['values'], change['before']
        rows = after[value['store'], value['sku']]
        if before:
            rows.remove(before)
        rows.append(value)
    rows = []
    change_by_pair = defaultdict(list)
    for change in changes:
        value = change['values']
        change_by_pair[value['store'],value['sku']].append(change)
    # Only the calendar of a new, stand-alone rule can be shared. Identity,
    # permissions, duplicates and prior versions have been checked for each row.
    fresh_ranges = {}
    for idx, (store, sku) in enumerate(sorted(touched)):
        if not idx%512:
            checkpoint(cancel)
        pair = store, sku
        old, new = by_pair[pair], after[pair]
        fresh_key = None
        old_mode,_=pack.source([r for r in old if status(r,day)=='生效中'])
        new_mode,mixed_mode=pack.source([r for r in new if status(r,day)=='生效中'])
        modes=dict(old_mode=old_mode,upper_mode=new_mode,mode_conflict=mixed_mode)
        if not old and len(new) == 1:
            rule = new[0]
            fresh_key = (rule['enabled'], rule['start'], rule['end'], rule['minimum'], rule['maximum'])
            if fresh_key in fresh_ranges:
                lo, hi, span, effective = fresh_ranges[fresh_key]
                rows.append({**modes,'store':store, 'sku':sku, 'existing':old, 'overlap':[],
                             'before':None, 'after':lo, 'upper_before':None, 'upper_after':hi,
                             'conflicts':[], 'range_changes':list(span), 'effective_changes':list(effective)})
                continue
        modified = [change['values'] for change in change_by_pair[pair]]
        conflicts = []
        for value in modified:
            if value['enabled']:
                conflicts.extend(other for other in new if other is not value and other['enabled'] and overlap(value, other))
        cited = {d.get('id') or (d['name'], d['start'], d['end']): d for d in conflicts}
        for change in change_by_pair[pair]:
            value = change['values']
            if any(other is not value and exclusive(value,other) for other in new):
                reason = ('临时策略期间重叠，请核对原临时安排' if value.get('temporary') else
                          '同一店品常规策略有效期重叠，请修改原策略或使用有起止日期的临时调整')
                notices.append(dict(line=change['line'], store=store, sku=sku, reason=reason))
        enabled_changes = [id(value) for value in modified if value['enabled'] and has_bounds(value)]
        problems = conflicts_in(new, enabled_changes) if enabled_changes else []
        for issue in problems:
            named = '、'.join(p['name'] + (f" V{p['revision']:03d}" if p.get('revision') else '（本次）')
                             for p in issue['sources'])
            reason = (f"库存上下限冲突 · 下限 {issue['lower']} > 上限 {issue['upper']} · "
                      f"{issue['start']} 至 {issue['end'] or '长期'} · {named}。请返回调整对应策略或有效期。")
            notices.append({'line':change_by_pair[pair][0]['line'], 'store':store,'sku':sku,'reason':reason})
        low_before, high_before = active_range(old, day)
        low_after, high_after = active_range(new, day)
        timeline = transitions(old, new, day)
        rows.append({**modes,'store':store, 'sku':sku, 'existing':old, 'overlap':list(cited.values()),
                     'before':low_before, 'after':low_after, 'upper_before':high_before,'upper_after':high_after,
                     'conflicts':problems, 'range_changes':timeline,
                     'effective_changes':[(d,a[0],b[0]) for d,a,b in timeline if a[0]!=b[0]]})
        if fresh_key is not None and not problems and len(fresh_ranges) < 2048:
            fresh_ranges[fresh_key] = (low_after, high_after, tuple(timeline), tuple(rows[-1]['effective_changes']))
    return {'day': day, 'requests': requests, 'notices': notices, 'changes': changes, 'pairs': rows}


class Repository:
    def __init__(self, path):
        self.path = Path(path)

    def list(self, stores=None, day=None, *, sku=None, requests=None, as_of=None):
        with closing(read_connection(self.path)) as db:
            return read(db, stores, day, sku=sku, requests=requests, as_of=as_of)

    def configured(self, day, store=None, field=None):
        if field not in (None,'minimum','maximum'):
            raise ValueError('无效的商品限制字段')
        with closing(read_connection(self.path)) as db:
            if not exists(db):
                return set()
            sql = f'SELECT DISTINCT sku FROM {TABLE} WHERE enabled=1 AND starts<=? AND (ends IS NULL OR ends>=?) AND (json_extract(payload, \'$.minimum\') IS NOT NULL OR json_extract(payload, \'$.maximum\') IS NOT NULL)'
            args = (day, day)
            if field is not None:
                # A temporary term can create or clear one side without a ledger write on expiry.
                sql = sql.replace('DISTINCT sku','sku,payload')
            if store is not None:
                sql += ' AND store=?'
                args += (store,)
            if field is None:
                return {sku for sku, in db.execute(sql,args)}
            from strategy_plan import current
            selected=set()
            for sku,payload in db.execute(sql,args):
                entry=loads(payload)
                if plan:=entry.get('managed'):
                    event=current(plan,day)
                    value={**plan['base'],**plan['own'],**(event['terms'] if event else {})}.get(field)
                else:value=entry.get(field)
                if value is not None:selected.add(sku)
            return selected

    def scoped_keys(self, axis):
        if axis not in ('store', 'sku'):
            raise ValueError('商品策略查询范围无效')
        with closing(read_connection(self.path)) as db:
            if not exists(db):
                return set()
            return {key for key, in db.execute(f"SELECT DISTINCT {axis} FROM {TABLE} WHERE COALESCE(json_extract(payload,'$.retirement.on'),'9999-12-31')>?",(today(),))}

    def active_stores(self, day):
        with closing(read_connection(self.path)) as db:
            if not exists(db):
                return set()
            return {key for key, in db.execute(f'''SELECT DISTINCT store FROM {TABLE}
                WHERE enabled=1 AND starts<=? AND (ends IS NULL OR ends>=?)
                AND (json_extract(payload, '$.minimum') IS NOT NULL
                     OR json_extract(payload, '$.maximum') IS NOT NULL)''', (day, day))}

    def history(self, ident):
        with closing(read_connection(self.path)) as db:
            if not db.execute("SELECT 1 FROM sqlite_schema WHERE name='product_holding_versions'").fetchone():
                return []
            return [loads(payload) for payload, in db.execute(
                'SELECT payload FROM product_holding_versions WHERE id=? ORDER BY revision DESC', (ident,))]

    def preview(self, requests, stores, products, day=None):
        return prepare(self.list(requests=requests), requests, stores, products, day or today())

    def save(self, proposal, stores, products, operator, source=None, progress=lambda _: None, cancel=None, *, finalize=None, preflight=None, record_unchanged=False):
        operator = text(operator)
        if not operator or len(operator) > 60:
            raise ValueError('请填写维护人员（1～60 字）')
        if proposal['notices']:
            raise ValueError('存在待修正的导入或维护记录，请先核对')
        if not proposal['changes'] and not (record_unchanged and source and finalize and preflight):
            return []
        stamp = now()
        from store_history import require_strategy
        with transaction(self.path, cancel, operation='product_holding.save', progress=progress) as db:
            from store_links import require
            require(db, (r['values']['store'] for r in proposal['changes']))
            require_strategy(db, (r['values']['store'] for r in proposal['changes']
                                  if r['values']['enabled']), stores)
            if preflight is not None:
                preflight(db)
            latest = prepare(read(db, requests=proposal['requests']), proposal['requests'], stores, products, proposal['day'], cancel=cancel)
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
            from strategy_lifecycle import binding, record_batch
            tenant = binding(self.path)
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
                if before and before.get('merchant') and before['merchant'] != tenant:
                    raise Conflict('策略企业不符，请恢复正确的本地资料')
                if tenant:
                    entry['merchant'] = tenant
                proof = (products.get(entry['sku'], {}).get('unit_evidence') if entry['enabled'] else None)
                proof = proof or (before or {}).get('unit_evidence')
                if proof:
                    entry['unit_evidence'] = proof
                if source_info:
                    entry['source'] = {**source_info, 'line': change['line']}
                write_version(db,entry)
                saved.append(entry)
            guard_versions(db, [p['id'] for p in saved])
            if finalize is not None:
                finalize(db, saved, stamp)
            elif saved:
                record_batch(db, saved, stamp, operator, tenant)
            return saved


def write_version(db,entry):
    ident,revision=entry["id"],entry["revision"]
    payload = dumps(entry)
    # Keep the contractual dates in the evidence. Index only the remaining
    # eligibility, including for the SQL-only configured / active store queries.
    last = entry['end']
    if entry.get('retirement'):
        prior = (date.fromisoformat(entry['retirement']['on']) - timedelta(days=1)).isoformat()
        last = min(last or prior, prior)
    db.execute('INSERT INTO product_holding_versions VALUES(?,?,?)', (ident, revision, payload))
    db.execute(f'''INSERT INTO {TABLE} VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET
                enabled=excluded.enabled, starts=excluded.starts, ends=excluded.ends,
                revision=excluded.revision, payload=excluded.payload''',
               (ident, entry['store'], entry['sku'], entry['enabled'], entry['start'],
                last, revision, payload))
