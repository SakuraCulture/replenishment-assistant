"""Run one explicitly approved scope through stock refresh, allocation and original-order readback."""
from contextlib import closing
from decimal import Decimal
from uuid import uuid4

import catalog_sync
import jst_auto_order as automatic
import jst_auto_order_store as tasks
import jst_auto_order_template as template
import jst_batches as batches
import jst_cancellation as cancellation
import jst_fulfillment
import jst_order_store as generations
import jst_orders
import lifecycle_store
import order_lifecycle as lifecycle
import purchases
import work_repository as wr
from catalog_sync_client import ComponentError
from export_progress import RowProgress
from jst_order_guards import saved_execution_reason
from payment_evidence import same_head
from runtime_support import checkpoint


def _key(head):
    return head['oid'], head['warehouse']


def _result(head, status, message, **details):
    return {'head': head, 'status': status, 'message': message, **details}


def _verified_binding(db, head, shop, profile, cancel):
    """A prior successful native preview is evidence for the same saved inputs."""
    if tasks.exists(db):
        sources = 'SELECT online,oid,warehouse,proof,updated,rowid FROM jst_auto_orders'
        if tasks.exists(db,tasks.HISTORY):
            sources += ' UNION ALL SELECT online,oid,warehouse,proof,updated,rowid FROM '+tasks.HISTORY
        rows = db.execute(f"""SELECT a.online FROM ({sources}) a JOIN normal_orders o ON o.oid=a.oid
            WHERE o.store=? AND a.warehouse=? AND a.proof IS NOT NULL ORDER BY a.updated DESC,a.rowid DESC""",
                          (head['store'],head['warehouse']))
        for online, in rows:
            checkpoint(cancel)
            saved = tasks.read(db, online)
            payload, proof = saved['payload'], saved['proof'] or {}
            binding = proof.get('binding') or {}
            if ('order_phone' not in payload and payload['head']['store'] == head['store']
                    and payload['head']['warehouse'] == head['warehouse']
                    and payload['shop']['name'] == shop['name']
                    and payload['profile']['values'] == profile['values']
                    and proof.get('file_sha') == saved['file_sha']
                    and binding.get('warehouse') == head['warehouse'] and binding.get('shop') == shop['name']
                    and all(binding.get(k) for k in ('company', 'coid', 'uid', 'shop_id'))
                    and binding.get('version') is not None):
                return binding
    raise automatic.Check('当前配送资料和店铺映射尚未通过平台预览，请先用原入口核验一次')


def _configuration(db, head, cancel):
    shop = automatic._shop(db, head)
    profile = tasks.profile(db, head['store'], head['warehouse'])
    values = (profile or {}).get('values', {})
    missing = [label for field, (_, label) in template.CONTACT.items() if not values.get(field)]
    if missing:
        raise automatic.Check('配送资料缺少' + '、'.join(missing))
    template.validate_phone(values)
    binding = _verified_binding(db, head, shop, profile, cancel)
    return {'shop': shop, 'profile_version': profile['version'], 'binding': binding}


