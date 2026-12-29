"""Versioned exits and compensating writes for product holding policies.

A retirement clips the indexed *current* interval. It never edits the revision,
the import, the attainment observation or a job that consumed it. A future exit
is a business-date predicate, not an application timer.
"""
from collections import defaultdict
from contextlib import closing
from copy import deepcopy
from datetime import date
from pathlib import Path
from uuid import uuid4

import product_strategies as rules
import strategy_plan as plan
from product_strategy_identity import unit_name
from runtime_support import checkpoint
from strategy_stock import fixed, money
from strategy_job import ARCHIVE, TABLE as JOBS, BLOCKS, pack, unpack
from work_repository import today, now, Conflict, dumps, loads, read_connection
from workbench_writer import transaction

DELETE, RESTORE, CANCEL, UNDO, FOLLOW, END, CLEAR = (
    '删除策略','回收站恢复','取消预约','撤销批次','删除独立调整','只结束临时','仅清除一侧')
KEEP, DROP, RETAIN = '跳过关联项','一并结束','保留至新常态'
SOURCE = 'holding_life_batches'
LOG = 'holding_life_runs'
DROPPED = 'holding_removed_drafts'
RUN_SCHEMA = f"""CREATE TABLE IF NOT EXISTS {LOG}(
    id TEXT PRIMARY KEY, at TEXT NOT NULL, actor TEXT NOT NULL, tenant TEXT NOT NULL,
    action TEXT NOT NULL, digest TEXT NOT NULL, data BLOB NOT NULL)"""


def binding(path):
    from strategy_attainment import local_identity
    return local_identity(Path(path))[0]


