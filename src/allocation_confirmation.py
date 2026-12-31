"""Authorization and receipt validation for the existing jst_batches consumer.

The batch header points at one immutable jst_runs payload, written atomically
with confirmation. Browser export or order submission authority is not implied.
"""
from contextlib import closing
from decimal import Decimal
import time

import jst_order_store as store
import work_repository as wr
from jst_batch_store import context
from runtime_support import checkpoint


def remember(db, payload, accept_issues, *, header=None):
    v={k:val for k,val in payload.items() if k!='new_batch'}
    bid=v['batch_id']
    if header is None:
        header=store.decode(db.execute('SELECT payload,digest FROM jst_batches WHERE batch_id=?',(bid,)).fetchone())
    if not header or header['batch_id']!=bid:
        raise wr.Conflict('分配批次已变化，未记录本次授权')
    run=v['runid']
    digest=store.digest(v)
    proof=header.get('authorization') or {}
    if (run,digest)==(proof.get('runid'),proof.get('digest')) and bool(accept_issues)==proof.get('accept_issues'):
        return
    previous=db.execute('SELECT digest FROM jst_runs WHERE runid=?',(run,)).fetchone()
    if previous and previous[0]!=digest:
        raise wr.Conflict('原操作编号的分配依据不同，未再次保存')
    if not previous:
        db.execute('INSERT INTO jst_runs VALUES(?,?,?,?)',(run,wr.now(),wr.dumps(v),digest))
    # Metadata only. No second copy of the inventory snapshot or source files.
    header['authorization']=dict(runid=run,digest=digest,epoch=v['batch_epoch'],accepted_at=wr.now(),
                                 prepare_local_preview=bool(v.get('prepare_local_preview')),
                                 accept_issues=bool(accept_issues),stock={
                                     w:base['catalog']['revision']
                                     for w,base in (payload.get('new_batch') or {}).get('stocks',{}).items()})
    write_header(db,header)


def write_header(db,header):
    db.execute('UPDATE jst_batches SET payload=?,digest=? WHERE batch_id=?',
               (wr.dumps(header),store.digest(header),header['batch_id']))


def same_header(row,fixed):
    prior=store.decode(row)
    return {k:v for k,v in prior.items() if k!='authorization'}==fixed


def restored_epoch(db,bid,previous):
    """The failed switch and this update share the caller's write transaction.

    Pending members receive only their batch's new control epoch. Rewriting an
    already committed member would invalidate the digest on its receipt.
    """
    header=store.decode(db.execute("SELECT payload,digest FROM jst_batches WHERE batch_id=?",(bid,)).fetchone())
    proof=header.get('authorization') or {}
    if not proof.get('runid') or proof.get('epoch')!=previous:
        return
    row=db.execute("SELECT payload,digest FROM jst_runs WHERE runid=?",(proof['runid'],)).fetchone()
    if not row or row[1]!=proof['digest']:
        return
    v=store.decode(row)
    if v['batch_id']!=bid or v['batch_epoch']!=previous or v.get('correction'):
        return
    saved={r[0] for r in db.execute('SELECT operation FROM jst_steps WHERE runid=?',(v['runid'],))}
    v['batch_epoch']=previous+2
    for p in v['plans']:
        if p['operation'] not in saved:
            p['batch_epoch']=v['batch_epoch']
    digest=store.digest(v)
    db.execute("UPDATE jst_runs SET payload=?,digest=? WHERE runid=?",(wr.dumps(v),digest,v['runid']))
    proof.update(digest=digest,epoch=v['batch_epoch'])
    write_header(db,header)


def retry_later(db,bid,runid,message):
    """Give up the global writer between retry windows. Never create a new intent."""
    from allocation_stock_retry import DELAY_SECONDS, RECOVERY_SECONDS
    header=store.decode(db.execute('SELECT payload,digest FROM jst_batches WHERE batch_id=?',(bid,)).fetchone())
    proof=header.get('authorization') or {}
    if not runid or proof.get('runid')!=runid:
        return
    now=time.time()
    # The first immediate retry was inside the original worker.
    ordinal=proof.get('retry',0)+1
    deadline=proof.get('deadline',now+RECOVERY_SECONDS)
    if ordinal>=len(DELAY_SECONDS) or now+DELAY_SECONDS[ordinal]>=deadline:
        return
    at=now+DELAY_SECONDS[ordinal]
    proof.update(deadline=deadline,retry=ordinal,retry_at=at,reason=message)
    write_header(db,header)
    return at,ordinal+1


