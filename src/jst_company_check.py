"""Read-only platform checks. Only append a local verification receipt."""
from contextlib import closing
from uuid import uuid4

import jst_auto_order as auto
import jst_auto_order_store as tasks
import jst_one_click as flow
import jst_order_store as generations
import work_repository as wr
from catalog_sync_client import ComponentError
from export_progress import RowProgress
from runtime_support import checkpoint


def _inspect(path, entry, scope, browser):
    head, gid = entry['head'], entry['gid']
    if not entry['daily']:
        raise auto.Check('请从该业务类型的原订单入口核对')
    if not gid or entry['mode']=='allocate':
        raise auto.Check('尚无已保存分配，本次不分配')
    if not flow._matches(scope, entry):
        raise auto.Check('企业ID与原仓不符或登录未核实，请检查本仓企业')
    with closing(wr.read_connection(path)) as db:
        db.execute('BEGIN')
        order = tasks.read_warehouse_order(db, head)
        if (order or {}).get('sequence')!=entry['sequence'] or (order or {}).get('online')!=entry['online']:
            raise auto.Check('原任务已变化，请刷新后重试')
        online = entry['online'] or tasks.after_withdrawals(db,auto._successor_online(db,head) or auto._online(head))
        if entry['mode']!='recover':
            generation,digest=generations.read_generation(db,gid)
            auto._generation_proof(db,generation,digest)
            lines,_=auto.template.order_lines(generation['rows'],None)
            from store_consumables import require_document
            require_document(db,head,(line[0] for line in lines))
            if order and order['gid']==gid:
                auto._require_plan(db,order['payload'])
    if entry['mode']=='recover':
        if not order or not auto.confirmation.daily_read(order):
            raise auto.Check('请核对人工交接的原单，禁止重下')
        _, result = auto.lookup_scoped(browser,order,allow_unbound=False)
        if (result.get('found') is not True or not result.get('internal') or
                order['internal'] and order['internal']!=result['internal']):
            raise auto.Check('原单结果未核实，仅可继续核对原单，禁止重下')
        return '仅核原单','已查到原单 '+result['internal']+'，请继续原任务，不重新导入',result['binding'],online
    binding=entry['binding'] or entry.get('prior')
    if not binding or not binding.get('shop_id'):
        raise auto.Check('缺少原店铺核验依据，请沿原分配点一键分配下单，先预览确认')
    observed=browser.request('probe',spec=dict(warehouse=head['warehouse'],shop=entry['shop']['name'],
                              online=online,binding=binding)).get('binding')
    if not auto.stable_target(binding,observed) or any(observed.get(k)!=v for k,v in scope.items()):
        raise auto.Check('企业、当前会话或平台店铺ID与原仓单不符')
    if entry.get('review_reason'):
        return '待确认','企业和店铺一致，仍须沿原分配核对配送和预览',observed,online
    return '已通过','企业、店铺已核实，可沿原分配继续，提交前仍核对平台预览',observed,online


def verify(path, heads, owner, progress=lambda _:None, cancel=None):
    plan=flow.preflight(path,heads,progress,cancel)
    results={flow._key(r['head']):r for r in plan['skipped']}
    batch=uuid4().hex
    try:
        if plan['ready']:
            with auto.browser_session(owner,progress,cancel,queued=True) as browser:
                accounts={a['warehouse']:a for a in browser.lease.request('sync.status',include_batches=False)['accounts']}
                for i,entry in enumerate(plan['ready'],1):
                    checkpoint(cancel)
                    h=entry['head']
                    wh=h['warehouse']
                    progress(RowProgress(wh+' · 仅核验企业、店铺和原单',i,len(plan['ready'])))
                    try:
                        scope=flow._account_scope(accounts.get(wh,{}),wh)
                        status,message,observed,online=_inspect(path,entry,scope,browser)
                        with closing(tasks.connection(path)) as db,db:
                            auto.begin(db,cancel)
                            pending={flow._key(m['head']):g['batch_id'] for g in flow.batches._unfinished(db,[h],cancel)
                                     for m in g['selected']}
                            if flow._prepare_entry(path,db,h,pending,cancel)!=entry:
                                raise auto.Check('核验期间原单、分配或配送资料已变化，请刷新后重试')
                            generations.event(db,h,'按仓重新核验',dict(batch=batch,gid=entry['gid'],online=online,
                                original=entry['binding'] or entry.get('prior'),observed=observed,status=status,
                                profile_version=entry.get('profile_version'),sequence=entry['sequence']))
                            auto.commit(db,cancel)
                        row=flow._result(h,status,message,gid=entry['gid'],company=scope['company'],
                                         shop=observed['shop'],coid=scope['coid'])
                    except ValueError as exc:
                        row=flow._result(h,'待处理',str(exc))
                    results[flow._key(h)]=row
    except (ComponentError,auto.PlatformCheck) as exc:
        reason=str(auto._client_error(exc) if isinstance(exc,ComponentError) else exc)
        for h in heads:
            results.setdefault(flow._key(h),flow._result(h,'待处理',reason))
    return [results[flow._key(h)] for h in heads]
