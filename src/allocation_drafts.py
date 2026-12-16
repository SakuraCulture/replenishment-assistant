"""A pending allocation review is not permission to save or submit.

Keep one exact order/stock proposal per selection. The separately published
warehouse catalog is referenced by its publication digest, never copied here.
Only an explicit same-scope visit can restore this draft. No polling.
"""
from contextlib import closing
from pathlib import Path
import sqlite3
import zlib

import jst_order_store as store
import work_repository as wr
from runtime_support import checkpoint
from workbench_writer import transaction


def key(heads):
    return store.digest(sorted((h['oid'],h['warehouse'],h.get('day'),h['revision']) for h in heads))


def exists(db):
    return bool(db.execute("SELECT 1 FROM sqlite_master WHERE name='jst_preview_drafts'").fetchone())


def forget(db,bid):
    if exists(db):
        db.execute("DELETE FROM jst_preview_drafts WHERE batch_id=?",(bid,))


def discard_matching(db, matches, cancel):
    """Called only inside the authorized order-deletion transaction.

    A draft is a joint proposal, not an execution record. Its scope hash and
    stock order cannot be safely shortened on deletion.
    """
    if not exists(db):
        return
    remove=[]
    for bid,packed in db.execute("SELECT batch_id,snapshot FROM jst_preview_drafts"):
        checkpoint(cancel)
        try:
            data=wr.loads(zlib.decompress(packed))
            heads=data.get('heads') or [p['head'] for k in ('plans','skipped')
                                        for p in data['payload'].get(k,[])]
            if any(matches(h) for h in heads):
                remove.append((bid,))
        except (zlib.error,ValueError,TypeError,KeyError,AttributeError) as exc:
            raise wr.Conflict('未确认分配草稿损坏，无法核对删除范围。') from exc
    db.executemany("DELETE FROM jst_preview_drafts WHERE batch_id=?",remove)


def persist(path,heads,plan,failures,manual_order,cancel):
    """No authorization, demand, active inventory or output rows are created."""
    checkpoint(cancel)
    v=plan['payload']
    spec=v.get('new_batch')
    if (not spec or not spec.get('stock_proof') or not spec.get('current_versions')
            or not v['plans'] or v['correction'] or
            any(p.get('old') or p.get('previous_payment') or p.get('manual_correction')
                or p.get('platform_at_preview') for p in v['plans'])):
        return
    compact={**v,'new_batch':{**spec,'stocks':{
        wh:{k:value for k,value in base.items() if k!='catalog'} for wh,base in spec['stocks'].items()
    }}}
    data=dict(payload=compact,digest=plan['digest'],failures=failures,manual=manual_order,
              heads=[dict(oid=h['oid'], warehouse=h['warehouse']) for h in heads])
    packed=zlib.compress(wr.dumps(data).encode('utf8'),level=2)
    with transaction(path,cancel,operation='jst.preview_draft') as db:
        db.execute("""CREATE TABLE IF NOT EXISTS jst_preview_drafts(
                       scope TEXT PRIMARY KEY, batch_id TEXT UNIQUE, day TEXT, snapshot BLOB)""")
        # Only the most recent unfinished proposal for the exact selection.
        # A new explicit refresh replaces the previous review, never a receipt.
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='jst_batches'").fetchone() and db.execute("SELECT 1 FROM jst_batches WHERE batch_id=?",
                                           (v['batch_id'],)).fetchone():
            return
        db.execute("""INSERT INTO jst_preview_drafts VALUES(?,?,?,?)
                      ON CONFLICT(scope) DO UPDATE SET batch_id=excluded.batch_id,
                      day=excluded.day,snapshot=excluded.snapshot""",
                   (key(heads),v['batch_id'],wr.today(),packed))


def restore(path,heads,scope,progress=lambda _:None,cancel=None):
    import warehouse_catalog
    if scope.replacements or not heads:
        return
    with closing(wr.read_connection(path,timeout=.25)) as db:
        db.execute('BEGIN')
        if not exists(db):
            return
        row=db.execute('SELECT batch_id,snapshot FROM jst_preview_drafts WHERE scope=? AND day=?',
                       (key(heads),wr.today())).fetchone()
        if not row:
            return
    checkpoint(cancel)
    try:
        data=wr.loads(zlib.decompress(row[1]))
        v=data['payload']
        spec=v['new_batch']
        if v['batch_id']!=row[0] or v['correction'] or spec['batch_id']!=row[0]:
            return
        # Different stock sources cannot silently replace a draft underneath a clerk.
        repo=warehouse_catalog.Repository(Path(path).parent)
        catalogs,versions=repo.snapshots(spec['stocks'])
        if versions!=spec['current_versions'] or set(catalogs)!=set(spec['stocks']):
            return
        for wh,b in spec['stocks'].items():
            b['catalog']=catalogs[wh]
        if store.digest(v)!=data['digest']:
            return
        plan=dict(payload=v,digest=data['digest'],resumed=True,original_order=data['manual'])
        scope.checked(path,plan)
    except (zlib.error,ValueError,TypeError,KeyError,OSError):
        # Corrupt, deleted or completely superseded drafts have no business effect.
        return
    checkpoint(cancel)
    progress('已找回本批原库存预览，等待人工确认，未新增库存占用')
    return plan,data['failures'],spec['stock_proof'] if data['failures'] else {}


def completed(path,plan):
    """Recognize another window's *identical* completed confirmation, never by date."""
    import jst_batches
    import allocation_confirmation as proof
    v=plan['payload']
    bid=v.get('batch_id')
    if not bid or not v.get('new_batch'):
        return False
    with closing(wr.read_connection(path,timeout=.25)) as db:
        db.execute('BEGIN')
        if not jst_batches.exists(db):
            return False
        row=db.execute("SELECT payload,digest FROM jst_batches WHERE batch_id=? AND status='complete'",(bid,)).fetchone()
        if not row:
            return False
        header=store.decode(row)
        if header.get('preview_digest')!=proof.with_preview(plan)['digest']:
            return False
        return bool(v['plans']) and all(proof.check_saved(db,p,v['runid']) for p in v['plans'])