def _prepare_entry(path, db, head, pending, cancel):
    purchases.validate_head(db, head)
    from order_keys import validate_demand_basis
    validate_demand_basis(db, head)
    original = tasks.read_warehouse_order(db, head)
    if original and original['stage'] == 'CANCELLED':
        raise automatic.Check('原单已取消，请先使用「核对取消并重做」')
    if original and original['stage'] in tasks.RELEASED:
        if not same_head(original['payload']['head'], head):
            raise automatic.Check('已有其他签发版本的下单记录，请核对原任务')
        paid = lifecycle.current(db, head, 'payment')
        redo = cancellation.redo_case(db, head)
        if paid and not paid['payload'].get('pending') and not (redo and redo['successor']==original['online']):
            raise automatic.Check('该单已保存正式付款，请进入后续环节')
        return {'head': head, 'mode': 'recover', 'online': original['online'], 'sequence': original['sequence'],
                'shop': original['payload']['shop']}
    blocker = saved_execution_reason(db, head, allow_redo=True)
    if blocker:
        raise automatic.Check(blocker + '，请核对原订单')
    if _key(head) in pending:
        raise automatic.Check('已有未完成分配批次 '+pending[_key(head)][:8]+'，请先继续原批')
    gid = generations.active(db, head)
    if gid:
        generation, digest = generations.read_generation(db, gid)
        if not same_head(generation['head'], head):
            raise automatic.Check('原生成单的签发修订已变化，请按原批核对')
        automatic._generation_proof(db, generation, digest)
        basis = generation['basis']
    else:
        full = {**head, 'products': {}}
        if not (lifecycle_store.exists(db) and lifecycle_store.latest_version(db, head, 'return')):
            full = lifecycle.full_head(path, head)
        basis, demand, _, _ = jst_orders.return_basis(db, full)
        if not any(Decimal(row['base_quantity']) > 0 for row in demand):
            raise automatic.Check('确认无要货，无需分配和下单')
        if batches.exists(db) and db.execute(
                """SELECT 1 FROM jst_batch_members
                   WHERE oid=? AND warehouse=? AND status='done' AND message=?
                     AND json_extract(head,'$.revision')=? LIMIT 1""",
                (*_key(head), batches.ZERO_OUTCOME, head['revision'])).fetchone():
            raise automatic.Check('原批未生成订单，请到「库存分配」核对原仓单的缺口或待核原因')
    config = _configuration(db, head, cancel)
    return {'head': head, 'mode': 'order' if gid else 'allocate', 'gid': gid, 'basis': generations.digest(basis),
            'online': (original or {}).get('online'), 'sequence': (original or {}).get('sequence'), **config}


def preflight(path, heads, progress=lambda _: None, cancel=None):
    """Freeze the selected signed order, upstream facts and exact setup before confirmation."""
    from platform_order_scope import require_single
    require_single(path,heads)
    if not heads or len({_key(h) for h in heads}) != len(heads):
        raise automatic.Check('请明确勾选需要作业的仓单，每张仓单只选一次')
    ready, skipped = [], []
    with closing(wr.read_connection(path)) as db:
        db.execute('BEGIN')
        pending = {_key(m['head']): group['batch_id'] for group in batches._unfinished(db, heads, cancel)
                   for m in group['selected']}
        for i, head in enumerate(heads, 1):
            checkpoint(cancel)
            progress(RowProgress('读取已验证配送与店铺关系', i, len(heads)))
            try:
                ready.append(_prepare_entry(path, db, head, pending, cancel))
            except ValueError as exc:
                skipped.append(_result(head, '待核', str(exc)))
    return {'ready': ready, 'skipped': skipped}


def _unchanged(path, selected, results, progress, cancel):
    checked = preflight(path, [r['head'] for r in selected], progress, cancel)
    current = {_key(r['head']): r for r in checked['ready']}
    results.update((_key(r['head']), r) for r in checked['skipped'])
    unchanged = []
    for entry in selected:
        head = entry['head']
        key = _key(head)
        if current.get(key) == entry:
            unchanged.append(entry)
        elif key not in results:
            results[key] = _result(head, '待核', '确认后仓单、回传、原任务或配送与店铺资料已变化，请重新检查')
    return unchanged


def _same_account(account, binding):
    return account.get('mappingVerified') is True and all(
        account.get(k) == binding[v] for k, v in (
            ('warehouse', 'warehouse'), ('expectedCompany', 'company'),
            ('expectedCoid', 'coid'), ('expectedUid', 'uid'), ('bindingVersion', 'version')))


