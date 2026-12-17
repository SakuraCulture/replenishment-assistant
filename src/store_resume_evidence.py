"""Read-only observations for isolated single-store UI acceptance."""
from collections import defaultdict
from contextlib import closing
from hashlib import sha256
import json
import sqlite3


def digest(data):
    return sha256(json.dumps(data, ensure_ascii=False, sort_keys=True, default=str).encode()).hexdigest()


def documents(path):
    output = {}
    with closing(sqlite3.connect(path.resolve().as_uri()+'?mode=ro', uri=True)) as db:
        db.execute('BEGIN')
        for (name,) in db.execute("select name from sqlite_master where type='table' order by name"):
            if not name.startswith(('normal_', 'warehouse_execution_', 'jst_', 'lifecycle_', 'purchase_')):
                continue
            sql = 'SELECT * FROM "'+name.replace('"','""')+'"'
            rows = []
            for values in db.execute(sql):
                rows.append(digest([sha256(v).hexdigest() if isinstance(v, bytes) else v for v in values]))
            if rows:
                output[name] = [len(rows), digest(sorted(rows))]
    platform = path.parent / 'aoxiang' / 'component-state' / 'state.sqlite'
    if platform.exists():
        with closing(sqlite3.connect(platform.resolve().as_uri()+'?mode=ro', uri=True)) as db:
            tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if 'purchase_creates' in tables:
                rows = list(db.execute('SELECT id,state,platform_order,payload FROM purchase_creates ORDER BY id'))
                output['ax_purchase_creates'] = [len(rows), digest(rows)]
    return output


def snapshot(h):
    from store_inputs import store_days
    import result_semantics as sem
    from preissue import original
    by_store = defaultdict(lambda:defaultdict(list))
    loaded = h.loaded
    for key, items in {'normalized':loaded['normalized'], **loaded.get('warehouse_rows', {})}.items():
        for d, meta in items:
            by_store[d['B']][key].append(digest([d,meta]))
    store_field = loaded['config']['sales_fields']['store_code']
    for row in loaded['intake']['selected']:
        by_store[str(row['values'][store_field])]['input'].append(digest(row))
    out = {}
    for s in loaded['stores']:
        result = h.results[s] if s in h.results else {}
        base = original(result) if 'rows' in result and result.get('preissue') else result
        rows = [[d['AU'],d['E'],d['D'],sem.order_quantity(d),sem.order_amount(d)]
                for d in result.get('rows',())]
        automatic = [[d['AU'],d['E'],d['D'],sem.order_quantity(d),sem.order_amount(d)]
                     for d in base.get('rows',())]
        out[s] = dict(name=loaded['stores'][s], state=dict(h.states[s]),
                      inputs=digest(by_store[s]), catalog=digest(loaded.get('catalogs')),
                      dates=store_days(loaded, s), result=digest(result),
                      settings=digest([h.store_ui(s), h.preset_for(s), h.overrides.get(s)]),
                      effective=digest(result.get('effective_settings')),
                      focus=digest([h.new_bases.get(s), h.new_focus, h.source_modes]),
                      edits=result.get('preissue', {}).get('edits', {}),
                      drafts=h.preissue_drafts.get(s), rows=rows, automatic=automatic,
                      reviewed=s in h.production.updates.reviewed_codes(),
                      order=h.production.updates.revisions.get(s))
    return out


def save(path, obj):
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=2, default=str), encoding='utf-8')
