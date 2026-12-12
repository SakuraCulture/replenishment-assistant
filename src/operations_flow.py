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
            from order_keys import validate_demand_basis
            validate_demand_basis(db, h)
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


def adoption_review(path, heads, progress=lambda _:None, cancel=None):
    """Give an operator a per-warehouse preview. A commit still checks each plan."""
    import work_repository as wr
    from runtime_support import checkpoint
    from order_keys import validate_demand_basis
    import purchases
    from contextlib import closing
    seen, eligible, excluded = set(), [], []
    with closing(purchases.connect(path)) as db:
        db.execute('BEGIN')
        for head in heads:
            checkpoint(cancel)
            key = (head['oid'],head['warehouse'])
            if key in seen:
                raise ValueError('同一仓单重复选择，请核对本次范围')
            seen.add(key)
            try:
                purchases.validate_head(db, head)
                validate_demand_basis(db, head)
                if 'health' in head and not head['health'].get('return'):
                    raise wr.Conflict('回传待核，请核对门店回传' if head.get('present',{}).get('return')
                                      else '尚未收到门店回传，请等待完整回传')
            except ValueError as exc:
                excluded.append((head['number'], head.get('name') or head.get('store'), head['warehouse'], str(exc)))
            else:
                eligible.append(head)
    value = adopt_plan(path,eligible,progress,cancel) if eligible else {'plans':[], 'files':[]}
    return {**value, 'excluded_selection':excluded}


def adopt(path,heads,progress=lambda _:None,cancel=None):
    import order_lifecycle as lc
    return lc.commit(path,adopt_plan(path,heads,progress,cancel),progress,cancel)
