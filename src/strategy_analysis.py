"""Read-only decision support. All totals project a single set of store/SKU results."""
from collections import defaultdict, Counter
from copy import deepcopy
from decimal import Decimal
from uuid import uuid4
from hashlib import sha256
import pickle
from time import monotonic, sleep

from product_strategy_impact import source_day
from strategy_stock import fixed, money, evidence, live_key, estimate, digest
from scheduled_snapshots import Reference, identity_for
from result_semantics import numeric, order_quantity
from runtime_support import checkpoint, Cancelled
from strategy_job import examine, classify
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
            f['net']=f['cost']-f['saving']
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
        return dict(schema=1,day=day,items=dict(items))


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
    return out


def rollup(details,axis):
    buckets=defaultdict(list)
    for pair,f in details.items():
        buckets[pair[axis]].append(f)
    return {k:total(v) for k,v in buckets.items()}


def summarize(report, details):
    report.update(details=details, stores=rollup(details,0), skus=rollup(details,1),
                  summary=total(details.values()))
    return report


def check_scope(job, proposal, inventory, catalog, cancel):
    """A price-qualified SKU cannot silently become an unconditional SKU."""
    from product_catalog import price_sites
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
            if not wh or job.routes.get((s,k))!=wh or not price_sites(catalog.products[k],job.specs[k],actual=wh):
                proposal['notices'].append(dict(line=n,store=s,sku=k,
                      reason='实际供货仓或售价选品依据变化，请重新选品核对范围'))


def roster_proof(stores,selected):
    fields=('code','name','outside','primary','secondary','status','archived','template','current_template')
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


def check_rules(job, keys, repo, stores, catalog, inventory, context, cancel):
    proposal,products,current=examine(job,keys,repo,catalog,stores,cancel)
    if job.specs:
        check_scope(job,proposal,inventory,catalog,cancel)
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
    return dict(model=MODEL_VERSION,key=(job.uid,job.rev),token=uuid4().hex,keys=tuple(keys),stamp=context,
                proposal=proposal,products=products,signatures=catalog.signatures if must_check and catalog else None,
                issues=issues,groups=dict(groups),current=current,details={},stores={},skus={},summary=pending,cache={},
                model_errors={},store_versions=ledger_versions(repo,pairs),inputs={},pairs=pairs,changes=changes,phase='rules',
                roster=roster_proof(stores,pairs),blocked={issue['store'] for issue in proposal['notices']},coverage={},complete=set(),exact_keys=())


def terms(p):
    return ((p['before'],p['upper_before']),(p['after'],p['upper_after']))


def stock_guard(inventory,s,skus,day,catalog,cancel):
    source=identity_for(inventory,s) if s in inventory else None
    if isinstance(source,Reference):
        from contextlib import closing
        from work_repository import read_connection
        with closing(read_connection(source.path)) as db:
            row=db.execute('SELECT digest FROM scheduled_values WHERE run_id=? AND name=?',
                           (source.run,source.name)).fetchone()
        if not row or row[0]!=source.digest:
            raise ValueError(f'{s} 定时结果依据已变化，请从原记录重新核对')
        return digest((source.run,source.name,source.digest,day,tuple(skus),catalog.signatures if catalog else None))
    if not source:
        return None
    if hasattr(inventory,'guard'):
        return inventory.guard(s,skus,day,catalog,cancel)
    from strategy_stock import group_rows
    groups=group_rows(source.get('rows',()),s,skus,cancel)
    # Keep verification local to the chosen store, never sign with an object address.
    h=sha256()
    for key in ('import_audit','effective_settings','product_holding_identity','version','preissue','new_products'):
        h.update(pickle.dumps(source.get(key),protocol=5))
    h.update(pickle.dumps(groups,protocol=5))
    return h.hexdigest()


def verify_stock(report,inventory,catalog,day,cancel):
    for s,guard in report['inputs'].items():
        if stock_guard(inventory,s,report['pairs'][s],day,catalog,cancel)!=guard:
            raise ValueError(f'{s} 库存、销量或测算依据已变化，请重新核对。')


