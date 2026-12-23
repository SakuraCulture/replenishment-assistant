"""Versioned store-specific subtractions from the frozen supply route."""
import json
from contextlib import closing

from admission import digest
from app_defaults import WAREHOUSES
from work_repository import Conflict, dumps, now, read_connection


def seal(store, version, items):
    body = dict(store=store, version=version, items=items)
    return dict(body, checksum=digest(body))


def checked(store, snapshot):
    if snapshot is None:
        return {}
    try:
        v, items = snapshot['version'], snapshot['items']
        if (type(v) is int and v > 0 and isinstance(items, dict)
                and all(isinstance(k, str) and k.strip() == k and k and ws
                        and ws == [w for w in WAREHOUSES if w in ws] for k, ws in items.items())
                and snapshot == seal(store, v, items)):
            return items
    except (KeyError, TypeError, ValueError):
        pass
    raise ValueError(f'{store} 分仓禁供依据不完整，请核对原版本')


def read(db, stores=None):
    tables = db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name IN "
                        "('supply_heads','supply_changes')").fetchall()
    if not tables:
        return {}
    if len(tables) != 2:
        raise ValueError('分仓禁供记录不完整，请恢复原资料')
    result = {}
    for s, v, payload, last in db.execute("""
        WITH latest AS (SELECT store,max(version) AS v FROM supply_changes GROUP BY store)
        SELECT s.store,h.version,h.payload,l.v FROM
          (SELECT store FROM supply_heads UNION SELECT store FROM latest) s
        LEFT JOIN supply_heads h ON h.store=s.store LEFT JOIN latest l ON l.store=s.store"""):
        if stores is not None and s not in stores:
            continue
        try:
            item = json.loads(payload)
            checked(s, item)
            if v != last or item['version'] != v:
                raise ValueError()
        except (TypeError, ValueError, KeyError) as exc:
            raise ValueError(f'{s} 分仓禁供记录或版本异常，未继续计算') from exc
        result[s] = item
    return result


def records(path, stores=None):
    with closing(read_connection(path)) as db:
        db.execute('BEGIN')
        return read(db, stores)


def attach(db, jobs):
    heads = read(db, jobs)
    for s, settings in jobs.items():
        settings.pop('supply_exceptions', None)
        if heads.get(s, {}).get('items'):
            settings['supply_exceptions'] = heads[s]


def filtered(sku, primary, secondary, items):
    route = tuple(w for w in (primary, secondary) if w)
    blocked = items.get(sku, ())
    return tuple(w for w in route if w not in blocked)


def local(pair):
    # Keep sales and identity. No warehouse price, pack, eligibility or newness.
    d, m = pair
    row = {k: d[k] for k in (*'ABCDEFGHIJKLMNPT', 'AT') if k in d}
    row.update(_source='地采商品', AU='地采', AV='未提供', O=None, V=None, S=None,
               U=None, AB=None, AC=None, AD=None)
    meta = {k: m[k] for k in ('export_row', 'export_status', 'export_updated', 'store_consumable',
                                'medical_sources') if k in m}
    blocks = [b for b in m.get('blocking', ()) if not b.startswith('未配置的商品分类') and b != '待补商品资料']
    meta.update(match='资料未匹配', product_row=None, category=None, notes=[], blocking=['待补商品资料', *blocks])
    return row, meta


def edit(path, pairs, warehouses, release, progress=None, cancel=None):
    from purchase_io import code
    from runtime_support import checkpoint
    pairs = list(dict.fromkeys(pairs))
    if not pairs or not warehouses or not set(warehouses) <= set(WAREHOUSES):
        raise ValueError('请选择门店、商品及要办理的仓')
    current = records(path, {s for s, k in pairs})
    lines = []
    for s, k in pairs:
        checkpoint(cancel)
        if code(s) != s or code(k) != k:
            raise ValueError('门店和商品编码必须为完整文本')
        before = current.get(s, {}).get('items', {}).get(k, [])
        after = [w for w in WAREHOUSES if (not release if w in warehouses else w in before)]
        lines.append((s, k, before, after))
    return current, lines


def commit(path, expected, lines, operator, reason, progress=None, cancel=None):
    from storage_chunks import backup_before_write
    from workbench_writer import transaction
    from runtime_support import checkpoint
    if not operator.strip() or not reason.strip():
        raise ValueError('请填写经办人和原因')
    changes = {}
    for s, k, before, after in lines:
        if before != after:
            changes.setdefault(s, {})[k] = [before, after]
    if changes:
        backup_before_write(path, lambda _: None)
    checkpoint(cancel)
    with transaction(path) as db:
        if read(db, {s for s, *_ in lines}) != expected:
            raise Conflict('分仓禁供已在其他窗口更新，请重新预览')
        if not changes:
            return 0
        db.execute('CREATE TABLE IF NOT EXISTS supply_heads(store TEXT PRIMARY KEY,version INTEGER,payload TEXT)')
        db.execute('CREATE TABLE IF NOT EXISTS supply_changes(store TEXT,version INTEGER,at TEXT,actor TEXT,'
                   'reason TEXT,delta TEXT,PRIMARY KEY(store,version))')
        at = now()
        for s, delta in changes.items():
            checkpoint(cancel)
            head = expected.get(s, {})
            version = head.get('version', 0) + 1
            items = dict(head.get('items', {}))
            for sku, (before, after) in delta.items():
                if items.get(sku, []) != before:
                    raise Conflict('原禁供范围变化，请重新预览')
                if after:
                    items[sku] = after
                else:
                    items.pop(sku, None)
            saved = seal(s, version, items)
            checked(s, saved)
            db.execute('INSERT INTO supply_changes VALUES(?,?,?,?,?,?)',
                       (s, version, at, operator, reason, dumps(delta)))
            db.execute('INSERT OR REPLACE INTO supply_heads VALUES(?,?,?)', (s, version, dumps(saved)))
    return sum(map(len, changes.values()))


def history(path):
    with closing(read_connection(path)) as db:
        if not read(db):
            return []
        return [(s, k, '、'.join(before) or '无', '、'.join(after) or '无', v, at, actor, why)
                for s, v, at, actor, why, delta in db.execute('SELECT * FROM supply_changes ORDER BY rowid DESC')
                for k, (before, after) in json.loads(delta).items()]
