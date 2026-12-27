"""Immutable store cuts for strategy what-if work. Read scheduled inputs lazily."""
from collections import defaultdict
from contextlib import closing
from hashlib import sha256
from typing import NamedTuple
import json
import pickle

from product_strategy_impact import source_day
from result_semantics import numeric
from runtime_support import checkpoint
from scheduled_snapshots import AdoptedRows, Reference, Rows, identity_for
from strategy_trial_store import MODEL, packed, signature
from version_info import MODEL_VERSION
from strategy_valuation import versions
from work_repository import read_connection


def canonical(value):
    """Prefer content over shared object identity. Fallback only hashes, never loads pickle."""
    try:
        return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False, allow_nan=False).encode()
    except (TypeError, ValueError):
        return pickle.dumps(value, protocol=5)


def proof(value):
    return sha256(canonical(value)).hexdigest()


def ref_guard(ref, store, prefix):
    if prefix=='input' and hasattr(ref,'guard'):
        return ref.guard(store)
    # Older in-memory adapters use the store key itself for a pinned result.
    allowed = {prefix+':'+store} | ({store} if prefix=='result' else set())
    if not isinstance(ref, Reference) or ref.name not in allowed:
        raise ValueError(store+' 的原任务引用不属于本店')
    with closing(read_connection(ref.path)) as db:
        row = db.execute('SELECT digest FROM scheduled_values WHERE run_id=? AND name=?',
                         (ref.run, ref.name)).fetchone()
    if not row or row[0] != ref.digest:
        raise ValueError(store+(' 定时结果依据已变化' if prefix=='result' else ' 定时输入依据已变化')+'，请核对原任务')
    return ref.run, ref.name, ref.digest


def model_settings(result):
    settings = dict(result.get('effective_settings') or {})
    settings.pop('product_holding', None)
    return settings


def pinned_settings(ref):
    """Use only the verified parameter section after hashing the full result at inventory indexing."""
    from storage_chunks import load
    with closing(read_connection(ref.path)) as db:
        row=db.execute('SELECT digest,payload FROM scheduled_values WHERE run_id=? AND name=?',
                       (ref.run,ref.name)).fetchone()
        if not row or row[0]!=ref.digest:
            raise ValueError('原作业计算依据已变化，请重新核对')
        path=('effective_settings',)
        values=load(row[1],db,expected=ref.digest,paths=[path])
        return model_settings({'effective_settings':values.get(path)})


def routed_local(row):
    meta = row.get('_meta') or {}
    route = meta.get('routing') or {}
    return (row.get('_source') == '地采商品' and route.get('blocked')
            and row.get('AU') == route.get('assigned') == '地采'
            and meta.get('blocking') == ['待补商品资料'])


def source_shape(rows, store):
    seen, errors = set(), []
    amounts = []
    for row in rows:
        k = row.get('E')
        if not k or row.get('B') != store or k in seen:
            errors.append(str(k or '缺编码')+' 来源重复或门店不一致')
        seen.add(k)
        meta = row.get('_meta') or {}
        if (not row.get('_source') or row.get('_signing_block') or (meta.get('blocking') and not routed_local(row))
            or not row.get('AU') or not row.get('G')):
            errors.append(str(k)+' 归属、身份或计量待核')
        if row.get('_source')=='资料匹配' and not row.get('_signing_block'):
            if not numeric(row.get('BD')) or row['BD']<=0:
                errors.append(str(k)+' 有效出库步长待核')
            elif not numeric(row.get('K')) or not numeric(row.get('L')):
                errors.append(str(k)+' 可用库存或有效在途待核')
        amounts.append((row.get('B'), k, row.get('G'), row.get('AU'), row.get('_source'),
                        row.get('H'), row.get('I'), row.get('J'), row.get('K'), row.get('L'),
                        row.get('BD'), row.get('V'), meta.get('product_revision'),
                        (meta.get('routing') or {}).get('assigned'), meta.get('export_row')))
    return signature(amounts), (errors[0] if errors else '')


def head_for(result, store, day):
    if not result:
        return {}
    rows = result.get('rows', ())
    settings = model_settings(result)
    model = result.get('version',{}).get('model_version')
    day_read = source_day(result, store)
    shape, problem = source_shape(rows, store)
    if result.get('store',store) != store or day != day_read:
        problem = '业务日或门店与原作业不一致'
    elif not rows or not settings.get('warehouses') or model != MODEL_VERSION:
        problem = '缺可核验的原始输入、有效参数或对应模型'
    elif (result.get('new_products') or {}).get('manual') and not settings.get('monthly_first_fill'):
        problem = '需核对原新品首铺依据'
    return dict(shape=shape, count=len(rows), issue=problem, settings=proof(settings),editions=versions(rows),
                business_day=day_read, model=model, manual=bool(result.get('preissue')),
                settings_fields={k:proof(v) for k,v in settings.items()})


