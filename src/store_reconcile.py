"""Adopt a verified directory independently of its resumable profile projection."""
from contextlib import closing, contextmanager
from hashlib import sha256
from pathlib import Path

import aoxiang_directory as directory
from catalog_write_lock import lock_file
from runtime_support import checkpoint
from store_links import OWNER, LINKS, SYNC, scope, describe, _present
from work_repository import Conflict, dumps, loads, now, read_connection
from workbench_writer import transaction

CHUNK = 160
SCHEMA = (
    f'CREATE TABLE IF NOT EXISTS {OWNER}(id INTEGER PRIMARY KEY CHECK(id=1), merchant TEXT, backup TEXT)',
    f'CREATE TABLE IF NOT EXISTS {LINKS}(code TEXT PRIMARY KEY, name TEXT, version TEXT, proof TEXT)',
    f'CREATE TABLE IF NOT EXISTS {SYNC}(id TEXT PRIMARY KEY, version TEXT, saved TEXT, summary TEXT)',
    'CREATE TABLE IF NOT EXISTS directory_names_v1(sync_id TEXT, code TEXT, prior TEXT, current TEXT, '
    'PRIMARY KEY(sync_id,code))',
)


def _legacy_check(db, merchant, *, headers_only=False):
    # One bounded-memory source check on upgrade. An old attributed workspace
    # must not be re-labelled just because another employee first opens it.
    known = set()
    for table in ('holding_life_batches', 'holding_life_runs'):
        if _present(db, table):
            known.update(x for x, in db.execute(f"SELECT DISTINCT tenant FROM {table} WHERE tenant<>''"))
    if not headers_only and _present(db, 'product_holding_policies'):
        known.update(x for x, in db.execute("""SELECT DISTINCT json_extract(payload,'$.merchant')
              FROM product_holding_policies WHERE instr(payload,'"merchant"')>0""") if x)
    if len(known | ({merchant} if merchant else set())) > 1:
        raise Conflict('原策略与本机企业身份不一致，保留全部原资料，请先核对原企业')
    return merchant or next(iter(known), '')


def _identity(doc, merchant, proofs, errors):
    codes = sorted(item['code'] for item in doc['items'])
    raw = dumps([doc.get('adoption', ''), doc['version'], merchant,
                 [(code, proofs.get(code), errors.get(code)) for code in codes]])
    return sha256(raw.encode()).hexdigest()


def _state(db, folder, doc):
    merchant, proofs, errors = scope(db, folder, doc)
    if not _present(db, OWNER) or not db.execute(
            f"SELECT 1 FROM {OWNER} WHERE id=1 AND merchant<>''").fetchone():
        merchant = _legacy_check(db, merchant)
    key = _identity(doc, merchant, proofs, errors)
    found = db.execute(f'SELECT summary FROM {SYNC} WHERE id=?', (key,)).fetchone() if _present(db, SYNC) else None
    count = len(doc['items'])
    result = (loads(found[0]) if found else
              dict(checked=0, size=count, filled=0, created=0, existing=0, pending=0, done=False, reasons={}))
    return merchant, proofs, errors, key, result


class _SnapshotChanged(Exception):
    """A committed edit invalidated only the unpublished local image."""


def _needs_backup(db):
    return any(_present(db, name) and db.execute(f'SELECT 1 FROM {name} LIMIT 1').fetchone()
               for name in ('store_profiles','stores','normal_orders','jobs','product_holding_policies',
                            'replenishment_plans','store_admission','jst_auto_profiles','product_strategy_drafts_v2'))


@contextmanager
def _before_upgrade(path, cancel, progress):
    """Copy without reserving the business writer. No gap in the final check.

    Only compare PRAGMA data_version on the same connection, outside a read
    transaction. A commit between staging and BEGIN IMMEDIATE invalidates the
    whole staged image. No schema, ownership or checkpoint changes on a retry.
    """
    from schema_backup import stage_snapshot
    with closing(read_connection(path)) as watch:
        def stamp():
            stat = path.stat()
            return stat.st_dev, stat.st_ino, watch.execute('PRAGMA data_version').fetchone()[0]
        version = stamp()
        if _present(watch, OWNER):
            yield None
            return
        def ensure_current():
            checkpoint(cancel)
            if version != stamp():
                raise _SnapshotChanged()
        def report(message):
            progress(message)
            ensure_current()
        if not _needs_backup(watch):
            def empty():
                ensure_current()
                return 'initial'
            yield empty
            return
        with stage_snapshot(path, 'before-store-links-', report) as publish:
            def checked():
                ensure_current()
                return publish().name
            yield checked


