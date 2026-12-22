"""Adopt a verified, same-day warehouse original and repair published store layers."""
import json
import uuid
from pathlib import Path

from runtime_support import checkpoint
from stockout_common import date_of, digest, file_hash


def required_for(route):
    return {route[key] for key in ('primary', 'secondary') if route.get(key)}


def published_catalogs(journal, stores, day, required, cancel, progress):
    """Use only a published warehouse snapshot backed by its native adoption evidence."""
    from stockout_facts import load_catalog
    from warehouse_stockout import Repository

    warehouses = Repository(journal.root)
    if not required or not warehouses.path.is_file():
        return {}, {}
    with warehouses.connect() as db:
        rows = [dict(item) for item in db.execute(
            """SELECT s.*, o.path, r.external, r.source_run, r.catalogs,c.run AS origin_run
              FROM current c JOIN snapshots s ON s.id=c.snapshot
              JOIN originals o ON o.sha=s.source_sha JOIN runs r ON r.id=c.run
              WHERE c.day=? AND s.day=c.day AND s.warehouse=c.warehouse""", (day,))]
    adopted, sources = {}, {}
    for item in rows:
        code, sha = item['warehouse'], item['source_sha']
        if code not in required or date_of(item['observed']) != day:
            continue
        checkpoint(cancel)
        external = json.loads(item['external'])
        catalogs = json.loads(item['catalogs'])
        if (item['source_run'] or '').startswith('hub:'):
            owner = item['source_run'].split(':', 1)[1]
            if not journal.path(owner).is_file():
                continue
            run = journal.run(owner)
            external, catalogs = run['external'], run['catalogs']
        source = external.get('catalog_sources', {}).get(code, {})
        validation = external.get('catalog_validation', {}).get(code, {})
        quarantine = validation.get('quarantined', {})
        if (catalogs.get(code) != sha or source.get('source_sha256') != sha or
                source.get('observed') != item['observed'] or
                not all(source.get(key) for key in ('account', 'batch', 'item')) or
                validation.get('source_sha256') != sha or validation.get('rows') != item['rows'] or
                validation.get('raw_rows') != item['rows'] + len(quarantine)):
            continue
        from operating_data.analysis import replay
        path,info=replay(warehouses,item['origin_run'],'jst',code,sha,item['path'],item['observed'])
        target=Path(path)
        if info and (info['quarantine']!=quarantine or info['observed']!=item['observed']):
            raise ValueError('门店分层和仓原始待核凭据不一致')
        progress(f'{code}采用 {day} 已验收仓原件用于门店分层')
        load_catalog(stores, target, code, expected=sha, expected_rows=validation['raw_rows'],
                     observed=item['observed'], quarantine=quarantine, cancel=cancel, progress=progress,
                     **({'operating':info['operating'],'source_run':item['origin_run']} if info else {}))
        adopted[code] = sha
        sources[code] = {**source, 'warehouse_snapshot': item['id']}
        if info:
            sources[code]['version_evidence']=info
    return adopted, sources


def coverage(repository, rid):
    run=repository.run(rid)
    routes=repository.settings(run['basis'])['routes']
    with repository.connect() as db:
        snapshots=list(db.execute("SELECT r.store,s.catalog_set FROM run_stores r JOIN store_snapshots s ON s.id=r.snapshot "
                                  "WHERE r.run=? AND r.state='READY'",(rid,)))
    waiting_warehouses=set()
    complete=0
    for store,catalog_set in snapshots:
        route=routes.get(store,{})
        needed=required_for(route)
        missing=needed-json.loads(catalog_set).keys()
        waiting_warehouses.update(missing)
        complete+=bool(route.get('primary') and not missing)
    return {'planned':len(run['stores']),'accepted':len(snapshots),'layered':complete,
            'waiting_warehouses':sorted(waiting_warehouses)}