class RefSlice(NamedTuple):
    ref: Reference
    path: tuple
    count: int


def cut(data, selected, path, assign, cancel):
    if isinstance(data, Rows):
        for s in selected:
            ref, n = data.parts.get(s, (None, 0))
            if isinstance(ref, Reference) or getattr(ref,'frozen_daily',False):
                assign(s, RefSlice(ref, tuple(data.path), n))
            elif isinstance(ref, AdoptedRows):
                assign(s, ref.values)
            elif ref is not None:
                assign(s,list(data.for_stores((s,))))
    else:
        grouped = defaultdict(list)
        for i, entry in enumerate(data or ()):
            if i % 1024 == 0:
                checkpoint(cancel)
            s = entry[0].get('B')
            if s in selected:
                grouped[s].append(entry)
        for s, items in grouped.items():
            assign(s, items)


def capture(loaded, selected, cancel=None):
    """No iteration of a full Rows and no N x M scans of normalized data."""
    selected = set(selected)
    if not loaded or not selected:
        return {}
    data = {s:dict(normalized=[]) for s in selected}
    common = {key:loaded[key] for key in ('config','catalogs','supply_route') if key in loaded}
    for s, part in data.items():
        part.update(common, stores={s:loaded.get('stores',{}).get(s,s)})
        part['blocked'] = {s:loaded['blocked'][s]} if loaded.get('blocked',{}).get(s) else {}
        intake = loaded.get('intake') or loaded.get('import_audit') or {}
        files = []
        for item in intake.get('files', ()):
            verify = item.get('verified_stores') or {}
            if not verify or s in verify:
                files.append({**item, 'verified_stores':{s:verify[s]} if s in verify else {}})
        part['import_audit'] = {'files':files}
        part['hashes'] = {f['path']:loaded['hashes'][f['path']] for f in files
                          if f.get('path') in loaded.get('hashes',{})}
        if not files or not any(f.get('path') for f in files):
            part['hashes'] = loaded.get('hashes',{})
    cut(loaded.get('normalized'), selected, 'normalized',
        lambda s, v:data[s].update(normalized=v), cancel)
    for wh, vals in (loaded.get('warehouse_rows') or {}).items():
        for part in data.values():
            part.setdefault('warehouse_rows', {})[wh] = []
        cut(vals, selected, wh, lambda s, v:data[s]['warehouse_rows'].update({wh:v}), cancel)
    return data


def input_stamp(part, store, cancel=None):
    if not part or not part.get('normalized'):
        raise ValueError('缺本店整店源行')
    if part.get('blocked',{}).get(store):
        raise ValueError('本店原始资料仍有重复冲突')
    raw = part['normalized']
    fields = {k:v for k,v in part.items() if k not in ('normalized','warehouse_rows')}
    if fields.get('import_audit',{}).get('files'):
        days = source_day(fields, store)
    else:
        days = None
    refs = {}
    def stamp(rows):
        if isinstance(rows, RefSlice):
            if rows.ref not in refs:
                refs[rows.ref] = ref_guard(rows.ref, store, 'input')
            return refs[rows.ref], rows.count, rows.path
        h = sha256()
        for i in range(0,len(rows),400):
            checkpoint(cancel)
            h.update(canonical(rows[i:i+400]))
        return len(rows),h.hexdigest()
    signed = proof((fields, stamp(raw), {k:stamp(v) for k,v in part.get('warehouse_rows',{}).items()}))
    lengths = [v.count if isinstance(v,RefSlice) else len(v) for v in
               (raw,*part.get('warehouse_rows',{}).values())]
    return signed,max(lengths),days


def expand(part, store):
    memo = {}
    def native(rows):
        if isinstance(rows, RefSlice):
            if rows.ref not in memo:
                memo[rows.ref] = rows.ref.read()
            data = memo[rows.ref]
            for k in rows.path:
                data = data[k]
            if len(data)!=rows.count:
                raise ValueError('原任务门店行数已变化')
        else:
            data = rows
        if any(pair[0].get('B')!=store for pair in data):
            raise ValueError('原任务包含其他门店行')
        return data
    ready = dict(part,normalized=native(part['normalized']))
    if part.get('warehouse_rows'):
        ready['warehouse_rows'] = {k:native(v) for k,v in part['warehouse_rows'].items()}
    return ready
