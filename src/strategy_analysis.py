"""Read-only decision support. All totals project a single set of store/SKU results."""
from collections import defaultdict, Counter
from copy import deepcopy
from decimal import Decimal
from uuid import uuid4
from hashlib import sha256
import pickle
from time import monotonic, sleep

from product_strategy_impact import source_day
from strategy_stock import fixed, money, evidence, live_key, estimate, digest, inbound_text
from scheduled_snapshots import Reference, identity_for
from result_semantics import numeric, order_quantity
from runtime_support import checkpoint, Cancelled
from strategy_job import examine, classify
from strategy_trial_store import MODEL, signature, read, save, folder, restore_facts
from strategy_trial_inputs import head_for, ref_guard, proof
import strategy_valuation as valuation
from version_info import MODEL_VERSION
import product_strategies as rules


def stamp(host,catalog,day):
    jobs=getattr(host,'results',{}) or {}
    return (MODEL_VERSION,day,host.job_day,id(host.loaded),id(host.profile),id(catalog),bool(host.input_dirty),
            tuple((s,live_key(jobs,s)) for s in sorted(jobs)))


def input_signatures(shops,inventory,loaded,profile,cancel=None):
    """Fingerprint only; never deserialize. Run off the UI thread, including the final check."""
    if not inventory:
        return {}
    wanted=set(shops)&inventory.keys()
    if not wanted:
        return {}
    raw=defaultdict(list)
    common=sha256()
    if loaded:
        for field in ('config','hashes','blocked','supply_route','import_audit','catalogs'):
            common.update(pickle.dumps(loaded.get(field),protocol=5))
        common.update(pickle.dumps(profile,protocol=5))
        from scheduled_snapshots import Rows
        sources=loaded.get('normalized',())
        for source in sources.for_stores(wanted) if isinstance(sources,Rows) else sources:
            if source[0].get('B') in wanted:
                raw[source[0]['B']].append(source)
    signatures={}
    for s in sorted(wanted):
        checkpoint(cancel)
        result=inventory[s]
        h=common.copy()
        h.update(pickle.dumps(raw[s],protocol=5))
        for k in ('version','effective_settings','import_audit','product_holding_identity','new_products','preissue'):
            h.update(pickle.dumps(result.get(k),protocol=5))
        rows=result.get('rows',())
        # Keep the working buffer bounded, but share field names within each
        # block. No executable order row is required for an inventory observation.
        for i in range(0,len(rows),256):
            checkpoint(cancel)
            h.update(pickle.dumps(rows[i:i+256],protocol=5))
        signatures[s]=h.hexdigest()
    return signatures


def analyze(terms,facts,models=None):
    before,after=terms
    low,high=after
    f=dict(facts)
    position=f.get('position')
    problems=[]
    if position is None:
        problems.append(f.get('stock_issue') or ('有效在途待核' if f.get('available') is not None else
                        '可用库存待核' if f.get('transit') is not None else '库存或有效在途待核'))
    if not f.get('wh'):
        problems.append('供货仓或仓资料版本待核')
    if f.get('price') is None:
        problems.append('采购价待核')
    gap=max(Decimal(0),Decimal(str(low))-position) if position is not None and low is not None else None
    over=max(Decimal(0),position-Decimal(str(high))) if position is not None and high is not None else None
    f.update(old=before,new=after,gap=gap,over=over,gap_cost=money(gap,f.get('price')),
             target=money(fixed(low),f.get('sale')),ceiling=money(fixed(high),f.get('sale')))
    if models is not None and position is not None and f.get('wh'):
        old,new=models
        delta=new-old
        inc,dec=max(delta,Decimal(0)),max(-delta,Decimal(0))
        f.update(original=old,proposed=new,increase=inc,decrease=dec,
                 cost=money(inc,f.get('price')),saving=money(dec,f.get('price')))
        if f['cost'] is not None:
            f.update(original_cost=money(old,f['price']),proposed_cost=money(new,f['price']))
            f['net']=f['proposed_cost']-f['original_cost']
            f['rounding']=f['net']-(f['cost']-f['saving'])
            f.update(cost=max(Decimal(0),f['net']),saving=max(Decimal(0),-f['net']))
        if f.get('month') and f['month']>0:
            f['depth']=round((position+new)*30/f['month'],2)
    else:
        problems.append('缺同源模型对照')
    f['pending']='、'.join(problems)
    return estimate(before,after,f)