def _refresh(path, owner, warehouse, entries, progress, cancel, trace, shared=None):
    from allocation_stock_retry import refreshed_receipt
    # Preserve the approval-time binding check, without pinning both sessions
    # during backoff. The worker also checks the returned account and receipt.
    with automatic.browser_session(owner,progress,cancel,queued=True,warehouse=warehouse) as browser:
        accounts = browser.lease.request('sync.status',include_batches=False)['accounts']
    account = next((a for a in accounts if a['warehouse']==warehouse),{})
    if not all(_same_account(account,e['binding']) for e in entries):
        return None, '仓账号或绑定版本已变化，请核验本仓及店铺'
    if not account.get('enabled'):
        raise automatic.Check('该仓自动同步尚未启用')
    if shared:
        receipt=shared['payload']['new_batch']['stock_proof'][warehouse]
        if not all(_same_account(receipt['verified_account'],e['binding']) for e in entries):
            return None,'本轮库存账号与本次下单账号不符，请核对原预览'
        progress(warehouse+'沿用本批已刷新的库存及原分配顺序')
        return receipt,None
    receipt = refreshed_receipt(owner,path,warehouse,progress,cancel,trace,purpose='allocation_baseline',
                                check=lambda current:_same_account(current,entries[0]['binding']))
    return receipt, None


def shared_scope(plan,entries):
    """Adopt only an unchanged online preview of new orders, never redo authority.

    Preserve order, operation, quantities, prices, warehouse proof and bid.
    Remove whole unsafe dependency groups before showing the approval list.
    """
    from allocation_dependencies import exclude_connected
    from copy import deepcopy
    if generations.digest(plan['payload'])!=plan['digest']:
        raise automatic.Check('原分配预览发生变化，请重新核对')
    plan=deepcopy(plan)
    v=plan['payload']
    spec=v.get('new_batch') or {}
    if not spec.get('stock_proof') or v.get('correction') or not spec.get('keep_other_batches'):
        raise automatic.Check('缺少本批线上刷新依据，请返回原分配预览核对')
    entries={_key(e['head']):e for e in entries if e['mode']=='allocate'}
    reasons={}
    for p in v['plans']:
        wh=p['head']['warehouse']
        key=_key(p['head'])
        e=entries.get(key)
        proof=spec['stock_proof'].get(wh,{})
        base=spec['stocks'][wh]
        if not e:
            reasons[key]='不在本次可下单范围内'
        elif (p.get('old') or p.get('previous_payment') or p.get('old_round') or p.get('manual_correction')
              or p.get('platform_at_preview') or p.get('held_exclude')):
            reasons[key]='请从原工作台核对旧单及分配占用，未自动替换'
        elif (not same_head(p['head'],e['head']) or generations.digest(p['basis'])!=e['basis']):
            reasons[key]='回传或签发已变化，请重新核对本仓单'
        elif (proof.get('warehouse')!=wh or proof.get('purpose')!='default_catalog' or not proof.get('apply_id')
              or not _same_account(proof.get('verified_account',{}),e['binding'])
              or p['bid']!=base['bid'] or any(proof.get(k)!=base['catalog'].get(k)
                                              for k in ('source_sha256','revision'))):
            reasons[key]='本轮库存与账号或预览依据不符，请核对本仓采集记录'
        elif p['summary']['issues']:
            reasons[key]=f"本单有 {p['summary']['issues']} 款商品资料待核，请到库存分配核对后明确是否排除"
    exclude_connected(plan,reasons)
    # Enforce the one-click new-only gate again inside the registration txn.
    spec.pop('replace_allocations',None)
    for p in v['plans']:
        p.pop('replace_allocations',None)
        p.pop('platform_at_preview',None)
    plan['digest']=generations.digest(v)
    return plan


def use_preview(prepared,view):
    if view.stock_busy():
        raise automatic.Check('本批库存仍在刷新，请查看原预览。未另行拉取库存')
    if not view.fresh or not view.plan:
        raise automatic.Check('本批库存尚未就绪，请从原分配预览继续。未另行派发')
    return use_plan(prepared,view.plan,view.stock_failures)


def use_plan(prepared,plan,failures):
    shared=shared_scope(plan,prepared['ready'])
    allowed={_key(p['head']) for p in shared['payload']['plans']}
    skipped={_key(s['head']):s['reason'] for s in shared['payload']['skipped']}
    ready=[]
    for e in prepared['ready']:
        key=_key(e['head'])
        if e['mode']!='allocate' or key in allowed:
            ready.append(e)
        else:
            reason=skipped.get(key) or failures.get(e['head']['warehouse']) or '原批范围已变化，请核对原预览'
            prepared['skipped'].append(_result(e['head'],'分配待核',reason))
    prepared['ready']=ready
    return shared if allowed else None


