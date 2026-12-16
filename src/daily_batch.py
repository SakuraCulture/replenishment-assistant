"""Daily queue and append-only business journal projections; no model writes."""
from contextlib import closing
from pathlib import Path
import sqlite3
import work_repository as wr
import lifecycle_home
from jst_order_store import list_generation_state
from jst_task_store import latest_statuses
from lifecycle_rules import JST_ORDER
from runtime_support import checkpoint
from query_scope import oid_batches
from order_keys import execution_reference, selected_reference

STATUSES=('待回传','待运营签发','待分配','分配待核','待下单','原执行待核','待付款','待收货','已结束')
PURCHASE_BUILD='待建采购'
PURCHASE_REVIEW='采购待核对'
PURCHASE_STATUSES=(PURCHASE_BUILD,PURCHASE_REVIEW)
GENERATION_FILTERS={'generated':'已生成导入单','missing':'未生成导入单'}
PURCHASE_FILTER = '可生成采购预览'


def purchase_action(row):
    """A row positively selected by the preflight filter has an exact payment token."""
    return row.get('status') in PURCHASE_STATUSES or bool(row.get('preview_payment'))


def project_purchase_progress(path,records,cancel):
    """Route a paid ordinary warehouse order through its original AX task before receipt."""
    candidates=[]
    for head in records:
        checkpoint(cancel)
        tracking=head.get('platform_tracking') or {}
        # Manual review is scoped by cancellation, active execution, signing revision
        # and the saved payment version/digest. A missing historical return must not
        # send this paid order back through the upstream workflow. Never invent it.
        if (head.get('kind','normal_model') == 'normal_model' and head['warehouse'] in ('山东仓','河北仓')
                and not head.get('supply_end') and not head.get('execution_conflict')
                and head.get('revision') == head.get('current_revision')
                and head['present'].get('payment') and not head['present'].get('receipt')):
            if head.get('cancelled_payment_hold'):
                from jst_cancellation import purchase_warning
                note = head['cancelled_payment_hold']
                if tracking.get('linked_purchase'):
                    note += ' 保留已关联的原采购，勿重复建单。'
                warning = purchase_warning(tracking)
                if warning:
                    note = warning + ' ' + note
                head.update(status='待付款', next='payment', note=note)
                continue
            if (not tracking.get('linked_purchase') and
                    (head.get('reviewed_payment') or (tracking.get('void_numbers') and
                     head['next'] in ('payment','receipt') and head['health'].get('payment')))):
                candidates.append(head)
                continue
        if not head.get('supply_end') and (tracking.get('purchase_issue_code') == 'PAYMENT_PENDING' and not tracking.get('linked_purchase')
                and not head['present'].get('receipt') and head['next'] not in ('return', 'operations')
                and head.get('kind', 'normal_model') == 'normal_model'):
            head.update(status=PURCHASE_REVIEW, next='payment', note=tracking['purchase_issue'])
            continue
        if (head['next']!='receipt' or head['present'].get('receipt')
                or head.get('kind','normal_model')!='normal_model' or head['warehouse'] not in ('山东仓','河北仓')
                or tracking.get('linked_purchase')):
            continue
        if not (head.get('execution_conflict') or head.get('supply_end') or head.get('cancelled_payment_hold')):
            candidates.append(head)
    if not candidates:
        return
    from aoxiang_preview_scope import existing_tasks
    try:
        tasks=existing_tasks(path,Path(path).parent/'aoxiang',candidates,cancel=cancel)
    except (sqlite3.Error,OSError,ValueError,KeyError,TypeError):
        tasks=None
    for head in candidates:
        checkpoint(cancel)
        tracking=head['platform_tracking']
        task=(tasks or {}).get((head['oid'],head['warehouse']))
        # A historical upload binding can survive without its component data.
        # Give the operator a read-only way back, without inferring receipt eligibility.
        if (task and task.get('task_kind')=='upload' and task.get('batch') and task.get('order_id')
                and not tracking.get('await_binding') and tracking.get('void_numbers')==[task['order_id']]
                and tracking.get('ax_numbers')==[task['order_id']]):
            head['purchase_history'] = {'batch':task['batch'],'order_id':task['order_id'],'voided':True}
            reason=f"采购单 {task['order_id']} 已作废。"+(
                '有入库记录或收货依据待核，请先核实原采购、退货和付款，暂不能重建。'
                if tracking.get('receipt_needs_review') else
                '如需重做，查看原上传批次，勾选本单后点「更新所选采购预览」。')
        elif (task and task.get('task_kind')=='upload' and task.get('batch')
                and task.get('order_id') and not tracking.get('await_binding')
                and not tracking.get('ax_numbers')):
            head['purchase_history'] = {'batch':task['batch'],'order_id':task['order_id']}
            reason=f"原上传批次留有采购单 {task['order_id']}。当前关联依据待核，请查看原批次，不要重复建单。"
        elif tasks is None or tracking.get('purchase_unavailable'):
            reason='翱象采购记录读取待核，请先核对原任务。'
        elif ((task or {}).get('upload_running') and not tracking.get('void_numbers')
              and not tracking.get('receipt_needs_review') and not tracking.get('purchase_basis_changed')):
            head['upload_running']=True
            reason='采购已授权，按原上传批次继续核对，请勿重复上传。'
        elif tracking.get('await_binding'):
            reason='原采购已受理，请沿原任务核对并关联采购单。'
        elif tracking.get('ax_numbers'):
            reason='已有翱象采购记录，请核对本仓单最终关联的有效采购单。'
        elif (task and task.get('ready_for_authorization') and tracking.get('payment_positive')
              and not tracking.get('purchase_issue') and not tracking.get('receipt_needs_review')):
            # Keep the original task and all preflight guards. An unsubmitted,
            # verified preview needs a decision, not exception recovery.
            head['purchase_preview_ready'] = True
            reason='实付已保存，请核对采购预览后授权。'
        elif task and task.get('daily_preview') and task.get('task_kind')=='prepare':
            head['preview_batch']=task.get('batch')
            working=(task.get('job_state') in ('RUNNING','YIELDED','QUEUED')
                     and task.get('item_state') in ('RUNNING','PENDING','PREPARED'))
            head['automatic_handoff']=working
            head['preview_needs_review']=not working
            reason=('实际付款已保存，正在原批次准备采购预览，无需再次确认付款。' if working else
                    '实际付款已保存，采购预览准备未完成，无需重新确认付款。请继续原批次的未完成项。')
        elif task:
            reason=task['message']
        else:
            reason=tracking.get('purchase_issue') or ''
        if not reason and not tracking.get('payment_positive'):
            reason='请核对本仓单的实付数量。'
        head.update(status=PURCHASE_REVIEW if reason else PURCHASE_BUILD,next='payment',
                    note=reason or '请先核对翱象采购；确认平台未建单后可生成采购预览。')


