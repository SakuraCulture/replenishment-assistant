"""An in-memory shadow. Only the legacy result leaves a paired worker."""
from __future__ import annotations

import copy
from collections import Counter
from .compare import equal,source_map,result


class Pair(dict):
    """The reference side is deliberately absent from serialized jobs."""
    def __init__(self,primary,secondary):
        super().__init__(primary)
        self.secondary=secondary

    def __deepcopy__(self,memo):
        return Pair(copy.deepcopy(dict(self),memo),copy.deepcopy(self.secondary,memo))

    def __reduce__(self):
        return dict,(dict(self),)


def pair_intake(primary,readings,products,progress,cancel,frozen_master):
    if not any(item.get('_shadow') for item in readings):
        return primary
    import batch_service as batch
    checked=[r['_shadow']['value'] if r.get('_shadow') else r for r in readings]
    secondary=batch.intake([r['report']['path'] for r in checked],products,progress,cancel,
                           checked=checked,frozen_master=frozen_master)
    equal(primary,secondary,'重复行、合并和冲突')
    from itertools import chain
    mapping=source_map(chain.from_iterable(v['staged'] for v in checked if 'staged' in v),
                       secondary['selected'],secondary['conflicts'])
    progress('逐行核对 '+'，'.join(f'{k} {n}' for k,n in Counter(x[3] for x in mapping).items()))
    return Pair(primary,secondary)


def pair_prepared(data,loaded,progress,cancel,catalog_tables):
    import batch_service as batch
    other=data.secondary
    for a,b in zip(data['conflicts'],other['conflicts'],strict=True):
        b['choice']=a['choice']
    if data.get('frozen'):
        other['frozen']=True
    secondary=batch.prepare(other,progress,cancel,catalog_tables=catalog_tables)
    for key in ('normalized','warehouse_rows','hashes','stores','catalogs','blocked','config'):
        equal(loaded.get(key),secondary.get(key),'标准化与店仓归属')
    progress('双路逐行核对完成，计算时沿用同一份参数')
    return Pair(loaded,secondary)


def pair_stores(loaded,jobs,stores):
    import batch_service as batch
    _,twins=batch.calculation_inputs(loaded.secondary,jobs,True)
    for code,store in stores.items():
        store['_operating_shadow']=twins[code]


def calculate(loaded,store,settings,profile,progress,cancel):
    import batch_service as batch
    loaded=dict(loaded)  # a rejected attempt must not consume the caller's shadow
    pair=loaded.pop('_operating_shadow')
    # Independent normalized rows, exactly the same settings, frozen audit
    # and route. This function has no repository, client, or export handle.
    second=copy.deepcopy({**loaded,**pair})
    frozen=copy.deepcopy((settings,profile))
    first=batch.calculate_store(loaded,store,settings,profile,progress,cancel)
    compared=batch.calculate_store(second,store,*frozen,cancel=cancel)
    check=result(first,compared)
    progress(f"双路对照 {check['rows']} 条，差异 0")
    return first
