"""A change in valuation does not invalidate a store's proven model quantities."""
from collections import defaultdict
from hashlib import sha256
from threading import RLock
from weakref import WeakKeyDictionary

from product_catalog_price import BASIS_FIELDS, ITEM_FIELDS, UNIT_FIELDS, FACTOR_FIELDS
from strategy_trial_store import signature, packed, save, read

# These are not the model's selling price (V) or the effective outbound step (BD).
VALUATION = frozenset((*BASIS_FIELDS,*ITEM_FIELDS,*UNIT_FIELDS,*FACTOR_FIELDS,'标准装箱数量'))
PUBLICATIONS = WeakKeyDictionary()
SNAPSHOTS = WeakKeyDictionary()
LOCK = RLock()


def version(catalog):
    """Identify an immutable, resolved catalog by content. Never trust a pathname as proof."""
    metadata={w:v.get('revision') for w,v in getattr(catalog,'meta',{}).items()}
    if not metadata:
        return signature(getattr(catalog,'signatures',{}))
    marker=signature(metadata,getattr(catalog,'errors',{}))
    with LOCK:
        try:
            known=SNAPSHOTS.get(catalog)
            if known and known[0]==marker:
                return known[1]
        except TypeError:
            pass
    # A new Catalog is published after a refresh. Include legacy price details
    # that may not have participated in the original warehouse revision.
    values=[(sku,p.unit,p.identity_issue,[(wh,s.quarantined,s.unit,s.model,s.box,s.outbound,
              s.purchase.amount,s.purchase.source,s.sale_price.amount) for wh,s in sorted(p.sites.items())])
            for sku,p in sorted(catalog.products.items())]
    key=signature(marker,values)
    with LOCK:
        try:
            SNAPSHOTS[catalog]=marker,key
        except TypeError:
            pass
    return key


def edition(home,warehouse,revision):
    return read(home,'edition',signature(warehouse,revision)) if revision else None


def retain(catalog,home):
    """Keep just a hash of the non-valuation fields. Same SKU does not prove the same route."""
    if not home or not getattr(catalog,'meta',None):
        return
    marker=version(catalog)
    with LOCK:
        try:
            if PUBLICATIONS.get(catalog)==(marker,home):
                return
        except TypeError:
            pass
    checks=defaultdict(sha256)
    for k,item in sorted(catalog.products.items()):
        for w,site in item.sites.items():
            stable={name:v for name,v in sorted(site.raw.items()) if name not in VALUATION}
            checks[w].update(packed([k,site.quarantined,item.identity_issue,site.model,site.unit,stable]))
    try:
        for w,record in catalog.meta.items():
            rev=record.get('revision')
            if w in catalog.errors or not rev or w not in checks:
                continue
            existing=edition(home,w,rev)
            digest=checks[w].hexdigest()
            if existing!=digest:
                # A revision with conflicting fields cannot certify a later transition.
                save(home,'edition',signature(w,rev),digest if existing is None else 'conflict')
        with LOCK:
            PUBLICATIONS[catalog]=marker,home
    except (TypeError,OSError,ValueError):
        pass


def accepted(home,catalog,prior):
    valid={}
    for w,meta in getattr(catalog,'meta',{}).items():
        current=meta.get('revision')
        if w in catalog.errors or not current:
            continue
        valid[w]={current}
        if not home or not prior.get(w):
            continue
        older=set(prior[w])-{current,None,''}
        if not older:
            continue
        retained=edition(home,w,current)
        if retained and retained!='conflict':
            valid[w].update(x for x in older if edition(home,w,x)==retained)
    return valid


def versions(rows):
    published=defaultdict(set)
    for r in rows:
        w=r.get('AU')
        revision=(r.get('_meta') or {}).get('product_revision')
        if revision and w:
            published[w].add(revision)
    return {w:sorted(d) for w,d in published.items()}


def valuation_rows(groups,valid,catalog):
    for rows in groups.values():
        for row in rows:
            wh=row.get('AU')
            old=(row.get('_meta') or {}).get('product_revision')
            if old and old in valid.get(wh,()) and old!=catalog.meta[wh].get('revision'):
                # A separate read-only copy is used for pricing. Never alter the original or signed metadata.
                yield dict(row,_meta=dict(row['_meta'],product_revision=catalog.meta[wh]['revision']))
            else:
                yield row