def project(path, cache, request, cancel=None, progress=lambda _:None, *, metrics=None):
    """Read stable order headers and their current business facts."""
    track_platform = request.get('platform_tracking') or request.get('stage_filter') == PURCHASE_FILTER
    base=lifecycle_home.read(path,cache,{**request,'status':'','all_records':True,'_with_tokens':True,
                                       'platform_tracking':track_platform},cancel,progress,metrics=metrics)
    return project_headers(path, base, cancel, track_platform=track_platform, financials=request.get('_fulfillment'))


def project_headers(path, base, cancel, *, track_platform, financials=False):
    """Project the same next step for the overview and the allocation screen."""
    records=base['records']
    batches=list(oid_batches(r['oid'] for r in records))
    with closing(wr.read_connection(path)) as db:
        from jst_cancellation import affected_scopes, payment_state
        from lifecycle_facts import current as document
        tasks = latest_statuses(db, batches, cancel)
        current, locks = list_generation_state(db, batches, cancel)
        affected = affected_scopes(db,batches)
        import daily_supply
        zero_cache = {}
        for r in records:
            checkpoint(cancel);key=(r['oid'],r['warehouse']);g=current.get(key)
            r.update(gid=g[0] if g else None,locked=key in locks,generation_summary=g[1]['summary'] if g else None)
            earlier = 'operations' if r['flow_version'] == 2 else 'return'
            token = base['_basis_tokens'][key][earlier]
            r['generation_current'] = bool(g and not g[1].get('hold_since') and token and token == g[1]['return']
                                           and r['revision'] == g[1]['revision'] and r['health'].get(earlier))
            if r['generation_current'] and financials:
                summary = g[1]['summary']
                r['fulfilment_facts']['allocation'] = {
                    'skus': summary.get('positive'), 'quantity': summary.get('quantity'),
                    'value': summary.get('amount'), 'unpriced': summary.get('issues'), 'saved': g[1].get('saved'),
                }
            if r['status']=='已收齐':r.update(status='已结束',next=None)
            elif r['next']=='payment':
                r.update(status='待付款',next='payment')
                if g:
                    stage='operations' if r['flow_version']==2 else 'return'
                    token=base['_basis_tokens'][r['oid'],r['warehouse']][stage]
                    if token!=g[1]['return'] or r['revision']!=g[1]['revision']:
                        r['note']='回传或签发依据已变化，请核对生成单；未自动重分配'
                elif not r.get('shipment'):r['note']='待生成聚水潭导入单；也可直接导入实际付款单'
            if key in tasks:r['generation_task']=tasks[key]
            if key in affected:
                hold, authorization = payment_state(db,r,document(db,r,'payment'))
                if hold:
                    r['cancelled_payment_hold'] = hold
                    if r.get('platform_tracking',{}).get('linked_purchase') and r['note']:
                        r['note'] += ' · ' + hold
                    else:
                        r['note'] = hold
                if authorization:
                    r['cancellation_review'] = authorization
                    if authorization['review'] is not None:
                        r['reviewed_payment'] = True
            daily_supply.project(db,r,base['_basis_tokens'][key],cache=zero_cache)
            if g and g[1].get('hold_since'):
                from daily_order_rounds import hold_note
                r['stock_hold']=g[1]['hold_since']
                r['note']=hold_note(g[1])+' '+r.get('note','')
                if r['next'] is None and not any(r['present'].get(k) for k in ('payment','receipt')):
                    r.update(status='占用待处理',next='jst_generate')
        if records and db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='jst_events'").fetchone():
            from jst_manual_outcome import CONFLICT
            risks = set(db.execute('SELECT DISTINCT oid,warehouse FROM jst_events WHERE action=?',(CONFLICT,)))
            for r in records:
                if (r['oid'],r['warehouse']) in risks:
                    r['execution_conflict']=True
                    r['note']='原任务回执冲突，暂停本仓新提交，按原线上号核对。'+r.get('note','')
    if track_platform:
        project_purchase_progress(path,records,cancel)
        from payment_facts import attach
        with closing(wr.read_connection(path)) as db:
            db.execute('BEGIN')
            attach(db,records,cancel)
    return records


