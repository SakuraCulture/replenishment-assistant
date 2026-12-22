"""Compact, verified reading copy for reopening a large finished draft.

The copy is only for viewing. Confirmation must always reconstruct the actual
proposal from the store and the saved draft, even when every comparison matches.
"""
from collections.abc import Mapping
from decimal import Decimal
from hashlib import sha256

from runtime_support import checkpoint
from strategy_trial_store import MODEL, folder, read, save, record, signature, verified_bytes
from strategy_trial_inputs import input_stamp


def columns(mapping):
    layouts, layouts_by_key, data = [], {}, []
    for k, item in mapping.items():
        names=tuple(item)
        fmt=tuple(i for i,v in enumerate(item.values()) if isinstance(v,Decimal))
        code=layouts_by_key.get((names,fmt))
        if code is None:
            code=len(layouts)
            layouts.append((names,fmt))
            layouts_by_key[names,fmt]=code
        data.append((k,code,tuple(item.values())))
    return layouts,data


class Reading(Mapping):
    """Restore monetary precision lazily when the user opens a detail or filter."""
    def __init__(self, saved):
        self.layout, rows = saved
        self.data={tuple(k) if isinstance(k,list) else k:(i,vs) for k,i,vs in rows}

    def __len__(self):
        return len(self.data)

    def __iter__(self):
        return iter(self.data)

    def __getitem__(self,key):
        i,values=self.data[key]
        fields,decimal=self.layout[i]
        result=dict(zip(fields,values,strict=True))
        for p in decimal:
            result[fields[p]]=Decimal(values[p])
        for k in ('old','new'):
            if k in result:
                result[k]=tuple(result[k])
        return result


def visible_id(job,keys):
    # Exclude display state, operator and transient object addresses.
    return signature(MODEL,job.day,job.kind,job.uid,job.rev,job.intent,job.name,job.reason,job.period,job.start,job.end,
                     keys,job.rows,job.edits,[(p,v) for p,v in job.basis.items() if v],
                     sorted(job.active),job.unresolved,job.excluded)


def artifacts(home,audit,guards,cancel):
    """The compact copy never hides a damaged or evicted individual store."""
    h=sha256()
    for s in sorted(audit):
        checkpoint(cancel)
        a=audit[s]
        for kind,key in (('inventory',guards[s]),('scenario',a['scope']),('auto',a['original']),('auto',a['proposed'])):
            h.update(verified_bytes(home,kind,key))
    return h.hexdigest()


def publish(job,report,home,cancel):
    if (len(report['keys'])<2000 or job.source or job.specs or job.routes or
        not report['complete'] or set(report['pairs'])!=report['complete'] or report['issues'] or
        any(not x for x in report['inputs'].values())):
        return
    try:
        inspect=artifacts(home,report['audit'],report['inputs'],cancel)
        view=dict(identity=visible_id(job,report['keys']),inspected=inspect,inputs=report['inputs'],
                  roster=report['roster'],audit=report['audit'],versions=signature(report['store_versions']),
                  coverage=report['coverage'],keys=report['keys'],paired={s:list(ps) for s,ps in report['pairs'].items()},
                  operation_counts=report.get('operation_counts',{}),operations=list(report.get('operations',{}).items()),modified=[c['line'] for c in report['proposal']['changes']])
        for key in ('details','skus','stores'):
            checkpoint(cancel)
            view[key]=columns(report[key])
        view['total']=columns({'all':report['summary']})
        save(home,'view',signature(job.uid),view)
    except (OSError,ValueError,TypeError,KeyError):
        # The authoritative store results remain independent of this acceleration.
        return


def restore(job,keys,repo,stores,catalog,inventory,loaded,profile,context,cache,cancel):
    from strategy_job import ADJUST
    if len(keys)<2000 or job.source or job.specs or job.routes or not job.disk:
        return
    from strategy_analysis import stock_guard,ledger_versions,roster_proof
    from strategy_measure import store_inputs,price_identity
    home=folder(repo)
    try:
        prior=record(home,job.uid)
        if prior.get('state')!='finished' or prior.get('rev')!=job.rev:
            return
        view=read(home,'view',signature(job.uid))
        if not view or view['identity']!=visible_id(job,keys):
            return
        operations=dict(view.get('operations',[]))
        if job.kind==ADJUST and set(operations)!=set(keys):return
        groups={tag:{n for n,v in operations.items() if v==tag} for tag in set(operations.values())}
        pairs=view['paired']
        versions=ledger_versions(repo,pairs)
        if (view['roster']!=roster_proof(stores,pairs) or view['versions']!=signature(versions)
                or set(pairs)!=set(view['audit'])):
            return
        parts,profiles=store_inputs(loaded,profile,pairs,cancel)
        prices=price_identity(catalog)
        for s,wanted in pairs.items():
            checkpoint(cancel)
            guard=stock_guard(inventory,s,wanted,job.day,catalog,cancel)
            if guard!=view['inputs'][s]:
                return
            a=view['audit'][s]
            raw,_,day=input_stamp(parts[s],s,cancel)
            if (raw!=a['input_sha'] or profiles[s][1]!=a['profile_sha'] or a['price_sha']!=prices or
                    day and day!=job.day):
                return
            a.update(calls=[],mode='reused',seconds=0,worker=None,peak=None)
        if artifacts(home,view['audit'],view['inputs'],cancel)!=view['inspected']:
            return
        rows={k:Reading(view[k]) for k in ('details','skus','stores')}
        summary=Reading(view['total'])['all']
        if len(rows['details'])!=summary['count']:
            return
        return dict(view_only=True,key=(job.uid,job.rev),stamp=context,keys=keys,groups=groups,issues={},blocked=set(),
                    pairs=pairs,inputs=view['inputs'],coverage=view['coverage'],cache={},model_errors={},
                    modified=set(view['modified']),audit=view['audit'],complete=set(pairs),prior=prior,
                    operation_counts=view.get('operation_counts',{}),operations=operations,store_versions=versions,roster=view['roster'],summary=summary,phase='exact',exact_keys=keys,**rows)
    except (OSError,ValueError,ArithmeticError,KeyError,IndexError,TypeError):
        return