def record_remaining(db,v,receipt):
    """Persist the same per-order explanation the clerk saw before leaving."""
    from datetime import datetime
    failed={n:entry['error'] for entry in receipt['errors'] for n in entry['orders']}
    at=receipt.get('retry_at')
    if at:
        prefix='等待自动恢复 · 下次检查 '+datetime.fromtimestamp(at).strftime('%H:%M:%S')+' · '
    elif receipt['cancelled']:
        prefix='已按要求停止。核对原批后可继续'
    else:
        prefix='原批待核 · '
    for p in v['plans']:
        h=p['head']
        if h['number'] not in failed and not receipt['cancelled']:
            continue
        text=prefix+failed.get(h['number'],'')
        db.execute("""UPDATE jst_batch_members SET message=?
            WHERE batch_id=? AND position=? AND oid=? AND warehouse=?
              AND status IN ('pending','failed')""",
            (text,v['batch_id'],p['position'],h['oid'],h['warehouse']))


def check_saved(db,p,runid,*,require_live=True):
    """Component, membership, generation, reservation and event must describe the same operation."""
    h=p['head']
    step=db.execute('SELECT runid,result FROM jst_steps WHERE operation=?',(p['operation'],)).fetchone()
    if not step:
        return False
    err=wr.Conflict(h['number']+' 原分配回执与占用或版本不一致，请核对原批，未重做')
    gid=p['gid'] if p['summary']['positive'] else None
    if step[0]!=runid or wr.loads(step[1])!={'number':h['number'],'gid':gid}:
        raise err
    if p.get('batch_id'):
        m=db.execute('SELECT oid,warehouse,status FROM jst_batch_members WHERE batch_id=? AND position=?',
                     (p['batch_id'],p['position'])).fetchone()
        if not m or tuple(m)!=(h['oid'],h['warehouse'],'done'):
            raise err
    if gid:
        if require_live and store.active(db,h)!=gid:
            raise err
        row=db.execute('SELECT operation,digest FROM jst_generations WHERE gid=?',(gid,)).fetchone()
        if not row or tuple(row)!=(p['operation'],store.digest(p)):
            raise err
        if p.get('batch_id'):
            row=db.execute('SELECT batch_id,position FROM jst_generation_batches WHERE gid=?',(gid,)).fetchone()
            if not row or tuple(row)!=(p['batch_id'],p['position']):
                raise err
        actual={k:Decimal(q) for k,q in db.execute('SELECT sku,quantity FROM jst_reservations WHERE gid=?',(gid,))}
        if actual!={r['sku']:Decimal(r['quantity']) for r in p['rows'] if Decimal(r['quantity'])>0}:
            raise err
        action="action='生成聚水潭订单' AND json_extract(detail,'$.gid')=?"
    else:
        action="action IN ('库存不足未生成','手动确认为零分配') AND json_extract(detail,'$.runid')=?"
    events=db.execute('SELECT COUNT(*) FROM jst_events WHERE day=? AND oid=? AND warehouse=? AND '+action,
                      (h['day'],h['oid'],h['warehouse'],gid or runid)).fetchone()[0]
    if events!=1:
        raise err
    return True


