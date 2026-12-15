"""Independence proof over the selected physical stock pool, never a new allocator."""
from decimal import Decimal, InvalidOperation

import work_repository as wr


def ref(p):
    return p['head']['oid'],p['head']['warehouse']


def footprint(p):
    """None means unknown. A replacement can also release old SKUs not in today's demand."""
    if (not p.get('rows') or p.get('old') or p.get('manual_correction') or p.get('reserve_other_orders')
            or p.get('material_cross') or p['head'].get('kind')=='material'):
        return None
    keys=set()
    try:
        for row in p['rows']:
            sku=row['sku']
            if not isinstance(sku,str) or not sku.strip():
                return None
            demand=Decimal(row['demand'])
            if not demand.is_finite() or demand<0:
                return None
            if demand>0 or Decimal(row['quantity'])>0:
                keys.add(sku)
    except (TypeError, KeyError, InvalidOperation, ValueError):
        return None
    return keys


class Holds:
    """A blocked multi-SKU step extends the same fence to its other SKUs."""
    def __init__(self):
        self.stocks={}

    def add(self,p):
        wh=p['head']['warehouse']
        keys=footprint(p)
        held=self.stocks.setdefault(wh,set())
        if keys is None:
            self.stocks[wh]=None
        elif held is not None:
            held.update(keys)

    def covers(self,p):
        wh=p['head']['warehouse']
        if wh not in self.stocks:
            return False
        held=self.stocks[wh]
        keys=footprint(p)
        return keys is None or held is None or bool(keys & held)


def exclude_connected(plan,reasons):
    """Remove whole connected components, including earlier policy/scene increments.

    Preserve every independent row, price, stock serial, relative position, operation
    and authority from this calculation. Never change a ready quantity in-place.
    """
    if not reasons:
        return
    from jst_order_store import digest
    v=plan['payload']
    if digest(v)!=plan['digest'] or not v.get('new_batch') or v.get('correction'):
        raise wr.Conflict('原分配范围已变化，请重新核对原批')
    held=Holds()
    for p in v['plans']:
        if ref(p) in reasons:
            held.add(p)
    while True:
        size=len(reasons)
        for p in v['plans']:
            if ref(p) not in reasons and held.covers(p):
                reasons[ref(p)]='与待核仓单共用库存或占用依据，请先核对原单，再按原顺序预览'
                held.add(p)
        if len(reasons)==size:
            break
    v['skipped'].extend(dict(head=p['head'],reason=reasons[ref(p)]) for p in v['plans'] if ref(p) in reasons)
    v['plans']=[p for p in v['plans'] if ref(p) not in reasons]
    spec=v['new_batch']
    spec['members']=[m for m in spec['members'] if ref(m) not in reasons]
    spec['label']=spec['created']+f" · {len(spec['members'])}张仓单"
    live={p['head']['warehouse'] for p in v['plans']}
    for container,keys in ((spec,('stocks','states','current_versions','stock_proof')),(v,('states','reserved'))):
        for key in keys:
            if key in container:
                container[key]={w:c for w,c in container[key].items() if w in live}
    plan['digest']=digest(v)


def independent(db,p,earlier):
    """Prove every pending predecessor from the *same authorized* immutable run.

    Omitted predecessors, changed membership and legacy runs without a frozen
    manifest keep the original warehouse-wide guard.
    """
    from jst_order_store import decode, digest
    from jst_batch_store import context
    if not earlier or footprint(p) is None:
        return False
    spec=context(db,p['batch_id'],load_stock=False)
    proof=spec.get('authorization') or {}
    row=db.execute('SELECT payload,digest FROM jst_runs WHERE runid=?',(proof.get('runid'),)).fetchone()
    if not row or row[1]!=proof.get('digest'):
        return False
    v=decode(row)
    if v.get('batch_id')!=p['batch_id'] or v.get('correction'):
        return False
    by_position={a['position']:a for a in v['plans']}
    if digest(by_position.get(p['position']))!=digest(p):
        return False
    held=Holds()
    for position,oid,wh in earlier:
        old=by_position.get(position)
        if not old or ref(old)!=(oid,wh):
            return False
        held.add(old)
    return not held.covers(p)
