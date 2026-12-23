"""Bind stock and original/proposed model versions per store. Never invoke a model on edit."""
from collections import defaultdict
from decimal import Decimal as D
from time import monotonic

import product_strategies as rules
from runtime_support import checkpoint, Cancelled
from scheduled_snapshots import Reference, identity_for
from strategy_analysis import analyze, freeze, summarize, terms
from strategy_trial_inputs import capture, head_for, input_stamp, model_settings, proof
from strategy_trial_store import MODEL, folder, signature, verified_comparison, record
from strategy_stock import fixed, money
from work_admission import shared


from strategy_valuation import accepted, version as price_identity


def price_book(catalog):
    prices = defaultdict(dict)
    if catalog:
        for k, product in catalog.products.items():
            if product.identity_issue:
                continue
            for wh, v in product.sites.items():
                if not v.quarantined and wh not in getattr(catalog,'errors',()):
                    prices[wh][k] = (v.purchase.amount, product.unit)
    return dict(prices)


def basis(job, report, store, part, profile_sig, price_sig, cancel):
    head = report['cache'][store].get('head') or {}
    if not head or head.get('issue'):
        raise ValueError(head.get('issue') or '缺本店同日计算资料')
    raw, n, day = input_stamp(part,store,cancel)
    if n < head['count'] or day and day != job.day:
        raise ValueError('本店源行数量或核对日期不完整')
    versions = report['store_versions'][store]
    fields = dict(day=job.day, store=store, shape=head['shape'], input=raw, settings=head['settings'],
                  profile=profile_sig, original=versions, model=MODEL)
    base = signature(fields)
    changes = report['changes'].get(store,())
    target = sorted([(r['values']['sku'], r['before']['id'] if r['before'] else '',
                      r['values'].get('unit'), r['values'].get('minimum'),r['values'].get('maximum'),
                      rules.status(r['values'], job.day)=='生效中') for r in changes],key=repr)
    future = signature(base,target)
    wanted = sorted(report['pairs'][store])
    key = signature(future,wanted,price_sig)
    return dict(store=store,head=head,base=base,future=future,key=key,wanted=wanted,part=part,
                length=n, raw=raw, profile_sig=profile_sig,price_sig=price_sig)


def attach_inputs(request, report, inventory, repo, prices, profile, day, home):
    store = request['store']
    existing = repo.list([store])
    if rules.pair_version(existing)!=report['store_versions'][store]:
        raise ValueError('同店策略版本变化，请重新核对')
    original = {p['id']:p for p in existing}
    planned = original.copy()
    for r in report['changes'].get(store,()):
        old = r['before']
        key = old['id'] if old else 'trial-'+str(r['line'])
        planned[key] = dict(r['values'],id=key,revision=old['revision']+1 if old else 1)
    result = identity_for(inventory,store)
    settings = result if isinstance(result,Reference) or hasattr(result,'settings') else model_settings(result)
    return dict(request,home=home,profile=profile,prices=(prices,request['versions']),settings=settings,
                original=freeze(store,original.values(),day),proposed=freeze(store,planned.values(),day))


def extra_fact(v, catalog):
    wh, q, unit, k, l, month, step, revision, actual, source, denied, amount = v
    f = dict(available=fixed(k),transit=fixed(l),month=fixed(month),step=fixed(step),unit=unit,
             position=fixed(k)+fixed(l) if fixed(k) is not None and fixed(l) is not None else None)
    if denied:
        f['denied']=denied
    return f