def read_authorized(path,bid,cancel=None):
    """Restart consumes exact approved positions only. Unknown legacy intent is not a grant."""
    with closing(wr.read_connection(path)) as db:
        db.execute('BEGIN')
        spec=context(db,bid)
        proof=spec.get('authorization') or {}
        if spec['status']!='active' or not proof.get('runid'):
            raise wr.Conflict('原批未留存完整授权，请核对原批未完成项后确认。已保存的分配保留')
        if proof.get('deadline') and time.time()>proof['deadline']:
            raise wr.Conflict('本批自动恢复已达上限，请核对原批后继续。已保存的分配保留')
        row=db.execute('SELECT payload,digest FROM jst_runs WHERE runid=?',(proof['runid'],)).fetchone()
        if not row or row[1]!=proof.get('digest'):
            raise wr.Conflict('本批确认明细不完整，请核对原批，未重新分配')
        v=store.decode(row)
        if (v['batch_id']!=bid or v['runid']!=proof['runid'] or v['batch_epoch']!=proof['epoch']
                or not v['plans'] or v['correction'] or
                any(p['summary']['issues'] for p in v['plans']) and not proof['accept_issues']):
            raise wr.Conflict('原批更正或待核商品需人工确认，未自动生成')
        members={m['position']:m for m in spec['members']}
        saved=set()
        for p in v['plans']:
            checkpoint(cancel)
            wh=p['head']['warehouse']
            m=members.get(p['position'])
            if (not m or m['head']!=p['head'] or p['batch_id']!=bid
                    or p['bid']!=spec['stocks'][wh]['bid'] or
                    any(p['catalog'].get(k)!=spec['stocks'][wh]['catalog'].get(k)
                        for k in ('source_sha256','revision'))):
                raise wr.Conflict('原仓单身份或冻结库存已变化，请核对原批')
            if m['status']=='done':
                if not check_saved(db,p,v['runid']):
                    raise wr.Conflict('本批已办仓单缺少原操作回执，请先核对')
                saved.add(p['operation'])
            elif m['status']=='cancelled' and len(v['plans'])>1:
                # Leave it in the original order. Its member guard and the
                # changed inventory serial reject it under the write lock.
                # An unrelated warehouse can still use its own frozen stock.
                continue
            elif m['status'] not in ('pending','failed'):
                raise wr.Conflict('原批已撤销或有仓单改版，旧动作不再继续')
            elif p.get('held_others'):
                # Approved but not saved. Do not replay a pre-upgrade draft
                # that consumed a different batch's handoff reservation.
                from jst_orders import require_batch_balance
                require_batch_balance(p)
        if len(saved)==len(v['plans']):
            raise wr.Conflict('已确认范围已完成，其他仓单请另行确认')
        if spec['epoch']!=v['batch_epoch']:
            raise wr.Conflict('原批办理状态已变，请按原批核对后继续')
        # A single stale row retains the precise original reason. For larger
        # batches validate each again under its own write lock, allowing an
        # independent store or warehouse to proceed.
        if len(v['plans'])==1:
            validate_current(db,v['plans'][0])
        return {'payload':v,'digest':store.digest(v)},proof['accept_issues'],saved


def acknowledged_resume(db, plan):
    """Recover the precise intent saved by activate() for a completed retry.

    A click on a paused batch carries the epoch before activation. Only the
    control increment made by that click may differ. Never use this for
    uncommitted work, to grant authority or to rewrite an existing receipt.
    """
    v = plan['payload']
    if v['correction'] or not v.get('batch_id'):
        return plan
    row = db.execute('SELECT payload,digest FROM jst_runs WHERE runid=?', (v['runid'],)).fetchone()
    if not row or row[1] == plan['digest']:
        return plan
    saved = store.decode(row)
    epoch = v['batch_epoch']
    if saved.get('batch_epoch') != epoch + 1:
        return plan
    updated = dict(v, batch_epoch=epoch + 1,
                   plans=[dict(p, batch_epoch=epoch + 1) for p in v['plans']])
    if (any(p.get('batch_epoch') != epoch for p in v['plans'])
            or store.digest(updated) != row[1]):
        raise wr.Conflict('原批确认依据与本次预览不同，请核对原批回执，未重新分配')
    # commit() still checks the original operation, member, active generation,
    # reservation and event under the writer lock.
    return dict(payload=saved, digest=row[1])