def freeze(store,entries,day):
    items=defaultdict(list)
    for p in entries:
        if p['store']==store and rules.status(p,day)=='生效中' and rules.has_bounds(p):
            items[p['sku']].append(p)
    if items:
        return dict(schema=1,pack_rule=2,day=day,items=dict(items))


def simulate(loaded,profile,result,store,existing,changes,day,cancel):
    """Call the actual store model twice. Never infer a purchase delta from a target gap."""
    from batch_service import calculate_store
    if not loaded or not result or source_day(result,store)!=day:
        return {}
    if result.get('version',{}).get('model_version')!=MODEL_VERSION or result.get('preissue'):
        return {}
    if result.get('new_products') and not result['new_products'].get('automatic'):
        return {}
    settings=result.get('effective_settings')
    if not settings or not settings.get('warehouses'):
        return {}
    original={p['id']:p for p in existing}
    future=original.copy()
    for c in changes:
        before=c['before']
        key=before['id'] if before else 'trial-'+str(c['line'])
        future[key]={**c['values'],'id':key,'revision':before['revision']+1 if before else 1}
    def mapping(rows):
        values={}
        for r in rows:
            sku=r['E']
            if (sku in values or not r.get('_source') or r.get('_signing_block') or r.get('_meta',{}).get('blocking')
                or not numeric(order_quantity(r))):
                values[sku]=None
            else:
                values[sku]=((r.get('B'),r.get('AU'),r.get('K'),r.get('L'),r.get('I'),r.get('J'),
                              r.get('BD'),r.get('_meta',{}).get('product_revision')),fixed(order_quantity(r)))
        return values
    actual=mapping(result['rows'])
    answers=[]
    for scenario in (original,future):
        checkpoint(cancel)
        job=deepcopy(settings)
        job.pop('product_holding',None)
        bound=freeze(store,scenario.values(),day)
        if bound:
            job['product_holding']=bound
        # Input objects and frozen run settings stay untouched. Model writes only to private copies.
        last=monotonic()
        def cooperate(_):
            nonlocal last
            if monotonic()-last>=.035:
                # Yield the interpreter between model steps, including to the GUI and draft writer.
                checkpoint(cancel)
                sleep(.001)
                last=monotonic()
        r=calculate_store(loaded,store,job,profile,cancel=cancel,progress=cooperate)
        answers.append(mapping(r['rows']))
    old,new=answers
    if not actual.keys()==old.keys()==new.keys():
        return {}
    return {s:(old[s][1],new[s][1]) for s,ref in actual.items()
            if ref and old[s] and new[s] and old[s][0]==new[s][0]==ref[0]}


def total(rows):
    items=list(rows)
    out=dict(count=len(items),changed=sum(1 for r in items if r.get('changed')),
             indirect=sum(1 for r in items if r.get('indirect')),
             met=sum(1 for r in items if r.get('gap')==0),
             unmet=sum(1 for r in items if (r.get('gap') or 0)>0),
             simulated=sum(1 for r in items if r.get('settled')),
             historical=sum(1 for r in items if r.get('historical')),
             quick_count=sum(1 for r in items if r.get('position') is not None and not r.get('historical') and not r.get('settled')),
             more=sum(1 for r in items if (r.get('cover_delta') or 0)>0),
             less=sum(1 for r in items if (r.get('cover_delta') or 0)<0),
             pack_risk=sum(1 for r in items if r.get('pack_risk')),
             excluded=sum(1 for r in items if r.get('denied')),
             stock_unknown=sum(1 for r in items if r.get('position') is None and not r.get('indirect')),
             sale_unknown=sum(1 for r in items if r.get('sale') is None and not r.get('indirect')),
             cost_unknown=sum(1 for r in items if r.get('price') is None),
             waiting=sum(bool(r.get('pending')) for r in items))
    for k in ('gap','gap_cost','increase','decrease','cost','saving','net','target','ceiling',
              'cover_before','cover_after','cover_value','cover_add','cover_cut','cover_delta','missed'):
        known=[r[k] for r in items if r.get(k) is not None and not r.get('historical')
               and (not r.get('indirect') or k in ('increase','decrease','cost','saving','net'))]
        out[k]=sum(known) if known else None
        out[k+'_known']=len(known)
    net=[v for v in items if v.get('net') is not None and not v.get('historical')]
    out.update(direct_net=sum(v['net'] for v in net if v.get('changed')) if net else None,
               linked_net=sum(v['net'] for v in net if not v.get('changed')) if net else None,
               rounding=sum(v.get('rounding',0) for v in net) if net else None)
    return out