def read(path,cache,request,cancel=None,progress=lambda _:None,*,defer_page=False,metrics=None,projection=None):
    """Apply the existing eligibility rules before display filters and pagination."""
    purchase_filter = request.get('stage_view') == 'payment' and request.get('stage_filter') == PURCHASE_FILTER
    records = project(path, cache, request, cancel, progress, metrics=metrics) if projection is None else projection
    if projection is not None and request.get('_fulfillment') and request.get('search'):
        from order_tracking_refs import matches
        words = request['search'].strip().lower().split()
        records = [r for r in records if matches(r, words)]
    counts={s:sum(r['status']==s for r in records) for s in (*STATUSES,*PURCHASE_STATUSES)}
    wh=request.get('warehouse');lock=request.get('lock');stage=request.get('status','')
    view=request.get('stage_view');kind=request.get('stage_filter');scope=request.get('scope')
    generation=request.get('jst_generation') if view=='payment' else None
    chosen={tuple(k) for k in scope} if scope is not None else None
    refs = {tuple(ref) for ref in request['scope_refs']} if request.get('scope_refs') is not None else None
    def in_scope(r):
        return (chosen is None or (r['oid'],r['warehouse']) in chosen) and (
            selected_reference(r, refs))
    def in_stage(r, kind=kind):
        if not view:return True
        if view=='jst':
            if kind=='待生成':return r['next'] in ('jst_generate','payment') and not r['gid']
            if kind=='已生成':return bool(r['gid'])
            if kind=='已生成未锁':return bool(r['gid']) and not r['locked']
            if kind=='已锁':return r['locked']
            return bool(r['gid']) or r['next'] in ('jst_generate','payment')
        # The full operations list allows mixed reviews. The pending tab and
        # the actual signing guard still require a complete effective return.
        if (view=='operations' and kind=='本环节全部' and request.get('_fulfillment')
                and r.get('flow_version')==2 and r.get('kind','normal_model')=='normal_model'
                and r['next']=='return'):
            return True
        if view=='receipt' and request.get('_fulfillment') and kind=='本环节全部' and (
                r.get('receipt_progress') or {}).get('group'):
            # Show each attributable package. The group PO still has one execution anchor.
            return True
        if view=='payment' and kind in PURCHASE_STATUSES:return r['status']==kind
        if view=='payment' and kind=='本环节全部' and r['next']=='jst_generate':
            # Keep manual facts and generation filters accessible without
            # advertising these as waiting for a payment confirmation.
            return True
        if view=='payment':
            awaiting_receipt=r['next']=='receipt' and r.get('platform_tracking',{}).get('linked_purchase')
            if awaiting_receipt and request.get('_fulfillment') and (r['health'].get('payment') or r.get('reviewed_payment')):
                from fulfillment_data import display_group
                if not display_group(r,'payment','attention'):return False
            pending=r['next'] in ('payment','jst_payment') or purchase_filter and r['next']=='jst_generate' or bool(r.get('cancelled_payment_hold') and not awaiting_receipt)
        else:
            pending=r['next']==view
        return pending if kind=='待处理' else pending or r['present'].get(view,False) or (
            view=='payment' and r['health'].get(JST_ORDER,False))
    def in_status(r):return not stage or stage==r['status'] or stage=='全部未完成' and r['next']
    def in_generation(r):return generation not in GENERATION_FILTERS or bool(r['gid'])==(generation=='generated')
    matched=[r for r in records if in_scope(r) and in_stage(r) and in_status(r) and in_generation(r) and (not wh or r['warehouse']==wh) and (not lock or r['locked']==(lock=='已锁'))]
    purchase_excluded = {}
    if purchase_filter:
        from aoxiang_preview_scope import existing_tasks
        prior = existing_tasks(path, Path(path).parent/'aoxiang', matched, cancel=cancel)
        eligible = []
        for r in matched:
            checkpoint(cancel)
            key = (r['oid'], r['warehouse'])
            task = prior.get(key)
            tracking = r['platform_tracking']
            version, digest = tracking['payment_basis']
            if tracking.get('linked_purchase'):
                purchase_excluded[key] = '本仓单已关联翱象采购单，请沿原采购进行收货核对'
            elif task:
                purchase_excluded[key] = task['message']
            elif r.get('execution_conflict'):
                purchase_excluded[key] = '原任务回执冲突，请先按原线上号核对'
            elif r.get('cancelled_payment_hold'):
                purchase_excluded[key] = r['cancelled_payment_hold']
            elif r['warehouse'] not in ('山东仓', '河北仓') or r['revision'] != r['current_revision']:
                purchase_excluded[key] = '仓单身份或签发修订待核'
            elif version is None or not digest:
                purchase_excluded[key] = '尚无有效已确认付款单'
            elif tracking['purchase_issue']:
                purchase_excluded[key] = tracking['purchase_issue']
            elif not tracking['payment_positive']:
                purchase_excluded[key] = '正式付款数量为零'
            else:
                payment = {'version': version, 'digest': digest}
                if r.get('cancellation_review'):
                    payment['cancellation_review'] = r['cancellation_review']
                eligible.append({**r, 'preview_payment': payment})
        matched = eligible
    extra_group = request.get('fulfillment_group')
    skipped={}
    joined={}
    if request.get('_joined_filter') is not None:
        if request.get('_fulfillment'):
            from fulfillment_data import display_group
            group_view=request.get('fulfillment_view') or view
            matched=[r for r in matched if display_group(r,group_view,extra_group,request.get('fulfillment_today') or wr.today())]
        from joined_orders import match
        matched,joined['joined_stats'],skipped=match(path,matched,request,cancel,progress)
    presentation = {'matched_keys': [(r['oid'], r['warehouse']) for r in matched],
                    'selection_refs': [execution_reference(r) for r in matched]}
    if request.get('_fulfillment'):
        from fulfillment_data import display_group, fulfillment_summary, navigation_counts, scoped_value, sort_orders
        display_view = request.get('fulfillment_view') or view
        business_today = request.get('fulfillment_today') or wr.today()
        same_scope = [r for r in records if in_scope(r) and in_stage(r, '本环节全部') and (not wh or r['warehouse'] == wh)]
        matched = [r for r in matched if display_group(r, display_view, extra_group, business_today)]
        matched = sort_orders(matched, request.get('fulfillment_sort'))
        presentation = {'fulfillment': fulfillment_summary(same_scope, display_view, business_today),
                        'navigation_counts': navigation_counts(r for r in records if not wh or r['warehouse'] == wh),
                        'filtered_stores': len({r['store'] for r in matched}),
                        'filtered_value': scoped_value(matched, 'signed'),
                        'matched_keys': [(r['oid'], r['warehouse']) for r in matched],
                        'selection_refs': [execution_reference(r) for r in matched]}
        if display_view is None and request.get('scope_refs'):
            presentation['awaiting_returns'] = [(r['oid'], r['warehouse']) for r in matched
                if r.get('next') == 'return' and not r.get('present', {}).get('return')]
        if request.get('initial_scope_refs') is not None:
            initial = {tuple(ref) for ref in request['initial_scope_refs']}
            presentation['initial_heads'] = [r for r in matched if selected_reference(r, initial)
                                             and display_group(r, display_view, 'pending', business_today)]
    explanation={}
    if request.get('explain_filters'):
        # Reuse the same active-head projection. No source details, extra SQL,
        # recycle-bin records or cache-only identities are loaded for this view.
        titles={'return':'回传处理','operations':'运营签发','payment':'付款核对','receipt':'收货核对','jst':'聚水潭导入单'}
        excluded=[]
        for r in records:
            checkpoint(cancel);reasons=[];codes=[]
            def add(code,text):codes.append(code);reasons.append(text)
            if not in_scope(r):
                add('scope', '签发修订或执行依据已变化，请从当前仓单重新发起' if refs is not None and
                    (r['oid'],r['warehouse']) in chosen else '不在本次限定仓单范围')
            if not in_stage(r):
                text='环节筛选：不符合“'+titles.get(view,view)+' / '+str(kind or '本环节全部')+'”'
                if view=='operations' and kind!='待处理' and r.get('flow_version',1)==1:
                    text+='；旧流程未留存运营签发单据'
                elif view=='receipt' and r['status'] in PURCHASE_STATUSES:
                    text+='；请先在付款核对处理翱象采购'
                add('stage',text)
            if wh and r['warehouse']!=wh:add('warehouse','仓筛选：所选'+wh+'，该单为'+r['warehouse'])
            if lock and r['locked']!=(lock=='已锁'):add('lock','锁状态筛选：所选'+lock+'，该单'+('已锁' if r['locked'] else '未锁'))
            if not in_status(r):add('status','进度筛选：所选“'+stage+'”，该单“'+r['status']+'”')
            if not in_generation(r):
                actual=GENERATION_FILTERS['generated' if r['gid'] else 'missing']
                add('jst_generation',f'聚水潭生成状态筛选：所选“{GENERATION_FILTERS[generation]}”，该单“{actual}”')
            if extra_group and request.get('_fulfillment') and not display_group(r, display_view, extra_group, business_today):
                add('fulfillment_group', '不符合当前快捷分组')
            if (r['oid'],r['warehouse']) in skipped:
                add('joined_filter',skipped[(r['oid'],r['warehouse'])])
            if (r['oid'], r['warehouse']) in purchase_excluded:
                add('purchase_preview', purchase_excluded[r['oid'], r['warehouse']])
            if reasons:excluded.append({**{k:r[k] for k in ('oid','number','store','name','warehouse','status')},'reason_codes':codes,'reasons':reasons})
        explanation={'filter_explanation':{'excluded_count':len(excluded),'excluded':excluded}}
    result = {'records': matched, 'count': len(matched), 'counts': counts, 'scope': len(records), **explanation, **presentation, **joined}
    if request.get('all_matched'):
        return result
    if purchase_filter:
        from aoxiang_preview_scope import MAX_ORDERS
        # Retain exact all-page selections only up to the existing batch limit.
        result['purchase_scope'] = matched if len(matched) <= MAX_ORDERS else None
    return result if defer_page else page(path, request, result)


