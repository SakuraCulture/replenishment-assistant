"""Interactive adjustment only. A blank pair never becomes a creation without consent."""
from collections import Counter,defaultdict
from hashlib import sha256
import json
import product_strategies as rules
from work_repository import Conflict

MODIFY,CREATE,SKIP,CHECK=GROUPS=('可修改','待确认新增','已跳过','待核')
def present(x):
    return x is not None and (not isinstance(x,str) or bool(x.strip()))

def match(job,raw,pair,current):
    if pair not in job.basis:
        raise ValueError('缺少原核对依据，请重新选定范围')
    before=job.basis[pair]
    if rules.pair_version(before)!=rules.pair_version(current.get(pair,())):
        raise ValueError('原版本已变化，请核对最新正式值')
    before=[v for v in before if not v.get('closed_by')]
    if raw.get('id'):
        chosen=[p for p in before if p['id']==raw['id'] and p['revision']==raw.get('revision')]
        if not chosen:raise ValueError('原记录或版本已变化，不能转为新增')
    elif raw.get('revision') is not None:
        raise ValueError('原策略编号缺失，请核对原记录')
    else:
        chosen=before
    if not chosen:
        return None
    if len(chosen)!=1 or len(before)>1 and not raw.get('_picked'):
        raise ValueError('多条候选，请在逐组合中点「核对原记录」指定一条')
    found=chosen[0]
    if found.get('temporary') and not raw.get('id'):
        raise ValueError('临时调整须明确指定原记录，请先核对')
    if (found['store'],found['sku'])!=pair:
        raise ValueError('原店品身份不一致，请核对原记录')
    if not found['enabled']:raise ValueError('原策略已停用，请单独核对恢复')
    if found['end'] and found['end']<job.day:raise ValueError('原策略已到期，请单独处理有效期')
    if found['start']>job.day and not raw.get('_picked'):
        raise ValueError('原策略尚未开始，请核对原记录和生效日期')
    return found

def isolate(proposal, job, keys):
    # Include all dependent rules in the warning, even when prepare marked only one conflict line.
    issues={i['line']:i for i in proposal['notices']}
    if not issues:return
    by_pair={(i['store'],i['sku']):i['reason'] for i in issues.values()}
    for n in keys:
        row=job.row(n)
        pair=row['store'],row['sku']
        if pair in by_pair and n not in issues:
            proposal['notices'].append(dict(store=pair[0],sku=pair[1],line=n,reason='同店品一并核对 · '+by_pair[pair]))
    for name in ('changes','pairs'):
        def clean(item):
            r=item.get('values',item)
            return (r['store'],r['sku']) not in by_pair
        proposal[name]=[i for i in proposal[name] if clean(i)]

def classify(report):
    props=report['proposal']
    labels=dict.fromkeys(report['keys'],SKIP)
    reasons=dict.fromkeys(labels,'未填限制或没有可清除的原限制')
    for r in props['requests']:reasons[r['line']]='与原规则一致'
    for change in props['changes']:
        n=change['line']
        labels[n]=MODIFY if change['before'] else CREATE
        reasons[n]=labels[n]
    for n,issue in report['issues'].items():
        labels[n]=CHECK
        reasons[n]=issue
    report.update(operations=labels,operation_counts=dict(Counter(labels.values())),explanations=reasons)
    for kind in GROUPS:
        group={n for n,k in labels.items() if k==kind}
        if group:report['groups'][kind]=group

def partition(job, report, keys):
    """Partition before recalculating. Hidden or excluded same-pair edits may not be split."""
    from strategy_job import pair_of
    selected=set(keys)
    blocked={pair_of(job.row(n)) for n in (job.pending()|job.pending(outside=True))-selected}
    result={k:set() for k in GROUPS}
    for n in selected:
        label=report['operations'][n]
        result[CHECK if pair_of(job.row(n)) in blocked else label].add(n)
    return result

def seal(job, report, groups, include):
    changes=report['proposal']['changes']
    edits={c['line'] for c in changes if c['before']}
    adds={c['line'] for c in changes if not c['before']}
    skip=set(report['keys'])-edits-adds
    if (edits!=groups[MODIFY] or adds!=(groups[CREATE] if include else set()) or skip!=groups[SKIP]
        or any(report['operations'][n]!=SKIP for n in skip)):
        raise Conflict('实际可办范围变化，请重新核对各类数量')
    from strategy_job import pack
    report['adjustment']=dict(authorized=sorted(adds),period=job.new_period if adds else None,
        skipped=sorted(skip),withheld=len(groups[CREATE]-adds),issues=len(groups[CHECK]),
        fingerprint=sha256(pack([job.uid,job.rev,report['keys'],report['proposal']['requests']])).hexdigest())