def _allocate(path, selected, receipts, results, progress, cancel, shared=None):
    progress('按本批刷新库存核对分配')
    try:
        plan = shared_scope(shared,selected) if shared else batches.preview_new(
            path, [r['head'] for r in selected], progress=progress, cancel=cancel,stock_receipts=receipts)
        entries = {_key(r['head']): r for r in selected}
        from allocation_dependencies import exclude_connected
        v=plan['payload']
        present={_key(p['head']) for p in v['plans']+v['skipped']}
        if not entries.keys()<=present or any(_key(p['head']) not in entries for p in v['plans']):
            raise automatic.Check('确认范围已变化，请重新核对本批')
        reasons={}
        for p in v['plans']:
            key=_key(p['head'])
            if generations.digest(p['basis']) != entries[key]['basis']:
                reasons[key]='回传或签发已变化，请重新核对本仓单'
            elif p['summary']['issues']:
                reasons[key]=f"本单有 {p['summary']['issues']} 款商品资料待核，请到库存分配核对后明确是否排除"
        exclude_connected(plan,reasons)
        for p in v['skipped']:
            if _key(p['head']) not in entries:
                continue
            results[_key(p['head'])]=_result(p['head'],'分配待核',p['reason'])
        planned = {_key(p['head']): p for p in v['plans']}
        if not planned:
            return {}
        # Register creates the active batch. Skip reactivation so another batch
        # cannot be silently paused between registration and commit.
        saved = batches.execute(path, plan, progress=progress, cancel=cancel, background=True)
    except ValueError as exc:
        for entry in selected:
            results[_key(entry['head'])] = _result(entry['head'], '分配待核', str(exc))
        return {}
    checkpoint(cancel)
    by_key = {}
    for key, p in planned.items():
        head = p['head']
        if p['gid'] in saved['generated'] and not saved.get('finalization_pending'):
            by_key[key] = p['gid']
        elif head['number'] in saved['zero']:
            results[key] = _result(head, '分配为0', '本批分配已保存，无可下单商品', batch_id=saved['batch_id'])
        else:
            error = next((e['error'] for e in saved['errors'] if head['number'] in e['orders']),None)
            message = error or saved.get('recovery_warning') or '本批分配未完成，请继续原分配批次'
            results[key] = _result(head, '分配待核', message, batch_id=saved['batch_id'])
    return by_key


def _order(path, entry, gid, browser, progress, cancel):
    head = entry['head']
    if entry['mode'] == 'recover':
        online = entry['online']
        status, = automatic.process(path, [online], browser, 'recover', progress, cancel,
                                    approved={online: entry['sequence']}, prepare_payment=jst_fulfillment.pull_order_payment)
    else:
        prepared = automatic.prepare(path, [{'head': head, 'gid': gid}], progress, cancel,
                                     expected_setup=entry)
        if not prepared['ready']:
            raise automatic.Check(prepared['failed'][0]['reason'])
        online, = prepared['ready']
        with closing(wr.read_connection(path)) as db:
            order = tasks.read(db, online)
        if (not order or order['stage'] in tasks.RELEASED or order['gid'] != gid
                or 'order_phone' in order['payload']
                or order['payload']['shop'] != entry['shop']
                or order['payload']['profile']['version'] != entry['profile_version']):
            raise automatic.Check('原任务或配送与店铺资料已变化，请核对原任务')
        preview, = automatic.process(path, [online], browser, 'preview', progress, cancel,
                                     approved={online: order['sequence']}, expected_binding=entry['binding'])
        if not preview['ok'] or preview['stage'] != 'PREVIEWED':
            return _result(head, '预览待核', preview['reason'], online=online)
        checkpoint(cancel)
        status, = automatic.process(path, [online], browser, 'submit', progress, cancel,
                                    approved={online: preview['sequence']}, prepare_payment=jst_fulfillment.pull_order_payment)
    payment = status.get('payment') or {}
    if status.get('internal') and status['ok'] and status['stage'] in ('IMPORTED','AUDITED'):
        with closing(wr.read_connection(path)) as db:
            db.execute('BEGIN')
            redo = cancellation.redo_case(db,head)
            paid = lifecycle.current(db,head,'payment') if redo else None
            if redo and redo['successor'] == online and paid and not paid['payload'].get('pending'):
                reason, _ = cancellation.payment_state(db, head, paid)
                if reason:
                    return _result(head, '付款待重新核对', reason, online=online, internal=status['internal'])
    label = ('待人工确认付款' if payment.get('state') == 'READY' else
             '已查回原单，付款资料待核' if status.get('internal') and status['ok'] else
             '导入失败' if status['stage']=='IMPORT_FAILED' else
             '导入结果待核' if status['stage'] in tasks.RELEASED else '下单待核')
    return _result(head, label, payment.get('message') or status['reason'],
                   online=online, internal=status.get('internal'))


