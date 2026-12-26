"""Compare a draft against local publications. Never advance its references."""
from __future__ import annotations

from contextlib import closing

from runtime_support import checkpoint
from .audit import token, ReviewRequired


def published_catalogs(repo, previous, cancel=None):
    """Consult the actual publication pointers, not a stale window cache."""
    from warehouse_catalog import WAREHOUSES, metadata
    receipts={}
    for wh in WAREHOUSES:
        checkpoint(cancel)
        before=repo.current_digest(wh)
        if not before:
            continue
        cached=previous.get(wh)
        if cached and cached[0]==before:
            receipts[wh]=cached
        else:
            catalog,observed,_=repo._current(wh)
            if not catalog or observed!=before:
                raise ReviewRequired(wh+'正在更新，请稍后刷新本地清单')
            receipts[wh]=(observed,metadata(catalog))
    if any(repo.current_digest(wh)!=(receipts.get(wh) or [None])[0] for wh in WAREHOUSES):
        raise ReviewRequired('读取时仓资料已更新，请刷新本地清单')
    return receipts


RULES=(('daily_policies','随日常政策'),('holiday_scenes','节假日场景'),
       ('product_holding','商品经营策略'),('supply_exceptions','分仓禁供'),
       ('admission','商品准入'),('parameter_signature','本次参数'),('supply_route','供货关系'))


def changes(old,current):
    return [title for key,title in RULES if token(old.get(key))!=token(current.get(key))]


def details(path, day, available, saved, memory, current, progress, cancel):
    from work_repository import read_connection
    from admission import snapshot
    from policy_progress import attach_on
    # No new choices are applied. Running or pending operations keep their
    # own evidence. Do not hydrate a whole scheduled result set at once.
    replies={}
    with closing(read_connection(path)) as db:
        db.execute('BEGIN')
        try:
            for start in range(0,len(available),12):
                checkpoint(cancel)
                subset=available[start:start+12]
                preview={k:dict(current[k]) for k in subset if k in current}
                progress(f'按本批顺序比较规则 {start+1}–{start+len(subset)} / {len(available)}')
                attach_on(db,preview,day)
                for code in subset:
                    checkpoint(cancel)
                    if code not in preview:
                        replies[code]=['本次参数待核']
                        continue
                    old=memory.get(code)
                    if not old and code in saved:
                        old=saved[code].get('effective_settings')
                    if not old:
                        replies[code]=['原规则快照待核']
                        continue
                    new=preview[code]
                    new['admission']=snapshot(path,code,db=db,day=day)
                    delta=changes(old,new)
                    if delta:replies[code]=delta
        finally:
            db.rollback()
    return replies
