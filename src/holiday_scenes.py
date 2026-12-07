"""Published store/SKU holiday rules and signed quantities in the workbench database."""
from collections import defaultdict
from datetime import date
import csv
import hashlib
import io
import json
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

from special_plans import connection, exists
from work_repository import Conflict, dumps

COLUMNS = ('日期', '门店编码', '商品编码', '类型', '销量')
SCENES = 'holiday_scenes'
ORDERS = 'holiday_scene_orders'


def amount(value):
    try:
        result = Decimal(str(value))
    except ArithmeticError as exc:
        raise ValueError('数量或百分比无效') from exc
    if not result.is_finite():
        raise ValueError('数量或百分比无效')
    return result


def read_history(path):
    raw = Path(path).read_bytes()
    reader = csv.DictReader(io.StringIO(raw.decode('utf-8-sig')))
    if not set(COLUMNS).issubset(reader.fieldnames or []):
        raise ValueError('销量参照需要列 ' + '、'.join(COLUMNS))
    groups = defaultdict(dict)
    for i, row in enumerate(reader, 2):
        try:
            store, sku = (row[k].strip() for k in COLUMNS[1:3])
            day = date.fromisoformat(row['日期'].strip()).isoformat()
            kind = row['类型'].strip()
            qty = amount(row['销量'])
            if not store or not sku or qty < 0 or kind not in ('平日', '历史活动'):
                raise ValueError('请核对编码、类型和非负销量')
            if day in groups[store, sku]:
                raise ValueError('同店同款同日重复')
            groups[store, sku][day] = [kind, str(qty)]
        except (AttributeError, ValueError) as exc:
            raise ValueError(f'销量参照第 {i} 行 · {exc}') from exc
    return groups, hashlib.sha256(raw).hexdigest()


def reference(series, cutoff):
    weekdays = [[] for _ in range(7)]
    events = []
    for day, (kind, qty) in series.items():
        if day >= cutoff:
            raise ValueError('参照日期须早于最早备货日 · '+day)
        w = date.fromisoformat(day).weekday()
        if kind == '平日':
            weekdays[w].append(amount(qty))
        else:
            events.append((w, amount(qty)))
    rates = [sum(q) / len(q) if q else None for q in weekdays]
    growth = None
    if events and all(rates[w] is not None for w, q in events):
        base = sum(rates[w] for w, q in events)
        if base > 0:
            growth = float(((sum(q for w, q in events) / base-1)*100).quantize(Decimal('.01')))
    return [float(r) if r is not None else None for r in rates], growth


def all_scenes(db):
    if not exists(db, SCENES):
        return []
    rows = db.execute('SELECT s.body FROM holiday_scenes s JOIN '
                      '(SELECT id,MAX(version) v FROM holiday_scenes GROUP BY id) h '
                      'ON h.id=s.id AND h.v=s.version ORDER BY s.rowid DESC')
    return [json.loads(body) for body, in rows]


def save(path, body):
    title = body['title'].strip()
    prep, start, end = [date.fromisoformat(body[k]) for k in ('prep','start','end')]
    if not title or not prep <= start <= end or not body['lines']:
        raise ValueError('请填写名称、有效的备货和活动日期，并添加店品')
    keys = set()
    for line in body['lines']:
        key = (line['store'], line['sku'])
        pct = amount(line['pct'])
        minimum = amount(line.get('minimum',0))
        if line.get('basis','history') not in ('neutral','history'):
            raise ValueError('请选择本轮去趋势日常或历史平日对照')
        if not all(key) or key in keys or pct < -100 or minimum < 0 or not (pct or minimum):
            raise ValueError('店品重复或幅度无效 · '+str(key))
        keys.add(key)
        if line.get('basis','history') != 'history' or not pct:
            continue
        rates = line.get('rates') or [None]*7
        if len(rates) != 7 or any(r is not None and amount(r) < 0 for r in rates):
            raise ValueError('平日销量参照无效')
        if line.get('last_reference','') >= body['prep']:
            raise ValueError('参照日期须早于最早备货日')
    with connection(path, True) as db:
        db.execute('CREATE TABLE IF NOT EXISTS holiday_scenes '
                   '(id TEXT, version INTEGER, body TEXT NOT NULL, PRIMARY KEY(id,version))')
        scene_id = body.get('id') or uuid4().hex
        version = int(body.get('version',0))
        previous = db.execute('SELECT MAX(version) FROM holiday_scenes WHERE id=?',(scene_id,)).fetchone()[0]
        if (previous or 0) != version:
            raise Conflict('场景已在其他窗口修订，请重新打开')
        if body.get('enabled', True):
            for other in all_scenes(db):
                if other['id'] == scene_id or not other['enabled'] or other['end'] < body['start'] or other['start'] > body['end']:
                    continue
                overlap = next((r for r in other['lines'] if (r['store'],r['sku']) in keys), None)
                if overlap:
                    raise ValueError(f"与「{other['title']}」活动日重合 · {overlap['store']} / {overlap['sku']}，请调整范围或停用原场景")
        saved = {**body, 'id':scene_id,'version':version+1,'enabled':body.get('enabled',True),'title':title}
        db.execute('INSERT INTO holiday_scenes VALUES(?,?,?)',(scene_id,version+1,dumps(saved)))
        return saved


def signed(db, head):
    if not exists(db, ORDERS):
        return {}
    row = db.execute('SELECT body FROM holiday_scene_orders WHERE oid=? AND warehouse=? AND revision=?',
                     (head['oid'],head['warehouse'],head['revision'])).fetchone()
    return json.loads(row[0]) if row else {}


