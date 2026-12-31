"""Partition a checked workbook only at store boundaries.

The full source and original line keys stay with the parent. Partial owners
are never ordinary v2 drafts (including after a rollback to an older EXE).
All writes use the caller's existing holding policy transaction.
"""
from collections import Counter
from contextlib import closing
from hashlib import sha256
from uuid import uuid4

import product_strategies as rules
from strategy_import_files import digest
from strategy_job import ARCHIVE, pack, unpack, pair_of
from store_links import _present
from work_repository import Conflict, read_connection, now

CONTINUE = 'strategy_store_remainders_v1'
BATCH = 'strategy_store_batches_v1'


def fingerprint(j):
    # Legacy WPS dates retain the older content key across the r127 upgrade.
    return j.form.get('original_key') or j.form['raw']


def partition(j, ledger):
    if set(ledger) != j.active:
        raise Conflict('原表核对范围不完整，请重新核对')
    issues = {n for n, r in ledger.items() if r['state']=='待处理'}
    blocked, ready, reason = set(), set(), ''
    completed = set(j.form.get('closed_stores',()))
    for n,r in ledger.items():
        row = j.row(n)
        store = r['store']
        # Do not guess which store owns a truncated identifier or a blank cell.
        if (not store or row.get('store') is None or str(row['store'])!=store or
                'store' in row.get('_bad',{}) and 'store' not in j.edits.get(n,{})):
            reason = '存在无法确认所属门店的原表行，请先修正门店编码'
        if store in completed:
            reason = '修正目标指向已办理门店，请保留原回执并核对剩余门店'
        (blocked if n in issues else ready).add(store)
    ready -= blocked
    keys = sorted(n for n,r in ledger.items() if r['store'] in ready)
    return dict(stores=sorted(ready), held=sorted(blocked), errors=sorted(issues),
                delayed=len(ledger)-len(keys)-len(issues), keys=keys, reason=reason)


def validate_book(j):
    if (not j.source or sha256(j.source['content']).hexdigest()!=j.source['file']['sha']
            or digest(list(j.rows.items()))!=j.form['raw'] or not j.active or not j.active <= j.rows.keys()):
        raise Conflict('原件或原表行校验失败，禁止提交')
    if not j.form.get('rounds') and j.active != set(j.rows):
        raise Conflict('请完整核对原表全部行')
    if j.form.get('transfer'):
        if j.form['mode']!='应用其他电脑的策略' or j.form['scope']!=j.form['transfer']['企业范围']:
            raise Conflict('企业与交接清单不一致，不能分批采用')
    if j.form.get('rounds') and j.form['mode']!=j.form.get('original_mode'):
        raise Conflict('部分办理的作业不能变更业务目的')


def guard(db, j):
    validate_book(j)
    registered = (db.execute(f'SELECT job,token,remaining,proof,closed,source FROM {BATCH} WHERE book=?',
                             (fingerprint(j),)).fetchone() if _present(db,BATCH) else None)
    history = j.form.get('rounds',[])
    if not registered:
        if history:
            raise Conflict('原批次回执缺失，不能恢复为普通草稿')
        return
    uid, token, remaining, proof, closed, original = registered
    if uid!=j.uid or not history:
        action = '请从未完成作业继续' if remaining else '请查看原导入回执'
        raise Conflict(f'原表已办理，禁止重复覆盖 · 作业 {uid[:8]} · {action} · 回执 {token}')
    if (original!=j.source['file']['sha'] or token!=history[-1]['token'] or
            remaining!=len(j.active) or proof!=digest([history,sorted(j.active),j.form['raw']]) or
            unpack(closed)!=j.form['closed_stores']):
        raise Conflict('已办理范围或剩余草稿有变化，请重新打开原作业')
    record = db.execute(f'SELECT version FROM {CONTINUE} WHERE id=?',(j.uid,)).fetchone()
    if not record or record[0]!=j.disk:
        raise Conflict('续办草稿在其他窗口已更新，请重新打开原作业')
    completed=set(j.form['closed_stores'])
    if any(pair_of(j.row(n))[0] in completed for n in j.active):
        raise Conflict('待核行指向已经办理的门店，请勿覆盖原提交')


def recheck(j, repo):
    with closing(read_connection(repo.path)) as db:
        guard(db,j)


def select(j, detail, proposal, current, stores, products, cancel):
    """Use the full original ledger first. Re-run the same rules on every selected store."""
    ledger = detail['ledger']
    group = partition(j,ledger)
    if group['reason'] or not group['errors'] or not group['keys']:
        raise Conflict(group['reason'] or '可办理范围已变化，请返回重新核对全部')
    ready = set(group['keys'])
    detail['division'] = dict(group, remaining={n:r for n,r in ledger.items() if n not in ready})
    detail['ledger'] = {n:ledger[n] for n in group['keys']}
    detail['counts'] = Counter(r['state'] for r in detail['ledger'].values())
    detail['rescheduled'] = sum(bool(r.get('rescheduled')) for r in detail['ledger'].values())
    detail['unique_pairs'] = len({pair_of(r) for r in detail['ledger'].values()})
    detail['duplicate_rows'] = sum('duplicate' in r for r in detail['ledger'].values())
    requests = [r for r in proposal['requests'] if r['line'] in ready]
    selected = rules.prepare([p for rows in current.values() for p in rows],requests,stores,products,j.day,cancel=cancel)
    if selected['notices'] or selected['changes'] != [c for c in proposal['changes'] if c['line'] in ready]:
        raise Conflict('独立门店复核与整表结果不一致，未保存')
    return tuple(group['keys']),selected