def tables(db):
    return {k for k, in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")}


def record_batch(db, saved, stamp, actor, tenant):
    # Direct editor saves have no import token. Give this transaction one;
    # never reconstruct a batch by actor or timestamp.
    db.execute(f"""CREATE TABLE IF NOT EXISTS {SOURCE}(
        id TEXT PRIMARY KEY, at TEXT, actor TEXT, tenant TEXT, rows BLOB)""")
    db.execute(f'INSERT INTO {SOURCE} VALUES(?,?,?,?,?)',
               (uuid4().hex,stamp,actor,tenant,pack([[r['id'],r['revision']] for r in saved])))


def check_draft(db, kind, uid):
    if DROPPED in tables(db) and db.execute(
            f'SELECT 1 FROM {DROPPED} WHERE kind=? AND id=?',(kind,uid)).fetchone():
        raise Conflict('原草稿已清理，不能从旧窗口保存。请重新选择范围。')


def clean_drafts(repo, kind, expected, merchant, actor, progress=lambda _:None, cancel=None):
    """Protect receipts and linked originals, including partially saved jobs."""
    if kind not in ('plan','job') or not expected or not actor.strip():
        raise ValueError('请选择未提交的草稿并核实经办人')
    target='holding_plan_review' if kind=='plan' else JOBS
    stamp=now()
    with transaction(repo.path,cancel,operation='product_strategy.discard') as db:
        if binding(repo.path)!=merchant:
            raise Conflict('本机企业已切换')
        names=tables(db)
        db.execute(f"""CREATE TABLE IF NOT EXISTS {DROPPED}(
            kind TEXT,id TEXT,actor TEXT,tenant TEXT,at TEXT,PRIMARY KEY(kind,id))""")
        done,held=[],{}
        if target not in names:raise Conflict('原草稿已变化')
        for uid,version in expected.items():
            checkpoint(cancel)
            if kind=='plan':
                row=db.execute('SELECT updated,merchant FROM holding_plan_review WHERE id=?',(uid,)).fetchone()
                used='holding_actions' in names and db.execute('SELECT 1 FROM holding_actions WHERE id=?',(uid,)).fetchone()
                if row and row[1]!=merchant:raise Conflict('草稿企业不一致')
            else:
                row=db.execute(f'SELECT version FROM {JOBS} WHERE id=?',(uid,)).fetchone()
                used=ARCHIVE in names and db.execute(f'SELECT 1 FROM {ARCHIVE} WHERE job=? LIMIT 1',(uid,)).fetchone()
            if used:
                held[uid]='已有关联回执，保留原稿和原件'
                continue
            if not row or row[0]!=version:raise Conflict('草稿有变化，未清理，请重新打开')
            if kind=='job' and BLOCKS in names:db.execute(f'DELETE FROM {BLOCKS} WHERE job=?',(uid,))
            db.execute(f'DELETE FROM {target} WHERE id=?',(uid,))
            db.execute(f'INSERT INTO {DROPPED} VALUES(?,?,?,?,?)',(kind,uid,actor,merchant,stamp))
            done.append(uid)
        checkpoint(cancel)
    return done,held


def pair(r):
    return r['store'],r['sku']


def pick(r):
    return (*pair(r),r['id'],r['revision'])


def library(repo, page, day=None):
    """All dates and actors refer to original signed local operations."""
    day=day or today()
    out=[]
    tenant=binding(repo.path)
    with closing(read_connection(repo.path)) as db:
        db.execute('BEGIN')
        names=tables(db)
        if page in ('回收站','预约退出') and rules.TABLE in names:
            for raw, in db.execute(f"""SELECT payload FROM {rules.TABLE} WHERE
                    json_type(payload,'$.retirement')='object' ORDER BY rowid DESC"""):
                entry=loads(raw)
                rec=entry['retirement']
                if (rec['on']>day)!=(page=='预约退出'):continue
                if rec.get('merchant','')!=tenant:continue
                out.append(entry)
            out.sort(key=lambda r:(r['retirement']['on'],r['saved'],r['retirement']['batch']),reverse=True)
        if page=='批次撤销':
            if ARCHIVE in names:
                for uid,at,actor,raw in db.execute(f'SELECT token,stamp,operator,details FROM {ARCHIVE}'):
                    a=unpack(raw)
                    if a.get('saved') and a.get('tenant',tenant)==tenant:
                        out.append(('job',uid,at,actor,a['operation'],len(a['saved']),(a.get('file') or {}).get('name','')))
            if 'holding_actions' in names:
                for uid,at,raw in db.execute('SELECT id,stamp,receipt FROM holding_actions'):
                    a=loads(raw)
                    if a['action'].get('merchant','')==tenant:
                        out.append(('plan',uid,at,a['actor'],a['action']['op'],len(a['changed']),a['action'].get('reason','')))
            if SOURCE in names:
                for uid,at,actor,raw in db.execute(f'SELECT id,at,actor,rows FROM {SOURCE} WHERE tenant=?',(tenant,)):
                    out.append(('direct',uid,at,actor,'常规保存',len(unpack(raw)),''))
        if page in ('批次撤销','操作回执') and LOG in names:
            for uid,at,actor,action,raw in db.execute(f'SELECT id,at,actor,action,data FROM {LOG} WHERE tenant=?',(tenant,)):
                record=unpack(raw)
                if page=='操作回执':
                    out.append(('life',uid,at,actor,action,record['count'],record['summary']))
                elif action in (FOLLOW,END,CLEAR,'删除并转移'):
                    out.append(('life',uid,at,actor,action,record['count'],record['summary']))
        if page in ('批次撤销','操作回执'):out.sort(key=lambda x:x[2],reverse=True)
    return out


def receipt(repo, uid):
    with closing(read_connection(repo.path)) as db:
        if LOG in tables(db):
            row=db.execute(f'SELECT data FROM {LOG} WHERE id=? AND tenant=?',(uid,binding(repo.path))).fetchone()
            if row:return unpack(row[0])
    return None


def _version(db, ident, rev):
    if not ident or rev<1:raise Conflict('缺原策略版本，不能推断')
    row=db.execute('SELECT payload FROM product_holding_versions WHERE id=? AND revision=?',(ident,rev)).fetchone()
    if not row:raise Conflict('缺原版本凭据，未作更改')
    entry=loads(row[0])
    if entry['id']!=ident or entry['revision']!=rev:raise Conflict('历史版本身份不符')
    return entry


def batch(db, source, tenant):
    """Returns exact post-write versions and preimages per pair. No date/name joins."""
    kind,uid=source
    def get(sql):
        found=db.execute(sql,(uid,)).fetchone()
        if not found:raise Conflict('找不到该原始批次，不能猜测还原')
        return found
    groups=defaultdict(list)
    if kind=='plan':
        log=loads(get('SELECT receipt FROM holding_actions WHERE id=?')[0])
        if log['id']!=uid or log['action'].get('merchant','')!=tenant:raise Conflict('原确认企业或批号不一致')
        for s,k,parents,new,op in log['changed']:
            if new:groups[s,k].append((new,1,'created'))
            for ident in parents:
                hit=db.execute("""SELECT revision FROM product_holding_versions WHERE id=?
                    AND json_extract(payload,'$.closed_by')=? ORDER BY revision LIMIT 1""",(ident,uid)).fetchone()
                groups[s,k].append((ident,hit[0] if hit else 0,'closed'))
        return groups
    if kind=='job':
        a=unpack(get(f'SELECT details FROM {ARCHIVE} WHERE token=?')[0])
        if a.get('tenant',tenant)!=tenant:raise Conflict('原确认企业不一致')
        versions=[(v[1],v[2]) for v in a['saved']]
    elif kind=='direct':
        m,raw=get(f'SELECT tenant,rows FROM {SOURCE} WHERE id=?')
        if m!=tenant:raise Conflict('原保存企业不一致')
        versions=unpack(raw)
    elif kind=='life':
        m,raw=get(f'SELECT tenant,data FROM {LOG} WHERE id=?')
        a=unpack(raw)
        if m!=tenant or a['action'] not in (FOLLOW,END,CLEAR,'删除并转移'):
            raise Conflict('请从回收站或预约页办理原操作')
        versions=a['versions']
    else:raise Conflict('批次类型无效')
    for i,v in versions:
        row=db.execute(f'SELECT store,sku FROM {rules.TABLE} WHERE id=?',(i,)).fetchone()
        if not row:
            row=pair(_version(db,i,v))
        groups[tuple(row)].append((i,v,'created' if v==1 else 'changed'))
    return groups


def undo_picks(repo, source):
    with closing(read_connection(repo.path)) as db:
        db.execute('BEGIN')
        return [(*key,i,v) for key,items in batch(db,source,binding(repo.path)).items() for i,v,_ in items]


def _heads(db,pairs):
    # Include retired identities in CAS, preventing delete/recreate/delete ABA.
    ledger=defaultdict(list)
    bad=set()
    if not rules.exists(db):return ledger,bad
    sql=f"""SELECT p.store,p.sku,p.id,p.revision,p.payload,v.payload FROM json_each(?) q
        CROSS JOIN {rules.TABLE} p LEFT JOIN product_holding_versions v ON p.id=v.id AND p.revision=v.revision
        WHERE p.store=json_extract(q.value,'$[0]') AND p.sku=json_extract(q.value,'$[1]')"""
    for s,k,i,v,raw,proof in db.execute(sql,(dumps(sorted(pairs)),)):
        entry=loads(raw)
        if raw!=proof or pick(entry)!=(s,k,i,v) or not s or not k:bad.add((s,k))
        ledger[s,k].append(entry)
    rules.identify_legacy(db,(p for entries in ledger.values() for p in entries))
    return ledger,bad


def _masters(db,day,ids,tenant):
    if not ids or not rules.exists(db):return {}
    sql=f"""SELECT payload FROM {rules.TABLE} WHERE enabled=1 AND starts<=? AND
        (ends IS NULL OR ends>=?) AND json_extract(payload,'$.managed.gid') IN (SELECT value FROM json_each(?))"""
    def items():
        for raw, in db.execute(sql,(day,day,dumps(sorted(ids)))):
            entry=loads(raw)
            if entry.get('merchant') and entry['merchant']!=tenant:
                raise Conflict('关联常态含其他企业成员，请先核对原企业')
            yield entry
    return plan.groups(items(),day)


def master_values(m):
    return {k:m[k] for k in ('gid','version','label','base','base_mode') if k in m}


def _stops(r,day):
    if not r['enabled'] or r.get('end') and r['end']<day:return set()
    if not r.get('managed'):return {'normal'} if r.get('maximum')==0 else set()
    g=r['managed']
    limits={'normal':g['own'].get('maximum',g['base'].get('maximum'))}
    limits.update({e['id']:e['terms'].get('maximum') for e in g['events'] if e['end']>=day})
    return {key for key,t in limits.items() if t and t[0]==0 and not t[2]}


def _release(r,day):
    return bool(_stops(r,day))


def _range(records,day,f):
    try:
        active=[plan.project(p,day,None if f.get('issue') else f.get('step')) for p in records
                if rules.status(p,day)=='生效中' and rules.has_bounds(p)]
        return rules.range_for(active)
    except (ValueError,ArithmeticError,TypeError):
        return None


def interval(bounds):
    if bounds is None:return '待核'
    if not any(t is not None for t in bounds):return '日常模型'
    return rules.range_text(*bounds)


def title(p):
    return f"{p['name']} V{p['revision']} · {p['id'][:8]}"


def arrangement(p,day):
    g=p.get('managed') or {}
    own=' / '.join(plan.display(g['own'][t]) if t in g['own'] else '跟随' for t in plan.SIDES) if g else ''
    events='、'.join(e['label']+' '+e['start']+'～'+e['end'] for e in g.get('events',[]) if e['end']>=day)
    return ' '.join(x for x in (title(p),rules.status(p,day),rules.range_text(p.get('minimum'),p.get('maximum')),
                    '独立下/上 '+own if own else '',events) if x)


def forecast(before,after,f):
    """Comparable lower-bound gaps, never a purchasing or budget estimate."""
    pos=fixed(f.get('position'))
    if f.get('issue') or pos is None or before is None or after is None:return None,None
    def gap(bounds):
        return 0 if bounds[0] is None else max(0,fixed(bounds[0])-pos)
    delta=gap(after)-gap(before)
    return rules.scalar(rules.decimal(delta)),money(fixed(delta),fixed(f.get('price')))

def _check_target(r,day,f,products,stores,tenant):
    # Restoring or transferring positive authority requires current evidence.
    # A pure exit has no such dependency.
    s,k=pair(r)
    if not r['enabled'] or (r['end'] and r['end']<day):return
    item=products.get(k)
    from store_history import strategy_issue
    if s not in stores or (isinstance(stores,dict) and strategy_issue(stores[s])):
        raise ValueError('恢复或转移需先核对门店')
    if not item or item.get('issue') or not item.get('unit') or unit_name(item['unit'])!=unit_name(r.get('unit')):
        raise ValueError('恢复或转移需核对商品档案与库存单位')
    g=r.get('managed')
    if g:
        if not f.get('step') or f.get('issue') or not f.get('wh') or not f.get('version') or (
                f.get('unit') and unit_name(f['unit'])!=unit_name(item['unit'])):
            raise ValueError('缺有效仓档，不能确认新常态或按箱换算')
        step=f['step']
        if any(t and t[1]==plan.OFFSET for t in plan.patch_values(g,day)):
            pos=f.get('position')
            if pos is None or pos<0 or pos!=int(pos):raise ValueError('提前触发需可核库存位置')
        plan.target(dict(g,events=[]),day,step)
        for e in g['events']:
            if e['end']>=day:plan.target(g,max(e['start'],day),step)
        r.update(supply=f['wh'],pack_step=rules.scalar(rules.decimal(step)),
                 catalog_version=f['version'],**plan.target(g,day,step))
    if tenant:r['merchant']=tenant


def _project(db,row,records,selected,masters,options,f,products,stores,day):
    action=options['action']
    on=options.get('on') or day
    tenant=options['tenant']
    take=options.get('related',KEEP)
    own=options.get('own','')
    transfer=options.get('target','')
    allow=options.get('replace',False)
    uid=options['uid']
    heads={p['id']:p for p in records}
    # All current identities count for matching, never older handover shells.
    kept={i:p for i,p in heads.items() if not rules.retired(p,day) and not p.get('closed_by')}
    changes={}
    restored=[]
    note=[]
    selected_ids={i for i,v,t in selected}
    if len(selected_ids)!=len(selected):raise ValueError('重复的目标策略')
    if options.get('all_pair') and selected_ids!=set(kept):
        raise Conflict('店品原范围已变化，请重新核对全部指定约束')
    sources=[]
    for i,v,t in selected:
        p=heads.get(i)
        if not p or p['revision']!=v:raise Conflict('后续有修改或原版本不明，保留当前结果')
        if p.get('merchant') and p['merchant']!=tenant:raise Conflict('原企业不符')
        if p.get('retirement') and p['retirement'].get('merchant','')!=tenant:raise Conflict('退出企业不符')
        if options.get('gid') and (not p.get('managed') or p['managed']['gid']!=options['gid']):
            raise Conflict('非原常态成员')
        sources.append(p)
    row['original']='；'.join(arrangement(p,day) for p in sources)
    row['ids']='、'.join(p['id'] for p in sources)

    def put(p,what):
        if p.get('merchant') and p['merchant']!=tenant:raise Conflict('记录与当前企业不符')
        if p['id'] in changes:raise Conflict('同一版本不能重复办理')
        edit=dict(p,revision=p['revision']+1,action=what,operator=options['actor'],life_batch=uid,
                  life_reason=options['reason'])
        if tenant:edit['merchant']=tenant
        changes[p['id']]=edit
        kept.pop(p['id'],None)
        if not rules.retired(edit,on) and not edit.get('closed_by'):kept[edit['id']]=edit
        return edit

    def related(p,through):
        g=p.get('managed') or {}
        return [e for e in g.get('events',()) if e['end']>=through]

    def retire(p,through):
        if p['id'] not in kept or p.get('retirement'):raise Conflict('该记录已交接、已删除或有预约，请刷新核对')
        if related(p,through) and take!=DROP:raise ValueError('有关联临时安排，需明确一并结束或只办理临时')
        if p.get('managed',{}).get('own') and own!='舍弃':
            raise ValueError('存在独立调整，请明确随成员一并退出')
        if not p.get('managed') and p['enabled'] and (p['start']>day or p['end'] and p['end']>=day) and take!=DROP:
            raise ValueError('涉及临时或未来规则，需确认一并退出')
        peers=sorted([[other['id'],other['revision']] for other in records
                      if other['id'] not in selected_ids and other['id']!=p['id']
                      and not other.get('closed_by') and not rules.retired(other,day)])
        removal=dict(on=through,merchant=tenant,batch=uid,reason=options['reason'],peers=peers)
        put(dict(p,retirement=removal),'删除' if through==day else '预约退出')

    def apply(old,base,what):
        copy=deepcopy(base)
        if pair(old)!=pair(copy) or copy['id']!=old['id']:raise Conflict('原店品身份与历史不一致')
        copy['revision']=old['revision']
        if copy.get('closed_by') or copy.get('retirement'):raise Conflict('历史存在交接或退出，无法自动还原')
        if copy.get('managed'):
            g=copy['managed']
            if action in (RESTORE,UNDO) and any(x['end']>=day for x in g['events']) and take==RETAIN:
                if any(x.get('release') for x in g['events'] if x['end']>=day):
                    row['release']=True
            m=masters.get(g['gid'])
            if m and any(g[k]!=m[k] for k in ('version','base','label')):
                if not allow or action==UNDO:
                    raise Conflict('原常态已更新为 '+m['label']+' V'+str(m['version'])+'，需明确采用新常态')
                g.update(master_values(m))
                copy['name']=m['label']
                note.append('确认跟随现行常态')
            if related(copy,day) and action in (RESTORE,UNDO):
                if take==KEEP:raise ValueError('有未结束的临时安排，请选择保留或结束')
                if take==DROP:g['events']=[e for e in g['events'] if e['end']<day]
                else:note.append('保留原临时安排')
        if action==RESTORE and copy['enabled'] and (not copy['end'] or copy['end']>=day):
            copy['start']=max(day,copy['start'])
        _check_target(copy,day,f,products,stores,tenant)
        restored.append(put(copy,what))

    # A transfer must be an explicit resolution and can never silently
    # replace someone else's active/independent decision.
    for p,(_,_,typ) in zip(sources,selected):
        g=p.get('managed')
        retirement=p.get('retirement')
        if action in (CANCEL,RESTORE):
            if not retirement or (retirement['on']>day)!=(action==CANCEL):
                raise Conflict('原预约或删除状态已变化')
            prior=_version(db,p['id'],p['revision']-1)
            if p.get('temporary'):prior['temporary']=True
            if pair(prior)!=pair(p):raise Conflict('原店品身份不一致')
            if action==CANCEL:
                original=dict(prior,revision=p['revision'])
                restored.append(put(original,CANCEL))
            else:
                row['original']='；'.join(arrangement(_version(db,q['id'],q['revision']-1),day) for q in sources)
                if prior['enabled'] and (not prior['end'] or prior['end']>=day):
                    others=[v for i,v in kept.items() if i not in selected_ids and v['enabled']
                            and [i,v['revision']] not in retirement.get('peers',[])
                            and rules.exclusive(prior,v) and (not v['end'] or v['end']>=day)]
                    if others:
                        row['competing']='；'.join(arrangement(v,day) for v in others)
                        if not allow:raise Conflict('已有现行安排，保留现状。确认替换才会移除冲突项')
                        for other in others:
                            retire(other,day)
                            note.append('替换 '+title(other))
                apply(p,prior,'恢复已删除')
        elif action==UNDO:
            if typ=='created':
                if options['batch'][0]=='plan' and p.get('confirmation')!=options['batch'][1]:
                    raise Conflict('新成员确认编号不符')
                retire(p,day)
            else:
                if typ=='closed' and p.get('closed_by')!=options['batch'][1]:
                    raise Conflict('无法确认历史交接')
                if typ=='changed' and (p.get('closed_by') or retirement):
                    raise Conflict('存在后续交接或预约')
                prior=_version(db,p['id'],p['revision']-1)
                if p.get('temporary'):prior['temporary']=True
                apply(p,prior,'撤销 · 还原原值')
        else:
            if p['id'] not in kept or retirement:raise Conflict('请从正式当前记录办理，预约退出请先取消')
            if action==DELETE and not transfer:
                retire(p,on)
                continue
            if action==CLEAR:
                if g:raise ValueError('常态成员请用删除独立调整，或按策略管理中的独立调整')
                if options.get('side') not in plan.SIDES:raise ValueError('请选择要清除的一侧')
                new=dict(p)
                side=options['side']
                if new.get(side) is None:raise ValueError('该侧已无约束')
                new[side]=None
                put(new,CLEAR)
                continue
            if not g:raise ValueError('本条没有常态归属')
            new=deepcopy(p)
            dest=new['managed']
            if action==FOLLOW:
                side=options.get('side')
                if side not in plan.SIDES or side not in g['own']:raise ValueError('所选侧没有独立调整')
                del dest['own'][side]
            elif action==END:
                events=related(p,day)
                key=options.get('event','')
                if key!='*':events=[e for e in events if e['id']==key]
                if not events:raise ValueError('所选安排已结束或不属于本组')
                dest['events']=[e for e in dest['events'] if e not in events]
                note.append('结束 '+'、'.join(e['label'] for e in events))
            elif action==DELETE and transfer:
                if g['gid']==transfer or transfer not in masters:raise ValueError('请选不同的有效目标常态')
                if g['own'] and own not in ('保留','舍弃'):raise ValueError('请明确独立值的去留')
                if related(p,day) and take not in (DROP,RETAIN):raise ValueError('请确认关联安排的去留')
                if take==DROP:dest['events']=[e for e in dest['events'] if e['end']<day]
                if own=='舍弃':dest['own']={}
                dest.update(master_values(masters[transfer]),joined=day,join_reason=options['reason'])
                new['name']=dest['label']
                note.append('转入 '+dest['label'])
            else:raise ValueError('未知处理动作')
            apply(p,new,'删除并转移' if transfer else action)

    active=[x for x in kept.values() if x['enabled'] and rules.has_bounds(x) and
            (not x['end'] or x['end']>=on)]
    for r in restored:
        if r not in active:continue
        if any(x is not r and rules.exclusive(x,r) for x in active):
            raise Conflict('将产生重复归属或叠加约束，请单独核对现行安排')
    if restored and any(c.get('end') is None or c['end']>=day for c in rules.conflicts_in(active)):
        raise Conflict('原值与当前目标存在上下限冲突')
    after=_range(kept.values(),on,f)
    original=_range(records,on,f)
    row['release']=row['release'] or any(_stops(heads[i],on) - (_stops(kept[i],on) if i in kept else set())
                       for i in changes) or bool(original and original[1]==0 and (not after or after[1]!=0))
    row.update(before=interval(original),after=interval(after),note='，'.join(note) or action,
               remaining='；'.join(arrangement(p,on) for p in kept.values()) or '无其他策略',
               changes=list(changes.values()),qty=None,value=None)
    if day==on:
        qty,value=forecast(original,after,f)
        row.update(qty=qty,value=str(value) if value is not None else None)

def _check_options(opts):
    if opts['action'] not in (DELETE,RESTORE,CANCEL,UNDO,FOLLOW,END,CLEAR):
        raise ValueError('请选择办理动作')
    if not 0<len(opts['actor'].strip())<=60 or not 0<len(opts['reason'].strip())<=200:
        raise ValueError('请填写经办人和原因（分别不超过60、200字）')
    if opts.get('target') and opts['action']!=DELETE:raise Conflict('转移须在明确删除时办理')
    if opts['on']!=opts['day']:
        date.fromisoformat(opts['on'])
        if opts['action']!=DELETE or opts.get('target') or opts['on']<opts['day']:
            raise ValueError('只有退出可以预约未来日期，转移及恢复从确认时生效')


def _review(db,selection,options,facts,products,stores,progress,cancel):
    _check_options(options)
    action=options['action']
    day=options['day']
    requested=defaultdict(list)
    if not selection:raise ValueError('请先选择需要办理的策略')
    if action==UNDO:
        original=batch(db,options['batch'],options['tenant'])
        expected={(s,k,i,v) for (s,k),entries in original.items() for i,v,_ in entries}
        if set(selection)!=expected:raise Conflict('原批次范围不一致，请重新打开')
        requested=original
    else:
        for s,k,i,v in selection:requested[s,k].append((i,v,''))
    records,bad=_heads(db,requested)
    gids={options.get('gid'),options.get('target')}-{None,''}
    for items in records.values():
        for p in items:
            if p.get('managed'):gids.add(p['managed']['gid'])
    if action==UNDO:
        for items in requested.values():
            for i,v,kind in items:
                if v>1 and kind!='created':
                    try:prev=_version(db,i,v-1)
                    except Conflict:continue
                    if prev.get('managed'):gids.add(prev['managed']['gid'])
    masters=_masters(db,day,gids,options['tenant'])
    revised=None
    if action==UNDO and options['batch'][0]=='plan':
        logged=loads(db.execute('SELECT receipt FROM holding_actions WHERE id=?',(options['batch'][1],)).fetchone()[0])
        if logged['action']['op']==plan.REVISE:
            revised=logged['action']['gid']
            if masters.get(revised,{}).get('members')!=set(requested):
                raise Conflict('统一修订后成员已有变化，需先单独核对，不撤销整组')
            # The entire revision moves back together or not at all.
            masters.pop(revised,None)
    if options.get('gid') and set(requested)!=masters.get(options['gid'],{}).get('members'):
        raise Conflict('整项成员范围已变化，请重新核实全体成员')
    if options.get('target') and options['target'] not in masters:raise Conflict('目标常态已失效')
    rows=[]
    for n,(key,selected) in enumerate(requested.items()):
        if n%250==0:
            checkpoint(cancel)
            progress(f'核对 {n:,}/{len(requested):,} 组 · {key[0]}')
        current=records[key]
        f=facts.get(key,{})
        row=dict(store=key[0],sku=key[1],product=current[0]['product'] if current else key[1],
                 guard=rules.pair_version(current),before=interval(_range(current,options['on'],f)),after='保留',
                 competing='',note='',ids='、'.join(i for i,v,t in selected),release=False,changes=[],
                 original='',remaining='；'.join(arrangement(p,day) for p in current if not p.get('closed_by') and not rules.retired(p,day)),
                 qty=None,value=None,issue='',evidence=f.get('issue') or f.get('wh') or '无仓档或库存依据')
        rows.append(row)
        try:
            if key in bad:raise Conflict('原店、品、策略或版本凭据不完整')
            if any(p.get('merchant') and p['merchant']!=options['tenant'] for p in current if not rules.retired(p,day)):
                raise Conflict('原策略所属企业与本机不一致')
            _project(db,row,current,selected,masters,options,f,products,stores,day)
        except (ValueError,ArithmeticError,TypeError,KeyError) as exc:
            row.update(issue=str(exc) or '原配置不完整',changes=[],release=False,after='保留')
    # Restoring a removed master in several steps must not fork its definition.
    definitions={}
    for row in rows:
        for p in row['changes']:
            g=p.get('managed')
            if g and not p.get('retirement'):
                if definitions.setdefault(g['gid'],master_values(g))!=master_values(g):
                    raise Conflict('恢复批次包含同一常态的不同版本，请拆分核对')
    if revised and any(r['issue'] for r in rows):
        for r in rows:
            r.update(changes=[],issue=r['issue'] or '同一修订有后续变更，整项保留',after='保留',release=False)
    saved=sum(bool(r['changes']) for r in rows)
    changed=sum(len(r['changes']) for r in rows)
    return dict(rows=rows,options=options,selection=selection,count=saved,changed=changed,
                skipped=len(rows)-saved,stop=any(r['release'] for r in rows),
                masters={k:master_values(m) for k,m in masters.items()})


def fingerprint(review):
    return plan.stamp(review)


def preview(repo,selection,options,facts,products,stores,progress=lambda x:None,cancel=None):
    day=today()
    opts=dict(options,uid=uuid4().hex,day=day,on=options.get('on') or day)
    if opts['tenant']!=binding(repo.path):raise Conflict('当前企业已变化，请重新打开')
    with closing(read_connection(repo.path)) as db:
        db.execute('BEGIN')
        result=_review(db,selection,opts,facts,products,stores,progress,cancel)
    return result


def commit(repo,review,facts,products,stores,progress=lambda x:None,cancel=None,*,release=False,partial=False):
    opts=review['options']
    uid=opts['uid']
    if not review['count']:raise Conflict('没有可提交的记录')
    if review['skipped'] and not partial:raise Conflict('请核实跳过项并明确仅办理已核范围')
    if review['stop'] and not release:raise Conflict(plan.STOP)
    tenant=opts['tenant']
    if binding(repo.path)!=tenant:raise Conflict('企业已切换，未保存')
    digest=fingerprint(review)
    with transaction(repo.path,cancel,operation='product_holding.save',progress=progress) as db:
        db.execute(RUN_SCHEMA)
        existing=db.execute(f'SELECT digest,data FROM {LOG} WHERE id=?',(uid,)).fetchone()
        if existing:
            if existing[0]!=digest:raise Conflict('该编号已有其他回执，请核对')
            return unpack(existing[1])
        if today()!=opts['day']:raise Conflict('已跨业务日，请重新核对')
        again=_review(db,review['selection'],opts,facts,products,stores,progress,cancel)
        if fingerprint(again)!=digest:raise Conflict('成员、版本或库存依据发生变化，未写入。请重新预览')
        if opts.get('target') or opts['action'] != DELETE:
            from store_history import require_strategy
            require_strategy(db,(p['store'] for row in again['rows'] for p in row['changes']
                                if p['enabled'] and (not p['end'] or p['end']>=opts['day'])),stores)
        stamp=now()
        versions=[]
        for n,r in enumerate(again['rows']):
            if not n%250:
                checkpoint(cancel)
                progress(f"保存与核对 {n:,}/{len(again['rows']):,} 组")
            for p in r.pop('changes'):
                p['saved']=stamp
                rules.write_version(db,p)
                versions.append([p['id'],p['revision']])
        rules.guard_versions(db,[i for i,_ in versions])
        action='删除并转移' if opts.get('target') else opts['action']
        summary=f"{opts['on']} 起 · {again['count']:,} 组 / {len(versions):,} 条 · 跳过 {again['skipped']:,} 组 · "+opts['reason']
        result=dict(id=uid,at=stamp,action=action,options=opts,versions=versions,count=again['count'],
                    skipped=again['skipped'],rows=again['rows'],summary=summary,release=release,partial=partial)
        encoded=pack(result)
        db.execute(f'INSERT INTO {LOG} VALUES(?,?,?,?,?,?,?)',(uid,stamp,opts['actor'],tenant,action,digest,encoded))
        checkpoint(cancel)
        if binding(repo.path)!=tenant or today()!=opts['day']:raise Conflict('企业或业务日已变化，未保存')
    return unpack(encoded)
