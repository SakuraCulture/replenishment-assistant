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
    """Keep legacy verified setups. A new unattended preview is never consent."""
    seen = False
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
            if (saved['stage'] == 'PREPARED' or proof.get('manual_handoff')
                    or proof.get('original_exception') or proof.get('manual_binding')):
                continue
            if (proof.get('one_click_review') and
                    (not saved['internal'] or saved['stage'] not in ('IMPORTED', 'AUDITED'))):
                continue
            # A daily order prepared elsewhere may have been previewed
            # automatically. Material orders retain their separate reviewed flow.
            if (saved['stage']=='PREVIEWED' and payload['head']['oid']==head['oid']
                    and head.get('kind')!='material'):
                continue
            seen = True
            if ('order_phone' not in payload and payload['head']['store'] == head['store']
                    and payload['head']['warehouse'] == head['warehouse']
                    and payload['shop']['name'] == shop['name']
                    and payload['profile']['values'] == profile['values']
                    and proof.get('file_sha') == saved['file_sha']
                    and binding.get('warehouse') == head['warehouse'] and binding.get('shop') == shop['name']
                    and binding.get('shop_id')):
                if not automatic.stable_target(binding,binding):
                    raise automatic.Check('历史企业ID或店铺ID未核实，请查原凭据')
                return binding, ''
    return None, '配送资料或店铺已变更' if seen else '首次核对配送与店铺'


class MissingSetup(automatic.Check):
    """Editable local setup failures, separate from order or platform holds."""


def _configuration(db, head):
    shop = automatic._shop(db, head)
    profile = tasks.profile(db, head['store'], head['warehouse'])
    values = (profile or {}).get('values', {})
    missing = [label for field, (_, label) in template.CONTACT.items() if not str(values.get(field) or '').strip()]
    if missing:
        raise automatic.Check('配送资料缺少' + '、'.join(missing))
    template.validate_phone(values)
    return shop, profile


def _first_allocation_round(db, head, basis):
    """An operations publication starts a round even before the first allocation."""
    from daily_order_rounds import current

    marker = generations.allocation_round(db, head)
    if not marker or basis.get('stage') != 'operations':
        return None
    evidence = (basis.get('dependencies') or {}).get('operations')
    if not evidence or not evidence.get('version') or not evidence.get('digest'):
        return None
    token = f"operations:{evidence['version']}"
    if tuple(marker) != (token, 0, 0):
        return None
    signed = current(db, head, 'operations')
    if (not signed or signed['revision'] != head['revision'] or
            signed['version'] != evidence['version'] or not signed['ref'] or
            signed['ref'] != evidence['digest']):
        return None
    # A superseded generation can still own stock even with no active pointer.
    # Do not grant replacement authority to a later upstream revision.
    if db.execute('SELECT 1 FROM jst_generations WHERE oid=? AND warehouse=? LIMIT 1',
                  _key(head)).fetchone():
        return None
    return token


def _prepare_entry(path, db, head, pending, cancel):
    purchases.validate_head(db, head)
    from order_keys import validate_demand_basis
    validate_demand_basis(db, head)
    from daily_order_rounds import daily
    is_daily = daily(db,head)
    original = tasks.read_warehouse_order(db, head)
    if original and tasks.manual_pending(original):
        raise automatic.Check('本单已转人工办理，请先核对原平台订单')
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
                'shop': original['payload']['shop'], 'gid':original['gid'], 'daily':is_daily,
                'binding':(original.get('proof') or {}).get('binding')}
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
    try:
        shop, profile = _configuration(db, head)
    except ValueError as exc:
        raise MissingSetup(str(exc)) from exc
    binding, reason = _verified_binding(db, head, shop, profile, cancel)
    resume = False
    if original and original['gid']==gid:
        p, proof = original['payload'], original['proof'] or {}
        if p['profile']!=profile or p['shop']!=shop or 'order_phone' in p:
            # An edited in-flight task must be seen again even if the new
            # address also appears on a different, earlier order.
            binding, reason = None, '配送资料或店铺已变更'
        elif proof.get('one_click_review'):
            binding, reason = None, '原预览待人工核对'
            resume = (original['stage']=='PREVIEWED' and proof['one_click_review']==original['sequence'])
    prior = ((original or {}).get('proof') or {}).get('binding')
    if prior and prior.get('shop')!=shop['name']:
        prior = {k:prior.get(k) for k in ('warehouse','coid')}
    company=automatic.allocation_company(db,generation) if gid and is_daily else None
    config = dict(company=company,daily=is_daily, prior=prior, shop=shop, profile_version=profile['version'], binding=binding,
                  review_reason=reason, resume_review=resume)
    if is_daily and not gid and not original:
        initial = _first_allocation_round(db, head, basis)
        if initial:
            config['first_allocation_round'] = initial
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
            progress(RowProgress('核对配送、店铺和原下单任务', i, len(heads)))
            try:
                ready.append(_prepare_entry(path, db, head, pending, cancel))
            except ValueError as exc:
                editable = isinstance(exc,MissingSetup)
                shop = None
                if editable:
                    try:
                        shop = automatic._shop(db,head)['name']
                    except automatic.Check:
                        pass
                skipped.append(_result(head, '待核', str(exc), edit_setup=editable, shop=shop))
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
            now = current.get(key) or {}
            message = '确认后仓单、回传、原任务或配送与店铺资料已变化，请重新检查'
            if now.get('review_reason') and not now.get('resume_review'):
                message = '确认后资料或任务已变化，当前资料尚未通过平台预览，请重新检查'
            results[key] = _result(head, '待核', message)
    return unchanged