def verify(job,report):
    from strategy_job import pack
    auth=report.get('adjustment',{})
    requests=report['proposal']['requests']
    planned=[job.request(n,job.basis) for n in sorted(report['keys'])]
    additions=sorted(r['line'] for r in requests if not r.get('id'))
    digest=sha256(pack([job.uid,job.rev,report['keys'],requests])).hexdigest()
    if ([r for r in planned if r is not None]!=requests or auth.get('authorized')!=additions or
        auth.get('fingerprint')!=digest or additions and (not job.new_period or auth['period']!=job.new_period)):
        raise Conflict('本次新增、原记录或生效期限尚未核对，未写入')
    return {r['line'] for r in requests}

def check_skips(db,job,report):
    from strategy_job import pair_of
    empty={pair_of(job.row(n)) for n in report['adjustment']['skipped'] if not job.basis.get(pair_of(job.row(n)))}
    if empty and rules.exists(db):
        for pair in db.execute(f"SELECT store,sku FROM {rules.TABLE} WHERE store IN (SELECT value FROM json_each(?)) AND COALESCE(json_extract(payload,'$.retirement.on'),'9999-12-31')>?",
                                (json.dumps(sorted({s for s,k in empty})),job.day)):
            if tuple(pair) in empty:raise Conflict('原空店品已有策略，请重新核对')

def receipt(job,report,trail):
    from strategy_job import pair_of
    info=report['adjustment'].copy()
    info['skip_rows']=[(n,*pair_of(job.row(n)),report['explanations'][n]) for n in info['skipped']]
    info['retained_rows']=[(n,*pair_of(job.row(n))) for n in sorted((job.pending()|job.pending(outside=True))-set(report['keys']))]
    info['original']=[(c['line'],(c['before'] or {}).get('id'),(c['before'] or {}).get('revision'))
                      for c in report['proposal']['changes']]
    trail['adjustment']=info



def receipts(repo):
    from contextlib import closing
    from strategy_job import ARCHIVE,unpack,ADJUST
    from work_repository import read_connection
    records=[]
    with closing(read_connection(repo.path)) as db:
        if not db.execute('SELECT 1 FROM sqlite_schema WHERE name=?',(ARCHIVE,)).fetchone():return records
        for token,stamp,actor,body in db.execute(f'SELECT token,stamp,operator,details FROM {ARCHIVE} ORDER BY rowid DESC'):
            data=unpack(body)
            if data.get('operation')==ADJUST and 'adjustment' in data:
                records.append((token,stamp,actor,data['job'],len(data['saved']),len(data['adjustment']['retained_rows'])))
    return records


def recall(repo,token):
    from contextlib import closing
    from strategy_job import ARCHIVE,unpack
    from work_repository import read_connection,loads
    with closing(read_connection(repo.path)) as db:
        db.execute('BEGIN')
        job,raw=db.execute(f'SELECT job,details FROM {ARCHIVE} WHERE token=?',(token,)).fetchone()
        data=unpack(raw)
        extra=data['adjustment']
        if data['job']!=job or sorted([r[0] for r in data['saved']]+extra['skipped'])!=data['submitted']:
            raise Conflict('回执范围与提交清单不一致')
        found={v[0]:loads(v[1]) for v in db.execute(
            """SELECT json_extract(j.value,'$[0]'),v.payload FROM json_each(?) AS j JOIN product_holding_versions AS v
            ON v.id=json_extract(j.value,'$[1]') AND v.revision=json_extract(j.value,'$[2]')""",(json.dumps(data['saved']),))}
    rows=[]
    for n,key,rev,action in data['saved']:
        v=found.get(n,{})
        if v.get('id')!=key or v.get('revision')!=rev or v.get('action')!=action:
            raise Conflict('历史版本与提交回执不一致，请核对历史记录')
        rows.append((n,v['store'],v['sku'],action,f'V{rev}',key))
    rows.extend((n,s,k,'跳过','—',why) for n,s,k,why in extra['skip_rows'])
    rows.extend((n,s,k,'当时保留','—','见原作业或后续回执') for n,s,k in extra['retained_rows'])
    return rows,extra