def validate_selection(j, report):
    keys = set(report['keys'])
    group = report.get('division')
    ledger = report['ledger']
    if set(ledger)!=keys or any(r['state']=='待处理' for r in ledger.values()):
        raise Conflict('确认清单中仍有待处理行')
    if not group:
        if keys!=j.active:
            raise Conflict('须完整核对本次剩余原表行')
        return
    rest = group['remaining']
    if (not keys or not rest or keys & rest.keys() or group['reason'] or
            partition(j,{**ledger,**rest})!={k:v for k,v in group.items() if k!='remaining'} or
            sorted(keys)!=group['keys'] or not group['errors']):
        raise Conflict('整店保存范围已变化，不能拆分同一家门店')


def list_rows(db,fields):
    return (db.execute(f'SELECT {fields} FROM {CONTINUE}').fetchall() if _present(db,CONTINUE) else [])


def read(db, uid):
    if not _present(db,CONTINUE):
        return None
    result = db.execute(f'''SELECT c.version,c.payload,s.content,c.digest,c.sha FROM {CONTINUE} c
        LEFT JOIN source_files s ON s.sha=c.sha WHERE c.id=?''',(uid,)).fetchone()
    if not result:
        return None
    if not result[2] or sha256(result[1]).hexdigest()!=result[3] or sha256(result[2]).hexdigest()!=result[4]:
        raise Conflict('原件或剩余草稿已变化，请核对原回执')
    return result[:3]


def persist(db, j, *, first=False):
    if not first:
        guard(db,j)
    body = j.export_state()
    title = (f'整店续办 · {j.source["file"]["name"]} · 已办理 {len(j.rows)-len(j.active):,} 行 · '
             f'剩余 {len(j.stores)} 店 {len(j.active):,} 行 · {j.uid[:8]}')
    fields = (j.disk+1,title,now(),body,sha256(body).hexdigest(),j.source['file']['sha'],j.uid)
    if first:
        db.execute(f'''CREATE TABLE IF NOT EXISTS {CONTINUE}(version INTEGER,title TEXT,stamp TEXT,
            payload BLOB,digest TEXT,sha TEXT,id TEXT PRIMARY KEY)''')
        db.execute(f'INSERT INTO {CONTINUE} VALUES(?,?,?,?,?,?,?)',fields)
    elif db.execute(f'''UPDATE {CONTINUE} SET version=?,title=?,stamp=?,payload=?,digest=?,sha=?
                         WHERE id=? AND version=?''',(*fields,j.disk)).rowcount!=1:
        raise Conflict('草稿已在另一窗口办理，请重新打开')


def advance(db,j,report,trail):
    from strategy_job import persist as original
    group = report.get('division')
    continuation = bool(j.form.get('rounds'))
    if not continuation and not group:
        raise Conflict('未明确选择整店办理')
    original_row = db.execute('SELECT content FROM source_files WHERE sha=?',(j.source['file']['sha'],)).fetchone()
    if not original_row or sha256(original_row[0]).hexdigest()!=j.source['file']['sha']:
        raise Conflict('原表留存已发生变化，未保存策略，请核对原件')
    if not continuation:
        # Delete the old, wholly unprocessed draft only inside this transaction.
        original(db,j,None)
    after = j.snapshot()
    after.active.difference_update(report['keys'])
    after.renumber()
    after.rev += 1
    after.marks = ()
    done = sorted({r['store'] for r in report['ledger'].values()})
    history = [*j.form.get('rounds',()),dict(token=report['token'],count=len(report['keys']),stores=done)]
    closed = sorted(set(j.form.get('closed_stores',())) | set(done))
    after.form.update(rounds=history, closed_stores=closed, original_mode=j.form['mode'],token=uuid4().hex)
    after.form['undo'] = [part for step in j.form['undo'] if (part:=[p for p in step if p[0] in after.active])]
    after.basis = {k:v for k,v in after.basis.items() if k[0] in after.stores}
    trail['store_scope'] = dict(total=len(j.rows),rounds=history,left=sorted(after.active),
                                held=(group or {}).get('remaining',{}),original_sha=j.source['file']['sha'])
    db.execute(f'''CREATE TABLE IF NOT EXISTS {BATCH}(book TEXT PRIMARY KEY,job TEXT UNIQUE,token TEXT,
                 remaining INTEGER,proof TEXT,closed BLOB,source TEXT)''')
    fields=(report['token'],len(after.active),digest([history,sorted(after.active),j.form['raw']]),
            pack(closed),j.source['file']['sha'],fingerprint(j),j.uid)
    if not continuation:
        db.execute(f'INSERT INTO {BATCH}(token,remaining,proof,closed,source,book,job) VALUES(?,?,?,?,?,?,?)',fields)
    elif db.execute(f'''UPDATE {BATCH} SET token=?,remaining=?,proof=?,closed=?,source=?
                        WHERE book=? AND job=? AND token=?''',(*fields,j.form['rounds'][-1]['token'])).rowcount!=1:
        raise Conflict('原范围已办理，请查询原回执')
    if after.active:
        persist(db,after,first=not continuation)
    elif db.execute(f'DELETE FROM {CONTINUE} WHERE id=? AND version=?',(j.uid,j.disk)).rowcount!=1:
        raise Conflict('剩余范围已变化，请重新核对')
