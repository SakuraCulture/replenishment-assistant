"""Order-scoped lifecycle routing. Existing orders keep their original route."""
from lifecycle_routes import CURRENT, LEGACY, demand_stage, identity, required, route, schema, stages


def returned_rows(db, head, basis):
    import copy
    import order_lifecycle as lc

    doc = lc.current(db, head, 'return')
    if doc:
        return copy.deepcopy(doc['payload']['rows'])
    return [dict(sku=sku, name=item.get('name'), quantity=str(item['quantity']),
                 base_quantity=str(item['quantity']), unit='库存单位', factor=None, conversion_basis=None,
                 amount=None, currency='', document_number='', document_date=None, note=None, sources=[])
            for sku, item in basis['products'].items()]


def adopt_plan(path, heads, progress=lambda _:None, cancel=None):
    """Use the exact same reconciliation/save contract as file-based returns."""
    from contextlib import closing
    import purchases,order_lifecycle as lc
    from runtime_support import checkpoint
    plans=[];seen=set()
    with closing(purchases.connect(path)) as db:
        db.execute('BEGIN')
        for head in heads:
            checkpoint(cancel);h=lc.full_head(path,head);k=identity(h)
            if k in seen:raise ValueError('同一仓单重复选择')
            seen.add(k);purchases.validate_head(db,h)
            basis=lc.upstream(db,h,'operations')
            if not basis['ready']:raise ValueError(h['number']+'：回传尚未确认，请先完成回传；可留存运营文件待核')
            rows=returned_rows(db,h,basis)
            p=lc.make_plan(db,h,'operations',rows,[])
            p['payload']['source_kind']='采用已确认回传'
            p['digest']=lc.fingerprint(p['payload'])
            old=lc.current(db,h,'operations');p['changed']=not old or old['digest']!=p['digest']
            plans.append(p)
            progress({'done':len(plans),'total':len(heads)})
    if not plans:raise ValueError('请勾选要采用的仓单')
    return {'plans':plans,'files':[]}


def adopt(path,heads,progress=lambda _:None,cancel=None):
    import order_lifecycle as lc
    return lc.commit(path,adopt_plan(path,heads,progress,cancel),progress,cancel)
