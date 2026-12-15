"""Parallel warehouse leases for daily imports. Never retries an import."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing

from catalog_sync_client import ComponentError
from runtime_support import checkpoint
import work_repository as wr


def grouped(path, keys, owner, action, progress, cancel, *, queued):
    import jst_auto_order as auto
    keys=list(dict.fromkeys(keys))
    if not keys:
        return []
    if hasattr(owner, 'acquire_wait') and hasattr(owner,'start') and not getattr(owner,'ready',True):
        owner.start()
    caps=getattr(owner,'capabilities',None) or {}
    groups={}
    if caps.get('daily_order_slots') and caps.get('warehouse_slots') and hasattr(owner,'acquire_wait'):
        with closing(wr.read_connection(path)) as db:
            db.execute('BEGIN')
            for key in keys:
                row=auto.store.read(db,key)
                if not row or not row.get('_daily'):
                    groups.clear()
                    break
                groups.setdefault(row['payload']['head']['warehouse'],[]).append(key)
    if not groups:
        with auto.browser_session(owner,progress,cancel,queued=queued) as browser:
            browser.progress=progress
            return action(browser,keys)

    def run(pair):
        wh,batch=pair
        checkpoint(cancel)
        try:
            with auto.browser_session(owner,progress,cancel,queued=True,warehouse=wh) as browser:
                browser.progress=progress
                return action(browser,batch)
        except (ComponentError,auto.PlatformCheck) as exc:
            # No whole-warehouse replay on a transport error. Observe the
            # persisted stage even if the command acknowledgement was lost.
            rows=[]
            with closing(wr.read_connection(path)) as db:
                for key in batch:
                    order=auto.store.read(db,key) or {}
                    rows.append(dict(online=key,stage=order.get('stage','REVIEW'),ok=False,
                        internal=order.get('internal'),sequence=order.get('sequence'),reason=f'{wh} · {exc}'))
            return rows
    if len(groups)==1:
        return run(next(iter(groups.items())))
    with ThreadPoolExecutor(max_workers=2,thread_name_prefix='jst-warehouse') as pool:
        results=[row for rows in pool.map(run,groups.items()) for row in rows]
    positions={k:n for n,k in enumerate(keys)}
    return sorted(results,key=lambda row:positions[row['online']])