def relayer_current(journal, day, cancel, progress, *, expected_owner=None):
    """Amend the original hub's store result from retained originals without a platform call."""
    from stockout_facts import load_store
    from stockout_repository import Repository

    stores = Repository(journal.root)
    if not stores.path.is_file():
        return None
    with stores.connect() as db:
        publication = db.execute(
            'SELECT d.publication,p.run FROM current_days d JOIN publications p ON p.id=d.publication WHERE d.day=?',
            (day,)).fetchone()
        if not publication:
            return None
        publication_id, original_id = publication
        snapshots = {item['store']:dict(item) for item in db.execute(
            """SELECT s.*,o.path FROM run_stores r JOIN store_snapshots s ON s.id=r.snapshot
              JOIN originals o ON o.sha=s.source_sha WHERE r.run=? AND r.state='READY' AND s.day=?""",
            (original_id, day))}
    original = stores.run(original_id)
    external = original['external']
    owner = external.get('hub_owner')
    if not owner or expected_owner and expected_owner != owner or not journal.path(owner).is_file():
        return None
    hub = journal.run(owner)
    if hub['state'] in ('PAUSED','ENDED'):
        return None
    if external.get('layered_from') and hub['store_run'] != original_id:
        journal.change(owner, store_run=original_id, store_source=original['source_run'],
                       layer_status=coverage(stores,original_id))
    if original['state'] != 'PARTIAL' or not external.get('catalogs_pending') or not snapshots:
        return None
    basis = stores.settings(original['basis'])
    needs = {item['store']:required_for(basis['routes'].get(item['store'], {})) for item in original['stores']}
    required = set().union(*needs.values())
    catalogs = dict(original['catalogs'])
    # A later call can be the original combined run's own recovered warehouse.
    catalogs.update({code:sha for code,sha in hub['catalogs'].items() if code in required and code not in catalogs})
    adopted, sources = published_catalogs(journal, stores, day, required-catalogs.keys(), cancel, progress)
    catalogs.update(adopted)
    affected = {code for code,snapshot in snapshots.items()
                if needs[code] <= catalogs.keys() and needs[code]-json.loads(snapshot['catalog_set']).keys()}
    if not affected:
        return None

    rid = uuid.uuid5(uuid.NAMESPACE_OID, digest(['store-layer', original_id, publication_id, catalogs])).hex
    run = stores.new_run(run_id=rid, source_run=original_id, trigger='hub:'+owner, day=day,
                         publication_basis={day:publication_id}, retain_ready=True)
    ext = {**run['external'], 'layered_from':original_id, 'catalogs_frozen':True,
           'catalogs_pending':bool(required-catalogs.keys()),
           'layer_sources':{**external.get('layer_sources', {}), **sources}}
    stores.change(rid, state='RUNNING', catalogs=catalogs, external=ext, message='正在用当日留存原件补齐门店分层')
    from operating_data.analysis import replay,options,inherit
    inherit(stores,rid,original_id,catalogs,sources,cancel)
    for code in sorted(affected):
        item = snapshots[code]
        checkpoint(cancel)
        path,info=replay(stores,original_id,'ax',code,item['source_sha'],item['path'],item['observed'])
        load_store(stores, rid, code, path, observed=item['observed'], expected=item['source_sha'],
                   expected_rows=item['rows'], cancel=cancel, progress=progress,**options(info))
    checkpoint(cancel)
    result = stores.publish(rid)
    errors = dict(hub.get('errors', {}))
    waits = dict(hub.get('waits', {}))
    if result['state'] == 'COMPLETE':
        errors.pop('store', None)
        errors.pop('catalog', None)
        waits.pop('store', None)
        waits.pop('catalog', None)
        for code in required:
            errors.pop('catalog:'+code, None)
            waits.pop('catalog:'+code, None)
    finished = result['state'] == 'COMPLETE' and not errors
    journal.change(owner, store_run=rid, store_source=original_id, errors=errors, waits=waits,
                   catalogs={**hub['catalogs'], **catalogs}, state='COMPLETE' if finished else 'PARTIAL',
                   layer_status=coverage(stores,rid))
    return result