def rollup(details,axis):
    buckets=defaultdict(list)
    for pair,f in details.items():
        buckets[pair[axis]].append(f)
    return {k:total(v) for k,v in buckets.items()}


def summarize(report, details):
    stores=rollup(details,0)
    if not stores:
        aggregate=total([])
    else:
        aggregate={}
        for name in next(iter(stores.values())):
            known=[row[name] for row in stores.values() if row[name] is not None]
            aggregate[name]=sum(known) if known else None
    report.update(details=details, stores=stores, skus=rollup(details,1),summary=aggregate)
    return report


def check_scope(job, proposal, inventory, catalog, cancel):
    """A price-qualified SKU cannot silently become an unconditional SKU."""
    from product_strategy_batch import check_actual
    by_store=defaultdict(dict)
    for req in proposal['requests']:
        if req.get('sku') in job.specs and req.get('enabled') is not False:
            by_store[req['store']][req['sku']]=req['line']
    for s, ids in by_store.items():
        checkpoint(cancel)
        try:
            facts=evidence(inventory.get(s),s,ids,catalog,job.day,cancel)
        except Cancelled:
            raise
        except (ValueError, KeyError, OSError, RuntimeError):
            facts={}
        for k,n in ids.items():
            wh=facts.get(k,{}).get('wh')
            if (not wh or job.routes.get((s,k))!=wh or
                    wh in job.scope_revisions and job.scope_revisions[wh]!=catalog.meta[wh]['revision'] or
                    not check_actual(catalog.products[k],job.specs[k],wh)[0]):
                proposal['notices'].append(dict(line=n,store=s,sku=k,
                      reason='实际供货仓、箱规版本或售价选品依据变化，请重新选品核对范围'))


def roster_proof(stores,selected):
    fields=('code','name','outside','primary','secondary','status','archived','template','current_template',
            'identity_error','enterprise','local_basis','strategy_block')
    return {s:digest(tuple(stores[s].get(k) for k in fields)) if s in stores else None for s in selected}


def ledger_versions(repo,shops):
    """Capture every version in each affected store, even when the user skips the model."""
    from contextlib import closing
    import json
    from work_repository import read_connection
    versions={s:[] for s in shops}
    if not versions:
        return {}
    with closing(read_connection(repo.path)) as db:
        if rules.exists(db):
            sql=f'SELECT store,id,revision FROM {rules.TABLE} WHERE store IN (SELECT value FROM json_each(?))'
            for s,i,v in db.execute(sql,(json.dumps(list(versions)),)):
                versions[s].append((i,v))
    return {s:tuple(sorted(rows)) for s,rows in versions.items()}


def check_rules(job, keys, repo, stores, catalog, inventory, context, cancel, *, normal_stores=False):
    if job.form:
        from strategy_import import evaluate,bind
        detail={}
        proposal,products,current=evaluate(job,keys,repo,catalog,stores,cancel,detail)
        if normal_stores:
            from strategy_store_scope import select
            keys,proposal=select(job,detail,proposal,current,stores,products,cancel)
    else:
        proposal,products,current=examine(job,keys,repo,catalog,stores,cancel)
    if job.specs:
        check_scope(job,proposal,inventory,catalog,cancel)
    from strategy_job import ADJUST
    mixed=job.kind==ADJUST and not job.source
    if mixed:
        from strategy_adjustment import isolate
        isolate(proposal,job,keys)
    groups=defaultdict(set)
    issues={}
    for issue in proposal['notices']:
        groups[classify(issue)].add(issue['line'])
        issues[issue['line']]=issue['reason']
    must_check=any(r.get('enabled') is not False or not r.get('id') or
                   any(k in r for k in ('minimum','maximum','name','reason','start','end'))
                   for r in proposal['requests'])
    pairs=defaultdict(dict)
    changes=defaultdict(list)
    for p in proposal['pairs']:
        pairs[p['store']][p['sku']]=p
    for c in proposal['changes']:
        changes[c['values']['store']].append(c)
    pending=total([])
    pending.update(count=len(proposal['pairs']),changed=len({(c['values']['store'],c['values']['sku'])
                                                          for c in proposal['changes']}),waiting=len(proposal['pairs']))
    selected=detail['division']['stores'] if normal_stores else job.stores if job.form else pairs
    result=dict(model=MODEL_VERSION,key=(job.uid,job.rev),token=uuid4().hex,keys=tuple(keys),stamp=context,
                proposal=proposal,products=products,signatures=catalog.signatures if must_check and catalog else None,
                issues=issues,groups=dict(groups),current=current,details={},stores={},skus={},summary=pending,cache={},
                model_errors={},store_versions=ledger_versions(repo,selected),inputs={},pairs=pairs,changes=changes,phase='rules',
                roster=roster_proof(stores,selected),blocked={issue['store'] for issue in proposal['notices']},coverage={},complete=set(),exact_keys=())
    if mixed:
        from strategy_adjustment import classify as classify_adjustments
        classify_adjustments(result)
    elif job.form:
        bind(job,result,detail)
    else:
        from strategy_job import ADD
        if job.kind==ADD and not job.source:
            ops=dict.fromkeys(keys,'跳过')
            ops.update((r['line'],'无变化') for r in proposal['requests'])
            ops.update((r['line'],job.target(r['line'])[1]) for r in proposal['changes'])
            ops.update(dict.fromkeys(issues,'待核'))
            from collections import Counter
            result['operations']=ops
            result['operation_counts']=dict(Counter(ops.values()))
    return result


