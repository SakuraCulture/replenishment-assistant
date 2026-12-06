"""Read-only progress for the latest signed day of each current policy version."""
from collections import defaultdict
import sqlite3

import policy_progress as pp
import policy_round as rounds
from runtime_support import checkpoint

HEADERS=('政策 · 版本','本轮分配','已关联 PO','无差额/目标','有差额','待核','未签发',
         '业务日','时段状态','门店数','目标方式','有效期（北京时间）')
FILTERS=('全部进度','分配完毕','待关联 PO','有差额','待核','有未签发')
READ_ERRORS=(sqlite3.Error,ValueError,KeyError,TypeError,OSError,ArithmeticError)


def cells(stats):
    if 'legacy' in stats:
        return (stats['legacy'],'—','—','—','—','—',stats['day'] or '—')
    if stats.get('issue'):
        return ('进度待核','待核','待核','—',stats.get('review','待核'),'—',stats.get('day') or '—')
    n=stats['orders']
    if stats['done']:label='分配完毕'
    elif stats['review']:label='待核原单'
    elif not stats['targets']:label='无有效目标'
    elif not n:label='未签发'
    elif stats['unsigned']:label='部分未签发'
    elif stats['linked']:label='分配中'
    else:label='待关联 PO'
    known=stats['covered']+stats['gaps']
    ratio=f"{stats['linked']}/{n}" if n else '—'
    coverage=f"{stats['covered'] if known else '—'}/{stats['targets']}" if stats['targets'] else '—'
    if stats['provisional']:coverage=stats['stage']+'暂计 '+coverage
    return (label,ratio,coverage,stats['gaps'] if known else '—',stats['review'],
            stats['unsigned'],stats['day'] or '—')


def includes(stats,choice):
    return (choice==FILTERS[0] or
            choice==FILTERS[1] and stats.get('done') or
            choice==FILTERS[2] and stats.get('orders',0)>stats.get('linked',0) or
            choice==FILTERS[3] and stats.get('gaps') or
            choice==FILTERS[4] and (stats.get('review') or stats.get('issue')) or
            choice==FILTERS[5] and stats.get('unsigned'))


def load(path,data,selected,progress=lambda _:None,cancel=None):
    """Resolve a shared warehouse order once, without querying either platform."""
    sp=pp.plans
    stats,headers,errors={}, {}, {}
    owners=defaultdict(set)
    events=defaultdict(list)
    selected_round=None
    versions={key:v for key,_,v in data}
    with sp.connection(path) as db:
        for key,title,v in data:
            checkpoint(cancel)
            progress('读取本轮政策 · '+title)
            try:
                body=sp.read(db,key,v)
                if body.get('execution')!='daily':
                    wave=db.execute('SELECT wave,stamp FROM special_runs WHERE plan=? AND version=? '
                                    'ORDER BY wave DESC LIMIT 1',(key,v)).fetchone()
                    stats[key]=dict(legacy=f'独立 · 第{wave[0]}轮' if wave else '独立 · 未分配',
                                    day=wave[1][:10] if wave else '')
                    continue
                for h in pp.history_heads(db,body['stores'],plan=key,version=v,latest=True):
                    id_=(h['oid'],h['warehouse'],h['revision'])
                    headers[id_]=h
                    owners[id_].add(key)
            except READ_ERRORS as exc:
                errors[key]=str(exc) or '请刷新工作台'
        checkpoint(cancel)
        links=pp.purchase.bindings(db,list(headers.values()))
        for i,(id_,h) in enumerate(headers.items(),1):
            checkpoint(cancel)
            progress(f'核对本机仓单与采购关联 {i}/{len(headers)}')
            try:
                for e in pp.head_events(db,h,links):
                    checkpoint(cancel)
                    a=e[2]
                    key=a['plan']
                    if key in owners[id_] and a['version']==versions[key]:
                        events[key].append(rounds.project(*e))
            except READ_ERRORS as exc:
                for key in owners[id_]:errors[key]=str(exc) or '仓单依据待核'
        for key,_,v in data:
            checkpoint(cancel)
            if key in stats:continue
            try:
                body=sp.read(db,key,v)
                rows,summary,stats[key]=rounds.snapshot(body,[] if key in errors else events.pop(key,[]),
                                                        errors.get(key,''))
                if key==selected:selected_round=(key,v,rows,summary)
            except READ_ERRORS as exc:
                stats[key]=dict(issue=str(exc) or '政策依据待核')
    return stats,selected_round