def already_committed(path,v):
    """Account for independent later rows committed before an earlier retry.

    Grant exactly one serial increment per *verified* member of this run.
    Foreign stock generations must still fail the transactional compare.
    """
    if not v.get('batch_id') or v['correction']:
        return set()
    with closing(wr.read_connection(path)) as db:
        db.execute('BEGIN')
        done={r[0] for r in db.execute('SELECT operation FROM jst_steps WHERE runid=?',(v['runid'],))}
        if not done:
            return set()
        verified=set()
        for p in v['plans']:
            if p['operation'] not in done:
                continue
            try:
                if check_saved(db,p,v['runid']):
                    verified.add(p['operation'])
            except wr.Conflict:
                # Return an order-level error under the write lock; other
                # independently valid rows still receive their receipts.
                continue
        return verified


def resolve_ack(path,v,group):
    if not v.get('batch_id') or not group or v['correction']:
        return False
    with closing(wr.read_connection(path)) as db:
        db.execute('BEGIN')
        return all(check_saved(db,p,v['runid']) for p in group)


def validate_current(db,p):
    from order_keys import validate_demand_basis
    from jst_orders import return_basis
    validate_demand_basis(db,p['head'])
    h={**p['head'],'products':p.get('signed_products',p['basis']['products'])}
    current,rows,*_=return_basis(db,h)
    if current!=p['basis']:
        reason='当前已无要货' if not any(Decimal(r['base_quantity'])>0 for r in rows) else '回传或运营签发已更新'
        raise wr.Conflict(h['number']+' '+reason+'，未按旧依据自动生成')


def latest_intent(db,header):
    """Only the last granted slice. Other generations belong to earlier slices."""
    proof=header.get('authorization')
    if not proof:
        return {},None
    row=db.execute('SELECT payload,digest FROM jst_runs WHERE runid=?',(proof['runid'],)).fetchone()
    if not row or row[1]!=proof.get('digest'):
        raise wr.Conflict('原批授权明细不完整，未确认业务结果')
    v=store.decode(row)
    if v.get('batch_id')!=header['batch_id'] or v['runid']!=proof['runid']:
        raise wr.Conflict('原批授权与本批不一致，未确认业务结果')
    return {p['position']:p for p in v['plans']},v['runid']


def with_writer_retry(fn,progress,cancel):
    """Control-row registration/activation retries the same CAS, never a new plan."""
    from sqlite_write import is_busy, CommitBusy
    from catalog_write_lock import FileLockBusy
    import sqlite3
    try:
        return fn()
    except (sqlite3.OperationalError,CommitBusy,FileLockBusy) as exc:
        if not (is_busy(exc) or isinstance(exc,(CommitBusy,FileLockBusy))):
            raise
        progress('分配确认等待资料库。正在核实原操作，未另开批次')
    checkpoint(cancel)
    return fn()


def with_preview(plan):
    """An ordinary guided confirmation permits file + read-only preview only."""
    if store.digest(plan['payload'])!=plan['digest']:
        raise wr.Conflict('本批预览已变化，请重新核对')
    v={**plan['payload'],'prepare_local_preview':True}
    return dict(payload=v,digest=store.digest(v))


def follow_up(path,receipt):
    """Recover guided handoff only for fully proven, not-yet-prepared members."""
    if not receipt.get('generated') or receipt.get('cancelled') or receipt.get('finalization_pending'):
        return
    import jst_auto_order_store as auto
    ready=[]
    with closing(wr.read_connection(path)) as db:
        db.execute('BEGIN')
        spec=context(db,receipt['batch_id'],load_stock=False)
        proof=spec.get('authorization') or {}
        if not proof.get('prepare_local_preview') or spec['status'] not in ('active','complete'):
            return
        current,run=latest_intent(db,spec)
        for p in current.values():
            if (p['gid'] not in receipt['generated'] or p.get('previous_payment') or p.get('old')
                    or p.get('manual_correction') or not check_saved(db,p,run)):
                continue
            h=p['head']
            if auto.exists(db) and db.execute('SELECT 1 FROM jst_auto_orders WHERE oid=? AND warehouse=?',
                                              (h['oid'],h['warehouse'])).fetchone():
                continue
            ready.append(dict(head=h,gid=p['gid']))
    if ready:
        receipt['prepare_recovered']=ready