def _account_scope(account, warehouse):
    import re
    if (re.fullmatch('[1-9][0-9]*',str(account.get('expectedCoid')))
            and account.get('mappingVerified') is True and account.get('warehouse')==warehouse
            and all(account.get(k) for k in ('expectedCompany','expectedCoid','expectedUid'))
            and account.get('bindingVersion') is not None):
        return dict(warehouse=warehouse, company=account['expectedCompany'], coid=account['expectedCoid'],
                    uid=account['expectedUid'], version=account['bindingVersion'])


def _matches(scope, entry):
    binding = entry['binding']
    if not scope:
        return False
    if not entry.get('daily'):
        return (bool(entry.get('review_reason')) if binding is None
                else all(binding.get(k)==v for k,v in scope.items()))
    if entry.get('company') and entry['company']!=scope['coid']:
        return False
    for original in (binding,entry.get('prior')):
        if original is not None and any(original.get(k)!=scope[k] for k in ('warehouse','coid')):
            return False
    return bool(binding or entry.get('review_reason'))


def _refresh(path, owner, warehouse, entries, progress, cancel, trace, shared=None):
    from allocation_stock_retry import refreshed_receipt
    # Preserve the approval-time binding check, without pinning both sessions
    # during backoff. The worker also checks the returned account and receipt.
    with automatic.browser_session(owner,progress,cancel,queued=True,warehouse=warehouse) as browser:
        accounts = browser.lease.request('sync.status',include_batches=False)['accounts']
    account = next((a for a in accounts if a['warehouse']==warehouse),{})
    scope = _account_scope(account, warehouse)
    if not any(_matches(scope,e) for e in entries):
        return None, '仓账号未核实或企业ID与原仓不一致，请核验本仓及店铺'
    if not account.get('enabled'):
        raise automatic.Check('该仓自动同步尚未启用')
    if shared:
        receipt=shared['payload']['new_batch']['stock_proof'][warehouse]
        source=_account_scope(receipt['verified_account'],warehouse)
        if not source or source['coid']!=scope['coid'] or (
                source!=scope and not all(e.get('daily') for e in entries)):
            return None,'本轮库存账号与本次下单账号不符，请核对原预览'
        progress(warehouse+'沿用本批已刷新的库存及原分配顺序')
        return receipt,None
    receipt = refreshed_receipt(owner,path,warehouse,progress,cancel,trace,purpose='allocation_baseline',
                                check=lambda current:_account_scope(current, warehouse)==scope)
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
        elif p.get('held_others'):
            reasons[key]='旧预览扣除了其他批次的待交接库存，请重新预览后确认'
        elif (p.get('old') or p.get('previous_payment') or p.get('manual_correction')
              or p.get('old_round') != e.get('first_allocation_round')
              or p.get('platform_at_preview') or p.get('held_exclude')):
            reasons[key]='请从原工作台核对旧单及分配占用，未自动替换'
        elif (not same_head(p['head'],e['head']) or generations.digest(p['basis'])!=e['basis']):
            reasons[key]='回传或签发已变化，请重新核对本仓单'
        elif (proof.get('warehouse')!=wh or proof.get('purpose')!='default_catalog' or not proof.get('apply_id')
              or not _matches(_account_scope(proof.get('verified_account',{}),wh), e)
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


def _review_row(path, head, online, gid, sequence, reason, *, lines=False):
    """Re-read the durable task, never a UI row number or a previous selection."""
    with closing(wr.read_connection(path)) as db:
        db.execute('BEGIN')
        order = tasks.read(db, online, workbook=True)
        if (not order or order.get('historical') or order['internal'] or tasks.manual_pending(order)
                or order['gid']!=gid or order['sequence']!=sequence or order['stage']!='PREVIEWED'):
            raise automatic.Check('原下单任务已变化，请核对原订单，未重复提交')
        p, proof = order['payload'], order['proof'] or {}
        binding = proof.get('binding') or {}
        if (not same_head(p['head'], head) or 'order_phone' in p
                or proof.get('one_click_review')!=sequence or proof.get('file_sha')!=order['file_sha']
                or binding.get('warehouse')!=head['warehouse'] or binding.get('shop')!=p['shop']['name']
                or not all(binding.get(k) for k in ('company','coid','uid','shop_id'))
                or binding.get('version') is None):
            raise automatic.Check('原预览依据已变化，请重新预览')
        automatic._require_plan(db,p)
    if lines:
        return [(sku,qty,price,template.decimal_text(Decimal(qty)*Decimal(price)))
                for sku,qty,price in p['lines']]
    review = dict(gid=gid, sequence=sequence, digest=order['digest'], file_sha=order['file_sha'],
                  binding=binding, stats=p['stats'], contact=p['profile']['values'],
                  amount=proof.get('amount'), reason=reason)
    return _result(head, '待人工核对下单', '已保存分配和预览，尚未下单。勾选原仓单再点「一键分配下单」继续。',
                   online=online, review=review)


def review_lines(path, row, progress=lambda _:None, cancel=None):
    checkpoint(cancel)
    r = row['review']
    return _review_row(path,row['head'],row['online'],r['gid'],r['sequence'],r['reason'],lines=True)


def saved_reviews(path, rows, progress=lambda _:None, cancel=None):
    """Resolve selected original tasks when they were opened from the orders window."""
    pending = []
    for row in rows:
        checkpoint(cancel)
        with closing(wr.read_connection(path)) as db:
            order = tasks.read(db,row['online'])
        if not order or order['payload']['head']['number']!=row['number']:
            raise automatic.Check('请刷新后重新核对原预览')
        pending.append(_review_row(path,order['payload']['head'],row['online'],
                                   order['gid'],row['sequence'],'原预览待人工核对'))
    return pending


def reviewed_scope(rows):
    return {r['online']:(r['review']['sequence'],r['review']['file_sha']) for r in rows}


def _order(path, entry, gid, browser, scope, progress, cancel):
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
                                     approved={online: order['sequence']}, expected_binding=({**entry['binding'], **scope}
                                         if entry['binding'] else None),
                                     review_account=scope if entry['review_reason'] else None)
        if not preview['ok'] or preview['stage'] != 'PREVIEWED':
            return _result(head, '预览待核', preview['reason'], online=online)
        checkpoint(cancel)
        if entry['review_reason']:
            return _review_row(path,head,online,gid,preview['sequence'],entry['review_reason'])
        status, = automatic.process(path, [online], browser, 'submit', progress, cancel,
                                    approved={online: preview['sequence']}, prepare_payment=jst_fulfillment.pull_order_payment)
    return _outcome(path,head,online,status)