def previous(db, stores, day, first):
    if not exists(db, ORDERS):
        return {}
    # Same-day reissues replace the same normal order. Other business days own distinct orders.
    rows = db.execute("""SELECT l.oid,l.warehouse,l.revision,l.number,l.day,r.identity_digest,h.child_revision,l.store,l.body
        FROM holiday_scene_orders l JOIN warehouse_execution_heads h
        ON h.oid=l.oid AND h.warehouse=l.warehouse AND h.source_revision=l.revision
        JOIN warehouse_execution_revisions r ON r.oid=l.oid AND r.warehouse=l.warehouse AND r.source_revision=l.revision
        WHERE h.state='active' AND l.day>=? AND l.day<? AND l.store IN (SELECT value FROM json_each(?))
        ORDER BY l.day,l.number,l.oid,l.warehouse""",
        (first,day,json.dumps(list(stores))))
    from policy_progress import stages
    result = defaultdict(list)
    for oid, wh, rev, num, when, digest, child, store, body in rows:
        head = dict(oid=oid,warehouse=wh,revision=rev,number=num,day=when,digest=digest,child_revision=child,store=store)
        state, quantities = stages(db,head)
        for sku, line in json.loads(body).items():
            if head.get('policy_received'):
                continue
            actual = None if quantities is None else quantities.get(sku, None if state=='依据待核' else 0)
            if 'quantity' in line:
                quantity = line['quantity'] if quantities is None else actual
                if quantity is None or amount(quantity) > 0:
                    result[store,sku].append(dict(id=None,warehouse=wh,number=num,state=state,
                                                  quantity=None if quantity is None else float(quantity)))
            remaining = line['gain'] if actual is None else min(line['gain'],max(0,float(actual)-line['ordinary']))
            for claim in line['claims']:
                used = min(claim['quantity'],remaining)
                if used:
                    result[store,sku].append(dict(id=claim['id'],warehouse=wh,number=num,state=state,used=used))
                    remaining -= used
    return result


def attach_prior(entry, records):
    entry['prior'] = {}
    if entry.get('minimum'):
        entry['holding_prior'] = {}
    for record in records:
        if record['id'] == entry['id']:
            entry['prior'].setdefault(record['warehouse'],[]).append(record)
        elif record['id'] is None and entry.get('minimum'):
            entry['holding_prior'].setdefault(record['warehouse'],[]).append(record)


def freeze(db, jobs, day):
    active = [b for b in all_scenes(db) if b['enabled'] and b['prep'] <= day <= b['end']]
    if not active:
        return
    in_flight = previous(db,jobs,day,min(b['prep'] for b in active))
    for b in active:
        for row in b['lines']:
            if row['store'] not in jobs:
                continue
            store, sku = row['store'], row['sku']
            entry = {k:b[k] for k in ('id','version','title','prep','start','end')}
            entry.update(row)
            attach_prior(entry, in_flight.get((store,sku),()))
            frozen = jobs[store].setdefault('holiday_scenes',{'day':day,'items':{}})
            frozen['items'].setdefault(sku,[]).append(entry)


def publish(db,result,heads,day):
    from result_semantics import order_quantity
    if not result.get('holiday_scene'):
        return
    db.execute('CREATE TABLE IF NOT EXISTS holiday_scene_orders '
               '(oid TEXT,warehouse TEXT,revision INTEGER,store TEXT,day TEXT,number TEXT,body TEXT,PRIMARY KEY(oid,warehouse,revision))')
    db.execute('CREATE INDEX IF NOT EXISTS holiday_scene_store_day ON holiday_scene_orders(store,day)')
    store = result['store']
    frozen = result['effective_settings']['holiday_scenes']['items']
    first = min(item['prep'] for items in frozen.values() for item in items)
    outstanding = previous(db,(store,),day,first)
    for head in heads:
        body = {}
        for row in result['rows']:
            info = row.get('_holiday_scene') or {}
            if row.get('AU') != head['warehouse'] or not info:
                continue
            q = order_quantity(row)
            if not isinstance(q,(float,int)) or q <= 0:
                continue
            gain = min(info['gain'], max(0,q-info['ordinary'])) if info['gain'] else 0
            floors = any('holding_prior' in p for p in info['parts'])
            if not (gain or floors):
                continue
            records = [p for p in outstanding.get((store,row['E']),()) if p['warehouse']==head['warehouse']]
            claims = []
            remaining = amount(gain)
            positive = []
            for part in info['parts']:
                weight = max(0,part.get('delta',0)) + part.get('floor_added',0)
                if weight:
                    positive.append((part['id'], amount(weight)))
                changed = bool(weight) and [p for p in records if p['id']==part['id']] != part['prior']
                if 'holding_prior' in part:
                    changed |= [p for p in records if p['id'] is None] != part['holding_prior']
                if changed and not signed(db,head):
                    raise Conflict('原仓单场景进度已变化，请重新计算后签发 · '+row['E'])
            for i, (scene_id, weight) in enumerate(positive):
                assigned = remaining if i+1==len(positive) else min(remaining,weight)
                if assigned:
                    claims.append(dict(id=scene_id,quantity=float(assigned)))
                    remaining -= assigned
            if remaining:
                raise Conflict('场景追加件数无法逐项对账')
            body[row['E']] = dict(ordinary=info['ordinary'],gain=gain,claims=claims)
            if info.get('calculation_version') == 2:
                body[row['E']]['quantity'] = q
        if body:
            existing = signed(db,head)
            if existing and existing != body:
                raise Conflict('同一签发版本的场景分配已变化')
            if not existing:
                db.execute('INSERT INTO holiday_scene_orders VALUES(?,?,?,?,?,?,?)',
                           (head['oid'],head['warehouse'],head['revision'],result['store'],day,head['number'],dumps(body)))