def _project(db, item, identity, doc, key):
    from store_profiles import prepare, _publish
    code = item['code']
    record = db.execute('SELECT revision,payload FROM store_profiles WHERE code=?',(code,)).fetchone()
    old = loads(record[1]) if record else None
    if record and (not old or old.get('revision') != record[0] or old.get('code') != code):
        raise Conflict('原档案身份或版本待核')
    # Empty once explicitly cleared by the operator must remain empty.
    values = {}
    if old:
        fields = {k:v for k in directory.REGION_HEADERS if (v:=item.get(k)) and not old.get(k)}
        if fields:
            for raw, in db.execute('SELECT payload FROM store_profile_versions WHERE code=?',(code,)):
                before = loads(raw)
                fields = {k:v for k,v in fields.items() if not before.get(k)}
            values = fields
    action = 'existing' if old else 'created'
    if not old or values:
        snapshot = dict(directory={code:item['name']}, directory_items={code:item},
                        profiles={code:old} if old else {}, pending=[])
        proposal = prepare(snapshot, [{'code':code,'values':values}], mode='edit' if old else 'initialize')
        if proposal['errors']:
            raise Conflict(proposal['errors'][0]['reason'])
        if proposal['changes']:
            change = proposal['changes'][0]
            revision = old['revision']+1 if old else 1
            stamp = now()
            saved = {**(old or {}), **change['values'], 'code':code, 'revision':revision,
                     'operator':'门店目录自动关联', 'saved':stamp, 'effective':stamp,
                     'action':'directory_fill' if old else 'initialize', 'directory_version':doc['version']}
            _publish(db, 'store_profiles', 'store_profile_versions', 'code', code, revision, saved)
            if old:
                action = 'filled'
    previous = db.execute(f'SELECT name,proof FROM {LINKS} WHERE code=?',(code,)).fetchone()
    prior = previous[0] if previous else doc.get('prior_names',{}).get(code)
    if prior and prior != item['name']:
        db.execute('INSERT INTO directory_names_v1 VALUES(?,?,?,?)',(key,code,prior,item['name']))
    proof = identity or (loads(previous[1]) if previous else {})
    db.execute(f'''INSERT INTO {LINKS} VALUES(?,?,?,?) ON CONFLICT(code) DO UPDATE SET
                name=excluded.name,version=excluded.version,proof=excluded.proof''',
               (code,item['name'],doc['version'],dumps(proof)))
    return action


def resume(folder, expected=None, *, progress=lambda _:None, cancel=None):
    """The current file is the durable handoff. A database failure never rolls it backwards."""
    for attempt in range(3):
        try:
            return _resume(folder, expected, progress, cancel)
        except _SnapshotChanged:
            if attempt == 2:
                raise Conflict('门店目录已保留，期间有其他作业保存资料。待写入结束后继续关联，不需重新同步目录。') from None
            progress('其他作业已保存，按最新资料重新备份后继续关联门店')


def _history(path, progress, cancel):
    """Project only missing basic records. Never write a platform link, roster or parameter."""
    from store_profiles import Repository, SCHEMA as profile_schema, prepare, _publish
    repo = Repository(path)
    def missing(snap):
        return {c:i for c,i in snap['continuity'].items()
                if i.get('local') and c not in snap['profiles']}
    with closing(read_connection(path)) as reader:
        reader.execute('BEGIN')
        if not _present(reader, OWNER):
            return ''
        snap = repo._snapshot(reader, linked=True)
    if snap['association']['blocked']:
        raise Conflict(snap['association']['blocked'])
    review = missing(snap)
    created = 0
    keys = sorted(review)
    for start in range(0, len(keys), CHUNK):
        checkpoint(cancel)
        with transaction(path,cancel,operation='store_profiles.link',progress=progress) as db:
            current = repo._snapshot(db,linked=True)
            ready = missing(current)
            if current['association']['blocked']:
                raise Conflict(current['association']['blocked'])
            for sql in profile_schema:
                db.execute(sql)
            proposed = [dict(code=c, values=dict(name=ready[c]['name']))
                        for c in keys[start:start+CHUNK] if c in ready and ready[c]==review[c]]
            if not proposed:
                continue
            plan = prepare(current,proposed,mode='confirm')
            stamp = now()
            for change in plan['changes']:
                checkpoint(cancel)
                c = change['code']
                # Protect orphaned historical revisions. They need investigation.
                if db.execute('SELECT 1 FROM store_profile_versions WHERE code=? LIMIT 1',(c,)).fetchone():
                    continue
                saved = dict(change['values'], code=c, revision=1, saved=stamp, effective=stamp,
                             operator='本机历史自动关联', action='history_link', sources=ready[c]['sources'],
                             merchant=current['association']['merchant'], history_basis=ready[c]['basis'])
                _publish(db,'store_profiles','store_profile_versions','code',c,1,saved)
                created += 1
            checkpoint(cancel)
            refreshed = repo._snapshot(db,linked=True)
            if any(refreshed['continuity'].get(c) != ready[c] for c in (r['code'] for r in plan['changes'])):
                raise Conflict('历史门店核对依据发生变化，已保留原档案，请重新核对')
        progress(f'已按本机历史补建 {created} 家门店档案')
    return f'历史补档 {created} 家' if keys else ''