def execute(path, approved, owner, progress=lambda _: None, cancel=None, *, shared=None):
    """Use existing durable receipts. A released task always follows the original order."""
    results = {}
    selected = _unchanged(path, approved, results, progress, cancel)
    if not selected:
        return [results[_key(r['head'])] for r in approved]
    checkpoint(cancel)
    from allocation_stock_retry import by_warehouse
    trace = uuid4().hex[:12]
    new_by_warehouse = {}
    for entry in selected:
        if entry['mode']=='allocate':
            new_by_warehouse.setdefault(entry['head']['warehouse'],[]).append(entry)
    def refresh(wh,report):
        return _refresh(path,owner,wh,new_by_warehouse[wh],report,cancel,trace,shared)
    receipts = {}
    sizes={wh:len(items) for wh,items in new_by_warehouse.items()}
    for wh,(response,error) in by_warehouse(owner,new_by_warehouse,refresh,progress,cancel,sizes=sizes).items():
        receipt,issue = response or (None, None)
        if receipt:
            receipts[wh] = receipt
        else:
            for entry in new_by_warehouse[wh]:
                head = entry['head']
                results[_key(head)] = _result(head,'待核' if issue else '库存刷新待核',issue or error)
    pending = [r for r in selected if _key(r['head']) not in results]
    if receipts:
        pending = _unchanged(path, pending, results, progress, cancel)
    new = [r for r in pending if r['mode'] == 'allocate']
    needed = {r['head']['warehouse'] for r in new}
    gids = _allocate(path, new, {w: receipts[w] for w in needed}, results, progress, cancel,shared) if new else {}
    pending = [r for r in pending if _key(r['head']) not in results]
    if pending:
        try:
            with automatic.browser_session(owner,progress,cancel,queued=True) as browser:
                accounts = {a['warehouse']:a for a in browser.lease.request('sync.status',include_batches=False)['accounts']}
                for entry in pending:
                    checkpoint(cancel)
                    head = entry['head']
                    key = _key(head)
                    if entry['mode']!='recover' and not _same_account(accounts.get(head['warehouse'],{}),entry['binding']):
                        results[key] = _result(head,'待核','仓账号或绑定版本已变化，请核验本仓及店铺')
                        continue
                    try:
                        results[key] = _order(path, entry, gids.get(key, entry.get('gid')), browser, progress, cancel)
                    except ValueError as exc:
                        results[key] = _result(head, '原任务待核', str(exc))
        except ComponentError as exc:
            for entry in pending:
                head=entry['head']
                key=_key(head)
                if key not in results:
                    results[key]=_result(head,'原任务待核',('分配已保存，' if key in gids else '')+
                                         str(automatic._client_error(exc))+'，请从原单核对')
    for key,gid in gids.items():
        results[key]['allocated_gid']=gid
    return [results[_key(r['head'])] for r in approved]