def page(path, request, result):
    number = min(max(0, int(request.get('page', 0))), max(0, (result['count']-1)//50))
    visible = result['records'][number*50:(number+1)*50]
    if not request.get('platform_tracking') or request.get('stage_view'):
        from aoxiang_receipt_scope import tracking_observations
        observed = tracking_observations(path, visible)
        for i, head in enumerate(visible):
            value = observed.get((head['oid'], head['revision'], head['warehouse']))
            if value:
                visible[i] = {**head, 'platform_purchase': value}
    return {**result, 'records': visible, 'page': number}


def logs(path,start='',end='',search='',progress=lambda _:None,cancel=None,*,page=None):
    rows=[];parts=[]
    with closing(wr.read_connection(path)) as db:
        tables={r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        sources=[('normal_events','签发'),('lifecycle_events','生命周期'),('jst_events','聚水潭作业')]
        for table,group in sources:
            if table not in tables:continue
            fields={r[1] for r in db.execute('PRAGMA table_info('+table+')')}
            wh='e.warehouse' if 'warehouse' in fields else "''"
            day='e.day' if 'day' in fields else 'NULL'
            revision='e.revision' if 'revision' in fields else 'NULL'
            active=''
            if 'warehouse_execution_heads' in tables:
                # Filter before counting/paging, not after LIMIT. Shared parent
                # journal entries remain common; warehouse entries require a
                # published, surviving child at their own frozen source revision.
                active=" WHERE (NOT EXISTS(SELECT 1 FROM warehouse_execution_heads x WHERE x.oid=e.oid) OR EXISTS(SELECT 1 FROM warehouse_execution_heads x WHERE x.oid=e.oid AND x.state='active' AND (COALESCE("+wh+",'')='' OR x.warehouse="+wh+" AND EXISTS(SELECT 1 FROM warehouse_execution_revisions v WHERE v.oid=x.oid AND v.warehouse=x.warehouse AND v.source_revision="+revision+"))))"
            parts.append(f"SELECT '{table}:'||e.id AS id,e.at,COALESCE(n.day,{day},substr(e.at,1,10)) AS day,COALESCE(n.store,'') AS store,COALESCE(n.number,'') AS number,{wh} AS warehouse,'{group}' AS kind,e.action,e.detail,e.oid AS oid,{revision} AS revision FROM {table} e LEFT JOIN normal_orders n ON n.oid=e.oid"+active)
        from joined_journal import Journal
        combined=isinstance(search,Journal)
        if not parts:
            if combined:
                if page is None and search.signature:
                    raise ValueError('批次日志不可用，请重新查询。')
                return {'rows':[],'count':0,'page':0,'total':0,'pending':0,'signature':''} if page is not None else []
            return {'rows':[],'count':0,'page':0} if page is not None else []
        conditions=[];args=[]
        if start:conditions.append('day>=?');args.append(start)
        if end:conditions.append('day<=?');args.append(end)
        for term in (search.text if combined else search).lower().split():
            conditions.append("instr(lower(COALESCE(store,'')||' '||COALESCE(number,'')||' '||COALESCE(warehouse,'')||' '||action||' '||at||' '||detail),?)>0");args.append(term)
        sql='SELECT * FROM ('+' UNION ALL '.join(parts)+')'+(' WHERE '+' AND '.join(conditions) if conditions else '')
        if combined:
            from joined_journal import read
            return read(db,sql,args,search,page,cancel)
        count=db.execute('SELECT count(*) FROM ('+sql+')',args).fetchone()[0] if page is not None else None
        query=sql+' ORDER BY at DESC,id DESC'
        if page is not None:
            page=min(max(0,page),max(0,(count-1)//50));query+=' LIMIT 50 OFFSET ?';args.append(page*50)
        for eid,at,day,store,number,wh,group,action,raw,oid,revision in db.execute(query,args):
            checkpoint(cancel);rows.append({'id':eid,'at':at,'day':day,'store':store,'number':number,'warehouse':wh,'group':group,'action':action,'detail':wr.loads(raw),'oid':oid,'revision':revision})
    return {'rows':rows,'count':count,'page':page} if page is not None else rows


def log_page(path,start,end,search,page,progress=lambda _:None,cancel=None):
    return logs(path,start,end,search,progress,cancel,page=page)


def export_logs(path,target,start='',end='',search='',progress=lambda _:None,cancel=None):
    import business_excel
    records=logs(path,start,end,search,progress,cancel)
    rows=[[r[k] for k in ('day','at','store','warehouse','number','group','action')] for r in records]
    return business_excel.write(target,[('批次作业日志',['业务日期','操作时间','门店','仓','补货单号','环节','动作'],rows)],cancel)