def _outcome(path,head,online,status):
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


def submit_reviews(path, approved, owner, progress=lambda _: None, cancel=None):
    """Second, explicitly checked scope. Never refresh stock, generate or allocate here."""
    from platform_order_scope import require_single
    require_single(path,approved,lambda row:row['head'])
    if (not approved or len({r.get('online') for r in approved})!=len(approved)
            or len({_key(r['head']) for r in approved})!=len(approved)
            or any(not r.get('review') for r in approved)):
        raise automatic.Check('请逐单核对并只勾选本次要下单的原预览')
    results = {}
    try:
        with automatic.browser_session(owner,progress,cancel,queued=True) as browser:
            accounts = {a['warehouse']:a for a in browser.lease.request('sync.status',include_batches=False)['accounts']}
            for r in approved:
                checkpoint(cancel)
                h, online, review = r['head'], r['online'], r['review']
                try:
                    current = _review_row(path,h,online,review['gid'],review['sequence'],review['reason'])
                    if current['review']!=review:
                        raise automatic.Check('核对内容已变化，未提交。请重新打开原预览')
                    wh = h['warehouse']
                    scope = _account_scope(accounts.get(wh,{}),wh)
                    with closing(wr.read_connection(path)) as db:
                        order = tasks.read(db,online)
                    if not order or not _matches(scope,{**review,'daily':automatic.confirmation.daily_read(order)}):
                        raise automatic.Check('仓账号未核实或企业ID与原仓不一致，未提交。请核对本仓及店铺')
                    if any(review['binding'].get(k)!=v for k,v in scope.items()):
                        preview, = automatic.process(path,[online],browser,'preview',progress,cancel,
                            approved={online:review['sequence']},review_account=scope,
                            expected_binding={**review['binding'],**scope})
                        if not preview['ok'] or preview['stage']!='PREVIEWED':
                            raise automatic.Check(preview['reason'])
                        r = _review_row(path,h,online,review['gid'],preview['sequence'],review['reason'])
                        if any(r['review'][k]!=v for k,v in review.items() if k not in ('sequence','binding')):
                            raise automatic.Check('重新预览后金额或内容发生变化，未提交。请核对新预览')
                    status, = automatic.process(path,[online],browser,'submit',progress,cancel,
                                                approved=reviewed_scope([r]),
                                                prepare_payment=jst_fulfillment.pull_order_payment)
                    results[online] = _outcome(path,h,online,status)
                except ValueError as exc:
                    results[online] = _result(h,'原任务待核',str(exc),online=online)
    except (ComponentError,automatic.PlatformCheck) as exc:
        message = str(automatic._client_error(exc)) if isinstance(exc,ComponentError) else str(exc)
        for r in approved:
            results.setdefault(r['online'], _result(r['head'],'原任务待核',message+'，请核对原单',online=r['online']))
    return [results[r['online']] for r in approved]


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
        if entry.get('resume_review'):
            head = entry['head']
            try:
                results[_key(head)] = _review_row(path,head,entry['online'],entry['gid'],
                                                  entry['sequence'],entry['review_reason'])
            except ValueError as exc:
                results[_key(head)] = _result(head,'原任务待核',str(exc))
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
            scope = _account_scope(receipt['verified_account'], wh)
            for entry in new_by_warehouse[wh]:
                if not _matches(scope, entry):
                    head = entry['head']
                    results[_key(head)] = _result(head,'待核','仓账号未核实或企业ID与原仓不一致，请核验本仓及店铺')
        else:
            for entry in new_by_warehouse[wh]:
                head = entry['head']
                results[_key(head)] = _result(head,'待核' if issue else '库存刷新待核',issue or error)
    pending = [r for r in selected if _key(r['head']) not in results]
    if receipts and pending:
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
                    wh = head['warehouse']
                    scope = _account_scope(accounts.get(wh,{}),wh)
                    if (key in gids and shared and entry.get('daily') and
                            (not scope or scope['coid']!=receipts[wh]['verified_account']['expectedCoid'])):
                        results[key]=_result(head,'待核','原库存与当前企业ID不一致，保留原分配')
                        continue
                    if (entry['mode']!='recover' or entry.get('daily')) and (not _matches(scope,entry)
                            or key in gids and (not shared or not entry.get('daily'))
                            and scope!=_account_scope(receipts[wh]['verified_account'],wh)):
                        results[key] = _result(head,'待核','仓账号未核实或企业ID与原仓不一致，请核验本仓及店铺')
                        continue
                    try:
                        results[key] = _order(path, entry, gids.get(key, entry.get('gid')), browser, scope, progress, cancel)
                    except ValueError as exc:
                        results[key] = _result(head, '原任务待核', str(exc))
        except (ComponentError,automatic.PlatformCheck) as exc:
            message = str(automatic._client_error(exc)) if isinstance(exc,ComponentError) else str(exc)
            for entry in pending:
                head=entry['head']
                key=_key(head)
                if key not in results:
                    results[key]=_result(head,'原任务待核',('分配已保存，' if key in gids else '')+
                                         message+'，请从原单核对')
    for key,gid in gids.items():
        results[key]['allocated_gid']=gid
    return [results[_key(r['head'])] for r in approved]