def terms(p):
    return ((p['before'],p['upper_before']),(p['after'],p['upper_after']))


def stock_guard(inventory,s,skus,day,catalog,cancel):
    source=identity_for(inventory,s) if s in inventory else None
    if isinstance(source,Reference):
        return signature(MODEL,ref_guard(source,s,'result'),day,sorted(skus),valuation.version(catalog))
    if not source:
        return None
    if hasattr(source,'guard'):
        return signature(MODEL,source.guard(s),day,sorted(skus),valuation.version(catalog))
    if hasattr(inventory,'guard'):
        return inventory.guard(s,skus,day,catalog,cancel)
    from strategy_stock import group_rows
    groups=group_rows(source.get('rows',()),s,skus,cancel)
    # Keep verification local to the chosen store, never sign with an object address.
    h=sha256()
    for key in ('import_audit','effective_settings','product_holding_identity','version','preissue','new_products'):
        h.update(pickle.dumps(source.get(key),protocol=5))
    h.update(pickle.dumps(groups,protocol=5))
    h.update(proof(head_for(source,s,day)).encode())
    h.update(valuation.version(catalog).encode())
    return h.hexdigest()


def verify_stock(report,inventory,catalog,day,cancel):
    from strategy_sources import prepare
    prepare(inventory,cancel)
    for s,guard in report['inputs'].items():
        if stock_guard(inventory,s,report['pairs'][s],day,catalog,cancel)!=guard:
            raise ValueError(f'{s} 库存、销量或测算依据已变化，请重新核对。')


def quick_formula():
    """Memoize only pure arithmetic during one review. No store data in its values."""
    from functools import lru_cache

    @lru_cache(maxsize=8192, typed=True)
    def amounts(before, after, position, step, sale, price, old_mode, upper_mode):
        inputs = dict(wh=True,old_mode=old_mode,upper_mode=upper_mode, position=position, step=step, sale=sale, price=price)
        # Inbound wording also uses available quantity. It is added per line.
        result = analyze((before,after),inputs)
        return {k:v for k,v in result.items() if k not in inputs}

    def apply(bounds, facts):
        if (not facts.get('wh') or facts.get('stock_issue') or facts.get('denied')
                or facts.get('position') is None or facts.get('step') is None
                or facts.get('sale') is None or facts.get('price') is None):
            return analyze(bounds, facts)
        before, after = bounds
        derived = amounts(before, after, facts['position'], facts['step'], facts['sale'], facts['price'],facts.get('old_mode'),facts.get('upper_mode'))
        row = {**facts, **derived}
        inbound_text(after, row)
        return row

    return apply