def quick_review(job,report,catalog,inventory,loaded,cache,cancel,progress=None):
    details,inputs,coverage,reuse={},{},{},{}
    changes,pairs=report['changes'],report['pairs']
    for index,(store,entries) in enumerate(pairs.items(),1):
        checkpoint(cancel)
        cached=cache.get(store,{})
        guard=None
        try:
            guard=stock_guard(inventory,store,entries,job.day,catalog,cancel)
            check=(guard,job.day,tuple(entries),catalog.signatures if catalog else None)
            if cached.get('basis')==check and not cached.get('failed'):
                stock=cached['facts']
                info=cached['info']
            else:
                result=inventory.get(store)
                stock=evidence(result,store,entries,catalog,job.day,cancel)
                enough=bool(loaded and result and result.get('effective_settings',{}).get('warehouses') and
                            result.get('version',{}).get('model_version')==MODEL_VERSION)
                info=dict(source='当前日常' if result else '无资料',date=source_day(result,store) if result else None,
                          full=enough,reason='' if enough else '缺完整整店输入或参数' if stock else '缺本店当日库存')
            inputs[store]=guard
        except Cancelled:
            raise
        except Exception as exc:
            stock,check={},None
            info=dict(source='读取失败',date=None,full=False,reason=str(exc)[:140])
        known=sum(v.get('position') is not None for v in stock.values())
        coverage[store]=dict(info,known=known,count=len(entries),missing=len(entries)-known)
        previous=cached.get('rows',{}) if check is not None and cached.get('basis')==check else {}
        modified={r['values']['sku'] for r in changes.get(store,())}
        block={}
        for i,(sku,p) in enumerate(entries.items()):
            if i%512==0:
                checkpoint(cancel)
            before,after=terms(p)
            row=previous.get(sku)
            if not row or row['old']!=before or row['new']!=after or row['changed']!=(sku in modified):
                row=analyze((before,after),stock.get(sku,{}))
                row.update(changed=sku in modified,indirect=False,source=info['source'])
                if row.get('stock_issue') or row.get('sale_issue') or (row.get('gap') and row.get('required') is None):
                    row['pending']='、'.join(dict.fromkeys(filter(None,(row.get('stock_issue'),row.get('sale_issue'),
                            row['risk'] if row.get('required') is None else '',row.get('pending')))))
            block[sku]=row
            details[store,sku]=row
        reuse[store]=dict(basis=check,facts=stock,info=info,rows=block,failed=check is None)
        if progress:
            progress(index,len(pairs))
    checkpoint(cancel)
    return summarize(dict(report,phase='quick',coverage=coverage,inputs=inputs,cache=reuse), details)


def run_review(job,keys,repo,stores,catalog,inventory,loaded,profile,context,cache,cancel,progress=None,
               *, publish=None, exact=False):
    report=check_rules(job,keys,repo,stores,catalog,inventory,context,cancel)
    if publish is not None:
        publish(report)
    quick=quick_review(job,report,catalog,inventory,loaded,cache,cancel,progress)
    if not exact:
        return quick
    return exact_review(job,quick,repo,catalog,inventory,loaded,profile,cancel,progress)


def exact_review(job,report,repo,catalog,inventory,loaded,profile,cancel,progress=None):
    """Explicit only. A failed store never authorizes a partial model for the same store."""
    details=dict(report['details'])
    complete,errors,versions=set(),{},dict(report['store_versions'])
    pairs=report['pairs']
    for index,(s,entries) in enumerate(pairs.items(),1):
        checkpoint(cancel)
        if progress:
            progress(index,len(pairs))
        if s in report['blocked']:
            errors[s]='本店有配置问题，请先修正'
            continue
        try:
            result=inventory.get(s)
            if not loaded or not result:
                errors[s]='缺完整整店输入或参数'
                continue
            original=repo.list([s])
            base=rules.grouped(original)
            if not all(rules.pair_version(base.get((s,k),()))==rules.pair_version(report['current'].get((s,k),()))
                       for k in entries):
                raise ValueError('原策略发生变化，请重新核对')
            comparison=simulate(loaded,profile,result,s,original,report['changes'].get(s,()),job.day,cancel)
            if not comparison:
                errors[s]='原始依据不完整或与当前作业不一致'
                continue
            versions[s]=rules.pair_version(original)
            affected={k for k,v in comparison.items() if v[0]!=v[1]}-entries.keys()
            stock=evidence(result,s,entries.keys()|affected,catalog,job.day,cancel)
            block={}
            for k in entries.keys()|affected:
                a=rules.active_range(base.get((s,k),()),job.day)
                row=analyze(terms(entries[k]) if k in entries else (a,a),stock.get(k,{}),comparison.get(k))
                row.update(changed=details.get((s,k),{}).get('changed',False),indirect=k in affected,
                           source=report['coverage'][s]['source'])
                block[s,k]=row
            if len(comparison)!=len(result['rows']) or any(r['pending'] for r in block.values()):
                errors[s]='精算不完整，显示已核部分'
            else:
                complete.add(s)
                for row in block.values():
                    row['settled']=True
            details.update(block)
        except Cancelled:
            raise
        except Exception as exc:
            errors[s]=str(exc)[:140]
    model_inputs=input_signatures(versions,inventory,loaded,profile,cancel)
    return summarize(dict(report,phase='exact',model_errors=errors,store_versions=versions,model_inputs=model_inputs,
                          complete=complete,exact_keys=report['keys']),details)