def _resume(folder, expected, progress, cancel):
    from store_profiles import SCHEMA as profile_schema
    folder = Path(folder)
    path = folder / 'workbench.sqlite3'
    with lock_file(folder/'aoxiang/.store-directory.write-lock', cancel, timeout=12):
        doc = directory.load_for_settings(folder)
        if not doc:
            if expected:
                raise Conflict('原目录已变化，请检查目录文件')
            return _history(path,progress,cancel) if path.exists() else ''
        if expected and expected != doc.get('adoption'):
            raise Conflict('门店目录已更新，请查看最新一次关联记录')
        if not path.exists():
            return '目录已保存 · 待工作台首次打开后补建'
        with closing(read_connection(path)) as reader:
            reader.execute('BEGIN')
            merchant, proofs, errors, key, result = _state(reader, folder, doc)
        while not result['done']:
            checkpoint(cancel)
            with (_before_upgrade(path, cancel, progress) as publish,
                  transaction(path, cancel, operation='store_profiles.link', progress=progress) as db):
                latest = _state(db, folder, doc)
                if latest[3] != key:
                    raise Conflict('目录或企业核对依据发生变化，请重新核对')
                result = latest[4]
                if result['done']:
                    break
                if not _present(db, OWNER):
                    if publish is None:
                        raise _SnapshotChanged()
                    saved = publish()
                    for sql in (*profile_schema, *SCHEMA):
                        db.execute(sql)
                    db.execute(f'INSERT INTO {OWNER} VALUES(1,?,?)',(merchant,saved))
                else:
                    # A legacy restore may contain an owner but no projection tables.
                    for sql in (*profile_schema, *SCHEMA):
                        db.execute(sql)
                    if merchant:
                        db.execute(f"UPDATE {OWNER} SET merchant=? WHERE id=1 AND merchant=''",(merchant,))
                start = result['checked']
                for item in doc['items'][start:start+CHUNK]:
                    checkpoint(cancel)
                    code = item['code']
                    try:
                        if code in errors:
                            raise Conflict(errors[code])
                        action = _project(db,item,proofs.get(code),doc,key)
                        result[action] += 1
                    except Conflict as exc:
                        result['pending'] += 1
                        result['reasons'][code] = str(exc)
                    result['checked'] += 1
                result['done'] = result['checked'] == result['size']
                verified, current, pending = scope(db, folder, doc)
                if verified != merchant or _identity(doc,verified,current,pending)!=key:
                    raise Conflict('企业依据已变更，请核对门店关联')
                db.execute(f'''INSERT INTO {SYNC} VALUES(?,?,?,?) ON CONFLICT(id) DO UPDATE SET
                    saved=excluded.saved,summary=excluded.summary''',(key,doc['version'],now(),dumps(result)))
            progress(f"门店目录已保存，已核对 {result['checked']}/{result['size']} 家")
        return ' · '.join(filter(None,(describe({'result':result}),_history(path,progress,cancel))))


def start(host):
    """Local, cancellable, one shot. Use the workbench's resource and exit coordination."""
    path = host.work_repository.path
    center = getattr(host,'production_tasks',None)
    if not center or not (any((root/'store-directory.json').exists()
                         for root in (path.parent/'aoxiang',path.parent)) or
                         (path.parent/'aoxiang/component-state/config/portable.config.json').exists()):
        return
    def finished(message):
        if host.closing:
            return
        page = getattr(host,'store_profile_scene',None)
        if page and page.isVisible():
            page.directory_note.update_text(str(message)+' · 请点刷新本地查看')
        elif message and hasattr(host,'status') and not getattr(host,'worker',None):
            host.status.setText('门店目录 · '+str(message))
    return center.submit(resume,(path.parent,), '核对本机门店目录与原档案', key='store_profiles.link',
                         resources=('store_directory',), success=finished, failed=finished)