def quick_review(job,report,catalog,inventory,loaded,cache,cancel,progress=None,*,home=None):
    formula=quick_formula()
    valuation.retain(catalog,home)
    details,inputs,coverage,reuse={},{},{},{}
    changes,pairs=report['changes'],report['pairs']
    for index,(store,entries) in enumerate(pairs.items(),1):
        checkpoint(cancel)
        cached=cache.get(store,{})
        guard=None
        head={}
        try:
            guard=stock_guard(inventory,store,entries,job.day,catalog,cancel)
            check=(guard,job.day,tuple(entries),valuation.version(catalog))
            if cached.get('basis')==check and not cached.get('failed'):
                stock=cached['facts']
                info=cached['info']
                head=cached.get('head',{})
            else:
                source=identity_for(inventory,store) if store in inventory else None
                pinned=isinstance(source,Reference) or hasattr(source,'guard')
                saved=read(home,'inventory',guard) if pinned else None
                if saved and saved.get('store')==store and saved.get('basis')==guard:
                    head=saved['head']
                    info=saved['info']
                    stock=restore_facts(saved['facts'])
                else:
                    result=inventory.get(store)
                    head=head_for(result,store,job.day)
                    valid=valuation.accepted(home,catalog,head.get('editions',{}))
                    stock=evidence(result,store,entries,catalog,job.day,cancel,valid=valid)
                    enough=bool(result and not head.get('issue'))
                    info=dict(source='定时作业' if isinstance(source,Reference) else '当前日常' if result else '无资料',
                              date=head.get('business_day'),full=enough,
                              reason='' if enough else head.get('issue') or ('缺完整整店输入或参数' if stock else '缺本店当日库存'))
                    if home and pinned and head:
                        try:
                            save(home,'inventory',guard,dict(store=store,basis=guard,head=head,info=info,facts=stock))
                        except (OSError,ValueError,TypeError):
                            pass
            if not loaded:
                info=dict(info,full=False,reason=info.get('reason') or '缺本店整店输入')
            inputs[store]=guard
        except Cancelled:
            raise
        except Exception as exc:
            stock,check={},None
            info=dict(source='读取失败',date=None,full=False,reason=str(exc)[:140])
        if hasattr(inventory,'describe'):
            info=inventory.describe(store,info)
        known=sum(v.get('position') is not None for v in stock.values())
        coverage[store]=dict(info,known=known,count=len(entries),missing=len(entries)-known)
        previous=cached.get('rows',{}) if check is not None and cached.get('basis')==check else {}
        modified={r['values']['sku'] for r in changes.get(store,())}
        block={}
        for i,(sku,p) in enumerate(entries.items()):
            if i%512==0:
                checkpoint(cancel)
            before,after=terms(p)
            modes=dict(old_mode=p.get('old_mode'),upper_mode=p.get('upper_mode'),pack_rule=2)
            row=previous.get(sku)
            if row and any(row.get(k)!=v for k,v in modes.items()):row=None
            if not row or row['old']!=before or row['new']!=after or row['changed']!=(sku in modified):
                row=formula((before,after),dict(stock.get(sku,{}),**modes))
                row.update(changed=sku in modified,indirect=False,source=info['source'])
                if info.get('history') and not stock:
                    row.update(historical=True,pending='仅有历史记录，未计入今日')
                if row.get('stock_issue') or row.get('sale_issue') or (row.get('gap') and row.get('required') is None):
                    row['pending']='、'.join(dict.fromkeys(filter(None,(row.get('stock_issue'),row.get('sale_issue'),
                            row['risk'] if row.get('required') is None else '',row.get('pending')))))
            block[sku]=row
            details[store,sku]=row
        reuse[store]=dict(basis=check,facts=stock,info=info,head=head,rows=block,failed=check is None)
        if previous and cached.get('comparison'):
            reuse[store]['comparison']=cached['comparison']
        if progress:
            progress(index,len(pairs))
    checkpoint(cancel)
    return summarize(dict(report,phase='quick',coverage=coverage,inputs=inputs,cache=reuse), details)


def run_review(job,keys,repo,stores,catalog,inventory,loaded,profile,context,cache,cancel,progress=None,
               *, publish=None, exact=False, status=None, ready=None, normal_stores=False):
    from strategy_measure import assess
    from strategy_sources import prepare
    if job.specs or ready:
        prepare(inventory,cancel)
    if ready:
        if (ready.get('view_only') or ready['key']!=(job.uid,job.rev) or ready['keys']!=keys or
                ledger_versions(repo,ready['pairs'])!=ready['store_versions'] or
                roster_proof(stores,ready['pairs'])!=ready['roster']):
            ready=None
        else:
            try:
                verify_stock(ready,inventory,catalog,job.day,cancel)
            except ValueError:
                ready=None
    report=ready or check_rules(job,keys,repo,stores,catalog,inventory,context,cancel,normal_stores=normal_stores)
    if publish is not None:
        publish(report)
    prepare(inventory,cancel)
    quick=report if ready else quick_review(job,report,catalog,inventory,loaded,cache,cancel,progress,home=folder(repo))
    return assess(job,quick,repo,catalog,inventory,loaded,profile,cancel,progress,status,exact)