def add_comparison(store, source, report, details, catalog):
    chosen = report['pairs'][store]
    reason = ''
    block = {}
    if source['missing']:
        reason = '整店源行缺少选中商品 · '+str(len(source['missing']))+' 款'
    elif source['unknown']:
        reason = '有采购建议的商品缺可核对的采购价或归属 · '+str(source['unknown'])+' 款'
    for sku,(a,b,wh) in source['delta'].items():
        key = store,sku
        if sku in chosen:
            current = details[key]
            f = report['cache'][store]['facts'].get(sku,{})
            bounds = terms(chosen[sku])
        else:
            current = {}
            v = source['extra'][sku]
            f = extra_fact(v,catalog)
            item = catalog.products.get(sku) if catalog else None
            if (item and not item.identity_issue and wh==v[8] and wh in item.sites and wh not in getattr(catalog,'errors',{})
                    and item.unit==v[2] and not item.sites[wh].quarantined
                    and v[7] and v[7] in source['versions'].get(wh,())):
                site = item.sites[wh]
                f.update(wh=wh,price=fixed(site.purchase.amount),sale=fixed(site.sale_price.amount),
                         box=site.box,why_price=site.purchase.source)
            bounds = ((None,None),(None,None))
        if f.get('wh')!=wh:
            reason = reason or '实际供货仓或商品版本待核'
            continue
        if sku in chosen:
            f=dict(f,upper_mode=chosen[sku].get('upper_mode'),old_mode=chosen[sku].get('old_mode'))
        row = analyze(bounds,f,(fixed(a),fixed(b)))
        row.update(changed=current.get('changed',False), indirect=sku not in chosen,
                   source=report['coverage'][store]['source'])
        if row['pending']:
            reason = reason or '精算不完整，显示已核部分'
        block[key] = row
    if not reason:
        a=sum(D(pair[0]) for pair in source['prices'].values())
        b=sum(D(pair[1]) for pair in source['prices'].values())
        if b-a!=sum(v.get('net') or 0 for v in block.values()):
            raise ValueError('整店增减合计与逐仓采购价估值不一致，请核对')
        for row in block.values():
            row['settled']=True
    details.update(block)
    return reason,block


def audit_line(req, action, doc):
    r=doc['result']
    return dict(original=req['base'],proposed=req['future'],scope=req['key'],input_sha=req['raw'],
                price_sha=req['price_sig'],model_sha=req['head']['settings'],profile_sha=req['profile_sig'],
                rows=req['head']['count'],mode=action,manual_input=req['head']['manual'],
                calls=doc['calls'],ledger=r['ledger'],prices=r['prices'],unknown=r['unknown'],seconds=doc['seconds'],
                worker=doc.get('pid'),peak=doc.get('peak'),spans=doc.get('spans',{}))


def verify_model(job, report, inventory, loaded, profile, cancel):
    wanted = report.get('audit',{})
    if not wanted:
        return
    parts, profiles = store_inputs(loaded,profile,wanted,cancel)
    for s, row in wanted.items():
        checkpoint(cancel)
        raw,_,_ = input_stamp(parts.get(s),s,cancel)
        obj = identity_for(inventory,s)
        if (row['input_sha']!=raw or row['profile_sha']!=profiles[s][1] or
            not isinstance(obj,Reference) and not hasattr(obj,'settings') and head_for(obj,s,job.day)!=report['cache'][s]['head']):
            raise ValueError(s+' 的整店输入、预算或参数已变化，请重新核对。')


def store_inputs(loaded, profile, wanted, cancel):
    if hasattr(loaded,'strategy_inputs'):
        return loaded.strategy_inputs(wanted,cancel)
    sig=proof(profile)
    return capture(loaded, wanted, cancel),{s:(profile,sig) for s in wanted}


