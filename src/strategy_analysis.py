"""Read-only decision support. All totals project a single set of store/SKU results."""
from collections import defaultdict, Counter
from copy import deepcopy
from decimal import Decimal, ROUND_HALF_UP
from uuid import uuid4
from hashlib import sha256
import pickle
from time import monotonic, sleep

from product_stock_limits import stock_position
from product_strategy_batch import warehouse_evidence
from product_strategy_impact import source_day
from product_strategy_identity import row_units, unit_names
from result_semantics import numeric, order_quantity
from runtime_support import checkpoint, Cancelled
from strategy_job import examine, classify
from version_info import MODEL_VERSION
import product_strategies as rules


def fixed(value):
    return Decimal(str(value)) if numeric(value) else None


def money(q,p):
    if p is None or q is None:
        return None
    return (q*p).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)


def stamp(host,catalog,day):
    jobs=getattr(host,'results',{}) or {}
    return (MODEL_VERSION,day,host.job_day,id(host.loaded),id(host.profile),id(catalog),bool(host.input_dirty),
            tuple(sorted((s,id(r),id(r.get('rows')),(r.get('task') or {}).get('finished')) for s,r in jobs.items() if isinstance(r,dict))))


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
        for source in loaded.get('normalized',()):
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


def evidence(result,store,skus,catalog,day,cancel):
    if not result or source_day(result,store)!=day:
        return {}
    grouped=defaultdict(list)
    for r in result.get('rows',()):
        if r.get('B')==store and r.get('E') in skus:
            grouped[r['E']].append(r)
    routes=warehouse_evidence(store,result,skus,catalog,cancel) if catalog else {}
    facts={}
    for sku,rows in grouped.items():
        item=catalog.products.get(sku) if catalog else None
        identities=result.get('product_holding_identity',{})
        if identities.get(sku) or not item or item.identity_issue or any(
                r.get('_source')!='资料匹配' or len(row_units(r)|unit_names([item.unit]))>1 for r in rows):
            continue
        def unique(key):
            values={fixed(r.get(key)) for r in rows}
            return next(iter(values)) if len(values)==1 else None
        a,t=unique('K'),unique('L')
        f=dict(available=a,transit=t,month=unique('J'),date=day,unit=item.unit,
               position=stock_position(rows[0]) if None not in (a,t) else None)
        wh=routes.get(sku)
        if wh and wh not in getattr(catalog,'errors',{}):
            site=item.sites[wh]
            f.update(wh=wh,price=site.purchase.amount,why_price=site.purchase.source,
                     sale=site.sale_price.amount,step=unique('BD'),box=site.box,
                     revision=catalog.meta[wh].get('revision',''))
        facts[sku]=f
    return facts


def analyze(terms,facts,models=None):
    before,after=terms
    low,high=after
    f=dict(facts)
    position=f.get('position')
    problems=[]
    if position is None:
        problems.append('库存或有效在途待核')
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
    return f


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
             waiting=sum(bool(r.get('pending')) for r in items))
    for k in ('gap','gap_cost','increase','decrease','cost','saving','net','target','ceiling'):
        known=[r[k] for r in items if r.get(k) is not None]
        out[k]=sum(known) if known else None
        out[k+'_known']=len(known)
    return out


def rollup(details,axis):
    buckets=defaultdict(list)
    for pair,f in details.items():
        buckets[pair[axis]].append(f)
    return {k:total(v) for k,v in buckets.items()}


def run_review(job,keys,repo,stores,catalog,inventory,loaded,profile,context,cache,cancel,progress=None):
    proposal,products,current=examine(job,keys,repo,catalog,stores,cancel)
    groups=defaultdict(set)
    problems={}
    for issue in proposal['notices']:
        groups[classify(issue)].add(issue['line'])
        problems[issue['line']]=issue['reason']
    changes=defaultdict(list)
    for c in proposal['changes']:
        changes[c['values']['store']].append(c)
    pairs=defaultdict(dict)
    for p in proposal['pairs']:
        pairs[p['store']][p['sku']]=p
    details={}
    model_errors={}
    reuse={}
    store_versions={}
    signatures=input_signatures(pairs,inventory,loaded,profile,cancel)
    models_possible=loaded and not proposal['notices']
    for i_store,(store,entries) in enumerate(pairs.items(),1):
        checkpoint(cancel)
        if progress is not None and (i_store==1 or i_store%3==0 or i_store==len(pairs)):
            progress(i_store,len(pairs))
        result=inventory.get(store)
        cached=cache.get(store)
        original=repo.list([store]) if models_possible and result and changes[store] else None
        signature=rules.pair_version(original or ()) if original is not None else None
        if signature is not None:
            store_versions[store]=signature
        source_key=(context,signatures.get(store))
        if cached and cached[0]==source_key and cached[1]==changes[store] and cached[2]==entries and cached[4]==signature:
            details.update(cached[3])
            reuse[store]=cached
            continue
        comparison={}
        if original is not None:
            base=rules.grouped(original)
            if all(rules.pair_version(base.get(sku_key,()))==rules.pair_version(current.get(sku_key,()))
                   for sku_key in ((store,k) for k in entries)):
                try:
                    comparison=simulate(loaded,profile,result,store,original,changes[store],job.day,cancel)
                except Cancelled:
                    raise
                except Exception as exc:
                    model_errors[store]=str(exc)[:140]
            else:
                raise ValueError('核对过程中原策略发生变化，请重新测算。')
        affected={k for k,v in comparison.items() if v[0]!=v[1]}-entries.keys()
        stock=evidence(result,store,set(entries)|affected,catalog,job.day,cancel)
        modified={r['values']['sku'] for r in changes[store]}
        block={}
        for i,sku in enumerate(entries.keys()|affected):
            if i%256==0:
                checkpoint(cancel)
            if sku in entries:
                r=entries[sku]
                terms=((r['before'],r['upper_before']),(r['after'],r['upper_after']))
            else:
                a=rules.active_range(base.get((store,sku),()),job.day)
                terms=a,a
            row=analyze(terms,stock.get(sku,{}),comparison.get(sku))
            row.update(changed=sku in modified,indirect=sku in affected)
            block[store,sku]=row
        details.update(block)
        if store not in model_errors:
            reuse[store]=(source_key,changes[store],entries,block,signature)
    checkpoint(cancel)
    must_check=any(r.get('enabled') is not False or not r.get('id') or
                   any(k in r for k in ('minimum','maximum','name','reason','start','end'))
                   for r in proposal['requests'])
    return dict(model=MODEL_VERSION,key=(job.uid,job.rev),token=uuid4().hex,keys=tuple(keys),stamp=context,proposal=proposal,
                products=products,signatures=catalog.signatures if must_check and catalog else None,
                issues=problems,groups=dict(groups),current=current,details=details,
                stores=rollup(details,0),skus=rollup(details,1),summary=total(details.values()),
                cache=reuse,model_errors=model_errors,store_versions=store_versions,inputs=signatures)
