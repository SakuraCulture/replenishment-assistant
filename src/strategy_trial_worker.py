"""Pure, bounded worker for a complete store. Does not adopt or persist any formal calculation."""
from collections import defaultdict
from decimal import Decimal as D
from hashlib import sha256
from time import perf_counter
import os

import batch_service
from result_semantics import exclusion_reason, numeric, order_quantity, order_amount
from scheduled_snapshots import Reference
from strategy_stock import fixed, money
from strategy_trial_inputs import routed_local, expand, pinned_settings, proof, source_shape
from strategy_trial_store import read, save, packed, verified_bytes
from work_memory import snapshot


def calculate_store(part,store,options,profile):
    return batch_service.calculate_store(part,store,options,profile,_trial_rows_only=True)


def serial_line(row):
    return [row['B'],row['AU'],row['E'],row.get('G'),row.get('_source'),
            row.get('_meta',{}).get('export_row'),row.get('K'),row.get('L'),row.get('BD'),row.get('V'),
            row.get('AW'),row.get('_signing_block') or '',exclusion_reason(row) or '',
            order_quantity(row),order_amount(row)]


def project(store, result, head):
    rows = result['rows']
    shape, problem = source_shape(rows,store)
    if problem or shape != head['shape'] or len(rows)!=head['count']:
        raise ValueError(problem or '整店源行、库存、单位、步长或供货归属已变化')
    by_site = defaultdict(list)
    projection = {}
    for row in rows:
        line = serial_line(row)
        w, k, q = line[1], line[2], line[13]
        if routed_local(row) and q == '未计算':
            # No central demand in either scenario. Never price a local purchase.
            line[13] = q = 0
        if not numeric(q):
            raise ValueError(f'{k} 自动建议量待核，不能计入完整门店')
        meta = row.get('_meta',{})
        by_site[w].append(line)
        projection[k] = [w, q, row.get('G'), row.get('K'), row.get('L'), row.get('J'), row.get('BD'),
                         meta.get('product_revision'), (meta.get('routing') or {}).get('assigned'),
                         row.get('_source'), line[12], line[14]]
    ledger = {}
    for warehouse, values in by_site.items():
        ledger[warehouse] = dict(rows=len(values), qty=sum(r[13] for r in values),
              amount=str(sum(D(str(r[14])) for r in values if numeric(r[14]))),
              unknown=sum(not numeric(r[14]) for r in values),
              signature=sha256(packed(values)).hexdigest())
    return dict(store=store,shape=shape,rows=projection,ledger=ledger)


def applicable(value, store, head):
    return (isinstance(value,dict) and value.get('store')==store and value.get('shape')==head['shape']
            and len(value.get('rows',{}))==head['count'] and bool(value.get('ledger')))


def compare(store, request, a, b):
    old,new = a['rows'],b['rows']
    if old.keys()!=new.keys():
        raise ValueError('两侧源行未对齐，请核对完整版资料')
    chosen = set(request['wanted'])
    deltas, missing = {}, set(chosen)-old.keys()
    sides, linked = defaultdict(lambda:[D(0),D(0),0]), {}
    costs, revisions = request['prices']
    unresolved = 0
    for k,v in old.items():
        w, before, unit, stock, transit, month, step, revision, actual, source, denied, _ = v
        after = new[k][1]
        if new[k][0]!=w or v[2:11]!=new[k][2:11]:
            raise ValueError(f'{k} 归属仓或计量依据不一致')
        if w == '地采' and source == '地采商品':
            if k in chosen:
                missing.add(k)
            continue
        if k in chosen or before!=after:
            deltas[k] = [before,after,w]
            if k not in chosen:
                linked[k] = v
        if not before and not after:
            continue
        price = costs.get(w,{}).get(k)
        if not price or price[1]!=unit or price[0] is None or actual!=w or not revision or revision not in revisions.get(w,()):
            unresolved += 1
            sides[w][2] += 1
            continue
        p = D(str(price[0]))
        sides[w][0] += money(D(str(before)),p)
        sides[w][1] += money(D(str(after)),p)
    return dict(store=store, wanted=len(chosen), delta=deltas, extra=linked, missing=sorted(missing),
                ledger=[a['ledger'],b['ledger']], prices={w:[str(x),str(y),m] for w,(x,y,m) in sides.items()},
                versions={w:sorted(a) for w,a in revisions.items()}, unknown=unresolved, base=request['base'], future=request['future'], scope=request['key'])


def execute(request):
    """Only pass one store's inputs or verified references across the process boundary."""
    started=perf_counter()
    store, home, head = request['store'], request['home'], request['head']
    calls, answers, spans = [], [], {}
    part = settings = None
    for name, bound in (('base',request['original']), ('future',request['proposed'])):
        cache_key = request[name]
        stamp=perf_counter()
        data = read(home,'auto',cache_key)
        spans[name+'_read']=round(perf_counter()-stamp,5)
        if not applicable(data,store,head):
            if part is None:
                stamp=perf_counter()
                part = expand(request['part'],store)
                settings = request['settings']
                if isinstance(settings,Reference):
                    settings = pinned_settings(settings)
                elif hasattr(settings,'settings'):
                    settings = settings.settings()
                if proof(settings)!=head['settings']:
                    raise ValueError('原作业计算参数已更新')
                if not part['normalized']:
                    raise ValueError('原始资料没有本店商品明细')
                spans['inputs']=round(perf_counter()-stamp,5)
            options = dict(settings)
            if bound:
                options['product_holding']=bound
            start = perf_counter()
            result = calculate_store(part,store,options,request['profile'])
            calls.append(dict(side=name,seconds=round(perf_counter()-start,5),lines=len(result['rows'])))
            stamp=perf_counter()
            data = project(store,result,head)
            del result
            save(home,'auto',cache_key,data)
            spans[name+'_write']=round(perf_counter()-stamp,5)
        answers.append(data)
    stamp=perf_counter()
    outcome = compare(store,request,*answers)
    outcome['dependencies']=[verified_bytes(home,'auto',request[s]).hex() for s in ('base','future')]
    save(home,'scenario',request['key'],outcome)
    spans['comparison']=round(perf_counter()-stamp,5)
    return dict(result=outcome, spans=spans, calls=calls, pid=os.getpid(), seconds=round(perf_counter()-started,5),
                peak=snapshot().get('peak_working_bytes'))