def assess(job,report,repo,catalog,inventory,loaded,profile,cancel,progress,status,explicit):
    """Restore completed, proven stores on every edit. Only dispatch new calculations on request."""
    from strategy_trial_queue import dispatch, TrialProgress
    stores=report['pairs']
    home=folder(repo)
    historic=record(home,job.uid)
    if not explicit and not historic and not any(report['coverage'][s]['full'] for s in stores):
        return report
    tracker=TrialProgress(job,home,status,stores,report['keys']) if explicit else None
    valid={s for s in stores if report['coverage'][s]['full'] and not report['coverage'][s].get('missing')
           and s not in report['blocked']}
    parts,profiles=store_inputs(loaded,profile,valid,cancel)
    price_sig=price_identity(catalog)
    details={(s,k):v for s,b in report['cache'].items() for k,v in b['rows'].items()}
    cache={s:dict(v) for s,v in report['cache'].items()}
    requests, errors, audit, complete, coverage = {},{},{},set(),{s:dict(v) for s,v in report['coverage'].items()}
    started=monotonic()

    def fail(s,msg,kind='failed'):
        errors[s]=str(msg)[:240] or '本店精算未完成'
        if tracker:
            tracker.set(s,kind,errors[s])

    def done(req, doc, mode):
        s=req['store']
        outcome=doc['result']
        if ((outcome['store'],outcome['base'],outcome['future'],outcome['scope'])!=
                (s,req['base'],req['future'],req['key'])):
            raise ValueError('测算回执与门店或方案不一致')
        # Never alter the GUI's last accepted result. Reuse compared, immutable
        # store rows only when the input and both compact model files still agree.
        previous=cache[s].get('comparison')
        marker=signature(outcome,coverage[s].get('source'))
        if previous and previous[0]==marker and mode=='reused':
            reason,block=previous[1:]
            details.update(block)
        else:
            reason,block=add_comparison(s,outcome,report,details,catalog)
            cache[s]['comparison']=(marker,reason,block)
        audit[s]=audit_line(req,mode,doc)
        if reason:
            fail(s,reason,'incomplete')
        else:
            complete.add(s)
            if tracker:
                tracker.set(s,'reused' if mode=='reused' else 'computed',mode)

    for s in stores:
        checkpoint(cancel)
        if s not in valid:
            if explicit:
                fail(s,'本店有配置问题，请先修正' if s in report['blocked'] else
                     coverage[s]['reason'] or '完整依据待核','missing')
            continue
        try:
            if s not in parts or s not in profiles:
                raise ValueError(getattr(inventory,'problems',{}).get(s) or '缺可核对的整店源行及原参数')
            req=basis(job,report,s,parts.get(s),profiles[s][1],price_sig,cancel)
            req['versions']=accepted(home,catalog,req['head'].get('editions',{}))
            if tracker:
                tracker.pin(req,report['inputs'].get(s))
            cached=verified_comparison(home,req['key'])
            if cached is not None:
                done(req,dict(result=cached,calls=[],seconds=0),'reused')
            elif explicit:
                requests[s]=req
            elif s in historic.get('keys',{}):
                former=historic['keys'][s]
                if former[0]!=req['base']:
                    fields=req['head'].get('settings_fields',{})
                    diff=[k for k in set(fields)|set(former[2]) if fields.get(k)!=former[2].get(k)]
                    labels=dict(budget='预算',daily_policies='政策',holiday_scenes='活动',monthly_first_fill='新品',
                                warehouses='供货仓',parameter_config='计算参数',admission='准入',supply_route='供货顺序')
                    why='、'.join(labels.get(k,'参数') for k in sorted(diff)[:3]) or '库存、原始输入或同店有效策略'
                    coverage[s]['reason']=why+'变化，需重新核对整店'
                else:
                    coverage[s]['reason']='方案已调整或测算凭据不可用，仅该店待算'
        except Cancelled:
            raise
        except Exception as exc:
            coverage[s].update(full=False,reason=str(exc)[:180])
            if explicit:
                fail(s,exc,'missing')
    if not explicit and not audit:
        return dict(report,coverage=coverage,prior=historic)
    if explicit:
        prices=price_book(catalog) if requests else None
        def prepare(req):
            return attach_inputs(req,report,inventory,repo,prices,profiles[req['store']][0],job.day,home)
        dispatch(requests,tracker,cancel,prepare,done,fail)
    checkpoint(cancel)
    final = summarize(dict(report,cache=cache,phase='exact' if explicit or len(audit)==len(stores) else 'quick',
                  complete=complete,coverage=coverage,audit=audit,model_errors=errors,
                  exact_keys=report['keys'] if explicit or len(audit)==len(stores) else (),
                  prior=tracker.snapshot() if tracker else historic,seconds=monotonic()-started),details)
    # Include unchanged items in each complete store's original and proposed amounts.
    for s in complete:
        values=audit[s]['prices'].values()
        final['stores'][s].update(purchase_before=sum((D(v[0]) for v in values),D(0)),
                                  purchase_after=sum((D(v[1]) for v in values),D(0)))
    if complete:
        for k in ('purchase_before','purchase_after'):
            final['summary'][k]=sum(final['stores'][s][k] for s in complete)
    if tracker:
        from strategy_trial_summary import publish
        publish(job,final,home,cancel)
        tracker.finish()
    return final
